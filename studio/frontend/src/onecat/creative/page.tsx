// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useRef, useState } from "react";
import { Link, useNavigate } from "@tanstack/react-router";
import { AnimatePresence, motion } from "motion/react";
import {
  ArrowUp,
  Download,
  Film,
  Image as ImageIcon,
  Plus,
  RefreshCw,
  Workflow,
  X,
  LoaderCircle,
  Clock3,
} from "lucide-react";
import { Button } from "@/onecat/ui";
import { Switch } from "@/onecat/ui";
import { api, mutation, refreshData, useQuery } from "../api";
import { Action, ErrorNotice, Modal, bytes, useText } from "../common";
import { useBrowserState } from "../browser-state";
import { MOTION, useInterfaceMotion, Segments } from "../motion";
import {
  id,
  makeNode,
  terminal,
  type Asset,
  type Project,
  type Run,
} from "../canvas/types";
import { RunStatus } from "./status";
import { elapsed, totalSeconds } from "./timing";
import { aspectRatio, sizeForRatio } from "./output-sizes";
import { CreativePrompt, OutputFields, type CreativeModel, type ModelVariant } from "./form";
import { CREATIVE_MODEL_EVENT, useH3ImageStatus } from "./h3-image-loader";
import { CreationLightbox, prefetchAssetImage } from "./lightbox";
import { CreationError } from "./error";
import "./style.css";

type Kind = "video" | "image";
type Ref = {
  asset_id: string;
  role: "first" | "last" | "reference";
  asset: Asset;
};
type Draft = {
  model: string;
  prompt: string;
  width: number;
  height: number;
  num_frames: number;
  seed: number;
  min_generation_area: number;
  ref_image_size: "match" | "max";
  references: Ref[];
  fast: boolean;
};
type Model = CreativeModel;
type Prepared = {
  id: string;
  impacts: { kind: string; id: string; name: string }[];
  download_bytes: number;
};
type Pending = { prepared: Prepared; requestKey: string };
const initial = (kind: Kind): Draft => ({
  model: kind === "video" ? "h3-video-int8" : "h3-image-int8",
  prompt: "",
  width: kind === "video" ? 960 : 1024,
  height: kind === "video" ? 544 : 1024,
  num_frames: kind === "video" ? 124 : 107,
  seed: 42,
  min_generation_area: 4194304,
  ref_image_size: "match",
  references: [],
  fast: false,
});
const newSeed = () =>
  crypto.getRandomValues(new Uint32Array(1))[0] % 2147483647;
const intent = (draft: Draft) => ({
  model: draft.model,
  prompt: draft.prompt,
  width: draft.width,
  height: draft.height,
  num_frames: draft.num_frames,
  seed: draft.seed,
  ...(draft.model.startsWith("h3-image-")
    ? { min_generation_area: draft.min_generation_area }
    : {}),
  ...(draft.model === "h3-video-int8"
    ? { ref_image_size: draft.ref_image_size }
    : {}),
  fast: draft.fast === true,
  references: draft.references.map(({ asset_id, role }) => ({
    asset_id,
    role,
  })),
});
function restoreDraft(raw: unknown, kind: Kind): Draft {
  const fallback = initial(kind);
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return fallback;
  const value = raw as Partial<Draft>;
  const number = (v: unknown, defaultValue: number) =>
    typeof v === "number" && Number.isFinite(v) ? v : defaultValue;
  return {
    ...fallback,
    model: typeof value.model === "string" && value.model ? value.model : fallback.model,
    prompt: typeof value.prompt === "string" ? value.prompt : "",
    width: number(value.width, fallback.width),
    height: number(value.height, fallback.height),
    num_frames: number(value.num_frames, fallback.num_frames),
    seed: number(value.seed, 42),
    min_generation_area: number(value.min_generation_area, 4194304),
    ref_image_size: value.ref_image_size === "max" ? "max" : "match",
    fast: kind === "video" && value.fast === true,
    references:
      kind === "video" && Array.isArray(value.references)
        ? value.references
            .filter(
              (r) =>
                r &&
                typeof r.asset_id === "string" &&
                ["first", "last", "reference"].includes(r.role) &&
                r.asset &&
                typeof r.asset.url === "string",
            )
            .slice(0, 12)
        : [],
  };
}

