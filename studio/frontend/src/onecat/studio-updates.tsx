// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useRef, useState } from "react";
import { Link } from "@tanstack/react-router";
import { AnimatePresence, motion } from "motion/react";
import {
  AlertCircle,
  Check,
  ChevronRight,
  Cpu,
  Download,
  Layers,
  LoaderCircle,
  RefreshCw,
  RotateCcw,
  ShieldCheck,
  Sparkles,
  Zap,
} from "lucide-react";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/onecat/ui";
import { api, mutation, refreshData, useQuery, type Job } from "./api";
import { bytes, ErrorNotice, jobLabel, useText } from "./common";
import { SPRING, SpringNumber, useInterfaceMotion } from "./motion";

type Highlight = {
  category?: string;
  icon?: string;
  title: string;
  items: string[];
};

type Status = {
  stage?: string;
  version?: string;
  previous_version?: string;
  detail?: string;
  operation?: string;
  ok?: boolean | null;
  downloaded_bytes?: number;
  total_bytes?: number;
  bytes_per_second?: number;
  eta_seconds?: number | null;
  percent?: number;
  source_host?: string;
  runtime_upgraded?: {
    version: string;
    name: string;
    package_format?: string;
    cloned?: boolean;
  } | null;
  finished_at?: number;
};

type Release = {
  current: string;
  current_display?: string;
  current_runtime?: { id?: string; name: string; version: string } | null;
  runtime_update?: {
    name: string;
    version: string;
    current_version?: string | null;
    package_format?: string;
    runtime_kind?: string;
    variant?: string | null;
    size?: number | null;
    downloadable?: boolean;
    can_direct_upgrade?: boolean;
    release_id?: string | null;
    source?: string;
    needs_upgrade?: boolean;
    notes?: string;
  } | null;
  runtime_restart_pending?: {
    running_version: string;
    ready_version: string;
    ready_name: string;
  } | null;
  deployment: { mode: string; version?: string; sequence?: number };
  latest: string | null;
  latest_display?: string | null;
  display_name?: string | null;
  headline?: string | null;
  highlights?: Highlight[];
  compatibility_note?: string | null;
  deb_version?: string | null;
  package_format?: string;
  source_host?: string | null;
  available: boolean;
  verified: boolean;
  release_id: string | null;
  notes: string;
  size: number | null;
  published: string | null;
  supported: boolean;
  updater_available?: boolean;
  error: string | null;
  blocked_reason?: string | null;
};

const TERMINAL = new Set(["installed", "failed", "rolled_back"]);

function shortVersion(raw?: string | null): string {
  if (!raw) return "—";
  return raw.split("-", 1)[0];
}

function localizeMirrorHost(host?: string | null, zh = true): string {
  if (!host) return "";
  if (host === "香港主节点") return zh ? "香港主节点" : "Hong Kong Primary";
  if (host === "德国备节点") return zh ? "德国备节点" : "Germany Backup";
  return host;
}

function formatEta(seconds?: number | null, zh = true): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds <= 0) return "";
  if (seconds < 60) return zh ? `约 ${Math.ceil(seconds)} 秒` : `~${Math.ceil(seconds)}s`;
  const mins = Math.floor(seconds / 60);
  const secs = Math.ceil(seconds % 60);
  return zh ? `约 ${mins} 分 ${secs} 秒` : `~${mins}m ${secs}s`;
}

const STEP_INDEX: Record<string, number> = {
  queued: 0,
  downloading: 0,
  downloading_runtime: 0,
  verifying: 1,
  preparing: 1,
  backing_up: 1,
  installing_runtime: 2,
  installing: 2,
  restarting: 3,
  installed: 4,
};

const RT_STEP_INDEX: Record<string, number> = {
  queued: 0,
  starting: 0,
  waiting_for_runtime: 0,
  downloading_runtime: 0,
  downloading: 0,
  installing_python: 1,
  checking_runtime_wheels: 1,
  extracting: 2,
  installing_torch: 2,
  installing_dependencies: 2,
  validating: 3,
};

function localizePair(raw: string | null | undefined, t: (zh: string, en: string) => string): string {
  if (!raw) return "";
  if (raw.includes(" / ")) {
    const [zh, en] = raw.split(" / ", 2);
    return t(zh, en);
  }
  return raw;
}

function runtimeJobMetrics(job: Job | undefined) {
  if (!job) {
    return {
      step: 0,
      railPct: 0,
      barPct: 4,
      isDownload: false,
      indeterminate: true,
      etaSeconds: null as number | null,
    };
  }
  const stage = job.stage || "starting";
  const step = RT_STEP_INDEX[stage] ?? 0;
  const railPct = step <= 0 ? 0 : Math.min(100, (Math.min(step, 3) / 3) * 100);
  const isDownload = stage === "downloading" || stage === "downloading_runtime";
  const expected = job.expected_bytes || 0;
  const downloaded = job.downloaded_bytes || 0;
  const dlRatio =
    expected > 0
      ? Math.min(1, Math.max(0, downloaded / expected))
      : Math.min(1, Math.max(0, (job.progress || 0) / 100));
  const speed = job.bytes_per_second || 0;
  const etaSeconds =
    isDownload && expected > downloaded && speed > 0 ? (expected - downloaded) / speed : null;

  let barPct = 4;
  if (isDownload) {
    barPct = Math.max(4, Math.min(42, 4 + dlRatio * 38));
  } else if (stage === "installing_python") {
    barPct = 48;
  } else if (stage === "checking_runtime_wheels") {
    barPct = 54;
  } else if (stage === "extracting") {
    barPct = 72;
  } else if (stage === "installing_torch") {
    barPct = 68;
  } else if (stage === "installing_dependencies") {
    barPct = 84;
  } else if (stage === "validating") {
    barPct = 95;
  } else if (job.state === "completed") {
    barPct = 100;
  }

  return {
    step,
    railPct,
    barPct,
    isDownload,
    indeterminate: !isDownload || expected <= 0,
    etaSeconds,
  };
}

function RuntimeUpgradeProgress({
  job,
  targetName,
  enabled,
  isZh,
  t,
  onCancel,
}: {
  job: Job | undefined;
  targetName?: string;
  enabled: boolean;
  isZh: boolean;
  t: (zh: string, en: string) => string;
  onCancel?: () => void;
}) {
  const { step, railPct, barPct, isDownload, indeterminate, etaSeconds } = runtimeJobMetrics(job);
  const stepNames = [
    t("下载", "Download"),
    t("环境", "Python"),
    t("安装", "Install"),
    t("校验", "Verify"),
  ];
  const stageText = job?.cancel_requested
    ? t("正在取消引擎更新…", "Cancelling runtime update…")
    : job?.stage
      ? jobLabel(job.stage, t)
      : t("正在准备更新推理引擎…", "Preparing runtime upgrade…");
  const detailText = localizePair(job?.detail, t);

  return (
    <div className="oc-ota-runtime-progress" role="status" aria-live="polite">
      <div className="oc-ota-runtime-progress-head">
        <div className="oc-ota-runtime-progress-title">
          <Cpu size={14} aria-hidden="true" />
          <div>
            <div className="oc-ota-runtime-progress-name">
              <strong>{stageText}</strong>
              {targetName ? <span className="oc-ota-runtime-ver">{targetName}</span> : null}
            </div>
            <p className="oc-ota-runtime-progress-sub">
              {isDownload && job?.expected_bytes ? (
                <>
                  {bytes(job.downloaded_bytes || 0)} / {bytes(job.expected_bytes)}
                  {job.bytes_per_second ? ` · ${bytes(job.bytes_per_second)}/s` : ""}
                  {etaSeconds ? ` · ${formatEta(etaSeconds, isZh)}` : ""}
                </>
              ) : detailText ? (
                detailText
              ) : (
                t(
                  "正在后台部署独立推理环境，运行中模型保持在线不中断",
                  "Installing isolated runtime in background · Live model stays online",
                )
              )}
            </p>
          </div>
        </div>
        <div className="oc-ota-runtime-progress-actions">
          <strong className="oc-ota-runtime-pct">{Math.round(barPct)}%</strong>
          {job && onCancel && (
            <button
              type="button"
              className="oc-ota-runtime-link"
              disabled={job.cancel_requested}
              onClick={onCancel}
            >
              {t("取消", "Cancel")}
            </button>
          )}
        </div>
      </div>

      <div className="oc-ota-bar-track">
        <motion.div
          className="oc-ota-bar-fill"
          data-shimmer={indeterminate || undefined}
          animate={{ width: `${Math.max(4, barPct)}%` }}
          transition={enabled ? SPRING.gentle : { duration: 0 }}
        />
      </div>

      <div className="oc-ota-rail oc-ota-rail-compact">
        <div className="oc-ota-rail-track" aria-hidden="true">
          <motion.div
            className="oc-ota-rail-fill"
            animate={{ width: `${railPct}%` }}
            transition={enabled ? SPRING.fluid : { duration: 0 }}
          />
        </div>
        {stepNames.map((label, idx) => {
          const doneStep = step > idx;
          const currentStep = step === idx;
          return (
            <div
              key={label}
              className="oc-ota-rail-node"
              data-done={doneStep || undefined}
              data-active={currentStep || undefined}
            >
              <span className="oc-ota-rail-dot">
                {doneStep ? <Check size={10} strokeWidth={3} /> : null}
              </span>
              <small>{label}</small>
            </div>
          );
        })}
      </div>
    </div>
  );
}

