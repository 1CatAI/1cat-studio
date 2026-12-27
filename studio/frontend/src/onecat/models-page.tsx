import { Segments, useInterfaceMotion } from "./motion";
import { useBrowserState } from "./browser-state";
import { modelLabel, accelerationLabel, adaptiveMtp, formatContextLen } from "./model-label";
import { SupportedModels, DeleteModelModal, modelDefaults, type DeleteModelTarget } from "./supported-models";
// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useId, useRef, useState, type ReactNode, type RefObject } from "react";
import { Popover } from "radix-ui";
import { Link } from "@tanstack/react-router";
import {
  Download,
  FolderInput,
  HardDrive,
  Check,
  ChevronRight,
  Play,
  Plus,
  Settings2,
  Copy,
  Trash2,
  FileDown,
  Search,
  MoreHorizontal,
  Power,
  Sparkles,
  Zap,
} from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/onecat/ui";
import { Input } from "@/onecat/ui";
import { Textarea } from "@/onecat/ui";
import { DownloadProgressBar } from "./download-progress";
import { VramMeter, type VramEstimate } from "./vram-meter";
import { useVramGuardedLaunch } from "./vram-clear";
import { Checkbox } from "@/onecat/ui";
import { Tabs, TabsList, TabsTrigger, TabsContent } from "@/onecat/ui";
import {
  useQuery,
  copyText,
  mutation,
  api,
  refreshData,
  type Profile,
  type Model,
  type Runtime,
  type GPU,
  type Engine,
  type Settings,
} from "./api";
import {
  ACTION_CANCELLED,
  Page,
  Field,
  NumberField,
  Action,
  Empty,
  ErrorNotice,
  Modal,
  bytes,
  useText,
  jobLabel,
  saveFile,
} from "./common";

function gpuSelectionLabel(uuids: string[] | undefined, devices?: GPU[], tp?: number) {
  const list = uuids || [];
  const count = tp || list.length || 1;
  if (!list.length) return `TP${count}`;
  if (!devices?.length) return `TP${count}`;
  const indexByUuid = new Map(devices.map((d) => [d.uuid, d.index]));
  const indices = list
    .map((u) => indexByUuid.get(u))
    .filter((i): i is number => i !== undefined)
    .sort((a, b) => a - b);
  if (!indices.length) return `TP${count}`;
  const contiguous =
    indices.length > 1 &&
    indices.every((v, idx) => idx === 0 || v === indices[idx - 1] + 1);
  const rangeText = contiguous
    ? `GPU ${indices[0]}–${indices[indices.length - 1]}`
    : `GPU ${indices.join(",")}`;
  return devices.length > indices.length || indices[0] !== 0
    ? `TP${count} (${rangeText})`
    : `TP${count}`;
}

export function newProfile(model: Model, runtimeId: string, isV2 = false): Profile {
  return {
    name: modelLabel(model.name),
    catalog_id: model.catalog_id || null,
    tool_calling: false,
    tool_parser: null,
    vision_enabled: true,
    max_images: 4,
    vision_processor_kwargs: {},
    model_path: model.path,
    runtime_id: runtimeId,
    served_model_name: model.name.replace(/[^a-zA-Z0-9_.-]/g, "-"),
    gpu_uuids: [],
    tensor_parallel_size: 1,
    dtype: "half",
    quantization: null,
    kv_cache_dtype: "",
    max_model_len: Math.min(model.max_context || 32768, 262144),
    max_num_batched_tokens: 4096,
    max_num_seqs: 4,
    gpu_memory_utilization: isV2 ? 0.9 : 0.8,
    attention_backend: null,
    enforce_eager: false,
    enable_prefix_caching: true,
    ple_offload: "auto",
    speculative_config: null,
    extra_args: [],
    default_sampling: {
      temperature: 0.7,
      top_p: 0.9,
      max_tokens: null,
      thinking: false,
    },
    hardware_profile: null,
    source: "custom",
  };
}

function canonicalSpeculative(
  raw: Record<string, unknown> | null | undefined,
  includeDynamic: boolean,
): string {
  if (!raw || typeof raw !== "object") return "null";
  const entries = Object.entries(raw)
    .filter(([k, v]) => v !== undefined && v !== null && (includeDynamic || k !== "dynamic"))
    .map(([k, v]): [string, unknown] => {
      if (k === "method" && (v === "dflash" || v === "dflash2")) return [k, "dflash2"];
      return [k, v];
    })
    .sort(([a], [b]) => a.localeCompare(b));
  return entries.length ? JSON.stringify(Object.fromEntries(entries)) : "null";
}

function profileHasPendingChanges(
  saved: Profile,
  inst?: { profile?: Profile; launched_profile?: Profile },
): boolean {
  const baseline = inst?.launched_profile || inst?.profile;
  if (!baseline) return false;
  const usingRuntimeResolved = !inst?.launched_profile;
  if (saved.max_model_len !== baseline.max_model_len) return true;
  if (saved.tensor_parallel_size !== baseline.tensor_parallel_size) return true;
  if ((saved.runtime_id || "") !== (baseline.runtime_id || "")) return true;
  if (Boolean(saved.tool_calling) !== Boolean(baseline.tool_calling)) return true;
  if (Boolean(saved.vision_enabled) !== Boolean(baseline.vision_enabled)) return true;
  if ((saved.ple_offload || "auto") !== (baseline.ple_offload || "auto")) return true;
  if ((saved.hicache_mode || null) !== (baseline.hicache_mode || null)) return true;
  if (Number(saved.hicache_gb || 0) !== Number(baseline.hicache_gb || 0)) return true;
  if (Boolean(saved.compact_prefill_lane) !== Boolean(baseline.compact_prefill_lane)) return true;
  if (Boolean(saved.prefill_lane) !== Boolean(baseline.prefill_lane)) return true;
  if ((saved.qsa_index || "replicated-fp16") !== (baseline.qsa_index || "replicated-fp16")) return true;
  if ((saved.mmproj_path || "") !== (baseline.mmproj_path || "")) return true;
  if (JSON.stringify(saved.gpu_uuids || []) !== JSON.stringify(baseline.gpu_uuids || [])) return true;
  if (JSON.stringify(saved.extra_args || []) !== JSON.stringify(baseline.extra_args || [])) return true;
  const savedDtype = (saved.dtype || "auto").toLowerCase();
  const baseDtype = (baseline.dtype || "auto").toLowerCase();
  if (savedDtype !== baseDtype && !(usingRuntimeResolved && savedDtype === "auto")) return true;
  const savedKv = (saved.kv_cache_dtype || "auto").toLowerCase();
  const baseKv = (baseline.kv_cache_dtype || "auto").toLowerCase();
  if (savedKv !== baseKv && !(usingRuntimeResolved && savedKv === "auto")) return true;
  const savedHasDynamic = !!(saved.speculative_config && "dynamic" in saved.speculative_config);
  if (
    canonicalSpeculative(saved.speculative_config, savedHasDynamic) !==
    canonicalSpeculative(baseline.speculative_config, savedHasDynamic)
  ) {
    return true;
  }
  return false;
}

function AdvancedSettings({ needsGpu, children }: { needsGpu: boolean; children: ReactNode }) {
  const t = useText();
  const id = useId();
  const [expanded, setExpanded] = useState(needsGpu);
  useEffect(() => { if (needsGpu) setExpanded(true); }, [needsGpu]);

  const { enabled } = useInterfaceMotion();
  const reveal = useRef<HTMLDivElement>(null);
  const resize = useRef<Animation | null>(null);
  useEffect(() => () => { resize.current?.cancel(); }, [enabled]);

  function toggle() {
    const content = reveal.current;
    const panel = content?.closest<HTMLElement>(".oc-dialog-fixed");
    if (enabled && content && panel?.animate) {
      // Animate the visible dialog distance, even when the fields are several
      // screens tall and the scroller reaches its max-height early.
      const from = panel.offsetHeight;
      resize.current?.cancel();
      content.style.height = expanded ? "0px" : `${content.firstElementChild?.scrollHeight || 0}px`;
      const to = panel.offsetHeight;
      content.style.removeProperty("height");
      if (from !== to) {
        resize.current = panel.animate([{ height: `${from}px` }, { height: `${to}px` }], {
          duration: 320, easing: "cubic-bezier(.35,0,.2,1)",
        });
      }
    }
    setExpanded(!expanded);
  }

  return <div className="oc-profile-advanced" data-expanded={expanded}>
    <button type="button" className="oc-advanced-toggle" aria-expanded={expanded}
      aria-controls={id} onClick={toggle}>
      <ChevronRight size={15} aria-hidden="true" />{t("高级设置", "Advanced settings")}
    </button>
    <div ref={reveal} id={id} className="oc-advanced-reveal" inert={!expanded}>
      <div className="oc-advanced-fields">{children}</div>
    </div>
  </div>;
}

