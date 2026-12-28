# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import json
import logging
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import tarfile
import threading
import time
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse

from . import __version__, auth, db, diagnostic_mode, engine, gpu, log_diagnostics, models, native_rt, proxy, runtimes, ssh_assist, telemetry, updates
from .config import automatic_gpu_actions, frontend_dist, initialize_paths, state_root
from .jobs import TERMINAL, create_job, list_jobs, request_cancel
from .network import lan_api_urls, permits_api_listener
from .schemas import (
    BenchmarkRequest,
    HardwareSetting,
    Profile,
    RuntimeImport,
    SetupRequest,
    StudioSettings,
)

_download_lock = threading.Lock()
_runtime_install_lock = threading.Lock()


def public_runtime(record: dict) -> dict:
    return {k: v for k, v in record.items() if k != "environment"}


def startup_state() -> dict:
    if platform.system() != "Linux":
        return {"service_enabled": False, "linger_enabled": False, "user": ""}
    import pwd

    user = pwd.getpwuid(os.getuid()).pw_name
    try:
        service = subprocess.run(
            ["systemctl", "--user", "is-enabled", "onecat-studio.service"],
            capture_output=True, text=True, timeout=3,
        )
        linger = subprocess.run(
            ["loginctl", "show-user", user, "--property=Linger", "--value"],
            capture_output=True, text=True, timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"service_enabled": False, "linger_enabled": False, "user": user}
    return {
        "service_enabled": service.returncode == 0 and service.stdout.strip() == "enabled",
        "linger_enabled": linger.returncode == 0 and linger.stdout.strip() == "yes",
        "user": user,
    }


def scheduled_job(kind: str, payload: dict) -> dict:
    if updates.activating():
        raise ValueError("Studio 正在更新 / Studio is updating")
    from .model_switch import KINDS, schedule

    if kind in KINDS:
        return schedule(kind, payload)
    list_jobs()
    for existing in db.all_records("jobs"):
        same_payload = existing.get("payload") == payload
        if kind == "install_runtime" and payload.get("release_id"):
            # Release notes can change during installation; the immutable asset
            # identity is what determines whether this is already being installed.
            same_payload = existing.get("payload", {}).get("release_id") == payload["release_id"]
        if (
            existing["state"] not in TERMINAL
            and existing["kind"] == kind
            and same_payload
        ):
            return {k: v for k, v in existing.items() if k != "payload"}
    result = create_job(kind, payload)
    return {k: v for k, v in result.items() if k != "payload"}


def boot_restore_allowed():
    return os.environ.get("ONECAT_BOOT_MODEL_RESTORE", "1" if automatic_gpu_actions() else "0") == "1"


def restore_model_on_boot(previous: dict | None = None):
    if not boot_restore_allowed():
        return
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return
    if db.get("engine", "boot_restore", {}).get("boot_id") == boot:
        return
    if previous is None:
        previous = engine.private_state()
    profile = previous.get("profile_id")
    was_loaded = previous.get("state") == "ready" or (
        previous.get("state") in {"failed", "unavailable"} and previous.get("ready_at")
    )
    if (db.settings()["restore_model_on_boot"] and was_loaded and profile
            and db.get("profiles", profile) and not db.get("engine", "hardware_recovery")
            and engine.status().get("state") in {"stopped", "failed"}):
        try:
            scheduled_job("start_model", {"profile_id": profile})
        except (HTTPException, ValueError):
            logging.getLogger(__name__).exception("Could not queue model restore at boot")
    db.put("engine", "boot_restore", {"boot_id": boot})


async def lifecycle_monitor():
    log = logging.getLogger("onecat.lifecycle_monitor")
    # Reconciliation (or an early status poll) can mark the previous boot's PID
    # as stopped. Preserve its readiness before yielding, but check live state later.
    boot_state = engine.private_state()
    await asyncio.sleep(2)
    while updates.activating():
        await asyncio.sleep(2)

    async def _run_startup_step(name: str, fn) -> None:
        try:
            await asyncio.to_thread(fn)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("lifecycle_monitor startup step failed: %s", name)

    await _run_startup_step("register_staged_ota_runtime", runtimes.register_staged_ota_runtime)
    await _run_startup_step("auto_register_native_v2_if_absent", runtimes.auto_register_native_v2_if_absent)
    await _run_startup_step("refresh_incomplete_metadata", runtimes.refresh_incomplete_metadata)
    from .catalog import backfill_default_profiles
    from .portable_gpu import rebind

    await _run_startup_step("rebind", rebind)
    await _run_startup_step("backfill_default_profiles", backfill_default_profiles)
    from .adopt import reconcile

    if automatic_gpu_actions():
        await _run_startup_step("gpu.recover_interrupted", gpu.recover_interrupted)
        await _run_startup_step("adopt.reconcile", reconcile)
        from .gpu_control import reconcile_saved

        await _run_startup_step("gpu_control.reconcile_saved", reconcile_saved)
    elif os.environ.get("ONECAT_STUDIO_ATTACH_PORT"):
        await _run_startup_step("adopt.reconcile", reconcile)
    await _run_startup_step("restore_model_on_boot", lambda: restore_model_on_boot(boot_state))
    del boot_state

    auto_restart_timestamps: dict[str, list[float]] = {}
    last_handled_crash_at: dict[str, float] = {}
    pending_restart_at: dict[str, float] = {}
    pending_crash_at: dict[str, float] = {}
    while True:
        await asyncio.sleep(2)
        try:
            if updates.activating():
                continue
            if os.environ.get("ONECAT_STUDIO_ATTACH_PORT"):
                await asyncio.to_thread(reconcile)
            from .lifecycle import reconcile_owned

            if automatic_gpu_actions():
                await asyncio.to_thread(reconcile_owned)
            jobs = list_jobs()
            maintenance = db.get("engine", "maintenance")
            if maintenance:
                job = next((j for j in jobs if j["id"] == maintenance["job_id"]), None)
                if not job or job["state"] in TERMINAL:
                    db.delete("engine", "maintenance")
            state = engine.status()
            if automatic_gpu_actions() and state.get("adopted_service") and state.get("state") == "stopped":
                await asyncio.to_thread(reconcile)
            settings = db.settings()
            idle = settings.get("idle_unload_minutes", 0)
            now = time.time()
            if automatic_gpu_actions() and idle and not state.get("maintenance"):
                ready_list = engine.ready_instances()
                if ready_list:
                    for inst in ready_list:
                        alias = (inst.get("profile") or {}).get("served_model_name")
                        last_req = float(inst.get("last_request_at") or inst.get("ready_at") or now)
                        if (
                            not engine.active_requests(model=alias)
                            and now - last_req > idle * 60
                        ):
                            iid = engine.instance_id_of(inst)
                            stop_payload = {"instance_id": iid} if iid else {}
                            try:
                                scheduled_job("stop_model", stop_payload)
                            except HTTPException:
                                pass
                elif state.get("state") == "ready":
                    if (
                        not engine.active_requests()
                        and now - float(state.get("last_request_at") or now) > idle * 60
                    ):
                        try:
                            scheduled_job("stop_model", {})
                        except HTTPException:
                            pass

            has_active_engine_job = any(
                j.get("kind") in {"start_model", "stop_model"} and j.get("state") not in TERMINAL
                for j in jobs
            )
            tracked = engine.list_instances()
            candidates = list(tracked)
            if not candidates and state.get("profile_id"):
                candidates = [state]
            for inst in candidates:
                pid_key = str(inst.get("profile_id") or "")
                if not pid_key:
                    continue
                if inst.get("state") == "ready":
                    pending_restart_at.pop(pid_key, None)
                    pending_crash_at.pop(pid_key, None)
                    continue
                if (
                    automatic_gpu_actions()
                    and settings.get("auto_restart_on_crash")
                    and inst.get("state") == "failed"
                    and inst.get("crashed_at")
                    and not state.get("maintenance")
                    and not inst.get("adopted_service")
                    and not has_active_engine_job
                ):
                    crashed_at = float(inst["crashed_at"])
                    ts_list = [ts for ts in auto_restart_timestamps.get(pid_key, []) if now - ts < 600]
                    auto_restart_timestamps[pid_key] = ts_list
                    if crashed_at > last_handled_crash_at.get(pid_key, 0.0) and crashed_at != pending_crash_at.get(pid_key, 0.0):
                        if len(ts_list) < 3:
                            backoff = (5, 15, 30)[len(ts_list)]
                            pending_restart_at[pid_key] = now + backoff
                            pending_crash_at[pid_key] = crashed_at
                        else:
                            last_handled_crash_at[pid_key] = crashed_at
                            pending_restart_at.pop(pid_key, None)
                    if (
                        pid_key in pending_restart_at
                        and crashed_at == pending_crash_at.get(pid_key)
                        and now >= pending_restart_at[pid_key]
                    ):
                        if db.get("profiles", pid_key):
                            try:
                                scheduled_job(
                                    "start_model",
                                    {"profile_id": pid_key, "auto_restart": True},
                                )
                                ts_list.append(now)
                            except HTTPException:
                                pass
                        last_handled_crash_at[pid_key] = crashed_at
                        pending_restart_at.pop(pid_key, None)
                        pending_crash_at.pop(pid_key, None)
                elif inst.get("state") != "failed":
                    pending_restart_at.pop(pid_key, None)
                    pending_crash_at.pop(pid_key, None)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("lifecycle_monitor iteration error")


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    initialize_paths()
    from .decode_metrics import aggregator as decode_aggregator

    decode_aggregator.reset()
    from .migrations import upgrade

    upgrade()
    from . import chat_runs

    chat_runs.recover()
    from .agent import tasks as agent_tasks

    agent_tasks.recover()
    # An interrupted proxy cannot still own a request after manager restart.
    with db.connect() as conn:
        conn.execute(
            "UPDATE requests SET status=499,error='Manager restarted' WHERE status IS NULL"
        )
        conn.execute(
            "UPDATE requests SET metrics=json_set(metrics, '$.pending', json('false')) WHERE metrics IS NOT NULL"
        )
    from . import ssh_assist

    await asyncio.to_thread(ssh_assist.reconcile_on_startup)
    from .adopt import attach_from_env

    await asyncio.to_thread(attach_from_env)
    monitor = asyncio.create_task(lifecycle_monitor())
    sampler = asyncio.create_task(telemetry.monitor())
    diag_monitor = asyncio.create_task(diagnostic_mode.monitor())
    from .creative import services as creative_services

    creative_monitor = asyncio.create_task(creative_services.monitor())
    try:
        yield
    finally:
        with contextlib.suppress(Exception):
            await asyncio.to_thread(ssh_assist.stop)
        monitor.cancel()
        sampler.cancel()
        diag_monitor.cancel()
        creative_monitor.cancel()
        await chat_runs.shutdown()
        await agent_tasks.shutdown()
        tasks = list(proxy.pending)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        with contextlib.suppress(asyncio.CancelledError):
            await monitor
        with contextlib.suppress(asyncio.CancelledError):
            await sampler
        with contextlib.suppress(asyncio.CancelledError):
            await diag_monitor
        with contextlib.suppress(asyncio.CancelledError):
            await creative_monitor


