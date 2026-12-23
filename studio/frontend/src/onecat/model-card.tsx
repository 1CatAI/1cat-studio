// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useId, useRef, useState, type RefObject } from "react";
import { BookOpen, Copy, Download, ExternalLink, LoaderCircle, RefreshCw, UsersRound, Star } from "lucide-react";
import { Button } from "./ui";
import { api, copyText, useQuery } from "./api";
import { Action, bytes, ErrorNotice, Modal, useText } from "./common";
import { Markdown } from "./markdown";
import { safeMarkdownUrl } from "./markdown-url";
import { useModelDialogTransition } from "./model-card-transition";
import "./styles/model-card.css";

type Card = {
  repo_id: string;
  publisher: string;
  publisher_avatar?: string | null;
  endpoint: string;
  source_url: string;
  description: string;
  readme: string;
  base_models: string[];
  tags: string[];
  license: string | null;
  downloads: number | null;
  likes: number | null;
  updated_at: number | null;
  status: "ready" | "stale" | "unavailable";
};
const cardPath = (repo: string) => `/api/models/card?catalog_id=${encodeURIComponent(repo)}`;

// Reuse the preview already displayed in the library while the detail request refreshes.
const MAX_CARD_PREVIEWS = 60;
const previews = new Map<string, Card>();
function rememberPreview(repo: string, card: Card) {
  if (previews.has(repo)) previews.delete(repo);
  previews.set(repo, card);
  while (previews.size > MAX_CARD_PREVIEWS) {
    const oldest = previews.keys().next().value;
    if (oldest === undefined) break;
    previews.delete(oldest);
  }
}
function useModelCard(repo?: string | null) {
  const query = useQuery<Card>(repo ? cardPath(repo) : null, 0, { refreshOnGlobal: false });
  useEffect(() => {
    if (repo && query.data) rememberPreview(repo, query.data);
  }, [repo, query.data]);
  return { ...query, data: query.data ?? (repo ? previews.get(repo) : undefined) };
}

function detectBrand(repo?: string | null): "minimax" | "meta" | null {
  if (!repo) return null;
  const raw = repo.trim().toLowerCase();
  const org = raw.split("/")[0] || raw;
  if (org === "minimax" || org.startsWith("minimax-") || raw.includes("minimax")) {
    return "minimax";
  }
  if (
    org === "meta-models" ||
    org === "meta" ||
    org === "meta-llama" ||
    org.startsWith("meta-")
  ) {
    return "meta";
  }
  return null;
}

function BrandLogo({ brand }: { brand: "minimax" | "meta" }) {
  const uid = useId().replace(/:/g, "");
  if (brand === "meta") {
    const gradId = `meta-g-${uid}`;
    const shadowId = `meta-s-${uid}`;
    return (
      <svg className="oc-brand-svg" viewBox="0 0 36 36" width={36} height={36} fill="none" aria-hidden="true">
        <rect width="36" height="36" rx="9" fill="#ffffff" />
        <defs>
          <linearGradient id={gradId} x1="5" y1="24" x2="31" y2="12" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stopColor="#0064E0" />
            <stop offset="45%" stopColor="#0081FB" />
            <stop offset="100%" stopColor="#00A6FF" />
          </linearGradient>
          <linearGradient id={shadowId} x1="15" y1="13" x2="21" y2="23" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stopColor="#004BB5" stopOpacity="0.85" />
            <stop offset="100%" stopColor="#0081FB" stopOpacity="0" />
          </linearGradient>
        </defs>
        <path
          d="M11.6 11.4C8.4 11.4 6.2 14.9 6.2 18.8C6.2 22.1 7.9 24.4 10.5 24.4C12.7 24.4 14.4 22.8 16.5 19.3L18 16.8L19.5 19.3C21.6 22.8 23.3 24.4 25.5 24.4C28.1 24.4 29.8 22.1 29.8 18.8C29.8 14.9 27.6 11.4 24.4 11.4C22.2 11.4 20.5 12.9 18.8 15.6L18 16.9L17.2 15.6C15.5 12.9 13.8 11.4 11.6 11.4ZM11.5 14.1C12.6 14.1 13.7 15.2 15.2 17.7L15.7 18.5C13.7 21.3 12.3 21.8 10.8 21.8C9.6 21.8 8.9 20.6 8.9 18.7C8.9 16.1 10 14.1 11.5 14.1ZM24.5 14.1C26 14.1 27.1 16.1 27.1 18.7C27.1 20.6 26.4 21.8 25.2 21.8C23.7 21.8 22.3 21.3 20.3 18.5L20.8 17.7C22.3 15.2 23.4 14.1 24.5 14.1Z"
          fill={`url(#${gradId})`}
        />
        <path
          d="M16.5 19.3L18 16.8L19.7 19.6L18.1 21.8L16.5 19.3Z"
          fill={`url(#${shadowId})`}
        />
      </svg>
    );
  }
  const gradId = `mm-g-${uid}`;
  return (
    <svg className="oc-brand-svg" viewBox="0 0 36 36" width={36} height={36} fill="none" aria-hidden="true">
      <rect width="36" height="36" rx="9" fill="#ffffff" />
      <defs>
        <linearGradient id={gradId} x1="6" y1="26" x2="30" y2="10" gradientUnits="userSpaceOnUse">
          <stop offset="0%" stopColor="#E6245E" />
          <stop offset="52%" stopColor="#FF3D68" />
          <stop offset="100%" stopColor="#FF7A45" />
        </linearGradient>
      </defs>
      {/* Official MiniMax multi-wave geometric mark */}
      <rect x="6.5" y="14.5" width="3.4" height="7" rx="1.7" fill={`url(#${gradId})`} />
      <rect x="11.4" y="10.2" width="3.4" height="15.6" rx="1.7" fill={`url(#${gradId})`} />
      <rect x="16.3" y="7.5" width="3.4" height="21" rx="1.7" fill={`url(#${gradId})`} />
      <rect x="21.2" y="10.2" width="3.4" height="15.6" rx="1.7" fill={`url(#${gradId})`} />
      <rect x="26.1" y="14.5" width="3.4" height="7" rx="1.7" fill={`url(#${gradId})`} />
    </svg>
  );
}

