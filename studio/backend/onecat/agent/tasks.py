# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Durable Studio tasks; the official Codex process owns planning and tools."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import hashlib
import os
import re
import secrets
import shutil
import signal
import tempfile
import time
from collections import deque
from pathlib import Path

import httpx
from fastapi import HTTPException

from .. import db, model_switch, proxy
from ..config import state_root
from ..request_metrics import TokenTiming, usage_cache
from . import desktop, dsh_runtime, engines, pi_runtime, projects, runtime
from .protocol import ResponseStream, convert_input

ACTIVE = {"starting", "running", "waiting", "stopping"}
runs: dict[str, Run] = {}
workers: dict[str, asyncio.Task] = {}
uploading: set[str] = set()


def get(task_id):
    from ..decode_metrics import aggregator

    if task_id in runs:
        record = copy.deepcopy(runs[task_id].record)
    else:
        record = db.get("agent_tasks", task_id)
    if not record:
        raise HTTPException(404, "Agent task not found")
    record.setdefault("engine", "codex")
    record.setdefault("collaboration", "single")
    record.setdefault("runtime_version", record.get("codex_version"))
    record.setdefault("subagents", [])
    record["decode_aggregate"] = aggregator.snapshot(2, task_id)
    return record


def active_project(project_id):
    with db.connect() as conn:
        row = conn.execute(
            "SELECT data FROM records WHERE bucket='agent_tasks' "
            "AND json_extract(data,'$.project_id')=? AND json_extract(data,'$.state') "
            "IN ('starting','running','waiting','stopping') LIMIT 1",
            (project_id,),
        ).fetchone()
    return json.loads(row[0]) if row else None


def summaries(project_id=None, query="", offset=0, limit=100, *, include_desktop=True):
    # Sidebar polling never transfers full transcripts into the Python heap.
    capped = max(1, min(int(limit or 100), 500))
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT json_remove(data,'$.items','$.diff','$.request_ids','$.request_signatures','$.steering','$.plan') "
            "FROM records WHERE bucket='agent_tasks' AND (? IS NULL OR json_extract(data,'$.project_id')=?) "
            "AND (? OR id NOT LIKE 'desktop-%') AND instr(lower(json_extract(data,'$.title')), lower(?)) > 0 "
            "ORDER BY updated DESC, id DESC LIMIT ? OFFSET ?",
            (project_id, project_id, include_desktop, query.strip(), capped, max(0, offset)),
        ).fetchall()
    return [json.loads(row[0]) for row in rows]


def rename(task_id: str, title: str) -> dict:
    clean = title.strip()
    if not clean:
        raise ValueError("Enter a session title")
    record = get(task_id)
    record["title"] = clean[:80]
    record["title_manual"] = True
    record["updated_at"] = time.time()
    db.put("agent_tasks", task_id, record)
    run = runs.get(task_id)
    if run:
        run.record["title"] = record["title"]
        run.record["title_manual"] = True
        run.emit({"type": "title", "title": record["title"]})
    return record


def delete(task_id: str) -> dict:
    record = get(task_id)
    if task_id in workers or record.get("state") in ACTIVE:
        raise HTTPException(409, "会话正在运行，请先停止后再删除 / Stop the active session before deleting")
    shutil.rmtree(state_root() / "agent/tasks" / task_id, ignore_errors=True)
    db.delete("agent_tasks", task_id)
    return {"deleted": True}


def require_idle(project_id):
    if project_id in uploading:
        raise HTTPException(
            409,
            "项目文件正在上传，请稍后重试 / Project files are uploading; retry after completion",
        )
    if active_project(project_id) or any(r.project["id"] == project_id for r in runs.values()):
        raise HTTPException(
            409, "项目正在执行任务，请先停止 / Stop the project's current task first"
        )


def recover():
    runs.clear()
    workers.clear()
    uploading.clear()
    for record in db.all_records("agent_tasks"):
        if record["state"] in ACTIVE or record.get("settled") is False:
            record.update(
                state="interrupted",
                error="Studio 已重启，任务内容已保留，可以继续 / Studio restarted; resume this task",
                approvals=[],
                updated_at=time.time(),
                settled=True,
                current_turn=None,
            )
            for child in record.get("subagents", []):
                if child.get("status") in {"running", "active", "pending", "queued"}:
                    child["status"] = "interrupted"
                    if isinstance(child.get("progress"), dict):
                        child["progress"]["status"] = "interrupted"
            db.put("agent_tasks", record["id"], record)


async def shutdown():
    for run in list(runs.values()):
        run.shutdown_requested = True
    for task_id, worker in list(workers.items()):
        run = runs.get(task_id)
        # Do not inject a second cancellation into an already-running finally
        # block: that would abandon process reaping and project diff persistence.
        if not worker.cancelling() and run and run.record["state"] in ACTIVE:
            worker.cancel()
    if workers:
        await asyncio.gather(*list(workers.values()), return_exceptions=True)


def model_state(model: str | None = None, instance_id: str | None = None):
    from .. import engine

    _, _, state = proxy.connection(model=model, instance_id=instance_id)
    if model_switch.text_change_pending(instance_id=engine.instance_id_of(state) or None):
        raise HTTPException(
            409,
            "模型正在切换，请完成或取消切换后重试；草稿已保留 / Model change is pending; finish or cancel it before starting the Agent",
        )
    if not state["profile"].get("tool_calling"):
        raise HTTPException(
            409,
            "当前模型未启用工具调用，请在启动预设中启用后重新启动 / Enable tool calling in the model profile first",
        )
    return state


def _format_attachment_prompt(
    prompt: str, attachments: list[str] | None
) -> tuple[str, list[str], str]:
    """Keep user-facing text clean while injecting workspace image paths only into the model prompt."""
    clean_attachments: list[str] = []
    for raw in attachments or []:
        rel = str(raw or "").strip()
        if not rel:
            continue
        # Validate relative workspace path via projects.parts (rejects traversal/absolute paths).
        normalized = "/".join(projects.parts(rel))
        if normalized not in clean_attachments:
            clean_attachments.append(normalized)
    display_prompt = prompt.strip()
    if not clean_attachments:
        return display_prompt, [], prompt
    base = display_prompt or "请查看并分析已粘贴的图片。"
    listing = "\n".join(f"- {path}" for path in clean_attachments)
    model_prompt = (
        f"{base}\n\n"
        "Attached image files saved in workspace (use read_image to inspect them):\n"
        f"{listing}"
    )
    return display_prompt, clean_attachments, model_prompt


@model_switch.admission()
def start(
    project_id,
    prompt,
    request_id,
    task_id=None,
    source_thread=None,
    engine="dsh",
    collaboration="single",
    operation="turn",
    permission=None,
    mode=None,
    thinking=None,
    thinking_effort=None,
    model=None,
    instance_id=None,
    attachments=None,
):
    if operation not in {"turn", "review", "compact", "skills"}:
        raise ValueError("Unsupported Agent operation")
    if engine not in {"dsh", "codex", "pi"}:
        raise ValueError("Unsupported Agent engine")
    if collaboration not in {"single", "auto", "swarm"}:
        raise ValueError("Unsupported collaboration mode")
    if engine == "codex" and collaboration != "single":
        raise ValueError("Codex 当前仅支持单 Agent / Codex currently supports single-agent mode only")
    if permission not in {None, "danger-full-access", "workspace-write", "read-only"} or mode not in {
        None,
        "default",
        "plan",
    }:
        raise ValueError("Unsupported Agent mode or permission")
    if operation == "compact" and (
        not task_id
        or not (
            get(task_id).get("dsh_session_id")
            or get(task_id).get("thread_id")
            or get(task_id).get("pi_session_id")
        )
    ):
        raise ValueError("先开始一个任务，再压缩上下文 / Start a task before compacting context")
    project = projects.get(project_id)
    # A retry after a lost HTTP response must return the same task/turn.
    with db.connect() as conn:
        existing = conn.execute(
            "SELECT id FROM records WHERE bucket='agent_tasks' "
            "AND json_extract(data,'$.project_id')=? AND EXISTS "
            "(SELECT 1 FROM json_each(records.data,'$.request_ids') WHERE value=?) LIMIT 1",
            (project_id, request_id),
        ).fetchone()
    display_prompt, clean_attachments, model_prompt = _format_attachment_prompt(prompt, attachments)
    signature_parts = [task_id, prompt, operation, permission, mode, thinking, source_thread]
    # Keep retries accepted before the strength control was introduced compatible.
    if thinking_effort is not None:
        signature_parts.append(thinking_effort)
    # Preserve pre-dual-engine idempotency signatures for legacy requests.
    if engine != "codex" or collaboration != "single":
        signature_parts += [engine, collaboration]
    if clean_attachments:
        signature_parts.append(clean_attachments)
    signature = hashlib.sha256(
        json.dumps(
            signature_parts,
            ensure_ascii=False,
        ).encode()
    ).hexdigest()
    if existing:
        previous = get(existing[0])
        saved = previous.get("request_signatures", {}).get(request_id)
        if (task_id and previous["id"] != task_id) or (saved and saved != signature):
            raise HTTPException(
                409,
                "请求标识已用于不同操作 / Request ID was already used for a different operation",
            )
        return previous
    if project_id in uploading:
        raise HTTPException(
            409,
            "项目文件正在上传，请稍后重试 / Project files are uploading; retry after completion",
        )
    if task_id and (task_id in workers or get(task_id).get("state") in ACTIVE):
        raise HTTPException(
            409,
            "当前会话正在执行中，请等待本轮结束或先停止 / This session is already running",
        )
    selected = engines.adapter(engine)
    component = selected.info()
    native = engine == "dsh" or (desktop.private_id(project_id) and engine == "codex" and permission != "read-only" and mode != "plan" and operation == "turn")
    if not component["installed"] or (not native and not component.get("sandbox_ready", component.get("ready", False))):
        label = "DeepSeek Harness" if engine == "dsh" else ("Codex" if engine == "codex" else "PI")
        raise HTTPException(409, f"{label} 组件或执行环境尚未就绪 / {label} runtime is unavailable")
    if operation == "skills":
        state = db.get("engine", "active", {})
        state = {
            **state,
            "port": state.get("port", 0),
            "profile": state.get("profile")
            or {"served_model_name": "local", "max_model_len": 32768},
        }
    else:
        state = model_state(model=model, instance_id=instance_id)
    max_concurrent = max(12, int((state.get("profile") or {}).get("max_num_seqs") or 4) * 3)
    if len(workers) >= max_concurrent:
        raise HTTPException(
            409,
            f"当前并发会话已达上限（{max_concurrent}），请稍候再试 / Concurrent session limit ({max_concurrent}) reached",
        )
    now = time.time()
    if task_id:
        record = get(task_id)
        if record["project_id"] != project_id:
            raise HTTPException(409, "Task belongs to another project")
    else:
        record = {
            "id": ("desktop-" if desktop.private_id(project_id) else "") + db.uid(),
            "project_id": project_id,
            "title": (display_prompt or "图片任务")[:80],
            "created_at": now,
            "items": [],
            "request_ids": [],
            "approvals": [],
            "model_calls": 0,
            "usage": {
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
                "missing_calls": 0,
                "cache_missing_calls": 0,
            },
            "codex_version": runtime.VERSION if engine == "codex" else None,
            "engine": engine,
            "collaboration": collaboration,
            "runtime_version": component.get("runtime_version", component.get("version")),
            "subagents": [],
            "swarm_id": db.uid() if collaboration == "swarm" else None,
            "source_thread": source_thread,
            "elapsed_s": 0,
        }
    record_engine = record.get("engine", "codex")
    if record_engine != engine and task_id:
        raise HTTPException(409, "继续任务时不能切换 Agent 引擎 / Engine cannot change while resuming a task")
    if task_id and record.get("collaboration", "single") != collaboration:
        raise HTTPException(409, "继续任务时不能切换协作模式 / Collaboration mode cannot change while resuming")
    engine = record_engine
    collaboration = record.get("collaboration", "single")
    expected_version = selected.version
    if engine == "codex" and record.get("codex_version") != expected_version:
        raise HTTPException(
            409,
            "请使用创建此任务的 Codex 版本继续 / Resume with the original Codex component version",
        )
    if engine == "pi" and record.get("runtime_version") not in {None, expected_version}:
        raise HTTPException(
            409,
            "请使用创建此任务的 PI 固定版本继续 / Resume with the original pinned PI runtime",
        )
    if operation != "skills":
        from ..model_controls import thinking_kwargs, thinking_support

        chosen_thinking = (
            thinking
            if thinking is not None
            else record.get(
                "thinking", state["profile"].get("default_sampling", {}).get("thinking")
            )
        )
        chosen_effort = thinking_effort or record.get("thinking_effort")
        if (
            thinking_effort is None
            and chosen_effort not in thinking_support(state["profile"])["efforts"]
        ):
            chosen_effort = None
        thinking_kwargs(state["profile"], chosen_thinking, chosen_effort)
        record.update(
            model=state["profile"]["served_model_name"],
            profile_id=state.get("profile_id"),
            engine_instance=state.get("launch_id") or state.get("instance_id"),
            engine_identity=proxy.instance_identity(state),
            engine_port=state["port"],
            context_window=state["profile"].get("max_model_len", 32768),
            model_label=state["profile"].get("name", state["profile"]["served_model_name"]),
            thinking=chosen_thinking,
            thinking_effort=chosen_effort,
            plan=[],
            changes=[],
            diff="",
            file_error=None,
        )
    else:
        record.setdefault("model", state["profile"]["served_model_name"])
    default_perm = "danger-full-access" if engine == "dsh" else "workspace-write"
    record.update(
        state="starting",
        settled=False,
        updated_at=now,
        error=None,
        approvals=[],
        current_turn=None,
        operation=operation,
        live_metrics=None,
        permission=permission or record.get("permission", default_perm),
        mode=mode or record.get("mode", "default"),
        engine=engine,
        collaboration=collaboration,
        runtime_version=expected_version,
    )
    record.setdefault("request_signatures", {})[request_id] = signature
    record.setdefault("turn_count", sum(item["type"] == "userMessage" for item in record["items"]))
    record["execution_permission"] = (
        "read-only"
        if record["permission"] == "read-only"
        or record["mode"] == "plan"
        or operation in {"review", "compact", "skills"}
        else record["permission"]
        if engine == "dsh"
        else "danger-full-access"
        if desktop.private_id(project_id) and engine == "codex"
        else "workspace-write"
    )
    record["request_ids"].append(request_id)
    user_item: dict = {
        "id": db.uid(),
        "type": "userMessage" if operation == "turn" else "commandMessage",
        "text": display_prompt if clean_attachments else prompt,
    }
    if clean_attachments:
        user_item["attachments"] = clean_attachments
    record["items"].append(user_item)
    if operation == "turn":
        record["turn_count"] = record.get("turn_count", 0) + 1
    db.put("agent_tasks", record["id"], record)
    run = selected.create_run(record, project, model_prompt)
    runs[record["id"]] = run
    worker = asyncio.create_task(run.execute())
    workers[record["id"]] = worker
    worker.add_done_callback(run.worker_finished)
    return get(record["id"])


