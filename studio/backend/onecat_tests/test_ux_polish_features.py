# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import time
import types
from pathlib import Path
from unittest import mock

import pytest

from onecat import db, gpu, gpu_setup, models, ssh_assist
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

    # Create a completed run with 3 assets: unreferenced (deleted), used by a canvas (kept),
    # and referenced by a non-expired creative_preparations record (kept).
    assets.root().mkdir(parents=True, exist_ok=True)
    f_orphan = assets.root() / "orphan.png"
    f_thumb = assets.root() / "orphan.jpg"
    f_shared = assets.root() / "shared.png"
    f_prep = assets.root() / "prep.png"
    f_orphan.write_bytes(b"pngdata")
    f_thumb.write_bytes(b"jpgdata")
    f_shared.write_bytes(b"sharedpng")
    f_prep.write_bytes(b"preppng")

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
        "creative_assets",
        "asset-prep",
        {"id": "asset-prep", "filename": "prep.png", "kind": "image", "mime": "image/png", "name": "c.png"},
    )
    db.put(
        "canvases",
        "canvas-1",
        {"id": "canvas-1", "title": "t", "nodes": [{"id": "n1", "asset_id": "asset-shared"}]},
    )
    db.put(
        "creative_preparations",
        "prep-1",
        {
            "id": "prep-1",
            "expires_at": time.time() + 300,
            "intent": {"references": [{"asset_id": "asset-prep", "role": "reference"}]},
        },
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
            "assets": ["asset-orphan", "asset-shared", "asset-prep"],
        },
    )
    runs.delete_run(done_id)
    assert db.get("creative_runs", done_id) is None
    assert db.get("creative_assets", "asset-orphan") is None
    assert not f_orphan.exists()
    assert not f_thumb.exists()
    assert db.get("creative_assets", "asset-shared") is not None
    assert f_shared.exists()
    assert db.get("creative_assets", "asset-prep") is not None
    assert f_prep.exists()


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
    nv.NVML_FI_DEV_NVLINK_SPEED_MBPS_COMMON = 90

    buses = [f"00000000:{i + 1:02x}:00.0".encode() for i in range(4)]
    # Full 4-GPU V100 mesh: each GPU has 2 links to each of the 3 peer GPUs (6 links total).
    peers = {
        0: [1, 1, 2, 2, 3, 3],
        1: [0, 0, 2, 2, 3, 3],
        2: [0, 0, 1, 1, 3, 3],
        3: [0, 0, 1, 1, 2, 2],
    }
    counters = {"step": 0, "max_batch": 0}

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
        counters["max_batch"] = max(counters["max_batch"], len(specs))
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
    assert pair01["cumulative_bytes"] > 0
    assert len(pair01["lanes"]) == 2
    assert counters["max_batch"] <= gpu._NVML_FIELD_BATCH_SIZE
    assert second["session_bytes"] > 0
    assert second["peak_gbps"] >= second["total_gbps"]
    assert len(second["history"]) >= 1


