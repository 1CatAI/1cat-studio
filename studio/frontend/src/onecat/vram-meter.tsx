// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { motion } from "motion/react";
import { Sparkles, Zap } from "lucide-react";
import { useText } from "./common";
import { SPRING, SpringNumber, useInterfaceMotion } from "./motion";

export type VramEstimate = {
  status: "ok" | "tight" | "overflow" | "unknown";
  gpu_count: number;
  tensor_parallel_size: number;
  min_gpu_vram_gb: number;
  total_gpu_vram_gb: number;
  utilization: number;
  budget_per_gpu_gb: number;
  external_used_per_gpu_gb?: number;
  external_bottleneck_gpu?: number | null;
  min_available_per_gpu_gb?: number;
  headroom_after_alloc_gb?: number | null;
  recommended_utilization?: number | null;
  weights_total_gb: number;
  weights_per_gpu_gb: number;
  offloaded_weights_gb?: number;
  has_ple_ngram?: boolean;
  ple_offload?: "auto" | "ram" | "disk";
  ple_resolved_mode?: "ram" | "disk" | null;
  ple_ram_tight?: boolean;
  host_ram_total_gb?: number;
  host_ram_available_gb?: number;
  ple_ram_recommended_gb?: number;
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
  v2_gpu_kv_capacity_tokens?: number | null;
  v2_host_kv?: {
    mode?: string;
    total_host_ram_bytes?: number;
    active_host_bytes_per_rank?: number;
    prefix_hicache_bytes_per_rank?: number;
    total_capacity_tokens?: number;
    l1_hot_capacity_tokens?: number;
    kv_replica_group_size?: number;
  } | null;
  v2_prefix_state?: {
    kind?: string;
    l1_gpu_slots?: number;
    l2_host_slots?: number;
    l2_host_bytes_per_rank?: number;
    l2_auto_enabled?: boolean;
  } | null;
};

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
  onApplyUtilization,
}: {
  estimate?: VramEstimate | null;
  compact?: boolean;
  totalHostGpus?: number;
  onApplyUtilization?: (utilization: number) => void;
}) {
  const t = useText();
  const { enabled } = useInterfaceMotion();
  const safeEst = estimate && estimate.min_gpu_vram_gb > 0 ? estimate : null;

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
  const barTransition = enabled ? SPRING.fluid : { duration: 0 };

  const tokens = safeEst.estimated_max_kv_tokens;
  const tokenUnit = tokens >= 1_000_000 ? "M" : tokens >= 1024 ? "K" : "";
  const tokenDisplay =
    tokens >= 1_000_000
      ? Number((tokens / 1_000_000).toFixed(1))
      : tokens >= 1024
        ? Math.round(tokens / 1024)
        : Math.max(0, Math.round(tokens));

  if (compact) {
    return (
      <div className="oc-vram-compact" data-status={safeEst.status}>
        <div className="oc-vram-compact-head">
          <span className="oc-vram-compact-nums">
            <b>
              <SpringNumber
                value={
                  safeEst.status === "overflow"
                    ? Number(safeEst.min_required_per_gpu_gb.toFixed(1))
                    : Number(safeEst.static_per_gpu_gb.toFixed(1))
                }
                format={{ minimumFractionDigits: 1, maximumFractionDigits: 1 }}
                suffix="G"
              />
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
        {(safeEst.offloaded_weights_gb ?? 0) >= 1 && (
          <div className="oc-muted" style={{ fontSize: 11, marginTop: 4 }}>
            {safeEst.ple_resolved_mode === "disk"
              ? t(
                  `另 ${safeEst.offloaded_weights_gb!.toFixed(1)} GB N-gram 放硬盘直读（~1.5 GB 缓存，0 显存）`,
                  `+${safeEst.offloaded_weights_gb!.toFixed(1)} GB N-gram on disk mmap (~1.5 GB cache, 0 VRAM)`,
                )
              : t(
                  `另 ${safeEst.offloaded_weights_gb!.toFixed(1)} GB N-gram 驻内存/硬盘，不占显存`,
                  `+${safeEst.offloaded_weights_gb!.toFixed(1)} GB N-gram in RAM/disk (not VRAM)`,
                )}
          </div>
        )}
      </div>
    );
  }

  return (
    <div
      className="oc-panel oc-vram-panel"
      data-status={safeEst.status}
    >
      <div className="oc-vram-hero">
        <div className="oc-vram-readout">
          <span className="oc-vram-big">
            <SpringNumber
              value={Number(safeEst.static_per_gpu_gb.toFixed(1))}
              format={{ minimumFractionDigits: 1, maximumFractionDigits: 1 }}
            />
            <small> / {Math.round(cap)} GB</small>
          </span>
          <span className="oc-vram-subchip">
            <Zap size={12} aria-hidden="true" />
            <SpringNumber
              value={tokenDisplay}
              prefix="~"
              suffix={`${tokenUnit} KV`}
              format={
                tokenUnit === "M"
                  ? { minimumFractionDigits: 1, maximumFractionDigits: 1 }
                  : { maximumFractionDigits: 0 }
              }
            />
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
                  <motion.i
                    style={{ height: "100%", transformOrigin: "bottom center" }}
                    animate={{
                      scaleY: active
                        ? Math.min(1, (usedBasePct + kvPct) / 100)
                        : 0,
                    }}
                    transition={barTransition}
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
        <motion.span
          className="oc-vram-seg-weight"
          animate={{ width: `${Math.min(100, weightPct)}%` }}
          transition={barTransition}
        />
        {draftPct > 0 && (
          <motion.span
            className="oc-vram-seg-draft"
            animate={{ width: `${Math.min(100 - weightPct, draftPct)}%` }}
            transition={barTransition}
          />
        )}
        <motion.span
          className="oc-vram-seg-runtime"
          animate={{
            width: `${Math.min(Math.max(0, 100 - weightPct - draftPct), runtimePct)}%`,
          }}
          transition={barTransition}
        />
        {kvPct > 0 && (
          <motion.span
            className="oc-vram-seg-kv"
            animate={{ width: `${kvPct}%` }}
            transition={barTransition}
          />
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
          {t("权重", "Weights")}{" "}
          <b>
            <SpringNumber
              value={Number(safeEst.weights_per_gpu_gb.toFixed(1))}
              format={{ minimumFractionDigits: 1, maximumFractionDigits: 1 }}
              suffix="G"
            />
          </b>
        </span>
        {safeEst.draft_per_gpu_gb > 0 && (
          <span className="oc-vram-legend-pop">
            <i className="oc-vram-dot oc-vram-seg-draft" />
            DFlash2{" "}
            <b>
              <SpringNumber
                value={Number(safeEst.draft_per_gpu_gb.toFixed(1))}
                format={{ minimumFractionDigits: 1, maximumFractionDigits: 1 }}
                suffix="G"
              />
            </b>
          </span>
        )}
        <span>
          <i className="oc-vram-dot oc-vram-seg-runtime" />
          {t("框架", "Runtime")}{" "}
          <b>
            <SpringNumber
              value={Number(safeEst.runtime_overhead_per_gpu_gb.toFixed(1))}
              format={{ minimumFractionDigits: 1, maximumFractionDigits: 1 }}
              suffix="G"
            />
          </b>
        </span>
        <span>
          <i className="oc-vram-dot oc-vram-seg-kv" />
          KV{" "}
          <b>
            <SpringNumber
              value={Number(safeEst.kv_pool_per_gpu_gb.toFixed(1))}
              format={{ minimumFractionDigits: 1, maximumFractionDigits: 1 }}
              suffix="G"
            />
          </b>
        </span>
        {(safeEst.external_used_per_gpu_gb ?? 0) >= 0.5 && (
          <span>
            <i
              className="oc-vram-dot"
              style={{ background: "var(--oc-warn, #f59e0b)" }}
            />
            {t("外部占用", "External")}{" "}
            <b>{safeEst.external_used_per_gpu_gb!.toFixed(1)}G</b>
          </span>
        )}
        {(safeEst.offloaded_weights_gb ?? 0) >= 1 && (
          <span>
            {safeEst.ple_resolved_mode === "disk"
              ? t("硬盘 N-gram", "Disk N-gram")
              : t("内存 N-gram", "RAM N-gram")}{" "}
            <b>{safeEst.offloaded_weights_gb!.toFixed(1)}G</b>
          </span>
        )}
        {safeEst.v2_host_kv?.mode === "unified_active_sparse" &&
          (safeEst.v2_host_kv.l1_hot_capacity_tokens ?? 0) > 0 && (
            <span>
              {t("GPU 热区", "GPU L1")}{" "}
              <b>
                {safeEst.v2_host_kv.l1_hot_capacity_tokens! >= 1_000_000
                  ? `${(safeEst.v2_host_kv.l1_hot_capacity_tokens! / 1_000_000).toFixed(1)}M`
                  : `${Math.round(safeEst.v2_host_kv.l1_hot_capacity_tokens! / 1024)}K`}
              </b>
              {" · "}
              {t("Host KV 扩容", "Host KV")}{" "}
              <b>
                {safeEst.v2_host_kv.total_host_ram_bytes
                  ? `${(safeEst.v2_host_kv.total_host_ram_bytes / 1024 ** 3).toFixed(0)}G`
                  : "ON"}
              </b>
            </span>
          )}
        {safeEst.v2_prefix_state &&
          (safeEst.v2_prefix_state.l2_host_slots ?? 0) > 0 && (
            <span>
              {t("L2 状态池", "L2 State")}{" "}
              <b>
                L1 {safeEst.v2_prefix_state.l1_gpu_slots ?? 0} / L2{" "}
                {safeEst.v2_prefix_state.l2_host_slots}
              </b>
            </span>
          )}
      </div>

      {(safeEst.status !== "ok" || safeEst.ple_ram_tight) && (
        <div
          className="oc-vram-alert"
          data-status={safeEst.status !== "ok" ? safeEst.status : "tight"}
        >
          <Sparkles size={13} aria-hidden="true" />
          <span style={{ flex: 1 }}>{t(safeEst.advice_zh, safeEst.advice_en)}</span>
          {onApplyUtilization &&
            safeEst.recommended_utilization != null &&
            safeEst.recommended_utilization < safeEst.utilization && (
              <button
                type="button"
                className="oc-ctx-pill"
                style={{ flexShrink: 0 }}
                onClick={() => onApplyUtilization(safeEst.recommended_utilization!)}
              >
                {t(
                  `调至 ${Math.round(safeEst.recommended_utilization * 100)}%`,
                  `Set ${Math.round(safeEst.recommended_utilization * 100)}%`,
                )}
              </button>
            )}
        </div>
      )}
    </div>
  );
}
