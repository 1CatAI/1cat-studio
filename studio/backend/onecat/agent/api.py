# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import re
import shutil
import signal
import tempfile
import time
from contextlib import suppress
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, UploadFile
from pydantic import Field
from starlette.responses import StreamingResponse

from .. import auth, db
from ..config import state_root
from ..schemas import DEFAULT_MAX_NUM_SEQS, StrictModel
from . import desktop, dsh_runtime, pi_runtime, projects, runtime, tasks

def agent_access(request: Request):
    local = desktop.local_session(request)
    for value in request.path_params.values():
        desktop.authorize_id(value, local)
    return local


router = APIRouter(prefix="/api/agent", dependencies=[Depends(auth.require_admin), Depends(agent_access)])


class NewProject(StrictModel):
    name: str = Field(default="", max_length=80)
    repository: str | None = Field(default=None, max_length=200)
    path: str | None = Field(default=None, max_length=500)


class UpdateProject(StrictModel):
    name: str = Field(min_length=1, max_length=80)


class UpdateTask(StrictModel):
    title: str = Field(min_length=1, max_length=80)


class NewTask(StrictModel):
    project_id: str
    prompt: str = Field(default="", max_length=64000)
    attachments: list[str] = Field(default_factory=list, max_length=20)
    request_id: str = Field(min_length=8, max_length=100)
    source_thread: str | None = None
    operation: Literal["turn", "review", "compact", "skills"] = "turn"
    permission: Literal["danger-full-access", "workspace-write", "read-only"] = "danger-full-access"
    thinking: bool | None = None
    thinking_effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    mode: Literal["default", "plan"] = "default"
    engine: Literal["dsh", "codex", "pi"] = "dsh"
    collaboration: Literal["single", "auto", "swarm"] = "single"
    model: str | None = Field(default=None, max_length=200)
    instance_id: str | None = Field(default=None, max_length=200)


class ContinueTask(StrictModel):
    prompt: str = Field(
        default="继续完成这个任务 / Continue this task", max_length=64000
    )
    attachments: list[str] = Field(default_factory=list, max_length=20)
    request_id: str = Field(min_length=8, max_length=100)
    operation: Literal["turn", "review", "compact", "skills"] = "turn"
    permission: Literal["danger-full-access", "workspace-write", "read-only"] | None = None
    thinking: bool | None = None
    thinking_effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    mode: Literal["default", "plan"] | None = None
    engine: Literal["dsh", "codex", "pi"] | None = None
    collaboration: Literal["single", "auto", "swarm"] | None = None
    model: str | None = Field(default=None, max_length=200)
    instance_id: str | None = Field(default=None, max_length=200)


class SteerTask(StrictModel):
    prompt: str = Field(default="", max_length=30000)
    attachments: list[str] = Field(default_factory=list, max_length=20)
    request_id: str = Field(min_length=8, max_length=100)
    turn_id: str = Field(min_length=1, max_length=200)


class Decision(StrictModel):
    decision: Literal["accept", "decline", "cancel"] = "accept"
    answers: dict[str, dict[str, list[str]]] | None = None


@router.get("/status")
async def status(local: bool = Depends(agent_access)):
    dsh = await asyncio.to_thread(dsh_runtime.info)
    result = dsh.copy()
    result["desktop"] = local
    from .. import engine

    state = engine.private_state()
    profile = state.get("profile") or {}
    from ..model_controls import thinking_support

    result["model"] = {
        "thinking": thinking_support(profile),
        "ready": state.get("state") == "ready",
        "name": profile.get("served_model_name"),
        "label": profile.get("name"),
        "instance_id": engine.instance_id_of(state) or None,
        "profile_id": state.get("profile_id"),
        "tool_calling": bool(profile.get("tool_calling")),
        "vision_enabled": bool(profile.get("vision_enabled")),
        "context_window": profile.get("max_model_len"),
        "max_num_seqs": profile.get("max_num_seqs", DEFAULT_MAX_NUM_SEQS),
    }
    result["models"] = [
        {
            "instance_id": engine.instance_id_of(inst),
            "profile_id": inst.get("profile_id"),
            "name": (inst.get("profile") or {}).get("served_model_name"),
            "label": (inst.get("profile") or {}).get("name")
            or (inst.get("profile") or {}).get("served_model_name"),
            "ready": inst.get("state") == "ready",
            "tool_calling": bool((inst.get("profile") or {}).get("tool_calling")),
            "vision_enabled": bool((inst.get("profile") or {}).get("vision_enabled")),
            "context_window": (inst.get("profile") or {}).get("max_model_len"),
            "max_num_seqs": (inst.get("profile") or {}).get("max_num_seqs", DEFAULT_MAX_NUM_SEQS),
            "gpu_uuids": (inst.get("profile") or {}).get("gpu_uuids") or [],
            "thinking": thinking_support(inst.get("profile") or {}),
        }
        for inst in engine.ready_instances()
    ]
    from ..decode_metrics import aggregator

    aggregate = aggregator.snapshot(2)
    result["model"]["running_requests"] = aggregate["active_requests"]
    result["model"]["waiting_requests"] = aggregate["waiting_requests"]
    result["engines"] = {"dsh": dsh}
    result["dsh"] = dsh
    return result


