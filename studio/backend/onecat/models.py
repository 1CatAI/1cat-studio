# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
from __future__ import annotations

import fnmatch
import getpass
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from pathlib import Path

from modelscope_hub import HubApi, HubConfig, ProgressCallback

from . import db, native_rt
from .config import state_root
from .jobs import Job

logger = logging.getLogger(__name__)


def hub() -> HubApi:
    settings = db.settings()
    model_dir = Path(settings["model_directory"]).expanduser()
    default_model_dir = state_root() / "models"
    cache_dir = state_root() / "cache" / "modelscope"
    try:
        if model_dir.resolve() != default_model_dir.resolve():
            candidate = model_dir.resolve().parent / "cache" / "modelscope"
            candidate.mkdir(parents=True, exist_ok=True)
            cache_dir = candidate
    except OSError:
        pass
    return HubApi(
        HubConfig(
            endpoint=settings["modelscope_endpoint"],
            token=db.get("secrets", "modelscope", {}).get("token"),
            cache_dir=cache_dir,
            config_dir=state_root() / "modelscope-config",
        )
    )


def search(query: str, runtime_id=None, all_verified=False) -> list[dict]:
    from .catalog import search as verified_search

    return verified_search(query, runtime_id, all_verified)


def muse_pack_metadata(folder: Path) -> dict:
    """Read only 1CatRT's local Muse pack, never infer a drafter from its folder name."""
    manifest = folder / "pack_meta.json"
    try:
        if not (folder / "rank0.1cw").is_file() or manifest.stat().st_size > 65536:
            return {}
        pack = json.loads(manifest.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(pack, dict) or pack.get("model_family") != "muse_glimmer":
        return {}
    return pack


def _detect_quantization(folder: Path, config: dict) -> str:
    text_cfg = config.get("text_config") if isinstance(config.get("text_config"), dict) else {}
    quant = config.get("quantization_config") or text_cfg.get("quantization_config") or {}
    if isinstance(quant, dict) and quant:
        algo = str(quant.get("quant_algo") or "").strip().lower()
        method = str(quant.get("quant_method") or "").strip().lower()
        if algo in {"nvfp4", "mxfp4", "fp8", "fp8_pb_wo", "int8_wo", "w4a16", "w8a16"}:
            return "fp8" if algo.startswith("fp8") else algo
        if method in {"modelopt", "compressed-tensors"}:
            # Inspect config_groups, hf_quant_config.json, or folder name for precise format.
            hf_qc_path = folder / "hf_quant_config.json"
            if hf_qc_path.is_file():
                try:
                    hf_qc = json.loads(hf_qc_path.read_text())
                    q_algo = str((hf_qc.get("quantization") or {}).get("quant_algo") or "").lower()
                    if "nvfp4" in q_algo:
                        return "nvfp4"
                    if "mxfp4" in q_algo:
                        return "mxfp4"
                    if "fp8" in q_algo:
                        return "fp8"
                except (OSError, ValueError):
                    pass
            groups = quant.get("config_groups")
            if isinstance(groups, dict):
                for group in groups.values():
                    if not isinstance(group, dict):
                        continue
                    weights = group.get("weights")
                    if not isinstance(weights, dict):
                        continue
                    num_bits = weights.get("num_bits")
                    w_type = str(weights.get("type") or "").strip().lower()
                    scale_dtype = str(weights.get("scale_dtype") or "").strip().lower()
                    if num_bits == 4 and w_type == "float" and "float8_e4m3" in scale_dtype:
                        return "nvfp4"
            raw_groups = json.dumps(groups or {}).lower()
            name_low = folder.name.lower()
            if "nvfp4" in raw_groups or "nvfp4" in name_low:
                return "nvfp4"
            if "mxfp4" in raw_groups or "mxfp4" in name_low:
                return "mxfp4"
            if "fp8" in raw_groups or "fp8" in name_low:
                return "fp8"
            if "w4a16" in name_low or "int4" in name_low or "4bit" in name_low:
                return "w4a16"
            if "w8a16" in name_low or "int8" in name_low or "8bit" in name_low:
                return "w8a16"
        if method and method not in {"unknown", "none"}:
            return method
    raw_dtype = (
        config.get("torch_dtype")
        or config.get("dtype")
        or text_cfg.get("torch_dtype")
        or text_cfg.get("dtype")
    )
    if isinstance(raw_dtype, str) and raw_dtype.strip():
        return raw_dtype.strip().lower()
    return "unknown"


def inspect_model(path: str, source: str = "local", repo_id: str | None = None) -> dict:
    folder = Path(path).expanduser().resolve()
    if folder.is_file() and folder.suffix.lower() == ".gguf":
        existing = next((m for m in db.all_records("models") if m["path"] == str(folder)), None)
        info = {
            "verified": bool(existing and existing.get("verified")),
            "catalog_id": existing.get("catalog_id") if existing else None,
            "default_profile_id": existing.get("default_profile_id") if existing else None,
            "id": existing["id"] if existing else db.uid(),
            "name": folder.stem,
            "path": str(folder),
            "source": source,
            "repo_id": repo_id,
            "model_type": "gguf",
            "architectures": ["GGUF"],
            "role": "target",
            "quantization": "gguf",
            "max_context": None,
            "bytes": folder.stat().st_size,
            "state": "downloaded",
            "added_at": time.time(),
        }
        db.put("models", info["id"], info)
        return info
    manifest_file = folder / "manifest.json"
    try:
        config_file = native_rt.config_path(folder)
        has_config = config_file.is_file()
        has_manifest = manifest_file.is_file()
    except PermissionError:
        has_config = False
        has_manifest = False
        user = getpass.getuser()
        raise ValueError(
            f"权限不足：当前服务用户 {user} 无法访问该目录，请检查上级目录权限（如 chmod o+x）"
            f"或将模型放入 {state_root() / 'models'} / "
            f"Permission denied for service user '{user}'; grant execute/read access or move weights into {state_root() / 'models'}"
        )
    if not has_config and not has_manifest:
        # On Ubuntu 24.04, /home/<user> defaults to 0750; surface permission issues clearly.
        parent = folder
        while parent != parent.parent:
            if parent.exists() and not os.access(parent, os.R_OK | os.X_OK):
                user = getpass.getuser()
                raise ValueError(
                    f"权限不足：服务用户 {user} 无法读取 {parent}（Ubuntu 默认家目录为 0750），"
                    f"请执行 chmod o+x {parent} 或将模型放入 {state_root() / 'models'} / "
                    f"Permission denied: service user '{user}' cannot read {parent}"
                )
            parent = parent.parent
        raise ValueError(
            "未找到 config.json 或 Mistral 5 params.json + tekken.json，请选择完整的模型目录 / "
            "Select a model directory containing config.json or Mistral 5 params.json + tekken.json"
        )
    config = (
        native_rt.read_config(config_file)
        if has_config
        else json.loads(manifest_file.read_text())
    )
    weights = (
        list(folder.glob("*.safetensors"))
        or list(folder.glob("*.bin"))
        or list(folder.glob("*.1cw"))
        or list(folder.glob("*.gguf"))
    )
    if not weights:
        raise ValueError(
            "目录中未找到 .safetensors、.bin、.1cw 或 .gguf 权重文件 / "
            "No safetensors, PyTorch, .1cw, or .gguf model weights found"
        )
    existing = next((m for m in db.all_records("models") if m["path"] == str(folder)), None)
    info = {
        "verified": bool(existing and existing.get("verified")),
        "catalog_id": existing.get("catalog_id") if existing else None,
        "default_profile_id": existing.get("default_profile_id") if existing else None,
        "id": existing["id"] if existing else db.uid(),
        "name": folder.name,
        "path": str(folder),
        "source": source,
        "repo_id": repo_id,
        "model_type": config.get("model_type"),
        "architectures": config.get("architectures", []),
        "role": (
            "draft"
            if (
                "DFlash2DraftModel" in (config.get("architectures") or [])
                or isinstance(config.get("dflash_config"), dict)
            )
            else "target"
        ),
        "quantization": _detect_quantization(folder, config),
        "max_context": config.get("max_position_embeddings")
        or config.get("text_config", {}).get("max_position_embeddings"),
        "bytes": sum(p.stat().st_size for p in folder.rglob("*") if p.is_file()),
        "state": "downloaded",
        "added_at": time.time(),
    }
    pack = muse_pack_metadata(folder)
    rank_files = list(folder.glob("rank*.1cw"))
    if pack:
        source_name = Path(str(pack.get("source_model") or "")).name
        if source_name:
            tp_suffix = f" (.1cw TP{len(rank_files)})" if rank_files else " (.1cw)"
            info["name"] = f"{source_name}{tp_suffix}"
        if pack.get("is_nvfp4") is True:
            info["quantization"] = "nvfp4"
        elif pack.get("is_nvfp4") is False and info["quantization"] == "unknown":
            info["quantization"] = "bfloat16"
    elif rank_files and ".1cw" not in info["name"].lower():
        info["name"] = f"{info['name']} (.1cw TP{len(rank_files)})"
    db.put("models", info["id"], info)
    return info


def retained_bytes(folder: Path, manifest: list[dict]) -> int:
    """Count unique file bytes, including resumable parts, not callback replays."""
    total = 0
    for item in manifest:
        path = folder / item["path"]
        spans = []
        candidates = [(path, 0, item["bytes"])] + [
            (path.with_suffix(path.suffix + suffix), 0, item["bytes"])
            for suffix in (".incomplete", ".parallel_tmp")
        ]
        for part in path.parent.glob(path.name + "_*"):
            match = re.fullmatch(re.escape(path.name) + r"_(\d+)_(\d+)", part.name)
            if match:
                start, end = map(int, match.groups())
                candidates.append((part, start, min(end + 1, item["bytes"])))
        for candidate, start, end in candidates:
            try:
                length = candidate.stat().st_size
            except FileNotFoundError:
                continue
            if length and 0 <= start < end:
                spans.append((start, min(start + length, end)))
        covered = 0
        for start, end in sorted(spans):
            total += max(0, end - max(start, covered))
            covered = max(covered, end)
    return total


def verify_snapshot(job: Job, folder: Path, manifest: list[dict]) -> None:
    """Hash pinned files once, reporting bytes consumed even within a single shard."""
    total = sum(item["bytes"] for item in manifest)
    read = 0
    last_report = time.monotonic()

    def report(files_done: int, current_file: str | None):
        job.update(
            "checking_model", 98 + min(1, read / max(1, total)),
            verification={
                "bytes_read": read, "total_bytes": total,
                "files_done": files_done, "total_files": len(manifest),
                "current_file": current_file,
            },
            downloaded_bytes=total, bytes_per_second=0,
        )

    report(0, manifest[0]["path"] if manifest else None)
    for index, item in enumerate(manifest):
        job.check_cancelled()
        path = (folder / item["path"]).resolve()
        if not path.is_relative_to(folder.resolve()) or not path.is_file():
            raise ValueError("Invalid or missing file in ModelScope snapshot")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            if path.stat().st_size != item["bytes"]:
                raise ValueError(f"ModelScope file size or checksum failed: {item['path']}")
            while chunk := stream.read(4 * 1024 * 1024):
                digest.update(chunk)
                read += len(chunk)
                now = time.monotonic()
                if now - last_report >= 0.5:
                    report(index, item["path"])
                    last_report = now
        if digest.hexdigest() != item["sha256"]:
            raise ValueError(f"ModelScope revision changed or file checksum failed: {item['path']}")
    report(len(manifest), None)


DOWNLOAD_SAFETY_HEADROOM_BYTES = 4 * 1024**3
DOWNLOAD_ABORT_FLOOR_BYTES = 1 * 1024**3


def check_download_disk_space(model_root: Path, remaining_bytes: int) -> None:
    """Require remaining_bytes + safety reserve so a download never drains the disk to 0 bytes."""
    model_root.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(model_root).free
    need = max(0, int(remaining_bytes)) + DOWNLOAD_SAFETY_HEADROOM_BYTES
    if free < need:
        free_gb = free / (1024**3)
        need_gb = need / (1024**3)
        reserve_gb = DOWNLOAD_SAFETY_HEADROOM_BYTES / (1024**3)
        raise ValueError(
            f"磁盘可用空间不足：当前仅剩 {free_gb:.1f} GB，下载该模型并保留 {reserve_gb:.0f} GB 系统安全余量至少需要 {need_gb:.1f} GB。"
            "请先删除不需要的模型、清理磁盘，或在「设置 → 数据维护」更换更大容量的模型目录 / "
            f"Insufficient disk space: {free_gb:.1f} GB free, need at least {need_gb:.1f} GB "
            f"(including {reserve_gb:.0f} GB safety headroom)."
        )


def _incomplete_download_dirs(catalog_id: str) -> list[Path]:
    """Return unmanaged/incomplete download folders inside model_directory for catalog_id."""
    if not catalog_id or "/" not in catalog_id:
        return []
    try:
        managed = Path(db.settings()["model_directory"]).expanduser().resolve()
    except OSError:
        return []
    if not managed.is_dir():
        return []
    registered = set()
    for rec in db.all_records("models"):
        raw = rec.get("path")
        if raw:
            try:
                registered.add(Path(raw).expanduser().resolve())
            except OSError:
                pass
    prefix = catalog_id.replace("/", "--") + "--"
    matches: list[Path] = []
    for child in managed.iterdir():
        if not child.is_dir() or not child.name.startswith(prefix):
            continue
        try:
            resolved = child.resolve()
        except OSError:
            continue
        if resolved == managed or not resolved.is_relative_to(managed):
            continue
        if resolved in registered:
            continue
        matches.append(resolved)
    return sorted(matches)


def _dir_size(folder: Path) -> int:
    total = 0
    for item in folder.rglob("*"):
        if item.is_file() and not item.is_symlink():
            try:
                total += item.stat().st_size
            except OSError:
                pass
    return total


def incomplete_download_bytes(catalog_id: str) -> int:
    total = 0
    for folder in _incomplete_download_dirs(catalog_id):
        try:
            total += _dir_size(folder)
        except OSError:
            pass
    return total


def incomplete_download_bytes_map(catalog_ids: list[str], *, local_models: list[dict] | None = None) -> dict[str, int]:
    """Compute partial download bytes for many catalog IDs in one directory pass."""
    prefixes = {cid: cid.replace("/", "--") + "--" for cid in catalog_ids if cid and "/" in cid}
    if not prefixes:
        return {}
    try:
        managed = Path(db.settings()["model_directory"]).expanduser().resolve()
    except OSError:
        return {}
    if not managed.is_dir():
        return {}
    registered = set()
    for rec in (local_models if local_models is not None else db.all_records("models")):
        raw = rec.get("path")
        if raw:
            try:
                registered.add(Path(raw).expanduser().resolve())
            except OSError:
                pass
    totals: dict[str, int] = {}
    for child in managed.iterdir():
        if not child.is_dir():
            continue
        matched_cid = next((cid for cid, pref in prefixes.items() if child.name.startswith(pref)), None)
        if not matched_cid:
            continue
        try:
            resolved = child.resolve()
        except OSError:
            continue
        if resolved == managed or not resolved.is_relative_to(managed) or resolved in registered:
            continue
        try:
            totals[matched_cid] = totals.get(matched_cid, 0) + _dir_size(resolved)
        except OSError:
            pass
    return totals


def remove_incomplete_download(catalog_id: str) -> dict:
    from .jobs import TERMINAL

    for job in db.all_records("jobs"):
        if (
            job.get("kind") == "download_model"
            and job.get("state") not in TERMINAL
            and job.get("payload", {}).get("repo_id") == catalog_id
        ):
            raise ValueError(
                "该模型正在下载中，请先取消下载后再清理残留文件 / "
                "Cancel the active download before cleaning up partial files"
            )
    freed = 0
    removed = 0
    for folder in _incomplete_download_dirs(catalog_id):
        if folder.exists():
            freed += _dir_size(folder)
            shutil.rmtree(folder)
            removed += 1
    return {"ok": True, "removed_dirs": removed, "freed_bytes": freed}


_NON_RUNTIME_EXACT = {
    "readme",
    "readme.md",
    "readme.txt",
    "license",
    "license.md",
    "license.txt",
    "notice",
    "notice.txt",
    "notice.md",
    "modelcard.md",
}
_NON_RUNTIME_SUFFIXES = (
    ".md",
    ".markdown",
    ".rst",
    ".yaml",
    ".yml",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".svg",
    ".pdf",
)


def _is_non_runtime_artifact(rel_path: str) -> bool:
    """Ignore docs, dotfiles, images, and eval reports when matching pinned manifests."""
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p]
    if not parts:
        return True
    if any(part.startswith(".") for part in parts):
        return True
    name = parts[-1].lower()
    if name in _NON_RUNTIME_EXACT or name.startswith(("readme.", "license.", "notice.")):
        return True
    return name.endswith(_NON_RUNTIME_SUFFIXES)


