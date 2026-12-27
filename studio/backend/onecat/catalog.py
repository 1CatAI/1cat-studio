# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Exact checkpoint evidence and immutable ModelScope download manifests."""

import copy
import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path

from . import db, gpu, native_rt
from .mtp_profiles import family_mtp

QWEN4_35B_MODEL_IDS = {
    "RadixArk/Qwen4-35B-A3B-NVFP4",
    "Qwen/Qwen4-35B-A3B-FP8",
}
QWEN4_35B_DRAFT_REPO = "RadixArk/Qwen4-35B-A3B-DFlash2"
QWEN4_35B_DFLASH_SPEC = {
    "method": "dflash",
    "model": "",
    "num_speculative_tokens": 7,
    "kv_cache_dtype": "auto",
    "attention_backend": "FLASH_ATTN_V100",
    "draft_sample_method": "probabilistic",
    "enforce_eager": False,
}


def _is_32gb_tier(devices: list[dict] | None) -> bool:
    if not devices:
        return False
    mibs = [int(d.get("memory_total_mib") or 0) for d in devices if d.get("memory_total_mib")]
    return bool(mibs) and min(mibs) >= 24576


def _is_qwen4_35b_dflash_draft_dir(folder: Path) -> bool:
    """True when a local directory contains a valid Qwen4-35B-A3B DFlash2 draft checkpoint."""
    cfg_file = folder / "config.json"
    if not cfg_file.is_file():
        return False
    if not (list(folder.glob("*.safetensors")) or list(folder.glob("*.bin"))):
        return False
    try:
        cfg = json.loads(cfg_file.read_bytes())
    except (OSError, ValueError):
        return False
    return (
        isinstance(cfg.get("dflash_config"), dict)
        and cfg.get("hidden_size") == 2048
        and cfg.get("num_hidden_layers") == 5
    )


def _find_qwen4_35b_draft(model_path: str | None = None) -> str | None:
    """Find a downloaded or locally imported Qwen4-35B-A3B DFlash2 draft directory."""
    records = db.all_records("models")
    # 1. Prefer verified ModelScope downloads matching the official draft repo.
    for record in records:
        path = record.get("path")
        if not path or (model_path is not None and path != model_path):
            continue
        if record.get("repo_id") == QWEN4_35B_DRAFT_REPO or record.get("catalog_id") == QWEN4_35B_DRAFT_REPO:
            folder = Path(path).expanduser()
            if (folder / "config.json").is_file() and (
                list(folder.glob("*.safetensors")) or list(folder.glob("*.bin"))
            ):
                return path
    # 2. Fall back to any locally imported DFlash2 draft matching Qwen4-35B's hidden_size=2048.
    for record in records:
        path = record.get("path")
        if not path or (model_path is not None and path != model_path):
            continue
        if _is_qwen4_35b_dflash_draft_dir(Path(path).expanduser()):
            return path
    return None

def runtime_family(value) -> str:
    """A runtime's major.minor, used only to prefer a close replacement runtime."""
    if isinstance(value, dict):
        capabilities = value.get("capabilities") or {}
        text = str(
            (value.get("release") or {}).get("version")
            or capabilities.get("distribution_version")
            or capabilities.get("vllm_version")
            or value.get("id")
            or ""
        )
    else:
        text = str(value or "")
    match = re.search(r"(\d+)\.(\d+)", text)
    return "%s.%s" % (match.group(1), match.group(2)) if match else ""


@lru_cache(maxsize=1)
def directory():
    return json.loads((Path(__file__).parent / "data/verified-models-v1.json").read_text())


def entry(id):
    return next((e for e in directory()["entries"] if e["id"] == id), None)


V1_ONLY_FAMILIES = frozenset({"GLM"})
V1_ONLY_CATALOG_IDS = frozenset(
    {
        "LibertAIDAI/GLM-5.3-Flash-NVFP4",
        "okwinds/Qwen3-30B-A3B-Instruct-2507-Int8-W8A16",
        "okwinds/Qwen3-Coder-30B-A3B-Instruct-Int8-W8A16",
    }
)


def runtime_matches(item, runtime):
    """Match launch interfaces:
    - 1catrt-only models (Mistral 5 / Muse-Glimmer) require native 1CatRT V2.
    - V1-only architectures (GLM, Qwen3-MoE) require Python 1Cat-vLLM (1.x).
    - All other verified families (Qwen4, Qwen3.8, Qwen3.6, Qwen3.5, Gemma4, Inkling-2,
      dense Qwen2/3, DeepSeek-V4.1) run on both 1CatRT V2 and Python 1Cat-vLLM.
    """
    if not runtime.get("validated"):
        return False
    if item.get("runtime_kind") == "1catrt":
        return native_rt.is_native(runtime)
    if item.get("id") in V1_ONLY_CATALOG_IDS or item.get("family") in V1_ONLY_FAMILIES:
        return not native_rt.is_native(runtime)
    return True


def newest_first(runtimes):
    from .activation import _runtime_version

    return sorted(
        runtimes,
        key=lambda r: (_runtime_version(r), r.get("validated_at") or 0),
        reverse=True,
    )


def _same_version(left, right):
    from .activation import _runtime_version

    return _runtime_version(left) == _runtime_version(right)


def recommended_devices(devices, topology):
    """The verified layout when it exists, otherwise the closest hardware present."""
    same = [
        d for d in devices if d.get("compute_capability") == topology["compute_capability"]
    ]
    chosen = sorted(
        (d for d in same if (d.get("memory_total_mib") or 0) >= topology["memory_mib"]),
        key=lambda d: d["index"],
    )[: topology["count"]]
    if len(chosen) < topology["count"]:
        taken = {d["uuid"] for d in chosen}
        chosen += sorted(
            (d for d in same if d["uuid"] not in taken),
            key=lambda d: (-(d.get("memory_total_mib") or 0), d["index"]),
        )[: topology["count"] - len(chosen)]
    if not chosen:
        # A verified recipe recommends hardware; it must not gate silicon this
        # installation does not have, or the preset is unusable off the build host.
        chosen = sorted(devices, key=lambda d: d["index"])[: topology["count"]]
    return sorted(chosen, key=lambda d: d["index"])


def compatibility(item, runtime_id=None, devices=None):
    """Blockers only: what this installation cannot do at all."""
    reasons = []
    runtimes = [db.get("runtimes", runtime_id, {})] if runtime_id else db.all_records("runtimes")
    if not any(runtime_matches(item, r) for r in runtimes):
        if item.get("runtime_kind") == "1catrt":
            required = "1CatRT (onecat)"
        elif item.get("id") in V1_ONLY_CATALOG_IDS or item.get("family") in V1_ONLY_FAMILIES:
            required = "Python 1Cat-vLLM (1.x)"
        else:
            required = "1CatRT / 1Cat-vLLM"
        reasons.append("需要运行环境 / Requires runtime: " + required)
    if item["gpu"]["pp"] != 1:
        reasons.append(
            f"需要 TP{item['gpu']['tp']} / PP{item['gpu']['pp']}；Studio 尚不支持流水线并行 / "
            "Pipeline parallelism is not available"
        )
    devices = gpu.snapshot()["gpus"] if devices is None else devices
    if not devices:
        reasons.append("未检测到 NVIDIA GPU / No NVIDIA GPU detected")
    return reasons


def recommendations(item, devices=None):
    """How far this machine is from the verified recipe. Always only advisory."""
    topology = item["gpu"]
    devices = gpu.snapshot()["gpus"] if devices is None else devices
    chosen = recommended_devices(devices, topology)
    notes = []
    weight_bytes = sum(f["bytes"] for f in item.get("files", []))
    gpu_weight_bytes = weight_bytes
    offload_bytes = 0
    if weight_bytes:
        from .vram import catalog_ple_offload_bytes

        offload_bytes = catalog_ple_offload_bytes(item.get("id"), item.get("files"))
        if offload_bytes > 0:
            gpu_weight_bytes = max(0, weight_bytes - offload_bytes)
    total_vram_bytes = sum((d.get("memory_total_mib") or 0) * 1024 * 1024 for d in devices)
    if gpu_weight_bytes and total_vram_bytes and gpu_weight_bytes > total_vram_bytes * 0.95:
        w_gb = gpu_weight_bytes / (1024**3)
        v_gb = total_vram_bytes / (1024**3)
        off_note_zh = (
            f"（另 {offload_bytes / (1024**3):.1f} GB N-gram 常驻内存）"
            if offload_bytes >= 1024**3
            else ""
        )
        off_note_en = (
            f" ({offload_bytes / (1024**3):.1f} GB N-gram stays in host RAM)"
            if offload_bytes >= 1024**3
            else ""
        )
        notes.append(
            f"模型显存权重约 {w_gb:.1f} GB{off_note_zh}，超出本机总显存 {v_gb:.0f} GB，无法直接加载 / "
            f"GPU model weights (~{w_gb:.1f} GB){off_note_en} exceed total GPU VRAM ({v_gb:.0f} GB)"
        )
    if len(chosen) < topology["count"]:
        notes.append(
            f"验证配置使用 {topology['count']} 张显卡，本机仅 {len(chosen)} 张 / "
            f"Verified with {topology['count']} GPUs; {len(chosen)} available"
        )
    if chosen and not any(
        d.get("compute_capability") == topology["compute_capability"] for d in chosen
    ):
        notes.append(
            "本机架构与验证架构不同，量化或算子可能不受支持 / Architecture differs from the "
            "verified one; quantization or kernels may be unsupported"
        )
    if chosen and len(chosen) != topology["tp"]:
        notes.append(
            f"验证配置使用 TP{topology['tp']}，将按本机使用 TP{len(chosen)} / "
            f"Verified with TP{topology['tp']}; this machine will use TP{len(chosen)}"
        )
    return notes


def search(query="", runtime_id=None, all_verified=False):
    devices = gpu.snapshot()["gpus"]
    result = []
    for item in directory()["entries"]:
        if (
            item["role"] != "target"
            or query.casefold()
            not in " ".join(
                [item["name"], item["id"], item["family"], item["quantization"]]
            ).casefold()
        ):
            continue
        reasons = compatibility(item, runtime_id, devices)
        if reasons and not all_verified:
            continue
        result.append(
            {k: v for k, v in item.items() if k != "files"}
            | {
                "compatible": not reasons,
                "downloadable": True,
                "reasons": reasons,
                "recommendations": recommendations(item, devices),
                "bytes": sum(f["bytes"] for f in item["files"]),
                "verified": True,
            }
        )
    return result


