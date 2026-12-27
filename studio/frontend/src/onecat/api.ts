// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useCallback, useEffect, useRef, useSyncExternalStore } from "react";
import { readFastApiError } from "@/onecat/http-error";

export class ApiError extends Error {
  readonly status: number;
  constructor(message: string, status: number) { super(message); this.status = status; }
}

function isDocumentHidden() {
  return typeof document !== "undefined" && document.hidden;
}

function textSignature(text: string): string {
  let h1 = 0x811c9dc5;
  let h2 = 0x9e3779b1;
  for (let i = 0; i < text.length; i++) {
    const c = text.charCodeAt(i);
    h1 = Math.imul(h1 ^ c, 0x01000193);
    h2 = Math.imul(h2 ^ c, 0x85ebca6b);
  }
  return `${text.length}:${h1 >>> 0}:${h2 >>> 0}`;
}

let completedPollReads = 0;
function trimResourceTimings() {
  completedPollReads += 1;
  if (completedPollReads < 50) return;
  completedPollReads = 0;
  try {
    if (
      typeof performance !== "undefined" &&
      typeof performance.getEntriesByType === "function" &&
      typeof performance.clearResourceTimings === "function" &&
      performance.getEntriesByType("resource").length >= 200
    ) {
      performance.clearResourceTimings();
    }
  } catch {
    /* ignore restricted performance APIs */
  }
}

async function apiText(path: string, init: RequestInit = {}): Promise<string> {
  const response = await fetch(path, {
    credentials: "same-origin",
    ...init,
    headers: {
      ...(init.body && !(init.body instanceof FormData)
        ? { "Content-Type": "application/json" }
        : {}),
      ...init.headers,
    },
  });
  if (!response.ok) {
    if (response.status === 401 && !path.startsWith("/api/auth/"))
      window.dispatchEvent(new Event("onecat:auth-expired"));
    const message = await readFastApiError(response);
    if (
      response.status >= 400 &&
      !path.startsWith("/api/auth/") &&
      !path.startsWith("/api/diagnostics/")
    ) {
      window.dispatchEvent(
        new CustomEvent("onecat:diag-api-error", {
          detail: { path, method: init.method || "GET", status: response.status, message },
        }),
      );
    }
    throw new ApiError(message, response.status);
  }
  return response.text();
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const text = await apiText(path, init);
  return JSON.parse(text) as T;
}
export function mutation<T>(path: string, body?: unknown, method = "POST") {
  return api<T>(path, {
    method,
    ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
  });
}
export function refreshData() {
  window.dispatchEvent(new Event("onecat:refresh"));
}
// Live polling has a deadline; slow catalog reads, uploads and user mutations
// keep their own lifetimes and are never resent after an uncertain result.
async function readQueryText(path: string, signal: AbortSignal): Promise<string> {
  const request = new AbortController();
  const cancel = () => request.abort(signal.reason);
  if (signal.aborted) cancel();
  else signal.addEventListener("abort", cancel, { once: true });
  const timer = setTimeout(() => request.abort(new Error("连接超时，请重试 / Connection timed out. Try again.")), 15000);
  try { return await apiText(path, { signal: request.signal }); }
  finally {
    clearTimeout(timer);
    signal.removeEventListener("abort", cancel);
    trimResourceTimings();
  }
}

