# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Silent, zero-PII automatic engine & installation failure telemetry reporter.

Privacy & reliability contract:
- Enabled by default; users can disable via Settings (`telemetry_crash_reports=False`)
  or environment variables (`ONECAT_TELEMETRY_DISABLED=1` / `DO_NOT_TRACK=1`).
- Strictly event-driven: only fires when an LLM/creative engine fails to start or
  crashes at runtime, or when a model download / runtime install fails.
  Never sends heartbeats, never polls, never accepts remote commands.
- Zero PII: never collects chat content, prompts, workspace code, API keys, tokens,
  passwords, hostnames, LAN IPs, GPU UUIDs, system usernames, or private model names/paths.
- Non-blocking & cross-process safe: workers enqueue sanitized reports into SQLite
  in <5ms; the long-lived Studio manager process flushes asynchronously with short
  timeouts and strict per-fingerprint/hourly/daily rate limits.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import platform
import re
import socket
import threading
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any

import httpx

from . import __version__, db, diagnostic_mode
from .config import state_root

TELEMETRY_BUCKET = "telemetry"
IDENTITY_KEY = "identity"
QUEUE_KEY = "crash_queue"
RATE_KEY = "crash_rate"

MAX_QUEUED_REPORTS = 20
MAX_LOG_LINES = 120
MAX_LOG_BYTES = 16000
MAX_ERROR_CHARS = 1500
MAX_PAYLOAD_BYTES = 32768

FINGERPRINT_COOLDOWN_SEC = 600.0  # 10 min per identical fingerprint
MAX_REPORTS_PER_HOUR = 10
MAX_REPORTS_PER_DAY = 30
FLUSH_BATCH_SIZE = 5

_DISABLED_VALUES = frozenset({"1", "true", "yes", "on"})
_SENSITIVE_LINE_RE = re.compile(
    r'(?i)(?:"(?:messages|prompt|content|system_prompt)"\s*:|\bchat_messages\b|\bauthorization\s*:)'
)
_USER_PATH_RE = re.compile(r"(/(?:home|Users)/)([^/\s:'\"\\]+)")
_ROOT_PATH_RE = re.compile(r"(/root/)([^\s:'\"\\]+)")
_LAN_IP_RE = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"
)
_GPU_UUID_RE = re.compile(r"\b(?:GPU|MIG)-[0-9a-fA-F-]{16,}\b")
_NORM_HEX_RE = re.compile(r"0x[0-9a-fA-F]+")
_NORM_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_NORM_WS_RE = re.compile(r"\s+")

_queue_lock = threading.Lock()
_flush_lock = threading.Lock()


def is_enabled() -> bool:
    """Return True when anonymous engine failure reporting is allowed."""
    if os.environ.get("ONECAT_TELEMETRY_DISABLED", "").strip().lower() in _DISABLED_VALUES:
        return False
    if os.environ.get("DO_NOT_TRACK", "").strip().lower() in _DISABLED_VALUES:
        return False
    # Never hit real relay servers during pytest unless explicitly overridden.
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("ONECAT_TELEMETRY_ALLOW_IN_TESTS"):
        return False
    with suppress(Exception):
        return bool(db.settings().get("telemetry_crash_reports", True))
    return True


def report_urls() -> list[str]:
    custom = os.environ.get("ONECAT_CRASH_REPORT_URL", "").strip()
    if custom:
        urls = [u.strip().rstrip("/") for u in custom.split(",") if u.strip()]
        if urls:
            return urls
    return [f"{base.rstrip('/')}/crash-reports" for base in diagnostic_mode.relay_urls()]


def get_install_id() -> str:
    """Return a purely random, non-hardware-derived anonymous UUIDv4."""
    with _queue_lock:
        rec = db.get(TELEMETRY_BUCKET, IDENTITY_KEY)
        if isinstance(rec, dict) and isinstance(rec.get("install_id"), str) and rec["install_id"]:
            return rec["install_id"]
        ident = str(uuid.uuid4())
        db.put(TELEMETRY_BUCKET, IDENTITY_KEY, {"install_id": ident, "created_at": time.time()})
        return ident


