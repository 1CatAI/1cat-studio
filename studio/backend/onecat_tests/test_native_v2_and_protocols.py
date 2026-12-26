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

    # Verify requests table captured cached_tokens, decode_tokens_s, prefill_tokens_s & endpoints!
    with db.connect() as conn:
        rows = conn.execute("SELECT prompt_tokens, completion_tokens, metrics FROM requests ORDER BY started").fetchall()
    assert len(rows) == 3
    m0 = json.loads(rows[0]["metrics"])
    assert rows[0]["prompt_tokens"] == 200  # 20 uncached + 180 cache_read
    assert m0["cached_tokens"] == 180
    assert m0["endpoint"] == "/v1/messages"
    assert m0["protocol_endpoint"] == "/v1/messages"
    assert m0["decode_tokens_s"] is not None and m0["decode_tokens_s"] > 0
    assert m0["prefill_tokens_s"] is not None and m0["prefill_tokens_s"] > 0
    assert m0["uncached_prompt_tokens"] == 20
    assert m0["stream_chunks"] == 1
    m1 = json.loads(rows[1]["metrics"])
    assert m1["cached_tokens"] == 80
    assert m1["endpoint"] == "/v1/responses"
    assert m1["protocol_endpoint"] == "/v1/responses"
    assert m1["decode_tokens_s"] is not None and m1["decode_tokens_s"] > 0
    assert m1["prefill_tokens_s"] is not None and m1["prefill_tokens_s"] > 0
    assert m1["uncached_prompt_tokens"] == 20

    # GET /api/requests surfaces decode_tokens_s, prefill_tokens_s & protocol_endpoint cleanly
    req_list = client.get("/api/requests").json()["items"]
    by_ep = {item["metrics"].get("protocol_endpoint"): item for item in req_list}
    assert by_ep["/v1/messages"]["metrics"]["decode_tokens_s"] > 0
    assert by_ep["/v1/messages"]["metrics"]["prefill_tokens_s"] > 0
    assert by_ep["/v1/responses"]["metrics"]["decode_tokens_s"] > 0
    assert by_ep["/v1/responses"]["metrics"]["prefill_tokens_s"] > 0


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


@pytest.mark.asyncio
async def test_passthrough_streaming_feeds_decode_aggregator_live_and_records_rates(monkeypatch):
    import asyncio
    from starlette.requests import Request
    from onecat.decode_metrics import aggregator as decode_aggregator

    ready_inst = {
        "instance_id": "inst-v2-live",
        "launch_id": "inst-v2-live",
        "state": "ready",
        "pid": os.getpid(),
        "process_created": 1.0,
        "port": 18998,
        "api_key": "k",
        "profile_id": "prof-live",
        "profile": {
            "name": "Qwen3.8-27B",
            "served_model_name": "qwen3.8-27b-nvfp4",
            "gpu_uuids": [],
            "max_num_seqs": 8,
        },
    }
    db.put("engine_instances", "inst-v2-live", ready_inst)
    db.put("engine", "active", ready_inst)
    monkeypatch.setattr(engine, "ready_instances", lambda: [ready_inst])
    monkeypatch.setattr(engine, "private_state", lambda: ready_inst)

    mid_snapshots: dict[str, dict] = {}

    class AnthropicStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'event: message_start\ndata: {"type":"message_start","message":{"id":"m1","usage":{"input_tokens":50,"cache_read_input_tokens":150,"output_tokens":0}}}\n\n'
            await asyncio.sleep(0.01)
            yield b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"step"}}\n\n'
            await asyncio.sleep(0.01)
            yield b'event: content_block_delta\ndata: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"hello"}}\n\n'
            await asyncio.sleep(0.01)
            yield b'event: content_block_delta\ndata: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":" world"}}\n\n'
            mid_snapshots["anthropic"] = decode_aggregator.snapshot(2)
            yield b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":8}}\n\n'
            yield b'event: message_stop\ndata: {"type":"message_stop"}\n\n'

    class ResponsesStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'event: response.created\ndata: {"type":"response.created","response":{"id":"r1"}}\n\n'
            await asyncio.sleep(0.01)
            yield b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"foo"}\n\n'
            await asyncio.sleep(0.01)
            yield b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"bar"}\n\n'
            mid_snapshots["responses"] = decode_aggregator.snapshot(2)
            yield b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"r1","usage":{"input_tokens":120,"output_tokens":6,"input_tokens_details":{"cached_tokens":40}}}}\n\n'

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/messages":
            return httpx.Response(200, stream=AnthropicStream(), headers={"content-type": "text/event-stream"})
        if request.url.path == "/v1/responses":
            return httpx.Response(200, stream=ResponsesStream(), headers={"content-type": "text/event-stream"})
        return httpx.Response(404)

    orig_async = httpx.AsyncClient
    monkeypatch.setattr(
        proxy.httpx,
        "AsyncClient",
        lambda *a, **kw: orig_async(*a, transport=httpx.MockTransport(handler), **kw),
    )

    async def call_passthrough(endpoint: str, payload: dict):
        raw_body = json.dumps(payload).encode()

        async def receive():
            return {"type": "http.request", "body": raw_body}

        req = Request({"type": "http", "method": "POST", "headers": []}, receive)
        resp = await proxy.forward_passthrough(req, endpoint)
        chunks = [c async for c in resp.body_iterator]
        return b"".join(chunks)

    out_anth = await call_passthrough(
        "/v1/messages",
        {"model": "qwen3.8-27b-nvfp4", "messages": [{"role": "user", "content": "hi"}], "stream": True},
    )
    assert b"message_stop" in out_anth
    assert mid_snapshots["anthropic"]["active_requests"] == 1
    assert mid_snapshots["anthropic"]["quality"] == "complete"
    assert mid_snapshots["anthropic"]["decode_tokens_s"] is not None and mid_snapshots["anthropic"]["decode_tokens_s"] > 0
    assert mid_snapshots["anthropic"]["buckets"]["api"] is not None and mid_snapshots["anthropic"]["buckets"]["api"] > 0
    after_anth = decode_aggregator.snapshot(2)
    assert after_anth["active_requests"] == 0
    assert after_anth["quality"] == "complete"
    assert after_anth["decode_tokens_s"] is not None and after_anth["decode_tokens_s"] > 0

    out_resp = await call_passthrough(
        "/v1/responses",
        {"model": "qwen3.8-27b-nvfp4", "input": "hi", "stream": True},
    )
    assert b"response.completed" in out_resp
    assert mid_snapshots["responses"]["active_requests"] == 1
    assert mid_snapshots["responses"]["quality"] == "complete"
    assert mid_snapshots["responses"]["decode_tokens_s"] is not None and mid_snapshots["responses"]["decode_tokens_s"] > 0

    with db.connect() as conn:
        rows = conn.execute("SELECT prompt_tokens, completion_tokens, metrics FROM requests ORDER BY started").fetchall()
    assert len(rows) == 2
    m_anth = json.loads(rows[0]["metrics"])
    assert rows[0]["prompt_tokens"] == 200 and rows[0]["completion_tokens"] == 8
    assert m_anth["stream_chunks"] == 3
    assert m_anth["decode_tokens_s"] is not None and m_anth["decode_tokens_s"] > 0
    assert m_anth["prefill_tokens_s"] is not None and m_anth["prefill_tokens_s"] > 0
    assert m_anth["uncached_prompt_tokens"] == 50
    assert m_anth["endpoint"] == "/v1/messages"

    m_resp = json.loads(rows[1]["metrics"])
    assert rows[1]["prompt_tokens"] == 120 and rows[1]["completion_tokens"] == 6
    assert m_resp["stream_chunks"] == 2
    assert m_resp["decode_tokens_s"] is not None and m_resp["decode_tokens_s"] > 0
    assert m_resp["prefill_tokens_s"] is not None and m_resp["prefill_tokens_s"] > 0
    assert m_resp["uncached_prompt_tokens"] == 80
    assert m_resp["endpoint"] == "/v1/responses"


