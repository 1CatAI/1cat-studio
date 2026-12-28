# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Summarize a completed first turn without holding its event stream open."""
import asyncio
import json
import logging
import re

from fastapi import HTTPException, Request

from . import chat_store, proxy

_pending: dict[str, asyncio.Task] = {}
logger = logging.getLogger(__name__)


def user_text(message):
    content = message.get("content", [])
    if isinstance(content, str):
        return content
    return "\n".join(p.get("text", "") for p in content if p.get("type") == "text")


def excerpt(text, limit):
    if len(text) <= limit:
        return text
    head = limit * 3 // 4
    return text[:head] + "…" + text[-(limit - head):]


# The title follows the language of the conversation: 12 characters is enough in
# Chinese/Japanese/Korean, but other languages need about four times as many.
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff]")
_TITLE_PROMPT = ("Write a short title (at most 6 words) that summarizes the {what} below, keeping key "
                 "{names}. Write the title in the same language as the user's message. Output only "
                 "the title itself, without quotes, prefixes or final punctuation.")


def _shorten(line):
    if len(_CJK.findall(line)) * 2 >= len(line.replace(" ", "")):
        return line[:12].rstrip()
    if len(line) <= 48:
        return line
    cut = line[:48]
    return (cut.rsplit(" ", 1)[0] if " " in cut[20:] else cut).rstrip(" ,;:-")


def clean_title(text):
    if not isinstance(text, str):
        return ""
    text = re.sub(r"<think>.*?(?:</think>|$)", "", text, flags=re.S | re.I).strip()
    if not text:
        return ""
    line = re.sub(r"^(?:标题|Title|Título|Titulo)\s*[:：]\s*", "", text.splitlines()[0], flags=re.I)
    return _shorten(line.strip(" \t#*「」『』《》“”\"'`。.").strip())


def _no_thinking_kwargs() -> dict:
    try:
        from . import engine
        from .model_controls import thinking_kwargs

        profile = engine.private_state().get("profile") or {}
        if profile:
            return thinking_kwargs(profile, False)
    except Exception:
        pass
    return {"enable_thinking": False}


async def generate(thread, model, question, answer):
    request = Request({"type": "http", "method": "POST", "path": "/v1/chat/completions",
                       "headers": [(b"x-onecat-thread-id", thread.encode())]})
    request._json = {
        "model": model, "stream": False, "max_tokens": 1024,
        "chat_template_kwargs": _no_thinking_kwargs(),
        "messages": [
            {"role": "system", "content": _TITLE_PROMPT.format(what="conversation", names="proper names")},
            {"role": "user", "content": json.dumps({"user": excerpt(question, 1200),
                "assistant": excerpt(answer, 1000)}, ensure_ascii=False)},
        ],
    }
    try:
        response = await asyncio.wait_for(proxy.forward(request, "/v1/chat/completions", "chat_title"), 90)
        if response.status_code != 200:
            raise ValueError(f"HTTP {response.status_code}")
        title = clean_title(json.loads(response.body)["choices"][0]["message"]["content"])
        if title:
            chat_store.set_title_if_empty(thread, title)
    except Exception as error:
        logger.warning("Could not summarize chat %s (%s)", thread, type(error).__name__)


async def generate_agent(task_id: str, model: str, question: str, answer: str):
    from . import db

    request = Request({"type": "http", "method": "POST", "path": "/v1/chat/completions",
                       "headers": [(b"x-onecat-agent-task-id", task_id.encode())]})
    request._json = {
        "model": model, "stream": False, "max_tokens": 1024,
        "chat_template_kwargs": _no_thinking_kwargs(),
        "messages": [
            {"role": "system", "content": _TITLE_PROMPT.format(what="task", names="file names or proper names")},
            {"role": "user", "content": f"Task: {excerpt(question, 1000)}\nResult: {excerpt(answer, 600)}"},
        ],
    }
    try:
        response = await asyncio.wait_for(proxy.forward(request, "/v1/chat/completions", "chat_title"), 90)
        if response.status_code != 200:
            raise ValueError(f"HTTP {response.status_code}")
        raw = json.loads(response.body)["choices"][0]["message"].get("content") or ""
        title = clean_title(raw)
        if not title:
            return
        record = db.get("agent_tasks", task_id)
        if record and not record.get("title_manual"):
            record["title"] = title
            record["title_generated"] = True
            db.put("agent_tasks", task_id, record)
    except Exception as error:
        logger.warning("Could not summarize agent task %s (%s)", task_id, type(error).__name__)


def schedule_agent(task_id: str, model: str | None = None):
    key = f"agent:{task_id}"
    if key in _pending:
        return
    from . import db

    record = db.get("agent_tasks", task_id)
    if not record or record.get("title_generated") or record.get("title_manual"):
        return
    alias = model or record.get("model")
    if not alias:
        return
    items = record.get("items") or []
    first_user = next((it for it in items if it.get("type") == "userMessage"), None)
    if not first_user:
        return
    raw_q = (first_user.get("text") or "").strip()
    question = re.sub(
        r"\n*(?:已粘贴并保存到工作区的图片文件（请使用 read_image 工具查看图片内容）：|"
        r"Attached image files saved in workspace \(use read_image to inspect them\):)"
        r"(?:\n-\s*[^\n]+)+",
        "",
        raw_q,
    ).strip()
    if not question and first_user.get("attachments"):
        question = "图片任务"
    if not question:
        return
    answer = next(
        (it.get("text") for it in reversed(items) if it.get("type") == "agentMessage" and it.get("text")),
        "",
    )
    if not answer:
        tools = [it.get("command") for it in items if it.get("type") == "commandExecution" and it.get("command")]
        answer = "; ".join(tools[:4])
    task = asyncio.create_task(generate_agent(task_id, alias, question, answer))
    _pending[key] = task
    task.add_done_callback(lambda _: _pending.pop(key, None))


def schedule(thread, model=None):
    if thread in _pending:
        return
    current = chat_store.get_chat_thread(thread)
    if current is None or current["title"]:
        return
    alias = model or current["modelId"]
    if not alias:
        return
    history = chat_store.list_chat_messages(thread)
    users = {m["id"]: user_text(m) or "(image)" for m in history if m["role"] == "user"}
    question = None
    for message in history:
        if message["role"] == "user":
            question = users[message["id"]]
        elif message["role"] == "assistant" and (message.get("metadata") or {}).get("generation_state") == "completed":
            question = users.get(message.get("parentId"), question)
            if question is None:
                continue
            task = asyncio.create_task(generate(thread, alias, question, user_text(message)))
            _pending[thread] = task
            task.add_done_callback(lambda _: _pending.pop(thread, None))
            return


async def read(thread):
    current = chat_store.get_chat_thread(thread)
    if current is None:
        raise HTTPException(404, "Conversation not found")
    if current["title"]:
        return {"title": current["title"]}
    # Also resumes a summary interrupted by a manager restart.
    schedule(thread)
    task = _pending.get(thread)
    if task:
        await asyncio.shield(task)
    saved = chat_store.get_chat_thread(thread)
    return {"title": saved["title"] if saved else ""}


async def shutdown():
    jobs = list(_pending.values())
    for job in jobs:
        job.cancel()
    if jobs:
        await asyncio.gather(*jobs, return_exceptions=True)