def test_nvlink_poll_engine_bearer_and_backoff(monkeypatch):
    from onecat import engine

    gpu._reset_nvlink_state()
    monkeypatch.setattr(
        engine,
        "running_instances",
        lambda: [
            {
                "state": "ready",
                "port": 18080,
                "pid": 42424,
                "api_key": "internal-secret-token",
                "profile": {"name": "Qwen4-35B", "gpu_uuids": ["GPU-0", "GPU-1"]},
            }
        ],
    )
    monkeypatch.setattr(engine, "private_state", lambda: {})
    seen_headers: list[dict[str, str]] = []
    call_count = {"n": 0}

    class _FakeResp:
        def __init__(self, status_code: int):
            self.status_code = status_code

        def json(self):
            return {}

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, headers=None):
            call_count["n"] += 1
            seen_headers.append(dict(headers or {}))
            return _FakeResp(401)

    import httpx

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    uuid_to_idx = {"GPU-0": 0, "GPU-1": 1}

    assert gpu._poll_engine_nvlink(uuid_to_idx, 1000.0) is None
    assert call_count["n"] == 1
    assert seen_headers[0].get("Authorization") == "Bearer internal-secret-token"

    # Within 120s backoff window, endpoint must not be hit again (zero 401 log spam).
    assert gpu._poll_engine_nvlink(uuid_to_idx, 1030.0) is None
    assert call_count["n"] == 1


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
    assert idle["server"] == "155.103.158.49:8687"

    # Missing access key raises clean ValueError.
    with pytest.raises(ValueError, match="接入密钥"):
        ssh_assist.start(sudo_password="secret", access_key="")

    # Create a tiny fake tunnel-find script that prints a public relay line and sleeps.
    fake_bin = tmp_path / "state" / "bin" / "tunnel-find"
    fake_bin.parent.mkdir(parents=True, exist_ok=True)
    fake_script = (
        "#!/bin/sh\n"
        "echo 'connecting token=top-secret-key-999'\n"
        "echo 'tunnel ready public=155.103.158.49:38123'\n"
        "sleep 30\n"
    ).encode("utf-8")
    fake_bin.write_bytes(fake_script)
    os.chmod(fake_bin, 0o755)
    fake_sha = hashlib.sha256(fake_script).hexdigest()
    asset = ssh_assist._asset_name()

    with (
        mock.patch.dict(ssh_assist.PINNED_SHA256, {asset: fake_sha}),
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
        assert st["public_addr"] == "155.103.158.49:38123"
        assert st["ssh_command"] == "ssh -p 38123 ubuntu@155.103.158.49"
        assert st["node_name"] == "dev-node-01"
        assert ssh_assist.is_active() is True
        # Token must be scrubbed from logs!
        assert all("top-secret-key-999" not in line for line in st["logs"])

        # Persisted metadata must never contain token or password.
        persisted = db.get("diagnostics", "ssh_assist")
        assert isinstance(persisted, dict)
        assert persisted["node_name"] == "dev-node-01"
        assert persisted["public_addr"] == "155.103.158.49:38123"
        assert "top-secret-key-999" not in json.dumps(persisted)
        assert "my-sudo-password" not in json.dumps(persisted)

        cfg_path = ssh_assist._config_path()
        assert cfg_path.is_file()
        assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert cfg["server_addr"] == "155.103.158.49:8687"
        assert cfg["tls_cert_sha256"] == ssh_assist.TUNNEL_TLS_PIN
        assert cfg["presets"][0]["local_addr"] == "127.0.0.1:22"

        stopped = ssh_assist.stop()
        assert stopped["active"] is False
        assert stopped["state"] == "idle"
        assert ssh_assist.is_active() is False
        assert not cfg_path.exists()
        assert db.get("diagnostics", "ssh_assist") is None

    # Non-sudo service user without explicit sudo_user must fail fast with a clear message.
    with (
        mock.patch.object(os, "geteuid", return_value=1000),
        mock.patch.object(gpu_setup, "_has_passwordless_sudo", return_value=False),
        mock.patch.object(gpu_setup, "_current_user_in_sudo", return_value=False),
        pytest.raises(ValueError, match="无 sudo 权限"),
    ):
        ssh_assist._run_elevated_check_and_start_ssh("pw", "")

    # Startup reconciliation must terminate an orphan process matching persisted metadata and delete leftover config.
    import psutil

    orphan = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        orphan_created = psutil.Process(orphan.pid).create_time()
        ssh_assist._config_path().parent.mkdir(parents=True, exist_ok=True)
        ssh_assist._config_path().write_text("{}", encoding="utf-8")
        db.put(
            "diagnostics",
            "ssh_assist",
            {"pid": orphan.pid, "process_created": orphan_created, "node_name": "orphan"},
        )
        ssh_assist.reconcile_on_startup()
        orphan.wait(timeout=5)
        assert orphan.poll() is not None
        assert not ssh_assist._config_path().exists()
        assert db.get("diagnostics", "ssh_assist") is None
    finally:
        if orphan.poll() is None:
            orphan.kill()
            orphan.wait(timeout=5)


def test_ssh_assist_rejects_unpinned_binary(tmp_path, monkeypatch):
    fake_bin = tmp_path / "state" / "bin" / "tunnel-find"
    fake_bin.parent.mkdir(parents=True, exist_ok=True)
    fake_bin.write_bytes(b"tampered-binary")
    os.chmod(fake_bin, 0o755)

    class _FakeStream:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            return None

        def iter_bytes(self, size):
            yield b"mitm-payload"

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def stream(self, method, url):
            return _FakeStream()

    import httpx

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    with pytest.raises(RuntimeError, match="SHA256"):
        ssh_assist._ensure_binary()


def test_redhatai_qwen38_27b_nvfp4_catalog_and_vram(tmp_path):
    from onecat import catalog, sm70_profiles, vram

    entry = catalog.entry("RedHatAI/Qwen3.8-27B-NVFP4")
    assert entry is not None
    assert entry["repo_id"] == "RedHatAI/Qwen3.8-27B-NVFP4"
    assert entry["family"] == "Qwen3.8"
    assert entry["architecture"] == "Qwen3_5ForConditionalGeneration"
    assert entry["quantization"] == "NVFP4 / FP8"
    assert entry["runtime_kind"] == "1catrt"
    assert "2.0.1" in entry["runtime_versions"]
    assert entry["recommended"]["extra_args"] == []
    assert entry["vision"] is True
    assert entry["draft_repo_id"] == "incoai/Qwen3.8-27B-DFlash2"
    assert "dflash" in entry["accelerators"] and "mtp" in entry["accelerators"]
    assert len(entry["files"]) == 17
    assert sum(f["bytes"] for f in entry["files"]) == 24711628555
    assert all(len(f["sha256"]) == 64 for f in entry["files"])

    support = [s for s in catalog.directory()["support"] if s["id"] == "RedHatAI/Qwen3.8-27B-NVFP4"]
    assert len(support) == 1
    assert "RedHatAI/Qwen3.8-27B-NVFP4" not in sm70_profiles.MODEL_IDS
    assert "RedHatAI/Qwen3.8-27B-NVFP4" in vram._CATALOG_KV_SPECS

    defaults = catalog.launch_defaults("RedHatAI/Qwen3.8-27B-NVFP4")
    assert defaults["profile"]["served_model_name"] == "RedHatAI-Qwen3.8-27B-NVFP4"
    assert defaults["profile"]["extra_args"] == []

    # Folder-name-independent NVFP4 quantization detection for RedHatAI compressed-tensors config.
    custom_dir = tmp_path / "my-custom-model"
    custom_dir.mkdir()
    redhatai_cfg = {
        "quantization_config": {
            "quant_method": "compressed-tensors",
            "config_groups": {
                "group_0": {
                    "weights": {
                        "num_bits": 4,
                        "type": "float",
                        "scale_dtype": "torch.float8_e4m3fn",
                    }
                }
            },
        }
    }
    assert models._detect_quantization(custom_dir, redhatai_cfg) == "nvfp4"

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


def test_helper_check_info_caching_and_invalidation(tmp_path, monkeypatch):
    fake_helper = tmp_path / "onecat-gpu-helper"
    fake_helper.write_text("#!/bin/sh\nexit 0\n")
    os.chmod(fake_helper, 0o755)
    monkeypatch.setenv("ONECAT_GPU_HELPER", str(fake_helper))
    gpu.invalidate_helper_cache()

    calls = {"n": 0}

    def fake_run(cmd, **kwargs):
        calls["n"] += 1
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({"available": True, "protocol": 3, "allowed_uuids": ["GPU-0"], "supports_clear": True}),
            stderr="",
        )

    monkeypatch.setattr(gpu.subprocess, "run", fake_run)
    first = gpu.helper_check_info()
    second = gpu.helper_check_info()
    assert first["available"] is True and second["protocol"] == 3
    assert calls["n"] == 1

    # force=True bypasses cache and refreshes
    third = gpu.helper_check_info(force=True)
    assert third["available"] is True
    assert calls["n"] == 2

    # Explicit invalidation triggers fresh lookup
    gpu.invalidate_helper_cache()
    fourth = gpu.helper_check_info()
    assert fourth["supports_clear"] is True
    assert calls["n"] == 3


