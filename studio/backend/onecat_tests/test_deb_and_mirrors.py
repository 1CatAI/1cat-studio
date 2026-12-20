# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Tests for domestic runtime mirrors, bundled Python reuse, and Ubuntu .deb packaging."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest
import requests
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from onecat import db, jobs, runtimes, update_protocol, updates
from onecat import runtime_releases as releases

ROOT = Path(__file__).resolve().parents[3]


def _load_script(name: str):
    path = ROOT / "studio" / "scripts" / name
    spec = importlib.util.spec_from_file_location(name.replace("-", "_").removesuffix(".py"), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_signed_domestic_runtime_catalog_verification():
    key = Ed25519PrivateKey.generate()
    pub = base64.b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()
    sha = "b86bb78787c08dcd686bf69d75898732cff698fd46a8eb48b36700eca4f4ffe1"
    name = "1cat_vllm-1.5.5+cu128-cp312-cp312-linux_x86_64.whl"
    payload = {
        "format": releases.MIRROR_CATALOG_FORMAT,
        "key_id": "test-key",
        "items": [
            {
                "id": "mirror-1.5.5-0123456789ab",
                "version": "1.5.5",
                "cuda": "12.8",
                "torch": "2.10.0",
                "assets": [
                    {
                        "name": name,
                        "url": f"https://github.com/1CatAI/1Cat-vLLM/releases/download/v1.5.5/{name}",
                        "mirror_url": f"http://211.154.19.149:8089/onecat/runtimes/{name}",
                        "sha256": sha,
                        "bytes": 202345401,
                    }
                ],
            }
        ],
    }
    payload["signature"] = base64.b64encode(key.sign(update_protocol.canonical(payload))).decode()

    verified = releases.verify_mirror_catalog(payload, keys={"test-key": pub})
    assert len(verified) == 1
    assert verified[0]["version"] == "1.5.5"
    assert verified[0]["source"] == "mirror"
    assert releases.wheel_download_urls(verified[0]["assets"][0])[0].startswith(
        "http://211.154.19.149:8089/"
    )

    tampered = json.loads(json.dumps(payload))
    tampered["items"][0]["assets"][0]["mirror_url"] = "http://evil.example/" + name
    with pytest.raises(ValueError, match="signature"):
        releases.verify_mirror_catalog(tampered, keys={"test-key": pub})


def test_wheel_download_fallback_and_pip_mirror_fallback(state, tmp_path, monkeypatch):
    db.put(
        "jobs",
        "j1",
        {"id": "j1", "kind": "install_runtime", "state": "running", "payload": {}, "cancel_requested": False},
    )
    job = jobs.Job("j1")
    asset = {
        "name": "1cat_vllm-1.5.5+cu128-cp312-cp312-linux_x86_64.whl",
        "url": "https://github.com/1CatAI/1Cat-vLLM/releases/download/v1.5.5/1cat_vllm-1.5.5+cu128-cp312-cp312-linux_x86_64.whl",
        "mirror_url": "http://211.154.19.149:8089/onecat/runtimes/1cat_vllm-1.5.5+cu128-cp312-cp312-linux_x86_64.whl",
        "sha256": "a" * 64,
    }
    attempted = []

    def fake_download(j, url, target, sha):
        attempted.append(url)
        if len(attempted) == 1:
            raise requests.ConnectionError("mirror timeout")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"ok")

    monkeypatch.setattr(runtimes, "download_file", fake_download)
    monkeypatch.setenv("ONECAT_RUNTIME_RELEASE_PROXY", "https://ghfast.top")
    runtimes.download_asset_with_fallback(job, asset, tmp_path / asset["name"])
    assert attempted == [asset["mirror_url"], "https://ghfast.top/" + asset["url"]]

    # Pip mirror failover: first domestic mirror fails, second succeeds.
    pip_calls = []

    def fake_run(j, argv, **kwargs):
        pip_calls.append(argv)
        if len(pip_calls) == 1:
            raise RuntimeError("mirror 503")

    monkeypatch.setattr(runtimes, "run_command", fake_run)
    runtimes.run_pip_with_mirrors(
        job,
        ["uv", "pip", "install", "torch==2.10.0+cu128"],
        ["https://mirrors.nju.edu.cn/pytorch/whl/cu128", "https://download.pytorch.org/whl/cu128"],
        env={},
        cwd=tmp_path,
        stage="installing_torch",
    )
    assert pip_calls[0][-1] == "https://mirrors.nju.edu.cn/pytorch/whl/cu128"
    assert pip_calls[1][-1] == "https://download.pytorch.org/whl/cu128"


def test_find_bundled_python_reuses_local_standalone_tree(tmp_path, monkeypatch):
    dist = tmp_path / "cpython-3.12.13-linux"
    py = dist / "bin" / "python3.12"
    py.parent.mkdir(parents=True)
    py.write_text("#!/bin/sh\n")
    py.chmod(0o755)
    monkeypatch.setenv("ONECAT_BUNDLED_PYTHON_DIR", str(tmp_path))
    assert runtimes.find_bundled_python("3.12") == py


