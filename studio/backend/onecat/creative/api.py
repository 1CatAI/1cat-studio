# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import Field

from .. import auth, db, engine, gpu
from ..jobs import TERMINAL, create_job, list_jobs, request_cancel
from . import assets, components, generations, h3_image, h3_video, presets, runs, services, store
from .schema import WORKFLOWS, Document, Service, Strict

router = APIRouter(prefix="/api/creative", dependencies=[Depends(auth.require_admin)])


class RunRequest(Strict):
    node_id: str = Field(max_length=80)
    revision: int = Field(ge=1)
    request_key: str = Field(min_length=16, max_length=80)


def scheduled(kind: str, payload: dict):
    if kind in {"creative_load", "creative_stop"}:
        from ..model_switch import schedule

        return schedule(kind, payload)
    for record in list_jobs():
        if record["state"] not in TERMINAL and record["kind"] == kind:
            original = db.get("jobs", record["id"])
            if original["payload"] == payload:
                return record
    return {k: v for k, v in create_job(kind, payload).items() if k != "payload"}


@router.get("/catalog")
def catalog():
    return {
        "models": generations.catalog(),
        "workflows": WORKFLOWS,
        "presets": presets.listed(),
        "media_tools_available": bool(shutil.which("ffmpeg") and shutil.which("ffprobe")),
        "components": components.listed(),
        "runtimes": [
            {
                "id": r["id"],
                "name": r.get("name", r["id"]),
                "h3_supported": services.runtime_support(r),
                "image_supported": services.runtime_support(r, "image-local"),
            }
            for r in db.all_records("runtimes")
        ],
        "h3_evidence": "https://github.com/1CatAI/1CatRT/pull/2100",
        "h3_status": "native_h3_video",
        "image_status": "native_h3_image",
    }


class H3ImageLoadRequest(Strict):
    model: str = Field(pattern=r"^h3-image-(int8|nvfp4)$")
    runtime_id: str = Field(default="", max_length=80)
    gpu_uuids: list[str] = Field(default_factory=list, max_length=8)
    low_vram: bool = False
    confirm_switch: bool = False


class H3VideoLoadRequest(Strict):
    model: str = Field(default=h3_video.INT8_MODEL_ID, pattern=r"^h3-video-int8$")
    runtime_id: str = Field(default="", max_length=80)
    gpu_uuids: list[str] = Field(default_factory=list, max_length=8)
    low_vram: bool = False
    confirm_switch: bool = False


def _native_video_models_info(installed: dict[str, dict]) -> list[dict]:
    models_out = []
    jobs = list_jobs()
    for mid in h3_video.MODEL_IDS:
        meta = h3_video.VARIANTS[mid]
        req_ids = h3_video.required_components(mid)
        missing = h3_video.missing_components(mid, installed)
        dl_bytes = sum(
            installed[cid].get("download_bytes", installed[cid]["bytes"])
            for cid in missing
            if cid in installed
        )
        total_bytes = sum(installed[cid]["bytes"] for cid in req_ids if cid in installed)
        active_dl = [
            j
            for j in jobs
            if j.get("kind") == "creative_download"
            and j.get("component_id") in req_ids
            and j.get("state") not in TERMINAL
        ]
        models_out.append(
            {
                "id": mid,
                "kind": "video",
                "name": meta["name"],
                "name_en": meta["name_en"],
                "short_name": meta["short_name"],
                "recipe": meta["recipe"],
                "components": req_ids,
                "missing_components": missing,
                "downloaded": len(missing) == 0,
                "download_bytes": dl_bytes,
                "total_bytes": total_bytes,
                "downloading": len(active_dl) > 0,
                "download_jobs": active_dl,
                "reused_text_encoder": (
                    not installed.get("h3-qwen3vl-int8", {}).get("installed")
                    and h3_video.component_installed("h3-qwen3vl-int8", installed)
                ),
            }
        )
    return models_out


