#!/usr/bin/env bash
# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
# 1Cat Studio — Ubuntu OEM Golden Image Sysprep Tool
#
# Prepares a tested Ubuntu + 1Cat Studio host for disk cloning & mass distribution:
#   1. Runs `onecat-studio factory-reset --oem` (preserves downloaded models & 1CatRT
#      runtimes; wipes admin password, sessions, test chats/Agent/logs, install_id,
#      and sets GPU helper authorization to hardware-independent `--mode all`).
#   2. Audits /etc/fstab & /etc/netplan for host-specific UUID / MAC traps.
#   3. Installs a one-shot `onecat-oem-firstboot.service` that runs on first boot of
#      every cloned machine to:
#        - regenerate unique OpenSSH host keys (`ssh-keygen -A`)
#        - assign a unique hostname (`onecat-<4hex>`) if still generic
#        - expand the root partition when cloned onto a larger disk (`growpart`/`resize2fs`)
#        - rebind local GPUs and start `onecat-studio.service`
#   4. Truncates /etc/machine-id (so DHCP never assigns duplicate IPs on the same LAN),
#      removes SSH host keys, clears shell histories & apt caches, and optionally powers off.
#
# Usage:
#   sudo bash onecat-oem-sysprep.sh [--dry-run] [--keep-pack-cache] [--clean-ssh-keys] [--poweroff]

set -euo pipefail

DRY_RUN=0
KEEP_PACK_CACHE=0
CLEAN_SSH_KEYS=0
POWEROFF=0

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --keep-pack-cache) KEEP_PACK_CACHE=1 ;;
    --clean-ssh-keys) CLEAN_SSH_KEYS=1 ;;
    --poweroff) POWEROFF=1 ;;
    -h|--help)
      sed -n '2,23p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

log()  { printf '\033[1;36m[1Cat OEM]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[1Cat OEM WARN]\033[0m %s\n' "$*" >&2; }
err()  { printf '\033[1;31m[1Cat OEM ERROR]\033[0m %s\n' "$*" >&2; exit 1; }

if [[ "$(id -u)" -ne 0 ]] && [[ "$DRY_RUN" -ne 1 ]]; then
  err "Please run with sudo / root privileges."
fi