def test_build_deb_stages_and_packs_valid_archive(tmp_path):
    build_deb = _load_script("build-deb.py")

    # Create a minimal fake package.py bundle layout
    bundle = tmp_path / "bundle"
    orig_prefix = "/tmp/fake-build-base"
    py_bin = bundle / "python" / "cpython-3.12.13" / "bin" / "python3.12"
    py_bin.parent.mkdir(parents=True)
    py_bin.write_text("#!/bin/sh\n")
    py_bin.chmod(0o755)
    env_bin = bundle / "env" / "bin"
    env_bin.mkdir(parents=True)
    (bundle / "env" / "pyvenv.cfg").write_text(f"home = {orig_prefix}/python/cpython-3.12.13/bin\n")
    (env_bin / "python").symlink_to(py_bin)
    script = env_bin / "uvicorn"
    script.write_text(f"#!{orig_prefix}/env/bin/python\nprint('ok')\n")
    script.chmod(0o755)
    (bundle / "uv").write_text("#!/bin/sh\n")
    (bundle / "uv").chmod(0o755)
    (bundle / "studio" / "backend" / "onecat").mkdir(parents=True)
    (bundle / "studio" / "frontend" / "dist").mkdir(parents=True)
    (bundle / "scripts").mkdir(parents=True)
    (bundle / "manifest.json").write_text(
        json.dumps(
            {
                "format": "onecat-studio-linux-v1",
                "version": "0.5.2-abcdef1234",
                "sequence": 1764660000,
                "original_prefix": orig_prefix,
                "python_home": "python/cpython-3.12.13",
            }
        )
    )

    pkg_root = tmp_path / "pkg"
    meta = build_deb.stage_deb_tree(bundle, pkg_root, arch="amd64")
    assert meta["deb_version"] == "0.5.2+1764660000.abcdef1234"
    assert (pkg_root / "opt/onecat-studio/env/pyvenv.cfg").read_text().startswith(
        "home = /opt/onecat-studio/"
    )
    assert "/opt/onecat-studio/env/bin/python" in (pkg_root / "opt/onecat-studio/env/bin/uvicorn").read_text()
    assert json.loads((pkg_root / "opt/onecat-studio/manifest.json").read_text())["install_method"] == "deb"
    unit_text = (pkg_root / "lib/systemd/system/onecat-studio.service").read_text()
    assert "KillMode=process" in unit_text
    assert "PYTHONPATH=/opt/onecat-studio/studio/backend" in unit_text
    assert "/etc/default/onecat-studio" in (pkg_root / "DEBIAN/conffiles").read_text()
    assert (pkg_root / "usr/bin/onecat-studio").is_file()
    assert (pkg_root / "usr/share/applications/onecat-studio.desktop").is_file()

    # Validate shell syntax of all generated scripts.
    for sh_file in (
        pkg_root / "DEBIAN/postinst",
        pkg_root / "DEBIAN/prerm",
        pkg_root / "DEBIAN/postrm",
        pkg_root / "opt/onecat-studio/run",
        pkg_root / "usr/bin/onecat-studio",
    ):
        res = subprocess.run(["bash", "-n", str(sh_file)], capture_output=True, text=True)
        assert res.returncode == 0, f"{sh_file.name}: {res.stderr}"

    deb_out = tmp_path / "onecat-studio_0.5.2-abcdef1234_amd64.deb"
    build_deb.pack_deb(pkg_root, deb_out)
    raw = deb_out.read_bytes()
    assert raw.startswith(b"!<arch>\n")
    assert b"debian-binary" in raw[:128]
    assert b"control.tar." in raw
    assert b"data.tar." in raw


def test_updates_deb_mode_ota_with_signed_manifest_and_helper_gate(tmp_path, monkeypatch):
    import base64
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    from onecat import update_protocol as protocol

    fake_opt = tmp_path / "onecat-studio"
    fake_opt.mkdir()
    (fake_opt / "manifest.json").write_text(
        json.dumps(
            {
                "format": "onecat-studio-linux-v1",
                "install_method": "deb",
                "version": "0.5.2-abcdef1234",
                "sequence": 100,
            }
        )
    )
    monkeypatch.setattr(updates, "APP_ROOT", fake_opt)
    assert updates.deployment()["mode"] == "deb"
    assert updates.deployment()["version"] == "0.5.2-abcdef1234"

    # Build a freshly signed .deb OTA manifest
    priv = Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(
        priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    ).decode()
    manifest = {
        "format": protocol.FORMAT,
        "package_format": "deb",
        "channel": "stable",
        "version": "0.5.3-1234567890",
        "deb_version": "0.5.3+200.1234567890",
        "display_name": "1Cat Studio 0.5.3",
        "headline": "ColorOS 风格系统更新与动态显存预估",
        "highlights": [{"category": "系统升级", "icon": "sparkles", "title": "一键远程 OTA", "items": ["断点续传", "自动回滚"]}],
        "source_commit": "a" * 40,
        "sequence": 200,
        "url": "http://45.192.107.73:8089/onecat/studio/onecat-studio_0.5.3.deb",
        "mirrors": ["http://156.226.174.161:8089/onecat/studio/onecat-studio_0.5.3.deb"],
        "sha256": "b" * 64,
        "size": 310_000_000,
        "unpacked_size": 860_000_000,
        "target": "linux-x86_64",
        "min_updater": 1,
        "key_id": "test-key",
        "release_date": "2026-12-03T05:00:00Z",
        "notes": "Test notes",
    }
    manifest["signature"] = base64.b64encode(priv.sign(protocol.canonical(manifest))).decode()
    verified = protocol.verify(manifest, keys={"test-key": pub_b64})
    assert verified["package_format"] == "deb"

    monkeypatch.setattr(updates, "fetch", lambda force=False: verified)
    monkeypatch.setattr(updates.protocol, "supported_host", lambda: True)

    # Without updater helper installed, OTA is clearly blocked
    monkeypatch.setattr(updates, "deb_updater_available", lambda force=False: False)
    info_no_helper = updates.check(force=True)
    assert info_no_helper["supported"] is False
    assert info_no_helper["available"] is True
    assert info_no_helper["verified"] is True
    assert ".deb" in (info_no_helper["blocked_reason"] or "")

    # With updater helper installed, OTA is fully enabled
    monkeypatch.setattr(updates, "deb_updater_available", lambda force=False: True)
    info = updates.check(force=True)
    assert info["supported"] is True
    assert info["available"] is True
    assert info["latest_display"] == "0.5.3"
    assert info["current_display"] == "0.5.2"
    assert info["headline"] == "ColorOS 风格系统更新与动态显存预估"
    assert len(info["highlights"]) == 1
    assert info["blocked_reason"] is None


