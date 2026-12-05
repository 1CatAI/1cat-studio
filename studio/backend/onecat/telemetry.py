# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""One sampler for live charts and request-window board power, independent of browsers."""

from __future__ import annotations

import asyncio
import os
import shutil
import time
from collections import deque
from pathlib import Path

import psutil

from . import db, gpu

INTERVAL = 0.5
samples: deque[dict] = deque(maxlen=1200)
_last_disk_io: tuple[float, int, int] | None = None
_cpu_model_cache: str | None = None


def _cpu_model_name() -> str:
    global _cpu_model_cache
    if _cpu_model_cache is not None:
        return _cpu_model_cache
    name = ""
    try:
        for line in Path("/proc/cpuinfo").read_text(errors="ignore").splitlines():
            if line.lower().startswith("model name") and ":" in line:
                name = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    _cpu_model_cache = name or "CPU"
    return _cpu_model_cache


def latest_gpus(max_age_s: float = 4.0) -> list[dict] | None:
    """Return the latest sampled GPU list when fresh, avoiding redundant NVML calls."""
    if not samples:
        return None
    current = samples[-1]
    if not current.get("available"):
        return None
    if time.time() - current.get("timestamp", 0) > max_age_s:
        return None
    return list(current.get("gpus") or [])


def system_live() -> dict:
    """Lightweight host CPU, RAM, and disk telemetry for the Performance page."""
    global _last_disk_io
    now = time.time()
    cpu_pct = psutil.cpu_percent(interval=None)
    per_cpu = psutil.cpu_percent(interval=None, percpu=True)
    freq = None
    try:
        f = psutil.cpu_freq()
        if f and f.current:
            freq = round(f.current)
    except Exception:
        freq = None
    load_avg = None
    try:
        load_avg = [round(v, 2) for v in os.getloadavg()]
    except OSError:
        load_avg = None

    vm = psutil.virtual_memory()
    swap = psutil.swap_memory()

    model_dir = Path(db.settings().get("model_directory") or Path.home()).expanduser()
    check_path = model_dir if model_dir.exists() else model_dir.parent if model_dir.parent.exists() else Path("/")
    disks = []
    seen_devs: set[int] = set()

    def _add_disk(label_zh: str, label_en: str, target: Path, mount_hint: str):
        try:
            st = target.stat()
            if st.st_dev in seen_devs:
                return
            seen_devs.add(st.st_dev)
            usage = shutil.disk_usage(target)
            disks.append(
                {
                    "id": mount_hint,
                    "label_zh": label_zh,
                    "label_en": label_en,
                    "path": str(target),
                    "total_bytes": usage.total,
                    "used_bytes": usage.used,
                    "free_bytes": usage.free,
                    "percent": round(usage.used / max(1, usage.total) * 100, 1),
                }
            )
        except OSError:
            pass

    _add_disk("模型存储盘", "Model storage", check_path, "models")
    _add_disk("系统根分区", "System root", Path("/"), "root")

    read_bps = None
    write_bps = None
    try:
        io = psutil.disk_io_counters()
        if io is not None:
            if _last_disk_io is not None:
                prev_t, prev_r, prev_w = _last_disk_io
                dt = now - prev_t
                if 0.2 <= dt <= 30.0:
                    read_bps = max(0, round((io.read_bytes - prev_r) / dt))
                    write_bps = max(0, round((io.write_bytes - prev_w) / dt))
            _last_disk_io = (now, io.read_bytes, io.write_bytes)
    except Exception:
        pass

    return {
        "timestamp": now,
        "cpu": {
            "model": _cpu_model_name(),
            "percent": round(cpu_pct, 1),
            "per_core": [round(v, 1) for v in per_cpu] if per_cpu else [],
            "logical_cores": psutil.cpu_count(logical=True) or 0,
            "physical_cores": psutil.cpu_count(logical=False) or 0,
            "freq_mhz": freq,
            "load_avg": load_avg,
        },
        "memory": {
            "total_bytes": vm.total,
            "used_bytes": vm.total - vm.available,
            "available_bytes": vm.available,
            "percent": round((vm.total - vm.available) / max(1, vm.total) * 100, 1),
            "swap_total_bytes": swap.total,
            "swap_used_bytes": swap.used,
            "swap_percent": round(swap.percent, 1) if swap.total else 0.0,
        },
        "disk": {
            "volumes": disks,
            "read_bytes_per_s": read_bps,
            "write_bytes_per_s": write_bps,
        },
    }


