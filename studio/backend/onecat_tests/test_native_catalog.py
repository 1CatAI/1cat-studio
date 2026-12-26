# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from onecat import activation, catalog, db, engine, gpu, model_controls, models, runtimes
from onecat.jobs import Job

NEMO = "mistralai/NemoChonk-Nano-95B-A7B-Preview"
MUSE = "meta-models/Muse-Glimmer-1.5-30B"


@pytest.fixture
def devices(monkeypatch):
    cards = [
        {
            "uuid": "GPU-" + str(i) * 36,
            "index": i,
            "name": "Tesla V100",
            "compute_capability": [7, 0],
            "memory_total_mib": 32768,
        }
        for i in range(4)
    ]
    monkeypatch.setattr(gpu, "snapshot", lambda: {"gpus": cards})
    monkeypatch.setattr(gpu, "selected_devices", lambda ids: [c for c in cards if c["uuid"] in ids])
    return cards


@pytest.fixture
def native(tmp_path, devices):
    binary = tmp_path / "onecat"
    binary.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        "  --version) echo 'onecat 2.0.0' ;;\n"
        "  'serve --help') echo '--model --served-name --tp --host --port --max-context "
        "--max-concurrency --prefill-chunk --kv-codec --gpu-memory-util --api-key "
        "--mtp-steps --dflash2-dir --no-cudagraph' ;;\n"
        "  *) exit 1 ;;\nesac\n"
        "# ONECAT_VISION vision_tp (upstream PR #2001 markers)\n"
    )
    binary.chmod(0o755)
    return runtimes.inspect_runtime({"id": "rt", "python_path": str(binary), "name": "1CatRT"})


def _download(monkeypatch, repo, contents):
    monkeypatch.setattr(
        models.shutil, "disk_usage", lambda path: SimpleNamespace(free=128 * 1024**3)
    )
    files = [
        SimpleNamespace(
            path=name, size=len(body), sha256=hashlib.sha256(body).hexdigest(), is_dir=False
        )
        for name, body in contents.items()
    ]

    def download(*args, local_dir, **kwargs):
        local_dir.mkdir(parents=True, exist_ok=True)
        for name, body in contents.items():
            (local_dir / name).write_bytes(body)

    monkeypatch.setattr(
        models,
        "hub",
        lambda: SimpleNamespace(
            list_repo_files=lambda *args, **kwargs: files,
            download_repo=download,
        ),
    )
    job_id = db.uid()
    db.put(
        "jobs",
        job_id,
        {"id": job_id, "state": "running", "kind": "download_model", "payload": {"repo_id": repo}},
    )
    return models.download(Job(job_id))


def _nemo():
    weight = "consolidated-00001-of-00001.safetensors"
    return {
        "params.json": json.dumps(
            {
                "hybrid_layer_pattern": "M*E",
                "gdp": {},
                "dsa": {},
                "max_position_embeddings": 1048576,
                "moe": {"experts_fake_quant": "mxfp4"},
                "mtp": {"depth": 3},
            }
        ).encode(),
        "tekken.json": b"{}",
        "consolidated.safetensors.index.json": json.dumps(
            {
                "weight_map": {
                    "layers.0.attention.weight": weight,
                    "mtp_layers.0.attention.weight": weight,
                }
            }
        ).encode(),
        weight: b"test",
    }


def test_model_library_and_website_agree_without_a_native_runtime(devices):
    legacy = {"id": "py", "validated": True, "name": "vLLM"}
    db.put("runtimes", "py", legacy)
    library = {i["catalog_id"]: i for i in catalog.supported()["items"]}
    website = json.loads((Path(__file__).parents[2] / "website/data/models.json").read_text())
    public = {i["repo_id"]: i for i in website["items"]}
    assert website["runnable_count"] == len(public)
    assert website["total_verified"] == len(catalog.directory()["entries"])
    for repo in (NEMO, MUSE, MUSE + "-NVFP4"):
        item = catalog.require_download(repo)
        assert public[repo]["name"] == library[repo]["name"] == item["name"]
        assert library[repo]["downloadable"] and not library[repo]["compatible"]
        assert "1CatRT" in library[repo]["reasons"][0]
        assert library[repo]["max_context"] == 1048576
        assert library[repo]["bytes"] == sum(f["bytes"] for f in item["files"])
        assert all(len(f["sha256"]) == 64 for f in item["files"])
        assert not catalog.runtime_matches(item, legacy)
        if repo != NEMO:
            draft = item["draft_repo_id"]
            assert (
                draft == repo + "-assistant" and catalog.require_download(draft)["role"] == "draft"
            )
            assert draft not in public and draft not in library
    assert len([f for f in catalog.entry(NEMO)["files"] if f["path"].endswith(".safetensors")]) == 4


