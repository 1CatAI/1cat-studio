// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import {
  useCallback,
  useEffect,
  useMemo,
  useState,
  type CSSProperties,
  type MouseEvent as ReactMouseEvent,
} from "react";
import { AnimatePresence, motion } from "motion/react";
import {
  ArrowLeft,
  ArrowRight,
  Boxes,
  Eye,
  EyeOff,
  LoaderCircle,
  Lock,
  MessageSquare,
  Monitor,
  Moon,
  Sun,
  X,
} from "lucide-react";
import { Input, Switch } from "@/onecat/ui";
import { setLocale, useLocale } from "@/onecat/locale";
import { mutation, useQuery } from "./api";
import { bytes, ErrorNotice, useText } from "./common";
import { SpringNumber, useInterfaceMotion } from "./motion";
import { applyTheme } from "./settings-page";

export type OnboardingDestination = "/models" | "/chat";

type ProbeGpu = {
  index: number;
  name: string;
  memory_total_mib: number | null;
  driver_version?: string | null;
};

type ProbeModel = {
  id: string;
  name: string;
  family: string;
  quantization?: string;
  bytes?: number | null;
  features: string[];
};

type OnboardingProbe = {
  version: string;
  initialized: boolean;
  platform: string;
  disk_free_bytes: number;
  disk_total_bytes: number;
  gpu: {
    gpus: ProbeGpu[];
    driver?: string | null;
    control_available: boolean;
  };
  has_runtime: boolean;
  has_models: boolean;
  models_count?: number;
  matched_models_count: number;
  recommended_models: ProbeModel[];
};

type ThemeChoice = "light" | "dark" | "system";

/* Critically-damped flagship physics (Apple / ColorOS Fluid Flow: weighty, smooth, zero jitter) */
const MORPH_SPRING = {
  type: "spring" as const,
  stiffness: 185,
  damping: 27,
  mass: 1.0,
};

const TEXT_EASE = [0.22, 1, 0.36, 1] as const;

const HELLO_WORDS = [
  { word: "你好", lang: "zh-CN" },
  { word: "Hello", lang: "en" },
  { word: "Bonjour", lang: "fr" },
  { word: "こんにちは", lang: "ja" },
] as const;

/* Per-step ambient halo tones (restrained, museum-grade chromatic shifts) */
const STEP_AURAS_LIGHT = [
  "radial-gradient(ellipse 68% 58% at 50% 34%, rgba(255, 118, 72, 0.14), rgba(255, 178, 128, 0.06) 52%, transparent 78%)",
  "radial-gradient(ellipse 66% 58% at 50% 34%, rgba(56, 152, 255, 0.13), rgba(112, 194, 255, 0.05) 52%, transparent 78%)",
  "radial-gradient(ellipse 68% 58% at 50% 34%, rgba(245, 158, 72, 0.14), rgba(99, 148, 255, 0.06) 52%, transparent 78%)",
  "radial-gradient(ellipse 70% 56% at 50% 34%, rgba(92, 108, 134, 0.14), rgba(255, 118, 72, 0.05) 52%, transparent 78%)",
  "radial-gradient(ellipse 70% 56% at 50% 34%, rgba(255, 98, 52, 0.14), rgba(56, 152, 255, 0.06) 52%, transparent 78%)",
  "radial-gradient(ellipse 68% 58% at 50% 34%, rgba(124, 92, 246, 0.12), rgba(255, 124, 78, 0.06) 52%, transparent 78%)",
  "radial-gradient(ellipse 68% 58% at 50% 34%, rgba(34, 168, 134, 0.12), rgba(56, 152, 255, 0.05) 52%, transparent 78%)",
  "radial-gradient(ellipse 66% 56% at 50% 34%, rgba(36, 158, 102, 0.12), rgba(100, 116, 139, 0.05) 52%, transparent 78%)",
  "radial-gradient(ellipse 68% 58% at 50% 34%, rgba(255, 108, 62, 0.16), rgba(255, 174, 112, 0.06) 52%, transparent 78%)",
] as const;

const STEP_AURAS_DARK = [
  "radial-gradient(ellipse 66% 54% at 50% 34%, rgba(255, 102, 58, 0.15), rgba(255, 146, 92, 0.04) 54%, transparent 78%)",
  "radial-gradient(ellipse 64% 54% at 50% 34%, rgba(56, 148, 255, 0.14), rgba(92, 128, 255, 0.04) 54%, transparent 78%)",
  "radial-gradient(ellipse 66% 54% at 50% 34%, rgba(128, 146, 255, 0.14), rgba(255, 122, 68, 0.05) 54%, transparent 78%)",
  "radial-gradient(ellipse 68% 54% at 50% 34%, rgba(148, 163, 184, 0.13), rgba(255, 108, 64, 0.04) 54%, transparent 78%)",
  "radial-gradient(ellipse 68% 54% at 50% 34%, rgba(255, 96, 52, 0.16), rgba(64, 156, 255, 0.05) 54%, transparent 78%)",
  "radial-gradient(ellipse 66% 54% at 50% 34%, rgba(139, 92, 246, 0.15), rgba(255, 108, 68, 0.05) 54%, transparent 78%)",
  "radial-gradient(ellipse 66% 54% at 50% 34%, rgba(45, 212, 164, 0.13), rgba(56, 152, 255, 0.05) 54%, transparent 78%)",
  "radial-gradient(ellipse 64% 54% at 50% 34%, rgba(50, 215, 115, 0.13), rgba(148, 163, 184, 0.04) 54%, transparent 78%)",
  "radial-gradient(ellipse 66% 54% at 50% 34%, rgba(255, 106, 62, 0.18), rgba(255, 162, 98, 0.05) 54%, transparent 78%)",
] as const;

function resolveIsDark(choice: ThemeChoice): boolean {
  if (choice === "dark") return true;
  if (choice === "light") return false;
  return (
    typeof window !== "undefined" &&
    window.matchMedia("(prefers-color-scheme: dark)").matches
  );
}

function passwordScore(pw: string): number {
  if (!pw) return 0;
  let s = 0;
  if (pw.length >= 8) s += 1;
  if (pw.length >= 12) s += 1;
  if (/[A-Z]/.test(pw) && /[a-z]/.test(pw)) s += 1;
  if (/\d/.test(pw) || /[^A-Za-z0-9]/.test(pw)) s += 1;
  return Math.min(3, s);
}

/* -------------------------------------------------------------------------- */
/* Continuous Morphing Visual Theater with Living Calm Micro-Animations       */
/* -------------------------------------------------------------------------- */
type ActorPose = {
  x: number;
  y: number;
  width: number;
  height: number;
  borderRadius: number;
  rotate: number;
  scale: number;
  opacity: number;
};

type LaunchPhase = "idle" | "gather" | "reveal";

