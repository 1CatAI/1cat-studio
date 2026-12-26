# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Fast, hardware-aware VRAM estimator for model cards and live profile tuning."""

from __future__ import annotations

import json
import math
import time
from functools import lru_cache
from pathlib import Path

import psutil

from . import db, gpu, native_rt

# Known catalog architecture KV dimensions for models not yet downloaded locally.
# Format: (full_attn_layers, linear_layers, num_kv_heads, head_dim, mamba_mb_per_seq_total)
_CATALOG_KV_SPECS: dict[str, tuple[int, int, int, int, float]] = {
    # Mistral 5 has 8 DSA layers and 32 GDP states. Muse's 39 sliding
    # layers retain a fixed-size ring, separate from its 13 full layers.
    "mistralai/NemoChonk-Nano-95B-A7B-Preview": (8, 32, 1, 256, 26.0),
    "meta-models/Muse-Glimmer-1.5-30B": (13, 0, 2, 128, 0.0),
    "meta-models/Muse-Glimmer-1.5-30B-NVFP4": (13, 0, 2, 128, 0.0),
    # Qwen3.8-27B & Loop
    "unsloth/Qwen3.8-27B-NVFP4": (16, 48, 4, 256, 72.0),
    "thinkingmachines/Inkling-2-Mini": (24, 0, 8, 128, 32.0),
    "QUASAR-QAT/Qwen3.8-27B-QUASAR-NVFP4": (16, 48, 4, 256, 72.0),
    "Qwen/Qwen3.8-27B-FP8": (16, 48, 4, 256, 72.0),
    "cyankiwi/Qwen3.8-27B-AWQ-INT4": (16, 48, 4, 256, 72.0),
    "local-inference-lab/Qwen3.8-27B-NVFP4-QAD": (16, 48, 4, 256, 72.0),
    "KenDual3090tiNvlink/Qwen3.8-27B-INT8-W8A16-MTP": (16, 48, 4, 256, 72.0),
    "RadixArk/DaisyRose-27B-NVFP4": (16, 48, 4, 256, 72.0),
    "ProCreations/grug-v1.1-qwen-3.8-27b-mtp-awq-int4": (16, 48, 4, 256, 72.0),
    # Gemma 4 (5 full global attn + 25 sliding-1024 for 26B-A4B; 10 full + 50 sliding-1024 for 31B)
    "cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit": (5, 0, 2, 512, 200.0),
    "google/gemma-4-31B-it-qat-w4a16-ct": (10, 0, 4, 512, 400.0),
    "cyankiwi/gemma-4-31B-it-AWQ-4bit": (10, 0, 4, 512, 400.0),
    "cyankiwi/gemma-4-31B-it-AWQ-8bit": (10, 0, 4, 512, 400.0),
    "nv-community/Gemma-4-31B-IT-NVFP4": (10, 0, 4, 512, 400.0),
    # Qwen3.5 / 3.6-35B-A3B
    "Qwen/Qwen3.6-35B-A3B-FP8": (10, 30, 2, 256, 45.0),
    "cyankiwi/Qwen3.5-35B-A3B-AWQ-8bit": (10, 30, 2, 256, 45.0),
    "QuantTrio/Qwen3.6-35B-A3B-AWQ": (10, 30, 2, 256, 45.0),
    "unsloth/Qwen3.6-35B-A3B-NVFP4": (10, 30, 2, 256, 45.0),
    "Qwen/Qwen3.5-35B-A3B-GPTQ-Int4": (10, 30, 2, 256, 45.0),
    "Ex0bit/Qwen3.6-35B-A3B-PRISM-NVFP4": (10, 30, 2, 256, 45.0),
    # Qwen3.5 / 3.6-27B
    "Qwen/Qwen3.6-27B-FP8": (16, 48, 4, 256, 72.0),
    "QuantTrio/Qwen3.6-27B-AWQ": (16, 48, 4, 256, 72.0),
    "unsloth/Qwen3.6-27B-NVFP4": (16, 48, 4, 256, 72.0),
    "cyankiwi/Qwen3.6-27B-AWQ-BF16-INT8": (16, 48, 4, 256, 72.0),
    "tclf90/Qwen3.5-27B-Claude-4.6-Opus-Reasoning-Distilled-v2-AWQ": (16, 48, 4, 256, 72.0),
    "groxaxo/Qwen3.6-27B-OBLITERATED-GPTQ-Pro-selective-4bit-g128": (16, 48, 4, 256, 72.0),
    # Qwen4-35B-A3B (10 full QSA + 30 GDN linear, 2 KV heads, head_dim 256, fp32 SSM ~120 MB/seq total)
    "RadixArk/Qwen4-35B-A3B-NVFP4": (10, 30, 2, 256, 120.0),
    "Qwen/Qwen4-35B-A3B-FP8": (10, 30, 2, 256, 120.0),
    # Qwen3.8-Flash-Next
    "Qwen/Qwen3.8-Flash-Next-FP8": (12, 36, 2, 256, 0.0),
    "RadixArk/Qwen3.8-Flash-Next-NVFP4": (12, 36, 2, 256, 0.0),
    "cyankiwi/Qwen3.8-Flash-Next-AWQ-INT4": (12, 36, 2, 256, 0.0),
    "ukisai/Swift-1.5-Qwen3.8-Flash-Next-W4A16-AWQ": (12, 36, 2, 256, 0.0),
    "dealignai/Qwen3.8-Flash-Next-CYBERSECURITY-NVFP4": (12, 36, 2, 256, 0.0),
    # Flagships & Classic W8A16
    "LibertAIDAI/GLM-5.3-Flash-NVFP4": (40, 0, 2, 256, 0.0),
    "QuantTrio/Qwen3.5-122B-A10B-AWQ": (12, 36, 2, 256, 64.0),
    "okwinds/Qwen3-30B-A3B-Instruct-2507-Int8-W8A16": (48, 0, 4, 128, 0.0),
    "okwinds/Qwen3-Coder-30B-A3B-Instruct-Int8-W8A16": (48, 0, 4, 128, 0.0),
    "okwinds/Qwen3-32B-Int8-W8A16": (64, 0, 8, 128, 0.0),
    "okwinds/Qwen3-14B-Int8-W8A16": (40, 0, 8, 128, 0.0),
    "okwinds/DeepSeek-R1-Distill-Qwen-14B-Int8-W8A16": (48, 0, 8, 128, 0.0),
}