def test_nemo_download_profile_and_native_command(native, monkeypatch):
    result = _download(monkeypatch, NEMO, _nemo())
    assert not (Path(result["path"]) / "config.json").exists()
    assert db.get("models", result["model_id"])["model_type"] == "mistral5"
    profile, runtime = engine.validate_profile(catalog.create_default_profile(result["model_id"]))
    assert profile["id"] == result["profile_id"] and runtime["id"] == native["id"]
    assert profile["vision_enabled"] and profile["tool_parser"] == "mistral5"
    assert model_controls.sampling_for_request(profile) == {
        "temperature": 1.0,
        "top_p": 1.0,
        "min_p": 0.005,
    }
    assert model_controls.choices(agent=True)["items"][0]["can_load"]
    assert catalog.capabilities(result["path"], "rt")["mtp_token_options"] == [1, 2, 3]
    args = engine.build_argv(profile, runtime, 18765, "-test")
    assert args[:4] == [native["python_path"], "serve", "--model", result["path"]]
    for option, value in (
        ("--tp", "4"),
        ("--mtp-steps", "3"),
        ("--host", "127.0.0.1"),
        ("--port", "18765"),
        ("--kv-codec", "fp8_e4m3"),
        ("--max-context", "131072"),
    ):
        assert args[args.index(option) + 1] == value
    assert "--api-key=-test" in args and "--tool-call-parser" not in args
    assert "--dflash2-dir" not in args
    profile["speculative_config"]["num_speculative_tokens"] = 4
    with pytest.raises(ValueError, match="MTP speculative"):
        catalog.validate_features(profile)
    Path(result["path"], "tekken.json").unlink()
    assert not catalog.model_entry(result["path"])
    with pytest.raises(ValueError, match="tekken"):
        engine.validate_profile(profile)


def test_mistral_format_does_not_relax_other_downloads(monkeypatch):
    contents = _nemo()
    with pytest.raises(ValueError, match="config.json"):
        _download(monkeypatch, MUSE, contents)
    contents["params.json"] = b"{}"
    with pytest.raises(ValueError, match="Unsupported params.json"):
        _download(monkeypatch, NEMO, contents)
    del contents["tekken.json"]
    with pytest.raises(ValueError, match="Incomplete Mistral"):
        _download(monkeypatch, NEMO, contents)