def _runtime_manifest(entries: list[dict]) -> list[dict]:
    return sorted(
        (f for f in entries if not _is_non_runtime_artifact(str(f.get("path") or ""))),
        key=lambda f: f["path"],
    )


def download(job: Job):
    repo_id = job.payload["repo_id"]
    revision = job.payload.get("revision") or "master"
    from .catalog import require_download

    approved = require_download(repo_id, revision, job.payload.get("runtime_id"))
    api = hub()
    job.update("resolving_model", 0)
    files = api.list_repo_files(repo_id, "model", revision=revision)
    ignored = ["*.gguf", "*.onnx", "*.h5", "*.msgpack", "*.ot"]
    files = [
        f for f in files if not f.is_dir and not any(fnmatch.fnmatch(f.path, p) for p in ignored)
    ]
    if not files or any(not f.sha256 or len(f.sha256) != 64 for f in files):
        raise ValueError("ModelScope did not return a complete SHA256 file manifest")
    manifest = [
        {"path": f.path, "bytes": f.size, "sha256": f.sha256}
        for f in sorted(files, key=lambda f: f.path)
    ]
    pinned = sorted(approved["files"], key=lambda f: f["path"])
    manifest_updated = _runtime_manifest(manifest) != _runtime_manifest(pinned)
    if manifest_updated:
        logger.info(
            "ModelScope snapshot for %s@%s updated since catalog audit; proceeding with live SHA256 manifest (%d files)",
            repo_id,
            revision,
            len(manifest),
        )
    if not any(f["path"].endswith((".safetensors", ".bin")) for f in manifest):
        raise ValueError("ModelScope repository has no runnable weights")
    names = {f["path"] for f in manifest}
    if approved.get("architecture") == "Mistral5ForConditionalGeneration":
        if not {"params.json", "tekken.json", "consolidated.safetensors.index.json"} <= names:
            raise ValueError("Incomplete Mistral 5 checkpoint: missing params.json, tekken.json or weight index")
    elif "config.json" not in names:
        raise ValueError("ModelScope repository is missing config.json")
    identity = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    model_root = Path(db.settings()["model_directory"]).expanduser().resolve()
    model_root.mkdir(parents=True, exist_ok=True)
    folder = model_root / (repo_id.replace("/", "--") + "--" + identity[:12])
    expected = sum(f.size for f in files)
    present = retained_bytes(folder, manifest)
    check_download_disk_space(model_root, max(0, expected - present))
    job.update(
        "downloading",
        0,
        expected_bytes=expected,
        downloaded_bytes=min(present, expected),
        destination=str(folder),
        revision=revision,
        manifest_sha256=identity,
        provider="modelscope",
    )
    latest = [time.monotonic(), present]
    lock = threading.Lock()

    class Progress(ProgressCallback):
        def update(self, size):
            job.check_cancelled()
            with lock:
                now = time.monotonic()
                if now - latest[0] >= 0.5:
                    if shutil.disk_usage(model_root).free < DOWNLOAD_ABORT_FLOOR_BYTES:
                        raise ValueError(
                            "磁盘剩余空间已低于 1 GB，已自动中止下载以保护系统和数据库。"
                            "请点击「清理残留」或释放空间后重试 / "
                            "Free disk space dropped below 1 GB; download aborted to protect the system and database."
                        )
                    # The SDK replays existing offsets on resume and retries.
                    # Disk extents distinguish retained bytes from new transfer.
                    done = retained_bytes(folder, manifest)
                    rate = max(0, done - latest[1]) / max(0.01, now - latest[0])
                    job.update(
                        "downloading",
                        min(97, done / max(1, expected) * 100),
                        downloaded_bytes=done,
                        expected_bytes=expected,
                        bytes_per_second=rate,
                    )
                    latest[0] = now
                    latest[1] = done

        def end(self):
            job.check_cancelled()

    api.download_repo(
        repo_id,
        "model",
        revision=revision,
        local_dir=folder,
        ignore_patterns=ignored,
        max_workers=2,
        progress_callbacks=[Progress],
    )
    # Verify the original pinned manifest before rechecking the remote revision.
    verify_snapshot(job, folder, manifest)
    fresh = api.list_repo_files(repo_id, "model", revision=revision)
    fresh_manifest = [
        {"path": f.path, "bytes": f.size, "sha256": f.sha256}
        for f in sorted(fresh, key=lambda f: f.path)
        if not f.is_dir and not any(fnmatch.fnmatch(f.path, p) for p in ignored)
    ]
    if _runtime_manifest(fresh_manifest) != _runtime_manifest(manifest):
        raise ValueError(
            "ModelScope revision changed during download; retry to obtain a consistent snapshot"
        )
    (folder / "onecat-model-manifest.json").write_text(
        json.dumps(
            {
                "provider": "modelscope",
                "repo_id": repo_id,
                "revision": revision,
                "manifest_sha256": identity,
                "manifest_updated": manifest_updated,
                "files": manifest,
            },
            indent=2,
        )
    )
    record = inspect_model(str(folder), "modelscope", repo_id)
    record.update(
        {
            "catalog_id": approved["id"],
            "name": approved.get("name", record["name"]),
            "role": approved.get("role", record.get("role", "target")),
            "verified": True,
            "manifest": manifest,
            "revision": revision,
        }
    )
    record["file_identity"] = {
        f["path"]: [(folder / f["path"]).stat().st_size, (folder / f["path"]).stat().st_mtime_ns]
        for f in manifest
    }
    db.put("models", record["id"], record)
    db.patch("models", record["id"], {"revision": revision, "manifest_sha256": identity})
    result = {"model_id": record["id"], "path": str(folder), "provider": "modelscope"}
    if approved.get("role") == "target":
        from .catalog import create_default_profile

        try:
            result["profile_id"] = create_default_profile(record["id"])["id"]
        except ValueError as error:
            # The weights are complete even if the runtime/hardware is not ready.
            result["profile_pending_reason"] = str(error)
    return result


