// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useRef, useState } from "react";
import { Sparkles, Zap } from "lucide-react";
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

function useAnimatedNumber(target: number, durationMs = 340): number {
  const [display, setDisplay] = useState(target);
  const fromRef = useRef(target);
  useEffect(() => {
    const startVal = fromRef.current;
    if (
      !Number.isFinite(target) ||
      Math.abs(target - startVal) < 0.01 ||
      (typeof matchMedia !== "undefined" &&
        matchMedia("(prefers-reduced-motion: reduce)").matches)
    ) {
      fromRef.current = target;
      setDisplay(target);
      return;
    }
    let raf = 0;
    const t0 = performance.now();
    const tick = (now: number) => {
      const p = Math.min(1, (now - t0) / durationMs);
      // Ease-out cubic
      const eased = 1 - (1 - p) ** 3;
      const next = startVal + (target - startVal) * eased;
      fromRef.current = next;
      setDisplay(next);
      if (p < 1) raf = requestAnimationFrame(tick);
      else fromRef.current = target;
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [target, durationMs]);
  return display;
}

function shortTokens(tokens: number): string {
  if (tokens >= 1_000_000) return `${(tokens / 1_000_000).toFixed(1)}M`;
  if (tokens >= 1024) return `${Math.round(tokens / 1024)}K`;
  return String(Math.max(0, Math.round(tokens)));
}

function clampPct(value: number): number {
  return Math.max(0, Math.min(100, value));
}

const STATUS_META = {
  ok: { zh: "充裕", en: "Good" },
  tight: { zh: "偏紧", en: "Tight" },
  overflow: { zh: "不足", en: "Overflow" },
  unknown: { zh: "未知", en: "—" },
} as const;

export function VramMeter({
  estimate,
  compact = false,
  totalHostGpus,
}: {
  estimate?: VramEstimate | null;
  compact?: boolean;
  totalHostGpus?: number;
}) {
  const t = useText();
  const safeEst = estimate && estimate.min_gpu_vram_gb > 0 ? estimate : null;

  const animStatic = useAnimatedNumber(safeEst?.static_per_gpu_gb ?? 0);
  const animWeight = useAnimatedNumber(safeEst?.weights_per_gpu_gb ?? 0);
  const animDraft = useAnimatedNumber(safeEst?.draft_per_gpu_gb ?? 0);
  const animRuntime = useAnimatedNumber(safeEst?.runtime_overhead_per_gpu_gb ?? 0);
  const animKv = useAnimatedNumber(safeEst?.kv_pool_per_gpu_gb ?? 0);
  const animTokens = useAnimatedNumber(safeEst?.estimated_max_kv_tokens ?? 0);

  if (!safeEst) return null;

  const cap = safeEst.min_gpu_vram_gb;
  const weightPct = clampPct((safeEst.weights_per_gpu_gb / cap) * 100);
  const draftPct = clampPct((safeEst.draft_per_gpu_gb / cap) * 100);
  const runtimePct = clampPct((safeEst.runtime_overhead_per_gpu_gb / cap) * 100);
  const usedBasePct = Math.min(100, weightPct + draftPct + runtimePct);
  const kvPct = clampPct(
    Math.min(100 - usedBasePct, (safeEst.kv_pool_per_gpu_gb / cap) * 100),
  );
  const limitPct = clampPct(safeEst.utilization * 100);
  const meta = STATUS_META[safeEst.status] || STATUS_META.unknown;
  const tp = safeEst.tensor_parallel_size;
  const slotCount = Math.max(tp, Math.min(8, totalHostGpus || tp));
  const gpuTag = `${tp}×${Math.round(cap)}G`;

  if (compact) {
    return (
      <div className="oc-vram-compact" data-status={safeEst.status}>
        <div className="oc-vram-compact-head">
          <span className="oc-vram-compact-nums">
            <b>
              {safeEst.status === "overflow"
                ? `${safeEst.min_required_per_gpu_gb.toFixed(1)}G`
                : `${safeEst.static_per_gpu_gb.toFixed(1)}G`}
            </b>
            <span>/{Math.round(cap)}G</span>
            <span className="oc-vram-sep">·</span>
            <span>{gpuTag}</span>
          </span>
          <span className="oc-vram-badge" data-status={safeEst.status}>
            <i />
            {t(meta.zh, meta.en)}
          </span>
        </div>
        <div
          className="oc-vram-bar"
          role="img"
          aria-label={t(safeEst.advice_zh, safeEst.advice_en)}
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
          <i className="oc-vram-limit-mark" style={{ left: `${limitPct}%` }} />
        </div>
      </div>
    );
  }

  return (
    <div className="oc-panel oc-vram-panel" data-status={safeEst.status}>
      <div className="oc-vram-hero">
        <div className="oc-vram-readout">
          <span className="oc-vram-big">
            {animStatic.toFixed(1)}
            <small> / {Math.round(cap)} GB</small>
          </span>
          <span className="oc-vram-subchip">
            <Zap size={12} aria-hidden="true" />
            ~{shortTokens(animTokens)} KV
          </span>
        </div>
        <div className="oc-vram-right">
          <div className="oc-vram-gpu-chips" aria-label={gpuTag} title={gpuTag}>
            {Array.from({ length: slotCount }, (_, idx) => {
              const active = idx < tp;
              return (
                <span
                  key={idx}
                  className="oc-vram-gpu-chip"
                  data-active={active || undefined}
                >
                  <i
                    style={{
                      height: active
                        ? `${Math.min(100, usedBasePct + kvPct)}%`
                        : "0%",
                    }}
                  />
                </span>
              );
            })}
            <span className="oc-vram-gpu-tag">{gpuTag}</span>
          </div>
          <span className="oc-vram-badge" data-status={safeEst.status}>
            <i />
            {t(meta.zh, meta.en)}
          </span>
        </div>
      </div>

      <div
        className="oc-vram-bar oc-vram-bar-lg"
        role="img"
        aria-label={t(safeEst.advice_zh, safeEst.advice_en)}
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
          data-cap={`${Math.round(limitPct)}%`}
        />
      </div>

      <div className="oc-vram-legend">
        <span>
          <i className="oc-vram-dot oc-vram-seg-weight" />
          {t("权重", "Weights")} <b>{animWeight.toFixed(1)}G</b>
        </span>
        {safeEst.draft_per_gpu_gb > 0 && (
          <span className="oc-vram-legend-pop">
            <i className="oc-vram-dot oc-vram-seg-draft" />
            DFlash2 <b>{animDraft.toFixed(1)}G</b>
          </span>
        )}
        <span>
          <i className="oc-vram-dot oc-vram-seg-runtime" />
          {t("框架", "Runtime")} <b>{animRuntime.toFixed(1)}G</b>
        </span>
        <span>
          <i className="oc-vram-dot oc-vram-seg-kv" />
          KV <b>{animKv.toFixed(1)}G</b>
        </span>
      </div>

      {safeEst.status !== "ok" && (
        <div className="oc-vram-alert" data-status={safeEst.status}>
          <Sparkles size={13} aria-hidden="true" />
          <span>{t(safeEst.advice_zh, safeEst.advice_en)}</span>
        </div>
      )}
    </div>
  );
}
