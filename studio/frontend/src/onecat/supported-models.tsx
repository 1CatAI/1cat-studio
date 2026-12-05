import { Segments } from "./motion";
import { Phase } from "./motion";
// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useRef, useState } from "react";
import { Link } from "@tanstack/react-router";
import { Activity, CircleCheck, CloudDownload, Download, HardDriveDownload, LoaderCircle, ScanLine, Play, Search, Trash2 } from "lucide-react";
import { Checkbox, Input } from "@/onecat/ui";
import { Button } from "@/onecat/ui";
import { useBrowserState } from "./browser-state";
import { useQuery, mutation, api, type Profile, type Job, type Engine, type Model } from "./api";
import { Action, Empty, ErrorNotice, Modal, bytes, useText } from "./common";
import { DownloadProgressBar } from "./download-progress";
import { ModelCard, ModelIdentity } from "./model-card";
import { formatContextLen } from "./model-label";
import { VramMeter, type VramEstimate } from "./vram-meter";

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

export function SupportedModels({
  onConfigure,
  downloadedOnly = false,
  hasLocalModels = false,
}: {
  onConfigure: (profile: Profile) => void;
  downloadedOnly?: boolean;
  hasLocalModels?: boolean;
}) {
  const t = useText();
  const translate = (text: string) => {
    const separator = text.indexOf(" / ");
    return separator < 0
      ? text
      : t(text.slice(0, separator), text.slice(separator + 3));
  };
  const { data, error } = useQuery<{ items: Support[]; audited_at: string }>(
    "/api/models/supported",
    2000,
  );
  const { data: engine } = useQuery<Engine>("/api/inference/status");
  const { data: models } = useQuery<{ items: Model[] }>("/api/models/list", 5000);
  const [query, setQuery] = useBrowserState("onecat:models-search:" + downloadedOnly, ""),
    [family, setFamily] = useBrowserState("onecat:models-family:" + downloadedOnly, "");
  const [scope, setScope] = useBrowserState("onecat:models-scope", "machine");
  const [publisher, setPublisher] = useBrowserState("onecat:models-publisher:" + downloadedOnly, "");
  const [selected, setSelected] = useState<Support | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<DeleteModelTarget | null>(null);
  const [launchCtx, setLaunchCtx] = useState<Record<string, number>>({});
  const detailTrigger = useRef<HTMLElement | null>(null);
  function openDetails(item: Support, button: HTMLButtonElement) {
    detailTrigger.current = button;
    setSelected(item);
  }
  const all = (data?.items || []).filter(item => item.downloadable);
  // The task endpoint includes transfer timestamps and avoids rescanning GPUs.
  const hasDownload = all.some(
    (item) =>
      item.job &&
      !["completed", "failed", "cancelled"].includes(item.job.state),
  );
  const { data: jobs } = useQuery<{ items: Job[] }>(
    hasDownload ? "/api/jobs" : null,
    1000,
  );
  const machineMatches = (item: Support) =>
    item.fits_vram !== false &&
    item.reasons.every(reason => reason.startsWith("需要运行环境 / Requires runtime:"));
  const machineCount = all.filter(machineMatches).length;
  const downloadedCatalogCount = all.filter(item => !!item.model_id).length;
  const filtered = all.filter(
    (item) =>
      (!downloadedOnly || !!item.model_id) &&
      (downloadedOnly || scope === "all" || machineMatches(item)) &&
      (!family || item.family === family) &&
      (!publisher || item.catalog_id?.split("/")[0] === publisher) &&
      [item.name, item.catalog_id, item.family, item.quantization, ...item.features]
        .join(" ")
        .toLowerCase()
        .includes(query.toLowerCase()),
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
    const defaults = await modelDefaults(
      item.catalog_id!,
      item.model_id || undefined,
    );
    if (!defaults.profile)
      throw Error(defaults.reasons.map(reasonText).join(" · "));
    onConfigure(defaults.profile);
  }
  return (
    <section className="oc-supported-models">
      <div className="oc-row oc-spaced">
        <div>
          <h2>{downloadedOnly ? t("已下载 · 随时启动", "Downloaded · Ready to launch") : t("为这台机器选择模型", "Find a model for this machine")}</h2>
          <p className="oc-muted">
            {downloadedOnly
              ? t(
                  `已下载 ${downloadedCatalogCount} 个验证目录模型${hasLocalModels ? " · 下方显示本地导入模型" : ""}`,
                  `${downloadedCatalogCount} verified catalog downloads${hasLocalModels ? " · local imports below" : ""}`,
                )
              : t(
                  `${all.length} 个版本 · ${machineCount} 个适合本机`,
                  `${all.length} versions · ${machineCount} hardware matches`,
                )}
          </p>
        </div>
      </div>
      {!downloadedOnly && <Segments className="oc-segments oc-model-scope" role="group" aria-label={t("适配范围", "Compatibility filter")}>
        <button aria-pressed={scope === "machine"} onClick={() => setScope("machine")}>{t("适合本机", "For this machine")}</button>
        <button aria-pressed={scope === "all"} onClick={() => setScope("all")}>{t("全部支持", "All supported")}</button>
      </Segments>}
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
        <select
          aria-label={t("模型系列", "Model family")}
          value={family}
          onChange={(e) => setFamily(e.target.value)}
        >
          <option value="">{t("全部系列", "All families")}</option>
          {[...new Set(all.map((item) => item.family))].map((value) => (
            <option key={value}>{value}</option>
          ))}
        </select>
        <select aria-label={t("模型发布者", "Model publisher")} value={publisher} onChange={event => setPublisher(event.target.value)}>
          <option value="">{t("全部发布者", "All publishers")}</option>
          {[...new Set(all.flatMap(item => item.catalog_id ? [item.catalog_id.split("/")[0]] : []))].sort().map(owner => <option key={owner}>{owner}</option>)}
        </select>
      </div>
      <ErrorNotice error={error} />
      <div className="oc-model-grid oc-support-grid">
        {downloadable.map((item) => {
          const job =
            item.job &&
            !["completed", "failed", "cancelled"].includes(item.job.state)
              ? jobs?.items.find((job) => job.id === item.job?.id) || item.job
              : item.job;
          const downloading =
            !!job && !["completed", "failed", "cancelled"].includes(job.state);
          const verifying = downloading && job?.stage === "checking_model";
          const isActive = !!engine?.profile && (engine.profile.catalog_id === item.catalog_id ||
            models?.items.some(model => model.id === item.model_id && model.path === engine.profile?.model_path));
          const localModel = item.model_id ? models?.items.find((m) => m.id === item.model_id) : undefined;
          const ready = isActive && engine?.state === "ready";
          const starting = isActive && ["loading", "unavailable"].includes(engine?.state || "");
          const needsRuntime = item.reasons.length > 0 && item.reasons.every(reason => reason.startsWith("需要运行环境 / Requires runtime:"));
          return (
            <article
              className="oc-model-card oc-support-card"
              data-model-id={item.id}
              key={item.id}
            >
              <div className="oc-row">
                <span className="oc-kicker">{item.family}</span>
                <LibraryStatus state={ready ? "running" : starting ? "starting" : verifying ? "verifying" : downloading ? "downloading" : item.model_id ? "downloaded" : "available"} />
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
              {(downloading || item.job?.state === "failed" || item.job?.state === "cancelled") && <div className="oc-download-stage"><Phase phase={downloading ? job?.cancel_requested ? "cancelling" : job?.stage || "downloading" : item.model_id ? "downloaded" : item.job?.state || "available"} className="oc-download-phase">
              {downloading && (
                <div className="oc-model-download" role="status">
                  <span>
                    {job?.cancel_requested
                      ? t("正在取消…", "Cancelling…")
                      : job?.stage === "checking_model"
                        ? t("正在校验模型…", "Verifying model…")
                        : t("正在下载…", "Downloading…")}
                  </span>
                  <DownloadProgressBar job={job!} expectedBytes={item.bytes} />
                  <Action
                    variant="ghost"
                    disabled={job?.cancel_requested}
                    run={() => mutation(`/api/jobs/${job!.id}/cancel`)}
                  >
                    {t("取消下载", "Cancel download")}
                  </Action>
                </div>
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
                    : item.model_id && !item.compatible ? needsRuntime
                      ? <Button asChild variant="outline"><Link to="/setup">{t("准备运行环境", "Set up runtime")}</Link></Button>
                      : null
                    : <Action
                      disabled={
                        downloading || (!!item.model_id && !!engine?.maintenance)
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
                        return mutation("/api/inference/load", {
                          profile_id: profile.id,
                        });
                      }}
                      success={
                        item.model_id
                          ? t("模型正在启动", "Model is starting")
                          : t(
                              "已加入 ModelScope 下载队列",
                              "Added to ModelScope downloads",
                            )
                      }
                    >
                      {item.model_id ? <Play /> : <Download />}
                      {item.model_id
                        ? launchCtx[item.id] && launchCtx[item.id] !== 262144
                          ? t(`以 ${formatContextLen(launchCtx[item.id])} 上下文启动`, `Start (${formatContextLen(launchCtx[item.id])} ctx)`)
                          : t("使用推荐预设启动", "Start with recommended profile")
                        : t("ModelScope 下载", "Download via ModelScope")}
                    </Action>}
                  </div>
                )}
              </div>
            </article>
          );
        })}
      </div>
      {data && !downloadable.length && !(downloadedOnly && hasLocalModels && !query && !family && !publisher) && (
        <div className="oc-library-empty">
          <Empty title={scope === "machine" && !downloadedOnly && machineCount === 0 ? t("当前硬件暂未匹配已验证配置", "No verified configuration matches this hardware yet") : t("没有符合筛选条件的配置", "No configurations match these filters")}
            description={scope === "machine" && !downloadedOnly && machineCount === 0 ? t("切换到「全部支持」，查看显存、显卡数量和运行环境要求。", "Switch to All supported to see GPU, memory and runtime requirements.") : t("试试清除搜索或切换模型系列。", "Try clearing search or changing the family filter.")} />
          <div className="oc-actions">
            {!downloadedOnly && scope === "machine" && <Button variant="outline" onClick={() => { setScope("all"); setQuery(""); setFamily(""); setPublisher(""); }}>{t("查看全部支持配置", "View all supported configurations")}</Button>}
            {(query || family || publisher) && <Button variant="ghost" onClick={() => { setQuery(""); setFamily(""); setPublisher(""); }}>{t("清除筛选", "Clear filters")}</Button>}
          </div>
        </div>
      )}
      {selected?.catalog_id && <ModelCard key={selected.catalog_id} repo={selected.catalog_id} name={selected.name} quantization={selected.quantization} size={selected.bytes} returnFocusRef={detailTrigger} onClose={() => setSelected(null)} />}
      <DeleteModelModal target={deleteTarget} onClose={() => setDeleteTarget(null)} />
    </section>
  );
}