def test_parse_release_detects_pep440_plus_cu128_without_prose_cuda():
    entry = {
        "id": 155,
        "tag_name": "v1.5.5",
        "name": "1Cat-vLLM 1.5.5",
        "draft": False,
        "prerelease": False,
        "published_at": "2026-12-02T04:47:35Z",
        "body": "V100 / SM70 零配置发布。",
        "assets": [
            {
                "id": 555,
                "name": "1cat_vllm-1.5.5+cu128-cp312-cp312-linux_x86_64.whl",
                "browser_download_url": "https://github.com/1CatAI/1Cat-vLLM/releases/download/v1.5.5/1cat_vllm-1.5.5+cu128-cp312-cp312-linux_x86_64.whl",
                "digest": "sha256:" + "b86bb78787c08dcd686bf69d75898732cff698fd46a8eb48b36700eca4f4ffe1",
                "size": 202345401,
            }
        ],
    }
    rows = releases.parse_release(entry)
    assert len(rows) == 1
    assert rows[0]["cuda"] == "12.8"
    assert rows[0]["problems"] == []


def test_local_qwen38_27b_exposes_dflash2_download_capability(tmp_path):
    from onecat import catalog, db

    model_dir = tmp_path / "Qwen3.8-27B-QUASAR-NVFP4"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(
        json.dumps(
            {
                "model_type": "qwen3_5",
                "architectures": ["Qwen3_5ForConditionalGeneration"],
                "text_config": {
                    "model_type": "qwen3_5_text",
                    "hidden_size": 5120,
                    "num_hidden_layers": 64,
                },
            }
        )
    )
    runtime_id = "rt-155"
    db.put(
        "runtimes",
        runtime_id,
        {
            "id": runtime_id,
            "name": "1Cat-vLLM 1.5.5",
            "validated": True,
            "capabilities": {
                "distributions": {"1cat-vllm": "1.5.5+cu128"},
                "distribution_version": "1.5.5+cu128",
            },
        },
    )
    caps = catalog.capabilities(str(model_dir), runtime_id)
    assert "dflash" in caps["accelerators"]
    assert caps["draft_repo_id"] == "incoai/Qwen3.8-27B-DFlash2"
    assert caps["draft_download_revision"] == "5cfe71fd56ed83d5ca27f04c1345cc7d862bbe4f"
    assert caps["draft_local_path"] is None
    assert (caps["draft_bytes"] or 0) > 3_000_000_000


def test_recommendations_omit_smaller_card_chatter_but_keep_vram_exceedance():
    from onecat import catalog

    devices_16g = [
        {
            "uuid": f"GPU-00000000-0000-0000-0000-00000000000{i}",
            "index": i,
            "compute_capability": [7, 0],
            "memory_total_mib": 16384,
        }
        for i in range(4)
    ]
    qwen27 = catalog.entry("QUASAR-QAT/Qwen3.8-27B-QUASAR-NVFP4")
    notes = catalog.recommendations(qwen27, devices=devices_16g)
    assert not any("验证配置为每卡" in n or "Smaller cards" in n for n in notes)


def test_telemetry_live_stale_window_is_five_seconds():
    import time
    from onecat import telemetry

    telemetry.samples.clear()
    telemetry.samples.append(
        {
            "available": True,
            "timestamp": time.time() - 4.0,
            "monotonic": time.monotonic() - 4.0,
            "gpus": [{"uuid": "GPU-1", "power_w": 50.0, "memory_used_mib": 1000}],
        }
    )
    snap = telemetry.live(["GPU-1"])
    assert snap["stale"] is False
    telemetry.samples.clear()


