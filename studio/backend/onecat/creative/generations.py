# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""One prompt-first preparation flow, reusing canvas runs and native services."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import threading
import time
from pathlib import Path

import psutil
from fastapi import HTTPException
from pydantic import Field, StrictBool, model_validator

from .. import db, engine, gpu
from ..config import state_root
from ..jobs import TERMINAL, Cancelled, Job, create_job, list_jobs, request_cancel
from . import assets, components, fasth3, h3_image, h3_video, presets, runs, services
from .output_sizes import (
    H3_SIZES,
    IMAGE_SIZES,
    SMALL_H3_RECIPES,
    SMALL_SHORT_EDGE,
    h3_sizes,
    service_sizes,
)
from .schema import Document, Edge, Node, Parameters, Service, Strict
from .store import require

H3_VARIANTS = {
    "h3": ("turbo4", 4),  # Preserve the original model ID and saved drafts.
    "h3-turbo8": ("turbo8", 8),
    "h3-int8-20step": ("base", 20),
}


def is_base_variant(identity):
    """The undistilled model owns no adapter, so the official table governs it."""
    variant = H3_VARIANTS.get(identity)
    return bool(variant) and variant[0] == "base"


def output_sizes_for(identity, partition):
    return h3_sizes(identity, partition, base=is_base_variant(identity))

MODELS = [
    {
        "id": h3_video.INT8_MODEL_ID,
        "name": h3_video.VARIANTS[h3_video.INT8_MODEL_ID]["name"],
        "kind": "video",
        "default": True,
        "recipe": h3_video.VARIANTS[h3_video.INT8_MODEL_ID]["recipe"],
        "gpu_count": 2,
        "sizes": h3_video.H3_VIDEO_SIZES,
        "frames": h3_video.H3_VIDEO_FRAMES,
        "fps": h3_video.DEFAULT_FPS,
        "partition": "ref2va",
    },
    {
        "id": "h3",
        "name": "MiniMax-H3 + LightX2V Turbo 4step",
        "kind": "video",
        "default": False,
        "recipe": "Turbo 4",
        "gpu_count": 4,
        "sizes": H3_SIZES,
        "frames": [107, 147, 243, 360],
        "fps": 24,
    },
    {
        "id": h3_image.INT8_MODEL_ID,
        "name": h3_image.VARIANTS[h3_image.INT8_MODEL_ID]["name"],
        "kind": "image",
        "default": True,
        "recipe": h3_image.VARIANTS[h3_image.INT8_MODEL_ID]["recipe"],
        "gpu_count": 2,
        "sizes": h3_image.H3_IMAGE_SIZES,
        "frames": [],
    },
    {
        "id": h3_image.NVFP4_MODEL_ID,
        "name": h3_image.VARIANTS[h3_image.NVFP4_MODEL_ID]["name"],
        "kind": "image",
        "default": False,
        "recipe": h3_image.VARIANTS[h3_image.NVFP4_MODEL_ID]["recipe"],
        "gpu_count": 2,
        "sizes": h3_image.H3_IMAGE_SIZES,
        "frames": [],
    },
    {
        "id": "z-image-turbo",
        "name": "Z-Image Turbo",
        "kind": "image",
        "default": False,
        "recipe": "Turbo",
        "gpu_count": 1,
        "sizes": IMAGE_SIZES,
        "frames": [],
    },
    {
        "id": "z-image",
        "name": "Z-Image",
        "kind": "image",
        "default": False,
        "recipe": "Original",
        "gpu_count": 1,
        "sizes": IMAGE_SIZES,
        "frames": [],
    },
]
for identity, name, recipe in (
    ("h3-turbo8", "MiniMax-H3 + LightX2V Turbo 8step", "Turbo 8"),
    ("h3-int8-20step", "MiniMax-H3 INT8 ConvRot · 20 步采样", "INT8 · 20 steps"),
):
    MODELS.insert(
        2 if identity == "h3-turbo8" else 3,
        {
            **MODELS[1],
            "id": identity,
            "name": name,
            "recipe": recipe,
            "default": False,
        },
    )


def configured_models():
    """Also expose native configurations; never assume every H3 weight is INT8."""
    for service in db.all_records("creative_services"):
        if service.get("kind") != "h3-local":
            continue
        if presets.model_id(service) is not None:
            continue  # Already represented by a bundled checkpoint/adapter recipe.
        runtime = db.get("runtimes", service.get("runtime_id"), {})
        if h3_video.is_checkpoint(service.get("checkpoint")):
            if not h3_video.supported(runtime):
                continue
        elif not workbench_runtime(runtime, "h3-local"):
            continue
        yield {
            **MODELS[1],
            "id": "native:" + service["id"],
            "name": service["name"],
            "default": False,
            "recipe": None,
            "service_id": service["id"],
            "partition": service["partition"],
            "gpu_count": len(service["gpu_uuids"]),
            "sizes": service_sizes(service),
            "text_only": fasth3.is_service(service),
        }


MODELS.insert(4, {
    **MODELS[1], "id": fasth3.MODEL_ID,
    "name": "Minimax-H3",
    "default": False, "recipe": "FastH3 Data-Free", "sizes": fasth3.SIZES,
    "frames": fasth3.FRAMES, "text_only": True,
})


def model_definition(identity):
    built_in = next((m for m in MODELS if m["id"] == identity), None)
    return built_in or next((m for m in configured_models() if m["id"] == identity), None)


def is_video(identity):
    return (model_definition(identity) or {}).get("kind") == "video"


def configuration_digest(service):
    return hashlib.sha256(json.dumps(service, sort_keys=True).encode()).hexdigest()


class Reference(Strict):
    asset_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    role: str = Field(pattern=r"^(first|last|reference)$")


