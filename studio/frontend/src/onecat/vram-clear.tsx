// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useCallback, useEffect, useRef, useState, type RefObject } from "react";
import { AlertTriangle, CheckCircle2, Eraser, LoaderCircle, Play, Shield, Trash2 } from "lucide-react";
import { toast } from "sonner";
import { Button, Checkbox } from "@/onecat/ui";
import { api, copyText, mutation, refreshData, useQuery } from "./api";
import { ACTION_CANCELLED, ErrorNotice, Modal, useText } from "./common";

export type VramProcess = {
  pid: number;
  name: string;
  cmdline: string;
  username?: string | null;
  owner: "studio_inference" | "studio_creative" | "external";
  protected: boolean;
  can_kill_directly: boolean;
  memory_mib: number;
  gpu_indices: number[];
  gpu_uuids: string[];
};

export type VramGpuRow = {
  index: number;
  uuid: string;
  name: string;
  memory_total_mib: number | null;
  memory_used_mib: number | null;
  external_memory_mib: number;
  studio_memory_mib: number;
  external_process_count: number;
};

export type VramOccupancy = {
  available: boolean;
  error?: string | null;
  timestamp: number;
  gpus: VramGpuRow[];
  processes: VramProcess[];
  total_memory_mib: number;
  used_memory_mib: number;
  external_memory_mib: number;
  studio_memory_mib: number;
  has_external_usage: boolean;
  has_studio_usage: boolean;
  helper_clear_supported: boolean;
};

export type ClearVramResult = {
  ok: boolean;
  scope: "external" | "all";
  stopped_studio: boolean;
  terminated: VramProcess[];
  failed: (VramProcess & { reason: string })[];
  freed_memory_mib: number;
  before: VramOccupancy;
  after: VramOccupancy;
};

export function formatMib(mib?: number | null): string {
  if (mib == null || !Number.isFinite(mib)) return "—";
  if (mib >= 1024) return `${(mib / 1024).toFixed(1)} GiB`;
  return `${Math.round(mib)} MiB`;
}

function vramQuery(gpuUuids?: string[]) {
  if (!gpuUuids?.length) return "/api/gpu/vram";
  return "/api/gpu/vram?" + gpuUuids.map((u) => `gpu_uuids=${encodeURIComponent(u)}`).join("&");
}

function ProcessRow({
  proc,
  checked,
  onToggle,
}: {
  proc: VramProcess;
  checked?: boolean;
  onToggle?: (checked: boolean) => void;
}) {
  const t = useText();
  const ownerBadge = proc.protected
    ? { label: t("系统受保护", "Protected"), cls: "is-protected" }
    : proc.owner === "external"
      ? { label: t("外部应用", "External"), cls: "is-external" }
      : proc.owner === "studio_creative"
        ? { label: t("创作引擎", "Creative"), cls: "is-studio" }
        : { label: t("Studio 模型", "Studio model"), cls: "is-studio" };
  return (
    <div className={`oc-vram-proc ${proc.protected ? "is-protected" : ""}`}>
      {onToggle && !proc.protected && (
        <Checkbox
          checked={!!checked}
          onCheckedChange={(v) => onToggle(v === true)}
          aria-label={`PID ${proc.pid} ${proc.name}`}
        />
      )}
      <div className="oc-vram-proc-main">
        <div className="oc-vram-proc-title">
          <strong>{proc.name}</strong>
          <span className={`oc-vram-badge ${ownerBadge.cls}`}>{ownerBadge.label}</span>
          <span className="oc-muted">PID {proc.pid}</span>
          {proc.username && <span className="oc-muted">· {proc.username}</span>}
        </div>
        {proc.cmdline && (
          <p className="oc-vram-proc-cmd" title={proc.cmdline}>
            {proc.cmdline}
          </p>
        )}
      </div>
      <div className="oc-vram-proc-meta">
        <strong>{formatMib(proc.memory_mib)}</strong>
        <small>
          {proc.gpu_indices.length
            ? proc.gpu_indices.map((idx) => `GPU ${idx}`).join(", ")
            : "GPU"}
        </small>
      </div>
    </div>
  );
}

