// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { AnimatePresence, motion } from "motion/react";
import {
  Check,
  ChevronLeft,
  ChevronRight,
  Copy,
  Download,
  Film,
  Maximize2,
  Minimize2,
  RefreshCw,
  RotateCcw,
  Workflow,
  X,
} from "lucide-react";
import { Action, useText } from "../common";
import { useInterfaceMotion } from "../motion";
import { terminal, type Asset, type Run } from "../canvas/types";
import { CreationError } from "./error";
import { RunStatus } from "./status";
import { elapsed, totalSeconds } from "./timing";

// Deduplicated background image prefetcher: hovering a card starts decoding the full PNG
// off the critical click path so opening the lightbox is instantaneous.
const prefetchedUrls = new Set<string>();

export function prefetchAssetImage(url?: string | null) {
  if (!url || prefetchedUrls.has(url)) return;
  prefetchedUrls.add(url);
  const img = new Image();
  img.decoding = "async";
  img.src = url;
}

type ExtendedTiming = Run["timing"] & {
  encode_seconds?: number | null;
  denoise_seconds?: number | null;
  decode_seconds?: number | null;
};

function ProgressiveLightboxImage({
  asset,
  alt,
  zoomed,
  onToggleZoom,
}: {
  asset: Asset;
  alt: string;
  zoomed: boolean;
  onToggleZoom: () => void;
}) {
  const [fullReady, setFullReady] = useState(false);

  useEffect(() => {
    let active = true;
    setFullReady(false);
    const loader = new Image();
    loader.decoding = "async";
    loader.src = asset.url;
    const markReady = () => {
      if (active) setFullReady(true);
    };
    if (typeof loader.decode === "function") {
      loader.decode().then(markReady, () => {
        if (loader.complete) markReady();
      });
    } else {
      loader.onload = markReady;
    }
    return () => {
      active = false;
    };
  }, [asset.url]);

  const ratio =
    asset.width && asset.height ? `${asset.width} / ${asset.height}` : "1 / 1";

  return (
    <div
      className={`oc-lightbox-canvas ${zoomed ? "is-zoomed" : ""}`}
      onClick={(e) => {
        e.stopPropagation();
        onToggleZoom();
      }}
    >
      <div
        className="oc-lightbox-frame"
        style={zoomed ? undefined : { aspectRatio: ratio }}
      >
        {asset.thumbnail_url && (
          <img
            className="oc-lightbox-thumb"
            src={asset.thumbnail_url}
            alt=""
            aria-hidden="true"
            decoding="async"
            draggable={false}
          />
        )}
        <img
          className={`oc-lightbox-full ${fullReady ? "is-loaded" : ""}`}
          src={asset.url}
          alt={alt}
          decoding="async"
          draggable={false}
          onLoad={() => setFullReady(true)}
        />
      </div>
    </div>
  );
}

