# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Tests for 1Cat-vLLM V2 native binary runtime, multi-protocol proxy, and download resilience."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from onecat import app as app_mod
from onecat import auth, db, engine, jobs, proxy, request_metrics, runtimes
from onecat.runtime_environment import runtime_environment


def _make_fake_onecat_binary(folder: Path) -> Path:
    binary = folder / "onecat"
    (folder / "lib1cat_sm70.so").write_bytes(b"ELF")
    binary.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "if args == ['--version']:\n"
        "    print('onecat 2.3.0')\n"
        "elif args[:2] == ['doctor', '--json']:\n"
        "    print(json.dumps({'schema_version': 'onecat-doctor/v1', 'engine_version': '2.3.0', 'abi_version': 20204, 'healthy': True, 'warnings': [], 'gpu_count': 4, 'gpus': []}))\n"
        "elif args[:2] == ['serve', '--help']:\n"
        "    print('Usage: onecat serve --model --tp --host --port --served-model-name --max-context --kv-codec --dflash2-dir --dspark-dir --api-key --no-cudagraph')\n"
        "elif args and args[0] == 'plan' and '--json' in args:\n"
        "    print(json.dumps({'model_family': 'qwen35_dense', 'max_context': 262144, 'kv_codec': 'fp16', 'tp_size': 4}))\n"
        "else:\n"
        "    sys.exit(2)\n"
    )
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    return binary


def test_native_v2_runtime_inspect_env_argv_and_preflight(tmp_path, monkeypatch):
    from onecat import gpu

    gpu_uuid = "GPU-11111111-1111-1111-1111-111111111111"
    monkeypatch.setattr(
        gpu,
        "snapshot",
        lambda: {
            "gpus": [
                {
                    "index": 0,
                    "uuid": gpu_uuid,
                    "name": "Tesla V100-SXM2-32GB",
                    "compute_capability": [7, 0],
                    "memory_total_mib": 32768,
                    "memory_free_mib": 32000,
                }
            ]
        },
    )
    bin_dir = tmp_path / "v2-bin"
    bin_dir.mkdir()
    binary = _make_fake_onecat_binary(bin_dir)

    rec = runtimes.inspect_runtime({"name": "1Cat V2 Native", "python_path": str(binary)})
    assert rec["validated"] is True
    assert rec["kind"] == "native_v2"
    assert runtimes.is_native_v2_runtime(rec) is True
    assert rec["capabilities"]["runtime_kind"] == "native_v2"
    assert rec["capabilities"]["abi_version"] == 20204
    assert rec["capabilities"]["studio_bridge"]["native_v2"] is True
    assert "--dflash2-dir" in rec["capabilities"]["serve_flags"]

    env = runtime_environment(rec)
    assert str(bin_dir.resolve()) in env.get("LD_LIBRARY_PATH", "")

    # Validate both .1cw pack directory and standalone .gguf file
    from onecat import models

    pack_dir = tmp_path / "pack"
    pack_dir.mkdir()
    (pack_dir / "config.json").write_text('{"architectures":["Qwen3_5ForConditionalGeneration"],"max_position_embeddings":262144}')
    (pack_dir / "rank0.1cw").write_bytes(b"1CW")
    pack_info = models.inspect_model(str(pack_dir))
    assert pack_info["max_context"] == 262144
    gguf_file = tmp_path / "demo.gguf"
    gguf_file.write_bytes(b"GGUF")
    gguf_info = models.inspect_model(str(gguf_file))
    assert gguf_info["quantization"] == "gguf"
    profile = {
        "name": "Qwen3.8-27B",
        "model_path": str(pack_dir),
        "runtime_id": rec["id"],
        "served_model_name": "qwen3.8-27b-nvfp4",
        "gpu_uuids": [gpu_uuid],
        "tensor_parallel_size": 1,
        "kv_cache_dtype": "fp8",
        "auto_profile": True,
        "enforce_eager": True,
        "speculative_config": {
            "method": "dflash2",
            "dflash2_dir": "/models/dflash2",
            "num_speculative_tokens": 7,
        },
    }
    validated, rt = engine.validate_profile(profile)
    assert rt["id"] == rec["id"]

    argv = engine.build_argv(validated, rt, 18000, "secret-key")
    assert argv[0] == str(binary)
    assert argv[1] == "serve"
    assert "--max-context" not in argv  # auto_profile lets V2 resolve max_context from config.json
    assert "--kv-codec" in argv and argv[argv.index("--kv-codec") + 1] == "fp8"
    assert "--no-cudagraph" in argv
    assert "--dflash2-dir" in argv and argv[argv.index("--dflash2-dir") + 1] == "/models/dflash2"
    assert "--mtp-steps" in argv and argv[argv.index("--mtp-steps") + 1] == "7"
    assert "--api-key=secret-key" in argv

    # Standalone .gguf file also passes validate_profile for native_v2
    gguf_file = tmp_path / "model.gguf"
    gguf_file.write_bytes(b"GGUF")
    gguf_prof = {**profile, "model_path": str(gguf_file)}
    validated_gguf, _ = engine.validate_profile(gguf_prof)
    assert validated_gguf["model_path"] == str(gguf_file.resolve())

    # Preflight invokes `onecat plan --json`
    pf = engine.preflight_profile(str(pack_dir), rec, tensor_parallel_size=4)
    assert pf["supported"] is True
    assert pf["runtime_kind"] == "native_v2"
    assert pf["max_model_len"] == 262144


