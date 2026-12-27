// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  Cpu,
  Download,
  Film,
  Image as ImageIcon,
  LoaderCircle,
  Play,
  Square,
} from "lucide-react";
import { Button, Switch } from "@/onecat/ui";
import { api, mutation, refreshData, useQuery, type Engine } from "../api";
import { ErrorNotice, Modal, bytes, useText } from "../common";
import { ModelPublisherAvatar } from "../model-card";
import { modelLabel } from "../model-label";
import { readyInstancesOf } from "../selected-model";
import "./style.css";

export type H3ImageModelInfo = {
  id: "h3-image-int8" | "h3-image-nvfp4";
  name: string;
  name_en: string;
  short_name: string;
  recipe: string;
  nvfp4: boolean;
  components: string[];
  missing_components: string[];
  downloaded: boolean;
  download_bytes: number;
  total_bytes: number;
  downloading: boolean;
  download_jobs: {
    id: string;
    component_id?: string;
    percent?: number;
    downloaded_bytes?: number;
    expected_bytes?: number;
  }[];
};

export type H3ImageGpuInfo = {
  index: number;
  uuid: string;
  name: string;
  memory_total_mib: number;
  memory_used_mib: number;
  llm_owner?: string | null;
  busy_external: boolean;
};

export type H3VideoModelInfo = {
  id: "h3-video-int8";
  kind: "video";
  name: string;
  name_en: string;
  short_name: string;
  recipe: string;
  components: string[];
  missing_components: string[];
  downloaded: boolean;
  download_bytes: number;
  total_bytes: number;
  downloading: boolean;
  reused_text_encoder?: boolean;
  download_jobs: {
    id: string;
    component_id?: string;
    percent?: number;
    downloaded_bytes?: number;
    expected_bytes?: number;
  }[];
};

export type H3ActiveServiceInfo = {
  id: string;
  name: string;
  kind?: string;
  checkpoint: string;
  runtime_id: string;
  gpu_uuids: string[];
  low_vram?: boolean;
  instance: {
    state: string;
    phase?: string;
    detail?: string;
    error?: string | null;
    phase_progress?: { done: number; total: number; percent: number } | null;
  };
};

export type H3ImageStatusResponse = {
  models: H3ImageModelInfo[];
  video_models?: H3VideoModelInfo[];
  runtimes: { id: string; name: string; version: string }[];
  video_runtimes?: { id: string; name: string; version: string }[];
  hardware_available?: boolean;
  gpus: H3ImageGpuInfo[];
  active_service: H3ActiveServiceInfo | null;
  active_video_service?: H3ActiveServiceInfo | null;
  active_native_service?: H3ActiveServiceInfo | null;
  sizes: [number, number][];
  video_sizes?: [number, number][];
  video_frames?: number[];
};

export function creativeServiceTitle(svc: H3ActiveServiceInfo | null | undefined): string {
  if (!svc) return "";
  if (svc.checkpoint === "h3-video-int8") return "MiniMax-H3-Video · INT8";
  if (svc.checkpoint === "h3-image-nvfp4") return "MiniMax-H3-Image · NVFP4";
  if (svc.checkpoint === "h3-image-int8") return "MiniMax-H3-Image · INT8";
  return svc.name || "MiniMax-H3";
}

export function isVideoCreativeService(svc: H3ActiveServiceInfo | null | undefined): boolean {
  return Boolean(svc && (svc.checkpoint === "h3-video-int8" || svc.kind === "h3-local"));
}

type Impact = { kind: string; id: string; name: string };

export const CREATIVE_MODEL_EVENT = "onecat:creative-model-selected";

export function useH3ImageStatus(enabled = true) {
  return useQuery<H3ImageStatusResponse>(
    enabled ? "/api/creative/h3-image/status" : null,
    2500,
  );
}

/**
 * Top-left unified creative model picker matching Chat's LLM ModelPicker.
 * Lives in workspace-shell.tsx header on /creative and /canvas.
 */