class Intent(Strict):
    model: str = "h3"
    prompt: str = Field(min_length=1, max_length=20000)
    width: int = 1344
    height: int = 768
    num_frames: int = 107
    seed: int = Field(default=42, ge=0, le=2147483647)
    min_generation_area: int | None = Field(default=None, ge=1024, le=4194304)
    ref_image_size: str | None = Field(default=None, pattern=r"^(match|max)$")
    references: list[Reference] = Field(default_factory=list, max_length=12)
    fast: StrictBool = False

    @model_validator(mode="after")
    def valid(self):
        model = model_definition(self.model)
        if self.fast and self.model != fasth3.MODEL_ID:
            raise ValueError("Select the FastH3 Data-Free model to use Fast VSA")
        if (model or {}).get("text_only") and self.references:
            raise ValueError("FastH3 Data-Free currently supports text to video only")
        is_native_vid = h3_video.is_checkpoint(self.model)
        partition = (
            "ref2va"
            if (is_native_vid or any(r.role == "reference" for r in self.references))
            else "fl2va"
        )
        sizes = (
            output_sizes_for(self.model, partition)
            if self.model in H3_VARIANTS
            else (model or {}).get("sizes", [])
        )
        if not model:
            raise ValueError("Choose a supported native model")
        if is_native_vid:
            if [self.width, self.height] not in sizes and (
                self.width < 256
                or self.height < 256
                or self.width > 2048
                or self.height > 2048
                or self.width % 32
                or self.height % 32
            ):
                raise ValueError("Choose an output size supported by MiniMax-H3-Video")
        elif [self.width, self.height] not in sizes:
            raise ValueError("Choose an output size supported by this native model")
        if not self.prompt.strip():
            raise ValueError("Write a prompt before generating")
        if model["kind"] == "video":
            if is_native_vid:
                if self.num_frames not in model["frames"] and not (
                    5 <= self.num_frames <= 363 and (self.num_frames - 5) % 17 == 0
                ):
                    raise ValueError("Choose a supported video duration")
            elif self.num_frames not in model["frames"]:
                raise ValueError("Choose a supported video duration")
        if model["kind"] == "image" and self.references:
            raise ValueError("Native image generation currently supports text to image only")
        roles = [r.role for r in self.references]
        if roles.count("first") > 1 or roles.count("last") > 1:
            raise ValueError("Only one first frame and one last frame are supported")
        if "reference" in roles and ("first" in roles or "last" in roles):
            raise ValueError("Use either keyframes or reference materials in one generation")
        if not is_native_vid and model.get("partition") and model["partition"] != (
            "ref2va" if "reference" in roles else "fl2va"
        ):
            raise ValueError(
                "This configured model uses a different input workflow; choose a compatible model"
            )
        return self


class Submit(Strict):
    preparation_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    request_key: str = Field(pattern=r"^[a-zA-Z0-9_-]{16,80}$")
    confirm_switch: bool = False


def workflow(intent: Intent) -> str:
    if not is_video(intent.model):
        return "image-text"
    if h3_video.is_checkpoint(intent.model):
        return "h3-reference"
    roles = {r.role for r in intent.references}
    if "reference" in roles:
        return "h3-reference"
    if roles == {"first", "last"}:
        return "h3-frames"
    return {"first": "h3-first", "last": "h3-last"}.get(next(iter(roles), ""), "h3-t2va")


def recipe_id(intent):
    if intent.model == fasth3.MODEL_ID:
        return fasth3.RECIPES[intent.fast]
    if intent.model not in H3_VARIANTS:
        return intent.model
    partition = "ref2va" if workflow(intent) == "h3-reference" else "fl2va"
    # Any canvas in the small region has to run the adapter distilled for it.
    if min(intent.width, intent.height) <= SMALL_SHORT_EDGE:
        return SMALL_H3_RECIPES[(intent.model, partition)]
    return f"h3-{partition}-{H3_VARIANTS[intent.model][0]}"


def required_components(identity):
    if identity.startswith("native:"):
        return []  # Files belong to the explicitly configured native service.
    if h3_image.is_checkpoint(identity):
        return h3_image.required_components(identity)
    if h3_video.is_checkpoint(identity):
        return h3_video.required_components(identity)
    recipe = next((r for r in presets.RECIPES if r["id"] == identity), None)
    return presets.required(recipe) if recipe else [identity]


def workbench_runtime(runtime, kind):
    from .. import native_rt

    if native_rt.is_native(runtime):
        return False
    if not services.python_media_runtime_support(runtime, kind):
        return False
    if kind == "image-local":
        return True
    from pathlib import Path

    source = Path(runtime.get("capabilities", {}).get("source_path", ""))
    if source.name == "__init__.py":
        source = source.parent
    try:
        return "denoise_progress" in (source / "video" / "server.py").read_text()
    except OSError:
        return False


def runtime_for(kind, *, fasth3_fast=None, checkpoint=""):
    if kind == "image-local" and h3_image.is_checkpoint(checkpoint):
        candidates = [r for r in db.all_records("runtimes") if h3_image.supported(r)]
    elif kind == "h3-local" and h3_video.is_checkpoint(checkpoint):
        candidates = [r for r in db.all_records("runtimes") if h3_video.supported(r)]
    else:
        candidates = [r for r in db.all_records("runtimes") if workbench_runtime(r, kind)]
    if fasth3_fast is not None:
        candidates = [r for r in candidates if fasth3.supported(r, fasth3_fast)]
    # Prefer a runtime already used by a local creative service, preserving explicit setup.
    existing_ids = {
        s.get("runtime_id")
        for s in db.all_records("creative_services")
        if s["kind"] == kind and (not checkpoint or s.get("checkpoint") == checkpoint)
    }
    return next(
        (r for r in candidates if r["id"] in existing_ids), candidates[0] if candidates else None
    )


