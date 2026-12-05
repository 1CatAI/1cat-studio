// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useId, useMemo, useState } from "react";
import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { Eye, EyeOff, Flame, Gauge, Timer, Zap } from "lucide-react";
import {
  type RequestHistory as History,
  type RequestMetrics,
  type RequestRecord,
} from "./api";
import { format, useText } from "./common";
import { modelLabel } from "./model-label";
import { Segments, SpringNumber } from "./motion";

export function timingSource(
  m: RequestMetrics,
  t: (zh: string, en: string) => string,
) {
  return m.decode_source === "isolated_engine_metrics"
    ? t("vLLM 服务端计时", "vLLM engine timing")
    : m.decode_source === "local_token_stream"
      ? t("服务器本机流观测", "Server-local token stream")
      : t("无可靠计时", "Timing unavailable");
}

function prefillSourceLabel(
  source: string | undefined | null,
  t: (zh: string, en: string) => string,
) {
  return source === "isolated_engine_metrics"
    ? t("vLLM 服务端独立计时", "vLLM engine prefill timing")
    : source === "local_token_stream"
      ? t("本机首字流计时（排除缓存）", "Local TTFT timing (uncached tokens)")
      : t("无独立计时", "Timing unavailable");
}

type ResolvedPrefill = {
  speed: number;
  duration: number | null;
  uncached: number | null;
  source: string;
};

function resolvePrefill(row: RequestRecord): ResolvedPrefill | null {
  const m = row.metrics;
  if (m?.prefill_tokens_s != null && Number.isFinite(m.prefill_tokens_s)) {
    const uncached =
      m.uncached_prompt_tokens != null
        ? m.uncached_prompt_tokens
        : row.prompt_tokens != null && m.cached_tokens != null
          ? Math.max(0, row.prompt_tokens - m.cached_tokens)
          : null;
    const duration =
      m.prefill_s != null && Number.isFinite(m.prefill_s)
        ? m.prefill_s
        : uncached != null && m.prefill_tokens_s > 0
          ? uncached / m.prefill_tokens_s
          : null;
    return {
      speed: m.prefill_tokens_s,
      duration,
      uncached,
      source: m.prefill_source || "isolated_engine_metrics",
    };
  }
  if (
    row.status === 200 &&
    !m?.concurrent &&
    !m?.pending &&
    row.prompt_tokens != null &&
    m?.cached_tokens != null &&
    row.prompt_tokens > m.cached_tokens
  ) {
    const ttft = m.ttft_s ?? row.ttft;
    const queue = m.queue_s != null && m.queue_s > 0 ? m.queue_s : 0;
    const duration = ttft != null ? ttft - queue : null;
    if (duration != null && Number.isFinite(duration) && duration > 0.001) {
      const uncached = row.prompt_tokens - m.cached_tokens;
      return {
        speed: uncached / duration,
        duration,
        uncached,
        source: "local_token_stream",
      };
    }
  }
  return null;
}

function missingMeasurement(
  row: RequestRecord,
  field: "prefill" | "power",
  t: (zh: string, en: string) => string,
) {
  if (row.status == null) return t("生成中", "Running");
  if (row.metrics?.pending) return t("统计中", "Measuring");
  if (field === "power") {
    return row.metrics?.gpu_uuids
      ? t("采样不足", "Incomplete samples")
      : t("未采集", "Not recorded");
  }
  if (row.status !== 200) return t("未完成", "Incomplete");
  if (row.prompt_tokens && row.prompt_tokens === row.metrics?.cached_tokens)
    return t("全部命中缓存", "Fully cached");
  if (row.metrics?.concurrent) return t("并发请求", "Concurrent");
  return t("无独立计时", "No timing");
}

