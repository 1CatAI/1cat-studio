# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
from __future__ import annotations

import json
import struct
from pathlib import Path
from unittest import mock


def _write_fake_safetensors(path: Path, header: dict) -> None:
    raw = json.dumps(header).encode("utf-8")
    path.write_bytes(struct.pack("<Q", len(raw)) + raw)


def test_flash_next_catalog_vision_and_int8_qsa():
    from onecat.catalog import directory

    entries = [
        item
        for item in directory()["entries"]
        if "flash-next" in item["id"].lower() or "flash-next" in item.get("name", "").lower()
    ]
    assert len(entries) >= 5
    for item in entries:
        assert item["vision"] is True, item["id"]
        assert item.get("max_images", 0) >= 4, item["id"]
        extra = item["recommended"].get("extra_args", [])
        assert "--language-model-only" not in extra, item["id"]
        assert "--partial-prefix-cache" in extra, item["id"]
        for i, arg in enumerate(extra):
            if arg in {"--qsa-host-kv-dtype", "--qsa-host-kv-hot-dtype"}:
                assert extra[i + 1] == "int8_per_token_head", (item["id"], arg, extra[i + 1])


def test_cuda_compat_lib_dirs_includes_cublas(tmp_path: Path):
    from onecat.runtime_environment import _cuda_compat_lib_dirs

    py = tmp_path / "env" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("#!/bin/sh\n")
    cublas_lib = tmp_path / "env" / "lib" / "python3.12" / "site-packages" / "nvidia" / "cublas" / "lib"
    cublas_lib.mkdir(parents=True)
    dirs = _cuda_compat_lib_dirs(str(py))
    assert str(cublas_lib) in dirs


def test_vram_ple_exact_safetensors_bytes(tmp_path: Path):
    from onecat.vram import _ple_bytes_from_safetensors

    shard = tmp_path / "model-00001-of-00001.safetensors"
    _write_fake_safetensors(
        shard,
        {
            "model.language_model.ple.ngram_embeddings.weight": {
                "dtype": "F8_E4M3",
                "shape": [1024, 1024],
                "data_offsets": [0, 1024 * 1024],
            },
            "model.layers.0.self_attn.q_proj.weight": {
                "dtype": "BF16",
                "shape": [512, 512],
                "data_offsets": [1024 * 1024, 1024 * 1024 + 512 * 512 * 2],
            },
        },
    )
    (tmp_path / "model.safetensors.index.json").write_text(
        json.dumps(
            {
                "weight_map": {
                    "model.language_model.ple.ngram_embeddings.weight": shard.name,
                    "model.layers.0.self_attn.q_proj.weight": shard.name,
                }
            }
        )
    )
    assert _ple_bytes_from_safetensors(tmp_path) == 1024 * 1024


def test_vram_external_occupancy_and_low_ram_warning(tmp_path: Path, monkeypatch):
    from onecat import vram

    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "model_type": "qwen4_exp",
                "num_hidden_layers": 24,
                "num_key_value_heads": 4,
                "head_dim": 128,
                "hidden_size": 2048,
                "max_position_embeddings": 262144,
            }
        )
    )
    (tmp_path / "model.safetensors").write_bytes(b"\x00" * (1024 * 1024))

    fake_gpus = [
        {
            "index": 0,
            "uuid": "GPU-0",
            "name": "Tesla V100-SXM2-32GB",
            "memory_total_mib": 32768,
            "memory_used_mib": 14500,
            "processes": [
                {"pid": 55501, "name": "llama-server", "memory_mib": 12000},
                {"pid": 55502, "name": "python3", "memory_mib": 2500},
            ],
        },
        {
            "index": 1,
            "uuid": "GPU-1",
            "name": "Tesla V100-SXM2-32GB",
            "memory_total_mib": 32768,
            "memory_used_mib": 100,
            "processes": [],
        },
    ]
    monkeypatch.setattr("onecat.gpu.snapshot", lambda: {"gpus": fake_gpus})
    monkeypatch.setattr(vram, "_studio_owned_pids", lambda: set())
    monkeypatch.setattr(vram, "_host_ram_gb", lambda: (31.2, 24.0))

    est = vram.estimate_vram(
        model_path=str(tmp_path),
        gpu_uuids=["GPU-0", "GPU-1"],
        tensor_parallel_size=2,
        gpu_memory_utilization=0.75,
        max_model_len=131072,
        max_num_seqs=8,
    )
    assert est["external_used_per_gpu_gb"] > 14.0
    assert est["external_bottleneck_gpu"] == 0
    assert est["status"] == "overflow"
    assert est["recommended_utilization"] is not None
    assert est["recommended_utilization"] <= 0.45
    assert "GPU0" in est["advice_zh"] or "外部" in est["advice_zh"]
    assert "物理内存" in est["advice_zh"]


