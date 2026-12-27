# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Keep host tuning out of managed inference; retain explicit runtime settings."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from .config import state_root


def _cuda_compat_lib_dirs(python_path: str | None) -> list[str]:
    """Ensure venv CUDA runtime & cuBLAS libs resolve ahead of host CUDA Toolkit."""
    if not python_path:
        return []
    try:
        py = Path(python_path).expanduser().absolute()
        env_root = py.parent.parent
    except OSError:
        return []
    candidates: list[Path] = []
    extra_nvidia_dirs: list[str] = []
    for pattern in (
        "lib/python*/site-packages/nvidia/cuda_runtime/lib",
        "lib64/python*/site-packages/nvidia/cuda_runtime/lib",
    ):
        for lib_dir in sorted(env_root.glob(pattern)):
            if lib_dir.is_dir():
                candidates.append(lib_dir)
    for subpkg in ("cublas", "cusparse", "cusolver", "nvjitlink"):
        for pattern in (
            f"lib/python*/site-packages/nvidia/{subpkg}/lib",
            f"lib64/python*/site-packages/nvidia/{subpkg}/lib",
        ):
            for lib_dir in sorted(env_root.glob(pattern)):
                if lib_dir.is_dir() and str(lib_dir) not in extra_nvidia_dirs:
                    extra_nvidia_dirs.append(str(lib_dir))
    if not candidates and not extra_nvidia_dirs:
        return []

    dirs: list[str] = []
    compat_target: Path | None = None
    for lib_dir in candidates:
        dirs.append(str(lib_dir))
        if (lib_dir / "libcudart.so").exists():
            compat_target = None
            break
        if compat_target is None:
            for name in ("libcudart.so.12", "libcudart.so.13", "libcudart.so.11"):
                candidate = lib_dir / name
                if candidate.is_file():
                    compat_target = candidate
                    break
            if compat_target is None:
                versioned = sorted(lib_dir.glob("libcudart.so.*"))
                if versioned:
                    compat_target = versioned[0]

    if compat_target is not None:
        try:
            key = hashlib.sha256(str(compat_target.resolve()).encode()).hexdigest()[:12]
            compat_dir = state_root() / "cache" / "cuda-compat" / key
            compat_dir.mkdir(parents=True, exist_ok=True)
            link = compat_dir / "libcudart.so"
            if link.is_symlink():
                if link.resolve() != compat_target.resolve():
                    link.unlink()
                    link.symlink_to(compat_target.resolve())
            elif not link.exists():
                link.symlink_to(compat_target.resolve())
            dirs.insert(0, str(compat_dir))
        except OSError:
            pass
    for extra in extra_nvidia_dirs:
        if extra not in dirs:
            dirs.append(extra)
    return dirs


NATIVE_V2_BACKEND_LIBS: tuple[str, ...] = (
    "lib1cat_sm70.so",
    "lib1cat_sm80.so",
    "lib1cat_sm86.so",
    "lib1cat_sm89.so",
    "lib1cat_sm90.so",
)


def find_native_v2_backend_libs(folder: Path) -> list[Path]:
    """Return all 1CatRT native backend `.so` plugins present in `folder`."""
    if not folder.is_dir():
        return []
    found = [folder / name for name in NATIVE_V2_BACKEND_LIBS if (folder / name).is_file()]
    if found:
        return found
    return sorted(p for p in folder.glob("lib1cat_sm*.so") if p.is_file())


def _native_v2_lib_dirs(record: dict) -> list[str]:
    """Resolve lib1cat_sm*.so and CUDA runtime directories for native Rust V2 runtimes."""
    dirs: list[str] = []
    lib_dir = record.get("lib_dir")
    if lib_dir and Path(str(lib_dir)).is_dir():
        dirs.append(str(Path(str(lib_dir)).resolve()))
    binary_raw = record.get("binary_path") or record.get("python_path")
    if binary_raw:
        try:
            parent = Path(str(binary_raw)).expanduser().resolve().parent
            for candidate in (parent, parent.parent / "lib"):
                if find_native_v2_backend_libs(candidate) and str(candidate) not in dirs:
                    dirs.append(str(candidate))
        except OSError:
            pass
    for cuda_dir in ("/usr/local/cuda/lib64", "/usr/local/cuda-12.8/lib64"):
        if Path(cuda_dir).is_dir() and cuda_dir not in dirs:
            dirs.append(cuda_dir)
    return dirs


def runtime_environment(record: dict) -> dict[str, str]:
    inherited = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("VLLM_")
        and key
        not in {
            "PYTHONPATH",
            "ONECAT_VLLM_EXTENSION_DIR",
            "FLASH_QLA_SM70_PREBUILT_EXTENSION_PATH",
        }
    }
    env = {**inherited, **record.get("environment", {})}
    is_native_v2 = (
        record.get("kind") == "native_v2"
        or (record.get("capabilities") or {}).get("runtime_kind") in {"native_v2", "1catrt"}
    )
    compat_dirs = _native_v2_lib_dirs(record) if is_native_v2 else _cuda_compat_lib_dirs(record.get("python_path"))
    if compat_dirs:
        existing = [p for p in env.get("LD_LIBRARY_PATH", "").split(":") if p]
        merged: list[str] = []
        for entry in [*compat_dirs, *existing]:
            if entry not in merged:
                merged.append(entry)
        env["LD_LIBRARY_PATH"] = ":".join(merged)
    return env