def validation_status(model, runtime, installed):
    if model["id"] == fasth3.MODEL_ID:
        return "unverified"  # PR #583 explicitly failed combined VSA acceptance.
    if h3_image.is_checkpoint(model["id"]):
        req = h3_image.required_components(model["id"])
        if runtime and h3_image.supported(runtime) and all(
            (installed.get(cid, {}).get("installed") or {}).get("manifest_sha256") for cid in req
        ):
            return "verified"
        return "unverified"
    if h3_video.is_checkpoint(model["id"]):
        if runtime and h3_video.supported(runtime) and not h3_video.missing_components(model["id"], installed):
            return "verified"
        return "unverified"
    evidence = db.get("creative_validations", model["id"], {})
    fingerprint = (
        (runtime or {})
        .get("capabilities", {})
        .get("source_fingerprints", {})
        .get("python_tree_sha256")
    )
    variant = H3_VARIANTS.get(model["id"])
    recipes = [f"h3-{p}-{variant[0]}" for p in ("fl2va", "ref2va")] if variant else [model["id"]]
    recipes += [
        recipe for (identity, _), recipe in SMALL_H3_RECIPES.items() if identity == model["id"]
    ]
    required = {identity for recipe in recipes for identity in required_components(recipe)}
    manifests = {
        identity: (installed.get(identity, {}).get("installed") or {}).get("manifest_sha256")
        for identity in required
    }
    workflows = {"h3-t2va", "h3-frames", "h3-reference"} if variant else {"image-text"}
    if (
        evidence.get("state") == "verified"
        and fingerprint
        and evidence.get("source_fingerprint") == fingerprint
        and all(manifests.values())
        and evidence.get("component_manifests") == manifests
        and workflows <= set(evidence.get("workflows", []))
    ):
        return "verified"
    return "unverified"


def catalog():
    installed = {c["id"]: c for c in components.listed()}
    devices_32g = presets.candidates()[1]
    v100_all = presets.v100_devices()
    native_h3_hw_ok = presets.native_h3_hardware_available(v100_all)
    result = []
    for model in [*MODELS, *configured_models()]:
        kind = "h3-local" if model["kind"] == "video" else "image-local"
        variant = H3_VARIANTS.get(model["id"])
        is_fasth3 = model["id"] == fasth3.MODEL_ID
        is_h3_img = h3_image.is_checkpoint(model["id"])
        is_h3_vid = h3_video.is_checkpoint(model["id"])
        ids = (
            required_components(fasth3.RECIPES[False])
            if is_fasth3
            else required_components(f"h3-fl2va-{variant[0]}")
            if variant
            else required_components(model["id"])
        )
        missing = (
            h3_video.missing_components(model["id"], installed)
            if is_h3_vid
            else [i for i in ids if not installed.get(i, {}).get("installed")]
        )
        runtime = runtime_for(
            kind,
            fasth3_fast=False if is_fasth3 else None,
            checkpoint=model["id"] if (kind == "image-local" or is_h3_vid) else "",
        )
        metadata = variant_metadata(model["id"], installed)
        if is_h3_vid:
            meta_v = h3_video.VARIANTS[model["id"]]
            manifests = {c["id"]: c for c in components.catalog()}
            artifacts = [
                {
                    "role": manifests[cid].get("role", "transformer"),
                    "repository": manifests[cid]["repo_id"],
                    "revision": manifests[cid]["revision"],
                    "filename": f["path"],
                }
                for cid in ids
                for f in manifests[cid]["files"]
            ]
            vinfo = {
                "name": meta_v["name"],
                "name_en": meta_v["name_en"],
                "short_name": meta_v["short_name"],
                "short_name_en": meta_v["short_name_en"],
                "denoise_steps": h3_video.DEFAULT_STEPS,
                "sizes": h3_video.H3_VIDEO_SIZES,
                "download_bytes": sum(
                    installed[i].get("download_bytes", installed[i]["bytes"])
                    for i in missing
                ),
                "artifacts": artifacts,
            }
            metadata = {
                "h3_video": True,
                "variants": {"ref2va": vinfo, "fl2va": vinfo},
            }
        if is_h3_img:
            meta_v = h3_image.VARIANTS[model["id"]]
            manifests = {c["id"]: c for c in components.catalog()}
            artifacts = [
                {
                    "role": "transformer",
                    "repository": manifests[cid]["repo_id"],
                    "revision": manifests[cid]["revision"],
                    "filename": f["path"],
                }
                for cid in ids
                for f in manifests[cid]["files"]
            ]
            metadata = {
                "h3_image": True,
                "variants": {
                    "fl2va": {
                        "name": meta_v["name"],
                        "name_en": meta_v["name_en"],
                        "short_name": meta_v["short_name"],
                        "short_name_en": meta_v["short_name_en"],
                        "denoise_steps": 6,
                        "sizes": h3_image.H3_IMAGE_SIZES,
                        "download_bytes": sum(
                            installed[i].get("download_bytes", installed[i]["bytes"])
                            for i in missing
                        ),
                        "artifacts": artifacts,
                    }
                },
            }
        if is_fasth3:
            metadata = {
                "variants": {"fl2va": fasth3_variant(installed, False)},
                "fast_variant": fasth3_variant(installed, True),
                "fast_available": bool(runtime_for(kind, fasth3_fast=True)),
            }
        if model.get("service_id"):
            service = require("creative_services", model["service_id"])
            runtime = db.get("runtimes", service["runtime_id"], {})
            files = [
                {
                    "role": "transformer",
                    "repository": "Local",
                    "revision": "",
                    "filename": Path(service["transformer_path"]).name
                    if service.get("transformer_path")
                    else service["partition"] + "/transformer",
                }
            ]
            if service.get("lora_path"):
                files.append(
                    {
                        "role": "lora",
                        "repository": "Local",
                        "revision": "",
                        "filename": Path(service["lora_path"]).name,
                    }
                )
            metadata = {
                "variants": {
                    service["partition"]: {
                        "name": service["name"],
                        "name_en": service["name"],
                        "artifacts": files,
                        "denoise_steps": None,
                        "download_bytes": 0,
                    }
                }
            }
        result.append(
            {
                **model,
                "native": True,
                "runtime_available": bool(runtime),
                "hardware_available": native_h3_hw_ok
                if (is_h3_img or is_h3_vid)
                else len(devices_32g) >= model["gpu_count"],
                "missing_components": missing,
                "download_bytes": sum(
                    installed[i].get("download_bytes", installed[i]["bytes"]) for i in missing
                ),
                "validation": validation_status(model, runtime, installed),
                **metadata,
            }
        )
    return result