def test_gpu_control_ensure_saved_skips_when_helper_unavailable(monkeypatch):
    from onecat import gpu_control

    monkeypatch.setattr(gpu_setup, "helper_check", lambda **kw: {"available": False, "protocol": 3})
    called = {"recover": 0}
    monkeypatch.setattr(gpu_control, "recover_pending", lambda: called.__setitem__("recover", called["recover"] + 1))

    # No saved GPU policies and helper unavailable -> must be a clean no-op (must NOT block model launch).
    gpu_control.ensure_saved(["GPU-0"])
    assert called["recover"] == 0


def test_ota_allows_paused_downloads_and_remove_incomplete_accepts_paused(tmp_path, monkeypatch):
    from onecat import ota
    from onecat.config import state_root

    db.put(
        "jobs",
        "job-paused-1",
        {
            "id": "job-paused-1",
            "kind": "download_model",
            "state": "paused",
            "stage": "paused",
            "payload": {"catalog_id": "acme/demo-model"},
        },
    )
    assert ota.busy_reason(state_root()) is None

    # Also verify models.remove_incomplete_download cleans up a paused download cleanly
    db.patch("jobs", "job-paused-1", {"payload": {"repo_id": "acme/demo-model"}})
    target_dir = Path(db.settings()["model_directory"]).expanduser() / "acme--demo-model--abcdef123456"
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "partial.bin").write_bytes(b"12345")
    res = models.remove_incomplete_download("acme/demo-model")
    assert res["ok"] is True
    assert res["removed_dirs"] == 1
    assert res["freed_bytes"] >= 5
    assert not target_dir.exists()