@router.get("/directories")
def browse_directories(path: str | None = Query(default=None, max_length=500)):
    return projects.browse_directories(path)


@router.get("/projects")
def list_projects(local: bool = Depends(agent_access)):
    all_tasks = db.all_records("agent_tasks")
    counts: dict[str, int] = {}
    last_updated: dict[str, float] = {}
    active_projects: set[str] = set()
    for t in all_tasks:
        pid = t.get("project_id")
        if not pid:
            continue
        counts[pid] = counts.get(pid, 0) + 1
        upd = float(t.get("updated_at") or t.get("created_at") or 0)
        if upd > last_updated.get(pid, 0):
            last_updated[pid] = upd
        if t.get("id") in tasks.workers or t.get("state") in tasks.ACTIVE:
            active_projects.add(pid)
    items = []
    for p in db.all_records("agent_projects"):
        if not local and desktop.private_id(p["id"]):
            continue
        pid = p["id"]
        custom_path = p.get("path")
        items.append(
            {
                **p,
                "task_count": counts.get(pid, 0),
                "active": pid in active_projects,
                "updated_at": max(float(p.get("created_at") or 0), last_updated.get(pid, 0)),
                "external": bool(custom_path),
                "workspace": str(custom_path) if custom_path else str(state_root() / "agent/projects" / pid / "workspace"),
            }
        )
    items.sort(key=lambda item: item.get("updated_at", 0), reverse=True)
    return {"items": items}


@router.post("/projects")
async def create_project(data: NewProject, local: bool = Depends(agent_access)):
    from pathlib import Path

    raw_path = (data.path or "").strip() or None
    resolved_path: Path | None = None
    if raw_path:
        if data.repository:
            raise ValueError("不能同时指定本地目录与 GitHub 仓库 / Cannot combine local path and GitHub repository")
        resolved_path = Path(raw_path).expanduser().resolve()
        if projects.is_forbidden_workspace(resolved_path):
            raise ValueError(
                "不能挂载 Studio 内部数据目录或系统根目录作为工作区，请使用「新建空白区」或选择具体项目子目录 / "
                "Cannot mount Studio's data directory or a system root as a workspace; use a blank workspace or a project folder."
            )
        if not resolved_path.is_dir():
            raise ValueError("目录不存在或无法访问 / Directory does not exist or is inaccessible")
        if not os.access(resolved_path, os.R_OK | os.X_OK):
            raise ValueError("无权访问该目录 / Permission denied for this directory")
        # Return existing workspace if this exact directory is already added
        for existing in db.all_records("agent_projects"):
            if existing.get("path") == str(resolved_path):
                return existing

    name = data.name.strip() or (resolved_path.name if resolved_path else "")
    if not name:
        raise ValueError("Enter a project name")
    if data.repository and not re.fullmatch(
        r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?", data.repository
    ):
        raise ValueError("Enter a public GitHub HTTPS repository URL")
    record = {
        "id": ("desktop-" if local else "") + db.uid(),
        "name": name,
        "created_at": time.time(),
        "repository": data.repository,
        **({"path": str(resolved_path)} if resolved_path else {}),
    }
    if resolved_path:
        db.put("agent_projects", record["id"], record)
        return record
    location = state_root() / "agent/projects" / record["id"] / "workspace"
    location.parent.mkdir(parents=True, mode=0o700)
    try:
        if data.repository:
            with tempfile.TemporaryDirectory(prefix="onecat-git-") as home:
                process = await asyncio.create_subprocess_exec(
                    "/usr/bin/git",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-c",
                    "protocol.allow=never",
                    "-c",
                    "protocol.https.allow=always",
                    "clone",
                    "--quiet",
                    "--depth=1",
                    "--",
                    data.repository,
                    str(location),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                    env={
                        "PATH": "/usr/bin:/bin",
                        "HOME": home,
                        "GIT_CONFIG_NOSYSTEM": "1",
                        "GIT_TERMINAL_PROMPT": "0",
                    },
                )
                try:
                    _, stderr = await asyncio.wait_for(process.communicate(), 90)
                    if process.returncode:
                        raise ValueError(
                            "GitHub import failed: " + stderr.decode(errors="replace")[-1000:]
                        )
                finally:
                    if process.returncode is None:
                        with suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGKILL)
                        await process.wait()
        else:
            location.mkdir(mode=0o700)
        db.put("agent_projects", record["id"], record)
    except TimeoutError as error:
        shutil.rmtree(location.parent, ignore_errors=True)
        raise ValueError(
            "仓库导入超时，请检查网络后重试 / Repository import timed out; check connectivity and retry"
        ) from error
    except BaseException:
        shutil.rmtree(location.parent, ignore_errors=True)
        raise
    return record


