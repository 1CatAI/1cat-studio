// SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
import { Suspense, lazy, useEffect, useState } from "react";
import {
  createRootRoute,
  createRoute,
  createRouter,
  Link,
  RouterProvider,
  useNavigate,
} from "@tanstack/react-router";
import { Eye, EyeOff, LoaderCircle } from "lucide-react";
import { Button } from "@/onecat/ui";
import { Input } from "@/onecat/ui";
import { TooltipProvider } from "@/onecat/ui";
import { Toaster } from "sonner";
import { motion } from "motion/react";
import { SPRING } from "./motion";
import { useQuery, mutation, type Engine, type Model, type Profile, type Runtime } from "./api";
import { ErrorNotice, Field, useText } from "./common";
import { Shell } from "./workspace-shell";
import { SetupPage } from "./setup";
import { ModelsPage } from "./models-page";
import { ChatPage } from "./chat-page";
import { AgentPage } from "./agent-page";
import { PerformancePage } from "./performance-page";
import { ServicePage } from "./service-page";
import { SettingsPage, applyTheme } from "./settings-page";
import {
  CeremonialLaunchCurtain,
  OnboardingExperience,
  type OnboardingDestination,
} from "./onboarding";
const CreativePage = lazy(() => import("./creative/page"));
const CanvasPage = lazy(() => import("./canvas/page"));

function HomeEntry() {
  const navigate = useNavigate();
  const { data: engine } = useQuery<Engine>("/api/inference/status");
  const { data: runtimes } = useQuery<{ items: Runtime[] }>("/api/runtimes");
  const { data: models } = useQuery<{ items: Model[] }>("/api/models/list");
  const { data: profiles } = useQuery<{ items: Profile[] }>("/api/profiles");
  const ready =
    engine?.state === "ready" ||
    engine?.state === "loading" ||
    !!profiles?.items.length ||
    (!!runtimes?.items.some((r) => r.validated) && !!models?.items.length);
  const needsModel =
    !ready && !!runtimes?.items.some((r) => r.validated);
  useEffect(() => {
    if (ready) {
      void navigate({ to: "/chat", replace: true });
    } else if (needsModel && models !== undefined && profiles !== undefined) {
      void navigate({ to: "/models", replace: true });
    }
  }, [ready, needsModel, models, profiles, navigate]);
  if (ready || (needsModel && models !== undefined && profiles !== undefined)) {
    return (
      <div className="oc-empty">
        <LoaderCircle className="animate-spin" />
      </div>
    );
  }
  if (runtimes === undefined) {
    return (
      <div className="oc-empty">
        <LoaderCircle className="animate-spin" />
      </div>
    );
  }
  return <SetupPage />;
}

const rootRoute = createRootRoute({ component: Shell });
const indexRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/",
  component: HomeEntry,
});
const chatRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/chat",
  validateSearch: (search: Record<string, unknown>): { thread?: string; draft?: string } => ({
    thread: typeof search.thread === "string" ? search.thread : undefined,
    draft: typeof search.draft === "string" ? search.draft : undefined,
  }),
  component: ChatPage,
});
const canvasRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/canvas",
  component: () => (
    <Suspense
      fallback={
        <div className="oc-empty">
          <LoaderCircle className="animate-spin" />
        </div>
      }
    >
      <CanvasPage />
    </Suspense>
  ),
});
const creativeRoute = createRoute({
  getParentRoute: () => rootRoute, path: "/creative",
  component: () => <Suspense fallback={<div className="oc-empty"><LoaderCircle className="animate-spin" /></div>}><CreativePage /></Suspense>,
});
const modelsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/models",
  component: ModelsPage,
});
const agentRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/agent",
  validateSearch: (search: Record<string, unknown>) => ({
    task: typeof search.task === "string" ? search.task : undefined,
    source: typeof search.source === "string" ? search.source : undefined,
  }),
  component: AgentPage,
});
const performanceRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/performance",
  component: PerformancePage,
});
const serviceRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/service",
  component: ServicePage,
});
const settingsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/settings",
  component: SettingsPage,
});
const setupRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/setup",
  component: SetupPage,
});
const loginRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/login",
  component: HomeEntry,
});
const router = createRouter({
  routeTree: rootRoute.addChildren([
    indexRoute,
    chatRoute,
    canvasRoute,
    creativeRoute,
    agentRoute,
    modelsRoute,
    performanceRoute,
    serviceRoute,
    settingsRoute,
    setupRoute,
    loginRoute,
  ]),
  defaultNotFoundComponent: () => (
    <div className="oc-empty">
      <h1>404</h1>
      <Link to="/chat">1Cat Studio</Link>
    </div>
  ),
});
// This application intentionally has its own entrypoint; the upstream router is not initialized.

