// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useState } from "react";
import {
  Cpu,
  Download,
  LoaderCircle,
  Play,
  SlidersHorizontal,
  Square,
  CheckCircle2,
  AlertTriangle,
} from "lucide-react";
import { Button, Switch } from "@/onecat/ui";
import { api, mutation, refreshData, useQuery } from "../api";
import { ErrorNotice, Modal, bytes, useText } from "../common";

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

export type H3ImageStatusResponse = {
  models: H3ImageModelInfo[];
  runtimes: { id: string; name: string; version: string }[];
  gpus: H3ImageGpuInfo[];
  active_service: {
    id: string;
    name: string;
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
  } | null;
  sizes: [number, number][];
};

type Impact = { kind: string; id: string; name: string };

export function H3ImageLoaderBar({
  selectedModel,
  onSelectModel,
}: {
  selectedModel: string;
  onSelectModel: (modelId: "h3-image-int8" | "h3-image-nvfp4") => void;
}) {
  const t = useText();
  const { data, refresh } = useQuery<H3ImageStatusResponse>(
    "/api/creative/h3-image/status",
    2500,
  );
  const [open, setOpen] = useState(false);
  const [modelId, setModelId] = useState<"h3-image-int8" | "h3-image-nvfp4">(
    selectedModel === "h3-image-nvfp4" ? "h3-image-nvfp4" : "h3-image-int8",
  );
  const [runtimeId, setRuntimeId] = useState("");
  const [gpuUuids, setGpuUuids] = useState<string[]>([]);
  const [lowVram, setLowVram] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [impacts, setImpacts] = useState<Impact[] | null>(null);

  useEffect(() => {
    if (selectedModel === "h3-image-int8" || selectedModel === "h3-image-nvfp4") {
      setModelId(selectedModel);
    }
  }, [selectedModel]);

  useEffect(() => {
    if (!data) return;
    if (!runtimeId && data.runtimes.length > 0) {
      setRuntimeId(data.runtimes[0].id);
    }
    if (gpuUuids.length === 0 && data.gpus.length >= 2) {
      if (data.active_service?.gpu_uuids?.length) {
        setGpuUuids(data.active_service.gpu_uuids);
      } else {
        const free = data.gpus.filter((g) => !g.llm_owner && !g.busy_external);
        if (free.length >= 4) setGpuUuids(free.slice(0, 4).map((g) => g.uuid));
        else if (free.length >= 2) setGpuUuids(free.slice(0, 2).map((g) => g.uuid));
        else if (data.gpus.length >= 4) setGpuUuids(data.gpus.slice(0, 4).map((g) => g.uuid));
        else setGpuUuids(data.gpus.slice(0, 2).map((g) => g.uuid));
      }
    }
  }, [data, runtimeId, gpuUuids.length]);

  const active = data?.active_service || null;
  const activeState = active?.instance?.state || "stopped";
  const chosenModel = data?.models.find((m) => m.id === modelId);
  const gpus = data?.gpus || [];
  const chosenRuntime =
    data?.runtimes.find((r) => r.id === runtimeId)?.id || data?.runtimes[0]?.id || "";

  async function handleDownload(targetId: "h3-image-int8" | "h3-image-nvfp4") {
    setBusy(true);
    setError("");
    try {
      await mutation(`/api/creative/h3-image/download/${targetId}`);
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
      const res = await fetch("/api/creative/h3-image/load", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          model: modelId,
          runtime_id: chosenRuntime,
          gpu_uuids: gpuUuids,
          low_vram: gpuUuids.length === 4 ? lowVram : false,
          confirm_switch: confirmSwitch,
        }),
      });
      const body = await res.json().catch(() => ({}));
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
      onSelectModel(modelId);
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
      await api("/api/creative/h3-image/unload", { method: "POST" });
      refresh();
      refreshData();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const activeGpuCount = active?.gpu_uuids?.length || 0;
  const activeModeLabel =
    activeGpuCount === 4
      ? t("4卡全速", "4×V100 Full")
      : activeGpuCount === 2
        ? t("2卡紧凑", "2×V100 Compact")
        : "";
  const pct = active?.instance?.phase_progress?.percent;

  return (
    <>
      <div className="oc-h3img-bar" data-state={activeState}>
        <div className="oc-h3img-bar-info">
          <span className={`oc-h3img-dot oc-h3img-dot-${activeState}`} />
          <div className="oc-h3img-bar-text">
            <strong>
              {active
                ? active.name
                : t("MiniMax-H3-Image · 未加载", "MiniMax-H3-Image · Not loaded")}
            </strong>
            <small>
              {activeState === "ready"
                ? `${t("常驻显存就绪", "Resident in VRAM")} · ${activeModeLabel} · ${t("单图 3.6–8.9 秒", "3.6–8.9s/img")}`
                : activeState === "loading"
                  ? `${active?.instance?.detail || t("正在加载权重…", "Loading weights…")}${typeof pct === "number" ? ` (${Math.round(pct)}%)` : ""}`
                  : activeState === "stopping"
                    ? t("正在卸载并释放显存…", "Unloading and releasing VRAM…")
                    : t(
                        "像 LLM 一样预先加载到显存（支持 2 卡紧凑与 LLM 双开，或 4 卡全速），之后每次生图秒出。",
                        "Preload into VRAM like an LLM (2-GPU compact coexists with LLM, or 4-GPU full speed) for instant renders.",
                      )}
            </small>
          </div>
        </div>
        <div className="oc-h3img-bar-actions">
          <Button
            type="button"
            variant={activeState === "ready" ? "outline" : "default"}
            size="sm"
            onClick={() => {
              setError("");
              setImpacts(null);
              setOpen(true);
            }}
          >
            {activeState === "loading" ? (
              <LoaderCircle size={14} className="animate-spin" />
            ) : activeState === "ready" ? (
              <SlidersHorizontal size={14} />
            ) : (
              <Play size={14} />
            )}
            {activeState === "ready"
              ? t("切换 / 配置", "Switch / Configure")
              : t("加载生图模型", "Load image model")}
          </Button>
          {(activeState === "ready" || activeState === "loading") && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={busy}
              onClick={() => void handleUnload()}
            >
              <Square size={13} />
              {t("卸载", "Unload")}
            </Button>
          )}
        </div>
      </div>

      <Modal
        open={open}
        onOpenChange={(v) => {
          if (!busy) {
            setOpen(v);
            if (!v) setImpacts(null);
          }
        }}
        title={t("加载 MiniMax-H3-Image 生图模型", "Load MiniMax-H3-Image")}
      >
        <div className="oc-h3img-modal">
          <div className="oc-h3img-section">
            <span className="oc-h3img-label">
              {t("模型精度（整套切换：DiT + 文本编码器）", "Model precision (DiT + Text Encoder)")}
            </span>
            <div className="oc-h3img-model-cards">
              {(data?.models || []).map((m) => {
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
                            "NVFP4 轻量化权重（27.4 GB），2 卡/4 卡显存占用更低，速度极快。",
                            "NVFP4 lightweight weights (27.4 GB), lower VRAM and fast 6-step renders.",
                          )
                        : t(
                            "ConvRot INT8 推荐精度（45.9 GB），画质与文字细节更稳健。",
                            "ConvRot INT8 recommended precision (45.9 GB), strongest detail & typography.",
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
                        {t(`从 ModelScope 下载 (${bytes(m.download_bytes)})`, `Download (${bytes(m.download_bytes)})`)}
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
                `运行显卡（已选 ${gpuUuids.length} / ${gpus.length} 张 · ${gpuUuids.length === 4 ? "4卡全速 ~3.6s" : gpuUuids.length === 2 ? "2卡紧凑 ~8.9s" : "请选择 2 张或 4 张"}）`,
                `GPUs (${gpuUuids.length}/${gpus.length} selected)`,
              )}
            </span>
            <div className="oc-h3img-gpu-presets">
              {gpus.length >= 2 && (
                <button
                  type="button"
                  className={
                    gpuUuids.length === 2 &&
                    gpuUuids.includes(gpus[0].uuid) &&
                    gpuUuids.includes(gpus[1].uuid)
                      ? "active"
                      : ""
                  }
                  onClick={() => {
                    setGpuUuids([gpus[0].uuid, gpus[1].uuid]);
                    setImpacts(null);
                  }}
                >
                  {t("前 2 卡（紧凑）", "First 2 GPUs (Compact)")}
                </button>
              )}
              {gpus.length >= 4 && (
                <button
                  type="button"
                  className={
                    gpuUuids.length === 2 &&
                    gpuUuids.includes(gpus[2].uuid) &&
                    gpuUuids.includes(gpus[3].uuid)
                      ? "active"
                      : ""
                  }
                  onClick={() => {
                    setGpuUuids([gpus[2].uuid, gpus[3].uuid]);
                    setImpacts(null);
                  }}
                >
                  {t("后 2 卡（紧凑 · 可与 LLM 双开）", "Last 2 GPUs (Coexist w/ LLM)")}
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
                  {t("全部 4 卡（全速 3.6s）", "All 4 GPUs (Full 3.6s)")}
                </button>
              )}
            </div>
            <div className="oc-h3img-gpu-list">
              {gpus.map((g) => {
                const checked = gpuUuids.includes(g.uuid);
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
                    <span>GPU {g.index}</span>
                    <small>
                      {g.llm_owner
                        ? `${t("LLM", "LLM")}: ${g.llm_owner.slice(0, 14)}`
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
                <strong>{t("4 卡低显存打包模式（--low-vram）", "4-GPU packed low-VRAM mode")}</strong>
                <small>
                  {t(
                    "保持量化权重常驻，显存更宽裕（耗时约 +0.2 秒）。",
                    "Keep quantized weights packed for extra headroom (~+0.2s).",
                  )}
                </small>
              </div>
              <Switch checked={lowVram} onCheckedChange={setLowVram} />
            </div>
          )}

          <div className="oc-h3img-section">
            <span className="oc-h3img-label">{t("运行环境", "Runtime")}</span>
            {data?.runtimes.length ? (
              <select
                className="oc-h3img-select"
                value={chosenRuntime}
                onChange={(e) => setRuntimeId(e.target.value)}
              >
                {data.runtimes.map((r) => (
                  <option key={r.id} value={r.id}>
                    {r.name}
                    {r.version ? ` (${r.version})` : ""}
                  </option>
                ))}
              </select>
            ) : (
              <p className="oc-h3img-warn">
                {t(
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
                ![2, 4].includes(gpuUuids.length)
              }
              onClick={() => void handleLoad(Boolean(impacts?.length))}
            >
              {busy ? (
                <LoaderCircle size={15} className="animate-spin" />
              ) : (
                <Play size={14} />
              )}
              {impacts?.length
                ? t("确认释放并加载模型", "Unload & load model")
                : t("加载模型", "Load model")}
            </Button>
          </div>
        </div>
      </Modal>
    </>
  );
}
