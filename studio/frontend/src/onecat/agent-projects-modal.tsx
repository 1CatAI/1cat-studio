// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import {
  Check,
  Download,
  FolderGit2,
  FolderOpen,
  FolderPlus,
  LoaderCircle,
  Pencil,
  Plus,
  Search,
  Trash2,
  X,
} from "lucide-react";
import { Button, Input } from "@/onecat/ui";
import { ErrorNotice, Field, Modal, useText } from "./common";
import { mutation, refreshData } from "./api";
import { MOTION, SPRING, useInterfaceMotion } from "./motion";

export type AgentProject = {
  id: string;
  name: string;
  created_at?: number;
  updated_at?: number;
  repository?: string | null;
  task_count?: number;
  active?: boolean;
  workspace?: string;
};

function formatRelative(ts?: number, t?: (zh: string, en: string) => string) {
  if (!ts || !t) return "";
  const delta = Math.max(0, Date.now() / 1000 - ts);
  if (delta < 60) return t("刚刚", "Just now");
  if (delta < 3600) return t(`${Math.floor(delta / 60)} 分钟前`, `${Math.floor(delta / 60)}m ago`);
  if (delta < 86400) return t(`${Math.floor(delta / 3600)} 小时前`, `${Math.floor(delta / 3600)}h ago`);
  return t(`${Math.floor(delta / 86400)} 天前`, `${Math.floor(delta / 86400)}d ago`);
}

