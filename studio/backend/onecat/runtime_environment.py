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
    compat_dirs = _cuda_compat_lib_dirs(record.get("python_path"))
    if compat_dirs:
        existing = [p for p in env.get("LD_LIBRARY_PATH", "").split(":") if p]
        merged: list[str] = []
        for entry in [*compat_dirs, *existing]:
            if entry not in merged:
                merged.append(entry)
        env["LD_LIBRARY_PATH"] = ":".join(merged)
    return env
