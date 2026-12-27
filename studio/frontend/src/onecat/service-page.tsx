import { LaunchProgress } from "./launch-progress";
import { creativeServiceTitle, isVideoCreativeService, useH3ImageStatus } from "./creative/h3-image-loader";
import { RequestHistory } from "./request-history";
import { TokenUsage } from "./token-usage";
import { accelerationLabel, formatContextLen, modelLabel, modelPublisher } from "./model-label";
import { useBrowserState } from "./browser-state";
// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useState } from "react";
import { Link } from "@tanstack/react-router";
import {
  Copy,
  KeyRound,
  Plus,
  Square,
  RotateCcw,
  FileText,
  X,
  Download,
  Trash2,
  Gauge,
  LoaderCircle,
  Play,
  Terminal,
  MessageSquare,
  ChevronDown,
  Cpu,
  Zap,
  Sparkles,
  CheckCircle2,
  Activity,
  Server,
  Moon,
  Sun,
  Image as ImageIcon,
} from "lucide-react";
import { AnimatePresence, motion } from "motion/react";
import { Segments, SPRING, SpringNumber } from "./motion";
import { Button } from "@/onecat/ui";
import { Input } from "@/onecat/ui";
import { Progress } from "@/onecat/ui";
import { DownloadProgressBar } from "@/onecat/download-progress";
import { RuntimeLogActions } from "./log-analysis";
import { useVramGuardedLaunch } from "./vram-clear";
import {
  useQuery,
  copyText,
  mutation,
  refreshData,
  type Engine,
  type GPU,
  type Job,
  type RequestHistory as History,
} from "./api";
import { readyInstancesOf, setSelectedModelAlias } from "./selected-model";
import {
  Page,
  Field,
  Action,
  Empty,
  ErrorNotice,
  Modal,
  useText,
  jobLabel,
} from "./common";

const routineJobs = new Set(["start_model", "apply_gpu_settings"]);

