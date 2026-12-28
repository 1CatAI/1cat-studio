# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""VPS release checks and independently supervised OTA transactions (tarball + Ubuntu .deb)."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from . import __version__, db, update_protocol as protocol
from .config import state_root

DEFAULT_CHANNEL = "http://155.103.158.49:8089/onecat/studio/latest.json"
FALLBACK_CHANNELS = (
    "http://156.226.174.161:8089/onecat/studio/latest.json",
)
DEB_UPDATER_PATH = Path("/usr/local/libexec/onecat-studio-updater")
APP_ROOT = Path(__file__).resolve().parents[3]
CACHE_SECONDS = 900
_cache: dict = {}
_updater_cache: dict = {}
TERMINAL = {"installed", "rolled_back", "failed"}


def _short_version(raw: str | None) -> str:
    if not raw:
        return "—"
    return raw.split("-", 1)[0]


def _host_label(url: str) -> str:
    host = urlsplit(url).hostname or url
    if host == "155.103.158.49":
        return "香港直连节点"
    if host == "156.226.174.161":
        return "德国高速节点"
    if host == "studio.1catai.com":
        return "官方节点"
    return host


def channel_url() -> str:
    return protocol.validate_url(
        str(
            db.settings().get("update_channel")
            or os.environ.get("ONECAT_UPDATE_CHANNEL")
            or DEFAULT_CHANNEL
        )
    )


def candidate_channels() -> list[str]:
    primary = channel_url()
    custom = bool(db.settings().get("update_channel") or os.environ.get("ONECAT_UPDATE_CHANNEL"))
    if custom:
        return [primary]
    return [primary, *[u for u in FALLBACK_CHANNELS if u != primary]]


def prefix() -> Path:
    if configured := os.environ.get("ONECAT_STUDIO_PREFIX"):
        return Path(configured).expanduser().resolve()
    if APP_ROOT.parent.name == "releases":
        return APP_ROOT.parent.parent
    return (Path.home() / ".local/share/onecat-studio-app").resolve()


