# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Tests for 1Cat Studio <-> 1Cat-vLLM v1.5.5 bridge and zero-config auto-profile launch."""

from __future__ import annotations

import json
import os
import sys

import httpx
from onecat import adopt, catalog, db, engine, gpu


def test_runtime_env_sets_studio_managed_and_expandable_segments(monkeypatch):
    monkeypatch.setattr("onecat.gpu.selected_devices", lambda uuids: [])
    monkeypatch.setattr("onecat.gpu.snapshot", lambda: {"driver": "580.178.04", "gpus": []})
    env = engine.runtime_env({"id": "rt1", "environment": {}}, {"gpu_uuids": []})
    assert env["ONECAT_STUDIO_MANAGED"] == "1"
    assert env["PYTORCH_CUDA_ALLOC_CONF"] == "expandable_segments:True"

    # Explicit runtime environment overrides must still win.
    env2 = engine.runtime_env(
        {
            "id": "rt1",
            "environment": {
                "ONECAT_STUDIO_MANAGED": "0",
                "PYTORCH_CUDA_ALLOC_CONF": "max_split_size_mb:128",
            },
        },
        {"gpu_uuids": []},
    )
    assert env2["ONECAT_STUDIO_MANAGED"] == "0"
    assert env2["PYTORCH_CUDA_ALLOC_CONF"] == "max_split_size_mb:128"


def test_read_onecat_status_parses_v1_and_falls_back_cleanly():
    payload = {
        "schema_version": "1cat-status/v1",
        "studio_managed": True,
        "total_power_w": 176.4,
        "gpu_uuids": ["GPU-1", "GPU-2"],
        "inference": {"prefill_tps": 8200.0, "decode_tps": 584.3},
        "acceleration": {"overall": "ok", "enabled_count": 8, "total_paths": 8},
    }

    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/1cat/status"
        assert request.headers["Authorization"] == "Bearer secret-key"
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(ok_handler)) as client:
        got = engine.read_onecat_status({"port": 8000, "api_key": "secret-key"}, client)
    assert got is not None
    assert got["schema_version"] == "1cat-status/v1"
    assert got["inference"]["decode_tps"] == 584.3

    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(404))) as client:
        assert engine.read_onecat_status({"port": 8000, "api_key": "secret-key"}, client) is None