# Host-resident / disk-mmap PLE N-gram embedding table bytes excluded from GPU VRAM.
# 1Cat-vLLM keeps these lookup tables on host RAM or disk mmap instead of GPU HBM.
_CATALOG_PLE_OFFLOAD_BYTES: dict[str, int] = {
    # 10,000,000 * 2048 FP8 + scales (128 shards, measured 20.523 GB = 19.11 GiB)
    "RadixArk/Qwen4-35B-A3B-NVFP4": 20_523_000_000,
    "Qwen/Qwen4-35B-A3B-FP8": 20_523_000_000,
    # 12,500,000 * 4096 FP8 PLE N-gram table (~47.69 GiB)
    "Qwen/Qwen3.8-Flash-Next-FP8": 51_201_395_000,
    "RadixArk/Qwen3.8-Flash-Next-NVFP4": 51_201_395_000,
    "dealignai/Qwen3.8-Flash-Next-CYBERSECURITY-NVFP4": 51_201_395_000,
    # 12,500,000 * 4096 BF16 PLE N-gram table (~95.37 GiB)
    "cyankiwi/Qwen3.8-Flash-Next-AWQ-INT4": 102_400_000_000,
    "ukisai/Swift-1.5-Qwen3.8-Flash-Next-W4A16-AWQ": 102_400_000_000,
}

_GIB = 1024**3

# Muse-Glimmer vision tower dimensions from the published checkpoint config
# (vision_config + out_hidden_size/projector_hidden_size). Used for catalog
# models not yet downloaded locally; local imports parse their own config.json.
_MUSE_VISION_CONFIG: dict[str, dict] = {
    "meta-models/Muse-Glimmer-1.5-30B": {
        "hidden": 1536,
        "intermediate": 8960,
        "layers": 50,
        "patch": 14,
        "merge": 2,
        "out_hidden": 6144,
        "projector": 4096,
        "text_hidden": 6656,
    },
    "meta-models/Muse-Glimmer-1.5-30B-NVFP4": {
        "hidden": 1536,
        "intermediate": 8960,
        "layers": 50,
        "patch": 14,
        "merge": 2,
        "out_hidden": 6144,
        "projector": 4096,
        "text_hidden": 6656,
    },
}


def _vision_config_from_cfg(cfg: dict) -> dict | None:
    """Normalize a checkpoint config's vision_config into estimator dimensions."""
    vision = cfg.get("vision_config")
    if not isinstance(vision, dict):
        return None
    text = cfg.get("text_config") if isinstance(cfg.get("text_config"), dict) else cfg
    hidden = int(vision.get("hidden_size") or 0)
    layers = int(vision.get("num_hidden_layers") or 0)
    if not hidden or not layers:
        return None
    return {
        "hidden": hidden,
        "intermediate": int(vision.get("intermediate_size") or hidden * 4),
        "layers": layers,
        "patch": int(vision.get("patch_size") or 14),
        "merge": int(vision.get("merge_size") or 2),
        "out_hidden": int(cfg.get("out_hidden_size") or text.get("hidden_size") or hidden),
        "projector": int(cfg.get("projector_hidden_size") or cfg.get("out_hidden_size") or hidden),
        "text_hidden": int(text.get("hidden_size") or hidden),
    }