/** Editorial luminous silk-ribbon artwork inspired by ColorOS 17 Living Flow (GPU-composited, zero jagged seams). */
function SilkHeroArt() {
  return (
    <div className="oc-ota-silk-canvas" aria-hidden="true">
      <div className="oc-ota-silk-mesh oc-ota-silk-mesh-a" />
      <div className="oc-ota-silk-mesh oc-ota-silk-mesh-b" />
      <div className="oc-ota-silk-mesh oc-ota-silk-mesh-c" />
      <svg
        className="oc-ota-silk-arc"
        viewBox="0 0 960 400"
        preserveAspectRatio="xMidYMid slice"
      >
        <defs>
          <linearGradient id="oc-rim-warm" x1="0%" y1="100%" x2="100%" y2="0%">
            <stop offset="0%" stopColor="#ff884d" stopOpacity="0" />
            <stop offset="42%" stopColor="#ffb48a" stopOpacity="0.62" />
            <stop offset="76%" stopColor="#e9d5ff" stopOpacity="0.34" />
            <stop offset="100%" stopColor="#ffffff" stopOpacity="0" />
          </linearGradient>
          <linearGradient id="oc-rim-cool" x1="100%" y1="0%" x2="0%" y2="100%">
            <stop offset="0%" stopColor="#ffffff" stopOpacity="0" />
            <stop offset="50%" stopColor="#c4b5fd" stopOpacity="0.4" />
            <stop offset="100%" stopColor="#ff7b47" stopOpacity="0" />
          </linearGradient>
        </defs>
        <path
          d="M-40,388 C170,190 420,168 625,282 C755,355 865,245 1010,95"
          fill="none"
          stroke="url(#oc-rim-warm)"
          strokeWidth="1.6"
        />
        <path
          d="M90,415 C280,145 520,38 920,12"
          fill="none"
          stroke="url(#oc-rim-cool)"
          strokeWidth="1.2"
        />
      </svg>
    </div>
  );
}

/** Minimal crisp circular progress spinner matching ColorOS 17 checking state. */
function MinimalArcSpinner() {
  return (
    <svg className="oc-ota-arc-spinner" viewBox="0 0 24 24" aria-hidden="true">
      <circle
        cx="12"
        cy="12"
        r="9"
        fill="none"
        stroke="currentColor"
        strokeOpacity="0.14"
        strokeWidth="2.1"
      />
      <path
        d="M12 3a9 9 0 0 1 9 9"
        fill="none"
        stroke="currentColor"
        strokeWidth="2.1"
        strokeLinecap="round"
      />
    </svg>
  );
}

/** Animated vector checkmark draw for the calm completion state. */
function DrawnCheckmark({ animate }: { animate: boolean }) {
  return (
    <span className="oc-ota-check-badge" aria-hidden="true">
      <svg viewBox="0 0 24 24" width="20" height="20" fill="none">
        <motion.path
          d="M5.5 12.5L10 17L18.5 8"
          stroke="currentColor"
          strokeWidth="2.3"
          strokeLinecap="round"
          strokeLinejoin="round"
          initial={animate ? { pathLength: 0, opacity: 0.4 } : false}
          animate={{ pathLength: 1, opacity: 1 }}
          transition={animate ? { duration: 0.46, ease: [0.22, 1, 0.36, 1] } : { duration: 0 }}
        />
      </svg>
    </span>
  );
}

