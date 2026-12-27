# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Comprehensive tests for 0.8.0 multi-instance serving, scoped maintenance,
VRAM/RAM multi-instance accounting, legacy systemd_user cleanup, and agent multi-model."""

from __future__ import annotations

import os
import subprocess
import time
from types import SimpleNamespace

import psutil
import pytest
from fastapi import HTTPException

from onecat import db, engine, model_switch, proxy, vram
from onecat.agent import tasks as agent_tasks
from onecat.jobs import Job


def _make_profile(
    pid: str,
    model_dir,
    served: str,
    gpu_uuids: list[str],
    *,
    tool_calling: bool = True,
    max_model_len: int = 32768,
) -> dict:
    return {
        "id": pid,
        "name": f"Profile {served}",
        "model_path": str(model_dir),
        "runtime_id": "rt-1",
        "served_model_name": served,
        "gpu_uuids": gpu_uuids,
        "tensor_parallel_size": len(gpu_uuids),
        "dtype": "half",
        "quantization": None,
        "kv_cache_dtype": "auto",
        "max_model_len": max_model_len,
        "max_num_batched_tokens": 4096,
        "max_num_seqs": 4,
        "gpu_memory_utilization": 0.85,
        "attention_backend": None,
        "enforce_eager": False,
        "enable_prefix_caching": True,
        "speculative_config": None,
        "extra_args": [],
        "default_sampling": {},
        "hardware_profile": None,
        "source": "custom",
        "tool_calling": tool_calling,
        "tool_parser": "hermes" if tool_calling else None,
        "vision_enabled": False,
    }


def _seed_instance(
    instance_id: str,
    profile: dict,
    port: int,
    *,
    state: str = "ready",
    pid: int | None = None,
    created: float | None = None,
) -> dict:
    cur_pid = pid if pid is not None else os.getpid()
    cur_created = created if created is not None else psutil.Process(cur_pid).create_time()
    rec = {
        "instance_id": instance_id,
        "launch_id": instance_id,
        "job_id": instance_id,
        "state": state,
        "phase": "ready" if state == "ready" else state,
        "pid": cur_pid,
        "process_created": cur_created,
        "supervisor": "process_group",
        "port": port,
        "api_key": f"secret-{instance_id}",
        "profile_id": profile["id"],
        "profile": profile,
        "started_at": time.time() - 30,
        "ready_at": time.time() - 10 if state == "ready" else None,
        "last_request_at": time.time(),
        "runtime_id": profile["runtime_id"],
        "log_file": f"engine-{instance_id}.log",
    }
    db.put("profiles", profile["id"], profile)
    db.put("engine_instances", instance_id, rec)
    engine.sync_primary_active()
    return rec


def test_dual_instance_routing_and_v1_models(client, tmp_path):
    """4-GPU (2+2) and 8-GPU (4+4) dual-run: /v1/models lists both and proxy routes by model."""
    m1 = tmp_path / "model-a"
    m2 = tmp_path / "model-b"
    m1.mkdir()
    m2.mkdir()
    (m1 / "config.json").write_text('{"model_type": "qwen3"}')
    (m2 / "config.json").write_text('{"model_type": "qwen3"}')

    p1 = _make_profile("prof-a", m1, "qwen4-35b-a3b", ["GPU-0", "GPU-1"])
    p2 = _make_profile("prof-b", m2, "qwen3.8-27b", ["GPU-2", "GPU-3"])
    _seed_instance("inst-a", p1, 18001)
    _seed_instance("inst-b", p2, 18002)

    st = client.get("/api/inference/status").json()
    assert st["ready_count"] == 2
    assert len(st["instances"]) == 2
    assert set(st["occupied_gpus"].keys()) == {"GPU-0", "GPU-1", "GPU-2", "GPU-3"}
    assert st["occupied_gpus"]["GPU-0"]["served_model_name"] == "qwen4-35b-a3b"
    assert st["occupied_gpus"]["GPU-2"]["served_model_name"] == "qwen3.8-27b"

    # Proxy routes each model to its exact backend port & api_key
    base_a, headers_a, state_a = proxy.connection(model="qwen4-35b-a3b")
    base_b, headers_b, state_b = proxy.connection(model="qwen3.8-27b")
    assert base_a == "http://127.0.0.1:18001"
    assert headers_a["Authorization"] == "Bearer secret-inst-a"
    assert state_a["instance_id"] == "inst-a"
    assert base_b == "http://127.0.0.1:18002"
    assert headers_b["Authorization"] == "Bearer secret-inst-b"
    assert state_b["instance_id"] == "inst-b"

    # Unknown model returns 404 listing both active models
    with pytest.raises(HTTPException) as exc:
        proxy.connection(model="nonexistent-model")
    assert exc.value.status_code == 404
    assert "qwen4-35b-a3b" in exc.value.detail
    assert "qwen3.8-27b" in exc.value.detail

    # /v1/models lists both models
    key = client.post("/api/keys", json={"name": "dual-test"}).json()["key"]
    models_resp = client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
    assert models_resp.status_code == 200
    ids = {item["id"] for item in models_resp.json()["data"]}
    assert ids == {"qwen4-35b-a3b", "qwen3.8-27b"}


def test_scoped_maintenance_does_not_block_disjoint_instance(tmp_path):
    """While Model B is loading or stopping on GPU 2-3, Model A on GPU 0-1 keeps serving."""
    m1 = tmp_path / "m1"
    m2 = tmp_path / "m2"
    m1.mkdir()
    m2.mkdir()
    p1 = _make_profile("p1", m1, "model-a", ["GPU-0", "GPU-1"])
    p2 = _make_profile("p2", m2, "model-b", ["GPU-2", "GPU-3"])
    _seed_instance("inst-a", p1, 18011)
    _seed_instance("inst-b", p2, 18012)

    # Scoped maintenance affecting only inst-b / GPU-2,GPU-3
    db.put(
        "engine",
        "maintenance",
        {
            "job_id": "job-stop-b",
            "kind": "stop_model",
            "gpu_uuids": ["GPU-2", "GPU-3"],
            "instance_ids": ["inst-b"],
            "global": False,
        },
    )

    # Model A is unaffected and accepts new requests!
    base_a, _, state_a = proxy.connection(model="model-a")
    assert base_a == "http://127.0.0.1:18011"
    req_id, _ = proxy.begin(
        "model-a",
        "api",
        18011,
        expected_instance=proxy.instance_identity(state_a),
        instance_id="inst-a",
    )
    assert req_id

    # Model B IS blocked by its scoped maintenance
    with pytest.raises(HTTPException) as exc:
        proxy.connection(model="model-b")
    assert exc.value.status_code == 503


def test_agent_on_instance_a_does_not_block_disjoint_dual_launch_on_gpu_2_3(client, tmp_path):
    """An active Agent task pinned to Model A (GPU 0-1) allows launching Model B on free GPUs (GPU 2-3),
    while still blocking any overlapping launch on GPU 0-1."""
    m1 = tmp_path / "m1"
    m2 = tmp_path / "m2"
    m1.mkdir()
    m2.mkdir()
    p1 = _make_profile("p1", m1, "model-a", ["GPU-0", "GPU-1"])
    p2 = _make_profile("p2", m2, "model-b", ["GPU-2", "GPU-3"])
    p_overlap = _make_profile("p-overlap", m2, "model-c", ["GPU-1", "GPU-2"])
    _seed_instance("inst-a", p1, 18021)
    db.put("profiles", "p2", p2)
    db.put("profiles", "p-overlap", p_overlap)

    # Pin an active Agent task to inst-a
    db.put(
        "agent_tasks",
        "task-a",
        {
            "id": "task-a",
            "state": "running",
            "settled": False,
            "engine_instance": "inst-a",
            "model": "model-a",
        },
    )

    # Overlapping GPU launch (GPU-1 overlaps inst-a) MUST be blocked (409)
    with pytest.raises(HTTPException) as exc:
        model_switch.schedule("start_model", {"profile_id": "p-overlap"})
    assert exc.value.status_code == 409

    # Disjoint GPU launch (GPU-2, GPU-3) MUST be allowed!
    affected, is_global = model_switch.affected_instance_ids("start_model", {"profile_id": "p2"})
    assert affected == []
    assert is_global is False
    model_switch.require_agent_idle(instance_ids=affected)  # must not raise

    # Agent status lists both models when ready
    _seed_instance("inst-b", p2, 18022)
    agent_status = client.get("/api/agent/status").json()
    names = {m["name"] for m in agent_status["models"]}
    assert names == {"model-a", "model-b"}
    assert agent_tasks.model_state(model="model-b")["port"] == 18022


def test_stop_single_instance_keeps_peer_alive_and_updates_primary(tmp_path):
    """Stopping instance A removes only A and promotes remaining instance B to engine/active."""
    m1 = tmp_path / "m1"
    m2 = tmp_path / "m2"
    m1.mkdir()
    m2.mkdir()
    p1 = _make_profile("p1", m1, "model-a", ["GPU-0", "GPU-1"])
    p2 = _make_profile("p2", m2, "model-b", ["GPU-2", "GPU-3"])
    # Give inst-a a dead PID so stop doesn't signal our own pytest process!
    _seed_instance("inst-a", p1, 18031, pid=99999991, created=1.0)
    _seed_instance("inst-b", p2, 18032)

    db.put("jobs", "job-stop-a", {"id": "job-stop-a", "kind": "stop_model", "state": "running", "stage": "stopping", "payload": {"instance_id": "inst-a"}})
    job = Job("job-stop-a")
    engine.stop(job, force=True, instance_id="inst-a")

    remaining = engine.list_instances()
    assert len(remaining) == 1
    assert remaining[0]["instance_id"] == "inst-b"
    assert engine.private_state()["instance_id"] == "inst-b"
    assert engine.private_state()["state"] == "ready"


def test_legacy_systemd_user_dead_pid_bus_error_is_ignored(tmp_path, monkeypatch):
    """0.5.2 -> 0.8.0 migration: dead systemd_user record with unavailable D-Bus must not block stop/start."""
    m1 = tmp_path / "m1"
    m1.mkdir()
    p1 = _make_profile("p1", m1, "legacy-model", ["GPU-0"])
    legacy = {
        "instance_id": "legacy-1",
        "launch_id": "legacy-1",
        "state": "ready",
        "pid": 99999992,
        "process_created": 1.0,
        "supervisor": "systemd_user",
        "systemd_unit": "onecat-studio-engine-legacy.service",
        "port": 18041,
        "profile_id": "p1",
        "profile": p1,
    }
    db.put("engine", "active", legacy)
    db.put("jobs", "job-stop-legacy", {"id": "job-stop-legacy", "kind": "stop_model", "state": "running", "stage": "stopping", "payload": {"force": True}})

    def fake_run(cmd, *args, **kwargs):
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout=b"",
            stderr=b"Failed to connect to bus: No medium found\n",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    job = Job("job-stop-legacy")
    # Must clean up cleanly without raising RuntimeError
    engine.stop(job, force=True)
    assert engine.private_state()["state"] == "stopped"


def test_vram_flash_next_nvfp4_layer_count_and_8gpu_dual_split():
    """Verify Qwen3.8-Flash-Next-NVFP4 uses 12 full-attn layers (not 16) and fits 256K at 0.89 util on 4x32GB."""
    assert vram._CATALOG_KV_SPECS["RadixArk/Qwen3.8-Flash-Next-NVFP4"] == (12, 36, 2, 256, 0.0)
    gpus_4x32 = [
        {"index": i, "uuid": f"GPU-{i}", "name": "Tesla V100-SXM2-32GB", "memory_total_mib": 32768, "memory_used_mib": 0, "processes": []}
        for i in range(4)
    ]
    est = vram.estimate_vram(
        catalog_id="RadixArk/Qwen3.8-Flash-Next-NVFP4",
        weight_bytes=int(131.5 * (1024**3)),
        devices=gpus_4x32,
        gpu_uuids=[g["uuid"] for g in gpus_4x32],
        tensor_parallel_size=4,
        max_model_len=262144,
        max_num_seqs=4,
        kv_cache_dtype="int8_per_token_head",
        gpu_memory_utilization=0.89,
    )
    assert est["status"] in {"ok", "tight"}, est
    assert est["estimated_max_kv_tokens"] >= 262144

    # 8-GPU split simulation (4+4): overlapping check recognizes disjoint halves
    gpus_8x32 = [
        {"index": i, "uuid": f"GPU-8-{i}", "name": "Tesla V100-SXM2-32GB", "memory_total_mib": 32768, "memory_used_mib": 0, "processes": []}
        for i in range(8)
    ]
    p_bank0 = _make_profile("bank0", "/tmp", "qwen4-bank0", [g["uuid"] for g in gpus_8x32[:4]])
    _seed_instance("inst-bank0", p_bank0, 18051)
    # Disjoint bank1 has zero overlapping instances
    assert engine.overlapping_instances([g["uuid"] for g in gpus_8x32[4:]]) == []
    # Bank0 overlaps inst-bank0
    assert len(engine.overlapping_instances([g["uuid"] for g in gpus_8x32[:4]])) == 1


def test_public_instance_view_preserves_launched_profile_for_diff():
    """Runtime-resolved profile telemetry (e.g. dflash -> dflash2 + dynamic) must keep launched_profile visible."""
    saved = {
        "id": "p-qwen4",
        "name": "Qwen4-35B-A3B",
        "speculative_config": {"method": "dflash", "model": "/models/draft"},
    }
    resolved = {
        **saved,
        "speculative_config": {"method": "dflash2", "dynamic": True, "model": "/models/draft"},
    }
    raw = {
        "instance_id": "inst-q4",
        "state": "ready",
        "pid": 1234,
        "api_key": "secret-should-hide",
        "profile_id": "p-qwen4",
        "profile": resolved,
        "launched_profile": saved,
        "started_at": 100.0,
        "ready_at": 120.0,
    }
    view = engine._public_instance_view(raw, None, {"completed", "failed", "cancelled"})
    assert "api_key" not in view
    assert view["profile"]["speculative_config"]["method"] == "dflash2"
    assert view["launched_profile"]["speculative_config"]["method"] == "dflash"
    assert "dynamic" not in view["launched_profile"]["speculative_config"]



def test_agent_pasted_image_attachment_upload(client):
    """Pasting an image in Agent uploads to .onecat-attachments/ inside the project workspace."""
    created = client.post("/api/agent/projects", json={"name": "Paste Test"})
    assert created.status_code == 200, created.text
    pid = created.json()["id"]
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    upload = client.post(
        f"/api/agent/projects/{pid}/files?path=.onecat-attachments/paste-1.png",
        files={"file": ("paste-1.png", png_bytes, "image/png")},
    )
    assert upload.status_code == 200, upload.text
    assert upload.json()["path"] == ".onecat-attachments/paste-1.png"
    assert upload.json()["bytes"] == len(png_bytes)

    raw = client.get(f"/api/agent/projects/{pid}/file/raw?path=.onecat-attachments/paste-1.png")
    assert raw.status_code == 200
    assert raw.headers["content-type"] == "image/png"
    assert raw.headers["x-content-type-options"] == "nosniff"
    assert raw.content == png_bytes

    # Even if workspace .onecat-attachments/ is later cleared by the user or agent,
    # the durable mirror still serves historical chat thumbnails cleanly.
    from onecat.agent import projects as agent_projects

    ws_file = agent_projects.root(pid) / ".onecat-attachments/paste-1.png"
    ws_file.unlink()
    raw_after_clean = client.get(f"/api/agent/projects/{pid}/file/raw?path=.onecat-attachments/paste-1.png")
    assert raw_after_clean.status_code == 200
    assert raw_after_clean.content == png_bytes

    # SVG must never be served inline as image/svg+xml
    svg_upload = client.post(
        f"/api/agent/projects/{pid}/files?path=.onecat-attachments/test.svg",
        files={"file": ("test.svg", b"<svg></svg>", "image/svg+xml")},
    )
    assert svg_upload.status_code == 200
    svg_raw = client.get(f"/api/agent/projects/{pid}/file/raw?path=.onecat-attachments/test.svg")
    assert svg_raw.status_code == 200
    assert svg_raw.headers["content-type"] == "application/octet-stream"

    # Prompt formatting keeps user display text clean while instructing model to read_image
    from onecat.agent.tasks import _format_attachment_prompt

    display, clean_att, model_prompt = _format_attachment_prompt(
        "报错了啊", [".onecat-attachments/paste-1.png"]
    )
    assert display == "报错了啊"
    assert clean_att == [".onecat-attachments/paste-1.png"]
    assert "read_image" not in display
    assert "read_image" in model_prompt
    assert ".onecat-attachments/paste-1.png" in model_prompt
    with pytest.raises(ValueError):
        _format_attachment_prompt("bad", ["../escape.png"])

