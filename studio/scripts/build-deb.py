#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Build a lightweight Ubuntu x86_64 .deb package for 1Cat Studio.

The package installs Studio (bundled Python 3.12 + relocatable venv + uv +
frontend + Codex Agent + GPU helper) under /opt/onecat-studio, exposes
/usr/bin/onecat-studio, registers a system systemd service and desktop entry,
and configures GPU/sandbox permissions in postinst. 1Cat-vLLM runtimes and
model weights remain lightweight/on-demand via domestic mirrors.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STUDIO = ROOT / "studio"
OPT_ROOT = Path("/opt/onecat-studio")

DEFAULT_ENV_FILE = """# 1Cat Studio system configuration
# Changes here are preserved across .deb upgrades.

# Data directory (SQLite DB, downloaded models, 1Cat-vLLM runtimes, caches)
# Kept separate from /var/lib/onecat-studio which is root-owned by onecat-gpu-helper.
ONECAT_STUDIO_HOME=/var/lib/onecat-studio-data

# Optional: force Web & OpenAI-compatible API port (leave commented to use the port set in Studio Settings, default 8888)
# ONECAT_STUDIO_PORT=8888

# Enable China domestic mirrors by default (PyPI/PyTorch + runtime catalog fallback)
ONECAT_DOMESTIC_MIRRORS=1

# Optional: domestic signed runtime catalog URL (leave empty to use GitHub API directly)
# ONECAT_RUNTIME_CATALOG_URL=http://155.103.158.49:8089/onecat/runtimes/index.json

# Optional: override OTA software update channel (default: Hong Kong direct + Germany high-speed mirror)
# ONECAT_UPDATE_CHANNEL=http://155.103.158.49:8089/onecat/studio/latest.json

# Optional: HTTPS download proxy prefix for GitHub release wheels (empty = direct)
# ONECAT_RUNTIME_RELEASE_PROXY=https://ghfast.top

# Optional: override PyTorch CUDA wheel mirror or PyPI mirror (comma-separated)
# ONECAT_TORCH_INDEX_URL=https://mirrors.nju.edu.cn/pytorch/whl/cu128
# ONECAT_PYPI_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
"""

