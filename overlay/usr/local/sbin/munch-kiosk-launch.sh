#!/bin/sh
set -eu

sync_display() {
  sleep 1
  INFO="$(wlr-randr 2>/dev/null)" || return
  OUT="$(printf '%s\n' "$INFO" | awk '/^[A-Za-z0-9-]+/{print $1; exit}')"
  [ -n "$OUT" ] || return 0
  MODE60="$(printf '%s\n' "$INFO" | awk '/px, 60\.[0-9]+ Hz/{print $1"@"$3"Hz"; exit}')"
  if [ -n "$MODE60" ]; then
    wlr-randr --output "$OUT" --mode "$MODE60" --transform 90 2>/dev/null ||
      wlr-randr --output "$OUT" --transform 90 2>/dev/null || true
  else
    wlr-randr --output "$OUT" --transform 90 2>/dev/null || true
  fi
  LAST_AWAKE="1"
  LAST_FLIP="0"
  LAST_CHANGE="$(date +%s)"
  while sleep 0.5; do
    [ -r /run/munch-dashboard/state ] || continue
    read -r AW FL WL < /run/munch-dashboard/state || continue
    case "$AW:$FL:$WL" in [01]:[01]:[01]) ;; *) continue ;; esac
    [ "$WL" = "1" ] || AW="$LAST_AWAKE"
    [ "$AW" != "$LAST_AWAKE" ] || [ "$FL" != "$LAST_FLIP" ] || continue
    NOW="$(date +%s)"
    [ "$((NOW - LAST_CHANGE))" -ge 2 ] || continue

    TR=90
    [ "$FL" = "0" ] || TR=270
    if [ "$AW" = "0" ]; then
      # Defer any rotation while off. Apply it together with the next wake.
      [ "$AW" != "$LAST_AWAKE" ] || continue
      if wlopm --off "*" 2>/dev/null || wlr-randr --output "$OUT" --off 2>/dev/null; then
        LAST_AWAKE="$AW"
      fi
    elif [ "$AW" != "$LAST_AWAKE" ]; then
      if { [ "$FL" = "$LAST_FLIP" ] && wlopm --on "*" 2>/dev/null; } ||
         wlr-randr --output "$OUT" --on --transform "$TR" 2>/dev/null; then
        LAST_AWAKE="$AW"
        LAST_FLIP="$FL"
      fi
    elif wlr-randr --output "$OUT" --transform "$TR" 2>/dev/null; then
      LAST_FLIP="$FL"
    fi
    LAST_CHANGE="$(date +%s)"
  done
}

run_browser() {
  KIOSK_URL="http://127.0.0.1:8090/?kiosk=1"
  BROWSER="${MUNCH_KIOSK_BROWSER:-auto}"
  CHROME=""
  case "$BROWSER" in auto|chromium|cog) ;; *) echo "Invalid kiosk browser" >&2; exit 1 ;; esac
  if [ "$BROWSER" != "cog" ]; then
    if command -v chromium >/dev/null 2>&1; then
      CHROME=chromium
    elif command -v chromium-browser >/dev/null 2>&1; then
      CHROME=chromium-browser
    elif [ "$BROWSER" = "chromium" ]; then
      echo "Chromium unavailable" >&2
      exit 1
    fi
    if [ -n "$CHROME" ]; then
      set -- --user-data-dir="$XDG_RUNTIME_DIR/chromium" --kiosk --no-first-run \
        --no-default-browser-check --noerrdialogs --disable-infobars \
        --disable-session-crashed-bubble --disable-translate --overscroll-history-navigation=0 \
        --check-for-update-interval=31536000 --ozone-platform=wayland \
        --enable-features=UseOzonePlatform --autoplay-policy=no-user-gesture-required
      if [ -e /dev/dri/renderD128 ]; then
        set -- "$@" --ignore-gpu-blocklist --enable-gpu-rasterization --enable-zero-copy \
          --disable-gpu-driver-bug-workarounds
      else
        set -- "$@" --disable-gpu
      fi
      exec "$CHROME" "$@" "$KIOSK_URL"
    fi
  fi
  if command -v cog >/dev/null 2>&1; then
    if [ -e /dev/dri/renderD128 ]; then
      export WEBKIT_DISABLE_DMABUF_RENDERER="${MUNCH_WEBKIT_DISABLE_DMABUF:-0}"
    else
      export WEBKIT_DISABLE_DMABUF_RENDERER=1
    fi
    cog --platform=wl "$KIOSK_URL" || {
      sleep 2
      cog --platform=wayland "$KIOSK_URL" || { sleep 2; cog "$KIOSK_URL" || true; }
    }
    sleep 2
    exit 1
  fi
  echo "No kiosk browser available" >&2
  exit 1
}

if [ "${1:-}" = "--wayland" ]; then
  if command -v wlr-randr >/dev/null 2>&1; then
    sync_display &
  fi
  run_browser
fi

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/munch-kiosk}"
export LIBSEAT_BACKEND="${LIBSEAT_BACKEND:-seatd}"
if [ "${MUNCH_KIOSK_NO_INPUT:-0}" = "1" ]; then
  export WLR_LIBINPUT_NO_DEVICES=1
else
  unset WLR_LIBINPUT_NO_DEVICES
fi
export WLR_NO_HARDWARE_CURSORS=1

# Wait up to 12s for Adreno 650 hardware render node (after msm replaces simpledrm)
i=0
while [ "$i" -lt 12 ]; do
  [ -e /dev/dri/renderD128 ] && break
  i=$((i + 1))
  sleep 1
done
if [ ! -e /dev/dri/renderD128 ]; then
  export WLR_RENDERER=pixman
  export LIBGL_ALWAYS_SOFTWARE=1
  export WEBKIT_DISABLE_COMPOSITING_MODE=1
fi

# Wait up to 15s for local dashboard HTTP server (:8090)
j=0
while [ "$j" -lt 30 ]; do
  curl -sf http://127.0.0.1:8090/ > /dev/null 2>&1 && break
  j=$((j + 1))
  sleep 0.5
done

exec cage -s -- /bin/sh "$0" --wayland