def supported():
    """Downloading weights does not require a compatible inference installation."""
    from . import telemetry
    from .sm70_profiles import MODEL_IDS

    devices = telemetry.latest_gpus(max_age_s=4.0)
    if devices is None:
        devices = gpu.snapshot()["gpus"]
    downloads = sorted(
        (j for j in db.all_records("jobs") if j["kind"] == "download_model"),
        key=lambda j: j.get("created_at", 0),
        reverse=True,
    )
    local = db.all_records("models")
    verified_local_ids = {m["id"] for m in local if m.get("path") and model_entry(m["path"])}
    support_items = directory().get("support", [])
    support_checkpoints = [entry(item.get("catalog_id")) for item in support_items]
    incomplete_map = None
    missing_cids = [
        cp["id"]
        for item, cp in zip(support_items, support_checkpoints)
        if cp
        and not any(
            m.get("catalog_id") == item.get("catalog_id") and m["id"] in verified_local_ids
            for m in local
        )
    ]
    if missing_cids:
        from .models import incomplete_download_bytes_map

        incomplete_map = incomplete_download_bytes_map(missing_cids, local_models=local)
    result = []
    for item, checkpoint in zip(support_items, support_checkpoints):
        reasons = compatibility(checkpoint, devices=devices) if checkpoint else []
        model = next(
            (
                m
                for m in local
                if m.get("catalog_id") == item.get("catalog_id")
                and checkpoint
                and m["id"] in verified_local_ids
            ),
            None,
        )
        job = next(
            (
                j
                for j in downloads
                if checkpoint and j.get("payload", {}).get("repo_id") == checkpoint["id"]
            ),
            None,
        )
        notes = recommendations(checkpoint, devices) if checkpoint else []
        if checkpoint and model and checkpoint["id"] in MODEL_IDS:
            notes = launch_defaults(checkpoint["id"], model["id"], devices=devices)[
                "recommendations"
            ]
        weight_bytes = sum(f["bytes"] for f in checkpoint["files"]) if checkpoint else None
        gpu_weight_bytes = weight_bytes
        if checkpoint and weight_bytes:
            from .vram import catalog_ple_offload_bytes

            offload = catalog_ple_offload_bytes(checkpoint["id"], checkpoint.get("files"))
            if offload > 0:
                gpu_weight_bytes = max(0, weight_bytes - offload)
        total_vram_bytes = sum((d.get("memory_total_mib") or 0) * 1024 * 1024 for d in devices)
        fits_vram = (
            True
            if not gpu_weight_bytes or not total_vram_bytes
            else (gpu_weight_bytes * 1.05 <= total_vram_bytes)
        )
        vram_estimate = None
        if checkpoint and devices:
            from .vram import estimate_vram

            rec = checkpoint.get("recommended") or {}
            chosen_gpus = recommended_devices(devices, checkpoint["gpu"]) or devices
            vram_estimate = estimate_vram(
                model_path=model["path"] if model else None,
                catalog_id=checkpoint["id"],
                weight_bytes=weight_bytes,
                devices=chosen_gpus,
                tensor_parallel_size=len(chosen_gpus),
                max_model_len=int(rec.get("max_model_len") or 32768),
                max_num_seqs=int(rec.get("max_num_seqs") or 4),
                kv_cache_dtype=str(rec.get("kv_cache_dtype") or "auto"),
                gpu_memory_utilization=float(rec.get("gpu_memory_utilization") or 0.80),
                speculative_config=checkpoint.get("default_speculative_config")
                if checkpoint.get("runtime_kind") == "1catrt" else None,
                draft_repo_id=checkpoint.get("draft_repo_id"),
                ple_offload=str(rec.get("ple_offload") or "auto"),
                auto_profile=True,
                include_external_usage=False,
            )
        incomplete_bytes = 0
        if checkpoint and not model and (not job or job.get("state") in {"completed", "failed", "cancelled", "paused"}):
            incomplete_bytes = (incomplete_map or {}).get(checkpoint["id"], 0)
        max_context = (
            (model.get("max_context") if model else None)
            or (checkpoint.get("max_context") if checkpoint else None)
            or (1048576 if checkpoint and checkpoint.get("id") in QWEN4_35B_MODEL_IDS else None)
        )
        result.append(
            {
                **item,
                "downloadable": bool(checkpoint),
                "compatible": bool(checkpoint) and not reasons,
                "fits_vram": fits_vram,
                "vram_estimate": vram_estimate,
                "max_context": max_context,
                "reasons": reasons,
                "recommendations": notes,
                "bytes": weight_bytes,
                "incomplete_bytes": incomplete_bytes,
                "recommended": checkpoint.get("recommended", {}) if checkpoint else None,
                "gpu": checkpoint["gpu"] if checkpoint else None,
                "model_id": model["id"] if model else None,
                "job": {
                    k: job[k]
                    for k in (
                        "id",
                        "state",
                        "stage",
                        "progress",
                        "error",
                        "expected_bytes",
                        "downloaded_bytes",
                        "verification",
                        "bytes_per_second",
                        "result",
                        "cancel_requested",
                        "pause_requested",
                    )
                    if k in job
                }
                if job
                else None,
            }
        )
    return {
        "version": directory()["version"],
        "audited_at": directory()["audited_at"],
        "items": result,
    }


def require_download(repo, revision=None, runtime_id=None):
    item = entry(repo)
    if not item:
        raise ValueError("Only checkpoints in the verified ModelScope directory can be downloaded")
    if revision and revision != item["revision"]:
        raise ValueError("Revision does not match the verified checkpoint manifest")
    # Hardware/runtime compatibility is enforced when creating or starting a
    # profile, not when obtaining an otherwise verified checkpoint.
    if (
        not item.get("files")
        or not any(f["path"].endswith((".safetensors", ".bin")) for f in item["files"])
        or any(f["path"].lower().endswith(".gguf") for f in item["files"])
    ):
        raise ValueError("Verified checkpoint has no supported download manifest")
    return item


def managed_settings(recipe, tool_parser, vision, devices, model):
    """Defaults for controls managed by Studio when a profile is created or edited."""
    backend = recipe.get("attention_backend")
    if (entry(model) or {}).get("runtime_kind") == "1catrt":
        backend = None
    elif devices and all(d.get("compute_capability") == [7, 0] for d in devices):
        backend = backend or "FLASH_ATTN_V100"
    elif backend == "FLASH_ATTN_V100":
        backend = None
    batch = recipe.get("max_num_batched_tokens", 4096)
    if re.search(r"(?:^|[^a-z0-9])27b(?:$|[^a-z0-9])", model, re.I):
        batch = 4096
    elif re.search(r"qwen4[-_ ]?35b", model, re.I):
        batch = 8192 if _is_32gb_tier(devices) else (2048 if devices else batch)
    return {
        "dtype": "half" if any(d.get("compute_capability") == [7, 0] for d in devices) else recipe.get("dtype", "auto"),
        "max_num_batched_tokens": batch, "attention_backend": backend,
        "quantization": recipe.get("quantization"), "enable_prefix_caching": True,
        "enforce_eager": False, "tool_calling": bool(tool_parser),
        "tool_parser": tool_parser, "vision_enabled": bool(vision),
    }


def launch_defaults(repo, model_id=None, *, devices=None):
    """Prepare a reviewable profile, selecting only a documented runtime/topology."""
    from .schemas import Profile

    item = require_download(repo)
    if item["role"] != "target":
        raise ValueError("A companion draft has no independent chat launch profile")
    model = next(
        (
            m
            for m in db.all_records("models")
            if m.get("catalog_id") == repo
            and (not model_id or m["id"] == model_id)
            and model_entry(m["path"])
        ),
        None,
    )
    installed = newest_first(r for r in db.all_records("runtimes") if runtime_matches(item, r))
    active_id = db.get("engine", "active", {}).get("profile", {}).get("runtime_id")
    # A new default profile takes the newest validated runtime, so installing a
    # release is enough to use it. The running engine's runtime only breaks a
    # tie between installs of the same version.
    newest = [r for r in installed if _same_version(r, installed[0])]
    runtime = next((r for r in newest if r["id"] == active_id), newest[0] if newest else {})
    devices = gpu.snapshot()["gpus"] if devices is None else devices
    reasons = compatibility(item, runtime.get("id"), devices)
    notes = recommendations(item, devices)
    topology = item["gpu"]
    selected = recommended_devices(devices, topology)
    profile = None
    recommended = item.get("recommended", {})
    if topology["pp"] == 1:
        values = Profile(
            name=item["name"] + " · 默认",
            model_path=model["path"] if model else "/pending-download",
            runtime_id=runtime.get("id") or "pending-runtime",
            served_model_name=repo.split("/")[-1],
        ).model_dump()
        values.update(item.get("recommended", {}))
        from .sm70_profiles import MODEL_IDS, default_speculation, qualified_draft, recommendation

        speculative = copy.deepcopy(item.get("default_speculative_config"))
        family_spec = family_mtp(runtime, model["path"], repo) if model else None
        if native_rt.is_native(runtime) and model:
            # Only enable MTP when the installed index references its head shards.
            speculative = family_spec
        if repo in MODEL_IDS:
            recommended = recommendation(runtime)
            values.update(recommended)
            draft_path = qualified_draft(runtime) if not family_spec else None
            if draft_path:
                speculative = default_speculation(runtime, draft_path)
            elif not family_spec:
                notes.append(
                    "DFlash2 未启用：请下载发布配置对应的草稿模型；当前仅目标模型推理，"
                    "速度不等同于 DFlash2 发布配置 / DFlash2 is disabled: download the "
                    "release draft; target-only speed differs from the DFlash2 profile"
                )
        if family_spec:
            speculative = family_spec
            if repo in MODEL_IDS:
                values["served_model_name"] = "qwen3.8-27b"
        if repo in QWEN4_35B_MODEL_IDS:
            if _is_32gb_tier(selected):
                values["max_model_len"] = 262144
                values["max_num_batched_tokens"] = 8192
                values["max_num_seqs"] = 8
            elif selected:
                values["max_model_len"] = 131072
                values["max_num_batched_tokens"] = 2048
                values["max_num_seqs"] = 4
            q4_draft = _find_qwen4_35b_draft()
            if q4_draft:
                speculative = {**QWEN4_35B_DFLASH_SPEC, "model": q4_draft}
            else:
                notes.append(
                    "已默认启用内置 MTP4 加速；在设置中下载 Qwen4-35B-A3B-DFlash2（0.74 GB）可切换更快的 DFlash2-7 加速 / "
                    "Built-in MTP4 is enabled by default; download Qwen4-35B-A3B-DFlash2 (0.74 GB) in settings for faster DFlash2-7 acceleration"
                )
        values.update(
            {
                "catalog_id": repo,
                "source": "catalog-default",
                "model_path": model["path"] if model else "",
                "runtime_id": runtime.get("id") or "",
                # The verified topology sizes the preset; this machine's boards
                # decide what it actually runs on.
                "tensor_parallel_size": max(1, len(selected)),
                "gpu_uuids": [d["uuid"] for d in selected],
                "speculative_config": speculative,
            }
        )
        managed = managed_settings(recommended, item.get("tool_parser"), item.get("vision"), selected, repo)
        if managed["vision_enabled"]:
            managed["max_images"] = min(values["max_images"], item.get("max_images", 4))
        values.update(managed)
        recommended = {**recommended, **managed}
        profile = values
    return {
        "catalog_id": repo,
        "model_id": model["id"] if model else None,
        "profile": profile,
        "recommended": recommended,
        "gpu": topology,
        "runtime_versions": item["runtime_versions"],
        "runtime_options": [{"id": r["id"], "name": r["name"]} for r in installed],
        "reasons": reasons,
        "recommendations": notes,
        "can_create": bool(model and profile and not reasons),
    }


