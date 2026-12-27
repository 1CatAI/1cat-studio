# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Compatibility tests for 1CatRT 2.1.0 features, multi-arch plugins, and Studio bridges."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from onecat import (
    adopt,
    catalog,
    db,
    engine,
    lifecycle,
    runtime_environment,
    runtime_releases,
    runtimes,
)
from onecat.schemas import Profile


def _v2_1_runtime(binary: str = "/opt/1catrt-2.1.0/bin/onecat") -> dict:
    return {
        "id": "rt-210",
        "name": "1CatRT 2.1.0",
        "kind": "native_v2",
        "binary_path": binary,
        "python_path": binary,
        "validated": True,
        "capabilities": {
            "runtime_kind": "native_v2",
            "engine_version": "2.1.0",
            "distribution_version": "2.1.0",
            "serve_flags": [
                "--model",
                "--served-name",
                "--host",
                "--port",
                "--tp",
                "--kv-codec",
                "--max-context",
                "--max-concurrency",
                "--prefill-chunk",
                "--gpu-memory-util",
                "--hicache-gb",
                "--l3-nvme-gb",
                "--prefill-lane",
                "--no-prefill-lane",
                "--compact-prefill-lane",
                "--qsa-index",
                "--mmproj",
                "--force-include-usage",
                "--default-greedy",
                "--default-chat-template-kwargs",
                "--no-cudagraph",
                "--api-key",
            ],
        },
    }


def _v2_0_runtime(binary: str = "/opt/1catrt-2.0.1/bin/onecat") -> dict:
    return {
        "id": "rt-201",
        "name": "1CatRT 2.0.1",
        "kind": "native_v2",
        "binary_path": binary,
        "python_path": binary,
        "validated": True,
        "capabilities": {
            "runtime_kind": "native_v2",
            "engine_version": "2.0.1",
            "distribution_version": "2.0.1",
            "serve_flags": [
                "--model",
                "--served-name",
                "--host",
                "--port",
                "--tp",
                "--kv-codec",
                "--max-context",
                "--max-concurrency",
                "--prefill-chunk",
                "--gpu-memory-util",
                "--hicache-gb",
                "--compact-prefill-lane",
                "--default-greedy",
                "--no-cudagraph",
                "--api-key",
            ],
        },
    }


def _base_profile(model_path: str, runtime_id: str = "rt-210", **overrides) -> dict:
    base = {
        "name": "Test 2.1.0",
        "model_path": model_path,
        "runtime_id": runtime_id,
        "served_model_name": "test-model",
        "tensor_parallel_size": 4,
        "kv_cache_dtype": "fp16",
        "max_model_len": 131072,
        "max_num_seqs": 8,
        "gpu_memory_utilization": 0.9,
    }
    base.update(overrides)
    return base


def test_hicache_three_state_semantics_v210_vs_v20x(tmp_path: Path):
    qwen_dir = tmp_path / "qwen4"
    qwen_dir.mkdir()
    (qwen_dir / "config.json").write_text(
        json.dumps({"model_type": "qwen4_moe", "architectures": ["Qwen4MoeForConditionalGeneration"]})
    )
    ds_dir = tmp_path / "deepseek-v41"
    ds_dir.mkdir()
    (ds_dir / "config.json").write_text(
        json.dumps({"model_type": "deepseek_v41", "architectures": ["DeepseekV41ForCausalLM"]})
    )

    rt21 = _v2_1_runtime()
    rt20 = _v2_0_runtime()

    # Default / auto omits --hicache-gb so 2.1.0 enables Auto Premix L2 State Pool.
    argv_auto = engine.build_argv(_base_profile(str(qwen_dir)), rt21, 8000, None)
    assert "--hicache-gb" not in argv_auto

    # Explicit off passes --hicache-gb 0 on 2.1.0, omitted on 2.0.x.
    argv_off_21 = engine.build_argv(_base_profile(str(qwen_dir), hicache_mode="off", hicache_gb=0.0), rt21, 8000, None)
    idx = argv_off_21.index("--hicache-gb")
    assert argv_off_21[idx + 1] == "0"

    argv_off_20 = engine.build_argv(_base_profile(str(qwen_dir), runtime_id="rt-201", hicache_mode="off", hicache_gb=0.0), rt20, 8000, None)
    assert "--hicache-gb" not in argv_off_20

    # Manual GiB passes exact float on both 2.1.0 and 2.0.x.
    argv_manual = engine.build_argv(_base_profile(str(qwen_dir), hicache_mode="manual", hicache_gb=32.0), rt21, 8000, None)
    idx = argv_manual.index("--hicache-gb")
    assert argv_manual[idx + 1] == "32.0"

    # DeepSeek-V4.1 allows --hicache-gb on 2.1.0 (State-Only L2) but remains blocked on 2.0.x.
    argv_ds_21 = engine.build_argv(_base_profile(str(ds_dir), hicache_mode="manual", hicache_gb=16.0), rt21, 8000, None)
    assert "--hicache-gb" in argv_ds_21
    argv_ds_20 = engine.build_argv(_base_profile(str(ds_dir), runtime_id="rt-201", hicache_mode="manual", hicache_gb=16.0), rt20, 8000, None)
    assert "--hicache-gb" not in argv_ds_20


