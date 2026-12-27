// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useRef, useState } from "react";
import { Link } from "@tanstack/react-router";
import { AnimatePresence, motion } from "motion/react";
import { Activity, CircleCheck, CloudDownload, Download, HardDriveDownload, LoaderCircle, Pause, ScanLine, Play, Search, Square, Trash2, X } from "lucide-react";
import { Checkbox, Input } from "@/onecat/ui";
import { Button } from "@/onecat/ui";
import { Phase, useInterfaceMotion } from "./motion";
import { useBrowserState } from "./browser-state";
import { useQuery, mutation, api, type Profile, type Job, type Engine, type Model } from "./api";
import { Action, Empty, ErrorNotice, Modal, bytes, useText } from "./common";
import { DownloadProgressBar } from "./download-progress";
import { ModelCard, ModelIdentity } from "./model-card";
import { formatContextLen } from "./model-label";
import { VramMeter, type VramEstimate } from "./vram-meter";
import { useVramGuardedLaunch } from "./vram-clear";

type Support = {
  id: string;
  name: string;
  family: string;
  quantization: string;
  features: string[];
  catalog_id: string | null;
  downloadable: boolean;
  compatible: boolean;
  fits_vram?: boolean;
  max_context?: number | null;
  vram_estimate?: VramEstimate | null;
  reasons: string[];
  recommendations: string[];
  bytes: number | null;
  incomplete_bytes?: number;
  recommended: Partial<Profile> | null;
  gpu: { count: number; tp: number; pp: number } | null;
  model_id: string | null;
  job:
    | (Job & { state: string; error?: string; cancel_requested?: boolean })
    | null;
};

const libraryStates = {
  running: { icon: Activity, zh: "运行中", en: "Running" },
  starting: { icon: LoaderCircle, zh: "启动中", en: "Starting" },
  downloading: { icon: HardDriveDownload, zh: "下载中", en: "Downloading" },
  paused: { icon: Pause, zh: "已暂停", en: "Paused" },
  verifying: { icon: ScanLine, zh: "校验中", en: "Verifying" },
  downloaded: { icon: CircleCheck, zh: "已下载", en: "Downloaded" },
  available: { icon: CloudDownload, zh: "可下载", en: "Download available" },
} as const;

function LibraryStatus({ state }: { state: keyof typeof libraryStates }) {
  const t = useText();
  const { icon: Icon, zh, en } = libraryStates[state];
  return <span className="oc-library-status" data-state={state}>
    <Icon size={15} strokeWidth={2} aria-hidden="true" />
    {t(zh, en)}
  </span>;
}

export type LaunchDefaults = {
  profile: Profile | null;
  reasons: string[];
  recommendations: string[];
  can_create: boolean;
};

export async function modelDefaults(catalogId: string, modelId?: string) {
  return api<LaunchDefaults>(
    `/api/models/launch-defaults?catalog_id=${encodeURIComponent(catalogId)}${modelId ? `&model_id=${encodeURIComponent(modelId)}` : ""}`,
  );
}

export type DeleteModelTarget = {
  id: string;
  name: string;
  path?: string;
  bytes?: number | null;
  canDeleteFiles: boolean;
};