export function AgentProjectsModal({
  open,
  onOpenChange,
  projects,
  currentProjectId,
  initialMode = "manage",
  onSelectProject,
  onCreatedProject,
  onDeletedCurrent,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  projects: AgentProject[];
  currentProjectId: string;
  initialMode?: "manage" | "create";
  onSelectProject: (id: string) => void;
  onCreatedProject: (project: AgentProject) => void;
  onDeletedCurrent: (remainingId: string) => void;
}) {
  const t = useText();
  const { enabled } = useInterfaceMotion();
  const [tab, setTab] = useState<"manage" | "create">(initialMode);
  const [createKind, setCreateKind] = useState<"blank" | "github">("blank");
  const [name, setName] = useState("");
  const [repo, setRepo] = useState("");
  const [search, setSearch] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editingName, setEditingName] = useState("");
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);

  // Sync tab when modal opens
  const [lastOpen, setLastOpen] = useState(open);
  if (open !== lastOpen) {
    setLastOpen(open);
    if (open) {
      setTab(initialMode);
      setError("");
      setEditingId(null);
      setConfirmDeleteId(null);
    }
  }

  const filtered = projects.filter(
    (p) =>
      !search.trim() ||
      p.name.toLowerCase().includes(search.trim().toLowerCase()) ||
      (p.repository || "").toLowerCase().includes(search.trim().toLowerCase()),
  );

  async function handleCreate(e: React.FormEvent) {
    e.preventDefault();
    if (busy || !name.trim()) return;
    setBusy(true);
    setError("");
    try {
      const payload: { name: string; repository?: string | null } = { name: name.trim() };
      if (createKind === "github" && repo.trim()) payload.repository = repo.trim();
      const created = await mutation<AgentProject>("/api/agent/projects", payload);
      setName("");
      setRepo("");
      refreshData();
      onCreatedProject(created);
      onOpenChange(false);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function handleRename(id: string) {
    if (busy || !editingName.trim()) return;
    setBusy(true);
    setError("");
    try {
      await mutation(`/api/agent/projects/${id}`, { name: editingName.trim() }, "PATCH");
      setEditingId(null);
      refreshData();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function handleDelete(id: string) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      await mutation(`/api/agent/projects/${id}`, undefined, "DELETE");
      setConfirmDeleteId(null);
      refreshData();
      if (id === currentProjectId) {
        const next = projects.find((p) => p.id !== id)?.id || "";
        onDeletedCurrent(next);
      }
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal
      open={open}
      onOpenChange={onOpenChange}
      title={t("Agent 项目管理", "Agent project manager")}
      description={t(
        "创建、切换、重命名、导入 GitHub 仓库或清理项目工作区。",
        "Create, switch, rename, import GitHub repositories, or clean up project workspaces.",
      )}
    >
      <div className="oc-project-manager">
        <div className="oc-project-tabs" role="tablist">
          <button
            type="button"
            role="tab"
            aria-selected={tab === "manage"}
            className={tab === "manage" ? "is-active" : ""}
            onClick={() => {
              setTab("manage");
              setError("");
            }}
          >
            <FolderOpen size={14} />
            <span>
              {t("全部项目", "All projects")} ({projects.length})
            </span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === "create"}
            className={tab === "create" ? "is-active" : ""}
            onClick={() => {
              setTab("create");
              setError("");
            }}
          >
            <FolderPlus size={14} />
            <span>{t("新建项目", "New project")}</span>
          </button>
        </div>

        <ErrorNotice error={error} />

        {tab === "create" ? (
          <form className="oc-project-create-form" onSubmit={handleCreate}>
            <div className="oc-project-kind-row">
              <button
                type="button"
                className={createKind === "blank" ? "is-active" : ""}
                onClick={() => setCreateKind("blank")}
              >
                <FolderPlus size={14} />
                <span>{t("空白工作区", "Blank workspace")}</span>
              </button>
              <button
                type="button"
                className={createKind === "github" ? "is-active" : ""}
                onClick={() => setCreateKind("github")}
              >
                <FolderGit2 size={14} />
                <span>{t("导入 GitHub 仓库", "Import GitHub repo")}</span>
              </button>
            </div>
            <Field label={t("项目名称", "Project name")}>
              <Input
                autoFocus
                value={name}
                onChange={(e) => setName(e.target.value)}
                maxLength={80}
                placeholder={t("例如：前端重构 / 数据分析脚本", "e.g. Web app / Data pipeline")}
                required
              />
            </Field>
            {createKind === "github" && (
              <Field label={t("公开 GitHub HTTPS 地址", "Public GitHub HTTPS URL")}>
                <Input
                  value={repo}
                  onChange={(e) => {
                    const val = e.target.value;
                    setRepo(val);
                    if (!name.trim()) {
                      const match = val.match(/github\.com\/[^/]+\/([^/.]+)/i);
                      if (match) setName(match[1]);
                    }
                  }}
                  placeholder="https://github.com/owner/repo"
                  maxLength={200}
                  required
                />
              </Field>
            )}
            <p className="oc-agent-note">
              {t(
                "项目拥有独立工作目录，DeepSeek Harness 默认以完全权限在该目录中执行命令与读写文件，随时支持打包下载。",
                "Each project gets its own workspace directory where DeepSeek Harness runs with full permissions. Download as ZIP anytime.",
              )}
            </p>
            <div className="oc-project-form-actions">
              <Button type="button" variant="ghost" onClick={() => setTab("manage")}>
                {t("返回列表", "Back")}
              </Button>
              <Button
                type="submit"
                disabled={busy || !name.trim() || (createKind === "github" && !repo.trim())}
              >
                {busy ? <LoaderCircle className="animate-spin" size={15} /> : <Plus size={15} />}
                {busy
                  ? createKind === "github"
                    ? t("正在克隆仓库…", "Cloning…")
                    : t("正在创建…", "Creating…")
                  : t("创建并进入", "Create & open")}
              </Button>
            </div>
          </form>
        ) : (
          <div className="oc-project-list-wrap">
            {projects.length > 3 && (
              <div className="oc-project-search">
                <Search size={14} />
                <Input
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                  placeholder={t("搜索项目名称或仓库…", "Search projects…")}
                  aria-label={t("搜索项目", "Search projects")}
                />
              </div>
            )}
            <div className="oc-project-list">
              <AnimatePresence initial={false}>
                {filtered.map((item) => {
                  const isCurrent = item.id === currentProjectId;
                  const isEditing = editingId === item.id;
                  const isConfirming = confirmDeleteId === item.id;
                  return (
                    <motion.div
                      key={item.id}
                      layout={enabled ? "position" : false}
                      initial={enabled ? { opacity: 0, y: 6 } : false}
                      animate={{ opacity: 1, y: 0 }}
                      exit={enabled ? { opacity: 0, scale: 0.97 } : undefined}
                      transition={enabled ? SPRING.fluid : { duration: 0 }}
                      className={"oc-project-item" + (isCurrent ? " is-current" : "")}
                    >
                      {isEditing ? (
                        <form
                          className="oc-project-rename-row"
                          onSubmit={(e) => {
                            e.preventDefault();
                            void handleRename(item.id);
                          }}
                        >
                          <Input
                            autoFocus
                            value={editingName}
                            onChange={(e) => setEditingName(e.target.value)}
                            maxLength={80}
                          />
                          <Button
                            type="submit"
                            size="icon-sm"
                            disabled={busy || !editingName.trim()}
                            aria-label={t("保存", "Save")}
                          >
                            <Check size={14} />
                          </Button>
                          <Button
                            type="button"
                            size="icon-sm"
                            variant="ghost"
                            onClick={() => setEditingId(null)}
                            aria-label={t("取消", "Cancel")}
                          >
                            <X size={14} />
                          </Button>
                        </form>
                      ) : (
                        <>
                          <div className="oc-project-item-main">
                            <div className="oc-project-item-title">
                              <FolderOpen size={15} />
                              <strong>{item.name}</strong>
                              {isCurrent && (
                                <span className="oc-project-pill is-current">
                                  {t("当前", "Active")}
                                </span>
                              )}
                              {item.active && (
                                <span className="oc-project-pill is-running">
                                  <LoaderCircle size={10} className="animate-spin" />
                                  {t("运行中", "Running")}
                                </span>
                              )}
                            </div>
                            <div className="oc-project-item-meta">
                              <span>
                                {item.task_count ?? 0} {t("个任务", "tasks")}
                              </span>
                              {item.updated_at && (
                                <span>· {formatRelative(item.updated_at, t)}</span>
                              )}
                              {item.repository && (
                                <span className="oc-project-repo" title={item.repository}>
                                  · {item.repository.replace(/^https?:\/\/github\.com\//i, "")}
                                </span>
                              )}
                            </div>
                          </div>
                          <div className="oc-project-item-actions">
                            {!isCurrent && (
                              <Button
                                type="button"
                                size="sm"
                                variant="secondary"
                                disabled={busy}
                                onClick={() => {
                                  onSelectProject(item.id);
                                  onOpenChange(false);
                                }}
                              >
                                {t("切换", "Open")}
                              </Button>
                            )}
                            <Button
                              type="button"
                              size="icon-sm"
                              variant="ghost"
                              disabled={busy}
                              title={t("重命名项目", "Rename project")}
                              aria-label={t("重命名项目", "Rename project")}
                              onClick={() => {
                                setConfirmDeleteId(null);
                                setEditingId(item.id);
                                setEditingName(item.name);
                              }}
                            >
                              <Pencil size={14} />
                            </Button>
                            <Button
                              type="button"
                              size="icon-sm"
                              variant="ghost"
                              asChild
                              title={t("下载项目 ZIP", "Download project ZIP")}
                              aria-label={t("下载项目 ZIP", "Download project ZIP")}
                            >
                              <a href={`/api/agent/projects/${item.id}/download`} download>
                                <Download size={14} />
                              </a>
                            </Button>
                            {isConfirming ? (
                              <Button
                                type="button"
                                size="sm"
                                variant="destructive"
                                disabled={busy || item.active}
                                onClick={() => void handleDelete(item.id)}
                              >
                                {busy ? (
                                  <LoaderCircle size={13} className="animate-spin" />
                                ) : (
                                  t("确认删除", "Confirm")
                                )}
                              </Button>
                            ) : (
                              <Button
                                type="button"
                                size="icon-sm"
                                variant="ghost"
                                disabled={busy || item.active}
                                title={
                                  item.active
                                    ? t("任务运行中，暂不可删除", "Stop active task before deleting")
                                    : t("删除项目及其任务", "Delete project and its tasks")
                                }
                                aria-label={t("删除项目", "Delete project")}
                                onClick={() => setConfirmDeleteId(item.id)}
                              >
                                <Trash2 size={14} />
                              </Button>
                            )}
                          </div>
                        </>
                      )}
                    </motion.div>
                  );
                })}
              </AnimatePresence>
              {!filtered.length && (
                <div className="oc-project-empty">
                  <p>
                    {search.trim()
                      ? t("没有匹配的项目", "No matching projects")
                      : t("还没有任何 Agent 项目，点击上方「新建项目」开始吧。", "No Agent projects yet. Create one to get started.")}
                  </p>
                  {!search.trim() && (
                    <Button size="sm" onClick={() => setTab("create")}>
                      <Plus size={14} />
                      {t("创建第一个项目", "Create first project")}
                    </Button>
                  )}
                </div>
              )}
            </div>
          </div>
        )}
      </div>
    </Modal>
  );
}
