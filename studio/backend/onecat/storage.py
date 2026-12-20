# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""System disk discovery and unified model + cache storage management."""

from __future__ import annotations

import os
import re
from pathlib import Path

from . import db
from .config import state_root

LOCAL_FS_TYPES = frozenset(
    {
        "ext4",
        "ext3",
        "ext2",
        "xfs",
        "btrfs",
        "zfs",
        "f2fs",
        "ntfs",
        "ntfs3",
        "exfat",
        "vfat",
        "apfs",
        "hfs",
        "fuseblk",
        "virtiofs",
        "9p",
    }
)
NETWORK_FS_TYPES = frozenset(
    {
        "nfs",
        "nfs4",
        "cifs",
        "smb3",
        "glusterfs",
        "ceph",
        "lustre",
        "fuse.sshfs",
    }
)
SKIP_MOUNT_PREFIXES = (
    "/boot",
    "/snap",
    "/proc",
    "/sys",
    "/dev",
    "/run",
    "/var/lib/docker",
    "/var/lib/containerd",
    "/var/snap",
    "/usr",
    "/etc",
)
MIN_DISK_BYTES = 1024 ** 3  # Ignore tiny < 1 GiB partitions (EFI, recovery, etc.)


def _unescape_mount_path(raw: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), raw)


def _nearest_existing(path: Path) -> Path:
    cur = path.expanduser()
    try:
        cur = cur.resolve()
    except OSError:
        pass
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    return cur


def _path_device_id(path: Path) -> int | None:
    try:
        return _nearest_existing(path).stat().st_dev
    except OSError:
        return None


