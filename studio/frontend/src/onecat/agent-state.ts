// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import type { DecodeAggregate } from "./api";

export type Subagent = {
  id: string; name?: string; status?: string; parent_id?: string | null;
  elapsed_s?: number; request_count?: number; error?: string; assignment?: string;
  progress?: { lastIntent?: string; currentTool?: string; recentOutput?: string[]; requests?: number; durationMs?: number };
};
export type AgentItem = {
  id: string; type: string; text?: string; attachments?: string[]; status?: string; command?: string; finished?: boolean;
  tool_name?: string; started_at?: number; duration_ms?: number;
  aggregatedOutput?: string; exitCode?: number | null; summary?: string[]; review?: string;
  changes?: { path: string; diff?: string; kind?: { type?: string } }[];
};
export type Approval = {
  id: string; method: string;
  params: { command?: string; reason?: string; grantRoot?: string;
    questions?: { id: string; question: string; options?: { label: string; description: string }[] }[] };
};
export type AgentFileChange = {
  path: string;
  kind: string;
  is_dir?: boolean;
  collapsed?: boolean;
  file_count?: number;
  count_capped?: boolean;
  reason?: string;
};
export type AgentTask = {
  id: string; project_id: string; title: string; state: string; model: string;
  created_at: number; updated_at: number; elapsed_s: number; error?: string;
  items: AgentItem[]; approvals: Approval[]; model_calls: number;
  usage: { input_tokens: number; output_tokens: number; cached_tokens: number;
    missing_calls: number; cache_missing_calls: number };
  diff?: string; changes?: AgentFileChange[];
  file_error?: string;
  files_truncated?: boolean;
  settled?: boolean;
  model_label?: string; context_window?: number; codex_version?: string;
  permission?: "danger-full-access" | "workspace-write" | "read-only"; mode?: "default" | "plan"; turn_count?: number;
  thinking?: boolean; thinking_effort?: "low" | "medium" | "high" | "xhigh" | "max" | null; current_turn?: string; turn_started_at?: number; operation?: string;
  execution_permission?: "workspace-write" | "read-only" | "danger-full-access";
  engine?: "dsh" | "codex" | "pi";
  collaboration?: "single" | "auto" | "swarm";
  runtime_version?: string;
  swarm_id?: string | null;
  subagents?: Subagent[];
  decode_aggregate?: DecodeAggregate;
  timing_missing_calls?: number;
  metrics?: { llm_s: number; tool_s: number; tool_calls: number; ttft_s: number; ttft_count: number;
    decode_s: number; decode_tokens: number; decode_calls: number };
  live_metrics?: { output_tokens?: number | null; elapsed_s: number; ttft_s?: number | null;
    decode_tokens_s?: number | null; reason?: string | null } | null;
  live_phase?: { kind: "thinking" | "answering" | "tool_prep"; tool?: string } | null;
  context_usage?: { modelContextWindow?: number | null; last: { totalTokens: number }; total: { totalTokens: number } };
  plan?: { step: string; status: string }[];
};
export type AgentEvent = { type: string; task?: AgentTask; events?: AgentEvent[];
  item?: AgentItem; subagent?: Subagent; id?: string; field?: string; delta?: string } & Partial<AgentTask>;
export const activeAgent = (state?: string) => ["starting", "running", "waiting", "stopping"].includes(state || "");

export function reduceAgent(task: AgentTask | undefined, event: AgentEvent): AgentTask | undefined {
  if (event.type === "snapshot") return event.task;
  if (event.type === "batch") return (event.events || []).reduce<AgentTask | undefined>(reduceAgent, task);
  if (!task) return task;
  if (event.type.startsWith("subagent_") && event.subagent) {
    const child = event.subagent;
    const children = task.subagents || [];
    return { ...task, subagents: children.some(item => item.id === child.id)
      ? children.map(item => item.id === child.id ? { ...item, ...child } : item) : [...children, child] };
  }
  if (event.type === "item" && event.item) {
    const exists = task.items.some(item => item.id === event.item!.id);
    return { ...task, items: exists ? task.items.map(item => item.id === event.item!.id ? event.item! : item) : [...task.items, event.item] };
  }
  if (event.type === "delta") {
    if (event.field !== "text" && event.field !== "aggregatedOutput") return task;
    const field = event.field;
    return { ...task, items: task.items.map(item => item.id === event.id
      ? { ...item, [field]: (item[field] || "") + (event.delta || "") } : item) };
  }
  const { type: _, ...fields } = event;
  return { ...task, ...fields };
}

export function agentItemText(item: AgentItem): string {
  return [item.text, item.review, item.command, item.aggregatedOutput,
    item.changes?.map(change => `${change.path}\n${change.diff || ""}`).join("\n")].filter(Boolean).join("\n\n");
}
export function latestAgentAnswer(items: AgentItem[]): string | undefined {
  return items.slice().reverse().filter(item => ["agentMessage", "plan", "exitedReviewMode"].includes(item.type)).map(agentItemText).find(Boolean);
}
