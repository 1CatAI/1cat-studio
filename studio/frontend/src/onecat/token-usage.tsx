// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useId, useMemo, useState } from "react";
import {
  BarChart,
  Bar,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  ResponsiveContainer,
} from "recharts";
import {
  Activity,
  ArrowDownToLine,
  ArrowUpFromLine,
  CheckCircle2,
  Database,
  Layers,
} from "lucide-react";
import { useQuery, type RequestHistory as History } from "./api";
import { ErrorNotice, useText } from "./common";
import { modelLabel } from "./model-label";
import { Segments, SpringNumber } from "./motion";

type TimelinePoint = {
  at: number;
  input_tokens: number | null;
  output_tokens: number | null;
  cached_tokens: number | null;
};

type Usage = {
  days: number;
  since: number;
  until: number;
  requests: number;
  input_tokens: number | null;
  output_tokens: number | null;
  cached_tokens: number | null;
  input_measured: number;
  output_measured: number;
  cache_measured: number;
  model?: string;
  source?: string;
  successful_requests: number;
  cancelled_requests: number;
  active: number;
  models: { id: string; name: string }[];
  timeline: TimelinePoint[];
};

function formatCompactAxis(value: number) {
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(1)}M`;
  if (value >= 1_000) return `${Math.round(value / 1_000)}k`;
  return String(value);
}

type TooltipPayloadItem = {
  dataKey?: string;
  value?: number | null;
  payload?: TimelinePoint;
};

function UsageChartTooltip({
  active,
  payload,
  label,
  t,
}: {
  active?: boolean;
  payload?: TooltipPayloadItem[];
  label?: number | string;
  t: (zh: string, en: string) => string;
}) {
  if (!active || !payload?.length) return null;
  const point = payload[0]?.payload;
  const output = point?.output_tokens ?? 0;
  const input = point?.input_tokens ?? 0;
  const cached = point?.cached_tokens ?? 0;
  const total = output + input;
  const hitRate = input > 0 ? Math.min(100, (cached / input) * 100) : null;
  const ts = Number(label || point?.at || 0);
  const timeText = ts
    ? new Date(ts * 1000).toLocaleString(t("zh-CN", "en-US"), {
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      })
    : "";

  return (
    <div className="oc-chart-tooltip">
      <div className="oc-chart-tooltip-head">
        <span>{timeText}</span>
        <strong>{total.toLocaleString()} tok</strong>
      </div>
      <div className="oc-chart-tooltip-rows">
        <div className="oc-chart-tooltip-row">
          <span className="oc-legend-dot" style={{ background: "var(--primary)" }} />
          <span>{t("输出生成", "Output")}</span>
          <b>{output.toLocaleString()}</b>
        </div>
        <div className="oc-chart-tooltip-row">
          <span className="oc-legend-dot" style={{ background: "var(--oc-input-color)" }} />
          <span>{t("输入处理", "Input")}</span>
          <b>{input.toLocaleString()}</b>
        </div>
        <div className="oc-chart-tooltip-row">
          <span className="oc-legend-dot" style={{ background: "var(--oc-success)" }} />
          <span>{t("缓存命中", "Cache hit")}</span>
          <b>
            {cached.toLocaleString()}
            {hitRate != null && cached > 0 ? ` (${hitRate.toFixed(0)}%)` : ""}
          </b>
        </div>
      </div>
    </div>
  );
}

export function TokenUsage({
  days = 1,
  onDaysChange,
  model = "",
  onModelChange,
  source = "",
  onSourceChange,
  requests,
}: {
  days?: number;
  onDaysChange?: (value: number) => void;
  model?: string;
  onModelChange?: (value: string) => void;
  source?: string;
  onSourceChange?: (value: string) => void;
  requests?: History;
}) {
  const t = useText();
  const uid = useId().replace(/:/g, "");
  const [visibleSeries, setVisibleSeries] = useState({
    output: true,
    input: true,
    cache: true,
  });

  const usagePath = `/api/requests/usage?days=${days}&model=${encodeURIComponent(model)}&source=${source}`;
  const query = useQuery<Usage>(
    usagePath,
    (requests?.active ?? 0) > 0 ? 5000 : 15000,
  );
  const data =
    query.data?.days === days &&
    (query.data.model || "") === model &&
    (query.data.source || "") === source
      ? query.data
      : undefined;

  const count = (n: number | null | undefined) =>
    n == null ? "—" : n.toLocaleString();

  const totalTokens =
    data?.input_tokens != null || data?.output_tokens != null
      ? (data?.input_tokens ?? 0) + (data?.output_tokens ?? 0)
      : null;

  const outputShare =
    totalTokens && totalTokens > 0 && data?.output_tokens != null
      ? Math.round((data.output_tokens / totalTokens) * 100)
      : null;

  const cacheHitRate =
    data?.input_tokens && data.input_tokens > 0 && data?.cached_tokens != null
      ? Math.min(100, (data.cached_tokens / data.input_tokens) * 100)
      : null;

  const avgInputPerReq =
    data?.requests && data.requests > 0 && data?.input_tokens != null
      ? Math.round(data.input_tokens / data.requests)
      : null;

  const avgDecodeSpeed = useMemo(() => {
    const valid = (requests?.items || [])
      .filter((r) => r.status === 200 && r.source !== "chat_title" && r.metrics?.decode_tokens_s != null)
      .map((r) => Number(r.metrics.decode_tokens_s));
    if (!valid.length) return null;
    return valid.reduce((a, b) => a + b, 0) / valid.length;
  }, [requests?.items]);

  const successRate =
    data && data.requests > data.cancelled_requests
      ? (100 * data.successful_requests) / (data.requests - data.cancelled_requests)
      : null;

  const chartData = useMemo(() => {
    if (!data?.timeline?.length) return [];
    return data.timeline.map((pt) => ({
      ...pt,
      output_val: pt.output_tokens ?? 0,
      input_val: pt.input_tokens ?? 0,
      cache_val: pt.cached_tokens ?? 0,
    }));
  }, [data?.timeline]);

  const toggleSeries = (key: keyof typeof visibleSeries) => {
    setVisibleSeries((prev) => {
      const next = { ...prev, [key]: !prev[key] };
      if (!next.output && !next.input && !next.cache) return prev;
      return next;
    });
  };

  return (
    <section className="oc-panel oc-token-usage">
      <div className="oc-usage-top">
        <div className="oc-usage-title-wrap">
          <h2>{t("Token 吞吐与产出洞察", "Token throughput & usage")}</h2>
          <p className="oc-muted">
            {data
              ? t(
                  `近 ${days} 天 · ${count(data.requests)} 次已完成请求`,
                  `Last ${days} ${days === 1 ? "day" : "days"} · ${count(data.requests)} finished requests`,
                )
              : t("正在读取统计…", "Loading usage…")}
          </p>
        </div>
        <Segments role="radiogroup" aria-label={t("统计时间范围", "Usage period")}>
          {[1, 3, 7].map((day) => (
            <button
              key={day}
              type="button"
              role="radio"
              aria-checked={day === days}
              onClick={() => onDaysChange?.(day)}
            >
              {t(`近 ${day} 天`, `${day}D`)}
            </button>
          ))}
        </Segments>
      </div>

      <div className="oc-usage-toolbar">
        <div className="oc-usage-selects">
          <select
            aria-label={t("统计模型", "Usage model")}
            value={model}
            onChange={(event) => onModelChange?.(event.target.value)}
          >
            <option value="">{t("所有模型", "All models")}</option>
            {model && !query.data?.models?.some((item) => item.id === model) && (
              <option value={model}>{modelLabel(model)}</option>
            )}
            {query.data?.models?.map((item) => (
              <option key={item.id} value={item.id}>
                {modelLabel(item.name)}
              </option>
            ))}
          </select>
          <select
            aria-label={t("请求来源", "Request source")}
            value={source}
            onChange={(event) => onSourceChange?.(event.target.value)}
          >
            <option value="">{t("全部来源（聊天 / API / Agent）", "All sources (Chat / API / Agent)")}</option>
            <option value="studio">{t("聊天", "Chat")}</option>
            <option value="api">API</option>
            <option value="agent">Agent</option>
          </select>
        </div>

        <div className="oc-usage-health">
          <span
            className="oc-health-pill"
            data-tone={(data?.active ?? 0) > 0 ? "active" : "neutral"}
          >
            <Activity size={13} aria-hidden="true" />
            {t("进行中", "In flight")} <b>{data?.active ?? 0}</b>
          </span>
          <span
            className="oc-health-pill"
            data-tone={
              successRate == null
                ? "neutral"
                : successRate >= 98
                  ? "good"
                  : "warn"
            }
            title={t("取消请求不计入成功率", "Cancelled requests are excluded")}
          >
            <CheckCircle2 size={13} aria-hidden="true" />
            {t("成功率", "Success")}{" "}
            <b>{successRate != null ? `${successRate.toFixed(1)}%` : "—"}</b>
          </span>
        </div>
      </div>

      <ErrorNotice error={query.error} />

      <div className="oc-token-cards oc-token-cards-4">
        <div className="oc-token-card" data-usage="total">
          <div className="oc-token-label">
            <span className="oc-token-icon"><Layers size={15} /></span>
            <span>{t("总处理量", "Total tokens")}</span>
            <small>{t("输入+输出", "In + Out")}</small>
          </div>
          <strong title={count(totalTokens)}>
            {totalTokens != null ? <SpringNumber value={totalTokens} /> : "—"}
          </strong>
          {outputShare != null ? (
            <div className="oc-token-meter-wrap">
              <div className="oc-token-meter" aria-hidden="true">
                <span className="oc-token-meter-out" style={{ width: `${outputShare}%` }} />
                <span className="oc-token-meter-in" style={{ width: `${100 - outputShare}%` }} />
              </div>
              <p>
                {t(`输出 ${outputShare}% · 输入 ${100 - outputShare}%`, `Out ${outputShare}% · In ${100 - outputShare}%`)}
              </p>
            </div>
          ) : (
            <p>{t("当前筛选周期内的总吞吐", "Total tokens in selected range")}</p>
          )}
        </div>

        <div className="oc-token-card" data-usage="output">
          <div className="oc-token-label">
            <span className="oc-token-icon"><ArrowUpFromLine size={15} /></span>
            <span>{t("输出生成", "Output generated")}</span>
            <small>Decode</small>
          </div>
          <strong title={count(data?.output_tokens)}>
            {data?.output_tokens != null ? (
              <SpringNumber value={data.output_tokens} />
            ) : (
              "—"
            )}
          </strong>
          <p>
            {avgDecodeSpeed != null
              ? t(
                  `平均解码 ${avgDecodeSpeed.toFixed(1)} tok/s`,
                  `Mean decode ${avgDecodeSpeed.toFixed(1)} tok/s`,
                )
              : t("模型实际生成的输出", "Tokens generated by the model")}
          </p>
        </div>

        <div className="oc-token-card" data-usage="input">
          <div className="oc-token-label">
            <span className="oc-token-icon"><ArrowDownToLine size={15} /></span>
            <span>{t("输入处理", "Input tokens")}</span>
            <small>Prefill</small>
          </div>
          <strong title={count(data?.input_tokens)}>
            {data?.input_tokens != null ? (
              <SpringNumber value={data.input_tokens} />
            ) : (
              "—"
            )}
          </strong>
          <p>
            {avgInputPerReq != null
              ? t(
                  `单次均值 ${avgInputPerReq.toLocaleString()} tok（含缓存）`,
                  `Avg ${avgInputPerReq.toLocaleString()} / req (incl. cache)`,
                )
              : t("包含前缀缓存命中的输入", "Includes inputs served from prefix cache")}
          </p>
        </div>

        <div className="oc-token-card" data-usage="cache">
          <div className="oc-token-label">
            <span className="oc-token-icon"><Database size={15} /></span>
            <span>{t("前缀缓存命中", "Prefix cache hits")}</span>
            {cacheHitRate != null && (
              <span className="oc-cache-rate-pill">{cacheHitRate.toFixed(1)}%</span>
            )}
          </div>
          <strong title={count(data?.cached_tokens)}>
            {data?.cached_tokens != null ? (
              <SpringNumber value={data.cached_tokens} />
            ) : (
              "—"
            )}
          </strong>
          {cacheHitRate != null ? (
            <div className="oc-token-meter-wrap">
              <div className="oc-token-meter" aria-hidden="true">
                <span
                  className="oc-token-meter-cache"
                  style={{ width: `${Math.max(2, cacheHitRate)}%` }}
                />
              </div>
              <p>
                {t(
                  `复用 ${cacheHitRate.toFixed(1)}% 输入上下文，降低首字延迟`,
                  `${cacheHitRate.toFixed(1)}% prompt reuse for faster TTFT`,
                )}
              </p>
            </div>
          ) : (
            <p>{t("前缀缓存复用的输入 token", "Prompt tokens served from prefix cache")}</p>
          )}
        </div>
      </div>

      {data &&
        [
          { id: "input", label: t("输入", "Input"), measured: data.input_measured },
          { id: "output", label: t("输出", "Output"), measured: data.output_measured },
          { id: "cache", label: t("缓存", "Cache"), measured: data.cache_measured },
        ].some((item) => item.measured != null && item.measured < data.requests) && (
          <details className="oc-usage-coverage">
            <summary>
              {t("部分请求缺少用量记录", "Usage data is missing for some requests")}
            </summary>
            <p>
              {t(
                `输入 ${data.input_measured}/${data.requests} · 输出 ${data.output_measured}/${data.requests} · 缓存 ${data.cache_measured}/${data.requests}`,
                `Input ${data.input_measured}/${data.requests} · Output ${data.output_measured}/${data.requests} · Cache ${data.cache_measured}/${data.requests}`,
              )}
            </p>
          </details>
        )}

      {!!data?.requests && !!chartData.length && (
        <div className="oc-usage-trend">
          <div className="oc-usage-trend-head">
            <div>
              <h3>{t("分时段 Token 产出分布", "Token output distribution")}</h3>
            </div>
            <div className="oc-chart-legend" role="group" aria-label={t("图表图例", "Chart legend")}>
              <button
                type="button"
                className="oc-legend-chip"
                data-active={visibleSeries.output}
                onClick={() => toggleSeries("output")}
              >
                <span className="oc-legend-dot" style={{ background: "var(--primary)" }} />
                {t("输出", "Output")}
              </button>
              <button
                type="button"
                className="oc-legend-chip"
                data-active={visibleSeries.input}
                onClick={() => toggleSeries("input")}
              >
                <span className="oc-legend-dot" style={{ background: "var(--oc-input-color)" }} />
                {t("输入", "Input")}
              </button>
              <button
                type="button"
                className="oc-legend-chip"
                data-active={visibleSeries.cache}
                onClick={() => toggleSeries("cache")}
              >
                <span className="oc-legend-dot" style={{ background: "var(--oc-success)" }} />
                {t("缓存命中", "Cache hit")}
              </button>
            </div>
          </div>

          <ResponsiveContainer width="100%" height={224}>
            <BarChart
              data={chartData}
              margin={{ top: 10, right: 8, left: -6, bottom: 0 }}
              barGap={2}
              barCategoryGap="22%"
            >
              <defs>
                <linearGradient id={`oc-bar-out-${uid}`} x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stopColor="var(--primary)" stopOpacity={0.96} />
                  <stop offset="100%" stopColor="var(--primary)" stopOpacity={0.56} />
                </linearGradient>
                <linearGradient id={`oc-bar-in-${uid}`} x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stopColor="var(--oc-input-color)" stopOpacity={0.92} />
                  <stop offset="100%" stopColor="var(--oc-input-color)" stopOpacity={0.48} />
                </linearGradient>
                <linearGradient id={`oc-bar-cache-${uid}`} x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stopColor="var(--oc-success)" stopOpacity={0.92} />
                  <stop offset="100%" stopColor="var(--oc-success)" stopOpacity={0.44} />
                </linearGradient>
              </defs>
              <CartesianGrid
                vertical={false}
                stroke="var(--border)"
                strokeDasharray="3 4"
              />
              <XAxis
                dataKey="at"
                axisLine={false}
                tickLine={false}
                minTickGap={48}
                tick={{ fontSize: 11, fill: "var(--muted-foreground)" }}
                tickFormatter={(value) =>
                  new Date(value * 1000).toLocaleString(
                    t("zh-CN", "en-US"),
                    days === 7
                      ? { month: "short", day: "numeric" }
                      : { hour: "2-digit", minute: "2-digit", hour12: false },
                  )
                }
              />
              <YAxis
                width={52}
                axisLine={false}
                tickLine={false}
                tick={{ fontSize: 11, fill: "var(--muted-foreground)" }}
                tickFormatter={formatCompactAxis}
              />
              <Tooltip
                cursor={{ fill: "var(--muted)", opacity: 0.45, radius: 6 }}
                content={<UsageChartTooltip t={t} />}
              />
              {visibleSeries.output && (
                <Bar
                  dataKey="output_val"
                  name={t("输出", "Output")}
                  fill={`url(#oc-bar-out-${uid})`}
                  radius={[5, 5, 0, 0]}
                  maxBarSize={24}
                  isAnimationActive={false}
                />
              )}
              {visibleSeries.input && (
                <Bar
                  dataKey="input_val"
                  name={t("输入", "Input")}
                  fill={`url(#oc-bar-in-${uid})`}
                  radius={[5, 5, 0, 0]}
                  maxBarSize={24}
                  isAnimationActive={false}
                />
              )}
              {visibleSeries.cache && (
                <Bar
                  dataKey="cache_val"
                  name={t("缓存命中", "Cache hit")}
                  fill={`url(#oc-bar-cache-${uid})`}
                  radius={[5, 5, 0, 0]}
                  maxBarSize={20}
                  isAnimationActive={false}
                />
              )}
            </BarChart>
          </ResponsiveContainer>
        </div>
      )}

      {data?.requests === 0 && (
        <p className="oc-muted oc-spaced">
          {t(
            "当前筛选范围内还没有请求。完成聊天或 API 调用后，这里会显示产出分布。",
            "No requests in this range yet. Chat or make an API call to see usage distribution.",
          )}
        </p>
      )}
      <p className="oc-muted oc-chart-caption">
        {t(
          "按请求开始时间分桶统计 Studio 聊天、Agent 与 API 用量，每 5 秒自动刷新。",
          "Chat, Agent, and API usage is bucketed by request start time and refreshes every 5 s.",
        )}
      </p>
    </section>
  );
}
