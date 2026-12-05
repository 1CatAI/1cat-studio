// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { useEffect, useMemo, useRef, useState } from "react";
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
    gpus: {
      index: number;
      name: string;
      memory_total_mib: number | null;
      driver_version?: string | null;
    }[];
    driver?: string | null;
    control_available: boolean;
  };
  has_runtime: boolean;
  has_models: boolean;
  matched_models_count: number;
  recommended_models: ProbeModel[];
};

const GREETINGS = [
  { text: "你好", sub: "1Cat Studio · 本地旗舰 AI 工作台" },
  { text: "Hello", sub: "1Cat Studio · Flagship Local AI Workspace" },
  { text: "欢迎启程", sub: "算力全开 · 丝滑直达" },
] as const;

type ThemeChoice = "light" | "dark" | "system";

function resolveIsDark(choice: ThemeChoice): boolean {
  if (choice === "dark") return true;
  if (choice === "light") return false;
  return typeof window !== "undefined" && window.matchMedia("(prefers-color-scheme: dark)").matches;
}

/**
 * Retina optical aurora canvas running at native display refresh rate (120Hz/240Hz).
 * Automatically freezes on prefers-reduced-motion.
 */
function AuroraCanvas({ dark, intensity = 1 }: { dark: boolean; intensity?: number }) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const { enabled } = useInterfaceMotion();
  const darkRef = useRef(dark);
  const intensityRef = useRef(intensity);
  darkRef.current = dark;
  intensityRef.current = intensity;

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
    let ptrX = 0.5;
    let ptrY = 0.45;
    let targetX = 0.5;
    let targetY = 0.45;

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
      const t = ts * 0.00042;
      darkMix = lerp(darkMix, darkRef.current ? 1 : 0, 0.08);
      ptrX = lerp(ptrX, targetX, 0.045);
      ptrY = lerp(ptrY, targetY, 0.045);

      // Base surface interpolation (Light pearl -> Dark obsidian)
      const br = Math.round(lerp(245, 9, darkMix));
      const bg = Math.round(lerp(246, 10, darkMix));
      const bb = Math.round(lerp(250, 14, darkMix));
      ctx.fillStyle = `rgb(${br},${bg},${bb})`;
      ctx.fillRect(0, 0, width, height);

      const minDim = Math.min(width, height);
      const boost = intensityRef.current;

      const orbs = [
        {
          // Luminous coral-orange primary orb
          x: width * (0.28 + 0.14 * Math.sin(t * 1.1) + (ptrX - 0.5) * 0.09),
          y: height * (0.28 + 0.12 * Math.cos(t * 0.9) + (ptrY - 0.5) * 0.09),
          r: minDim * 0.62,
          light: [255, 118, 72, 0.24 * boost],
          dark: [255, 91, 46, 0.24 * boost],
        },
        {
          // Optical sapphire-cyan orb
          x: width * (0.74 + 0.12 * Math.cos(t * 0.85) - (ptrX - 0.5) * 0.07),
          y: height * (0.34 + 0.14 * Math.sin(t * 0.72) - (ptrY - 0.5) * 0.07),
          r: minDim * 0.58,
          light: [56, 178, 255, 0.2 * boost],
          dark: [46, 128, 255, 0.2 * boost],
        },
        {
          // Soft amber-rose warmth
          x: width * (0.56 + 0.16 * Math.sin(t * 0.65 + 1.9)),
          y: height * (0.76 + 0.1 * Math.cos(t * 0.78 + 1.1)),
          r: minDim * 0.55,
          light: [251, 168, 120, 0.2 * boost],
          dark: [188, 76, 240, 0.14 * boost],
        },
        {
          // Subtle luminous specular core
          x: width * (0.5 + (ptrX - 0.5) * 0.16),
          y: height * (0.48 + (ptrY - 0.5) * 0.14),
          r: minDim * 0.42,
          light: [255, 255, 255, 0.34 * boost],
          dark: [255, 138, 92, 0.09 * boost],
        },
      ];

      for (const orb of orbs) {
        const cr = Math.round(lerp(orb.light[0], orb.dark[0], darkMix));
        const cg = Math.round(lerp(orb.light[1], orb.dark[1], darkMix));
        const cb = Math.round(lerp(orb.light[2], orb.dark[2], darkMix));
        const ca = lerp(orb.light[3], orb.dark[3], darkMix);
        const grad = ctx.createRadialGradient(orb.x, orb.y, 0, orb.x, orb.y, orb.r);
        grad.addColorStop(0, `rgba(${cr},${cg},${cb},${ca.toFixed(4)})`);
        grad.addColorStop(0.55, `rgba(${cr},${cg},${cb},${(ca * 0.35).toFixed(4)})`);
        grad.addColorStop(1, `rgba(${cr},${cg},${cb},0)`);
        ctx.fillStyle = grad;
        ctx.fillRect(0, 0, width, height);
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

const STEP_VARIANTS = {
  enter: (dir: number) => ({
    opacity: 0,
    x: dir >= 0 ? 44 : -44,
    scale: 0.975,
  }),
  center: {
    opacity: 1,
    x: 0,
    scale: 1,
  },
  exit: (dir: number) => ({
    opacity: 0,
    x: dir >= 0 ? -44 : 44,
    scale: 0.975,
  }),
};

function passwordStrength(pw: string) {
  if (!pw) return { score: 0, labelZh: "至少 8 个字符", labelEn: "At least 8 characters" };
  let score = 0;
  if (pw.length >= 8) score += 1;
  if (pw.length >= 12) score += 1;
  if (/[A-Z]/.test(pw) && /[a-z]/.test(pw)) score += 1;
  if (/\d/.test(pw) || /[^A-Za-z0-9]/.test(pw)) score += 1;
  if (score <= 1) return { score: 1, labelZh: "基础强度", labelEn: "Basic" };
  if (score <= 2) return { score: 2, labelZh: "良好", labelEn: "Good" };
  return { score: 3, labelZh: "强保护", labelEn: "Strong" };
}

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
  const totalVramGb = useMemo(() => {
    const mib = gpus.reduce((sum, g) => sum + (g.memory_total_mib || 0), 0);
    return Math.round(mib / 1024);
  }, [gpus]);

  const gpuHeadline = useMemo(() => {
    if (!gpus.length) return t("未检测到 NVIDIA GPU", "No NVIDIA GPU detected");
    const names = [...new Set(gpus.map((g) => g.name))];
    if (names.length === 1) {
      return `${gpus.length}× ${names[0]}`;
    }
    return `${gpus.length}× GPU · ${names[0]}`;
  }, [gpus, t]);

  const totalSteps = 5;

  function go(next: number) {
    setError("");
    setDir(next >= step ? 1 : -1);
    setStep(Math.max(0, Math.min(totalSteps - 1, next)));
  }

  function pickTheme(next: ThemeChoice) {
    setTheme(next);
    applyTheme(next);
    try {
      localStorage.setItem("onecat_theme", next);
    } catch {
      /* ignore */
    }
  }

  function pickLocale(next: "zh-CN" | "en") {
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
      setLaunching(true);
      const delay = motionEnabled ? 340 : 40;
      window.setTimeout(() => {
        onComplete(destination);
      }, delay);
    } catch (err) {
      setError((err as Error).message || t("初始化失败，请重试", "Setup failed, please try again"));
      setSubmitting(false);
    }
  }

  const strength = passwordStrength(password);

  return (
    <div className="oc-oobe-root" data-launching={launching ? "true" : "false"}>
      <AuroraCanvas dark={isDark} intensity={launching ? 1.45 : 1} />

      <div className="oc-oobe-topbar">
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

        <div className="oc-oobe-dots" role="tablist" aria-label={t("配置进度", "Setup progress")}>
          {Array.from({ length: totalSteps }, (_, idx) => (
            <button
              key={idx}
              type="button"
              className="oc-oobe-dot"
              data-state={idx === step ? "active" : idx < step ? "done" : "upcoming"}
              disabled={idx > step && !(replay && idx <= 4)}
              aria-label={`${idx + 1} / ${totalSteps}`}
              onClick={() => {
                if (idx < step || replay) go(idx);
              }}
            />
          ))}
        </div>

        <div className="oc-oobe-topbar-right">
          {replay && onCancelReplay ? (
            <button
              type="button"
              className="oc-oobe-close"
              onClick={onCancelReplay}
              aria-label={t("退出引导预览", "Exit preview")}
            >
              <X size={16} />
              <span>{t("返回", "Exit")}</span>
            </button>
          ) : (
            <span className="oc-oobe-step-count">
              {step + 1} / {totalSteps}
            </span>
          )}
        </div>
      </div>

      <motion.main
        className="oc-oobe-stage"
        animate={
          launching
            ? { opacity: 0, scale: 0.94, y: -16 }
            : { opacity: 1, scale: 1, y: 0 }
        }
        transition={SPRING.sheet}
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
            >
              <div className="oc-oobe-halo-wrap">
                <div className="oc-oobe-halo-ring" aria-hidden="true" />
                <div className="oc-oobe-halo-ring oc-oobe-halo-ring-b" aria-hidden="true" />
                <motion.img
                  className="oc-oobe-hero-logo"
                  src="/onecat.jpg?v=20260907b"
                  alt="1Cat Studio"
                  draggable={false}
                  initial={{ scale: 0.86, opacity: 0 }}
                  animate={{ scale: 1, opacity: 1 }}
                  transition={SPRING.fluid}
                />
              </div>

              <div className="oc-oobe-greeting-slot">
                <AnimatePresence mode="wait">
                  <motion.div
                    key={greetingIndex}
                    initial={{ opacity: 0, y: 14, filter: "blur(6px)" }}
                    animate={{ opacity: 1, y: 0, filter: "blur(0px)" }}
                    exit={{ opacity: 0, y: -14, filter: "blur(6px)" }}
                    transition={{ duration: 0.45, ease: [0.22, 1, 0.36, 1] }}
                  >
                    <h1 className="oc-oobe-hello">{GREETINGS[greetingIndex].text}</h1>
                    <p className="oc-oobe-subtitle">{GREETINGS[greetingIndex].sub}</p>
                  </motion.div>
                </AnimatePresence>
              </div>

              <div className="oc-oobe-lang-picker" role="radiogroup" aria-label={t("选择语言", "Choose language")}>
                <button
                  type="button"
                  role="radio"
                  aria-checked={locale === "zh-CN"}
                  onClick={() => pickLocale("zh-CN")}
                >
                  简体中文
                </button>
                <button
                  type="button"
                  role="radio"
                  aria-checked={locale === "en"}
                  onClick={() => pickLocale("en")}
                >
                  English
                </button>
              </div>

              <div className="oc-oobe-welcome-cta">
                <Button
                  type="button"
                  className="oc-oobe-primary-btn"
                  onClick={() => go(1)}
                >
                  {t("开始配置", "Get Started")}
                  <ArrowRight size={17} />
                </Button>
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
            >
              <header className="oc-oobe-head">
                <span className="oc-oobe-kicker">
                  <Sparkles size={13} />
                  {t("外观与光影", "Appearance")}
                </span>
                <h2>{t("选择你钟爱的工作台质感", "Choose your workspace atmosphere")}</h2>
                <p>{t("点选即可实时预览光影与琉璃质感，后续可随时在设置中切换。", "Preview light and obsidian glass live — switch anytime in Settings.")}</p>
              </header>

              <div className="oc-oobe-theme-grid" role="radiogroup" aria-label={t("外观主题", "Appearance")}>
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
                    <button
                      key={item.id}
                      type="button"
                      role="radio"
                      aria-checked={active}
                      className="oc-oobe-theme-tile"
                      data-active={active}
                      onClick={() => pickTheme(item.id)}
                    >
                      <div className={`oc-oobe-mini-ui oc-oobe-mini-${item.preview}`} aria-hidden="true">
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
                            <span className="oc-oobe-check">
                              <Check size={12} />
                            </span>
                          )}
                        </div>
                        <small>{item.desc}</small>
                      </div>
                    </button>
                  );
                })}
              </div>

              <footer className="oc-oobe-footer">
                <Button type="button" variant="ghost" onClick={() => go(0)}>
                  <ArrowLeft size={16} />
                  {t("上一步", "Back")}
                </Button>
                <Button type="button" className="oc-oobe-primary-btn" onClick={() => go(2)}>
                  {t("下一步", "Continue")}
                  <ArrowRight size={16} />
                </Button>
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
            >
              <header className="oc-oobe-head">
                <span className="oc-oobe-kicker">
                  <Zap size={13} />
                  {t("算力唤醒", "Hardware discovery")}
                </span>
                <h2>{t("已识别你的本地算力阵列", "Your local compute is ready")}</h2>
                <p>
                  {t(
                    "Studio 已自动完成 GPU、显存与运行环境探测，为你匹配最佳零参数加速预设。",
                    "Studio inspected your GPUs, VRAM, and runtime to match zero-config acceleration presets.",
                  )}
                </p>
              </header>

              <div className="oc-oobe-hw-grid">
                <motion.div
                  className="oc-oobe-hw-tile oc-oobe-hw-primary"
                  initial={{ opacity: 0, y: 12 }}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ ...SPRING.fluid, delay: 0.05 }}
                >
                  <div className="oc-oobe-hw-icon">
                    <Cpu size={20} />
                  </div>
                  <div className="oc-oobe-hw-copy">
                    <span className="oc-oobe-hw-label">{t("图形处理器", "GPU Array")}</span>
                    <strong>{gpuHeadline}</strong>
                    <div className="oc-oobe-hw-badges">
                      {totalVramGb > 0 && (
                        <span>
                          <SpringNumber value={totalVramGb} /> GB VRAM
                        </span>
                      )}
                      {probe?.gpu.driver && (
                        <span>
                          {t("驱动", "Driver")} {probe.gpu.driver}
                        </span>
                      )}
                      {probe?.gpu.control_available && (
                        <span className="good">{t("功耗调优已授权", "Power control ready")}</span>
                      )}
                    </div>
                  </div>
                </motion.div>

                <motion.div
                  className="oc-oobe-hw-tile"
                  initial={{ opacity: 0, y: 12 }}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ ...SPRING.fluid, delay: 0.11 }}
                >
                  <div className="oc-oobe-hw-icon">
                    <HardDrive size={19} />
                  </div>
                  <div className="oc-oobe-hw-copy">
                    <span className="oc-oobe-hw-label">{t("可用存储空间", "Available Storage")}</span>
                    <strong>
                      {probe ? bytes(probe.disk_free_bytes) : "—"}
                    </strong>
                    <small>
                      {probe?.has_runtime
                        ? t("1Cat-vLLM 推理环境已就绪", "1Cat-vLLM runtime validated")
                        : t("进入后支持一键安装 1Cat-vLLM", "One-click 1Cat-vLLM setup inside")}
                    </small>
                  </div>
                </motion.div>

                <motion.div
                  className="oc-oobe-hw-tile"
                  initial={{ opacity: 0, y: 12 }}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ ...SPRING.fluid, delay: 0.17 }}
                >
                  <div className="oc-oobe-hw-icon">
                    <Boxes size={19} />
                  </div>
                  <div className="oc-oobe-hw-copy">
                    <span className="oc-oobe-hw-label">{t("适配精选模型", "Verified Matches")}</span>
                    <strong>
                      {probe ? (
                        <>
                          <SpringNumber value={probe.matched_models_count} />{" "}
                          {t("款本机推荐", "models")}
                        </>
                      ) : (
                        "—"
                      )}
                    </strong>
                    <small>
                      {t("内置 DeepSeek Harness Agent · 即开即用", "Bundled DeepSeek Harness Agent")}
                    </small>
                  </div>
                </motion.div>
              </div>

              {!!probe?.recommended_models.length && (
                <motion.div
                  className="oc-oobe-rec-strip"
                  initial={{ opacity: 0, y: 10 }}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ ...SPRING.fluid, delay: 0.22 }}
                >
                  <span className="oc-oobe-rec-label">
                    {t("为本机甄选的旗舰模型", "Top picks for this machine")}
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
                <Button type="button" className="oc-oobe-primary-btn" onClick={() => go(3)}>
                  {t("下一步", "Continue")}
                  <ArrowRight size={16} />
                </Button>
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
            >
              <header className="oc-oobe-head">
                <span className="oc-oobe-kicker">
                  <ShieldCheck size={13} />
                  {t("安全与守护", "Security & Policy")}
                </span>
                <h2>
                  {replay
                    ? t("安全密钥已保护就绪", "Administrator security active")
                    : t("创建你的管理员密码", "Create your administrator password")}
                </h2>
                <p>
                  {replay
                    ? t(
                        "你正在重温引导流程，原有管理员密码保持不变，可在此调整启动偏好。",
                        "Replaying setup preview — your existing password stays intact.",
                      )
                    : t(
                        "用于保护模型管理、API 密钥与本机算力控制，全程保存在本地。",
                        "Protects model management, API keys, and GPU controls locally.",
                      )}
                </p>
              </header>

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
                      <strong>{t("管理员账户已配置", "Administrator configured")}</strong>
                      <small>{t("如需更改密码，可在「设置 → 服务策略」中随时修改。", "You can update your password anytime in Settings → Service policy.")}</small>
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
                          aria-label={showPassword ? t("隐藏密码", "Hide password") : t("显示密码", "Show password")}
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
                    <small>{t("系统重启后自动拉起模型服务，保持本地 API 随时在线", "Automatically warm up your last active model after reboot")}</small>
                  </div>
                  <Switch checked={restoreOnBoot} onCheckedChange={setRestoreOnBoot} />
                </label>

                <ErrorNotice error={error} />

                <footer className="oc-oobe-footer">
                  <Button type="button" variant="ghost" onClick={() => go(2)}>
                    <ArrowLeft size={16} />
                    {t("上一步", "Back")}
                  </Button>
                  <Button type="submit" className="oc-oobe-primary-btn">
                    {t("下一步", "Continue")}
                    <ArrowRight size={16} />
                  </Button>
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
            >
              <motion.div
                className="oc-oobe-ready-orb"
                initial={{ scale: 0.72, opacity: 0 }}
                animate={{ scale: 1, opacity: 1 }}
                transition={SPRING.fluid}
              >
                <Sparkles size={26} />
              </motion.div>

              <h2>{t("一切就绪，欢迎来到 1Cat Studio", "All set. Welcome to 1Cat Studio")}</h2>
              <p className="oc-oobe-ready-sub">
                {t(
                  "已为你完成偏好与算力就绪校验，随时开启高速本地推理与 Agent 体验。",
                  "Preferences and hardware are calibrated. Step into high-speed local inference and Agent.",
                )}
              </p>

              <div className="oc-oobe-summary-pills">
                <span>{locale === "zh-CN" ? "简体中文" : "English"}</span>
                <span>
                  {theme === "dark"
                    ? t("深邃曜石", "Obsidian")
                    : theme === "light"
                      ? t("晴朗琉璃", "Luminous Light")
                      : t("跟随系统", "Auto Theme")}
                </span>
                {gpus.length > 0 && (
                  <span>
                    {gpus.length}× GPU · {totalVramGb} GB
                  </span>
                )}
                <span>{t("管理员保护已就绪", "Protected")}</span>
              </div>

              <div className="oc-oobe-dest-grid" role="radiogroup" aria-label={t("首屏入口", "Starting destination")}>
                <button
                  type="button"
                  role="radio"
                  aria-checked={destination === "/models"}
                  className="oc-oobe-dest-tile"
                  data-active={destination === "/models"}
                  onClick={() => setDestination("/models")}
                >
                  <Boxes size={18} />
                  <div>
                    <strong>{t("前往模型库", "Explore Model Library")}</strong>
                    <small>{t("一键下载并启动推荐模型", "Download & launch verified models")}</small>
                  </div>
                </button>
                <button
                  type="button"
                  role="radio"
                  aria-checked={destination === "/chat"}
                  className="oc-oobe-dest-tile"
                  data-active={destination === "/chat"}
                  onClick={() => setDestination("/chat")}
                >
                  <MessageSquare size={18} />
                  <div>
                    <strong>{t("直接进入工作台", "Open Workspace")}</strong>
                    <small>{t("开始对话与 DeepSeek Harness Agent", "Jump into Chat & Agent")}</small>
                  </div>
                </button>
              </div>

              <ErrorNotice error={error} />

              <footer className="oc-oobe-footer">
                <Button type="button" variant="ghost" onClick={() => go(3)} disabled={submitting}>
                  <ArrowLeft size={16} />
                  {t("上一步", "Back")}
                </Button>
                <Button
                  type="button"
                  className="oc-oobe-launch-btn"
                  disabled={submitting}
                  onClick={() => void launchWorkspace()}
                >
                  {submitting ? (
                    <LoaderCircle size={17} className="animate-spin" />
                  ) : (
                    <Sparkles size={17} />
                  )}
                  {t("开启 1Cat Studio", "Enter 1Cat Studio")}
                </Button>
              </footer>
            </motion.section>
          )}
        </AnimatePresence>
      </motion.main>
    </div>
  );
}

