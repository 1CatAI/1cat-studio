# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
from __future__ import annotations

import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from onecat import db, proxy, telemetry
from onecat.app import create_app
from onecat.request_metrics import local_prefill_metrics


def test_local_prefill_metrics_computes_uncached_speed_and_respects_boundaries():
    usage = {
        "prompt_tokens": 20047,
        "completion_tokens": 1519,
        "prompt_tokens_details": {"cached_tokens": 18432},
    }
    res = local_prefill_metrics(usage, ttft_s=0.86, queue_s=0.06)
    assert res["uncached_prompt_tokens"] == 1615
    assert res["cached_tokens"] == 18432
    assert res["prefill_s"] == pytest.approx(0.80)
    assert res["prefill_tokens_s"] == pytest.approx(1615 / 0.80)
    assert res["prefill_source"] == "local_token_stream"
    assert abs(res["prefill_tokens_s"] * res["prefill_s"] - 1615) < 1e-9

    # Fully cached or missing cache counts must not fabricate prefill speed.
    assert (
        local_prefill_metrics(
            {**usage, "prompt_tokens_details": {"cached_tokens": 20047}},
            ttft_s=0.22,
        )
        == {}
    )
    assert local_prefill_metrics({"prompt_tokens": 1000, "completion_tokens": 10}, ttft_s=0.5) == {}
    assert local_prefill_metrics(usage, ttft_s=0.05, queue_s=0.06) == {}


def test_enrich_falls_back_to_local_prefill_when_not_concurrent_and_skips_when_concurrent(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    monkeypatch.setattr(telemetry, "INTERVAL", 0)

    usage = {
        "prompt_tokens": 20047,
        "completion_tokens": 500,
        "prompt_tokens_details": {"cached_tokens": 18432},
    }
    now = time.time()

    # Non-concurrent request without /metrics baseline gets local_token_stream prefill speed.
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO requests(id,started,model,source,overlapped,metrics) VALUES(?,?,?,?,?,?)",
            ("seq1", now, "m", "agent", 0, json.dumps({"pending": True, "metrics_pending": True})),
        )
    proxy.finish(
        "seq1",
        now,
        200,
        usage,
        0.86,
        elapsed=4.0,
        metrics={"pending": True, "metrics_pending": True, "ttft_s": 0.86, "single_sequence": True},
    )
    asyncio.run(
        proxy.enrich(
            "seq1",
            "unused",
            {},
            {},
            usage,
            {"profile": {"gpu_uuids": []}},
            now,
            now + 4.0,
            200,
            {"ttft_s": 0.86, "single_sequence": True},
        )
    )
    with db.connect() as conn:
        m = json.loads(conn.execute("SELECT metrics FROM requests WHERE id='seq1'").fetchone()[0])
    assert m["pending"] is False
    assert m["metrics_pending"] is False
    assert m["prefill_source"] == "local_token_stream"
    assert m["prefill_s"] == pytest.approx(0.86)
    assert m["prefill_tokens_s"] == pytest.approx(1615 / 0.86)
    assert m["prefill_reason"] is None

    # Concurrent request must NOT get prefill_tokens_s.
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO requests(id,started,model,source,overlapped,metrics) VALUES(?,?,?,?,?,?)",
            ("conc1", now, "m", "agent", 1, json.dumps({"pending": True, "metrics_pending": True})),
        )
    proxy.finish(
        "conc1",
        now,
        200,
        usage,
        0.86,
        elapsed=4.0,
        metrics={"pending": True, "metrics_pending": True, "ttft_s": 0.86, "single_sequence": True},
    )
    asyncio.run(
        proxy.enrich(
            "conc1",
            "unused",
            {},
            {},
            usage,
            {"profile": {"gpu_uuids": []}},
            now,
            now + 4.0,
            200,
            {"ttft_s": 0.86, "single_sequence": True},
        )
    )
    with db.connect() as conn:
        mc = json.loads(conn.execute("SELECT metrics FROM requests WHERE id='conc1'").fetchone()[0])
    assert mc["concurrent"] is True
    assert mc.get("prefill_tokens_s") is None


def test_onboarding_probe_and_setup_preferences(tmp_path, monkeypatch):
    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    app = create_app()
    with TestClient(app) as client:
        # Before setup, localhost probe succeeds and reports initialized=False.
        probe = client.get("/api/onboarding/probe")
        assert probe.status_code == 200
        body = probe.json()
        assert body["initialized"] is False
        assert "gpu" in body and "disk_free_bytes" in body

        # Setup with theme/locale/restore preferences persists into StudioSettings.
        res = client.post(
            "/api/auth/setup",
            json={
                "password": "TestPassword123!",
                "theme": "dark",
                "locale": "en",
                "restore_model_on_boot": True,
            },
        )
        assert res.status_code == 200
        settings = client.get("/api/settings").json()
        assert settings["theme"] == "dark"
        assert settings["locale"] == "en"
        assert settings["restore_model_on_boot"] is True

        # Authenticated admin can still call probe for onboarding replay.
        probe2 = client.get("/api/onboarding/probe")
        assert probe2.status_code == 200
        assert probe2.json()["initialized"] is True

        # Logged-out client cannot access probe once initialized.
        client.post("/api/auth/logout")
        assert client.get("/api/onboarding/probe").status_code == 401


def test_onboarding_probe_and_setup_allow_lan_and_tunnel_hosts(tmp_path, monkeypatch):
    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    app = create_app()
    with TestClient(app, base_url="http://dx.1catai.com:52475") as client:
        probe = client.get("/api/onboarding/probe")
        assert probe.status_code == 200
        assert probe.json()["initialized"] is False

        res = client.post(
            "/api/auth/setup",
            headers={"Origin": "http://dx.1catai.com:52475"},
            json={"password": "TestPassword123!"},
        )
        assert res.status_code == 200
        assert client.get("/api/auth/status").json() == {"initialized": True, "authenticated": True}