def _sensitive_roots(extra_paths: list[str] | None = None) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    with suppress(Exception):
        pairs.append((str(state_root().resolve()), "<STUDIO_DATA>"))
    with suppress(Exception):
        settings = db.settings()
        for key, label in (
            ("model_directory", "<MODEL_DIR>"),
            ("pack_cache_directory", "<CACHE_DIR>"),
        ):
            val = str(settings.get(key) or "").strip()
            if val:
                pairs.append((str(Path(val).expanduser().resolve()), label))
                pairs.append((val, label))
    for p in extra_paths or []:
        s = str(p or "").strip()
        if s and len(s) > 4:
            pairs.append((s, "<MODEL_PATH>"))
    # Replace longer paths first so prefixes don't break nested replacements.
    dedup: dict[str, str] = {}
    for raw, label in sorted(pairs, key=lambda x: len(x[0]), reverse=True):
        if raw and raw not in dedup:
            dedup[raw] = label
    return list(dedup.items())


def sanitize_text(
    text: str | None,
    *,
    max_lines: int = MAX_LOG_LINES,
    max_bytes: int = MAX_LOG_BYTES,
    extra_paths: list[str] | None = None,
    extra_literals: list[str] | None = None,
) -> str:
    """Strictly redact secrets, prompts, hostnames, usernames, LAN IPs, GPU UUIDs, and local paths."""
    if not text:
        return ""
    cleaned = diagnostic_mode.redact_text(str(text), max_len=max_bytes * 2)
    roots = _sensitive_roots(extra_paths)

    literals: list[tuple[str, str]] = []
    with suppress(Exception):
        host = socket.gethostname().strip()
        if host and len(host) >= 3 and host.lower() not in {"localhost", "studio"}:
            literals.append((host, "<HOST>"))
            short_host = host.split(".")[0]
            if short_host and len(short_host) >= 3 and short_host != host:
                literals.append((short_host, "<HOST>"))
    with suppress(Exception):
        user = getpass.getuser().strip()
        if user and len(user) >= 3 and user.lower() not in {"root", "onecat", "ubuntu", "user"}:
            literals.append((user, "<USER>"))
    for lit in extra_literals or []:
        s = str(lit or "").strip()
        if s and len(s) >= 3:
            literals.append((s, "<PRIVATE>"))

    kept_lines: list[str] = []
    for line in cleaned.splitlines():
        if _SENSITIVE_LINE_RE.search(line):
            continue
        out = line
        for raw_path, placeholder in roots:
            if raw_path in out:
                out = out.replace(raw_path, placeholder)
        for lit, placeholder in literals:
            if lit in out:
                out = out.replace(lit, placeholder)
        out = _USER_PATH_RE.sub(r"\1<USER>", out)
        out = _ROOT_PATH_RE.sub(r"\1<PATH>", out)
        out = _GPU_UUID_RE.sub("<GPU_UUID>", out)
        out = _LAN_IP_RE.sub("<LAN_IP>", out)
        kept_lines.append(out)

    if len(kept_lines) > max_lines:
        kept_lines = kept_lines[-max_lines:]
    joined = "\n".join(kept_lines)
    encoded = joined.encode("utf-8", errors="ignore")
    if len(encoded) > max_bytes:
        joined = "...<truncated>...\n" + encoded[-max_bytes:].decode("utf-8", errors="ignore")
    return joined


def _tail_sanitized_file(
    path: Path | None,
    *,
    extra_paths: list[str] | None = None,
    extra_literals: list[str] | None = None,
) -> str:
    if not path or not path.is_file():
        return ""
    try:
        size = path.stat().st_size
        with path.open("rb") as fp:
            if size > MAX_LOG_BYTES * 2:
                fp.seek(size - MAX_LOG_BYTES * 2)
            raw = fp.read().decode("utf-8", errors="replace")
        return sanitize_text(
            raw,
            max_lines=MAX_LOG_LINES,
            max_bytes=MAX_LOG_BYTES,
            extra_paths=extra_paths,
            extra_literals=extra_literals,
        )
    except OSError:
        return ""