def test_adopt_service_supports_native_v2_and_attach_from_env_v2(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from onecat import adopt, gpu

    bin_dir = tmp_path / "v2-bin"
    bin_dir.mkdir()
    binary = _make_fake_onecat_binary(bin_dir)

    pack_dir = tmp_path / "qwen-pack"
    pack_dir.mkdir()
    (pack_dir / "config.json").write_text('{"architectures":["Qwen3_5ForConditionalGeneration"],"max_position_embeddings":262144}')
    (pack_dir / "rank0.1cw").write_bytes(b"1CW")

    gpu0 = "GPU-11111111-1111-1111-1111-111111111111"
    gpu1 = "GPU-22222222-2222-2222-2222-222222222222"
    monkeypatch.setattr(
        gpu,
        "snapshot",
        lambda: {
            "gpus": [
                {"index": 0, "uuid": gpu0, "compute_capability": [7, 0]},
                {"index": 1, "uuid": gpu1, "compute_capability": [7, 0]},
            ]
        },
    )

    real_subprocess_run = adopt.subprocess.run

    def fake_run(cmd, *a, **kw):
        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]) == "systemctl":
            return SimpleNamespace(stdout="42424\n", returncode=0)
        return real_subprocess_run(cmd, *a, **kw)

    monkeypatch.setattr(adopt.subprocess, "run", fake_run)

    class FakeV2Proc:
        def __init__(self, pid):
            self.pid = pid

        def uids(self):
            return SimpleNamespace(real=os.getuid())

        def cmdline(self):
            return [
                str(binary),
                "serve",
                "--model",
                str(pack_dir),
                "--tp",
                "2",
                "--host",
                "127.0.0.1",
                "--port",
                "18123",
                "--served-model-name",
                "qwen3.8-v2",
                "--kv-codec",
                "fp8",
                "--max-context",
                "131072",
                "--max-concurrency",
                "12",
                "--gpu-memory-util",
                "0.88",
                "--api-key",
                "v2-secret",
                "--dflash2-dir",
                "/models/dflash2",
                "--mtp-steps",
                "7",
            ]

        def environ(self):
            return {
                "CUDA_VISIBLE_DEVICES": "0,1",
                "LD_LIBRARY_PATH": str(bin_dir),
                "ONECAT_API_KEY": "do-not-store",
            }

        def cwd(self):
            return str(tmp_path)

        def create_time(self):
            return 123456.0

    monkeypatch.setattr(adopt.psutil, "Process", FakeV2Proc)

    def v2_http_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/v1/models":
            assert request.headers.get("Authorization") == "Bearer v2-secret"
            return httpx.Response(200, json={"data": [{"id": "qwen3.8-v2"}]})
        if request.url.path == "/v1/1cat/status":
            return httpx.Response(
                200,
                json={
                    "schema_version": "1cat-status/v1",
                    "runtime_kind": "native_v2",
                    "engine_version": "2.3.0",
                    "gpu_uuids": [gpu0, gpu1],
                    "model": {
                        "model": str(pack_dir),
                        "served_model_name": "qwen3.8-v2",
                        "max_model_len": 131072,
                        "tensor_parallel_size": 2,
                        "kv_codec": "fp8",
                    },
                },
            )
        return httpx.Response(404)

    orig_client = httpx.Client
    monkeypatch.setattr(
        adopt.httpx,
        "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(v2_http_handler), **kw),
    )

    adopted = adopt.adopt_service("1cat-vllm-v2.service")
    rt = db.get("runtimes", adopted["runtime_id"])
    assert rt["kind"] == "native_v2"
    assert rt["binary_path"] == str(binary)
    assert "ONECAT_API_KEY" not in rt.get("environment", {})
    prof = db.get("profiles", adopted["profile_id"])
    assert prof["served_model_name"] == "qwen3.8-v2"
    assert prof["tensor_parallel_size"] == 2
    assert prof["gpu_uuids"] == [gpu0, gpu1]
    assert prof["kv_cache_dtype"] == "fp8"
    assert prof["max_model_len"] == 131072
    assert prof["max_num_seqs"] == 12
    assert prof["gpu_memory_utilization"] == pytest.approx(0.88)
    assert prof["speculative_config"] == {
        "method": "dflash2",
        "dflash2_dir": "/models/dflash2",
        "num_speculative_tokens": 7,
    }
    active = db.get("engine", "active")
    assert active["state"] == "ready"
    assert active["port"] == 18123
    assert active["adopted_service"] is True

    # Also verify attach_from_env detects a running V2 server and registers kind="native_v2"
    monkeypatch.setenv("ONECAT_STUDIO_ATTACH_PORT", "18123")
    monkeypatch.setenv("ONECAT_STUDIO_ATTACH_PID", "42424")
    monkeypatch.setenv("ONECAT_STUDIO_ATTACH_API_KEY", "v2-secret")
    attached = adopt.attach_from_env()
    assert attached is not None
    attached_rt = db.get("runtimes", attached["runtime_id"])
    assert attached_rt["kind"] == "native_v2"
    assert attached_rt["capabilities"]["runtime_kind"] == "native_v2"
    assert attached_rt["capabilities"]["studio_bridge"]["native_v2"] is True
    assert attached["profile"]["kv_cache_dtype"] == "fp8"
    assert attached["profile"]["max_model_len"] == 131072