def _merge_extra_args(existing: list[str] | None, additions: list[str] | None) -> list[str]:
    merged = [str(a) for a in (existing or [])]
    if not additions:
        return merged
    present = {token.split("=", 1)[0] for token in merged if token.startswith("--")}
    i = 0
    items = [str(a) for a in additions]
    while i < len(items):
        tok = items[i]
        if tok.startswith("--"):
            flag = tok.split("=", 1)[0]
            has_val = "=" not in tok and i + 1 < len(items) and not items[i + 1].startswith("--")
            if flag not in present:
                merged.append(tok)
                if has_val:
                    merged.append(items[i + 1])
                present.add(flag)
            i += 2 if has_val else 1
        else:
            if tok not in merged:
                merged.append(tok)
            i += 1
    return merged


def _apply_launch_overrides(
    profile: dict,
    caps: dict,
    selected: list[dict],
    *,
    max_model_len: int | None = None,
    ple_offload: str | None = None,
) -> dict:
    changed = False
    if ple_offload is not None:
        ple = str(ple_offload).strip().lower()
        if ple in {"auto", "ram", "disk"} and profile.get("ple_offload") != ple:
            profile["ple_offload"] = ple
            changed = True
    if max_model_len is not None:
        req_len = max(512, int(max_model_len))
        model_max = caps.get("max_context")
        if isinstance(model_max, int) and model_max >= 512:
            req_len = min(req_len, model_max)
        if profile.get("max_model_len") != req_len or profile.get("auto_profile"):
            profile["max_model_len"] = req_len
            # Explicitly switching context length disables zero-env auto_profile so
            # build_argv passes --max-model-len directly to vLLM.
            profile["auto_profile"] = False
            rec_extras = (caps.get("recommended") or {}).get("extra_args")
            if rec_extras:
                profile["extra_args"] = _merge_extra_args(profile.get("extra_args"), rec_extras)
            changed = True
        # When launching with 512K / 1M ultra-long context, automatically upgrade KV cache
        # to INT8 if FP16/auto would be tight or overflow while INT8 fits cleanly.
        if (
            req_len >= 524288
            and caps.get("int8_kv_available")
            and profile.get("kv_cache_dtype") != "int8_per_token_head"
            and selected
        ):
            from .vram import estimate_vram

            cur_est = estimate_vram(
                model_path=profile.get("model_path"),
                catalog_id=profile.get("catalog_id"),
                devices=selected,
                tensor_parallel_size=int(profile.get("tensor_parallel_size") or len(selected)),
                max_model_len=req_len,
                max_num_seqs=int(profile.get("max_num_seqs") or 4),
                kv_cache_dtype=str(profile.get("kv_cache_dtype") or "auto"),
                gpu_memory_utilization=float(profile.get("gpu_memory_utilization") or 0.85),
                speculative_config=profile.get("speculative_config"),
                ple_offload=str(profile.get("ple_offload") or "auto"),
            )
            if cur_est.get("status") != "ok":
                int8_est = estimate_vram(
                    model_path=profile.get("model_path"),
                    catalog_id=profile.get("catalog_id"),
                    devices=selected,
                    tensor_parallel_size=int(profile.get("tensor_parallel_size") or len(selected)),
                    max_model_len=req_len,
                    max_num_seqs=int(profile.get("max_num_seqs") or 4),
                    kv_cache_dtype="int8_per_token_head",
                    gpu_memory_utilization=float(profile.get("gpu_memory_utilization") or 0.85),
                    speculative_config=profile.get("speculative_config"),
                    ple_offload=str(profile.get("ple_offload") or "auto"),
                )
                if int8_est.get("status") == "ok" or (
                    float(int8_est.get("full_context_slots") or 0)
                    > float(cur_est.get("full_context_slots") or 0)
                ):
                    profile["kv_cache_dtype"] = "int8_per_token_head"
                    changed = True
    if changed:
        db.put("profiles", profile["id"], profile)
    return profile


def _model_attention_heads(model_path: str | None) -> int | None:
    if not model_path:
        return None
    cfg_file = Path(model_path).expanduser() / "config.json"
    try:
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    text = cfg.get("text_config") if isinstance(cfg.get("text_config"), dict) else cfg
    heads = text.get("num_attention_heads") or cfg.get("num_attention_heads")
    return int(heads) if isinstance(heads, int) and heads > 0 else None


def _smart_auto_tp(model: dict, pool: list[dict]) -> int:
    """Choose a power-of-two TP width for auto-profile without over-allocating 8-GPU hosts."""
    count = len(pool)
    if count <= 1:
        return 1
    model_path = model.get("path")
    if model_path:
        folder = Path(str(model_path)).expanduser()
        if folder.is_dir():
            rank_files = list(folder.glob("rank*.1cw"))
            if rank_files:
                return min(len(rank_files), count)
    power = 1
    while power * 2 <= count:
        power *= 2
    if power <= 4:
        return power
    heads = _model_attention_heads(model.get("path"))
    # Avoid picking TP=8 when the model's attention heads aren't divisible by 8.
    while power > 1 and heads and heads % power != 0:
        power //= 2
    if power <= 4:
        return max(1, power)
    # On 8+ GPU hosts, keep <=35B-class models on 4 GPUs by default when they fit
    # comfortably in 4-GPU VRAM, reserving 8-GPU auto-sizing for larger checkpoints.
    top4 = sorted(pool, key=lambda d: d["index"])[:4]
    top4_vram_bytes = sum(int(d.get("memory_total_mib") or 0) * 1024 * 1024 for d in top4)
    total_bytes = int(model.get("bytes") or model.get("size_bytes") or 0)
    if total_bytes > 0 and top4_vram_bytes > 0:
        from .vram import model_ple_offload_bytes

        offload = model_ple_offload_bytes(model.get("path"), model.get("catalog_id"))
        gpu_weight_bytes = max(0, total_bytes - offload)
        if gpu_weight_bytes <= top4_vram_bytes * 0.50:
            return 4
    return power


def _saved_default_profile(model: dict, *, runtime_id: str | None = None) -> dict | None:
    """Return the model's explicitly saved default profile when it still matches."""
    default_id = model.get("default_profile_id")
    if not default_id:
        return None
    saved = db.get("profiles", default_id)
    if not saved or not saved.get("model_path"):
        return None
    try:
        saved_path = str(Path(saved["model_path"]).expanduser().resolve())
        model_path = str(Path(model["path"]).expanduser().resolve())
    except OSError:
        saved_path = str(saved.get("model_path") or "")
        model_path = str(model.get("path") or "")
    if saved_path != model_path:
        return None
    if runtime_id and saved.get("runtime_id") != runtime_id:
        return None
    if not db.get("runtimes", saved.get("runtime_id", ""), {}).get("validated"):
        return None
    return saved


