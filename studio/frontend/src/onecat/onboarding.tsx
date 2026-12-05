// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent as ReactMouseEvent,
} from "react";
import { AnimatePresence, motion } from "motion/react";
import {
  ArrowLeft,
  ArrowRight,
  Boxes,
  Check,
  Cpu,
  Eye,
  EyeOff,
  HardDrive,
  LoaderCircle,
  MessageSquare,
  Monitor,
  Moon,
  ShieldCheck,
  Sparkles,
  Sun,
  Volume2,
  VolumeX,
  X,
  Zap,
} from "lucide-react";
import { Button, Input, Switch } from "@/onecat/ui";
import { setLocale, useLocale } from "@/onecat/locale";
import { mutation, useQuery } from "./api";
import { bytes, ErrorNotice, Field, useText } from "./common";
import { SPRING, SpringNumber, useInterfaceMotion } from "./motion";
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

const GREETINGS = [
  { text: "你好", sub: "1Cat Studio · 本地旗舰 AI 推理工作台" },
  { text: "Hello", sub: "1Cat Studio · Flagship Local AI Workspace" },
  { text: "算力觉醒", sub: "零参数加速 · 原生高刷流体体验" },
] as const;

type ThemeChoice = "light" | "dark" | "system";

function resolveIsDark(choice: ThemeChoice): boolean {
  if (choice === "dark") return true;
  if (choice === "light") return false;
  return (
    typeof window !== "undefined" &&
    window.matchMedia("(prefers-color-scheme: dark)").matches
  );
}

/* -------------------------------------------------------------------------- */
/* Procedural Crystalline Micro-Audio Engine (Zero external assets)           */
/* -------------------------------------------------------------------------- */
let sharedAudioCtx: AudioContext | null = null;

