// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import {
  ArrowUp,
  Check,
  Download,
  Folder,
  FolderGit2,
  FolderOpen,
  FolderPlus,
  HardDrive,
  LoaderCircle,
  Pencil,
  Plus,
  Search,
  Trash2,
  X,
} from "lucide-react";
import { Button, Input } from "@/onecat/ui";
import { ErrorNotice, Field, Modal, useText } from "./common";
import { api, mutation, refreshData } from "./api";
import { SPRING, useInterfaceMotion } from "./motion";

export type AgentProject = {
  id: string;
  name: string;
  created_at?: number;
  updated_at?: number;
  repository?: string | null;
  path?: string | null;
  external?: boolean;
  task_count?: number;
  active?: boolean;
  workspace?: string;
};

type DirListing = {
  path: string;
  parent: string | null;
  entries: { name: string; path: string }[];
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
  const [createKind, setCreateKind] = useState<"local" | "blank" | "github">("local");
  const [name, setName] = useState("");
  const [repo, setRepo] = useState("");
  const [localPath, setLocalPath] = useState("");
  const [dirData, setDirData] = useState<DirListing | null>(null);
  const [dirLoading, setDirLoading] = useState(false);
  const [search, setSearch] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editingName, setEditingName] = useState("");
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);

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

  async function loadDir(targetPath?: string) {
    setDirLoading(true);
    setError("");
    try {
      const q = targetPath ? `?path=${encodeURIComponent(targetPath)}` : "";
      const result = await api<DirListing>(`/api/agent/directories${q}`);
      setDirData(result);
      setLocalPath(result.path);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setDirLoading(false);
    }
  }

  useEffect(() => {
    if (open && tab === "create" && createKind === "local" && !dirData) {
      void loadDir();
    }
  }, [open, tab, createKind, dirData]);

  const filtered = projects.filter(
    (p) =>
      !search.trim() ||
      p.name.toLowerCase().includes(search.trim().toLowerCase()) ||
      (p.workspace || "").toLowerCase().includes(search.trim().toLowerCase()) ||
      (p.repository || "").toLowerCase().includes(search.trim().toLowerCase()),
  );

  async function handleCreate(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    if (createKind === "local" && !localPath.trim()) return;
    if (createKind !== "local" && !name.trim()) return;
    setBusy(true);
    setError("");
    try {
      const payload: { name: string; repository?: string | null; path?: string | null } = {
        name: name.trim(),
      };
      if (createKind === "local") payload.path = localPath.trim();
      else if (createKind === "github" && repo.trim()) payload.repository = repo.trim();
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
      title={t("工作区管理", "Workspace manager")}
      description={t(
        "挂载本机已有目录、新建空白工作区或导入 GitHub 仓库，按工作区高效组织所有 Agent 会话。",
        "Mount an existing folder, create a blank workspace, or import a GitHub repository.",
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
              {t("全部工作区", "All workspaces")} ({projects.length})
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
            <span>{t("添加工作区", "Add workspace")}</span>
          </button>
        </div>

        <ErrorNotice error={error} />

        {tab === "create" ? (
          <form className="oc-project-create-form" onSubmit={handleCreate}>
            <div className="oc-project-kind-row is-three">
              <button
                type="button"
                className={createKind === "local" ? "is-active" : ""}
                onClick={() => setCreateKind("local")}
              >
                <HardDrive size={14} />
                <span>{t("打开本机目录", "Local folder")}</span>
              </button>
              <button
                type="button"
                className={createKind === "blank" ? "is-active" : ""}
                onClick={() => setCreateKind("blank")}
              >
                <FolderPlus size={14} />
                <span>{t("新建空白区", "Blank workspace")}</span>
              </button>
              <button
                type="button"
                className={createKind === "github" ? "is-active" : ""}
                onClick={() => setCreateKind("github")}
              >
                <FolderGit2 size={14} />
                <span>{t("导入 GitHub", "GitHub repo")}</span>
              </button>
            </div>

            {createKind === "local" && (
              <div className="oc-dir-browser">
                <div className="oc-dir-path-bar">
                  <Button
                    type="button"
                    size="icon-sm"
                    variant="ghost"
                    disabled={dirLoading || !dirData?.parent}
                    title={t("上一级目录", "Parent folder")}
                    onClick={() => dirData?.parent && void loadDir(dirData.parent)}
                  >
                    <ArrowUp size={14} />
                  </Button>
                  <Input
                    value={localPath}
                    onChange={(e) => setLocalPath(e.target.value)}
                    placeholder="/home/ymzx/my-project"
                    onKeyDown={(e) => {
                      if (e.key === "Enter") {
                        e.preventDefault();
                        void loadDir(localPath);
                      }
                    }}
                  />
                  <Button type="button" size="sm" variant="secondary" disabled={dirLoading} onClick={() => void loadDir(localPath)}>
                    {dirLoading ? <LoaderCircle size={13} className="animate-spin" /> : t("打开", "Go")}
                  </Button>
                </div>
                <div className="oc-dir-list">
                  {dirData?.entries.map((entry) => (
                    <button
                      type="button"
                      key={entry.path}
                      className="oc-dir-entry"
                      onClick={() => void loadDir(entry.path)}
                    >
                      <Folder size={14} />
                      <span>{entry.name}</span>
                    </button>
                  ))}
                  {dirData && !dirData.entries.length && (
                    <p className="oc-dir-empty">{t("此目录下没有可见子文件夹，可直接挂载当前目录。", "No subfolders here. You can mount this directory directly.")}</p>
                  )}
                </div>
              </div>
            )}

            <Field
              label={
                createKind === "local"
                  ? t("工作区显示名称（留空则使用目录名）", "Display name (optional, defaults to folder name)")
                  : t("工作区名称", "Workspace name")
              }
            >
              <Input
                autoFocus={createKind !== "local"}
                value={name}
                onChange={(e) => setName(e.target.value)}
                maxLength={80}
                placeholder={
                  createKind === "local"
                    ? localPath.split("/").filter(Boolean).at(-1) || t("例如：1cat-vllm", "e.g. my-repo")
                    : t("例如：前端重构 / 数据分析脚本", "e.g. Web app / Data pipeline")
                }
                required={createKind !== "local"}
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
              {createKind === "local"
                ? t(
                    "DeepSeek Harness 将直接以完全权限在所选目录中工作；之后移除工作区时不会删除磁盘上的原始文件。",
                    "DeepSeek Harness works directly in this folder with full access. Removing the workspace never deletes files on disk.",
                  )
                : t(
                    "项目拥有独立工作目录，DeepSeek Harness 默认以完全权限在该目录中执行命令与读写文件，随时支持打包下载。",
                    "Each workspace gets its own directory where DeepSeek Harness runs with full permissions. Download as ZIP anytime.",
                  )}
            </p>
            <div className="oc-project-form-actions">
              <Button type="button" variant="ghost" onClick={() => setTab("manage")}>
                {t("返回列表", "Back")}
              </Button>
              <Button
                type="submit"
                disabled={
                  busy ||
                  (createKind === "local" ? !localPath.trim() : !name.trim()) ||
                  (createKind === "github" && !repo.trim())
                }
              >
                {busy ? <LoaderCircle className="animate-spin" size={15} /> : <Plus size={15} />}
                {busy
                  ? createKind === "github"
                    ? t("正在克隆仓库…", "Cloning…")
                    : t("正在添加…", "Adding…")
                  : createKind === "local"
                    ? t("挂载此目录并开始", "Mount folder & open")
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
                  placeholder={t("搜索工作区名称或路径…", "Search workspaces…")}
                  aria-label={t("搜索工作区", "Search workspaces")}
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
                          <Button type="submit" size="icon-sm" disabled={busy || !editingName.trim()} aria-label={t("保存", "Save")}>
                            <Check size={14} />
                          </Button>
                          <Button type="button" size="icon-sm" variant="ghost" onClick={() => setEditingId(null)} aria-label={t("取消", "Cancel")}>
                            <X size={14} />
                          </Button>
                        </form>
                      ) : (
                        <>
                          <div className="oc-project-item-main">
                            <div className="oc-project-item-title">
                              {item.external ? <HardDrive size={14} /> : <FolderOpen size={15} />}
                              <strong>{item.name}</strong>
                              {isCurrent && <span className="oc-project-pill is-current">{t("当前", "Active")}</span>}
                              {item.active && (
                                <span className="oc-project-pill is-running">
                                  <LoaderCircle size={10} className="animate-spin" />
                                  {t("运行中", "Running")}
                                </span>
                              )}
                            </div>
                            <div className="oc-project-item-meta">
                              <span>
                                {item.task_count ?? 0} {t("个会话", "sessions")}
                              </span>
                              {item.updated_at && <span>· {formatRelative(item.updated_at, t)}</span>}
                              {item.external && item.path && (
                                <span className="oc-project-repo" title={item.path}>
                                  · {item.path}
                                </span>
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
                                {t("新会话", "Open")}
                              </Button>
                            )}
                            <Button
                              type="button"
                              size="icon-sm"
                              variant="ghost"
                              disabled={busy}
                              title={t("重命名", "Rename")}
                              aria-label={t("重命名", "Rename")}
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
                              title={t("下载 ZIP", "Download ZIP")}
                              aria-label={t("下载 ZIP", "Download ZIP")}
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
                                {busy ? <LoaderCircle size={13} className="animate-spin" /> : item.external ? t("确认移除", "Remove") : t("确认删除", "Delete")}
                              </Button>
                            ) : (
                              <Button
                                type="button"
                                size="icon-sm"
                                variant="ghost"
                                disabled={busy || item.active}
                                title={
                                  item.active
                                    ? t("会话运行中，暂不可操作", "Stop active session first")
                                    : item.external
                                      ? t("移除工作区（不删磁盘目录）", "Remove workspace (keep files)")
                                      : t("删除工作区及其会话", "Delete workspace and sessions")
                                }
                                aria-label={t("删除工作区", "Delete workspace")}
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
                      ? t("没有匹配的工作区", "No matching workspaces")
                      : t("还没有任何工作区，点击上方「添加工作区」开始吧。", "No workspaces yet. Add one to get started.")}
                  </p>
                  {!search.trim() && (
                    <Button size="sm" onClick={() => setTab("create")}>
                      <Plus size={14} />
                      {t("添加第一个工作区", "Add first workspace")}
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
