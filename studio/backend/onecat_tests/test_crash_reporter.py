# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
from __future__ import annotations

import json
import time

import httpx
import pytest

from onecat import crash_reporter, db


@pytest.fixture(autouse=True)
def _allow_telemetry_in_test(monkeypatch):
    monkeypatch.setenv("ONECAT_TELEMETRY_ALLOW_IN_TESTS", "1")
    monkeypatch.delenv("ONECAT_TELEMETRY_DISABLED", raising=False)
    monkeypatch.delenv("DO_NOT_TRACK", raising=False)


def test_crash_reporter_enablement_and_opt_out(monkeypatch):
    assert crash_reporter.is_enabled() is True

    monkeypatch.setenv("ONECAT_TELEMETRY_DISABLED", "1")
    assert crash_reporter.is_enabled() is False
    monkeypatch.delenv("ONECAT_TELEMETRY_DISABLED")

    monkeypatch.setenv("DO_NOT_TRACK", "1")
    assert crash_reporter.is_enabled() is False
    monkeypatch.delenv("DO_NOT_TRACK")

    st = db.settings()
    st["telemetry_crash_reports"] = False
    db.put("settings", "main", st)
    assert crash_reporter.is_enabled() is False


def test_crash_reporter_zero_pii_sanitization(tmp_path):
    secret_model_dir = tmp_path / "secret-client-models" / "acme-proprietary-70b"
    secret_model_dir.mkdir(parents=True)
    log_file = tmp_path / "engine.log"
    log_file.write_text(
        "\n".join(
            [
                "Loading model from " + str(secret_model_dir),
                "User path /home/alice/work/secret.py and /Users/bob/docs",
                "Listening on 192.168.1.50:8888 with GPU-12345678-1234-1234-1234-1234567890ab",
                'DEBUG request {"messages": [{"role": "user", "content": "my private trade secret"}]}',
                "Authorization: Bearer oc_SuperSecretToken1234567890",
                "CUDA out of memory. Tried to allocate 4.00 GiB",
            ]
        ),
        encoding="utf-8",
    )
    db.put(
        "models",
        "m-custom",
        {
            "id": "m-custom",
            "name": "acme-proprietary-70b",
            "path": str(secret_model_dir),
            "architectures": ["LlamaForCausalLM"],
            "quantization": "nvfp4",
            "model_type": "llama",
        },
    )

    ok = crash_reporter.report_llm_failure(
        event_type="llm_startup_failed",
        profile={
            "model_path": str(secret_model_dir),
            "tensor_parallel_size": 4,
            "max_model_len": 131072,
            "kv_cache_dtype": "fp8_e4m3",
            "extra_args": ["--enable-prefix-caching", "--api-key", "oc_SuperSecretToken1234567890"],
        },
        error="CUDA out of memory while loading " + str(secret_model_dir),
        logfile=log_file,
    )
    assert ok is True

    q = db.get(crash_reporter.TELEMETRY_BUCKET, crash_reporter.QUEUE_KEY)
    assert q and len(q["items"]) == 1
    rep = q["items"][0]
    blob = json.dumps(rep, ensure_ascii=False)

    assert rep["event_type"] == "llm_startup_failed"
    assert rep["error_kind"] == "oom"
    assert rep["model"]["custom"] is True
    assert rep["model"]["catalog_id"] is None
    assert rep["model"]["architecture"] == "LlamaForCausalLM"
    assert rep["model"]["quantization"] == "nvfp4"
    assert rep["launch_params"]["extra_flags"] == ["--enable-prefix-caching", "--api-key"]

    # Zero PII assertions
    assert "acme-proprietary-70b" not in blob
    assert "alice" not in blob
    assert "bob" not in blob
    assert "192.168.1.50" not in blob
    assert "GPU-12345678" not in blob
    assert "my private trade secret" not in blob
    assert "oc_SuperSecretToken1234567890" not in blob
    assert "CUDA out of memory" in rep["log_tail"]


