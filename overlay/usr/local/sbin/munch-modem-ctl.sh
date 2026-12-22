#!/usr/bin/env bash
# Lean SDX55M 5G/4G Modem manager for Redmi K40S (munch)
# NV/IMEI partitions are locked hardware-read-only; runtime EFS syncs stay strictly in tmpfs RAM.
set -euo pipefail

CONF="/etc/munch-modem.conf"
APN="3gnet"
MTU="1400"
MUX_ID="8"
SIM_SLOT="auto"
SMS_WEBHOOK_URL=""
[[ -f "$CONF" ]] && source "$CONF"

ACTION="${1:-start}"
RUN_DIR="/run/munch-modem"
MODEM_MNT="$RUN_DIR/modem_part"
SDX_DIR="$MODEM_MNT/image/sdx55m"

if [[ "$ACTION" == "stop" ]]; then
  echo "[modem] Sending clean QMI power-down to SDX55M before stop/reboot..."
  /usr/local/sbin/sdx55-qmi -t 2000 raw 2 0x2e 01:05 2>/dev/null || true
  sleep 2
  pkill -f "/usr/local/sbin/sdx55-qmi connect" 2>/dev/null || true
  pkill -f "/usr/local/sbin/sdx55-boot" 2>/dev/null || true
  umount "$MODEM_MNT" 2>/dev/null || true
  exit 0
fi

mkdir -p "$RUN_DIR/efs" "$MODEM_MNT" /var/lib/munch-modem
chmod 700 "$RUN_DIR"

# Lock every calibration/EFS block device strictly read-only at kernel block layer
for p in mdm1m9kefs1 mdm1m9kefs2 mdm1m9kefs3 mdm1m9kefsc mdmddr modemst1 modemst2 fsg fsc persist modem_a; do
  dev="/dev/disk/by-partlabel/$p"
  [[ -b "$dev" ]] && blockdev --setro "$dev"
done

if ! mountpoint -q "$MODEM_MNT"; then
  mount -o ro /dev/disk/by-partlabel/modem_a "$MODEM_MNT"
fi

mkdir -p /lib/firmware/qcom/sdx55m
ln -sfn "$SDX_DIR/sbl1.mbn" /lib/firmware/qcom/sdx55m/sbl1.mbn

: > "$RUN_DIR/images.map"
for e in 6:apps.mbn 8:qdsp6sw.mbn 21:sbl1.mbn 23:aop.mbn 25:tz.mbn 29:acdb.mbn 33:hyp.mbn \
         34:mdmddr.mbn 36:multi_image_qti.mbn 37:multi_image.mbn 38:xbl_cfg.elf 40:apdp.mbn \
         41:devcfg.mbn 42:sec.elf; do
  f="$SDX_DIR/${e#*:}"
  [[ -f "$f" ]] || { echo "[modem] Missing $f" >&2; exit 1; }
  echo "${e%%:*} $f" >> "$RUN_DIR/images.map"
done
for e in 16:mdm1m9kefs1 17:mdm1m9kefs2 20:mdm1m9kefs3; do
  b="/dev/disk/by-partlabel/${e#*:}"
  [[ -b "$b" ]] || { echo "[modem] Missing $b" >&2; exit 1; }
  echo "${e%%:*} $b" >> "$RUN_DIR/images.map"
done

modprobe mhi_pci_generic sdx55_flashless=1 2>/dev/null || true
modprobe mhi_net 2>/dev/null || true
modprobe rmnet 2>/dev/null || true
modprobe qrtr 2>/dev/null || true

/usr/local/sbin/sdx55-boot -M -m "$RUN_DIR/images.map" -e "$RUN_DIR/efs" &
sleep 5

# Auto-switch QMI UIM to SIM Slot 2 if Slot 1 is empty (matches K40S China Unicom in Slot 2)
if command -v qmicli >/dev/null 2>&1; then
  if [[ "$SIM_SLOT" == "2" ]]; then
    qmicli -p -d qrtr://0 --uim-switch-slot=2 >/dev/null 2>&1 || true
  elif [[ "$SIM_SLOT" == "auto" ]]; then
    SLOT_OUT="$(qmicli -p -d qrtr://0 --uim-get-slot-status 2>/dev/null || true)"
    if echo "$SLOT_OUT" | grep -A4 "Physical slot 1:" | grep -qi "absent" && \
       echo "$SLOT_OUT" | grep -A4 "Physical slot 2:" | grep -qi "present"; then
      echo "[modem] SIM detected in Slot 2; switching UIM binding to Slot 2..."
      qmicli -p -d qrtr://0 --uim-switch-slot=2 >/dev/null 2>&1 || true
      sleep 2
    fi
  fi
fi

/usr/local/sbin/sdx55-qmi -t 8000 online || true
sleep 2

PARENT_IF="mhi_hwip0"
for cand in mhi_hwip0 rmnet_mhi0 wwan0; do
  [[ -d "/sys/class/net/$cand" ]] && { PARENT_IF="$cand"; break; }
done
ip link set "$PARENT_IF" up || true
/usr/local/sbin/rmnetctl add "$PARENT_IF" rmnet_data0 "$MUX_ID" 1 2>/dev/null || true

HOOK="ip link set rmnet_data0 mtu $MTU up; ip addr flush dev rmnet_data0; ip addr add \$IP/\$PREFIX dev rmnet_data0; ip route replace default via \$GW dev rmnet_data0 metric 600 mtu $MTU"
exec /usr/local/sbin/sdx55-qmi connect -a "$APN" -m "$MUX_ID" -H "$HOOK"
