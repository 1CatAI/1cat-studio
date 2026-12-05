# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Tests for GPU VRAM occupancy inspection, safe Clear VRAM, helper clear-vram, and queued download cancel."""

from __future__ import annotations

import importlib.util
import signal
from pathlib import Path

from onecat import config, db, engine, gpu, jobs
from onecat.creative import services as creative_services

ROOT = Path(__file__).resolve().parents[3]


def _load_gpu_helper():
    path = ROOT / "studio" / "scripts" / "onecat-gpu-helper.py"
    spec = importlib.util.spec_from_file_location("onecat_gpu_helper_mod", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _fake_snapshot(ext_alive: bool = True, studio_alive: bool = True):
    procs0 = []
    if studio_alive:
        procs0.append(
            {
                "pid": 2001,
                "name": "VLLM::EngineCore",
                "memory_mib": 12000,
                "cmdline": "vllm serve /models/qwen4",
                "username": "ymzx",
            }
        )
    if ext_alive:
        procs0.append(
            {
                "pid": 3001,
                "name": "python3",
                "memory_mib": 8192,
                "cmdline": "python3 train.py",
                "username": "ymzx",
            }
        )
    procs0.append(
        {
            "pid": 999,
            "name": "Xorg",
            "memory_mib": 128,
            "cmdline": "/usr/lib/xorg/Xorg",
            "username": "root",
        }
    )
    return {
        "available": True,
        "timestamp": 1700000000.0,
        "gpus": [
            {
                "index": 0,
                "uuid": "GPU-11111111-1111-1111-1111-111111111111",
                "name": "Tesla V100-SXM2-32GB",
                "memory_total_mib": 32768,
                "memory_used_mib": (12000 if studio_alive else 0) + (8192 if ext_alive else 0) + 128,
                "processes": procs0,
            }
        ],
    }


def test_vram_occupancy_categorizes_studio_external_and_protected(monkeypatch):
    monkeypatch.setattr(gpu, "snapshot", lambda: _fake_snapshot(True, True))
    monkeypatch.setattr(engine, "owned_pids", lambda: {2001})
    monkeypatch.setattr(creative_services, "owned_pids", lambda: set())
    monkeypatch.setattr(gpu, "_can_signal_directly", lambda pid: pid != 999)
    monkeypatch.setattr(gpu, "_helper_clear_supported", lambda: True)

    occ = gpu.vram_occupancy()
    assert occ["available"] is True
    assert occ["has_external_usage"] is True
    assert occ["has_studio_usage"] is True
    assert occ["external_memory_mib"] == 8192
    assert occ["studio_memory_mib"] == 12000
    by_pid = {p["pid"]: p for p in occ["processes"]}
    assert by_pid[2001]["owner"] == "studio_inference"
    assert by_pid[2001]["protected"] is False
    assert by_pid[3001]["owner"] == "external"
    assert by_pid[3001]["protected"] is False
    assert by_pid[999]["protected"] is True


def test_clear_vram_external_never_kills_studio_or_protected_or_arbitrary_pids(monkeypatch):
    state = {"ext_alive": True, "studio_alive": True}
    killed = []

    monkeypatch.setattr(gpu, "snapshot", lambda: _fake_snapshot(state["ext_alive"], state["studio_alive"]))
    monkeypatch.setattr(engine, "owned_pids", lambda: {2001} if state["studio_alive"] else set())
    monkeypatch.setattr(creative_services, "owned_pids", lambda: set())
    monkeypatch.setattr(gpu, "_can_signal_directly", lambda pid: True)
    monkeypatch.setattr(gpu, "_helper_clear_supported", lambda: False)
    monkeypatch.setattr(gpu.time, "sleep", lambda _s: None)

    def fake_kill(pid, sig):
        killed.append((pid, sig))
        if pid == 3001:
            state["ext_alive"] = False

    monkeypatch.setattr(gpu.os, "kill", fake_kill)
    monkeypatch.setattr(gpu, "_wait_pids_exit", lambda pids, timeout_s: set())

    # Attempting to pass an arbitrary non-GPU PID (88888) and protected PID (999) must not touch them.
    res = gpu.clear_vram(scope="external", pids=[88888, 999, 3001])
    assert res["ok"] is True
    assert res["stopped_studio"] is False
    assert killed == [(3001, signal.SIGTERM)]
    assert [p["pid"] for p in res["terminated"]] == [3001]
    assert res["freed_memory_mib"] == 8192
    assert state["studio_alive"] is True


def test_clear_vram_all_stops_studio_engine_and_external(monkeypatch, tmp_path):
    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    config.initialize_paths()
    state = {"ext_alive": True, "studio_alive": True}
    stopped_called = []

    monkeypatch.setattr(gpu, "snapshot", lambda: _fake_snapshot(state["ext_alive"], state["studio_alive"]))
    monkeypatch.setattr(engine, "private_state", lambda: {"state": "ready", "pid": 2001} if state["studio_alive"] else {"state": "stopped"})
    monkeypatch.setattr(engine, "owned_pids", lambda: {2001} if state["studio_alive"] else set())
    monkeypatch.setattr(creative_services, "owned_pids", lambda: set())
    monkeypatch.setattr(gpu, "_can_signal_directly", lambda pid: True)
    monkeypatch.setattr(gpu, "_helper_clear_supported", lambda: False)
    monkeypatch.setattr(gpu.time, "sleep", lambda _s: None)

    def fake_stop(job, force=False):
        stopped_called.append(force)
        state["studio_alive"] = False

    def fake_kill(pid, sig):
        if pid == 3001:
            state["ext_alive"] = False

    monkeypatch.setattr(engine, "stop", fake_stop)
    monkeypatch.setattr(gpu.os, "kill", fake_kill)
    monkeypatch.setattr(gpu, "_wait_pids_exit", lambda pids, timeout_s: set())

    res = gpu.clear_vram(scope="all")
    assert res["ok"] is True
    assert res["stopped_studio"] is True
    assert stopped_called == [True]
    assert res["freed_memory_mib"] == 20192


def test_clear_vram_reports_permission_error_gracefully(monkeypatch):
    monkeypatch.setattr(gpu, "snapshot", lambda: _fake_snapshot(True, False))
    monkeypatch.setattr(engine, "owned_pids", lambda: set())
    monkeypatch.setattr(creative_services, "owned_pids", lambda: set())
    monkeypatch.setattr(gpu, "_can_signal_directly", lambda pid: False)
    monkeypatch.setattr(gpu, "_helper_clear_supported", lambda: False)
    monkeypatch.setattr(gpu.time, "sleep", lambda _s: None)

    def raise_perm(_pid, _sig):
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(gpu.os, "kill", raise_perm)

    res = gpu.clear_vram(scope="external")
    assert res["ok"] is False
    assert len(res["failed"]) == 1
    assert res["failed"][0]["pid"] == 3001
    assert "sudo kill -9 3001" in res["failed"][0]["reason"]


def test_gpu_helper_clear_vram_only_kills_active_non_protected_compute_pids(monkeypatch):
    mod = _load_gpu_helper()
    uuid = "GPU-11111111-1111-1111-1111-111111111111"
    monkeypatch.setattr(
        mod,
        "smi",
        lambda *args: f"4001, {uuid}, /usr/bin/python3\n999, {uuid}, /usr/lib/xorg/Xorg\n",
    )
    killed = []

    def fake_kill(pid, sig):
        if sig == 0:
            raise ProcessLookupError()
        killed.append((pid, sig))

    monkeypatch.setattr(mod.os, "kill", fake_kill)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)

    out = mod.clear_vram([uuid], [4001, 999, 77777])
    assert out["terminated"] == [4001]
    assert killed == [(4001, signal.SIGTERM)]
    assert any(item["pid"] == 999 for item in out["failed"])
    # Non-GPU PID 77777 is ignored completely
    assert all(item["pid"] != 77777 for item in out["failed"])


def test_request_cancel_immediately_cancels_queued_download_without_pid(monkeypatch, tmp_path):
    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    config.initialize_paths()
    db.put(
        "jobs",
        "dl-queued-1",
        {
            "id": "dl-queued-1",
            "kind": "download_model",
            "state": "queued",
            "stage": "queued",
            "cancel_requested": False,
        },
    )
    jobs.request_cancel("dl-queued-1")
    rec = db.get("jobs", "dl-queued-1")
    assert rec["state"] == "cancelled"
    assert rec["cancel_requested"] is True
    assert rec["finished_at"] is not None


def test_system_live_returns_cpu_memory_and_disk(monkeypatch, tmp_path):
    from onecat import telemetry

    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    config.initialize_paths()
    data = telemetry.system_live()
    assert data["cpu"]["logical_cores"] >= 1
    assert isinstance(data["cpu"]["percent"], float)
    assert data["memory"]["total_bytes"] > 0
    assert 0.0 <= data["memory"]["percent"] <= 100.0
    assert len(data["disk"]["volumes"]) >= 1
    assert data["disk"]["volumes"][0]["total_bytes"] > 0
