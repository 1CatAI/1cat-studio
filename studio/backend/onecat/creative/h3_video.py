# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Native 1CatRT V2 MiniMax-H3 Ref2VA video+audio adapter (pruned INT8 ConvRot + Turbo 8-step + Sol-VAE)."""

from __future__ import annotations

import hashlib
import re
import subprocess
import tempfile
from pathlib import Path

from .. import db, native_rt
from ..config import state_root
from ..runtime_environment import runtime_environment

INT8_MODEL_ID = "h3-video-int8"
MODEL_IDS = (INT8_MODEL_ID,)

DEFAULT_STEPS = 8
DEFAULT_FPS = 24

# Canonical H3 Ref2VA frame counts at 24 fps (17*k + 5 grid: 3s, 5s, 8s, 10s, 15s).
H3_VIDEO_FRAMES: list[int] = [73, 124, 192, 243, 362]

# Supported canvases across all 7 native Ref2VA aspect ratios (multiples of 32,
# spanning 480p fast / 544p standard / 768p HD tiers matching 1CatRT layout.rs).
H3_VIDEO_SIZES: list[list[int]] = [
    # 16:9
    [864, 480],
    [960, 544],
    [1344, 768],
    # 9:16
    [480, 864],
    [544, 960],
    [768, 1344],
    # 21:9
    [1088, 480],
    [1536, 672],
    # 9:21
    [480, 1088],
    [672, 1536],
    # 4:3
    [736, 544],
    [832, 640],
    [1024, 768],
    # 3:4
    [544, 736],
    [640, 832],
    [768, 1024],
    # 1:1
    [640, 640],
    [736, 736],
    [768, 768],
    [1024, 1024],
]

VARIANTS: dict[str, dict] = {
    INT8_MODEL_ID: {
        "id": INT8_MODEL_ID,
        "name": "MiniMax-H3-Video · INT8 剪枝 (Ref2VA)",
        "name_en": "MiniMax-H3-Video · Pruned INT8 (Ref2VA)",
        "short_name": "MiniMax-H3-Video · INT8",
        "short_name_en": "MiniMax-H3-Video · INT8",
        "recipe": "INT8 剪枝 · Turbo 8 步 · Sol-VAE",
        "components": [
            "h3-image-tokenizer",
            "h3-qwen3vl-int8",
            "h3-video-ref2va-int8",
            "h3-video-turbo8-lora",
            "h3-video-vaes",
        ],
        "dit_file": "diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors",
        "text_file": "text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors",
        "lora_src_file": "minimax_h3_ref2v_turbo_8step_v1.1_768p_comfyui_bf16.safetensors",
        "lora_dst_file": "loras/minimax_h3_ref2v_turbo_8step_v1.1_768p_comfyui_bf16.safetensors",
        "video_vae_file": "vae/minimax_h3_sol_vae_fp16.safetensors",
        "audio_vae_file": "vae/minimax_h3_audio_vae_fp32.safetensors",
    },
}

TOKENIZER_SRC_FILE = "tokenizer/tokenizer.json"


def is_checkpoint(checkpoint: str | None) -> bool:
    return bool(checkpoint) and checkpoint in VARIANTS


def required_components(checkpoint: str) -> list[str]:
    variant = VARIANTS.get(checkpoint)
    if not variant:
        raise ValueError(f"Unknown H3-Video checkpoint: {checkpoint}")
    return list(variant["components"])


def _shared_text_encoder_path(installed_map: dict[str, dict]) -> str | None:
    """Reuse Qwen3-VL INT8 text encoder from h3-qwen3vl-int8 or h3-image-int8 (identical SHA256)."""
    for cid in ("h3-qwen3vl-int8", "h3-image-int8"):
        inst = (installed_map.get(cid) or {}).get("installed")
        if not inst or not inst.get("path"):
            continue
        candidate = Path(inst["path"]) / VARIANTS[INT8_MODEL_ID]["text_file"]
        if candidate.is_file():
            return str(candidate)
    return None


def component_installed(cid: str, installed_map: dict[str, dict]) -> bool:
    if (installed_map.get(cid) or {}).get("installed"):
        return True
    if cid == "h3-qwen3vl-int8":
        return _shared_text_encoder_path(installed_map) is not None
    return False


def missing_components(checkpoint: str, installed_map: dict[str, dict]) -> list[str]:
    return [cid for cid in required_components(checkpoint) if not component_installed(cid, installed_map)]