def test_crash_reporter_dedup_rate_limit_and_flush_failover(tmp_path, monkeypatch):
    log_file = tmp_path / "job-j1.log"
    log_file.write_text("RuntimeError: No space left on device\n", encoding="utf-8")

    # First report accepted
    assert crash_reporter.report_job_failure(
        job_id="j1",
        kind="download_model",
        payload={"catalog_id": "RedHatAI/Qwen3.8-27B-NVFP4", "source": "modelscope"},
        error="No space left on device (errno 28)",
    ) is True

    # Identical fingerprint within cooldown must be dropped
    assert crash_reporter.report_job_failure(
        job_id="j1",
        kind="download_model",
        payload={"catalog_id": "RedHatAI/Qwen3.8-27B-NVFP4", "source": "modelscope"},
        error="No space left on device (errno 28)",
    ) is False

    # Different event type (runtime install failure) accepted
    assert crash_reporter.report_job_failure(
        job_id="j2",
        kind="install_runtime",
        payload={"release_id": "1catrt-2.0.1", "release": {"version": "2.0.1", "runtime_kind": "native_v2"}},
        error="GLIBC_2.38 not found",
    ) is True

    # Creative failure accepted
    assert crash_reporter.report_creative_failure(
        event_type="creative_runtime_crash",
        service={"id": "svc-1", "kind": "h3-local", "checkpoint": "h3-video-int8", "gpu_uuids": ["g0", "g1"]},
        error="SIGSEGV in native worker",
    ) is True

    assert crash_reporter.has_pending() is True

    # Mock primary URL failing and fallback URL succeeding
    posted: list[tuple[str, dict]] = []

    class _Resp:
        def __init__(self, code: int):
            self.status_code = code

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, json=None):
            if "primary.example" in url:
                raise httpx.ConnectError("primary down")
            posted.append((url, json))
            return _Resp(201)

    monkeypatch.setenv("ONECAT_CRASH_REPORT_URL", "https://primary.example/api/diag/crash-reports,https://fallback.example/api/diag/crash-reports")
    monkeypatch.setattr(httpx, "Client", _FakeClient)

    sent = crash_reporter.flush_pending()
    assert sent == 3
    assert len(posted) == 3
    assert all(url == "https://fallback.example/api/diag/crash-reports" for url, _ in posted)
    assert {p["event_type"] for _, p in posted} == {
        "model_download_failed",
        "runtime_install_failed",
        "creative_runtime_crash",
    }
    assert {p["error_kind"] for _, p in posted} == {"disk_space", "driver_mismatch", "sigsegv"}
    assert crash_reporter.has_pending() is False


def test_crash_reporter_reads_driver_key_scrubs_hostname_and_lifecycle_hook(tmp_path, monkeypatch):
    import socket
    from onecat import engine, gpu, lifecycle

    monkeypatch.setattr(
        gpu,
        "snapshot",
        lambda: {
            "driver": "580.196.07",
            "gpus": [{"name": "Tesla V100-SXM2-32GB", "memory_total_mib": 32768}],
        },
    )
    host = socket.gethostname()
    pack_dir = tmp_path / "private-pack-client-x"
    pack_dir.mkdir()
    ok = crash_reporter.report_llm_failure(
        event_type="llm_runtime_crash",
        profile={
            "name": "MySecretClientModel",
            "model_path": str(tmp_path / "m"),
            "pack_dir": str(pack_dir),
        },
        error=f"Crash on {host} while reading {pack_dir} for MySecretClientModel",
    )
    assert ok is True
    q = db.get(crash_reporter.TELEMETRY_BUCKET, crash_reporter.QUEUE_KEY)
    rep = q["items"][-1]
    assert rep["hardware"]["driver_version"] == "580.196.07"
    blob = json.dumps(rep, ensure_ascii=False)
    if len(host) >= 4:
        assert host not in blob
    assert "private-pack-client-x" not in blob
    assert "MySecretClientModel" not in blob

    # Verify lifecycle._reconcile_one hooks crash_reporter on unexpected exit
    reported = []
    monkeypatch.setattr(
        crash_reporter,
        "report_llm_failure",
        lambda **kw: reported.append(kw) or True,
    )
    monkeypatch.setattr(lifecycle, "same_process", lambda pid, created: False)
    monkeypatch.setattr(lifecycle, "patch_instance", lambda data, patch: True)
    monkeypatch.setattr(
        engine,
        "diagnose_unexpected_exit",
        lambda data: ("Segmentation fault", {"kind": "sigsegv", "exit_code": -11}),
    )
    fake_inst = {
        "instance_id": "inst-dead",
        "state": "ready",
        "pid": 999999,
        "process_created": 1234.0,
        "owned": True,
        "profile_id": "prof-1",
        "profile": {"name": "demo", "model_path": str(tmp_path / "m")},
        "runtime_id": "rt-1",
        "log_file": "engine.log",
    }
    assert lifecycle._reconcile_one(fake_inst) is True
    assert len(reported) == 1
    assert reported[0]["event_type"] == "llm_runtime_crash"
    assert reported[0]["crash_kind"] == "sigsegv"
    assert reported[0]["exit_code"] == -11


def test_crash_relay_rejects_nan_timestamp(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path

    relay_path = Path(__file__).resolve().parents[3] / "tools" / "crash_relay_server.py"
    spec = importlib.util.spec_from_file_location("crash_relay_server_test", relay_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "DB_PATH", tmp_path / "relay.db")

    # NaN / Inf timestamps should safely fall back to finite wall clock time
    assert mod._insert_report(
        {
            "report_id": "rep-nan-1",
            "ts": float("nan"),
            "fingerprint": "fp-1",
            "event_type": "llm_runtime_crash",
            "error_kind": "sigsegv",
        }
    ) is True
    samples = mod._query_fingerprint("fp-1")
    assert len(samples) == 1
    assert samples[0]["report_id"] == "rep-nan-1"

