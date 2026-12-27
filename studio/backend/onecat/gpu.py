# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
from __future__ import annotations

import atexit
import collections
import json
import os
import signal
import subprocess
import threading
import time
from contextlib import suppress
from pathlib import Path

import httpx
import psutil

from .config import state_root

_nvml_session_lock = threading.Lock()
_nvml_session_mod_id: int | None = None
_nvml_session_mod: object | None = None
_nvml_driver_cache: str | None = None
_nvml_handles_cache: list[tuple[int, object, dict]] = []
_proc_meta_cache: dict[int, tuple[float, str, str, str | None]] = {}
_PROC_META_TTL_SEC = 5.0


def _is_real_pynvml(nv) -> bool:
    return bool(getattr(nv, "__file__", None))


def _reset_nvml_session_locked() -> None:
    global _nvml_session_mod_id, _nvml_session_mod, _nvml_driver_cache, _nvml_handles_cache
    mod = _nvml_session_mod
    _nvml_session_mod_id = None
    _nvml_session_mod = None
    _nvml_driver_cache = None
    _nvml_handles_cache = []
    if mod is not None:
        with suppress(Exception):
            mod.nvmlShutdown()


def _shutdown_nvml_atexit() -> None:
    with _nvml_session_lock:
        _reset_nvml_session_locked()


atexit.register(_shutdown_nvml_atexit)


def _read_nvml(nv, fn, *args):
    if fn is None:
        return None
    try:
        value = fn(*args)
        return value.decode() if isinstance(value, bytes) else value
    except nv.NVMLError:
        return None


def _ensure_nvml_session_locked(nv) -> tuple[str | None, list[tuple[int, object, dict]]]:
    """Keep a persistent NVML session & device handle cache for real pynvml."""
    global _nvml_session_mod_id, _nvml_session_mod, _nvml_driver_cache, _nvml_handles_cache
    mod_id = id(nv)
    if _nvml_session_mod_id == mod_id and _nvml_handles_cache:
        return _nvml_driver_cache, _nvml_handles_cache

    if _nvml_session_mod_id is not None and _nvml_session_mod_id != mod_id:
        _reset_nvml_session_locked()

    nv.nvmlInit()
    _nvml_session_mod_id = mod_id
    _nvml_session_mod = nv

    count = _read_nvml(nv, nv.nvmlDeviceGetCount)
    if count is None:
        _reset_nvml_session_locked()
        raise RuntimeError("NVML could not enumerate GPUs")

    driver = _read_nvml(nv, getattr(nv, "nvmlSystemGetDriverVersion", None))
    entries: list[tuple[int, object, dict]] = []
    for index in range(count):
        handle = _read_nvml(nv, nv.nvmlDeviceGetHandleByIndex, index)
        if handle is None:
            continue
        constraints = _read_nvml(nv, getattr(nv, "nvmlDeviceGetPowerManagementLimitConstraints", None), handle)
        defaults = _read_nvml(nv, getattr(nv, "nvmlDeviceGetPowerManagementDefaultLimit", None), handle)
        mem_clock = _read_nvml(nv, getattr(nv, "nvmlDeviceGetClockInfo", None), handle, getattr(nv, "NVML_CLOCK_MEM", 2))
        clocks = (
            _read_nvml(nv, getattr(nv, "nvmlDeviceGetSupportedGraphicsClocks", None), handle, mem_clock)
            if mem_clock
            else []
        )
        if not clocks:
            stock = _read_nvml(nv, getattr(nv, "nvmlDeviceGetSupportedMemoryClocks", None), handle) or []
            clocks = (
                _read_nvml(nv, getattr(nv, "nvmlDeviceGetSupportedGraphicsClocks", None), handle, max(stock))
                if stock
                else []
            )
        capability = _read_nvml(nv, getattr(nv, "nvmlDeviceGetCudaComputeCapability", None), handle)
        pci = _read_nvml(nv, getattr(nv, "nvmlDeviceGetPciInfo", None), handle)
        bus_id = _norm_pci_bus_id(getattr(pci, "busId", None)) if pci is not None else ""
        entries.append(
            (
                index,
                handle,
                {
                    "uuid": _read_nvml(nv, nv.nvmlDeviceGetUUID, handle),
                    "name": _read_nvml(nv, nv.nvmlDeviceGetName, handle),
                    "compute_capability": list(capability) if capability else None,
                    "default_power_limit_w": defaults / 1000 if defaults is not None else None,
                    "power_min_w": constraints[0] / 1000 if constraints else None,
                    "power_max_w": constraints[1] / 1000 if constraints else None,
                    "supported_graphics_clocks_mhz": sorted(clocks or []),
                    "pci_bus_id": bus_id,
                },
            )
        )
    _nvml_driver_cache = driver
    _nvml_handles_cache = entries
    return driver, entries


def _proc_metadata_cached(pid: int, now_mono: float) -> tuple[str, str, str | None]:
    cached = _proc_meta_cache.get(pid)
    if cached is not None and (now_mono - cached[0]) < _PROC_META_TTL_SEC:
        return cached[1], cached[2], cached[3]
    cmdline = ""
    username = None
    try:
        ps = psutil.Process(pid)
        name = ps.name()
        with suppress(psutil.Error):
            cmdline = " ".join(ps.cmdline())[:180]
        with suppress(psutil.Error):
            username = ps.username()
    except psutil.Error:
        name = "unknown"
    if len(_proc_meta_cache) > 512:
        stale = [k for k, v in _proc_meta_cache.items() if (now_mono - v[0]) >= _PROC_META_TTL_SEC]
        for k in stale:
            _proc_meta_cache.pop(k, None)
    _proc_meta_cache[pid] = (now_mono, name, cmdline, username)
    return name, cmdline, username

PROTECTED_PROCESS_NAMES = frozenset(
    {
        "xorg",
        "xwayland",
        "gnome-shell",
        "mutter",
        "kwin",
        "kwin_wayland",
        "kwin_x11",
        "sway",
        "weston",
        "plasmashell",
        "gdm",
        "gdm3",
        "sddm",
        "lightdm",
        "systemd",
        "init",
        "nvidia-persistenced",
        "dbus-daemon",
        "pipewire",
    }
)


