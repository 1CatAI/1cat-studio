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
import zipfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

PROTOCOL_VERSION = 2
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


def atomic_json(path: Path, value: dict, *, owner_service: bool = False, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp_name, mode)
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
    if host == "155.103.158.49":
        return "香港直连节点"
    if host == "156.226.174.161":
        return "德国高速节点"
    if host == "studio.1catai.com":
        return "官方节点"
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


def _norm_version(raw: str | None) -> str:
    text = str(raw or "").strip().lstrip("vV")
    return text.split("+", 1)[0].strip()


def _version_key(raw: str | None) -> tuple[int, ...]:
    nums = [int(part) for part in re.findall(r"\d+", _norm_version(raw))]
    return tuple(nums) if nums else (0,)


def _chown_tree(root: Path) -> None:
    ids = _service_uid_gid()
    if not ids or os.geteuid() != 0:
        return
    uid, gid = ids
    for cur_dir, dirs, files_list in os.walk(root):
        try:
            os.lchown(cur_dir, uid, gid)
        except OSError:
            pass
        for name in dirs + files_list:
            try:
                os.lchown(os.path.join(cur_dir, name), uid, gid)
            except OSError:
                pass


def _query_installed_runtimes(state: Path) -> list[dict]:
    db_path = state / "onecat.db"
    if not db_path.is_file():
        return []
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5) as conn:
            rows = conn.execute("SELECT data FROM records WHERE bucket='runtimes'").fetchall()
        items = []
        for (raw,) in rows:
            rec = json.loads(raw)
            exe = Path(str(rec.get("binary_path") or rec.get("python_path") or ""))
            if rec.get("validated") and exe.is_file():
                items.append(rec)
        return items
    except Exception:
        return []


def _runtime_record_version(rec: dict) -> str:
    caps = rec.get("capabilities") or {}
    return str(
        (rec.get("release") or {}).get("version")
        or caps.get("distribution_version")
        or caps.get("vllm_version")
        or ""
    )


def _find_matching_installed_runtime(state: Path, target_version: str) -> dict | None:
    target_norm = _norm_version(target_version)
    if not target_norm:
        return None
    for rec in _query_installed_runtimes(state):
        if _norm_version(_runtime_record_version(rec)) == target_norm:
            return rec
    return None


def _find_cloneable_runtime(
    state: Path,
    *,
    python_mm: str,
    cuda: str,
    torch_ver: str,
) -> dict | None:
    runtimes_dir = (state / "runtimes").resolve()
    candidates: list[tuple[tuple[int, ...], dict]] = []
    for rec in _query_installed_runtimes(state):
        install_dir = Path(str(rec.get("install_directory") or "")).resolve() if rec.get("install_directory") else None
        if not install_dir or not install_dir.is_dir():
            continue
        if not install_dir.is_relative_to(runtimes_dir):
            continue
        if not (install_dir / "env" / "pyvenv.cfg").is_file() or not (install_dir / "python").is_dir():
            continue
        caps = rec.get("capabilities") or {}
        py_ver = str(caps.get("python_version") or "")
        cuda_ver = str(caps.get("cuda_version") or "")
        inst_torch = str(caps.get("torch_version") or "")
        if python_mm and not py_ver.startswith(python_mm + "."):
            continue
        if cuda and cuda_ver and cuda_ver != cuda:
            continue
        if torch_ver and inst_torch and _norm_version(inst_torch) != _norm_version(torch_ver):
            continue
        candidates.append((_version_key(_runtime_record_version(rec)), rec))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _relocate_venv(folder: Path, old_prefix: str, new_prefix: str) -> None:
    cfg = folder / "env" / "pyvenv.cfg"
    if cfg.is_file() and old_prefix:
        cfg.write_text(cfg.read_text(encoding="utf-8", errors="ignore").replace(old_prefix, new_prefix), encoding="utf-8")
    py_link = folder / "env" / "bin" / "python"
    bundled_matches = sorted((folder / "python").glob("*/bin/python3.*")) if (folder / "python").is_dir() else []
    py_target = next(
        (p for p in bundled_matches if re.fullmatch(r"python3\.\d+", p.name) and p.is_file() and not p.is_symlink()),
        bundled_matches[0] if bundled_matches else None,
    )
    if py_target is not None:
        if py_link.is_symlink() or py_link.exists():
            py_link.unlink()
        py_link.symlink_to(os.path.relpath(py_target, py_link.parent))
    bin_dir = folder / "env" / "bin"
    if bin_dir.is_dir() and old_prefix:
        old_bytes = old_prefix.encode("utf-8")
        new_bytes = new_prefix.encode("utf-8")
        for script in bin_dir.iterdir():
            if script.is_file() and not script.is_symlink() and script.stat().st_size < 1024 * 1024:
                content = script.read_bytes()
                if content.startswith(b"#!") and old_bytes in content:
                    script.write_bytes(content.replace(old_bytes, new_bytes))


