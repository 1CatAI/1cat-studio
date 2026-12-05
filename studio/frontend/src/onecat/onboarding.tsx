// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import {
  useCallback,
  useEffect,
  useMemo,
  useState,
  type MouseEvent as ReactMouseEvent,
} from "react";
import { AnimatePresence, motion } from "motion/react";
import {
  ArrowLeft,
  ArrowRight,
  Boxes,
  Check,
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
  matched_models_count: number;
  recommended_models: ProbeModel[];
};

type ThemeChoice = "light" | "dark" | "system";

/* Critically-damped flagship physics (Apple / ColorOS Fluid Flow: smooth, zero jitter) */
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
/* Continuous Morphing Visual Theater (Persistent Objects across all 9 Steps) */
/* Inspired by Telegram morphing hero + Apple macOS/iOS Setup Assistant       */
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

function computeTilePoses(
  step: number,
  gpuCount: number,
  focusedModel: number,
  locale: string,
  theme: ThemeChoice,
): [ActorPose, ActorPose, ActorPose, ActorPose] {
  const n = Math.max(1, Math.min(4, gpuCount || 4));
  switch (step) {
    case 0: // 你好: 4 petals nested cleanly behind the centered emblem
      return [
        { x: -16, y: -14, width: 64, height: 64, borderRadius: 22, rotate: -6, scale: 0.92, opacity: 0.28 },
        { x: 16, y: -14, width: 64, height: 64, borderRadius: 22, rotate: 6, scale: 0.92, opacity: 0.28 },
        { x: -16, y: 14, width: 64, height: 64, borderRadius: 22, rotate: 6, scale: 0.92, opacity: 0.22 },
        { x: 16, y: 14, width: 64, height: 64, borderRadius: 22, rotate: -6, scale: 0.92, opacity: 0.22 },
      ];
    case 1: {
      // 语言: Two sculptural typographic medallions ("中" & "En") + soft orbital rings
      const isZh = locale === "zh-CN";
      return [
        {
          x: isZh ? -38 : 48,
          y: isZh ? -4 : 10,
          width: isZh ? 96 : 74,
          height: isZh ? 96 : 74,
          borderRadius: 28,
          rotate: isZh ? -3 : 6,
          scale: isZh ? 1 : 0.9,
          opacity: isZh ? 1 : 0.65,
        },
        {
          x: isZh ? 48 : -38,
          y: isZh ? 10 : -4,
          width: isZh ? 74 : 96,
          height: isZh ? 74 : 96,
          borderRadius: 28,
          rotate: isZh ? 6 : -3,
          scale: isZh ? 0.9 : 1,
          opacity: isZh ? 0.65 : 1,
        },
        { x: 0, y: 0, width: 174, height: 174, borderRadius: 999, rotate: isZh ? 0 : 45, scale: 1, opacity: 0.24 },
        { x: 0, y: 0, width: 122, height: 174, borderRadius: 999, rotate: isZh ? -14 : 14, scale: 1, opacity: 0.2 },
      ];
    }
    case 2: {
      // 外观: Sculptural miniature macOS window + celestial sun/moon dial
      const orbX = theme === "light" ? -64 : theme === "dark" ? 64 : 0;
      const orbY = theme === "system" ? -74 : -68;
      return [
        // Main desktop window canvas
        { x: 0, y: 14, width: 236, height: 146, borderRadius: 20, rotate: 0, scale: 1, opacity: 1 },
        // Left sidebar inside preview
        { x: -86, y: 14, width: 48, height: 128, borderRadius: 12, rotate: 0, scale: 1, opacity: 0.94 },
        // Right accent preview card inside desktop
        { x: 30, y: 20, width: 146, height: 84, borderRadius: 13, rotate: 0, scale: 1, opacity: 0.92 },
        // Celestial sun / moon / eclipse orb floating above
        { x: orbX, y: orbY, width: 42, height: 42, borderRadius: 999, rotate: theme === "dark" ? -24 : 0, scale: 1, opacity: 1 },
      ];
    }
    case 3: {
      // 本地显卡: Precision Apple-Silicon-style GPU dies arranged symmetrically
      const slotW = n <= 2 ? 104 : 84;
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
          height: 112,
          borderRadius: 18,
          rotate: 0,
          scale: 1,
          opacity: 1,
        };
      }) as [ActorPose, ActorPose, ActorPose, ActorPose];
    }
    case 4: {
      // 原生加速: The 4 GPU dies dock neatly underneath as precision engine pillars while smooth velocity curves glide above
      return [
        { x: -96, y: 58, width: 54, height: 26, borderRadius: 9, rotate: 0, scale: 1, opacity: 0.9 },
        { x: -32, y: 58, width: 54, height: 26, borderRadius: 9, rotate: 0, scale: 1, opacity: 0.9 },
        { x: 32, y: 58, width: 54, height: 26, borderRadius: 9, rotate: 0, scale: 1, opacity: 0.9 },
        { x: 96, y: 58, width: 54, height: 26, borderRadius: 9, rotate: 0, scale: 1, opacity: 0.9 },
      ];
    }
    case 5: {
      // 旗舰模型: 3 editorial CoverFlow cards fanning out smoothly; focused model glides center-front!
      const positions = [
        { x: -102, y: 12, width: 128, height: 152, borderRadius: 20, rotate: -7, scale: 0.9, opacity: 0.78 },
        { x: 0, y: -2, width: 148, height: 168, borderRadius: 22, rotate: 0, scale: 1, opacity: 1 },
        { x: 102, y: 12, width: 128, height: 152, borderRadius: 20, rotate: 7, scale: 0.9, opacity: 0.78 },
      ];
      // Map card index -> slot so focusedModel always takes center slot (1)
      const order = [0, 1, 2].map((cardIdx) => {
        if (cardIdx === focusedModel) return 1;
        if (cardIdx === (focusedModel + 2) % 3) return 0;
        return 2;
      });
      return [
        positions[order[0]],
        positions[order[1]],
        positions[order[2]],
        { x: 0, y: 78, width: 160, height: 8, borderRadius: 99, rotate: 0, scale: 0.9, opacity: 0.16 },
      ];
    }
    case 6: // 内置 Agent: Clean dual-pane code + live preview workbench
      return [
        // Left code editor pane
        { x: -70, y: 4, width: 128, height: 148, borderRadius: 18, rotate: -1, scale: 1, opacity: 1 },
        // Right live HTML preview pane
        { x: 70, y: 4, width: 128, height: 148, borderRadius: 18, rotate: 1, scale: 1, opacity: 1 },
        // Floating connector pill between code & preview
        { x: 0, y: 4, width: 32, height: 32, borderRadius: 999, rotate: 0, scale: 1, opacity: 1 },
        // Bottom status capsule
        { x: 0, y: 92, width: 164, height: 12, borderRadius: 99, rotate: 0, scale: 1, opacity: 0.35 },
      ];
    case 7: // 安全密钥: Fold cleanly into a centered matte vault pedestal behind the lock ring
      return [
        { x: 0, y: 2, width: 132, height: 132, borderRadius: 36, rotate: 0, scale: 1, opacity: 1 },
        { x: 0, y: 2, width: 168, height: 168, borderRadius: 999, rotate: 0, scale: 1, opacity: 0.22 },
        { x: 0, y: 2, width: 102, height: 102, borderRadius: 28, rotate: 45, scale: 0.92, opacity: 0.12 },
        { x: 0, y: 2, width: 48, height: 48, borderRadius: 16, rotate: 0, scale: 0.8, opacity: 0 },
      ];
    default: // Step 8 (准备就绪): Reunite symmetrically around the master 1Cat emblem!
      return [
        { x: -78, y: -32, width: 12, height: 12, borderRadius: 999, rotate: 0, scale: 1, opacity: 0.72 },
        { x: 78, y: -32, width: 12, height: 12, borderRadius: 999, rotate: 0, scale: 1, opacity: 0.72 },
        { x: -64, y: 42, width: 10, height: 10, borderRadius: 999, rotate: 0, scale: 1, opacity: 0.55 },
        { x: 64, y: 42, width: 10, height: 10, borderRadius: 999, rotate: 0, scale: 1, opacity: 0.55 },
      ];
  }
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
  launching,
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
  launching: boolean;
  hasRuntime: boolean;
}) {
  const t = useText();
  const { enabled } = useInterfaceMotion();
  const spring = enabled ? MORPH_SPRING : { duration: 0 };

  const gpuDisplay = useMemo<ProbeGpu[]>(() => {
    if (gpus.length) return gpus.slice(0, 4);
    return [
      { index: 0, name: "GPU 0", memory_total_mib: 32768 },
      { index: 1, name: "GPU 1", memory_total_mib: 32768 },
    ];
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

  const poses = computeTilePoses(step, gpuDisplay.length, focusedModel, locale, theme);
  const showMasterEmblem = step === 0 || step === 8;

  return (
    <motion.div
      className="oc-ob-theater"
      animate={launching ? { scale: 1.06, y: 24 } : { scale: 1, y: 0 }}
      transition={spring}
    >
      {/* Subtle architectural concentric guide ring */}
      <motion.div
        className="oc-ob-guide-ring"
        animate={{
          scale: step === 0 || step === 8 ? 1 : step === 1 ? 1.08 : 0.94,
          opacity: launching ? 0 : step === 0 || step === 8 || step === 1 ? 0.65 : 0.25,
        }}
        transition={spring}
        aria-hidden="true"
      />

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
          (step === 1 && locale === "zh-CN") ||
          (step === 5 && focusedModel === 0)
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
        {step === 3 && gpuDisplay[0] && (
          <div className="oc-ob-die-content">
            <span className="oc-ob-die-tag">GPU {gpuDisplay[0].index}</span>
            <strong>
              {gpuDisplay[0].memory_total_mib
                ? `${Math.round(gpuDisplay[0].memory_total_mib / 1024)}G`
                : "GPU"}
            </strong>
            <i className="oc-ob-die-dot" />
          </div>
        )}
        {step === 5 && (
          <div className="oc-ob-cover oc-ob-cover-0">
            <span className="oc-ob-cover-fam">{modelCards[0].family}</span>
            <strong>{modelCards[0].name}</strong>
            <small>{modelCards[0].bytes ? bytes(modelCards[0].bytes) : modelCards[0].quantization || "NVFP4"}</small>
          </div>
        )}
        {step === 6 && (
          <div className="oc-ob-code-mock">
            <div className="oc-ob-win-dots"><i /><i /><i /></div>
            <div className="oc-ob-code-lines">
              <span style={{ width: "68%" }} className="accent" />
              <span style={{ width: "86%" }} />
              <span style={{ width: "54%" }} />
              <span style={{ width: "78%" }} className="cool" />
              <span style={{ width: "62%" }} />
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
          (step === 1 && locale === "en") ||
          (step === 5 && focusedModel === 1)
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
            <span />
            <span />
            <span />
          </div>
        )}
        {step === 3 && gpuDisplay[1] && (
          <div className="oc-ob-die-content">
            <span className="oc-ob-die-tag">GPU {gpuDisplay[1].index}</span>
            <strong>
              {gpuDisplay[1].memory_total_mib
                ? `${Math.round(gpuDisplay[1].memory_total_mib / 1024)}G`
                : "GPU"}
            </strong>
            <i className="oc-ob-die-dot" />
          </div>
        )}
        {step === 5 && (
          <div className="oc-ob-cover oc-ob-cover-1">
            <span className="oc-ob-cover-fam">{modelCards[1].family}</span>
            <strong>{modelCards[1].name}</strong>
            <small>{modelCards[1].bytes ? bytes(modelCards[1].bytes) : modelCards[1].quantization || "NVFP4"}</small>
          </div>
        )}
        {step === 6 && (
          <div className="oc-ob-preview-mock">
            <div className="oc-ob-preview-hero" />
            <div className="oc-ob-preview-grid">
              <span />
              <span />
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
            <div className="chips">
              <i className="primary" />
              <i />
            </div>
          </div>
        )}
        {step === 3 && gpuDisplay[2] && (
          <div className="oc-ob-die-content">
            <span className="oc-ob-die-tag">GPU {gpuDisplay[2].index}</span>
            <strong>
              {gpuDisplay[2].memory_total_mib
                ? `${Math.round(gpuDisplay[2].memory_total_mib / 1024)}G`
                : "GPU"}
            </strong>
            <i className="oc-ob-die-dot" />
          </div>
        )}
        {step === 5 && (
          <div className="oc-ob-cover oc-ob-cover-2">
            <span className="oc-ob-cover-fam">{modelCards[2].family}</span>
            <strong>{modelCards[2].name}</strong>
            <small>{modelCards[2].bytes ? bytes(modelCards[2].bytes) : modelCards[2].quantization || "NVFP4"}</small>
          </div>
        )}
        {step === 6 && <ArrowRight size={14} />}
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
          <span className="oc-ob-celestial-icon">
            {theme === "dark" ? (
              <Moon size={18} />
            ) : theme === "light" ? (
              <Sun size={18} />
            ) : (
              <Monitor size={17} />
            )}
          </span>
        )}
        {step === 3 && gpuDisplay[3] && (
          <div className="oc-ob-die-content">
            <span className="oc-ob-die-tag">GPU {gpuDisplay[3].index}</span>
            <strong>
              {gpuDisplay[3].memory_total_mib
                ? `${Math.round(gpuDisplay[3].memory_total_mib / 1024)}G`
                : "GPU"}
            </strong>
            <i className="oc-ob-die-dot" />
          </div>
        )}
      </motion.div>

      {/* Step 3 Hairline Interconnect Trace */}
      <motion.div
        className="oc-ob-interconnect-line"
        animate={{
          opacity: step === 3 && gpuDisplay.length >= 2 ? 1 : 0,
          scaleX: step === 3 && gpuDisplay.length >= 2 ? 1 : 0.4,
        }}
        transition={spring}
        aria-hidden="true"
      />

      {/* Step 4 Fluid Velocity Curves (Prefill / Decode / MTP4) */}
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
              <stop offset="30%" stopColor="var(--primary)" stopOpacity="0.92" />
              <stop offset="75%" stopColor="#ff9a52" stopOpacity="0.9" />
              <stop offset="100%" stopColor="#ff9a52" stopOpacity="0" />
            </linearGradient>
            <linearGradient id="oc-vel-b" x1="0%" y1="0%" x2="100%" y2="0%">
              <stop offset="0%" stopColor="var(--oc-input-color)" stopOpacity="0" />
              <stop offset="35%" stopColor="var(--oc-input-color)" stopOpacity="0.82" />
              <stop offset="80%" stopColor="var(--oc-input-color)" stopOpacity="0.4" />
              <stop offset="100%" stopColor="var(--oc-input-color)" stopOpacity="0" />
            </linearGradient>
          </defs>
          <path
            className="oc-ob-wave-a"
            d="M 8 66 C 64 66, 94 22, 160 22 C 226 22, 256 66, 312 66"
            stroke="url(#oc-vel-a)"
            strokeWidth="3"
            strokeLinecap="round"
          />
          <path
            className="oc-ob-wave-b"
            d="M 16 74 C 78 74, 108 38, 168 38 C 228 38, 252 74, 304 74"
            stroke="url(#oc-vel-b)"
            strokeWidth="2.2"
            strokeLinecap="round"
          />
          <path
            className="oc-ob-wave-c"
            d="M 28 82 C 92 82, 122 54, 174 54 C 226 54, 248 82, 292 82"
            stroke="currentColor"
            strokeOpacity="0.22"
            strokeWidth="1.6"
            strokeLinecap="round"
          />
        </svg>
        <div className="oc-ob-engine-pill">
          <span className="dot" data-ready={hasRuntime} />
          <span>{hasRuntime ? t("1Cat-vLLM 已就绪", "1Cat-vLLM Ready") : "1Cat-vLLM · MTP4 / DFlash2"}</span>
        </div>
      </motion.div>

      {/* Step 7 Sculpted Precision Vault Ring */}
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
        <svg viewBox="0 0 112 112">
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
          {vaultLocked ? <Check size={28} strokeWidth={2.4} /> : <Lock size={25} strokeWidth={1.9} />}
        </div>
      </motion.div>

      {/* Master 1Cat Studio Emblem (Step 0 & Step 8, smoothly scales into exit) */}
      <motion.div
        className="oc-ob-master-emblem"
        animate={{
          opacity: showMasterEmblem ? 1 : 0,
          scale: launching ? 1.12 : showMasterEmblem ? 1 : 0.72,
        }}
        transition={spring}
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
  onLaunchingStart,
  onComplete,
  onCancelReplay,
}: {
  replay?: boolean;
  onLaunchingStart?: (destination: OnboardingDestination) => void;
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
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [destination, setDestination] = useState<OnboardingDestination>("/models");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const [launching, setLaunching] = useState(false);

  const { data: probe } = useQuery<OnboardingProbe>("/api/onboarding/probe");

  useEffect(() => {
    if (probe?.has_models) {
      setDestination("/chat");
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
  const totalVramGb = useMemo(
    () => Math.round(gpus.reduce((sum, g) => sum + (g.memory_total_mib || 0), 0) / 1024),
    [gpus],
  );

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
    if (submitting || launching) return;
    setError("");
    setSubmitting(true);
    try {
      if (replay) {
        await mutation(
          "/api/settings",
          { theme, locale, restore_model_on_boot: restoreOnBoot },
          "PUT",
        );
      } else {
        await mutation("/api/auth/setup", {
          password,
          theme,
          locale,
          restore_model_on_boot: restoreOnBoot,
        });
      }
      setLaunching(true);
      onLaunchingStart?.(destination);
      const delay = motionEnabled ? 540 : 40;
      window.setTimeout(() => {
        onComplete(destination);
      }, delay);
    } catch (err) {
      setError((err as Error).message || t("初始化失败，请重试", "Setup failed"));
      setSubmitting(false);
    }
  }

  const score = passwordScore(password);
  const passwordReady = replay || (password.length >= 8 && password === confirmPassword);
  const vaultProgress = replay ? 100 : passwordReady ? 100 : score * 30;
  const aura = isDark ? STEP_AURAS_DARK[step] : STEP_AURAS_LIGHT[step];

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
        launching
          ? { opacity: 0, scale: 1.05 }
          : { opacity: 1, scale: 1 }
      }
      transition={
        motionEnabled
          ? { duration: 0.56, ease: TEXT_EASE }
          : { duration: 0.08 }
      }
    >
      {/* Calm museum-grade ambient light field (smooth color shift per step, zero jitter) */}
      <div className="oc-ob-ambient" style={{ background: aura }} aria-hidden="true" />

      {/* Minimal top chrome */}
      <header className="oc-ob-topbar">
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
      </header>

      {/* Unified Center Column: Persistent Morphing Theater + Minimal Copy + Controls */}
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
          launching={launching}
          hasRuntime={Boolean(probe?.has_runtime)}
        />

        <motion.div
          className="oc-ob-copy-stage"
          animate={launching ? { opacity: 0, y: 12 } : { opacity: 1, y: 0 }}
          transition={{ duration: 0.28, ease: TEXT_EASE }}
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
                  {gpus.length
                    ? `${gpus.length}× ${gpus[0].name}`
                    : t("本机硬件已就绪", "Hardware Detected")}
                </h2>
                <p className="oc-ob-lead">
                  {totalVramGb > 0 ? (
                    <>
                      <SpringNumber value={totalVramGb} /> GB {t("显存", "VRAM")}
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
                    "内置 1Cat-vLLM，自动调优并行策略与投机解码",
                    "1Cat-vLLM automatically tunes parallelism and speculative decoding",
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
                  <Switch checked={restoreOnBoot} onCheckedChange={setRestoreOnBoot} />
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
                  {t("选择首个入口，开始你的本地 AI 体验", "Choose where to begin")}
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

      {/* Fixed-Baseline Calm Footer: cursor stays anchored on Continue as you click through! */}
      <motion.footer
        className="oc-ob-footer"
        animate={launching ? { opacity: 0, y: 14 } : { opacity: 1, y: 0 }}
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
/* Clean, Unjanky macOS/iOS Fluid Veil (Zero blur filters, Zero neon rings)   */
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
          initial={{ opacity: 0.92 }}
          animate={{ opacity: 0 }}
          exit={{ opacity: 0 }}
          transition={
            enabled
              ? { duration: 0.72, ease: TEXT_EASE }
              : { duration: 0.08 }
          }
        />
      )}
    </AnimatePresence>
  );
}
