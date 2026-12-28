# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""OpenAI-compatible proxy with backend token timing and request-window telemetry."""

from __future__ import annotations

import asyncio
import json
import time

import httpx
from fastapi import HTTPException, Request
from starlette.background import BackgroundTask
from starlette.responses import JSONResponse, StreamingResponse

from . import db, engine, telemetry
from .decode_metrics import aggregator as decode_aggregator
from .request_metrics import (
    TokenTiming,
    engine_metrics,
    isolated_metrics,
    local_prefill_metrics,
    usage_cache,
)
from .schemas import DEFAULT_MAX_NUM_SEQS

pending: set[asyncio.Task] = set()
agent_pending: dict[str, set[asyncio.Task]] = {}


async def cancel_agent(task_id):
    tasks = list(agent_pending.get(task_id, ()))
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def track_agent(context):
    if not context:
        return lambda: None
    task_id, task = context["task_id"], asyncio.current_task()
    agent_pending.setdefault(task_id, set()).add(task)

    def release():
        owners = agent_pending.get(task_id)
        if owners is not None:
            owners.discard(task)
            if not owners:
                agent_pending.pop(task_id, None)
    return release


def _instance_model_names(inst: dict) -> list[str]:
    names: list[str] = []
    prof = inst.get("profile") or {}
    served = prof.get("served_model_name")
    if isinstance(served, str) and served:
        names.append(served)
    for spec in prof.get("lora_adapters") or []:
        if isinstance(spec, str) and "=" in spec:
            lora_name = spec.split("=", 1)[0].strip()
            if lora_name and lora_name not in names:
                names.append(lora_name)
    for lora_name in inst.get("loaded_loras") or []:
        if isinstance(lora_name, str) and lora_name and lora_name not in names:
            names.append(lora_name)
    return names


def _upstream_timeout(state: dict) -> httpx.Timeout:
    prof = state.get("profile") or {}
    raw_timeout = prof.get("request_timeout_s")
    try:
        req_timeout = int(raw_timeout) if raw_timeout is not None else 3000
    except (TypeError, ValueError):
        req_timeout = 3000
    return httpx.Timeout(max(3060, req_timeout + 60), connect=10)


def connection(
    *,
    model: str | None = None,
    instance_id: str | None = None,
    profile_id: str | None = None,
) -> tuple[str, dict, dict]:
    ready = engine.ready_instances()
    if not ready:
        state = engine.private_state()
        if state.get("state") != "ready":
            raise HTTPException(503, "No model is ready")
        ready = [state]
    state = None
    if instance_id:
        state = next((i for i in ready if engine.instance_id_of(i) == instance_id), None)
    if state is None and profile_id:
        state = next((i for i in ready if i.get("profile_id") == profile_id), None)
    if state is None and model:
        state = next(
            (i for i in ready if model in _instance_model_names(i)),
            None,
        )
        if state is None:
            aliases = [name for i in ready for name in _instance_model_names(i)]
            if len(aliases) == 1:
                raise HTTPException(404, f"The active model is {aliases[0]}")
            raise HTTPException(404, f"Active models are: {', '.join(aliases)}")
    if state is None:
        if instance_id or profile_id:
            raise HTTPException(503, "Requested model instance is not ready")
        active = engine.private_state()
        aid = engine.instance_id_of(active)
        state = next((i for i in ready if engine.instance_id_of(i) == aid), ready[0])
    if engine.is_instance_under_maintenance(state):
        raise HTTPException(503, "Model maintenance or calibration is in progress")
    base = f"http://127.0.0.1:{state['port']}"
    headers = {"Authorization": f"Bearer {state['api_key']}"} if state.get("api_key") else {}
    return base, headers, state


def instance_identity(state: dict) -> tuple:
    return (
        state.get("launch_id") or state.get("instance_id"),
        state.get("pid"),
        state.get("process_created"),
        state.get("profile_id"),
        state.get("port"),
    )