export function DeleteModelModal({
  target,
  onClose,
}: {
  target: DeleteModelTarget | null;
  onClose: () => void;
}) {
  const t = useText();
  const [removeFiles, setRemoveFiles] = useState(true);

  useEffect(() => {
    if (target) setRemoveFiles(target.canDeleteFiles);
  }, [target?.id, target?.canDeleteFiles]);

  const willDeleteDisk = Boolean(target?.canDeleteFiles && removeFiles);

  return (
    <Modal
      open={!!target}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
      title={t("删除模型", "Delete model")}
      description={
        target
          ? t(
              `确认删除「${target.name}」？`,
              `Delete "${target.name}"?`,
            )
          : undefined
      }
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            {t("取消", "Cancel")}
          </Button>
          {target && (
            <Action
              variant="destructive"
              run={async () => {
                await mutation(
                  `/api/models/${target.id}?remove_files=${willDeleteDisk ? "true" : "false"}`,
                  undefined,
                  "DELETE",
                );
                onClose();
              }}
              success={
                willDeleteDisk
                  ? target.bytes
                    ? t(
                        `已删除模型并释放约 ${bytes(target.bytes)} 磁盘空间`,
                        `Deleted model and freed ~${bytes(target.bytes)} of disk space`,
                      )
                    : t(
                        "已删除模型及磁盘权重文件",
                        "Deleted model and its disk weights",
                      )
                  : t(
                      "已从模型库移除条目",
                      "Removed model from the library",
                    )
              }
            >
              <Trash2 size={15} />
              {willDeleteDisk
                ? t("删除模型与权重", "Delete model & files")
                : t("仅移除条目", "Remove entry only")}
            </Action>
          )}
        </>
      }
    >
      {target && (
        <div style={{ display: "grid", gap: 12 }}>
          {target.path && (
            <p className="oc-muted oc-path" style={{ margin: 0 }}>
              {target.path}
            </p>
          )}
          {target.canDeleteFiles ? (
            <>
              <label
                style={{
                  display: "flex",
                  alignItems: "center",
                  gap: 8,
                  cursor: "pointer",
                  fontSize: 13,
                }}
              >
                <Checkbox
                  checked={removeFiles}
                  onCheckedChange={(v) => setRemoveFiles(v === true)}
                />
                <span>
                  {target.bytes
                    ? t(
                        `同时删除磁盘上的模型权重文件（释放约 ${bytes(target.bytes)}）`,
                        `Also delete weight files on disk (frees ~${bytes(target.bytes)})`,
                      )
                    : t(
                        "同时删除磁盘上的模型权重文件",
                        "Also delete weight files on disk",
                      )}
                </span>
              </label>
              <p className="oc-muted" style={{ margin: 0, fontSize: 12 }}>
                {willDeleteDisk
                  ? t(
                      "权重文件删除后无法恢复，后续如需再次使用可随时重新下载。关联的默认启动预设也会一并清理。",
                      "Deleted weight files cannot be recovered; you can re-download the model anytime. Orphaned launch profiles will also be cleaned up.",
                    )
                  : t(
                      "仅从模型库列表移除记录，磁盘上的模型目录会保留，后续可通过「导入本地模型」重新添加。",
                      "Only removes the library record. Files on disk remain intact and can be imported again later.",
                    )}
              </p>
            </>
          ) : (
            <p className="oc-muted" style={{ margin: 0, fontSize: 13 }}>
              {t(
                "此模型为本地手动导入目录，仅从模型库移除条目与关联预设，不会删除您磁盘上的原始权重文件。",
                "This model was imported from a local directory. Only its library entry and orphaned profiles will be removed; your files on disk will not be deleted.",
              )}
            </p>
          )}
        </div>
      )}
    </Modal>
  );
}

const CANONICAL_MODEL_PATTERNS: [RegExp, string][] = [
  [/Qwen4-35B-A3B/i, "Qwen4-35B-A3B"],
  [/Muse-Glimmer-1\.5-30B/i, "Muse-Glimmer-1.5-30B"],
  [/Mistral-5-Nano-95B-A7B|NemoChonk-Nano-95B-A7B/i, "NemoChonk-Nano-95B-A7B"],
  [/Qwen3\.8-Flash-Next/i, "Qwen3.8-Flash-Next"],
  [/Qwen3\.8-27B/i, "Qwen3.8-27B"],
  [/Qwen3\.6-35B-A3B/i, "Qwen3.6-35B-A3B"],
  [/Qwen3\.6-27B/i, "Qwen3.6-27B"],
  [/Qwen3\.5-122B-A10B/i, "Qwen3.5-122B-A10B"],
  [/Qwen3\.5-35B-A3B/i, "Qwen3.5-35B-A3B"],
  [/Qwen3\.5-27B/i, "Qwen3.5-27B"],
  [/Gemma-4-31B/i, "Gemma-4-31B"],
  [/Gemma-4-26B-A4B/i, "Gemma-4-26B-A4B"],
];

function modelKindLabel(item: Support): string {
  for (const [pattern, label] of CANONICAL_MODEL_PATTERNS) {
    if (pattern.test(item.name)) return label;
  }
  return item.name.split(/\s*·\s*/)[0].trim() || item.name;
}

function primaryQuantLabel(quant?: string | null): string {
  const raw = (quant || "").split("/")[0].trim();
  return raw || "Other";
}

