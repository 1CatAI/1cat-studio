# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import asyncio
import json

import httpx
import pytest
from fastapi import HTTPException

from onecat import chat_runs, chat_store, db, model_controls
from onecat_tests.test_chat_runs import fixture, thread
from onecat_tests.test_agent import project as project, model as model, require_runtime, FakeStream


@pytest.fixture
def profile(tmp_path):
    (tmp_path / "config.json").write_text("{}")
    (tmp_path / "chat_template.jinja").write_text("""
{% if enable_thinking %}
{% set resolved_reasoning_effort = reasoning_effort|default('xhigh') %}
{% if resolved_reasoning_effort not in ('xhigh', 'medium', 'low') %}
{{ raise_exception('unsupported') }}
{% endif %}
{% endif %}
""")
    return {"name": "custom preset", "model_path": str(tmp_path), "served_model_name": "local"}


def test_muse_effort_map_requires_a_real_level(profile, tmp_path):
    (tmp_path / "chat_template.jinja").write_text("""
{%- set reasoning_effort = reasoning_effort | default('xhigh', true) -%}
{%- set reasoning_effort_map = {'low': 8, 'medium': 32, 'high': 256, 'xhigh': 512} -%}
""")
    support = model_controls.thinking_support(profile)
    assert support["supported"] and support["required"]
    assert support["efforts"] == ["low", "medium", "high", "xhigh"]
    assert support["default_effort"] == "xhigh"
    assert model_controls.thinking_kwargs(profile, True) == {"reasoning_effort": "xhigh"}
    assert model_controls.thinking_kwargs(profile, False) == {"reasoning_effort": "low"}
    for level in support["efforts"]:
        assert model_controls.thinking_kwargs(profile, True, level) == {"reasoning_effort": level}
    with pytest.raises(HTTPException):
        model_controls.thinking_kwargs(profile, True, "none")


def test_native_template_levels_and_toggle_only_models(profile, tmp_path):
    support = model_controls.thinking_support(profile)
    assert support["efforts"] == ["low", "medium", "xhigh"]
    assert not support["required"]
    assert support["default_effort"] == "xhigh"
    assert model_controls.thinking_kwargs(profile, True, "low") == {
        "enable_thinking": True,
        "reasoning_effort": "low",
    }
    # "high" is not silently sent to a template which explicitly rejects it.
    with pytest.raises(HTTPException):
        model_controls.thinking_kwargs(profile, True, "high")
    assert model_controls.thinking_kwargs(profile, False, "xhigh") == {"enable_thinking": False}
    (tmp_path / "chat_template.jinja").write_text("{% if enable_thinking %}plain toggle{% endif %}")
    assert model_controls.thinking_support(profile)["efforts"] == []
    assert model_controls.thinking_kwargs(profile, True) == {"enable_thinking": True}


def test_preserve_thinking_is_off_only_for_thinking_with_a_template_that_knows_it(profile, tmp_path):
    (tmp_path / "chat_template.jinja").write_text(
        "{% if enable_thinking %}<think>{% endif %}"
        "{% if preserve_thinking is undefined or preserve_thinking %}keep{% endif %}"
    )
    assert model_controls.thinking_kwargs(profile, True) == {
        "enable_thinking": True,
        "preserve_thinking": False,
    }
    # With thinking off, past answers render like the prompt that generated them.
    assert model_controls.thinking_kwargs(profile, False) == {"enable_thinking": False}


def test_picker_and_loading_identity_use_registered_repository(client, profile, monkeypatch):
    from onecat import engine

    db.put(
        "models",
        "model",
        {
            "id": "model",
            "state": "downloaded",
            "name": "Qwen3.8-27B-NVFP4",
            "path": profile["model_path"],
            "repo_id": "unsloth/Qwen3.8-27B-NVFP4",
            "source": "modelscope",
        },
    )
    db.put("profiles", "preset", {"id": "preset", **profile})
    before = db.all_records("models")
    item = client.get("/api/inference/models").json()["items"][0]
    assert item["repo_id"] == "unsloth/Qwen3.8-27B-NVFP4"
    monkeypatch.setattr(engine, "status", lambda: {"state": "loading", "profile": profile})
    current = client.get("/api/inference/status").json()["model"]
    assert current["repo_id"] == item["repo_id"]
    assert current["name"] == item["name"]
    assert db.all_records("models") == before  # Labels do not alter launch/catalog records.


