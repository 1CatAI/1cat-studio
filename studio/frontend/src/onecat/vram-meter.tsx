// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { Cpu } from "lucide-react";
import { useText } from "./common";

export type VramEstimate = {
  status: "ok" | "tight" | "overflow" | "unknown";
  gpu_count: number;
  tensor_parallel_size: number;
  min_gpu_vram_gb: number;
  total_gpu_vram_gb: number;
  utilization: number;
  budget_per_gpu_gb: number;
  weights_total_gb: number;
  weights_per_gpu_gb: number;
  draft_total_gb: number;
  draft_per_gpu_gb: number;
  runtime_overhead_per_gpu_gb: number;
  static_per_gpu_gb: number;
  kv_pool_per_gpu_gb: number;
  kv_one_seq_per_gpu_gb: number;
  min_required_per_gpu_gb: number;
  estimated_allocated_per_gpu_gb: number;
  estimated_total_static_gb: number;
  estimated_max_kv_tokens: number;
  full_context_slots: number;
  max_model_len: number;
  max_num_seqs: number;
  kv_dtype_effective: string;
  kv_bytes_per_token_per_gpu: number;
  spec_source: string;
  advice_zh: string;
  advice_en: string;
};

function shortTokens(tokens: number): string {
  if (tokens >= 1_000_000) return `${(tokens / 1_000_000).toFixed(1)}M`;
  if (tokens >= 1024) return `${Math.round(tokens / 1024)}K`;
  return String(Math.max(0, tokens));
}

function clampPct(value: number): number {
  return Math.max(0, Math.min(100, value));
}

const STATUS_META = {
  ok: { zh: "显存充裕", en: "Fits comfortably", color: "#22c55e" },
  tight: { zh: "显存偏紧", en: "Tight fit", color: "#f59e0b" },
  overflow: { zh: "显存不足", en: "Exceeds VRAM", color: "#ef4444" },
  unknown: { zh: "等待显卡信息", en: "Awaiting GPU info", color: "#94a3b8" },
} as const;