CLI_SCRIPT = """#!/usr/bin/env bash
# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
set -euo pipefail

OPT_ROOT="/opt/onecat-studio"
DEFAULT_ENV="/etc/default/onecat-studio"
RUNTIME_STATE="/run/onecat-studio/server.json"

detect_studio_port() {
  "$OPT_ROOT/env/bin/python" - <<'PY'
import json, os, urllib.request
from pathlib import Path

def is_studio(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=0.6) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            return data.get("product") == "1Cat Studio"
    except Exception:
        return False

candidates = [
    Path("/run/onecat-studio/server.json"),
    Path(os.environ.get("ONECAT_STUDIO_HOME", "")).expanduser() / "server.json"
    if os.environ.get("ONECAT_STUDIO_HOME")
    else Path.home() / ".local/share/onecat-studio/server.json",
]
for path in candidates:
    try:
        if path.is_file():
            port = int(json.loads(path.read_text(encoding="utf-8")).get("port") or 0)
            if port > 0 and is_studio(port):
                print(port)
                raise SystemExit(0)
    except Exception:
        pass

env_port = 0
env_file = Path("/etc/default/onecat-studio")
if env_file.is_file():
    for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.startswith("ONECAT_STUDIO_PORT="):
            try:
                env_port = int(line.split("=", 1)[1].strip().strip('"').strip("'"))
            except ValueError:
                pass

probe_ports = ([env_port] if env_port > 0 else []) + list(range(8888, 8905))
seen = set()
for port in probe_ports:
    if port in seen or port <= 0:
        continue
    seen.add(port)
    if is_studio(port):
        print(port)
        raise SystemExit(0)

print(env_port or 8888)
PY
}

open_studio_url() {
  local PORT
  PORT="$(detect_studio_port)"
  local URL="http://127.0.0.1:${PORT}"
  if command -v xdg-open >/dev/null 2>&1; then
    exec xdg-open "$URL"
  elif command -v sensible-browser >/dev/null 2>&1; then
    exec sensible-browser "$URL"
  else
    echo "Open in browser: $URL"
    exit 0
  fi
}

case "${1:-}" in
  version|--version|-V)
    "$OPT_ROOT/env/bin/python" -c "import json; print(json.load(open('$OPT_ROOT/manifest.json'))['version'])"
    exit 0
    ;;
  status)
    if command -v systemctl >/dev/null 2>&1; then
      systemctl status onecat-studio.service --no-pager || true
    fi
    PORT="$(detect_studio_port)"
    echo "1Cat Studio URL: http://127.0.0.1:${PORT}"
    exit 0
    ;;
  open)
    open_studio_url
    ;;
  authorize-gpu)
    shift
    if [[ "$(id -u)" -ne 0 ]]; then
      exec sudo "$0" authorize-gpu "$@"
    fi
    MODE="auto"
    if [[ "${1:-}" == "--mode" && -n "${2:-}" ]]; then
      MODE="$2"
      shift 2
    fi
    PYTHONDONTWRITEBYTECODE=1 "$OPT_ROOT/env/bin/python" "$OPT_ROOT/scripts/configure-gpu-helper.py" --user onecat --mode "$MODE" "$@"
    echo "1Cat Studio GPU authorization updated (mode: ${MODE})."
    exit 0
    ;;
  rebind-gpus)
    shift
    if [[ "$(id -u)" -ne 0 ]]; then
      exec sudo "$0" rebind-gpus "$@"
    fi
    MODE="all"
    if [[ "${1:-}" == "--mode" && -n "${2:-}" ]]; then
      MODE="$2"
      shift 2
    fi
    if [[ -f "$OPT_ROOT/scripts/configure-gpu-helper.py" ]]; then
      PYTHONDONTWRITEBYTECODE=1 "$OPT_ROOT/env/bin/python" "$OPT_ROOT/scripts/configure-gpu-helper.py" --user onecat --mode "$MODE" --rebind || true
    fi
    runuser -u onecat -- env \
      ONECAT_STUDIO_HOME=/var/lib/onecat-studio-data \
      PYTHONPATH="$OPT_ROOT/studio/backend" \
      "$OPT_ROOT/env/bin/python" -c "import json; from onecat.activation import rebind_profiles; print(json.dumps(rebind_profiles(apply=True, adapt_topology=True), ensure_ascii=False, indent=2))"
    echo "1Cat Studio local GPUs rebound."
    exit 0
    ;;
  factory-reset)
    shift
    if [[ "$(id -u)" -ne 0 ]]; then
      exec sudo "$0" factory-reset "$@"
    fi
    OEM_FLAG=""
    KEEP_PACK_FLAG=""
    NO_RESTART=0
    ASSUME_YES=0
    for arg in "$@"; do
      case "$arg" in
        --oem) OEM_FLAG="--oem" ;;
        --keep-pack-cache) KEEP_PACK_FLAG="--keep-pack-cache" ;;
        --no-restart) NO_RESTART=1 ;;
        --yes|-y) ASSUME_YES=1 ;;
        *)
          echo "Usage: sudo onecat-studio factory-reset [--oem] [--keep-pack-cache] [--no-restart] [--yes]" >&2
          exit 2
          ;;
      esac
    done
    if [[ "$ASSUME_YES" -ne 1 ]]; then
      echo "This will reset 1Cat Studio password, sessions, conversations, logs, and machine IDs."
      echo "Downloaded models and installed runtimes will be PRESERVED."
      read -r -p "Continue? [y/N] " CONFIRM
      [[ "$CONFIRM" == "y" || "$CONFIRM" == "Y" ]] || exit 1
    fi
    if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
      systemctl stop onecat-studio.service || true
    fi
    runuser -u onecat -- env \
      ONECAT_STUDIO_HOME=/var/lib/onecat-studio-data \
      PYTHONPATH="$OPT_ROOT/studio/backend" \
      "$OPT_ROOT/env/bin/python" -m onecat.factory_reset $OEM_FLAG $KEEP_PACK_FLAG
    if [[ -n "$OEM_FLAG" ]]; then
      rm -f /var/lib/onecat-studio/ledger.json /var/lib/onecat-studio/journal.json
      if [[ -f "$OPT_ROOT/scripts/configure-gpu-helper.py" ]]; then
        PYTHONDONTWRITEBYTECODE=1 "$OPT_ROOT/env/bin/python" "$OPT_ROOT/scripts/configure-gpu-helper.py" --user onecat --mode all --rebind || true
      fi
    fi
    if [[ "$NO_RESTART" -ne 1 ]] && command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
      systemctl start onecat-studio.service || true
    fi
    echo "1Cat Studio factory reset complete."
    exit 0
    ;;
  serve)
    shift
    exec "$OPT_ROOT/run" "$@"
    ;;
  "")
    if [[ -f "$RUNTIME_STATE" ]] || (command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet onecat-studio.service 2>/dev/null); then
      PORT="$(detect_studio_port)"
      echo "1Cat Studio is already running at http://127.0.0.1:${PORT}"
      if [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
        open_studio_url
      fi
      exit 0
    fi
    exec "$OPT_ROOT/run"
    ;;
  *)
    exec "$OPT_ROOT/run" "$@"
    ;;
esac
"""