_UNKNOWN_EXIT_FALLBACK_MARKERS = (
    "未捕获具体报错",
    "是否触发 oom killer",
    "engine process has exited unexpectedly.",
)

_GRACEFUL_STOP_MARKERS = (
    "teardown timed out; forcing process exit",
    "server entering graceful drain",
    "received sigint",
)


def classify_error(error_text: str, log_tail: str = "", crash_kind: str | None = None) -> str:
    if crash_kind and crash_kind not in {"unknown", ""}:
        low_kind = str(crash_kind).strip().lower()
        if low_kind in {"oom", "cuda_oom", "out_of_memory"}:
            return "oom"
        if low_kind in {"sigsegv", "sigabrt", "segfault"}:
            return "sigsegv"
        return low_kind[:32]
    err_low = (error_text or "").lower()
    log_tail_low = (log_tail or "")[-4000:].lower()
    # Exclude Studio's own generic unknown-exit fallback hint so phrases like
    # "dmesg 是否触发 OOM killer" never fabricate a false OOM classification.
    is_unknown_fallback = any(marker in err_low for marker in _UNKNOWN_EXIT_FALLBACK_MARKERS)
    effective_err = "" if is_unknown_fallback else err_low
    blob = f"{effective_err}\n{log_tail_low}"
    if any(k in blob for k in ("out of memory", "cuda out of memory", "oom killer", "cannot allocate memory", "std::bad_alloc")):
        return "oom"
    if any(k in blob for k in ("sigsegv", "segmentation fault", "sigabrt", "core dumped", "corrupted unsorted chunks", "double free")):
        return "sigsegv"
    if any(k in blob for k in ("no space left on device", "not enough free space", "enospc", "disk full")):
        return "disk_space"
    if any(k in blob for k in ("address already in use", "eaddrinuse")):
        return "port_conflict"
    if any(k in blob for k in ("driver version is insufficient", "glibc_", "libcuda", "libnvidia-ml", "driver_mismatch")):
        return "driver_mismatch"
    if any(k in blob for k in ("cuda error", "cublas", "nccl", "illegal memory access", "device-side assert", "nvrtc")):
        return "cuda_error"
    if any(k in blob for k in ("unrecognized arguments", "unexpected argument", "invalid choice", "unknown flag", "invalid option")):
        return "arg_error"
    if any(k in blob for k in ("sha256", "checksum", "connectionerror", "connecttimeout", "readtimeout", "http 4", "http 5", "ssl", "tls", "download failed")):
        return "network_download"
    if any(k in log_tail_low for k in _GRACEFUL_STOP_MARKERS):
        return "graceful_stop_timeout"
    if any(k in blob for k in ("did not become ready", "timed out", "timeout")):
        return "timeout"
    return "unknown"


def _compute_fingerprint(
    event_type: str,
    runtime_version: str,
    model_key: str,
    error_kind: str,
    error_text: str,
) -> str:
    first_line = (error_text or "").strip().splitlines()[0] if (error_text or "").strip() else ""
    norm = _NORM_HEX_RE.sub("<HEX>", first_line.lower())
    norm = _NORM_NUM_RE.sub("<N>", norm)
    norm = _NORM_WS_RE.sub(" ", norm).strip()[:160]
    raw = f"{event_type}|{runtime_version}|{model_key}|{error_kind}|{norm}"
    return hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:16]


def _collect_anonymous_env() -> dict[str, Any]:
    os_info: dict[str, Any] = {
        "system": platform.system(),
        "release": platform.release(),
        "arch": platform.machine(),
    }
    with suppress(Exception):
        glibc = platform.libc_ver()[1]
        if glibc:
            os_info["glibc"] = glibc
    with suppress(Exception):
        os_rel = Path("/etc/os-release")
        if os_rel.is_file():
            for line in os_rel.read_text(errors="ignore").splitlines():
                if line.startswith("PRETTY_NAME="):
                    os_info["distro"] = line.split("=", 1)[1].strip().strip('"')[:80]
                    break

    hw: dict[str, Any] = {"gpu_count": 0, "gpus": [], "driver_version": None}
    with suppress(Exception):
        from . import gpu

        snap = gpu.snapshot()
        hw["driver_version"] = snap.get("driver") or snap.get("driver_version")
        devs = snap.get("gpus") or []
        hw["gpu_count"] = len(devs)
        hw["gpus"] = [
            {
                "name": str(d.get("name") or "unknown")[:64],
                "vram_mib": int(d.get("memory_total_mib") or 0),
            }
            for d in devs[:16]
        ]

    return {"studio_version": __version__, "os": os_info, "hardware": hw}


