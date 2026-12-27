# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Native 1CatRT V2 MiniMax-H3-Image adapter (INT8 ConvRot & NVFP4)."""

from __future__ import annotations

import hashlib
import re
import subprocess
import tempfile
from pathlib import Path

from .. import db, native_rt
from ..config import state_root
from ..runtime_environment import runtime_environment

INT8_MODEL_ID = "h3-image-int8"
NVFP4_MODEL_ID = "h3-image-nvfp4"
MODEL_IDS = (INT8_MODEL_ID, NVFP4_MODEL_ID)

DEFAULT_MIN_GENERATION_AREA = 2048 * 2048
FAST_MIN_GENERATION_AREA = 1024 * 1024

# Official MiniMax-H3-Image sizes across 8 aspect ratios (256..=2048 px per side),
# spanning both 1K preview/standard and 2K HD tiers.
H3_IMAGE_SIZES: list[list[int]] = [
    # 1:1
    [512, 512],
    [1024, 1024],
    [1536, 1536],
    [2048, 2048],
    # 16:9
    [1280, 720],
    [1344, 768],
    [1920, 1080],
    [2048, 1152],
    # 9:16
    [720, 1280],
    [768, 1344],
    [1080, 1920],
    [1152, 2048],
    # 4:3
    [1024, 768],
    [1152, 864],
    [1536, 1152],
    [2048, 1536],
    # 3:4
    [768, 1024],
    [864, 1152],
    [1152, 1536],
    [1536, 2048],
    # 3:2
    [1152, 768],
    [1536, 1024],
    [1920, 1280],
    # 2:3
    [768, 1152],
    [1024, 1536],
    [1280, 1920],
    # 21:9
    [1536, 672],
    [2048, 896],
]

VARIANTS: dict[str, dict] = {
    INT8_MODEL_ID: {
        "id": INT8_MODEL_ID,
        "name": "MiniMax-H3-Image · INT8 ConvRot",
        "name_en": "MiniMax-H3-Image · INT8 ConvRot",
        "short_name": "MiniMax-H3-Image · INT8",
        "short_name_en": "MiniMax-H3-Image · INT8",
        "recipe": "INT8 ConvRot · 6 步",
        "nvfp4": False,
        "components": ["h3-image-tokenizer", "h3-image-shared", "h3-image-int8"],
        "weights_component": "h3-image-int8",
        "dit_file": "diffusion_models/minimax_h3_image_pruned_int8_convrot.safetensors",
        "text_file": "text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors",
    },
    NVFP4_MODEL_ID: {
        "id": NVFP4_MODEL_ID,
        "name": "MiniMax-H3-Image · NVFP4",
        "name_en": "MiniMax-H3-Image · NVFP4",
        "short_name": "MiniMax-H3-Image · NVFP4",
        "short_name_en": "MiniMax-H3-Image · NVFP4",
        "recipe": "NVFP4 · 6 步 · 轻量化",
        "nvfp4": True,
        "components": ["h3-image-tokenizer", "h3-image-shared", "h3-image-nvfp4"],
        "weights_component": "h3-image-nvfp4",
        "dit_file": "diffusion_models/minimax_h3_image_pruned_nvfp4.safetensors",
        "text_file": "text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
    },
}

SHARED_VAE_FILE = "vae/minimax_h3_image_vae_fp16.safetensors"
TOKENIZER_SRC_FILE = "tokenizer/tokenizer.json"


def is_checkpoint(checkpoint: str | None) -> bool:
    return bool(checkpoint) and checkpoint in VARIANTS


def required_components(checkpoint: str) -> list[str]:
    variant = VARIANTS.get(checkpoint)
    if not variant:
        raise ValueError(f"Unknown H3-Image checkpoint: {checkpoint}")
    return list(variant["components"])