export function ProfileEditor({
  initial,
  onClose,
  modelId,
  savedProfiles,
  returnFocusRef,
  transitionRef,
  onChooseProfile,
  onLaunch,
  agent = false,
}: {
  initial: Profile;
  onClose: () => void;
  modelId?: string;
  savedProfiles?: Profile[];
  returnFocusRef?: RefObject<HTMLElement | null>;
  transitionRef?: (element: HTMLDivElement | null) => void;
  onChooseProfile?: (profile: Profile) => void;
  onLaunch?: (job: import("./api").Job) => void;
  agent?: boolean;
}) {
  const t = useText();
  const draftKey = (modelId ? "onecat:model-settings:" : "onecat:profile-draft:") + (initial.id || initial.model_path || initial.catalog_id || "new");
  const [p, setP] = useBrowserState<Profile>(draftKey + ":profile", initial),
    [extras, setExtras] = useBrowserState(draftKey + ":extras", JSON.stringify(initial.extra_args, null, 2)),
    [hardware, setHardware] = useBrowserState(draftKey + ":hardware", initial.hardware_profile ? JSON.stringify(initial.hardware_profile, null, 2) : ""),
    [specOverride, setSpec] = useBrowserState<string | null>(draftKey + ":spec", initial.speculative_config ? JSON.stringify(initial.speculative_config, null, 2) : initial.id ? "" : null);
  const [saving, setSaving] = useState(false);
  const [remember, setRemember] = useState(true);
  const { data: gpus } = useQuery<{ gpus: GPU[] }>("/api/gpu");
  const { data: activeEngine } = useQuery<Engine>("/api/inference/status");
  const { data: runtimes } = useQuery<{ items: Runtime[] }>("/api/runtimes");
  const { data: localModels } = useQuery<{ items: Model[] }>(
    "/api/models/list", 5000,
  );
  const [caps, setCaps] = useState<{
    native_v2?: boolean;
    runtime_compatible?: boolean;
    runtime_mismatch_reason?: string;
    bundled_dflash2?: boolean;
    verified: boolean;
    tool_parser?: string;
    vision: boolean;
    max_images: number;
    accelerators: string[];
    mtp_token_options?: number[];
    default_speculative_config?: Record<string, unknown>;
    default_kv_cache_dtype: string;
    int8_kv_available: boolean;
    draft_repo_id?: string;
    draft_download_revision?: string;
    draft_local_path?: string | null;
    draft_speculative_config?: Record<string, unknown>;
    draft_bytes?: number | null;
    draft_job_id?: string | null;
    max_context?: number | null;
    has_ple_ngram?: boolean;
    ple_ngram_bytes?: number;
    ple_offload_supported?: boolean;
    host_ram_total_gb?: number;
    host_ram_available_gb?: number;
    supports_hicache?: boolean;
    supports_hicache_auto?: boolean;
    supports_compact_prefill_lane?: boolean;
    supports_prefill_lane_opt_in?: boolean;
    supports_qsa_index?: boolean;
    supports_mmproj?: boolean;
    detected_mmproj_files?: string[];
    reason?: string;
    tool_reason?: string;
    vision_reason?: string;
    recommended: Partial<Profile>;
  }>();
  const [capError, setCapError] = useState("");
  const [capRevision, setCapRevision] = useState(0);
  useEffect(() => {
    const refresh = () => setCapRevision(value => value + 1);
    window.addEventListener("online", refresh);
    return () => window.removeEventListener("online", refresh);
  }, []);
  useEffect(() => {
    let active = true;
    setCaps(undefined);
    mutation<typeof caps>("/api/profiles/capabilities", {
      model_path: p.model_path,
      runtime_id: p.runtime_id,
      catalog_id: p.catalog_id || undefined,
    })
      .then((value) => {
        if (active) {
          setCaps(value);
          setCapError("");
          if (!initial.id && value) {
            setP((prev) => {
              const next = { ...prev };
              let changed = false;
              if (value.vision && initial.vision_enabled == null && !prev.vision_enabled) {
                next.vision_enabled = true;
                changed = true;
              }
              const recUtil = value.recommended?.gpu_memory_utilization;
              if (
                typeof recUtil === "number" &&
                recUtil > 0 &&
                prev.gpu_memory_utilization === 0.8 &&
                initial.gpu_memory_utilization === 0.8
              ) {
                next.gpu_memory_utilization = recUtil;
                changed = true;
              }
              return changed ? next : prev;
            });
          }
        }
      })
      .catch((error) => {
        if (active) setCapError(error.message);
      });
    return () => {
      active = false;
    };
  }, [p.model_path, p.runtime_id, p.catalog_id, capRevision]);
  const selectedRuntime = runtimes?.items.find((r) => r.id === p.runtime_id);
  const isNativeV2 =
    selectedRuntime?.kind === "native_v2" ||
    selectedRuntime?.capabilities?.runtime_kind === "native_v2" ||
    selectedRuntime?.capabilities?.runtime_kind === "1catrt" ||
    !!caps?.native_v2;
  const defaultMtp = caps?.default_speculative_config;
  const spec = specOverride ?? (defaultMtp ? JSON.stringify(defaultMtp, null, 2) : "");
  let specValue: Record<string, unknown> | null = null;
  try {
    specValue = spec.trim() ? JSON.parse(spec) : null;
  } catch {
    /* Raw JSON remains editable and is validated on save. */
  }
  const offersEntMtp = adaptiveMtp(defaultMtp);
  const dynamic = adaptiveMtp(specValue);
  const rawMtpOptions = caps?.mtp_token_options ?? (caps?.accelerators.includes("mtp") ? [1, 2, 3, 4] : []);
  const depthOptions = rawMtpOptions.filter(count => !dynamic || count >= 3);
  function chooseDepth(count: number) {
    setP((prev) => (prev.auto_profile ? { ...prev, auto_profile: false } : prev));
    const next = { ...specValue, num_speculative_tokens: count };
    // A legacy MTP4 profile may omit the policy. Increasing its fixed depth
    // to five must not silently activate the engine's adaptive default.
    const policy = specValue?.sampling_policy as Record<string, unknown> | undefined;
    setSpec(JSON.stringify(offersEntMtp && !dynamic
      ? { ...next, sampling_policy: { ...policy, adaptive_mtp: "off" } } : next, null, 2));
  }
  function chooseAcceleration(method: string) {
    setP((prev) => (prev.auto_profile ? { ...prev, auto_profile: false } : prev));
    if (method === "off") { setSpec(""); return; }
    if (method === "dspark") {
      const base = caps?.default_speculative_config?.method === "dspark"
        ? caps.default_speculative_config
        : { method: "dspark", num_speculative_tokens: 7, draft_sample_method: "probabilistic" };
      setSpec(JSON.stringify(base, null, 2));
      return;
    }
    if (method === "dflash") {
      setDraftError("");
      if (caps?.bundled_dflash2) {
        setSpec(
          JSON.stringify(
            caps.default_speculative_config || {
              method: "dflash2",
              num_speculative_tokens: 7,
              dynamic: true,
            },
            null,
            2,
          ),
        );
        return;
      }
      setSpec(JSON.stringify({ method: isNativeV2 ? "dflash2" : method, kv_cache_dtype: "auto", draft_sample_method: "probabilistic",
        ...caps?.draft_speculative_config, model: caps?.draft_local_path || "" }, null, 2));
      return;
    }
    const mtp = defaultMtp || { method: "mtp", num_speculative_tokens: depthOptions.includes(4) ? 4 : depthOptions[0] || 4 };
    // "auto" enables adaptive depth for MTP5 on V100, so fixed mode must opt out explicitly.
    const chosen = offersEntMtp && method === "mtp"
      ? { ...mtp, sampling_policy: { adaptive_mtp: "off" } } : mtp;
    setSpec(JSON.stringify(chosen, null, 2));
  }
  const supportsDflash = !!caps?.accelerators.includes("dflash") || !!caps?.accelerators.includes("dflash2");
  const hasBundledDraft = !!caps?.bundled_dflash2;
  const draftRepo = caps?.draft_repo_id;
  const revision = caps?.draft_download_revision;
  const draftPath = caps && "draft_local_path" in caps ? caps.draft_local_path : specValue?.model;
  const wantsDraft = specValue?.method === "dflash" || specValue?.method === "dflash2";
  const needsDraft = wantsDraft && !!caps && !hasBundledDraft && !draftPath;
  const runtimeIncompatible = caps?.runtime_compatible === false;
  const v2InvalidTp = isNativeV2 && p.gpu_uuids.length > 0 && ![1, 2, 4, 8].includes(p.gpu_uuids.length);
  const [draftId, setDraftId] = useBrowserState<string | null>(
    "onecat:dflash-job:" + p.runtime_id + ":" + p.model_path, null);
  const [draftError, setDraftError] = useState("");
  const [startingDraft, setStartingDraft] = useState(false);
  useEffect(() => {
    if (caps?.draft_job_id && !draftId) setDraftId(caps.draft_job_id);
  }, [caps?.draft_job_id, draftId, setDraftId]);
  const { data: jobs, error: pollError } = useQuery<{ items: import("./api").Job[] }>(
    !draftPath && draftId ? "/api/jobs" : null, 1000);
  const job = jobs?.items.find(item => item.id === draftId);
  const draftDownloading = !!job && !["completed", "failed", "cancelled"].includes(job.state);
  const checked = useRef("");
  useEffect(() => {
    if (job?.state === "completed" && checked.current !== job.id) {
      checked.current = job.id;
      setCapRevision(value => value + 1);
    }
  }, [job?.id, job?.state]);
  const draftFailed = !!draftError || job?.state === "failed" || job?.state === "cancelled"
    || (!!jobs && !!draftId && !job) || (job?.state === "completed" && !draftPath);
  async function startDraftDownload(selectDflash = false) {
    if (selectDflash) chooseAcceleration("dflash");
    if (!draftRepo || !revision) {
      setDraftError(t("此运行包没有匹配的草稿下载版本。", "No matching draft release is available."));
      return;
    }
    checked.current = "";
    setDraftError("");
    setStartingDraft(true);
    try {
      const result = await mutation<import("./api").Job>("/api/hub/download", {
        repo_id: draftRepo, revision, runtime_id: p.runtime_id,
      });
      setDraftId(result.id);
    } catch (error) {
      setDraftError(String((error as Error).message || error));
    } finally {
      setStartingDraft(false);
    }
  }
  function set<K extends keyof Profile>(key: K, value: Profile[K]) {
    const manualKeys = new Set<keyof Profile>([
      "max_model_len",
      "max_num_seqs",
      "kv_cache_dtype",
      "gpu_memory_utilization",
      "dtype",
      "attention_backend",
      "enable_prefix_caching",
    ]);
    setP((prev) => ({
      ...prev,
      [key]: value,
      ...(prev.auto_profile && manualKeys.has(key) && prev[key] !== value ? { auto_profile: false } : {}),
    }));
  }
  const supportsAutoProfile = !!selectedRuntime?.capabilities?.studio_bridge?.zero_env_auto_profile;
  const [vramEstimate, setVramEstimate] = useState<VramEstimate | null>(null);
  const gpuKey = p.gpu_uuids.join(",");
  const specMethodKey = String(specValue?.method || "");
  useEffect(() => {
    if (!p.model_path && !p.catalog_id) return;
    let active = true;
    const timer = setTimeout(() => {
      mutation<VramEstimate>("/api/profiles/estimate-vram", {
        model_path: p.model_path || undefined,
        catalog_id: p.catalog_id || undefined,
        runtime_id: p.runtime_id || undefined,
        gpu_uuids: p.gpu_uuids.length ? p.gpu_uuids : undefined,
        tensor_parallel_size: p.gpu_uuids.length || p.tensor_parallel_size || 1,
        max_model_len: p.max_model_len,
        max_num_seqs: p.max_num_seqs,
        max_num_batched_tokens: p.max_num_batched_tokens,
        kv_cache_dtype: p.kv_cache_dtype || caps?.default_kv_cache_dtype || "auto",
        gpu_memory_utilization: p.gpu_memory_utilization,
        speculative_config: specMethodKey ? { method: specMethodKey } : null,
        draft_bytes: caps?.draft_bytes || undefined,
        draft_repo_id: caps?.draft_repo_id || undefined,
        ple_offload: p.ple_offload || "auto",
        auto_profile: !!p.auto_profile,
        hicache_gb: p.hicache_gb || 0,
        hicache_mode: p.hicache_mode ?? undefined,
        pack_dir: p.pack_dir || undefined,
        compact_prefill_lane: !!p.compact_prefill_lane,
        prefill_lane: !!p.prefill_lane,
        qsa_index: p.qsa_index || undefined,
        mmproj_path: p.mmproj_path || undefined,
        l3_nvme_gb: p.l3_nvme_gb || undefined,
      })
        .then((result) => {
          if (active) setVramEstimate(result);
        })
        .catch(() => {
          /* Keep previous estimate on transient network error. */
        });
    }, 120);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [
    p.model_path,
    p.catalog_id,
    p.runtime_id,
    gpuKey,
    p.tensor_parallel_size,
    p.max_model_len,
    p.max_num_seqs,
    p.max_num_batched_tokens,
    p.kv_cache_dtype,
    p.gpu_memory_utilization,
    p.ple_offload,
    p.auto_profile,
    p.hicache_gb,
    p.hicache_mode,
    p.pack_dir,
    p.compact_prefill_lane,
    p.prefill_lane,
    p.qsa_index,
    p.mmproj_path,
    p.l3_nvme_gb,
    specMethodKey,
    caps?.default_kv_cache_dtype,
    caps?.draft_bytes,
    caps?.draft_repo_id,
  ]);
  const canSave = !saving && !!caps && !runtimeIncompatible && !v2InvalidTp && !needsDraft && !!p.name && !!p.model_path && !!p.runtime_id && !!p.gpu_uuids.length;
  const pleLabels: Record<string, string> = {
    auto: t("自动", "Auto"),
    ram: t("内存", "RAM"),
    disk: t("硬盘", "Disk"),
  };
  const hasPleNgram = !!(caps?.has_ple_ngram || vramEstimate?.has_ple_ngram);
  const pleMode = p.ple_offload || "auto";
  const pleGb = vramEstimate?.offloaded_weights_gb
    ?? (caps?.ple_ngram_bytes ? caps.ple_ngram_bytes / 1024 ** 3 : 0);
  const hostAvailGb = vramEstimate?.host_ram_available_gb || caps?.host_ram_available_gb || 0;
  const activeProfile = activeEngine?.profile_id === p.id ? activeEngine?.profile : undefined;
  const matchedModel = localModels?.items.find((m) => m.path === p.model_path);
  const modelMaxContext = caps?.max_context || matchedModel?.max_context || 262144;
  const contextPresets = (
    modelMaxContext >= 262144
      ? [
          262144,
          ...(modelMaxContext >= 524288 || p.max_model_len >= 524288 ? [524288] : []),
          ...(modelMaxContext >= 1048576 || p.max_model_len >= 1048576 ? [1048576] : []),
        ]
      : [32768, 65536, 131072].filter((ctx) => ctx <= modelMaxContext || ctx === p.max_model_len)
  );
  const effectiveKv = p.kv_cache_dtype || caps?.default_kv_cache_dtype || "auto";
  const suggestInt8ForLongCtx =
    p.max_model_len >= 524288 &&
    !!caps?.int8_kv_available &&
    effectiveKv !== "int8" &&
    effectiveKv !== "int8_per_token_head" &&
    !!vramEstimate &&
    vramEstimate.status !== "ok";
  const changed = activeProfile ? [
    [
      t("显卡", "GPUs"),
      gpuSelectionLabel(activeProfile.gpu_uuids, gpus?.gpus, activeProfile.tensor_parallel_size),
      gpuSelectionLabel(p.gpu_uuids, gpus?.gpus, p.tensor_parallel_size),
    ],
    [t("上下文", "Context"), formatContextLen(activeProfile.max_model_len), formatContextLen(p.max_model_len)],
    [t("加速", "Acceleration"), accelerationLabel(activeProfile) || t("关闭", "Off"),
      accelerationLabel({ speculative_config: specValue }) || t("关闭", "Off")],
    ...(hasPleNgram ? [[
      "N-gram",
      pleLabels[activeProfile.ple_offload || "auto"] || "Auto",
      pleLabels[pleMode] || "Auto",
    ]] : []),
  ].filter(([, before, after]) => before !== after) : [];
  const { runWithVramCheck, vramModal } = useVramGuardedLaunch();
  async function saveProfile(launch: boolean) {
    setSaving(true);
    try {
      const profile = await mutation<Profile>("/api/profiles", {
        ...p, dtype: undefined, kv_cache_dtype: p.kv_cache_dtype || undefined, ple_offload: pleMode, speculative_config: specOverride === null ? undefined : wantsDraft ? (hasBundledDraft ? specValue : { ...specValue, model: draftPath }) : spec.trim() ? JSON.parse(spec) : null,
        extra_args: JSON.parse(extras), default_sampling: { ...p.default_sampling, max_tokens: null },
        max_num_batched_tokens: undefined, attention_backend: undefined, quantization: undefined,
        tool_calling: undefined, tool_parser: undefined,
        vision_enabled: caps?.vision ? !!p.vision_enabled : undefined,
        enable_prefix_caching: undefined, enforce_eager: undefined,
        hardware_profile: hardware.trim() ? JSON.parse(hardware) : null,
      });
      if (modelId && remember) await mutation(`/api/models/${modelId}/default-profile`, { profile_id: profile.id }, "PUT");
      if (launch) {
        const job = await runWithVramCheck(
          () =>
            mutation<import("./api").Job>(
              modelId ? "/api/inference/load-model" : "/api/inference/load",
              { profile_id: profile.id, ...(modelId ? { model_id: modelId, agent } : {}) },
            ),
          { gpuUuids: profile.gpu_uuids },
        );
        if (!job || job === ACTION_CANCELLED) return;
        onLaunch?.(job);
      }
      for (const suffix of ["profile", "extras", "sampling", "hardware", "spec"])
        sessionStorage.removeItem(draftKey + ":" + suffix);
      onClose();
    } finally { setSaving(false); }
  }
  return (
    <Modal
      returnFocusRef={returnFocusRef}
      footer={<>
        {modelId && <label className="oc-default-profile"><Checkbox checked={remember} onCheckedChange={v => setRemember(v === true)} />{t("设为默认", "Set as default")}</label>}
        <div className="oc-actions">
          <Button variant="outline" onClick={onClose}>{t("取消", "Cancel")}</Button>
          <Action variant="outline" disabled={!canSave} run={() => saveProfile(false)}
            success={t("已保存", "Saved")}>{t("保存", "Save")}</Action>
          <Action disabled={!canSave} run={() => saveProfile(true)}>
            <Play />{activeProfile ? t("重新加载", "Reload") : t("加载模型", "Load model")}
          </Action>
        </div>
      </>}
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
      title={
        initial.name || initial.catalog_id || initial.model_path
          ? modelLabel(initial)
          : t("模型运行设置", "Model settings")
      }
    >
      {!!changed.length && <p className="oc-profile-change" role="status">{t("重启后应用", "Apply on restart")}: {changed.map(([label, before, after]) => `${label} ${before} → ${after}`).join(" · ")}</p>}
      {runtimeIncompatible && (
        <ErrorNotice
          error={
            caps?.runtime_mismatch_reason ||
            t(
              "当前所选运行环境与该模型不兼容，请在下方高级设置中切换匹配的运行环境。",
              "The selected runtime is not compatible with this model. Choose a compatible runtime in Advanced settings.",
            )
          }
        />
      )}
      {supportsAutoProfile && (
        <div
          className="oc-autotune-bar"
          data-on={p.auto_profile ? "true" : "false"}
          onClick={() => set("auto_profile", !p.auto_profile)}
        >
          <span className="oc-autotune-left">
            <span className="oc-autotune-icon" aria-hidden="true">
              <Sparkles size={14} />
            </span>
            <span>{t("自动调优", "Auto-tune")}</span>
            <span className="oc-autotune-tag">
              {p.auto_profile ? "AUTO" : t("自定义", "Custom")}
            </span>
          </span>
          <button
            type="button"
            role="switch"
            aria-checked={!!p.auto_profile}
            aria-label={t("自动调优", "Auto-tune")}
            className="oc-switch"
            onClick={(e) => {
              e.stopPropagation();
              set("auto_profile", !p.auto_profile);
            }}
          >
            <span className="oc-switch-thumb" />
          </button>
        </div>
      )}
      {isNativeV2 && (
        <div
          className="oc-ctx-hint"
          style={{ marginTop: 8, marginBottom: 8 }}
        >
          <span>
            {t(
              "1CatRT V2 纯 Rust 引擎：首次加载自动预打包 .1cw 至本地持久化缓存，二次加载秒级就绪；开启「自动调优」时并发与上下文按显存自动最优分配。",
              "1CatRT V2 pure-Rust engine: first launch auto-packs .1cw into persistent local cache for fast reloads; Auto-tune resolves VRAM-optimal concurrency & context.",
            )}
          </span>
        </div>
      )}
      <VramMeter
        estimate={vramEstimate}
        totalHostGpus={gpus?.gpus.length}
        onApplyUtilization={(u) => set("gpu_memory_utilization", u)}
      />
      <div ref={transitionRef} className="oc-form-grid">
        <div className="oc-field">
          <NumberField
            label={t("最大上下文", "Context")}
            value={p.max_model_len}
            onChange={(v) => set("max_model_len", v)}
            min={512}
            max={Math.max(modelMaxContext, p.max_model_len || 262144)}
          />
          <div className="oc-ctx-pills" role="group" aria-label={t("上下文预设", "Context presets")}>
            {contextPresets.map((ctx) => (
              <button
                key={ctx}
                type="button"
                className="oc-ctx-pill"
                aria-pressed={p.max_model_len === ctx}
                onClick={() => set("max_model_len", ctx)}
              >
                {formatContextLen(ctx)}
              </button>
            ))}
          </div>
          {suggestInt8ForLongCtx && (
            <div className="oc-ctx-hint">
              <span>
                {t(
                  `${formatContextLen(p.max_model_len)} 上下文在当前 KV 精度下显存偏紧，开启 INT8 KV Cache 可使容量翻倍。`,
                  `${formatContextLen(p.max_model_len)} context is tight with current KV dtype; INT8 KV Cache doubles capacity.`,
                )}
              </span>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() => set("kv_cache_dtype", isNativeV2 ? "int8" : "int8_per_token_head")}
              >
                {t("切换 INT8 KV", "Switch to INT8 KV")}
              </Button>
            </div>
          )}
        </div>
        <div className="oc-field oc-concurrency-presets">
          <span className="oc-field-label">
            {t("服务并发", "Concurrency")}
            {isNativeV2 && p.auto_profile ? (
              <span className="oc-muted" style={{ marginLeft: 6, fontWeight: 400 }}>
                {t("（自动调优已接管）", "(Auto-managed)")}
              </span>
            ) : null}
          </span>
          <div className="oc-actions" style={{ gap: 6 }} role="group" aria-label={t("服务并发", "Concurrency")}>
            {Array.from(
              new Set(
                isNativeV2
                  ? [1, 4, 8, 16, 32, 64, p.max_num_seqs || 4]
                  : [1, 2, 4, 8, p.max_num_seqs || 4],
              ),
            )
              .sort((a, b) => a - b)
              .map((value) => (
                <Button
                  key={value}
                  type="button"
                  size="sm"
                  style={{ minWidth: 44, paddingInline: 9 }}
                  aria-pressed={!p.auto_profile && p.max_num_seqs === value}
                  variant={!p.auto_profile && p.max_num_seqs === value ? "secondary" : "outline"}
                  onClick={() => {
                    if (isNativeV2 && p.auto_profile) {
                      setP((prev) => ({ ...prev, auto_profile: false, max_num_seqs: value }));
                    } else {
                      set("max_num_seqs", value);
                    }
                  }}
                >
                  <Check size={14} aria-hidden="true" />{value}
                </Button>
              ))}
          </div>
        </div>

          <Field label={t("推理加速", "Acceleration")}>
            <select
              value={
                dynamic
                  ? "entmtp"
                  : specValue?.method === "dflash2"
                    ? "dflash"
                    : String(specValue?.method || "off")
              }
              onChange={e => chooseAcceleration(e.target.value)}
            >
              <option value="off">{t("关闭", "Off")}</option>
              {(caps?.accelerators.includes("mtp") || specValue?.method === "mtp") && (
                <option
                  value="mtp"
                  disabled={!caps?.accelerators.includes("mtp")}
                >
                  {offersEntMtp ? `MTP${!dynamic && specValue?.method === "mtp" ? specValue.num_speculative_tokens : 5} · ${t("固定", "Fixed")}` : "MTP"}
                </option>
              )}
              {(offersEntMtp || dynamic) && <option value="entmtp" disabled={!offersEntMtp}>EntMTP · {t("动态", "Adaptive")}</option>}
              {(caps?.accelerators.includes("dspark") || specValue?.method === "dspark") && (
                <option value="dspark" disabled={!caps?.accelerators.includes("dspark")}>
                  DSpark7 · {t("内置草稿", "Built-in")}
                </option>
              )}
              {(supportsDflash || wantsDraft) && (
                <option
                  value="dflash"
                  disabled={!supportsDflash}
                >
                  {supportsDflash
                    ? hasBundledDraft
                      ? `DFlash2 · ${t("已内置", "Built-in")}`
                      : draftPath
                        ? `DFlash2 · ${t("已就绪", "Ready")}`
                        : `DFlash2 · ${t("需下载", "Download")}`
                    : "DFlash2"}
                </option>
              )}
            </select>
          </Field>
          {supportsDflash && !hasBundledDraft && !draftPath && !wantsDraft && !draftDownloading && (
            <div className="oc-dflash-card">
              <div className="oc-dflash-row">
                <span className="oc-dflash-meta">
                  <span className="oc-dflash-icon" aria-hidden="true"><Zap size={14} /></span>
                  <strong>DFlash2</strong>
                  {caps?.draft_bytes && <span className="oc-dflash-size">{bytes(caps.draft_bytes)}</span>}
                </span>
                <Button type="button" size="sm" variant="outline" disabled={startingDraft || !revision} onClick={() => void startDraftDownload(true)}>
                  <Download size={14} />{t("下载并启用", "Download & enable")}
                </Button>
              </div>
            </div>
          )}
          {((wantsDraft && !!caps && !hasBundledDraft && !draftPath) || draftDownloading) && (
            <div className="oc-dflash-card" role="status">
              <div className="oc-dflash-row">
                <span className="oc-dflash-meta">
                  <span className="oc-dflash-icon" aria-hidden="true"><Zap size={14} /></span>
                  <strong>DFlash2</strong>
                  {caps?.draft_bytes && <span className="oc-dflash-size">{bytes(caps.draft_bytes)}</span>}
                  {draftDownloading && job && <span className="oc-dflash-size">{jobLabel(job.stage, t)}</span>}
                </span>
                {!draftDownloading && revision && (
                  <Button type="button" size="sm" disabled={startingDraft} onClick={() => void startDraftDownload(false)}>
                    <Download size={14} />
                    {draftFailed
                      ? t("重试下载", "Retry")
                      : t("下载草稿", "Download draft")}
                  </Button>
                )}
                {draftDownloading && job && (
                  <Action
                    variant="ghost"
                    disabled={job.cancel_requested}
                    run={() => mutation(`/api/jobs/${job.id}/cancel`)}
                  >
                    {t("取消", "Cancel")}
                  </Action>
                )}
              </div>
              {draftDownloading && job && (
                <DownloadProgressBar job={job} expectedBytes={caps?.draft_bytes ?? undefined} />
              )}
              <ErrorNotice error={draftError || pollError || (job?.state === "failed" ? job.error : "") || (!revision
                ? t("暂无匹配草稿版本", "No matching draft release")
                : job?.state === "completed" && !draftPath ? t("校验中…", "Verifying…") : "")} />
            </div>
          )}
          {wantsDraft && (hasBundledDraft || !!draftPath) && (
            <div className="oc-dflash-card" data-ready="true">
              <div className="oc-dflash-row">
                <span className="oc-dflash-meta">
                  <span className="oc-dflash-icon" aria-hidden="true"><Check size={14} /></span>
                  <strong>DFlash2</strong>
                  <span className="oc-dflash-size">
                    {hasBundledDraft ? t("已内置", "Built-in") : t("已就绪", "Ready")}
                  </span>
                </span>
              </div>
            </div>
          )}
          {specValue?.method === "mtp" && depthOptions.length > 0 && (
            <Field
              label={t("MTP 预测 token 数", "MTP speculative tokens")}
              hint={t(
                dynamic ? "动态预测已开启，此处设置每轮最多预测的 token 数。" : "每轮预测的 token 数。",
                dynamic ? "Adaptive depth is on. This is the maximum tokens drafted per round." : "Number of tokens drafted per round.",
              )}
            >
              <Segments className="oc-segments" role="radiogroup" aria-label={t("MTP 预测 token 数", "MTP speculative tokens")}
                onKeyDown={event => {
                  if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) return;
                  event.preventDefault();
                  const options = depthOptions;
                  const current = options.indexOf(Number(specValue.num_speculative_tokens || 4));
                  const next = (current + (event.key === "ArrowLeft" || event.key === "ArrowUp" ? -1 : 1) + options.length) % options.length;
                  chooseDepth(options[next]);
                  event.currentTarget.querySelectorAll<HTMLButtonElement>("button")[next]?.focus();
                }}>
                {depthOptions.map(count => (
                  <button key={count} type="button" role="radio"
                    aria-checked={Number(specValue.num_speculative_tokens || 4) === count}
                    tabIndex={Number(specValue.num_speculative_tokens || 4) === count ? 0 : -1}
                    onClick={() => chooseDepth(count)}>
                    {count}
                  </button>
                ))}
              </Segments>
            </Field>
          )}
          {hasPleNgram && !isNativeV2 && (
            <Field
              label={t("N-gram 表存放 (PLE)", "N-gram table placement (PLE)")}
              hint={
                pleMode === "disk"
                  ? t(
                      `已自动识别 ${pleGb.toFixed(1)} GB N-gram 表：硬盘直读 mmap，仅占 ~1.5 GB 内存缓存（0 显存，Prefill 无损，低内存推荐）。`,
                      `Detected ${pleGb.toFixed(1)} GB N-gram table: streams from disk mmap with ~1.5 GB RAM cache (0 VRAM, lossless prefill).`,
                    )
                  : pleMode === "ram"
                    ? t(
                        `已自动识别 ${pleGb.toFixed(1)} GB N-gram 表：常驻锁页内存，极限解码速度（0 显存${hostAvailGb > 0 ? `，本机可用内存 ${hostAvailGb.toFixed(1)} GB` : ""}）。`,
                        `Detected ${pleGb.toFixed(1)} GB N-gram table: pinned in host RAM for peak decode speed (0 VRAM${hostAvailGb > 0 ? `, ${hostAvailGb.toFixed(1)} GB RAM free` : ""}).`,
                      )
                    : t(
                        `已自动识别 ${pleGb.toFixed(1)} GB N-gram 表（0 显存）：内存充裕放内存，低内存或容器受限自动切硬盘${vramEstimate?.ple_resolved_mode ? `（当前预计：${vramEstimate.ple_resolved_mode === "disk" ? "放硬盘" : "放内存"}）` : ""}。`,
                        `Detected ${pleGb.toFixed(1)} GB N-gram table (0 VRAM): uses RAM when headroom allows, else auto-falls back to disk${vramEstimate?.ple_resolved_mode ? ` (est: ${vramEstimate.ple_resolved_mode === "disk" ? "Disk" : "RAM"})` : ""}.`,
                      )
              }
            >
              <Segments
                className="oc-segments"
                role="radiogroup"
                aria-label={t("N-gram 表存放 (PLE)", "N-gram table placement (PLE)")}
              >
                {(
                  [
                    ["auto", t("自动", "Auto")],
                    ["ram", t("放内存", "RAM")],
                    ["disk", t("放硬盘", "Disk")],
                  ] as const
                ).map(([value, label]) => (
                  <button
                    key={value}
                    type="button"
                    role="radio"
                    aria-checked={pleMode === value}
                    tabIndex={pleMode === value ? 0 : -1}
                    onClick={() => set("ple_offload", value)}
                  >
                    {label}
                  </button>
                ))}
              </Segments>
              {caps && caps.ple_offload_supported === false && (
                <p className="oc-muted" style={{ margin: "6px 0 0", fontSize: 12 }}>
                  {!runtimes?.items.length || !p.runtime_id
                    ? t(
                        "尚未安装推理运行环境，请先在「设置 → 运行环境」安装 1CatRT 后即可使用。",
                        "No inference runtime is installed yet; install 1CatRT in Settings → Runtime first.",
                      )
                    : t(
                        "当前运行环境版本较旧，暂不支持 --ple-offload 切换；升级 1CatRT / 1Cat-vLLM 至 1.6.1+ 后自动生效。",
                        "The selected runtime does not support --ple-offload yet; upgrade 1CatRT / 1Cat-vLLM to 1.6.1+ to apply.",
                      )}
                </p>
              )}
            </Field>
          )}
          {caps?.vision && (
            <Field
              label={t("多模态图片输入", "Multimodal image input")}
              hint={t(
                "开启后可在聊天中发送图片；仅纯文本推理时可关闭以节省显存。",
                "Enable image input in chat; turn off for text-only inference to save VRAM.",
              )}
            >
              <Segments
                className="oc-segments"
                role="radiogroup"
                aria-label={t("多模态图片输入", "Multimodal image input")}
              >
                <button
                  type="button"
                  role="radio"
                  aria-checked={!!p.vision_enabled}
                  tabIndex={p.vision_enabled ? 0 : -1}
                  onClick={() => set("vision_enabled", true)}
                >
                  {t("开启", "On")}
                </button>
                <button
                  type="button"
                  role="radio"
                  aria-checked={!p.vision_enabled}
                  tabIndex={!p.vision_enabled ? 0 : -1}
                  onClick={() => set("vision_enabled", false)}
                >
                  {t("关闭（省显存）", "Off (save VRAM)")}
                </button>
              </Segments>
            </Field>
          )}
      </div>
      <ErrorNotice error={capError} />
      {capError && <Button variant="outline" onClick={() => setCapRevision(value => value + 1)}>{t("重新检查模型能力", "Retry capability check")}</Button>}
      <AdvancedSettings needsGpu={p.gpu_uuids.length === 0}>
      <div className="oc-form-grid">
        {!modelId && <Field label={t("方案名称", "Configuration name")}>
          <Input value={p.name} onChange={(e) => set("name", e.target.value)} />
        </Field>}
        <Field label={t("运行环境", "Runtime")}>
          <select
            value={p.runtime_id}
            onChange={(e) => {
              const runtime_id = e.target.value;
              setP(prev => ({ ...prev, runtime_id, kv_cache_dtype: "" }));
              setSpec(null);
              setCaps(undefined);
            }}
          >
            <option value="">
              {t("选择匹配的运行环境", "Choose a compatible runtime")}
            </option>
            {runtimes?.items.map((r) => (
              <option key={r.id} value={r.id}>
                {r.name}
              </option>
            ))}
          </select>
        </Field>
        {!modelId && <Field label={t("模型目录", "Model directory")}>
          <select
            value={p.model_path}
            onChange={(e) => {
              setSpec(null);
              setCaps(undefined);
              const model = localModels?.items.find(
                (m) => m.path === e.target.value,
              );
              setP((prev) => ({
                ...prev,
                model_path: model?.path || "",
                kv_cache_dtype: "",
                catalog_id: model?.catalog_id || null,
              }));
            }}
          >
            <option value="">{t("选择本地模型", "Select local model")}</option>
            {p.model_path &&
              !localModels?.items.some((m) => m.path === p.model_path) && (
                <option value={p.model_path}>{p.model_path}</option>
              )}
            {localModels?.items
              .filter((m) => m.role !== "draft")
              .map((m) => (
                <option key={m.id} value={m.path}>
                  {modelLabel(m.name)}
                </option>
              ))}
          </select>
        </Field>}
      </div>
      <div className="oc-profile-gpus">
      <Field
        label={
          gpus?.gpus.length
            ? t(
                `运行显卡（已选 ${p.gpu_uuids.length} / ${gpus.gpus.length} 张 · TP${Math.max(1, p.gpu_uuids.length)}）`,
                `GPUs (${p.gpu_uuids.length} / ${gpus.gpus.length} selected · TP${Math.max(1, p.gpu_uuids.length)})`,
              )
            : t("运行显卡", "GPUs")
        }
      >
        {(gpus?.gpus.length || 0) >= 2 && (
          <div className="oc-gpu-quick-presets" role="group" aria-label={t("显卡快速选择", "GPU quick select")}>
            {(() => {
              const sortedGpus = [...(gpus?.gpus || [])].sort((a, b) => a.index - b.index);
              const occupiedMap = activeEngine?.occupied_gpus || {};
              const freeGpus = sortedGpus.filter((g) => !occupiedMap[g.uuid]);
              const hasOccupied = freeGpus.length < sortedGpus.length;
              const presets: { key: string; label: string; uuids: string[] }[] = [];
              if (hasOccupied && freeGpus.length > 0) {
                presets.push({
                  key: "free-dual",
                  label: t(
                    `空闲显卡（双开 · ${freeGpus.length}卡）`,
                    `Free GPUs (Dual-run · ${freeGpus.length})`,
                  ),
                  uuids: freeGpus.map((g) => g.uuid),
                });
              }
              if (sortedGpus.length > 4) {
                for (let start = 0; start + 4 <= sortedGpus.length; start += 4) {
                  const bank = sortedGpus.slice(start, start + 4);
                  presets.push({
                    key: `bank-${start}`,
                    label: t(
                      `GPU ${bank[0].index}–${bank[bank.length - 1].index}（4卡）`,
                      `GPU ${bank[0].index}–${bank[bank.length - 1].index} (4 GPUs)`,
                    ),
                    uuids: bank.map((g) => g.uuid),
                  });
                }
              }
              if (sortedGpus.length >= 4) {
                const firstPair = sortedGpus.slice(0, 2);
                const secondPair = sortedGpus.slice(2, 4);
                presets.push({
                  key: "first-2",
                  label: t("前 2 卡", "First 2"),
                  uuids: firstPair.map((g) => g.uuid),
                });
                if (sortedGpus.length === 4) {
                  presets.push({
                    key: "last-2",
                    label: t("后 2 卡", "Last 2"),
                    uuids: secondPair.map((g) => g.uuid),
                  });
                }
              }
              if (sortedGpus.length >= 4 || hasOccupied) {
                presets.push({
                  key: "all",
                  label: t(`全部 ${sortedGpus.length} 卡`, `All ${sortedGpus.length}`),
                  uuids: sortedGpus.map((g) => g.uuid),
                });
              }
              const currentKey = [...p.gpu_uuids].sort().join(",");
              return presets.map((preset) => {
                const active = [...preset.uuids].sort().join(",") === currentKey;
                return (
                  <button
                    key={preset.key}
                    type="button"
                    className="oc-ctx-pill"
                    aria-pressed={active}
                    onClick={() =>
                      setP((prev) => ({
                        ...prev,
                        gpu_uuids: preset.uuids,
                        tensor_parallel_size: Math.max(1, preset.uuids.length),
                      }))
                    }
                  >
                    {preset.label}
                  </button>
                );
              });
            })()}
          </div>
        )}
        <div className="oc-gpu-choices">
          {[...(gpus?.gpus || [])]
            .sort((a, b) => a.index - b.index)
            .map((d) => {
              const occupied = activeEngine?.occupied_gpus?.[d.uuid];
              return (
            <label key={d.uuid} className="oc-gpu-choice">
              <Checkbox
                checked={p.gpu_uuids.includes(d.uuid)}
                onCheckedChange={(checked) => {
                  const order = new Map((gpus?.gpus || []).map((g) => [g.uuid, g.index]));
                  setP((prev) => {
                    const nextSet = new Set(prev.gpu_uuids);
                    if (checked) nextSet.add(d.uuid);
                    else nextSet.delete(d.uuid);
                    const selected = [...nextSet].sort(
                      (a, b) => (order.get(a) ?? 0) - (order.get(b) ?? 0),
                    );
                    return {
                      ...prev,
                      gpu_uuids: selected,
                      tensor_parallel_size: Math.max(1, selected.length),
                    };
                  });
                }}
              />
              <span>
                GPU {d.index} · {d.name}
                <small>
                  {d.memory_used_mib == null
                    ? "—"
                    : Math.round(d.memory_used_mib / 1024)}{" "}
                  /{" "}
                  {d.memory_total_mib == null
                    ? "—"
                    : Math.round(d.memory_total_mib / 1024)}{" "}
                  GB
                  {occupied?.served_model_name
                    ? ` · ${t("运行中", "Running")}: ${occupied.served_model_name}`
                    : ""}
                </small>
              </span>
            </label>
              );
            })}
        </div>
        {(() => {
          const running = (activeEngine?.instances || []).filter((inst) =>
            ["ready", "loading", "unavailable"].includes(inst.state),
          );
          if (!running.length || !p.gpu_uuids.length) return null;
          const selectedSet = new Set(p.gpu_uuids);
          const overlapping = running.filter((inst) => {
            const gpusOfInst = inst.profile?.gpu_uuids || [];
            return !gpusOfInst.length || gpusOfInst.some((u) => selectedSet.has(u));
          });
          const nonOverlapping = running.filter((inst) => !overlapping.includes(inst));
          const aliasConflict = nonOverlapping.find(
            (inst) =>
              inst.profile?.served_model_name &&
              inst.profile.served_model_name === p.served_model_name,
          );
          if (aliasConflict) {
            const suggested = `${p.served_model_name}-2`;
            return (
              <div className="oc-ctx-hint" style={{ marginTop: 8 }}>
                <span>
                  {t(
                    `模型服务名「${p.served_model_name}」已被另一组显卡上的运行实例占用，并行双开需使用不同的 API 模型名称。`,
                    `API model name "${p.served_model_name}" is already used by another running instance; use a distinct name to dual-run.`,
                  )}
                </span>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => set("served_model_name", suggested)}
                >
                  {t(`改名为 ${suggested}`, `Rename to ${suggested}`)}
                </Button>
              </div>
            );
          }
          if (overlapping.length === 0) {
            return (
              <p
                style={{
                  margin: "8px 0 0",
                  fontSize: 12,
                  color: "var(--oc-success, #34d399)",
                }}
              >
                {t(
                  `并行双开：所选显卡空闲，启动后将与当前运行中的 ${running.length} 个模型并行服务（互不中断）。`,
                  `Concurrent dual-run: selected GPUs are free; will run alongside ${running.length} active model(s) without interruption.`,
                )}
              </p>
            );
          }
          const names = overlapping
            .map((inst) => inst.profile?.served_model_name || inst.profile?.name || "")
            .filter(Boolean)
            .join("、");
          return (
            <p className="oc-muted" style={{ margin: "8px 0 0", fontSize: 12 }}>
              {t(
                `所选显卡与运行中的「${names}」重叠，启动时将自动替换冲突实例${nonOverlapping.length ? `（其余 ${nonOverlapping.length} 个实例不受影响）` : ""}。`,
                `Selected GPUs overlap "${names}"; conflicting instance(s) will be replaced${nonOverlapping.length ? ` (${nonOverlapping.length} other instance(s) unaffected)` : ""}.`,
              )}
            </p>
          );
        })()}
        {v2InvalidTp ? (
          <p role="alert" style={{ margin: "6px 0 0", fontSize: 12, color: "var(--oc-danger, #f87171)" }}>
            {t(
              `1CatRT V2 要求张量并行显卡数量为 2 的幂（1 / 2 / 4 / 8 张），当前选择了 ${p.gpu_uuids.length} 张，请调整后再保存或启动。`,
              `1CatRT V2 requires a power-of-two GPU count (1, 2, 4, or 8). Currently ${p.gpu_uuids.length} selected; adjust before saving or launching.`,
            )}
          </p>
        ) : p.gpu_uuids.length > 0 && (p.gpu_uuids.length & (p.gpu_uuids.length - 1)) !== 0 && (
          <p className="oc-muted" style={{ margin: "6px 0 0", fontSize: 12 }}>
            {t(
              `当前选择了 ${p.gpu_uuids.length} 张显卡（非 2 的幂），部分模型可能无法按 TP${p.gpu_uuids.length} 均匀切分注意力头，建议选择 1 / 2 / 4 / 8 张。`,
              `${p.gpu_uuids.length} GPUs selected (not a power of two). Most models split attention heads cleanly on 1, 2, 4, or 8 GPUs.`,
            )}
          </p>
        )}
      </Field>
        <Field label={t("显存使用上限", "GPU memory limit")}>
          <div className="oc-memory-limit">
            <input type="range" min={10} max={98} step={1}
              value={Math.round(p.gpu_memory_utilization * 100)}
              aria-valuetext={`${Math.round(p.gpu_memory_utilization * 100)}%`}
              onChange={e => set("gpu_memory_utilization", Number(e.target.value) / 100)} />
            <output>{Math.round(p.gpu_memory_utilization * 100)}%</output>
          </div>
        </Field>
      </div>
        <div className="oc-form-grid">
        <Field label={t("API 模型名称", "API model name")}>
          <Input
            value={p.served_model_name}
            onChange={(e) => set("served_model_name", e.target.value)}
          />
        </Field>
        <Field label="KV Cache">
          <select
            value={p.kv_cache_dtype || caps?.default_kv_cache_dtype || (isNativeV2 ? "fp16" : "auto")}
            onChange={(e) => set("kv_cache_dtype", e.target.value)}
          >
            {isNativeV2 ? (
              <>
                <option value="fp16">{t("FP16（默认 · 无损）", "FP16 (Default · Lossless)")}</option>
                <option value="int8">{t("INT8（推荐 · 翻倍 KV 容量）", "INT8 (2× KV Capacity)")}</option>
                {p.kv_cache_dtype === "int8_per_token_head" && (
                  <option value="int8_per_token_head">INT8 · Per Token/Head (V2 INT8)</option>
                )}
                <option value="fp8_e4m3">{t("FP8 E4M3（2× KV 容量）", "FP8 E4M3 (2× KV Capacity)")}</option>
                {p.kv_cache_dtype === "fp8" && (
                  <option value="fp8">FP8 (E4M3)</option>
                )}
                <option value="tq4_nc">{t("TQ4-NC（4-bit · 最大 KV 容量）", "TQ4-NC (4-bit · Max KV Capacity)")}</option>
                {p.kv_cache_dtype === "nvfp4" && (
                  <option value="nvfp4">NVFP4 (4-bit)</option>
                )}
              </>
            ) : (
              <>
                <option value="auto">Auto</option>
                {(caps?.int8_kv_available || p.kv_cache_dtype === "int8_per_token_head") && (
                  <option value="int8_per_token_head">INT8 · Per Token/Head</option>
                )}
                <option value="float16">FP16</option>
                <option value="fp8_e5m2">FP8 E5M2</option>
                <option value="fp8_e4m3">FP8 E4M3</option>
              </>
            )}
          </select>
        </Field>
        </div>
        {isNativeV2 && (
          <div className="oc-form-grid">
            {caps?.supports_hicache_auto ? (() => {
              const effectiveHiMode: "auto" | "off" | "manual" =
                p.hicache_mode ?? ((p.hicache_gb ?? 0) > 0 ? "manual" : "auto");
              const safeRamCapGb =
                hostAvailGb > 0
                  ? Math.max(0, Math.floor(Math.min(hostAvailGb - 4, hostAvailGb * 0.75)))
                  : 0;
              return (
                <Field
                  label={t("主机内存扩容 (Host KV / L2)", "Host RAM Tiering (Host KV / L2)")}
                  hint={
                    effectiveHiMode === "auto"
                      ? t(
                          "自动模式（推荐）：0 字节启动锁页，按需启用 Premix L2 前缀状态池，多轮对话无损提速。",
                          "Auto (recommended): zero startup pinning, lazily enables Premix L2 prefix state pool.",
                        )
                      : effectiveHiMode === "off"
                        ? t(
                            "显式传入 --hicache-gb 0，彻底关闭 L2 KV 与前缀状态卸载，仅驻留显存。",
                            "Passes --hicache-gb 0 to disable all L2 KV and prefix-state offloading.",
                          )
                        : t(
                            `统一锁页主机内存预算（GiB），用于 Active Sparse Host KV 扩容与 L2 HiCache${safeRamCapGb > 0 ? `；本机建议上限约 ${safeRamCapGb} GiB` : ""}。`,
                            `Pinned CPU RAM budget (GiB) for Active Sparse Host KV + L2 HiCache${safeRamCapGb > 0 ? `; host safe cap ~${safeRamCapGb} GiB` : ""}.`,
                          )
                  }
                >
                  <Segments
                    className="oc-segments"
                    role="radiogroup"
                    aria-label={t("主机内存扩容模式", "Host RAM tiering mode")}
                  >
                    <button
                      type="button"
                      role="radio"
                      aria-checked={effectiveHiMode === "auto"}
                      onClick={() =>
                        setP((prev) => ({ ...prev, hicache_mode: "auto", hicache_gb: 0 }))
                      }
                    >
                      {t("自动状态池", "Auto L2")}
                    </button>
                    <button
                      type="button"
                      role="radio"
                      aria-checked={effectiveHiMode === "manual"}
                      onClick={() =>
                        setP((prev) => ({
                          ...prev,
                          hicache_mode: "manual",
                          hicache_gb:
                            (prev.hicache_gb ?? 0) > 0
                              ? prev.hicache_gb
                              : Math.min(32, safeRamCapGb > 0 ? Math.max(8, safeRamCapGb) : 32),
                        }))
                      }
                    >
                      {t("指定容量", "Manual GiB")}
                    </button>
                    <button
                      type="button"
                      role="radio"
                      aria-checked={effectiveHiMode === "off"}
                      onClick={() =>
                        setP((prev) => ({ ...prev, hicache_mode: "off", hicache_gb: 0 }))
                      }
                    >
                      {t("关闭", "Off")}
                    </button>
                  </Segments>
                  {effectiveHiMode === "manual" && (
                    <div style={{ marginTop: 8, display: "grid", gap: 6 }}>
                      <NumberField
                        label={t("锁页主机内存预算 (GiB)", "Pinned CPU RAM budget (GiB)")}
                        value={p.hicache_gb ?? 32}
                        min={1}
                        max={512}
                        step={4}
                        onChange={(v) =>
                          setP((prev) => ({
                            ...prev,
                            hicache_mode: "manual",
                            hicache_gb: Math.max(1, v),
                          }))
                        }
                      />
                      <div className="oc-ctx-pills" role="group" aria-label="Host KV presets">
                        {[16, 32, 64, 128]
                          .filter((g) => safeRamCapGb <= 0 || g <= Math.max(64, safeRamCapGb))
                          .map((gb) => (
                            <button
                              key={gb}
                              type="button"
                              className="oc-ctx-pill"
                              aria-pressed={Number(p.hicache_gb || 0) === gb}
                              onClick={() =>
                                setP((prev) => ({
                                  ...prev,
                                  hicache_mode: "manual",
                                  hicache_gb: gb,
                                }))
                              }
                            >
                              {gb} GiB
                            </button>
                          ))}
                      </div>
                      {safeRamCapGb > 0 && (p.hicache_gb ?? 0) > safeRamCapGb && (
                        <p className="oc-muted" style={{ margin: 0, fontSize: 12 }}>
                          {t(
                            `超出本机安全锁页上限（~${safeRamCapGb} GiB），启动时 1CatRT 将自动钳位以防止 OOM。`,
                            `Exceeds host safe pinned RAM cap (~${safeRamCapGb} GiB); 1CatRT will clamp automatically on start.`,
                          )}
                        </p>
                      )}
                    </div>
                  )}
                </Field>
              );
            })() : (
              <NumberField
                label={t("L2 主机内存 HiCache (GiB)", "L2 CPU RAM HiCache (GiB)")}
                hint={t("0 为关闭；>0 时将冷 KV 换出至锁页主机内存", "0 disables; >0 offloads cold KV blocks to pinned CPU RAM")}
                value={p.hicache_gb ?? 0}
                min={0}
                max={512}
                step={4}
                onChange={(v) => set("hicache_gb", Math.max(0, v))}
              />
            )}
            <Field
              label={t("默认贪婪采样 (--default-greedy)", "Default greedy (--default-greedy)")}
              hint={t("客户端未传采样参数时强制 temperature=0", "Force temperature=0 when clients omit sampling params")}
            >
              <Segments className="oc-segments" role="radiogroup" aria-label={t("默认贪婪采样", "Default greedy")}>
                <button
                  type="button"
                  role="radio"
                  aria-checked={!p.default_greedy}
                  onClick={() => set("default_greedy", false)}
                >
                  {t("遵循模型配置", "Model default")}
                </button>
                <button
                  type="button"
                  role="radio"
                  aria-checked={!!p.default_greedy}
                  onClick={() => set("default_greedy", true)}
                >
                  {t("强制贪婪", "Force greedy")}
                </button>
              </Segments>
            </Field>
            {caps?.supports_prefill_lane_opt_in ? (
              <Field
                label={t("Mini-PD Prefill 通道", "Mini-PD Prefill Lane")}
                hint={t(
                  "2.1+ 默认关闭以最大化 KV 显存容量（推荐）；开启后在长 Prompt 期间使用独立 SM 通道保护低延迟 Decode。",
                  "Off by default in 2.1+ for maximum KV capacity (recommended); opt in to isolate long prefills from decode latency.",
                )}
              >
                <Segments className="oc-segments" role="radiogroup" aria-label={t("Mini-PD Prefill 通道", "Mini-PD Prefill Lane")}>
                  <button
                    type="button"
                    role="radio"
                    aria-checked={!p.compact_prefill_lane && !p.prefill_lane}
                    onClick={() =>
                      setP((prev) => ({
                        ...prev,
                        compact_prefill_lane: false,
                        prefill_lane: false,
                      }))
                    }
                  >
                    {t("关闭（最大 KV）", "Off (Max KV)")}
                  </button>
                  <button
                    type="button"
                    role="radio"
                    aria-checked={!!p.compact_prefill_lane}
                    onClick={() =>
                      setP((prev) => ({
                        ...prev,
                        compact_prefill_lane: true,
                        prefill_lane: false,
                      }))
                    }
                  >
                    {t("紧凑开启", "Compact")}
                  </button>
                  <button
                    type="button"
                    role="radio"
                    aria-checked={!p.compact_prefill_lane && !!p.prefill_lane}
                    onClick={() =>
                      setP((prev) => ({
                        ...prev,
                        compact_prefill_lane: false,
                        prefill_lane: true,
                      }))
                    }
                  >
                    {t("标准开启", "Standard")}
                  </button>
                </Segments>
              </Field>
            ) : (
              <Field
                label={t("紧凑 Prefill 通道 (--compact-prefill-lane)", "Compact prefill lane (--compact-prefill-lane)")}
                hint={t("降低 Mini-PD 私有暂存显存，适合 16GB 或高上下文场景", "Reduces Mini-PD scratchpad VRAM for tighter GPUs or long contexts")}
              >
                <Segments className="oc-segments" role="radiogroup" aria-label={t("紧凑 Prefill 通道", "Compact prefill lane")}>
                  <button
                    type="button"
                    role="radio"
                    aria-checked={!p.compact_prefill_lane}
                    onClick={() => set("compact_prefill_lane", false)}
                  >
                    {t("标准", "Standard")}
                  </button>
                  <button
                    type="button"
                    role="radio"
                    aria-checked={!!p.compact_prefill_lane}
                    onClick={() => set("compact_prefill_lane", true)}
                  >
                    {t("紧凑省显存", "Compact")}
                  </button>
                </Segments>
              </Field>
            )}
            <NumberField
              label={t("单次请求超时（秒）", "Request timeout (s)")}
              hint={t("1CatRT 默认 3000 秒，上限 7200 秒", "1CatRT default is 3000s, max 7200s")}
              value={p.request_timeout_s ?? 3000}
              min={10}
              max={7200}
              step={60}
              onChange={(v) => set("request_timeout_s", Math.min(7200, Math.max(10, v)))}
            />
            {caps?.supports_qsa_index && [2, 4].includes(p.gpu_uuids.length || p.tensor_parallel_size) && (
              <Field
                label={t("QSA 索引存储 (--qsa-index)", "QSA Index Storage (--qsa-index)")}
                hint={t(
                  "TP2/TP4 下分片存储 QSA 稀疏索引，可释放显存大幅扩容 KV（分片 FP16 无损推荐）。",
                  "Shard QSA sparse index across TP2/TP4 GPUs to free VRAM for larger KV capacity.",
                )}
              >
                <select
                  value={p.qsa_index || "replicated-fp16"}
                  onChange={(e) =>
                    set(
                      "qsa_index",
                      e.target.value as "replicated-fp16" | "sharded-fp16" | "sharded-int8",
                    )
                  }
                >
                  <option value="replicated-fp16">{t("默认复制 FP16", "Replicated FP16 (Default)")}</option>
                  <option value="sharded-fp16">{t("分片 FP16（推荐 · 无损扩 KV）", "Sharded FP16 (Lossless +KV)")}</option>
                  <option value="sharded-int8">{t("分片 INT8（最大 KV 容量）", "Sharded INT8 (Max KV)")}</option>
                </select>
              </Field>
            )}
            {caps?.supports_mmproj && ((caps.detected_mmproj_files?.length || 0) > 0 || p.mmproj_path) && (
              <Field
                label={t("GGUF 视觉投影器 (--mmproj)", "GGUF Vision Projector (--mmproj)")}
                hint={t(
                  "为 GGUF 模型挂载 mmproj-*.gguf 以启用多模态图片输入。",
                  "Attach a companion mmproj-*.gguf projector to enable multimodal image input.",
                )}
              >
                <select
                  value={p.mmproj_path || ""}
                  onChange={(e) => set("mmproj_path", e.target.value || null)}
                >
                  <option value="">{t("不挂载（仅文本）", "None (Text only)")}</option>
                  {p.mmproj_path && !(caps.detected_mmproj_files || []).includes(p.mmproj_path) && (
                    <option value={p.mmproj_path}>{p.mmproj_path.split("/").pop()}</option>
                  )}
                  {(caps.detected_mmproj_files || []).map((file) => (
                    <option key={file} value={file}>
                      {file.split("/").pop()}
                    </option>
                  ))}
                </select>
              </Field>
            )}
          </div>
        )}
        <Field
          label={t(
            "推测解码配置（JSON）",
            "Speculative decoding (JSON)",
          )}
          hint={t(
            "可用选项取决于模型和运行环境。开启后可测试能效。",
            "Available options depend on the model and runtime. Measure efficiency with speculation enabled.",
          )}
        >
          <Textarea
            value={spec}
            onChange={(e) => setSpec(e.target.value)}
            rows={5}
            className="oc-code"
          />
        </Field>
        <Field
          label={t(
            "附加启动参数（JSON 数组）",
            "Extra launch arguments (JSON array)",
          )}
        >
          <Textarea
            value={extras}
            onChange={(e) => setExtras(e.target.value)}
            rows={4}
            className="oc-code"
          />
        </Field>
        <Field
          label={t(
            "启动硬件设置（JSON）",
            "Launch hardware settings (JSON)",
          )}
          hint={t(
            "先配置 GPU 控制助手，再设置 power_limit_w、graphics_clock_mhz 或 reset_clocks。",
            "Configure the GPU helper before setting power_limit_w, graphics_clock_mhz or reset_clocks.",
          )}
        >
          <Textarea
            value={hardware}
            onChange={(e) => setHardware(e.target.value)}
            rows={3}
          />
        </Field>
        {!!savedProfiles?.length && onChooseProfile && <Field label={t("已保存方案", "Saved configurations")}>
          <select value={initial.id || ""} onChange={event => {
            const selected = savedProfiles.find(profile => profile.id === event.target.value);
            if (selected) onChooseProfile(selected);
          }}>{savedProfiles.map(profile => <option key={profile.id} value={profile.id}>{profile.name}</option>)}</select>
        </Field>}
      </AdvancedSettings>
      {vramModal}
    </Modal>
  );
}

