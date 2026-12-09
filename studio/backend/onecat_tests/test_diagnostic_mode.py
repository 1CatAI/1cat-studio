# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Tests for opt-in read-only Diagnostic Mode."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

from onecat import db, diagnostic_mode


@pytest.fixture()
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    monkeypatch.setenv("ONECAT_DIAG_SERVER_URL", "https://diag.invalid/api/diag")
    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)
    with diagnostic_mode._state_lock:
        diagnostic_mode._recent_events.clear()
        diagnostic_mode._pending_events.clear()
        diagnostic_mode._events_sent_count = 0
    yield tmp_path


def test_redaction_strips_secrets():
    raw = (
        "Authorization: Bearer sk_live_abcdef1234567890 "
        "api_key=mysecretvalue123 password=superpass "
        "https://user:topsecret@example.com/path ghp_1234567890abcdef123456"
    )
    redacted = diagnostic_mode.redact_text(raw)
    assert "sk_live_abcdef1234567890" not in redacted
    assert "mysecretvalue123" not in redacted
    assert "superpass" not in redacted
    assert "topsecret" not in redacted
    assert "ghp_1234567890abcdef123456" not in redacted

    nested = diagnostic_mode.redact_value({"token": "abc123", "nested": {"api_key": "xyz", "port": 8888}})
    assert nested["token"] == "<REDACTED>"
    assert nested["nested"]["api_key"] == "<REDACTED>"
    assert nested["nested"]["port"] == 8888


def test_disallowed_remote_action_rejected(isolated_state):
    ok, res = diagnostic_mode.execute_readonly_command("run_shell", {"cmd": "rm -rf /"})
    assert not ok
    assert res["error"] == "disallowed_action"
    audit = diagnostic_mode.get_audit_log()
    assert audit and audit[0]["action"] == "run_shell" and audit[0]["ok"] is False


