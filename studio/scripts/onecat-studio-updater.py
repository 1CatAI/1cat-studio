#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Root-owned, signature-enforced Ubuntu .deb OTA updater for 1Cat Studio.

Invoked by the unprivileged `onecat` service user via a bounded sudoers rule:
  onecat ALL=(root) NOPASSWD: /usr/local/libexec/onecat-studio-updater *

Safety guarantees:
1. Runs on system /usr/bin/python3 inside an independent transient systemd unit
   (`onecat-studio-ota`) so it survives `systemctl restart onecat-studio.service`.
2. Re-verifies the manifest's Ed25519 signature against root-owned pinned keys
   BEFORE downloading or installing anything.
3. Re-verifies exact byte size, SHA256 digest, Debian package name
   (`onecat-studio`), and strictly increasing sequence number.
4. Supports HTTP Range resumable downloads and automatic mirror failover
   (Hong Kong primary -> Germany fallback).
5. Backs up SQLite databases and previous installation before `dpkg -i`,
   verifies `/api/health` on the new release, and rolls back automatically if
   the upgraded service fails to become healthy.
6. Preserves any running vLLM inference workers (KillMode=process).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pwd
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

PROTOCOL_VERSION = 1
OPT_ROOT = Path("/opt/onecat-studio")
KEYS_CANDIDATES = (
    Path("/etc/onecat-studio/update-keys.json"),
    OPT_ROOT / "studio/backend/onecat/data/update-keys.json",
)
SERVICE_NAME = "onecat-studio.service"
SERVICE_USER = "onecat"
ALLOWED_STATE_ROOTS = (Path("/var/lib/onecat-studio-data"),)


def _service_uid_gid() -> tuple[int, int] | None:
    try:
        pw = pwd.getpwnam(SERVICE_USER)
        return pw.pw_uid, pw.pw_gid
    except KeyError:
        return None


def _chown_service(path: Path) -> None:
    ids = _service_uid_gid()
    if not ids or os.geteuid() != 0:
        return
    try:
        os.chown(path, ids[0], ids[1])
    except OSError:
        pass


