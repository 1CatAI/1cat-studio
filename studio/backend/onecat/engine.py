# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import psutil

from . import db, native_rt
from .config import state_root
from .jobs import Cancelled, Job, same_process
from .runtime_environment import runtime_environment
from .schemas import Profile

logger = logging.getLogger(__name__)

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_SPECULATIVE_CONFIG_KEYS = frozenset(
    {
        "method",
        "num_speculative_tokens",
        "dynamic",
        "model",
        "dflash2_dir",
        "dspark_dir",
        "kv_cache_dtype",
        "attention_backend",
        "draft_sample_method",
        "enforce_eager",
    }
)


def _strip_ansi(text: str) -> str:
    return _ANSI_CSI_RE.sub("", text)


def _clean_speculative_config(raw: dict | None) -> dict | None:
    """Keep only launch configuration keys from runtime status; never persist live telemetry counters."""
    if not isinstance(raw, dict) or not raw.get("method"):
        return None
    cleaned = {k: v for k, v in raw.items() if k in _SPECULATIVE_CONFIG_KEYS and v is not None}
    return cleaned or None


_ENGINE_FAILURE_MARKERS = re.compile(
    r"(?i)(cuda out of memory|outofmemoryerror|cuda error|cuda_error_|nccl|illegal memory access|"
    r"bus error|segmentation fault|sig(?:abrt|bus|kill|segv)|killed process|"
    r"panicked at|insufficient disk space|abi.*mismatch|kv capacity|"
    r"^\s*error:\s+|(?:assertion|attribute|index|key|memory|module|name|os|runtime|type|value)error:)"
)
_ENGINE_WRAPPER_ERRORS = (
    "engine core initialization failed",
    "engine startup failed",
    "workerproc initialization failed",
    "broken pipe",
    "resource_tracker:",
)


def identity(profile: dict) -> str:
    values = {
        k: v for k, v in profile.items() if k not in {"id", "name", "hardware_profile", "source"}
    }
    runtime = db.get("runtimes", profile.get("runtime_id", ""), {})
    values["runtime_fingerprint"] = {
        k: runtime.get(k) for k in ("python_path", "environment", "capabilities")
    }
    path = Path(profile.get("model_path", ""))
    if path.is_file():
        values["model_files"] = [(path.name, path.stat().st_size, path.stat().st_mtime_ns)]
    else:
        values["model_files"] = [
            (p.name, p.stat().st_size, p.stat().st_mtime_ns)
            for p in sorted(path.glob("*"))
            if p.is_file() and p.suffix in {".json", ".safetensors", ".bin", ".1cw", ".gguf"}
        ]
        config = native_rt.config_path(path)
        if config.is_file():
            values["model_config_sha256"] = hashlib.sha256(config.read_bytes()).hexdigest()
        elif (path / "manifest.json").is_file():
            values["model_config_sha256"] = hashlib.sha256(
                (path / "manifest.json").read_bytes()
            ).hexdigest()
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def redact_log(text: str, *secret_values: str | None) -> str:
    """Remove launch credentials before logs enter API or task state."""
    for value in secret_values:
        if value:
            text = text.replace(value, "[redacted]")
    text = re.sub(
        r"(?i)(--api-key(?:=|\s+))(?:'[^']*'|\"[^\"]*\"|[^\s,]+)",
        lambda match: match.group(1) + "[redacted]",
        text,
    )
    return re.sub(
        r"(?i)((?:['\"]?api_key['\"]?)\s*[:=]\s*)"
        r"(?:None|'[^']*'|\"[^\"]*\"|[^,\s)}]+)",
        lambda match: match.group(1) + "'[redacted]'",
        text,
    )


_FATAL_STARTUP_MARKERS = re.compile(
    r"RuntimeError:\s*Engine core initialization failed"
    r"|EngineCore failed to start"
    r"|WorkerProc initialization failed"
    r"|WorkerProc failed to start"
    r"|Failed core proc\(s\)"
    r"|CUDA out of memory"
    r"|torch\.OutOfMemoryError"
    r"|Address already in use"
    r"|panicked at "
    r"|insufficient disk space in pack cache",
    re.IGNORECASE,
)


def has_fatal_startup_error(text: str) -> bool:
    return bool(_FATAL_STARTUP_MARKERS.search(text or ""))


def engine_failure_message(path: Path, api_key: str | None = None) -> str:
    """Keep the causal exception instead of only the final vLLM wrapper."""
    text = redact_log(read_log_tail(path, 4 * 1024 * 1024), api_key)
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    candidates = [
        index
        for index, line in enumerate(lines)
        if _ENGINE_FAILURE_MARKERS.search(line)
        and not any(marker in line.lower() for marker in _ENGINE_WRAPPER_ERRORS)
    ]
    if candidates:
        cause = candidates[-1]
        start = max(0, cause - 24)
        for index in range(cause, max(-1, cause - 60), -1):
            if "traceback (most recent call last)" in lines[index].lower():
                start = index
                break
        excerpt = "\n".join(lines[start : min(len(lines), cause + 3)])
    else:
        excerpt = "\n".join(lines[-45:])
    # Job state keeps 3000 characters. Preserve the causal exception at the end.
    excerpt = excerpt[-2700:]
    glibc_match = re.search(r"version\s+[`'\"]?(GLIBC_\d+\.\d+)[`'\"]?\s+not found", excerpt)
    if glibc_match:
        needed = glibc_match.group(1)
        prefix = (
            f"当前引擎包需要 {needed}+（Ubuntu 24.04+），本机 glibc 较低（例如 Ubuntu 22.04 为 glibc 2.35）。"
            f"1Cat Studio 支持 Ubuntu 22.04，请在「设置 → 运行环境」中选择兼容版（如 1.6.1.post1+cu128） / "
            f"This runtime wheel requires {needed}+ (Ubuntu 24.04+); Studio supports Ubuntu 22.04 — switch to 1.6.1.post1+cu128 in Settings.\n\n"
        )
        return prefix + excerpt[-2400:]
    return "Engine startup failed. Most relevant engine log:\n" + (
        excerpt or "The engine process exited without writing a diagnostic message."
    )


def archive_engine_log(path: Path, launch_id: str | None, api_key: str | None = None):
    """Preserve one redacted log per launch before the shared live log is reused."""
    if not launch_id or not path.is_file() or not path.stat().st_size:
        return None
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", launch_id)
    archived = path.with_name(f"engine-{safe_id}.log")
    archived.write_text(redact_log(path.read_text(errors="replace"), api_key))
    archived.chmod(0o600)
    return archived


def instance_id_of(data: dict | None) -> str:
    if not isinstance(data, dict):
        return ""
    return str(data.get("instance_id") or data.get("launch_id") or data.get("job_id") or "")


def private_state() -> dict:
    return db.get("engine", "active", {"state": "stopped"})


def _is_active_state(data: dict | None) -> bool:
    return isinstance(data, dict) and data.get("state") in {
        "ready",
        "loading",
        "unavailable",
        "stopping",
    }


def list_instances() -> list[dict]:
    """Return all tracked inference instances, with transparent legacy engine/active fallback."""
    records = db.all_records("engine_instances")
    by_id: dict[str, dict] = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        iid = instance_id_of(rec)
        if not iid:
            continue
        rec = {**rec, "instance_id": iid}
        by_id[iid] = rec
    active = db.get("engine", "active")
    if isinstance(active, dict) and _is_active_state(active):
        aid = instance_id_of(active)
        key = aid or "active"
        if key not in by_id:
            # Auto-adopt legacy single-instance engine/active records without altering
            # records that carry no explicit launch_id/instance_id (preserves proxy identity).
            adopted = {**active, "instance_id": aid} if aid else dict(active)
            if aid and active.get("pid") and same_process(active.get("pid"), active.get("process_created")):
                db.put("engine_instances", aid, adopted)
            by_id[key] = adopted
    items = list(by_id.values())
    items.sort(
        key=lambda item: (
            0 if item.get("state") == "ready" else 1 if item.get("state") == "loading" else 2,
            -(float(item.get("ready_at") or item.get("started_at") or 0)),
        )
    )
    return items


def running_instances() -> list[dict]:
    return [inst for inst in list_instances() if _is_active_state(inst)]


def ready_instances() -> list[dict]:
    return [inst for inst in list_instances() if inst.get("state") == "ready"]


def find_instance(
    *,
    model: str | None = None,
    instance_id: str | None = None,
    profile_id: str | None = None,
    port: int | None = None,
    ready_only: bool = False,
) -> dict | None:
    pool = ready_instances() if ready_only else list_instances()
    if instance_id:
        for inst in pool:
            if instance_id_of(inst) == instance_id:
                return inst
        return None
    if port is not None:
        for inst in pool:
            if inst.get("port") == port:
                return inst
        return None
    if profile_id:
        for inst in pool:
            if inst.get("profile_id") == profile_id:
                return inst
        return None
    if model:
        for inst in pool:
            if (inst.get("profile") or {}).get("served_model_name") == model:
                return inst
        return None
    active = private_state()
    aid = instance_id_of(active)
    if aid:
        for inst in pool:
            if instance_id_of(inst) == aid:
                return inst
    return pool[0] if pool else None


def overlapping_instances(
    gpu_uuids: list[str] | set[str],
    *,
    profile_id: str | None = None,
) -> list[dict]:
    """Return running instances whose GPUs intersect ``gpu_uuids`` or share ``profile_id``."""
    wanted = set(gpu_uuids or [])
    conflicts: list[dict] = []
    for inst in running_instances():
        if profile_id and inst.get("profile_id") == profile_id:
            conflicts.append(inst)
            continue
        inst_gpus = set((inst.get("profile") or {}).get("gpu_uuids") or [])
        if not wanted or not inst_gpus or (wanted & inst_gpus):
            conflicts.append(inst)
    return conflicts


def is_instance_under_maintenance(inst: dict | None, maint: dict | None = None) -> bool:
    maint = db.get("engine", "maintenance") if maint is None else maint
    if not maint:
        return False
    if maint.get("global", True):
        return True
    if not inst:
        return False
    iid = instance_id_of(inst)
    affected_ids = set(maint.get("instance_ids") or [])
    if iid and iid in affected_ids:
        return True
    maint_gpus = set(maint.get("gpu_uuids") or [])
    inst_gpus = set((inst.get("profile") or {}).get("gpu_uuids") or [])
    if maint_gpus and inst_gpus and (maint_gpus & inst_gpus):
        return True
    return False


def sync_primary_active(
    *,
    preferred: dict | None = None,
    fallback_state: dict | None = None,
) -> dict:
    """Keep legacy ``engine/active`` synchronized to the primary active instance."""
    instances = running_instances()
    chosen: dict | None = None
    if preferred:
        pid = instance_id_of(preferred)
        chosen = next((i for i in instances if instance_id_of(i) == pid), None)
    if chosen is None:
        current = private_state()
        cid = instance_id_of(current)
        if cid:
            existing = next(
                (i for i in instances if instance_id_of(i) == cid and i.get("state") == "ready"),
                None,
            )
            if existing is not None:
                chosen = existing
    if chosen is None:
        ready = [i for i in instances if i.get("state") == "ready"]
        if ready:
            chosen = ready[0]
        elif instances:
            chosen = instances[0]
    if chosen is not None:
        db.put("engine", "active", chosen)
        return chosen
    if fallback_state is not None:
        db.put("engine", "active", fallback_state)
        return fallback_state
    prev = private_state()
    stopped = {
        "state": "stopped",
        "phase": "stopped",
        "last_profile_id": prev.get("profile_id") or prev.get("last_profile_id"),
        "profile_id": prev.get("profile_id"),
        "profile": prev.get("profile"),
    }
    db.put("engine", "active", stopped)
    return stopped


def instance_log_path(data: dict | None = None) -> Path:
    logs_dir = state_root() / "logs"
    if isinstance(data, dict) and data.get("log_file"):
        candidate = logs_dir / str(data["log_file"])
        if candidate.is_file():
            return candidate
    iid = instance_id_of(data)
    if iid:
        safe = re.sub(r"[^a-zA-Z0-9_-]", "_", iid)
        candidate = logs_dir / f"engine-{safe}.log"
        if candidate.is_file():
            return candidate
    return logs_dir / "engine.log"


