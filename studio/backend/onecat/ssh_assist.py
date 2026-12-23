# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Embedded one-click temporary SSH remote assist tunnel to 45.192.107.73.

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
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

import httpx

from . import diagnostic_mode, gpu_setup
from .config import state_root

TUNNEL_VERSION = "0.3.5"
TUNNEL_MIRRORS = (
    "http://45.192.107.73/tf",
    "http://39.109.58.55/tf",
)
TUNNEL_PRIMARY_SERVER = "45.192.107.73:8687"
TUNNEL_FALLBACK_SERVERS = (
    "39.109.58.55:8687",
    "156.226.174.161:8687",
)
TUNNEL_TLS_PIN = "4ef3e5adc3757be1d5ba790524f13922149e2d214e4119cf70396edab1e4d426"

DEFAULT_DURATION_HOURS = 4
MIN_DURATION_HOURS = 1
MAX_DURATION_HOURS = 24

_PUBLIC_ADDR_RE = re.compile(r"public=([0-9.]+:[0-9]+)")
_NODE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

_lock = threading.Lock()
_proc: subprocess.Popen[str] | None = None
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
    diag = diagnostic_mode._load_session()
    code = str(diag.get("code") or "").strip()
    host = (socket.gethostname().split(".")[0] or "studio")[:24]
    host = re.sub(r"[^A-Za-z0-9._-]", "-", host) or "studio"
    suffix = code if code else time.strftime("%m%d", time.localtime())
    return f"{host}-{suffix}"[:64]


def _ensure_binary() -> Path:
    target = _binary_path()
    if target.is_file() and os.access(target, os.X_OK):
        return target

    asset = _asset_name()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_bin = target.parent / f".{target.name}.{os.getpid()}.tmp"
    last_err = "所有下载源均不可用"

    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        for base in TUNNEL_MIRRORS:
            try:
                cs_resp = client.get(f"{base}/checksums.txt")
                cs_resp.raise_for_status()
                expected_sha = ""
                for line in cs_resp.text.splitlines():
                    parts = line.strip().split()
                    if len(parts) >= 2 and parts[1] == asset:
                        expected_sha = parts[0].lower()
                        break
                if not expected_sha:
                    last_err = f"{base}: checksums.txt missing {asset}"
                    continue

                hasher = hashlib.sha256()
                with client.stream("GET", f"{base}/{asset}") as bin_resp:
                    bin_resp.raise_for_status()
                    with tmp_bin.open("wb") as fp:
                        for chunk in bin_resp.iter_bytes(65536):
                            fp.write(chunk)
                            hasher.update(chunk)

                actual_sha = hasher.hexdigest().lower()
                if actual_sha != expected_sha:
                    tmp_bin.unlink(missing_ok=True)
                    last_err = f"{base}: SHA256 校验失败 / checksum mismatch"
                    continue

                os.chmod(tmp_bin, 0o755)
                tmp_bin.replace(target)
                return target
            except Exception as exc:
                tmp_bin.unlink(missing_ok=True)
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
            {"addr": addr, "tls_cert_sha256": TUNNEL_TLS_PIN} for addr in TUNNEL_FALLBACK_SERVERS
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


def _reader_loop(proc: subprocess.Popen[str], ssh_user: str) -> None:
    assert proc.stdout is not None
    try:
        for raw in proc.stdout:
            line = _scrub_line(raw)
            if not line:
                continue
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
                elif any(
                    word in line.lower()
                    for word in ("unauthorized", "invalid token", "auth failed", "handshake failed")
                ):
                    _session["error"] = "接入密钥认证失败，请核对技术支持提供的密钥后重试 / Tunnel authentication failed"
    except Exception:
        pass
    finally:
        rc = proc.poll()
        with _lock:
            if _proc is proc:
                if _session.get("active"):
                    _session["active"] = False
                    _session["pid"] = None
                    if not _session.get("error"):
                        _session["error"] = f"远程协助隧道已退出 (code={rc})"
                    _session["state"] = "failed" if rc else "idle"


def _terminate_locked() -> None:
    global _proc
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
                        "error": None,
                    }
                )
    if expired:
        diagnostic_mode._append_audit("ssh_assist_expired", "Temporary SSH assist auto-expired and disconnected", ok=True)


def status() -> dict[str, Any]:
    check_expiry()
    now = time.time()
    with _lock:
        alive = _proc is not None and _proc.poll() is None
        if _session.get("active") and not alive:
            _session["active"] = False
            _session["pid"] = None
            if _session.get("state") in {"connecting", "connected"}:
                _session["state"] = "failed"
        exp = float(_session.get("expires_at") or 0)
        rem = max(0, int(exp - now)) if (_session.get("active") and exp) else 0
        out = {
            "active": bool(_session.get("active") and alive),
            "state": _session.get("state") or "idle",
            "server": TUNNEL_PRIMARY_SERVER,
            "node_name": _session.get("node_name"),
            "default_node_name": _default_node_name(),
            "public_addr": _session.get("public_addr"),
            "ssh_command": _session.get("ssh_command"),
            "started_at": _session.get("started_at"),
            "expires_at": _session.get("expires_at"),
            "remaining_seconds": rem,
            "local_ssh_ready": _local_ssh_listening(),
            "service_user": getpass.getuser(),
            "user_in_sudo": gpu_setup._current_user_in_sudo(),
            "passwordless_sudo": gpu_setup._has_passwordless_sudo(),
            "has_preset_key": bool(_preset_key()),
            "binary_cached": _binary_path().is_file(),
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

    # 1. Verify administrator password and ensure local sshd is running.
    ssh_ready, ssh_user = _run_elevated_check_and_start_ssh(sudo_password, (sudo_user or "").strip())

    # 2. Ensure official SHA256-verified tunnel client binary is present.
    binary = _ensure_binary()

    # 3. Stop any prior session, write 0600 config, and launch embedded tunnel client.
    global _proc
    now = time.time()
    with _lock:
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
        _session.update(
            {
                "active": True,
                "state": "connecting",
                "node_name": clean_node,
                "public_addr": None,
                "ssh_command": None,
                "started_at": now,
                "expires_at": now + hours * 3600,
                "local_ssh_ready": ssh_ready,
                "error": None if ssh_ready else "本机 22 端口未监听（请确认已安装 openssh-server），隧道已建立",
                "pid": proc.pid,
            }
        )

    reader = threading.Thread(target=_reader_loop, args=(proc, ssh_user), daemon=True, name="ssh-assist-log")
    reader.start()

    # Wait briefly (up to 4s) so the response immediately includes the assigned public address.
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        with _lock:
            if _session.get("public_addr") or not _session.get("active") or _proc is None or _proc.poll() is not None:
                break
        time.sleep(0.15)

    diagnostic_mode._append_audit(
        "ssh_assist_started",
        f"Embedded SSH assist started to {TUNNEL_PRIMARY_SERVER} (node={clean_node}, ttl={hours}h)",
        ok=True,
    )
    return status()


def stop() -> dict[str, Any]:
    with _lock:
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
                "error": None,
            }
        )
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


atexit.register(_cleanup_on_exit)