log "=== 1. Auditing /etc/fstab and /etc/netplan for clone hazards ==="
if [[ -f /etc/fstab ]]; then
  while IFS= read -r line; do
    [[ -z "$line" || "$line" =~ ^[[:space:]]*# ]] && continue
    mount_pt=$(awk '{print $2}' <<<"$line")
    opts=$(awk '{print $4}' <<<"$line")
    if [[ "$mount_pt" != "/" && "$mount_pt" != "/boot"* && "$mount_pt" != "none" && "$mount_pt" != "swap" ]]; then
      if [[ "$line" == UUID=* && "$opts" != *nofail* ]]; then
        warn "Non-root fstab entry '$mount_pt' uses hardcoded UUID without 'nofail' (cloned single-disk hosts may boot into emergency mode!)"
      fi
    fi
  done < /etc/fstab
fi

if compgen -G "/etc/netplan/*.yaml" >/dev/null; then
  if grep -rnE "macaddress:|set-name:" /etc/netplan/*.yaml >/dev/null 2>&1; then
    warn "Detected pinned MAC address or NIC rename in /etc/netplan/*.yaml — cloned machines with different NICs may lose networking! Prefer 'match: { name: \"en*\" }' with dhcp4: true."
  fi
fi

if ! command -v growpart >/dev/null 2>&1; then
  warn "Optional package 'cloud-guest-utils' (growpart) is not installed; install it (sudo apt-get install -y cloud-guest-utils) if you want cloned disks to auto-expand onto larger drives."
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  log "Dry-run mode: no changes were made."
  if command -v onecat-studio >/dev/null 2>&1; then
    log "Studio factory-reset preview:"
    runuser -u onecat -- env \
      ONECAT_STUDIO_HOME=/var/lib/onecat-studio-data \
      PYTHONPATH=/opt/onecat-studio/studio/backend \
      /opt/onecat-studio/env/bin/python -m onecat.factory_reset --preview || true
  fi
  exit 0
fi

log "=== 2. Running 1Cat Studio OEM factory reset (preserving models & runtimes) ==="
RESET_ARGS=(--oem --no-restart --yes)
if [[ "$KEEP_PACK_CACHE" -eq 1 ]]; then
  RESET_ARGS+=(--keep-pack-cache)
fi
if command -v onecat-studio >/dev/null 2>&1; then
  onecat-studio factory-reset "${RESET_ARGS[@]}"
else
  warn "onecat-studio CLI not found in PATH; skipping Studio reset."
fi

log "=== 3. Installing one-shot first-boot initialization service ==="
cat > /usr/local/sbin/onecat-oem-firstboot.sh <<'FIRSTBOOT_EOF'
#!/usr/bin/env bash
set -euo pipefail

# 1. Regenerate unique SSH host keys if absent
if ! compgen -G "/etc/ssh/ssh_host_*_key" >/dev/null; then
  ssh-keygen -A || true
  systemctl try-restart ssh sshd 2>/dev/null || true
fi

# 2. Assign unique hostname if still generic
CUR_HOST="$(hostname 2>/dev/null || true)"
if [[ -z "$CUR_HOST" || "$CUR_HOST" == "onecat-oem" || "$CUR_HOST" == "ubuntu" || "$CUR_HOST" == "localhost" ]]; then
  MAC_SUFFIX=""
  for addr in /sys/class/net/e*/address /sys/class/net/wl*/address /sys/class/net/*/address; do
    [[ -r "$addr" ]] || continue
    mac="$(cat "$addr" 2>/dev/null || true)"
    [[ -z "$mac" || "$mac" == "00:00:00:00:00:00" ]] && continue
    MAC_SUFFIX="$(tr -d ':' <<<"$mac" | tail -c 5)"
    break
  done
  if [[ -z "$MAC_SUFFIX" ]]; then
    MAC_SUFFIX="$(od -An -N2 -tx1 /dev/urandom | tr -d ' \n')"
  fi
  NEW_HOST="onecat-${MAC_SUFFIX}"
  hostnamectl set-hostname "$NEW_HOST" 2>/dev/null || echo "$NEW_HOST" > /etc/hostname
  if grep -q '^127\.0\.1\.1' /etc/hosts; then
    sed -i "s/^127\.0\.1\.1.*/127.0.1.1\t${NEW_HOST}/" /etc/hosts
  else
    echo -e "127.0.1.1\t${NEW_HOST}" >> /etc/hosts
  fi
fi

# 3. Expand root partition onto larger cloned disk if growpart is available
ROOT_SRC="$(findmnt -n -o SOURCE / 2>/dev/null || true)"
if [[ -n "$ROOT_SRC" && "$ROOT_SRC" == /dev/* ]] && command -v growpart >/dev/null 2>&1; then
  PARENT_DISK="$(lsblk -no pkname "$ROOT_SRC" 2>/dev/null | head -n1 || true)"
  PART_NUM="$(lsblk -no partn "$ROOT_SRC" 2>/dev/null | head -n1 || true)"
  if [[ -n "$PARENT_DISK" && -n "$PART_NUM" ]]; then
    growpart "/dev/${PARENT_DISK}" "$PART_NUM" 2>/dev/null || true
    resize2fs "$ROOT_SRC" 2>/dev/null || true
  fi
fi

# 4. Wait briefly for NVIDIA driver initialization, then rebind local GPUs & start Studio
if command -v nvidia-smi >/dev/null 2>&1; then
  for _ in $(seq 1 15); do
    nvidia-smi -L >/dev/null 2>&1 && break
    sleep 1
  done
fi
if command -v onecat-studio >/dev/null 2>&1; then
  onecat-studio rebind-gpus --mode all || true
fi
systemctl enable --now nvidia-persistenced.service 2>/dev/null || true
systemctl enable --now onecat-studio.service 2>/dev/null || true

# 5. Disable this one-shot unit after completing
systemctl disable onecat-oem-firstboot.service 2>/dev/null || true
FIRSTBOOT_EOF
chmod 0755 /usr/local/sbin/onecat-oem-firstboot.sh

cat > /etc/systemd/system/onecat-oem-firstboot.service <<'UNIT_EOF'
[Unit]
Description=1Cat Studio OEM First-Boot Initialization
After=local-fs.target network-online.target systemd-udevd.service
Before=onecat-studio.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/onecat-oem-firstboot.sh
RemainAfterExit=no

[Install]
WantedBy=multi-user.target
UNIT_EOF
systemctl daemon-reload
systemctl enable onecat-oem-firstboot.service

log "=== 4. Resetting machine-id, SSH host keys, hostname & factory traces ==="
# Truncate (do NOT delete) /etc/machine-id so systemd regenerates a unique ID on next boot
truncate -s 0 /etc/machine-id
if [[ -f /var/lib/dbus/machine-id && ! -L /var/lib/dbus/machine-id ]]; then
  truncate -s 0 /var/lib/dbus/machine-id
fi

# Remove SSH host keys (recreated uniquely by onecat-oem-firstboot.service)
rm -f /etc/ssh/ssh_host_*

# Set neutral placeholder hostname so firstboot assigns unique onecat-<mac4>
echo "onecat-oem" > /etc/hostname

# Clean shell histories & apt caches
rm -f /root/.bash_history /root/.zsh_history /home/*/.bash_history /home/*/.zsh_history 2>/dev/null || true
if [[ "$CLEAN_SSH_KEYS" -eq 1 ]]; then
  log "Removing factory authorized_keys from /root and /home/* ..."
  rm -f /root/.ssh/authorized_keys /home/*/.ssh/authorized_keys 2>/dev/null || true
else
  warn "Factory ~/.ssh/authorized_keys left untouched (pass --clean-ssh-keys before final customer disk cloning)."
fi
apt-get clean -qq 2>/dev/null || true
rm -rf /tmp/onecat-* /var/tmp/onecat-* 2>/dev/null || true
sync

log "OEM golden image sealing complete!"
if [[ "$POWEROFF" -eq 1 ]]; then
  log "Powering off cleanly for disk cloning..."
  systemctl poweroff
else
  log "System is ready. Shut down cleanly (sudo poweroff) before cloning this disk."
fi