def begin(
    model: str,
    source: str,
    expected_port: int,
    *,
    expected_instance=None,
    agent_context: dict | None = None,
    instance_id: str | None = None,
    passthrough: bool = False,
) -> tuple[str, float]:
    id, now = db.uid(), time.time()
    iid = instance_id or (expected_instance[0] if expected_instance else None)
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        state = {}
        from_instances_bucket = False
        if iid:
            inst_row = conn.execute(
                "SELECT data FROM records WHERE bucket='engine_instances' AND id=?",
                (str(iid),),
            ).fetchone()
            if inst_row:
                state = json.loads(inst_row[0])
                from_instances_bucket = True
        if not state:
            rows = conn.execute(
                "SELECT data FROM records WHERE bucket='engine_instances'"
            ).fetchall()
            for (raw,) in rows:
                cand = json.loads(raw)
                if cand.get("port") == expected_port:
                    state = cand
                    iid = engine.instance_id_of(cand)
                    from_instances_bucket = True
                    break
        if not state:
            active = conn.execute(
                "SELECT data FROM records WHERE bucket='engine' AND id='active'"
            ).fetchone()
            state = json.loads(active[0]) if active else {}
        maint_row = conn.execute(
            "SELECT data FROM records WHERE bucket='engine' AND id='maintenance'"
        ).fetchone()
        maint = json.loads(maint_row[0]) if maint_row else None
        locked = engine.is_instance_under_maintenance(state, maint)
        if (
            locked
            or state.get("state") != "ready"
            or state.get("port") != expected_port
            or (
                expected_instance is not None
                and instance_identity(state) != tuple(expected_instance)
            )
        ):
            raise HTTPException(503, "Model maintenance is in progress; retry when ready")
        overlap = (
            conn.execute(
                "SELECT COUNT(*) FROM requests WHERE status IS NULL AND model=?",
                (model,),
            ).fetchone()[0]
            > 0
        )
        if overlap:
            conn.execute("UPDATE requests SET overlapped=1 WHERE status IS NULL AND model=?", (model,))
        # A new request can contaminate delayed Prometheus flushes from an
        # earlier completion even when their token streams never overlapped.
        # Only mark rows that are still awaiting /metrics harvesting, not rows
        # that already finished /metrics and are only waiting for power samples.
        conn.execute(
            "UPDATE requests SET metrics=json_set(metrics, '$.window_overlap', json('true')) "
            "WHERE status IS NOT NULL AND model=? AND ("
            "json_extract(metrics,'$.metrics_pending')=1 OR "
            "(json_extract(metrics,'$.metrics_pending') IS NULL AND json_extract(metrics,'$.pending')=1))",
            (model,),
        )
        context = agent_context or {}
        metrics = {"agent_engine": context.get("engine"), "agent_task_id": context.get("task_id"),
                   "swarm_id": context.get("swarm_id"), "queue_s": None, "queue_source": "studio_proxy"}
        conn.execute(
            "INSERT INTO requests(id,started,model,source,overlapped,metrics) VALUES(?,?,?,?,?,?)",
            (id, now, model, source, int(overlap), json.dumps(metrics)),
        )
    if from_instances_bucket and iid:
        db.patch("engine_instances", str(iid), {"last_request_at": now})
    if engine.instance_id_of(engine.private_state()) == engine.instance_id_of(state):
        db.patch("engine", "active", {"last_request_at": now})
    context = agent_context or {}
    bucket = context.get("engine") if source == "agent" else source
    if bucket not in {"dsh", "pi", "codex"}:
        bucket = "chat" if source in {"studio", "chat_title"} else "api"
    decode_aggregator.begin(
        id,
        source=source,
        bucket=bucket,
        task_id=context.get("task_id"),
        capacity=int(state.get("profile", {}).get("max_num_seqs") or DEFAULT_MAX_NUM_SEQS),
        passthrough=passthrough,
        instance_key=str(iid or expected_port),
    )
    return id, now


def finish(
    id: str,
    started: float,
    status: int,
    usage: dict,
    first: float | None,
    error=None,
    *,
    elapsed=None,
    metrics=None,
):
    context = metrics if metrics is not None else {}
    queue_s = decode_aggregator.queue_seconds(id)
    if queue_s is not None and context.get("queue_s") is None:
        context["queue_s"] = queue_s
        context["queue_source"] = "studio_proxy"
    decode_aggregator.finish(id, usage=usage)
    with db.connect() as conn:
        conn.execute(
            "UPDATE requests SET status=?,elapsed=?,ttft=?,prompt_tokens=?,completion_tokens=?,error=?,metrics=? WHERE id=?",
            (
                status,
                elapsed if elapsed is not None else time.time() - started,
                first,
                usage.get("prompt_tokens"),
                usage.get("completion_tokens"),
                str(error)[:500] if error else None,
                json.dumps({**context, **usage_cache(usage)}),
                id,
            ),
        )


async def measurement_baseline(id, client, base, headers):
    with db.connect() as conn:
        unflushed = conn.execute(
            "SELECT 1 FROM requests WHERE id<>? AND ("
            "json_extract(metrics,'$.metrics_pending')=1 OR "
            "(json_extract(metrics,'$.metrics_pending') IS NULL AND json_extract(metrics,'$.pending')=1)"
            ") LIMIT 1",
            (id,),
        ).fetchone()
    return {} if unflushed else await engine_metrics(client, base, headers)


def schedule_measurements(id, base, headers, before, usage, state, start, end, status, result):
    task = asyncio.create_task(enrich(id, base, headers, before, usage, state, start, end, status, result))
    pending.add(task)
    task.add_done_callback(pending.discard)