def test_adopt_service_keeps_v1_vllm_serve_working(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from onecat import adopt, gpu

    model_dir = tmp_path / "hf-model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text('{"architectures":["Qwen2ForCausalGeneration"],"max_position_embeddings":32768}')
    (model_dir / "model.safetensors").write_bytes(b"weights")

    gpu0 = "GPU-33333333-3333-3333-3333-333333333333"
    monkeypatch.setattr(gpu, "snapshot", lambda: {"gpus": [{"index": 0, "uuid": gpu0, "compute_capability": [7, 0]}]})
    monkeypatch.setattr(adopt.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout="51515\n", returncode=0))

    class FakeV1Proc:
        def __init__(self, pid):
            self.pid = pid

        def uids(self):
            return SimpleNamespace(real=os.getuid())

        def cmdline(self):
            return [
                "/opt/vllm/bin/python",
                "-m",
                "vllm.entrypoints.cli.main",
                "serve",
                str(model_dir),
                "--host",
                "127.0.0.1",
                "--port",
                "18124",
                "--served-model-name",
                "v1-model",
                "--tensor-parallel-size",
                "1",
                "--max-model-len",
                "16384",
            ]

        def environ(self):
            return {"CUDA_VISIBLE_DEVICES": "0"}

        def cwd(self):
            return str(tmp_path)

        def create_time(self):
            return 222222.0

    monkeypatch.setattr(adopt.psutil, "Process", FakeV1Proc)
    monkeypatch.setattr(
        runtimes,
        "inspect_runtime",
        lambda rec: db.put("runtimes", rec["id"], {**rec, "validated": True, "capabilities": {"vllm_version": "0.19.1"}}),
    )

    def v1_http_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "v1-model"}]})
        return httpx.Response(404)

    orig_client = httpx.Client
    monkeypatch.setattr(
        adopt.httpx,
        "Client",
        lambda **kw: orig_client(transport=httpx.MockTransport(v1_http_handler), **kw),
    )

    adopted = adopt.adopt_service("1cat-vllm-legacy.service")
    rt = db.get("runtimes", adopted["runtime_id"])
    assert rt.get("kind") != "native_v2"
    prof = db.get("profiles", adopted["profile_id"])
    assert prof["served_model_name"] == "v1-model"
    assert prof["max_model_len"] == 16384
    assert prof["gpu_uuids"] == [gpu0]


def test_discover_and_auto_register_native_v2_binaries(client, tmp_path, monkeypatch):
    bin_dir = tmp_path / "local-v2"
    bin_dir.mkdir()
    binary = _make_fake_onecat_binary(bin_dir)

    monkeypatch.setenv("ONECAT_V2_BINARY", str(binary))
    monkeypatch.setattr(runtimes, "NATIVE_V2_SEARCH_PATHS", ())
    monkeypatch.setattr(runtimes.shutil, "which", lambda name: None)
    monkeypatch.setattr(runtimes.Path, "home", classmethod(lambda cls: tmp_path / "empty-home"))

    found = runtimes.discover_native_v2_binaries()
    assert len(found) == 1
    assert found[0]["binary_path"] == str(binary.resolve())
    assert found[0]["version"] == "2.3.0"
    assert found[0]["kind"] == "native_v2"

    # Endpoint registers discovered binary and subsequent discovery skips already-registered path
    resp = client.post("/api/runtimes/discover-v2")
    assert resp.status_code == 200
    data = resp.json()
    assert data["count"] == 1
    assert data["discovered"][0]["kind"] == "native_v2"
    assert runtimes.discover_native_v2_binaries() == []


def test_lifecycle_log_progress_parses_v2_auto_pack_lines():
    from onecat import lifecycle

    p1 = lifecycle.log_progress("[onecat auto-pack] packing HF safetensors -> .1cw rank=2/4 pct=50%")
    assert p1["phase"] == "loading_weights"
    assert p1["phase_progress"] == {"done": 2, "total": 4, "percent": 50.0}

    p2 = lifecycle.log_progress("[onecat auto-pack] rank=3/4", p1)
    assert p2["phase"] == "loading_weights"
    assert p2["phase_progress"] == {"done": 3, "total": 4, "percent": 75.0}

    p3 = lifecycle.log_progress("[onecat auto-pack] packing gguf pct=85.5%", p2)
    assert p3["phase"] == "loading_weights"
    assert p3["phase_progress"] == {"done": 86, "total": 100, "percent": 85.5}

    p4 = lifecycle.log_progress("1Cat-vLLM 2.3.0 API server listening on 127.0.0.1:8000", p3)
    assert p4["phase"] == "checking_service"


