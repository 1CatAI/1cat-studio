// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useMemo, useState } from "react";
import { Link } from "@tanstack/react-router";
import { DropdownMenu } from "radix-ui";
import { AnimatePresence, motion } from "motion/react";
import { toast } from "sonner";
import {
  Check,
  ChevronRight,
  Download,
  Folder,
  FolderOpen,
  FolderPlus,
  LoaderCircle,
  MoreHorizontal,
  PanelLeftClose,
  Pencil,
  Plus,
  Search,
  SquarePen,
  Trash2,
  X,
} from "lucide-react";
import { Button, Input } from "@/onecat/ui";
import { mutation, refreshData, useQuery } from "./api";
import { useText } from "./common";
import { useBrowserState } from "./browser-state";
import { activeAgent, type AgentTask } from "./agent-state";
import { MOTION, SPRING, useInterfaceMotion } from "./motion";
import type { AgentProject } from "./agent-projects-modal";

const INITIAL_VISIBLE = 5;

function compactAge(ts?: number, t?: (zh: string, en: string) => string) {
  if (!ts || !t) return "";
  const delta = Math.max(0, Date.now() / 1000 - ts);
  if (delta < 60) return t("刚刚", "now");
  if (delta < 3600) return t(`${Math.floor(delta / 60)}分`, `${Math.floor(delta / 60)}m`);
  if (delta < 86400) return t(`${Math.floor(delta / 3600)}时`, `${Math.floor(delta / 3600)}h`);
  const days = Math.floor(delta / 86400);
  if (days < 30) return t(`${days}天`, `${days}d`);
  return t(`${Math.floor(days / 30)}个月`, `${Math.floor(days / 30)}mo`);
}