export function StudioUpdates({ saving }: { saving: boolean }) {
  const t = useText();
  const isZh = t("zh", "en") === "zh";
  const { enabled } = useInterfaceMotion();
  const query = useQuery<Release>("/api/updates");
  const [checked, setChecked] = useState<Release>();
  const [checking, setChecking] = useState(false);
  const [starting, setStarting] = useState(false);
  const [rtStarting, setRtStarting] = useState(false);
  const [rtError, setRtError] = useState("");
  const [rtJobId, setRtJobId] = useState("");
  const [startError, setStartError] = useState("");
  const [spotlightOpen, setSpotlightOpen] = useState(false);
  const [notesModalOpen, setNotesModalOpen] = useState(false);
  const [reconnecting, setReconnecting] = useState(false);
  const sawRestart = useRef(false);
  const completedRtJob = useRef("");

  const release = checked || query.data;
  const [pollMs, setPollMs] = useState(15000);
  const [rtPollMs, setRtPollMs] = useState(10000);
  const progress = useQuery<{
    current: string;
    status: Status;
    blocked_reason: string | null;
  }>("/api/updates/progress", pollMs);
  const jobsQuery = useQuery<{ items: Job[] }>("/api/jobs", rtPollMs);

  const rtJobs = (jobsQuery.data?.items || [])
    .filter((j) => j.kind === "install_runtime")
    .sort((a, b) => (b.created_at || 0) - (a.created_at || 0));
  const activeRtJob = rtJobs.find((j) => !["completed", "failed", "cancelled"].includes(j.state));
  const trackedRtJob = rtJobId ? rtJobs.find((j) => j.id === rtJobId) : undefined;
  const latestRtJob = activeRtJob || trackedRtJob || rtJobs[0];
  const rtBusy = rtStarting || !!activeRtJob;

  // Surface failed runtime install job errors (including fast failures like <20 GiB free space).
  const targetReleaseId = release?.runtime_update?.release_id || null;
  const failedRtJob =
    !activeRtJob &&
    latestRtJob?.state === "failed" &&
    latestRtJob.error &&
    (latestRtJob.id === rtJobId ||
      (targetReleaseId &&
        (!latestRtJob.runtime_release_id || latestRtJob.runtime_release_id === targetReleaseId)))
      ? latestRtJob
      : undefined;
  const visibleRtError = rtError
    ? localizePair(rtError, t)
    : failedRtJob?.error
      ? localizePair(failedRtJob.error, t)
      : "";

  useEffect(() => {
    const waitingForTracked =
      !!rtJobId && (!trackedRtJob || !["completed", "failed", "cancelled"].includes(trackedRtJob.state));
    setRtPollMs(rtBusy || waitingForTracked ? 1000 : 10000);
  }, [rtBusy, rtJobId, trackedRtJob?.state]);

  useEffect(() => {
    if (
      latestRtJob &&
      latestRtJob.state === "completed" &&
      completedRtJob.current !== latestRtJob.id
    ) {
      completedRtJob.current = latestRtJob.id;
      refreshData();
      api<Release>("/api/updates?force=true")
        .then((fresh) => setChecked(fresh))
        .catch(() => {});
    }
  }, [latestRtJob?.id, latestRtJob?.state]);

  const status = progress.data?.status;
  const stage = status?.stage;
  const busy = starting || (!!stage && !TERMINAL.has(stage));

  // Poll at 1Hz only during active OTA; stay quiet (15s) when idle to prevent unnecessary renders.
  useEffect(() => {
    setPollMs(busy || reconnecting ? 1000 : 15000);
  }, [busy, reconnecting]);
  const currentVersion = progress.data?.current || release?.current || "—";
  const currentShort = shortVersion(currentVersion);
  const latestVersion = release?.latest || null;
  const latestShort = release?.latest_display || shortVersion(latestVersion);
  const available =
    !!release?.available && !!latestVersion && latestVersion !== currentVersion;
  // Only show the post-OTA "Reload workspace" card in the browser session that actually
  // witnessed the upgrade, and never let a stale status.json hide a newer available update.
  const justInstalled =
    !available &&
    sawRestart.current &&
    stage === "installed" &&
    status?.version === currentVersion;
  const staleFailure =
    (stage === "failed" || stage === "rolled_back") &&
    available &&
    !!status?.version &&
    status.version !== latestVersion;

  // Auto-reconnect smoothly across the ~2s systemd restart window during OTA.
  useEffect(() => {
    if (stage === "installing" || stage === "restarting") {
      sawRestart.current = true;
    }
    if (!progress.error && !busy) {
      setReconnecting(false);
      return;
    }
    if (progress.error && (busy || sawRestart.current)) {
      setReconnecting(true);
      let cancelled = false;
      let inFlight = false;
      const timer = setInterval(async () => {
        if (cancelled || inFlight) return;
        inFlight = true;
        try {
          const res = await fetch("/api/health", { cache: "no-store" });
          if (res.ok && !cancelled) {
            clearInterval(timer);
            setReconnecting(false);
            progress.refresh();
            const fresh = await api<Release>("/api/updates?force=true").catch(
              () => undefined,
            );
            if (!cancelled && fresh) setChecked(fresh);
          }
        } catch {
          /* Service still restarting (~2s). */
        } finally {
          inFlight = false;
        }
      }, 1200);
      return () => {
        cancelled = true;
        clearInterval(timer);
      };
    }
  }, [stage, busy, progress.error, progress.refresh]);

  const rawBlocked = saving
    ? t("正在保存设置…", "Saving settings…")
    : progress.data?.blocked_reason || release?.blocked_reason || null;
  const blocked =
    rawBlocked && rawBlocked.includes(" / ")
      ? t(rawBlocked.split(" / ")[0], rawBlocked.split(" / ")[1])
      : rawBlocked;

  const total = status?.total_bytes || release?.size || 0;
  const done = status?.downloaded_bytes || 0;
  const downloadingPhase = stage === "downloading" || stage === "downloading_runtime";
  const pct =
    downloadingPhase && total > 0
      ? Math.min(100, status?.percent ?? (done / total) * 100)
      : stage === "verifying" || stage === "backing_up"
        ? 100
        : stage === "installing" || stage === "installing_runtime" || stage === "restarting" || stage === "installed"
          ? 100
          : 0;

  const activeStep = stage ? (STEP_INDEX[stage] ?? 0) : -1;
  const railProgress =
    activeStep <= 0 ? 0 : Math.min(100, (Math.min(activeStep, 3) / 3) * 100);

  const stageLabel: Record<string, string> = {
    queued: t("正在连接更新节点…", "Connecting to update mirror…"),
    downloading: t("正在下载系统更新", "Downloading system update"),
    downloading_runtime: t("正在下载 1CatRT 推理引擎", "Downloading 1CatRT runtime"),
    verifying: t("正在校验签名与完整性", "Verifying Ed25519 signature"),
    preparing: t("正在准备更新包", "Preparing release"),
    backing_up: t("正在创建安全快照", "Creating rollback snapshot"),
    installing_runtime: t("正在部署 1CatRT 推理引擎", "Deploying 1CatRT runtime"),
    installing: t("正在无中断安装系统更新", "Installing system update"),
    restarting: t("正在平滑重启服务", "Restarting Studio"),
    rolling_back: t("校验未通过，正在自动回滚", "Rolling back safely"),
    installed: t("系统更新已完成", "Update complete"),
    rolled_back: t("已安全回滚至原版本", "Rolled back safely"),
    failed: t("更新已暂停", "Update interrupted"),
  };

  async function handleCheck() {
    setChecking(true);
    setStartError("");
    const startedAt = Date.now();
    try {
      const fresh = await api<Release>("/api/updates?force=true");
      // Ensure the checking morph is visually legible rather than an abrupt 40ms flash.
      const wait = Math.max(0, 480 - (Date.now() - startedAt));
      if (wait > 0 && enabled) await new Promise((r) => setTimeout(r, wait));
      setChecked(fresh);
      progress.refresh();
    } catch (err) {
      setStartError(String((err as Error).message || err));
    } finally {
      setChecking(false);
    }
  }

  async function handleDirectRuntimeUpgrade() {
    if (rtBusy) return;
    setRtStarting(true);
    setRtError("");
    setRtJobId("");
    try {
      const res = await mutation<{ id?: string; already_installed?: boolean }>(
        "/api/runtimes/upgrade-latest",
        { release_id: release?.runtime_update?.release_id || undefined },
      );
      if (res?.id) setRtJobId(res.id);
      jobsQuery.refresh();
      if (res?.already_installed) {
        refreshData();
        const fresh = await api<Release>("/api/updates?force=true").catch(() => undefined);
        if (fresh) setChecked(fresh);
      }
    } catch (err) {
      setRtError(String((err as Error).message || err));
    } finally {
      setRtStarting(false);
    }
  }

  async function handleInstall() {
    if (!release?.release_id || busy || !!blocked) return;
    setStarting(true);
    setStartError("");
    sawRestart.current = false;
    try {
      await mutation("/api/updates/install", {
        release_id: release.release_id,
        switch_to_release: release.deployment.mode === "source",
      });
      progress.refresh();
    } catch (err) {
      setStartError(String((err as Error).message || err));
    } finally {
      setStarting(false);
    }
  }

  const heroVersion = available ? latestShort : currentShort;
  const highlights = release?.highlights || [];
  const stepNames = [
    t("下载", "Download"),
    t("校验", "Verify"),
    t("安装", "Install"),
    t("重启", "Restart"),
  ];

  // Unified state key drives seamless ColorOS-style in-place morph inside one card.
  const cardMode = checking
    ? "checking"
    : busy || reconnecting
      ? "updating"
      : (stage === "failed" || stage === "rolled_back") && !staleFailure
        ? "failed"
        : available
          ? "available"
          : justInstalled
            ? "installed"
            : "current";

  const spotlightChapters: {
    id: string;
    accent: string;
    category: string;
    title: string;
    body: string;
    highlights?: string[];
    stats?: { value: string; label: string }[];
    image: string;
    alt: string;
  }[] = [
    {
      id: "1catrt-v2",
      accent: "mint",
      category: t("1CatRT V2 原生引擎", "1CatRT V2 Native Engine"),
      title: t(
        "26.3 万行纯 Rust + 14.2 万行 SM70 CUDA，彻底重构本地推理底座",
        "263K lines of Pure Rust + 142K lines of SM70 CUDA 12.8",
      ),
      body: t(
        "1Cat Studio 1.0.0 正式迈入纯 Rust 推理时代。1CatRT 2.0.0 彻底脱离 Python、PyTorch 与复杂虚拟环境，以单可执行文件 + lib1cat_sm70.so 交付，原生支持 Ubuntu 22.04 / 24.04。全部 SM70（Tesla V100）算子采用 AOT 预编译与 PTX 零寄存器溢出审计，免除漫长的 torch.compile 等待，显著降低 CPU 调度延迟与主机内存开销。",
        "1Cat Studio 1.0.0 enters the pure-Rust era. 1CatRT 2.0.0 eliminates Python, PyTorch, and venv conflicts with a single native binary + lib1cat_sm70.so for Ubuntu 22.04 & 24.04. Hand-tuned AOT SM70 CUDA 12.8 kernels eliminate JIT compilation waits while slashing CPU overhead.",
      ),
      stats: [
        { value: "26.3 万行", label: t("Pure Rust 2024", "Pure Rust 2024") },
        { value: "14.2 万行", label: t("SM70 CUDA 12.8", "SM70 CUDA 12.8") },
        { value: "0 依赖", label: t("无 Python / PyTorch", "No Python / PyTorch") },
        { value: "AOT", label: t("免 JIT 原生算子", "Zero-JIT Kernels") },
      ],
      image: "/release-notes/1.0.0/1catrt-hero.jpg",
      alt: t("1CatRT 官方主视觉：26.3 万行 Pure Rust 2024 与 14.2 万行 SM70 CUDA 12.8", "1CatRT official banner"),
    },
    {
      id: "v2-runtime-ops",
      accent: "orange",
      category: t("极速冷启 · 显存休眠 · 智能调度", "Fast Reload · Sleep/Wake · LPM"),
      title: t(
        ".1cw 持久化预打包秒级启动，显存一键休眠 3 秒唤醒",
        "Persistent .1cw fast reload, instant GPU Sleep/Wake & LPM caching",
      ),
      body: t(
        "首次加载 Safetensors / GGUF 自动并行预打包为按卡切分的 .1cw 持久化分片（支持实时 GB 进度显示），二次加载直接 mmap 秒级就绪；内置显存休眠（Sleep / Wake）能力，临时腾卡后数秒即可原地唤醒；默认开启最长前缀匹配（LPM）与 FlashStates 混合状态检查点，多轮对话与 Agent 场景显著降低首字延迟。",
        "First launch auto-packs raw checkpoints into persistent per-rank .1cw shards with live GB progress so subsequent starts mmap in seconds. One-click GPU Sleep/Wake frees VRAM on demand, while LPM + FlashStates prefix caching slashes TTFT in multi-turn and Agent workloads.",
      ),
      highlights: [
        t("透明 .1cw 本地持久化缓存，按分片数自动匹配 TP 并行宽度", "Transparent .1cw local cache with automatic TP width matching"),
        t("显存一键休眠释放，数秒原地唤醒无需重启引擎", "One-click VRAM Sleep/Wake without restarting the server"),
        t("支持双开模型独立用卡与外部 V2 进程一键接管", "Concurrent dual-model serving & external V2 process adoption"),
      ],
      image: "/release-notes/1.0.0/v2-engine.png",
      alt: t("1CatRT V2 引擎运行状态卡片：显存休眠、AOT SM70、MTP·3 与前缀缓存", "1CatRT V2 live service hero card"),
    },
    {
      id: "v2-kv-spec",
      accent: "violet",
      category: t("多精度 KV · HiCache · 投机加速", "KV Codecs · HiCache · Speculation"),
      title: t(
        "FP16 到 4-bit 全谱 KV 编码 + 原生动态 MTP / DFlash2 / DSpark",
        "Full FP16-to-4-bit KV codecs + native dynamic speculative decoding",
      ),
      body: t(
        "面向超长上下文与高并发全面开放 1CatRT V2 调优能力：支持 FP16（无损）、INT8（2× 容量）、FP8 E4M3、TQ4-NC（4-bit 极致容量）与 NVFP4 五档 KV Cache 编码，可叠加 L2 主机内存 HiCache 与最高 64 路并发；原生集成动态投机解码（MTP·3 / DFlash2 / DSpark7），单卡/多卡吞吐实现跨越式提升。",
        "Unlocks full 1CatRT V2 tuning: FP16, INT8, FP8 E4M3, TQ4-NC (4-bit), and NVFP4 KV codecs, optional L2 pinned-RAM HiCache, up to 64 concurrent sequences, and native dynamic speculative decoding (MTP-3, DFlash2, DSpark7).",
      ),
      highlights: [
        t("自动调优（AUTO）按显存自动分配最优上下文与并发", "Auto-tune automatically resolves VRAM-optimal context & concurrency"),
        t("支持 .1cw 内置 DFlash2 草稿识别与同精度本地草稿自动关联", "Built-in .1cw DFlash2 detection & precision-matched draft auto-linking"),
        t("支持 256K / 512K / 1M 上下文预设与多模态视觉塔按需省显存开关", "256K/512K/1M context presets & on-demand multimodal vision toggle"),
      ],
      image: "/release-notes/1.0.0/v2-profile-tuning.png",
      alt: t("1CatRT V2 模型运行预设面板：自动调优、1M 上下文、64 并发与 MTP 加速", "1CatRT V2 profile tuning modal"),
    },
    {
      id: "flagship-models",
      accent: "purple",
      category: t("旗舰新模型库", "Flagship Model Library"),
      title: t(
        "Mistral 5 · NemoChonk 与 Muse-Glimmer 1.5 原生入库",
        "Mistral 5 NemoChonk & Muse-Glimmer 1.5 built-in",
      ),
      body: t(
        "模型库新增两大重磅 1CatRT 原生旗舰家族：Mistral 5 架构的 NemoChonk-Nano-95B-A7B-Preview（MXFP4，支持 1M 上下文、Pixtral 图像理解、工具调用、MTP·3 与 low/high/max 三档推理思考强度）；以及 Muse-Glimmer-1.5-30B（BF16 / NVFP4，支持强制思考控制与 DFlash2 140+ tok/s 极速解码）。同步收录 Flash-Next DFlash2 草稿。",
        "Adds two flagship 1CatRT-native families: NemoChonk-Nano-95B-A7B-Preview (MXFP4, 1M context, Pixtral vision, tool calling, MTP-3, 3-tier reasoning effort) and Muse-Glimmer-1.5-30B (BF16/NVFP4, required thinking controls, 140+ tok/s DFlash2), plus Flash-Next DFlash2 draft.",
      ),
      image: "/release-notes/1.0.0/flagship-models.png",
      alt: t("模型库 12 分类与 Mistral 5 NemoChonk 卡片展示", "Model library with Mistral 5 and Muse-Glimmer categories"),
    },
    {
      id: "api-gateway",
      accent: "cyan",
      category: t("多协议统一网关 · LoRA 热加载", "Multi-Protocol Gateway & LoRA"),
      title: t(
        "一套端点原生兼容 OpenAI、Responses 与 Anthropic",
        "One endpoint for OpenAI, Responses & Anthropic (Claude Code ready)",
      ),
      body: t(
        "无需额外中转层，Studio 同一地址同时提供 /v1/chat/completions、/v1/responses、/v1/messages（原生支持 x-api-key 直连 Claude Code / Cursor / Codex）与 /v1/embeddings；内置一键客户端配置复制、运行时 LoRA 适配器热加载与按名路由，并新增 3000s 长思考请求超时保护。",
        "Zero external proxies needed: serves Chat, Responses, Anthropic Messages (x-api-key ready for Claude Code, Cursor & Codex), and Embeddings from one URL, with copy-ready snippets, live LoRA hot-loading/routing, and 3000s long-reasoning timeouts.",
      ),
      image: "/release-notes/1.0.0/api-gateway.png",
      alt: t("服务页多端一键接入配置（Claude Code / dsh / Cursor / Python / cURL）", "Multi-protocol client quick-connect panel"),
    },
    {
      id: "telemetry-insights",
      accent: "sky",
      category: t("全协议吞吐与缓存洞察", "Unified Telemetry & Cache Insights"),
      title: t(
        "三协议实时计量，真实解码速度与前缀缓存命中一目了然",
        "Unified throughput & prompt-cache analytics across all protocols",
      ),
      body: t(
        "无论通过内置聊天、Agent、OpenAI API 还是 Anthropic Claude Code 发起请求，均实时统计总吞吐量、平均解码速度（tok/s）、前缀缓存命中率与请求成功率，并以分时段柱状图直观呈现，方便对比不同模型、KV 精度与投机加速策略的实际收益。",
        "Tracks tokens, live decode tok/s, prompt-cache hit ratios, and success rates uniformly across Chat, Agent, OpenAI, Responses, and Anthropic traffic with time-bucketed breakdowns.",
      ),
      image: "/release-notes/1.0.0/multi-protocol.png",
      alt: t("Token 吞吐与前缀缓存命中洞察看板", "Token throughput and prefix cache hit dashboard"),
    },
    {
      id: "storage-disks",
      accent: "emerald",
      category: t("存储盘智能管理", "Unified Storage Manager"),
      title: t(
        "自动识别本机硬盘，模型下载与 .1cw 缓存一盘搞定",
        "Auto-detect disks, keep models & .1cw cache on one drive",
      ),
      body: t(
        "设置页自动扫描系统已挂载的 NVMe、本地数据盘、系统盘与 NFS 网络存储，实时展示容量使用率与读写权限并智能推荐最大本地盘；一键即可将模型下载目录、1CatRT .1cw 预打包缓存与 ModelScope 下载临时缓存统一切换到大容量盘，彻底告别系统盘爆满。",
        "Automatically detects mounted NVMe, data disks, system root, and NFS shares, recommends the largest writable local drive, and unifies model downloads, .1cw pack cache, and ModelScope temp cache in one click.",
      ),
      image: "/release-notes/1.0.0/storage-disks.png",
      alt: t("设置页模型与缓存存储盘自动识别与切换界面", "Unified model and pack-cache disk selector in Settings"),
    },
    {
      id: "browser-sudo-auth",
      accent: "coral",
      category: t("远程一键授权", "Remote Browser Authorization"),
      title: t(
        "浏览器内直接完成 GPU 控制授权，无需 SSH 登录服务器",
        "Authorize GPU power controls directly inside the browser",
      ),
      body: t(
        "面向远程浏览器运维场景，点击「授权并启用」直接弹出安全 sudo 密码窗口即可一次性完成受限 GPU 控制助手安装，解锁省电 / 均衡 / 性能三档功耗策略；自动识别当前服务账号并支持切换管理员用户名，密码仅走内存管道直传本机 sudo，绝不落盘、不写日志。",
        "Remote operators can authorize bounded GPU power/clock controls via an in-browser sudo dialog without SSH; credentials pass strictly over a one-shot stdin pipe and are never stored or logged.",
      ),
      image: "/release-notes/1.0.0/browser-sudo-auth.png",
      alt: t("浏览器内服务器管理员 sudo 授权弹窗", "In-browser sudo authorization modal for GPU controls"),
    },
  ];

  const spotlightMoreGroups: {
    heading: string;
    items: { badge: "new" | "opt" | "fix"; label: string; text: string }[];
  }[] = [
    {
      heading: t("1CatRT V2 深度适配与内核特性", "1CatRT V2 Engine Integration"),
      items: [
        {
          badge: "new",
          label: t("新增", "NEW"),
          text: t(
            "自动发现本机 onecat 二进制、执行 `onecat doctor --json` 与 `onecat plan --json` 预检，并支持接管外部运行中的 V2 进程。",
            "Auto-discovers local onecat binaries, runs doctor/plan preflight checks, and adopts external running V2 processes.",
          ),
        },
        {
          badge: "new",
          label: t("新增", "NEW"),
          text: t(
            "完整透传 Compact Prefill Lane、LPM 调度、FlashStates 混合状态检查点与思考 Token 预算（thinking_token_budget）。",
            "Exposes Compact Prefill Lane, LPM scheduling, FlashStates checkpoints, and thinking_token_budget controls.",
          ),
        },
        {
          badge: "new",
          label: t("新增", "NEW"),
          text: t(
            "首次 .1cw 预打包期间实时监控分片写入字节数并展示真实 GB 进度，避免大权重打包触发卡顿误报或超时中止。",
            "Monitors live .1cw shard write bytes during first-load auto-packing to display real GB progress and prevent false stall aborts.",
          ),
        },
        {
          badge: "opt",
          label: t("优化", "OPT"),
          text: t(
            "V2 自动配置默认显存上限提升至 90%；兼容旧版 Python 1Cat-vLLM (1.x) 并存与按模型架构自动校验运行环境兼容性。",
            "Raises V2 auto-profile VRAM utilization default to 90% while preserving side-by-side Python 1Cat-vLLM (1.x) compatibility checks.",
          ),
        },
      ],
    },
    {
      heading: t("模型库与下载链路加固", "Model Library & Download Resilience"),
      items: [
        {
          badge: "new",
          label: t("新增", "NEW"),
          text: t(
            "运行环境下载升级为 64KB 细粒度分块与 25s 停滞/龟速自动熔断，断流自动切换香港 / 德国 / 镜像节点断点续传。",
            "Upgrades runtime downloads with 64KB chunks and 25s stall/slow-speed circuit breaking across multi-mirror fallbacks.",
          ),
        },
        {
          badge: "fix",
          label: t("修复", "FIX"),
          text: t(
            "修复运行环境下载卡死时点「取消安装」无响应的问题（补齐 install_runtime 强杀白名单）。",
            "Fixes unresponsive runtime install cancellation by adding install_runtime to the worker SIGKILL grace list.",
          ),
        },
        {
          badge: "fix",
          label: t("修复", "FIX"),
          text: t(
            "修复 BF16 / ModelOpt 权重误标 UNKNOWN / MODELOPT、.1cw 打包目录与 -assistant 草稿撞名，以及本地导入 Muse-Glimmer 未自动关联草稿的问题。",
            "Fixes BF16/ModelOpt quantization detection, .1cw pack & -assistant draft naming collisions, and local Muse-Glimmer draft auto-linking.",
          ),
        },
      ],
    },
    {
      heading: t("稳定性与 14 项实机体验打磨", "Stability & 14 Live-Audited Polish Fixes"),
      items: [
        {
          badge: "fix",
          label: t("修复", "FIX"),
          text: t(
            "修复 .1cw 内置 DFlash2 锁定保存按钮、运行时统计字段（rounds_by_k 等）污染配置库、V2 非 2 的幂显卡数未即时拦截的问题。",
            "Fixes bundled .1cw DFlash2 locking Save/Reload, telemetry polluting speculative_config, and non-power-of-two V2 GPU count validation.",
          ),
        },
        {
          badge: "fix",
          label: t("修复", "FIX"),
          text: t(
            "修复 V2 引擎日志弹窗残留 ANSI 颜色转义乱码、缓存盘空间不足缺少一键跳转引导、服务页已停止状态与「重试启动」按钮图标错位。",
            "Fixes raw ANSI codes in engine logs, adds one-click disk-full Settings guidance, and fixes stopped-state & Retry button icon alignment.",
          ),
        },
        {
          badge: "opt",
          label: t("优化", "OPT"),
          text: t(
            "全站统一 1CatRT 品牌标识与 DFlash2 / AOT SM70 文案，移除卡片重复体积显示与弹窗重复无障碍标题，补齐操作按钮胶囊徽章样式。",
            "Unifies 1CatRT branding, DFlash2/AOT SM70 badges, removes duplicate card sizes and modal titles, and refines pill badge styling.",
          ),
        },
      ],
    },
  ];

  const cardTransition = enabled ? SPRING.fluid : { duration: 0 };

  return (
    <section className="oc-ota-shell" id="settings-updates" data-state={cardMode}>
      {/* 1. Clean ColorOS 17-inspired Silk Hero Poster */}
      <div className="oc-ota-hero">
        <SilkHeroArt />

        <motion.button
          type="button"
          className="oc-ota-icon-check"
          disabled={checking || busy}
          onClick={() => void handleCheck()}
          whileTap={enabled ? { scale: 0.9 } : undefined}
          title={t("检查更新", "Check for updates")}
          aria-label={t("检查更新", "Check for updates")}
        >
          <RefreshCw
            size={15}
            className={checking ? "animate-spin" : ""}
            aria-hidden="true"
          />
        </motion.button>

        <div className="oc-ota-hero-center">
          <motion.div
            key={heroVersion}
            className="oc-ota-version-num"
            initial={enabled ? { opacity: 0, y: 8, scale: 0.96 } : false}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            transition={cardTransition}
          >
            {heroVersion}
          </motion.div>
          <div className="oc-ota-brand-name">1Cat Studio</div>
          <p className="oc-ota-subtitle">
            {available && release?.headline
              ? release.headline
              : t("纯 Rust 1CatRT V2 时代 · 更轻、更快、更懂你", "Pure-Rust 1CatRT V2 era · Lighter, faster, local by design")}
          </p>
        </div>
      </div>

      {/* 2. Single Unified Morphing Status Card (ColorOS 17 signature pattern) */}
      <motion.div
        className="oc-ota-card"
        layout
        transition={cardTransition}
        role="status"
        aria-live="polite"
      >
        <AnimatePresence mode="popLayout" initial={false}>
          {cardMode === "checking" && (
            <motion.div
              key="checking"
              className="oc-ota-checking-row"
              initial={enabled ? { opacity: 0, y: 6 } : false}
              animate={{ opacity: 1, y: 0 }}
              exit={enabled ? { opacity: 0, y: -6 } : undefined}
              transition={cardTransition}
            >
              <span>{t("正在检测更新", "Checking for updates")}</span>
              <MinimalArcSpinner />
            </motion.div>
          )}

          {cardMode === "current" && (
            <motion.div
              key="current"
              className="oc-ota-state-body"
              initial={enabled ? { opacity: 0, y: 8 } : false}
              animate={{ opacity: 1, y: 0 }}
              exit={enabled ? { opacity: 0, y: -8 } : undefined}
              transition={cardTransition}
            >
              <div className="oc-ota-state-head">
                <div>
                  <h3>{t("已是最新版本", "Up to date")}</h3>
                  <p className="oc-ota-build-id">
                    1Cat Studio {currentShort}
                    {release?.current_runtime?.name ? ` · ${release.current_runtime.name}` : ""}
                    {release?.verified
                      ? ` · ${t("官方签名已校验", "Verified signature")}`
                      : ""}
                  </p>
                </div>
              </div>
              {release?.runtime_restart_pending && (
                <div className="oc-ota-runtime-pill" role="note">
                  <Cpu size={14} aria-hidden="true" />
                  <span>
                    {t(
                      `新版 ${release.runtime_restart_pending.ready_name} 已就绪（当前在线模型仍使用 v${release.runtime_restart_pending.running_version}，下次重启模型自动生效）`,
                      `${release.runtime_restart_pending.ready_name} is ready (live model remains on v${release.runtime_restart_pending.running_version} until restarted)`,
                    )}
                  </span>
                </div>
              )}
              {!release?.runtime_restart_pending &&
                (release?.runtime_update?.needs_upgrade || rtBusy) &&
                (rtBusy ? (
                  <RuntimeUpgradeProgress
                    job={activeRtJob}
                    targetName={release?.runtime_update?.name}
                    enabled={enabled}
                    isZh={isZh}
                    t={t}
                    onCancel={
                      activeRtJob
                        ? () =>
                            void mutation(`/api/jobs/${activeRtJob.id}/cancel`).then(() =>
                              jobsQuery.refresh(),
                            )
                        : undefined
                    }
                  />
                ) : (
                  <div className="oc-ota-runtime-pill oc-ota-runtime-action" role="note">
                    <Cpu size={14} aria-hidden="true" />
                    <span style={{ flex: 1 }}>
                      {t(
                        `发现新版推理引擎 ${release?.runtime_update?.name}${release?.runtime_update?.current_version ? `（v${release.runtime_update.current_version} → v${release.runtime_update.version}）` : ""}，无需等待 Studio 版本更新`,
                        `Runtime update available: ${release?.runtime_update?.name}${release?.runtime_update?.current_version ? ` (v${release.runtime_update.current_version} → v${release.runtime_update.version})` : ""} — install directly`,
                      )}
                    </span>
                    {release?.runtime_update?.can_direct_upgrade ? (
                      <button
                        type="button"
                        className="oc-ota-runtime-link"
                        disabled={rtBusy}
                        onClick={() => void handleDirectRuntimeUpgrade()}
                      >
                        <Download size={13} aria-hidden="true" />
                        {t("一键更新引擎", "Update runtime")}
                      </button>
                    ) : (
                      <Link to="/setup" className="oc-ota-runtime-link">
                        {t("前往升级", "Upgrade")}
                        <ChevronRight size={13} aria-hidden="true" />
                      </Link>
                    )}
                  </div>
                ))}
              {visibleRtError && <ErrorNotice error={visibleRtError} />}
              <div className="oc-ota-dual-actions">
                <motion.button
                  type="button"
                  className="oc-ota-soft-btn"
                  whileTap={enabled ? { scale: 0.97 } : undefined}
                  onClick={() => setSpotlightOpen(true)}
                >
                  <span>{t("亮点功能", "Highlights")}</span>
                  <i className="oc-ota-soft-dot" aria-hidden="true" />
                </motion.button>
                <motion.button
                  type="button"
                  className="oc-ota-soft-btn"
                  whileTap={enabled ? { scale: 0.97 } : undefined}
                  onClick={() => setNotesModalOpen(true)}
                >
                  <span>{t("查看更新说明", "Release notes")}</span>
                </motion.button>
              </div>
            </motion.div>
          )}

          {cardMode === "available" && (
            <motion.div
              key="available"
              className="oc-ota-state-body"
              initial={enabled ? { opacity: 0, y: 8 } : false}
              animate={{ opacity: 1, y: 0 }}
              exit={enabled ? { opacity: 0, y: -8 } : undefined}
              transition={cardTransition}
            >
              <div className="oc-ota-state-head">
                <div>
                  <h3>
                    {release?.display_name || `1Cat Studio ${latestShort}`}
                  </h3>
                  <p className="oc-ota-build-id">
                    v{currentShort} → v{latestShort}
                    {release?.runtime_update?.name
                      ? ` · ${t("含", "incl.")} ${release.runtime_update.name}`
                      : ""}
                    {release?.size
                      ? ` · ${bytes(release.size + (release.runtime_update?.needs_upgrade && release.runtime_update.size ? release.runtime_update.size : 0))}`
                      : ""}
                    {release?.source_host ? ` · ${localizeMirrorHost(release.source_host, isZh)}` : ""}
                  </p>
                </div>
                <span className="oc-ota-new-tag">{t("新版本", "New")}</span>
              </div>

              {(release?.runtime_update?.needs_upgrade || rtBusy) &&
                (rtBusy ? (
                  <RuntimeUpgradeProgress
                    job={activeRtJob}
                    targetName={release?.runtime_update?.name}
                    enabled={enabled}
                    isZh={isZh}
                    t={t}
                    onCancel={
                      activeRtJob
                        ? () =>
                            void mutation(`/api/jobs/${activeRtJob.id}/cancel`).then(() =>
                              jobsQuery.refresh(),
                            )
                        : undefined
                    }
                  />
                ) : (
                  <div className="oc-ota-runtime-pill oc-ota-runtime-action">
                    <Cpu size={14} aria-hidden="true" />
                    <span style={{ flex: 1 }}>
                      <strong>{t("同步升级推理引擎", "Includes 1CatRT upgrade")}</strong>
                      {" · "}
                      {release?.runtime_update?.current_version
                        ? `v${release.runtime_update.current_version} → v${release.runtime_update.version}`
                        : release?.runtime_update?.name}
                      {release?.runtime_update?.size
                        ? ` · ${bytes(release.runtime_update.size)}`
                        : ""}
                      {release?.runtime_update?.notes
                        ? ` · ${release.runtime_update.notes}`
                        : ""}
                    </span>
                    {release?.runtime_update?.can_direct_upgrade && (
                      <button
                        type="button"
                        className="oc-ota-runtime-link"
                        disabled={rtBusy}
                        onClick={() => void handleDirectRuntimeUpgrade()}
                      >
                        <Download size={13} aria-hidden="true" />
                        {t("直接更新引擎", "Update runtime only")}
                      </button>
                    )}
                  </div>
                ))}
              {visibleRtError && <ErrorNotice error={visibleRtError} />}

              {(highlights.length > 0 || release?.notes) && (
                <div className="oc-ota-brief-notes">
                  {highlights.length > 0 ? (
                    <ul>
                      {highlights.slice(0, 3).map((group, idx) => (
                        <li key={idx}>
                          <strong>{group.title}</strong>
                          {group.items[0] ? <span>{group.items[0]}</span> : null}
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p>{release?.notes}</p>
                  )}
                  <button
                    type="button"
                    className="oc-ota-more-link"
                    onClick={() => setNotesModalOpen(true)}
                  >
                    <span>{t("查看完整更新说明", "Read full release notes")}</span>
                    <ChevronRight size={14} aria-hidden="true" />
                  </button>
                </div>
              )}

              {blocked && <p className="oc-muted oc-ota-blocked">{blocked}</p>}

              <div className="oc-ota-dual-actions">
                <motion.button
                  type="button"
                  className="oc-ota-soft-btn"
                  whileTap={enabled ? { scale: 0.97 } : undefined}
                  onClick={() => setSpotlightOpen(true)}
                >
                  <span>{t("亮点功能", "Highlights")}</span>
                  <i className="oc-ota-soft-dot" aria-hidden="true" />
                </motion.button>
                <motion.button
                  type="button"
                  className="oc-ota-primary-btn"
                  disabled={starting || !!blocked || !release?.verified || !release?.supported}
                  whileTap={enabled ? { scale: 0.97 } : undefined}
                  onClick={() => void handleInstall()}
                >
                  {starting ? (
                    <LoaderCircle size={15} className="animate-spin" aria-hidden="true" />
                  ) : (
                    <Download size={15} aria-hidden="true" />
                  )}
                  <span>
                    {starting
                      ? t("正在启动…", "Starting…")
                      : t("下载并安装", "Download & install")}
                  </span>
                </motion.button>
              </div>
            </motion.div>
          )}

          {cardMode === "updating" && (
            <motion.div
              key="updating"
              className="oc-ota-state-body"
              initial={enabled ? { opacity: 0, y: 8 } : false}
              animate={{ opacity: 1, y: 0 }}
              exit={enabled ? { opacity: 0, y: -8 } : undefined}
              transition={cardTransition}
            >
              <div className="oc-ota-progress-head">
                <div>
                  <h3>
                    {reconnecting
                      ? t("正在切换新版本", "Switching to new version")
                      : (stage && stageLabel[stage]) || t("正在更新", "Updating")}
                  </h3>
                  <p className="oc-ota-build-id">
                    {downloadingPhase && total > 0 ? (
                      <>
                        {bytes(done)} / {bytes(total)}
                        {status?.bytes_per_second
                          ? ` · ${bytes(status.bytes_per_second)}/s`
                          : ""}
                        {status?.eta_seconds
                          ? ` · ${formatEta(status.eta_seconds, isZh)}`
                          : ""}
                        {status?.source_host ? ` · ${localizeMirrorHost(status.source_host, isZh)}` : ""}
                      </>
                    ) : status?.detail && (stage === "installing_runtime" || stage === "verifying") ? (
                      status.detail
                    ) : (
                      t(
                        "运行中的模型推理服务保持在线不中断",
                        "Active model inference stays online during upgrade",
                      )
                    )}
                  </p>
                </div>
                {downloadingPhase && total > 0 ? (
                  <strong className="oc-ota-pct">
                    <SpringNumber
                      value={Number(pct.toFixed(1))}
                      format={{ minimumFractionDigits: 1, maximumFractionDigits: 1 }}
                      suffix="%"
                    />
                  </strong>
                ) : (
                  <MinimalArcSpinner />
                )}
              </div>

              <div
                className="oc-ota-bar-track"
                data-indeterminate={!downloadingPhase || undefined}
              >
                <motion.div
                  className="oc-ota-bar-fill"
                  animate={{
                    width: downloadingPhase ? `${Math.max(2, pct)}%` : "100%",
                  }}
                  transition={enabled ? SPRING.gentle : { duration: 0 }}
                />
              </div>

              {/* Connected 4-stage horizontal rail (no disconnected floating dots) */}
              <div className="oc-ota-rail">
                <div className="oc-ota-rail-track" aria-hidden="true">
                  <motion.div
                    className="oc-ota-rail-fill"
                    animate={{ width: `${railProgress}%` }}
                    transition={enabled ? SPRING.fluid : { duration: 0 }}
                  />
                </div>
                {stepNames.map((label, idx) => {
                  const doneStep = activeStep > idx;
                  const currentStep = activeStep === idx;
                  return (
                    <div
                      key={label}
                      className="oc-ota-rail-node"
                      data-done={doneStep || undefined}
                      data-active={currentStep || undefined}
                    >
                      <span className="oc-ota-rail-dot">
                        {doneStep ? <Check size={10} strokeWidth={3} /> : null}
                      </span>
                      <small>{label}</small>
                    </div>
                  );
                })}
              </div>
            </motion.div>
          )}

          {cardMode === "installed" && (
            <motion.div
              key="installed"
              className="oc-ota-state-body"
              initial={enabled ? { opacity: 0, y: 8 } : false}
              animate={{ opacity: 1, y: 0 }}
              exit={enabled ? { opacity: 0, y: -8 } : undefined}
              transition={cardTransition}
            >
              <div className="oc-ota-done-head">
                <DrawnCheckmark animate={enabled} />
                <div>
                  <h3>{t("系统更新已完成", "Update complete")}</h3>
                  <p className="oc-ota-build-id">
                    {status?.runtime_upgraded
                      ? t(
                          `已升级至 1Cat Studio ${shortVersion(status?.version)} 与 ${status.runtime_upgraded.name} · 运行中模型未中断`,
                          `Upgraded to 1Cat Studio ${shortVersion(status?.version)} & ${status.runtime_upgraded.name} · Zero model downtime`,
                        )
                      : t(
                          `已平滑升级至 1Cat Studio ${shortVersion(status?.version)} · 运行中模型未中断`,
                          `Upgraded to 1Cat Studio ${shortVersion(status?.version)} · Zero model downtime`,
                        )}
                  </p>
                </div>
              </div>
              <div className="oc-ota-dual-actions">
                <motion.button
                  type="button"
                  className="oc-ota-soft-btn"
                  whileTap={enabled ? { scale: 0.97 } : undefined}
                  onClick={() => setSpotlightOpen(true)}
                >
                  <span>{t("亮点功能", "Highlights")}</span>
                  <i className="oc-ota-soft-dot" aria-hidden="true" />
                </motion.button>
                <motion.button
                  type="button"
                  className="oc-ota-primary-btn"
                  whileTap={enabled ? { scale: 0.97 } : undefined}
                  onClick={() => window.location.reload()}
                >
                  <RefreshCw size={15} aria-hidden="true" />
                  <span>{t("刷新加载新界面", "Reload workspace")}</span>
                </motion.button>
              </div>
            </motion.div>
          )}

          {cardMode === "failed" && (
            <motion.div
              key="failed"
              className="oc-ota-state-body"
              initial={enabled ? { opacity: 0, y: 8 } : false}
              animate={{ opacity: 1, y: 0 }}
              exit={enabled ? { opacity: 0, y: -8 } : undefined}
              transition={cardTransition}
            >
              <div className="oc-ota-done-head">
                <span className="oc-ota-warn-badge" aria-hidden="true">
                  <AlertCircle size={18} />
                </span>
                <div>
                  <h3>
                    {(stage && stageLabel[stage]) || t("更新未完成", "Update interrupted")}
                  </h3>
                  <p className="oc-ota-build-id">
                    {status?.detail ||
                      t("网络或校验中断，支持断点续传重试。", "Interrupted — resumable on retry.")}
                  </p>
                </div>
              </div>
              <div className="oc-ota-dual-actions">
                <motion.button
                  type="button"
                  className="oc-ota-soft-btn"
                  whileTap={enabled ? { scale: 0.97 } : undefined}
                  onClick={() => void handleCheck()}
                >
                  <span>{t("重新检查", "Check again")}</span>
                </motion.button>
                {available && (
                  <motion.button
                    type="button"
                    className="oc-ota-primary-btn"
                    disabled={starting || !!blocked}
                    whileTap={enabled ? { scale: 0.97 } : undefined}
                    onClick={() => void handleInstall()}
                  >
                    <RotateCcw size={15} aria-hidden="true" />
                    <span>{t("断点续传重试", "Resume update")}</span>
                  </motion.button>
                )}
              </div>
            </motion.div>
          )}
        </AnimatePresence>
      </motion.div>

      <ErrorNotice error={startError || release?.error || query.error} />

      {/* 3. ColorOS-style Illustrated Editorial "亮点功能" Spotlight Dialog */}
      <Dialog open={spotlightOpen} onOpenChange={setSpotlightOpen}>
        <DialogContent
          className="oc-dialog oc-dialog-fixed oc-ota-spotlight-dialog"
          aria-describedby={undefined}
        >
          <DialogTitle className="sr-only">
            1Cat Studio {heroVersion} {t("亮点更新说明", "Release Highlights")}
          </DialogTitle>
          <div className="oc-ota-spotlight-hero">
            <SilkHeroArt />
            <div className="oc-ota-spotlight-hero-copy">
              <span className="oc-ota-spotlight-kicker">
                {t("重磅大版本体验升级", "MAJOR RELEASE UPGRADE")}
              </span>
              <span className="oc-ota-spotlight-ver">{heroVersion}</span>
              <h2>1Cat Studio</h2>
              <p>
                {t(
                  "纯 Rust 1CatRT V2 时代 · 更快、更轻、开箱即用",
                  "Pure-Rust 1CatRT V2 era · Faster, lighter, ready out of the box",
                )}
              </p>
            </div>
          </div>
          <div className="oc-dialog-body oc-ota-spotlight-body">
            <div className="oc-ota-editorial-feed">
              {spotlightChapters.map((chapter, idx) => (
                <motion.article
                  key={chapter.id}
                  className="oc-ota-chapter"
                  data-accent={chapter.accent}
                  initial={enabled ? { opacity: 0, y: 18 } : false}
                  animate={{ opacity: 1, y: 0 }}
                  transition={
                    enabled
                      ? { ...SPRING.gentle, delay: Math.min(idx * 0.06, 0.24) }
                      : { duration: 0 }
                  }
                >
                  <div className="oc-ota-chapter-head">
                    <span className="oc-ota-chapter-cat">{chapter.category}</span>
                    <h3>{chapter.title}</h3>
                    <p>{chapter.body}</p>
                  </div>
                  <div className="oc-ota-shot-frame">
                    <img
                      src={chapter.image}
                      alt={chapter.alt}
                      loading={idx === 0 ? "eager" : "lazy"}
                    />
                  </div>
                  {chapter.stats && (
                    <div className="oc-ota-chapter-stats">
                      {chapter.stats.map((s) => (
                        <div key={s.label}>
                          <strong>{s.value}</strong>
                          <span>{s.label}</span>
                        </div>
                      ))}
                    </div>
                  )}
                  {chapter.highlights && (
                    <ul className="oc-ota-chapter-bullets">
                      {chapter.highlights.map((line) => (
                        <li key={line}>
                          <Check size={13} aria-hidden="true" />
                          <span>{line}</span>
                        </li>
                      ))}
                    </ul>
                  )}
                </motion.article>
              ))}

              <section className="oc-ota-more-card">
                <div className="oc-ota-more-head">
                  <h3>{t("更多好用功能与修复", "More Enhancements & Fixes")}</h3>
                  <p>
                    {t(
                      "覆盖 v0.8.0 至 1.0.0 的全部核心能力演进与实机细节打磨",
                      "All core upgrades and live-audited fixes from v0.8.0 to 1.0.0",
                    )}
                  </p>
                </div>
                <div className="oc-ota-more-groups">
                  {spotlightMoreGroups.map((group) => (
                    <div className="oc-ota-more-group" key={group.heading}>
                      <h4>{group.heading}</h4>
                      <ul>
                        {group.items.map((row, i) => (
                          <li key={i}>
                            <span className="oc-ota-tag" data-kind={row.badge}>
                              {row.label}
                            </span>
                            <span>{row.text}</span>
                          </li>
                        ))}
                      </ul>
                    </div>
                  ))}
                </div>
                <div className="oc-ota-spotlight-signoff">
                  <span>1Cat Studio {heroVersion}</span>
                  <span>·</span>
                  <span>1CatRT 2.0.0</span>
                  <span>·</span>
                  <span>{t("Ed25519 官方签名校验", "Ed25519 Signed")}</span>
                </div>
              </section>
            </div>
          </div>
        </DialogContent>
      </Dialog>

      {/* 4. Clean Release Notes Dialog */}
      <Dialog open={notesModalOpen} onOpenChange={setNotesModalOpen}>
        <DialogContent className="oc-dialog oc-dialog-fixed oc-ota-notes-dialog">
          <DialogHeader>
            <DialogTitle>
              {release?.display_name || `1Cat Studio ${heroVersion}`}
            </DialogTitle>
            <p className="oc-ota-notes-sub">
              {release?.deb_version || latestVersion || currentVersion}
              {release?.size ? ` · ${bytes(release.size)}` : ""}
              {release?.published
                ? ` · ${new Date(release.published).toLocaleDateString()}`
                : ""}
            </p>
          </DialogHeader>
          <div className="oc-dialog-body oc-ota-notes-body">
            {highlights.length > 0 ? (
              <div className="oc-ota-notes-list">
                {highlights.map((group, idx) => (
                  <section key={idx} className="oc-ota-notes-section">
                    {group.category && <small>{group.category}</small>}
                    <h4>{group.title}</h4>
                    <ul>
                      {group.items.map((line, i) => (
                        <li key={i}>{line}</li>
                      ))}
                    </ul>
                  </section>
                ))}
              </div>
            ) : (
              <p className="oc-ota-plain-notes">
                {release?.notes ||
                  t(
                    "当前版本已包含最新系统优化、安全补丁与推理稳定性改进。",
                    "This release includes the latest stability, performance, and security updates.",
                  )}
              </p>
            )}
            <div className="oc-ota-notes-footnote">
              <span>
                <Zap size={13} aria-hidden="true" />
                {t("无中断升级 · 模型保持在线", "Zero downtime · Model stays live")}
              </span>
              <span>
                <ShieldCheck size={13} aria-hidden="true" />
                {t("Ed25519 签名 · 异常自动回滚", "Ed25519 signed · Auto rollback")}
              </span>
            </div>
          </div>
        </DialogContent>
      </Dialog>
    </section>
  );
}
