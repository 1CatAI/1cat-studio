# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Factory reset & OEM pre-install sealing: wipe user/host state while preserving models & runtimes."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any

from . import auth, db, diagnostic_mode, engine, gpu, gpu_control, gpu_setup, ssh_assist, storage, telemetry, updates
from .config import initialize_paths, state_root
from .jobs import TERMINAL, list_jobs

# Buckets that represent pre-installed local assets / schema state and MUST survive a factory reset.
PRESERVED_BUCKETS = frozenset(
    {
        "models",
        "creative_components",
        "runtimes",
        "migrations",
        "runtime_release_catalog",
        "model_validation",
        "creative_validations",
        "settings",
        "profiles",
    }
)

# Settings keys preserved across factory reset so pre-installed models/runtimes remain wired up.
PRESERVED_SETTINGS_KEYS = (
    "model_directory",
    "pack_cache_directory",
    "modelscope_endpoint",
    "default_runtime_id",
    "host",
    "port",
    "telemetry_crash_reports",
)

# Directories inside state_root() that hold user/test artifacts and should be cleared.
VOLATILE_STATE_DIRS = (
    "attachments",
    "agent",
    "logs",
    "backups",
    "uploads",
    "benchmarks",
    "diagnostics",
    "jobs",
    "modelscope-config",
)

# Active download/install jobs that must finish before resetting to avoid corrupting kept assets.
BLOCKING_JOB_KINDS = frozenset(
    {
        "download_model",
        "creative_download",
        "install_runtime",
        "studio_update",
    }
)


class _NoopJob:
    """Minimal Job-compatible shim for synchronous teardown during factory reset."""

    id = "factory-reset"

    def update(self, *args, **kwargs):
        return None

    def check_cancelled(self):
        return None


def _pack_cache_stats() -> tuple[Path, int, int]:
    """Return (pack_cache_dir, entry_count, total_bytes) without touching model weights."""
    pack_dir = storage.effective_pack_cache_dir().expanduser()
    model_dir = storage.effective_model_dir().expanduser()
    try:
        if pack_dir.resolve() == model_dir.resolve():
            return pack_dir, 0, 0
    except OSError:
        pass
    if not pack_dir.is_dir():
        return pack_dir, 0, 0
    count = 0
    total = 0
    for child in pack_dir.iterdir():
        count += 1
        if child.is_file() or child.is_symlink():
            with contextlib.suppress(OSError):
                total += child.stat().st_size
        elif child.is_dir():
            for root_dir, _, files in os.walk(child):
                for fname in files:
                    with contextlib.suppress(OSError):
                        total += (Path(root_dir) / fname).stat().st_size
    return pack_dir, count, total


def _is_unsafe_pack_target(candidate: Path, protected_roots: list[Path]) -> bool:
    """Return True if deleting `candidate` could touch model weights, state_root, or filesystem root."""
    try:
        resolved = candidate.resolve()
    except OSError:
        return True
    if resolved == resolved.parent:
        return True
    for protected in protected_roots:
        if resolved == protected or protected.is_relative_to(resolved):
            return True
    return False


def _clear_pack_cache() -> int:
    """Remove pre-packed .1cw cache contents while never touching original model weights."""
    pack_dir, _, total = _pack_cache_stats()
    protected_roots: list[Path] = []
    for p in (storage.effective_model_dir().expanduser(), state_root()):
        with contextlib.suppress(OSError):
            protected_roots.append(p.resolve())
    try:
        pack_resolved = pack_dir.resolve()
    except OSError:
        return 0
    if pack_resolved == pack_resolved.parent or any(pack_resolved == pr for pr in protected_roots):
        return 0
    if not pack_dir.is_dir():
        return 0
    freed = 0
    for child in list(pack_dir.iterdir()):
        if _is_unsafe_pack_target(child, protected_roots):
            continue
        try:
            if child.is_dir() and not child.is_symlink():
                for root_dir, _, files in os.walk(child):
                    for fname in files:
                        with contextlib.suppress(OSError):
                            freed += (Path(root_dir) / fname).stat().st_size
                shutil.rmtree(child)
            else:
                with contextlib.suppress(OSError):
                    freed += child.stat().st_size
                child.unlink(missing_ok=True)
        except OSError:
            continue
    return freed or total


def _chat_threads_count() -> int:
    chat_db = state_root() / "studio.db"
    if not chat_db.is_file():
        return 0
    try:
        with sqlite3.connect(chat_db, timeout=5) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='chat_threads'"
            ).fetchone()
            if not row or not row[0]:
                return 0
            return int(conn.execute("SELECT COUNT(*) FROM chat_threads").fetchone()[0])
    except sqlite3.Error:
        return 0


