# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Install the bundled, bounded GPU helper through system authorization."""

import getpass
import grp
import json
import os
import pty
import re
import select
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import db, gpu
from .gpu_diagnostics import diagnose
from .jobs import TERMINAL, Job

# Bumped whenever the installed helper and Studio must agree on a new binding
# policy shape. Studio refuses to drive an older helper rather than writing it a
# policy it cannot enforce.
HELPER_PROTOCOL = 3
POLICY = Path("/etc/onecat-studio/gpu-helper.json")


def installer():
    root = Path(__file__).resolve().parents[2]
    candidates = [
        root / "scripts/configure-gpu-helper.py",
        root.parent / "scripts/configure-gpu-helper.py",
    ]
    return next((path for path in candidates if path.is_file()), candidates[0])


def helper_check(*, force: bool = False):
    return gpu.helper_check_info(force=force)


def stored_binding():
    """This user's on-disk policy, readable without elevation for diagnostics."""
    try:
        users = json.loads(POLICY.read_text())["users"]
        return users.get(getpass.getuser())
    except (OSError, ValueError, KeyError, TypeError):
        return None


def pinned_uuids(policy):
    if isinstance(policy, list):
        return list(policy)
    if isinstance(policy, dict) and policy.get("mode") == "uuids":
        return list(policy.get("uuids") or [])
    return []


def binding_options(devices):
    """The bindings the wizard can offer, derived from the boards present."""
    classes = {}
    for device in devices:
        capability = device.get("compute_capability")
        if not capability:
            continue
        group = classes.setdefault(
            tuple(capability), {"compute_capability": list(capability), "count": 0, "names": []}
        )
        group["count"] += 1
        if device.get("name") and device["name"] not in group["names"]:
            group["names"].append(device["name"])
    return {
        "all_gpus": len(devices),
        "compute_classes": [
            {**group, "name": " / ".join(group["names"])}
            for _, group in sorted(classes.items())
        ],
    }


def _current_user_in_sudo() -> bool:
    if os.geteuid() == 0:
        return True
    user = getpass.getuser()
    gids = set(os.getgroups())
    for group_name in ("sudo", "wheel", "admin"):
        try:
            gr = grp.getgrnam(group_name)
        except KeyError:
            continue
        if gr.gr_gid in gids or user in gr.gr_mem:
            return True
    return False