def prune_old_logs(keep: int = 40) -> int:
    """Bound accumulation of historical engine-*.log / job-*.log files without touching active logs."""
    logs_dir = state_root() / "logs"
    if not logs_dir.is_dir():
        return 0
    protected: set[str] = {"engine.log"}
    try:
        for inst in [private_state(), *list_instances()]:
            if isinstance(inst, dict) and inst.get("log_file"):
                protected.add(str(inst["log_file"]))
        legacy = logs_dir / "engine.log"
        if legacy.is_symlink():
            protected.add(Path(os.readlink(legacy)).name)
    except OSError:
        pass
    removed = 0
    for pattern in ("engine-*.log", "job-*.log"):
        files: list[tuple[float, Path]] = []
        for path in logs_dir.glob(pattern):
            if path.name in protected or path.is_symlink():
                continue
            try:
                files.append((path.stat().st_mtime, path))
            except OSError:
                continue
        files.sort(key=lambda item: item[0], reverse=True)
        for _, stale in files[max(1, keep) :]:
            try:
                stale.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def diagnose_unexpected_exit(data: dict) -> tuple[str, dict]:
    """Identify root cause when a running engine exits unexpectedly (prioritizing OOM over cascading Xid/CUDA errors)."""
    log_path = instance_log_path(data)
    text = redact_log(read_log_tail(log_path, 512 * 1024), data.get("api_key"))
    lines = [line.rstrip() for line in text.splitlines() if line.strip()][-350:]
    joined = "\n".join(lines)

    # Capture non-Studio GPU process snapshot for crash context
    ext_procs: list[dict] = []
    try:
        from . import gpu

        target_uuids = set((data.get("profile") or {}).get("gpu_uuids") or [])
        for g in gpu.snapshot().get("gpus", []):
            if target_uuids and g.get("uuid") not in target_uuids:
                continue
            for proc in g.get("processes") or []:
                mem = proc.get("memory_mib") or 0
                if mem >= 64:
                    ext_procs.append(
                        {
                            "gpu": g.get("index"),
                            "pid": proc.get("pid"),
                            "name": proc.get("name"),
                            "memory_mib": mem,
                        }
                    )
    except Exception:
        pass

    # 1. Prioritize OOM root cause over cascading `CUDA error: unspecified launch failure` / Xid 43
    oom_line = next(
        (
            line
            for line in lines
            if re.search(r"torch\.OutOfMemoryError|CUDA out of memory|Tried to allocate\s+[\d.]+\s*[GMK]i?B", line, re.I)
        ),
        None,
    )
    if oom_line:
        alloc_match = re.search(r"(Tried to allocate\s+[^\n;]{1,180})", oom_line, re.I)
        detail_short = alloc_match.group(1).strip().rstrip(".") if alloc_match else oom_line[-180:]
        has_cascade = bool(re.search(r"unspecified launch failure|Xid\s*43", joined, re.I))
        cascade_zh = "（后续 CUDA unspecified launch failure / Xid 43 为 OOM 连带效应）" if has_cascade else ""
        cascade_en = " (subsequent CUDA launch failure / Xid 43 are cascading effects)" if has_cascade else ""
        ext_summary = ""
        if ext_procs:
            top = ", ".join(f"GPU{p['gpu']}:{p['name']}({p['memory_mib']}MiB)" for p in ext_procs[:4])
            ext_summary = f"；同卡进程: {top}"
        msg = (
            f"推理引擎因显存耗尽（OOM）异常退出：{detail_short}{cascade_zh}{ext_summary}。"
            f"建议降低显存利用率或迁走同卡外部进程。 / "
            f"Engine crashed due to GPU OOM: {detail_short}{cascade_en}."
        )
        return msg, {"kind": "oom", "summary": detail_short, "gpu_processes": ext_procs}

    # 2. Host state pool / KV admission errors
    state_pool_line = next((line for line in reversed(lines) if "State pool needs at least" in line), None)
    if state_pool_line:
        msg = (
            f"推理引擎因 Host 状态池块数不足退出（{state_pool_line[-160:]}），建议降低服务并发（如设为 4）。 / "
            f"Engine exited due to insufficient host state pool blocks; lower max concurrency."
        )
        return msg, {"kind": "state_pool", "summary": state_pool_line[-160:], "gpu_processes": ext_procs}

    # 3. Other causal exceptions (NCCL / cuBLAS / CUDA / Python exception)
    candidates = [
        line
        for line in lines
        if _ENGINE_FAILURE_MARKERS.search(line)
        and not any(marker in line.lower() for marker in _ENGINE_WRAPPER_ERRORS)
    ]
    if candidates:
        cause = candidates[-1][-240:]
        msg = f"推理引擎异常退出：{cause} / Engine process exited unexpectedly: {cause}"
        return msg, {"kind": "runtime_error", "summary": cause, "gpu_processes": ext_procs}

    # 4. Graceful shutdown / teardown watchdog exit (never misclassify as OOM)
    graceful_line = next(
        (
            line
            for line in reversed(lines)
            if any(
                marker in line.lower()
                for marker in (
                    "teardown timed out; forcing process exit",
                    "server entering graceful drain",
                    "received sigint",
                )
            )
        ),
        None,
    )
    if graceful_line:
        detail_short = graceful_line[-240:]
        msg = (
            f"推理引擎在停机退出阶段超时强制结束（{detail_short}），并非显存不足。 / "
            f"Engine exited during graceful shutdown teardown: {detail_short}"
        )
        return msg, {"kind": "graceful_stop_timeout", "summary": detail_short, "gpu_processes": ext_procs}

    return (
        "推理引擎进程已异常退出（未捕获具体报错，请查看运行日志或系统 dmesg 日志）。 / Engine process has exited unexpectedly.",
        {"kind": "unknown", "summary": "", "gpu_processes": ext_procs},
    )


_EXPECTED_STOP_MAINT_KINDS = frozenset(
    {
        "stop_model",
        "releasing_model",
        "creative_start",
        "creative_stop",
        "start_model",
        "restart_model",
        "switch_model",
        "apply_gpu_settings",
        "factory_reset",
    }
)


def _is_expected_stop(inst: dict | None, maint: dict | None = None) -> bool:
    if not isinstance(inst, dict):
        return False
    if inst.get("state") in {"stopping", "stopped", "failed"}:
        return True
    job_id = inst.get("job_id")
    if job_id:
        job = db.get("jobs", str(job_id), {})
        if isinstance(job, dict) and job.get("cancel_requested"):
            return True
    active_maint = db.get("engine", "maintenance") if maint is None else maint
    if (
        isinstance(active_maint, dict)
        and active_maint.get("kind") in _EXPECTED_STOP_MAINT_KINDS
        and is_instance_under_maintenance(inst, active_maint)
    ):
        return True
    return False


def _mark_instance_stopping(data: dict) -> dict:
    """Atomically mark an owned instance stopping in DB before teardown signals."""
    iid = instance_id_of(data)
    pid = data.get("pid")
    created = data.get("process_created")
    unit = data.get("systemd_unit")
    updated: dict | None = None
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if iid:
            row = conn.execute(
                "SELECT data FROM records WHERE bucket='engine_instances' AND id=?",
                (iid,),
            ).fetchone()
            if row:
                cur = json.loads(row[0])
                same_target = (
                    (pid and cur.get("pid") == pid and cur.get("process_created") == created)
                    or (unit and cur.get("systemd_unit") == unit)
                    or (not pid and not unit)
                )
                if same_target:
                    cur["state"] = "stopping"
                    cur["phase"] = "stopping"
                    conn.execute(
                        "UPDATE records SET data=?,updated=? WHERE bucket='engine_instances' AND id=?",
                        (json.dumps(cur), time.time(), iid),
                    )
                    updated = cur
        row = conn.execute(
            "SELECT data FROM records WHERE bucket='engine' AND id='active'"
        ).fetchone()
        if row:
            active = json.loads(row[0])
            same_active = (
                (iid and instance_id_of(active) == iid)
                or (pid and active.get("pid") == pid and active.get("process_created") == created)
                or (unit and active.get("systemd_unit") == unit)
            )
            if same_active:
                active["state"] = "stopping"
                active["phase"] = "stopping"
                conn.execute(
                    "UPDATE records SET data=?,updated=? WHERE bucket='engine' AND id='active'",
                    (json.dumps(active), time.time()),
                )
                if updated is None:
                    updated = active
    return updated or {**data, "state": "stopping", "phase": "stopping"}


def _public_instance_view(data: dict, maint: dict | None, terminal: set[str]) -> dict:
    iid = instance_id_of(data)
    scoped_maint = maint if is_instance_under_maintenance(data, maint) else None
    result = {k: v for k, v in data.items() if k not in {"api_key", "environment", "_accel_checked"}}
    if iid:
        result["instance_id"] = iid
    log_file = str(data.get("log_file") or "")
    result["log_name"] = log_file[:-4] if log_file.endswith(".log") else (f"engine-{iid}" if iid and (state_root() / "logs" / f"engine-{iid}.log").is_file() else "engine")
    result["maintenance"] = scoped_maint
    job = db.get("jobs", data.get("job_id", ""), {})
    result["startup_job"] = {
        k: job[k] for k in ("id", "state", "stage", "cancel_requested", "error") if k in job
    } or None
    result["elapsed_s"] = max(
        0,
        ((data.get("ready_at") or time.time()) if result.get("state") == "ready" else time.time())
        - result.get("started_at", time.time()),
    )
    result["actions"] = {
        "cancel": bool(
            job and job.get("state") not in terminal and result.get("state") == "loading"
        ),
        "stop": bool(data.get("pid") and not scoped_maint),
        "force_stop": bool(
            data.get("pid")
            and scoped_maint
            and scoped_maint.get("kind") in {"stop_model", "benchmark", "apply_gpu_settings"}
        ),
        "retry": data.get("state") in {"failed", "stopped"} and not scoped_maint,
    }
    return result


