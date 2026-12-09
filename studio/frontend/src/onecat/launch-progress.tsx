// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useRef, useState } from "react";
import { Link } from "@tanstack/react-router";
import { AnimatePresence, motion } from "motion/react";
import { ArrowRight, AlertTriangle, LoaderCircle, Check, ChevronRight, CircleStop, Clock3, Eraser, Layers3, Radio, RotateCcw, Sparkles, Square, X } from "lucide-react";
import { toast } from "sonner";
import { Button, Progress } from "@/onecat/ui";
import { Action, ErrorNotice, useText, jobLabel } from "./common";
import { mutation, useQuery, type Engine } from "./api";
import { formatContextLen, modelLabel } from "./model-label";
import { SPRING, useInterfaceMotion } from "./motion";
import { formatMib, useVramGuardedLaunch, type VramOccupancy } from "./vram-clear";

const phases = [
  ["checking", "检查配置", "Checking configuration"],
  ["loading_weights", "加载权重", "Loading weights"],
  ["compiling", "编译算子", "Compiling kernels"],
  ["capturing_graphs", "捕获 CUDA Graph", "Capturing CUDA graphs"],
  ["checking_service", "检查服务", "Checking service"],
  ["ready", "模型就绪", "Ready"],
];
export function LaunchProgress({ compact = false }: { compact?: boolean }) {
  const t = useText();
  const { enabled } = useInterfaceMotion();
  const { data: rawEngine, error } = useQuery<Engine>("/api/inference/status");
  // During dual-launch, a second model can be loading while the primary model stays ready.
  const e = rawEngine?.loading_instance && rawEngine.state === "ready"
    ? ({ ...rawEngine, ...rawEngine.loading_instance } as Engine)
    : rawEngine;
  const { runWithVramCheck, vramModal } = useVramGuardedLaunch();
  const { data: vram } = useQuery<VramOccupancy>(
    !compact && e?.state === "failed" ? "/api/gpu/vram" : null,
    5000,
  );
  const prevStateRef = useRef<string | undefined>(undefined);
  const lastToastedCrashRef = useRef<number>(0);
  const [dismissedCrashAt, setDismissedCrashAt] = useState<number>(0);
  const lastElapsedRef = useRef<number>(0);
  const [justReady, setJustReady] = useState<{
    name: string;
    context?: string;
    elapsed: string;
  } | null>(null);

  useEffect(() => {
    const prev = prevStateRef.current;
    const cur = e?.state;
    if (cur === "loading" && (e?.elapsed_s || 0) > 0) {
      lastElapsedRef.current = e!.elapsed_s!;
    }
    if ((prev === "loading" || prev === "unavailable") && cur === "ready") {
      const secs = Math.max(0, Math.floor(lastElapsedRef.current || e?.elapsed_s || 0));
      const elapsedStr = secs > 0 ? `${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, "0")}` : "";
      setJustReady({
        name: modelLabel(e?.profile?.name || e?.profile?.served_model_name || ""),
        context: formatContextLen(e?.profile?.max_model_len),
        elapsed: elapsedStr,
      });
    } else if (cur && cur !== "ready") {
      setJustReady(null);
    }
    if (
      compact &&
      prev === "ready" &&
      cur === "failed" &&
      e?.crashed_at &&
      e.crashed_at !== lastToastedCrashRef.current
    ) {
      lastToastedCrashRef.current = e.crashed_at;
      const headline =
        e.crash_kind === "oom"
          ? t("推理引擎因显存耗尽（OOM）已异常退出", "Inference engine crashed due to GPU OOM")
          : t("推理引擎运行中异常退出", "Inference engine exited unexpectedly");
      toast.error(headline, {
        description: e.crash_detail?.summary || t("点击顶部提醒或前往服务页查看诊断与重试。", "Open Service page for diagnosis and retry."),
        duration: 10000,
      });
    }
    prevStateRef.current = cur;
  }, [compact, e?.state, e?.crashed_at, e?.crash_kind, e?.crash_detail?.summary, e?.elapsed_s, e?.profile?.name, e?.profile?.served_model_name, e?.profile?.max_model_len, t]);

  useEffect(() => {
    if (!justReady) return;
    const timer = window.setTimeout(() => setJustReady(null), 7500);
    return () => window.clearTimeout(timer);
  }, [justReady]);

  const showCompactCrash = Boolean(
    compact &&
      e?.state === "failed" &&
      e.crashed_at &&
      e.crashed_at !== dismissedCrashAt,
  );

  if (
    !e ||
    (compact &&
      !error &&
      !justReady &&
      !showCompactCrash &&
      !["loading", "unavailable"].includes(e.state))
  )
    return vramModal;
  const phase = e.phase || e.state;
  const current = phases.findIndex((p) => p[0] === phase);
  const name = phases[current];
  const waiting = ["waiting_for_requests", "waiting_for_engine", "releasing_model", "queued", "starting"].includes(e.startup_job?.stage || "");
  const seconds = Math.floor(e.elapsed_s || 0);
  const elapsed = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  const label = error
    ? t("连接中断，正在重新同步", "Disconnected; reconnecting")
    : waiting ? jobLabel(e.startup_job?.stage || "queued", t) : name
      ? t(name[1], name[2])
      : e.state === "failed"
        ? t("启动失败", "Startup failed")
        : e.state === "stopped"
          ? t("模型已停止", "Stopped")
          : t("检查服务状态", "Checking service");
  const actions = <>
    {e.actions?.cancel && (
      <Action variant={compact ? "ghost" : "default"}
        disabled={e.startup_job?.cancel_requested}
        run={() => mutation(`/api/jobs/${e.job_id}/cancel`, {})}
      >
        {compact ? <CircleStop size={14} /> : <Square size={14} />}
        {t("取消启动", "Cancel startup")}
      </Action>
    )}
    {e.actions?.stop && !e.actions.cancel && ["loading", "unavailable"].includes(e.state) && (
      <Action variant={compact ? "ghost" : "default"} run={() => mutation("/api/inference/unload", {})}>
        <Square size={14} />{t("卸载模型", "Unload model")}
      </Action>
    )}
    {e.actions?.retry && e.profile_id && (
      <Action variant={compact ? "ghost" : "default"}
        run={() =>
          runWithVramCheck(
            () => mutation("/api/inference/load", { profile_id: e.profile_id }),
            { gpuUuids: e.profile?.gpu_uuids },
          )
        }
      >
        <RotateCcw size={14} />
        {t("重试", "Retry")}
      </Action>
    )}
  </>;
  if (compact) {
    if (justReady && e.state === "ready" && !error) {
      return (
        <>
          <AnimatePresence>
            <motion.div
              key="ready-celebrate"
              className="oc-launch-banner is-ready-celebrate"
              role="status"
              aria-live="polite"
              initial={enabled ? { opacity: 0, y: -8, scale: 0.96 } : false}
              animate={{ opacity: 1, y: 0, scale: 1 }}
              exit={enabled ? { opacity: 0, y: -6, scale: 0.97 } : undefined}
              transition={enabled ? SPRING.snappy : { duration: 0 }}
            >
              <span className="oc-ready-sheen" aria-hidden="true" />
              <span className="oc-ready-mark" aria-hidden="true">
                <span className="oc-ready-ripple" />
                <svg className="oc-ready-check-svg" viewBox="0 0 24 24" fill="none">
                  <circle cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="1.8" opacity="0.28" />
                  <path
                    className="oc-ready-check-path"
                    d="M7.5 12.4L10.6 15.5L16.8 9"
                    stroke="currentColor"
                    strokeWidth="2.3"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  />
                </svg>
              </span>
              <span className="oc-launch-summary-text">
                <strong>
                  {justReady.name} {t("已就绪", "is ready")}
                </strong>
                <small>
                  <Sparkles size={11} aria-hidden="true" />
                  {justReady.context ? `${justReady.context} · ` : ""}
                  {justReady.elapsed
                    ? t(`启动耗时 ${justReady.elapsed}`, `Ready in ${justReady.elapsed}`)
                    : t("随时可对话", "Ready to chat")}
                </small>
              </span>
              <div className="oc-launch-tools">
                <Button size="sm" asChild onClick={() => setJustReady(null)}>
                  <Link to="/chat">
                    {t("开始聊天", "Chat")}
                    <ArrowRight size={13} />
                  </Link>
                </Button>
                <Button
                  size="icon-sm"
                  variant="ghost"
                  aria-label={t("关闭就绪提示", "Dismiss ready banner")}
                  onClick={() => setJustReady(null)}
                >
                  <X size={13} />
                </Button>
              </div>
            </motion.div>
          </AnimatePresence>
          {vramModal}
        </>
      );
    }
    if (showCompactCrash) {
      const crashHeadline =
        e.crash_kind === "oom"
          ? t("显存耗尽，引擎已崩溃", "Engine crashed (GPU OOM)")
          : t("推理引擎异常退出", "Engine crashed unexpectedly");
      return (
        <div className="oc-launch-banner" role="alert">
          <Link
            className="oc-launch-summary"
            to="/service"
            title={e.error || t("查看崩溃诊断详情", "View crash diagnosis")}
          >
            <span className="oc-launch-mark" aria-hidden="true">
              <AlertTriangle size={15} />
            </span>
            <span className="oc-launch-summary-text">
              <strong>{crashHeadline}</strong>
              <small>
                {e.crash_detail?.summary
                  ? e.crash_detail.summary.slice(0, 80)
                  : t("前往服务页查看原因与进程占用", "Open Service page for cause & GPU processes")}
              </small>
            </span>
            <ChevronRight className="oc-launch-chevron" size={15} aria-hidden="true" />
          </Link>
          <div className="oc-launch-tools">
            {actions}
            <Button
              size="icon-sm"
              variant="ghost"
              aria-label={t("忽略本次崩溃提示", "Dismiss crash alert")}
              onClick={() => setDismissedCrashAt(e.crashed_at || 0)}
            >
              <X size={13} />
            </Button>
          </div>
          {vramModal}
        </div>
      );
    }
    const loading = e.state === "loading" && !error;
    const progress = loading && !waiting && e.phase_progress && e.phase_progress.total > 0 ? e.phase_progress : null;
    const percent = progress ? Math.max(0, Math.min(100, progress.percent)) : null;
    return <div className="oc-launch-banner">
      <Link className="oc-launch-summary" to="/service" title={e.detail || t("查看启动详情", "View startup details")}>
        <span className="oc-launch-mark" aria-hidden="true">
          {loading ? <Layers3 size={15} /> : <Radio size={17} />}
          {loading && <svg className="oc-launch-ring" data-indeterminate={percent === null || undefined} viewBox="0 0 36 36">
            <circle className="oc-launch-track" cx="18" cy="18" r="16" />
            <circle cx="18" cy="18" r="16" pathLength="100" strokeDasharray={`${percent ?? 28} 100`} />
          </svg>}
        </span>
        <span className="oc-launch-summary-text">
          <strong role="status">{label}</strong>
          {loading && <small>
            <Clock3 aria-hidden="true" size={12} /><span className="sr-only">{t("已用", "Elapsed")} </span>{elapsed}
            {progress && <span>· {progress.done}/{progress.total}</span>}
          </small>}
        </span>
        <ChevronRight className="oc-launch-chevron" size={15} aria-hidden="true" />
        <span className="sr-only">{t("查看详情", "View details")}</span>
      </Link>
      <div className="oc-launch-tools">{actions}</div>
      {vramModal}
    </div>;
  }
  return (
    <div
      className={`oc-panel oc-launch-progress${e.state === "ready" ? " is-ready" : ""}${justReady ? " is-ready-celebrate" : ""}`}
      aria-live="polite"
    >
      <div className="oc-row">
        <div className="oc-row oc-launch-title">
          {e.state === "loading" && (
            <LoaderCircle className="animate-spin" size={18} />
          )}
          <strong>{label}</strong>
          {e.state === "loading" && (
            <span className="oc-muted">
              {t("已用", "Elapsed")} {elapsed}
            </span>
          )}
          {e.phase_progress && e.state === "loading" && (
            <span>
              {e.phase_progress.done}/{e.phase_progress.total}
            </span>
          )}
        </div>
        <div className="oc-actions">
          {actions}
        </div>
      </div>

      <div className="oc-launch-rail">
        <div className="oc-launch-rail-track" aria-hidden="true">
          <div
            className="oc-launch-rail-fill"
            style={{
              transform: `scaleX(${current <= 0 ? 0 : Math.min(1, current / (phases.length - 1))})`,
            }}
          />
        </div>
        {phases.map(([id, zh, en], i) => {
          const done = i < current || e.state === "ready";
          const active = i === current && e.state !== "ready";
          return (
            <div
              key={id}
              className="oc-launch-rail-node"
              data-done={done || undefined}
              data-active={active || undefined}
            >
              <span className="oc-launch-rail-dot">
                {done ? <Check size={10} strokeWidth={3} /> : null}
              </span>
              <small>{t(zh, en)}</small>
            </div>
          );
        })}
      </div>
      {e.state === "loading" &&
        (e.phase_progress ? (
          <Progress value={e.phase_progress.percent} />
        ) : (
          <div className="oc-progress-indeterminate" />
        ))}
      {e.state === "loading" && (
        <p className="oc-muted">
          {t(
            "编译和 CUDA Graph 捕获可能需要几分钟。服务就绪时会更新状态。",
            "Compilation and CUDA graph capture can take a few minutes. The status updates when the service is ready.",
          )}
        </p>
      )}
      {e.detail && e.state === "loading" && (
        <p className="oc-code oc-launch-detail">{e.detail}</p>
      )}
      {e.state === "ready" && justReady && (
        <div className="oc-launch-ready-footer">
          <span className="oc-launch-ready-copy">
            <Sparkles size={15} aria-hidden="true" />
            <strong>
              {justReady.name} {t("已完成加载并就绪", "loaded and ready")}
            </strong>
            {justReady.elapsed && (
              <span className="oc-muted">· {t(`耗时 ${justReady.elapsed}`, `${justReady.elapsed}`)}</span>
            )}
          </span>
          <Button size="sm" asChild>
            <Link to="/chat">
              {t("立即开始聊天", "Start chatting")}
              <ArrowRight size={14} />
            </Link>
          </Button>
        </div>
      )}
      <ErrorNotice error={error || e.error} />
      {e.state === "failed" && vram?.has_external_usage && (
        <div className="oc-vram-launch-hint" role="note">
          <span>
            {t(
              `检测到外部应用正在占用约 ${formatMib(vram.external_memory_mib)} 显存，这可能是导致启动失败的原因。`,
              `External apps are using ~${formatMib(vram.external_memory_mib)} VRAM, which may have caused startup to fail.`,
            )}
          </span>
          <div className="oc-actions">
            {e.profile_id && (
              <Action
                size="sm"
                run={async () => {
                  await mutation("/api/gpu/clear-vram", {
                    scope: "external",
                    ...(e.profile?.gpu_uuids?.length ? { gpu_uuids: e.profile.gpu_uuids } : {}),
                  });
                  return mutation("/api/inference/load", { profile_id: e.profile_id });
                }}
                success={t("已清空外部显存，正在重新启动模型", "Cleared external VRAM and restarting model")}
              >
                <Eraser size={14} />
                {t("清空外部显存并重试", "Clear external VRAM & retry")}
              </Action>
            )}
            <Link to="/performance" className="oc-ota-runtime-link">
              {t("前往性能页管理显存", "Manage VRAM in Performance")}
              <ChevronRight size={13} />
            </Link>
          </div>
        </div>
      )}
      {vramModal}

    </div>
  );
}
