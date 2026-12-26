// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useId, useState } from "react";
import {
  Activity,
  ArrowDownLeft,
  ArrowUpRight,
  CheckCircle2,
  ChevronDown,
  Database,
  Flame,
  Network,
  Zap,
} from "lucide-react";
import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { useQuery } from "./api";
import { bytes, useText } from "./common";
import { SpringNumber, useInterfaceMotion } from "./motion";

export type NVLinkGpu = {
  index: number;
  uuid: string;
  name: string;
  pci_bus_id: string;
  active_links: number;
  tx_gbps: number;
  rx_gbps: number;
  max_link_gbps: number;
  power_w?: number | null;
  utilization?: number | null;
  temperature_c?: number | null;
  memory_pct?: number | null;
  pcie_tx_mbps?: number | null;
  pcie_rx_mbps?: number | null;
};

export type NVLinkLane = {
  gpu: number;
  link: number;
  peer_gpu: number | null;
  remote_link?: number | null;
  errors?: number;
  tx_gbps: number;
  rx_gbps: number;
  speed_gbps: number;
  version: string;
};

export type NVLinkPair = {
  id: string;
  a: number;
  b: number | null;
  peer_type: "gpu" | "nvswitch" | "other";
  lane_count: number;
  version: string;
  per_lane_gbps: number;
  capacity_gbps: number;
  tx_gbps: number;
  rx_gbps: number;
  total_gbps: number;
  utilization_pct: number;
  cumulative_bytes?: number;
  errors?: number;
  lanes: NVLinkLane[];
};

export type NVLinkPoint = {
  t: number;
  tx_gbps: number;
  rx_gbps: number;
  total_gbps: number;
  ops_per_sec?: number;
};

export type NVLinkSnapshot = {
  available: boolean;
  reason?: string | null;
  error?: string | null;
  timestamp?: number;
  telemetry_mode?: "hardware_nvml" | "engine_live" | "topology_only";
  telemetry_source?: string | null;
  hardware_counters_supported?: boolean;
  topology_kind?: "nvswitch" | "mesh" | "p2p" | "pcie";
  link_version?: string;
  per_lane_gbps?: number;
  active_gpu_count?: number;
  total_lanes?: number;
  total_tx_gbps?: number;
  total_rx_gbps?: number;
  total_gbps?: number;
  peak_gbps?: number;
  session_bytes?: number;
  ops_per_sec?: number | null;
  max_aggregate_gbps?: number;
  gpus: NVLinkGpu[];
  pairs: NVLinkPair[];
  history?: NVLinkPoint[];
};

const RATE_ONE_DEC = { minimumFractionDigits: 1, maximumFractionDigits: 1 } as const;
const RATE_TWO_DEC = { minimumFractionDigits: 2, maximumFractionDigits: 2 } as const;
const SCOPE_TOOLTIP_STYLE = {
  background: "rgba(13, 16, 23, 0.94)",
  border: "1px solid rgba(56, 189, 248, 0.25)",
  borderRadius: 12,
  color: "#f8fafc",
  fontSize: 12,
  boxShadow: "0 12px 32px rgba(0,0,0,0.5)",
} as const;
const SCOPE_AXIS_TICK = { fontSize: 10, fill: "#94a3b8" } as const;

function fmtRate(gbps: number): string {
  if (!Number.isFinite(gbps) || gbps < 0.0005) return "0.00 GB/s";
  if (gbps < 1.0) {
    const mbps = gbps * 1000;
    return mbps >= 100 ? `${Math.round(mbps)} MB/s` : `${mbps.toFixed(1)} MB/s`;
  }
  if (gbps >= 100) return `${gbps.toFixed(1)} GB/s`;
  return `${gbps.toFixed(2)} GB/s`;
}

function fmtShortRate(gbps: number): string {
  if (!Number.isFinite(gbps) || gbps < 0.0005) return "0";
  if (gbps < 1.0) return `${Math.round(gbps * 1000)}M`;
  if (gbps >= 100) return `${gbps.toFixed(0)}G`;
  return `${gbps.toFixed(1)}G`;
}

function shortGpuName(name: string): string {
  return name
    .replace(/^NVIDIA\s+/i, "")
    .replace(/^Tesla\s+/i, "")
    .replace(/-SXM2-32GB/i, " SXM2")
    .replace(/-SXM4-80GB/i, " SXM4")
    .slice(0, 18);
}

type NodePos = { x: number; y: number };

