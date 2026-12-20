#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Generate and sign a domestic runtime catalog (onecat-runtimes-v1) for 1Cat-vLLM wheels."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import sys
import time
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "studio" / "backend"))

from onecat import runtime_releases, update_protocol  # noqa: E402


def build_entry(
    *,
    version: str,
    wheel_path: Path,
    mirror_base_url: str,
    mirror_fallback_urls: list[str] | None = None,
    cuda: str = "12.8",
    torch_version: str = "2.10.0",
    prerelease: bool = False,
) -> dict:
    name = wheel_path.name
    native_info = runtime_releases.native_v2_archive_info(name)
    info = native_info or runtime_releases.wheel_info(name)
    if not info:
        raise ValueError("Invalid wheel or 1CatRT archive filename: " + name)
    is_native_v2 = bool(native_info)
    with wheel_path.open("rb") as stream:
        sha = hashlib.file_digest(stream, "sha256").hexdigest()
    size = wheel_path.stat().st_size
    clean_version = version.removeprefix("v")
    tag_version = clean_version.split("+", 1)[0]
    safe_id_version = re.sub(r"[^a-zA-Z0-9._-]+", "-", clean_version).strip("-") or tag_version
    tag = "v" + tag_version
    repo = "1CatAI/1CatRT" if is_native_v2 else "1CatAI/1Cat-vLLM"
    official_url = f"https://github.com/{repo}/releases/download/{tag}/{name}"
    mirror_url = mirror_base_url.rstrip("/") + "/" + name
    extra_mirrors = [
        base.rstrip("/") + "/" + name
        for base in (mirror_fallback_urls or [])
        if base.strip() and base.rstrip("/") + "/" + name != mirror_url
    ]
    identity = hashlib.sha256(f"{name}:{sha}".encode()).hexdigest()[:12]
    asset_entry = {
        **info,
        "name": name,
        "url": official_url,
        "mirror_url": mirror_url,
        "sha256": sha,
        "bytes": size,
    }
    if extra_mirrors:
        asset_entry["mirror_urls"] = extra_mirrors
    variant = info.get("variant") if is_native_v2 else None
    title = (
        f"1CatRT {clean_version}" + (" (Thin)" if variant == "thin" else "")
        if is_native_v2
        else f"1Cat-vLLM {clean_version}"
    )
    entry = {
        "id": f"mirror-{safe_id_version}-{identity}",
        "version": clean_version,
        "tag": tag,
        "title": title,
        "evidence": f"https://github.com/{repo}/releases/tag/{tag}",
        "published_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "prerelease": prerelease,
        "python": None if is_native_v2 else info["python"],
        "platform": info["platforms"][0],
        "platforms": info["platforms"],
        "cuda": info.get("cuda") or cuda if is_native_v2 else cuda,
        "torch": None if is_native_v2 else torch_version,
        "compute_capabilities": [[7, 0]],
        "assets": [asset_entry],
        "url": official_url,
        "sha256": sha,
        "bytes": size,
        "problems": [],
        "source": "mirror",
    }
    if is_native_v2:
        entry["runtime_kind"] = "native_v2"
        entry["variant"] = variant or "bundle"
        entry["min_glibc"] = "2.34"
    return entry


def sign_catalog(items: list[dict], *, signing_key: Path, key_id: str) -> dict:
    key = load_pem_private_key(signing_key.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("Signing key must be an Ed25519 private key")
    payload = {
        "format": runtime_releases.MIRROR_CATALOG_FORMAT,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "key_id": key_id,
        "items": items,
    }
    signature = key.sign(update_protocol.canonical(payload))
    payload["signature"] = base64.b64encode(signature).decode("ascii")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Publish signed domestic 1Cat-vLLM runtime index.json")
    parser.add_argument("--version", required=True, help="Release version, e.g. 1.5.5")
    parser.add_argument("--wheel", "--archive", dest="wheel", type=Path, required=True, help="Local path to 1cat_vllm wheel or 1catrt .tar.gz archive")
    parser.add_argument("--mirror-base-url", required=True, help="Primary domestic mirror URL prefix for wheels")
    parser.add_argument(
        "--mirror-fallback-url",
        action="append",
        default=[],
        help="Optional fallback mirror URL prefix for wheels (repeatable)",
    )
    parser.add_argument("--cuda", default="12.8")
    parser.add_argument("--torch", default="2.10.0")
    parser.add_argument("--prerelease", action="store_true")
    parser.add_argument("--signing-key", type=Path, required=True, help="Ed25519 private key PEM")
    parser.add_argument("--key-id", required=True)
    parser.add_argument("--existing", type=Path, help="Optional existing index.json to append/replace into")
    parser.add_argument("--out", type=Path, required=True, help="Output index.json path")
    args = parser.parse_args()

    entry = build_entry(
        version=args.version,
        wheel_path=args.wheel.expanduser().resolve(),
        mirror_base_url=args.mirror_base_url,
        mirror_fallback_urls=args.mirror_fallback_url,
        cuda=args.cuda,
        torch_version=args.torch,
        prerelease=args.prerelease,
    )
    items = []
    if args.existing and args.existing.is_file():
        old = json.loads(args.existing.read_text())
        items = [
            row
            for row in old.get("items", [])
            if not (
                row.get("version") == entry["version"]
                and row.get("variant") == entry.get("variant")
            )
        ]
    items.insert(0, entry)
    signed = sign_catalog(items, signing_key=args.signing_key, key_id=args.key_id)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(signed, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"out": str(args.out), "count": len(items), "latest": entry["version"]}))


if __name__ == "__main__":
    main()