def test_runtime_releases_recognizes_native_v2_tarball_alongside_v1_wheels():
    from onecat import runtime_releases as releases

    info = releases.native_v2_archive_info("onecat-v2-2.3.0-cu128-linux-x86_64.tar.gz")
    assert info == {
        "package": "onecat-v2",
        "package_version": "2.3.0",
        "runtime_kind": "native_v2",
        "variant": "bundle",
        "python": None,
        "cuda": "12.8",
        "platforms": ["linux_x86_64"],
    }
    assert releases.native_v2_archive_info("1cat_vllm-1.6.0-cp312-cp312-linux_x86_64.whl") is None

    # Official 1CatAI/1CatRT v2.0.0 bundle + thin tarballs
    rt_bundle = releases.native_v2_archive_info("1catrt-2.0.0-linux-x86_64-sm70.tar.gz")
    rt_thin = releases.native_v2_archive_info("1catrt-2.0.0-linux-x86_64-sm70-thin.tar.gz")
    assert rt_bundle is not None and rt_bundle["package"] == "1catrt" and rt_bundle["variant"] == "bundle"
    assert rt_thin is not None and rt_thin["package"] == "1catrt" and rt_thin["variant"] == "thin"

    gh_release = {
        "id": 99,
        "tag_name": "v2.3.0",
        "name": "1CatRT 2.3.0",
        "draft": False,
        "prerelease": False,
        "published_at": "2026-12-12T00:00:00Z",
        "body": "V100 / SM70 native Rust engine. CUDA 12.8.",
        "assets": [
            {
                "id": 201,
                "name": "onecat-v2-2.3.0-cu128-linux-x86_64.tar.gz",
                "browser_download_url": "https://github.com/1CatAI/1Cat-vLLM/releases/download/v2.3.0/onecat-v2-2.3.0-cu128-linux-x86_64.tar.gz",
                "digest": "sha256:" + "a" * 64,
                "size": 52_000_000,
            },
            {
                "id": 202,
                "name": "1catrt-2.0.0-linux-x86_64-sm70.tar.gz",
                "browser_download_url": "https://github.com/1CatAI/1CatRT/releases/download/v2.0.0/1catrt-2.0.0-linux-x86_64-sm70.tar.gz",
                "digest": "sha256:" + "b" * 64,
                "size": 655_000_000,
            },
            {
                "id": 203,
                "name": "1catrt-2.0.0-linux-x86_64-sm70-thin.tar.gz",
                "browser_download_url": "https://github.com/1CatAI/1CatRT/releases/download/v2.0.0/1catrt-2.0.0-linux-x86_64-sm70-thin.tar.gz",
                "digest": "sha256:" + "c" * 64,
                "size": 32_000_000,
            },
        ],
    }
    rows = releases.parse_release(gh_release)
    assert len(rows) == 3
    assert all(r["runtime_kind"] == "native_v2" and r["problems"] == [] and r["min_glibc"] == "2.34" for r in rows)
    assert rows[1]["variant"] == "bundle" and rows[2]["variant"] == "thin"

    # Also recognizes tools/v2/package_release.sh -sm70 and -sm70-thin naming
    thin = releases.native_v2_archive_info("onecat-v2-2.0.0-linux-x86_64-sm70-thin.tar.gz")
    assert thin is not None
    assert thin["package_version"] == "2.0.0"
    assert thin["runtime_kind"] == "native_v2"
    full_sm70 = releases.native_v2_archive_info("onecat-v2-2.0.0-linux-x86_64-sm70.tar.gz")
    assert full_sm70 is not None
    assert full_sm70["package_version"] == "2.0.0"


def test_v2_0_0_kv_codec_auto_pack_cache_dir_and_auto_concurrency(tmp_path, monkeypatch):
    from onecat import gpu

    gpu_uuid = "GPU-22222222-2222-2222-2222-222222222222"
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
    # Standard bin/onecat + lib/lib1cat_sm70.so layout
    install_root = tmp_path / "opt-1cat"
    (install_root / "bin").mkdir(parents=True)
    (install_root / "lib").mkdir(parents=True)
    binary = _make_fake_onecat_binary(install_root / "bin")
    (install_root / "bin" / "lib1cat_sm70.so").unlink()
    (install_root / "lib" / "lib1cat_sm70.so").write_bytes(b"ELF")

    rec = runtimes.inspect_runtime({"name": "1Cat V2 2.0.0", "python_path": str(binary)})
    assert rec["validated"] is True
    env = runtime_environment(rec)
    assert str((install_root / "lib").resolve()) in env.get("LD_LIBRARY_PATH", "")

    # Raw HF directory (no rank0.1cw): should pass --cache-dir for automatic first-load pre-packing
    raw_model = tmp_path / "hf-model"
    raw_model.mkdir()
    (raw_model / "config.json").write_text('{"architectures":["Qwen3_5ForConditionalGeneration"],"max_position_embeddings":262144}')
    (raw_model / "model.safetensors").write_bytes(b"ST")

    auto_prof = {
        "name": "Auto Raw Model",
        "model_path": str(raw_model),
        "runtime_id": rec["id"],
        "served_model_name": "qwen35-auto",
        "gpu_uuids": [gpu_uuid],
        "tensor_parallel_size": 1,
        "kv_cache_dtype": "int8_per_token_head",
        "auto_profile": True,
    }
    validated_auto, rt = engine.validate_profile(auto_prof)
    argv_auto = engine.build_argv(validated_auto, rt, 18001, "key1")
    assert argv_auto[argv_auto.index("--kv-codec") + 1] == "int8"
    assert "--cache-dir" in argv_auto
    assert argv_auto[argv_auto.index("--cache-dir") + 1] == str(engine.native_v2_pack_cache_dir())
    assert "--pack-dir" not in argv_auto
    assert "--max-concurrency" not in argv_auto
    assert "--max-context" not in argv_auto
    assert "--min-sm-clock" not in argv_auto

    env_launch = engine.runtime_env(rt, validated_auto)
    assert env_launch.get("ONECAT_CACHE_DIR") == str(engine.native_v2_pack_cache_dir())

    # Explicit custom profile: forwards V2.0.0 knobs cleanly
    custom_prof = {
        **auto_prof,
        "name": "Custom Raw Model",
        "auto_profile": False,
        "max_model_len": 131072,
        "max_num_seqs": 16,
        "hicache_gb": 12.0,
        "default_greedy": True,
        "request_timeout_s": 600,
        "max_queue_depth": 64,
        "lora_adapters": ["coder=/models/lora-coder"],
    }
    validated_custom, _ = engine.validate_profile(custom_prof)
    argv_custom = engine.build_argv(validated_custom, rt, 18002, "key2")
    assert argv_custom[argv_custom.index("--max-context") + 1] == "131072"
    assert argv_custom[argv_custom.index("--max-concurrency") + 1] == "16"
    assert argv_custom[argv_custom.index("--hicache-gb") + 1] == "12.0"
    assert "--default-greedy" in argv_custom
    assert argv_custom[argv_custom.index("--request-timeout-s") + 1] == "600"
    assert argv_custom[argv_custom.index("--max-queue-depth") + 1] == "64"
    assert argv_custom[argv_custom.index("--lora") + 1] == "coder=/models/lora-coder"