RUN_SCRIPT = """#!/usr/bin/env bash
# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
set -euo pipefail

OPT_ROOT="/opt/onecat-studio"
export ONECAT_STUDIO_PREFIX="$OPT_ROOT"
export ONECAT_BUNDLED_PYTHON_DIR="$OPT_ROOT/python"
export ONECAT_DOMESTIC_MIRRORS="${ONECAT_DOMESTIC_MIRRORS:-1}"
export ONECAT_STUDIO_HOME="${ONECAT_STUDIO_HOME:-${XDG_DATA_HOME:-$HOME/.local/share}/onecat-studio}"
export PATH="$OPT_ROOT:$OPT_ROOT/env/bin:$PATH"
export PYTHONPATH="$OPT_ROOT/studio/backend"

exec "$OPT_ROOT/env/bin/python" -m onecat "$@"
"""

SYSTEMD_UNIT = """[Unit]
Description=1Cat Studio AI Workbench (Integrated 1Cat-vLLM Manager)
After=network-online.target nvidia-persistenced.service
Wants=network-online.target

[Service]
Type=simple
User=onecat
Group=onecat
RuntimeDirectory=onecat-studio
RuntimeDirectoryMode=0755
WorkingDirectory=/var/lib/onecat-studio-data
Environment=HOME=/var/lib/onecat-studio-data
Environment=ONECAT_STUDIO_HOME=/var/lib/onecat-studio-data
Environment=ONECAT_STUDIO_PREFIX=/opt/onecat-studio
Environment=ONECAT_BUNDLED_PYTHON_DIR=/opt/onecat-studio/python
Environment=ONECAT_DOMESTIC_MIRRORS=1
Environment=PYTHONPATH=/opt/onecat-studio/studio/backend
EnvironmentFile=-/etc/default/onecat-studio
ExecStartPre=-/opt/onecat-studio/env/bin/python -m onecat.portable_gpu --wait-seconds 30
ExecStart=/bin/bash -lc 'if [[ -n "${ONECAT_STUDIO_PORT:-}" ]]; then exec /opt/onecat-studio/run --port "$ONECAT_STUDIO_PORT"; else exec /opt/onecat-studio/run; fi'
Restart=on-failure
RestartSec=3
KillMode=process
TimeoutStopSec=30
UMask=0027
LimitNOFILE=1048576
LimitMEMLOCK=infinity

[Install]
WantedBy=multi-user.target
"""

DESKTOP_ENTRY = """[Desktop Entry]
Type=Application
Name=1Cat Studio
Name[zh_CN]=1Cat Studio
GenericName=Local AI & 1Cat-vLLM Workbench
GenericName[zh_CN]=本地大模型与 1Cat-vLLM 工作台
Comment=Manage 1Cat-vLLM models, chat, Codex Agent, and GPU power controls
Comment[zh_CN]=管理 1Cat-vLLM 本地模型、流式对话、Agent 与显卡功耗调优
Exec=/usr/bin/onecat-studio open
Icon=onecat-studio
Terminal=false
Categories=Development;Utility;Science;
Keywords=AI;LLM;vLLM;1Cat;Chat;Agent;GPU;
StartupNotify=false
"""

NVIDIA_UNATTENDED_BLACKLIST = """\
// Installed by 1Cat Studio: prevent Ubuntu unattended-upgrades from silently
// upgrading NVIDIA drivers mid-run (which causes NVML driver/library version mismatch).
// Manual `sudo apt upgrade` still works normally when you choose to update and reboot.
Unattended-Upgrade::Package-Blacklist {
    "^nvidia-";
    "^libnvidia-";
    "^xserver-xorg-video-nvidia-";
    "^cuda-";
    "^libcuda";
    "^libcudnn";
    "^libnccl";
};
"""

