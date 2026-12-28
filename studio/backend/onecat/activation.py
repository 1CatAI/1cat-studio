# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Machine activation: bind delivered presets to the GPUs this machine actually has.

A bundle can be produced on one machine and installed on another, or a card can be
replaced. Presets carry the GPU UUIDs they were created with, so a delivered state
would otherwise reference hardware that is not present. Activation resolves the
authorized GPUs of the running host and re-binds every preset that no longer
matches, keeping the preset's parallel width when the host can satisfy it.
"""

from __future__ import annotations

import csv
import json
import subprocess
from pathlib import Path

HELPER = Path("/usr/local/libexec/onecat-gpu-helper")
SMI = "/usr/bin/nvidia-smi"
V100 = [7, 0]


def detected_gpus() -> list[dict]:
    """Every GPU the driver reports, in PCI order, with the facts a binding needs."""
    fields = "uuid,compute_cap,name,memory.total,index"
    result = subprocess.run(
        [SMI, "--query-gpu=" + fields, "--format=csv,noheader,nounits"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if result.returncode:
        raise ValueError("NVIDIA driver is unavailable: " + result.stderr.strip()[:200])
    devices = []
    for values in csv.reader(result.stdout.splitlines()):
        values = [value.strip() for value in values]
        if len(values) < 3 or not values[0].startswith("GPU-"):
            continue
        try:
            capability = [int(part) for part in values[1].split(".")]
        except ValueError:
            capability = None
        devices.append({"uuid": values[0], "compute_capability": capability, "name": values[2],
                        "memory_total_mib": int(values[3]) if len(values) > 3 and values[3].isdigit() else None,
                        "index": int(values[4]) if len(values) > 4 and values[4].isdigit() else len(devices)})
    return devices


def authorized_uuids() -> tuple[list[str] | None, dict | None]:
    """The GPUs this user may control, or None when system authorization is pending."""
    try:
        result = subprocess.run(
            ["sudo", "-n", str(HELPER), "check"], capture_output=True, text=True, timeout=20, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None, None
    if result.returncode:
        return None, None
    try:
        data = json.loads(result.stdout)
    except ValueError:
        return None, None
    if not data.get("available"):
        return None, None
    return list(data.get("allowed_uuids") or []), data.get("binding")


def choose(pool: list[dict], profile: dict, wanted: int) -> tuple[list[dict], list[str]]:
    """Pick `wanted` GPUs, preferring the class the preset was validated for."""
    notes = []
    preference = V100 if str(profile.get("dtype", "")).lower() in {"half", "float16"} else None
    preferred = [d for d in pool if preference and d.get("compute_capability") == preference]
    chosen = (preferred or pool)[:wanted]
    if len(chosen) < wanted:
        notes.append(
            "host has %d usable GPU(s) but the preset asks for %d" % (len(chosen), wanted)
        )
    return chosen, notes


def _adapt_tp_width(wanted: int, available_count: int) -> int:
    """Pick the largest valid power-of-2 TP width <= min(wanted, available_count)."""
    cap = max(1, min(wanted, available_count))
    width = 1
    while width * 2 <= cap:
        width *= 2
    return width


def rebind_profiles(
    *,
    apply: bool = True,
    adapt_topology: bool = False,
    devices: list[dict] | None = None,
    allowed_uuids: list[str] | None = None,
) -> dict:
    """Re-bind presets & creative services whose GPUs are gone. Idempotent; returns a report.

    When `adapt_topology=True` (explicit operator rebind action), profiles cloned across
    different GPU counts or VRAM tiers are also adapted to the best available local GPUs
    instead of staying permanently blocked on absent UUIDs.
    """
    from . import db, gpu_setup
    from .portable_gpu import (
        apply_binding,
        cleanup_stale_gpu_records,
        rebind_creative_services,
        remember_devices,
        replacement,
    )

    devices = list(devices) if devices is not None else detected_gpus()
    if apply:
        remember_devices(devices)
    present = {d["uuid"]: d for d in devices if d.get("uuid")}
    if allowed_uuids is not None:
        allowed, binding = list(allowed_uuids), None
    else:
        allowed, binding = authorized_uuids()
    if allowed is None:
        pool = list(devices) if gpu_setup.stored_binding() is None else []
        authorized = False
    else:
        pool = [present[uuid] for uuid in allowed if uuid in present]
        authorized = True

    report = {
        "detected_gpu_count": len(devices),
        "authorized": authorized,
        "binding": binding,
        "usable_uuids": [d["uuid"] for d in pool],
        "profiles": [],
        "creative_services": [],
        "warnings": [],
    }
    if not pool:
        report["warnings"].append(
            "No usable GPU is authorized yet; finish GPU authorization in Studio Settings"
        )

    kept = 0
    rebound = 0
    for profile in db.all_records("profiles"):
        pinned = list(profile.get("gpu_uuids") or [])
        missing = [uuid for uuid in pinned if uuid not in present]
        entry = {"id": profile["id"], "name": profile.get("name")}
        if pinned and not missing:
            kept += 1
            entry["action"] = "kept"
            report["profiles"].append(entry)
            continue
        if not pool:
            entry["action"] = "blocked"
            report["profiles"].append(entry)
            continue
        wanted = int(profile.get("tensor_parallel_size") or 0) or len(pool)
        wanted = max(1, wanted)
        adapted_tp = False
        if missing:
            uuids = replacement(profile, devices, pool)
            chosen = [present[u] for u in uuids or []]
            notes = []
            if not chosen and adapt_topology:
                target_width = _adapt_tp_width(wanted, len(pool))
                chosen, notes = choose(pool, profile, target_width)
                adapted_tp = len(chosen) != wanted
        else:
            target_width = _adapt_tp_width(wanted, len(pool)) if adapt_topology else wanted
            chosen, notes = choose(pool, profile, target_width)
            adapted_tp = len(chosen) != wanted
        if not chosen or (not adapt_topology and len(chosen) != wanted):
            entry["action"] = "blocked"
            report["warnings"].append("%s: no compatible %d-GPU binding" % (profile.get("name"), wanted))
            report["profiles"].append(entry)
            continue
        new_uuids = [d["uuid"] for d in chosen]
        entry.update(
            {
                "action": "rebound",
                "missing": len(missing),
                "from": pinned,
                "to": new_uuids,
                "tensor_parallel_size": {"from": profile.get("tensor_parallel_size"), "to": len(chosen)},
            }
        )
        if notes:
            entry["notes"] = notes
            report["warnings"].extend("%s: %s" % (profile.get("name"), note) for note in notes)
        rebound += 1
        if apply:
            if adapted_tp:
                updated = dict(profile)
                updated["gpu_uuids"] = new_uuids
                updated["tensor_parallel_size"] = len(chosen)
                db.put("profiles", profile["id"], updated)
                profile["gpu_uuids"] = new_uuids
                profile["tensor_parallel_size"] = len(chosen)
            else:
                apply_binding(profile, new_uuids)
        report["profiles"].append(entry)

    creative_report = (
        rebind_creative_services(devices, pool, apply=apply)
        if pool
        else {"rebound": 0, "kept": 0, "blocked": 0, "services": []}
    )
    report["creative_services"] = creative_report["services"]
    report["creative_rebound"] = creative_report["rebound"]

    if apply:
        cleanup = cleanup_stale_gpu_records(set(present.keys()))
    else:
        cleanup = {
            "stale_policies_removed": sum(
                1 for r in db.all_records("gpu_policies") if r.get("id") not in present
            ),
            "stale_hardware_removed": sum(
                1 for r in db.all_records("hardware") if r.get("id") not in present
            ),
            "restore_error_cleared": False,
        }
    report.update(cleanup)
    report["kept"] = kept
    report["rebound"] = rebound
    report["applied"] = apply
    return report


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Bind Studio presets to this machine's GPUs")
    parser.add_argument("--dry-run", action="store_true", help="Report without writing")
    args = parser.parse_args()
    report = rebind_profiles(apply=not args.dry_run)
    print(json.dumps(report, ensure_ascii=False, indent=1))
    if report["warnings"]:
        for warning in report["warnings"]:
            print("warning: " + warning, file=__import__("sys").stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


def validated_runtimes() -> list[dict]:
    from . import db

    return [record for record in db.all_records("runtimes") if record.get("validated")]


def _runtime_version(record: dict):
    from packaging.version import InvalidVersion, Version

    capabilities = record.get("capabilities") or {}
    text = str(
        (record.get("release") or {}).get("version")
        or capabilities.get("distribution_version")
        or capabilities.get("vllm_version")
        or "0"
    )
    try:
        return Version(text.split("+")[0])
    except InvalidVersion:
        return Version("0")


def best_runtime(family: str, catalog_id: str | None = None) -> dict | None:
    """The runtime a preset should use now: same family/engine generation first, then newest install."""
    from . import native_rt
    from .catalog import entry, runtime_family, runtime_matches

    checkpoint = entry(catalog_id) or {}
    available = [r for r in validated_runtimes() if runtime_matches(checkpoint, r)]
    if not available:
        return None
    same = [record for record in available if family and runtime_family(record) == family]
    if same:
        pool = same
    elif family.startswith("1."):
        # Preserve V1 Python runtime for legacy 1.x presets while a V1 runtime is still present;
        # fall back seamlessly to V2 when V1 has been replaced by 1CatRT V2.
        legacy = [r for r in available if not native_rt.is_native(r)]
        pool = legacy or available
    elif family.startswith("2."):
        v2 = [r for r in available if native_rt.is_native(r)]
        pool = v2 or available
    else:
        pool = available
    pool.sort(
        key=lambda record: (
            bool(record.get("managed")),
            _runtime_version(record),
            record.get("validated_at") or 0,
        ),
        reverse=True,
    )
    return pool[0]


def ensure_runtime(profile: dict, *, apply: bool = True) -> dict | None:
    """Move a preset onto a validated runtime when its own one is gone or unvalidated."""
    from . import db
    from .catalog import runtime_family

    current = db.get("runtimes", profile.get("runtime_id") or "")
    if current and current.get("validated"):
        return None
    chosen = best_runtime(runtime_family(current or profile.get("runtime_id")), profile.get("catalog_id"))
    if not chosen:
        return None
    if apply:
        profile["runtime_id"] = chosen["id"]
        db.put("profiles", profile["id"], profile)
    return chosen


def rebind_runtimes(*, apply: bool = True) -> dict:
    """Every preset follows an installed runtime; the runtime stays a replaceable part."""
    from . import db
    from .catalog import runtime_family

    report = {
        "installed": [
            {"id": record["id"], "name": record.get("name"), "family": runtime_family(record)}
            for record in validated_runtimes()
        ],
        "profiles": [],
        "rebound": 0,
        "kept": 0,
        "warnings": [],
        "applied": apply,
    }
    for profile in db.all_records("profiles"):
        current = db.get("runtimes", profile.get("runtime_id") or "")
        if current and current.get("validated"):
            report["kept"] += 1
            continue
        chosen = best_runtime(runtime_family(current or profile.get("runtime_id")), profile.get("catalog_id"))
        entry = {
            "id": profile["id"],
            "name": profile.get("name"),
            "from": profile.get("runtime_id"),
        }
        if not chosen:
            entry["action"] = "blocked"
            report["warnings"].append(
                "%s: no validated runtime is installed" % profile.get("name")
            )
            report["profiles"].append(entry)
            continue
        entry.update({"action": "rebound", "to": chosen["id"]})
        report["rebound"] += 1
        if apply:
            profile["runtime_id"] = chosen["id"]
            db.put("profiles", profile["id"], profile)
        report["profiles"].append(entry)
    return report
