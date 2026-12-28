# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Resolve GPU UUIDs in cloned Studio profiles against compatible local boards."""

from __future__ import annotations

import argparse
import json
import time

from . import db, gpu, gpu_setup


def _uuids(devices: list[dict]) -> list[str]:
    candidates = [
        item
        for item in devices
        if item.get("compute_capability") == [7, 0] and (item.get("memory_total_mib") or 0) >= 15360
    ]
    if len(candidates) != 4:
        # A different GPU topology needs an operator-selected profile; leave it
        # visible in Studio rather than binding a display GPU or a smaller card.
        return []
    uuids = [item.get("uuid") for item in candidates]
    if any(not isinstance(uuid, str) or not uuid.startswith("GPU-") for uuid in uuids):
        return []
    return uuids if len(set(uuids)) == 4 else []


def remember_devices(devices):
    """Keep the card facts on the source disk, including across delayed driver startup."""
    for d in devices:
        uuid = d.get("uuid")
        if not uuid or not d.get("compute_capability") or not d.get("memory_total_mib"):
            continue
        facts = {k: d.get(k) for k in ("compute_capability", "index", "memory_total_mib")}
        if db.get("gpu_binding_history", uuid) != facts:
            db.put("gpu_binding_history", uuid, facts)


def replacement(profile, devices, pool):
    """Return a complete ordered binding, or leave the original available for retry."""
    pinned = profile.get("gpu_uuids") or []
    width = profile.get("tensor_parallel_size")
    present = {d["uuid"] for d in devices if d.get("uuid")}
    if pinned and all(u in present for u in pinned):
        return None
    facts = [db.get("gpu_binding_history", u) for u in pinned]
    if not any(facts):
        # Older V100 images did not record card facts. Keep their established fallback.
        if width == 4 and (profile.get("portable_gpu_binding") or
                           (profile.get("source") == "catalog-default" and
                            profile.get("attention_backend") == "FLASH_ATTN_V100")):
            return _uuids(pool) or None
        return None
    if len(pinned) != width or len(set(pinned)) != width:
        return None
    available = {d["uuid"]: d for d in pool if d.get("uuid")}
    if any(u in present and u not in available for u in pinned):
        return None
    missing = [i for i, u in enumerate(pinned) if u not in present]
    if any(not facts[i] for i in missing):
        return None
    result = pinned.copy()
    for u in pinned:
        available.pop(u, None)
    # Reserve larger cards for the ranks that need them first.
    for i in sorted(missing, key=lambda i: facts[i]["memory_total_mib"], reverse=True):
        old = facts[i]
        candidates = [d for d in available.values()
                      if d.get("compute_capability") == old["compute_capability"]
                      and round((d.get("memory_total_mib") or 0) / 1024)
                      >= round(old["memory_total_mib"] / 1024)]
        if not candidates:
            return None
        best = min(candidates, key=lambda d: (d.get("index") != old.get("index"),
                                              d["memory_total_mib"], d.get("index", 0)))
        result[i] = best["uuid"]
        del available[result[i]]
    return result


def apply_binding(profile, uuids):
    old = profile.get("gpu_uuids", [])
    if profile.get("id"):
        with db.connect() as conn:
            conn.execute(
                "UPDATE records SET data=json_set(data,'$.gpu_uuids',json(?)), updated=? "
                "WHERE bucket='profiles' AND id=? AND coalesce(json_extract(data,'$.gpu_uuids'),'[]')=json(?) "
                "AND coalesce(json_extract(data,'$.tensor_parallel_size'),1)=?",
                (json.dumps(uuids), time.time(), profile["id"], json.dumps(old),
                 profile.get("tensor_parallel_size", 1)),
            )
    profile["gpu_uuids"] = uuids


def _pool(devices):
    from .activation import authorized_uuids

    allowed, _ = authorized_uuids()
    if allowed is None:
        return [] if gpu_setup.stored_binding() is not None else devices
    return [d for d in devices if d.get("uuid") in allowed]


def rebind_profile(profile):
    pinned = profile.get("gpu_uuids") or []
    devices = gpu.snapshot()["gpus"]
    if not devices:
        return False
    if pinned and set(pinned).issubset(d.get("uuid") for d in devices):
        remember_devices([d for d in devices if d.get("uuid") in pinned])
        return False
    uuids = replacement(profile, devices, _pool(devices))
    if not uuids:
        return False
    apply_binding(profile, uuids)
    return True


