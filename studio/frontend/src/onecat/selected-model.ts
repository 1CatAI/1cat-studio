// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useSyncExternalStore } from "react";
import type { Engine, EngineInstance } from "./api";

const STORAGE_KEY = "onecat:active-model-alias";
const listeners = new Set<() => void>();

function readStored(): string | null {
  try {
    const raw = sessionStorage.getItem(STORAGE_KEY);
    return raw ? String(raw) : null;
  } catch {
    return null;
  }
}

let currentSelection: string | null = typeof window !== "undefined" ? readStored() : null;

export function setSelectedModelAlias(alias: string | null) {
  const next = alias && alias.trim() ? alias.trim() : null;
  if (currentSelection === next) return;
  currentSelection = next;
  try {
    if (next) sessionStorage.setItem(STORAGE_KEY, next);
    else sessionStorage.removeItem(STORAGE_KEY);
  } catch {
    /* ignore storage errors */
  }
  listeners.forEach((listener) => listener());
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function getSnapshot() {
  return currentSelection;
}

export function useSelectedModelAlias() {
  const selected = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
  return [selected, setSelectedModelAlias] as const;
}

export function readyInstancesOf(engine?: Engine | null, requireToolCalling = false): EngineInstance[] {
  if (!engine) return [];
  const raw = Array.isArray(engine.instances) ? engine.instances : [];
  const list = raw.filter(
    (inst) =>
      inst.state === "ready" &&
      inst.profile?.served_model_name &&
      (!requireToolCalling || Boolean(inst.profile?.tool_calling)),
  );
  if (list.length) return list;
  if (
    engine.state === "ready" &&
    engine.profile?.served_model_name &&
    (!requireToolCalling || Boolean(engine.profile?.tool_calling))
  ) {
    return [
      {
        instance_id: engine.instance_id || engine.job_id || "active",
        state: engine.state,
        phase: engine.phase,
        profile_id: engine.profile_id,
        profile: engine.profile,
        model: engine.model,
        port: engine.port,
        log_name: engine.log_name || "engine",
        maintenance: engine.maintenance,
        acceleration: engine.acceleration,
        actions: engine.actions,
        started_at: engine.started_at,
        elapsed_s: engine.elapsed_s,
      },
    ];
  }
  return [];
}

export function resolveActiveInstance(
  engine: Engine | undefined,
  preferredAlias?: string | null,
  requireToolCalling = false,
): EngineInstance | undefined {
  const ready = readyInstancesOf(engine, requireToolCalling);
  if (!ready.length) return undefined;
  if (preferredAlias) {
    const match = ready.find((inst) => inst.profile?.served_model_name === preferredAlias);
    if (match) return match;
  }
  if (engine?.profile?.served_model_name) {
    const primary = ready.find(
      (inst) => inst.profile?.served_model_name === engine.profile?.served_model_name,
    );
    if (primary) return primary;
  }
  return ready[0];
}
