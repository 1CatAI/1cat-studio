# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""End-to-end tests for unified Studio + 1Cat-vLLM runtime OTA and dual-mirror failover."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import re
import sqlite3
import tarfile
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import requests
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from onecat import catalog, db, runtime_releases, runtimes, update_protocol as protocol, updates

ROOT = Path(__file__).resolve().parents[3]


def _load_script(name: str):
    path = ROOT / "studio" / "scripts" / name
    spec = importlib.util.spec_from_file_location(name.replace("-", "_").removesuffix(".py"), path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _make_keypair():
    priv = Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(
        priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode()
    return priv, pub_b64


def _serve_files(files: dict[str, bytes]):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            data = files.get(self.path)
            if data is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def test_protocol_verifies_wheel_runtime_with_companions_and_rejects_tamper():
    priv, pub_b64 = _make_keypair()
    manifest = {
        "format": protocol.FORMAT,
        "package_format": "deb",
        "channel": "stable",
        "version": "0.8.0-abcdef1234",
        "source_commit": "a" * 40,
        "sequence": 400,
        "url": "http://45.192.107.73:8089/onecat/studio/onecat-studio_0.8.0.deb",
        "mirrors": ["http://156.226.174.161:8089/onecat/studio/onecat-studio_0.8.0.deb"],
        "sha256": "b" * 64,
        "size": 190_000_000,
        "unpacked_size": 500_000_000,
        "target": "linux-x86_64",
        "min_updater": 2,
        "key_id": "k1",
        "runtime": {
            "version": "1.6.0",
            "name": "1Cat-vLLM 1.6.0",
            "package_format": "wheel",
            "cuda": "12.8",
            "torch": "2.10.0",
            "python": "3.12",
            "url": "http://45.192.107.73:8089/onecat/runtime/1cat_vllm-1.6.0+cu128-cp312-cp312-linux_x86_64.whl",
            "mirrors": [
                "http://156.226.174.161:8089/onecat/runtime/1cat_vllm-1.6.0+cu128-cp312-cp312-linux_x86_64.whl"
            ],
            "sha256": "c" * 64,
            "size": 205_000_000,
            "companion_assets": [
                {
                    "name": "flash_attn_v100-1.6.0-cp312-cp312-linux_x86_64.whl",
                    "url": "http://45.192.107.73:8089/onecat/runtime/flash_attn_v100-1.6.0-cp312-cp312-linux_x86_64.whl",
                    "mirrors": [
                        "http://156.226.174.161:8089/onecat/runtime/flash_attn_v100-1.6.0-cp312-cp312-linux_x86_64.whl"
                    ],
                    "sha256": "d" * 64,
                    "size": 45_000_000,
                }
            ],
        },
    }
    manifest["signature"] = base64.b64encode(priv.sign(protocol.canonical(manifest))).decode()
    verified = protocol.verify(manifest, keys={"k1": pub_b64})
    assert verified["runtime"]["package_format"] == "wheel"
    assert len(verified["runtime"]["companion_assets"]) == 1

    bad = json.loads(json.dumps(manifest))
    bad["runtime"]["companion_assets"][0]["url"] = "http://evil.test/a.whl"
    with pytest.raises(ValueError, match="signature"):
        protocol.verify(bad, keys={"k1": pub_b64})

    bad_fmt = json.loads(json.dumps(manifest))
    bad_fmt["runtime"]["package_format"] = "zip"
    bad_fmt["signature"] = base64.b64encode(priv.sign(protocol.canonical(bad_fmt))).decode()
    with pytest.raises(ValueError, match="package format"):
        protocol.verify(bad_fmt, keys={"k1": pub_b64})


def test_updater_archive_staging_and_skip_when_version_matches(tmp_path, monkeypatch):
    updater = _load_script("onecat-studio-updater.py")
    state = tmp_path / "ota-state"
    state.mkdir(exist_ok=True)

    # Build a fake portable runtime archive (.onecat.tar.gz)
    orig_prefix = "/tmp/original-export-dir"
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
        meta_bytes = json.dumps(
            {
                "format": "onecat-runtime-v1",
                "name": "1Cat-vLLM 1.6.0",
                "original_prefix": orig_prefix,
                "python_home": "python/cpython-3.12",
            }
        ).encode()
        info = tarfile.TarInfo("onecat-runtime.json")
        info.size = len(meta_bytes)
        tf.addfile(info, io.BytesIO(meta_bytes))

        cfg_bytes = f"home = {orig_prefix}/python/cpython-3.12/bin\n".encode()
        cfg_info = tarfile.TarInfo("env/pyvenv.cfg")
        cfg_info.size = len(cfg_bytes)
        tf.addfile(cfg_info, io.BytesIO(cfg_bytes))

        py_bytes = b"#!/bin/sh\necho RUNTIME_OK=1.6.0\n"
        py_info = tarfile.TarInfo("python/cpython-3.12/bin/python3.12")
        py_info.size = len(py_bytes)
        py_info.mode = 0o755
        tf.addfile(py_info, io.BytesIO(py_bytes))

        env_py = tarfile.TarInfo("env/bin/python")
        env_py.type = tarfile.SYMTYPE
        env_py.linkname = "../../python/cpython-3.12/bin/python3.12"
        tf.addfile(env_py)

    archive_bytes = tar_buf.getvalue()
    archive_sha = hashlib.sha256(archive_bytes).hexdigest()

    srv, base_url = _serve_files({"/rt-1.6.0.tar.gz": archive_bytes})
    try:
        # Mock smoke test so it runs cleanly regardless of host python/torch
        monkeypatch.setattr(updater, "_smoke_test_runtime", lambda py, st: "1.6.0")
        statuses = []
        manifest = {
            "runtime": {
                "name": "1Cat-vLLM 1.6.0",
                "version": "1.6.0",
                "package_format": "runtime-tar.gz",
                "url": "http://127.0.0.1:1/unreachable.tar.gz",
                "mirrors": [f"{base_url}/rt-1.6.0.tar.gz"],
                "sha256": archive_sha,
                "size": len(archive_bytes),
                "notes": "Loop + DSpark7",
            }
        }
        res = updater.stage_bundled_runtime(
            manifest,
            state,
            "0123456789abcdef",
            lambda stage, **kw: statuses.append((stage, kw)),
        )
        assert res is not None and res["skipped"] is False
        rt_root = state / "runtimes" / "onecat-vllm-1.6.0"
        assert (rt_root / "env" / "bin" / "python").exists()
        assert str(rt_root) in (rt_root / "env" / "pyvenv.cfg").read_text()

        marker = state / "updates" / "pending-runtime.json"
        assert marker.is_file()
        marker_data = json.loads(marker.read_text())
        assert marker_data["install_directory"] == str(rt_root)
        assert marker_data["path"] == str(rt_root)
        assert marker_data["version"] == "1.6.0"

        # Seed DB with registered 1.6.0+cu128 runtime -> next OTA must skip re-downloading
        with sqlite3.connect(state / "onecat.db") as conn:
            conn.execute(
                "CREATE TABLE records (bucket TEXT, id TEXT, data TEXT, updated REAL, PRIMARY KEY(bucket, id))"
            )
            conn.execute(
                "INSERT INTO records VALUES (?, ?, ?, ?)",
                (
                    "runtimes",
                    "1cat-vllm-1.6.0",
                    json.dumps(
                        {
                            "id": "1cat-vllm-1.6.0",
                            "name": "1Cat-vLLM 1.6.0",
                            "validated": True,
                            "python_path": str(rt_root / "env" / "bin" / "python"),
                            "install_directory": str(rt_root),
                            "capabilities": {"distribution_version": "1.6.0+cu128"},
                        }
                    ),
                    1.0,
                ),
            )
        skipped = updater.stage_bundled_runtime(
            manifest,
            state,
            "fedcba9876543210",
            lambda stage, **kw: None,
        )
        assert skipped is not None and skipped["skipped"] is True
    finally:
        srv.shutdown()


def test_updater_wheel_fast_clone_and_swap(tmp_path, monkeypatch):
    updater = _load_script("onecat-studio-updater.py")
    state = tmp_path / "ota-wheel-state"
    state.mkdir(exist_ok=True)
    old_rt = state / "runtimes" / "1cat-vllm-1.5.5"
    (old_rt / "python" / "cpython-3.12" / "bin").mkdir(parents=True)
    py_bin = old_rt / "python" / "cpython-3.12" / "bin" / "python3.12"
    py_bin.write_text("#!/bin/sh\n")
    py_bin.chmod(0o755)
    (old_rt / "env" / "bin").mkdir(parents=True)
    (old_rt / "env" / "pyvenv.cfg").write_text(f"home = {old_rt}/python/cpython-3.12/bin\n")
    (old_rt / "env" / "bin" / "python").symlink_to("../../python/cpython-3.12/bin/python3.12")
    (old_rt / "env" / "bin" / "vllm").write_text(f"#!{old_rt}/env/bin/python\nprint('vllm')\n")

    with sqlite3.connect(state / "onecat.db") as conn:
        conn.execute(
            "CREATE TABLE records (bucket TEXT, id TEXT, data TEXT, updated REAL, PRIMARY KEY(bucket, id))"
        )
        conn.execute(
            "INSERT INTO records VALUES (?, ?, ?, ?)",
            (
                "runtimes",
                "1cat-vllm-1.5.5",
                json.dumps(
                    {
                        "id": "1cat-vllm-1.5.5",
                        "name": "1Cat-vLLM 1.5.5",
                        "validated": True,
                        "managed": True,
                        "python_path": str(old_rt / "env" / "bin" / "python"),
                        "install_directory": str(old_rt),
                        "capabilities": {
                            "python_version": "3.12.13",
                            "torch_version": "2.10.0+cu128",
                            "cuda_version": "12.8",
                            "distribution_version": "1.5.5+cu128",
                        },
                    }
                ),
                1.0,
            ),
        )

    # Create a tiny valid wheel zip
    whl_buf = io.BytesIO()
    with zipfile.ZipFile(whl_buf, "w") as zf:
        zf.writestr(
            "1cat_vllm-1.6.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: 1cat-vllm\nVersion: 1.6.0+cu128\nRequires-Dist: torch==2.10.0\n",
        )
    whl_bytes = whl_buf.getvalue()
    whl_sha = hashlib.sha256(whl_bytes).hexdigest()
    whl_name = "1cat_vllm-1.6.0+cu128-cp312-cp312-linux_x86_64.whl"

    srv, base_url = _serve_files({f"/{whl_name}": whl_bytes})
    uv_calls = []
    try:
        monkeypatch.setattr(updater, "_find_uv_binary", lambda: "/opt/onecat-studio/uv")
        monkeypatch.setattr(updater, "_read_installed_torch_pins", lambda py, st: ["torch==2.10.0+cu128"])
        monkeypatch.setattr(updater, "_smoke_test_runtime", lambda py, st: "1.6.0+cu128")

        class FakeProc:
            returncode = 0
            stdout = "ok"
            stderr = ""

        def fake_run(cmd, **kw):
            uv_calls.append(cmd)
            return FakeProc()

        monkeypatch.setattr(updater, "_run_as_service_user", fake_run)
        manifest = {
            "runtime": {
                "name": "1Cat-vLLM 1.6.0",
                "version": "1.6.0",
                "package_format": "wheel",
                "cuda": "12.8",
                "torch": "2.10.0",
                "python": "3.12",
                "url": f"{base_url}/{whl_name}",
                "mirrors": [],
                "sha256": whl_sha,
                "size": len(whl_bytes),
            }
        }
        res = updater.stage_bundled_runtime(
            manifest, state, "1122334455667788", lambda stage, **kw: None
        )
        assert res is not None and res["cloned"] is True and res["skipped"] is False
        new_rt = state / "runtimes" / "onecat-vllm-1.6.0"
        assert (new_rt / "env" / "bin" / "python").exists()
        assert str(new_rt) in (new_rt / "env" / "bin" / "vllm").read_text()
        assert any("uninstall" in c and "1cat-vllm" in c for c in uv_calls)
        assert any("install" in c and "--offline" in c for c in uv_calls)
        # Old runtime untouched (zero disruption to running inference)
        assert (old_rt / "env" / "bin" / "python").exists()
    finally:
        srv.shutdown()


def test_register_staged_runtime_saves_main_settings_and_migrates_default_profiles(state, tmp_path, monkeypatch):
    rt_dir = state / "runtimes" / "onecat-vllm-1.6.0"
    (rt_dir / "env" / "bin").mkdir(parents=True)
    py_path = rt_dir / "env" / "bin" / "python"
    py_path.write_text("#!/bin/sh\n")
    py_path.chmod(0o755)

    # Seed old runtime, managed default profile, custom profile, and active running engine
    db.put(
        "runtimes",
        "1cat-vllm-1.5.5",
        {
            "id": "1cat-vllm-1.5.5",
            "name": "1Cat-vLLM 1.5.5",
            "validated": True,
            "python_path": str(tmp_path / "old-py"),
            "capabilities": {"distribution_version": "1.5.5+cu128"},
        },
    )
    db.put(
        "profiles",
        "p-default",
        {
            "id": "p-default",
            "name": "Qwen Default",
            "source": "auto-default",
            "runtime_id": "1cat-vllm-1.5.5",
        },
    )
    db.put(
        "profiles",
        "p-custom",
        {
            "id": "p-custom",
            "name": "User Pinned",
            "source": "custom",
            "runtime_id": "1cat-vllm-1.5.5",
        },
    )
    db.put(
        "engine",
        "active",
        {
            "state": "running",
            "pid": 99999,
            "profile": {"id": "p-default", "runtime_id": "1cat-vllm-1.5.5"},
        },
    )

    marker = state / "updates" / "pending-runtime.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        json.dumps(
            {
                "name": "1Cat-vLLM 1.6.0",
                "version": "1.6.0",
                "install_directory": str(rt_dir),
                "path": str(rt_dir),
            }
        )
    )

    def fake_inspect(record):
        rec = {
            **record,
            "validated": True,
            "capabilities": {"distribution_version": "1.6.0+cu128", "vllm_version": "1.6.0"},
        }
        db.put("runtimes", rec["id"], rec)
        return rec

    monkeypatch.setattr(runtimes, "inspect_runtime", fake_inspect)
    registered = runtimes.register_staged_ota_runtime()
    assert registered is not None and registered["id"] == "1cat-vllm-1.6.0"
    assert not marker.exists()
    assert db.settings().get("default_runtime_id") == "1cat-vllm-1.6.0"
    assert db.get("profiles", "p-default")["runtime_id"] == "1cat-vllm-1.6.0"
    assert db.get("profiles", "p-custom")["runtime_id"] == "1cat-vllm-1.5.5"

    # updates.check() reports runtime_restart_pending because live engine still runs on 1.5.5
    monkeypatch.setattr(updates, "fetch", lambda force=False: (_ for _ in ()).throw(OSError("offline")))
    info = updates.check(force=True)
    assert info["runtime_restart_pending"] is not None
    assert info["runtime_restart_pending"]["running_version"] == "1.5.5"
    assert info["runtime_restart_pending"]["ready_version"] == "1.6.0"