function PublisherMark({ avatar, repo }: { avatar?: string | null; repo?: string | null }) {
  const [failed, setFailed] = useState<string>();
  const brand = detectBrand(repo);
  if (brand) {
    return (
      <span className="oc-publisher-mark is-brand" aria-hidden="true">
        <BrandLogo brand={brand} />
      </span>
    );
  }
  return <span className="oc-publisher-mark" aria-hidden="true">
    {avatar && failed !== avatar
      ? <img src={avatar} alt="" width={36} height={36} onError={() => setFailed(avatar)} />
      : <UsersRound size={18} />}
  </span>;
}

export function ModelPublisherAvatar({ repo }: { repo?: string | null }) {
  const brand = detectBrand(repo);
  const { data } = useModelCard(brand ? null : repo);
  return <PublisherMark avatar={data?.publisher_avatar} repo={repo} />;
}

export function ModelIdentity({ repo, onOpen }: { repo: string; onOpen: (button: HTMLButtonElement) => void }) {
  const hostRef = useRef<HTMLDivElement>(null);
  const [visible, setVisible] = useState(() => previews.has(repo) || typeof IntersectionObserver === "undefined");
  useEffect(() => {
    if (visible) return;
    const node = hostRef.current;
    if (!node || typeof IntersectionObserver === "undefined") {
      setVisible(true);
      return;
    }
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting)) {
          setVisible(true);
          observer.disconnect();
        }
      },
      { rootMargin: "280px 0px" },
    );
    observer.observe(node);
    return () => observer.disconnect();
  }, [visible]);
  const { data } = useModelCard(visible ? repo : null);
  const t = useText();
  const publisher = repo.split("/")[0];
  return <div className="oc-model-identity" ref={hostRef}>
    <button className="oc-model-publisher" onClick={event => onOpen(event.currentTarget)} aria-label={`${t("查看模型介绍", "About this model")} · ${repo}`}>
      <PublisherMark avatar={data?.publisher_avatar} repo={repo} />
      <span><strong>{publisher}</strong><small title={repo}>{repo}</small></span>
      <BookOpen size={16} />
    </button>
    {data?.description && <p className="oc-model-description" title={data.description}>{data.description}</p>}
  </div>;
}