@pytest.mark.asyncio
async def test_chat_strength_reaches_inference_and_persists(profile, monkeypatch):
    db.put("engine", "active", {"state": "ready", "profile": profile})
    calls = fixture(monkeypatch, length=1)
    tid = thread()
    messages = chat_store.list_chat_messages(tid)
    settings = {"thinking": True, "thinking_effort": "medium"}
    chat_runs.start(
        tid,
        {
            "message_id": "answer",
            "request": {"model": "local", "messages": []},
            "messages": messages,
            "expected_message_ids": [m["id"] for m in messages],
            "settings": settings,
        },
    )
    await asyncio.wait_for(chat_runs._tasks[tid], 5)
    assert calls[0]["chat_template_kwargs"] == {
        "enable_thinking": True,
        "reasoning_effort": "medium",
    }
    assert chat_store.get_chat_thread(tid)["settings"]["thinking_effort"] == "medium"


@pytest.mark.asyncio
async def test_agent_strength_reaches_model_and_survives_continue(
    profile, project, model, monkeypatch, tmp_path  # noqa: F811 - shared pytest fixtures
):
    from onecat.agent import tasks

    require_runtime()
    model["profile"].update(profile)
    db.put("engine", "active", model)
    seen = []

    async def fake(request):
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            stream=FakeStream(
                {"choices": [{"delta": {"content": "Done"}, "finish_reason": "stop"}]}
            ),
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(fake), **kw)
    )
    task = tasks.start(
        project["id"], "hello", "strength-first", thinking=True, thinking_effort="low"
    )
    await asyncio.wait_for(tasks.workers[task["id"]], 30)
    assert tasks.get(task["id"])["state"] == "completed"
    assert seen[-1]["chat_template_kwargs"] == {"enable_thinking": True, "reasoning_effort": "low"}
    tasks.start(project["id"], "continue", "strength-next", task_id=task["id"])
    await asyncio.wait_for(tasks.workers[task["id"]], 30)
    assert tasks.get(task["id"])["thinking_effort"] == "low"
    assert seen[-1]["chat_template_kwargs"]["reasoning_effort"] == "low"
    # A retry is still the same turn; changing its strength is a conflicting request.
    assert (
        tasks.start(project["id"], "hello", "strength-first", thinking=True, thinking_effort="low")[
            "id"
        ]
        == task["id"]
    )
    with pytest.raises(HTTPException):
        tasks.start(
            project["id"], "hello", "strength-first", thinking=True, thinking_effort="medium"
        )
    # Continuing on a toggle-only model must not retain an unsupported level.
    (tmp_path / "chat_template.jinja").write_text("{% if enable_thinking %}plain toggle{% endif %}")
    tasks.start(project["id"], "continue on this model", "strength-toggle", task_id=task["id"])
    await asyncio.wait_for(tasks.workers[task["id"]], 30)
    assert tasks.get(task["id"])["thinking_effort"] is None
    assert seen[-1]["chat_template_kwargs"] == {"enable_thinking": True}