def create_app() -> FastAPI:
    app = FastAPI(
        title="1Cat Studio", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None
    )
    listener = db.settings()
    app.state.lan_api_only = False
    app.state.listen_host = listener["host"]
    app.state.listen_port = listener["port"]
    from .agent.api import router as agent_router

    from .agent.desktop import router as desktop_router
    app.include_router(desktop_router)
    app.include_router(agent_router)
    from .creative.api import router as creative_router

    app.include_router(creative_router)
    management_write = asyncio.Lock()

    @app.middleware("http")
    async def serialize_management(request, call_next):
        if app.state.lan_api_only and not permits_api_listener(
            request.client.host if request.client else "", request.url.path
        ):
            return JSONResponse({"detail": "This endpoint is available locally only"}, status_code=403)
        t0 = time.monotonic()
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            with (updates.updates_root() / "admission.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    if updates.activating():
                        raise BlockingIOError
                except BlockingIOError:
                    return JSONResponse(
                        {"detail": "Studio 正在更新，请稍后重试 / Studio is updating"},
                        status_code=503, headers={"Retry-After": "5"},
                    )
                response = await management(request, call_next)
        else:
            response = await call_next(request)
        try:
            path = request.url.path
            if (
                response.status_code >= 400
                and path.startswith("/api/")
                and not path.startswith("/api/auth/")
                and not path.startswith("/api/diagnostics/")
                and diagnostic_mode.is_enabled()
            ):
                detail = ""
                body_bytes = getattr(response, "body", None)
                if isinstance(body_bytes, (bytes, bytearray)) and len(body_bytes) <= 8192:
                    detail = body_bytes.decode("utf-8", errors="replace")
                diagnostic_mode.record_event(
                    "api_error",
                    f"{request.method} {path} -> HTTP {response.status_code}",
                    {
                        "method": request.method,
                        "path": path,
                        "status": response.status_code,
                        "latency_ms": round((time.monotonic() - t0) * 1000, 1),
                        "response": detail[:2000],
                    },
                    severity="error" if response.status_code >= 500 else "warning",
                )
        except Exception:
            pass
        return response

    async def management(request, call_next):
        if (
            request.method not in {"GET", "HEAD", "OPTIONS"}
            and request.url.path.startswith("/api/")
            and request.url.path not in {"/api/inference/generate/stream", "/api/creative/assets"}
            # A repository import owns a fresh project UUID. It must not hold
            # the management lock while downloading and block task cancellation.
            and not (request.method == "POST" and request.url.path == "/api/agent/projects")
            and not request.url.path.startswith("/api/diagnostics/")
        ):
            async with management_write:
                return await call_next(request)
        return await call_next(request)

    @app.exception_handler(ValueError)
    async def bad_value(request, error):
        return JSONResponse({"detail": str(error)}, status_code=400)

    def _disk_full_response():
        try:
            free = shutil.disk_usage(state_root()).free
        except OSError:
            free = 0
        free_mb = max(0, int(free // (1024 * 1024)))
        return JSONResponse(
            {
                "detail": (
                    f"系统磁盘空间已满（剩余 {free_mb} MB），Studio 数据库无法写入。"
                    "请清理磁盘空间或删除未完成的模型文件后刷新页面 / "
                    f"Disk is full ({free_mb} MB free); Studio database cannot write. "
                    "Free disk space or remove incomplete model files, then refresh."
                )
            },
            status_code=507,
        )

    @app.exception_handler(sqlite3.OperationalError)
    async def sqlite_io_error(request, error):
        msg = str(error).lower()
        try:
            low_disk = shutil.disk_usage(state_root()).free < 64 * 1024 * 1024
        except OSError:
            low_disk = False
        if "full" in msg or ("disk i/o error" in msg and low_disk):
            return _disk_full_response()
        raise error

    @app.exception_handler(OSError)
    async def os_disk_full(request, error):
        if getattr(error, "errno", None) == errno.ENOSPC:
            return _disk_full_response()
        raise error

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request, error):
        return JSONResponse(
            {
                "detail": [
                    {"loc": e["loc"], "msg": e["msg"], "type": e["type"]} for e in error.errors()
                ]
            },
            status_code=422,
        )

    @app.get("/api/health")
    def health():
        return {"status": "ok", "product": "1Cat Studio", "version": __version__,
                "release": updates.installed_version()}

    @app.get("/api/auth/status")
    def auth_status(request: Request):
        authenticated = False
        with contextlib.suppress(HTTPException):
            authenticated = auth.require_admin(request)["scope"] == "admin"
        return {"initialized": db.get("auth", "admin") is not None, "authenticated": authenticated}

    @app.get("/api/onboarding/probe")
    def onboarding_probe(request: Request):
        initialized = db.get("auth", "admin") is not None
        if initialized:
            auth.require_admin(request)
        root = state_root()
        disk = shutil.disk_usage(root)
        snap = None
        if telemetry.samples:
            latest = telemetry.samples[-1]
            if latest.get("available") and time.time() - latest.get("timestamp", 0) <= 4.0:
                snap = latest
        if snap is None:
            snap = gpu.snapshot()
        gpus_out = [
            {
                "index": g.get("index"),
                "name": g.get("name"),
                "memory_total_mib": g.get("memory_total_mib"),
                "driver_version": snap.get("driver"),
            }
            for g in (snap.get("gpus") or [])
        ]
        matched_count = 0
        recommended = []
        with contextlib.suppress(Exception):
            from .catalog import supported

            items = [item for item in (supported().get("items") or []) if item.get("downloadable")]
            matches = [
                item
                for item in items
                if item.get("fits_vram") is not False
                and all(
                    str(reason).startswith("需要运行环境 / Requires runtime:")
                    for reason in (item.get("reasons") or [])
                )
            ]
            matched_count = len(matches)
            for item in (matches or items)[:3]:
                recommended.append(
                    {
                        "id": item.get("id"),
                        "name": item.get("name"),
                        "family": item.get("family"),
                        "quantization": item.get("quantization"),
                        "bytes": item.get("bytes"),
                        "features": (item.get("features") or [])[:3],
                    }
                )
        return {
            "version": __version__,
            "initialized": initialized,
            "platform": platform.system(),
            "disk_free_bytes": disk.free,
            "disk_total_bytes": disk.total,
            "gpu": {
                "gpus": gpus_out,
                "driver": snap.get("driver"),
                "control_available": gpu.control_available(),
            },
            "has_runtime": any(r.get("validated") for r in db.all_records("runtimes")),
            "has_models": bool(db.all_records("models")),
            "models_count": len(db.all_records("models")),
            "matched_models_count": matched_count,
            "recommended_models": recommended,
        }

    @app.post("/api/auth/setup")
    def setup(payload: SetupRequest, request: Request, response: Response):
        if request.headers.get("origin") and request.headers["origin"].rstrip("/") != str(
            request.base_url
        ).rstrip("/"):
            raise HTTPException(403, "Cross-origin setup rejected")
        auth.initialize(payload.password)
        prefs = {
            k: v
            for k, v in (
                ("locale", payload.locale),
                ("theme", payload.theme),
                ("restore_model_on_boot", payload.restore_model_on_boot),
            )
            if v is not None
        }
        if prefs:
            current = db.settings()
            current.update(prefs)
            validated = StudioSettings.model_validate(current).model_dump()
            db.put("settings", "main", validated)
        token = auth.login(payload.password, request.client.host if request.client else "local")
        response.set_cookie(
            auth.COOKIE,
            token,
            httponly=True,
            samesite="strict",
            max_age=30 * 86400,
            secure=request.url.scheme == "https",
        )
        return {"ok": True}

    @app.post("/api/auth/login")
    def login(payload: dict, request: Request, response: Response):
        if request.headers.get("origin") and request.headers["origin"].rstrip("/") != str(
            request.base_url
        ).rstrip("/"):
            raise HTTPException(403, "Cross-origin login rejected")
        token = auth.login(
            str(payload.get("password", "")), request.client.host if request.client else "local"
        )
        response.set_cookie(
            auth.COOKIE,
            token,
            httponly=True,
            samesite="strict",
            max_age=30 * 86400,
            secure=request.url.scheme == "https",
        )
        return {"ok": True}

    @app.post("/api/auth/logout")
    def logout(response: Response, credential=Depends(auth.require_admin)):
        with db.connect() as conn:
            conn.execute("DELETE FROM credentials WHERE digest=?", (credential["digest"],))
        response.delete_cookie(auth.COOKIE)
        return {"ok": True}

    admin = APIRouter(prefix="/api", dependencies=[Depends(auth.require_admin)])

    @admin.get("/studio/capabilities")
    def capabilities():
        return {
            "product": "1Cat Studio",
            "version": __version__,
            "platform": platform.system(),
            "features": {
                "chat": True,
                "models": True,
                "downloads": True,
                "efficiency": True,
                "api": True,
                "training": False,
                "rag": False,
                "mcp": False,
                "images": True,
                "audio": False,
                "video": False,
            },
            "single_active_model": True,
            "gpu_control": gpu.control_available(),
            "automatic_gpu_actions": automatic_gpu_actions(),
            "startup": startup_state(),
            "upstream_commit": "afeb2778f4a7e43dc3a0bdf2d2323b8dba6fd13d",
        }

    @admin.get("/system")
    def system():
        root = state_root()
        disk = shutil.disk_usage(root)
        return {
            "platform": platform.platform(),
            "machine": platform.machine(),
            "disk_free_bytes": disk.free,
            "disk_total_bytes": disk.total,
            "state_directory": str(root),
            "gpu": gpu.snapshot(),
            "uv_available": runtimes.find_uv() is not None,
        }

    @admin.get("/gpu")
    def devices():
        return gpu.snapshot()

    @admin.get("/gpu/live")
    def live_devices(since: float = 0):
        state = engine.private_state()
        uuids = (
            (state.get("profile") or {}).get("gpu_uuids", [])
            if state.get("state") in {"loading", "ready", "stopping", "unavailable"}
            else []
        )
        return telemetry.live(uuids, since)

    @admin.get("/gpu/nvlink")
    def live_nvlink():
        return gpu.nvlink_snapshot()

    @admin.get("/system/live")
    def live_system():
        return telemetry.system_live()

    @admin.get("/inference/power-modes")
    def get_power_modes():
        from .gpu_control import status

        return status((engine.status().get("profile") or {}).get("gpu_uuids", []))

    @admin.get("/gpu/power-modes")
    def gpu_power_modes(gpu_uuids: Annotated[list[str] | None, Query()] = None):
        from .gpu_control import status

        return status(gpu_uuids)

    @admin.post("/gpu/power-mode")
    def gpu_power_mode(payload: dict):
        from .gpu_control import queue

        if payload.keys() - {"id", "gpu_uuids"} or not isinstance(payload.get("id"), str):
            raise ValueError("Provide a power mode ID and GPU UUIDs")
        return queue(payload.get("gpu_uuids"), mode=payload["id"])

    @admin.post("/gpu/settings")
    def gpu_settings(payload: dict):
        from .gpu_control import queue

        if payload.keys() - {"setting", "gpu_uuids"}:
            raise ValueError("Unknown GPU setting field")
        return queue(payload.get("gpu_uuids"), setting=payload.get("setting"))

    @admin.post("/inference/power-mode")
    def set_power_mode(payload: dict):
        from .gpu_control import queue

        state = engine.status()
        return queue(payload.get("gpu_uuids", (state.get("profile") or {}).get("gpu_uuids", [])), mode=str(payload.get("id", "")))

    @admin.post("/gpu/activate")
    def activate_machine_gpus(payload: dict | None = None):
        # Re-bind presets & creative services that were delivered bound to another machine's cards.
        from .activation import rebind_profiles

        body = payload or {}
        adapt_topology = bool(body.get("adapt_topology", True))
        return rebind_profiles(apply=True, adapt_topology=adapt_topology)

    @admin.get("/gpu/vram")
    def gpu_vram(gpu_uuids: Annotated[list[str] | None, Query()] = None):
        return gpu.vram_occupancy(gpu_uuids)

    @admin.post("/gpu/clear-vram")
    def gpu_clear_vram(payload: dict | None = None):
        body = payload or {}
        unknown = body.keys() - {"scope", "gpu_uuids", "pids"}
        if unknown:
            raise ValueError("Unknown clear-vram field: " + ", ".join(sorted(unknown)))
        scope = str(body.get("scope") or "external")
        uuids = body.get("gpu_uuids")
        if uuids is not None and (
            not isinstance(uuids, list) or any(not isinstance(u, str) for u in uuids)
        ):
            raise ValueError("gpu_uuids must be a list of strings")
        return gpu.clear_vram(scope=scope, gpu_uuids=uuids, pids=body.get("pids"))

    @admin.get("/gpu/control")
    def gpu_control_status():
        from .gpu_setup import status

        return status()

    @admin.post("/gpu/control/setup")
    def setup_gpu_control(payload: dict | None = None):
        from .gpu_setup import binding_request, status

        current = status()
        if current["available"] and not (payload or {}).get("rebind"):
            return {"available": True}
        if not current["bundled"] or not current["gpu_count"]:
            raise ValueError("GPU 控制组件或 NVIDIA GPU 不可用 / GPU component or NVIDIA GPUs unavailable")
        return scheduled_job("configure_gpu_helper", binding_request(payload or {}))

    @admin.post("/gpu/control/authorize")
    def authorize_gpu_control(payload: dict | None = None):
        from .gpu_setup import authorize_with_sudo, status

        current = status()
        if current["available"] and not (payload or {}).get("rebind"):
            return current
        if not current["bundled"] or not current["gpu_count"]:
            raise ValueError("GPU 控制组件或 NVIDIA GPU 不可用 / GPU component or NVIDIA GPUs unavailable")
        return authorize_with_sudo(payload or {})

    @admin.get("/settings")
    def get_settings():
        return {
            **db.settings(),
            "modelscope_token_set": bool(db.get("secrets", "modelscope", {}).get("token")),
        }

    @admin.put("/settings")
    def set_settings(request: Request, payload: dict):
        allowed = {
            "model_directory",
            "pack_cache_directory",
            "modelscope_endpoint",
            "idle_unload_minutes",
            "autostart_profile",
            "restore_model_on_boot",
            "auto_restart_on_crash",
            "telemetry_crash_reports",
            "host",
            "port",
            "locale",
            "theme",
        }
        if payload.keys() - allowed:
            raise ValueError("Unknown settings field")
        before = db.settings()
        values = StudioSettings.model_validate({**before, **payload}).model_dump()
        if values["autostart_profile"] and not db.get("profiles", values["autostart_profile"]):
            raise ValueError("Autostart profile does not exist")
        if "restore_model_on_boot" in payload:
            values["autostart_profile"] = None
        elif "autostart_profile" in payload:
            values["restore_model_on_boot"] = bool(values["autostart_profile"])
        if values["restore_model_on_boot"] and not before["restore_model_on_boot"] and not boot_restore_allowed():
            raise ValueError("此安装已禁用开机模型加载 / Boot model restore is disabled for this installation")
        directory = Path(values["model_directory"]).expanduser().resolve()
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise ValueError("Model directory is not available: " + str(error)) from error
        values["model_directory"] = str(directory)
        if values.get("pack_cache_directory"):
            cache_dir = Path(values["pack_cache_directory"]).expanduser().resolve()
            try:
                cache_dir.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                raise ValueError("Pack cache directory is not available: " + str(error)) from error
            values["pack_cache_directory"] = str(cache_dir)
        db.put("settings", "main", values)
        # In auto-bind mode (default systemd/CLI launch), uvicorn already listens on 0.0.0.0;
        # toggle lan_api_only live so switching between 0.0.0.0 and 127.0.0.1 takes effect immediately.
        explicit_bind = os.environ.get("ONECAT_STUDIO_BIND_MODE") == "explicit"
        if not explicit_bind:
            request.app.state.lan_api_only = values["host"] == "127.0.0.1"
            request.app.state.listen_host = values["host"]
        restart_required = (values["port"] != before["port"]) or (
            explicit_bind and values["host"] != before["host"]
        )
        return {**values, "restart_required": restart_required}

    @admin.put("/settings/modelscope-token")
    def modelscope_token(payload: dict):
        db.put("secrets", "modelscope", {"token": str(payload.get("token", "")) or None})
        return {"configured": bool(payload.get("token"))}

    @admin.get("/updates/progress")
    def update_progress():
        return {"current": updates.installed_version(), "status": updates.read_status(),
                "blocked_reason": updates.busy_reason()}

    @admin.get("/updates")
    def update_status(force: bool = False):
        from .updates import check

        return check(force=force)

    @admin.post("/updates/install")
    def update_install(payload: dict | None = None):
        from . import updates

        try:
            manifest = updates.fetch(force=True)
        except Exception as error:  # noqa: BLE001 - the channel is operator input
            raise HTTPException(409, "更新通道不可用 / Update channel failed: " + str(error)[:200])
        payload = payload or {}
        if payload.get("release_id") != updates.protocol.release_id(manifest):
            raise HTTPException(409, "版本信息已变化，请重新检查更新 / Check the release again")
        port = int(db.settings().get("port") or 8888)
        try:
            started = updates.start(manifest, port=port,
                                    switch_to_release=payload.get("switch_to_release") is True)
        except ValueError as error:
            raise HTTPException(409, str(error))
        return {"started": started, "check": updates.check()}

    @admin.get("/runtimes")
    def runtime_list():
        cached = db.get("runtime_release_catalog", "github", {})
        return {
            "items": [public_runtime(r) for r in db.all_records("runtimes")],
            "releases": cached.get("items", runtimes.RELEASES),
        }

    @admin.post("/runtimes/import")
    def runtime_import(payload: RuntimeImport):
        return scheduled_job("import_runtime", payload.model_dump())

    @admin.post("/runtimes/discover-v2")
    async def runtime_discover_v2():
        registered = await asyncio.to_thread(runtimes.auto_register_native_v2)
        return {
            "discovered": [public_runtime(r) for r in registered],
            "count": len(registered),
            "items": [public_runtime(r) for r in db.all_records("runtimes")],
        }

    @admin.get("/runtimes/releases")
    def runtime_releases(refresh: bool = False):
        from . import runtime_releases as releases

        catalog = releases.catalog(force=refresh)
        devices = gpu.snapshot()["gpus"]
        for item in catalog["items"]:
            problems = releases.availability(item, devices)
            installed = releases.installed_runtime(item)
            item.update(available=not problems, reasons=problems,
                        installed_runtime_id=installed["id"] if installed else None)
        return catalog

    @admin.post("/runtimes/install")
    def runtime_install(payload: dict | None = None):
        from . import runtime_releases as releases

        release_id = (payload or {}).get("release_id", runtimes.RELEASES[0]["id"])
        release = releases.resolve(release_id, gpu.snapshot()["gpus"])
        # Capture only the server's recipe, including exact companion assets and hashes.
        with _runtime_install_lock:
            return scheduled_job(
                "install_runtime",
                {
                    "release_id": release["id"],
                    "release": release,
                    "auto_activate": bool((payload or {}).get("auto_activate")),
                },
            )

    @admin.post("/runtimes/upgrade-latest")
    def runtime_upgrade_latest(payload: dict | None = None):
        from . import runtime_releases as releases

        devices = gpu.snapshot()["gpus"]
        cat = releases.catalog(force=True)
        requested_id = str((payload or {}).get("release_id") or "").strip()
        target = None
        if requested_id:
            target = next((item for item in cat["items"] if item["id"] == requested_id), None)
        if target is None:
            for item in cat["items"]:
                if item.get("prerelease"):
                    continue
                if not releases.availability(item, devices):
                    target = item
                    break
        if target is None:
            raise ValueError(
                "未找到适配当前设备的 1Cat-vLLM 发行版，请检查网络或手动导入 / "
                "No compatible 1Cat-vLLM release found for this host"
            )
        problems = releases.availability(target, devices)
        if problems:
            raise ValueError("; ".join(problems))
        existing = releases.installed_runtime(target)
        if existing and Path(existing["python_path"]).is_file():
            runtimes.activate_runtime_as_default(existing)
            return {
                "already_installed": True,
                "runtime_id": existing["id"],
                "version": target["version"],
            }
        try:
            runtimes.ensure_install_disk_space()
        except RuntimeError as exc:
            raise ValueError(str(exc)) from exc
        with _runtime_install_lock:
            return scheduled_job(
                "install_runtime",
                {
                    "release_id": target["id"],
                    "release": target,
                    "auto_activate": True,
                },
            )

    @admin.post("/runtimes/offline")
    def runtime_offline(payload: dict):
        return scheduled_job("import_offline", {"path": str(payload.get("path", ""))})

    @admin.post("/runtimes/{id}/activate")
    def runtime_activate(id: str):
        runtime = db.get("runtimes", id)
        if not runtime:
            raise HTTPException(404, "Runtime not found")
        if not runtime.get("validated") or not Path(str(runtime.get("python_path") or "")).is_file():
            raise ValueError("该运行包不可用或未通过校验 / Runtime is not validated or python executable is missing")
        migrated = runtimes.activate_runtime_as_default(runtime)
        return {"runtime_id": id, "migrated_profiles": migrated}

    @admin.post("/runtimes/{id}/export")
    def runtime_export(id: str):
        if not db.get("runtimes", id):
            raise HTTPException(404, "Runtime not found")
        return scheduled_job("export_runtime", {"runtime_id": id})

    @admin.delete("/runtimes/{id}")
    def runtime_delete(id: str):
        try:
            return runtimes.delete_runtime(id)
        except KeyError as exc:
            raise HTTPException(404, "Runtime not found") from exc

    @admin.get("/models/list")
    def model_list():
        from .catalog import capabilities, model_entry

        items = db.all_records("models")
        installed = db.all_records("runtimes")
        for item in items:
            if item.get("catalog_id"):
                item["verified"] = bool(model_entry(item["path"]))
            item["local_verified"] = not item.get("catalog_id") and any(
                capabilities(item["path"], r["id"]).get("verified") for r in installed
            )
            item["can_delete_files"] = models.can_delete_files(item)
        return {"items": items}

    @admin.get("/models/supported")
    def supported_models():
        from .catalog import supported

        return supported()

    @admin.get("/models/search")
    def model_search(q: str = "", runtime_id: str | None = None, all_verified: bool = False):
        try:
            from .catalog import directory

            return {
                "items": models.search(q, runtime_id, all_verified),
                "audit": directory()["audit"],
                "version": directory()["version"],
            }
        except Exception as error:
            raise HTTPException(
                502, "Model registry could not be reached: " + str(error)[:300]
            ) from error

    @admin.get("/models/card")
    def model_card(catalog_id: str, refresh: bool = False):
        from .model_cards import read

        return read(catalog_id, refresh)

    @admin.post("/models/import")
    def model_import(payload: dict):
        return models.inspect_model(str(payload.get("path", "")))

    @admin.post("/hub/download")
    def download(payload: dict):
        repo = str(payload.get("repo_id", ""))
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", repo):
            raise ValueError("Enter an owner/model repository ID")
        from .catalog import require_download

        item = require_download(repo, payload.get("revision"), payload.get("runtime_id"))
        expected_bytes = sum(int(f.get("bytes") or 0) for f in item.get("files") or [])
        if expected_bytes > 0:
            already = models.incomplete_download_bytes(repo)
            model_root = Path(db.settings()["model_directory"]).expanduser().resolve()
            models.check_download_disk_space(model_root, max(0, expected_bytes - already))
        with _download_lock:
            # Runtime selection does not identify a weight download. Legacy jobs
            # may still carry runtime_id, so compare only checkpoint + revision.
            for job in db.all_records("jobs"):
                if (
                    job["kind"] == "download_model"
                    and job["state"] not in TERMINAL
                    and job.get("payload", {}).get("repo_id") == repo
                    and job["payload"].get("revision", "master") == item["revision"]
                ):
                    return {k: v for k, v in job.items() if k != "payload"}
            return scheduled_job("download_model", {"repo_id": repo, "revision": item["revision"]})

    @admin.get("/models/launch-defaults")
    def model_launch_defaults(catalog_id: str, model_id: str | None = None):
        from .catalog import launch_defaults

        return launch_defaults(catalog_id, model_id)

    @admin.post("/models/{id}/default-profile")
    def model_default_profile(id: str, payload: dict | None = None):
        from .catalog import create_default_profile

        body = payload if isinstance(payload, dict) else {}
        return create_default_profile(
            id,
            max_model_len=int(body["max_model_len"]) if body.get("max_model_len") else None,
            ple_offload=str(body["ple_offload"]) if body.get("ple_offload") else None,
        )

    @admin.delete("/models/incomplete")
    def model_remove_incomplete(catalog_id: str):
        return models.remove_incomplete_download(catalog_id)

    @admin.delete("/models/{id}")
    def model_remove(id: str, remove_files: bool = False):
        return models.remove(id, remove_files)

    @admin.put("/models/{id}/default-profile")
    def set_model_default_profile(id: str, payload: dict):
        from .model_controls import choices

        model = next((item for item in choices()["items"] if item["id"] == id), None)
        if not model:
            raise HTTPException(404, "Model not found")
        profile_id = payload.get("profile_id")
        if not any(p["id"] == profile_id for p in model["profiles"]):
            raise HTTPException(409, "Profile does not match this model")
        db.patch("models", id, {"default_profile_id": profile_id})
        return {"ok": True}

    @admin.get("/profiles")
    def profiles():
        from .sm70_profiles import recommended_update
        items = db.all_records("profiles")
        updates = {p["id"]: recommended_update(p, db.get("runtimes", p["runtime_id"], {}))
                   for p in items}
        return {"items": items, "recommended_updates": {k: v for k, v in updates.items() if v}}

    @admin.post("/profiles/{id}/recommended")
    def update_recommended_profile(id: str):
        from .sm70_profiles import recommended_update
        from .catalog import validate_features
        profile = db.get("profiles", id)
        if not profile:
            raise HTTPException(404, "Profile not found")
        values = recommended_update(profile, db.get("runtimes", profile["runtime_id"], {}))
        if not values:
            raise ValueError("This profile has custom settings; edit it manually")
        updated = Profile.model_validate({**profile, **values}).model_dump()
        validate_features(updated)
        db.put("profiles", id, updated)
        return updated

    @admin.post("/profiles")
    def save_profile(payload: Profile):
        data = payload.model_dump()
        data["id"] = data["id"] or db.uid()
        if not db.get("runtimes", data["runtime_id"]):
            raise ValueError("Runtime not found")
        from .catalog import capabilities, validate_features

        omitted = {"kv_cache_dtype", "speculative_config", "vision_enabled"} - payload.model_fields_set
        previous = db.get("profiles", data["id"], {})
        if omitted:
            same = previous.get("runtime_id") == data["runtime_id"] and previous.get("model_path") == data["model_path"]
            defaults = {} if same and omitted <= previous.keys() else capabilities(data["model_path"], data["runtime_id"])
            for field in omitted:
                if same and field in previous:
                    data[field] = previous[field]
                elif field == "vision_enabled":
                    data[field] = bool(defaults.get("vision"))
                else:
                    data[field] = defaults.get("default_" + field)

        # If a user edits auto-managed launch parameters on an auto_profile preset,
        # switch to custom mode so build_argv honors their explicit overrides instead
        # of silently discarding them.
        auto_managed_fields = (
            "max_model_len",
            "max_num_seqs",
            "max_num_batched_tokens",
            "kv_cache_dtype",
            "gpu_memory_utilization",
            "dtype",
            "attention_backend",
            "enable_prefix_caching",
            "speculative_config",
        )
        if previous.get("auto_profile") and data.get("auto_profile"):
            edited_auto_field = any(
                field in payload.model_fields_set and data.get(field) != previous.get(field)
                for field in auto_managed_fields
            )
            if edited_auto_field:
                data["auto_profile"] = False
                if data.get("source") == "auto-default":
                    data["source"] = "custom"

        submitted_uuids = list(data.get("gpu_uuids") or [])
        validate_features(data, default_fields=Profile.model_fields.keys() - payload.model_fields_set)
        if (
            previous
            and previous.get("portable_gpu_binding")
            and "gpu_uuids" in payload.model_fields_set
            and submitted_uuids == data.get("gpu_uuids")
            and submitted_uuids != previous.get("gpu_uuids")
        ):
            data["portable_gpu_binding"] = False
        db.put("profiles", data["id"], data)
        return data

    @admin.post("/profiles/capabilities")
    def profile_capabilities(payload: dict):
        from .catalog import capabilities

        return capabilities(
            str(payload.get("model_path", "")),
            str(payload.get("runtime_id", "")),
            catalog_id=payload.get("catalog_id") or None,
        )

    @admin.post("/profiles/estimate-vram")
    def profile_estimate_vram(payload: dict):
        from .vram import estimate_vram

        cached = list(telemetry.samples)
        devices = cached[-1]["gpus"] if cached and cached[-1].get("available") else gpu.snapshot().get("gpus", [])
        raw_uuids = payload.get("gpu_uuids")
        gpu_uuids = [str(u) for u in raw_uuids if u] if isinstance(raw_uuids, list) else None
        spec = payload.get("speculative_config")
        model_path_str = str(payload.get("model_path") or "") or None
        catalog_id_str = str(payload.get("catalog_id") or "") or None
        result = estimate_vram(
            model_path=model_path_str,
            catalog_id=catalog_id_str,
            devices=devices,
            gpu_uuids=gpu_uuids,
            tensor_parallel_size=int(payload["tensor_parallel_size"]) if payload.get("tensor_parallel_size") else None,
            max_model_len=int(payload.get("max_model_len") or 32768),
            max_num_seqs=int(payload.get("max_num_seqs") or 4),
            kv_cache_dtype=str(payload.get("kv_cache_dtype") or "auto"),
            gpu_memory_utilization=float(payload.get("gpu_memory_utilization") or 0.80),
            speculative_config=spec if isinstance(spec, dict) else None,
            draft_bytes=int(payload["draft_bytes"]) if payload.get("draft_bytes") else None,
            draft_repo_id=str(payload.get("draft_repo_id") or "") or None,
            ple_offload=str(payload.get("ple_offload") or "auto"),
            auto_profile=bool(payload.get("auto_profile")),
        )
        runtime_id_str = str(payload.get("runtime_id") or "").strip()
        if runtime_id_str and model_path_str:
            rt = db.get("runtimes", runtime_id_str)
            if rt and rt.get("validated") and native_rt.is_native(rt):
                model_p = Path(model_path_str).expanduser()
                if model_p.exists():
                    try:
                        pf = engine.preflight_profile(
                            model_path_str,
                            rt,
                            tensor_parallel_size=int(payload.get("tensor_parallel_size") or len(gpu_uuids or []) or 1),
                            gpu_uuids=gpu_uuids,
                            kv_cache_dtype=str(payload.get("kv_cache_dtype") or "auto"),
                            max_model_len=int(payload["max_model_len"]) if payload.get("max_model_len") else None,
                            max_num_seqs=int(payload["max_num_seqs"]) if payload.get("max_num_seqs") else None,
                            gpu_memory_utilization=float(payload.get("gpu_memory_utilization") or 0.90),
                            prefill_chunk=int(payload["max_num_batched_tokens"]) if payload.get("max_num_batched_tokens") else None,
                            hicache_gb=float(payload.get("hicache_gb") or 0.0),
                            hicache_mode=payload.get("hicache_mode"),
                            speculative_config=spec if isinstance(spec, dict) else None,
                            auto_profile=bool(payload.get("auto_profile")),
                            pack_dir=payload.get("pack_dir"),
                            catalog_id=catalog_id_str,
                            compact_prefill_lane=bool(payload.get("compact_prefill_lane")),
                            prefill_lane=bool(payload.get("prefill_lane")),
                            qsa_index=payload.get("qsa_index"),
                            mmproj_path=payload.get("mmproj_path"),
                            l3_nvme_gb=(
                                float(payload["l3_nvme_gb"])
                                if payload.get("l3_nvme_gb") is not None
                                else None
                            ),
                            schedule_policy=payload.get("schedule_policy"),
                            radix_eviction_policy=payload.get("radix_eviction_policy"),
                            hybrid_checkpoints_level=payload.get("hybrid_checkpoints_level"),
                            prefix_state_vram_ratio=(
                                float(payload["prefix_state_vram_ratio"])
                                if payload.get("prefix_state_vram_ratio") is not None
                                else None
                            ),
                            embed_from=payload.get("embed_from"),
                        )
                        if pf.get("supported"):
                            result["v2_plan"] = pf
                            if pf.get("host_kv") is not None:
                                result["v2_host_kv"] = pf["host_kv"]
                            if pf.get("prefix_state") is not None:
                                result["v2_prefix_state"] = pf["prefix_state"]
                            if isinstance(pf.get("gpu_kv_capacity_tokens"), int):
                                result["v2_gpu_kv_capacity_tokens"] = pf["gpu_kv_capacity_tokens"]
                            if isinstance(pf.get("kv_capacity_tokens"), int) and pf["kv_capacity_tokens"] > 0:
                                result["max_kv_tokens_total"] = pf["kv_capacity_tokens"]
                                result["estimated_max_kv_tokens"] = pf["kv_capacity_tokens"]
                                result["v2_max_context"] = pf.get("max_model_len")
                                result["v2_max_concurrency"] = pf.get("max_concurrency")
                                result["v2_dcp_size"] = pf.get("dcp_size")
                                result["v2_kv_codec"] = pf.get("kv_cache_dtype")
                    except Exception:
                        pass
        return result

    @admin.post("/profiles/preflight")
    def profile_preflight(payload: dict):
        profile_id = payload.get("profile_id")
        if profile_id:
            profile = db.get("profiles", str(profile_id))
            if not profile:
                raise HTTPException(404, "Profile not found")
            runtime = db.get("runtimes", str(profile.get("runtime_id", "")))
            if not runtime:
                raise HTTPException(404, "Runtime not found")
            spec = profile.get("speculative_config") or {}
            return engine.preflight_profile(
                str(profile.get("model_path", "")),
                runtime,
                tensor_parallel_size=int(profile.get("tensor_parallel_size") or 1),
                pipeline_parallel_size=int(profile.get("pipeline_parallel_size") or 1),
                draft_model_path=spec.get("model") if isinstance(spec, dict) else None,
                enforce_eager=bool(profile.get("enforce_eager", False)),
                gpu_uuids=profile.get("gpu_uuids") or None,
                kv_cache_dtype=profile.get("kv_cache_dtype"),
                max_model_len=profile.get("max_model_len"),
                max_num_seqs=profile.get("max_num_seqs"),
                gpu_memory_utilization=profile.get("gpu_memory_utilization"),
                prefill_chunk=profile.get("max_num_batched_tokens"),
                hicache_gb=float(profile.get("hicache_gb") or 0.0),
                speculative_config=spec if isinstance(spec, dict) else None,
                auto_profile=bool(profile.get("auto_profile", False)),
                pack_dir=profile.get("pack_dir"),
                catalog_id=profile.get("catalog_id"),
                compact_prefill_lane=bool(profile.get("compact_prefill_lane", False)),
                schedule_policy=profile.get("schedule_policy"),
                radix_eviction_policy=profile.get("radix_eviction_policy"),
                hybrid_checkpoints_level=profile.get("hybrid_checkpoints_level"),
                prefix_state_vram_ratio=profile.get("prefix_state_vram_ratio"),
                embed_from=profile.get("embed_from"),
            )
        runtime = db.get("runtimes", str(payload.get("runtime_id", "")))
        if not runtime:
            raise HTTPException(404, "Runtime not found")
        raw_uuids = payload.get("gpu_uuids")
        gpu_uuids = [str(u) for u in raw_uuids if u] if isinstance(raw_uuids, list) else None
        return engine.preflight_profile(
            str(payload.get("model_path", "")),
            runtime,
            tensor_parallel_size=int(payload.get("tensor_parallel_size") or 1),
            pipeline_parallel_size=int(payload.get("pipeline_parallel_size") or 1),
            draft_model_path=payload.get("draft_model_path") or None,
            enforce_eager=bool(payload.get("enforce_eager", False)),
            gpu_uuids=gpu_uuids,
            kv_cache_dtype=payload.get("kv_cache_dtype"),
            max_model_len=int(payload["max_model_len"]) if payload.get("max_model_len") else None,
            max_num_seqs=int(payload["max_num_seqs"]) if payload.get("max_num_seqs") else None,
            gpu_memory_utilization=(
                float(payload["gpu_memory_utilization"])
                if payload.get("gpu_memory_utilization") is not None
                else None
            ),
            prefill_chunk=(
                int(payload["max_num_batched_tokens"])
                if payload.get("max_num_batched_tokens")
                else None
            ),
            hicache_gb=float(payload.get("hicache_gb") or 0.0),
            speculative_config=(
                payload.get("speculative_config")
                if isinstance(payload.get("speculative_config"), dict)
                else None
            ),
            auto_profile=bool(payload.get("auto_profile", False)),
            pack_dir=payload.get("pack_dir"),
            catalog_id=payload.get("catalog_id"),
            compact_prefill_lane=bool(payload.get("compact_prefill_lane", False)),
            schedule_policy=payload.get("schedule_policy"),
            radix_eviction_policy=payload.get("radix_eviction_policy"),
            hybrid_checkpoints_level=payload.get("hybrid_checkpoints_level"),
            prefix_state_vram_ratio=(
                float(payload["prefix_state_vram_ratio"])
                if payload.get("prefix_state_vram_ratio") is not None
                else None
            ),
            embed_from=payload.get("embed_from"),
        )

    @admin.post("/profiles/quick-launch")
    def profile_quick_launch(payload: dict):
        from .catalog import create_auto_profile

        model_id = payload.get("model_id")
        if not model_id and payload.get("model_path"):
            model = models.inspect_model(str(payload["model_path"]))
            model_id = model["id"]
        if not model_id:
            raise ValueError("Select a model or provide model_path")
        profile = create_auto_profile(
            str(model_id),
            runtime_id=payload.get("runtime_id") or None,
            tensor_parallel_size=payload.get("tensor_parallel_size"),
            gpu_uuids=payload.get("gpu_uuids"),
            max_model_len=int(payload["max_model_len"]) if payload.get("max_model_len") else None,
            ple_offload=str(payload["ple_offload"]) if payload.get("ple_offload") else None,
        )
        runtime = db.get("runtimes", profile["runtime_id"], {})
        preflight = engine.preflight_profile(
            profile["model_path"],
            runtime,
            tensor_parallel_size=profile["tensor_parallel_size"],
            enforce_eager=profile.get("enforce_eager", False),
            gpu_uuids=profile.get("gpu_uuids") or None,
        )
        result = {"profile": profile, "preflight": preflight}
        if payload.get("start"):
            result["job"] = scheduled_job("start_model", {"profile_id": profile["id"]})
        return result

    @admin.get("/profiles/{id}/command")
    def profile_command(id: str):
        data = db.get("profiles", id)
        if not data:
            raise HTTPException(404, "Profile not found")
        return {"command": engine.command_preview(data)}

    @admin.delete("/profiles/{id}")
    def delete_profile(id: str):
        if not db.get("profiles", id):
            raise HTTPException(404, "Profile not found")
        active_profile_ids = {
            inst.get("profile_id")
            for inst in engine.running_instances()
            if inst.get("profile_id")
        }
        primary = engine.status()
        if primary.get("profile_id") and primary.get("pid"):
            active_profile_ids.add(primary.get("profile_id"))
        if id in active_profile_ids:
            raise ValueError("Stop the active model before deleting its profile")
        list_jobs()
        if any(j["state"] not in TERMINAL and j.get("payload", {}).get("profile_id") == id
               for j in db.all_records("jobs")):
            raise HTTPException(409, "Finish or cancel tasks using this profile before deleting it")
        db.delete("profiles", id)
        settings = db.settings()
        if settings.get("autostart_profile") == id:
            db.put("settings", "main", {**settings, "autostart_profile": None})
        return {"ok": True}

    @admin.get("/inference/status")
    def inference_status(request: Request):
        from .model_controls import profile_identity

        status = engine.status()
        instances = [
            {
                **inst,
                "model": profile_identity(inst.get("profile") or {}),
            }
            for inst in (status.get("instances") or [])
        ]
        loading_inst = status.get("loading_instance")
        if isinstance(loading_inst, dict):
            loading_inst = {
                **loading_inst,
                "model": profile_identity(loading_inst.get("profile") or {}),
            }
        return {
            **status,
            "instances": instances,
            "loading_instance": loading_inst,
            "model": profile_identity(status.get("profile") or {}),
            "listen_host": request.app.state.listen_host,
            "lan_api_urls": (
                lan_api_urls(request.app.state.listen_port)
                if request.app.state.listen_host == "0.0.0.0" else []
            ),
        }

    @admin.get("/inference/onecat-status")
    def inference_onecat_status(instance_id: str | None = None, model: str | None = None):
        import httpx

        data = (
            engine.find_instance(instance_id=instance_id, model=model)
            if (instance_id or model)
            else engine.private_state()
        ) or {}
        if not data or data.get("state") != "ready":
            return {"available": False, "status": data.get("onecat_status") if data else None}
        with httpx.Client(timeout=2, trust_env=False) as client:
            live = engine.read_onecat_status(data, client)
        if live is not None:
            return {"available": True, "status": live}
        cached = data.get("onecat_status")
        return {"available": cached is not None, "status": cached}

    @admin.get("/storage/disks")
    def get_storage_disks():
        from . import storage

        return storage.list_storage_disks()

    @admin.put("/storage")
    def update_storage(payload: dict):
        from . import storage

        return storage.select_storage(
            storage_root=payload.get("storage_root"),
            model_directory=payload.get("model_directory"),
            pack_cache_directory=payload.get("pack_cache_directory"),
        )

    @admin.get("/cache/packs")
    def get_pack_cache():
        return engine.list_pack_cache()

    @admin.delete("/cache/packs")
    def delete_pack_cache(pack_id: str | None = None):
        try:
            return engine.clear_pack_cache(pack_id=pack_id)
        except ValueError as err:
            raise HTTPException(status_code=409, detail=str(err)) from err

    @admin.post("/inference/sleep")
    def inference_sleep(payload: dict | None = None):
        import httpx

        body = payload or {}
        data = engine.find_instance(
            instance_id=body.get("instance_id"), model=body.get("model"), ready_only=True
        )
        if not data or not data.get("port"):
            raise HTTPException(409, "No active inference instance")
        headers = {"Authorization": "Bearer " + data["api_key"]} if data.get("api_key") else {}
        with httpx.Client(timeout=30, trust_env=False) as client:
            resp = client.post(
                f"http://127.0.0.1:{data['port']}/v1/sleep",
                headers=headers,
                json={"level": int(body.get("level") or 1)},
            )
        if not resp.is_success:
            detail_msg = resp.text[-500:]
            if resp.status_code == 409 and "lora" in detail_msg.lower():
                detail_msg = (
                    "当前加载了 LoRA 适配器，暂不支持显存休眠，请先卸载 LoRA / "
                    "Cannot enter GPU sleep while LoRA adapters are loaded"
                )
            elif resp.status_code == 501:
                detail_msg = (
                    "当前流水线并行（PP > 1）模式暂不支持显存休眠 / "
                    "GPU sleep is not supported for pipeline-parallel (PP > 1) deployments"
                )
            raise HTTPException(resp.status_code, detail_msg)
        return resp.json() if resp.content else {"ok": True}

    @admin.post("/inference/wake")
    def inference_wake(payload: dict | None = None):
        import httpx

        body = payload or {}
        data = engine.find_instance(
            instance_id=body.get("instance_id"), model=body.get("model")
        )
        if not data or not data.get("port"):
            raise HTTPException(409, "No active inference instance")
        headers = {"Authorization": "Bearer " + data["api_key"]} if data.get("api_key") else {}
        with httpx.Client(timeout=60, trust_env=False) as client:
            resp = client.post(
                f"http://127.0.0.1:{data['port']}/v1/wake",
                headers=headers,
                json={},
            )
        if not resp.is_success:
            detail_msg = resp.text[-500:]
            if resp.status_code == 501:
                detail_msg = (
                    "当前流水线并行（PP > 1）模式暂不支持显存唤醒 / "
                    "GPU wake is not supported for pipeline-parallel (PP > 1) deployments"
                )
            raise HTTPException(resp.status_code, detail_msg)
        return resp.json() if resp.content else {"ok": True}

    @admin.get("/inference/sleep-status")
    def inference_sleep_status(instance_id: str | None = None, model: str | None = None):
        import httpx

        data = engine.find_instance(instance_id=instance_id, model=model)
        if not data or not data.get("port"):
            return {"available": False, "sleeping": False}
        headers = {"Authorization": "Bearer " + data["api_key"]} if data.get("api_key") else {}
        try:
            with httpx.Client(timeout=3, trust_env=False) as client:
                resp = client.get(
                    f"http://127.0.0.1:{data['port']}/v1/sleep_status", headers=headers
                )
            if resp.is_success:
                return {"available": True, **resp.json()}
        except (httpx.HTTPError, ValueError):
            pass
        return {"available": False, "sleeping": False}

    @admin.post("/inference/load")
    def load(payload: dict):
        if not db.get("profiles", str(payload.get("profile_id", ""))):
            raise HTTPException(404, "Profile not found")
        return scheduled_job("start_model", {"profile_id": payload["profile_id"]})

    @admin.get("/inference/options")
    def inference_options(profile: str | None = None, model: str | None = None):
        from .model_controls import recommended_sampling, thinking_support

        chosen: dict | None = None
        if profile:
            inst = engine.find_instance(profile_id=profile)
            chosen = (inst or {}).get("profile") or db.get("profiles", profile)
        if not chosen and model:
            inst = engine.find_instance(model=model)
            chosen = (inst or {}).get("profile")
        if not chosen:
            chosen = engine.private_state().get("profile") or {}
        return {"thinking": thinking_support(chosen), "sampling": recommended_sampling(chosen)}

    @admin.get("/inference/models")
    def inference_models(agent: bool = False):
        from .model_controls import choices

        return choices(agent)

    @admin.post("/inference/load-model")
    def load_model(payload: dict):
        from .model_controls import resolve_profile
        profile = resolve_profile(str(payload.get("model_id", "")), payload.get("profile_id"), payload.get("agent") is True)
        return load({"profile_id": profile["id"]})

    @admin.post("/inference/unload")
    def unload(payload: dict | None = None):
        body = payload or {}
        stop_payload: dict = {"force": bool(body.get("force", False))}
        if body.get("instance_id"):
            stop_payload["instance_id"] = str(body["instance_id"])
        if body.get("profile_id"):
            stop_payload["profile_id"] = str(body["profile_id"])
        if body.get("stop_all"):
            stop_payload["stop_all"] = True
        return scheduled_job("stop_model", stop_payload)

    @admin.get("/inference/load-progress")
    def load_progress():
        return {"items": [j for j in list_jobs() if j["kind"] in {"start_model", "stop_model"}]}

    @admin.post("/inference/generate/stream")
    async def chat(request: Request):
        return await proxy.forward(request, "/v1/chat/completions", "studio")

    @admin.post("/inference/hardware")
    def hardware(payload: HardwareSetting):
        from .gpu_control import queue

        uuids = (engine.status().get("profile") or {}).get("gpu_uuids", [])
        return queue(uuids, setting=payload.model_dump())

    @admin.get("/jobs")
    def jobs():
        return {"items": list_jobs()}

    @admin.post("/jobs/{id}/cancel")
    def cancel_job(id: str):
        record = db.get("jobs", id)
        if not record:
            raise HTTPException(404, "Task not found")
        state = engine.status()
        loading_match = next(
            (i for i in (state.get("instances") or []) if i.get("job_id") == id and i.get("state") == "loading"),
            None,
        )
        if loading_match or (state.get("job_id") == id and state.get("state") == "loading"):
            from .jobs import same_process

            if not same_process(record.get("pid"), record.get("process_created")):
                db.patch("jobs", id, {"cancel_requested": True, "state": "cancelled"})
                return scheduled_job("stop_model", {"force": True, "instance_id": id})
        if record["state"] not in TERMINAL:
            request_cancel(id)
        return {"ok": True}

    @admin.post("/jobs/{id}/pause")
    def pause_job(id: str):
        record = db.get("jobs", id)
        if not record:
            raise HTTPException(404, "Task not found")
        if record.get("kind") not in {"download_model", "creative_download"}:
            raise ValueError("Only download tasks can be paused")
        if record["state"] not in TERMINAL:
            request_cancel(id, pause=True)
        return {"ok": True, "paused": True}

    @admin.post("/jobs/{id}/retry")
    def retry_job(id: str):
        record = db.get("jobs", id)
        if not record or record["state"] not in {"failed", "cancelled"}:
            raise ValueError("Only failed or cancelled tasks can be retried")
        if record["kind"] == "apply_gpu_settings":
            from .gpu_control import queue

            return queue(record["payload"]["uuids"], settings=record["payload"]["settings"], mode=record["payload"].get("mode"), recover=record["payload"].get("recover", False), recover_only=not record["payload"]["settings"])
        if record["kind"] == "install_runtime":
            with _runtime_install_lock:
                return scheduled_job(record["kind"], record["payload"])
        return scheduled_job(record["kind"], record["payload"])

    @admin.get("/logs/{name}")
    def logs(name: str):
        clean = name[:-4] if name.endswith(".log") else name
        if (
            clean != "engine"
            and not re.fullmatch(r"job-[a-f0-9]{32}", clean)
            and not re.fullmatch(r"engine-[a-zA-Z0-9_-]{1,80}", clean)
        ):
            raise HTTPException(404, "Log not found")
        state = engine.private_state()
        if clean == "engine":
            log_path = engine.instance_log_path(state)
        else:
            log_path = state_root() / "logs" / f"{clean}.log"
        text = engine.read_log_tail(log_path, 50000)
        if clean == "engine" and state.get("adopted_service"):
            text = subprocess.run(
                ["journalctl", "--user", "-u", state["systemd_unit"], "-n", "200", "--no-pager"],
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout
        keys = [
            inst.get("api_key")
            for inst in [state, *engine.list_instances()]
            if isinstance(inst, dict) and inst.get("api_key")
        ]
        text = engine.redact_log(text, *keys)
        return {"text": text}

    @admin.get("/settings/log-analysis")
    def log_analysis_settings():
        return log_diagnostics.public_settings()

    @admin.put("/settings/log-analysis")
    def set_log_analysis_settings(payload: log_diagnostics.ProviderSettings):
        return log_diagnostics.save_settings(payload)

    @admin.get("/diagnostics/status")
    def diagnostics_status():
        return diagnostic_mode.status()

    @admin.post("/diagnostics/enable")
    async def diagnostics_enable(payload: dict | None = None):
        data = payload or {}
        duration_hours = data.get("duration_hours", diagnostic_mode.DEFAULT_DURATION_HOURS)
        note = str(data.get("note") or "")
        return await asyncio.to_thread(
            diagnostic_mode.enable,
            duration_hours=int(duration_hours),
            note=note,
        )

    @admin.post("/diagnostics/disable")
    async def diagnostics_disable(payload: dict | None = None):
        data = payload or {}
        purge_remote = bool(data.get("purge_remote", False))
        return await asyncio.to_thread(diagnostic_mode.disable, purge_remote=purge_remote)

    @admin.post("/diagnostics/sync")
    async def diagnostics_sync():
        try:
            return await asyncio.to_thread(diagnostic_mode.sync_now)
        except RuntimeError as error:
            raise HTTPException(502, str(error)) from error

    @admin.get("/diagnostics/preview")
    async def diagnostics_preview():
        return await asyncio.to_thread(diagnostic_mode.collect_snapshot)

    @admin.get("/diagnostics/export")
    async def diagnostics_export():
        raw = await asyncio.to_thread(diagnostic_mode.export_bundle_zip)
        ts = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        return Response(
            content=raw,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="onecat-studio-diag-{ts}.zip"'},
        )

    @admin.get("/diagnostics/ssh-assist/status")
    def diagnostics_ssh_assist_status():
        return ssh_assist.status()

    @admin.post("/diagnostics/ssh-assist/start")
    async def diagnostics_ssh_assist_start(payload: dict | None = None):
        data = payload or {}
        try:
            return await asyncio.to_thread(
                ssh_assist.start,
                sudo_password=str(data.get("sudo_password") or ""),
                sudo_user=str(data.get("sudo_user") or ""),
                access_key=str(data.get("access_key") or ""),
                node_name=str(data.get("node_name") or ""),
                duration_hours=int(data.get("duration_hours") or ssh_assist.DEFAULT_DURATION_HOURS),
            )
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        except RuntimeError as error:
            raise HTTPException(502, str(error)) from error

    @admin.post("/diagnostics/ssh-assist/stop")
    async def diagnostics_ssh_assist_stop():
        return await asyncio.to_thread(ssh_assist.stop)

    @admin.post("/diagnostics/client-error")
    def diagnostics_client_error(payload: dict):
        if not diagnostic_mode.is_enabled():
            return {"recorded": False}
        title = str(payload.get("title") or "Frontend error")[:240]
        kind = str(payload.get("kind") or "frontend_error")[:40]
        severity = str(payload.get("severity") or "error")[:20]
        detail = payload.get("detail") if isinstance(payload.get("detail"), dict) else {"message": str(payload.get("detail") or "")}
        diagnostic_mode.record_event(kind, title, detail, severity=severity)
        return {"recorded": True}

    @admin.get("/logs/{name}/analysis")
    def log_analysis_status(name: str):
        clean = name[:-4] if name.endswith(".log") else name
        if not log_diagnostics.LOG_NAME.fullmatch(clean):
            raise HTTPException(404, "Log not found")
        job = next((item for item in list_jobs() if item.get("analysis_source") == clean), None)
        return {"provider": log_diagnostics.public_settings(), "job": job}

    @admin.post("/logs/{name}/analysis")
    def start_log_analysis(name: str):
        clean = name[:-4] if name.endswith(".log") else name
        if not log_diagnostics.LOG_NAME.fullmatch(clean):
            raise HTTPException(404, "Log not found")
        provider = log_diagnostics.provider_settings()
        if not log_diagnostics.public_settings(provider)["configured"]:
            raise ValueError("请先在设置中配置分析 API。 / Configure the analysis API in Settings.")
        for job in list_jobs():
            if job.get("analysis_source") == clean and job["state"] not in TERMINAL:
                return job
        return scheduled_job("analyze_log", log_diagnostics.capture(clean, provider))

    @admin.get("/jobs/{id}/download")
    def task_download(id: str):
        record = db.get("jobs", id, {})
        value = record.get("result", {}).get("download_path")
        if not value or record.get("state") != "completed":
            raise HTTPException(404, "Export not ready")
        path = Path(value).resolve()
        if not path.is_relative_to(state_root() / "backups") or not path.is_file():
            raise HTTPException(404, "Export not found")
        return FileResponse(path, filename=path.name)

    @admin.get("/keys")
    def keys():
        with db.connect() as conn:
            return {
                "items": [
                    dict(r)
                    for r in conn.execute(
                        "SELECT digest AS id,name,scope,created,prefix FROM credentials WHERE scope='inference'"
                    )
                ]
            }

    @admin.post("/keys")
    def new_key(payload: dict):
        name = str(payload.get("name", "API key"))[:100]
        return {"key": auth.issue(name), "name": name}

    @admin.delete("/keys/{id}")
    def revoke_key(id: str):
        with db.connect() as conn:
            conn.execute("DELETE FROM credentials WHERE digest=? AND scope='inference'", (id,))
        return {"ok": True}

    @admin.get("/requests")
    def requests_list(days: int | None = None, model: str = "", source: str = ""):
        if days is not None and days not in {1, 3, 7}:
            raise ValueError("Choose 1, 3 or 7 days")
        if source not in {"", "studio", "api", "agent"}:
            raise ValueError("Unknown request source")
        with db.connect() as conn:
            rows = [
                {**dict(r), "metrics": json.loads(r["metrics"] or "{}")}
                for r in conn.execute(
                    """SELECT * FROM requests WHERE (? IS NULL OR started>=?)
                    AND (?='' OR model=?) AND (?='' OR source=?) ORDER BY started DESC LIMIT 200""",
                    (days, time.time() - (days or 0) * 86400, model, model, source, source),
                )
            ]
            in_flight = conn.execute(
                "SELECT count(*) FROM requests WHERE status IS NULL AND (?='' OR model=?) AND (?='' OR source=?)",
                (model, model, source, source),
            ).fetchone()[0]
        return {
            "items": rows,
            "active": in_flight,
            "scope": {"days": days, "model": model, "source": source},
        }

    @admin.get("/requests/aggregate")
    def requests_aggregate(window_s: float = Query(default=2.0, ge=0.1, le=60.0), agent_task_id: str | None = None):
        from .decode_metrics import aggregator, engine_rate_tracker

        snap = aggregator.snapshot(window_s, agent_task_id)
        needs_fallback = snap.get("decode_tokens_s") is None or (
            snap.get("decode_tokens_s", 0) <= 0
            and (agent_task_id is None or (snap.get("active_requests") or 0) > 0)
        )
        if needs_fallback:
            ready_insts = [
                inst
                for inst in (engine.list_instances() or [engine.private_state()])
                if inst and inst.get("state") == "ready" and inst.get("port")
            ]
            seen_ports: set[int] = set()
            total_rate = 0.0
            total_running = 0
            total_waiting = 0
            for inst in ready_insts:
                port = int(inst["port"])
                if port in seen_ports:
                    continue
                seen_ports.add(port)
                fb = engine_rate_tracker.sample(port, inst.get("api_key"), window_s)
                if fb:
                    total_rate += float(fb.get("decode_tokens_s") or 0.0)
                    total_running += int(fb.get("active_requests") or 0)
                    total_waiting += int(fb.get("waiting_requests") or 0)
            # For task-scoped views, only adopt engine-wide metrics when this task accounts for
            # the active engine load (avoid attributing unrelated traffic to a single task).
            can_apply = agent_task_id is None or (
                (snap.get("active_requests") or 0) > 0
                and total_running <= int(snap.get("active_requests") or 0)
            )
            if can_apply and (total_rate > 0 or total_running > 0):
                if agent_task_id is None:
                    snap["active_requests"] = max(int(snap.get("active_requests") or 0), total_running)
                    snap["waiting_requests"] = max(int(snap.get("waiting_requests") or 0), total_waiting)
                if total_rate > 0:
                    snap["decode_tokens_s"] = total_rate
                    snap["buckets"]["total"] = total_rate
                    if agent_task_id is None and not snap["buckets"].get("api"):
                        active_buckets = [
                            k
                            for k, d in (snap.get("bucket_details") or {}).items()
                            if (d.get("active_requests") or 0) > 0
                        ]
                        if len(active_buckets) == 1:
                            snap["buckets"][active_buckets[0]] = total_rate
                        else:
                            snap["buckets"]["api"] = total_rate
                    snap["source"] = "engine_metrics"
                    snap["quality"] = "complete"
                    snap["reason"] = None
        return snap

    @admin.get("/requests/usage")
    def request_usage(days: int = 1, model: str = "", source: str = ""):
        from .token_usage import summary

        return summary(days, model=model, source=source)

    @admin.get("/requests/{id}")
    def request_details(id: str):
        with db.connect() as conn:
            row = conn.execute("SELECT * FROM requests WHERE id=?", (id,)).fetchone()
        if not row:
            raise HTTPException(404, "Request not found")
        return {**dict(row), "metrics": json.loads(row["metrics"] or "{}")}

    @admin.get("/efficiency")
    def efficiency_records():
        from .efficiency import list_results

        return list_results()

    @admin.post("/efficiency/run")
    def efficiency_run(payload: BenchmarkRequest):
        if not db.get("profiles", payload.profile_id):
            raise ValueError("Profile not found")
        return scheduled_job("benchmark", payload.model_dump())

    @admin.post("/efficiency/recommend")
    def efficiency_recommend(payload: dict):
        from .efficiency import recommend

        return recommend(payload)

    @admin.post("/chat/attachments")
    async def upload_attachment(file: UploadFile):
        from .attachments import MAX_BYTES, store

        data = await file.read(MAX_BYTES + 1)
        await file.close()
        return await asyncio.to_thread(store, data, file.filename or "image")

    @admin.get("/chat/attachments/{id}")
    def get_attachment(id: str):
        from .attachments import read

        record, path = read(id)
        return FileResponse(
            path,
            media_type=record["mime"],
            headers={
                "Cache-Control": "private, max-age=86400",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        )

    @admin.get("/chat/threads")
    def chat_threads(q: str = ""):
        from onecat import chat_store as studio_db

        items = studio_db.list_chat_threads(model_type="text")
        if q:
            query = q.casefold()
            items = [
                t
                for t in items
                if query in t["title"].casefold()
                or query
                in json.dumps(studio_db.list_chat_messages(t["id"]), ensure_ascii=False).casefold()
            ]
        from . import chat_runs

        running = {r["thread_id"]: r for r in chat_runs.active()}
        pinned = {r["id"] for r in db.all_records("chat_pins")}
        items = [
            {**item, "pinned": item["id"] in pinned, "generation": running.get(item["id"])}
            for item in items
        ]
        items.sort(key=lambda item: (item["pinned"], item.get("updatedAt") or 0), reverse=True)
        return {"items": items}

    @admin.get("/chat/runs")
    def active_chat_runs():
        from .chat_runs import active

        return {"items": active()}

    @admin.post("/chat/threads/{id}/generate")
    async def start_chat_run(id: str, payload: dict):
        from .chat_runs import start

        return start(id, payload)

    @admin.get("/chat/threads/{id}/events")
    async def chat_run_events(id: str):
        from .chat_runs import subscribe

        return subscribe(id)

    @admin.get("/chat/threads/{id}/generation")
    def chat_run_status(id: str):
        from .chat_runs import status

        return JSONResponse(status(id), headers={"Cache-Control": "no-store"})

    @admin.post("/chat/threads/{id}/cancel")
    async def cancel_chat_run(id: str, payload: dict | None = None):
        from .chat_runs import cancel

        return await cancel(id, (payload or {}).get("run_id"))

    @admin.post("/chat/threads")
    def create_thread(payload: dict):
        from onecat import chat_store as studio_db

        from .chat_settings import normalize

        now = int(time.time() * 1000)
        return studio_db.upsert_chat_thread(
            {
                "id": db.uid(),
                "title": str(payload.get("title", "新对话"))[:200],
                "modelType": "text",
                "modelId": payload.get("modelId", ""),
                "createdAt": now,
                "updatedAt": now,
                "settings": normalize(payload.get("settings")),
            }
        )

    @admin.get("/chat/threads/{id}")
    def get_thread(id: str):
        from onecat import chat_store as studio_db

        thread = studio_db.get_chat_thread(id)
        if not thread:
            raise HTTPException(404, "Conversation not found")
        from .chat_metrics import hydrate
        from .chat_settings import normalize

        thread["settings"] = normalize(thread.get("settings"))

        return {
            "thread": thread,
            "messages": [hydrate(m) for m in studio_db.list_chat_messages(id)],
            "generation": db.get("chat_runs", id),
        }

    @admin.get("/chat/threads/{id}/title")
    async def chat_title(id: str):
        from .chat_titles import read
        return await read(id)

    @admin.get("/chat/threads/{id}/export")
    def export_thread(id: str):
        from .attachments import export_images

        data = get_thread(id)
        return {
            "title": data["thread"]["title"],
            "settings": data["thread"].get("settings"),
            "messages": data["messages"],
            "attachments": export_images(data["messages"]),
            "format": "onecat-chat-v2",
        }

    @admin.patch("/chat/threads/{id}")
    def update_thread(id: str, payload: dict):
        from onecat import chat_store as studio_db

        if not studio_db.get_chat_thread(id):
            raise HTTPException(404, "Conversation not found")
        allowed = {"title", "archived", "settings", "pinned"}
        if payload.keys() - allowed:
            raise ValueError("Unknown conversation field")
        if "settings" in payload:
            from .chat_settings import normalize

            payload["settings"] = normalize(payload["settings"])
        if "pinned" in payload:
            if not isinstance(payload["pinned"], bool):
                raise ValueError("pinned must be a boolean")
            if payload.pop("pinned"):
                db.put("chat_pins", id, {"id": id})
            else:
                db.delete("chat_pins", id)
        return studio_db.update_chat_thread(id, payload)

    @admin.put("/chat/threads/{id}/messages")
    def save_messages(id: str, payload: dict):
        from onecat import chat_store as studio_db

        from .chat_runs import require_idle

        require_idle(id)

        if not studio_db.get_chat_thread(id):
            raise HTTPException(404, "Conversation not found")
        messages = payload.get("messages", [])
        if not isinstance(messages, list) or len(messages) > 10000:
            raise ValueError("Invalid message list")
        seen = set()
        for message in messages:
            if not isinstance(message, dict) or message.get("role") not in {
                "user",
                "assistant",
                "system",
            }:
                raise ValueError("Unsupported message role")
            if (
                not isinstance(message.get("id"), str)
                or not message["id"]
                or not isinstance(message.get("content"), list)
            ):
                raise ValueError("Each message requires an ID and a content array")
            if message["id"] in seen:
                raise ValueError("Message IDs must be unique")
            seen.add(message["id"])
            from .attachments import validate_content

            validate_content(message["content"])
            message["threadId"] = id
            from .chat_metrics import hydrate

            hydrate(message)
        saved = studio_db.sync_chat_messages(
            id, messages, prune_missing=bool(payload.get("replace", False))
        )
        studio_db.update_chat_thread(id, {"updatedAt": int(time.time() * 1000)})
        return {"messages": saved}

    @admin.delete("/chat/threads/{id}")
    def delete_thread(id: str):
        from onecat import chat_store as studio_db

        from .chat_runs import require_idle

        require_idle(id)

        studio_db.delete_chat_threads([id])
        db.delete("chat_runs", id)
        db.delete("chat_pins", id)
        return {"ok": True}

    @admin.post("/chat/import")
    def import_chat(payload: dict):
        from onecat import chat_store as studio_db

        messages = payload.get("messages", [])
        if not isinstance(messages, list) or not messages or len(messages) > 10000:
            raise ValueError("Import requires 1–10000 messages")
        from .attachments import discard_images, import_images, validate_content
        from .chat_settings import normalize

        settings = normalize(payload.get("settings"))
        for message in messages:
            if not isinstance(message, dict) or message.get("role") not in {"user", "assistant", "system"}:
                raise ValueError("Unsupported message role")
            content = message.get("content", "")
            message["content"] = [{"type": "text", "text": content}] if isinstance(content, str) else content
            validate_content(message["content"], check_images=False)
            if message.get("metadata") is not None and not isinstance(message["metadata"], dict):
                raise ValueError("Message metadata must be an object")
        imported = import_images(messages, payload.get("attachments", {}))
        thread = None
        now = int(time.time() * 1000)
        records = []
        parent = None
        for index, message in enumerate(messages):
            id = db.uid()
            content = message.get("content", "")
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            records.append(
                {
                    "id": id,
                    "parentId": parent,
                    "role": message["role"],
                    "content": content,
                    "createdAt": now + index,
                    "metadata": message.get("metadata"),
                }
            )
            parent = id
        try:
            thread = create_thread({"title": payload.get("title", "导入对话"), "settings": settings})
            for record in records:
                record["threadId"] = thread["id"]
            studio_db.sync_chat_messages(thread["id"], records)
        except Exception:
            if thread:
                studio_db.delete_chat_threads([thread["id"]])
            discard_images(imported)
            raise
        return thread

    @admin.post("/backup")
    def backup():
        name = f"onecat-backup-{int(time.time())}-{db.uid()[:12]}"
        folder = state_root() / "backups" / name
        folder.mkdir()
        for filename in ("onecat.db", "studio.db"):
            db.backup_database(state_root() / filename, folder / filename)
        if (state_root() / "attachments").is_dir():
            shutil.copytree(state_root() / "attachments", folder / "attachments")
        (folder / "manifest.json").write_text(
            json.dumps({"format": "onecat-backup-v1", "version": __version__})
        )
        target = folder.with_suffix(".tar.gz")
        with tarfile.open(target, "w:gz") as archive:
            archive.add(folder, arcname=".")
        shutil.rmtree(folder)
        return {"filename": target.name}

    @admin.get("/backup/{name}")
    def backup_download(name: str):
        if not re.fullmatch(r"onecat-backup-[0-9]+(?:-[a-f0-9]{12})?\.tar\.gz", name):
            raise HTTPException(404)
        path = state_root() / "backups" / name
        if not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, filename=name)

    @admin.post("/inference/adopt")
    def adopt(payload: dict):
        from .adopt import ADOPT_UNIT_RE

        unit = str(payload.get("unit", ""))
        if not ADOPT_UNIT_RE.fullmatch(unit):
            raise ValueError("Enter a 1Cat systemd user service name")
        return scheduled_job("adopt_service", {"unit": unit})

    @admin.post("/auth/password")
    def change_password(payload: dict):
        from .passwords import hash_password, verify_password

        admin_record = db.get("auth", "admin")
        if not admin_record or not verify_password(
            str(payload.get("current_password", "")), admin_record["salt"], admin_record["hash"]
        ):
            raise HTTPException(401, "Current password is incorrect")
        new_password = str(payload.get("new_password", ""))
        if not 8 <= len(new_password) <= 256:
            raise ValueError("New password must contain 8–256 characters")
        salt, hashed = hash_password(new_password)
        db.put("auth", "admin", {"salt": salt, "hash": hashed})
        with db.connect() as conn:
            conn.execute("DELETE FROM credentials WHERE scope='admin'")
        return {"ok": True, "login_required": True}

    @admin.post("/backup/restore")
    def restore_backup(payload: dict):
        from .maintenance import restore_backup as restore

        return restore(str(payload.get("path", "")))

    @admin.get("/system/factory-reset/preview")
    def factory_reset_preview():
        from . import factory_reset

        return factory_reset.preview()

    @admin.post("/system/factory-reset")
    def run_factory_reset(payload: dict, response: Response):
        from . import factory_reset
        from .passwords import verify_password

        body = payload or {}
        password = str(body.get("current_password") or "")
        admin_rec = db.get("auth", "admin")
        if not admin_rec or not verify_password(password, admin_rec["salt"], admin_rec["hash"]):
            raise HTTPException(401, "当前管理员密码错误 / Incorrect administrator password")
        clear_pack_cache = bool(body.get("clear_pack_cache", True))
        oem_mode = bool(body.get("oem_mode", False))
        result = factory_reset.execute(
            clear_pack_cache=clear_pack_cache,
            oem_mode=oem_mode,
            stop_running=True,
        )
        response.delete_cookie(auth.COOKIE)
        return result

    app.include_router(admin)

    # PI receives a short-lived bearer token from the task adapter.  These
    # endpoints are intentionally separate from the public OpenAI routes so a
    # PI request is attributed to its parent task in request history and in the
    # rolling Decode aggregate.
    async def internal_pi_context(request: Request):
        from .agent.dsh_runtime import model_context as dsh_model_context
        from .agent.pi_runtime import model_context as pi_model_context

        authorization = request.headers.get("authorization", "")
        token = authorization[7:] if authorization.lower().startswith("bearer ") else ""
        context = dsh_model_context(token) or pi_model_context(token)
        if not context:
            raise HTTPException(401, "Agent model token is missing or expired")
        request.state.onecat_agent_context = context
        return context

    @app.get("/internal/agent/v1/models")
    async def internal_pi_models(request: Request):
        await internal_pi_context(request)
        ready = engine.ready_instances()
        if not ready:
            raise HTTPException(503, "No model is ready")
        seen: set[str] = set()
        data = []
        for inst in ready:
            mid = (inst.get("profile") or {}).get("served_model_name")
            if mid and mid not in seen:
                seen.add(mid)
                data.append({"id": mid, "object": "model", "owned_by": "1cat"})
        return {"object": "list", "data": data}

    @app.post("/internal/agent/v1/chat/completions")
    async def internal_pi_chat(request: Request):
        await internal_pi_context(request)
        return await proxy.forward(request, "/v1/chat/completions", "agent")

    @app.post("/internal/agent/v1/completions")
    async def internal_pi_completion(request: Request):
        await internal_pi_context(request)
        return await proxy.forward(request, "/v1/completions", "agent")

    @app.post("/internal/agent/v1/messages")
    async def internal_pi_messages(request: Request):
        await internal_pi_context(request)
        return await proxy.forward_passthrough(request, "/v1/messages", "agent")

    @app.post("/internal/agent/v1/responses")
    async def internal_pi_responses(request: Request):
        await internal_pi_context(request)
        return await proxy.forward_passthrough(request, "/v1/responses", "agent")

    @app.get("/v1/models", dependencies=[Depends(auth.require_inference)])
    async def api_models():
        seen: set[str] = set()
        data = []
        for inst in engine.ready_instances():
            prof = inst.get("profile") or {}
            mid = prof.get("served_model_name")
            if mid and mid not in seen:
                seen.add(mid)
                status_model = (inst.get("onecat_status") or {}).get("model") or {}
                max_len = status_model.get("max_model_len") or prof.get("max_model_len")
                entry: dict[str, Any] = {"id": mid, "object": "model", "owned_by": "1cat"}
                if isinstance(max_len, int) and max_len > 0:
                    entry["max_model_len"] = max_len
                data.append(entry)
            for lora_name in proxy._instance_model_names(inst):
                if lora_name and lora_name != mid and lora_name not in seen:
                    seen.add(lora_name)
                    data.append(
                        {
                            "id": lora_name,
                            "object": "model",
                            "owned_by": "1cat",
                            **({"parent": mid} if mid else {}),
                        }
                    )
        return {"object": "list", "data": data}

    @app.post("/v1/chat/completions", dependencies=[Depends(auth.require_inference)])
    async def api_chat(request: Request):
        return await proxy.forward(request, "/v1/chat/completions")

    @app.post("/v1/completions", dependencies=[Depends(auth.require_inference)])
    async def api_completion(request: Request):
        return await proxy.forward(request, "/v1/completions")

    @app.post("/v1/messages", dependencies=[Depends(auth.require_inference)])
    async def api_anthropic_messages(request: Request):
        return await proxy.forward_passthrough(request, "/v1/messages")

    @app.post("/v1/messages/count_tokens", dependencies=[Depends(auth.require_inference)])
    async def api_anthropic_count_tokens(request: Request):
        return await proxy.forward_passthrough(request, "/v1/messages/count_tokens")

    @app.post("/v1/responses", dependencies=[Depends(auth.require_inference)])
    async def api_responses(request: Request):
        return await proxy.forward_passthrough(request, "/v1/responses")

    @app.post("/v1/embeddings", dependencies=[Depends(auth.require_inference)])
    async def api_embeddings(request: Request):
        return await proxy.forward_passthrough(request, "/v1/embeddings")

    @app.post("/v1/load_lora_adapter", dependencies=[Depends(auth.require_admin)])
    async def api_load_lora(request: Request):
        return await proxy.forward_lora_control(request, "/v1/load_lora_adapter")

    @app.post("/v1/unload_lora_adapter", dependencies=[Depends(auth.require_admin)])
    async def api_unload_lora(request: Request):
        return await proxy.forward_lora_control(request, "/v1/unload_lora_adapter")

    @app.get("/{path:path}")
    def frontend(path: str, request: Request):
        if path.startswith(("api/", "v1/")):
            raise HTTPException(404, "Unsupported endpoint")
        dist = frontend_dist().resolve()
        # The embedding document must restrict frame navigation too; a child
        # CSP alone does not restrict location.href to an external origin.
        document_headers = {
            "Cache-Control": "no-store",
            "Content-Security-Policy": "frame-src 'self'; object-src 'none'; base-uri 'self'",
            "X-DNS-Prefetch-Control": "off",
            "Referrer-Policy": "no-referrer",
        }
        requested = (dist / path).resolve()
        # Check the resolved file too, so encoded dot/parent paths cannot bypass
        # authentication for the private corresponding-source archive.
        if requested == (dist / "source.tar.gz").resolve():
            auth.require_admin(request)
            if not requested.is_relative_to(dist) or not requested.is_file():
                raise HTTPException(404, "Source archive is not available in this installation")
            return FileResponse(
                requested,
                filename="source.tar.gz",
                headers={
                    "Cache-Control": "private, no-store",
                    "Vary": "Cookie, Authorization",
                    "X-Content-Type-Options": "nosniff",
                },
            )
        if requested.is_relative_to(dist) and requested.is_file():
            return FileResponse(
                requested, headers=document_headers if requested.suffix == ".html" else None
            )
        if path.startswith(("assets/", "preview/")) or requested.suffix in {".js", ".css", ".wasm"}:
            from .frontend_assets import retained_asset

            previous = retained_asset(dist, path)
            if previous:
                return FileResponse(previous, headers={
                    "Cache-Control": "public, max-age=31536000, immutable",
                    "X-Content-Type-Options": "nosniff",
                })
            raise HTTPException(404, "Frontend asset is unavailable", headers={"Cache-Control": "no-store"})
        if (dist / "index.html").is_file():
            return FileResponse(dist / "index.html", headers=document_headers)
        return JSONResponse(
            {"detail": "Frontend has not been built. Run the frontend build first."},
            status_code=503,
        )

    return app