APPSTREAM_METAINFO_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<component type="desktop-application">
  <id>ai.1cat.studio</id>
  <metadata_license>FSFAP</metadata_license>
  <project_license>LicenseRef-proprietary=https://github.com/1CatAI/1cat-studio/blob/main/LICENSE</project_license>
  <name>1Cat Studio</name>
  <summary>Unified local AI &amp; 1Cat-vLLM workbench</summary>
  <summary xml:lang="zh_CN">本地大模型与 1Cat-vLLM 一体化工作台</summary>
  <developer id="ai.1cat">
    <name>1CatAI</name>
  </developer>
  <description>
    <p>Self-hosted AI workbench integrating 1Cat-vLLM zero-config model serving, streaming chat, interactive web preview, Agent workspace, creative canvas, and GPU power/telemetry controls with China domestic mirror acceleration.</p>
    <p xml:lang="zh_CN">集成 1Cat-vLLM 零配置模型推理、高速流式对话、实时网页预览、Agent 工作区、创意画布与显卡功耗/性能监控的本地大模型工作台，默认支持国内高速镜像源。</p>
  </description>
  <launchable type="desktop-id">onecat-studio.desktop</launchable>
  <icon type="stock">onecat-studio</icon>
  <url type="homepage">https://1cat.ai</url>
  <url type="vcs-browser">https://github.com/1CatAI/1cat-studio</url>
  <categories>
    <category>Development</category>
    <category>Science</category>
    <category>Utility</category>
  </categories>
  <releases>
    <release version="{version}" date="{release_date}"/>
  </releases>
</component>
"""

POSTINST_SCRIPT = """#!/usr/bin/env bash
set -euo pipefail

OPT_ROOT="/opt/onecat-studio"
STATE_DIR="/var/lib/onecat-studio-data"
GPU_STATE_DIR="/var/lib/onecat-studio"
SERVICE_USER="onecat"

if [[ "${1:-}" != "configure" ]]; then
  exit 0
fi

# 1. Create dedicated system user & Studio data directory
# Keep /var/lib/onecat-studio strictly root-owned (0700) for onecat-gpu-helper.
install -d -m 0700 -o root -g root "$GPU_STATE_DIR"
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --user-group --home-dir "$STATE_DIR" --create-home --shell /usr/sbin/nologin "$SERVICE_USER"
else
  usermod --home "$STATE_DIR" "$SERVICE_USER" >/dev/null 2>&1 || true
fi
for grp in video render; do
  if getent group "$grp" >/dev/null 2>&1; then
    usermod -aG "$grp" "$SERVICE_USER" >/dev/null 2>&1 || true
  fi
done
install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$STATE_DIR"
# Ensure core SQLite databases & lock/runtime files stay owned by the service user
# across upgrades (fast non-recursive fix that avoids walking large model directories).
for db_item in "$STATE_DIR"/onecat.db* "$STATE_DIR"/chat.db* "$STATE_DIR"/manager.lock "$STATE_DIR"/server.json; do
  if [[ -e "$db_item" ]]; then
    chown "$SERVICE_USER:$SERVICE_USER" "$db_item" || true
  fi
done
for sub_dir in logs jobs updates backups uploads; do
  if [[ -d "$STATE_DIR/$sub_dir" ]]; then
    chown -R "$SERVICE_USER:$SERVICE_USER" "$STATE_DIR/$sub_dir" || true
  fi
done

# 2. Install Agent bubblewrap sandbox & AppArmor profile (best-effort)
if [[ -f "$OPT_ROOT/scripts/install-agent-sandbox.sh" ]]; then
  bash "$OPT_ROOT/scripts/install-agent-sandbox.sh" || echo "1Cat Studio: agent sandbox setup skipped (configure later in Settings)."
fi

# 3. Install bounded GPU power/clock helper for the service user (best-effort)
if [[ -f "$OPT_ROOT/scripts/configure-gpu-helper.py" ]]; then
  PYTHONDONTWRITEBYTECODE=1 "$OPT_ROOT/env/bin/python" "$OPT_ROOT/scripts/configure-gpu-helper.py" --user "$SERVICE_USER" --mode auto || \
    echo "1Cat Studio: GPU control helper setup skipped (no NVIDIA driver detected yet)."
fi

# 3b. Install root-owned signed .deb OTA updater helper & pinned public keys
if [[ -f "$OPT_ROOT/scripts/onecat-studio-updater.py" ]]; then
  install -d -m 0755 -o root -g root /usr/local/libexec /etc/onecat-studio
  install -m 0755 -o root -g root "$OPT_ROOT/scripts/onecat-studio-updater.py" /usr/local/libexec/onecat-studio-updater
  if [[ -f "$OPT_ROOT/studio/backend/onecat/data/update-keys.json" ]]; then
    install -m 0644 -o root -g root "$OPT_ROOT/studio/backend/onecat/data/update-keys.json" /etc/onecat-studio/update-keys.json
  fi
  SUDOERS_TMP=$(mktemp)
  cat > "$SUDOERS_TMP" << "SUDOERS_EOF"