async def monitor():
    samples.clear()
    while True:
        started = time.monotonic()
        try:
            sample = await asyncio.to_thread(gpu.snapshot)
        except Exception as error:
            # A transient driver error must not permanently stop live sampling.
            sample = {
                "available": False,
                "gpus": [],
                "timestamp": time.time(),
                "error": str(error),
            }
        sample["monotonic"] = time.monotonic()
        samples.append(sample)
        await asyncio.sleep(max(0, INTERVAL - (time.monotonic() - started)))


def live(model_uuids: list[str], since: float = 0) -> dict:
    """Monitor every physical GPU; model assignment is annotation, not a filter."""
    now = time.time()
    # The sampler can append from another thread while the API builds a response.
    snapshots = list(samples)
    current = snapshots[-1] if snapshots else {"gpus": [], "available": False}
    history = []
    for sample in snapshots:
        if sample["timestamp"] <= max(since, now - 120):
            continue
        devices = sample["gpus"]
        measured = [d for d in devices if d.get("power_w") is not None]
        history.append(
            {
                "timestamp": sample["timestamp"],
                "board_w": {d["uuid"]: d.get("power_w") for d in devices},
                "power_w": sum(d["power_w"] for d in measured)
                if devices and len(measured) == len(devices)
                else None,
                # Unsupported sensors (e.g. P400) must not imply a zero-watt GPU.
                "measured_power_w": sum(d["power_w"] for d in measured) if measured else None,
                "power_reporting_gpu_count": len(measured),
                "gpu_count": len(devices),
                "memory_used_mib": sum(d["memory_used_mib"] for d in devices)
                if devices and all(d.get("memory_used_mib") is not None for d in devices)
                else None,
            }
        )
    return {
        **{k: v for k, v in current.items() if k != "monotonic"},
        "stale": now - current.get("timestamp", 0) > 5,
        "interval_ms": int(INTERVAL * 1000),
        "gpu_uuids": [d["uuid"] for d in current["gpus"]],
        "model_gpu_uuids": model_uuids,
        "monitoring_scope": "all_gpus",
        "history": history,
    }


def request_energy(uuids: list[str], start: float, end: float) -> dict:
    """Integrate only a fully sampled request window; never allocate energy by token share."""
    if not uuids or end <= start:
        return {}
    points = []
    for sample in list(samples):
        devices = {d["uuid"]: d for d in sample["gpus"]}
        selected = [devices.get(uuid) for uuid in uuids]
        watts = (
            sum(d["power_w"] for d in selected)
            if all(d and d["power_w"] is not None for d in selected)
            else None
        )
        points.append((sample["monotonic"], watts))
    total = 0.0
    for (a, wa), (b, wb) in zip(points, points[1:]):
        low, high = max(a, start), min(b, end)
        if high <= low:
            continue
        if wa is None or wb is None or b - a > INTERVAL * 3:
            return {}
        left = wa + (wb - wa) * (low - a) / (b - a)
        right = wa + (wb - wa) * (high - a) / (b - a)
        total += (left + right) * (high - low) / 2
    if not points or points[0][0] > start or points[-1][0] < end:
        return {}
    return {
        "average_gpu_w": total / (end - start),
        "energy_wh": total / 3600,
        "energy_method": "sampled_gpu_boards",
        "energy_scope": "request_window",
    }