function computeTilePoses(
  step: number,
  gpuCount: number,
  focusedModel: number,
  locale: string,
  theme: ThemeChoice,
  launchPhase: LaunchPhase,
): [ActorPose, ActorPose, ActorPose, ActorPose] {
  const n = Math.max(1, Math.min(4, gpuCount || 4));

  // During launch gather/reveal, the 4 precision dots converge smoothly into the centered emblem!
  if (launchPhase !== "idle") {
    return [
      { x: 0, y: 0, width: 10, height: 10, borderRadius: 999, rotate: 0, scale: 0.2, opacity: 0 },
      { x: 0, y: 0, width: 10, height: 10, borderRadius: 999, rotate: 0, scale: 0.2, opacity: 0 },
      { x: 0, y: 0, width: 10, height: 10, borderRadius: 999, rotate: 0, scale: 0.2, opacity: 0 },
      { x: 0, y: 0, width: 10, height: 10, borderRadius: 999, rotate: 0, scale: 0.2, opacity: 0 },
    ];
  }

  switch (step) {
    case 0: // 你好: 4 translucent glass petals nested behind the centered emblem
      return [
        { x: -20, y: -16, width: 64, height: 64, borderRadius: 22, rotate: -7, scale: 0.94, opacity: 0.34 },
        { x: 20, y: -16, width: 64, height: 64, borderRadius: 22, rotate: 7, scale: 0.94, opacity: 0.34 },
        { x: -20, y: 16, width: 64, height: 64, borderRadius: 22, rotate: 7, scale: 0.94, opacity: 0.26 },
        { x: 20, y: 16, width: 64, height: 64, borderRadius: 22, rotate: -7, scale: 0.94, opacity: 0.26 },
      ];
    case 1: {
      // 语言: Two sculptural typographic medallions ("中" & "Aa") + soft revolving meridian rings
      const isZh = locale === "zh-CN";
      return [
        {
          x: isZh ? -40 : 50,
          y: isZh ? -4 : 10,
          width: isZh ? 96 : 74,
          height: isZh ? 96 : 74,
          borderRadius: 28,
          rotate: isZh ? -3 : 6,
          scale: isZh ? 1 : 0.9,
          opacity: isZh ? 1 : 0.65,
        },
        {
          x: isZh ? 50 : -40,
          y: isZh ? 10 : -4,
          width: isZh ? 74 : 96,
          height: isZh ? 74 : 96,
          borderRadius: 28,
          rotate: isZh ? 6 : -3,
          scale: isZh ? 0.9 : 1,
          opacity: isZh ? 0.65 : 1,
        },
        { x: 0, y: 0, width: 182, height: 182, borderRadius: 999, rotate: isZh ? 0 : 45, scale: 1, opacity: 0.28 },
        { x: 0, y: 0, width: 124, height: 182, borderRadius: 999, rotate: isZh ? -16 : 16, scale: 1, opacity: 0.24 },
      ];
    }
    case 2: {
      // 外观: Sculptural miniature macOS desktop window + celestial sun/moon orb
      const orbX = theme === "light" ? -68 : theme === "dark" ? 68 : 0;
      const orbY = theme === "system" ? -78 : -70;
      return [
        { x: 0, y: 14, width: 244, height: 150, borderRadius: 20, rotate: 0, scale: 1, opacity: 1 },
        { x: -89, y: 14, width: 48, height: 132, borderRadius: 12, rotate: 0, scale: 1, opacity: 0.95 },
        { x: 30, y: 20, width: 152, height: 88, borderRadius: 13, rotate: 0, scale: 1, opacity: 0.94 },
        { x: orbX, y: orbY, width: 44, height: 44, borderRadius: 999, rotate: theme === "dark" ? -18 : 0, scale: 1, opacity: 1 },
      ];
    }
    case 3: {
      // 本地显卡: Precision Apple-Silicon-style GPU dies with living silicon circuitry & activity bars
      const slotW = n <= 2 ? 108 : 88;
      const gap = n <= 2 ? 18 : 12;
      const total = n * slotW + (n - 1) * gap;
      const startX = -total / 2 + slotW / 2;
      return [0, 1, 2, 3].map((idx) => {
        if (idx >= n) {
          return { x: 0, y: 0, width: 40, height: 40, borderRadius: 14, rotate: 0, scale: 0.5, opacity: 0 };
        }
        return {
          x: startX + idx * (slotW + gap),
          y: 2,
          width: slotW,
          height: 118,
          borderRadius: 18,
          rotate: 0,
          scale: 1,
          opacity: 1,
        };
      }) as [ActorPose, ActorPose, ActorPose, ActorPose];
    }
    case 4: {
      // 原生加速: 4 GPU dies dock neatly underneath with live rhythmic activity bars + flowing velocity curves above
      return [
        { x: -99, y: 62, width: 56, height: 28, borderRadius: 10, rotate: 0, scale: 1, opacity: 0.94 },
        { x: -33, y: 62, width: 56, height: 28, borderRadius: 10, rotate: 0, scale: 1, opacity: 0.94 },
        { x: 33, y: 62, width: 56, height: 28, borderRadius: 10, rotate: 0, scale: 1, opacity: 0.94 },
        { x: 99, y: 62, width: 56, height: 28, borderRadius: 10, rotate: 0, scale: 1, opacity: 0.94 },
      ];
    }
    case 5: {
      // 旗舰模型: 3 editorial CoverFlow cards fanning out smoothly; focused model glides center-front
      const positions = [
        { x: -104, y: 12, width: 128, height: 154, borderRadius: 20, rotate: -7, scale: 0.9, opacity: 0.8 },
        { x: 0, y: -2, width: 150, height: 170, borderRadius: 22, rotate: 0, scale: 1, opacity: 1 },
        { x: 104, y: 12, width: 128, height: 154, borderRadius: 20, rotate: 7, scale: 0.9, opacity: 0.8 },
      ];
      const order = [0, 1, 2].map((cardIdx) => {
        if (cardIdx === focusedModel) return 1;
        if (cardIdx === (focusedModel + 2) % 3) return 0;
        return 2;
      });
      return [
        positions[order[0]],
        positions[order[1]],
        positions[order[2]],
        { x: 0, y: 80, width: 164, height: 8, borderRadius: 99, rotate: 0, scale: 0.9, opacity: 0.16 },
      ];
    }
    case 6: // 内置 Agent: Live dual-pane code typing + synced UI preview workbench
      return [
        { x: -72, y: 4, width: 132, height: 150, borderRadius: 18, rotate: -1, scale: 1, opacity: 1 },
        { x: 72, y: 4, width: 132, height: 150, borderRadius: 18, rotate: 1, scale: 1, opacity: 1 },
        { x: 0, y: 4, width: 32, height: 32, borderRadius: 999, rotate: 0, scale: 1, opacity: 1 },
        { x: 0, y: 94, width: 168, height: 10, borderRadius: 99, rotate: 0, scale: 1, opacity: 0.34 },
      ];
    case 7: // 安全密钥: Fold cleanly into a centered matte vault pedestal
      return [
        { x: 0, y: 2, width: 134, height: 134, borderRadius: 36, rotate: 0, scale: 1, opacity: 1 },
        { x: 0, y: 2, width: 172, height: 172, borderRadius: 999, rotate: 0, scale: 1, opacity: 0.24 },
        { x: 0, y: 2, width: 102, height: 102, borderRadius: 28, rotate: 45, scale: 0.92, opacity: 0.12 },
        { x: 0, y: 2, width: 48, height: 48, borderRadius: 16, rotate: 0, scale: 0.8, opacity: 0 },
      ];
    default: // Step 8 (准备就绪): 4 delicate precision satellites surrounding the master 1Cat emblem
      return [
        { x: -82, y: -34, width: 11, height: 11, borderRadius: 999, rotate: 0, scale: 1, opacity: 0.78 },
        { x: 82, y: -34, width: 11, height: 11, borderRadius: 999, rotate: 0, scale: 1, opacity: 0.78 },
        { x: -66, y: 44, width: 9, height: 9, borderRadius: 999, rotate: 0, scale: 1, opacity: 0.6 },
        { x: 66, y: 44, width: 9, height: 9, borderRadius: 999, rotate: 0, scale: 1, opacity: 0.6 },
      ];
  }
}

