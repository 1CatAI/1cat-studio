# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Opt-in read-only Diagnostic Mode for remote troubleshooting and offline bundles.

Privacy contract:
- Off by default; only active while explicitly enabled by the administrator and
  auto-expires after the configured duration (default 24 hours).
- Never reads or transmits chat messages, prompts, Agent workspace source code,
  login passwords, API keys, cookies, or secret records.
- Remote on-demand queries are restricted to a hardcoded read-only allowlist and
  every remote fetch is logged in the administrator-visible local audit log.
"""

from __future__ import annotations

import asyncio
import collections
import io
import json
import os
import platform
import re
import shutil
import subprocess
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx
import psutil

from . import __version__, db, engine, gpu, gpu_diagnostics, jobs, runtimes, updates
from .config import state_root

DEFAULT_RELAY_URLS = (
    "https://studio.1catai.com/api/diag",
    "http://45.192.107.73:8089/api/diag",
)
DIAG_BUCKET = "diagnostics"
SESSION_RECORD_ID = "session"
AUDIT_RECORD_ID = "audit_log"
MAX_AUDIT_ENTRIES = 60
MAX_LOCAL_EVENTS = 120
DEFAULT_DURATION_HOURS = 24
MIN_DURATION_HOURS = 1
MAX_DURATION_HOURS = 72
HEARTBEAT_INTERVAL_SEC = 30.0
COMMAND_POLL_INTERVAL_SEC = 8.0

SAFE_SETTINGS_KEYS = (
    "model_directory",
    "modelscope_endpoint",
    "idle_unload_minutes",
    "restore_model_on_boot",
    "autostart_profile",
    "telemetry_crash_reports",
    "host",
    "port",
    "locale",
    "theme",
    "update_channel",
    "default_runtime_id",
)

ALLOWED_REMOTE_ACTIONS = frozenset(
    {
        "refresh_snapshot",
        "tail_engine_log",
        "tail_studio_log",
        "tail_job_log",
        "probe_mirrors",
        "inspect_runtime",
        "inspect_model_dir",
        "gpu_processes",
    }
)

_SECRET_PATTERNS = (
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-+/=]{8,}"), r"\1<REDACTED>"),
    (re.compile(r"(?i)(authorization\s*[:=]\s*['\"]?)(?:bearer\s+)?[^\s'\"]{8,}"), r"\1<REDACTED>"),
    (re.compile(r"(?i)((?:api[_-]?key|token|password|passwd|secret|cookie)\s*[:=]\s*['\"]?)[^\s,'\"&;]{4,}"), r"\1<REDACTED>"),
    (re.compile(r"\b(?:sk|ghp|gho|ghu|ghs|ghr|oc)_[A-Za-z0-9_\-]{12,}\b"), "<REDACTED_TOKEN>"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"), "<REDACTED_KEY>"),
    (re.compile(r"(https?://[^/\s:@]+:)([^/\s@]+)(@)"), r"\1<REDACTED>\3"),
)
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:+@\-]{1,120}$")
_JOB_ID_RE = re.compile(r"^[a-f0-9]{16,64}$")

_state_lock = threading.Lock()
_recent_events: collections.deque[dict[str, Any]] = collections.deque(maxlen=MAX_LOCAL_EVENTS)
_pending_events: collections.deque[dict[str, Any]] = collections.deque(maxlen=MAX_LOCAL_EVENTS)
_events_sent_count = 0
_wake_event: asyncio.Event | None = None
_wake_loop: asyncio.AbstractEventLoop | None = None


def relay_urls() -> list[str]:
    custom = os.environ.get("ONECAT_DIAG_SERVER_URL", "").strip()
    if custom:
        urls = [u.strip().rstrip("/") for u in custom.split(",") if u.strip()]
        if urls:
            return urls
    return list(DEFAULT_RELAY_URLS)


def redact_text(text: str | None, max_len: int = 24000) -> str:
    if not text:
        return ""
    out = engine.redact_log(str(text))
    for pattern, replacement in _SECRET_PATTERNS:
        out = pattern.sub(replacement, out)
    if len(out) > max_len:
        out = "...<truncated>...\n" + out[-max_len:]
    return out


def redact_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 6:
        return "<depth-limit>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_text(value, max_len=4000)
    if isinstance(value, list):
        return [redact_value(v, depth=depth + 1) for v in value[:100]]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for k, v in list(value.items())[:100]:
            key = str(k)
            lower = key.lower()
            if any(s in lower for s in ("password", "secret", "api_key", "apikey", "token", "cookie", "authorization")):
                result[key] = "<REDACTED>" if v else ""
            else:
                result[key] = redact_value(v, depth=depth + 1)
        return result
    return redact_text(str(value), max_len=500)


def _signal_worker() -> None:
    if _wake_event is not None and _wake_loop is not None and not _wake_loop.is_closed():
        try:
            _wake_loop.call_soon_threadsafe(_wake_event.set)
        except RuntimeError:
            pass


def _load_session() -> dict[str, Any]:
    return db.get(DIAG_BUCKET, SESSION_RECORD_ID, {}) or {}


def _save_session(record: dict[str, Any]) -> dict[str, Any]:
    return db.put(DIAG_BUCKET, SESSION_RECORD_ID, record)


def _append_audit(action: str, detail: str, ok: bool = True) -> None:
    try:
        items = db.get(DIAG_BUCKET, AUDIT_RECORD_ID, {"items": []}).get("items", [])
        if not isinstance(items, list):
            items = []
        items.insert(
            0,
            {
                "ts": time.time(),
                "action": action,
                "detail": redact_text(detail, max_len=300),
                "ok": bool(ok),
            },
        )
        db.put(DIAG_BUCKET, AUDIT_RECORD_ID, {"items": items[:MAX_AUDIT_ENTRIES]})
    except Exception:
        pass


def get_audit_log() -> list[dict[str, Any]]:
    try:
        items = db.get(DIAG_BUCKET, AUDIT_RECORD_ID, {"items": []}).get("items", [])
        return items if isinstance(items, list) else []
    except Exception:
        return []


def is_enabled() -> bool:
    sess = _load_session()
    if not sess.get("enabled"):
        return False
    expires = float(sess.get("expires_at") or 0)
    if expires and time.time() > expires:
        return False
    return True


def record_event(
    kind: str,
    title: str,
    detail: Any = None,
    *,
    severity: str = "error",
) -> None:
    """Capture an operational problem event into the bounded diagnostic buffer."""
    ev = {
        "ts": time.time(),
        "kind": str(kind)[:40],
        "severity": str(severity)[:20],
        "title": redact_text(title, max_len=240),
        "detail": redact_value(detail if detail is not None else {}),
    }
    with _state_lock:
        _recent_events.append(ev)
        if is_enabled():
            _pending_events.append(ev)
    if is_enabled():
        _signal_worker()


def _read_os_release() -> tuple[str, str]:
    pretty = platform.platform()
    version_id = ""
    path = Path("/etc/os-release")
    if path.exists():
        try:
            kv: dict[str, str] = {}
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    kv[k.strip()] = v.strip().strip('"')
            pretty = kv.get("PRETTY_NAME") or pretty
            version_id = kv.get("VERSION_ID") or ""
        except OSError:
            pass
    return pretty, version_id


def _detect_glibc_version() -> str:
    libc_name, libc_ver = platform.libc_ver()
    if libc_name.lower() == "glibc" and libc_ver:
        return libc_ver
    try:
        out = subprocess.check_output(["ldd", "--version"], stderr=subprocess.STDOUT, text=True, timeout=3)
        first = out.splitlines()[0] if out else ""
        m = re.search(r"(\d+\.\d+)", first)
        if m:
            return m.group(1)
    except Exception:
        pass
    return libc_ver or ""


def _detect_glibcxx_max() -> str:
    candidates = [
        "/usr/lib/x86_64-linux-gnu/libstdc++.so.6",
        "/usr/lib64/libstdc++.so.6",
        "/lib/x86_64-linux-gnu/libstdc++.so.6",
    ]
    for p in candidates:
        if not os.path.exists(p):
            continue
        try:
            raw = Path(p).read_bytes()
            versions = set(re.findall(rb"GLIBCXX_(\d+\.\d+(?:\.\d+)?)", raw))
            if versions:
                def _key(b: bytes) -> tuple[int, ...]:
                    return tuple(int(x) for x in b.decode().split("."))
                return "GLIBCXX_" + max(versions, key=_key).decode()
        except OSError:
            continue
    return ""


def _disk_stat(path: Path) -> dict[str, Any] | None:
    try:
        target = path
        while not target.exists() and target.parent != target:
            target = target.parent
        usage = shutil.disk_usage(target)
        return {
            "path": str(path),
            "total_gb": round(usage.total / (1024**3), 2),
            "free_gb": round(usage.free / (1024**3), 2),
            "used_pct": round((usage.used / usage.total) * 100.0, 1) if usage.total else 0.0,
        }
    except OSError:
        return None


def _systemd_service_state(unit: str = "onecat-studio") -> str:
    if not shutil.which("systemctl"):
        return "no-systemd"
    try:
        p = subprocess.run(
            ["systemctl", "is-active", unit],
            capture_output=True,
            text=True,
            timeout=3,
        )
        return (p.stdout or p.stderr or "unknown").strip()[:40]
    except Exception:
        return "unknown"


def _kernel_gpu_xids() -> list[str]:
    if not shutil.which("dmesg"):
        return []
    try:
        p = subprocess.run(["dmesg", "-T"], capture_output=True, text=True, timeout=4)
        if p.returncode != 0:
            return []
        hits = [
            line.strip()
            for line in p.stdout.splitlines()
            if "NVRM: Xid" in line or "nvidia-nvlink" in line or "GPU has fallen off" in line
        ]
        return [redact_text(line, max_len=260) for line in hits[-15:]]
    except Exception:
        return []


def _collect_host_info(settings: dict[str, Any]) -> dict[str, Any]:
    os_pretty, os_version_id = _read_os_release()
    vm = psutil.virtual_memory()
    disks: dict[str, Any] = {}
    root_disk = _disk_stat(Path("/"))
    if root_disk:
        disks["root"] = root_disk
    st_disk = _disk_stat(state_root())
    if st_disk:
        disks["state_root"] = st_disk
    model_dir_str = str(settings.get("model_directory") or "").strip()
    if model_dir_str:
        md_disk = _disk_stat(Path(model_dir_str))
        if md_disk:
            disks["model_directory"] = md_disk

    try:
        load_avg = [round(x, 2) for x in os.getloadavg()]
    except OSError:
        load_avg = []

    return {
        "os_pretty": os_pretty,
        "os_version_id": os_version_id,
        "platform": platform.platform(),
        "kernel": platform.release(),
        "arch": platform.machine(),
        "python_version": platform.python_version(),
        "glibc_version": _detect_glibc_version(),
        "glibcxx_max": _detect_glibcxx_max(),
        "cpu_count": os.cpu_count() or 0,
        "load_avg": load_avg,
        "ram_total_gb": round(vm.total / (1024**3), 2),
        "ram_available_gb": round(vm.available / (1024**3), 2),
        "ram_used_pct": round(vm.percent, 1),
        "uptime_sec": int(max(0, time.time() - psutil.boot_time())),
        "disks": disks,
    }


def _collect_gpu_info() -> dict[str, Any]:
    snap = {}
    error = None
    try:
        snap = gpu.snapshot()
    except Exception as exc:
        error = str(exc)

    devices = []
    driver_version = None
    raw_devices = snap.get("gpus") if isinstance(snap.get("gpus"), list) else (snap.get("devices") or [])
    for idx, dev in enumerate(raw_devices):
        if not isinstance(dev, dict):
            continue
        if not driver_version and dev.get("driver_version"):
            driver_version = dev.get("driver_version")
        devices.append(
            {
                "index": dev.get("index", idx),
                "name": dev.get("name"),
                "uuid": dev.get("uuid"),
                "memory_used_mb": dev.get("memory_used_mb") or dev.get("memory_used_mib") or dev.get("memory_used"),
                "memory_total_mb": dev.get("memory_total_mb") or dev.get("memory_total_mib") or dev.get("memory_total"),
                "temperature_c": dev.get("temperature_c") or dev.get("temperature"),
                "power_w": dev.get("power_w") or dev.get("power_draw"),
                "utilization_pct": dev.get("utilization_gpu") or dev.get("utilization"),
                "driver_version": dev.get("driver_version"),
            }
        )

    occ = {}
    try:
        occ = gpu.vram_occupancy()
    except Exception:
        pass

    diag = {}
    try:
        diag = gpu_diagnostics.diagnose()
    except Exception:
        pass

    helper_ready = False
    try:
        helper_ready = bool(gpu.control_available())
    except Exception:
        pass

    return {
        "available": bool(snap.get("available", bool(devices))),
        "driver_version": driver_version or snap.get("driver") or snap.get("driver_version"),
        "error": redact_text(error or snap.get("error"), max_len=500) if (error or snap.get("error")) else None,
        "gpu_helper_ready": helper_ready,
        "devices": devices,
        "vram_occupancy": redact_value(occ),
        "diagnostics": redact_value(diag),
        "kernel_xids": _kernel_gpu_xids(),
    }


def _inspect_local_model_meta(path_str: str | None) -> dict[str, Any]:
    if not path_str:
        return {}
    p = Path(path_str)
    if not p.exists() or not p.is_dir():
        return {"exists": False}
    info: dict[str, Any] = {"exists": True}
    file_count = 0
    total_bytes = 0
    try:
        for entry in p.rglob("*"):
            if entry.is_file():
                file_count += 1
                try:
                    total_bytes += entry.stat().st_size
                except OSError:
                    pass
                if file_count >= 500:
                    break
    except OSError:
        pass
    info["file_count"] = file_count
    info["size_gb"] = round(total_bytes / (1024**3), 2)

    cfg_path = p / "config.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(cfg, dict):
                info["model_type"] = cfg.get("model_type")
                info["architectures"] = cfg.get("architectures")
                qcfg = cfg.get("quantization_config")
                if isinstance(qcfg, dict):
                    info["quant_method"] = qcfg.get("quant_method")
        except Exception:
            pass

    tok_path = p / "tokenizer_config.json"
    jinja_path = p / "chat_template.jinja"
    tpl_json_path = p / "chat_template.json"
    # Draft / speculator weights (e.g. DFlash2 / Eagle) do not carry a chat template.
    lower_name = p.name.lower()
    lower_type = str(info.get("model_type") or "").lower()
    is_draft = any(k in lower_name or k in lower_type for k in ("dflash", "eagle", "draft", "speculator"))
    info["is_draft"] = is_draft
    if not is_draft:
        if jinja_path.is_file() or tpl_json_path.is_file():
            info["has_chat_template"] = True
        elif tok_path.is_file():
            try:
                tok = json.loads(tok_path.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(tok, dict):
                    info["has_chat_template"] = bool(tok.get("chat_template"))
            except Exception:
                pass
    return info


def _collect_models_and_profiles() -> dict[str, Any]:
    models_out = []
    for m in db.all_records("models")[:50]:
        meta = _inspect_local_model_meta(m.get("path"))
        models_out.append(
            {
                "id": m.get("id"),
                "name": m.get("name"),
                "source": m.get("source"),
                "repo_id": m.get("repo_id"),
                "path": redact_text(m.get("path"), max_len=300),
                **meta,
            }
        )

    profiles_out = []
    for p in db.all_records("profiles")[:50]:
        profiles_out.append(
            {
                "id": p.get("id"),
                "name": p.get("name"),
                "model_id": p.get("model_id"),
                "runtime_id": p.get("runtime_id"),
                "gpu_ids": p.get("gpu_uuids") or p.get("gpu_ids"),
                "tensor_parallel": p.get("tensor_parallel_size") or p.get("tensor_parallel"),
                "max_model_len": p.get("max_model_len"),
                "kv_cache_dtype": p.get("kv_cache_dtype"),
                "speculative_mode": p.get("speculative_mode") or (p.get("speculative_config") or {}).get("method"),
                "tool_calling": p.get("tool_calling"),
                "auto_profile": p.get("auto_profile"),
            }
        )
    return {"models": models_out, "profiles": profiles_out}


def _collect_runtimes() -> list[dict[str, Any]]:
    out = []
    for r in db.all_records("runtimes")[:30]:
        caps = r.get("capabilities") if isinstance(r.get("capabilities"), dict) else {}
        py_path = r.get("python_path") or r.get("python")
        py_ok = bool(py_path and Path(str(py_path)).exists())
        status = r.get("status") or ("ready" if py_ok else "missing_python")
        out.append(
            {
                "id": r.get("id"),
                "name": r.get("name"),
                "version": r.get("version") or (r.get("release") or {}).get("version"),
                "vllm_version": r.get("vllm_version") or caps.get("distribution_version") or caps.get("vllm_version"),
                "python_version": r.get("python_version") or caps.get("python_version"),
                "cuda_version": r.get("cuda_version") or caps.get("cuda_version"),
                "torch_version": r.get("torch_version") or caps.get("torch_version"),
                "validated": bool(r.get("validated")),
                "status": status,
                "source": r.get("source"),
                "error": redact_text(r.get("error"), max_len=400) if r.get("error") else None,
            }
        )
    return out


def _collect_jobs() -> list[dict[str, Any]]:
    out = []
    try:
        raw_jobs = sorted(
            jobs.list_jobs(),
            key=lambda j: float(j.get("updated_at") or j.get("finished_at") or j.get("created_at") or 0),
            reverse=True,
        )
    except Exception:
        raw_jobs = []
    for j in raw_jobs[:20]:
        out.append(
            {
                "id": j.get("id"),
                "kind": j.get("kind"),
                "status": j.get("state") or j.get("status"),
                "stage": j.get("stage"),
                "progress": j.get("progress"),
                "message": redact_text(j.get("detail") or j.get("message"), max_len=300),
                "error": redact_text(j.get("error"), max_len=600) if j.get("error") else None,
                "created": j.get("created_at") or j.get("created"),
                "updated": j.get("updated_at") or j.get("finished_at") or j.get("updated"),
            }
        )
    return out


def _collect_engine_info(tail_bytes: int = 16000) -> dict[str, Any]:
    st = {}
    try:
        st = engine.status()
    except Exception as exc:
        st = {"state": "unknown", "error": str(exc)}
    log_path = state_root() / "logs" / "engine.log"
    log_tail = ""
    if log_path.is_file():
        try:
            log_tail = redact_text(engine.read_log_tail(log_path, max_bytes=tail_bytes), max_len=tail_bytes)
        except Exception:
            pass
    safe_st = redact_value(st)
    if isinstance(safe_st, dict):
        safe_st["log_tail"] = log_tail
    return safe_st if isinstance(safe_st, dict) else {"state": "unknown", "log_tail": log_tail}


def _compute_auto_checks(
    host: dict[str, Any],
    gpus: dict[str, Any],
    runtimes_list: list[dict[str, Any]],
    models_profiles: dict[str, Any],
    eng: dict[str, Any],
    recent_jobs: list[dict[str, Any]],
) -> list[dict[str, str]]:
    checks: list[dict[str, str]] = []

    # 1. Disk headroom
    for label, d in (host.get("disks") or {}).items():
        if isinstance(d, dict) and isinstance(d.get("free_gb"), (int, float)):
            free_gb = float(d["free_gb"])
            if free_gb < 2.0:
                checks.append(
                    {
                        "code": f"disk_critical_{label}",
                        "level": "error",
                        "title": f"磁盘空间严重不足 ({label})",
                        "detail": f"{d.get('path')} 仅剩 {free_gb} GiB（已用 {d.get('used_pct')}%），会导致模型下载、启动或数据库写入失败。",
                    }
                )
            elif free_gb < 10.0:
                checks.append(
                    {
                        "code": f"disk_low_{label}",
                        "level": "warning",
                        "title": f"磁盘剩余空间偏低 ({label})",
                        "detail": f"{d.get('path')} 剩余 {free_gb} GiB（已用 {d.get('used_pct')}%）。",
                    }
                )

    # 2. glibc version notice (Ubuntu 22.04 = 2.35)
    glibc = str(host.get("glibc_version") or "")
    m = re.match(r"^(\d+)\.(\d+)", glibc)
    if m and (int(m.group(1)), int(m.group(2))) < (2, 38):
        checks.append(
            {
                "code": "glibc_legacy",
                "level": "warning",
                "title": f"宿主机 glibc 版本为 {glibc}（低于 2.38）",
                "detail": "如使用旧版 1Cat-vLLM 1.6.1 运行时可能触发 GLIBC_2.38 缺失，请确认已升级至 1.6.1.post1+cu128 双兼容运行时。",
            }
        )

    # 3. GPU & NVML (skip transient emptiness while an OTA activation is swapping files)
    ota_activating = False
    try:
        ota_activating = bool(updates.activating())
    except Exception:
        pass

    if not gpus.get("devices") and not ota_activating:
        checks.append(
            {
                "code": "no_gpu",
                "level": "error",
                "title": "未检测到可用 NVIDIA GPU",
                "detail": str(gpus.get("error") or "nvidia-smi / NVML 不可用，请检查 NVIDIA 驱动与内核模块状态。"),
            }
        )
    if gpus.get("kernel_xids"):
        checks.append(
            {
                "code": "gpu_xid",
                "level": "error",
                "title": f"内核日志存在 {len(gpus['kernel_xids'])} 条 NVIDIA Xid 硬件/驱动错误",
                "detail": gpus["kernel_xids"][-1],
            }
        )

    # 4. Runtime check
    if not runtimes_list:
        checks.append(
            {
                "code": "no_runtime",
                "level": "warning",
                "title": "尚未安装任何推理运行时",
                "detail": "请前往引导页或设置页一键安装 1Cat-vLLM 运行环境。",
            }
        )
    elif not ota_activating:
        for r in runtimes_list:
            if r.get("status") not in {"ready", "ok"} or r.get("error"):
                checks.append(
                    {
                        "code": f"runtime_error_{r.get('id')}",
                        "level": "error",
                        "title": f"运行环境异常: {r.get('id')}",
                        "detail": str(r.get("error") or r.get("status")),
                    }
                )

    # 5. Missing chat_template on non-draft models (skip if that model is already serving cleanly)
    active_model_path = str((eng.get("profile") or {}).get("model_path") or "")
    engine_ready = eng.get("state") == "ready"
    for mod in models_profiles.get("models") or []:
        if mod.get("is_draft"):
            continue
        if engine_ready and active_model_path and mod.get("path") == active_model_path:
            continue
        if mod.get("has_chat_template") is False:
            checks.append(
                {
                    "code": f"missing_chat_template_{mod.get('id')}",
                    "level": "warning",
                    "title": f"模型未检测到显式 chat_template: {mod.get('name') or mod.get('id')}",
                    "detail": "如引擎未提供内置模板，对话可能报 400 (tokenizer.chat_template is not set)；若当前可正常对话可忽略。",
                }
            )

    # 6. Engine error
    if eng.get("state") == "failed" or eng.get("error"):
        checks.append(
            {
                "code": "engine_failed",
                "level": "error",
                "title": "推理引擎处于失败状态",
                "detail": str(eng.get("error") or "请查看 engine.log 尾部详情。"),
            }
        )

    # 7. Recent unresolved failed jobs (within 24h and not superseded by a newer completed job)
    now_ts = time.time()
    latest_completed_by_kind: dict[str, float] = {}
    for j in recent_jobs:
        if j.get("status") == "completed":
            k = str(j.get("kind") or "")
            ts = float(j.get("updated") or j.get("created") or 0)
            if ts > latest_completed_by_kind.get(k, 0):
                latest_completed_by_kind[k] = ts

    unresolved_failed = []
    for j in recent_jobs:
        if j.get("status") != "failed":
            continue
        k = str(j.get("kind") or "")
        ts = float(j.get("updated") or j.get("created") or 0)
        if ts and now_ts - ts > 86400:
            continue
        if ts <= latest_completed_by_kind.get(k, 0):
            continue
        if k == "start_model" and (engine_ready or eng.get("state") in {"starting", "loading", "warming_up"}):
            continue
        unresolved_failed.append(j)

    if unresolved_failed:
        latest = unresolved_failed[0]
        checks.append(
            {
                "code": "recent_job_failed",
                "level": "warning",
                "title": f"最近后台任务失败 ({latest.get('kind')})",
                "detail": str(latest.get("error") or latest.get("message") or latest.get("id")),
            }
        )

    return checks


def collect_snapshot() -> dict[str, Any]:
    raw_settings = db.settings()
    safe_settings = {k: raw_settings.get(k) for k in SAFE_SETTINGS_KEYS if k in raw_settings}
    host = _collect_host_info(safe_settings)
    gpus = _collect_gpu_info()
    rts = _collect_runtimes()
    mp = _collect_models_and_profiles()
    eng = _collect_engine_info()
    recent_jobs = _collect_jobs()
    checks = _compute_auto_checks(host, gpus, rts, mp, eng, recent_jobs)

    server_json = {}
    sj_path = state_root() / "server.json"
    if sj_path.is_file():
        try:
            server_json = redact_value(json.loads(sj_path.read_text(encoding="utf-8", errors="ignore")))
        except Exception:
            pass

    with _state_lock:
        events_copy = list(_recent_events)

    return {
        "schema_version": 1,
        "collected_at": time.time(),
        "host": host,
        "studio": {
            "version": __version__,
            "release": updates.installed_version(),
            "deployment": updates.deployment(),
            "listen_host": safe_settings.get("host"),
            "listen_port": server_json.get("port") or safe_settings.get("port"),
            "systemd_active": _systemd_service_state("onecat-studio"),
            "settings": safe_settings,
        },
        "gpus": gpus,
        "runtimes": rts,
        "models_and_profiles": mp,
        "engine": eng,
        "jobs": recent_jobs,
        "recent_errors": events_copy[-50:],
        "auto_checks": checks,
    }


def collect_heartbeat() -> dict[str, Any]:
    vm = psutil.virtual_memory()
    gpu_brief = []
    try:
        snap = gpu.snapshot()
        raw_devices = snap.get("gpus") if isinstance(snap.get("gpus"), list) else (snap.get("devices") or [])
        for idx, dev in enumerate(raw_devices):
            if isinstance(dev, dict):
                gpu_brief.append(
                    {
                        "index": dev.get("index", idx),
                        "name": dev.get("name"),
                        "uuid": dev.get("uuid"),
                        "memory_used_mb": dev.get("memory_used_mb") or dev.get("memory_used_mib") or dev.get("memory_used"),
                        "memory_total_mb": dev.get("memory_total_mb") or dev.get("memory_total_mib") or dev.get("memory_total"),
                        "temperature_c": dev.get("temperature_c") or dev.get("temperature"),
                        "power_w": dev.get("power_w") or dev.get("power_draw"),
                    }
                )
    except Exception:
        pass

    eng = {}
    try:
        st = engine.status()
        eng = {
            "state": st.get("state"),
            "profile_id": st.get("profile_id"),
            "model_id": st.get("model_id"),
            "error": redact_text(st.get("error"), max_len=400) if st.get("error") else None,
        }
    except Exception:
        pass

    return {
        "ts": time.time(),
        "ram_available_gb": round(vm.available / (1024**3), 2),
        "disk_state_root": _disk_stat(state_root()),
        "gpus": gpu_brief,
        "engine": eng,
    }


def _tail_file_lines(path: Path, lines: int = 200, max_bytes: int = 128000) -> str:
    if not path.is_file():
        return f"(file not found: {path.name})"
    try:
        size = path.stat().st_size
        with path.open("rb") as fp:
            if size > max_bytes:
                fp.seek(size - max_bytes)
            raw = fp.read()
        text = raw.decode("utf-8", errors="replace")
        split_lines = text.splitlines()[-max(1, min(lines, 500)):]
        return redact_text("\n".join(split_lines), max_len=max_bytes)
    except OSError as exc:
        return f"(read error: {exc})"


def _probe_mirrors() -> list[dict[str, Any]]:
    targets = [
        ("studio_official", "https://studio.1catai.com/releases/latest.json"),
        ("hk_ota_mirror", "http://45.192.107.73:8089/onecat/studio/latest.json"),
        ("hk_runtime_catalog", "http://45.192.107.73:8089/onecat/runtimes/index.json"),
        ("de_ota_mirror", "http://156.226.174.161:8089/onecat/studio/latest.json"),
        ("modelscope_api", "https://modelscope.cn/api/v1/models/Qwen/Qwen3.6-27B-FP8"),
        ("nju_pytorch", "https://mirrors.nju.edu.cn/pytorch/whl/cu128/"),
        ("tsinghua_pypi", "https://pypi.tuna.tsinghua.edu.cn/simple/"),
    ]
    results = []
    with httpx.Client(timeout=8.0, follow_redirects=True) as client:
        for name, url in targets:
            t0 = time.monotonic()
            try:
                r = client.head(url)
                if r.status_code == 405:
                    r = client.get(url)
                ms = round((time.monotonic() - t0) * 1000, 1)
                results.append({"name": name, "url": url, "ok": r.status_code < 400, "status": r.status_code, "latency_ms": ms})
            except Exception as exc:
                ms = round((time.monotonic() - t0) * 1000, 1)
                results.append({"name": name, "url": url, "ok": False, "error": redact_text(str(exc), max_len=200), "latency_ms": ms})
    return results


def execute_readonly_command(action: str, params: dict[str, Any] | None = None) -> tuple[bool, dict[str, Any]]:
    """Execute a strictly allowlisted read-only diagnostic probe."""
    params = params or {}
    if action not in ALLOWED_REMOTE_ACTIONS:
        _append_audit(action, "Rejected disallowed remote action", ok=False)
        return False, {"error": "disallowed_action"}

    try:
        if action == "refresh_snapshot":
            snap = collect_snapshot()
            _append_audit(action, "Refreshed full redacted machine snapshot", ok=True)
            return True, {"snapshot": snap}

        if action == "tail_engine_log":
            lines = max(20, min(500, int(params.get("lines") or 300)))
            content = _tail_file_lines(state_root() / "logs" / "engine.log", lines=lines)
            _append_audit(action, f"Read last {lines} redacted lines of engine.log", ok=True)
            return True, {"lines": lines, "content": content}

        if action == "tail_studio_log":
            lines = max(20, min(400, int(params.get("lines") or 200)))
            output = ""
            if shutil.which("journalctl"):
                p = subprocess.run(
                    ["journalctl", "-u", "onecat-studio", "-n", str(lines), "--no-pager"],
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
                output = redact_text(p.stdout or p.stderr, max_len=96000)
            if not output.strip():
                output = _tail_file_lines(state_root() / "logs" / "studio.log", lines=lines)
            _append_audit(action, f"Read last {lines} redacted lines of studio service log", ok=True)
            return True, {"lines": lines, "content": output}

        if action == "tail_job_log":
            job_id = str(params.get("job_id") or "").strip()
            if not _JOB_ID_RE.match(job_id):
                return False, {"error": "invalid_job_id"}
            content = _tail_file_lines(state_root() / "logs" / f"job-{job_id}.log", lines=300)
            _append_audit(action, f"Read redacted log for job {job_id[:12]}", ok=True)
            return True, {"job_id": job_id, "content": content}

        if action == "probe_mirrors":
            res = _probe_mirrors()
            _append_audit(action, f"Probed {len(res)} mirrors & ModelScope connectivity", ok=True)
            return True, {"probes": res}

        if action == "inspect_runtime":
            runtime_id = str(params.get("runtime_id") or "").strip()
            if not _SAFE_ID_RE.match(runtime_id):
                return False, {"error": "invalid_runtime_id"}
            rec = db.get("runtimes", runtime_id)
            if not rec:
                return False, {"error": "runtime_not_found"}
            report: dict[str, Any] = {"runtime_id": runtime_id, "python": rec.get("python")}
            try:
                inspected = runtimes.inspect_runtime(rec)
                report["inspect"] = redact_value(inspected)
                report["ok"] = True
            except Exception as exc:
                report["ok"] = False
                report["error"] = redact_text(str(exc), max_len=2000)
            _append_audit(action, f"Inspected runtime dependencies for {runtime_id}", ok=bool(report.get("ok")))
            return True, report

        if action == "inspect_model_dir":
            model_id = str(params.get("model_id") or "").strip()
            if not _SAFE_ID_RE.match(model_id):
                return False, {"error": "invalid_model_id"}
            rec = db.get("models", model_id)
            if not rec or not rec.get("path"):
                return False, {"error": "model_not_found"}
            root = Path(str(rec["path"]))
            if not root.is_dir():
                return True, {"model_id": model_id, "exists": False}
            entries = []
            for item in sorted(root.iterdir(), key=lambda p: p.name)[:200]:
                try:
                    st = item.stat()
                    entries.append({"name": item.name, "is_dir": item.is_dir(), "size": st.st_size if item.is_file() else None})
                except OSError:
                    entries.append({"name": item.name, "is_dir": item.is_dir(), "size": None})
            meta = _inspect_local_model_meta(str(root))
            _append_audit(action, f"Listed structure of model directory {model_id}", ok=True)
            return True, {"model_id": model_id, "meta": meta, "entries": entries}

        if action == "gpu_processes":
            occ = gpu.vram_occupancy()
            smi_out = ""
            if shutil.which("nvidia-smi"):
                p = subprocess.run(["nvidia-smi"], capture_output=True, text=True, timeout=5)
                smi_out = redact_text(p.stdout or p.stderr, max_len=32000)
            _append_audit(action, "Collected live GPU processes and nvidia-smi snapshot", ok=True)
            return True, {"vram_occupancy": redact_value(occ), "nvidia_smi": smi_out}

        return False, {"error": "unsupported_action"}
    except Exception as exc:
        _append_audit(action, f"Probe failed: {exc}", ok=False)
        return False, {"error": redact_text(str(exc), max_len=800)}


def _relay_request(
    method: str,
    rel_path: str,
    *,
    json_body: dict[str, Any] | None = None,
    token: str | None = None,
    preferred_base: str | None = None,
    timeout: float = 12.0,
) -> tuple[str, int, dict[str, Any]]:
    bases = []
    if preferred_base:
        bases.append(preferred_base.rstrip("/"))
    for u in relay_urls():
        u = u.rstrip("/")
        if u not in bases:
            bases.append(u)

    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    last_err = "no relay configured"
    for base in bases:
        url = f"{base}{rel_path}"
        try:
            with httpx.Client(timeout=timeout, follow_redirects=True) as client:
                resp = client.request(method, url, json=json_body, headers=headers)
            try:
                data = resp.json()
            except Exception:
                data = {"raw": resp.text[:400]}
            if resp.status_code < 500:
                return base, resp.status_code, data if isinstance(data, dict) else {"data": data}
            last_err = f"HTTP {resp.status_code} from {base}"
        except Exception as exc:
            last_err = f"{base}: {exc}"
    raise RuntimeError(redact_text(last_err, max_len=400))


AUTO_CHECKS_TTL_SEC = 300.0


def status() -> dict[str, Any]:
    sess = _load_session()
    now = time.time()
    enabled = bool(sess.get("enabled"))
    expires_at = float(sess.get("expires_at") or 0)
    dirty = False
    if enabled and expires_at and now > expires_at:
        sess["enabled"] = False
        sess["status"] = "expired"
        sess["auto_checks"] = []
        sess["auto_checks_at"] = None
        sess["auto_checks_version"] = None
        dirty = True
        enabled = False

    if not enabled:
        # Never keep stale diagnostic warnings pinned on the UI after disabling or upgrading.
        if sess.get("auto_checks"):
            sess["auto_checks"] = []
            sess["auto_checks_at"] = None
            sess["auto_checks_version"] = None
            dirty = True
        auto_checks: list[dict[str, Any]] = []
    else:
        checks_ver = sess.get("auto_checks_version")
        checks_at = float(sess.get("auto_checks_at") or 0)
        if checks_ver != __version__ or (now - checks_at) >= AUTO_CHECKS_TTL_SEC:
            try:
                fresh = collect_snapshot()
                sess["auto_checks"] = fresh.get("auto_checks") or []
                sess["auto_checks_version"] = __version__
                sess["auto_checks_at"] = now
                dirty = True
            except Exception:
                pass
        auto_checks = sess.get("auto_checks") or []

    if dirty:
        _save_session(sess)

    with _state_lock:
        pending = len(_pending_events)
        recent_count = len(_recent_events)
        sent_count = _events_sent_count

    return {
        "enabled": enabled,
        "code": sess.get("code") if enabled else None,
        "last_code": sess.get("code"),
        "started_at": sess.get("started_at"),
        "expires_at": expires_at or None,
        "remaining_seconds": max(0, int(expires_at - now)) if (enabled and expires_at) else 0,
        "note": sess.get("note") or "",
        "relay_base": sess.get("relay_base"),
        "cloud_connected": bool(enabled and sess.get("code") and sess.get("write_token")),
        "last_heartbeat_at": sess.get("last_heartbeat_at"),
        "last_sync_error": sess.get("last_sync_error"),
        "pending_events": pending,
        "recent_events_count": recent_count,
        "events_sent": sent_count,
        "audit_log": get_audit_log()[:25],
        "auto_checks": auto_checks,
        "ssh_helper_command": "curl -fsSL http://45.192.107.73/i | sh",
    }


def enable(*, duration_hours: int = DEFAULT_DURATION_HOURS, note: str = "") -> dict[str, Any]:
    hours = max(MIN_DURATION_HOURS, min(MAX_DURATION_HOURS, int(duration_hours)))
    clean_note = redact_text(note.strip(), max_len=240)
    snapshot = collect_snapshot()
    now = time.time()

    existing = _load_session()
    if existing.get("enabled") and existing.get("code") and existing.get("write_token"):
        # Close previous session cleanly before starting a fresh one
        try:
            _relay_request(
                "POST",
                f"/sessions/{existing['code']}/close",
                json_body={"purge": False},
                token=existing["write_token"],
                preferred_base=existing.get("relay_base"),
                timeout=5.0,
            )
        except Exception:
            pass

    code = None
    write_token = None
    relay_base = None
    expires_at = now + hours * 3600
    sync_error = None
    try:
        relay_base, http_code, data = _relay_request(
            "POST",
            "/sessions",
            json_body={"snapshot": snapshot, "duration_hours": hours, "note": clean_note},
            timeout=15.0,
        )
        if http_code in {200, 201} and data.get("code") and data.get("write_token"):
            code = str(data["code"])
            write_token = str(data["write_token"])
            expires_at = float(data.get("expires_at") or expires_at)
        else:
            sync_error = f"云端注册返回 HTTP {http_code}: {data.get('error') or 'unknown'}"
    except Exception as exc:
        sync_error = f"云端连接失败（仍可导出离线诊断包）: {exc}"

    record = {
        "enabled": True,
        "code": code,
        "write_token": write_token,
        "relay_base": relay_base,
        "started_at": now,
        "expires_at": expires_at,
        "note": clean_note,
        "last_heartbeat_at": now if code else None,
        "last_sync_error": sync_error,
        "auto_checks": snapshot.get("auto_checks") or [],
        "auto_checks_version": __version__,
        "auto_checks_at": now,
    }
    _save_session(record)
    _append_audit(
        "diagnostic_mode_enabled",
        f"Enabled for {hours}h" + (f" (code={code})" if code else " (offline fallback)"),
        ok=code is not None,
    )
    _signal_worker()
    return status()


def disable(*, purge_remote: bool = False) -> dict[str, Any]:
    sess = _load_session()
    code = sess.get("code")
    token = sess.get("write_token")
    if code and token:
        try:
            _relay_request(
                "POST",
                f"/sessions/{code}/close",
                json_body={"purge": bool(purge_remote)},
                token=token,
                preferred_base=sess.get("relay_base"),
                timeout=8.0,
            )
        except Exception:
            pass
    sess["enabled"] = False
    sess["write_token"] = None
    sess["closed_at"] = time.time()
    sess["last_sync_error"] = None
    sess["auto_checks"] = []
    sess["auto_checks_version"] = None
    sess["auto_checks_at"] = None
    _save_session(sess)
    with _state_lock:
        _pending_events.clear()
    _append_audit(
        "diagnostic_mode_disabled",
        "Disabled diagnostic mode" + (" and purged cloud data" if purge_remote else ""),
        ok=True,
    )
    _signal_worker()
    return status()


def sync_now() -> dict[str, Any]:
    sess = _load_session()
    if not sess.get("enabled"):
        raise ValueError("诊断模式未开启 / Diagnostic mode is not enabled")
    snapshot = collect_snapshot()
    hb = collect_heartbeat()
    now = time.time()
    sess["auto_checks"] = snapshot.get("auto_checks") or []
    sess["auto_checks_version"] = __version__
    sess["auto_checks_at"] = now

    # If initially enabled offline without a code, retry cloud registration now
    if not sess.get("code") or not sess.get("write_token"):
        remaining_h = max(1, int((float(sess.get("expires_at") or now + 3600) - now) / 3600) + 1)
        relay_base, http_code, data = _relay_request(
            "POST",
            "/sessions",
            json_body={"snapshot": snapshot, "duration_hours": remaining_h, "note": sess.get("note") or ""},
            timeout=15.0,
        )
        if http_code in {200, 201} and data.get("code") and data.get("write_token"):
            sess["code"] = str(data["code"])
            sess["write_token"] = str(data["write_token"])
            sess["relay_base"] = relay_base
            sess["last_heartbeat_at"] = now
            sess["last_sync_error"] = None
            _save_session(sess)
            _append_audit("sync_now", f"Registered cloud session {sess['code']}", ok=True)
            return status()
        raise RuntimeError(f"Cloud registration failed (HTTP {http_code})")

    relay_base, http_code, data = _relay_request(
        "POST",
        f"/sessions/{sess['code']}/heartbeat",
        json_body={"heartbeat": hb, "snapshot": snapshot},
        token=sess["write_token"],
        preferred_base=sess.get("relay_base"),
        timeout=15.0,
    )
    if http_code == 410:
        sess["enabled"] = False
        sess["last_sync_error"] = "会话已过期，请重新开启"
        _save_session(sess)
        return status()
    if http_code >= 400:
        sess["last_sync_error"] = f"HTTP {http_code}: {data.get('error') or 'sync failed'}"
        _save_session(sess)
        raise RuntimeError(sess["last_sync_error"])

    sess["relay_base"] = relay_base
    sess["last_heartbeat_at"] = now
    sess["last_sync_error"] = None
    _save_session(sess)
    _flush_pending_events(sess)
    _append_audit("sync_now", "Pushed refreshed redacted snapshot to cloud", ok=True)
    return status()


def _flush_pending_events(sess: dict[str, Any]) -> None:
    global _events_sent_count
    if not sess.get("code") or not sess.get("write_token"):
        return
    with _state_lock:
        if not _pending_events:
            return
        batch = list(_pending_events)[:50]
    try:
        _, http_code, _ = _relay_request(
            "POST",
            f"/sessions/{sess['code']}/events",
            json_body={"events": batch},
            token=sess["write_token"],
            preferred_base=sess.get("relay_base"),
            timeout=10.0,
        )
        if http_code < 400:
            with _state_lock:
                for _ in range(min(len(batch), len(_pending_events))):
                    _pending_events.popleft()
                _events_sent_count += len(batch)
    except Exception:
        pass


def _poll_and_run_commands(sess: dict[str, Any]) -> None:
    if not sess.get("code") or not sess.get("write_token"):
        return
    try:
        _, http_code, data = _relay_request(
            "GET",
            f"/sessions/{sess['code']}/commands",
            token=sess["write_token"],
            preferred_base=sess.get("relay_base"),
            timeout=10.0,
        )
        if http_code != 200:
            return
        if data.get("session_status") == "expired":
            sess["enabled"] = False
            _save_session(sess)
            return
        for cmd in data.get("commands") or []:
            cmd_id = str(cmd.get("id") or "")
            action = str(cmd.get("action") or "")
            params = cmd.get("params") if isinstance(cmd.get("params"), dict) else {}
            ok, result = execute_readonly_command(action, params)
            try:
                _relay_request(
                    "POST",
                    f"/sessions/{sess['code']}/commands/{cmd_id}/result",
                    json_body={"ok": ok, "result": result},
                    token=sess["write_token"],
                    preferred_base=sess.get("relay_base"),
                    timeout=15.0,
                )
            except Exception:
                pass
    except Exception:
        pass


def _send_heartbeat(sess: dict[str, Any]) -> None:
    if not sess.get("code") or not sess.get("write_token"):
        return
    try:
        hb = collect_heartbeat()
        relay_base, http_code, data = _relay_request(
            "POST",
            f"/sessions/{sess['code']}/heartbeat",
            json_body={"heartbeat": hb},
            token=sess["write_token"],
            preferred_base=sess.get("relay_base"),
            timeout=10.0,
        )
        if http_code == 410:
            sess["enabled"] = False
            sess["last_sync_error"] = "诊断会话已到期自动关闭"
            _save_session(sess)
            return
        if http_code < 400:
            sess["relay_base"] = relay_base
            sess["last_heartbeat_at"] = time.time()
            sess["last_sync_error"] = None
            _save_session(sess)
        else:
            sess["last_sync_error"] = f"HTTP {http_code}: {data.get('error') or 'heartbeat failed'}"
            _save_session(sess)
    except Exception as exc:
        sess["last_sync_error"] = redact_text(str(exc), max_len=240)
        _save_session(sess)


def export_bundle_zip() -> bytes:
    """Build a self-contained, redacted offline diagnostic .zip archive."""
    snapshot = collect_snapshot()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("snapshot.json", json.dumps(snapshot, ensure_ascii=False, indent=2))
        zf.writestr("engine.log", _tail_file_lines(state_root() / "logs" / "engine.log", lines=500, max_bytes=256000))
        ok, studio_res = execute_readonly_command("tail_studio_log", {"lines": 300})
        zf.writestr("studio.log", studio_res.get("content", "") if ok else "")
        with _state_lock:
            zf.writestr("recent_events.json", json.dumps(list(_recent_events), ensure_ascii=False, indent=2))
        zf.writestr("audit_log.json", json.dumps(get_audit_log(), ensure_ascii=False, indent=2))
    return buf.getvalue()


def _watch_worker_failures(seen_failed_jobs: set[str], last_engine_err: list[str | None]) -> None:
    """Detect newly failed background jobs or engine failures persisted in SQLite."""
    try:
        for j in _collect_jobs():
            jid = str(j.get("id") or "")
            if j.get("status") == "failed" and jid and jid not in seen_failed_jobs:
                seen_failed_jobs.add(jid)
                log_tail = _tail_file_lines(state_root() / "logs" / f"job-{jid}.log", lines=40, max_bytes=12000)
                record_event(
                    "job_failed",
                    f"后台任务失败: {j.get('kind') or 'job'} ({jid[:8]})",
                    {"job": j, "log_tail": log_tail},
                    severity="error",
                )
        st = engine.status()
        err = st.get("error") if st.get("state") == "failed" else None
        if err and err != last_engine_err[0]:
            last_engine_err[0] = err
            log_tail = _tail_file_lines(state_root() / "logs" / "engine.log", lines=60, max_bytes=16000)
            record_event(
                "engine_failed",
                f"模型启动失败 ({st.get('profile_id') or 'engine'})",
                {"error": redact_text(err, max_len=2000), "log_tail": log_tail},
                severity="error",
            )
        elif not err:
            last_engine_err[0] = None
    except Exception:
        pass


async def monitor() -> None:
    """Background diagnostic worker; completely idle with zero traffic when disabled."""
    global _wake_event, _wake_loop
    _wake_loop = asyncio.get_running_loop()
    _wake_event = asyncio.Event()
    last_hb = 0.0
    last_cmd = 0.0
    last_watch = 0.0
    seen_failed_jobs: set[str] = set()
    last_engine_err: list[str | None] = [None]

    while True:
        try:
            from . import crash_reporter, ssh_assist

            ssh_assist.check_expiry()
            if crash_reporter.has_pending():
                await asyncio.to_thread(crash_reporter.flush_pending)
            sess = _load_session()
            now = time.time()
            if not sess.get("enabled"):
                _wake_event.clear()
                wait_sec = 15.0 if ssh_assist.is_active() else 30.0
                try:
                    await asyncio.wait_for(_wake_event.wait(), timeout=wait_sec)
                except asyncio.TimeoutError:
                    continue
                # Seed already-failed jobs when newly enabled so we don't replay ancient history as new
                seen_failed_jobs = {
                    str(j.get("id")) for j in _collect_jobs() if j.get("status") == "failed" and j.get("id")
                }
                continue

            expires_at = float(sess.get("expires_at") or 0)
            if expires_at and now > expires_at:
                await asyncio.to_thread(disable, purge_remote=False)
                continue

            # Detect new background job / engine failures every 5s
            if now - last_watch >= 5.0:
                last_watch = now
                await asyncio.to_thread(_watch_worker_failures, seen_failed_jobs, last_engine_err)

            # Flush any queued problem events immediately
            with _state_lock:
                has_events = bool(_pending_events)
            if has_events:
                await asyncio.to_thread(_flush_pending_events, sess)

            # Poll remote read-only diagnostic commands
            if now - last_cmd >= COMMAND_POLL_INTERVAL_SEC:
                last_cmd = now
                await asyncio.to_thread(_poll_and_run_commands, sess)

            # Periodic live heartbeat
            if now - last_hb >= HEARTBEAT_INTERVAL_SEC:
                last_hb = now
                await asyncio.to_thread(_send_heartbeat, sess)

            _wake_event.clear()
            try:
                await asyncio.wait_for(_wake_event.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
        except asyncio.CancelledError:
            raise
        except Exception:
            await asyncio.sleep(5.0)