def test_prefill_lane_qsa_mmproj_l3_and_force_usage_flags(tmp_path: Path):
    model_dir = tmp_path / "flash-next"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(json.dumps({"model_type": "qwen4_exp"}))
    mmproj_file = tmp_path / "mmproj-f16.gguf"
    mmproj_file.write_bytes(b"GGUF")
    rt21 = _v2_1_runtime()

    # Default keeps Mini-PD off (neither --prefill-lane nor --compact-prefill-lane).
    argv_default = engine.build_argv(_base_profile(str(model_dir)), rt21, 8000, None)
    assert "--prefill-lane" not in argv_default
    assert "--compact-prefill-lane" not in argv_default
    assert "--qsa-index" not in argv_default

    # Standard opt-in Mini-PD + QSA sharding + L3 NVMe + mmproj + force-include-usage.
    argv_opt = engine.build_argv(
        _base_profile(
            str(model_dir),
            prefill_lane=True,
            qsa_index="sharded-fp16",
            l3_nvme_gb=64.0,
            mmproj_path=str(mmproj_file),
            force_include_usage=True,
        ),
        rt21,
        8000,
        None,
    )
    assert "--prefill-lane" in argv_opt
    assert "--compact-prefill-lane" not in argv_opt
    assert argv_opt[argv_opt.index("--qsa-index") + 1] == "sharded-fp16"
    assert argv_opt[argv_opt.index("--l3-nvme-gb") + 1] == "64.0"
    assert argv_opt[argv_opt.index("--mmproj") + 1] == str(mmproj_file)
    assert "--force-include-usage" in argv_opt

    # Compact Mini-PD takes precedence over standard prefill_lane.
    argv_compact = engine.build_argv(
        _base_profile(str(model_dir), compact_prefill_lane=True, prefill_lane=True),
        rt21,
        8000,
        None,
    )
    assert "--compact-prefill-lane" in argv_compact
    assert "--prefill-lane" not in argv_compact

    # Structured ownership prevents duplicate manual extra_args.
    for owned_flag in ("--prefill-lane", "--qsa-index", "--mmproj", "--l3-nvme-gb", "--force-include-usage"):
        with pytest.raises(ValueError):
            Profile.model_validate(_base_profile(str(model_dir), extra_args=[owned_flag]))


def test_adopt_parses_v210_cli_flags():
    args, extra = adopt._parse_v2_serve_args(
        [
            "--model",
            "/models/qwen4",
            "--tp",
            "4",
            "--hicache-gb",
            "0",
            "--prefill-lane",
            "--qsa-index",
            "sharded-fp16",
            "--mmproj",
            "/models/mmproj.gguf",
            "--l3-nvme-gb",
            "32",
            "--force-include-usage",
        ]
    )
    assert args.hicache_gb == 0.0
    assert args.prefill_lane is True
    assert args.qsa_index == "sharded-fp16"
    assert args.mmproj == "/models/mmproj.gguf"
    assert args.l3_nvme_gb == 32.0
    assert args.force_include_usage is True
    assert extra == []

    args_auto, _ = adopt._parse_v2_serve_args(["--model", "/models/qwen4", "--tp", "4"])
    assert args_auto.hicache_gb is None