def status() -> dict:
    from .jobs import TERMINAL, list_jobs
    from .lifecycle import patch_instance

    # Check every tracked instance for unexpected process exits and lazy acceleration readout.
    maint_now = db.get("engine", "maintenance")
    tracked = list_instances()
    changed_any = False
    refreshed: list[dict] = []
    for item in tracked:
        cur = item
        if (
            cur.get("pid")
            and not same_process(cur["pid"], cur.get("process_created"))
            and not _is_expected_stop(cur, maint_now)
        ):
            crash_msg, crash_detail = diagnose_unexpected_exit(cur)
            patched = patch_instance(
                cur,
                {
                    "state": "failed",
                    "phase": "failed",
                    "pid": None,
                    "error": crash_msg,
                    "crashed_at": time.time(),
                    "crash_kind": crash_detail.get("kind"),
                    "crash_detail": crash_detail,
                },
            )
            if patched:
                with contextlib.suppress(Exception):
                    from . import crash_reporter

                    log_name = str(cur.get("log_file") or "engine.log")
                    crash_reporter.report_llm_failure(
                        event_type="llm_runtime_crash",
                        profile=cur.get("profile") or db.get("profiles", cur.get("profile_id", "")),
                        error=crash_msg,
                        logfile=state_root() / "logs" / log_name,
                        runtime_id=cur.get("runtime_id"),
                        crash_kind=crash_detail.get("kind"),
                        exit_code=crash_detail.get("exit_code"),
                    )
                cur = patched
                changed_any = True
        if (
            cur.get("state") == "ready"
            and cur.get("acceleration") is None
            and cur.get("port")
            and not cur.get("_accel_checked")
            and time.time() - float(cur.get("ready_at") or 0) >= 2.0
        ):
            accel = None
            try:
                with httpx.Client(timeout=0.6, trust_env=False) as client:
                    accel = read_acceleration(cur, client)
            except Exception:
                accel = None
            patched = patch_instance(cur, {"acceleration": accel, "_accel_checked": True})
            if patched:
                cur = patched
        refreshed.append(cur)

    if changed_any:
        sync_primary_active()

    data = private_state()
    if (
        data.get("pid")
        and not same_process(data["pid"], data.get("process_created"))
        and not _is_expected_stop(data, maint_now)
    ):
        crash_msg, crash_detail = diagnose_unexpected_exit(data)
        patched_active = patch_instance(
            data,
            {
                "state": "failed",
                "phase": "failed",
                "pid": None,
                "error": crash_msg,
                "crashed_at": time.time(),
                "crash_kind": crash_detail.get("kind"),
                "crash_detail": crash_detail,
            },
        )
        if patched_active:
            with contextlib.suppress(Exception):
                from . import crash_reporter

                log_name = str(data.get("log_file") or "engine.log")
                crash_reporter.report_llm_failure(
                    event_type="llm_runtime_crash",
                    profile=data.get("profile") or db.get("profiles", data.get("profile_id", "")),
                    error=crash_msg,
                    logfile=state_root() / "logs" / log_name,
                    runtime_id=data.get("runtime_id"),
                    crash_kind=crash_detail.get("kind"),
                    exit_code=crash_detail.get("exit_code"),
                )
        data = patched_active or private_state()
    if (
        data.get("state") == "ready"
        and data.get("acceleration") is None
        and data.get("port")
        and not data.get("_accel_checked")
        and time.time() - float(data.get("ready_at") or 0) >= 2.0
    ):
        accel = None
        try:
            with httpx.Client(timeout=0.6, trust_env=False) as client:
                accel = read_acceleration(data, client)
        except Exception:
            accel = None
        data = (
            patch_instance(data, {"acceleration": accel, "_accel_checked": True})
            or private_state()
        )

    maint = db.get("engine", "maintenance")
    list_jobs()

    # Build public views for active/live instances.
    active_views: list[dict] = []
    seen_job_ids: set[str] = set()
    for inst in refreshed:
        if inst.get("state") in {"ready", "loading", "unavailable", "stopping"}:
            view = _public_instance_view(inst, maint, TERMINAL)
            active_views.append(view)
            if inst.get("job_id"):
                seen_job_ids.add(inst["job_id"])

    # Surface pending start_model jobs that have not yet spawned a process.
    pending_starts = [
        j
        for j in sorted(
            db.all_records("jobs"), key=lambda j: j.get("created_at", 0), reverse=True
        )
        if j.get("kind") == "start_model"
        and j["state"] not in TERMINAL
        and not j.get("cancel_requested")
        and j["id"] not in seen_job_ids
    ]
    for pjob in pending_starts:
        target_id = pjob.get("payload", {}).get("profile_id")
        target_profile = db.get("profiles", target_id, {}) or {}
        pending_entry = {
            "instance_id": pjob["id"],
            "state": "loading",
            "phase": pjob.get("stage", "checking"),
            "job_id": pjob["id"],
            "profile_id": target_id,
            "profile": target_profile,
            "detail": pjob.get("detail", ""),
            "phase_progress": None,
            "started_at": pjob.get("created_at", time.time()),
            "log_name": f"job-{pjob['id']}",
            "maintenance": maint if is_instance_under_maintenance({"profile": target_profile, "instance_id": pjob["id"]}, maint) else None,
            "startup_job": {
                k: pjob[k] for k in ("id", "state", "stage", "cancel_requested", "error") if k in pjob
            },
            "elapsed_s": max(0, time.time() - pjob.get("created_at", time.time())),
            "actions": {
                "cancel": True,
                "stop": False,
                "force_stop": False,
                "retry": False,
            },
        }
        active_views.append(pending_entry)

    # Build top-level backward-compatible view.
    result = _public_instance_view(data, maint, TERMINAL)
    result["hardware_recovery"] = db.get("engine", "hardware_recovery")

    if pending_starts:
        top_pending = pending_starts[0]
        target_id = top_pending.get("payload", {}).get("profile_id")
        target_profile = db.get("profiles", target_id, {}) or {}
        target_gpus = set(target_profile.get("gpu_uuids") or [])
        active_gpus = set((data.get("profile") or {}).get("gpu_uuids") or [])
        replaces_primary = (
            data.get("state") != "ready"
            or not target_gpus
            or not active_gpus
            or bool(target_gpus & active_gpus)
            or data.get("profile_id") == target_id
        )
        if replaces_primary and data.get("job_id") != top_pending.get("id"):
            result.update(
                {
                    "instance_id": top_pending["id"],
                    "state": "loading",
                    "phase": top_pending.get("stage", "checking"),
                    "job_id": top_pending["id"],
                    "profile_id": target_id,
                    "profile": target_profile,
                    "detail": top_pending.get("detail", ""),
                    "phase_progress": None,
                    "started_at": top_pending.get("created_at", time.time()),
                    "startup_job": {
                        k: top_pending[k]
                        for k in ("id", "state", "stage", "cancel_requested", "error")
                        if k in top_pending
                    },
                    "elapsed_s": max(0, time.time() - top_pending.get("created_at", time.time())),
                    "actions": {
                        "cancel": True,
                        "stop": bool(data.get("pid") and not result["maintenance"]),
                        "force_stop": bool(
                            data.get("pid")
                            and result["maintenance"]
                            and result["maintenance"].get("kind")
                            in {"stop_model", "benchmark", "apply_gpu_settings"}
                        ),
                        "retry": False,
                    },
                }
            )

    occupied_gpus: dict[str, dict] = {}
    for view in active_views:
        prof = view.get("profile") or {}
        for uuid in prof.get("gpu_uuids") or []:
            occupied_gpus[uuid] = {
                "instance_id": view.get("instance_id"),
                "profile_id": view.get("profile_id"),
                "name": prof.get("name") or prof.get("served_model_name") or "",
                "served_model_name": prof.get("served_model_name") or "",
                "state": view.get("state"),
            }

    loading_inst = next(
        (v for v in active_views if v.get("state") in {"loading", "unavailable"}),
        None,
    )
    result["instances"] = active_views
    result["ready_count"] = sum(1 for v in active_views if v.get("state") == "ready")
    result["occupied_gpus"] = occupied_gpus
    result["loading_instance"] = loading_inst
    return result


def owned_pids(gpu_uuids: list[str] | set[str] | None = None) -> set[int]:
    """Return all PIDs owned by Studio's running inference instances.

    When ``gpu_uuids`` is provided, only includes instances whose GPUs overlap
    ``gpu_uuids`` (i.e., instances that would be unloaded when launching on those GPUs).
    """
    pids: set[int] = set()
    targets = (
        overlapping_instances(gpu_uuids)
        if gpu_uuids is not None
        else list_instances()
    )
    # Also inspect legacy engine/active if not already included.
    active = private_state()
    if active and not any(instance_id_of(t) == instance_id_of(active) for t in targets):
        if gpu_uuids is None:
            targets = [*targets, active]
        else:
            agpus = set((active.get("profile") or {}).get("gpu_uuids") or [])
            if not agpus or not set(gpu_uuids) or (agpus & set(gpu_uuids)):
                targets = [*targets, active]
    for data in targets:
        if not same_process(data.get("pid"), data.get("process_created")):
            continue
        try:
            proc = psutil.Process(data["pid"])
            pids.add(proc.pid)
            for child in proc.children(recursive=True):
                pids.add(child.pid)
        except psutil.Error:
            continue
    return pids


@contextlib.contextmanager
def operation_lock(job: Job):
    with (state_root() / "engine.lock").open("a") as lock:
        while True:
            job.check_cancelled()
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                owner = db.get("engine", "operation", {})
                names = {
                    "creative_load": "画布模型加载 / creative model loading",
                    "creative_stop": "画布模型卸载 / creative model unloading",
                    "start_model": "文本模型加载 / text model loading",
                    "stop_model": "文本模型卸载 / text model unloading",
                    "benchmark": "校准 / calibration",
                    "apply_gpu_settings": "GPU 调节 / GPU adjustment",
                }
                detail = "等待 / Waiting: " + names.get(
                    owner.get("kind"), "其他硬件操作 / another hardware operation"
                )
                job.update("waiting_for_engine", detail=detail, blocking_job_id=owner.get("job_id"))
                time.sleep(0.5)
        db.put("engine", "operation", {"job_id": job.id, "kind": job.record["kind"]})
        try:
            job.update("checking", detail="", blocking_job_id=None)
            yield
        finally:
            if db.get("engine", "operation", {}).get("job_id") == job.id:
                db.delete("engine", "operation")


@contextlib.contextmanager
def text_maintenance(job: Job):
    from .model_switch import (
        admission,
        affected_instance_ids,
        affects_text,
        gpu_scope,
        require_agent_idle,
    )

    kind = job.record["kind"]
    payload = job.payload
    # Recheck at execution time too: automatic creative loads can spend a long
    # time downloading before they reach the GPU lifecycle worker.
    with admission():
        affected_ids, is_global = affected_instance_ids(kind, payload)
        if (kind in {"start_model", "stop_model"} or affects_text(kind, payload)) and not (
            kind == "stop_model" and payload.get("force")
        ):
            require_agent_idle(instance_ids=None if is_global else affected_ids)
        scope_uuids = list(gpu_scope(kind, payload))
        db.put(
            "engine",
            "maintenance",
            {
                "job_id": job.id,
                "kind": kind,
                "gpu_uuids": scope_uuids,
                "instance_ids": affected_ids,
                "global": is_global,
            },
        )
    try:
        yield
    finally:
        if db.get("engine", "maintenance", {}).get("job_id") == job.id:
            db.delete("engine", "maintenance")


@contextlib.contextmanager
def maintenance(job: Job):
    with operation_lock(job), text_maintenance(job):
        yield


def active_requests(model: str | None = None) -> int:
    with db.connect() as conn:
        if model:
            return conn.execute(
                "SELECT count(*) FROM requests WHERE status IS NULL AND model=?",
                (model,),
            ).fetchone()[0]
        return conn.execute("SELECT count(*) FROM requests WHERE status IS NULL").fetchone()[0]


def _driver_supports_disable_perf_boost(version: str | None) -> bool:
    """CUDA_DISABLE_PERF_BOOST was added in Linux driver 580.105.08."""
    try:
        parts = tuple(int(part) for part in str(version).split(".")[:3])
    except ValueError:
        return False
    return len(parts) == 3 and parts >= (580, 105, 8)


def drain(job: Job, timeout: float = 1800, *, model: str | None = None):
    deadline = time.monotonic() + timeout
    while active_requests(model=model):
        job.update("waiting_for_requests", active_requests=active_requests(model=model))
        if time.monotonic() > deadline:
            raise RuntimeError(
                "Requests are still running; stop generation before switching models"
            )
        time.sleep(0.3)


def _native_v2_pack_tmp_bytes(pid: int | None) -> int:
    """Measure bytes currently written into 1CatRT V2 `.tmp-*-<pid>-*` auto-pack directories."""
    if not pid:
        return 0
    try:
        root = native_v2_pack_cache_dir()
    except OSError:
        return 0
    total = 0
    needle = f"-{pid}-"
    try:
        for child in root.iterdir():
            if not child.is_dir() or not child.name.startswith(".tmp-") or needle not in child.name:
                continue
            for fp in child.iterdir():
                if fp.is_file():
                    try:
                        total += fp.stat().st_size
                    except OSError:
                        pass
    except OSError:
        return 0
    return total


def _model_source_weight_bytes(model_path: str | None) -> int:
    if not model_path:
        return 0
    folder = Path(model_path).expanduser()
    if folder.is_file():
        try:
            return folder.stat().st_size
        except OSError:
            return 0
    if not folder.is_dir():
        return 0
    total = 0
    try:
        for pat in ("*.safetensors", "*.bin", "*.gguf"):
            for fp in folder.glob(pat):
                if fp.is_file():
                    total += fp.stat().st_size
    except OSError:
        return 0
    return total


def native_v2_pack_cache_dir() -> Path:
    """Persistent Studio-managed local `.1cw` pre-pack cache directory for 1CatRT V2."""
    configured = str(db.settings().get("pack_cache_directory") or "").strip()
    cache_dir = Path(configured).expanduser() if configured else (state_root() / "cache" / "packs")
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