let engineSnapshot: { data?: Engine; error: string } = { error: "" };
let engineSignature = "";
const engineListeners = new Set<() => void>();
let engineTimer: ReturnType<typeof setTimeout> | undefined;
let engineRequest: AbortController | undefined;
function scheduleEngine() {
  clearTimeout(engineTimer);
  engineTimer = undefined;
  if (!engineListeners.size || isDocumentHidden()) return;
  engineTimer = setTimeout(
    readEngine,
    engineSnapshot.data?.state === "loading" || engineSnapshot.data?.loading_instance ? 1000 : 3000,
  );
}
function readEngine() {
  clearTimeout(engineTimer);
  engineTimer = undefined;
  engineRequest?.abort();
  const controller = new AbortController();
  engineRequest = controller;
  void readQueryText("/api/inference/status", controller.signal)
    .then((text) => {
      if (controller.signal.aborted) return;
      const sig = textSignature(text);
      if (sig !== engineSignature || engineSnapshot.error !== "" || engineSnapshot.data === undefined) {
        engineSignature = sig;
        engineSnapshot = { data: JSON.parse(text) as Engine, error: "" };
        engineListeners.forEach((listener) => listener());
      }
    })
    .catch((error) => {
      if (controller.signal.aborted) return;
      const msg = String((error as Error).message);
      if (engineSnapshot.error !== msg) {
        engineSnapshot = { ...engineSnapshot, error: msg };
        engineListeners.forEach((listener) => listener());
      }
    })
    .finally(() => {
      if (controller.signal.aborted || engineRequest !== controller) return;
      scheduleEngine();
    });
}
function onEngineVisibilityChange() {
  if (isDocumentHidden()) {
    clearTimeout(engineTimer);
    engineTimer = undefined;
  } else if (engineListeners.size) {
    readEngine();
  }
}
function onEngineResume() {
  if (!isDocumentHidden() && engineListeners.size) readEngine();
}
function subscribeEngine(listener: () => void) {
  engineListeners.add(listener);
  if (engineListeners.size === 1) {
    window.addEventListener("focus", onEngineResume);
    window.addEventListener("online", onEngineResume);
    window.addEventListener("onecat:refresh", readEngine);
    document.addEventListener("visibilitychange", onEngineVisibilityChange);
    readEngine();
  }
  return () => {
    engineListeners.delete(listener);
    if (!engineListeners.size) {
      clearTimeout(engineTimer);
      engineTimer = undefined;
      engineRequest?.abort();
      engineRequest = undefined;
      window.removeEventListener("focus", onEngineResume);
      window.removeEventListener("online", onEngineResume);
      window.removeEventListener("onecat:refresh", readEngine);
      document.removeEventListener("visibilitychange", onEngineVisibilityChange);
    }
  };
}

type QuerySnapshot = { data?: unknown; error: string };
type CacheEntry = { data: unknown; signature: string; snapshot: QuerySnapshot };
const MAX_QUERY_CACHE = 48;
const queryCache = new Map<string, CacheEntry>();
function setQueryCache(path: string, data: unknown, signature: string, snapshot: QuerySnapshot) {
  if (queryCache.has(path)) queryCache.delete(path);
  queryCache.set(path, { data, signature, snapshot });
  while (queryCache.size > MAX_QUERY_CACHE) {
    const oldest = queryCache.keys().next().value;
    if (oldest === undefined) break;
    queryCache.delete(oldest);
  }
}

type QuerySubscriber = {
  listener: () => void;
  interval: number;
  refreshOnGlobal: boolean;
};
type SharedQuery = {
  path: string;
  snapshot: QuerySnapshot;
  signature: string;
  subscribers: Set<QuerySubscriber>;
  timer?: ReturnType<typeof setTimeout>;
  timerInterval: number;
  controller?: AbortController;
  inFlight: boolean;
  fetchedOnce: boolean;
};
const EMPTY_SNAPSHOT: QuerySnapshot = { error: "" };
const activeQueries = new Map<string, SharedQuery>();

function minIntervalOf(entry: SharedQuery): number {
  let min = 0;
  for (const sub of entry.subscribers) {
    if (sub.interval > 0 && (min === 0 || sub.interval < min)) min = sub.interval;
  }
  return min;
}

function scheduleSharedQuery(entry: SharedQuery) {
  const interval = minIntervalOf(entry);
  if (!interval || !entry.subscribers.size || isDocumentHidden()) {
    clearTimeout(entry.timer);
    entry.timer = undefined;
    entry.timerInterval = 0;
    return;
  }
  if (entry.inFlight) return;
  if (entry.timer !== undefined && entry.timerInterval <= interval) return;
  clearTimeout(entry.timer);
  entry.timerInterval = interval;
  entry.timer = setTimeout(() => {
    entry.timer = undefined;
    entry.timerInterval = 0;
    fetchSharedQuery(entry, false);
  }, interval);
}

