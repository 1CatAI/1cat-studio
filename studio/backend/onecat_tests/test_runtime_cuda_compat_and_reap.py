# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Tests for venv libcudart.so compat symlink, fatal startup fast-fail, and process-group reaping."""

from __future__ import annotations

import os
import signal
from pathlib import Path

from onecat import db, engine, models, runtime_environment


def test_runtime_environment_exposes_libcudart_compat_symlink(tmp_path, monkeypatch):
    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("LD_LIBRARY_PATH", "/custom/lib")

    venv = tmp_path / "rt" / "env"
    py = venv / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("#!/bin/sh\n")
    cuda_lib = venv / "lib" / "python3.12" / "site-packages" / "nvidia" / "cuda_runtime" / "lib"
    cuda_lib.mkdir(parents=True)
    cudart12 = cuda_lib / "libcudart.so.12"
    cudart12.write_bytes(b"fake-elf")

    env = runtime_environment.runtime_environment({"python_path": str(py), "environment": {}})
    ld_paths = env["LD_LIBRARY_PATH"].split(":")
    assert "/custom/lib" in ld_paths
    assert str(cuda_lib) in ld_paths
    compat_dir = Path(ld_paths[0])
    compat_link = compat_dir / "libcudart.so"
    assert compat_link.is_symlink()
    assert compat_link.resolve() == cudart12.resolve()


def test_fatal_startup_marker_detection():
    assert engine.has_fatal_startup_error(
        "RuntimeError: Engine core initialization failed. See root cause above."
    )
    assert engine.has_fatal_startup_error(
        "Exception: WorkerProc initialization failed due to an exception in a background process."
    )
    assert engine.has_fatal_startup_error("torch.OutOfMemoryError: CUDA out of memory.")
    assert engine.has_fatal_startup_error("OSError: [Errno 98] Address already in use")
    assert not engine.has_fatal_startup_error(
        "(Worker_TP0 pid=1) INFO [default_loader.py:628] Loading weights took 57.40 seconds"
    )


def test_stop_reaps_orphaned_process_group_even_after_main_exits(tmp_path, monkeypatch):
    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path / "state"))
    db.put(
        "engine",
        "active",
        {
            "state": "loading",
            "phase": "loading_weights",
            "pid": 42424,
            "process_created": 12345.0,
            "supervisor": "process_group",
            "profile_id": "p1",
            "profile": {"id": "p1"},
        },
    )
    # Main APIServer PID is already dead, but orphaned PleOffloadWorker remains in PGID 42424.
    monkeypatch.setattr(engine, "same_process", lambda pid, created: False)
    signals_sent: list[tuple[int, int]] = []
    alive_checks = {"n": 0}

    def fake_killpg(pgid: int, sig: int):
        signals_sent.append((pgid, sig))
        if sig == 0:
            alive_checks["n"] += 1
            if alive_checks["n"] >= 3:
                raise ProcessLookupError()

    monkeypatch.setattr(os, "killpg", fake_killpg)

    class DummyJob:
        def update(self, *args, **kwargs):
            pass

    engine.stop(DummyJob(), force=True)
    assert (42424, 0) in signals_sent
    assert (42424, signal.SIGTERM) in signals_sent
    assert db.get("engine", "active")["state"] == "stopped"


def test_runtime_manifest_ignores_docs_and_dotfiles_but_enforces_weights_and_configs():
    pinned = [
        {"path": ".gitattributes", "bytes": 10, "sha256": "a" * 64},
        {"path": "README.md", "bytes": 100, "sha256": "b" * 64},
        {"path": "config.json", "bytes": 200, "sha256": "c" * 64},
        {"path": "model-00001.safetensors", "bytes": 999, "sha256": "d" * 64},
    ]
    live_doc_drifted = [
        {"path": ".eval_results/gpqa.yaml", "bytes": 50, "sha256": "e" * 64},
        {"path": ".gitattributes", "bytes": 12, "sha256": "f" * 64},
        {"path": "README.md", "bytes": 150, "sha256": "1" * 64},
        {"path": "config.json", "bytes": 200, "sha256": "c" * 64},
        {"path": "model-00001.safetensors", "bytes": 999, "sha256": "d" * 64},
    ]
    assert models._runtime_manifest(live_doc_drifted) == models._runtime_manifest(pinned)

    live_weight_drifted = [
        {"path": "config.json", "bytes": 200, "sha256": "c" * 64},
        {"path": "model-00001.safetensors", "bytes": 999, "sha256": "9" * 64},
    ]
    assert models._runtime_manifest(live_weight_drifted) != models._runtime_manifest(pinned)


def test_studio_settings_accepts_default_runtime_id_on_port_change(tmp_path, monkeypatch):
    from onecat.schemas import StudioSettings

    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path / "state"))
    before = db.settings()
    before["default_runtime_id"] = "mirror-1.6.1-cu128-d6e3ffd146da"
    db.put("settings", "main", before)

    merged = {**db.settings(), "port": 9090}
    validated = StudioSettings.model_validate(merged).model_dump()
    assert validated["port"] == 9090
    assert validated["default_runtime_id"] == "mirror-1.6.1-cu128-d6e3ffd146da"


def test_glibc_mismatch_and_missing_chat_template_friendly_errors(tmp_path):
    from onecat import chat_runs

    log = tmp_path / "engine.log"
    log.write_text(
        "ImportError: /lib/x86_64-linux-gnu/libc.so.6: version `GLIBC_2.38' not found "
        "(required by /var/lib/onecat-studio-data/runtimes/r/env/lib/python3.12/site-packages/vllm/_C.abi3.so)\n"
    )
    msg = engine.engine_failure_message(log)
    assert "GLIBC_2.38" in msg
    assert "Ubuntu 24.04+" in msg

    formatted = chat_runs._format_upstream_chat_error(
        {
            "error": {
                "message": "Cannot use chat template functions because tokenizer.chat_template is not set and no template argument was passed!",
                "type": "BadRequestError",
                "code": 400,
            }
        }
    )
    assert "缺少对话模板" in formatted
    assert "chat_template.jinja" in formatted
