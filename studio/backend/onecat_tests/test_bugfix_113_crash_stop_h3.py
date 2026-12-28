# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Regression tests for 1.1.3 support-loop fixes: BUG-01, BUG-02, BUG-03."""

from __future__ import annotations

import os
import signal
import subprocess
from pathlib import Path
from unittest import mock

import pytest
from onecat import crash_reporter, db, engine, jobs, lifecycle
from onecat.creative import generations, presets, services


def _native_1catrt_runtime(tmp_path: Path, rid: str = "rt-1catrt-2.1.0") -> dict:
    fake_bin = tmp_path / "onecat"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(fake_bin, 0o755)
    return {
        "id": rid,
        "name": "1CatRT 2.1.0",
        "kind": "native_v2",
        "validated": True,
        "python_path": str(fake_bin),
        "binary_path": str(fake_bin),
        "capabilities": {
            "runtime_kind": "native_v2",
            "version": "2.1.0",
            "h3_image_serve": True,
            "h3_video_serve": True,
        },
    }


def _legacy_python_runtime(tmp_path: Path, rid: str = "rt-vllm-1.6.1") -> dict:
    src = tmp_path / "vllm"
    (src / "video").mkdir(parents=True, exist_ok=True)
    (src / "image").mkdir(parents=True, exist_ok=True)
    (src / "model_executor" / "models" / "z_image").mkdir(parents=True, exist_ok=True)
    (src / "video" / "server.py").write_text("# denoise_progress\n", encoding="utf-8")
    (src / "video" / "protocol.py").write_text("# protocol\n", encoding="utf-8")
    (src / "image" / "server.py").write_text("# image\n", encoding="utf-8")
    (src / "model_executor" / "models" / "z_image" / "pipeline.py").write_text("# z\n", encoding="utf-8")
    return {
        "id": rid,
        "name": "1Cat-vLLM 1.6.1",
        "kind": "python_v1",
        "validated": True,
        "python_path": "/usr/bin/python3",
        "capabilities": {
            "runtime_kind": "python_v1",
            "version": "1.6.1",
            "source_path": str(src),
        },
    }


# ---------------------------------------------------------------------------
# BUG-01: False OOM classification from unknown fallback text & graceful stop
# ---------------------------------------------------------------------------


def test_bug01_classify_error_ignores_unknown_fallback_oom_hint():
    legacy_fallback = (
        "推理引擎进程已异常退出（未捕获具体报错，请查看运行日志或系统 dmesg 是否触发 OOM killer）。 / "
        "Engine process has exited unexpectedly."
    )
    assert crash_reporter.classify_error(legacy_fallback, "INFO normal log line", "unknown") == "unknown"
    assert crash_reporter.classify_error(legacy_fallback, "", None) == "unknown"

    # Real OOM in log_tail must still classify as oom even with fallback error text.
    assert (
        crash_reporter.classify_error(
            legacy_fallback,
            "torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 2.00 GiB",
            "unknown",
        )
        == "oom"
    )


def test_bug01_classify_error_and_diagnose_graceful_stop_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    logs = tmp_path / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log_text = (
        "INFO received SIGINT\n"
        "INFO server entering graceful drain (0 in-flight requests)\n"
        "WARN teardown timed out; forcing process exit\n"
    )
    (logs / "engine-inst1.log").write_text(log_text, encoding="utf-8")

    # classify_error must not misclassify teardown timeout as oom or generic timeout
    legacy_fallback = (
        "推理引擎进程已异常退出（未捕获具体报错，请查看运行日志或系统 dmesg 是否触发 OOM killer）。 / "
        "Engine process has exited unexpectedly."
    )
    assert crash_reporter.classify_error(legacy_fallback, log_text, "unknown") == "graceful_stop_timeout"

    # diagnose_unexpected_exit should identify graceful_stop_timeout cleanly
    monkeypatch.setattr("onecat.gpu.vram_occupancy", lambda: {"gpus": []})
    msg, detail = engine.diagnose_unexpected_exit({"log_file": "engine-inst1.log"})
    assert detail["kind"] == "graceful_stop_timeout"
    assert "OOM killer" not in msg

    # Benign/empty log should return unknown without "OOM killer"
    (logs / "engine-empty.log").write_text("INFO booted\n", encoding="utf-8")
    msg2, detail2 = engine.diagnose_unexpected_exit({"log_file": "engine-empty.log"})
    assert detail2["kind"] == "unknown"
    assert "oom killer" not in msg2.lower()