# Bounded passwordless access for 1Cat Studio signed .deb OTA updater.
onecat ALL=(root) NOPASSWD: /usr/local/libexec/onecat-studio-updater *
SUDOERS_EOF
  chmod 0440 "$SUDOERS_TMP"
  if command -v visudo >/dev/null 2>&1 && visudo -cf "$SUDOERS_TMP" >/dev/null 2>&1; then
    mv "$SUDOERS_TMP" /etc/sudoers.d/onecat-studio-updater
    chown root:root /etc/sudoers.d/onecat-studio-updater
    chmod 0440 /etc/sudoers.d/onecat-studio-updater
  else
    rm -f "$SUDOERS_TMP"
  fi
fi

# 4. Refresh desktop & icon theme caches so Ubuntu App Center / Launcher shows the icon immediately
if command -v gtk-update-icon-cache >/dev/null 2>&1 && [[ -d /usr/share/icons/hicolor ]]; then
  gtk-update-icon-cache -f -t /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi
if command -v update-desktop-database >/dev/null 2>&1 && [[ -d /usr/share/applications ]]; then
  update-desktop-database -q /usr/share/applications >/dev/null 2>&1 || true
fi

# 5. Enable and start systemd service when systemd is active
if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
  systemctl daemon-reload || true
  systemctl enable onecat-studio.service || true
  systemctl restart onecat-studio.service || true
fi

PORT="8888"
if [[ -f /etc/default/onecat-studio ]]; then
  PORT=$(awk -F= '/^ONECAT_STUDIO_PORT=/{print $2}' /etc/default/onecat-studio | tail -n1)
  PORT="${PORT:-8888}"
fi
for _ in 1 2 3 4 5; do
  if [[ -f /run/onecat-studio/server.json ]]; then
    DETECTED=$("$OPT_ROOT/env/bin/python" -c "import json; print(json.load(open('/run/onecat-studio/server.json')).get('port',''))" 2>/dev/null || true)
    if [[ -n "$DETECTED" ]]; then
      PORT="$DETECTED"
      break
    fi
  fi
  sleep 0.5
done
echo ""
echo "1Cat Studio installed successfully!"
echo "  Web UI:  http://127.0.0.1:${PORT}"
echo "  Service: sudo systemctl status onecat-studio"
echo "  Logs:    sudo journalctl -u onecat-studio -f"
echo "  CLI:     onecat-studio status | open | version"
"""

PRERM_SCRIPT = """#!/usr/bin/env bash
set -euo pipefail

if [[ "${1:-}" == "remove" ]] || [[ "${1:-}" == "deconfigure" ]]; then
  if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
    systemctl stop onecat-studio.service || true
    systemctl disable onecat-studio.service || true
  fi
fi
"""

POSTRM_SCRIPT = """#!/usr/bin/env bash
set -euo pipefail

if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
  systemctl daemon-reload || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1 && [[ -d /usr/share/icons/hicolor ]]; then
  gtk-update-icon-cache -f -t /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi
if command -v update-desktop-database >/dev/null 2>&1 && [[ -d /usr/share/applications ]]; then
  update-desktop-database -q /usr/share/applications >/dev/null 2>&1 || true
fi

if [[ "${1:-}" == "purge" ]]; then
  rm -f /etc/sudoers.d/onecat-studio /etc/sudoers.d/onecat-studio-updater \
        /etc/apparmor.d/onecat-studio-agent \
        /usr/local/libexec/onecat-gpu-helper /usr/local/libexec/onecat-agent-bwrap \
        /usr/local/libexec/onecat-studio-updater
  rm -rf /etc/onecat-studio
  echo "1Cat Studio purged. Model/runtime data in /var/lib/onecat-studio-data was kept; remove manually if desired."
fi
"""


def sanitize_deb_version(raw: str, sequence: int | None = None) -> str:
    """Convert Studio's version string (e.g. 0.5.2-a1b2c3d4e5) into a monotonic Debian version."""
    cleaned = re.sub(r"[^0-9A-Za-z.+~-]", ".", raw.strip())
    if not cleaned or not cleaned[0].isdigit():
        cleaned = "0." + cleaned
    if sequence and "-" in cleaned:
        base, suffix = cleaned.split("-", 1)
        return f"{base}+{int(sequence)}.{suffix}"
    return cleaned


def rewrite_relocatable_env(opt_dir: Path, original_prefix: str, python_home_rel: str) -> None:
    """Rewrite pyvenv.cfg, python symlink, and bin scripts for /opt/onecat-studio."""
    cfg = opt_dir / "env" / "pyvenv.cfg"
    if cfg.is_file() and original_prefix:
        cfg.write_text(cfg.read_text().replace(original_prefix, str(OPT_ROOT)))
    python = opt_dir / "env" / "bin" / "python"
    if python.is_symlink() or python.exists():
        python.unlink()
    target = opt_dir / python_home_rel / "bin" / "python3.12"
    if not target.exists():
        matches = sorted((opt_dir / "python").glob("*/bin/python3.12"))
        if not matches:
            raise RuntimeError("Bundled Python 3.12 executable not found inside bundle")
        target = matches[0]
    python.symlink_to(os.path.relpath(target, python.parent))
    bin_dir = opt_dir / "env" / "bin"
    if bin_dir.is_dir():
        for script in bin_dir.iterdir():
            if script.is_file() and not script.is_symlink() and script.stat().st_size < 1024 * 1024:
                content = script.read_bytes()
                if content.startswith(b"#!") and original_prefix:
                    script.write_bytes(
                        content.replace(original_prefix.encode(), str(OPT_ROOT).encode())
                    )


