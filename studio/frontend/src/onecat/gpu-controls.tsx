// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  KeyRound,
  LoaderCircle,
  RefreshCw,
  ShieldCheck,
  SlidersHorizontal,
} from "lucide-react";
import { toast } from "sonner";
import { Button, Input } from "@/onecat/ui";
import { Action, ErrorNotice, Field, Modal, useText } from "./common";
import { mutation, refreshData, useQuery } from "./api";

type Board = {
  uuid: string;
  index: number;
  name: string | null;
  memory_total_mib: number | null;
  compute_capability: number[] | null;
  bound: boolean;
};

type Stage =
  | "unsupported"
  | "no_gpus"
  | "authorizing"
  | "ready"
  | "upgrade"
  | "changed"
  | "unbound"
  | "manual";

type Control = {
  bundled: boolean;
  installed: boolean;
  available: boolean;
  upgrade_required?: boolean;
  protocol: number;
  required_protocol: number;
  gpu_count: number;
  allowed_gpu_count: number;
  restricted: boolean;
  binding_mode?: string | null;
  missing_gpu_count: number;
  hardware_changed: boolean;
  stale_profile_count?: number;
  stale_creative_count?: number;
  stale_policy_count?: number;
  stale_binding_count?: number;
  can_authorize: boolean;
  service_user?: string;
  user_in_sudo?: boolean;
  passwordless_sudo?: boolean;
  cli_authorize_command?: string;
  desktop_authorization: boolean;
  stage: Stage;
  diagnostic?: {
    reason:
      | "visible"
      | "pci_not_visible"
      | "driver_unbound"
      | "other_driver"
      | "access_denied"
      | "driver_not_loaded"
      | "driver_version_mismatch"
      | "nvml_error"
      | "gpu_inaccessible"
      | "driver_error"
      | "probe_unavailable";
    smi_gpu_count: number;
    pci_gpu_count?: number | null;
    gv100_count?: number;
    pci_drivers?: string[];
  };
  options: {
    all_gpus: number;
    compute_classes: { compute_capability: number[]; count: number; name: string }[];
  };
  devices: Board[];
  job?: { id: string; state: string; stage: string } | null;
  error?: string | null;
};

type Choice = "class" | "all" | "uuids";

const BINDING_STAGES: Stage[] = ["unbound", "changed"];

function classLabel(classes: { compute_capability: number[]; count: number; name: string }[]) {
  return classes.map((c) => `${c.count} × ${c.name}`).join(" / ");
}

function memory(mib: number | null) {
  return mib == null ? "—" : (mib / 1024).toFixed(0) + " GB";
}