def _service_env(state: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": f"{OPT_ROOT}:{OPT_ROOT / 'env/bin'}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": str(state),
        "XDG_CACHE_HOME": str(state / ".cache"),
        "UV_CACHE_DIR": str(state / ".cache" / "uv"),
        "PYTHONNOUSERSITE": "1",
    }
    if extra:
        env.update(extra)
    return env


def _run_as_service_user(
    cmd: list[str],
    *,
    state: Path,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
    timeout: int = 1800,
) -> subprocess.CompletedProcess:
    ids = _service_uid_gid()
    kwargs: dict = {
        "cwd": str(cwd) if cwd else None,
        "env": _service_env(state, extra_env),
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "check": False,
    }
    if ids and os.geteuid() == 0:
        kwargs["user"] = ids[0]
        kwargs["group"] = ids[1]
    return subprocess.run(cmd, **kwargs)


def _smoke_test_runtime(python_path: Path, state: Path) -> str:
    proc = _run_as_service_user(
        [
            str(python_path),
            "-c",
            "import torch, vllm; print('RUNTIME_OK=' + getattr(vllm, '__version__', 'unknown'))",
        ],
        state=state,
        timeout=120,
    )
    marker = next(
        (line[len("RUNTIME_OK=") :] for line in proc.stdout.splitlines() if line.startswith("RUNTIME_OK=")),
        None,
    )
    if proc.returncode != 0 or marker is None:
        detail = (proc.stderr or proc.stdout).strip()[-400:]
        raise RuntimeError(f"1Cat-vLLM 自检失败 / Runtime smoke test failed: {detail}")
    return marker


def _read_installed_torch_pins(python_path: Path, state: Path) -> list[str]:
    script = (
        "import importlib.metadata as m, json; "
        "out = []; "
        "for n in ('torch', 'torchvision', 'torchaudio'):\n"
        "  try: out.append(f'{n}=={m.version(n)}')\n"
        "  except m.PackageNotFoundError: pass\n"
        "print('PINS=' + json.dumps(out))"
    )
    proc = _run_as_service_user([str(python_path), "-c", script], state=state, timeout=45)
    marker = next(
        (line[len("PINS=") :] for line in proc.stdout.splitlines() if line.startswith("PINS=")),
        None,
    )
    if proc.returncode == 0 and marker:
        try:
            return [str(x) for x in json.loads(marker) if str(x).strip()]
        except ValueError:
            pass
    return []


def _extract_wheel_torch_pins(wheel_paths: list[Path], cuda: str, fallback_torch: str) -> list[str]:
    suffix = "cu" + cuda.replace(".", "")
    pins: dict[str, str] = {}
    for whl in wheel_paths:
        try:
            with zipfile.ZipFile(whl) as zf:
                meta_names = [n for n in zf.namelist() if n.endswith(".dist-info/METADATA")]
                if not meta_names:
                    continue
                text = zf.read(meta_names[0]).decode("utf-8", errors="ignore")
            for line in text.splitlines():
                if not line.lower().startswith("requires-dist:"):
                    continue
                req = line.split(":", 1)[1].strip()
                m = re.match(r"^(torch(?:vision|audio)?)\s*==\s*([0-9][0-9A-Za-z._+]*)", req, re.IGNORECASE)
                if m:
                    pkg = m.group(1).lower()
                    ver = m.group(2).split("+", 1)[0]
                    pins[pkg] = f"{pkg}=={ver}+{suffix}"
        except Exception:
            continue
    if "torch" not in pins and fallback_torch:
        pins["torch"] = f"torch=={_norm_version(fallback_torch)}+{suffix}"
    return list(pins.values())