def create_auto_profile(
    model_id,
    *,
    runtime_id=None,
    tensor_parallel_size=None,
    gpu_uuids=None,
    max_model_len=None,
    ple_offload=None,
):
    """Create a zero-config launch profile powered by 1Cat-vLLM auto-profile."""
    from .schemas import Profile

    model = db.get("models", model_id, {})
    if not model or not model.get("path"):
        raise ValueError("Model not found")
    if model.get("role") == "draft":
        raise ValueError("A companion draft has no independent chat launch profile")
    # Honor the user's saved default profile (e.g. a 4-GPU selection on an 8-GPU host)
    # whenever no explicit GPU/TP override was requested.
    explicit_topology = bool(gpu_uuids) or tensor_parallel_size is not None
    if not explicit_topology:
        saved_default = _saved_default_profile(model, runtime_id=runtime_id)
        if saved_default:
            validate_features(saved_default)
            if max_model_len is not None or ple_offload is not None:
                caps = capabilities(saved_default["model_path"], saved_default["runtime_id"])
                selected_saved = gpu.selected_devices(saved_default.get("gpu_uuids") or [])
                return _apply_launch_overrides(
                    saved_default,
                    caps,
                    selected_saved,
                    max_model_len=max_model_len,
                    ple_offload=ple_offload,
                )
            return saved_default
    checkpoint = entry(model.get("catalog_id")) or {}
    if not checkpoint and model.get("model_type") in native_rt.MODEL_TYPES:
        checkpoint = {"runtime_kind": "1catrt"}
    if runtime_id:
        runtime = db.get("runtimes", runtime_id, {})
    else:
        default_rt_id = db.settings().get("default_runtime_id")
        default_rt = db.get("runtimes", str(default_rt_id), {}) if default_rt_id else {}
        if default_rt and runtime_matches(checkpoint, default_rt):
            runtime = default_rt
        else:
            validated = newest_first(
                r for r in db.all_records("runtimes") if runtime_matches(checkpoint, r)
            )
            native_v2 = [r for r in validated if _is_native_v2(r)]
            bridge_ready = [
                r
                for r in validated
                if ((r.get("capabilities") or {}).get("studio_bridge") or {}).get(
                    "zero_env_auto_profile"
                )
            ]
            pool_rt = native_v2 or bridge_ready or validated
            runtime = pool_rt[0] if pool_rt else {}
    if not runtime_matches(checkpoint, runtime):
        if checkpoint.get("runtime_kind") == "1catrt":
            raise ValueError("Import a compatible 1CatRT onecat executable first")
        raise ValueError("Install or import a validated 1Cat-vLLM runtime first")
    devices = gpu.snapshot()["gpus"]
    if not devices:
        raise ValueError("未检测到 NVIDIA GPU / No NVIDIA GPU detected")
    if gpu_uuids:
        by_uuid = {d["uuid"]: d for d in devices if d.get("uuid")}
        selected = [by_uuid[u] for u in gpu_uuids if u in by_uuid]
        if len(selected) != len(gpu_uuids):
            raise ValueError("Selected GPU UUIDs are unavailable")
    else:
        sm70 = [d for d in devices if d.get("compute_capability") == [7, 0]]
        pool = sm70 or devices
        wanted = (
            int(tensor_parallel_size)
            if tensor_parallel_size is not None
            else _smart_auto_tp(model, pool)
        )
        selected = sorted(pool, key=lambda d: d["index"])[: max(1, min(wanted, len(pool)))]
    has_zero_env = bool(
        ((runtime.get("capabilities") or {}).get("studio_bridge") or {}).get("zero_env_auto_profile")
    )
    safe_alias = re.sub(r"[^a-zA-Z0-9_./:-]+", "-", model["name"]).strip("-") or "onecat-model"
    profile_id = (
        "auto-"
        + hashlib.sha256((model_id + ":" + runtime["id"]).encode()).hexdigest()[:24]
    )
    existing = next(
        (
            p
            for p in db.all_records("profiles")
            if p.get("source") == "auto-default"
            and p.get("model_path") == model["path"]
            and p.get("runtime_id") == runtime["id"]
        ),
        None,
    )
    caps = capabilities(model["path"], runtime["id"])
    tool_parser = caps.get("tool_parser")
    preflight_max_len = None
    preflight_kv = None
    preflight_spec = None
    preflight_batched = None
    preflight_seqs = None
    if has_zero_env:
        try:
            from .engine import preflight_profile

            pf = preflight_profile(
                model["path"],
                runtime,
                tensor_parallel_size=len(selected),
                gpu_uuids=[d["uuid"] for d in selected],
            )
            if pf.get("supported"):
                rec = (
                    (pf.get("auto_profile") or {}).get("applied_defaults")
                    or pf.get("recommended")
                    or pf.get("plan")
                    or pf
                )
                max_len_val = rec.get("max_model_len") or rec.get("max_context") or pf.get("max_model_len")
                if isinstance(max_len_val, int) and max_len_val > 0:
                    preflight_max_len = max_len_val
                kv_val = rec.get("kv_cache_dtype") or rec.get("kv_codec") or pf.get("kv_cache_dtype")
                if isinstance(kv_val, str) and kv_val:
                    preflight_kv = kv_val
                batched_val = rec.get("max_num_batched_tokens") or rec.get("prefill_chunk")
                if isinstance(batched_val, int) and batched_val > 0:
                    preflight_batched = batched_val
                seqs_val = rec.get("max_num_seqs") or rec.get("max_concurrency") or pf.get("max_concurrency")
                if isinstance(seqs_val, int) and seqs_val > 0:
                    preflight_seqs = seqs_val
                spec = rec.get("speculative_config") or rec.get("speculative") or pf.get("speculative")
                if isinstance(spec, dict) and spec.get("method"):
                    preflight_spec = spec
        except Exception:
            pass
    if preflight_spec is None and caps.get("default_speculative_config"):
        preflight_spec = caps["default_speculative_config"]
    fallback_max_len = min(int(model.get("max_context") or 32768), 262144)
    if existing:
        patch = {}
        if explicit_topology:
            target_uuids = [d["uuid"] for d in selected]
            if existing.get("gpu_uuids") != target_uuids:
                patch["gpu_uuids"] = target_uuids
            if existing.get("tensor_parallel_size") != len(selected):
                patch["tensor_parallel_size"] = len(selected)
            if gpu_uuids:
                patch["portable_gpu_binding"] = False
        if tool_parser and not existing.get("tool_calling"):
            patch["tool_calling"] = True
            patch["tool_parser"] = tool_parser
        if caps.get("vision") and not existing.get("vision_enabled") and existing.get("source") == "auto-default":
            patch["vision_enabled"] = True
            patch["max_images"] = int(caps.get("max_images") or 4)
        if preflight_max_len and existing.get("max_model_len") == 32768:
            patch["max_model_len"] = preflight_max_len
        elif (existing.get("max_model_len") or 0) > 262144 and not preflight_max_len and max_model_len is None:
            patch["max_model_len"] = fallback_max_len
        if preflight_kv and existing.get("kv_cache_dtype") in {"", "auto"}:
            patch["kv_cache_dtype"] = preflight_kv
        if preflight_batched and existing.get("max_num_batched_tokens") == 4096:
            patch["max_num_batched_tokens"] = preflight_batched
        if preflight_seqs and existing.get("max_num_seqs") == 4:
            patch["max_num_seqs"] = preflight_seqs
        if preflight_spec and not existing.get("speculative_config"):
            patch["speculative_config"] = preflight_spec
        if patch:
            existing = {**existing, **patch}
            db.put("profiles", existing["id"], existing)
        return _apply_launch_overrides(
            existing,
            caps,
            selected,
            max_model_len=max_model_len,
            ple_offload=ple_offload,
        )
    profile_kwargs = {}
    if preflight_batched:
        profile_kwargs["max_num_batched_tokens"] = preflight_batched
    if preflight_seqs:
        profile_kwargs["max_num_seqs"] = preflight_seqs
    if native_rt.is_native(runtime):
        profile_kwargs["gpu_memory_utilization"] = 0.90
    rec = caps.get("recommended") or {}
    rec_extras = rec.get("extra_args")
    if rec_extras:
        profile_kwargs["extra_args"] = list(rec_extras)
    rec_tpl_kwargs = rec.get("default_chat_template_kwargs")
    if isinstance(rec_tpl_kwargs, dict) and rec_tpl_kwargs:
        profile_kwargs["default_chat_template_kwargs"] = dict(rec_tpl_kwargs)
    profile = Profile(
        id=profile_id,
        name=model["name"] + " · 自动配置",
        model_path=model["path"],
        runtime_id=runtime["id"],
        served_model_name=safe_alias[:100],
        gpu_uuids=[d["uuid"] for d in selected],
        portable_gpu_binding=True,
        tensor_parallel_size=len(selected),
        dtype="half" if any(d.get("compute_capability") == [7, 0] for d in selected) else "auto",
        kv_cache_dtype=preflight_kv or caps.get("default_kv_cache_dtype") or "auto",
        max_model_len=preflight_max_len or fallback_max_len,
        speculative_config=preflight_spec,
        tool_calling=bool(tool_parser),
        tool_parser=tool_parser,
        vision_enabled=bool(caps.get("vision")),
        max_images=int(caps.get("max_images") or 4),
        auto_profile=has_zero_env,
        source="auto-default",
        **profile_kwargs,
    ).model_dump()
    db.put("profiles", profile_id, profile)
    if not model.get("default_profile_id"):
        db.patch("models", model_id, {"default_profile_id": profile_id})
    return _apply_launch_overrides(
        profile,
        caps,
        selected,
        max_model_len=max_model_len,
        ple_offload=ple_offload,
    )


def create_default_profile(model_id, *, max_model_len=None, ple_offload=None):
    from .schemas import Profile

    model = db.get("models", model_id, {})
    saved_default = _saved_default_profile(model) if model else None
    if saved_default:
        validate_features(saved_default)
        if max_model_len is not None or ple_offload is not None:
            caps = capabilities(saved_default["model_path"], saved_default["runtime_id"])
            selected = gpu.selected_devices(saved_default.get("gpu_uuids") or [])
            return _apply_launch_overrides(
                saved_default,
                caps,
                selected,
                max_model_len=max_model_len,
                ple_offload=ple_offload,
            )
        return saved_default
    if not model.get("catalog_id"):
        if model.get("model_type") in native_rt.MODEL_TYPES:
            return create_auto_profile(model_id, max_model_len=max_model_len)
        validated = [
            r
            for r in db.all_records("runtimes")
            if r.get("validated")
            and ((r.get("capabilities") or {}).get("studio_bridge") or {}).get(
                "zero_env_auto_profile"
            )
        ]
        if validated and model.get("path"):
            return create_auto_profile(
                model_id,
                max_model_len=max_model_len,
                ple_offload=ple_offload,
            )
        raise ValueError("This local model has no verified default launch recipe")
    defaults = launch_defaults(model["catalog_id"], model_id)
    if not defaults["can_create"]:
        raise ValueError(
            "; ".join(defaults["reasons"]) or "Finish the verified model download first"
        )
    profile = Profile.model_validate(defaults["profile"]).model_dump()
    validate_features(profile)
    id = (
        "catalog-"
        + hashlib.sha256((model_id + ":" + profile["runtime_id"]).encode()).hexdigest()[:24]
    )
    existing = next(
        (
            p
            for p in db.all_records("profiles")
            if p.get("source") == "catalog-default"
            and p.get("model_path") == profile["model_path"]
            and p.get("runtime_id") == profile["runtime_id"]
            and p.get("catalog_id") == profile["catalog_id"]
        ),
        None,
    )
    if existing:
        # Repeated downloads/visits must preserve the user's edits to this preset.
        validate_features(existing)
        if max_model_len is not None or ple_offload is not None:
            caps = capabilities(existing["model_path"], existing["runtime_id"])
            selected = gpu.selected_devices(existing.get("gpu_uuids") or [])
            return _apply_launch_overrides(
                existing,
                caps,
                selected,
                max_model_len=max_model_len,
                ple_offload=ple_offload,
            )
        return existing
    if db.get("profiles", id):
        # An edited preset may now target a different model. Never launch it from
        # this model's card or overwrite the user's repurposed configuration.
        id = db.uid()
    profile["id"] = id
    db.put("profiles", id, profile)
    if not model.get("default_profile_id"):
        db.patch("models", model_id, {"default_profile_id": id})
    if max_model_len is not None or ple_offload is not None:
        caps = capabilities(
            profile["model_path"],
            profile["runtime_id"],
            catalog_id=profile.get("catalog_id") or None,
        )
        selected = gpu.selected_devices(profile.get("gpu_uuids") or [])
        return _apply_launch_overrides(
            profile,
            caps,
            selected,
            max_model_len=max_model_len,
            ple_offload=ple_offload,
        )
    return profile