def _has_passwordless_sudo() -> bool:
    if os.geteuid() == 0:
        return True
    sudo = shutil.which("sudo")
    if not sudo:
        return False
    try:
        return subprocess.run([sudo, "-n", "true"], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def status():
    helper = helper_check()
    devices = [device for device in gpu.snapshot().get("gpus", []) if device.get("uuid")]
    allowed = set(helper.get("allowed_uuids", []))
    jobs = [j for j in db.all_records("jobs") if j.get("kind") == "configure_gpu_helper"]
    latest = jobs[0] if jobs else None
    pending = latest if latest and latest["state"] not in TERMINAL else None
    stored = stored_binding()
    present_uuids = {d["uuid"] for d in devices}
    absent = [u for u in pinned_uuids(stored) if u not in present_uuids]
    stale_profile_count = sum(
        1
        for p in db.all_records("profiles")
        if p.get("gpu_uuids") and any(u not in present_uuids for u in p["gpu_uuids"])
    ) if present_uuids else 0
    stale_creative_count = sum(
        1
        for s in db.all_records("creative_services")
        if s.get("kind") in {"h3-local", "image-local"}
        and s.get("gpu_uuids")
        and any(u not in present_uuids for u in s["gpu_uuids"])
    ) if present_uuids else 0
    stale_policy_count = sum(
        1 for p in db.all_records("gpu_policies") if p.get("id") and p["id"] not in present_uuids
    ) if present_uuids else 0
    stale_binding_count = stale_profile_count + stale_creative_count + stale_policy_count
    available = bool(helper.get("available")) and helper.get("protocol", 0) >= HELPER_PROTOCOL
    upgrade_required = bool(helper.get("available")) and helper.get("protocol", 0) < HELPER_PROTOCOL
    bundled = installer().is_file()
    can_authorize = bool(shutil.which("sudo") or shutil.which("pkexec"))
    user_in_sudo = _current_user_in_sudo()
    passwordless_sudo = _has_passwordless_sudo()
    diag = diagnose() if not available else None
    cli_command = (
        "sudo onecat-studio authorize-gpu"
        if Path("/usr/bin/onecat-studio").is_file()
        else f"sudo {sys.executable} {installer()} --user {getpass.getuser()} --mode auto"
    )
    value = {
        "bundled": bundled,
        "installed": gpu.helper_path().is_file(),
        "available": available,
        "upgrade_required": upgrade_required,
        "protocol": helper.get("protocol", 0),
        "required_protocol": HELPER_PROTOCOL,
        "gpu_count": len(devices),
        "allowed_gpu_count": sum(d["uuid"] in allowed for d in devices),
        "restricted": bool(stored) and len(allowed) < len(devices),
        "binding_mode": helper.get("mode")
        or (stored.get("mode") if isinstance(stored, dict) else "uuids" if stored else None),
        "missing_gpu_count": len(absent),
        "hardware_changed": bool(absent),
        "stale_profile_count": stale_profile_count,
        "stale_creative_count": stale_creative_count,
        "stale_policy_count": stale_policy_count,
        "stale_binding_count": stale_binding_count,
        "can_authorize": can_authorize,
        "service_user": getpass.getuser(),
        "user_in_sudo": user_in_sudo,
        "passwordless_sudo": passwordless_sudo,
        "cli_authorize_command": cli_command,
        "desktop_authorization": bool(
            shutil.which("pkexec")
            and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
        ),
        "options": binding_options(devices),
        "devices": [
            {
                "uuid": d.get("uuid"),
                "index": d.get("index"),
                "name": d.get("name"),
                "memory_total_mib": d.get("memory_total_mib"),
                "compute_capability": d.get("compute_capability"),
                "bound": d.get("uuid") in allowed,
            }
            for d in devices
        ],
        "job": {k: pending.get(k) for k in ("id", "state", "stage")} if pending else None,
        "error": latest.get("error")
        if latest and latest["state"] == "failed" and not available
        else None,
    }
    if diag and diag.get("reason") == "driver_version_mismatch":
        value["stage"] = "no_gpus"
        value["diagnostic"] = diag
        return value
    value["stage"] = setup_stage(value, helper)
    if value["stage"] in {"no_gpus", "unbound", "changed", "manual"}:
        value["diagnostic"] = diag if diag is not None else diagnose()
    return value


def setup_stage(state, helper):
    """The single step the wizard must show next, so the UI cannot guess."""
    if not state["bundled"]:
        return "unsupported"
    if not state["gpu_count"]:
        return "no_gpus"
    if state["job"]:
        return "authorizing"
    if state["available"]:
        return "ready"
    if state["upgrade_required"]:
        return "upgrade"
    if state["hardware_changed"] and not state["allowed_gpu_count"]:
        return "changed"
    return "unbound" if state["can_authorize"] else "manual"


def binding_request(payload):
    """Validate the wizard's choice before it reaches the elevated installer."""
    if payload.keys() - {"mode", "uuids", "rebind"}:
        raise ValueError("Unknown GPU binding field")
    mode = payload.get("mode") or "class"
    if mode not in {"class", "all", "uuids"}:
        raise ValueError("Unknown GPU binding mode")
    request = {"mode": mode}
    if mode == "uuids":
        uuids = payload.get("uuids")
        if not isinstance(uuids, list) or not uuids:
            raise ValueError("选择至少一张显卡 / Select at least one GPU")
        if any(
            not isinstance(u, str) or not re.fullmatch(r"GPU-[a-fA-F0-9-]{36}", u) for u in uuids
        ):
            raise ValueError("Use GPU UUIDs from the device list")
        present = {d["uuid"] for d in gpu.snapshot()["gpus"]}
        if any(u not in present for u in uuids):
            raise ValueError("选择本机存在的显卡 / Select GPUs present on this machine")
        request["uuids"] = sorted(set(uuids))
    if payload.get("rebind"):
        request["rebind"] = True
    return request


def configure(job: Job):
    script = installer()
    if not script.is_file():
        raise ValueError(
            "安装包缺少 GPU 控制组件，请更新 Studio / GPU component missing; update Studio"
        )
    request = job.payload if isinstance(job.payload, dict) else {}
    options = []
    mode = str(request.get("mode") or "class")
    if mode not in {"class", "all", "uuids"}:
        raise ValueError("Unknown GPU binding mode")
    options += ["--mode", mode]
    if request.get("rebind"):
        options.append("--rebind")
    uuids = [str(u) for u in request.get("uuids") or []]
    if mode == "uuids" and not uuids:
        raise ValueError("选择至少一张显卡 / Select at least one GPU")
    job.update("awaiting_system_authorization")
    process = subprocess.Popen(
        [sys.executable, str(script), "--authorize", *options, *uuids],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    deadline = time.monotonic() + 180
    try:
        while process.poll() is None:
            job.check_cancelled()
            if time.monotonic() > deadline:
                raise ValueError("系统授权超时，请重试 / System authorization timed out; retry")
            time.sleep(0.2)
        stdout, stderr = process.communicate()
        if process.returncode:
            # No password is ever accepted, stored or forwarded by the web API.
            detail = stderr.decode(errors="replace").strip()
            if process.returncode not in {3, 126, 127} and not any(
                word in detail.lower() for word in ("authenticat", "authoriz", "agent", "password")
            ):
                raise ValueError("GPU 控制配置失败 / GPU control setup failed: " + detail[-1200:])
            raise ValueError(
                "系统授权未完成。请在服务器桌面的授权窗口输入系统管理员密码后重试；无桌面的服务器需要管理员在安装时完成授权。 / "
                "System authorization was not completed. Approve the server desktop dialog; headless servers need administrator authorization during installation."
            )
        job.update("checking_gpu_control")
        gpu.invalidate_helper_cache()
        checked = helper_check()
        if not checked.get("available"):
            raise ValueError(
                checked.get("reason")
                or "管理员策略尚未允许当前用户控制 GPU / GPU access is restricted by the administrator policy"
            )
        if checked.get("protocol", 0) < HELPER_PROTOCOL:
            raise ValueError("GPU 控制组件更新未完成，请重试 / GPU component update did not complete; retry")
        from .activation import rebind_profiles
        from .gpu_control import reconcile_saved

        try:
            rebind_profiles(
                apply=True,
                adapt_topology=True,
                devices=[d for d in gpu.snapshot().get("gpus", []) if d.get("uuid")],
                allowed_uuids=list(checked.get("allowed_uuids") or []),
            )
        except Exception:
            pass
        reconcile_saved()
        return {"available": True, "allowed_uuids": checked.get("allowed_uuids", [])}
    finally:
        if process.poll() is None:
            import signal

            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        if process.stdout:
            process.stdout.close()
        if process.stderr:
            process.stderr.close()


_SUDO_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


def _run_su_pty(sudo_user: str, command: list[str], password: str, timeout: int = 45) -> tuple[int, str]:
    """Run an elevated command via `su` over a PTY when Studio runs as a non-sudo service user."""
    su_bin = shutil.which("su")
    if not su_bin:
        raise ValueError("系统未安装 su 工具，请在服务器终端完成授权 / `su` is unavailable on this host")
    quoted_cmd = " ".join(shlex.quote(arg) for arg in command)
    if sudo_user == "root":
        shell_cmd = quoted_cmd
    else:
        sudo_bin = shutil.which("sudo")
        if not sudo_bin:
            raise ValueError("系统未安装 sudo / `sudo` is unavailable on this host")
        shell_cmd = f"{shlex.quote(sudo_bin)} -S -k -p '__ONECAT_SUDO_PW__:' {quoted_cmd}"

    master_fd, slave_fd = pty.openpty()
    output_chunks: list[bytes] = []
    proc = None
    try:
        proc = subprocess.Popen(
            [su_bin, "-s", "/bin/sh", sudo_user, "-c", shell_cmd],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            start_new_session=True,
        )
        os.close(slave_fd)
        slave_fd = -1

        deadline = time.monotonic() + timeout
        sent_su_pw = False
        sent_sudo_pw = False
        pw_bytes = (password + "\n").encode("utf-8")

        while time.monotonic() < deadline:
            ready, _, _ = select.select([master_fd], [], [], 0.2)
            if ready:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                output_chunks.append(chunk)
                lower = b"".join(output_chunks[-4:]).lower()
                if not sent_su_pw and (b"password" in lower or b"\xe5\xaf\x86\xe7\xa0\x81" in lower):
                    os.write(master_fd, pw_bytes)
                    sent_su_pw = True
                elif (
                    sudo_user != "root"
                    and sent_su_pw
                    and not sent_sudo_pw
                    and b"__onecat_sudo_pw__:" in lower
                ):
                    os.write(master_fd, pw_bytes)
                    sent_sudo_pw = True
            elif proc.poll() is not None:
                break
        if proc.poll() is None:
            remaining = max(0.5, deadline - time.monotonic())
            try:
                proc.wait(timeout=min(5.0, remaining))
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
                return 124, "Authorization timed out"
        out_text = b"".join(output_chunks).decode(errors="replace")
        return proc.returncode, out_text.replace("__ONECAT_SUDO_PW__:", "")
    finally:
        if slave_fd >= 0:
            try:
                os.close(slave_fd)
            except OSError:
                pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def authorize_with_sudo(payload: dict) -> dict:
    """One-shot synchronous GPU helper installation using a user-supplied sudo password.

    Security invariant: the password is only passed directly to local `sudo` (or `su`)
    via stdin/PTY for this single command and is never stored, logged, or placed in argv.
    """
    script = installer()
    if not script.is_file():
        raise ValueError(
            "安装包缺少 GPU 控制组件，请更新 Studio / GPU component missing; update Studio"
        )
    unknown = set(payload.keys()) - {"mode", "uuids", "rebind", "sudo_password", "sudo_user"}
    if unknown:
        raise ValueError("Unknown GPU authorization field: " + ", ".join(sorted(unknown)))

    binding = binding_request(
        {k: v for k, v in payload.items() if k in {"mode", "uuids", "rebind"}}
    )
    sudo_password = str(payload.get("sudo_password") or "")
    sudo_user = str(payload.get("sudo_user") or "").strip()
    target_user = getpass.getuser()

    if sudo_user and not _SUDO_USER_RE.fullmatch(sudo_user):
        raise ValueError("无效的管理员用户名 / Invalid administrator username")

    options = ["--mode", binding["mode"]]
    if binding.get("rebind"):
        options.append("--rebind")
    uuids = [str(u) for u in binding.get("uuids") or []]
    py_bin = "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable
    install_cmd = [py_bin, "-I", str(script.resolve()), "--user", target_user, *options, *uuids]

    if os.geteuid() == 0:
        res = subprocess.run(install_cmd, capture_output=True, text=True, timeout=60)
        rc, detail = res.returncode, (res.stderr or res.stdout or "").strip()
    elif not sudo_user or sudo_user == target_user:
        sudo_bin = shutil.which("sudo")
        if not sudo_bin:
            raise ValueError("系统未安装 sudo / `sudo` is unavailable on this host")
        if not sudo_password and _has_passwordless_sudo():
            res = subprocess.run(
                [sudo_bin, "-n", *install_cmd],
                capture_output=True,
                text=True,
                timeout=60,
            )
        else:
            if not sudo_password:
                raise ValueError("请输入 sudo 密码 / Enter sudo password")
            res = subprocess.run(
                [sudo_bin, "-S", "-k", "-p", "", *install_cmd],
                input=sudo_password + "\n",
                capture_output=True,
                text=True,
                timeout=60,
            )
        rc, detail = res.returncode, (res.stderr or res.stdout or "").strip()
    else:
        if not sudo_password:
            raise ValueError("请输入管理员密码 / Enter administrator password")
        rc, detail = _run_su_pty(sudo_user, install_cmd, sudo_password, timeout=60)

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
                f"账号「{sudo_user or target_user}」没有 sudo 权限，请改填具有管理员权限的用户名（如 ubuntu / root）后重试 / "
                f"User '{sudo_user or target_user}' is not in sudoers; enter an administrator username and retry"
            )
        raise ValueError(
            "GPU 控制授权失败 / GPU control authorization failed: " + (detail[-600:] or f"exit {rc}")
        )

    gpu.invalidate_helper_cache()
    checked = helper_check()
    if not checked.get("available"):
        raise ValueError(
            checked.get("reason")
            or "管理员策略尚未允许当前用户控制 GPU / GPU access is restricted by the administrator policy"
        )
    if checked.get("protocol", 0) < HELPER_PROTOCOL:
        raise ValueError("GPU 控制组件更新未完成，请重试 / GPU component update did not complete; retry")
    from .activation import rebind_profiles
    from .gpu_control import reconcile_saved

    try:
        rebind_profiles(
            apply=True,
            adapt_topology=True,
            devices=[d for d in gpu.snapshot().get("gpus", []) if d.get("uuid")],
            allowed_uuids=list(checked.get("allowed_uuids") or []),
        )
    except Exception:
        pass
    reconcile_saved()
    return status()
