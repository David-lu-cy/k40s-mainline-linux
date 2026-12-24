#!/usr/bin/env bash
# Lean SDX55M 5G/4G Modem manager for Redmi K40S (munch)
# NV/IMEI partitions are locked hardware-read-only; runtime EFS syncs stay strictly in tmpfs RAM.
set -euo pipefail

CONF="/etc/munch-modem.conf"
APN="3GNET"
MTU="1400"
MUX_ID="8"
SIM_SLOT="auto"
SMS_WEBHOOK_URL=""
[[ -f "$CONF" ]] && source "$CONF"

ACTION="${1:-start}"
RUN_DIR="/run/munch-modem"
MODEM_MNT="$RUN_DIR/modem_part"
SDX_DIR="$MODEM_MNT/image/sdx55m"
PCI_DEV="0002:01:00.0"

link_on() {
  [[ -w "/sys/bus/pci/devices/$PCI_DEV/power/control" ]] && echo on > "/sys/bus/pci/devices/$PCI_DEV/power/control" 2>/dev/null || true
}

if [[ "$ACTION" == "stop" ]]; then
  pkill -f "munch-modem-daemon.py" 2>/dev/null || true
  pkill -f "munch-modem-v6-sms" 2>/dev/null || true
  pkill -f "/usr/local/sbin/sdx55-qmi connect" 2>/dev/null || true
  exit 0
fi

if [[ "$ACTION" == "poweroff" ]]; then
  # Only invoked by munch-modem-poweroff.service on host reboot/shutdown so SBL does not enter RAM-dump mode
  echo "[modem] Host reboot/shutdown: sending clean QMI SHUTTING_DOWN to SDX55M..."
  /usr/local/sbin/sdx55-qmi -t 2000 raw 2 0x2e 01:05 2>/dev/null || true
  sleep 2
  exit 0
fi

mkdir -p "$RUN_DIR/efs" "$MODEM_MNT" /var/lib/munch-modem /var/lib/tqftpserv \
  /usr/lib/firmware/qcom/sdx55m /usr/lib/firmware/qcom/sm8250/xiaomi/munch
chmod 755 "$RUN_DIR"
chmod 700 "$RUN_DIR/efs" /var/lib/tqftpserv
link_on

# Lock every calibration/EFS block device strictly read-only at kernel block layer
for p in mdm1m9kefs1 mdm1m9kefs2 mdm1m9kefs3 mdm1m9kefsc mdmddr modemst1 modemst2 fsg fsc persist modem_a; do
  dev="/dev/disk/by-partlabel/$p"
  [[ -b "$dev" ]] && blockdev --setro "$dev"
done

if ! mountpoint -q "$MODEM_MNT"; then
  mount -o ro /dev/disk/by-partlabel/modem_a "$MODEM_MNT"
fi

# Persist sbl1.mbn and carrier MCFG configs (modem_pr) on rootfs so early-boot BHI and TFTP v3 have zero race
if [[ ! -s /usr/lib/firmware/qcom/sdx55m/sbl1.mbn ]]; then
  cp -f "$SDX_DIR/sbl1.mbn" /usr/lib/firmware/qcom/sdx55m/sbl1.mbn
fi
if [[ -d "$MODEM_MNT/image/modem_pr" && ! -e /usr/lib/firmware/qcom/sm8250/xiaomi/munch/modem_pr ]]; then
  cp -a "$MODEM_MNT/image/modem_pr" /usr/lib/firmware/qcom/sm8250/xiaomi/munch/modem_pr
fi
ln -sfn /usr/lib/firmware/qcom/sm8250/xiaomi/munch/modem_pr /usr/lib/firmware/modem_pr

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

modprobe qrtr 2>/dev/null || true
modprobe qrtr_mhi 2>/dev/null || true
modprobe mhi_net 2>/dev/null || true
modprobe rmnet 2>/dev/null || true
modprobe mhi_pci_generic sdx55_flashless=1 2>/dev/null || true

# Ensure QRTR TFTP v3 server (service 4096 version 3) is up BEFORE Sahara finishes booting AMSS
if [[ -x /usr/local/sbin/tqftpserv-v3 ]] && ! pgrep -f "/usr/local/sbin/tqftpserv-v3" >/dev/null 2>&1; then
  /usr/local/sbin/tqftpserv-v3 -v 3 >/var/log/tqftpserv-v3.log 2>&1 &
  sleep 0.5
