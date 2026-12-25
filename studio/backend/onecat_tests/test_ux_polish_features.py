# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
from __future__ import annotations

import json
import os
import stat
import sys
import time
import types
from pathlib import Path
from unittest import mock

import pytest

from onecat import db, gpu, ssh_assist
from onecat.creative import assets, runs


def test_delete_failed_and_completed_creative_runs(tmp_path):

    # Create a failed run with no assets -> should delete cleanly.
    failed_id = "run-failed-1"
    db.put(
        "creative_runs",
        failed_id,
        {
            "id": failed_id,
            "project_id": "proj-1",
            "node_id": "node-1",
            "service_id": "svc-1",
            "state": "failed",
            "stage": "failed",
            "error": "Not enough free space",
            "created_at": 100.0,
            "snapshot": {
                "workflow": {"id": "h3-reference"},
                "service": {"id": "svc-1", "name": "MiniMax-H3", "kind": "h3-local"},
                "prompt": "rainy night",
                "parameters": {"width": 960, "height": 544, "num_frames": 124, "seed": 42},
                "references": [],
                "node": {"x": 0, "y": 0},
            },
            "assets": [],
        },
    )
    res = runs.delete_run(failed_id)
    assert res == {"ok": True, "id": failed_id}
    assert db.get("creative_runs", failed_id) is None

    # Create an active run -> must refuse deletion.
    running_id = "run-active-1"
    db.put(
        "creative_runs",
        running_id,
        {
            "id": running_id,
            "project_id": "proj-1",
            "node_id": "node-2",
            "service_id": "svc-1",
            "state": "running",
            "stage": "denoising",
            "created_at": time.time(),
            "snapshot": {},
            "assets": [],
        },
    )
    with pytest.raises(ValueError, match="Cancel or finish"):
        runs.delete_run(running_id)

    # Create a completed run with 2 assets: one unreferenced (deleted) and one used by a canvas (kept).
    assets.root().mkdir(parents=True, exist_ok=True)
    f_orphan = assets.root() / "orphan.png"
    f_thumb = assets.root() / "orphan.jpg"
    f_shared = assets.root() / "shared.png"
    f_orphan.write_bytes(b"pngdata")
    f_thumb.write_bytes(b"jpgdata")
    f_shared.write_bytes(b"sharedpng")

    db.put(
        "creative_assets",
        "asset-orphan",
        {"id": "asset-orphan", "filename": "orphan.png", "thumbnail": "orphan.jpg", "kind": "image", "mime": "image/png", "name": "a.png"},
    )
    db.put(
        "creative_assets",
        "asset-shared",
        {"id": "asset-shared", "filename": "shared.png", "kind": "image", "mime": "image/png", "name": "b.png"},
    )
    db.put(
        "canvases",
        "canvas-1",
        {"id": "canvas-1", "title": "t", "nodes": [{"id": "n1", "asset_id": "asset-shared"}]},
    )
    done_id = "run-done-1"
    db.put(
        "creative_runs",
        done_id,
        {
            "id": done_id,
            "project_id": "proj-1",
            "node_id": "node-3",
            "service_id": "svc-1",
            "state": "completed",
            "stage": "completed",
            "created_at": 300.0,
            "snapshot": {},
            "assets": ["asset-orphan", "asset-shared"],
        },
    )
    runs.delete_run(done_id)
    assert db.get("creative_runs", done_id) is None
    assert db.get("creative_assets", "asset-orphan") is None
    assert not f_orphan.exists()
    assert not f_thumb.exists()
    assert db.get("creative_assets", "asset-shared") is not None
    assert f_shared.exists()


class _FakeFieldVal:
    def __init__(self, nvml_return: int, value_type: int, ull: int):
        self.nvmlReturn = nvml_return
        self.valueType = value_type
        self.value = types.SimpleNamespace(ullVal=ull, uiVal=ull, ulVal=ull, sllVal=ull, dVal=float(ull))