def _ordered_creative_runtimes(predicate) -> list[dict]:
    """Order compatible creative runtimes: default_runtime_id first, then newest version."""
    from packaging.version import InvalidVersion, Version

    default_id = str((db.settings() or {}).get("default_runtime_id") or "")

    def _sort_key(rt: dict) -> tuple[int, Version, str]:
        caps = rt.get("capabilities") or {}
        raw_ver = str(caps.get("engine_version") or caps.get("distribution_version") or "0").strip()
        try:
            ver = Version(raw_ver.split("-", 1)[0])
        except InvalidVersion:
            ver = Version("0")
        return (1 if rt.get("id") == default_id else 0, ver, str(rt.get("id") or ""))

    return sorted(
        (r for r in db.all_records("runtimes") if predicate(r)),
        key=_sort_key,
        reverse=True,
    )


@router.get("/h3-image/status")
def h3_image_status():
    installed = {c["id"]: c for c in components.listed()}
    v100_gpus = presets.v100_devices()
    llm_by_gpu: dict[str, str] = {}
    for inst in engine.running_instances():
        prof = inst.get("profile") or {}
        for u in prof.get("gpu_uuids") or []:
            llm_by_gpu[u] = prof.get("name") or prof.get("served_model_name") or "LLM"
    if not llm_by_gpu:
        active = engine.private_state()
        if active.get("pid"):
            prof = active.get("profile") or {}
            for u in prof.get("gpu_uuids") or []:
                llm_by_gpu[u] = prof.get("name") or prof.get("served_model_name") or "LLM"

    runtimes_list = [
        {
            "id": r["id"],
            "name": r.get("name", r["id"]),
            "version": (r.get("capabilities") or {}).get("engine_version") or "",
        }
        for r in _ordered_creative_runtimes(h3_image.supported)
    ]
    h3_services = [
        services.public(s)
        for s in db.all_records("creative_services")
        if s.get("kind") == "image-local" and h3_image.is_checkpoint(s.get("checkpoint"))
    ]
    active_service = next(
        (
            s
            for s in h3_services
            if (s.get("instance") or {}).get("state") in {"ready", "loading", "stopping"}
        ),
        None,
    )
    models_out = []
    for mid in h3_image.MODEL_IDS:
        meta = h3_image.VARIANTS[mid]
        req_ids = h3_image.required_components(mid)
        missing = [cid for cid in req_ids if not installed.get(cid, {}).get("installed")]
        dl_bytes = sum(
            installed[cid].get("download_bytes", installed[cid]["bytes"])
            for cid in missing
            if cid in installed
        )
        total_bytes = sum(installed[cid]["bytes"] for cid in req_ids if cid in installed)
        active_dl = [
            j
            for j in list_jobs()
            if j.get("kind") == "creative_download"
            and j.get("component_id") in req_ids
            and j.get("state") not in TERMINAL
        ]
        models_out.append(
            {
                "id": mid,
                "name": meta["name"],
                "name_en": meta["name_en"],
                "short_name": meta["short_name"],
                "recipe": meta["recipe"],
                "nvfp4": meta["nvfp4"],
                "components": req_ids,
                "missing_components": missing,
                "downloaded": len(missing) == 0,
                "download_bytes": dl_bytes,
                "total_bytes": total_bytes,
                "downloading": len(active_dl) > 0,
                "download_jobs": active_dl,
            }
        )
    h3_video_runtimes = [
        {
            "id": r["id"],
            "name": r.get("name", r["id"]),
            "version": (r.get("capabilities") or {}).get("engine_version") or "",
        }
        for r in _ordered_creative_runtimes(h3_video.supported)
    ]
    h3_video_services = [
        services.public(s)
        for s in db.all_records("creative_services")
        if s.get("kind") == "h3-local" and h3_video.is_checkpoint(s.get("checkpoint"))
    ]
    active_video_service = next(
        (
            s
            for s in h3_video_services
            if (s.get("instance") or {}).get("state") in {"ready", "loading", "stopping"}
        ),
        None,
    )
    active_native_service = active_service or active_video_service
    return {
        "models": models_out,
        "video_models": _native_video_models_info(installed),
        "runtimes": runtimes_list,
        "video_runtimes": h3_video_runtimes,
        "hardware_available": presets.native_h3_hardware_available(v100_gpus),
        "gpus": [
            {
                "index": d["index"],
                "uuid": d["uuid"],
                "name": d.get("name", ""),
                "memory_total_mib": d.get("memory_total_mib", 0),
                "memory_used_mib": d.get("memory_used_mib", 0),
                "llm_owner": llm_by_gpu.get(d["uuid"]),
                "busy_external": bool(
                    [
                        p
                        for p in d.get("processes", [])
                        if p["pid"] not in (services.owned_pids() | engine.owned_pids())
                    ]
                ),
            }
            for d in v100_gpus
        ],
        "active_service": active_service,
        "active_video_service": active_video_service,
        "active_native_service": active_native_service,
        "services": h3_services,
        "video_services": h3_video_services,
        "sizes": h3_image.H3_IMAGE_SIZES,
        "video_sizes": h3_video.H3_VIDEO_SIZES,
        "video_frames": h3_video.H3_VIDEO_FRAMES,
    }