function localModelFamily(m: Model): string {
  const n = m.name || "";
  const match = n.match(
    /^(Qwen4|Muse-Glimmer|Mistral-?5|NemoChonk|Qwen3\.8|Qwen3\.6|Qwen3\.5|Qwen3-Coder|Qwen3|Gemma-?4|GLM-?[\d.]+|Inkling-?2|DeepSeek)/i,
  );
  if (match) {
    return match[1]
      .replace(/^Gemma-?4$/i, "Gemma4")
      .replace(/^(?:Mistral-?5|NemoChonk)$/i, "Mistral 5")
      .replace(/^Muse-Glimmer$/i, "Muse-Glimmer");
  }
  return (m.model_type || "MODEL").replace(/_moe$/i, "").toUpperCase();
}

function localModelQuant(m: Model): string {
  const nameMatch = (m.name || "").match(/(?:[-_·\s])(NVFP4|MXFP4|AWQ|GPTQ|FP8|FP16|BF16|W8A16|W4A16|INT8|INT4)(?:[-_\s]|$)/i);
  if (nameMatch) return nameMatch[1].toUpperCase();
  const q = String(m.quantization || "").toUpperCase();
  if (q === "BFLOAT16") return "BF16";
  if (q === "FLOAT16") return "FP16";
  return q || "FP16";
}

