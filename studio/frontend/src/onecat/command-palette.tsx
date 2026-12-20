// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useNavigate } from "@tanstack/react-router";
import { Dialog } from "radix-ui";
import {
  Boxes,
  Command,
  CornerDownLeft,
  Gauge,
  MessageSquare,
  Monitor,
  Moon,
  RefreshCw,
  Search,
  Server,
  Settings,
  Sparkles,
  SquarePen,
  Sun,
  Workflow,
} from "lucide-react";
import { toast } from "sonner";
import { mutation, useQuery, type Profile, type Thread } from "./api";
import { useText } from "./common";
import { applyTheme } from "./settings-page";
import { accelerationLabel, formatContextLen, modelLabel } from "./model-label";

type CommandItem = {
  id: string;
  group: string;
  title: string;
  subtitle?: string;
  keywords?: string;
  icon: ReactNode;
  run: () => void | Promise<void>;
};

export function CommandPalette({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const t = useText();
  const navigate = useNavigate();
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);

  const { data: threads } = useQuery<{ items: Thread[] }>(
    open ? "/api/chat/threads" : null,
  );
  const { data: profiles } = useQuery<{ items: Profile[] }>(
    open ? "/api/profiles" : null,
  );

  // Global Cmd+K / Ctrl+K shortcut
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        onOpenChange(!open);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onOpenChange]);

  useEffect(() => {
    if (open) {
      setQuery("");
      setSelected(0);
      requestAnimationFrame(() => inputRef.current?.focus());
    }
  }, [open]);

  const setThemeQuick = async (theme: "system" | "light" | "dark") => {
    applyTheme(theme);
    localStorage.setItem("onecat_theme", theme);
    try {
      await mutation("/api/settings", { theme }, "PUT");
    } catch {
      /* Applied locally even if request fails */
    }
  };

  const items = useMemo<CommandItem[]>(() => {
    const navGroup = t("快速跳转", "Navigate");
    const actionGroup = t("快捷操作", "Quick actions");
    const modelGroup = t("切换模型预设", "Load model profile");
    const chatGroup = t("最近对话", "Recent chats");

    const base: CommandItem[] = [
      {
        id: "action-new-chat",
        group: actionGroup,
        title: t("新建对话", "New chat"),
        subtitle: t("开启一轮全新会话", "Start a fresh conversation"),
        keywords: "new chat 新建 对话",
        icon: <SquarePen size={16} />,
        run: () => {
          void navigate({ to: "/chat", search: { thread: undefined } });
        },
      },
      {
        id: "action-check-ota",
        group: actionGroup,
        title: t("检查系统更新（Studio + 推理引擎）", "Check system updates"),
        subtitle: t("跳转软件更新中心检测最新版本", "Open Software Update center"),
        keywords: "ota update 升级 更新 版本",
        icon: <RefreshCw size={16} />,
        run: () => {
          void navigate({ to: "/settings" });
        },
      },
      {
        id: "theme-dark",
        group: actionGroup,
        title: t("切换为深色外观", "Switch to Dark appearance"),
        keywords: "dark theme 深色 夜间 主题",
        icon: <Moon size={16} />,
        run: () => setThemeQuick("dark"),
      },
      {
        id: "theme-light",
        group: actionGroup,
        title: t("切换为浅色外观", "Switch to Light appearance"),
        keywords: "light theme 浅色 日间 主题",
        icon: <Sun size={16} />,
        run: () => setThemeQuick("light"),
      },
      {
        id: "theme-system",
        group: actionGroup,
        title: t("外观跟随系统", "Match system appearance"),
        keywords: "system theme 跟随系统 主题",
        icon: <Monitor size={16} />,
        run: () => setThemeQuick("system"),
      },
      {
        id: "nav-chat",
        group: navGroup,
        title: t("对话", "Chat"),
        keywords: "chat 对话 聊天",
        icon: <MessageSquare size={16} />,
        run: () => {
          void navigate({ to: "/chat", search: {} });
        },
      },
      {
        id: "nav-agent",
        group: navGroup,
        title: "Agent",
        subtitle: t("自主编程与任务代理", "Autonomous coding agent"),
        keywords: "agent 任务 代理",
        icon: <Sparkles size={16} />,
        run: () => {
          void navigate({ to: "/agent", search: {} });
        },
      },
      {
        id: "nav-creative",
        group: navGroup,
        title: t("创作工作台", "Creative workspace"),
        keywords: "creative canvas 创作 工作台",
        icon: <Workflow size={16} />,
        run: () => {
          void navigate({ to: "/creative" });
        },
      },
      {
        id: "nav-models",
        group: navGroup,
        title: t("模型库", "Models"),
        subtitle: t("发现、下载并配置本地大模型", "Browse, download, and configure models"),
        keywords: "models 模型库 inkling qwen muse glimmer mistral nemochonk loop dspark dflash",
        icon: <Boxes size={16} />,
        run: () => {
          void navigate({ to: "/models" });
        },
      },
      {
        id: "nav-performance",
        group: navGroup,
        title: t("性能与能效", "Performance"),
        subtitle: t("实时功率、生成速度与 GPU 遥测", "Live wattage, tok/s, and GPU telemetry"),
        keywords: "performance gpu 性能 功率 显存",
        icon: <Gauge size={16} />,
        run: () => {
          void navigate({ to: "/performance" });
        },
      },
      {
        id: "nav-service",
        group: navGroup,
        title: t("服务与 API", "Service & API"),
        subtitle: t("API 密钥、一键接入与在线测速", "API keys, quick-connect, and benchmark"),
        keywords: "service api 服务 测速 密钥",
        icon: <Server size={16} />,
        run: () => {
          void navigate({ to: "/service" });
        },
      },
      {
        id: "nav-settings",
        group: navGroup,
        title: t("设置与软件更新", "Settings & Updates"),
        keywords: "settings 设置 更新",
        icon: <Settings size={16} />,
        run: () => {
          void navigate({ to: "/settings" });
        },
      },
    ];

    for (const prof of (profiles?.items || []).slice(0, 6)) {
      const accel = accelerationLabel(prof);
      const pleLabel =
        prof.ple_offload === "disk"
          ? t("PLE 硬盘", "PLE disk")
          : prof.ple_offload === "ram"
            ? t("PLE 内存", "PLE RAM")
            : "";
      const displayTitle = prof.name || modelLabel(prof);
      base.push({
        id: `profile-${prof.id}`,
        group: modelGroup,
        title: displayTitle,
        subtitle: [
          `TP${prof.tensor_parallel_size}`,
          formatContextLen(prof.max_model_len || 32768),
          accel,
          pleLabel,
        ]
          .filter(Boolean)
          .join(" · "),
        keywords: `${prof.name} ${prof.served_model_name || ""} ${accel} ${pleLabel} model load 切换模型`,
        icon: <Boxes size={16} />,
        run: async () => {
          try {
            await mutation("/api/inference/load", { profile_id: prof.id });
            toast.success(t(`正在加载 ${displayTitle}`, `Loading ${displayTitle}`));
            void navigate({ to: "/service" });
          } catch (err) {
            toast.error(String((err as Error).message || err));
          }
        },
      });
    }

    for (const thread of (threads?.items || []).slice(0, 6)) {
      base.push({
        id: `thread-${thread.id}`,
        group: chatGroup,
        title: thread.title || t("未命名对话", "Untitled chat"),
        keywords: `${thread.title || ""} chat history`,
        icon: <MessageSquare size={16} />,
        run: () => {
          void navigate({ to: "/chat", search: { thread: thread.id } });
        },
      });
    }

    return base;
  }, [navigate, profiles?.items, threads?.items, t]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return items;
    return items.filter((item) =>
      `${item.title} ${item.subtitle || ""} ${item.keywords || ""} ${item.group}`
        .toLowerCase()
        .includes(q),
    );
  }, [items, query]);

  useEffect(() => {
    setSelected(0);
  }, [query]);

  function execute(item?: CommandItem) {
    if (!item) return;
    onOpenChange(false);
    void item.run();
  }

  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="oc-kit-overlay" />
        <Dialog.Content
          className="oc-cmdk-dialog"
          aria-describedby={undefined}
          onKeyDown={(e) => {
            if (e.key === "ArrowDown") {
              e.preventDefault();
              setSelected((i) => (filtered.length ? (i + 1) % filtered.length : 0));
            } else if (e.key === "ArrowUp") {
              e.preventDefault();
              setSelected((i) =>
                filtered.length ? (i - 1 + filtered.length) % filtered.length : 0,
              );
            } else if (e.key === "Enter") {
              e.preventDefault();
              execute(filtered[selected]);
            }
          }}
        >
          <Dialog.Title className="sr-only">
            {t("快捷命令面板", "Command palette")}
          </Dialog.Title>
          <div className="oc-cmdk-input-row">
            <Search size={17} aria-hidden="true" />
            <input
              ref={inputRef}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder={t(
                "搜索页面、模型、历史对话或快捷操作…",
                "Search pages, models, chats, or actions…",
              )}
              aria-label={t("搜索命令", "Search commands")}
            />
            <kbd>ESC</kbd>
          </div>
          <div className="oc-cmdk-list" role="listbox">
            {filtered.length === 0 ? (
              <div className="oc-cmdk-empty">
                {t("没有匹配的命令或对话", "No matching commands or chats")}
              </div>
            ) : (
              filtered.map((item, idx) => {
                const showGroup = idx === 0 || filtered[idx - 1].group !== item.group;
                const active = idx === selected;
                return (
                  <div key={item.id}>
                    {showGroup && <div className="oc-cmdk-group">{item.group}</div>}
                    <button
                      type="button"
                      role="option"
                      aria-selected={active}
                      className="oc-cmdk-item"
                      data-active={active || undefined}
                      onMouseEnter={() => setSelected(idx)}
                      onClick={() => execute(item)}
                    >
                      <span className="oc-cmdk-icon">{item.icon}</span>
                      <span className="oc-cmdk-copy">
                        <strong>{item.title}</strong>
                        {item.subtitle && <small>{item.subtitle}</small>}
                      </span>
                      {active && <CornerDownLeft size={14} className="oc-cmdk-enter" />}
                    </button>
                  </div>
                );
              })
            )}
          </div>
          <div className="oc-cmdk-footer">
            <span>
              <Command size={12} aria-hidden="true" />K {t("随时唤出", "anywhere")}
            </span>
            <span>↑↓ {t("选择", "Navigate")} · ↵ {t("执行", "Run")}</span>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