def test_decode_aggregator_isolates_instances():
    from onecat.decode_metrics import DecodeAggregator

    agg = DecodeAggregator()
    w1 = agg.begin("r1", source="api", bucket="api", instance_key="inst-a", capacity=1)
    w2 = agg.begin("r2", source="api", bucket="api", instance_key="inst-b", capacity=1)
    w3 = agg.begin("r3", source="api", bucket="api", instance_key="inst-a", capacity=1)
    # inst-a has r1 active and r3 queued; inst-b has r2 active independently
    assert w1 is False
    assert w2 is False
    assert w3 is True
    agg.finish("r1")
    assert agg._requests["r3"].waiting is False
    agg.finish("r2")
    agg.finish("r3")


def test_agent_max_effort_and_creative_h3_frames_and_vram_dflash2():
    from onecat import vram
    from onecat.agent.api import ContinueTask, NewTask
    from onecat.creative.generations import Intent

    t_new = NewTask(request_id="req-12345678", project_id="p1", prompt="hi", thinking_effort="max")
    t_cont = ContinueTask(request_id="req-23456789", prompt="more", thinking_effort="max")
    assert t_new.thinking_effort == "max"
    assert t_cont.thinking_effort == "max"

    # Canvas default 107 frames must be accepted for h3-video-int8
    req = Intent(
        model="h3-video-int8",
        prompt="a cat walking",
        width=960,
        height=544,
        num_frames=107,
    )
    assert req.num_frames == 107

    # vram.estimate_vram accounts for dflash2 draft weights and DB "bytes"
    fake_gpus = [
        {"index": 0, "uuid": "GPU-0", "name": "Tesla V100-SXM2-32GB", "memory_total_mib": 32768, "memory_used_mib": 0, "processes": []}
    ]
    base_est = vram.estimate_vram(
        catalog_id="RedHatAI/Qwen3.8-27B-NVFP4",
        weight_bytes=20_000_000_000,
        devices=fake_gpus,
        tensor_parallel_size=1,
        max_model_len=32768,
        kv_cache_dtype="fp8_e4m3",
    )
    dflash2_est = vram.estimate_vram(
        catalog_id="RedHatAI/Qwen3.8-27B-NVFP4",
        weight_bytes=20_000_000_000,
        devices=fake_gpus,
        tensor_parallel_size=1,
        max_model_len=32768,
        kv_cache_dtype="fp8_e4m3",
        speculative_config={"method": "dflash2"},
    )
    assert dflash2_est["draft_total_gb"] > base_est["draft_total_gb"]
    assert dflash2_est["static_per_gpu_gb"] > base_est["static_per_gpu_gb"]