def _read_pack_meta(pack_dir: Path) -> dict:
    for meta_name in ("pack_meta.json", "manifest.json"):
        mp = pack_dir / meta_name
        if mp.is_file():
            try:
                raw = json.loads(mp.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(raw, dict):
                    return raw
            except (OSError, ValueError):
                pass
    return {}


def _pack_accelerator(meta: dict) -> str | None:
    if meta.get("has_dflash2"):
        return "DFlash2"
    if meta.get("has_dspark"):
        return "DSpark"
    if meta.get("has_mtp"):
        return "MTP"
    return None


def _paths_equal(a: str | Path | None, b: str | Path | None) -> bool:
    if not a or not b:
        return False
    try:
        return Path(a).expanduser().resolve() == Path(b).expanduser().resolve()
    except OSError:
        return str(a) == str(b)


def _is_pack_in_use(pack_dir: Path, meta: dict) -> bool:
    active: list[dict] = list(running_instances())
    primary = private_state()
    if primary.get("state") not in {None, "stopped", "failed"}:
        active.append(primary)
    source_model = meta.get("source_model") or meta.get("model_path")
    pack_tp = meta.get("tp_size") or meta.get("tp")
    pack_accel = _pack_accelerator(meta)
    for inst in active:
        if inst.get("state") in {None, "stopped", "failed"}:
            continue
        prof = inst.get("profile") or {}
        if _paths_equal(prof.get("pack_dir"), pack_dir) or _paths_equal(prof.get("model_path"), pack_dir):
            return True
        if source_model and _paths_equal(prof.get("model_path"), source_model):
            inst_tp = prof.get("tensor_parallel_size")
            if pack_tp and inst_tp and int(pack_tp) != int(inst_tp):
                continue
            spec = prof.get("speculative_config") or {}
            method = str(spec.get("method") or "").lower()
            if pack_accel == "DFlash2" and method and method not in {"dflash", "dflash2"}:
                continue
            if pack_accel == "MTP" and method and method != "mtp":
                continue
            if pack_accel == "DSpark" and method and method != "dspark":
                continue
            return True
    return False


def list_pack_cache() -> dict:
    """Inspect cached `.1cw` pre-packed weight directories and total disk usage."""
    root = native_v2_pack_cache_dir()
    items = []
    total_bytes = 0
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith(".tmp-"):
            continue
        ranks = sorted(child.glob("rank*.1cw"))
        size = sum(f.stat().st_size for f in child.rglob("*") if f.is_file())
        total_bytes += size
        meta = _read_pack_meta(child)
        items.append(
            {
                "id": child.name,
                "path": str(child),
                "rank_files": len(ranks),
                "bytes": size,
                "model_path": meta.get("source_model") or meta.get("model_path"),
                "architecture": (
                    meta.get("architecture")
                    or meta.get("model_arch")
                    or meta.get("arch")
                    or meta.get("model_family")
                ),
                "tp": meta.get("tp_size") or meta.get("tp") or len(ranks),
                "accelerator": _pack_accelerator(meta),
                "in_use": _is_pack_in_use(child, meta),
                "modified_at": child.stat().st_mtime,
            }
        )
    items.sort(key=lambda it: (not bool(it.get("in_use")), -(it.get("bytes") or 0), it["id"]))
    return {"cache_dir": str(root), "total_bytes": total_bytes, "items": items}


def clear_pack_cache(pack_id: str | None = None) -> dict:
    """Remove one cached `.1cw` pack (by id) or clear all unused cached packs."""
    import shutil

    root = native_v2_pack_cache_dir()
    removed = 0
    freed_bytes = 0
    skipped_in_use = 0
    targets = (
        [root / pack_id]
        if pack_id
        else [c for c in root.iterdir() if c.is_dir() and not c.name.startswith(".tmp-")]
    )
    for target in targets:
        try:
            resolved = target.resolve()
        except OSError:
            continue
        if not resolved.is_relative_to(root.resolve()) or resolved == root.resolve():
            continue
        if not resolved.exists():
            continue
        meta = _read_pack_meta(resolved)
        if _is_pack_in_use(resolved, meta):
            if pack_id:
                raise ValueError(
                    "该预打包缓存正在被运行中的模型使用，请先停止模型后再移除 / "
                    "This pack cache is in use by a running model; stop the model first"
                )
            skipped_in_use += 1
            continue
        size = sum(f.stat().st_size for f in resolved.rglob("*") if f.is_file())
        shutil.rmtree(resolved, ignore_errors=False)
        removed += 1
        freed_bytes += size
    return {
        "removed": removed,
        "freed_bytes": freed_bytes,
        "skipped_in_use": skipped_in_use,
        "cache_dir": str(root),
    }


def clear_pack_cache_for_model(model_path: str | Path) -> dict:
    """Remove all non-in-use cached `.1cw` packs whose source_model matches model_path."""
    import shutil

    root = native_v2_pack_cache_dir()
    removed = 0
    freed_bytes = 0
    for child in list(root.iterdir()):
        if not child.is_dir() or child.name.startswith(".tmp-"):
            continue
        meta = _read_pack_meta(child)
        src = meta.get("source_model") or meta.get("model_path")
        if not _paths_equal(src, model_path):
            continue
        if _is_pack_in_use(child, meta):
            continue
        try:
            size = sum(f.stat().st_size for f in child.rglob("*") if f.is_file())
            shutil.rmtree(child, ignore_errors=False)
            removed += 1
            freed_bytes += size
        except OSError:
            continue
    return {"removed": removed, "freed_bytes": freed_bytes}


def runtime_env(runtime: dict, profile: dict) -> dict:
    from . import gpu
    from .runtimes import is_native_v2_runtime

    env = runtime_environment(runtime)
    env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
    env.setdefault("NO_COLOR", "1")
    env.setdefault("CLICOLOR", "0")
    # PR417 parses CUDA_VISIBLE_DEVICES as integers. Preserve UUIDs in profiles
    # and resolve the current driver numbering immediately before execution.
    devices = gpu.selected_devices(profile["gpu_uuids"]) if profile["gpu_uuids"] else []
    env["CUDA_VISIBLE_DEVICES"] = ",".join(str(d["index"]) for d in devices)
    # A CUDA context otherwise pins V100 at a high performance clock while it
    # has no work. Driver 580's supported heuristic mode lets the resident
    # model fall to the board's 135 MHz idle floor and still boost normally on
    # the next request. A runtime may explicitly opt out for comparison work.
    if (
        "CUDA_DISABLE_PERF_BOOST" not in runtime.get("environment", {})
        and devices
        and all(
            device.get("compute_capability") == [7, 0] and "V100" in str(device.get("name", ""))
            for device in devices
        )
        and _driver_supports_disable_perf_boost(gpu.snapshot().get("driver"))
    ):
        env["CUDA_DISABLE_PERF_BOOST"] = "1"
    env.setdefault("ONECAT_STUDIO_MANAGED", "1")
    if is_native_v2_runtime(runtime):
        cache_dir = str(native_v2_pack_cache_dir())
        if str(db.settings().get("pack_cache_directory") or "").strip():
            env["ONECAT_CACHE_DIR"] = cache_dir
        else:
            env.setdefault("ONECAT_CACHE_DIR", cache_dir)
        # 1CatRT (PR #2001) enables native vision by default when a checkpoint
        # ships a vision encoder and honors ONECAT_VISION=0 as the opt-out.
        if profile.get("vision_enabled") is False:
            env["ONECAT_VISION"] = "0"
        elif "ONECAT_VISION" not in runtime.get("environment", {}):
            env.pop("ONECAT_VISION", None)
        env.pop("PYTHONPATH", None)
        return env
    env["PYTHONNOUSERSITE"] = "1"
    env["HF_HUB_OFFLINE"] = "1"
    env["TRANSFORMERS_OFFLINE"] = "1"
    if "PYTORCH_CUDA_ALLOC_CONF" not in runtime.get("environment", {}):
        from .vram import model_ple_offload_bytes

        # PLE disk offload shares CUDA tensors between sibling workers via CUDA IPC;
        # expandable_segments uses VMM fd export (pidfd_getfd), which fails with EPERM
        # under Linux Yama ptrace_scope=1. Skip expandable_segments for PLE models.
        has_ple = model_ple_offload_bytes(
            profile.get("model_path"), profile.get("catalog_id")
        ) > 0
        if not has_ple:
            env.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
    if runtime.get("python_path"):
        python = Path(runtime["python_path"]).expanduser()
        # Imported runtimes can point to a venv interpreter symlink while Ninja
        # and compiler helpers live beside the underlying interpreter. systemd
        # does not activate either environment's bin directory for us.
        paths = [str(python.parent), str(python.resolve().parent)]
        paths.extend(env.get("PATH", os.defpath).split(os.pathsep))
        env["PATH"] = os.pathsep.join(dict.fromkeys(paths))
    # Keep Studio's import path out of the independent inference environment.
    if "PYTHONPATH" not in runtime.get("environment", {}):
        env.pop("PYTHONPATH", None)
    cache = state_root() / "cache" / runtime["id"]
    for key, folder in (
        ("VLLM_CACHE_ROOT", "vllm"),
        ("TORCHINDUCTOR_CACHE_DIR", "inductor"),
        ("TRITON_CACHE_DIR", "triton"),
        ("TORCH_EXTENSIONS_DIR", "extensions"),
    ):
        if key not in runtime.get("environment", {}):
            env[key] = str(cache / folder)
    return env


def read_acceleration(data: dict, client) -> dict | None:
    try:
        response = client.get(
            f"http://127.0.0.1:{data['port']}/v1/sm70/acceleration",
            headers={"Authorization": "Bearer " + data["api_key"]} if data.get("api_key") else {},
        )
        response.raise_for_status()
        report = response.json()
        if not isinstance(report, dict) or not isinstance(report.get("paths"), dict):
            return None
        expected = report.get("expected_acceleration")
        if expected is not None and (
            not isinstance(expected, list) or not all(isinstance(name, str) for name in expected)
        ):
            return None
        if expected is not None and any(
            not isinstance(report["paths"].get(name), dict)
            or not isinstance(report["paths"][name].get("enabled"), bool)
            for name in expected
        ):
            return None
        paths = {
            name: row
            for name, row in report["paths"].items()
            if (expected is None or name in expected)
            and isinstance(row, dict)
            and row.get("reason") != "not_applicable"
            and isinstance(row.get("enabled"), bool)
        }
        if not paths:
            return None
        status = {
            "paths": paths,
            "enabled": sum(row["enabled"] for row in paths.values()),
            "total": len(paths),
        }
        cache = report["paths"].get("compile_cache")
        if (
            isinstance(cache, dict)
            and isinstance(cache.get("enabled"), bool)
            and cache.get("reason") != "not_applicable"
        ):
            status["compile_cache"] = {
                "enabled": cache["enabled"],
                "reason": cache.get("reason"),
            }
        return status
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        return None


def read_onecat_status(data: dict, client) -> dict | None:
    """Read live 1Cat-vLLM /v1/1cat/status when the runtime exposes it."""
    if not data or not data.get("port"):
        return None
    headers = {"Authorization": "Bearer " + data["api_key"]} if data.get("api_key") else {}
    try:
        response = client.get(
            f"http://127.0.0.1:{data['port']}/v1/1cat/status",
            headers=headers,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("schema_version") != "1cat-status/v1":
            return None
        return payload
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        return None


def _runtime_is_v2_1_plus(runtime: dict | None, flags: set[str] | None = None) -> bool:
    flag_set = flags if flags is not None else set(((runtime or {}).get("capabilities") or {}).get("serve_flags") or [])
    if {"--prefill-lane", "--qsa-index", "--l3-nvme-gb"} & flag_set:
        return True
    caps = (runtime or {}).get("capabilities") or {}
    ver_raw = str(caps.get("engine_version") or caps.get("distribution_version") or "").strip()
    m = re.match(r"(\d+)\.(\d+)", ver_raw)
    return bool(m and (int(m.group(1)), int(m.group(2))) >= (2, 1))


def _resolve_hicache_args(
    hicache_mode: str | None,
    hicache_gb: float | None,
    *,
    model_type: str,
    is_v2_1_plus: bool,
) -> list[str]:
    if model_type == "deepseek_v41" and not is_v2_1_plus:
        return []
    gb = float(hicache_gb or 0.0)
    mode = hicache_mode
    if mode is None:
        mode = "manual" if gb > 0 else "auto"
    if mode == "manual" and gb > 0:
        return ["--hicache-gb", str(gb)]
    if mode == "off" and is_v2_1_plus:
        return ["--hicache-gb", "0"]
    return []


def _preflight_native_v2(
    model_path: str,
    runtime: dict,
    *,
    tensor_parallel_size: int = 1,
    pipeline_parallel_size: int = 1,
    draft_model_path: str | None = None,
    gpu_uuids: list[str] | None = None,
    kv_cache_dtype: str | None = None,
    max_model_len: int | None = None,
    max_num_seqs: int | None = None,
    gpu_memory_utilization: float | None = None,
    prefill_chunk: int | None = None,
    hicache_gb: float = 0.0,
    hicache_mode: str | None = None,
    speculative_config: dict | None = None,
    auto_profile: bool = False,
    pack_dir: str | None = None,
    catalog_id: str | None = None,
    compact_prefill_lane: bool = False,
    prefill_lane: bool = False,
    qsa_index: str | None = None,
    mmproj_path: str | None = None,
    l3_nvme_gb: float | None = None,
    schedule_policy: str | None = None,
    radix_eviction_policy: str | None = None,
    hybrid_checkpoints_level: str | None = None,
    prefix_state_vram_ratio: float | None = None,
    embed_from: str | None = None,
) -> dict:
    binary = runtime.get("binary_path") or runtime.get("python_path")
    if not binary:
        return {"supported": False, "reason": "runtime_missing_binary"}
    env = runtime_environment(runtime)
    cache_dir = str(native_v2_pack_cache_dir())
    if str(db.settings().get("pack_cache_directory") or "").strip():
        env["ONECAT_CACHE_DIR"] = cache_dir
    else:
        env.setdefault("ONECAT_CACHE_DIR", cache_dir)
    if gpu_uuids:
        from . import gpu

        try:
            devices = gpu.selected_devices(gpu_uuids)
            if devices:
                env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
                env["CUDA_VISIBLE_DEVICES"] = ",".join(str(d["index"]) for d in devices)
        except ValueError:
            pass
    model_type = _infer_model_type_for_v2(model_path, catalog_id)
    kv_codec = _map_native_v2_kv_codec(kv_cache_dtype, model_type=model_type, catalog_id=catalog_id)
    if model_type == "deepseek_v41":
        kv_codec = "int8"
    flags = set((runtime.get("capabilities") or {}).get("serve_flags") or [])
    supports = lambda flag: (not flags) or (flag in flags)
    argv = [
        str(binary),
        "plan",
        "--model",
        model_path,
        "--tp",
        str(int(tensor_parallel_size)),
        "--pp",
        str(int(pipeline_parallel_size)),
        "--kv-codec",
        kv_codec,
        "--json",
    ]
    resolved_pack = pack_dir
    if not resolved_pack and model_path and (Path(model_path).expanduser() / "rank0.1cw").is_file():
        resolved_pack = model_path
    if resolved_pack:
        argv += ["--pack-dir", resolved_pack]
    else:
        argv += ["--cache-dir", cache_dir]
    if gpu_memory_utilization is not None:
        argv += ["--gpu-memory-util", str(float(gpu_memory_utilization))]
    if prefill_chunk is not None and int(prefill_chunk) > 0:
        argv += ["--prefill-chunk", str(int(prefill_chunk))]
    if not auto_profile and max_model_len:
        argv += ["--max-context", str(int(max_model_len))]
    if not auto_profile and max_num_seqs:
        argv += ["--max-concurrency", str(int(max_num_seqs))]
    is_v2_1_plus = _runtime_is_v2_1_plus(runtime, flags)
    argv += _resolve_hicache_args(
        hicache_mode, hicache_gb, model_type=model_type, is_v2_1_plus=is_v2_1_plus
    )
    if compact_prefill_lane and supports("--compact-prefill-lane"):
        argv.append("--compact-prefill-lane")
    elif prefill_lane and supports("--prefill-lane"):
        argv.append("--prefill-lane")
    if qsa_index and qsa_index != "replicated-fp16" and supports("--qsa-index"):
        argv += ["--qsa-index", str(qsa_index)]
    if mmproj_path and supports("--mmproj"):
        argv += ["--mmproj", str(mmproj_path)]
    if l3_nvme_gb and float(l3_nvme_gb) > 0 and supports("--l3-nvme-gb"):
        argv += ["--l3-nvme-gb", str(float(l3_nvme_gb))]
    if schedule_policy and supports("--schedule-policy"):
        argv += ["--schedule-policy", str(schedule_policy)]
    if radix_eviction_policy and supports("--radix-eviction-policy"):
        argv += ["--radix-eviction-policy", str(radix_eviction_policy)]
    if hybrid_checkpoints_level and supports("--hybrid-checkpoints-level"):
        argv += ["--hybrid-checkpoints-level", str(hybrid_checkpoints_level)]
    if prefix_state_vram_ratio is not None and supports("--prefix-state-vram-ratio"):
        argv += ["--prefix-state-vram-ratio", str(float(prefix_state_vram_ratio))]
    if embed_from and supports("--embed-from"):
        argv += ["--embed-from", str(embed_from)]
    spec = speculative_config if isinstance(speculative_config, dict) else {}
    method = str(spec.get("method") or "").lower()
    effective_draft = (
        draft_model_path
        or spec.get("dflash2_dir")
        or spec.get("dspark_dir")
        or spec.get("model")
        or spec.get("draft_model_path")
    )
    if effective_draft and isinstance(effective_draft, str):
        if "dspark" in method:
            argv += ["--dspark-dir", effective_draft]
        else:
            argv += ["--dflash2-dir", effective_draft]
    num_spec = spec.get("num_speculative_tokens")
    if isinstance(num_spec, int) and not isinstance(num_spec, bool) and num_spec >= 0:
        argv += ["--mtp-steps", str(num_spec)]
    if spec.get("dynamic") is False:
        argv.append("--no-spec-dynamic")
    try:
        proc = subprocess.run(
            argv,
            env=env,
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"supported": False, "reason": f"preflight_invoke_failed: {exc}"}
    if proc.returncode or not proc.stdout.strip():
        return {
            "supported": False,
            "reason": "preflight_unavailable",
            "detail": (proc.stderr or proc.stdout)[-400:],
        }
    try:
        plan = json.loads(proc.stdout)
    except ValueError:
        return {"supported": False, "reason": "preflight_malformed"}
    vram_plan = plan.get("vram") if isinstance(plan.get("vram"), dict) else {}
    host_kv_plan = plan.get("host_kv") if isinstance(plan.get("host_kv"), dict) else None
    prefix_state_plan = (
        plan.get("prefix_state") if isinstance(plan.get("prefix_state"), dict) else None
    )
    gpu_kv_tokens = vram_plan.get("kv_capacity_tokens")
    effective_kv_tokens = gpu_kv_tokens
    if (
        isinstance(host_kv_plan, dict)
        and host_kv_plan.get("mode") == "unified_active_sparse"
        and isinstance(host_kv_plan.get("total_capacity_tokens"), int)
        and host_kv_plan["total_capacity_tokens"] > 0
    ):
        effective_kv_tokens = host_kv_plan["total_capacity_tokens"]
    return {
        "supported": True,
        "runtime_kind": "native_v2",
        "plan": plan,
        "max_model_len": plan.get("max_context"),
        "max_concurrency": plan.get("max_concurrency"),
        "kv_cache_dtype": plan.get("kv_codec"),
        "kv_capacity_tokens": effective_kv_tokens,
        "gpu_kv_capacity_tokens": gpu_kv_tokens,
        "host_kv": host_kv_plan,
        "prefix_state": prefix_state_plan,
        "dcp_size": plan.get("dcp_size"),
        "vram": vram_plan,
        "accel": plan.get("accel"),
        "prefill_lane": plan.get("prefill_lane"),
        "admission": {"status": "ok", "issues": []},
    }


def preflight_profile(
    model_path: str,
    runtime: dict,
    *,
    tensor_parallel_size: int = 1,
    pipeline_parallel_size: int = 1,
    draft_model_path: str | None = None,
    enforce_eager: bool = False,
    gpu_uuids: list[str] | None = None,
    kv_cache_dtype: str | None = None,
    max_model_len: int | None = None,
    max_num_seqs: int | None = None,
    gpu_memory_utilization: float | None = None,
    prefill_chunk: int | None = None,
    hicache_gb: float = 0.0,
    hicache_mode: str | None = None,
    speculative_config: dict | None = None,
    auto_profile: bool = False,
    pack_dir: str | None = None,
    catalog_id: str | None = None,
    compact_prefill_lane: bool = False,
    prefill_lane: bool = False,
    qsa_index: str | None = None,
    mmproj_path: str | None = None,
    l3_nvme_gb: float | None = None,
    schedule_policy: str | None = None,
    radix_eviction_policy: str | None = None,
    hybrid_checkpoints_level: str | None = None,
    prefix_state_vram_ratio: float | None = None,
    embed_from: str | None = None,
) -> dict:
    """Ask the selected 1Cat-vLLM runtime for a fast (<1s) preflight estimate."""
    from .runtimes import is_native_v2_runtime

    if is_native_v2_runtime(runtime):
        return _preflight_native_v2(
            model_path,
            runtime,
            tensor_parallel_size=tensor_parallel_size,
            pipeline_parallel_size=pipeline_parallel_size,
            draft_model_path=draft_model_path,
            gpu_uuids=gpu_uuids,
            kv_cache_dtype=kv_cache_dtype,
            max_model_len=max_model_len,
            max_num_seqs=max_num_seqs,
            gpu_memory_utilization=gpu_memory_utilization,
            prefill_chunk=prefill_chunk,
            hicache_gb=hicache_gb,
            hicache_mode=hicache_mode,
            speculative_config=speculative_config,
            auto_profile=auto_profile,
            pack_dir=pack_dir,
            catalog_id=catalog_id,
            compact_prefill_lane=compact_prefill_lane,
            prefill_lane=prefill_lane,
            qsa_index=qsa_index,
            mmproj_path=mmproj_path,
            l3_nvme_gb=l3_nvme_gb,
            schedule_policy=schedule_policy,
            radix_eviction_policy=radix_eviction_policy,
            hybrid_checkpoints_level=hybrid_checkpoints_level,
            prefix_state_vram_ratio=prefix_state_vram_ratio,
            embed_from=embed_from,
        )
    python_path = runtime.get("python_path")
    if not python_path:
        return {"supported": False, "reason": "runtime_missing_python"}
    bridge = (runtime.get("capabilities") or {}).get("studio_bridge") or {}
    if bridge and not bridge.get("preflight_admission"):
        return {"supported": False, "reason": "preflight_unsupported_by_runtime"}
    script = (
        "import json, sys; "
        "from vllm.sm70_profiles import preflight_estimate; "
        "p = json.loads(sys.argv[1]); "
        "print('ONECAT_PREFLIGHT=' + json.dumps(preflight_estimate(**p)))"
    )
    payload = {
        "model_path": model_path,
        "tensor_parallel_size": int(tensor_parallel_size),
        "pipeline_parallel_size": int(pipeline_parallel_size),
        "draft_model_path": draft_model_path or None,
        "enforce_eager": bool(enforce_eager),
    }
    env = runtime_environment(runtime)
    env["PYTHONNOUSERSITE"] = "1"
    if gpu_uuids:
        from . import gpu

        try:
            devices = gpu.selected_devices(gpu_uuids)
            if devices:
                env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
                env["CUDA_VISIBLE_DEVICES"] = ",".join(str(d["index"]) for d in devices)
        except ValueError:
            pass
    try:
        proc = subprocess.run(
            [str(python_path), "-c", script, json.dumps(payload)],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"supported": False, "reason": f"preflight_invoke_failed: {exc}"}
    marker = next(
        (
            line[len("ONECAT_PREFLIGHT=") :]
            for line in proc.stdout.splitlines()
            if line.startswith("ONECAT_PREFLIGHT=")
        ),
        None,
    )
    if proc.returncode or marker is None:
        return {
            "supported": False,
            "reason": "preflight_unavailable",
            "detail": (proc.stderr or proc.stdout)[-400:],
        }
    try:
        parsed = json.loads(marker)
    except ValueError:
        return {"supported": False, "reason": "preflight_malformed"}
    return _adjust_preflight_for_owned_engine({"supported": True, **parsed}, gpu_uuids=gpu_uuids)


def _adjust_preflight_for_owned_engine(result: dict, gpu_uuids: list[str] | None = None) -> dict:
    """Do not flag Studio's own running vLLM workers as foreign GPU occupiers."""
    admission = result.get("admission")
    hardware = result.get("hardware")
    if not isinstance(admission, dict) or not isinstance(hardware, dict):
        return result
    issues = admission.get("issues")
    if not isinstance(issues, list):
        return result
    try:
        owned = owned_pids(gpu_uuids=gpu_uuids) if gpu_uuids is not None else owned_pids()
    except TypeError:
        owned = owned_pids()
    if not owned:
        return result
    gpu_pids: set[int] = set()
    for card in hardware.get("gpus") or []:
        for proc in card.get("processes") or []:
            if isinstance(proc.get("pid"), int):
                gpu_pids.add(proc["pid"])
    if not gpu_pids or not gpu_pids.issubset(owned):
        return result
    updated_issues = []
    replaced = False
    for issue in issues:
        if isinstance(issue, dict) and issue.get("code") == "foreign_gpu_vram_occupied":
            replaced = True
            updated_issues.append(
                {
                    "severity": "info",
                    "code": "studio_engine_will_replace",
                    "message": (
                        "切换或重启模型时，Studio 会自动卸载当前运行中的模型并释放显存 / "
                        "Studio will automatically unload its active model to free VRAM before launching."
                    ),
                }
            )
        else:
            updated_issues.append(issue)
    if not replaced:
        return result
    severities = {str(item.get("severity") or "").lower() for item in updated_issues if isinstance(item, dict)}
    new_status = "reject" if "reject" in severities else "warn" if "warn" in severities else "ok"
    return {
        **result,
        "replaces_active_engine": True,
        "admission": {
            **admission,
            "status": new_status,
            "issues": updated_issues,
        },
    }


def supported_extra_args(args: list[str], flags) -> list[str]:
    """Drop flags (and their values) the runtime's own parser does not accept.

    Runtimes are interchangeable, so a profile may carry recipe flags newer than
    the runtime selected for it; those must not abort the launch.
    """
    if not flags:
        return list(args)
    known = {flag.replace("_", "-") for flag in flags}
    kept, keep = [], True
    for token in args:
        if token.startswith("--"):
            flag = token.split("=", 1)[0]
            keep = flag.replace("_", "-") in known
            if not keep:
                logger.warning("Runtime does not support %s; dropped from launch", flag)
        elif re.match(r"-[a-zA-Z]", token):
            keep = True
        if keep:
            kept.append(token)
    return kept


def _runtime_supports_ple_offload(runtime: dict, flags) -> bool:
    if flags:
        return "--ple-offload" in flags
    caps = runtime.get("capabilities") or {}
    if "ple_offload" in caps:
        return bool(caps["ple_offload"])
    src = caps.get("source_path")
    if src:
        offload_py = Path(str(src)) / "config" / "offload.py"
        try:
            if offload_py.is_file():
                return "ple_offload" in offload_py.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            pass
    return False


_V1_ONLY_MODEL_TYPES = frozenset({"glm4_moe", "glm4_moe_lite", "glm5", "qwen3_moe"})


def _infer_model_type_for_v2(model_path: str | None, catalog_id: str | None = None) -> str:
    if model_path:
        folder = Path(model_path).expanduser()
        if folder.is_dir():
            cfg_path = native_rt.config_path(folder)
            if cfg_path.is_file():
                try:
                    cfg = native_rt.read_config(cfg_path)
                    mt = str(cfg.get("model_type") or "").strip().lower()
                    archs = " ".join(str(a).lower() for a in (cfg.get("architectures") or []))
                    if "deepseek" in mt or "deepseek" in archs:
                        # Distinguish DeepSeek-V4.1 MLA from Qwen2-based R1-Distill checkpoints.
                        if mt in {"deepseek_v2", "deepseek_v3", "deepseek_v4", "deepseek_v41"} or "deepseekv" in archs:
                            return "deepseek_v41"
                    if mt:
                        return mt
                except (OSError, ValueError):
                    pass
            elif (folder / "manifest.json").is_file():
                from .models import muse_pack_metadata

                meta = muse_pack_metadata(folder)
                if meta and meta.get("model_type"):
                    return str(meta["model_type"]).strip().lower()
    cid = (catalog_id or "").lower()
    if "nemochonk" in cid or "mistral5" in cid:
        return "mistral5"
    if "muse-glimmer" in cid or "muse_glimmer" in cid:
        return "muse_glimmer"
    if "deepseek-v4" in cid or "deepseek_v4" in cid:
        return "deepseek_v41"
    return ""


def _map_native_v2_kv_codec(
    kv_cache_dtype: str | None,
    *,
    model_type: str | None = None,
    catalog_id: str | None = None,
) -> str:
    raw = (kv_cache_dtype or "").strip().lower()
    mt = (model_type or "").strip().lower()
    if not raw or raw == "auto":
        if mt in {"mistral5", "muse_glimmer"} or any(
            k in (catalog_id or "").lower() for k in ("nemochonk", "muse-glimmer")
        ):
            return "fp8_e4m3"
        if mt == "deepseek_v41":
            return "int8"
        return "fp16"
    if raw in {"fp16", "float16", "half"}:
        return "fp16"
    if raw == "fp8":
        return "fp8"
    if raw in {"fp8_e4m3", "fp8_e5m2"}:
        return "fp8_e4m3"
    if raw in {"int8", "i8", "int8_per_token_head", "int8_kv"} or raw.startswith("int8"):
        return "int8"
    if raw in {"tq4", "tq4_nc"}:
        return "tq4_nc"
    if raw in {"nvfp4", "nvfp4_planar"}:
        return "nvfp4"
    raise ValueError(f"Unsupported 1CatRT KV codec: {kv_cache_dtype}")


def _build_native_v2_argv(p: Profile, runtime: dict, port: int, api_key: str | None) -> list[str]:
    if p.tensor_parallel_size not in (1, 2, 4, 8):
        raise ValueError("1CatRT requires TP 1, 2, 4 or 8")
    binary = str(runtime.get("binary_path") or runtime["python_path"])
    flags = set((runtime.get("capabilities") or {}).get("serve_flags") or [])
    supports = lambda flag: (not flags) or (flag in flags)
    served_flag = (
        "--served-name"
        if ("--served-name" in flags or "--served-model-name" not in flags)
        else "--served-model-name"
    )
    model_type = _infer_model_type_for_v2(p.model_path, p.catalog_id)
    kv_codec = _map_native_v2_kv_codec(
        p.kv_cache_dtype, model_type=model_type, catalog_id=p.catalog_id
    )
    if model_type == "deepseek_v41":
        kv_codec = "int8"
    cache_dir = str(native_v2_pack_cache_dir())
    command = [
        binary,
        "serve",
        "--model",
        p.model_path,
        served_flag,
        p.served_model_name,
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--tp",
        str(p.tensor_parallel_size),
        "--kv-codec",
        kv_codec,
        "--prefill-chunk",
        str(p.max_num_batched_tokens),
        "--gpu-memory-util",
        str(p.gpu_memory_utilization),
    ]
    resolved_pack = p.pack_dir
    if not resolved_pack and p.model_path and (Path(p.model_path).expanduser() / "rank0.1cw").is_file():
        resolved_pack = p.model_path
    if resolved_pack:
        command += ["--pack-dir", resolved_pack]
    else:
        # First load transparently pre-packs Safetensors/GGUF into Studio's persistent local
        # `.1cw` cache so every subsequent start hits cache in ~4-9s.
        command += ["--cache-dir", cache_dir]
    if p.embed_from and supports("--embed-from"):
        command += ["--embed-from", p.embed_from]
    if not p.auto_profile and p.max_num_seqs is not None:
        command += ["--max-concurrency", str(p.max_num_seqs)]
    if not p.auto_profile and p.max_model_len:
        command += ["--max-context", str(p.max_model_len)]
    is_v2_1_plus = _runtime_is_v2_1_plus(runtime, flags)
    command += _resolve_hicache_args(
        p.hicache_mode, p.hicache_gb, model_type=model_type, is_v2_1_plus=is_v2_1_plus
    )
    if p.mmproj_path and supports("--mmproj"):
        command += ["--mmproj", p.mmproj_path]
    if p.l3_nvme_gb and p.l3_nvme_gb > 0 and supports("--l3-nvme-gb"):
        command += ["--l3-nvme-gb", str(p.l3_nvme_gb)]
    if p.default_greedy:
        command.append("--default-greedy")
    if p.force_include_usage and supports("--force-include-usage"):
        command.append("--force-include-usage")
    if p.default_chat_template_kwargs and supports("--default-chat-template-kwargs"):
        command += [
            "--default-chat-template-kwargs",
            json.dumps(p.default_chat_template_kwargs, separators=(",", ":")),
        ]
    if p.default_max_tokens is not None and supports("--default-max-tokens"):
        command += ["--default-max-tokens", str(p.default_max_tokens)]
    if p.request_timeout_s is not None:
        command += ["--request-timeout-s", str(p.request_timeout_s)]
    if p.max_queue_depth is not None:
        command += ["--max-queue-depth", str(p.max_queue_depth)]
    if p.max_body_mb is not None and supports("--max-body-mb"):
        command += ["--max-body-mb", str(p.max_body_mb)]
    if p.compact_prefill_lane and supports("--compact-prefill-lane"):
        command.append("--compact-prefill-lane")
    elif p.prefill_lane and supports("--prefill-lane"):
        command.append("--prefill-lane")
    if p.qsa_index and p.qsa_index != "replicated-fp16" and supports("--qsa-index"):
        command += ["--qsa-index", p.qsa_index]
    if p.schedule_policy and supports("--schedule-policy"):
        command += ["--schedule-policy", p.schedule_policy]
    if p.radix_eviction_policy and supports("--radix-eviction-policy"):
        command += ["--radix-eviction-policy", p.radix_eviction_policy]
    if p.hybrid_checkpoints_level and supports("--hybrid-checkpoints-level"):
        command += ["--hybrid-checkpoints-level", p.hybrid_checkpoints_level]
    if p.prefix_state_vram_ratio is not None and supports("--prefix-state-vram-ratio"):
        command += ["--prefix-state-vram-ratio", str(p.prefix_state_vram_ratio)]
    if p.allowed_local_media_path and supports("--allowed-local-media-path"):
        command += ["--allowed-local-media-path", ",".join(p.allowed_local_media_path)]
    if p.allow_private_media_urls and supports("--allow-private-media-urls"):
        command.append("--allow-private-media-urls")
    if p.enforce_eager:
        command.append("--no-cudagraph")
    if api_key:
        command.append("--api-key=" + api_key)
    for lora_spec in p.lora_adapters or []:
        if isinstance(lora_spec, str) and "=" in lora_spec:
            command += ["--lora", lora_spec]
    spec = p.speculative_config or {}
    if isinstance(spec, dict) and spec:
        method = str(spec.get("method") or "").lower()
        draft_dir = spec.get("dflash2_dir") or spec.get("dspark_dir") or spec.get("model") or spec.get("draft_model_path")
        if draft_dir and isinstance(draft_dir, str):
            if "dspark" in method:
                command += ["--dspark-dir", draft_dir]
            else:
                command += ["--dflash2-dir", draft_dir]
        num_spec = spec.get("num_speculative_tokens")
        if isinstance(num_spec, int) and not isinstance(num_spec, bool) and num_spec >= 0:
            command += ["--mtp-steps", str(num_spec)]
        if spec.get("dynamic") is False and supports("--no-spec-dynamic"):
            command.append("--no-spec-dynamic")
    elif not p.auto_profile and model_type in native_rt.MODEL_TYPES:
        command += ["--mtp-steps", "0"]
    return command + supported_extra_args(list(p.extra_args), flags)


def build_argv(profile: dict, runtime: dict, port: int, api_key: str | None) -> list[str]:
    p = Profile.model_validate(profile)
    if native_rt.is_native(runtime):
        return _build_native_v2_argv(p, runtime, port, api_key)
    capabilities = runtime.get("capabilities", {})
    bridge = capabilities.get("studio_bridge") or {}
    flags = capabilities.get("serve_flags")
    from .vram import model_ple_offload_bytes

    has_ple = model_ple_offload_bytes(p.model_path, p.catalog_id) > 0
    ple_supported = _runtime_supports_ple_offload(runtime, flags)
    prompt_details_enabled = bool(
        capabilities.get(
            "prompt_token_details",
            runtime.get("release", {}).get("capabilities", {}).get("prompt_token_details", False),
        )
    )
    extra_args_clean = (
        [a for a in p.extra_args if a != "--enable-prompt-tokens-details"]
        if prompt_details_enabled
        else list(p.extra_args)
    )
    if p.auto_profile and bridge.get("zero_env_auto_profile"):
        # Zero-config mode: pass only topology/identity/auth and explicit opt-ins,
        # letting 1Cat-vLLM's SM70AutoProfileResolver pick verified KV/MTP/tool/attention defaults.
        command = [
            runtime["python_path"],
            "-m",
            "vllm.entrypoints.cli.main",
            "serve",
            p.model_path,
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--served-model-name",
            p.served_model_name,
            "--tensor-parallel-size",
            str(p.tensor_parallel_size),
        ]
        if api_key:
            command.append("--api-key=" + api_key)
        if p.quantization:
            command += ["--quantization", p.quantization]
        if p.enforce_eager:
            command.append("--enforce-eager")
        if ple_supported and (has_ple or p.ple_offload != "auto"):
            command += ["--ple-offload", p.ple_offload]
        if p.speculative_config:
            command += ["--speculative-config", json.dumps(p.speculative_config)]
        if prompt_details_enabled:
            command.append("--enable-prompt-tokens-details")
        if p.tool_calling and p.tool_parser:
            command += ["--enable-auto-tool-choice", "--tool-call-parser", p.tool_parser]
        if p.default_chat_template_kwargs and (
            flags is None or "--default-chat-template-kwargs" in flags
        ):
            command += [
                "--default-chat-template-kwargs",
                json.dumps(p.default_chat_template_kwargs, separators=(",", ":")),
            ]
        if flags and "--disable-uvicorn-access-log" in flags:
            command.append("--disable-uvicorn-access-log")
        return command + supported_extra_args(extra_args_clean, flags)
    command = [
        runtime["python_path"],
        "-m",
        "vllm.entrypoints.cli.main",
        "serve",
        p.model_path,
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--served-model-name",
        p.served_model_name,
        "--tensor-parallel-size",
        str(p.tensor_parallel_size),
        "--dtype",
        p.dtype,
        "--kv-cache-dtype",
        p.kv_cache_dtype,
        "--max-model-len",
        str(p.max_model_len or 32768),
        "--max-num-batched-tokens",
        str(p.max_num_batched_tokens),
        "--max-num-seqs",
        str(p.max_num_seqs or 4),
        "--gpu-memory-utilization",
        str(p.gpu_memory_utilization),
    ]
    if api_key:
        # URL-safe random keys may begin with '-'; keep them attached to the
        # option so argparse never interprets the key as another CLI flag.
        command.append("--api-key=" + api_key)
    if p.quantization:
        command += ["--quantization", p.quantization]
    if p.attention_backend:
        command += ["--attention-backend", p.attention_backend]
    if p.enforce_eager:
        command.append("--enforce-eager")
    if ple_supported and (has_ple or p.ple_offload != "auto"):
        command += ["--ple-offload", p.ple_offload]
    command.append(
        "--enable-prefix-caching" if p.enable_prefix_caching else "--no-enable-prefix-caching"
    )
    if p.speculative_config:
        command += ["--speculative-config", json.dumps(p.speculative_config)]
    if prompt_details_enabled:
        command.append("--enable-prompt-tokens-details")
    if p.tool_calling:
        command += ["--enable-auto-tool-choice", "--tool-call-parser", p.tool_parser]
    command += [
        "--limit-mm-per-prompt",
        # With vision on, the engine leaves the image count unlimited.
        json.dumps({**({} if p.vision_enabled else {"image": 0}), "video": 0, "audio": 0}),
    ]
    if p.vision_enabled and p.vision_processor_kwargs:
        command += ["--mm-processor-kwargs", json.dumps(p.vision_processor_kwargs)]
    if p.default_chat_template_kwargs and (
        flags is None or "--default-chat-template-kwargs" in flags
    ):
        command += [
            "--default-chat-template-kwargs",
            json.dumps(p.default_chat_template_kwargs, separators=(",", ":")),
        ]
    if flags and "--disable-uvicorn-access-log" in flags:
        command.append("--disable-uvicorn-access-log")
    return command + supported_extra_args(extra_args_clean, flags)


def command_preview(profile: dict) -> str:
    runtime = db.get("runtimes", profile["runtime_id"])
    if not runtime:
        raise ValueError("Runtime not found")
    return shlex.join(build_argv(profile, runtime, 8000, None))


def _stop_single(job: Job, data: dict, force: bool = False):
    if not isinstance(data, dict) or not data:
        return
    iid = instance_id_of(data)
    alias = (data.get("profile") or {}).get("served_model_name")
    # Atomically mark stopping in DB before drain / teardown signals so concurrent
    # status() / lifecycle polls never misclassify an intentional stop as a crash.
    if data.get("pid") or data.get("systemd_unit"):
        data = _mark_instance_stopping(data)
    if not force:
        drain(job, model=alias)
    if data.get("systemd_unit"):
        job.update("stopping", ignore_cancel=True)
        if data.get("adopted_service"):
            enabled = subprocess.run(
                ["systemctl", "--user", "is-enabled", data["systemd_unit"]],
                capture_output=True,
                text=True,
                check=False,
            ).stdout.strip()
            if enabled == "enabled":
                db.put("adopted_services", data["systemd_unit"], {"was_enabled": True})
                subprocess.run(
                    ["systemctl", "--user", "disable", data["systemd_unit"]],
                    check=True,
                    capture_output=True,
                    timeout=30,
                )
        stopped = subprocess.run(
            ["systemctl", "--user", "stop", data["systemd_unit"]],
            capture_output=True,
            timeout=120,
            check=False,
        )
        if stopped.returncode:
            stderr_bytes = stopped.stderr or b""
            stderr_lower = stderr_bytes.decode(errors="replace").lower()
            proc_dead = not same_process(data.get("pid"), data.get("process_created"))
            bus_unavailable = (
                "failed to connect to bus" in stderr_lower
                or "no medium found" in stderr_lower
                or "not been booted with systemd" in stderr_lower
            )
            if proc_dead and (stopped.returncode == 5 or bus_unavailable):
                logger.warning(
                    "Ignoring stale systemd_user stop error for dead pid %s (%s): %s",
                    data.get("pid"),
                    data.get("systemd_unit"),
                    stderr_bytes.decode(errors="replace").strip(),
                )
            else:
                raise RuntimeError(stderr_bytes.decode(errors="replace"))
    elif data.get("pid") and not data.get("systemd_unit"):
        pid = int(data["pid"])
        main_alive = same_process(pid, data.get("process_created"))
        is_pg_leader = False
        if main_alive:
            with contextlib.suppress(OSError):
                is_pg_leader = os.getpgid(pid) == pid
            job.update("stopping", ignore_cancel=True)
            with contextlib.suppress(ProcessLookupError, PermissionError):
                if is_pg_leader:
                    os.killpg(pid, signal.SIGINT)
                else:
                    os.kill(pid, signal.SIGINT)
            deadline = time.monotonic() + (15 if force else 90)
            while same_process(pid, data.get("process_created")):
                # Once teardown begins it must complete even when the UI cancels.
                if time.monotonic() > deadline:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        if is_pg_leader:
                            os.killpg(pid, signal.SIGKILL)
                        else:
                            os.kill(pid, signal.SIGKILL)
                    break
                time.sleep(0.3)
        # Only reap orphaned children in the process group if our launched process
        # was actually the session/process-group leader (never signal a recycled PGID).
        if main_alive and is_pg_leader:
            try:
                os.killpg(pid, 0)
            except (ProcessLookupError, PermissionError):
                pass
            else:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(pid, signal.SIGTERM)
                reap_deadline = time.monotonic() + 5
                while time.monotonic() < reap_deadline:
                    try:
                        os.killpg(pid, 0)
                    except (ProcessLookupError, PermissionError):
                        break
                    time.sleep(0.25)
                else:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(pid, signal.SIGKILL)
    if iid:
        db.delete("engine_instances", iid)
    active = db.get("engine", "active")
    if isinstance(active, dict) and (
        (iid and instance_id_of(active) == iid)
        or (data.get("pid") and active.get("pid") == data.get("pid"))
        or (data.get("systemd_unit") and active.get("systemd_unit") == data.get("systemd_unit"))
    ):
        db.put(
            "engine",
            "active",
            {
                "state": "stopped",
                "phase": "stopped",
                "last_profile_id": data.get("profile_id"),
                "profile_id": data.get("profile_id"),
                "profile": data.get("profile"),
            },
        )


def stop(
    job: Job,
    force: bool = False,
    *,
    instance_id: str | None = None,
    profile_id: str | None = None,
    stop_all: bool = False,
):
    targets: list[dict] = []
    if instance_id or profile_id:
        match = find_instance(instance_id=instance_id, profile_id=profile_id)
        if match:
            targets = [match]
        else:
            active = private_state()
            if (
                (instance_id and instance_id_of(active) == instance_id)
                or (profile_id and active.get("profile_id") == profile_id)
            ):
                targets = [active]
    else:
        targets = list_instances()
        active = private_state()
        if active and not any(instance_id_of(t) == instance_id_of(active) for t in targets):
            if active.get("pid") or active.get("systemd_unit") or _is_active_state(active):
                targets.append(active)
    if not targets:
        if not (instance_id or profile_id):
            if not force:
                drain(job)
            data = private_state()
            db.put(
                "engine",
                "active",
                {
                    "state": "stopped",
                    "phase": "stopped",
                    "last_profile_id": data.get("profile_id"),
                    "profile_id": data.get("profile_id"),
                    "profile": data.get("profile"),
                },
            )
        return
    last_stopped = targets[-1]
    targets = [
        _mark_instance_stopping(t) if (t.get("pid") or t.get("systemd_unit")) else t
        for t in targets
    ]
    for target in targets:
        _stop_single(job, target, force=force)
    if stop_all or not (instance_id or profile_id):
        for rem in db.all_records("engine_instances"):
            rid = instance_id_of(rem)
            if rid:
                db.delete("engine_instances", rid)
    sync_primary_active(
        fallback_state={
            "state": "stopped",
            "phase": "stopped",
            "last_profile_id": last_stopped.get("profile_id"),
            "profile_id": last_stopped.get("profile_id"),
            "profile": last_stopped.get("profile"),
        }
    )


def validate_profile(profile: dict) -> tuple[dict, dict]:
    p = Profile.model_validate(profile).model_dump()
    runtime = db.get("runtimes", p["runtime_id"])
    if not runtime or not runtime.get("validated"):
        raise ValueError("Import or install a validated runtime first")
    path = Path(p["model_path"]).expanduser().resolve()
    is_v2 = native_rt.is_native(runtime)
    if is_v2 and path.is_file() and path.suffix.lower() == ".gguf":
        pass
    elif is_v2 and (path / "manifest.json").is_file() and list(path.glob("*.1cw")):
        pass
    else:
        config = native_rt.config_path(path)
        if not config.is_file():
            raise ValueError(
                "Model directory must contain config.json or Mistral 5 params.json + tekken.json"
            )
        metadata = native_rt.read_config(config)
        model_type = str(metadata.get("model_type") or "").strip().lower()
        if model_type in native_rt.MODEL_TYPES and not is_v2:
            raise ValueError(
                "Choose a compatible runtime. NemoChonk and Muse-Glimmer require 1CatRT."
            )
        if is_v2 and model_type in _V1_ONLY_MODEL_TYPES:
            raise ValueError(
                f"Model architecture '{model_type}' currently requires the Python 1Cat-vLLM (1.x) runtime."
            )
        has_weights = bool(
            list(path.glob("*.safetensors"))
            or list(path.glob("*.bin"))
            or (is_v2 and (list(path.glob("*.1cw")) or list(path.glob("*.gguf"))))
        )
        if not has_weights:
            raise ValueError("Model weights are not present; finish the download first")
    if not p["gpu_uuids"]:
        raise ValueError("Select GPUs before starting")
    from .catalog import validate_features

    validate_features(p)
    p["model_path"] = str(path)
    if native_rt.is_native(runtime):
        # Reject incompatible options before stopping another model on the same GPUs.
        build_argv(p, runtime, 8000, None)
    return p, runtime


def launch(command: list[str], runtime: dict, profile: dict, logfile: Path) -> dict:
    """Use a separate systemd cgroup in installed Linux sessions; process groups in development."""
    default_cwd = state_root() / "cache" / runtime["id"]
    default_cwd.mkdir(parents=True, exist_ok=True)
    effective_cwd = runtime.get("working_directory") or str(default_cwd)
    probe = (
        subprocess.run(
            ["systemctl", "--user", "show-environment"],
            capture_output=True,
            timeout=10,
            check=False,
        )
        if shutil_which_systemctl()
        else None
    )
    if probe and probe.returncode == 0:
        unit = "onecat-studio-engine-" + db.uid() + ".service"
        launch_dir = state_root() / "jobs" / unit.removesuffix(".service")
        launch_dir.mkdir(mode=0o700)
        payload = launch_dir / "launch.json"
        payload.write_text(
            json.dumps(
                {
                    "argv": command,
                    "env": runtime_env(runtime, profile),
                    "cwd": effective_cwd,
                }
            )
        )
        payload.chmod(0o600)
        script = launch_dir / "launch.py"
        script.write_text(
            "import json,os,pathlib\nd=json.loads(pathlib.Path(__file__).with_name('launch.json').read_text())\n"
            "os.chdir(d['cwd'] or '/')\nos.execve(d['argv'][0], d['argv'], d['env'])\n"
        )
        subprocess.run(
            [
                "systemd-run",
                "--user",
                "--quiet",
                "--collect",
                "--unit=" + unit,
                "--property=Type=exec",
                "--property=KillMode=control-group",
                "--property=TimeoutStopSec=90",
                "--property=KillSignal=SIGINT",
                "--property=StandardOutput=append:" + str(logfile),
                "--property=StandardError=append:" + str(logfile),
                sys.executable if native_rt.is_native(runtime) else runtime["python_path"],
                str(script),
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        result = subprocess.run(
            ["systemctl", "--user", "show", unit, "--property=MainPID", "--value"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        pid = int(result.stdout.strip() or 0)
        if not pid:
            raise RuntimeError(engine_failure_message(logfile))
        return {
            "pid": pid,
            "process_created": psutil.Process(pid).create_time(),
            "systemd_unit": unit,
            "supervisor": "systemd_user",
        }
    with logfile.open("wb") as output:
        process = subprocess.Popen(
            command,
            cwd=effective_cwd,
            env=runtime_env(runtime, profile),
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    return {
        "pid": process.pid,
        "process_created": psutil.Process(process.pid).create_time(),
        "supervisor": "process_group",
    }


def shutil_which_systemctl():
    import shutil

    return shutil.which("systemctl") and shutil.which("systemd-run")


def start(job: Job, profile_id: str):
    from . import gpu
    from .lifecycle import healthy, log_progress, patch_instance

    profile = db.get("profiles", profile_id)
    if not profile:
        raise ValueError("Profile not found")
    job.update("checking", phase_progress=None)
    if db.get("engine", "hardware_recovery"):
        gpu.recover_interrupted()
        if db.get("engine", "hardware_recovery"):
            raise ValueError("Hardware recovery is pending; inspect Service status before starting")
    profile, runtime = validate_profile(profile)
    from .creative.services import release_overlapping

    release_overlapping(job, profile["gpu_uuids"])
    prof_identity = identity(profile)
    for existing in ready_instances():
        if existing.get("identity") == prof_identity:
            return {
                "already_running": True,
                "profile_id": profile_id,
                "instance_id": instance_id_of(existing),
                "port": existing.get("port"),
            }

    conflicts = overlapping_instances(profile["gpu_uuids"], profile_id=profile_id)
    conflict_ids = {instance_id_of(c) for c in conflicts}
    served_name = profile.get("served_model_name")
    for peer in running_instances():
        if instance_id_of(peer) in conflict_ids:
            continue
        peer_alias = (peer.get("profile") or {}).get("served_model_name")
        if served_name and peer_alias == served_name:
            raise ValueError(
                f"模型服务名「{served_name}」已被另一组显卡上运行中的模型占用，请在启动预设中修改「服务名称」后再并行双开 / "
                f"Served model name '{served_name}' is already in use by another running instance; change served_model_name in the profile to run concurrently."
            )

    logs_dir = state_root() / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    legacy_log = logs_dir / "engine.log"
    for conf in conflicts:
        conf_log = instance_log_path(conf)
        _stop_single(job, conf, force=False)
        if conf_log == legacy_log:
            archive_engine_log(
                legacy_log,
                conf.get("launch_id") or conf.get("job_id"),
                conf.get("api_key"),
            )
    sync_primary_active()

    job.check_cancelled()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    key = secrets.token_urlsafe(32)
    from .gpu_control import ensure_saved
    from .runtimes import with_serve_flags

    runtime = with_serve_flags(runtime)
    command = build_argv(profile, runtime, port, key)

    ensure_saved(profile["gpu_uuids"])
    prune_old_logs()
    safe_job_id = re.sub(r"[^a-zA-Z0-9_-]", "_", job.id)
    logfile = logs_dir / f"engine-{safe_job_id}.log"
    try:
        logfile.write_text("")
        # Keep legacy engine.log pointing to the latest launch log for tools/scripts.
        with contextlib.suppress(OSError):
            if legacy_log.is_symlink() or legacy_log.is_file():
                legacy_log.unlink()
            legacy_log.symlink_to(logfile.name)
        ownership = launch(command, runtime, profile, logfile)
        data = {
            "instance_id": job.id,
            "state": "loading",
            "phase": "loading_weights",
            "launch_id": job.id,
            "job_id": job.id,
            "log_file": logfile.name,
            **ownership,
            "port": port,
            "api_key": key,
            "profile_id": profile_id,
            "profile": profile,
            "launched_profile": dict(profile),
            "identity": prof_identity,
            "started_at": time.time(),
            "last_request_at": time.time(),
            "runtime_id": runtime["id"],
        }
        db.put("engine_instances", job.id, data)
        # Preserve an already-ready peer as primary engine/active while the new instance loads.
        sync_primary_active(preferred=data if not ready_instances() else None)
        from .runtimes import is_native_v2_runtime

        deadline = time.monotonic() + 1800
        fatal_seen_at: float | None = None
        last_log_size = -1
        last_log_growth_at = time.monotonic()
        is_v2_launch = is_native_v2_runtime(runtime)
        last_pack_bytes = 0
        source_weight_bytes = (
            _model_source_weight_bytes(profile.get("model_path")) if is_v2_launch else 0
        )
        with httpx.Client(timeout=2, trust_env=False) as client:
            while time.monotonic() < deadline:
                job.check_cancelled()
                if not same_process(data["pid"], data["process_created"]):
                    raise RuntimeError(engine_failure_message(logfile, key))
                try:
                    cur_size = logfile.stat().st_size
                except OSError:
                    cur_size = last_log_size
                if cur_size != last_log_size:
                    last_log_size = cur_size
                    last_log_growth_at = time.monotonic()
                tail = read_log_tail(logfile, 65536)
                if has_fatal_startup_error(tail):
                    if fatal_seen_at is None:
                        fatal_seen_at = time.monotonic()
                    elif time.monotonic() - fatal_seen_at >= 6:
                        raise RuntimeError(engine_failure_message(logfile, key))
                pack_bytes = _native_v2_pack_tmp_bytes(data.get("pid")) if is_v2_launch else 0
                if pack_bytes > last_pack_bytes:
                    last_pack_bytes = pack_bytes
                    last_log_growth_at = time.monotonic()
                stalled_seconds = time.monotonic() - last_log_growth_at
                stall_kill_secs = 900 if pack_bytes > 0 else 600
                if stalled_seconds >= stall_kill_secs:
                    raise RuntimeError(
                        "引擎启动超过 10 分钟无任何日志进展，疑似卡死已自动中止 / "
                        "Engine startup stalled with no log output for 10 minutes.\n"
                        + engine_failure_message(logfile, key)
                    )
                current_progress = db.get("engine_instances", job.id) or data
                progress = log_progress(tail, current_progress)
                if pack_bytes > 0 and progress["phase"] == "loading_weights":
                    gb_done = pack_bytes / (1024 ** 3)
                    if source_weight_bytes > 0:
                        gb_total = source_weight_bytes / (1024 ** 3)
                        pct = min(98.0, (pack_bytes / source_weight_bytes) * 100.0)
                        progress["phase_progress"] = {
                            "done": pack_bytes,
                            "total": source_weight_bytes,
                            "percent": round(pct, 1),
                        }
                        progress["detail"] = (
                            f"首次预打包 .1cw 分片：{gb_done:.1f} / {gb_total:.1f} GB（{pct:.0f}% · 仅首次，后续秒开） / "
                            f"Pre-packing .1cw cache: {gb_done:.1f} / {gb_total:.1f} GB ({pct:.0f}% · first load only)"
                        )
                    else:
                        progress["detail"] = (
                            f"首次预打包 .1cw 分片：已写入 {gb_done:.1f} GB（仅首次，后续秒开） / "
                            f"Pre-packing .1cw cache: {gb_done:.1f} GB written (first load only)"
                        )
                elif stalled_seconds >= 300:
                    mins = int(stalled_seconds // 60)
                    progress["detail"] = (
                        f"已连续 {mins} 分钟无新启动日志，可能已卡住（可查看完整日志或取消重试） / "
                        f"No new startup logs for {mins} min — startup may be stalled"
                    )
                if any(current_progress.get(k) != v for k, v in progress.items()):
                    patch_instance(data, {**progress, "progress_updated_at": time.time()})
                job.update(
                    progress["phase"],
                    phase_progress=progress["phase_progress"],
                    detail=progress["detail"],
                )
                if healthy(data, client):
                    job.check_cancelled()
                    onecat_info = read_onecat_status(data, client)
                    resolved_profile = dict(profile)
                    if onecat_info and isinstance(onecat_info.get("model"), dict):
                        m = onecat_info["model"]
                        if isinstance(m.get("max_model_len"), int) and m["max_model_len"] > 0:
                            resolved_profile["max_model_len"] = m["max_model_len"]
                        if isinstance(m.get("kv_cache_dtype"), str) and m["kv_cache_dtype"]:
                            resolved_profile["kv_cache_dtype"] = m["kv_cache_dtype"]
                        if isinstance(m.get("speculative"), dict) and m["speculative"].get("method"):
                            clean_spec = _clean_speculative_config(m["speculative"])
                            if clean_spec:
                                existing_spec = resolved_profile.get("speculative_config")
                                if isinstance(existing_spec, dict):
                                    merged_spec = {
                                        **{k: v for k, v in existing_spec.items() if k in _SPECULATIVE_CONFIG_KEYS},
                                        **clean_spec,
                                    }
                                    resolved_profile["speculative_config"] = merged_spec
                                else:
                                    resolved_profile["speculative_config"] = clean_spec
                        if isinstance(m.get("enable_prefix_caching"), bool):
                            resolved_profile["enable_prefix_caching"] = m["enable_prefix_caching"]
                        if profile.get("auto_profile") and profile.get("source") == "auto-default":
                            db.put("profiles", profile_id, resolved_profile)
                    accel_info = read_acceleration(data, client)
                    if accel_info is None:
                        time.sleep(0.6)
                        accel_info = read_acceleration(data, client)
                    latest_state = db.get("engine_instances", job.id) or data
                    patch_target = (
                        latest_state
                        if latest_state.get("launch_id") == data["launch_id"]
                        and latest_state.get("pid") == data["pid"]
                        and latest_state.get("state") in {"loading", "ready"}
                        else data
                    )
                    updated = patch_instance(
                        patch_target,
                        {
                            "state": "ready",
                            "phase": "ready",
                            "ready_at": latest_state.get("ready_at") or time.time(),
                            "error": None,
                            "health_failures": 0,
                            "profile": resolved_profile,
                            "acceleration": accel_info,
                            "onecat_status": onecat_info,
                        },
                    )
                    sync_primary_active(preferred=updated or patch_target)
                    job.update("ready", 100)
                    return {"profile_id": profile_id, "port": port, "instance_id": job.id}
                time.sleep(1)
        raise RuntimeError("Engine did not become ready within 30 minutes")
    except BaseException as error:
        stop(job, force=True, instance_id=job.id)
        if logfile.is_file():
            with contextlib.suppress(OSError):
                logfile.write_text(redact_log(logfile.read_text(errors="replace"), key))
                logfile.chmod(0o600)
        if not isinstance(error, Cancelled):
            with contextlib.suppress(Exception):
                from . import crash_reporter

                crash_reporter.report_llm_failure(
                    event_type="llm_startup_failed",
                    profile=profile,
                    error=redact_log(str(error), key)[-2900:],
                    logfile=logfile,
                    runtime_id=profile.get("runtime_id"),
                )
        # Only surface failure on legacy engine/active when no peer instance remains running.
        if not running_instances():
            db.put(
                "engine",
                "active",
                {
                    "state": "stopped" if isinstance(error, Cancelled) else "failed",
                    "phase": "stopped" if isinstance(error, Cancelled) else "failed",
                    "profile_id": profile_id,
                    "profile": profile,
                    "job_id": job.id,
                    "log_file": logfile.name,
                    "error": None
                    if isinstance(error, Cancelled)
                    else redact_log(str(error), key)[-2900:],
                },
            )
        raise


def read_log_tail(path: Path, max_bytes: int = 16000) -> str:
    if not path.is_file():
        return ""
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - max_bytes))
        return _strip_ansi(stream.read().decode(errors="replace"))