export function CreationLightbox({
  run,
  records,
  now,
  onClose,
  onSelect,
  onReuse,
  onAsFirstFrame,
  onToCanvas,
}: {
  run: Run | null;
  records: Run[];
  now: number;
  onClose: () => void;
  onSelect: (next: Run) => void;
  onReuse: (target: Run, vary?: boolean) => void;
  onAsFirstFrame: (asset: Asset) => void;
  onToCanvas: (target: Run) => Promise<void>;
}) {
  const t = useText();
  const { enabled } = useInterfaceMotion();
  const [zoomed, setZoomed] = useState(false);
  const [copied, setCopied] = useState(false);

  const navRecords = records.filter((r) => r.assets.length > 0);
  const index = run ? navRecords.findIndex((r) => r.id === run.id) : -1;
  const prevRun = index > 0 ? navRecords[index - 1] : null;
  const nextRun =
    index >= 0 && index < navRecords.length - 1 ? navRecords[index + 1] : null;

  useEffect(() => {
    setZoomed(false);
    setCopied(false);
    if (prevRun?.assets[0]?.kind === "image") {
      prefetchAssetImage(prevRun.assets[0].url);
    }
    if (nextRun?.assets[0]?.kind === "image") {
      prefetchAssetImage(nextRun.assets[0].url);
    }
  }, [run?.id, prevRun?.id, nextRun?.id]);

  useEffect(() => {
    if (!run) return;
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
      else if (e.key === "ArrowLeft" && prevRun) onSelect(prevRun);
      else if (e.key === "ArrowRight" && nextRun) onSelect(nextRun);
    };
    window.addEventListener("keydown", onKey);
    return () => {
      document.body.style.overflow = prevOverflow;
      window.removeEventListener("keydown", onKey);
    };
  }, [run, prevRun, nextRun, onClose, onSelect]);

  const timing = run?.timing as ExtendedTiming | undefined;
  const asset = run?.assets[0];
  const isImage = asset?.kind === "image";

  async function copyPrompt() {
    if (!run?.prompt) return;
    try {
      await navigator.clipboard.writeText(run.prompt);
      setCopied(true);
      setTimeout(() => setCopied(false), 1600);
    } catch {
      /* ignore clipboard denial */
    }
  }

  return createPortal(
    <AnimatePresence>
      {run && (
        <motion.div
          className="oc-lightbox-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label={t("作品详情", "Creation viewer")}
          initial={enabled ? { opacity: 0 } : false}
          animate={{ opacity: 1 }}
          exit={enabled ? { opacity: 0 } : undefined}
          transition={{ duration: enabled ? 0.18 : 0, ease: [0.22, 1, 0.36, 1] }}
          onClick={onClose}
        >
          <motion.div
            className="oc-lightbox-shell"
            initial={enabled ? { opacity: 0, scale: 0.965, y: 8 } : false}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            exit={enabled ? { opacity: 0, scale: 0.97, y: 6 } : undefined}
            transition={{ duration: enabled ? 0.22 : 0, ease: [0.22, 1, 0.36, 1] }}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="oc-lightbox-stage">
              {prevRun && (
                <button
                  type="button"
                  className="oc-lightbox-nav oc-lightbox-prev"
                  aria-label={t("上一张", "Previous")}
                  onClick={() => onSelect(prevRun)}
                >
                  <ChevronLeft size={22} />
                </button>
              )}
              {nextRun && (
                <button
                  type="button"
                  className="oc-lightbox-nav oc-lightbox-next"
                  aria-label={t("下一张", "Next")}
                  onClick={() => onSelect(nextRun)}
                >
                  <ChevronRight size={22} />
                </button>
              )}
              {isImage && (
                <button
                  type="button"
                  className="oc-lightbox-zoom-btn"
                  aria-label={zoomed ? t("适应屏幕", "Fit") : t("原图缩放", "Zoom")}
                  onClick={() => setZoomed((z) => !z)}
                >
                  {zoomed ? <Minimize2 size={16} /> : <Maximize2 size={16} />}
                </button>
              )}
              {asset ? (
                asset.kind === "video" ? (
                  <video
                    className="oc-lightbox-video"
                    controls
                    playsInline
                    src={asset.url}
                  />
                ) : (
                  <ProgressiveLightboxImage
                    asset={asset}
                    alt={run.prompt}
                    zoomed={zoomed}
                    onToggleZoom={() => setZoomed((z) => !z)}
                  />
                )
              ) : (
                <div className="oc-lightbox-empty">
                  <RunStatus run={run} now={now} />
                </div>
              )}
            </div>

            <aside className="oc-lightbox-rail">
              <div className="oc-lightbox-rail-head">
                <strong>{run.model}</strong>
                <button
                  type="button"
                  className="oc-lightbox-close"
                  aria-label={t("关闭", "Close")}
                  onClick={onClose}
                >
                  <X size={18} />
                </button>
              </div>

              <div className="oc-lightbox-prompt-box">
                <div className="oc-lightbox-prompt-top">
                  <span>{t("提示词", "Prompt")}</span>
                  <button type="button" onClick={() => void copyPrompt()}>
                    {copied ? <Check size={13} /> : <Copy size={13} />}
                    {copied ? t("已复制", "Copied") : t("复制", "Copy")}
                  </button>
                </div>
                <p>{run.prompt}</p>
              </div>

              <div className="oc-lightbox-metrics">
                <div>
                  <span>{t("分辨率", "Size")}</span>
                  <strong>
                    {asset?.width && asset?.height
                      ? `${asset.width} × ${asset.height}`
                      : `${run.parameters.width} × ${run.parameters.height}`}
                  </strong>
                </div>
                <div>
                  <span>{t("推理耗时", "Render")}</span>
                  <strong>
                    {timing?.generation_seconds != null
                      ? `${timing.generation_seconds.toFixed(2)} s`
                      : elapsed(totalSeconds(run, now))}
                  </strong>
                </div>
                <div>
                  <span>{t("总耗时", "Total")}</span>
                  <strong>
                    {timing?.total_seconds != null
                      ? `${timing.total_seconds.toFixed(2)} s`
                      : elapsed(totalSeconds(run, now))}
                  </strong>
                </div>
                {!run.workflow.startsWith("image-") && (
                  <div>
                    <span>{t("时长", "Duration")}</span>
                    <strong>{(run.parameters.num_frames / 24).toFixed(1)} s</strong>
                  </div>
                )}
              </div>

              {timing?.denoise_seconds != null && (
                <div className="oc-lightbox-breakdown">
                  {timing.encode_seconds != null && (
                    <span>
                      {t("文本编码", "Encode")} {timing.encode_seconds.toFixed(2)}s
                    </span>
                  )}
                  <span>
                    {isImage ? t("6步去噪", "6-step DiT") : t("8步去噪", "8-step DiT")} {timing.denoise_seconds.toFixed(2)}s
                  </span>
                  {timing.decode_seconds != null && (
                    <span>
                      VAE {timing.decode_seconds.toFixed(2)}s
                    </span>
                  )}
                </div>
              )}

              <CreationError
                error={run.state === "failed" ? run.error : undefined}
              />

              <div className="oc-lightbox-actions">
                {asset && (
                  <a
                    className="oc-lightbox-primary-btn"
                    href={asset.url + "?download=true"}
                    download
                  >
                    <Download size={15} />
                    {isImage ? t("下载原图", "Download PNG") : t("下载视频", "Download MP4")}
                  </a>
                )}
                <div className="oc-lightbox-action-grid">
                  <button type="button" onClick={() => onReuse(run, false)}>
                    <RotateCcw size={14} />
                    {t("复用参数", "Reuse")}
                  </button>
                  {terminal(run.state) && (
                    <button type="button" onClick={() => onReuse(run, true)}>
                      <RefreshCw size={14} />
                      {t("再画一张", "Vary")}
                    </button>
                  )}
                  {isImage && asset && (
                    <button
                      type="button"
                      onClick={() => {
                        onAsFirstFrame(asset);
                        onClose();
                      }}
                    >
                      <Film size={14} />
                      {t("作视频首帧", "First frame")}
                    </button>
                  )}
                  {run.assets.length > 0 && (
                    <Action variant="ghost" run={() => onToCanvas(run)}>
                      <Workflow size={14} />
                      {t("发到画布", "Canvas")}
                    </Action>
                  )}
                </div>
              </div>
            </aside>
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>,
    document.body,
  );
}