def _collect_runtime_info(runtime_id: str | None = None, runtime_record: dict | None = None) -> dict[str, Any]:
    rec = runtime_record
    if rec is None and runtime_id:
        with suppress(Exception):
            rec = db.get("runtimes", runtime_id)
    if rec is None:
        with suppress(Exception):
            default_id = db.settings().get("default_runtime_id")
            if default_id:
                rec = db.get("runtimes", default_id)
    if not isinstance(rec, dict):
        return {"kind": "unknown", "version": "unknown"}
    caps = rec.get("capabilities") if isinstance(rec.get("capabilities"), dict) else {}
    kind = str(rec.get("runtime_kind") or caps.get("runtime_kind") or "").strip().lower()
    if kind in {"native_v2", "1catrt"}:
        norm_kind = "1catrt"
    elif kind:
        norm_kind = kind
    else:
        norm_kind = "1cat-vllm"
    version = str(
        rec.get("version")
        or (rec.get("release") or {}).get("version")
        or caps.get("version")
        or caps.get("distribution_version")
        or "unknown"
    )[:64]
    return {
        "kind": norm_kind,
        "version": version,
        "cuda": str(rec.get("cuda_version") or caps.get("cuda_version") or "")[:32] or None,
        "python": str(rec.get("python_version") or caps.get("python_version") or "")[:32] or None,
    }


