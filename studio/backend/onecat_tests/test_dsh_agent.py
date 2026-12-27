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
        assert provider["models"][0]["maxTokens"] == 131072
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


def test_dsh_run_execute_completes_and_captures_file_changes(tmp_path, monkeypatch):
    import sys

    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    project_id = "proj-exec"
    project = {"id": project_id, "name": "Exec"}
    db.put("agent_projects", project_id, project)
    workspace = tmp_path / "agent/projects" / project_id / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)

    mock_acp = tmp_path / "mock_acp.py"
    mock_acp.write_text(
        """
import json, sys, pathlib
for line in sys.stdin:
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}}), flush=True)
    elif method == "session/new":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-1"}}), flush=True)
    elif method == "session/prompt":
        pathlib.Path("created.txt").write_text("hello dsh\\n")
        print(json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": "sess-1", "update": {
                "sessionUpdate": "agent_message_chunk",
                "messageId": "m1",
                "content": {"type": "text", "text": "Done creating created.txt"},
            }},
        }), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}}), flush=True)
    elif method == "session/close":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {}}), flush=True)
        break
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        dsh_runtime,
        "prepare",
        lambda proj, tsk: ([sys.executable, str(mock_acp)], {}, "tok-1", workspace),
    )

    record = {
        "id": "task-exec",
        "project_id": project_id,
        "title": "Create file",
        "state": "starting",
        "settled": False,
        "model": "inkling-2-mini",
        "engine": "dsh",
        "permission": "danger-full-access",
        "execution_permission": "danger-full-access",
        "operation": "turn",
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
    run = tasks.DshRun(record, project, "create created.txt")
    asyncio.run(run.execute())
    assert record["state"] == "completed"
    assert record["settled"] is True
    assert record["dsh_session_id"] == "sess-1"
    assert any(c["path"] == "created.txt" and c["kind"] == "added" for c in record.get("changes", []))
    assert "hello dsh" in (record.get("diff") or "")


def test_inkling_effort_map_thinking_support(tmp_path):
    from onecat.model_controls import thinking_kwargs, thinking_support

    tpl = tmp_path / "chat_template.jinja"
    tpl.write_text(
        '{%- set effort_map = {"none": 0.0, "minimal": 0.1, "low": 0.2, "medium": 0.7, "high": 0.9, "xhigh": 0.99, "max": 0.99} -%}\n'
        '{%- set eff = reasoning_effort if reasoning_effort is defined else 0.9 -%}\n',
        encoding="utf-8",
    )
    profile = {"model_path": str(tmp_path)}
    support = thinking_support(profile)
    assert support["supported"] is True
    assert support["mode"] == "reasoning_effort"
    assert support["efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert support["default_effort"] == "high"
    assert thinking_kwargs(profile, False) == {"reasoning_effort": "none"}
    assert thinking_kwargs(profile, True, "low") == {"reasoning_effort": "low"}
    assert thinking_kwargs(profile, True, "xhigh") == {"reasoning_effort": "xhigh"}
    assert thinking_kwargs(profile, True, "max") == {"reasoning_effort": "max"}
    assert thinking_kwargs(profile, True) == {"reasoning_effort": "high"}


def test_dsh_proxy_live_streaming_reconciles_without_duplicates(tmp_path, monkeypatch):
    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    record = {
        "id": "task-stream",
        "project_id": "proj-stream",
        "title": "Stream",
        "state": "running",
        "model": "inkling-2-mini",
        "engine": "dsh",
        "current_turn": "t1",
        "context_window": 262144,
        "items": [],
        "approvals": [],
        "model_calls": 0,
        "usage": {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "missing_calls": 0, "cache_missing_calls": 0},
        "metrics": {"llm_s": 0, "tool_s": 0, "tool_calls": 0, "ttft_s": 0, "ttft_count": 0, "decode_s": 0, "decode_tokens": 0, "decode_calls": 0},
    }
    run = tasks.DshRun(record, {"id": "proj-stream", "name": "Demo"}, "hi")
    run.ingest_proxy_delta("req-1", {"reasoning_content": "step 1 "})
    run.ingest_proxy_delta("req-1", {"reasoning_content": "step 2"})
    assert record["live_phase"] == {"kind": "thinking"}
    run.ingest_proxy_delta("req-1", {"content": "Final "})
    run.ingest_proxy_delta("req-1", {"content": "answer"})
    assert record["live_phase"] == {"kind": "answering"}
    run.finish_proxy_stream("req-1")

    # Now ACP emits its post-hoc committed blocks: must reconcile in place with ZERO duplicates
    run._ingest_update({
        "sessionUpdate": "agent_thought_chunk",
        "messageId": "m-1",
        "content": {"type": "text", "text": "step 1 step 2"},
    })
    run._ingest_update({
        "sessionUpdate": "agent_message_chunk",
        "messageId": "m-1",
        "content": {"type": "text", "text": "Final answer"},
    })

    reasonings = [it for it in record["items"] if it["type"] == "reasoning"]
    answers = [it for it in record["items"] if it["type"] == "agentMessage"]
    assert len(reasonings) == 1
    assert len(answers) == 1
    assert reasonings[0]["text"] == "step 1 step 2"
    assert answers[0]["text"] == "Final answer"
    assert reasonings[0]["duration_ms"] is not None


def test_arch_based_dflash2_and_weight_based_mtp_detection(tmp_path):
    from onecat.catalog import _is_qwen38_27b_dflash_eligible
    from onecat.mtp_profiles import family_mtp

    runtime = {
        "validated": True,
        "capabilities": {
            "distributions": {"1cat-vllm": "1.5.5+cu128"},
            "distribution_version": "1.5.5+cu128",
        },
    }

    # Case 1: Community 27B fine-tune (DaisyRose-27B) with Qwen3.5 27B geometry AND MTP weights
    daisy = tmp_path / "DaisyRose-27B-NVFP4"
    daisy.mkdir()
    (daisy / "config.json").write_text(
        json.dumps(
            {
                "architectures": ["Qwen3_5ForConditionalGeneration"],
                "model_type": "qwen3_5",
                "text_config": {
                    "model_type": "qwen3_5_text",
                    "hidden_size": 5120,
                    "num_hidden_layers": 64,
                    "vocab_size": 248320,
                    "mtp_num_hidden_layers": 1,
                },
            }
        )
    )
    (daisy / "model-00001-of-00001.safetensors").write_bytes(b"stub")
    (daisy / "model.safetensors.index.json").write_text(
        json.dumps(
            {
                "weight_map": {
                    "model.language_model.layers.0.self_attn.q_proj.weight": "model-00001-of-00001.safetensors",
                    "mtp.layers.0.self_attn.q_proj.weight": "model-00001-of-00001.safetensors",
                }
            }
        )
    )
    assert _is_qwen38_27b_dflash_eligible(daisy, runtime) is True
    mtp_spec = family_mtp(runtime, daisy)
    assert mtp_spec == {"method": "mtp", "num_speculative_tokens": 4}

    # Case 2: Same 27B architecture WITHOUT MTP head weights in safetensors index -> DFlash2 OK, MTP disabled
    stripped = tmp_path / "Stripped-27B"
    stripped.mkdir()
    (stripped / "config.json").write_text((daisy / "config.json").read_text())
    (stripped / "model-00001-of-00001.safetensors").write_bytes(b"stub")
    (stripped / "model.safetensors.index.json").write_text(
        json.dumps(
            {
                "weight_map": {
                    "model.language_model.layers.0.self_attn.q_proj.weight": "model-00001-of-00001.safetensors",
                }
            }
        )
    )
    assert _is_qwen38_27b_dflash_eligible(stripped, runtime) is True
    assert family_mtp(runtime, stripped) is None


def test_file_changes_collapses_cloned_repo_and_keeps_explicit_config(tmp_path, monkeypatch):
    import os
    import shutil

    from onecat import db

    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "existing.html").write_text("<h1>ok</h1>", encoding="utf-8")
    db.put("agent_projects", "p-clone", {"id": "p-clone", "name": "Demo", "path": str(ws)})

    # Turn 1: agent runs `git clone ... autoclip` (25 files) and `cd .../autoclip && cp env.example .env`
    record = {"id": "t-clone", "project_id": "p-clone", "current_turn": "t1", "items": []}
    run = tasks.Run(record, {"id": "p-clone", "path": str(ws)}, "deploy autoclip")
    run.snapshot_files()
    repo_dir = ws / "autoclip"
    (repo_dir / ".git").mkdir(parents=True)
    (repo_dir / "env.example").write_text("PORT=8000\n", encoding="utf-8")
    for i in range(25):
        (repo_dir / f"src_{i:02d}.py").write_text(f"x = {i}\n", encoding="utf-8")
    (repo_dir / ".env").write_text("PORT=8000\n", encoding="utf-8")
    run.record_touched_input(
        {"command": f"cd {repo_dir} && cp env.example .env && mkdir -p data"},
        tool_name="bash",
    )

    res1 = run.file_changes()
    assert len(res1["changes"]) == 2
    folder_entry = next(c for c in res1["changes"] if c["path"] == "autoclip/")
    assert folder_entry["kind"] == "added"
    assert folder_entry["collapsed"] is True
    assert folder_entry["is_dir"] is True
    assert folder_entry["reason"] == "cloned_repo"
    assert folder_entry["file_count"] == 27
    env_entry = next(c for c in res1["changes"] if c["path"] == "autoclip/.env")
    assert env_entry["kind"] == "added"
    assert not env_entry.get("collapsed")

    # Turn 2: user asks agent to delete autoclip -> collapses into ONE removed_repo entry, not 27 rows!
    run.snapshot_files()
    shutil.rmtree(repo_dir)
    res2 = run.file_changes()
    assert len(res2["changes"]) == 1
    removed = res2["changes"][0]
    assert removed["path"] == "autoclip/"
    assert removed["kind"] == "deleted"
    assert removed["collapsed"] is True
    assert removed["reason"] == "removed_repo"
    assert removed["file_count"] == 27
    assert res2["files_truncated"] is False

    # Turn 3: huge (>2,000 files) workspace where deleting files shifts older files into the 2,000-file window
    huge = tmp_path / "huge-ws"
    huge.mkdir()
    old_ts = 1_700_000_000.0
    for i in range(2020):
        f = huge / f"f_{i:04d}.txt"
        f.write_text("x", encoding="utf-8")
        os.utime(f, (old_ts, old_ts))
    db.put("agent_projects", "p-huge", {"id": "p-huge", "name": "Huge", "path": str(huge)})
    run_huge = tasks.Run({"id": "t-huge", "project_id": "p-huge", "items": []}, {"id": "p-huge", "path": str(huge)}, "rm")
    run_huge.snapshot_files()
    assert run_huge.baseline_truncated is True
    # Delete first 5 files -> f_2000..f_2004 shift into the first 2,000 items, but MUST NOT appear as "added"!
    for i in range(5):
        (huge / f"f_{i:04d}.txt").unlink()
    res3 = run_huge.file_changes()
    assert all(c["kind"] == "deleted" for c in res3["changes"])
    assert len(res3["changes"]) == 5


def test_delete_agent_task_removes_record_and_task_dir(tmp_path, monkeypatch):
    from onecat import db

    monkeypatch.setenv("ONECAT_STUDIO_HOME", str(tmp_path))
    task_dir = tmp_path / "agent" / "tasks" / "t-del-1"
    task_dir.mkdir(parents=True)
    (task_dir / "trace.log").write_text("hi", encoding="utf-8")
    db.put("agent_tasks", "t-del-1", {"id": "t-del-1", "project_id": "p1", "state": "completed"})

    res = tasks.delete("t-del-1")
    assert res == {"deleted": True}
    assert not task_dir.exists()
    assert db.get("agent_tasks", "t-del-1") is None






