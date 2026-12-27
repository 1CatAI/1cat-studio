# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Tests for native 1CatRT MiniMax-H3-Video (Ref2VA pruned INT8 + Turbo 8-step + Sol-VAE) adapter."""

from __future__ import annotations

from pathlib import Path

import pytest

from onecat import db
from onecat.creative import components, generations, h3_image, h3_video, runs, services
from onecat.creative.schema import Service


def _make_native_runtime(tmp_path: Path) -> dict:
    binary = tmp_path / "onecat"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    rt = {
        "id": "rt-v2-creative",
        "name": "1CatRT 2.0.1-dev",
        "kind": "native_v2",
        "validated": True,
        "engine_kind": "1cat-vllm-v2",
        "binary_path": str(binary),
        "python_path": str(binary),
        "capabilities": {
            "runtime_kind": "1catrt",
            "native_v2": True,
            "engine_version": "2.0.1-dev",
            "h3_image_serve": True,
            "h3_video_serve": True,
        },
    }
    db.put("runtimes", rt["id"], rt)
    return rt


def _install_video_components(tmp_path: Path, *, reuse_image_te: bool = False) -> dict[str, Path]:
    import hashlib
    import json

    cat_map = {c["id"]: c for c in components.catalog()}
    cids = [
        "h3-image-tokenizer",
        "h3-image-int8" if reuse_image_te else "h3-qwen3vl-int8",
        "h3-video-ref2va-int8",
        "h3-video-turbo8-lora",
        "h3-video-vaes",
    ]
    installed: dict[str, Path] = {}
    for cid in cids:
        entry = cat_map[cid]
        folder = tmp_path / cid
        for item in entry["files"]:
            p = folder / item["path"]
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("wb") as fh:
                fh.truncate(item["bytes"])
        msha = hashlib.sha256(json.dumps(entry["files"], sort_keys=True).encode()).hexdigest()
        db.put(
            "creative_components",
            cid,
            {"id": cid, "path": str(folder), "manifest_sha256": msha},
        )
        installed[cid] = folder
    return installed


def test_h3_video_components_in_catalog():
    ids = {c["id"] for c in components.catalog()}
    assert {
        "h3-image-tokenizer",
        "h3-qwen3vl-int8",
        "h3-video-ref2va-int8",
        "h3-video-turbo8-lora",
        "h3-video-vaes",
    } <= ids


def test_h3_video_reuses_h3_image_text_encoder(client, tmp_path):
    _install_video_components(tmp_path / "weights", reuse_image_te=True)

    listed = {c["id"]: c for c in components.listed()}
    assert h3_video.missing_components(h3_video.INT8_MODEL_ID, listed) == []

    paths = {cid: c["installed"]["path"] for cid, c in listed.items() if c.get("installed")}
    root = Path(h3_video.model_root(paths, h3_video.INT8_MODEL_ID))
    h3_video.validate_root(root, h3_video.INT8_MODEL_ID)
    assert (root / "tokenizer.json").is_file()
    assert (root / "loras/minimax_h3_ref2v_turbo_8step_v1.1_768p_comfyui_bf16.safetensors").is_file()
    assert (root / "vae/minimax_h3_sol_vae_fp16.safetensors").is_file()
    assert (root / "vae/minimax_h3_audio_vae_fp32.safetensors").is_file()


def test_h3_video_argv_and_service_validation(client, tmp_path, monkeypatch):
    rt = _make_native_runtime(tmp_path)
    _install_video_components(tmp_path / "weights", reuse_image_te=False)

    fake_gpus = [
        {"index": i, "uuid": f"GPU-{i}", "name": "Tesla V100-SXM2-32GB", "memory_total_mib": 32768, "processes": []}
        for i in range(4)
    ]
    monkeypatch.setattr("onecat.gpu.snapshot", lambda: {"gpus": fake_gpus})

    listed = {c["id"]: c for c in components.listed()}
    paths = {cid: c["installed"]["path"] for cid, c in listed.items() if c.get("installed")}
    root = h3_video.model_root(paths, h3_video.INT8_MODEL_ID)

    svc_4 = services.save(
        Service(
            id="a" * 32,
            name="MiniMax-H3-Video · 4卡全速",
            kind="h3-local",
            partition="ref2va",
            model=root,
            checkpoint=h3_video.INT8_MODEL_ID,
            runtime_id=rt["id"],
            gpu_uuids=["GPU-0", "GPU-1", "GPU-2", "GPU-3"],
        )
    )
    argv4 = h3_video.build_argv(rt, svc_4, tmp_path / "out", 18003, 4)
    assert argv4[1] == "video-serve"
    assert "--sol-vae" in argv4
    assert "--compact" not in argv4

    argv2 = h3_video.build_argv(rt, svc_4, tmp_path / "out", 18003, 2)
    assert "--compact" in argv2