def snapshot() -> dict:
    """Board telemetry only. Unsupported counters remain null rather than invented zeroes."""
    try:
        import pynvml as nv
    except Exception as error:
        return {"available": False, "gpus": [], "error": str(error), "timestamp": time.time()}

    def read(fn, *args):
        return _read_nvml(nv, fn, *args)

    now_mono = time.monotonic()

    if _is_real_pynvml(nv):
        with _nvml_session_lock:
            for attempt in range(2):
                try:
                    driver, entries = _ensure_nvml_session_locked(nv)
                    gpus = []
                    failed_all = bool(entries)
                    for index, handle, static in entries:
                        memory = read(nv.nvmlDeviceGetMemoryInfo, handle)
                        util = read(nv.nvmlDeviceGetUtilizationRates, handle)
                        energy = read(nv.nvmlDeviceGetTotalEnergyConsumption, handle)
                        power = read(nv.nvmlDeviceGetPowerUsage, handle)
                        limit = read(nv.nvmlDeviceGetEnforcedPowerLimit, handle)
                        mem_clock = read(nv.nvmlDeviceGetClockInfo, handle, nv.NVML_CLOCK_MEM)
                        gfx_clock = read(nv.nvmlDeviceGetClockInfo, handle, nv.NVML_CLOCK_GRAPHICS)
                        temp = read(nv.nvmlDeviceGetTemperature, handle, nv.NVML_TEMPERATURE_GPU)
                        if memory is not None or power is not None or temp is not None:
                            failed_all = False
                        processes = []
                        for proc in read(nv.nvmlDeviceGetComputeRunningProcesses, handle) or []:
                            raw_mem = getattr(proc, "usedGpuMemory", None)
                            mem_mib = (
                                round(raw_mem / 1048576)
                                if isinstance(raw_mem, int) and 0 <= raw_mem < (1 << 60)
                                else None
                            )
                            pid = int(proc.pid)
                            name, cmdline, username = _proc_metadata_cached(pid, now_mono)
                            processes.append(
                                {
                                    "pid": pid,
                                    "name": name,
                                    "memory_mib": mem_mib,
                                    "cmdline": cmdline,
                                    "username": username,
                                }
                            )
                        gpus.append(
                            {
                                "index": index,
                                "uuid": static["uuid"],
                                "name": static["name"],
                                "compute_capability": static["compute_capability"],
                                "memory_total_mib": round(memory.total / 1048576) if memory else None,
                                "memory_used_mib": round(memory.used / 1048576) if memory else None,
                                "utilization": util.gpu if util else None,
                                "temperature_c": temp,
                                "power_w": power / 1000 if power is not None else None,
                                "power_limit_w": limit / 1000 if limit is not None else None,
                                "default_power_limit_w": static["default_power_limit_w"],
                                "power_min_w": static["power_min_w"],
                                "power_max_w": static["power_max_w"],
                                "graphics_clock_mhz": gfx_clock,
                                "memory_clock_mhz": mem_clock,
                                "supported_graphics_clocks_mhz": static["supported_graphics_clocks_mhz"],
                                "energy_j": energy / 1000 if energy is not None else None,
                                "processes": processes,
                            }
                        )
                    if failed_all and attempt == 0:
                        _reset_nvml_session_locked()
                        continue
                    return {
                        "available": True,
                        "timestamp": time.time(),
                        "gpus": gpus,
                        "driver": driver,
                        "scope": "gpu_boards",
                    }
                except Exception as error:
                    _reset_nvml_session_locked()
                    if attempt == 1:
                        return {"available": False, "gpus": [], "error": str(error), "timestamp": time.time()}

    try:
        nv.nvmlInit()
    except Exception as error:
        return {"available": False, "gpus": [], "error": str(error), "timestamp": time.time()}

    gpus = []
    try:
        count = read(nv.nvmlDeviceGetCount)
        if count is None:
            return {
                "available": False, "gpus": [], "error": "NVML could not enumerate GPUs",
                "timestamp": time.time(),
            }
        for index in range(count):
            handle = read(nv.nvmlDeviceGetHandleByIndex, index)
            if handle is None:
                continue
            memory = read(nv.nvmlDeviceGetMemoryInfo, handle)
            util = read(nv.nvmlDeviceGetUtilizationRates, handle)
            constraints = read(nv.nvmlDeviceGetPowerManagementLimitConstraints, handle)
            energy = read(nv.nvmlDeviceGetTotalEnergyConsumption, handle)
            power = read(nv.nvmlDeviceGetPowerUsage, handle)
            limit = read(nv.nvmlDeviceGetEnforcedPowerLimit, handle)
            defaults = read(nv.nvmlDeviceGetPowerManagementDefaultLimit, handle)
            mem_clock = read(nv.nvmlDeviceGetClockInfo, handle, nv.NVML_CLOCK_MEM)
            clocks = (
                read(nv.nvmlDeviceGetSupportedGraphicsClocks, handle, mem_clock)
                if mem_clock
                else []
            )
            if not clocks:
                # An overclocked memory clock has no entry in the driver's table;
                # graphics clocks are still those of its highest stock memory clock.
                stock = read(nv.nvmlDeviceGetSupportedMemoryClocks, handle) or []
                clocks = (
                    read(nv.nvmlDeviceGetSupportedGraphicsClocks, handle, max(stock))
                    if stock
                    else []
                )
            processes = []
            for proc in read(nv.nvmlDeviceGetComputeRunningProcesses, handle) or []:
                raw_mem = getattr(proc, "usedGpuMemory", None)
                mem_mib = (
                    round(raw_mem / 1048576)
                    if isinstance(raw_mem, int) and 0 <= raw_mem < (1 << 60)
                    else None
                )
                pid = int(proc.pid)
                name, cmdline, username = _proc_metadata_cached(pid, now_mono)
                processes.append(
                    {
                        "pid": pid,
                        "name": name,
                        "memory_mib": mem_mib,
                        "cmdline": cmdline,
                        "username": username,
                    }
                )
            capability = read(nv.nvmlDeviceGetCudaComputeCapability, handle)
            gpus.append(
                {
                    "index": index,
                    "uuid": read(nv.nvmlDeviceGetUUID, handle),
                    "name": read(nv.nvmlDeviceGetName, handle),
                    "compute_capability": list(capability) if capability else None,
                    "memory_total_mib": round(memory.total / 1048576) if memory else None,
                    "memory_used_mib": round(memory.used / 1048576) if memory else None,
                    "utilization": util.gpu if util else None,
                    "temperature_c": read(
                        nv.nvmlDeviceGetTemperature, handle, nv.NVML_TEMPERATURE_GPU
                    ),
                    "power_w": power / 1000 if power is not None else None,
                    "power_limit_w": limit / 1000 if limit is not None else None,
                    "default_power_limit_w": defaults / 1000 if defaults is not None else None,
                    "power_min_w": constraints[0] / 1000 if constraints else None,
                    "power_max_w": constraints[1] / 1000 if constraints else None,
                    "graphics_clock_mhz": read(
                        nv.nvmlDeviceGetClockInfo, handle, nv.NVML_CLOCK_GRAPHICS
                    ),
                    "memory_clock_mhz": mem_clock,
                    "supported_graphics_clocks_mhz": sorted(clocks or []),
                    "energy_j": energy / 1000 if energy is not None else None,
                    "processes": processes,
                }
            )
        return {
            "available": True,
            "timestamp": time.time(),
            "gpus": gpus,
            "driver": read(nv.nvmlSystemGetDriverVersion),
            "scope": "gpu_boards",
        }
    finally:
        with suppress(nv.NVMLError):
            nv.nvmlShutdown()


_NVLINK_VERSION_MAP = {
    1: ("1.0", 20.0),
    2: ("2.0", 25.0),
    3: ("2.2", 25.0),
    4: ("3.0", 25.0),
    5: ("3.1", 25.0),
    6: ("4.0", 25.0),
    7: ("5.0", 50.0),
    8: ("6.0", 50.0),
}
_NVML_FIELD_BATCH_SIZE = 12
_NVLINK_TOPO_CACHE_TTL_SEC = 60.0
_NVLINK_ENDPOINT_BACKOFF_SEC = 120.0

_nvlink_lock = threading.Lock()
_nvlink_prev: dict[tuple[str, int], tuple[float, int, int]] = {}
_nvlink_pair_cum_bytes: dict[tuple[int, int], int] = {}
_nvlink_engine_prev: dict[str, tuple[float, int, list[list[int]]]] = {}
_nvlink_topo_cache: dict[str, tuple[float, dict]] = {}
_nvlink_hw_unsupported_uuids: set[str] = set()
_nvlink_endpoint_backoff: dict[tuple[str, int | None], float] = {}
_nvlink_history: collections.deque[dict] = collections.deque(maxlen=60)
_nvlink_peak_gbps: float = 0.0
_nvlink_session_bytes: int = 0


def _reset_nvlink_state() -> None:
    global _nvlink_peak_gbps, _nvlink_session_bytes
    with _nvlink_lock:
        _nvlink_prev.clear()
        _nvlink_pair_cum_bytes.clear()
        _nvlink_engine_prev.clear()
        _nvlink_topo_cache.clear()
        _nvlink_hw_unsupported_uuids.clear()
        _nvlink_endpoint_backoff.clear()
        _nvlink_history.clear()
        _nvlink_peak_gbps = 0.0
        _nvlink_session_bytes = 0


def _nvml_field_values_chunked(nv, handle, specs: list[tuple[int, int]]) -> list | None:
    """Query NVML field values in small batches (<= 12) to avoid R580 libnvidia-ml heap corruption."""
    if not specs:
        return []
    out: list = []
    for off in range(0, len(specs), _NVML_FIELD_BATCH_SIZE):
        chunk = specs[off : off + _NVML_FIELD_BATCH_SIZE]
        try:
            vals = nv.nvmlDeviceGetFieldValues(handle, chunk)
        except nv.NVMLError:
            return None
        if vals is None or len(vals) != len(chunk):
            return None
        out.extend(vals)
    return out