def test_normalize_api_reasoning_effort_across_templates(tmp_path):
    # 1. Qwen4-style enable_thinking template accepting ('xhigh', 'high', 'low', 'off')
    qwen4_dir = tmp_path / "qwen4"
    qwen4_dir.mkdir()
    (qwen4_dir / "chat_template.jinja").write_text(
        "{% set enable_thinking = enable_thinking | default(none) %}\n"
        "{% if reasoning_effort not in ('xhigh', 'high', 'low', 'off') %}\n"
        "{{ raise_exception('unsupported') }}\n{% endif %}\n"
    )
    qwen4 = {"model_path": str(qwen4_dir), "served_model_name": "Qwen4-35B-A3B-NVFP4"}

    for disable in ("none", "off", "disabled", "OFF"):
        body = {"model": "Qwen4-35B-A3B-NVFP4", "reasoning_effort": disable}
        model_controls.normalize_api_reasoning_effort(qwen4, body)
        assert "reasoning_effort" not in body
        assert body["chat_template_kwargs"] == {"enable_thinking": False}

    for src, expected in (
        ("minimal", "low"),
        ("low", "low"),
        ("medium", "high"),
        ("high", "high"),
        ("xhigh", "xhigh"),
        ("max", "xhigh"),
    ):
        body = {"model": "Qwen4-35B-A3B-NVFP4", "reasoning_effort": src}
        model_controls.normalize_api_reasoning_effort(qwen4, body)
        assert body["reasoning_effort"] == expected
        assert "chat_template_kwargs" not in body

    unknown = {"model": "Qwen4-35B-A3B-NVFP4", "reasoning_effort": "bogus"}
    model_controls.normalize_api_reasoning_effort(qwen4, unknown)
    assert unknown["reasoning_effort"] == "bogus"

    # 2. reasoning_effort-mode template (e.g. Inkling-2-Mini Loop)
    inkling_dir = tmp_path / "inkling"
    inkling_dir.mkdir()
    (inkling_dir / "chat_template.jinja").write_text(
        "{% set effort_map = {'none': 0, 'low': 1, 'high': 2, 'xhigh': 3} %}\n"
    )
    inkling = {"model_path": str(inkling_dir), "served_model_name": "Inkling-2-Mini"}
    for disable in ("none", "off", "disabled"):
        body = {"model": "Inkling-2-Mini", "reasoning_effort": disable}
        model_controls.normalize_api_reasoning_effort(inkling, body)
        assert body["reasoning_effort"] == "none"
        assert "chat_template_kwargs" not in body
    body = {"model": "Inkling-2-Mini", "reasoning_effort": "medium"}
    model_controls.normalize_api_reasoning_effort(inkling, body)
    assert body["reasoning_effort"] == "high"

    # 3. Non-thinking model maps non-OpenAI 'off' -> 'none' to avoid vLLM 422
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    (plain_dir / "chat_template.jinja").write_text("{{ messages[0].content }}")
    plain = {"model_path": str(plain_dir), "served_model_name": "plain"}
    body = {"model": "plain", "reasoning_effort": "off"}
    model_controls.normalize_api_reasoning_effort(plain, body)
    assert body["reasoning_effort"] == "none"


@pytest.mark.asyncio
async def test_api_proxy_normalizes_reasoning_effort_before_forwarding(tmp_path, monkeypatch):
    from starlette.requests import Request
    from onecat import proxy

    qwen4_dir = tmp_path / "qwen4_proxy"
    qwen4_dir.mkdir()
    (qwen4_dir / "chat_template.jinja").write_text(
        "{% set enable_thinking = enable_thinking | default(none) %}\n"
        "{% if reasoning_effort not in ('xhigh', 'high', 'low', 'off') %}\n"
        "{{ raise_exception('unsupported') }}\n{% endif %}\n"
    )
    prof = {"name": "Qwen4", "model_path": str(qwen4_dir), "served_model_name": "Qwen4-35B-A3B-NVFP4"}
    db.put(
        "engine",
        "active",
        {
            "state": "ready",
            "port": 46981,
            "api_key": "secret",
            "pid": 1,
            "process_created": 1.0,
            "profile_id": "p1",
            "profile": prof,
        },
    )
    forwarded = []
    original = httpx.AsyncClient

    async def handler(request):
        forwarded.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "cmpl-1",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1},
            },
        )

    monkeypatch.setattr(
        proxy.httpx,
        "AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs),
    )

    for payload in (
        {"model": "Qwen4-35B-A3B-NVFP4", "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "none"},
        {"model": "Qwen4-35B-A3B-NVFP4", "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "off"},
        {"model": "Qwen4-35B-A3B-NVFP4", "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "medium"},
    ):
        raw = json.dumps(payload).encode()
        sent = False

        async def receive(data=raw):
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": data}
            await asyncio.Event().wait()
            return {"type": "http.disconnect"}

        req = Request({"type": "http", "method": "POST", "headers": []}, receive)
        resp = await proxy.forward(req, "/v1/chat/completions", "api")
        assert resp.status_code == 200

    await asyncio.gather(*list(proxy.pending))
    assert "reasoning_effort" not in forwarded[0]
    assert forwarded[0]["chat_template_kwargs"] == {"enable_thinking": False}
    assert "reasoning_effort" not in forwarded[1]
    assert forwarded[1]["chat_template_kwargs"] == {"enable_thinking": False}
    assert forwarded[2]["reasoning_effort"] == "high"