function getAudioContext(): AudioContext | null {
  if (typeof window === "undefined") return null;
  const Ctor =
    window.AudioContext ||
    (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
  if (!Ctor) return null;
  if (!sharedAudioCtx) {
    try {
      sharedAudioCtx = new Ctor();
    } catch {
      return null;
    }
  }
  if (sharedAudioCtx.state === "suspended") {
    void sharedAudioCtx.resume().catch(() => {});
  }
  return sharedAudioCtx;
}

function playTone(
  ctx: AudioContext,
  freq: number,
  startOffset: number,
  duration: number,
  peakGain: number,
  type: OscillatorType = "sine",
) {
  const now = ctx.currentTime + startOffset;
  const osc = ctx.createOscillator();
  const gain = ctx.createGain();
  osc.type = type;
  osc.frequency.setValueAtTime(freq, now);
  gain.gain.setValueAtTime(0.0001, now);
  gain.gain.linearRampToValueAtTime(peakGain, now + 0.018);
  gain.gain.exponentialRampToValueAtTime(0.0001, now + duration);
  osc.connect(gain);
  gain.connect(ctx.destination);
  osc.start(now);
  osc.stop(now + duration + 0.02);
}

function playChime(kind: "step" | "select" | "ignite" | "launch", muted: boolean, index = 0) {
  if (muted) return;
  const ctx = getAudioContext();
  if (!ctx) return;
  try {
    if (kind === "select") {
      playTone(ctx, 698.46, 0, 0.11, 0.024, "sine");
      playTone(ctx, 1046.5, 0.02, 0.14, 0.014, "triangle");
    } else if (kind === "step") {
      playTone(ctx, 523.25, 0, 0.18, 0.028, "sine");
      playTone(ctx, 783.99, 0.045, 0.24, 0.02, "sine");
    } else if (kind === "ignite") {
      const pentatonic = [523.25, 587.33, 659.25, 783.99, 880, 1046.5];
      const f = pentatonic[index % pentatonic.length];
      playTone(ctx, f, 0, 0.22, 0.022, "sine");
      playTone(ctx, f * 2, 0.015, 0.16, 0.009, "triangle");
    } else if (kind === "launch") {
      // Flagship airy Cmaj9 shimmer chord
      const chord = [261.63, 392.0, 493.88, 587.33, 659.25, 1046.5];
      chord.forEach((f, i) => {
        playTone(ctx, f, i * 0.042, 1.15 - i * 0.06, i === 0 ? 0.032 : 0.022, "sine");
      });
    }
  } catch {
    /* Audio is purely decorative */
  }
}

/* -------------------------------------------------------------------------- */
/* Pointer-tracking Specular Glass Helper                                     */
/* -------------------------------------------------------------------------- */
function handleGlassPointerMove(e: ReactMouseEvent<HTMLElement>) {
  const el = e.currentTarget;
  const rect = el.getBoundingClientRect();
  const x = ((e.clientX - rect.left) / Math.max(rect.width, 1)) * 100;
  const y = ((e.clientY - rect.top) / Math.max(rect.height, 1)) * 100;
  el.style.setProperty("--mx", `${x.toFixed(1)}%`);
  el.style.setProperty("--my", `${y.toFixed(1)}%`);
}

/* -------------------------------------------------------------------------- */
/* Multi-Layered Luminous Optical Engine Canvas (120Hz/240Hz Native)          */
/* -------------------------------------------------------------------------- */
type Particle = {
  x: number;
  y: number;
  vx: number;
  vy: number;
  size: number;
  alpha: number;
  hueShift: number;
  phase: number;
};

function LuminousEngineCanvas({
  dark,
  step,
  launching,
}: {
  dark: boolean;
  step: number;
  launching: boolean;
}) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const { enabled } = useInterfaceMotion();
  const darkRef = useRef(dark);
  const stepRef = useRef(step);
  const launchRef = useRef(launching);
  darkRef.current = dark;
  stepRef.current = step;
  launchRef.current = launching;

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    let raf = 0;
    let width = 0;
    let height = 0;
    let dpr = 1;
    let darkMix = darkRef.current ? 1 : 0;
    let warpMix = 0;
    let ptrX = 0.5;
    let ptrY = 0.45;
    let targetX = 0.5;
    let targetY = 0.45;
    let lastTs = performance.now();

    const particles: Particle[] = Array.from({ length: 68 }, (_, i) => ({
      x: Math.random(),
      y: Math.random(),
      vx: (Math.random() - 0.5) * 0.00018,
      vy: -0.00008 - Math.random() * 0.00018,
      size: 1.1 + (i % 5) * 0.65,
      alpha: 0.18 + Math.random() * 0.52,
      hueShift: i % 3,
      phase: Math.random() * Math.PI * 2,
    }));

    const resize = () => {
      dpr = Math.min(window.devicePixelRatio || 1, 2);
      width = window.innerWidth;
      height = window.innerHeight;
      canvas.width = Math.max(1, Math.floor(width * dpr));
      canvas.height = Math.max(1, Math.floor(height * dpr));
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    };

    const onPointer = (e: PointerEvent) => {
      if (width > 0 && height > 0) {
        targetX = e.clientX / width;
        targetY = e.clientY / height;
      }
    };

    resize();
    window.addEventListener("resize", resize);
    window.addEventListener("pointermove", onPointer, { passive: true });

    const lerp = (a: number, b: number, k: number) => a + (b - a) * k;

    const draw = (ts: number) => {
      const dt = Math.min(40, Math.max(4, ts - lastTs));
      lastTs = ts;
      const t = ts * 0.00046;
      const dtFactor = dt / 16.667;

      darkMix = lerp(darkMix, darkRef.current ? 1 : 0, Math.min(1, 0.1 * dtFactor));
      warpMix = lerp(warpMix, launchRef.current ? 1 : 0, Math.min(1, 0.14 * dtFactor));
      ptrX = lerp(ptrX, targetX, Math.min(1, 0.055 * dtFactor));
      ptrY = lerp(ptrY, targetY, Math.min(1, 0.055 * dtFactor));

      // Background base surface
      const br = Math.round(lerp(246, 8, darkMix));
      const bg = Math.round(lerp(247, 9, darkMix));
      const bb = Math.round(lerp(251, 13, darkMix));
      ctx.fillStyle = `rgb(${br},${bg},${bb})`;
      ctx.fillRect(0, 0, width, height);

      const minDim = Math.min(width, height);
      const stepPhase = stepRef.current * 0.55;
      const boost = 1 + warpMix * 0.65;

      // Layer 1: Volumetric optical aurora spheres
      const orbs = [
        {
          x: width * (0.24 + 0.14 * Math.sin(t * 1.05 + stepPhase) + (ptrX - 0.5) * 0.09),
          y: height * (0.26 + 0.12 * Math.cos(t * 0.88 + stepPhase) + (ptrY - 0.5) * 0.09),
          r: minDim * (0.62 - warpMix * 0.14),
          light: [255, 112, 67, 0.25 * boost],
          dark: [255, 88, 42, 0.27 * boost],
        },
        {
          x: width * (0.78 + 0.12 * Math.cos(t * 0.8 + stepPhase * 0.7) - (ptrX - 0.5) * 0.07),
          y: height * (0.32 + 0.14 * Math.sin(t * 0.74) - (ptrY - 0.5) * 0.07),
          r: minDim * (0.6 - warpMix * 0.12),
          light: [52, 168, 255, 0.22 * boost],
          dark: [42, 128, 255, 0.23 * boost],
        },
        {
          x: width * (0.52 + 0.18 * Math.sin(t * 0.62 + 1.8 - stepPhase)),
          y: height * (0.8 + 0.1 * Math.cos(t * 0.72 + 1.1)),
          r: minDim * 0.56,
          light: [252, 165, 118, 0.21 * boost],
          dark: [176, 74, 245, 0.16 * boost],
        },
        {
          // Cursor-following specular mist
          x: width * ptrX,
          y: height * ptrY,
          r: minDim * 0.36,
          light: [255, 255, 255, 0.32],
          dark: [255, 134, 86, 0.1],
        },
      ];

      for (const orb of orbs) {
        const cx = lerp(orb.x, width * 0.5, warpMix * 0.55);
        const cy = lerp(orb.y, height * 0.5, warpMix * 0.55);
        const cr = Math.round(lerp(orb.light[0], orb.dark[0], darkMix));
        const cg = Math.round(lerp(orb.light[1], orb.dark[1], darkMix));
        const cb = Math.round(lerp(orb.light[2], orb.dark[2], darkMix));
        const ca = lerp(orb.light[3], orb.dark[3], darkMix);
        const grad = ctx.createRadialGradient(cx, cy, 0, cx, cy, orb.r);
        grad.addColorStop(0, `rgba(${cr},${cg},${cb},${ca.toFixed(4)})`);
        grad.addColorStop(0.52, `rgba(${cr},${cg},${cb},${(ca * 0.34).toFixed(4)})`);
        grad.addColorStop(1, `rgba(${cr},${cg},${cb},0)`);
        ctx.fillStyle = grad;
        ctx.fillRect(0, 0, width, height);
      }

      // Layer 2: Flowing ColorOS-style translucent silk optical light ribbons
      ctx.save();
      ctx.globalCompositeOperation = darkMix > 0.5 ? "screen" : "source-over";
      for (let r = 0; r < 3; r++) {
        const yBase = height * (0.28 + r * 0.22);
        const amp = height * (0.08 + r * 0.025);
        const speed = t * (0.9 + r * 0.28) + r * 2.1 + stepPhase * 0.6;
        ctx.beginPath();
        ctx.moveTo(-40, yBase);
        const steps = 6;
        for (let s = 1; s <= steps; s++) {
          const px = ((width + 80) * s) / steps - 40;
          const py =
            yBase +
            Math.sin(speed + s * 0.95) * amp +
            Math.cos(speed * 0.7 - s * 0.6) * (amp * 0.45) +
            (ptrY - 0.5) * (34 - r * 8);
          const cpx = px - (width + 80) / (steps * 2);
          ctx.quadraticCurveTo(cpx, py + Math.sin(speed + s) * 26, px, py);
        }
        const ribbonGrad = ctx.createLinearGradient(0, yBase - amp, width, yBase + amp);
        const alphaBase = lerp(0.11, 0.14, darkMix) * (1 - warpMix * 0.4);
        if (r === 0) {
          ribbonGrad.addColorStop(0, `rgba(255, 107, 66, 0)`);
          ribbonGrad.addColorStop(0.35, `rgba(255, 107, 66, ${alphaBase.toFixed(3)})`);
          ribbonGrad.addColorStop(0.68, `rgba(255, 179, 102, ${(alphaBase * 0.85).toFixed(3)})`);
          ribbonGrad.addColorStop(1, `rgba(255, 107, 66, 0)`);
        } else if (r === 1) {
          ribbonGrad.addColorStop(0, `rgba(56, 189, 248, 0)`);
          ribbonGrad.addColorStop(0.42, `rgba(56, 189, 248, ${(alphaBase * 0.9).toFixed(3)})`);
          ribbonGrad.addColorStop(0.75, `rgba(168, 85, 247, ${(alphaBase * 0.7).toFixed(3)})`);
          ribbonGrad.addColorStop(1, `rgba(56, 189, 248, 0)`);
        } else {
          ribbonGrad.addColorStop(0, `rgba(255, 255, 255, 0)`);
          ribbonGrad.addColorStop(0.5, `rgba(255, 255, 255, ${(alphaBase * 0.9).toFixed(3)})`);
          ribbonGrad.addColorStop(1, `rgba(255, 255, 255, 0)`);
        }
        ctx.strokeStyle = ribbonGrad;
        ctx.lineWidth = 1.6 + r * 0.7;
        ctx.stroke();
      }
      ctx.restore();

      // Layer 3: Depth-layered compute dust / bokeh particles (warp inward on launch!)
      for (const p of particles) {
        if (warpMix > 0.04) {
          const dx = 0.5 - p.x;
          const dy = 0.5 - p.y;
          const pull = (0.045 + warpMix * 0.11) * dtFactor;
          p.x += dx * pull;
          p.y += dy * pull;
          if (dx * dx + dy * dy < 0.0008) {
            const angle = Math.random() * Math.PI * 2;
            p.x = 0.5 + Math.cos(angle) * 0.55;
            p.y = 0.5 + Math.sin(angle) * 0.55;
          }
        } else {
          p.x += p.vx * dt;
          p.y += p.vy * dt;
          // Gentle pointer breeze
          const mdx = p.x - ptrX;
          const mdy = p.y - ptrY;
          const d2 = mdx * mdx + mdy * mdy;
          if (d2 < 0.032 && d2 > 0.0001) {
            const push = (0.00028 * dtFactor) / Math.sqrt(d2);
            p.x += mdx * push;
            p.y += mdy * push;
          }
          if (p.y < -0.04) {
            p.y = 1.04;
            p.x = Math.random();
          }
          if (p.x < -0.04) p.x = 1.04;
          if (p.x > 1.04) p.x = -0.04;
        }

        const px = p.x * width;
        const py = p.y * height;
        const twinkle = 0.55 + 0.45 * Math.sin(t * 4.2 + p.phase);
        const a = p.alpha * twinkle * lerp(0.55, 0.85, darkMix);

        const col =
          p.hueShift === 0
            ? [255, 115, 72]
            : p.hueShift === 1
              ? darkMix > 0.5
                ? [110, 198, 255]
                : [38, 132, 255]
              : darkMix > 0.5
                ? [245, 245, 255]
                : [255, 168, 92];

        if (warpMix > 0.12) {
          // Draw luminous inward streak toward center
          const cx = width * 0.5;
          const cy = height * 0.5;
          const streak = 14 + warpMix * 56;
          const ang = Math.atan2(cy - py, cx - px);
          ctx.beginPath();
          ctx.moveTo(px, py);
          ctx.lineTo(px + Math.cos(ang) * streak, py + Math.sin(ang) * streak);
          ctx.strokeStyle = `rgba(${col[0]},${col[1]},${col[2]},${Math.min(0.95, a * 1.4).toFixed(3)})`;
          ctx.lineWidth = p.size * 0.85;
          ctx.lineCap = "round";
          ctx.stroke();
        } else {
          ctx.beginPath();
          ctx.arc(px, py, p.size, 0, Math.PI * 2);
          ctx.fillStyle = `rgba(${col[0]},${col[1]},${col[2]},${a.toFixed(3)})`;
          ctx.fill();
        }
      }

      if (enabled) {
        raf = requestAnimationFrame(draw);
      }
    };

    raf = requestAnimationFrame(draw);
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("resize", resize);
      window.removeEventListener("pointermove", onPointer);
    };
  }, [enabled]);

  return <canvas ref={canvasRef} className="oc-oobe-canvas" aria-hidden="true" />;
}