export function GPUControls({
  compact = false,
  showWhen = "always",
}: {
  compact?: boolean;
  showWhen?: "always" | "ready" | "incomplete";
}) {
  const t = useText();
  const { data, error, refresh } = useQuery<Control>("/api/gpu/control", 2000);
  const [choice, setChoice] = useState<Choice | null>(null);
  const [picked, setPicked] = useState<string[]>([]);
  const [authOpen, setAuthOpen] = useState(false);
  const [sudoUser, setSudoUser] = useState("");
  const [customUserOpen, setCustomUserOpen] = useState(false);
  const [sudoPassword, setSudoPassword] = useState("");
  const [authBusy, setAuthBusy] = useState(false);
  const [authError, setAuthError] = useState("");
  const [rebinding, setRebinding] = useState(false);
  const [rebindBusy, setRebindBusy] = useState(false);
  const busy = !!data?.job || authBusy || rebindBusy;
  const stage = data?.stage;
  const choosing = data ? BINDING_STAGES.includes(data.stage) || (data.stage === "ready" && rebinding) : false;
  const mode: Choice = choice ?? (data?.binding_mode === "uuids" ? "all" : (data?.binding_mode as Choice)) ?? "all";
  const devices = data?.devices ?? [];
  const staleCount = data?.stale_binding_count ?? 0;
  const needsRebind = Boolean(
    data && (data.hardware_changed || staleCount > 0 || (data.gpu_count > 0 && data.allowed_gpu_count < data.gpu_count)),
  );
  if (showWhen === "ready" && stage !== "ready") return null;
  // The setup page owns the guided flow until GPU control actually works, so
  // the wizard is never hidden behind a collapsed section when it is needed.
  if (showWhen === "incomplete" && ((!data && !error) || (stage === "ready" && !needsRebind))) return null;

  const statusLabels: Record<Stage, string> = {
    unsupported: t("缺少控制组件", "Control component missing"),
    no_gpus: t("GPU 不可用", "GPUs unavailable"),
    authorizing: t("等待系统授权", "Awaiting authorization"),
    ready: t("已启用", "Enabled"),
    upgrade: t("待更新", "Update needed"),
    changed: t("绑定需检查", "Check GPU binding"),
    unbound: t("待绑定", "Not bound"),
    manual: t("需管理员授权", "Admin authorization needed"),
  };

  // The binding is a machine-independent class by default, so the same package
  // installs on any host and re-binds itself when the cards are replaced.
  const steps = [
    { key: "detect", label: t("检测显卡", "Detect GPUs"), done: !!data?.gpu_count },
    {
      key: "bind",
      label: t("选择绑定范围", "Choose binding"),
      done: stage === "ready",
      active: choosing,
    },
    {
      key: "authorize",
      label: t("系统授权", "System authorization"),
      done: stage === "ready",
      active: stage === "authorizing" || stage === "upgrade",
    },
    { key: "ready", label: t("完成", "Done"), done: stage === "ready" },
  ];

  return (
    <section className="oc-panel" aria-label={t("GPU 控制", "GPU controls")}>
      {!compact && (
        <div className="oc-row">
          <h2>{t("GPU 控制", "GPU controls")}</h2>
          <span className={stage === "ready" ? "oc-status-good" : "oc-muted"}>
            {stage
              ? statusLabels[stage]
              : error
                ? t("检测失败", "Detection failed")
                : t("检测中…", "Checking…")}
          </span>
        </div>
      )}
      {!!data?.gpu_count && (
        <div className="oc-steps">
          {steps.map((step, index) => (
            <span key={step.key} className={step.active ? "active" : undefined}>
              {step.done ? "✓ " : `${index + 1} · `}
              {step.label}
            </span>
          ))}
        </div>
      )}
      {renderBody()}
      <ErrorNotice error={error || (stage !== "no_gpus" ? data?.error : undefined) || undefined} />
      <Modal
        open={authOpen}
        onOpenChange={(open) => {
          if (authBusy) return;
          setAuthOpen(open);
          if (!open) {
            setSudoPassword("");
            setAuthError("");
          }
        }}
        title={t("服务器管理员 (sudo) 授权", "Server Administrator (sudo) Authorization")}
        description={t(
          "输入服务器管理员密码以一次性安装受限 GPU 控制助手（无需登录 SSH 终端）。密码仅用于本次授权，不会被保存或写入日志。",
          "Enter the server administrator password to install the bounded GPU helper once (no SSH needed). The password is never stored or logged.",
        )}
        footer={
          <div className="oc-actions">
            <Button
              type="button"
              variant="outline"
              disabled={authBusy}
              onClick={() => {
                setAuthOpen(false);
                setSudoPassword("");
                setAuthError("");
              }}
            >
              {t("取消", "Cancel")}
            </Button>
            <Button
              type="submit"
              form="oc-gpu-sudo-form"
              disabled={
                authBusy ||
                !sudoPassword ||
                (data?.user_in_sudo === false && !sudoUser.trim())
              }
            >
              {authBusy ? <LoaderCircle className="animate-spin" size={14} /> : <KeyRound size={14} />}
              {authBusy ? t("授权中…", "Authorizing…") : t("确认授权", "Authorize")}
            </Button>
          </div>
        }
      >
        <form
          id="oc-gpu-sudo-form"
          className="oc-spaced"
          onSubmit={async (event) => {
            event.preventDefault();
            if (authBusy || !sudoPassword) return;
            setAuthBusy(true);
            setAuthError("");
            try {
              await mutation("/api/gpu/control/authorize", {
                mode,
                uuids: mode === "uuids" ? picked : [],
                rebind: Boolean(data?.hardware_changed || rebinding || data?.stage === "ready"),
                sudo_password: sudoPassword,
                ...(sudoUser.trim() ? { sudo_user: sudoUser.trim() } : {}),
              });
              setSudoPassword("");
              setAuthOpen(false);
              setRebinding(false);
              refresh();
              refreshData();
              toast.success(t("显卡已重新绑定并完成授权", "GPUs rebound and authorized"));
            } catch (err) {
              setAuthError(String((err as Error).message || err));
            } finally {
              setAuthBusy(false);
            }
          }}
        >
          {data?.user_in_sudo !== false && !customUserOpen ? (
            <div className="oc-row" style={{ alignItems: "center", justifyContent: "space-between" }}>
              <span className="oc-muted" style={{ fontSize: 13 }}>
                {t("当前服务账号：", "Service user: ")}{" "}
                <strong>{data?.service_user || "current user"}</strong>
              </span>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={() => setCustomUserOpen(true)}
              >
                {t("使用其他管理员账号", "Use another admin user")}
              </Button>
            </div>
          ) : (
            <Field
              label={t("管理员用户名", "Administrator username")}
              hint={t(
                "填写服务器上拥有 sudo 权限的用户名（如 ubuntu、ymzx 或 root）。",
                "Enter a user with sudo privileges on this server (e.g. ubuntu or root).",
              )}
            >
              <Input
                type="text"
                autoComplete="username"
                placeholder={t("例如 ubuntu 或 root", "e.g. ubuntu or root")}
                value={sudoUser}
                onChange={(e) => setSudoUser(e.target.value)}
                disabled={authBusy}
              />
            </Field>
          )}
          <Field label={t("管理员 (sudo) 密码", "Administrator (sudo) password")}>
            <Input
              type="password"
              autoFocus
              autoComplete="current-password"
              placeholder={t("输入服务器 sudo 密码", "Enter server sudo password")}
              value={sudoPassword}
              onChange={(e) => setSudoPassword(e.target.value)}
              disabled={authBusy}
            />
          </Field>
          <ErrorNotice error={authError} />
        </form>
      </Modal>
    </section>
  );

  function renderBody() {
    if (!data) return null;
    if (data.stage === "unsupported")
      return (
        <p className="oc-muted">
          {t(
            "安装包缺少 GPU 控制组件，请更新 Studio 后再试。",
            "Update Studio to get the GPU control component, then try again.",
          )}
        </p>
      );
    if (data.stage === "no_gpus") return renderDiagnostic(data.diagnostic);
    if (data.stage === "ready" && !rebinding) {
      const modeLabel =
        data.binding_mode === "all"
          ? t("全部可控显卡", "All controllable GPUs")
          : data.binding_mode === "uuids"
            ? t("指定序列号", "Pinned UUIDs")
            : t("按架构绑定", "By architecture");
      return (
        <div className="oc-spaced">
          <div className="oc-row" style={{ justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
            <span className="oc-status-good oc-row" style={{ justifyContent: "flex-start", gap: 8 }}>
              <CheckCircle2 size={16} />
              {t(
                `已绑定 ${data.allowed_gpu_count} / ${data.gpu_count} 张显卡`,
                `${data.allowed_gpu_count} of ${data.gpu_count} GPUs bound`,
              )}
              <span className="oc-badge">{modeLabel}</span>
            </span>
            <div className="oc-actions">
              <Button
                type="button"
                variant={staleCount > 0 ? "default" : "outline"}
                size="sm"
                disabled={busy}
                onClick={async () => {
                  setRebindBusy(true);
                  try {
                    const res = await mutation<{
                      rebound?: number;
                      creative_rebound?: number;
                      stale_policies_removed?: number;
                      detected_gpu_count?: number;
                      warnings?: string[];
                    }>("/api/gpu/activate", { adapt_topology: true });
                    refresh();
                    refreshData();
                    const total =
                      (res?.rebound || 0) +
                      (res?.creative_rebound || 0) +
                      (res?.stale_policies_removed || 0);
                    if (res?.warnings?.length && total === 0) {
                      toast.warning(res.warnings[0]);
                    } else {
                      toast.success(
                        total > 0
                          ? t(
                              `已重新绑定本机显卡（更新 ${res?.rebound || 0} 个模型配置、${res?.creative_rebound || 0} 个创作服务、清理 ${res?.stale_policies_removed || 0} 条旧卡策略）`,
                              `Rebound local GPUs (${res?.rebound || 0} profiles, ${res?.creative_rebound || 0} creative services, ${res?.stale_policies_removed || 0} stale policies cleaned)`,
                            )
                          : t(
                              `本机 ${res?.detected_gpu_count ?? data.gpu_count} 张显卡绑定均已与当前设备一致`,
                              `All ${res?.detected_gpu_count ?? data.gpu_count} local GPUs are already in sync`,
                            ),
                      );
                    }
                  } catch (err) {
                    toast.error(String((err as Error).message || err));
                  } finally {
                    setRebindBusy(false);
                  }
                }}
              >
                {rebindBusy ? <LoaderCircle className="animate-spin" size={14} /> : <RefreshCw size={14} />}
                {t("重新绑定本机显卡", "Rebind local GPUs")}
              </Button>
              {data.bundled && data.can_authorize && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={busy}
                  onClick={() => {
                    setChoice(data.binding_mode === "uuids" ? "all" : ((data.binding_mode as Choice) || "all"));
                    setPicked(devices.filter((d) => d.bound).map((d) => d.uuid));
                    setRebinding(true);
                  }}
                >
                  <SlidersHorizontal size={14} />
                  {t("更改授权范围", "Change scope")}
                </Button>
              )}
            </div>
          </div>
          {bindingWarning()}
          {staleCount > 0 && (
            <p className="oc-status-warn oc-row" style={{ justifyContent: "flex-start", gap: 7 }}>
              <AlertTriangle size={15} />
              {t(
                `检测到 ${staleCount} 条配置仍绑定着其他机器或旧显卡的序列号（克隆盘 / 换卡常见情况），点击上方「重新绑定本机显卡」即可一键修复。`,
                `Detected ${staleCount} record(s) still pinned to GPUs from another machine or replaced cards. Click "Rebind local GPUs" above to repair.`,
              )}
            </p>
          )}
          {data.binding_mode === "uuids" && (
            <p className="oc-muted">
              {t(
                "当前按具体显卡序列号锁定；如需制作克隆盘分发或更换显卡，建议点击「更改授权范围」切换为「绑定全部显卡」或「按架构绑定」。",
                "Currently pinned to exact GPU serial numbers. For cloned disks or card swaps, switch to 'Bind every GPU' or 'Bind by architecture'.",
              )}
            </p>
          )}
          {devices.length > 0 && (
            <div className="oc-row" style={{ justifyContent: "flex-start", flexWrap: "wrap", gap: 6 }}>
              {devices.map((d) => (
                <span key={d.uuid} className={d.bound ? "oc-badge oc-badge-ready" : "oc-badge"}>
                  GPU {d.index} · {(d.name || "GPU").replace(/^NVIDIA\s+|Tesla\s+/i, "")} ({memory(d.memory_total_mib)})
                  {!d.bound ? t(" · 未授权", " · unbound") : ""}
                </span>
              ))}
            </div>
          )}
          <p className="oc-muted">
            {t(
              "在「性能与能效」切换功耗模式；克隆系统盘或更换显卡后，可随时在此一键重新绑定本地设备。",
              "Change power modes on the Performance page. Rebind local devices anytime after disk cloning or GPU replacement.",
            )}
          </p>
        </div>
      );
    }
    if (data.stage === "authorizing")
      return (
        <div className="oc-spaced">
          <span className="oc-muted oc-row" style={{ justifyContent: "flex-start", gap: 8 }}>
            <LoaderCircle className="animate-spin" size={16} />
            {t("正在等待系统授权…", "Waiting for system authorization…")}
          </span>
          <p className="oc-muted">{authorizationHint()}</p>
        </div>
      );
    if (data.stage === "manual")
      return (
        <div className="oc-spaced">
          <p className="oc-status-warn">
            {t(
              `已识别 ${data.gpu_count} 张 GPU。请让服务器管理员授权 GPU 控制。`,
              `Detected ${data.gpu_count} NVIDIA ${data.gpu_count === 1 ? "GPU" : "GPUs"}. Ask a server administrator to authorize GPU control.`,
            )}
          </p>
        </div>
      );

    // unbound / changed / upgrade: walk the operator through binding.
    return (
      <div className="oc-spaced">
        {bindingWarning()}
        {data.stage === "unbound" && (
          <p className="oc-muted">
            {data.diagnostic?.reason === "visible"
              ? t(
                  `nvidia-smi 识别到 ${data.diagnostic.smi_gpu_count} 张 GPU，Studio 尚需绑定和授权。`,
                  `nvidia-smi lists ${data.diagnostic.smi_gpu_count} GPU(s). Bind and authorize them for Studio.`,
                )
              : t(
                  `Studio 已识别 ${data.gpu_count} 张 GPU，请选择绑定范围并授权。`,
                  `Studio sees ${data.gpu_count} GPU(s). Choose a binding and authorize it.`,
                )}
          </p>
        )}
        {data.upgrade_required && (
          <p className="oc-muted">
            {t(
              "授权后安装新版 GPU 控制组件，沿用当前权限和功耗设置。",
              "Authorize the update to install the new GPU control component with your current permissions and power settings.",
            )}
          </p>
        )}
        {!data.upgrade_required && (
          <>
            <p className="oc-muted">
              {t(
                "选择 Studio 可以控制哪些显卡。推荐按架构范围绑定：换机器、换卡后无需重新配置。",
                "Choose which GPUs Studio may control. Binding by architecture is recommended: it survives changing machines and replacing cards.",
              )}
            </p>
            <div className="oc-gpu-choices">
              <Choice
                selected={mode === "class"}
                onSelect={() => setChoice("class")}
                title={t("按架构绑定（推荐）", "Bind by architecture (recommended)")}
                detail={
                  data.options.compute_classes.length
                    ? classLabel(data.options.compute_classes)
                    : t("本机全部计算卡", "Every compute GPU present")
                }
              />
              <Choice
                selected={mode === "all"}
                onSelect={() => setChoice("all")}
                title={t("绑定全部显卡", "Bind every GPU")}
                detail={t(
                  `${data.options.all_gpus} 张可控显卡`,
                  `${data.options.all_gpus} controllable GPUs`,
                )}
              />
              <Choice
                selected={mode === "uuids"}
                onSelect={() => {
                  setChoice("uuids");
                  if (!picked.length) setPicked(devices.map((d) => d.uuid));
                }}
                title={t("手动选择显卡", "Choose GPUs manually")}
                detail={t(
                  "指定具体序列号，换卡后需要重新绑定",
                  "Bind by serial number. Rebind after replacing a card.",
                )}
              />
            </div>
            {mode === "uuids" && (
              <div className="oc-gpu-choices">
                {devices.map((device) => (
                  <label className="oc-gpu-choice" key={device.uuid}>
                    <input
                      type="checkbox"
                      checked={picked.includes(device.uuid)}
                      onChange={(event) =>
                        setPicked((current) =>
                          event.target.checked
                            ? [...current, device.uuid]
                            : current.filter((value) => value !== device.uuid),
                        )
                      }
                    />
                    <span>
                      {t(`显卡 ${device.index}`, `GPU ${device.index}`)} · {device.name ?? "—"}
                      <small className="oc-muted">
                        {memory(device.memory_total_mib)}
                        {device.bound ? t(" · 已绑定", " · bound") : ""}
                      </small>
                    </span>
                  </label>
                ))}
              </div>
            )}
          </>
        )}
        <div className="oc-spaced">
          <div className="oc-actions">
            {data.passwordless_sudo ? (
              <Action
                disabled={busy || !data.bundled || !data.can_authorize || (mode === "uuids" && !picked.length)}
                run={async () => {
                  await mutation("/api/gpu/control/authorize", {
                    mode,
                    uuids: mode === "uuids" ? picked : [],
                    rebind: Boolean(data.hardware_changed || rebinding || data.stage === "ready"),
                  });
                  setRebinding(false);
                  refresh();
                  refreshData();
                }}
                success={t("显卡已重新绑定并完成授权", "GPUs rebound and authorized")}
              >
                {data.upgrade_required || rebinding ? <RefreshCw /> : <ShieldCheck />}
                {data.upgrade_required
                  ? t("更新 GPU 控制", "Update GPU controls")
                  : rebinding || data.stage === "changed"
                    ? t("重新绑定并授权", "Rebind and authorize")
                    : t("授权并启用", "Authorize and enable")}
              </Action>
            ) : (
              <Button
                type="button"
                disabled={busy || !data.bundled || !data.can_authorize || (mode === "uuids" && !picked.length)}
                onClick={() => {
                  setAuthError("");
                  setSudoPassword("");
                  setCustomUserOpen(data.user_in_sudo === false);
                  setAuthOpen(true);
                }}
              >
                {data.upgrade_required || rebinding ? <RefreshCw /> : <ShieldCheck />}
                {data.upgrade_required
                  ? t("更新 GPU 控制", "Update GPU controls")
                  : rebinding || data.stage === "changed"
                    ? t("重新绑定并授权", "Rebind and authorize")
                    : t("授权并启用", "Authorize and enable")}
              </Button>
            )}
            {rebinding && (
              <Button
                type="button"
                variant="outline"
                disabled={busy}
                onClick={() => setRebinding(false)}
              >
                {t("取消", "Cancel")}
              </Button>
            )}
          </div>
          <p className="oc-muted">{authorizationHint()}</p>
        </div>
      </div>
    );
  }

  function bindingWarning() {
    const missing = data?.missing_gpu_count;
    if (!missing) return null;
    return (
      <p className="oc-status-warn oc-row" style={{ justifyContent: "flex-start", gap: 7 }}>
        <AlertTriangle size={15} />
        {t(
          `Studio 当前无法读取原绑定的 ${missing} 张 GPU。换卡后可重新绑定。若没有换卡，请先检查驱动和 PCIe 连接。`,
          `Studio cannot read ${missing} previously bound GPU(s). Rebind after a card replacement. Otherwise, check the driver and PCIe connection first.`,
        )}
      </p>
    );
  }

  function renderDiagnostic(diagnostic: Control["diagnostic"]) {
    const pciCount = diagnostic?.pci_gpu_count ?? 0;
    const gv100Count = diagnostic?.gv100_count ?? 0;
    const drivers = diagnostic?.pci_drivers?.join(" / ") ?? "";
    const messages = {
      visible: t(
        `nvidia-smi 已识别到 ${diagnostic?.smi_gpu_count} 张 GPU。Studio 无法读取设备，请检查服务的 NVML 库和设备权限。`,
        `nvidia-smi detected ${diagnostic?.smi_gpu_count} GPUs. Studio cannot read them. Check the service's NVML library and device permissions.`,
      ),
      pci_not_visible: t(
        "PCIe 未识别到 NVIDIA GPU。请检查供电、插槽连接或 GPU 直通。",
        "PCIe did not detect an NVIDIA GPU. Check card power, slot connections or GPU passthrough.",
      ),
      driver_unbound: t(
        "这些 GPU 尚未绑定内核驱动。请检查 NVIDIA 驱动模块是否加载，以及设备是否初始化成功。",
        "These GPUs have no kernel driver bound. Check whether the NVIDIA driver is loaded and the devices initialized.",
      ),
      other_driver: t(
        `检测到由 ${drivers} 驱动接管的 GPU。请核对 GPU 直通配置和 NVIDIA 驱动绑定。`,
        `PCIe shows GPUs bound to ${drivers}. Check passthrough and the NVIDIA driver binding.`,
      ),
      access_denied: t(
        "nvidia-smi 报告访问受限。请检查 Studio 服务账号的设备权限或容器中的 GPU 设备映射。",
        "nvidia-smi reports insufficient access. Check the service account's device permissions or container GPU mapping.",
      ),
      driver_not_loaded: t(
        "nvidia-smi 报告 NVIDIA 驱动未加载。请检查驱动模块和初始化日志。",
        "nvidia-smi reports that the NVIDIA driver is not loaded. Check the driver module and its initialization logs.",
      ),
      driver_version_mismatch: t(
        "检测到系统更新了 NVIDIA 驱动，导致 NVML 库与运行中的内核模块版本不一致。无需重新绑定显卡，重启服务器（sudo reboot）即可恢复全部 GPU 与授权控制。",
        "System NVIDIA driver packages were updated while an older kernel module is still loaded (NVML/RM version mismatch). No rebinding is needed — reboot the server (sudo reboot) to restore all GPUs.",
      ),
      nvml_error: t(
        "nvidia-smi 无法使用 NVML。请核对 Studio 服务加载的 NVML 库与 NVIDIA 内核驱动版本。",
        "nvidia-smi cannot use NVML. Check that the service's NVML library matches the NVIDIA kernel driver.",
      ),
      gpu_inaccessible: t(
        "nvidia-smi 报告 GPU 不可访问。请检查内核日志中的 NVIDIA Xid 和 PCIe 错误。",
        "nvidia-smi reports an inaccessible GPU. Check kernel logs for NVIDIA Xid and PCIe errors.",
      ),
      driver_error: t(
        "nvidia-smi 未列出 NVIDIA GPU。请核对驱动初始化日志和设备权限。",
        "nvidia-smi did not list any NVIDIA GPUs. Check driver initialization logs and device permissions.",
      ),
      probe_unavailable: t(
        "当前无法确认 GPU 可用性。请在 Studio 服务运行的环境检查 nvidia-smi -L 和 lspci -nnk。",
        "GPU availability could not be determined. Check nvidia-smi -L and lspci -nnk in the Studio service environment.",
      ),
    };
    return (
      <div className="oc-spaced" role="status">
        {!!pciCount && (
          <p className="oc-muted">
            {gv100Count
              ? t(
                  `PCIe 已识别 ${pciCount} 张 NVIDIA GPU，其中 ${gv100Count} 张为 GV100。`,
                  `PCIe enumerated ${pciCount} NVIDIA GPU(s), including ${gv100Count} GV100 device(s).`,
                )
              : t(`PCIe 已识别 ${pciCount} 张 NVIDIA GPU。`, `PCIe enumerated ${pciCount} NVIDIA GPU(s).`)}
          </p>
        )}
        <p className="oc-status-warn">{messages[diagnostic?.reason ?? "probe_unavailable"]}</p>
      </div>
    );
  }

  function authorizationHint() {
    const cmd = data?.cli_authorize_command || "sudo onecat-studio authorize-gpu";
    return (
      <span>
        {t(
          "点击上方按钮可直接在浏览器中输入服务器 sudo 密码完成授权；也可在终端执行：",
          "Click above to enter your server sudo password in the browser, or run in SSH:",
        )}{" "}
        <code
          style={{
            userSelect: "all",
            padding: "2px 6px",
            borderRadius: 6,
            background: "var(--muted)",
            color: "var(--foreground)",
            fontSize: "0.9em",
          }}
        >
          {cmd}
        </code>
      </span>
    );
  }
}

function Choice({
  selected,
  onSelect,
  title,
  detail,
}: {
  selected: boolean;
  onSelect: () => void;
  title: string;
  detail: string;
}) {
  return (
    <label className="oc-gpu-choice">
      <input type="radio" checked={selected} onChange={onSelect} />
      <span>
        {title}
        <small className="oc-muted">{detail}</small>
      </span>
    </label>
  );
}