def backfill_default_profiles() -> list[str]:
    """Create defaults for downloads completed before a compatible runtime appeared."""
    from .runtimes import _deduplicate_managed_profiles
    from .schemas import migrate_legacy_extra_args

    _deduplicate_managed_profiles()
    # Auto-heal legacy extra_args flags promoted to structured Profile fields
    # (e.g. --default-chat-template-kwargs on 0.7.x Qwen3.8-Flash-Next / 27B presets)
    # and Inkling-2-Mini / Qwen4-35B catalog defaults.
    for prof in db.all_records("profiles"):
        prof_changed = False
        cleaned_extra, migrated_tpl, migrated = migrate_legacy_extra_args(
            prof.get("extra_args"), prof.get("default_chat_template_kwargs")
        )
        if migrated:
            prof["extra_args"] = cleaned_extra
            if migrated_tpl is not None and not prof.get("default_chat_template_kwargs"):
                prof["default_chat_template_kwargs"] = migrated_tpl
            prof_changed = True
        if (
            prof.get("source") == "catalog-default"
            and prof.get("catalog_id") == "thinkingmachines/Inkling-2-Mini"
            and prof.get("max_model_len") == 262144
            and float(prof.get("gpu_memory_utilization") or 0) <= 0.85
        ):
            prof["max_model_len"] = 131072
            prof["gpu_memory_utilization"] = 0.88
            prof["max_num_seqs"] = min(int(prof.get("max_num_seqs") or 4), 4)
            prof_changed = True
        elif (
            prof.get("source") == "catalog-default"
            and prof.get("catalog_id") in QWEN4_35B_MODEL_IDS
        ):
            extra = list(prof.get("extra_args") or [])
            if "--enable-prompt-tokens-details" in extra:
                prof["extra_args"] = [a for a in extra if a != "--enable-prompt-tokens-details"]
                prof_changed = True
            spec = prof.get("speculative_config")
            if (
                isinstance(spec, dict)
                and spec.get("method") == "mtp"
                and spec.get("num_speculative_tokens") == 5
                and (spec.get("sampling_policy") or {}).get("adaptive_mtp") == "on"
            ):
                prof["speculative_config"] = {
                    "method": "mtp",
                    "num_speculative_tokens": 4,
                    "draft_sample_method": "greedy",
                    "attention_backend": "FLASH_ATTN_V100",
                    "use_local_argmax_reduction": True,
                }
                prof_changed = True
            try:
                selected_gpus = gpu.selected_devices(prof.get("gpu_uuids") or []) if prof.get("gpu_uuids") else []
            except ValueError:
                selected_gpus = []
            if _is_32gb_tier(selected_gpus) and prof.get("max_num_batched_tokens") == 2048:
                prof["max_num_batched_tokens"] = 8192
                if prof.get("max_num_seqs") == 4:
                    prof["max_num_seqs"] = 8
                prof_changed = True
        if prof_changed:
            db.put("profiles", prof["id"], prof)
    created = []
    for model in db.all_records("models"):
        if not model.get("catalog_id") or not model_entry(model.get("path", "")):
            continue
        try:
            profile = create_default_profile(model["id"])
        except ValueError:
            continue
        created.append(profile["id"])
    return created


def model_entry(path):
    model = next(
        (
            m
            for m in db.all_records("models")
            if m["path"] == str(Path(path).expanduser().resolve())
        ),
        {},
    )
    if not model.get("verified") or not model.get("file_identity"):
        return None
    folder = Path(model["path"])
    for name, identity in model["file_identity"].items():
        file = folder / name
        if not file.is_file() or [file.stat().st_size, file.stat().st_mtime_ns] != identity:
            return None
    return entry(model.get("catalog_id"))


def _is_qwen38_27b_dflash_eligible(path, runtime) -> bool:
    """True when a local dense 27B Qwen3.5/3.8 checkpoint matches the DFlash2 draft architecture."""
    if not runtime or not runtime.get("validated"):
        return False
    distributions = (runtime.get("capabilities") or {}).get("distributions") or {}
    if distributions and "1cat-vllm" not in distributions:
        return False
    from packaging.version import Version
    from .activation import _runtime_version

    if _runtime_version(runtime) < Version("1.5.1"):
        return False
    folder = Path(path).expanduser()
    cfg_file = folder / "config.json"
    if not cfg_file.is_file():
        return False
    try:
        config = json.loads(cfg_file.read_bytes())
        text = config.get("text_config", config)
        if text.get("model_type") not in {"qwen3_5", "qwen3_5_text"}:
            return False
        if text.get("num_experts"):
            return False
        return (
            text.get("hidden_size") == 5120
            and text.get("num_hidden_layers") == 64
            and text.get("vocab_size") in (None, 248320)
        )
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _is_qwen4_35b_dflash_eligible(path, runtime) -> bool:
    """True when a local Qwen4-35B-A3B checkpoint matches the Qwen4 DFlash2 draft architecture."""
    if not runtime or not runtime.get("validated"):
        return False
    distributions = (runtime.get("capabilities") or {}).get("distributions") or {}
    if distributions and "1cat-vllm" not in distributions:
        return False
    from packaging.version import Version
    from .activation import _runtime_version

    if _runtime_version(runtime) < Version("1.6.0"):
        return False
    folder = Path(path).expanduser()
    cfg_file = folder / "config.json"
    if not cfg_file.is_file():
        return False
    try:
        config = json.loads(cfg_file.read_bytes())
        text = config.get("text_config", config)
        model_type = str(text.get("model_type") or config.get("model_type") or "").lower()
        if model_type not in {"qwen4_moe", "qwen4_moe_text"}:
            return False
        return (
            text.get("hidden_size") == 2048
            and text.get("num_hidden_layers") == 40
            and text.get("vocab_size") in (None, 248320)
        )
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _is_native_v2(runtime: dict | None) -> bool:
    from .runtimes import is_native_v2_runtime

    return is_native_v2_runtime(runtime)


def _native_v2_family_hint(path: str | Path) -> str:
    target = Path(path).expanduser()
    if target.is_file():
        return "gguf"
    cfg_path = native_rt.config_path(target)
    if cfg_path.is_file():
        try:
            cfg = native_rt.read_config(cfg_path)
            text = cfg.get("text_config") if isinstance(cfg.get("text_config"), dict) else cfg
            mt = str(text.get("model_type") or cfg.get("model_type") or "").lower()
            archs = " ".join(str(a).lower() for a in (cfg.get("architectures") or []))
            if "deepseek" in mt or "deepseek" in archs:
                return "deepseek_v41"
            if "mistral5" in mt or "nemochonk" in mt or "mistral5" in archs:
                return "mistral5"
            if "muse_glimmer" in mt or "museglimmer" in archs:
                return "muse_glimmer"
            if "inkling" in mt or "inkling" in archs:
                return "inkling2"
            if "gemma4" in mt or "gemma4" in archs:
                return "gemma4"
            if "qwen4" in mt or "qwen4" in archs:
                return "qwen4_moe"
            if "glm_loop" in mt or "glmloop" in archs or "glm_loop" in archs:
                return "glm_loop"
        except (OSError, ValueError):
            pass
    return "generic"


def _required_runtime_label(item: dict) -> str:
    if item.get("runtime_kind") == "1catrt":
        return "1CatRT (onecat)"
    if item.get("id") in V1_ONLY_CATALOG_IDS or item.get("family") in V1_ONLY_FAMILIES:
        return "Python 1Cat-vLLM (1.x)"
    return "1CatRT / 1Cat-vLLM"