def _poll_engine_nvlink(uuid_to_idx: dict[str, int], now_mono: float) -> dict | None:
    """Query active local 1CatRT servers (/v1/nvlink) for real collective byte counters.

    Provides exact per-pair NVLink throughput even on Volta (V100) + NVIDIA R570/R580
    drivers where NVIDIA removed legacy NVML NVLink hardware byte counters.
    """
    # (key, label, base_url, api_key, pid, uuids)
    targets: list[tuple[str, str, str, str, int | None, list[str]]] = []
    try:
        from . import db, engine

        def _extract_local_url(rec: dict) -> str | None:
            base = str(rec.get("base_url") or "").strip().rstrip("/")
            if base.startswith("http://127.0.0.1:") or base.startswith("http://localhost:"):
                return base
            port = rec.get("port")
            if port:
                return f"http://127.0.0.1:{int(port)}"
            return None

        seen_urls: set[str] = set()
        for inst in engine.running_instances():
            url = _extract_local_url(inst)
            prof = inst.get("profile") or {}
            uuids = list(prof.get("gpu_uuids") or [])
            if url and url not in seen_urls and len(uuids) > 1:
                seen_urls.add(url)
                label = str(prof.get("name") or prof.get("served_model_name") or "1CatRT LLM")
                api_key = str(inst.get("api_key") or "").strip()
                pid = int(inst["pid"]) if inst.get("pid") else None
                targets.append((f"llm:{url}:{pid or 0}", label, url, api_key, pid, uuids))

        active = engine.private_state()
        if active.get("pid"):
            url = _extract_local_url(active)
            prof = active.get("profile") or {}
            uuids = list(prof.get("gpu_uuids") or [])
            if url and url not in seen_urls and len(uuids) > 1:
                seen_urls.add(url)
                label = str(prof.get("name") or prof.get("served_model_name") or "1CatRT LLM")
                api_key = str(active.get("api_key") or "").strip()
                pid = int(active["pid"])
                targets.append((f"llm:{url}:{pid}", label, url, api_key, pid, uuids))

        for svc in db.all_records("creative_services"):
            cinst = db.get("creative_instances", svc["id"]) or {}
            if cinst.get("state") not in {"ready", "loading"}:
                continue
            url = _extract_local_url(cinst)
            uuids = list(svc.get("gpu_uuids") or [])
            if url and url not in seen_urls and len(uuids) > 1:
                seen_urls.add(url)
                label = str(svc.get("name") or svc.get("checkpoint") or "1CatRT Creative")
                api_key = str(cinst.get("api_key") or "").strip()
                pid = int(cinst["pid"]) if cinst.get("pid") else None
                targets.append((f"creative:{url}:{pid or 0}", label, url, api_key, pid, uuids))
    except Exception:
        return None

    active_keys = {t[0] for t in targets}
    with _nvlink_lock:
        for stale in list(_nvlink_engine_prev.keys()):
            if stale not in active_keys:
                _nvlink_engine_prev.pop(stale, None)

    if not targets:
        return None

    # directed_gbps[(src_phys, dst_phys)] = rate GB/s
    directed_gbps: dict[tuple[int, int], float] = {}
    directed_cum_bytes: dict[tuple[int, int], int] = {}
    total_ops_per_s = 0.0
    total_bytes_cum = 0
    delta_bytes_tick = 0
    total_ops_cum = 0
    sources: list[str] = []
    any_ok = False

    with httpx.Client(timeout=0.35, trust_env=False) as client:
        for key, label, base_url, api_key, pid, uuids in targets:
            ep_key = (base_url, pid)
            with _nvlink_lock:
                backoff_until = _nvlink_endpoint_backoff.get(ep_key, 0.0)
            if now_mono < backoff_until:
                continue

            headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
            try:
                resp = client.get(f"{base_url}/v1/nvlink", headers=headers)
                if resp.status_code in {401, 403, 404, 405, 501}:
                    with _nvlink_lock:
                        _nvlink_endpoint_backoff[ep_key] = now_mono + _NVLINK_ENDPOINT_BACKOFF_SEC
                    continue
                if resp.status_code != 200:
                    continue
                data = resp.json()
                if not isinstance(data, dict):
                    continue
                matrix = data.get("matrix_bytes")
                if not isinstance(matrix, list):
                    continue
                ops_total = int(data.get("ops_total") or 0)
                total_bytes = int(data.get("total_bytes") or 0)
            except Exception:
                continue

            any_ok = True
            sources.append(label)
            total_bytes_cum += total_bytes
            total_ops_cum += ops_total

            rank_to_phys: list[int] = []
            for rank_i, u in enumerate(uuids):
                rank_to_phys.append(uuid_to_idx.get(u, rank_i))

            int_matrix = [
                [int(v) for v in row] if isinstance(row, list) else [] for row in matrix
            ]
            with _nvlink_lock:
                prev = _nvlink_engine_prev.get(key)
                _nvlink_engine_prev[key] = (now_mono, ops_total, int_matrix)

            dt = (now_mono - prev[0]) if prev is not None else 0.0
            valid_dt = prev is not None and 0.05 <= dt <= 30.0
            if valid_dt and ops_total >= prev[1]:
                total_ops_per_s += (ops_total - prev[1]) / dt

            w = min(len(int_matrix), len(rank_to_phys))
            for i in range(w):
                row = int_matrix[i]
                for j in range(min(len(row), w)):
                    if i == j:
                        continue
                    cur_b = row[j]
                    p_src, p_dst = rank_to_phys[i], rank_to_phys[j]
                    directed_cum_bytes[(p_src, p_dst)] = (
                        directed_cum_bytes.get((p_src, p_dst), 0) + cur_b
                    )
                    if valid_dt and i < len(prev[2]) and j < len(prev[2][i]):
                        d_b = cur_b - prev[2][i][j]
                        if d_b > 0:
                            delta_bytes_tick += d_b
                            directed_gbps[(p_src, p_dst)] = (
                                directed_gbps.get((p_src, p_dst), 0.0) + d_b / (dt * 1e9)
                            )

    if not any_ok:
        return None
    return {
        "directed_gbps": directed_gbps,
        "directed_cum_bytes": directed_cum_bytes,
        "ops_per_sec": round(total_ops_per_s, 1),
        "ops_total": total_ops_cum,
        "total_bytes": total_bytes_cum,
        "delta_bytes": delta_bytes_tick,
        "source": " + ".join(sources),
    }


def _field_val_to_float(nv, item) -> float | None:
    if getattr(item, "nvmlReturn", -1) != 0:
        return None
    vtype = getattr(item, "valueType", -1)
    val = item.value
    if vtype == getattr(nv, "NVML_VALUE_TYPE_UNSIGNED_LONG_LONG", 3):
        return float(val.ullVal)
    if vtype == getattr(nv, "NVML_VALUE_TYPE_UNSIGNED_INT", 1):
        return float(val.uiVal)
    if vtype == getattr(nv, "NVML_VALUE_TYPE_UNSIGNED_LONG", 2):
        return float(val.ulVal)
    if vtype == getattr(nv, "NVML_VALUE_TYPE_SIGNED_LONG_LONG", 4):
        return float(val.sllVal)
    if vtype == getattr(nv, "NVML_VALUE_TYPE_DOUBLE", 0):
        return float(val.dVal)
    return None


def _norm_pci_bus_id(raw) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        raw = raw.decode(errors="ignore")
    return str(raw).strip().lower().lstrip("\x00")