def test_models_remove_guards_all_running_instances(tmp_path, monkeypatch):
    from onecat import engine

    m_dir = Path(db.settings()["model_directory"]).expanduser() / "secondary-model"
    m_dir.mkdir(parents=True, exist_ok=True)
    db.put(
        "models",
        "m-sec",
        {"id": "m-sec", "name": "Secondary", "path": str(m_dir), "bytes": 100},
    )
    # Primary active is another model, but running_instances() includes m-sec
    monkeypatch.setattr(engine, "running_instances", lambda: [{"state": "ready", "profile": {"model_path": str(m_dir)}}])
    with pytest.raises(ValueError):
        models.remove("m-sec", remove_files=False)


def test_lifecycle_throttles_steady_ready_writes(monkeypatch):
    from onecat import lifecycle

    patched_calls = []
    monkeypatch.setattr(lifecycle, "same_process", lambda pid, created: True)
    monkeypatch.setattr(lifecycle, "healthy", lambda data: True)
    monkeypatch.setattr(lifecycle, "patch_instance", lambda data, patch: patched_calls.append(patch) or True)

    now = time.time()
    steady = {
        "instance_id": "inst-steady",
        "state": "ready",
        "phase": "ready",
        "pid": 12345,
        "process_created": 100.0,
        "error": None,
        "health_failures": 0,
        "ready_at": now - 60,
        "health_checked_at": now - 5,
        "job_id": "",
    }
    # Within 30s steady ready window -> must skip SQLite write
    assert lifecycle._reconcile_one(steady) is False
    assert patched_calls == []

    # After 30s -> heartbeat write fires
    steady["health_checked_at"] = now - 35
    assert lifecycle._reconcile_one(steady) is True
    assert len(patched_calls) == 1

    # State recovery (loading -> ready) writes immediately regardless of health_checked_at
    steady["state"] = "loading"
    steady["health_checked_at"] = now - 1
    assert lifecycle._reconcile_one(steady) is True
    assert len(patched_calls) == 2


def test_jobs_list_preserves_completed_job_on_toctou_race(monkeypatch):
    from onecat import jobs

    db.put(
        "jobs",
        "job-race-1",
        {
            "id": "job-race-1",
            "kind": "creative_load",
            "payload": {},
            "state": "running",
            "stage": "ready",
            "pid": 999991,
            "process_created": 1.0,
            "created_at": time.time() - 5,
        },
    )

    # Simulate worker committing state="completed" right as same_process() sees it exited
    def fake_same_process(pid, created):
        db.patch("jobs", "job-race-1", {"state": "completed", "progress": 100, "finished_at": time.time()})
        return False

    monkeypatch.setattr(jobs, "same_process", fake_same_process)
    listed = jobs.list_jobs()
    rec = next(j for j in listed if j["id"] == "job-race-1")
    assert rec["state"] == "completed"
    assert db.get("jobs", "job-race-1")["state"] == "completed"


def test_vram_estimate_skips_external_scan_when_excluded(monkeypatch):
    from onecat import vram

    called = {"n": 0}
    monkeypatch.setattr(vram, "_external_vram_summary", lambda sel: called.__setitem__("n", called["n"] + 1) or (0.0, None, 32.0))
    fake_gpus = [
        {"index": 0, "uuid": "GPU-0", "name": "Tesla V100-SXM2-32GB", "memory_total_mib": 32768, "memory_used_mib": 0, "processes": []}
    ]
    est = vram.estimate_vram(
        catalog_id="RedHatAI/Qwen3.8-27B-NVFP4",
        weight_bytes=20_000_000_000,
        devices=fake_gpus,
        tensor_parallel_size=1,
        max_model_len=32768,
        include_external_usage=False,
    )
    assert called["n"] == 0
    assert est["min_available_per_gpu_gb"] == 32.0