export function CreativeModelPicker() {
  const t = useText();
  const { data, refresh } = useH3ImageStatus(true);
  const [open, setOpen] = useState(false);
  const { data: engine } = useQuery<Engine>("/api/inference/status", open ? 2000 : 5000);
  const runningLlms = readyInstancesOf(engine, false);
  const [stoppingLlmId, setStoppingLlmId] = useState<string | null>(null);
  const [modelId, setModelId] = useState<
    "h3-video-int8" | "h3-image-int8" | "h3-image-nvfp4"
  >("h3-video-int8");
  const [runtimeId, setRuntimeId] = useState("");
  const [gpuUuids, setGpuUuids] = useState<string[]>([]);
  const [lowVram, setLowVram] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [impacts, setImpacts] = useState<Impact[] | null>(null);

  const active =
    data?.active_native_service ||
    data?.active_video_service ||
    data?.active_service ||
    null;
  const activeState = active?.instance?.state || "stopped";
  const isSelectedVideo = modelId === "h3-video-int8";

  useEffect(() => {
    if (
      active?.checkpoint === "h3-video-int8" ||
      active?.checkpoint === "h3-image-int8" ||
      active?.checkpoint === "h3-image-nvfp4"
    ) {
      setModelId(active.checkpoint);
    }
  }, [active?.checkpoint]);

  const availableRuntimes = isSelectedVideo
    ? data?.video_runtimes || []
    : data?.runtimes || [];

  const gpuInitializedRef = useRef(false);
  useEffect(() => {
    if (!open) {
      gpuInitializedRef.current = false;
    }
  }, [open]);

  useEffect(() => {
    if (!data) return;
    if (
      availableRuntimes.length > 0 &&
      !availableRuntimes.some((r) => r.id === runtimeId)
    ) {
      setRuntimeId(availableRuntimes[0].id);
    }
    if (!gpuInitializedRef.current && gpuUuids.length === 0 && data.gpus.length >= 2) {
      gpuInitializedRef.current = true;
      if (active?.gpu_uuids?.length) {
        setGpuUuids(active.gpu_uuids);
        if (typeof active.low_vram === "boolean") setLowVram(active.low_vram);
      } else {
        const is32 = (g: H3ImageGpuInfo) => (g.memory_total_mib || 0) >= 31000;
        const gpus32 = data.gpus.filter(is32);
        const free32 = gpus32.filter((g) => !g.llm_owner && !g.busy_external);
        const freeAll = data.gpus.filter((g) => !g.llm_owner && !g.busy_external);
        if (free32.length >= 4) setGpuUuids(free32.slice(0, 4).map((g) => g.uuid));
        else if (free32.length >= 2) setGpuUuids(free32.slice(0, 2).map((g) => g.uuid));
        else if (freeAll.length >= 4) setGpuUuids(freeAll.slice(0, 4).map((g) => g.uuid));
        else if (gpus32.length >= 4) setGpuUuids(gpus32.slice(0, 4).map((g) => g.uuid));
        else if (gpus32.length >= 2) setGpuUuids(gpus32.slice(0, 2).map((g) => g.uuid));
        else if (data.gpus.length >= 4) setGpuUuids(data.gpus.slice(0, 4).map((g) => g.uuid));
      }
    }
  }, [data, availableRuntimes, runtimeId, gpuUuids.length, active?.gpu_uuids, active?.low_vram]);

  const videoModels = data?.video_models || [];
  const imageModels = data?.models || [];
  const chosenModel = isSelectedVideo
    ? videoModels.find((m) => m.id === modelId)
    : imageModels.find((m) => m.id === modelId);
  const gpus = data?.gpus || [];
  const is32gGpu = (g: H3ImageGpuInfo) => (g.memory_total_mib || 0) >= 31000;
  const gpus32 = gpus.filter(is32gGpu);
  const selectedGpus = gpuUuids
    .map((u) => gpus.find((g) => g.uuid === u))
    .filter((g): g is H3ImageGpuInfo => Boolean(g));
  const selectedHas16g = selectedGpus.some((g) => (g.memory_total_mib || 0) < 28000);
  const requiresLowVram = gpuUuids.length === 4 && selectedHas16g;
  const invalid2x16g = gpuUuids.length === 2 && selectedGpus.some((g) => !is32gGpu(g));
  const hasSupportedHardware = gpus32.length >= 2 || gpus.length >= 4;
  const validGpuSelection =
    (gpuUuids.length === 4 || gpuUuids.length === 2) && !invalid2x16g;
  const effectiveLowVram = gpuUuids.length === 4 ? requiresLowVram || lowVram : false;
  const chosenRuntime =
    availableRuntimes.find((r) => r.id === runtimeId)?.id ||
    availableRuntimes[0]?.id ||
    "";

  async function handleDownload(
    targetId: "h3-video-int8" | "h3-image-int8" | "h3-image-nvfp4",
  ) {
    setBusy(true);
    setError("");
    try {
      const url =
        targetId === "h3-video-int8"
          ? `/api/creative/h3-video/download/${targetId}`
          : `/api/creative/h3-image/download/${targetId}`;
      await mutation(url);
      refresh();
      refreshData();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function handleLoad(confirmSwitch = false) {
    setBusy(true);
    setError("");
    try {
      const endpoint = isSelectedVideo
        ? "/api/creative/h3-video/load"
        : "/api/creative/h3-image/load";
      const res = await fetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          model: modelId,
          runtime_id: chosenRuntime,
          gpu_uuids: gpuUuids,
          low_vram: effectiveLowVram,
          confirm_switch: confirmSwitch,
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (res.status === 401) {
        window.dispatchEvent(new CustomEvent("onecat:auth-expired"));
      }
      if (res.status === 409 && body?.detail?.code === "confirm_switch_required") {
        setImpacts(body.detail.impacts || []);
        return;
      }
      if (!res.ok) {
        const msg =
          typeof body?.detail === "string"
            ? body.detail
            : body?.detail?.message || `HTTP ${res.status}`;
        throw new Error(msg);
      }
      setImpacts(null);
      window.dispatchEvent(
        new CustomEvent(CREATIVE_MODEL_EVENT, { detail: modelId }),
      );
      setOpen(false);
      refresh();
      refreshData();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function handleUnload() {
    setBusy(true);
    setError("");
    try {
      await api("/api/creative/native/unload", { method: "POST" });
      refresh();
      refreshData();
      setOpen(false);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function handleStopLlm(instanceId: string) {
    if (stoppingLlmId) return;
    setStoppingLlmId(instanceId);
    setError("");
    try {
      await mutation("/api/inference/unload", { instance_id: instanceId });
      refresh();
      refreshData();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setStoppingLlmId(null);
    }
  }

  const activeGpuCount = active?.gpu_uuids?.length || 0;
  const pct = active?.instance?.phase_progress?.percent;
  const activeTag =
    activeState === "ready"
      ? activeGpuCount === 4
        ? active?.low_vram
          ? t("4卡低显存", "4×V100 Low-VRAM")
          : t("4卡全速", "4×V100 Full")
        : activeGpuCount === 2
          ? t("2卡紧凑", "2×V100 Compact")
          : t("生图就绪", "Ready")
      : activeState === "loading"
        ? `${t("加载中", "Loading")}${typeof pct === "number" ? ` ${Math.round(pct)}%` : ""}`
        : activeState === "stopping"
          ? t("卸载中", "Unloading")
          : t("创作模型", "Creative model");

  const displayName =
    creativeServiceTitle(active) || t("选择创作模型", "Select creative model");

  return (
    <>
      <button
        type="button"
        aria-haspopup="dialog"
        aria-expanded={open}
        className="oc-model-trigger"
        onClick={() => {
          setError("");
          setImpacts(null);
          setOpen(true);
        }}
      >
        <span className="oc-header-model-avatar" aria-hidden="true">
          <ModelPublisherAvatar repo="MiniMax/MiniMax-H3-Image" />
          <span
            className={
              "oc-status-dot" + (activeState === "ready" ? " ready" : "")
            }
          />
        </span>
        <span>{displayName}</span>
        {activeState === "loading" ? (
          <LoaderCircle size={13} className="animate-spin" aria-hidden="true" />
        ) : (
          <ChevronDown size={14} aria-hidden="true" />
        )}
      </button>
      <span className="oc-header-tag">{activeTag}</span>

      <Modal
        open={open}
        onOpenChange={(v) => {
          if (!busy) {
            setOpen(v);
            if (!v) setImpacts(null);
          }
        }}
        title={t("创作模型管理 · MiniMax-H3", "Creative Models · MiniMax-H3")}
      >
        <div className="oc-h3img-modal">
          {active && (activeState === "ready" || activeState === "loading") && (
            <div className="oc-h3img-active-banner" data-state={activeState}>
              <div className="oc-h3img-active-banner-info">
                <span className={`oc-h3img-dot oc-h3img-dot-${activeState}`} />
                <div>
                  <strong>{active.name}</strong>
                  <small>
                    {activeState === "ready"
                      ? t(
                          `常驻显存就绪 · ${activeGpuCount}×V100`,
                          `Resident in VRAM · ${activeGpuCount}×V100`,
                        )
                      : `${active.instance.detail || t("正在加载权重…", "Loading weights…")}${typeof pct === "number" ? ` (${Math.round(pct)}%)` : ""}`}
                  </small>
                </div>
              </div>
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={busy}
                onClick={() => void handleUnload()}
              >
                <Square size={12} />
                {t("卸载释放显存", "Unload")}
              </Button>
            </div>
          )}

          {runningLlms.length > 0 && (
            <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
              {runningLlms.map((inst) => {
                const alias = inst.profile?.served_model_name || "";
                const llmGpus = (inst.profile?.gpu_uuids || [])
                  .map((u) => gpus.find((g) => g.uuid === u)?.index)
                  .filter((n): n is number => n != null)
                  .sort((a, b) => a - b);
                return (
                  <div key={inst.instance_id} className="oc-h3img-active-banner" data-state="ready">
                    <div className="oc-h3img-active-banner-info">
                      <span className="oc-h3img-dot oc-h3img-dot-ready" />
                      <div>
                        <strong>{modelLabel(inst.model?.name || inst.profile || alias)}</strong>
                        <small>
                          {t("文本模型运行中", "LLM running")}
                          {llmGpus.length ? ` · GPU ${llmGpus.join(",")}` : ""}
                        </small>
                      </div>
                    </div>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      disabled={stoppingLlmId === inst.instance_id}
                      onClick={() => void handleStopLlm(inst.instance_id)}
                    >
                      {stoppingLlmId === inst.instance_id ? (
                        <LoaderCircle size={12} className="animate-spin" />
                      ) : (
                        <Square size={12} />
                      )}
                      {t("停止文本模型", "Stop LLM")}
                    </Button>
                  </div>
                );
              })}
            </div>
          )}

          <div className="oc-h3img-section">
            <span className="oc-h3img-label">
              <Film size={13} />{" "}
              {t(
                "视频生成模型（剪枝 INT8 + Turbo 8 步 + Sol-VAE + 原生立体声）",
                "Video Model (Pruned INT8 + Turbo 8-step + Sol-VAE + Audio)",
              )}
            </span>
            <div className="oc-h3img-model-cards">
              {videoModels.map((m) => {
                const selected = modelId === m.id;
                const isLoaded =
                  activeState === "ready" && active?.checkpoint === m.id;
                const dlJob = m.download_jobs?.[0];
                const dlPct =
                  dlJob && typeof dlJob.percent === "number"
                    ? ` ${Math.round(dlJob.percent)}%`
                    : "";
                return (
                  <div
                    key={m.id}
                    role="button"
                    tabIndex={0}
                    className={`oc-h3img-card ${selected ? "selected" : ""}`}
                    onClick={() => {
                      setModelId(m.id);
                      setImpacts(null);
                    }}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        setModelId(m.id);
                        setImpacts(null);
                      }
                    }}
                  >
                    <div className="oc-h3img-card-head">
                      <strong>{m.short_name}</strong>
                      {isLoaded ? (
                        <span className="oc-h3img-badge ready">
                          <CheckCircle2 size={12} /> {t("运行中", "Running")}
                        </span>
                      ) : m.downloaded ? (
                        <span className="oc-h3img-badge ok">
                          {t("已下载", "Downloaded")}
                        </span>
                      ) : m.downloading ? (
                        <span className="oc-h3img-badge dl">
                          <LoaderCircle size={12} className="animate-spin" />{" "}
                          {t("下载中", "Downloading")}
                          {dlPct}
                        </span>
                      ) : (
                        <span className="oc-h3img-badge miss">
                          {bytes(m.download_bytes)}
                        </span>
                      )}
                    </div>
                    <p>
                      {t(
                        "Ref2VA 多图参考（最多 9 图）+ 3~15 秒有声视频，支持 7 种比例与 480p/544p/768p。",
                        "Ref2VA up to 9 reference images + 3–15s audio-video across 7 aspect ratios.",
                      )}
                      {m.reused_text_encoder
                        ? t(
                            " 已自动复用 H3-Image 的 27 GB 文本编码器。",
                            " Reusing H3-Image 27 GB text encoder.",
                          )
                        : ""}
                    </p>
                    {!m.downloaded && !m.downloading && (
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        disabled={busy}
                        onClick={(e) => {
                          e.stopPropagation();
                          void handleDownload(m.id);
                        }}
                      >
                        <Download size={13} />
                        {t(
                          `从 ModelScope 下载 (${bytes(m.download_bytes)})`,
                          `Download (${bytes(m.download_bytes)})`,
                        )}
                      </Button>
                    )}
                  </div>
                );
              })}
            </div>
          </div>

          <div className="oc-h3img-section">
            <span className="oc-h3img-label">
              <ImageIcon size={13} />{" "}
              {t(
                "图片生成模型（整套切换：DiT + 文本编码器）",
                "Image Models (DiT + Text Encoder)",
              )}
            </span>
            <div className="oc-h3img-model-cards">
              {imageModels.map((m) => {
                const selected = modelId === m.id;
                const isLoaded =
                  activeState === "ready" && active?.checkpoint === m.id;
                return (
                  <div
                    key={m.id}
                    role="button"
                    tabIndex={0}
                    className={`oc-h3img-card ${selected ? "selected" : ""}`}
                    onClick={() => {
                      setModelId(m.id);
                      setImpacts(null);
                    }}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        setModelId(m.id);
                        setImpacts(null);
                      }
                    }}
                  >
                    <div className="oc-h3img-card-head">
                      <strong>{m.short_name}</strong>
                      {isLoaded ? (
                        <span className="oc-h3img-badge ready">
                          <CheckCircle2 size={12} /> {t("运行中", "Running")}
                        </span>
                      ) : m.downloaded ? (
                        <span className="oc-h3img-badge ok">
                          {t("已下载", "Downloaded")}
                        </span>
                      ) : m.downloading ? (
                        <span className="oc-h3img-badge dl">
                          <LoaderCircle size={12} className="animate-spin" />{" "}
                          {t("下载中", "Downloading")}
                        </span>
                      ) : (
                        <span className="oc-h3img-badge miss">
                          {bytes(m.download_bytes)}
                        </span>
                      )}
                    </div>
                    <p>
                      {m.nvfp4
                        ? t(
                            "NVFP4 轻量化权重（27.4 GB），显存更省，6 步极速出图。",
                            "NVFP4 lightweight (27.4 GB), lower VRAM, fast 6-step renders.",
                          )
                        : t(
                            "ConvRot INT8 推荐精度（45.9 GB），画质与中英文字细节更稳健。",
                            "ConvRot INT8 recommended (45.9 GB), strongest detail & text.",
                          )}
                    </p>
                    {!m.downloaded && !m.downloading && (
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        disabled={busy}
                        onClick={(e) => {
                          e.stopPropagation();
                          void handleDownload(m.id);
                        }}
                      >
                        <Download size={13} />
                        {t(
                          `从 ModelScope 下载 (${bytes(m.download_bytes)})`,
                          `Download (${bytes(m.download_bytes)})`,
                        )}
                      </Button>
                    )}
                  </div>
                );
              })}
            </div>
          </div>

          <div className="oc-h3img-section">
            <span className="oc-h3img-label">
              <Cpu size={13} />{" "}
              {t(
                `运行显卡（已选 ${gpuUuids.length} / ${gpus.length} 张 · ${
                  gpuUuids.length === 4
                    ? requiresLowVram
                      ? "4×16GB 低显存"
                      : effectiveLowVram
                        ? "4卡低显存"
                        : isSelectedVideo
                          ? "4卡全速"
                          : "4卡全速 ~3.6s"
                    : gpuUuids.length === 2
                      ? invalid2x16g
                        ? "2卡需 32GB 显存"
                        : isSelectedVideo
                          ? "2卡紧凑"
                          : "2卡紧凑 ~8.9s"
                      : gpus32.length >= 2
                        ? "请选择 2 张（32GB）或 4 张"
                        : "请选择 4 张（16GB 低显存）"
                }）`,
                `GPUs (${gpuUuids.length}/${gpus.length} selected)`,
              )}
            </span>
            <div className="oc-h3img-gpu-presets">
              {gpus32.length >= 2 && (
                <button
                  type="button"
                  className={
                    gpuUuids.length === 2 &&
                    gpuUuids.includes(gpus32[0].uuid) &&
                    gpuUuids.includes(gpus32[1].uuid)
                      ? "active"
                      : ""
                  }
                  onClick={() => {
                    setGpuUuids([gpus32[0].uuid, gpus32[1].uuid]);
                    setImpacts(null);
                  }}
                >
                  {t("前 2 卡（32GB 紧凑）", "First 2 GPUs (32GB Compact)")}
                </button>
              )}
              {gpus32.length >= 4 && (
                <button
                  type="button"
                  className={
                    gpuUuids.length === 2 &&
                    gpuUuids.includes(gpus32[2].uuid) &&
                    gpuUuids.includes(gpus32[3].uuid)
                      ? "active"
                      : ""
                  }
                  onClick={() => {
                    setGpuUuids([gpus32[2].uuid, gpus32[3].uuid]);
                    setImpacts(null);
                  }}
                >
                  {t("后 2 卡（可与 LLM 双开）", "Last 2 GPUs (Coexist w/ LLM)")}
                </button>
              )}
              {gpus.length >= 4 && (
                <button
                  type="button"
                  className={gpuUuids.length === 4 ? "active" : ""}
                  onClick={() => {
                    setGpuUuids(gpus.slice(0, 4).map((g) => g.uuid));
                    setImpacts(null);
                  }}
                >
                  {gpus.slice(0, 4).some((g) => (g.memory_total_mib || 0) < 28000)
                    ? t("全部 4 卡（16GB 低显存）", "All 4 GPUs (16GB Low-VRAM)")
                    : t(
                        isSelectedVideo ? "全部 4 卡（全速）" : "全部 4 卡（全速 ~3.6s）",
                        "All 4 GPUs (Full)",
                      )}
                </button>
              )}
            </div>
            {!hasSupportedHardware && (
              <p className="oc-h3img-warn">
                {t(
                  "当前未检测到满足条件的 V100 显卡（支持 4×32GB、2×32GB 紧凑或 4×16GB 低显存）。",
                  "Requires 4×32GB, 2×32GB (compact), or 4×16GB (low-VRAM) Tesla V100 GPUs.",
                )}
              </p>
            )}
            {invalid2x16g && (
              <p className="oc-h3img-warn">
                {t(
                  "2 卡紧凑模式需要 2 张 V100 32GB 显卡；16GB 显卡请选满 4 张（将自动开启 --low-vram）。",
                  "2-GPU compact mode requires 2× V100 32GB GPUs; select 4× 16GB GPUs instead.",
                )}
              </p>
            )}
            <div className="oc-h3img-gpu-list">
              {gpus.map((g) => {
                const checked = gpuUuids.includes(g.uuid);
                const vramGb = Math.round((g.memory_total_mib || 0) / 1024);
                return (
                  <button
                    key={g.uuid}
                    type="button"
                    className={`oc-h3img-gpu-chip ${checked ? "active" : ""}`}
                    onClick={() => {
                      setGpuUuids((prev) =>
                        prev.includes(g.uuid)
                          ? prev.filter((u) => u !== g.uuid)
                          : [...prev, g.uuid],
                      );
                      setImpacts(null);
                    }}
                  >
                    <span>
                      GPU {g.index}
                      {vramGb > 0 ? ` · ${vramGb}GB` : ""}
                    </span>
                    <small>
                      {g.llm_owner
                        ? `LLM: ${g.llm_owner.slice(0, 14)}`
                        : g.busy_external
                          ? t("外部占用", "External")
                          : t("空闲", "Free")}
                    </small>
                  </button>
                );
              })}
            </div>
          </div>

          {gpuUuids.length === 4 && (
            <div className="oc-h3img-toggle-row">
              <div>
                <strong>
                  {requiresLowVram
                    ? t(
                        "4 卡 16GB 低显存打包模式（--low-vram · 已自动开启）",
                        "4×16GB packed low-VRAM (auto-enabled)",
                      )
                    : t("4 卡低显存打包模式（--low-vram）", "4-GPU packed low-VRAM")}
                </strong>
                <small>
                  {requiresLowVram
                    ? t(
                        "检测到 16GB 显存显卡，保持量化权重打包常驻以稳态运行。",
                        "16 GB V100 detected; quantized weights stay packed automatically.",
                      )
                    : t(
                        "保持量化权重常驻，显存更宽裕（单图约 +0.2 秒）。",
                        "Keep quantized weights packed for extra headroom (~+0.2s).",
                      )}
                </small>
              </div>
              <Switch
                checked={requiresLowVram ? true : lowVram}
                disabled={requiresLowVram}
                onCheckedChange={setLowVram}
              />
            </div>
          )}

          <div className="oc-h3img-section">
            <span className="oc-h3img-label">{t("运行环境", "Runtime")}</span>
            {availableRuntimes.length ? (
              <select
                className="oc-h3img-select"
                value={chosenRuntime}
                onChange={(e) => setRuntimeId(e.target.value)}
              >
                {availableRuntimes.map((r) => (
                  <option key={r.id} value={r.id}>
                    {r.name}
                    {r.version ? ` (${r.version})` : ""}
                  </option>
                ))}
              </select>
            ) : (
              <p className="oc-h3img-warn">
                {isSelectedVideo
                  ? t(
                      "未检测到支持 video-serve 的 1CatRT 运行环境，请先安装或更新新版 1CatRT。",
                      "No 1CatRT runtime with video-serve support detected.",
                    )
                  : t(
                      "未检测到支持 image-serve 的 1CatRT 运行环境，请先安装或更新 1CatRT 开发版。",
                      "No 1CatRT runtime with image-serve support detected.",
                    )}
              </p>
            )}
          </div>

          {impacts && impacts.length > 0 && (
            <div className="oc-h3img-impact">
              <AlertTriangle size={15} />
              <div>
                <strong>
                  {t(
                    "所选显卡正在运行以下模型，继续将先释放它们：",
                    "Selected GPUs are running these models and will unload them first:",
                  )}
                </strong>
                <ul>
                  {impacts.map((imp) => (
                    <li key={imp.id}>{imp.name}</li>
                  ))}
                </ul>
              </div>
            </div>
          )}

          <ErrorNotice error={error} />

          <div className="oc-h3img-modal-actions">
            <Button
              type="button"
              variant="outline"
              disabled={busy}
              onClick={() => setOpen(false)}
            >
              {t("取消", "Cancel")}
            </Button>
            <Button
              type="button"
              disabled={
                busy ||
                !chosenModel?.downloaded ||
                !chosenRuntime ||
                !validGpuSelection
              }
              onClick={() => void handleLoad(Boolean(impacts?.length))}
            >
              {busy ? (
                <LoaderCircle size={15} className="animate-spin" />
              ) : (
                <Play size={14} />
              )}
              {impacts?.length
                ? t("确认释放并加载", "Unload & load")
                : t("加载模型", "Load model")}
            </Button>
          </div>
        </div>
      </Modal>
    </>
  );
}