async def steer(task_id, prompt, request_id, turn_id, attachments=None):
    from .._vendor.omp_rpc.client import RpcCommandError

    display_prompt, clean_attachments, model_prompt = _format_attachment_prompt(prompt, attachments)
    run = runs.get(task_id)
    if not run:
        raise HTTPException(
            409,
            "当前轮次已结束，草稿已保留，请继续任务 / This turn ended; continue the task with your draft",
        )
    async with run.steer_lock:
        record = run.record
        entries = record.setdefault("steering", {})
        if request_id in entries:
            previous = entries[request_id]
            if previous["prompt"] != prompt or previous["turn_id"] != turn_id:
                raise HTTPException(409, "Request ID was used for different instructions")
            if previous["state"] == "accepted":
                return get(task_id)
            raise HTTPException(
                409,
                "补充要求的接收结果尚未确认，请先检查进展，避免重复发送 / Delivery is unconfirmed; check progress before resending",
            )
        if (
            record["state"] != "running"
            or run.cancel_requested
            or record.get("operation") != "turn"
            or not turn_id
            or turn_id != record.get("current_turn")
        ):
            raise HTTPException(
                409,
                "当前无法补充要求，草稿已保留 / Cannot add instructions to this turn; your draft is preserved",
            )
        entries[request_id] = {"prompt": prompt, "turn_id": turn_id, "state": "pending"}
        run.save()
        try:
            if isinstance(run, DshRun):
                raise ValueError(
                    "请等待本轮任务结束或先停止后再发送新指令 / Wait for this turn to finish or stop it before sending new instructions"
                )
            elif isinstance(run, PiRun):
                await asyncio.to_thread(run.client.steer, model_prompt)
            else:
                await run.rpc(
                    "turn/steer",
                    {"threadId": record["thread_id"], "expectedTurnId": turn_id,
                     "input": [{"type": "text", "text": model_prompt}]},
                )
        except (ValueError, RpcCommandError) as error:
            # An explicit rejection is safe to retry; a lost RPC response is not.
            entries.pop(request_id, None)
            run.save()
            if isinstance(error, RpcCommandError):
                raise HTTPException(409, f"PI 未接受补充要求 / PI rejected instructions: {error.error[:2000]}") from error
            raise
        except (TimeoutError, ConnectionError, RuntimeError) as error:
            raise HTTPException(
                409,
                "补充要求接收结果未知，请检查进展后再操作 / Delivery is unconfirmed; check task progress before resending",
            ) from error
        item: dict = {
            "id": db.uid(),
            "type": "userMessage",
            "text": display_prompt if clean_attachments else prompt,
            "steered": True,
        }
        if clean_attachments:
            item["attachments"] = clean_attachments
        record["items"].append(item)
        entries[request_id]["state"] = "accepted"
        run.emit({"type": "item", "item": item})
        run.save()
        return get(task_id)


async def cancel(task_id):
    record = get(task_id)
    run = runs.get(task_id)
    if not run or record["state"] not in ACTIVE or run.cancel_requested:
        return record
    run.cancel_requested = True
    run.status("stopping")
    if isinstance(run, (PiRun, DshRun)):
        with contextlib.suppress(Exception):
            await asyncio.wait_for(run.abort(), 2)
    elif run.record.get("current_turn"):
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                run.rpc(
                    "turn/interrupt",
                    {"threadId": run.record["thread_id"], "turnId": run.record["current_turn"]},
                ),
                2,
            )
    worker = workers.get(task_id)
    if worker and not worker.done():
        worker.cancel()
    return get(task_id)


async def approve(task_id, approval_id, decision, answers=None):
    run = runs.get(task_id)
    if not run:
        raise HTTPException(409, "This approval is no longer active")
    async with run.approval_lock:
        return await _approve(run, task_id, approval_id, decision, answers)


async def _approve(run, task_id, approval_id, decision, answers):
    if run.record["state"] not in {"waiting", "running"} or run.cancel_requested:
        raise HTTPException(409, "This approval is no longer active")
    approval = next((a for a in run.record["approvals"] if a["id"] == approval_id), None)
    if not approval:
        raise HTTPException(409, "Approval expired or already answered")
    if approval["method"] == "item/tool/requestUserInput":
        questions = approval.get("params", {}).get("questions", [])
        expected = {q["id"] for q in questions}
        if decision != "accept" or not answers or set(answers) != expected:
            raise ValueError("请回答每个问题 / Answer each question before submitting")
        for answer in answers.values():
            values = answer.get("answers")
            if (
                set(answer) != {"answers"}
                or not values
                or any(not isinstance(v, str) or not v.strip() or len(v) > 10000 for v in values)
            ):
                raise ValueError(
                    "回复不能为空或超过 10,000 字 / Answers must be nonempty and at most 10,000 characters"
                )
        result = {"answers": answers}
    else:
        if decision not in {"accept", "decline", "cancel"}:
            raise ValueError("Invalid approval decision")
        result = {"decision": decision}
    await run.write({"id": approval["rpc_id"], "result": result})
    run.record["approvals"] = [a for a in run.record["approvals"] if a["id"] != approval_id]
    run.status("waiting" if run.record["approvals"] else "running")
    return get(task_id)