# ---------------------------------------------------------------------------
# BUG-02: engine.stop() vs engine.status() & lifecycle._reconcile_one() race
# ---------------------------------------------------------------------------


def test_bug02_status_and_reconcile_skip_stopping_and_maintenance(tmp_path, monkeypatch):
    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)

    inst = {
        "instance_id": "inst-stop-race",
        "launch_id": "inst-stop-race",
        "profile_id": "prof-1",
        "profile": {"id": "prof-1", "served_model_name": "m1", "gpu_uuids": ["GPU-0"]},
        "state": "stopping",
        "phase": "stopping",
        "pid": 999999,
        "process_created": 12345.0,
        "log_file": "engine-inst-stop-race.log",
    }
    db.put("engine_instances", "inst-stop-race", inst)
    db.put("engine", "active", inst)

    reported = []
    monkeypatch.setattr(crash_reporter, "report_llm_failure", lambda **kw: reported.append(kw))
    monkeypatch.setattr(engine, "same_process", lambda pid, created: False)
    monkeypatch.setattr(lifecycle, "same_process", lambda pid, created: False)

    # 1. state == "stopping" must not fail or report crash
    st = engine.status()
    assert not reported
    assert db.get("engine_instances", "inst-stop-race")["state"] == "stopping"
    assert st["state"] != "failed"
    assert lifecycle._reconcile_one(db.get("engine_instances", "inst-stop-race")) is False
    assert not reported

    # 2. state == "ready" while under stop_model / creative_start maintenance must not report crash
    for kind in ("stop_model", "releasing_model", "creative_start"):
        ready_inst = {**inst, "state": "ready", "phase": "ready"}
        db.put("engine_instances", "inst-stop-race", ready_inst)
        db.put("engine", "active", ready_inst)
        db.put("engine", "maintenance", {"job_id": "j1", "kind": kind, "global": True})
        engine.status()
        assert not reported, f"False crash reported during maintenance kind={kind}"
        assert db.get("engine_instances", "inst-stop-race")["state"] == "ready"
        assert lifecycle._reconcile_one(db.get("engine_instances", "inst-stop-race")) is False
        assert not reported

    # 3. Real crash (state == "ready", no maintenance) MUST still transition to failed & report
    db.delete("engine", "maintenance")
    ready_inst = {**inst, "state": "ready", "phase": "ready"}
    db.put("engine_instances", "inst-stop-race", ready_inst)
    db.put("engine", "active", ready_inst)
    monkeypatch.setattr(engine, "diagnose_unexpected_exit", lambda d: ("real crash", {"kind": "cuda_error"}))
    engine.status()
    assert len(reported) == 1
    assert reported[0]["event_type"] == "llm_runtime_crash"
    assert db.get("engine_instances", "inst-stop-race")["state"] == "failed"