export function VramMeter({
  estimate,
  compact = false,
}: {
  estimate?: VramEstimate | null;
  compact?: boolean;
}) {
  const t = useText();
  if (!estimate || estimate.min_gpu_vram_gb <= 0) return null;

  const cap = estimate.min_gpu_vram_gb;
  const weightPct = clampPct((estimate.weights_per_gpu_gb / cap) * 100);
  const draftPct = clampPct((estimate.draft_per_gpu_gb / cap) * 100);
  const runtimePct = clampPct((estimate.runtime_overhead_per_gpu_gb / cap) * 100);
  const usedBasePct = Math.min(100, weightPct + draftPct + runtimePct);
  const kvPct = clampPct(
    Math.min(100 - usedBasePct, (estimate.kv_pool_per_gpu_gb / cap) * 100),
  );
  const limitPct = clampPct(estimate.utilization * 100);
  const meta = STATUS_META[estimate.status] || STATUS_META.unknown;
  const gpuTag = `${estimate.tensor_parallel_size}×${Math.round(cap)} GB`;

  if (compact) {
    return (
      <div className="oc-vram-compact" data-status={estimate.status}>
        <div className="oc-vram-compact-head">
          <span>
            {estimate.status === "overflow"
              ? t(
                  `需 ${estimate.min_required_per_gpu_gb.toFixed(1)} GB/卡（本机 ${gpuTag}）`,
                  `Needs ${estimate.min_required_per_gpu_gb.toFixed(1)} GB/GPU (${gpuTag})`,
                )
              : t(
                  `约 ${estimate.static_per_gpu_gb.toFixed(1)} GB/卡 · KV 余量 ${estimate.kv_pool_per_gpu_gb.toFixed(1)} GB（${gpuTag}）`,
                  `~${estimate.static_per_gpu_gb.toFixed(1)} GB/GPU · ${estimate.kv_pool_per_gpu_gb.toFixed(1)} GB KV (${gpuTag})`,
                )}
          </span>
          <strong style={{ color: meta.color }}>{t(meta.zh, meta.en)}</strong>
        </div>
        <div
          className="oc-vram-bar"
          role="img"
          aria-label={t(estimate.advice_zh, estimate.advice_en)}
        >
          <span
            className="oc-vram-seg-weight"
            style={{ width: `${Math.min(100, weightPct)}%` }}
          />
          {draftPct > 0 && (
            <span
              className="oc-vram-seg-draft"
              style={{ width: `${Math.min(100 - weightPct, draftPct)}%` }}
            />
          )}
          <span
            className="oc-vram-seg-runtime"
            style={{
              width: `${Math.min(Math.max(0, 100 - weightPct - draftPct), runtimePct)}%`,
            }}
          />
          {kvPct > 0 && (
            <span className="oc-vram-seg-kv" style={{ width: `${kvPct}%` }} />
          )}
          <i
            className="oc-vram-limit-mark"
            style={{ left: `${limitPct}%` }}
            title={`${t("显存上限", "Utilization cap")} ${Math.round(limitPct)}%`}
          />
        </div>
      </div>
    );
  }

  return (
    <div className="oc-panel oc-vram-panel" data-status={estimate.status}>
      <div className="oc-vram-head">
        <span className="oc-vram-title">
          <Cpu size={15} aria-hidden="true" />
          <strong>{t("显存占用预估", "Estimated VRAM usage")}</strong>
          <small className="oc-muted">
            {gpuTag} · {t("上限", "Cap")} {estimate.budget_per_gpu_gb.toFixed(1)} GB/
            {t("卡", "GPU")} ({Math.round(limitPct)}%)
          </small>
        </span>
        <span className="oc-vram-pill" style={{ color: meta.color }}>
          {t(meta.zh, meta.en)}
        </span>
      </div>

      <div
        className="oc-vram-bar oc-vram-bar-lg"
        role="img"
        aria-label={t(estimate.advice_zh, estimate.advice_en)}
      >
        <span
          className="oc-vram-seg-weight"
          style={{ width: `${Math.min(100, weightPct)}%` }}
          title={`${t("模型权重", "Weights")}: ${estimate.weights_per_gpu_gb.toFixed(2)} GB/GPU`}
        />
        {draftPct > 0 && (
          <span
            className="oc-vram-seg-draft"
            style={{ width: `${Math.min(100 - weightPct, draftPct)}%` }}
            title={`${t("DFlash2 草稿", "DFlash2 draft")}: ${estimate.draft_per_gpu_gb.toFixed(2)} GB/GPU`}
          />
        )}
        <span
          className="oc-vram-seg-runtime"
          style={{
            width: `${Math.min(Math.max(0, 100 - weightPct - draftPct), runtimePct)}%`,
          }}
          title={`${t("运行开销", "Runtime overhead")}: ${estimate.runtime_overhead_per_gpu_gb.toFixed(2)} GB/GPU`}
        />
        {kvPct > 0 && (
          <span
            className="oc-vram-seg-kv"
            style={{ width: `${kvPct}%` }}
            title={`${t("可用 KV 显存池", "Available KV pool")}: ${estimate.kv_pool_per_gpu_gb.toFixed(2)} GB/GPU`}
          />
        )}
        <i
          className="oc-vram-limit-mark"
          style={{ left: `${limitPct}%` }}
          title={`${t("显存上限", "Utilization cap")} ${Math.round(limitPct)}%`}
        />
      </div>

      <div className="oc-vram-legend">
        <span>
          <i className="oc-vram-dot oc-vram-seg-weight" />
          {t("模型权重", "Weights")} {estimate.weights_per_gpu_gb.toFixed(1)} GB
        </span>
        {estimate.draft_per_gpu_gb > 0 && (
          <span>
            <i className="oc-vram-dot oc-vram-seg-draft" />
            {t("DFlash2 草稿", "DFlash2 draft")} {estimate.draft_per_gpu_gb.toFixed(1)} GB
          </span>
        )}
        <span>
          <i className="oc-vram-dot oc-vram-seg-runtime" />
          {t("框架与状态", "Runtime")} {estimate.runtime_overhead_per_gpu_gb.toFixed(1)} GB
        </span>
        <span>
          <i className="oc-vram-dot oc-vram-seg-kv" />
          {t("KV 显存池", "KV pool")} {estimate.kv_pool_per_gpu_gb.toFixed(1)} GB
        </span>
      </div>

      <div className="oc-vram-stats">
        <span>
          {t("最低单卡需求", "Min / GPU")}:{" "}
          <b>
            {estimate.min_required_per_gpu_gb.toFixed(1)} / {cap.toFixed(0)} GB
          </b>
        </span>
        <span>
          {t("整机基础占用", "Total base")}:{" "}
          <b>
            {estimate.estimated_total_static_gb.toFixed(1)} /{" "}
            {estimate.total_gpu_vram_gb.toFixed(0)} GB
          </b>
        </span>
        <span>
          {t("KV 可承载", "KV capacity")}:{" "}
          <b>
            ~{shortTokens(estimate.estimated_max_kv_tokens)} tokens
          </b>
        </span>
      </div>

      <small
        className={
          estimate.status === "overflow"
            ? "oc-vram-advice oc-status-warn"
            : "oc-vram-advice oc-muted"
        }
      >
        {t(estimate.advice_zh, estimate.advice_en)}
      </small>
    </div>
  );
}