function layoutNodes(gpus: NVLinkGpu[], hasSwitch: boolean): {
  nodes: Record<number, NodePos>;
  switchPos?: NodePos;
  width: number;
  height: number;
  cardW: number;
  cardH: number;
} {
  const count = gpus.length;
  const dense = count > 4;
  const cardW = dense ? 136 : 156;
  const cardH = dense ? 68 : 76;
  const width = dense ? 780 : 620;
  const height = dense ? (hasSwitch ? 370 : 460) : 340;
  const nodes: Record<number, NodePos> = {};

  if (hasSwitch) {
    const switchPos = { x: width / 2, y: height / 2 };
    const topCount = Math.ceil(count / 2);
    const botCount = count - topCount;
    const marginX = cardW / 2 + 24;
    const placeRow = (rowCount: number, y: number, startIdx: number) => {
      if (rowCount === 1) {
        nodes[gpus[startIdx].index] = { x: width / 2, y };
        return;
      }
      const span = width - marginX * 2;
      for (let j = 0; j < rowCount; j++) {
        nodes[gpus[startIdx + j].index] = {
          x: marginX + (span * j) / (rowCount - 1),
          y,
        };
      }
    };
    placeRow(topCount, cardH / 2 + 20, 0);
    if (botCount > 0) placeRow(botCount, height - cardH / 2 - 20, topCount);
    return { nodes, switchPos, width, height, cardW, cardH };
  }

  if (count === 2) {
    nodes[gpus[0].index] = { x: 140, y: height / 2 };
    nodes[gpus[1].index] = { x: width - 140, y: height / 2 };
    return { nodes, width, height, cardW, cardH };
  }

  if (count === 4) {
    nodes[gpus[0].index] = { x: 122, y: 68 };
    nodes[gpus[1].index] = { x: width - 122, y: 68 };
    nodes[gpus[2].index] = { x: 122, y: height - 68 };
    nodes[gpus[3].index] = { x: width - 122, y: height - 68 };
    return { nodes, width, height, cardW, cardH };
  }

  const cx = width / 2;
  const cy = height / 2;
  const rx = width / 2 - cardW / 2 - 24;
  const ry = height / 2 - cardH / 2 - 24;
  gpus.forEach((g, i) => {
    const angle = -Math.PI / 2 + (2 * Math.PI * i) / Math.max(1, count);
    nodes[g.index] = {
      x: cx + rx * Math.cos(angle),
      y: cy + ry * Math.sin(angle),
    };
  });
  return { nodes, width, height, cardW, cardH };
}

function heatStroke(gbps: number, utilPct: number, dir: "tx" | "rx"): string {
  if (gbps < 0.002) {
    return dir === "tx" ? "rgba(56, 189, 248, 0.28)" : "rgba(255, 107, 66, 0.22)";
  }
  if (utilPct >= 55) return "#fbbf24";
  return dir === "tx" ? "#38bdf8" : "#ff6b42";
}

// Quantize photon durations into clean tiers so SMIL <animateMotion> stays silky-smooth
// instead of resetting every 1s tick on minor decimal jitter.
function pulseDuration(gbps: number): number {
  if (gbps < 0.002) return 3.6;
  if (gbps >= 25) return 0.45;
  if (gbps >= 10) return 0.65;
  if (gbps >= 3) return 0.95;
  if (gbps >= 0.5) return 1.35;
  return 1.85;
}

function photonCount(gbps: number, dense: boolean): number {
  if (gbps < 0.002) return 1;
  if (dense) return gbps >= 10 ? 2 : 1;
  if (gbps >= 20) return 4;
  if (gbps >= 5) return 3;
  return 2;
}