/* -------------------------------------------------------------------------- */
/* Kinetic Luminous Ribbon Calligraphy Accent (Step 0)                        */
/* -------------------------------------------------------------------------- */
function LuminousRibbonTrace() {
  const { enabled } = useInterfaceMotion();
  return (
    <svg
      className="oc-oobe-ribbon-svg"
      viewBox="0 0 340 48"
      fill="none"
      aria-hidden="true"
    >
      <defs>
        <linearGradient id="oc-oobe-ribbon-grad" x1="0%" y1="0%" x2="100%" y2="0%">
          <stop offset="0%" stopColor="var(--primary)" stopOpacity="0" />
          <stop offset="28%" stopColor="var(--primary)" stopOpacity="0.95" />
          <stop offset="56%" stopColor="#ff9b54" stopOpacity="1" />
          <stop offset="82%" stopColor="var(--oc-input-color)" stopOpacity="0.85" />
          <stop offset="100%" stopColor="var(--oc-input-color)" stopOpacity="0" />
        </linearGradient>
      </defs>
      <motion.path
        d="M 14 28 C 56 6, 98 44, 146 24 C 176 11, 198 38, 234 22 C 266 8, 294 34, 326 20"
        stroke="url(#oc-oobe-ribbon-grad)"
        strokeWidth="2.5"
        strokeLinecap="round"
        initial={enabled ? { pathLength: 0, opacity: 0.2 } : { pathLength: 1, opacity: 1 }}
        animate={{ pathLength: 1, opacity: 1 }}
        transition={enabled ? { duration: 1.35, ease: [0.22, 1, 0.36, 1] } : { duration: 0 }}
      />
    </svg>
  );
}