@router.patch("/projects/{project_id}")
def rename_project(project_id: str, data: UpdateProject):
    record = projects.get(project_id)
    name = data.name.strip()
    if not name:
        raise ValueError("Enter a project name")
    record["name"] = name
    db.put("agent_projects", project_id, record)
    return record


@router.delete("/projects/{project_id}")
def delete_project(project_id: str):
    project = projects.get(project_id)
    tasks.require_idle(project_id)
    # Never delete an externally mounted server directory; only remove Studio-managed workspaces.
    if not project.get("path"):
        shutil.rmtree(state_root() / "agent/projects" / project_id, ignore_errors=True)
    shutil.rmtree(state_root() / "agent/attachments" / project_id, ignore_errors=True)
    for record in db.all_records("agent_tasks"):
        if record["project_id"] == project_id:
            shutil.rmtree(state_root() / "agent/tasks" / record["id"], ignore_errors=True)
            db.delete("agent_tasks", record["id"])
    db.delete("agent_projects", project_id)
    return {"deleted": True}


@router.get("/projects/{project_id}/files")
def list_files(project_id: str):
    return projects.files(project_id)


@router.get("/projects/{project_id}/file")
def read_file(project_id: str, path: str):
    content = projects.read(project_id, path)
    try:
        text = content.decode("utf-8")
        if "\x00" in text:
            raise UnicodeDecodeError("utf8", content, 0, 1, "binary content")
    except UnicodeDecodeError:
        return {"path": path, "binary": True, "bytes": len(content)}
    return {"path": path, "text": text, "bytes": len(content), "binary": False}


