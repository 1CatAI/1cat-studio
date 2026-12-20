// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import type { Profile } from "./api";

export function modelPublisher(repo?: string | null) {
  if (!repo?.includes("/")) return "";
  const publisher = repo.split("/")[0];
  return publisher.toLowerCase() === "unsloth" ? "Unsloth" : publisher;
}

export function adaptiveMtp(config?: Record<string, unknown> | null) {
  const policy = config?.sampling_policy as {adaptive_mtp?: string} | undefined;
  return config?.method === "mtp" && ["on", "1", "true", "yes"].includes(String(policy?.adaptive_mtp).toLowerCase());
}

export function formatContextLen(len?: number | null): string {
  if (!len || len <= 0) return "";
  if (len >= 1048576 && len % 1048576 === 0) return `${len / 1048576}M`;
  if (len >= 1048576) return `${(len / 1048576).toFixed(1).replace(/\.0$/, "")}M`;
  if (len >= 1024 && len % 1024 === 0) return `${len / 1024}K`;
  if (len >= 1000) return `${Math.round(len / 1024)}K`;
  return String(len);
}

export function accelerationLabel(profile?: Pick<Profile, "speculative_config">) {
  const config = profile?.speculative_config;
  if (!config) return "";
  if (adaptiveMtp(config)) return `EntMTP · ${config.num_speculative_tokens}`;
  if (config.method === "mtp") return `MTP · ${config.num_speculative_tokens || 4}`;
  if (config.method === "dspark") return `DSpark · ${config.num_speculative_tokens || 7}`;
  if (config.method === "dflash" || config.method === "dflash2") return "DFlash2";
  return String(config.method || "");
}

/** Display identity stays separate from paths, API aliases, and launch settings. */
export function modelLabel(
  model?: string | Pick<Profile, "name" | "quantization">,
) {
  if (!model) return "—";
  const raw = typeof model === "string" ? model : model.name;
  const packMatch = raw.match(/\s*\((\.1cw[^)]*)\)\s*$/i);
  const packTag = packMatch ? packMatch[1].trim() : null;
  const withoutPack = packMatch ? raw.slice(0, packMatch.index).trim() : raw;
  const displayedQuant = withoutPack.match(
    /·\s*(NVFP4|MXFP4|AWQ|GPTQ|FP8|FP16|BF16|INT8|INT4)(?:\s|$)/i,
  )?.[1];
  const rawLeaf = withoutPack
    .split("/")
    .at(-1)!
    .split(/\s+·\s+/)[0];
  const isAssistant = /[-_]assistant$/i.test(rawLeaf);
  const cleanedLeaf = isAssistant ? rawLeaf.replace(/[-_]assistant$/i, "") : rawLeaf;
  const name = cleanedLeaf.replace(
    /[-_](?:e[45]m[23]|unit[-_]kv|fp8[-_]kv|kv[-_]cache|bf16[-_]lmhead|lmhead)(?:[-_].*)?$/i,
    "",
  );
  const match = name.match(
    /(?:[-_])(NVFP4|MXFP4|AWQ|GPTQ|FP8|FP16|BF16|INT8|INT4)(?:[-_].*)?$/i,
  );
  const explicit = typeof model === "string" ? null : model.quantization;
  const quant =
    match?.[1] ||
    displayedQuant ||
    (explicit &&
    /^(NVFP4|MXFP4|AWQ|GPTQ|FP8|FP16|BF16|INT8|INT4)$/i.test(explicit)
      ? explicit
      : null);
  const base = match ? name.slice(0, match.index) : name;
  const parts = [base];
  if (quant && quant !== "auto") parts.push(quant.toUpperCase());
  if (isAssistant) parts.push("Draft");
  if (packTag) parts.push(packTag);
  return parts.join(" · ");
}