def test_v2_0_0_pack_cache_and_sleep_wake_endpoints(client, monkeypatch):
    cache_root = engine.native_v2_pack_cache_dir()
    p1 = cache_root / "abc123def456"
    p1.mkdir(parents=True, exist_ok=True)
    (p1 / "rank0.1cw").write_bytes(b"1CWDATA" * 16)
    (p1 / "pack_meta.json").write_text(json.dumps({"source_model": "/models/Qwen4-35B", "tp_size": 4}))

    resp = client.get("/api/cache/packs")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["items"]) == 1
    assert body["items"][0]["id"] == "abc123def456"
    assert body["items"][0]["tp"] == 4
    assert body["total_bytes"] > 0

    del_resp = client.delete("/api/cache/packs?pack_id=abc123def456")
    assert del_resp.status_code == 200
    assert del_resp.json()["removed"] == 1
    assert client.get("/api/cache/packs").json()["items"] == []

    # Sleep / wake / sleep-status passthrough
    ready_inst = {
        "instance_id": "inst-sleep",
        "launch_id": "inst-sleep",
        "state": "ready",
        "pid": os.getpid(),
        "process_created": 1.0,
        "port": 18997,
        "api_key": "k-sleep",
        "profile": {"name": "V2", "served_model_name": "v2-model", "gpu_uuids": []},
    }
    db.put("engine_instances", "inst-sleep", ready_inst)
    db.put("engine", "active", ready_inst)
    monkeypatch.setattr(engine, "find_instance", lambda **kw: ready_inst)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/sleep":
            return httpx.Response(200, json={"sleeping": True, "level": 1})
        if request.url.path == "/v1/wake":
            return httpx.Response(200, json={"sleeping": False})
        if request.url.path == "/v1/sleep_status":
            return httpx.Response(200, json={"sleeping": True})
        return httpx.Response(404)

    orig_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda *a, **kw: orig_client(*a, transport=httpx.MockTransport(handler), **kw),
    )

    assert client.post("/api/inference/sleep", json={"level": 1}).json()["sleeping"] is True
    assert client.get("/api/inference/sleep-status").json()["sleeping"] is True
    assert client.post("/api/inference/wake", json={}).json()["sleeping"] is False


def test_v2_0_0_offline_tarball_import(tmp_path, monkeypatch):
    import tarfile

    stage = tmp_path / "stage" / "onecat-v2-2.0.0-linux-x86_64-sm70"
    (stage / "bin").mkdir(parents=True)
    (stage / "lib").mkdir(parents=True)
    _make_fake_onecat_binary(stage / "bin")
    (stage / "bin" / "lib1cat_sm70.so").unlink()
    (stage / "lib" / "lib1cat_sm70.so").write_bytes(b"ELF")

    archive = tmp_path / "onecat-v2-2.0.0-linux-x86_64-sm70.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(stage, arcname=stage.name)

    class DummyJob:
        def __init__(self, payload):
            self.payload = payload

        def update(self, *args, **kwargs):
            pass

    result = runtimes.import_offline(DummyJob({"path": str(archive), "name": "1Cat V2 Tarball"}))
    rec = db.get("runtimes", result["runtime_id"])
    assert rec["validated"] is True
    assert rec["kind"] == "native_v2"
    assert rec["managed"] is True
    assert Path(rec["python_path"]).name == "onecat"
    assert Path(rec["python_path"]).is_file()


def test_v2_tq4_nc_compact_prefill_lane_flag_gating_and_mistral5_thinking(tmp_path):
    from onecat import chat_settings, model_controls, vram

    # 1. KV codec mapping + 4-bit VRAM sizing
    assert engine._map_native_v2_kv_codec("tq4_nc") == "tq4_nc"
    assert engine._map_native_v2_kv_codec("tq4") == "tq4_nc"
    assert engine._map_native_v2_kv_codec("nvfp4") == "nvfp4"
    assert vram._kv_elem_bytes("tq4_nc") == ("tq4_nc", 0.5625)

    # 2. Flag-gating: older V2 drops --compact-prefill-lane; newer V2 emits it + scheduler flags
    base_profile = {
        "name": "V2 Tuned",
        "model_path": str(tmp_path),
        "runtime_id": "rt-v2",
        "served_model_name": "qwen4-v2",
        "gpu_uuids": [f"GPU-00000000-0000-0000-0000-00000000000{i}" for i in range(4)],
        "tensor_parallel_size": 4,
        "kv_cache_dtype": "tq4_nc",
        "max_model_len": 262144,
        "max_num_seqs": 8,
        "compact_prefill_lane": True,
        "schedule_policy": "lpm",
        "request_timeout_s": 3600,
        "default_chat_template_kwargs": {"enable_thinking": True},
        "extra_args": ["--trust-remote-code", "--reasoning-parser", "qwen3"],
    }
    older_rt = {
        "id": "rt-old",
        "kind": "native_v2",
        "python_path": "/usr/local/bin/onecat",
        "capabilities": {
            "runtime_kind": "native_v2",
            "serve_flags": ["--model", "--served-name", "--tp", "--kv-codec", "--request-timeout-s"],
        },
    }
    newer_rt = {
        "id": "rt-new",
        "kind": "native_v2",
        "python_path": "/usr/local/bin/onecat",
        "capabilities": {
            "runtime_kind": "native_v2",
            "serve_flags": [
                "--model", "--served-name", "--tp", "--kv-codec",
                "--compact-prefill-lane", "--schedule-policy",
                "--request-timeout-s", "--default-chat-template-kwargs",
            ],
        },
    }
    old_argv = engine.build_argv(base_profile, older_rt, 18000, None)
    assert "--kv-codec" in old_argv and old_argv[old_argv.index("--kv-codec") + 1] == "tq4_nc"
    assert "--compact-prefill-lane" not in old_argv
    assert "--trust-remote-code" not in old_argv
    assert "--request-timeout-s" in old_argv and old_argv[old_argv.index("--request-timeout-s") + 1] == "3600"

    new_argv = engine.build_argv(base_profile, newer_rt, 18000, None)
    assert "--compact-prefill-lane" in new_argv
    assert "--schedule-policy" in new_argv and new_argv[new_argv.index("--schedule-policy") + 1] == "lpm"
    assert "--default-chat-template-kwargs" in new_argv

    # 3. Mistral 5 Tekken v15 reasoning_effort (`low`, `high`, `max`) + thinking_token_budget
    m5_dir = tmp_path / "nemochonk"
    m5_dir.mkdir()
    (m5_dir / "params.json").write_text(
        json.dumps({"hybrid_layer_pattern": "M*E", "gdp": {}, "dsa": {}, "moe": {"experts_fake_quant": "mxfp4"}})
    )
    (m5_dir / "tekken.json").write_text("{}")
    support = model_controls.thinking_support({"model_path": str(m5_dir)})
    assert support["supported"] is True and support["required"] is False
    assert support["efforts"] == ["low", "high", "max"]
    assert support["default_effort"] == "high"
    assert model_controls.thinking_kwargs({"model_path": str(m5_dir)}, True, "max") == {"reasoning_effort": "max"}
    norm = chat_settings.normalize({"thinking_effort": "max", "thinking_token_budget": 4096})
    assert norm["thinking_effort"] == "max" and norm["thinking_token_budget"] == 4096