function fetchSharedQuery(entry: SharedQuery, force: boolean) {
  if (!entry.subscribers.size) return;
  if (entry.inFlight) {
    if (!force) return;
    entry.controller?.abort();
  }
  clearTimeout(entry.timer);
  entry.timer = undefined;
  entry.timerInterval = 0;
  const controller = new AbortController();
  entry.controller = controller;
  entry.inFlight = true;
  const usePollDeadline = minIntervalOf(entry) > 0;
  void (usePollDeadline
    ? readQueryText(entry.path, controller.signal)
    : apiText(entry.path, { signal: controller.signal }))
    .then((text) => {
      if (controller.signal.aborted || entry.controller !== controller) return;
      const sig = textSignature(text);
      if (sig !== entry.signature || entry.snapshot.error !== "" || entry.snapshot.data === undefined) {
        const data = JSON.parse(text);
        entry.signature = sig;
        entry.snapshot = { data, error: "" };
        setQueryCache(entry.path, data, sig, entry.snapshot);
        entry.subscribers.forEach((s) => s.listener());
      } else if (queryCache.has(entry.path)) {
        const cached = queryCache.get(entry.path)!;
        setQueryCache(entry.path, cached.data, cached.signature, cached.snapshot);
      }
    })
    .catch((e) => {
      if (controller.signal.aborted || entry.controller !== controller) return;
      const msg = String((e as Error).message);
      if (entry.snapshot.error !== msg) {
        entry.snapshot = { data: entry.snapshot.data, error: msg };
        entry.subscribers.forEach((s) => s.listener());
      }
    })
    .finally(() => {
      if (entry.controller !== controller) return;
      entry.inFlight = false;
      entry.fetchedOnce = true;
      if (controller.signal.aborted || !entry.subscribers.size) return;
      scheduleSharedQuery(entry);
    });
}

function subscribeSharedQuery(path: string, sub: QuerySubscriber) {
  let entry = activeQueries.get(path);
  if (!entry) {
    const cached = queryCache.get(path);
    entry = {
      path,
      snapshot: cached ? cached.snapshot : { error: "" },
      signature: cached ? cached.signature : "",
      subscribers: new Set(),
      timerInterval: 0,
      inFlight: false,
      fetchedOnce: false,
    };
    activeQueries.set(path, entry);
  }
  entry.subscribers.add(sub);
  if (!entry.fetchedOnce && !entry.inFlight) {
    fetchSharedQuery(entry, false);
  } else {
    scheduleSharedQuery(entry);
  }
  return () => {
    const current = activeQueries.get(path);
    if (!current) return;
    current.subscribers.delete(sub);
    if (!current.subscribers.size) {
      clearTimeout(current.timer);
      current.timer = undefined;
      current.timerInterval = 0;
      current.controller?.abort();
      current.controller = undefined;
      current.inFlight = false;
      activeQueries.delete(path);
    } else if (!minIntervalOf(current)) {
      clearTimeout(current.timer);
      current.timer = undefined;
      current.timerInterval = 0;
    }
  };
}

if (typeof window !== "undefined") {
  window.addEventListener("onecat:auth-expired", () => {
    queryCache.clear();
    engineSignature = "";
    activeQueries.forEach((entry) => {
      entry.signature = "";
    });
  });
  window.addEventListener("onecat:refresh", () => {
    activeQueries.forEach((entry) => {
      for (const sub of entry.subscribers) {
        if (sub.refreshOnGlobal) {
          fetchSharedQuery(entry, true);
          break;
        }
      }
    });
  });
  window.addEventListener("online", () => {
    if (isDocumentHidden()) return;
    activeQueries.forEach((entry) => {
      if (minIntervalOf(entry) > 0) fetchSharedQuery(entry, false);
    });
  });
}
if (typeof document !== "undefined") {
  document.addEventListener("visibilitychange", () => {
    if (isDocumentHidden()) {
      activeQueries.forEach((entry) => {
        clearTimeout(entry.timer);
        entry.timer = undefined;
        entry.timerInterval = 0;
      });
    } else {
      activeQueries.forEach((entry) => {
        if (minIntervalOf(entry) > 0) fetchSharedQuery(entry, false);
      });
    }
  });
}

export type QueryOptions = {
  refreshOnGlobal?: boolean;
};