async def enrich(id, base, headers, before, usage, state, start, end, status, result):
    """Metrics flush asynchronously in vLLM. Never delay token delivery to wait for them."""
    enrich_started = time.monotonic()
    result = {**result, **usage_cache(usage)}
    try:
        with db.connect() as conn:
            overlap = conn.execute("SELECT overlapped FROM requests WHERE id=?", (id,)).fetchone()
        result["concurrent"] = bool(overlap and overlap[0])
        # Harvest vLLM /metrics immediately BEFORE sleeping for GPU power samples so
        # rapid sequential Agent/Chat turns don't falsely contaminate each other.
        if status == 200 and before and not result["concurrent"] and result.get("single_sequence"):
            try:
                async with httpx.AsyncClient(trust_env=False) as client:
                    deadline = time.monotonic() + 3.5
                    while True:
                        after = await engine_metrics(client, base, headers)
                        count = after.get("request_decode_time_seconds_count", 0) - before.get(
                            "request_decode_time_seconds_count", 0
                        )
                        if count >= 1:
                            with db.connect() as conn:
                                row = conn.execute(
                                    "SELECT metrics FROM requests WHERE id=?", (id,)
                                ).fetchone()
                            contaminated = (
                                json.loads(row[0] or "{}").get("window_overlap", False) if row else True
                            )
                            if not contaminated:
                                result.update(isolated_metrics(before, after, usage))
                            else:
                                result["window_overlap"] = True
                            break
                        if time.monotonic() >= deadline or not after:
                            break
                        await asyncio.sleep(0.15)
            except (httpx.HTTPError, ValueError, KeyError):
                pass
        result["metrics_pending"] = False
        with db.connect() as conn:
            conn.execute(
                "UPDATE requests SET metrics=json_set(metrics, '$.metrics_pending', json('false')) WHERE id=?",
                (id,),
            )
        # Fallback for non-concurrent single-sequence requests when vLLM /metrics was
        # unavailable or overlapped between back-to-back turns: compute effective
        # uncached prefill speed from local TTFT and exact usage cached_tokens.
        if (
            status == 200
            and not result["concurrent"]
            and result.get("single_sequence")
            and result.get("prefill_tokens_s") is None
        ):
            result.update(
                local_prefill_metrics(
                    usage,
                    ttft_s=result.get("ttft_s"),
                    queue_s=result.get("queue_s"),
                    cached_tokens=result.get("cached_tokens"),
                )
            )
        # Wait for a GPU telemetry sample beyond the end so power integration covers both boundaries.
        remaining = telemetry.INTERVAL * 1.2 - (time.monotonic() - enrich_started)
        if remaining > 0:
            await asyncio.sleep(remaining)
        result.update(telemetry.request_energy(state["profile"].get("gpu_uuids", []), start, end))
    except (httpx.HTTPError, ValueError, KeyError):
        # Missing telemetry must not turn a successful model response into an error.
        pass
    finally:
        if result.get("concurrent"):
            result["prefill_reason"] = (
                "并发请求无法独立归因 / Concurrent requests cannot be attributed independently"
            )
        elif result.get("prefill_tokens_s") is None:
            result["prefill_reason"] = (
                "缓存计数缺失、全部命中或统计不可归因 / Missing cache counts, fully cached input or ambiguous engine statistics"
            )
        else:
            result["prefill_reason"] = None
        if result.get("decode_tokens_s") is not None:
            result["decode_reason"] = None
        result["metrics_pending"] = False
        result["pending"] = False
        with db.connect() as conn:
            conn.execute("UPDATE requests SET metrics=? WHERE id=?", (json.dumps(result), id))
        from .chat_metrics import commit

        await asyncio.to_thread(commit, id, result)


async def forward(request: Request, endpoint: str, source: str = "api"):
    context = getattr(request.state, "onecat_agent_context", None)
    if source in {"studio", "chat_title"} and not context:
        # Studio chat runs intentionally survive browser disconnection.
        return await _forward(request, endpoint, source)
    # While waiting for a capacity slot or upstream response headers there is
    # no StreamingResponse yet to observe disconnects. Cancel these calls too.
    await request.body()
    release = track_agent(context)
    generation = asyncio.create_task(_forward(request, endpoint, source))

    async def disconnected():
        while True:
            message = await request.receive()
            if message["type"] == "http.disconnect":
                return
            await asyncio.sleep(0)

    monitor = asyncio.create_task(disconnected())
    try:
        completed, _ = await asyncio.wait([generation, monitor], return_when=asyncio.FIRST_COMPLETED)
        if generation in completed:
            return await generation
        raise asyncio.CancelledError("Model client disconnected")
    finally:
        monitor.cancel()
        if not generation.done():
            generation.cancel()
        await asyncio.gather(generation, monitor, return_exceptions=True)
        release()


