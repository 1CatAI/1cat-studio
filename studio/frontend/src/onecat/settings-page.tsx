// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useRef, useState } from "react";
import { Link } from "@tanstack/react-router";
import {
  AlertTriangle,
  Check,
  Download,
  HardDrive,
  LoaderCircle,
  Monitor,
  Moon,
  PackageOpen,
  RefreshCw,
  RotateCcw,
  FileDown,
  Sparkles,
  Sun,
  Trash2,
} from "lucide-react";
import { Segments } from "./motion";
import { Button } from "@/onecat/ui";
import { Input } from "@/onecat/ui";
import { Progress } from "@/onecat/ui";
import { Switch } from "@/onecat/ui";
import { GPUControls } from "./gpu-controls";
import { DiagnosticModeSection } from "./diagnostic-mode";
import { LogAnalysisSettings } from "./log-analysis";
import { StudioUpdates } from "./studio-updates";
import { setLocale } from "@/onecat/locale";
import { toast } from "sonner";
import {
  useQuery,
  mutation,
  refreshData,
  type Settings,
  type Runtime,
  type Engine,
  type GPU,
  type StorageOverview,
} from "./api";
import {
  Page,
  Field,
  Action,
  ErrorNotice,
  Modal,
  bytes,
  useText,
  saveFile,
} from "./common";

// Order partial writes even when the settings page is reopened during a save.
let settingsWrites = Promise.resolve();

function SettingInput({ value, onCommit, type = "text", min, max, ...label }: {
  id?: string;
  "aria-labelledby"?: string;
  value: string | number;
  onCommit: (raw: string) => void;
  type?: "text" | "url" | "number";
  min?: number;
  max?: number;
}) {
  const [draft, setDraft] = useState<string>();
  return <Input {...label} type={type} required min={min} max={max}
    value={draft ?? String(value)}
    onChange={e => setDraft(e.target.value)}
    onKeyDown={e => {
      if (e.key === "Enter" && !e.nativeEvent.isComposing) e.currentTarget.blur();
    }}
    onBlur={e => {
      if (draft === undefined) return;
      const raw = draft.trim();
      if (!raw || !e.currentTarget.validity.valid) {
        toast.error(e.currentTarget.validationMessage || (document.documentElement.lang === "en"
          ? "Enter a value." : "请填写有效值。"));
      } else if (raw !== String(value)) {
        onCommit(raw);
      }
      setDraft(undefined);
    }} />;
}