def test_preflight_native_v2_reads_host_kv_and_prefix_state(monkeypatch, tmp_path: Path):
    model_dir = tmp_path / "flash"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(json.dumps({"model_type": "qwen4_exp"}))
    plan_payload = {
        "max_context": 262144,
        "max_concurrency": 16,
        "kv_codec": "fp16",
        "dcp_size": 1,
        "vram": {"kv_capacity_tokens": 853000},
        "host_kv": {
            "mode": "unified_active_sparse",
            "total_host_ram_bytes": 32 * 1024**3,
            "total_capacity_tokens": 2060000,
            "l1_hot_capacity_tokens": 380000,
            "kv_replica_group_size": 1,
        },
        "prefix_state": {
            "kind": "gdn",
            "l1_gpu_slots": 48,
            "l2_host_slots": 512,
            "l2_auto_enabled": False,
        },
    }
    captured_argv: list[str] = []

    def fake_run(argv, **kwargs):
        captured_argv.extend(argv)
        return SimpleNamespace(returncode=0, stdout=json.dumps(plan_payload), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = engine._preflight_native_v2(
        str(model_dir),
        _v2_1_runtime(),
        tensor_parallel_size=4,
        hicache_gb=32.0,
        hicache_mode="manual",
        qsa_index="sharded-fp16",
    )
    assert res["supported"] is True
    assert res["kv_capacity_tokens"] == 2060000
    assert res["gpu_kv_capacity_tokens"] == 853000
    assert res["host_kv"]["mode"] == "unified_active_sparse"
    assert res["prefix_state"]["l2_host_slots"] == 512
    assert "--hicache-gb" in captured_argv
    assert "--qsa-index" in captured_argv


def test_multi_arch_backend_lib_discovery_and_availability(monkeypatch, tmp_path: Path):
    bundle = tmp_path / "1catrt-2.1.0-sm86"
    (bundle / "bin").mkdir(parents=True)
    (bundle / "lib").mkdir(parents=True)
    binary = bundle / "bin" / "onecat"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    sm86_lib = bundle / "lib" / "lib1cat_sm86.so"
    sm86_lib.write_bytes(b"\x7fELF")

    assert runtime_environment.find_native_v2_backend_libs(bundle / "lib") == [sm86_lib]
    assert runtimes._find_native_v2_lib_dir(binary) == str((bundle / "lib").resolve())
    dirs = runtime_environment._native_v2_lib_dirs(
        {"kind": "native_v2", "binary_path": str(binary)}
    )
    assert str((bundle / "lib").resolve()) in dirs

    monkeypatch.setattr(runtime_releases.platform, "system", lambda: "Linux")
    monkeypatch.setattr(runtime_releases.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(runtime_releases, "glibc_incompatibility", lambda _rel: None)

    release_sm86 = {
        "runtime_kind": "native_v2",
        "platforms": ["linux_x86_64"],
        "compute_capabilities": [[7, 0], [8, 0], [8, 6]],
        "problems": [],
    }
    assert runtime_releases.availability(release_sm86, [{"compute_capability": [8, 6]}]) == []
    assert runtime_releases.availability(release_sm86, [{"compute_capability": [8, 0]}]) == []
    assert runtime_releases.availability(release_sm86, [{"compute_capability": [6, 1]}]) != []


def test_lifecycle_probe_health_detects_stalled_503():
    class FakeResp:
        def __init__(self, status_code: int, body: dict):
            self.status_code = status_code
            self._body = body
            self.is_success = 200 <= status_code < 300

        def json(self):
            return self._body

    class FakeClient:
        def get(self, url: str, headers=None):
            if url.endswith("/ready"):
                return FakeResp(503, {"status": "stalled", "ready": False})
            return FakeResp(503, {"status": "stalled"})

    ok, reason = lifecycle.probe_health(
        {"port": 8000, "api_key": "", "profile": {"served_model_name": "m"}},
        client=FakeClient(),
    )
    assert ok is False
    assert reason == "stalled"


def test_catalog_capabilities_210_flags_gguf_mmproj_and_muse_vision(tmp_path: Path):
    rt21 = _v2_1_runtime()
    db.put("runtimes", rt21["id"], rt21)

    gguf = tmp_path / "gemma4-q4.gguf"
    gguf.write_bytes(b"GGUF")
    mmproj = tmp_path / "mmproj-gemma4-f16.gguf"
    mmproj.write_bytes(b"GGUF")

    caps_gguf = catalog.capabilities(str(gguf), rt21["id"])
    assert caps_gguf["supports_hicache_auto"] is True
    assert caps_gguf["supports_prefill_lane_opt_in"] is True
    assert caps_gguf["supports_mmproj"] is True
    assert str(mmproj.resolve()) in caps_gguf["detected_mmproj_files"]
    assert caps_gguf["vision"] is True

    muse_dir = tmp_path / "muse-pack"
    muse_dir.mkdir()
    (muse_dir / "rank0.1cw").write_bytes(b"1CW")
    (muse_dir / "pack_meta.json").write_text(
        json.dumps({"model_family": "muse_glimmer", "has_dflash2": True, "has_vision": True})
    )
    caps_muse = catalog.capabilities(str(muse_dir), rt21["id"])
    assert caps_muse["vision"] is True
    assert caps_muse["max_images"] == 4


def test_creative_runtime_ordering_prefers_default_and_newest():
    from onecat.creative.api import _ordered_creative_runtimes

    db.put(
        "runtimes",
        "aaa-older-201",
        {
            "id": "aaa-older-201",
            "name": "1CatRT 2.0.1",
            "kind": "native_v2",
            "validated": True,
            "capabilities": {"engine_version": "2.0.1", "h3_image_serve": True},
        },
    )
    db.put(
        "runtimes",
        "zzz-newer-210",
        {
            "id": "zzz-newer-210",
            "name": "1CatRT 2.1.0",
            "kind": "native_v2",
            "validated": True,
            "capabilities": {"engine_version": "2.1.0", "h3_image_serve": True},
        },
    )
    ordered = _ordered_creative_runtimes(lambda r: (r.get("capabilities") or {}).get("h3_image_serve"))
    assert [r["id"] for r in ordered] == ["zzz-newer-210", "aaa-older-201"]

    settings = db.settings()
    settings["default_runtime_id"] = "aaa-older-201"
    db.put("settings", "main", settings)
    ordered_default = _ordered_creative_runtimes(
        lambda r: (r.get("capabilities") or {}).get("h3_image_serve")
    )
    assert ordered_default[0]["id"] == "aaa-older-201"

