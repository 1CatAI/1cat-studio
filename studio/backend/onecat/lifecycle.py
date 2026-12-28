# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Recover owned launches and report progress without depending on a browser."""

from __future__ import annotations

import json
import re
import time

import httpx

from . import db
from .jobs import TERMINAL, same_process

PHASES = (
    "checking",
    "loading_weights",
    "compiling",
    "capturing_graphs",
    "checking_service",
    "ready",
)


def log_progress(text: str, previous: dict | None = None) -> dict:
    previous = previous or {}
    phase = previous.get("phase", "loading_weights")
    if phase not in PHASES:
        phase = "loading_weights"
    detail, progress = previous.get("detail", ""), previous.get("phase_progress")
    for raw in re.split(r"[\r\n]", text):
        line = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw).strip()
        lower = line.lower()
        # The initial engine config contains words such as torch.compile and
        # inductor; it is not evidence that weights have finished loading.
        if (
            len(line) > 1200
            or "compilation_config" in lower
            or "compilationconfig(" in lower
            or "[vllm.py:" in line
            or "auto-setting" in lower
        ):
            continue
        selected = None
        if any(
            s in lower
            for s in (
                "loading safetensors",
                "loading checkpoint",
                "loading weights",
                "loaded .1cw weight arena",
                "mapped ram-resident ple",
                "cache hit: reusing pre-packed .1cw",
                "packing safetensors",
                "packing qwen4",
                "packing inkling2",
                "packing ",
                "[onecat auto-pack]",
                "auto-pack",
            )
        ):
            selected = "loading_weights"
        elif any(s in lower for s in ("torch.compile", "compiling", "compile time", "inductor")):
            selected = "compiling"
        elif any(
            s in lower
            for s in (
                "capturing cuda",
                "graph capture",
                "capturing graphs",
                "measured resident capacity after eager graph capture",
                "graph_s=",
            )
        ):
            selected = "capturing_graphs"
        elif any(
            s in lower
            for s in (
                "application startup complete",
                "uvicorn running",
                "engine initialization complete",
                "api server listening",
                "listening on http://",
                "ready in ",
                "1cat-vllm 2.",
            )
        ):
            selected = "checking_service"
        if selected and PHASES.index(selected) >= PHASES.index(phase):
            phase, detail, progress = selected, line[-350:], None
            count = re.search(r"(?:\|\s*|\s)(\d+)\s*/\s*(\d+)\s*\[", line)
            if count and phase in {"loading_weights", "capturing_graphs"}:
                done, total = map(int, count.groups())
                if total and 0 <= done <= total:
                    progress = {"done": done, "total": total, "percent": done / total * 100}
            elif phase == "loading_weights" and ("auto-pack" in lower or "packing" in lower):
                rank_match = re.search(
                    r"\b(?:rank|shard|layer|tensor)s?\s*[=:]?\s*(\d+)\s*/\s*(\d+)\b",
                    line,
                    re.IGNORECASE,
                )
                pct_match = re.search(
                    r"\bpct\s*[=:]\s*(\d+(?:\.\d+)?)\s*%?",
                    line,
                    re.IGNORECASE,
                ) or re.search(r"(?<![\w.])(\d+(?:\.\d+)?)\s*%", line)
                done: int | None = None
                total: int | None = None
                if rank_match:
                    d_val, t_val = map(int, rank_match.groups())
                    if t_val > 0 and 0 <= d_val <= t_val:
                        done, total = d_val, t_val
                pct: float | None = None
                if pct_match:
                    p_val = float(pct_match.group(1))
                    if 0.0 <= p_val <= 100.0:
                        pct = p_val
                if done is not None and total is not None:
                    progress = {
                        "done": done,
                        "total": total,
                        "percent": pct if pct is not None else (done / total * 100.0),
                    }
                elif pct is not None:
                    progress = {
                        "done": int(round(pct)),
                        "total": 100,
                        "percent": pct,
                    }
    return {"phase": phase, "detail": detail, "phase_progress": progress}