function GpuDieInner({ gpu, index }: { gpu: ProbeGpu; index: number }) {
  const gb = gpu.memory_total_mib ? Math.round(gpu.memory_total_mib / 1024) : null;
  return (
    <div className="oc-ob-die-content" style={{ "--die-idx": index } as CSSProperties}>
      <div className="oc-ob-die-top">
        <span className="oc-ob-die-tag">GPU {gpu.index}</span>
        <i className="oc-ob-die-dot" />
      </div>
      {/* Subtle Apple-Silicon micro-circuit core square */}
      <div className="oc-ob-die-silicon" aria-hidden="true">
        <span className="oc-ob-die-vram">{gb != null ? `${gb}G` : "GPU"}</span>
      </div>
      {/* Calm rhythmic tensor-parallel activity equalizer */}
      <div className="oc-ob-die-bars" aria-hidden="true">
        <i style={{ "--b": 0 } as CSSProperties} />
        <i style={{ "--b": 1 } as CSSProperties} />
        <i style={{ "--b": 2 } as CSSProperties} />
        <i style={{ "--b": 3 } as CSSProperties} />
        <i style={{ "--b": 4 } as CSSProperties} />
      </div>
    </div>
  );
}

function EnginePillarInner({ index }: { index: number }) {
  return (
    <div className="oc-ob-pillar-inner" style={{ "--die-idx": index } as CSSProperties}>
      <span className="oc-ob-pillar-fill" />
    </div>
  );
}