def test_lora_adapter_proxy_routing_models_list_and_3000s_timeout(client, monkeypatch):
    key = auth.issue("lora-test", scope="inference")
    ready_inst = {
        "instance_id": "inst-lora",
        "launch_id": "inst-lora",
        "state": "ready",
        "pid": os.getpid(),
        "process_created": 1.0,
        "port": 18997,
        "api_key": "secret",
        "profile_id": "prof-lora",
        "profile": {
            "name": "Qwen4-V2",
            "served_model_name": "qwen4-base",
            "gpu_uuids": [],
            "max_num_seqs": 8,
            "request_timeout_s": 3600,
            "lora_adapters": ["coder=/models/loras/coder"],
        },
    }
    db.put("engine_instances", "inst-lora", ready_inst)
    db.put("engine", "active", ready_inst)
    monkeypatch.setattr(engine, "ready_instances", lambda: [db.get("engine_instances", "inst-lora")])
    monkeypatch.setattr(engine, "private_state", lambda: db.get("engine", "active"))

    # Upstream proxy timeout scales with request_timeout_s (>= 3060s)
    timeout = proxy._upstream_timeout(ready_inst)
    assert timeout.read >= 3660

    # Preloaded LoRA resolves in proxy.connection() and /v1/models
    _, _, st = proxy.connection(model="coder")
    assert st["instance_id"] == "inst-lora"
    models_before = {m["id"] for m in client.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).json()["data"]}
    assert models_before == {"qwen4-base", "coder"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path in {"/v1/load_lora_adapter", "/v1/unload_lora_adapter"}:
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404)

    real_async = httpx.AsyncClient
    monkeypatch.setattr(proxy.httpx, "AsyncClient", lambda *a, **kw: real_async(*a, transport=httpx.MockTransport(handler), **kw))

    # Dynamic LoRA load/unload must reject inference-scoped keys and require admin scope
    r_forbidden = client.post(
        "/v1/load_lora_adapter",
        json={"lora_name": "math-v2", "lora_path": "/models/loras/math"},
        headers={"Authorization": f"Bearer {key}"},
    )
    assert r_forbidden.status_code == 403

    admin_key = auth.issue("lora-admin", scope="admin")
    r_load = client.post(
        "/v1/load_lora_adapter",
        json={"lora_name": "math-v2", "lora_path": "/models/loras/math"},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert r_load.status_code == 200
    models_after = {m["id"] for m in client.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).json()["data"]}
    assert "math-v2" in models_after
    _, _, st2 = proxy.connection(model="math-v2")
    assert st2["instance_id"] == "inst-lora"

    r_unload_forbidden = client.post(
        "/v1/unload_lora_adapter",
        json={"lora_name": "math-v2"},
        headers={"Authorization": f"Bearer {key}"},
    )
    assert r_unload_forbidden.status_code == 403

    r_unload = client.post(
        "/v1/unload_lora_adapter",
        json={"lora_name": "math-v2"},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert r_unload.status_code == 200
    models_final = {m["id"] for m in client.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).json()["data"]}
    assert "math-v2" not in models_final


def test_v2_audit_fixes_speculative_ansi_quant_and_capabilities(tmp_path, monkeypatch):
    from onecat import catalog, models

    monkeypatch.setenv("ONECAT_STATE_DIR", str(tmp_path / "state"))

    # 1. _clean_speculative_config drops runtime telemetry counters
    raw_spec = {
        "method": "dflash2",
        "num_speculative_tokens": 7,
        "dynamic": True,
        "accepted_tokens": 1234,
        "draft_tokens": 2000,
        "rounds_by_k": [0, 12, 34, 56],
        "mean_accepted_length": 4.2,
    }
    cleaned = engine._clean_speculative_config(raw_spec)
    assert cleaned == {"method": "dflash2", "num_speculative_tokens": 7, "dynamic": True}
    assert engine._clean_speculative_config({"accepted_tokens": 10}) is None

    # 2. _strip_ansi strips terminal color codes from logs
    colored = "\x1b[2m2026-12-20T00:00:00Z\x1b[0m \x1b[32m INFO\x1b[0m server ready\n"
    assert engine._strip_ansi(colored) == "2026-12-20T00:00:00Z  INFO server ready\n"

    # 3. _detect_quantization resolves dtype fallback and modelopt -> nvfp4
    bf16_dir = tmp_path / "Muse-Glimmer-1.5-30B"
    bf16_dir.mkdir()
    (bf16_dir / "config.json").write_text(json.dumps({"model_type": "muse_glimmer", "dtype": "bfloat16"}))
    (bf16_dir / "model.safetensors").write_bytes(b"0")
    bf16_info = models.inspect_model(str(bf16_dir))
    assert bf16_info["quantization"] == "bfloat16"

    nvfp4_dir = tmp_path / "Muse-Glimmer-1.5-30B-NVFP4"
    nvfp4_dir.mkdir()
    (nvfp4_dir / "config.json").write_text(
        json.dumps({"model_type": "muse_glimmer", "quantization_config": {"quant_method": "modelopt"}})
    )
    (nvfp4_dir / "hf_quant_config.json").write_text(
        json.dumps({"quantization": {"quant_algo": "NVFP4"}})
    )
    (nvfp4_dir / "model.safetensors").write_bytes(b"0")
    nvfp4_info = models.inspect_model(str(nvfp4_dir))
    assert nvfp4_info["quantization"] == "nvfp4"

    # Local precision-matched Muse-Glimmer draft links cleanly
    draft_dir = tmp_path / "Muse-Glimmer-1.5-30B-NVFP4-assistant"
    draft_dir.mkdir()
    (draft_dir / "config.json").write_text(
        json.dumps({"architectures": ["DFlash2DraftModel"], "dflash_config": {"target_layers": [0]}})
    )
    (draft_dir / "model.safetensors").write_bytes(b"0")
    draft_info = models.inspect_model(str(draft_dir))
    assert draft_info["role"] == "draft"

    # 4. .1cw Muse pack gets distinct TP2 name & bundled_dflash2=True
    pack_dir = tmp_path / "muse-glimmer-15-nvfp4-tp2-df2"
    pack_dir.mkdir()
    (pack_dir / "config.json").write_text(json.dumps({"model_type": "muse_glimmer"}))
    (pack_dir / "pack_meta.json").write_text(
        json.dumps(
            {
                "model_family": "muse_glimmer",
                "source_model": "/nas/models/Muse-Glimmer-1.5-30B-NVFP4",
                "is_nvfp4": True,
                "has_dflash2": True,
                "tp_size": 2,
            }
        )
    )
    (pack_dir / "rank0.1cw").write_bytes(b"0")
    (pack_dir / "rank1.1cw").write_bytes(b"0")
    pack_info = models.inspect_model(str(pack_dir))
    assert pack_info["name"] == "Muse-Glimmer-1.5-30B-NVFP4 (.1cw TP2)"
    assert pack_info["quantization"] == "nvfp4"

    # Register native V2 runtime
    rt = {
        "id": "rt-v2-audit",
        "name": "1CatRT 2.0.0",
        "kind": "native_v2",
        "python_path": "/usr/local/bin/onecat",
        "validated": True,
        "capabilities": {"runtime_kind": "native_v2", "engine_version": "2.0.0", "serve_flags": ["--model"]},
    }
    db.put("runtimes", rt["id"], rt)

    pack_caps = catalog.capabilities(str(pack_dir), rt["id"])
    assert pack_caps["bundled_dflash2"] is True
    assert "dflash2" in pack_caps["accelerators"]
    assert "dspark" not in pack_caps["accelerators"]

    # Local Muse NVFP4 target links precision-matched local draft & has no bogus dspark
    muse_caps = catalog.capabilities(str(nvfp4_dir), rt["id"])
    assert muse_caps["draft_local_path"] == str(draft_dir.resolve())
    assert "dspark" not in muse_caps["accelerators"]
    assert "mtp" not in muse_caps["accelerators"]

    # Local DeepSeek V4.1 does NOT get bogus dspark
    ds_dir = tmp_path / "DeepSeek-V4.1-Flash"
    ds_dir.mkdir()
    (ds_dir / "config.json").write_text(json.dumps({"model_type": "deepseek_v32", "dtype": "bfloat16"}))
    (ds_dir / "model.safetensors").write_bytes(b"0")
    ds_caps = catalog.capabilities(str(ds_dir), rt["id"])
    assert "dspark" not in ds_caps["accelerators"]
    assert "dflash2" not in ds_caps["accelerators"]

    # Undownloaded V1-only catalog model reports runtime_compatible=False on V2 and no bogus accels
    v1_only_caps = catalog.capabilities(
        "",
        rt["id"],
        catalog_id="okwinds/Qwen3-30B-A3B-Instruct-2507-Int8-W8A16",
    )
    assert v1_only_caps["runtime_compatible"] is False
    assert "Python 1Cat-vLLM (1.x)" in v1_only_caps["runtime_mismatch_reason"]
    assert "dspark" not in v1_only_caps["accelerators"]
    assert "dflash2" not in v1_only_caps["accelerators"]


