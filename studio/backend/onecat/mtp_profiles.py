# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Family MTP defaults for 1Cat-vLLM; checkpoint files determine eligibility."""
import json
import re
from functools import lru_cache
from pathlib import Path

from packaging.version import Version

from . import db, native_rt
from .activation import _runtime_version


@lru_cache(maxsize=64)
def _weight_layout(path, size, mtime_ns):
    if path.suffix == ".json":
        # The Flash-Next NVFP4 tensor index is over 32 MiB.
        if size > 128 * 1024 * 1024:
            return (), False
        weights = json.loads(path.read_bytes())["weight_map"]
    else:
        with path.open("rb") as stream:
            length = int.from_bytes(stream.read(8), "little")
            if not 0 < length <= min(size - 8, 32 * 1024 * 1024):
                return (), False
            weights = {name: path.name for name in json.loads(stream.read(length))}
    if path.name == "consolidated.safetensors.index.json":
        heads = {shard for name, shard in weights.items() if name.startswith("mtp_layers.")}
        return tuple(heads), any(name.startswith("layers.0.") for name in weights)
    heads = {shard for name, shard in weights.items() if name.startswith(("mtp.", "model.mtp."))}
    body = any(".layers.0." in name and "mtp." not in name for name in weights)
    return tuple(heads), body


def family_mtp(runtime, path, repo=None):
    is_native = native_rt.is_native(runtime)
    if is_native:
        folder = Path(path).expanduser()
        try:
            if not runtime.get("validated"):
                return None
            if native_rt.config_path(folder).name == "params.json":
                config = native_rt.read_config(folder / "params.json")
                index = folder / "consolidated.safetensors.index.json"
                stat = index.stat()
                shards, body = _weight_layout(index, stat.st_size, stat.st_mtime_ns)
                if (
                    body
                    and shards
                    and config.get("mtp", {}).get("depth") == 3
                    and all(Path(s).name == s and (folder / s).is_file() for s in shards)
                ):
                    return {"method": "mtp", "num_speculative_tokens": 3}
                return None
        except (OSError, KeyError, TypeError, ValueError, AttributeError):
            return None
    else:
        distributions = (runtime.get("capabilities") or {}).get("distributions") or {}
        if distributions and "1cat-vllm" not in distributions:
            return None
        if not runtime.get("validated") or _runtime_version(runtime) < Version("1.5.4"):
            return None
    folder = Path(path).expanduser()
    try:
        config = json.loads((folder / "config.json").read_bytes())
        text = config.get("text_config", config)
        model_type = str(text.get("model_type") or config.get("model_type") or "").lower()
        # Inkling-2 Loop uses DSpark speculative decoding rather than MTP.
        if model_type in {"inkling2", "inkling2_loop", "inkling2_loop_text"}:
            return None
        mtp_layers = text.get("mtp_num_hidden_layers") or text.get("num_nextn_predict_layers") or 0
        if not mtp_layers:
            return None
        flash = model_type in {"qwen4_exp", "qwen4_exp_text"}
        qwen4_moe = model_type in {"qwen4_moe", "qwen4_moe_text"}
        supported_arch = flash or qwen4_moe or model_type in {
            "qwen3_5",
            "qwen3_5_text",
            "qwen3_5_moe",
            "qwen3_5_moe_text",
            "qwen3_next",
            "qwen3_next_text",
            "deepseek_v3",
            "glm4_moe",
        }
        if not supported_arch:
            return None
        index = folder / "model.safetensors.index.json"
        if not index.is_file():
            index = folder / "model.safetensors"
        if not index.is_file():
            return None
        stat = index.stat()
        shards, body = _weight_layout(index, stat.st_size, stat.st_mtime_ns)
        if not body:
            return None
        has_mtp_files = bool(shards) and all(
            Path(name).name == name and (folder / name).is_file() for name in shards
        )
        if not has_mtp_files:
            # Also check standalone mtp.safetensors if split out of the main index
            standalone = folder / "mtp.safetensors"
            if standalone.is_file():
                s_stat = standalone.stat()
                s_heads, _ = _weight_layout(standalone, s_stat.st_size, s_stat.st_mtime_ns)
                has_mtp_files = bool(s_heads)
        if not has_mtp_files:
            return None
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return None
    if is_native:
        return {"method": "mtp", "num_speculative_tokens": 5 if flash else 4, "dynamic": True}
    if flash:
        return {"method": "mtp", "num_speculative_tokens": 5, "draft_sample_method": "greedy",
                "sampling_policy": {"adaptive_mtp": "on", "adaptive_mtp_min_k": 2}}
    if qwen4_moe:
        return {
            "method": "mtp",
            "num_speculative_tokens": 4,
            "draft_sample_method": "greedy",
            "attention_backend": "FLASH_ATTN_V100",
            "use_local_argmax_reduction": True,
        }
    return {"method": "mtp", "num_speculative_tokens": 4}