def _vision_vram_gib(vision: dict, tp: int, max_image_tokens: int = 4096) -> tuple[float, float]:
    """Return (weights GiB, scratch GiB) per rank for the FP16 vision sidecar.

    Mirrors upstream 1CatRT PR #2001's per-rank pack: QKV/MLP tensors are
    TP-sharded, adapter/projection/patch/pos tables are replicated, and the
    workspace holds one image batch at the runtime's 4096-token cap. A 64 MiB
    headroom covers the allocator rounding.
    """
    tp = max(1, int(tp))
    hidden = int(vision["hidden"])
    intermediate = int(vision["intermediate"])
    layers = int(vision["layers"])
    patch = int(vision.get("patch") or 14)
    merge = max(1, int(vision.get("merge") or 2))
    out_hidden = int(vision.get("out_hidden") or hidden)
    projector = int(vision.get("projector") or out_hidden)
    local_hidden = max(1, hidden // tp)
    local_intermediate = max(1, intermediate // tp)
    per_layer = (
        3 * local_hidden * hidden
        + local_hidden * hidden
        + local_intermediate * hidden
        + hidden * local_intermediate
    )
    replicated = (
        projector * out_hidden
        + projector * projector
        + int(vision.get("text_hidden") or hidden) * projector
        + hidden * 3 * patch * patch
        + 32 * 32 * hidden
    )
    weights_gib = (per_layer * layers + replicated) * 2 / _GIB
    rows = max(1, int(max_image_tokens)) * merge * merge
    scratch_bytes = rows * 2 * (4 * hidden + intermediate + projector) + 64 * 1024 * 1024
    return weights_gib, scratch_bytes / _GIB


def _ple_elem_bytes_from_config(cfg: dict) -> float:
    """Return bytes per element for PLE N-gram embedding weights based on quantization_config."""
    qc = cfg.get("quantization_config")
    if not isinstance(qc, dict):
        return 2.0
    groups = qc.get("config_groups")
    if isinstance(groups, dict):
        for group in groups.values():
            if not isinstance(group, dict):
                continue
            targets = group.get("targets") or []
            if any(
                any(tok in str(t).lower() for tok in ("ngram", "ple_embedding", ".ple."))
                for t in targets
            ):
                weights = group.get("weights") or {}
                bits = int(weights.get("num_bits") or 16)
                if bits <= 4:
                    return 0.5625
                if bits <= 8:
                    return 1.0021
                return 2.0
    ignore = [str(x).lower() for x in (qc.get("ignore") or [])]
    if any("ngram" in x or "ple" in x for x in ignore):
        return 2.0
    qmethod = str(qc.get("quant_method") or qc.get("quant_algo") or "").lower()
    if "fp8" in qmethod:
        return 1.0021
    return 2.0


def _ple_bytes_from_safetensors(folder: Path) -> int:
    """Measure exact PLE/N-gram tensor bytes from safetensors index + file headers (<2ms)."""
    import struct

    def _header_ple_bytes(st_path: Path, keys: set[str] | None = None) -> int:
        try:
            with st_path.open("rb") as f:
                raw_len = f.read(8)
                if len(raw_len) < 8:
                    return 0
                hdr_len = struct.unpack("<Q", raw_len)[0]
                if hdr_len <= 0 or hdr_len > 64 * 1024 * 1024:
                    return 0
                hdr = json.loads(f.read(hdr_len).decode("utf-8"))
        except (OSError, ValueError, struct.error):
            return 0
        total = 0
        for name, meta in hdr.items():
            if name == "__metadata__" or not isinstance(meta, dict):
                continue
            if keys is not None and name not in keys:
                continue
            low = name.lower()
            if keys is None and not (".ple." in low or "ple_embedding" in low or "ngram" in low):
                continue
            offsets = meta.get("data_offsets")
            if isinstance(offsets, list) and len(offsets) == 2:
                span = int(offsets[1]) - int(offsets[0])
                if span > 0:
                    total += span
        return total

    index_file = folder / "model.safetensors.index.json"
    if index_file.is_file():
        try:
            weight_map = (json.loads(index_file.read_bytes()) or {}).get("weight_map") or {}
        except (OSError, ValueError):
            weight_map = {}
        if isinstance(weight_map, dict):
            by_file: dict[str, set[str]] = {}
            for tensor_name, shard in weight_map.items():
                low = str(tensor_name).lower()
                if ".ple." in low or "ple_embedding" in low or "ngram" in low:
                    by_file.setdefault(str(shard), set()).add(str(tensor_name))
            if by_file:
                total = 0
                for shard, keys in by_file.items():
                    total += _header_ple_bytes(folder / shard, keys)
                if total > 0:
                    return total
    single = folder / "model.safetensors"
    if single.is_file():
        return _header_ple_bytes(single)
    return 0


def _estimate_local_ple_offload_bytes(folder: Path, cfg: dict, total_weight_bytes: int) -> int:
    """Estimate bytes of host-RAM / disk-mmap PLE N-gram weights that do not occupy GPU VRAM."""
    if total_weight_bytes <= 0:
        return 0
    # 1. Dedicated PLE/N-gram shard files (e.g. split PLE shards).
    shard_bytes = 0
    try:
        for child in folder.iterdir():
            if not child.is_file() or child.suffix not in {".safetensors", ".bin"}:
                continue
            lower = child.name.lower()
            if "ngram" in lower or "ple_" in lower or "_ple" in lower:
                shard_bytes += child.stat().st_size
    except OSError:
        shard_bytes = 0
    if shard_bytes > 0:
        return min(shard_bytes, max(0, total_weight_bytes - _GIB))

    # 2. Exact byte measurement from safetensors index + tensor headers (distinguishes FP8 vs BF16 PLE).
    exact_bytes = _ple_bytes_from_safetensors(folder)
    if exact_bytes > 0:
        return min(exact_bytes, max(0, total_weight_bytes - _GIB))

    # 3. Inline PLE/N-gram tables described in config.json fallback.
    text = cfg.get("text_config") if isinstance(cfg.get("text_config"), dict) else cfg
    ngram_vocab = int(text.get("ngram_vocab_size_base") or text.get("ple_vocab_size") or 0)
    ple_dim = int(text.get("ple_embed_dim") or 0)
    if ngram_vocab <= 0 or ple_dim <= 0:
        return 0
    ple_layers = text.get("ple_layer_ids")
    n_tables = len(ple_layers) if isinstance(ple_layers, list) and ple_layers else 1
    elem_bytes = _ple_elem_bytes_from_config(cfg)
    est = int(round(n_tables * ngram_vocab * ple_dim * elem_bytes))
    return min(est, max(0, total_weight_bytes - _GIB))


def catalog_ple_offload_bytes(catalog_id: str | None, files: list[dict] | None = None) -> int:
    """Return offloaded PLE N-gram weight bytes for a catalog entry (0 if none)."""
    if catalog_id and catalog_id in _CATALOG_PLE_OFFLOAD_BYTES:
        return _CATALOG_PLE_OFFLOAD_BYTES[catalog_id]
    if files:
        shard_bytes = sum(
            int(f.get("bytes", 0))
            for f in files
            if any(k in str(f.get("path", "")).lower() for k in ("ngram", "ple_", "_ple"))
            and str(f.get("path", "")).lower().endswith((".safetensors", ".bin"))
        )
        if shard_bytes > 0:
            return shard_bytes
    return 0


@lru_cache(maxsize=64)
def _inspect_local_model_cached(path_str: str, dir_mtime_ns: int, cfg_mtime_ns: int) -> dict:
    """Read weight bytes and attention/Mamba KV dimensions from a local model folder."""
    folder = Path(path_str)
    weight_bytes = 0
    if folder.is_file():
        try:
            weight_bytes = folder.stat().st_size
        except OSError:
            weight_bytes = 0
    else:
        try:
            for child in folder.iterdir():
                if child.is_file() and child.suffix in {".safetensors", ".bin", ".1cw", ".gguf"}:
                    weight_bytes += child.stat().st_size
        except OSError:
            pass

    spec = {
        "weight_bytes": weight_bytes,
        "offloaded_weight_bytes": 0,
        "full_attn_layers": 32,
        "linear_layers": 0,
        "num_kv_heads": 8,
        "head_dim": 128,
        "mamba_bytes_per_seq_total": 0,
        "model_type": None,
        "vision_config": None,
        "source": "heuristic",
    }

    cfg_file = native_rt.config_path(folder)
    if not cfg_file.is_file():
        return spec

    try:
        cfg = native_rt.read_config(cfg_file)
    except (OSError, ValueError):
        return spec
    spec["vision_config"] = _vision_config_from_cfg(cfg)

    if cfg.get("model_type") == "mistral5":
        spec.update(
            full_attn_layers=8, linear_layers=32, num_kv_heads=1, head_dim=256,
            mamba_bytes_per_seq_total=26 * 1024**2, model_type="mistral5", source=cfg_file.name,
        )
        return spec

    text = cfg.get("text_config") if isinstance(cfg.get("text_config"), dict) else cfg
    model_type = str(text.get("model_type") or cfg.get("model_type") or "").lower() or None
    num_layers = int(text.get("num_hidden_layers") or 32)
    num_heads = int(text.get("num_attention_heads") or 32)
    num_kv_heads = int(text.get("num_key_value_heads") or num_heads or 8)
    hidden_size = int(text.get("hidden_size") or 4096)
    head_dim = int(text.get("head_dim") or max(64, hidden_size // max(1, num_heads)))

    layer_types = text.get("layer_types")
    archs = [str(a).lower() for a in (cfg.get("architectures") or [])]
    if any("inkling2loop" in a for a in archs) or (model_type and "inkling" in model_type):
        # Calibrated to 1Cat-vLLM 1.5.5 on 4xV100-16GB:
        # 262144 tokens in fp16 requires ~5.85 GiB/rank KV (~23.4 KB/tok/GPU on TP4 -> 24 effective KV layers).
        full_attn = 24
        linear = 0
        mamba_bytes_total = int(32 * 1024 * 1024)
    elif isinstance(layer_types, list) and layer_types:
        full_attn = sum(
            1
            for lt in layer_types
            if str(lt).lower() in {"full_attention", "qwen_sparse_attention", "attention"}
            or "sparse_attention" in str(lt).lower()
        )
        if full_attn == 0:
            full_attn = sum(1 for lt in layer_types if "sliding" in str(lt).lower())
        linear = max(0, len(layer_types) - full_attn)
        mamba_bytes_total = 0
    elif int(text.get("full_attention_interval") or 0) > 1:
        interval = int(text["full_attention_interval"])
        full_attn = max(1, num_layers // interval)
        linear = max(0, num_layers - full_attn)
        mamba_bytes_total = 0
    else:
        full_attn = num_layers
        linear = 0
        mamba_bytes_total = 0

    if model_type in {"muse_glimmer", "muse_glimmer_text"}:
        linear = 0
    if linear > 0:
        v_heads = int(text.get("linear_num_value_heads") or 32)
        k_dim = int(text.get("linear_key_head_dim") or 128)
        v_dim = int(text.get("linear_value_head_dim") or 128)
        ssm_elem = 4 if model_type in {"qwen4_moe", "qwen4_moe_text", "qwen4_exp", "qwen4_exp_text"} else 2
        mamba_bytes_total = linear * v_heads * k_dim * v_dim * ssm_elem

    indexer_kv_heads = int(text.get("indexer_kv_heads") or 0)
    indexer_head_dim = int(text.get("indexer_head_dim") or 0)
    if indexer_kv_heads <= 0 and model_type in {
        "qwen4_moe",
        "qwen4_moe_text",
        "qwen4_exp",
        "qwen4_exp_text",
    }:
        indexer_kv_heads = 1
        indexer_head_dim = 128

    offloaded_weight_bytes = _estimate_local_ple_offload_bytes(folder, cfg, weight_bytes)

    spec.update(
        {
            "offloaded_weight_bytes": offloaded_weight_bytes,
            "full_attn_layers": max(1, full_attn),
            "linear_layers": max(0, linear),
            "num_kv_heads": max(1, num_kv_heads),
            "head_dim": max(32, head_dim),
            "indexer_kv_heads": max(0, indexer_kv_heads),
            "indexer_head_dim": max(0, indexer_head_dim),
            "mamba_bytes_per_seq_total": mamba_bytes_total,
            "model_type": model_type,
            "source": "config.json",
        }
    )
    return spec


def _local_model_spec(model_path: str | None) -> dict | None:
    if not model_path:
        return None
    folder = Path(model_path).expanduser()
    if folder.is_file() and folder.suffix.lower() == ".gguf":
        try:
            mtime = folder.stat().st_mtime_ns
        except OSError:
            return None
        return _inspect_local_model_cached(str(folder.resolve()), mtime, 0)
    if not folder.is_dir():
        return None
    try:
        dir_mtime = folder.stat().st_mtime_ns
    except OSError:
        return None
    cfg_file = native_rt.config_path(folder)
    cfg_mtime = cfg_file.stat().st_mtime_ns if cfg_file.is_file() else 0
    return _inspect_local_model_cached(str(folder.resolve()), dir_mtime, cfg_mtime)


def _catalog_model_spec(catalog_id: str | None) -> dict | None:
    if not catalog_id:
        return None
    from . import catalog

    item = catalog.entry(catalog_id)
    if not item:
        return None
    weight_bytes = sum(f.get("bytes", 0) for f in item.get("files", []))
    raw_offload = catalog_ple_offload_bytes(catalog_id, item.get("files"))
    offloaded_weight_bytes = min(raw_offload, max(0, weight_bytes - _GIB)) if raw_offload > 0 else 0
    full_attn, linear, kv_heads, head_dim, mamba_mb = _CATALOG_KV_SPECS.get(
        catalog_id, (32, 0, 8, 128, 0.0)
    )
    return {
        "weight_bytes": weight_bytes,
        "offloaded_weight_bytes": offloaded_weight_bytes,
        "full_attn_layers": full_attn,
        "linear_layers": linear,
        "num_kv_heads": kv_heads,
        "head_dim": head_dim,
        "mamba_bytes_per_seq_total": int(mamba_mb * 1024 * 1024),
        "model_type": (item.get("architecture") or "").lower() or None,
        "vision_config": _MUSE_VISION_CONFIG.get(catalog_id),
        "source": "catalog",
    }


def _kv_elem_bytes(kv_cache_dtype: str | None) -> tuple[str, float]:
    norm = str(kv_cache_dtype or "auto").strip().lower()
    if norm in {"tq4", "tq4_nc", "nvfp4", "nvfp4_planar"}:
        return norm, 0.5625
    if "int8" in norm:
        return norm, 1.05
    if "fp8" in norm:
        return norm, 1.0
    return norm or "auto", 2.0


def _effective_kv_dtype(
    kv_cache_dtype: str | None,
    *,
    auto_profile: bool,
    devices: list[dict],
    model_type: str | None,
) -> str:
    norm = str(kv_cache_dtype or "").strip()
    if norm and norm.lower() != "auto":
        return norm
    # 1Cat-vLLM auto_profile selects INT8 per-token/head KV on SM70 (V100) for
    # non-QSA models so 256K context fits cleanly in 16GB/32GB VRAM.
    is_sm70 = bool(devices) and all(d.get("compute_capability") == [7, 0] for d in devices)
    if (
        auto_profile
        and is_sm70
        and model_type not in {
            "qwen4_exp",
            "qwen4_exp_text",
            "qwen4expforconditionalgeneration",
            "qwen4_moe",
            "qwen4_moe_text",
            "qwen4moeforconditionalgeneration",
        }
        and not (model_type and "inkling" in model_type)
    ):
        return "int8_per_token_head"
    return "auto"


def model_ple_offload_bytes(
    model_path: str | None = None,
    catalog_id: str | None = None,
) -> int:
    """Return PLE N-gram table bytes for a local checkpoint or catalog entry (0 if none)."""
    spec = _local_model_spec(model_path) if model_path else None
    if spec and int(spec.get("offloaded_weight_bytes") or 0) > 0:
        return int(spec["offloaded_weight_bytes"])
    if catalog_id:
        return catalog_ple_offload_bytes(catalog_id)
    return 0


_RECLAIMABLE_CACHE: tuple[float, frozenset[int], int] = (0.0, frozenset(), 0)
_RECLAIMABLE_TTL_S = 5.0


def _active_engine_reclaimable_ram_bytes(gpu_uuids: list[str] | set[str] | None = None) -> int:
    """Host RAM currently held by Studio inference instances that will be replaced.

    Only instances overlapping ``gpu_uuids`` will be unloaded on launch; peer
    instances on disjoint GPUs stay resident in host RAM.
    """
    global _RECLAIMABLE_CACHE
    try:
        from . import engine

        pids = engine.owned_pids(gpu_uuids=gpu_uuids)
    except Exception:
        return 0
    if not pids:
        return 0
    pid_key = frozenset(pids)
    now = time.monotonic()
    cached_at, cached_pids, cached_val = _RECLAIMABLE_CACHE
    if cached_pids == pid_key and now - cached_at < _RECLAIMABLE_TTL_S:
        return cached_val
    private_total = 0
    max_shared = 0
    for pid in pids:
        try:
            info = psutil.Process(pid).memory_info()
            rss = int(getattr(info, "rss", 0) or 0)
            shared = int(getattr(info, "shared", 0) or 0)
            private_total += max(0, rss - shared)
            if shared > max_shared:
                max_shared = shared
        except psutil.Error:
            continue
    reclaimable = private_total + max_shared
    _RECLAIMABLE_CACHE = (now, pid_key, reclaimable)
    return reclaimable


def _host_ram_gb(gpu_uuids: list[str] | set[str] | None = None) -> tuple[float, float]:
    """Return (total_gb, available_gb) of physical host RAM, respecting cgroup limits.

    Adds back resident RAM held by Studio's own running inference instances that
    overlap ``gpu_uuids`` so profile estimates match what ``--ple-offload auto``
    will observe after unloading any conflicting instances.
    """
    try:
        vm = psutil.virtual_memory()
        total = int(vm.total)
        avail = int(vm.available)
    except Exception:
        return 0.0, 0.0
    # Respect container cgroup v2/v1 memory caps if smaller than host RAM.
    for limit_path, usage_path in (
        (Path("/sys/fs/cgroup/memory.max"), Path("/sys/fs/cgroup/memory.current")),
        (
            Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"),
            Path("/sys/fs/cgroup/memory/memory.usage_in_bytes"),
        ),
    ):
        try:
            raw_limit = limit_path.read_text().strip()
            if not raw_limit or raw_limit == "max":
                continue
            lim = int(raw_limit)
            if 0 < lim < total:
                total = lim
                usage = int(usage_path.read_text().strip())
                avail = min(avail, max(0, lim - usage))
                break
        except (OSError, ValueError):
            continue
    try:
        reclaimable = (
            _active_engine_reclaimable_ram_bytes(gpu_uuids=gpu_uuids)
            if gpu_uuids is not None
            else _active_engine_reclaimable_ram_bytes()
        )
    except TypeError:
        reclaimable = _active_engine_reclaimable_ram_bytes()
    if reclaimable > 0:
        avail = min(total, avail + reclaimable)
    return round(total / _GIB, 1), round(avail / _GIB, 1)


def _dflash_draft_bytes(
    draft_bytes: int | None = None,
    draft_repo_id: str | None = None,
    catalog_id: str | None = None,
) -> int:
    if draft_bytes and draft_bytes > 0:
        return int(draft_bytes)
    from . import catalog

    repo = draft_repo_id
    if not repo and catalog_id:
        target = catalog.entry(catalog_id) or {}
        repo = target.get("draft_repo_id")
    repo = repo or "incoai/Qwen3.8-27B-DFlash2"
    draft = catalog.entry(repo) or {}
    total = sum(f.get("bytes", 0) for f in draft.get("files", []))
    if total:
        return total
    return int(0.74 * _GIB) if "qwen4" in repo.lower() else int(3.58 * _GIB)


def _format_tokens_short(tokens: int) -> str:
    if tokens >= 1_000_000:
        return f"{tokens / 1_000_000:.1f}M"
    if tokens >= 1024:
        return f"{round(tokens / 1024)}K"
    return str(max(0, tokens))


def _studio_owned_pids(gpu_uuids: list[str] | set[str] | None = None) -> set[int]:
    """Return PIDs belonging to Studio's own managed/attached inference instances."""
    import os
    import psutil

    owned: set[int] = set()
    try:
        from . import engine

        owned.update(engine.owned_pids(gpu_uuids=gpu_uuids))
    except Exception:
        pass
    raw_attach = os.environ.get("ONECAT_STUDIO_ATTACH_PID", "").strip()
    if raw_attach.isdigit():
        pid = int(raw_attach)
        owned.add(pid)
        try:
            proc = psutil.Process(pid)
            for child in proc.children(recursive=True):
                owned.add(child.pid)
        except Exception:
            pass
    return owned


def _external_vram_summary(selected: list[dict]) -> tuple[float, int | None, float]:
    """Compute (max_external_used_gb, bottleneck_gpu_index, min_available_gb) excluding Studio's own engine."""
    if not selected:
        return 0.0, None, 0.0
    selected_uuids = [d["uuid"] for d in selected if d.get("uuid")]
    owned = _studio_owned_pids(gpu_uuids=selected_uuids or None)
    max_ext_gb = 0.0
    bottleneck_idx: int | None = None
    min_avail_gb = float("inf")
    for dev in selected:
        total_gb = max(0.0, float(dev.get("memory_total_mib") or 0) / 1024.0)
        procs = dev.get("processes")
        ext_mib = 0.0
        if isinstance(procs, list):
            for p in procs:
                if not isinstance(p, dict):
                    continue
                pid = p.get("pid")
                if isinstance(pid, int) and pid in owned:
                    continue
                mem = p.get("memory_mib")
                if isinstance(mem, (int, float)) and mem > 0:
                    ext_mib += float(mem)
        elif not owned:
            used_mib = float(dev.get("memory_used_mib") or 0)
            if used_mib > 512.0:
                ext_mib = used_mib
        ext_gb = ext_mib / 1024.0
        avail_gb = max(0.0, total_gb - ext_gb)
        if ext_gb > max_ext_gb:
            max_ext_gb = ext_gb
            bottleneck_idx = dev.get("index")
        if avail_gb < min_avail_gb:
            min_avail_gb = avail_gb
    if min_avail_gb == float("inf"):
        min_avail_gb = 0.0
    return max_ext_gb, bottleneck_idx, min_avail_gb


def estimate_vram(
    *,
    model_path: str | None = None,
    catalog_id: str | None = None,
    weight_bytes: int | None = None,
    devices: list[dict] | None = None,
    gpu_uuids: list[str] | None = None,
    tensor_parallel_size: int | None = None,
    max_model_len: int = 32768,
    max_num_seqs: int = 4,
    kv_cache_dtype: str | None = "auto",
    gpu_memory_utilization: float = 0.80,
    speculative_config: dict | None = None,
    draft_bytes: int | None = None,
    draft_repo_id: str | None = None,
    ple_offload: str = "auto",
    auto_profile: bool = False,
    include_external_usage: bool = True,
    vision_enabled: bool = False,
    max_images: int = 4,
) -> dict:
    """Compute a per-GPU and total VRAM estimate for a model + launch configuration."""
    all_gpus = devices if devices is not None else gpu.snapshot().get("gpus", [])
    if gpu_uuids:
        by_uuid = {d["uuid"]: d for d in all_gpus if d.get("uuid")}
        selected = [by_uuid[u] for u in gpu_uuids if u in by_uuid]
    else:
        selected = list(all_gpus)

    tp = int(tensor_parallel_size or len(selected) or 1)
    tp = max(1, tp)
    if selected and len(selected) > tp:
        selected = selected[:tp]

    if selected:
        vram_gbs = [max(0.0, float(d.get("memory_total_mib") or 0) / 1024.0) for d in selected]
        min_gpu_gb = min(vram_gbs) if vram_gbs else 0.0
        total_gpu_gb = sum(vram_gbs)
        gpu_count = len(selected)
    else:
        min_gpu_gb = 0.0
        total_gpu_gb = 0.0
        gpu_count = tp

    spec = _local_model_spec(model_path) or _catalog_model_spec(catalog_id) or {
        "weight_bytes": int(weight_bytes or 0),
        "full_attn_layers": 32,
        "linear_layers": 0,
        "num_kv_heads": 8,
        "head_dim": 128,
        "mamba_bytes_per_seq_total": 0,
        "model_type": None,
        "source": "fallback",
    }
    if weight_bytes and not spec.get("weight_bytes"):
        spec = {**spec, "weight_bytes": int(weight_bytes)}

    # Fall back to registered DB model size_bytes if folder had no safetensors directly
    if not spec.get("weight_bytes") and model_path:
        resolved = str(Path(model_path).expanduser().resolve())
        rec = next((m for m in db.all_records("models") if m.get("path") == resolved), None)
        if rec and rec.get("size_bytes"):
            spec = {**spec, "weight_bytes": int(rec["size_bytes"])}

    raw_weight_bytes = int(spec.get("weight_bytes") or 0)
    offloaded_weight_bytes = int(spec.get("offloaded_weight_bytes") or 0)
    if offloaded_weight_bytes <= 0 and catalog_id:
        raw_offload = catalog_ple_offload_bytes(catalog_id)
        if raw_offload > 0 and raw_weight_bytes > _GIB:
            offloaded_weight_bytes = min(raw_offload, raw_weight_bytes - _GIB)
    gpu_weight_bytes = max(0, raw_weight_bytes - offloaded_weight_bytes)
    weights_total_gb = float(gpu_weight_bytes) / _GIB
    offloaded_weights_gb = float(offloaded_weight_bytes) / _GIB
    weights_per_gpu_gb = weights_total_gb / tp
    # Inkling-2-Mini Loop replicates vision encoder / non-TP buffers + built-in DSpark7 mtp.safetensors (~6.73 GiB/rank on TP4).
    is_inkling_loop = bool(
        (catalog_id and "inkling" in catalog_id.lower())
        or (spec.get("model_type") and "inkling" in str(spec.get("model_type")).lower())
    )
    if is_inkling_loop and tp >= 2:
        weights_per_gpu_gb += 2.00
    # Qwen4 PLE/MoE replicates non-TP weights (vision tower / norms / routers / NVFP4 scale pads; calibrated ~0.90 GiB/rank on TP4).
    if offloaded_weight_bytes > 0 and tp >= 2:
        weights_per_gpu_gb += 0.90

    spec_method = str((speculative_config or {}).get("method") or "").lower()
    if spec_method == "dflash":
        inferred_draft_repo = draft_repo_id
        if not inferred_draft_repo and spec.get("model_type") in {"qwen4_moe", "qwen4_moe_text"}:
            inferred_draft_repo = "RadixArk/Qwen4-35B-A3B-DFlash2"
        draft_total_gb = _dflash_draft_bytes(
            draft_bytes, draft_repo_id=inferred_draft_repo, catalog_id=catalog_id
        ) / _GIB
        draft_per_gpu_gb = draft_total_gb / tp
    else:
        draft_total_gb = 0.0
        draft_per_gpu_gb = 0.0

    # Calibrated to 1Cat-vLLM preflight_estimate (2.20 GiB/rank for TP>=2 with NCCL + CUDA graphs; 1.60 GiB for TP=1).
    runtime_overhead_gb = 1.60 if tp == 1 else 2.20
    if spec_method == "mtp":
        runtime_overhead_gb += 0.15

    effective_kv = _effective_kv_dtype(
        kv_cache_dtype,
        auto_profile=auto_profile,
        devices=selected,
        model_type=spec.get("model_type"),
    )
    _, kv_elem = _kv_elem_bytes(effective_kv)

    # GQA TP sharding: vLLM replicates KV heads when tp > num_kv_heads, so floor is 1 head/rank.
    kv_heads_per_gpu = max(1, math.ceil(spec["num_kv_heads"] / tp))
    kv_bytes_per_tok_gpu = spec["full_attn_layers"] * 2 * kv_heads_per_gpu * spec["head_dim"] * kv_elem
    # QSA indexer K-cache per full-attention layer (always FP16, replicated per rank).
    idx_heads = int(spec.get("indexer_kv_heads") or 0)
    idx_dim = int(spec.get("indexer_head_dim") or 0)
    if idx_heads <= 0 and spec.get("model_type") in {
        "qwen4_moe",
        "qwen4_moe_text",
        "qwen4moeforconditionalgeneration",
        "qwen4_exp",
        "qwen4_exp_text",
        "qwen4expforconditionalgeneration",
    }:
        idx_heads = 1
        idx_dim = 128
    if idx_heads > 0 and idx_dim > 0:
        kv_bytes_per_tok_gpu += spec["full_attn_layers"] * idx_heads * idx_dim * 2.0
    model_type = spec.get("model_type")
    muse = model_type in {"muse_glimmer", "muse_glimmer_text", "museglimmerforconditionalgeneration"}
    if model_type in {"mistral5", "mistral5forconditionalgeneration"}:
        # The MQA cache, FP8 index (128 + two FP32 scales) and optional FP16 MTP
        # cache are sharded across DCP ranks. See 1CatRT compute_mistral5_kv_block_bytes.
        main_kv = spec["full_attn_layers"] * (2 * spec["head_dim"] * kv_elem + 136)
        mtp_kv = 2 * spec["head_dim"] * 2 + 136 if spec_method == "mtp" else 0
        kv_bytes_per_tok_gpu = (main_kv + mtp_kv) / tp
    if spec_method == "dflash":
        draft_heads = max(1, 8 // tp) if muse else 1
        kv_bytes_per_tok_gpu += 5 * 2 * draft_heads * 128 * 2.0

    seqs = max(1, int(max_num_seqs or 1))
    ctx = max(512, int(max_model_len or 32768))
    util = max(0.3, min(0.98, float(gpu_memory_utilization or 0.80)))

    # Hybrid linear-attention / Mamba recurrent state scales with concurrency.
    mamba_per_gpu_gb = 0.0
    if spec["mamba_bytes_per_seq_total"] > 0:
        mamba_per_gpu_gb = (spec["mamba_bytes_per_seq_total"] / tp) * seqs * 1.25 / _GIB

    if muse:
        runtime_overhead_gb += 39 * 2048 * 2 * kv_heads_per_gpu * 128 * kv_elem * seqs / _GIB
    # Vision sidecar (upstream PR #2001): FP16 vision weights + workspace are
    # resident alongside the text weights; the runtime deducts them from KV.
    vision_vram_gb = 0.0
    vision_estimate_approx = False
    if vision_enabled:
        vision_cfg = spec.get("vision_config")
        if not vision_cfg and muse:
            # Config unreadable (e.g. .1cw pack): fall back to the published
            # checkpoint dimensions and flag the estimate as approximate.
            vision_cfg = _MUSE_VISION_CONFIG.get(str(catalog_id or ""))
            vision_estimate_approx = True
        if vision_cfg:
            vision_weights, vision_scratch = _vision_vram_gib(vision_cfg, tp)
            vision_vram_gb = vision_weights + vision_scratch
    static_per_gpu_gb = (
        weights_per_gpu_gb + draft_per_gpu_gb + runtime_overhead_gb + mamba_per_gpu_gb + vision_vram_gb
    )
    budget_per_gpu_gb = min_gpu_gb * util if min_gpu_gb > 0 else 0.0
    kv_pool_per_gpu_gb = max(0.0, budget_per_gpu_gb - static_per_gpu_gb)

    kv_one_seq_per_gpu_gb = (ctx * kv_bytes_per_tok_gpu) / _GIB
    estimated_max_kv_tokens = (
        int((kv_pool_per_gpu_gb * _GIB) / kv_bytes_per_tok_gpu)
        if kv_bytes_per_tok_gpu > 0 and kv_pool_per_gpu_gb > 0
        else 0
    )
    full_context_slots = (estimated_max_kv_tokens / ctx) if ctx > 0 else 0.0
    min_required_per_gpu_gb = static_per_gpu_gb + kv_one_seq_per_gpu_gb
    # Actual VRAM reserved at runtime by vLLM (~budget_per_gpu_gb when it fits).
    estimated_allocated_per_gpu_gb = (
        min(min_gpu_gb, max(static_per_gpu_gb, budget_per_gpu_gb))
        if min_gpu_gb > 0
        else min_required_per_gpu_gb
    )

    advice_zh = ""
    advice_en = ""
    if min_gpu_gb <= 0:
        status = "unknown"
        advice_zh = "未检测到可用 GPU 显存信息。"
        advice_en = "No GPU memory information detected."
    elif static_per_gpu_gb >= budget_per_gpu_gb:
        status = "overflow"
        if static_per_gpu_gb >= min_gpu_gb:
            advice_zh = (
                f"仅模型权重与运行开销即需 {static_per_gpu_gb:.1f} GB/卡，超过单卡显存 {min_gpu_gb:.0f} GB；"
                "建议增加显卡数量或选择更小量化版本。"
            )
            advice_en = (
                f"Weights + runtime alone need {static_per_gpu_gb:.1f} GB/GPU (> {min_gpu_gb:.0f} GB); "
                "use more GPUs or a smaller quantization."
            )
        else:
            advice_zh = (
                f"权重与运行开销约 {static_per_gpu_gb:.1f} GB/卡，已超过当前 {int(util * 100)}% 显存上限（{budget_per_gpu_gb:.1f} GB/卡）；"
                "请调高显存上限或增加显卡。"
            )
            advice_en = (
                f"Weights + runtime (~{static_per_gpu_gb:.1f} GB/GPU) exceed the {int(util * 100)}% limit ({budget_per_gpu_gb:.1f} GB/GPU); "
                "raise GPU memory utilization or add GPUs."
            )
    elif estimated_max_kv_tokens < ctx:
        status = "overflow"
        max_ctx_label = _format_tokens_short(estimated_max_kv_tokens)
        advice_zh = (
            f"剩余 KV 显存（{kv_pool_per_gpu_gb:.1f} GB/卡）仅够约 {max_ctx_label} tokens，低于当前设置的 {_format_tokens_short(ctx)} 上下文；"
            + (
                "建议开启 INT8/FP8 KV Cache 或调低最大上下文。"
                if kv_elem > 1.2
                else "建议调低最大上下文、提高显存上限或增加显卡。"
            )
        )
        advice_en = (
            f"Remaining KV pool ({kv_pool_per_gpu_gb:.1f} GB/GPU) holds ~{max_ctx_label} tokens, below the {_format_tokens_short(ctx)} context limit; "
            + (
                "enable INT8/FP8 KV cache or lower context length."
                if kv_elem > 1.2
                else "lower context length, raise memory utilization, or add GPUs."
            )
        )
    elif kv_pool_per_gpu_gb < 1.2 or (seqs >= 2 and full_context_slots < 1.5):
        status = "tight"
        advice_zh = (
            f"可启动，单卡剩余 KV 约 {kv_pool_per_gpu_gb:.1f} GB（可承载 ~{_format_tokens_short(estimated_max_kv_tokens)} tokens）；"
            + (
                "开启 INT8/FP8 KV Cache 可将长上下文容量翻倍。"
                if kv_elem > 1.2
                else "高并发长上下文时可能触发排队，可适当调高显存上限或降低并发。"
            )
        )
        advice_en = (
            f"Fits, with ~{kv_pool_per_gpu_gb:.1f} GB/GPU for KV (~{_format_tokens_short(estimated_max_kv_tokens)} tokens); "
            + (
                "enabling INT8/FP8 KV cache doubles long-context capacity."
                if kv_elem > 1.2
                else "long-context high concurrency may queue."
            )
        )
    else:
        status = "ok"
        advice_zh = (
            f"显存充裕，单卡 KV 显存池约 {kv_pool_per_gpu_gb:.1f} GB，可承载约 {_format_tokens_short(estimated_max_kv_tokens)} tokens"
            f"（约 {full_context_slots:.1f}× 满上下文）。"
        )
        advice_en = (
            f"Comfortable headroom: ~{kv_pool_per_gpu_gb:.1f} GB/GPU for KV (~{_format_tokens_short(estimated_max_kv_tokens)} tokens, "
            f"~{full_context_slots:.1f}× full context)."
        )

    ple_mode = str(ple_offload or "auto").strip().lower()
    if ple_mode not in {"auto", "ram", "disk"}:
        ple_mode = "auto"
    has_ple_ngram = offloaded_weights_gb >= 0.5
    selected_gpu_uuids = [d["uuid"] for d in selected if d.get("uuid")] or None
    if has_ple_ngram or spec.get("model_type") in {"qwen4_exp", "qwen4_exp_text"}:
        try:
            host_ram_total_gb, host_ram_avail_gb = _host_ram_gb(gpu_uuids=selected_gpu_uuids)
        except TypeError:
            host_ram_total_gb, host_ram_avail_gb = _host_ram_gb()
    else:
        host_ram_total_gb, host_ram_avail_gb = (0.0, 0.0)
    ple_ram_recommended_gb = (
        round(offloaded_weights_gb + max(16.0, 3.0 * tp + 6.0), 1)
        if has_ple_ngram
        else 0.0
    )
    ple_resolved_mode: str | None = None
    ple_ram_tight = False
    if has_ple_ngram:
        if ple_mode == "disk":
            ple_resolved_mode = "disk"
        elif ple_mode == "ram":
            ple_resolved_mode = "ram"
            if host_ram_avail_gb > 0 and host_ram_avail_gb < offloaded_weights_gb + 12.0:
                ple_ram_tight = True
        else:
            ple_resolved_mode = (
                "ram"
                if (host_ram_avail_gb <= 0 or host_ram_avail_gb >= ple_ram_recommended_gb)
                else "disk"
            )

    if offloaded_weights_gb >= 1.0 and status != "unknown":
        if ple_resolved_mode == "disk":
            advice_zh += f"（另 {offloaded_weights_gb:.1f} GB N-gram 权重放硬盘直读，仅占 ~1.5 GB 内存缓存，不占显存）"
            advice_en += f" ({offloaded_weights_gb:.1f} GB N-gram table streams from disk mmap with ~1.5 GB RAM cache, 0 VRAM.)"
        elif ple_ram_tight:
            advice_zh += (
                f"（另 {offloaded_weights_gb:.1f} GB N-gram 权重将常驻内存，但本机可用物理内存仅 {host_ram_avail_gb:.1f} GB，"
                "建议切换为「自动」或「硬盘」模式以免内存不足）"
            )
            advice_en += (
                f" ({offloaded_weights_gb:.1f} GB N-gram pinned in RAM, but only {host_ram_avail_gb:.1f} GB host RAM available; "
                "switch to Auto or Disk mode to avoid OOM.)"
            )
        else:
            advice_zh += f"（另 {offloaded_weights_gb:.1f} GB N-gram 权重常驻内存，不占用显存）"
            advice_en += f" ({offloaded_weights_gb:.1f} GB N-gram table stays in pinned host RAM, not GPU VRAM.)"

    # Shared-GPU external process awareness & dynamic safe utilization recommendation.
    ext_used_gb, ext_gpu_idx, min_avail_gb = _external_vram_summary(selected)
    headroom_after_alloc_gb = (
        round(min_avail_gb - budget_per_gpu_gb, 2) if min_gpu_gb > 0 else None
    )
    recommended_utilization: float | None = None
    if include_external_usage and min_gpu_gb > 0 and ext_used_gb >= 0.5:
        safety_margin_gb = 2.5 if min_gpu_gb >= 24.0 else 1.5
        raw_safe = (min_avail_gb - safety_margin_gb) / min_gpu_gb
        safe_step = math.floor(max(0.30, min(0.90, raw_safe)) * 20.0) / 20.0
        gpu_label = f"GPU{ext_gpu_idx}" if ext_gpu_idx is not None else "GPU"
        if budget_per_gpu_gb > min_avail_gb - 0.1:
            status = "overflow"
            recommended_utilization = safe_step if safe_step < util else None
            advice_zh = (
                f"{gpu_label} 已有外部进程占用 {ext_used_gb:.1f} GB（剩余 {min_avail_gb:.1f} GB），"
                f"当前 {int(util * 100)}% 上限（{budget_per_gpu_gb:.1f} GB）超出可用显存，极易启动失败或运行期 OOM；"
                + (
                    f"建议将显存上限调至 {int(safe_step * 100)}% 或迁走外部进程。"
                    if recommended_utilization
                    else "请先释放同卡外部进程显存。"
                )
            )
            advice_en = (
                f"{gpu_label} has {ext_used_gb:.1f} GB used by external processes ({min_avail_gb:.1f} GB free); "
                f"the {int(util * 100)}% limit ({budget_per_gpu_gb:.1f} GB) exceeds available VRAM. "
                + (
                    f"Lower utilization to {int(safe_step * 100)}% or move external workloads."
                    if recommended_utilization
                    else "Free external GPU workloads before loading."
                )
            )
        elif headroom_after_alloc_gb is not None and headroom_after_alloc_gb < 2.0:
            if status == "ok":
                status = "tight"
            if safe_step < util and safe_step * min_gpu_gb > static_per_gpu_gb:
                recommended_utilization = safe_step
            advice_zh += (
                f" 注意：{gpu_label} 有外部进程占用 {ext_used_gb:.1f} GB，按当前 {int(util * 100)}% 分配后仅剩 "
                f"{max(0.0, headroom_after_alloc_gb):.1f} GB 缓冲，满批 prefill 易触发 OOM"
                + (f"，建议调至 {int(safe_step * 100)}%。" if recommended_utilization else "。")
            )
            advice_en += (
                f" Note: {gpu_label} has {ext_used_gb:.1f} GB external usage leaving only "
                f"{max(0.0, headroom_after_alloc_gb):.1f} GB headroom after allocation"
                + (f"; recommend lowering utilization to {int(safe_step * 100)}%." if recommended_utilization else ".")
            )

    # Low host RAM compact_tier warning for Qwen3.8-Flash-Next (qsa_host_kv_state_blocks=44 needs seqs<=4).
    if (
        spec.get("model_type") in {"qwen4_exp", "qwen4_exp_text"}
        and host_ram_total_gb > 0
        and host_ram_total_gb < 44.0
        and seqs > 4
    ):
        if status == "ok":
            status = "tight"
        advice_zh += f" 本机物理内存仅 {host_ram_total_gb:.0f} GB（< 44 GB），建议将服务并发设为 4 或以下避免状态池不足。"
        advice_en += f" Host RAM is {host_ram_total_gb:.0f} GB (< 44 GB); set concurrency to 4 or lower to fit the compact host state pool."

    return {
        "status": status,
        "gpu_count": gpu_count,
        "tensor_parallel_size": tp,
        "min_gpu_vram_gb": round(min_gpu_gb, 2),
        "total_gpu_vram_gb": round(total_gpu_gb, 2),
        "utilization": round(util, 3),
        "budget_per_gpu_gb": round(budget_per_gpu_gb, 2),
        "external_used_per_gpu_gb": round(ext_used_gb, 2),
        "external_bottleneck_gpu": ext_gpu_idx,
        "min_available_per_gpu_gb": round(min_avail_gb, 2),
        "headroom_after_alloc_gb": headroom_after_alloc_gb,
        "recommended_utilization": recommended_utilization,
        "weights_total_gb": round(weights_total_gb, 2),
        "weights_per_gpu_gb": round(weights_per_gpu_gb, 2),
        "offloaded_weights_gb": round(offloaded_weights_gb, 2),
        "has_ple_ngram": has_ple_ngram,
        "ple_offload": ple_mode,
        "ple_resolved_mode": ple_resolved_mode,
        "ple_ram_tight": ple_ram_tight,
        "host_ram_total_gb": host_ram_total_gb,
        "host_ram_available_gb": host_ram_avail_gb,
        "ple_ram_recommended_gb": ple_ram_recommended_gb,
        "draft_total_gb": round(draft_total_gb, 2),
        "draft_per_gpu_gb": round(draft_per_gpu_gb, 2),
        "runtime_overhead_per_gpu_gb": round(runtime_overhead_gb + mamba_per_gpu_gb, 2),
        "vision_enabled": bool(vision_enabled),
        "vision_vram_gib": round(vision_vram_gb, 2),
        "vision_estimate_approx": vision_estimate_approx,
        "static_per_gpu_gb": round(static_per_gpu_gb, 2),
        "kv_pool_per_gpu_gb": round(kv_pool_per_gpu_gb, 2),
        "kv_one_seq_per_gpu_gb": round(kv_one_seq_per_gpu_gb, 2),
        "min_required_per_gpu_gb": round(min_required_per_gpu_gb, 2),
        "estimated_allocated_per_gpu_gb": round(estimated_allocated_per_gpu_gb, 2),
        "estimated_total_static_gb": round(static_per_gpu_gb * tp, 2),
        "estimated_max_kv_tokens": estimated_max_kv_tokens,
        "full_context_slots": round(full_context_slots, 2),
        "max_model_len": ctx,
        "max_num_seqs": seqs,
        "kv_dtype_effective": effective_kv,
        "kv_bytes_per_token_per_gpu": int(round(kv_bytes_per_tok_gpu)),
        "spec_source": spec.get("source", "heuristic"),
        "advice_zh": advice_zh,
        "advice_en": advice_en,
    }