@router.get("/projects/{project_id}/file/raw")
def read_file_raw(project_id: str, path: str):
    try:
        content = projects.read(project_id, path)
    except HTTPException as exc:
        parts = projects.parts(path)
        if exc.status_code != 404 or len(parts) != 2 or parts[0] != ".onecat-attachments":
            raise
        cached = (state_root() / "agent/attachments" / project_id / parts[1]).resolve()
        cache_root = (state_root() / "agent/attachments" / project_id).resolve()
        if cache_root not in cached.parents or not cached.is_file():
            raise
        content = cached.read_bytes()
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    # Serve raster images inline for pasted attachment previews; never render SVG inline.
    if not mime.startswith("image/") or mime == "image/svg+xml":
        mime = "application/octet-stream"
    return Response(
        content,
        media_type=mime,
        headers={
            "Cache-Control": "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/projects/{project_id}/files")
async def upload_file(project_id: str, file: UploadFile, path: str | None = None):
    tasks.require_idle(project_id)
    name = path or file.filename or "upload"
    parts = projects.parts(name)
    tasks.uploading.add(project_id)
    try:
        data = await file.read(projects.MAX_FILE + 1)
        # shield the thread: cancellation must not release the write guard while
        # the filesystem write is still in progress.
        write = asyncio.create_task(asyncio.to_thread(projects.upload, project_id, name, data))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            await write
            raise
        # Keep a durable copy of pasted images so chat history thumbnails survive workspace cleanup.
        if len(parts) == 2 and parts[0] == ".onecat-attachments" and len(data) <= projects.MAX_FILE:
            cache_dir = state_root() / "agent/attachments" / project_id
            cache_dir.mkdir(parents=True, exist_ok=True)
            (cache_dir / parts[1]).write_bytes(data)
        return {"path": name, "bytes": len(data)}
    finally:
        tasks.uploading.discard(project_id)


@router.get("/projects/{project_id}/download")
def download_project(project_id: str):
    return Response(
        projects.export(project_id),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="project-{project_id[:8]}.zip"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/tasks")
def list_tasks(
    project_id: str | None = None,
    q: str = Query(default="", max_length=200),
    offset: int = Query(default=0, ge=0, le=100000),
    limit: int = Query(default=200, ge=1, le=500),
    local: bool = Depends(agent_access),
):
    return {"items": tasks.summaries(project_id, q, offset, limit, include_desktop=local)}


@router.patch("/tasks/{task_id}")
def rename_task(task_id: str, data: UpdateTask):
    return tasks.rename(task_id, data.title)


@router.delete("/tasks/{task_id}")
def delete_task(task_id: str):
    return tasks.delete(task_id)


@router.post("/tasks")
async def new_task(data: NewTask, local: bool = Depends(agent_access)):
    desktop.authorize_id(data.project_id, local)
    if not data.prompt.strip() and not data.attachments:
        raise ValueError("Enter a task")
    return tasks.start(
        data.project_id,
        data.prompt,
        data.request_id,
        source_thread=data.source_thread,
        engine=data.engine,
        collaboration=data.collaboration,
        operation=data.operation,
        permission=data.permission,
        mode=data.mode,
        thinking=data.thinking,
        thinking_effort=data.thinking_effort,
        model=data.model,
        instance_id=data.instance_id,
        attachments=data.attachments,
    )


@router.get("/tasks/{task_id}")
def task(task_id: str):
    return tasks.get(task_id)


@router.post("/tasks/{task_id}/continue")
async def continue_task(task_id: str, data: ContinueTask):
    record = tasks.get(task_id)
    if not data.prompt.strip() and not data.attachments:
        raise ValueError("Enter a task")
    return tasks.start(
        record["project_id"],
        data.prompt,
        data.request_id,
        task_id=task_id,
        engine=data.engine or record.get("engine", "dsh"),
        collaboration=data.collaboration or record.get("collaboration", "single"),
        operation=data.operation,
        permission=data.permission,
        mode=data.mode,
        thinking=data.thinking,
        thinking_effort=data.thinking_effort,
        model=data.model or record.get("model"),
        instance_id=data.instance_id,
        attachments=data.attachments,
    )


@router.post("/tasks/{task_id}/steer")
async def steer_task(task_id: str, data: SteerTask):
    if not data.prompt.strip() and not data.attachments:
        raise ValueError("Enter instructions")
    return await tasks.steer(
        task_id,
        data.prompt.strip(),
        data.request_id,
        data.turn_id,
        attachments=data.attachments,
    )


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(task_id: str):
    return await tasks.cancel(task_id)


@router.post("/tasks/{task_id}/approvals/{approval_id}")
async def approval(task_id: str, approval_id: str, data: Decision):
    return await tasks.approve(task_id, approval_id, data.decision, data.answers)


@router.get("/tasks/{task_id}/events")
async def events(task_id: str, request: Request):
    tasks.get(task_id)

    async def stream():
        run = tasks.runs.get(task_id)
        revision = run.revision if run else 0
        yield (
            "data: "
            + json.dumps({"type": "snapshot", "task": tasks.get(task_id)}, ensure_ascii=False)
            + "\n\n"
        )
        if run is None:
            return
        last_aggregate = 0.0
        while not await request.is_disconnected():
            run.changed.clear()
            events = list(run.events)
            if events and revision < events[0][0] - 1:
                revision = run.revision
                yield (
                    "data: "
                    + json.dumps(
                        {"type": "snapshot", "task": tasks.get(task_id)}, ensure_ascii=False
                    )
                    + "\n\n"
                )
            else:
                batch = [event for number, event in events if number > revision]
                if batch:
                    revision = events[-1][0]
                    yield (
                        "data: "
                        + json.dumps({"type": "batch", "events": batch}, ensure_ascii=False)
                        + "\n\n"
                    )
            if time.monotonic() - last_aggregate >= 0.5:
                from ..decode_metrics import aggregator

                last_aggregate = time.monotonic()
                yield "data: " + json.dumps({"type": "decode_aggregate", "decode_aggregate": aggregator.snapshot(2, task_id)}) + "\n\n"
            if task_id not in tasks.workers:
                yield (
                    "data: "
                    + json.dumps(
                        {"type": "snapshot", "task": tasks.get(task_id)}, ensure_ascii=False
                    )
                    + "\n\n"
                )
                return
            try:
                await asyncio.wait_for(run.changed.wait(), 0.5)
                await asyncio.sleep(0.016)
            except TimeoutError:
                yield ": keepalive\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
