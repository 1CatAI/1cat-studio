# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Persistent subprocess jobs survive a browser disconnect and manager restart."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

import psutil

from . import db
from .config import backend_root, initialize_paths

TERMINAL = {"completed", "failed", "cancelled", "paused"}
DOWNLOAD_CANCEL_GRACE = 5


class Cancelled(Exception):
    pass


def same_process(pid: int | None, created: float | None) -> bool:
    if not pid or not created:
        return False
    try:
        proc = psutil.Process(pid)
        return abs(proc.create_time() - created) < 0.01 and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def create_job(kind: str, payload: dict) -> dict:
    root = initialize_paths()
    id = db.uid()
    record = {
        "id": id,
        "kind": kind,
        "payload": payload,
        "state": "queued",
        "stage": "queued",
        "progress": 0,
        "created_at": time.time(),
        "cancel_requested": False,
    }
    if kind == "install_runtime":
        release = payload.get("release", {})
        record.update(runtime_release_id=payload.get("release_id"),
                      runtime_version=release.get("version"))
    if kind == "creative_download":
        record["component_id"] = payload.get("component_id")
    if kind == "analyze_log":
        record["analysis_source"] = payload["source"]
    db.put("jobs", id, record)
    env = {
        **os.environ,
        "ONECAT_STUDIO_HOME": str(root),
        "PYTHONPATH": str(backend_root()),
        "PYTHONUNBUFFERED": "1",
        "HF_HUB_DISABLE_XET": "1",
    }
    try:
        with (root / "logs" / f"job-{id}.log").open("ab") as output:
            process = subprocess.Popen(
                [sys.executable, "-m", "onecat.worker", id],
                env=env,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        try:
            proc_created = psutil.Process(process.pid).create_time()
        except psutil.NoSuchProcess:
            # Fast worker may have already completed and exited before we inspected it.
            latest = db.get("jobs", id) or {}
            if latest.get("state") in TERMINAL:
                return latest
            raise
        db.patch(
            "jobs", id,
            {"pid": process.pid, "process_created": proc_created},
        )
    except (OSError, psutil.Error) as error:
        if db.get("jobs", id)["state"] not in TERMINAL:
            Job(id).fail(error)
            raise ValueError("Unable to start background task: " + str(error)) from error
    return db.get("jobs", id)


def list_jobs() -> list[dict]:
    result = []
    for record in db.all_records("jobs"):
        if (
            record["state"] not in TERMINAL and not record.get("pid")
            and time.time() - record.get("created_at", time.time()) > 30
        ):
            latest = db.get("jobs", record["id"]) or {}
            if latest.get("state") in TERMINAL or latest.get("pid"):
                record = latest
            else:
                record = db.patch("jobs", record["id"], {
                    "state": "paused"
                    if latest.get("pause_requested")
                    else ("cancelled" if latest.get("cancel_requested") else "failed"),
                    "error": "Download paused; resume anytime"
                    if latest.get("pause_requested")
                    else "Background task could not start; retry the operation",
                    "finished_at": time.time(),
                })
        if record["state"] not in TERMINAL and record.get("pid"):
            if (
                (
                    record.get("kind") in {"download_model", "creative_download"}
                    or (
                        record.get("kind") == "install_runtime"
                        and record.get("stage")
                        in {"downloading_runtime", "downloading", "waiting_for_runtime"}
                    )
                )
                and record.get("cancel_requested")
                and record.get("cancel_requested_at")
                and time.time() - record["cancel_requested_at"] >= DOWNLOAD_CANCEL_GRACE
                and same_process(record["pid"], record.get("process_created"))
            ):
                # Hub thread pools and mirror installers can wait indefinitely after
                # SIGTERM. Only a cancelled, owned file-transfer/runtime-install worker
                # may be killed; GPU lifecycle teardown remains cooperative.
                try:
                    process = psutil.Process(record["pid"])
                    latest = db.get("jobs", record["id"], {})
                    if (
                        process.cmdline()[-3:] == ["-m", "onecat.worker", record["id"]]
                        and latest.get("state") not in TERMINAL
                        and abs(process.create_time() - record["process_created"]) < 0.01
                    ):
                        try:
                            os.killpg(record["pid"], signal.SIGKILL)
                        except (ProcessLookupError, PermissionError, OSError):
                            process.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            if not same_process(record["pid"], record.get("process_created")):
                # Re-read the job row before declaring failure: a fast worker can
                # commit state="completed" and exit between all_records() and same_process().
                latest = db.get("jobs", record["id"]) or {}
                if latest.get("state") in TERMINAL:
                    record = latest
                else:
                    is_paused = bool(latest.get("pause_requested"))
                    is_cancelled = bool(latest.get("cancel_requested"))
                    record = db.patch(
                        "jobs",
                        record["id"],
                        {
                            "state": "paused" if is_paused else ("cancelled" if is_cancelled else "failed"),
                            "error": "Download paused; partial files kept for resume"
                            if is_paused
                            else (
                                "Operation cancelled; partial downloads can be resumed"
                                if is_cancelled
                                else "Worker exited before completing the operation"
                            ),
                            "finished_at": time.time(),
                        },
                    )
        result.append({k: v for k, v in record.items() if k != "payload"})
    return result


def request_cancel(id: str, *, pause: bool = False):
    record = db.get("jobs", id)
    if not record or record["state"] in TERMINAL:
        return
    if record.get("cancel_requested") and (not pause or record.get("pause_requested")):
        return
    patch = {
        "cancel_requested": True,
        "cancel_requested_at": record.get("cancel_requested_at") or time.time(),
    }
    if pause:
        patch["pause_requested"] = True
    if record.get("state") == "queued" and not same_process(
        record.get("pid"), record.get("process_created")
    ):
        patch.update(
            state="paused" if pause else "cancelled",
            error="Download paused; partial files kept for resume" if pause else "Operation cancelled",
            finished_at=time.time(),
        )
    db.patch("jobs", id, patch)
    if patch.get("state") in {"cancelled", "paused"}:
        return
    # Interrupt blocking network calls too. GPU/lifecycle jobs use cooperative
    # cancellation so their teardown and hardware restoration remain in control.
    if (
        record["kind"]
        in {
            "download_model",
            "creative_download",
            "import_runtime",
            "install_runtime",
            "import_offline",
            "export_runtime",
            "analyze_log",
        }
        and record.get("state") in {"queued", "running"}
    ):
        if same_process(record.get("pid"), record.get("process_created")):
            try:
                os.kill(record["pid"], signal.SIGTERM)
            except ProcessLookupError:
                pass


class Job:
    def __init__(self, id: str):
        self.id = id
        self.record = db.get("jobs", id)
        self.payload = self.record["payload"]

    def check_cancelled(self):
        if db.get("jobs", self.id).get("cancel_requested"):
            raise Cancelled("Operation cancelled")

    def update(self, stage: str, progress: float | None = None, *, ignore_cancel=False, **details):
        if not ignore_cancel:
            self.check_cancelled()
        patch = {"state": "running", "stage": stage, "updated_at": time.time(), **details}
        if progress is not None:
            patch["progress"] = min(100, max(0, progress))
        db.patch("jobs", self.id, patch)

    def finish(self, result: dict | None = None):
        db.patch(
            "jobs",
            self.id,
            {
                "state": "completed",
                "progress": 100,
                "result": result or {},
                "finished_at": time.time(),
            },
        )

    def fail(self, error: Exception):
        latest = db.get("jobs", self.id) or {}
        is_paused = isinstance(error, Cancelled) and bool(latest.get("pause_requested"))
        db.patch(
            "jobs",
            self.id,
            {
                "state": "paused"
                if is_paused
                else ("cancelled" if isinstance(error, Cancelled) else "failed"),
                "error": "Download paused; partial files kept for resume"
                if is_paused
                else str(error)[-3000:],
                "finished_at": time.time(),
            },
        )