def test_gpu_control_snapshot_cache_and_invalidation(monkeypatch):
    from onecat import gpu_control

    gpu_control.invalidate_snapshot_cache()
    calls = {"n": 0}

    def fake_run(cmd, **kwargs):
        calls["n"] += 1
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"GPU-0": {"power_limit_w": 250}}), stderr="")

    monkeypatch.setattr(gpu_control.subprocess, "run", fake_run)
    r1 = gpu_control.helper("snapshot", uuids=["GPU-0"])
    r2 = gpu_control.helper("snapshot", uuids=["GPU-0"])
    assert r1 == r2 and calls["n"] == 1

    # Any mutating action invalidates cached snapshot immediately
    gpu_control.helper("apply", settings={})
    assert calls["n"] == 2
    gpu_control.helper("snapshot", uuids=["GPU-0"])
    assert calls["n"] == 3


def test_updates_classifies_1catrt_v2_when_manifest_omits_kind(monkeypatch):
    from onecat import updates

    monkeypatch.setattr(
        updates,
        "_catalog_runtime_candidate",
        lambda force=False: {"id": "mirror-2.0.1", "version": "2.0.1", "runtime_kind": "native_v2", "bytes": 632211461},
    )
    manifest = {
        "runtime": {
            "name": "1CatRT 2.0.1",
            "version": "2.0.1",
            "size": 632211461,
            "notes": "1CatRT 2.0.1",
        }
    }
    rt_upd = updates._build_runtime_update(manifest, {"version": "2.0.1"})
    assert rt_upd is not None
    assert rt_upd["runtime_kind"] == "native_v2"
    assert rt_upd["package_format"] == "native-v2-tar.gz"


def test_pack_cache_model_arch_prune_logs_and_incomplete_map(client, tmp_path):
    from onecat import auth, engine
    from onecat.config import state_root

    # 1. list_pack_cache reads model_arch from pack_meta.json
    pack_dir = engine.native_v2_pack_cache_dir() / "abc123"
    pack_dir.mkdir(parents=True, exist_ok=True)
    (pack_dir / "rank0.1cw").write_bytes(b"1234")
    (pack_dir / "pack_meta.json").write_text(
        json.dumps({"source_model": "/m/qwen4", "model_arch": "Qwen4MoeForConditionalGeneration", "tp_size": 4})
    )
    packs = engine.list_pack_cache()
    item = next(i for i in packs["items"] if i["id"] == "abc123")
    assert item["architecture"] == "Qwen4MoeForConditionalGeneration"
    assert item["tp"] == 4

    # 2. prune_old_logs keeps newest N and protects active engine log
    logs_dir = state_root() / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    for idx in range(6):
        f = logs_dir / f"engine-old{idx}.log"
        f.write_text(f"log {idx}")
        os.utime(f, (1000 + idx, 1000 + idx))
    db.put("engine", "active", {"log_file": "engine-old0.log", "state": "ready"})
    removed = engine.prune_old_logs(keep=2)
    assert removed == 3  # old1, old2, old3 removed; old0 protected; old4, old5 kept
    assert (logs_dir / "engine-old0.log").is_file()
    assert (logs_dir / "engine-old5.log").is_file()

    # 3. /api/logs/{name} & /analysis accept optional .log suffix
    admin_key = auth.issue("log-test", scope="admin")
    hdr = {"Authorization": f"Bearer {admin_key}"}
    assert client.get("/api/logs/engine-old0.log", headers=hdr).status_code == 200
    assert client.get("/api/logs/engine-old0.log/analysis", headers=hdr).status_code == 200

    # 4. incomplete_download_bytes_map computes partial bytes in one pass
    part_dir = Path(db.settings()["model_directory"]).expanduser() / "org--demo--112233445566"
    part_dir.mkdir(parents=True, exist_ok=True)
    (part_dir / "weights.part").write_bytes(b"x" * 123)
    res_map = models.incomplete_download_bytes_map(["org/demo", "org/other"])
    assert res_map.get("org/demo") == 123
    assert res_map.get("org/other", 0) == 0