function sourceMeta(row: RequestRecord, t: (zh: string, en: string) => string) {
  if (row.source === "chat_title") {
    return { kind: "title", label: t("对话标题", "Title") };
  }
  if (row.source === "studio") {
    return { kind: "studio", label: t("聊天", "Chat") };
  }
  if (row.source === "agent") {
    const engine = row.metrics?.agent_engine;
    return {
      kind: "agent",
      label: engine === "dsh" ? "DeepSeek Harness" : engine === "pi" ? "PI" : engine === "codex" ? "Codex" : "Agent",
    };
  }
  return { kind: "api", label: "API" };
}

type PerfChartPoint = {
  index: number;
  label: string;
  model: string;
  average_gpu_w: number | null;
  decode_tokens_s: number | null;
  prefill_tokens_s: number | null;
  prefill_s: number | null;
  ttft: number | null;
  energy_wh: number | null;
};

function PerfTooltip({
  active,
  payload,
  t,
}: {
  active?: boolean;
  payload?: { payload?: PerfChartPoint }[];
  t: (zh: string, en: string) => string;
}) {
  if (!active || !payload?.length || !payload[0]?.payload) return null;
  const pt = payload[0].payload;
  return (
    <div className="oc-chart-tooltip">
      <div className="oc-chart-tooltip-head">
        <span>{pt.label}</span>
        <strong>{pt.model}</strong>
      </div>
      <div className="oc-chart-tooltip-rows">
        {pt.prefill_tokens_s != null && (
          <div className="oc-chart-tooltip-row">
            <span className="oc-legend-dot" style={{ background: "var(--chart-3)" }} />
            <span>Prefill</span>
            <b>
              {pt.prefill_tokens_s.toFixed(1)} tok/s
              {pt.prefill_s != null ? ` (${pt.prefill_s.toFixed(2)} s)` : ""}
            </b>
          </div>
        )}
        {pt.decode_tokens_s != null && (
          <div className="oc-chart-tooltip-row">
            <span className="oc-legend-dot" style={{ background: "var(--primary)" }} />
            <span>Decode</span>
            <b>{pt.decode_tokens_s.toFixed(1)} tok/s</b>
          </div>
        )}
        {pt.average_gpu_w != null && (
          <div className="oc-chart-tooltip-row">
            <span className="oc-legend-dot" style={{ background: "var(--oc-input-color)" }} />
            <span>{t("平均功率", "Mean power")}</span>
            <b>{pt.average_gpu_w.toFixed(1)} W</b>
          </div>
        )}
        {pt.ttft != null && (
          <div className="oc-chart-tooltip-row">
            <span className="oc-legend-dot" style={{ background: "var(--oc-success)" }} />
            <span>TTFT</span>
            <b>{pt.ttft.toFixed(2)} s</b>
          </div>
        )}
      </div>
    </div>
  );
}