export function ModelCard({ repo, name, quantization, size, onClose, returnFocusRef }: {
  repo: string; name: string; quantization: string; size: number | null; onClose: () => void;
  returnFocusRef: RefObject<HTMLElement | null>;
}) {
  const t = useText();
  const { data, error, refresh } = useModelCard(repo);
  const { setDetail, dismiss } = useModelDialogTransition(returnFocusRef, onClose);
  const [reloading, setReloading] = useState(false);
  const [reloadError, setReloadError] = useState("");
  const publisher = repo.split("/")[0];
  const endpoint = data?.endpoint || "https://modelscope.cn";
  const source = data?.source_url || `${endpoint}/models/${repo}`;
  function modelUrl(value: string) {
    if (!safeMarkdownUrl(value)) return undefined;
    if (/^[a-z][a-z0-9+.-]*:|^\/\/|^#/i.test(value)) return value;
    // README-relative images and files belong to the publisher, never Studio's origin.
    try {
      const path = new URL(value, "https://model-card.invalid/").pathname.replace(/^\//, "");
      return `${endpoint}/api/v1/models/${repo}/repo?Revision=master&FilePath=${encodeURIComponent(decodeURIComponent(path))}`;
    } catch { return undefined; }
  }
  return <Modal open onOpenChange={open => { if (!open) dismiss(); }} title={name} returnFocusRef={returnFocusRef}
    footer={<><Button variant="ghost" disabled={reloading} onClick={async () => {
      setReloading(true); setReloadError("");
      try { await api(cardPath(repo) + "&refresh=true"); refresh(); }
      catch (error) { setReloadError((error as Error).message); }
      finally { setReloading(false); }
    }}><RefreshCw size={14} className={reloading ? "animate-spin" : ""} />{t("刷新介绍", "Refresh details")}</Button>
      <Button variant="outline" asChild><a href={source} target="_blank" rel="noopener noreferrer">ModelScope <ExternalLink size={14} /></a></Button></>}>
    <div ref={setDetail} className="oc-model-card-detail">
      <ErrorNotice error={error || reloadError} />
      <div className="oc-model-source-heading">
        <PublisherMark avatar={data?.publisher_avatar} repo={repo} />
        <div><strong><a href={source} target="_blank" rel="noopener noreferrer">{publisher}</a></strong><div className="oc-model-repo"><span>{repo}</span><Action variant="ghost" run={() => copyText(repo)} success={t("已复制", "Copied")}><Copy size={14} /><span className="sr-only">{t("复制仓库名", "Copy repository ID")}</span></Action></div></div>
      </div>
      <dl className="oc-model-facts">
        <div><dt>{t("版本发布者", "Published by")}</dt><dd>{publisher}</dd></div>
        <div><dt>{t("量化", "Quantization")}</dt><dd>{quantization}{size != null && ` · ${bytes(size)}`}</dd></div>
        {!!data?.base_models.length && <div className="oc-model-base"><dt>{t("基础模型 / 原作者", "Base model / original author")}</dt><dd>{data.base_models.map(base => <a key={base} href={`${endpoint}/models/${base}`} target="_blank" rel="noopener noreferrer">{base} <ExternalLink size={12} /></a>)}</dd></div>}
        {data?.license && <div><dt>{t("模型许可", "Model license")}</dt><dd>{data.license}</dd></div>}
        {!!data?.updated_at && <div><dt>{t("仓库更新", "Repository updated")}</dt><dd>{new Date(data.updated_at * 1000).toLocaleDateString()}</dd></div>}
      </dl>
      {data && <div className="oc-model-stats">
        {data.downloads != null && <span title={t("ModelScope 下载次数", "ModelScope downloads")}><Download size={14} />{data.downloads.toLocaleString()}</span>}
        {data.likes != null && <span title={t("ModelScope 收藏", "ModelScope stars")}><Star size={14} />{data.likes.toLocaleString()}</span>}
        {data.status === "stale" && <span>{t("离线缓存", "Cached copy")}</span>}
      </div>}
      {!!data?.tags.length && <div className="oc-model-tags">{data.tags.slice(0, 8).map(tag => <span key={tag}>{tag}</span>)}</div>}
      <div className="oc-model-readme">
        <h3>{t("发布者介绍", "Publisher's model card")} <span>ModelScope</span></h3>
        {!data ? !error && <LoaderCircle className="animate-spin" aria-label={t("读取模型介绍", "Loading model card")} />
          : data.readme ? <Markdown text={data.readme} urlTransform={modelUrl} />
          : <p className="oc-muted">{data.description || (data.status === "unavailable" ? t("暂时无法读取模型介绍，可重试或查看原页。", "Model card is unavailable. Retry or open the source page.") : t("发布者尚未提供模型介绍。", "The publisher has not provided a model card."))}</p>}
      </div>
    </div>
  </Modal>;
}