def test_unified_storage_disk_selector_and_pack_cache_dir(tmp_path, monkeypatch):
    from onecat import models, storage

    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path / "state"))
    nvme_root = tmp_path / "mnt-nvme" / "onecat-studio"

    overview_before = storage.list_storage_disks()
    assert overview_before["disks"]
    assert overview_before["pack_cache_directory"].endswith("cache/packs")

    overview_after = storage.select_storage(storage_root=str(nvme_root))
    assert overview_after["model_directory"] == str((nvme_root / "models").resolve())
    assert overview_after["pack_cache_directory"] == str((nvme_root / "cache" / "packs").resolve())
    assert overview_after["unified"] is True
    assert engine.native_v2_pack_cache_dir() == (nvme_root / "cache" / "packs").resolve()

    # ModelScope cache follows the unified storage root so large downloads stay off the small root disk
    hub_api = models.hub()
    cfg = getattr(hub_api, "_config", None) or getattr(hub_api, "config", None)
    assert Path(cfg.cache_dir) == (nvme_root / "cache" / "modelscope").resolve()

    # V2 runtime_env propagates configured pack_cache_directory via ONECAT_CACHE_DIR
    rt = {
        "id": "rt-v2",
        "kind": "native_v2",
        "python_path": "/usr/local/bin/onecat",
        "environment": {},
        "capabilities": {"runtime_kind": "native_v2"},
    }
    monkeypatch.setenv("ONECAT_CACHE_DIR", "/stale/env/cache")
    env = engine.runtime_env(rt, {"model_path": str(tmp_path), "gpu_uuids": []})
    assert env["ONECAT_CACHE_DIR"] == str((nvme_root / "cache" / "packs").resolve())


def test_engine_start_imports_is_native_v2_runtime_and_reaches_ready(tmp_path, monkeypatch):
    from onecat import gpu_control, jobs, runtimes
    from onecat.creative import services as creative_services

    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path / "state"))
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text('{"model_type":"qwen3"}')

    rt = {
        "id": "rt-v2-start",
        "kind": "native_v2",
        "binary_path": "/usr/local/bin/onecat",
        "python_path": "/usr/local/bin/onecat",
        "capabilities": {"runtime_kind": "native_v2"},
    }
    profile = {
        "id": "prof-start",
        "name": "TestModel",
        "runtime_id": "rt-v2-start",
        "model_path": str(model_dir),
        "served_model_name": "test-model",
        "gpu_uuids": [],
        "tensor_parallel_size": 1,
        "max_model_len": 4096,
        "max_num_seqs": 4,
    }
    db.put("runtimes", rt["id"], rt)
    db.put("profiles", profile["id"], profile)

    monkeypatch.setattr(engine, "validate_profile", lambda p: (p, rt))
    monkeypatch.setattr(creative_services, "release_overlapping", lambda j, uuids: None)
    monkeypatch.setattr(runtimes, "with_serve_flags", lambda r: r)
    monkeypatch.setattr(engine, "build_argv", lambda p, r, port, key: ["onecat", "serve"])
    monkeypatch.setattr(gpu_control, "ensure_saved", lambda uuids: None)
    monkeypatch.setattr(
        engine,
        "launch",
        lambda cmd, r, p, logfile: {"pid": os.getpid(), "pgid": os.getpgrp(), "process_created": 123.0},
    )
    monkeypatch.setattr(engine, "same_process", lambda pid, created: True)
    monkeypatch.setattr(engine, "sync_primary_active", lambda preferred=None: None)
    monkeypatch.setattr(engine, "ready_instances", lambda: [])
    monkeypatch.setattr(engine, "running_instances", lambda: [])
    monkeypatch.setattr(engine, "overlapping_instances", lambda uuids, profile_id=None: [])
    monkeypatch.setattr(engine, "read_acceleration", lambda data, client: {"engine": "1catrt"})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "test-model"}]})
        if request.url.path == "/v1/onecat/status":
            return httpx.Response(200, json={"version": "2.0.0", "model": {"max_model_len": 4096}})
        return httpx.Response(200, json={})

    orig_client = httpx.Client
    monkeypatch.setattr(
        engine.httpx,
        "Client",
        lambda *a, **kw: orig_client(*a, transport=httpx.MockTransport(handler), **kw),
    )

    db.put(
        "jobs",
        "job-start-v2",
        {"id": "job-start-v2", "kind": "start_model", "state": "running", "payload": {"profile_id": profile["id"]}},
    )
    job = jobs.Job("job-start-v2")
    monkeypatch.setattr(job, "check_cancelled", lambda: None)
    monkeypatch.setattr(job, "update", lambda *a, **kw: None)

    result = engine.start(job, profile["id"])
    assert result["profile_id"] == profile["id"]
    assert result["instance_id"] == "job-start-v2"
    inst = db.get("engine_instances", "job-start-v2")
    assert inst["state"] == "ready"
    assert inst["runtime_id"] == rt["id"]


