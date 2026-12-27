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
    stats?: { value: string; label: string; tone?: "coral" | "mint" | "violet" | "cyan" }[];
    image?: string;
    alt?: string;
    kind?: "h3-vs" | "new-models" | "rt210-bench";
  }[] = [
    {
      id: "minimax-h3-creative",
      accent: "coral",
      category: t("原生多模态创作 · MiniMax-H3 图 / 音视频", "Native Multimodal Creation · MiniMax-H3"),
      title: t(
        "零 PyTorch / 零 ComfyUI 直出 2K 原图与立体声视频，V100 全面反超 RTX 3090",
        "Zero-PyTorch 2K Images & Stereo Video — V100 Outpaces RTX 3090",
      ),
      body: t(
        "创作中心原生接入 1CatRT MiniMax-H3-Image（INT8 ConvRot / NVFP4 双精度常驻加载，多比例与 2K 内部精绘）及 MiniMax-H3-Video（Ref2VA 8 步 Turbo LoRA + 32kHz 立体声，支持多图/多视频参考）。依托自研 SM70 Register-P FA2-v100（74.4 TFLOPS, +30.8%）与 Sol-VAE 24L（PSNR 40.30 dB），4×V100 实测全面反超 RTX 3090。",
        "Native 1CatRT MiniMax-H3-Image (INT8 ConvRot / NVFP4 resident loader, multi-aspect & 2K internal refine) and MiniMax-H3-Video (Ref2VA 8-step Turbo LoRA + 32kHz stereo with multi-image/video refs). Powered by SM70 Register-P FA2-v100 (74.4 TFLOPS) and Sol-VAE 24L (40.30 dB PSNR), 4×V100 outpaces RTX 3090 across all video benchmarks.",
      ),
      stats: [
        { value: "1.32 s", label: t("4×V100 1K 6步直出", "4×V100 1K (6-step)"), tone: "coral" },
        { value: "3.65 s", label: t("2048² 4MP DiT (60.7% MFU)", "2048² 4MP DiT (60.7% MFU)"), tone: "coral" },
        { value: "2.05×", label: t("3s 480p 视频反超 3090", "3s 480p vs RTX 3090"), tone: "mint" },
        { value: "1.75×", label: t("5s 768p 高清反超 3090", "5s 768p HD vs RTX 3090"), tone: "mint" },
      ],
      kind: "h3-vs",
      highlights: [
        t(
          "文本与创作统一顶栏模型切换：同卡互斥一键切换，消除 3.2s 前端冗余开销，16GB 卡低显存模式仅占 9.55~13.76 GiB",
          "Unified topbar model switcher across chat & creative models, cutting 3.2s UI overhead (9.55–13.76 GiB in 16GB low-VRAM mode)",
        ),
        t(
          "画廊渐进式高清灯箱 & 工作流打通：支持一键发送画布、复用参数、用作视频参考图，去掉冗余随机种子并支持关闭失败卡片",
          "Progressive HD gallery lightbox with one-click Send to Canvas, Reuse Params, Use as Video Ref, and dismissible failed cards",
        ),
      ],
      image: "/release-notes/1.1.0/creative-h3.jpg",
      alt: t("1Cat Studio 1.1.0 创作工作台 MiniMax-H3-Image 实机界面", "1Cat Studio 1.1.0 MiniMax-H3 creative workbench"),
    },
    {
      id: "new-models-multimodal",
      accent: "gold",
      category: t("全新模型支持与多模态全面解锁", "New Models & Full Multimodal Unlock"),
      title: t(
        "49 款实机验证模型阵营再扩容：混合精度新权重、视觉识图与创作模型全齐活",
        "49 Verified Models: Mixed NVFP4/FP8, Vision Unlock & Creative Suite",
      ),
      body: t(
        "在原有旗舰基础上，1.1.0 × 1CatRT 2.1.0 同步拓展多模态创作与文本新模型生态：新增 RedHatAI 混合 NVFP4/FP8 权重与 MiniMax-H3 图/视频全家桶，正式解锁 Muse-Glimmer 1.5 30B 视觉输入与 1M 超长窗，补齐外挂 --mmproj 视觉塔、GLM-5 工具语法及 MiniMax / Meta 官方图标。",
        "Expands to 49 verified models: adds RedHatAI mixed NVFP4/FP8 and the MiniMax-H3 image/video suite, unlocks Muse-Glimmer 1.5 30B vision & native 1M context, adds external --mmproj vision encoders, GLM-5 tool syntax, and official MiniMax & Meta logos.",
      ),
      kind: "new-models",
      image: "/release-notes/1.1.0/new-models.png",
      alt: t("1Cat Studio 1.1.0 模型库：Meta 官方图标、Muse-Glimmer 多模态与 12 模型分类", "1Cat Studio 1.1.0 model catalog with Meta icon and multimodal badges"),
    },
    {
      id: "rt210-kernel-speedup",
      accent: "mint",
      category: t("1CatRT 2.1.0 内核全面提速", "1CatRT 2.1.0 Kernel & KV Speedup"),
      title: t(
        "157 项引擎提交深度重写 SM70 算子，主流旗舰吞吐与纯 GPU KV 双线暴涨",
        "157 Engine Commits: Rewritten SM70 Kernels & Massive KV Capacity Gains",
      ),
      body: t(
        "1CatRT 2.1.0 落地 NVFP4/MXFP4 专家预填单读（−42%）、d128 预填注意力（−31%）、Mistral 5 索引快 4×、Vision Tensor Core 快 23–32% 与无 NVLink 机型 PCIe P2P 独立解锁；结合默认释放 Mini-PD 显存与解码前沿滚动前缀检查点，主流模型在速度、纯 GPU KV 容量与 24-Agent 长程并发上全面跃升。",
        "Single-read NVFP4/MXFP4 expert prefill (−42%), d128 prefill attention (−31%), 4× faster Mistral 5 indexing, +23–32% Vision TC, standalone PCIe P2P without NVLink, plus rolling prefix checkpoints driving massive gains across 24-Agent workloads.",
      ),
      kind: "rt210-bench",
    },
    {
      id: "unified-host-kv",
      accent: "violet",
      category: t("统一分层 Host KV · 主机内存扩显存", "Unified Tiered Host KV & Premix L2"),
      title: t(
        "把主机内存无缝当作在线 KV 与状态池，24 并发多轮 Agent 提速 8.43×",
        "Turn Host RAM into Online KV & State Pool — 8.43× Faster 24-Agent Turns",
      ),
      body: t(
        "面向大权重模型与高并发多轮 Agent 的显存瓶颈，Studio 1.1.0 全面适配 1CatRT 2.1.0 Active Sparse Host KV 与零配置 Premix L1/L2 前缀状态分层：提供「自动状态池 / 指定容量 / 关闭」三态直控，并结合 onecat plan --json 实时估算主机内存占用，热路径零掉速、逐 bit 一致。",
        "Full Studio support for 1CatRT 2.1.0 Active Sparse Host KV (Auto / Manual GB / Off) with exact onecat plan --json RAM estimates and zero-config Premix L1/L2 prefix state tiering — zero hot-path overhead and bit-exact recovery.",
      ),
      stats: [
        { value: "2.06M", label: t("Flash-Next 总 KV (32G RAM)", "Flash-Next KV (32G RAM)"), tone: "violet" },
        { value: "8.43×", label: t("24 并发 Premix L2 次轮提速", "24-Agent Premix L2 Speedup"), tone: "mint" },
        { value: "99.17%", label: t("次轮前缀命中 (原 6.36%)", "Turn-2 Hit Rate (vs 6.36%)"), tone: "cyan" },
        { value: t("0 次", "0"), label: t("KV 整块驱逐 · 逐 bit 无损", "KV Evictions · Bit-Exact") },
      ],
      highlights: [
        t(
          "解锁 DeepSeek-V4.1 Host KV & 高阶引擎参数：开放 Mini-PD Prefill 通道、QSA 稀疏索引存储、L3 NVMe 卸载与默认贪婪采样直控",
          "Unlocks DeepSeek-V4.1 Host KV, Mini-PD prefill lanes, QSA sparse index storage, L3 NVMe offload & default-greedy controls",
        ),
        t(
          "Premix L2 零配置默认开启：打破早期 16 槽上限，24 并发次轮总耗时从 35.32s 骤降至 4.19s，64GB 小内存主机自动钳位零 OOM",
          "Zero-config Premix L2 slashes 24-Agent turn-2 latency from 35.32s to 4.19s with automatic cgroup/meminfo OOM clamping",
        ),
        t(
          "多机与多架构生态拓展：1CatRT 2.1.0 新增 DeepSeek 12 卡 PP3×TP4（省 25% 卡）与 RTX 3090 SM86 原生后端，Studio 已就绪多架构探测兼容",
          "Adds DeepSeek 12-GPU PP3×TP4 (25% fewer GPUs) & RTX 3090 SM86 backend compatibility with multi-arch lib1cat_sm*.so detection",
        ),
      ],
      image: "/release-notes/1.1.0/host-kv-210.png",
      alt: t("Studio 1.1.0 高级启动配置：主机内存扩容 Host KV 三态、Mini-PD 与 QSA", "Studio 1.1.0 Host KV 3-state, Mini-PD and QSA tuning controls"),
    },
    {
      id: "agent-dsh-030",
      accent: "cyan",
      category: t("Agent 生产力与测速体验进化", "Agent Productivity & Stabilized Telemetry"),
      title: t(
        "内置升级 DeepSeek Harness 0.3.0-rc.5，真流式工具输出 + 稳态实时测速",
        "Bundled DeepSeek Harness 0.3.0-rc.5, True Streaming Tools & Jitter-Free HUD",
      ),
      body: t(
        "随 Studio 安装包同步内置升级 DeepSeek Harness 至 0.3.0-rc.5 并自动清理旧版残留；融合 1CatRT 2.1.0 架构级 O(n) 三协议增量工具流状态机，OpenAI / Anthropic / Responses 复杂工具调用实现逐 token 实时打字机输出，并彻底打磨粘贴图片气泡与测速条稳定性。",
        "Bundles DeepSeek Harness 0.3.0-rc.5 with automatic stale-vendor cleanup, pairs with 1CatRT 2.1.0 O(n) incremental tool streaming across all 3 protocols, and polishes pasted-image bubbles and live tok/s telemetry.",
      ),
      highlights: [
        t(
          "实时测速稳如磐石：优先采纳 1CatRT 2.1.0 精确 usage.timings 与 onecat_* 指标，锁定速度胶囊宽度，根治工具调用期测速时有时无与数字跳变",
          "Adopts exact 1CatRT 2.1.0 usage.timings & onecat_* metrics with width-locked HUD chips to eliminate tool-call speed drops & jitter",
        ),
        t(
          "粘贴图片气泡焕新：截图直接在对话气泡内渲染圆角缩略图与全屏灯箱（防清理持久化镜像），read_image 工具卡精简为「查看图片」",
          "Renders pasted images as clean rounded thumbnails with durable mirroring & fullscreen lightbox, simplifying read_image cards",
        ),
      ],
      image: "/release-notes/1.1.0/agent-dsh030.png",
      alt: t("1Cat Studio 1.1.0 Agent 工作台：DeepSeek Harness 0.3.0-rc.5 与稳态速度栏", "1Cat Studio 1.1.0 Agent workbench with DeepSeek Harness 0.3.0-rc.5"),
    },
    {
      id: "nvlink-live-matrix",
      accent: "emerald",
      category: t("NVLink 实时光纤互联矩阵", "Real-Time NVLink Optical Matrix"),
      title: t(
        "直采 1CatRT 真实集合通信流量，全互联拓扑与实时示波器一目了然",
        "Live 1CatRT Collective Telemetry with Mesh Topology & Oscilloscope",
      ),
      body: t(
        "性能与能效页全新上线 NVLink 实时光纤互联矩阵与聚合吞吐示波器，直连 1CatRT /v1/nvlink 底层集合通信字节遥测，动态呈现 4 卡全互联 Mesh 每条通路的实时双向带宽、峰值速率、通信频次与累计交互量（无 NVLink 的 PCIe 机器自动显示「不可用」）。",
        "Fuses real 1CatRT /v1/nvlink collective byte telemetry into an interactive optical mesh & live oscilloscope showing per-lane TX/RX bandwidth, peak rates, ops/sec, and cumulative volume (gracefully marks PCIe-only rigs unavailable).",
      ),
      image: "/release-notes/1.1.0/nvlink-live.png",
      alt: t("1Cat Studio 1.1.0 性能与能效页：NVLink 实时光纤互联矩阵与示波器看板", "1Cat Studio 1.1.0 real-time NVLink optical fabric and oscilloscope"),
    },
    {
      id: "embedded-ssh-assist",
      accent: "purple",
      category: t("内嵌一键 SSH 远程协助", "Embedded One-Click SSH Remote Assist"),
      title: t(
        "浏览器内免装客户端直连官方排查节点，唯一节点名杜绝并发冲突",
        "Zero-Install Browser-Authorized Temporary SSH Tunnel with Unique Node IDs",
      ),
      body: t(
        "针对远程浏览器使用场景，设置页「远程诊断模式」原生内嵌一键临时 SSH 远程协助：无需用户手动在宿主机终端安装任何第三方软件，输入管理员密码授权即可建立受控临时隧道；自动按「日期 + 随机串」生成唯一节点名避免多用户冲突，到期或手动断开即刻彻底关闭。",
        "Built straight into Settings → Remote Diagnostics: authorize with sudo in-browser to open a time-limited diagnostic tunnel without installing external agents, using collision-free date+random node IDs that tear down cleanly on expiry.",
      ),
      image: "/release-notes/1.1.0/ssh-assist.png",
      alt: t("1Cat Studio 1.1.0 设置页：远程诊断模式与内嵌一键 SSH 远程协助", "1Cat Studio 1.1.0 embedded one-click SSH remote assist panel"),
    },
  ];

  const spotlightMoreGroups: {
    heading: string;
    items: { badge: "new" | "opt" | "fix"; label: string; text: string }[];
  }[] = [
    {
      heading: t("本地管理与交互细节打磨", "Local Management & UI Craft"),
      items: [
        {
          badge: "opt",
          label: t("优化", "OPT"),
          text: t(
            ".1cw 本地预打包缓存从设置页迁至「模型 → 已下载」并支持自动清理，与已下载权重同页集中管理；全站弹窗精准居中对齐工作区。",
            "Moves .1cw pre-pack cache management to Models → Downloaded with auto-cleanup and centers all modals on the workspace column.",
          ),
        },
        {
          badge: "opt",
          label: t("优化", "OPT"),
          text: t(
            "修复配置差异误报横幅、弹窗提示框焦点捕获、下拉弹层半透明穿帮、Agent 分屏换行与多处英文文案残留，补齐移动端顶栏与视觉对比度细节。",
            "Eliminates false profile-diff banners, modal tooltip autofocus traps, transparent popovers, split-pane wrap issues, and i18n leaks.",
          ),
        },
      ],
    },
    {
      heading: t("低负载性能与静默诊断闭环", "Low-Overhead Runtime & Diagnostics"),
      items: [
        {
          badge: "opt",
          label: t("优化", "OPT"),
          text: t(
            "彻底消除空闲期 NVML / SQLite 轮询风暴，大幅降低待机 CPU 与磁盘开销，并显著加快模型目录、NVLink 与功耗档位响应速度。",
            "Eliminates idle NVML and SQLite polling storms, slashing idle CPU load while accelerating catalog, NVLink, and power-mode endpoints.",
          ),
        },
        {
          badge: "new",
          label: t("新增", "NEW"),
          text: t(
            "内置零隐私（零 PII）静默崩溃与安装失败诊断上报，仅采集脱敏环境摘要与错误栈，绝不读取提示词、代码或密钥，加速问题定位闭环。",
            "Adds silent zero-PII crash and install-failure telemetry collecting only sanitized environment metadata and tracebacks.",
          ),
        },
      ],
    },
    {
      heading: t("系统稳定性与底层死锁清零", "Stability & Deadlock Elimination"),
      items: [
        {
          badge: "fix",
          label: t("修复", "FIX"),
          text: t(
            "合入社区 PR #41，修复宿主机重启后残留旧 PID 干扰导致无法自动恢复上次运行模型的问题；同步完善多实例互斥与代理健壮性。",
            "Integrates community PR #41 fixing stale PID interference on boot auto-restore, alongside multi-instance and proxy hardening.",
          ),
        },
        {
          badge: "fix",
          label: t("修复", "FIX"),
          text: t(
            "1CatRT 2.1.0 全面清零 mHC 80-CTA barrier 死锁、cuBLAS 首次加载互锁（error 719）、575.x 驱动普通内存拷贝死锁与 libcuda 读写锁死锁，并新增 /ready 503 stalled 活性探测。",
            "Eliminates mHC 80-CTA, cuBLAS first-load (error 719), 575.x driver memcpy, and libcuda rwlock deadlocks, plus /ready 503 stalled probing.",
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
              : t(
                  "原生 MiniMax-H3 图/音视频创作 · 1CatRT 2.1.0 全面提速 · 更轻、更快、更懂你",
                  "Native MiniMax-H3 Creation · 1CatRT 2.1.0 Speedup · Lighter, faster, local by design",
                )}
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
                {t("重磅功能与性能大升级 · STUDIO 1.1.0 × 1CATRT 2.1.0", "MAJOR UPGRADE · STUDIO 1.1.0 × 1CATRT 2.1.0")}
              </span>
              <span className="oc-ota-spotlight-ver">{heroVersion}</span>
              <h2>1Cat Studio × 1CatRT 2.1.0</h2>
              <p>
                {t(
                  "原生 MiniMax-H3 图/音视频创作 · 新模型与视觉解锁 · 算子与 KV 全面提速 · NVLink 实时可观测",
                  "Native MiniMax-H3 Creation · New Models & Vision · 1CatRT 2.1.0 Speedup · Live NVLink Matrix",
                )}
              </p>
              <div className="oc-ota-hero-pills">
                <span className="oc-ota-hero-pill is-warm">
                  {t("H3 2K 生图", "H3 2K Image")} <b>3.65 s</b>
                </span>
                <span className="oc-ota-hero-pill">
                  {t("H3 视频", "H3 Video")} <b>2.05×</b> {t("反超 3090", "vs 3090")}
                </span>
                <span className="oc-ota-hero-pill is-sky">
                  {t("24-Agent 首字", "24-Agent TTFT")} <b>−98%</b>
                </span>
                <span className="oc-ota-hero-pill is-violet">
                  {t("Host KV 扩至", "Host KV up to")} <b>2.06M</b>
                </span>
              </div>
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
                  {chapter.image && (
                    <div className="oc-ota-shot-frame">
                      <img
                        src={chapter.image}
                        alt={chapter.alt || chapter.title}
                        loading={idx === 0 ? "eager" : "lazy"}
                      />
                    </div>
                  )}
                  {chapter.kind === "rt210-bench" && (
                    <div className="oc-ota-shot-frame">
                      <div className="oc-ota-bench-card">
                        <div className="oc-ota-bench-top">
                          <div className="oc-ota-bench-title">
                            <span className="oc-ota-bench-dot" aria-hidden="true" />
                            <span>{t("1CatRT 2.0.0 → 2.1.0 实测提速与 KV 扩容对比", "1CatRT 2.0.0 → 2.1.0 Speed & KV Benchmarks")}</span>
                          </div>
                          <span className="oc-ota-bench-env">4× V100-SXM2-32GB · 1,530 MHz</span>
                        </div>
                        <div className="oc-ota-bench-list">
                          {[
                            {
                              model: "Gemma-4 26B FP16",
                              sub: t("单发解码 · C4 518 / C8 796 tok/s", "Single decode · C4 518 / C8 796 tok/s"),
                              delta: "+104% ~ +117%",
                              tone: "mint",
                              oldPct: 49,
                              newPct: 100,
                              oldLabel: "2.0.0",
                              oldVal: "108.5 tok/s",
                              newVal: "221.0 tok/s",
                              barClass: "is-mint",
                            },
                            {
                              model: "Flash-Next NVFP4",
                              sub: t("纯 GPU KV · 24-Agent 聚合 2,244 t/s (+49%)", "Pure GPU KV · 24-Agent 2,244 t/s (+49%)"),
                              delta: "KV +102% · TTFT −98%",
                              tone: "cyan",
                              oldPct: 49.5,
                              newPct: 100,
                              oldLabel: "2.0.0",
                              oldVal: "465K KV · 21.4s TTFT",
                              newVal: "938K KV · 408ms TTFT",
                              barClass: "is-cyan",
                            },
                            {
                              model: "Qwen4-35B-A3B NVFP4 · DF7",
                              sub: t("纯 GPU KV · C16 满宽聚合 4,442 tok/s", "Pure GPU KV · C16 4,442 tok/s"),
                              delta: t("+41.3% KV · C32 零抢占", "+41.3% KV · Zero Preempt"),
                              tone: "mint",
                              oldPct: 70.7,
                              newPct: 100,
                              oldLabel: "2.0.0",
                              oldVal: "3.87M KV · FP8 18.3K",
                              newVal: "5.47M KV · FP8 20.7K",
                              barClass: "is-mint",
                            },
                            {
                              model: "Inkling-2-Mini",
                              sub: t("TP2 8K 冷预填提速 · TP4 KV 扩至 1.35M", "TP2 8K cold prefill · TP4 KV 1.35M"),
                              delta: t("冷预填 +51.3%", "Prefill +51.3%"),
                              tone: "violet",
                              oldPct: 66,
                              newPct: 100,
                              oldLabel: "2.0.0",
                              oldVal: "2.41K tok/s",
                              newVal: "3.65K tok/s",
                              barClass: "is-violet",
                            },
                            {
                              model: "Mistral 5 & Muse-Glimmer",
                              sub: t("滚动前缀检查点 · 24-Agent +38% / +11%", "Rolling prefix checkpoint · 24-Agent +38%/+11%"),
                              delta: t("命中率 97.9% / 99.6%", "Hit 97.9% / 99.6%"),
                              tone: "mint",
                              oldPct: 50.4,
                              newPct: 99.6,
                              oldLabel: t("旧版", "Prev"),
                              oldVal: t("50.2% 长对话命中", "50.2% long-chat hit"),
                              newVal: "97.9% · Claude Code 99.6%",
                              barClass: "is-amber",
                            },
                          ].map((row) => (
                            <div key={row.model} className="oc-ota-bench-item">
                              <div className="oc-ota-bench-row-head">
                                <span className="oc-ota-bench-model">
                                  {row.model}
                                  <small>{row.sub}</small>
                                </span>
                                <span className={`oc-ota-bench-delta is-${row.tone}`}>{row.delta}</span>
                              </div>
                              <div className="oc-ota-bench-bars">
                                <div className="oc-ota-bar-line">
                                  <span className="oc-ota-bar-ver">{row.oldLabel}</span>
                                  <div className="oc-ota-bar-track-sm">
                                    <div className="oc-ota-bar-fill-sm is-old" style={{ width: `${row.oldPct}%` }} />
                                  </div>
                                  <span className="oc-ota-bar-num">{row.oldVal}</span>
                                </div>
                                <div className="oc-ota-bar-line">
                                  <span className="oc-ota-bar-ver is-v21">2.1.0</span>
                                  <div className="oc-ota-bar-track-sm">
                                    <div className={`oc-ota-bar-fill-sm ${row.barClass}`} style={{ width: `${row.newPct}%` }} />
                                  </div>
                                  <span className="oc-ota-bar-num is-hi">{row.newVal}</span>
                                </div>
                              </div>
                            </div>
                          ))}
                        </div>
                        <div className="oc-ota-bench-foot">
                          <span className="oc-ota-bench-chip"><b>−42%</b> {t("专家预填单读", "Single-read MoE prefill")}</span>
                          <span className="oc-ota-bench-chip"><b>−31%</b> {t("d128 预填注意力", "d128 prefill attn")}</span>
                          <span className="oc-ota-bench-chip"><b>4×</b> {t("Mistral 5 索引加速", "Mistral 5 index")}</span>
                          <span className="oc-ota-bench-chip"><b>2,668</b> {t("SM70 零溢出 AOT 核", "Zero-spill SM70 AOT kernels")}</span>
                        </div>
                      </div>
                    </div>
                  )}
                  {chapter.stats && (
                    <div className="oc-ota-chapter-stats">
                      {chapter.stats.map((s) => (
                        <div key={s.label}>
                          <strong data-tone={s.tone}>{s.value}</strong>
                          <span>{s.label}</span>
                        </div>
                      ))}
                    </div>
                  )}
                  {chapter.kind === "h3-vs" && (
                    <div className="oc-ota-vs-board">
                      <div className="oc-ota-vs-head">
                        <span>{t("MiniMax-H3 Ref2VA 音视频同步实测（8 步 Turbo LoRA + 32kHz 立体声）", "MiniMax-H3 Ref2VA Video + 32kHz Stereo (8-Step Turbo LoRA)")}</span>
                        <small>{t("V100 全面反超 RTX 3090 (48GB)", "V100 Outpaces RTX 3090 (48GB)")}</small>
                      </div>
                      <div className="oc-ota-vs-row is-hdr">
                        <span>{t("任务规格", "Spec")}</span>
                        <span className="is-num">RTX 3090</span>
                        <span className="is-num">2×V100 TP2</span>
                        <span className="is-num">4×V100 TP4</span>
                        <span className="is-num">{t("领先倍率", "Speedup")}</span>
                      </div>
                      {[
                        { spec: t("3s · 864×480 立体声", "3s · 864×480 Stereo"), r3090: "37.4 s", tp2: "30.80 s", tp4: "18.25 s", mult: "2.05×" },
                        { spec: t("8s · 960×544 (192 帧)", "8s · 960×544 (192f)"), r3090: "161.3 s", tp2: "—", tp4: "97.04 s", mult: "1.66×" },
                        { spec: t("5s · 1344×768 (768p HD)", "5s · 1344×768 (768p)"), r3090: "233.1 s", tp2: "207.14 s", tp4: "133.27 s", mult: "1.75×" },
                      ].map((row) => (
                        <div key={row.spec} className="oc-ota-vs-row">
                          <span className="is-spec">{row.spec}</span>
                          <span className="is-dim">{row.r3090}</span>
                          <span className="is-dim">{row.tp2}</span>
                          <span className="is-val">{row.tp4}</span>
                          <span className="oc-ota-vs-badge">{row.mult}</span>
                        </div>
                      ))}
                    </div>
                  )}
                  {chapter.kind === "new-models" && (
                    <div className="oc-ota-model-grid">
                      {[
                        {
                          title: t("MiniMax-H3 图 / 音视频全家桶", "MiniMax-H3 Image & Video"),
                          tag: t("全新创作", "NEW CREATIVE"),
                          tone: "coral",
                          desc: t(
                            "原生收录 H3-Image（INT8 ConvRot / NVFP4 双精度）与 H3-Video Ref2VA（INT8 + 8 步 Turbo LoRA），补齐 MiniMax 官方图标，一站式下载与常驻加载。",
                            "Native H3-Image (INT8 ConvRot / NVFP4) & H3-Video Ref2VA (INT8 + 8-step Turbo LoRA) with official MiniMax icon & resident loader.",
                          ),
                        },
                        {
                          title: "RedHatAI / Qwen3.8-27B-NVFP4",
                          tag: t("全新入库", "NEW MODEL"),
                          tone: "gold",
                          desc: t(
                            "混合精度 NVFP4 / FP8（Attention 与末 8 层 MLP 保持 FP8、视觉塔保留 BF16、内置 MTP），兼顾无损精度与 DFlash2 / MTP 投机加速，已验证模型扩至 49 款。",
                            "Mixed NVFP4/FP8 (FP8 attention & last 8 MLP layers, BF16 vision tower, built-in MTP) with DFlash2/MTP support across 49 verified models.",
                          ),
                        },
                        {
                          title: t("Muse-Glimmer 1.5 30B 满血版", "Muse-Glimmer 1.5 30B Full"),
                          tag: t("视觉解锁", "VISION"),
                          tone: "cyan",
                          desc: t(
                            "全面启用多模态视觉输入（聊天 + Agent 识图），落地 SWA-2048 滑动环与原生 1M FP16 超长窗（512K 单发 276 tok/s），补齐 Meta 官方品牌图标。",
                            "Unlocks multimodal vision input in Chat & Agent, SWA-2048 ring & native 1M FP16 context (276 tok/s @ 512K) with official Meta logo.",
                          ),
                        },
                        {
                          title: t("外挂 --mmproj · GLM-5 · 95B 满宽", "--mmproj · GLM-5 · 95B"),
                          tag: t("生态扩容", "ECOSYSTEM"),
                          tone: "mint",
                          desc: t(
                            "支持 GGUF 多模态外挂 --mmproj 视觉编码器与 GLM-5 工具调用语法；Mistral 5 95B 达成 256K 零衰减（8.34ms）与 24 并发 2,332 tok/s 满宽输出。",
                            "Adds external GGUF --mmproj vision projectors & GLM-5 tool parser; Mistral 5 95B reaches zero-decay 256K (8.34ms) & 2,332 tok/s at C24.",
                          ),
                        },
                      ].map((item) => (
                        <div key={item.title} className="oc-ota-model-tile">
                          <div className="oc-ota-model-tile-head">
                            <strong>{item.title}</strong>
                            <span className={`oc-ota-model-pill is-${item.tone}`}>{item.tag}</span>
                          </div>
                          <p>{item.desc}</p>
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
                  <h3>{t("更多实用体验优化与底层稳定性深修", "More Enhancements & Deep Stability Fixes")}</h3>
                  <p>
                    {t(
                      "覆盖 v1.0.1 至 1.1.0（Studio 30+ 提交）与 1CatRT 2.1.0（157 项引擎提交）的全链路打磨",
                      "All core upgrades across Studio 1.0.1→1.1.0 and 1CatRT 2.1.0 (157 commits)",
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
                  <span>1CatRT 2.1.0</span>
                  <span>·</span>
                  <span>DeepSeek Harness 0.3.0-rc.5</span>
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
