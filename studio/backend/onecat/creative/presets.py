# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Local H3 recipes; resolve only installed, catalog-verified components."""

from __future__ import annotations

import hashlib
from pathlib import Path

from .. import db, gpu
from . import components, fasth3, services
from .schema import Service

RECIPES = [
    {
        "id": "h3-fl2va-base",
        "name": "H3 · 文字与首尾帧",
        "name_en": "H3 · Text and keyframes",
        "partition": "fl2va",
        "turbo": False,
    },
    {
        "id": "h3-fl2va-turbo4",
        "name": "H3 · 文字与首尾帧 · Turbo 4",
        "name_en": "H3 · Text and keyframes · Turbo 4",
        "partition": "fl2va",
        "turbo": True,
    },
    {
        "id": "h3-ref2va-base",
        "name": "H3 · 参考素材",
        "name_en": "H3 · References",
        "partition": "ref2va",
        "turbo": False,
    },
    {
        "id": "h3-ref2va-turbo4",
        "name": "H3 · 参考素材 · Turbo 4",
        "name_en": "H3 · References · Turbo 4",
        "partition": "ref2va",
        "turbo": True,
    },
    {
        "id": "h3-fl2va-turbo8",
        "name": "H3 · 文字与首尾帧 · LightX2V Turbo 8step v1.0 768p",
        "name_en": "H3 · Text and keyframes · LightX2V Turbo 8step v1.0 768p",
        "partition": "fl2va",
        "turbo": True,
    },
    {
        "id": "h3-ref2va-turbo8",
        "name": "H3 · 参考素材 · LightX2V Turbo 8step v1.0 768p",
        "name_en": "H3 · References · LightX2V Turbo 8step v1.0 768p",
        "partition": "ref2va",
        "turbo": True,
    },
]

for steps, version in ((4, "0.1"), (8, "1.0")):
    RECIPES.append(
        {
            "id": f"h3-fl2va-turbo{steps}-544p",
            "name": f"H3 · 文字与首尾帧 · LightX2V Turbo {steps}step v{version} 544p",
            "name_en": f"H3 · Text and keyframes · LightX2V Turbo {steps}step v{version} 544p",
            "partition": "fl2va",
            "turbo": True,
        }
    )

for fast, identity in fasth3.RECIPES.items():
    RECIPES.append({
        "id": identity,
        "name": "FastH3 Preview v1 · " + ("VSA" if fast else "Dense") + " Data-Free · 4 步",
        "name_en": "FastH3 Preview v1 · " + ("VSA" if fast else "Dense") + " Data-Free · 4 steps",
        "partition": "fl2va", "turbo": True, "fasth3": True, "vsa": fast,
    })


def model_id(service: dict) -> str | None:
    from . import h3_video

    if service.get("kind") == "image-local":
        return service.get("checkpoint", "z-image-turbo")
    if service.get("kind") != "h3-local":
        return None
    if h3_video.is_checkpoint(service.get("checkpoint")):
        return service.get("checkpoint")
    if fasth3.is_service(service):
        return fasth3.MODEL_ID if any(
            service.get("lora_path") == db.get("creative_components", identity, {}).get("path")
            for identity in fasth3.RECIPES.values()
        ) else None
    manifest = {c["id"]: c for c in components.catalog()}
    partition = service.get("partition", "fl2va")
    base = manifest.get(f"h3-{partition}-int8", {})
    if (
        Path(service.get("transformer_path") or "").name
        != Path((base.get("files") or [{}])[0].get("path", "")).name
    ):
        return None
    filename = Path(service.get("lora_path") or "").name
    if not filename:
        return "h3-int8-20step"
    for suffix, identity in (
        ("turbo4", "h3"),
        ("turbo8", "h3-turbo8"),
        ("turbo4-544p", "h3"),
        ("turbo8-544p", "h3-turbo8"),
    ):
        adapter = manifest.get(f"h3-{partition}-{suffix}")
        if adapter and filename == Path(adapter["files"][0]["path"]).name:
            return identity
    return None


def required(recipe: dict) -> list[str]:
    if recipe.get("fasth3"):
        return ["h3-shared", "h3-original-fl2va", recipe["id"]]
    ids = ["h3-shared", f"h3-{recipe['partition']}-int8"]
    if recipe["turbo"]:
        ids.append(recipe["id"])
    return ids


V100_16G_MIN_MIB = 15000
V100_32G_MIN_MIB = 31000
LOW_VRAM_AUTO_THRESHOLD_MIB = 28000


def v100_devices(min_mib: int = V100_16G_MIN_MIB) -> list[dict]:
    """Return sorted V100 GPUs meeting the minimum VRAM threshold (16 GB or 32 GB)."""
    return sorted(
        [
            d
            for d in gpu.snapshot()["gpus"]
            if "V100" in d.get("name", "") and (d.get("memory_total_mib") or 0) >= min_mib
        ],
        key=lambda d: d["index"],
    )


def native_h3_hardware_available(devices: list[dict] | None = None) -> bool:
    """Native 1CatRT H3 supports 4×32GB, 2×32GB (--compact), or 4×16GB (--low-vram)."""
    devs = v100_devices() if devices is None else devices
    v32 = [d for d in devs if (d.get("memory_total_mib") or 0) >= V100_32G_MIN_MIB]
    return len(v32) >= 2 or len(devs) >= 4


