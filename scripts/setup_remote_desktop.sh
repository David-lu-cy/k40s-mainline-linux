#!/usr/bin/env bash
# One-click installer & remote deployer for headless Wayland remote desktop (labwc + wayvnc)
# on an already-running Redmi K40S Debian 13 device or Debian 13 (trixie) cloud host.
#
# Usage:
#   From host PC over SSH: ./scripts/setup_remote_desktop.sh --remote linux@172.16.42.1 [options]
#   Directly on Debian 13: sudo ./scripts/setup_remote_desktop.sh [options]
#
# Options:
#   --remote <user@host>   Push overlay files via SSH and install on target host
#   --password <secret>    Set explicit VNC password (default: keep existing or generate random)
#   --mode <WxH[@Hz]>      Set virtual screen mode (default: 1920x1080@60Hz)
#   --local-only           Bind wayvnc strictly to 127.0.0.1 (SSH tunnel only)
#   --no-auth-local        Bind to 127.0.0.1 without VeNCrypt auth (for macOS vnc:// via SSH tunnel)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

REMOTE_TARGET=""
VNC_PASSWORD=""
DESKTOP_MODE="1920x1080@60Hz"
LOCAL_ONLY="0"
NO_AUTH_LOCAL="0"

usage() {
  sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
}

FORWARD_ARGS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --remote)
      REMOTE_TARGET="${2:?Missing value for --remote (e.g. linux@172.16.42.1)}"
      shift 2
      ;;
    --password)
      VNC_PASSWORD="${2:?Missing value for --password}"
      FORWARD_ARGS+=(--password "$VNC_PASSWORD")
      shift 2
      ;;
    --mode)
      DESKTOP_MODE="${2:?Missing value for --mode}"
      FORWARD_ARGS+=(--mode "$DESKTOP_MODE")
      shift 2
      ;;
    --local-only)
      LOCAL_ONLY="1"
      FORWARD_ARGS+=(--local-only)
      shift
      ;;
    --no-auth-local)
      LOCAL_ONLY="1"
      NO_AUTH_LOCAL="1"
      FORWARD_ARGS+=(--no-auth-local)
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -n "$REMOTE_TARGET" ]]; then
  REMOTE_CMD="set -euo pipefail; TMPD=\$(mktemp -d /tmp/munch-rdp.XXXXXX); trap 'rm -rf \"\$TMPD\"' EXIT; tar -xzf - -C \"\$TMPD\"; sudo bash \"\$TMPD/scripts/setup_remote_desktop.sh\""
  if (( ${#FORWARD_ARGS[@]} > 0 )); then
    for arg in "${FORWARD_ARGS[@]}"; do
      REMOTE_CMD+=" $(printf '%q' "$arg")"
    done
  fi
  echo "==> Pushing headless Wayland remote desktop bundle to $REMOTE_TARGET..."
  # shellcheck disable=SC2029
  tar -C "$REPO_ROOT" -czf - \
    scripts/setup_remote_desktop.sh \
    overlay/etc/systemd/system/munch-desktop.service \
    overlay/etc/munch-desktop \
    overlay/usr/local/bin/munch-desktop-ctl \
    overlay/usr/local/sbin/munch-desktop-bar.py \
    overlay/usr/local/sbin/munch-desktop-launch.sh \
    | ssh "$REMOTE_TARGET" "$REMOTE_CMD"
  exit 0
fi

if [[ "$(id -u)" -ne 0 ]]; then
  echo "ERROR: Please run as root (sudo $0) or pass --remote <user@host>." >&2
  exit 1
fi

DESKTOP_USER="linux"
if ! id -u "$DESKTOP_USER" >/dev/null 2>&1; then
  if [[ -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]] && id -u "$SUDO_USER" >/dev/null 2>&1; then
    DESKTOP_USER="$SUDO_USER"
  else
    useradd -m -s /bin/bash -G sudo,adm,video,render,audio,plugdev "$DESKTOP_USER"
  fi
fi
DESKTOP_GROUP="$(id -gn "$DESKTOP_USER")"
DESKTOP_HOME="$(getent passwd "$DESKTOP_USER" | cut -d: -f6)"

echo "==> Installing Debian 13 Wayland remote desktop packages (labwc + wayvnc)..."
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
  labwc wayvnc foot waybar fuzzel wl-clipboard dbus-daemon openssl \
  python3 iproute2 openssh-client util-linux diffutils btop \
  wlr-randr fonts-noto-cjk xdg-utils libgl1-mesa-dri libegl-mesa0

if [[ -d "$REPO_ROOT/overlay/etc/munch-desktop" ]]; then
  echo "==> Installing service unit, launcher, and labwc config from repository overlay..."
  install -D -m 0644 "$REPO_ROOT/overlay/etc/systemd/system/munch-desktop.service" /etc/systemd/system/munch-desktop.service
  install -D -m 0755 "$REPO_ROOT/overlay/usr/local/sbin/munch-desktop-launch.sh" /usr/local/sbin/munch-desktop-launch.sh
  install -D -m 0755 "$REPO_ROOT/overlay/usr/local/bin/munch-desktop-ctl" /usr/local/bin/munch-desktop-ctl
  install -D -m 0755 "$REPO_ROOT/overlay/usr/local/sbin/munch-desktop-bar.py" /usr/local/sbin/munch-desktop-bar.py
  install -d -m 0750 -o root -g "$DESKTOP_GROUP" /etc/munch-desktop/{labwc,waybar}
  install -m 0644 "$REPO_ROOT/overlay/etc/munch-desktop/waybar/"{config.jsonc,style.css} /etc/munch-desktop/waybar/
  install -m 0755 "$REPO_ROOT/overlay/etc/munch-desktop/labwc/autostart" /etc/munch-desktop/labwc/autostart
  install -m 0644 "$REPO_ROOT/overlay/etc/munch-desktop/labwc/menu.xml" /etc/munch-desktop/labwc/menu.xml
  install -m 0644 "$REPO_ROOT/overlay/etc/munch-desktop/labwc/rc.xml" /etc/munch-desktop/labwc/rc.xml
elif [[ ! -x /usr/local/sbin/munch-desktop-launch.sh ]]; then
  echo "ERROR: overlay files not found alongside script; run from repository checkout or with --remote." >&2
  exit 1
fi

if [[ "$DESKTOP_USER" != "linux" ]]; then
  install -d -m 0755 /etc/systemd/system/munch-desktop.service.d
  cat > /etc/systemd/system/munch-desktop.service.d/override.conf <<EOF
[Service]
User=$DESKTOP_USER
Group=$DESKTOP_GROUP
WorkingDirectory=$DESKTOP_HOME
Environment=HOME=$DESKTOP_HOME
Environment=USER=$DESKTOP_USER
EOF
fi

ENV_FILE="/etc/default/munch-desktop"
{
  printf 'MUNCH_DESKTOP_USER=%s\n' "$DESKTOP_USER"
  printf 'MUNCH_DESKTOP_GROUP=%s\n' "$DESKTOP_GROUP"
  printf 'MUNCH_DESKTOP_MODE=%s\n' "$DESKTOP_MODE"
  if [[ "$LOCAL_ONLY" == "1" ]]; then
    printf 'MUNCH_DESKTOP_ADDRESS=127.0.0.1\n'
  fi
  if [[ "$NO_AUTH_LOCAL" == "1" ]]; then
    printf 'MUNCH_DESKTOP_AUTH=0\n'
  fi
} > "$ENV_FILE"
chmod 0640 "$ENV_FILE"
chown "root:$DESKTOP_GROUP" "$ENV_FILE"

MUNCH_DESKTOP_GROUP="$DESKTOP_GROUP" /usr/local/sbin/munch-desktop-launch.sh --init
if [[ -n "$VNC_PASSWORD" ]]; then
  printf '%s\n' "$VNC_PASSWORD" > /etc/munch-desktop/vnc-password
  chown "root:$DESKTOP_GROUP" /etc/munch-desktop/vnc-password
  chmod 0640 /etc/munch-desktop/vnc-password
fi

# Safely permit VNC (:5900) over Tailscale / WireGuard in existing nftables ruleset without exposing Wi-Fi or 5G
if [[ -f /etc/nftables.conf ]] && grep -q 'iifname "usb0" accept' /etc/nftables.conf && ! grep -q 'tailscale0' /etc/nftables.conf; then
  TMP_NFT="$(mktemp)"
  awk '
    /iifname "usb0" accept/ {
      print
      print "    iifname \"tailscale0\" tcp dport { 22, 5900, 8090 } accept"
      print "    iifname \"wg*\" tcp dport { 22, 5900, 8090 } accept"
      next
    }
    { print }
  ' /etc/nftables.conf > "$TMP_NFT"
  if command -v nft >/dev/null 2>&1 && nft -c -f "$TMP_NFT" >/dev/null 2>&1; then
    install -m 0644 "$TMP_NFT" /etc/nftables.conf
    if systemctl is-active --quiet nftables.service; then
      systemctl reload nftables.service || systemctl restart nftables.service
    fi
  fi
  rm -f "$TMP_NFT"
fi

systemctl daemon-reload
systemctl enable --now munch-desktop.service
systemctl restart munch-desktop.service

FINAL_PASS="$(tr -d '\r\n' < /etc/munch-desktop/vnc-password)"
echo ""
echo "==> Headless Wayland Remote Desktop (labwc + wayvnc) is active!"
echo "    Service  : munch-desktop.service (port 5900, virtual output $DESKTOP_MODE)"
echo "    Username : $DESKTOP_USER"
if [[ "$NO_AUTH_LOCAL" == "1" ]]; then
  echo "    Auth     : disabled (bound strictly to 127.0.0.1)"
else
  echo "    Password : $FINAL_PASS  (stored in /etc/munch-desktop/vnc-password)"
fi
echo "    Access   : SSH tunnel  -> ssh -L 5900:127.0.0.1:5900 ${DESKTOP_USER}@<host-ip>  then connect VNC to 127.0.0.1:5900"
if [[ "$LOCAL_ONLY" != "1" ]]; then
  echo "               USB / VPN   -> direct VNC (TigerVNC / Remmina / RealVNC) to 172.16.42.1:5900 or Tailscale IP:5900"
fi
