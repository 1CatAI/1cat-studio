// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useState } from "react";
import { ArrowDownLeft, ArrowUpRight, ChevronDown, Network } from "lucide-react";
import { useQuery } from "./api";
import { useText } from "./common";
import { useInterfaceMotion } from "./motion";

export type NVLinkGpu = {
  index: number;
  uuid: string;
  name: string;
  pci_bus_id: string;
  active_links: number;
  tx_gbps: number;
  rx_gbps: number;
  max_link_gbps: number;
};

export type NVLinkLane = {
  gpu: number;
  link: number;
  peer_gpu: number | null;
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
  lanes: NVLinkLane[];
};

export type NVLinkSnapshot = {
  available: boolean;
  reason?: string | null;
  error?: string | null;
  timestamp?: number;
  topology_kind?: "nvswitch" | "mesh" | "p2p" | "pcie";
  link_version?: string;
  per_lane_gbps?: number;
  active_gpu_count?: number;
  total_lanes?: number;
  total_tx_gbps?: number;
  total_rx_gbps?: number;
  total_gbps?: number;
  max_aggregate_gbps?: number;
  gpus: NVLinkGpu[];
  pairs: NVLinkPair[];
};

function fmtRate(gbps: number): string {
  if (!Number.isFinite(gbps) || gbps < 0.005) return "0.00 GB/s";
  if (gbps >= 100) return `${gbps.toFixed(1)} GB/s`;
  return `${gbps.toFixed(2)} GB/s`;
}

function shortGpuName(name: string): string {
  return name
    .replace(/^NVIDIA\s+/i, "")
    .replace(/^Tesla\s+/i, "")
    .replace(/-SXM2-32GB/i, " SXM2")
    .replace(/-SXM4-80GB/i, " SXM4")
    .slice(0, 22);
}

type NodePos = { x: number; y: number };

function layoutNodes(gpus: NVLinkGpu[], hasSwitch: boolean): {
  nodes: Record<number, NodePos>;
  switchPos?: NodePos;
  width: number;
  height: number;
} {
  const width = 640;
  const height = 276;
  const nodes: Record<number, NodePos> = {};
  const count = gpus.length;

  if (hasSwitch) {
    const switchPos = { x: width / 2, y: height / 2 };
    const topCount = Math.ceil(count / 2);
    const botCount = count - topCount;
    gpus.forEach((g, i) => {
      if (i < topCount) {
        const step = width / (topCount + 1);
        nodes[g.index] = { x: step * (i + 1), y: 46 };
      } else {
        const j = i - topCount;
        const step = width / (botCount + 1);
        nodes[g.index] = { x: step * (j + 1), y: height - 46 };
      }
    });
    return { nodes, switchPos, width, height };
  }

  if (count === 2) {
    nodes[gpus[0].index] = { x: 155, y: height / 2 };
    nodes[gpus[1].index] = { x: width - 155, y: height / 2 };
    return { nodes, width, height };
  }

  if (count === 4) {
    // 2x2 symmetric grid with generous room for all 6 mesh edges & rate pills.
    nodes[gpus[0].index] = { x: 148, y: 58 };
    nodes[gpus[1].index] = { x: width - 148, y: 58 };
    nodes[gpus[2].index] = { x: 148, y: height - 58 };
    nodes[gpus[3].index] = { x: width - 148, y: height - 58 };
    return { nodes, width, height };
  }

  // Fallback circular layout for 3, 6, 8+ direct-mesh GPUs.
  const cx = width / 2;
  const cy = height / 2;
  const rx = Math.min(230, width * 0.37);
  const ry = Math.min(96, height * 0.36);
  gpus.forEach((g, i) => {
    const angle = -Math.PI / 2 + (2 * Math.PI * i) / Math.max(1, count);
    nodes[g.index] = {
      x: cx + rx * Math.cos(angle),
      y: cy + ry * Math.sin(angle),
    };
  });
  return { nodes, width, height };
}

function edgeColor(utilPct: number, active: boolean): string {
  if (!active) return "rgba(148, 163, 184, 0.25)";
  if (utilPct >= 60) return "#ff6b42";
  if (utilPct >= 20) return "#38bdf8";
  if (utilPct >= 0.5) return "#32d74b";
  return "rgba(50, 215, 75, 0.55)";
}