def nvlink_snapshot() -> dict:
    """Real-time NVLink topology, physical wiring, and per-link TX/RX throughput (GB/s).

    Combines hardware NVML counters (Ampere/Hopper/Blackwell/Volta-R535) with
    1CatRT lock-free collective counters (/v1/nvlink) on drivers where NVIDIA
    removed legacy Volta NVLink counters (e.g., V100 + R580).
    Returns available=False (reason='pcie_only') on PCIe-only systems without active NVLink.
    """
    global _nvlink_peak_gbps, _nvlink_session_bytes
    now_wall = time.time()
    now_mono = time.monotonic()
    try:
        import pynvml as nv
    except Exception as error:
        return {
            "available": False,
            "reason": "no_gpu",
            "error": str(error),
            "timestamp": now_wall,
            "gpus": [],
            "links": [],
            "pairs": [],
            "history": [],
        }

    def read(fn, *args):
        return _read_nvml(nv, fn, *args)

    uuid_to_idx: dict[str, int] = {}
    gpu_meta: list[dict] = []
    all_links: list[dict] = []
    detected_versions: list[str] = []
    detected_speeds: list[float] = []
    hw_counters_supported = False
    hw_delta_bytes_this_tick = 0
    hw_pair_deltas: dict[tuple[int, int], int] = {}

    use_persistent = _is_real_pynvml(nv)
    nvml_ctx = _nvml_session_lock if use_persistent else suppress()
    with nvml_ctx:
        if not use_persistent:
            try:
                nv.nvmlInit()
            except Exception as error:
                return {
                    "available": False,
                    "reason": "no_gpu",
                    "error": str(error),
                    "timestamp": now_wall,
                    "gpus": [],
                    "links": [],
                    "pairs": [],
                    "history": [],
                }
        try:
            handles = []
            bus_to_idx: dict[str, int] = {}
            if use_persistent:
                try:
                    _, session_entries = _ensure_nvml_session_locked(nv)
                except Exception as error:
                    _reset_nvml_session_locked()
                    return {
                        "available": False,
                        "reason": "no_gpu",
                        "error": str(error),
                        "timestamp": now_wall,
                        "gpus": [],
                        "links": [],
                        "pairs": [],
                        "history": [],
                    }
                if not session_entries:
                    return {
                        "available": False,
                        "reason": "no_gpu",
                        "timestamp": now_wall,
                        "gpus": [],
                        "links": [],
                        "pairs": [],
                        "history": [],
                    }
                for idx, handle, static in session_entries:
                    bus_id = static.get("pci_bus_id") or ""
                    if bus_id:
                        bus_to_idx[bus_id] = idx
                    uuid = static.get("uuid") or f"gpu-{idx}"
                    uuid_to_idx[uuid] = idx
                    power_mw = read(getattr(nv, "nvmlDeviceGetPowerUsage", None), handle)
                    util = read(getattr(nv, "nvmlDeviceGetUtilizationRates", None), handle)
                    temp = read(
                        getattr(nv, "nvmlDeviceGetTemperature", None),
                        handle,
                        getattr(nv, "NVML_TEMPERATURE_GPU", 0),
                    )
                    mem = read(getattr(nv, "nvmlDeviceGetMemoryInfo", None), handle)
                    meta = {
                        "index": idx,
                        "uuid": uuid,
                        "name": static.get("name") or f"GPU {idx}",
                        "pci_bus_id": bus_id,
                        "active_links": 0,
                        "tx_gbps": 0.0,
                        "rx_gbps": 0.0,
                        "max_link_gbps": 0.0,
                        "power_w": round(power_mw / 1000.0, 1) if power_mw is not None else None,
                        "utilization": int(util.gpu) if util is not None else None,
                        "temperature_c": int(temp) if temp is not None else None,
                        "memory_pct": round((mem.used / mem.total) * 100.0, 1) if mem and mem.total else None,
                        "pcie_tx_mbps": None,
                        "pcie_rx_mbps": None,
                    }
                    handles.append((idx, handle, meta))
                    gpu_meta.append(meta)
            else:
                count = read(nv.nvmlDeviceGetCount) or 0
                if count <= 0:
                    return {
                        "available": False,
                        "reason": "no_gpu",
                        "timestamp": now_wall,
                        "gpus": [],
                        "links": [],
                        "pairs": [],
                        "history": [],
                    }
                for idx in range(count):
                    handle = read(nv.nvmlDeviceGetHandleByIndex, idx)
                    if handle is None:
                        continue
                    pci = read(nv.nvmlDeviceGetPciInfo, handle)
                    bus_id = _norm_pci_bus_id(getattr(pci, "busId", None)) if pci is not None else ""
                    if bus_id:
                        bus_to_idx[bus_id] = idx
                    uuid = read(nv.nvmlDeviceGetUUID, handle) or f"gpu-{idx}"
                    uuid_to_idx[uuid] = idx
                    power_mw = read(getattr(nv, "nvmlDeviceGetPowerUsage", None), handle)
                    util = read(getattr(nv, "nvmlDeviceGetUtilizationRates", None), handle)
                    temp = read(
                        getattr(nv, "nvmlDeviceGetTemperature", None),
                        handle,
                        getattr(nv, "NVML_TEMPERATURE_GPU", 0),
                    )
                    mem = read(getattr(nv, "nvmlDeviceGetMemoryInfo", None), handle)
                    meta = {
                        "index": idx,
                        "uuid": uuid,
                        "name": read(nv.nvmlDeviceGetName, handle) or f"GPU {idx}",
                        "pci_bus_id": bus_id,
                        "active_links": 0,
                        "tx_gbps": 0.0,
                        "rx_gbps": 0.0,
                        "max_link_gbps": 0.0,
                        "power_w": round(power_mw / 1000.0, 1) if power_mw is not None else None,
                        "utilization": int(util.gpu) if util is not None else None,
                        "temperature_c": int(temp) if temp is not None else None,
                        "memory_pct": round((mem.used / mem.total) * 100.0, 1) if mem and mem.total else None,
                        "pcie_tx_mbps": None,
                        "pcie_rx_mbps": None,
                    }
                    handles.append((idx, handle, meta))
                    gpu_meta.append(meta)

            max_probe = min(int(getattr(nv, "NVML_NVLINK_MAX_LINKS", 18)), 18)
            fi_data_tx = getattr(nv, "NVML_FI_DEV_NVLINK_THROUGHPUT_DATA_TX", 138)
            fi_data_rx = getattr(nv, "NVML_FI_DEV_NVLINK_THROUGHPUT_DATA_RX", 139)
            fi_raw_tx = getattr(nv, "NVML_FI_DEV_NVLINK_THROUGHPUT_RAW_TX", 140)
            fi_raw_rx = getattr(nv, "NVML_FI_DEV_NVLINK_THROUGHPUT_RAW_RX", 141)
            fi_speed_common = getattr(nv, "NVML_FI_DEV_NVLINK_SPEED_MBPS_COMMON", 90)
            fi_remote_id = getattr(nv, "NVML_FI_DEV_NVLINK_REMOTE_NVLINK_ID", 146)
            fi_err_replay = getattr(nv, "NVML_FI_DEV_NVLINK_ERROR_DL_REPLAY", 161)
            fi_err_recovery = getattr(nv, "NVML_FI_DEV_NVLINK_ERROR_DL_RECOVERY", 162)
            fi_err_crc = getattr(nv, "NVML_FI_DEV_NVLINK_ERROR_DL_CRC", 163)
            active_state = getattr(nv, "NVML_FEATURE_ENABLED", 1)
            dev_type_switch = getattr(nv, "NVML_NVLINK_DEVICE_TYPE_SWITCH", 2)

            for idx, handle, meta in handles:
                gpu_uuid = meta["uuid"]
                with _nvlink_lock:
                    cached = _nvlink_topo_cache.get(gpu_uuid)
                    hw_unsupported_known = gpu_uuid in _nvlink_hw_unsupported_uuids

                if cached is not None and (now_mono - cached[0]) < _NVLINK_TOPO_CACHE_TTL_SEC:
                    topo_info = cached[1]
                    active_indices: list[tuple[int, int]] = topo_info["active_indices"]
                    common_speed_gbps: float | None = topo_info["common_speed_gbps"]
                    per_link_remote_port: dict[int, int | None] = topo_info["remote_ports"]
                    per_link_remote_meta: dict[int, tuple[str, int | None, str]] = topo_info["remote_meta"]
                else:
                    active_indices = []
                    for link in range(max_probe):
                        state = read(nv.nvmlDeviceGetNvLinkState, handle, link)
                        if state is None:
                            if link >= 6:
                                break
                            continue
                        if state == active_state:
                            ver_code = read(nv.nvmlDeviceGetNvLinkVersion, handle, link) or 0
                            active_indices.append((link, int(ver_code)))

                    common_speed_gbps = None
                    per_link_remote_port = {}
                    per_link_remote_meta = {}
                    if active_indices:
                        static_specs: list[tuple[int, int]] = [(fi_speed_common, 0)]
                        for link, _ in active_indices:
                            static_specs.append((fi_remote_id, link))
                        static_vals = _nvml_field_values_chunked(nv, handle, static_specs)
                        if static_vals is not None and len(static_vals) == len(static_specs):
                            sp_mbps = _field_val_to_float(nv, static_vals[0])
                            if sp_mbps and sp_mbps > 0:
                                common_speed_gbps = round(sp_mbps / 1000.0, 2)
                            for pos, (link, _) in enumerate(active_indices):
                                rem_v = _field_val_to_float(nv, static_vals[1 + pos])
                                per_link_remote_port[link] = int(rem_v) if rem_v is not None else None

                        for link, _ in active_indices:
                            remote_pci = read(nv.nvmlDeviceGetNvLinkRemotePciInfo, handle, link)
                            remote_bus = (
                                _norm_pci_bus_id(getattr(remote_pci, "busId", None))
                                if remote_pci is not None
                                else ""
                            )
                            peer_gpu = bus_to_idx.get(remote_bus)
                            remote_type = read(nv.nvmlDeviceGetNvLinkRemoteDeviceType, handle, link)
                            if peer_gpu is not None:
                                peer_type = "gpu"
                            elif remote_type == dev_type_switch:
                                peer_type = "nvswitch"
                            else:
                                peer_type = "other"
                            per_link_remote_meta[link] = (remote_bus, peer_gpu, peer_type)

                    with _nvlink_lock:
                        _nvlink_topo_cache[gpu_uuid] = (
                            now_mono,
                            {
                                "active_indices": active_indices,
                                "common_speed_gbps": common_speed_gbps,
                                "remote_ports": per_link_remote_port,
                                "remote_meta": per_link_remote_meta,
                            },
                        )

                if not active_indices:
                    continue

                per_link_kib: dict[int, tuple[int | None, int | None]] = {}
                per_link_errors: dict[int, int] = {}

                # Query error counters in small chunks (<= 12 fields per NVML call).
                err_specs: list[tuple[int, int]] = []
                for link, _ in active_indices:
                    err_specs.append((fi_err_crc, link))
                    err_specs.append((fi_err_replay, link))
                    err_specs.append((fi_err_recovery, link))
                err_vals = _nvml_field_values_chunked(nv, handle, err_specs)
                if err_vals is not None and len(err_vals) == len(err_specs):
                    for pos, (link, _) in enumerate(active_indices):
                        base = pos * 3
                        e1 = _field_val_to_float(nv, err_vals[base]) or 0.0
                        e2 = _field_val_to_float(nv, err_vals[base + 1]) or 0.0
                        e3 = _field_val_to_float(nv, err_vals[base + 2]) or 0.0
                        per_link_errors[link] = int(e1 + e2 + e3)

                if not hw_unsupported_known:
                    bw_specs: list[tuple[int, int]] = []
                    for link, _ in active_indices:
                        bw_specs.append((fi_data_tx, link))
                        bw_specs.append((fi_data_rx, link))
                    bw_vals = _nvml_field_values_chunked(nv, handle, bw_specs)
                    if bw_vals is not None and len(bw_vals) == len(bw_specs):
                        for pos, (link, _) in enumerate(active_indices):
                            tx_v = _field_val_to_float(nv, bw_vals[pos * 2])
                            rx_v = _field_val_to_float(nv, bw_vals[pos * 2 + 1])
                            per_link_kib[link] = (
                                int(tx_v) if tx_v is not None else None,
                                int(rx_v) if rx_v is not None else None,
                            )

                    # Fallback to RAW throughput counters if DATA counters were unsupported.
                    if all(
                        per_link_kib.get(link, (None, None))[0] is None for link, _ in active_indices
                    ):
                        raw_specs: list[tuple[int, int]] = []
                        for link, _ in active_indices:
                            raw_specs.append((fi_raw_tx, link))
                            raw_specs.append((fi_raw_rx, link))
                        raw_vals = _nvml_field_values_chunked(nv, handle, raw_specs)
                        if raw_vals is not None and len(raw_vals) == len(raw_specs):
                            for pos, (link, _) in enumerate(active_indices):
                                tx_v = _field_val_to_float(nv, raw_vals[pos * 2])
                                rx_v = _field_val_to_float(nv, raw_vals[pos * 2 + 1])
                                per_link_kib[link] = (
                                    int(tx_v) if tx_v is not None else None,
                                    int(rx_v) if rx_v is not None else None,
                                )

                    if all(
                        per_link_kib.get(link, (None, None))[0] is None for link, _ in active_indices
                    ):
                        with _nvlink_lock:
                            _nvlink_hw_unsupported_uuids.add(gpu_uuid)

                for link, ver_code in active_indices:
                    ver_str, default_gbps = _NVLINK_VERSION_MAP.get(ver_code, ("", 25.0))
                    speed_gbps = common_speed_gbps or default_gbps
                    if ver_str:
                        detected_versions.append(ver_str)
                    detected_speeds.append(speed_gbps)

                    remote_bus, peer_gpu, peer_type = per_link_remote_meta.get(
                        link, ("", None, "other")
                    )

                    tx_kib, rx_kib = per_link_kib.get(link, (None, None))
                    tx_gbps = 0.0
                    rx_gbps = 0.0
                    if tx_kib is not None and rx_kib is not None:
                        hw_counters_supported = True
                        key = (gpu_uuid, link)
                        with _nvlink_lock:
                            prev = _nvlink_prev.get(key)
                            _nvlink_prev[key] = (now_mono, tx_kib, rx_kib)
                        if prev is not None:
                            dt = now_mono - prev[0]
                            if 0.05 <= dt <= 30.0:
                                d_tx = tx_kib - prev[1]
                                d_rx = rx_kib - prev[2]
                                if d_tx >= 0:
                                    tx_gbps = round((d_tx * 1024.0) / (dt * 1e9), 3)
                                    hw_delta_bytes_this_tick += d_tx * 1024
                                if d_rx >= 0:
                                    rx_gbps = round((d_rx * 1024.0) / (dt * 1e9), 3)
                                if peer_type == "gpu" and peer_gpu is not None and idx < peer_gpu:
                                    p_delta = (max(0, d_tx) + max(0, d_rx)) * 1024
                                    if p_delta > 0:
                                        hw_pair_deltas[(idx, peer_gpu)] = (
                                            hw_pair_deltas.get((idx, peer_gpu), 0) + p_delta
                                        )

                    meta["active_links"] += 1
                    meta["tx_gbps"] = round(meta["tx_gbps"] + tx_gbps, 3)
                    meta["rx_gbps"] = round(meta["rx_gbps"] + rx_gbps, 3)
                    meta["max_link_gbps"] = max(meta["max_link_gbps"], speed_gbps)
                    all_links.append(
                        {
                            "gpu": idx,
                            "link": link,
                            "remote_link": per_link_remote_port.get(link),
                            "errors": per_link_errors.get(link, 0),
                            "active": True,
                            "version": ver_str or "NVLink",
                            "peer_gpu": peer_gpu,
                            "peer_type": peer_type,
                            "remote_pci_bus_id": remote_bus,
                            "speed_gbps": speed_gbps,
                            "tx_gbps": tx_gbps,
                            "rx_gbps": rx_gbps,
                        }
                    )
        finally:
            if not use_persistent:
                with suppress(nv.NVMLError):
                    nv.nvmlShutdown()

    if not all_links:
        return {
            "available": False,
            "reason": "pcie_only",
            "timestamp": now_wall,
            "gpus": gpu_meta,
            "links": [],
            "pairs": [],
            "history": [],
        }

    # Pull 1CatRT /v1/nvlink completely outside the NVML init/shutdown critical section.
    engine_stats = None if hw_counters_supported else _poll_engine_nvlink(uuid_to_idx, now_mono)
    telemetry_mode = (
        "hardware_nvml"
        if hw_counters_supported
        else "engine_live"
        if engine_stats is not None
        else "topology_only"
    )
    telemetry_source = (
        "NVIDIA NVML"
        if hw_counters_supported
        else engine_stats["source"]
        if engine_stats is not None
        else None
    )
    ops_per_sec = engine_stats["ops_per_sec"] if engine_stats is not None else None

    if hw_pair_deltas:
        with _nvlink_lock:
            for pair_key, delta_b in hw_pair_deltas.items():
                _nvlink_pair_cum_bytes[pair_key] = _nvlink_pair_cum_bytes.get(pair_key, 0) + delta_b

    # Deduplicate physical edges into undirected GPU<->GPU (or GPU<->NVSwitch) paths.
    pair_map: dict[tuple, dict] = {}
    for item in all_links:
        if item["peer_type"] == "gpu" and item["peer_gpu"] is not None:
            a, b = sorted((item["gpu"], item["peer_gpu"]))
            key = ("gpu", a, b)
            is_canonical = item["gpu"] == a
        else:
            a, b = item["gpu"], None
            key = (item["peer_type"], a, item["peer_type"])
            is_canonical = True

        entry = pair_map.setdefault(
            key,
            {
                "id": f"{a}-{b}" if b is not None else f"{a}-{item['peer_type']}",
                "a": a,
                "b": b,
                "peer_type": item["peer_type"],
                "version": item["version"],
                "per_lane_gbps": item["speed_gbps"],
                "_canon_lanes": [],
                "_mirror_lanes": [],
            },
        )
        if is_canonical:
            entry["_canon_lanes"].append(item)
        else:
            entry["_mirror_lanes"].append(item)

    if engine_stats is not None:
        for meta in gpu_meta:
            meta["tx_gbps"] = 0.0
            meta["rx_gbps"] = 0.0

    gpu_by_idx = {g["index"]: g for g in gpu_meta}
    pairs: list[dict] = []
    total_tx = 0.0
    total_rx = 0.0
    max_aggregate = 0.0

    for key in sorted(pair_map.keys()):
        entry = pair_map[key]
        lanes = entry["_canon_lanes"] or entry["_mirror_lanes"]
        used_mirror = not entry["_canon_lanes"]
        lane_count = len(lanes)
        a, b = entry["a"], entry["b"]
        pair_cum_bytes = 0

        if engine_stats is not None and entry["peer_type"] == "gpu" and b is not None:
            tx_sum = engine_stats["directed_gbps"].get((a, b), 0.0)
            rx_sum = engine_stats["directed_gbps"].get((b, a), 0.0)
            pair_cum_bytes = engine_stats["directed_cum_bytes"].get((a, b), 0) + engine_stats[
                "directed_cum_bytes"
            ].get((b, a), 0)
            if a in gpu_by_idx:
                gpu_by_idx[a]["tx_gbps"] = round(gpu_by_idx[a]["tx_gbps"] + tx_sum, 3)
                gpu_by_idx[a]["rx_gbps"] = round(gpu_by_idx[a]["rx_gbps"] + rx_sum, 3)
            if b in gpu_by_idx:
                gpu_by_idx[b]["tx_gbps"] = round(gpu_by_idx[b]["tx_gbps"] + rx_sum, 3)
                gpu_by_idx[b]["rx_gbps"] = round(gpu_by_idx[b]["rx_gbps"] + tx_sum, 3)
            per_lane_tx = tx_sum / max(1, lane_count)
            per_lane_rx = rx_sum / max(1, lane_count)
            for l in lanes:
                l["tx_gbps"] = round(per_lane_tx, 3)
                l["rx_gbps"] = round(per_lane_rx, 3)
        else:
            tx_sum = sum(l["rx_gbps"] if used_mirror else l["tx_gbps"] for l in lanes)
            rx_sum = sum(l["tx_gbps"] if used_mirror else l["rx_gbps"] for l in lanes)
            if hw_counters_supported and b is not None:
                with _nvlink_lock:
                    pair_cum_bytes = _nvlink_pair_cum_bytes.get((a, b), 0)

        cap = round(lane_count * entry["per_lane_gbps"] * 2.0, 1)
        total_rate = round(tx_sum + rx_sum, 3)
        util_pct = round(min(100.0, (total_rate / cap) * 100.0), 1) if cap > 0 else 0.0
        total_tx += tx_sum
        total_rx += rx_sum
        max_aggregate += cap
        pairs.append(
            {
                "id": entry["id"],
                "a": a,
                "b": b,
                "peer_type": entry["peer_type"],
                "lane_count": lane_count,
                "version": entry["version"],
                "per_lane_gbps": entry["per_lane_gbps"],
                "capacity_gbps": cap,
                "tx_gbps": round(tx_sum, 3),
                "rx_gbps": round(rx_sum, 3),
                "total_gbps": total_rate,
                "utilization_pct": util_pct,
                "cumulative_bytes": pair_cum_bytes,
                "errors": sum(int(l.get("errors") or 0) for l in lanes),
                "lanes": [
                    {
                        "gpu": l["gpu"],
                        "link": l["link"],
                        "peer_gpu": l["peer_gpu"],
                        "remote_link": l.get("remote_link"),
                        "errors": int(l.get("errors") or 0),
                        "tx_gbps": l["tx_gbps"],
                        "rx_gbps": l["rx_gbps"],
                        "speed_gbps": l["speed_gbps"],
                        "version": l["version"],
                    }
                    for l in lanes
                ],
            }
        )

    has_switch = any(p["peer_type"] == "nvswitch" for p in pairs)
    gpu_pairs = [p for p in pairs if p["peer_type"] == "gpu"]
    active_gpu_count = sum(1 for g in gpu_meta if g["active_links"] > 0)
    if has_switch:
        topology_kind = "nvswitch"
    elif active_gpu_count >= 3 and len(gpu_pairs) >= active_gpu_count * (active_gpu_count - 1) // 2:
        topology_kind = "mesh"
    else:
        topology_kind = "p2p"

    version_label = max(set(detected_versions), key=detected_versions.count) if detected_versions else "NVLink"
    per_lane = max(set(detected_speeds), key=detected_speeds.count) if detected_speeds else 25.0

    total_gbps = round(total_tx + total_rx, 3)
    with _nvlink_lock:
        if hw_counters_supported:
            _nvlink_session_bytes += hw_delta_bytes_this_tick
            session_bytes = _nvlink_session_bytes
        elif engine_stats is not None:
            _nvlink_session_bytes = max(
                _nvlink_session_bytes + int(engine_stats.get("delta_bytes") or 0),
                int(engine_stats["total_bytes"]),
            )
            session_bytes = _nvlink_session_bytes
        else:
            session_bytes = _nvlink_session_bytes
        if total_gbps > _nvlink_peak_gbps:
            _nvlink_peak_gbps = total_gbps
        peak_gbps = round(_nvlink_peak_gbps, 3)
        if not _nvlink_history or now_wall - _nvlink_history[-1]["t"] >= 0.45:
            _nvlink_history.append(
                {
                    "t": round(now_wall, 2),
                    "tx_gbps": round(total_tx, 3),
                    "rx_gbps": round(total_rx, 3),
                    "total_gbps": total_gbps,
                    "ops_per_sec": ops_per_sec or 0.0,
                }
            )
        history_out = list(_nvlink_history)

    return {
        "available": True,
        "reason": None,
        "timestamp": now_wall,
        "telemetry_mode": telemetry_mode,
        "telemetry_source": telemetry_source,
        "hardware_counters_supported": hw_counters_supported,
        "topology_kind": topology_kind,
        "link_version": version_label,
        "per_lane_gbps": per_lane,
        "active_gpu_count": active_gpu_count,
        "total_lanes": sum(p["lane_count"] for p in pairs),
        "total_tx_gbps": round(total_tx, 3),
        "total_rx_gbps": round(total_rx, 3),
        "total_gbps": total_gbps,
        "peak_gbps": peak_gbps,
        "session_bytes": session_bytes,
        "ops_per_sec": ops_per_sec,
        "max_aggregate_gbps": round(max_aggregate, 1),
        "gpus": gpu_meta,
        "links": all_links,
        "pairs": pairs,
        "history": history_out,
    }