fi

if ! pgrep -f "/usr/local/sbin/sdx55-boot" >/dev/null 2>&1; then
  /usr/local/sbin/sdx55-boot -M -m "$RUN_DIR/images.map" -e "$RUN_DIR/efs" &
fi

wait_modem_qmi() {
  echo "[modem] Waiting up to 60s for SDX55M Sahara boot & EFS RAM channel..."
  for _ in $(seq 1 60); do
    link_on
    ls -d /sys/class/*/mhi_efs >/dev/null 2>&1 && break
    sleep 1
  done
  for _ in $(seq 1 30); do
    link_on
    /usr/local/sbin/sdx55-qmi -t 1500 lookup 2 >/dev/null 2>&1 && break
    sleep 1
  done
}

wait_modem_qmi
QRTR_NODE="$(/usr/local/sbin/sdx55-qmi -t 2000 lookup 2 2>/dev/null | awk 'NR==1{print $4}')"
QRTR_URI="qrtr://${QRTR_NODE:-3}"
echo "[modem] SDX55M QMI ready on $QRTR_URI; allowing 3s for TFTP v3 carrier MCFG load..."
sleep 3

# Auto-switch QMI UIM to SIM Slot 2 only if not already active on Logical Slot 1
if command -v qmicli >/dev/null 2>&1; then
  SLOT_OUT="$(qmicli -p -d "$QRTR_URI" --uim-get-slot-status 2>/dev/null || true)"
  SLOT2_ACTIVE=0
  if echo "$SLOT_OUT" | grep -A6 "Physical slot 2:" | grep -qi "Slot status: *'active'" && \
     echo "$SLOT_OUT" | grep -A6 "Physical slot 2:" | grep -qi "Logical slot: *'1'"; then
    SLOT2_ACTIVE=1
  fi
  if [[ "$SLOT2_ACTIVE" == "0" ]]; then
    if [[ "$SIM_SLOT" == "2" ]]; then
      echo "[modem] Switching Logical Slot 1 -> Physical Slot 2..."
      qmicli -p -d "$QRTR_URI" --uim-switch-slot=2 >/dev/null 2>&1 || true
      sleep 3
    elif [[ "$SIM_SLOT" == "auto" ]]; then
      if echo "$SLOT_OUT" | grep -A5 "Physical slot 1:" | grep -qi "absent" && \
         echo "$SLOT_OUT" | grep -A5 "Physical slot 2:" | grep -qi "present"; then
        echo "[modem] SIM detected in Physical Slot 2; switching Logical Slot 1 -> Physical Slot 2..."
        qmicli -p -d "$QRTR_URI" --uim-switch-slot=2 >/dev/null 2>&1 || true
        sleep 3
      fi
    fi
  else
    echo "[modem] Physical Slot 2 already active on Logical Slot 1; skipping UIM switch."
  fi

  for _ in $(seq 1 5); do
    CARD_ST="$(qmicli -p -d "$QRTR_URI" --uim-get-card-status 2>/dev/null || true)"
    echo "$CARD_ST" | grep -q "Application state: *'ready'" && break
    if echo "$CARD_ST" | grep -q "Primary GW: *session doesn't exist"; then
      AID="$(echo "$CARD_ST" | awk '/Application ID:/{getline; gsub(/[[:space:]]/,""); print; exit}')"
      if [[ -n "$AID" ]]; then
        echo "[modem] Activating Primary GW USIM provisioning session (AID=$AID)..."
        qmicli -p -d "$QRTR_URI" --uim-change-provisioning-session="slot=1,activate=yes,session-type=primary-gw-provisioning,aid=$AID" >/dev/null 2>&1 || true
        sleep 3
      fi
    fi
    sleep 1
  done
fi

PARENT_IF="mhi_hwip0"
for cand in mhi_hwip0 rmnet_mhi0 wwan0; do
  [[ -d "/sys/class/net/$cand" ]] && { PARENT_IF="$cand"; break; }
done
for f in /proc/sys/net/ipv4/conf/all/rp_filter /proc/sys/net/ipv4/conf/default/rp_filter "/proc/sys/net/ipv4/conf/$PARENT_IF/rp_filter"; do
  [[ -w "$f" ]] && echo 0 > "$f" 2>/dev/null || true
done
ip link set "$PARENT_IF" up || true
/usr/local/sbin/rmnetctl add "$PARENT_IF" rmnet_data0 "$MUX_ID" 1 2>/dev/null || true
/usr/local/sbin/rmnetctl add "$PARENT_IF" rmnet_data1 9 1 2>/dev/null || true
/usr/local/sbin/rmnetctl add "$PARENT_IF" rmnet_ims0 10 1 2>/dev/null || true
/usr/local/sbin/rmnetctl add "$PARENT_IF" rmnet_ims1 11 1 2>/dev/null || true
for ifc in rmnet_data0 rmnet_data1 rmnet_ims0 rmnet_ims1; do
  [[ -w "/proc/sys/net/ipv4/conf/$ifc/rp_filter" ]] && echo 0 > "/proc/sys/net/ipv4/conf/$ifc/rp_filter" 2>/dev/null || true
done
ip link set rmnet_data0 mtu "$MTU" up 2>/dev/null || true
ip link set rmnet_data1 mtu "$MTU" up 2>/dev/null || true

# Start unified IMSD (QRTR 770 v1) + IPv6 (mux 9) + WMS SMS daemon BEFORE going online
pkill -f "munch-modem-v6-sms" 2>/dev/null || true
if [[ -x /usr/local/sbin/munch-modem-daemon.py ]] && ! pgrep -f "/usr/local/sbin/munch-modem-daemon.py" >/dev/null 2>&1; then
  /usr/bin/python3 /usr/local/sbin/munch-modem-daemon.py --apn "$APN" --mtu "$MTU" >/var/log/munch-modem-daemon.log 2>&1 &
  sleep 1
fi

ensure_primary_dds() {
  for _ in $(seq 1 5); do
    CUR_DDS="$(/usr/local/sbin/sdx55-qmi -t 2000 raw 42 0x004f 2>/dev/null || true)"
    if echo "$CUR_DDS" | grep -q "10:01000000"; then
      echo "[modem] Dual-SIM DDS confirmed Primary (1)."
      return 0
    fi
    echo "[modem] Switching Dual-SIM Default Data Subscription -> Primary (1) (was: $CUR_DDS)"
    /usr/local/sbin/sdx55-qmi -t 3000 raw 42 0x004e 01:01000000 >/dev/null 2>&1 || true
    sleep 1
  done
}

ensure_primary_dds

echo "[modem] Putting SDX55M into ONLINE operating mode..."
for _ in $(seq 1 30); do
  link_on
  if /usr/local/sbin/sdx55-qmi -t 3000 online; then
    break
  fi
  sleep 2
done

ensure_primary_dds

echo "[modem] Waiting up to 45s for China Unicom cellular registration..."
for step in $(seq 1 45); do
  link_on
  NET_ST="$(/usr/local/sbin/sdx55-qmi -t 2000 network 2>/dev/null || true)"
  echo "[modem] network ($step/45): $NET_ST"
  [[ "$NET_ST" == registered* ]] && break
  if (( step % 10 == 0 )); then
    /usr/local/sbin/sdx55-qmi -t 3000 online >/dev/null 2>&1 || true
  fi
  sleep 1
done

# Point-to-point Raw-IP rmnet route (no L2 gateway nexthop needed; works with /32 masks)
HOOK="echo 0 > /proc/sys/net/ipv4/conf/rmnet_data0/rp_filter 2>/dev/null || true; ip link set rmnet_data0 mtu \${MTU:-$MTU} up; ip -4 addr flush dev rmnet_data0; ip -4 addr add \$IP/\$PREFIX dev rmnet_data0; ip -4 route replace default dev rmnet_data0 metric 400 mtu \${MTU:-$MTU}; { [ -n \"\$DNS1\" ] && echo \"nameserver \$DNS1\"; [ -n \"\$DNS2\" ] && echo \"nameserver \$DNS2\"; echo 'nameserver 223.5.5.5'; } > /etc/resolv.conf"

# Persistent connect loop so transient cellular drops never exit munch-modem.service or kill sdx55-boot (/dev/mhi_efs)
while true; do
  link_on
  /usr/local/sbin/sdx55-qmi -t 10000 connect -a "$APN" -e 4 -m "$MUX_ID" -H "$HOOK" || true
  echo "[modem] Data session ended; retrying in 5s while keeping sdx55-boot RAM EFS alive..."
  sleep 5
  ensure_primary_dds
  /usr/local/sbin/sdx55-qmi -t 3000 online >/dev/null 2>&1 || true
done