export function useQuery<T>(path: string | null, interval = 0, options?: QueryOptions) {
  const isEngine = path === "/api/inference/status";
  const refreshOnGlobal = options?.refreshOnGlobal ?? true;
  const subRef = useRef<QuerySubscriber>({
    listener: () => {},
    interval,
    refreshOnGlobal,
  });
  subRef.current.interval = interval;
  subRef.current.refreshOnGlobal = refreshOnGlobal;

  useEffect(() => {
    if (!path || isEngine) return;
    const entry = activeQueries.get(path);
    if (entry) scheduleSharedQuery(entry);
  }, [path, isEngine, interval]);

  const subscribe = useCallback(
    (listener: () => void) => {
      if (!path) return () => {};
      if (isEngine) return subscribeEngine(listener);
      const sub: QuerySubscriber = {
        listener,
        interval: subRef.current.interval,
        refreshOnGlobal: subRef.current.refreshOnGlobal,
      };
      subRef.current = sub;
      return subscribeSharedQuery(path, sub);
    },
    [path, isEngine],
  );

  const getSnapshot = useCallback((): QuerySnapshot => {
    if (!path) return EMPTY_SNAPSHOT;
    if (isEngine) return engineSnapshot;
    const active = activeQueries.get(path);
    if (active) return active.snapshot;
    const cached = queryCache.get(path);
    if (cached) return cached.snapshot;
    return EMPTY_SNAPSHOT;
  }, [path, isEngine]);

  const snapshot = useSyncExternalStore(subscribe, getSnapshot);

  const refresh = useCallback(() => {
    if (!path) return;
    if (isEngine) {
      readEngine();
      return;
    }
    const entry = activeQueries.get(path);
    if (entry) fetchSharedQuery(entry, true);
  }, [path, isEngine]);

  return {
    data: snapshot.data as T | undefined,
    error: snapshot.error,
    refresh,
  };
}

export type Job = {
  id: string;
  kind: string;
  state: string;
  stage: string;
  progress: number;
  detail?: string;
  cancel_requested?: boolean;
  pause_requested?: boolean;
  error?: string;
  runtime_release_id?: string;
  runtime_version?: string;
  analysis_source?: string;
  asset_name?: string;
  asset_index?: number;
  asset_count?: number;
  verification?: { bytes_read: number; total_bytes: number; files_done: number; total_files: number; current_file: string | null };
  expected_bytes?: number;
  downloaded_bytes?: number;
  bytes_per_second?: number;
  created_at?: number;
  updated_at?: number;
  result?: { runtime_id?: string; download_path?: string; run_id?: string };
};
export type GPU = {
  index: number;
  uuid: string;
  name: string;
  memory_total_mib: number | null;
  memory_used_mib: number | null;
  power_w: number | null;
  power_limit_w: number | null;
  default_power_limit_w: number | null;
  power_min_w: number | null;
  power_max_w: number | null;
  graphics_clock_mhz: number | null;
  memory_clock_mhz: number | null;
  temperature_c: number | null;
  utilization: number | null;
  compute_capability: number[] | null;
  supported_graphics_clocks_mhz: number[];
  processes: { pid: number; name: string }[];
};