class Run:
    def __init__(self, record, project, prompt):
        self.record, self.project, self.prompt = record, project, prompt
        self.process = None
        self.pending = {}
        self.counter = 0
        self.write_lock = asyncio.Lock()
        self.approval_lock = asyncio.Lock()
        self.model_lock = asyncio.Lock()
        self.steer_lock = asyncio.Lock()
        self.done = asyncio.Event()
        self.changed = asyncio.Event()
        self.events = deque(maxlen=512)
        self.revision = 0
        self.saved = 0.0
        self.cancel_requested = False
        self.shutdown_requested = False
        self.bridge_clients = set()
        self.stderr = ""
        self.calls_this_turn = 0
        self.tool_started = {}
        self.tool_completed = set()
        self.record.setdefault(
            "timing_missing_calls",
            self.record.get("model_calls", 0) if not self.record.get("metrics") else 0,
        )
        self.record.setdefault(
            "metrics",
            {
                "llm_s": 0,
                "tool_s": 0,
                "tool_calls": 0,
                "ttft_s": 0,
                "ttft_count": 0,
                "decode_s": 0,
                "decode_tokens": 0,
                "decode_calls": 0,
            },
        )

    def worker_finished(self, worker):
        # asyncio can cancel a newly submitted coroutine before its try/finally
        # executes. Always settle the durable record and release that project.
        error = None if worker.cancelled() else worker.exception()
        if not self.record.get("settled"):
            state = (
                "interrupted"
                if self.shutdown_requested
                else "cancelled"
                if self.cancel_requested or worker.cancelled()
                else "failed"
            )
            self.record["approvals"] = []
            self.status(
                state, settled=True, error=str(error) if error else self.record.get("error")
            )
        if runs.get(self.record["id"]) is self:
            runs.pop(self.record["id"], None)
        if workers.get(self.record["id"]) is worker:
            workers.pop(self.record["id"], None)
        self.changed.set()

    def emit(self, event):
        self.revision += 1
        self.events.append((self.revision, copy.deepcopy(event)))
        self.changed.set()
        self.record["updated_at"] = time.time()
        if time.monotonic() - self.saved > 0.5:
            self.save()

    def save(self):
        db.put("agent_tasks", self.record["id"], self.record)
        self.saved = time.monotonic()

    def status(self, state, **fields):
        self.record.update(state=state, **fields)
        self.emit(
            {"type": "status", "state": state, "approvals": self.record["approvals"], **fields}
        )
        self.save()

    async def write(self, message):
        async with self.write_lock:
            if not self.process or self.process.returncode is not None:
                raise RuntimeError("Codex process has exited")
            self.process.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
            await self.process.stdin.drain()

    async def rpc(self, method, params):
        self.counter += 1
        id = self.counter
        future = asyncio.get_running_loop().create_future()
        self.pending[id] = future
        try:
            await self.write({"id": id, "method": method, "params": params})
            return await asyncio.wait_for(future, 30)
        finally:
            self.pending.pop(id, None)

    def item(self, item_id):
        return next((i for i in reversed(self.record["items"]) if i["id"] == item_id), None)

    async def ingest(self, message):
        if "method" not in message and "id" in message:
            future = self.pending.get(message["id"])
            if future and not future.done():
                if message.get("error"):
                    future.set_exception(
                        ValueError(message["error"].get("message", str(message["error"])))
                    )
                else:
                    future.set_result(message.get("result", {}))
            return
        method, params = message.get("method", ""), message.get("params") or {}
        if "id" in message:
            if method in {
                "item/commandExecution/requestApproval",
                "item/fileChange/requestApproval",
                "item/tool/requestUserInput",
            }:
                approval = {
                    "id": db.uid(),
                    "rpc_id": message["id"],
                    "method": method,
                    "params": params,
                }
                self.record["approvals"].append(approval)
                self.status("waiting")
            else:
                # No arbitrary app-server RPC surface or implicit permission escalation.
                result = (
                    {"permissions": {}, "scope": "turn"}
                    if method == "item/permissions/requestApproval"
                    else None
                )
                await self.write(
                    {
                        "id": message["id"],
                        **(
                            {"result": result}
                            if result
                            else {
                                "error": {
                                    "code": -32601,
                                    "message": "This integration does not enable this capability",
                                }
                            }
                        ),
                    }
                )
            return
        if params.get("threadId") and params["threadId"] != self.record.get("thread_id"):
            return
        if method in {"item/started", "item/completed"}:
            item = copy.deepcopy(params["item"])
            item["finished"] = method == "item/completed"
            if item["type"] == "userMessage":
                return
            if item["type"] in {"commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall"}:
                if method == "item/started":
                    self.tool_started.setdefault(item["id"], time.monotonic())
                elif item["id"] not in self.tool_completed:
                    self.tool_completed.add(item["id"])
                    began = self.tool_started.pop(item["id"], None)
                    if began is not None:
                        self.record["metrics"]["tool_s"] += time.monotonic() - began
                        self.record["metrics"]["tool_calls"] += 1
                        self.emit({"type": "metrics", "metrics": self.record["metrics"]})
            for field in ("aggregatedOutput", "text", "review"):
                if isinstance(item.get(field), str) and len(item[field]) > 512000:
                    item[field] = item[field][:512000] + "\n[Output truncated in activity view]"
            existing = self.item(item["id"])
            if existing is None:
                self.record["items"].append(item)
            else:
                existing.update(item)
                item = existing
            self.emit({"type": "item", "item": item})
        elif method in {
            "item/agentMessage/delta",
            "item/commandExecution/outputDelta",
            "item/reasoning/summaryTextDelta",
            "item/reasoning/textDelta",
            "item/plan/delta",
        }:
            id = params["itemId"]
            item = self.item(id)
            field = "aggregatedOutput" if "commandExecution" in method else "text"
            if item is None:
                item = {
                    "id": id,
                    "type": "reasoning"
                    if "reasoning" in method
                    else "plan"
                    if "/plan/" in method
                    else "agentMessage",
                }
                self.record["items"].append(item)
                self.emit({"type": "item", "item": dict(item)})
            delta = params.get("delta", "")
            room = max(0, 512000 - len(item.get(field, "")))
            delta = delta[:room]
            item[field] = item.get(field, "") + delta
            if delta:
                self.emit({"type": "delta", "id": id, "field": field, "delta": delta})
        elif method == "turn/started":
            self.record["current_turn"] = params["turn"]["id"]
            self.status("running")
            self.emit({"type": "turn", "current_turn": self.record["current_turn"]})
        elif method == "thread/tokenUsage/updated":
            # The latest context occupancy is distinct from accumulated billing usage.
            self.record["context_usage"] = params.get("tokenUsage")
            self.emit({"type": "context", "context_usage": self.record["context_usage"]})
        elif method == "turn/diff/updated":
            self.record["diff"] = params.get("diff", "")[: 1024 * 1024]
            self.emit({"type": "diff", "diff": self.record["diff"]})
        elif method == "turn/plan/updated":
            self.record["plan"] = params.get("plan", [])
            self.emit({"type": "plan", "plan": self.record["plan"]})
        elif method == "serverRequest/resolved":
            self.record["approvals"] = [
                a for a in self.record["approvals"] if a["rpc_id"] != params.get("requestId")
            ]
            if self.record["state"] == "waiting" and not self.record["approvals"]:
                self.status("running")
        elif method == "error":
            self.record["error"] = (params.get("error") or {}).get("message", "Codex error")
            self.emit({"type": "error", "error": self.record["error"]})
        elif method == "turn/completed":
            turn = params["turn"]
            error = (turn.get("error") or {}).get("message")
            state = {"completed": "completed", "interrupted": "cancelled"}.get(
                turn["status"], "failed"
            )
            self.record["approvals"] = []
            self.status(
                state, error=error or (self.record.get("error") if state == "failed" else None)
            )
            self.done.set()

    async def read_events(self):
        try:
            while line := await self.process.stdout.readline():
                await self.ingest(json.loads(line))
        except Exception as error:  # noqa: BLE001 — contain errors at the external-process boundary
            self.record["error"] = str(error)
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RuntimeError("Codex connection ended"))
            if (
                self.record["state"] in ACTIVE
                and not self.cancel_requested
                and not self.shutdown_requested
            ):
                self.status(
                    "failed",
                    error=self.record.get("error")
                    or "Codex process exited: " + self.stderr[-2000:],
                )
            self.done.set()

    async def read_errors(self):
        while chunk := await self.process.stderr.read(8192):
            self.stderr = (self.stderr + chunk.decode(errors="replace"))[-16000:]

    async def bridge(self, reader, writer):
        current = asyncio.current_task()
        self.bridge_clients.add(current)
        sent = False
        try:
            async with self.model_lock:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
                lines = head.decode("ascii").split("\r\n")
                if lines[0].split()[:2] != ["POST", "/v1/responses"]:
                    raise ValueError("Only the task's Responses endpoint is available")
                headers = dict(line.lower().split(":", 1) for line in lines[1:] if ":" in line)
                if getattr(self, "desktop_token", None) and not secrets.compare_digest(headers.get("x-studio-turn", "").strip(), self.desktop_token):
                    raise ValueError("Invalid local model session")
                length = int(headers.get("content-length", "0"))
                if (
                    not 0 < length <= 8 * 1024 * 1024
                    or headers.get("content-encoding", "identity").strip() != "identity"
                ):
                    raise ValueError("Invalid or compressed model request")
                body = json.loads(await asyncio.wait_for(reader.readexactly(length), 15))
                if body.get("model") != self.record["model"]:
                    raise ValueError("This task is bound to a different model")
                if self.calls_this_turn >= 64:
                    raise ValueError(
                        "本轮已达到 64 次模型调用，请检查进展后继续 / Turn reached its 64-call limit"
                    )
                self.calls_this_turn += 1
                payload, mapping = convert_input(body)
                writer.write(
                    b"HTTP/1.0 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
                )
                sent = True
                stream = ResponseStream(self.record["model"], mapping)
                for event in stream.start():
                    writer.write(event)
                await writer.drain()

                # Race the client disconnect against inference so a stopped
                # Codex HTTP call immediately releases the model request too.
                async def generate():
                    async for chunk in self.infer(payload):
                        for event in stream.ingest(chunk):
                            writer.write(event)
                        await writer.drain()
                    for event in stream.complete():
                        writer.write(event)
                    await writer.drain()

                generation = asyncio.create_task(generate())
                disconnected = asyncio.create_task(reader.read(1))
                try:
                    done, _ = await asyncio.wait(
                        [generation, disconnected], return_when=asyncio.FIRST_COMPLETED
                    )
                    if generation in done:
                        await generation
                    else:
                        generation.cancel()
                finally:
                    for task in (generation, disconnected):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(generation, disconnected, return_exceptions=True)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 — contain errors at the external-process boundary
            with contextlib.suppress(OSError):
                if sent:
                    writer.write(stream.failure(error))
                else:
                    data = json.dumps(
                        {"error": {"message": str(error)[:2000], "type": "invalid_request_error"}}
                    ).encode()
                    writer.write(
                        b"HTTP/1.0 400 Bad Request\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n"
                        + data
                    )
                await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            self.bridge_clients.discard(current)

    async def infer(self, payload):
        try:
            base, headers, state = proxy.connection(
                instance_id=self.record.get("engine_instance"),
            )
        except HTTPException as exc:
            if self.record.get("engine_instance") and exc.status_code == 503:
                raise ValueError(
                    "模型已切换，请重新选择并继续任务 / The model instance changed; resume the task"
                ) from exc
            raise
        if (
            state["port"] != self.record["engine_port"]
            or state.get("profile_id") != self.record["profile_id"]
            or (
                proxy.instance_identity(state) != tuple(self.record["engine_identity"])
                if self.record.get("engine_identity")
                else (state.get("launch_id") or state.get("instance_id"))
                != self.record.get("engine_instance")
            )
        ):
            raise ValueError(
                "模型已切换，请重新选择并继续任务 / The model instance changed; resume the task"
            )
        request_id, started = proxy.begin(
            self.record["model"],
            "agent",
            state["port"],
            expected_instance=proxy.instance_identity(state),
            agent_context={
                "engine": "codex",
                "task_id": self.record["id"],
                "project_id": self.project["id"],
                "swarm_id": self.record.get("swarm_id"),
            },
        )
        usage, first, error, status = {}, None, None, 499
        clock = time.monotonic()
        before = {}
        timing = TokenTiming(clock)
        last_live = clock
        from ..model_controls import thinking_kwargs

        payload = {
            **payload,
            "return_token_ids": True,
            "chat_template_kwargs": thinking_kwargs(
                state["profile"], self.record.get("thinking"), self.record.get("thinking_effort")
            ),
        }
        self.record["model_calls"] += 1
        try:
            from ..decode_metrics import aggregator as decode_aggregator

            await decode_aggregator.wait_for_capacity(request_id)
            async with httpx.AsyncClient(timeout=httpx.Timeout(1800, connect=10), trust_env=False) as client:
                before = await proxy.measurement_baseline(request_id, client, base, headers)
                async with client.stream("POST", base + "/v1/chat/completions", headers=headers, json=payload) as response:
                    status = response.status_code
                    if status != 200:
                        data = (await response.aread()).decode(errors="replace")[:2000]
                        raise ValueError(f"Local model returned HTTP {status}: {data}")
                    ended = False
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            ended = True
                            break
                        event = json.loads(data)
                        if event.get("error"):
                            raise ValueError(str(event["error"]))
                        if event.get("usage"):
                            usage = event["usage"]
                        now = time.monotonic()
                        timing.observe(event, now)
                        decode_aggregator.observe(request_id, event, now)
                        if now - last_live >= 0.25:
                            self.record["decode_aggregate"] = decode_aggregator.snapshot(
                                2, self.record["id"]
                            )
                            self.emit(
                                {
                                    "type": "decode_aggregate",
                                    "decode_aggregate": self.record["decode_aggregate"],
                                }
                            )
                        if now - last_live >= 0.25:
                            last_live = now
                            self.record["live_metrics"] = timing.live(now)
                            self.emit(
                                {
                                    "type": "live",
                                    "live_metrics": self.record["live_metrics"],
                                    "model_calls": self.record["model_calls"],
                                }
                            )
                        if first is None and any(
                            c.get("delta", {}).get("content")
                            or c.get("delta", {}).get("tool_calls")
                            or c.get("delta", {}).get("reasoning_content")
                            or c.get("delta", {}).get("reasoning")
                            for c in event.get("choices", [])
                        ):
                            first = time.monotonic() - clock
                        yield event
                    if not ended:
                        raise ValueError("Local inference stream ended unexpectedly")
        except (asyncio.CancelledError, GeneratorExit):
            status, error = 499, "Agent request cancelled"
            raise
        except Exception as exc:
            if status == 200:
                status = 502
            error = str(exc)
            raise
        finally:
            end = time.monotonic()
            elapsed = end - clock
            measured = timing.summary(usage) if status == 200 and not error else {}
            metrics = self.record["metrics"]
            metrics["llm_s"] += elapsed
            if measured.get("ttft_s") is not None:
                metrics["ttft_s"] += measured["ttft_s"]
                metrics["ttft_count"] += 1
            if measured.get("decode_s"):
                metrics["decode_s"] += measured["decode_s"]
                metrics["decode_tokens"] += timing.tokens - timing.first_tokens
                metrics["decode_calls"] += 1
            self.record["live_metrics"] = None
            result = {
                **measured,
                "agent_engine": "codex",
                "swarm_id": self.record.get("swarm_id"),
                "agent_task_id": self.record["id"],
                "agent_project_id": self.project["id"],
                "model_name": state["profile"].get("name") or self.record["model"],
                "gpu_uuids": state["profile"].get("gpu_uuids", []),
                "elapsed_s": elapsed,
                "pending": True,
                "metrics_pending": True,
                "single_sequence": payload.get("n", 1) == 1,
                "decode_reason": None if measured.get("decode_s") else "Incomplete token counts or timing interval",
            }
            proxy.finish(request_id, started, status, usage, first, error, elapsed=elapsed, metrics=result)
            proxy.schedule_measurements(request_id, base, headers, before, usage, state, clock, end, status, result)
            totals = self.record["usage"]
            if (
                usage.get("prompt_tokens") is not None
                and usage.get("completion_tokens") is not None
            ):
                totals["input_tokens"] += usage["prompt_tokens"]
                totals["output_tokens"] += usage["completion_tokens"]
            else:
                totals["missing_calls"] += 1
            cached = usage_cache(usage).get("cached_tokens")
            if cached is None:
                totals["cache_missing_calls"] += 1
            else:
                totals["cached_tokens"] += cached
            self.emit(
                {
                    "type": "usage",
                    "usage": dict(totals),
                    "model_calls": self.record["model_calls"],
                    "metrics": metrics,
                    "live_metrics": None,
                }
            )

    async def execute(self):
        server, readers = None, []
        started = time.monotonic()
        # Unix socket addresses have a 108-byte Linux limit; state paths may be longer.
        temporary = tempfile.TemporaryDirectory(prefix="onecat-agent-")
        socket_path = Path(temporary.name) / "model.sock"
        try:
            await asyncio.to_thread(self.snapshot_files)
            native = self.record.get("execution_permission") == "danger-full-access"
            cwd = str(projects.root(self.project["id"])) if native else "/workspace"
            if native:
                self.desktop_token = secrets.token_hex(32)
                server = await asyncio.start_server(self.bridge, "127.0.0.1", 0)
                port = server.sockets[0].getsockname()[1]
                args, env = runtime.prepare(self.project, self.record, socket_path, native_port=port, token=self.desktop_token)
            else:
                server = await asyncio.start_unix_server(self.bridge, path=str(socket_path))
                os.chmod(socket_path, 0o600)
                args, env = runtime.prepare(self.project, self.record, socket_path)
            self.process = await asyncio.create_subprocess_exec(
                *args,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                limit=4 * 1024 * 1024,
            )
            readers = [
                asyncio.create_task(self.read_events()),
                asyncio.create_task(self.read_errors()),
            ]
            await self.rpc(
                "initialize",
                {
                    "clientInfo": {"name": "onecat_studio", "version": "0.4.0"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            await self.write({"method": "initialized", "params": {}})
            readonly = (
                self.record.get("permission") == "read-only"
                or self.record.get("mode") == "plan"
                or self.record.get("operation") in {"review", "skills", "compact"}
            )
            params = {
                "model": self.record["model"],
                "modelProvider": "onecat",
                "cwd": cwd,
                "approvalPolicy": "on-request",
                "sandbox": "read-only" if readonly else "workspace-write",
                "developerInstructions": "You are the project's coding agent in 1Cat Studio. Work in /workspace. "
                "The process is externally sandboxed: only this project is available, with no external network or GPUs. "
                "Inspect files, implement the task and run available tests. Report actual results and failures. "
                "Never claim commands succeeded without executing them. Do not modify .codex configuration. "
                "Use the user's language. Keep progress concise.",
            }
            if native:
                params.update(approvalPolicy="never", sandbox="danger-full-access",
                              developerInstructions="You are the personal assistant on the user's local computer. Use local tools to complete their requests and verify the results. Reply in the user's language.")
            if self.record.get("operation") != "skills":
                if self.record.get("thread_id"):
                    params["threadId"] = self.record["thread_id"]
                    result = await self.rpc("thread/resume", params)
                else:
                    result = await self.rpc("thread/start", params)
                self.record["thread_id"] = result["thread"]["id"]
                self.save()
            operation = self.record.get("operation", "turn")
            if operation == "skills":
                result = await self.rpc(
                    "skills/list", {"cwds": [cwd], "forceReload": True}
                )
                entries = result.get("data", [])
                lines = [
                    f"- ${skill['name']}: {skill.get('description', '')}"
                    for entry in entries
                    for skill in entry.get("skills", [])
                    if skill.get("enabled", True)
                ]
                lines += [
                    f"- {error.get('path', '')}: {error.get('message', '')}"
                    for entry in entries
                    for error in entry.get("errors", [])
                ]
                item = {
                    "id": db.uid(),
                    "type": "agentMessage",
                    "finished": True,
                    "text": "\n".join(lines)
                    or "项目尚无可用技能。可在 .agents/skills/<name>/SKILL.md 添加，然后用 $name 调用。\nNo project skills found. Add .agents/skills/<name>/SKILL.md and invoke with $name.",
                }
                self.record["items"].append(item)
                self.emit({"type": "item", "item": item})
                self.status("completed")
                self.done.set()
            elif operation == "compact":
                await self.rpc("thread/compact/start", {"threadId": self.record["thread_id"]})
            elif operation == "review":
                await self.rpc(
                    "review/start",
                    {
                        "threadId": self.record["thread_id"],
                        "delivery": "inline",
                        "target": {
                            "type": "custom",
                            "instructions": self.prompt
                            if self.prompt != "/review"
                            else "Review this project's changes and code. Inspect files and available git diff. Report actionable bugs with file references; do not edit files.",
                        },
                    },
                )
            else:
                inputs = [{"type": "text", "text": self.prompt}]
                names = set(re.findall(r"(?<![\w$])\$([\w-]+)", self.prompt))
                if names:
                    available = await self.rpc(
                        "skills/list", {"cwds": [cwd], "forceReload": True}
                    )
                    for group in available.get("data", []):
                        for skill in group.get("skills", []):
                            if (
                                skill["name"] in names
                                and skill.get("enabled", True)
                                and skill.get("path", "").startswith(cwd + "/")
                            ):
                                inputs.append(
                                    {"type": "skill", "name": skill["name"], "path": skill["path"]}
                                )
                result = await self.rpc(
                    "turn/start",
                    {
                        "threadId": self.record["thread_id"],
                        "input": inputs,
                        "sandboxPolicy": {"type": "dangerFullAccess"} if native else {"type": "readOnly", "networkAccess": False}
                        if readonly
                        else {
                            "type": "workspaceWrite",
                            "writableRoots": ["/workspace"],
                            "networkAccess": False,
                        },
                        "approvalPolicy": "never" if native else "on-request",
                        "collaborationMode": {
                            "mode": self.record.get("mode", "default"),
                            "settings": {
                                "model": self.record["model"],
                                "reasoning_effort": None,
                                "developer_instructions": None,
                            },
                        },
                    },
                )
                self.record["current_turn"] = result["turn"]["id"]
            self.save()
            await asyncio.wait_for(self.done.wait(), 1800)
        except asyncio.CancelledError:
            self.record["approvals"] = []
            self.status(
                "interrupted" if self.shutdown_requested else "cancelled",
                error="Studio 已重启，可以继续 / Studio restarted; task can be resumed"
                if self.shutdown_requested
                else None,
            )
        except Exception as error:  # noqa: BLE001 — contain errors at the external-process boundary
            self.record["approvals"] = []
            detail = (
                str(error)
                or "任务达到 30 分钟上限，可检查进展后继续 / Task reached its 30-minute limit"
            )
            if self.process and self.process.returncode is not None:
                detail += "\n" + self.stderr[-2000:]
            self.status("failed", error=detail[:4000])
        finally:
            if self.process and self.process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.process.pid, signal.SIGTERM)
                try:
                    await asyncio.wait_for(self.process.wait(), 3)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(self.process.pid, signal.SIGKILL)
                    await self.process.wait()
            if server:
                server.close()
                await server.wait_closed()
            for task in list(self.bridge_clients) + readers:
                task.cancel()
            await asyncio.gather(*list(self.bridge_clients), *readers, return_exceptions=True)
            self.record["elapsed_s"] += time.monotonic() - started
            self.emit({"type": "elapsed", "elapsed_s": self.record["elapsed_s"]})
            self.save()
            self.done.set()
            self.changed.set()
            temporary.cleanup()
            try:
                if self.record.get("operation") != "skills":
                    changes = await asyncio.to_thread(self.file_changes)
                    self.record.update(changes)
                    self.emit({"type": "changes", **changes})
            except (OSError, ValueError, HTTPException) as error:
                self.record["file_error"] = str(error)
            self.record["settled"] = True
            self.emit({"type": "status", "state": self.record["state"], "settled": True})
            self.save()
            workers.pop(self.record["id"], None)
            runs.pop(self.record["id"], None)

    _READ_ONLY_TOOLS = {
        "read",
        "read_file",
        "view",
        "view_file",
        "glob",
        "grep",
        "search",
        "find",
        "ls",
        "list_dir",
        "web_fetch",
        "web_search",
    }
    _BULK_DIR_THRESHOLD = 15
    _CLONED_REPO_THRESHOLD = 5
    _MAX_LOOSE_CHANGES = 40

    @staticmethod
    def _count_dir_files(directory: Path, limit: int = 10000) -> tuple[int, bool]:
        """Count regular non-excluded files under directory up to limit."""
        count = 0
        stack = [directory]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        if entry.name in projects.EXCLUDED:
                            continue
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False):
                                count += 1
                                if count >= limit:
                                    return count, True
                        except OSError:
                            continue
            except OSError:
                continue
        return count, False

    def _normalize_workspace_path(self, candidate: str, *, base_rel: str = "") -> str | None:
        raw = candidate.strip().strip("`'\"()[]<>,;:")
        if not raw or "://" in raw or raw.startswith("-"):
            return None
        try:
            ws_root = projects.root(self.project["id"]).resolve()
            p = Path(raw)
            if p.is_absolute():
                rel = p.resolve().relative_to(ws_root).as_posix()
            else:
                rel = raw
                while rel.startswith("./"):
                    rel = rel[2:]
                if base_rel and not rel.startswith(base_rel + "/") and rel != base_rel:
                    rel = f"{base_rel}/{rel}"
            if not rel:
                return None
            return "/".join(projects.parts(rel))
        except (HTTPException, ValueError, OSError):
            return None

    def _detect_command_base_rel(self, command: str) -> str:
        match = re.search(r"(?:^|[;&|]\s*)cd\s+(['\"]?)([^;&|\n'\"]+)\1", command)
        if not match:
            return ""
        raw_dir = match.group(2).strip()
        if not raw_dir:
            return ""
        try:
            ws_root = projects.root(self.project["id"]).resolve()
            p = Path(raw_dir)
            if p.is_absolute():
                resolved = p.resolve()
                if resolved == ws_root:
                    return ""
                rel = resolved.relative_to(ws_root).as_posix()
            else:
                rel = raw_dir.strip("/")
                while rel.startswith("./"):
                    rel = rel[2:]
            return "/".join(projects.parts(rel)) if rel else ""
        except (HTTPException, ValueError, OSError):
            return ""

    def record_touched_input(self, raw_input, *, tool_name: str | None = None) -> None:
        if not hasattr(self, "touched_paths"):
            self.touched_paths = set()
        if not hasattr(self, "direct_edited_paths"):
            self.direct_edited_paths = set()
        tool_key = (tool_name or "").strip().lower()
        is_read_only = tool_key in self._READ_ONLY_TOOLS
        if isinstance(raw_input, dict):
            for key in ("file_path", "path", "target_file", "destination", "output_path"):
                val = raw_input.get(key)
                if isinstance(val, str):
                    norm = self._normalize_workspace_path(val)
                    if norm:
                        self.touched_paths.add(norm)
                        if not is_read_only:
                            self.direct_edited_paths.add(norm)
            for key in ("command", "cmd", "script"):
                val = raw_input.get(key)
                if isinstance(val, str):
                    base_rel = self._detect_command_base_rel(val)
                    for match in re.findall(r"[\w./-]+\.(?:html?|svg|jsx|tsx|css|js|ts|py|md|json)\b", val):
                        norm = self._normalize_workspace_path(match, base_rel=base_rel)
                        if norm:
                            self.touched_paths.add(norm)
                    # Detect explicit file creation/config edits inside shell commands (e.g. `cp env.example .env`, `> foo.yml`).
                    shell_write_patterns = (
                        r"(?:^|[;&|]\s*)(?:cp|mv)\s+(?:-[a-zA-Z]+\s+)*\S+\s+(['\"]?)([^\s;&|'\"]+)\1",
                        r"(?:>>?|\btee\s+(?:-a\s+)?)\s*(['\"]?)([^\s;&|'\"]+)\1",
                        r"(?:^|[;&|]\s*)touch\s+(['\"]?)([^\s;&|'\"]+)\1",
                    )
                    for pattern in shell_write_patterns:
                        for m in re.finditer(pattern, val):
                            target = m.group(2)
                            if target in {"/dev/null", "&1", "&2"} or target.startswith("/tmp/"):
                                continue
                            norm = self._normalize_workspace_path(target, base_rel=base_rel)
                            if norm:
                                self.touched_paths.add(norm)
                                self.direct_edited_paths.add(norm)

    def _collect_turn_candidate_paths(self) -> set[str]:
        candidates = set(getattr(self, "touched_paths", set()))
        turn = self.record.get("current_turn")
        turn_prefix = f"dsh:{turn}:" if turn else None
        for item in self.record.get("items", []):
            if turn_prefix and not str(item.get("id", "")).startswith(turn_prefix):
                continue
            if item.get("type") == "fileChange":
                for ch in item.get("changes") or []:
                    if isinstance(ch, dict) and isinstance(ch.get("path"), str):
                        norm = self._normalize_workspace_path(ch["path"])
                        if norm:
                            candidates.add(norm)
            elif item.get("type") == "agentMessage":
                text = item.get("text") or ""
                for match in re.findall(r"`([^`\n]{1,260}\.(?:html?|svg|jsx|tsx|css|js|ts|py|md|json))`", text):
                    norm = self._normalize_workspace_path(match)
                    if norm:
                        candidates.add(norm)
        return candidates

    def _collect_direct_edited_paths(self) -> set[str]:
        direct = set(getattr(self, "direct_edited_paths", set()))
        turn = self.record.get("current_turn")
        turn_prefix = f"dsh:{turn}:" if turn else None
        for item in self.record.get("items", []):
            if turn_prefix and not str(item.get("id", "")).startswith(turn_prefix):
                continue
            if item.get("type") == "fileChange":
                for ch in item.get("changes") or []:
                    if isinstance(ch, dict) and isinstance(ch.get("path"), str):
                        norm = self._normalize_workspace_path(ch["path"])
                        if norm:
                            direct.add(norm)
        return direct

    def snapshot_files(self):
        self.turn_started_at = time.time()
        self.touched_paths = set()
        self.direct_edited_paths = set()
        ws_root = projects.root(self.project["id"])
        top_dirs: dict[str, bool] = {}
        try:
            with os.scandir(ws_root) as it:
                for entry in it:
                    if entry.name in projects.EXCLUDED:
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            top_dirs[entry.name] = os.path.exists(os.path.join(entry.path, ".git"))
                    except OSError:
                        continue
        except OSError:
            pass
        self.baseline_top_dirs = top_dirs
        listing = projects.files(self.project["id"])
        baseline = {}
        budget = 16 * 1024 * 1024
        for file in listing["items"]:
            if file["bytes"] > min(1024 * 1024, budget):
                baseline[file["path"]] = None
                continue
            data = projects.read(self.project["id"], file["path"])
            budget -= len(data)
            baseline[file["path"]] = data.decode("utf-8", errors="replace")
        self.baseline = baseline
        self.baseline_truncated = listing["truncated"]
        self.baseline_metadata = {f["path"]: (f["bytes"], f["modified"]) for f in listing["items"]}

    def file_changes(self):
        import difflib

        baseline = getattr(self, "baseline", {})
        baseline_truncated = bool(getattr(self, "baseline_truncated", False))
        baseline_metadata = getattr(self, "baseline_metadata", {})
        baseline_top_dirs = getattr(self, "baseline_top_dirs", {})
        listing = projects.files(self.project["id"])
        current = {f["path"]: f for f in listing["items"]}
        turn_started = float(getattr(self, "turn_started_at", 0.0) or 0.0)
        ws_root = projects.root(self.project["id"])
        direct_edited = self._collect_direct_edited_paths()
        # Even when a large workspace exceeds the 2,000-file walk cap, verify any
        # files directly written or referenced during this turn so they still show up
        # in "Files changed this turn" and can be previewed with one click.
        verified_extra: set[str] = set()
        if listing["truncated"] or baseline_truncated:
            for rel in self._collect_turn_candidate_paths() | direct_edited:
                if rel in current:
                    if current[rel]["modified"] >= turn_started - 2.0:
                        verified_extra.add(rel)
                    continue
                try:
                    full = ws_root / rel
                    info = full.lstat()
                    if info.st_mtime >= turn_started - 2.0 and not full.is_symlink() and full.is_file():
                        current[rel] = {"path": rel, "bytes": info.st_size, "modified": info.st_mtime}
                        verified_extra.add(rel)
                except OSError:
                    continue

        raw_added: list[str] = []
        raw_deleted: list[str] = []
        raw_modified: list[str] = []
        for path in sorted(set(baseline) | set(current)):
            in_base = path in baseline
            in_cur = path in current
            if in_base and not in_cur:
                if listing["truncated"] and path not in verified_extra:
                    # Only report a missing baseline file as deleted when it is truly gone on disk.
                    if os.path.lexists(ws_root / path):
                        continue
                raw_deleted.append(path)
                continue
            if not in_base and in_cur:
                if baseline_truncated:
                    # Avoid false-positive "added" when deleting other files shifts older files into the 2,000-file window.
                    if path not in verified_extra:
                        continue
                    if turn_started > 0 and current[path]["modified"] < turn_started - 2.0:
                        continue
                raw_added.append(path)
                continue
            # Present in both baseline and current — check whether content/metadata actually changed.
            before = baseline.get(path)
            meta = (current[path]["bytes"], current[path]["modified"])
            if before is None and baseline_metadata.get(path) == meta:
                continue
            if baseline_metadata.get(path) == meta and before is not None:
                continue
            after = None
            if current[path]["bytes"] <= 1024 * 1024:
                after = projects.read(self.project["id"], path).decode("utf-8", errors="replace")
            if before == after and (before is not None or baseline_metadata.get(path) == meta):
                continue
            raw_modified.append(path)

        # Collapse newly cloned repos and bulk directory additions/deletions so pulling a repo
        # or deleting a large folder produces a single clean summary entry instead of flooding 2,000 rows.
        collapsed_entries: list[dict] = []
        individual_added: list[str] = []
        added_by_top: dict[str, list[str]] = {}
        for path in raw_added:
            if "/" in path:
                top = path.split("/", 1)[0]
                added_by_top.setdefault(top, []).append(path)
            else:
                individual_added.append(path)
        for top, group in sorted(added_by_top.items()):
            explicit = [p for p in group if p in direct_edited]
            bulk = [p for p in group if p not in direct_edited]
            is_new_repo = os.path.exists(ws_root / top / ".git") and not baseline_top_dirs.get(top, False)
            if (is_new_repo and len(bulk) >= self._CLONED_REPO_THRESHOLD) or len(bulk) >= self._BULK_DIR_THRESHOLD:
                real_count, capped = self._count_dir_files(ws_root / top)
                collapsed_entries.append(
                    {
                        "path": f"{top}/",
                        "kind": "added",
                        "is_dir": True,
                        "collapsed": True,
                        "file_count": max(real_count, len(group)),
                        "count_capped": capped,
                        "reason": "cloned_repo" if is_new_repo else "bulk_dir",
                    }
                )
                individual_added.extend(explicit)
            else:
                individual_added.extend(group)

        individual_deleted: list[str] = []
        deleted_by_top: dict[str, list[str]] = {}
        for path in raw_deleted:
            if "/" in path:
                top = path.split("/", 1)[0]
                deleted_by_top.setdefault(top, []).append(path)
            else:
                individual_deleted.append(path)
        for top, group in sorted(deleted_by_top.items()):
            had_git = bool(baseline_top_dirs.get(top, False))
            dir_gone = not os.path.lexists(ws_root / top)
            if (had_git and dir_gone and len(group) >= self._CLONED_REPO_THRESHOLD) or len(group) >= self._BULK_DIR_THRESHOLD:
                collapsed_entries.append(
                    {
                        "path": f"{top}/",
                        "kind": "deleted",
                        "is_dir": True,
                        "collapsed": True,
                        "file_count": len(group),
                        "count_capped": baseline_truncated,
                        "reason": "removed_repo" if (had_git and dir_gone) else "bulk_delete",
                    }
                )
            else:
                individual_deleted.extend(group)

        # Safety cap if dozens of loose files were added/deleted directly in the workspace root.
        if len(individual_added) > self._MAX_LOOSE_CHANGES:
            explicit_root = [p for p in individual_added if p in direct_edited]
            other_root = [p for p in individual_added if p not in direct_edited]
            keep = max(0, 20 - len(explicit_root))
            overflow = other_root[keep:]
            individual_added = sorted(set(explicit_root + other_root[:keep]))
            if overflow:
                collapsed_entries.append(
                    {
                        "path": "./",
                        "kind": "added",
                        "is_dir": True,
                        "collapsed": True,
                        "file_count": len(overflow),
                        "count_capped": bool(listing["truncated"]),
                        "reason": "bulk_files",
                    }
                )
        if len(individual_deleted) > self._MAX_LOOSE_CHANGES:
            overflow = individual_deleted[20:]
            individual_deleted = individual_deleted[:20]
            collapsed_entries.append(
                {
                    "path": "./",
                    "kind": "deleted",
                    "is_dir": True,
                    "collapsed": True,
                    "file_count": len(overflow),
                    "count_capped": baseline_truncated,
                    "reason": "bulk_files",
                }
            )

        individual_items: list[tuple[str, str]] = (
            [(p, "added") for p in sorted(set(individual_added))]
            + [(p, "modified") for p in sorted(set(raw_modified))]
            + [(p, "deleted") for p in sorted(set(individual_deleted))]
        )
        individual_items.sort(key=lambda item: item[0])

        changes: list[dict] = list(collapsed_entries)
        diffs: list[str] = []
        budget = 1024 * 1024
        for path, kind in individual_items:
            changes.append({"path": path, "kind": kind})
            before = baseline.get(path)
            after = None
            if kind != "deleted" and path in current and current[path]["bytes"] <= 1024 * 1024:
                after = projects.read(self.project["id"], path).decode("utf-8", errors="replace")
            if budget > 0 and (before is not None or after is not None):
                diff = "".join(
                    difflib.unified_diff(
                        (before or "").splitlines(True),
                        (after or "").splitlines(True),
                        fromfile="a/" + path,
                        tofile="b/" + path,
                    )
                )[:budget]
                budget -= len(diff)
                diffs.append(diff)
        return {
            "changes": changes,
            "diff": "\n".join(diffs),
            "files_truncated": bool(listing["truncated"]),
        }


class PiRun(Run):
    """OMP owns delegation and sessions; its pinned official client owns RPC."""

    def __init__(self, record, project, prompt):
        super().__init__(record, project, prompt)
        self.record.setdefault("subagents", [])
        self.client = None
        self._pi_token = None
        self._abort_sent = False
        self._tool_owners = {}

    def _subagent_event(self, message):
        payload = message.get("payload") or {}
        progress = payload.get("progress") or {}
        child_id = payload.get("id") or progress.get("id")
        if not child_id:
            return
        item = next((s for s in self.record["subagents"] if s["id"] == child_id), None)
        if item is None:
            item = {"id": child_id, "name": payload.get("agent") or "PI",
                    "status": "running", "started_at": time.time(), "elapsed_s": 0,
                    "request_count": 0, "request_count_source": "native_pi_progress"}
            self.record["subagents"].append(item)
        kind = message["type"]
        parent_tool = payload.get("parentToolCallId")
        if parent_tool:
            item["parent_tool_call_id"] = parent_tool
            item["parent_id"] = self._tool_owners.get(parent_tool)
        item["name"] = progress.get("description") or payload.get("description") or payload.get("agent") or item["name"]
        if payload.get("task"):
            item["assignment"] = payload["task"]
        state = progress.get("status") or payload.get("status")
        if state:
            item["status"] = "running" if state in {"started", "active"} else state
        item["elapsed_s"] = max(0, time.time() - item["started_at"])
        if progress:
            # Retain PI's progress rather than inventing a percentage.
            item["progress"] = copy.deepcopy(progress)
            item["request_count"] = progress.get("requests", item["request_count"])
            item["elapsed_s"] = progress.get("durationMs", item["elapsed_s"] * 1000) / 1000
            failure = progress.get("retryFailure") or {}
            if failure.get("errorMessage"):
                item["error"] = failure["errorMessage"][:4000]
        event = payload.get("event") or {}
        if kind == "subagent_event":
            if event.get("type") == "tool_execution_start":
                self._tool_owners[event.get("toolCallId")] = child_id
                for child in self.record["subagents"]:
                    if child.get("parent_tool_call_id") == event.get("toolCallId"):
                        child["parent_id"] = child_id
            if event.get("type") == "message_end":
                msg = event.get("message") or {}
                if msg.get("errorMessage"):
                    item["error"] = msg["errorMessage"][:4000]
        terminal = item["status"] in {"completed", "failed", "aborted", "cancelled"}
        event_type = "subagent_finished" if terminal else "subagent_started" if state == "started" else "subagent_progress"
        self.emit({"type": event_type, "subagent": copy.deepcopy(item)})

    async def ingest_pi(self, message):
        kind = message.get("type")
        if kind in {"subagent_lifecycle", "subagent_progress", "subagent_event"}:
            self._subagent_event(message)
            return
        if kind == "message_update":
            event = message.get("assistantMessageEvent") or {}
            if event.get("type") not in {"text_delta", "thinking_delta"}:
                return
            text = event.get("delta")
            if not isinstance(text, str):
                return
            mid = message.get("messageId") or "reply"
            item_id = f"pi:{self.record['current_turn']}:{mid}:{event['type']}"
            item = self.item(item_id)
            if item is None:
                item = {"id": item_id, "type": "agentMessage" if event["type"] == "text_delta" else "reasoning",
                        "text": "", "finished": False}
                self.record["items"].append(item)
                self.emit({"type": "item", "item": item})
            delta = text[:max(0, 512000 - len(item["text"]))]
            item["text"] += delta
            self.emit({"type": "delta", "id": item_id, "field": "text", "delta": delta})
        elif kind == "message_end":
            mid = message.get("messageId") or "reply"
            for item in self.record["items"]:
                if item["id"].startswith(f"pi:{self.record['current_turn']}:{mid}:"):
                    item["finished"] = True
                    self.emit({"type": "item", "item": item})
        elif kind in {"tool_execution_start", "tool_execution_update", "tool_execution_end"}:
            tool_id = message.get("toolCallId")
            item_id = f"pi:{self.record['current_turn']}:tool:{tool_id}"
            item = self.item(item_id)
            if item is None:
                item = {"id": item_id, "type": "commandExecution", "command": message.get("toolName", "tool"), "finished": False}
                self.record["items"].append(item)
            if kind == "tool_execution_start":
                self.tool_started[item_id] = time.monotonic()
                self._tool_owners[tool_id] = None
            result = message.get("result") or message.get("partialResult")
            if result:
                item["aggregatedOutput"] = json.dumps(result, ensure_ascii=False)[:64000]
            if kind == "tool_execution_end":
                item.update(finished=True, exitCode=1 if message.get("isError") else 0)
                started = self.tool_started.pop(item_id, None)
                if started is not None:
                    self.record["metrics"]["tool_s"] += time.monotonic() - started
                    self.record["metrics"]["tool_calls"] += 1
            self.emit({"type": "item", "item": item})
        elif kind == "command_output":
            text = message.get("text") or message.get("output")
            if text:
                item = {"id": db.uid(), "type": "agentMessage", "text": str(text)[:64000], "finished": True}
                self.record["items"].append(item)
                self.emit({"type": "item", "item": item})
        elif kind == "extension_error":
            self.emit({"type": "error", "error": str(message.get("error", "PI extension error"))[:4000]})

    async def bridge(self, reader, writer):
        """Concurrent, task-scoped HTTP relay; no Codex model-lock/call cap."""
        current = asyncio.current_task()
        self.bridge_clients.add(current)
        pending = []
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            lines = head.decode("ascii").split("\r\n")
            method, path, *_ = lines[0].split()
            if method != "POST" or path not in {"/internal/agent/v1/chat/completions", "/internal/agent/v1/completions"}:
                raise ValueError("Only the task model endpoint is available")
            headers = dict(line.lower().split(":", 1) for line in lines[1:] if ":" in line)
            length = int(headers.get("content-length", "0"))
            if not 0 < length <= 8 * 1024 * 1024 or headers.get("transfer-encoding"):
                raise ValueError("Invalid model request length")
            data = await asyncio.wait_for(reader.readexactly(length), 15)

            async def generate():
                listener = db.settings()
                host = os.environ.get("ONECAT_STUDIO_LISTEN_HOST", listener["host"])
                host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
                if ":" in host:
                    host = f"[{host}]"
                port = os.environ.get("ONECAT_STUDIO_LISTEN_PORT", str(listener["port"]))
                async with httpx.AsyncClient(timeout=httpx.Timeout(1800, connect=10), trust_env=False) as client:
                    async with client.stream("POST", f"http://{host}:{port}" + path,
                                             content=data, headers={"Content-Type": "application/json",
                                                                    "Authorization": f"Bearer {self._pi_token}"}) as response:
                        writer.write(f"HTTP/1.0 {response.status_code} Response\r\nContent-Type: {response.headers.get('content-type', 'text/event-stream')}\r\nConnection: close\r\n\r\n".encode())
                        async for chunk in response.aiter_bytes():
                            writer.write(chunk)
                            await writer.drain()

            generation = asyncio.create_task(generate())
            disconnected = asyncio.create_task(reader.read(1))
            pending = [generation, disconnected]
            completed, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            if generation in completed:
                await generation
        except (OSError, ValueError, httpx.HTTPError, asyncio.IncompleteReadError):
            pass
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            self.bridge_clients.discard(current)

    async def abort(self):
        if self.client and not self._abort_sent:
            self._abort_sent = True
            await asyncio.to_thread(self.client.abort)

    async def execute(self):
        from dataclasses import asdict
        from .._vendor.omp_rpc import RpcClient
        from .._vendor.omp_rpc.protocol import UnknownNotification

        started, server = time.monotonic(), None
        temporary = tempfile.TemporaryDirectory(prefix="onecat-pi-")
        socket_path = Path(temporary.name) / "model.sock"
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        consumer = None
        calls = []
        startup = None

        def notification(value):
            raw = value.payload if isinstance(value, UnknownNotification) else asdict(value)
            aliases = {"message_id": "messageId", "assistant_message_event": "assistantMessageEvent",
                       "tool_call_id": "toolCallId", "tool_name": "toolName", "partial_result": "partialResult", "is_error": "isError"}
            raw = {aliases.get(k, k): v for k, v in raw.items()}
            loop.call_soon_threadsafe(queue.put_nowait, raw)

        async def consume():
            while True:
                message = await queue.get()
                try:
                    await self.ingest_pi(message)
                finally:
                    queue.task_done()

        async def call(fn, *args, **kwargs):
            pending = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
            calls.append(pending)
            return await asyncio.shield(pending)

        try:
            await asyncio.to_thread(self.snapshot_files)
            server = await asyncio.start_unix_server(self.bridge, path=str(socket_path))
            os.chmod(socket_path, 0o600)
            args, env, self._pi_token = pi_runtime.prepare(self.project, self.record, socket_path)
            self.client = RpcClient(command=args, env=env, startup_timeout=30, request_timeout=30, max_event_history=512)
            self.client.on_notification(notification)
            consumer = asyncio.create_task(consume())
            startup = asyncio.create_task(asyncio.to_thread(self.client.start))
            await asyncio.shield(startup)
            opened = await call(self.client.open_session, self.record["pi_session_dir"])
            if opened.cancelled:
                raise RuntimeError("PI declined to open the saved session")
            self.record["pi_session_id"] = opened.session_id
            self.record["rpc_protocol_version"] = pi_runtime.PROTOCOL_VERSION
            await call(self.client.set_model, "onecat", self.record["model"])
            await call(self.client.request_raw, "set_subagent_subscription", level="events")
            restored = await call(self.client.request_raw, "get_subagents")
            for child in restored.get("subagents", []):
                self._subagent_event({"type": "subagent_lifecycle", "payload": child})
            self.record["current_turn"] = db.uid()
            self.status("running", current_turn=self.record["current_turn"])
            operation = self.record.get("operation")
            if operation == "compact":
                await call(self.client.compact, self.prompt)
            elif operation == "skills":
                available = await call(self.client.request_raw, "get_available_commands")
                skills = [command for command in available.get("commands", []) if command.get("source") == "skill"]
                text = "\n".join(f"- /{skill['name']}: {skill.get('description', '')}" for skill in skills)
                await self.ingest_pi({"type": "command_output", "text": text or "项目没有可用的 PI 技能 / No PI project skills available"})
            else:
                prompt = self.prompt
                if operation == "review":
                    prompt = "Review this project and report concrete findings. Do not modify files.\n" + ("" if prompt == "/review" else prompt)
                elif self.record.get("mode") == "plan":
                    prompt = "Analyze the project and propose an implementation plan. Do not modify files.\n" + prompt
                result = await call(self.client.prompt_and_wait, prompt, timeout=1800)
                if result.result and result.result.status == "error":
                    raise RuntimeError(str(result.result.error))
                if result.result and result.result.status == "aborted":
                    self.cancel_requested = True
                    raise asyncio.CancelledError()
                if result.result and not result.result.session_settled:
                    await call(self.client.wait_for_settled, timeout=1800)
            drained = asyncio.create_task(queue.join())
            completed, _ = await asyncio.wait([drained, consumer], return_when=asyncio.FIRST_COMPLETED)
            if consumer in completed:
                drained.cancel()
                await consumer
            await drained
            if consumer.done():
                await consumer
            self.status("completed")
        except asyncio.CancelledError:
            self.status("interrupted" if self.shutdown_requested else "cancelled")
        except Exception as error:  # noqa: BLE001 — external process boundary
            self.status("failed", error=str(error)[:4000])
        finally:
            # Startup is shielded so cancellation cannot leave a newly created
            # Popen process orphaned while its worker thread waits for ready.
            if startup:
                await asyncio.gather(startup, return_exceptions=True)
            if self.client:
                if self.cancel_requested or self.shutdown_requested:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(self.abort(), 2)
                await asyncio.to_thread(self.client.stop)
            if calls:
                await asyncio.gather(*calls, return_exceptions=True)
            if consumer:
                consumer.cancel()
                await asyncio.gather(consumer, return_exceptions=True)
            if server:
                server.close()
                await server.wait_closed()
            for client in list(self.bridge_clients):
                client.cancel()
            await asyncio.gather(*list(self.bridge_clients), return_exceptions=True)
            await proxy.cancel_agent(self.record["id"])
            pi_runtime.revoke_model_token(self._pi_token)
            temporary.cleanup()
            self.record["approvals"] = []
            self.record["elapsed_s"] = self.record.get("elapsed_s", 0) + time.monotonic() - started
            for child in self.record["subagents"]:
                if child["status"] in {"running", "active", "pending", "queued"}:
                    child["status"] = "interrupted" if self.shutdown_requested else "cancelled"
            try:
                changes = await asyncio.to_thread(self.file_changes)
                self.record.update(changes)
                self.emit({"type": "changes", **changes})
            except (OSError, ValueError, HTTPException) as error:
                self.record["file_error"] = str(error)
            self.status(self.record["state"], settled=True, current_turn=None)
            self.done.set()


def _format_dsh_tool_label(title: str, raw_input) -> str:
    if isinstance(raw_input, dict):
        for key in ("command", "cmd", "script"):
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                line = val.strip().splitlines()[0]
                return f"{title}: {line[:120]}" if title.lower() not in {"bash", "shell", "run_command"} else line[:140]
        for key in ("file_path", "path", "target_file", "pattern", "query", "url"):
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                return f"{title} · {val.strip()[:120]}"
    return title or "tool"


def _extract_dsh_tool_output(content) -> str:
    if not content:
        return ""
    parts: list[str] = []
    items = content if isinstance(content, list) else [content]
    for entry in items:
        if isinstance(entry, str):
            parts.append(entry)
        elif isinstance(entry, dict):
            inner = entry.get("content") if entry.get("type") == "content" else entry
            if isinstance(inner, dict):
                if isinstance(inner.get("text"), str):
                    parts.append(inner["text"])
                else:
                    parts.append(json.dumps(inner, ensure_ascii=False))
            elif isinstance(inner, str):
                parts.append(inner)
            else:
                parts.append(json.dumps(entry, ensure_ascii=False))
    return "\n".join(p for p in parts if p)[:64000]


class DshRun(Run):
    """DeepSeek Harness (@deepseek-ai/dsh) ACP v1 stdio runner with full permissions & local model auto-wiring."""

    def __init__(self, record, project, prompt):
        super().__init__(record, project, prompt)
        self.record.setdefault("subagents", [])
        self._dsh_token: str | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._rpc_seq = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._session_id: str | None = self.record.get("dsh_session_id")
        self._stderr_tail: deque[str] = deque(maxlen=40)
        self._cancel_sent = False
        self._proxy_steps: dict[str, dict] = {}
        self._streamed_reasoning: deque[str] = deque()
        self._streamed_messages: deque[str] = deque()
        self._acp_reconciled: dict[tuple[str, str], str] = {}

    def _write_json(self, payload: dict) -> None:
        if self._proc and self._proc.stdin and not self._proc.stdin.is_closing():
            data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            self._proc.stdin.write(data)

    async def _rpc_call(self, method: str, params: dict, timeout: float = 1800.0) -> dict:
        if not self._proc or not self._proc.stdin:
            raise RuntimeError("DeepSeek Harness process is not running")
        self._rpc_seq += 1
        req_id = self._rpc_seq
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[req_id] = fut
        try:
            self._write_json({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            await self._proc.stdin.drain()
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(req_id, None)

    async def _rpc_notify(self, method: str, params: dict) -> None:
        if self._proc and self._proc.stdin and not self._proc.stdin.is_closing():
            self._write_json({"jsonrpc": "2.0", "method": method, "params": params})
            with contextlib.suppress(OSError):
                await self._proc.stdin.drain()

    async def _handle_permission_request(self, req_id, params: dict) -> None:
        readonly = self.record.get("execution_permission") == "read-only"
        options = params.get("options") or []
        allow_opt = next(
            (o.get("optionId") for o in options if o.get("kind") in {"allow_once", "allow_always"}),
            "allow-once",
        )
        reject_opt = next(
            (o.get("optionId") for o in options if o.get("kind") in {"reject_once", "reject_always"}),
            "reject-once",
        )
        chosen = reject_opt if readonly else allow_opt
        self._write_json(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"outcome": {"outcome": "selected", "optionId": chosen}},
            }
        )
        if self._proc and self._proc.stdin:
            with contextlib.suppress(OSError):
                await self._proc.stdin.drain()

    def _close_open_reasoning(self, turn: str) -> None:
        prefix = f"dsh:{turn}:"
        now_wall = time.time()
        for existing in self.record["items"]:
            if (
                existing["id"].startswith(prefix)
                and existing.get("type") == "reasoning"
                and not existing.get("finished")
            ):
                existing["finished"] = True
                if existing.get("started_at") and existing.get("duration_ms") is None:
                    existing["duration_ms"] = max(0, int((now_wall - existing["started_at"]) * 1000))
                self.emit({"type": "item", "item": existing})

    def _set_live_phase(self, phase: dict | None) -> None:
        if self.record.get("live_phase") != phase:
            self.record["live_phase"] = phase
            self.emit({"type": "live_phase", "live_phase": phase})

    def ingest_proxy_delta(self, request_id: str, delta: dict) -> None:
        """Stream token-by-token reasoning, content, and tool-prep straight from vLLM proxy."""
        turn = self.record.get("current_turn") or "t"
        step = self._proxy_steps.setdefault(request_id, {})

        r_text = delta.get("reasoning_content") or delta.get("reasoning")
        if isinstance(r_text, str) and r_text:
            item_id = step.get("reasoning_id")
            if not item_id:
                item_id = f"dsh:{turn}:stream:{request_id}:reasoning"
                step["reasoning_id"] = item_id
                item = {
                    "id": item_id,
                    "type": "reasoning",
                    "text": "",
                    "finished": False,
                    "started_at": time.time(),
                }
                self.record["items"].append(item)
                self.emit({"type": "item", "item": item})
            else:
                item = self.item(item_id)
            if item is not None:
                chunk = r_text[: max(0, 512000 - len(item["text"]))]
                if chunk:
                    item["text"] += chunk
                    self.emit({"type": "delta", "id": item_id, "field": "text", "delta": chunk})
            self._set_live_phase({"kind": "thinking"})

        c_text = delta.get("content")
        if isinstance(c_text, str) and c_text:
            if step.get("reasoning_id"):
                self._close_open_reasoning(turn)
            item_id = step.get("message_id")
            if not item_id:
                item_id = f"dsh:{turn}:stream:{request_id}:agentMessage"
                step["message_id"] = item_id
                item = {
                    "id": item_id,
                    "type": "agentMessage",
                    "text": "",
                    "finished": False,
                    "started_at": time.time(),
                }
                self.record["items"].append(item)
                self.emit({"type": "item", "item": item})
            else:
                item = self.item(item_id)
            if item is not None:
                chunk = c_text[: max(0, 512000 - len(item["text"]))]
                if chunk:
                    item["text"] += chunk
                    self.emit({"type": "delta", "id": item_id, "field": "text", "delta": chunk})
            self._set_live_phase({"kind": "answering"})

        tool_calls = delta.get("tool_calls")
        if isinstance(tool_calls, list) and tool_calls:
            if step.get("reasoning_id"):
                self._close_open_reasoning(turn)
            for tc in tool_calls:
                if isinstance(tc, dict):
                    fn = tc.get("function")
                    if isinstance(fn, dict) and isinstance(fn.get("name"), str) and fn["name"].strip():
                        step["tool_prep"] = fn["name"].strip()
            self._set_live_phase({"kind": "tool_prep", "tool": step.get("tool_prep") or "tool"})

    def finish_proxy_stream(self, request_id: str) -> None:
        """Finalize proxy-streamed items so subsequent post-hoc ACP updates reconcile cleanly."""
        step = self._proxy_steps.pop(request_id, None)
        if not step:
            return
        now_wall = time.time()
        r_id = step.get("reasoning_id")
        if r_id:
            item = self.item(r_id)
            if item and not item.get("finished"):
                item["finished"] = True
                if item.get("started_at") and item.get("duration_ms") is None:
                    item["duration_ms"] = max(0, int((now_wall - item["started_at"]) * 1000))
                self.emit({"type": "item", "item": item})
            self._streamed_reasoning.append(r_id)
        m_id = step.get("message_id")
        if m_id:
            item = self.item(m_id)
            if item and not item.get("finished"):
                item["finished"] = True
                if item.get("started_at") and item.get("duration_ms") is None:
                    item["duration_ms"] = max(0, int((now_wall - item["started_at"]) * 1000))
                self.emit({"type": "item", "item": item})
            self._streamed_messages.append(m_id)
        if not step.get("tool_prep"):
            self._set_live_phase(None)

    def _ingest_update(self, update: dict) -> None:
        kind = update.get("sessionUpdate")
        turn = self.record.get("current_turn") or "t"
        if kind in {"agent_thought_chunk", "agent_message_chunk"}:
            content = update.get("content") or {}
            text = content.get("text") if isinstance(content, dict) else None
            if not isinstance(text, str) or not text:
                return
            mid = str(update.get("messageId") or "reply")
            item_type = "reasoning" if kind == "agent_thought_chunk" else "agentMessage"
            if item_type == "agentMessage":
                self._close_open_reasoning(turn)
            # Reconcile against items already streamed live via proxy.py to avoid duplicates.
            reconcile_key = (mid, item_type)
            existing_id = self._acp_reconciled.get(reconcile_key)
            if existing_id is None:
                queue = self._streamed_reasoning if item_type == "reasoning" else self._streamed_messages
                if queue:
                    existing_id = queue.popleft()
                    self._acp_reconciled[reconcile_key] = existing_id
            if existing_id is not None:
                item = self.item(existing_id)
                if item is not None:
                    # Keep the live-streamed text & accurate duration; ensure text is at least as complete.
                    if len(text) > len(item.get("text") or ""):
                        item["text"] = text[:512000]
                        self.emit({"type": "item", "item": item})
                    return
            item_id = f"dsh:{turn}:{mid}:{item_type}"
            item = self.item(item_id)
            if item is None:
                item = {
                    "id": item_id,
                    "type": item_type,
                    "text": "",
                    "finished": False,
                    "started_at": time.time(),
                }
                self.record["items"].append(item)
                self.emit({"type": "item", "item": item})
            delta = text[: max(0, 512000 - len(item["text"]))]
            if delta:
                item["text"] += delta
                self.emit({"type": "delta", "id": item_id, "field": "text", "delta": delta})
        elif kind == "tool_call":
            self._close_open_reasoning(turn)
            self._set_live_phase(None)
            call_id = str(update.get("toolCallId") or db.uid())
            item_id = f"dsh:{turn}:tool:{call_id}"
            title = str(update.get("title") or "tool")
            raw_input = update.get("rawInput")
            self.record_touched_input(raw_input, tool_name=title)
            command_label = _format_dsh_tool_label(title, raw_input)
            item = self.item(item_id)
            if item is None:
                item = {
                    "id": item_id,
                    "type": "commandExecution",
                    "tool_name": title,
                    "command": command_label,
                    "status": "inProgress",
                    "finished": False,
                    "started_at": time.time(),
                }
                self.record["items"].append(item)
                self.tool_started[item_id] = time.monotonic()
            else:
                item["tool_name"] = title
                item["command"] = command_label
                item["status"] = "inProgress"
            if raw_input and not item.get("aggregatedOutput"):
                preview = (
                    raw_input
                    if isinstance(raw_input, str)
                    else json.dumps(raw_input, ensure_ascii=False, indent=2)
                )
                item["aggregatedOutput"] = f"$ {preview[:4000]}"
            self.emit({"type": "item", "item": item})
        elif kind == "tool_call_update":
            call_id = str(update.get("toolCallId") or "")
            item_id = f"dsh:{turn}:tool:{call_id}"
            item = self.item(item_id)
            if item is None:
                item = {
                    "id": item_id,
                    "type": "commandExecution",
                    "tool_name": str(update.get("title") or "tool"),
                    "command": str(update.get("title") or "tool"),
                    "status": "inProgress",
                    "finished": False,
                    "started_at": time.time(),
                }
                self.record["items"].append(item)
            output = _extract_dsh_tool_output(update.get("content"))
            if output:
                item["aggregatedOutput"] = output
            status = update.get("status")
            if status in {"completed", "failed"}:
                item["finished"] = True
                item["status"] = status
                item["exitCode"] = 1 if status == "failed" else 0
                started = self.tool_started.pop(item_id, None)
                if started is not None:
                    elapsed_tool = time.monotonic() - started
                    item["duration_ms"] = max(0, int(elapsed_tool * 1000))
                    self.record["metrics"]["tool_s"] += elapsed_tool
                    self.record["metrics"]["tool_calls"] += 1
                    self.emit({"type": "metrics", "metrics": dict(self.record["metrics"])})
            self.emit({"type": "item", "item": item})
        elif kind == "usage_update":
            used = update.get("used")
            size = update.get("size")
            if isinstance(used, (int, float)):
                ctx_usage = {
                    "modelContextWindow": int(size) if isinstance(size, (int, float)) else self.record.get("context_window"),
                    "last": {"totalTokens": int(used)},
                    "total": {"totalTokens": int(used)},
                }
                self.record["context_usage"] = ctx_usage
                self.emit({"type": "context", "context_usage": ctx_usage})

    def _sync_proxy_metrics(self) -> None:
        """Aggregate real token counts, TTFT, and decode stats recorded by Studio's proxy."""
        try:
            with db.connect() as conn:
                rows = conn.execute(
                    "SELECT status, elapsed, ttft, prompt_tokens, completion_tokens, metrics "
                    "FROM requests WHERE json_extract(metrics, '$.agent_task_id') = ?",
                    (self.record["id"],),
                ).fetchall()
        except Exception:
            return
        if not rows:
            return
        in_tok = out_tok = cache_tok = missing = cache_missing = 0
        llm_s = ttft_s = decode_s = 0.0
        ttft_n = decode_tok = decode_n = 0
        for status, elapsed, ttft, pt, ct, raw_m in rows:
            m = json.loads(raw_m) if raw_m else {}
            if pt is not None:
                in_tok += int(pt)
            else:
                missing += 1
            if ct is not None:
                out_tok += int(ct)
            cached = m.get("cached_tokens")
            if cached is not None:
                cache_tok += int(cached)
            else:
                cache_missing += 1
            if elapsed is not None:
                llm_s += float(elapsed)
            if status == 200 and ttft is not None:
                ttft_s += float(ttft)
                ttft_n += 1
            dec_rate = m.get("decode_tokens_s")
            if status == 200 and dec_rate and ct:
                decode_tok += int(ct)
                decode_s += float(ct) / float(dec_rate)
                decode_n += 1
        self.record["model_calls"] = len(rows)
        self.record["usage"] = {
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cached_tokens": cache_tok,
            "missing_calls": missing,
            "cache_missing_calls": cache_missing,
        }
        self.record["metrics"].update(
            llm_s=llm_s,
            ttft_s=ttft_s,
            ttft_count=ttft_n,
            decode_s=decode_s,
            decode_tokens=decode_tok,
            decode_calls=decode_n,
        )

    async def abort(self):
        if self._session_id and not self._cancel_sent:
            self._cancel_sent = True
            await self._rpc_notify("session/cancel", {"sessionId": self._session_id})

    async def execute(self):
        started = time.monotonic()
        stdout_task = None
        stderr_task = None

        async def read_stderr():
            assert self._proc and self._proc.stderr
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    self._stderr_tail.append(text)

        async def read_stdout():
            assert self._proc and self._proc.stdout
            while True:
                line = await self._proc.stdout.readline()
                if not line:
                    break
                raw = line.decode("utf-8", errors="replace").strip()
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                # Incoming response to our request
                if "id" in msg and "method" not in msg:
                    fut = self._pending.get(msg["id"])
                    if fut and not fut.done():
                        if "error" in msg and msg["error"] is not None:
                            err = msg["error"]
                            detail = err.get("message") if isinstance(err, dict) else str(err)
                            fut.set_exception(RuntimeError(str(detail)))
                        else:
                            fut.set_result(msg.get("result") or {})
                # Server-to-client request (e.g. session/request_permission)
                elif "id" in msg and "method" in msg:
                    if msg["method"] == "session/request_permission":
                        await self._handle_permission_request(msg["id"], msg.get("params") or {})
                    else:
                        self._write_json(
                            {
                                "jsonrpc": "2.0",
                                "id": msg["id"],
                                "error": {"code": -32601, "message": "Method not supported"},
                            }
                        )
                # Server notification (session/update)
                elif msg.get("method") == "session/update":
                    update = (msg.get("params") or {}).get("update")
                    if isinstance(update, dict):
                        self._ingest_update(update)

        try:
            await asyncio.to_thread(self.snapshot_files)
            cmd, env, self._dsh_token, workspace = dsh_runtime.prepare(self.project, self.record)
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(workspace),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=16 * 1024 * 1024,
                start_new_session=True,
            )
            stdout_task = asyncio.create_task(read_stdout())
            stderr_task = asyncio.create_task(read_stderr())

            await self._rpc_call(
                "initialize",
                {"protocolVersion": 1, "clientCapabilities": {}},
                timeout=45.0,
            )

            resumed = False
            if self._session_id:
                try:
                    await self._rpc_call(
                        "session/resume",
                        {"sessionId": self._session_id, "cwd": str(workspace), "mcpServers": []},
                        timeout=30.0,
                    )
                    resumed = True
                except Exception:
                    resumed = False

            if not resumed:
                created = await self._rpc_call(
                    "session/new",
                    {"cwd": str(workspace), "mcpServers": []},
                    timeout=30.0,
                )
                self._session_id = created.get("sessionId")
                self.record["dsh_session_id"] = self._session_id

            self.record["current_turn"] = db.uid()
            self.record["turn_started_at"] = time.time()
            self.status(
                "running",
                current_turn=self.record["current_turn"],
                turn_started_at=self.record["turn_started_at"],
                dsh_session_id=self._session_id,
            )

            operation = self.record.get("operation")
            prompt_text = self.prompt
            if operation == "review":
                prompt_text = (
                    "Review this project thoroughly and report concrete findings. Do not modify files.\n"
                    + ("" if prompt_text == "/review" else prompt_text)
                )
            elif operation == "compact":
                prompt_text = "/compact" + ("" if prompt_text == "/compact" else f" {prompt_text}")
            elif operation == "skills":
                prompt_text = "List all available project skills and tools you have access to in this workspace."
            elif self.record.get("mode") == "plan":
                prompt_text = (
                    "Analyze this project and propose a clear, decision-complete implementation plan. Do not modify files.\n"
                    + prompt_text
                )

            result = await self._rpc_call(
                "session/prompt",
                {
                    "sessionId": self._session_id,
                    "prompt": [{"type": "text", "text": prompt_text}],
                },
                timeout=1800.0,
            )
            # Mark all streaming items from this turn as finished
            turn_prefix = f"dsh:{self.record['current_turn']}:"
            now_wall = time.time()
            for item in self.record["items"]:
                if item["id"].startswith(turn_prefix) and not item.get("finished"):
                    item["finished"] = True
                    if item.get("started_at") and item.get("duration_ms") is None:
                        item["duration_ms"] = max(0, int((now_wall - item["started_at"]) * 1000))
                    if item.get("type") == "commandExecution" and item.get("status") == "inProgress":
                        item["status"] = "completed"
                    self.emit({"type": "item", "item": item})

            stop_reason = (result or {}).get("stopReason")
            if stop_reason == "cancelled":
                self.cancel_requested = True
                raise asyncio.CancelledError()

            self._sync_proxy_metrics()
            self.status("completed", usage=self.record["usage"], metrics=self.record["metrics"], model_calls=self.record["model_calls"])
        except asyncio.CancelledError:
            self._sync_proxy_metrics()
            self.status("interrupted" if self.shutdown_requested else "cancelled")
        except Exception as error:  # noqa: BLE001 — external process boundary
            self._sync_proxy_metrics()
            tail = "\n".join(list(self._stderr_tail)[-8:])
            detail = f"{error}\n{tail}".strip() if tail and str(error) not in tail else str(error)
            self.status("failed", error=detail[:4000])
        finally:
            if self._proc and self._proc.returncode is None:
                if self.cancel_requested or self.shutdown_requested:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(self.abort(), 2.0)
                elif self._session_id:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(
                            self._rpc_call("session/close", {"sessionId": self._session_id}, timeout=4.0),
                            4.0,
                        )
                with contextlib.suppress(OSError):
                    if self._proc.stdin and not self._proc.stdin.is_closing():
                        self._proc.stdin.close()
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    with contextlib.suppress(ProcessLookupError, OSError):
                        os.killpg(os.getpgid(self._proc.pid), signal.SIGTERM)
                    try:
                        await asyncio.wait_for(self._proc.wait(), timeout=3.0)
                    except asyncio.TimeoutError:
                        with contextlib.suppress(ProcessLookupError, OSError):
                            os.killpg(os.getpgid(self._proc.pid), signal.SIGKILL)
                        with contextlib.suppress(Exception):
                            await self._proc.wait()
            for task in (stdout_task, stderr_task):
                if task and not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(RuntimeError("DeepSeek Harness connection closed"))
            self._pending.clear()
            await proxy.cancel_agent(self.record["id"])
            dsh_runtime.revoke_model_token(self._dsh_token)
            self._set_live_phase(None)
            now_wall = time.time()
            terminal_status = "cancelled" if self.record.get("state") in {"cancelled", "interrupted"} else "failed"
            for item in self.record["items"]:
                if not item.get("finished"):
                    item["finished"] = True
                    if item.get("started_at") and item.get("duration_ms") is None:
                        item["duration_ms"] = max(0, int((now_wall - item["started_at"]) * 1000))
                    if item.get("type") == "commandExecution" and item.get("status") == "inProgress":
                        item["status"] = "completed" if self.record.get("state") == "completed" else terminal_status
                    self.emit({"type": "item", "item": item})
            self.record["approvals"] = []
            self.record["elapsed_s"] = self.record.get("elapsed_s", 0) + time.monotonic() - started
            try:
                changes = await asyncio.to_thread(self.file_changes)
                self.record.update(changes)
                self.emit({"type": "changes", **changes})
            except (OSError, ValueError, HTTPException) as error:
                self.record["file_error"] = str(error)
            self._sync_proxy_metrics()
            self.status(
                self.record["state"],
                settled=True,
                current_turn=None,
                live_phase=None,
                usage=self.record["usage"],
                metrics=self.record["metrics"],
                model_calls=self.record["model_calls"],
            )
            if (
                self.record["state"] == "completed"
                and not self.record.get("title_generated")
                and not self.record.get("title_manual")
            ):
                from .. import chat_titles

                chat_titles.schedule_agent(self.record["id"], self.record.get("model"))
            self.done.set()