def test_ssh_node_name_unique_install_id_and_pack_cache_in_use_and_model_delete(client, tmp_path, monkeypatch):
    import socket
    from onecat import auth, crash_reporter, engine, ssh_assist

    # 1. Default SSH node name includes persistent 6-char install_id + MMDD and avoids collisions across installs
    monkeypatch.setattr(socket, "gethostname", lambda: "ubuntu")
    monkeypatch.setattr(crash_reporter, "get_install_id", lambda: "a1b2c3d4-1111-2222-3333-444455556666")
    n1 = ssh_assist._default_node_name()
    monkeypatch.setattr(crash_reporter, "get_install_id", lambda: "f9e8d7c6-1111-2222-3333-444455556666")
    n2 = ssh_assist._default_node_name()
    assert n1.startswith("ubuntu-a1b2c3-")
    assert n2.startswith("ubuntu-f9e8d7-")
    assert n1 != n2

    # 2. list_pack_cache skips .tmp-*, exposes accelerator + in_use, protects active pack from deletion
    model_dir = Path(db.settings()["model_directory"]).expanduser() / "org--test-model--abcdef01"
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "model.safetensors").write_bytes(b"w" * 50)
    db.put(
        "models",
        "m-del-test",
        {
            "id": "m-del-test",
            "name": "org/test-model",
            "path": str(model_dir),
            "source": "modelscope",
            "bytes": 50,
            "quantization": "NVFP4",
        },
    )

    cache_root = engine.native_v2_pack_cache_dir()
    (cache_root / ".tmp-inprogress-999").mkdir(parents=True, exist_ok=True)
    p_active = cache_root / "pack_dflash"
    p_active.mkdir(parents=True, exist_ok=True)
    (p_active / "rank0.1cw").write_bytes(b"a" * 200)
    (p_active / "pack_meta.json").write_text(
        json.dumps({"source_model": str(model_dir), "model_arch": "Qwen4", "tp_size": 4, "has_dflash2": True})
    )
    p_idle = cache_root / "pack_mtp"
    p_idle.mkdir(parents=True, exist_ok=True)
    (p_idle / "rank0.1cw").write_bytes(b"b" * 150)
    (p_idle / "pack_meta.json").write_text(
        json.dumps({"source_model": str(model_dir), "model_arch": "Qwen4", "tp_size": 4, "has_mtp": True})
    )

    # Mark DFlash2 instance as actively running -> pack_dflash is in_use, pack_mtp is idle
    db.put(
        "engine",
        "active",
        {
            "state": "ready",
            "profile": {
                "model_path": str(model_dir),
                "tensor_parallel_size": 4,
                "speculative_config": {"method": "dflash2"},
            },
        },
    )
    listing = engine.list_pack_cache()
    ids = [i["id"] for i in listing["items"]]
    assert ".tmp-inprogress-999" not in ids
    by_id = {i["id"]: i for i in listing["items"]}
    assert by_id["pack_dflash"]["accelerator"] == "DFlash2"
    assert by_id["pack_dflash"]["in_use"] is True
    assert by_id["pack_mtp"]["accelerator"] == "MTP"
    assert by_id["pack_mtp"]["in_use"] is False

    admin_key = auth.issue("pack-del-test", scope="admin")
    hdr = {"Authorization": f"Bearer {admin_key}"}
    assert client.delete("/api/cache/packs?pack_id=pack_dflash", headers=hdr).status_code == 409

    # Clear all skips active pack_dflash and removes idle pack_mtp
    clear_all = client.delete("/api/cache/packs", headers=hdr)
    assert clear_all.status_code == 200
    assert clear_all.json()["removed"] == 1
    assert clear_all.json()["skipped_in_use"] == 1
    assert p_active.is_dir()
    assert not p_idle.exists()

    # 3. Stop engine, delete model with remove_files=True -> linked .1cw pack is auto-cleaned!
    db.put("engine", "active", {"state": "stopped"})
    del_res = models.remove("m-del-test", remove_files=True)
    assert del_res["removed_files"] is True
    assert del_res["removed_packs"] == 1
    assert del_res["freed_bytes"] >= 250
    assert not p_active.exists()