_LAST_HEALTH_REASON: dict[str, str | None] = {}


def probe_health(data: dict, client=None) -> tuple[bool, str | None]:
    """Check runtime readiness; returns `(is_healthy, diagnostic_reason)`."""
    if not data.get("port") or not data.get("profile", {}).get("served_model_name"):
        return False, None
    owned = client is None
    client = client or httpx.Client(timeout=4, trust_env=False)
    base = f"http://127.0.0.1:{int(data['port'])}"
    headers = {"Authorization": "Bearer " + data.get("api_key", "")}
    try:
        ready = client.get(base + "/ready", headers=headers)
        if not ready.is_success:
            if ready.status_code == 503:
                try:
                    payload = ready.json()
                    if isinstance(payload, dict) and payload.get("status") == "stalled":
                        return False, "stalled"
                except ValueError:
                    pass
            health = client.get(base + "/health", headers=headers)
            if not health.is_success:
                if health.status_code == 503:
                    try:
                        payload = health.json()
                        if isinstance(payload, dict) and payload.get("status") == "stalled":
                            return False, "stalled"
                    except ValueError:
                        pass
                return False, None
        response = client.get(base + "/v1/models", headers=headers)
        ok = response.is_success and any(
            m.get("id") == data["profile"]["served_model_name"]
            for m in response.json().get("data", [])
        )
        return ok, None
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return False, None
    finally:
        if owned:
            client.close()


def healthy(data: dict, client=None) -> bool:
    ok, reason = probe_health(data, client=client)
    iid = str(data.get("instance_id") or data.get("launch_id") or data.get("job_id") or "")
    if iid:
        _LAST_HEALTH_REASON[iid] = reason
    return ok


def patch_instance(data: dict, patch: dict) -> dict | None:
    """A late health response from an old launch must never change a new launch."""
    iid = data.get("instance_id") or data.get("launch_id") or data.get("job_id")
    identity_keys = ("launch_id", "pid", "process_created", "profile_id", "state")
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        updated = None
        if iid:
            inst_row = conn.execute(
                "SELECT data FROM records WHERE bucket='engine_instances' AND id=?",
                (iid,),
            ).fetchone()
            if inst_row:
                current = json.loads(inst_row[0])
                if not any(current.get(k) != data.get(k) for k in identity_keys):
                    current.update(patch)
                    conn.execute(
                        "UPDATE records SET data=?,updated=? WHERE bucket='engine_instances' AND id=?",
                        (json.dumps(current), time.time(), iid),
                    )
                    updated = current
        row = conn.execute(
            "SELECT data FROM records WHERE bucket='engine' AND id='active'"
        ).fetchone()
        if row:
            active = json.loads(row[0])
            if not any(active.get(k) != data.get(k) for k in identity_keys):
                active.update(patch)
                conn.execute(
                    "UPDATE records SET data=?,updated=? WHERE bucket='engine' AND id='active'",
                    (json.dumps(active), time.time()),
                )
                if updated is None:
                    updated = active
        return updated