export function NVLinkPanel() {
  const t = useText();
  const uid = useId().replace(/:/g, "");
  const { enabled: motionEnabled } = useInterfaceMotion();
  const { data } = useQuery<NVLinkSnapshot>("/api/gpu/nvlink", 1000);
  const [focusGpu, setFocusGpu] = useState<number | null>(null);
  const [expandedPair, setExpandedPair] = useState<string | null>(null);

  if (!data) {
    return (
      <section className="perf-nvlink perf-nvlink-unavailable" aria-label={t("NVLink 实时互联", "NVLink interconnect")}>
        <header className="perf-nvlink-head">
          <h2><Network size={18} />{t("NVLink 实时互联", "NVLink interconnect")}</h2>
          <span className="perf-nvlink-badge muted">{t("检测中…", "Detecting…")}</span>
        </header>
      </section>
    );
  }

  if (!data.available) {
    return (
      <section className="perf-nvlink perf-nvlink-unavailable" aria-label={t("NVLink 实时互联", "NVLink interconnect")}>
        <header className="perf-nvlink-head">
          <h2><Network size={18} />{t("NVLink 实时互联", "NVLink interconnect")}</h2>
          <span className="perf-nvlink-badge muted" data-testid="nvlink-unavailable">
            {t("不可用", "Unavailable")}
          </span>
        </header>
        <p className="perf-nvlink-empty-note">
          {data.reason === "no_gpu"
            ? t("当前未检测到可用 NVIDIA GPU。", "No compatible NVIDIA GPUs detected.")
            : t(
                "当前显卡采用 PCIe 总线互联，未检测到 NVLink 高速通道。",
                "GPUs are connected over PCIe; no active NVLink lanes detected.",
              )}
        </p>
      </section>
    );
  }

  const activeGpus = data.gpus.filter((g) => g.active_links > 0);
  const displayGpus = activeGpus.length ? activeGpus : data.gpus;
  const hasSwitch = data.topology_kind === "nvswitch";
  const denseLayout = displayGpus.length > 4;
  const { nodes, switchPos, width, height, cardW, cardH } = layoutNodes(displayGpus, hasSwitch);

  const totalRate = data.total_gbps || 0;
  const totalTx = data.total_tx_gbps || 0;
  const totalRx = data.total_rx_gbps || 0;
  const peakRate = data.peak_gbps || 0;
  const sessionBytes = data.session_bytes || 0;
  const maxAgg = data.max_aggregate_gbps || 1;
  const heatRatio = Math.min(1, totalRate / Math.max(12, maxAgg * 0.35));
  const isFlowing = totalRate >= 0.005;
  const isSubGb = totalRate > 0 && totalRate < 1.0;

  const topoLabel =
    data.topology_kind === "nvswitch"
      ? t("NVSwitch 交换矩阵", "NVSwitch fabric")
      : data.topology_kind === "mesh"
        ? t(`${displayGpus.length} 卡全互联 Mesh`, `${displayGpus.length}-GPU Full Mesh`)
        : t("点对点直连", "Peer-to-Peer");

  const sourceBadge =
    data.telemetry_mode === "hardware_nvml"
      ? t("硬件 NVML 直采", "Hardware NVML")
      : data.telemetry_mode === "engine_live"
        ? t("1CatRT 引擎直采", "1CatRT Engine Live")
        : t("物理拓扑就绪", "Topology Ready");

  const visiblePairs =
    focusGpu == null
      ? data.pairs
      : data.pairs.filter((p) => p.a === focusGpu || p.b === focusGpu);

  const historyPoints = (data.history || []).map((p) => ({
    t: p.t,
    tx: p.tx_gbps,
    rx: p.rx_gbps,
    total: p.total_gbps,
  }));

  const glowCyanId = `nv-glow-c-${uid}`;
  const glowCoralId = `nv-glow-o-${uid}`;
  const gridPatId = `nv-grid-${uid}`;
  const chipGradId = `nv-chip-${uid}`;
  const scopeTxId = `nv-scope-tx-${uid}`;
  const scopeRxId = `nv-scope-rx-${uid}`;

  return (
    <section
      className={`perf-nvlink perf-nvlink-live${isFlowing ? " is-flowing" : ""}`}
      style={{ "--nvlink-heat": heatRatio.toFixed(3) } as React.CSSProperties}
      aria-label={t("NVLink 实时互联", "Live NVLink topology")}
    >
      <header className="perf-nvlink-head">
        <div className="perf-nvlink-title-group">
          <h2>
            <Network size={18} />
            {t("NVLink 实时互联矩阵", "Live NVLink Fabric")}
          </h2>
          <span className="perf-nvlink-badge accent">NVLink {data.link_version || ""}</span>
          <span className="perf-nvlink-badge subtle">{topoLabel}</span>
          <span className={`perf-nvlink-badge ${data.telemetry_mode === "topology_only" ? "warn" : "live-src"}`}>
            {sourceBadge}
          </span>
        </div>
        <span className={`perf-fresh ${isFlowing ? "online is-hot" : "online"}`}>
          <i />
          {isFlowing
            ? t("高速传输中", "Active traffic")
            : data.telemetry_mode === "topology_only"
              ? t("等待多卡推理", "Standby")
              : t("链路就绪 · 1s 采样", "Ready · 1s")}
        </span>
      </header>

      <div className="perf-nvlink-hero">
        {/* LEFT: Interactive Optical Mesh Fabric */}
        <div className="perf-nvlink-fabric">
          <div className="perf-nvlink-fabric-bar">
            <span className="perf-nvlink-legend">
              <span><i className="is-tx" />{t("发送 TX (A→B)", "TX (A→B)")}</span>
              <span><i className="is-rx" />{t("接收 RX (B→A)", "RX (B→A)")}</span>
              <span className="perf-nvlink-legend-spec">
                {data.total_lanes || 0}L × {data.per_lane_gbps || 25} GB/s · {t("峰值", "Peak")} {data.max_aggregate_gbps} GB/s
              </span>
            </span>
            {focusGpu != null && (
              <button type="button" className="perf-nvlink-clear-btn" onClick={() => setFocusGpu(null)}>
                {t(`已聚焦 GPU ${focusGpu} · 恢复全部`, `Focus GPU ${focusGpu} · Reset`)}
              </button>
            )}
          </div>

          <svg
            className="perf-nvlink-svg"
            viewBox={`0 0 ${width} ${height}`}
            role="img"
            aria-label={t("NVLink 实时光纤拓扑结构图", "Live NVLink optical topology diagram")}
          >
            <defs>
              <pattern id={gridPatId} width="24" height="24" patternUnits="userSpaceOnUse">
                <circle cx="1" cy="1" r="0.8" fill="rgba(148, 163, 184, 0.16)" />
              </pattern>
              <linearGradient id={chipGradId} x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor="#1e2433" />
                <stop offset="100%" stopColor="#11151f" />
              </linearGradient>
              <filter id={glowCyanId} x="-40%" y="-40%" width="180%" height="180%">
                <feGaussianBlur stdDeviation="3.2" result="blur" />
                <feMerge>
                  <feMergeNode in="blur" />
                  <feMergeNode in="SourceGraphic" />
                </feMerge>
              </filter>
              <filter id={glowCoralId} x="-40%" y="-40%" width="180%" height="180%">
                <feGaussianBlur stdDeviation="3.2" result="blur" />
                <feMerge>
                  <feMergeNode in="blur" />
                  <feMergeNode in="SourceGraphic" />
                </feMerge>
              </filter>
            </defs>

            {/* Subtle silicon grid backdrop */}
            <rect x="0" y="0" width={width} height={height} fill={`url(#${gridPatId})`} />

            {/* Dual-rail optical conduits + animated directional photon packets */}
            {data.pairs.map((pair) => {
              const p1 = nodes[pair.a];
              const p2 =
                pair.peer_type === "nvswitch" && switchPos
                  ? switchPos
                  : pair.b != null
                    ? nodes[pair.b]
                    : undefined;
              if (!p1 || !p2) return null;

              const isFocused = focusGpu == null || pair.a === focusGpu || pair.b === focusGpu;
              const dx = p2.x - p1.x;
              const dy = p2.y - p1.y;
              const len = Math.hypot(dx, dy) || 1;
              const nx = -dy / len;
              const ny = dx / len;
              const offset = pair.lane_count >= 2 ? 4.8 : 2.8;

              const txPathId = `nv-p-tx-${uid}-${pair.id}`;
              const rxPathId = `nv-p-rx-${uid}-${pair.id}`;
              const txD = `M ${(p1.x + nx * offset).toFixed(1)} ${(p1.y + ny * offset).toFixed(1)} L ${(p2.x + nx * offset).toFixed(1)} ${(p2.y + ny * offset).toFixed(1)}`;
              const rxD = `M ${(p2.x - nx * offset).toFixed(1)} ${(p2.y - ny * offset).toFixed(1)} L ${(p1.x - nx * offset).toFixed(1)} ${(p1.y - ny * offset).toFixed(1)}`;

              const txFlow = pair.tx_gbps >= 0.002;
              const rxFlow = pair.rx_gbps >= 0.002;
              const pairFlow = txFlow || rxFlow;
              const txColor = heatStroke(pair.tx_gbps, pair.utilization_pct, "tx");
              const rxColor = heatStroke(pair.rx_gbps, pair.utilization_pct, "rx");
              const txW = txFlow ? Math.min(4.2, 1.8 + Math.log10(1 + pair.tx_gbps) * 1.4) : 1.5;
              const rxW = rxFlow ? Math.min(4.2, 1.8 + Math.log10(1 + pair.rx_gbps) * 1.4) : 1.5;
              const txDur = pulseDuration(pair.tx_gbps);
              const rxDur = pulseDuration(pair.rx_gbps);
              const txOrbs = photonCount(pair.tx_gbps, denseLayout);
              const rxOrbs = photonCount(pair.rx_gbps, denseLayout);

              // Non-overlapping pill placement on crossing diagonals / dense meshes
              const isDiagA = displayGpus.length === 4 && pair.a === 0 && pair.b === 3;
              const isDiagB = displayGpus.length === 4 && pair.a === 1 && pair.b === 2;
              const tPos = isDiagA ? 0.30 : isDiagB ? 0.70 : denseLayout && !hasSwitch ? 0.36 : 0.5;
              const lx = p1.x + dx * tPos;
              const ly = p1.y + dy * tPos;
              const showPill = !denseLayout || hasSwitch || focusGpu != null || pairFlow;

              return (
                <g key={pair.id} opacity={isFocused ? 1 : 0.16} className="perf-nvlink-edge-group">
                  {/* Ambient bloom rail under active conduits */}
                  {txFlow && (
                    <path
                      d={txD}
                      stroke={txColor}
                      strokeWidth={txW + 5}
                      strokeOpacity={0.22}
                      strokeLinecap="round"
                      fill="none"
                    />
                  )}
                  {rxFlow && (
                    <path
                      d={rxD}
                      stroke={rxColor}
                      strokeWidth={rxW + 5}
                      strokeOpacity={0.22}
                      strokeLinecap="round"
                      fill="none"
                    />
                  )}

                  {/* Primary optical fiber rails */}
                  <path
                    id={txPathId}
                    d={txD}
                    stroke={txColor}
                    strokeWidth={txW}
                    strokeLinecap="round"
                    fill="none"
                  />
                  <path
                    id={rxPathId}
                    d={rxD}
                    stroke={rxColor}
                    strokeWidth={rxW}
                    strokeLinecap="round"
                    fill="none"
                  />

                  {/* Flowing photon orbs: A -> B (TX Cyan) */}
                  {motionEnabled &&
                    Array.from({ length: txOrbs }).map((_, idx) => (
                      <circle
                        key={`tx-${idx}`}
                        r={txFlow ? 3.2 : 2.0}
                        fill={txFlow ? "#e0f2fe" : "#38bdf8"}
                        fillOpacity={txFlow ? 0.95 : 0.32}
                        filter={txFlow && pair.tx_gbps >= 0.5 ? `url(#${glowCyanId})` : undefined}
                      >
                        <animateMotion
                          dur={`${txDur}s`}
                          begin={`${-((txDur / txOrbs) * idx).toFixed(2)}s`}
                          repeatCount="indefinite"
                        >
                          <mpath href={`#${txPathId}`} />
                        </animateMotion>
                      </circle>
                    ))}

                  {/* Flowing photon orbs: B -> A (RX Coral) */}
                  {motionEnabled &&
                    Array.from({ length: rxOrbs }).map((_, idx) => (
                      <circle
                        key={`rx-${idx}`}
                        r={rxFlow ? 3.2 : 2.0}
                        fill={rxFlow ? "#ffedd5" : "#ff6b42"}
                        fillOpacity={rxFlow ? 0.95 : 0.25}
                        filter={rxFlow && pair.rx_gbps >= 0.5 ? `url(#${glowCoralId})` : undefined}
                      >
                        <animateMotion
                          dur={`${rxDur}s`}
                          begin={`${-((rxDur / rxOrbs) * idx).toFixed(2)}s`}
                          repeatCount="indefinite"
                        >
                          <mpath href={`#${rxPathId}`} />
                        </animateMotion>
                      </circle>
                    ))}

                  {/* Floating telemetry badge */}
                  {showPill && (
                    <g
                      transform={`translate(${lx}, ${ly})`}
                      className="perf-nvlink-pill-btn"
                      onClick={() => setExpandedPair(expandedPair === pair.id ? null : pair.id)}
                    >
                      <rect
                        x={-45}
                        y={-12}
                        width={90}
                        height={24}
                        rx={12}
                        fill={pairFlow ? "rgba(12, 18, 28, 0.94)" : "rgba(15, 18, 25, 0.88)"}
                        stroke={pairFlow ? "#38bdf8" : "rgba(148, 163, 184, 0.22)"}
                        strokeWidth={pairFlow ? 1.2 : 0.9}
                      />
                      <text
                        textAnchor="middle"
                        y={4}
                        fill={pairFlow ? "#f8fafc" : "#94a3b8"}
                        fontSize={10.5}
                        fontWeight={650}
                        fontFamily="ui-monospace, SFMono-Regular, Menlo, monospace"
                      >
                        ×{pair.lane_count} · {pairFlow ? fmtShortRate(pair.total_gbps) : "READY"}
                      </text>
                    </g>
                  )}
                </g>
              );
            })}

            {/* Optional NVSwitch Core */}
            {hasSwitch && switchPos && (
              <g transform={`translate(${switchPos.x}, ${switchPos.y})`}>
                <rect
                  x={-72}
                  y={-24}
                  width={144}
                  height={48}
                  rx={14}
                  fill="#131c2b"
                  stroke="#38bdf8"
                  strokeWidth={1.6}
                />
                <text textAnchor="middle" y={-2} fill="#f8fafc" fontSize={12.5} fontWeight={700}>
                  NVSwitch Fabric
                </text>
                <text textAnchor="middle" y={14} fill="#7dd3fc" fontSize={10.5}>
                  {fmtRate(totalRate)}
                </text>
              </g>
            )}

            {/* 3D-Styled Silicon GPU Nodes */}
            {displayGpus.map((g) => {
              const pos = nodes[g.index];
              if (!pos) return null;
              const selected = focusGpu === g.index;
              const gpuRate = g.tx_gbps + g.rx_gbps;
              const gpuActive = gpuRate >= 0.002;
              const util = Math.max(0, Math.min(100, g.utilization ?? 0));
              const halfW = cardW / 2;
              const halfH = cardH / 2;
              const padX = denseLayout ? 11 : 14;
              const innerW = cardW - padX * 2;
              const borderStroke = selected
                ? "#ff6b42"
                : gpuActive
                  ? "#38bdf8"
                  : util >= 50
                    ? "rgba(50, 215, 75, 0.65)"
                    : "rgba(148, 163, 184, 0.28)";

              return (
                <g
                  key={g.uuid}
                  transform={`translate(${pos.x}, ${pos.y})`}
                  className="perf-nvlink-node"
                  onClick={() => setFocusGpu(selected ? null : g.index)}
                  role="button"
                  tabIndex={0}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      setFocusGpu(selected ? null : g.index);
                    }
                  }}
                >
                  {/* Outer active energy halo */}
                  {(gpuActive || selected) && (
                    <rect
                      x={-(halfW + 3)}
                      y={-(halfH + 3)}
                      width={cardW + 6}
                      height={cardH + 6}
                      rx={16}
                      fill="none"
                      stroke={selected ? "#ff6b42" : "#38bdf8"}
                      strokeOpacity={0.28}
                      strokeWidth={3}
                    />
                  )}
                  <rect
                    x={-halfW}
                    y={-halfH}
                    width={cardW}
                    height={cardH}
                    rx={14}
                    fill={`url(#${chipGradId})`}
                    stroke={borderStroke}
                    strokeWidth={selected ? 2 : 1.3}
                  />
                  {/* Specular top highlight */}
                  <line
                    x1={-(halfW - padX)}
                    y1={-(halfH - 1)}
                    x2={halfW - padX}
                    y2={-(halfH - 1)}
                    stroke="rgba(255,255,255,0.18)"
                    strokeWidth={1}
                  />

                  {/* Top row: GPU index + Wattage + Link count */}
                  <text x={-(halfW - padX)} y={-halfH + 20} fill="#f8fafc" fontSize={denseLayout ? 12 : 13.5} fontWeight={700}>
                    GPU {g.index}
                  </text>
                  {g.power_w != null && (
                    <text
                      x={8}
                      y={-halfH + 20}
                      textAnchor="middle"
                      fill={g.power_w >= 180 ? "#fb923c" : "#94a3b8"}
                      fontSize={10}
                      fontWeight={600}
                      fontFamily="ui-monospace, SFMono-Regular, Menlo, monospace"
                    >
                      {Math.round(g.power_w)}W
                    </text>
                  )}
                  <text x={halfW - padX} y={-halfH + 20} textAnchor="end" fill="#32d74b" fontSize={10} fontWeight={700}>
                    {g.active_links}L
                  </text>

                  {/* Middle row: Model name + compute utilization mini gauge */}
                  <text x={-(halfW - padX)} y={1} fill="#94a3b8" fontSize={denseLayout ? 9.5 : 10}>
                    {shortGpuName(g.name)}
                  </text>
                  <text
                    x={halfW - padX}
                    y={1}
                    textAnchor="end"
                    fill={util >= 70 ? "#32d74b" : "#94a3b8"}
                    fontSize={9.5}
                    fontFamily="ui-monospace, SFMono-Regular, Menlo, monospace"
                  >
                    {g.utilization != null ? `${util}%` : "—"}
                  </text>
                  <rect x={-(halfW - padX)} y={6} width={innerW} height={3.5} rx={2} fill="rgba(255,255,255,0.08)" />
                  <rect
                    x={-(halfW - padX)}
                    y={6}
                    width={Math.max(0, (innerW * util) / 100)}
                    height={3.5}
                    rx={2}
                    fill={util >= 80 ? "#ff6b42" : "#32d74b"}
                  />

                  {/* Bottom row: Live TX / RX rates */}
                  <text
                    x={-(halfW - padX)}
                    y={halfH - 11}
                    fill={g.tx_gbps >= 0.002 ? "#38bdf8" : "#64748b"}
                    fontSize={10}
                    fontWeight={600}
                    fontFamily="ui-monospace, SFMono-Regular, Menlo, monospace"
                  >
                    ↑{fmtShortRate(g.tx_gbps)}
                  </text>
                  <text
                    x={halfW - padX}
                    y={halfH - 11}
                    textAnchor="end"
                    fill={g.rx_gbps >= 0.002 ? "#ff6b42" : "#64748b"}
                    fontSize={10}
                    fontWeight={600}
                    fontFamily="ui-monospace, SFMono-Regular, Menlo, monospace"
                  >
                    ↓{fmtShortRate(g.rx_gbps)}
                  </text>
                </g>
              );
            })}
          </svg>
        </div>

        {/* RIGHT: Live Oscilloscope & High-Impact Counters */}
        <div className="perf-nvlink-scope">
          <div className="perf-nvlink-hero-rate">
            <span className="perf-nvlink-hero-label">
              <Activity size={13} />
              {t("实时聚合 NVLink 吞吐", "Live Aggregate NVLink Throughput")}
            </span>
            <strong className={isFlowing ? "is-hot" : ""}>
              {isSubGb ? (
                <>
                  <SpringNumber value={Math.round(totalRate * 1000)} />
                  <small> MB/s</small>
                </>
              ) : (
                <>
                  <SpringNumber
                    value={Number(totalRate.toFixed(totalRate >= 100 ? 1 : 2))}
                    format={totalRate >= 100 ? RATE_ONE_DEC : RATE_TWO_DEC}
                  />
                  <small> GB/s</small>
                </>
              )}
            </strong>
            <div className="perf-nvlink-hero-split">
              <span className="is-tx">
                <ArrowUpRight size={13} /> TX {fmtRate(totalTx)}
              </span>
              <span className="is-rx">
                <ArrowDownLeft size={13} /> RX {fmtRate(totalRx)}
              </span>
            </div>
          </div>

          <div className="perf-nvlink-stat-row">
            <div className="perf-nvlink-stat-tile">
              <span><Database size={12} />{t("累计交互量", "Transferred")}</span>
              <b>{sessionBytes > 0 ? bytes(sessionBytes) : "0 B"}</b>
            </div>
            <div className="perf-nvlink-stat-tile">
              <span><Flame size={12} />{t("峰值速率", "Peak")}</span>
              <b>{fmtRate(peakRate)}</b>
            </div>
            <div className="perf-nvlink-stat-tile">
              <span><Zap size={12} />{data.ops_per_sec != null ? t("通信频次", "Collectives") : t("双向带宽", "Capacity")}</span>
              <b>
                {data.ops_per_sec != null
                  ? `${Math.round(data.ops_per_sec).toLocaleString()} /s`
                  : `${data.max_aggregate_gbps} GB/s`}
              </b>
            </div>
          </div>

          <div className="perf-nvlink-chart">
            <ResponsiveContainer width="100%" height={138} minWidth={0}>
              <AreaChart data={historyPoints} margin={{ top: 8, right: 6, bottom: 0, left: -12 }}>
                <defs>
                  <linearGradient id={scopeTxId} x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stopColor="#38bdf8" stopOpacity={0.42} />
                    <stop offset="100%" stopColor="#38bdf8" stopOpacity={0.02} />
                  </linearGradient>
                  <linearGradient id={scopeRxId} x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stopColor="#ff6b42" stopOpacity={0.36} />
                    <stop offset="100%" stopColor="#ff6b42" stopOpacity={0.02} />
                  </linearGradient>
                </defs>
                <CartesianGrid stroke="rgba(255,255,255,0.07)" strokeDasharray="3 5" vertical={false} />
                <XAxis
                  dataKey="t"
                  type="number"
                  domain={["dataMin", "dataMax"]}
                  tickLine={false}
                  axisLine={false}
                  tick={SCOPE_AXIS_TICK}
                  tickFormatter={(v) =>
                    new Date(Number(v) * 1000).toLocaleTimeString([], {
                      minute: "2-digit",
                      second: "2-digit",
                    })
                  }
                  minTickGap={34}
                />
                <YAxis
                  domain={[0, (max: number) => Math.max(1, Math.ceil((max || 0) * 1.2))]}
                  tickLine={false}
                  axisLine={false}
                  tick={SCOPE_AXIS_TICK}
                  width={42}
                  tickFormatter={(v) => (Number(v) >= 1 ? `${Number(v).toFixed(0)}G` : `${Math.round(Number(v) * 1000)}M`)}
                />
                <Tooltip
                  contentStyle={SCOPE_TOOLTIP_STYLE}
                  labelFormatter={(v) => new Date(Number(v) * 1000).toLocaleTimeString()}
                  formatter={(val, name) => [
                    fmtRate(Number(val)),
                    name === "tx" ? t("发送 TX", "TX") : t("接收 RX", "RX"),
                  ]}
                />
                <Area
                  dataKey="tx"
                  stroke="#38bdf8"
                  fill={`url(#${scopeTxId})`}
                  strokeWidth={2}
                  type="monotone"
                  isAnimationActive={false}
                />
                <Area
                  dataKey="rx"
                  stroke="#ff6b42"
                  fill={`url(#${scopeRxId})`}
                  strokeWidth={1.8}
                  type="monotone"
                  isAnimationActive={false}
                />
              </AreaChart>
            </ResponsiveContainer>
          </div>
          {data.telemetry_mode === "topology_only" && (
            <p className="perf-nvlink-mode-hint">
              {t(
                "当前驱动未开放 Volta 硬件 NVLink 字节计数器；运行 1CatRT 多卡模型（对话/图片/视频）时将自动切换为引擎级实时通信流量直采。",
                "Driver does not expose Volta NVML byte counters; live traffic switches to 1CatRT engine telemetry automatically when running a multi-GPU model.",
              )}
            </p>
          )}
        </div>
      </div>

      {/* Compact 2x3 Hardware Bus Grid */}
      <div className="perf-nvlink-bus-grid">
        {visiblePairs.map((pair) => {
          const open = expandedPair === pair.id;
          const active = pair.total_gbps >= 0.002;
          const label =
            pair.peer_type === "nvswitch"
              ? `GPU ${pair.a} ↔ NVSwitch`
              : pair.b != null
                ? `GPU ${pair.a} ↔ GPU ${pair.b}`
                : `GPU ${pair.a} ↔ Peer`;
          const txPct = Math.min(100, pair.capacity_gbps > 0 ? (pair.tx_gbps / (pair.capacity_gbps / 2)) * 100 : 0);
          const rxPct = Math.min(100, pair.capacity_gbps > 0 ? (pair.rx_gbps / (pair.capacity_gbps / 2)) * 100 : 0);

          return (
            <article key={pair.id} className={`perf-nvlink-bus-card${active ? " is-active" : ""}`}>
              <button
                type="button"
                className="perf-nvlink-bus-head"
                aria-expanded={open}
                onClick={() => setExpandedPair(open ? null : pair.id)}
              >
                <div className="perf-nvlink-bus-title">
                  <b>{label}</b>
                  <span className="perf-nvlink-bus-lanes">×{pair.lane_count}</span>
                </div>
                <div className="perf-nvlink-bus-right">
                  <strong className={active ? "is-hot" : ""}>{fmtRate(pair.total_gbps)}</strong>
                  <ChevronDown size={14} className={`perf-nvlink-chev${open ? " is-open" : ""}`} />
                </div>
              </button>

              <div className="perf-nvlink-dual-bars">
                <div className="perf-nvlink-bar-row">
                  <span className="is-tx">↑ {fmtRate(pair.tx_gbps)}</span>
                  <div className="perf-nvlink-meter is-tx">
                    <i style={{ transform: `scaleX(${Math.max(active ? 0.03 : 0, txPct / 100)})` }} />
                  </div>
                </div>
                <div className="perf-nvlink-bar-row">
                  <span className="is-rx">↓ {fmtRate(pair.rx_gbps)}</span>
                  <div className="perf-nvlink-meter is-rx">
                    <i style={{ transform: `scaleX(${Math.max(active ? 0.03 : 0, rxPct / 100)})` }} />
                  </div>
                </div>
              </div>

              <div className="perf-nvlink-bus-foot">
                <span>
                  {pair.cumulative_bytes && pair.cumulative_bytes > 0
                    ? `${t("累计", "Vol")} ${bytes(pair.cumulative_bytes)}`
                    : `${t("上限", "Cap")} ${pair.capacity_gbps} GB/s`}
                </span>
                <span className="perf-nvlink-health">
                  <CheckCircle2 size={11} />
                  {(pair.errors || 0) === 0
                    ? t("0 错误", "0 err")
                    : t(`${pair.errors} 错误`, `${pair.errors} err`)}
                </span>
              </div>

              {open && (
                <div className="perf-nvlink-lanes">
                  {pair.lanes.map((lane) => (
                    <div key={`${lane.gpu}-${lane.link}`} className="perf-nvlink-lane-chip">
                      <strong>
                        GPU{lane.gpu}:L{lane.link}
                        {lane.peer_gpu != null && lane.remote_link != null
                          ? ` ↔ GPU${lane.peer_gpu}:L${lane.remote_link}`
                          : ""}
                      </strong>
                      <span>
                        ↑{fmtShortRate(lane.tx_gbps)} ↓{fmtShortRate(lane.rx_gbps)}
                      </span>
                      <small>{lane.speed_gbps} GB/s</small>
                    </div>
                  ))}
                </div>
              )}
            </article>
          );
        })}
      </div>
    </section>
  );
}