export function AgentSidebar({
  open,
  onClose,
  projects,
  currentProjectId,
  currentTaskId,
  onNewSession,
  onOpenCreateWorkspace,
  onOpenManageWorkspaces,
  onDeletedTask,
  onDeletedProject,
}: {
  open: boolean;
  onClose: () => void;
  projects: AgentProject[];
  currentProjectId: string;
  currentTaskId?: string;
  onNewSession: (projectId: string) => void;
  onOpenCreateWorkspace: () => void;
  onOpenManageWorkspaces: () => void;
  onDeletedTask: (taskId: string) => void;
  onDeletedProject: (projectId: string) => void;
}) {
  const t = useText();
  const { enabled } = useInterfaceMotion();
  const tasksPath = open ? "/api/agent/tasks?limit=400" : null;
  const { data: tasksData } = useQuery<{ items: AgentTask[] }>(tasksPath, 10000);
  const hasActiveTasks = (tasksData?.items || []).some((item) => activeAgent(item.state));
  useQuery<{ items: AgentTask[] }>(hasActiveTasks ? tasksPath : null, 2500);
  const [searchOpen, setSearchOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [collapsedProjects, setCollapsedProjects] = useBrowserState<Record<string, boolean>>("onecat:agent-collapsed-projects", {});
  const [expandedLimits, setExpandedLimits] = useState<Record<string, boolean>>({});
  const [editingTaskId, setEditingTaskId] = useState<string | null>(null);
  const [editingTaskTitle, setEditingTaskTitle] = useState("");
  const [editingProjId, setEditingProjId] = useState<string | null>(null);
  const [editingProjName, setEditingProjName] = useState("");
  const [busyId, setBusyId] = useState<string | null>(null);

  const grouped = useMemo(() => {
    const q = query.trim().toLowerCase();
    const byProject = new Map<string, AgentTask[]>();
    for (const task of tasksData?.items || []) {
      const list = byProject.get(task.project_id) || [];
      list.push(task);
      byProject.set(task.project_id, list);
    }
    return projects
      .map((project) => {
        const allSessions = byProject.get(project.id) || [];
        if (!q) return { project, sessions: allSessions };
        const projMatches =
          project.name.toLowerCase().includes(q) || (project.workspace || "").toLowerCase().includes(q);
        const matchedSessions = projMatches
          ? allSessions
          : allSessions.filter((s) => (s.title || "").toLowerCase().includes(q));
        if (!projMatches && !matchedSessions.length) return null;
        return { project, sessions: matchedSessions };
      })
      .filter((x): x is { project: AgentProject; sessions: AgentTask[] } => x !== null);
  }, [projects, tasksData?.items, query]);

  async function saveTaskTitle(taskId: string) {
    if (!editingTaskTitle.trim() || busyId) return;
    setBusyId(taskId);
    try {
      await mutation(`/api/agent/tasks/${taskId}`, { title: editingTaskTitle.trim() }, "PATCH");
      setEditingTaskId(null);
      refreshData();
    } catch (err) {
      toast.error((err as Error).message);
    } finally {
      setBusyId(null);
    }
  }

  async function removeTask(taskId: string) {
    if (busyId) return;
    setBusyId(taskId);
    try {
      await mutation(`/api/agent/tasks/${taskId}`, undefined, "DELETE");
      refreshData();
      onDeletedTask(taskId);
    } catch (err) {
      toast.error((err as Error).message);
    } finally {
      setBusyId(null);
    }
  }

  async function saveProjectName(projectId: string) {
    if (!editingProjName.trim() || busyId) return;
    setBusyId(projectId);
    try {
      await mutation(`/api/agent/projects/${projectId}`, { name: editingProjName.trim() }, "PATCH");
      setEditingProjId(null);
      refreshData();
    } catch (err) {
      toast.error((err as Error).message);
    } finally {
      setBusyId(null);
    }
  }

  async function removeProject(projectId: string) {
    if (busyId) return;
    setBusyId(projectId);
    try {
      await mutation(`/api/agent/projects/${projectId}`, undefined, "DELETE");
      refreshData();
      onDeletedProject(projectId);
    } catch (err) {
      toast.error((err as Error).message);
    } finally {
      setBusyId(null);
    }
  }

  return (
    <AnimatePresence initial={false}>
      {open && (
        <motion.aside
          key="agent-sidebar"
          className="oc-dsh-sidebar"
          aria-label={t("工作区与会话", "Workspaces and sessions")}
          initial={enabled ? { width: 0, opacity: 0 } : false}
          animate={{ width: 272, opacity: 1 }}
          exit={enabled ? { width: 0, opacity: 0 } : undefined}
          transition={enabled ? { duration: 0.24, ease: MOTION.ease } : { duration: 0 }}
        >
          <div className="oc-dsh-sidebar-inner">
            <div className="oc-dsh-sidebar-top">
              <button
                type="button"
                className="oc-dsh-new-session"
                onClick={() => {
                  const target = currentProjectId || projects[0]?.id;
                  if (target) onNewSession(target);
                  else onOpenCreateWorkspace();
                }}
              >
                <SquarePen size={15} />
                <span>{t("新会话", "New session")}</span>
              </button>
              <Button
                type="button"
                size="icon-sm"
                variant="ghost"
                onClick={onClose}
                title={t("收起侧边栏", "Collapse sidebar")}
                aria-label={t("收起侧边栏", "Collapse sidebar")}
              >
                <PanelLeftClose size={16} />
              </Button>
            </div>

            <div className="oc-dsh-section-header">
              <span>{t("工作区", "Workspaces")}</span>
              <div className="oc-dsh-section-actions">
                <button
                  type="button"
                  className={searchOpen ? "is-active" : ""}
                  title={t("搜索工作区与会话", "Search workspaces and sessions")}
                  aria-label={t("搜索工作区与会话", "Search workspaces and sessions")}
                  onClick={() => {
                    setSearchOpen((v) => !v);
                    if (searchOpen) setQuery("");
                  }}
                >
                  <Search size={14} />
                </button>
                <button
                  type="button"
                  title={t("添加工作区（本机目录 / 新建 / GitHub）", "Add workspace (local folder / new / GitHub)")}
                  aria-label={t("添加工作区", "Add workspace")}
                  onClick={onOpenCreateWorkspace}
                >
                  <FolderPlus size={14} />
                </button>
              </div>
            </div>

            <AnimatePresence initial={false}>
              {searchOpen && (
                <motion.div
                  className="oc-dsh-search-wrap"
                  initial={enabled ? { height: 0, opacity: 0 } : false}
                  animate={{ height: "auto", opacity: 1 }}
                  exit={enabled ? { height: 0, opacity: 0 } : undefined}
                  transition={enabled ? { duration: 0.18, ease: MOTION.ease } : { duration: 0 }}
                >
                  <div className="oc-dsh-search-box">
                    <Search size={13} />
                    <Input
                      autoFocus
                      value={query}
                      onChange={(e) => setQuery(e.target.value)}
                      placeholder={t("筛选工作区或会话…", "Filter workspaces or sessions…")}
                      aria-label={t("筛选工作区或会话", "Filter workspaces or sessions")}
                    />
                    {query && (
                      <button type="button" onClick={() => setQuery("")} aria-label={t("清空", "Clear")}>
                        <X size={12} />
                      </button>
                    )}
                  </div>
                </motion.div>
              )}
            </AnimatePresence>

            <div className="oc-dsh-tree">
              {grouped.map(({ project, sessions }) => {
                const isCollapsed = !query.trim() && !!collapsedProjects[project.id];
                const showAll = !!query.trim() || !!expandedLimits[project.id];
                const visibleSessions = showAll ? sessions : sessions.slice(0, INITIAL_VISIBLE);
                const hiddenCount = sessions.length - visibleSessions.length;
                const isSelectedProject = project.id === currentProjectId;

                return (
                  <div
                    key={project.id}
                    className={"oc-dsh-group" + (isSelectedProject ? " is-selected" : "")}
                  >
                    {editingProjId === project.id ? (
                      <form
                        className="oc-dsh-inline-edit"
                        onSubmit={(e) => {
                          e.preventDefault();
                          void saveProjectName(project.id);
                        }}
                      >
                        <Input
                          autoFocus
                          value={editingProjName}
                          onChange={(e) => setEditingProjName(e.target.value)}
                          maxLength={80}
                          onKeyDown={(e) => {
                            if (e.key === "Escape") setEditingProjId(null);
                          }}
                        />
                        <button type="submit" aria-label={t("保存", "Save")}>
                          <Check size={13} />
                        </button>
                        <button type="button" onClick={() => setEditingProjId(null)} aria-label={t("取消", "Cancel")}>
                          <X size={13} />
                        </button>
                      </form>
                    ) : (
                      <div className="oc-dsh-group-row" title={project.workspace || project.name}>
                        <button
                          type="button"
                          className="oc-dsh-group-toggle"
                          aria-expanded={!isCollapsed}
                          onClick={() =>
                            setCollapsedProjects((prev) => ({ ...prev, [project.id]: !isCollapsed }))
                          }
                        >
                          <ChevronRight
                            size={12}
                            className={"oc-dsh-group-caret" + (!isCollapsed ? " is-open" : "")}
                          />
                          {isCollapsed ? <Folder size={14} /> : <FolderOpen size={14} />}
                          <span className="oc-dsh-group-name">{project.name}</span>
                        </button>
                        <div className="oc-dsh-group-actions">
                          <button
                            type="button"
                            title={t(`在「${project.name}」新建会话`, `New session in ${project.name}`)}
                            aria-label={t(`在「${project.name}」新建会话`, `New session in ${project.name}`)}
                            onClick={() => onNewSession(project.id)}
                          >
                            <Plus size={13} />
                          </button>
                          <DropdownMenu.Root>
                            <DropdownMenu.Trigger asChild>
                              <button
                                type="button"
                                aria-label={t("工作区操作", "Workspace actions")}
                                title={t("更多操作", "More actions")}
                              >
                                <MoreHorizontal size={13} />
                              </button>
                            </DropdownMenu.Trigger>
                            <DropdownMenu.Portal>
                              <DropdownMenu.Content className="oc-dropdown-menu" side="right" align="start" sideOffset={6}>
                                <DropdownMenu.Item onSelect={() => onNewSession(project.id)}>
                                  <SquarePen size={14} />
                                  <span>{t("新建会话", "New session")}</span>
                                </DropdownMenu.Item>
                                <DropdownMenu.Item
                                  onSelect={() => {
                                    setEditingProjId(project.id);
                                    setEditingProjName(project.name);
                                  }}
                                >
                                  <Pencil size={14} />
                                  <span>{t("重命名工作区", "Rename workspace")}</span>
                                </DropdownMenu.Item>
                                <DropdownMenu.Item asChild>
                                  <a href={`/api/agent/projects/${project.id}/download`} download>
                                    <Download size={14} />
                                    <span>{t("打包下载 ZIP", "Download ZIP")}</span>
                                  </a>
                                </DropdownMenu.Item>
                                <DropdownMenu.Separator />
                                <DropdownMenu.Item
                                  disabled={project.active}
                                  className="is-danger"
                                  onSelect={() => void removeProject(project.id)}
                                >
                                  <Trash2 size={14} />
                                  <span>
                                    {project.external
                                      ? t("移除工作区（保留磁盘文件）", "Remove workspace (keep files)")
                                      : t("删除工作区与会话", "Delete workspace")}
                                  </span>
                                </DropdownMenu.Item>
                              </DropdownMenu.Content>
                            </DropdownMenu.Portal>
                          </DropdownMenu.Root>
                        </div>
                      </div>
                    )}

                    {!isCollapsed && (
                      <div className="oc-dsh-sessions">
                        {visibleSessions.map((session) => {
                          const isCurrent = session.id === currentTaskId;
                          const isRunning = activeAgent(session.state);
                          if (editingTaskId === session.id) {
                            return (
                              <form
                                key={session.id}
                                className="oc-dsh-inline-edit is-session"
                                onSubmit={(e) => {
                                  e.preventDefault();
                                  void saveTaskTitle(session.id);
                                }}
                              >
                                <Input
                                  autoFocus
                                  value={editingTaskTitle}
                                  onChange={(e) => setEditingTaskTitle(e.target.value)}
                                  maxLength={80}
                                  onKeyDown={(e) => {
                                    if (e.key === "Escape") setEditingTaskId(null);
                                  }}
                                />
                                <button type="submit" aria-label={t("保存", "Save")}>
                                  <Check size={13} />
                                </button>
                                <button type="button" onClick={() => setEditingTaskId(null)} aria-label={t("取消", "Cancel")}>
                                  <X size={13} />
                                </button>
                              </form>
                            );
                          }
                          return (
                            <motion.div
                              key={session.id}
                              layout={enabled ? "position" : false}
                              transition={enabled ? SPRING.fluid : { duration: 0 }}
                              className={"oc-dsh-session-row" + (isCurrent ? " is-active" : "")}
                            >
                              <Link
                                to="/agent"
                                search={{ task: session.id }}
                                className="oc-dsh-session-link"
                                title={session.title}
                              >
                                {isRunning && <LoaderCircle size={12} className="animate-spin oc-dsh-spin" />}
                                <span className="oc-dsh-session-title">{session.title || t("未命名会话", "Untitled session")}</span>
                                <span className="oc-dsh-session-age">
                                  {compactAge(session.updated_at || session.created_at, t)}
                                </span>
                              </Link>
                              <div className="oc-dsh-session-hover-actions">
                                <button
                                  type="button"
                                  title={t("重命名会话", "Rename session")}
                                  aria-label={t("重命名会话", "Rename session")}
                                  onClick={(e) => {
                                    e.preventDefault();
                                    setEditingTaskId(session.id);
                                    setEditingTaskTitle(session.title || "");
                                  }}
                                >
                                  <Pencil size={12} />
                                </button>
                                {!isRunning && (
                                  <button
                                    type="button"
                                    title={t("删除会话", "Delete session")}
                                    aria-label={t("删除会话", "Delete session")}
                                    disabled={busyId === session.id}
                                    onClick={(e) => {
                                      e.preventDefault();
                                      void removeTask(session.id);
                                    }}
                                  >
                                    <Trash2 size={12} />
                                  </button>
                                )}
                              </div>
                            </motion.div>
                          );
                        })}

                        {hiddenCount > 0 && (
                          <button
                            type="button"
                            className="oc-dsh-expand-more"
                            onClick={() => setExpandedLimits((prev) => ({ ...prev, [project.id]: true }))}
                          >
                            {t(`展开其余 ${hiddenCount} 个会话`, `Show ${hiddenCount} more sessions`)}
                          </button>
                        )}
                        {showAll && !query.trim() && sessions.length > INITIAL_VISIBLE && (
                          <button
                            type="button"
                            className="oc-dsh-expand-more"
                            onClick={() => setExpandedLimits((prev) => ({ ...prev, [project.id]: false }))}
                          >
                            {t("收起部分会话", "Show fewer")}
                          </button>
                        )}
                        {!sessions.length && (
                          <button
                            type="button"
                            className="oc-dsh-empty-session"
                            onClick={() => onNewSession(project.id)}
                          >
                            <Plus size={12} />
                            <span>{t("新建会话", "Start a session")}</span>
                          </button>
                        )}
                      </div>
                    )}
                  </div>
                );
              })}

              {!grouped.length && (
                <div className="oc-dsh-tree-empty">
                  <p>{query.trim() ? t("没有匹配的工作区或会话", "No matching workspaces or sessions") : t("暂无工作区", "No workspaces yet")}</p>
                  {!query.trim() && (
                    <Button size="sm" variant="outline" onClick={onOpenCreateWorkspace}>
                      <FolderPlus size={14} />
                      {t("添加第一个工作区", "Add first workspace")}
                    </Button>
                  )}
                </div>
              )}
            </div>

            <div className="oc-dsh-sidebar-footer">
              <button type="button" onClick={onOpenManageWorkspaces}>
                <MoreHorizontal size={14} />
                <span>{t("管理全部工作区", "Manage all workspaces")}</span>
              </button>
            </div>
          </div>
        </motion.aside>
      )}
    </AnimatePresence>
  );
}
