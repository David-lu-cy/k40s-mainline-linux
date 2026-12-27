#!/bin/sh
set -eu

ETC_DIR="/etc/munch-desktop"
PASS_FILE="$ETC_DIR/vnc-password"
RSA_KEY="$ETC_DIR/rsa_key.pem"
TLS_KEY="$ETC_DIR/tls_key.pem"
TLS_CERT="$ETC_DIR/tls_cert.pem"

set_headless_mode() {
  target_mode="$1"
  command -v wlr-randr >/dev/null 2>&1 || return 0
  out="$(wlr-randr 2>/dev/null | awk '/^(HEADLESS|NOOP)-/{print $1; exit}')"
  [ -n "$out" ] || return 0
  wlr-randr --output "$out" --custom-mode "$target_mode" 2>/dev/null || \
    wlr-randr --output "$out" --custom-mode "${target_mode%@*}" 2>/dev/null || true
}

case "${1:-}" in
  --init)
    DESK_GRP="${MUNCH_DESKTOP_GROUP:-linux}"
    getent group "$DESK_GRP" >/dev/null 2>&1 || DESK_GRP="root"
    install -d -m 0750 -o root -g "$DESK_GRP" "$ETC_DIR"
    if [ ! -s "$PASS_FILE" ]; then
      head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$PASS_FILE"
      printf '\n' >> "$PASS_FILE"
    fi
    chown "root:$DESK_GRP" "$PASS_FILE"
    chmod 0640 "$PASS_FILE"

    if [ ! -s "$RSA_KEY" ]; then
      rm -f "$RSA_KEY" "${RSA_KEY}.pub"
      ssh-keygen -q -m PEM -t rsa -b 2048 -N "" -f "$RSA_KEY"
      rm -f "${RSA_KEY}.pub"
    fi
    chown "root:$DESK_GRP" "$RSA_KEY"
    chmod 0640 "$RSA_KEY"

    if [ ! -s "$TLS_KEY" ] || [ ! -s "$TLS_CERT" ]; then
      rm -f "$TLS_KEY" "$TLS_CERT"
      openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -sha256 \
        -days 3650 -nodes -keyout "$TLS_KEY" -out "$TLS_CERT" \
        -subj "/CN=munch-wayland-desktop" >/dev/null 2>&1
    fi
    chown "root:$DESK_GRP" "$TLS_KEY" "$TLS_CERT"
    chmod 0640 "$TLS_KEY"
    chmod 0644 "$TLS_CERT"
    exit 0
    ;;

  --set-mode)
    set_headless_mode "${2:-1920x1080@60Hz}"
    exit 0
    ;;

  --session)
    set_headless_mode "${MUNCH_DESKTOP_MODE:-1920x1080@60Hz}"
    if command -v waybar >/dev/null 2>&1; then
      waybar >/dev/null 2>&1 &
    fi
    exec wayvnc -C "${MUNCH_WAYVNC_CFG:?Missing MUNCH_WAYVNC_CFG}" -S "${XDG_RUNTIME_DIR:-/run/munch-desktop}/wayvnc-ctl.sock"
    ;;
esac

export HOME="${HOME:-/home/linux}"
export USER="${USER:-linux}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/munch-desktop}"
export XDG_SESSION_TYPE=wayland
export XDG_CURRENT_DESKTOP=labwc:wlroots
export WLR_BACKENDS=headless
export WLR_LIBINPUT_NO_DEVICES=1
export WLR_NO_HARDWARE_CURSORS=1
export WLR_RENDERER="${MUNCH_DESKTOP_RENDERER:-pixman}"

if [ ! -e /dev/dri/renderD128 ]; then
  export LIBGL_ALWAYS_SOFTWARE=1
fi

DEFAULT_ADDR="0.0.0.0"
if [ -d /proc/sys/net/ipv6 ] && [ "$(cat /proc/sys/net/ipv6/bindv6only 2>/dev/null || echo 0)" = "0" ]; then
  DEFAULT_ADDR="::"
fi

ADDR="${MUNCH_DESKTOP_ADDRESS:-$DEFAULT_ADDR}"
PORT="${MUNCH_DESKTOP_PORT:-5900}"
VNC_USER="${MUNCH_DESKTOP_USER:-$USER}"
AUTH="${MUNCH_DESKTOP_AUTH:-1}"
export MUNCH_DESKTOP_MODE="${MUNCH_DESKTOP_MODE:-1920x1080@60Hz}"

if [ "$AUTH" = "0" ] && [ "$ADDR" != "127.0.0.1" ] && [ "$ADDR" != "::1" ] && [ "$ADDR" != "localhost" ]; then
  echo "WARN: MUNCH_DESKTOP_AUTH=0 is restricted to loopback; clamping address to 127.0.0.1" >&2
  ADDR="127.0.0.1"
fi

export MUNCH_WAYVNC_CFG="$XDG_RUNTIME_DIR/wayvnc.conf"
(
  umask 077
  if [ "$AUTH" = "0" ]; then
    printf 'address=%s\nport=%s\nenable_auth=false\n' "$ADDR" "$PORT" > "$MUNCH_WAYVNC_CFG"
  else
    PASS="$(tr -d '\r\n' < "$PASS_FILE")"
    cat > "$MUNCH_WAYVNC_CFG" <<EOF
use_relative_paths=false
address=$ADDR
port=$PORT
enable_auth=true
enable_pam=false
username=$VNC_USER
password=$PASS
private_key_file=$TLS_KEY
certificate_file=$TLS_CERT
rsa_private_key_file=$RSA_KEY
EOF
  fi
)

LABWC_CFG_DIR="$ETC_DIR/labwc"
if [ -d "$HOME" ] && [ -w "$HOME" ]; then
  USER_LABWC_DIR="$HOME/.config/labwc"
  mkdir -p "$USER_LABWC_DIR"
  for f in menu.xml rc.xml; do
    if [ -r "$ETC_DIR/labwc/$f" ] && [ ! -e "$USER_LABWC_DIR/$f" ]; then
      cp "$ETC_DIR/labwc/$f" "$USER_LABWC_DIR/$f"
    fi
  done
  LABWC_CFG_DIR="$USER_LABWC_DIR"
fi

if command -v dbus-run-session >/dev/null 2>&1; then
  exec dbus-run-session -- labwc -C "$LABWC_CFG_DIR" -S "/usr/local/sbin/munch-desktop-launch.sh --session"
fi
exec labwc -C "$LABWC_CFG_DIR" -S "/usr/local/sbin/munch-desktop-launch.sh --session"