def _find_uv_binary() -> str:
    for candidate in (OPT_ROOT / "uv", OPT_ROOT / "env/bin/uv"):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    found = shutil.which("uv")
    if not found:
        raise RuntimeError("uv binary not found for runtime installation")
    return found


def _find_bundled_python(python_mm: str) -> Path:
    base = OPT_ROOT / "python"
    if base.is_dir():
        for hit in sorted(base.glob(f"*/bin/python{python_mm}")):
            if hit.is_file() and os.access(hit, os.X_OK):
                return hit
    raise RuntimeError(f"Bundled Python {python_mm} not found under {base}")


def _write_pending_runtime_marker(
    state: Path,
    *,
    rt: dict,
    rt_ver: str,
    rt_root: Path,
    package_format: str,
    assets_meta: list[dict] | None = None,
) -> None:
    marker = state / "updates" / "pending-runtime.json"
    payload = {
        "name": rt.get("name") or f"1Cat-vLLM {rt_ver}",
        "version": str(rt["version"]),
        "install_directory": str(rt_root),
        "path": str(rt_root),
        "package_format": package_format,
        "cuda": rt.get("cuda") or "12.8",
        "torch": rt.get("torch") or "",
        "python": rt.get("python") or "3.12",
        "notes": rt.get("notes") or "",
        "installed_at": time.time(),
    }
    if assets_meta:
        payload["release"] = {
            "id": f"1cat-vllm-{rt_ver}",
            "version": str(rt["version"]),
            "url": rt.get("url") or "",
            "sha256": rt.get("sha256") or "",
            "cuda": rt.get("cuda") or "12.8",
            "torch": rt.get("torch") or "",
            "python": rt.get("python") or "3.12",
            "assets": assets_meta,
        }
    atomic_json(marker, payload, owner_service=True, mode=0o644)


def _commit_staged_runtime(staging: Path, rt_root: Path) -> None:
    _chown_tree(staging)
    old_aside: Path | None = None
    if rt_root.exists():
        old_aside = rt_root.parent / f".replaced-{rt_root.name}-{int(time.time())}"
        rt_root.rename(old_aside)
    try:
        staging.rename(rt_root)
    except Exception:
        if old_aside and old_aside.exists() and not rt_root.exists():
            old_aside.rename(rt_root)
        raise
    if old_aside and old_aside.exists():
        shutil.rmtree(old_aside, ignore_errors=True)