def test_dynamic_vram_estimator_across_gpu_topologies_and_params():
    from onecat.vram import estimate_vram

    def gpus(count, mib):
        return [
            {
                "uuid": f"GPU-00000000-0000-0000-0000-00000000000{i}",
                "index": i,
                "compute_capability": [7, 0],
                "memory_total_mib": mib,
            }
            for i in range(count)
        ]

    # 1. Qwen3.8-27B NVFP4 on 4x16GB with INT8 KV and 256K -> comfortable ok
    est_4x16 = estimate_vram(
        catalog_id="QUASAR-QAT/Qwen3.8-27B-QUASAR-NVFP4",
        devices=gpus(4, 16384),
        tensor_parallel_size=4,
        max_model_len=262144,
        max_num_seqs=4,
        kv_cache_dtype="int8_per_token_head",
        gpu_memory_utilization=0.80,
    )
    assert est_4x16["status"] == "ok"
    assert 4.5 <= est_4x16["weights_per_gpu_gb"] <= 5.1
    assert est_4x16["kv_pool_per_gpu_gb"] > 5.0
    assert est_4x16["estimated_max_kv_tokens"] > 262144

    # 2. Same model on 4x16GB with DFlash2 -> adds ~0.9 GB/GPU draft weights
    est_dflash = estimate_vram(
        catalog_id="QUASAR-QAT/Qwen3.8-27B-QUASAR-NVFP4",
        devices=gpus(4, 16384),
        tensor_parallel_size=4,
        max_model_len=262144,
        max_num_seqs=4,
        kv_cache_dtype="int8_per_token_head",
        gpu_memory_utilization=0.80,
        speculative_config={"method": "dflash"},
    )
    assert est_dflash["draft_per_gpu_gb"] > 0.7
    assert est_dflash["kv_pool_per_gpu_gb"] < est_4x16["kv_pool_per_gpu_gb"]

    # 3. Same model on 2x16GB at 256K -> overflow (insufficient KV for 256K)
    est_2x16_256k = estimate_vram(
        catalog_id="QUASAR-QAT/Qwen3.8-27B-QUASAR-NVFP4",
        devices=gpus(2, 16384),
        tensor_parallel_size=2,
        max_model_len=262144,
        max_num_seqs=4,
        kv_cache_dtype="auto",
        gpu_memory_utilization=0.80,
    )
    assert est_2x16_256k["status"] == "overflow"

    # 4. Same model on 2x32GB at 256K -> comfortable ok
    est_2x32 = estimate_vram(
        catalog_id="QUASAR-QAT/Qwen3.8-27B-QUASAR-NVFP4",
        devices=gpus(2, 32768),
        tensor_parallel_size=2,
        max_model_len=262144,
        max_num_seqs=4,
        kv_cache_dtype="int8_per_token_head",
        gpu_memory_utilization=0.80,
    )
    assert est_2x32["status"] == "ok"

    # 5. 122B AWQ (76.5 GB) overflows 4x16GB, fits 4x32GB
    est_122b_16g = estimate_vram(
        catalog_id="QuantTrio/Qwen3.5-122B-A10B-AWQ",
        devices=gpus(4, 16384),
        tensor_parallel_size=4,
        max_model_len=32768,
        kv_cache_dtype="int8_per_token_head",
        gpu_memory_utilization=0.80,
    )
    assert est_122b_16g["status"] == "overflow"

    est_122b_32g = estimate_vram(
        catalog_id="QuantTrio/Qwen3.5-122B-A10B-AWQ",
        devices=gpus(4, 32768),
        tensor_parallel_size=4,
        max_model_len=32768,
        kv_cache_dtype="int8_per_token_head",
        gpu_memory_utilization=0.80,
    )
    assert est_122b_32g["status"] == "ok"

    # 6. Inkling-2-Mini Loop architecture calibrated to real 4xV100-16GB measurements:
    #    128K @ 0.88 util fits comfortably, whereas 256K @ 0.85 util honestly flags overflow.
    est_inkling_ok = estimate_vram(
        catalog_id="thinkingmachines/Inkling-2-Mini",
        devices=gpus(4, 16384),
        tensor_parallel_size=4,
        max_model_len=131072,
        max_num_seqs=4,
        kv_cache_dtype="float16",
        gpu_memory_utilization=0.88,
    )
    assert est_inkling_ok["status"] == "ok"
    assert 6.4 <= est_inkling_ok["weights_per_gpu_gb"] <= 7.0
    assert est_inkling_ok["kv_pool_per_gpu_gb"] >= 4.5

    est_inkling_256k = estimate_vram(
        catalog_id="thinkingmachines/Inkling-2-Mini",
        devices=gpus(4, 16384),
        tensor_parallel_size=4,
        max_model_len=262144,
        max_num_seqs=8,
        kv_cache_dtype="float16",
        gpu_memory_utilization=0.85,
    )
    assert est_inkling_256k["status"] == "overflow"

    # 7. Qwen4-35B-A3B-NVFP4 offloads its ~19.1 GiB FP8 PLE N-gram table to host RAM / disk mmap,
    #    so only ~6.37 GiB/GPU of weights stay in VRAM and 4x16GB V100 fits comfortably (~8.7G/16G).
    est_qwen4_4x16 = estimate_vram(
        catalog_id="RadixArk/Qwen4-35B-A3B-NVFP4",
        devices=gpus(4, 16384),
        tensor_parallel_size=4,
        max_model_len=131072,
        max_num_seqs=4,
        kv_cache_dtype="float16",
        gpu_memory_utilization=0.88,
    )
    assert est_qwen4_4x16["status"] == "ok"
    assert 6.0 <= est_qwen4_4x16["weights_per_gpu_gb"] <= 6.7
    assert est_qwen4_4x16["offloaded_weights_gb"] >= 18.5
    assert est_qwen4_4x16["static_per_gpu_gb"] <= 9.5
    assert est_qwen4_4x16["kv_pool_per_gpu_gb"] >= 4.5
    assert "N-gram" in est_qwen4_4x16["advice_zh"]

    # 8. Qwen3.8-Flash-Next-NVFP4 offloads its ~47.7 GiB PLE N-gram shards, fitting on 4x32GB V100.
    est_flash_next_4x32 = estimate_vram(
        catalog_id="RadixArk/Qwen3.8-Flash-Next-NVFP4",
        devices=gpus(4, 32768),
        tensor_parallel_size=4,
        max_model_len=262144,
        max_num_seqs=4,
        kv_cache_dtype="float16",
        gpu_memory_utilization=0.89,
    )
    assert est_flash_next_4x32["status"] == "ok"
    assert est_flash_next_4x32["offloaded_weights_gb"] >= 47.0
    assert 19.0 <= est_flash_next_4x32["weights_per_gpu_gb"] <= 20.5


