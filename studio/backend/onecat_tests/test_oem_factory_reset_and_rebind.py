# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Tests for OEM GPU re-binding (profiles + creative + stale policies) and Factory Reset."""

from __future__ import annotations

import copy
from pathlib import Path

from onecat import activation, chat_store, crash_reporter, db, factory_reset, gpu, gpu_setup, portable_gpu
from onecat.schemas import Profile

OLD_GPUS = [f"GPU-{i:08x}-aaaa-0000-0000-000000000000" for i in range(4)]
NEW_GPUS = [f"GPU-{i:08x}-bbbb-1111-1111-111111111111" for i in range(4)]


def _v100(uuid: str, index: int, mem_mib: int = 32768) -> dict:
    return {
        "uuid": uuid,
        "index": index,
        "name": f"Tesla V100-SXM2-{mem_mib // 1024}GB",
        "compute_capability": [7, 0],
        "memory_total_mib": mem_mib,
        "memory_free_mib": mem_mib - 512,
        "memory_used_mib": 512,
        "processes": [],
    }


def test_gpu_rebind_adapts_cross_topology_profiles_creative_and_stale_policies(
    client, tmp_path, monkeypatch
):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text("{}")

    # Seed profiles, creative services, and GPU policies bound to cloned source-disk UUIDs (4x32GB).
    db.put("runtimes", "rt-v2", {"id": "rt-v2", "validated": True})
    portable_gpu.remember_devices([_v100(u, i, 32768) for i, u in enumerate(OLD_GPUS)])
    prof = Profile(
        id="prof-4x32",
        name="Qwen3.8-27B",
        model_path=str(model_dir),
        runtime_id="rt-v2",
        gpu_uuids=list(OLD_GPUS),
        tensor_parallel_size=4,
        portable_gpu_binding=False,
    ).model_dump()
    db.put("profiles", prof["id"], prof)

    db.put(
        "creative_services",
        "h3-vid-old",
        {
            "id": "h3-vid-old",
            "name": "MiniMax-H3-Video · 4卡全速",
            "kind": "h3-local",
            "partition": "ref2va",
            "checkpoint": "h3-video-int8",
            "model": str(tmp_path / "h3-vid"),
            "runtime_id": "rt-v2",
            "gpu_uuids": list(OLD_GPUS),
            "low_vram": False,
        },
    )
    db.put("gpu_policies", OLD_GPUS[0], {"id": OLD_GPUS[0], "power_limit_w": 185})
    db.put("hardware", OLD_GPUS[0], {"id": OLD_GPUS[0], "power_limit_w": 250})
    db.put("gpu_control", "restore_error", {"error": "old uuid missing"})

    # Boot on a DIFFERENT machine with 2x32GB V100s!
    target_2x32 = [_v100(NEW_GPUS[0], 0, 32768), _v100(NEW_GPUS[1], 1, 32768)]
    monkeypatch.setattr(gpu, "snapshot", lambda: {"gpus": copy.deepcopy(target_2x32)})
    monkeypatch.setattr(activation, "detected_gpus", lambda: copy.deepcopy(target_2x32))
    monkeypatch.setattr(
        activation,
        "authorized_uuids",
        lambda: ([NEW_GPUS[0], NEW_GPUS[1]], {"mode": "all"}),
    )
    monkeypatch.setattr(
        gpu_setup,
        "helper_check",
        lambda force=False: {
            "available": True,
            "protocol": 3,
            "allowed_uuids": [NEW_GPUS[0], NEW_GPUS[1]],
            "mode": "all",
        },
    )
    monkeypatch.setattr(gpu_setup, "stored_binding", lambda: {"mode": "all"})

    # Status immediately flags stale bindings even though helper stage is "ready".
    st = client.get("/api/gpu/control").json()
    assert st["stage"] == "ready"
    assert st["stale_profile_count"] == 1
    assert st["stale_creative_count"] == 1
    assert st["stale_policy_count"] == 1
    assert st["stale_binding_count"] == 3

    # Trigger explicit rebind via API (adapt_topology defaults to True).
    resp = client.post("/api/gpu/activate", json={"adapt_topology": True})
    assert resp.status_code == 200
    body = resp.json()
    assert body["rebound"] == 1
    assert body["creative_rebound"] == 1
    assert body["stale_policies_removed"] == 1
    assert body["stale_hardware_removed"] == 1
    assert body["restore_error_cleared"] is True

    # Profile adapted cleanly to 2x32GB local cards; creative service adapted to 2x32GB compact!
    updated_prof = db.get("profiles", "prof-4x32")
    assert updated_prof["gpu_uuids"] == [NEW_GPUS[0], NEW_GPUS[1]]
    assert updated_prof["tensor_parallel_size"] == 2

    updated_svc = db.get("creative_services", "h3-vid-old")
    assert updated_svc["gpu_uuids"] == [NEW_GPUS[0], NEW_GPUS[1]]
    assert updated_svc["low_vram"] is False

    assert db.get("gpu_policies", OLD_GPUS[0]) is None
    assert db.get("hardware", OLD_GPUS[0]) is None
    assert db.get("gpu_control", "restore_error") is None

    # Re-check status: 0 stale bindings left!
    st_after = client.get("/api/gpu/control").json()
    assert st_after["stale_binding_count"] == 0