_MANAGED_DOWNLOAD_SOURCES = {"modelscope", "huggingface", "download"}


def can_delete_files(record: dict) -> bool:
    """True when the model folder was downloaded by Studio inside a managed model directory."""
    if not record or record.get("source") not in _MANAGED_DOWNLOAD_SOURCES:
        return False
    raw_path = record.get("path")
    if not raw_path:
        return False
    try:
        folder = Path(raw_path).expanduser().resolve()
        managed_dirs = [
            Path(db.settings()["model_directory"]).expanduser().resolve(),
            (state_root() / "models").resolve(),
        ]
    except OSError:
        return False
    for managed in managed_dirs:
        if folder != managed and folder.is_relative_to(managed):
            return True
    # Also allow deleting previously Studio-downloaded models on a former storage disk
    # when verified by Studio's own manifest file inside the folder.
    return folder.is_dir() and (folder / "onecat-model-manifest.json").is_file()


def remove(id: str, remove_files: bool = False) -> dict:
    record = db.get("models", id)
    if not record:
        raise ValueError("模型不存在 / Model not found")
    from .engine import private_state, running_instances

    try:
        record_path = Path(record["path"]).expanduser().resolve()
    except OSError:
        record_path = Path(record["path"])

    active_states = list(running_instances())
    primary = private_state()
    if primary.get("state") not in {None, "stopped"}:
        active_states.append(primary)
    active_profile_ids: set[str] = set()
    for inst in active_states:
        if inst.get("profile_id"):
            active_profile_ids.add(str(inst["profile_id"]))
        active_raw = (inst.get("profile") or {}).get("model_path")
        if not active_raw:
            continue
        try:
            active_matches = Path(active_raw).expanduser().resolve() == record_path
        except OSError:
            active_matches = active_raw == record["path"]
        if inst.get("state") not in {None, "stopped"} and active_matches:
            raise ValueError("请先停止正在运行的模型后再删除 / Stop this model before removing it")

    freed_bytes = 0
    removed_files = False
    if remove_files:
        if not can_delete_files(record):
            raise ValueError(
                "本地手动导入的模型文件归您所有，仅支持移除模型库条目 / "
                "Imported model files are user-owned; only remove their library entry"
            )
        if record_path.exists():
            freed_bytes = int(record.get("bytes") or 0) or _dir_size(record_path)
            shutil.rmtree(record_path)
            removed_files = True

    db.delete("models", id)

    # Clean up orphaned launch profiles referencing this deleted model path
    # when no other model record points to the same directory.
    still_referenced = False
    for other in db.all_records("models"):
        try:
            if Path(other["path"]).expanduser().resolve() == record_path:
                still_referenced = True
                break
        except OSError:
            if other.get("path") == record["path"]:
                still_referenced = True
                break
    removed_packs = 0
    if not still_referenced:
        if remove_files:
            from .engine import clear_pack_cache_for_model

            pack_res = clear_pack_cache_for_model(record_path)
            removed_packs = int(pack_res.get("removed") or 0)
            freed_bytes += int(pack_res.get("freed_bytes") or 0)
        for profile in db.all_records("profiles"):
            if profile.get("id") in active_profile_ids:
                continue
            p_raw = profile.get("model_path")
            if not p_raw:
                continue
            try:
                p_matches = Path(p_raw).expanduser().resolve() == record_path
            except OSError:
                p_matches = p_raw == record["path"]
            if p_matches:
                db.delete("profiles", profile["id"])

    return {
        "ok": True,
        "removed_files": removed_files,
        "removed_packs": removed_packs,
        "freed_bytes": freed_bytes,
    }