def _stage_wheel_runtime(
    rt: dict,
    state: Path,
    op: str,
    rt_ver: str,
    rt_root: Path,
    set_status,
) -> dict:
    primary_name = str(rt.get("filename") or urlsplit(rt["url"]).path.rsplit("/", 1)[-1] or f"1cat_vllm-{rt_ver}.whl")
    assets = [
        {
            "name": primary_name,
            "url": rt["url"],
            "mirrors": rt.get("mirrors") or [],
            "sha256": rt["sha256"],
            "size": int(rt["size"]),
        }
    ]
    for comp in rt.get("companion_assets") or []:
        assets.append(
            {
                "name": str(comp["name"]),
                "url": comp["url"],
                "mirrors": comp.get("mirrors") or [],
                "sha256": comp["sha256"],
                "size": int(comp["size"]),
            }
        )

    wheel_dir = state / "updates" / "runtime-wheels" / rt_ver
    wheel_dir.mkdir(parents=True, exist_ok=True)
    total_all = sum(a["size"] for a in assets)
    done_before = 0
    downloaded_paths: list[Path] = []
    last_host = _host_label(assets[0]["url"])

    for idx, asset in enumerate(assets):
        target = wheel_dir / asset["name"]

        def on_rt_progress(done: int, _total: int, bps: float, eta: int | None, source_host: str) -> None:
            agg_done = done_before + done
            pct = round((agg_done / total_all) * 100.0, 1) if total_all > 0 else 0.0
            agg_eta = int((total_all - agg_done) / bps) if bps > 1 else eta
            set_status(
                "downloading_runtime",
                ok=None,
                detail=f"正在下载推理引擎 {rt.get('name') or rt_ver} ({idx + 1}/{len(assets)})",
                downloaded_bytes=agg_done,
                total_bytes=total_all,
                bytes_per_second=round(bps, 1),
                eta_seconds=agg_eta,
                percent=pct,
                source_host=source_host,
            )

        last_host = download_with_mirrors(asset, target, on_rt_progress)
        if target.stat().st_size != asset["size"] or sha256_file(target) != asset["sha256"]:
            target.unlink(missing_ok=True)
            raise ValueError(f"推理引擎校验失败 / Runtime wheel checksum mismatch: {asset['name']}")
        done_before += asset["size"]
        downloaded_paths.append(target)

    set_status("verifying", ok=None, detail=f"推理引擎 {rt_ver} 签名与校验通过", source_host=last_host, percent=100.0)
    _chown_tree(wheel_dir)

    uv_bin = _find_uv_binary()
    python_mm = str(rt.get("python") or "3.12").strip()
    cuda = str(rt.get("cuda") or "12.8").strip()
    torch_ver = str(rt.get("torch") or "").strip()
    staging = state / "runtimes" / f".staging-{rt_ver}-{op[:8]}"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.parent.mkdir(parents=True, exist_ok=True)
    _chown_service(staging.parent)

    pypi_mirrors = [
        "https://pypi.tuna.tsinghua.edu.cn/simple",
        "https://mirrors.aliyun.com/pypi/simple",
        "https://pypi.org/simple",
    ]
    cuda_tag = "cu" + cuda.replace(".", "")
    torch_mirrors = [
        f"https://mirrors.nju.edu.cn/pytorch/whl/{cuda_tag}",
        f"https://download.pytorch.org/whl/{cuda_tag}",
    ]

    try:
        clone_src = _find_cloneable_runtime(state, python_mm=python_mm, cuda=cuda, torch_ver=torch_ver)
        built_via_clone = False
        if clone_src is not None:
            src_dir = Path(str(clone_src["install_directory"])).resolve()
            set_status(
                "installing_runtime",
                ok=None,
                detail=f"正在快速克隆依赖并部署 {rt.get('name') or rt_ver}",
                source_host=last_host,
                percent=100.0,
            )
            cp_proc = subprocess.run(
                ["cp", "-a", "--reflink=auto", str(src_dir), str(staging)],
                capture_output=True,
                text=True,
                timeout=600,
                check=False,
            )
            if cp_proc.returncode != 0:
                if staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)
                subprocess.run(["cp", "-a", str(src_dir), str(staging)], check=True, timeout=600)
            (staging / "onecat-runtime.json").unlink(missing_ok=True)
            _relocate_venv(staging, str(src_dir), str(staging))
            _chown_tree(staging)
            staging_py = staging / "env" / "bin" / "python"
            pins = _read_installed_torch_pins(staging_py, state)
            if not pins:
                pins = _extract_wheel_torch_pins(downloaded_paths, cuda, torch_ver)
            constraints = staging / "torch-constraints.txt"
            constraints.write_text("\n".join(pins) + "\n", encoding="utf-8")
            _chown_service(constraints)

            # Remove previous 1cat-vllm / vllm files in staging so deleted modules never linger.
            _run_as_service_user(
                [uv_bin, "pip", "uninstall", "--python", str(staging_py), "1cat-vllm", "vllm"],
                state=state,
                cwd=staging,
                timeout=180,
            )

            # Try fully offline install first (seconds!), fall back to domestic PyPI mirrors if new deps were added.
            install_base = [
                uv_bin,
                "pip",
                "install",
                "--python",
                str(staging_py),
                "--constraint",
                str(constraints),
                "--overrides",
                str(constraints),
                *[str(p) for p in downloaded_paths],
            ]
            res = _run_as_service_user([*install_base, "--offline"], state=state, cwd=staging, timeout=600)
            if res.returncode != 0:
                last_err = res.stderr or res.stdout
                for mirror in pypi_mirrors:
                    res = _run_as_service_user(
                        [*install_base, "--index-url", mirror],
                        state=state,
                        cwd=staging,
                        timeout=1200,
                    )
                    if res.returncode == 0:
                        break
                    last_err = res.stderr or res.stdout
                if res.returncode != 0:
                    raise RuntimeError("uv pip install failed: " + (last_err or "")[-400:])
            built_via_clone = True

        if not built_via_clone:
            set_status(
                "installing_runtime",
                ok=None,
                detail=f"正在创建独立推理环境 {rt.get('name') or rt_ver}",
                source_host=last_host,
                percent=100.0,
            )
            staging.mkdir(parents=True, exist_ok=True)
            bundled_py = _find_bundled_python(python_mm).resolve()
            bundled_dist = bundled_py.parents[1]
            local_py_dist = staging / "python" / bundled_dist.name
            local_py_dist.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(
                bundled_dist,
                local_py_dist,
                symlinks=True,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            _chown_tree(staging)
            local_py = local_py_dist / "bin" / bundled_py.name
            venv_res = _run_as_service_user(
                [uv_bin, "venv", "--relocatable", "--allow-existing", "--python", str(local_py), str(staging / "env")],
                state=state,
                cwd=staging,
                timeout=300,
            )
            if venv_res.returncode != 0:
                raise RuntimeError("uv venv failed: " + (venv_res.stderr or venv_res.stdout)[-300:])
            staging_py = staging / "env" / "bin" / "python"
            pins = _extract_wheel_torch_pins(downloaded_paths, cuda, torch_ver or "2.10.0")
            constraints = staging / "torch-constraints.txt"
            constraints.write_text("\n".join(pins) + "\n", encoding="utf-8")
            _chown_service(constraints)

            torch_ok = False
            last_err = ""
            for t_mirror in torch_mirrors:
                res = _run_as_service_user(
                    [uv_bin, "pip", "install", "--python", str(staging_py), *pins, "--index-url", t_mirror],
                    state=state,
                    cwd=staging,
                    timeout=1800,
                )
                if res.returncode == 0:
                    torch_ok = True
                    break
                last_err = res.stderr or res.stdout
            if not torch_ok:
                raise RuntimeError("PyTorch install failed: " + last_err[-400:])

            deps_ok = False
            for p_mirror in pypi_mirrors:
                res = _run_as_service_user(
                    [
                        uv_bin,
                        "pip",
                        "install",
                        "--python",
                        str(staging_py),
                        "--constraint",
                        str(constraints),
                        "--overrides",
                        str(constraints),
                        *[str(p) for p in downloaded_paths],
                        "--index-url",
                        p_mirror,
                    ],
                    state=state,
                    cwd=staging,
                    timeout=1800,
                )
                if res.returncode == 0:
                    deps_ok = True
                    break
                last_err = res.stderr or res.stdout
            if not deps_ok:
                raise RuntimeError("1Cat-vLLM wheel install failed: " + last_err[-400:])

        set_status(
            "installing_runtime",
            ok=None,
            detail=f"正在验证推理引擎 {rt.get('name') or rt_ver}",
            source_host=last_host,
            percent=100.0,
        )
        _smoke_test_runtime(staging / "env" / "bin" / "python", state)
        _relocate_venv(staging, str(staging), str(rt_root))
        _commit_staged_runtime(staging, rt_root)
        _write_pending_runtime_marker(
            state,
            rt=rt,
            rt_ver=rt_ver,
            rt_root=rt_root,
            package_format="wheel",
            assets_meta=[{"name": a["name"], "url": a["url"], "sha256": a["sha256"], "bytes": a["size"]} for a in assets],
        )
        shutil.rmtree(wheel_dir, ignore_errors=True)
        return {
            "version": str(rt["version"]),
            "name": rt.get("name") or f"1Cat-vLLM {rt_ver}",
            "path": str(rt_root),
            "package_format": "wheel",
            "cloned": built_via_clone,
            "skipped": False,
        }
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def _stage_archive_runtime(
    rt: dict,
    state: Path,
    op: str,
    rt_ver: str,
    rt_root: Path,
    set_status,
) -> dict:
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

    set_status("installing_runtime", ok=None, detail=f"正在解压部署推理引擎 {rt_ver}", source_host=source_host, percent=100.0)
    staging = state / "runtimes" / f".staging-{rt_ver}-{op[:8]}"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(rt_archive, mode="r:*") as tf:
            staging_resolved = staging.resolve()
            for member in tf.getmembers():
                dest = (staging / member.name).resolve()
                if not dest.is_relative_to(staging_resolved):
                    raise ValueError("Unsafe path in bundled runtime archive")
                if member.isdev() or member.isfifo():
                    raise ValueError("Special file in bundled runtime archive")
                if member.issym() or member.islnk():
                    link_target = (dest.parent / member.linkname).resolve() if not os.path.isabs(member.linkname) else Path(member.linkname).resolve()
                    if not link_target.is_relative_to(staging_resolved):
                        raise ValueError("Unsafe symlink in bundled runtime archive")
            if hasattr(tarfile, "data_filter"):
                tf.extractall(staging, filter="data")
            else:
                tf.extractall(staging)
        rt_meta_file = staging / "onecat-runtime.json"
        if rt_meta_file.is_file():
            rt_meta = json.loads(rt_meta_file.read_text(encoding="utf-8"))
            orig_prefix = str(rt_meta.get("original_prefix") or "")
            if orig_prefix:
                _relocate_venv(staging, orig_prefix, str(staging))
        _chown_tree(staging)
        staging_py = staging / "env" / "bin" / "python"
        if staging_py.exists():
            _smoke_test_runtime(staging_py, state)
        _relocate_venv(staging, str(staging), str(rt_root))
        if rt_meta_file.is_file():
            rt_meta = json.loads(rt_meta_file.read_text(encoding="utf-8"))
            rt_meta["original_prefix"] = str(rt_root)
            atomic_json(rt_meta_file, rt_meta, owner_service=True, mode=0o644)
        _commit_staged_runtime(staging, rt_root)
        _write_pending_runtime_marker(
            state,
            rt=rt,
            rt_ver=rt_ver,
            rt_root=rt_root,
            package_format="runtime-tar.gz",
        )
    finally:
        rt_archive.unlink(missing_ok=True)
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    return {
        "version": str(rt["version"]),
        "name": rt.get("name") or f"1Cat-vLLM {rt_ver}",
        "path": str(rt_root),
        "package_format": "runtime-tar.gz",
        "skipped": False,
    }


def _find_native_v2_binary(root: Path) -> Path | None:
    for rel in ("bin/onecat", "onecat"):
        candidate = root / rel
        if candidate.is_file():
            return candidate
    for match in sorted(root.glob("*/bin/onecat")):
        if match.is_file():
            return match
    for match in sorted(root.glob("*/onecat")):
        if match.is_file():
            return match
    return None


def _smoke_test_native_v2_runtime(binary: Path, state: Path) -> str:
    root = binary.parent.parent if binary.parent.name == "bin" else binary.parent
    lib_dirs = [str(p) for p in (root / "lib", root / "lib64", binary.parent) if p.is_dir()]
    extra_env = {"LD_LIBRARY_PATH": ":".join(lib_dirs)} if lib_dirs else None
    proc = _run_as_service_user(
        [str(binary), "--version"],
        state=state,
        extra_env=extra_env,
        timeout=30,
    )
    out = (proc.stdout or "").strip()
    if proc.returncode != 0 or not re.match(r"onecat\s+2\.\S+", out):
        detail = (proc.stderr or proc.stdout).strip()[-400:]
        raise RuntimeError(f"1CatRT V2 自检失败 / Native V2 runtime smoke test failed: {detail}")
    return out


def _stage_native_v2_archive_runtime(
    rt: dict,
    state: Path,
    op: str,
    rt_ver: str,
    rt_root: Path,
    set_status,
) -> dict:
    rt_archive = state / "updates" / f"1catrt-{rt_ver}-{op[:8]}.tar.gz"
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
            detail=f"正在下载 1CatRT 原生推理引擎 {rt.get('name') or rt_ver}",
            downloaded_bytes=done,
            total_bytes=total,
            bytes_per_second=round(bps, 1),
            eta_seconds=eta,
            percent=pct,
            source_host=source_host,
        )

    source_host = download_with_mirrors(rt_manifest, rt_archive, on_rt_progress)
    set_status("verifying", ok=None, detail=f"正在校验 1CatRT {rt_ver}", source_host=source_host, percent=100.0)
    if rt_archive.stat().st_size != int(rt["size"]) or sha256_file(rt_archive) != rt["sha256"]:
        rt_archive.unlink(missing_ok=True)
        raise ValueError("Bundled 1CatRT native V2 runtime checksum mismatch")

    set_status("installing_runtime", ok=None, detail=f"正在解压部署 1CatRT {rt_ver}", source_host=source_host, percent=100.0)
    staging = state / "runtimes" / f".staging-v2-{rt_ver}-{op[:8]}"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(rt_archive, mode="r:*") as tf:
            staging_resolved = staging.resolve()
            for member in tf.getmembers():
                dest = (staging / member.name).resolve()
                if not dest.is_relative_to(staging_resolved):
                    raise ValueError("Unsafe path in bundled 1CatRT archive")
                if member.isdev() or member.isfifo():
                    raise ValueError("Special file in bundled 1CatRT archive")
                if member.issym() or member.islnk():
                    link_target = (dest.parent / member.linkname).resolve() if not os.path.isabs(member.linkname) else Path(member.linkname).resolve()
                    if not link_target.is_relative_to(staging_resolved):
                        raise ValueError("Unsafe symlink in bundled 1CatRT archive")
            if hasattr(tarfile, "data_filter"):
                tf.extractall(staging, filter="data")
            else:
                tf.extractall(staging)
        # Flatten single top-level directory wrapper from `1catrt-2.0.0-...tar.gz`
        entries = [p for p in staging.iterdir() if not p.name.startswith(".")]
        if len(entries) == 1 and entries[0].is_dir():
            inner = entries[0]
            for child in list(inner.iterdir()):
                child.rename(staging / child.name)
            inner.rmdir()
        binary = _find_native_v2_binary(staging)
        if binary is None:
            raise RuntimeError("1CatRT archive does not contain a `onecat` executable")
        os.chmod(binary, 0o755)
        _chown_tree(staging)
        _smoke_test_native_v2_runtime(binary, state)
        rel_bin = binary.relative_to(staging)
        _commit_staged_runtime(staging, rt_root)
        _write_pending_runtime_marker(
            state,
            rt={**rt, "name": rt.get("name") or f"1CatRT {rt_ver}", "python": None, "torch": None},
            rt_ver=rt_ver,
            rt_root=rt_root,
            package_format="native-v2-tar.gz",
        )
        # Enrich pending-runtime.json with exact binary_path and runtime_kind for startup registration.
        marker = state / "updates" / "pending-runtime.json"
        meta = json.loads(marker.read_text(encoding="utf-8"))
        meta["runtime_kind"] = "native_v2"
        meta["binary_path"] = str(rt_root / rel_bin)
        atomic_json(marker, meta, owner_service=True, mode=0o644)
    finally:
        rt_archive.unlink(missing_ok=True)
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    return {
        "version": str(rt["version"]),
        "name": rt.get("name") or f"1CatRT {rt_ver}",
        "path": str(rt_root),
        "package_format": "native-v2-tar.gz",
        "skipped": False,
    }