def fasth3_variant(installed, fast):
    recipe = next(r for r in presets.RECIPES if r["id"] == fasth3.RECIPES[fast])
    manifest = {c["id"]: c for c in components.catalog()}
    required = presets.required(recipe)
    return {
        "name": recipe["name"], "name_en": recipe["name_en"],
        "short_name": recipe["name"], "short_name_en": recipe["name_en"],
        "denoise_steps": 4, "sizes": fasth3.SIZES,
        "download_bytes": sum(installed[c].get("download_bytes", manifest[c]["bytes"])
                              for c in required if not installed[c].get("installed")),
        "artifacts": [
            {"role": manifest[c]["role"], "repository": manifest[c]["repo_id"],
             "filename": "FL2VA/transformer/ (13 BF16 shards)" if c == "h3-original-fl2va"
             else manifest[c]["files"][0]["path"], "revision": manifest[c]["revision"]}
            for c in required if c != "h3-shared"
        ],
    }


def variant_metadata(identity, installed):
    """Name the real checkpoint/adapter for each automatic task partition."""
    variant = H3_VARIANTS.get(identity)
    if not variant:
        return {}
    manifests = {c["id"]: c for c in components.catalog()}
    choices = {}

    def describe(partition, recipe):
        required = required_components(recipe)
        files = [
            {
                "role": manifests[cid]["role"],
                "repository": manifests[cid]["repo_id"],
                "filename": manifests[cid]["files"][0]["path"],
                "revision": manifests[cid]["revision"],
            }
            for cid in required
            if cid != "h3-shared"
        ]
        family = "FL2VA" if partition == "fl2va" else "Ref2VA"
        label = f"MiniMax-H3 {family} · INT8 ConvRot"
        short_label = "MiniMax-H3 · INT8 ConvRot · 20 步"
        if variant[0] != "base":
            filename = manifests[recipe]["files"][0]["path"]
            release = (
                filename.split("_turbo_", 1)[1]
                .removesuffix(".safetensors")
                .removesuffix("_bf16")
                .replace("_", " ")
            )
            label += f" · LightX2V Turbo {release}"
            short_label = "MiniMax-H3 · Turbo " + " ".join(release.split()[:2])
        else:
            label += " · 20 步采样"
        missing = [cid for cid in required if not installed.get(cid, {}).get("installed")]
        return {
            "name": label,
            "name_en": label.replace("20 步采样", "20 sampling steps"),
            "short_name": short_label,
            "short_name_en": short_label.replace("20 步", "20 steps"),
            "artifacts": files,
            "denoise_steps": variant[1],
            "download_bytes": sum(
                installed[cid].get("download_bytes", installed[cid]["bytes"]) for cid in missing
            ),
        }

    for partition in ("fl2va", "ref2va"):
        choices[partition] = describe(partition, f"h3-{partition}-{variant[0]}")
        choices[partition]["sizes"] = output_sizes_for(identity, partition)
        if (identity, partition) in SMALL_H3_RECIPES:
            choices[partition]["resolutions"] = {
                "544": describe(partition, SMALL_H3_RECIPES[(identity, partition)])
            }

    return {"variants": choices}