/**
 * Ceremonial fluid iris & luminous bloom veil that seamlessly unveils the live Studio workspace.
 * Pure GPU-composited transforms/opacity for buttery 120Hz/240Hz playback.
 */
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
    const total = enabled ? 1050 : 120;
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
              ? { duration: 0.62, delay: 0.42, ease: [0.22, 1, 0.36, 1] }
              : { duration: 0.1 }
          }
        >
          <motion.div
            className="oc-ceremony-bloom"
            initial={{ scale: 0.35, opacity: 0.9 }}
            animate={{ scale: 3.1, opacity: 0 }}
            transition={
              enabled
                ? { duration: 0.96, ease: [0.16, 1, 0.3, 1] }
                : { duration: 0.1 }
            }
          />
          <motion.div
            className="oc-ceremony-ring"
            initial={{ scale: 0.62, opacity: 0.85 }}
            animate={{ scale: 2.35, opacity: 0 }}
            transition={
              enabled
                ? { duration: 0.88, delay: 0.08, ease: [0.22, 1, 0.36, 1] }
                : { duration: 0.1 }
            }
          />
          <motion.div
            className="oc-ceremony-emblem"
            initial={{ scale: 0.78, opacity: 0 }}
            animate={{ scale: [0.78, 1.06, 1.18], opacity: [0, 1, 0] }}
            transition={
              enabled
                ? { duration: 0.85, times: [0, 0.42, 1], ease: [0.22, 1, 0.36, 1] }
                : { duration: 0.1 }
            }
          >
            <img src="/onecat.jpg?v=20260907b" alt="" draggable={false} />
            <span>{t("欢迎来到 1Cat Studio", "Welcome to 1Cat Studio")}</span>
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>
  );
}
