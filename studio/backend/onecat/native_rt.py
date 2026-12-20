# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Studio adapter for the native 1CatRT checkpoints in the catalog."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from .schemas import Profile

MODEL_TYPES = ("mistral5", "muse_glimmer")


def is_native(runtime: dict) -> bool:
    return (runtime.get("capabilities") or {}).get("runtime_kind") == "1catrt"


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
            raise ValueError("Cannot run 1CatRT: " + result.stderr[-600:])
        return result.stdout

    version = re.fullmatch(r"onecat (2\.\S+)", run("--version").strip())
    flags = set(re.findall(r"--[a-z][a-z0-9-]*", run("serve", "--help")))
    required = {
        "--model",
        "--served-name",
        "--host",
        "--port",
        "--tp",
        "--kv-codec",
        "--max-context",
        "--max-concurrency",
        "--prefill-chunk",
        "--gpu-memory-util",
        "--api-key",
        "--mtp-steps",
        "--dflash2-dir",
        "--no-cudagraph",
    }
    if not version or not required <= flags:
        raise ValueError("Requires a 1CatRT v2 onecat executable with native serve support")
    return {
        "runtime_kind": "1catrt",
        "distribution_version": version[1],
        "serve_flags": sorted(flags),
        "studio_bridge": {"preflight_admission": False},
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
    # 1CatRT handles the catalog's parsers, tokenizer, vision and quantization itself.
    codecs = {
        "auto": "fp8_e4m3",
        "float16": "fp16",
        "fp16": "fp16",
        "fp8": "fp8_e4m3",
        "fp8_e4m3": "fp8_e4m3",
        "int8_per_token_head": "int8",
    }
    if p.kv_cache_dtype not in codecs:
        raise ValueError("Unsupported 1CatRT KV codec")
    if p.extra_args:
        raise ValueError("1CatRT catalog presets do not accept vLLM extra arguments")
    if p.tensor_parallel_size not in (1, 2, 4, 8):
        raise ValueError("1CatRT requires TP 1, 2, 4 or 8")
    spec = p.speculative_config or {}
    command = [
        runtime["python_path"],
        "serve",
        "--model",
        p.model_path,
        "--served-name",
        p.served_model_name,
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--tp",
        str(p.tensor_parallel_size),
        "--kv-codec",
        codecs[p.kv_cache_dtype],
        "--max-context",
        str(p.max_model_len),
        "--max-concurrency",
        str(p.max_num_seqs),
        "--prefill-chunk",
        str(p.max_num_batched_tokens),
        "--gpu-memory-util",
        str(p.gpu_memory_utilization),
        "--mtp-steps",
        str(spec.get("num_speculative_tokens", 0)),
    ]
    if spec.get("method") == "dflash":
        command += ["--dflash2-dir", spec["model"]]
    if p.enforce_eager:
        command.append("--no-cudagraph")
    if api_key:
        command.append("--api-key=" + api_key)
    return command