def test_creative_rebind_enables_low_vram_on_4x16gb_target(tmp_path, monkeypatch):
    db.put(
        "creative_services",
        "h3-img-old",
        {
            "id": "h3-img-old",
            "name": "MiniMax-H3-Image · 4卡全速",
            "kind": "image-local",
            "checkpoint": "h3-image-int8",
            "model": str(tmp_path / "h3-img"),
            "runtime_id": "rt-v2",
            "gpu_uuids": list(OLD_GPUS),
            "low_vram": False,
        },
    )
    target_4x16 = [_v100(NEW_GPUS[i], i, 16384) for i in range(4)]
    rep = portable_gpu.rebind_creative_services(target_4x16, target_4x16, apply=True)
    assert rep["rebound"] == 1
    svc = db.get("creative_services", "h3-img-old")
    assert svc["gpu_uuids"] == NEW_GPUS
    assert svc["low_vram"] is True


def test_factory_reset_wipes_secrets_password_history_and_preserves_models_and_runtimes(
    client, state, tmp_path, monkeypatch
):
    from onecat.config import state_root

    root = state_root()

    # Seed pre-installed assets (MUST SURVIVE)
    model_dir = root / "models" / "Qwen3.8-27B"
    model_dir.mkdir(parents=True)
    weights_file = model_dir / "model.safetensors"
    weights_file.write_bytes(b"precious-weights")
    db.put(
        "models",
        "m-qwen",
        {
            "id": "m-qwen",
            "name": "Qwen3.8-27B",
            "path": str(model_dir),
            "state": "downloaded",
            "verified": True,
        },
    )
    db.put("creative_components", "h3-image-int8", {"id": "h3-image-int8", "path": str(root / "models/h3")})
    db.put("runtimes", "rt-210", {"id": "rt-210", "name": "1CatRT 2.1.0", "validated": True})

    # Seed custom local profile (should stay portable with empty gpu_uuids)
    db.put(
        "profiles",
        "p-custom",
        {
            "id": "p-custom",
            "name": "Custom Local",
            "model_path": str(model_dir),
            "runtime_id": "rt-210",
            "gpu_uuids": list(OLD_GPUS),
            "tensor_parallel_size": 4,
            "portable_gpu_binding": False,
        },
    )

    # Seed .1cw pack cache (optional clear)
    pack_dir = root / "cache" / "packs" / "qwen-pack"
    pack_dir.mkdir(parents=True)
    (pack_dir / "rank0.1cw").write_bytes(b"packed-cache-data")

    # Seed user/factory test artifacts (MUST BE WIPED)
    db.put("secrets", "modelscope", {"token": "ms-secret-token"})
    db.put("agent_projects", "proj-1", {"id": "proj-1", "name": "test-proj"})
    db.put("creative_runs", "crun-1", {"id": "crun-1", "state": "completed"})
    db.put("gpu_policies", OLD_GPUS[0], {"id": OLD_GPUS[0], "power_limit_w": 185})
    db.put("diagnostics", "session", {"active": True, "code": "TEST-1234"})
    old_install_id = crash_reporter.get_install_id()
    assert old_install_id

    chat_store.upsert_chat_thread(
        {"id": "t-1", "title": "Factory test chat", "modelType": "llm", "createdAt": 1}
    )
    (root / "logs" / "engine.log").write_text("secret test log")
    (root / "attachments").mkdir(exist_ok=True)
    (root / "attachments" / "pic.png").write_bytes(b"png")

    with db.connect() as conn:
        conn.execute(
            "INSERT INTO credentials VALUES('api-digest','Test API Key','inference',NULL,1.0,'oc_test')"
        )
        conn.execute(
            "INSERT INTO requests(id,started,model,status) VALUES('req-1',1.0,'qwen',200)"
        )

    db.put(
        "settings",
        "main",
        {
            **db.settings(),
            "autostart_profile": "p-custom",
            "restore_model_on_boot": True,
            "locale": "en",
            "theme": "dark",
            "port": 8889,
        },
    )

    # Preview reports accurate preserved & cleared counts
    prev = client.get("/api/system/factory-reset/preview")
    assert prev.status_code == 200
    pdata = prev.json()
    assert pdata["preserved"]["models_count"] == 1
    assert pdata["preserved"]["creative_components_count"] == 1
    assert pdata["preserved"]["runtimes_count"] == 1
    assert pdata["preserved"]["pack_cache_bytes"] == len(b"packed-cache-data")
    assert pdata["cleared"]["chat_threads_count"] == 1
    assert pdata["cleared"]["api_keys_count"] == 1
    assert pdata["cleared"]["agent_projects_count"] == 1
    assert pdata["cleared"]["creative_runs_count"] == 1
    assert pdata["cleared"]["requests_count"] == 1

    # Wrong password is rejected with 401 and modifies nothing
    bad = client.post(
        "/api/system/factory-reset",
        json={"current_password": "wrong-password", "clear_pack_cache": True},
    )
    assert bad.status_code == 401
    assert db.get("auth", "admin") is not None

    # Correct password ("test-only-password" from conftest client fixture) executes factory reset
    ok = client.post(
        "/api/system/factory-reset",
        json={"current_password": "test-only-password", "clear_pack_cache": True, "oem_mode": True},
    )
    assert ok.status_code == 200, ok.text
    res = ok.json()
    assert res["ok"] is True
    assert res["initialized"] is False
    assert res["preserved_models"] == 1
    assert res["preserved_runtimes"] == 1
    assert res["cleared_pack_cache"] is True

    # Auth & OOBE check: initialized is now False, customer can activate fresh!
    auth_st = client.get("/api/auth/status").json()
    assert auth_st == {"initialized": False, "authenticated": False}
    probe = client.get("/api/onboarding/probe").json()
    assert probe["initialized"] is False
    assert probe["has_models"] is True
    assert probe["models_count"] == 1
    assert probe["has_runtime"] is True

    # Preserved assets untouched
    assert weights_file.read_bytes() == b"precious-weights"
    assert db.get("models", "m-qwen") is not None
    assert db.get("creative_components", "h3-image-int8") is not None
    assert db.get("runtimes", "rt-210") is not None

    # Custom profile survived but is unbound & portable for target machine
    p_after = db.get("profiles", "p-custom")
    assert p_after["gpu_uuids"] == []
    assert p_after["portable_gpu_binding"] is True

    # Sensitive/test state completely wiped
    assert db.get("secrets", "modelscope") is None
    assert db.all_records("agent_projects") == []
    assert db.all_records("creative_runs") == []
    assert db.all_records("gpu_policies") == []
    assert db.all_records("diagnostics") == []
    assert not (root / "studio.db").exists()
    assert not (root / "logs" / "engine.log").exists()
    assert not (root / "attachments" / "pic.png").exists()
    assert not pack_dir.exists()

    # Settings reset cleanly while keeping port & model_directory
    s_after = db.settings()
    assert s_after["port"] == 8889
    assert s_after["autostart_profile"] is None
    assert s_after["restore_model_on_boot"] is False
    assert s_after["locale"] == "zh-CN"
    assert s_after["theme"] == "system"

    # Install ID regenerated fresh (never cloned!)
    new_install_id = crash_reporter.get_install_id()
    assert new_install_id != old_install_id

    # End customer can immediately complete OOBE setup with their OWN new password!
    setup_resp = client.post(
        "/api/auth/setup",
        json={"password": "customer-new-password-999", "locale": "zh-CN", "theme": "dark"},
    )
    assert setup_resp.status_code == 200
    assert client.get("/api/auth/status").json() == {"initialized": True, "authenticated": True}