function MorphingVisualTheater({
  step,
  locale,
  theme,
  gpus,
  recommendedModels,
  focusedModel,
  onSelectModel,
  vaultProgress,
  vaultLocked,
  launchPhase,
  hasRuntime,
}: {
  step: number;
  locale: string;
  theme: ThemeChoice;
  gpus: ProbeGpu[];
  recommendedModels: ProbeModel[];
  focusedModel: number;
  onSelectModel: (idx: number) => void;
  vaultProgress: number;
  vaultLocked: boolean;
  launchPhase: LaunchPhase;
  hasRuntime: boolean;
}) {
  const t = useText();
  const { enabled } = useInterfaceMotion();
  const spring = enabled ? MORPH_SPRING : { duration: 0 };

  const gpuDisplay = useMemo<ProbeGpu[]>(() => {
    if (!gpus.length) {
      return [
        { index: 0, name: "GPU 0", memory_total_mib: 32768 },
        { index: 1, name: "GPU 1", memory_total_mib: 32768 },
      ];
    }
    const maxVram = Math.max(...gpus.map((g) => g.memory_total_mib || 0));
    const computeGpus =
      maxVram >= 8192
        ? gpus.filter((g) => (g.memory_total_mib || 0) >= 8192)
        : gpus;
    const prioritized = computeGpus.length ? computeGpus : gpus;
    return [...prioritized]
      .sort((a, b) => (b.memory_total_mib || 0) - (a.memory_total_mib || 0) || a.index - b.index)
      .slice(0, 4)
      .sort((a, b) => a.index - b.index);
  }, [gpus]);

  const modelCards = useMemo<ProbeModel[]>(() => {
    const fallback: ProbeModel[] = [
      { id: "qwen4", name: "Qwen4-35B-A3B", family: "Qwen4", quantization: "NVFP4", bytes: 46.8e9, features: [] },
      { id: "inkling", name: "Inkling-2-Mini", family: "Loop", quantization: "NVFP4", bytes: 18.8e9, features: [] },
      { id: "qwen38", name: "Qwen3.8-27B", family: "Qwen3.8", quantization: "NVFP4", bytes: 17.5e9, features: [] },
    ];
    if (!recommendedModels.length) return fallback;
    return [0, 1, 2].map((i) => recommendedModels[i] || fallback[i]);
  }, [recommendedModels]);

  const poses = computeTilePoses(step, gpuDisplay.length, focusedModel, locale, theme, launchPhase);
  const showMasterEmblem = step === 0 || step === 8;

  return (
    <motion.div
      className="oc-ob-theater"
      data-step={step}
      data-launch={launchPhase}
      animate={
        launchPhase === "gather"
          ? { scale: 1.04, y: 26 }
          : launchPhase === "reveal"
            ? { scale: 0.92, y: 12, opacity: 0 }
            : { scale: 1, y: 0, opacity: 1 }
      }
      transition={
        launchPhase === "reveal"
          ? { duration: 0.42, ease: TEXT_EASE }
          : spring
      }
    >
      {/* Living orbital architectural rings (calm slow rotation on Step 0, 1, 8) */}
      <motion.div
        className="oc-ob-orbit-ring oc-ob-orbit-outer"
        animate={{
          scale: launchPhase === "gather" ? 0.72 : step === 0 || step === 8 ? 1 : step === 1 ? 1.06 : 0.88,
          opacity: launchPhase !== "idle" ? (launchPhase === "gather" ? 0.55 : 0) : step === 0 || step === 8 || step === 1 ? 0.75 : 0.16,
        }}
        transition={spring}
        aria-hidden="true"
      >
        <i className="oc-ob-orbit-bead" />
      </motion.div>

      <motion.div
        className="oc-ob-orbit-ring oc-ob-orbit-inner"
        animate={{
          scale: launchPhase === "gather" ? 0.82 : step === 0 || step === 8 ? 1 : 0.86,
          opacity: launchPhase !== "idle" ? 0 : step === 0 || step === 8 ? 0.52 : 0,
        }}
        transition={spring}
        aria-hidden="true"
      >
        <i className="oc-ob-orbit-bead oc-ob-orbit-bead-b" />
      </motion.div>

      {/* Subtle launch aperture ring that opens cleanly on Reveal */}
      {launchPhase !== "idle" && (
        <motion.div
          className="oc-ob-launch-aperture"
          initial={{ scale: 0.58, opacity: 0 }}
          animate={
            launchPhase === "gather"
              ? { scale: 0.92, opacity: 0.55 }
              : { scale: 2.85, opacity: 0 }
          }
          transition={{ duration: launchPhase === "gather" ? 0.36 : 0.62, ease: TEXT_EASE }}
          aria-hidden="true"
        />
      )}

      {/* Persistent Tile 0 */}
      <motion.div
        className="oc-ob-actor"
        data-role={
          step === 1
            ? "lang-zh"
            : step === 2
              ? "desktop-shell"
              : step === 3
                ? "gpu-die"
                : step === 4
                  ? "engine-pillar"
                  : step === 5
                    ? "model-cover"
                    : step === 6
                      ? "agent-code"
                      : step === 7
                        ? "vault-pedestal"
                        : "accent-dot"
        }
        data-active={
          (step === 1 && locale === "zh-CN") || (step === 5 && focusedModel === 0)
            ? "true"
            : "false"
        }
        data-theme-preview={step === 2 ? theme : undefined}
        animate={poses[0]}
        transition={spring}
        style={{ zIndex: step === 5 ? (focusedModel === 0 ? 5 : 2) : step === 2 ? 1 : 2 }}
        onClick={step === 5 ? () => onSelectModel(0) : undefined}
      >
        {step === 1 && (
          <div className="oc-ob-lang-glyph">
            <strong>中</strong>
            <span>简体中文</span>
          </div>
        )}
        {step === 3 && gpuDisplay[0] && <GpuDieInner gpu={gpuDisplay[0]} index={0} />}
        {step === 4 && <EnginePillarInner index={0} />}
        {step === 5 && (
          <div className="oc-ob-cover oc-ob-cover-0">
            <span className="oc-ob-cover-fam">{modelCards[0].family}</span>
            <strong>{modelCards[0].name}</strong>
            <div className="oc-ob-cover-foot">
              <small>{modelCards[0].bytes ? bytes(modelCards[0].bytes) : modelCards[0].quantization || "NVFP4"}</small>
              <span className="oc-ob-cover-pulse" />
            </div>
          </div>
        )}
        {step === 6 && (
          <div className="oc-ob-code-mock">
            <div className="oc-ob-win-dots"><i /><i /><i /></div>
            <div className="oc-ob-code-lines">
              <span className="accent oc-code-l1" />
              <span className="oc-code-l2" />
              <span className="oc-code-l3" />
              <span className="cool oc-code-l4" />
              <span className="oc-code-l5" />
            </div>
          </div>
        )}
      </motion.div>

      {/* Persistent Tile 1 */}
      <motion.div
        className="oc-ob-actor"
        data-role={
          step === 1
            ? "lang-en"
            : step === 2
              ? "desktop-rail"
              : step === 3
                ? "gpu-die"
                : step === 4
                  ? "engine-pillar"
                  : step === 5
                    ? "model-cover"
                    : step === 6
                      ? "agent-preview"
                      : step === 7
                        ? "vault-halo"
                        : "accent-dot"
        }
        data-active={
          (step === 1 && locale === "en") || (step === 5 && focusedModel === 1)
            ? "true"
            : "false"
        }
        data-theme-preview={step === 2 ? theme : undefined}
        animate={poses[1]}
        transition={spring}
        style={{ zIndex: step === 5 ? (focusedModel === 1 ? 5 : 2) : step === 2 ? 2 : 2 }}
        onClick={step === 5 ? () => onSelectModel(1) : undefined}
      >
        {step === 1 && (
          <div className="oc-ob-lang-glyph">
            <strong>Aa</strong>
            <span>English</span>
          </div>
        )}
        {step === 2 && (
          <div className="oc-ob-mini-sidebar">
            <span className="brand" />
            <span className="nav-active" />
            <span />
            <span />
          </div>
        )}
        {step === 3 && gpuDisplay[1] && <GpuDieInner gpu={gpuDisplay[1]} index={1} />}
        {step === 4 && <EnginePillarInner index={1} />}
        {step === 5 && (
          <div className="oc-ob-cover oc-ob-cover-1">
            <span className="oc-ob-cover-fam">{modelCards[1].family}</span>
            <strong>{modelCards[1].name}</strong>
            <div className="oc-ob-cover-foot">
              <small>{modelCards[1].bytes ? bytes(modelCards[1].bytes) : modelCards[1].quantization || "NVFP4"}</small>
              <span className="oc-ob-cover-pulse" />
            </div>
          </div>
        )}
        {step === 6 && (
          <div className="oc-ob-preview-mock">
            <div className="oc-ob-preview-hero" />
            <div className="oc-ob-preview-grid">
              <span className="oc-prev-b1" />
              <span className="oc-prev-b2" />
            </div>
            <div className="oc-ob-preview-bar" />
          </div>
        )}
      </motion.div>

      {/* Persistent Tile 2 */}
      <motion.div
        className="oc-ob-actor"
        data-role={
          step === 1
            ? "globe-ring"
            : step === 2
              ? "desktop-card"
              : step === 3
                ? "gpu-die"
                : step === 4
                  ? "engine-pillar"
                  : step === 5
                    ? "model-cover"
                    : step === 6
                      ? "agent-bridge"
                      : step === 7
                        ? "vault-diamond"
                        : "accent-dot"
        }
        data-active={step === 5 && focusedModel === 2 ? "true" : "false"}
        data-theme-preview={step === 2 ? theme : undefined}
        animate={poses[2]}
        transition={spring}
        style={{ zIndex: step === 5 ? (focusedModel === 2 ? 5 : 2) : step === 6 ? 4 : 2 }}
        onClick={step === 5 ? () => onSelectModel(2) : undefined}
      >
        {step === 2 && (
          <div className="oc-ob-mini-content">
            <span className="title" />
            <span className="stream-line" />
            <div className="chips">
              <i className="primary" />
              <i />
            </div>
          </div>
        )}
        {step === 3 && gpuDisplay[2] && <GpuDieInner gpu={gpuDisplay[2]} index={2} />}
        {step === 4 && <EnginePillarInner index={2} />}
        {step === 5 && (
          <div className="oc-ob-cover oc-ob-cover-2">
            <span className="oc-ob-cover-fam">{modelCards[2].family}</span>
            <strong>{modelCards[2].name}</strong>
            <div className="oc-ob-cover-foot">
              <small>{modelCards[2].bytes ? bytes(modelCards[2].bytes) : modelCards[2].quantization || "NVFP4"}</small>
              <span className="oc-ob-cover-pulse" />
            </div>
          </div>
        )}
        {step === 6 && <ArrowRight size={14} className="oc-ob-bridge-arrow" />}
      </motion.div>

      {/* Persistent Tile 3 */}
      <motion.div
        className="oc-ob-actor"
        data-role={
          step === 1
            ? "globe-ring"
            : step === 2
              ? "celestial-orb"
              : step === 3
                ? "gpu-die"
                : step === 4
                  ? "engine-pillar"
                  : step === 6
                    ? "agent-dock"
                    : "accent-dot"
        }
        data-theme-preview={step === 2 ? theme : undefined}
        animate={poses[3]}
        transition={spring}
        style={{ zIndex: step === 2 ? 4 : 2 }}
      >
        {step === 2 && (
          <span className="oc-ob-celestial-icon" data-theme={theme}>
            {theme === "dark" ? (
              <Moon size={18} />
            ) : theme === "light" ? (
              <Sun size={18} />
            ) : (
              <Monitor size={17} />
            )}
          </span>
        )}
        {step === 3 && gpuDisplay[3] && <GpuDieInner gpu={gpuDisplay[3]} index={3} />}
        {step === 4 && <EnginePillarInner index={3} />}
      </motion.div>

      {/* Step 3 Living Multi-GPU Interconnect Fabric (flowing data packets along hairline rails) */}
      <motion.div
        className="oc-ob-interconnect-fabric"
        animate={{
          opacity: step === 3 && gpuDisplay.length >= 2 ? 1 : 0,
          scaleX: step === 3 && gpuDisplay.length >= 2 ? 1 : 0.45,
        }}
        transition={spring}
        aria-hidden="true"
      >
        <div className="oc-ob-fabric-rail">
          <i className="oc-ob-packet oc-ob-packet-fwd" />
          <i className="oc-ob-packet oc-ob-packet-rev" />
        </div>
        <div className="oc-ob-fabric-rail oc-ob-fabric-rail-b">
          <i className="oc-ob-packet oc-ob-packet-rev" />
          <i className="oc-ob-packet oc-ob-packet-fwd" />
        </div>
      </motion.div>

      {/* Step 4 Fluid Velocity Curves + Traveling Token Beads */}
      <motion.div
        className="oc-ob-velocity-stage"
        animate={{
          opacity: step === 4 ? 1 : 0,
          y: step === 4 ? -12 : 16,
          scale: step === 4 ? 1 : 0.9,
        }}
        transition={spring}
        aria-hidden="true"
      >
        <svg viewBox="0 0 320 96" fill="none">
          <defs>
            <linearGradient id="oc-vel-a" x1="0%" y1="0%" x2="100%" y2="0%">
              <stop offset="0%" stopColor="var(--primary)" stopOpacity="0" />
              <stop offset="28%" stopColor="var(--primary)" stopOpacity="0.92" />
              <stop offset="76%" stopColor="#ff9a52" stopOpacity="0.92" />
              <stop offset="100%" stopColor="#ff9a52" stopOpacity="0" />
            </linearGradient>
            <linearGradient id="oc-vel-b" x1="0%" y1="0%" x2="100%" y2="0%">
              <stop offset="0%" stopColor="var(--oc-input-color)" stopOpacity="0" />
              <stop offset="34%" stopColor="var(--oc-input-color)" stopOpacity="0.82" />
              <stop offset="80%" stopColor="var(--oc-input-color)" stopOpacity="0.4" />
              <stop offset="100%" stopColor="var(--oc-input-color)" stopOpacity="0" />
            </linearGradient>
          </defs>
          <path
            id="oc-ob-path-a"
            className="oc-ob-wave-a"
            d="M 8 66 C 64 66, 94 20, 160 20 C 226 20, 256 66, 312 66"
            stroke="url(#oc-vel-a)"
            strokeWidth="2.8"
            strokeLinecap="round"
          />
          <path
            id="oc-ob-path-b"
            className="oc-ob-wave-b"
            d="M 16 74 C 78 74, 108 38, 168 38 C 228 38, 252 74, 304 74"
            stroke="url(#oc-vel-b)"
            strokeWidth="2.2"
            strokeLinecap="round"
          />
          <path
            d="M 28 82 C 92 82, 122 54, 174 54 C 226 54, 248 82, 292 82"
            stroke="currentColor"
            strokeOpacity="0.18"
            strokeWidth="1.5"
            strokeLinecap="round"
          />
          {enabled && step === 4 && (
            <>
              <circle r="3.6" fill="var(--primary)">
                <animateMotion dur="2.6s" repeatCount="indefinite" path="M 8 66 C 64 66, 94 20, 160 20 C 226 20, 256 66, 312 66" />
              </circle>
              <circle r="2.8" fill="var(--oc-input-color)">
                <animateMotion dur="3.4s" begin="0.8s" repeatCount="indefinite" path="M 16 74 C 78 74, 108 38, 168 38 C 228 38, 252 74, 304 74" />
              </circle>
            </>
          )}
        </svg>
        <div className="oc-ob-engine-pill">
          <span className="dot" data-ready={hasRuntime} />
          <span>{hasRuntime ? t("1CatRT 已就绪", "1CatRT Ready") : "1CatRT · MTP / DFlash2"}</span>
        </div>
      </motion.div>

      {/* Step 7 Sculpted Precision Vault Ring (Fixed: upright self-drawing SVG checkmark!) */}
      <motion.div
        className="oc-ob-vault-emblem"
        data-locked={vaultLocked}
        animate={{
          opacity: step === 7 ? 1 : 0,
          scale: step === 7 ? 1 : 0.78,
        }}
        transition={spring}
        aria-hidden="true"
      >
        <svg className="oc-ob-vault-ring-svg" viewBox="0 0 112 112">
          <circle className="track" cx="56" cy="56" r="46" />
          <motion.circle
            className="arc"
            cx="56"
            cy="56"
            r="46"
            strokeDasharray={289.03}
            animate={{ strokeDashoffset: 289.03 * (1 - vaultProgress / 100) }}
            transition={spring}
          />
        </svg>
        <div className="oc-ob-vault-core">
          {vaultLocked ? (
            <svg className="oc-ob-check-svg" viewBox="0 0 36 36" fill="none">
              <motion.path
                d="M9.5 18.8 L15.4 24.6 L27 12.2"
                stroke="currentColor"
                strokeWidth="3.2"
                strokeLinecap="round"
                strokeLinejoin="round"
                initial={enabled ? { pathLength: 0 } : { pathLength: 1 }}
                animate={{ pathLength: step === 7 ? 1 : 0 }}
                transition={{ duration: 0.55, delay: 0.14, ease: TEXT_EASE }}
              />
            </svg>
          ) : (
            <Lock size={26} strokeWidth={1.9} />
          )}
        </div>
      </motion.div>

      {/* Master 1Cat Studio Emblem (Step 0 & Step 8, centered calmly) */}
      <motion.div
        className="oc-ob-master-emblem"
        animate={{
          opacity: showMasterEmblem ? (launchPhase === "reveal" ? 0 : 1) : 0,
          scale:
            launchPhase === "gather"
              ? 1.12
              : launchPhase === "reveal"
                ? 0.9
                : showMasterEmblem
                  ? 1
                  : 0.72,
        }}
        transition={launchPhase === "reveal" ? { duration: 0.36, ease: TEXT_EASE } : spring}
      >
        <img
          src="/onecat.jpg?v=20260907b"
          alt="1Cat Studio"
          draggable={false}
        />
      </motion.div>
    </motion.div>
  );
}

