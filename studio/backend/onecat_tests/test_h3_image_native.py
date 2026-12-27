# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Tests for native 1CatRT MiniMax-H3-Image INT8 / NVFP4 integration."""

from __future__ import annotations

import json
import stat
from pathlib import Path

from onecat import db, gpu, runtimes
from onecat.creative import components, generations, h3_image, services
from onecat.creative.schema import Service


def _make_fake_v2_with_image_serve(folder: Path) -> Path:
    binary = folder / "onecat"
    (folder / "lib1cat_sm70.so").write_bytes(b"ELF")
    binary.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "if args == ['--version']:\n"
        "    print('onecat 2.0.1-dev')\n"
        "elif args[:2] == ['doctor', '--json']:\n"
        "    print(json.dumps({'schema_version': 'onecat-doctor/v1', 'engine_version': '2.0.1-dev', 'abi_version': 20303, 'healthy': True, 'warnings': [], 'gpu_count': 4, 'gpus': []}))\n"
        "elif args[:2] == ['serve', '--help']:\n"
        "    print('Usage: onecat serve --model --tp --host --port --served-name --max-context --kv-codec --api-key --no-cudagraph')\n"
        "elif args[:2] == ['image-serve', '--help']:\n"
        "    print('Usage: onecat image-serve --model --checkpoint --host --port --output-dir --compact --low-vram --nvfp4-dit --nvfp4-text')\n"
        "else:\n"
        "    sys.exit(2)\n"
    )
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    return binary


def test_h3_image_runtime_detection_root_assembly_argv_and_api(client, tmp_path, monkeypatch):
    gpus = [
        {
            "index": i,
            "uuid": f"GPU-00000000-0000-0000-0000-00000000000{i}",
            "name": "Tesla V100-SXM2-32GB",
            "compute_capability": [7, 0],
            "memory_total_mib": 32768,
            "memory_free_mib": 32000,
            "memory_used_mib": 0,
            "processes": [],
        }
        for i in range(4)
    ]
    monkeypatch.setattr(gpu, "snapshot", lambda: {"gpus": gpus})

    bin_dir = tmp_path / "rt-bin"
    bin_dir.mkdir()
    binary = _make_fake_v2_with_image_serve(bin_dir)
    rt = runtimes.inspect_runtime({"name": "1CatRT Dev", "python_path": str(binary)})
    assert rt["capabilities"]["h3_image_serve"] is True
    assert h3_image.supported(rt) is True
    assert services.runtime_support(rt, "image-local") is True

    # Create fake component dirs matching components.json layout
    cat = {c["id"]: c for c in components.catalog()}
    for cid in ("h3-image-tokenizer", "h3-image-shared", "h3-image-int8", "h3-image-nvfp4"):
        assert cid in cat
        folder = tmp_path / cid
        for f in cat[cid]["files"]:
            p = folder / f["path"]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"ok")
        db.put(
            "creative_components",
            cid,
            {
                "id": cid,
                "path": str(folder),
                "manifest_sha256": "fake",
                "source": "modelscope",
                "bytes": cat[cid]["bytes"],
            },
        )

    paths = {
        cid: db.get("creative_components", cid)["path"]
        for cid in ("h3-image-tokenizer", "h3-image-shared", "h3-image-int8", "h3-image-nvfp4")
    }
    int8_root = Path(h3_image.model_root(paths, "h3-image-int8"))
    nvfp4_root = Path(h3_image.model_root(paths, "h3-image-nvfp4"))
    h3_image.validate_root(int8_root, "h3-image-int8")
    h3_image.validate_root(nvfp4_root, "h3-image-nvfp4")

    # Verify argv generation for 4-GPU INT8, 4-GPU low-vram, and 2-GPU compact NVFP4
    argv_int8_4 = h3_image.build_argv(
        rt, {"model": str(int8_root), "checkpoint": "h3-image-int8", "low_vram": False}, tmp_path, 8100, 4
    )
    assert argv_int8_4[:2] == [str(binary), "image-serve"]
    assert "--compact" not in argv_int8_4
    assert "--nvfp4-dit" not in argv_int8_4
    assert "--low-vram" not in argv_int8_4

    argv_int8_low = h3_image.build_argv(
        rt, {"model": str(int8_root), "checkpoint": "h3-image-int8", "low_vram": True}, tmp_path, 8100, 4
    )
    assert "--low-vram" in argv_int8_low

    argv_nvfp4_2 = h3_image.build_argv(
        rt, {"model": str(nvfp4_root), "checkpoint": "h3-image-nvfp4", "low_vram": False}, tmp_path, 8101, 2
    )
    assert "--compact" in argv_nvfp4_2
    assert "--nvfp4-dit" in argv_nvfp4_2 and "--nvfp4-text" in argv_nvfp4_2

    # Service validation allows 2 or 4 GPUs and rejects 1 or 3
    svc = services.save(
        Service(
            name="H3-Image NVFP4 2GPU",
            kind="image-local",
            model=str(nvfp4_root),
            checkpoint="h3-image-nvfp4",
            runtime_id=rt["id"],
            gpu_uuids=[gpus[2]["uuid"], gpus[3]["uuid"]],
        )
    )
    assert svc["checkpoint"] == "h3-image-nvfp4"
    assert [2048, 2048] in svc["output_sizes"]
    assert [1920, 1080] in svc["output_sizes"]

    # Intent validation accepts 2K resolution and min_generation_area
    intent = generations.Intent(
        model="h3-image-nvfp4",
        prompt="A cinematic sunset over mountains",
        width=1920,
        height=1080,
        min_generation_area=1048576,
        seed=123,
    )
    doc = generations.document(intent, svc["id"])
    assert doc["nodes"][0]["parameters"]["min_generation_area"] == 1048576

    # Check /api/creative/h3-image/status endpoint
    resp = client.get("/api/creative/h3-image/status")
    assert resp.status_code == 200
    body = resp.json()
    assert [m["id"] for m in body["models"]] == ["h3-image-int8", "h3-image-nvfp4"]
    assert len(body["gpus"]) == 4
    assert body["hardware_available"] is True
    assert len(body["runtimes"]) == 1