export function ModelsPage() {
  const t = useText();
  const { runWithVramCheck, vramModal } = useVramGuardedLaunch();
  const { data: models, error } = useQuery<{ items: Model[] }>(
    "/api/models/list",
    15000,
  );
  const { data: profiles } = useQuery<{ items: Profile[]; recommended_updates?: Record<string, Partial<Profile>> }>("/api/profiles");
  const { data: runtimes } = useQuery<{ items: Runtime[] }>("/api/runtimes");
  const { data: gpus } = useQuery<{ gpus: GPU[] }>("/api/gpu");
  const { data: engine } = useQuery<Engine>("/api/inference/status", 3000);
  const { data: settings } = useQuery<Settings>("/api/settings");
  const { data: packCache, refresh: refreshPackCache } = useQuery<{
    cache_dir: string;
    total_bytes: number;
    items: {
      id: string;
      path: string;
      rank_files: number;
      bytes: number;
      model_path?: string | null;
      architecture?: string | null;
      tp?: number;
      accelerator?: string | null;
      in_use?: boolean;
      modified_at?: number;
    }[];
  }>("/api/cache/packs", 15000);
  const [importOpen, setImportOpen] = useState(false),
    [path, setPath] = useState(""),
    [editor, setEditor] = useState<{ profile: Profile; modelId?: string } | null>(null),
    [command, setCommand] = useState(""),
    [deleteTarget, setDeleteTarget] = useState<DeleteModelTarget | null>(null),
    [launchCtx, setLaunchCtx] = useState<Record<string, number>>({}),
    [downloadedQuery, setDownloadedQuery] = useBrowserState("onecat:models-downloaded-search", "");
  const [tab, setTab] = useBrowserState("onecat:models-tab", "supported");
  const allDownloaded = models?.items || [];
  const localOnlyModels = allDownloaded.filter((m) => !m.catalog_id || m.role === "draft");
  const filteredLocalModels = localOnlyModels
    .filter((m) =>
      !downloadedQuery.trim() ||
      [m.name, m.path, localModelFamily(m), localModelQuant(m), m.role || ""]
        .join(" ")
        .toLowerCase()
        .includes(downloadedQuery.trim().toLowerCase()),
    )
    .sort((a, b) => {
      const aRun = engine?.state === "ready" && engine?.profile?.model_path === a.path ? 1 : 0;
      const bRun = engine?.state === "ready" && engine?.profile?.model_path === b.path ? 1 : 0;
      if (bRun !== aRun) return bRun - aRun;
      const aDraft = a.role === "draft" ? 1 : 0;
      const bDraft = b.role === "draft" ? 1 : 0;
      if (aDraft !== bDraft) return aDraft - bDraft;
      return (b.bytes || 0) - (a.bytes || 0);
    });
  const primaryDownloaded = allDownloaded.filter((m) => m.role !== "draft");
  const draftDownloadedCount = allDownloaded.length - primaryDownloaded.length;
  const totalDownloadedBytes = allDownloaded.reduce((acc, m) => acc + (m.bytes || 0), 0);
  const liveEngines = engine?.instances?.length ? engine.instances : engine ? [engine] : [];
  const runningDownloadedCount = primaryDownloaded.filter((m) =>
    liveEngines.some((inst) => inst.state === "ready" && inst.profile?.model_path === m.path),
  ).length;
  return (
    <Page
      title={t("模型库", "Model library")}
      action={
        <Button variant="outline" onClick={() => setImportOpen(true)}>
          <FolderInput />
          {t("导入本地模型", "Import local model")}
        </Button>
      }
    >
      <ErrorNotice error={error} />
      <Tabs value={tab} onValueChange={setTab}>
        <TabsList>
          <TabsTrigger value="supported">
            {t("全部模型", "All models")}
          </TabsTrigger>
          <TabsTrigger value="local">
            {t("已下载", "Downloaded")}
            {primaryDownloaded.length > 0 && <span className="oc-tab-count">{primaryDownloaded.length}</span>}
          </TabsTrigger>
          <TabsTrigger value="profiles">
            {t("启动预设", "Launch profiles")}
          </TabsTrigger>
        </TabsList>
        <TabsContent value="supported">
          <SupportedModels onConfigure={(profile, modelId) => setEditor({ profile, modelId })} />
        </TabsContent>
        <TabsContent value="local">
          <div className="oc-downloaded-header">
            <div>
              <h2>{t("已下载 · 随时启动", "Downloaded · Ready to launch")}</h2>
              <p className="oc-muted">
                {allDownloaded.length > 0
                  ? t(
                      `共 ${primaryDownloaded.length} 个本地就绪模型${draftDownloadedCount > 0 ? `（另含 ${draftDownloadedCount} 个加速草稿）` : ""}${runningDownloadedCount ? ` · ${runningDownloadedCount} 个运行中` : ""}${totalDownloadedBytes > 0 ? ` · 原始权重 ${bytes(totalDownloadedBytes)}` : ""}${packCache?.total_bytes ? ` · 预打包缓存 ${bytes(packCache.total_bytes)}` : ""}`,
                      `${primaryDownloaded.length} models ready${draftDownloadedCount > 0 ? ` (+${draftDownloadedCount} draft)` : ""}${runningDownloadedCount ? ` · ${runningDownloadedCount} running` : ""}${totalDownloadedBytes > 0 ? ` · ${bytes(totalDownloadedBytes)} weights` : ""}${packCache?.total_bytes ? ` · ${bytes(packCache.total_bytes)} pack cache` : ""}`,
                    )
                  : t(
                      "从「全部模型」下载，或点击右上角导入本地权重目录。",
                      "Download from All models or import a local checkpoint directory.",
                    )}
              </p>
            </div>
            {allDownloaded.length > 0 && (
              <div className="oc-downloaded-search">
                <Search size={16} />
                <Input
                  value={downloadedQuery}
                  onChange={(e) => setDownloadedQuery(e.target.value)}
                  placeholder={t("筛选已下载模型或量化…", "Filter downloaded models…")}
                />
              </div>
            )}
          </div>
          <SupportedModels
            onConfigure={(profile, modelId) => setEditor({ profile, modelId })}
            downloadedOnly
            hasLocalModels={localOnlyModels.length > 0}
            externalQuery={downloadedQuery}
          />
          {!allDownloaded.length ? (
            <Empty
              title={t("添加第一个模型", "Add your first model")}
              description={t(
                "切换到「全部模型」从 ModelScope 下载，或导入服务器上的本地模型目录。",
                "Switch to All models to download from ModelScope, or import a local directory.",
              )}
            />
          ) : (
            <div className="oc-model-grid oc-support-grid">
              {filteredLocalModels.map((m) => {
                const liveList = engine?.instances?.length ? engine.instances : engine ? [engine] : [];
                const matchedInst = liveList.find((inst) => inst.profile?.model_path === m.path);
                const isRunning = matchedInst?.state === "ready";
                const isStarting = matchedInst?.state === "loading";
                const hasValidatedRuntime = !!runtimes?.items.some((r) => r.validated);
                const familyTag = localModelFamily(m);
                const quantTag = localModelQuant(m);
                return (
                <article
                  className={`oc-model-card oc-support-card oc-downloaded-card${isRunning ? " is-running" : ""}${m.role === "draft" ? " is-draft" : ""}`}
                  key={m.id}
                >
                  <div className="oc-row">
                    <div className="oc-card-kicker-group">
                      <span className="oc-kicker">{familyTag}</span>
                      <span className="oc-quant-badge">{quantTag}</span>
                    </div>
                    {isRunning ? (
                      <span className="oc-library-status" data-state="running">
                        <span className="oc-live-pulse" aria-hidden="true" />
                        {t("运行中", "Running")}
                      </span>
                    ) : isStarting ? (
                      <span className="oc-library-status" data-state="starting">
                        {t("启动中", "Starting")}
                      </span>
                    ) : m.role === "draft" ? (
                      <span className="oc-library-status" data-state="available">
                        {t("配套草稿", "Draft")}
                      </span>
                    ) : (
                      <span className="oc-library-status" data-state="downloaded">
                        <Check size={14} />
                        {t("已就绪", "Ready")}
                      </span>
                    )}
                  </div>
                  <h2>{modelLabel(m.name)}</h2>
                  <p className="oc-muted oc-path" title={m.path}>{m.path}</p>
                  <div className="oc-support-features">
                    {m.role === "draft" && <span>{bytes(m.bytes)}</span>}
                    {m.role !== "draft" && (m.max_context || 0) >= 524288 && (
                      <span>{formatContextLen(m.max_context)} {t("上下文", "Context")}</span>
                    )}
                    <span>
                      {m.role === "draft"
                        ? t("DFlash2 草稿加速权重", "DFlash2 draft weights")
                        : m.verified
                          ? t("官方已验证", "Verified")
                          : m.local_verified
                            ? t("本机已验证", "Validated locally")
                            : t("本地导入", "Local import")}
                    </span>
                  </div>
                  <div className="oc-support-footer">
                    <div className="oc-support-footer-meta">
                      <span className="oc-muted oc-support-size">
                        {m.role === "draft"
                          ? t("在主模型预设中自动启用", "Auto-enabled in main profile")
                          : bytes(m.bytes)}
                      </span>
                      <div className="oc-support-footer-secondary">
                        <Button
                          variant="ghost"
                          className="oc-support-delete-btn"
                          disabled={isRunning || isStarting}
                          title={
                            isRunning || isStarting
                              ? t("请先停止运行中的模型后再删除", "Stop the running model before deleting")
                              : m.can_delete_files
                                ? t("删除模型并释放磁盘空间", "Delete model and free disk space")
                                : t("从模型库移除条目", "Remove entry from library")
                          }
                          onClick={() =>
                            setDeleteTarget({
                              id: m.id,
                              name: modelLabel(m.name),
                              path: m.path,
                              bytes: m.bytes,
                              canDeleteFiles: Boolean(m.can_delete_files),
                            })
                          }
                        >
                          <Trash2 size={14} />
                          {m.can_delete_files ? t("删除", "Delete") : t("移除", "Remove")}
                        </Button>
                        {m.role !== "draft" && (
                          <Action
                            variant="ghost"
                            disabled={!m.catalog_id && !runtimes?.items.length}
                            run={async () => {
                              const saved = profiles?.items || [];
                              const existing =
                                (m.default_profile_id
                                  ? saved.find((p) => p.id === m.default_profile_id)
                                  : undefined) ||
                                saved.find((p) => p.model_path === m.path);
                              if (existing) {
                                setEditor({ profile: { ...existing }, modelId: m.id });
                                return;
                              }
                              if (m.catalog_id) {
                                const defaults = await modelDefaults(m.catalog_id, m.id);
                                if (!defaults.profile) throw Error(defaults.reasons.join(" · "));
                                setEditor({ profile: defaults.profile, modelId: m.id });
                              } else {
                                const rt = runtimes!.items[0];
                                const rtIsV2 =
                                  rt.kind === "native_v2" ||
                                  rt.capabilities?.runtime_kind === "native_v2" ||
                                  rt.capabilities?.runtime_kind === "1catrt";
                                setEditor({ profile: newProfile(m, rt.id, rtIsV2), modelId: m.id });
                              }
                            }}
                          >
                            <Settings2 size={14} />
                            {t("自定义预设", "Configure")}
                          </Action>
                        )}
                      </div>
                    </div>
                    {m.role !== "draft" && (
                      <div className="oc-support-footer-cta">
                        {!isRunning && !isStarting && (m.max_context || 0) >= 524288 && (
                          <div className="oc-launch-ctx" role="group" aria-label={t("启动上下文长度", "Launch context length")}>
                            <span className="oc-muted">{t("启动上下文", "Context")}</span>
                            <div className="oc-ctx-pills">
                              {[262144, 524288, ...((m.max_context || 0) >= 1048576 ? [1048576] : [])].map((ctx) => {
                                const chosen = launchCtx[m.id] ?? 262144;
                                return (
                                  <button
                                    key={ctx}
                                    type="button"
                                    className="oc-ctx-pill"
                                    aria-pressed={chosen === ctx}
                                    onClick={() => setLaunchCtx((prev) => ({ ...prev, [m.id]: ctx }))}
                                  >
                                    {formatContextLen(ctx)}
                                  </button>
                                );
                              })}
                            </div>
                          </div>
                        )}
                        {isRunning ? (
                          <Button asChild>
                            <Link to="/chat">{t("开始聊天", "Chat now")}</Link>
                          </Button>
                        ) : isStarting ? (
                          <Button asChild variant="outline">
                            <Link to="/service">{t("查看启动进度", "View startup")}</Link>
                          </Button>
                        ) : (
                          <Action
                            disabled={!hasValidatedRuntime || !!engine?.maintenance}
                            run={() => {
                              const selectedCtx = launchCtx[m.id];
                              return runWithVramCheck(() =>
                                mutation("/api/profiles/quick-launch", {
                                  model_id: m.id,
                                  ...(selectedCtx ? { max_model_len: selectedCtx } : {}),
                                  start: true,
                                }),
                              );
                            }}
                            success={t("正在按本机硬件自动配置并启动模型", "Auto-configuring and starting model")}
                          >
                            <Play />
                            {launchCtx[m.id] && launchCtx[m.id] !== 262144
                              ? t(`以 ${formatContextLen(launchCtx[m.id])} 上下文启动`, `Launch (${formatContextLen(launchCtx[m.id])} ctx)`)
                              : t("一键自动启动", "Auto-launch")}
                          </Action>
                        )}
                      </div>
                    )}
                  </div>
                </article>
                );
              })}
            </div>
          )}
          {packCache && (packCache.items.length > 0 || allDownloaded.length > 0) && (
            <div className="oc-panel oc-spaced" id="models-pack-cache">
              <div className="oc-list-row" style={{ alignItems: "flex-start" }}>
                <div>
                  <h2 style={{ display: "flex", alignItems: "center", gap: 8 }}>
                    <HardDrive size={17} />
                    {t("1CatRT 本地预打包缓存 (.1cw)", "1CatRT Local Pre-Pack Cache (.1cw)")}
                  </h2>
                  <p className="oc-muted">
                    {t(
                      "首次加载原始模型时自动生成按拓扑分片的 .1cw 缓存，二次启动直接秒级就绪；保留原始权重以便随时切换卡数或加速方式，删除模型时会自动联动清理关联缓存。",
                      "Auto-packed .1cw shards enable instant restarts while raw weights stay intact for switching TP or accelerators. Deleting a downloaded model automatically cleans up its cached packs.",
                    )}
                  </p>
                </div>
                <div className="oc-actions">
                  <Action
                    variant="outline"
                    disabled={!packCache.items.some((item) => !item.in_use)}
                    run={async () => {
                      const res = await mutation<{ freed_bytes?: number; skipped_in_use?: number }>(
                        "/api/cache/packs",
                        undefined,
                        "DELETE",
                      );
                      const skipped = res?.skipped_in_use || 0;
                      toast.success(
                        skipped > 0
                          ? t(
                              `已清理闲置 .1cw 缓存（释放 ${bytes(res?.freed_bytes || 0)}，已保留 ${skipped} 个运行中缓存）`,
                              `Cleared idle .1cw packs (${bytes(res?.freed_bytes || 0)} freed; kept ${skipped} active pack(s))`,
                            )
                          : t(
                              `已清空 .1cw 预打包缓存（释放 ${bytes(res?.freed_bytes || 0)}）`,
                              `Cleared .1cw pack cache (${bytes(res?.freed_bytes || 0)} freed)`,
                            ),
                      );
                      refreshPackCache();
                    }}
                  >
                    <Trash2 size={14} />
                    {t("清空闲置缓存", "Clear idle packs")}
                  </Action>
                </div>
              </div>
              <div className="oc-spaced">
                <div className="oc-list-row">
                  <div>
                    <strong>
                      {packCache.items.length > 0
                        ? t(
                            `${packCache.items.length} 个已缓存模型包 · 共 ${bytes(packCache.total_bytes)}`,
                            `${packCache.items.length} cached pack(s) · ${bytes(packCache.total_bytes)} total`,
                          )
                        : t("暂无已缓存的 .1cw 模型包", "No cached .1cw packs yet")}
                    </strong>
                    <p className="oc-muted">
                      <code>{packCache.cache_dir}</code>
                    </p>
                  </div>
                </div>
                {packCache.items.map((item) => {
                  const matchedModel = item.model_path
                    ? allDownloaded.find((m) => m.path === item.model_path)
                    : undefined;
                  const folderName = item.model_path ? item.model_path.split("/").pop() || item.id : item.id;
                  const displayName = matchedModel
                    ? modelLabel(matchedModel.name)
                    : modelLabel(folderName.replace(/--[0-9a-f]{8,}$/i, "").replace(/--/g, "/"));
                  return (
                    <div className="oc-list-row" key={item.id}>
                      <div>
                        <strong style={{ display: "inline-flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                          {displayName}
                          {item.in_use && (
                            <span className="oc-status-good" style={{ fontSize: 12, fontWeight: 550 }}>
                              {t("使用中", "In use")}
                            </span>
                          )}
                        </strong>
                        <p className="oc-muted">
                          TP{item.tp || item.rank_files || 1}
                          {item.accelerator ? ` · ${item.accelerator}` : ""}
                          {item.architecture ? ` · ${item.architecture}` : ""}
                          {` · ${bytes(item.bytes)} · `}
                          <code>{item.id.slice(0, 12)}</code>
                        </p>
                      </div>
                      <Action
                        variant="ghost"
                        disabled={!!item.in_use}
                        title={
                          item.in_use
                            ? t("运行中的模型正在使用此缓存，请先停止模型后再移除", "In use by a running model; stop the model first")
                            : t("移除此预打包缓存（不影响原始模型权重）", "Remove this pack cache (keeps raw model weights)")
                        }
                        run={async () => {
                          await mutation(
                            `/api/cache/packs?pack_id=${encodeURIComponent(item.id)}`,
                            undefined,
                            "DELETE",
                          );
                          toast.success(
                            t(
                              `已移除缓存（释放 ${bytes(item.bytes)}）`,
                              `Removed pack cache (${bytes(item.bytes)} freed)`,
                            ),
                          );
                          refreshPackCache();
                        }}
                      >
                        <Trash2 size={14} />
                        {t("移除", "Remove")}
                      </Action>
                    </div>
                  );
                })}
              </div>
            </div>
          )}
          {!runtimes?.items.length && (
            <p className="oc-muted oc-spaced">
              <Link to="/setup">
                {t(
                  "先准备运行环境，再创建启动预设。",
                  "Prepare a runtime before creating a launch profile.",
                )}
              </Link>
            </p>
          )}
        </TabsContent>
        <TabsContent value="profiles">
          <Button
            className="oc-spaced"
            onClick={async () => {
              const model = models?.items.find(m => m.role !== "draft");
              if (model?.catalog_id) {
                try {
                  const defaults = await modelDefaults(model.catalog_id, model.id);
                  if (defaults.profile) { setEditor({ profile: { ...defaults.profile, id: undefined, name: modelLabel(model.name) } }); return; }
                } catch { /* Local/custom profiles remain available if a catalog recipe is unavailable. */ }
              }
              setEditor({ profile: newProfile(model || { id: "", name: t("新建预设", "New profile"), path: "", source: "local", bytes: 0, quantization: "" }, runtimes?.items[0]?.id || "") });
            }}
          >
            <Plus />
            {t("新建预设", "New profile")}
          </Button>
          {!profiles?.items.length ? (
            <Empty
              title={t("还没有启动预设", "No launch profiles yet")}
              description={t(
                "从本地模型创建预设，或者在安装引导中接管已有服务。",
                "Create a profile from a local model, or adopt an existing service in Setup.",
              )}
            />
          ) : (
            profiles.items.map((p) => {
              const matchedModel = models?.items.find((m) => m.path === p.model_path);
              return (
              <article className="oc-panel" key={p.id}>
                <div className="oc-row">
                  <div>
                    <h2>{p.name || modelLabel(p)}</h2>
                    <p className="oc-muted">
                      {p.served_model_name} ·{" "}
                      {gpuSelectionLabel(p.gpu_uuids, gpus?.gpus, p.tensor_parallel_size)} ·{" "}
                      {formatContextLen(p.max_model_len)} ·{" "}
                      {accelerationLabel(p) || t("基础推理", "Target only")}
                      {p.ple_offload && p.ple_offload !== "auto"
                        ? ` · PLE ${p.ple_offload === "disk" ? t("硬盘", "Disk") : t("内存", "RAM")}`
                        : ""}
                      {p.auto_profile ? ` · ${t("自动调优", "Auto-tuned")}` : ""}
                      {p.tool_calling ? ` · ${t("工具调用", "Tools")}` : ""}
                      {p.vision_enabled ? ` · ${t("多模态", "Vision")}` : ""}
                    </p>
                    {settings?.autostart_profile === p.id && (
                      <p className="oc-status-good">{t("已选为开机加载预设", "Selected for boot loading")}</p>
                    )}
                  </div>
                  {(() => {
                    const liveList = engine?.instances?.length ? engine.instances : engine ? [engine] : [];
                    const matched = liveList.find((inst) => inst.profile_id === p.id);
                    const activeState = matched?.state || "";
                    return (
                      <span className={matched ? "oc-status-good" : "oc-muted"}>
                        {matched ? jobLabel(activeState, t) : t("未运行", "Stopped")}
                      </span>
                    );
                  })()}
                </div>
                {(() => {
                  const liveList = engine?.instances?.length ? engine.instances : engine ? [engine] : [];
                  const matched = liveList.find((inst) => inst.profile_id === p.id);
                  return (
                    profileHasPendingChanges(p, matched) && (
                      <p className="oc-profile-change">
                        {t("重启模型后应用已保存的设置。", "Restart the model to apply the saved settings.")}
                      </p>
                    )
                  );
                })()}
                <div className="oc-actions oc-spaced">
                  <Action
                    disabled={!!engine?.maintenance}
                    run={() =>
                      runWithVramCheck(
                        () => mutation("/api/inference/load", { profile_id: p.id }),
                        { gpuUuids: p.gpu_uuids },
                      )
                    }
                    success={t("已提交启动任务", "Launch task created")}
                  >
                    <Play />
                    {(engine?.instances?.length ? engine.instances : engine ? [engine] : []).some((inst) => inst.profile_id === p.id && !["stopped", "failed"].includes(inst.state || "stopped"))
                      ? t("重新应用预设", "Apply profile")
                      : t("启动模型", "Start model")}
                  </Action>
                  {p.id && profiles.recommended_updates?.[p.id] && (
                    <Action variant="outline" run={() => mutation(`/api/profiles/${p.id}/recommended`, {})}>
                      {t("一键更新到推荐配置", "Update to recommended settings")}
                    </Action>
                  )}
                  <Button variant="outline" onClick={() => setEditor({ profile: { ...p }, modelId: matchedModel?.id })}>
                    <Settings2 />
                    {t("配置", "Configure")}
                  </Button>
                  <Action
                    variant="outline"
                    disabled={!settings}
                    run={() => mutation("/api/settings", {
                      autostart_profile: settings?.autostart_profile === p.id ? null : p.id,
                    }, "PUT")}
                    success={t("开机加载预设已更新", "Boot loading profile updated")}
                  >
                    <Power />
                    {settings?.autostart_profile === p.id
                      ? t("取消开机加载", "Disable boot loading")
                      : t("开机自动加载", "Load on boot")}
                  </Action>
                  <Popover.Root><Popover.Trigger asChild><Button variant="ghost" aria-label={t("更多预设操作", "More profile actions")}><MoreHorizontal />{t("更多", "More")}</Button></Popover.Trigger><Popover.Portal><Popover.Content className="oc-profile-more" sideOffset={8} align="start">
                  <Button
                    variant="ghost"
                    onClick={() =>
                      setEditor({ profile: { ...p, id: undefined, name: p.name + " copy" } })
                    }
                  >
                    <Copy />
                    {t("复制", "Duplicate")}
                  </Button>
                  <Button
                    variant="ghost"
                    onClick={() => saveFile(p.name + ".json", p)}
                  >
                    <FileDown />
                    {t("导出", "Export")}
                  </Button>
                  <Action
                    variant="ghost"
                    run={async () =>
                      setCommand(
                        (
                          await api<{ command: string }>(
                            "/api/profiles/" + p.id + "/command",
                          )
                        ).command,
                      )
                    }
                  >
                    {t("查看命令", "Show command")}
                  </Action>
                  <Action
                    variant="ghost"
                    disabled={
                      (engine?.instances?.length ? engine.instances : engine ? [engine] : []).some(
                        (inst) =>
                          inst.profile_id === p.id &&
                          !["stopped", "failed"].includes(inst.state || "stopped"),
                      )
                    }
                    run={() =>
                      mutation("/api/profiles/" + p.id, undefined, "DELETE")
                    }
                  >
                    <Trash2 />
                    {t("删除预设", "Delete profile")}
                  </Action>
                  </Popover.Content></Popover.Portal></Popover.Root>
                </div>
              </article>
              );
            })
          )}
          <Field label={t("导入预设 JSON", "Import profile JSON")}>
            <Input
              type="file"
              accept=".json"
              onChange={async (e) => {
                const file = e.target.files?.[0];
                e.target.value = "";
                if (file) {
                  try {
                    const parsed = JSON.parse(await file.text());
                    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
                      throw new Error("invalid");
                    }
                    const base: Partial<Profile> = {
                      name: "",
                      model_path: "",
                      runtime_id: "",
                      served_model_name: "",
                      dtype: "half",
                      tensor_parallel_size: 1,
                      gpu_uuids: [],
                      kv_cache_dtype: "auto",
                      attention_backend: "auto",
                      max_model_len: 32768,
                      max_num_batched_tokens: 4096,
                      max_num_seqs: 4,
                      gpu_memory_utilization: 0.85,
                      enable_prefix_caching: true,
                      enforce_eager: false,
                      extra_args: [],
                    };
                    setEditor({
                      profile: {
                        ...base,
                        ...parsed,
                        gpu_uuids: Array.isArray(parsed.gpu_uuids) ? parsed.gpu_uuids : [],
                        extra_args: Array.isArray(parsed.extra_args) ? parsed.extra_args : [],
                        id: undefined,
                      },
                    });
                  } catch {
                    setCommand(
                      t("文件不是有效的预设 JSON 对象。", "Invalid profile JSON object."),
                    );
                  }
                }
              }}
            />
          </Field>
        </TabsContent>

      </Tabs>
      <Modal
        open={importOpen}
        onOpenChange={setImportOpen}
        title={t("导入本地模型", "Import local model")}
      >
        <Field
          label={t("服务器上的模型路径", "Model path on the server")}
          hint={t(
            "支持 HuggingFace Safetensors 目录、1Cat V2 .1cw 权重包目录，或单个 .gguf 文件路径。",
            "Supports HuggingFace Safetensors directories, 1Cat V2 .1cw pack directories, or standalone .gguf files.",
          )}
        >
          <Input
            value={path}
            onChange={(e) => setPath(e.target.value)}
            placeholder="/path/to/model (HF / .1cw / model.gguf)"
          />
        </Field>
        <Action
          disabled={!path}
          run={async () => {
            await mutation("/api/models/import", { path });
            setImportOpen(false);
            setPath("");
            setTab("local");
            refreshData();
          }}
          success={t("模型已导入", "Model imported")}
        >
          <FolderInput />
          {t("导入", "Import")}
        </Action>
      </Modal>
      {editor && (
        <ProfileEditor key={editor.profile.id || editor.modelId || editor.profile.model_path || "new"}
          initial={editor.profile}
          modelId={editor.modelId}
          onClose={() => {
            setEditor(null);
            refreshData();
          }}
        />
      )}
      <Modal
        open={!!command}
        onOpenChange={(open) => {
          if (!open) setCommand("");
        }}
        title={t("启动命令", "Launch command")}
      >
        <pre className="oc-log">{command}</pre>
        <Button variant="outline" onClick={() => copyText(command)}>
          <Copy />
          {t("复制", "Copy")}
        </Button>
      </Modal>
      <DeleteModelModal
        target={deleteTarget}
        onClose={() => {
          setDeleteTarget(null);
          refreshData();
        }}
      />
      {vramModal}
    </Page>
  );
}
