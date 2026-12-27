// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { Component, createRef, memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEventHandler, type ReactNode } from "react";
import { Link, useNavigate, useSearch } from "@tanstack/react-router";
import { AnimatePresence, motion } from "motion/react";
import {
  ArrowDown,
  ArrowUp,
  Bot,
  Check,
  ChevronDown,
  Download,
  FileCode,
  FileDiff,
  FileEdit,
  FilePlus2,
  FileText,
  FolderOpen,
  GitBranch,
  Globe,
  ImagePlus,
  LoaderCircle,
  PanelLeftOpen,
  Play,
  Plus,
  RotateCcw,
  Search,
  ShieldCheck,
  Sparkles,
  Square,
  Terminal,
  Upload,
  Wrench,
  X,
} from "lucide-react";
import { Button, Input, Textarea } from "@/onecat/ui";
import { api, ApiError, copyText, mutation, newMessageId, refreshData, useQuery, type Message, type Thread, type DecodeAggregate } from "./api";
import { CopyButton, ErrorNotice, Field, Modal, format, useText } from "./common";
import { useBrowserState } from "./browser-state";
import { Markdown } from "./markdown";
import { PreviewBoundary } from "./preview-boundary";
import { type Artifact, artifacts, fileArtifact, previewArtifact } from "./artifacts";
import { MOTION, Phase, SPRING, useInterfaceMotion } from "./motion";
import { activeAgent, reduceAgent, latestAgentAnswer, agentItemText, type AgentTask, type AgentFileChange, type AgentItem, type Approval } from "./agent-state";
import { agentCommands, matchingAgentCommands, parseAgentCommand } from "./agent-commands";
import { ModelPicker, ThinkingToggle, thinkingEffort, type ThinkingSupport, type ThinkingEffort } from "./model-controls";
import { modelLabel } from "./model-label";
import { useSelectedModelAlias } from "./selected-model";
import { AgentStats, formatDuration } from "./agent-stats";
import { PreviewPanel } from "./preview-panel";
import { SubagentTree } from "./agent-swarm";
import { AgentProjectsModal, type AgentProject } from "./agent-projects-modal";
import { AgentSidebar } from "./agent-sidebar";

type EngineStatus = {
  installed: boolean;
  ready?: boolean;
  sandbox_ready?: boolean;
  sandbox_error?: string;
  error?: string;
  version: string;
  protocol?: string;
  upstream_commit?: string;
  capabilities?: Record<string, boolean>;
};
type AgentModelInfo = {
  instance_id?: string | null;
  profile_id?: string | null;
  ready: boolean;
  name?: string;
  label?: string;
  context_window?: number;
  tool_calling: boolean;
  vision_enabled?: boolean;
  max_num_seqs?: number;
  running_requests?: number;
  waiting_requests?: number;
  gpu_uuids?: string[];
  thinking?: ThinkingSupport;
};
type AgentStatus = EngineStatus & {
  desktop?: boolean;
  source: string;
  dsh?: EngineStatus;
  pi?: EngineStatus;
  engines?: { dsh?: EngineStatus; codex?: EngineStatus; pi?: EngineStatus };
  model: AgentModelInfo;
  models?: AgentModelInfo[];
};

// Mirror ChatComposerForm's FLIP glide when moving from welcome state to an active task.
class AgentComposerForm extends Component<
  {
    placement: "welcome" | "active";
    taskId?: string;
    motionEnabled: boolean;
    onSubmit: FormEventHandler<HTMLFormElement>;
    children: ReactNode;
  },
  {},
  DOMRect | null
> {
  private form = createRef<HTMLFormElement>();
  private flight?: Animation;

  getSnapshotBeforeUpdate(previous: { placement: "welcome" | "active"; taskId?: string; motionEnabled: boolean }) {
    const { placement, motionEnabled } = this.props;
    const transitioning = previous.placement !== placement;
    return motionEnabled && transitioning && this.form.current
      ? this.form.current.getBoundingClientRect()
      : null;
  }

  componentDidUpdate(_previous: unknown, _state: {}, start: DOMRect | null) {
    if (!start || !this.form.current) return;
    const form = this.form.current;
    this.flight?.cancel();
    const end = form.getBoundingClientRect();
    const dy = this.props.placement === "active" ? start.bottom - end.bottom : start.top - end.top;
    const dx = start.left - end.left;
    if (Math.abs(dx) < 1 && Math.abs(dy) < 1) return;
    this.flight = form.animate(
      [
        { transform: `translate(${dx}px, ${dy}px)` },
        { transform: "none" },
      ],
      {
        duration: this.props.placement === "active" ? 500 : 400,
        easing: "cubic-bezier(.38,.02,.20,1)",
      },
    );
  }

  componentWillUnmount() {
    this.flight?.cancel();
  }

  render() {
    return (
      <form className="oc-agent-composer" ref={this.form} onSubmit={this.props.onSubmit}>
        {this.props.children}
      </form>
    );
  }
}

function useAgentTask(id?: string) {
  const [task, setTask] = useState<AgentTask>();
  const [error, setError] = useState("");
  const [connected, setConnected] = useState(false);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const resume = (event: Event) => {
      if ((event as CustomEvent).detail === id) setRevision((value) => value + 1);
    };
    window.addEventListener("onecat:agent-resume", resume);
    return () => window.removeEventListener("onecat:agent-resume", resume);
  }, [id]);
  useEffect(() => {
    setTask((current) => (current?.id === id ? current : undefined));
    setError("");
    setConnected(false);
    if (!id) return;
    const events = new EventSource(`/api/agent/tasks/${id}/events`);
    const controller = new AbortController();
    let generation = 0;
    let frame = 0;
    let queuedUpdates: Parameters<typeof reduceAgent>[1][] = [];
    const flushUpdates = () => {
      frame = 0;
      if (!queuedUpdates.length) return;
      const batch = queuedUpdates;
      queuedUpdates = [];
      setTask((current) => batch.reduce<AgentTask | undefined>(reduceAgent, current));
    };
    events.onopen = () => {
      generation++;
      setConnected(true);
      setError("");
    };
    events.onmessage = (event) => {
      generation++;
      const update = JSON.parse(event.data);
      queuedUpdates.push(update);
      if (!frame) {
        frame = requestAnimationFrame(flushUpdates);
      }
      if (update.type === "snapshot" && !activeAgent(update.task?.state) && update.task?.settled !== false) {
        if (frame) {
          cancelAnimationFrame(frame);
          flushUpdates();
        }
        events.close();
      }
      refreshDataForFinish(update);
    };
    events.onerror = () => {
      setConnected(false);
      setError("reconnecting");
      const observed = ++generation;
      void api<AgentTask>(`/api/agent/tasks/${id}`, { signal: controller.signal })
        .then((current) => {
          if (controller.signal.aborted || generation !== observed) return;
          if (frame) {
            cancelAnimationFrame(frame);
            frame = 0;
          }
          queuedUpdates = [];
          setTask(current);
          if (!activeAgent(current.state) && current.settled !== false) {
            events.close();
            setError("");
          }
        })
        .catch((err) => {
          if (controller.signal.aborted || generation !== observed) return;
          if (err instanceof ApiError && [401, 403, 404].includes(err.status)) events.close();
          setError(err.message);
        });
    };
    return () => {
      if (frame) cancelAnimationFrame(frame);
      queuedUpdates = [];
      controller.abort();
      events.close();
    };
  }, [id, revision]);
  return { task: task?.id === id ? task : undefined, error, connected };
}

function refreshDataForFinish(update: { type: string; state?: string; settled?: boolean; task?: AgentTask }) {
  if (
    update.type === "changes" ||
    (update.type === "snapshot" && !activeAgent(update.task?.state) && update.task?.settled !== false) ||
    (update.type === "status" && !activeAgent(update.state) && update.settled !== false)
  ) {
    refreshData();
  }
}

function summarizeAgentChanges(changes?: AgentFileChange[]): AgentFileChange[] {
  if (!changes?.length) return [];
  const collapsed: AgentFileChange[] = [];
  const loose: AgentFileChange[] = [];
  const byDirAndKind = new Map<string, AgentFileChange[]>();
  for (const ch of changes) {
    if (ch.collapsed || ch.is_dir) {
      collapsed.push(ch);
      continue;
    }
    const slash = ch.path.indexOf("/");
    if (slash > 0 && (ch.kind === "added" || ch.kind === "deleted")) {
      const top = ch.path.slice(0, slash);
      const key = `${ch.kind}:${top}`;
      const list = byDirAndKind.get(key);
      if (list) list.push(ch);
      else byDirAndKind.set(key, [ch]);
    } else {
      loose.push(ch);
    }
  }
  const result: AgentFileChange[] = [...collapsed];
  for (const [key, list] of byDirAndKind.entries()) {
    const [kind, top] = key.split(":", 2);
    if (list.length >= 15) {
      result.push({
        path: `${top}/`,
        kind,
        is_dir: true,
        collapsed: true,
        file_count: list.length,
        count_capped: list.length >= 2000,
        reason: kind === "added" ? "bulk_dir" : "bulk_delete",
      });
    } else {
      loose.push(...list);
    }
  }
  return [...result, ...loose];
}

function formatChangeLabel(change: AgentFileChange, t: (zh: string, en: string) => string): string {
  if (change.collapsed || change.is_dir) {
    const count = change.file_count ?? 0;
    const countText = count > 0 ? `${count.toLocaleString()}${change.count_capped ? "+" : ""}` : "";
    if (change.reason === "cloned_repo") {
      return countText ? t(`拉取仓库 · ${countText} 个文件`, `Cloned repo · ${countText} files`) : t("拉取仓库", "Cloned repo");
    }
    if (change.reason === "removed_repo") {
      return countText ? t(`移除仓库 · ${countText} 个文件`, `Removed repo · ${countText} files`) : t("移除仓库", "Removed repo");
    }
    if (change.reason === "bulk_dir") {
      return countText ? t(`批量新增 · ${countText} 个文件`, `Bulk added · ${countText} files`) : t("批量新增", "Bulk added");
    }
    if (change.reason === "bulk_delete") {
      return countText ? t(`批量删除 · ${countText} 个文件`, `Bulk deleted · ${countText} files`) : t("批量删除", "Bulk deleted");
    }
    if (change.reason === "bulk_files") {
      return change.kind === "deleted"
        ? t(`其余 ${countText} 个已删除文件`, `${countText} more deleted files`)
        : t(`其余 ${countText} 个新增文件`, `${countText} more added files`);
    }
    return change.kind === "deleted" ? t("删除目录", "Deleted folder") : t("新增目录", "Added folder");
  }
  return change.kind === "added" ? t("新增", "Added") : change.kind === "deleted" ? t("删除", "Deleted") : t("修改", "Modified");
}

function label(state: string, t: (zh: string, en: string) => string) {
  const labels: Record<string, [string, string]> = {
    starting: ["正在启动引擎", "Starting engine"],
    running: ["深度求索中", "Working"],
    waiting: ["等待你的回复", "Waiting for you"],
    stopping: ["正在停止", "Stopping"],
    completed: ["任务完成", "Completed"],
    failed: ["执行遇到问题", "Task failed"],
    cancelled: ["已停止", "Stopped"],
    interrupted: ["可以继续", "Ready to resume"],
  };
  return labels[state] ? t(...labels[state]) : state;
}

const LEGACY_ATTACHMENT_RE =
  /\n*\s*(?:已粘贴并保存到工作区的图片文件（请使用 read_image 工具查看图片内容）：|Attached image files saved in workspace \(use read_image to inspect them\):)\n((?:- [^\n]+\n?)+)/g;

function parseUserAttachments(text?: string, explicit?: string[]): { text: string; attachments: string[] } {
  const paths: string[] = [];
  const addPath = (raw: string) => {
    const clean = raw.trim();
    if (clean && !paths.includes(clean)) paths.push(clean);
  };
  for (const p of explicit || []) addPath(p);
  let cleanText = text || "";
  cleanText = cleanText.replace(LEGACY_ATTACHMENT_RE, (_match, listBlock: string) => {
    for (const line of listBlock.split("\n")) {
      const m = line.match(/^-\s+(.+)$/);
      if (m) addPath(m[1]);
    }
    return "";
  });
  return { text: cleanText.trim(), attachments: paths };
}

function formatAttachmentName(path: string, t: (zh: string, en: string) => string) {
  const m = path.match(/\.onecat-attachments\/\d+-\d+-(.+)$/i);
  if (!m) return path.split("/").pop() || path;
  const name = m[1];
  if (/^paste-\d+-\d+\.[a-z0-9]+$/i.test(name)) {
    return t("粘贴的图片", "Pasted image");
  }
  return name;
}