/* -------------------------------------------------------------------------- */
/* Main 9-Step Calm Flagship Onboarding Experience                            */
/* -------------------------------------------------------------------------- */
export function OnboardingExperience({
  replay = false,
  onPrewarmDestination,
  onRevealStart,
  onComplete,
  onCancelReplay,
}: {
  replay?: boolean;
  onPrewarmDestination?: (destination: OnboardingDestination) => void;
  onRevealStart?: () => void;
  onComplete: (destination: OnboardingDestination) => void;
  onCancelReplay?: () => void;
}) {
  const t = useText();
  const locale = useLocale();
  const { enabled: motionEnabled } = useInterfaceMotion();

  const totalSteps = 9;
  const [step, setStep] = useState(0);
  const [dir, setDir] = useState(1);
  const [helloIdx, setHelloIdx] = useState(0);
  const [theme, setTheme] = useState<ThemeChoice>(() => {
    const saved = localStorage.getItem("onecat_theme");
    return saved === "light" || saved === "dark" || saved === "system" ? saved : "system";
  });
  const [focusedModel, setFocusedModel] = useState(1);
  const [restoreOnBoot, setRestoreOnBoot] = useState(true);
  const [restoreTouched, setRestoreTouched] = useState(false);
  const { data: currentSettings } = useQuery<{ restore_model_on_boot?: boolean }>(
    replay ? "/api/settings" : null,
    0,
  );
  useEffect(() => {
    if (replay && currentSettings && !restoreTouched && typeof currentSettings.restore_model_on_boot === "boolean") {
      setRestoreOnBoot(currentSettings.restore_model_on_boot);
    }
  }, [replay, currentSettings, restoreTouched]);
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [destination, setDestination] = useState<OnboardingDestination>("/models");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const [launchPhase, setLaunchPhase] = useState<LaunchPhase>("idle");

  const { data: probe } = useQuery<OnboardingProbe>("/api/onboarding/probe");

  useEffect(() => {
    if (probe?.has_models) {
      setDestination("/models");
    }
  }, [probe?.has_models]);

  useEffect(() => {
    if (step !== 0 || !motionEnabled) return;
    const id = window.setInterval(() => {
      setHelloIdx((i) => (i + 1) % HELLO_WORDS.length);
    }, 2600);
    return () => window.clearInterval(id);
  }, [step, motionEnabled]);

  const isDark = resolveIsDark(theme);
  const gpus = probe?.gpu.gpus || [];
  const gpuSummary = useMemo(() => {
    if (!gpus.length) {
      return {
        headline: "",
        computeVramGb: 0,
        auxiliaryNoteZh: "",
        auxiliaryNoteEn: "",
      };
    }
    const map = new Map<
      string,
      { name: string; count: number; maxVramMib: number; totalVramMib: number }
    >();
    for (const g of gpus) {
      const name = (g.name || "GPU").trim();
      const vram = g.memory_total_mib || 0;
      const existing = map.get(name);
      if (existing) {
        existing.count += 1;
        existing.maxVramMib = Math.max(existing.maxVramMib, vram);
        existing.totalVramMib += vram;
      } else {
        map.set(name, { name, count: 1, maxVramMib: vram, totalVramMib: vram });
      }
    }
    const groups = [...map.values()].sort(
      (a, b) =>
        b.totalVramMib - a.totalVramMib ||
        b.maxVramMib - a.maxVramMib ||
        b.count - a.count,
    );
    const hasComputeGroup = groups.some((g) => g.maxVramMib >= 8192);
    const computeGroups = hasComputeGroup
      ? groups.filter((g) => g.maxVramMib >= 8192)
      : groups;
    const auxGroups = hasComputeGroup
      ? groups.filter((g) => g.maxVramMib < 8192)
      : [];
    const formatGroup = (g: { name: string; count: number }) =>
      g.count > 1 ? `${g.count}× ${g.name}` : g.name;
    const headline = computeGroups.map(formatGroup).join(" + ");
    const computeVramGb = Math.round(
      computeGroups.reduce((sum, g) => sum + g.totalVramMib, 0) / 1024,
    );
    const auxLabel = auxGroups
      .map((g) => {
        const gb = Math.round(g.maxVramMib / 1024);
        return `${formatGroup(g)}${gb > 0 ? ` (${gb}G)` : ""}`;
      })
      .join(" + ");
    return {
      headline,
      computeVramGb,
      auxiliaryNoteZh: auxLabel ? `另含 ${auxLabel}` : "",
      auxiliaryNoteEn: auxLabel ? `+ ${auxLabel}` : "",
    };
  }, [gpus]);
  const totalVramGb = gpuSummary.computeVramGb;

  const go = useCallback(
    (next: number) => {
      setError("");
      setDir(next >= step ? 1 : -1);
      setStep(Math.max(0, Math.min(totalSteps - 1, next)));
    },
    [step],
  );

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA") return;
      if (e.key === "Escape" && replay && onCancelReplay) {
        onCancelReplay();
      } else if (e.key === "ArrowRight" && step < 7) {
        go(step + 1);
      } else if (e.key === "ArrowLeft" && step > 0) {
        go(step - 1);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [step, replay, onCancelReplay, go]);

  function pickTheme(next: ThemeChoice, event: ReactMouseEvent<HTMLButtonElement>) {
    const commit = () => {
      setTheme(next);
      applyTheme(next);
      try {
        localStorage.setItem("onecat_theme", next);
      } catch {
        /* ignore */
      }
    };
    const doc = document as Document & {
      startViewTransition?: (cb: () => void) => { ready: Promise<void> };
    };
    if (motionEnabled && typeof doc.startViewTransition === "function") {
      const x = event.clientX || window.innerWidth / 2;
      const y = event.clientY || window.innerHeight / 2;
      const endRadius = Math.hypot(
        Math.max(x, window.innerWidth - x),
        Math.max(y, window.innerHeight - y),
      );
      const transition = doc.startViewTransition(commit);
      void transition.ready
        .then(() => {
          document.documentElement.animate(
            {
              clipPath: [
                `circle(0px at ${x}px ${y}px)`,
                `circle(${Math.ceil(endRadius)}px at ${x}px ${y}px)`,
              ],
            },
            {
              duration: 580,
              easing: "cubic-bezier(0.22, 1, 0.36, 1)",
              pseudoElement: "::view-transition-new(root)",
            },
          );
        })
        .catch(() => {});
    } else {
      commit();
    }
  }

  function advanceNext() {
    if (step === 7 && !replay) {
      if (password.length < 8) {
        setError(t("密码至少 8 位字符", "Minimum 8 characters"));
        return;
      }
      if (password !== confirmPassword) {
        setError(t("两次输入的密码不一致", "Passwords do not match"));
        return;
      }
    }
    if (step < totalSteps - 1) {
      go(step + 1);
    } else {
      void handleLaunch();
    }
  }

  async function handleLaunch() {
    if (submitting || launchPhase !== "idle") return;
    setError("");
    setSubmitting(true);
    try {
      if (replay) {
        const body: Record<string, unknown> = { theme, locale };
        if (restoreTouched) body.restore_model_on_boot = restoreOnBoot;
        await mutation("/api/settings", body, "PUT");
      } else {
        await mutation("/api/auth/setup", {
          password,
          theme,
          locale,
          restore_model_on_boot: restoreOnBoot,
        });
      }
      if (destination === "/models" && probe?.has_models) {
        try {
          sessionStorage.setItem("onecat:models-tab", JSON.stringify("local"));
        } catch {
          /* ignore */
        }
      }

      if (!motionEnabled) {
        onPrewarmDestination?.(destination);
        onRevealStart?.();
        onComplete(destination);
        return;
      }

      // Stage 1 (0–460ms): Gather emblem & dots cleanly while silently pre-navigating
      // the destination route behind the opaque OOBE layer so React finishes all mounting
      // BEFORE the reveal starts (zero dropped frames!).
      setLaunchPhase("gather");
      window.setTimeout(() => {
        onPrewarmDestination?.(destination);
      }, 90);

      // Stage 2 (460–1100ms): Main thread is idle & workspace is painted — fluid GPU reveal!
      window.setTimeout(() => {
        setLaunchPhase("reveal");
        onRevealStart?.();
      }, 460);

      window.setTimeout(() => {
        onComplete(destination);
      }, 1100);
    } catch (err) {
      setError((err as Error).message || t("初始化失败，请重试", "Setup failed"));
      setSubmitting(false);
    }
  }

  const score = passwordScore(password);
  const passwordReady = replay || (password.length >= 8 && password === confirmPassword);
  const vaultProgress = replay ? 100 : passwordReady ? 100 : score * 30;
  const aura = isDark ? STEP_AURAS_DARK[step] : STEP_AURAS_LIGHT[step];
  const isGatheringOrRevealing = launchPhase !== "idle";

  const primaryLabel =
    step === 0
      ? t("开始", "Continue")
      : step === totalSteps - 1
        ? t("进入 1Cat Studio", "Enter 1Cat Studio")
        : t("继续", "Continue");

  return (
    <motion.div
      className="oc-ob-root"
      animate={
        launchPhase === "reveal"
          ? { opacity: 0, scale: 1.04 }
          : { opacity: 1, scale: 1 }
      }
      transition={
        motionEnabled
          ? { duration: 0.62, ease: TEXT_EASE }
          : { duration: 0.08 }
      }
    >
      {/* Calm museum-grade ambient light field */}
      <div className="oc-ob-ambient" style={{ background: aura }} aria-hidden="true" />

      {/* Minimal top chrome */}
      <motion.header
        className="oc-ob-topbar"
        animate={isGatheringOrRevealing ? { opacity: 0, y: -8 } : { opacity: 1, y: 0 }}
        transition={{ duration: 0.28, ease: TEXT_EASE }}
      >
        <div className="oc-ob-wordmark">
          <span>1Cat Studio</span>
          {probe?.version && <small>{probe.version}</small>}
        </div>
        {replay && onCancelReplay && (
          <button
            type="button"
            className="oc-ob-exit"
            onClick={onCancelReplay}
            aria-label={t("退出引导", "Exit")}
          >
            <X size={15} />
          </button>
        )}
      </motion.header>

      {/* Unified Center Column */}
      <main className="oc-ob-center">
        <MorphingVisualTheater
          step={step}
          locale={locale}
          theme={theme}
          gpus={gpus}
          recommendedModels={probe?.recommended_models || []}
          focusedModel={focusedModel}
          onSelectModel={setFocusedModel}
          vaultProgress={vaultProgress}
          vaultLocked={passwordReady}
          launchPhase={launchPhase}
          hasRuntime={Boolean(probe?.has_runtime)}
        />

        <motion.div
          className="oc-ob-copy-stage"
          animate={isGatheringOrRevealing ? { opacity: 0, y: 14 } : { opacity: 1, y: 0 }}
          transition={{ duration: 0.3, ease: TEXT_EASE }}
        >
          <AnimatePresence mode="wait" custom={dir}>
            {step === 0 && (
              <motion.div
                key="copy-0"
                className="oc-ob-step-body"
                initial={{ opacity: 0, y: 12 }}
                animate={{ opacity: 1, y: 0 }}
                exit={{ opacity: 0, y: -10 }}
                transition={{ duration: 0.34, ease: TEXT_EASE }}
              >
                <div className="oc-ob-hello-wrap">
                  <AnimatePresence mode="wait">
                    <motion.h1
                      key={helloIdx}
                      className="oc-ob-hello-display"
                      initial={{ opacity: 0, y: 10 }}
                      animate={{ opacity: 1, y: 0 }}
                      exit={{ opacity: 0, y: -10 }}
                      transition={{ duration: 0.42, ease: TEXT_EASE }}
                    >
                      {HELLO_WORDS[helloIdx].word}
                    </motion.h1>
                  </AnimatePresence>
                </div>
                <p className="oc-ob-lead">
                  {t("1Cat Studio · 本地旗舰 AI 工作台", "1Cat Studio · Local AI Workbench")}
                </p>
              </motion.div>
            )}

            {step === 1 && (
              <motion.div
                key="copy-1"
                className="oc-ob-step-body"
                initial={{ opacity: 0, x: dir * 24 }}
                animate={{ opacity: 1, x: 0 }}
                exit={{ opacity: 0, x: dir * -24 }}
                transition={{ duration: 0.32, ease: TEXT_EASE }}
              >
                <h2>{t("选择语言", "Choose Language")}</h2>
                <p className="oc-ob-lead">{t("随时可在设置中更改", "Change anytime in Settings")}</p>
                <div className="oc-ob-choice-row" role="radiogroup" aria-label={t("语言", "Language")}>
                  {(
                    [
                      ["zh-CN", "简体中文"],
                      ["en", "English"],
                    ] as const
                  ).map(([code, label]) => (
                    <button
                      key={code}
                      type="button"
                      role="radio"
                      aria-checked={locale === code}
                      className="oc-ob-choice-pill"
                      data-active={locale === code}
                      onClick={() => void setLocale(code)}
                    >
                      {label}
                    </button>
                  ))}
                </div>
              </motion.div>
            )}

            {step === 2 && (
              <motion.div
                key="copy-2"
                className="oc-ob-step-body"
                initial={{ opacity: 0, x: dir * 24 }}
                animate={{ opacity: 1, x: 0 }}
                exit={{ opacity: 0, x: dir * -24 }}
                transition={{ duration: 0.32, ease: TEXT_EASE }}
              >
                <h2>{t("选择外观", "Choose Appearance")}</h2>
                <p className="oc-ob-lead">{t("日夜流转，静谧专注", "Crafted for light and dark")}</p>
                <div className="oc-ob-choice-row" role="radiogroup" aria-label={t("外观", "Appearance")}>
                  {(
                    [
                      ["light", t("浅色", "Light"), Sun],
                      ["dark", t("深色", "Dark"), Moon],
                      ["system", t("自动", "Auto"), Monitor],
                    ] as const
                  ).map(([id, label, Icon]) => (
                    <button
                      key={id}
                      type="button"
                      role="radio"
                      aria-checked={theme === id}
                      className="oc-ob-choice-pill"
                      data-active={theme === id}
                      onClick={(e) => pickTheme(id, e)}
                    >
                      <Icon size={15} />
                      <span>{label}</span>
                    </button>
                  ))}
                </div>
              </motion.div>
            )}

            {step === 3 && (
              <motion.div
                key="copy-3"
                className="oc-ob-step-body"
                initial={{ opacity: 0, x: dir * 24 }}
                animate={{ opacity: 1, x: 0 }}
                exit={{ opacity: 0, x: dir * -24 }}
                transition={{ duration: 0.32, ease: TEXT_EASE }}
              >
                <h2>
                  {gpuSummary.headline || t("本机硬件已就绪", "Hardware Detected")}
                </h2>
                <p className="oc-ob-lead">
                  {totalVramGb > 0 ? (
                    <>
                      <SpringNumber value={totalVramGb} /> GB {t("显存", "VRAM")}
                      {gpuSummary.auxiliaryNoteZh
                        ? ` · ${t(gpuSummary.auxiliaryNoteZh, gpuSummary.auxiliaryNoteEn)}`
                        : ""}
                      {probe?.gpu.driver ? ` · NVIDIA ${probe.gpu.driver}` : ""}
                      {probe ? ` · ${t("可用空间", "Free")} ${bytes(probe.disk_free_bytes)}` : ""}
                    </>
                  ) : (
                    t("支持单卡与多卡并行推理", "Ready for local inference")
                  )}
                </p>
              </motion.div>
            )}

            {step === 4 && (
              <motion.div
                key="copy-4"
                className="oc-ob-step-body"
                initial={{ opacity: 0, x: dir * 24 }}
                animate={{ opacity: 1, x: 0 }}
                exit={{ opacity: 0, x: dir * -24 }}
                transition={{ duration: 0.32, ease: TEXT_EASE }}
              >
                <h2>{t("零参数原生加速", "Zero-Config Acceleration")}</h2>
                <p className="oc-ob-lead">
                  {t(
                    "内置 1CatRT，自动调优并行策略与投机解码",
                    "1CatRT automatically tunes parallelism and speculative decoding",
                  )}
                </p>
              </motion.div>
            )}

            {step === 5 && (
              <motion.div
                key="copy-5"
                className="oc-ob-step-body"
                initial={{ opacity: 0, x: dir * 24 }}
                animate={{ opacity: 1, x: 0 }}
                exit={{ opacity: 0, x: dir * -24 }}
                transition={{ duration: 0.32, ease: TEXT_EASE }}
              >
                <h2>
                  {probe?.matched_models_count
                    ? t(`甄选 ${probe.matched_models_count} 款适配模型`, `${probe.matched_models_count} Verified Models`)
                    : t("精选验证模型库", "Verified Model Library")}
                </h2>
                <p className="oc-ob-lead">
                  {t("点击上方卡片切换预览，一键下载即刻运行", "Tap a card above to preview · one-click launch")}
                </p>
              </motion.div>
            )}

            {step === 6 && (
              <motion.div
                key="copy-6"
                className="oc-ob-step-body"
                initial={{ opacity: 0, x: dir * 24 }}
                animate={{ opacity: 1, x: 0 }}
                exit={{ opacity: 0, x: dir * -24 }}
                transition={{ duration: 0.32, ease: TEXT_EASE }}
              >
                <h2>{t("内置 DeepSeek Harness Agent", "Built-in Coding Agent")}</h2>
                <p className="oc-ob-lead">
                  {t("本地自主编程、文件修改与实时 HTML 预览", "Autonomous local coding with live HTML preview")}
                </p>
                <label className="oc-ob-inline-switch">
                  <span>{t("开机自动恢复上次运行的模型", "Restore last active model on boot")}</span>
                  <Switch
                    checked={restoreOnBoot}
                    onCheckedChange={(v) => {
                      setRestoreOnBoot(v);
                      setRestoreTouched(true);
                    }}
                  />
                </label>
              </motion.div>
            )}

            {step === 7 && (
              <motion.div
                key="copy-7"
                className="oc-ob-step-body"
                initial={{ opacity: 0, x: dir * 24 }}
                animate={{ opacity: 1, x: 0 }}
                exit={{ opacity: 0, x: dir * -24 }}
                transition={{ duration: 0.32, ease: TEXT_EASE }}
              >
                <h2>
                  {replay
                    ? t("安全守护已开启", "Vault Protected")
                    : t("设定管理员密码", "Create Admin Password")}
                </h2>
                {replay ? (
                  <p className="oc-ob-lead">
                    {t("预览模式不修改现有密码，可直接继续", "Preview keeps your current password intact")}
                  </p>
                ) : (
                  <form
                    className="oc-ob-pw-form"
                    onSubmit={(e) => {
                      e.preventDefault();
                      advanceNext();
                    }}
                  >
                    <div className="oc-ob-pw-field">
                      <Input
                        type={showPassword ? "text" : "password"}
                        value={password}
                        onChange={(e) => {
                          setPassword(e.target.value);
                          setError("");
                        }}
                        placeholder={t("管理员密码（至少 8 位）", "Password (min. 8 characters)")}
                        minLength={8}
                        maxLength={256}
                        autoComplete="new-password"
                        autoFocus
                        required
                      />
                      <button
                        type="button"
                        className="oc-ob-pw-eye"
                        aria-label={showPassword ? t("隐藏", "Hide") : t("显示", "Show")}
                        onClick={() => setShowPassword((v) => !v)}
                      >
                        {showPassword ? <EyeOff size={15} /> : <Eye size={15} />}
                      </button>
                    </div>
                    <Input
                      type={showPassword ? "text" : "password"}
                      value={confirmPassword}
                      onChange={(e) => {
                        setConfirmPassword(e.target.value);
                        setError("");
                      }}
                      placeholder={t("再次输入确认", "Confirm password")}
                      minLength={8}
                      maxLength={256}
                      autoComplete="new-password"
                      required
                    />
                    <ErrorNotice error={error} />
                  </form>
                )}
              </motion.div>
            )}

            {step === 8 && (
              <motion.div
                key="copy-8"
                className="oc-ob-step-body"
                initial={{ opacity: 0, x: dir * 24 }}
                animate={{ opacity: 1, x: 0 }}
                exit={{ opacity: 0, x: dir * -24 }}
                transition={{ duration: 0.32, ease: TEXT_EASE }}
              >
                <h2>{t("一切就绪", "You're All Set")}</h2>
                <p className="oc-ob-lead">
                  {probe?.has_models
                    ? t(
                        `已检测到 ${probe.models_count || ""} 款预装模型${probe.has_runtime ? "与原生运行环境" : ""}，进入模型库即可一键加载使用`,
                        `${probe.models_count || ""} preloaded model(s) ready — open Models to load right away`,
                      )
                    : t("选择首个入口，开始你的本地 AI 体验", "Choose where to begin")}
                </p>
                <div className="oc-ob-choice-row" role="radiogroup" aria-label={t("首屏入口", "Destination")}>
                  <button
                    type="button"
                    role="radio"
                    aria-checked={destination === "/models"}
                    className="oc-ob-choice-pill"
                    data-active={destination === "/models"}
                    onClick={() => setDestination("/models")}
                  >
                    <Boxes size={15} />
                    <span>{t("模型库", "Models")}</span>
                  </button>
                  <button
                    type="button"
                    role="radio"
                    aria-checked={destination === "/chat"}
                    className="oc-ob-choice-pill"
                    data-active={destination === "/chat"}
                    onClick={() => setDestination("/chat")}
                  >
                    <MessageSquare size={15} />
                    <span>{t("工作台", "Workspace")}</span>
                  </button>
                </div>
                <ErrorNotice error={error} />
              </motion.div>
            )}
          </AnimatePresence>
        </motion.div>
      </main>

      {/* Fixed-Baseline Calm Footer */}
      <motion.footer
        className="oc-ob-footer"
        animate={isGatheringOrRevealing ? { opacity: 0, y: 14 } : { opacity: 1, y: 0 }}
        transition={{ duration: 0.26, ease: TEXT_EASE }}
      >
        <div className="oc-ob-footer-left">
          {step > 0 && (
            <button
              type="button"
              className="oc-ob-back-btn"
              disabled={submitting}
              onClick={() => go(step - 1)}
            >
              <ArrowLeft size={15} />
              <span>{t("上一步", "Back")}</span>
            </button>
          )}
        </div>

        <div className="oc-ob-dots" role="tablist" aria-label={t("进度", "Progress")}>
          {Array.from({ length: totalSteps }, (_, idx) => {
            const active = idx === step;
            const clickable = idx < step || replay;
            return (
              <button
                key={idx}
                type="button"
                role="tab"
                aria-selected={active}
                aria-label={`${idx + 1} / ${totalSteps}`}
                className="oc-ob-dot"
                data-state={active ? "active" : idx < step ? "done" : "upcoming"}
                disabled={!clickable && !active}
                onClick={() => {
                  if (clickable && idx !== step) go(idx);
                }}
              />
            );
          })}
        </div>

        <div className="oc-ob-footer-right">
          <button
            type="button"
            className="oc-ob-next-btn"
            data-final={step === totalSteps - 1}
            disabled={submitting}
            onClick={advanceNext}
          >
            {submitting ? (
              <LoaderCircle size={16} className="animate-spin" />
            ) : (
              <>
                <span>{primaryLabel}</span>
                <ArrowRight size={15} />
              </>
            )}
          </button>
        </div>
      </motion.footer>
    </motion.div>
  );
}

/* -------------------------------------------------------------------------- */
/* Clean, Unjanky macOS/iOS Fluid Veil for Fresh Install Reveal               */
/* -------------------------------------------------------------------------- */
export function CeremonialLaunchCurtain({
  active,
  onDone,
}: {
  active: boolean;
  onDone: () => void;
}) {
  const { enabled } = useInterfaceMotion();

  useEffect(() => {
    if (!active) return;
    const total = enabled ? 780 : 80;
    const timer = window.setTimeout(onDone, total);
    return () => window.clearTimeout(timer);
  }, [active, enabled, onDone]);

  return (
    <AnimatePresence>
      {active && (
        <motion.div
          className="oc-ob-veil"
          aria-hidden="true"
          initial={{ opacity: 0.96 }}
          animate={{ opacity: 0 }}
          exit={{ opacity: 0 }}
          transition={
            enabled
              ? { duration: 0.7, ease: TEXT_EASE }
              : { duration: 0.08 }
          }
        />
      )}
    </AnimatePresence>
  );
}
