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
import time
from pathlib import Path

import httpx
import psutil

from . import db
from .config import state_root
from .jobs import Cancelled, Job, same_process
from .runtime_environment import runtime_environment
from .schemas import Profile

logger = logging.getLogger(__name__)

_ENGINE_FAILURE_MARKERS = re.compile(
    r"(?i)(cuda out of memory|outofmemoryerror|cuda error|nccl|illegal memory access|"
    r"bus error|segmentation fault|sig(?:abrt|bus|kill|segv)|killed process|"
    r"(?:assertion|attribute|index|key|memory|module|name|os|runtime|type|value)error:)"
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
    values["model_files"] = [
        (p.name, p.stat().st_size, p.stat().st_mtime_ns)
        for p in sorted(path.glob("*"))
        if p.is_file() and p.suffix in {".json", ".safetensors", ".bin"}
    ]
    if (path / "config.json").is_file():
        values["model_config_sha256"] = hashlib.sha256(
            (path / "config.json").read_bytes()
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
    r"|Address already in use",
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


def private_state() -> dict:
    return db.get("engine", "active", {"state": "stopped"})


def diagnose_unexpected_exit(data: dict) -> tuple[str, dict]:
    """Identify root cause when a running engine exits unexpectedly (prioritizing OOM over cascading Xid/CUDA errors)."""
    log_path = state_root() / "logs" / "engine.log"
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

    return (
        "推理引擎进程已异常退出（未捕获具体报错，请查看运行日志或系统 dmesg 是否触发 OOM killer）。 / Engine process has exited unexpectedly.",
        {"kind": "unknown", "summary": "", "gpu_processes": ext_procs},
    )


def status() -> dict:
    data = private_state()
    if data.get("pid") and not same_process(data["pid"], data.get("process_created")):
        from .lifecycle import patch_instance

        crash_msg, crash_detail = diagnose_unexpected_exit(data)
        data = (
            patch_instance(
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
            or private_state()
        )
    if (
        data.get("state") == "ready"
        and data.get("acceleration") is None
        and data.get("port")
        and not data.get("_accel_checked")
        and time.time() - float(data.get("ready_at") or 0) >= 2.0
    ):
        from .lifecycle import patch_instance

        accel = None
        try:
            with httpx.Client(timeout=0.6) as client:
                accel = read_acceleration(data, client)
        except Exception:
            accel = None
        data = (
            patch_instance(data, {"acceleration": accel, "_accel_checked": True})
            or private_state()
        )
    result = {k: v for k, v in data.items() if k not in {"api_key", "environment", "_accel_checked"}}
    result["maintenance"] = db.get("engine", "maintenance")
    result["hardware_recovery"] = db.get("engine", "hardware_recovery")
    job = db.get("jobs", data.get("job_id", ""), {})
    result["startup_job"] = {
        k: job[k] for k in ("id", "state", "stage", "cancel_requested", "error") if k in job
    } or None
    from .jobs import TERMINAL, list_jobs

    list_jobs()
    maintenance_job = next(
        (
            j
            for j in sorted(
                db.all_records("jobs"), key=lambda j: j.get("created_at", 0), reverse=True
            )
            if j.get("kind") == "start_model"
            and j["state"] not in TERMINAL
            and not j.get("cancel_requested")
        ),
        {},
    )
    if (
        maintenance_job.get("kind") == "start_model"
        and maintenance_job.get("state") not in {"failed", "cancelled", "completed"}
        and data.get("job_id") != maintenance_job.get("id")
    ):
        # Preparing a launch can take time before a new PID exists. Expose the
        # task without overwriting the still-running instance's process identity.
        target_id = maintenance_job.get("payload", {}).get("profile_id")
        result.update(
            {
                "state": "loading",
                "phase": maintenance_job.get("stage", "checking"),
                "job_id": maintenance_job["id"],
                "profile_id": target_id,
                "profile": db.get("profiles", target_id, {}),
                "detail": maintenance_job.get("detail", ""),
                "phase_progress": None,
                "started_at": maintenance_job.get("created_at", time.time()),
            }
        )
        job = maintenance_job
        result["startup_job"] = {
            k: job[k] for k in ("id", "state", "stage", "cancel_requested", "error") if k in job
        }
    result["elapsed_s"] = max(
        0,
        ((data.get("ready_at") or time.time()) if result["state"] == "ready" else time.time())
        - result.get("started_at", time.time()),
    )
    result["actions"] = {
        "cancel": bool(
            job and job.get("state") not in TERMINAL and result.get("state") == "loading"
        ),
        "stop": bool(data.get("pid") and not result["maintenance"]),
        "force_stop": bool(
            data.get("pid")
            and result["maintenance"]
            and result["maintenance"].get("kind") in {"stop_model", "benchmark", "apply_gpu_settings"}
        ),
        "retry": data.get("state") in {"failed", "stopped"} and not result["maintenance"],
    }
    return result


def owned_pids() -> set[int]:
    data = private_state()
    if not same_process(data.get("pid"), data.get("process_created")):
        return set()
    try:
        proc = psutil.Process(data["pid"])
        return {proc.pid, *(child.pid for child in proc.children(recursive=True))}
    except psutil.Error:
        return set()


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
    from .model_switch import admission, affects_text, require_agent_idle

    # Recheck at execution time too: automatic creative loads can spend a long
    # time downloading before they reach the GPU lifecycle worker.
    with admission():
        if affects_text(job.record["kind"], job.payload) and not (
            job.record["kind"] == "stop_model" and job.payload.get("force")
        ):
            require_agent_idle()
        db.put("engine", "maintenance", {"job_id": job.id, "kind": job.record["kind"]})
    try:
        yield
    finally:
        if db.get("engine", "maintenance", {}).get("job_id") == job.id:
            db.delete("engine", "maintenance")


@contextlib.contextmanager
def maintenance(job: Job):
    with operation_lock(job), text_maintenance(job):
        yield


def active_requests() -> int:
    with db.connect() as conn:
        return conn.execute("SELECT count(*) FROM requests WHERE status IS NULL").fetchone()[0]


def _driver_supports_disable_perf_boost(version: str | None) -> bool:
    """CUDA_DISABLE_PERF_BOOST was added in Linux driver 580.105.08."""
    try:
        parts = tuple(int(part) for part in str(version).split(".")[:3])
    except ValueError:
        return False
    return len(parts) == 3 and parts >= (580, 105, 8)


def drain(job: Job, timeout: float = 1800):
    deadline = time.monotonic() + timeout
    while active_requests():
        job.update("waiting_for_requests", active_requests=active_requests())
        if time.monotonic() > deadline:
            raise RuntimeError(
                "Requests are still running; stop generation before switching models"
            )
        time.sleep(0.3)


def runtime_env(runtime: dict, profile: dict) -> dict:
    from . import gpu

    env = runtime_environment(runtime)
    env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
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
    env["PYTHONNOUSERSITE"] = "1"
    env["HF_HUB_OFFLINE"] = "1"
    env["TRANSFORMERS_OFFLINE"] = "1"
    env.setdefault("ONECAT_STUDIO_MANAGED", "1")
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


def preflight_profile(
    model_path: str,
    runtime: dict,
    *,
    tensor_parallel_size: int = 1,
    pipeline_parallel_size: int = 1,
    draft_model_path: str | None = None,
    enforce_eager: bool = False,
    gpu_uuids: list[str] | None = None,
) -> dict:
    """Ask the selected 1Cat-vLLM runtime for a fast (<1s) preflight estimate."""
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
    return _adjust_preflight_for_owned_engine({"supported": True, **parsed})


def _adjust_preflight_for_owned_engine(result: dict) -> dict:
    """Do not flag Studio's own running vLLM workers as foreign GPU occupiers."""
    admission = result.get("admission")
    hardware = result.get("hardware")
    if not isinstance(admission, dict) or not isinstance(hardware, dict):
        return result
    issues = admission.get("issues")
    if not isinstance(issues, list):
        return result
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


def build_argv(profile: dict, runtime: dict, port: int, api_key: str | None) -> list[str]:
    p = Profile.model_validate(profile)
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
        str(p.max_model_len),
        "--max-num-batched-tokens",
        str(p.max_num_batched_tokens),
        "--max-num-seqs",
        str(p.max_num_seqs),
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
    if flags and "--disable-uvicorn-access-log" in flags:
        command.append("--disable-uvicorn-access-log")
    return command + supported_extra_args(extra_args_clean, flags)


def command_preview(profile: dict) -> str:
    runtime = db.get("runtimes", profile["runtime_id"])
    if not runtime:
        raise ValueError("Runtime not found")
    return shlex.join(build_argv(profile, runtime, 8000, None))


def stop(job: Job, force: bool = False):
    data = private_state()
    if not force:
        drain(job)
    if data.get("pid"):
        from .lifecycle import patch_instance

        patch_instance(data, {"state": "stopping", "phase": "stopping"})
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
        if stopped.returncode and not (
            stopped.returncode == 5
            and not same_process(data.get("pid"), data.get("process_created"))
        ):
            raise RuntimeError(stopped.stderr.decode(errors="replace"))
    elif data.get("pid") and not data.get("systemd_unit"):
        pgid = int(data["pid"])
        main_alive = same_process(pgid, data.get("process_created"))
        if main_alive:
            job.update("stopping", ignore_cancel=True)
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pgid, signal.SIGINT)
            deadline = time.monotonic() + (15 if force else 90)
            while same_process(pgid, data.get("process_created")):
                # Once teardown begins it must complete even when the UI cancels.
                if time.monotonic() > deadline:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(pgid, signal.SIGKILL)
                    break
                time.sleep(0.3)
        # Reap any orphaned child workers (e.g. PleOffloadWorker / resource_tracker)
        # still alive in the launched session's process group after APIServer exits.
        if data.get("supervisor") == "process_group" or main_alive:
            try:
                os.killpg(pgid, 0)
            except (ProcessLookupError, PermissionError):
                pass
            else:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(pgid, signal.SIGTERM)
                reap_deadline = time.monotonic() + 5
                while time.monotonic() < reap_deadline:
                    try:
                        os.killpg(pgid, 0)
                    except (ProcessLookupError, PermissionError):
                        break
                    time.sleep(0.25)
                else:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(pgid, signal.SIGKILL)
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


def validate_profile(profile: dict) -> tuple[dict, dict]:
    p = Profile.model_validate(profile).model_dump()
    runtime = db.get("runtimes", p["runtime_id"])
    if not runtime or not runtime.get("validated"):
        raise ValueError("Import or install a validated runtime first")
    path = Path(p["model_path"]).expanduser().resolve()
    if not (path / "config.json").is_file():
        raise ValueError("Model directory must contain config.json")
    json.loads((path / "config.json").read_text())
    if not (list(path.glob("*.safetensors")) or list(path.glob("*.bin"))):
        raise ValueError("Model weights are not present; finish the download first")
    if not p["gpu_uuids"]:
        raise ValueError("Select GPUs before starting")
    from .catalog import validate_features

    validate_features(p)
    p["model_path"] = str(path)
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
                runtime["python_path"],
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
    current = private_state()
    if current.get("state") == "ready" and current.get("identity") == identity(profile):
        return {"already_running": True, "profile_id": profile_id}
    logfile = state_root() / "logs" / "engine.log"
    stop(job)
    archive_engine_log(
        logfile,
        current.get("launch_id") or current.get("job_id"),
        current.get("api_key"),
    )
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
    try:
        logfile.write_text("")
        ownership = launch(command, runtime, profile, logfile)
        data = {
            "state": "loading",
            "phase": "loading_weights",
            "launch_id": job.id,
            "job_id": job.id,
            **ownership,
            "port": port,
            "api_key": key,
            "profile_id": profile_id,
            "profile": profile,
            "identity": identity(profile),
            "started_at": time.time(),
            "last_request_at": time.time(),
            "runtime_id": runtime["id"],
        }
        db.put("engine", "active", data)
        deadline = time.monotonic() + 1800
        fatal_seen_at: float | None = None
        last_log_size = -1
        last_log_growth_at = time.monotonic()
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
                stalled_seconds = time.monotonic() - last_log_growth_at
                if stalled_seconds >= 600:
                    raise RuntimeError(
                        "引擎启动超过 10 分钟无任何日志进展，疑似卡死已自动中止 / "
                        "Engine startup stalled with no log output for 10 minutes.\n"
                        + engine_failure_message(logfile, key)
                    )
                current_progress = private_state()
                progress = log_progress(tail, current_progress)
                if stalled_seconds >= 300:
                    mins = int(stalled_seconds // 60)
                    progress["detail"] = (
                        f"已连续 {mins} 分钟无新启动日志，可能已卡住（可查看完整日志或取消重试） / "
                        f"No new startup logs for {mins} min — startup may be stalled"
                    )
                progress = log_progress(tail, current_progress)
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
                            resolved_profile["speculative_config"] = m["speculative"]
                        if isinstance(m.get("enable_prefix_caching"), bool):
                            resolved_profile["enable_prefix_caching"] = m["enable_prefix_caching"]
                        if profile.get("auto_profile") and profile.get("source") == "auto-default":
                            db.put("profiles", profile_id, resolved_profile)
                    accel_info = read_acceleration(data, client)
                    if accel_info is None:
                        time.sleep(0.6)
                        accel_info = read_acceleration(data, client)
                    latest_state = private_state()
                    patch_target = (
                        latest_state
                        if latest_state.get("launch_id") == data["launch_id"]
                        and latest_state.get("pid") == data["pid"]
                        and latest_state.get("state") in {"loading", "ready"}
                        else data
                    )
                    patch_instance(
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
                    job.update("ready", 100)
                    return {"profile_id": profile_id, "port": port}
                time.sleep(1)
        raise RuntimeError("Engine did not become ready within 30 minutes")
    except BaseException as error:
        stop(job, force=True)
        archive_engine_log(logfile, job.id, key)
        db.patch(
            "engine",
            "active",
            {
                "state": "stopped" if isinstance(error, Cancelled) else "failed",
                "phase": "stopped" if isinstance(error, Cancelled) else "failed",
                "profile_id": profile_id,
                "profile": profile,
                "job_id": job.id,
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
        return stream.read().decode(errors="replace")