def preview() -> dict[str, Any]:
    """Summarize what will be preserved vs wiped by factory reset."""
    settings = db.settings()
    models = db.all_records("models")
    creative_components = db.all_records("creative_components")
    runtimes = [r for r in db.all_records("runtimes") if r.get("validated")]
    pack_dir, pack_entries, pack_bytes = _pack_cache_stats()

    api_keys_count = 0
    requests_count = 0
    with db.connect() as conn:
        api_keys_count = int(
            conn.execute("SELECT COUNT(*) FROM credentials WHERE scope != 'admin'").fetchone()[0]
        )
        requests_count = int(conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0])

    running_models: list[str] = []
    for inst in engine.running_instances():
        prof = inst.get("profile") or {}
        name = prof.get("name") or prof.get("served_model_name") or "LLM"
        running_models.append(str(name))
    from .creative import services as creative_services

    for svc in db.all_records("creative_services"):
        if svc.get("kind") in {"h3-local", "image-local"}:
            st = creative_services.instance(svc["id"]).get("state")
            if st in {"ready", "loading", "stopping"}:
                running_models.append(str(svc.get("name") or svc.get("checkpoint") or "Creative"))

    gpu_info = {}
    with contextlib.suppress(Exception):
        gpu_info = gpu_setup.status()

    blocking_jobs = [
        j.get("kind")
        for j in list_jobs()
        if j.get("state") not in TERMINAL and j.get("kind") in BLOCKING_JOB_KINDS
    ]

    return {
        "preserved": {
            "models_count": len(models),
            "creative_components_count": len(creative_components),
            "runtimes_count": len(runtimes),
            "model_directory": settings["model_directory"],
            "pack_cache_directory": str(pack_dir),
            "pack_cache_entries": pack_entries,
            "pack_cache_bytes": pack_bytes,
        },
        "cleared": {
            "chat_threads_count": _chat_threads_count(),
            "api_keys_count": api_keys_count,
            "agent_projects_count": len(db.all_records("agent_projects")),
            "creative_runs_count": len(db.all_records("creative_runs")),
            "requests_count": requests_count,
            "gpu_policies_count": len(db.all_records("gpu_policies")),
        },
        "running_models": running_models,
        "blocking_jobs": blocking_jobs,
        "gpu_binding_mode": gpu_info.get("binding_mode"),
        "gpu_pinned_to_uuids": gpu_info.get("binding_mode") == "uuids",
    }


def _stop_active_services() -> list[str]:
    stopped: list[str] = []
    with contextlib.suppress(Exception):
        diagnostic_mode.disable(purge_remote=False)
    with contextlib.suppress(Exception):
        ssh_assist.stop()

    from .creative import services as creative_services

    for svc in db.all_records("creative_services"):
        if svc.get("kind") not in {"h3-local", "image-local"}:
            continue
        state = creative_services.instance(svc["id"]).get("state")
        if state in {"ready", "loading", "stopping"}:
            with contextlib.suppress(Exception):
                creative_services.stop_owned(svc["id"])
                stopped.append(str(svc.get("name") or svc["id"]))

    if engine.running_instances() or engine.private_state().get("pid"):
        with contextlib.suppress(Exception):
            engine.stop(_NoopJob(), force=True, stop_all=True)  # type: ignore[arg-type]
            stopped.append("llm-engine")
    return stopped


def _reset_profiles_for_preserved_models() -> int:
    """Drop test/custom profiles; keep only clean portable profiles for non-catalog local models."""
    models = db.all_records("models")
    uncataloged_paths = {
        str(Path(m["path"]).expanduser().resolve())
        for m in models
        if m.get("path") and not m.get("catalog_id")
    }
    kept_profiles: list[dict] = []
    seen_paths: set[str] = set()
    for prof in db.all_records("profiles"):
        raw_path = str(prof.get("model_path") or "").strip()
        if not raw_path:
            continue
        try:
            resolved = str(Path(raw_path).expanduser().resolve())
        except OSError:
            continue
        if resolved in uncataloged_paths and resolved not in seen_paths:
            cleaned = dict(prof)
            cleaned["gpu_uuids"] = []
            cleaned["portable_gpu_binding"] = True
            kept_profiles.append(cleaned)
            seen_paths.add(resolved)

    kept_ids = {prof["id"] for prof in kept_profiles}
    with db.connect() as conn:
        conn.execute("DELETE FROM records WHERE bucket='profiles'")
        now = time.time()
        for prof in kept_profiles:
            conn.execute(
                "INSERT INTO records VALUES('profiles',?,?,?)",
                (prof["id"], json.dumps(prof, ensure_ascii=False, allow_nan=False), now),
            )
    # Clear dangling default_profile_id references on preserved models so backfill_default_profiles()
    # binds cleanly to newly generated target-host profiles on next boot.
    for m in models:
        dpid = m.get("default_profile_id")
        if dpid and dpid not in kept_ids:
            db.patch("models", m["id"], {"default_profile_id": None})
    return len(kept_profiles)


