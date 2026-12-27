# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Studio adapter for the native 1CatRT checkpoints in the catalog."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from .schemas import Profile

MODEL_TYPES = ("mistral5", "muse_glimmer")


def is_native(runtime: dict | None) -> bool:
    if not isinstance(runtime, dict):
        return False
    if runtime.get("kind") == "native_v2":
        return True
    caps = runtime.get("capabilities")
    return isinstance(caps, dict) and caps.get("runtime_kind") in {"1catrt", "native_v2"}


def inspect_cli(binary: Path, cwd: str | None, env: dict) -> dict:
    """Check the installed executable's CLI contract, independent of the Python wheels."""

    def run(*args):
        result = subprocess.run(
            [str(binary), *args],
            cwd=cwd or None,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if result.returncode:
            raise ValueError("Cannot run 1CatRT: " + (result.stderr or result.stdout)[-600:])
        return result.stdout

    version = re.fullmatch(r"onecat (2\.\S+)", run("--version").strip())
    flags = set(re.findall(r"(?<![\w-])--[a-zA-Z0-9][\w.-]*", run("serve", "--help")))
    required = {
        "--model",
        "--host",
        "--port",
        "--tp",
        "--kv-codec",
        "--max-context",
        "--api-key",
        "--no-cudagraph",
    }
    has_served_name = "--served-name" in flags or "--served-model-name" in flags
    if not version or not required <= flags or not has_served_name:
        raise ValueError("Requires a 1CatRT v2 onecat executable with native serve support")
    image_serve_flags: list[str] = []
    try:
        img_res = subprocess.run(
            [str(binary), "image-serve", "--help"],
            cwd=cwd or None,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if img_res.returncode == 0:
            found = set(re.findall(r"(?<![\w-])--[a-zA-Z0-9][\w.-]*", img_res.stdout))
            if {"--model", "--host", "--port"} <= found:
                image_serve_flags = sorted(found)
    except (OSError, subprocess.TimeoutExpired):
        pass
    video_serve_flags: list[str] = []
    try:
        vid_res = subprocess.run(
            [str(binary), "video-serve", "--help"],
            cwd=cwd or None,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if vid_res.returncode == 0:
            found = set(re.findall(r"(?<![\w-])--[a-zA-Z0-9][\w.-]*", vid_res.stdout))
            if {"--model", "--host", "--port"} <= found:
                video_serve_flags = sorted(found)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return {
        "runtime_kind": "native_v2",
        "engine_version": version[1],
        "distribution_version": version[1],
        "vllm_version": f"1CatRT {version[1]}",
        "serve_flags": sorted(flags),
        "h3_image_serve": bool(image_serve_flags),
        "image_serve_flags": image_serve_flags,
        "h3_video_serve": bool(video_serve_flags),
        "video_serve_flags": video_serve_flags,
        "studio_bridge": {
            "schema_version": "1cat-studio-bridge/v1",
            "native_v2": True,
            "zero_env_auto_profile": True,
            "preflight_admission": True,
            "status_endpoint": "/v1/1cat/status",
            "acceleration_endpoint": "/v1/sm70/acceleration",
            "protocols": [
                "openai_chat",
                "openai_completions",
                "openai_responses",
                "anthropic_messages",
                "embeddings",
            ],
        },
    }


def config_path(folder: Path) -> Path:
    """Prefer the standard config. Only Mistral's Tekken layout may use params.json."""
    standard = folder / "config.json"
    if not standard.is_file() and (folder / "tekken.json").is_file():
        return folder / "params.json"
    return standard


def read_config(path: Path) -> dict:
    if path.stat().st_size > 10 * 1024 * 1024:
        raise ValueError("Model configuration is unexpectedly large")
    config = json.loads(path.read_bytes())
    if not isinstance(config, dict):
        raise ValueError("Expected a JSON object in the model configuration")  # noqa: TRY004 - invalid file content
    if path.name == "params.json":
        if not (
            config.get("hybrid_layer_pattern")
            and all(isinstance(config.get(k), dict) for k in ("gdp", "dsa", "moe"))
        ):
            raise ValueError("Unsupported params.json, expected a Mistral 5 checkpoint")
        config.update(
            model_type="mistral5",
            architectures=["Mistral5ForConditionalGeneration"],
            quantization_config={
                "quant_method": config["moe"].get("experts_fake_quant", "unknown")
            },
        )
    return config


def serve_args(p: Profile, runtime: dict, port: int, api_key: str | None) -> list[str]:
    """Build native 1CatRT `onecat serve` argv via the unified V2 command builder."""
    from .engine import _build_native_v2_argv

    return _build_native_v2_argv(p, runtime, port, api_key)