def probe_image_serve_flags(binary: Path, cwd: str | None, env: dict) -> list[str]:
    try:
        res = subprocess.run(
            [str(binary), "image-serve", "--help"],
            cwd=cwd or None,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if res.returncode != 0:
        return []
    flags = set(re.findall(r"(?<![\w-])--[a-zA-Z0-9][\w.-]*", res.stdout))
    if not {"--model", "--host", "--port"} <= flags:
        return []
    return sorted(flags)


def supported(runtime: dict | None) -> bool:
    if not isinstance(runtime, dict) or not runtime.get("validated"):
        return False
    if not native_rt.is_native(runtime):
        return False
    caps = runtime.get("capabilities") or {}
    if caps.get("h3_image_serve") is True:
        return True
    if caps.get("h3_image_serve") is False:
        return False
    binary_str = runtime.get("binary_path") or runtime.get("python_path")
    if not binary_str:
        return False
    binary = Path(binary_str)
    if not binary.is_file():
        return False
    flags = probe_image_serve_flags(
        binary, runtime.get("working_directory"), runtime_environment(runtime)
    )
    ok = bool(flags)
    if runtime.get("id"):
        db.patch(
            "runtimes",
            runtime["id"],
            {"capabilities": {**caps, "h3_image_serve": ok, "image_serve_flags": flags}},
        )
    return ok


def model_root(paths: dict[str, str], checkpoint: str) -> str:
    """Assemble an immutable symlink view of tokenizer + VAE + INT8/NVFP4 weights."""
    variant = VARIANTS[checkpoint]
    tok_dir = Path(paths["h3-image-tokenizer"]).resolve()
    vae_dir = Path(paths["h3-image-shared"]).resolve()
    w_dir = Path(paths[variant["weights_component"]]).resolve()

    tok_src = tok_dir / TOKENIZER_SRC_FILE
    vae_src = vae_dir / SHARED_VAE_FILE
    dit_src = w_dir / variant["dit_file"]
    txt_src = w_dir / variant["text_file"]
    for src in (tok_src, vae_src, dit_src, txt_src):
        if not src.is_file():
            raise ValueError(f"Missing MiniMax-H3-Image component file: {src.name}")

    identity = hashlib.sha256(
        f"{checkpoint}\n{tok_src}\n{vae_src}\n{dit_src}\n{txt_src}".encode()
    ).hexdigest()[:32]
    parent = state_root() / "creative-models"
    parent.mkdir(parents=True, exist_ok=True)
    root = parent / f"h3img-{identity}"
    if root.exists():
        return str(root)
    with tempfile.TemporaryDirectory(dir=parent) as temp:
        target = Path(temp) / "model"
        (target / "vae").mkdir(parents=True)
        (target / "diffusion_models").mkdir(parents=True)
        (target / "text_encoders").mkdir(parents=True)
        (target / "tokenizer.json").symlink_to(tok_src)
        (target / SHARED_VAE_FILE).symlink_to(vae_src)
        (target / variant["dit_file"]).symlink_to(dit_src)
        (target / variant["text_file"]).symlink_to(txt_src)
        try:
            target.rename(root)
        except FileExistsError:
            pass
    return str(root)


def validate_root(root: Path, checkpoint: str) -> None:
    variant = VARIANTS.get(checkpoint)
    if not variant:
        raise ValueError(f"Unsupported H3-Image checkpoint: {checkpoint}")
    required = [
        root / "tokenizer.json",
        root / SHARED_VAE_FILE,
        root / variant["dit_file"],
        root / variant["text_file"],
    ]
    for path in required:
        if not path.is_file():
            raise ValueError(f"Missing MiniMax-H3-Image file: {path.relative_to(root)}")


def build_argv(
    runtime: dict,
    record: dict,
    output_dir: Path,
    port: int,
    gpu_count: int,
    *,
    force_low_vram: bool = False,
) -> list[str]:
    binary = str(runtime.get("binary_path") or runtime.get("python_path") or "")
    checkpoint = record["checkpoint"]
    variant = VARIANTS[checkpoint]
    argv = [
        binary,
        "image-serve",
        "--model",
        record["model"],
        "--checkpoint",
        checkpoint,
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--output-dir",
        str(output_dir),
    ]
    if gpu_count == 2:
        argv.append("--compact")
    elif record.get("low_vram") or force_low_vram:
        argv.append("--low-vram")
    if variant["nvfp4"]:
        argv += ["--nvfp4-dit", "--nvfp4-text"]
    return argv