def directory_size_kib(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        if item.is_file() and not item.is_symlink():
            total += item.stat().st_size
    return max(1, (total + 1023) // 1024)


def _ar_member(name: str, data: bytes) -> bytes:
    header = (
        f"{name:<16}"
        f"{int(time.time()):<12}"
        f"{0:<6}"
        f"{0:<6}"
        f"{'100644':<8}"
        f"{len(data):<10}"
        "`\n"
    ).encode("ascii")
    assert len(header) == 60
    padding = b"\n" if len(data) % 2 == 1 else b""
    return header + data + padding


def _tar_gz_bytes(source: Path, *, exclude_debian: bool) -> bytes:
    buf = io.BytesIO()

    def _normalize(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.uid = 0
        info.gid = 0
        info.uname = "root"
        info.gname = "root"
        return info

    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.GNU_FORMAT) as tar:
        for entry in sorted(source.iterdir()):
            if exclude_debian and entry.name == "DEBIAN":
                continue
            tar.add(entry, arcname="./" + entry.name, filter=_normalize)
    return buf.getvalue()


def pack_deb(pkg_root: Path, output_deb: Path) -> None:
    """Build a .deb archive using dpkg-deb when present, else pure-Python ar/tar.gz."""
    dpkg_deb = shutil.which("dpkg-deb")
    if dpkg_deb:
        subprocess.run(
            [dpkg_deb, "--build", "--root-owner-group", str(pkg_root), str(output_deb)],
            check=True,
        )
        return
    control_tar = _tar_gz_bytes(pkg_root / "DEBIAN", exclude_debian=False)
    data_tar = _tar_gz_bytes(pkg_root, exclude_debian=True)
    with output_deb.open("wb") as stream:
        stream.write(b"!<arch>\n")
        stream.write(_ar_member("debian-binary", b"2.0\n"))
        stream.write(_ar_member("control.tar.gz", control_tar))
        stream.write(_ar_member("data.tar.gz", data_tar))


def stage_deb_tree(bundle_dir: Path, pkg_root: Path, *, arch: str = "amd64") -> dict:
    """Populate a Debian package root from an unpacked 1Cat Studio bundle directory."""
    manifest_path = bundle_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError("Bundle is missing manifest.json: " + str(bundle_dir))
    manifest = json.loads(manifest_path.read_text())
    if manifest.get("format") != "onecat-studio-linux-v1":
        raise ValueError("Unsupported bundle format: " + str(manifest.get("format")))

    opt_dir = pkg_root / "opt" / "onecat-studio"
    opt_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        bundle_dir,
        opt_dir,
        symlinks=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    # Normalize world-readable permissions so the non-root 'onecat' service user
    # can always read/copy bundled Python and assets regardless of build umask.
    for item in [opt_dir, *opt_dir.rglob("*")]:
        if item.is_symlink():
            continue
        mode = item.stat().st_mode & 0o777
        if item.is_dir():
            item.chmod(mode | 0o555)
        else:
            item.chmod((mode | 0o444) | (0o111 if mode & 0o100 else 0))

    rewrite_relocatable_env(
        opt_dir,
        str(manifest.get("original_prefix") or ""),
        str(manifest.get("python_home") or ""),
    )

    deb_manifest = {
        **manifest,
        "install_method": "deb",
        "installed_prefix": str(OPT_ROOT),
    }
    (opt_dir / "manifest.json").write_text(json.dumps(deb_manifest, indent=2) + "\n")

    run_path = opt_dir / "run"
    run_path.write_text(RUN_SCRIPT)
    run_path.chmod(0o755)

    updater_src = STUDIO / "scripts" / "onecat-studio-updater.py"
    if updater_src.is_file():
        updater_dst = opt_dir / "scripts" / "onecat-studio-updater.py"
        updater_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(updater_src, updater_dst)
        updater_dst.chmod(0o755)

    cli_path = pkg_root / "usr" / "bin" / "onecat-studio"
    cli_path.parent.mkdir(parents=True, exist_ok=True)
    cli_path.write_text(CLI_SCRIPT)
    cli_path.chmod(0o755)

    env_path = pkg_root / "etc" / "default" / "onecat-studio"
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(DEFAULT_ENV_FILE)
    env_path.chmod(0o644)

    unit_path = pkg_root / "lib" / "systemd" / "system" / "onecat-studio.service"
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    unit_path.write_text(SYSTEMD_UNIT)
    unit_path.chmod(0o644)

    desktop_path = pkg_root / "usr" / "share" / "applications" / "onecat-studio.desktop"
    desktop_path.parent.mkdir(parents=True, exist_ok=True)
    desktop_path.write_text(DESKTOP_ENTRY)
    desktop_path.chmod(0o644)

    # Install FreeDesktop hicolor PNG icons (48..512) + /usr/share/pixmaps/onecat-studio.png
    # Note: FreeDesktop / Ubuntu App Center ignore .jpg icons and require PNG or SVG.
    icon_sizes = (48, 64, 128, 256, 512)
    icon_dir_candidates = [
        STUDIO / "packaging" / "icons",
        opt_dir / "studio" / "packaging" / "icons",
    ]
    installed_256 = False
    for icon_dir in icon_dir_candidates:
        if not icon_dir.is_dir():
            continue
        for sz in icon_sizes:
            src_png = icon_dir / f"onecat-studio-{sz}.png"
            if src_png.is_file():
                dst = (
                    pkg_root
                    / "usr"
                    / "share"
                    / "icons"
                    / "hicolor"
                    / f"{sz}x{sz}"
                    / "apps"
                    / "onecat-studio.png"
                )
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_png, dst)
                dst.chmod(0o644)
                if sz == 256:
                    pixmap_dst = pkg_root / "usr" / "share" / "pixmaps" / "onecat-studio.png"
                    pixmap_dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_png, pixmap_dst)
                    pixmap_dst.chmod(0o644)
                    installed_256 = True
        if installed_256:
            break

    if not installed_256:
        # Fallback: convert onecat.jpg to PNG sizes via Pillow when building from a minimal bundle
        icon_candidates = [
            opt_dir / "studio" / "frontend" / "dist" / "onecat.jpg",
            STUDIO / "frontend" / "public" / "onecat.jpg",
        ]
        for icon_src in icon_candidates:
            if icon_src.is_file():
                try:
                    from PIL import Image

                    with Image.open(icon_src) as raw_img:
                        rgba = raw_img.convert("RGBA")
                        for sz in icon_sizes:
                            dst = (
                                pkg_root
                                / "usr"
                                / "share"
                                / "icons"
                                / "hicolor"
                                / f"{sz}x{sz}"
                                / "apps"
                                / "onecat-studio.png"
                            )
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            rgba.resize((sz, sz), Image.Resampling.LANCZOS).save(dst, "PNG")
                            dst.chmod(0o644)
                            if sz == 256:
                                pixmap_dst = (
                                    pkg_root / "usr" / "share" / "pixmaps" / "onecat-studio.png"
                                )
                                pixmap_dst.parent.mkdir(parents=True, exist_ok=True)
                                shutil.copy2(dst, pixmap_dst)
                                pixmap_dst.chmod(0o644)
                except Exception:
                    pass
                break

    # Install AppStream MetaInfo so Ubuntu App Center / GNOME Software shows
    # the 1Cat Studio display name, 1CatAI publisher, license, and app icon.
    metainfo_path = pkg_root / "usr" / "share" / "metainfo" / "ai.1cat.studio.metainfo.xml"
    metainfo_path.parent.mkdir(parents=True, exist_ok=True)
    release_date = time.strftime("%Y-%m-%d", time.gmtime())
    clean_ver = str(manifest.get("version") or "0.7.1").split("-", 1)[0]
    metainfo_path.write_text(
        APPSTREAM_METAINFO_TEMPLATE.format(version=clean_ver, release_date=release_date)
    )
    metainfo_path.chmod(0o644)

    # Prevent Ubuntu unattended-upgrades from silently upgrading NVIDIA drivers
    # behind the user's back (which causes NVML driver/library version mismatch).
    apt_blacklist_path = (
        pkg_root / "etc" / "apt" / "apt.conf.d" / "51onecat-nvidia-unattended-blacklist"
    )
    apt_blacklist_path.parent.mkdir(parents=True, exist_ok=True)
    apt_blacklist_path.write_text(NVIDIA_UNATTENDED_BLACKLIST)
    apt_blacklist_path.chmod(0o644)

    deb_version = sanitize_deb_version(str(manifest["version"]), manifest.get("sequence"))
    installed_kib = directory_size_kib(pkg_root)

    debian_dir = pkg_root / "DEBIAN"
    debian_dir.mkdir(parents=True, exist_ok=True)
    control = (
        f"Package: onecat-studio\n"
        f"Version: {deb_version}\n"
        f"Section: devel\n"
        f"Priority: optional\n"
        f"Architecture: {arch}\n"
        f"Maintainer: 1CatAI <release@1cat.ai>\n"
        f"Homepage: https://github.com/1CatAI/1cat-studio\n"
        f"Depends: libc6 (>= 2.31), ca-certificates, curl, gcc, libc6-dev\n"
        f"Recommends: systemd, pciutils\n"
        f"Installed-Size: {installed_kib}\n"
        f"Description: 1Cat Studio unified local AI & 1Cat-vLLM workbench\n"
        f" Self-hosted AI workbench integrating 1Cat-vLLM zero-config model serving,\n"
        f" streaming chat, interactive web preview, Codex Agent, creative canvas,\n"
        f" and GPU power/telemetry controls with China domestic mirror acceleration.\n"
    )
    (debian_dir / "control").write_text(control)
    (debian_dir / "conffiles").write_text(
        "/etc/default/onecat-studio\n"
        "/etc/apt/apt.conf.d/51onecat-nvidia-unattended-blacklist\n"
    )
    for name, body in (
        ("postinst", POSTINST_SCRIPT),
        ("prerm", PRERM_SCRIPT),
        ("postrm", POSTRM_SCRIPT),
    ):
        script = debian_dir / name
        script.write_text(body)
        script.chmod(0o755)

    return {
        "version": manifest["version"],
        "deb_version": deb_version,
        "installed_kib": installed_kib,
    }