def test_factory_reset_clears_dangling_default_profile_id_and_protects_model_dir(state):
    from onecat.config import state_root

    root = state_root()
    model_dir = root / "models" / "Qwen-Catalog"
    model_dir.mkdir(parents=True)
    weights = model_dir / "model.safetensors"
    weights.write_bytes(b"keep-me-safe")

    db.put(
        "models",
        "m-cat",
        {
            "id": "m-cat",
            "name": "Qwen-Catalog",
            "catalog_id": "Qwen/Qwen3-32B",
            "path": str(model_dir),
            "default_profile_id": "deleted-test-profile",
            "verified": True,
        },
    )
    db.put(
        "profiles",
        "deleted-test-profile",
        {
            "id": "deleted-test-profile",
            "name": "Old Factory Test Profile",
            "model_path": str(model_dir),
            "catalog_id": "Qwen/Qwen3-32B",
            "runtime_id": "rt-210",
            "gpu_uuids": list(OLD_GPUS),
            "tensor_parallel_size": 4,
        },
    )
    # Misconfigured pack_cache_directory pointing to a parent of model_directory must NEVER wipe models!
    db.put(
        "settings",
        "main",
        {**db.settings(), "model_directory": str(root / "models"), "pack_cache_directory": str(root)},
    )

    factory_reset.execute(clear_pack_cache=True, oem_mode=True, stop_running=False)
    assert weights.read_bytes() == b"keep-me-safe"
    assert db.get("models", "m-cat")["default_profile_id"] is None
    assert db.get("profiles", "deleted-test-profile") is None