def _make_fake_nvml(*, nvlink_mesh: bool):
    class NVMLError(Exception):
        pass

    nv = types.ModuleType("pynvml")
    nv.NVMLError = NVMLError
    nv.NVML_NVLINK_MAX_LINKS = 6
    nv.NVML_FEATURE_ENABLED = 1
    nv.NVML_NVLINK_DEVICE_TYPE_GPU = 0
    nv.NVML_NVLINK_DEVICE_TYPE_SWITCH = 2
    nv.NVML_VALUE_TYPE_DOUBLE = 0
    nv.NVML_VALUE_TYPE_UNSIGNED_INT = 1
    nv.NVML_VALUE_TYPE_UNSIGNED_LONG = 2
    nv.NVML_VALUE_TYPE_UNSIGNED_LONG_LONG = 3
    nv.NVML_VALUE_TYPE_SIGNED_LONG_LONG = 4
    nv.NVML_FI_DEV_NVLINK_THROUGHPUT_DATA_TX = 138
    nv.NVML_FI_DEV_NVLINK_THROUGHPUT_DATA_RX = 139
    nv.NVML_FI_DEV_NVLINK_THROUGHPUT_RAW_TX = 140
    nv.NVML_FI_DEV_NVLINK_THROUGHPUT_RAW_RX = 141
    nv.NVML_FI_DEV_NVLINK_SPEED_MBPS_COMMON = 91

    buses = [f"00000000:{i + 1:02x}:00.0".encode() for i in range(4)]
    # Full 4-GPU V100 mesh: each GPU has 2 links to each of the 3 peer GPUs (6 links total).
    peers = {
        0: [1, 1, 2, 2, 3, 3],
        1: [0, 0, 2, 2, 3, 3],
        2: [0, 0, 1, 1, 3, 3],
        3: [0, 0, 1, 1, 2, 2],
    }
    counters = {"step": 0}

    nv.nvmlInit = lambda: None
    nv.nvmlShutdown = lambda: None
    nv.nvmlDeviceGetCount = lambda: 4
    nv.nvmlDeviceGetHandleByIndex = lambda idx: idx
    nv.nvmlDeviceGetPciInfo = lambda idx: types.SimpleNamespace(busId=buses[idx])
    nv.nvmlDeviceGetUUID = lambda idx: f"GPU-00000000-0000-0000-0000-00000000000{idx}".encode()
    nv.nvmlDeviceGetName = lambda idx: b"Tesla V100-SXM2-32GB" if nvlink_mesh else b"NVIDIA RTX 4090"

    def get_state(idx, link):
        if not nvlink_mesh:
            raise NVMLError("Not Supported")
        return 1 if link < 6 else 0

    nv.nvmlDeviceGetNvLinkState = get_state
    nv.nvmlDeviceGetNvLinkVersion = lambda idx, link: 2  # NVLink 2.0
    nv.nvmlDeviceGetNvLinkRemotePciInfo = lambda idx, link: types.SimpleNamespace(
        busId=buses[peers[idx][link]]
    )
    nv.nvmlDeviceGetNvLinkRemoteDeviceType = lambda idx, link: 0

    def get_field_values(idx, specs):
        step = counters["step"]
        out = []
        for field_id, scope_id in specs:
            if field_id == nv.NVML_FI_DEV_NVLINK_SPEED_MBPS_COMMON:
                out.append(_FakeFieldVal(0, nv.NVML_VALUE_TYPE_UNSIGNED_INT, 25000))
            elif field_id == nv.NVML_FI_DEV_NVLINK_THROUGHPUT_DATA_TX:
                # Increase by 1,000,000 KiB (~1.024 GB) per step on each lane
                out.append(_FakeFieldVal(0, nv.NVML_VALUE_TYPE_UNSIGNED_LONG_LONG, step * 1_000_000))
            elif field_id == nv.NVML_FI_DEV_NVLINK_THROUGHPUT_DATA_RX:
                out.append(_FakeFieldVal(0, nv.NVML_VALUE_TYPE_UNSIGNED_LONG_LONG, step * 500_000))
            else:
                out.append(_FakeFieldVal(1, nv.NVML_VALUE_TYPE_UNSIGNED_LONG_LONG, 0))
        return out

    nv.nvmlDeviceGetFieldValues = get_field_values
    return nv, counters


def test_nvlink_snapshot_pcie_unavailable(monkeypatch):
    fake_nv, _ = _make_fake_nvml(nvlink_mesh=False)
    monkeypatch.setitem(sys.modules, "pynvml", fake_nv)
    gpu._nvlink_prev.clear()
    snap = gpu.nvlink_snapshot()
    assert snap["available"] is False
    assert snap["reason"] == "pcie_only"
    assert len(snap["gpus"]) == 4
    assert snap["pairs"] == []