def test_allowed_readonly_commands_and_offline_export(isolated_state, monkeypatch):
    (isolated_state / "logs" / "engine.log").write_text(
        "INFO starting vllm\nAuthorization: Bearer oc_secret123456789012\nERROR GLIBC_2.38 not found\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(diagnostic_mode.gpu, "snapshot", lambda: {"available": True, "devices": [{"index": 0, "name": "Tesla V100-SXM2-32GB", "memory_used_mb": 100, "memory_total_mb": 32768}]})
    monkeypatch.setattr(diagnostic_mode.gpu, "vram_occupancy", lambda: {"gpus": []})
    monkeypatch.setattr(diagnostic_mode.gpu, "control_available", lambda: True)
    monkeypatch.setattr(diagnostic_mode.gpu_diagnostics, "diagnose", lambda: {"ok": True})

    ok, res = diagnostic_mode.execute_readonly_command("tail_engine_log", {"lines": 50})
    assert ok
    assert "GLIBC_2.38 not found" in res["content"]
    assert "oc_secret123456789012" not in res["content"]

    ok_bad_job, res_bad_job = diagnostic_mode.execute_readonly_command("tail_job_log", {"job_id": "../../etc/passwd"})
    assert not ok_bad_job
    assert res_bad_job["error"] == "invalid_job_id"

    raw_zip = diagnostic_mode.export_bundle_zip()
    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
        names = set(zf.namelist())
        assert {"snapshot.json", "engine.log", "recent_events.json", "audit_log.json"}.issubset(names)
        snap = json.loads(zf.read("snapshot.json"))
        assert snap["schema_version"] == 1
        assert snap["gpus"]["devices"][0]["name"] == "Tesla V100-SXM2-32GB"
        assert "oc_secret123456789012" not in zf.read("engine.log").decode("utf-8")


def test_enable_sync_disable_lifecycle_with_mock_relay(isolated_state, monkeypatch):
    calls = []

    def fake_relay(method, rel_path, *, json_body=None, token=None, preferred_base=None, timeout=12.0):
        calls.append((method, rel_path, token, json_body))
        if method == "POST" and rel_path == "/sessions":
            return "https://studio.1catai.com/api/diag", 201, {
                "code": "7F3A-92C1",
                "write_token": "tok_test_123456",
                "expires_at": 9999999999.0,
            }
        if method == "POST" and rel_path.endswith("/heartbeat"):
            return "https://studio.1catai.com/api/diag", 200, {"ok": True}
        if method == "POST" and rel_path.endswith("/events"):
            return "https://studio.1catai.com/api/diag", 200, {"ok": True, "accepted": 1}
        if method == "POST" and rel_path.endswith("/close"):
            return "https://studio.1catai.com/api/diag", 200, {"ok": True, "purged": bool((json_body or {}).get("purge"))}
        return "https://studio.1catai.com/api/diag", 200, {}

    monkeypatch.setattr(diagnostic_mode, "_relay_request", fake_relay)
    monkeypatch.setattr(diagnostic_mode.gpu, "snapshot", lambda: {"available": True, "devices": []})
    monkeypatch.setattr(diagnostic_mode.gpu, "vram_occupancy", lambda: {})
    monkeypatch.setattr(diagnostic_mode.gpu, "control_available", lambda: False)
    monkeypatch.setattr(diagnostic_mode.gpu_diagnostics, "diagnose", lambda: {})

    assert diagnostic_mode.is_enabled() is False
    st = diagnostic_mode.enable(duration_hours=12, note="Qwen4 launch error")
    assert st["enabled"] is True
    assert st["code"] == "7F3A-92C1"
    assert st["cloud_connected"] is True
    assert diagnostic_mode.is_enabled() is True

    diagnostic_mode.record_event("api_error", "PUT /api/settings -> HTTP 422", {"detail": "extra_forbidden"})
    st2 = diagnostic_mode.sync_now()
    assert st2["enabled"] is True
    assert any(p == "/sessions/7F3A-92C1/events" for _, p, _, _ in calls)

    st3 = diagnostic_mode.disable(purge_remote=True)
    assert st3["enabled"] is False
    assert st3["code"] is None
    assert st3["auto_checks"] == []
    assert any(p == "/sessions/7F3A-92C1/close" and (b or {}).get("purge") is True for _, p, _, b in calls)


def test_stale_auto_checks_cleared_when_disabled_and_refreshed_on_upgrade(isolated_state, monkeypatch):
    # Simulate stale 0.7.19 checks left behind in SQLite while diagnostic mode is OFF
    diagnostic_mode._save_session(
        {
            "enabled": False,
            "code": "OLD1-2345",
            "auto_checks": [
                {"code": "no_gpu", "level": "error", "title": "未检测到可用 NVIDIA GPU", "detail": "stale"},
                {"code": "runtime_error_rt1", "level": "error", "title": "运行环境异常", "detail": "missing_python"},
            ],
        }
    )
    st_off = diagnostic_mode.status()
    assert st_off["enabled"] is False
    assert st_off["auto_checks"] == []
    assert diagnostic_mode._load_session().get("auto_checks") == []

    # Simulate enabled session upgraded from an older version -> must auto-refresh
    monkeypatch.setattr(
        diagnostic_mode.gpu,
        "snapshot",
        lambda: {"available": True, "gpus": [{"index": 0, "name": "Tesla V100-SXM2-32GB", "memory_used_mib": 100, "memory_total_mib": 32768}]},
    )
    monkeypatch.setattr(diagnostic_mode.gpu, "vram_occupancy", lambda: {"gpus": []})
    monkeypatch.setattr(diagnostic_mode.gpu, "control_available", lambda: True)
    monkeypatch.setattr(diagnostic_mode.gpu_diagnostics, "diagnose", lambda: {"ok": True})
    monkeypatch.setattr(diagnostic_mode.engine, "status", lambda: {"state": "ready"})

    diagnostic_mode._save_session(
        {
            "enabled": True,
            "code": "LIVE-9999",
            "write_token": "tok_live",
            "expires_at": 9999999999.0,
            "auto_checks_version": "0.7.19",
            "auto_checks_at": 1.0,
            "auto_checks": [
                {"code": "no_gpu", "level": "error", "title": "未检测到可用 NVIDIA GPU", "detail": "stale"},
            ],
        }
    )
    st_on = diagnostic_mode.status()
    assert st_on["enabled"] is True
    assert not any(c["code"] == "no_gpu" for c in st_on["auto_checks"])
    assert diagnostic_mode._load_session().get("auto_checks_version") == diagnostic_mode.__version__

    # Verify collect_heartbeat also reads `gpus` key cleanly
    hb = diagnostic_mode.collect_heartbeat()
    assert len(hb["gpus"]) == 1
    assert hb["gpus"][0]["name"] == "Tesla V100-SXM2-32GB"
    assert hb["gpus"][0]["memory_total_mb"] == 32768


def test_ota_activating_suppresses_transient_gpu_and_runtime_false_positives(isolated_state, monkeypatch):
    monkeypatch.setattr(diagnostic_mode.updates, "activating", lambda: True)
    checks = diagnostic_mode._compute_auto_checks(
        host={"disks": {}, "glibc_version": "2.39"},
        gpus={"devices": []},
        runtimes_list=[{"id": "rt1", "status": "missing_python", "error": None}],
        models_profiles={"models": [], "profiles": []},
        eng={"state": "starting"},
        recent_jobs=[{"id": "j1", "kind": "start_model", "status": "failed", "error": "boom", "updated": 9999999999.0}],
    )
    codes = {c["code"] for c in checks}
    assert "no_gpu" not in codes
    assert "runtime_error_rt1" not in codes
    assert "recent_job_failed" not in codes
