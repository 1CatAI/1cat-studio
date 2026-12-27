# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
from __future__ import annotations

import contextlib
import email
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import zipfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

import requests
from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.tags import platform_tags
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

from . import db, native_rt
from .config import state_root
from .jobs import Job
from .runtime_environment import find_native_v2_backend_libs, runtime_environment

RELEASE = {
    "id": "1cat-vllm-1.3.0",
    "version": "1.3.0",
    "python": "3.12",
    "url": "https://github.com/1CatAI/1Cat-vLLM/releases/download/v1.3.0/1cat_vllm-1.3.0-cp312-cp312-linux_x86_64.whl",
    "sha256": "2bdb14a9c44f83ee6a766d88ed0d85b11390d6f5d65747e8dbe80a8e2d5d63e0",
    "platform": "linux_x86_64",
    "compute_capabilities": [[7, 0]],
    "torch": "2.10.0",
    "cuda": "12.8",
    "capabilities": {"prompt_token_details": True},
}

RELEASES = [
    {
        **RELEASE,
        "id": "1cat-vllm-1.5.5",
        "version": "1.5.5",
        "url": "https://github.com/1CatAI/1Cat-vLLM/releases/download/v1.5.5/1cat_vllm-1.5.5+cu128-cp312-cp312-linux_x86_64.whl",
        "sha256": "b86bb78787c08dcd686bf69d75898732cff698fd46a8eb48b36700eca4f4ffe1",
        "bytes": 202345401,
        "evidence": "https://github.com/1CatAI/1Cat-vLLM/releases/tag/v1.5.5",
    },
    {
        **RELEASE,
        "id": "1cat-vllm-1.5.1",
        "version": "1.5.1",
        "url": "https://github.com/1CatAI/1Cat-vLLM/releases/download/v1.5.1/1cat_vllm-1.5.1-cp312-cp312-linux_x86_64.whl",
        # Final release/1.5.1 artifact; merge after the Release is published.
        "sha256": "757f2200ba6bd20f7e3e5c8fc68c7e05461df6d284baf676ac0c16ce19434959",
        "evidence": "https://github.com/1CatAI/1Cat-vLLM/releases/tag/v1.5.1",
    },
    {
        **RELEASE,
        "id": "1cat-vllm-1.5.0",
        "version": "1.5.0",
        "url": "https://github.com/1CatAI/1Cat-vLLM/releases/download/v1.5.0/1cat_vllm-1.5.0-cp312-cp312-linux_x86_64.whl",
        "sha256": "2a4d6bee4e19d315b142f2c563059f3064ddeeca563a6bdc828c33e1073c825b",
        "evidence": "https://github.com/1CatAI/1Cat-vLLM/releases/tag/v1.5.0",
    },
    RELEASE,
]

PR417_CONFIG_SHA256 = "4f606bf0edb27fec22cd993cf5c46c3824d90950ea6c62b296ed3db7ab08c16c"
PR417_PYTHON_TREE_SHA256 = "578b596c6bfbab9d9d5701037d68c2cbc379417ba78657c40f079b270696a635"

INSPECT = r"""
import hashlib, importlib.metadata, json, pathlib, sys
import torch, vllm
root=pathlib.Path(vllm.__file__).resolve().parent
if list(root.glob('_C*.so')):
 import vllm._C
fingerprints={}
for name in ['config/vllm.py','model_executor/layers/quantization/compressed_tensors/schemes/compressed_tensors_w4a4_nvfp4.py']:
 p=root/name
 if p.is_file(): fingerprints[name]=hashlib.sha256(p.read_bytes()).hexdigest()
tree=hashlib.sha256()
for p in sorted(root.rglob('*.py')):
 tree.update(str(p.relative_to(root)).encode());tree.update(p.read_bytes())
fingerprints['python_tree_sha256']=tree.hexdigest()
native={str(p.relative_to(root)):[p.stat().st_size,p.stat().st_mtime_ns] for p in root.rglob('*.so')}
distributions={}
for name in ['1cat-vllm','vllm']:
 try: distributions[name]=importlib.metadata.version(name)
 except importlib.metadata.PackageNotFoundError: pass
sm70_profiles={}
studio_bridge={}
if (root/'sm70_profiles/profile.py').is_file():
 try:
  from vllm.sm70_profiles import PROFILE_NAME, load_profile
  sm70_profiles[PROFILE_NAME]=load_profile()
 except (ImportError, AttributeError, OSError, ValueError):
  pass
if (root/'sm70_profiles/__init__.py').is_file():
 try:
  from vllm.sm70_profiles import studio_capabilities as sm70_studio_capabilities
  studio_bridge=sm70_studio_capabilities()
 except (ImportError, AttributeError, OSError, ValueError):
  pass
creative_fastpath={}
if (root/'video/fastpath.py').is_file():
 from vllm.video.fastpath import studio_capabilities
 creative_fastpath=studio_capabilities()
print('ONECAT_RUNTIME='+json.dumps({'python_version':sys.version.split()[0],
 'prompt_token_details':(root/'entrypoints/openai/cli_args.py').is_file() and 'enable_prompt_tokens_details' in (root/'entrypoints/openai/cli_args.py').read_text(),
 'ple_offload':(root/'config/offload.py').is_file() and 'ple_offload' in (root/'config/offload.py').read_text(),
 'python_base':sys.base_prefix,'vllm_version':getattr(vllm,'__version__','unknown'),
 'distribution_version':distributions.get('1cat-vllm') or distributions.get('vllm'),
 'distributions':distributions,
 'torch_version':torch.__version__,'cuda_version':torch.version.cuda,
 'source_path':str(root),'source_fingerprints':fingerprints,'native_files':native,
 'h3_fastpath':creative_fastpath,'sm70_profiles':sm70_profiles,'studio_bridge':studio_bridge}))
"""


def run_command(job: Job, argv: list[str], env=None, cwd=None, timeout=3600):
    job.check_cancelled()
    process = subprocess.Popen(
        argv, env=env, cwd=cwd, stdout=None, stderr=subprocess.STDOUT, start_new_session=True
    )
    deadline = time.monotonic() + timeout
    try:
        while process.poll() is None:
            job.check_cancelled()
            if time.monotonic() > deadline:
                raise RuntimeError("Command exceeded its time limit")
            time.sleep(0.3)
        if process.returncode:
            raise RuntimeError(
                f"{Path(argv[0]).name} failed with exit code {process.returncode}; see task log"
            )
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        raise


def is_native_v2_runtime(record: dict | None) -> bool:
    return native_rt.is_native(record)


def is_native_v2_binary(path: Path) -> bool:
    """Detect a native Rust 1Cat-vLLM V2 `onecat` binary without importing Python."""
    if not path.is_file() or not os.access(path, os.X_OK):
        return False
    if path.name == "onecat":
        return True
    try:
        probe = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return probe.returncode == 0 and probe.stdout.strip().lower().startswith("onecat ")
    except (OSError, subprocess.TimeoutExpired):
        return False