def test_bug02_stop_marks_stopping_before_sigint_even_with_stale_state(tmp_path, monkeypatch):
    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)

    # DB has state="ready", while stale snapshot passed into _stop_single has state="loading"
    live_rec = {
        "instance_id": "inst-2",
        "launch_id": "inst-2",
        "profile_id": "prof-2",
        "profile": {"id": "prof-2", "served_model_name": "m2", "gpu_uuids": ["GPU-0"]},
        "state": "ready",
        "phase": "ready",
        "pid": 424242,
        "process_created": 777.0,
    }
    stale_rec = {**live_rec, "state": "loading", "phase": "loading_weights"}
    db.put("engine_instances", "inst-2", live_rec)
    db.put("engine", "active", live_rec)

    seen_states_at_signal = []
    alive_flag = [True]

    def fake_kill(pid, sig):
        if sig == signal.SIGINT:
            seen_states_at_signal.append(
                (
                    db.get("engine_instances", "inst-2")["state"],
                    db.get("engine", "active")["state"],
                )
            )
            alive_flag[0] = False

    monkeypatch.setattr(engine, "same_process", lambda pid, created: alive_flag[0])
    monkeypatch.setattr(os, "getpgid", lambda pid: pid + 1)
    monkeypatch.setattr(os, "kill", fake_kill)

    dummy_job = mock.MagicMock()
    engine._stop_single(dummy_job, stale_rec, force=True)

    assert seen_states_at_signal == [("stopping", "stopping")]
    assert db.get("engine_instances", "inst-2") is None
    assert db.get("engine", "active")["state"] == "stopped"


# ---------------------------------------------------------------------------
# BUG-03: Legacy h3-local / z-image preset must NEVER launch on native 1CatRT
# ---------------------------------------------------------------------------


def test_bug03_runtime_support_and_selection_exclude_1catrt_for_legacy_presets(tmp_path, monkeypatch):
    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    rt_native = _native_1catrt_runtime(tmp_path)
    rt_py = _legacy_python_runtime(tmp_path)
    db.put("runtimes", rt_native["id"], rt_native)

    # Checkpoint-aware runtime_support separates native H3 vs legacy Python recipes
    assert services.runtime_support(rt_native, "h3-local", checkpoint="h3-video-int8") is True
    assert services.runtime_support(rt_native, "h3-local", checkpoint="") is False
    assert services.runtime_support(rt_native, "image-local", checkpoint="h3-image-int8") is True
    assert services.runtime_support(rt_native, "image-local", checkpoint="z-image-turbo") is False
    assert services.python_media_runtime_support(rt_native, "h3-local") is False
    assert services.python_media_runtime_support(rt_native, "image-local") is False

    # Legacy presets.candidates() and generations.runtime_for() must NOT pick 1CatRT for legacy recipes
    monkeypatch.setattr(presets, "v100_devices", lambda min_mib=0: [])
    assert presets.candidates()[0] == []
    assert generations.runtime_for("h3-local", checkpoint="") is None
    assert generations.runtime_for("image-local", checkpoint="z-image-turbo") is None
    # Native H3 checkpoints MUST still pick 1CatRT
    assert generations.runtime_for("h3-local", checkpoint="h3-video-int8")["id"] == rt_native["id"]
    assert generations.runtime_for("image-local", checkpoint="h3-image-int8")["id"] == rt_native["id"]

    # Once a legacy Python runtime exists, legacy selectors pick only the Python runtime
    db.put("runtimes", rt_py["id"], rt_py)
    assert [r["id"] for r in presets.candidates()[0]] == [rt_py["id"]]
    assert generations.runtime_for("h3-local", checkpoint="")["id"] == rt_py["id"]
    assert generations.runtime_for("image-local", checkpoint="z-image-turbo")["id"] == rt_py["id"]


