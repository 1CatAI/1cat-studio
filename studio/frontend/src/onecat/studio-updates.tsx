// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useRef, useState } from "react";
import {
  ArrowRight,
  Check,
  CheckCircle2,
  ChevronUp,
  Cpu,
  Download,
  LoaderCircle,
  RefreshCw,
  RotateCcw,
  ShieldCheck,
  Sparkles,
  Zap,
} from "lucide-react";
import { api, mutation, useQuery } from "./api";
import { bytes, ErrorNotice, useText } from "./common";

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
  finished_at?: number;
};

type Release = {
  current: string;
  current_display?: string;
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

function formatEta(seconds?: number | null, zh = true): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds <= 0) return "";
  if (seconds < 60) return zh ? `约 ${Math.ceil(seconds)} 秒` : `~${Math.ceil(seconds)}s`;
  const mins = Math.floor(seconds / 60);
  const secs = Math.ceil(seconds % 60);
  return zh ? `约 ${mins} 分 ${secs} 秒` : `~${mins}m ${secs}s`;
}

function HighlightIcon({ name }: { name?: string }) {
  if (name === "zap") return <Zap size={15} aria-hidden="true" />;
  if (name === "cpu") return <Cpu size={15} aria-hidden="true" />;
  if (name === "shield") return <ShieldCheck size={15} aria-hidden="true" />;
  return <Sparkles size={15} aria-hidden="true" />;
}

const STEP_INDEX: Record<string, number> = {
  queued: 0,
  downloading: 0,
  verifying: 1,
  preparing: 1,
  backing_up: 1,
  installing: 2,
  restarting: 3,
  installed: 4,
};

