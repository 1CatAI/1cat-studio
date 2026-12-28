#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Sign a 1Cat Studio Ubuntu .deb OTA release and stage immutable channel files.

Reads version/sequence/source_commit directly from the .deb archive's embedded
`/opt/onecat-studio/manifest.json`, signs `latest.json` with an Ed25519 key
(e.g. `studio-2026-12`), and verifies the signature against the shipped client
public keys before writing output.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from onecat import update_protocol as protocol


def _read_deb_metadata(deb_path: Path) -> tuple[dict, str, int]:
    """Extract embedded manifest.json, Debian Version, and Installed-Size (bytes) from a .deb."""
    deb_version = subprocess.run(
        ["dpkg-deb", "-f", str(deb_path), "Version"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    installed_kib = int(
        subprocess.run(
            ["dpkg-deb", "-f", str(deb_path), "Installed-Size"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        or "1"
    )
    pkg_name = subprocess.run(
        ["dpkg-deb", "-f", str(deb_path), "Package"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    if pkg_name != "onecat-studio":
        raise ValueError(f"Expected onecat-studio .deb, got {pkg_name!r}")

    proc = subprocess.run(
        ["dpkg-deb", "--fsys-tarfile", str(deb_path)],
        capture_output=True,
        check=True,
    )
    import io

    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:*") as tar:
        member = None
        for candidate in ("./opt/onecat-studio/manifest.json", "opt/onecat-studio/manifest.json"):
            try:
                member = tar.getmember(candidate)
                break
            except KeyError:
                continue
        if member is None:
            raise ValueError(".deb is missing /opt/onecat-studio/manifest.json")
        extracted = tar.extractfile(member)
        assert extracted is not None
        embedded = json.load(extracted)
    if embedded.get("format") != "onecat-studio-linux-v1":
        raise ValueError("Unsupported embedded Studio manifest format")
    return embedded, deb_version, max(1, installed_kib * 1024)


def publish_deb(
    deb: Path,
    out: Path,
    base_url: str,
    signing_key: Path,
    key_id: str,
    *,
    mirrors: list[str] | None = None,
    channel: str = "stable",
    display_name: str = "",
    headline: str = "",
    notes: str = "",
    highlights: list[dict] | None = None,
    compatibility_note: str = "",
    runtime: dict | None = None,
) -> dict:
    embedded, deb_version, unpacked_size = _read_deb_metadata(deb)
    version = str(embedded["version"])
    short_ver = version.split("-", 1)[0]
    filename = deb.name
    with deb.open("rb") as stream:
        sha = hashlib.file_digest(stream, "sha256").hexdigest()

    mirror_urls = [m.rstrip("/") + "/" + filename for m in (mirrors or []) if m.strip()]
    is_wheel_runtime = bool(
        isinstance(runtime, dict)
        and runtime.get("package_format") == "wheel"
        and runtime.get("url")
        and runtime.get("sha256")
    )
    manifest = {
        "format": protocol.FORMAT,
        "package_format": "deb",
        "channel": channel,
        "version": version,
        "deb_version": deb_version,
        "display_name": display_name or f"1Cat Studio {short_ver}",
        "headline": headline,
        "highlights": highlights or [],
        "compatibility_note": compatibility_note,
        "source_commit": embedded["source_commit"],
        "sequence": int(embedded["sequence"]),
        "url": base_url.rstrip("/") + "/" + filename,
        "mirrors": mirror_urls,
        "sha256": sha,
        "size": deb.stat().st_size,
        "unpacked_size": unpacked_size,
        "target": "linux-x86_64",
        # Always keep min_updater=1 so 0.5.x/0.6.x/0.7.0~0.7.10 clients can OTA upgrade cleanly.
        # Wheel runtime payloads go in `runtime_wheel` so v1 updaters never try tarfile.open() on a .whl.
        "min_updater": 1,
        "key_id": key_id,
        "release_date": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "notes": notes,
    }
    if is_wheel_runtime and runtime:
        manifest["runtime"] = {
            "name": runtime.get("name") or f"1Cat-vLLM {runtime['version']}",
            "version": runtime["version"],
            "notes": runtime.get("notes") or "",
        }
        manifest["runtime_wheel"] = runtime
    elif runtime:
        manifest["runtime"] = runtime
    key = serialization.load_pem_private_key(signing_key.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("An Ed25519 private signing key is required")
    manifest["signature"] = base64.b64encode(key.sign(protocol.canonical(manifest))).decode()
    protocol.verify(manifest)

    out.mkdir(parents=True, exist_ok=True)
    target = out / filename
    if target.resolve() != deb.resolve():
        fd, tmp = tempfile.mkstemp(prefix=".deb-stage-", dir=out)
        try:
            with os.fdopen(fd, "wb") as dst, deb.open("rb") as src:
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
            os.chmod(tmp, 0o644)
            os.replace(tmp, target)
        finally:
            Path(tmp).unlink(missing_ok=True)

    ver_json = out / f"{version}.json"
    protocol.atomic_json(ver_json, manifest)
    ver_json.chmod(0o644)
    latest_json = out / "latest.json"
    protocol.atomic_json(latest_json, manifest)
    latest_json.chmod(0o644)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deb", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--base-url", default="http://156.226.174.161:8089/onecat/studio")
    parser.add_argument(
        "--mirror",
        action="append",
        default=[],
        help="Optional fallback mirror base URL (repeatable)",
    )
    parser.add_argument("--signing-key", type=Path, required=True)
    parser.add_argument("--key-id", default="studio-2026-12")
    parser.add_argument("--channel", choices=["stable", "preview"], default="stable")
    parser.add_argument("--display-name", default="")
    parser.add_argument("--headline", default="")
    parser.add_argument("--notes", default="")
    parser.add_argument("--highlights-file", type=Path)
    parser.add_argument("--compatibility-note", default="")
    parser.add_argument("--runtime-version", default="")
    parser.add_argument("--runtime-name", default="")
    parser.add_argument("--runtime-archive", type=Path, help="Full offline .onecat.tar.gz runtime bundle")
    parser.add_argument("--runtime-wheel", type=Path, help="Lightweight 1cat_vllm-*.whl for fast unified OTA")
    parser.add_argument(
        "--runtime-companion-wheel",
        type=Path,
        action="append",
        default=[],
        help="Optional companion wheel (e.g. flash_attn_v100), repeatable",
    )
    parser.add_argument("--runtime-cuda", default="12.8")
    parser.add_argument("--runtime-torch", default="2.10.0")
    parser.add_argument("--runtime-python", default="3.12")
    parser.add_argument("--runtime-base-url", default="http://156.226.174.161:8089/onecat/runtime")
    parser.add_argument("--runtime-mirror", action="append", default=[])
    parser.add_argument("--runtime-out", type=Path, help="Optional directory to stage runtime files for upload")
    parser.add_argument("--runtime-notes", default="")
    args = parser.parse_args()

    highlights = []
    if args.highlights_file:
        highlights = json.loads(args.highlights_file.read_text(encoding="utf-8"))

    if args.runtime_archive and args.runtime_wheel:
        raise SystemExit("Specify either --runtime-archive or --runtime-wheel, not both")

    def _stage_runtime_file(src_path: Path) -> None:
        if not args.runtime_out:
            return
        rt_out_dir = args.runtime_out.resolve()
        rt_out_dir.mkdir(parents=True, exist_ok=True)
        dst = rt_out_dir / src_path.name
        if dst.resolve() != src_path.resolve():
            shutil.copy2(src_path, dst)
            os.chmod(dst, 0o644)

    runtime_payload = None
    if args.runtime_version:
        runtime_payload = {
            "name": args.runtime_name or f"1Cat-vLLM {args.runtime_version}",
            "version": args.runtime_version,
            "notes": args.runtime_notes,
        }
        if args.runtime_wheel:
            whl_path = args.runtime_wheel.resolve()
            with whl_path.open("rb") as rt_stream:
                rt_sha = hashlib.file_digest(rt_stream, "sha256").hexdigest()
            _stage_runtime_file(whl_path)
            companions = []
            for comp in args.runtime_companion_wheel:
                comp_path = comp.resolve()
                with comp_path.open("rb") as c_stream:
                    comp_sha = hashlib.file_digest(c_stream, "sha256").hexdigest()
                _stage_runtime_file(comp_path)
                companions.append(
                    {
                        "name": comp_path.name,
                        "url": args.runtime_base_url.rstrip("/") + "/" + comp_path.name,
                        "mirrors": [m.rstrip("/") + "/" + comp_path.name for m in args.runtime_mirror if m.strip()],
                        "sha256": comp_sha,
                        "size": comp_path.stat().st_size,
                    }
                )
            runtime_payload.update(
                package_format="wheel",
                filename=whl_path.name,
                cuda=args.runtime_cuda,
                torch=args.runtime_torch,
                python=args.runtime_python,
                url=args.runtime_base_url.rstrip("/") + "/" + whl_path.name,
                mirrors=[m.rstrip("/") + "/" + whl_path.name for m in args.runtime_mirror if m.strip()],
                sha256=rt_sha,
                size=whl_path.stat().st_size,
            )
            if companions:
                runtime_payload["companion_assets"] = companions
        elif args.runtime_archive:
            rt_path = args.runtime_archive.resolve()
            with rt_path.open("rb") as rt_stream:
                rt_sha = hashlib.file_digest(rt_stream, "sha256").hexdigest()
            _stage_runtime_file(rt_path)
            runtime_payload.update(
                package_format="runtime-tar.gz",
                url=args.runtime_base_url.rstrip("/") + "/" + rt_path.name,
                mirrors=[m.rstrip("/") + "/" + rt_path.name for m in args.runtime_mirror if m.strip()],
                sha256=rt_sha,
                size=rt_path.stat().st_size,
            )

    result = publish_deb(
        args.deb.resolve(),
        args.out.resolve(),
        args.base_url,
        args.signing_key.expanduser(),
        args.key_id,
        mirrors=args.mirror,
        channel=args.channel,
        display_name=args.display_name,
        headline=args.headline,
        notes=args.notes,
        highlights=highlights,
        compatibility_note=args.compatibility_note,
        runtime=runtime_payload,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
