#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Fetch pinned Node.js 24 LTS + @deepseek-ai/dsh for the Studio offline bundle."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from urllib.request import Request, urlopen

DSH_VERSION = "0.3.0-rc.5"
NODE_VERSION = "v24.23.0"
NODE_SHA256 = "2fc22187ff0f84142061112bb34fa8e1f5161172f0735b8aa98ba45917fa2369"
NODE_URLS = (
    f"https://npmmirror.com/mirrors/node/{NODE_VERSION}/node-{NODE_VERSION}-linux-x64.tar.xz",
    f"https://nodejs.org/dist/{NODE_VERSION}/node-{NODE_VERSION}-linux-x64.tar.xz",
)
TARGET = Path(__file__).resolve().parents[1] / "vendor/deepseek-harness" / DSH_VERSION


def _download_node(dest: Path) -> None:
    last_err: Exception | None = None
    for url in NODE_URLS:
        try:
            req = Request(url, headers={"User-Agent": "1Cat-Studio-Builder/1.0"})
            with urlopen(req, timeout=60) as resp, dest.open("wb") as out:
                while chunk := resp.read(1024 * 1024):
                    out.write(chunk)
            with dest.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if digest != NODE_SHA256:
                raise ValueError(f"Node.js SHA256 mismatch from {url}: {digest}")
            return
        except Exception as exc:
            last_err = exc
            dest.unlink(missing_ok=True)
    raise RuntimeError(f"Failed to download Node.js {NODE_VERSION}: {last_err}")


def _prune_app(app_dir: Path) -> None:
    """Keep runtime JS/JSON/YAML/native-linux-x64 files; drop maps, types, non-linux prebuilds."""
    nm = app_dir / "node_modules"
    if not nm.is_dir():
        return
    for path in list(nm.rglob("*")):
        if not path.exists():
            continue
        name = path.name
        if path.is_file() and (name.endswith(".js.map") or name.endswith(".d.ts.map") or name.endswith(".d.ts")):
            path.unlink(missing_ok=True)
        elif path.is_dir() and name in {"darwin-arm64", "darwin-x64", "win32-x64", "win32-arm64", "linux-arm64"}:
            shutil.rmtree(path, ignore_errors=True)


def main() -> None:
    manifest = TARGET / "onecat-component.json"
    node_bin = TARGET / "node/bin/node"
    dsh_bin = TARGET / "app/node_modules/@deepseek-ai/dsh/lib/bin.js"
    if (
        manifest.is_file()
        and node_bin.is_file()
        and dsh_bin.is_file()
        and json.loads(manifest.read_text()).get("version") == DSH_VERSION
        and json.loads(manifest.read_text()).get("node_sha256") == NODE_SHA256
    ):
        print(TARGET)
        return

    TARGET.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=TARGET.parent, prefix=".dsh-stage-") as temporary:
        root = Path(temporary)
        stage = root / "stage"
        (stage / "node/bin").mkdir(parents=True)
        app_dir = stage / "app"
        app_dir.mkdir(parents=True)

        # 1. Fetch & verify Node.js 24 LTS Linux x64 binary
        node_tar = root / f"node-{NODE_VERSION}-linux-x64.tar.xz"
        _download_node(node_tar)
        prefix = f"node-{NODE_VERSION}-linux-x64"
        with tarfile.open(node_tar, mode="r:xz") as tar:
            for member_name, target_rel in (
                (f"{prefix}/bin/node", "node/bin/node"),
                (f"{prefix}/LICENSE", "node/LICENSE"),
            ):
                member = tar.getmember(member_name)
                src = tar.extractfile(member)
                assert src is not None
                out = stage / target_rel
                out.write_bytes(src.read())
                if target_rel.endswith("/node"):
                    out.chmod(0o755)

        # 2. Install pinned @deepseek-ai/dsh
        (app_dir / "package.json").write_text(
            json.dumps(
                {
                    "name": "onecat-dsh-runtime",
                    "private": True,
                    "dependencies": {
                        "@deepseek-ai/dsh": DSH_VERSION,
                    },
                },
                indent=2,
            )
            + "\n"
        )
        npm = shutil.which("npm")
        bun = shutil.which("bun")
        if bun:
            cmd = [bun, "install", "--production", "--no-save"]
        elif npm:
            cmd = [npm, "install", "--omit=dev", "--no-audit", "--no-fund"]
        else:
            raise SystemExit("bun or npm is required to install @deepseek-ai/dsh")
        env = {**os.environ}
        if not env.get("NPM_CONFIG_REGISTRY"):
            env["NPM_CONFIG_REGISTRY"] = "https://registry.npmmirror.com"
        subprocess.run(cmd, cwd=app_dir, env=env, check=True)
        _prune_app(app_dir)

        staged_node = stage / "node/bin/node"
        staged_dsh = app_dir / "node_modules/@deepseek-ai/dsh/lib/bin.js"
        if not staged_dsh.is_file():
            raise RuntimeError(f"Expected dsh entry not found: {staged_dsh}")

        # 3. Verify bundled Node 24 + dsh boots cleanly on Linux x64
        ver_out = subprocess.check_output([str(staged_node), str(staged_dsh), "--version"], text=True).strip()
        if DSH_VERSION not in ver_out:
            raise RuntimeError(f"Unexpected dsh version output: {ver_out!r}")

        with staged_node.open("rb") as stream:
            node_bin_sha = hashlib.file_digest(stream, "sha256").hexdigest()
        with staged_dsh.open("rb") as stream:
            dsh_entry_sha = hashlib.file_digest(stream, "sha256").hexdigest()

        (stage / "onecat-component.json").write_text(
            json.dumps(
                {
                    "name": "DeepSeek Harness",
                    "package": "@deepseek-ai/dsh",
                    "version": DSH_VERSION,
                    "protocol": "acp-v1-stdio",
                    "node_version": NODE_VERSION,
                    "node_sha256": NODE_SHA256,
                    "node_binary_sha256": node_bin_sha,
                    "dsh_entry_sha256": dsh_entry_sha,
                    "source": "https://github.com/deepseek-ai/deepseek-harness",
                    "license": "MIT",
                },
                indent=2,
            )
            + "\n"
        )
        if TARGET.exists():
            shutil.rmtree(TARGET)
        shutil.move(str(stage), TARGET)
    # Remove stale sibling versions so offline bundles never ship multiple copies of Node + dsh.
    for sibling in TARGET.parent.iterdir():
        if sibling != TARGET and sibling.is_dir() and not sibling.name.startswith("."):
            shutil.rmtree(sibling, ignore_errors=True)
    print(TARGET)


if __name__ == "__main__":
    main()