export function ClearVramModal({
  open,
  onOpenChange,
  gpuUuids,
  returnFocusRef,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  gpuUuids?: string[];
  returnFocusRef?: RefObject<HTMLElement | null>;
}) {
  const t = useText();
  const { data, error, refresh } = useQuery<VramOccupancy>(
    open ? vramQuery(gpuUuids) : null,
    2000,
  );
  const [scope, setScope] = useState<"external" | "all">("external");
  const [selectedPids, setSelectedPids] = useState<number[]>([]);
  const [customSelection, setCustomSelection] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<ClearVramResult | null>(null);
  const [actionError, setActionError] = useState("");

  useEffect(() => {
    if (!open) {
      setResult(null);
      setActionError("");
      setCustomSelection(false);
      setSelectedPids([]);
    }
  }, [open]);

  useEffect(() => {
    if (!open || !data || customSelection) return;
    if (!data.has_external_usage && data.has_studio_usage) {
      setScope("all");
    } else if (data.has_external_usage) {
      setScope("external");
    }
  }, [open, data?.has_external_usage, data?.has_studio_usage, customSelection]);

  const processes = data?.processes || [];
  const clearableExternal = processes.filter((p) => p.owner === "external" && !p.protected);
  const clearableAll = processes.filter((p) => !p.protected);
  const effectiveTargets = customSelection
    ? clearableAll.filter((p) => selectedPids.includes(p.pid))
    : scope === "external"
      ? clearableExternal
      : clearableAll;

  async function runClear() {
    if (busy || !effectiveTargets.length) return;
    setBusy(true);
    setActionError("");
    setResult(null);
    try {
      const payload: Record<string, unknown> = {
        scope: customSelection ? "all" : scope,
        ...(gpuUuids?.length ? { gpu_uuids: gpuUuids } : {}),
        ...(customSelection ? { pids: selectedPids } : {}),
      };
      const res = await mutation<ClearVramResult>("/api/gpu/clear-vram", payload);
      setResult(res);
      setCustomSelection(false);
      setSelectedPids([]);
      refresh();
      refreshData();
      if (res.ok) {
        toast.success(
          res.freed_memory_mib > 0
            ? t(
                `显存已清理，释放约 ${formatMib(res.freed_memory_mib)}`,
                `VRAM cleared, freed ~${formatMib(res.freed_memory_mib)}`,
              )
            : t("显存清理完成", "VRAM cleared"),
        );
      } else {
        toast.warning(
          t(
            `已释放 ${res.terminated.length} 个进程，另有 ${res.failed.length} 个需要管理员权限`,
            `Cleared ${res.terminated.length} process(es); ${res.failed.length} need elevated privileges`,
          ),
        );
      }
    } catch (e) {
      setActionError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const sudoCmd = result?.failed?.length
    ? `sudo kill -9 ${result.failed.map((f) => f.pid).join(" ")}`
    : "";

  return (
    <Modal
      open={open}
      onOpenChange={onOpenChange}
      returnFocusRef={returnFocusRef}
      title={t("清空显存", "Clear GPU VRAM")}
      description={t(
        "检查当前占用显存的计算进程并选择性释放，系统桌面与受保护进程不会被停止。",
        "Inspect active GPU compute processes and selectively release VRAM. System display daemons are always protected.",
      )}
      footer={
        <>
          <Button variant="ghost" onClick={() => onOpenChange(false)}>
            {t("关闭", "Close")}
          </Button>
          <Button
            variant={scope === "all" && !customSelection ? "destructive" : "default"}
            disabled={busy || !effectiveTargets.length}
            onClick={() => void runClear()}
          >
            {busy ? <LoaderCircle size={15} className="animate-spin" /> : <Eraser size={15} />}
            {busy
              ? t("正在释放显存…", "Clearing VRAM…")
              : customSelection
                ? t(`清空所选 (${effectiveTargets.length})`, `Clear selected (${effectiveTargets.length})`)
                : scope === "all"
                  ? t("停止模型并清空全部显存", "Stop model & clear all VRAM")
                  : t(`清空外部占用 (${effectiveTargets.length})`, `Clear external (${effectiveTargets.length})`)}
          </Button>
        </>
      }
    >
      <ErrorNotice error={error || actionError || (data && !data.available ? data.error || undefined : undefined)} />
      {data?.available && (
        <div className="oc-vram-modal-body">
          <div className="oc-vram-summary-grid">
            <div className="oc-vram-stat">
              <span>{t("当前总占用", "Total used")}</span>
              <strong>
                {formatMib(data.used_memory_mib)} / {formatMib(data.total_memory_mib)}
              </strong>
            </div>
            <div className={`oc-vram-stat ${data.has_external_usage ? "is-warn" : ""}`}>
              <span>{t("外部应用占用", "External apps")}</span>
              <strong>{formatMib(data.external_memory_mib)}</strong>
            </div>
            <div className="oc-vram-stat">
              <span>{t("Studio 模型占用", "Studio models")}</span>
              <strong>{formatMib(data.studio_memory_mib)}</strong>
            </div>
          </div>

          {clearableAll.length > 0 && (
            <div className="oc-vram-scope-row" role="group" aria-label={t("清理范围", "Clear scope")}>
              <button
                type="button"
                className={`oc-ctx-pill ${!customSelection && scope === "external" ? "is-active" : ""}`}
                aria-pressed={!customSelection && scope === "external"}
                disabled={!clearableExternal.length}
                onClick={() => {
                  setCustomSelection(false);
                  setScope("external");
                }}
              >
                {t(`仅外部进程 (${clearableExternal.length})`, `External only (${clearableExternal.length})`)}
              </button>
              <button
                type="button"
                className={`oc-ctx-pill ${!customSelection && scope === "all" ? "is-active" : ""}`}
                aria-pressed={!customSelection && scope === "all"}
                onClick={() => {
                  setCustomSelection(false);
                  setScope("all");
                }}
              >
                {t(`全部计算显存 (${clearableAll.length})`, `All compute VRAM (${clearableAll.length})`)}
              </button>
            </div>
          )}

          {processes.length === 0 ? (
            <div className="oc-vram-empty">
              <CheckCircle2 size={18} />
              <span>{t("当前所有目标 GPU 均无计算进程占用显存。", "No compute processes are occupying VRAM on the selected GPUs.")}</span>
            </div>
          ) : (
            <div className="oc-vram-proc-list">
              {processes.map((proc) => {
                const isSelected = customSelection
                  ? selectedPids.includes(proc.pid)
                  : !proc.protected && (scope === "all" || proc.owner === "external");
                return (
                  <ProcessRow
                    key={proc.pid}
                    proc={proc}
                    checked={isSelected}
                    onToggle={(checked) => {
                      const base = customSelection
                        ? selectedPids
                        : effectiveTargets.map((p) => p.pid);
                      setCustomSelection(true);
                      setSelectedPids(
                        checked
                          ? [...new Set([...base, proc.pid])]
                          : base.filter((id) => id !== proc.pid),
                      );
                    }}
                  />
                );
              })}
            </div>
          )}

          {result && result.failed.length > 0 && (
            <div className="oc-vram-failed-box" role="alert">
              <div className="oc-vram-failed-head">
                <Shield size={15} />
                <strong>
                  {t(
                    "以下进程属于其他系统用户，需要管理员权限才能结束：",
                    "These processes belong to another system user and require elevated privileges:",
                  )}
                </strong>
              </div>
              {result.failed.map((f) => (
                <p key={f.pid} className="oc-muted">
                  {f.name} (PID {f.pid}
                  {f.username ? ` · ${f.username}` : ""}) · {formatMib(f.memory_mib)}
                </p>
              ))}
              <div className="oc-vram-sudo-row">
                <code>{sudoCmd}</code>
                <Button size="sm" variant="outline" onClick={() => void copyText(sudoCmd)}>
                  {t("复制命令", "Copy")}
                </Button>
              </div>
            </div>
          )}
        </div>
      )}
    </Modal>
  );
}

type PendingLaunch = {
  occupancy: VramOccupancy;
  gpuUuids?: string[];
  proceed: () => Promise<unknown>;
  resolve: (value: unknown) => void;
  reject: (err: unknown) => void;
};

/**
 * Non-blocking pre-launch VRAM check:
 * - If no external GPU compute processes occupy target GPUs, launches immediately.
 * - If external apps occupy VRAM, informs the user and offers an OPTIONAL one-click clear
 *   or launching directly without clearing.
 */
export function useVramGuardedLaunch() {
  const t = useText();
  const [pending, setPending] = useState<PendingLaunch | null>(null);
  const [clearing, setClearing] = useState(false);
  const [clearError, setClearError] = useState("");
  const pendingRef = useRef<PendingLaunch | null>(null);
  pendingRef.current = pending;

  const runWithVramCheck = useCallback(
    async <T,>(
      action: () => Promise<T>,
      options?: { gpuUuids?: string[] },
    ): Promise<T | typeof ACTION_CANCELLED> => {
      let occupancy: VramOccupancy | null = null;
      try {
        occupancy = await api<VramOccupancy>(vramQuery(options?.gpuUuids));
      } catch {
        // Never block model launch if VRAM telemetry probe itself fails.
        occupancy = null;
      }
      if (!occupancy?.available || !occupancy.has_external_usage) {
        return action();
      }
      setClearError("");
      return new Promise<T | typeof ACTION_CANCELLED>((resolve, reject) => {
        setPending({
          occupancy,
          gpuUuids: options?.gpuUuids,
          proceed: action,
          resolve: resolve as (v: unknown) => void,
          reject,
        });
      });
    },
    [],
  );

  const dismiss = useCallback(() => {
    const current = pendingRef.current;
    setPending(null);
    setClearError("");
    current?.resolve(ACTION_CANCELLED);
  }, []);

  const launchAnyway = useCallback(async () => {
    const current = pendingRef.current;
    if (!current || clearing) return;
    setPending(null);
    setClearError("");
    try {
      const res = await current.proceed();
      current.resolve(res);
    } catch (err) {
      current.reject(err);
    }
  }, [clearing]);

  const clearAndLaunch = useCallback(async () => {
    const current = pendingRef.current;
    if (!current || clearing) return;
    setClearing(true);
    setClearError("");
    try {
      const res = await mutation<ClearVramResult>("/api/gpu/clear-vram", {
        scope: "external",
        ...(current.gpuUuids?.length ? { gpu_uuids: current.gpuUuids } : {}),
      });
      refreshData();
      if (res.freed_memory_mib > 0) {
        toast.success(
          t(
            `已清空外部显存 ${formatMib(res.freed_memory_mib)}，正在启动模型…`,
            `Cleared ${formatMib(res.freed_memory_mib)} of external VRAM; starting model…`,
          ),
        );
      }
      if (!res.ok && res.failed.length > 0) {
        setClearError(
          t(
            `部分进程因权限限制未能清空（PID ${res.failed.map((f) => f.pid).join(", ")}），你仍可选择「直接启动」或先手动释放。`,
            `Some processes could not be cleared due to permissions (PID ${res.failed.map((f) => f.pid).join(", ")}). You may still launch directly.`,
          ),
        );
        setPending((prev) => (prev ? { ...prev, occupancy: res.after } : null));
        return;
      }
      setPending(null);
      try {
        const launchRes = await current.proceed();
        current.resolve(launchRes);
      } catch (launchErr) {
        current.reject(launchErr);
      }
    } catch (err) {
      setClearError((err as Error).message);
    } finally {
      setClearing(false);
    }
  }, [clearing, t]);

  const externalProcs = (pending?.occupancy.processes || []).filter(
    (p) => p.owner === "external" && !p.protected,
  );

  const vramModal = (
    <Modal
      open={!!pending}
      onOpenChange={(open) => {
        if (!open && !clearing) dismiss();
      }}
      title={t("检测到其他应用正在占用显存", "External GPU memory usage detected")}
      description={
        pending
          ? t(
              `目标显卡当前有 ${externalProcs.length} 个外部程序占用约 ${formatMib(pending.occupancy.external_memory_mib)} 显存，可能导致模型启动失败。你可以先清空这些外部显存，也可以不清空直接启动。`,
              `${externalProcs.length} external process(es) are using ~${formatMib(pending.occupancy.external_memory_mib)} VRAM on target GPUs, which may cause model startup to fail. You can clear them first or launch anyway.`,
            )
          : undefined
      }
      footer={
        <>
          <Button variant="ghost" disabled={clearing} onClick={dismiss}>
            {t("取消", "Cancel")}
          </Button>
          <Button variant="outline" disabled={clearing} onClick={() => void launchAnyway()}>
            <Play size={14} />
            {t("不清空，直接启动", "Launch without clearing")}
          </Button>
          <Button disabled={clearing} onClick={() => void clearAndLaunch()}>
            {clearing ? <LoaderCircle size={14} className="animate-spin" /> : <Trash2 size={14} />}
            {clearing ? t("正在清空显存…", "Clearing VRAM…") : t("清空外部显存并启动", "Clear external VRAM & launch")}
          </Button>
        </>
      }
    >
      <div className="oc-vram-modal-body">
        <div className="oc-vram-warn-banner">
          <AlertTriangle size={16} />
          <span>
            {t(
              "仅释放下方列出的外部计算进程，不会关闭系统桌面服务。",
              "Only the external compute processes listed below will be stopped; desktop display services are protected.",
            )}
          </span>
        </div>
        <div className="oc-vram-proc-list">
          {externalProcs.map((proc) => (
            <ProcessRow key={proc.pid} proc={proc} />
          ))}
        </div>
        <ErrorNotice error={clearError} />
      </div>
    </Modal>
  );

  return { runWithVramCheck, vramModal };
}