def test_h3_video_intent_accepts_text_only_and_multi_ref(client, tmp_path, monkeypatch):
    _make_native_runtime(tmp_path)
    _install_video_components(tmp_path / "weights", reuse_image_te=True)

    fake_gpus = [
        {"index": i, "uuid": f"GPU-{i}", "name": "Tesla V100-SXM2-32GB", "memory_total_mib": 32768, "processes": []}
        for i in range(4)
    ]
    monkeypatch.setattr("onecat.gpu.snapshot", lambda: {"gpus": fake_gpus})

    # Text-to-video (0 references) with 3s (73 frames) and 9:16 portrait
    intent_t2v = generations.Intent(
        model=h3_video.INT8_MODEL_ID,
        prompt="A cinematic neon street at night with rain audio",
        width=544,
        height=960,
        num_frames=73,
        seed=123,
        ref_image_size="match",
        references=[],
    )
    assert generations.workflow(intent_t2v) == "h3-reference"
    prep = generations.prepare(intent_t2v)
    assert prep["missing_components"] == []
    assert prep["download_bytes"] == 0

    # Verify default video model in catalog is h3-video-int8
    cat = generations.catalog()
    vid_models = [m for m in cat if m["kind"] == "video"]
    assert vid_models[0]["id"] == h3_video.INT8_MODEL_ID
    assert vid_models[0]["default"] is True
    assert vid_models[0]["runtime_available"] is True
    assert vid_models[0]["validation"] == "verified"
    assert [864, 480] in vid_models[0]["sizes"]
    assert [1344, 768] in vid_models[0]["sizes"]
    assert [73, 124, 192, 243, 362] == vid_models[0]["frames"]

    # Reject unsupported duration
    with pytest.raises(ValueError, match="duration"):
        generations.Intent(
            model=h3_video.INT8_MODEL_ID,
            prompt="test",
            width=864,
            height=480,
            num_frames=99,
        )


def test_h3_video_supports_4x16gb_and_2x32gb_and_rejects_2x16gb(client, tmp_path, monkeypatch):
    from onecat.creative import api as creative_api

    rt = _make_native_runtime(tmp_path)
    _install_video_components(tmp_path / "weights", reuse_image_te=True)
    monkeypatch.setattr(
        creative_api,
        "scheduled",
        lambda kind, payload: {"id": "job-vid", "kind": kind, "payload": payload},
    )

    # 1) 4 × V100 16GB: native video allowed with auto --low-vram; legacy 4×32GB stays disabled
    gpus_4x16 = [
        {"index": i, "uuid": f"GPU-16-{i}", "name": "Tesla V100-PCIE-16GB", "memory_total_mib": 16384, "processes": []}
        for i in range(4)
    ]
    monkeypatch.setattr("onecat.gpu.snapshot", lambda: {"gpus": gpus_4x16})

    cat_4x16 = {m["id"]: m for m in generations.catalog()}
    assert cat_4x16[h3_video.INT8_MODEL_ID]["hardware_available"] is True
    assert cat_4x16["h3-int8-20step"]["hardware_available"] is False

    prep_4x16 = generations.prepare(
        generations.Intent(
            model=h3_video.INT8_MODEL_ID,
            prompt="Ocean waves crashing at sunrise with stereo sound",
            width=864,
            height=480,
            num_frames=73,
            seed=42,
        )
    )
    assert len(prep_4x16["selection"]["gpu_uuids"]) == 4
    assert prep_4x16["selection"]["low_vram"] is True

    # Load endpoint rejects 2 × 16GB, accepts 4 × 16GB with auto low_vram
    bad_2x16 = client.post(
        "/api/creative/h3-video/load",
        json={"model": h3_video.INT8_MODEL_ID, "gpu_uuids": ["GPU-16-0", "GPU-16-1"], "low_vram": False},
    )
    assert bad_2x16.status_code == 400

    ok_4x16 = client.post(
        "/api/creative/h3-video/load",
        json={"model": h3_video.INT8_MODEL_ID, "gpu_uuids": [], "low_vram": False},
    )
    assert ok_4x16.status_code == 200
    svc_4x16 = ok_4x16.json()["service"]
    assert svc_4x16["low_vram"] is True
    assert "4卡低显存" in svc_4x16["name"]
    argv_4x16 = h3_video.build_argv(rt, svc_4x16, tmp_path / "out", 18003, 4)
    assert "--low-vram" in argv_4x16 and "--compact" not in argv_4x16
    # Even if an old saved service had low_vram=False, force_low_vram enforces --low-vram
    argv_forced = h3_video.build_argv(
        rt, {**svc_4x16, "low_vram": False}, tmp_path / "out", 18003, 4, force_low_vram=True
    )
    assert "--low-vram" in argv_forced

    # 2) 2 × V100 32GB: native video allowed in --compact mode
    gpus_2x32 = [
        {"index": i, "uuid": f"GPU-32-{i}", "name": "Tesla V100-SXM2-32GB", "memory_total_mib": 32768, "processes": []}
        for i in range(2)
    ]
    monkeypatch.setattr("onecat.gpu.snapshot", lambda: {"gpus": gpus_2x32})

    cat_2x32 = {m["id"]: m for m in generations.catalog()}
    assert cat_2x32[h3_video.INT8_MODEL_ID]["hardware_available"] is True
    assert cat_2x32["h3-int8-20step"]["hardware_available"] is False

    ok_2x32 = client.post(
        "/api/creative/h3-video/load",
        json={"model": h3_video.INT8_MODEL_ID, "gpu_uuids": [], "low_vram": False},
    )
    assert ok_2x32.status_code == 200
    svc_2x32 = ok_2x32.json()["service"]
    assert svc_2x32["gpu_uuids"] == ["GPU-32-0", "GPU-32-1"]
    assert svc_2x32["low_vram"] is False
    assert "2卡紧凑" in svc_2x32["name"]
    argv_2x32 = h3_video.build_argv(rt, svc_2x32, tmp_path / "out", 18003, 2)
    assert "--compact" in argv_2x32 and "--low-vram" not in argv_2x32

    # 3) 2 × V100 16GB: rejected
    monkeypatch.setattr("onecat.gpu.snapshot", lambda: {"gpus": gpus_4x16[:2]})
    assert {m["id"]: m for m in generations.catalog()}[h3_video.INT8_MODEL_ID]["hardware_available"] is False
    assert client.get("/api/creative/h3-video/status").json()["hardware_available"] is False