export type RequestMetrics = {
  gpu_uuids?: string[];
  model_name?: string;
  pending?: boolean;
  decode_reason?: string | null;
  prefill_reason?: string | null;
  ttft_s?: number | null;
  elapsed_s?: number | null;
  prefill_s?: number | null;
  decode_s?: number | null;
  prefill_tokens_s?: number | null;
  decode_tokens_s?: number | null;
  decode_source?: string;
  prefill_source?: string;
  cached_tokens?: number;
  uncached_prompt_tokens?: number;
  average_gpu_w?: number | null;
  energy_wh?: number | null;
  concurrent?: boolean;
  agent_engine?: "dsh" | "codex" | "pi" | null;
  agent_task_id?: string | null;
  swarm_id?: string | null;
  queue_s?: number | null;
  endpoint?: string | null;
  protocol_endpoint?: string | null;
};
export type RequestRecord = {
  id: string;
  started: number;
  model: string;
  source: string;
  status: number | null;
  elapsed: number | null;
  ttft: number | null;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  error: string | null;
  metrics: RequestMetrics;
};
export type RequestHistory = { active: number; items: RequestRecord[]; scope?: { days: number | null; model: string; source: string } };
export type DecodeAggregate = {
  at: number;
  window_s: number;
  decode_tokens_s: number | null;
  active_requests: number;
  waiting_requests: number;
  observed_tokens?: number;
  decode_tokens?: number;
  queue_source?: string;
  buckets: { total: number | null; dsh?: number | null; pi: number | null; codex: number | null; chat: number | null; api: number | null };
  source: string;
  quality: string;
  reason?: string | null;
};
export type Runtime = {
  id: string;
  name: string;
  kind?: string;
  binary_path?: string;
  python_path: string;
  working_directory?: string;
  validated: boolean;
  managed?: boolean;
  capabilities?: {
    runtime_kind?: string;
    engine_version?: string;
    distribution_version?: string;
    python_version?: string;
    vllm_version?: string;
    torch_version?: string;
    cuda_version?: string;
    source_snapshot?: string;
    studio_bridge?: {
      native_v2?: boolean;
      zero_env_auto_profile?: boolean;
      preflight_admission?: boolean;
      status_endpoint?: boolean | string;
    };
  };
};
export type Model = {
  id: string;
  name: string;
  path: string;
  source: string;
  repo_id?: string;
  bytes: number;
  quantization: string;
  max_context?: number;
  verified?: boolean;
  local_verified?: boolean;
  role?: "target" | "draft";
  catalog_id?: string;
  model_type?: string;
  can_delete_files?: boolean;
  default_profile_id?: string | null;
};
export type Hardware = {
  power_limit_w?: number | null;
  graphics_clock_mhz?: number | null;
  reset_clocks?: boolean;
};
export type Profile = {
  id?: string;
  name: string;
  model_path: string;
  runtime_id: string;
  served_model_name: string;
  gpu_uuids: string[];
  tensor_parallel_size: number;
  dtype: string;
  quantization: string | null;
  kv_cache_dtype: string;
  max_model_len: number;
  max_num_batched_tokens: number;
  max_num_seqs: number;
  gpu_memory_utilization: number;
  attention_backend: string | null;
  enforce_eager: boolean;
  enable_prefix_caching: boolean;
  ple_offload?: "auto" | "ram" | "disk";
  hicache_gb?: number;
  hicache_mode?: "auto" | "off" | "manual" | null;
  default_greedy?: boolean;
  force_include_usage?: boolean;
  default_chat_template_kwargs?: Record<string, unknown> | null;
  default_max_tokens?: number | null;
  request_timeout_s?: number | null;
  max_queue_depth?: number | null;
  max_body_mb?: number | null;
  pack_dir?: string | null;
  embed_from?: string | null;
  mmproj_path?: string | null;
  lora_adapters?: string[];
  compact_prefill_lane?: boolean;
  prefill_lane?: boolean;
  qsa_index?: "replicated-fp16" | "sharded-fp16" | "sharded-int8" | null;
  l3_nvme_gb?: number | null;
  schedule_policy?: "lpm" | "fcfs" | null;
  radix_eviction_policy?: "state_cost" | "lru" | null;
  hybrid_checkpoints_level?: "minimal" | "fork_endpoint" | "chunked" | null;
  prefix_state_vram_ratio?: number | null;
  allowed_local_media_path?: string[];
  allow_private_media_urls?: boolean;
  speculative_config: Record<string, unknown> | null;
  extra_args: string[];
  default_sampling: Record<string, unknown>;
  hardware_profile: Hardware | null;
  source: string;
  catalog_id?: string | null;
  tool_calling?: boolean;
  tool_parser?: string | null;
  vision_enabled?: boolean;
  max_images?: number;
  vision_processor_kwargs?: Record<string, unknown>;
  auto_profile?: boolean;
};
export type OccupiedGpu = {
  instance_id?: string;
  profile_id?: string;
  name?: string;
  served_model_name?: string;
  state?: string;
};
export type EngineInstance = {
  instance_id: string;
  state: string;
  phase?: string;
  detail?: string;
  phase_progress?: { done: number; total: number; percent: number } | null;
  profile_id?: string;
  profile?: Profile;
  launched_profile?: Profile;
  model?: { name: string; repo_id?: string | null; source?: string | null } | null;
  port?: number;
  log_name?: string;
  started_at?: number;
  ready_at?: number;
  elapsed_s?: number;
  progress_updated_at?: number;
  job_id?: string;
  error?: string;
  crashed_at?: number;
  crash_kind?: string;
  crash_detail?: {
    kind?: string;
    summary?: string;
    gpu_processes?: { gpu: number; pid: number; name: string; memory_mib: number }[];
  };
  acceleration?: { enabled: number; total: number; paths: Record<string, { enabled: boolean; reason: string | null }>; compile_cache?: { enabled: boolean; reason: string | null } } | null;
  maintenance?: { job_id: string; kind: string; gpu_uuids?: string[]; instance_ids?: string[]; global?: boolean } | null;
  startup_job?: {
    id: string;
    state: string;
    stage?: string;
    cancel_requested?: boolean;
    error?: string;
  } | null;
  actions?: { cancel: boolean; stop: boolean; force_stop?: boolean; retry: boolean };
};
export type Engine = {
  instance_id?: string;
  log_name?: string;
  acceleration?: { enabled: number; total: number; paths: Record<string, { enabled: boolean; reason: string | null }>; compile_cache?: { enabled: boolean; reason: string | null } } | null;
  state: string;
  model?: { name: string; repo_id?: string | null; source?: string | null } | null;
  listen_host?: string;
  lan_api_urls?: string[];
  profile_id?: string;
  profile?: Profile;
  launched_profile?: Profile;
  port?: number;
  error?: string;
  crashed_at?: number;
  crash_kind?: string;
  crash_detail?: {
    kind?: string;
    summary?: string;
    gpu_processes?: { gpu: number; pid: number; name: string; memory_mib: number }[];
  };
  supervisor?: string;
  systemd_unit?: string;
  hardware_recovery?: { error: string; run_id: string } | null;
  maintenance?: { job_id: string; kind: string; gpu_uuids?: string[]; instance_ids?: string[]; global?: boolean } | null;
  phase?: string;
  detail?: string;
  phase_progress?: { done: number; total: number; percent: number } | null;
  started_at?: number;
  elapsed_s?: number;
  progress_updated_at?: number;
  job_id?: string;
  startup_job?: {
    id: string;
    state: string;
    stage?: string;
    cancel_requested?: boolean;
  } | null;
  actions?: { cancel: boolean; stop: boolean; force_stop?: boolean; retry: boolean };
  instances?: EngineInstance[];
  ready_count?: number;
  occupied_gpus?: Record<string, OccupiedGpu>;
  loading_instance?: EngineInstance | null;
};
export type Thread = {
  id: string;
  title: string;
  modelId?: string;
  createdAt: number;
  updatedAt?: number;
  settings?: Record<string, unknown>;
  pinned?: boolean;
  generation?: { state: string } | null;
};
export type Message = {
  id: string;
  threadId: string;
  parentId: string | null;
  role: "user" | "assistant" | "system";
  content: {
    type: string;
    text?: string;
    attachment_id?: string;
    name?: string;
  }[];
  metadata?: Record<string, unknown>;
  createdAt: number;
};
export type Settings = {
  model_directory: string;
  pack_cache_directory?: string;
  modelscope_endpoint: string;
  idle_unload_minutes: number;
  autostart_profile: string | null;
  restore_model_on_boot: boolean;
  auto_restart_on_crash?: boolean;
  telemetry_crash_reports?: boolean;
  default_runtime_id?: string | null;
  host: string;
  port: number;
  locale: "zh-CN" | "en";
  theme: "light" | "dark" | "system";
  modelscope_token_set?: boolean;
};