def test_local_ple_ngram_offload_vram_estimation(tmp_path):
    from onecat.vram import estimate_vram

    model_dir = tmp_path / "Qwen4-35B-A3B-NVFP4"
    model_dir.mkdir()
    # Simulate a local Qwen4 checkpoint config with FP8 PLE N-gram table
    (model_dir / "config.json").write_text(
        json.dumps(
            {
                "architectures": ["Qwen4MoeForConditionalGeneration"],
                "text_config": {
                    "model_type": "qwen4_moe_text",
                    "num_hidden_layers": 40,
                    "num_attention_heads": 16,
                    "num_key_value_heads": 2,
                    "hidden_size": 2048,
                    "head_dim": 256,
                    "layer_types": (["linear_attention"] * 3 + ["full_attention"]) * 10,
                    "linear_num_value_heads": 32,
                    "linear_key_head_dim": 128,
                    "linear_value_head_dim": 128,
                    "ngram_vocab_size_base": 10_000_000,
                    "ple_embed_dim": 2048,
                    "ple_layer_ids": [2],
                },
                "quantization_config": {
                    "config_groups": {
                        "group_1": {
                            "targets": ["model.language_model.layers.1.ple.ple_embedding.ngram_embedding"],
                            "weights": {"num_bits": 8, "type": "float"},
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    # Create sparse 43.64 GiB safetensors file so st_size reflects real checkpoint bytes
    sparse = model_dir / "model.safetensors"
    with sparse.open("wb") as fh:
        fh.truncate(int(43.64 * (1024**3)))

    est = estimate_vram(
        model_path=str(model_dir),
        devices=[{"uuid": f"GPU-{i}", "memory_total_mib": 16384, "compute_capability": [7, 0]} for i in range(4)],
        tensor_parallel_size=4,
        max_model_len=131072,
        max_num_seqs=4,
        kv_cache_dtype="float16",
        gpu_memory_utilization=0.88,
    )
    assert est["status"] == "ok"
    assert est["spec_source"] == "config.json"
    assert 18.8 <= est["offloaded_weights_gb"] <= 19.3
    assert 6.0 <= est["weights_per_gpu_gb"] <= 6.7
    assert est["static_per_gpu_gb"] <= 9.5


def test_inkling2_mini_catalog_and_unified_runtime_ota_protocol():
    from onecat import catalog, update_protocol as protocol

    # Verify Inkling-2-Mini Loop model is in supported catalog with DSpark7 metadata
    inkling = catalog.entry("thinkingmachines/Inkling-2-Mini")
    assert inkling is not None
    assert inkling["family"] == "Inkling-2"
    assert inkling["architecture"] == "Inkling2LoopForConditionalGeneration"
    assert "dspark" in inkling["accelerators"]
    assert inkling["default_speculative_config"]["method"] == "dspark"
    assert inkling["default_speculative_config"]["num_speculative_tokens"] == 7
    support_ids = {row["id"] for row in catalog.directory()["support"]}
    assert "thinkingmachines/Inkling-2-Mini" in support_ids

    # Verify unified Studio + 1Cat-vLLM runtime OTA manifest verification
    priv = Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(
        priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode()
    manifest = {
        "format": protocol.FORMAT,
        "package_format": "deb",
        "channel": "stable",
        "version": "0.6.0-abcdef1234",
        "deb_version": "0.6.0+300.abcdef1234",
        "display_name": "1Cat Studio 0.6.0",
        "headline": "一体化系统 OTA + Loop 架构模型",
        "source_commit": "a" * 40,
        "sequence": 300,
        "url": "http://45.192.107.73:8089/onecat/studio/onecat-studio_0.6.0.deb",
        "mirrors": ["http://156.226.174.161:8089/onecat/studio/onecat-studio_0.6.0.deb"],
        "sha256": "b" * 64,
        "size": 310_000_000,
        "unpacked_size": 860_000_000,
        "target": "linux-x86_64",
        "min_updater": 1,
        "key_id": "test-key",
        "release_date": "2026-12-03T16:00:00Z",
        "notes": "Unified OTA test",
        "runtime": {
            "version": "1.5.5",
            "name": "1Cat-vLLM 1.5.5",
            "url": "http://45.192.107.73:8089/onecat/studio/runtime-1.5.5.tar.gz",
            "mirrors": ["http://156.226.174.161:8089/onecat/studio/runtime-1.5.5.tar.gz"],
            "sha256": "c" * 64,
            "size": 900_000_000,
            "notes": "支持 Inkling-2-Mini Loop 架构与 DSpark7 投机采样",
        },
    }
    manifest["signature"] = base64.b64encode(priv.sign(protocol.canonical(manifest))).decode()
    verified = protocol.verify(manifest, keys={"test-key": pub_b64})
    assert verified["runtime"]["version"] == "1.5.5"
    assert verified["runtime"]["sha256"] == "c" * 64

    # Tampering runtime URL fails signature check
    bad = json.loads(json.dumps(manifest))
    bad["runtime"]["url"] = "http://evil.example/runtime.tar.gz"
    with pytest.raises(ValueError, match="signature"):
        protocol.verify(bad, keys={"test-key": pub_b64})


def test_expanded_catalog_integrity_and_vram_estimation():
    from onecat import catalog
    from onecat.vram import estimate_vram

    entries = catalog.directory()["entries"]
    assert len(entries) >= 47
    assert len({e["id"] for e in entries}) == len(entries)

    required_ids = {
        "unsloth/Qwen3.8-27B-NVFP4",
        "Qwen/Qwen3.8-27B-FP8",
        "cyankiwi/Qwen3.8-27B-AWQ-INT4",
        "local-inference-lab/Qwen3.8-27B-NVFP4-QAD",
        "KenDual3090tiNvlink/Qwen3.8-27B-INT8-W8A16-MTP",
        "RadixArk/DaisyRose-27B-NVFP4",
        "ProCreations/grug-v1.1-qwen-3.8-27b-mtp-awq-int4",
        "cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit",
        "google/gemma-4-31B-it-qat-w4a16-ct",
        "cyankiwi/gemma-4-31B-it-AWQ-8bit",
        "nv-community/Gemma-4-31B-IT-NVFP4",
        "Qwen/Qwen3.6-35B-A3B-FP8",
        "cyankiwi/Qwen3.5-35B-A3B-AWQ-8bit",
        "Ex0bit/Qwen3.6-35B-A3B-PRISM-NVFP4",
        "tclf90/Qwen3.5-27B-Claude-4.6-Opus-Reasoning-Distilled-v2-AWQ",
        "groxaxo/Qwen3.6-27B-OBLITERATED-GPTQ-Pro-selective-4bit-g128",
        "dealignai/Qwen3.8-Flash-Next-CYBERSECURITY-NVFP4",
        "Qwen/Qwen3.8-Flash-Next-FP8",
        "okwinds/Qwen3-30B-A3B-Instruct-2507-Int8-W8A16",
        "okwinds/Qwen3-Coder-30B-A3B-Instruct-Int8-W8A16",
    }
    entry_ids = {e["id"] for e in entries}
    assert required_ids.issubset(entry_ids)

    gpus4x16 = [
        {"uuid": f"GPU-{i}", "index": i, "compute_capability": [7, 0], "memory_total_mib": 16384}
        for i in range(4)
    ]
    for e in entries:
        assert e.get("files"), f"{e['id']} has empty files"
        for f in e["files"]:
            assert len(f["sha256"]) == 64
        if e.get("role") == "target":
            rec = e.get("recommended") or {}
            est = estimate_vram(
                catalog_id=e["id"],
                devices=gpus4x16,
                tensor_parallel_size=min(4, int(rec.get("tensor_parallel_size") or 4)),
                max_model_len=int(rec.get("max_model_len") or 32768),
                max_num_seqs=int(rec.get("max_num_seqs") or 4),
                kv_cache_dtype=rec.get("kv_cache_dtype") or "auto",
                gpu_memory_utilization=float(rec.get("gpu_memory_utilization") or 0.85),
            )
            assert est["weights_per_gpu_gb"] > 0
            assert est["status"] in {"ok", "tight", "overflow"}


def test_flash_next_recommendations_exclude_ple_ngram_offload():
    from onecat import catalog, vram

    gpus4x32 = [
        {"uuid": f"GPU-{i}", "index": i, "compute_capability": [7, 0], "memory_total_mib": 32768}
        for i in range(4)
    ]
    for model_id in (
        "RadixArk/Qwen3.8-Flash-Next-NVFP4",
        "cyankiwi/Qwen3.8-Flash-Next-AWQ-INT4",
        "ukisai/Swift-1.5-Qwen3.8-Flash-Next-W4A16-AWQ",
        "dealignai/Qwen3.8-Flash-Next-CYBERSECURITY-NVFP4",
    ):
        item = catalog.entry(model_id)
        assert item is not None
        recs = catalog.recommendations(item, gpus4x32)
        assert not any("超出本机总显存" in r for r in recs), f"{model_id} falsely warned: {recs}"
        est = vram.estimate_vram(
            catalog_id=model_id,
            devices=gpus4x32,
            tensor_parallel_size=4,
            max_model_len=int((item.get("recommended") or {}).get("max_model_len") or 32768),
            max_num_seqs=4,
            kv_cache_dtype="float16",
            gpu_memory_utilization=0.89,
        )
        assert est["status"] == "ok", f"{model_id} expected ok on 4x32G, got {est}"
        assert est["offloaded_weights_gb"] >= 47.0


def test_qwen4_thinking_support_and_raw_think_tokens(tmp_path):
    from onecat.model_controls import needs_raw_think_tokens, thinking_kwargs, thinking_support

    model_dir = tmp_path / "Qwen4-35B-A3B-NVFP4"
    (model_dir / "tokenizer-compat").mkdir(parents=True)
    (model_dir / "tokenizer-compat" / "chat_template.jinja").write_text(
        "{%- set enable_thinking = enable_thinking | default(none) -%}\n"
        "{%- if reasoning_effort is not none and reasoning_effort not in ('xhigh', 'high', 'low', 'off') -%}\n"
        "{%- set preserve_thinking = preserve_thinking | default(true) -%}\n",
        encoding="utf-8",
    )
    (model_dir / "tokenizer_config.json").write_text(
        json.dumps(
            {
                "added_tokens_decoder": {
                    "248068": {"content": "<think>", "special": True},
                    "248069": {"content": "</think>", "special": True},
                }
            }
        ),
        encoding="utf-8",
    )
    profile = {"model_path": str(model_dir)}
    support = thinking_support(profile)
    assert support["supported"] is True
    assert support["efforts"] == ["low", "high", "xhigh"]
    assert support["default_effort"] == "high"
    assert support["preserve_thinking"] is True
    assert needs_raw_think_tokens(profile) is True
    assert thinking_kwargs(profile, False, "high") == {"enable_thinking": False}
    assert thinking_kwargs(profile, True, "low") == {
        "enable_thinking": True,
        "preserve_thinking": False,
        "reasoning_effort": "low",
    }


def test_build_deb_stages_hicolor_icons_and_appstream_metainfo(tmp_path):
    import importlib.util

    build_deb_path = (
        Path(__file__).resolve().parents[2] / "scripts" / "build-deb.py"
    )
    spec = importlib.util.spec_from_file_location("build_deb_mod", build_deb_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    bundle = tmp_path / "bundle"
    (bundle / "python" / "cpython-3.12" / "bin").mkdir(parents=True)
    py_bin = bundle / "python" / "cpython-3.12" / "bin" / "python3.12"
    py_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    py_bin.chmod(0o755)
    (bundle / "env" / "bin").mkdir(parents=True)
    (bundle / "manifest.json").write_text(
        json.dumps(
            {
                "format": "onecat-studio-linux-v1",
                "version": "0.7.2-deadbeef00",
                "sequence": 1796390000,
                "original_prefix": str(bundle),
                "python_home": "python/cpython-3.12",
            }
        ),
        encoding="utf-8",
    )
    pkg_root = tmp_path / "pkg"
    mod.stage_deb_tree(bundle, pkg_root)

    for sz in (48, 64, 128, 256, 512):
        icon = pkg_root / f"usr/share/icons/hicolor/{sz}x{sz}/apps/onecat-studio.png"
        assert icon.is_file() and icon.stat().st_size > 1000
    assert (pkg_root / "usr/share/pixmaps/onecat-studio.png").is_file()
    metainfo = pkg_root / "usr/share/metainfo/ai.1cat.studio.metainfo.xml"
    assert metainfo.is_file()
    xml = metainfo.read_text(encoding="utf-8")
    assert "<name>1Cat Studio</name>" in xml
    assert "<name>1CatAI</name>" in xml
    assert "<icon type=\"stock\">onecat-studio</icon>" in xml
    assert "<launchable type=\"desktop-id\">onecat-studio.desktop</launchable>" in xml


def test_model_remove_deletes_managed_files_cleans_profiles_and_protects_imports(state, tmp_path):
    import pytest
    from onecat import db, models

    managed_root = tmp_path / "managed-models"
    managed_model = managed_root / "Qwen4-35B-A3B-NVFP4"
    managed_model.mkdir(parents=True)
    (managed_model / "weights.bin").write_bytes(b"x" * 4096)

    external_model = tmp_path / "user-owned-model"
    external_model.mkdir(parents=True)
    (external_model / "weights.bin").write_bytes(b"y" * 2048)

    s = db.settings()
    s["model_directory"] = str(managed_root)
    db.put("settings", "main", s)

    db.put(
        "models",
        "m-managed",
        {
            "id": "m-managed",
            "name": "Qwen4-35B-A3B-NVFP4",
            "path": str(managed_model),
            "source": "modelscope",
            "bytes": 4096,
            "quantization": "nvfp4",
        },
    )
    db.put(
        "profiles",
        "p-managed",
        {
            "id": "p-managed",
            "name": "Qwen4 Default",
            "model_path": str(managed_model),
        },
    )
    db.put(
        "models",
        "m-local",
        {
            "id": "m-local",
            "name": "Local Model",
            "path": str(external_model),
            "source": "local",
            "bytes": 2048,
            "quantization": "fp16",
        },
    )

    assert models.can_delete_files(db.get("models", "m-managed")) is True
    assert models.can_delete_files(db.get("models", "m-local")) is False

    # Running model cannot be deleted
    db.put("engine", "active", {"state": "ready", "profile": {"model_path": str(managed_model)}})
    with pytest.raises(ValueError, match="Stop this model"):
        models.remove("m-managed", remove_files=True)

    # Once stopped, deleting with remove_files=True removes files and orphaned profile
    db.put("engine", "active", {"state": "stopped"})
    res = models.remove("m-managed", remove_files=True)
    assert res["ok"] is True
    assert res["removed_files"] is True
    assert res["freed_bytes"] == 4096
    assert not managed_model.exists()
    assert db.get("models", "m-managed") is None
    assert db.get("profiles", "p-managed") is None

    # External user-owned model refuses remove_files=True, allows entry removal
    with pytest.raises(ValueError, match="user-owned"):
        models.remove("m-local", remove_files=True)
    res_local = models.remove("m-local", remove_files=False)
    assert res_local["removed_files"] is False
    assert external_model.exists()
    assert db.get("models", "m-local") is None


def test_dynamic_port_fallback_and_runtime_state(tmp_path):
    import socket
    import pytest
    from onecat.__main__ import (
        _remove_runtime_state,
        _write_runtime_state,
        bind_available_socket,
    )

    # Occupy an ephemeral port on 127.0.0.1 and verify bind_available_socket falls back cleanly.
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    busy_port = blocker.getsockname()[1]
    try:
        with pytest.raises(OSError):
            bind_available_socket("127.0.0.1", busy_port, allow_fallback=False)

        sock, chosen_port = bind_available_socket("127.0.0.1", busy_port, allow_fallback=True)
        try:
            assert chosen_port != busy_port
            assert chosen_port > 0
        finally:
            sock.close()
    finally:
        blocker.close()

    state_file = tmp_path / "server.json"
    _write_runtime_state([state_file], {"pid": 12345, "port": chosen_port})
    assert json.loads(state_file.read_text(encoding="utf-8"))["port"] == chosen_port
    _remove_runtime_state([state_file], expected_pid=99999)
    assert state_file.exists()
    _remove_runtime_state([state_file], expected_pid=12345)
    assert not state_file.exists()


def test_download_disk_headroom_and_incomplete_cleanup(state, tmp_path, monkeypatch):
    import shutil
    from collections import namedtuple
    import pytest
    from onecat import db, models

    managed = tmp_path / "models"
    managed.mkdir()
    s = db.settings()
    s["model_directory"] = str(managed)
    db.put("settings", "main", s)

    # Mock 10 GiB free: an 8 GiB remaining download fails because 8 + 4 GiB reserve = 12 GiB > 10 GiB
    Usage = namedtuple("Usage", ["total", "used", "free"])
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: Usage(100 * 1024**3, 90 * 1024**3, 10 * 1024**3))
    with pytest.raises(ValueError, match="磁盘可用空间不足"):
        models.check_download_disk_space(managed, 8 * 1024**3)
    # 5 GiB remaining + 4 GiB reserve = 9 GiB <= 10 GiB -> passes!
    models.check_download_disk_space(managed, 5 * 1024**3)

    # Partial incomplete download directory detection & cleanup
    partial_dir = managed / "dealignai--Qwen3.8-Flash-Next-CYBERSECURITY-NVFP4--eee091070baa"
    partial_dir.mkdir()
    (partial_dir / "model.safetensors.incomplete").write_bytes(b"z" * 8192)
    assert models.incomplete_download_bytes("dealignai/Qwen3.8-Flash-Next-CYBERSECURITY-NVFP4") == 8192

    # Active download blocks cleanup
    db.put(
        "jobs",
        "j-active",
        {
            "id": "j-active",
            "kind": "download_model",
            "state": "running",
            "payload": {"repo_id": "dealignai/Qwen3.8-Flash-Next-CYBERSECURITY-NVFP4"},
        },
    )
    with pytest.raises(ValueError, match="正在下载中"):
        models.remove_incomplete_download("dealignai/Qwen3.8-Flash-Next-CYBERSECURITY-NVFP4")

    # Failed download allows one-click cleanup
    db.patch("jobs", "j-active", {"state": "failed"})
    res = models.remove_incomplete_download("dealignai/Qwen3.8-Flash-Next-CYBERSECURITY-NVFP4")
    assert res == {"ok": True, "removed_dirs": 1, "freed_bytes": 8192}
    assert not partial_dir.exists()
    assert models.incomplete_download_bytes("dealignai/Qwen3.8-Flash-Next-CYBERSECURITY-NVFP4") == 0


def test_agent_workspace_guards_and_truncated_html_tracking(state, tmp_path, monkeypatch):
    from pathlib import Path
    from onecat import db
    from onecat.agent import projects, tasks
    from onecat.config import state_root

    root_dir = state_root().resolve()
    assert projects.is_forbidden_workspace(root_dir) is True
    assert projects.is_forbidden_workspace(root_dir.parent) is True
    assert projects.is_forbidden_workspace(root_dir / "models") is True
    ws_dir = projects.default_workspaces_dir()
    assert projects.is_forbidden_workspace(ws_dir) is False
    sub_proj = ws_dir / "demo-site"
    sub_proj.mkdir(parents=True, exist_ok=True)
    assert projects.is_forbidden_workspace(sub_proj) is False

    # Legacy workspace pointing to state_root() skips internal models/cache/db dirs
    (root_dir / "models" / "big").mkdir(parents=True, exist_ok=True)
    (root_dir / "models" / "big" / "w.bin").write_bytes(b"123")
    (root_dir / "site").mkdir(parents=True, exist_ok=True)
    (root_dir / "site" / "index.html").write_text("<h1>Hello</h1>", encoding="utf-8")
    db.put("agent_projects", "legacy-root", {"id": "legacy-root", "name": "legacy", "path": str(root_dir)})
    listed = projects.files("legacy-root")
    paths = [item["path"] for item in listed["items"]]
    assert "site/index.html" in paths
    assert not any(p.startswith("models/") or p.startswith("onecat.db") for p in paths)

    # Even in a genuinely truncated (>2,000 files) workspace, a newly written HTML file is captured in changes!
    huge = tmp_path / "huge-repo"
    huge.mkdir()
    for i in range(2005):
        (huge / f"a_{i:04d}.txt").write_text("x", encoding="utf-8")
    db.put("agent_projects", "huge-id", {"id": "huge-id", "name": "huge", "path": str(huge)})
    record = {"id": "task-1", "project_id": "huge-id", "current_turn": 1, "items": []}
    run = tasks.Run(record, {"id": "huge-id", "path": str(huge)}, "build site")
    run.snapshot_files()
    assert run.baseline_truncated is True
    # Agent creates z_site/index.html (alphabetically well past the 2,000-file walk cap)
    (huge / "z_site").mkdir()
    (huge / "z_site" / "index.html").write_text("<html><body>Starfield</body></html>", encoding="utf-8")
    run.record_touched_input({"file_path": "z_site/index.html"})
    result = run.file_changes()
    assert result["files_truncated"] is True
    assert any(c["path"] == "z_site/index.html" and c["kind"] == "added" for c in result["changes"])