def test_runtime_mirror_catalog_uses_hk_primary_and_de_fallback(monkeypatch):
    monkeypatch.delenv("ONECAT_RUNTIME_CATALOG_URL", raising=False)
    urls = runtime_releases.candidate_mirror_catalog_urls()
    assert urls[0] == "http://155.103.158.49:8089/onecat/runtimes/index.json"
    assert urls[1] == "http://156.226.174.161:8089/onecat/runtimes/index.json"
    assert all("211.154.19.149" not in u for u in urls)

    priv, pub_b64 = _make_keypair()
    name = "1cat_vllm-1.5.5+cu128-cp312-cp312-linux_x86_64.whl"
    sha = "b86bb78787c08dcd686bf69d75898732cff698fd46a8eb48b36700eca4f4ffe1"
    catalog_payload = {
        "format": runtime_releases.MIRROR_CATALOG_FORMAT,
        "key_id": "k1",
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
                        "mirror_url": f"http://155.103.158.49:8089/onecat/runtimes/{name}",
                        "mirror_urls": [f"http://156.226.174.161:8089/onecat/runtimes/{name}"],
                        "sha256": sha,
                        "bytes": 202345401,
                    }
                ],
            }
        ],
    }
    catalog_payload["signature"] = base64.b64encode(
        priv.sign(protocol.canonical(catalog_payload))
    ).decode()

    tried = []

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return catalog_payload

    def fake_get(url, **kw):
        tried.append(url)
        if len(tried) == 1:
            raise requests.ConnectionError("HK unreachable")
        return FakeResp()

    orig_verify = runtime_releases.verify_mirror_catalog
    monkeypatch.setattr(runtime_releases.requests, "get", fake_get)
    monkeypatch.setattr(
        runtime_releases,
        "verify_mirror_catalog",
        lambda p: orig_verify(p, keys={"k1": pub_b64}),
    )

    items = runtime_releases.fetch_mirror_releases()
    assert len(tried) == 2
    assert tried[0].startswith("http://155.103.158.49:8089/")
    assert tried[1].startswith("http://156.226.174.161:8089/")
    dl_urls = runtime_releases.wheel_download_urls(items[0]["assets"][0])
    assert dl_urls[0] == f"http://155.103.158.49:8089/onecat/runtimes/{name}"
    assert dl_urls[1] == f"http://156.226.174.161:8089/onecat/runtimes/{name}"