@pytest.mark.parametrize("repo", [MUSE, MUSE + "-NVFP4"])
def test_muse_draft_is_optional_and_precision_specific(repo, native, monkeypatch):
    target = _download(
        monkeypatch,
        repo,
        {
            "config.json": b'{"model_type":"muse_glimmer","vision_config":{}}',
            "model.safetensors": b"target",
        },
    )
    profile, _ = engine.validate_profile(catalog.create_default_profile(target["model_id"]))
    assert profile["vision_enabled"] and profile["tool_parser"] == "muse_glimmer"
    assert model_controls.sampling_for_request(profile) == {
        "temperature": 1.0,
        "top_p": 0.95,
        "top_k": 64,
    }
    assert profile["tensor_parallel_size"] == (2 if repo.endswith("NVFP4") else 4)
    assert "--dflash2-dir" not in engine.build_argv(profile, native, 18765, None)

    def draft(base):
        return _download(
            monkeypatch,
            base + "-assistant",
            {
                "config.json": b'{"architectures":["DFlash2DraftModel"]}',
                "model.safetensors": b"draft",
            },
        )["path"]

    wrong = draft(MUSE if repo.endswith("NVFP4") else MUSE + "-NVFP4")
    caps = catalog.capabilities(target["path"], "rt")
    assert caps["vision"] and caps["max_images"] == 4
    assert not caps["draft_local_path"] and caps["draft_bytes"] > 0
    assert caps["draft_download_revision"] == "master"
    profile["speculative_config"] = dict(caps["draft_speculative_config"], model=wrong)
    with pytest.raises(ValueError, match="Muse-Glimmer"):
        catalog.validate_features(profile)
    right = draft(repo)
    profile["speculative_config"] = caps["draft_speculative_config"]
    profile, _ = engine.validate_profile(profile)
    args = engine.build_argv(profile, native, 18765, None)
    assert args[args.index("--dflash2-dir") + 1] == right
    assert args[args.index("--mtp-steps") + 1] == "7"
    Path(right, "model.safetensors").write_bytes(b"changed")
    with pytest.raises(ValueError, match="Muse-Glimmer"):
        catalog.validate_features(profile)


def test_native_import_does_not_take_over_legacy_profiles(native, tmp_path):
    # V1-only models (e.g. GLM) never pick 1CatRT V2; dual-engine models (Qwen4) can run on V2.
    assert activation.best_runtime("1.6", "LibertAIDAI/GLM-5.3-Flash-NVFP4") is None
    assert activation.best_runtime("1.6", "Qwen/Qwen4-35B-A3B-FP8") == native
    legacy = {"id": "py", "name": "vLLM", "validated": True}
    db.put("runtimes", "py", legacy)
    # Existing 1.6 legacy presets stay on V1 while a V1 runtime is still installed.
    assert activation.best_runtime("1.6") == legacy
    assert activation.best_runtime("1.6", "Qwen/Qwen4-35B-A3B-FP8") == legacy
    assert activation.best_runtime("2.0", "LibertAIDAI/GLM-5.3-Flash-NVFP4") == legacy
    # V2 presets and 1CatRT-only models pick 1CatRT V2.
    assert activation.best_runtime("2.0", "Qwen/Qwen4-35B-A3B-FP8") == native
    assert activation.best_runtime("1.6", NEMO) == native
    binary = tmp_path / "onecat"
    binary.write_text("#!/bin/sh\necho 'onecat 2.0.0'\n")
    with pytest.raises(ValueError, match="native serve"):
        runtimes.inspect_runtime({"python_path": str(binary), "name": "Wrong CLI"})


def test_local_tekken_checkpoint_keeps_its_native_layout(native, tmp_path):
    folder = tmp_path / "local"
    folder.mkdir()
    for name, content in _nemo().items():
        (folder / name).write_bytes(content)
    record = models.inspect_model(str(folder))
    assert not record["verified"]
    assert model_controls.choices(agent=True)["items"][0]["can_load"]
    profile, runtime = engine.validate_profile(catalog.create_default_profile(record["id"]))
    assert runtime["id"] == native["id"]
    assert profile["tool_parser"] == "mistral5"
    assert profile["speculative_config"]["num_speculative_tokens"] == 3
    (folder / "consolidated.safetensors.index.json").write_text('{"weight_map":{}}')
    assert not catalog.capabilities(str(folder), "rt")["mtp_token_options"]


def test_native_catalog_kv_estimates_follow_attention_layout(devices):
    from onecat.vram import estimate_vram

    def estimate(repo, method=None):
        result = estimate_vram(
            catalog_id=repo,
            devices=devices,
            tensor_parallel_size=4,
            kv_cache_dtype="fp8_e4m3",
            speculative_config={"method": method} if method else None,
        )
        return result["kv_bytes_per_token_per_gpu"]

    assert estimate(NEMO, "mtp") == (8 * (512 + 136) + 1024 + 136) // 4
    assert estimate(MUSE) == 13 * 2 * 128
    assert estimate(MUSE, "dflash") == estimate(MUSE) + 5 * 2 * 2 * 128 * 2


