#!/usr/bin/env bash
# 1Cat Studio — Official Ubuntu (.deb) Installer
# Usage: curl -fsSL https://studio.1catai.com/install.sh | sudo bash
set -euo pipefail

PRIMARY_SITE="${ONECAT_SITE_URL:-https://studio.1catai.com}"
MANIFEST_URL="${ONECAT_MANIFEST_URL:-http://155.103.158.49:8089/onecat/studio/latest.json}"
FALLBACK_MANIFEST_URL="http://156.226.174.161:8089/onecat/studio/latest.json"
HK_FALLBACK_MANIFEST_URL="${PRIMARY_SITE}/releases/latest.json"

log()  { printf '\033[1;38;5;202m[1Cat Studio]\033[0m %s\n' "$*"; }
err()  { printf '\033[1;31m[1Cat Studio ERROR]\033[0m %s\n' "$*" >&2; exit 1; }

if [ "$(uname -s)" != "Linux" ]; then
  err "1Cat Studio .deb 仅支持 Linux (Ubuntu 22.04 / 24.04 x86_64)。"
fi

ARCH="$(uname -m)"
if [ "$ARCH" != "x86_64" ] && [ "$ARCH" != "amd64" ]; then
  err "当前架构为 ${ARCH}，目前仅提供 amd64 (x86_64) 安装包。"
fi

if ! command -v apt-get >/dev/null 2>&1 || ! command -v dpkg >/dev/null 2>&1; then
  err "未检测到 apt-get / dpkg，请在 Ubuntu 22.04 / 24.04 或兼容 Debian 系发行版上运行。"
fi

if [ "$(id -u)" -ne 0 ]; then
  if command -v sudo >/dev/null 2>&1; then
    exec sudo -E bash "$0" "$@"
  else
    err "请使用 root 权限或 sudo 运行此安装脚本。"
  fi
fi

command -v curl >/dev/null 2>&1 || { apt-get update -qq && apt-get install -y -qq curl ca-certificates; }
command -v python3 >/dev/null 2>&1 || { apt-get update -qq && apt-get install -y -qq python3; }

TMP_DIR="$(mktemp -d /tmp/onecat-studio-install.XXXXXX)"
trap 'rm -rf "$TMP_DIR"' EXIT

MANIFEST_FILE="${TMP_DIR}/latest.json"
log "获取最新版本清单..."
if ! curl -fsSL --connect-timeout 15 --retry 2 "$MANIFEST_URL" -o "$MANIFEST_FILE" 2>/dev/null; then
  log "主站连接失败，尝试备用源..."
  if ! curl -fsSL --connect-timeout 15 --retry 2 "$FALLBACK_MANIFEST_URL" -o "$MANIFEST_FILE" 2>/dev/null; then
    curl -fsSL --connect-timeout 15 --retry 2 "$HK_FALLBACK_MANIFEST_URL" -o "$MANIFEST_FILE" \
      || err "无法获取版本清单，请检查网络连接。"
  fi
fi

read -r VERSION DEB_FILE EXPECTED_SHA256 PRIMARY_URL FALLBACK_URL < <(
  python3 - "$MANIFEST_FILE" <<'PY'
import json, os, sys
from urllib.parse import urlparse
data = json.load(open(sys.argv[1], encoding="utf-8"))
url = data.get("url") or ""
fname = os.path.basename(urlparse(url).path)
mirrors = data.get("mirrors") or []
fallback = mirrors[0] if mirrors else url
print(data.get("version", "latest"), fname, data.get("sha256", ""), url, fallback)
PY
)

[ -n "$DEB_FILE" ] || err "版本清单中未找到有效的 .deb 文件名。"

DEB_PATH="${TMP_DIR}/${DEB_FILE}"
PRIMARY_DEB_URL="${PRIMARY_URL:-${PRIMARY_SITE}/releases/${DEB_FILE}}"
SECONDARY_DEB_URL="${FALLBACK_URL:-${PRIMARY_SITE}/releases/${DEB_FILE}}"

log "准备安装 1Cat Studio ${VERSION} (${DEB_FILE})"
if ! curl -fL --progress-bar --connect-timeout 15 --retry 2 "$PRIMARY_DEB_URL" -o "$DEB_PATH"; then
  log "主下载节点失败，切换至备用镜像源下载..."
  curl -fL --progress-bar --connect-timeout 15 --retry 2 "$SECONDARY_DEB_URL" -o "$DEB_PATH" \
    || err "安装包下载失败。"
fi

if [ -n "$EXPECTED_SHA256" ]; then
  log "校验 SHA-256 完整性..."
  ACTUAL_SHA256="$(sha256sum "$DEB_PATH" | awk '{print $1}')"
  if [ "$ACTUAL_SHA256" != "$EXPECTED_SHA256" ]; then
    err "SHA-256 校验不匹配！期望 ${EXPECTED_SHA256}，实际 ${ACTUAL_SHA256}"
  fi
  log "SHA-256 校验通过 (${ACTUAL_SHA256:0:16}...)"
fi

log "正在通过 apt 安装 ${DEB_FILE}..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y "$DEB_PATH"

HOST_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
[ -n "$HOST_IP" ] || HOST_IP="127.0.0.1"

echo ""
log "安装完成！"
echo "  访问地址: http://${HOST_IP}:8888  (或 http://127.0.0.1:8888)"
echo "  查看状态: systemctl status onecat-studio"
echo "  查看日志: journalctl -u onecat-studio -f"
echo ""