def test_publish_runtime_catalog_strips_local_build_tag_from_github_tag(tmp_path):
    mod = _load_script("publish-runtime-catalog.py")
    wheel = tmp_path / "1cat_vllm-1.6.1+cu128-cp312-cp312-linux_x86_64.whl"
    wheel.write_bytes(b"fake-wheel-bytes")
    entry = mod.build_entry(
        version="1.6.1+cu128",
        wheel_path=wheel,
        mirror_base_url="http://45.192.107.73:8089/onecat/runtimes",
        mirror_fallback_urls=["http://156.226.174.161:8089/onecat/runtimes"],
    )
    assert entry["version"] == "1.6.1+cu128"
    assert entry["tag"] == "v1.6.1"
    assert entry["evidence"] == "https://github.com/1CatAI/1Cat-vLLM/releases/tag/v1.6.1"
    assert entry["url"].endswith("/releases/download/v1.6.1/" + wheel.name)
    # ID must match both legacy Studio clients (no '+') and current clients.
    assert "+" not in entry["id"]
    assert re.fullmatch(r"mirror-[a-zA-Z0-9._-]+-[a-f0-9]{12}", entry["id"])
    assert runtimes.VALID_RUNTIME_RELEASE_ID.fullmatch(entry["id"])


def test_runtime_release_id_validator_accepts_pep440_local_and_rejects_traversal():
    assert runtimes.VALID_RUNTIME_RELEASE_ID.fullmatch("mirror-1.6.1-cu128-d6e3ffd146da")
    assert runtimes.VALID_RUNTIME_RELEASE_ID.fullmatch("mirror-1.6.1+cu128-d6e3ffd146da")
    assert runtimes.VALID_RUNTIME_RELEASE_ID.fullmatch("1cat-vllm-1.6.1+cu128")
    assert runtimes.VALID_RUNTIME_RELEASE_ID.fullmatch("github-123456-0123456789ab")
    assert not runtimes.VALID_RUNTIME_RELEASE_ID.fullmatch("mirror-../escape-0123456789ab")
    assert not runtimes.VALID_RUNTIME_RELEASE_ID.fullmatch("mirror-1.6.1/bad-0123456789ab")