def selection(intent):
    definition = model_definition(intent.model)
    if definition.get("service_id"):
        service = require("creative_services", definition["service_id"])
        services.local_paths(dict(service))
        available = {d["uuid"] for d in presets.candidates()[1]}
        if not service["gpu_uuids"] or not set(service["gpu_uuids"]) <= available:
            raise ValueError("Configured model GPUs are unavailable")
        return {
            "service_id": service["id"],
            "runtime_id": service["runtime_id"],
            "gpu_uuids": service["gpu_uuids"],
            "recipe_id": intent.model,
            "configuration_sha256": configuration_digest(service),
        }
    identity = recipe_id(intent)
    kind = "h3-local" if is_video(intent.model) else "image-local"
    is_h3_img = h3_image.is_checkpoint(intent.model)
    is_h3_vid = h3_video.is_checkpoint(intent.model)
    runtime = runtime_for(
        kind,
        fasth3_fast=intent.fast if intent.model == fasth3.MODEL_ID else None,
        checkpoint=intent.model if (kind == "image-local" or is_h3_vid) else "",
    )
    if not runtime:
        raise ValueError(
            "未找到支持该模型的运行环境，请在设置中安装或更新 1CatRT / Update 1CatRT runtime in Setup"
        )
    devices = presets.v100_devices() if (is_h3_img or is_h3_vid) else presets.candidates()[1]
    devices_by_uuid = {d["uuid"]: d for d in devices}
    needed = 2 if (is_h3_img or is_h3_vid) else (4 if kind == "h3-local" else 1)
    matching = []
    paths = {c["id"]: c["installed"]["path"] for c in components.listed() if c.get("installed")}
    for service in db.all_records("creative_services"):
        if service["kind"] != kind:
            continue
        svc_rt = db.get("runtimes", service.get("runtime_id"), {})
        if is_h3_img:
            if not h3_image.supported(svc_rt):
                continue
        elif is_h3_vid:
            if not h3_video.supported(svc_rt):
                continue
        elif not workbench_runtime(svc_rt, kind):
            continue
        if is_h3_img or is_h3_vid:
            match = service.get("checkpoint") == intent.model and len(
                service.get("gpu_uuids", [])
            ) in {2, 4}
        elif kind == "image-local":
            match = service.get("checkpoint") == intent.model and service.get("model") == paths.get(
                intent.model
            )
        elif intent.model == fasth3.MODEL_ID:
            model_path = Path(service.get("model") or "") / "FL2VA/transformer"
            original = Path(paths.get("h3-original-fl2va", "")) / "FL2VA/transformer"
            match = (
                fasth3.supported(db.get("runtimes", service.get("runtime_id"), {}), intent.fast)
                and service["partition"] == "fl2va" and not service.get("transformer_path")
                and bool(paths.get(identity)) and service.get("lora_path") == paths[identity]
                and bool(paths.get("h3-original-fl2va")) and model_path.resolve() == original.resolve()
                and service.get("attention_backend") == ("FASTVIDEO_VSA" if intent.fast else "FLASH_ATTN_V100")
            )
        else:
            partition = "ref2va" if workflow(intent) == "h3-reference" else "fl2va"
            adapter = H3_VARIANTS[intent.model][0]
            adapter_matches = (
                not service.get("lora_path")
                if adapter == "base"
                else bool(paths.get(identity)) and service.get("lora_path") == paths[identity]
            )
            match = (
                service["partition"] == partition
                and service.get("model") == paths.get("h3-shared")
                and service.get("transformer_path") == paths.get(f"h3-{partition}-int8")
                and adapter_matches
            )
        if not match or not set(service.get("gpu_uuids", [])) <= set(devices_by_uuid):
            continue
        if is_h3_img or is_h3_vid:
            try:
                presets.validate_native_h3_gpus(
                    [devices_by_uuid[u] for u in service["gpu_uuids"]]
                )
            except ValueError:
                continue
        elif len(service.get("gpu_uuids", [])) != needed:
            continue
        matching.append(service)
    matching.sort(key=lambda s: services.instance(s["id"]).get("state") != "ready")
    if matching:
        record = matching[0]
        return {
            "service_id": record["id"],
            "runtime_id": record["runtime_id"],
            "gpu_uuids": record["gpu_uuids"],
            "recipe_id": identity,
            "low_vram": bool(record.get("low_vram")),
            "configuration_sha256": configuration_digest(record),
        }
    desired_low_vram = False
    if is_h3_img or is_h3_vid:
        # Prefer 4 free 32GB cards for full speed, 2 free 32GB cards in --compact mode
        # without interrupting an LLM, or 4×16GB cards with --low-vram auto-enabled.
        chosen_devs = presets.select_default_native_h3_gpus(devices)
        if not chosen_devs:
            raise ValueError(
                "MiniMax-H3 需要 4×32GB、2×32GB（紧凑模式）或 4×16GB（低显存模式）V100 显卡 / "
                "MiniMax-H3 requires 4×32GB, 2×32GB (compact), or 4×16GB (low-VRAM) V100 GPUs"
            )
        desired_low_vram = presets.validate_native_h3_gpus(chosen_devs)
        uuids = [d["uuid"] for d in chosen_devs]
    else:
        if len(devices) < needed:
            raise ValueError(f"This recipe needs at least {needed} V100 32 GB GPUs")
        # Prefer a free single card. Never select the display GPU or change selection while queued.
        if needed == 1:
            devices.sort(key=lambda d: bool(d.get("processes")))
        uuids = [d["uuid"] for d in devices[:needed]]
    sid = hashlib.sha256((identity + runtime["id"] + ",".join(sorted(uuids))).encode()).hexdigest()[
        :32
    ]
    if db.get("creative_services", sid):
        # The original preset was edited. Keep it and prepare the requested
        # recipe as a separate service rather than silently using another LoRA.
        sid = db.uid()
    return {
        "service_id": sid,
        "runtime_id": runtime["id"],
        "gpu_uuids": uuids,
        "recipe_id": identity,
        "low_vram": desired_low_vram,
    }


def impacts(selected):
    scope = set(selected["gpu_uuids"])
    affected = []
    for service in db.all_records("creative_services"):
        if service["id"] == selected["service_id"] or not scope.intersection(
            service.get("gpu_uuids", [])
        ):
            continue
        if service["kind"] in {"h3-local", "image-local"} and services.requires_stop(service["id"]):
            instance = services.instance(service["id"])
            affected.append(
                {
                    "kind": "creative",
                    "id": service["id"],
                    "name": service["name"],
                    "instance": instance.get("process_created"),
                }
            )
    seen_chat: set[str] = set()
    for inst in engine.overlapping_instances(scope):
        profile = inst.get("profile") or {}
        cid = profile.get("id") or engine.instance_id_of(inst) or "chat"
        if cid in seen_chat:
            continue
        seen_chat.add(cid)
        affected.append(
            {
                "kind": "chat",
                "id": cid,
                "name": profile.get("name", "聊天模型 / Chat model"),
                "instance": inst.get("process_created"),
            }
        )
    if not seen_chat:
        active = engine.private_state()
        if active.get("pid") and scope.intersection((active.get("profile") or {}).get("gpu_uuids", [])):
            profile = active.get("profile") or {}
            affected.append(
                {
                    "kind": "chat",
                    "id": profile.get("id", "chat"),
                    "name": profile.get("name", "聊天模型 / Chat model"),
                    "instance": active.get("process_created"),
                }
            )
    return sorted(affected, key=lambda x: (x["kind"], x["id"]))