def execute(
    *,
    clear_pack_cache: bool = True,
    oem_mode: bool = False,
    stop_running: bool = True,
) -> dict[str, Any]:
    """Reset Studio to fresh OOBE activation state while keeping models and runtimes intact."""
    if updates.activating():
        raise ValueError(
            "正在应用 Studio 更新，请等待更新完成后再恢复出厂设置 / "
            "Wait for the active Studio update to finish before factory reset"
        )
    active_blocking = [
        j.get("kind")
        for j in list_jobs()
        if j.get("state") not in TERMINAL and j.get("kind") in BLOCKING_JOB_KINDS
    ]
    if active_blocking:
        raise ValueError(
            "当前有正在进行的模型下载或运行环境安装任务，请等待完成或取消后再恢复出厂设置 / "
            "Wait for active downloads or runtime installations to finish before factory reset"
        )

    stopped = _stop_active_services() if stop_running else []

    old_settings = db.settings()
    preserved_settings = {
        key: old_settings[key]
        for key in PRESERVED_SETTINGS_KEYS
        if key in old_settings and old_settings[key] is not None
    }
    preserved_settings.update(
        {
            "idle_unload_minutes": 0,
            "autostart_profile": None,
            "restore_model_on_boot": False,
            "auto_restart_on_crash": False,
            "update_channel": None,
            "locale": "zh-CN",
            "theme": "system",
        }
    )

    root = state_root()
    kept_custom_profiles = _reset_profiles_for_preserved_models()

    with db.connect() as conn:
        placeholders = ",".join("?" for _ in PRESERVED_BUCKETS)
        conn.execute(
            f"DELETE FROM records WHERE bucket NOT IN ({placeholders})",
            tuple(PRESERVED_BUCKETS),
        )
        conn.execute("DELETE FROM credentials")
        conn.execute("DELETE FROM requests")
        conn.execute(
            "INSERT OR REPLACE INTO records VALUES('settings','main',?,?)",
            (json.dumps(preserved_settings, ensure_ascii=False, allow_nan=False), time.time()),
        )

    # Compact SQLite so deleted password hashes and history do not linger in freelist pages.
    db_file = root / "onecat.db"
    if db_file.is_file():
        with contextlib.suppress(sqlite3.Error):
            with sqlite3.connect(db_file, timeout=30) as vconn:
                vconn.execute("VACUUM")

    # Remove chat conversation database completely.
    for suffix in ("studio.db", "studio.db-wal", "studio.db-shm"):
        with contextlib.suppress(OSError):
            (root / suffix).unlink(missing_ok=True)

    # Wipe volatile user/test directories while keeping models/, runtimes/, creative-models/, bin/.
    for folder_name in VOLATILE_STATE_DIRS:
        target = root / folder_name
        if target.exists():
            with contextlib.suppress(OSError):
                shutil.rmtree(target)

    freed_pack_bytes = _clear_pack_cache() if clear_pack_cache else 0
    initialize_paths()

    # Clear root-owned GPU helper ledger/journals when invoked as root (OEM sealing).
    if oem_mode and os.geteuid() == 0:
        gpu_state_dir = Path("/var/lib/onecat-studio")
        if gpu_state_dir.is_dir() and not gpu_state_dir.is_symlink():
            for fname in ("ledger.json", "journal.json"):
                with contextlib.suppress(OSError):
                    (gpu_state_dir / fname).unlink(missing_ok=True)

    # Clear in-memory caches so the running manager immediately reflects fresh state.
    with contextlib.suppress(Exception):
        auth._attempts.clear()
    with contextlib.suppress(Exception):
        gpu_control.invalidate_snapshot_cache()
    with contextlib.suppress(Exception):
        gpu.invalidate_helper_cache()
    with contextlib.suppress(Exception):
        telemetry.samples.clear()

    # For interactive (non-OEM) resets on the same machine, backfill clean default profiles now.
    # For OEM disk-cloning resets, defer profile GPU binding to the target machine's first boot.
    rebuilt_profiles = 0
    if not oem_mode:
        with contextlib.suppress(Exception):
            from .catalog import backfill_default_profiles

            rebuilt_profiles = len(backfill_default_profiles())

    return {
        "ok": True,
        "initialized": False,
        "oem_mode": oem_mode,
        "stopped_services": stopped,
        "preserved_models": len(db.all_records("models")),
        "preserved_creative_components": len(db.all_records("creative_components")),
        "preserved_runtimes": len([r for r in db.all_records("runtimes") if r.get("validated")]),
        "kept_custom_profiles": kept_custom_profiles,
        "rebuilt_default_profiles": rebuilt_profiles,
        "cleared_pack_cache": clear_pack_cache,
        "freed_pack_cache_bytes": freed_pack_bytes,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Reset 1Cat Studio to factory OOBE state while preserving downloaded models and runtimes."
    )
    parser.add_argument(
        "--oem",
        action="store_true",
        help="OEM disk-cloning mode: keep profiles unbound to this host's GPU UUIDs for target-machine first boot.",
    )
    parser.add_argument(
        "--keep-pack-cache",
        action="store_true",
        help="Keep pre-packed .1cw cache files (recommended only when cloning to identical GPU hardware).",
    )
    parser.add_argument(
        "--preview",
        action="store_true",
        help="Print what would be preserved and cleared without modifying anything.",
    )
    args = parser.parse_args()
    if args.preview:
        print(json.dumps(preview(), ensure_ascii=False, indent=2))
        return 0
    result = execute(
        clear_pack_cache=not args.keep_pack_cache,
        oem_mode=args.oem,
        stop_running=True,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
