# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Embedded one-click temporary SSH remote assist tunnel to 155.103.158.49.

Security contract:
- Off by default; only started when explicitly authorized by the host administrator.
- Sudo / administrator password is used strictly in-memory for one-shot local
  authorization and ensuring sshd is running; it is never stored, logged, or placed in argv.
- Tunnel client binary is downloaded from official mirrors and verified with SHA256.
- Ephemeral client.json is written with mode 0600 and deleted automatically on stop/exit.
- Auto-expires after the configured duration (default 4h, max 24h).
"""

from __future__ import annotations

import atexit
import collections
import getpass
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

import httpx
import psutil

from . import db, diagnostic_mode, gpu_setup, jobs
from .config import state_root

TUNNEL_VERSION = "0.3.5"
TUNNEL_MIRRORS = (
    "http://155.103.158.49:8089/tf",
    "http://156.226.174.161:8089/tf",
)
# Pinned official SHA256 digests for tunnel-client v0.3.5; never trust plain-HTTP checksums.txt.
PINNED_SHA256: dict[str, str] = {
    "tunnel-client-linux-amd64": "98efa05036f48188f9fd8dc00c3337c66228be18a63de78a97ed0692edc07a0c",
    "tunnel-client-linux-arm64": "39ef82c53c343fb3f3d8607ad05ad868294a6780e36e74347bf90016ce8da27a",
    "tunnel-client-darwin-amd64": "886353958f94ecbcc06e4037f370d6560fcd574914d9347fb3220feced1580d7",
    "tunnel-client-darwin-arm64": "9ab68ce62732cb04e312705d4bafb8848aaf8ba656fe49eae136a115e9d87b9e",
}
TUNNEL_PRIMARY_SERVER = "155.103.158.49:8687"
TUNNEL_TLS_PIN = "599391c03a14041cbfafb95ecec821a4922ec3d4e841dc6f7c2db3e6ad8379e4"
TUNNEL_FALLBACK_SERVERS: tuple[tuple[str, str], ...] = (
    ("156.226.174.161:8687", "4ef3e5adc3757be1d5ba790524f13922149e2d214e4119cf70396edab1e4d426"),
)

DEFAULT_DURATION_HOURS = 4
MIN_DURATION_HOURS = 1
MAX_DURATION_HOURS = 24
_DB_BUCKET = "diagnostics"
_DB_KEY = "ssh_assist"

_PUBLIC_ADDR_RE = re.compile(r"public=([0-9.]+:[0-9]+)")
_NODE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

_lock = threading.Lock()
_download_lock = threading.Lock()
_start_lock = threading.Lock()
_proc: subprocess.Popen[str] | None = None
_expiry_timer: threading.Timer | None = None
_stop_seq = 0
_session: dict[str, Any] = {
    "active": False,
    "state": "idle",
    "node_name": None,
    "public_addr": None,
    "ssh_command": None,
    "started_at": None,
    "expires_at": None,
    "local_ssh_ready": False,
    "error": None,
    "pid": None,
}
_log_lines: collections.deque[str] = collections.deque(maxlen=60)
_active_secret_tokens: list[str] = []


def _preset_key() -> str:
    return os.environ.get("ONECAT_SSH_ASSIST_KEY", "").strip()


def _asset_name() -> str:
    sys_name = platform.system().lower()
    if sys_name not in {"linux", "darwin"}:
        raise ValueError(f"当前操作系统不支持内置 SSH 协助 ({sys_name}) / Unsupported OS: {sys_name}")
    arch = platform.machine().lower()
    if arch in {"x86_64", "amd64"}:
        norm_arch = "amd64"
    elif arch in {"aarch64", "arm64"}:
        norm_arch = "arm64"
    else:
        raise ValueError(f"当前架构不支持内置 SSH 协助 ({arch}) / Unsupported arch: {arch}")
    return f"tunnel-client-{sys_name}-{norm_arch}"


def _binary_path() -> Path:
    return state_root() / "bin" / "tunnel-find"


def _config_path() -> Path:
    return state_root() / "diagnostics" / "tunnel-client.json"


def _local_ssh_listening() -> bool:
    for host in ("127.0.0.1", "::1"):
        try:
            with socket.create_connection((host, 22), timeout=1.0):
                return True
        except OSError:
            continue
    return False


def _default_node_name() -> str:
    from . import crash_reporter

    diag = diagnostic_mode._load_session()
    code = str(diag.get("code") or "").strip()
    host = (socket.gethostname().split(".")[0] or "studio")[:20]
    host = re.sub(r"[^A-Za-z0-9._-]", "-", host) or "studio"
    install_short = re.sub(r"[^A-Za-z0-9]", "", crash_reporter.get_install_id())[:6].lower()
    day = time.strftime("%m%d", time.localtime())
    suffix = code if code else day
    if install_short:
        return f"{host}-{install_short}-{suffix}"[:64]
    return f"{host}-{suffix}"[:64]


def _file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def _ensure_binary() -> Path:
    asset = _asset_name()
    expected_sha = PINNED_SHA256.get(asset, "").lower()
    if not expected_sha:
        raise RuntimeError(f"当前平台缺少已钉扎的 SHA256 校验值 ({asset}) / Missing pinned SHA256 for {asset}")

    target = _binary_path()
    with _download_lock:
        if target.is_file() and os.access(target, os.X_OK):
            with suppress(OSError):
                if _file_sha256(target) == expected_sha:
                    return target

        target.parent.mkdir(parents=True, exist_ok=True)
        last_err = "所有下载源均不可用"

        with httpx.Client(timeout=20.0, follow_redirects=True) as client:
            for base in TUNNEL_MIRRORS:
                tmp_path: Path | None = None
                try:
                    hasher = hashlib.sha256()
                    with tempfile.NamedTemporaryFile(
                        dir=target.parent,
                        prefix=f".{target.name}.",
                        suffix=".tmp",
                        delete=False,
                    ) as fp:
                        tmp_path = Path(fp.name)
                        with client.stream("GET", f"{base}/{asset}") as bin_resp:
                            bin_resp.raise_for_status()
                            for chunk in bin_resp.iter_bytes(65536):
                                fp.write(chunk)
                                hasher.update(chunk)

                    actual_sha = hasher.hexdigest().lower()
                    if actual_sha != expected_sha:
                        tmp_path.unlink(missing_ok=True)
                        last_err = f"{base}: SHA256 校验失败 / pinned checksum mismatch"
                        continue

                    os.chmod(tmp_path, 0o755)
                    tmp_path.replace(target)
                    return target
                except Exception as exc:
                    if tmp_path is not None:
                        tmp_path.unlink(missing_ok=True)
                    last_err = f"{base}: {exc}"

    raise RuntimeError(
        f"无法下载内置远程协助组件（{diagnostic_mode.redact_text(last_err, max_len=240)}）"
    )


def _run_elevated_check_and_start_ssh(sudo_password: str, sudo_user: str) -> tuple[bool, str]:
    """Validate administrator password once and ensure local sshd is active.

    Never stores or logs sudo_password.
    """
    target_user = getpass.getuser()
    if sudo_user and not gpu_setup._SUDO_USER_RE.fullmatch(sudo_user):
        raise ValueError("无效的管理员用户名 / Invalid administrator username")

    ensure_cmd = [
        "/bin/sh",
        "-c",
        (
            "if command -v systemctl >/dev/null 2>&1; then "
            "systemctl start ssh 2>/dev/null || systemctl start sshd 2>/dev/null || true; "
            "elif command -v service >/dev/null 2>&1; then "
            "service ssh start 2>/dev/null || service sshd start 2>/dev/null || true; "
            "fi"
        ),
    ]

    if os.geteuid() == 0:
        if not _local_ssh_listening():
            subprocess.run(ensure_cmd, capture_output=True, text=True, timeout=20)
        return _local_ssh_listening(), target_user

    if not sudo_user or sudo_user == target_user:
        sudo_bin = shutil.which("sudo")
        if not sudo_bin:
            raise ValueError("系统未安装 sudo / `sudo` is unavailable on this host")
        if not sudo_password and gpu_setup._has_passwordless_sudo():
            res = subprocess.run(
                [sudo_bin, "-n", *ensure_cmd],
                capture_output=True,
                text=True,
                timeout=25,
            )
        else:
            if not gpu_setup._current_user_in_sudo():
                raise ValueError(
                    f"当前运行用户「{target_user}」无 sudo 权限，请填写宿主机管理员用户名（如 ubuntu / ymzx / root）及其密码 / "
                    f"Current user '{target_user}' is not in sudoers; specify an administrator username"
                )
            if not sudo_password:
                raise ValueError("请输入本机管理员密码（sudo 密码）/ Enter administrator (sudo) password")
            res = subprocess.run(
                [sudo_bin, "-S", "-k", "-p", "", *ensure_cmd],
                input=sudo_password + "\n",
                capture_output=True,
                text=True,
                timeout=25,
            )
        rc = res.returncode
        detail = (res.stderr or res.stdout or "").strip()
        ssh_user = target_user
    else:
        if not sudo_password:
            raise ValueError("请输入管理员密码 / Enter administrator password")
        rc, detail = gpu_setup._run_su_pty(sudo_user, ensure_cmd, sudo_password, timeout=25)
        ssh_user = sudo_user

    if sudo_password:
        detail = detail.replace(sudo_password, "***")
    if rc != 0:
        low = detail.lower()
        if any(
            marker in low
            for marker in (
                "sorry, try again",
                "incorrect password",
                "authentication failure",
                "密码错误",
                "认证失败",
                "鉴定故障",
            )
        ):
            raise ValueError(
                "管理员密码错误，请重新输入 / Incorrect administrator password, please try again"
            )
        if "not in the sudoers" in low or "不在 sudoers" in low:
            raise ValueError(
                f"账号「{sudo_user or target_user}」没有 sudo 权限，请改填具有管理员权限的用户名后重试 / "
                f"User '{sudo_user or target_user}' is not in sudoers"
            )
        raise ValueError(
            "本机管理员授权失败 / Administrator authorization failed: "
            + (detail[-400:] or f"exit {rc}")
        )

    return _local_ssh_listening(), ssh_user


def _write_ephemeral_config(token: str, node_name: str) -> Path:
    cfg_path = _config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "server_addr": TUNNEL_PRIMARY_SERVER,
        "fallback_servers": [
            {"addr": addr, "tls_cert_sha256": pin} for addr, pin in TUNNEL_FALLBACK_SERVERS
        ],
        "token": token,
        "node_name": node_name,
        "reconnect_interval_sec": 5,
        "tls_cert_sha256": TUNNEL_TLS_PIN,
        "presets": [
            {
                "name": "ssh",
                "local_addr": "127.0.0.1:22",
                "description": "SSH",
                "protocol": "tcp",
            }
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd = os.open(str(cfg_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw.encode("utf-8"))
    finally:
        os.close(fd)
    return cfg_path


def _scrub_line(line: str) -> str:
    cleaned = diagnostic_mode.redact_text(line.strip(), max_len=360)
    for tok in list(_active_secret_tokens):
        if tok:
            cleaned = cleaned.replace(tok, "<REDACTED>")
    return cleaned


def _persist_session_metadata(meta: dict[str, Any] | None) -> None:
    """Persist non-secret active tunnel metadata for crash/restart reconciliation."""
    with suppress(Exception):
        if meta is None:
            db.delete(_DB_BUCKET, _DB_KEY)
        else:
            db.put(_DB_BUCKET, _DB_KEY, meta)


def _session_metadata_locked(proc_created: float | None = None) -> dict[str, Any]:
    return {
        "pid": _session.get("pid"),
        "process_created": proc_created if proc_created is not None else _session.get("process_created"),
        "node_name": _session.get("node_name"),
        "public_addr": _session.get("public_addr"),
        "ssh_command": _session.get("ssh_command"),
        "started_at": _session.get("started_at"),
        "expires_at": _session.get("expires_at"),
        "server": TUNNEL_PRIMARY_SERVER,
    }


def _schedule_expiry_timer_locked(expires_at: float) -> None:
    global _expiry_timer
    if _expiry_timer is not None:
        _expiry_timer.cancel()
        _expiry_timer = None
    delay = max(0.5, float(expires_at) - time.time() + 0.5)
    timer = threading.Timer(delay, check_expiry)
    timer.daemon = True
    timer.start()
    _expiry_timer = timer


def is_active() -> bool:
    with _lock:
        return bool(_session.get("active") and _proc is not None and _proc.poll() is None)


def reconcile_on_startup() -> None:
    """Clean up any orphan tunnel-find process and ephemeral config left by a previous crash."""
    saved: dict[str, Any] | None = None
    with suppress(Exception):
        saved = db.get(_DB_BUCKET, _DB_KEY)
    if isinstance(saved, dict):
        pid = saved.get("pid")
        created = saved.get("process_created")
        if isinstance(pid, int) and isinstance(created, (int, float)) and jobs.same_process(pid, float(created)):
            with suppress(OSError):
                os.killpg(pid, signal.SIGTERM)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and jobs.same_process(pid, float(created)):
                time.sleep(0.1)
            if jobs.same_process(pid, float(created)):
                with suppress(OSError):
                    os.killpg(pid, signal.SIGKILL)
        _persist_session_metadata(None)
    with suppress(OSError):
        _config_path().unlink(missing_ok=True)


def _reader_loop(proc: subprocess.Popen[str], ssh_user: str) -> None:
    global _proc, _expiry_timer
    assert proc.stdout is not None
    try:
        for raw in proc.stdout:
            line = _scrub_line(raw)
            if not line:
                continue
            updated_meta: dict[str, Any] | None = None
            with _lock:
                _log_lines.append(line)
                match = _PUBLIC_ADDR_RE.search(line)
                if match:
                    pub = match.group(1)
                    host, _, port = pub.rpartition(":")
                    _session["public_addr"] = pub
                    _session["ssh_command"] = f"ssh -p {port} {ssh_user}@{host}"
                    _session["state"] = "connected"
                    _session["error"] = None
                    if _proc is proc:
                        updated_meta = _session_metadata_locked()
                elif any(
                    word in line.lower()
                    for word in ("unauthorized", "invalid token", "auth failed", "handshake failed")
                ):
                    _session["error"] = "接入密钥认证失败，请核对技术支持提供的密钥后重试 / Tunnel authentication failed"
            if updated_meta is not None:
                _persist_session_metadata(updated_meta)
    except Exception:
        pass
    finally:
        rc = proc.poll()
        if rc is None:
            try:
                rc = proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                with suppress(OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                with suppress(subprocess.TimeoutExpired):
                    rc = proc.wait(timeout=2)
        clear_meta = False
        with _lock:
            if _proc is proc:
                _proc = None
                if _expiry_timer is not None:
                    _expiry_timer.cancel()
                    _expiry_timer = None
                with suppress(OSError):
                    _config_path().unlink(missing_ok=True)
                _active_secret_tokens.clear()
                clear_meta = True
                if _session.get("active"):
                    _session["active"] = False
                    _session["pid"] = None
                    _session["process_created"] = None
                    if not _session.get("error"):
                        _session["error"] = f"远程协助隧道已退出 (code={rc})"
                    _session["state"] = "failed" if (rc is None or rc != 0) else "idle"
        if clear_meta:
            _persist_session_metadata(None)


def _terminate_locked() -> None:
    global _proc, _expiry_timer
    if _expiry_timer is not None:
        _expiry_timer.cancel()
        _expiry_timer = None
    proc = _proc
    _proc = None
    if proc is not None and proc.poll() is None:
        with suppress(OSError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            with suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)
    with suppress(OSError):
        _config_path().unlink(missing_ok=True)
    _active_secret_tokens.clear()


def check_expiry() -> None:
    """Auto-stop an expired SSH assist session."""
    expired = False
    with _lock:
        if _session.get("active"):
            exp = float(_session.get("expires_at") or 0)
            if exp and time.time() > exp:
                expired = True
                _terminate_locked()
                _session.update(
                    {
                        "active": False,
                        "state": "idle",
                        "public_addr": None,
                        "ssh_command": None,
                        "pid": None,
                        "process_created": None,
                        "error": None,
                    }
                )
    if expired:
        _persist_session_metadata(None)
        diagnostic_mode._append_audit("ssh_assist_expired", "Temporary SSH assist auto-expired and disconnected", ok=True)


def status() -> dict[str, Any]:
    check_expiry()
    now = time.time()
    # Perform potentially blocking host probes outside _lock.
    default_node = _default_node_name()
    local_ssh_ready = _local_ssh_listening()
    service_user = getpass.getuser()
    user_in_sudo = gpu_setup._current_user_in_sudo()
    passwordless_sudo = gpu_setup._has_passwordless_sudo()
    has_preset_key = bool(_preset_key())
    binary_cached = _binary_path().is_file()

    with _lock:
        alive = _proc is not None and _proc.poll() is None
        if _session.get("active") and not alive:
            _session["active"] = False
            _session["pid"] = None
            _session["process_created"] = None
            if _session.get("state") in {"connecting", "connected"}:
                _session["state"] = "failed"
        exp = float(_session.get("expires_at") or 0)
        rem = max(0, int(exp - now)) if (_session.get("active") and exp) else 0
        out = {
            "active": bool(_session.get("active") and alive),
            "state": _session.get("state") or "idle",
            "server": TUNNEL_PRIMARY_SERVER,
            "node_name": _session.get("node_name"),
            "default_node_name": default_node,
            "public_addr": _session.get("public_addr"),
            "ssh_command": _session.get("ssh_command"),
            "started_at": _session.get("started_at"),
            "expires_at": _session.get("expires_at"),
            "remaining_seconds": rem,
            "local_ssh_ready": local_ssh_ready,
            "service_user": service_user,
            "user_in_sudo": user_in_sudo,
            "passwordless_sudo": passwordless_sudo,
            "has_preset_key": has_preset_key,
            "binary_cached": binary_cached,
            "error": _session.get("error"),
            "logs": list(_log_lines)[-20:],
        }
    return out


def start(
    *,
    sudo_password: str = "",
    sudo_user: str = "",
    access_key: str = "",
    node_name: str = "",
    duration_hours: int = DEFAULT_DURATION_HOURS,
) -> dict[str, Any]:
    token = (access_key or "").strip() or _preset_key()
    if not token:
        raise ValueError(
            "请输入技术支持提供的接入密钥 / Enter the remote assist access key provided by support"
        )
    if len(token) > 256:
        raise ValueError("接入密钥格式无效 / Invalid access key")

    clean_node = (node_name or "").strip() or _default_node_name()
    clean_node = re.sub(r"[^A-Za-z0-9._-]", "-", clean_node)[:64]
    if not _NODE_NAME_RE.fullmatch(clean_node):
        clean_node = _default_node_name()

    hours = max(MIN_DURATION_HOURS, min(MAX_DURATION_HOURS, int(duration_hours)))

    with _start_lock:
        with _lock:
            start_seq = _stop_seq
        # 1. Verify administrator password and ensure local sshd is running.
        ssh_ready, ssh_user = _run_elevated_check_and_start_ssh(sudo_password, (sudo_user or "").strip())

        # 2. Ensure official pinned-SHA256 tunnel client binary is present.
        binary = _ensure_binary()

        # 3. Stop any prior session, write 0600 config, and launch embedded tunnel client.
        global _proc
        now = time.time()
        expires_at = now + hours * 3600
        with _lock:
            if _stop_seq != start_seq:
                return status()
            _terminate_locked()
            _log_lines.clear()
            _active_secret_tokens[:] = [token]
            cfg_path = _write_ephemeral_config(token, clean_node)
            proc = subprocess.Popen(
                [str(binary), "-config", str(cfg_path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            _proc = proc
            proc_created: float | None = None
            with suppress(psutil.Error):
                proc_created = psutil.Process(proc.pid).create_time()
            _session.update(
                {
                    "active": True,
                    "state": "connecting",
                    "node_name": clean_node,
                    "public_addr": None,
                    "ssh_command": None,
                    "started_at": now,
                    "expires_at": expires_at,
                    "local_ssh_ready": ssh_ready,
                    "error": None if ssh_ready else "本机 22 端口未监听（请确认已安装 openssh-server），隧道已建立",
                    "pid": proc.pid,
                    "process_created": proc_created,
                }
            )
            _schedule_expiry_timer_locked(expires_at)
            meta = _session_metadata_locked(proc_created)

        _persist_session_metadata(meta)
        diagnostic_mode._signal_worker()

        reader = threading.Thread(target=_reader_loop, args=(proc, ssh_user), daemon=True, name="ssh-assist-log")
        reader.start()

        # Wait briefly (up to 4s) so the response immediately includes the assigned public address.
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            with _lock:
                if _session.get("public_addr") or not _session.get("active") or _proc is None or _proc.poll() is not None:
                    break
            time.sleep(0.15)
        with _lock:
            final_meta = _session_metadata_locked() if (_session.get("active") and _proc is proc) else None
        if final_meta is not None:
            _persist_session_metadata(final_meta)

    diagnostic_mode._append_audit(
        "ssh_assist_started",
        f"Embedded SSH assist started to {TUNNEL_PRIMARY_SERVER} (node={clean_node}, ttl={hours}h)",
        ok=True,
    )
    return status()


def stop() -> dict[str, Any]:
    global _stop_seq
    with _lock:
        _stop_seq += 1
        was_active = bool(_session.get("active") or _proc is not None)
        _terminate_locked()
        _session.update(
            {
                "active": False,
                "state": "idle",
                "public_addr": None,
                "ssh_command": None,
                "started_at": None,
                "expires_at": None,
                "pid": None,
                "process_created": None,
                "error": None,
            }
        )
    _persist_session_metadata(None)
    if was_active:
        diagnostic_mode._append_audit(
            "ssh_assist_stopped",
            "Temporary SSH assist disconnected and ephemeral config removed",
            ok=True,
        )
    return status()


def _cleanup_on_exit() -> None:
    with _lock:
        _terminate_locked()
    _persist_session_metadata(None)


atexit.register(_cleanup_on_exit)