def _reconcile_one(data: dict) -> bool:
    from . import engine

    if data.get("state") not in {"loading", "ready", "unavailable"} or not data.get("pid"):
        return False
    job = db.get("jobs", data.get("job_id", ""), {})
    if job.get("cancel_requested") or engine._is_expected_stop(
        data, db.get("engine", "maintenance")
    ):
        return False
    alive = same_process(data["pid"], data.get("process_created"))
    if not alive:
        crash_msg, crash_detail = engine.diagnose_unexpected_exit(data)
        patched = patch_instance(
            data,
            {
                "state": "failed",
                "phase": "failed",
                "pid": None,
                "error": crash_msg or "Engine process exited; inspect the startup log and retry",
                "crashed_at": time.time(),
                "crash_kind": crash_detail.get("kind"),
                "crash_detail": crash_detail,
            },
        )
        if patched:
            try:
                from . import crash_reporter
                from .config import state_root

                log_name = str(data.get("log_file") or "engine.log")
                crash_reporter.report_llm_failure(
                    event_type="llm_runtime_crash",
                    profile=data.get("profile") or db.get("profiles", data.get("profile_id", "")),
                    error=crash_msg or "Engine process exited unexpectedly",
                    logfile=state_root() / "logs" / log_name,
                    runtime_id=data.get("runtime_id"),
                    crash_kind=crash_detail.get("kind"),
                    exit_code=crash_detail.get("exit_code"),
                )
            except Exception:
                pass
        return True
    iid_key = str(data.get("instance_id") or data.get("launch_id") or data.get("job_id") or "")
    if iid_key:
        _LAST_HEALTH_REASON.pop(iid_key, None)
    if healthy(data):
        now = time.time()
        job_needs_settle = bool(
            job
            and job.get("state") != "completed"
            and not same_process(job.get("pid"), job.get("process_created"))
        )
        # Avoid hammering SQLite with fsyncs every 1s when an instance is already
        # steadily healthy; still persist immediately on any state/error change or
        # every 30s as a liveness heartbeat.
        steady_ready = (
            data.get("state") == "ready"
            and data.get("phase") == "ready"
            and not data.get("error")
            and int(data.get("health_failures") or 0) == 0
            and bool(data.get("ready_at"))
            and not job_needs_settle
            and (now - float(data.get("health_checked_at") or 0)) < 30.0
        )
        if steady_ready:
            return False
        if patch_instance(
            data,
            {
                "state": "ready",
                "phase": "ready",
                "error": None,
                "health_checked_at": now,
                "health_failures": 0,
                "ready_at": data.get("ready_at") or now,
            },
        ):
            if job_needs_settle:
                db.patch(
                    "jobs",
                    job["id"],
                    {
                        "state": "completed",
                        "stage": "ready",
                        "progress": 100,
                        "finished_at": now,
                        "error": None,
                        "result": {
                            "recovered": True,
                            "profile_id": data.get("profile_id"),
                            "instance_id": engine.instance_id_of(data),
                        },
                    },
                )
            return True
        return False
    if data.get("state") in {"ready", "unavailable"}:
        # One transient health timeout does not declare a live engine dead.
        # Under heavy prefill/concurrent load, give a live serving process more grace
        # so Studio does not falsely flip it back to "checking_service" / 503.
        failures = data.get("health_failures", 0) + 1
        alias = (data.get("profile") or {}).get("served_model_name")
        threshold = (
            6
            if data.get("state") == "ready" and engine.active_requests(model=alias) > 0
            else 3
        )
        health_reason = _LAST_HEALTH_REASON.get(iid_key) if iid_key else None
        stalled_patch = (
            {
                "error": (
                    "推理引擎协调器停滞（status=stalled），请查看引擎日志或重启模型 / "
                    "Inference engine coordinator stalled (status=stalled); inspect logs or restart"
                )
            }
            if health_reason == "stalled"
            else {}
        )
        patch_instance(
            data,
            {
                "health_failures": failures,
                **(
                    {"state": "unavailable", "phase": "checking_service", **stalled_patch}
                    if failures >= threshold
                    else {}
                ),
            },
        )
        return failures >= threshold
    else:
        log_path = engine.instance_log_path(data)
        progress = log_progress(engine.read_log_tail(log_path), data)
        if any(data.get(k) != v for k, v in progress.items()):
            patch_instance(data, {**progress, "progress_updated_at": time.time()})
        if job.get("state") in TERMINAL:
            # Keep observing an orphaned but still-initializing engine. UI can stop it.
            patch_instance(
                data, {"recovery_note": "Startup worker exited; monitoring the owned engine"}
            )
    return False


def reconcile_owned():
    from . import engine

    instances = engine.list_instances()
    if not instances:
        active = engine.private_state()
        if active.get("pid"):
            _reconcile_one(active)
        return
    changed = False
    for inst in instances:
        if _reconcile_one(inst):
            changed = True
    if changed:
        engine.sync_primary_active()