def deployment() -> dict:
    """Describe the running code, not an abandoned installation's current link."""
    path = APP_ROOT / "manifest.json"
    if path.is_file():
        manifest = json.loads(path.read_text())
        if manifest.get("format") == "onecat-studio-linux-v1":
            return {
                "mode": "deb" if manifest.get("install_method") == "deb" else "package",
                "version": manifest["version"],
                "source_commit": manifest.get("source_commit"),
                "sequence": manifest.get("sequence", 0),
            }
    sha = None
    try:
        result = subprocess.run(
            ["git", "-C", str(APP_ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3,
            check=True,
        )
        sha = result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return {
        "mode": "source",
        "version": __version__ + ("-dev." + sha[:8] if sha else "-dev"),
        "source_commit": sha,
        "sequence": 0,
    }


def installed_version() -> str:
    return deployment()["version"]


def updates_root() -> Path:
    root = state_root() / "updates"
    root.mkdir(parents=True, exist_ok=True, mode=0o750)
    return root


def read_status() -> dict:
    try:
        return json.loads((updates_root() / "status.json").read_text())
    except (OSError, ValueError):
        return {}


def activating() -> bool:
    # Interrupted activation remains closed to writes until recovery completes.
    return (state_root() / "updates/activation.json").is_file()


def write_status(**fields) -> dict:
    value = {"updated_at": time.time(), **fields}
    protocol.atomic_json(updates_root() / "status.json", value)
    return value


def deb_updater_available(force: bool = False) -> bool:
    now = time.monotonic()
    if not force and _updater_cache.get("at") and now - _updater_cache["at"] < 60:
        return bool(_updater_cache["ok"])
    ok = False
    if DEB_UPDATER_PATH.is_file():
        try:
            proc = subprocess.run(
                ["sudo", "-n", str(DEB_UPDATER_PATH), "check"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0:
                payload = json.loads(proc.stdout)
                ok = bool(payload.get("available"))
        except (OSError, ValueError, subprocess.SubprocessError):
            ok = False
    _updater_cache.update(at=now, ok=ok)
    return ok


def fetch(force: bool = False) -> dict:
    urls = candidate_channels()
    primary = urls[0]
    if not force and _cache.get("url") == primary and time.time() - _cache.get("at", 0) < CACHE_SECONDS:
        return _cache["manifest"]

    last_error: Exception | None = None
    manifest: dict | None = None
    chosen_url = primary
    for url in urls:
        try:
            request = Request(
                url, headers={"User-Agent": "onecat-studio-ota/2", "Cache-Control": "no-cache"}
            )
            with urlopen(request, timeout=5) as response:
                manifest = protocol.verify(protocol.parse_manifest(response.read(65537)))
                chosen_url = url
                break
        except (OSError, ValueError, KeyError) as exc:
            last_error = exc
            continue
    if manifest is None:
        raise last_error or OSError("Unable to reach any update channel")

    ledger_path = updates_root() / "channel-history.json"
    with (updates_root() / "channel.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        ledger = json.loads(ledger_path.read_text()) if ledger_path.exists() else {}
        previous = ledger.get(primary, {})
        identity = protocol.release_id(manifest)
        if manifest["sequence"] < previous.get("sequence", 0):
            raise ValueError("The update channel returned an older release")
        if manifest["sequence"] == previous.get("sequence") and identity != previous.get(
            "release_id"
        ):
            raise ValueError("An existing release was changed; publish a new sequence")
        ledger[primary] = {"sequence": manifest["sequence"], "release_id": identity}
        protocol.atomic_json(ledger_path, ledger)

    _cache.update(url=primary, at=time.time(), manifest=manifest, source_url=chosen_url)
    return manifest


def busy_reason() -> str | None:
    from .ota import busy_reason as inspect

    return inspect(state_root())


def _installed_runtime_summary() -> dict | None:
    try:
        from . import catalog, db

        runtimes = [r for r in db.all_records("runtimes") if r.get("validated")]
        if not runtimes:
            return None
        top = catalog.newest_first(runtimes)[0]
        caps = top.get("capabilities") or {}
        ver = (
            (top.get("release") or {}).get("version")
            or caps.get("distribution_version")
            or caps.get("vllm_version")
            or top.get("name")
            or ""
        )
        return {
            "id": top.get("id"),
            "name": top.get("name") or f"1Cat-vLLM {ver}",
            "version": str(ver),
        }
    except Exception:
        return None


def _norm_rt_version(raw: str | None) -> str:
    text = str(raw or "").strip().lstrip("vV")
    return text.split("+", 1)[0].strip()


def _is_newer_runtime(target: str, current: str | None) -> bool:
    t_norm = _norm_rt_version(target)
    c_norm = _norm_rt_version(current)
    if not t_norm:
        return False
    if not c_norm:
        return True
    if t_norm == c_norm:
        return False
    try:
        from packaging.version import Version

        return Version(t_norm) > Version(c_norm)
    except Exception:
        return t_norm != c_norm


def _active_engine_runtime_mismatch(current_runtime: dict | None) -> dict | None:
    if not current_runtime:
        return None
    try:
        active = db.get("engine", "active", {}) or {}
        if active.get("state") not in {"ready", "loading", "running", "starting"} and not active.get("pid"):
            return None
        profile = active.get("profile") or {}
        active_rt_id = profile.get("runtime_id")
        if not active_rt_id or active_rt_id == current_runtime.get("id"):
            return None
        active_rt = db.get("runtimes", active_rt_id, {}) or {}
        caps = active_rt.get("capabilities") or {}
        running_ver = str(
            (active_rt.get("release") or {}).get("version")
            or caps.get("distribution_version")
            or caps.get("vllm_version")
            or ""
        )
        if _is_newer_runtime(current_runtime["version"], running_ver):
            return {
                "running_runtime_id": active_rt_id,
                "running_version": _norm_rt_version(running_ver) or running_ver,
                "ready_runtime_id": current_runtime.get("id"),
                "ready_version": _norm_rt_version(current_runtime["version"]),
                "ready_name": current_runtime.get("name") or f"1Cat-vLLM {current_runtime['version']}",
            }
    except Exception:
        return None
    return None


def _catalog_runtime_candidate(force: bool = False) -> dict | None:
    """Discover the newest compatible 1Cat-vLLM release from the independent runtime catalog."""
    try:
        from . import gpu, runtime_releases

        cat = runtime_releases.catalog(force=force)
        devices = gpu.snapshot().get("gpus") or []
        for item in cat.get("items") or []:
            if item.get("prerelease"):
                continue
            if runtime_releases.availability(item, devices):
                continue
            return item
    except Exception:
        return None
    return None


def _build_runtime_update(
    manifest: dict | None,
    current_runtime: dict | None,
    *,
    force: bool = False,
) -> dict | None:
    cur_rt_ver = (current_runtime or {}).get("version") or ""
    manifest_rt = None
    if isinstance(manifest, dict):
        raw = manifest.get("runtime_wheel") or manifest.get("runtime")
        if isinstance(raw, dict) and raw.get("version"):
            from . import runtime_releases as releases

            if not releases.glibc_incompatibility(raw):
                manifest_rt = raw

    catalog_rt = _catalog_runtime_candidate(force=force)

    chosen_manifest = manifest_rt
    chosen_catalog = catalog_rt
    # Prefer whichever source carries the newer runtime version; never gate runtime updates on Studio version.
    use_catalog_as_primary = False
    if chosen_catalog and not chosen_manifest:
        use_catalog_as_primary = True
    elif chosen_catalog and chosen_manifest:
        if _is_newer_runtime(str(chosen_catalog.get("version") or ""), str(chosen_manifest.get("version") or "")):
            use_catalog_as_primary = True

    if use_catalog_as_primary and chosen_catalog:
        target_rt_ver = str(chosen_catalog["version"])
        needs_rt_upgrade = _is_newer_runtime(target_rt_ver, cur_rt_ver)
        is_v2 = chosen_catalog.get("runtime_kind") == "native_v2"
        return {
            "name": chosen_catalog.get("title") or (f"1CatRT {target_rt_ver}" if is_v2 else f"1Cat-vLLM {target_rt_ver}"),
            "version": target_rt_ver,
            "current_version": _norm_rt_version(cur_rt_ver) or None,
            "package_format": "native-v2-tar.gz" if is_v2 else "wheel",
            "runtime_kind": "native_v2" if is_v2 else "python_v1",
            "variant": chosen_catalog.get("variant"),
            "size": int(chosen_catalog.get("bytes") or 0) or None,
            "downloadable": True,
            "can_direct_upgrade": True,
            "release_id": chosen_catalog.get("id"),
            "source": "catalog",
            "needs_upgrade": needs_rt_upgrade,
            "notes": "",
        }

    if chosen_manifest:
        target_rt_ver = str(chosen_manifest["version"])
        downloadable_rt = bool(chosen_manifest.get("url") and chosen_manifest.get("sha256"))
        catalog_release_id = chosen_catalog.get("id") if chosen_catalog else None
        can_direct = bool(catalog_release_id)
        needs_rt_upgrade = (downloadable_rt or can_direct) and _is_newer_runtime(target_rt_ver, cur_rt_ver)
        comp_bytes = sum(int(c.get("size") or 0) for c in (chosen_manifest.get("companion_assets") or []))
        rt_total_size = (int(chosen_manifest["size"]) + comp_bytes) if chosen_manifest.get("size") else (
            int(chosen_catalog.get("bytes") or 0) or None if chosen_catalog else None
        )
        explicit_fmt = chosen_manifest.get("package_format")
        explicit_kind = chosen_manifest.get("runtime_kind")
        manifest_name = str(chosen_manifest.get("name") or "")
        manifest_url = str(chosen_manifest.get("url") or "")
        catalog_matches_v2 = bool(
            chosen_catalog
            and chosen_catalog.get("runtime_kind") == "native_v2"
            and _norm_rt_version(chosen_catalog.get("version")) == _norm_rt_version(target_rt_ver)
        )
        is_v2 = (
            explicit_fmt == "native-v2-tar.gz"
            or explicit_kind == "native_v2"
            or (
                not explicit_kind
                and (
                    catalog_matches_v2
                    or manifest_name.lower().startswith("1catrt")
                    or manifest_url.endswith(".tar.gz")
                )
            )
        )
        pkg_fmt = explicit_fmt or ("native-v2-tar.gz" if is_v2 else "wheel")
        return {
            "name": manifest_name or (f"1CatRT {target_rt_ver}" if is_v2 else f"1Cat-vLLM {target_rt_ver}"),
            "version": target_rt_ver,
            "current_version": _norm_rt_version(cur_rt_ver) or None,
            "package_format": pkg_fmt,
            "runtime_kind": "native_v2" if is_v2 else "python_v1",
            "size": rt_total_size,
            "downloadable": downloadable_rt or can_direct,
            "can_direct_upgrade": can_direct,
            "release_id": catalog_release_id,
            "source": "manifest",
            "needs_upgrade": needs_rt_upgrade,
            "notes": chosen_manifest.get("notes") or "",
        }
    return None


def check(force: bool = False) -> dict:
    current = deployment()
    current_runtime = _installed_runtime_summary()
    runtime_restart_pending = _active_engine_runtime_mismatch(current_runtime)
    is_deb = current["mode"] == "deb"
    updater_ok = deb_updater_available(force=force) if is_deb else True
    supported = protocol.supported_host() and (updater_ok if is_deb else True)
    blocked = busy_reason()
    if is_deb and not updater_ok:
        blocked = (
            "未检测到系统升级助手，请通过新版 .deb 重新安装以启用在线升级 / "
            "System updater helper not installed; install the newer .deb once to enable OTA"
        )
    result = {
        "current": current["version"],
        "current_display": _short_version(current["version"]),
        "current_runtime": current_runtime,
        "runtime_update": None,
        "runtime_restart_pending": runtime_restart_pending,
        "deployment": current,
        "latest": None,
        "latest_display": None,
        "display_name": None,
        "headline": None,
        "highlights": [],
        "compatibility_note": None,
        "deb_version": None,
        "package_format": "deb" if is_deb else "tar.gz",
        "channel": channel_url(),
        "source_host": _host_label(_cache.get("source_url") or channel_url()),
        "mirrors": [],
        "available": False,
        "release_id": None,
        "notes": "",
        "size": None,
        "published": None,
        "verified": False,
        "status": read_status(),
        "error": None,
        "blocked_reason": blocked,
        "supported": supported,
        "updater_available": updater_ok,
    }
    try:
        manifest = fetch(force)
        pkg_fmt = manifest.get("package_format", "tar.gz")
        compatible_pkg = (pkg_fmt == "deb") if is_deb else (pkg_fmt != "deb")
        studio_available = (
            compatible_pkg
            and manifest["sequence"] > current["sequence"]
            and manifest["version"] != current["version"]
        )
        runtime_update = _build_runtime_update(manifest, current_runtime, force=force)
        available = studio_available
        result.update(
            latest=manifest["version"],
            latest_display=_short_version(manifest["version"]),
            runtime_update=runtime_update,
            display_name=manifest.get("display_name") or f"1Cat Studio {_short_version(manifest['version'])}",
            headline=manifest.get("headline") or "",
            highlights=manifest.get("highlights") if isinstance(manifest.get("highlights"), list) else [],
            compatibility_note=manifest.get("compatibility_note") or "",
            deb_version=manifest.get("deb_version"),
            package_format=pkg_fmt,
            source_host=_host_label(_cache.get("source_url") or manifest["url"]),
            mirrors=manifest.get("mirrors") or [],
            release_id=protocol.release_id(manifest),
            available=available,
            notes=manifest.get("notes", ""),
            size=manifest["size"],
            published=manifest.get("release_date"),
            verified=True,
        )
    except (OSError, ValueError, KeyError) as error:
        result["error"] = str(error)[:300]
        # Even if the Studio channel is temporarily unavailable, independent runtime updates remain discoverable.
        result["runtime_update"] = _build_runtime_update(None, current_runtime, force=force)
    return result


def systemd_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def _start_deb_ota(manifest: dict, current: dict, *, port: int) -> dict:
    if not deb_updater_available(force=True):
        raise ValueError(
            "未检测到系统升级助手，请通过新版 .deb 安装一次以开启在线 OTA / "
            "Deb OTA updater helper is unavailable"
        )
    if manifest.get("package_format") != "deb":
        raise ValueError("当前更新通道未提供 .deb 安装包 / Update channel does not provide a .deb package")
    root = updates_root()
    with (root / "request.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = read_status()
        if old.get("stage") and old["stage"] not in TERMINAL:
            raise ValueError("已有系统更新正在进行中 / A Studio update is already in progress")
        operation = uuid.uuid4().hex
        work = root / "operations" / operation
        work.mkdir(parents=True, exist_ok=True, mode=0o750)
        manifest_path = work / "release.json"
        protocol.atomic_json(manifest_path, manifest)
        os.chmod(manifest_path, 0o644)
        listen_port = int(os.environ.get("ONECAT_STUDIO_PORT") or os.environ.get("ONECAT_STUDIO_LISTEN_PORT") or port or 8888)
        write_status(
            stage="queued",
            version=manifest["version"],
            previous_version=current["version"],
            operation=operation,
            ok=None,
            release_id=protocol.release_id(manifest),
            source_host=_host_label(manifest["url"]),
            percent=0.0,
            started_at=time.time(),
        )
        proc = subprocess.run(
            [
                "sudo",
                "-n",
                str(DEB_UPDATER_PATH),
                "start",
                "--manifest",
                str(manifest_path),
                "--state",
                str(state_root()),
                "--operation",
                operation,
                "--port",
                str(listen_port),
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()[:300] or "Failed to launch system updater"
            write_status(
                stage="failed",
                version=manifest["version"],
                previous_version=current["version"],
                operation=operation,
                ok=False,
                detail=detail,
            )
            raise ValueError("无法启动系统升级服务：" + detail)
        return {"version": manifest["version"], "operation": operation, "mode": "deb"}


def start(manifest: dict, *, port: int, switch_to_release: bool = False) -> dict:
    manifest = protocol.verify(manifest)
    if not protocol.supported_host():
        raise ValueError("OTA currently supports Linux x86_64")
    current = deployment()
    if manifest["version"] == current["version"] or manifest["sequence"] <= current["sequence"]:
        raise ValueError("This release is already installed or older than the running release")
    if reason := busy_reason():
        raise ValueError(reason)
    if current["mode"] == "deb":
        return _start_deb_ota(manifest, current, port=port)
    if current["mode"] == "source" and not switch_to_release:
        raise ValueError("Confirm switching from source to a published release")
    root = updates_root()
    with (root / "request.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = read_status()
        if old.get("stage") and old["stage"] not in TERMINAL:
            raise ValueError("A Studio update is already in progress")
        if activating():
            raise ValueError("An interrupted Studio update needs recovery")
        operation = uuid.uuid4().hex
        work = root / "operations" / operation
        worker = work / "onecat_ota"
        worker.mkdir(parents=True, mode=0o700)
        (worker / "__init__.py").write_text("")
        for name in ("ota.py", "update_protocol.py"):
            shutil.copy2(Path(__file__).with_name(name), worker / name)
        (worker / "data").mkdir()
        shutil.copy2(protocol.KEYS, worker / "data/update-keys.json")
        protocol.atomic_json(work / "release.json", manifest)
        manager = os.environ.get("ONECAT_STUDIO_SERVICE", "onecat-studio.service")
        if not re.fullmatch(r"onecat-studio(?:-[a-z0-9-]+)?\.service", manager):
            raise ValueError("Invalid Studio service name")
        try:
            mode = subprocess.run(
                ["systemctl", "--user", "show", manager, "-p", "KillMode", "--value"],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError("The Studio user service is unavailable") from error
        if mode != "process":
            raise ValueError(
                "Studio service needs KillMode=process before OTA can preserve inference"
            )
        unit_name = manager.removesuffix(".service") + "-update.service"
        command = [
            sys.executable,
            "-m",
            "onecat_ota.ota",
            "--manifest",
            str(work / "release.json"),
            "--prefix",
            str(prefix()),
            "--state",
            str(state_root()),
            "--port",
            os.environ.get("ONECAT_STUDIO_LISTEN_PORT", str(port)),
            "--service",
            manager,
            "--operation",
            operation,
        ]
        if os.environ.get("ONECAT_STUDIO_BIND_MODE") != "auto":
            command.extend(["--host", os.environ.get("ONECAT_STUDIO_LISTEN_HOST", db.settings()["host"])])
        unit = Path.home() / ".config/systemd/user" / unit_name
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text(
            "[Unit]\nDescription=1Cat Studio OTA\nAfter=network-online.target\n\n[Service]\n"
            "Type=simple\nExecStart=" + " ".join(systemd_quote(x) for x in command) + "\n"
            "Environment=" + systemd_quote("PYTHONPATH=" + str(work)) + "\n"
            "Environment=PYTHONUNBUFFERED=1\nRestart=on-failure\nRestartSec=5\n"
            "UMask=0077\nTimeoutStopSec=60\n\n[Install]\nWantedBy=default.target\n"
        )
        write_status(
            stage="queued",
            version=manifest["version"],
            previous_version=current["version"],
            operation=operation,
            ok=None,
            release_id=protocol.release_id(manifest),
            service=manager,
        )
        try:
            subprocess.run(
                ["systemctl", "--user", "daemon-reload"], check=True, capture_output=True
            )
            subprocess.run(
                ["systemctl", "--user", "enable", unit_name], check=True, capture_output=True
            )
            subprocess.run(
                ["systemctl", "--user", "restart", unit_name], check=True, capture_output=True
            )
        except (OSError, subprocess.SubprocessError) as error:
            write_status(
                stage="failed",
                operation=operation,
                ok=False,
                detail="Could not start the OTA worker",
            )
            raise ValueError("Could not start the Studio update service") from error
        return {"version": manifest["version"], "operation": operation, "unit": unit_name}