def test_nvlink_snapshot_v100_mesh_rates(monkeypatch):
    fake_nv, counters = _make_fake_nvml(nvlink_mesh=True)
    monkeypatch.setitem(sys.modules, "pynvml", fake_nv)
    gpu._reset_nvlink_state()

    t_now = [1000.0]
    monkeypatch.setattr(gpu.time, "monotonic", lambda: t_now[0])

    # First sample establishes baseline counters.
    first = gpu.nvlink_snapshot()
    assert first["available"] is True
    assert first["telemetry_mode"] == "hardware_nvml"
    assert first["topology_kind"] == "mesh"
    assert first["link_version"] == "2.0"
    assert first["per_lane_gbps"] == 25.0
    assert len(first["pairs"]) == 6
    assert first["total_lanes"] == 12
    assert first["max_aggregate_gbps"] == 600.0  # 6 pairs * 2 lanes * 50 GB/s bidir

    # Second sample 1.0s later: each lane sent 1,000,000 KiB (~1.024 GB/s) and received 500,000 KiB (~0.512 GB/s).
    counters["step"] = 1
    t_now[0] = 1001.0
    second = gpu.nvlink_snapshot()
    assert second["available"] is True
    assert second["telemetry_mode"] == "hardware_nvml"
    pair01 = next(p for p in second["pairs"] if p["id"] == "0-1")
    assert pair01["lane_count"] == 2
    assert abs(pair01["tx_gbps"] - 2.048) < 0.01
    assert abs(pair01["rx_gbps"] - 1.024) < 0.01
    assert abs(pair01["total_gbps"] - 3.072) < 0.02
    assert len(pair01["lanes"]) == 2
    assert second["session_bytes"] > 0
    assert second["peak_gbps"] >= second["total_gbps"]
    assert len(second["history"]) >= 1


def test_nvlink_snapshot_engine_live_fallback_on_v100_r580(monkeypatch):
    """When NVML throughput counters return Not Supported (e.g. V100 R580), fuse 1CatRT /v1/nvlink."""
    fake_nv, _ = _make_fake_nvml(nvlink_mesh=True)

    # Simulate V100 R580: DATA_TX/RX & RAW_TX/RX return ret=3 (Not Supported), while speed/remote work.
    def r580_field_values(idx, specs):
        out = []
        for field_id, scope_id in specs:
            if field_id == fake_nv.NVML_FI_DEV_NVLINK_SPEED_MBPS_COMMON:
                out.append(_FakeFieldVal(0, fake_nv.NVML_VALUE_TYPE_UNSIGNED_INT, 25781))
            elif field_id == getattr(fake_nv, "NVML_FI_DEV_NVLINK_REMOTE_NVLINK_ID", 150):
                out.append(_FakeFieldVal(0, fake_nv.NVML_VALUE_TYPE_UNSIGNED_INT, (scope_id + 1) % 6))
            else:
                out.append(_FakeFieldVal(3, fake_nv.NVML_VALUE_TYPE_UNSIGNED_LONG_LONG, 0))
        return out

    fake_nv.nvmlDeviceGetFieldValues = r580_field_values
    monkeypatch.setitem(sys.modules, "pynvml", fake_nv)
    gpu._reset_nvlink_state()

    fake_engine_data = {
        "directed_gbps": {(0, 1): 12.5, (1, 0): 11.5, (2, 3): 9.0, (3, 2): 9.0},
        "directed_cum_bytes": {(0, 1): 50_000_000_000, (1, 0): 48_000_000_000},
        "ops_per_sec": 640.0,
        "ops_total": 12000,
        "total_bytes": 98_000_000_000,
        "source": "MiniMax-H3-Video · INT8",
    }
    monkeypatch.setattr(gpu, "_poll_engine_nvlink", lambda uuid_to_idx, now_mono: fake_engine_data)
    snap = gpu.nvlink_snapshot()
    assert snap["available"] is True
    assert snap["telemetry_mode"] == "engine_live"
    assert snap["telemetry_source"] == "MiniMax-H3-Video · INT8"
    assert snap["hardware_counters_supported"] is False
    assert snap["ops_per_sec"] == 640.0
    assert snap["session_bytes"] == 98_000_000_000
    pair01 = next(p for p in snap["pairs"] if p["id"] == "0-1")
    assert pair01["tx_gbps"] == 12.5
    assert pair01["rx_gbps"] == 11.5
    assert pair01["total_gbps"] == 24.0
    assert pair01["cumulative_bytes"] == 98_000_000_000