def test_publish_deb_wheel_runtime_keeps_min_updater_1_for_legacy_clients(tmp_path, monkeypatch):
    mod = _load_script("publish-deb-update.py")
    from cryptography.hazmat.primitives.serialization import NoEncryption, PrivateFormat

    priv = Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(
        priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode("ascii")

    key_file = tmp_path / "key.pem"
    key_file.write_bytes(priv.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    deb = tmp_path / "onecat-studio_0.7.14_amd64.deb"
    deb.write_bytes(b"fake-deb-bytes")
    out = tmp_path / "out"

    monkeypatch.setattr(
        mod,
        "_read_deb_metadata",
        lambda _p: (
            {
                "format": "onecat-studio-linux-v1",
                "version": "0.7.14-abcdef1234",
                "source_commit": "a" * 40,
                "sequence": 1796470000,
            },
            "0.7.14+1796470000.abcdef1234",
            100_000_000,
        ),
    )
    orig_verify = protocol.verify
    monkeypatch.setattr(protocol, "verify", lambda m, keys=None: orig_verify(m, keys={"k1": pub_b64}))

    manifest = mod.publish_deb(
        deb=deb,
        out=out,
        base_url="http://45.192.107.73:8089/onecat/studio",
        signing_key=key_file,
        key_id="k1",
        runtime={
            "name": "1Cat-vLLM 1.6.1+cu128",
            "version": "1.6.1+cu128",
            "package_format": "wheel",
            "url": "http://45.192.107.73:8089/onecat/runtime/1cat_vllm-1.6.1+cu128-cp312-cp312-linux_x86_64.whl",
            "sha256": "b" * 64,
            "size": 123456,
            "cuda": "12.8",
            "torch": "2.10.0",
            "python": "3.12",
        },
    )
    # Legacy 0.6.x~0.7.10 (UPDATER_VERSION=1) clients must NOT be blocked or try tarfile.open() on a .whl.
    assert manifest["min_updater"] == 1
    assert "url" not in manifest["runtime"]
    assert manifest["runtime"]["version"] == "1.6.1+cu128"
    assert manifest["runtime_wheel"]["package_format"] == "wheel"
    assert manifest["runtime_wheel"]["url"].endswith(".whl")


def test_updates_check_discovers_independent_runtime_without_studio_update(monkeypatch):
    monkeypatch.setattr(
        updates,
        "deployment",
        lambda: {
            "mode": "deb",
            "version": "0.7.14-abcdef1234",
            "source_commit": "a" * 40,
            "sequence": 1796470000,
        },
    )
    monkeypatch.setattr(updates, "deb_updater_available", lambda force=False: True)
    monkeypatch.setattr(updates, "busy_reason", lambda: None)
    monkeypatch.setattr(updates, "read_status", lambda: {})
    monkeypatch.setattr(
        updates,
        "_installed_runtime_summary",
        lambda: {"id": "1cat-vllm-1.5.5", "name": "1Cat-vLLM 1.5.5", "version": "1.5.5"},
    )
    monkeypatch.setattr(updates, "_active_engine_runtime_mismatch", lambda _cur: None)
    monkeypatch.setattr(
        updates,
        "fetch",
        lambda force=False: {
            "format": protocol.FORMAT,
            "package_format": "deb",
            "channel": "stable",
            "version": "0.7.14-abcdef1234",
            "sequence": 1796470000,
            "url": "http://45.192.107.73:8089/onecat/studio/onecat-studio_0.7.14_amd64.deb",
            "size": 1000,
            "notes": "",
        },
    )
    monkeypatch.setattr(
        updates,
        "_catalog_runtime_candidate",
        lambda force=False: {
            "id": "mirror-1.6.2-cu128-0123456789ab",
            "version": "1.6.2+cu128",
            "title": "1Cat-vLLM 1.6.2+cu128",
            "bytes": 288235517,
        },
    )
    result = updates.check(force=True)
    assert result["available"] is False
    rt = result["runtime_update"]
    assert rt is not None
    assert rt["needs_upgrade"] is True
    assert rt["can_direct_upgrade"] is True
    assert rt["release_id"] == "mirror-1.6.2-cu128-0123456789ab"
    assert rt["version"] == "1.6.2+cu128"