def test_diagnose_unexpected_exit_prioritizes_oom(client, monkeypatch):
    from onecat import db, engine

    log_file = db.state_root() / "logs" / "engine.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(
        "INFO starting\n"
        "torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 1.50 GiB. GPU 0 has a total capacity of 31.73 GiB of which 56.81 MiB is free.\n"
        "RuntimeError: CUDA error: unspecified launch failure\n"
        "NVRM: Xid (PCI:0000:04:00): 43, pid=12345\n"
        "RuntimeError: Engine core initialization failed.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "onecat.gpu.snapshot",
        lambda: {
            "gpus": [
                {
                    "index": 0,
                    "uuid": "GPU-0",
                    "processes": [{"pid": 999, "name": "llama-server", "memory_mib": 12000}],
                }
            ]
        },
    )
    msg, detail = engine.diagnose_unexpected_exit({"pid": 12345})
    assert detail["kind"] == "oom"
    assert "OOM" in msg
    assert "llama-server" in msg
    assert "Xid 43" in msg


def test_engine_metrics_rate_tracker(monkeypatch):
    from onecat.decode_metrics import EngineMetricsRateTracker

    samples = [
        (
            'vllm:generation_tokens_total{model_name="qwen"} 1000.0\n'
            'vllm:num_requests_running{model_name="qwen"} 1.0\n'
            'vllm:num_requests_waiting{model_name="qwen"} 0.0\n'
        ),
        (
            'vllm:generation_tokens_total{model_name="qwen"} 1150.0\n'
            'vllm:num_requests_running{model_name="qwen"} 1.0\n'
            'vllm:num_requests_waiting{model_name="qwen"} 0.0\n'
        ),
    ]
    now_values = [100.0, 102.0]

    class FakeResp:
        def __init__(self, text: str):
            self._data = text.encode("utf-8")

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    idx = {"n": 0}

    def fake_urlopen(url, timeout=0.4):
        text = samples[min(idx["n"], len(samples) - 1)]
        idx["n"] += 1
        return FakeResp(text)

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    tracker = EngineMetricsRateTracker()
    with mock.patch("time.monotonic", side_effect=now_values):
        first = tracker.sample(8190, None)
        second = tracker.sample(8190, None)
    assert first is not None and first["active_requests"] == 1
    assert second is not None and second["decode_tokens_s"] == 75.0


def test_settings_auto_restart_and_runtime_activate(client, tmp_path: Path):
    from onecat import db

    settings = db.settings()
    assert settings["host"] == "0.0.0.0"
    assert settings["auto_restart_on_crash"] is False

    fake_py = tmp_path / "python3"
    fake_py.write_text("#!/bin/sh\n")
    fake_py.chmod(0o755)
    db.put(
        "runtimes",
        "rt-test-160",
        {
            "id": "rt-test-160",
            "name": "1Cat-vLLM 1.6.0",
            "python_path": str(fake_py),
            "validated": True,
            "managed": True,
            "capabilities": {"vllm_version": "0.19.1", "torch_version": "2.10.0"},
        },
    )

    res = client.put("/api/settings", json={"auto_restart_on_crash": True})
    assert res.status_code == 200
    assert res.json()["auto_restart_on_crash"] is True

    act = client.post("/api/runtimes/rt-test-160/activate")
    assert act.status_code == 200
    assert act.json()["runtime_id"] == "rt-test-160"
    assert db.settings()["default_runtime_id"] == "rt-test-160"