def test_h3_image_supports_4x16gb_and_2x32gb_and_rejects_2x16gb(client, tmp_path, monkeypatch):
    import hashlib
    import pytest
    from onecat.creative import api as creative_api

    bin_dir = tmp_path / "rt-bin"
    bin_dir.mkdir()
    binary = _make_fake_v2_with_image_serve(bin_dir)
    rt = runtimes.inspect_runtime({"name": "1CatRT Dev", "python_path": str(binary)})

    cat = {c["id"]: c for c in components.catalog()}
    for cid in ("h3-image-tokenizer", "h3-image-shared", "h3-image-int8", "h3-image-nvfp4"):
        entry = cat[cid]
        folder = tmp_path / cid
        for f in entry["files"]:
            p = folder / f["path"]
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("wb") as fh:
                fh.truncate(f["bytes"])
        msha = hashlib.sha256(json.dumps(entry["files"], sort_keys=True).encode()).hexdigest()
        db.put(
            "creative_components",
            cid,
            {"id": cid, "path": str(folder), "manifest_sha256": msha, "bytes": entry["bytes"]},
        )

    scheduled_calls = []
    monkeypatch.setattr(
        creative_api,
        "scheduled",
        lambda kind, payload: (scheduled_calls.append((kind, payload)) or {"id": "job-1", "kind": kind}),
    )

    # 1) 4 × V100 16GB: hardware_available=True, auto-selects 4 cards, auto-enables low_vram
    gpus_4x16 = [
        {
            "index": i,
            "uuid": f"GPU-16-{i}",
            "name": "Tesla V100-SXM2-16GB",
            "compute_capability": [7, 0],
            "memory_total_mib": 16384,
            "memory_free_mib": 15800,
            "memory_used_mib": 0,
            "processes": [],
        }
        for i in range(4)
    ]
    monkeypatch.setattr(gpu, "snapshot", lambda: {"gpus": gpus_4x16})

    status_resp = client.get("/api/creative/h3-image/status")
    assert status_resp.status_code == 200
    assert len(status_resp.json()["gpus"]) == 4
    assert status_resp.json()["hardware_available"] is True

    catalog_by_id = {m["id"]: m for m in generations.catalog()}
    assert catalog_by_id["h3-image-int8"]["hardware_available"] is True
    assert catalog_by_id["h3-image-nvfp4"]["hardware_available"] is True

    # Reject selecting only 2 × 16GB GPUs
    bad_load = client.post(
        "/api/creative/h3-image/load",
        json={"model": "h3-image-int8", "gpu_uuids": ["GPU-16-0", "GPU-16-1"], "low_vram": False},
    )
    assert bad_load.status_code == 400

    # Auto-load on 4 × 16GB picks all 4 cards and forces low_vram=True
    ok_4x16 = client.post(
        "/api/creative/h3-image/load",
        json={"model": "h3-image-nvfp4", "gpu_uuids": [], "low_vram": False},
    )
    assert ok_4x16.status_code == 200
    svc_4x16 = ok_4x16.json()["service"]
    assert len(svc_4x16["gpu_uuids"]) == 4
    assert svc_4x16["low_vram"] is True
    assert "4卡低显存" in svc_4x16["name"]
    argv_4x16 = h3_image.build_argv(rt, svc_4x16, tmp_path, 8102, 4)
    assert "--low-vram" in argv_4x16 and "--compact" not in argv_4x16

    # 2) 2 × V100 32GB: hardware_available=True, auto-selects 2 cards (--compact, low_vram=False)
    gpus_2x32 = [
        {
            "index": i,
            "uuid": f"GPU-32-{i}",
            "name": "Tesla V100-SXM2-32GB",
            "compute_capability": [7, 0],
            "memory_total_mib": 32768,
            "memory_free_mib": 32000,
            "memory_used_mib": 0,
            "processes": [],
        }
        for i in range(2)
    ]
    monkeypatch.setattr(gpu, "snapshot", lambda: {"gpus": gpus_2x32})
    catalog_2x32 = {m["id"]: m for m in generations.catalog()}
    assert catalog_2x32["h3-image-int8"]["hardware_available"] is True
    assert catalog_2x32["h3-image-nvfp4"]["hardware_available"] is True

    ok_2x32 = client.post(
        "/api/creative/h3-image/load",
        json={"model": "h3-image-int8", "gpu_uuids": [], "low_vram": True},
    )
    assert ok_2x32.status_code == 200
    svc_2x32 = ok_2x32.json()["service"]
    assert svc_2x32["gpu_uuids"] == ["GPU-32-0", "GPU-32-1"]
    assert svc_2x32["low_vram"] is False
    assert "2卡紧凑" in svc_2x32["name"]

    # 3) 2 × V100 16GB: hardware_available=False and load rejected
    monkeypatch.setattr(gpu, "snapshot", lambda: {"gpus": gpus_4x16[:2]})
    assert client.get("/api/creative/h3-image/status").json()["hardware_available"] is False
    assert {m["id"]: m for m in generations.catalog()}["h3-image-int8"]["hardware_available"] is False
    with pytest.raises(ValueError, match="32GB|4×16GB"):
        generations.prepare(
            generations.Intent(model="h3-image-int8", prompt="sunset", width=1024, height=1024)
        )