def test_legacy_default_chat_template_kwargs_migration_and_verified_catalog_clean(client, monkeypatch):
    from onecat import catalog
    from onecat.schemas import Profile

    # 1. Every verified catalog entry must pass Profile validation without hitting
    # `Extra arguments cannot override managed fields` (regression for Qwen3.8-Flash-Next / 27B).
    data_path = Path(catalog.__file__).resolve().parent / "data" / "verified-models-v1.json"
    entries = json.loads(data_path.read_text(encoding="utf-8"))["entries"]
    assert entries
    for entry in entries:
        rec = entry.get("recommended") or {}
        if not rec:
            continue
        extras = rec.get("extra_args") or []
        assert not any(a.split("=", 1)[0] == "--default-chat-template-kwargs" for a in extras), (
            f"{entry['id']} still ships --default-chat-template-kwargs in recommended.extra_args"
        )
        # Validate directly via Profile schema
        payload = {
            "name": entry["name"],
            "model_path": "/models/placeholder",
            "runtime_id": "rt-test",
            **rec,
        }
        validated = Profile.model_validate(payload)
        assert "--default-chat-template-kwargs" not in validated.extra_args

    # 2. Legacy 0.7.x profiles with `--default-chat-template-kwargs` in extra_args
    # must transparently migrate into `default_chat_template_kwargs` (both space and `=` forms).
    legacy_space = Profile.model_validate(
        {
            "name": "Qwen3.8-Flash-Next · NVFP4",
            "model_path": "/models/flash-next",
            "runtime_id": "rt-v2",
            "extra_args": [
                "--trust-remote-code",
                "--default-chat-template-kwargs",
                '{"enable_thinking":false}',
                "--seed",
                "0",
            ],
        }
    )
    assert legacy_space.extra_args == ["--trust-remote-code", "--seed", "0"]
    assert legacy_space.default_chat_template_kwargs == {"enable_thinking": False}

    legacy_eq = Profile.model_validate(
        {
            "name": "Qwen3.8-27B · NVFP4",
            "model_path": "/models/qwen38-27b",
            "runtime_id": "rt-v2",
            "extra_args": ['--default-chat-template-kwargs={"enable_thinking":true}'],
        }
    )
    assert legacy_eq.extra_args == []
    assert legacy_eq.default_chat_template_kwargs == {"enable_thinking": True}

    # Explicit structured field takes precedence over legacy extra_args value.
    explicit_wins = Profile.model_validate(
        {
            "name": "Explicit Wins",
            "model_path": "/models/flash-next",
            "runtime_id": "rt-v2",
            "default_chat_template_kwargs": {"enable_thinking": True},
            "extra_args": ["--default-chat-template-kwargs", '{"enable_thinking":false}'],
        }
    )
    assert explicit_wins.extra_args == []
    assert explicit_wins.default_chat_template_kwargs == {"enable_thinking": True}

    # Other managed flags and malformed JSON remain strictly rejected.
    with pytest.raises(ValueError, match="Extra arguments cannot override managed fields"):
        Profile.model_validate(
            {
                "name": "Bad Managed Flag",
                "model_path": "/models/flash-next",
                "runtime_id": "rt-v2",
                "extra_args": ["--host", "0.0.0.0"],
            }
        )
    with pytest.raises(ValueError, match="Extra arguments cannot override managed fields"):
        Profile.model_validate(
            {
                "name": "Malformed Template Kwargs",
                "model_path": "/models/flash-next",
                "runtime_id": "rt-v2",
                "extra_args": ["--default-chat-template-kwargs", "not-json"],
            }
        )

    # 3. Startup backfill auto-heals legacy persisted DB profiles in place.
    db.put(
        "profiles",
        "prof-legacy-flash",
        {
            "id": "prof-legacy-flash",
            "name": "Qwen3.8-Flash-Next · NVFP4 · 默认",
            "model_path": "/models/flash-next",
            "runtime_id": "rt-v2",
            "source": "catalog-default",
            "catalog_id": "RadixArk/Qwen3.8-Flash-Next-NVFP4",
            "extra_args": [
                "--trust-remote-code",
                "--default-chat-template-kwargs",
                '{"enable_thinking":false}',
            ],
        },
    )
    catalog.backfill_default_profiles()
    healed = db.get("profiles", "prof-legacy-flash")
    assert healed["extra_args"] == ["--trust-remote-code"]
    assert healed["default_chat_template_kwargs"] == {"enable_thinking": False}

    # 4. V1 build_argv also forwards default_chat_template_kwargs when supported.
    v1_rt = {
        "id": "rt-v1",
        "python_path": "/opt/venv/bin/python",
        "capabilities": {
            "serve_flags": ["--model", "--default-chat-template-kwargs"],
        },
    }
    v1_argv = engine.build_argv(legacy_space.model_dump(), v1_rt, 18000, None)
    assert "--default-chat-template-kwargs" in v1_argv
    idx = v1_argv.index("--default-chat-template-kwargs")
    assert json.loads(v1_argv[idx + 1]) == {"enable_thinking": False}






