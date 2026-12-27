# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Process-local token-ID measurements and model-capacity admission queue.

Only requests admitted by Studio are counted. The FIFO uses the running model's
max_num_seqs, never PI's child-agent settings. Its queue time is measured at the
proxy boundary; it does not claim to measure vLLM's internal prefill scheduler.
"""
from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from dataclasses import dataclass, field
from threading import RLock

BUCKETS = ("dsh", "pi", "codex", "chat", "api")


@dataclass
class _Request:
    bucket: str
    task_id: str | None
    started: float
    capacity: int
    waiting: bool
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    loop: asyncio.AbstractEventLoop | None = None
    observed: int = 0
    decoded: int = 0
    first_batch: bool = True
    complete_ids: bool = True
    queue_s: float = 0.0
    finished: float | None = None
    last_output: float | None = None
    passthrough: bool = False
    instance_key: str = "default"

    def wake(self):
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(self.ready.set)
        else:
            self.ready.set()


class DecodeAggregator:
    def __init__(self, max_age_s=120.0):
        self.max_age_s = max_age_s
        self._lock = RLock()
        self._requests: dict[str, _Request] = {}
        self._samples: deque[tuple[float, str, int, int]] = deque()

    def reset(self):
        with self._lock:
            self._requests.clear()
            self._samples.clear()

    def _prune(self, now):
        cutoff = now - self.max_age_s
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.popleft()
        for key, request in list(self._requests.items()):
            if request.finished is not None and request.finished < cutoff:
                del self._requests[key]

    def begin(
        self,
        request_id,
        *,
        source,
        bucket,
        task_id=None,
        capacity=1,
        now=None,
        passthrough=False,
        instance_key="default",
    ):
        now = time.monotonic() if now is None else now
        ikey = str(instance_key or "default")
        with self._lock:
            self._prune(now)
            if request_id in self._requests:
                return self._requests[request_id].waiting
            running = sum(
                r.finished is None and not r.waiting and r.instance_key == ikey
                for r in self._requests.values()
            )
            request = _Request(
                bucket if bucket in BUCKETS else "api",
                task_id,
                now,
                max(1, capacity),
                running >= max(1, capacity),
                passthrough=bool(passthrough),
                instance_key=ikey,
            )
            try:
                request.loop = asyncio.get_running_loop()
            except RuntimeError:
                pass
            self._requests[request_id] = request
            if not request.waiting:
                request.ready.set()
            return request.waiting

    async def wait_for_capacity(self, request_id):
        request = self._requests[request_id]
        await request.ready.wait()
        if request.finished is not None:
            raise asyncio.CancelledError("Request ended while queued")

    @staticmethod
    def _token_ids(event):
        total, output, complete = 0, False, True
        for choice in event.get("choices", []):
            ids = choice.get("token_ids")
            delta = choice.get("delta") or {}
            has_text = bool(
                choice.get("text")
                or any(delta.get(k) for k in ("content", "reasoning_content", "reasoning"))
            )
            has_tool_calls = bool(delta.get("tool_calls"))
            if not (ids or has_text or has_tool_calls):
                continue
            # 1CatRT 2.1.0's incremental typewriter tool-call parser emits synthetic
            # structural frames (e.g. '{"' / tool header) with `token_ids: null` while
            # accounting for every real token on adjacent frames; do not let those
            # zero-token structural frames poison `complete_ids`.
            if not ids and has_tool_calls and not has_text:
                continue
            output = True
            if (choice.get("index", 0) != 0 or not isinstance(ids, list) or not ids
                    or any(type(token) is not int for token in ids)):
                complete = False
            elif complete:
                total += len(ids)
        return total, output, complete

    def observe(self, request_id, event, now=None):
        now = time.monotonic() if now is None else now
        count, output, complete = self._token_ids(event)
        with self._lock:
            request = self._requests.get(request_id)
            if request is None or request.finished is not None:
                return 0
            usage = event.get("usage") or {}
            if usage.get("completion_tokens") is not None and usage["completion_tokens"] != request.observed + count:
                request.complete_ids = False
                request.last_output = now
            if not output:
                return 0
            request.last_output = now
            request.complete_ids &= complete
            request.observed += count
            decoded = 0
            if request.first_batch:
                request.first_batch = False
            elif request.complete_ids:
                decoded = count
            if count:
                self._samples.append((now, request_id, count, decoded))
            request.decoded += decoded
            self._prune(now)
            return decoded

    def observe_passthrough(
        self,
        request_id,
        tokens: int = 1,
        *,
        exact_total: int | None = None,
        now=None,
    ):
        """Record live decode progress for SSE protocols without token_ids (Anthropic / Responses)."""
        now = time.monotonic() if now is None else now
        with self._lock:
            request = self._requests.get(request_id)
            if request is None or request.finished is not None:
                return 0
            request.passthrough = True
            if exact_total is not None:
                count = max(0, int(exact_total) - request.observed)
            else:
                count = max(0, int(tokens))
            if count <= 0:
                return 0
            request.last_output = now
            request.observed += count
            decoded = 0
            if request.first_batch:
                request.first_batch = False
                if exact_total is not None and count > 1:
                    decoded = count - 1
            else:
                decoded = count
            self._samples.append((now, request_id, count, decoded))
            request.decoded += decoded
            self._prune(now)
            return decoded

    def finish(self, request_id, *, usage=None, now=None):
        now = time.monotonic() if now is None else now
        with self._lock:
            request = self._requests.get(request_id)
            if not request or request.finished is not None:
                return
            if request.passthrough:
                comp = usage.get("completion_tokens") if isinstance(usage, dict) else None
                if isinstance(comp, int) and comp > request.observed:
                    extra = comp - request.observed
                    request.observed += extra
                    decoded = extra if not request.first_batch else max(0, extra - 1)
                    request.first_batch = False
                    request.last_output = now
                    self._samples.append((now, request_id, extra, decoded))
                    request.decoded += decoded
            elif usage and usage.get("completion_tokens") != request.observed:
                request.complete_ids = False
                request.last_output = now
            if request.waiting:
                request.queue_s = max(0, now - request.started)
            request.finished = now
            if request.waiting:
                request.wake()
            ikey = request.instance_key
            running = sum(
                r.finished is None and not r.waiting and r.instance_key == ikey
                for r in self._requests.values()
            )
            for queued in self._requests.values():
                if queued.finished is not None or not queued.waiting or queued.instance_key != ikey:
                    continue
                if running >= queued.capacity:
                    break
                queued.waiting = False
                queued.queue_s = max(0, now - queued.started)
                queued.wake()
                running += 1
            self._prune(now)

    def queue_seconds(self, request_id, now=None):
        now = time.monotonic() if now is None else now
        with self._lock:
            request = self._requests.get(request_id)
            if request is None:
                return None
            return max(0, now - request.started) if request.waiting and request.finished is None else request.queue_s

    def snapshot(self, window_s=2.0, task_id=None, now=None):
        now = time.monotonic() if now is None else now
        window_s = max(0.1, min(float(window_s), 60.0))
        with self._lock:
            self._prune(now)
            cutoff = now - window_s
            requests = {key: r for key, r in self._requests.items() if task_id is None or r.task_id == task_id}
            details = {key: {"decode_tokens": 0, "observed_tokens": 0,
                             "active_requests": 0, "waiting_requests": 0,
                             "quality": "idle", "decode_tokens_s": 0.0} for key in BUCKETS}
            quality_rank = {"idle": 0, "waiting_for_tokens": 1, "complete": 2,
                            "incomplete_token_ids": 3}
            for request in requests.values():
                detail = details[request.bucket]
                quality = "idle"
                if request.finished is None:
                    detail["waiting_requests" if request.waiting else "active_requests"] += 1
                if request.last_output is not None and request.last_output >= cutoff:
                    quality = (
                        "incomplete_token_ids"
                        if not request.complete_ids
                        else "complete"
                        if (request.decoded or (request.passthrough and request.finished is not None))
                        else "waiting_for_tokens"
                    )
                elif request.finished is None and not request.waiting:
                    quality = "waiting_for_tokens" if request.first_batch else "complete"
                if request.finished is None and not request.complete_ids:
                    quality = "incomplete_token_ids"
                # A request still in prefill has emitted no decode tokens; it
                # must not hide measured throughput from concurrent streams.
                if quality_rank[quality] > quality_rank[detail["quality"]]:
                    detail["quality"] = quality
            for at, request_id, observed, decoded in self._samples:
                if at >= cutoff and request_id in requests:
                    request = requests[request_id]
                    details[request.bucket]["observed_tokens"] += observed
                    if request.complete_ids:
                        details[request.bucket]["decode_tokens"] += decoded
            for detail in details.values():
                detail["decode_tokens_s"] = None if detail["quality"] in {"incomplete_token_ids", "waiting_for_tokens"} else detail["decode_tokens"] / window_s
            quality = max((d["quality"] for d in details.values()), key=quality_rank.__getitem__)
            total_tokens = sum(d["decode_tokens"] for d in details.values())
            rate = total_tokens / window_s if quality in {"complete", "idle"} else None
            reason = {"incomplete_token_ids": "缺少完整 token ID，聚合速率不可用 / Incomplete token IDs",
                      "waiting_for_tokens": "等待完整 token 流 / Waiting for token stream"}.get(quality)
            return {"at": time.time(), "window_s": window_s, "decode_tokens_s": rate,
                    "active_requests": sum(d["active_requests"] for d in details.values()),
                    "waiting_requests": sum(d["waiting_requests"] for d in details.values()),
                    "observed_tokens": sum(d["observed_tokens"] for d in details.values()),
                    "decode_tokens": total_tokens,
                    "buckets": {"total": rate, **{key: d["decode_tokens_s"] for key, d in details.items()}},
                    "bucket_details": details, "source": "local_token_stream",
                    "queue_source": "studio_proxy", "quality": quality, "reason": reason}


aggregator = DecodeAggregator()


class EngineMetricsRateTracker:
    """Lightweight fallback sampler for 1CatRT / vLLM `/metrics` when proxy stream has no live rate."""

    def __init__(self, max_age_s: float = 15.0):
        self._lock = RLock()
        self._by_port: dict[int, dict] = {}
        self._max_age_s = max_age_s

    def reset(self):
        with self._lock:
            self._by_port.clear()

    @staticmethod
    def _parse_prometheus_metrics(text: str) -> dict:
        vllm_gen: float | None = None
        onecat_gen: float | None = None
        onecat_gauge_tps: float | None = None
        vllm_running = 0
        onecat_running = 0
        vllm_waiting = 0
        onecat_waiting = 0
        for line in text.splitlines():
            if not line or line.startswith("#"):
                continue
            if not line.startswith(("vllm:", "onecat_")):
                continue
            parts = line.rsplit(" ", 1)
            if len(parts) != 2:
                continue
            metric = parts[0].split("{", 1)[0]
            try:
                val = float(parts[1])
            except ValueError:
                continue
            if not math.isfinite(val):
                continue
            if metric == "onecat_generation_tokens_total":
                onecat_gen = (onecat_gen or 0.0) + val
            elif metric == "onecat_decode_tokens_per_second":
                onecat_gauge_tps = (onecat_gauge_tps or 0.0) + val
            elif metric == "onecat_requests_running":
                onecat_running += round(val)
            elif metric == "onecat_requests_waiting":
                onecat_waiting += round(val)
            elif metric == "vllm:generation_tokens_total":
                vllm_gen = (vllm_gen or 0.0) + val
            elif metric == "vllm:num_requests_running":
                vllm_running += round(val)
            elif metric == "vllm:num_requests_waiting":
                vllm_waiting += round(val)
        return {
            "gen_total": onecat_gen if onecat_gen is not None else vllm_gen,
            "gauge_tps": onecat_gauge_tps,
            "running": max(0, onecat_running, vllm_running),
            "waiting": max(0, onecat_waiting, vllm_waiting),
        }

    def sample(self, port: int, api_key: str | None, window_s: float = 2.0) -> dict | None:
        import urllib.request

        now = time.monotonic()
        with self._lock:
            slot = self._by_port.setdefault(
                port,
                {
                    "samples": deque(),
                    "last_poll": 0.0,
                    "running": 0,
                    "waiting": 0,
                    "gauge_tps": 0.0,
                },
            )
            should_poll = (now - slot["last_poll"]) >= 0.45
            if should_poll:
                slot["last_poll"] = now

        if should_poll:
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            req = urllib.request.Request(f"http://127.0.0.1:{port}/metrics", headers=headers)
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(req, timeout=0.35) as resp:
                    text = resp.read().decode("utf-8", errors="ignore")
                parsed = self._parse_prometheus_metrics(text)
            except (OSError, ValueError):
                return None

            with self._lock:
                slot["running"] = parsed["running"]
                slot["waiting"] = parsed["waiting"]
                slot["gauge_tps"] = (
                    parsed["gauge_tps"]
                    if parsed["gauge_tps"] is not None and parsed["gauge_tps"] > 0
                    else 0.0
                )
                gen_total = parsed["gen_total"]
                samples = slot["samples"]
                if gen_total is not None:
                    # Counter reset (new engine on same port) -> clear older points
                    if samples and gen_total < samples[-1][1]:
                        samples.clear()
                    samples.append((now, gen_total))
                    cutoff = now - self._max_age_s
                    while samples and samples[0][0] < cutoff:
                        samples.popleft()

        with self._lock:
            samples = slot["samples"]
            rate = 0.0
            if len(samples) >= 2:
                latest_t, latest_v = samples[-1]
                target_t = latest_t - max(0.5, float(window_s))
                base_t, base_v = samples[0]
                for st, sv in samples:
                    if st <= target_t:
                        base_t, base_v = st, sv
                    else:
                        break
                dt = latest_t - base_t
                dv = latest_v - base_v
                if dt >= 0.2 and dv > 0:
                    rate = dv / dt
            elif slot["running"] > 0 and slot["gauge_tps"] > 0:
                # Warm-start on the very first poll before two counter samples exist.
                rate = slot["gauge_tps"]
            return {
                "decode_tokens_s": rate,
                "active_requests": slot["running"],
                "waiting_requests": slot["waiting"],
            }


engine_rate_tracker = EngineMetricsRateTracker()
