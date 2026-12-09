# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Simulated 8-GPU host tests for GPU subset selection, auto-sizing, and launch env."""

from __future__ import annotations

import json
import sys

import pytest
from onecat import catalog, db, engine, gpu, model_controls, vram


def _eight_v100_32gb() -> list[dict]:
    return [
        {
            "index": i,
            "uuid": f"GPU-{i:08x}-8888-4000-8000-00000000000{i}",
            "name": "Tesla V100-SXM2-32GB",
            "compute_capability": [7, 0],
            "memory_total_mib": 32768,
            "memory_used_mib": 0,
            "processes": [],
        }
        for i in range(8)
    ]


def _seed_runtime(tmp_path) -> dict:
    pkg = tmp_path / "fake_vllm" / "vllm" / "sm70_profiles"
    pkg.mkdir(parents=True)
    (tmp_path / "fake_vllm" / "vllm" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text(
        "import os\n"
        "def preflight_estimate(**kwargs):\n"
        "    return {\n"
        "        'admission': {'status': 'admit', 'tp': kwargs['tensor_parallel_size']},\n"
        "        'cuda_visible_devices': os.environ.get('CUDA_VISIBLE_DEVICES'),\n"
        "        'cuda_device_order': os.environ.get('CUDA_DEVICE_ORDER'),\n"
        "        'auto_profile': {'applied_defaults': {'max_model_len': 131072, 'kv_cache_dtype': 'auto'}},\n"
        "    }\n",
        encoding="utf-8",
    )
    rt = {
        "id": "rt-8gpu",
        "name": "1Cat-vLLM 1.6.1",
        "python_path": sys.executable,
        "validated": True,
        "environment": {"PYTHONPATH": str(tmp_path / "fake_vllm")},
        "capabilities": {
            "distribution_version": "1.6.1",
            "studio_bridge": {
                "zero_env_auto_profile": True,
                "preflight_admission": True,
            },
        },
    }
    db.put("runtimes", rt["id"], rt)
    return rt


@pytest.fixture
def eight_gpus(monkeypatch):
    devices = _eight_v100_32gb()
    monkeypatch.setattr(gpu, "snapshot", lambda: {"available": True, "driver": "580.178.04", "gpus": devices})
    return devices


def test_selected_4_of_8_gpus_is_preserved_across_all_launch_paths(client, tmp_path, eight_gpus, monkeypatch):
    """Selecting 4 GPUs (e.g. GPU 4-7) on an 8-GPU host must NEVER silently revert to 8 GPUs."""
    rt = _seed_runtime(tmp_path)
    model_dir = tmp_path / "Qwen3.8-Flash-Next-FP8"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(
        json.dumps({"model_type": "qwen3_5", "num_attention_heads": 32, "num_key_value_heads": 8}),
        encoding="utf-8",
    )
    (model_dir / "model.safetensors").write_bytes(b"weights")
    entry = catalog.entry("Qwen/Qwen3.8-Flash-Next-FP8")
    monkeypatch.setattr(
        catalog,
        "capabilities",
        lambda *_: {
            "tool_parser": entry.get("tool_parser"),
            "vision": bool(entry.get("vision")),
            "accelerators": ["mtp", "dflash", "dspark"],
            "mtp_token_options": [1, 2, 3, 4, 5],
        },
    )

    model_id = "m-flash-8gpu"
    db.put(
        "models",
        model_id,
        {
            "id": model_id,
            "name": "Qwen3.8-Flash-Next-FP8",
            "path": str(model_dir),
            "state": "downloaded",
            "source": "modelscope",
            "catalog_id": "Qwen/Qwen3.8-Flash-Next-FP8",
            "verified": True,
            "bytes": 140 * 1024**3,
        },
    )
    monkeypatch.setattr(catalog, "model_entry", lambda p: catalog.entry("Qwen/Qwen3.8-Flash-Next-FP8"))

    # 1. Initial catalog default on an 8-GPU host uses 8 GPUs for an 8-GPU recipe.
    initial_default = catalog.create_default_profile(model_id)
    assert initial_default["tensor_parallel_size"] == 8
    assert len(initial_default["gpu_uuids"]) == 8

    # 2. User edits profile in UI to select ONLY 4 GPUs (GPU 4-7) and marks it default.
    four_gpus = [d["uuid"] for d in eight_gpus[4:8]]
    resp = client.post(
        "/api/profiles",
        json={
            **initial_default,
            "gpu_uuids": four_gpus,
            "tensor_parallel_size": 4,
            "max_model_len": 65536,
        },
    )
    assert resp.status_code == 200, resp.text
    saved = resp.json()
    assert saved["gpu_uuids"] == four_gpus
    assert saved["tensor_parallel_size"] == 4

    put_resp = client.put(f"/api/models/{model_id}/default-profile", json={"profile_id": saved["id"]})
    assert put_resp.status_code == 200, put_resp.text

    # 3. Clicking "Start with recommended profile" (/api/models/{id}/default-profile) MUST keep 4 GPUs!
    def_resp = client.post(f"/api/models/{model_id}/default-profile")
    assert def_resp.status_code == 200, def_resp.text
    resolved_default = def_resp.json()
    assert resolved_default["id"] == saved["id"]
    assert resolved_default["gpu_uuids"] == four_gpus
    assert resolved_default["tensor_parallel_size"] == 4

    # 4. Clicking "Auto-launch" (/api/profiles/quick-launch) without explicit GPUs MUST keep 4 GPUs!
    ql_resp = client.post("/api/profiles/quick-launch", json={"model_id": model_id})
    assert ql_resp.status_code == 200, ql_resp.text
    ql_body = ql_resp.json()
    assert ql_body["profile"]["gpu_uuids"] == four_gpus
    assert ql_body["profile"]["tensor_parallel_size"] == 4
    assert ql_body["preflight"]["cuda_visible_devices"] == "4,5,6,7"
    assert ql_body["preflight"]["cuda_device_order"] == "PCI_BUS_ID"

    # 5. Top Model Picker (/api/inference/load-model via resolve_profile) MUST keep 4 GPUs!
    picked = model_controls.resolve_profile(model_id)
    assert picked["id"] == saved["id"]
    assert picked["gpu_uuids"] == four_gpus
    assert picked["tensor_parallel_size"] == 4

    # 6. Runtime env & argv strictly isolate ONLY GPU 4-7 with TP=4 (never all 8 GPUs).
    env = engine.runtime_env(rt, picked)
    assert env["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"
    assert env["CUDA_VISIBLE_DEVICES"] == "4,5,6,7"
    argv = engine.build_argv(picked, rt, 8000, "secret")
    tp_idx = argv.index("--tensor-parallel-size")
    assert argv[tp_idx + 1] == "4"


def test_quick_launch_explicit_4_gpus_updates_existing_8_gpu_auto_profile(client, tmp_path, eight_gpus, monkeypatch):
    """Passing explicit gpu_uuids / tensor_parallel_size=4 updates an existing 8-GPU auto-default profile."""
    _seed_runtime(tmp_path)
    model_dir = tmp_path / "BigModel-122B"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(
        json.dumps({"model_type": "qwen3_5", "num_attention_heads": 64, "num_key_value_heads": 8}),
        encoding="utf-8",
    )
    (model_dir / "model.safetensors").write_bytes(b"weights")
    monkeypatch.setattr(catalog, "capabilities", lambda *_: {"tool_parser": None, "vision": False})

    model_id = "m-big-local"
    db.put(
        "models",
        model_id,
        {
            "id": model_id,
            "name": "BigModel-122B",
            "path": str(model_dir),
            "state": "downloaded",
            "source": "local",
            "bytes": 140 * 1024**3,
        },
    )

    # First auto-launch for a 140 GB model on 8x32GB V100 selects 8 GPUs.
    first = client.post("/api/profiles/quick-launch", json={"model_id": model_id}).json()
    assert first["profile"]["tensor_parallel_size"] == 8
    assert len(first["profile"]["gpu_uuids"]) == 8

    # Explicit 4-GPU request overrides the existing 8-GPU auto-default profile.
    first_four = [d["uuid"] for d in eight_gpus[:4]]
    second = client.post(
        "/api/profiles/quick-launch",
        json={"model_id": model_id, "gpu_uuids": first_four, "tensor_parallel_size": 4},
    ).json()
    assert second["profile"]["gpu_uuids"] == first_four
    assert second["profile"]["tensor_parallel_size"] == 4
    assert second["preflight"]["cuda_visible_devices"] == "0,1,2,3"


def test_smart_auto_tp_keeps_35b_model_on_4_gpus_on_8_gpu_host(tmp_path, eight_gpus, monkeypatch):
    """On an 8x32GB V100 host, a ~20 GB 35B model defaults to 4 GPUs instead of hogging all 8."""
    _seed_runtime(tmp_path)
    model_dir = tmp_path / "Qwen3.8-27B-Local"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(
        json.dumps({"model_type": "qwen3_5", "num_attention_heads": 32, "num_key_value_heads": 4}),
        encoding="utf-8",
    )
    (model_dir / "model.safetensors").write_bytes(b"weights")
    monkeypatch.setattr(catalog, "capabilities", lambda *_: {"tool_parser": None, "vision": False})

    model_id = "m-27b-local"
    db.put(
        "models",
        model_id,
        {
            "id": model_id,
            "name": "Qwen3.8-27B-Local",
            "path": str(model_dir),
            "state": "downloaded",
            "source": "local",
            "bytes": 18 * 1024**3,
        },
    )

    profile = catalog.create_auto_profile(model_id)
    assert profile["tensor_parallel_size"] == 4
    assert profile["gpu_uuids"] == [d["uuid"] for d in eight_gpus[:4]]


def test_vram_estimate_supports_4_gpu_subset_and_8_gpu_full_on_8_gpu_host(eight_gpus):
    sub4 = vram.estimate_vram(
        catalog_id="Qwen/Qwen3.8-Flash-Next-FP8",
        devices=eight_gpus,
        gpu_uuids=[d["uuid"] for d in eight_gpus[4:8]],
        tensor_parallel_size=4,
        max_model_len=65536,
    )
    full8 = vram.estimate_vram(
        catalog_id="Qwen/Qwen3.8-Flash-Next-FP8",
        devices=eight_gpus,
        gpu_uuids=[d["uuid"] for d in eight_gpus],
        tensor_parallel_size=8,
        max_model_len=65536,
    )
    assert sub4["gpu_count"] == 4
    assert sub4["tensor_parallel_size"] == 4
    assert full8["gpu_count"] == 8
    assert full8["tensor_parallel_size"] == 8
    assert full8["weights_per_gpu_gb"] < sub4["weights_per_gpu_gb"]