function formatToolCommand(command: string | undefined, t: (zh: string, en: string) => string) {
  if (!command) return "";
  return command
    .replace(/^read_image\s*·\s*/i, "")
    .replace(/\.onecat-attachments\/\d+-\d+-(?:paste-\d+-\d+\.[a-z0-9]+|([^\s]+))/gi, (_m, customName) =>
      customName || t("粘贴的图片", "Pasted image"),
    );
}

function classifyTool(toolName?: string, command?: string) {
  const raw = `${toolName || ""} ${command || ""}`.toLowerCase();
  if (/\b(bash|pwsh|sh|shell|terminal|exec)\b/.test(toolName?.toLowerCase() || "") || raw.startsWith("bash ")) {
    return { kind: "bash" as const, zh: "执行命令", en: "Run command", activeZh: "正在运行命令", activeEn: "Running command" };
  }
  if (/\bread_image\b/.test(raw)) {
    return { kind: "image" as const, zh: "查看图片", en: "View image", activeZh: "正在查看图片", activeEn: "Viewing image" };
  }
  if (/\bread\b/.test(toolName?.toLowerCase() || "")) {
    return { kind: "read" as const, zh: "读取文件", en: "Read file", activeZh: "正在读取文件", activeEn: "Reading file" };
  }
  if (/\b(write)\b/.test(toolName?.toLowerCase() || "")) {
    return { kind: "write" as const, zh: "写入文件", en: "Write file", activeZh: "正在写入文件", activeEn: "Writing file" };
  }
  if (/\b(edit|str_replace|patch)\b/.test(toolName?.toLowerCase() || "")) {
    return { kind: "edit" as const, zh: "编辑文件", en: "Edit file", activeZh: "正在编辑文件", activeEn: "Editing file" };
  }
  if (/\b(grep|glob|search|find)\b/.test(toolName?.toLowerCase() || "")) {
    return { kind: "search" as const, zh: "搜索代码", en: "Search code", activeZh: "正在搜索代码", activeEn: "Searching code" };
  }
  if (/\b(web_search|web_fetch|web|fetch)\b/.test(toolName?.toLowerCase() || "")) {
    return { kind: "web" as const, zh: "检索网页", en: "Web lookup", activeZh: "正在检索网页", activeEn: "Fetching web" };
  }
  return { kind: "bash" as const, zh: "执行命令", en: "Run tool", activeZh: "正在调用工具", activeEn: "Running tool" };
}

function livePhaseText(
  task: AgentTask | undefined,
  optimistic: boolean,
  t: (zh: string, en: string) => string,
): string {
  if (optimistic && !task) return t("正在准备会话…", "Preparing session…");
  if (!task) return "";
  if (task.state === "starting") return t("正在连接模型…", "Connecting to model…");

  const activeTool = [...task.items].reverse().find((it) => it.type === "commandExecution" && !it.finished);
  if (activeTool) {
    const meta = classifyTool(activeTool.tool_name, activeTool.command);
    const cmdPreview = formatToolCommand(activeTool.command, t).trim();
    const shortCmd = cmdPreview.length > 52 ? cmdPreview.slice(0, 52) + "…" : cmdPreview;
    return shortCmd ? `${t(meta.activeZh, meta.activeEn)}：${shortCmd}` : `${t(meta.activeZh, meta.activeEn)}…`;
  }

  const last = task.items.at(-1);
  // When reasoning or answer text is already actively updating on screen, avoid showing a redundant pill banner.
  if (last && !last.finished && (last.type === "reasoning" || last.type === "agentMessage")) {
    return "";
  }
  if (task.live_phase?.kind === "answering") {
    return "";
  }
  if (task.live_phase?.kind === "tool_prep") {
    const meta = classifyTool(task.live_phase.tool);
    return t(`准备${meta.zh}…`, `Preparing ${meta.en}…`);
  }
  if (task.live_phase?.kind === "thinking") {
    return t("思考中…", "Thinking…");
  }
  if (!last || last.type === "userMessage" || last.type === "commandMessage") {
    return t("等待模型响应…", "Waiting for response…");
  }
  if (last.type === "commandExecution" && last.finished) {
    return t("正在处理工具结果…", "Processing tool output…");
  }
  return t("思考中…", "Thinking…");
}

const LiveElapsed = memo(function LiveElapsed({
  active,
  startedAt,
  durationMs,
}: {
  active: boolean;
  startedAt?: number | null;
  durationMs?: number | null;
}) {
  const live = useLiveClock(active && durationMs == null, startedAt);
  const sec = durationMs != null ? durationMs / 1000 : live;
  if (sec == null) return null;
  return <span className="oc-agent-card-time">{formatDuration(sec)}</span>;
});

function useLiveClock(active: boolean, startedAtSec?: number | null) {
  const [nowSec, setNowSec] = useState(() => Date.now() / 1000);
  useEffect(() => {
    if (!active) return;
    setNowSec(Date.now() / 1000);
    const id = window.setInterval(() => setNowSec(Date.now() / 1000), 100);
    return () => window.clearInterval(id);
  }, [active, startedAtSec]);
  if (!active || !startedAtSec) return null;
  return Math.max(0, nowSec - startedAtSec);
}

export function AgentHistory() {
  const t = useText();
  const { task: id } = useSearch({ strict: false }) as { task?: string };
  const [search, setSearch] = useBrowserState("onecat:agent-history-search", "");
  const [query, setQuery] = useState(search);
  const [offset, setOffset] = useState(0);
  useEffect(() => {
    const timer = setTimeout(() => {
      setQuery(search);
      setOffset(0);
    }, 200);
    return () => clearTimeout(timer);
  }, [search]);
  const { data, error } = useQuery<{ items: AgentTask[] }>(`/api/agent/tasks?q=${encodeURIComponent(query)}&offset=${offset}`, 8000);
  const filtered = data?.items;
  return (
    <div className="oc-agent-history">
      <div className="oc-history-heading">
        <span>{t("最近任务", "Recent tasks")}</span>
        <Button variant="ghost" size="icon-sm" asChild aria-label={t("新任务", "New task")}>
          <Link to="/agent">
            <Plus />
          </Link>
        </Button>
      </div>
      <Input
        className="oc-history-search"
        value={search}
        onChange={(event) => setSearch(event.target.value)}
        aria-label={t("搜索任务", "Search tasks")}
        placeholder={t("搜索任务…", "Search tasks…")}
      />
      <ErrorNotice error={error} />
      {filtered?.map((task) => (
        <Link key={task.id} to="/agent" search={{ task: task.id }} className={id === task.id ? "is-active" : ""}>
          {activeAgent(task.state) ? <LoaderCircle className="animate-spin" size={14} /> : <Bot size={14} />}
          <span>{task.title}</span>
        </Link>
      ))}
      {data && !filtered?.length && search && <p>{t("没有找到任务", "No matching tasks")}</p>}
      {data && !data.items.length && !search && <p>{t("任务和进展会保存在这里", "Your tasks and progress appear here")}</p>}
      {(offset > 0 || data?.items.length === 100) && (
        <div className="oc-actions">
          <Button size="sm" variant="ghost" disabled={offset === 0} onClick={() => setOffset((n) => Math.max(0, n - 100))}>
            {t("较新任务", "Newer tasks")}
          </Button>
          <Button size="sm" variant="ghost" disabled={data?.items.length !== 100} onClick={() => setOffset((n) => n + 100)}>
            {t("更早任务", "Older tasks")}
          </Button>
        </div>
      )}
    </div>
  );
}