def test_usage_cache_supports_openai_responses_and_anthropic():
    assert request_metrics.usage_cache(
        {"prompt_tokens": 200, "prompt_tokens_details": {"cached_tokens": 160}}
    ) == {"cached_tokens": 160, "cache_source": "request_usage"}
    assert request_metrics.usage_cache(
        {"input_tokens": 200, "input_tokens_details": {"cached_tokens": 128}}
    ) == {"cached_tokens": 128, "cache_source": "request_usage"}
    assert request_metrics.usage_cache(
        {"input_tokens": 40, "cache_read_input_tokens": 160, "output_tokens": 10}
    ) == {"cached_tokens": 160, "cache_source": "request_usage"}


def test_studio_proxy_messages_responses_embeddings_and_x_api_key(client, monkeypatch):
    key = auth.issue("claude-code-test", scope="inference")

    ready_inst = {
        "instance_id": "inst-v2",
        "launch_id": "inst-v2",
        "state": "ready",
        "pid": os.getpid(),
        "process_created": 1.0,
        "port": 18999,
        "api_key": "upstream-secret",
        "profile_id": "prof-1",
        "profile": {
            "name": "Qwen3.8-27B",
            "served_model_name": "qwen3.8-27b-nvfp4",
            "gpu_uuids": [],
            "max_num_seqs": 16,
        },
    }
    db.put("engine_instances", "inst-v2", ready_inst)
    db.put("engine", "active", ready_inst)
    monkeypatch.setattr(engine, "ready_instances", lambda: [ready_inst])
    monkeypatch.setattr(engine, "private_state", lambda: ready_inst)

    seen_requests: list[tuple[str, dict, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else {}
        seen_requests.append((request.url.path, dict(request.headers), body))
        if request.url.path == "/v1/messages/count_tokens":
            return httpx.Response(200, json={"input_tokens": 42})
        if request.url.path == "/v1/messages" and body.get("stream"):
            sse = (
                "event: message_start\n"
                'data: {"type":"message_start","message":{"id":"msg_1","usage":{"input_tokens":20,"cache_read_input_tokens":180,"output_tokens":0}}}\n\n'
                "event: content_block_delta\n"
                'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"OK"}}\n\n'
                "event: message_delta\n"
                'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"input_tokens":20,"cache_read_input_tokens":180,"output_tokens":5}}\n\n'
                "event: message_stop\n"
                'data: {"type":"message_stop"}\n\n'
            )
            return httpx.Response(200, content=sse.encode(), headers={"content-type": "text/event-stream"})
        if request.url.path == "/v1/responses":
            return httpx.Response(
                200,
                json={
                    "id": "resp_1",
                    "object": "response",
                    "output_text": "Done",
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 12,
                        "total_tokens": 112,
                        "input_tokens_details": {"cached_tokens": 80},
                    },
                },
            )
        if request.url.path == "/v1/embeddings":
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [{"index": 0, "embedding": [0.1, 0.2]}],
                    "usage": {"prompt_tokens": 8, "total_tokens": 8},
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def patched_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(proxy.httpx, "AsyncClient", patched_async_client)

    # 1. Anthropic /v1/messages/count_tokens authenticated via x-api-key!
    r_cnt = client.post(
        "/v1/messages/count_tokens",
        json={"model": "qwen3.8-27b-nvfp4", "messages": [{"role": "user", "content": "hi"}]},
        headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
    )
    assert r_cnt.status_code == 200 and r_cnt.json() == {"input_tokens": 42}

    # 2. Anthropic /v1/messages SSE with Claude Code sub-model alias fallback on single instance!
    r_msg = client.post(
        "/v1/messages",
        json={"model": "claude-haiku-4-5", "messages": [{"role": "user", "content": "hi"}], "stream": True},
        headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
    )
    assert r_msg.status_code == 200
    assert "cache_read_input_tokens" in r_msg.text
    assert seen_requests[-1][1].get("anthropic-version") == "2023-06-01"

    # 3. OpenAI /v1/responses + /v1/embeddings
    r_resp = client.post(
        "/v1/responses",
        json={"model": "qwen3.8-27b-nvfp4", "input": "hi"},
        headers={"Authorization": f"Bearer {key}"},
    )
    assert r_resp.status_code == 200 and r_resp.json()["output_text"] == "Done"

    r_emb = client.post(
        "/v1/embeddings",
        json={"model": "qwen3.8-27b-nvfp4", "input": "hello"},
        headers={"Authorization": f"Bearer {key}"},
    )
    assert r_emb.status_code == 200 and r_emb.json()["data"][0]["embedding"] == [0.1, 0.2]

    # Verify requests table captured cached_tokens from Anthropic SSE & Responses!
    with db.connect() as conn:
        rows = conn.execute("SELECT prompt_tokens, completion_tokens, metrics FROM requests ORDER BY started").fetchall()
    assert len(rows) == 3
    m0 = json.loads(rows[0]["metrics"])
    assert rows[0]["prompt_tokens"] == 200  # 20 uncached + 180 cache_read
    assert m0["cached_tokens"] == 180
    m1 = json.loads(rows[1]["metrics"])
    assert m1["cached_tokens"] == 80


def test_download_fallback_catches_value_error_and_os_error(tmp_path, monkeypatch):
    from onecat import runtime_releases

    monkeypatch.setattr(
        runtime_releases,
        "wheel_download_urls",
        lambda asset: ["https://mirror-a.test/a.whl", "https://mirror-b.test/a.whl", "https://mirror-c.test/a.whl"],
    )
    calls: list[str] = []

    def fake_download(job, url, target, sha):
        calls.append(url)
        if url.startswith("https://mirror-a"):
            raise ValueError("Downloaded runtime checksum does not match")
        if url.startswith("https://mirror-b"):
            raise OSError("connection reset")
        target.write_bytes(b"OK")

    monkeypatch.setattr(runtimes, "download_file", fake_download)

    class DummyJob:
        def update(self, *args, **kwargs):
            pass

    target = tmp_path / "pkg.whl"
    runtimes.download_asset_with_fallback(DummyJob(), {"name": "a.whl", "sha256": "0" * 64}, target)
    assert calls == ["https://mirror-a.test/a.whl", "https://mirror-b.test/a.whl", "https://mirror-c.test/a.whl"]
    assert target.read_bytes() == b"OK"


def test_cancelled_install_runtime_download_stage_is_reaped(monkeypatch):
    import time

    killed = []
    db.put(
        "jobs",
        "rt-dl",
        {
            "id": "rt-dl",
            "kind": "install_runtime",
            "stage": "downloading_runtime",
            "state": "running",
            "pid": 4321,
            "process_created": 100.0,
            "cancel_requested": True,
            "cancel_requested_at": time.time() - 10,
        },
    )
    alive = {"value": True}
    monkeypatch.setattr(jobs, "same_process", lambda *args: alive["value"])

    class FakeProc:
        def __init__(self, pid):
            self.pid = pid

        def cmdline(self):
            return ["python3", "-m", "onecat.worker", "rt-dl"]

        def create_time(self):
            return 100.0

        def kill(self):
            killed.append(("kill", self.pid))
            alive["value"] = False

    monkeypatch.setattr(jobs.psutil, "Process", FakeProc)

    def fake_killpg(pid, sig):
        killed.append(("killpg", pid, sig))
        alive["value"] = False

    monkeypatch.setattr(jobs.os, "killpg", fake_killpg)
    rec = jobs.list_jobs()[0]
    assert killed and killed[0][0] == "killpg" and killed[0][1] == 4321
    assert rec["state"] == "cancelled"