def extract_bundle_archive(archive_path: Path, destination: Path) -> Path:
    with tarfile.open(archive_path, "r:*") as tar:
        tar.extractall(destination, filter="fully_trusted")
    roots = [p for p in destination.iterdir() if p.is_dir() and (p / "manifest.json").is_file()]
    if len(roots) != 1:
        raise ValueError("Expected one release directory inside bundle archive")
    return roots[0]


def main() -> None:
    parser = argparse.ArgumentParser(description="Build Ubuntu amd64 .deb for 1Cat Studio")
    parser.add_argument(
        "--from-bundle",
        type=Path,
        help="Wrap an existing package.py .tar.gz or unpacked release directory instead of rebuilding",
    )
    parser.add_argument("--output", type=Path, default=ROOT / ".artifacts" / "deb")
    parser.add_argument("--base", type=Path, default=ROOT / ".artifacts" / "package-base")
    parser.add_argument("--arch", default="amd64")
    parser.add_argument("--source-commit", help="Pass through to package.py when building from source")
    args = parser.parse_args()

    output_dir = args.output.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="onecat-deb-") as tmp:
        tmp_path = Path(tmp)
        if args.from_bundle:
            source = args.from_bundle.expanduser().resolve()
            if source.is_dir():
                bundle_dir = source
            elif source.is_file():
                bundle_dir = extract_bundle_archive(source, tmp_path / "unpacked")
            else:
                raise SystemExit("Bundle path does not exist: " + str(source))
        else:
            pkg_cmd = [
                shutil.which("python3") or "python3",
                str(STUDIO / "scripts" / "package.py"),
                "--output",
                str(tmp_path / "releases"),
                "--base",
                str(args.base.resolve()),
            ]
            if args.source_commit:
                pkg_cmd += ["--source-commit", args.source_commit]
            proc = subprocess.run(pkg_cmd, check=True, capture_output=True, text=True)
            lines = [line for line in proc.stdout.splitlines() if line.strip()]
            built = json.loads(lines[-1])
            bundle_dir = extract_bundle_archive(Path(built["archive"]), tmp_path / "unpacked")

        pkg_root = tmp_path / "pkg"
        meta = stage_deb_tree(bundle_dir, pkg_root, arch=args.arch)
        deb_name = f"onecat-studio_{meta['deb_version']}_{args.arch}.deb"
        deb_path = output_dir / deb_name
        pack_deb(pkg_root, deb_path)

    with deb_path.open("rb") as stream:
        sha = hashlib.file_digest(stream, "sha256").hexdigest()
    deb_path.with_suffix(".deb.sha256").write_text(f"{sha}  {deb_path.name}\n")
    print(
        json.dumps(
            {
                "deb": str(deb_path),
                "sha256": sha,
                "version": meta["version"],
                "deb_version": meta["deb_version"],
                "arch": args.arch,
                "bytes": deb_path.stat().st_size,
                "installed_kib": meta["installed_kib"],
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