def atomic_json(path: Path, value: dict, *, owner_service: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp_name, 0o644)
        if owner_service:
            _chown_service(Path(tmp_name))
        os.replace(tmp_name, path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def write_status(state: Path, **fields) -> None:
    updates_dir = state / "updates"
    updates_dir.mkdir(parents=True, exist_ok=True)
    _chown_service(updates_dir)
    payload = {"updated_at": time.time(), **fields}
    atomic_json(updates_dir / "status.json", payload, owner_service=True)


def load_pinned_keys_path() -> Path:
    for candidate in KEYS_CANDIDATES:
        if candidate.is_file():
            return candidate
    raise RuntimeError("Pinned OTA public keys file not found")


def verify_manifest_signature(manifest_path: Path, keys_path: Path) -> dict:
    """Verify Ed25519 signature + schema using bundled Studio python before dpkg touches /opt."""
    verifier_py = OPT_ROOT / "env/bin/python"
    backend_dir = OPT_ROOT / "studio/backend"
    python_exe = str(verifier_py) if verifier_py.is_file() else sys.executable
    script = (
        "import json, sys; "
        f"sys.path.insert(0, {str(backend_dir)!r}); "
        "from pathlib import Path; "
        "from onecat import update_protocol as p; "
        "manifest = p.parse_manifest(Path(sys.argv[1]).read_bytes()); "
        "keys = json.loads(Path(sys.argv[2]).read_text()); "
        "verified = p.verify(manifest, keys=keys); "
        "print('VERIFIED_OK=' + json.dumps(verified, ensure_ascii=False))"
    )
    proc = subprocess.run(
        [python_exe, "-c", script, str(manifest_path), str(keys_path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    marker = next(
        (line[len("VERIFIED_OK=") :] for line in proc.stdout.splitlines() if line.startswith("VERIFIED_OK=")),
        None,
    )
    if proc.returncode != 0 or not marker:
        detail = (proc.stderr or proc.stdout).strip()[-300:]
        raise ValueError(f"Manifest signature verification failed: {detail}")
    return json.loads(marker)


def installed_manifest() -> dict:
    path = OPT_ROOT / "manifest.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"version": "0.0.0", "sequence": 0}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(4 * 1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _host_label(url: str) -> str:
    host = urlsplit(url).hostname or url
    if host == "45.192.107.73":
        return "香港主节点"
    if host == "156.226.174.161":
        return "德国备节点"
    return host


def download_with_mirrors(manifest: dict, target: Path, on_progress) -> str:
    """Resumable HTTP Range download with automatic failover across signed mirrors."""
    total = int(manifest["size"])
    expected_sha = str(manifest["sha256"])
    if target.is_file() and target.stat().st_size == total and sha256_file(target) == expected_sha:
        on_progress(total, total, 0.0, 0, _host_label(manifest["url"]))
        return _host_label(manifest["url"])

    urls = [manifest["url"], *[u for u in (manifest.get("mirrors") or []) if u != manifest["url"]]]
    partial = target.with_suffix(target.suffix + ".part")
    target.parent.mkdir(parents=True, exist_ok=True)
    last_error: Exception | None = None

    for url in urls:
        source_label = _host_label(url)
        try:
            if partial.is_file() and partial.stat().st_size >= total:
                if partial.stat().st_size == total and sha256_file(partial) == expected_sha:
                    partial.replace(target)
                    on_progress(total, total, 0.0, 0, source_label)
                    return source_label
                partial.unlink(missing_ok=True)

            offset = partial.stat().st_size if partial.is_file() else 0
            headers = {"User-Agent": "onecat-studio-ota/2", "Accept-Encoding": "identity"}
            if offset > 0:
                headers["Range"] = f"bytes={offset}-"

            try:
                response = urlopen(Request(url, headers=headers), timeout=25)
            except HTTPError as err:
                if err.code == 416 and offset > 0:
                    partial.unlink(missing_ok=True)
                    offset = 0
                    headers.pop("Range", None)
                    response = urlopen(Request(url, headers=headers), timeout=25)
                else:
                    raise

            with response:
                if response.status == 206:
                    expected_range = f"bytes {offset}-{total - 1}/{total}"
                    if response.headers.get("Content-Range") != expected_range:
                        raise ValueError("Invalid Content-Range from mirror")
                elif response.status == 200:
                    offset = 0
                else:
                    raise ValueError(f"Unexpected HTTP status {response.status}")

                started = time.monotonic()
                last_report = 0.0
                count = offset
                on_progress(count, total, 0.0, None, source_label)
                with partial.open("ab" if offset else "wb") as stream:
                    while chunk := response.read(512 * 1024):
                        count += len(chunk)
                        if count > total:
                            raise ValueError("Downloaded .deb exceeds signed size")
                        stream.write(chunk)
                        now = time.monotonic()
                        if now - last_report >= 0.35:
                            elapsed = max(now - started, 0.05)
                            bps = (count - offset) / elapsed
                            eta = int((total - count) / bps) if bps > 1 else None
                            on_progress(count, total, bps, eta, source_label)
                            last_report = now
                    stream.flush()
                    os.fsync(stream.fileno())

            if count != total:
                raise ValueError(f"Incomplete download ({count}/{total} bytes)")
            on_progress(total, total, 0.0, 0, source_label)
            partial.replace(target)
            return source_label
        except (OSError, URLError, HTTPError, ValueError) as exc:
            last_error = exc
            continue

    raise RuntimeError(f"所有更新源下载失败 / All update mirrors failed: {last_error}")


def backup_databases(state: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("onecat.db", "studio.db"):
        src_file = state / name
        if src_file.is_file():
            with sqlite3.connect(src_file) as src, sqlite3.connect(dest / name) as dst:
                src.backup(dst)
            os.chmod(dest / name, 0o600)
            _chown_service(dest / name)


def restore_databases(src_dir: Path, state: Path) -> None:
    for name in ("onecat.db", "studio.db"):
        backup_file = src_dir / name
        if backup_file.is_file():
            with sqlite3.connect(backup_file) as src, sqlite3.connect(state / name) as dst:
                src.backup(dst)
            os.chmod(state / name, 0o640)
            _chown_service(state / name)


def wait_for_health(port: int, expected_version: str | None = None, timeout: float = 55.0) -> bool:
    url = f"http://127.0.0.1:{port}/api/health"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urlopen(url, timeout=3) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read(8192))
                    if data.get("status") == "ok":
                        if not expected_version or data.get("release") == expected_version:
                            return True
        except Exception:
            pass
        time.sleep(1.0)
    return False


def validate_args_security(state: Path, manifest: Path, operation: str, port: int) -> None:
    resolved_state = state.resolve()
    if not any(resolved_state == root or resolved_state.is_relative_to(root) for root in ALLOWED_STATE_ROOTS):
        raise ValueError("State directory is outside permitted Studio data path")
    if not re.fullmatch(r"[a-f0-9]{16,64}", operation):
        raise ValueError("Invalid OTA operation ID")
    expected_manifest = (resolved_state / "updates" / "operations" / operation / "release.json").resolve()
    if manifest.resolve() != expected_manifest or not expected_manifest.is_file():
        raise ValueError("Manifest path must match the staged operation release.json")
    if not (1 <= port <= 65535):
        raise ValueError("Invalid Studio port")


def cmd_check() -> int:
    keys_path = None
    for c in KEYS_CANDIDATES:
        if c.is_file():
            keys_path = str(c)
            break
    print(
        json.dumps(
            {
                "available": bool(keys_path and shutil.which("dpkg") and shutil.which("systemd-run")),
                "protocol": PROTOCOL_VERSION,
                "keys_path": keys_path,
            }
        )
    )
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    state = Path(args.state)
    manifest = Path(args.manifest)
    validate_args_security(state, manifest, args.operation, args.port)
    # Pre-verify signature synchronously before accepting the start request.
    keys_path = load_pinned_keys_path()
    verified = verify_manifest_signature(manifest, keys_path)
    if verified.get("package_format") != "deb":
        raise ValueError("Signed release is not a Debian (.deb) OTA package")
    current = installed_manifest()
    if verified["sequence"] <= int(current.get("sequence") or 0):
        raise ValueError("Release is already installed or older than current version")

    unit_name = f"onecat-studio-ota-{args.operation[:12]}"
    cmd = [
        "systemd-run",
        "--no-block",
        "--collect",
        "--unit",
        unit_name,
        "--description",
        f"1Cat Studio OTA {verified['version']}",
        "--property=KillMode=control-group",
        sys.executable,
        os.path.realpath(__file__),
        "run",
        "--manifest",
        str(manifest.resolve()),
        "--state",
        str(state.resolve()),
        "--operation",
        args.operation,
        "--port",
        str(args.port),
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=15)
    print(json.dumps({"started": True, "unit": unit_name, "version": verified["version"]}))
    return 0


def stage_bundled_runtime(
    manifest: dict,
    state: Path,
    op: str,
    set_status,
) -> dict | None:
    """Optionally download, verify, and unpack a signed 1Cat-vLLM runtime alongside Studio OTA."""
    rt = manifest.get("runtime")
    if not isinstance(rt, dict) or not rt.get("url") or not rt.get("sha256"):
        return None
    rt_ver = re.sub(r"[^A-Za-z0-9._+-]+", "-", str(rt.get("version") or "latest")).strip("-") or "latest"
    rt_root = state / "runtimes" / f"onecat-vllm-{rt_ver}"
    if rt_root.is_dir() and any(rt_root.iterdir()):
        return {"version": rt["version"], "path": str(rt_root), "skipped": True}

    rt_archive = state / "updates" / f"onecat-runtime-{rt_ver}-{op[:8]}.tar.gz"
    rt_manifest = {
        "url": rt["url"],
        "mirrors": rt.get("mirrors") or [],
        "size": int(rt["size"]),
        "sha256": rt["sha256"],
    }

    def on_rt_progress(done: int, total: int, bps: float, eta: int | None, source_host: str) -> None:
        pct = round((done / total) * 100.0, 1) if total > 0 else 0.0
        set_status(
            "downloading_runtime",
            ok=None,
            detail=f"正在下载推理引擎 {rt.get('name') or rt_ver}",
            downloaded_bytes=done,
            total_bytes=total,
            bytes_per_second=round(bps, 1),
            eta_seconds=eta,
            percent=pct,
            source_host=source_host,
        )

    source_host = download_with_mirrors(rt_manifest, rt_archive, on_rt_progress)
    set_status("verifying", ok=None, detail=f"正在校验推理引擎 {rt_ver}", source_host=source_host, percent=100.0)
    if rt_archive.stat().st_size != int(rt["size"]) or sha256_file(rt_archive) != rt["sha256"]:
        rt_archive.unlink(missing_ok=True)
        raise ValueError("Bundled 1Cat-vLLM runtime checksum mismatch")

    set_status("installing_runtime", ok=None, detail=f"正在部署推理引擎 {rt_ver}", source_host=source_host, percent=100.0)
    staging = state / "runtimes" / f".staging-{rt_ver}-{op[:8]}"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(rt_archive, mode="r:*") as tf:
            for member in tf.getmembers():
                dest = (staging / member.name).resolve()
                if not dest.is_relative_to(staging.resolve()):
                    raise ValueError("Unsafe path in bundled runtime archive")
            tf.extractall(staging)
        if rt_root.exists():
            shutil.rmtree(rt_root, ignore_errors=True)
        staging.rename(rt_root)
        for root_dir, dirs, files_list in os.walk(rt_root):
            _chown_service(Path(root_dir))
            for fn in files_list:
                _chown_service(Path(root_dir) / fn)
        marker = state / "updates" / "pending-runtime.json"
        atomic_json(
            marker,
            {
                "name": rt.get("name") or f"1Cat-vLLM {rt_ver}",
                "version": str(rt["version"]),
                "path": str(rt_root),
                "installed_at": time.time(),
            },
            mode=0o644,
        )
        _chown_service(marker)
    finally:
        rt_archive.unlink(missing_ok=True)
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    return {"version": str(rt["version"]), "path": str(rt_root), "skipped": False}


def cmd_run(args: argparse.Namespace) -> int:
    state = Path(args.state).resolve()
    manifest_path = Path(args.manifest).resolve()
    op = args.operation
    port = args.port
    validate_args_security(state, manifest_path, op, port)

    current = installed_manifest()
    prev_version = str(current.get("version") or "unknown")
    started_at = time.time()
    work_dir = state / "updates" / "operations" / op
    work_dir.mkdir(parents=True, exist_ok=True)
    deb_target = state / "updates" / f"onecat-studio-{op[:12]}.deb"
    last_good_deb = state / "updates" / "last-good.deb"
    opt_backup = work_dir / "opt-backup"
    db_backup = work_dir / "db-backup"

    def set_status(stage: str, ok: bool | None = None, detail: str = "", **extra) -> None:
        write_status(
            state,
            stage=stage,
            version=version,
            previous_version=prev_version,
            operation=op,
            ok=ok,
            detail=detail,
            started_at=started_at,
            **extra,
        )

    version = "unknown"
    try:
        keys_path = load_pinned_keys_path()
        manifest = verify_manifest_signature(manifest_path, keys_path)
        version = str(manifest["version"])
        if manifest.get("package_format") != "deb":
            raise ValueError("Signed manifest is not a .deb release")
        if int(manifest["sequence"]) <= int(current.get("sequence") or 0):
            raise ValueError("Target release sequence is not newer than current installation")

        # 1. Download .deb (resumable + automatic HK -> DE mirror failover)
        def on_progress(done: int, total: int, bps: float, eta: int | None, source_host: str) -> None:
            pct = round((done / total) * 100.0, 1) if total > 0 else 0.0
            set_status(
                "downloading",
                ok=None,
                downloaded_bytes=done,
                total_bytes=total,
                bytes_per_second=round(bps, 1),
                eta_seconds=eta,
                percent=pct,
                source_host=source_host,
            )

        source_host = download_with_mirrors(manifest, deb_target, on_progress)

        # 2. Verify size, SHA256, and Debian package identity
        set_status(
            "verifying",
            ok=None,
            downloaded_bytes=int(manifest["size"]),
            total_bytes=int(manifest["size"]),
            percent=100.0,
            source_host=source_host,
        )
        if deb_target.stat().st_size != int(manifest["size"]):
            deb_target.unlink(missing_ok=True)
            raise ValueError("Downloaded .deb size mismatch")
        actual_sha = sha256_file(deb_target)
        if actual_sha != manifest["sha256"]:
            deb_target.unlink(missing_ok=True)
            raise ValueError("Downloaded .deb SHA256 checksum mismatch")
        pkg_name = subprocess.run(
            ["dpkg-deb", "-f", str(deb_target), "Package"],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        ).stdout.strip()
        if pkg_name != "onecat-studio":
            deb_target.unlink(missing_ok=True)
            raise ValueError(f"Unexpected Debian package name: {pkg_name}")

        # 3. Backup databases & rollback snapshot
        set_status("backing_up", ok=None, source_host=source_host, percent=100.0)
        backup_databases(state, db_backup)
        if not last_good_deb.is_file() and OPT_ROOT.is_dir():
            if opt_backup.exists():
                shutil.rmtree(opt_backup)
            subprocess.run(["cp", "-a", str(OPT_ROOT), str(opt_backup)], check=True, timeout=120)

        # 3b. Unified runtime OTA (if signed manifest bundles a newer 1Cat-vLLM runtime)
        rt_result = stage_bundled_runtime(manifest, state, op, set_status)

        # 4. Install .deb (postinst restarts onecat-studio.service while preserving vLLM PIDs)
        set_status("installing", ok=None, source_host=source_host, percent=100.0)
        env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
        install_proc = subprocess.run(
            ["dpkg", "--force-confdef", "--force-confold", "-i", str(deb_target)],
            env=env,
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
        )
        if install_proc.returncode != 0:
            raise RuntimeError(
                "dpkg install failed: " + (install_proc.stderr or install_proc.stdout)[-400:]
            )

        # 5. Verify new Studio comes up healthy
        set_status("restarting", ok=None, source_host=source_host, percent=100.0)
        if wait_for_health(port, expected_version=version, timeout=55.0):
            shutil.copy2(deb_target, last_good_deb)
            deb_target.unlink(missing_ok=True)
            if opt_backup.exists():
                shutil.rmtree(opt_backup, ignore_errors=True)
            set_status(
                "installed",
                ok=True,
                detail="升级完成，推理服务保持在线",
                source_host=source_host,
                finished_at=time.time(),
                percent=100.0,
            )
            return 0

        # 6. Automatic rollback on health failure
        set_status("rolling_back", ok=None, detail="新版本健康检查超时，正在自动回滚至上一版本")
        rollback_detail = "新版本未通过健康检查，已自动回滚至 " + prev_version
        if last_good_deb.is_file():
            subprocess.run(
                ["dpkg", "--force-confdef", "--force-confold", "-i", str(last_good_deb)],
                env=env,
                capture_output=True,
                timeout=240,
                check=False,
            )
        elif opt_backup.is_dir():
            if OPT_ROOT.exists():
                shutil.rmtree(OPT_ROOT, ignore_errors=True)
            shutil.move(str(opt_backup), str(OPT_ROOT))
            subprocess.run(["systemctl", "restart", SERVICE_NAME], check=False, timeout=30)
        restore_databases(db_backup, state)
        subprocess.run(["systemctl", "restart", SERVICE_NAME], check=False, timeout=30)
        wait_for_health(port, expected_version=None, timeout=30.0)
        deb_target.unlink(missing_ok=True)
        set_status("rolled_back", ok=False, detail=rollback_detail, finished_at=time.time())
        return 1

    except Exception as exc:
        if opt_backup.exists():
            shutil.rmtree(opt_backup, ignore_errors=True)
        set_status("failed", ok=False, detail=str(exc)[:400], finished_at=time.time())
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="1Cat Studio signed .deb OTA updater")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    for name in ("start", "run"):
        p = sub.add_parser(name)
        p.add_argument("--manifest", required=True)
        p.add_argument("--state", required=True)
        p.add_argument("--operation", required=True)
        p.add_argument("--port", type=int, default=8888)
    args = parser.parse_args()
    if args.command == "check":
        return cmd_check()
    if args.command == "start":
        return cmd_start(args)
    return cmd_run(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