/* -------------------------------------------------------------------------- */
/* Interactive GPU Silicon Topology Matrix (Step 2)                           */
/* -------------------------------------------------------------------------- */
function GpuTopologyMatrix({
  gpus,
  driver,
  controlAvailable,
  muted,
}: {
  gpus: ProbeGpu[];
  driver?: string | null;
  controlAvailable: boolean;
  muted: boolean;
}) {
  const t = useText();
  const { enabled } = useInterfaceMotion();
  const [ignited, setIgnited] = useState(0);

  useEffect(() => {
    if (!gpus.length) {
      setIgnited(0);
      return;
    }
    if (!enabled) {
      setIgnited(gpus.length);
      return;
    }
    setIgnited(0);
    const timers: number[] = [];
    gpus.forEach((_, idx) => {
      const timer = window.setTimeout(() => {
        setIgnited((prev) => Math.max(prev, idx + 1));
        playChime("ignite", muted, idx);
      }, 220 + idx * 125);
      timers.push(timer);
    });
    return () => timers.forEach((id) => window.clearTimeout(id));
  }, [gpus.length, enabled, muted]);

  const totalVramGb = useMemo(
    () =>
      Math.round(
        gpus
          .slice(0, ignited || gpus.length)
          .reduce((sum, g) => sum + (g.memory_total_mib || 0), 0) / 1024,
      ),
    [gpus, ignited],
  );

  if (!gpus.length) {
    return (
      <div className="oc-oobe-gpu-matrix oc-oobe-gpu-empty">
        <Cpu size={20} />
        <div>
          <strong>{t("未检测到 NVIDIA GPU", "No NVIDIA GPU detected")}</strong>
          <small>
            {t("您仍可先完成界面配置并准备模型与运行环境。", "You can still finish setup and prepare runtimes and models.")}
          </small>
        </div>
      </div>
    );
  }

  return (
    <div className="oc-oobe-gpu-matrix" onMouseMove={handleGlassPointerMove}>
      {enabled && <div className="oc-oobe-scan-beam" aria-hidden="true" />}

      <div className="oc-oobe-gpu-matrix-head">
        <div className="oc-oobe-gpu-matrix-title">
          <span className="oc-oobe-live-dot" />
          <strong>
            {gpus.length}× {gpus[0].name}
          </strong>
        </div>
        <div className="oc-oobe-gpu-vram-total">
          <SpringNumber value={totalVramGb} />
          <span>GB VRAM</span>
        </div>
      </div>

      <div className="oc-oobe-gpu-dies" data-count={Math.min(gpus.length, 4)}>
        {gpus.slice(0, 8).map((g, idx) => {
          const isLit = idx < ignited;
          const gb = g.memory_total_mib ? Math.round(g.memory_total_mib / 1024) : null;
          return (
            <motion.div
              key={g.index ?? idx}
              className="oc-oobe-gpu-die"
              data-lit={isLit}
              initial={enabled ? { opacity: 0, y: 14, scale: 0.92 } : false}
              animate={
                isLit
                  ? { opacity: 1, y: 0, scale: 1 }
                  : { opacity: 0.35, y: 8, scale: 0.96 }
              }
              transition={SPRING.fluid}
              onMouseMove={handleGlassPointerMove}
            >
              <div className="oc-oobe-die-top">
                <span className="oc-oobe-die-id">GPU {g.index}</span>
                <span className="oc-oobe-die-led" data-lit={isLit} />
              </div>
              <div className="oc-oobe-die-vram">
                {gb != null ? `${gb} GB` : "READY"}
              </div>
              <div className="oc-oobe-die-bar">
                <span style={{ width: isLit ? "100%" : "0%" }} />
              </div>
            </motion.div>
          );
        })}
      </div>

      {gpus.length >= 2 && (
        <div className="oc-oobe-interconnect" aria-hidden="true">
          <div className="oc-oobe-bus-line">
            <span className="oc-oobe-bus-pulse" />
            <span className="oc-oobe-bus-pulse oc-oobe-bus-pulse-b" />
          </div>
          <span className="oc-oobe-bus-label">
            {t(`TP${gpus.length} 多卡张量互联就绪`, `TP${gpus.length} Multi-GPU Interconnect Ready`)}
          </span>
        </div>
      )}

      <div className="oc-oobe-hw-badges">
        {driver && (
          <span>
            NVIDIA {driver}
          </span>
        )}
        <span className={controlAvailable ? "good" : ""}>
          {controlAvailable
            ? t("功耗与频控已免密授权", "GPU Power Control Ready")
            : t("进入后支持一键功耗授权", "One-click Power Auth Inside")}
        </span>
        <span className="good">DeepSeek Harness Agent</span>
      </div>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Step Transitions & Password Strength                                       */
/* -------------------------------------------------------------------------- */
const STEP_VARIANTS = {
  enter: (dir: number) => ({
    opacity: 0,
    x: dir >= 0 ? 52 : -52,
    scale: 0.968,
    filter: "blur(6px)",
  }),
  center: {
    opacity: 1,
    x: 0,
    scale: 1,
    filter: "blur(0px)",
  },
  exit: (dir: number) => ({
    opacity: 0,
    x: dir >= 0 ? -52 : 52,
    scale: 0.968,
    filter: "blur(6px)",
  }),
};

function passwordStrength(pw: string) {
  if (!pw) return { score: 0, pct: 0, labelZh: "至少 8 个字符", labelEn: "At least 8 characters" };
  let score = 0;
  if (pw.length >= 8) score += 1;
  if (pw.length >= 12) score += 1;
  if (/[A-Z]/.test(pw) && /[a-z]/.test(pw)) score += 1;
  if (/\d/.test(pw) || /[^A-Za-z0-9]/.test(pw)) score += 1;
  if (score <= 1) return { score: 1, pct: 34, labelZh: "基础强度", labelEn: "Basic" };
  if (score <= 2) return { score: 2, pct: 68, labelZh: "良好", labelEn: "Good" };
  return { score: 3, pct: 100, labelZh: "强保护", labelEn: "Strong" };
}

/* -------------------------------------------------------------------------- */
/* Main Onboarding Experience                                                 */
/* -------------------------------------------------------------------------- */
export function OnboardingExperience({
  replay = false,
  onComplete,
  onCancelReplay,
}: {
  replay?: boolean;
  onComplete: (destination: OnboardingDestination) => void;
  onCancelReplay?: () => void;
}) {
  const t = useText();
  const locale = useLocale();
  const { enabled: motionEnabled } = useInterfaceMotion();

  const [step, setStep] = useState(0);
  const [dir, setDir] = useState(1);
  const [greetingIndex, setGreetingIndex] = useState(0);
  const [muted, setMuted] = useState(false);
  const [theme, setTheme] = useState<ThemeChoice>(() => {
    const saved = localStorage.getItem("onecat_theme");
    return saved === "light" || saved === "dark" || saved === "system" ? saved : "system";
  });
  const [restoreOnBoot, setRestoreOnBoot] = useState(true);
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [destination, setDestination] = useState<OnboardingDestination>("/models");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const [launching, setLaunching] = useState(false);
  const [ripple, setRipple] = useState<{ x: number; y: number; dark: boolean; id: number } | null>(
    null,
  );

  const { data: probe } = useQuery<OnboardingProbe>("/api/onboarding/probe");

  useEffect(() => {
    if (probe?.has_models) {
      setDestination("/chat");
    }
  }, [probe?.has_models]);

  useEffect(() => {
    if (step !== 0 || !motionEnabled) return;
    const timer = window.setInterval(() => {
      setGreetingIndex((i) => (i + 1) % GREETINGS.length);
    }, 2800);
    return () => window.clearInterval(timer);
  }, [step, motionEnabled]);

  const isDark = resolveIsDark(theme);
  const gpus = probe?.gpu.gpus || [];
  const totalVramGb = useMemo(
    () => Math.round(gpus.reduce((sum, g) => sum + (g.memory_total_mib || 0), 0) / 1024),
    [gpus],
  );

  const stepLabels = useMemo(
    () => [
      t("欢迎", "Welcome"),
      t("光影", "Look"),
      t("算力", "Compute"),
      t("安全", "Security"),
      t("启程", "Launch"),
    ],
    [t],
  );
  const totalSteps = stepLabels.length;

  const go = useCallback(
    (next: number) => {
      setError("");
      setDir(next >= step ? 1 : -1);
      setStep(Math.max(0, Math.min(totalSteps - 1, next)));
      playChime("step", muted);
    },
    [step, totalSteps, muted],
  );

  // Keyboard navigation (ArrowLeft / ArrowRight / Escape)
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA") return;
      if (e.key === "Escape" && replay && onCancelReplay) {
        onCancelReplay();
      } else if (e.key === "ArrowRight" && step < 3) {
        go(step + 1);
      } else if (e.key === "ArrowLeft" && step > 0) {
        go(step - 1);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [step, replay, onCancelReplay, go]);

  function pickTheme(next: ThemeChoice, event: ReactMouseEvent<HTMLButtonElement>) {
    playChime("select", muted);
    const x = event.clientX || window.innerWidth / 2;
    const y = event.clientY || window.innerHeight / 2;
    const targetDark = resolveIsDark(next);

    const commitTheme = () => {
      setTheme(next);
      applyTheme(next);
      try {
        localStorage.setItem("onecat_theme", next);
      } catch {
        /* ignore */
      }
    };

    // Flagship circular iris theme wipe via View Transitions API when available
    const doc = document as Document & {
      startViewTransition?: (cb: () => void) => { ready: Promise<void> };
    };
    if (motionEnabled && typeof doc.startViewTransition === "function") {
      const endRadius = Math.hypot(
        Math.max(x, window.innerWidth - x),
        Math.max(y, window.innerHeight - y),
      );
      const transition = doc.startViewTransition(commitTheme);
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
              duration: 560,
              easing: "cubic-bezier(0.22, 1, 0.36, 1)",
              pseudoElement: "::view-transition-new(root)",
            },
          );
        })
        .catch(() => {});
    } else {
      commitTheme();
      if (motionEnabled) {
        setRipple({ x, y, dark: targetDark, id: Date.now() });
      }
    }
  }

  function pickLocale(next: "zh-CN" | "en") {
    playChime("select", muted);
    void setLocale(next);
  }

  function advanceFromSecurity() {
    if (!replay) {
      if (password.length < 8) {
        setError(t("管理员密码至少需要 8 个字符", "Password must be at least 8 characters"));
        return;
      }
      if (password !== confirmPassword) {
        setError(t("两次输入的密码不一致", "Passwords do not match"));
        return;
      }
    }
    go(4);
  }

  async function launchWorkspace() {
    if (submitting || launching) return;
    setError("");
    setSubmitting(true);
    try {
      if (replay) {
        await mutation(
          "/api/settings",
          {
            theme,
            locale,
            restore_model_on_boot: restoreOnBoot,
          },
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
      playChime("launch", muted);
      setLaunching(true);
      const delay = motionEnabled ? 460 : 50;
      window.setTimeout(() => {
        onComplete(destination);
      }, delay);
    } catch (err) {
      setError((err as Error).message || t("初始化失败，请重试", "Setup failed, please try again"));
      setSubmitting(false);
    }
  }

  const strength = passwordStrength(password);
  const passwordMatched = !replay && password.length >= 8 && password === confirmPassword;
  const vaultPct = replay ? 100 : passwordMatched ? 100 : strength.pct;

  return (
    <div className="oc-oobe-root" data-launching={launching ? "true" : "false"}>
      <LuminousEngineCanvas dark={isDark} step={step} launching={launching} />

      <AnimatePresence>
        {ripple && (
          <motion.div
            key={ripple.id}
            className="oc-oobe-theme-ripple"
            style={{ left: ripple.x, top: ripple.y }}
            data-dark={ripple.dark}
            initial={{ scale: 0, opacity: 0.48 }}
            animate={{ scale: 28, opacity: 0 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.65, ease: [0.22, 1, 0.36, 1] }}
            onAnimationComplete={() => setRipple(null)}
            aria-hidden="true"
          />
        )}
      </AnimatePresence>

      <header className="oc-oobe-topbar">
        <div className="oc-oobe-brand">
          <img
            className="oc-oobe-mini-logo"
            src="/onecat.jpg?v=20260907b"
            alt=""
            draggable={false}
          />
          <span>1Cat Studio</span>
          {probe?.version && <small>v{probe.version}</small>}
        </div>

        <nav className="oc-oobe-stepper" role="tablist" aria-label={t("配置进度", "Setup progress")}>
          {stepLabels.map((label, idx) => {
            const active = idx === step;
            const done = idx < step;
            const clickable = done || replay;
            return (
              <button
                key={label}
                type="button"
                role="tab"
                aria-selected={active}
                className="oc-oobe-step-pill"
                data-state={active ? "active" : done ? "done" : "upcoming"}
                disabled={!clickable && !active}
                onClick={() => {
                  if (clickable && idx !== step) go(idx);
                }}
              >
                {active && (
                  <motion.span
                    layoutId="oobe-active-pill"
                    className="oc-oobe-step-bg"
                    transition={SPRING.snappy}
                  />
                )}
                <span className="oc-oobe-step-inner">
                  {done ? <Check size={11} strokeWidth={2.8} /> : <i>{idx + 1}</i>}
                  <em>{label}</em>
                </span>
              </button>
            );
          })}
        </nav>

        <div className="oc-oobe-topbar-right">
          <button
            type="button"
            className="oc-oobe-icon-pill"
            onClick={() => setMuted((m) => !m)}
            aria-label={muted ? t("开启交互音效", "Unmute chimes") : t("静音交互音效", "Mute chimes")}
            title={muted ? t("开启交互音效", "Unmute chimes") : t("静音交互音效", "Mute chimes")}
          >
            {muted ? <VolumeX size={15} /> : <Volume2 size={15} />}
          </button>
          {replay && onCancelReplay && (
            <button
              type="button"
              className="oc-oobe-close"
              onClick={onCancelReplay}
              aria-label={t("退出引导预览", "Exit preview")}
            >
              <X size={15} />
              <span>{t("退出", "Exit")}</span>
            </button>
          )}
        </div>
      </header>

      <motion.main
        className="oc-oobe-stage"
        animate={
          launching
            ? { opacity: 0, scale: 0.88, y: -12, filter: "blur(10px)" }
            : { opacity: 1, scale: 1, y: 0, filter: "blur(0px)" }
        }
        transition={{ duration: 0.44, ease: [0.22, 1, 0.36, 1] }}
      >
        <AnimatePresence mode="wait" custom={dir}>
          {step === 0 && (
            <motion.section
              key="step-welcome"
              custom={dir}
              variants={STEP_VARIANTS}
              initial="enter"
              animate="center"
              exit="exit"
              transition={SPRING.fluid}
              className="oc-oobe-card oc-oobe-welcome"
              onMouseMove={handleGlassPointerMove}
            >
              <div className="oc-oobe-halo-wrap">
                <div className="oc-oobe-halo-ring" aria-hidden="true" />
                <div className="oc-oobe-halo-ring oc-oobe-halo-ring-b" aria-hidden="true" />
                <motion.div
                  className="oc-oobe-hero-frame"
                  initial={{ scale: 0.82, opacity: 0, rotate: -4 }}
                  animate={{ scale: 1, opacity: 1, rotate: 0 }}
                  transition={SPRING.fluid}
                  whileHover={motionEnabled ? { scale: 1.05, rotate: 1.5 } : undefined}
                >
                  <img
                    className="oc-oobe-hero-logo"
                    src="/onecat.jpg?v=20260907b"
                    alt="1Cat Studio"
                    draggable={false}
                  />
                  <span className="oc-oobe-hero-sheen" aria-hidden="true" />
                </motion.div>
              </div>

              <LuminousRibbonTrace />

              <div className="oc-oobe-greeting-slot">
                <AnimatePresence mode="wait">
                  <motion.div
                    key={greetingIndex}
                    initial={{ opacity: 0, y: 16, filter: "blur(8px)" }}
                    animate={{ opacity: 1, y: 0, filter: "blur(0px)" }}
                    exit={{ opacity: 0, y: -16, filter: "blur(8px)" }}
                    transition={{ duration: 0.48, ease: [0.22, 1, 0.36, 1] }}
                  >
                    <h1 className="oc-oobe-hello">{GREETINGS[greetingIndex].text}</h1>
                    <p className="oc-oobe-subtitle">{GREETINGS[greetingIndex].sub}</p>
                  </motion.div>
                </AnimatePresence>
              </div>

              <div
                className="oc-oobe-lang-picker"
                role="radiogroup"
                aria-label={t("选择语言", "Choose language")}
              >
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
                    onClick={() => pickLocale(code)}
                  >
                    {locale === code && (
                      <motion.span
                        layoutId="oobe-lang-bg"
                        className="oc-oobe-lang-bg"
                        transition={SPRING.snappy}
                      />
                    )}
                    <span>{label}</span>
                  </button>
                ))}
              </div>

              <div className="oc-oobe-welcome-cta">
                <motion.div whileTap={motionEnabled ? { scale: 0.96 } : undefined}>
                  <Button
                    type="button"
                    className="oc-oobe-primary-btn oc-oobe-btn-lg"
                    onClick={() => go(1)}
                  >
                    {t("开始配置", "Get Started")}
                    <ArrowRight size={17} />
                  </Button>
                </motion.div>
              </div>
            </motion.section>
          )}

          {step === 1 && (
            <motion.section
              key="step-theme"
              custom={dir}
              variants={STEP_VARIANTS}
              initial="enter"
              animate="center"
              exit="exit"
              transition={SPRING.fluid}
              className="oc-oobe-card"
              onMouseMove={handleGlassPointerMove}
            >
              <header className="oc-oobe-head">
                <span className="oc-oobe-kicker">
                  <Sparkles size={13} />
                  {t("光影与质感", "Atmosphere")}
                </span>
                <h2>{t("选择你钟爱的工作台光影", "Choose your workspace atmosphere")}</h2>
                <p>
                  {t(
                    "点选任意主题，从指尖绽放实时光学切换；随时可在设置中自由调整。",
                    "Tap any look for a live optical ripple transition — change anytime in Settings.",
                  )}
                </p>
              </header>

              <div
                className="oc-oobe-theme-grid"
                role="radiogroup"
                aria-label={t("外观主题", "Appearance")}
              >
                {(
                  [
                    {
                      id: "light" as const,
                      title: t("晴朗琉璃", "Luminous Light"),
                      desc: t("通透清朗 · 柔和日光层感", "Airy translucent pearl"),
                      icon: Sun,
                      preview: "light",
                    },
                    {
                      id: "dark" as const,
                      title: t("深邃曜石", "Kinetic Obsidian"),
                      desc: t("深邃专注 · 柔和微光轮廓", "Deep focus obsidian"),
                      icon: Moon,
                      preview: "dark",
                    },
                    {
                      id: "system" as const,
                      title: t("跟随系统", "Auto"),
                      desc: t("随系统日夜自动流转", "Matches OS appearance"),
                      icon: Monitor,
                      preview: "system",
                    },
                  ] as const
                ).map((item) => {
                  const Icon = item.icon;
                  const active = theme === item.id;
                  return (
                    <motion.button
                      key={item.id}
                      type="button"
                      role="radio"
                      aria-checked={active}
                      className="oc-oobe-theme-tile"
                      data-active={active}
                      onMouseMove={handleGlassPointerMove}
                      whileTap={motionEnabled ? { scale: 0.97 } : undefined}
                      onClick={(e) => pickTheme(item.id, e)}
                    >
                      <div
                        className={`oc-oobe-mini-ui oc-oobe-mini-${item.preview}`}
                        aria-hidden="true"
                      >
                        <div className="oc-mini-rail">
                          <span className="oc-mini-dot" />
                          <span className="oc-mini-pill" />
                          <span className="oc-mini-pill" />
                        </div>
                        <div className="oc-mini-body">
                          <div className="oc-mini-bar" />
                          <div className="oc-mini-cards">
                            <span />
                            <span className="accent" />
                          </div>
                          <div className="oc-mini-lines">
                            <span />
                            <span className="short" />
                          </div>
                        </div>
                      </div>
                      <div className="oc-oobe-theme-meta">
                        <div className="oc-oobe-theme-title">
                          <Icon size={15} />
                          <strong>{item.title}</strong>
                          {active && (
                            <motion.span
                              layoutId="oobe-theme-check"
                              className="oc-oobe-check"
                              transition={SPRING.snappy}
                            >
                              <Check size={12} strokeWidth={2.8} />
                            </motion.span>
                          )}
                        </div>
                        <small>{item.desc}</small>
                      </div>
                    </motion.button>
                  );
                })}
              </div>

              <footer className="oc-oobe-footer">
                <Button type="button" variant="ghost" onClick={() => go(0)}>
                  <ArrowLeft size={16} />
                  {t("上一步", "Back")}
                </Button>
                <motion.div whileTap={motionEnabled ? { scale: 0.96 } : undefined}>
                  <Button type="button" className="oc-oobe-primary-btn" onClick={() => go(2)}>
                    {t("唤醒本地算力", "Discover Compute")}
                    <ArrowRight size={16} />
                  </Button>
                </motion.div>
              </footer>
            </motion.section>
          )}

          {step === 2 && (
            <motion.section
              key="step-hardware"
              custom={dir}
              variants={STEP_VARIANTS}
              initial="enter"
              animate="center"
              exit="exit"
              transition={SPRING.fluid}
              className="oc-oobe-card"
              onMouseMove={handleGlassPointerMove}
            >
              <header className="oc-oobe-head">
                <span className="oc-oobe-kicker">
                  <Zap size={13} />
                  {t("算力唤醒", "Compute Ignition")}
                </span>
                <h2>{t("本机算力阵列已逐卡点燃", "Local compute array ignited")}</h2>
                <p>
                  {t(
                    "已实时探测显卡拓扑、显存余量与 1Cat-vLLM 加速链路，自动匹配黄金预设。",
                    "Live GPU topology, VRAM headroom, and 1Cat-vLLM acceleration calibrated.",
                  )}
                </p>
              </header>

              <GpuTopologyMatrix
                gpus={gpus}
                driver={probe?.gpu.driver}
                controlAvailable={Boolean(probe?.gpu.control_available)}
                muted={muted}
              />

              <div className="oc-oobe-hw-grid">
                <motion.div
                  className="oc-oobe-hw-tile"
                  initial={motionEnabled ? { opacity: 0, y: 10 } : false}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ ...SPRING.fluid, delay: 0.16 }}
                >
                  <div className="oc-oobe-hw-icon">
                    <HardDrive size={18} />
                  </div>
                  <div className="oc-oobe-hw-copy">
                    <span className="oc-oobe-hw-label">{t("可用存储空间", "Storage Headroom")}</span>
                    <strong>{probe ? bytes(probe.disk_free_bytes) : "—"}</strong>
                    <small>
                      {probe?.has_runtime
                        ? t("1Cat-vLLM 运行环境已验证", "1Cat-vLLM validated")
                        : t("进入后支持一键安装运行环境", "One-click runtime setup")}
                    </small>
                  </div>
                </motion.div>

                <motion.div
                  className="oc-oobe-hw-tile"
                  initial={motionEnabled ? { opacity: 0, y: 10 } : false}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ ...SPRING.fluid, delay: 0.22 }}
                >
                  <div className="oc-oobe-hw-icon">
                    <Boxes size={18} />
                  </div>
                  <div className="oc-oobe-hw-copy">
                    <span className="oc-oobe-hw-label">{t("本机黄金适配", "Verified Matches")}</span>
                    <strong>
                      {probe ? (
                        <>
                          <SpringNumber value={probe.matched_models_count} />{" "}
                          {t("款验证模型", "models")}
                        </>
                      ) : (
                        "—"
                      )}
                    </strong>
                    <small>{t("含 Qwen4 / Inkling-2 / Flash-Next", "Qwen4 · Inkling-2 · Flash-Next")}</small>
                  </div>
                </motion.div>
              </div>

              {!!probe?.recommended_models.length && (
                <motion.div
                  className="oc-oobe-rec-strip"
                  initial={motionEnabled ? { opacity: 0, y: 10 } : false}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ ...SPRING.fluid, delay: 0.28 }}
                >
                  <span className="oc-oobe-rec-label">
                    {t("为这台机器甄选的旗舰推荐", "Curated flagship models for this rig")}
                  </span>
                  <div className="oc-oobe-rec-chips">
                    {probe.recommended_models.map((m) => (
                      <div key={m.id} className="oc-oobe-rec-chip">
                        <strong>{m.name}</strong>
                        <small>
                          {m.family}
                          {m.bytes ? ` · ${bytes(m.bytes)}` : ""}
                        </small>
                      </div>
                    ))}
                  </div>
                </motion.div>
              )}

              <footer className="oc-oobe-footer">
                <Button type="button" variant="ghost" onClick={() => go(1)}>
                  <ArrowLeft size={16} />
                  {t("上一步", "Back")}
                </Button>
                <motion.div whileTap={motionEnabled ? { scale: 0.96 } : undefined}>
                  <Button type="button" className="oc-oobe-primary-btn" onClick={() => go(3)}>
                    {t("下一步", "Continue")}
                    <ArrowRight size={16} />
                  </Button>
                </motion.div>
              </footer>
            </motion.section>
          )}

          {step === 3 && (
            <motion.section
              key="step-security"
              custom={dir}
              variants={STEP_VARIANTS}
              initial="enter"
              animate="center"
              exit="exit"
              transition={SPRING.fluid}
              className="oc-oobe-card"
              onMouseMove={handleGlassPointerMove}
            >
              <div className="oc-oobe-sec-header">
                <header className="oc-oobe-head">
                  <span className="oc-oobe-kicker">
                    <ShieldCheck size={13} />
                    {t("安全与守护", "Security Vault")}
                  </span>
                  <h2>
                    {replay
                      ? t("本地安全守护已就绪", "Local vault active")
                      : t("设定你的管理员密钥", "Set your administrator key")}
                  </h2>
                  <p>
                    {replay
                      ? t(
                          "预览模式不会更改现有密码，你可以直接调整开机自动加载策略。",
                          "Preview keeps your current password intact.",
                        )
                      : t(
                          "所有密码与凭据仅保存在本机，保护模型控制、功耗调优与 API 访问。",
                          "Stored strictly on this machine to protect models, GPUs, and APIs.",
                        )}
                  </p>
                </header>

                <div
                  className="oc-oobe-vault-ring"
                  data-locked={vaultPct >= 100}
                  aria-hidden="true"
                >
                  <svg viewBox="0 0 64 64">
                    <circle className="track" cx="32" cy="32" r="26" />
                    <motion.circle
                      className="arc"
                      cx="32"
                      cy="32"
                      r="26"
                      strokeDasharray={163.36}
                      animate={{ strokeDashoffset: 163.36 * (1 - vaultPct / 100) }}
                      transition={SPRING.fluid}
                    />
                  </svg>
                  <ShieldCheck size={22} />
                </div>
              </div>

              <form
                className="oc-oobe-security-form"
                onSubmit={(e) => {
                  e.preventDefault();
                  advanceFromSecurity();
                }}
              >
                {replay ? (
                  <div className="oc-oobe-security-ok">
                    <ShieldCheck size={20} />
                    <div>
                      <strong>{t("管理员账户已保护", "Administrator protected")}</strong>
                      <small>
                        {t(
                          "如需修改密码，可随时前往「设置 → 服务策略」更新。",
                          "Change your password anytime in Settings → Service policy.",
                        )}
                      </small>
                    </div>
                  </div>
                ) : (
                  <>
                    <Field label={t("管理员密码（至少 8 个字符）", "Password (at least 8 characters)")}>
                      <div style={{ position: "relative" }}>
                        <Input
                          type={showPassword ? "text" : "password"}
                          value={password}
                          onChange={(e) => {
                            setPassword(e.target.value);
                            setError("");
                          }}
                          placeholder={t("输入管理员密码", "Create administrator password")}
                          minLength={8}
                          maxLength={256}
                          autoComplete="new-password"
                          style={{ paddingRight: 42 }}
                          autoFocus
                          required
                        />
                        <button
                          type="button"
                          className="oc-oobe-eye"
                          aria-label={
                            showPassword
                              ? t("隐藏密码", "Hide password")
                              : t("显示密码", "Show password")
                          }
                          onClick={() => setShowPassword((v) => !v)}
                        >
                          {showPassword ? <EyeOff size={16} /> : <Eye size={16} />}
                        </button>
                      </div>
                    </Field>
                    <div className="oc-oobe-strength" data-score={strength.score}>
                      <div className="oc-oobe-strength-bars" aria-hidden="true">
                        <span />
                        <span />
                        <span />
                      </div>
                      <small>{t(strength.labelZh, strength.labelEn)}</small>
                    </div>
                    <Field label={t("确认密码", "Confirm password")}>
                      <Input
                        type={showPassword ? "text" : "password"}
                        value={confirmPassword}
                        onChange={(e) => {
                          setConfirmPassword(e.target.value);
                          setError("");
                        }}
                        placeholder={t("再次输入密码", "Re-enter password")}
                        minLength={8}
                        maxLength={256}
                        autoComplete="new-password"
                        required
                      />
                    </Field>
                  </>
                )}

                <label className="oc-oobe-toggle">
                  <div>
                    <strong>{t("开机自动恢复上次使用的模型", "Restore last model on boot")}</strong>
                    <small>
                      {t(
                        "重启后自动拉起模型服务，让本地推理与 Agent 始终在线",
                        "Automatically reload your active model after reboot",
                      )}
                    </small>
                  </div>
                  <Switch
                    checked={restoreOnBoot}
                    onCheckedChange={(v) => {
                      playChime("select", muted);
                      setRestoreOnBoot(v);
                    }}
                  />
                </label>

                <ErrorNotice error={error} />

                <footer className="oc-oobe-footer">
                  <Button type="button" variant="ghost" onClick={() => go(2)}>
                    <ArrowLeft size={16} />
                    {t("上一步", "Back")}
                  </Button>
                  <motion.div whileTap={motionEnabled ? { scale: 0.96 } : undefined}>
                    <Button type="submit" className="oc-oobe-primary-btn">
                      {t("最后一步", "Final Step")}
                      <ArrowRight size={16} />
                    </Button>
                  </motion.div>
                </footer>
              </form>
            </motion.section>
          )}

          {step === 4 && (
            <motion.section
              key="step-ready"
              custom={dir}
              variants={STEP_VARIANTS}
              initial="enter"
              animate="center"
              exit="exit"
              transition={SPRING.fluid}
              className="oc-oobe-card oc-oobe-ready"
              onMouseMove={handleGlassPointerMove}
            >
              <div className="oc-oobe-ready-halo">
                <span className="oc-oobe-ready-pulse" aria-hidden="true" />
                <motion.div
                  className="oc-oobe-ready-orb"
                  initial={{ scale: 0.68, opacity: 0, rotate: -12 }}
                  animate={{ scale: 1, opacity: 1, rotate: 0 }}
                  transition={SPRING.fluid}
                >
                  <Sparkles size={28} />
                </motion.div>
              </div>

              <h2>{t("一切就绪，准备启程", "Everything is ready")}</h2>
              <p className="oc-oobe-ready-sub">
                {t(
                  "光影质感、多卡算力与安全守护均已校准完成，点击下方按钮解锁你的 1Cat Studio。",
                  "Atmosphere, multi-GPU compute, and vault protection are calibrated. Step inside.",
                )}
              </p>

              <div className="oc-oobe-summary-pills">
                <span>{locale === "zh-CN" ? "简体中文" : "English"}</span>
                <span>
                  {theme === "dark"
                    ? t("深邃曜石", "Obsidian")
                    : theme === "light"
                      ? t("晴朗琉璃", "Luminous Light")
                      : t("跟随系统", "Auto")}
                </span>
                {gpus.length > 0 && (
                  <span>
                    {gpus.length}× GPU · {totalVramGb} GB
                  </span>
                )}
                <span>{t("安全守护就绪", "Vault Protected")}</span>
              </div>

              <div
                className="oc-oobe-dest-grid"
                role="radiogroup"
                aria-label={t("首屏入口", "Starting destination")}
              >
                <motion.button
                  type="button"
                  role="radio"
                  aria-checked={destination === "/models"}
                  className="oc-oobe-dest-tile"
                  data-active={destination === "/models"}
                  onMouseMove={handleGlassPointerMove}
                  whileTap={motionEnabled ? { scale: 0.97 } : undefined}
                  onClick={() => {
                    playChime("select", muted);
                    setDestination("/models");
                  }}
                >
                  <Boxes size={18} />
                  <div>
                    <strong>{t("前往模型库", "Explore Model Library")}</strong>
                    <small>{t("一键下载并启动本机推荐模型", "Download & launch verified models")}</small>
                  </div>
                </motion.button>
                <motion.button
                  type="button"
                  role="radio"
                  aria-checked={destination === "/chat"}
                  className="oc-oobe-dest-tile"
                  data-active={destination === "/chat"}
                  onMouseMove={handleGlassPointerMove}
                  whileTap={motionEnabled ? { scale: 0.97 } : undefined}
                  onClick={() => {
                    playChime("select", muted);
                    setDestination("/chat");
                  }}
                >
                  <MessageSquare size={18} />
                  <div>
                    <strong>{t("直接进入工作台", "Open Workspace")}</strong>
                    <small>{t("立即开始对话与 DeepSeek Harness Agent", "Jump into Chat & Agent")}</small>
                  </div>
                </motion.button>
              </div>

              <ErrorNotice error={error} />

              <footer className="oc-oobe-footer">
                <Button type="button" variant="ghost" onClick={() => go(3)} disabled={submitting}>
                  <ArrowLeft size={16} />
                  {t("上一步", "Back")}
                </Button>
                <motion.div
                  whileHover={motionEnabled ? { scale: 1.025 } : undefined}
                  whileTap={motionEnabled ? { scale: 0.96 } : undefined}
                >
                  <Button
                    type="button"
                    className="oc-oobe-launch-btn"
                    disabled={submitting}
                    onClick={() => void launchWorkspace()}
                  >
                    <span className="oc-oobe-launch-sheen" aria-hidden="true" />
                    {submitting ? (
                      <LoaderCircle size={17} className="animate-spin" />
                    ) : (
                      <Sparkles size={17} />
                    )}
                    <span>{t("开启 1Cat Studio", "Enter 1Cat Studio")}</span>
                  </Button>
                </motion.div>
              </footer>
            </motion.section>
          )}
        </AnimatePresence>
      </motion.main>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Act 2 & Act 3: Ceremonial Optical Aperture Curtain (120Hz/240Hz GPU)       */