export function StudioUpdates({ saving }: { saving: boolean }) {
  const t = useText();
  const isZh = t("zh", "en") === "zh";
  const query = useQuery<Release>("/api/updates");
  const [checked, setChecked] = useState<Release>();
  const [checking, setChecking] = useState(false);
  const [starting, setStarting] = useState(false);
  const [startError, setStartError] = useState("");
  const [notesOpen, setNotesOpen] = useState(true);
  const [reconnecting, setReconnecting] = useState(false);
  const sawRestart = useRef(false);

  const release = checked || query.data;
  const progress = useQuery<{
    current: string;
    status: Status;
    blocked_reason: string | null;
  }>("/api/updates/progress", 1000);

  const status = progress.data?.status;
  const stage = status?.stage;
  const busy = starting || (!!stage && !TERMINAL.has(stage));
  const currentVersion = progress.data?.current || release?.current || "—";
  const currentShort = shortVersion(currentVersion);
  const latestVersion = release?.latest || null;
  const latestShort = release?.latest_display || shortVersion(latestVersion);
  const available =
    !!release?.available && !!latestVersion && latestVersion !== currentVersion;
  const justInstalled =
    stage === "installed" && status?.version === currentVersion;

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
      const timer = setInterval(async () => {
        try {
          const res = await fetch("/api/health", { cache: "no-store" });
          if (res.ok) {
            setReconnecting(false);
            progress.refresh();
            const fresh = await api<Release>("/api/updates?force=true").catch(
              () => undefined,
            );
            if (fresh) setChecked(fresh);
          }
        } catch {
          /* Service still restarting (~2s). */
        }
      }, 1200);
      return () => clearInterval(timer);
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
  const pct =
    stage === "downloading" && total > 0
      ? Math.min(100, status?.percent ?? (done / total) * 100)
      : stage === "verifying" || stage === "backing_up"
        ? 100
        : stage === "installing" || stage === "restarting" || stage === "installed"
          ? 100
          : 0;

  const activeStep = stage ? (STEP_INDEX[stage] ?? 0) : -1;

  const stageLabel: Record<string, string> = {
    queued: t("正在连接更新节点…", "Connecting to update mirror…"),
    downloading: t("正在下载系统更新包…", "Downloading update package…"),
    verifying: t("正在校验 Ed25519 签名与 SHA256…", "Verifying Ed25519 signature & SHA256…"),
    preparing: t("正在准备更新包…", "Preparing release…"),
    backing_up: t("正在备份数据库与回滚快照…", "Backing up database & rollback snapshot…"),
    installing: t("正在无中断安装更新（运行中模型不受影响）…", "Installing update (active model stays online)…"),
    restarting: t("服务平滑重启中，马上恢复连接…", "Restarting Studio smoothly…"),
    rolling_back: t("健康检查未通过，正在自动回滚…", "Health check failed; rolling back…"),
    installed: t("系统更新已完成", "Update complete"),
    rolled_back: t("更新未通过验证，已自动回滚至原版本", "Update rolled back safely"),
    failed: t("更新中断，可断点续传重试", "Update interrupted — tap retry to resume"),
  };

  async function handleCheck() {
    setChecking(true);
    setStartError("");
    try {
      const fresh = await api<Release>("/api/updates?force=true");
      setChecked(fresh);
      progress.refresh();
    } catch (err) {
      setStartError(String((err as Error).message || err));
    } finally {
      setChecking(false);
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

  return (
    <section
      className="oc-ota-shell"
      id="settings-updates"
      data-state={
        busy
          ? "updating"
          : justInstalled
            ? "installed"
            : available
              ? "available"
              : "current"
      }
    >
      {/* 1. Flagship ColorOS / iOS-style Animated Hero Banner */}
      <div className="oc-ota-hero">
        <div className="oc-ota-aurora" aria-hidden="true">
          <span className="oc-ota-orb oc-ota-orb-1" />
          <span className="oc-ota-orb oc-ota-orb-2" />
          <span className="oc-ota-orb oc-ota-orb-3" />
          <span className="oc-ota-wave" />
        </div>

        <div className="oc-ota-hero-top">
          <span className="oc-ota-brand-chip">
            <ShieldCheck size={13} aria-hidden="true" />
            {release?.verified
              ? t("Ed25519 官方签名", "Ed25519 Signed")
              : t("软件更新", "Software Update")}
          </span>
          <button
            type="button"
            className="oc-ota-refresh-btn"
            disabled={checking || busy}
            onClick={() => void handleCheck()}
            title={t("检查更新", "Check for updates")}
            aria-label={t("检查更新", "Check for updates")}
          >
            <RefreshCw
              size={15}
              className={checking ? "animate-spin" : ""}
              aria-hidden="true"
            />
            <span>{checking ? t("检查中", "Checking") : t("检查更新", "Check")}</span>
          </button>
        </div>

        <div className="oc-ota-hero-center">
          <div className="oc-ota-version-num">{heroVersion}</div>
          <div className="oc-ota-brand-name">1Cat Studio</div>
          {available && release?.headline ? (
            <p className="oc-ota-headline">{release.headline}</p>
          ) : (
            <div className="oc-ota-state-pill" data-ok={!available || justInstalled || undefined}>
              {justInstalled ? (
                <>
                  <CheckCircle2 size={14} aria-hidden="true" />
                  {t("已升级至最新版本", "Updated to latest")}
                </>
              ) : available ? (
                <>
                  <Sparkles size={14} aria-hidden="true" />
                  {t("发现新版本", "Update available")}
                </>
              ) : (
                <>
                  <Check size={14} aria-hidden="true" />
                  {t("已是最新版本", "Up to date")}
                </>
              )}
            </div>
          )}
        </div>
      </div>

      {/* 2. Version Comparison Strip (Current -> Target) */}
      <div className="oc-ota-compare">
        <div className="oc-ota-ver-box">
          <small>{t("当前版本", "Current")}</small>
          <strong>v{currentShort}</strong>
          <span>{currentVersion}</span>
        </div>

        <div className="oc-ota-arrow" data-active={available || busy || undefined} aria-hidden="true">
          <ArrowRight size={18} />
        </div>

        <div className="oc-ota-ver-box" data-highlight={available || undefined}>
          <small>
            {available
              ? t("可升级版本", "New version")
              : t("云端最新", "Latest")}
          </small>
          <strong>{latestVersion ? `v${latestShort}` : `v${currentShort}`}</strong>
          <span>
            {release?.size ? bytes(release.size) : t("已同步", "Synced")}
            {release?.source_host ? ` · ${release.source_host}` : ""}
          </span>
        </div>
      </div>

      {/* 3. Live 4-Stage OTA Progress Card (when downloading / installing / finished / failed) */}
      {(busy || reconnecting || stage === "installed" || stage === "failed" || stage === "rolled_back") && (
        <div className="oc-ota-progress-card" role="status" aria-live="polite" data-stage={stage || "reconnecting"}>
          <div className="oc-ota-stepper">
            {stepNames.map((label, idx) => {
              const doneStep = activeStep > idx || stage === "installed";
              const currentStep = activeStep === idx && busy;
              return (
                <div
                  key={label}
                  className="oc-ota-step"
                  data-done={doneStep || undefined}
                  data-active={currentStep || undefined}
                >
                  <span className="oc-ota-step-dot">
                    {doneStep ? (
                      <Check size={12} strokeWidth={2.6} />
                    ) : currentStep ? (
                      <LoaderCircle size={12} className="animate-spin" />
                    ) : (
                      idx + 1
                    )}
                  </span>
                  <small>{label}</small>
                </div>
              );
            })}
          </div>

          <div className="oc-ota-progress-head">
            <span className="oc-ota-progress-title">
              {reconnecting
                ? t("服务正在切换新版本，即将自动重连…", "Switching to new version, reconnecting…")
                : (stage && stageLabel[stage]) || t("正在处理…", "Processing…")}
            </span>
            {stage === "downloading" && total > 0 && (
              <strong className="oc-ota-progress-pct">{pct.toFixed(1)}%</strong>
            )}
          </div>

          {(busy || reconnecting) && (
            <div className="oc-ota-bar-track" data-indeterminate={stage !== "downloading" || undefined}>
              <div
                className="oc-ota-bar-fill"
                style={{
                  width: stage === "downloading" ? `${Math.max(2, pct)}%` : "100%",
                }}
              />
            </div>
          )}

          {stage === "downloading" && total > 0 && (
            <div className="oc-ota-progress-meta">
              <span>
                {bytes(done)} / {bytes(total)}
              </span>
              <span>
                {status?.bytes_per_second ? `${bytes(status.bytes_per_second)}/s` : ""}
                {status?.eta_seconds ? ` · ${formatEta(status.eta_seconds, isZh)}` : ""}
                {status?.source_host ? ` · ${status.source_host}` : ""}
              </span>
            </div>
          )}

          {stage === "installed" && (
            <div className="oc-ota-done-row">
              <span className="oc-ota-done-msg">
                <CheckCircle2 size={16} />
                {t(
                  `已成功升级至 v${shortVersion(status?.version)}，运行中的模型服务未中断。`,
                  `Upgraded to v${shortVersion(status?.version)} with zero model downtime.`,
                )}
              </span>
              <button
                type="button"
                className="oc-ota-pill-btn oc-ota-pill-secondary"
                onClick={() => window.location.reload()}
              >
                <RefreshCw size={14} />
                {t("刷新加载新界面", "Reload UI")}
              </button>
            </div>
          )}

          {(stage === "failed" || stage === "rolled_back") && (
            <div className="oc-ota-fail-row">
              <p className="oc-status-warn">{status?.detail || t("升级未完成", "Update failed")}</p>
              {available && (
                <button
                  type="button"
                  className="oc-ota-pill-btn oc-ota-pill-secondary"
                  disabled={starting || !!blocked}
                  onClick={() => void handleInstall()}
                >
                  <RotateCcw size={14} />
                  {t("重试下载并安装", "Retry update")}
                </button>
              )}
            </div>
          )}
        </div>
      )}

      {/* 4. Software Version & Collapsible Changelog Card (ColorOS 17 layout) */}
      {(available || highlights.length > 0 || release?.notes) && (
        <div className="oc-ota-notes-card">
          <div className="oc-ota-notes-meta">
            <div>
              <h3>{t("软件版本", "Software version")}</h3>
              <p>
                {release?.deb_version || latestVersion || currentVersion}
                {release?.size ? `  |  ${bytes(release.size)}` : ""}
                {release?.published
                  ? `  |  ${new Date(release.published).toLocaleDateString()}`
                  : ""}
              </p>
            </div>
          </div>

          <button
            type="button"
            className="oc-ota-notes-toggle"
            aria-expanded={notesOpen}
            onClick={() => setNotesOpen((v) => !v)}
          >
            <span>{t("更新说明", "What's new")}</span>
            <span className="oc-ota-chevron" data-open={notesOpen || undefined}>
              <ChevronUp size={16} />
            </span>
          </button>

          <div className="oc-ota-accordion" data-open={notesOpen || undefined}>
            <div className="oc-ota-accordion-inner">
              {highlights.length > 0 ? (
                <div className="oc-ota-highlights">
                  {highlights.map((group, idx) => (
                    <div key={idx} className="oc-ota-highlight-item">
                      <div className="oc-ota-highlight-head">
                        <span className="oc-ota-highlight-icon">
                          <HighlightIcon name={group.icon} />
                        </span>
                        <div>
                          {group.category && (
                            <small className="oc-ota-highlight-cat">{group.category}</small>
                          )}
                          <h4>{group.title}</h4>
                        </div>
                      </div>
                      <ul>
                        {group.items.map((line, i) => (
                          <li key={i}>{line}</li>
                        ))}
                      </ul>
                    </div>
                  ))}
                </div>
              ) : release?.notes ? (
                <p className="oc-ota-plain-notes">{release.notes}</p>
              ) : null}

              <div className="oc-ota-guarantees">
                <span>
                  <Zap size={13} aria-hidden="true" />
                  {t("无中断升级 · 模型保持在线", "Zero downtime · Model stays live")}
                </span>
                <span>
                  <ShieldCheck size={13} aria-hidden="true" />
                  {t("断点续传 · 异常自动回滚", "Resumable · Auto-rollback")}
                </span>
              </div>
            </div>
          </div>
        </div>
      )}

      <ErrorNotice error={startError || release?.error || query.error} />
      {blocked && !busy && <p className="oc-muted oc-ota-blocked">{blocked}</p>}

      {/* 5. Floating Pill Primary CTA ("下载并安装") */}
      {available && !busy && !reconnecting && (
        <div className="oc-ota-cta-wrap">
          <button
            type="button"
            className="oc-ota-pill-btn"
            disabled={starting || !!blocked || !release?.verified || !release?.supported}
            onClick={() => void handleInstall()}
          >
            {starting ? (
              <LoaderCircle size={17} className="animate-spin" aria-hidden="true" />
            ) : (
              <Download size={17} aria-hidden="true" />
            )}
            <span>
              {starting
                ? t("正在启动升级…", "Starting update…")
                : t("下载并安装", "Download and install")}
            </span>
          </button>
        </div>
      )}
    </section>
  );
}