def capabilities(path, runtime_id, catalog_id: str | None = None):
    has_path = bool(str(path or "").strip())
    runtime = db.get("runtimes", runtime_id, {}) if runtime_id else {}
    is_v2 = _is_native_v2(runtime)
    details = _model_capabilities(path, runtime_id, runtime, catalog_id=catalog_id)
    from .engine import _runtime_supports_ple_offload
    from .sm70_profiles import PROFILE_NAME
    from .vram import _host_ram_gb, model_ple_offload_bytes

    recipe = (runtime.get("capabilities") or {}).get("sm70_profiles", {}).get(PROFILE_NAME, {})
    bridge = (runtime.get("capabilities") or {}).get("studio_bridge") or {}
    int8 = bool(
        is_v2
        or recipe.get("args", {}).get("kv_cache_dtype") == "int8_per_token_head"
        or bridge.get("zero_env_auto_profile")
    )
    preferred = (details.get("recommended") or {}).get("kv_cache_dtype")
    if is_v2:
        family_hint = _native_v2_family_hint(path) if has_path else "generic"
        if not preferred:
            target_name = (Path(path).expanduser().name if has_path else str(catalog_id or "")).lower()
            if family_hint == "deepseek_v41":
                preferred = "int8"
            elif family_hint in {"mistral5", "muse_glimmer"}:
                preferred = "fp8_e4m3"
            elif "27b" in target_name:
                preferred = "int8"
            else:
                preferred = "fp16"
    elif int8 and not preferred and has_path:
        # Flash-Next QSA stores host KV separately; Qwen4-35B uses FP16 KV by default
        # (with INT8 KV optionally selectable in the UI for ~2.2M token capacity).
        config_file = Path(path).expanduser() / "config.json"
        try:
            cfg_raw = json.loads(config_file.read_text())
            text_raw = cfg_raw.get("text_config") if isinstance(cfg_raw.get("text_config"), dict) else cfg_raw
            model_type = str(text_raw.get("model_type") or cfg_raw.get("model_type") or "").lower()
        except (OSError, ValueError, AttributeError):
            model_type = None
        preferred = (
            "float16"
            if model_type in {"qwen4_exp", "qwen4_exp_text", "qwen4_moe", "qwen4_moe_text", "inkling2", "inkling2_loop"}
            else "int8_per_token_head"
        )
    spec = family_mtp(runtime, path) if has_path else None
    if spec:
        options = sorted(set(details.get("mtp_token_options", [])) | {1, 2, 3, 4, spec["num_speculative_tokens"]})
        if is_v2:
            options = list(range(1, spec["num_speculative_tokens"] + 1))
        details = {**details, "default_speculative_config": spec, "mtp_token_options": options,
                   "accelerators": list(dict.fromkeys([*details.get("accelerators", []), "mtp"]))}
    elif has_path and Path(path).expanduser().is_dir() and "mtp" in details.get("accelerators", []):
        # Checkpoint exists on disk without valid MTP head weights: do not advertise broken MTP.
        # Keep MTP option on pre-packed .1cw directories where weights live inside rank*.1cw.
        if not (is_v2 and list(Path(path).expanduser().glob("*.1cw"))):
            remaining = [a for a in details.get("accelerators", []) if a != "mtp"]
            default_spec = details.get("default_speculative_config")
            if isinstance(default_spec, dict) and default_spec.get("method") == "mtp":
                default_spec = None
            details = {
                **details,
                "accelerators": remaining,
                "mtp_token_options": [],
                "default_speculative_config": default_spec,
            }
    qwen38_27b_dflash = _is_qwen38_27b_dflash_eligible(path, runtime) if has_path else False
    qwen4_35b_dflash = _is_qwen4_35b_dflash_eligible(path, runtime) if has_path else False
    if (qwen38_27b_dflash or qwen4_35b_dflash) and "dflash" not in details.get("accelerators", []):
        details = {
            **details,
            "accelerators": list(dict.fromkeys([*details.get("accelerators", []), "dflash"])),
        }
    if is_v2 and "dflash" in details.get("accelerators", []) and "dflash2" not in details.get("accelerators", []):
        details = {
            **details,
            "accelerators": list(dict.fromkeys([*details.get("accelerators", []), "dflash2"])),
        }
    if "dflash" in details.get("accelerators", []):
        from .jobs import TERMINAL
        from .sm70_profiles import default_speculation, qualified_draft, release_profile

        release_draft_repo = release_profile(runtime)["draft"]["repo"]
        if (
            details.get("draft_repo_id")
            and details.get("draft_repo_id") != release_draft_repo
        ) or qwen4_35b_dflash:
            draft_id = details.get("draft_repo_id") or QWEN4_35B_DRAFT_REPO
            approved = entry(draft_id) or {}
            draft_bytes = sum(f.get("bytes", 0) for f in approved.get("files", [])) or None
            active_draft_job = next(
                (
                    j["id"]
                    for j in db.all_records("jobs")
                    if j.get("kind") == "download_model"
                    and j.get("state") not in TERMINAL
                    and j.get("payload", {}).get("repo_id") == draft_id
                ),
                None,
            )
            if draft_id == QWEN4_35B_DRAFT_REPO:
                local_draft = _find_qwen4_35b_draft()
                draft_spec = (
                    {"method": "dflash2", "num_speculative_tokens": 7, "dynamic": True}
                    if is_v2
                    else dict(QWEN4_35B_DFLASH_SPEC)
                )
            else:
                local_draft = next((
                    m["path"] for m in db.all_records("models")
                    if m.get("catalog_id") == draft_id and model_entry(m["path"])
                ), None)
                draft_spec = details.get("draft_speculative_config") or (
                    {"method": "dflash2", "num_speculative_tokens": 7, "dynamic": True}
                    if is_v2
                    else None
                )
            details = {
                **details,
                "draft_repo_id": draft_id,
                "draft_local_path": local_draft,
                "draft_speculative_config": draft_spec,
                "draft_download_revision": approved.get("revision"),
                "draft_bytes": draft_bytes,
                "draft_job_id": active_draft_job,
            }
        else:
            draft = release_profile(runtime)["draft"]
            if details.get("draft_repo_id") == draft["repo"] or (
                not details.get("draft_repo_id")
                and ((spec and spec["num_speculative_tokens"] == 4) or qwen38_27b_dflash)
            ):
                approved = entry(draft["repo"]) or {}
                draft_bytes = sum(f.get("bytes", 0) for f in approved.get("files", [])) or None
                active_draft_job = next(
                    (
                        j["id"]
                        for j in db.all_records("jobs")
                        if j.get("kind") == "download_model"
                        and j.get("state") not in TERMINAL
                        and j.get("payload", {}).get("repo_id") == draft["repo"]
                    ),
                    None,
                )
                details = {
                    **details,
                    "draft_repo_id": draft["repo"],
                    "draft_local_path": qualified_draft(runtime),
                    "draft_speculative_config": (
                        {"method": "dflash2", "num_speculative_tokens": 7, "dynamic": True}
                        if is_v2
                        else default_speculation(runtime, "")
                    ),
                    "draft_download_revision": draft["modelscope_revision"]
                    if approved.get("revision") == draft["modelscope_revision"]
                    else None,
                    "draft_bytes": draft_bytes,
                    "draft_job_id": active_draft_job,
                }
    if is_v2 and has_path and Path(path).expanduser().is_dir() and not details.get("draft_local_path") and not details.get("bundled_dflash2"):
        target = Path(path).expanduser()
        tname = target.name.lower()
        is_verified_target = bool(model_entry(path))
        if not is_verified_target and "muse" in tname and "glimmer" in tname:
            want_nvfp4 = "nvfp4" in tname
            muse_draft_repo = (
                "meta-models/Muse-Glimmer-1.5-30B-NVFP4-assistant"
                if want_nvfp4
                else "meta-models/Muse-Glimmer-1.5-30B-assistant"
            )
            matched_draft = None
            for m in db.all_records("models"):
                if m.get("role") != "draft" or not m.get("path"):
                    continue
                mname = str(m.get("name") or Path(m["path"]).name).lower()
                if "muse" in mname and "glimmer" in mname and ("nvfp4" in mname) == want_nvfp4:
                    matched_draft = m["path"]
                    break
            approved = entry(muse_draft_repo) or {}
            draft_bytes = sum(f.get("bytes", 0) for f in approved.get("files", [])) or None
            details = {
                **details,
                "accelerators": list(dict.fromkeys([*details.get("accelerators", []), "dflash", "dflash2"])),
                "draft_repo_id": details.get("draft_repo_id") or muse_draft_repo,
                "draft_local_path": matched_draft,
                "draft_speculative_config": {
                    "method": "dflash",
                    "model": matched_draft or "",
                    "num_speculative_tokens": 7,
                },
                "draft_download_revision": approved.get("revision"),
                "draft_bytes": details.get("draft_bytes") or draft_bytes,
            }
        elif not is_verified_target:
            for m in db.all_records("models"):
                if m.get("role") == "draft" and m.get("path"):
                    mname = str(m.get("name") or "").lower()
                    if ("flash-next" in tname or "flashnext" in tname) and ("flash" in mname and "dflash" in mname):
                        details = {
                            **details,
                            "accelerators": list(dict.fromkeys([*details.get("accelerators", []), "dflash", "dflash2"])),
                            "draft_local_path": m["path"],
                            "draft_speculative_config": {"method": "dflash2", "num_speculative_tokens": 7, "dynamic": True},
                        }
                        break
                    if "inkling" in tname and ("dspark" in mname or "dflash" in mname):
                        details = {
                            **details,
                            "accelerators": list(dict.fromkeys([*details.get("accelerators", []), "dspark"])),
                            "draft_local_path": m["path"],
                            "draft_speculative_config": {"method": "dspark", "num_speculative_tokens": 7, "dynamic": True},
                        }
                        break
    target_path = Path(path).expanduser() if has_path else None
    verified_item = (
        model_entry(path) if (target_path and target_path.is_dir()) else (entry(catalog_id) if catalog_id else None)
    )
    ple_bytes = (
        model_ple_offload_bytes(path, verified_item["id"] if verified_item else None)
        if (target_path and target_path.is_dir())
        else 0
    )
    has_ple_ngram = ple_bytes > 0
    host_ram_total_gb, host_ram_avail_gb = (
        _host_ram_gb() if (has_ple_ngram or is_v2) else (0.0, 0.0)
    )
    ple_offload_supported = (
        False
        if is_v2
        else _runtime_supports_ple_offload(
            runtime, (runtime.get("capabilities") or {}).get("serve_flags")
        )
    )
    max_context = _model_max_context(path, verified_item) if has_path else (
        verified_item.get("max_context") if verified_item else None
    )
    v2_extra = {}
    if is_v2:
        family_hint = _native_v2_family_hint(path) if has_path else "generic"
        serve_flags = set((runtime.get("capabilities") or {}).get("serve_flags") or [])
        is_v2_1_plus = bool({"--prefill-lane", "--qsa-index", "--l3-nvme-gb"} & serve_flags)
        detected_mmproj: list[str] = []
        if target_path and target_path.is_file() and "--mmproj" in serve_flags:
            try:
                detected_mmproj = [
                    str(p.resolve())
                    for p in sorted(target_path.parent.glob("*mmproj*.gguf"))
                    if p.is_file()
                ][:8]
            except OSError:
                detected_mmproj = []
        v2_extra = {
            "native_v2": True,
            "kv_codecs": (
                ["int8"]
                if family_hint == "deepseek_v41"
                else ["fp16", "int8", "fp8_e4m3", "tq4_nc", "nvfp4"]
            ),
            "supports_hicache": is_v2_1_plus or family_hint != "deepseek_v41",
            "supports_hicache_auto": is_v2_1_plus,
            "supports_compact_prefill_lane": "--compact-prefill-lane" in serve_flags,
            "supports_prefill_lane_opt_in": "--prefill-lane" in serve_flags,
            "supports_qsa_index": (
                "--qsa-index" in serve_flags and family_hint == "qwen4_moe"
            ),
            "supports_mmproj": (
                "--mmproj" in serve_flags and bool(target_path and target_path.is_file())
            ),
            "detected_mmproj_files": detected_mmproj,
        }
    return {
        **details,
        **v2_extra,
        "max_context": max_context,
        "default_kv_cache_dtype": preferred or "auto",
        "int8_kv_available": int8,
        "has_ple_ngram": has_ple_ngram,
        "ple_ngram_bytes": ple_bytes,
        "ple_offload_supported": ple_offload_supported,
        "host_ram_total_gb": host_ram_total_gb,
        "host_ram_available_gb": host_ram_avail_gb,
    }