export function SettingsPage() {
  const t = useText();
  const { data, error, refresh } = useQuery<Settings>("/api/settings");
  const { data: runtimes, refresh: refreshRuntimes } = useQuery<{ items: Runtime[] }>("/api/runtimes");
  const { data: storage, refresh: refreshStorage } = useQuery<StorageOverview>("/api/storage/disks");
  const { data: packCache, refresh: refreshPackCache } = useQuery<{
    cache_dir: string;
    total_bytes: number;
    items: {
      id: string;
      path: string;
      rank_files: number;
      bytes: number;
      model_path?: string | null;
      architecture?: string | null;
      tp?: number;
      modified_at?: number;
    }[];
  }>("/api/cache/packs");
  const { data: engine } = useQuery<Engine>("/api/inference/status");
  const [deleteTarget, setDeleteTarget] = useState<Runtime | null>(null);
  const { data: updateInfo } = useQuery<{
    runtime_update?: {
      name: string;
      version: string;
      release_id?: string | null;
      can_direct_upgrade?: boolean;
      needs_upgrade?: boolean;
    } | null;
  }>("/api/updates");
  const { data: cap } = useQuery<{
    version: string;
    gpu_control: boolean;
    upstream_commit: string;
  }>("/api/studio/capabilities");
  const [saved, setSaved] = useState<Settings>();
  const [pending, setPending] = useState<Partial<Settings>>({});
  const versions = useRef<Partial<Record<keyof Settings, number>>>({});
  const baseline = saved ?? data;
  const settings = baseline && { ...baseline, ...pending };
  const [backup, setBackup] = useState(""),
    [restore, setRestore] = useState(""),
    [passwordOpen, setPasswordOpen] = useState(false),
    [oldPassword, setOldPassword] = useState(""),
    [newPassword, setNewPassword] = useState(""),
    [resetOpen, setResetOpen] = useState(false),
    [resetPassword, setResetPassword] = useState(""),
    [resetClearPackCache, setResetClearPackCache] = useState(true),
    [resetOemMode, setResetOemMode] = useState(false),
    [resetBusy, setResetBusy] = useState(false),
    [resetError, setResetError] = useState("");
  const { data: resetPreview, refresh: refreshResetPreview } = useQuery<{
    preserved: {
      models_count: number;
      creative_components_count: number;
      runtimes_count: number;
      model_directory: string;
      pack_cache_directory: string;
      pack_cache_entries: number;
      pack_cache_bytes: number;
    };
    cleared: {
      chat_threads_count: number;
      api_keys_count: number;
      agent_projects_count: number;
      creative_runs_count: number;
      requests_count: number;
      gpu_policies_count: number;
    };
    running_models: string[];
    blocking_jobs: string[];
    gpu_binding_mode?: string | null;
    gpu_pinned_to_uuids?: boolean;
  }>(resetOpen ? "/api/system/factory-reset/preview" : null, 0);
  useEffect(() => { setSaved(undefined); }, [data]);
  useEffect(() => {
    let mounted = true;
    void settingsWrites.then(() => { if (mounted) refresh(); });
    return () => { mounted = false; };
  }, [refresh]);

  function change<K extends keyof Settings>(key: K, value: Settings[K]) {
    const version = (versions.current[key] ?? 0) + 1;
    versions.current[key] = version;
    setPending(current => ({ ...current, [key]: value }));
    settingsWrites = settingsWrites.then(async () => {
      try {
        const { restart_required, ...values } = await mutation<Settings & { restart_required: boolean }>(
          "/api/settings", { [key]: value }, "PUT",
        );
        setSaved(values);
        if (key === "theme") {
          applyTheme(values.theme);
          localStorage.setItem("onecat_theme", values.theme);
        }
        if (key === "locale") await setLocale(values.locale);
        if (restart_required) toast.info(t("重启 Studio 后应用新的监听地址或端口。", "Restart Studio to apply the new address or port."));
      } catch (error) {
        toast.error(t("设置未保存", "Setting could not be saved") + " · " + String(error instanceof Error ? error.message : error));
        refresh();
      } finally {
        setPending(current => {
          if (versions.current[key] !== version) return current;
          const next = { ...current };
          delete next[key];
          return next;
        });
      }
    });
  }
  return (
    <Page
      title={t("设置", "Settings")}
      className="oc-settings-page"
    >
      <nav className="oc-settings-nav" aria-label={t("设置分类", "Settings sections")}>
        {[
          ["updates", t("软件更新", "Software update")],
          ["diagnostics", t("远程诊断", "Diagnostics")],
          ["appearance", t("外观", "Appearance")],
          ["log-analysis", t("日志分析", "Log analysis")],
          ["runtimes", t("运行环境", "Runtimes")],
          ["policy", t("服务策略", "Service policy")], ["data", t("数据维护", "Data")],
        ].map(([id, label]) => <a key={id} href={"#settings-" + id}>{label}</a>)}
      </nav>
      <ErrorNotice error={error} />
      <StudioUpdates saving={Object.keys(pending).length > 0} />
      <DiagnosticModeSection />
      {settings && (
        <>
          <div className="oc-panel" id="settings-appearance">
            <h2>{t("外观与交互", "Appearance and interaction")}</h2>
            <div className="oc-appearance-rows">
              <div className="oc-appearance-row">
                <div className="oc-appearance-copy">
                  <strong>{t("外观主题", "Appearance")}</strong>
                  <small>{t("切换深浅色界面或跟随系统设置", "Switch light, dark, or match your system")}</small>
                </div>
                <Segments className="oc-appearance-seg" role="radiogroup" aria-label={t("主题", "Appearance")}>
                  {([
                    ["system", t("跟随系统", "System"), Monitor],
                    ["light", t("浅色", "Light"), Sun],
                    ["dark", t("深色", "Dark"), Moon],
                  ] as const).map(([value, label, Icon]) => (
                    <button
                      key={value}
                      type="button"
                      role="radio"
                      aria-checked={settings.theme === value}
                      onClick={() => change("theme", value)}
                    >
                      <Icon size={14} aria-hidden="true" />
                      {label}
                    </button>
                  ))}
                </Segments>
              </div>
              <div className="oc-appearance-row">
                <div className="oc-appearance-copy">
                  <strong>{t("界面语言", "Language")}</strong>
                  <small>{t("即时切换工作台显示语言", "Switch workspace display language")}</small>
                </div>
                <Segments className="oc-appearance-seg" role="radiogroup" aria-label={t("界面语言", "Language")}>
                  {([
                    ["zh-CN", "简体中文"],
                    ["en", "English"],
                  ] as const).map(([value, label]) => (
                    <button
                      key={value}
                      type="button"
                      role="radio"
                      aria-checked={settings.locale === value}
                      onClick={() => change("locale", value)}
                    >
                      {label}
                    </button>
                  ))}
                </Segments>
              </div>
              <div className="oc-appearance-row">
                <div className="oc-appearance-copy">
                  <strong>{t("首次配置引导", "Welcome setup experience")}</strong>
                  <small>{t("重新体验开机光影引导、硬件唤醒与入场动效", "Replay first-run setup, hardware discovery, and launch animation")}</small>
                </div>
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => window.dispatchEvent(new Event("onecat:replay-onboarding"))}
                >
                  <Sparkles size={15} />
                  {t("重温开机引导", "Replay welcome")}
                </Button>
              </div>
            </div>
          </div>
          <LogAnalysisSettings />
      <div className="oc-panel" id="settings-runtimes">
        <div className="oc-row">
          <h2>{t("运行包版本", "Runtime versions")}</h2>
          <div className="oc-actions">
            {updateInfo?.runtime_update?.needs_upgrade &&
              updateInfo.runtime_update.can_direct_upgrade && (
                <Action
                  run={() =>
                    mutation("/api/runtimes/upgrade-latest", {
                      release_id: updateInfo.runtime_update?.release_id || undefined,
                    })
                  }
                  success={t(
                    "已开始后台更新推理引擎，完成后自动设为默认（不影响运行中模型）",
                    "Runtime update started in background; will activate automatically for next launch",
                  )}
                >
                  <Download />
                  {t(
                    `一键更新至 ${updateInfo.runtime_update.version}`,
                    `Update to ${updateInfo.runtime_update.version}`,
                  )}
                </Action>
              )}
            <Button variant="outline" asChild>
              <Link to="/setup">
                <PackageOpen />
                {t("安装或导入", "Install or import")}
              </Link>
            </Button>
          </div>
        </div>
        {runtimes?.items.map((r) => {
          const isDefault = settings.default_runtime_id === r.id;
          const activeList = engine?.instances?.length ? engine.instances : engine ? [engine] : [];
          const isInUse = activeList.some(
            (inst) =>
              ["ready", "loading", "unavailable"].includes(inst.state) &&
              inst.profile?.runtime_id === r.id,
          );
          return (
            <div className="oc-list-row" key={r.id}>
              <div>
                <strong>
                  {r.name}{" "}
                  {isDefault && (
                    <span className="oc-badge oc-badge-ready">
                      {t("当前默认", "Default")}
                    </span>
                  )}
                  {isInUse && (
                    <span className="oc-badge">
                      {t("运行中", "Active")}
                    </span>
                  )}
                </strong>
                <p className="oc-muted">
                  {r.kind === "native_v2" || r.capabilities?.runtime_kind === "native_v2"
                    ? `1CatRT · ${r.capabilities?.engine_version || r.capabilities?.vllm_version || "native"}`
                    : `vLLM ${r.capabilities?.vllm_version} · Torch ${r.capabilities?.torch_version}`}
                </p>
              </div>
              <div className="oc-actions">
                {r.validated && !isDefault && (
                  <Action
                    variant="outline"
                    run={async () => {
                      await mutation("/api/runtimes/" + r.id + "/activate");
                      refresh();
                      refreshData();
                    }}
                    success={t(
                      "已切换为默认运行包（下次加载模型生效，不影响运行中模型）",
                      "Set as default runtime (applies to next model launch without stopping active inference)",
                    )}
                  >
                    <Check size={14} />
                    {t("设为默认", "Set default")}
                  </Action>
                )}
                {r.managed && (
                  <Action
                    variant="outline"
                    run={() => mutation("/api/runtimes/" + r.id + "/export")}
                    success={t(
                      "正在打包，完成后从服务页下载",
                      "Packing archive. Download it from Service when ready.",
                    )}
                  >
                    <Download />
                    {t("导出离线运行包", "Export offline runtime")}
                  </Action>
                )}
                <Button
                  type="button"
                  variant="ghost"
                  disabled={isInUse}
                  title={
                    isInUse
                      ? t("当前正在运行的模型正在使用此环境，请先停止模型", "Stop the active model before deleting this runtime")
                      : t("删除运行环境并释放空间", "Delete runtime environment")
                  }
                  onClick={() => setDeleteTarget(r)}
                >
                  <Trash2 size={14} />
                  {t("删除", "Delete")}
                </Button>
              </div>
            </div>
          );
        })}
        <p className="oc-muted oc-spaced">
          {t(
            "导入或安装多个运行包后，可在此一键切换默认版本，或在模型启动预设中单独指定。",
            "After installing or importing multiple runtimes, switch the default version here or pick one per launch profile.",
          )}
        </p>
      </div>
          <div className="oc-panel" id="settings-policy">
            <h2>{t("服务与资源策略", "Service and resource policy")}</h2>
            <div className="oc-form-grid">
              <label className="oc-toggle-row">
                <Switch
                  aria-label={t("开机自动加载上次使用的模型", "Restore the last model on boot")}
                  checked={settings.restore_model_on_boot}
                  onCheckedChange={(value) => change("restore_model_on_boot", value)}
                />
                <span>{t("开机自动加载上次使用的模型", "Restore the last model on boot")}</span>
              </label>
              <label className="oc-toggle-row">
                <Switch
                  aria-label={t("推理引擎异常退出后自动重启", "Auto-restart inference engine after unexpected crash")}
                  checked={Boolean(settings.auto_restart_on_crash)}
                  onCheckedChange={(value) => change("auto_restart_on_crash", value)}
                />
                <span>
                  {t(
                    "推理引擎异常退出后自动重启（10 分钟内最多重试 3 次）",
                    "Auto-restart inference engine after unexpected crash (max 3 retries / 10 min)",
                  )}
                </span>
              </label>
              <label className="oc-toggle-row">
                <Switch
                  aria-label={t("自动上报匿名引擎崩溃与安装异常日志", "Automatically send anonymous engine crash logs")}
                  checked={settings.telemetry_crash_reports !== false}
                  onCheckedChange={(value) => change("telemetry_crash_reports", value)}
                />
                <span>
                  {t(
                    "自动上报匿名引擎崩溃与安装异常日志（不含隐私和对话内容，用于优化 Studio 与 1CatRT）",
                    "Automatically send anonymous engine crash & install failure logs (no prompts or personal data)",
                  )}
                </span>
              </label>
              <Field label={t(
                  "空闲卸载分钟数（0 为关闭）",
                  "Idle unload minutes (0 = disabled)",
                )}>
                <SettingInput type="number" value={settings.idle_unload_minutes} min={0} max={1440}
                  onCommit={raw => change("idle_unload_minutes", Number(raw))} />
              </Field>
              <Field label={t("Studio 监听地址", "Studio listen address")}>
                <Segments className="oc-appearance-seg" role="radiogroup" aria-label={t("Studio 监听地址", "Studio listen address")}>
                  {([
                    ["0.0.0.0", t("局域网与本机 (0.0.0.0)", "LAN & Local (0.0.0.0)")],
                    ["127.0.0.1", t("仅本机 (127.0.0.1)", "Local only (127.0.0.1)")],
                  ] as const).map(([value, label]) => (
                    <button
                      key={value}
                      type="button"
                      role="radio"
                      aria-checked={settings.host === value}
                      onClick={() => change("host", value)}
                    >
                      {label}
                    </button>
                  ))}
                </Segments>
              </Field>
              <Field label={t("Studio 监听端口", "Studio port")}>
                <SettingInput type="number" value={settings.port} min={1024} max={65535}
                  onCommit={raw => change("port", Number(raw))} />
              </Field>
            </div>
            <Button variant="outline" onClick={() => setPasswordOpen(true)}>
              {t("修改登录密码", "Change password")}
            </Button>
          </div>
        </>
      )}
      <GPUControls />
      <div className="oc-panel" id="settings-data">
        <div className="oc-row oc-spaced" style={{ alignItems: "center", justifyContent: "space-between", marginTop: 0 }}>
          <div>
            <h2>{t("模型与缓存存储盘", "Model & Cache Storage Disk")}</h2>
            <p className="oc-muted">
              {t(
                "自动识别系统已挂载磁盘，推荐将模型下载目录与 1CatRT 预打包缓存 (.1cw) 统一放在同一块大容量本地盘上。",
                "Automatically detects mounted disks. Keep model downloads and 1CatRT .1cw pack cache together on one large local disk.",
              )}
            </p>
          </div>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => {
              refreshStorage();
              refreshPackCache();
            }}
          >
            <RefreshCw size={14} />
            {t("刷新磁盘", "Refresh disks")}
          </Button>
        </div>
        {storage && (
          <div className="oc-spaced">
            {storage.disks.map((disk) => {
              const isBoth = disk.selected_models && disk.selected_cache;
              const kindLabel =
                disk.kind === "nvme"
                  ? t("本地 NVMe", "Local NVMe")
                  : disk.kind === "system"
                    ? t("系统盘", "System")
                    : disk.kind === "network"
                      ? t("网络存储", "Network")
                      : t("本地磁盘", "Local disk");
              return (
                <div className="oc-list-row" key={disk.id}>
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                      <HardDrive size={15} aria-hidden="true" />
                      <strong>{disk.mount_point}</strong>
                      <span className="oc-badge">{kindLabel}</span>
                      {disk.recommended && (
                        <span className="oc-badge oc-badge-ready">{t("推荐", "Recommended")}</span>
                      )}
                      {isBoth ? (
                        <span className="oc-badge oc-badge-ready">
                          {t("当前模型与缓存盘", "Active models + cache")}
                        </span>
                      ) : (
                        <>
                          {disk.selected_models && (
                            <span className="oc-badge">{t("当前模型盘", "Models")}</span>
                          )}
                          {disk.selected_cache && (
                            <span className="oc-badge">{t("当前缓存盘", "Cache")}</span>
                          )}
                        </>
                      )}
                      {!disk.writable && (
                        <span className="oc-badge">{t("无写权限", "Read-only")}</span>
                      )}
                    </div>
                    <p className="oc-muted" style={{ marginTop: 4 }}>
                      {t(
                        `可用 ${bytes(disk.free_bytes)} / 总计 ${bytes(disk.total_bytes)}（已用 ${disk.used_percent}%）`,
                        `${bytes(disk.free_bytes)} free / ${bytes(disk.total_bytes)} total (${disk.used_percent}% used)`,
                      )}
                      {" · "}
                      <code>{disk.device}</code> ({disk.fstype})
                    </p>
                    <div style={{ maxWidth: 360, marginTop: 6 }}>
                      <Progress value={Math.min(100, Math.max(0, disk.used_percent))} />
                    </div>
                  </div>
                  <div className="oc-actions">
                    {isBoth ? (
                      <Button type="button" variant="outline" size="sm" disabled>
                        <Check size={14} />
                        {t("当前使用中", "Active")}
                      </Button>
                    ) : (
                      <Action
                        variant={disk.recommended ? "default" : "outline"}
                        size="sm"
                        disabled={!disk.writable}
                        run={async () => {
                          await mutation<StorageOverview>(
                            "/api/storage",
                            { storage_root: disk.recommended_root },
                            "PUT",
                          );
                          refresh();
                          refreshStorage();
                          refreshPackCache();
                          refreshData();
                        }}
                        success={t(
                          `已将模型与缓存盘切换到 ${disk.mount_point}`,
                          `Switched model & cache storage to ${disk.mount_point}`,
                        )}
                      >
                        <HardDrive size={14} />
                        {t("设为模型与缓存盘", "Use for models & cache")}
                      </Action>
                    )}
                  </div>
                </div>
              );
            })}
            <details className="oc-spaced">
              <summary className="oc-muted" style={{ cursor: "pointer", fontSize: 13 }}>
                {t("查看或自定义具体目录路径", "View or customize exact directories")}
              </summary>
              <div className="oc-form-grid oc-spaced">
                <Field label={t("模型下载目录", "Model download directory")}>
                  <SettingInput
                    value={settings?.model_directory || storage.model_directory}
                    onCommit={async (raw) => {
                      try {
                        await mutation("/api/storage", { model_directory: raw }, "PUT");
                        toast.success(t("已更新模型下载目录", "Updated model directory"));
                        refresh();
                        refreshStorage();
                      } catch (err) {
                        toast.error(String((err as Error).message || err));
                      }
                    }}
                  />
                </Field>
                <Field label={t("1CatRT 预打包缓存目录 (.1cw)", "1CatRT pack cache directory (.1cw)")}>
                  <SettingInput
                    value={storage.pack_cache_directory}
                    onCommit={async (raw) => {
                      try {
                        await mutation("/api/storage", { pack_cache_directory: raw }, "PUT");
                        toast.success(t("已更新预打包缓存目录", "Updated pack cache directory"));
                        refresh();
                        refreshStorage();
                        refreshPackCache();
                      } catch (err) {
                        toast.error(String((err as Error).message || err));
                      }
                    }}
                  />
                </Field>
              </div>
            </details>
            {packCache && (
              <div className="oc-list-row oc-spaced" style={{ paddingTop: 12, borderTop: "1px solid var(--border)" }}>
                <div>
                  <strong>{t("1CatRT 本地预打包缓存 (.1cw)", "1CatRT Local Pre-Pack Cache (.1cw)")}</strong>
                  <p className="oc-muted">
                    {packCache.items.length > 0
                      ? t(
                          `当前已缓存 ${packCache.items.length} 个模型包 · 共 ${bytes(packCache.total_bytes)}，可在「模型库 → 已下载」查看明细或单独清理。`,
                          `${packCache.items.length} cached pack(s) · ${bytes(packCache.total_bytes)} total. Manage or clear packs in Model library → Downloaded.`,
                        )
                      : t(
                          "首次加载原始模型时会自动生成 .1cw 加速缓存，可在「模型库 → 已下载」中统一管理。",
                          "Auto-packed .1cw caches are managed alongside downloaded models in Model library → Downloaded.",
                        )}
                  </p>
                </div>
                <Button variant="outline" asChild>
                  <Link
                    to="/models"
                    onClick={() => {
                      try {
                        sessionStorage.setItem("onecat:models-tab", JSON.stringify("local"));
                      } catch { /* ignore storage restrictions */ }
                    }}
                  >
                    {t("前往模型库管理", "Manage in Models")}
                  </Link>
                </Button>
              </div>
            )}
          </div>
        )}
      </div>
      <div className="oc-panel">
        <h2>{t("备份与诊断", "Backup and diagnostics")}</h2>
        <p className="oc-muted">
          {t(
            "备份会保存会话、配置和访问凭据。模型权重需单独备份。",
            "Backups include conversations, settings and credentials. Back up model weights separately.",
          )}
        </p>
        <div className="oc-actions oc-spaced">
          <Action
            variant="outline"
            run={async () =>
              setBackup(
                (await mutation<{ filename: string }>("/api/backup")).filename,
              )
            }
          >
            <FileDown />
            {t("创建备份", "Create backup")}
          </Action>
          {backup && (
            <Button asChild>
              <a href={"/api/backup/" + backup}>
                {t("下载备份", "Download backup")}
              </a>
            </Button>
          )}
          <Action
            variant="outline"
            run={async () => {
              const system = await fetch("/api/system").then((r) => r.json());
              saveFile("onecat-diagnostics.json", {
                version: cap?.version,
                system,
                runtimes: runtimes?.items,
                generated_at: new Date().toISOString(),
              });
            }}
          >
            {t("导出诊断信息", "Export diagnostics")}
          </Action>
        </div>
        <details>
          <summary>{t("恢复备份", "Restore backup")}</summary>
          <Field label={t("服务器上的备份路径", "Backup path on the server")}>
            <Input
              value={restore}
              onChange={(e) => setRestore(e.target.value)}
              placeholder="/path/to/onecat-backup.tar.gz"
            />
          </Field>
          <p className="oc-muted">
            {t(
              "请先停止模型和后台任务。恢复会替换当前配置和会话，完成后请重新登录。",
              "Stop the model and background tasks first. Restoring replaces current settings and conversations. Sign in again when it finishes.",
            )}
          </p>
          <Action
            variant="destructive"
            disabled={!restore}
            run={async () => {
              await mutation("/api/backup/restore", { path: restore });
              window.location.reload();
            }}
          >
            {t("恢复此备份", "Restore this backup")}
          </Action>
        </details>
      </div>
      <div className="oc-panel" id="settings-factory-reset">
        <div className="oc-row" style={{ justifyContent: "space-between", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
          <div>
            <h2>{t("恢复出厂设置（保留预装模型）", "Factory Reset (Keep Preloaded Models)")}</h2>
            <p className="oc-muted" style={{ marginTop: 4 }}>
              {t(
                "清空管理员密码、API 密钥、测试对话、Agent 工作区、压测日志、显卡绑定与机器唯一 ID，回到全新开机激活引导；已下载的模型权重与运行环境将完整保留在模型库中，适合预装系统盘封装或整机移交。",
                "Reset administrator password, API keys, chats, Agent workspaces, logs, GPU bindings, and install ID back to first-boot activation while preserving downloaded models and runtimes.",
              )}
            </p>
          </div>
          <Button
            type="button"
            variant="destructive"
            onClick={() => {
              setResetPassword("");
              setResetError("");
              setResetClearPackCache(true);
              setResetOemMode(false);
              setResetOpen(true);
              refreshResetPreview();
            }}
          >
            <RotateCcw size={15} />
            {t("恢复出厂设置", "Factory reset")}
          </Button>
        </div>
      </div>
      <Modal
        open={resetOpen}
        onOpenChange={(open) => {
          if (resetBusy) return;
          setResetOpen(open);
          if (!open) {
            setResetPassword("");
            setResetError("");
          }
        }}
        title={t("确认恢复出厂设置", "Confirm Factory Reset")}
        description={t(
          "执行后 Studio 会回到首次激活引导页，新用户可自行设置密码并直接使用模型库中的已下载模型。",
          "Studio will return to the first-boot activation wizard. The next user sets their own password and can immediately use preloaded models.",
        )}
        footer={
          <div className="oc-actions">
            <Button
              type="button"
              variant="outline"
              disabled={resetBusy}
              onClick={() => {
                setResetOpen(false);
                setResetPassword("");
                setResetError("");
              }}
            >
              {t("取消", "Cancel")}
            </Button>
            <Button
              type="submit"
              form="oc-factory-reset-form"
              variant="destructive"
              disabled={
                resetBusy ||
                !resetPassword ||
                Boolean(resetPreview?.blocking_jobs?.length)
              }
            >
              {resetBusy ? <LoaderCircle className="animate-spin" size={14} /> : <RotateCcw size={14} />}
              {resetBusy ? t("正在重置…", "Resetting…") : t("确认恢复出厂设置", "Reset to factory state")}
            </Button>
          </div>
        }
      >
        <form
          id="oc-factory-reset-form"
          className="oc-spaced"
          onSubmit={async (event) => {
            event.preventDefault();
            if (resetBusy || !resetPassword) return;
            setResetBusy(true);
            setResetError("");
            try {
              await mutation("/api/system/factory-reset", {
                current_password: resetPassword,
                clear_pack_cache: resetClearPackCache,
                oem_mode: resetOemMode,
              });
              try {
                for (const key of Object.keys(localStorage)) {
                  if (key.startsWith("onecat")) localStorage.removeItem(key);
                }
                for (const key of Object.keys(sessionStorage)) {
                  if (key.startsWith("onecat")) sessionStorage.removeItem(key);
                }
              } catch {
                /* ignore storage restrictions */
              }
              toast.success(
                t("已恢复出厂设置，正在进入开机激活引导…", "Factory reset complete; opening activation wizard…"),
              );
              window.location.href = "/";
            } catch (err) {
              setResetError(String((err as Error).message || err));
            } finally {
              setResetBusy(false);
            }
          }}
        >
          {resetPreview && (
            <div className="oc-stack" style={{ gap: 10 }}>
              <div className="oc-list-row" style={{ flexDirection: "column", alignItems: "flex-start", gap: 4 }}>
                <strong style={{ color: "var(--status-good, #16a34a)" }}>
                  {t("将完整保留", "Will be preserved")}
                </strong>
                <span className="oc-muted" style={{ fontSize: 13 }}>
                  {t(
                    `${resetPreview.preserved.models_count} 个已下载模型、${resetPreview.preserved.creative_components_count} 项创作权重组件、${resetPreview.preserved.runtimes_count} 个运行环境（1CatRT），模型目录 ${resetPreview.preserved.model_directory} 不受影响。`,
                    `${resetPreview.preserved.models_count} downloaded model(s), ${resetPreview.preserved.creative_components_count} creative weight component(s), ${resetPreview.preserved.runtimes_count} validated runtime(s).`,
                  )}
                </span>
              </div>
              <div className="oc-list-row" style={{ flexDirection: "column", alignItems: "flex-start", gap: 4 }}>
                <strong>{t("将彻底清空", "Will be cleared")}</strong>
                <span className="oc-muted" style={{ fontSize: 13 }}>
                  {t(
                    `管理员密码与登录态、${resetPreview.cleared.api_keys_count} 个 API 密钥、${resetPreview.cleared.chat_threads_count} 条对话、${resetPreview.cleared.agent_projects_count} 个 Agent 工作区、${resetPreview.cleared.creative_runs_count} 条创作记录、${resetPreview.cleared.requests_count} 条推理日志、显卡策略与机器唯一 ID。`,
                    `Admin password & sessions, ${resetPreview.cleared.api_keys_count} API key(s), ${resetPreview.cleared.chat_threads_count} chat(s), ${resetPreview.cleared.agent_projects_count} Agent project(s), ${resetPreview.cleared.creative_runs_count} creative run(s), ${resetPreview.cleared.requests_count} request log(s), GPU policies, and install ID.`,
                  )}
                </span>
              </div>
              {resetPreview.running_models.length > 0 && (
                <p className="oc-status-warn oc-row" style={{ justifyContent: "flex-start", gap: 7, fontSize: 13 }}>
                  <AlertTriangle size={15} />
                  {t(
                    `执行前将自动停止当前运行中的模型：${resetPreview.running_models.join("、")}。`,
                    `Running models will be stopped automatically: ${resetPreview.running_models.join(", ")}.`,
                  )}
                </p>
              )}
              {resetPreview.gpu_pinned_to_uuids && (
                <p className="oc-status-warn oc-row" style={{ justifyContent: "flex-start", gap: 7, fontSize: 13 }}>
                  <AlertTriangle size={15} />
                  {t(
                    "提醒：当前 GPU 控制授权按具体显卡序列号锁定；如需克隆系统盘发给其他机器，请先在「GPU 控制 → 更改授权范围」中改为「绑定全部显卡」或「按架构绑定」。",
                    "Note: GPU authorization is currently pinned to exact GPU UUIDs. For disk cloning, switch GPU scope to 'Bind every GPU' or 'By architecture' first.",
                  )}
                </p>
              )}
              {resetPreview.blocking_jobs.length > 0 && (
                <p className="oc-status-warn" style={{ fontSize: 13 }}>
                  {t(
                    "当前有正在进行的模型下载或运行环境安装任务，请等待完成后再执行恢复出厂设置。",
                    "Active model download or runtime installation detected. Wait for it to finish first.",
                  )}
                </p>
              )}
            </div>
          )}

          <div className="oc-list-row" style={{ justifyContent: "space-between", alignItems: "center", gap: 12 }}>
            <div>
              <strong style={{ fontSize: 13 }}>
                {t("同时清理 .1cw 预打包缓存", "Also clear .1cw pack cache")}
                {resetPreview?.preserved.pack_cache_bytes
                  ? ` (${bytes(resetPreview.preserved.pack_cache_bytes)})`
                  : ""}
              </strong>
              <p className="oc-muted" style={{ fontSize: 12, marginTop: 2 }}>
                {t(
                  "跨显卡型号/卡数分发克隆盘建议勾选；如全批次均为完全相同显卡拓扑（如统一 4×V100 32GB）可取消勾选以保留秒载加速。",
                  "Recommended when cloning across different GPU topologies. Uncheck only for identical hardware batches.",
                )}
              </p>
            </div>
            <Switch
              checked={resetClearPackCache}
              disabled={resetBusy}
              onCheckedChange={setResetClearPackCache}
            />
          </div>

          <div className="oc-list-row" style={{ justifyContent: "space-between", alignItems: "center", gap: 12 }}>
            <div>
              <strong style={{ fontSize: 13 }}>
                {t("OEM 克隆盘模式（不预绑定本机 GPU 序列号）", "OEM clone mode (leave profiles unbound to host GPUs)")}
              </strong>
              <p className="oc-muted" style={{ fontSize: 12, marginTop: 2 }}>
                {t(
                  "勾选后不向模型配置写入当前机器的显卡序列号，克隆到目标机器首次开机时自动按目标显卡拓扑生成最佳配置。",
                  "Skip binding model profiles to this host's GPU UUIDs so target machines auto-configure on first boot.",
                )}
              </p>
            </div>
            <Switch
              checked={resetOemMode}
              disabled={resetBusy}
              onCheckedChange={setResetOemMode}
            />
          </div>

          <Field
            label={t("输入当前管理员密码以确认", "Enter current administrator password to confirm")}
          >
            <Input
              type="password"
              autoComplete="current-password"
              placeholder={t("输入当前 Studio 登录密码", "Current Studio password")}
              value={resetPassword}
              onChange={(e) => setResetPassword(e.target.value)}
              disabled={resetBusy}
              required
            />
          </Field>
          <ErrorNotice error={resetError} />
        </form>
      </Modal>
      <Modal
        open={!!deleteTarget}
        onOpenChange={(open) => {
          if (!open) setDeleteTarget(null);
        }}
        title={t("删除运行环境", "Delete runtime environment")}
      >
        {deleteTarget && (
          <div className="oc-stack">
            <p>
              {t(
                `确定要删除「${deleteTarget.name}」吗？`,
                `Delete "${deleteTarget.name}"?`,
              )}
            </p>
            <p className="oc-muted">
              {deleteTarget.managed
                ? t(
                    "将同步删除 Studio 管理的该运行环境目录与缓存，释放磁盘空间；若它原本是默认运行包，会自动切换到其余可用版本。",
                    "This removes the Studio-managed runtime directory and caches to free disk space. If it was the default runtime, another validated runtime will be selected automatically.",
                  )
                : t(
                    "此环境为外部导入环境，仅从 Studio 列表中移除登记，不会删除您磁盘上的原文件。",
                    "This external runtime will only be unregistered from Studio; files on disk will not be deleted.",
                  )}
            </p>
            <div className="oc-actions">
              <Button
                type="button"
                variant="outline"
                onClick={() => setDeleteTarget(null)}
              >
                {t("取消", "Cancel")}
              </Button>
              <Action
                variant="destructive"
                run={async () => {
                  const res = await mutation<{ freed_bytes?: number; files_deleted?: boolean }>(
                    `/api/runtimes/${deleteTarget.id}`,
                    undefined,
                    "DELETE",
                  );
                  const freed = res?.freed_bytes || 0;
                  toast.success(
                    res?.files_deleted && freed > 0
                      ? t(
                          `已删除运行环境（释放 ${bytes(freed)}）`,
                          `Runtime deleted (${bytes(freed)} freed)`,
                        )
                      : t("已删除运行环境", "Runtime deleted"),
                  );
                  setDeleteTarget(null);
                  refreshRuntimes();
                  refresh();
                  refreshData();
                }}
              >
                <Trash2 size={14} />
                {t("确认删除", "Confirm delete")}
              </Action>
            </div>
          </div>
        )}
      </Modal>
      <Modal
        open={passwordOpen}
        onOpenChange={setPasswordOpen}
        title={t("修改登录密码", "Change password")}
      >
        <Field label={t("当前密码", "Current password")}>
          <Input
            type="password"
            value={oldPassword}
            onChange={(e) => setOldPassword(e.target.value)}
            autoComplete="current-password"
          />
        </Field>
        <Field
          label={t(
            "新密码（至少 8 个字符）",
            "New password (at least 8 characters)",
          )}
        >
          <Input
            type="password"
            value={newPassword}
            onChange={(e) => setNewPassword(e.target.value)}
            autoComplete="new-password"
          />
        </Field>
        <Action
          disabled={!oldPassword || newPassword.length < 8}
          run={async () => {
            await mutation("/api/auth/password", {
              current_password: oldPassword,
              new_password: newPassword,
            });
            setOldPassword("");
            setNewPassword("");
            window.location.reload();
          }}
        >
          {t("修改密码并重新登录", "Change password and sign in again")}
        </Action>
      </Modal>
    </Page>
  );
}
export function applyTheme(theme: string) {
  const dark =
    theme === "dark" ||
    (theme === "system" &&
      window.matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.classList.toggle("dark", dark);
  document.documentElement.style.colorScheme = dark ? "dark" : "light";
}
