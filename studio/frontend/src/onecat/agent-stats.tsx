// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { memo, useEffect, useState } from "react";
import { Gauge, ChevronDown, Zap, Wrench, Layers, Database } from "lucide-react";
import { format, useText } from "./common";
import { SpringNumber } from "./motion";
import { activeAgent, type AgentTask } from "./agent-state";

const RATE_FORMAT = { minimumFractionDigits: 1, maximumFractionDigits: 1 } as const;

export function formatDuration(value?: number | null) {
  if (value == null || !Number.isFinite(value)) return "—";
  if (value > 0 && value < 1) return `${Math.round(value * 1000)} ms`;
  if (value < 60) return `${value.toFixed(1)} s`;
  return `${Math.floor(value / 60)} m ${Math.floor(value % 60)} s`;
}

export const AgentStats = memo(function AgentStats({
  task,
  onDetails,
  details = false,
  activeToolStartedAt,
  liveDecodeRate,
  activeRequests,
}: {
  task: AgentTask;
  onDetails: () => void;
  details?: boolean;
  activeToolStartedAt?: number | null;
  liveDecodeRate?: number | null;
  activeRequests?: number | null;
}) {
  const t = useText();
  const m = task.metrics;
  const live = task.live_metrics;
  const isRunning = activeAgent(task.state);
  const [nowSec, setNowSec] = useState(() => Date.now() / 1000);
  const [lastRateState, setLastRateState] = useState<{ taskId: string; rate: number } | null>(null);

  useEffect(() => {
    if (!activeToolStartedAt) return;
    setNowSec(Date.now() / 1000);
    const id = window.setInterval(() => setNowSec(Date.now() / 1000), 100);
    return () => window.clearInterval(id);
  }, [activeToolStartedAt]);

  const activeToolElapsed = activeToolStartedAt ? Math.max(0, nowSec - activeToolStartedAt) : 0;
  const totalToolS = (m?.tool_s ?? 0) + activeToolElapsed;
  const totalToolCalls = (m?.tool_calls ?? 0) + (activeToolStartedAt ? 1 : 0);

  const stopped = ["cancelled", "failed", "interrupted"].includes(task.state);
  const cumulativeRate =
    m && m.decode_s > 0 && m.decode_tokens > 0 ? m.decode_tokens / m.decode_s : null;
  const activeCount = activeRequests ?? 0;
  const liveStreamRate =
    live?.decode_tokens_s != null && live.decode_tokens_s > 0 ? live.decode_tokens_s : null;
  const aggregateRate =
    liveDecodeRate != null && liveDecodeRate > 0 ? liveDecodeRate : null;

  let measuredRate: number | null = null;
  if (!stopped) {
    if (isRunning && activeCount > 1 && aggregateRate != null && aggregateRate > (liveStreamRate ?? 0)) {
      measuredRate = aggregateRate;
    } else if (liveStreamRate != null) {
      measuredRate = liveStreamRate;
    } else if (isRunning && activeCount > 0 && aggregateRate != null) {
      measuredRate = aggregateRate;
    } else {
      measuredRate = cumulativeRate;
    }
  }

  useEffect(() => {
    if (stopped) {
      setLastRateState(null);
      return;
    }
    if (measuredRate != null && measuredRate > 0) {
      setLastRateState((prev) =>
        prev && prev.taskId === task.id && prev.rate === measuredRate
          ? prev
          : { taskId: task.id, rate: measuredRate },
      );
    }
  }, [stopped, task.id, measuredRate]);

  const heldTaskRate =
    !stopped && isRunning && lastRateState?.taskId === task.id ? lastRateState.rate : null;
  const rate = measuredRate ?? heldTaskRate;

  const ttft =
    live?.ttft_s ?? (m && m.ttft_count > 0 ? m.ttft_s / m.ttft_count : null);

  const output = task.usage.output_tokens + (live?.output_tokens ?? 0);
  const ctxUsed = task.context_usage?.last?.totalTokens;
  const ctxWindow = task.context_usage?.modelContextWindow || task.context_window;
  const ctxPct =
    ctxUsed && ctxWindow && ctxWindow > 0
      ? Math.min(100, Math.round((ctxUsed / ctxWindow) * 100))
      : null;
  const ctxPctExact =
    ctxUsed && ctxWindow && ctxWindow > 0
      ? Math.min(100, (ctxUsed / ctxWindow) * 100)
      : null;
  const cacheHitRatio =
    task.usage.cache_missing_calls === 0 && task.usage.input_tokens > 0
      ? Math.min(100, (task.usage.cached_tokens / task.usage.input_tokens) * 100)
      : null;
  const cacheHitPct = cacheHitRatio != null ? Math.round(cacheHitRatio) : null;

  if (!details) {
    return (
      <button
        type="button"
        className="oc-agent-hud"
        onClick={onDetails}
        aria-label={t("查看任务统计", "Task statistics")}
        title={t("点击查看首字延迟、生成速度、缓存命中、工具耗时与上下文详情", "Click to view TTFT, speed, cache hits, tool time and context details")}
      >
        {ttft != null && (
          <span className="oc-agent-hud-chip" title={t("首字延迟 (TTFT)", "Time to first token (TTFT)")}>
            <Zap size={11} />
            <em>{t("首字", "TTFT")}</em>
            <strong>{formatDuration(ttft)}</strong>
          </span>
        )}
        {rate != null && (
          <span className="oc-agent-hud-chip is-speed" title={t("生成速度", "Decode speed")}>
            <Gauge size={11} />
            <strong>
              <SpringNumber
                value={Number(rate.toFixed(1))}
                format={RATE_FORMAT}
                suffix=" tok/s"
              />
            </strong>
          </span>
        )}
        {totalToolCalls > 0 && (
          <span
            className={"oc-agent-hud-chip" + (activeToolStartedAt ? " is-tool-live" : "")}
            title={t("工具调用总耗时", "Total tool execution time")}
          >
            <Wrench size={11} />
            <em>{t("工具", "Tools")}</em>
            <strong>{formatDuration(totalToolS)}</strong>
            <small>×{totalToolCalls}</small>
          </span>
        )}
        {cacheHitPct != null && (
          <span
            className="oc-agent-hud-chip is-cache"
            title={t(
              `前置缓存命中率：${format(task.usage.cached_tokens, 0)} / ${format(task.usage.input_tokens, 0)} 输入 Token`,
              `Prefix cache hit rate: ${format(task.usage.cached_tokens, 0)} / ${format(task.usage.input_tokens, 0)} prompt tokens`,
            )}
          >
            <Database size={11} />
            <em>{t("缓存", "Cache")}</em>
            <strong>{cacheHitPct}%</strong>
          </span>
        )}
        <span
          className="oc-agent-hud-chip"
          title={
            ctxUsed && ctxWindow
              ? t(
                  `累计输出 ${format(output, 0)} Token · 上下文窗口占用 ${format(ctxUsed, 0)} / ${format(ctxWindow, 0)}`,
                  `Output ${format(output, 0)} tokens · Context window ${format(ctxUsed, 0)} / ${format(ctxWindow, 0)}`,
                )
              : t("累计输出 Token 与上下文窗口占用", "Output tokens and context window usage")
          }
        >
          <Layers size={11} />
          {!(task.usage.missing_calls > 0 && !live?.output_tokens) && <em>{t("输出", "Out")}</em>}
          <strong>
            {task.usage.missing_calls > 0 && !live?.output_tokens
              ? t("详情", "Details")
              : `${format(output, 0)} tok`}
          </strong>
          {ctxPct != null && <small>{t(`上下文 ${ctxPct}%`, `Ctx ${ctxPct}%`)}</small>}
        </span>
        <ChevronDown size={12} className="oc-agent-hud-chevron" />
      </button>
    );
  }

  const rows = [
    [t("轮次 / 模型调用", "Turns / model calls"), `${task.turn_count ?? task.items.filter(i => i.type === "userMessage").length} / ${task.model_calls}`],
    [t("模型请求耗时", "LLM request time"), formatDuration(m ? m.llm_s + (live?.elapsed_s ?? 0) : null)],
    [t("工具执行耗时", "Tool execution time"), `${formatDuration(totalToolS)}${totalToolCalls ? ` (${totalToolCalls} ${t("次", "calls")})` : ""}`],
    [live ? "TTFT" : t("平均首字延迟 (TTFT)", "Average TTFT"), formatDuration(ttft)],
    [t("本机观测速率", "Locally observed speed"), rate == null ? "—" : `${format(rate, 1)} tok/s`],
    [t("累计输入", "Total input"), format(task.usage.input_tokens, 0)],
    [t("累计输出", "Total output"), format(output, 0)],
    [
      t("前置缓存命中", "Prefix cache hits"),
      task.usage.cache_missing_calls > 0
        ? "—"
        : cacheHitRatio != null
          ? `${format(task.usage.cached_tokens, 0)} (${cacheHitRatio.toFixed(1)}%)`
          : format(task.usage.cached_tokens, 0),
    ],
    ...(ctxUsed && ctxWindow
      ? [[t("上下文窗口占用", "Context window usage"), `${format(ctxUsed, 0)} / ${format(ctxWindow, 0)} (${(ctxPctExact ?? 0).toFixed(1)}%)`]]
      : []),
  ];
  return (
    <>
      <dl>
        {rows.map(([label, value]) => (
          <div className="oc-agent-stat-row" key={label}>
            <dt>{label}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
      {!!task.timing_missing_calls && (
        <p className="oc-agent-note">
          {t(`早期 ${task.timing_missing_calls} 次调用缺少计时。`, `Timing is missing for ${task.timing_missing_calls} earlier calls.`)}
        </p>
      )}
      {task.usage.missing_calls > 0 && (
        <p className="oc-agent-note">
          {t("部分请求缺少 token 用量记录。", "Token usage is missing for some requests.")}
        </p>
      )}
    </>
  );
});