def stage_bundled_runtime(
    manifest: dict,
    state: Path,
    op: str,
    set_status,
) -> dict | None:
    """Download, verify, and deploy a signed 1Cat-vLLM / 1CatRT runtime alongside Studio OTA."""
    rt = manifest.get("runtime_wheel") or manifest.get("runtime")
    if not isinstance(rt, dict) or not rt.get("url") or not rt.get("sha256"):
        return None
    rt_ver = re.sub(r"[^A-Za-z0-9._+-]+", "-", str(rt.get("version") or "latest")).strip("-") or "latest"

    # Skip if an identical validated runtime version is already installed and healthy.
    existing = _find_matching_installed_runtime(state, str(rt["version"]))
    if existing is not None:
        return {
            "version": str(rt["version"]),
            "name": rt.get("name") or existing.get("name") or f"1Cat-vLLM {rt_ver}",
            "path": str(existing.get("install_directory") or existing.get("binary_path") or existing.get("python_path") or ""),
            "skipped": True,
        }

    pkg_fmt = str(rt.get("package_format") or "runtime-tar.gz")
    if pkg_fmt == "native-v2-tar.gz":
        rt_root = state / "runtimes" / f"onecat-v2-{rt_ver}"
        existing_bin = _find_native_v2_binary(rt_root) if rt_root.is_dir() else None
        if existing_bin is not None:
            try:
                _smoke_test_native_v2_runtime(existing_bin, state)
                _write_pending_runtime_marker(
                    state,
                    rt={**rt, "name": rt.get("name") or f"1CatRT {rt_ver}", "python": None, "torch": None},
                    rt_ver=rt_ver,
                    rt_root=rt_root,
                    package_format="native-v2-tar.gz",
                )
                marker = state / "updates" / "pending-runtime.json"
                meta = json.loads(marker.read_text(encoding="utf-8"))
                meta["runtime_kind"] = "native_v2"
                meta["binary_path"] = str(existing_bin)
                atomic_json(marker, meta, owner_service=True, mode=0o644)
                return {
                    "version": str(rt["version"]),
                    "name": rt.get("name") or f"1CatRT {rt_ver}",
                    "path": str(rt_root),
                    "package_format": "native-v2-tar.gz",
                    "skipped": False,
                }
            except Exception:
                pass
        return _stage_native_v2_archive_runtime(rt, state, op, rt_ver, rt_root, set_status)

    rt_root = state / "runtimes" / f"onecat-vllm-{rt_ver}"
    existing_py = rt_root / "env" / "bin" / "python"
    if existing_py.exists():
        try:
            _smoke_test_runtime(existing_py, state)
            _write_pending_runtime_marker(
                state,
                rt=rt,
                rt_ver=rt_ver,
                rt_root=rt_root,
                package_format=pkg_fmt,
            )
            return {
                "version": str(rt["version"]),
                "name": rt.get("name") or f"1Cat-vLLM {rt_ver}",
                "path": str(rt_root),
                "skipped": False,
            }
        except Exception:
            pass

    if pkg_fmt == "wheel":
        return _stage_wheel_runtime(rt, state, op, rt_ver, rt_root, set_status)
    return _stage_archive_runtime(rt, state, op, rt_ver, rt_root, set_status)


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
            rt_upgraded = rt_result if (rt_result and not rt_result.get("skipped")) else None
            done_detail = (
                f"Studio 与 {rt_upgraded['name']} 已同步升级，运行中模型保持在线"
                if rt_upgraded
                else "升级完成，推理服务保持在线"
            )
            set_status(
                "installed",
                ok=True,
                detail=done_detail,
                source_host=source_host,
                runtime_upgraded=rt_upgraded,
                finished_at=time.time(),
                percent=100.0,
            )
            return 0

        # 6. Automatic rollback on health failure
        if rt_result and not rt_result.get("skipped"):
            (state / "updates" / "pending-runtime.json").unlink(missing_ok=True)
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