def document(intent, sid):
    target = Node(
        id="generation",
        kind="generate",
        x=0,
        y=0,
        text=intent.prompt,
        workflow=workflow(intent),
        service_id=sid,
        parameters=Parameters(
            width=intent.width,
            height=intent.height,
            num_frames=intent.num_frames,
            seed=intent.seed,
            min_generation_area=intent.min_generation_area,
            ref_image_size=intent.ref_image_size,
            num_inference_steps=4
            if intent.model == fasth3.MODEL_ID
            else h3_video.DEFAULT_STEPS
            if h3_video.is_checkpoint(intent.model)
            else H3_VARIANTS[intent.model][1] + 1
            if intent.model in H3_VARIANTS
            else None,
        ),
    )
    nodes, edges = [target], []
    ordered = sorted(
        intent.references, key=lambda r: {"first": 0, "last": 1, "reference": 2}[r.role]
    )
    for index, ref in enumerate(ordered):
        asset, _ = assets.path_for(ref.asset_id)
        if ref.role != "reference" and asset["kind"] != "image":
            raise ValueError("First and last frames must be images")
        identity = f"reference-{index}"
        nodes.append(
            Node(id=identity, kind=asset["kind"], asset_id=ref.asset_id, x=-300, y=index * 240)
        )
        edges.append(Edge(id="edge-" + identity, source=identity, target="generation"))
    return Document(nodes=nodes, edges=edges).model_dump()


def prepare(intent: Intent, chosen=None, canvas=None):
    chosen = chosen or selection(intent)
    # Validate references even when weights have not been downloaded yet.
    doc = document(intent, chosen["service_id"])
    existing = db.get("creative_services", chosen["service_id"])
    provisional = existing or {
        "kind": "h3-local" if is_video(intent.model) else "image-local",
        "partition": "ref2va" if workflow(intent) == "h3-reference" else "fl2va",
        "checkpoint": intent.model if (h3_image.is_checkpoint(intent.model) or h3_video.is_checkpoint(intent.model)) else "",
        "lora_path": next(
            (
                c["files"][0]["path"]
                for c in components.catalog()
                if c["id"] == chosen["recipe_id"] and c["role"] == "lora"
            ),
            "",
        ),
    }
    runs.validate_request(doc, "generation", provisional)
    required = required_components(chosen["recipe_id"])
    installed_map = {c["id"]: c for c in components.listed()}
    if h3_video.is_checkpoint(intent.model):
        missing_ids = set(h3_video.missing_components(intent.model, installed_map))
        missing = [c for c in installed_map.values() if c["id"] in missing_ids]
    else:
        missing = [c for c in installed_map.values() if c["id"] in required and not c.get("installed")]
    record = {
        "id": db.uid(),
        "canvas": canvas,
        "intent": intent.model_dump(),
        "selection": chosen,
        "impacts": impacts(chosen),
        "created_at": time.time(),
        "expires_at": time.time() + 900,
        "missing_components": [c["id"] for c in missing],
        "download_bytes": sum(c["bytes"] for c in missing),
    }
    db.put("creative_preparations", record["id"], record)
    return record


def validate_switch(selection, allowed):
    if (
        selection.get("configuration_sha256")
        and configuration_digest(db.get("creative_services", selection["service_id"]))
        != selection["configuration_sha256"]
    ):
        raise ValueError("Model configuration changed; select the model and submit again")
    if any(effect not in allowed for effect in impacts(selection)):
        raise services.ServiceBusy(
            "运行中的服务已改变，请重新确认模型切换 / Running services changed; confirm the switch again"
        )