export function RequestHistory({ data, days = 1 }: { data?: History; days?: number }) {
  const t = useText();
  const uid = useId().replace(/:/g, "");
  const [chartMode, setChartMode] = useState<"decode" | "prefill" | "power">("decode");
  const [hideTitles, setHideTitles] = useState(true);

  const allItems = data?.items || [];
  const titleCount = useMemo(
    () => allItems.filter((r) => r.source === "chat_title").length,
    [allItems],
  );
  const visibleItems = useMemo(
    () => (hideTitles ? allItems.filter((r) => r.source !== "chat_title") : allItems),
    [allItems, hideTitles],
  );

  const primaryItems = useMemo(
    () => allItems.filter((r) => r.status === 200 && r.source !== "chat_title"),
    [allItems],
  );

  const prefillById = useMemo(() => {
    const map = new Map<string, ResolvedPrefill>();
    for (const r of allItems) {
      const resolved = resolvePrefill(r);
      if (resolved) map.set(r.id, resolved);
    }
    return map;
  }, [allItems]);

  const last =
    primaryItems[0] || allItems.find((r) => r.status === 200);
  const lastPrefillRow =
    primaryItems.find((r) => prefillById.has(r.id)) ||
    allItems.find((r) => r.status === 200 && prefillById.has(r.id));
  const lastPrefill = lastPrefillRow ? prefillById.get(lastPrefillRow.id) : undefined;
  const meanPrefill = useMemo(() => {
    const vals = primaryItems
      .map((r) => prefillById.get(r.id)?.speed)
      .filter((v): v is number => v != null && Number.isFinite(v));
    if (vals.length < 2) return null;
    return vals.reduce((a, b) => a + b, 0) / vals.length;
  }, [primaryItems, prefillById]);
  const lastDecode =
    primaryItems.find((r) => r.metrics?.decode_tokens_s != null) ||
    allItems.find((r) => r.status === 200 && r.metrics?.decode_tokens_s != null);
  const meanDecode = useMemo(() => {
    const vals = primaryItems
      .map((r) => r.metrics?.decode_tokens_s)
      .filter((v): v is number => v != null && Number.isFinite(v));
    if (vals.length < 2) return null;
    return vals.reduce((a, b) => a + b, 0) / vals.length;
  }, [primaryItems]);

  const meanTtft = useMemo(() => {
    const vals = primaryItems
      .map((r) => r.ttft)
      .filter((v): v is number => v != null && v >= 0);
    if (!vals.length) return null;
    return vals.reduce((a, b) => a + b, 0) / vals.length;
  }, [primaryItems]);

  const totalEnergyWh = useMemo(() => {
    const vals = allItems
      .map((r) => r.metrics?.energy_wh)
      .filter((v): v is number => v != null && v >= 0);
    if (!vals.length) return null;
    return vals.reduce((a, b) => a + b, 0);
  }, [allItems]);

  const chart = useMemo<PerfChartPoint[]>(() => {
    return visibleItems
      .filter((r) =>
        chartMode === "decode"
          ? r.metrics?.decode_tokens_s != null
          : chartMode === "prefill"
            ? prefillById.has(r.id)
            : r.metrics?.average_gpu_w != null,
      )
      .slice(0, 60)
      .reverse()
      .map((r, index) => {
        const pf = prefillById.get(r.id);
        return {
          index,
          label: new Date(r.started * 1000).toLocaleTimeString(t("zh-CN", "en-US"), {
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
            hour12: false,
          }),
          model: modelLabel(r.metrics?.model_name || r.model),
          average_gpu_w: r.metrics?.average_gpu_w ?? null,
          decode_tokens_s: r.metrics?.decode_tokens_s ?? null,
          prefill_tokens_s: pf?.speed ?? null,
          prefill_s: pf?.duration ?? null,
          ttft: r.ttft ?? null,
          energy_wh: r.metrics?.energy_wh ?? null,
        };
      });
  }, [visibleItems, chartMode, prefillById, t]);

  const chartColor =
    chartMode === "decode"
      ? "var(--primary)"
      : chartMode === "prefill"
        ? "var(--chart-3)"
        : "var(--oc-input-color)";

  return (
    <section className="oc-panel oc-request-history">
      <div className="oc-request-head">
        <div>
          <h2>{t("请求性能、功耗与明细", "Request performance, power & log")}</h2>
          <p className="oc-muted">
            {t(
              `与上方相同筛选 · 近 ${days} 天 · 展示 ${visibleItems.length} 条（最多 200 条）`,
              `Same filters as above · Last ${days}D · Showing ${visibleItems.length} (up to 200)`,
            )}
          </p>
        </div>
        <div className="oc-request-head-actions">
          {titleCount > 0 && (
            <button
              type="button"
              className="oc-filter-chip"
              data-active={hideTitles}
              onClick={() => setHideTitles((v) => !v)}
            >
              {hideTitles ? <EyeOff size={13} /> : <Eye size={13} />}
              {hideTitles
                ? t(`已隐藏标题请求 (${titleCount})`, `Titles hidden (${titleCount})`)
                : t(`显示标题请求 (${titleCount})`, `Showing titles (${titleCount})`)}
            </button>
          )}
          <span
            className="oc-live-badge"
            data-active={(data?.active ?? 0) > 0}
          >
            <span className="oc-live-dot" aria-hidden="true" />
            {data?.active || 0} {t("正在处理", "active")}
          </span>
        </div>
      </div>

      <div className="oc-request-stats">
        <div className="oc-req-stat-tile">
          <div className="oc-req-stat-label">
            <Zap size={13} aria-hidden="true" />
            <span>{t("最近一次 Prefill", "Latest prefill")}</span>
          </div>
          <strong>
            {lastPrefill != null ? (
              <SpringNumber
                value={Number(lastPrefill.speed.toFixed(1))}
                format={{ minimumFractionDigits: 1, maximumFractionDigits: 1 }}
              />
            ) : (
              "—"
            )}{" "}
            <small>tok/s</small>
            {meanPrefill != null && (
              <span className="oc-req-stat-sub">
                · {t("均", "avg")} {format(meanPrefill, 0)}
              </span>
            )}
          </strong>
        </div>

        <div className="oc-req-stat-tile">
          <div className="oc-req-stat-label">
            <Gauge size={13} aria-hidden="true" />
            <span>{t("最近一次 Decode", "Latest decode")}</span>
          </div>
          <strong>
            {lastDecode?.metrics.decode_tokens_s != null ? (
              <SpringNumber
                value={Number(lastDecode.metrics.decode_tokens_s.toFixed(1))}
                format={{ minimumFractionDigits: 1, maximumFractionDigits: 1 }}
              />
            ) : (
              "—"
            )}{" "}
            <small>tok/s</small>
            {meanDecode != null && (
              <span className="oc-req-stat-sub">
                · {t("均", "avg")} {format(meanDecode, 1)}
              </span>
            )}
          </strong>
        </div>

        <div className="oc-req-stat-tile">
          <div className="oc-req-stat-label">
            <Timer size={13} aria-hidden="true" />
            <span>{t("平均首字延迟 (TTFT)", "Mean TTFT")}</span>
          </div>
          <strong>
            {meanTtft != null ? (
              <SpringNumber
                value={Number(meanTtft.toFixed(2))}
                format={{ minimumFractionDigits: 2, maximumFractionDigits: 2 }}
              />
            ) : (
              "—"
            )}{" "}
            <small>s</small>
          </strong>
        </div>

        <div className="oc-req-stat-tile">
          <div className="oc-req-stat-label">
            <Flame size={13} aria-hidden="true" />
            <span>{t("最近功率 / 周期耗电", "Power / Period energy")}</span>
          </div>
          <strong>
            {last?.metrics.average_gpu_w != null ? (
              <SpringNumber
                value={Number(last.metrics.average_gpu_w.toFixed(0))}
              />
            ) : (
              "—"
            )}{" "}
            <small>W</small>
            {totalEnergyWh != null && (
              <span className="oc-req-stat-sub">
                · {totalEnergyWh.toFixed(2)} Wh
              </span>
            )}
          </strong>
        </div>
      </div>

      {chart.length > 0 && (
        <div className="oc-request-chart">
          <div className="oc-usage-trend-head">
            <div>
              <h3>
                {chartMode === "decode"
                  ? t("近期请求解码速率趋势", "Decode speed across recent requests")
                  : chartMode === "prefill"
                    ? t("近期请求 Prefill 速率趋势", "Prefill speed across recent requests")
                    : t("近期请求 GPU 平均功率", "Mean GPU power across recent requests")}
              </h3>
            </div>
            <Segments role="radiogroup" aria-label={t("曲线指标", "Chart metric")}>
              <button
                type="button"
                role="radio"
                aria-checked={chartMode === "decode"}
                onClick={() => setChartMode("decode")}
              >
                {t("解码速度", "Decode")}
              </button>
              <button
                type="button"
                role="radio"
                aria-checked={chartMode === "prefill"}
                onClick={() => setChartMode("prefill")}
              >
                {t("Prefill 速度", "Prefill")}
              </button>
              <button
                type="button"
                role="radio"
                aria-checked={chartMode === "power"}
                onClick={() => setChartMode("power")}
              >
                {t("GPU 功率", "GPU power")}
              </button>
            </Segments>
          </div>

          <ResponsiveContainer width="100%" height={192}>
            <AreaChart
              data={chart}
              margin={{ top: 10, right: 10, left: -4, bottom: 0 }}
            >
              <defs>
                <linearGradient id={`oc-perf-area-${uid}`} x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stopColor={chartColor} stopOpacity={0.28} />
                  <stop offset="100%" stopColor={chartColor} stopOpacity={0.01} />
                </linearGradient>
              </defs>
              <CartesianGrid
                vertical={false}
                stroke="var(--border)"
                strokeDasharray="3 4"
              />
              <XAxis
                dataKey="index"
                axisLine={false}
                tickLine={false}
                tickFormatter={(v) => chart[v]?.label || ""}
                minTickGap={56}
                tick={{ fontSize: 11, fill: "var(--muted-foreground)" }}
              />
              <YAxis
                unit={chartMode === "power" ? " W" : ""}
                width={58}
                axisLine={false}
                tickLine={false}
                tick={{ fontSize: 11, fill: "var(--muted-foreground)" }}
              />
              <Tooltip content={<PerfTooltip t={t} />} />
              <Area
                type="monotone"
                dataKey={
                  chartMode === "decode"
                    ? "decode_tokens_s"
                    : chartMode === "prefill"
                      ? "prefill_tokens_s"
                      : "average_gpu_w"
                }
                stroke={chartColor}
                strokeWidth={2.2}
                fill={`url(#oc-perf-area-${uid})`}
                dot={{ r: 2.5, fill: chartColor, strokeWidth: 0 }}
                activeDot={{ r: 5, fill: chartColor, stroke: "var(--card)", strokeWidth: 2 }}
                isAnimationActive={false}
              />
            </AreaChart>
          </ResponsiveContainer>
        </div>
      )}

      <div className="oc-table-wrap">
        <table className="oc-table oc-request-table">
          <thead>
            <tr>
              <th>{t("模型 / 时间", "Model / time")}</th>
              <th>{t("来源 / 状态", "Source / status")}</th>
              <th className="oc-num-col">Prefill</th>
              <th className="oc-num-col">Decode</th>
              <th className="oc-num-col">TTFT</th>
              <th className="oc-num-col">{t("输入 / 输出", "In / Out")}</th>
              <th className="oc-num-col">{t("功率 / 耗时", "Power / Time")}</th>
            </tr>
          </thead>
          <tbody>
            {visibleItems.map((r) => {
              const src = sourceMeta(r, t);
              const prefill = prefillById.get(r.id);
              const cachePct =
                r.prompt_tokens && r.metrics?.cached_tokens != null
                  ? Math.round((r.metrics.cached_tokens / r.prompt_tokens) * 100)
                  : null;
              const prefillTitle = prefill
                ? [
                    prefillSourceLabel(prefill.source, t),
                    prefill.uncached != null
                      ? t(`新算 ${prefill.uncached.toLocaleString()} tokens`, `New ${prefill.uncached.toLocaleString()} tokens`)
                      : null,
                    prefill.duration != null
                      ? t(`Prefill 耗时 ${format(prefill.duration, 2)} s`, `Prefill time ${format(prefill.duration, 2)} s`)
                      : null,
                    r.metrics?.cached_tokens != null && cachePct != null
                      ? t(`缓存命中 ${r.metrics.cached_tokens.toLocaleString()} (${cachePct}%)`, `Cached ${r.metrics.cached_tokens.toLocaleString()} (${cachePct}%)`)
                      : null,
                  ]
                    .filter(Boolean)
                    .join(" · ")
                : r.metrics?.prefill_reason || undefined;
              const statusTone =
                r.status == null
                  ? "running"
                  : r.status >= 200 && r.status < 300
                    ? "ok"
                    : "error";
              return (
                <tr key={r.id}>
                  <td>
                    <strong className="oc-request-model">
                      {modelLabel(r.metrics?.model_name || r.model)}
                    </strong>
                    <time dateTime={new Date(r.started * 1000).toISOString()}>
                      {new Date(r.started * 1000).toLocaleString(t("zh-CN", "en-US"), {
                        month: "2-digit",
                        day: "2-digit",
                        hour: "2-digit",
                        minute: "2-digit",
                        second: "2-digit",
                        hour12: false,
                      })}
                    </time>
                  </td>
                  <td>
                    <span className="oc-source-pill" data-source={src.kind}>
                      {src.label}
                    </span>
                    <small className="oc-req-status" data-tone={statusTone}>
                      <span className="oc-req-status-dot" aria-hidden="true" />
                      {r.status ?? t("生成中", "Running")}
                      {r.metrics?.pending ? " · " + t("统计中", "Measuring") : ""}
                    </small>
                  </td>
                  <td className="oc-num-col" title={prefillTitle}>
                    <span className="oc-metric-primary">
                      {prefill != null
                        ? format(prefill.speed, 1)
                        : "—"}
                    </span>
                    <small>
                      {prefill == null
                        ? missingMeasurement(r, "prefill", t)
                        : prefill.duration != null
                          ? `tok/s · ${format(prefill.duration, 2)} s`
                          : "tok/s"}
                      {r.metrics?.cached_tokens
                        ? ` · ${t("缓存", "hit")} ${r.metrics.cached_tokens.toLocaleString()}`
                        : ""}
                    </small>
                  </td>
                  <td
                    className="oc-num-col"
                    title={timingSource(r.metrics || {}, t)}
                  >
                    <span className="oc-metric-primary oc-metric-accent">
                      {r.metrics?.decode_tokens_s != null
                        ? format(r.metrics.decode_tokens_s, 1)
                        : "—"}
                    </span>
                    <small>
                      {r.metrics?.decode_tokens_s != null ? "tok/s" : "—"}
                    </small>
                  </td>
                  <td className="oc-num-col">
                    <span className="oc-metric-primary">
                      {r.ttft != null ? `${format(r.ttft, 2)} s` : "—"}
                    </span>
                  </td>
                  <td className="oc-num-col">
                    <span className="oc-metric-primary">
                      {r.prompt_tokens != null ? r.prompt_tokens.toLocaleString() : "—"}
                      <span className="oc-slash"> / </span>
                      {r.completion_tokens != null
                        ? r.completion_tokens.toLocaleString()
                        : "—"}
                    </span>
                    <small>tokens</small>
                  </td>
                  <td className="oc-num-col">
                    <span className="oc-metric-primary">
                      {r.metrics?.average_gpu_w != null
                        ? `${format(r.metrics.average_gpu_w, 0)} W`
                        : "—"}
                      {r.elapsed != null ? ` · ${format(r.elapsed, 1)} s` : ""}
                    </span>
                    <small>
                      {r.metrics?.energy_wh != null
                        ? `${format(r.metrics.energy_wh, 3)} Wh`
                        : missingMeasurement(r, "power", t)}
                      {r.metrics?.concurrent ? ` · ${t("并发", "shared")}` : ""}
                    </small>
                  </td>
                </tr>
              );
            })}
            {!visibleItems.length && (
              <tr>
                <td colSpan={7} className="oc-muted oc-table-empty">
                  {t(
                    "完成一次聊天、Agent 或 API 请求后，这里会记录速度与功耗明细。",
                    "Speed and power details will appear here after your first chat, Agent, or API request.",
                  )}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </section>
  );
}