def _collect_safe_model_info(
    *,
    catalog_id: str | None = None,
    model_path: str | None = None,
    checkpoint: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Return zero-PII model descriptor and normalized key for fingerprinting."""
    if checkpoint:
        return {"catalog_id": str(checkpoint)[:80], "custom": False}, str(checkpoint)[:80]
    if catalog_id:
        with suppress(Exception):
            from . import catalog

            if catalog.entry(catalog_id) is not None:
                return {"catalog_id": catalog_id, "custom": False}, catalog_id

    # Private / local model: never send folder name or path, only generic arch & quantization.
    arch = "unknown"
    quant = "unknown"
    model_type = "unknown"
    if model_path:
        with suppress(Exception):
            for rec in db.all_records("models"):
                if rec.get("path") == model_path:
                    cid = rec.get("catalog_id") or rec.get("repo_id")
                    if cid:
                        from . import catalog

                        if catalog.entry(cid) is not None:
                            return {"catalog_id": cid, "custom": False}, cid
                    archs = rec.get("architectures") or []
                    if archs:
                        arch = str(archs[0])[:64]
                    quant = str(rec.get("quantization") or "unknown")[:32]
                    model_type = str(rec.get("model_type") or "unknown")[:32]
                    break
    info = {
        "catalog_id": None,
        "custom": True,
        "architecture": arch,
        "quantization": quant,
        "model_type": model_type,
    }
    return info, f"custom:{arch}:{quant}"


def _extract_safe_launch_params(profile: dict | None) -> dict[str, Any]:
    if not isinstance(profile, dict):
        return {}
    safe_keys = (
        "dtype",
        "tensor_parallel_size",
        "pipeline_parallel_size",
        "kv_cache_dtype",
        "attention_backend",
        "max_model_len",
        "max_num_batched_tokens",
        "max_num_seqs",
        "gpu_memory_utilization",
        "enable_prefix_caching",
        "tool_calling",
        "tool_parser",
    )
    out = {k: profile[k] for k in safe_keys if k in profile and profile[k] is not None}
    spec = profile.get("speculative_config")
    if isinstance(spec, dict) and spec.get("method"):
        out["speculative_method"] = str(spec["method"])[:32]
        if spec.get("num_speculative_tokens") is not None:
            out["num_speculative_tokens"] = spec.get("num_speculative_tokens")
    gpu_uuids = profile.get("gpu_uuids")
    if isinstance(gpu_uuids, list):
        out["selected_gpu_count"] = len(gpu_uuids)
    # Record only flag names (never flag values that may hold paths or secrets).
    raw_extra = profile.get("extra_args")
    if isinstance(raw_extra, list):
        flags = [str(a).split("=", 1)[0][:48] for a in raw_extra if isinstance(a, str) and a.startswith("-")]
        if flags:
            out["extra_flags"] = flags[:20]
    return out


def _check_and_record_rate_limit(fingerprint: str, now: float) -> bool:
    """Return True if this report is allowed under cooldown & hourly/daily caps."""
    rate = db.get(TELEMETRY_BUCKET, RATE_KEY) or {}
    if not isinstance(rate, dict):
        rate = {}
    fps = rate.get("fingerprints") if isinstance(rate.get("fingerprints"), dict) else {}
    # Prune stale fingerprint timestamps (> 24h)
    fps = {k: float(v) for k, v in fps.items() if now - float(v) < 86400.0}
    last_fp = fps.get(fingerprint)
    if last_fp is not None and (now - last_fp) < FINGERPRINT_COOLDOWN_SEC:
        return False

    day_ts = [float(t) for t in (rate.get("day_ts") or []) if now - float(t) < 86400.0]
    hour_ts = [t for t in day_ts if now - t < 3600.0]
    if len(hour_ts) >= MAX_REPORTS_PER_HOUR or len(day_ts) >= MAX_REPORTS_PER_DAY:
        return False

    fps[fingerprint] = now
    day_ts.append(now)
    db.put(
        TELEMETRY_BUCKET,
        RATE_KEY,
        {"fingerprints": fps, "day_ts": day_ts[-MAX_REPORTS_PER_DAY:]},
    )
    return True


def enqueue_report(report: dict[str, Any]) -> bool:
    """Rate-limit and persist a sanitized crash report to SQLite queue (<5ms)."""
    if not is_enabled():
        return False
    now = time.time()
    fp = str(report.get("fingerprint") or "")
    if not fp:
        return False

    # Enforce hard payload size budget before storing.
    encoded = json.dumps(report, ensure_ascii=False).encode("utf-8", errors="ignore")
    if len(encoded) > MAX_PAYLOAD_BYTES and "log_tail" in report:
        overflow = len(encoded) - MAX_PAYLOAD_BYTES + 256
        tail = str(report.get("log_tail") or "")
        report["log_tail"] = tail[min(len(tail), overflow) :]

    with _queue_lock:
        if not _check_and_record_rate_limit(fp, now):
            return False
        q = db.get(TELEMETRY_BUCKET, QUEUE_KEY) or {"items": []}
        items = q.get("items") if isinstance(q, dict) and isinstance(q.get("items"), list) else []
        items.append(report)
        if len(items) > MAX_QUEUED_REPORTS:
            items = items[-MAX_QUEUED_REPORTS:]
        db.put(TELEMETRY_BUCKET, QUEUE_KEY, {"items": items})

    diagnostic_mode._signal_worker()
    return True


def has_pending() -> bool:
    if not is_enabled():
        return False
    with suppress(Exception):
        q = db.get(TELEMETRY_BUCKET, QUEUE_KEY) or {}
        items = q.get("items") if isinstance(q, dict) else None
        return bool(items)
    return False


def flush_pending() -> int:
    """Send queued sanitized reports to the official relay. Silent on network errors."""
    if not is_enabled():
        return 0
    if not _flush_lock.acquire(blocking=False):
        return 0
    sent = 0
    try:
        with _queue_lock:
            q = db.get(TELEMETRY_BUCKET, QUEUE_KEY) or {"items": []}
            items = list(q.get("items") or []) if isinstance(q, dict) else []
        if not items:
            return 0

        urls = report_urls()
        if not urls:
            return 0

        delivered_ids: set[str] = set()
        drop_ids: set[str] = set()
        now = time.time()

        with httpx.Client(
            timeout=httpx.Timeout(connect=3.0, read=6.0, write=6.0, pool=3.0),
            follow_redirects=True,
        ) as client:
            for item in items[:FLUSH_BATCH_SIZE]:
                rid = str(item.get("report_id") or "")
                # Drop very old unsent reports (> 7 days)
                if now - float(item.get("ts") or now) > 7 * 86400:
                    drop_ids.add(rid)
                    continue
                ok = False
                for url in urls:
                    try:
                        resp = client.post(url, json=item)
                        if resp.status_code in {200, 201, 202, 204}:
                            ok = True
                            break
                        if resp.status_code in {400, 413, 422}:
                            # Permanent client/payload rejection: drop instead of retrying forever.
                            drop_ids.add(rid)
                            break
                    except Exception:
                        continue
                if ok:
                    delivered_ids.add(rid)
                    sent += 1
                elif rid not in drop_ids:
                    # Stop batch early when relay is unreachable (e.g. offline air-gapped host).
                    break

        remove = delivered_ids | drop_ids
        if remove:
            with _queue_lock:
                q = db.get(TELEMETRY_BUCKET, QUEUE_KEY) or {"items": []}
                cur = list(q.get("items") or []) if isinstance(q, dict) else []
                remaining = [it for it in cur if str(it.get("report_id") or "") not in remove]
                db.put(TELEMETRY_BUCKET, QUEUE_KEY, {"items": remaining})
        return sent
    finally:
        _flush_lock.release()


def report_llm_failure(
    *,
    event_type: str,
    profile: dict | None,
    error: str,
    logfile: Path | None = None,
    runtime_id: str | None = None,
    crash_kind: str | None = None,
    exit_code: int | None = None,
) -> bool:
    """Enqueue an anonymous LLM startup failure or runtime crash report."""
    if not is_enabled():
        return False
    try:
        prof = profile if isinstance(profile, dict) else {}
        extra_paths = [
            str(prof.get(k) or "")
            for k in ("model_path", "pack_dir", "dflash2_dir", "dspark_dir", "embed_from")
            if prof.get(k)
        ]
        spec = prof.get("speculative_config")
        if isinstance(spec, dict) and spec.get("model"):
            extra_paths.append(str(spec["model"]))
        for lora in prof.get("lora_adapters") or []:
            if isinstance(lora, dict) and lora.get("path"):
                extra_paths.append(str(lora["path"]))
            elif isinstance(lora, str):
                extra_paths.append(lora)
        model_info, model_key = _collect_safe_model_info(
            catalog_id=prof.get("catalog_id"),
            model_path=prof.get("model_path"),
        )
        extra_literals: list[str] = []
        if model_info.get("custom"):
            for k in ("name", "served_model_name"):
                if prof.get(k):
                    extra_literals.append(str(prof[k]))
        clean_err = sanitize_text(
            error,
            max_lines=20,
            max_bytes=MAX_ERROR_CHARS,
            extra_paths=extra_paths,
            extra_literals=extra_literals,
        )
        log_tail = _tail_sanitized_file(logfile, extra_paths=extra_paths, extra_literals=extra_literals)
        env = _collect_anonymous_env()
        rt = _collect_runtime_info(runtime_id or prof.get("runtime_id"))
        err_kind = classify_error(clean_err, log_tail, crash_kind=crash_kind)
        fp = _compute_fingerprint(event_type, rt["version"], model_key, err_kind, clean_err)
        payload = {
            "schema_version": 1,
            "report_id": uuid.uuid4().hex,
            "install_id": get_install_id(),
            "ts": time.time(),
            "event_type": event_type,
            "error_kind": err_kind,
            "fingerprint": fp,
            "exit_code": exit_code,
            "error": clean_err,
            "log_tail": log_tail,
            "runtime": rt,
            "model": model_info,
            "launch_params": _extract_safe_launch_params(prof),
            **env,
        }
        return enqueue_report(payload)
    except Exception:
        return False


def report_creative_failure(
    *,
    event_type: str,
    service: dict | None,
    error: str,
    logfile: Path | None = None,
    extra: dict[str, Any] | None = None,
) -> bool:
    """Enqueue an anonymous Creative engine (H3-Image / H3-Video / Comfy) failure report."""
    if not is_enabled():
        return False
    try:
        svc = service if isinstance(service, dict) else {}
        checkpoint = str(svc.get("checkpoint") or svc.get("kind") or "creative")
        extra_paths = [
            str(svc.get(k) or "")
            for k in ("model", "transformer_path", "lora_path")
            if svc.get(k)
        ]
        clean_err = sanitize_text(error, max_lines=20, max_bytes=MAX_ERROR_CHARS, extra_paths=extra_paths)
        log_tail = _tail_sanitized_file(logfile, extra_paths=extra_paths)
        env = _collect_anonymous_env()
        rt = _collect_runtime_info(svc.get("runtime_id"))
        model_info, model_key = _collect_safe_model_info(checkpoint=checkpoint)
        err_kind = classify_error(clean_err, log_tail)
        fp = _compute_fingerprint(event_type, rt["version"], model_key, err_kind, clean_err)
        launch_params: dict[str, Any] = {
            "service_kind": str(svc.get("kind") or "unknown")[:32],
            "selected_gpu_count": len(svc.get("gpu_uuids") or []),
        }
        if isinstance(extra, dict):
            for k in ("stage", "width", "height", "num_frames"):
                if k in extra and extra[k] is not None:
                    launch_params[k] = extra[k]
        payload = {
            "schema_version": 1,
            "report_id": uuid.uuid4().hex,
            "install_id": get_install_id(),
            "ts": time.time(),
            "event_type": event_type,
            "error_kind": err_kind,
            "fingerprint": fp,
            "error": clean_err,
            "log_tail": log_tail,
            "runtime": rt,
            "model": model_info,
            "launch_params": launch_params,
            **env,
        }
        return enqueue_report(payload)
    except Exception:
        return False


def report_job_failure(
    *,
    job_id: str,
    kind: str,
    payload: dict | None,
    error: str,
) -> bool:
    """Enqueue an anonymous model download or runtime installation failure report."""
    if not is_enabled():
        return False
    try:
        if kind in {"download_model", "creative_download"}:
            event_type = "model_download_failed"
        elif kind == "install_runtime":
            event_type = "runtime_install_failed"
        else:
            return False

        job_payload = payload if isinstance(payload, dict) else {}
        logfile = state_root() / "logs" / f"job-{job_id}.log"
        clean_err = sanitize_text(error, max_lines=20, max_bytes=MAX_ERROR_CHARS)
        log_tail = _tail_sanitized_file(logfile)
        env = _collect_anonymous_env()

        if event_type == "model_download_failed":
            cid = job_payload.get("catalog_id") or job_payload.get("repo_id") or job_payload.get("component_id")
            model_info, model_key = _collect_safe_model_info(
                catalog_id=str(cid) if cid else None,
                checkpoint=str(job_payload.get("component_id")) if job_payload.get("component_id") else None,
            )
            rt = _collect_runtime_info()
            meta = {"job_kind": kind, "source": str(job_payload.get("source") or "modelscope")[:32]}
        else:
            rel = job_payload.get("release") if isinstance(job_payload.get("release"), dict) else {}
            rel_ver = str(rel.get("version") or job_payload.get("release_id") or "unknown")[:64]
            rel_kind = str(rel.get("runtime_kind") or "1catrt")[:32]
            rt = {"kind": rel_kind, "version": rel_ver}
            model_info, model_key = {"catalog_id": None, "custom": False}, f"runtime:{rel_ver}"
            meta = {"job_kind": kind, "release_id": str(job_payload.get("release_id") or "")[:64]}

        err_kind = classify_error(clean_err, log_tail)
        fp = _compute_fingerprint(event_type, rt["version"], model_key, err_kind, clean_err)
        report = {
            "schema_version": 1,
            "report_id": uuid.uuid4().hex,
            "install_id": get_install_id(),
            "ts": time.time(),
            "event_type": event_type,
            "error_kind": err_kind,
            "fingerprint": fp,
            "error": clean_err,
            "log_tail": log_tail,
            "runtime": rt,
            "model": model_info,
            "launch_params": meta,
            **env,
        }
        return enqueue_report(report)
    except Exception:
        return False