async def _forward(request: Request, endpoint: str, source: str):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(422, "Request body must be an object")
    agent_context = getattr(request.state, "onecat_agent_context", None)
    requested_model = body.get("model") if isinstance(body.get("model"), str) else None
    agent_instance_id = None
    if agent_context:
        source = "agent"
        identity = agent_context.get("engine_identity")
        if identity:
            agent_instance_id = identity[0]
    base, headers, state = connection(
        model=requested_model,
        instance_id=agent_instance_id,
    )
    if agent_context:
        identity = agent_context.get("engine_identity")
        if identity is not None and tuple(identity) != instance_identity(state):
            raise HTTPException(409, "模型实例已切换，请继续任务 / Model changed; resume the task")
    alias = state["profile"]["served_model_name"]
    valid_names = _instance_model_names(state)
    if body.get("model") not in valid_names:
        raise HTTPException(404, f"The active model is {alias}")
    if source == "api" and endpoint == "/v1/chat/completions":
        from .model_controls import normalize_api_reasoning_effort

        normalize_api_reasoning_effort(state["profile"], body)
    if source == "studio":
        from .attachments import prepare_messages
        from .chat_settings import normalize
        from .model_controls import sampling_for_request

        for key in ("temperature", "top_p", "top_k", "min_p", "presence_penalty", "frequency_penalty", "repetition_penalty"):
            body.pop(key, None)
        body.update(sampling_for_request(state["profile"], body.get("chat_template_kwargs")))
        body["messages"] = prepare_messages(body.get("messages", []), state["profile"])
        limit = normalize({k: body[k] for k in ("max_tokens", "max_tokens_mode") if k in body})
        body["max_tokens"] = limit["max_tokens"]
        body.pop("max_tokens_mode", None)
        # Omission delegates generation_config, chat-template and multimodal token
        # accounting to vLLM, which knows the actual remaining context budget.
        if body.get("max_tokens") is None:
            body.pop("max_tokens", None)
    if agent_context:
        from .agent import tasks as agent_tasks
        from .model_controls import sampling_for_request, thinking_kwargs

        run = agent_tasks.runs.get(agent_context["task_id"])
        if not run or run.cancel_requested or run.shutdown_requested:
            raise HTTPException(409, "Agent task is no longer running")
        body["chat_template_kwargs"] = {
            **(body.get("chat_template_kwargs") or {}),
            **thinking_kwargs(state["profile"], run.record.get("thinking"), run.record.get("thinking_effort")),
        }
        # Let local vLLM compute the exact remaining context budget (max_model_len - prompt_tokens)
        # instead of enforcing arbitrary harness-side output caps (e.g. 64K / 8K).
        body.pop("max_tokens", None)
        body.pop("max_completion_tokens", None)
        recommended = sampling_for_request(state["profile"], body.get("chat_template_kwargs"))
        if recommended:
            for key in ("temperature", "top_p", "top_k", "min_p", "presence_penalty", "frequency_penalty", "repetition_penalty"):
                body.pop(key, None)
            body.update(recommended)
    from .model_controls import needs_raw_think_tokens

    if needs_raw_think_tokens(state["profile"]):
        body.setdefault("skip_special_tokens", False)
        body.setdefault("spaces_between_special_tokens", False)
    stream = body.get("stream", False)
    requested_ids = body.get("return_token_ids", False)
    if stream:
        body["stream_options"] = {**(body.get("stream_options") or {}), "include_usage": True}
        body["return_token_ids"] = True
    id, started_wall = begin(
        alias,
        source,
        state["port"],
        expected_instance=instance_identity(state),
        agent_context=agent_context,
        instance_id=engine.instance_id_of(state) or None,
    )
    client = httpx.AsyncClient(timeout=_upstream_timeout(state), trust_env=False)
    before = {}
    started = time.monotonic()
    timing = TokenTiming(started)

    def record(status, usage, error=None):
        end = time.monotonic()
        timing_summary = timing.summary(usage)
        result = {
            **timing_summary,
            **usage_cache(usage),
            "elapsed_s": end - started,
            "model_name": state["profile"]["name"],
            "pending": True,
            "metrics_pending": True,
            "single_sequence": body.get("n", 1) == 1,
            **(
                {
                    "chat_thread_id": request.headers.get("X-Onecat-Thread-ID"),
                    "chat_message_id": request.headers.get("X-Onecat-Message-ID"),
                }
                if source == "studio"
                else {}
            ),
            "prefill_reason": (
                None
                if timing_summary.get("prefill_tokens_s") is not None
                else "等待可归因的服务端统计 / Awaiting attributable engine statistics"
            ),
            "decode_reason": None
            if timing_summary.get("decode_tokens_s")
            else "尚无完整 token 计数及有效时间区间 / Incomplete token counts or timing interval",
            "gpu_uuids": state["profile"].get("gpu_uuids", []),
            "agent_engine": agent_context.get("engine") if agent_context else None,
            "agent_task_id": agent_context.get("task_id") if agent_context else None,
            "swarm_id": agent_context.get("swarm_id") if agent_context else None,
            "queue_s": timing_summary.get("queue_s"),
            "endpoint": endpoint,
            "protocol_endpoint": endpoint,
        }
        if status != 200:
            result.update(
                {
                    "decode_tokens_s": None,
                    "prefill_tokens_s": None,
                    "decode_source": None,
                    "decode_reason": "请求取消或中断 / Cancelled or interrupted request",
                }
            )
        finish(
            id,
            started_wall,
            status,
            usage,
            result["ttft_s"],
            error,
            elapsed=end - started,
            metrics=result,
        )
        if agent_context and agent_context.get("task_id"):
            from .agent import tasks as agent_tasks

            run = agent_tasks.runs.get(agent_context["task_id"])
            if run:
                if hasattr(run, "finish_proxy_stream"):
                    run.finish_proxy_stream(id)
                run.record["model_calls"] = run.record.get("model_calls", 0) + 1
                totals = run.record.setdefault(
                    "usage",
                    {
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "cached_tokens": 0,
                        "missing_calls": 0,
                        "cache_missing_calls": 0,
                    },
                )
                if usage.get("prompt_tokens") is None or usage.get("completion_tokens") is None:
                    totals["missing_calls"] += 1
                else:
                    totals["input_tokens"] += usage["prompt_tokens"]
                    totals["output_tokens"] += usage["completion_tokens"]
                cached = usage_cache(usage).get("cached_tokens")
                if cached is None:
                    totals["cache_missing_calls"] += 1
                else:
                    totals["cached_tokens"] += cached
                task_metrics = run.record.setdefault(
                    "metrics",
                    {"llm_s": 0, "tool_s": 0, "tool_calls": 0, "ttft_s": 0, "ttft_count": 0, "decode_s": 0, "decode_tokens": 0, "decode_calls": 0},
                )
                task_metrics["llm_s"] += result.get("elapsed_s", 0)
                if result.get("ttft_s") is not None:
                    task_metrics["ttft_s"] += result["ttft_s"]
                    task_metrics["ttft_count"] += 1
                if result.get("decode_s"):
                    task_metrics["decode_s"] += result["decode_s"]
                    comp_toks = usage.get("completion_tokens")
                    if (
                        result.get("decode_source") == "engine_usage_timings"
                        and isinstance(comp_toks, int)
                        and comp_toks > 1
                    ):
                        decode_toks = comp_toks - 1
                    else:
                        decode_toks = max(0, timing.tokens - timing.first_tokens)
                    task_metrics["decode_tokens"] += decode_toks
                    task_metrics["decode_calls"] += 1
                remaining_snap = decode_aggregator.snapshot(2, agent_context["task_id"])
                run.record["decode_aggregate"] = remaining_snap
                current_live = run.record.get("live_metrics")
                if remaining_snap.get("active_requests", 0) == 0 or (
                    isinstance(current_live, dict) and current_live.get("request_id") == id
                ):
                    run.record["live_metrics"] = None
                run.emit(
                    {
                        "type": "usage",
                        "usage": dict(totals),
                        "model_calls": run.record["model_calls"],
                        "metrics": task_metrics,
                        "decode_aggregate": remaining_snap,
                        "live_metrics": run.record.get("live_metrics"),
                    }
                )
        schedule_measurements(id, base, headers, before, usage, state, started, end, status, result)
        return result

    try:
        await decode_aggregator.wait_for_capacity(id)
        before = await measurement_baseline(id, client, base, headers)
        upstream = await client.send(
            client.build_request("POST", base + endpoint, json=body, headers=headers), stream=True
        )
    except (httpx.HTTPError, asyncio.CancelledError) as error:
        await client.aclose()
        record(499 if isinstance(error, asyncio.CancelledError) else 502, {}, error)
        if isinstance(error, asyncio.CancelledError):
            raise
        raise HTTPException(502, "The inference service could not be reached") from error
    if upstream.status_code >= 400 or not stream:
        recorded_non_stream = False
        try:
            content = await upstream.aread()
            try:
                data = json.loads(content)
            except ValueError:
                data = {"error": {"message": content.decode(errors="replace")[:1500]}}
            if not isinstance(data, dict):
                data = {"error": {"message": str(data)[:1500]}}
            record(upstream.status_code, data.get("usage") if isinstance(data.get("usage"), dict) else {}, data.get("error"))
            recorded_non_stream = True
            return JSONResponse(
                data, status_code=upstream.status_code, headers={"X-Request-ID": id}
            )
        except asyncio.CancelledError as error:
            if not recorded_non_stream:
                record(499, {}, error)
            raise
        except httpx.HTTPError as error:
            if not recorded_non_stream:
                record(502, {}, error)
            raise HTTPException(502, "The inference service could not be reached") from error
        except Exception as error:
            if not recorded_non_stream:
                record(502, {}, error)
            raise
        finally:
            await upstream.aclose()
            await client.aclose()

    stream_finalized = False

    async def ensure_stream_finalized():
        nonlocal stream_finalized
        if stream_finalized:
            return
        stream_finalized = True
        try:
            record(499, {}, None)
        finally:
            await upstream.aclose()
            await client.aclose()

    async def events():
        nonlocal stream_finalized
        release = track_agent(agent_context)
        usage, status, error = {}, 200, None
        done = False
        result = None
        last_live = 0.0
        last_aggregate = 0.0
        live_update = None
        try:
            async for line in upstream.aiter_lines():
                if line.startswith("data:"):
                    raw = line[5:].strip()
                    if raw == "[DONE]":
                        done = True
                        break
                    try:
                        event = json.loads(raw)
                        if event.get("error"):
                            status, error = 502, event["error"]
                        if event.get("usage"):
                            usage = event["usage"]
                        now = time.monotonic()
                        timing.observe(event, now)
                        decode_aggregator.observe(id, event, now)
                        if agent_context and agent_context.get("task_id"):
                            from .agent import tasks as agent_tasks

                            run = agent_tasks.runs.get(agent_context["task_id"])
                            if run and hasattr(run, "ingest_proxy_delta"):
                                choices = event.get("choices") or []
                                if choices and isinstance(choices[0], dict):
                                    delta = choices[0].get("delta")
                                    if isinstance(delta, dict):
                                        run.ingest_proxy_delta(id, delta)
                            if run and now - last_aggregate >= 0.12:
                                last_aggregate = now
                                run.record["decode_aggregate"] = decode_aggregator.snapshot(
                                    2, agent_context["task_id"]
                                )
                                live_snap = timing.live(now)
                                live_snap["request_id"] = id
                                run.record["live_metrics"] = live_snap
                                run.emit(
                                    {
                                        "type": "decode_aggregate",
                                        "decode_aggregate": run.record["decode_aggregate"],
                                        "live_metrics": run.record["live_metrics"],
                                    }
                                )
                        if source == "studio" and now - last_live >= 0.25 and status == 200:
                            live_update = {
                                "onecat_live_metrics": timing.live(now),
                                "request_id": id,
                            }
                            last_live = now
                        if not requested_ids:
                            for choice in event.get("choices", []):
                                choice.pop("token_ids", None)
                            event.pop("prompt_token_ids", None)
                            line = "data: " + json.dumps(event, ensure_ascii=False)
                    except ValueError:
                        pass
                yield (line + "\n").encode()
                # Insert only between complete SSE events; never split upstream
                # data lines or modify the OpenAI-compatible API stream.
                if not line and live_update is not None:
                    yield ("data: " + json.dumps(live_update) + "\n\n").encode()
                    live_update = None
            if not done and status == 200:
                status, error = 502, "Inference stream ended before completion"
                yield b'data: {"error":{"message":"Inference stream disconnected (engine exited or OOM)","type":"server_error","code":"engine_disconnected"}}\n\n'
        except asyncio.CancelledError:
            status = 499
            raise
        except httpx.HTTPError as exc:
            status, error = 502, str(exc)
            yield b'data: {"error":{"message":"Inference stream disconnected (upstream error)","type":"server_error","code":"engine_disconnected"}}\n\n'
        finally:
            stream_finalized = True
            result = record(status, usage, error)
            await upstream.aclose()
            await client.aclose()
            release()
        if source == "studio":
            yield (
                "data: " + json.dumps({"onecat_metrics": result, "request_id": id}) + "\n\n"
            ).encode()
        yield b"data: [DONE]\n\n"

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        background=BackgroundTask(ensure_stream_finalized),
        headers={
            "X-Request-ID": id,
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


def _normalize_protocol_usage(raw_usage: dict) -> dict:
    """Normalize Anthropic / Responses usage payloads into Studio's request-history schema."""
    if not isinstance(raw_usage, dict):
        return {}
    if "prompt_tokens" in raw_usage or "completion_tokens" in raw_usage:
        return dict(raw_usage)
    if "input_tokens" in raw_usage or "output_tokens" in raw_usage:
        in_tok = raw_usage.get("input_tokens")
        out_tok = raw_usage.get("output_tokens")
        anth_cached = raw_usage.get("cache_read_input_tokens")
        in_details = raw_usage.get("input_tokens_details")
        resp_cached = in_details.get("cached_tokens") if isinstance(in_details, dict) else None
        if isinstance(anth_cached, int) and isinstance(in_tok, int):
            total_prompt = in_tok + anth_cached
            return {
                "prompt_tokens": total_prompt,
                "completion_tokens": out_tok if isinstance(out_tok, int) else 0,
                "prompt_tokens_details": {"cached_tokens": anth_cached},
                **raw_usage,
            }
        if isinstance(in_tok, int):
            norm = {
                "prompt_tokens": in_tok,
                "completion_tokens": out_tok if isinstance(out_tok, int) else 0,
                **raw_usage,
            }
            if isinstance(resp_cached, int):
                norm["prompt_tokens_details"] = {"cached_tokens": resp_cached}
            return norm
        if isinstance(out_tok, int):
            return {"completion_tokens": out_tok, **raw_usage}
    return dict(raw_usage)


def _is_passthrough_delta_event(ev: dict) -> bool:
    ev_type = ev.get("type")
    if ev_type == "content_block_delta":
        delta = ev.get("delta")
        if isinstance(delta, dict):
            if delta.get("type") == "signature_delta":
                return False
            return bool(
                delta.get("text")
                or delta.get("thinking")
                or delta.get("partial_json")
            )
        return True
    if ev_type in {
        "response.output_text.delta",
        "response.reasoning_text.delta",
        "response.reasoning_summary_text.delta",
        "response.function_call_arguments.delta",
        "response.refusal.delta",
    }:
        return ev.get("delta") != ""
    return False


def _merge_usage(target: dict, update: dict | None) -> None:
    if not isinstance(update, dict):
        return
    for key, value in update.items():
        if value is not None:
            target[key] = value


async def forward_passthrough(request: Request, endpoint: str, source: str = "api"):
    """Forward Anthropic Messages, Responses, Count-Tokens, and Embeddings with multi-model routing."""
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(422, "Request body must be an object")
    agent_context = getattr(request.state, "onecat_agent_context", None)
    requested_model = body.get("model") if isinstance(body.get("model"), str) else None
    agent_instance_id = None
    if agent_context:
        source = "agent"
        identity = agent_context.get("engine_identity")
        if identity:
            agent_instance_id = identity[0]
    ready = engine.ready_instances()
    try:
        base, headers, state = connection(
            model=requested_model,
            instance_id=agent_instance_id,
        )
    except HTTPException as exc:
        # When exactly one model is serving, tolerate Claude Code sub-model aliases (e.g. haiku)
        # on /v1/messages* so title/compaction helpers route smoothly to the active local model.
        if exc.status_code == 404 and endpoint.startswith("/v1/messages") and len(ready) == 1:
            base, headers, state = connection(model=None)
        else:
            raise
    alias = state["profile"]["served_model_name"]
    upstream_headers = dict(headers)
    for h_name in ("anthropic-version", "anthropic-beta"):
        val = request.headers.get(h_name)
        if val:
            upstream_headers[h_name] = val

    # Lightweight token-counting endpoint skips request-history accounting.
    if endpoint.endswith("/count_tokens"):
        async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10), trust_env=False) as client:
            try:
                resp = await client.post(base + endpoint, json=body, headers=upstream_headers)
            except httpx.HTTPError as error:
                raise HTTPException(502, "The inference service could not be reached") from error
            try:
                data = resp.json()
            except ValueError:
                data = {"error": {"message": resp.text[:1500]}}
            return JSONResponse(data, status_code=resp.status_code)

    stream = bool(body.get("stream", False)) and endpoint != "/v1/embeddings"
    id, started_wall = begin(
        alias,
        source,
        state["port"],
        expected_instance=instance_identity(state),
        agent_context=agent_context,
        instance_id=engine.instance_id_of(state) or None,
        passthrough=True,
    )
    client = httpx.AsyncClient(timeout=_upstream_timeout(state), trust_env=False)
    started = time.monotonic()

    def record_simple(
        status_code: int,
        raw_usage: dict,
        first_at: float | None,
        err=None,
        *,
        last_at: float | None = None,
        stream_chunks: int = 0,
    ):
        end = time.monotonic()
        elapsed = max(0.0, end - started)
        norm_usage = _normalize_protocol_usage(raw_usage)
        cache_info = usage_cache(norm_usage)
        if first_at is not None:
            ttft = max(0.0, first_at - started)
        elif not stream and status_code == 200 and elapsed > 0:
            ttft = elapsed
        else:
            ttft = None

        prompt_tokens = norm_usage.get("prompt_tokens")
        output_tokens = norm_usage.get("completion_tokens")
        cached_val = cache_info.get("cached_tokens")
        cached_int = cached_val if isinstance(cached_val, int) else 0

        decode_s: float | None = None
        decode_tokens_s: float | None = None
        decode_source: str | None = None
        prefill_s: float | None = None
        prefill_tokens_s: float | None = None
        prefill_source: str | None = None
        uncached_prompt_tokens: int | None = None

        if status_code == 200:
            if isinstance(output_tokens, int) and output_tokens > 0:
                if stream:
                    if first_at is not None and end > first_at:
                        decode_s = end - first_at
                        decode_tokens_s = output_tokens / max(1e-6, decode_s)
                        decode_source = "local_token_stream"
                elif elapsed > 0:
                    decode_s = elapsed
                    decode_tokens_s = output_tokens / max(1e-6, elapsed)
                    decode_source = "local_token_stream"
            if ttft is not None and ttft > 0 and isinstance(prompt_tokens, int):
                uncached_input_tokens = max(0, prompt_tokens - cached_int)
                uncached_prompt_tokens = uncached_input_tokens
                if uncached_input_tokens > 0:
                    prefill_s = ttft
                    prefill_tokens_s = uncached_input_tokens / ttft
                    prefill_source = "local_token_stream"

        result = {
            "ttft_s": ttft,
            "ttft_source": "local_token_stream" if ttft is not None else None,
            "decode_s": decode_s,
            "decode_tokens_s": decode_tokens_s,
            "decode_source": decode_source,
            "decode_reason": (
                None
                if decode_tokens_s is not None
                else (
                    "请求取消或中断 / Cancelled or interrupted request"
                    if status_code != 200
                    else "尚无完整 token 计数及有效时间区间 / Incomplete token counts or timing interval"
                )
            ),
            "prefill_s": prefill_s,
            "prefill_tokens_s": prefill_tokens_s,
            "prefill_source": prefill_source,
            "prefill_reason": (
                None
                if prefill_tokens_s is not None
                else (
                    "请求取消或中断 / Cancelled or interrupted request"
                    if status_code != 200
                    else "缓存计数缺失、全部命中或统计不可归因 / Missing cache counts, fully cached input or ambiguous engine statistics"
                )
            ),
            **(
                {"uncached_prompt_tokens": uncached_prompt_tokens}
                if uncached_prompt_tokens is not None
                else {}
            ),
            **cache_info,
            "elapsed_s": elapsed,
            "model_name": state["profile"]["name"],
            "pending": False,
            "metrics_pending": False,
            "single_sequence": True,
            "gpu_uuids": state["profile"].get("gpu_uuids", []),
            "endpoint": endpoint,
            "protocol_endpoint": endpoint,
            **({"stream_chunks": stream_chunks} if stream else {}),
            **(
                {"last_delta_s": max(0.0, last_at - started)}
                if (stream and last_at is not None)
                else {}
            ),
            **(
                {
                    "agent_engine": agent_context.get("engine"),
                    "agent_task_id": agent_context.get("task_id"),
                    "swarm_id": agent_context.get("swarm_id"),
                }
                if agent_context
                else {}
            ),
        }
        finish(
            id,
            started_wall,
            status_code,
            norm_usage,
            ttft,
            err,
            elapsed=elapsed,
            metrics=result,
        )

    try:
        await decode_aggregator.wait_for_capacity(id)
        upstream = await client.send(
            client.build_request("POST", base + endpoint, json=body, headers=upstream_headers),
            stream=True,
        )
    except (httpx.HTTPError, asyncio.CancelledError) as error:
        await client.aclose()
        record_simple(499 if isinstance(error, asyncio.CancelledError) else 502, {}, None, error)
        if isinstance(error, asyncio.CancelledError):
            raise
        raise HTTPException(502, "The inference service could not be reached") from error

    if upstream.status_code >= 400 or not stream:
        recorded_pt = False
        try:
            content = await upstream.aread()
            try:
                data = json.loads(content)
            except ValueError:
                data = {"error": {"message": content.decode(errors="replace")[:1500]}}
            if not isinstance(data, dict):
                data = {"error": {"message": str(data)[:1500]}}
            record_simple(
                upstream.status_code,
                data.get("usage") if isinstance(data.get("usage"), dict) else {},
                None,
                data.get("error"),
            )
            recorded_pt = True
            return JSONResponse(data, status_code=upstream.status_code, headers={"X-Request-ID": id})
        except asyncio.CancelledError as error:
            if not recorded_pt:
                record_simple(499, {}, None, error)
            raise
        except httpx.HTTPError as error:
            if not recorded_pt:
                record_simple(502, {}, None, error)
            raise HTTPException(502, "The inference service could not be reached") from error
        except Exception as error:
            if not recorded_pt:
                record_simple(502, {}, None, error)
            raise
        finally:
            decode_aggregator.finish(id)
            await upstream.aclose()
            await client.aclose()

    pt_finalized = False

    async def ensure_pt_finalized():
        nonlocal pt_finalized
        if pt_finalized:
            return
        pt_finalized = True
        try:
            record_simple(499, {}, None, None)
        finally:
            decode_aggregator.finish(id)
            await upstream.aclose()
            await client.aclose()

    async def passthrough_events():
        nonlocal pt_finalized
        release = track_agent(agent_context)
        usage: dict = {}
        first_at: float | None = None
        last_at: float | None = None
        stream_chunks = 0
        status_code = upstream.status_code
        err = None
        try:
            async for line in upstream.aiter_lines():
                if line.startswith("data:"):
                    raw = line[5:].strip()
                    if raw and raw != "[DONE]":
                        try:
                            ev = json.loads(raw)
                            if isinstance(ev, dict):
                                if ev.get("type") == "error" or ev.get("error"):
                                    status_code = 502
                                    err = ev.get("error") or ev
                                if _is_passthrough_delta_event(ev):
                                    now = time.monotonic()
                                    if first_at is None:
                                        first_at = now
                                    last_at = now
                                    stream_chunks += 1
                                    decode_aggregator.observe_passthrough(id, 1, now=now)
                                if isinstance(ev.get("message"), dict):
                                    _merge_usage(usage, ev["message"].get("usage"))
                                _merge_usage(usage, ev.get("usage"))
                                if isinstance(ev.get("response"), dict):
                                    _merge_usage(usage, ev["response"].get("usage"))
                                reported_out = (
                                    usage.get("output_tokens")
                                    if isinstance(usage.get("output_tokens"), int)
                                    else usage.get("completion_tokens")
                                )
                                if isinstance(reported_out, int) and reported_out > 0:
                                    decode_aggregator.observe_passthrough(
                                        id,
                                        exact_total=reported_out,
                                        now=time.monotonic(),
                                    )
                        except ValueError:
                            pass
                yield (line + "\n").encode()
        except asyncio.CancelledError:
            status_code = 499
            raise
        except httpx.HTTPError as exc:
            status_code, err = 502, str(exc)
            err_payload = json.dumps(
                {
                    "type": "error",
                    "error": {
                        "type": "api_error",
                        "message": "Inference stream disconnected (upstream error)",
                    },
                }
            )
            yield f"event: error\ndata: {err_payload}\n\n".encode()
        finally:
            pt_finalized = True
            try:
                record_simple(
                    status_code,
                    usage,
                    first_at,
                    err,
                    last_at=last_at,
                    stream_chunks=stream_chunks,
                )
            finally:
                decode_aggregator.finish(id)
                await upstream.aclose()
                await client.aclose()
                release()

    return StreamingResponse(
        passthrough_events(),
        media_type="text/event-stream",
        background=BackgroundTask(ensure_pt_finalized),
        headers={
            "X-Request-ID": id,
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


async def forward_lora_control(request: Request, endpoint: str):
    """Forward /v1/load_lora_adapter and /v1/unload_lora_adapter and keep Studio's LoRA registry synced."""
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(422, "Request body must be an object")
    requested_model = body.get("model") if isinstance(body.get("model"), str) else None
    base, headers, state = connection(model=requested_model)
    async with httpx.AsyncClient(timeout=httpx.Timeout(120, connect=10), trust_env=False) as client:
        try:
            resp = await client.post(base + endpoint, json=body, headers=headers)
        except httpx.HTTPError as error:
            raise HTTPException(502, "The inference service could not be reached") from error
    try:
        data = resp.json()
    except ValueError:
        data = {"message": resp.text[:1500]} if resp.status_code < 400 else {"error": {"message": resp.text[:1500]}}
    if resp.status_code < 400:
        lora_name = str(body.get("lora_name") or "").strip()
        if lora_name:
            loaded = [n for n in (state.get("loaded_loras") or []) if isinstance(n, str)]
            if endpoint.endswith("/load_lora_adapter"):
                if lora_name not in loaded:
                    loaded.append(lora_name)
            elif endpoint.endswith("/unload_lora_adapter"):
                loaded = [n for n in loaded if n != lora_name]
            iid = engine.instance_id_of(state)
            if iid:
                db.patch("engine_instances", iid, {"loaded_loras": loaded})
            if engine.instance_id_of(engine.private_state()) == iid:
                db.patch("engine", "active", {"loaded_loras": loaded})
    return JSONResponse(data, status_code=resp.status_code)