export function AgentPage() {
  const t = useText();
  const navigate = useNavigate();
  const { enabled } = useInterfaceMotion();
  const { task: taskId, source } = useSearch({ strict: false }) as { task?: string; source?: string };
  const { task, error: connectionError } = useAgentTask(taskId);
  const { data: taskAggregate, error: aggregateError } = useQuery<DecodeAggregate>(
    task && activeAgent(task.state) && (task.engine === "dsh" || task.engine === "pi")
      ? `/api/requests/aggregate?window_s=2&agent_task_id=${encodeURIComponent(task.id)}`
      : null,
    1000,
  );
  const currentAggregate = aggregateError ? undefined : taskAggregate || task?.decode_aggregate;
  const { data: projects, error: projectsError } = useQuery<{ items: AgentProject[] }>("/api/agent/projects", 15000);
  const { data: status, error: statusError } = useQuery<AgentStatus>("/api/agent/status", 10000);
  const [selectedModelAlias, setSelectedModelAlias] = useSelectedModelAlias();
  const readyAgentModels = useMemo(
    () => (status?.models || []).filter((m) => m.ready && m.name),
    [status?.models],
  );
  const toolAgentModels = useMemo(
    () => readyAgentModels.filter((m) => m.tool_calling),
    [readyAgentModels],
  );
  const activeAgentModel: AgentModelInfo | undefined = useMemo(() => {
    if (readyAgentModels.length) {
      if (selectedModelAlias) {
        const picked = readyAgentModels.find((m) => m.name === selectedModelAlias);
        if (picked) return picked;
      }
      if (toolAgentModels.length) return toolAgentModels[0];
      return readyAgentModels[0];
    }
    return status?.model;
  }, [readyAgentModels, toolAgentModels, selectedModelAlias, status?.model]);
  const [selected, select] = useBrowserState("onecat:agent-project", "");
  const projectId = taskId ? task?.project_id || selected : selected;
  const project = projects?.items.find((p) => p.id === projectId);
  const pendingProjectDraft = useRef<{ id: string; text: string } | null>(null);
  useEffect(() => {
    if (task?.project_id) select(task.project_id);
  }, [task?.project_id, select]);

  const [thinking, setThinking] = useBrowserState<boolean | null>("onecat:agent-thinking:" + (taskId || projectId || "new"), null);
  const [effort, setEffort] = useBrowserState<ThinkingEffort | null>("onecat:agent-thinking-effort:" + (taskId || projectId || "new"), null);
  const effectiveThinking = activeAgentModel?.thinking?.supported
    ? activeAgentModel.thinking.required || (thinking ?? task?.thinking ?? true)
    : false;
  const selectedEffort = thinkingEffort(activeAgentModel?.thinking, effort || task?.thinking_effort);

  const scope = taskId || projectId || "new";
  const currentScope = useRef(scope);
  currentScope.current = scope;
  useEffect(() => {
    currentScope.current = scope;
    return () => {
      currentScope.current = "__unmounted__";
    };
  }, []);

  const [draft, setDraft] = useBrowserState("onecat:agent-draft:" + (taskId || projectId || "new"), "");
  useLayoutEffect(() => {
    const carry = pendingProjectDraft.current;
    if (carry && project?.id === carry.id && !taskId) {
      pendingProjectDraft.current = null;
      setDraft(carry.text);
    }
  }, [project?.id, taskId, setDraft]);

  const [submission, setSubmission] = useBrowserState<{ text: string; id: string } | null>("onecat:agent-submit:" + (taskId || projectId || "new"), null);
  const { data: sourceChat, error: sourceError } = useQuery<{ thread: Thread; messages: Message[] }>(
    source ? `/api/chat/threads/${source}` : null,
  );
  const [projectModal, setProjectModal] = useState<"manage" | "create" | null>(null);
  const [sidebarOpen, setSidebarOpen] = useBrowserState<boolean>("onecat:agent-sidebar-open", true);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [optimistic, setOptimistic] = useState<{
    prompt: string;
    startedAt: number;
    previewUrls?: string[];
  } | null>(null);
  const [lightboxImage, setLightboxImage] = useState<{ src: string; alt: string } | null>(null);

  useEffect(() => {
    const urls = optimistic?.previewUrls;
    if (!urls?.length) return;
    return () => {
      for (const u of urls) URL.revokeObjectURL(u);
    };
  }, [optimistic]);

  useEffect(() => {
    if (!lightboxImage) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setLightboxImage(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [lightboxImage]);
  const [uploadNotice, setUploadNotice] = useState("");
  const [notice, setNotice] = useState("");
  const [commandIndex, setCommandIndex] = useState(0);
  const [commandDismissed, setCommandDismissed] = useState(false);
  const [infoPanel, setInfoPanel] = useState<"status" | "help" | "history" | "permissions" | "model" | null>(null);
  const [permission, setPermission] = useState<"danger-full-access" | "workspace-write" | "read-only">("danger-full-access");
  const [mode, setMode] = useState<"default" | "plan">("default");
  const agentEngine = taskId ? task?.engine || "dsh" : "dsh";
  const collaboration = taskId && task?.engine === "pi" ? task.collaboration || "single" : "single";

  const permissionLabel = (value?: string) =>
    value === "read-only"
      ? t("只读", "Read only")
      : value === "workspace-write"
        ? t("项目写入", "Workspace write")
        : t("完全权限", "Full access");

  const input = useRef<HTMLTextAreaElement>(null);
  const permissionInput = useRef<HTMLSelectElement>(null);
  const commands = commandDismissed ? [] : matchingAgentCommands(draft);
  const selectedCommand = Math.min(commandIndex, Math.max(0, commands.length - 1));

  useEffect(() => {
    setPermission(task?.permission || "danger-full-access");
    setMode(task?.mode || "default");
  }, [taskId, task?.permission, task?.mode]);

  useLayoutEffect(() => {
    const el = input.current;
    if (el) {
      el.style.height = "auto";
      el.style.height = Math.min(el.scrollHeight, 180) + "px";
    }
  }, [draft]);

  useEffect(() => {
    setInfoPanel(null);
    setNotice("");
    setOptimistic(null);
  }, [taskId, projectId]);

  // Clear optimistic placeholder once real task items arrive or task settles/finishes.
  useEffect(() => {
    if (!optimistic || !task) return;
    if (
      task.items.some((it) => {
        if (it.type !== "userMessage" && it.type !== "commandMessage") return false;
        const parsed = parseUserAttachments(it.text, it.attachments);
        if (optimistic.prompt) {
          return parsed.text === optimistic.prompt || parsed.text.includes(optimistic.prompt);
        }
        return Boolean(optimistic.previewUrls?.length && parsed.attachments.length >= optimistic.previewUrls.length);
      }) ||
      (!activeAgent(task.state) && task.settled !== false)
    ) {
      setOptimistic(null);
    }
  }, [task?.items, task?.state, task?.settled, optimistic]);

  function chooseCommand(name: string) {
    setDraft(`/${name} `);
    setCommandDismissed(true);
    input.current?.focus();
  }

  const [panel, setPanel] = useState<"files" | "diff" | null>(null);
  const [filePath, setFilePath] = useState("");
  const [diffExpanded, setDiffExpanded] = useState(false);
  const [fileFilter, setFileFilter] = useState("");
  const [fileLimit, setFileLimit] = useState(200);
  useEffect(() => {
    setDiffExpanded(false);
  }, [taskId]);
  useEffect(() => {
    setFileFilter("");
    setFileLimit(200);
  }, [projectId]);
  const [preview, setPreview] = useState<Artifact>();
  const previewOrigin = useRef<{ item?: string; index?: number; path?: string } | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const imageInput = useRef<HTMLInputElement>(null);
  const [pastedImages, setPastedImages] = useState<{ id: string; file: File; previewUrl: string; name: string }[]>([]);
  const pastedImagesRef = useRef(pastedImages);
  pastedImagesRef.current = pastedImages;
  useEffect(() => {
    return () => {
      for (const img of pastedImagesRef.current) {
        URL.revokeObjectURL(img.previewUrl);
      }
    };
  }, []);
  const clearPastedImages = useCallback(() => {
    setPastedImages((prev) => {
      for (const img of prev) URL.revokeObjectURL(img.previewUrl);
      return [];
    });
  }, []);
  const addPastedImages = useCallback(
    (files: File[]) => {
      const allowed = new Set(["image/png", "image/jpeg", "image/webp", "image/gif"]);
      const valid: { id: string; file: File; previewUrl: string; name: string }[] = [];
      for (const file of files) {
        if (!allowed.has(file.type)) {
          setError(t("仅支持 PNG、JPEG、WebP 或 GIF 图片。", "Only PNG, JPEG, WebP, or GIF images are supported."));
          continue;
        }
        if (file.size > 10 * 1024 * 1024) {
          setError(t("单张图片不能超过 10 MiB。", "Each image must be at most 10 MiB."));
          continue;
        }
        const ext = file.type === "image/jpeg" ? "jpg" : file.type === "image/webp" ? "webp" : file.type === "image/gif" ? "gif" : "png";
        const baseName = file.name && file.name !== "image.png" ? file.name : `paste-${Date.now()}-${valid.length + 1}.${ext}`;
        const safeName = baseName.replace(/[^a-zA-Z0-9._-]/g, "_").slice(-80) || `paste-${Date.now()}.${ext}`;
        valid.push({
          id: newMessageId(),
          file,
          previewUrl: URL.createObjectURL(file),
          name: safeName,
        });
      }
      if (valid.length) {
        setError("");
        setPastedImages((prev) => [...prev, ...valid].slice(0, 8));
      }
    },
    [t],
  );
  const removePastedImage = useCallback((id: string) => {
    setPastedImages((prev) => {
      const target = prev.find((i) => i.id === id);
      if (target) URL.revokeObjectURL(target.previewUrl);
      return prev.filter((i) => i.id !== id);
    });
  }, []);
  const sending = useRef(false);
  const uploadController = useRef<AbortController | null>(null);
  useEffect(() => () => uploadController.current?.abort(), [scope]);
  const folderInput = useRef<HTMLInputElement>(null);
  const filesPanel = useRef<HTMLElement>(null);

  const running = activeAgent(task?.state) || task?.settled === false;
  const isActiveView = Boolean(taskId || optimistic);
  const canSteer = task?.state === "running" && task?.operation === "turn" && !!task.current_turn && task?.engine !== "dsh";

  const activeToolItem = running
    ? [...(task?.items || [])].reverse().find((it) => it.type === "commandExecution" && !it.finished)
    : undefined;
  const activeToolStartedAt = activeToolItem?.started_at ?? null;
  const turnClockStart = task?.turn_started_at ?? optimistic?.startedAt ?? null;
  const liveTurnElapsed = useLiveClock(running || !!optimistic, turnClockStart);

  const { data: files, error: filesError } = useQuery<{ items: { path: string; bytes: number }[]; truncated: boolean }>(
    projectId && panel === "files" ? `/api/agent/projects/${projectId}/files` : null,
    running ? 3000 : 0,
  );
  const filteredFiles = useMemo(() => {
    const items = files?.items || [];
    const q = fileFilter.trim().toLowerCase();
    return q ? items.filter((f) => f.path.toLowerCase().includes(q)) : items;
  }, [files?.items, fileFilter]);
  const visibleFiles = useMemo(() => filteredFiles.slice(0, fileLimit), [filteredFiles, fileLimit]);
  const rawDiff = task?.diff || "";
  const DIFF_PREVIEW_LIMIT = 80_000;
  const diffOverLimit = rawDiff.length > DIFF_PREVIEW_LIMIT;
  const displayedDiff = diffOverLimit && !diffExpanded ? rawDiff.slice(0, DIFF_PREVIEW_LIMIT) : rawDiff;
  const { data: file, error: fileError } = useQuery<{ path: string; text?: string; binary: boolean }>(
    projectId && filePath ? `/api/agent/projects/${projectId}/file?path=${encodeURIComponent(filePath)}` : null,
    running ? 2000 : 0,
  );

  const scroll = useRef<HTMLDivElement>(null);
  const bottom = useRef(true);
  const [following, setFollowing] = useState(true);
  const [showAllChanges, setShowAllChanges] = useState(false);
  const wasRunningRef = useRef(false);
  useEffect(() => {
    if (wasRunningRef.current && !running) {
      refreshData();
    }
    wasRunningRef.current = running;
  }, [running]);
  const summarizedChanges = useMemo(() => summarizeAgentChanges(task?.changes), [task?.changes]);
  const visibleChanges = useMemo(
    () => (showAllChanges ? summarizedChanges : summarizedChanges.slice(0, 12)),
    [summarizedChanges, showAllChanges],
  );
  const closePreview = useCallback(() => {
    previewOrigin.current = null;
    setPreview(undefined);
  }, []);
  const openPreview = useCallback((candidate: Artifact, item?: string) => {
    previewOrigin.current = { item, index: candidate.index };
    setPanel(null);
    setPreview(candidate);
  }, []);

  useEffect(() => {
    setPanel(null);
    setFilePath("");
    setShowAllChanges(false);
    previewOrigin.current = null;
    setPreview(undefined);
    setError("");
    setUploadNotice("");
    bottom.current = true;
    setFollowing(true);
  }, [taskId, projectId]);

  useEffect(() => {
    const origin = previewOrigin.current;
    if (!origin) return;
    let candidate: Artifact | undefined;
    if (origin.item) {
      const item = task?.items.find((item) => item.id === origin.item);
      if (item?.text) candidate = previewArtifact(artifacts(item.text), origin.index || 0);
    } else if (origin.path && file?.path === origin.path && file.text != null) {
      candidate = fileArtifact(origin.path, file.text);
    }
    if (candidate) {
      setPreview((current) =>
        current && (current.source !== candidate!.source || current.complete !== candidate!.complete) ? candidate : current,
      );
    }
  }, [task?.items, file?.text, file?.path]);

  useEffect(() => {
    if (pendingProjectDraft.current?.id === selected) return;
    if (projects && !projects.items.some((p) => p.id === selected)) select(projects.items[0]?.id || "");
  }, [projects?.items, selected, select]);

  useEffect(() => {
    if (!panel) return;
    const origin = document.activeElement;
    const frame = requestAnimationFrame(() => filesPanel.current?.focus({ preventScroll: true }));
    return () => {
      cancelAnimationFrame(frame);
      if (origin instanceof HTMLElement && origin.isConnected) origin.focus({ preventScroll: true });
    };
  }, [panel]);

  useEffect(() => {
    const element = scroll.current;
    if (!element) return;
    if (!isActiveView) {
      element.scrollTop = 0;
      return;
    }
    let frame = 0;
    const syncBottom = () => {
      if (
        bottom.current &&
        element.scrollHeight - element.scrollTop - element.clientHeight > 1
      ) {
        element.scrollTop = element.scrollHeight;
      }
    };
    const observer = new ResizeObserver(syncBottom);
    observer.observe(element);
    if (element.firstElementChild) observer.observe(element.firstElementChild);
    syncBottom();
    const tick = () => {
      syncBottom();
      frame = requestAnimationFrame(tick);
    };
    if (running) {
      frame = requestAnimationFrame(tick);
    }
    return () => {
      observer.disconnect();
      cancelAnimationFrame(frame);
    };
  }, [isActiveView, !!task, running]);

  const selectedRuntime =
    agentEngine === "dsh"
      ? status?.dsh || status?.engines?.dsh || status
      : agentEngine === "pi"
        ? status?.pi || status?.engines?.pi
        : status;
  const engineReady =
    !!selectedRuntime?.installed &&
    (agentEngine === "dsh"
      ? selectedRuntime.ready !== false
      : agentEngine === "pi"
        ? !!selectedRuntime.ready
        : !!status?.sandbox_ready);
  const reason = statusError
    ? t("暂时无法确认 Agent 状态，请稍后重试。", "Agent status is unavailable. Please try again shortly.")
    : !status
      ? t("正在检查 Agent…", "Checking Agent…")
      : !engineReady
        ? selectedRuntime?.error ||
          selectedRuntime?.sandbox_error ||
          t("DeepSeek Harness 运行环境不可用，请检查安装状态。", "DeepSeek Harness is unavailable. Check the runtime setup.")
        : !activeAgentModel?.ready
          ? t("请在输入框下方选择并启动模型。", "Choose and start a model below the input.")
          : !activeAgentModel?.tool_calling
            ? t("请在模型启动预设中启用工具调用。", "Enable tool calling in the model's launch profile.")
            : source && !taskId && !sourceChat
              ? sourceError || t("正在读取背景对话…", "Loading conversation context…")
              : "";
  const startHint = running
    ? ""
    : reason || (!project ? t("请在左上角新建或选择一个项目。", "Create or select a project at the top left.") : "");

  async function submit(text = draft) {
    const pendingImages = text === draft ? pastedImages : [];
    if (sending.current || (!text.trim() && !pendingImages.length)) return;
    let prompt = text.trim();
    let operation = "turn";
    const command = prompt ? parseAgentCommand(prompt) : null;
    setNotice("");
    try {
      if (prompt.startsWith("/")) {
        if (!command || !agentCommands.some(([name]) => name === command.name)) {
          throw new Error(t("此命令不可用。输入 /help 查看命令列表。", "This command is unavailable. Enter /help to see available commands."));
        }
        switch (command?.name) {
          case "help":
            setInfoPanel("help");
            setDraft("");
            return;
          case "status":
            setInfoPanel("status");
            setDraft("");
            return;
          case "model":
            setInfoPanel("model");
            setDraft("");
            return;
          case "permissions":
            if (running) throw new Error(t("请在本轮任务结束后更改权限。", "You can change permissions when this turn finishes."));
            if (command.argument) {
              if (!["danger-full-access", "workspace-write", "read-only"].includes(command.argument)) {
                throw new Error(
                  t(
                    "使用 /permissions danger-full-access、workspace-write 或 read-only",
                    "Use /permissions danger-full-access, workspace-write or read-only",
                  ),
                );
              }
              setPermission(command.argument as typeof permission);
            } else setInfoPanel("permissions");
            setDraft("");
            return;
          case "plan":
            if (running) throw new Error(t("请先停止当前任务，再切换模式。", "Stop the current task before switching modes."));
            setMode((current) => (current === "plan" ? "default" : "plan"));
            setDraft(command.argument);
            return;
          case "new":
            if (projectId) select(projectId);
            setDraft("");
            await navigate({ to: "/agent" });
            return;
          case "resume":
            setInfoPanel("history");
            setDraft("");
            return;
          case "diff":
            setPreview(undefined);
            setPanel("diff");
            setDraft("");
            return;
          case "mention":
            setPreview(undefined);
            setPanel("files");
            setDraft("");
            return;
          case "stop":
            if (taskId && running) await mutation(`/api/agent/tasks/${taskId}/cancel`);
            setDraft("");
            return;
          case "copy": {
            const answer = task && latestAgentAnswer(task.items);
            if (!answer) throw new Error(t("还没有可复制的回复。", "There is no response to copy yet."));
            await copyText(answer);
            setNotice(t("已复制最近回复", "Last response copied"));
            setDraft("");
            return;
          }
          case "export": {
            if (!task) throw new Error(t("请先打开一个任务。", "Open a task first."));
            const content = task.items.map((item) => `## ${item.type}\n\n${agentItemText(item)}`).join("\n\n");
            const url = URL.createObjectURL(new Blob([content], { type: "text/markdown;charset=utf-8" }));
            const link = document.createElement("a");
            link.href = url;
            link.download = `agent-${task.id}.md`;
            link.click();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
            setDraft("");
            return;
          }
          case "init":
            prompt =
              "Inspect this project and create or improve AGENTS.md with accurate project structure, development commands, and testing guidance. Verify commands from the actual files. " +
              command.argument;
            break;
          case "review":
          case "compact":
          case "skills":
            operation = command.name;
            prompt = command.argument || `/${command.name}`;
            break;
        }
      }
      if (!project || (running && !(canSteer && operation === "turn")) || (reason && operation !== "skills")) {
        throw new Error(reason || t("请先选择项目，并等待当前任务完成。", "Choose a project and wait for the current task to finish."));
      }
    } catch (e) {
      setError((e as Error).message);
      return;
    }

    sending.current = true;
    setBusy(true);
    setError("");
    const submittedPrompt = prompt;
    const optimisticPreviews = pendingImages.map((img) => URL.createObjectURL(img.file));
    setOptimistic({
      prompt: submittedPrompt,
      startedAt: Date.now() / 1000,
      ...(optimisticPreviews.length ? { previewUrls: optimisticPreviews } : {}),
    });
    setDraft((value) => (value === text ? "" : value));
    bottom.current = true;
    setFollowing(true);

    try {
      const uploadedImagePaths: string[] = [];
      if (pendingImages.length && projectId) {
        const stamp = Date.now();
        for (let idx = 0; idx < pendingImages.length; idx += 1) {
          const item = pendingImages[idx];
          const relPath = `.onecat-attachments/${stamp}-${idx + 1}-${item.name}`;
          const form = new FormData();
          form.append("file", item.file, item.name);
          await api(`/api/agent/projects/${projectId}/files?path=${encodeURIComponent(relPath)}`, {
            method: "POST",
            body: form,
          });
          uploadedImagePaths.push(relPath);
        }
        clearPastedImages();
      }
      if (!taskId && sourceChat && operation === "turn") {
        const context = sourceChat.messages
          .map((m) => `${m.role}: ${m.content.filter((p) => p.type === "text").map((p) => p.text || "").join("")}`)
          .join("\n\n");
        prompt = `${t("背景对话", "Conversation context")}:\n${context.slice(-32000)}\n\n${t("当前任务", "Task")}:\n${prompt}`;
      }
      const requestedThinking = effectiveThinking;
      const chosenModelName = activeAgentModel?.name || undefined;
      const chosenInstanceId = activeAgentModel?.instance_id || undefined;
      const identity = JSON.stringify({
        prompt,
        attachments: uploadedImagePaths,
        operation,
        permission,
        mode,
        engine: agentEngine,
        collaboration,
        thinking: requestedThinking,
        thinking_effort: selectedEffort,
        model: chosenModelName,
        turn: running ? task?.current_turn : undefined,
      });
      const requestId = submission?.text === identity ? submission.id : newMessageId();
      setSubmission({ text: identity, id: requestId });
      const result = running
        ? await mutation<AgentTask>(`/api/agent/tasks/${taskId}/steer`, {
            prompt,
            ...(uploadedImagePaths.length ? { attachments: uploadedImagePaths } : {}),
            request_id: requestId,
            turn_id: task?.current_turn,
          })
        : await mutation<AgentTask>(
            taskId ? `/api/agent/tasks/${taskId}/continue` : "/api/agent/tasks",
            taskId
              ? {
                  prompt,
                  ...(uploadedImagePaths.length ? { attachments: uploadedImagePaths } : {}),
                  request_id: requestId,
                  operation,
                  permission,
                  mode,
                  engine: agentEngine,
                  collaboration,
                  thinking: requestedThinking,
                  thinking_effort: selectedEffort,
                  ...(chosenModelName ? { model: chosenModelName } : {}),
                  ...(chosenInstanceId ? { instance_id: chosenInstanceId } : {}),
                }
              : {
                  prompt,
                  ...(uploadedImagePaths.length ? { attachments: uploadedImagePaths } : {}),
                  project_id: projectId,
                  request_id: requestId,
                  source_thread: source || null,
                  operation,
                  permission,
                  mode,
                  engine: agentEngine,
                  collaboration,
                  thinking: requestedThinking,
                  thinking_effort: selectedEffort,
                  ...(chosenModelName ? { model: chosenModelName } : {}),
                  ...(chosenInstanceId ? { instance_id: chosenInstanceId } : {}),
                },
          );
      setSubmission(null);
      refreshData();
      if (currentScope.current !== scope) return;
      bottom.current = true;
      setFollowing(true);
      if (result.id === taskId) {
        window.dispatchEvent(new CustomEvent("onecat:agent-resume", { detail: taskId }));
      } else {
        await navigate({ to: "/agent", search: { task: result.id } });
      }
      refreshData();
    } catch (e) {
      setOptimistic(null);
      if (currentScope.current === scope) {
        setDraft((cur) => cur || text);
        setError((e as Error).message);
      }
    } finally {
      sending.current = false;
      setBusy(false);
    }
  }

  async function upload(list: FileList | null) {
    if (!list || !projectId || running || busy) return;
    const abort = new AbortController();
    uploadController.current = abort;
    setBusy(true);
    setError("");
    setUploadNotice("");
    try {
      const excluded = new Set([".git", ".codex", "node_modules", ".venv", "__pycache__"]);
      const chosen = Array.from(list).filter(
        (file) => !(file.webkitRelativePath || file.name).split("/").some((part) => excluded.has(part)),
      );
      if (chosen.some((file) => file.size > 10 * 1024 * 1024)) {
        throw new Error(t("每个文件最多 10 MiB，请移除较大的文件后重试。", "Each file is limited to 10 MiB. Remove oversized files and retry."));
      }
      for (const file of chosen) {
        const form = new FormData();
        form.append("file", file);
        await api(`/api/agent/projects/${projectId}/files?path=${encodeURIComponent(file.webkitRelativePath || file.name)}`, {
          method: "POST",
          body: form,
          signal: abort.signal,
        });
        if (abort.signal.aborted) return;
      }
      if (currentScope.current !== scope) return;
      setUploadNotice(
        t(
          `已上传 ${chosen.length} 个文件${list.length > chosen.length ? `，跳过 ${list.length - chosen.length} 个环境或缓存文件` : ""}`,
          `Uploaded ${chosen.length} files${list.length > chosen.length ? `. Skipped ${list.length - chosen.length} environment or cache files` : ""}`,
        ),
      );
      setPanel("files");
      refreshData();
    } catch (e) {
      if (!abort.signal.aborted && currentScope.current === scope) setError((e as Error).message);
    } finally {
      if (uploadController.current === abort) uploadController.current = null;
      setBusy(false);
      if (fileInput.current) fileInput.current.value = "";
      if (folderInput.current) folderInput.current.value = "";
    }
  }

  function previewFile() {
    if (!file?.text || file.path !== filePath) return;
    const candidate = fileArtifact(filePath, file.text);
    if (candidate) {
      previewOrigin.current = { path: filePath };
      setPreview(candidate);
      setPanel(null);
    }
  }

  async function previewProjectFile(targetPath: string) {
    const pid = task?.project_id || projectId;
    if (!pid || !targetPath) return;
    setError("");
    try {
      const loaded = await api<{ path: string; text?: string; binary?: boolean }>(
        `/api/agent/projects/${pid}/file?path=${encodeURIComponent(targetPath)}`,
      );
      if (loaded.binary || typeof loaded.text !== "string") {
        setError(t("该文件不支持直接预览。", "This file cannot be previewed directly."));
        return;
      }
      const candidate = fileArtifact(targetPath, loaded.text);
      if (candidate) {
        setFilePath(targetPath);
        previewOrigin.current = { path: targetPath };
        setPreview(candidate);
        setPanel(null);
      }
    } catch (e) {
      setError((e as Error).message);
    }
  }

  function switchProject(nextId: string) {
    select(nextId);
    if (taskId) {
      void navigate({ to: "/agent" });
    }
  }

  const previewable = /\.(html?|svg|jsx|tsx|js|css)$/i.test(filePath);
  const directPreviewable = (path: string) => /\.(html?|svg|jsx|tsx)$/i.test(path);
  const mentionedPreviewPaths = useMemo(() => {
    if (!task || running) return [] as string[];
    const seen = new Set((task.changes || []).map((c) => c.path));
    const found: string[] = [];
    const regex = /`([^`\n]{1,240}\.(?:html?|svg))`/gi;
    for (const item of task.items || []) {
      if (item.type !== "agentMessage" || !item.text) continue;
      for (const match of item.text.matchAll(regex)) {
        const raw = match[1].trim().replace(/^\.\//, "");
        if (!raw || raw.startsWith("/") || raw.includes("..") || raw.includes("://")) continue;
        if (seen.has(raw)) continue;
        seen.add(raw);
        found.push(raw);
      }
    }
    return found.slice(0, 6);
  }, [task, running]);
  const phaseText = livePhaseText(task, Boolean(optimistic), t);
  const showLiveBanner = (running || Boolean(optimistic)) && Boolean(phaseText);

  return (
    <div className="oc-agent-workspace">
      <AgentSidebar
        open={sidebarOpen}
        onClose={() => setSidebarOpen(false)}
        projects={projects?.items || []}
        currentProjectId={projectId}
        currentTaskId={taskId}
        onNewSession={(pid) => {
          select(pid);
          setDraft("");
          void navigate({ to: "/agent" });
          requestAnimationFrame(() => input.current?.focus());
        }}
        onOpenCreateWorkspace={() => setProjectModal("create")}
        onOpenManageWorkspaces={() => setProjectModal("manage")}
        onDeletedTask={(deletedId) => {
          if (deletedId === taskId) {
            void navigate({ to: "/agent" });
          }
        }}
        onDeletedProject={(deletedPid) => {
          if (deletedPid === projectId) {
            const next = projects?.items.find((p) => p.id !== deletedPid)?.id || "";
            select(next);
            if (taskId) void navigate({ to: "/agent" });
          }
        }}
      />
      <div className={"oc-agent-main" + (!isActiveView ? " oc-agent-empty" : "")}>
        <div className="oc-agent-toolbar">
          <div className="oc-agent-project-select">
            {!sidebarOpen && (
              <Button
                size="icon-sm"
                variant="ghost"
                title={t("展开工作区侧边栏", "Open workspace sidebar")}
                aria-label={t("展开工作区侧边栏", "Open workspace sidebar")}
                onClick={() => setSidebarOpen(true)}
              >
                <PanelLeftOpen size={16} />
              </Button>
            )}
            {task ? (
              <div className="oc-agent-session-heading">
                <strong className="oc-agent-session-title" title={task.title}>
                  {task.title}
                </strong>
                {project && (
                  <button
                    type="button"
                    className="oc-agent-workspace-tag"
                    title={project.workspace || project.name}
                    onClick={() => setProjectModal("manage")}
                  >
                    <FolderOpen size={12} />
                    <span>{project.name}</span>
                  </button>
                )}
              </div>
            ) : (
              <>
                <div className="oc-agent-project-pill">
                  <FolderOpen size={15} />
                  <select
                    aria-label={t("Agent 工作区", "Agent workspace")}
                    value={projectId}
                    disabled={running || busy}
                    onChange={(e) => switchProject(e.target.value)}
                  >
                    <option value="">{t("选择工作区", "Select workspace")}</option>
                    {projects?.items.map((p) => (
                      <option value={p.id} key={p.id}>
                        {p.name}
                      </option>
                    ))}
                  </select>
                </div>
                <Button
                  size="icon-sm"
                  variant="ghost"
                  disabled={running || busy}
                  title={t("添加工作区", "Add workspace")}
                  aria-label={t("添加工作区", "Add workspace")}
                  onClick={() => setProjectModal("create")}
                >
                  <Plus size={16} />
                </Button>
              </>
            )}
          </div>
          <div className="oc-agent-toolbar-actions">
            <button
              type="button"
              className="oc-agent-engine-badge"
              data-ready={engineReady ? "true" : "false"}
              onClick={() => setInfoPanel("status")}
              title={t("查看 DeepSeek Harness 引擎与权限详情", "View DeepSeek Harness engine and permission details")}
            >
              <span className="oc-agent-engine-dot" aria-hidden="true" />
              <span>DeepSeek Harness</span>
              {selectedRuntime?.version && <small>{selectedRuntime.version}</small>}
            </button>
            <Button
              variant="ghost"
              size="sm"
              disabled={!project}
              onClick={() => {
                setPreview(undefined);
                setPanel(panel === "files" ? null : "files");
              }}
            >
              <FileCode />
              {t("文件", "Files")}
            </Button>
            {task?.diff && (
              <Button
                variant="ghost"
                size="sm"
                onClick={() => {
                  setPreview(undefined);
                  setPanel(panel === "diff" ? null : "diff");
                }}
              >
                <FileDiff />
                {t("修改", "Changes")}
              </Button>
            )}
          </div>
        </div>

        <div
          className="oc-agent-scroll"
          ref={scroll}
          onWheel={(e) => {
            if (e.deltaY < 0) {
              bottom.current = false;
              setFollowing(false);
            }
          }}
          onTouchStart={() => {
            bottom.current = false;
            setFollowing(false);
          }}
          onPointerDown={(e) => {
            const el = e.currentTarget;
            if (
              e.target === el &&
              e.clientX >=
                el.getBoundingClientRect().left + el.clientLeft + el.clientWidth
            ) {
              bottom.current = false;
              setFollowing(false);
            }
          }}
          onScroll={() => {
            const el = scroll.current;
            if (
              el &&
              !bottom.current &&
              el.scrollHeight - el.scrollTop - el.clientHeight < 70
            ) {
              bottom.current = true;
              setFollowing(true);
            }
          }}
        >
          <div className="oc-agent-content">
            {!isActiveView && (
              <motion.div
                className="oc-agent-welcome"
                initial={enabled ? { opacity: 0, y: 10 } : false}
                animate={{ opacity: 1, y: 0 }}
                transition={enabled ? SPRING.fluid : { duration: 0 }}
              >
                <h1>{t("Agent 工作台", "Agent workspace")}</h1>
                <p>
                  {t(
                    "由 DeepSeek Harness 驱动，默认开放完全权限并自动接入当前模型。",
                    "Powered by DeepSeek Harness with full access and automatic local model wiring.",
                  )}
                </p>
                {!project && (
                  <Button onClick={() => setProjectModal("create")}>
                    <Plus />
                    {t("创建第一个项目", "Create a project")}
                  </Button>
                )}
                <div className="oc-agent-examples">
                  {[
                    ["做一个可预览的贪吃蛇游戏", "Build a snake game I can preview"],
                    ["检查项目，修复问题并运行测试", "Inspect this project, fix issues and run tests"],
                    ["整理项目结构并完善说明文档", "Organize the project and improve its documentation"],
                  ].map(([zh, en]) => (
                    <button key={en} onClick={() => setDraft(t(zh, en))}>
                      {t(zh, en)}
                      <ArrowUp size={14} />
                    </button>
                  ))}
                </div>
              </motion.div>
            )}

            {taskId && !task && !connectionError && !optimistic && (
              <div className="oc-empty">
                <LoaderCircle className="animate-spin" />
              </div>
            )}

            {!!task?.plan?.length && (
              <details className="oc-agent-activity oc-agent-plan" open>
                <summary>
                  <Check size={15} />
                  <span>{t("执行计划", "Task plan")}</span>
                  <small>
                    {task.plan.filter((step) => step.status === "completed").length} / {task.plan.length}
                  </small>
                </summary>
                <ol>
                  {task.plan.map((step, index) => (
                    <li key={index} data-state={step.status}>
                      {step.status === "completed" ? (
                        <Check size={14} />
                      ) : step.status === "inProgress" && running ? (
                        <LoaderCircle size={14} className="animate-spin" />
                      ) : (
                        <span className="oc-agent-plan-dot" />
                      )}
                      <span>{step.step}</span>
                    </li>
                  ))}
                </ol>
              </details>
            )}

            {task?.engine === "pi" && (
              <section className="oc-agent-swarm-card">
                <div className="oc-row">
                  <strong>
                    {task.collaboration === "swarm" ? t("当前 PI 蜂群", "Current PI swarm") : t("当前 PI 任务", "Current PI task")}
                  </strong>
                  <span>
                    {task.subagents?.length || 0} {t("子任务", "subtasks")}
                  </span>
                </div>
                <div className="oc-request-stats">
                  <div>
                    <span>{t("本任务聚合 Decode", "Task aggregate Decode")}</span>
                    <strong>{format(currentAggregate?.decode_tokens_s, 1)} tok/s</strong>
                  </div>
                  <div>
                    <span>{t("运行 / 排队请求", "Running / queued requests")}</span>
                    <strong>
                      {currentAggregate?.active_requests ?? "—"} / {currentAggregate?.waiting_requests ?? "—"}
                    </strong>
                  </div>
                </div>
                {(aggregateError || currentAggregate?.reason) && (
                  <small className="oc-muted">
                    {aggregateError ? t("暂时无法获取实时数据", "Live data is temporarily unavailable") : currentAggregate?.reason}
                  </small>
                )}
                <SubagentTree nodes={task.subagents || []} />
              </section>
            )}

            {task?.items.map((item) => (
              <Activity
                key={item.id}
                item={item}
                projectId={task.project_id || projectId}
                running={running && !item.finished}
                onPreview={openPreview}
                onImagePreview={(src, alt) => setLightboxImage({ src, alt })}
              />
            ))}

            {optimistic && (
              <motion.div
                className="oc-agent-user"
                initial={enabled ? { opacity: 0, y: 10, scale: 0.98 } : false}
                animate={{ opacity: 1, y: 0, scale: 1 }}
                transition={enabled ? SPRING.fluid : { duration: 0 }}
              >
                {!!optimistic.previewUrls?.length && (
                  <div className="oc-agent-user-images">
                    {optimistic.previewUrls.map((url, idx) => (
                      <button
                        type="button"
                        key={url}
                        className="oc-agent-user-img-btn"
                        onClick={() => setLightboxImage({ src: url, alt: t(`粘贴的图片 ${idx + 1}`, `Pasted image ${idx + 1}`) })}
                        aria-label={t("放大查看图片", "View full image")}
                      >
                        <img src={url} alt={t(`粘贴的图片 ${idx + 1}`, `Pasted image ${idx + 1}`)} />
                      </button>
                    ))}
                  </div>
                )}
                {optimistic.prompt && <div className="oc-agent-user-text">{optimistic.prompt}</div>}
              </motion.div>
            )}

            <AnimatePresence initial={false}>
              {showLiveBanner && (
                <motion.div
                  key="live-banner"
                  className="oc-agent-live-banner"
                  role="status"
                  initial={enabled ? { opacity: 0, y: 8 } : false}
                  animate={{ opacity: 1, y: 0 }}
                  exit={enabled ? { opacity: 0, y: -4 } : undefined}
                  transition={enabled ? SPRING.fluid : { duration: 0 }}
                >
                  <span className="oc-reply-pulse" aria-hidden="true">
                    <i />
                    <i />
                    <i />
                  </span>
                  <span className="oc-agent-live-text">{phaseText}</span>
                  {liveTurnElapsed != null && (
                    <span className="oc-agent-live-timer">{formatDuration(liveTurnElapsed)}</span>
                  )}
                </motion.div>
              )}
            </AnimatePresence>

            {!!summarizedChanges.length && !running && (
              <motion.div
                className="oc-agent-result"
                initial={enabled ? { opacity: 0, y: 8 } : false}
                animate={{ opacity: 1, y: 0 }}
                transition={enabled ? SPRING.fluid : { duration: 0 }}
              >
                <strong>{t("本轮文件修改", "Files changed this turn")}</strong>
                {visibleChanges.map((change) => {
                  const isFolder = Boolean(change.collapsed || change.is_dir);
                  return (
                    <div className="oc-agent-result-row" key={`${change.kind}:${change.path}`}>
                      <button
                        type="button"
                        className="oc-agent-result-file"
                        onClick={() => {
                          setPanel(change.kind === "deleted" ? "diff" : "files");
                          setPreview(undefined);
                          setFilePath(isFolder ? "" : change.path);
                        }}
                      >
                        {isFolder ? <FolderOpen size={15} /> : <FileCode size={15} />}
                        <span>{change.path}</span>
                        <small>{formatChangeLabel(change, t)}</small>
                      </button>
                      {!isFolder && change.kind !== "deleted" && directPreviewable(change.path) && (
                        <Button
                          size="sm"
                          variant="secondary"
                          className="oc-agent-result-preview"
                          onClick={() => void previewProjectFile(change.path)}
                        >
                          <Play size={13} />
                          {t("预览", "Preview")}
                        </Button>
                      )}
                    </div>
                  );
                })}
                {summarizedChanges.length > 12 && (
                  <button
                    type="button"
                    className="oc-agent-result-toggle"
                    onClick={() => setShowAllChanges((prev) => !prev)}
                  >
                    {showAllChanges
                      ? t("收起文件列表", "Collapse file list")
                      : t(`展开其余 ${summarizedChanges.length - 12} 项`, `Show ${summarizedChanges.length - 12} more`)}
                  </button>
                )}
              </motion.div>
            )}

            {!running && mentionedPreviewPaths.length > 0 && (
              <motion.div
                className="oc-agent-result"
                initial={enabled ? { opacity: 0, y: 8 } : false}
                animate={{ opacity: 1, y: 0 }}
                transition={enabled ? SPRING.fluid : { duration: 0 }}
              >
                <strong>{t("可预览页面", "Previewable pages")}</strong>
                {mentionedPreviewPaths.map((p) => (
                  <div className="oc-agent-result-row" key={p}>
                    <button
                      type="button"
                      className="oc-agent-result-file"
                      onClick={() => {
                        setPanel("files");
                        setPreview(undefined);
                        setFilePath(p);
                      }}
                    >
                      <FileCode size={15} />
                      <span>{p}</span>
                    </button>
                    <Button
                      size="sm"
                      variant="secondary"
                      className="oc-agent-result-preview"
                      onClick={() => void previewProjectFile(p)}
                    >
                      <Play size={13} />
                      {t("预览", "Preview")}
                    </Button>
                  </div>
                ))}
              </motion.div>
            )}
          </div>
        </div>

        <AnimatePresence>
          {!following && running && (
            <motion.div
              className="oc-agent-follow-wrap"
              initial={enabled ? { opacity: 0, y: 8 } : false}
              animate={{ opacity: 1, y: 0 }}
              exit={enabled ? { opacity: 0, y: 8 } : undefined}
              transition={enabled ? SPRING.snappy : { duration: 0 }}
            >
              <Button
                className="oc-agent-follow"
                size="sm"
                variant="secondary"
                onClick={() => {
                  bottom.current = true;
                  setFollowing(true);
                  scroll.current?.scrollTo({
                    top: scroll.current.scrollHeight,
                    behavior: !running && enabled ? "smooth" : "instant",
                  });
                }}
              >
                <ArrowDown />
                {t("查看最新进展", "Latest activity")}
              </Button>
            </motion.div>
          )}
        </AnimatePresence>

        <div className="oc-agent-bottom">
          <ErrorNotice error={error || task?.error || task?.file_error || projectsError} />
          {connectionError && (
            <p role="status">
              {connectionError === "reconnecting"
                ? t("连接中断，正在恢复进展…", "Connection lost. Reconnecting to the task…")
                : connectionError}
            </p>
          )}
          {task?.approvals.map((approval) => (
            <ApprovalCard key={approval.id} approval={approval} taskId={task.id} onError={setError} />
          ))}
          {source && !taskId && (
            <p className="oc-agent-source">
              <MessageContext />
              {t("引用对话", "Using conversation")}: {sourceChat?.thread.title || sourceError || t("读取中…", "Loading…")}
              <Button
                variant="ghost"
                size="icon-sm"
                aria-label={t("移除对话背景", "Remove conversation context")}
                onClick={() => navigate({ to: "/agent" })}
              >
                <X />
              </Button>
            </p>
          )}
          {task && !running && ["failed", "interrupted", "cancelled"].includes(task.state) && (
            <Button
              variant="ghost"
              size="sm"
              disabled={busy || !!reason}
              onClick={() =>
                void submit(
                  t(
                    "继续刚才的任务，先核实已完成的操作，避免重复修改。",
                    "Continue the previous task. Check completed actions first to avoid duplicate edits.",
                  ),
                )
              }
            >
              <RotateCcw size={14} />
              {t("继续这个任务", "Resume this task")}
            </Button>
          )}
          {notice && (
            <p className="oc-agent-note" role="status">
              {notice}
            </p>
          )}

          <AgentComposerForm
            placement={isActiveView ? "active" : "welcome"}
            taskId={taskId}
            motionEnabled={enabled}
            onSubmit={(e) => {
              e.preventDefault();
              void submit();
            }}
          >
            {commands.length > 0 && (
              <div className="oc-agent-commands" id="agent-command-list" role="listbox" aria-label={t("斜杠命令", "Slash commands")}>
                {commands.map(([name, zh, en], index) => (
                  <button
                    type="button"
                    role="option"
                    aria-selected={index === selectedCommand}
                    id={`agent-command-${name}`}
                    key={name}
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={() => chooseCommand(name)}
                  >
                    <strong>/{name}</strong>
                    <span>{t(zh, en)}</span>
                  </button>
                ))}
              </div>
            )}
            {pastedImages.length > 0 && (
              <div className="oc-image-list">
                {pastedImages.map((image) => (
                  <div className="oc-image-thumb" key={image.id}>
                    <img src={image.previewUrl} alt={image.name} />
                    <Button
                      type="button"
                      size="icon"
                      variant="secondary"
                      onClick={() => removePastedImage(image.id)}
                      aria-label={t("移除图片", "Remove image")}
                    >
                      <X size={14} />
                    </Button>
                  </div>
                ))}
              </div>
            )}
            <Textarea
              ref={input}
              rows={1}
              aria-label={t("Agent 任务", "Agent task")}
              value={draft}
              maxLength={30000}
              readOnly={busy}
              aria-describedby={startHint ? "agent-start-hint" : undefined}
              aria-autocomplete="list"
              aria-controls={commands.length ? "agent-command-list" : undefined}
              aria-activedescendant={commands[selectedCommand] ? `agent-command-${commands[selectedCommand][0]}` : undefined}
              onPaste={(event) => {
                if (running || busy || !project) return;
                const directFiles = [...event.clipboardData.files].filter((f) =>
                  f.type.startsWith("image/"),
                );
                const itemFiles = [...event.clipboardData.items]
                  .filter((item) => item.kind === "file" && item.type.startsWith("image/"))
                  .map((item) => item.getAsFile())
                  .filter((f): f is File => Boolean(f));
                const files = directFiles.length ? directFiles : itemFiles;
                if (files.length) {
                  event.preventDefault();
                  addPastedImages(files);
                }
              }}
              onChange={(e) => {
                setDraft(e.target.value);
                setCommandIndex(0);
                setCommandDismissed(false);
              }}
              placeholder={
                taskId
                  ? t("补充要求，支持粘贴截图，或输入 / 查看命令…", "Add instructions, paste screenshots, or type / for commands…")
                  : t("描述任务，支持粘贴截图，或输入 / 查看命令…", "Describe a task, paste screenshots, or type / for commands…")
              }
              onKeyDown={(e) => {
                if (e.nativeEvent.isComposing) return;
                if (commands.length) {
                  if (e.key === "Escape") {
                    e.preventDefault();
                    e.stopPropagation();
                    setCommandDismissed(true);
                    return;
                  }
                  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
                    e.preventDefault();
                    const next = (selectedCommand + (e.key === "ArrowDown" ? 1 : commands.length - 1)) % commands.length;
                    setCommandIndex(next);
                    document.getElementById(`agent-command-${commands[next][0]}`)?.scrollIntoView({ block: "nearest" });
                    return;
                  }
                  if (e.key === "Tab" || (e.key === "Enter" && !e.shiftKey)) {
                    e.preventDefault();
                    chooseCommand(commands[selectedCommand][0]);
                    return;
                  }
                }
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  void submit();
                }
              }}
            />
            <div className="oc-agent-compose-actions">
              <input hidden type="file" multiple ref={fileInput} onChange={(e) => void upload(e.target.files)} />
              <input
                hidden
                type="file"
                accept="image/png,image/jpeg,image/webp,image/gif"
                multiple
                ref={imageInput}
                onChange={(e) => {
                  addPastedImages([...(e.target.files || [])]);
                  e.target.value = "";
                }}
              />
              <input
                hidden
                type="file"
                multiple
                ref={(element) => {
                  folderInput.current = element;
                  element?.setAttribute("webkitdirectory", "");
                }}
                onChange={(e) => void upload(e.target.files)}
              />
              <Button
                type="button"
                size="icon-sm"
                variant="ghost"
                aria-label={t("上传文件", "Upload files")}
                title={t("上传文件", "Upload files")}
                disabled={!project || running || busy}
                onClick={() => fileInput.current?.click()}
              >
                <Plus size={18} />
              </Button>
              <Button
                type="button"
                size="icon-sm"
                variant="ghost"
                aria-label={t("添加或粘贴图片", "Attach or paste images")}
                title={t("添加图片（也可直接 Ctrl/Cmd+V 粘贴截图）", "Attach images (or paste with Ctrl/Cmd+V)")}
                disabled={!project || running || busy}
                onClick={() => imageInput.current?.click()}
              >
                <ImagePlus size={16} />
              </Button>
              <button
                type="button"
                className="oc-agent-permission"
                disabled={running || busy}
                onClick={() => setInfoPanel("permissions")}
              >
                <ShieldCheck size={14} />
                <span>
                  {mode === "plan"
                    ? t("计划 · 只读", "Plan · Read only")
                    : permissionLabel(running ? task?.execution_permission : permission)}
                </span>
                <ChevronDown size={12} />
              </button>
              <ThinkingToggle
                value={effectiveThinking}
                effort={selectedEffort}
                onChange={(enabledValue, level) => {
                  setThinking(enabledValue);
                  setEffort(level || null);
                }}
                support={activeAgentModel?.thinking}
                disabled={running || busy}
              />
              {toolAgentModels.length >= 2 ? (
                <select
                  className="oc-agent-model"
                  aria-label={t("选择 Agent 模型", "Select Agent model")}
                  disabled={running || busy}
                  value={activeAgentModel?.name || ""}
                  onChange={(e) => setSelectedModelAlias(e.target.value)}
                  style={{ maxWidth: 210, cursor: "pointer" }}
                >
                  {toolAgentModels.map((m) => (
                    <option key={m.instance_id || m.name} value={m.name || ""}>
                      {modelLabel(m.label || m.name || "")}
                    </option>
                  ))}
                </select>
              ) : (
                <ModelPicker
                  agent
                  compact
                  disabled={running || busy}
                  opened={infoPanel === "model"}
                  onOpenChange={(open) => setInfoPanel(open ? "model" : null)}
                />
              )}
              {running && canSteer && draft.trim() && (
                <Button type="submit" size="icon" aria-label={t("补充要求", "Add instructions")} disabled={busy}>
                  {busy ? <LoaderCircle className="animate-spin" /> : <ArrowUp />}
                </Button>
              )}
              {running ? (
                <Button
                  type="button"
                  size="icon"
                  aria-label={t("停止任务", "Stop task")}
                  disabled={task?.state === "stopping"}
                  onClick={async () => {
                    try {
                      await mutation(`/api/agent/tasks/${taskId}/cancel`);
                    } catch (e) {
                      setError((e as Error).message);
                    }
                  }}
                >
                  <Phase phase="stop" className="oc-action-icon">
                    <Square size={17} />
                  </Phase>
                </Button>
              ) : (
                <Button
                  type="submit"
                  size="icon"
                  aria-label={taskId ? t("继续任务", "Continue task") : t("开始任务", "Start task")}
                  disabled={busy || (!draft.trim() && !pastedImages.length) || (!draft.startsWith("/") && (!project || !!reason || (!!taskId && !task)))}
                >
                  <Phase phase={busy ? "busy" : "send"} className="oc-action-icon">
                    {busy ? <LoaderCircle className="animate-spin" /> : <ArrowUp />}
                  </Phase>
                </Button>
              )}
            </div>
          </AgentComposerForm>

          {startHint && (
            <p id="agent-start-hint" className="oc-agent-start-hint" role="status">
              {startHint}
              {status && !engineReady && (
                <>
                  {" "}
                  <Link to="/setup">{t("检查运行环境", "Check runtime")}</Link>
                </>
              )}
            </p>
          )}

          {task && (
            <div className="oc-agent-status">
              <span role="status" className={running ? "is-running" : ""}>
                {running ? (
                  <LoaderCircle size={13} className="animate-spin" />
                ) : task.state === "completed" ? (
                  <Check size={13} />
                ) : (
                  <Square size={12} />
                )}
                <span>{label(task.state, t)}</span>
                {running && liveTurnElapsed != null ? (
                  <em className="oc-agent-status-clock">{formatDuration(liveTurnElapsed)}</em>
                ) : !running && task.elapsed_s > 0 ? (
                  <em className="oc-agent-status-clock">{formatDuration(task.elapsed_s)}</em>
                ) : null}
              </span>
              <AgentStats
                task={task}
                activeToolStartedAt={activeToolStartedAt}
                liveDecodeRate={currentAggregate?.decode_tokens_s}
                activeRequests={currentAggregate?.active_requests}
                onDetails={() => setInfoPanel("status")}
              />
            </div>
          )}
        </div>
      </div>

      <AnimatePresence initial={false}>
        {panel && (
          <motion.aside
            key="project-panel"
            ref={filesPanel}
            tabIndex={-1}
            aria-label={t("项目文件面板", "Project file panel")}
            className="oc-agent-files"
            initial={{ opacity: 0, x: 16 }}
            animate={{ opacity: 1, x: 0 }}
            exit={{ opacity: 0, x: 16 }}
            transition={{ duration: enabled ? MOTION.panel : 0 }}
            onKeyDown={(e) => {
              if (e.key === "Escape") {
                e.preventDefault();
                setPanel(null);
              }
              if (e.key === "Tab" && matchMedia("(max-width:767px)").matches) {
                const controls = Array.from(
                  e.currentTarget.querySelectorAll<HTMLElement>(
                    'button:not(:disabled),a[href],input,select,textarea,[tabindex="0"]',
                  ),
                );
                const first = controls[0];
                const last = controls.at(-1);
                if (e.shiftKey && (document.activeElement === first || document.activeElement === e.currentTarget)) {
                  e.preventDefault();
                  last?.focus();
                } else if (!e.shiftKey && document.activeElement === last) {
                  e.preventDefault();
                  first?.focus();
                }
              }
            }}
          >
            <header>
              <strong>{panel === "diff" ? t("本轮修改对比", "Changes this turn") : t("项目文件", "Project files")}</strong>
              <div>
                {projectId && (
                  <Button size="icon-sm" variant="ghost" asChild aria-label={t("下载项目", "Download project")}>
                    <a href={`/api/agent/projects/${projectId}/download`} download>
                      <Download />
                    </a>
                  </Button>
                )}
                <Button size="icon-sm" variant="ghost" aria-label={t("关闭文件面板", "Close files")} onClick={() => setPanel(null)}>
                  <X />
                </Button>
              </div>
            </header>
            {panel === "diff" ? (
              <div className="oc-agent-diff-wrap">
                {diffOverLimit && (
                  <div className="oc-agent-diff-banner" role="status">
                    <span>
                      {diffExpanded
                        ? t(
                            `已展开完整对比（${Math.round(rawDiff.length / 1024)} KB）`,
                            `Showing full diff (${Math.round(rawDiff.length / 1024)} KB)`,
                          )
                        : t(
                            `内容较大，当前仅预览前 80 KB（共 ${Math.round(rawDiff.length / 1024)} KB）`,
                            `Large diff — previewing first 80 KB of ${Math.round(rawDiff.length / 1024)} KB`,
                          )}
                    </span>
                    <Button size="sm" variant="outline" onClick={() => setDiffExpanded((v) => !v)}>
                      {diffExpanded ? t("收起", "Collapse") : t("展开完整对比", "Show full diff")}
                    </Button>
                  </div>
                )}
                <pre className="oc-agent-diff">{displayedDiff || t("本轮没有可展示的文件修改。", "No file changes to display for this turn.")}</pre>
              </div>
            ) : (
              <>
                <div className="oc-agent-file-tools">
                  <Button size="sm" variant="ghost" disabled={!project || running || busy} onClick={() => folderInput.current?.click()}>
                    <Upload />
                    {t("上传文件夹", "Upload folder")}
                  </Button>
                  <small>{t("单文件 10 MiB · 项目 256 MiB", "10 MiB/file · 256 MiB/project")}</small>
                </div>
                {(files?.items.length || 0) > 30 && (
                  <div className="oc-agent-file-filter">
                    <Search size={13} aria-hidden="true" />
                    <Input
                      value={fileFilter}
                      onChange={(e) => {
                        setFileFilter(e.target.value);
                        setFileLimit(200);
                      }}
                      placeholder={t(`筛选文件（共 ${files?.items.length} 个）…`, `Filter ${files?.items.length} files…`)}
                      aria-label={t("筛选项目文件", "Filter project files")}
                    />
                  </div>
                )}
                <ErrorNotice error={filesError} />
                {uploadNotice && (
                  <p className="oc-agent-note" role="status">
                    {uploadNotice}
                  </p>
                )}
                <div className="oc-agent-file-list">
                  {visibleFiles.map((f) => (
                    <button key={f.path} className={filePath === f.path ? "is-active" : ""} onClick={() => setFilePath(f.path)}>
                      <FileCode size={14} />
                      <span>{f.path}</span>
                    </button>
                  ))}
                  {filteredFiles.length > visibleFiles.length && (
                    <button
                      type="button"
                      className="oc-agent-file-more"
                      onClick={() => setFileLimit((n) => n + 200)}
                    >
                      {t(
                        `显示更多（已显示 ${visibleFiles.length} / ${filteredFiles.length}）`,
                        `Show more (${visibleFiles.length} of ${filteredFiles.length})`,
                      )}
                    </button>
                  )}
                  {files && !files.items.length && (
                    <p>{t("上传文件，或让 Agent 创建项目。", "Upload files or let the agent create them.")}</p>
                  )}
                  {fileFilter.trim() && !filteredFiles.length && (
                    <p>{t("没有匹配的文件。", "No matching files.")}</p>
                  )}
                  {files?.truncated && <p>{t("仅显示前 2,000 个文件", "Showing the first 2,000 files")}</p>}
                </div>
                {filePath && (
                  <div className="oc-agent-file-source">
                    <div>
                      <strong>{filePath}</strong>
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() => {
                          setDraft((current) => `${current}${current ? " " : ""}@${filePath} `);
                          setPanel(null);
                          requestAnimationFrame(() => input.current?.focus());
                        }}
                      >
                        {t("引用", "Mention")}
                      </Button>
                      {previewable && file?.text && file.path === filePath && (
                        <Button size="sm" variant="secondary" onClick={previewFile}>
                          <Play />
                          {t("预览", "Preview")}
                        </Button>
                      )}
                    </div>
                    <ErrorNotice error={fileError} />
                    {file?.path === filePath &&
                      (file.binary ? (
                        <p>{t("二进制文件，请下载项目查看。", "Download the project to view this binary file.")}</p>
                      ) : (
                        <pre>{file.text}</pre>
                      ))}
                  </div>
                )}
              </>
            )}
          </motion.aside>
        )}
      </AnimatePresence>

      <AnimatePresence initial={false}>
        {preview && (
          <PreviewBoundary key={`${taskId}:${preview.index}`} onClose={closePreview}>
            <PreviewPanel artifact={preview} onClose={closePreview} streaming={running} />
          </PreviewBoundary>
        )}
      </AnimatePresence>

      <Modal
        open={!!infoPanel && infoPanel !== "model"}
        onOpenChange={(open) => {
          if (!open) setInfoPanel(null);
        }}
        title={
          infoPanel === "help"
            ? t("Agent 命令", "Agent commands")
            : infoPanel === "history"
              ? t("继续任务", "Resume a task")
              : infoPanel === "permissions"
                ? t("工作方式", "Working mode")
                : t("模型与任务信息", "Model and task details")
        }
      >
        {infoPanel === "permissions" ? (
          <div className="oc-agent-details">
            <Field label={t("工作模式", "Mode")}>
              <select value={mode} disabled={running || busy} onChange={(e) => setMode(e.target.value as typeof mode)}>
                <option value="default">{t("执行：读取、修改并执行命令", "Execute: read, edit and run commands")}</option>
                <option value="plan">{t("计划：分析与规划，不写入项目", "Plan: analyze and plan without editing")}</option>
              </select>
            </Field>
            <Field label={t("运行权限", "Runtime permissions")}>
              <select
                ref={permissionInput}
                value={mode === "plan" ? "read-only" : permission}
                disabled={running || busy || mode === "plan"}
                onChange={(e) => setPermission(e.target.value as typeof permission)}
              >
                <option value="danger-full-access">{t("完全权限（终端、文件、工具与联网）", "Full access (shell, files, tools & network)")}</option>
                <option value="workspace-write">{t("项目写入（限制在当前工作区）", "Workspace write (project directory)")}</option>
                <option value="read-only">{t("只读", "Read only")}</option>
              </select>
            </Field>
            <p className="oc-agent-note">
              {t(
                "DeepSeek Harness 默认使用完全权限并自动放行工具调用，自动接入当前本地推理模型。权限更改在下一轮任务生效。",
                "DeepSeek Harness defaults to full access with automatic tool approval and wires directly to the active local model. Permission changes apply on the next turn.",
              )}
            </p>
            <Button onClick={() => setInfoPanel(null)}>{t("完成", "Done")}</Button>
          </div>
        ) : infoPanel === "history" ? (
          <AgentHistory />
        ) : infoPanel === "help" ? (
          <div className="oc-agent-command-help">
            {agentCommands.map(([name, zh, en]) => (
              <button
                type="button"
                key={name}
                onClick={() => {
                  setInfoPanel(null);
                  chooseCommand(name);
                }}
              >
                <code>/{name}</code>
                <span>{t(zh, en)}</span>
              </button>
            ))}
            <p className="oc-agent-note">
              {t(
                "底层引擎为 DeepSeek Harness（ACP v1），自动接入当前运行模型并默认开启完全权限。",
                "Powered by DeepSeek Harness (ACP v1), automatically connected to the active local model with full permissions by default.",
              )}
            </p>
          </div>
        ) : (
          <div className="oc-agent-details">
            <dl>
              <dt>{t("当前模型", "Current model")}</dt>
              <dd>{status?.model.label || status?.model.name || "—"}</dd>
              {task && (
                <>
                  <dt>{t("本任务上次使用", "Last used for this task")}</dt>
                  <dd>{task.model_label || task.model}</dd>
                </>
              )}
              <dt>{t("底层引擎", "Agent engine")}</dt>
              <dd>
                {agentEngine === "dsh" ? "DeepSeek Harness" : agentEngine === "pi" ? "PI" : "Codex"}{" "}
                {task?.runtime_version || task?.codex_version || selectedRuntime?.version || ""}
              </dd>
              <dt>{task ? t("本轮执行权限", "Turn permissions") : t("权限", "Permissions")}</dt>
              <dd>{permissionLabel(task ? task.execution_permission : mode === "plan" ? "read-only" : permission)}</dd>
              <dt>{t("总上下文", "Context window")}</dt>
              <dd>{format(task?.context_window || status?.model.context_window, 0)} tokens</dd>
              <dt>{t("Agent 上下文预算", "Agent context budget")}</dt>
              <dd>{task?.context_usage?.modelContextWindow ? format(task.context_usage.modelContextWindow, 0) + " tokens" : "—"}</dd>
              <dt>{t("最近上下文用量", "Latest context usage")}</dt>
              <dd>{task?.context_usage?.last ? format(task.context_usage.last.totalTokens, 0) + " tokens" : "—"}</dd>
              <dt>{t("速度来源", "Speed source")}</dt>
              <dd>{t("本机 token 流观测", "Local token stream observation")}</dd>
            </dl>
            {task && (
              <AgentStats
                task={task}
                activeToolStartedAt={activeToolStartedAt}
                liveDecodeRate={currentAggregate?.decode_tokens_s}
                activeRequests={currentAggregate?.active_requests}
                onDetails={() => {}}
                details
              />
            )}
            <p className="oc-agent-note">
              {t(
                "LLM 耗时包括等待和生成。工具耗时来自执行记录。TTFT 是成功请求的平均首 token 等待时间。生成速率按首批后的 token 到达时间计算，缺测显示 —。用量按任务累计，上下文预算已扣除预留空间。",
                "LLM time covers waiting and generation. Tool time comes from execution events. TTFT is the average time to the first token for successful requests. Generation speed uses token arrival times after the first batch. A dash marks missing measurements. Totals cover this task, and the context budget accounts for reserved space.",
              )}
            </p>
            <Button asChild variant="outline">
              <Link to="/models">{t("选择或加载模型", "Choose or load a model")}</Link>
            </Button>
          </div>
        )}
      </Modal>

      <AgentProjectsModal
        open={projectModal !== null}
        onOpenChange={(open) => {
          if (!open) setProjectModal(null);
        }}
        projects={projects?.items || []}
        currentProjectId={projectId}
        initialMode={projectModal || "manage"}
        onSelectProject={(id) => switchProject(id)}
        onCreatedProject={(created) => {
          if (!taskId) pendingProjectDraft.current = { id: created.id, text: draft };
          select(created.id);
          if (taskId) void navigate({ to: "/agent" });
        }}
        onDeletedCurrent={(remainingId) => {
          select(remainingId);
          if (taskId) void navigate({ to: "/agent" });
        }}
      />

      {lightboxImage && (
        <div
          className="oc-agent-img-lightbox"
          role="dialog"
          aria-modal="true"
          aria-label={lightboxImage.alt}
          onClick={() => setLightboxImage(null)}
        >
          <button
            type="button"
            className="oc-agent-img-lightbox-close"
            onClick={() => setLightboxImage(null)}
            aria-label={t("关闭预览", "Close preview")}
          >
            <X size={18} />
          </button>
          <img
            src={lightboxImage.src}
            alt={lightboxImage.alt}
            onClick={(e) => e.stopPropagation()}
          />
        </div>
      )}
    </div>
  );
}

function MessageContext() {
  return <GitBranch size={14} />;
}

function ToolKindIcon({ kind }: { kind: ReturnType<typeof classifyTool>["kind"] }) {
  switch (kind) {
    case "image":
      return <ImagePlus size={14} />;
    case "read":
      return <FileText size={14} />;
    case "write":
      return <FilePlus2 size={14} />;
    case "edit":
      return <FileEdit size={14} />;
    case "search":
      return <Search size={14} />;
    case "web":
      return <Globe size={14} />;
    case "bash":
      return <Terminal size={14} />;
    default:
      return <Wrench size={14} />;
  }
}

function AgentUserImage({
  src,
  alt,
  onPreview,
}: {
  src: string;
  alt: string;
  onPreview: (src: string, alt: string) => void;
}) {
  const t = useText();
  const [failed, setFailed] = useState(false);
  if (failed) {
    return (
      <span className="oc-agent-user-img-missing" title={alt}>
        <ImagePlus size={13} />
        <span>{alt}</span>
      </span>
    );
  }
  return (
    <button
      type="button"
      className="oc-agent-user-img-btn"
      onClick={() => onPreview(src, alt)}
      title={t("点击查看大图", "Click to view full image")}
      aria-label={alt}
    >
      <img src={src} alt={alt} loading="lazy" onError={() => setFailed(true)} />
    </button>
  );
}

const Activity = memo(function Activity({
  item,
  projectId,
  running,
  onPreview,
  onImagePreview,
}: {
  item: AgentItem;
  projectId?: string;
  running: boolean;
  onPreview: (artifact: Artifact, item?: string) => void;
  onImagePreview: (src: string, alt: string) => void;
}) {
  const t = useText();
  const { enabled } = useInterfaceMotion();
  const [userOpen, setUserOpen] = useState<boolean | null>(null);
  const textRef = useRef(item.text || "");
  textRef.current = item.text || "";
  const handlePreview = useCallback(
    (index: number) => {
      const candidate = previewArtifact(artifacts(textRef.current), index);
      if (candidate) onPreview(candidate, item.id);
    },
    [item.id, onPreview],
  );

  // Default collapsed for both reasoning and tool cards to avoid layout jump/jitter while streaming.
  const isReasoning = item.type === "reasoning";
  const isTool = item.type === "commandExecution" || item.type === "fileChange";
  const isOpen = userOpen ?? false;
  const reasoningInnerRef = useRef<HTMLDivElement>(null);
  const toolPreRef = useRef<HTMLPreElement>(null);
  const followInnerRef = useRef(true);
  const lastInnerScrollTopRef = useRef(0);
  const streamTextLen = isReasoning
    ? (item.text || item.summary?.join("\n") || "").length
    : isTool
      ? (item.aggregatedOutput || "").length
      : 0;

  useLayoutEffect(() => {
    if (!isOpen || (!isReasoning && !isTool)) return;
    const el = isReasoning ? reasoningInnerRef.current : toolPreRef.current;
    if (el && running && followInnerRef.current) {
      el.scrollTop = el.scrollHeight;
      lastInnerScrollTopRef.current = el.scrollTop;
    }
  }, [isOpen, isReasoning, isTool, running, streamTextLen]);

  useEffect(() => {
    if (!isOpen || !running || (!isReasoning && !isTool)) return;
    const el = isReasoning ? reasoningInnerRef.current : toolPreRef.current;
    if (!el) return;
    let frame = 0;
    const sync = () => {
      if (followInnerRef.current && el.scrollHeight - el.scrollTop - el.clientHeight > 1) {
        el.scrollTop = el.scrollHeight;
        lastInnerScrollTopRef.current = el.scrollTop;
      }
    };
    const observer = new ResizeObserver(sync);
    observer.observe(el);
    if (el.firstElementChild) observer.observe(el.firstElementChild);
    sync();
    const tick = () => {
      sync();
      frame = requestAnimationFrame(tick);
    };
    frame = requestAnimationFrame(tick);
    return () => {
      observer.disconnect();
      cancelAnimationFrame(frame);
    };
  }, [isOpen, running, isReasoning, isTool]);

  const handleInnerScroll = useCallback((el: HTMLElement) => {
    const distance = el.scrollHeight - el.scrollTop - el.clientHeight;
    if (el.scrollTop < lastInnerScrollTopRef.current - 6 && distance > 24) {
      followInnerRef.current = false;
    } else if (distance < 44) {
      followInnerRef.current = true;
    }
    lastInnerScrollTopRef.current = el.scrollTop;
  }, []);

  if (item.type === "commandMessage") {
    return (
      <div className="oc-agent-command-message">
        <Terminal size={13} />
        {item.text}
      </div>
    );
  }
  if (item.type === "contextCompaction") {
    return (
      <p className="oc-agent-note">
        {item.finished ? t("上下文已压缩，可以继续任务。", "Context compacted. You can continue the task.") : t("正在压缩上下文…", "Compacting context…")}
      </p>
    );
  }
  if (item.type === "enteredReviewMode") {
    return <p className="oc-agent-note">{t("审查项目 · 只读", "Reviewing project · Read only")}</p>;
  }
  if (item.type === "exitedReviewMode") {
    return (
      <div className="oc-agent-answer">
        <Markdown text={item.review || t("审查完成", "Review completed")} streaming={false} />
      </div>
    );
  }
  if (item.type === "plan") {
    return (
      <div className="oc-agent-answer">
        <strong>{t("建议计划", "Proposed plan")}</strong>
        <Markdown text={item.text || ""} streaming={running} />
      </div>
    );
  }
  if (item.type === "userMessage") {
    const { text: cleanText, attachments } = parseUserAttachments(item.text, item.attachments);
    return (
      <motion.div
        className="oc-agent-user"
        initial={enabled ? { opacity: 0, y: 8, scale: 0.985 } : false}
        animate={{ opacity: 1, y: 0, scale: 1 }}
        transition={enabled ? SPRING.fluid : { duration: 0 }}
      >
        {!!attachments.length && projectId && (
          <div className="oc-agent-user-images">
            {attachments.map((relPath) => {
              const src = `/api/agent/projects/${projectId}/file/raw?path=${encodeURIComponent(relPath)}`;
              const alt = formatAttachmentName(relPath, t);
              return (
                <AgentUserImage
                  key={relPath}
                  src={src}
                  alt={alt}
                  onPreview={onImagePreview}
                />
              );
            })}
          </div>
        )}
        {cleanText && <div className="oc-agent-user-text">{cleanText}</div>}
      </motion.div>
    );
  }
  if (item.type === "agentMessage") {
    return (
      <div className="oc-agent-answer">
        <Markdown text={item.text || ""} streaming={running} onPreview={handlePreview} />
        {!running && item.text && <CopyButton value={item.text} />}
      </div>
    );
  }
  if (isReasoning) {
    const rawThought = item.text || item.summary?.join("\n") || "";
    const snippet = rawThought.replace(/\s+/g, " ").trim();
    const displaySnippet = snippet.length > 160 ? "…" + snippet.slice(-140) : snippet;
    return (
      <div className={"oc-agent-card oc-agent-card-reasoning" + (running ? " is-live" : "") + (isOpen ? " is-open" : "")}>
        <button
          type="button"
          className="oc-agent-card-head"
          aria-expanded={isOpen}
          onClick={() => {
            if (!isOpen) followInnerRef.current = true;
            setUserOpen(!isOpen);
          }}
        >
          <span className="oc-agent-card-icon is-reasoning">
            {running ? <LoaderCircle size={13} className="animate-spin" /> : <Sparkles size={13} />}
          </span>
          <span className="oc-agent-card-title">
            <strong>{running ? t("思考中", "Thinking") : t("思考过程", "Thought process")}</strong>
            {!isOpen && displaySnippet && <em className="oc-agent-card-snippet">{displaySnippet}</em>}
          </span>
          <LiveElapsed active={running} startedAt={item.started_at} durationMs={item.duration_ms} />
          <ChevronDown size={14} className="oc-agent-card-chevron" />
        </button>
        <AnimatePresence initial={false}>
          {isOpen && (
            <motion.div
              className="oc-agent-card-body"
              initial={enabled ? { height: 0, opacity: 0 } : false}
              animate={{ height: "auto", opacity: 1 }}
              exit={enabled ? { height: 0, opacity: 0 } : undefined}
              transition={enabled ? { duration: 0.24, ease: MOTION.ease } : { duration: 0 }}
            >
              <div
                ref={reasoningInnerRef}
                className="oc-agent-card-inner"
                onWheel={(e) => { if (e.deltaY < 0) followInnerRef.current = false; }}
                onScroll={(e) => handleInnerScroll(e.currentTarget)}
              >
                <Markdown text={rawThought} streaming={running} animationSep="word" />
              </div>
            </motion.div>
          )}
        </AnimatePresence>
      </div>
    );
  }
  if (isTool) {
    const toolMeta =
      item.type === "fileChange"
        ? { kind: "edit" as const, zh: "修改文件", en: "Edit files" }
        : classifyTool(item.tool_name, item.command);
    const failed = item.status === "failed" || (item.exitCode != null && item.exitCode !== 0);
    const aborted = item.status === "cancelled" || item.status === "interrupted";
    const outputText =
      item.aggregatedOutput ||
      item.changes?.map((change) => `${change.path}\n${change.diff || ""}`).join("\n") ||
      "";
    return (
      <div
        className={
          "oc-agent-card oc-agent-card-tool" +
          (running ? " is-live" : "") +
          (failed ? " is-failed" : "") +
          (isOpen ? " is-open" : "")
        }
      >
        <button
          type="button"
          className="oc-agent-card-head"
          aria-expanded={isOpen}
          onClick={() => {
            if (!isOpen) followInnerRef.current = true;
            setUserOpen(!isOpen);
          }}
        >
          <span className={"oc-agent-card-icon is-tool-" + toolMeta.kind}>
            {running ? <LoaderCircle size={13} className="animate-spin" /> : <ToolKindIcon kind={toolMeta.kind} />}
          </span>
          <span className="oc-agent-card-title">
            <span className="oc-agent-tool-kind">{t(toolMeta.zh, toolMeta.en)}</span>
            <code className="oc-agent-tool-cmd">
              {item.type === "commandExecution"
                ? formatToolCommand(item.command, t)
                : t("文件变更", "File edits")}
            </code>
          </span>
          <LiveElapsed active={running} startedAt={item.started_at} durationMs={item.duration_ms} />
          <span className="oc-agent-card-state">
            {failed ? (
              <span className="oc-agent-card-err">{t(`退出 ${item.exitCode ?? 1}`, `Exit ${item.exitCode ?? 1}`)}</span>
            ) : aborted ? (
              <span className="oc-agent-card-aborted">{t("已中止", "Aborted")}</span>
            ) : item.status === "completed" || !running ? (
              <Check size={14} className="oc-agent-card-ok" />
            ) : (
              <LoaderCircle size={13} className="animate-spin" />
            )}
          </span>
          <ChevronDown size={14} className="oc-agent-card-chevron" />
        </button>
        <AnimatePresence initial={false}>
          {isOpen && (
            <motion.div
              className="oc-agent-card-body"
              initial={enabled ? { height: 0, opacity: 0 } : false}
              animate={{ height: "auto", opacity: 1 }}
              exit={enabled ? { height: 0, opacity: 0 } : undefined}
              transition={enabled ? { duration: 0.24, ease: MOTION.ease } : { duration: 0 }}
            >
              <div className="oc-agent-card-inner">
                <pre
                  ref={toolPreRef}
                  onWheel={(e) => { if (e.deltaY < 0) followInnerRef.current = false; }}
                  onScroll={(e) => handleInnerScroll(e.currentTarget)}
                >
                  {outputText || t("没有输出", "No output")}
                </pre>
              </div>
            </motion.div>
          )}
        </AnimatePresence>
      </div>
    );
  }
  return null;
});

function ApprovalCard({ approval, taskId, onError }: { approval: Approval; taskId: string; onError: (e: string) => void }) {
  const t = useText();
  const [busy, setBusy] = useState(false);
  const [answers, setAnswers] = useState<Record<string, string>>({});
  async function respond(decision: string) {
    if (busy) return;
    setBusy(true);
    try {
      await mutation(`/api/agent/tasks/${taskId}/approvals/${approval.id}`, {
        decision,
        answers:
          approval.method === "item/tool/requestUserInput"
            ? Object.fromEntries(Object.entries(answers).map(([key, answer]) => [key, { answers: [answer] }]))
            : null,
      });
    } catch (e) {
      onError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  const questions = approval.params.questions;
  return (
    <div className="oc-agent-approval">
      <strong>{questions ? t("需要你的补充", "Your input is needed") : t("确认本次操作", "Approve this action")}</strong>
      {approval.params.reason && <p>{approval.params.reason}</p>}
      {approval.params.command && <pre>{approval.params.command}</pre>}
      {approval.params.grantRoot && <p>{approval.params.grantRoot}</p>}
      {questions?.map((q) => (
        <Field key={q.id} label={q.question}>
          {q.options && (
            <div className="oc-agent-options">
              {q.options.map((option) => (
                <Button
                  key={option.label}
                  size="sm"
                  variant={answers[q.id] === option.label ? "secondary" : "outline"}
                  title={option.description}
                  onClick={() => setAnswers((current) => ({ ...current, [q.id]: option.label }))}
                >
                  {option.label}
                </Button>
              ))}
            </div>
          )}
          <Input value={answers[q.id] || ""} onChange={(e) => setAnswers((current) => ({ ...current, [q.id]: e.target.value }))} />
        </Field>
      ))}
      <div>
        <Button
          size="sm"
          disabled={busy || !!questions?.some((q) => !answers[q.id]?.trim())}
          onClick={() => void respond("accept")}
        >
          {busy && <LoaderCircle className="animate-spin" />}
          {questions ? t("提交回复", "Reply") : t("允许这一次", "Allow once")}
        </Button>
        {!questions && (
          <Button size="sm" variant="ghost" disabled={busy} onClick={() => void respond("decline")}>
            {t("拒绝", "Decline")}
          </Button>
        )}
      </div>
    </div>
  );
}