def _model_capabilities(path, runtime_id, runtime, catalog_id: str | None = None):
    is_v2 = _is_native_v2(runtime)
    has_path = bool(str(path or "").strip())
    target = Path(path).expanduser().resolve() if has_path else None
    if target and target.is_dir():
        from .models import muse_pack_metadata

        muse = muse_pack_metadata(target)
        if muse:
            draft = muse.get("has_dflash2") is True
            has_vision = bool(muse.get("has_vision") or muse.get("vision"))
            return {
                "verified": True,
                "runtime_compatible": is_v2,
                "runtime_mismatch_reason": (
                    ""
                    if is_v2
                    else "需要运行环境 / Requires runtime: 1CatRT (onecat)"
                ),
                "vision": has_vision,
                "max_images": 4 if has_vision else 0,
                "vision_reason": (
                    ""
                    if has_vision
                    else "当前 Muse 推理包未包含视觉编码器 / This Muse pack does not include vision weights"
                ),
                "tool_parser": "muse_glimmer",
                "tool_reason": "",
                "accelerators": ["dflash", "dflash2"] if draft else [],
                "bundled_dflash2": draft,
                "mtp_token_options": [],
                "default_speculative_config": (
                    {"method": "dflash2", "num_speculative_tokens": 7, "dynamic": True}
                    if draft
                    else None
                ),
                "reason": "",
                "recommended": {},
            }
    item = (model_entry(path) if (target and target.is_dir()) else None) or (
        entry(catalog_id) if (not has_path and catalog_id) else None
    )
    if item:
        matched = bool(runtime and runtime_matches(item, runtime))
        if matched or not has_path:
            from .sm70_profiles import MODEL_IDS, default_speculation, recommendation

            accelerators = list(item.get("accelerators", []))
            if is_v2 and "dflash" in accelerators and "dflash2" not in accelerators:
                accelerators.append("dflash2")
            req_rt = _required_runtime_label(item)
            return {
                "verified": True,
                "runtime_compatible": matched,
                "runtime_mismatch_reason": (
                    ""
                    if matched
                    else f"需要运行环境 / Requires runtime: {req_rt}"
                ),
                "tool_parser": item.get("tool_parser"),
                "tool_reason": item.get("tool_reason")
                or (
                    ""
                    if item.get("tool_parser")
                    else (
                        "当前检查点与运行环境没有已验证的工具解析器 / "
                        "No validated tool parser for this checkpoint and runtime"
                    )
                ),
                "vision": item.get("vision", False),
                "vision_reason": item.get("vision_reason")
                or (
                    ""
                    if item.get("vision")
                    else (
                        "当前检查点与运行环境尚未验证图片输入 / "
                        "Image input is not validated for this checkpoint and runtime"
                    )
                ),
                "max_images": item.get("max_images", 4),
                "accelerators": accelerators,
                "mtp_token_options": [1, 2, 3, 4] if "mtp" in accelerators else [],
                "default_speculative_config": copy.deepcopy(item.get("default_speculative_config")),
                "draft_repo_id": item.get("draft_repo_id"),
                "recommended": recommendation(runtime)
                if item["id"] in MODEL_IDS and not is_v2
                else item.get("recommended", {}),
                "draft_speculative_config": default_speculation(runtime, "")
                if item["id"] in MODEL_IDS and not is_v2
                else copy.deepcopy(item.get("draft_speculative_config")),
                "reason": item.get("vision_reason", ""),
                "evidence": item["evidence"],
            }
    if not has_path:
        return {
            "verified": False,
            "runtime_compatible": bool(runtime),
            "runtime_mismatch_reason": "",
            "vision": False,
            "max_images": 0,
            "tool_parser": None,
            "tool_reason": "",
            "accelerators": [],
            "mtp_token_options": [],
            "default_speculative_config": None,
            "vision_reason": "",
            "reason": "",
            "recommended": {},
        }
    if is_v2:
        runtime_compatible = True
        runtime_mismatch_reason = ""
        if target.is_file():
            inferred_parser = "auto"
            serve_flags = set((runtime.get("capabilities") or {}).get("serve_flags") or [])
            has_mmproj = "--mmproj" in serve_flags and any(
                p.is_file() for p in target.parent.glob("*mmproj*.gguf")
            )
            inferred_vision, inferred_max_images = (True, 4) if has_mmproj else (False, 0)
            local_accels: list[str] = ["dflash", "dflash2"]
            local_mtp: list[int] = []
        else:
            inferred_parser = _infer_local_tool_parser(target, runtime) or "auto"
            inferred_vision, inferred_max_images = _infer_local_vision(target, runtime)
            is_pack = bool(list(target.glob("*.1cw")))
            cfg_p = native_rt.config_path(target)
            is_mistral_tekken = cfg_p.name == "params.json"
            model_type_lc = ""
            archs_lc = ""
            if cfg_p.is_file():
                try:
                    raw_cfg = native_rt.read_config(cfg_p)
                    text_cfg = raw_cfg.get("text_config") if isinstance(raw_cfg.get("text_config"), dict) else raw_cfg
                    model_type_lc = str(text_cfg.get("model_type") or raw_cfg.get("model_type") or "").lower()
                    archs_lc = " ".join(str(a).lower() for a in (raw_cfg.get("architectures") or []))
                except (OSError, ValueError):
                    pass
            if model_type_lc in {"glm4", "glm4_moe", "glm4_moe_lite", "glm_moe_dsa", "glm5", "qwen3_moe"}:
                runtime_compatible = False
                runtime_mismatch_reason = "需要运行环境 / Requires runtime: Python 1Cat-vLLM (1.x)"
            local_accels = []
            local_mtp = []
            if is_mistral_tekken or "mistral5" in model_type_lc:
                # Let family_mtp decide real MTP3 eligibility from consolidated index.
                pass
            elif is_pack:
                # Pre-packed .1cw directories may bundle DFlash2, DSpark, or MTP heads inside rank*.1cw.
                local_accels = ["dflash", "dflash2", "dspark", "mtp"]
                local_mtp = [1, 2, 3, 4, 5, 6, 7]
            else:
                if "inkling" in model_type_lc or "inkling" in archs_lc:
                    local_accels.append("dspark")
                if model_type_lc in {
                    "muse_glimmer",
                    "muse_glimmer_text",
                    "qwen4_moe",
                    "qwen4_moe_text",
                    "qwen4_exp",
                    "qwen4_exp_text",
                    "qwen3_5",
                    "qwen3_5_text",
                    "qwen3_5_moe",
                    "qwen3_5_moe_text",
                    "qwen3_8",
                    "qwen3_8_text",
                }:
                    local_accels.extend(["dflash", "dflash2"])
        return {
            "verified": True,
            "runtime_compatible": runtime_compatible,
            "runtime_mismatch_reason": runtime_mismatch_reason,
            "vision": inferred_vision,
            "max_images": inferred_max_images,
            "tool_parser": inferred_parser,
            "tool_reason": "",
            "accelerators": local_accels,
            "mtp_token_options": local_mtp,
            "default_speculative_config": None,
            "vision_reason": (
                ""
                if inferred_vision
                else (
                    "当前检查点不包含视觉塔 / "
                    "Checkpoint does not include a vision tower"
                )
            ),
            "reason": "",
            "recommended": {},
        }
    # Local validation belongs to this installation and exact file identity, never
    # grants a family-wide or public download-directory verification badge.
    folder = Path(path).expanduser().resolve()
    cfg = folder / "config.json"
    if cfg.is_file():
        digest = hashlib.sha256(cfg.read_bytes()).hexdigest()
        record = db.get("model_validation", digest + ":" + runtime_id, {})
        inherited_from = None
        if not record or record.get("model_path") != str(folder):
            # Validation belongs to these exact files, not to one engine version:
            # the runtime may be upgraded or replaced by any other build.
            with db.connect() as conn:
                rows = conn.execute(
                    "SELECT id, data FROM records WHERE bucket=? AND id LIKE ?",
                    ("model_validation", digest + ":%"),
                ).fetchall()
            for candidate_id, raw in rows:
                candidate = json.loads(raw)
                if candidate.get("model_path") == str(folder):
                    record, inherited_from = candidate, candidate_id.split(":", 1)[1]
                    break
        if record and record.get("model_path") == str(folder):
            files = {
                f.name: [f.stat().st_size, f.stat().st_mtime_ns]
                for f in folder.iterdir()
                if f.suffix in {".safetensors", ".bin", ".json"}
            }
            if files == record.get("files"):
                result = dict(record["capabilities"])
                if inherited_from:
                    result["inherited_from"] = inherited_from
                accelerators = result.get("accelerators", [])
                result.setdefault(
                    "mtp_token_options", [1, 2, 3, 4] if "mtp" in accelerators else []
                )
                result.setdefault(
                    "tool_reason",
                    ""
                    if result.get("tool_parser")
                    else "当前本地验证没有工具解析器 / Local validation has no tool parser",
                )
                result.setdefault(
                    "vision_reason",
                    ""
                    if result.get("vision")
                    else "当前本地验证没有图片输入 / Local validation has no image input",
                )
                return result
    if native_rt.is_native(runtime):
        try:
            config = native_rt.read_config(native_rt.config_path(folder))
        except (OSError, ValueError):
            config = {}
        model_type = config.get("model_type")
        inferred_parser = model_type if model_type in native_rt.MODEL_TYPES else None
        inferred_vision = model_type == "mistral5" and bool(config.get("vision_encoder"))
        inferred_max_images = 4 if inferred_vision else 0
    else:
        inferred_parser = _infer_local_tool_parser(folder, runtime)
        inferred_vision, inferred_max_images = _infer_local_vision(folder, runtime)
    inferred_extras = _infer_local_qwen4_extra_args(folder, runtime)
    return {
        "verified": False,
        "vision": inferred_vision,
        "max_images": inferred_max_images,
        "tool_parser": inferred_parser,
        "tool_reason": (
            ""
            if inferred_parser
            else (
                "当前检查点与运行环境尚未验证工具调用 / "
                "Tool calling is not validated for this checkpoint and runtime"
            )
        ),
        "accelerators": [],
        "mtp_token_options": [],
        "vision_reason": (
            ""
            if inferred_vision
            else (
                "当前检查点与运行环境尚未验证图片输入 / "
                "Image input is not validated for this checkpoint and runtime"
            )
        ),
        "reason": (
            "尚无此检查点与运行环境的验证记录 / "
            "No validation for this checkpoint and runtime"
        ),
        "recommended": {"extra_args": inferred_extras} if inferred_extras else {},
    }


def _model_max_context(path: str | None, verified_item: dict | None = None) -> int | None:
    if path:
        target = Path(path).expanduser()
        cfg_path = native_rt.config_path(target) if target.is_dir() else None
        if cfg_path and cfg_path.is_file():
            try:
                cfg = native_rt.read_config(cfg_path)
                text = cfg.get("text_config") if isinstance(cfg.get("text_config"), dict) else cfg
                raw = cfg.get("max_position_embeddings") or text.get("max_position_embeddings")
                if isinstance(raw, int) and raw >= 512:
                    return raw
            except (OSError, ValueError, AttributeError):
                pass
    if verified_item:
        if isinstance(verified_item.get("max_context"), int) and verified_item["max_context"] >= 512:
            return int(verified_item["max_context"])
        if verified_item.get("id") in QWEN4_35B_MODEL_IDS:
            return 1048576
    return None


def _infer_local_vision(folder: Path, runtime: dict) -> tuple[bool, int]:
    """Detect native multimodal vision support on locally imported checkpoints."""
    if not folder.is_dir():
        return False, 0
    if _is_native_v2(runtime):
        manifest_path = folder / "manifest.json"
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text())
                if manifest.get("has_vision") or isinstance(manifest.get("vision_config"), dict):
                    return True, 0
            except (OSError, ValueError):
                pass
    cfg_path = native_rt.config_path(folder)
    if not cfg_path.is_file():
        return False, 0
    try:
        cfg = native_rt.read_config(cfg_path)
    except (OSError, ValueError):
        return False, 0
    model_type = str(cfg.get("model_type") or "").lower()
    if model_type == "mistral5":
        return (True, 4) if bool(cfg.get("vision_encoder")) else (False, 0)
    if model_type in {"muse_glimmer", "muse_glimmer_text"}:
        if _is_native_v2(runtime) and isinstance(cfg.get("vision_config"), dict):
            return True, 4
        return False, 0
    if not isinstance(cfg.get("vision_config"), dict):
        return False, 0
    if _is_native_v2(runtime):
        return True, 0
    archs = {str(a).lower() for a in (cfg.get("architectures") or [])}
    supported_vl = {
        "qwen4moeforconditionalgeneration",
        "qwen4expforconditionalgeneration",
        "qwen3_5forconditionalgeneration",
        "qwen3_5moeforconditionalgeneration",
        "qwen3vlforconditionalgeneration",
        "qwen2_5_vlforconditionalgeneration",
    }
    if archs & supported_vl:
        return True, 4
    return False, 0