export function SupportedModels({
  onConfigure,
  downloadedOnly = false,
  hasLocalModels = false,
  externalQuery,
}: {
  onConfigure: (profile: Profile, modelId?: string) => void;
  downloadedOnly?: boolean;
  hasLocalModels?: boolean;
  externalQuery?: string;
}) {
  const t = useText();
  const { enabled: motionEnabled } = useInterfaceMotion();
  const { runWithVramCheck, vramModal } = useVramGuardedLaunch();
  const translate = (text: string) => {
    const separator = text.indexOf(" / ");
    return separator < 0
      ? text
      : t(text.slice(0, separator), text.slice(separator + 3));
  };
  const { data, error } = useQuery<{ items: Support[]; audited_at: string }>(
    "/api/models/supported",
    15000,
  );
  const { data: engine } = useQuery<Engine>("/api/inference/status");
  const { data: models } = useQuery<{ items: Model[] }>("/api/models/list", 15000);
  const [query, setQuery] = useBrowserState("onecat:models-search:" + downloadedOnly, ""),
    [family, setFamily] = useBrowserState("onecat:models-family:" + downloadedOnly, ""),
    [modelKind, setModelKind] = useBrowserState("onecat:models-kind:" + downloadedOnly, ""),
    [quantFilter, setQuantFilter] = useBrowserState("onecat:models-quant:" + downloadedOnly, "");
  const [publisher, setPublisher] = useBrowserState("onecat:models-publisher:" + downloadedOnly, "");
  const [selected, setSelected] = useState<Support | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<DeleteModelTarget | null>(null);
  const [launchCtx, setLaunchCtx] = useState<Record<string, number>>({});
  const [justCompleted, setJustCompleted] = useState<{ id: string; name: string; modelId: string }[]>([]);
  const prevDownloadingIds = useRef<Set<string>>(new Set());
  const detailTrigger = useRef<HTMLElement | null>(null);
  function openDetails(item: Support, button: HTMLButtonElement) {
    detailTrigger.current = button;
    setSelected(item);
  }
  const all = (data?.items || []).filter(item => item.downloadable);
  const scopedBase = downloadedOnly ? all.filter(item => !!item.model_id) : all;
  // The task endpoint includes transfer timestamps and avoids rescanning GPUs.
  const terminalStates = ["completed", "failed", "cancelled", "paused"];
  const hasDownload = all.some(
    (item) => item.job && !terminalStates.includes(item.job.state),
  );
  // Keep catalog polling snappy only while a download job is active.
  useQuery<{ items: Support[]; audited_at: string }>(
    hasDownload ? "/api/models/supported" : null,
    2500,
  );
  const { data: jobs } = useQuery<{ items: Job[] }>(
    hasDownload ? "/api/jobs" : null,
    1000,
  );
  const activeDownloads = all
    .map((item) => {
      const liveJob =
        item.job && !terminalStates.includes(item.job.state)
          ? jobs?.items.find((j) => j.id === item.job?.id) || item.job
          : null;
      return liveJob ? { item, job: liveJob } : null;
    })
    .filter((entry): entry is { item: Support; job: Job & { state: string; cancel_requested?: boolean; pause_requested?: boolean } } => !!entry);
  const pausedDownloads = all
    .map((item) => {
      if (item.model_id) return null;
      const pausedJob = item.job?.state === "paused" ? item.job : null;
      return pausedJob ? { item, job: pausedJob } : null;
    })
    .filter((entry): entry is { item: Support; job: Job & { state: string } } => !!entry);

  useEffect(() => {
    const activeIds = new Set(activeDownloads.map((d) => d.item.id));
    const finishedNow: { id: string; name: string; modelId: string }[] = [];
    for (const prevId of prevDownloadingIds.current) {
      if (!activeIds.has(prevId)) {
        const match = all.find((it) => it.id === prevId);
        if (match?.model_id) {
          finishedNow.push({ id: match.id, name: match.name, modelId: match.model_id });
        }
      }
    }
    prevDownloadingIds.current = activeIds;
    if (finishedNow.length > 0) {
      setJustCompleted((prev) => [
        ...finishedNow,
        ...prev.filter((p) => !finishedNow.some((f) => f.id === p.id)),
      ]);
      const ids = new Set(finishedNow.map((f) => f.id));
      window.setTimeout(() => {
        setJustCompleted((prev) => prev.filter((p) => !ids.has(p.id)));
      }, 9000);
    }
  }, [activeDownloads.map((d) => d.item.id).join(","), all.filter((i) => !!i.model_id).length]);

  const familyCounts = new Map<string, number>();
  for (const item of scopedBase) {
    familyCounts.set(item.family, (familyCounts.get(item.family) || 0) + 1);
  }
  const families = [...familyCounts.entries()];
  const effectiveFamily = family && familyCounts.has(family) ? family : "";

  const familyItems = effectiveFamily
    ? scopedBase.filter((item) => item.family === effectiveFamily)
    : scopedBase;

  const kindCounts = new Map<string, number>();
  for (const item of familyItems) {
    const k = modelKindLabel(item);
    kindCounts.set(k, (kindCounts.get(k) || 0) + 1);
  }
  const kinds = [...kindCounts.entries()];
  const showKindPills = !!effectiveFamily && kinds.length > 1;
  const effectiveKind = showKindPills && modelKind && kindCounts.has(modelKind) ? modelKind : "";

  const kindItems = effectiveKind
    ? familyItems.filter((item) => modelKindLabel(item) === effectiveKind)
    : familyItems;

  const quantCounts = new Map<string, number>();
  for (const item of kindItems) {
    const q = primaryQuantLabel(item.quantization);
    quantCounts.set(q, (quantCounts.get(q) || 0) + 1);
  }
  const quants = [...quantCounts.entries()];
  const effectiveQuant = quantFilter && quantCounts.has(quantFilter) ? quantFilter : "";

  const downloadedCatalogCount = all.filter(item => !!item.model_id).length;
  const activeQuery = downloadedOnly && externalQuery !== undefined ? externalQuery : query;
  const filtered = kindItems.filter(
    (item) =>
      (!effectiveQuant || primaryQuantLabel(item.quantization) === effectiveQuant) &&
      (!publisher || item.catalog_id?.split("/")[0] === publisher) &&
      [item.name, item.catalog_id, item.family, item.quantization, ...item.features]
        .join(" ")
        .toLowerCase()
        .includes(activeQuery.toLowerCase()),
  );
  const downloadable = filtered.sort((a, b) =>
    Number(b.compatible) - Number(a.compatible) || Number(!!b.model_id) - Number(!!a.model_id));
  const reasonText = (reason: string) => {
    const runtime = "需要运行环境 / Requires runtime: ";
    if (reason.startsWith(runtime))
      return (
        t("需要运行环境：", "Requires runtime: ") + reason.slice(runtime.length)
      );
    if (reason.startsWith("需要 / Requires "))
      return t("需要 ", "Requires ") + reason.slice("需要 / Requires ".length);
    if (reason.includes("Studio 尚不支持流水线并行"))
      return t(
        "此配方需手动配置流水线并行（PP）",
        "This recipe needs a manual pipeline-parallel deployment",
      );
    return translate(reason);
  };
  async function configure(item: Support) {
    if (item.model_id) {
      try {
        const localModel = models?.items.find((m) => m.id === item.model_id);
        const saved = await api<{ items: Profile[] }>("/api/profiles");
        const existing =
          (localModel?.default_profile_id
            ? saved.items.find((p) => p.id === localModel.default_profile_id)
            : undefined) ||
          (localModel
            ? saved.items.find((p) => p.model_path === localModel.path)
            : undefined);
        if (existing) {
          onConfigure({ ...existing }, item.model_id);
          return;
        }
      } catch {
        /* Fall back to catalog defaults if reading saved profiles fails. */
      }
    }
    const defaults = await modelDefaults(
      item.catalog_id!,
      item.model_id || undefined,
    );
    if (!defaults.profile)
      throw Error(defaults.reasons.map(reasonText).join(" · "));
    onConfigure(defaults.profile, item.model_id || undefined);
  }
  if (downloadedOnly && data && downloadedCatalogCount === 0 && hasLocalModels) {
    return null;
  }
  return (
    <section className="oc-supported-models">
      {!downloadedOnly && (
        <div className="oc-row oc-spaced">
          <div>
            <h2>{t("全部模型", "All models")}</h2>
            <p className="oc-muted">
              {data
                ? t(
                    `共 ${all.length} 个模型版本 · ${families.length} 个模型分类 · 按分类与量化快速筛选`,
                    `${all.length} model builds · ${families.length} categories · filter by model type and quantization`,
                  )
                : t("正在读取模型目录…", "Loading model catalog…")}
            </p>
          </div>
        </div>
      )}

      {!downloadedOnly && justCompleted.length > 0 && (
        <div className="oc-download-complete-list" role="status" aria-live="polite">
          {justCompleted.map((done) => (
            <div className="oc-download-complete-banner" key={done.id}>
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
              <div className="oc-download-complete-copy">
                <strong>{done.name} {t("下载并校验完成", "downloaded & verified")}</strong>
                <small>{t("权重已就绪，现在可以一键启动模型", "Weights are ready — launch anytime")}</small>
              </div>
              <div className="oc-actions">
                <Action
                  size="sm"
                  run={async () => {
                    const profile = await mutation<Profile>(`/api/models/${done.modelId}/default-profile`);
                    return runWithVramCheck(
                      () => mutation("/api/inference/load", { profile_id: profile.id }),
                      { gpuUuids: profile.gpu_uuids },
                    );
                  }}
                  success={t("模型正在启动", "Model is starting")}
                >
                  <Play size={13} />
                  {t("立即启动", "Launch now")}
                </Action>
                <Button
                  size="icon-sm"
                  variant="ghost"
                  aria-label={t("关闭完成提示", "Dismiss")}
                  onClick={() => setJustCompleted((prev) => prev.filter((p) => p.id !== done.id))}
                >
                  <X size={13} />
                </Button>
              </div>
            </div>
          ))}
        </div>
      )}

      {!downloadedOnly && (activeDownloads.length > 0 || pausedDownloads.length > 0) && (
        <div className="oc-active-downloads" role="status" aria-label={t("模型下载队列", "Model downloads")}>
          {activeDownloads.map(({ item, job }) => (
            <div className="oc-active-download-row" key={job.id}>
              <div className="oc-active-download-info">
                <div className="oc-active-download-head">
                  <strong>{item.name}</strong>
                  <span className="oc-quant-badge">{item.quantization}</span>
                  <span className="oc-muted">
                    {job.pause_requested
                      ? t("正在暂停…", "Pausing…")
                      : job.cancel_requested
                        ? t("正在取消…", "Cancelling…")
                        : job.stage === "checking_model"
                          ? t("正在校验文件…", "Verifying files…")
                          : t("正在下载…", "Downloading…")}
                  </span>
                </div>
                <DownloadProgressBar job={job} expectedBytes={item.bytes} />
              </div>
              <div className="oc-actions">
                <Action
                  size="sm"
                  variant="outline"
                  disabled={job.cancel_requested || job.pause_requested}
                  run={() => mutation(`/api/jobs/${job.id}/pause`)}
                  success={t("已暂停下载，进度已保留，随时可继续", "Download paused; progress saved for resume")}
                >
                  <Pause size={14} />
                  {job.pause_requested ? t("暂停中…", "Pausing…") : t("暂停下载", "Pause")}
                </Action>
                <Action
                  size="sm"
                  variant="ghost"
                  disabled={job.cancel_requested}
                  run={() => mutation(`/api/jobs/${job.id}/cancel`)}
                  success={t("已请求取消下载", "Download cancellation requested")}
                >
                  <X size={14} />
                  {job.cancel_requested && !job.pause_requested ? t("取消中…", "Cancelling…") : t("取消", "Cancel")}
                </Action>
              </div>
            </div>
          ))}
          {pausedDownloads.map(({ item, job }) => {
            const doneBytes = item.incomplete_bytes || job.downloaded_bytes || 0;
            const totalBytes = item.bytes || job.expected_bytes || 0;
            const pct = totalBytes > 0 ? Math.min(99.9, (doneBytes / totalBytes) * 100) : job.progress || 0;
            return (
              <div className="oc-active-download-row is-paused" key={job.id}>
                <div className="oc-active-download-info">
                  <div className="oc-active-download-head">
                    <strong>{item.name}</strong>
                    <span className="oc-quant-badge">{item.quantization}</span>
                    <span className="oc-muted">
                      {t("已暂停（支持断点续传）", "Paused (resumable)")}
                      {doneBytes > 0 && totalBytes > 0
                        ? ` · ${pct.toFixed(1)}% (${bytes(doneBytes)} / ${bytes(totalBytes)})`
                        : ""}
                    </span>
                  </div>
                </div>
                <div className="oc-actions">
                  <Action
                    size="sm"
                    run={() => mutation("/api/hub/download", { repo_id: item.catalog_id })}
                    success={t("正在从断点继续下载", "Resuming download from saved progress")}
                  >
                    <Play size={14} />
                    {t("继续下载", "Resume")}
                  </Action>
                  {item.catalog_id && (item.incomplete_bytes ?? 0) > 0 && (
                    <Action
                      size="sm"
                      variant="ghost"
                      run={() =>
                        mutation(
                          `/api/models/incomplete?catalog_id=${encodeURIComponent(item.catalog_id!)}`,
                          undefined,
                          "DELETE",
                        )
                      }
                      success={t("已清理未完成残留文件", "Partial download cleaned")}
                    >
                      <Trash2 size={14} />
                      {t("删除残留", "Discard")}
                    </Action>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}

      {families.length > 1 && (
        <div className="oc-model-categories">
          <div className="oc-category-row" role="group" aria-label={t("模型分类", "Model categories")}>
            <span className="oc-category-label">{t("模型分类", "Category")}</span>
            <div className="oc-category-pills">
              <button
                type="button"
                className="oc-cat-pill"
                aria-pressed={!effectiveFamily}
                onClick={() => {
                  setFamily("");
                  setModelKind("");
                  setQuantFilter("");
                }}
              >
                {t("全部", "All")}
                <small>{scopedBase.length}</small>
              </button>
              {families.map(([fam, count]) => (
                <button
                  key={fam}
                  type="button"
                  className="oc-cat-pill"
                  aria-pressed={effectiveFamily === fam}
                  onClick={() => {
                    setFamily(fam);
                    setModelKind("");
                    setQuantFilter("");
                  }}
                >
                  {fam}
                  <small>{count}</small>
                </button>
              ))}
            </div>
          </div>

          {showKindPills && (
            <div className="oc-category-row" role="group" aria-label={t("具体型号", "Model variants")}>
              <span className="oc-category-label">{t("具体型号", "Model")}</span>
              <div className="oc-category-pills">
                <button
                  type="button"
                  className="oc-cat-pill is-sub"
                  aria-pressed={!effectiveKind}
                  onClick={() => {
                    setModelKind("");
                    setQuantFilter("");
                  }}
                >
                  {t("全部型号", "All")}
                  <small>{familyItems.length}</small>
                </button>
                {kinds.map(([k, count]) => (
                  <button
                    key={k}
                    type="button"
                    className="oc-cat-pill is-sub"
                    aria-pressed={effectiveKind === k}
                    onClick={() => {
                      setModelKind(k);
                      setQuantFilter("");
                    }}
                  >
                    {k}
                    <small>{count}</small>
                  </button>
                ))}
              </div>
            </div>
          )}

          {quants.length > 1 && (
            <div className="oc-category-row" role="group" aria-label={t("量化版本", "Quantization")}>
              <span className="oc-category-label">{t("量化版本", "Quant")}</span>
              <div className="oc-category-pills">
                <button
                  type="button"
                  className="oc-cat-pill is-quant"
                  aria-pressed={!effectiveQuant}
                  onClick={() => setQuantFilter("")}
                >
                  {t("全部量化", "All quants")}
                  <small>{kindItems.length}</small>
                </button>
                {quants.map(([q, count]) => (
                  <button
                    key={q}
                    type="button"
                    className="oc-cat-pill is-quant"
                    aria-pressed={effectiveQuant === q}
                    onClick={() => setQuantFilter(q)}
                  >
                    {q}
                    <small>{count}</small>
                  </button>
                ))}
              </div>
            </div>
          )}
        </div>
      )}

      {!downloadedOnly && (
        <div className="oc-support-search">
          <Search size={18} />
          <Input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder={t(
              "搜索模型、发布者或量化…",
              "Search models, publishers or quantization…",
            )}
          />
          <select aria-label={t("模型发布者", "Model publisher")} value={publisher} onChange={event => setPublisher(event.target.value)}>
            <option value="">{t("全部发布者", "All publishers")}</option>
            {[...new Set(kindItems.flatMap(item => item.catalog_id ? [item.catalog_id.split("/")[0]] : []))].sort().map(owner => <option key={owner}>{owner}</option>)}
          </select>
        </div>
      )}
      <ErrorNotice error={error} />
      <AnimatePresence mode="wait" initial={false}>
        {!data && !error && !downloadedOnly ? (
          <motion.div
            key="catalog-skeleton"
            className="oc-model-grid oc-support-grid"
            aria-busy="true"
            aria-label={t("加载模型列表", "Loading models")}
            initial={false}
            exit={motionEnabled ? { opacity: 0 } : undefined}
            transition={{ duration: 0.16 }}
          >
            {Array.from({ length: 6 }).map((_, idx) => (
              <div className="oc-model-card oc-support-card oc-model-skeleton" key={idx}>
                <div className="oc-skel-line" style={{ width: "38%", height: 18 }} />
                <div className="oc-skel-line" style={{ width: "68%", height: 24 }} />
                <div className="oc-skel-line" style={{ width: "90%", height: 14 }} />
                <div className="oc-skel-line" style={{ width: "78%", height: 14 }} />
                <div className="oc-skel-line" style={{ width: "100%", height: 38, marginTop: "auto" }} />
              </div>
            ))}
          </motion.div>
        ) : (
          <motion.div
            key="catalog-grid"
            className="oc-model-grid oc-support-grid"
            initial={motionEnabled ? { opacity: 0, y: 10 } : false}
            animate={{ opacity: 1, y: 0 }}
            transition={
              motionEnabled
                ? { duration: 0.26, ease: [0.22, 1, 0.36, 1] }
                : { duration: 0 }
            }
          >
        {downloadable.map((item) => {
          const job =
            item.job && !terminalStates.includes(item.job.state)
              ? jobs?.items.find((job) => job.id === item.job?.id) || item.job
              : item.job;
          const downloading = !!job && !terminalStates.includes(job.state);
          const paused = !downloading && !item.model_id && job?.state === "paused";
          const verifying = downloading && job?.stage === "checking_model";
          const liveList = engine?.instances?.length ? engine.instances : engine ? [engine] : [];
          const matchedInst = liveList.find(
            (inst) =>
              !!inst.profile &&
              (inst.profile.catalog_id === item.catalog_id ||
                models?.items.some((model) => model.id === item.model_id && model.path === inst.profile?.model_path)),
          );
          const localModel = item.model_id ? models?.items.find((m) => m.id === item.model_id) : undefined;
          const ready = matchedInst?.state === "ready";
          const starting = ["loading", "unavailable"].includes(matchedInst?.state || "");
          const needsRuntime = item.reasons.length > 0 && item.reasons.every(reason => reason.startsWith("需要运行环境 / Requires runtime:"));
          return (
            <article
              className={`oc-model-card oc-support-card${justCompleted.some((c) => c.id === item.id) ? " is-just-downloaded" : ""}`}
              data-model-id={item.id}
              key={item.id}
            >
              <div className="oc-row">
                <div className="oc-card-kicker-group">
                  <span className="oc-kicker">{item.family}</span>
                  <span className="oc-quant-badge">{item.quantization}</span>
                </div>
                <LibraryStatus state={ready ? "running" : starting ? "starting" : verifying ? "verifying" : downloading ? "downloading" : paused ? "paused" : item.model_id ? "downloaded" : "available"} />
              </div>
              <h2><button className="oc-model-name-button" onClick={event => openDetails(item, event.currentTarget)}>{item.name}</button></h2>
              <ModelIdentity repo={item.catalog_id!} onOpen={button => openDetails(item, button)} />
              <div className="oc-support-features">
                {item.features.map((feature) => (
                  <span key={feature}>{translate(feature)}</span>
                ))}
                {(item.max_context || 0) >= 1048576 && (
                  <span>{formatContextLen(item.max_context)} {t("上下文", "Context")}</span>
                )}
              </div>
              {!item.compatible && !ready && <p className="oc-model-fit">{item.reasons.map(reasonText).join(" · ") || t("需要其他硬件或部署配置", "Different hardware or deployment required")}</p>}
              {!!item.recommendations.length && !ready && (
                <p className="oc-status-warn">
                  {item.recommendations.map(reasonText).join(" · ")}
                </p>
              )}
              {item.vram_estimate && <VramMeter estimate={item.vram_estimate} compact />}
              {(downloading || paused || item.job?.state === "failed" || item.job?.state === "cancelled") && <div className="oc-download-stage"><Phase phase={downloading ? job?.pause_requested ? "pausing" : job?.cancel_requested ? "cancelling" : job?.stage || "downloading" : item.model_id ? "downloaded" : item.job?.state || "available"} className="oc-download-phase">
              {downloading && (
                <div className="oc-model-download" role="status">
                  <span>
                    {job?.pause_requested
                      ? t("正在暂停…", "Pausing…")
                      : job?.cancel_requested
                        ? t("正在取消…", "Cancelling…")
                        : job?.stage === "checking_model"
                          ? t("正在校验模型…", "Verifying model…")
                          : t("正在下载…", "Downloading…")}
                  </span>
                  <DownloadProgressBar job={job!} expectedBytes={item.bytes} />
                </div>
              )}
              {paused && (
                <span className="oc-muted">
                  {t("下载已暂停，支持从断点继续", "Download paused — resumable anytime")}
                </span>
              )}
              {!downloading && item.job?.state === "failed" && (
                <p role="alert" className="oc-status-warn">
                  {item.job.error}
                </p>
              )}
              {!downloading && item.job?.state === "cancelled" && <span className="oc-muted">{t("下载已取消", "Download cancelled")}</span>}
              </Phase></div>}
              <div className="oc-support-footer">
                <div className="oc-support-footer-meta">
                  <span className="oc-muted oc-support-size">
                    {item.bytes != null
                      ? bytes(item.bytes)
                      : t("按专用配方部署", "Requires a dedicated recipe")}
                  </span>
                  <div className="oc-support-footer-secondary">
                    {item.model_id && (
                      <Button
                        variant="ghost"
                        className="oc-support-delete-btn"
                        disabled={ready || starting || !!engine?.maintenance}
                        title={
                          ready || starting
                            ? t(
                                "请先停止运行中的模型后再删除",
                                "Stop the running model before deleting",
                              )
                            : t(
                                "删除模型并释放磁盘空间",
                                "Delete model and free disk space",
                              )
                        }
                        onClick={() =>
                          setDeleteTarget({
                            id: item.model_id!,
                            name: item.name,
                            path: localModel?.path,
                            bytes: localModel?.bytes ?? item.bytes,
                            canDeleteFiles: Boolean(localModel?.can_delete_files),
                          })
                        }
                      >
                        <Trash2 size={14} />
                        {t("删除", "Delete")}
                      </Button>
                    )}
                    {!item.model_id && !downloading && (item.incomplete_bytes ?? 0) > 0 && item.catalog_id && (
                      <Action
                        variant="ghost"
                        run={() =>
                          mutation(
                            `/api/models/incomplete?catalog_id=${encodeURIComponent(item.catalog_id!)}`,
                            undefined,
                            "DELETE",
                          )
                        }
                        success={t(
                          `已清理未完成下载残留（释放约 ${bytes(item.incomplete_bytes!)}）`,
                          `Cleaned up incomplete download (~${bytes(item.incomplete_bytes!)} freed)`,
                        )}
                      >
                        <Trash2 size={14} />
                        {t(
                          `清理残留 (${bytes(item.incomplete_bytes!)})`,
                          `Clean partial (${bytes(item.incomplete_bytes!)})`,
                        )}
                      </Action>
                    )}
                    {item.gpu?.pp === 1 && (
                      <Action variant="ghost" run={() => configure(item)}>
                        {t("编辑默认配置", "Edit default settings")}
                      </Action>
                    )}
                  </div>
                </div>
                {(ready || starting || !item.model_id || item.compatible || needsRuntime) && (
                  <div className="oc-support-footer-cta">
                    {!ready && !starting && item.model_id && item.compatible && (item.max_context || 0) >= 524288 && (
                      <div className="oc-launch-ctx" role="group" aria-label={t("启动上下文长度", "Launch context length")}>
                        <span className="oc-muted">{t("启动上下文", "Context")}</span>
                        <div className="oc-ctx-pills">
                          {[262144, 524288, ...((item.max_context || 0) >= 1048576 ? [1048576] : [])].map((ctx) => {
                            const chosen = launchCtx[item.id] ?? 262144;
                            return (
                              <button
                                key={ctx}
                                type="button"
                                className="oc-ctx-pill"
                                aria-pressed={chosen === ctx}
                                onClick={() => setLaunchCtx((prev) => ({ ...prev, [item.id]: ctx }))}
                              >
                                {formatContextLen(ctx)}
                              </button>
                            );
                          })}
                        </div>
                      </div>
                    )}
                    {ready ? <Button asChild><Link to="/chat">{t("开始聊天", "Chat now")}</Link></Button>
                    : starting ? <Button asChild variant="outline"><Link to="/service">{t("查看启动进度", "View startup")}</Link></Button>
                    : downloading && job ? (
                      <div className="oc-actions" style={{ width: "100%" }}>
                        <Action
                          variant="outline"
                          style={{ flex: 1 }}
                          disabled={job.cancel_requested || job.pause_requested}
                          run={() => mutation(`/api/jobs/${job.id}/pause`)}
                          success={t("已暂停下载，进度已保留", "Download paused; progress saved")}
                        >
                          <Pause size={14} />
                          {job.pause_requested ? t("正在暂停…", "Pausing…") : t("暂停下载", "Pause")}
                        </Action>
                        <Action
                          variant="ghost"
                          disabled={job.cancel_requested}
                          run={() => mutation(`/api/jobs/${job.id}/cancel`)}
                          success={t("已请求取消下载", "Download cancellation requested")}
                        >
                          <Square size={14} />
                          {t("取消", "Cancel")}
                        </Action>
                      </div>
                    )
                    : item.model_id && !item.compatible ? needsRuntime
                      ? <Button asChild variant="outline"><Link to="/setup">{t("准备运行环境", "Set up runtime")}</Link></Button>
                      : null
                    : <Action
                      disabled={
                        !!item.model_id && !!engine?.maintenance
                      }
                      run={async () => {
                        if (!item.model_id)
                          return mutation("/api/hub/download", {
                            repo_id: item.catalog_id,
                          });
                        const selectedCtx = launchCtx[item.id];
                        const profile = await mutation<Profile>(
                          `/api/models/${item.model_id}/default-profile`,
                          selectedCtx ? { max_model_len: selectedCtx } : undefined,
                        );
                        return runWithVramCheck(
                          () =>
                            mutation("/api/inference/load", {
                              profile_id: profile.id,
                            }),
                          { gpuUuids: profile.gpu_uuids },
                        );
                      }}
                      success={
                        item.model_id
                          ? t("模型正在启动", "Model is starting")
                          : paused || (item.incomplete_bytes ?? 0) > 0
                            ? t("正在从断点继续下载", "Resuming download from saved progress")
                            : t(
                                "已加入 ModelScope 下载队列",
                                "Added to ModelScope downloads",
                              )
                      }
                    >
                      {item.model_id || paused ? <Play /> : <Download />}
                      {item.model_id
                        ? launchCtx[item.id] && launchCtx[item.id] !== 262144
                          ? t(`以 ${formatContextLen(launchCtx[item.id])} 上下文启动`, `Start (${formatContextLen(launchCtx[item.id])} ctx)`)
                          : t("使用推荐预设启动", "Start with recommended profile")
                        : paused || (item.incomplete_bytes ?? 0) > 0
                          ? t("继续下载", "Resume download")
                          : t("ModelScope 下载", "Download via ModelScope")}
                    </Action>}
                  </div>
                )}
              </div>
            </article>
          );
        })}
          </motion.div>
        )}
      </AnimatePresence>
      {data && !downloadable.length && !(downloadedOnly && hasLocalModels && !effectiveFamily && !effectiveQuant && !publisher) && (
        <div className="oc-library-empty">
          <Empty title={downloadedOnly ? t("还没有已下载的模型", "No downloaded models yet") : t("没有符合筛选条件的模型", "No models match these filters")}
            description={downloadedOnly ? t("切换到「全部模型」浏览并下载，或点击右上角导入本地模型目录。", "Switch to All models to download, or import a local directory above.") : t("试试清除搜索关键词或切换分类、量化选项。", "Try clearing search or changing the category and quantization filters.")} />
          <div className="oc-actions">
            {(activeQuery || effectiveFamily || effectiveKind || effectiveQuant || publisher) && (
              <Button
                variant="outline"
                onClick={() => {
                  setQuery("");
                  setFamily("");
                  setModelKind("");
                  setQuantFilter("");
                  setPublisher("");
                }}
              >
                {t("清除全部筛选", "Clear all filters")}
              </Button>
            )}
          </div>
        </div>
      )}
      {selected?.catalog_id && <ModelCard key={selected.catalog_id} repo={selected.catalog_id} name={selected.name} quantization={selected.quantization} size={selected.bytes} returnFocusRef={detailTrigger} onClose={() => setSelected(null)} />}
      <DeleteModelModal target={deleteTarget} onClose={() => setDeleteTarget(null)} />
      {vramModal}
    </section>
  );
}
