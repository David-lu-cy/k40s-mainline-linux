#!/bin/sh
set -eu
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/munch-kiosk}"
export LIBSEAT_BACKEND="${LIBSEAT_BACKEND:-seatd}"
export WLR_LIBINPUT_NO_DEVICES=1
export WLR_NO_HARDWARE_CURSORS=1
export WEBKIT_DISABLE_DMABUF_RENDERER="${MUNCH_WEBKIT_DISABLE_DMABUF:-1}"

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

# shellcheck disable=SC2016
INNER_CMD='
if command -v wlr-randr >/dev/null 2>&1; then
  (
    sleep 1
    OUT="$(wlr-randr 2>/dev/null | awk "/^[A-Za-z0-9-]+/{print \$1; exit}")"
    if [ -n "$OUT" ]; then
      MODE60="$(wlr-randr 2>/dev/null | awk "/px, 60\\.[0-9]+ Hz/{print \$1\"@\"\$3\"Hz\"; exit}")"
      if [ -n "$MODE60" ]; then
        wlr-randr --output "$OUT" --mode "$MODE60" --transform 90 2>/dev/null || wlr-randr --output "$OUT" --transform 90 2>/dev/null || true
      else
        wlr-randr --output "$OUT" --transform 90 2>/dev/null || true
      fi
    fi
    LAST_AWAKE="1"
    LAST_FLIP="0"
    while true; do
      if [ -r /run/munch-dashboard/state ]; then
        read -r AW FL WL < /run/munch-dashboard/state 2>/dev/null || true
        if [ -n "${OUT:-}" ] && [ -n "${FL:-}" ] && [ "$FL" != "$LAST_FLIP" ]; then
          TR="90"
          [ "$FL" = "1" ] && TR="270"
          wlr-randr --output "$OUT" --transform "$TR" 2>/dev/null || true
          LAST_FLIP="$FL"
        fi
        if [ "${WL:-1}" = "1" ] && [ -n "${OUT:-}" ] && [ -n "${AW:-}" ] && [ "$AW" != "$LAST_AWAKE" ]; then
          TR="90"
          [ "${LAST_FLIP:-0}" = "1" ] && TR="270"
          if [ "$AW" = "0" ]; then
            wlopm --off "*" 2>/dev/null || wlr-randr --output "$OUT" --off 2>/dev/null || true
          else
            if ! wlopm --on "*" 2>/dev/null; then
              if [ -n "${MODE60:-}" ]; then
                wlr-randr --output "$OUT" --on --mode "$MODE60" --transform "$TR" 2>/dev/null || wlr-randr --output "$OUT" --on --transform "$TR" 2>/dev/null || true
              else
                wlr-randr --output "$OUT" --on --transform "$TR" 2>/dev/null || true
              fi
            fi
          fi
          LAST_AWAKE="$AW"
        fi
      fi
      sleep 0.5
    done
  ) &
fi
KIOSK_URL="http://127.0.0.1:8090/?kiosk=1"
if command -v cog >/dev/null 2>&1; then
  cog --platform=wl "$KIOSK_URL" || cog --platform=wayland "$KIOSK_URL" || exec cog "$KIOSK_URL"
elif command -v chromium >/dev/null 2>&1; then
  exec chromium --kiosk --noerrdialogs --disable-infobars --ozone-platform=wayland "$KIOSK_URL"
fi
'

exec cage -s -- /bin/sh -c "$INNER_CMD"