export type StorageDisk = {
  id: string;
  device: string;
  mount_point: string;
  fstype: string;
  kind: "system" | "nvme" | "local" | "network";
  is_system: boolean;
  is_network: boolean;
  writable: boolean;
  total_bytes: number;
  used_bytes: number;
  free_bytes: number;
  used_percent: number;
  recommended_root: string;
  recommended_models_dir: string;
  recommended_pack_cache_dir: string;
  selected_models: boolean;
  selected_cache: boolean;
  recommended: boolean;
};

export type StorageOverview = {
  model_directory: string;
  pack_cache_directory: string;
  default_model_directory: string;
  default_pack_cache_directory: string;
  unified: boolean;
  storage_root: string | null;
  disks: StorageDisk[];
};

export function newMessageId() {
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  return [...bytes]
    .map(
      (value, index) =>
        ([4, 6, 8, 10].includes(index) ? "-" : "") +
        value.toString(16).padStart(2, "0"),
    )
    .join("");
}
function legacyCopy(text: string) {
  const focused = document.activeElement;
  const node = document.createElement("textarea");
  node.value = text;
  node.style.cssText = "position:fixed;opacity:0;pointer-events:none";
  document.body.appendChild(node);
  node.select();
  const copied = document.execCommand("copy");
  node.remove();
  if (focused instanceof HTMLElement) focused.focus({ preventScroll: true });
  if (!copied) throw new Error("The browser could not copy this text");
}
export function installClipboardFallback() {
  if (!navigator.clipboard)
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText: async (text: string) => legacyCopy(text) },
    });
}
export async function copyText(text: string) {
  try {
    if (navigator.clipboard) {
      await navigator.clipboard.writeText(text);
      return;
    }
  } catch {
    /* Retry using the browser's plain-HTTP copy path. */
  }
  legacyCopy(text);
}
