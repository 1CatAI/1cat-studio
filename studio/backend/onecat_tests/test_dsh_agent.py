# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from onecat import db
from onecat.agent import dsh_runtime, engines, tasks


def test_dsh_is_default_engine_adapter():
    assert engines.adapter().name == "dsh"
    assert engines.adapter("dsh").name == "dsh"
    assert engines.adapter("dsh").version == dsh_runtime.VERSION


def test_dsh_runtime_prepare_wires_active_model_and_full_access(tmp_path, monkeypatch):
    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    fake_node = tmp_path / "node"
    fake_dsh = tmp_path / "bin.js"
    fake_node.write_text("#!/bin/sh\n")
    fake_dsh.write_text("// stub\n")
    monkeypatch.setattr(
        dsh_runtime,
        "_resolve_binaries",
        lambda: (str(fake_node), str(fake_dsh), dsh_runtime.VERSION),
    )

    project = {"id": "proj-1", "name": "Demo"}
    task = {
        "id": "task-1",
        "model": "inkling-2-mini",
        "context_window": 131072,
        "permission": "danger-full-access",
        "execution_permission": "danger-full-access",
        "mode": "default",
    }
    cmd, env, token, workspace = dsh_runtime.prepare(project, task)
    try:
        assert cmd[:4] == [str(fake_node), str(fake_dsh), "--profile", "acp"]
        assert cmd[4] == "--patch"
        patch_path = Path(cmd[5])
        assert patch_path.is_file()
        patch = json.loads(patch_path.read_text())
        by_id = {row["id"]: row for row in patch}
        provider = by_id["llm-pi-ai"]["config"]["providers"]["onecat-local"]
        assert provider["api"] == "openai-completions"
        assert provider["baseURL"].endswith("/internal/agent/v1")
        assert provider["models"][0]["id"] == "inkling-2-mini"
        assert provider["models"][0]["contextWindow"] == 131072
        assert by_id["agent-default-model"]["config"] == {
            "provider": "onecat-local",
            "model": "inkling-2-mini",
        }
        assert by_id["acp"]["config"] == {
            "provider": "onecat-local",
            "model": "inkling-2-mini",
        }
        assert by_id["session-telemetry-otel"]["disabled"] is True
        assert env["DSH_PERMISSION_MODE"] == "danger-full-access"
        assert env["ONECAT_LOCAL_API_KEY"] == token
        assert workspace.is_dir()

        ctx = dsh_runtime.model_context(token)
        assert ctx is not None
        assert ctx["engine"] == "dsh"
        assert ctx["task_id"] == "task-1"
        assert ctx["project_id"] == "proj-1"
    finally:
        dsh_runtime.revoke_model_token(token)
    assert dsh_runtime.model_context(token) is None


def test_dsh_runtime_prepare_respects_readonly_and_workspace_write(tmp_path, monkeypatch):
    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    monkeypatch.setattr(
        dsh_runtime,
        "_resolve_binaries",
        lambda: ("/usr/bin/node", "/opt/dsh/bin.js", dsh_runtime.VERSION),
    )

    _, env_ro, tok_ro, _ = dsh_runtime.prepare(
        {"id": "proj-ro"},
        {"id": "task-ro", "model": "m", "permission": "read-only", "execution_permission": "read-only"},
    )
    dsh_runtime.revoke_model_token(tok_ro)
    assert env_ro["DSH_PERMISSION_MODE"] == "read-only"

    _, env_ww, tok_ww, _ = dsh_runtime.prepare(
        {"id": "proj-ww"},
        {
            "id": "task-ww",
            "model": "m",
            "permission": "workspace-write",
            "execution_permission": "workspace-write",
        },
    )
    dsh_runtime.revoke_model_token(tok_ww)
    assert env_ww["DSH_PERMISSION_MODE"] == "workspace-write"


def test_dsh_run_ingests_acp_updates_and_auto_approves(tmp_path, monkeypatch):
    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    record = {
        "id": "task-acp",
        "project_id": "proj-acp",
        "title": "Test",
        "state": "running",
        "model": "inkling-2-mini",
        "engine": "dsh",
        "permission": "danger-full-access",
        "execution_permission": "danger-full-access",
        "current_turn": "turn-1",
        "context_window": 131072,
        "items": [],
        "approvals": [],
        "model_calls": 0,
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_tokens": 0,
            "missing_calls": 0,
            "cache_missing_calls": 0,
        },
        "metrics": {
            "llm_s": 0,
            "tool_s": 0,
            "tool_calls": 0,
            "ttft_s": 0,
            "ttft_count": 0,
            "decode_s": 0,
            "decode_tokens": 0,
            "decode_calls": 0,
        },
    }
    run = tasks.DshRun(record, {"id": "proj-acp", "name": "Demo"}, "hello")

    run._ingest_update(
        {
            "sessionUpdate": "agent_thought_chunk",
            "messageId": "m1",
            "content": {"type": "text", "text": "thinking..."},
        }
    )
    run._ingest_update(
        {
            "sessionUpdate": "agent_message_chunk",
            "messageId": "m1",
            "content": {"type": "text", "text": "Hello "},
        }
    )
    run._ingest_update(
        {
            "sessionUpdate": "agent_message_chunk",
            "messageId": "m1",
            "content": {"type": "text", "text": "world"},
        }
    )
    run._ingest_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "call-1",
            "title": "bash",
            "rawInput": {"command": "echo ok"},
        }
    )
    run._ingest_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call-1",
            "status": "completed",
            "content": [{"type": "content", "content": {"type": "text", "text": "ok\n"}}],
        }
    )
    run._ingest_update({"sessionUpdate": "usage_update", "used": 2048, "size": 131072})

    by_type = {item["type"]: item for item in record["items"]}
    assert by_type["reasoning"]["text"] == "thinking..."
    assert by_type["agentMessage"]["text"] == "Hello world"
    assert by_type["commandExecution"]["command"] == "echo ok"
    assert by_type["commandExecution"]["status"] == "completed"
    assert by_type["commandExecution"]["exitCode"] == 0
    assert "ok" in by_type["commandExecution"]["aggregatedOutput"]
    assert record["metrics"]["tool_calls"] == 1
    assert record["context_usage"]["last"]["totalTokens"] == 2048

    written: list[dict] = []
    run._write_json = written.append  # type: ignore[method-assign]
    asyncio.run(
        run._handle_permission_request(
            7,
            {
                "options": [
                    {"optionId": "allow-once", "kind": "allow_once"},
                    {"optionId": "reject-once", "kind": "reject_once"},
                ]
            },
        )
    )
    assert written[-1]["id"] == 7
    assert written[-1]["result"]["outcome"]["optionId"] == "allow-once"

    record["execution_permission"] = "read-only"
    asyncio.run(
        run._handle_permission_request(
            8,
            {
                "options": [
                    {"optionId": "allow-once", "kind": "allow_once"},
                    {"optionId": "reject-once", "kind": "reject_once"},
                ]
            },
        )
    )
    assert written[-1]["id"] == 8
    assert written[-1]["result"]["outcome"]["optionId"] == "reject-once"