/* -------------------------------------------------------------------------- */
export function CeremonialLaunchCurtain({
  active,
  onDone,
}: {
  active: boolean;
  onDone: () => void;
}) {
  const t = useText();
  const { enabled } = useInterfaceMotion();

  useEffect(() => {
    if (!active) return;
    const total = enabled ? 1420 : 120;
    const timer = window.setTimeout(onDone, total);
    return () => window.clearTimeout(timer);
  }, [active, enabled, onDone]);

  return (
    <AnimatePresence>
      {active && (
        <motion.div
          className="oc-ceremony-veil"
          aria-hidden="true"
          initial={{ opacity: 1 }}
          animate={{ opacity: 0 }}
          exit={{ opacity: 0 }}
          transition={
            enabled
              ? { duration: 0.68, delay: 0.52, ease: [0.22, 1, 0.36, 1] }
              : { duration: 0.1 }
          }
        >
          {/* Radial luminous solar-aurora burst */}
          <motion.div
            className="oc-ceremony-bloom"
            initial={{ scale: 0.22, opacity: 0.95 }}
            animate={{ scale: 3.8, opacity: 0 }}
            transition={
              enabled
                ? { duration: 1.12, ease: [0.16, 1, 0.3, 1] }
                : { duration: 0.1 }
            }
          />
          {/* Dual harmonic optical shockwave rings */}
          <motion.div
            className="oc-ceremony-ring"
            initial={{ scale: 0.48, opacity: 0.9 }}
            animate={{ scale: 3.0, opacity: 0 }}
            transition={
              enabled
                ? { duration: 1.0, delay: 0.06, ease: [0.16, 1, 0.3, 1] }
                : { duration: 0.1 }
            }
          />
          <motion.div
            className="oc-ceremony-ring oc-ceremony-ring-outer"
            initial={{ scale: 0.36, opacity: 0.7 }}
            animate={{ scale: 3.6, opacity: 0 }}
            transition={
              enabled
                ? { duration: 1.15, delay: 0.16, ease: [0.16, 1, 0.3, 1] }
                : { duration: 0.1 }
            }
          />
          {/* Emblem lock-in + crystal sheen + effortless ascend */}
          <motion.div
            className="oc-ceremony-emblem"
            initial={{ scale: 0.72, opacity: 0, y: 12 }}
            animate={{
              scale: [0.72, 1.04, 1.0, 1.16],
              opacity: [0, 1, 1, 0],
              y: [12, 0, 0, -14],
            }}
            transition={
              enabled
                ? {
                    duration: 1.05,
                    times: [0, 0.28, 0.62, 1],
                    ease: [0.22, 1, 0.36, 1],
                  }
                : { duration: 0.1 }
            }
          >
            <div className="oc-ceremony-logo-box">
              <img src="/onecat.jpg?v=20260907b" alt="" draggable={false} />
              <span className="oc-ceremony-sheen" />
            </div>
            <strong>1Cat Studio</strong>
            <span>{t("算力全开 · 欢迎回来", "Compute Ready · Welcome")}</span>
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>
  );
}