def cleanup_stale_gpu_records(present_uuids: set[str]) -> dict:
    """Remove persisted per-GPU power/clock policies and errors for GPUs absent on this host."""
    if not present_uuids:
        return {"stale_policies_removed": 0, "stale_hardware_removed": 0, "restore_error_cleared": False}
    stale_policies = [
        record["id"]
        for record in db.all_records("gpu_policies")
        if record.get("id") and record["id"] not in present_uuids
    ]
    for uuid in stale_policies:
        db.delete("gpu_policies", uuid)
    stale_hardware = [
        record["id"]
        for record in db.all_records("hardware")
        if record.get("id") and record["id"] not in present_uuids
    ]
    for uuid in stale_hardware:
        db.delete("hardware", uuid)
    restore_error_cleared = False
    if stale_policies and db.get("gpu_control", "restore_error"):
        db.delete("gpu_control", "restore_error")
        restore_error_cleared = True
    return {
        "stale_policies_removed": len(stale_policies),
        "stale_hardware_removed": len(stale_hardware),
        "restore_error_cleared": restore_error_cleared,
    }


def rebind_creative_services(devices: list[dict], pool: list[dict], *, apply: bool = True) -> dict:
    """Re-bind local creative services (H3-Image / H3-Video / Z-Image) whose GPUs are gone."""
    from .creative import h3_image, h3_video, presets

    present = {d["uuid"]: d for d in devices if d.get("uuid")}
    pool_by_uuid = {d["uuid"]: d for d in pool if d.get("uuid")}
    v100_pool = [
        d
        for d in sorted(pool, key=lambda item: item.get("index", 0))
        if "V100" in (d.get("name") or "") and (d.get("memory_total_mib") or 0) >= presets.V100_16G_MIN_MIB
    ]
    v100_32g_pool = [
        d for d in v100_pool if (d.get("memory_total_mib") or 0) >= presets.V100_32G_MIN_MIB
    ]

    report = {"rebound": 0, "kept": 0, "blocked": 0, "services": []}
    for svc in db.all_records("creative_services"):
        if svc.get("kind") not in {"h3-local", "image-local"}:
            continue
        pinned = list(svc.get("gpu_uuids") or [])
        missing = [u for u in pinned if u not in present]
        if pinned and not missing:
            report["kept"] += 1
            report["services"].append({"id": svc["id"], "name": svc.get("name"), "action": "kept"})
            continue

        is_native_h3 = (
            (svc.get("kind") == "image-local" and h3_image.is_checkpoint(svc.get("checkpoint")))
            or (svc.get("kind") == "h3-local" and h3_video.is_checkpoint(svc.get("checkpoint")))
        )
        chosen: list[dict] = []
        desired_low_vram: bool | None = None
        if is_native_h3:
            chosen = presets.select_default_native_h3_gpus(v100_pool)
            if chosen:
                try:
                    requires_low = presets.validate_native_h3_gpus(chosen)
                    desired_low_vram = (
                        (bool(svc.get("low_vram")) or requires_low) if len(chosen) == 4 else False
                    )
                except ValueError:
                    chosen = []
        elif svc.get("kind") == "image-local":
            if v100_32g_pool:
                chosen = v100_32g_pool[:1]
            elif v100_pool:
                chosen = v100_pool[:1]
            elif pool_by_uuid:
                chosen = [sorted(pool, key=lambda item: item.get("index", 0))[0]]
        else:
            if len(v100_32g_pool) >= 4:
                chosen = v100_32g_pool[:4]

        if not chosen:
            report["blocked"] += 1
            report["services"].append({"id": svc["id"], "name": svc.get("name"), "action": "blocked"})
            continue

        new_uuids = [d["uuid"] for d in chosen]
        if apply:
            patch = {"gpu_uuids": new_uuids, "updated_at": time.time()}
            if desired_low_vram is not None:
                patch["low_vram"] = desired_low_vram
            db.patch("creative_services", svc["id"], patch)
        report["rebound"] += 1
        report["services"].append(
            {
                "id": svc["id"],
                "name": svc.get("name"),
                "action": "rebound",
                "from": pinned,
                "to": new_uuids,
            }
        )
    return report


def rebind(*, wait_seconds: float = 0) -> list[str]:
    deadline = time.monotonic() + max(0, wait_seconds)
    while True:
        devices = gpu.snapshot()["gpus"]
        uuids = _uuids(devices)
        remaining = deadline - time.monotonic()
        if uuids or remaining <= 0:
            break
        time.sleep(min(1, remaining))
    if devices:
        remember_devices(devices)
        present = {d.get("uuid") for d in devices if d.get("uuid")}
        cleanup_stale_gpu_records(present)
        pool = None
        for profile in db.all_records("profiles"):
            if profile.get("gpu_uuids") and set(profile["gpu_uuids"]) <= present:
                continue
            if pool is None:
                pool = _pool(devices)
            chosen = replacement(profile, devices, pool)
            if chosen:
                apply_binding(profile, chosen)
        if pool is None:
            pool = _pool(devices)
        if pool:
            rebind_creative_services(devices, pool, apply=True)
    return uuids


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wait-seconds", type=float, default=0)
    args = parser.parse_args()
    rebind(wait_seconds=args.wait_seconds)
    print("GPU profile binding check completed.")