def probe_video_serve_flags(binary: Path, cwd: str | None, env: dict) -> list[str]:
    try:
        res = subprocess.run(
            [str(binary), "video-serve", "--help"],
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
    if caps.get("h3_video_serve") is True:
        return True
    if caps.get("h3_video_serve") is False:
        return False
    binary_str = runtime.get("binary_path") or runtime.get("python_path")
    if not binary_str:
        return False
    binary = Path(binary_str)
    if not binary.is_file():
        return False
    flags = probe_video_serve_flags(
        binary, runtime.get("working_directory"), runtime_environment(runtime)
    )
    ok = bool(flags)
    if runtime.get("id"):
        db.patch(
            "runtimes",
            runtime["id"],
            {"capabilities": {**caps, "h3_video_serve": ok, "video_serve_flags": flags}},
        )
    return ok


def model_root(paths: dict[str, str], checkpoint: str = INT8_MODEL_ID) -> str:
    """Assemble an immutable symlink view of tokenizer + Qwen3-VL INT8 + Ref2VA DiT + Turbo LoRA + Sol/Audio VAEs."""
    variant = VARIANTS[checkpoint]
    tok_dir = Path(paths["h3-image-tokenizer"]).resolve()
    dit_dir = Path(paths["h3-video-ref2va-int8"]).resolve()
    lora_dir = Path(paths["h3-video-turbo8-lora"]).resolve()
    vae_dir = Path(paths["h3-video-vaes"]).resolve()

    te_dir_raw = paths.get("h3-qwen3vl-int8") or paths.get("h3-image-int8")
    if not te_dir_raw:
        raise ValueError("Missing MiniMax-H3 Qwen3-VL INT8 text encoder component")
    te_dir = Path(te_dir_raw).resolve()

    tok_src = tok_dir / TOKENIZER_SRC_FILE
    te_src = te_dir / variant["text_file"]
    dit_src = dit_dir / variant["dit_file"]
    lora_src = lora_dir / variant["lora_src_file"]
    vvae_src = vae_dir / variant["video_vae_file"]
    avae_src = vae_dir / variant["audio_vae_file"]

    for src in (tok_src, te_src, dit_src, lora_src, vvae_src, avae_src):
        if not src.is_file():
            raise ValueError(f"Missing MiniMax-H3-Video component file: {src.name}")

    identity = hashlib.sha256(
        "\n".join(
            [checkpoint, str(tok_src), str(te_src), str(dit_src), str(lora_src), str(vvae_src), str(avae_src)]
        ).encode()
    ).hexdigest()[:32]
    parent = state_root() / "creative-models"
    parent.mkdir(parents=True, exist_ok=True)
    root = parent / f"h3vid-{identity}"
    if root.exists():
        return str(root)
    with tempfile.TemporaryDirectory(dir=parent) as temp:
        target = Path(temp) / "model"
        (target / "vae").mkdir(parents=True)
        (target / "diffusion_models").mkdir(parents=True)
        (target / "text_encoders").mkdir(parents=True)
        (target / "loras").mkdir(parents=True)
        (target / "tokenizer.json").symlink_to(tok_src)
        (target / variant["text_file"]).symlink_to(te_src)
        (target / variant["dit_file"]).symlink_to(dit_src)
        (target / variant["lora_dst_file"]).symlink_to(lora_src)
        (target / variant["video_vae_file"]).symlink_to(vvae_src)
        (target / variant["audio_vae_file"]).symlink_to(avae_src)
        try:
            target.rename(root)
        except FileExistsError:
            pass
    return str(root)


def validate_root(root: Path, checkpoint: str = INT8_MODEL_ID) -> None:
    variant = VARIANTS.get(checkpoint)
    if not variant:
        raise ValueError(f"Unsupported H3-Video checkpoint: {checkpoint}")
    required = [
        root / "tokenizer.json",
        root / variant["text_file"],
        root / variant["dit_file"],
        root / variant["lora_dst_file"],
        root / variant["video_vae_file"],
        root / variant["audio_vae_file"],
    ]
    for path in required:
        if not path.is_file():
            raise ValueError(f"Missing MiniMax-H3-Video file: {path.relative_to(root)}")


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
    checkpoint = record.get("checkpoint") or INT8_MODEL_ID
    argv = [
        binary,
        "video-serve",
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
        "--sol-vae",
    ]
    if gpu_count == 2:
        argv.append("--compact")
    elif record.get("low_vram") or force_low_vram:
        argv.append("--low-vram")
    return argv