export function ServicePage() {
  const t = useText();
  const { runWithVramCheck, vramModal } = useVramGuardedLaunch();
  const { data: engine, error } = useQuery<Engine>(
    "/api/inference/status",
    2000,
  );
  const { data: creativeStatus, refresh: refreshCreative } = useH3ImageStatus(true);
  const creativeService =
    creativeStatus?.active_native_service ||
    creativeStatus?.active_video_service ||
    creativeStatus?.active_service ||
    null;
  const creativeIsVideo = isVideoCreativeService(creativeService);
  const creativeState = creativeService?.instance?.state || "stopped";
  const creativeActive = Boolean(
    creativeService && ["ready", "loading", "stopping"].includes(creativeState),
  );
  const { data: gpuSnap } = useQuery<{ gpus: GPU[] }>("/api/gpu", 5000);
  const allInstances = engine?.instances || [];
  const readyInstances = readyInstancesOf(engine, false);
  const [apiModelAlias, setApiModelAlias] = useState<string>("");
  const activeApiInstance =
    readyInstances.find((i) => i.profile?.served_model_name === apiModelAlias) ||
    readyInstances[0];
  const gpuIndexMap = new Map((gpuSnap?.gpus || []).map((g) => [g.uuid, g.index]));
  const formatGpuTag = (uuids?: string[]) => {
    if (!uuids?.length) return "";
    const nums = uuids
      .map((u) => gpuIndexMap.get(u))
      .filter((n): n is number => n != null)
      .sort((a, b) => a - b);
    return nums.length ? `GPU ${nums.join(",")}` : `${uuids.length} GPU`;
  };
  const { data: jobs } = useQuery<{ items: Job[] }>("/api/jobs", 10000);
  const [showPastFailures, setShowPastFailures] = useState(false);
  const [showLaunchHistory, setShowLaunchHistory] = useState(false);
  const latestSuccess = new Map<string, number>();
  for (const job of jobs?.items || []) {
    if (routineJobs.has(job.kind) && job.state === "completed" && job.updated_at) {
      latestSuccess.set(job.kind, Math.max(latestSuccess.get(job.kind) || 0, job.updated_at));
    }
  }
  const pastFailures = (jobs?.items || []).filter(job =>
    job.state === "failed" && job.updated_at != null && job.updated_at < (latestSuccess.get(job.kind) || 0));
  const visibleJobs = (jobs?.items || []).filter(job =>
    !(routineJobs.has(job.kind) && job.state === "completed") &&
    (showPastFailures || !pastFailures.includes(job)));
  const activeJobCount = (jobs?.items || []).filter(
    (j) => !["completed", "failed", "cancelled"].includes(j.state),
  ).length;
  useQuery<{ items: Job[] }>(activeJobCount > 0 ? "/api/jobs" : null, 2000);
  const { data: keys } = useQuery<{
    items: { id: string; name: string; prefix: string; created: number }[];
  }>("/api/keys");
  const [days, setDays] = useBrowserState("onecat:service-days", 1);
  const [model, setModel] = useBrowserState("onecat:service-model", "");
  const [source, setSource] = useBrowserState("onecat:service-source", "");
  const [tab, setTab] = useBrowserState("onecat:service-tab", "requests");
  const activeTab = tab === "devices" ? "requests" : tab;
  const requestsPath = `/api/requests?days=${days}&model=${encodeURIComponent(model)}&source=${source}`;
  const { data: requests } = useQuery<History>(requestsPath, 8000);
  useQuery<History>((requests?.active ?? 0) > 0 ? requestsPath : null, 2000);
  const scopedRequests =
    requests?.scope?.days === days &&
    requests?.scope?.model === model &&
    requests?.scope?.source === source
      ? requests
      : undefined;
  const [newKey, setNewKey] = useState(false),
    [keyName, setKeyName] = useState(""),
    [secret, setSecret] = useState(""),
    [logName, setLogName] = useState<string | null>(null),
    [clientTab, setClientTab] = useState<"claude" | "dsh" | "cursor" | "python" | "curl">("claude"),
    [benchBusy, setBenchBusy] = useState(false),
    [benchError, setBenchError] = useState(""),
    [benchResult, setBenchResult] = useState<{
      ttftMs: number;
      tps: number;
      tokens: number;
      totalS: number;
      preview: string;
    } | null>(null);
  const log = useQuery<{ text: string }>(
    logName ? (logName.startsWith("/api/") ? logName : "/api/logs/" + logName) : null,
    2000,
  );
  const currentEndpoint = window.location.origin + "/v1";
  const lanEndpoints = engine?.lan_api_urls || [];
  const endpoint = lanEndpoints[0] || currentEndpoint;
  const isRemoteOrigin =
    typeof window !== "undefined" &&
    !["127.0.0.1", "localhost", "::1"].includes(window.location.hostname) &&
    currentEndpoint !== endpoint;
  const publicEndpoint = isRemoteOrigin ? currentEndpoint : endpoint;

  const isReady = !error && engine?.state === "ready";
  const isLoading = !error && engine?.state === "loading";
  const { data: v2Telemetry, refresh: refreshV2Telemetry } = useQuery<{
    available: boolean;
    status?: {
      runtime?: string;
      engine_version?: string;
      sleeping?: boolean;
      ready_secs?: number;
      model?: {
        kv_cache_dtype?: string;
        dcp_size?: number;
        speculative?: {
          method?: string;
          num_speculative_tokens?: number;
          dynamic?: boolean;
          draft_accept_rate?: number | null;
          avg_accept_len?: number;
        } | null;
      };
      kv?: {
        capacity_tokens?: number;
        utilization?: number;
        effective_max_context?: number;
        configured_max_concurrency?: number;
        prefix_gdn_slots?: number;
        hicache_l2_blocks?: number;
        hicache_l2_bytes?: number;
      };
      prefix_cache?: {
        hit_rate?: number;
        l2_state?: {
          capacity?: number;
          resident?: number;
          demotes?: number;
          zero_copy_demotes?: number;
          promotes?: number;
          hits?: number;
          evictions?: number;
        } | null;
      };
      sm_version?: string;
      startup?: {
        total_ready_s?: number;
        ple_warmup_pending?: boolean;
        ple_warmup_progress_pct?: number;
      };
    } | null;
  }>(isReady ? "/api/inference/onecat-status" : null, 3000);
  const v2Status =
    v2Telemetry?.available && v2Telemetry.status?.runtime === "1cat-vllm-v2"
      ? v2Telemetry.status
      : null;
  const v2Sleeping = Boolean(v2Status?.sleeping);
  const statusKind = error
    ? "error"
    : isReady
      ? "ready"
      : isLoading
        ? "loading"
        : "idle";
  const statusText = error
    ? t("连接中断", "Disconnected")
    : isReady
      ? t("服务运行中", "Running")
      : jobLabel(engine?.state || "", t) || t("未启动", "Idle");
  const publisher = modelPublisher(engine?.model?.repo_id || engine?.profile?.catalog_id);
  const accelText = accelerationLabel(engine?.profile);
  const ctxText = formatContextLen(engine?.profile?.max_model_len);

  const creativeKind =
    creativeState === "ready"
      ? "ready"
      : creativeState === "loading" || creativeState === "stopping"
        ? "loading"
        : "idle";
  const creativePct = creativeService?.instance?.phase_progress?.percent;
  const creativeStatusText =
    creativeState === "ready"
      ? creativeIsVideo
        ? t("视频服务运行中", "Video service running")
        : t("生图服务运行中", "Image service running")
      : creativeState === "loading"
        ? `${creativeIsVideo ? t("视频加载中", "Loading video model") : t("生图加载中", "Loading image model")}${typeof creativePct === "number" ? ` ${Math.round(creativePct)}%` : ""}`
        : t("正在卸载", "Unloading");
  const creativeGpuTag = formatGpuTag(creativeService?.gpu_uuids);
  const creativeGpuCount = creativeService?.gpu_uuids?.length || 0;
  const creativeTitle = creativeServiceTitle(creativeService) || "MiniMax-H3";

  const creativeHeroCard = creativeActive && creativeService ? (
    <div
      className="oc-panel oc-service-hero"
      data-state={creativeKind}
      style={{ marginBottom: !isReady && !isLoading ? 14 : 0, marginTop: isReady || isLoading ? 14 : 0 }}
    >
      <div className="oc-service-hero-main">
        <div className="oc-service-hero-info">
          <div className="oc-service-status-row">
            <span className="oc-service-pill" data-state={creativeKind}>
              <span className="oc-service-dot" aria-hidden="true" />
              {creativeStatusText}
            </span>
            <span className="oc-service-publisher">MiniMax</span>
            <span className="oc-spec-chip">
              <ImageIcon size={12} aria-hidden="true" />
              {creativeIsVideo ? t("视频生成 · Ref2VA", "Video generation · Ref2VA") : t("图像生成", "Image generation")}
            </span>
          </div>
          <h2 className="oc-service-title">{creativeTitle}</h2>
          <div className="oc-service-specs">
            {creativeGpuTag && (
              <span className="oc-spec-chip">
                <Cpu size={12} aria-hidden="true" />
                {creativeGpuTag}
              </span>
            )}
            <span className="oc-spec-chip oc-spec-chip-accent">
              <Zap size={12} aria-hidden="true" />
              {creativeGpuCount === 4
                ? creativeService.low_vram
                  ? t("4卡低显存", "4×V100 Low-VRAM")
                  : t("4卡全速", "4×V100 Full")
                : creativeGpuCount === 2
                  ? t("2卡紧凑", "2×V100 Compact")
                  : `${creativeGpuCount} GPU`}
            </span>
            <span className="oc-spec-chip">
              {creativeService.checkpoint === "h3-video-int8"
                ? t("INT8 剪枝 · Turbo 8 步 · Sol-VAE", "Pruned INT8 · Turbo 8-step · Sol-VAE")
                : creativeService.checkpoint === "h3-image-nvfp4"
                  ? "NVFP4"
                  : "ConvRot INT8"}
            </span>
            {creativeService.low_vram && (
              <span className="oc-spec-chip">{t("低显存模式", "Low VRAM")}</span>
            )}
            {creativeState === "loading" && creativeService.instance.detail && (
              <span className="oc-muted" style={{ fontSize: 12 }}>
                {creativeService.instance.detail}
              </span>
            )}
          </div>
        </div>
        <div className="oc-service-hero-actions">
          <Button asChild>
            <Link to="/creative">
              <ImageIcon size={15} />
              {t("打开创作工作台", "Open creative")}
            </Link>
          </Button>
          <Button
            variant="outline"
            onClick={() => setLogName(`/api/creative/services/${creativeService.id}/log`)}
          >
            <FileText size={14} />
            {t("日志", "Logs")}
          </Button>
          <Action
            variant="outline"
            run={async () => {
              await mutation("/api/creative/native/unload", {});
              refreshCreative();
              refreshData();
            }}
          >
            <Square size={14} />
            {t("停止模型", "Stop model")}
          </Action>
        </div>
      </div>
    </div>
  ) : null;

  return (
    <Page title={t("服务", "Service")}>
      <ErrorNotice error={error} />
      {!isReady && !isLoading && creativeHeroCard}
      <div className="oc-panel oc-service-hero" data-state={statusKind}>
        <div className="oc-service-hero-main">
          <div className="oc-service-hero-info">
            <div className="oc-service-status-row">
              <span className="oc-service-pill" data-state={statusKind}>
                <span className="oc-service-dot" aria-hidden="true" />
                {statusText}
              </span>
              {publisher && (
                <span className="oc-service-publisher">{publisher}</span>
              )}
              {isReady && (requests?.active ?? 0) > 0 && (
                <span className="oc-service-inflight">
                  <Activity size={12} aria-hidden="true" />
                  {t(`${requests?.active} 个并发请求`, `${requests?.active} in flight`)}
                </span>
              )}
            </div>
            <h2 className="oc-service-title">
              {engine?.profile
                ? modelLabel(engine.profile)
                : t("没有活动模型", "No active model")}
            </h2>
            <div className="oc-service-specs">
              {engine?.profile ? (
                <>
                  <span className="oc-spec-chip">
                    <Server size={12} aria-hidden="true" />
                    <code>{engine.profile.served_model_name}</code>
                  </span>
                  <span className="oc-spec-chip">
                    <Cpu size={12} aria-hidden="true" />
                    TP{engine.profile.tensor_parallel_size}
                  </span>
                  {ctxText && (
                    <span className="oc-spec-chip">
                      {t(`${ctxText} 上下文`, `${ctxText} context`)}
                    </span>
                  )}
                  {accelText && (
                    <span className="oc-spec-chip oc-spec-chip-accent">
                      <Zap size={12} aria-hidden="true" />
                      {accelText}
                    </span>
                  )}
                  {engine.profile.enable_prefix_caching && (
                    <span className="oc-spec-chip">
                      <Sparkles size={12} aria-hidden="true" />
                      {t("前缀缓存", "Prefix cache")}
                    </span>
                  )}
                  {isReady && engine.acceleration && (
                    <span className="oc-spec-chip">
                      <CheckCircle2 size={12} aria-hidden="true" />
                      {t("加速路径", "Accel")} {engine.acceleration.enabled}/{engine.acceleration.total}
                    </span>
                  )}
                  {v2Status && (
                    <>
                      <span className="oc-spec-chip oc-spec-chip-accent">
                        V2 {v2Status.engine_version || "2.0"}
                      </span>
                      {v2Status.kv?.capacity_tokens ? (
                        <span className="oc-spec-chip">
                          KV {formatContextLen(v2Status.kv.capacity_tokens)}
                          {v2Status.model?.kv_cache_dtype
                            ? ` · ${v2Status.model.kv_cache_dtype.toUpperCase()}`
                            : ""}
                          {typeof v2Status.kv.utilization === "number"
                            ? ` (${Math.round(v2Status.kv.utilization * 100)}%)`
                            : ""}
                        </span>
                      ) : null}
                      {v2Status.kv?.configured_max_concurrency ? (
                        <span className="oc-spec-chip">
                          {t(`并发 ${v2Status.kv.configured_max_concurrency}`, `C${v2Status.kv.configured_max_concurrency}`)}
                          {v2Status.kv.prefix_gdn_slots
                            ? ` · GDN ${v2Status.kv.prefix_gdn_slots}`
                            : ""}
                        </span>
                      ) : null}
                      {((v2Status.kv?.hicache_l2_bytes ?? 0) > 0 ||
                        (v2Status.kv?.hicache_l2_blocks ?? 0) > 0) && (
                        <span className="oc-spec-chip">
                          Host KV{" "}
                          {v2Status.kv?.hicache_l2_bytes
                            ? `${(v2Status.kv.hicache_l2_bytes / 1024 ** 3).toFixed(1)} GiB`
                            : `${v2Status.kv?.hicache_l2_blocks} blk`}
                        </span>
                      )}
                      {v2Status.prefix_cache?.l2_state &&
                        (v2Status.prefix_cache.l2_state.capacity ?? 0) > 0 && (
                          <span className="oc-spec-chip">
                            {t("L2 状态", "L2 State")}{" "}
                            {v2Status.prefix_cache.l2_state.resident ?? 0}/
                            {v2Status.prefix_cache.l2_state.capacity}
                            {(v2Status.prefix_cache.l2_state.hits ?? 0) > 0
                              ? ` · ${t("命中", "hits")} ${v2Status.prefix_cache.l2_state.hits}`
                              : ""}
                          </span>
                        )}
                      {typeof v2Status.prefix_cache?.hit_rate === "number" &&
                        v2Status.prefix_cache.hit_rate > 0 && (
                          <span className="oc-spec-chip">
                            {t("前缀命中", "Prefix hit")}{" "}
                            {(v2Status.prefix_cache.hit_rate * 100).toFixed(0)}%
                          </span>
                        )}
                      {typeof v2Status.model?.speculative?.draft_accept_rate === "number" && (
                        <span className="oc-spec-chip">
                          {t("草稿接受率", "Accept")}{" "}
                          {(v2Status.model.speculative.draft_accept_rate * 100).toFixed(1)}%
                        </span>
                      )}
                      {v2Status.startup?.ple_warmup_pending && (
                        <span className="oc-spec-chip">
                          {t("PLE 预热", "PLE warm-up")}{" "}
                          {Math.round(v2Status.startup.ple_warmup_progress_pct || 0)}%
                        </span>
                      )}
                      {v2Sleeping && (
                        <span className="oc-spec-chip">
                          <Moon size={12} aria-hidden="true" />
                          {t("显存休眠中", "Sleeping")}
                        </span>
                      )}
                    </>
                  )}
                </>
              ) : (
                <span className="oc-muted">
                  {t("前往模型库选择一个模型并启动服务。", "Select and start a model from the library.")}
                </span>
              )}
            </div>
          </div>
          <div className="oc-service-hero-actions">
            {isReady && (
              <Button asChild>
                <Link to="/chat">
                  <MessageSquare size={15} />
                  {t("开始聊天", "Open chat")}
                </Link>
              </Button>
            )}
            {engine?.actions?.retry && engine.profile_id && (
              <Action
                run={() =>
                  runWithVramCheck(
                    () => mutation("/api/inference/load", { profile_id: engine.profile_id }),
                    { gpuUuids: engine.profile?.gpu_uuids },
                  )
                }
              >
                {engine.state === "stopped" && !engine.error ? <Play size={15} /> : <RotateCcw size={15} />}
                {engine.state === "stopped" && !engine.error
                  ? t("启动模型", "Start model")
                  : t("重试启动", "Retry startup")}
              </Action>
            )}
            {isReady && (
              <Button
                variant="outline"
                onClick={() => {
                  void copyText(publicEndpoint);
                }}
              >
                <Copy size={14} />
                {t("复制 API", "Copy API")}
              </Button>
            )}
            {isReady && (
              <Button variant="outline" asChild>
                <Link to="/models">
                  <Plus size={14} />
                  {t("双开模型", "Dual-run")}
                </Link>
              </Button>
            )}
            {isReady && v2Status && (
              <Action
                variant="outline"
                run={async () => {
                  await mutation(
                    v2Sleeping ? "/api/inference/wake" : "/api/inference/sleep",
                    v2Sleeping ? {} : { level: 1 },
                  );
                  refreshV2Telemetry();
                }}
              >
                {v2Sleeping ? <Sun size={14} /> : <Moon size={14} />}
                {v2Sleeping ? t("唤醒显存", "Wake GPU") : t("显存休眠", "Sleep GPU")}
              </Action>
            )}
            <Button variant="outline" onClick={() => setLogName(engine?.log_name || "engine")}>
              <FileText size={14} />
              {t("日志", "Logs")}
            </Button>
            {engine?.actions?.force_stop ? (
              <Action
                variant="outline"
                run={() =>
                  mutation("/api/inference/unload", {
                    force: true,
                    ...(allInstances.length > 1 ? { stop_all: true } : {}),
                  })
                }
              >
                <Square size={14} />
                {allInstances.length > 1
                  ? t("强制停止全部", "Force stop all")
                  : t("强制停止", "Force stop")}
              </Action>
            ) : engine?.actions?.stop || allInstances.length > 0 ? (
              <Action
                variant="outline"
                run={() =>
                  mutation("/api/inference/unload", {
                    ...(allInstances.length > 1 ? { stop_all: true } : {}),
                  })
                }
              >
                <Square size={14} />
                {allInstances.length > 1
                  ? t("停止全部", "Stop all")
                  : t("停止模型", "Stop model")}
              </Action>
            ) : null}
          </div>
        </div>

        {engine?.maintenance && (
          <p className="oc-status-warn oc-spaced">
            {engine.maintenance.kind === "stop_model"
              ? t(
                  "正在等待当前请求结束后停止模型（新请求已暂停）。如需立即释放，可点击「强制停止」。",
                  "Waiting for in-flight requests to finish before stopping (new requests are paused). Click Force stop to stop immediately.",
                )
              : t(
                  "维护中，新请求已暂停。",
                  "Maintenance in progress. New requests are paused.",
                )}
          </p>
        )}
        {engine?.error && (
          <div className="oc-service-failure" role="status">
            <p>
              {/insufficient disk space/i.test(engine.error)
                ? t(
                    "模型预打包缓存所在磁盘空间不足。请前往「设置 → 模型与缓存存储盘」切换到大容量本地磁盘，或清理旧缓存后重试。",
                    "Insufficient disk space in the pack cache directory. Switch to a larger local disk in Settings → Storage or clear old packs, then retry.",
                  )
                : engine.crashed_at
                ? engine.crash_kind === "oom"
                  ? t(
                      "推理引擎运行中因显存耗尽（OOM）异常退出。请降低显存利用率或迁走同卡进程后重试。",
                      "The inference engine crashed due to GPU OOM. Lower GPU memory utilization or stop competing GPU processes before retrying.",
                    )
                  : t(
                      "推理引擎运行中异常退出。请查看下方根因诊断后重试，或在设置中开启「异常自动重启」。",
                      "The inference engine exited unexpectedly. Review the root-cause diagnosis below before retrying, or enable auto-restart in Settings.",
                    )
                : t(
                    "模型启动失败。查看加载日志后重试，或在模型库调整预设。",
                    "The model failed to start. Check the startup log before retrying, or adjust the profile in the model library.",
                  )}
            </p>
            {/insufficient disk space/i.test(engine.error) && (
              <div className="oc-actions" style={{ marginTop: 8 }}>
                <Button variant="outline" size="sm" asChild>
                  <Link to="/settings" hash="settings-data">
                    {t("前往设置切换存储盘", "Switch storage disk in Settings")}
                  </Link>
                </Button>
              </div>
            )}
            <details open={Boolean(engine.crashed_at) || /insufficient disk space/i.test(engine.error)}>
              <summary>{t("错误与诊断详情", "Error & diagnostic details")}</summary>
              <pre className="oc-log">{engine.error}</pre>
            </details>
          </div>
        )}
        <ErrorNotice error={engine?.hardware_recovery?.error} />

        {(isLoading || Boolean(engine?.loading_instance)) && (
          <div className="oc-service-launch-tray">
            <LaunchProgress />
          </div>
        )}

        {isReady && (
          <div className="oc-service-hero-footer">
            <button
              type="button"
              className="oc-launch-drawer-trigger"
              aria-expanded={showLaunchHistory}
              onClick={() => setShowLaunchHistory((v) => !v)}
            >
              <span className="oc-launch-drawer-left">
                <CheckCircle2 size={14} aria-hidden="true" />
                <span>{t("本次启动阶段与硬件加速明细", "Startup stages & acceleration details")}</span>
                {engine.acceleration?.compile_cache && (
                  <span className="oc-launch-drawer-tag">
                    {engine.acceleration.compile_cache.reason === "native_aot_sm70_binary" || v2Status
                      ? (() => {
                          const rawSm = String(v2Status?.sm_version || "").trim().toUpperCase();
                          const smTag = rawSm
                            ? rawSm.startsWith("SM")
                              ? rawSm
                              : `SM${rawSm.replace(/[^0-9]/g, "")}`
                            : "SM70";
                          return t(
                            `AOT ${smTag} 原生算子已就绪`,
                            `AOT ${smTag} native kernels ready`,
                          );
                        })()
                      : engine.acceleration.compile_cache.enabled
                        ? t("编译缓存已启用", "Compile cache on")
                        : t("编译缓存未启用", "Compile cache off")}
                  </span>
                )}
              </span>
              <ChevronDown
                size={15}
                className={showLaunchHistory ? "oc-chevron-open" : undefined}
                aria-hidden="true"
              />
            </button>
            <AnimatePresence initial={false}>
              {showLaunchHistory && (
                <motion.div
                  initial={{ height: 0, opacity: 0 }}
                  animate={{ height: "auto", opacity: 1 }}
                  exit={{ height: 0, opacity: 0 }}
                  transition={SPRING.fluid}
                  style={{ overflow: "hidden" }}
                >
                  <div className="oc-service-launch-tray">
                    <LaunchProgress />
                    {engine.acceleration && Object.entries(engine.acceleration.paths).some(([, row]) => !row.enabled) && (
                      <div className="oc-accel-notes">
                        {Object.entries(engine.acceleration.paths)
                          .filter(([, row]) => !row.enabled)
                          .map(([name, row]) => (
                            <p className="oc-status-warn" key={name}>
                              {name}: {row.reason}
                            </p>
                          ))}
                      </div>
                    )}
                  </div>
                </motion.div>
              )}
            </AnimatePresence>
          </div>
        )}
      </div>

      {(isReady || isLoading) && creativeHeroCard}

      {allInstances.length >= 2 && (
        <div className="oc-panel" style={{ marginTop: 14 }}>
          <div className="oc-row" style={{ marginBottom: 10 }}>
            <div>
              <h2 style={{ margin: 0 }}>
                {t(`并行运行实例（${allInstances.length}）`, `Running instances (${allInstances.length})`)}
              </h2>
              <p className="oc-muted" style={{ margin: "4px 0 0", fontSize: 13 }}>
                {t(
                  "同一 OpenAI 接口根据请求中的 model 字段自动路由到对应实例，互不干扰。",
                  "A single OpenAI endpoint routes requests automatically by the model field.",
                )}
              </p>
            </div>
            <Button size="sm" variant="outline" asChild>
              <Link to="/models">
                <Plus size={14} />
                {t("启动更多模型", "Launch another")}
              </Link>
            </Button>
          </div>
          <div style={{ display: "grid", gap: 10 }}>
            {allInstances.map((inst) => {
              const alias = inst.profile?.served_model_name || "";
              const gpuTag = formatGpuTag(inst.profile?.gpu_uuids);
              const instReady = inst.state === "ready";
              const instLoading = inst.state === "loading";
              const instKind = instReady ? "ready" : instLoading ? "loading" : "idle";
              return (
                <div
                  key={inst.instance_id}
                  className="oc-list-row"
                  style={{
                    padding: "12px 14px",
                    borderRadius: 12,
                    border: "1px solid var(--border)",
                    alignItems: "center",
                    gap: 12,
                  }}
                >
                  <div style={{ minWidth: 0, flex: 1 }}>
                    <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                      <span className="oc-service-pill" data-state={instKind}>
                        <span className="oc-service-dot" aria-hidden="true" />
                        {instReady
                          ? t("运行中", "Running")
                          : jobLabel(inst.phase || inst.state, t)}
                      </span>
                      <strong>{inst.profile ? modelLabel(inst.model?.name || inst.profile) : alias}</strong>
                    </div>
                    <div className="oc-service-specs" style={{ marginTop: 6 }}>
                      {alias && (
                        <span className="oc-spec-chip">
                          <Server size={12} aria-hidden="true" />
                          <code>{alias}</code>
                        </span>
                      )}
                      {gpuTag && (
                        <span className="oc-spec-chip">
                          <Cpu size={12} aria-hidden="true" />
                          {gpuTag} · TP{inst.profile?.tensor_parallel_size || 1}
                        </span>
                      )}
                      {inst.profile?.max_model_len && (
                        <span className="oc-spec-chip">
                          {formatContextLen(inst.profile.max_model_len)}
                        </span>
                      )}
                      {accelerationLabel(inst.profile) && (
                        <span className="oc-spec-chip oc-spec-chip-accent">
                          <Zap size={12} aria-hidden="true" />
                          {accelerationLabel(inst.profile)}
                        </span>
                      )}
                    </div>
                  </div>
                  <div className="oc-actions" style={{ flexShrink: 0 }}>
                    {instReady && alias && (
                      <Button size="sm" variant="outline" asChild onClick={() => setSelectedModelAlias(alias)}>
                        <Link to="/chat">
                          <MessageSquare size={13} />
                          {t("对话", "Chat")}
                        </Link>
                      </Button>
                    )}
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() => setLogName(inst.log_name || "engine")}
                    >
                      <FileText size={13} />
                      {t("日志", "Log")}
                    </Button>
                    {inst.actions?.cancel && inst.job_id ? (
                      <Action
                        size="sm"
                        variant="outline"
                        run={() => mutation(`/api/jobs/${inst.job_id}/cancel`, {})}
                      >
                        <X size={13} />
                        {t("取消", "Cancel")}
                      </Action>
                    ) : inst.actions?.force_stop ? (
                      <Action
                        size="sm"
                        variant="outline"
                        run={() =>
                          mutation("/api/inference/unload", {
                            instance_id: inst.instance_id,
                            force: true,
                          })
                        }
                      >
                        <Square size={13} />
                        {t("强停", "Force stop")}
                      </Action>
                    ) : (
                      <Action
                        size="sm"
                        variant="outline"
                        disabled={!inst.actions?.stop}
                        run={() =>
                          mutation("/api/inference/unload", {
                            instance_id: inst.instance_id,
                          })
                        }
                      >
                        <Square size={13} />
                        {t("停止", "Stop")}
                      </Action>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      )}

      <div className="oc-service-nav">
        <Segments role="tablist" aria-label={t("服务视图", "Service views")}>
          {([
            ["requests", t("请求统计", "Requests")],
            ["api", t("API 接入", "API")],
            ["tasks", t("后台任务", "Tasks")],
          ] as const).map(([id, label]) => (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={activeTab === id}
              aria-checked={activeTab === id}
              onClick={() => setTab(id)}
            >
              {label}
              {id === "tasks" && activeJobCount > 0 && (
                <span className="oc-tab-badge">{activeJobCount}</span>
              )}
            </button>
          ))}
        </Segments>
      </div>

      {activeTab === "requests" && (
        <div className="oc-service-stack">
          <TokenUsage
            days={days}
            onDaysChange={setDays}
            model={model}
            onModelChange={setModel}
            source={source}
            onSourceChange={setSource}
            requests={scopedRequests}
          />
          <RequestHistory data={scopedRequests} days={days} />
        </div>
      )}

      {activeTab === "api" && (
        <div className="oc-service-stack">
          <div className="oc-panel">
            <div className="oc-row">
              <h2>{lanEndpoints.length ? t("局域网接入地址", "LAN API endpoint") : t("接入地址", "API endpoint")}</h2>
              <Button variant="ghost" onClick={() => copyText(endpoint)}>
                <Copy />
                {t("复制", "Copy")}
              </Button>
            </div>
            <code className="oc-endpoint">{endpoint}</code>
            {!lanEndpoints.length && engine && (
              <p className="oc-muted oc-spaced">
                {engine.listen_host === "127.0.0.1" || engine.listen_host === "::1"
                  ? t("当前启动参数仅允许本机访问。", "The service is bound to loopback.")
                  : t("当前监听地址没有可列出的局域网 IPv4 地址。", "No LAN IPv4 endpoint is available for this listener.")}
              </p>
            )}
            {lanEndpoints.slice(1).map((url) => (
              <code className="oc-endpoint" key={url}>{url}</code>
            ))}
            {endpoint !== currentEndpoint && (
              <p className="oc-muted oc-spaced">
                {t("当前页面地址：", "Current page address: ")}
                <code>{currentEndpoint}</code>
              </p>
            )}
            <div className="oc-api-connect">
              <div className="oc-row oc-spaced">
                <h3><Terminal size={15} aria-hidden="true" /> {t("一键接入客户端", "Quick-connect snippets")}</h3>
                <Segments role="radiogroup" aria-label={t("客户端类型", "Client snippet")}>
                  {([
                    ["claude", "Claude Code"],
                    ["dsh", "dsh"],
                    ["cursor", "Cursor"],
                    ["python", "Python"],
                    ["curl", "cURL"],
                  ] as const).map(([id, label]) => (
                    <button
                      key={id}
                      type="button"
                      role="radio"
                      aria-checked={clientTab === id}
                      onClick={() => setClientTab(id)}
                    >
                      {label}
                    </button>
                  ))}
                </Segments>
              </div>
              {readyInstances.length >= 2 && (
                <div className="oc-row oc-spaced" style={{ gap: 8 }}>
                  <span className="oc-muted" style={{ fontSize: 13 }}>
                    {t("目标模型（按 model 自动路由）：", "Target model (routed by model field):")}
                  </span>
                  <select
                    value={activeApiInstance?.profile?.served_model_name || ""}
                    onChange={(e) => setApiModelAlias(e.target.value)}
                    style={{ maxWidth: 260 }}
                  >
                    {readyInstances.map((inst) => (
                      <option key={inst.instance_id} value={inst.profile?.served_model_name || ""}>
                        {inst.profile?.served_model_name}
                      </option>
                    ))}
                  </select>
                </div>
              )}
              {(() => {
                const served =
                  activeApiInstance?.profile?.served_model_name ||
                  engine?.profile?.served_model_name ||
                  "YOUR_MODEL";
                const isRemoteOrigin =
                  typeof window !== "undefined" &&
                  !["127.0.0.1", "localhost", "::1"].includes(window.location.hostname) &&
                  currentEndpoint !== endpoint;
                const activeUrl = isRemoteOrigin ? currentEndpoint : endpoint;
                const activeOrigin = activeUrl.replace(/\/v1\/?$/, "");
                const apiKeyVal = secret || "<YOUR_API_KEY>";
                const keyNote = secret
                  ? ""
                  : t(
                      "# 请在下方「创建密钥」获取完整 API Key 后替换 <YOUR_API_KEY>\n",
                      "# Create an API key below and replace <YOUR_API_KEY>\n",
                    );
                const snippets = {
                  claude: `${keyNote}export ANTHROPIC_BASE_URL="${activeOrigin}"\nexport ANTHROPIC_AUTH_TOKEN="${apiKeyVal}"\nexport ANTHROPIC_MODEL="${served}"\nexport ANTHROPIC_DEFAULT_SONNET_MODEL="${served}"\nexport ANTHROPIC_DEFAULT_HAIKU_MODEL="${served}"\nclaude`,
                  dsh: `${keyNote}# ~/.dsh/profiles/headless/cordis.patch.yml\n- id: llm-pi-ai\n  name: '@deepseek-ai/dsh-llm-pi-ai'\n  config:\n    providers:\n      onecat-studio:\n        displayName: 1Cat Studio\n        apiKeyEnv: ONECAT_API_KEY\n        api: openai-completions\n        baseURL: ${activeUrl}\n        models:\n          - id: ${served}\n            name: ${served}\n            input: [text, image]\n# export ONECAT_API_KEY="${apiKeyVal}"`,
                  cursor: `// Cursor Settings -> Models -> OpenAI API Key\n// Override OpenAI Base URL: ${activeUrl}\n// Model Name: ${served}\n// API Key: ${apiKeyVal}`,
                  python: `${keyNote}from openai import OpenAI\n\nclient = OpenAI(base_url="${activeUrl}", api_key="${apiKeyVal}")\nresp = client.chat.completions.create(\n    model="${served}",\n    messages=[{"role": "user", "content": "Hello!"}],\n    stream=True,\n)\nfor chunk in resp:\n    print(chunk.choices[0].delta.content or "", end="", flush=True)`,
                  curl: `${keyNote}curl ${activeUrl}/chat/completions \\\n  -H 'Authorization: Bearer ${apiKeyVal}' \\\n  -H 'Content-Type: application/json' \\\n  -d '${JSON.stringify({ model: served, messages: [{ role: "user", content: "Hello" }], stream: true })}'`,
                };
                const code = snippets[clientTab];
                return (
                  <div className="oc-api-snippet-box">
                    <pre className="oc-log">{code}</pre>
                    <Button
                      variant="outline"
                      size="sm"
                      className="oc-api-copy-btn"
                      onClick={() => {
                        void copyText(code);
                      }}
                    >
                      <Copy size={13} />
                      {t("复制配置", "Copy snippet")}
                    </Button>
                  </div>
                );
              })()}
            </div>
          </div>

          <div className="oc-panel">
            <div className="oc-row">
              <div>
                <h2><Gauge size={17} style={{ display: "inline", verticalAlign: "-3px", marginRight: 6 }} />{t("在线连通性与实时测速", "Live endpoint benchmark")}</h2>
                <p className="oc-muted">
                  {t(
                    "向当前运行中的模型发送一次轻量流式请求（64 tokens），实测首字延迟与解码吞吐。",
                    "Send a lightweight 64-token streaming probe to verify latency and decode speed.",
                  )}
                </p>
              </div>
              <Button
                disabled={benchBusy || engine?.state !== "ready"}
                onClick={async () => {
                  setBenchBusy(true);
                  setBenchError("");
                  const t0 = performance.now();
                  let firstTokenAt: number | null = null;
                  let chunks = 0;
                  let textOut = "";
                  try {
                    const res = await fetch("/api/inference/generate/stream", {
                      method: "POST",
                      headers: { "Content-Type": "application/json" },
                      body: JSON.stringify({
                        model:
                          activeApiInstance?.profile?.served_model_name ||
                          engine?.profile?.served_model_name ||
                          engine?.model?.name ||
                          "default",
                        messages: [{ role: "user", content: "Count from 1 to 20 separated by commas." }],
                        max_tokens: 64,
                        temperature: 0,
                        stream: true,
                      }),
                    });
                    if (!res.ok || !res.body) {
                      throw new Error(`HTTP ${res.status}`);
                    }
                    const reader = res.body.getReader();
                    const dec = new TextDecoder();
                    let buf = "";
                    while (true) {
                      const { done, value } = await reader.read();
                      if (done) break;
                      buf += dec.decode(value, { stream: true });
                      const lines = buf.split("\n");
                      buf = lines.pop() ?? "";
                      for (const line of lines) {
                        if (!line.startsWith("data:")) continue;
                        const payload = line.slice(5).trim();
                        if (!payload || payload === "[DONE]") continue;
                        try {
                          const obj = JSON.parse(payload);
                          const delta = obj.choices?.[0]?.delta?.content || obj.choices?.[0]?.delta?.reasoning_content || "";
                          if (delta) {
                            if (firstTokenAt === null) firstTokenAt = performance.now();
                            chunks += 1;
                            textOut += delta;
                          }
                        } catch {
                          /* ignore partial SSE frame */
                        }
                      }
                    }
                    const tEnd = performance.now();
                    const ttftMs = Math.max(1, (firstTokenAt ?? tEnd) - t0);
                    const decodeS = Math.max(0.05, (tEnd - (firstTokenAt ?? t0)) / 1000);
                    const estTokens = Math.max(chunks, Math.round(textOut.length / 3.5));
                    setBenchResult({
                      ttftMs,
                      tps: estTokens / decodeS,
                      tokens: estTokens,
                      totalS: (tEnd - t0) / 1000,
                      preview: textOut.trim().slice(0, 140),
                    });
                  } catch (err) {
                    setBenchError(String((err as Error).message || err));
                  } finally {
                    setBenchBusy(false);
                  }
                }}
              >
                {benchBusy ? <LoaderCircle size={15} className="animate-spin" /> : <Play size={15} />}
                {benchBusy ? t("测速中…", "Testing…") : t("一键测速", "Run speed test")}
              </Button>
            </div>
            <ErrorNotice error={benchError} />
            {benchResult && (
              <div className="oc-bench-grid">
                <div>
                  <span>{t("首字延迟 (TTFT)", "Time to first token")}</span>
                  <strong>
                    <SpringNumber value={Math.round(benchResult.ttftMs)} suffix=" ms" />
                  </strong>
                </div>
                <div>
                  <span>{t("实测解码速率", "Measured decode")}</span>
                  <strong>
                    <SpringNumber
                      value={Number(benchResult.tps.toFixed(1))}
                      format={{ minimumFractionDigits: 1, maximumFractionDigits: 1 }}
                      suffix=" tok/s"
                    />
                  </strong>
                </div>
                <div>
                  <span>{t("总耗时", "Total latency")}</span>
                  <strong>
                    <SpringNumber
                      value={Number(benchResult.totalS.toFixed(2))}
                      format={{ minimumFractionDigits: 2, maximumFractionDigits: 2 }}
                      suffix=" s"
                    />
                  </strong>
                </div>
              </div>
            )}
          </div>
          <div className="oc-panel">
            <div className="oc-row">
              <h2>API Keys</h2>
              <Button variant="outline" onClick={() => setNewKey(true)}>
                <Plus />
                {t("创建密钥", "Create key")}
              </Button>
            </div>
            {keys?.items.length ? (
              keys.items.map((k) => (
                <div className="oc-list-row" key={k.id}>
                  <div>
                    <strong>{k.name}</strong>
                    <p className="oc-muted">
                      {k.prefix}… · {t("推理权限", "Inference access")}
                    </p>
                  </div>
                  <Action
                    variant="ghost"
                    run={() =>
                      mutation("/api/keys/" + k.id, undefined, "DELETE")
                    }
                  >
                    <Trash2 />
                    {t("撤销", "Revoke")}
                  </Action>
                </div>
              ))
            ) : (
              <p className="oc-muted oc-spaced">
                {t(
                  "为需要调用模型的应用创建独立密钥。",
                  "Create a separate key for each application using your model.",
                )}
              </p>
            )}
          </div>
        </div>
      )}

      {activeTab === "tasks" && (
        <div className="oc-service-stack">
          {pastFailures.length > 0 && (
            <div className="oc-tasks-toolbar">
              <Button variant="outline" size="sm" aria-expanded={showPastFailures} onClick={() => setShowPastFailures(!showPastFailures)}>
                {showPastFailures ? t("收起历史失败记录", "Hide past failures") : t("查看历史失败记录", "Show past failures")} ({pastFailures.length})
              </Button>
            </div>
          )}
          {!visibleJobs.length ? (
            <Empty title={t("当前没有待处理的后台任务", "No pending background tasks")} />
          ) : (
            visibleJobs.map((j) => {
              const finished = ["completed", "failed", "cancelled"].includes(
                j.state,
              );
              return (
                <div className="oc-panel" key={j.id}>
                  <div className="oc-row">
                    <div>
                      <h2>{jobLabel(j.stage, t)}</h2>
                      <p className="oc-muted">
                        {jobLabel(j.kind, t)} · {jobLabel(j.state, t)}
                        {finished && j.updated_at && (
                          <> · <time dateTime={new Date(j.updated_at * 1000).toISOString()}>{new Date(j.updated_at * 1000).toLocaleString()}</time></>
                        )}
                        {j.cancel_requested && !finished
                          ? " · " + t("正在取消", "Cancelling")
                          : ""}
                      </p>
                    </div>
                    <div className="oc-actions">
                      <Button
                        variant="ghost"
                        onClick={() => setLogName(j.analysis_source ?? "job-" + j.id)}
                      >
                        <FileText />
                        {j.analysis_source ? t("原始日志", "Source log") : t("日志", "Log")}
                      </Button>
                      {!finished ? (
                        <Action
                          variant="outline"
                          run={() => mutation("/api/jobs/" + j.id + "/cancel")}
                        >
                          <X />
                          {t("取消", "Cancel")}
                        </Action>
                      ) : j.state !== "completed" && j.kind !== "analyze_log" ? (
                        <Action
                          variant="outline"
                          run={() => mutation("/api/jobs/" + j.id + "/retry")}
                        >
                          <RotateCcw />
                          {t("重试", "Retry")}
                        </Action>
                      ) : j.result?.download_path ? (
                        <Button variant="outline" asChild>
                          <a href={"/api/jobs/" + j.id + "/download"}>
                            <Download />
                            {t("下载运行包", "Download archive")}
                          </a>
                        </Button>
                      ) : null}
                    </div>
                  </div>
                  <div className="oc-spaced">
                    {j.expected_bytes ? (
                      <DownloadProgressBar job={j} />
                    ) : j.kind === "start_model" ? (!finished && (
                      <span className="oc-muted">
                        {t("查看上方启动阶段", "See startup stages above")}
                      </span>
                    )) : (
                      <Progress value={j.progress} />
                    )}
                  </div>
                  <ErrorNotice error={j.error} />
                </div>
              );
            })
          )}
        </div>
      )}
      <Modal
        open={newKey}
        onOpenChange={setNewKey}
        title={t("创建推理密钥", "Create inference key")}
      >
        <Field label={t("用途名称", "Application name")}>
          <Input value={keyName} onChange={(e) => setKeyName(e.target.value)} />
        </Field>
        <Action
          disabled={!keyName.trim()}
          run={async () => {
            const r = await mutation<{ key: string }>("/api/keys", {
              name: keyName,
            });
            setSecret(r.key);
            setNewKey(false);
            setKeyName("");
          }}
        >
          <KeyRound />
          {t("创建", "Create")}
        </Action>
      </Modal>
      <Modal
        open={!!secret}
        onOpenChange={(open) => {
          if (!open) setSecret("");
        }}
        title={t("保存你的密钥", "Save your API key")}
        description={t(
          "完整密钥只显示这一次。",
          "The full key is shown only once.",
        )}
      >
        <code className="oc-secret">{secret}</code>
        <Button onClick={() => copyText(secret)}>
          <Copy />
          {t("复制密钥", "Copy key")}
        </Button>
      </Modal>
      <Modal
        open={!!logName}
        onOpenChange={(open) => {
          if (!open) setLogName(null);
        }}
        title={t("运行日志", "Runtime log")}
      >
        {logName && !logName.startsWith("/api/") && (
          <RuntimeLogActions key={logName} source={logName} text={log.data?.text || ""} />
        )}
        <ErrorNotice error={log.error} />
        <pre className="oc-log">
          {log.data?.text || t("暂时没有日志。", "No log output yet.")}
        </pre>
      </Modal>
      {vramModal}
    </Page>
  );
}