export default function CreativePage() {
  const t = useText(),
    navigate = useNavigate(),
    { enabled } = useInterfaceMotion();
  const [savedKind, setKind] = useBrowserState<Kind>(
    "onecat:creative-kind",
    "video",
    true,
  );
  const kind = savedKind === "image" ? "image" : "video";
  const [videoDraft, setVideoDraft] = useBrowserState<Draft>(
    "onecat:creative-draft:video",
    initial("video"),
    true,
  );
  const [imageDraft, setImageDraft] = useBrowserState<Draft>(
    "onecat:creative-draft:image",
    initial("image"),
    true,
  );
  const storedDraft = kind === "video" ? videoDraft : imageDraft;
  const setDraft = kind === "video" ? setVideoDraft : setImageDraft;
  const draft = restoreDraft(storedDraft, kind);
  const { data: catalog, error: catalogError } = useQuery<{ models: Model[] }>(
    "/api/creative/catalog",
    10000,
  );
  const { data: nativeStatus } = useH3ImageStatus(true);
  const activeNativeVideo = nativeStatus?.active_video_service || null;
  const activeNativeImage = nativeStatus?.active_service || null;
  const {
    data: history,
    error: historyError,
    refresh,
  } = useQuery<{ items: Run[]; next_cursor: string | null }>(
    "/api/creative/generations",
    8000,
  );
  const hasActiveHistory = (history?.items || []).some((r) => !terminal(r.state));
  useQuery<{ items: Run[]; next_cursor: string | null }>(
    hasActiveHistory ? "/api/creative/generations" : null,
    1500,
  );
  const [older, setOlder] = useState<Run[]>([]),
    [cursor, setCursor] = useState<string | null | undefined>();
  const [submitted, setSubmitted] = useState<Run[]>([]),
    [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  const [pending, setPending] = useState<Pending | null>(null),
    [uploading, setUploading] = useState(false);
  const [detail, setDetail] = useState<Run | null>(null);
  const [tracked, setTracked] = useState<Record<string, Run>>({});
  const [deletingIds, setDeletingIds] = useState<Record<string, boolean>>({});
  const [dismissedIds, setDismissedIds] = useState<Record<string, boolean>>({});
  const [now, setNow] = useState(Date.now() / 1000);
  const lock = useRef(false),
    promptRef = useRef<HTMLTextAreaElement>(null),
    alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);
  const nearestFrame = (frames: number[], target: number) =>
    !frames.length
      ? target
      : frames.includes(target)
        ? target
        : [...frames].sort((a, b) => Math.abs(a - target) - Math.abs(b - target))[0];

  useEffect(() => {
    const onHeaderSelect = (e: Event) => {
      const nextId = (e as CustomEvent<string>).detail;
      if (typeof nextId === "string" && nextId.startsWith("h3-image-")) {
        setKind("image");
        setImageDraft((prev) => {
          const cur = restoreDraft(prev, "image");
          const targetModel = catalog?.models.find((m) => m.id === nextId);
          const sizes = targetModel?.sizes || [];
          const size = sizes.some(([w, h]) => w === cur.width && h === cur.height)
            ? [cur.width, cur.height]
            : sizeForRatio(sizes, [cur.width, cur.height], aspectRatio(cur.width, cur.height)) || sizes[0];
          return {
            ...cur,
            model: nextId,
            ...(size ? { width: size[0], height: size[1] } : {}),
          };
        });
      } else if (nextId === "h3-video-int8") {
        setKind("video");
        setVideoDraft((prev) => {
          const cur = restoreDraft(prev, "video");
          const targetModel = catalog?.models.find((m) => m.id === nextId);
          const sizes = targetModel?.sizes || [];
          const size = sizes.some(([w, h]) => w === cur.width && h === cur.height)
            ? [cur.width, cur.height]
            : sizeForRatio(sizes, [cur.width, cur.height], aspectRatio(cur.width, cur.height)) || sizes[0];
          const frames = targetModel?.frames || [73, 124, 192, 243, 362];
          return {
            ...cur,
            model: nextId,
            fast: false,
            ...(size ? { width: size[0], height: size[1] } : {}),
            num_frames: nearestFrame(frames, cur.num_frames),
          };
        });
      }
    };
    window.addEventListener(CREATIVE_MODEL_EVENT, onHeaderSelect);
    return () => window.removeEventListener(CREATIVE_MODEL_EVENT, onHeaderSelect);
  }, [setKind, setImageDraft, setVideoDraft, catalog]);

  // Auto-sync the composer form only when the active native model transitions or on first catalog
  // migration of stale legacy vLLM drafts, so manual dropdown switches are never snapped back.
  const syncedNativeVidRef = useRef<string | null>(null);
  const migratedLegacyVidRef = useRef(false);
  useEffect(() => {
    if (!catalog?.models?.length) return;
    const nativeVid = catalog.models.find((m) => m.id === "h3-video-int8" && m.runtime_available);
    if (!nativeVid) return;
    const activeVidRunning =
      activeNativeVideo &&
      activeNativeVideo.checkpoint === "h3-video-int8" &&
      ["ready", "loading"].includes(activeNativeVideo.instance?.state || "");
    const activeKey = activeVidRunning ? `${activeNativeVideo.id}:${activeNativeVideo.checkpoint}` : null;
    const transitionSync = Boolean(activeKey && syncedNativeVidRef.current !== activeKey);
    if (!activeKey) syncedNativeVidRef.current = null;

    setVideoDraft((prev) => {
      const curVid = restoreDraft(prev, "video");
      const curVidModel = catalog.models.find((m) => m.id === curVid.model);
      const isLegacyVid = ["h3", "h3-turbo8", "h3-int8-20step", "h3-fasth3"].includes(curVid.model);
      const legacyMigrate = !migratedLegacyVidRef.current && isLegacyVid && (curVidModel?.download_bytes ?? 1) > 0;
      if (transitionSync) syncedNativeVidRef.current = activeKey;
      if (!migratedLegacyVidRef.current) migratedLegacyVidRef.current = true;
      if (curVid.model === "h3-video-int8" || (!transitionSync && !legacyMigrate)) return prev;
      const sizes = nativeVid.sizes || [];
      const size = sizes.some(([w, h]) => w === curVid.width && h === curVid.height)
        ? [curVid.width, curVid.height]
        : sizeForRatio(sizes, [curVid.width, curVid.height], aspectRatio(curVid.width, curVid.height)) || sizes[0];
      return {
        ...curVid,
        model: "h3-video-int8",
        fast: false,
        ...(size ? { width: size[0], height: size[1] } : {}),
        num_frames: nearestFrame(nativeVid.frames, curVid.num_frames),
        references: curVid.references.map((r) => ({ ...r, role: "reference" as const })),
      };
    });
  }, [catalog, activeNativeVideo?.id, activeNativeVideo?.checkpoint, activeNativeVideo?.instance?.state, setVideoDraft]);

  const syncedNativeImgRef = useRef<string | null>(null);
  const migratedLegacyImgRef = useRef(false);
  useEffect(() => {
    if (!catalog?.models?.length) return;
    const activeImgRunning =
      activeNativeImage &&
      activeNativeImage.checkpoint?.startsWith("h3-image-") &&
      ["ready", "loading"].includes(activeNativeImage.instance?.state || "");
    const activeKey = activeImgRunning ? `${activeNativeImage.id}:${activeNativeImage.checkpoint}` : null;
    const transitionSync = Boolean(activeKey && syncedNativeImgRef.current !== activeKey);
    if (!activeKey) syncedNativeImgRef.current = null;
    const targetId = activeImgRunning ? activeNativeImage.checkpoint! : "h3-image-int8";
    const nativeImg = catalog.models.find((m) => m.id === targetId && m.runtime_available);
    if (!nativeImg) return;

    setImageDraft((prev) => {
      const curImg = restoreDraft(prev, "image");
      const curImgModel = catalog.models.find((m) => m.id === curImg.model);
      const isLegacyImg = ["z-image", "z-image-turbo"].includes(curImg.model);
      const legacyMigrate = !migratedLegacyImgRef.current && isLegacyImg && (curImgModel?.download_bytes ?? 1) > 0;
      if (transitionSync) syncedNativeImgRef.current = activeKey;
      if (!migratedLegacyImgRef.current) migratedLegacyImgRef.current = true;
      if (curImg.model === nativeImg.id || (!transitionSync && !legacyMigrate)) return prev;
      const sizes = nativeImg.sizes || [];
      const size = sizes.some(([w, h]) => w === curImg.width && h === curImg.height)
        ? [curImg.width, curImg.height]
        : sizeForRatio(sizes, [curImg.width, curImg.height], aspectRatio(curImg.width, curImg.height)) || sizes[0];
      return {
        ...curImg,
        model: nativeImg.id,
        ...(size ? { width: size[0], height: size[1] } : {}),
      };
    });
  }, [catalog, activeNativeImage?.id, activeNativeImage?.checkpoint, activeNativeImage?.instance?.state, setImageDraft]);
  const hasAnyActiveRun =
    hasActiveHistory ||
    submitted.some((r) => !terminal(r.state)) ||
    Object.values(tracked).some((r) => !terminal(r.state));
  useEffect(() => {
    if (!hasAnyActiveRun) return;
    setNow(Date.now() / 1000);
    const timer = setInterval(() => {
      if (!document.hidden) setNow(Date.now() / 1000);
    }, 1000);
    return () => clearInterval(timer);
  }, [hasAnyActiveRun]);
  const isNativeVideo = draft.model === "h3-video-int8";
  const partition = isNativeVideo || draft.references.some((r) => r.role === "reference") ? "ref2va" : "fl2va";
  const hasNativeVideoAvailable = Boolean(
    catalog?.models.some((m) => m.id === "h3-video-int8" && m.runtime_available),
  );
  const hasNativeImageAvailable = Boolean(
    catalog?.models.some((m) => m.id.startsWith("h3-image-") && m.runtime_available),
  );
  const models = (catalog?.models || []).filter((m) => {
    if (m.kind !== kind) return false;
    if (kind === "video" && hasNativeVideoAvailable) {
      // Hide undownloaded legacy Python vLLM H3 recipes once native 1CatRT H3-Video is available.
      if (
        ["h3", "h3-turbo8", "h3-int8-20step", "h3-fasth3"].includes(m.id) &&
        m.download_bytes > 0
      ) {
        return false;
      }
    }
    if (kind === "image" && hasNativeImageAvailable) {
      if (["z-image", "z-image-turbo"].includes(m.id) && m.download_bytes > 0) {
        return false;
      }
    }
    return !m.partition || m.partition === partition || m.id === "h3-video-int8";
  });
  const model = models.find((m) => m.id === draft.model);
  const workflowVariant = model?.variants?.[partition];
  const selectedVariant = (v?: ModelVariant) => v?.resolutions?.[String(Math.min(draft.width, draft.height))] || v;
  const variant = draft.fast && model?.fast_variant ? model.fast_variant : selectedVariant(workflowVariant);
  const outputSizes = workflowVariant?.sizes || model?.sizes;
  const supportedSize = !!outputSizes?.some(([w, h]) => w === draft.width && h === draft.height);
  const downloadBytes = variant?.download_bytes ?? model?.download_bytes ?? 0;
  const records = [
    ...new Map(
      [
        ...older,
        ...submitted,
        ...Object.values(tracked),
        ...(history?.items || []),
      ].map((r) => [r.id, r]),
    ).values(),
  ]
    .filter((r) => !dismissedIds[r.id])
    .sort((a, b) => b.created_at - a.created_at);
  const firstPage = new Set(history?.items.map((r) => r.id));
  const activeOutsidePage = records
    .filter((r) => !terminal(r.state) && !firstPage.has(r.id))
    .map((r) => r.id)
    .sort()
    .join(",");
  useEffect(() => {
    if (!activeOutsidePage) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      const values = await Promise.allSettled(
        activeOutsidePage
          .split(",")
          .map((identity) =>
            api<Run>(`/api/creative/runs/${identity}`, {
              signal: controller.signal,
            }),
          ),
      );
      if (controller.signal.aborted) return;
      setTracked((previous) => {
        const next = { ...previous };
        for (const value of values)
          if (value.status === "fulfilled") next[value.value.id] = value.value;
        return next;
      });
      timer = setTimeout(poll, 1500);
    }
    void poll();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [activeOutsidePage]);
  const liveDetail =
    detail && (records.find((r) => r.id === detail.id) || detail);
  const nextCursor = cursor === undefined ? history?.next_cursor : cursor;
  const update = (value: Partial<Draft>) =>
    setDraft((previous) => ({ ...restoreDraft(previous, kind), ...value }));
  const canSubmit =
    !!model?.runtime_available &&
    !!model?.hardware_available &&
    !!draft.prompt.trim() &&
    supportedSize &&
    (kind === "image" || !!model?.frames.includes(draft.num_frames)) &&
    (!model?.text_only || draft.references.length === 0) &&
    (!draft.fast || !!model?.fast_available) &&
    !uploading;

  async function commit(value: Pending) {
    const run = await mutation<Run>("/api/creative/generations", {
      preparation_id: value.prepared.id,
      request_key: value.requestKey,
      confirm_switch: value.prepared.impacts.length > 0,
    });
    if (alive.current) {
      setSubmitted((old) => [run, ...old.filter((r) => r.id !== run.id)]);
      setPending(null);
      refresh();
      refreshData();
    }
  }
  async function generate(value: Draft = draft) {
    if (lock.current || !value.prompt.trim() || uploading) return;
    lock.current = true;
    setBusy(true);
    setError("");
    try {
      const prepared = await mutation<Prepared>(
        "/api/creative/generations/prepare",
        intent({ ...value, seed: newSeed() }),
      );
      const pendingValue = { prepared, requestKey: id() };
      if (!alive.current) return;
      if (prepared.impacts.length) setPending(pendingValue);
      else await commit(pendingValue);
    } catch (e) {
      if (alive.current) setError((e as Error).message);
    } finally {
      lock.current = false;
      if (alive.current) setBusy(false);
    }
  }
  async function dismissRun(runId: string) {
    if (deletingIds[runId] || dismissedIds[runId]) return;
    setDeletingIds((prev) => ({ ...prev, [runId]: true }));
    setDismissedIds((prev) => ({ ...prev, [runId]: true }));
    setDetail((cur) => (cur?.id === runId ? null : cur));
    try {
      await api(`/api/creative/runs/${runId}`, { method: "DELETE" });
      if (!alive.current) return;
      setSubmitted((old) => old.filter((r) => r.id !== runId));
      setOlder((old) => old.filter((r) => r.id !== runId));
      setTracked((old) => {
        if (!(runId in old)) return old;
        const next = { ...old };
        delete next[runId];
        return next;
      });
      refresh();
    } catch (e) {
      if (alive.current) {
        setDismissedIds((prev) => {
          const next = { ...prev };
          delete next[runId];
          return next;
        });
        setError((e as Error).message);
      }
    } finally {
      if (alive.current) {
        setDeletingIds((prev) => {
          const next = { ...prev };
          delete next[runId];
          return next;
        });
      }
    }
  }
  async function confirm() {
    if (!pending || lock.current) return;
    lock.current = true;
    setBusy(true);
    setError("");
    try {
      await commit(pending);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      lock.current = false;
      if (alive.current) setBusy(false);
    }
  }
  async function upload(files: FileList | null, role: Ref["role"]) {
    if (!files?.length || uploading) return;
    if (
      role === "reference" &&
      files.length +
        draft.references.filter((r) => r.role === "reference").length >
        12
    ) {
      setError(
        t(
          "一次最多使用 12 个参考素材。",
          "Use up to 12 reference assets per generation.",
        ),
      );
      return;
    }
    const capturedKind = kind;
    setUploading(true);
    setError("");
    try {
      const additions: Ref[] = [];
      for (const file of Array.from(files)) {
        const body = new FormData();
        body.append("file", file);
        const asset = await api<Asset>("/api/creative/assets", {
          method: "POST",
          body,
        });
        additions.push({ asset_id: asset.id, role, asset });
      }
      // The setter stays bound to the video draft even if a mode is switched during upload.
      if (capturedKind === "video")
        setDraft((previous) => ({
          ...previous,
          references:
            role === "reference"
              ? [
                  ...previous.references.filter((r) => r.role === "reference"),
                  ...additions,
                ]
              : [
                  ...previous.references.filter(
                    (r) => r.role !== role && r.role !== "reference",
                  ),
                  additions[0],
                ],
        }));
    } catch (e) {
      if (alive.current) setError((e as Error).message);
    } finally {
      if (alive.current) setUploading(false);
    }
  }
  function reuse(run: Run, vary = false) {
    const targetKind: Kind = run.workflow.startsWith("image-")
      ? "image"
      : "video";
    const saved = run.intent as Draft | undefined;
    const ordered = [...(saved?.references || [])].sort(
      (a, b) =>
        ({ first: 0, last: 1, reference: 2 })[a.role] -
        { first: 0, last: 1, reference: 2 }[b.role],
    );
    const value: Draft = saved
      ? restoreDraft(
          {
            ...saved,
            references: (run.reference_assets || []).map((asset, i) => ({
              asset_id: asset.id,
              asset,
              role: ordered[i]?.role || "reference",
            })),
          },
          targetKind,
        )
      : restoreDraft({ ...initial(targetKind), ...run.parameters, model: run.model_id || initial(targetKind).model, prompt: run.prompt }, targetKind);
    if (vary) value.seed = newSeed();
    (targetKind === "video" ? setVideoDraft : setImageDraft)(value);
    setKind(targetKind);
    if (vary) void generate(value);
    setDetail(null);
    requestAnimationFrame(() => {
      promptRef.current?.focus();
      promptRef.current?.scrollIntoView({
        block: "center",
        behavior: enabled ? "smooth" : "instant",
      });
    });
  }
  function asFirstFrame(asset: Asset) {
    const value = restoreDraft(videoDraft, "video");
    const nativeVid = catalog?.models.find(
      (candidate) => candidate.id === "h3-video-int8" && candidate.runtime_available,
    );
    if (nativeVid) {
      const sizes = nativeVid.variants?.ref2va?.sizes || nativeVid.sizes;
      const size =
        sizes.find(([w, h]) => w === value.width && h === value.height) ||
        sizeForRatio(sizes, [value.width, value.height], aspectRatio(value.width, value.height)) ||
        sizes[0];
      value.model = nativeVid.id;
      value.fast = false;
      if (size) [value.width, value.height] = size;
      if (!nativeVid.frames.includes(value.num_frames)) value.num_frames = nativeVid.frames[1] || nativeVid.frames[0];
      const existingRefs = value.references.filter(
        (r) => r.role === "reference" && r.asset_id !== asset.id,
      );
      value.references = [
        ...existingRefs,
        { asset_id: asset.id, role: "reference" as const, asset },
      ].slice(0, 9);
      if (!value.prompt.includes("<Picture 1>")) {
        value.prompt = value.prompt.trim()
          ? `<Picture 1> ${value.prompt}`
          : "<Picture 1> ";
      }
      setVideoDraft(value);
      setKind("video");
      promptRef.current?.focus();
      return;
    }
    const compatible = catalog?.models.filter((candidate) =>
      candidate.kind === "video" && !candidate.text_only && candidate.partition !== "ref2va",
    ) || [];
    const target = compatible.find((candidate) => candidate.id === value.model)
      || compatible.find((candidate) => candidate.id === "h3")
      || compatible[0];
    if (!target) {
      setError(t("未找到支持参考图的视频模型，请先查看创作模型。", "No video model supports image references. Check your creative models first."));
      return;
    }
    const sizes = target.variants?.fl2va?.sizes || target.sizes;
    const size = sizes.find(([w, h]) => w === value.width && h === value.height)
      || sizeForRatio(sizes, [value.width, value.height], aspectRatio(value.width, value.height))
      || sizes[0];
    value.model = target.id;
    value.fast = false;
    if (size) [value.width, value.height] = size;
    if (!target.frames.includes(value.num_frames)) value.num_frames = target.frames[0];
    value.references = [
      { asset_id: asset.id, role: "first", asset },
      ...value.references.filter((r) => r.role === "last"),
    ];
    setVideoDraft(value);
    setKind("video");
    promptRef.current?.focus();
  }
  function insertRefTag(tag: string) {
    const cur = draft.prompt;
    const sep = cur && !cur.endsWith(" ") ? " " : "";
    update({ prompt: `${cur}${sep}${tag} ` });
    promptRef.current?.focus();
  }
  async function toCanvas(run: Run) {
    const nodes = run.assets.map((asset, index) => ({
      ...makeNode(asset.kind, 80 + index * 330, 80),
      asset_id: asset.id,
      title: run.prompt.slice(0, 80),
      origin_run: run.id,
    }));
    const project = await mutation<Project>("/api/creative/projects", {
      title: run.prompt.slice(0, 60),
      nodes,
    });
    try {
      localStorage.setItem("onecat:last-canvas", project.id);
    } catch {
      /* Navigation still succeeds when storage is unavailable. */
    }
    await navigate({ to: "/canvas" });
  }
  return (
    <section className="oc-generation-page">
      <div className="oc-generation-intro">
        <h1>{t("图片与视频创作", "Create images and video")}</h1>
        <p>
          {t(
            "描述想生成的画面，再选择模型和规格。",
            "Describe the scene, then choose a model and output size.",
          )}
        </p>
      </div>
      <form
        className="oc-generation-composer"
        onSubmit={(event) => {
          event.preventDefault();
          void generate();
        }}
      >
        <Segments
          className="oc-generation-kind"
          aria-label={t("生成类型", "Generation type")}
        >
          {(["video", "image"] as const).map((value) => (
            <button
              key={value}
              type="button"
              disabled={uploading}
              aria-pressed={kind === value}
              data-active={kind === value}
              onClick={() => setKind(value)}
            >
              {value === "video" ? <Film size={16} /> : <ImageIcon size={16} />}
              {value === "video" ? t("视频", "Video") : t("图片", "Image")}
            </button>
          ))}
        </Segments>
        <CreativePrompt
          inputRef={promptRef}
          value={draft.prompt}
          onChange={(prompt) => update({ prompt })}
        />
        <div className="oc-generation-references">
          <AnimatePresence initial={false}>
            {(() => {
              let imgIdx = 0;
              let vidIdx = 0;
              let audIdx = 0;
              return draft.references.map((ref) => {
                let refTag = "";
                if (ref.role === "reference") {
                  if (ref.asset.kind === "image") refTag = `<Picture ${++imgIdx}>`;
                  else if (ref.asset.kind === "video") refTag = `<Video ${++vidIdx}>`;
                  else if (ref.asset.kind === "audio") refTag = `<Audio ${++audIdx}>`;
                }
                return (
                  <motion.div
                    key={ref.asset_id + ref.role}
                    initial={enabled ? { opacity: 0, scale: 0.94 } : false}
                    animate={{ opacity: 1, scale: 1 }}
                    exit={{ opacity: 0, scale: 0.94 }}
                    transition={{ duration: enabled ? MOTION.state : 0 }}
                    className="oc-generation-reference"
                  >
                    {ref.asset.thumbnail_url || ref.asset.kind === "image" ? (
                      <img
                        src={ref.asset.thumbnail_url || ref.asset.url}
                        alt={ref.asset.name}
                      />
                    ) : (
                      <Film size={22} />
                    )}
                    {refTag && isNativeVideo ? (
                      <small
                        role="button"
                        tabIndex={0}
                        title={t(`点击插入 ${refTag} 到提示词`, `Click to insert ${refTag} into prompt`)}
                        style={{ cursor: "pointer" }}
                        onClick={() => insertRefTag(refTag)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter" || e.key === " ") insertRefTag(refTag);
                        }}
                      >
                        {refTag}
                      </small>
                    ) : (
                      <small>
                        {ref.role === "first"
                          ? t("首帧", "First frame")
                          : ref.role === "last"
                            ? t("尾帧", "Last frame")
                            : t("参考素材", "Reference")}
                      </small>
                    )}
                    <button
                      type="button"
                      aria-label={t("移除素材", "Remove reference")}
                      onClick={() =>
                        update({
                          references: draft.references.filter((r) => r !== ref),
                        })
                      }
                    >
                      <X size={13} />
                    </button>
                  </motion.div>
                );
              });
            })()}
          </AnimatePresence>
          {kind === "video" && model && !model.text_only && (
            isNativeVideo ? (
              <>
                <label className="oc-generation-upload">
                  <Plus size={16} />
                  {t("参考图（最多 9 张）", "Ref images (up to 9)")}
                  <input
                    type="file"
                    disabled={uploading}
                    multiple
                    accept="image/*"
                    onChange={(event) => {
                      void upload(event.target.files, "reference");
                      event.target.value = "";
                    }}
                  />
                </label>
                <label className="oc-generation-upload">
                  <Plus size={16} />
                  {t("参考视频 / 音频", "Ref video / audio")}
                  <input
                    type="file"
                    disabled={uploading}
                    multiple
                    accept="video/mp4,audio/*"
                    onChange={(event) => {
                      void upload(event.target.files, "reference");
                      event.target.value = "";
                    }}
                  />
                </label>
              </>
            ) : (
              (["first", "last", "reference"] as const).map((role) => (
                <label key={role} className="oc-generation-upload">
                  <Plus size={16} />
                  {role === "first"
                    ? t("首帧", "First frame")
                    : role === "last"
                      ? t("尾帧", "Last frame")
                      : t("参考素材", "References")}
                  <input
                    type="file"
                    disabled={uploading}
                    multiple={role === "reference"}
                    accept={
                      role === "reference"
                        ? "image/*,video/mp4,audio/*"
                        : "image/*"
                    }
                    onChange={(event) => {
                      void upload(event.target.files, role);
                      event.target.value = "";
                    }}
                  />
                </label>
              ))
            )
          )}
          {uploading && <LoaderCircle size={18} className="animate-spin" />}
        </div>
        {isNativeVideo && draft.references.length > 0 && (
          <p className="oc-generation-reference-note">
            {t(
              "提示词中可用 <Picture 1>、<Video 1>、<Audio 1> 指定参考素材（点击上方标签即可一键插入）。",
              "Reference uploaded assets in your prompt with <Picture 1>, <Video 1>, or <Audio 1> (click a badge above to insert).",
            )}
          </p>
        )}
        {draft.references.some((r) => r.role !== "reference") && (
          <p className="oc-generation-reference-note">
            {t(
              "首尾帧按所选画面比例居中裁切。",
              "Keyframes are center-cropped to the selected aspect ratio.",
            )}
          </p>
        )}
        <div className="oc-generation-options">
          <label className="oc-generation-model-choice">
            <span>{t("模型", "Model")}</span>
            <select
              aria-label={t("模型", "Model")}
              disabled={!catalog}
              value={model?.id || draft.model}
              title={variant ? t(variant.name, variant.name_en) : model?.name}
              onChange={(event) => {
                const next = models.find((m) => m.id === event.target.value);
                const sizes = next?.variants?.[partition]?.sizes || next?.sizes || [];
                const size = sizes.some(([w, h]) => w === draft.width && h === draft.height)
                  ? [draft.width, draft.height] : sizes[0];
                update({ model: event.target.value, fast: false,
                  ...(size ? { width: size[0], height: size[1] } : {}),
                  ...(next?.frames.length && !next.frames.includes(draft.num_frames)
                    ? { num_frames: next.frames[0] } : {}),
                });
              }}
            >
              {!model && <option value={draft.model} disabled>{!catalog ? t("正在读取模型…", "Loading models…") : t("请选择可用模型", "Choose an available model")}</option>}
              {models.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.fast_variant ? m.name : m.variants?.[partition] ? t(selectedVariant(m.variants[partition])!.short_name || m.variants[partition].name, selectedVariant(m.variants[partition])!.short_name_en || m.variants[partition].name_en) : m.name}
                </option>
              ))}
            </select>
          </label>
          <OutputFields
            kind={kind}
            value={draft}
            onChange={update}
            model={model}
            legacySizes={outputSizes}
            loading={!catalog}
          />
          {kind === "image" && draft.model.startsWith("h3-image-") && draft.width * draft.height < 4194304 && (
            <label>
              <span>{t("精绘模式", "Detail pass")}</span>
              <select
                aria-label={t("精绘模式", "Detail pass")}
                value={draft.min_generation_area}
                onChange={(e) => update({ min_generation_area: Number(e.target.value) })}
              >
                <option value={4194304}>{t("2K 内部精绘（推荐）", "2K supersampled")}</option>
                <option value={1048576}>{t("按输出尺寸直出", "Native size (fast)")}</option>
              </select>
            </label>
          )}
          {kind === "video" && isNativeVideo && draft.references.some((r) => r.asset.kind === "image") && (
            <label>
              <span>{t("参考图缩放", "Ref image scale")}</span>
              <select
                aria-label={t("参考图缩放", "Ref image scale")}
                value={draft.ref_image_size}
                onChange={(e) =>
                  update({ ref_image_size: e.target.value === "max" ? "max" : "match" })
                }
              >
                <option value="match">{t("匹配画幅（推荐）", "Match canvas")}</option>
                <option value="max">{t("保留高清细节（2K）", "Preserve detail (2K)")}</option>
              </select>
            </label>
          )}
          {kind === "video" && !isNativeVideo && (
            <div className="oc-generation-fast">
              <label htmlFor="creative-fast">{t("Fast · 实验性", "Fast · Experimental")}</label>
              <Switch id="creative-fast" aria-describedby="creative-fast-note"
                checked={draft.fast}
                disabled={!draft.fast && (!model?.fast_available || draft.references.length > 0)}
                onCheckedChange={(fast) => update({ fast })} />
            </div>
          )}
          <Button
            className="oc-generation-submit"
            type="submit"
            disabled={busy || !canSubmit}
          >
            {busy ? (
              <LoaderCircle size={18} className="animate-spin" />
            ) : (
              <ArrowUp size={18} />
            )}
            {busy
              ? t("准备中", "Preparing")
              : downloadBytes
                ? t("下载并生成", "Download & generate")
                : t("生成", "Generate")}
          </Button>
        </div>
        {kind === "video" && !isNativeVideo && <p id="creative-fast-note" className="oc-generation-fast-note">
          {!catalog ? t("正在读取模型能力…", "Loading model capabilities…") : model?.fast_variant
            ? draft.fast
              ? t("VSA 稀疏注意力使用原始浮点权重和 FastH3 适配器。画质仍在验证。首次使用会下载组件并重新加载模型。", "VSA sparse attention uses the original floating-point weights and the FastH3 adapter. Output quality is still being evaluated. First use downloads the required components and reloads the model.")
              : !model.fast_available
                ? t("当前运行环境尚未包含 VSA 内核，更新后可开启 Fast。", "Update the native runtime to enable Fast VSA.")
                : t("当前为 FlashAttention、原始权重和 FastH3 Dense。开启 Fast 后切换到 VSA，支持文生视频。", "This configuration uses FlashAttention, the original weights and FastH3 Dense. Fast switches to the VSA adapter for text-to-video.")
            : t("选择 Minimax-H3 原始权重即可使用 Fast VSA。", "Select the original Minimax-H3 weights to use Fast VSA.")}
        </p>}
        {model?.text_only && draft.references.length > 0 && <p role="alert" className="oc-generation-reference-note">{t("此工作流用于文生视频。移除参考素材，或选择支持参考素材的 H3 模型。", "This workflow is for text-to-video. Remove the references or choose an H3 model that accepts them.")}</p>}
        {!!downloadBytes && (
          <div className="oc-generation-composer-note">
            <span>
              {t("需下载", "Download")}{" "}
              {bytes(downloadBytes)} · ModelScope
            </span>
          </div>
        )}
        {model && !supportedSize && <p role="alert" className="oc-generation-reference-note">{t("请选择当前工作流支持的分辨率。", "Choose a resolution supported by this workflow.")}</p>}
        {variant && !draft.model.startsWith("h3-image-") && !isNativeVideo && (
          <details className="oc-generation-model-files">
            <summary>{t("模型文件与工作流", "Model files and workflow")}</summary>
            <p>{t(variant.name, variant.name_en)} · {variant.denoise_steps == null ? t("跟随模型工作流", "Model workflow defaults") : `${variant.denoise_steps} ${t("步", "steps")}`}</p>
            {variant.artifacts.map((file) => (
              <div key={file.filename}>
                <span>{file.role === "lora" ? "LoRA" : t("基础权重", "Base weights")} · {file.repository}</span>
                <code>{file.filename}</code>
              </div>
            ))}
          </details>
        )}
        {model && !model.runtime_available && (
          <p className="oc-generation-action-note">
            {t(
              "需要更新原生创作运行环境。",
              "Update the native creative runtime to generate.",
            )}{" "}
            <Link to="/setup">{t("打开安装引导", "Open setup")}</Link>
          </p>
        )}
        {model && !model.hardware_available && (
          <p className="oc-creative-hw-warn" role="status">
            {isNativeVideo || draft.model.startsWith("h3-image-")
              ? t(
                  "当前可用硬件不足以运行此模型（支持 4×32GB、2×32GB 紧凑或 4×16GB 低显存 V100）。",
                  "Requires 4×32GB, 2×32GB (compact), or 4×16GB (low-VRAM) Tesla V100 GPUs.",
                )
              : ["h3", "h3-turbo8", "h3-int8-20step", "h3-fasth3"].includes(draft.model)
                ? t(
                    "此旧版 Python vLLM 方案需 4×V100 32GB；安装或更新 1CatRT 2.1.0 后可切换原生 MiniMax-H3-Video（支持 4×32GB / 2×32GB / 4×16GB）。",
                    "This legacy Python vLLM recipe requires 4×V100 32GB. Update to 1CatRT 2.1.0 and switch to native MiniMax-H3-Video for 4×32GB, 2×32GB, or 4×16GB support.",
                  )
                : t(
                    "当前可用硬件不足以运行这个模型（需更高显存 GPU）。",
                    "This model needs more compatible GPU memory.",
                  )}
          </p>
        )}
        {model && model.validation !== "verified" && (
          <small className="oc-generation-action-note">
            {t(
              "此原生适配尚待完整验证",
              "Native adaptation awaiting full validation",
            )}
          </small>
        )}
        <ErrorNotice error={error || catalogError} />
      </form>
      <section className="oc-generation-history">
        <div className="oc-generation-history-title">
          <h2>{t("你的作品", "Your creations")}</h2>
        </div>
        <ErrorNotice error={historyError} />
        {!records.length && (
          <div className="oc-generation-empty">
            <ImageIcon size={28} />
            <p>
              {t(
                "第一件作品，从一个想法开始。",
                "Your first creation starts with an idea.",
              )}
            </p>
          </div>
        )}
        <div className="oc-generation-grid">
          {records.map((run) => (
            <article
              className="oc-generation-card"
              key={run.id}
              data-run-id={run.id}
              data-state={run.state}
              onMouseEnter={() => {
                const first = run.assets[0];
                if (first?.kind === "image") prefetchAssetImage(first.url);
              }}
              onFocus={() => {
                const first = run.assets[0];
                if (first?.kind === "image") prefetchAssetImage(first.url);
              }}
            >
              {terminal(run.state) && (
                <button
                  type="button"
                  disabled={!!deletingIds[run.id]}
                  className={`oc-generation-card-dismiss${run.state === "failed" || run.state === "cancelled" ? " always-visible" : ""}`}
                  aria-label={t("删除此记录", "Remove this item")}
                  title={t("删除此记录", "Remove this item")}
                  onClick={(e) => {
                    e.stopPropagation();
                    void dismissRun(run.id);
                  }}
                >
                  <X size={14} />
                </button>
              )}
              {run.assets.length ? (
                <div className="oc-generation-media">
                  {run.assets.map((asset) =>
                    asset.kind === "video" ? (
                      <video
                        key={asset.id}
                        controls
                        preload="metadata"
                        playsInline
                        poster={asset.thumbnail_url}
                        src={asset.url}
                      />
                    ) : (
                      <button key={asset.id} type="button" className="oc-generation-image-button" aria-label={t("查看作品详情", "View creation details")} onClick={() => setDetail(run)}><img
                        src={asset.thumbnail_url || asset.url}
                        alt={run.prompt}
                        loading="lazy"
                        decoding="async"
                      /></button>
                    ),
                  )}
                </div>
              ) : (
                <div className="oc-generation-pending">
                  <RunStatus run={run} now={now} showElapsed={false} />
                  {run.state === "failed" && run.error && (
                    <CreationError error={run.error} />
                  )}
                </div>
              )}
              <div className="oc-generation-card-body">
                <p title={run.prompt}>{run.prompt}</p>
                <div className="oc-generation-meta">
                  <span>{run.model}</span>
                  <button onClick={() => setDetail(run)}>
                    {run.parameters.width} × {run.parameters.height}
                    {!run.workflow.startsWith("image-")
                      ? ` · ${(run.parameters.num_frames / 24).toFixed(1)} s`
                      : ""}
                  </button>
                </div>
                <button className="oc-generation-duration" onClick={() => setDetail(run)} title={t("点击查看详细耗时拆分与原图", "View detailed timing breakdown and full image")}>
                  <Clock3 size={13} />
                  {terminal(run.state) && run.timing?.generation_source === "native" && run.timing.generation_seconds != null ? (
                    <>
                      {t("推理", "Render")}
                      <span>{run.timing.generation_seconds.toFixed(1)} s</span>
                    </>
                  ) : (
                    <>
                      {terminal(run.state) ? t("总耗时", "Total time") : t("已用时间", "Elapsed")}
                      <span>{elapsed(totalSeconds(run, now))}</span>
                    </>
                  )}
                </button>
                {(run.intent as Partial<Draft> | undefined)?.fast && <span className="oc-generation-fast-result">Fast · VSA · {t("实验性", "Experimental")}</span>}
                <div className="oc-generation-card-actions">
                  {run.assets.map((asset) => (
                    <a
                      key={asset.id}
                      href={asset.url + "?download=true"}
                      download
                    >
                      <Download size={15} />
                      {t("下载", "Download")}
                    </a>
                  ))}
                  {run.assets[0]?.kind === "image" && (
                    <button disabled={!catalog} onClick={() => asFirstFrame(run.assets[0])}>
                      {t("用作视频参考图", "Use as video ref")}
                    </button>
                  )}
                  {run.assets.length > 0 && (
                    <Action variant="ghost" run={() => toCanvas(run)}>
                      <Workflow size={14} />
                      {t("发送到画布", "Send to canvas")}
                    </Action>
                  )}
                  <button onClick={() => reuse(run)}>
                    {t("复用参数", "Reuse settings")}
                  </button>
                  {terminal(run.state) ? (
                    <button onClick={() => reuse(run, true)}>
                      <RefreshCw size={14} />
                      {t("再次生成", "Create again")}
                    </button>
                  ) : (
                    <Action
                      variant="ghost"
                      disabled={!!run.cancel_note || !!run.cancel_requested}
                      run={async () => {
                        await mutation(`/api/creative/runs/${run.id}/cancel`);
                        refresh();
                      }}
                    >
                      {run.cancel_note
                        ? t("等待生成结束", "Finishing generation")
                        : t("取消", "Cancel")}
                    </Action>
                  )}
                </div>
              </div>
            </article>
          ))}
        </div>
        {nextCursor != null && (
          <Action
            variant="outline"
            run={async () => {
              const page = await api<{
                items: Run[];
                next_cursor: string | null;
              }>(`/api/creative/generations?before=${nextCursor}`);
              setOlder((previous) => [...previous, ...page.items]);
              setCursor(page.next_cursor);
            }}
          >
            {t("加载更多作品", "Load more creations")}
          </Action>
        )}
      </section>
      <Modal
        open={!!pending}
        onOpenChange={(open) => {
          if (!busy && !open) setPending(null);
        }}
        title={t("切换创作模型", "Switch creative model")}
        returnFocusRef={promptRef}
      >
        <p>
          {t(
            "当前请求结束后会卸载以下服务，然后开始生成。",
            "After active requests finish, Studio unloads these services and starts generation.",
          )}
        </p>
        <ul>
          {pending?.prepared.impacts.map((impact) => (
            <li key={impact.id}>{impact.name}</li>
          ))}
        </ul>
        <ErrorNotice error={error} />
        <div className="oc-generation-confirm">
          <Button
            variant="outline"
            disabled={busy}
            onClick={() => setPending(null)}
          >
            {t("返回修改", "Go back")}
          </Button>
          <Button disabled={busy} onClick={() => void confirm()}>
            {busy ? <LoaderCircle size={16} className="animate-spin" /> : null}
            {t("确认切换并生成", "Switch and generate")}
          </Button>
        </div>
      </Modal>
      <CreationLightbox
        run={liveDetail}
        records={records}
        now={now}
        onClose={() => setDetail(null)}
        onSelect={(next) => setDetail(next)}
        onReuse={(target, vary) => reuse(target, vary)}
        onAsFirstFrame={(asset) => asFirstFrame(asset)}
        onToCanvas={(target) => toCanvas(target)}
      />
    </section>
  );
}
