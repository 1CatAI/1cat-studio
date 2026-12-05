# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import json

from onecat import catalog, db, engine, models, mtp_profiles, runtime_releases, vram
from onecat.schemas import Profile


def _make_qwen4_checkpoint(folder, *, with_mtp=True):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "config.json").write_text(
        json.dumps(
            {
                "architectures": ["Qwen4MoeForConditionalGeneration"],
                "model_type": "qwen4_moe",
                "text_config": {
                    "model_type": "qwen4_moe_text",
                    "num_hidden_layers": 40,
                    "num_attention_heads": 16,
                    "num_key_value_heads": 2,
                    "hidden_size": 2048,
                    "head_dim": 256,
                    "vocab_size": 248320,
                    "layer_types": (["linear_attention"] * 3 + ["full_attention"]) * 10,
                    "linear_num_value_heads": 32,
                    "linear_key_head_dim": 128,
                    "linear_value_head_dim": 128,
                    "ngram_vocab_size_base": 10_000_000,
                    "ple_embed_dim": 2048,
                    "ple_layer_ids": [2],
                    "mtp_num_hidden_layers": 1 if with_mtp else 0,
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
    weight_map = {"model.language_model.layers.0.weight": "model-00001.safetensors"}
    if with_mtp:
        weight_map["mtp.layers.0.weight"] = "model-00002.safetensors"
        (folder / "model-00002.safetensors").write_bytes(b"mtp")
    (folder / "model.safetensors.index.json").write_text(
        json.dumps({"weight_map": weight_map}), encoding="utf-8"
    )
    with (folder / "model-00001.safetensors").open("wb") as fh:
        fh.truncate(int(43.6 * (1024**3)))


def _make_qwen4_dflash_draft(folder):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "config.json").write_text(
        json.dumps(
            {
                "hidden_size": 2048,
                "vocab_size": 248320,
                "num_hidden_layers": 5,
                "model_type": "qwen3",
                "dflash_config": {"block_size": 8, "target_layer_ids": [19, 23, 27, 31, 35]},
            }
        ),
        encoding="utf-8",
    )
    (folder / "model.safetensors").write_bytes(b"dflash")


def test_qwen4_catalog_entries_and_manifests():
    nv = catalog.entry("RadixArk/Qwen4-35B-A3B-NVFP4")
    fp8 = catalog.entry("Qwen/Qwen4-35B-A3B-FP8")
    draft = catalog.entry("RadixArk/Qwen4-35B-A3B-DFlash2")
    assert nv and fp8 and draft
    assert nv["accelerators"] == ["mtp", "dflash"]
    assert fp8["accelerators"] == ["mtp", "dflash"]
    assert nv["draft_repo_id"] == "RadixArk/Qwen4-35B-A3B-DFlash2"
    assert fp8["draft_repo_id"] == "RadixArk/Qwen4-35B-A3B-DFlash2"
    assert draft["role"] == "draft"
    assert len(fp8["files"]) == 55
    assert len(draft["files"]) == 5
    assert all(len(f["sha256"]) == 64 for f in fp8["files"] + draft["files"])


def test_qwen4_moe_uses_mtp4_not_flash_next_adaptive_mtp5(tmp_path):
    model_dir = tmp_path / "Qwen4-35B-A3B-NVFP4"
    _make_qwen4_checkpoint(model_dir)
    runtime = {"validated": True, "release": {"version": "1.6.1"}}
    spec = mtp_profiles.family_mtp(runtime, model_dir)
    assert spec == {
        "method": "mtp",
        "num_speculative_tokens": 4,
        "draft_sample_method": "greedy",
        "attention_backend": "FLASH_ATTN_V100",
        "use_local_argmax_reduction": True,
    }


def test_local_qwen4_draft_role_capabilities_and_ple_argv(client, tmp_path):
    target_dir = tmp_path / "Qwen4-35B-A3B-NVFP4"
    draft_dir = tmp_path / "Qwen4-35B-A3B-DFlash2"
    _make_qwen4_checkpoint(target_dir)
    _make_qwen4_dflash_draft(draft_dir)

    draft_rec = models.inspect_model(str(draft_dir))
    assert draft_rec["role"] == "draft"
    target_rec = models.inspect_model(str(target_dir))
    assert target_rec["role"] == "target"

    rt = {
        "id": "rt-161",
        "name": "1Cat-vLLM 1.6.1",
        "python_path": "/venv/bin/python",
        "validated": True,
        "capabilities": {
            "distribution_version": "1.6.1",
            "prompt_token_details": True,
            "ple_offload": True,
            "serve_flags": ["--ple-offload", "--disable-uvicorn-access-log", "--trust-remote-code"],
            "studio_bridge": {"zero_env_auto_profile": True},
        },
    }
    db.put("runtimes", rt["id"], rt)

    caps = catalog.capabilities(str(target_dir), rt["id"])
    assert caps["has_ple_ngram"] is True
    assert caps["ple_ngram_bytes"] > 18 * 1024**3
    assert caps["ple_offload_supported"] is True
    assert "mtp" in caps["accelerators"]
    assert "dflash" in caps["accelerators"]
    assert caps["draft_repo_id"] == "RadixArk/Qwen4-35B-A3B-DFlash2"
    assert caps["draft_local_path"] == str(draft_dir.resolve())
    assert caps["draft_speculative_config"]["num_speculative_tokens"] == 7

    prof = Profile(
        name="Qwen4 Disk",
        model_path=str(target_dir),
        runtime_id=rt["id"],
        tensor_parallel_size=4,
        ple_offload="disk",
        speculative_config={**caps["draft_speculative_config"], "model": caps["draft_local_path"]},
        extra_args=["--trust-remote-code", "--enable-prompt-tokens-details"],
    ).model_dump()
    catalog.validate_features(prof)
    argv = engine.build_argv(prof, rt, 8000, None)
    idx = argv.index("--ple-offload")
    assert argv[idx + 1] == "disk"
    assert argv.count("--enable-prompt-tokens-details") == 1

    # Auto-profile branch also preserves explicit --ple-offload
    prof_auto = {**prof, "auto_profile": True, "ple_offload": "ram"}
    argv_auto = engine.build_argv(prof_auto, rt, 8000, None)
    assert argv_auto[argv_auto.index("--ple-offload") + 1] == "ram"

    # Older runtime without --ple-offload omits the flag cleanly
    rt_old = {
        **rt,
        "id": "rt-155",
        "capabilities": {
            "distribution_version": "1.5.5",
            "serve_flags": ["--trust-remote-code"],
        },
    }
    assert "--ple-offload" not in engine.build_argv(prof, rt_old, 8000, None)

    # PLE models must NOT receive PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True
    # because VMM fd IPC (pidfd_getfd) fails under Linux Yama ptrace_scope=1.
    env_ple = engine.runtime_env({"id": rt["id"], "environment": {}}, prof)
    assert "PYTORCH_CUDA_ALLOC_CONF" not in env_ple
    env_regular = engine.runtime_env({"id": rt["id"], "environment": {}}, {"gpu_uuids": [], "model_path": str(draft_dir)})
    assert env_regular.get("PYTORCH_CUDA_ALLOC_CONF") == "expandable_segments:True"


def test_qwen4_vram_fp8_dflash_and_ple_modes(monkeypatch):
    gpus_32 = [
        {"uuid": f"GPU-00000000-0000-0000-0000-00000000000{i}", "memory_total_mib": 32768, "compute_capability": [7, 0]}
        for i in range(4)
    ]
    monkeypatch.setattr(vram, "_host_ram_gb", lambda: (32.0, 22.0))
    est_auto = vram.estimate_vram(
        catalog_id="Qwen/Qwen4-35B-A3B-FP8",
        devices=gpus_32,
        tensor_parallel_size=4,
        max_model_len=262144,
        max_num_seqs=8,
        kv_cache_dtype="float16",
        gpu_memory_utilization=0.88,
        speculative_config={"method": "dflash"},
        ple_offload="auto",
    )
    assert est_auto["status"] == "ok"
    assert est_auto["has_ple_ngram"] is True
    assert est_auto["ple_resolved_mode"] == "disk"
    assert est_auto["draft_total_gb"] < 1.0  # 0.74 GiB Qwen4 draft, not 3.58 GiB 27B draft
    assert est_auto["offloaded_weights_gb"] >= 18.5

    est_ram = vram.estimate_vram(
        catalog_id="Qwen/Qwen4-35B-A3B-FP8",
        devices=gpus_32,
        tensor_parallel_size=4,
        max_model_len=262144,
        max_num_seqs=8,
        kv_cache_dtype="float16",
        gpu_memory_utilization=0.88,
        ple_offload="ram",
    )
    assert est_ram["ple_resolved_mode"] == "ram"
    assert est_ram["ple_ram_tight"] is True


def test_installed_runtime_matches_mirror_ota_by_sha256(client):
    sha = "a" * 64
    db.put(
        "runtimes",
        "1cat-vllm-1.6.1",
        {
            "id": "1cat-vllm-1.6.1",
            "validated": True,
            "release": {
                "url": "http://45.192.107.73:8089/onecat/runtime/1cat_vllm-1.6.1+cu128-cp312-cp312-linux_x86_64.whl",
                "sha256": sha,
                "assets": [
                    {
                        "url": "http://45.192.107.73:8089/onecat/runtime/1cat_vllm-1.6.1+cu128-cp312-cp312-linux_x86_64.whl",
                        "sha256": sha,
                    }
                ],
            },
        },
    )
    github_release = {
        "url": "https://github.com/1CatAI/1Cat-vLLM/releases/download/v1.6.1/1cat_vllm-1.6.1+cu128-cp312-cp312-linux_x86_64.whl",
        "sha256": sha,
        "assets": [
            {
                "url": "https://github.com/1CatAI/1Cat-vLLM/releases/download/v1.6.1/1cat_vllm-1.6.1+cu128-cp312-cp312-linux_x86_64.whl",
                "sha256": sha,
            }
        ],
    }
    found = runtime_releases.installed_runtime(github_release)
    assert found and found["id"] == "1cat-vllm-1.6.1"


def test_host_ram_adds_back_active_engine_reclaimable_ram(monkeypatch):
    gib = 1024**3

    class FakeVM:
        total = 64 * gib
        available = 28 * gib

    monkeypatch.setattr(vram.psutil, "virtual_memory", lambda: FakeVM())
    monkeypatch.setattr(vram, "_active_engine_reclaimable_ram_bytes", lambda: 30 * gib)
    total_gb, avail_gb = vram._host_ram_gb()
    assert total_gb == 64.0
    assert avail_gb == 58.0


def test_create_auto_profile_honors_preflight_batch_and_caps_1m_context(client, tmp_path, monkeypatch):
    model_dir = tmp_path / "Qwen4-35B-A3B-FP8"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(
        json.dumps(
            {
                "architectures": ["Qwen4MoeForConditionalGeneration"],
                "model_type": "qwen4_moe",
                "text_config": {
                    "model_type": "qwen4_moe_text",
                    "hidden_size": 2048,
                    "num_hidden_layers": 40,
                    "vocab_size": 248320,
                    "max_position_embeddings": 1048576,
                    "ple_layer_ids": [0, 1],
                    "ngram_vocab_size_base": 40000000,
                    "ngram_embedding_dim": 256,
                    "mtp_num_hidden_layers": 1,
                },
            }
        )
    )
    (model_dir / "model-00001-of-00001.safetensors").write_bytes(b"0")
    (model_dir / "model.safetensors.index.json").write_text(
        json.dumps(
            {
                "weight_map": {
                    "model.language_model.layers.0.self_attn.q_proj.weight": "model-00001-of-00001.safetensors",
                    "mtp.layers.0.self_attn.q_proj.weight": "model-00001-of-00001.safetensors",
                }
            }
        )
    )
    rt = {
        "id": "rt-161-auto",
        "name": "1Cat-vLLM 1.6.1",
        "python_path": "/usr/bin/python3",
        "validated": True,
        "capabilities": {
            "distribution_version": "1.6.1+cu128",
            "distributions": {"1cat-vllm": "1.6.1+cu128"},
            "ple_offload": True,
            "studio_bridge": {"zero_env_auto_profile": True},
        },
    }
    db.put("runtimes", rt["id"], rt)
    model_id = "m-fp8-local"
    db.put(
        "models",
        model_id,
        {
            "id": model_id,
            "name": "Qwen4-35B-A3B-FP8",
            "path": str(model_dir),
            "role": "target",
            "max_context": 1048576,
        },
    )
    gpus_32 = [
        {
            "index": i,
            "uuid": f"GPU-00000000-0000-0000-0000-00000000000{i}",
            "memory_total_mib": 32768,
            "compute_capability": [7, 0],
        }
        for i in range(4)
    ]
    monkeypatch.setattr(catalog.gpu, "snapshot", lambda: {"gpus": gpus_32})
    monkeypatch.setattr(
        engine,
        "preflight_profile",
        lambda *_a, **_kw: {
            "supported": True,
            "auto_profile": {
                "applied_defaults": {
                    "kv_cache_dtype": "float16",
                    "max_num_batched_tokens": 8192,
                    "max_num_seqs": 8,
                }
            },
        },
    )
    prof = catalog.create_auto_profile(model_id, runtime_id=rt["id"])
    assert prof["max_model_len"] == 262144
    assert prof["max_num_batched_tokens"] == 8192
    assert prof["max_num_seqs"] == 8
    assert prof["ple_offload"] == "auto"
    assert prof["speculative_config"]["method"] == "mtp"
    assert prof["speculative_config"]["num_speculative_tokens"] == 4


def test_qwen4_official_sampling_switches_with_thinking_mode(tmp_path):
    from onecat import model_controls

    model_dir = tmp_path / "Qwen4-35B-A3B-NVFP4"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(
        json.dumps({"model_type": "qwen4_moe", "text_config": {"model_type": "qwen4_moe_text"}})
    )
    prof = {"model_path": str(model_dir), "extra_args": []}

    thinking_params = model_controls.sampling_for_request(prof, {"enable_thinking": True})
    assert thinking_params == {
        "temperature": 1.0,
        "top_p": 0.95,
        "top_k": 20,
        "min_p": 0.0,
        "presence_penalty": 0.0,
        "repetition_penalty": 1.0,
    }

    instruct_params = model_controls.sampling_for_request(prof, {"enable_thinking": False})
    assert instruct_params == {
        "temperature": 0.7,
        "top_p": 0.8,
        "top_k": 20,
        "min_p": 0.0,
        "presence_penalty": 1.5,
        "repetition_penalty": 1.0,
    }

    # Unknown model family returns empty dict so vLLM uses its own generation_config.json
    assert model_controls.sampling_for_request({"extra_args": []}, {"enable_thinking": False}) == {}


def test_flash_next_nvfp4_present_in_supported_catalog():
    items = catalog.supported()["items"]
    by_id = {item["id"]: item for item in items}
    assert "RadixArk/Qwen3.8-Flash-Next-NVFP4" in by_id
    assert by_id["RadixArk/Qwen3.8-Flash-Next-NVFP4"]["downloadable"] is True
    assert by_id["RadixArk/Qwen4-35B-A3B-NVFP4"]["max_context"] == 1048576
    assert by_id["Qwen/Qwen4-35B-A3B-FP8"]["max_context"] == 1048576


def test_qwen4_1m_launch_override_auto_int8_and_local_vision_and_extras(client, tmp_path, monkeypatch):
    model_dir = tmp_path / "Qwen4-35B-A3B-NVFP4"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(
        json.dumps(
            {
                "architectures": ["Qwen4MoeForConditionalGeneration"],
                "model_type": "qwen4_moe",
                "vision_config": {"depth": 24, "hidden_size": 1152},
                "text_config": {
                    "model_type": "qwen4_moe_text",
                    "hidden_size": 2048,
                    "num_hidden_layers": 40,
                    "num_key_value_heads": 2,
                    "head_dim": 256,
                    "layer_types": ["linear_attention"] * 30 + ["full_attention"] * 10,
                    "vocab_size": 248320,
                    "max_position_embeddings": 1048576,
                    "ple_layer_ids": [0, 1],
                    "ngram_vocab_size_base": 40000000,
                    "ngram_embedding_dim": 256,
                },
            }
        )
    )
    (model_dir / "model-00001-of-00001.safetensors").write_bytes(b"0")
    rt = {
        "id": "rt-161-1m",
        "name": "1Cat-vLLM 1.6.1",
        "python_path": "/usr/bin/python3",
        "validated": True,
        "capabilities": {
            "distribution_version": "1.6.1+cu128",
            "distributions": {"1cat-vllm": "1.6.1+cu128"},
            "ple_offload": True,
            "studio_bridge": {"zero_env_auto_profile": True},
        },
    }
    db.put("runtimes", rt["id"], rt)
    caps = catalog.capabilities(str(model_dir), rt["id"])
    assert caps["max_context"] == 1048576
    assert caps["vision"] is True
    assert caps["max_images"] == 4
    rec_extras = (caps.get("recommended") or {}).get("extra_args") or []
    assert "--reasoning-parser" in rec_extras and "qwen3" in rec_extras
    assert "--mamba-ssm-cache-dtype" in rec_extras and "float32" in rec_extras
    assert "--trust-remote-code" in rec_extras

    model_id = "m-q4-1m"
    db.put(
        "models",
        model_id,
        {
            "id": model_id,
            "name": "Qwen4-35B-A3B-NVFP4",
            "path": str(model_dir),
            "role": "target",
            "max_context": 1048576,
        },
    )
    # 4x24GB GPUs: FP16 KV at 1M is tight (1.2x), INT8 KV makes 1M ok (2.3x)
    gpus_24 = [
        {
            "index": i,
            "uuid": f"GPU-00000000-0000-0000-0000-00000000001{i}",
            "memory_total_mib": 24576,
            "compute_capability": [7, 0],
        }
        for i in range(4)
    ]
    monkeypatch.setattr(catalog.gpu, "snapshot", lambda: {"gpus": gpus_24})
    monkeypatch.setattr(
        engine,
        "preflight_profile",
        lambda *_a, **_kw: {
            "supported": True,
            "auto_profile": {"applied_defaults": {"kv_cache_dtype": "float16", "max_num_seqs": 8}},
        },
    )
    monkeypatch.setattr(
        vram,
        "_local_model_spec",
        lambda _path: {
            "weight_bytes": 46_900_000_000,
            "offloaded_weight_bytes": 20_523_000_000,
            "full_attn_layers": 10,
            "linear_attn_layers": 30,
            "num_kv_heads": 2,
            "head_dim": 256,
            "mamba_bytes_per_seq_total": int(120 * 1024 * 1024),
            "model_type": "qwen4_moe",
            "source": "mock",
        },
    )
    prof = catalog.create_auto_profile(model_id, runtime_id=rt["id"], max_model_len=1048576)
    assert prof["max_model_len"] == 1048576
    assert prof["auto_profile"] is False
    assert prof["vision_enabled"] is True
    assert prof["kv_cache_dtype"] == "int8_per_token_head"
    argv = engine.build_argv(prof, rt, 8000, None)
    assert "--max-model-len" in argv and "1048576" in argv
    assert "--kv-cache-dtype" in argv and "int8_per_token_head" in argv
    assert "--reasoning-parser" in argv and "qwen3" in argv