def test_muse_vision_requires_2001_runtime(tmp_path, devices, monkeypatch):
    # A pre-#2001 binary (no ONECAT_VISION/vision_tp markers) stays text-only.
    binary = tmp_path / "onecat-old"
    binary.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        "  --version) echo 'onecat 2.0.0' ;;\n"
        "  'serve --help') echo '--model --served-name --tp --host --port --max-context "
        "--max-concurrency --prefill-chunk --kv-codec --gpu-memory-util --api-key "
        "--mtp-steps --dflash2-dir --no-cudagraph' ;;\n"
        "  *) exit 1 ;;\nesac\n"
    )
    binary.chmod(0o755)
    old = runtimes.inspect_runtime({"id": "rt-old", "python_path": str(binary), "name": "1CatRT old"})
    assert not old["capabilities"]["muse_glimmer_vision"]
    target = _download(
        monkeypatch,
        MUSE + "-NVFP4",
        {
            "config.json": b'{"model_type":"muse_glimmer","vision_config":{}}',
            "model.safetensors": b"target",
        },
    )
    caps = catalog.capabilities(target["path"], "rt-old")
    assert not caps["vision"] and caps["max_images"] == 0
    profile, _ = engine.validate_profile(catalog.create_default_profile(target["model_id"]))
    assert not profile["vision_enabled"]
    profile["vision_enabled"] = True
    with pytest.raises(ValueError, match="Vision is not validated"):
        catalog.validate_features(profile)


def test_runtime_env_onecat_vision_toggle(native, devices):
    base = {
        "catalog_id": MUSE + "-NVFP4",
        "gpu_uuids": [d["uuid"] for d in devices[:2]],
    }
    assert engine.runtime_env(native, {**base, "vision_enabled": True})["ONECAT_VISION"] == "1"
    assert engine.runtime_env(native, {**base, "vision_enabled": False})["ONECAT_VISION"] == "0"
    assert "ONECAT_VISION" not in engine.runtime_env(
        native, {"catalog_id": NEMO, "gpu_uuids": [], "vision_enabled": True}
    )


def test_muse_vision_vram_delta(devices):
    from onecat.vram import _vision_vram_gib, estimate_vram

    vision = {
        "hidden": 1536, "intermediate": 8960, "layers": 50, "patch": 14, "merge": 2,
        "out_hidden": 6144, "projector": 4096, "text_hidden": 6656,
    }
    assert abs(sum(_vision_vram_gib(vision, 1)) - 4.22) < 0.15
    assert abs(sum(_vision_vram_gib(vision, 2)) - 2.50) < 0.15
    assert abs(sum(_vision_vram_gib(vision, 4)) - 1.64) < 0.15

    kwargs = dict(
        catalog_id=MUSE + "-NVFP4", devices=devices, tensor_parallel_size=2,
        kv_cache_dtype="fp8_e4m3",
    )
    off = estimate_vram(**kwargs)
    on = estimate_vram(**kwargs, vision_enabled=True)
    assert off["vision_vram_gib"] == 0.0
    assert abs(on["vision_vram_gib"] - 2.50) < 0.15
    assert abs((on["static_per_gpu_gb"] - off["static_per_gpu_gb"]) - on["vision_vram_gib"]) < 0.02
    assert on["kv_pool_per_gpu_gb"] < off["kv_pool_per_gpu_gb"]


def test_flash_next_companion_dflash2_draft_catalog_wiring():
    draft = catalog.entry("incoai/Qwen3.8-Flash-Next-DFlash2")
    assert draft and draft["role"] == "draft"
    assert len(draft["files"]) == 7
    assert all(len(f["sha256"]) == 64 and f["bytes"] > 0 for f in draft["files"])
    for repo in ("RadixArk/Qwen3.8-Flash-Next-NVFP4", "Qwen/Qwen3.8-Flash-Next-FP8"):
        item = catalog.entry(repo)
        assert item["draft_repo_id"] == "incoai/Qwen3.8-Flash-Next-DFlash2"
        assert "dflash" in item["accelerators"]
        assert item["draft_speculative_config"]["num_speculative_tokens"] == 7
