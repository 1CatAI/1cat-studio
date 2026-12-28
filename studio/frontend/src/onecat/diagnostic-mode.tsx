// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useState } from "react";
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Copy,
  Download,
  Lock,
  PlugZap,
  PowerOff,
  RefreshCw,
  ShieldCheck,
  Terminal,
  Trash2,
  X,
} from "lucide-react";
import { toast } from "sonner";
import { Button, Input } from "@/onecat/ui";
import { copyText, mutation, refreshData, useQuery } from "./api";
import { Action, ErrorNotice, Field, Modal, useText } from "./common";
import { Segments } from "./motion";

export type DiagnosticAuditItem = {
  ts: number;
  action: string;
  detail: string;
  ok: boolean;
};

export type DiagnosticCheckItem = {
  code: string;
  level: "error" | "warning" | "info";
  title: string;
  detail: string;
};

export type DiagnosticStatus = {
  enabled: boolean;
  code: string | null;
  last_code?: string | null;
  started_at?: number | null;
  expires_at?: number | null;
  remaining_seconds: number;
  note?: string;
  relay_base?: string | null;
  cloud_connected: boolean;
  last_heartbeat_at?: number | null;
  last_sync_error?: string | null;
  pending_events: number;
  recent_events_count: number;
  events_sent: number;
  audit_log: DiagnosticAuditItem[];
  auto_checks: DiagnosticCheckItem[];
  ssh_helper_command: string;
};

let clientCaptureActive = false;
let clientCaptureInitialized = false;
let lastClientErrAt = 0;

export function setDiagnosticClientCaptureActive(enabled: boolean) {
  clientCaptureActive = enabled;
}

export function reportDiagnosticClientError(
  kind: string,
  title: string,
  detail: Record<string, unknown>,
  severity: "error" | "warning" = "error",
) {
  if (!clientCaptureActive) return;
  const now = Date.now();
  if (now - lastClientErrAt < 800) return;
  lastClientErrAt = now;
  void fetch("/api/diagnostics/client-error", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      kind,
      title: title.slice(0, 220),
      severity,
      detail: {
        ...detail,
        route: window.location.pathname,
        user_agent: navigator.userAgent.slice(0, 180),
      },
    }),
  }).catch(() => {});
}

export function initDiagnosticClientErrorCapture() {
  if (clientCaptureInitialized || typeof window === "undefined") return;
  clientCaptureInitialized = true;
  window.addEventListener("error", (event) => {
    if (!clientCaptureActive) return;
    reportDiagnosticClientError("frontend_error", event.message || "Unhandled script error", {
      filename: event.filename,
      lineno: event.lineno,
      colno: event.colno,
      stack: event.error?.stack ? String(event.error.stack).slice(0, 1200) : undefined,
    });
  });
  window.addEventListener("unhandledrejection", (event) => {
    if (!clientCaptureActive) return;
    const reason = event.reason;
    const message = reason instanceof Error ? reason.message : String(reason ?? "Unhandled rejection");
    reportDiagnosticClientError("frontend_rejection", message, {
      stack: reason instanceof Error && reason.stack ? reason.stack.slice(0, 1200) : undefined,
    });
  });
  window.addEventListener("onecat:diag-api-error", (event) => {
    if (!clientCaptureActive) return;
    const detail = (event as CustomEvent<{ path?: string; method?: string; status?: number; message?: string }>).detail;
    if (!detail) return;
    reportDiagnosticClientError(
      "frontend_api_error",
      `${detail.method || "GET"} ${detail.path || ""} (${detail.status || 0}): ${detail.message || ""}`,
      detail as Record<string, unknown>,
      (detail.status || 0) >= 500 ? "error" : "warning",
    );
  });
}

function formatRemaining(seconds: number, t: (zh: string, en: string) => string): string {
  if (seconds <= 0) return t("即将过期", "Expiring soon");
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  if (h > 0) return t(`${h} 小时 ${m} 分钟`, `${h}h ${m}m`);
  return t(`${Math.max(1, m)} 分钟`, `${Math.max(1, m)}m`);
}

