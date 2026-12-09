# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""One admission queue for Studio-owned text and creative model lifecycles."""

import fcntl
from contextlib import contextmanager

from fastapi import HTTPException

from . import db
from .config import state_root
from .jobs import TERMINAL, create_job, list_jobs, request_cancel

KINDS = {"start_model", "stop_model", "creative_load", "creative_stop"}


@contextmanager
def admission():
    # Agent creation and model replacement must make their checks atomically.
    with (state_root() / "model-queue.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def require_agent_idle(instance_ids: list[str] | set[str] | None = None):
    from .agent.tasks import ACTIVE

    target_ids = set(instance_ids) if instance_ids is not None else None
    for t in db.all_records("agent_tasks"):
        if not (t.get("state") in ACTIVE or t.get("settled") is False):
            continue
        if target_ids is not None:
            task_inst = t.get("engine_instance")
            if task_inst:
                if task_inst not in target_ids:
                    continue
            # Legacy/unpinned agent tasks without engine_instance conservatively block.
        raise HTTPException(
            409,
            "Agent 正在执行，请先完成或停止任务 / Finish or stop the Agent task before switching models",
        )


def gpu_scope(kind, payload):
    from . import engine

    if kind.startswith("creative_"):
        return set(
            db.get("creative_services", payload.get("service_id", ""), {}).get("gpu_uuids", [])
        )
    if kind == "start_model":
        return set(db.get("profiles", payload.get("profile_id", ""), {}).get("gpu_uuids", []))
    if kind == "stop_model":
        iid = payload.get("instance_id")
        pid = payload.get("profile_id")
        if iid or pid:
            inst = engine.find_instance(instance_id=iid, profile_id=pid)
            return set((inst or {}).get("profile", {}).get("gpu_uuids", []))
        all_gpus: set[str] = set()
        for inst in engine.running_instances():
            all_gpus.update((inst.get("profile") or {}).get("gpu_uuids") or [])
        if not all_gpus:
            all_gpus.update(db.get("engine", "active", {}).get("profile", {}).get("gpu_uuids", []))
        return all_gpus
    all_gpus: set[str] = set()
    for inst in engine.running_instances():
        all_gpus.update((inst.get("profile") or {}).get("gpu_uuids") or [])
    if not all_gpus:
        all_gpus.update(db.get("engine", "active", {}).get("profile", {}).get("gpu_uuids", []))
    return all_gpus


def affected_instance_ids(kind: str, payload: dict) -> tuple[list[str], bool]:
    """Return (affected_instance_ids, is_global) for a lifecycle operation."""
    from . import engine

    if kind == "start_model":
        pid = payload.get("profile_id", "")
        profile = db.get("profiles", pid, {}) or {}
        conflicts = engine.overlapping_instances(
            profile.get("gpu_uuids", []),
            profile_id=pid,
        )
        ids = [engine.instance_id_of(c) for c in conflicts if engine.instance_id_of(c)]
        has_legacy = any(not engine.instance_id_of(c) for c in conflicts)
        return ids, has_legacy
    if kind == "stop_model":
        iid = payload.get("instance_id")
        pid = payload.get("profile_id")
        if iid or pid:
            inst = engine.find_instance(instance_id=iid, profile_id=pid)
            found_id = engine.instance_id_of(inst) if inst else (str(iid) if iid else "")
            return ([found_id] if found_id else []), bool(inst and not found_id)
        return [
            engine.instance_id_of(i) for i in engine.running_instances() if engine.instance_id_of(i)
        ], True
    if kind == "creative_load":
        scope = gpu_scope(kind, payload)
        conflicts = engine.overlapping_instances(scope)
        ids = [engine.instance_id_of(c) for c in conflicts if engine.instance_id_of(c)]
        has_legacy = any(not engine.instance_id_of(c) for c in conflicts)
        return ids, has_legacy
    if kind == "creative_stop":
        return [], False
    return [], True


def affects_text(kind, payload):
    if kind == "start_model":
        affected, is_global = affected_instance_ids(kind, payload)
        return is_global or bool(affected)
    if kind == "stop_model":
        return True
    if kind == "creative_load":
        affected, is_global = affected_instance_ids(kind, payload)
        return is_global or bool(affected)
    return False


def text_change_pending(instance_id: str | None = None):
    list_jobs()
    for j in db.all_records("jobs"):
        if j["state"] in TERMINAL:
            continue
        if not affects_text(j["kind"], j["payload"]):
            continue
        if instance_id is None:
            return True
        affected, is_global = affected_instance_ids(j["kind"], j["payload"])
        if is_global or instance_id in affected:
            return True
    return False


def schedule(kind, payload):
    # Serialize duplicate detection and cancellation with creation, not just execution.
    with admission():
        affected_ids, is_global = affected_instance_ids(kind, payload)
        if (kind in {"start_model", "stop_model"} or affects_text(kind, payload)) and not (
            kind == "stop_model" and payload.get("force")
        ):
            require_agent_idle(instance_ids=None if is_global else affected_ids)
        list_jobs()
        pending = [
            j for j in db.all_records("jobs") if j["kind"] in KINDS and j["state"] not in TERMINAL
        ]
        for job in pending:
            if (
                job["kind"] == kind
                and job["payload"] == payload
                and not job.get("cancel_requested")
            ):
                return {k: v for k, v in job.items() if k != "payload"}
        scope = gpu_scope(kind, payload)
        force_stop = kind == "stop_model" and bool(payload.get("force"))
        if force_stop:
            # Break out of any graceful stop_model or benchmark stuck in drain()/operation_lock.
            for job in db.all_records("jobs"):
                if job["state"] in TERMINAL:
                    continue
                if job["kind"] == "benchmark" or (
                    job["kind"] == "stop_model" and not job.get("payload", {}).get("force")
                ):
                    request_cancel(job["id"])
        for job in pending:
            if job["kind"] not in {"start_model", "creative_load"}:
                continue
            same_service = (
                kind.startswith("creative_")
                and job["kind"] == "creative_load"
                and payload.get("service_id") == job["payload"].get("service_id")
            )
            job_scope = gpu_scope(job["kind"], job["payload"])
            same_profile = (
                kind == "start_model"
                and job["kind"] == "start_model"
                and payload.get("profile_id") == job["payload"].get("profile_id")
            )
            global_stop = (
                kind == "stop_model"
                and job["kind"] == "start_model"
                and not payload.get("instance_id")
                and not payload.get("profile_id")
            )
            gpu_overlap = (
                not scope or not job_scope or bool(scope.intersection(job_scope))
            )
            if same_service or same_profile or global_stop or gpu_overlap:
                request_cancel(job["id"])
        result = create_job(kind, payload)
        return {k: v for k, v in result.items() if k != "payload"}