def _probe_writable(directory: Path) -> None:
    """Ensure directory exists and is writable by the current service user."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / f".onecat-write-test-{os.getpid()}"
        probe.write_bytes(b"ok")
        probe.unlink(missing_ok=True)
    except OSError as error:
        raise ValueError(
            f"目录不可写：{directory}（{error}）/ Directory is not writable: {directory} ({error})"
        ) from error


def _is_mount_writable(mount: Path, is_state_disk: bool) -> bool:
    try:
        if is_state_disk:
            target = _nearest_existing(state_root())
            return os.access(target, os.W_OK | os.X_OK)
        studio_sub = mount / "onecat-studio"
        if studio_sub.exists():
            return os.access(studio_sub, os.W_OK | os.X_OK)
        return os.access(mount, os.W_OK | os.X_OK)
    except OSError:
        return False


def effective_pack_cache_dir() -> Path:
    configured = str(db.settings().get("pack_cache_directory") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return state_root() / "cache" / "packs"


def effective_model_dir() -> Path:
    return Path(db.settings()["model_directory"]).expanduser()


def _iter_mounts() -> list[tuple[str, str, str]]:
    """Return list of (device, mount_point, fstype)."""
    mounts_file = Path("/proc/mounts")
    if mounts_file.is_file():
        rows: list[tuple[str, str, str]] = []
        try:
            for line in mounts_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.split()
                if len(parts) < 3:
                    continue
                device = _unescape_mount_path(parts[0])
                mount_point = _unescape_mount_path(parts[1])
                fstype = parts[2].lower()
                if fstype not in LOCAL_FS_TYPES and fstype not in NETWORK_FS_TYPES:
                    continue
                if any(
                    mount_point == prefix or mount_point.startswith(prefix + "/")
                    for prefix in SKIP_MOUNT_PREFIXES
                ):
                    continue
                rows.append((device, mount_point, fstype))
        except OSError:
            pass
        if rows:
            return rows
    # Non-Linux fallback (macOS development host)
    return [("local", "/", "apfs")]


def _disk_kind(device: str, mount_point: str, fstype: str) -> str:
    if fstype in NETWORK_FS_TYPES:
        return "network"
    if mount_point == "/":
        return "system"
    if "nvme" in device.lower() or "nvme" in mount_point.lower():
        return "nvme"
    return "local"


def list_storage_disks() -> dict:
    """Discover mounted disks and report current unified/split model & cache storage."""
    state_dir = state_root().resolve()
    state_dev = _path_device_id(state_dir)
    model_dir = effective_model_dir()
    pack_dir = effective_pack_cache_dir()
    model_dev = _path_device_id(model_dir)
    pack_dev = _path_device_id(pack_dir)

    by_dev: dict[int, dict] = {}
    for device, mount_point, fstype in _iter_mounts():
        mp = Path(mount_point)
        try:
            st = mp.stat()
            vfs = os.statvfs(mp)
        except OSError:
            continue
        total = int(vfs.f_blocks * vfs.f_frsize)
        free = int(vfs.f_bavail * vfs.f_frsize)
        if total < MIN_DISK_BYTES:
            continue
        dev_id = st.st_dev
        existing = by_dev.get(dev_id)
        if existing is not None:
            # Prefer `/` or shorter mount path when a filesystem is bind-mounted multiple times.
            if existing["mount_point"] == "/" or len(mount_point) >= len(existing["mount_point"]):
                continue
        is_state_disk = state_dev is not None and dev_id == state_dev
        is_network = fstype in NETWORK_FS_TYPES
        writable = _is_mount_writable(mp, is_state_disk)
        rec_root = str(state_dir) if is_state_disk else str((mp / "onecat-studio").resolve())
        used = max(0, total - free)
        by_dev[dev_id] = {
            "id": f"dev-{dev_id}",
            "device": device,
            "mount_point": mount_point,
            "fstype": fstype,
            "kind": _disk_kind(device, mount_point, fstype),
            "is_system": mount_point == "/" or is_state_disk,
            "is_network": is_network,
            "writable": writable,
            "total_bytes": total,
            "used_bytes": used,
            "free_bytes": free,
            "used_percent": round((used / total) * 100, 1) if total > 0 else 0.0,
            "recommended_root": rec_root,
            "recommended_models_dir": str(Path(rec_root) / "models"),
            "recommended_pack_cache_dir": str(Path(rec_root) / "cache" / "packs"),
            "selected_models": model_dev is not None and dev_id == model_dev,
            "selected_cache": pack_dev is not None and dev_id == pack_dev,
            "recommended": False,
        }

    disks = sorted(
        by_dev.values(),
        key=lambda d: (
            not d["writable"],
            d["is_network"],
            -d["free_bytes"],
            d["mount_point"],
        ),
    )
    # Mark the largest writable local disk as recommended when multiple disks exist.
    local_writable = [d for d in disks if d["writable"] and not d["is_network"]]
    if local_writable:
        local_writable[0]["recommended"] = True

    try:
        model_res = model_dir.resolve()
        pack_res = pack_dir.resolve()
    except OSError:
        model_res, pack_res = model_dir, pack_dir
    unified = (
        model_dev is not None
        and pack_dev is not None
        and model_dev == pack_dev
        and model_res.parent == pack_res.parent.parent
    )
    return {
        "model_directory": str(model_res),
        "pack_cache_directory": str(pack_res),
        "default_model_directory": str(state_dir / "models"),
        "default_pack_cache_directory": str(state_dir / "cache" / "packs"),
        "unified": unified,
        "storage_root": str(model_res.parent) if unified else None,
        "disks": disks,
    }


def select_storage(
    *,
    storage_root: str | None = None,
    model_directory: str | None = None,
    pack_cache_directory: str | None = None,
) -> dict:
    """Update unified storage root (models + cache on one disk) or explicit directories."""
    state_dir = state_root().resolve()
    before = db.settings()
    updates: dict[str, str] = {}

    if storage_root is not None:
        raw_root = str(storage_root).strip()
        if not raw_root or "\x00" in raw_root:
            raise ValueError("请输入有效的存储根目录 / Enter a valid storage root directory")
        root = Path(raw_root).expanduser().resolve()
        if not root.is_absolute():
            raise ValueError("存储路径必须为绝对路径 / Storage path must be absolute")
        models_target = root / "models"
        packs_target = root / "cache" / "packs"
        _probe_writable(models_target)
        _probe_writable(packs_target)
        updates["model_directory"] = str(models_target)
        updates["pack_cache_directory"] = "" if root == state_dir else str(packs_target)
    else:
        if model_directory is not None:
            raw_m = str(model_directory).strip()
            if not raw_m or "\x00" in raw_m:
                raise ValueError("请输入有效的模型目录 / Enter a valid model directory")
            m_target = Path(raw_m).expanduser().resolve()
            _probe_writable(m_target)
            updates["model_directory"] = str(m_target)
        if pack_cache_directory is not None:
            raw_p = str(pack_cache_directory).strip()
            if "\x00" in raw_p:
                raise ValueError("缓存目录路径无效 / Invalid cache directory")
            if raw_p:
                p_target = Path(raw_p).expanduser().resolve()
                _probe_writable(p_target)
                updates["pack_cache_directory"] = (
                    "" if p_target == (state_dir / "cache" / "packs") else str(p_target)
                )
            else:
                _probe_writable(state_dir / "cache" / "packs")
                updates["pack_cache_directory"] = ""

    if updates:
        db.put("settings", "main", {**before, **updates})
    return list_storage_disks()