def _infer_local_qwen4_extra_args(folder: Path, runtime: dict) -> list[str]:
    """Ensure locally imported Qwen4 checkpoints keep required parser/SSM/remote-code flags."""
    cfg_path = folder / "config.json"
    if not cfg_path.is_file():
        return []
    try:
        cfg = json.loads(cfg_path.read_text())
    except (OSError, ValueError):
        return []
    text = cfg.get("text_config") if isinstance(cfg.get("text_config"), dict) else cfg
    model_type = str(text.get("model_type") or cfg.get("model_type") or "").lower()
    if model_type in {"qwen4_moe", "qwen4_moe_text", "qwen4_exp", "qwen4_exp_text"}:
        return [
            "--trust-remote-code",
            "--mamba-ssm-cache-dtype",
            "float32",
            "--reasoning-parser",
            "qwen3",
        ]
    return []


def _infer_local_tool_parser(folder: Path, runtime: dict) -> str | None:
    """Infer a compatible tool-call parser for locally imported checkpoints."""
    caps = (runtime or {}).get("capabilities") or {}
    bridge = caps.get("studio_bridge") or {}
    serve_flags = caps.get("serve_flags") or []
    is_v2 = _is_native_v2(runtime)
    if not (is_v2 or bridge.get("zero_env_auto_profile") or "--tool-call-parser" in serve_flags):
        return None
    cfg_path = native_rt.config_path(folder)
    if not cfg_path.is_file():
        return None
    try:
        cfg = native_rt.read_config(cfg_path)
    except (OSError, ValueError):
        return None
    model_type = str(cfg.get("model_type") or "").lower()
    text_type = str((cfg.get("text_config") or {}).get("model_type") or "").lower()
    archs = " ".join(str(a).lower() for a in (cfg.get("architectures") or []))
    if model_type in native_rt.MODEL_TYPES:
        return model_type
    if (
        model_type in {"qwen3_5", "qwen3_5_text", "qwen3_5_moe", "qwen3", "qwen3_moe", "qwen3_next", "qwen4_exp", "qwen4_exp_text", "qwen4_moe", "qwen4_moe_text"}
        or text_type in {"qwen3_5_text", "qwen3_5_moe_text", "qwen3", "qwen4_exp_text", "qwen4_moe_text"}
        or "qwen3" in archs
        or "qwen4" in archs
    ):
        return "qwen3_coder"
    if model_type in {"qwen2", "qwen2_moe", "qwen2_vl", "qwen2_5_vl"} or "qwen2" in archs:
        return "hermes"
    if model_type in {"glm4", "glm4_moe", "glm4_moe_lite"} or "glm4" in archs:
        return "glm45"
    if "deepseek" in model_type or "deepseek" in archs:
        return "deepseek_v3"
    if "inkling" in model_type or "inkling" in archs:
        return "inkling"
    if is_v2 and ("gemma" in model_type or "gemma" in archs):
        return "gemma4"
    return None


def validate_features(profile, *, default_fields=()):
    from .portable_gpu import rebind_profile

    rebind_profile(profile)
    selected = gpu.selected_devices(profile["gpu_uuids"]) if profile["gpu_uuids"] else []
    runtime = db.get("runtimes", profile["runtime_id"], {})
    native_v2 = _is_native_v2(runtime)
    caps = capabilities(
        profile["model_path"],
        profile["runtime_id"],
        catalog_id=profile.get("catalog_id") or None,
    )
    if caps.get("runtime_compatible") is False:
        raise ValueError(
            caps.get("runtime_mismatch_reason")
            or "Selected runtime is not compatible with this checkpoint"
        )
    if default_fields:
        settings = managed_settings(caps.get("recommended") or {}, caps.get("tool_parser"),
                                    caps.get("vision"), selected,
                                    profile.get("catalog_id") or Path(profile["model_path"]).name)
        profile.update({key: value for key, value in settings.items() if key in default_fields})
    if any(d.get("compute_capability") == [7, 0] for d in selected):
        profile["dtype"] = "half"
    elif profile["dtype"] == "bfloat16" and any(
        (d.get("compute_capability") or [0])[0] < 8 for d in selected
    ):
        raise ValueError("Selected GPUs do not support BF16; use FP16")
    registered = next(
        (
            m
            for m in db.all_records("models")
            if m["path"] == str(Path(profile["model_path"]).expanduser().resolve())
        ),
        {},
    )
    if registered.get("role") == "draft":
        raise ValueError(
            "Select this companion draft checkpoint in DFlash2 settings for your chat model"
        )
    if registered.get("catalog_id") and not profile.get("catalog_id"):
        profile["catalog_id"] = registered["catalog_id"]
    if profile.get("catalog_id") and not native_v2:
        item = model_entry(profile["model_path"])
        if not item or item["id"] != profile["catalog_id"]:
            raise ValueError("Verified checkpoint does not match the selected local model")
        reasons = compatibility(item, profile["runtime_id"], selected)
        if reasons:
            # Deviating from the verified topology is the operator's call; the
            # preset reports it as a recommendation instead of refusing to run.
            raise ValueError("; ".join(reasons))
    if profile.get("tool_calling") and not (
        native_v2 and profile.get("tool_parser") in (None, "", "auto", caps.get("tool_parser"))
    ) and (
        not caps.get("tool_parser") or profile.get("tool_parser") != caps["tool_parser"]
    ):
        raise ValueError("Tool parser is not validated for this checkpoint and runtime")
    if profile.get("vision_enabled") and not caps.get("vision"):
        raise ValueError("Vision is not validated for this checkpoint and runtime")
    spec = profile.get("speculative_config")
    if spec:
        if spec.get("method") not in caps.get("accelerators", []):
            raise ValueError("Acceleration is not validated for this checkpoint and runtime")
        if native_v2:
            if spec.get("method") in {"dflash", "dflash2"}:
                if caps.get("bundled_dflash2"):
                    pass
                else:
                    expected = caps.get("draft_repo_id")
                    if not spec.get("model") and not spec.get("dflash2_dir") and caps.get("draft_local_path"):
                        spec["model"] = caps["draft_local_path"]
                    if expected and (entry(expected) or {}).get("runtime_kind") == "1catrt":
                        draft = Path(str(spec.get("model") or spec.get("dflash2_dir") or "")).expanduser()
                        if (
                            not draft.is_absolute()
                            or not (draft / "config.json").is_file()
                            or not (list(draft.glob("*.safetensors")) or list(draft.glob("*.bin")))
                        ):
                            raise ValueError(
                                "The matching DFlash2 draft must finish downloading and verification"
                            )
                        if model_entry(profile["model_path"]) and (model_entry(draft) or {}).get("id") != expected:
                            raise ValueError("Draft does not match the verified Muse-Glimmer recipe")
                        width = (caps.get("draft_speculative_config") or {}).get("num_speculative_tokens", 7)
                        if spec.get("num_speculative_tokens") != width:
                            raise ValueError(f"Muse-Glimmer DFlash2 requires a draft width of {width}")
            elif spec.get("method") == "mtp":
                count = spec.get("num_speculative_tokens")
                if isinstance(count, bool) or count not in caps.get("mtp_token_options", []):
                    options = [str(n) for n in caps.get("mtp_token_options", [])]
                    allowed = " or ".join([", ".join(options[:-1]), options[-1]]) if len(options) > 1 else ", ".join(options)
                    raise ValueError(f"MTP speculative tokens must be one of {allowed}")
            return profile
        if spec.get("method") == "dflash":
            if not spec.get("model") and caps.get("draft_local_path"):
                spec["model"] = caps["draft_local_path"]
            draft = Path(str(spec.get("model", ""))).expanduser()
            if (
                not draft.is_absolute()
                or not (draft / "config.json").is_file()
                or not (list(draft.glob("*.safetensors")) or list(draft.glob("*.bin")))
            ):
                raise ValueError(
                    "The matching DFlash2 draft must finish downloading and verification"
                )
            expected = caps.get("draft_repo_id")
            registered = next(
                (m for m in db.all_records("models") if m["path"] == str(draft.resolve())), {}
            )
            if expected == QWEN4_35B_DRAFT_REPO:
                matches_q4_draft = (
                    registered.get("repo_id") == expected
                    or registered.get("catalog_id") == expected
                    or _is_qwen4_35b_dflash_draft_dir(draft.resolve())
                )
                if not matches_q4_draft:
                    raise ValueError("Draft does not match the verified Qwen4-35B DFlash2 recipe")
            elif expected and (entry(expected) or {}).get("runtime_kind") == "1catrt":
                if (model_entry(draft) or {}).get("id") != expected:
                    raise ValueError("Draft does not match the verified Muse-Glimmer recipe")
                width = caps["draft_speculative_config"]["num_speculative_tokens"]
                if spec.get("num_speculative_tokens") != width:
                    raise ValueError(f"Muse-Glimmer DFlash2 requires a draft width of {width}")
            elif expected and registered.get("repo_id") != expected:
                raise ValueError("Draft does not match the verified DFlash2 recipe")
            from .sm70_profiles import MODEL_IDS, qualified_draft, release_profile

            if profile.get("catalog_id") in MODEL_IDS:
                draft_recipe = release_profile(db.get("runtimes", profile["runtime_id"], {}))[
                    "draft"
                ]
                if (
                    qualified_draft(
                        db.get("runtimes", profile["runtime_id"], {}), str(draft.resolve())
                    )
                    is None
                ):
                    raise ValueError(
                        "Download the pinned release DFlash2 draft revision before starting"
                    )
                spec["revision"] = draft_recipe["revision"]
            else:
                spec.pop("revision", None)
        elif spec.get("method") == "mtp":
            count = spec.get("num_speculative_tokens")
            if isinstance(count, bool) or count not in caps.get("mtp_token_options", []):
                options = [str(n) for n in caps.get("mtp_token_options", [])]
                allowed = " or ".join([", ".join(options[:-1]), options[-1]]) if len(options) > 1 else ", ".join(options)
                raise ValueError(f"MTP speculative tokens must be one of {allowed}")
    return profile