def test_ssh_assist_lifecycle_and_security(tmp_path, monkeypatch):
    monkeypatch.delenv("ONECAT_SSH_ASSIST_KEY", raising=False)

    # Reset module state cleanly.
    ssh_assist.stop()
    idle = ssh_assist.status()
    assert idle["active"] is False
    assert idle["server"] == "45.192.107.73:8687"

    # Missing access key raises clean ValueError.
    with pytest.raises(ValueError, match="接入密钥"):
        ssh_assist.start(sudo_password="secret", access_key="")

    # Create a tiny fake tunnel-find script that prints a public relay line and sleeps.
    fake_bin = tmp_path / "state" / "bin" / "tunnel-find"
    fake_bin.parent.mkdir(parents=True, exist_ok=True)
    fake_bin.write_text(
        "#!/bin/sh\n"
        "echo 'connecting token=top-secret-key-999'\n"
        "echo 'tunnel ready public=45.192.107.73:38123'\n"
        "sleep 30\n",
        encoding="utf-8",
    )
    os.chmod(fake_bin, 0o755)

    with (
        mock.patch.object(ssh_assist, "_run_elevated_check_and_start_ssh", return_value=(True, "ubuntu")),
        mock.patch.object(ssh_assist, "_local_ssh_listening", return_value=True),
    ):
        st = ssh_assist.start(
            sudo_password="my-sudo-password",
            access_key="top-secret-key-999",
            node_name="dev-node-01",
            duration_hours=4,
        )
        assert st["active"] is True
        assert st["state"] == "connected"
        assert st["public_addr"] == "45.192.107.73:38123"
        assert st["ssh_command"] == "ssh -p 38123 ubuntu@45.192.107.73"
        assert st["node_name"] == "dev-node-01"
        # Token must be scrubbed from logs!
        assert all("top-secret-key-999" not in line for line in st["logs"])

        cfg_path = ssh_assist._config_path()
        assert cfg_path.is_file()
        assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert cfg["server_addr"] == "45.192.107.73:8687"
        assert cfg["tls_cert_sha256"] == ssh_assist.TUNNEL_TLS_PIN
        assert cfg["presets"][0]["local_addr"] == "127.0.0.1:22"

        stopped = ssh_assist.stop()
        assert stopped["active"] is False
        assert stopped["state"] == "idle"
        assert not cfg_path.exists()


def test_redhatai_qwen38_27b_nvfp4_catalog_and_vram():
    from onecat import catalog, sm70_profiles, vram

    entry = catalog.entry("RedHatAI/Qwen3.8-27B-NVFP4")
    assert entry is not None
    assert entry["repo_id"] == "RedHatAI/Qwen3.8-27B-NVFP4"
    assert entry["family"] == "Qwen3.8"
    assert entry["architecture"] == "Qwen3_5ForConditionalGeneration"
    assert entry["quantization"] == "NVFP4 / FP8"
    assert entry["vision"] is True
    assert entry["draft_repo_id"] == "incoai/Qwen3.8-27B-DFlash2"
    assert "dflash" in entry["accelerators"] and "mtp" in entry["accelerators"]
    assert len(entry["files"]) == 17
    assert sum(f["bytes"] for f in entry["files"]) == 24711628555
    assert all(len(f["sha256"]) == 64 for f in entry["files"])

    support = [s for s in catalog.directory()["support"] if s["id"] == "RedHatAI/Qwen3.8-27B-NVFP4"]
    assert len(support) == 1
    assert "RedHatAI/Qwen3.8-27B-NVFP4" in sm70_profiles.MODEL_IDS
    assert "RedHatAI/Qwen3.8-27B-NVFP4" in vram._CATALOG_KV_SPECS

    fake_gpus = [
        {"index": i, "uuid": f"GPU-00000000-0000-0000-0000-00000000000{i}", "name": "Tesla V100-SXM2-32GB", "memory_total_mib": 32768, "memory_used_mib": 0, "processes": []}
        for i in range(4)
    ]
    est = vram.estimate_vram(
        catalog_id="RedHatAI/Qwen3.8-27B-NVFP4",
        weight_bytes=24711628555,
        devices=fake_gpus,
        tensor_parallel_size=4,
        max_model_len=262144,
        kv_cache_dtype="fp8_e4m3",
    )
    assert est["spec_source"] == "catalog"
    assert est["status"] in {"ok", "tight"}