@router.post("/h3-image/download/{model_id}")
def h3_image_download(model_id: str):
    if not h3_image.is_checkpoint(model_id):
        raise HTTPException(404, "Unknown MiniMax-H3-Image variant")
    installed = {c["id"]: c for c in components.listed()}
    jobs_started = []
    for cid in h3_image.required_components(model_id):
        if installed.get(cid, {}).get("installed"):
            continue
        job_rec, _ = components.schedule_download(cid)
        jobs_started.append(job_rec)
    return {"model": model_id, "jobs": jobs_started}


@router.post("/h3-image/load")
def h3_image_load(payload: H3ImageLoadRequest):
    import hashlib

    if not h3_image.is_checkpoint(payload.model):
        raise HTTPException(400, "Unknown MiniMax-H3-Image variant")
    installed = {c["id"]: c for c in components.listed()}
    req_ids = h3_image.required_components(payload.model)
    missing = [cid for cid in req_ids if not installed.get(cid, {}).get("installed")]
    if missing:
        raise HTTPException(
            409,
            f"请先下载模型权重组件（缺少 {len(missing)} 项）/ Download required weights first: "
            + ", ".join(missing),
        )
    runtimes_ok = _ordered_creative_runtimes(h3_image.supported)
    runtime = (
        next((r for r in runtimes_ok if r["id"] == payload.runtime_id), None)
        if payload.runtime_id
        else (runtimes_ok[0] if runtimes_ok else None)
    )
    if not runtime:
        raise HTTPException(
            400,
            "未检测到支持 MiniMax-H3-Image 常驻服务的 1CatRT 运行环境，请先安装或更新 1CatRT / No compatible 1CatRT image-serve runtime found",
        )
    devices = presets.v100_devices()
    by_uuid = {d["uuid"]: d for d in devices}
    if payload.gpu_uuids:
        uuids = list(payload.gpu_uuids)
        if len(uuids) != len(set(uuids)) or not set(uuids) <= set(by_uuid):
            raise HTTPException(
                400,
                "所选显卡不可用或包含非 V100 16GB/32GB 显卡 / Selected GPUs are unavailable or unsupported",
            )
        selected_devs = [by_uuid[u] for u in uuids]
    else:
        selected_devs = presets.select_default_native_h3_gpus(devices)
        uuids = [d["uuid"] for d in selected_devs]
    try:
        requires_low_vram = presets.validate_native_h3_gpus(
            selected_devs, label="MiniMax-H3-Image"
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    desired_low_vram = (payload.low_vram or requires_low_vram) if len(uuids) == 4 else False
    comp_paths = {cid: installed[cid]["installed"]["path"] for cid in req_ids}
    root_path = h3_image.model_root(comp_paths, payload.model)
    sid = hashlib.sha256(
        (
            f"{payload.model}:{runtime['id']}:{','.join(sorted(uuids))}:{int(desired_low_vram)}"
        ).encode()
    ).hexdigest()[:32]

    impacts_list = generations.impacts({"service_id": sid, "gpu_uuids": uuids})
    if impacts_list and not payload.confirm_switch:
        raise HTTPException(
            409,
            detail={
                "code": "confirm_switch_required",
                "message": "所选显卡上正在运行其他模型，确认后将先卸载它们再加载 MiniMax-H3-Image",
                "impacts": impacts_list,
            },
        )

    existing = db.get("creative_services", sid)
    if existing and services.instance(sid).get("state") == "ready":
        return {"service": services.public(existing), "already_ready": True}

    if (
        existing
        and existing.get("model") == root_path
        and existing.get("checkpoint") == payload.model
        and existing.get("runtime_id") == runtime["id"]
        and list(existing.get("gpu_uuids") or []) == uuids
        and bool(existing.get("low_vram")) == desired_low_vram
        and (services.requires_stop(sid) or services.pending_lifecycle(sid))
    ):
        job = scheduled("creative_load", {"service_id": sid})
        return {"service": services.public(existing), "job": job, "impacts": impacts_list}

    mode_label = (
        "2卡紧凑" if len(uuids) == 2 else ("4卡低显存" if desired_low_vram else "4卡全速")
    )
    svc = services.save(
        Service(
            id=sid,
            name=f"{h3_image.VARIANTS[payload.model]['name']} · {mode_label}",
            kind="image-local",
            model=root_path,
            checkpoint=payload.model,
            low_vram=desired_low_vram,
            runtime_id=runtime["id"],
            gpu_uuids=uuids,
        )
    )
    job = scheduled("creative_load", {"service_id": svc["id"]})
    return {"service": svc, "job": job, "impacts": impacts_list}


@router.post("/h3-image/unload")
def h3_image_unload():
    stopped = []
    for s in db.all_records("creative_services"):
        if s.get("kind") == "image-local" and h3_image.is_checkpoint(s.get("checkpoint")):
            if services.requires_stop(s["id"]) or services.pending_lifecycle(s["id"]):
                stopped.append(scheduled("creative_stop", {"service_id": s["id"]}))
    return {"ok": True, "jobs": stopped}


@router.get("/h3-video/status")
def h3_video_status():
    base = h3_image_status()
    return {
        "models": base["video_models"],
        "runtimes": base["video_runtimes"],
        "hardware_available": base["hardware_available"],
        "gpus": base["gpus"],
        "active_service": base["active_video_service"],
        "services": base["video_services"],
        "sizes": h3_video.H3_VIDEO_SIZES,
        "frames": h3_video.H3_VIDEO_FRAMES,
    }


@router.post("/h3-video/download/{model_id}")
def h3_video_download(model_id: str):
    if not h3_video.is_checkpoint(model_id):
        raise HTTPException(404, "Unknown MiniMax-H3-Video variant")
    installed = {c["id"]: c for c in components.listed()}
    jobs_started = []
    for cid in h3_video.missing_components(model_id, installed):
        job_rec, _ = components.schedule_download(cid)
        jobs_started.append(job_rec)
    return {"model": model_id, "jobs": jobs_started}


@router.post("/h3-video/load")
def h3_video_load(payload: H3VideoLoadRequest):
    import hashlib

    if not h3_video.is_checkpoint(payload.model):
        raise HTTPException(400, "Unknown MiniMax-H3-Video variant")
    installed = {c["id"]: c for c in components.listed()}
    missing = h3_video.missing_components(payload.model, installed)
    if missing:
        raise HTTPException(
            409,
            f"请先下载视频模型权重组件（缺少 {len(missing)} 项）/ Download required video weights first: "
            + ", ".join(missing),
        )
    runtimes_ok = _ordered_creative_runtimes(h3_video.supported)
    runtime = (
        next((r for r in runtimes_ok if r["id"] == payload.runtime_id), None)
        if payload.runtime_id
        else (runtimes_ok[0] if runtimes_ok else None)
    )
    if not runtime:
        raise HTTPException(
            400,
            "未检测到支持 MiniMax-H3-Video 常驻服务的 1CatRT 运行环境，请先安装或更新 1CatRT / No compatible 1CatRT video-serve runtime found",
        )
    devices = presets.v100_devices()
    by_uuid = {d["uuid"]: d for d in devices}
    if payload.gpu_uuids:
        uuids = list(payload.gpu_uuids)
        if len(uuids) != len(set(uuids)) or not set(uuids) <= set(by_uuid):
            raise HTTPException(
                400,
                "所选显卡不可用或包含非 V100 16GB/32GB 显卡 / Selected GPUs are unavailable or unsupported",
            )
        selected_devs = [by_uuid[u] for u in uuids]
    else:
        selected_devs = presets.select_default_native_h3_gpus(devices)
        uuids = [d["uuid"] for d in selected_devs]
    try:
        requires_low_vram = presets.validate_native_h3_gpus(
            selected_devs, label="MiniMax-H3-Video"
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    desired_low_vram = (payload.low_vram or requires_low_vram) if len(uuids) == 4 else False
    comp_paths = {
        cid: c["installed"]["path"] for cid, c in installed.items() if c.get("installed")
    }
    root_path = h3_video.model_root(comp_paths, payload.model)
    sid = hashlib.sha256(
        (
            f"{payload.model}:{runtime['id']}:{','.join(sorted(uuids))}:{int(desired_low_vram)}"
        ).encode()
    ).hexdigest()[:32]

    impacts_list = generations.impacts({"service_id": sid, "gpu_uuids": uuids})
    if impacts_list and not payload.confirm_switch:
        raise HTTPException(
            409,
            detail={
                "code": "confirm_switch_required",
                "message": "所选显卡上正在运行其他模型，确认后将先卸载它们再加载 MiniMax-H3-Video",
                "impacts": impacts_list,
            },
        )

    existing = db.get("creative_services", sid)
    if existing and services.instance(sid).get("state") == "ready":
        return {"service": services.public(existing), "already_ready": True}

    if (
        existing
        and existing.get("model") == root_path
        and existing.get("checkpoint") == payload.model
        and existing.get("runtime_id") == runtime["id"]
        and list(existing.get("gpu_uuids") or []) == uuids
        and bool(existing.get("low_vram")) == desired_low_vram
        and (services.requires_stop(sid) or services.pending_lifecycle(sid))
    ):
        job = scheduled("creative_load", {"service_id": sid})
        return {"service": services.public(existing), "job": job, "impacts": impacts_list}

    mode_label = (
        "2卡紧凑" if len(uuids) == 2 else ("4卡低显存" if desired_low_vram else "4卡全速")
    )
    svc = services.save(
        Service(
            id=sid,
            name=f"{h3_video.VARIANTS[payload.model]['name']} · {mode_label}",
            kind="h3-local",
            partition="ref2va",
            model=root_path,
            checkpoint=payload.model,
            low_vram=desired_low_vram,
            runtime_id=runtime["id"],
            gpu_uuids=uuids,
        )
    )
    job = scheduled("creative_load", {"service_id": svc["id"]})
    return {"service": svc, "job": job, "impacts": impacts_list}


@router.post("/h3-video/unload")
def h3_video_unload():
    stopped = []
    for s in db.all_records("creative_services"):
        if s.get("kind") == "h3-local" and h3_video.is_checkpoint(s.get("checkpoint")):
            if services.requires_stop(s["id"]) or services.pending_lifecycle(s["id"]):
                stopped.append(scheduled("creative_stop", {"service_id": s["id"]}))
    return {"ok": True, "jobs": stopped}


@router.post("/native/unload")
def native_creative_unload():
    stopped = []
    for s in db.all_records("creative_services"):
        is_native_img = s.get("kind") == "image-local" and h3_image.is_checkpoint(s.get("checkpoint"))
        is_native_vid = s.get("kind") == "h3-local" and h3_video.is_checkpoint(s.get("checkpoint"))
        if is_native_img or is_native_vid:
            if services.requires_stop(s["id"]) or services.pending_lifecycle(s["id"]):
                stopped.append(scheduled("creative_stop", {"service_id": s["id"]}))
    return {"ok": True, "jobs": stopped}


class PresetRequest(Strict):
    runtime_id: str = Field(default="", max_length=80)
    gpu_uuids: list[str] | None = Field(default=None, max_length=32)


@router.post("/presets/{identity}")
def create_preset(identity: str, payload: PresetRequest):
    return presets.create(identity, payload.runtime_id, payload.gpu_uuids)


@router.post("/components/{identity}/download")
def download(identity: str):
    if identity not in {c["id"] for c in components.catalog()}:
        raise HTTPException(404, "Component not in verified source catalog")
    return components.schedule_download(identity)[0]


@router.get("/projects")
def projects():
    return {
        "items": [
            {
                "id": p["id"],
                "title": p["title"],
                "updated_at": p["updated_at"],
                "node_count": len(p["nodes"]),
            }
            for p in db.all_records("canvases")
        ]
    }


@router.post("/projects")
def create_project(payload: Document):
    return store.create(payload)


@router.get("/projects/{identity}")
def get_project(identity: str):
    value = store.project(identity)
    return {
        **value,
        "assets": [
            assets.public(store.require("creative_assets", a))
            for a in {n["asset_id"] for n in value["nodes"] if n.get("asset_id")}
        ],
    }


@router.put("/projects/{identity}")
def save_project(identity: str, payload: Document):
    return store.save(identity, payload)


@router.delete("/projects/{identity}")
def delete_project(identity: str):
    store.project(identity)
    runs.reconcile()
    if any(
        r["project_id"] == identity and r["state"] not in TERMINAL
        for r in db.all_records("creative_runs")
    ):
        raise ValueError("Cancel or finish this canvas's tasks before deleting it")
    db.delete("canvases", identity)
    return {"ok": True}


@router.post("/assets")
async def upload_asset(file: UploadFile):
    path = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=assets.root(), suffix=".upload", delete=False
        ) as output:
            path = Path(output.name)
            count = 0
            while chunk := await file.read(1024**2):
                count += len(chunk)
                if count > assets.MAX_BYTES:
                    raise ValueError("Asset exceeds 256 MiB")
                output.write(chunk)
        result = await asyncio.to_thread(
            assets.ingest, path, file.content_type or "", file.filename or "asset"
        )
        return assets.public(result)
    finally:
        await file.close()
        if path:
            path.unlink(missing_ok=True)


@router.get("/assets/{identity}/content")
def read_asset(identity: str, download: bool = False):
    asset, path = assets.path_for(identity)
    return FileResponse(
        path,
        media_type=asset["mime"],
        filename=asset["name"] if download else None,
        headers={
            "Cache-Control": "private, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/assets/{identity}/thumbnail")
def thumbnail(identity: str):
    asset, path = assets.path_for(identity, thumbnail=True)
    return FileResponse(
        path,
        media_type="image/jpeg" if asset.get("thumbnail") else asset["mime"],
        headers={
            "Cache-Control": "private, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/services")
def list_services():
    return {"items": [services.public(s) for s in db.all_records("creative_services")]}


@router.post("/services")
def save_service(payload: Service):
    return services.save(payload)


@router.post("/services/{identity}/load")
def load_service(identity: str):
    store.require("creative_services", identity)
    return scheduled("creative_load", {"service_id": identity})


@router.post("/services/{identity}/stop")
def stop_service(identity: str):
    service = store.require("creative_services", identity)
    if service["kind"] not in {"h3-local", "image-local"}:
        raise ValueError("External services are managed by their owners")
    return scheduled("creative_stop", {"service_id": identity})


@router.get("/services/{identity}/log")
def service_log(identity: str):
    store.require("creative_services", identity)
    from ..config import state_root

    return {"text": engine.read_log_tail(state_root() / "logs" / f"creative-{identity}.log", 40000)}


@router.delete("/services/{identity}")
def delete_service(identity: str):
    store.require("creative_services", identity)
    if services.pending_lifecycle(identity):
        raise ValueError("Wait for the queued service operation before deleting its configuration")
    if (
        services.requires_stop(identity)
        and db.get("creative_services", identity)["kind"] in {"h3-local", "image-local"}
    ):
        raise ValueError("Stop the owned creative service before removing it")
    if any(
        r["service_id"] == identity and r["state"] not in TERMINAL
        for r in db.all_records("creative_runs")
    ):
        raise ValueError("Wait for pending tasks before removing this service")
    db.delete("creative_services", identity)
    db.delete("creative_instances", identity)
    db.delete("secrets", "creative-" + identity)
    return {"ok": True}


@router.get("/projects/{identity}/runs")
def list_runs(identity: str):
    store.project(identity)
    runs.reconcile()
    return {
        "items": [
            runs.public(r) for r in db.all_records("creative_runs") if r["project_id"] == identity
        ][:200]
    }


@router.post("/projects/{identity}/runs")
def create_run(identity: str, payload: RunRequest):
    return runs.public(runs.queue(identity, payload.node_id, payload.revision, payload.request_key))


@router.post("/runs/{identity}/cancel")
def cancel_run(identity: str):
    run = store.require("creative_runs", identity)
    if run["state"] not in TERMINAL and run.get("job_id"):
        db.patch("creative_runs", identity, {"cancel_requested": True})
        request_cancel(run["job_id"])
    return {"ok": True}


@router.post("/runs/{identity}/resume")
def resume_run(identity: str):
    runs.reconcile()
    run = store.require("creative_runs", identity)
    if run["state"] != "failed" or not run.get("upstream_id"):
        raise ValueError("Only an interrupted task with an existing backend ID can be resumed")
    # Monitoring resumes the original backend task; it never resubmits generation.
    db.patch(
        "creative_runs",
        identity,
        {"state": "queued", "stage": "queued", "error": None, "cancel_requested": False},
    )
    try:
        job = create_job("creative_generate", {"run_id": identity})
    except Exception:
        db.patch("creative_runs", identity, {"state": "failed"})
        raise
    db.patch("creative_runs", identity, {"job_id": job["id"]})
    return runs.public(store.require("creative_runs", identity))


@router.post("/generations/prepare")
def prepare_generation(payload: generations.Intent):
    return generations.prepare(payload)


@router.post("/generations", status_code=202)
def create_generation(payload: generations.Submit):
    return generations.submit(payload)


@router.get("/generations")
def list_generations(before: str | None = None, limit: int = 24):
    runs.reconcile()
    limit = min(60, max(1, limit))
    timestamp, identity = None, ""
    if before:
        try:
            value, _, identity = before.partition(":")
            timestamp = float(value)
            import math
            if not math.isfinite(timestamp):
                raise ValueError()
        except ValueError as error:
            raise HTTPException(422, "Invalid creation cursor") from error
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT data FROM records WHERE bucket='creative_runs' "
            "AND (? IS NULL OR json_extract(data,'$.created_at') < ? "
            "OR (json_extract(data,'$.created_at') = ? AND id < ?)) "
            "ORDER BY json_extract(data,'$.created_at') DESC, id DESC LIMIT ?",
            (timestamp, timestamp, timestamp, identity, limit+1)
        ).fetchall()
    import json
    records = [json.loads(row[0]) for row in rows]
    last = records[limit-1] if len(records) > limit else None
    return {"items": [runs.public(r) for r in records[:limit]],
            "next_cursor": f"{last['created_at']}:{last['id']}" if last else None}



@router.get("/runs/{identity}")
def get_run(identity: str):
    runs.reconcile()
    return runs.public(store.require("creative_runs", identity))


@router.delete("/runs/{identity}")
def delete_run(identity: str):
    return runs.delete_run(identity)


@router.post("/projects/{identity}/runs/prepare")
def prepare_canvas_generation(identity: str, payload: RunRequest):
    return generations.prepare_canvas(identity, payload.node_id, payload.revision)