def validate_native_h3_gpus(selected: list[dict], label: str = "MiniMax-H3") -> bool:
    """Validate selected GPUs for native 1CatRT H3; returns True when --low-vram is required.

    Supported topologies:
      - 4 × V100 (>= 15 GiB each): full speed on 4×32GB, or --low-vram on 4×16GB
      - 2 × V100 (>= 31 GiB each): --compact mode on 2×32GB
    """
    if len(selected) not in {2, 4}:
        raise ValueError(
            f"{label} 支持 4×32GB、2×32GB（紧凑模式）或 4×16GB（低显存模式）V100 显卡 / "
            f"{label} requires 4×32GB, 2×32GB (compact), or 4×16GB (low-VRAM) V100 GPUs"
        )
    if any(
        "V100" not in d.get("name", "") or (d.get("memory_total_mib") or 0) < V100_16G_MIN_MIB
        for d in selected
    ):
        raise ValueError(
            f"{label} 仅支持 Tesla V100 16GB / 32GB 显卡 / "
            f"{label} requires Tesla V100 16GB or 32GB GPUs"
        )
    if len(selected) == 2:
        if any((d.get("memory_total_mib") or 0) < V100_32G_MIN_MIB for d in selected):
            raise ValueError(
                f"{label} 2 卡紧凑模式需要 2 张 V100 32GB 显卡；16GB 显卡请选择 4 张（将自动启用 --low-vram） / "
                f"{label} 2-GPU compact mode requires 2× V100 32GB GPUs; select 4× 16GB GPUs instead"
            )
        return False
    return any((d.get("memory_total_mib") or 0) < LOW_VRAM_AUTO_THRESHOLD_MIB for d in selected)


def select_default_native_h3_gpus(devices: list[dict] | None = None) -> list[dict]:
    """Pick the best default GPU set for native 1CatRT H3 (4×32GB, 2×32GB free, or 4×16GB)."""
    devs = v100_devices() if devices is None else devices
    v32 = [d for d in devs if (d.get("memory_total_mib") or 0) >= V100_32G_MIN_MIB]
    free_32 = [d for d in v32 if not d.get("processes")]
    free_all = [d for d in devs if not d.get("processes")]
    if len(free_32) >= 4:
        return free_32[:4]
    if len(free_32) >= 2:
        return free_32[:2]
    if len(free_all) >= 4:
        return free_all[:4]
    if len(v32) >= 4:
        return v32[:4]
    if len(v32) >= 2:
        return v32[:2]
    if len(devs) >= 4:
        return devs[:4]
    return []


def candidates() -> tuple[list[dict], list[dict]]:
    runtimes = [r for r in db.all_records("runtimes") if services.python_media_runtime_support(r, "h3-local")]
    devices = v100_devices(V100_32G_MIN_MIB)
    return runtimes, devices


def listed() -> list[dict]:
    installed = {c["id"] for c in components.listed() if c.get("installed")}
    runtimes, devices = candidates()
    return [
        {
            **r,
            "components": required(r),
            "missing_components": [i for i in required(r) if i not in installed],
            "runtime_available": any(fasth3.supported(runtime, r["vsa"]) for runtime in runtimes)
            if r.get("fasth3") else bool(runtimes),
            "hardware_available": len(devices) >= 4,
            "gpu_count": 4,
            "experimental": True,
        }
        for r in RECIPES
    ]


def create(
    identity: str,
    runtime_id: str = "",
    gpu_uuids: list[str] | None = None,
    *,
    service_id_override: str | None = None,
) -> dict:
    recipe = next((r for r in RECIPES if r["id"] == identity), None)
    if not recipe:
        raise ValueError("Unknown H3 recipe")
    paths = {c["id"]: c["installed"]["path"] for c in components.listed() if c.get("installed")}
    missing = [i for i in required(recipe) if i not in paths]
    if missing:
        raise ValueError("Download the ModelScope components first: " + ", ".join(missing))
    runtimes, devices = candidates()
    preferred = runtime_id
    runtime = next((r for r in runtimes if r["id"] == preferred), None)
    if not runtime_id and not runtime and len(runtimes) == 1:
        runtime = runtimes[0]
    if not runtime:
        raise ValueError("Select a validated H3 source runtime in Setup")
    if recipe.get("fasth3") and not fasth3.supported(runtime, recipe["vsa"]):
        raise ValueError("Update the native FastH3 runtime before preparing this recipe")
    uuids = [d["uuid"] for d in devices[:4]] if gpu_uuids is None else gpu_uuids
    if len(uuids) != 4 or len(set(uuids)) != 4 or not set(uuids) <= {d["uuid"] for d in devices}:
        raise ValueError("This H3 recipe requires four available V100 32 GB GPUs")
    # Stable identity makes repeated creation idempotent, preserving user edits.
    service_id = (
        service_id_override
        or hashlib.sha256(
            (identity + runtime["id"] + ",".join(sorted(uuids))).encode()
        ).hexdigest()[:32]
    )
    existing = db.get("creative_services", service_id)
    if existing:
        return services.public(existing)
    partition = recipe["partition"]
    return services.save(
        Service(
            id=service_id,
            name=recipe["name"],
            runtime_id=runtime["id"],
            gpu_uuids=uuids,
            model=fasth3.model_root(paths) if recipe.get("fasth3") else paths["h3-shared"],
            partition=partition,
            transformer_path="" if recipe.get("fasth3") else paths[f"h3-{partition}-int8"],
            lora_path=paths[recipe["id"]] if recipe["turbo"] else "",
            attention_backend="FASTVIDEO_VSA" if recipe.get("vsa") else "FLASH_ATTN_V100",
        )
    )