NATIVE_V2_SEARCH_PATHS: tuple[str, ...] = (
    "/usr/local/bin/onecat",
    "/usr/bin/onecat",
    "/usr/local/lib/1catrt/bin/onecat",
    "/usr/lib/1catrt/bin/onecat",
    "/opt/1catrt/bin/onecat",
    "/opt/1cat/bin/onecat",
    "/opt/1cat-v2/bin/onecat",
    "/opt/onecat-v2/bin/onecat",
)


def _find_native_v2_lib_dir(binary: Path) -> str | None:
    """Locate lib1cat_sm*.so beside `onecat` or in sibling `../lib` (including symlink targets)."""
    resolved = binary.resolve()
    candidates = (
        resolved.parent,
        resolved.parent.parent / "lib",
        binary.parent,
        binary.parent.parent / "lib",
        binary.parent.parent / "lib" / "1catrt" / "lib",
    )
    for candidate in candidates:
        if find_native_v2_backend_libs(candidate):
            return str(candidate.resolve())
    return None


def _locate_extracted_v2_binary(folder: Path) -> tuple[Path, str | None] | None:
    """Find `onecat` executable and its `lib1cat_sm70.so` directory inside an extracted V2 archive."""
    direct_candidates = [
        folder / "bin" / "onecat",
        folder / "onecat",
    ]
    for child in sorted(folder.iterdir()):
        if child.is_dir():
            direct_candidates.append(child / "bin" / "onecat")
            direct_candidates.append(child / "onecat")
    for cand in direct_candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand, _find_native_v2_lib_dir(cand)
    for cand in sorted(folder.rglob("onecat")):
        if cand.is_file():
            try:
                cand.chmod(cand.stat().st_mode | 0o111)
            except OSError:
                pass
            if os.access(cand, os.X_OK):
                return cand, _find_native_v2_lib_dir(cand)
    return None


def _registered_runtime_paths() -> set[str]:
    paths: set[str] = set()
    for record in db.all_records("runtimes"):
        for field in ("binary_path", "python_path"):
            raw = record.get(field)
            if not raw:
                continue
            try:
                paths.add(str(Path(str(raw)).expanduser().resolve()))
            except OSError:
                paths.add(str(raw))
    return paths