export function NVLinkPanel() {
  const t = useText();
  const { enabled: motionEnabled } = useInterfaceMotion();
  const { data } = useQuery<NVLinkSnapshot>("/api/gpu/nvlink", 1500);
  const [focusGpu, setFocusGpu] = useState<number | null>(null);
  const [expandedPair, setExpandedPair] = useState<string | null>(null);

  // Loading placeholder: stay unobtrusive until first probe returns.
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

  // PCIe-only or no NVLink hardware: clearly display "不可用".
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
  const { nodes, switchPos, width, height } = layoutNodes(displayGpus, hasSwitch);

  const topoLabel =
    data.topology_kind === "nvswitch"
      ? t("NVSwitch 交换矩阵", "NVSwitch fabric")
      : data.topology_kind === "mesh"
        ? t(`${displayGpus.length} 卡全互联 Mesh`, `${displayGpus.length}-GPU Full Mesh`)
        : t("点对点直连", "Peer-to-Peer");

  const visiblePairs =
    focusGpu == null
      ? data.pairs
      : data.pairs.filter((p) => p.a === focusGpu || p.b === focusGpu);

  return (
    <section className="perf-nvlink perf-nvlink-live" aria-label={t("NVLink 实时互联", "Live NVLink topology")}>
      <header className="perf-nvlink-head">
        <div className="perf-nvlink-title-group">
          <h2><Network size={18} />{t("NVLink 实时互联", "Live NVLink interconnect")}</h2>
          <span className="perf-nvlink-badge accent">NVLink {data.link_version || ""}</span>
          <span className="perf-nvlink-badge subtle">{topoLabel}</span>
        </div>
        <span className="perf-fresh online">
          <i />
          {t("实时监测", "Live")}
        </span>
      </header>

      <div className="perf-nvlink-summary">
        <div className="perf-nvlink-kpi">
          <span>{t("实时总传输速率", "Aggregate live rate")}</span>
          <strong>{fmtRate(data.total_gbps || 0)}</strong>
          <small>
            <ArrowUpRight size={12} /> TX {fmtRate(data.total_tx_gbps || 0)} ·{" "}
            <ArrowDownLeft size={12} /> RX {fmtRate(data.total_rx_gbps || 0)}
          </small>
        </div>
        <div className="perf-nvlink-kpi">
          <span>{t("活跃互联通路", "Active links")}</span>
          <strong>
            {data.pairs.length} <small>{t("组通路", "paths")}</small>
          </strong>
          <small>
            {t(`共 ${data.total_lanes || 0} 条物理通道`, `${data.total_lanes || 0} physical lanes`)}
          </small>
        </div>
        <div className="perf-nvlink-kpi">
          <span>{t("单通道规格", "Per-lane spec")}</span>
          <strong>
            {data.per_lane_gbps || 25} <small>GB/s</small>
          </strong>
          <small>
            {t(
              `双向峰值 ${data.max_aggregate_gbps || 0} GB/s`,
              `Peak ${data.max_aggregate_gbps || 0} GB/s bidir`,
            )}
          </small>
        </div>
      </div>

      <div className="perf-nvlink-stage">
        <svg
          className="perf-nvlink-svg"
          viewBox={`0 0 ${width} ${height}`}
          role="img"
          aria-label={t("NVLink 实时拓扑结构图", "NVLink topology diagram")}
        >
          {/* Interconnect edges */}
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
            const isFlowing = pair.total_gbps >= 0.05;
            const color = edgeColor(pair.utilization_pct, isFocused);
            const strokeW = Math.min(6, 1.8 + pair.lane_count * 0.7 + (pair.utilization_pct / 100) * 2.5);

            // Place label slightly offset on 4-GPU diagonals so the two crossing diagonals never collide.
            const isDiagA = displayGpus.length === 4 && pair.a === 0 && pair.b === 3;
            const isDiagB = displayGpus.length === 4 && pair.a === 1 && pair.b === 2;
            const tPos = isDiagA ? 0.34 : isDiagB ? 0.66 : 0.5;
            const lx = p1.x + (p2.x - p1.x) * tPos;
            const ly = p1.y + (p2.y - p1.y) * tPos;

            return (
              <g key={pair.id} opacity={isFocused ? 1 : 0.24}>
                <line
                  x1={p1.x}
                  y1={p1.y}
                  x2={p2.x}
                  y2={p2.y}
                  stroke={color}
                  strokeWidth={strokeW}
                  strokeLinecap="round"
                />
                {isFlowing && motionEnabled && (
                  <line
                    x1={p1.x}
                    y1={p1.y}
                    x2={p2.x}
                    y2={p2.y}
                    stroke="#ffffff"
                    strokeOpacity={0.75}
                    strokeWidth={Math.max(1.4, strokeW * 0.45)}
                    strokeDasharray="6 10"
                    className="perf-nvlink-flow"
                  />
                )}
                <g transform={`translate(${lx}, ${ly})`}>
                  <rect
                    x={-44}
                    y={-12}
                    width={88}
                    height={24}
                    rx={12}
                    fill="#14171d"
                    stroke={isFlowing ? color : "rgba(255,255,255,0.14)"}
                    strokeWidth={1}
                  />
                  <text
                    textAnchor="middle"
                    y={4}
                    fill={isFlowing ? "#f5f5f7" : "#a1a1aa"}
                    fontSize={10.5}
                    fontWeight={600}
                    fontFamily="ui-monospace, SFMono-Regular, Menlo, monospace"
                  >
                    ×{pair.lane_count} · {pair.total_gbps >= 0.01 ? `${pair.total_gbps.toFixed(1)}G` : "0G"}
                  </text>
                </g>
              </g>
            );
          })}

          {/* Optional NVSwitch center hub */}
          {hasSwitch && switchPos && (
            <g transform={`translate(${switchPos.x}, ${switchPos.y})`}>
              <rect
                x={-68}
                y={-22}
                width={136}
                height={44}
                rx={14}
                fill="#18202c"
                stroke="#38bdf8"
                strokeWidth={1.5}
              />
              <text textAnchor="middle" y={-2} fill="#f5f5f7" fontSize={12} fontWeight={650}>
                NVSwitch
              </text>
              <text textAnchor="middle" y={13} fill="#94a3b8" fontSize={10}>
                {fmtRate(data.total_gbps || 0)}
              </text>
            </g>
          )}

          {/* GPU Nodes */}
          {displayGpus.map((g) => {
            const pos = nodes[g.index];
            if (!pos) return null;
            const selected = focusGpu === g.index;
            const totalGpuRate = g.tx_gbps + g.rx_gbps;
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
                <rect
                  x={-72}
                  y={-30}
                  width={144}
                  height={60}
                  rx={14}
                  fill={selected ? "#1f2937" : "#171a21"}
                  stroke={selected ? "#ff6b42" : totalGpuRate >= 0.05 ? "#32d74b" : "rgba(255,255,255,0.16)"}
                  strokeWidth={selected ? 2 : 1.2}
                />
                <text x={-58} y={-8} fill="#f5f5f7" fontSize={13} fontWeight={700}>
                  GPU {g.index}
                </text>
                <text x={58} y={-8} textAnchor="end" fill="#32d74b" fontSize={10.5} fontWeight={600}>
                  {g.active_links}L
                </text>
                <text x={-58} y={8} fill="#9ca3af" fontSize={10}>
                  {shortGpuName(g.name)}
                </text>
                <text
                  x={-58}
                  y={22}
                  fill={totalGpuRate >= 0.05 ? "#e2e8f0" : "#64748b"}
                  fontSize={10}
                  fontFamily="ui-monospace, SFMono-Regular, Menlo, monospace"
                >
                  ↑{g.tx_gbps.toFixed(1)} ↓{g.rx_gbps.toFixed(1)} GB/s
                </text>
              </g>
            );
          })}
        </svg>
        {focusGpu != null && (
          <button type="button" className="perf-reset" onClick={() => setFocusGpu(null)}>
            {t(`当前筛选：GPU ${focusGpu}（点击显示全部通路）`, `Filtered: GPU ${focusGpu} (show all)`)}
          </button>
        )}
      </div>

      {/* Per-path live transfer strip */}
      <div className="perf-nvlink-paths">
        {visiblePairs.map((pair) => {
          const open = expandedPair === pair.id;
          const label =
            pair.peer_type === "nvswitch"
              ? `GPU ${pair.a} ↔ NVSwitch`
              : pair.b != null
                ? `GPU ${pair.a} ↔ GPU ${pair.b}`
                : `GPU ${pair.a} ↔ Peer`;
          return (
            <div key={pair.id} className="perf-nvlink-path-row">
              <button
                type="button"
                className="perf-nvlink-path-btn"
                aria-expanded={open}
                onClick={() => setExpandedPair(open ? null : pair.id)}
              >
                <span className="perf-nvlink-path-name">
                  <b>{label}</b>
                  <small>
                    {pair.lane_count} {t("条通路", "lanes")} · NVLink {pair.version}
                  </small>
                </span>
                <span className="perf-nvlink-path-rates">
                  <span>↑ {fmtRate(pair.tx_gbps)}</span>
                  <span>↓ {fmtRate(pair.rx_gbps)}</span>
                </span>
                <span className="perf-nvlink-path-bar">
                  <small>
                    {fmtRate(pair.total_gbps)} / {pair.capacity_gbps} GB/s
                  </small>
                  <span className="perf-track">
                    <i
                      style={{
                        transform: `scaleX(${Math.max(0, Math.min(1, pair.utilization_pct / 100))})`,
                      }}
                    />
                  </span>
                </span>
                <ChevronDown size={14} className={`perf-nvlink-chev${open ? " is-open" : ""}`} />
              </button>
              {open && (
                <div className="perf-nvlink-lanes">
                  {pair.lanes.map((lane) => (
                    <div key={`${lane.gpu}-${lane.link}`} className="perf-nvlink-lane-chip">
                      <strong>Link {lane.link}</strong>
                      <span>
                        ↑ {fmtRate(lane.tx_gbps)} · ↓ {fmtRate(lane.rx_gbps)}
                      </span>
                      <small>{lane.speed_gbps} GB/s</small>
                    </div>
                  ))}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </section>
  );
}