_helper_check_lock = threading.Lock()
_helper_check_cache: tuple[tuple, float, dict] | None = None
_HELPER_CHECK_TTL_SEC = 60.0


def helper_path() -> Path:
    return Path(os.environ.get("ONECAT_GPU_HELPER", "/usr/local/libexec/onecat-gpu-helper"))


def invalidate_helper_cache() -> None:
    global _helper_check_cache
    with _helper_check_lock:
        _helper_check_cache = None


def helper_check_info(*, force: bool = False) -> dict:
    """Cached `sudo -n onecat-gpu-helper check` to avoid spawning sudo every 2s."""
    global _helper_check_cache
    helper = helper_path()
    if not helper.is_file():
        return {}
    try:
        helper_mtime = helper.stat().st_mtime_ns
    except OSError:
        return {}
    policy_path = Path("/etc/onecat-studio/gpu-helper.json")
    try:
        policy_mtime = policy_path.stat().st_mtime_ns
    except OSError:
        policy_mtime = 0
    cache_key = (str(helper), helper_mtime, policy_mtime, id(subprocess.run))
    now = time.monotonic()
    if not force:
        with _helper_check_lock:
            if (
                _helper_check_cache is not None
                and _helper_check_cache[0] == cache_key
                and (now - _helper_check_cache[1]) < _HELPER_CHECK_TTL_SEC
            ):
                return dict(_helper_check_cache[2])
    try:
        result = subprocess.run(
            ["sudo", "-n", str(helper), "check"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        data = json.loads(result.stdout) if result.returncode == 0 else {}
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        data = {}
    with _helper_check_lock:
        _helper_check_cache = (cache_key, time.monotonic(), dict(data))
    return data


def control_available() -> bool:
    return bool(helper_check_info().get("available"))


def selected_devices(uuids: list[str]) -> list[dict]:
    devices = {d["uuid"]: d for d in snapshot()["gpus"]}
    if not uuids or any(id not in devices for id in uuids):
        raise ValueError(
            "选中的显卡已不在本机，请在设置中重新绑定 / "
            "Selected GPUs are not present on this machine; re-bind GPU control in Settings"
        )
    return [devices[id] for id in uuids]


def validate_setting(uuids: list[str], setting: dict, *, devices=None):
    selected = (
        selected_devices(uuids) if devices is None else [d for d in devices if d["uuid"] in uuids]
    )
    if {d["uuid"] for d in selected} != set(uuids):
        raise ValueError(
            "选中的显卡已不在本机，请在设置中重新绑定 / "
            "Selected GPUs are not present on this machine; re-bind GPU control in Settings"
        )
    for device in selected:
        watts = setting.get("power_limit_w")
        if watts is not None:
            low, high = device["power_min_w"], device["power_max_w"]
            if low is None or high is None or not low <= watts <= high:
                raise ValueError(f"{device['name']}: unsupported power limit {watts} W")
        clock = setting.get("graphics_clock_mhz")
        if clock is not None and clock not in (device.get("supported_graphics_clocks_mhz") or []):
            raise ValueError(f"{device['name']}: unsupported graphics clock {clock} MHz")


def apply(uuids: list[str], setting: dict):
    validate_setting(uuids, setting)
    result = subprocess.run(
        ["sudo", "-n", str(helper_path()), "apply"],
        input=json.dumps({"uuids": uuids, "setting": setting}),
        text=True,
        capture_output=True,
        timeout=30,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "GPU helper rejected the operation")
    # Record only successfully applied settings, for exact restoration of our own locks.
    from . import db

    for uuid in uuids:
        previous = db.get("hardware", uuid, {})
        if setting.get("reset_clocks"):
            previous["graphics_clock_mhz"] = None
        previous.update({k: v for k, v in setting.items() if v is not None})
        db.put("hardware", uuid, previous)


def check_ownership(uuids: list[str]):
    from .engine import owned_pids

    owned = owned_pids()
    for device in selected_devices(uuids):
        outsiders = [p["pid"] for p in device["processes"] if p["pid"] not in owned]
        if outsiders:
            raise RuntimeError(
                f"GPU {device['index']} is also used by other processes: {outsiders}"
            )


def capture_settings(uuids: list[str]) -> dict:
    check_ownership(uuids)
    result = subprocess.run(
        ["sudo", "-n", str(helper_path()), "snapshot"],
        input=json.dumps({"uuids": uuids, "details": True}),
        text=True,
        capture_output=True,
        timeout=30,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "GPU control helper is unavailable")
    policies = json.loads(result.stdout)
    if set(policies) != set(uuids) or any(
        not p.get("clock_policy_known") or p.get("recovery_pending") for p in policies.values()
    ):
        raise ValueError(
            "Clock policy is unknown. Select a GPU power mode first before running calibration"
        )
    return {
        uuid: {k: setting[k] for k in ("power_limit_w", "graphics_clock_mhz", "reset_clocks")}
        for uuid, setting in policies.items()
    }


def restore(settings: dict):
    errors = []
    for uuid, values in settings.items():
        try:
            apply([uuid], values)
        except Exception as error:
            errors.append(str(error))
    if errors:
        raise RuntimeError("Hardware restore failed: " + "; ".join(errors))


def recover_interrupted():
    """A persisted journal also covers worker SIGKILL, which cannot execute finally."""
    from . import db
    from .jobs import same_process

    for journal in (state_root() / "benchmarks").glob("*/restore-hardware.json"):
        job = db.get("jobs", journal.parent.name, {})
        if same_process(job.get("pid"), job.get("process_created")):
            continue
        settings = json.loads(journal.read_text())
        try:
            check_ownership(list(settings))
            restore(settings)
            journal.unlink()
            db.patch(
                "benchmarks",
                journal.parent.name,
                {
                    "state": "failed",
                    "hardware_restored": True,
                    "error": "Calibration worker exited",
                },
            )
            db.delete("engine", "hardware_recovery")
        except Exception as error:
            db.put(
                "engine", "hardware_recovery", {"run_id": journal.parent.name, "error": str(error)}
            )


def _studio_protected_pids() -> set[int]:
    """Never allow Clear VRAM to kill the Studio web process or its parent chain."""
    protected = {1, os.getpid()}
    with suppress(psutil.Error):
        proc = psutil.Process(os.getpid())
        for parent in proc.parents():
            protected.add(parent.pid)
    return protected


def _is_protected_process(pid: int, name: str, studio_pids: set[int]) -> bool:
    if pid <= 1 or pid in studio_pids:
        return True
    return (name or "").strip().lower() in PROTECTED_PROCESS_NAMES


def _can_signal_directly(pid: int) -> bool:
    if os.geteuid() == 0:
        return True
    try:
        return psutil.Process(pid).uids().real == os.geteuid()
    except psutil.Error:
        return False


def _helper_clear_supported() -> bool:
    data = helper_check_info()
    return bool(data.get("available")) and "clear-vram" in (data.get("capabilities") or [])


def vram_occupancy(gpu_uuids: list[str] | None = None) -> dict:
    """Inspect live GPU VRAM occupancy and categorize Studio vs external compute processes."""
    from . import engine
    from .creative.services import owned_pids as creative_owned_pids

    snap = snapshot()
    all_gpus = snap.get("gpus") or []
    requested = [u for u in (gpu_uuids or []) if isinstance(u, str) and u]
    target_gpus = [g for g in all_gpus if not requested or g.get("uuid") in requested]

    inference_pids = engine.owned_pids()
    creative_pids = creative_owned_pids()
    studio_protected = _studio_protected_pids()

    by_pid: dict[int, dict] = {}
    gpu_rows = []
    for g in target_gpus:
        ext_mem = 0
        studio_mem = 0
        ext_pids_on_gpu: set[int] = set()
        for proc in g.get("processes") or []:
            pid = int(proc["pid"])
            mem = proc.get("memory_mib")
            mem_val = int(mem) if isinstance(mem, (int, float)) and mem >= 0 else 0
            name = str(proc.get("name") or "unknown")
            if pid in inference_pids:
                owner = "studio_inference"
            elif pid in creative_pids:
                owner = "studio_creative"
            else:
                owner = "external"
            protected = _is_protected_process(pid, name, studio_protected)
            if owner == "external":
                ext_mem += mem_val
                if not protected:
                    ext_pids_on_gpu.add(pid)
            else:
                studio_mem += mem_val

            entry = by_pid.get(pid)
            if entry is None:
                entry = {
                    "pid": pid,
                    "name": name,
                    "cmdline": str(proc.get("cmdline") or ""),
                    "username": proc.get("username"),
                    "owner": owner,
                    "protected": protected,
                    "can_kill_directly": _can_signal_directly(pid) and not protected,
                    "memory_mib": 0,
                    "gpu_indices": [],
                    "gpu_uuids": [],
                }
                by_pid[pid] = entry
            entry["memory_mib"] += mem_val
            if g.get("index") is not None and g["index"] not in entry["gpu_indices"]:
                entry["gpu_indices"].append(g["index"])
            if g.get("uuid") and g["uuid"] not in entry["gpu_uuids"]:
                entry["gpu_uuids"].append(g["uuid"])

        gpu_rows.append(
            {
                "index": g.get("index"),
                "uuid": g.get("uuid"),
                "name": g.get("name"),
                "memory_total_mib": g.get("memory_total_mib"),
                "memory_used_mib": g.get("memory_used_mib"),
                "external_memory_mib": ext_mem,
                "studio_memory_mib": studio_mem,
                "external_process_count": len(ext_pids_on_gpu),
            }
        )

    processes = sorted(
        by_pid.values(),
        key=lambda item: (
            0 if item["owner"] == "external" else 1,
            -item["memory_mib"],
            item["pid"],
        ),
    )
    external_procs = [p for p in processes if p["owner"] == "external" and not p["protected"]]
    studio_procs = [p for p in processes if p["owner"] in {"studio_inference", "studio_creative"}]
    total_mib = sum((g.get("memory_total_mib") or 0) for g in target_gpus)
    used_mib = sum((g.get("memory_used_mib") or 0) for g in target_gpus)
    external_mib = sum(p["memory_mib"] for p in external_procs)
    studio_mib = sum(p["memory_mib"] for p in studio_procs)
    return {
        "available": bool(snap.get("available")),
        "error": snap.get("error"),
        "timestamp": snap.get("timestamp", time.time()),
        "gpus": gpu_rows,
        "processes": processes,
        "total_memory_mib": total_mib,
        "used_memory_mib": used_mib,
        "external_memory_mib": external_mib,
        "studio_memory_mib": studio_mib,
        "has_external_usage": bool(external_procs),
        "has_studio_usage": bool(studio_procs),
        "helper_clear_supported": _helper_clear_supported(),
    }


class _DirectStopJob:
    """Minimal Job shim for synchronous Studio engine teardown during Clear VRAM."""

    payload: dict = {}

    def update(self, *args, **kwargs):
        return None

    def check_cancelled(self):
        return None


def _wait_pids_exit(pids: set[int], timeout_s: float) -> set[int]:
    deadline = time.monotonic() + timeout_s
    remaining = set(pids)
    while remaining and time.monotonic() < deadline:
        for pid in list(remaining):
            try:
                proc = psutil.Process(pid)
                if proc.status() == psutil.STATUS_ZOMBIE:
                    remaining.discard(pid)
            except psutil.NoSuchProcess:
                remaining.discard(pid)
            except psutil.Error:
                pass
        if remaining:
            time.sleep(0.15)
    return remaining


def clear_vram(
    *,
    scope: str = "external",
    gpu_uuids: list[str] | None = None,
    pids: list[int] | None = None,
) -> dict:
    """Safely release GPU VRAM occupied by external compute processes (and optionally Studio models)."""
    if scope not in {"external", "all"}:
        raise ValueError("scope must be 'external' or 'all'")
    if pids is not None and (
        not isinstance(pids, list) or any(not isinstance(p, int) or isinstance(p, bool) for p in pids)
    ):
        raise ValueError("pids must be a list of integers")

    from . import db, engine
    from .creative import services as creative_services

    before = vram_occupancy(gpu_uuids)
    if not before["available"]:
        raise RuntimeError(before.get("error") or "NVIDIA GPU telemetry is unavailable")

    stopped_studio = False
    if scope == "all" and pids is None:
        target_uuid_set = {g["uuid"] for g in before["gpus"] if g.get("uuid")}
        if gpu_uuids:
            to_stop = engine.overlapping_instances(target_uuid_set)
        else:
            to_stop = engine.running_instances()
            if not to_stop:
                st = engine.private_state()
                if st.get("state") in {"ready", "loading", "unavailable", "stopping"} or st.get("pid"):
                    to_stop = [st]
        for inst in to_stop:
            iid = engine.instance_id_of(inst)
            pid_prof = inst.get("profile_id")
            if iid or pid_prof:
                engine.stop(_DirectStopJob(), force=True, instance_id=iid or None, profile_id=pid_prof)
            else:
                engine.stop(_DirectStopJob(), force=True)
            stopped_studio = True
        for record in db.all_records("creative_services"):
            if record.get("kind") not in {"h3-local", "image-local"}:
                continue
            if target_uuid_set and not target_uuid_set.intersection(record.get("gpu_uuids", [])):
                continue
            if creative_services.requires_stop(record["id"]):
                creative_services.stop_owned(record["id"])
                stopped_studio = True

    live = vram_occupancy(gpu_uuids)
    live_by_pid = {p["pid"]: p for p in live["processes"]}
    requested_pids = set(pids) if pids is not None else None

    candidates: list[dict] = []
    for proc in live["processes"]:
        if proc["protected"]:
            continue
        if requested_pids is not None:
            if proc["pid"] not in requested_pids:
                continue
            if scope == "external" and proc["owner"] != "external":
                continue
        else:
            if scope == "external" and proc["owner"] != "external":
                continue
        candidates.append(proc)

    terminated: list[dict] = []
    failed: list[dict] = []
    direct_sent: set[int] = set()
    need_helper: list[dict] = []

    for proc in candidates:
        pid = proc["pid"]
        try:
            os.kill(pid, signal.SIGTERM)
            direct_sent.add(pid)
        except ProcessLookupError:
            terminated.append(proc)
        except PermissionError:
            need_helper.append(proc)

    if direct_sent:
        stubborn = _wait_pids_exit(direct_sent, 3.0)
        for pid in direct_sent - stubborn:
            terminated.append(live_by_pid[pid])
        still_alive: set[int] = set()
        for pid in stubborn:
            try:
                os.kill(pid, signal.SIGKILL)
                still_alive.add(pid)
            except ProcessLookupError:
                terminated.append(live_by_pid[pid])
            except PermissionError:
                need_helper.append(live_by_pid[pid])
        if still_alive:
            remained = _wait_pids_exit(still_alive, 2.0)
            for pid in still_alive - remained:
                terminated.append(live_by_pid[pid])
            for pid in remained:
                failed.append(
                    {
                        **live_by_pid[pid],
                        "reason": "进程未能在超时内退出 / Process did not exit within timeout",
                    }
                )

    if need_helper:
        helper_uuids = sorted({u for p in need_helper for u in p["gpu_uuids"] if u})
        helper_pids = [p["pid"] for p in need_helper]
        helper_ok_pids: set[int] = set()
        helper_err = ""
        if helper_uuids and _helper_clear_supported():
            try:
                result = subprocess.run(
                    ["sudo", "-n", str(helper_path()), "clear-vram"],
                    input=json.dumps({"uuids": helper_uuids, "pids": helper_pids}),
                    text=True,
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                payload = json.loads(result.stdout) if result.stdout.strip() else {}
                for item in payload.get("terminated") or []:
                    if isinstance(item, int):
                        helper_ok_pids.add(item)
                if result.returncode != 0 and not helper_ok_pids:
                    helper_err = result.stderr.strip() or payload.get("error") or ""
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                helper_err = str(exc)
        for proc in need_helper:
            if proc["pid"] in helper_ok_pids:
                terminated.append(proc)
            else:
                user_hint = f" ({proc['username']})" if proc.get("username") else ""
                failed.append(
                    {
                        **proc,
                        "reason": helper_err
                        or f"需要管理员权限终止其他用户进程{user_hint}，可执行 sudo kill -9 {proc['pid']} / "
                        f"Elevated privileges required for another user's process{user_hint}; run sudo kill -9 {proc['pid']}",
                    }
                )

    if terminated or stopped_studio:
        time.sleep(0.4)
    after = vram_occupancy(gpu_uuids)
    freed = max(0, before["used_memory_mib"] - after["used_memory_mib"])
    return {
        "ok": len(failed) == 0,
        "scope": scope,
        "stopped_studio": stopped_studio,
        "terminated": terminated,
        "failed": failed,
        "freed_memory_mib": freed,
        "before": before,
        "after": after,
    }