def discover_native_v2_binaries(search_paths: list[str | Path] | None = None) -> list[dict]:
    """Scan well-known locations for unregistered native 1Cat-vLLM V2 `onecat` binaries."""
    candidates: list[Path] = []
    if search_paths is not None:
        candidates = [Path(p) for p in search_paths]
    else:
        env_bin = os.environ.get("ONECAT_V2_BINARY", "").strip()
        if env_bin:
            candidates.append(Path(env_bin))
        candidates.extend(Path(p) for p in NATIVE_V2_SEARCH_PATHS)
        candidates.append(Path.home() / ".local" / "bin" / "onecat")
        which_bin = shutil.which("onecat")
        if which_bin:
            candidates.append(Path(which_bin))

    registered = _registered_runtime_paths()
    seen: set[str] = set()
    discovered: list[dict] = []
    for candidate in candidates:
        try:
            resolved = candidate.expanduser().resolve()
        except OSError:
            continue
        key = str(resolved)
        if key in seen or key in registered:
            continue
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            continue
        lib_dir = _find_native_v2_lib_dir(resolved)
        probe_env = runtime_environment(
            {
                "kind": "native_v2",
                "binary_path": key,
                "python_path": key,
                **({"lib_dir": lib_dir} if lib_dir else {}),
                "environment": {},
            }
        )
        try:
            probe = subprocess.run(
                [key, "--version"],
                env=probe_env,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        out = probe.stdout.strip()
        if probe.returncode != 0 or not out.lower().startswith("onecat "):
            continue
        version = out.split()[-1] if out else "2.3.0"
        seen.add(key)
        discovered.append(
            {
                "kind": "native_v2",
                "binary_path": key,
                "version": version,
                "name": f"1CatRT {version}",
                "lib_dir": lib_dir,
            }
        )
    return discovered


def auto_register_native_v2(search_paths: list[str | Path] | None = None) -> list[dict]:
    """Discover and register any unregistered local native 1Cat-vLLM V2 binaries."""
    registered: list[dict] = []
    for item in discover_native_v2_binaries(search_paths=search_paths):
        payload = {
            "name": item["name"],
            "kind": "native_v2",
            "binary_path": item["binary_path"],
            "python_path": item["binary_path"],
            **({"lib_dir": item["lib_dir"]} if item.get("lib_dir") else {}),
            "source": "auto_discovered",
            "environment": {},
        }
        try:
            registered.append(inspect_runtime(payload))
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
    return registered


def _skip_auto_discover() -> bool:
    if os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules:
        return True
    return os.environ.get("ONECAT_DISABLE_V2_AUTODISCOVER", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def auto_register_native_v2_if_absent() -> list[dict]:
    """Lightweight startup auto-registration when no native_v2 runtime is registered yet."""
    if _skip_auto_discover():
        return []
    if any(is_native_v2_runtime(r) for r in db.all_records("runtimes")):
        return []
    return auto_register_native_v2()


def _inspect_native_v2_runtime(record: dict, binary: Path) -> dict:
    lib_dir = record.get("lib_dir")
    if not lib_dir:
        lib_dir = _find_native_v2_lib_dir(binary)
    probe_rec = {
        **record,
        "kind": "native_v2",
        "binary_path": str(binary),
        "python_path": str(binary),
        **({"lib_dir": lib_dir} if lib_dir else {}),
    }
    env = runtime_environment(probe_rec)
    cli_caps = native_rt.inspect_cli(binary, record.get("working_directory"), env)
    engine_version = str(cli_caps.get("engine_version") or cli_caps.get("distribution_version") or "2.0.0")

    doctor_info: dict = {}
    try:
        doc_res = subprocess.run(
            [str(binary), "doctor", "--json"],
            cwd=record.get("working_directory") or None,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if doc_res.returncode == 0 and doc_res.stdout.strip():
            parsed = json.loads(doc_res.stdout)
            if isinstance(parsed, dict):
                doctor_info = parsed
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass

    backend_info = doctor_info.get("backend") if isinstance(doctor_info.get("backend"), dict) else {}
    native_backend_libs = find_native_v2_backend_libs(Path(lib_dir)) if lib_dir else []
    capabilities = {
        **cli_caps,
        "runtime_kind": "native_v2",
        "engine_version": engine_version,
        "distribution_version": engine_version,
        "vllm_version": f"1CatRT {engine_version}",
        "abi_version": doctor_info.get("abi_version") or backend_info.get("abi_version"),
        "backend_arch": backend_info.get("arch_name"),
        "doctor_healthy": doctor_info.get("healthy"),
        "prompt_token_details": True,
        "ple_offload": True,
        "source_fingerprints": {},
        "native_files": {
            binary.name: [binary.stat().st_size, binary.stat().st_mtime_ns],
            **{
                lib_path.name: [lib_path.stat().st_size, lib_path.stat().st_mtime_ns]
                for lib_path in native_backend_libs
            },
        },
        "sm70_profiles": {},
    }
    record.update(
        {
            "id": record.get("id") or db.uid(),
            "kind": "native_v2",
            "binary_path": str(binary),
            "python_path": str(binary),
            **({"lib_dir": lib_dir} if lib_dir else {}),
            "validated": True,
            "capabilities": capabilities,
            "validated_at": time.time(),
        }
    )
    db.put("runtimes", record["id"], record)
    return record


def with_serve_flags(record: dict) -> dict:
    """The runtime with its `serve` flags, read once from its own parser."""
    capabilities = record.get("capabilities") or {}
    if capabilities.get("serve_flags"):
        return record
    if is_native_v2_runtime(record):
        binary = record.get("binary_path") or record.get("python_path")
        if not binary:
            return record
        env = runtime_environment(record)
        try:
            result = subprocess.run(
                [str(binary), "serve", "--help"],
                cwd=record.get("working_directory") or None,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return record
        flags = sorted(set(re.findall(r"(?<![\w-])--[a-zA-Z0-9][\w.-]*", result.stdout)))
        if result.returncode or not flags:
            return record
        updated = {**record, "capabilities": {**capabilities, "serve_flags": flags}}
        db.put("runtimes", record["id"], updated)
        return updated
    env = {**runtime_environment(record), "PYTHONNOUSERSITE": "1"}
    if "PYTHONPATH" not in record.get("environment", {}):
        env.pop("PYTHONPATH", None)
    try:
        result = subprocess.run(
            [record["python_path"], "-m", "vllm.entrypoints.cli.main", "serve", "--help=all"],
            cwd=record.get("working_directory") or None,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return record
    flags = sorted(set(re.findall(r"(?<![\w-])--[a-zA-Z0-9][\w.-]*", result.stdout)))
    if result.returncode or not flags:
        return record
    updated = {**record, "capabilities": {**capabilities, "serve_flags": flags}}
    db.put("runtimes", record["id"], updated)
    return updated


def inspect_runtime(record: dict) -> dict:
    # Keep the existing runtime import field for both Python vLLM and native 1CatRT executables.
    raw_exec = record.get("binary_path") or record.get("python_path")
    if not raw_exec:
        raise ValueError("Runtime executable path is required")
    executable = Path(raw_exec).expanduser().absolute()
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise ValueError("Runtime executable does not exist or is not executable")
    if is_native_v2_runtime(record) or is_native_v2_binary(executable):
        return _inspect_native_v2_runtime(record, executable)
    env = {**runtime_environment(record), "PYTHONNOUSERSITE": "1"}
    if "PYTHONPATH" not in record.get("environment", {}):
        env.pop("PYTHONPATH", None)
    capabilities = _inspect_python(record, executable, env)
    record.update(
        id=record.get("id") or db.uid(),
        python_path=str(executable),
        validated=True,
        capabilities=capabilities,
        validated_at=time.time(),
    )
    db.put("runtimes", record["id"], record)
    return record


def _inspect_python(record: dict, python: Path, env: dict) -> dict:
    result = subprocess.run(
        [str(python), "-c", INSPECT],
        cwd=record.get("working_directory") or None,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    marker = next(
        (line[15:] for line in result.stdout.splitlines() if line.startswith("ONECAT_RUNTIME=")),
        None,
    )
    if result.returncode or marker is None:
        detail = (result.stderr or result.stdout)[-1800:]
        glibc_match = re.search(r"version\s+[`'\"]?(GLIBC_\d+\.\d+)[`'\"]?\s+not found", detail)
        if glibc_match:
            needed = glibc_match.group(1)
            raise ValueError(
                f"当前引擎包需要 {needed}+（Ubuntu 24.04+），本机 glibc 较低（例如 Ubuntu 22.04 为 glibc 2.35）。"
                f"1Cat Studio 支持 Ubuntu 22.04，请在「设置 → 运行环境」中选择兼容版（如 1.6.1.post1+cu128） / "
                f"This runtime wheel requires {needed}+ (Ubuntu 24.04+); Studio supports Ubuntu 22.04 — install the compatible 1.6.1.post1+cu128 runtime in Settings.\n{detail}"
            )
        raise ValueError("Runtime could not import torch/vllm: " + detail)
    capabilities = json.loads(marker)
    expected = record.get("release", {})
    if expected.get("torch_install_version"):
        if Version(capabilities["torch_version"]) != Version(expected["torch_install_version"]):
            raise ValueError("Installed PyTorch does not match the wheel's pinned CUDA build")
        if capabilities["cuda_version"] != expected["cuda"]:
            raise ValueError("Installed PyTorch CUDA ABI does not match the release")
    fingerprints = capabilities["source_fingerprints"]
    if (
        fingerprints.get("config/vllm.py") == PR417_CONFIG_SHA256
        and fingerprints.get("python_tree_sha256") == PR417_PYTHON_TREE_SHA256
    ):
        capabilities["source_snapshot"] = "pr417-a09e332bcd"
    return capabilities


def _needs_studio_bridge_refresh(capabilities: dict) -> bool:
    if "studio_bridge" in capabilities:
        return False
    raw = str(capabilities.get("distribution_version") or "")
    try:
        return Version(raw) >= Version("1.5.5")
    except Exception:
        return False


def refresh_incomplete_metadata() -> list[str]:
    """Backfill runtime capabilities imported by older Studio builds."""
    refreshed = []
    for record in db.all_records("runtimes"):
        capabilities = record.get("capabilities", {})
        if not record.get("validated") or native_rt.is_native(record) or (
            capabilities.get("distribution_version")
            and "prompt_token_details" in capabilities
            and "sm70_profiles" in capabilities
            and not _needs_studio_bridge_refresh(capabilities)
        ):
            continue
        try:
            refreshed.append(inspect_runtime(record)["id"])
        except (OSError, subprocess.SubprocessError, ValueError):
            # Keep the last validated record available if its environment is
            # temporarily inaccessible while Studio starts.
            continue
    return refreshed


def download_file(job: Job, url: str, target: Path, expected_sha: str | None = None):
    partial = target.with_suffix(target.suffix + ".part")
    target.parent.mkdir(parents=True, exist_ok=True)
    offset = partial.stat().st_size if partial.exists() else 0
    job.check_cancelled()
    if offset and expected_sha:
        with partial.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() == expected_sha:
                partial.replace(target)
                job.update(
                    "downloading",
                    100,
                    downloaded_bytes=offset,
                    expected_bytes=offset,
                    bytes_per_second=0,
                )
                return
    with requests.get(
        url,
        headers={
            "Accept-Encoding": "identity",
            **({"Range": f"bytes={offset}-"} if offset else {}),
        },
        stream=True,
        timeout=(20, 60),
    ) as response:
        if response.status_code == 416 and offset:
            partial.unlink()
            return download_file(job, url, target, expected_sha)
        response.raise_for_status()
        if response.status_code == 206:
            content_range = re.fullmatch(
                r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("content-range", "")
            )
            if (
                not content_range
                or int(content_range[1]) != offset
                or not offset <= int(content_range[2]) < int(content_range[3])
            ):
                raise ValueError("Download response range does not match the saved partial file")
            total = int(content_range[3])
        else:
            offset = 0
            total = int(response.headers.get("content-length", 0))
        started, initial = time.monotonic(), offset
        last = 0.0
        stall_anchor_t, stall_anchor_bytes = started, offset
        with partial.open("ab" if offset else "wb") as stream:
            for chunk in response.iter_content(64 * 1024):
                job.check_cancelled()
                if not chunk:
                    continue
                stream.write(chunk)
                offset += len(chunk)
                now = time.monotonic()
                if now - stall_anchor_t >= 45.0:
                    window_rate = (offset - stall_anchor_bytes) / max(0.01, now - stall_anchor_t)
                    if window_rate < 16 * 1024:
                        raise requests.ReadTimeout(
                            f"Download stalled ({window_rate / 1024:.1f} KiB/s < 16 KiB/s over 45s)"
                        )
                    stall_anchor_t, stall_anchor_bytes = now, offset
                if now - last > 0.5:
                    rate = (offset - initial) / max(0.01, now - started)
                    job.update(
                        "downloading",
                        100 * offset / total if total else 0,
                        downloaded_bytes=offset,
                        expected_bytes=total,
                        bytes_per_second=rate,
                    )
                    last = now
    if total and offset != total:
        raise ValueError("Download is incomplete; retry to resume the saved partial file")
    if expected_sha:
        with partial.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != expected_sha:
            partial.unlink()
            raise ValueError("Downloaded runtime checksum does not match the release manifest")
    partial.replace(target)
    job.update(
        "downloading",
        100,
        downloaded_bytes=offset,
        expected_bytes=offset,
        bytes_per_second=(offset - initial) / max(0.01, time.monotonic() - started),
    )


def read_wheel_metadata(path: Path, asset: dict):
    with zipfile.ZipFile(path) as archive:
        metadata = [i for i in archive.infolist() if i.filename.endswith(".dist-info/METADATA")]
        if len(metadata) != 1 or metadata[0].file_size > 2 * 1024 * 1024:
            raise ValueError("Wheel must contain one bounded METADATA file")
        info = email.message_from_bytes(archive.read(metadata[0]))
    if canonicalize_name(info.get("Name", "")) != asset["package"]:
        raise ValueError("Wheel package name does not match its published filename")
    Version(info.get("Version", ""))
    return info


def normalize_wheel_path(path: Path, asset: dict) -> Path:
    # Some historical releases mislabel the version in the filename. Preserve the
    # SHA256-verified bytes, and give the installer a metadata-consistent local name.
    info = read_wheel_metadata(path, asset)
    version = Version(info["Version"])
    if version == Version(asset["package_version"]):
        return path
    parts = asset["name"][:-4].split("-")
    parts[1] = str(version)
    destination = path.parent / "install" / ("-".join(parts) + ".whl")
    destination.parent.mkdir(exist_ok=True)
    if destination.exists():
        with destination.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() == asset["sha256"]:
                return destination
        destination.unlink()
    os.link(path, destination)
    return destination


def wheel_dependencies(
    paths: list[Path], assets: list[dict], python_version: str, cuda: str
) -> dict[str, str]:
    """Read wheel metadata as data; never import a downloaded package to inspect it."""
    environment = {
        **default_environment(),
        "python_version": ".".join(python_version.split(".")[:2]),
        "python_full_version": python_version,
        "extra": "",
    }
    requirements = []
    for path, asset in zip(paths, assets, strict=True):
        info = read_wheel_metadata(path, asset)
        if python_version not in SpecifierSet(info.get("Requires-Python", "")):
            raise ValueError(
                "Wheel requires a different Python version: " + info["Requires-Python"]
            )
        for value in info.get_all("Requires-Dist", []):
            requirement = Requirement(value)
            if not requirement.marker or requirement.marker.evaluate(environment):
                requirements.append(requirement)
    pinned = {}
    for name in ("torch", "torchvision", "torchaudio"):
        relevant = [r for r in requirements if canonicalize_name(r.name) == name]
        if not relevant:
            continue
        pins = {
            s.version
            for r in relevant
            for s in r.specifier
            if s.operator == "==" and "*" not in s.version
        }
        suffix = "cu" + cuda.replace(".", "")
        for requirement in relevant:
            if not requirement.url:
                continue
            url = urlsplit(requirement.url)
            if (
                url.scheme != "https"
                or url.netloc != "download.pytorch.org"
                or not url.path.startswith(f"/whl/{suffix}/")
            ):
                raise ValueError(f"{name} direct wheel URL is not an official matching CUDA build")
            package, version, _, tags = parse_wheel_filename(unquote(url.path.rsplit("/", 1)[-1]))
            if package != name or not any(
                tag.interpreter == "cp" + environment["python_version"].replace(".", "")
                and tag.platform in set(platform_tags())
                for tag in tags
            ):
                raise ValueError(f"{name} direct wheel has incompatible package/Python tags")
            pins.add(str(version))
        targets = set()
        for pin in pins:
            version = Version(pin)
            if version.local and version.local != suffix:
                raise ValueError(f"{name} wheel dependency and release CUDA build disagree")
            targets.add(version.public + "+" + suffix)
        if len(targets) != 1:
            raise ValueError(f"Wheel does not pin one unambiguous {name} version")
        target = targets.pop()
        if any(target not in r.specifier for r in relevant):
            raise ValueError(f"Conflicting {name} requirements in companion wheels")
        pinned[name] = target
    if "torch" not in pinned:
        raise ValueError(
            "Automatic installation needs a wheel with a pinned PyTorch version"
        )
    return pinned


def find_uv() -> str | None:
    # A source deployment can invoke its venv's Python without activating the venv.
    return shutil.which("uv", path=str(Path(sys.executable).parent)) or shutil.which("uv")


def domestic_mirrors_enabled() -> bool:
    return os.environ.get("ONECAT_DOMESTIC_MIRRORS", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _split_urls(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def torch_index_urls(cuda: str) -> list[str]:
    tag = "cu" + cuda.replace(".", "")
    official = f"https://download.pytorch.org/whl/{tag}"
    urls: list[str] = []
    if configured := os.environ.get("ONECAT_TORCH_INDEX_URL", "").strip():
        urls.extend(_split_urls(configured))
    elif domestic_mirrors_enabled():
        urls.append(f"https://mirrors.nju.edu.cn/pytorch/whl/{tag}")
    if official not in urls:
        urls.append(official)
    return urls


def pypi_index_urls() -> list[str]:
    official = "https://pypi.org/simple"
    urls: list[str] = []
    if configured := os.environ.get("ONECAT_PYPI_INDEX_URL", "").strip():
        urls.extend(_split_urls(configured))
    elif domestic_mirrors_enabled():
        urls.extend(
            [
                "https://pypi.tuna.tsinghua.edu.cn/simple",
                "https://mirrors.aliyun.com/pypi/simple",
            ]
        )
    if official not in urls:
        urls.append(official)
    return urls


def find_bundled_python(requested_version: str) -> Path | None:
    """Reuse Studio's bundled standalone Python to avoid GitHub python-build-standalone downloads."""
    target_bin = f"python{requested_version}"
    candidates: list[Path] = []
    if configured := os.environ.get("ONECAT_BUNDLED_PYTHON_DIR", "").strip():
        candidates.append(Path(configured).expanduser())
    candidates.append(Path(__file__).resolve().parents[3] / "python")
    candidates.append(Path("/opt/onecat-studio/python"))
    for base in candidates:
        if not base.is_dir():
            continue
        for hit in sorted(base.glob(f"*/bin/{target_bin}")):
            if hit.is_file() and os.access(hit, os.X_OK):
                return hit
        direct = base / "bin" / target_bin
        if direct.is_file() and os.access(direct, os.X_OK):
            return direct
    return None


def download_asset_with_fallback(job: Job, asset: dict, target: Path):
    from . import runtime_releases

    urls = runtime_releases.wheel_download_urls(asset)
    last_error: Exception | None = None
    for index, url in enumerate(urls):
        try:
            download_file(job, url, target, asset["sha256"])
            return
        except (requests.RequestException, ValueError, OSError) as exc:
            last_error = exc
            if index + 1 < len(urls):
                job.update(
                    "downloading_runtime",
                    detail=f"切换备用镜像下载 / Switching to fallback mirror ({index + 2}/{len(urls)})",
                )
    if last_error is not None:
        raise last_error


def run_pip_with_mirrors(
    job: Job,
    base_argv: list[str],
    index_urls: list[str],
    *,
    env: dict,
    cwd: Path,
    stage: str,
):
    last_error: Exception | None = None
    for index, index_url in enumerate(index_urls):
        argv = [*base_argv, "--index-url", index_url]
        try:
            run_command(job, argv, env=env, cwd=cwd)
            return
        except RuntimeError as exc:
            last_error = exc
            if index + 1 < len(index_urls):
                job.update(
                    stage,
                    detail=f"切换备用软件源 / Switching package mirror ({index + 2}/{len(index_urls)})",
                )
    if last_error is not None:
        raise last_error


VALID_RUNTIME_RELEASE_ID = re.compile(
    r"(?:github-\d+-[a-f0-9]{12}|mirror-[a-zA-Z0-9._+-]+-[a-f0-9]{12}|1cat-vllm-[\d.]+(?:\+[a-zA-Z0-9._-]+)?)"
)


MIN_RUNTIME_INSTALL_FREE_GIB = 20
MIN_NATIVE_V2_INSTALL_FREE_GIB = 4


def ensure_install_disk_space(root: Path | None = None, min_gib: int = MIN_RUNTIME_INSTALL_FREE_GIB) -> None:
    target = root or (state_root() / "runtimes")
    target.mkdir(parents=True, exist_ok=True)
    free_bytes = shutil.disk_usage(target).free
    if free_bytes < min_gib * 1024**3:
        free_gib = free_bytes / (1024**3)
        raise RuntimeError(
            f"磁盘空间不足：当前可用 {free_gib:.1f} GiB，安装推理引擎至少需要 {min_gib} GiB 可用空间（请先清理旧版运行环境或模型缓存） / "
            f"Runtime installation requires at least {min_gib} GiB of available disk space ({free_gib:.1f} GiB free)"
        )


def install(job: Job):
    from . import gpu, runtime_releases

    release = job.payload.get("release")
    if not release:
        release = runtime_releases.resolve(
            job.payload.get("release_id", RELEASES[0]["id"]), gpu.snapshot()["gpus"]
        )
    problems = runtime_releases.availability(release, gpu.snapshot()["gpus"])
    if problems:
        raise ValueError("; ".join(problems))
    if not VALID_RUNTIME_RELEASE_ID.fullmatch(release["id"]):
        raise ValueError("Invalid runtime identifier")
    root = state_root() / "runtimes"
    root.mkdir(exist_ok=True)
    # Separate worker processes, including retries, cannot mutate one environment together.
    with (root / (release["id"] + ".lock")).open("a") as lock:
        while True:
            job.check_cancelled()
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                job.update("waiting_for_runtime", 0)
                time.sleep(0.3)
        existing = runtime_releases.installed_runtime(release)
        if existing:
            exec_path = existing.get("binary_path") or existing.get("python_path") or ""
            if not exec_path or not Path(exec_path).is_file():
                raise ValueError(
                    "Registered environment is missing its executable; import a repaired environment"
                )
            if job.payload.get("auto_activate"):
                activate_runtime_as_default(existing)
            return {"runtime_id": existing["id"], "already_installed": True}
        is_native_v2_release = release.get("runtime_kind") == "native_v2" or any(
            runtime_releases.native_v2_archive_info(str(a.get("name") or ""))
            for a in (release.get("assets") or [])
        )
        uv = None if is_native_v2_release else find_uv()
        if not is_native_v2_release and not uv:
            raise RuntimeError(
                "uv is missing; install Studio's source dependencies from "
                "studio/requirements-source.lock or repair the Studio bundle"
            )
        folder = root / release["id"]
        for runtime in db.all_records("runtimes"):
            if Path(runtime.get("binary_path") or runtime["python_path"]).is_relative_to(folder):
                raise ValueError(
                    "This directory already belongs to a runtime. Use that runtime or select a different release."
                )
        ensure_install_disk_space(
            root,
            min_gib=MIN_NATIVE_V2_INSTALL_FREE_GIB if is_native_v2_release else MIN_RUNTIME_INSTALL_FREE_GIB,
        )
        folder.mkdir(exist_ok=True)
        paths = []
        for index, asset in enumerate(release["assets"]):
            if not runtime_releases.asset_url(asset["url"], asset["name"]) or not re.fullmatch(
                r"[a-f0-9]{64}", asset.get("sha256") or ""
            ):
                raise ValueError("Release asset URL or SHA256 is invalid")
            wheel = state_root() / "downloads" / release["id"] / asset["name"]
            job.update(
                "downloading_runtime",
                0,
                runtime_release_id=release["id"],
                runtime_version=release["version"],
                asset_name=asset["name"],
                asset_index=index + 1,
                asset_count=len(release["assets"]),
                downloaded_bytes=0,
                expected_bytes=asset.get("bytes", 0),
                bytes_per_second=None,
            )
            cached = False
            if wheel.is_file():
                with wheel.open("rb") as stream:
                    cached = hashlib.file_digest(stream, "sha256").hexdigest() == asset["sha256"]
            if cached:
                wheel_size = wheel.stat().st_size
                job.update(
                    "downloading_runtime",
                    100,
                    downloaded_bytes=wheel_size,
                    expected_bytes=wheel_size,
                    bytes_per_second=0,
                )
            else:
                download_asset_with_fallback(job, asset, wheel)
            paths.append(wheel)
        if is_native_v2_release:
            job.update("extracting", 35, bytes_per_second=None)
            for archive_path in paths:
                extract_archive(archive_path, folder)
            located = _locate_extracted_v2_binary(folder)
            if not located:
                raise ValueError(
                    "Extracted 1Cat-vLLM V2 archive does not contain an executable `onecat` binary"
                )
            v2_bin, v2_lib = located
            job.update("validating", 85)
            record = inspect_runtime(
                {
                    "id": release["id"],
                    "name": "1CatRT " + str(release["version"]),
                    "kind": "native_v2",
                    "binary_path": str(v2_bin),
                    "python_path": str(v2_bin),
                    **({"lib_dir": v2_lib} if v2_lib else {}),
                    "environment": {},
                    "managed": True,
                    "install_directory": str(folder),
                    "release": release,
                }
            )
            if job.payload.get("auto_activate"):
                activate_runtime_as_default(record)
            return {"runtime_id": record["id"]}
        env = {**os.environ, "UV_PYTHON_INSTALL_DIR": str(folder / "python")}
        # Installation subprocesses must not inherit another inference checkout or environment.
        for name in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
            env.pop(name, None)
        job.update("installing_python", 0, bytes_per_second=None)
        bundled_python = find_bundled_python(release["python"])
        if bundled_python is not None:
            local_python_root = folder / "python"
            resolved_py = bundled_python.resolve()
            bundled_dist = resolved_py.parents[1]
            target_dist = local_python_root / bundled_dist.name
            if not target_dist.exists():
                local_python_root.mkdir(parents=True, exist_ok=True)
                shutil.copytree(
                    bundled_dist,
                    target_dist,
                    symlinks=True,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                )
            found = str(target_dist / "bin" / resolved_py.name)
        else:
            run_command(
                job, [uv, "python", "install", "--no-bin", release["python"]], env=env, cwd=folder
            )
            found = subprocess.run(
                [uv, "python", "find", "--managed-python", release["python"]],
                env=env,
                text=True,
                capture_output=True,
                check=True,
                timeout=60,
            ).stdout.strip()
        version = subprocess.run(
            [found, "-c", "import platform; print(platform.python_version())"],
            env=env,
            text=True,
            capture_output=True,
            check=True,
            timeout=30,
        ).stdout.strip()
        job.update("checking_runtime_wheels", 0)
        pinned = wheel_dependencies(paths, release["assets"], version, release["cuda"])
        paths = [
            normalize_wheel_path(path, asset)
            for path, asset in zip(paths, release["assets"], strict=True)
        ]
        release = {
            **release,
            "torch_install_version": pinned["torch"],
            "package_version": str(read_wheel_metadata(paths[0], release["assets"][0])["Version"]),
        }
        run_command(
            job,
            [
                uv,
                "venv",
                "--relocatable",
                "--allow-existing",
                "--python",
                found,
                str(folder / "env"),
            ],
            env=env,
            cwd=folder,
        )
        python = folder / "env" / "bin" / "python"
        constraints = folder / "torch-constraints.txt"
        constraints.write_text(
            "\n".join(f"{name}=={version}" for name, version in pinned.items()) + "\n"
        )
        job.update("installing_torch", 0)
        run_pip_with_mirrors(
            job,
            [
                uv,
                "pip",
                "install",
                "--python",
                str(python),
                *[f"{name}=={version}" for name, version in pinned.items()],
            ],
            torch_index_urls(release["cuda"]),
            env=env,
            cwd=folder,
            stage="installing_torch",
        )
        job.update("installing_dependencies", 0)
        run_pip_with_mirrors(
            job,
            [
                uv,
                "pip",
                "install",
                "--python",
                str(python),
                "--constraint",
                str(constraints),
                "--overrides",
                str(constraints),
                *map(str, paths),
            ],
            pypi_index_urls(),
            env=env,
            cwd=folder,
            stage="installing_dependencies",
        )
        job.update("validating", 0)
        record = inspect_runtime(
            {
                "id": release["id"],
                "name": "1Cat-vLLM " + release["version"],
                "python_path": str(python),
                "environment": {},
                "managed": True,
                "install_directory": str(folder),
                "release": release,
            }
        )
        if job.payload.get("auto_activate"):
            activate_runtime_as_default(record)
        return {"runtime_id": record["id"]}


def extract_archive(source: Path, destination: Path):
    with tarfile.open(source) as archive:
        for member in archive.getmembers():
            path = (destination / member.name).resolve()
            if not path.is_relative_to(destination.resolve()):
                raise ValueError("Archive contains a path outside the installation directory")
            if member.isdev() or member.isfifo():
                raise ValueError("Archive contains a special device file")
        archive.extractall(destination, filter="data")


def import_offline(job: Job):
    source = Path(job.payload["path"]).expanduser().resolve()
    if not source.is_file():
        raise ValueError("Archive not found")
    folder = state_root() / "runtimes" / db.uid()
    folder.mkdir()
    job.update("extracting", 10)
    extract_archive(source, folder)
    manifest_file = folder / "onecat-runtime.json"
    if not manifest_file.is_file():
        located = _locate_extracted_v2_binary(folder)
        if located:
            v2_bin, v2_lib = located
            job.update("validating", 90)
            record = inspect_runtime(
                {
                    "name": source.name.removesuffix(".tar.gz"),
                    "kind": "native_v2",
                    "binary_path": str(v2_bin),
                    "python_path": str(v2_bin),
                    **({"lib_dir": v2_lib} if v2_lib else {}),
                    "environment": {},
                    "managed": True,
                    "install_directory": str(folder),
                }
            )
            return {"runtime_id": record["id"]}
    manifest = json.loads(manifest_file.read_text())
    if manifest.get("format") == "onecat-runtime-v2":
        located = _locate_extracted_v2_binary(folder)
        if not located:
            raise ValueError("Offline V2 runtime archive does not contain an executable `onecat` binary")
        v2_bin, v2_lib = located
        job.update("validating", 90)
        record = inspect_runtime(
            {
                "name": manifest.get("name", "Offline 1CatRT"),
                "kind": "native_v2",
                "binary_path": str(v2_bin),
                "python_path": str(v2_bin),
                **({"lib_dir": v2_lib} if v2_lib else {}),
                "environment": {},
                "managed": True,
                "install_directory": str(folder),
            }
        )
        return {"runtime_id": record["id"]}
    if manifest.get("format") != "onecat-runtime-v1":
        raise ValueError("Not a 1Cat runtime archive")
    original = manifest["original_prefix"]
    job.check_cancelled()
    # Managed uv distributions carry their base Python inside the runtime archive.
    python_home = folder / manifest["python_home"]
    if not python_home.resolve().is_relative_to(folder):
        raise ValueError("Invalid Python home in runtime manifest")
    cfg = folder / "env" / "pyvenv.cfg"
    cfg.write_text(cfg.read_text().replace(original, str(folder)))
    python = folder / "env" / "bin" / "python"
    if python.is_symlink():
        python.unlink()
    python.symlink_to(os.path.relpath(python_home / "bin" / "python3.12", python.parent))
    for script in (folder / "env" / "bin").iterdir():
        if script.is_file() and not script.is_symlink() and script.stat().st_size < 1024 * 1024:
            content = script.read_bytes()
            if content.startswith(b"#!"):
                script.write_bytes(content.replace(original.encode(), str(folder).encode()))
    job.update("validating", 90)
    record = inspect_runtime(
        {
            "name": manifest.get("name", "Offline runtime"),
            "python_path": str(python),
            "environment": {},
            "managed": True,
            "install_directory": str(folder),
        }
    )
    return {"runtime_id": record["id"]}


def export_runtime(job: Job):
    runtime = db.get("runtimes", job.payload["runtime_id"])
    if not runtime or not runtime.get("managed"):
        raise ValueError("Only Studio-installed runtimes support portable offline export")
    folder = Path(runtime["install_directory"])
    if is_native_v2_runtime(runtime):
        manifest = {
            "format": "onecat-runtime-v2",
            "name": runtime["name"],
            "original_prefix": str(folder),
        }
    else:
        python_home = Path(runtime["capabilities"]["python_base"])
        if not python_home.is_relative_to(folder):
            raise ValueError(
                "Choose a runtime with bundled Python to export"
            )
        manifest = {
            "format": "onecat-runtime-v1",
            "name": runtime["name"],
            "original_prefix": str(folder),
            "python_home": str(python_home.relative_to(folder)),
        }
    (folder / "onecat-runtime.json").write_text(json.dumps(manifest, indent=2))
    target = state_root() / "backups" / f"runtime-{runtime['id']}.onecat.tar.gz"
    job.update("packing_runtime", 20)

    def portable(member):
        job.check_cancelled()
        if member.issym() and os.path.isabs(member.linkname):
            target = Path(member.linkname).resolve()
            if not target.is_relative_to(folder.resolve()):
                raise ValueError("Runtime contains an external symlink: " + member.name)
            member.linkname = os.path.relpath(target, (folder / member.name).parent)
        return member

    with tarfile.open(target, "w:gz", dereference=False, compresslevel=1) as archive:
        for child in folder.iterdir():
            job.check_cancelled()
            archive.add(child, arcname=child.name, filter=portable)
    return {"download_path": str(target), "bytes": target.stat().st_size}


def _deduplicate_managed_profiles() -> list[str]:
    """Collapse duplicate catalog-default/auto-default presets pointing to the same model+runtime."""
    active_profile_id = db.get("engine", "active", {}).get("profile_id")
    settings = db.settings()
    autostart_id = settings.get("autostart_profile")
    groups: dict[tuple[str, str, str, str], list[dict]] = {}
    for profile in db.all_records("profiles"):
        source = str(profile.get("source") or "")
        if source not in {"catalog-default", "auto-default"}:
            continue
        key = (
            source,
            str(profile.get("model_path") or ""),
            str(profile.get("catalog_id") or ""),
            str(profile.get("runtime_id") or ""),
        )
        groups.setdefault(key, []).append(profile)
    removed: list[str] = []
    for items in groups.values():
        if len(items) <= 1:
            continue
        items.sort(
            key=lambda p: (
                p.get("id") == active_profile_id,
                p.get("id") == autostart_id,
                bool(p.get("ple_offload")),
                str(p.get("id") or ""),
            ),
            reverse=True,
        )
        keeper = items[0]
        for dup in items[1:]:
            dup_id = dup["id"]
            if autostart_id == dup_id:
                settings["autostart_profile"] = keeper["id"]
                db.put("settings", "main", settings)
                autostart_id = keeper["id"]
            for model in db.all_records("models"):
                if model.get("default_profile_id") == dup_id:
                    db.patch("models", model["id"], {"default_profile_id": keeper["id"]})
            db.delete("profiles", dup_id)
            removed.append(dup_id)
    return removed


def _profile_runtime_compatible(profile: dict, runtime_record: dict) -> bool:
    """Return True when runtime_record is compatible with the profile's model."""
    from . import catalog

    catalog_id = profile.get("catalog_id")
    if catalog_id:
        item = catalog.entry(catalog_id)
        if item:
            return catalog.runtime_matches(item, runtime_record)
    model_path = str(profile.get("model_path") or "").strip()
    if model_path:
        try:
            caps = catalog.checkpoint_capabilities(model_path, runtime_record)
            return bool(caps.get("runtime_compatible", True))
        except Exception:
            pass
    return True


def _migrate_managed_profiles_to_runtime(record: dict) -> list[str]:
    """Point managed default presets to a newly installed OTA runtime without stopping active inference."""
    migrated: list[str] = []
    for profile in db.all_records("profiles"):
        source = profile.get("source")
        if source not in {"catalog-default", "auto-default"}:
            continue
        if profile.get("runtime_id") == record["id"]:
            continue
        if not _profile_runtime_compatible(profile, record):
            continue
        updated = {**profile, "runtime_id": record["id"]}
        db.put("profiles", profile["id"], updated)
        migrated.append(profile["id"])
    _deduplicate_managed_profiles()
    return migrated


def activate_runtime_as_default(record: dict) -> list[str]:
    """Make a validated runtime the default for subsequent launches without stopping active inference."""
    settings = db.settings()
    settings["default_runtime_id"] = record["id"]
    db.put("settings", "main", settings)
    migrated = _migrate_managed_profiles_to_runtime(record)
    from . import catalog

    catalog.backfill_default_profiles()
    return migrated


def register_staged_ota_runtime() -> dict | None:
    """Register a 1Cat-vLLM runtime staged by the unified Studio OTA updater.

    Never interrupts an active vLLM process: it relocates and registers the new
    runtime as the default for subsequent model launches, migrates managed default
    presets to the new runtime, and clears the marker.
    """
    marker = state_root() / "updates" / "pending-runtime.json"
    if not marker.is_file():
        return None
    try:
        info = json.loads(marker.read_text(encoding="utf-8"))
        raw_dir = info.get("install_directory") or info.get("path")
        if not raw_dir:
            marker.unlink(missing_ok=True)
            return None
        folder = Path(str(raw_dir)).resolve()
        if not folder.is_dir():
            marker.unlink(missing_ok=True)
            return None
        manifest_path = folder / "onecat-runtime.json"
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if manifest.get("format") == "onecat-runtime-v1":
                original = manifest.get("original_prefix") or ""
                python_home = folder / manifest["python_home"]
                if original and original != str(folder) and python_home.resolve().is_relative_to(folder):
                    cfg = folder / "env" / "pyvenv.cfg"
                    if cfg.is_file():
                        cfg.write_text(cfg.read_text().replace(original, str(folder)))
                    py_link = folder / "env" / "bin" / "python"
                    if py_link.is_symlink():
                        py_link.unlink()
                    py_link.symlink_to(os.path.relpath(python_home / "bin" / "python3.12", py_link.parent))
                    for script in (folder / "env" / "bin").iterdir():
                        if script.is_file() and not script.is_symlink() and script.stat().st_size < 1024 * 1024:
                            content = script.read_bytes()
                            if content.startswith(b"#!"):
                                script.write_bytes(content.replace(original.encode(), str(folder).encode()))
        located_v2 = _locate_extracted_v2_binary(folder)
        python = folder / "env" / "bin" / "python"
        version = str(info.get("version") or "").strip()
        if located_v2 and not python.exists():
            v2_bin, v2_lib = located_v2
            name = str(info.get("name") or (f"1CatRT {version}" if version else "1CatRT")).strip()
            payload = {
                "id": f"1catrt-{version}" if version else db.uid(),
                "name": name,
                "kind": "native_v2",
                "binary_path": str(v2_bin),
                "python_path": str(v2_bin),
                **({"lib_dir": v2_lib} if v2_lib else {}),
                "environment": {},
                "managed": True,
                "install_directory": str(folder),
            }
        elif python.exists():
            name = str(info.get("name") or (f"1Cat-vLLM {version}" if version else "1Cat-vLLM")).strip()
            payload = {
                "id": f"1cat-vllm-{version}" if version else db.uid(),
                "name": name,
                "python_path": str(python),
                "environment": {},
                "managed": True,
                "install_directory": str(folder),
            }
        else:
            return None
        if isinstance(info.get("release"), dict):
            payload["release"] = info["release"]
        record = inspect_runtime(payload)
        settings = db.settings()
        settings["default_runtime_id"] = record["id"]
        db.put("settings", "main", settings)
        _migrate_managed_profiles_to_runtime(record)
        from . import catalog

        catalog.backfill_default_profiles()
        marker.unlink(missing_ok=True)
        return record
    except Exception:
        return None


def _dir_size_bytes(path: Path) -> int:
    total = 0
    try:
        for root, _, files in os.walk(path):
            for name in files:
                try:
                    fp = Path(root) / name
                    if not fp.is_symlink():
                        total += fp.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def delete_runtime(runtime_id: str) -> dict:
    """Remove a runtime record and (for Studio-managed installs) delete its files safely."""
    from . import engine, jobs as job_mod
    from .creative import services as creative_services

    runtime = db.get("runtimes", runtime_id)
    if not runtime:
        raise KeyError("Runtime not found")
    active_engines = list(engine.running_instances())
    primary = engine.status()
    if primary.get("state") in {"ready", "loading", "unavailable"}:
        active_engines.append(primary)
    for st in active_engines:
        active_profile = st.get("profile") or {}
        if st.get("state") in {"ready", "loading", "unavailable"} and (
            active_profile.get("runtime_id") == runtime_id
            or st.get("runtime_id") == runtime_id
            or (
                runtime.get("python_path")
                and st.get("runtime_python")
                and str(runtime.get("python_path")) == str(st.get("runtime_python"))
            )
        ):
            raise ValueError(
                "当前运行中的推理服务正在使用该运行环境，请先停止模型后再删除 / "
                "Cannot delete the runtime used by an active model; stop the model first"
            )
    for svc in db.all_records("creative_services"):
        if svc.get("runtime_id") == runtime_id and creative_services.requires_stop(svc["id"]):
            raise ValueError(
                "当前运行中的创作服务正在使用该运行环境，请先停止创作服务后再删除 / "
                "Cannot delete the runtime used by an active creative service; stop it first"
            )
    for job in job_mod.list_jobs():
        if job.get("state") in job_mod.TERMINAL:
            continue
        if job.get("kind") in {"install_runtime", "export_runtime"} and (
            job.get("runtime_release_id") == runtime_id
            or (db.get("jobs", job["id"], {}).get("payload") or {}).get("runtime_id") == runtime_id
        ):
            raise ValueError(
                "该运行环境存在进行中的安装或导出任务，请等待完成后再删除 / "
                "Wait for active install or export tasks on this runtime before deleting"
            )

    freed_bytes = 0
    files_deleted = False
    runtimes_root = (state_root() / "runtimes").resolve()
    if runtime.get("managed") and runtime.get("install_directory"):
        folder = Path(runtime["install_directory"]).resolve()
        if folder != runtimes_root and folder.is_relative_to(runtimes_root) and folder.exists():
            freed_bytes += _dir_size_bytes(folder)
            shutil.rmtree(folder)
            files_deleted = True
        for extra_dir in (
            state_root() / "cache" / runtime_id,
            state_root() / "downloads" / runtime_id,
        ):
            if extra_dir.exists() and extra_dir.is_dir():
                freed_bytes += _dir_size_bytes(extra_dir)
                shutil.rmtree(extra_dir, ignore_errors=True)
        lock_file = runtimes_root / f"{runtime_id}.lock"
        lock_file.unlink(missing_ok=True)

    db.delete("runtimes", runtime_id)

    remaining = [
        r
        for r in db.all_records("runtimes")
        if r.get("validated") and Path(str(r.get("python_path") or "")).is_file()
    ]
    replacement = remaining[0] if remaining else None
    settings = db.settings()
    if settings.get("default_runtime_id") == runtime_id:
        settings["default_runtime_id"] = replacement["id"] if replacement else None
        db.put("settings", "main", settings)
    if remaining:
        for profile in db.all_records("profiles"):
            if profile.get("runtime_id") == runtime_id:
                compat = next(
                    (cand for cand in remaining if _profile_runtime_compatible(profile, cand)),
                    None,
                )
                if compat:
                    db.put("profiles", profile["id"], {**profile, "runtime_id": compat["id"]})
        _deduplicate_managed_profiles()

    return {
        "deleted": True,
        "runtime_id": runtime_id,
        "files_deleted": files_deleted,
        "freed_bytes": freed_bytes,
        "new_default_runtime_id": settings.get("default_runtime_id"),
    }