export function App() {
  const t = useText();
  const { data, error, refresh } = useQuery<{
    initialized: boolean;
    authenticated: boolean;
  }>("/api/auth/status");
  const [replayOnboarding, setReplayOnboarding] = useState(() => {
    try {
      return new URLSearchParams(window.location.search).get("onboarding") === "1";
    } catch {
      return false;
    }
  });
  const [replayLaunching, setReplayLaunching] = useState(false);
  const [ceremony, setCeremony] = useState(false);
  const [pendingDest, setPendingDest] = useState<OnboardingDestination | null>(null);
  useEffect(() => {
    window.addEventListener("onecat:auth-expired", refresh);
    return () => window.removeEventListener("onecat:auth-expired", refresh);
  }, [refresh]);
  useEffect(() => {
    const openReplay = () => setReplayOnboarding(true);
    window.addEventListener("onecat:replay-onboarding", openReplay);
    return () => window.removeEventListener("onecat:replay-onboarding", openReplay);
  }, []);
  useEffect(() => {
    if (data?.authenticated && pendingDest) {
      const target = pendingDest;
      setPendingDest(null);
      void router.navigate({ to: target, replace: true });
    }
  }, [data?.authenticated, pendingDest]);
  const [password, setPassword] = useState(""),
    [showPassword, setShowPassword] = useState(false),
    [busy, setBusy] = useState(false),
    [loginError, setLoginError] = useState("");
  useEffect(() => {
    const theme = localStorage.getItem("onecat_theme") || "system";
    applyTheme(theme);
    const media = window.matchMedia("(prefers-color-scheme: dark)");
    const update = () => {
      if ((localStorage.getItem("onecat_theme") || "system") === "system")
        applyTheme("system");
    };
    media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, []);
  return (
    <TooltipProvider>
      <Toaster
        richColors
        position="top-center"
        toastOptions={{
          style: {
            borderRadius: "999px",
            padding: "10px 18px",
            backdropFilter: "blur(24px) saturate(180%)",
            boxShadow: "var(--oc-shadow-float)",
            border: "1px solid var(--oc-glass-border)",
          },
        }}
      />
      {!data ? (
        <div className="oc-login-screen">
          <img
            className="oc-brand-logo oc-login-logo"
            src="/onecat.jpg?v=20260907b"
            alt=""
            draggable={false}
          />
          <h1>1Cat Studio</h1>
          {error ? (
            <ErrorNotice error={error} />
          ) : (
            <LoaderCircle className="animate-spin" />
          )}
          <Button variant="outline" onClick={refresh}>
            {t("重试连接", "Retry connection")}
          </Button>
        </div>
      ) : !data.initialized ? (
        <OnboardingExperience
          onComplete={(dest) => {
            setCeremony(true);
            setPendingDest(dest);
            refresh();
          }}
        />
      ) : data.authenticated ? (
        <>
          <motion.div
            className="oc-workspace-reveal"
            initial={ceremony ? { scale: 0.985, y: 12, opacity: 0 } : false}
            animate={
              replayOnboarding && !replayLaunching
                ? { scale: 0.985, y: 12, opacity: 0.45 }
                : { scale: 1, y: 0, opacity: 1 }
            }
            transition={
              ceremony || replayOnboarding || replayLaunching
                ? { duration: 0.62, ease: [0.22, 1, 0.36, 1] }
                : { duration: 0 }
            }
          >
            <RouterProvider router={router} />
          </motion.div>
          {replayOnboarding && (
            <OnboardingExperience
              replay
              onCancelReplay={() => {
                setReplayLaunching(false);
                setReplayOnboarding(false);
                try {
                  const url = new URL(window.location.href);
                  if (url.searchParams.has("onboarding")) {
                    url.searchParams.delete("onboarding");
                    window.history.replaceState({}, "", url.toString());
                  }
                } catch {
                  /* ignore */
                }
              }}
              onPrewarmDestination={(dest) => {
                void router.navigate({ to: dest });
              }}
              onRevealStart={() => {
                setReplayLaunching(true);
              }}
              onComplete={() => {
                setReplayOnboarding(false);
                setReplayLaunching(false);
                try {
                  const url = new URL(window.location.href);
                  if (url.searchParams.has("onboarding")) {
                    url.searchParams.delete("onboarding");
                    window.history.replaceState({}, "", url.toString());
                  }
                } catch {
                  /* ignore */
                }
              }}
            />
          )}
          <CeremonialLaunchCurtain active={ceremony} onDone={() => setCeremony(false)} />
        </>
      ) : (
        <div className="oc-login-screen">
          <motion.form
            className="oc-login"
            initial={{ opacity: 0, y: 18, scale: 0.97 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            transition={SPRING.sheet}
            onSubmit={async (e) => {
              e.preventDefault();
              setBusy(true);
              setLoginError("");
              try {
                await mutation("/api/auth/login", { password });
                setPassword("");
                refresh();
              } catch (error) {
                const msg = (error as Error).message;
                setLoginError(
                  msg === "Incorrect password"
                    ? t("密码错误，请重试", "Incorrect password")
                    : msg,
                );
              } finally {
                setBusy(false);
              }
            }}
          >
            <img
              className="oc-brand-logo oc-login-logo"
              src="/onecat.jpg?v=20260907b"
              alt=""
              draggable={false}
            />
            <h1>1Cat Studio</h1>
            <p>{t("登录本地推理工作台", "Sign in to your inference workbench")}</p>
            <Field label={t("密码", "Password")}>
              <div style={{ position: "relative" }}>
                <Input
                  type={showPassword ? "text" : "password"}
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  placeholder={t("请输入管理员密码", "Enter administrator password")}
                  minLength={1}
                  maxLength={256}
                  autoComplete="current-password"
                  style={{ paddingRight: 40 }}
                  required
                  autoFocus
                />
                <button
                  type="button"
                  aria-label={showPassword ? t("隐藏密码", "Hide password") : t("显示密码", "Show password")}
                  onClick={() => setShowPassword((v) => !v)}
                  style={{
                    position: "absolute",
                    right: 10,
                    top: "50%",
                    transform: "translateY(-50%)",
                    color: "var(--muted-foreground)",
                    display: "inline-flex",
                    padding: 4,
                  }}
                >
                  {showPassword ? <EyeOff size={16} /> : <Eye size={16} />}
                </button>
              </div>
            </Field>
            <ErrorNotice error={loginError} />
            <Button type="submit" disabled={busy}>
              {busy && <LoaderCircle className="animate-spin" />}
              {t("登录", "Sign in")}
            </Button>
            <small>
              1Cat-vLLM · {t("本地 AI 工作台", "Local AI workspace")}
            </small>
          </motion.form>
        </div>
      )}
    </TooltipProvider>
  );
}