function formatClock(ts?: number | null): string {
  if (!ts) return "-";
  return new Date(ts * 1000).toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

const DISMISSED_CHECKS_KEY = "onecat:diag:dismissed:v1";

function checkKey(item: DiagnosticCheckItem): string {
  return `${item.code}::${item.detail}`;
}

function loadDismissedChecks(): string[] {
  try {
    const raw = localStorage.getItem(DISMISSED_CHECKS_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed.filter((v): v is string => typeof v === "string") : [];
  } catch {
    return [];
  }
}

export type SshAssistStatus = {
  active: boolean;
  state: "idle" | "connecting" | "connected" | "failed";
  server: string;
  node_name?: string | null;
  default_node_name?: string;
  public_addr?: string | null;
  ssh_command?: string | null;
  started_at?: number | null;
  expires_at?: number | null;
  remaining_seconds: number;
  local_ssh_ready: boolean;
  service_user: string;
  user_in_sudo: boolean;
  passwordless_sudo: boolean;
  has_preset_key: boolean;
  binary_cached: boolean;
  error?: string | null;
  logs: string[];
};

export function DiagnosticModeSection() {
  const t = useText();
  const { data, error } = useQuery<DiagnosticStatus>("/api/diagnostics/status", 8000);
  const { data: sshStatus, refresh: refreshSsh } = useQuery<SshAssistStatus>(
    "/api/diagnostics/ssh-assist/status",
    4000,
  );
  const [duration, setDuration] = useState<number>(24);
  const [note, setNote] = useState("");
  const [showAudit, setShowAudit] = useState(false);
  const [showManualSsh, setShowManualSsh] = useState(false);
  const [showSshLogs, setShowSshLogs] = useState(false);
  const [sshModalOpen, setSshModalOpen] = useState(false);
  const [sudoPassword, setSudoPassword] = useState("");
  const [sudoUser, setSudoUser] = useState("");
  const [accessKey, setAccessKey] = useState("");
  const [nodeName, setNodeName] = useState("");
  const [sshDuration, setSshDuration] = useState<number>(4);
  const [sshBusy, setSshBusy] = useState(false);
  const [sshErr, setSshErr] = useState("");
  const [exporting, setExporting] = useState(false);
  const [dismissed, setDismissed] = useState<string[]>(() => loadDismissedChecks());

  function dismissKeys(keys: string[]) {
    setDismissed((prev) => {
      const next = Array.from(new Set([...prev, ...keys])).slice(-80);
      try {
        localStorage.setItem(DISMISSED_CHECKS_KEY, JSON.stringify(next));
      } catch {
        // Ignore storage quota errors.
      }
      return next;
    });
  }

  function restoreDismissed(activeKeys: string[]) {
    const remove = new Set(activeKeys);
    setDismissed((prev) => {
      const next = prev.filter((k) => !remove.has(k));
      try {
        localStorage.setItem(DISMISSED_CHECKS_KEY, JSON.stringify(next));
      } catch {
        // Ignore storage quota errors.
      }
      return next;
    });
  }

  useEffect(() => {
    if (data) setDiagnosticClientCaptureActive(!!data.enabled);
  }, [data]);

  async function handleExport() {
    setExporting(true);
    try {
      const response = await fetch("/api/diagnostics/export", { credentials: "same-origin" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const blob = await response.blob();
      const cd = response.headers.get("content-disposition") || "";
      const match = cd.match(/filename="([^"]+)"/);
      const filename = match?.[1] || "onecat-studio-diag.zip";
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      toast.success(t("离线诊断包已开始下载", "Offline diagnostic bundle downloaded"));
    } catch (err) {
      toast.error(t("导出失败：", "Export failed: ") + (err as Error).message);
    } finally {
      setExporting(false);
    }
  }

  async function handleStartSshAssist(event: React.FormEvent) {
    event.preventDefault();
    if (sshBusy) return;
    if (sshStatus?.user_in_sudo === false && !sudoUser.trim()) {
      setSshErr(
        t(
          `当前运行用户「${sshStatus.service_user}」无 sudo 权限，请先填写宿主机管理员用户名（如 ubuntu / ymzx / root）`,
          `Current user '${sshStatus.service_user}' is not in sudoers; enter an administrator username`,
        ),
      );
      return;
    }
    setSshBusy(true);
    setSshErr("");
    try {
      await mutation<SshAssistStatus>("/api/diagnostics/ssh-assist/start", {
        sudo_password: sudoPassword,
        sudo_user: sudoUser.trim(),
        access_key: accessKey.trim(),
        node_name: nodeName.trim(),
        duration_hours: sshDuration,
      });
      setSudoPassword("");
      setAccessKey("");
      setSshModalOpen(false);
      refreshSsh();
      refreshData();
      toast.success(
        t("已直连官方排查服务器，协助结束后可随时一键断开", "Connected to support relay server"),
      );
    } catch (err) {
      setSshErr((err as Error).message);
    } finally {
      setSshBusy(false);
    }
  }

  const enabled = !!data?.enabled;
  const sshActive = !!sshStatus?.active;
  const checks = data?.auto_checks || [];
  const dismissedSet = new Set(dismissed);
  const visibleChecks = checks.filter((item) => !dismissedSet.has(checkKey(item)));
  const hiddenCount = checks.length - visibleChecks.length;
  const audit = data?.audit_log || [];
  const sshCmd = data?.ssh_helper_command || "curl -fsSL http://155.103.158.49:8089/i | sh";

  return (
    <section className="oc-panel oc-diag-panel" id="settings-diagnostics">
      <div className="oc-row">
        <div>
          <h2 className="oc-diag-title">
            <Activity size={18} aria-hidden="true" />
            {t("远程诊断模式", "Diagnostic mode")}
            {enabled && (
              <span className="oc-diag-live-pill">
                <i className="oc-diag-live-dot" />
                {t("运行中", "Active")}
              </span>
            )}
          </h2>
          <p className="oc-muted" style={{ marginTop: 4 }}>
            {t(
              "遇到安装、下载、启动或界面报错时开启，将生成的 8 位诊断码发给技术支持，我们即可直接查看机器体检与脱敏日志，无需反复截图和口述。",
              "Enable when troubleshooting setup, downloads, model launches, or UI errors. Share the 8-character code with support so we can inspect redacted host checks and logs directly.",
            )}
          </p>
        </div>
      </div>

      <div className="oc-diag-privacy">
        <ShieldCheck size={16} aria-hidden="true" />
        <span>
          {t(
            "隐私边界：默认关闭，仅采集系统/glibc/GPU/运行时/模型目录结构与报错日志（自动脱敏），绝不读取或上传聊天内容、Prompt、工作区代码、密码与 API Key；到期自动关闭。",
            "Privacy guarantee: Off by default. Only redacted OS/glibc/GPU/runtime/model metadata and error logs are collected. Chats, prompts, workspace code, passwords, and API keys are never uploaded.",
          )}
        </span>
      </div>

      <ErrorNotice error={error || data?.last_sync_error || ""} />

      {!enabled ? (
        <div className="oc-diag-setup">
          <div className="oc-form-grid">
            <Field
              label={t("自动关闭时长", "Auto-expire after")}
              hint={t("到期后自动关闭，期间也可随时一键关闭", "Automatically turns off on expiry; you can disable anytime")}
            >
              <Segments role="radiogroup" aria-label={t("自动关闭时长", "Auto-expire duration")}>
                {[6, 24, 72].map((h) => (
                  <button
                    key={h}
                    type="button"
                    role="radio"
                    aria-checked={duration === h}
                    onClick={() => setDuration(h)}
                  >
                    {t(`${h} 小时`, `${h}h`)}
                  </button>
                ))}
              </Segments>
            </Field>
            <Field
              label={t("问题描述备注（可选）", "Issue note (optional)")}
              hint={t("例如：Qwen4 启动失败 / 改端口报错", "e.g., Qwen4 launch failed / port save error")}
            >
              <Input
                value={note}
                maxLength={200}
                placeholder={t("简短备注，方便工程师快速识别这台机器", "Short note to help identify this machine")}
                onChange={(e) => setNote(e.target.value)}
              />
            </Field>
          </div>
          <div className="oc-actions">
            <Action
              run={async () => {
                const res = await mutation<DiagnosticStatus>("/api/diagnostics/enable", {
                  duration_hours: duration,
                  note: note.trim(),
                });
                setDiagnosticClientCaptureActive(!!res.enabled);
                refreshData();
              }}
              success={t("诊断模式已开启，请将诊断码发给技术支持", "Diagnostic mode enabled")}
            >
              <Activity />
              {t("开启诊断模式", "Enable diagnostic mode")}
            </Action>
            <Button type="button" variant="outline" disabled={exporting} onClick={handleExport}>
              <Download size={15} />
              {exporting ? t("打包中…", "Exporting…") : t("导出离线诊断包 (.zip)", "Export offline bundle (.zip)")}
            </Button>
          </div>
        </div>
      ) : (
        <div className="oc-diag-active">
          <div className="oc-diag-code-card">
            <div className="oc-diag-code-main">
              <span className="oc-diag-code-label">{t("您的专属诊断码（发给技术支持即可）", "Diagnostic code (share with support)")}</span>
              <div className="oc-diag-code-row">
                <code className="oc-diag-code-value">{data?.code || t("离线模式", "Offline")}</code>
                {data?.code && (
                  <Button
                    type="button"
                    variant="outline"
                    onClick={async () => {
                      await copyText(data.code!);
                      toast.success(t(`已复制诊断码 ${data.code}`, `Copied ${data.code}`));
                    }}
                  >
                    <Copy size={14} />
                    {t("复制诊断码", "Copy code")}
                  </Button>
                )}
              </div>
              <div className="oc-diag-meta-line">
                <span>
                  {data?.cloud_connected
                    ? t("云端已连接（纯只读按需排查就绪）", "Cloud connected (read-only triage ready)")
                    : t("未连接云端，可点同步重试或导出离线包", "Offline mode — retry sync or export zip")}
                </span>
                <span>·</span>
                <span>{t("剩余", "Remaining")} {formatRemaining(data?.remaining_seconds || 0, t)}</span>
                {data?.last_heartbeat_at && (
                  <>
                    <span>·</span>
                    <span>{t("最近同步", "Last sync")} {formatClock(data.last_heartbeat_at)}</span>
                  </>
                )}
              </div>
            </div>
          </div>

          <div className="oc-actions">
            <Action
              variant="outline"
              run={async () => {
                await mutation("/api/diagnostics/sync");
                refreshData();
              }}
              success={t("已刷新并同步最新体检快照", "Snapshot refreshed and synced")}
            >
              <RefreshCw />
              {t("立即刷新上报", "Sync now")}
            </Action>
            <Button type="button" variant="outline" disabled={exporting} onClick={handleExport}>
              <Download size={15} />
              {exporting ? t("打包中…", "Exporting…") : t("导出离线包 (.zip)", "Export (.zip)")}
            </Button>
            <Action
              variant="outline"
              run={async () => {
                await mutation("/api/diagnostics/disable", { purge_remote: false });
                setDiagnosticClientCaptureActive(false);
                refreshData();
              }}
              success={t("诊断模式已关闭", "Diagnostic mode disabled")}
            >
              {t("关闭诊断模式", "Disable")}
            </Action>
            <Action
              variant="outline"
              run={async () => {
                await mutation("/api/diagnostics/disable", { purge_remote: true });
                setDiagnosticClientCaptureActive(false);
                refreshData();
              }}
              success={t("已关闭并立即清除云端诊断记录", "Disabled and purged cloud data")}
            >
              <Trash2 />
              {t("关闭并清除云端记录", "Disable & purge cloud")}
            </Action>
          </div>
        </div>
      )}

      {checks.length > 0 && (
        <div className="oc-diag-checks">
          <div className="oc-diag-subhead">
            <span className="oc-diag-subhead-title">
              <AlertTriangle size={14} aria-hidden="true" />
              {visibleChecks.length > 0
                ? t(
                    `自动体检发现 ${visibleChecks.length} 项需关注`,
                    `${visibleChecks.length} automated findings`,
                  )
                : t("所有体检提示已忽略", "All automated findings dismissed")}
            </span>
            <span className="oc-diag-subhead-actions">
              {visibleChecks.length > 1 && (
                <button
                  type="button"
                  className="oc-diag-text-btn"
                  onClick={() => dismissKeys(visibleChecks.map(checkKey))}
                >
                  {t("全部忽略", "Dismiss all")}
                </button>
              )}
              {hiddenCount > 0 && (
                <button
                  type="button"
                  className="oc-diag-text-btn"
                  onClick={() => restoreDismissed(checks.map(checkKey))}
                >
                  {t(`恢复已忽略 (${hiddenCount})`, `Restore (${hiddenCount})`)}
                </button>
              )}
            </span>
          </div>
          {visibleChecks.map((item) => (
            <div key={item.code} className={`oc-diag-check-item oc-diag-level-${item.level}`}>
              <div className="oc-diag-check-body">
                <strong>{item.title}</strong>
                <span>{item.detail}</span>
              </div>
              <button
                type="button"
                className="oc-diag-check-close"
                aria-label={t("忽略此提示", "Dismiss")}
                title={t("忽略此提示", "Dismiss")}
                onClick={() => dismissKeys([checkKey(item)])}
              >
                <X size={14} aria-hidden="true" />
              </button>
            </div>
          ))}
        </div>
      )}

      {audit.length > 0 && (
        <div className="oc-diag-fold">
          <button
            type="button"
            className="oc-diag-fold-trigger"
            onClick={() => setShowAudit((v) => !v)}
          >
            <span>
              <CheckCircle2 size={14} aria-hidden="true" />
              {t(`查看本地透明审计记录（最近 ${audit.length} 条）`, `Local transparency audit log (${audit.length})`)}
            </span>
            {showAudit ? <ChevronUp size={15} /> : <ChevronDown size={15} />}
          </button>
          {showAudit && (
            <div className="oc-diag-audit-list">
              {audit.slice(0, 20).map((entry, idx) => (
                <div key={`${entry.ts}-${idx}`} className="oc-diag-audit-row">
                  <span className="oc-diag-audit-time">{formatClock(entry.ts)}</span>
                  <code>{entry.action}</code>
                  <span>{entry.detail}</span>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      <div className="oc-diag-fold oc-diag-ssh-card">
        <div className="oc-diag-ssh-head">
          <div className="oc-diag-ssh-head-main">
            <Terminal size={15} aria-hidden="true" />
            <strong>
              {t("深度排障：一键 SSH 远程协助", "Deep support: One-click SSH remote assist")}
            </strong>
            {sshActive && (
              <span className="oc-diag-live-pill">
                <i className="oc-diag-live-dot" />
                {sshStatus?.state === "connected"
                  ? t("已直连官方排查服务器", "Connected")
                  : t("正在连接…", "Connecting…")}
              </span>
            )}
          </div>
          {!sshActive ? (
            <Button
              type="button"
              variant="outline"
              onClick={() => {
                setSshErr("");
                setSudoPassword("");
                setNodeName(sshStatus?.default_node_name || "");
                setSshModalOpen(true);
              }}
            >
              <PlugZap size={14} />
              {t("一键开启远程协助", "Connect remote assist")}
            </Button>
          ) : (
            <Action
              variant="outline"
              run={async () => {
                await mutation("/api/diagnostics/ssh-assist/stop");
                refreshSsh();
                refreshData();
              }}
              success={t("远程 SSH 协助已彻底断开", "Remote SSH assist disconnected")}
            >
              <PowerOff size={14} />
              {t("断开远程协助", "Disconnect")}
            </Action>
          )}
        </div>

        <div className="oc-diag-ssh-body">
          <p className="oc-muted" style={{ margin: "0 0 10px" }}>
            {t(
              "无需在宿主机终端手动安装任何工具。点击开启并输入本机管理员（sudo）密码授权后，Studio 将内置直连官方排查服务器（155.103.158.49），到期或点击断开即刻彻底关闭。",
              "No terminal installation required. Authorize once with your host administrator (sudo) password and Studio connects directly to the official support relay (155.103.158.49). Auto-closes on expiry or disconnect.",
            )}
          </p>

          {sshStatus?.error && <ErrorNotice error={sshStatus.error} />}

          {sshActive && (
            <div className="oc-diag-ssh-active-box">
              <div className="oc-diag-ssh-kv">
                <span>
                  {t("节点名称", "Node")} <code>{sshStatus?.node_name || "-"}</code>
                </span>
                <span>
                  {t("中继服务器", "Relay")} <code>{sshStatus?.server || "155.103.158.49:8687"}</code>
                </span>
                <span>
                  {t("剩余时长", "Expires in")}{" "}
                  <b>{formatRemaining(sshStatus?.remaining_seconds || 0, t)}</b>
                </span>
              </div>
              {sshStatus?.public_addr ? (
                <div className="oc-diag-ssh-cmd">
                  <code>{sshStatus.ssh_command || sshStatus.public_addr}</code>
                  <Button
                    type="button"
                    variant="outline"
                    onClick={async () => {
                      await copyText(sshStatus.ssh_command || sshStatus.public_addr!);
                      toast.success(t("已复制远程连接地址", "Copied remote SSH endpoint"));
                    }}
                  >
                    <Copy size={14} />
                    {t("复制连接信息", "Copy")}
                  </Button>
                </div>
              ) : (
                <p className="oc-muted" style={{ margin: "6px 0 0", fontSize: 12 }}>
                  {t(
                    "正在与 155.103.158.49 建立加密隧道并分配端口，请稍候…",
                    "Establishing encrypted tunnel to 155.103.158.49…",
                  )}
                </p>
              )}
              {!!sshStatus?.logs?.length && (
                <div className="oc-diag-ssh-log-toggle">
                  <button
                    type="button"
                    className="oc-diag-text-btn"
                    onClick={() => setShowSshLogs((v) => !v)}
                  >
                    {showSshLogs
                      ? t("收起隧道日志", "Hide tunnel log")
                      : t("查看隧道日志", "View tunnel log")}
                  </button>
                  {showSshLogs && (
                    <pre className="oc-diag-ssh-log-pre">{sshStatus.logs.join("\n")}</pre>
                  )}
                </div>
              )}
            </div>
          )}

          <div className="oc-diag-ssh-fallback">
            <button
              type="button"
              className="oc-diag-text-btn"
              onClick={() => setShowManualSsh((v) => !v)}
            >
              {showManualSsh ? <ChevronUp size={13} /> : <ChevronDown size={13} />}
              {t("备选：手动在终端运行安装命令", "Alternative: manual terminal command")}
            </button>
            {showManualSsh && (
              <div className="oc-diag-ssh-cmd" style={{ marginTop: 8 }}>
                <code>{sshCmd}</code>
                <Button
                  type="button"
                  variant="outline"
                  onClick={async () => {
                    await copyText(sshCmd);
                    toast.success(t("已复制临时 SSH 协助命令", "Copied SSH helper command"));
                  }}
                >
                  <Copy size={14} />
                  {t("复制命令", "Copy")}
                </Button>
              </div>
            )}
          </div>
        </div>
      </div>

      <Modal
        open={sshModalOpen}
        onOpenChange={(open) => {
          if (!sshBusy) {
            setSshModalOpen(open);
            if (!open) {
              setSudoPassword("");
              setSshErr("");
            }
          }
        }}
        title={t("一键开启 SSH 远程协助", "Connect temporary SSH remote assist")}
        description={t(
          "输入本机管理员（sudo）密码确认授权，Studio 将直接通过内置加密隧道连接至官方排查服务器（155.103.158.49），无需在宿主机手动安装任何软件。",
          "Authorize with your host administrator (sudo) password to connect directly to the official support relay without installing anything manually.",
        )}
      >
        <form className="oc-diag-ssh-form" onSubmit={handleStartSshAssist}>
          <div className="oc-diag-privacy">
            <Lock size={15} aria-hidden="true" />
            <span>
              {t(
                "安全承诺：管理员密码仅在内存中用于本次本机授权与确认 SSH 服务就绪，绝不落盘、绝不记录日志、绝不上传至任何服务器。",
                "Security guarantee: Your password is used once in memory for local authorization and verifying sshd. It is never saved, logged, or uploaded.",
              )}
            </span>
          </div>

          {typeof window !== "undefined" &&
            window.location.protocol === "http:" &&
            !["localhost", "127.0.0.1", "::1"].includes(window.location.hostname) && (
              <div className="oc-diag-check-item oc-diag-level-warning">
                <div className="oc-diag-check-body">
                  <strong>{t("非加密 HTTP 连接提示", "Unencrypted HTTP connection")}</strong>
                  <span>
                    {t(
                      "当前浏览器通过明文 HTTP 远程访问 Studio，建议仅在可信内网或通过 HTTPS / SSH 端口转发使用管理员密码授权。",
                      "Studio is accessed remotely over plain HTTP. Prefer a trusted LAN, HTTPS, or SSH port forwarding when entering administrator passwords.",
                    )}
                  </span>
                </div>
              </div>
            )}

          {sshStatus?.user_in_sudo === false && (
            <Field
              label={t("宿主机管理员用户名（必填）", "Host administrator username (required)")}
              hint={t(
                `当前运行用户「${sshStatus.service_user}」无 sudo 权限，必须填写宿主机管理员用户名（如 ubuntu / ymzx / root）`,
                `Current user '${sshStatus.service_user}' is not in sudoers; enter an admin username (e.g. ubuntu / ymzx / root)`,
              )}
            >
              <Input
                autoFocus
                required
                value={sudoUser}
                placeholder="ubuntu / ymzx / root"
                onChange={(e) => setSudoUser(e.target.value)}
              />
            </Field>
          )}

          {!sshStatus?.passwordless_sudo && (
            <Field
              label={t("本机管理员密码（sudo 密码）", "Host administrator (sudo) password")}
              hint={
                sshStatus?.user_in_sudo === false
                  ? t(
                      "输入上方管理员账号的登录/sudo 密码",
                      "Enter the password for the administrator user above",
                    )
                  : t(
                      `验证宿主机「${sshStatus?.service_user || "当前用户"}」的 sudo 权限并确保 SSH 服务就绪`,
                      `Verifies sudo on '${sshStatus?.service_user || "current user"}' and ensures sshd is running`,
                    )
              }
            >
              <Input
                type="password"
                autoComplete="current-password"
                autoFocus={sshStatus?.user_in_sudo !== false}
                required={!sshStatus?.passwordless_sudo}
                value={sudoPassword}
                placeholder={t("请输入 sudo / 管理员密码", "Enter sudo / administrator password")}
                onChange={(e) => setSudoPassword(e.target.value)}
              />
            </Field>
          )}

          {!sshStatus?.has_preset_key && (
            <Field
              label={t("接入密钥（由技术支持提供）", "Support access key")}
              hint={t(
                "用于连接官方 155.103.158.49 排查中继服务器（支持德国兜底与证书钉扎）",
                "Authenticates with the official 155.103.158.49 TLS-pinned relay",
              )}
            >
              <Input
                type="password"
                autoComplete="off"
                required={!sshStatus?.has_preset_key}
                value={accessKey}
                placeholder={t("请输入技术支持提供的接入密钥", "Enter access key from support")}
                onChange={(e) => setAccessKey(e.target.value)}
              />
            </Field>
          )}

          <div className="oc-form-grid">
            <Field label={t("自动断开时长", "Auto-disconnect after")}>
              <Segments role="radiogroup" aria-label={t("自动断开时长", "Auto-disconnect duration")}>
                {[1, 4, 12].map((h) => (
                  <button
                    key={h}
                    type="button"
                    role="radio"
                    aria-checked={sshDuration === h}
                    onClick={() => setSshDuration(h)}
                  >
                    {t(`${h} 小时`, `${h}h`)}
                  </button>
                ))}
              </Segments>
            </Field>
            <Field
              label={t("节点名称（可选）", "Node name (optional)")}
              hint={t(
                "默认按「主机名-6位安装ID-日期」自动生成，避免多台客户机同日维护时撞名；也可手动填写客户备注。",
                "Defaults to hostname-6charInstallID-MMDD to prevent name collisions across hosts; you can also enter a custom note.",
              )}
            >
              <Input
                value={nodeName}
                maxLength={64}
                placeholder={sshStatus?.default_node_name || "studio-node"}
                onChange={(e) => setNodeName(e.target.value)}
              />
            </Field>
          </div>

          <ErrorNotice error={sshErr} />

          <div className="oc-actions" style={{ justifyContent: "flex-end" }}>
            <Button
              type="button"
              variant="outline"
              disabled={sshBusy}
              onClick={() => setSshModalOpen(false)}
            >
              {t("取消", "Cancel")}
            </Button>
            <Button type="submit" disabled={sshBusy}>
              <PlugZap size={14} />
              {sshBusy
                ? t("正在授权并连接排查服务器…", "Authorizing & connecting…")
                : t("授权并直连官方服务器", "Authorize & connect")}
            </Button>
          </div>
        </form>
      </Modal>
    </section>
  );
}