def test_bug03_legacy_h3_service_with_1catrt_rejected_before_popen(tmp_path, monkeypatch):
    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    rt_native = _native_1catrt_runtime(tmp_path)
    db.put("runtimes", rt_native["id"], rt_native)

    # Simulate an existing 1.1.2 SQLite record where legacy h3-local was paired with 1CatRT 2.1.0
    model_dir = tmp_path / "h3-model"
    for sub in ("text_encoder", "tokenizer", "processor", "video_vae", "audio_vae", "transformer"):
        (model_dir / "FL2VA" / sub).mkdir(parents=True, exist_ok=True)
    (model_dir / "FL2VA" / "transformer" / "config.json").write_text("{}", encoding="utf-8")
    (model_dir / "FL2VA" / "transformer" / "model.safetensors").write_bytes(b"0")

    svc = {
        "id": "svc-legacy-h3",
        "name": "Legacy H3",
        "kind": "h3-local",
        "runtime_id": rt_native["id"],
        "model": str(model_dir),
        "partition": "fl2va",
        "checkpoint": "",
        "attention_backend": "FLASH_ATTN_V100",
        "gpu_uuids": ["GPU-0", "GPU-1", "GPU-2", "GPU-3"],
    }
    db.put("creative_services", svc["id"], svc)

    jid = db.uid()
    db.put(
        "jobs",
        jid,
        {
            "id": jid,
            "kind": "creative_load",
            "state": "running",
            "payload": {"service_id": svc["id"]},
            "cancel_requested": False,
        },
    )
    popen_called = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: popen_called.append((a, kw)))

    job = jobs.Job(jid)
    with pytest.raises(ValueError, match="1CatRT"):
        services._lifecycle(job)

    assert not popen_called, "Rust onecat binary must never be launched with -m vllm.entrypoints.cli.video"

    # Also rejected at save() time
    with pytest.raises(ValueError, match="1CatRT"):
        services.save(
            services.Service(
                name="Legacy H3",
                kind="h3-local",
                runtime_id=rt_native["id"],
                model=str(model_dir),
                partition="fl2va",
                checkpoint="",
                gpu_uuids=["GPU-0", "GPU-1", "GPU-2", "GPU-3"],
            )
        )


def test_bug02_creative_stop_owned_and_instance_skip_stopping_crash(tmp_path, monkeypatch):
    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)

    sid = "svc-h3-video-stop-race"
    db.put("creative_services", sid, {"id": sid, "name": "H3 Video", "kind": "h3-local", "checkpoint": "h3-video-int8"})
    db.put(
        "creative_instances",
        sid,
        {
            "state": "stopping",
            "phase": "stopping",
            "pid": 888888,
            "process_created": 555.0,
            "argv": ["/opt/onecat", "video-serve"],
        },
    )

    reported = []
    monkeypatch.setattr(crash_reporter, "report_creative_failure", lambda **kw: reported.append(kw))
    monkeypatch.setattr(services, "same_process", lambda pid, created: False)

    # 1. instance() with state == "stopping" must NOT overwrite to failed or report crash
    inst = services.instance(sid)
    assert inst["state"] == "stopping"
    assert not reported

    # 2. stop_owned() must persist state="stopping" + owned_processes BEFORE sending SIGTERM
    db.put(
        "creative_instances",
        sid,
        {
            "state": "ready",
            "phase": "ready",
            "pid": 888889,
            "process_created": 556.0,
            "argv": ["/opt/onecat", "video-serve"],
        },
    )
    alive = [True]
    seen_before_kill = []

    class FakeProc:
        def cmdline(self):
            return ["/opt/onecat", "video-serve"]

    def fake_kill(pid, sig):
        if sig == signal.SIGTERM:
            cur = db.get("creative_instances", sid)
            seen_before_kill.append((cur.get("state"), dict(cur.get("owned_processes") or {})))
            alive[0] = False

    monkeypatch.setattr(services, "same_process", lambda pid, created: alive[0])
    monkeypatch.setattr(services.psutil, "Process", lambda pid: FakeProc())
    monkeypatch.setattr(services.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(services, "processes", lambda st: {888889: 556.0})
    monkeypatch.setattr(services.os, "kill", fake_kill)
    monkeypatch.setattr(services.gpu, "snapshot", lambda: {"gpus": []})

    services.stop_owned(sid)
    assert seen_before_kill == [("stopping", {"888889": 556.0})]
    assert db.get("creative_instances", sid)["state"] == "stopped"
    assert not reported

    # 3. Genuine unexpected creative crash (state == "ready") MUST still fail & report
    db.put(
        "creative_instances",
        sid,
        {"state": "ready", "phase": "ready", "pid": 888890, "process_created": 557.0},
    )
    monkeypatch.setattr(services, "same_process", lambda pid, created: False)
    crashed = services.instance(sid)
    assert crashed["state"] == "failed"
    assert len(reported) == 1
    assert reported[0]["event_type"] == "creative_runtime_crash"