def submit(payload: Submit):
    with (state_root() / "creative-admission.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for record in db.all_records("creative_runs"):
            if record.get("preparation_id") and record.get("request_key") == payload.request_key:
                if record.get("preparation_id") != payload.preparation_id:
                    raise HTTPException(409, "Request key already used for a different generation")
                return runs.public(record)
        prepared = require("creative_preparations", payload.preparation_id)
        if prepared["expires_at"] < time.time():
            raise HTTPException(409, "Preparation expired; submit again")
        if prepared["impacts"] and not payload.confirm_switch:
            raise HTTPException(409, "Confirm the affected model services first")
        validate_switch(prepared["selection"], prepared["impacts"])
        intent = Intent.model_validate(prepared["intent"])
        canvas = prepared.get("canvas")
        if canvas and require("canvases", canvas["project_id"])["revision"] != canvas["revision"]:
            raise HTTPException(
                409, "Canvas changed during preparation; save it and generate again"
            )
        doc = document(intent, prepared["selection"]["service_id"])
        service = db.get("creative_services", prepared["selection"]["service_id"])
        placeholder = service or {
            "id": prepared["selection"]["service_id"],
            "name": next(m["name"] for m in MODELS if m["id"] == intent.model),
        }
        from .schema import WORKFLOWS

        record = {
            "id": db.uid(),
            "source": "canvas" if canvas else "workbench",
            "project_id": canvas["project_id"] if canvas else None,
            "node_id": canvas["node_id"] if canvas else "generation",
            "service_id": placeholder["id"],
            "state": "queued",
            "stage": "waiting_resources",
            "stage_started_at": time.time(),
            "created_at": time.time(),
            "updated_at": time.time(),
            "preparation_id": prepared["id"],
            "request_key": payload.request_key,
            "assets": [],
            "intent": intent.model_dump(),
            "snapshot": {
                "node": doc["nodes"][0],
                "workflow": next(w for w in WORKFLOWS if w["id"] == workflow(intent)),
                "service": placeholder,
                "prompt": intent.prompt,
                "parameters": doc["nodes"][0]["parameters"],
                "references": [],
            },
        }
        if canvas:
            record["snapshot"] = canvas["snapshot"]
        fast_ready = (
            not canvas
            and service is not None
            and (
                (service.get("kind") == "image-local" and h3_image.is_checkpoint(service.get("checkpoint")))
                or (service.get("kind") == "h3-local" and h3_video.is_checkpoint(service.get("checkpoint")))
            )
            and not prepared.get("missing_components")
            and not prepared.get("impacts")
            and services.instance(service["id"]).get("state") == "ready"
        )
        if fast_ready:
            record["snapshot"] = runs.validate_request(doc, "generation", service)
            record["stage"] = "submitting"
            record["state"] = "running"
        db.put("creative_runs", record["id"], record)
        if fast_ready:
            job_id = db.uid()
            now = time.time()
            db.put(
                "jobs",
                job_id,
                {
                    "id": job_id,
                    "kind": "creative_prepare_generate",
                    "payload": {"run_id": record["id"]},
                    "state": "running",
                    "stage": "submitting",
                    "progress": 0,
                    "created_at": now,
                    "cancel_requested": False,
                    "pid": os.getpid(),
                    "process_created": psutil.Process().create_time(),
                },
            )
            record = db.patch("creative_runs", record["id"], {"job_id": job_id})
            run_id = record["id"]

            def _run_in_process():
                job_obj = Job(job_id)
                try:
                    result = runs.execute(job_obj, skip_health_check=True)
                    job_obj.finish(result)
                except BaseException as exc:
                    job_obj.fail(exc)

            threading.Thread(
                target=_run_in_process, name=f"h3-img-{run_id[:8]}", daemon=True
            ).start()
            return runs.public(record)
        try:
            job = create_job("creative_prepare_generate", {"run_id": record["id"]})
            record = db.patch("creative_runs", record["id"], {"job_id": job["id"]})
        except Exception as error:
            db.patch("creative_runs", record["id"], {"state": "failed", "error": str(error)})
            raise
        return runs.public(record)


def wait_child(job, identity, child, stage, *, cancel_child=True):
    db.patch("creative_runs", identity, {"preparation_job_id": child["id"]})
    try:
        while True:
            job.check_cancelled()
            list_jobs()
            current = require("jobs", child["id"])
            if current["state"] == "completed":
                return current.get("result", {})
            if current["state"] in TERMINAL:
                raise ValueError(current.get("error") or "Preparation failed")
            child_stage = current.get("stage", stage)
            if stage == "downloading" and child_stage not in {"downloading", "checking_model"}:
                child_stage = "downloading"
            runs.progress(
                job,
                identity,
                child_stage,
                preparation_progress={
                    k: current.get(k)
                    for k in (
                        "stage",
                        "phase_progress",
                        "detail",
                        "downloaded_bytes",
                        "expected_bytes",
                        "bytes_per_second",
                    )
                },
            )
            time.sleep(0.5)
    except Cancelled:
        if not cancel_child:
            # This download was started elsewhere; cancelling this generation
            # must not interrupt the original caller's component verification.
            raise
        request_cancel(child["id"])
        # Cooperative lifecycle cleanup owns the model subprocess; wait for it.
        while require("jobs", child["id"])["state"] not in TERMINAL:
            list_jobs()
            time.sleep(0.25)
        raise


def execute(job):
    record = require("creative_runs", job.payload["run_id"])
    prepared = require("creative_preparations", record["preparation_id"])
    chosen = prepared["selection"]
    intent = Intent.model_validate(prepared["intent"])
    try:
        # Serialize orchestration by creation order. Tasks keep their explicit UUIDs.
        with (state_root() / "creative-preparation.lock").open("a") as lock:
            while True:
                job.check_cancelled()
                runs.reconcile()
                older = any(
                    r.get("source") in {"workbench", "canvas"}
                    and r.get("preparation_id")
                    and r["state"] not in TERMINAL
                    and r["created_at"] < record["created_at"]
                    for r in db.all_records("creative_runs")
                )
                try:
                    if older:
                        raise BlockingIOError()
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    runs.progress(
                        job,
                        record["id"],
                        "waiting_resources",
                        detail="等待前一项创作 / Waiting for the previous creation",
                    )
                    time.sleep(0.5)
            installed_map = {c["id"]: c for c in components.listed()}
            for component in required_components(chosen["recipe_id"]):
                if h3_video.is_checkpoint(intent.model):
                    if h3_video.component_installed(component, installed_map):
                        continue
                elif installed_map.get(component, {}).get("installed"):
                    continue
                child, owned = components.schedule_download(component)
                wait_child(job, record["id"], child, "downloading", cancel_child=owned)
                installed_map = {c["id"]: c for c in components.listed()}
            if not db.get("creative_services", chosen["service_id"]):
                if intent.model.startswith("native:"):
                    raise ValueError("The selected native model configuration was removed")
                if intent.model in H3_VARIANTS or intent.model == fasth3.MODEL_ID:
                    presets.create(
                        chosen["recipe_id"],
                        chosen["runtime_id"],
                        chosen["gpu_uuids"],
                        service_id_override=chosen["service_id"],
                    )
                elif h3_image.is_checkpoint(intent.model):
                    comp_paths = {
                        c["id"]: c["installed"]["path"]
                        for c in components.listed()
                        if c.get("installed")
                    }
                    chosen_low_vram = bool(chosen.get("low_vram"))
                    mode_label = (
                        "2卡紧凑"
                        if len(chosen["gpu_uuids"]) == 2
                        else ("4卡低显存" if chosen_low_vram else "4卡全速")
                    )
                    services.save(
                        Service(
                            id=chosen["service_id"],
                            name=f"{next(m['name'] for m in MODELS if m['id'] == intent.model)} · {mode_label}",
                            kind="image-local",
                            model=h3_image.model_root(comp_paths, intent.model),
                            checkpoint=intent.model,
                            low_vram=chosen_low_vram,
                            runtime_id=chosen["runtime_id"],
                            gpu_uuids=chosen["gpu_uuids"],
                        )
                    )
                elif h3_video.is_checkpoint(intent.model):
                    comp_paths = {
                        c["id"]: c["installed"]["path"]
                        for c in components.listed()
                        if c.get("installed")
                    }
                    chosen_low_vram = bool(chosen.get("low_vram"))
                    mode_label = (
                        "2卡紧凑"
                        if len(chosen["gpu_uuids"]) == 2
                        else ("4卡低显存" if chosen_low_vram else "4卡全速")
                    )
                    services.save(
                        Service(
                            id=chosen["service_id"],
                            name=f"{next(m['name'] for m in MODELS if m['id'] == intent.model)} · {mode_label}",
                            kind="h3-local",
                            partition="ref2va",
                            model=h3_video.model_root(comp_paths, intent.model),
                            checkpoint=intent.model,
                            low_vram=chosen_low_vram,
                            runtime_id=chosen["runtime_id"],
                            gpu_uuids=chosen["gpu_uuids"],
                        )
                    )
                else:
                    services.save(
                        Service(
                            id=chosen["service_id"],
                            name=next(m["name"] for m in MODELS if m["id"] == intent.model),
                            kind="image-local",
                            model=require("creative_components", intent.model)["path"],
                            checkpoint=intent.model,
                            runtime_id=chosen["runtime_id"],
                            gpu_uuids=chosen["gpu_uuids"],
                        )
                    )
            snapshot = (
                prepared["canvas"]["snapshot"]
                if prepared.get("canvas")
                else runs.validate_request(document(intent, chosen["service_id"]), "generation")
            )
            db.patch("creative_runs", record["id"], {"snapshot": snapshot})
            while True:
                job.check_cancelled()
                validate_switch(chosen, prepared["impacts"])
                ours = services.owned_pids() | engine.owned_pids()
                devices = gpu.selected_devices(chosen["gpu_uuids"])
                external = [
                    {"gpu": d["index"], "pid": p["pid"]}
                    for d in devices
                    for p in d.get("processes", [])
                    if p["pid"] not in ours
                ]
                active = [
                    r
                    for r in db.all_records("creative_runs")
                    if r["id"] != record["id"]
                    and r["state"] not in TERMINAL
                    and (r.get("upstream_id") or not r.get("preparation_id"))
                    and any(e["id"] == r["service_id"] for e in prepared["impacts"])
                ]
                if (
                    external
                    or active
                    or any(
                        services.pending_lifecycle(e["id"])
                        for e in prepared["impacts"]
                        if e["kind"] == "creative"
                    )
                ):
                    runs.progress(
                        job,
                        record["id"],
                        "waiting_resources",
                        external_processes=external,
                        detail="外部程序正在使用显卡，任务会保留 / Waiting for external GPU work"
                        if external
                        else "等待当前生成完成 / Waiting for the current generation",
                    )
                    time.sleep(1)
                    continue
                if services.instance(chosen["service_id"]).get("state") == "ready":
                    break
                child = create_job(
                    "creative_load",
                    {
                        "service_id": chosen["service_id"],
                        "generation_run_id": record["id"],
                        "allowed_impacts": prepared["impacts"],
                    },
                )
                wait_child(job, record["id"], child, "loading_weights")
            runs.progress(job, record["id"], "checking_service", preparation_progress=None)
            services.check(snapshot["service"])
            return runs.execute(job, skip_health_check=True)
    except BaseException as error:
        db.patch(
            "creative_runs",
            record["id"],
            {
                "state": "cancelled" if isinstance(error, Cancelled) else "failed",
                "error": str(error) or type(error).__name__,
                "finished_at": time.time(),
                "updated_at": time.time(),
            },
        )
        raise


def prepare_canvas(project_id, node_id, revision):
    project = require("canvases", project_id)
    if project["revision"] != revision:
        raise HTTPException(409, "Save the current canvas before generating")
    snapshot = runs.validate_request(project, node_id)
    service = snapshot["service"]
    if service["kind"] not in {"h3-local", "image-local"}:
        raise ValueError("This preparation flow requires a native image or video service")
    indices = snapshot["workflow"].get("keyframe_indices", [])
    refs = [
        Reference(
            asset_id=asset["id"],
            role=("first" if indices[i] == 0 else "last") if indices else "reference",
        )
        for i, asset in enumerate(snapshot["references"])
    ]
    value = Intent(
        model=presets.model_id(service) or "native:" + service["id"],
        fast=presets.model_id(service) == fasth3.MODEL_ID and service.get("attention_backend") == "FASTVIDEO_VSA",
        prompt=snapshot["prompt"],
        references=refs,
        **{k: snapshot["parameters"][k] for k in ("width", "height", "num_frames", "seed")},
    )
    recipe = recipe_id(value)
    return prepare(
        value,
        chosen={
            "service_id": service["id"],
            "runtime_id": service["runtime_id"],
            "gpu_uuids": service["gpu_uuids"],
            "recipe_id": recipe,
            "configuration_sha256": configuration_digest(service),
        },
        canvas={
            "project_id": project_id,
            "node_id": node_id,
            "revision": revision,
            "snapshot": snapshot,
        },
    )