def test_preflight_profile_invokes_runtime_and_handles_legacy_runtime(tmp_path):
    pkg = tmp_path / "vllm" / "sm70_profiles"
    pkg.mkdir(parents=True)
    (tmp_path / "vllm" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text(
        "def preflight_estimate(**kwargs):\n"
        "    return {'admission': {'status': 'admit', 'tp': kwargs['tensor_parallel_size']}, "
        "'auto_profile': {'family': 'qwen38_27b'}}\n",
        encoding="utf-8",
    )

    rt = {
        "id": "rt-new",
        "python_path": sys.executable,
        "environment": {"PYTHONPATH": str(tmp_path)},
        "capabilities": {"studio_bridge": {"preflight_admission": True}},
    }
    res = engine.preflight_profile("/models/27b", rt, tensor_parallel_size=4)
    assert res["supported"] is True
    assert res["admission"]["status"] == "admit"
    assert res["admission"]["tp"] == 4
    assert res["auto_profile"]["family"] == "qwen38_27b"

    rt_old = {
        "id": "rt-old",
        "python_path": sys.executable,
        "environment": {},
        "capabilities": {"studio_bridge": {"preflight_admission": False}},
    }
    res_old = engine.preflight_profile("/models/27b", rt_old, tensor_parallel_size=4)
    assert res_old["supported"] is False
    assert res_old["reason"] == "preflight_unsupported_by_runtime"


def test_auto_profile_build_argv_delegates_defaults_to_vllm():
    runtime = {
        "id": "rt-155",
        "python_path": "/opt/vllm/bin/python",
        "capabilities": {"studio_bridge": {"zero_env_auto_profile": True}},
    }
    profile = {
        "name": "Qwen3.8-27B · 自动配置",
        "model_path": "/models/Qwen3.8-27B-NVFP4",
        "runtime_id": "rt-155",
        "served_model_name": "qwen38-27b",
        "tensor_parallel_size": 4,
        "auto_profile": True,
    }
    argv = engine.build_argv(profile, runtime, 8000, "secret-key")
    assert "--tensor-parallel-size" in argv
    assert "--api-key=secret-key" in argv
    # Zero-config mode must not hardcode legacy KV/dtype/max-model-len overrides.
    assert "--kv-cache-dtype" not in argv
    assert "--dtype" not in argv
    assert "--max-model-len" not in argv
    assert "--attention-backend" not in argv


def test_quick_launch_creates_auto_profile_for_any_local_model(client, tmp_path, monkeypatch):
    model_dir = tmp_path / "Qwen3.8-27B-NVFP4"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(json.dumps({"model_type": "qwen3_5"}))
    (model_dir / "model.safetensors").write_bytes(b"weights")

    db.put(
        "runtimes",
        "rt-155",
        {
            "id": "rt-155",
            "name": "1Cat-vLLM 1.5.5",
            "python_path": sys.executable,
            "validated": True,
            "environment": {},
            "capabilities": {
                "distribution_version": "1.5.5",
                "studio_bridge": {
                    "zero_env_auto_profile": True,
                    "preflight_admission": False,
                },
            },
        },
    )
    devices = [
        {"index": i, "uuid": f"GPU-00000000-0000-0000-0000-00000000000{i}", "compute_capability": [7, 0]}
        for i in range(4)
    ]
    monkeypatch.setattr(gpu, "snapshot", lambda: {"gpus": devices})

    resp = client.post("/api/profiles/quick-launch", json={"model_path": str(model_dir)})
    assert resp.status_code == 200
    body = resp.json()
    assert body["profile"]["auto_profile"] is True
    assert body["profile"]["tensor_parallel_size"] == 4
    assert len(body["profile"]["gpu_uuids"]) == 4
    assert body["profile"]["runtime_id"] == "rt-155"

    # Calling create_default_profile on a non-catalog local model also succeeds now.
    model_id = db.all_records("models")[0]["id"]
    default_profile = catalog.create_default_profile(model_id)
    assert default_profile["id"] == body["profile"]["id"]


def test_attach_from_env_binds_running_vllm(state, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "Qwen3.8-27B-NVFP4"}]})
        if request.url.path == "/v1/1cat/status":
            return httpx.Response(
                200,
                json={
                    "schema_version": "1cat-status/v1",
                    "gpu_uuids": ["GPU-aaa", "GPU-bbb"],
                    "total_power_w": 180.0,
                    "model": {
                        "model": "/models/Qwen3.8-27B-NVFP4",
                        "served_model_name": "Qwen3.8-27B-NVFP4",
                        "dtype": "torch.float16",
                        "quantization": "compressed-tensors",
                        "max_model_len": 262144,
                        "tensor_parallel_size": 2,
                        "kv_cache_dtype": "int8_per_token_head",
                        "enable_prefix_caching": True,
                        "speculative": {"method": "mtp", "num_speculative_tokens": 4},
                    },
                    "inference": {"prefill_tps": 6400.0, "decode_tps": 520.0},
                    "acceleration": {"overall": "ok", "enabled_count": 8, "total_paths": 8},
                },
            )
        if request.url.path == "/v1/sm70/acceleration":
            return httpx.Response(
                200,
                json={
                    "paths": {"compile_graph": {"enabled": True, "reason": None}},
                    "expected_acceleration": ["compile_graph"],
                },
            )
        return httpx.Response(404)

    orig_client = httpx.Client
    monkeypatch.setattr(
        adopt.httpx,
        "Client",
        lambda **kwargs: orig_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    monkeypatch.setenv("ONECAT_STUDIO_ATTACH_PORT", "18091")
    monkeypatch.setenv("ONECAT_STUDIO_ATTACH_PID", str(os.getpid()))
    monkeypatch.setenv("ONECAT_STUDIO_ATTACH_MODEL", "Qwen3.8-27B-NVFP4")
    monkeypatch.setenv("ONECAT_STUDIO_ATTACH_MODEL_PATH", "/models/Qwen3.8-27B-NVFP4")

    attached = adopt.attach_from_env()
    assert attached is not None
    assert attached["state"] == "ready"
    assert attached["attached_by_vllm"] is True
    assert attached["port"] == 18091
    assert attached["profile"]["served_model_name"] == "Qwen3.8-27B-NVFP4"
    assert attached["profile"]["gpu_uuids"] == ["GPU-aaa", "GPU-bbb"]
    assert attached["onecat_status"]["inference"]["decode_tps"] == 520.0
    assert db.get("engine", "active")["attached_by_vllm"] is True


def test_local_qwen3_auto_profile_enables_tool_calling_and_clean_logs(tmp_path, monkeypatch):
    from onecat import catalog

    model_dir = tmp_path / "Qwen3.8-27B-QUASAR-NVFP4"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(
        json.dumps(
            {
                "model_type": "qwen3_5",
                "architectures": ["Qwen3_5ForConditionalGeneration"],
                "max_position_embeddings": 262144,
            }
        )
    )
    (model_dir / "model.safetensors").write_bytes(b"weights")
    db.put(
        "runtimes",
        "rt-v155",
        {
            "id": "rt-v155",
            "name": "1Cat-vLLM 1.5.5",
            "python_path": "/opt/rt/bin/python",
            "validated": True,
            "release": {"version": "1.5.5"},
            "capabilities": {
                "vllm_version": "0.19.1",
                "distribution_version": "1.5.5",
                "prompt_token_details": True,
                "serve_flags": [
                    "--enable-auto-tool-choice",
                    "--tool-call-parser",
                    "--disable-uvicorn-access-log",
                ],
                "studio_bridge": {
                    "zero_env_auto_profile": True,
                    "preflight_admission": True,
                    "status_endpoint": True,
                },
            },
        },
    )
    db.put(
        "models",
        "m-local",
        {
            "id": "m-local",
            "name": "Qwen3.8-27B-QUASAR-NVFP4",
            "path": str(model_dir),
            "source": "local",
            "bytes": 19 * 1024**3,
            "quantization": "compressed-tensors",
            "max_context": 262144,
            "role": "target",
        },
    )
    monkeypatch.setattr(
        "onecat.gpu.snapshot",
        lambda: {
            "gpus": [
                {
                    "uuid": f"GPU-00000000-0000-0000-0000-00000000000{i}",
                    "index": i,
                    "compute_capability": [7, 0],
                    "memory_total_mib": 16384,
                }
                for i in range(4)
            ]
        },
    )
    monkeypatch.setattr(
        "onecat.engine.preflight_profile",
        lambda *a, **kw: {
            "supported": True,
            "max_model_len": 262144,
            "kv_cache_dtype": "int8_per_token_head",
            "speculative": {"method": "mtp", "num_speculative_tokens": 4},
        },
    )
    profile = catalog.create_auto_profile("m-local")
    assert profile["auto_profile"] is True
    assert profile["tool_calling"] is True
    assert profile["tool_parser"] == "qwen3_coder"
    assert profile["max_model_len"] == 262144
    assert profile["kv_cache_dtype"] == "int8_per_token_head"
    assert profile["speculative_config"] == {"method": "mtp", "num_speculative_tokens": 4}

    argv = engine.build_argv(profile, db.get("runtimes", "rt-v155"), 8000, None)
    assert "--enable-auto-tool-choice" in argv
    assert "--tool-call-parser" in argv
    assert "qwen3_coder" in argv
    assert "--disable-uvicorn-access-log" in argv
    assert "--enable-prompt-tokens-details" in argv


def test_supported_marks_oversized_weights_not_fitting_vram(monkeypatch):
    from onecat import catalog

    monkeypatch.setattr(
        "onecat.gpu.snapshot",
        lambda: {
            "gpus": [
                {
                    "uuid": f"GPU-00000000-0000-0000-0000-00000000000{i}",
                    "index": i,
                    "compute_capability": [7, 0],
                    "memory_total_mib": 16384,
                }
                for i in range(4)
            ]
        },
    )
    items = catalog.supported()["items"]
    big = [x for x in items if (x.get("bytes") or 0) > 64 * 1024**3]
    small = [x for x in items if 0 < (x.get("bytes") or 0) < 30 * 1024**3]
    assert big and all(x["fits_vram"] is False for x in big)
    assert small and all(x["fits_vram"] is True for x in small)


def test_editing_auto_profile_flips_to_custom_mode_and_honors_overrides(client, tmp_path, monkeypatch):
    model_dir = tmp_path / "Qwen3.8-27B-NVFP4"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(
        json.dumps({"model_type": "qwen3_5", "max_position_embeddings": 262144})
    )
    (model_dir / "model.safetensors").write_bytes(b"weights")
    db.put(
        "runtimes",
        "rt-155",
        {
            "id": "rt-155",
            "name": "1Cat-vLLM 1.5.5",
            "python_path": sys.executable,
            "validated": True,
            "environment": {},
            "capabilities": {
                "distribution_version": "1.5.5",
                "serve_flags": ["--enable-auto-tool-choice", "--tool-call-parser"],
                "studio_bridge": {"zero_env_auto_profile": True, "preflight_admission": False},
            },
        },
    )
    devices = [
        {"index": i, "uuid": f"GPU-00000000-0000-0000-0000-00000000000{i}", "compute_capability": [7, 0]}
        for i in range(4)
    ]
    monkeypatch.setattr(gpu, "snapshot", lambda: {"gpus": devices})
    monkeypatch.setattr(gpu, "selected_devices", lambda uuids: devices[: len(uuids)])

    created = client.post("/api/profiles/quick-launch", json={"model_path": str(model_dir)}).json()["profile"]
    assert created["auto_profile"] is True
    assert created["tool_calling"] is True
    assert created["tool_parser"] == "qwen3_coder"

    # Simulate ProfileEditor changing max_model_len & max_num_seqs while leaving auto_profile=True
    edited_payload = {
        **created,
        "max_model_len": 65536,
        "max_num_seqs": 8,
    }
    edited_payload.pop("tool_calling", None)
    edited_payload.pop("tool_parser", None)
    resp = client.post("/api/profiles", json=edited_payload)
    assert resp.status_code == 200, resp.text
    saved = resp.json()
    assert saved["auto_profile"] is False
    assert saved["max_model_len"] == 65536
    assert saved["max_num_seqs"] == 8
    assert saved["tool_calling"] is True
    assert saved["tool_parser"] == "qwen3_coder"

    argv = engine.build_argv(saved, db.get("runtimes", "rt-155"), 8000, None)
    assert "--max-model-len" in argv and "65536" in argv
    assert "--max-num-seqs" in argv and "8" in argv


def test_preflight_downgrades_owned_engine_vram_occupation(monkeypatch):
    sample = {
        "supported": True,
        "hardware": {
            "gpus": [
                {"index": 0, "processes": [{"pid": 141300, "used_mib": 14736.0}]},
                {"index": 1, "processes": [{"pid": 141297, "used_mib": 14716.0}]},
            ]
        },
        "admission": {
            "status": "reject",
            "issues": [{"severity": "reject", "code": "foreign_gpu_vram_occupied", "message": "Foreign"}],
        },
    }
    # When all GPU PIDs belong to Studio's own active engine, downgrade to ok + info note
    monkeypatch.setattr(engine, "owned_pids", lambda: {141300, 141297})
    adjusted = engine._adjust_preflight_for_owned_engine(sample)
    assert adjusted["replaces_active_engine"] is True
    assert adjusted["admission"]["status"] == "ok"
    assert adjusted["admission"]["issues"][0]["code"] == "studio_engine_will_replace"

    # When an external process occupies a GPU, keep reject untouched
    monkeypatch.setattr(engine, "owned_pids", lambda: {141300})
    untouched = engine._adjust_preflight_for_owned_engine(sample)
    assert untouched["admission"]["status"] == "reject"
    assert untouched["admission"]["issues"][0]["code"] == "foreign_gpu_vram_occupied"