def test_vram_qwen_sparse_attention_and_dflash_kv_calibration(tmp_path: Path, monkeypatch):
    from onecat import vram

    layer_types = ["linear_attention"] * 30 + ["qwen_sparse_attention"] * 10
    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "model_type": "qwen4_moe",
                "text_config": {
                    "model_type": "qwen4_moe_text",
                    "num_hidden_layers": 40,
                    "num_attention_heads": 16,
                    "num_key_value_heads": 2,
                    "head_dim": 256,
                    "layer_types": layer_types,
                },
            }
        )
    )
    fake_gpus = [
        {"index": i, "uuid": f"GPU-{i}", "name": "Tesla V100-SXM2-16GB", "memory_total_mib": 16384, "memory_used_mib": 0, "processes": []}
        for i in range(4)
    ]
    monkeypatch.setattr("onecat.gpu.snapshot", lambda: {"gpus": fake_gpus})
    monkeypatch.setattr(vram, "_studio_owned_pids", lambda: set())
    monkeypatch.setattr(vram, "_host_ram_gb", lambda: (64.0, 50.0))

    spec = vram._local_model_spec(str(tmp_path))
    assert spec is not None
    assert spec["full_attn_layers"] == 10
    assert spec["linear_layers"] == 30

    est = vram.estimate_vram(
        model_path=str(tmp_path),
        catalog_id="RadixArk/Qwen4-35B-A3B-NVFP4",
        weight_bytes=int(43.66 * 1024**3),
        tensor_parallel_size=4,
        gpu_memory_utilization=0.90,
        max_model_len=131072,
        max_num_seqs=4,
        kv_cache_dtype="auto",
        speculative_config={"method": "dflash"},
    )
    # Real vLLM 1.6.1 on 4x16GB: weights+draft=7.32 GiB, KV=4.61 GiB, ~301K tokens
    assert 6.8 <= est["weights_per_gpu_gb"] + est["draft_per_gpu_gb"] <= 7.6
    assert 14000 <= est["kv_bytes_per_token_per_gpu"] <= 17000
    assert 250_000 <= est["estimated_max_kv_tokens"] <= 400_000


def test_deb_systemd_unit_sets_memlock_infinity():
    build_deb = Path(__file__).resolve().parents[2] / "scripts" / "build-deb.py"
    text = build_deb.read_text(encoding="utf-8")
    assert "LimitMEMLOCK=infinity" in text


def test_deduplicate_managed_profiles_collapses_duplicates(client):
    from onecat import db, runtimes

    db.put(
        "profiles",
        "catalog-old",
        {
            "id": "catalog-old",
            "source": "catalog-default",
            "model_path": "/models/qwen4",
            "catalog_id": "RadixArk/Qwen4-35B-A3B-NVFP4",
            "runtime_id": "rt-161",
        },
    )
    db.put(
        "profiles",
        "catalog-new",
        {
            "id": "catalog-new",
            "source": "catalog-default",
            "model_path": "/models/qwen4",
            "catalog_id": "RadixArk/Qwen4-35B-A3B-NVFP4",
            "runtime_id": "rt-161",
            "ple_offload": "auto",
        },
    )
    settings = db.settings()
    settings["autostart_profile"] = "catalog-old"
    db.put("settings", "main", settings)

    removed = runtimes._deduplicate_managed_profiles()
    assert len(removed) == 1
    remaining = [p for p in db.all_records("profiles") if p.get("source") == "catalog-default"]
    assert len(remaining) == 1
    assert db.settings()["autostart_profile"] == remaining[0]["id"]


