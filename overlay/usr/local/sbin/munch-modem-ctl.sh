#!/usr/bin/env bash
# Lean SDX55M 5G/4G Modem lifecycle controller for Redmi K40S (munch)
# NV/IMEI partitions are locked hardware-read-only; runtime EFS syncs stay strictly in tmpfs RAM.
set -euo pipefail

CONF="/etc/munch-modem.conf"
APN="auto"
MTU="1400"
MUX_ID="8"
SIM_SLOT="auto"
FALLBACK_DNS=""
PCIE_RUNTIME_PM="auto"
SMS_WEBHOOK_URL=""
# shellcheck source=/dev/null
[[ -f "$CONF" ]] && source "$CONF"
export SMS_WEBHOOK_URL

ACTION="${1:-bearer-loop}"
RUN_DIR="/run/munch-modem"
MODEM_MNT="$RUN_DIR/modem_part"
SDX_DIR="$MODEM_MNT/image/sdx55m"
PCI_DEV="0002:01:00.0"

set_pcie_pm() {
  local mode="$1"
  if [[ -w "/sys/bus/pci/devices/$PCI_DEV/power/control" ]]; then
    echo "$mode" > "/sys/bus/pci/devices/$PCI_DEV/power/control" 2>/dev/null || true
  fi
}

write_status() {
  local reg="$1" summary="$2" apn_val="${3:-}"
  mkdir -p "$RUN_DIR"
  printf '{"registered": %s, "summary": "%s", "apn": "%s"}\n' "$reg" "$summary" "$apn_val" > "$RUN_DIR/status.json.tmp"
  chmod 0644 "$RUN_DIR/status.json.tmp"
  mv -f "$RUN_DIR/status.json.tmp" "$RUN_DIR/status.json"
}

resolve_apn_for_plmn() {
  local net_line="$1"
  if [[ -n "$APN" && "${APN,,}" != "auto" ]]; then
    echo "$APN"
    return 0
  fi
  if [[ "$net_line" =~ 460-(00|02|04|07|08|0)([^0-9]|$) ]]; then
    echo "cmnet"
  elif [[ "$net_line" =~ 460-(01|06|09|1|6|9)([^0-9]|$) ]]; then
    echo "3gnet"
  elif [[ "$net_line" =~ 460-(03|05|11|3|5)([^0-9]|$) ]]; then
    echo "ctnet"
  elif [[ "$net_line" =~ 460-15([^0-9]|$) ]]; then
    echo "cbnet"
  else
    echo "3gnet"
  fi
}

ensure_primary_dds() {
  for _ in $(seq 1 5); do
    CUR_DDS="$(/usr/local/sbin/sdx55-qmi -t 2000 raw 42 0x004f 2>/dev/null || true)"
    if grep -q "10:01000000" <<< "$CUR_DDS"; then
      return 0
    fi
    echo "[modem] Switching Dual-SIM Default Data Subscription -> Primary (1)"
    /usr/local/sbin/sdx55-qmi -t 3000 raw 42 0x004e 01:01000000 >/dev/null 2>&1 || true
    sleep 1
  done
}

setup_sim_and_net() {
  set_pcie_pm on
  echo "[modem] Waiting up to 60s for SDX55M Sahara boot & EFS RAM channel..."
  for _ in $(seq 1 60); do
    compgen -G "/sys/class/*/mhi_efs" >/dev/null && break
    sleep 1
  done
  for _ in $(seq 1 30); do
    /usr/local/sbin/sdx55-qmi -t 1500 lookup 2 >/dev/null 2>&1 && break
    sleep 1
  done
  if ! /usr/local/sbin/sdx55-qmi -t 2000 lookup 2 >/dev/null 2>&1; then
    echo "[modem] SDX55M QMI DMS did not come up in time." >&2
    exit 1
  fi

  QRTR_NODE="$(/usr/local/sbin/sdx55-qmi -t 2000 lookup 2 2>/dev/null | awk 'NR==1{print $4}')"
  QRTR_URI="qrtr://${QRTR_NODE:-3}"
  echo "[modem] SDX55M QMI ready on $QRTR_URI; polling UIM slot status (up to 12s)..."
  sleep 3

  if command -v qmicli >/dev/null 2>&1; then
    SLOT_OUT=""
    for _ in $(seq 1 6); do
      SLOT_OUT="$(qmicli -p -d "$QRTR_URI" --uim-get-slot-status 2>/dev/null || true)"
      if grep -qiE "Card status:[[:space:]]*'?present'?" <<< "$SLOT_OUT"; then
        break
      fi
      sleep 2
    done
    if [[ -n "$SLOT_OUT" ]] && ! grep -qiE "Card status:[[:space:]]*'?present'?" <<< "$SLOT_OUT"; then
      echo "[modem] No SIM card detected in any physical slot; entering idle standby (exit 2)."
      write_status "false" "未插 SIM 卡 (待机)"
      set_pcie_pm "$PCIE_RUNTIME_PM"
      exit 2
    fi

    SLOT2_ACTIVE=0
    if grep -qiE "Slot status:[[:space:]]*'?active'?" < <(grep -A6 "Physical slot 2:" <<< "$SLOT_OUT") && \
       grep -qiE "Logical slot:[[:space:]]*'?1'?" < <(grep -A6 "Physical slot 2:" <<< "$SLOT_OUT"); then
      SLOT2_ACTIVE=1
    fi
    if [[ "$SLOT2_ACTIVE" == "0" ]]; then
      if [[ "$SIM_SLOT" == "2" ]] || { [[ "$SIM_SLOT" == "auto" ]] && \
         grep -qi "absent" < <(grep -A5 "Physical slot 1:" <<< "$SLOT_OUT") && \
         grep -qi "present" < <(grep -A5 "Physical slot 2:" <<< "$SLOT_OUT"); }; then
        echo "[modem] Switching Logical Slot 1 -> Physical Slot 2..."
        qmicli -p -d "$QRTR_URI" --uim-switch-slot=2 >/dev/null 2>&1 || true
        sleep 3
      fi
    fi

    for _ in $(seq 1 8); do
      CARD_ST="$(qmicli -p -d "$QRTR_URI" --uim-get-card-status 2>/dev/null || true)"
      grep -qiE "Application state:[[:space:]]*'?ready'?" <<< "$CARD_ST" && break
      if grep -q "Primary GW: *session doesn't exist" <<< "$CARD_ST"; then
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
    if [[ -w "$f" ]]; then
      echo 0 > "$f" 2>/dev/null || true
    fi
  done
  ip link set "$PARENT_IF" up || true
  /usr/local/sbin/rmnetctl add "$PARENT_IF" rmnet_data0 "$MUX_ID" 1 2>/dev/null || true
  /usr/local/sbin/rmnetctl add "$PARENT_IF" rmnet_data1 9 1 2>/dev/null || true
  /usr/local/sbin/rmnetctl add "$PARENT_IF" rmnet_ims0 10 1 2>/dev/null || true
  /usr/local/sbin/rmnetctl add "$PARENT_IF" rmnet_ims1 11 1 2>/dev/null || true
  for ifc in rmnet_data0 rmnet_data1 rmnet_ims0 rmnet_ims1; do
    if [[ -w "/proc/sys/net/ipv4/conf/$ifc/rp_filter" ]]; then
      echo 0 > "/proc/sys/net/ipv4/conf/$ifc/rp_filter" 2>/dev/null || true
    fi
  done
  # Distribute rmnet & MHI packet softirqs across Cortex-A55 efficiency cores (cpu0-3 = 0x0f)
  for rq in /sys/class/net/"$PARENT_IF"/queues/rx-*/rps_cpus /sys/class/net/rmnet_data0/queues/rx-*/rps_cpus; do
    if [[ -w "$rq" ]]; then
      echo 0f > "$rq" 2>/dev/null || true
    fi
  done
  ip link set rmnet_data0 mtu "$MTU" up 2>/dev/null || true
  ip link set rmnet_data1 mtu "$MTU" up 2>/dev/null || true

  ensure_primary_dds
  echo "[modem] Putting SDX55M into ONLINE operating mode..."
  for _ in $(seq 1 30); do
    if /usr/local/sbin/sdx55-qmi -t 3000 online; then
      break
    fi
    sleep 2
  done
  ensure_primary_dds

  NET_ST=""
  echo "[modem] Waiting up to 45s for cellular network registration..."
  for step in $(seq 1 45); do
    NET_ST="$(/usr/local/sbin/sdx55-qmi -t 2000 network 2>/dev/null || true)"
    echo "[modem] network ($step/45): $NET_ST"
    [[ "$NET_ST" == registered* ]] && break
    if (( step % 10 == 0 )); then
      /usr/local/sbin/sdx55-qmi -t 3000 online >/dev/null 2>&1 || true
    fi
    sleep 1
  done

  RESOLVED_APN="$(resolve_apn_for_plmn "$NET_ST")"
  printf 'RESOLVED_APN="%s"\n' "$RESOLVED_APN" > "$RUN_DIR/resolved.env"
  echo "[modem] Resolved carrier APN=$RESOLVED_APN; applying PCIe runtime PM policy ($PCIE_RUNTIME_PM)"
  set_pcie_pm "$PCIE_RUNTIME_PM"
}

run_bearer_loop() {
  RESOLVED_APN=""
  # shellcheck source=/dev/null
  [[ -f "$RUN_DIR/resolved.env" ]] && source "$RUN_DIR/resolved.env"
  if [[ -z "$RESOLVED_APN" ]]; then
    NET_ST="$(/usr/local/sbin/sdx55-qmi -t 2000 network 2>/dev/null || true)"
    RESOLVED_APN="$(resolve_apn_for_plmn "$NET_ST")"
  fi
  local bearer_pid=""
  trap 'if [[ -n "$bearer_pid" ]]; then kill -TERM "$bearer_pid" 2>/dev/null || true; fi' USR1
  while true; do
    /usr/local/sbin/sdx55-qmi -t 10000 connect -a "$RESOLVED_APN" -e 4 -m "$MUX_ID" -H "/usr/local/sbin/munch-modem-ctl.sh on-connect" &
    bearer_pid=$!
    # A reload interrupts wait before the signalled client has finished.
    wait "$bearer_pid" || wait "$bearer_pid" 2>/dev/null || true
    bearer_pid=""
    echo "[modem] Data session ended; retrying in 5s..."
    sleep 5
    ensure_primary_dds
    /usr/local/sbin/sdx55-qmi -t 3000 online >/dev/null 2>&1 || true
  done
}

case "$ACTION" in
  poweroff)
    # Only invoked by munch-modem-poweroff.service on host reboot/shutdown so SBL does not enter RAM-dump mode
    echo "[modem] Host reboot/shutdown: sending clean QMI SHUTTING_DOWN to SDX55M..."
    set_pcie_pm on
    /usr/local/sbin/sdx55-qmi -t 2000 raw 2 0x2e 01:05 2>/dev/null || true
    sleep 2
    exit 0
    ;;

  prepare)
    rm -rf "$RUN_DIR/efs"
    mkdir -p "$RUN_DIR/efs" "$MODEM_MNT" /var/lib/munch-modem /var/lib/tqftpserv \
      /usr/lib/firmware/qcom/sdx55m /usr/lib/firmware/qcom/sm8250/xiaomi/munch
    chmod 0755 "$RUN_DIR"
    chmod 0700 "$RUN_DIR/efs" /var/lib/tqftpserv
    if getent group munch-dash >/dev/null 2>&1; then
      chgrp munch-dash /var/lib/munch-modem
      chmod 0750 /var/lib/munch-modem
    else
      chmod 0700 /var/lib/munch-modem
    fi

    # Force PCIe awake only during cold Sahara handshake
    set_pcie_pm on

    # Lock every calibration/EFS block device strictly read-only at kernel block layer
    for p in mdm1m9kefs1 mdm1m9kefs2 mdm1m9kefs3 mdm1m9kefsc mdmddr modemst1 modemst2 fsg fsc persist modem_a; do
      dev="/dev/disk/by-partlabel/$p"
      [[ -b "$dev" ]] && blockdev --setro "$dev"
    done

    if [[ ! -b /dev/disk/by-partlabel/modem_a ]]; then
      echo "[modem] /dev/disk/by-partlabel/modem_a missing; exiting cleanly without retry loop." >&2
      write_status "false" "缺少 modem_a 分区"
      exit 2
    fi
    if ! mountpoint -q "$MODEM_MNT"; then
      mount -o ro /dev/disk/by-partlabel/modem_a "$MODEM_MNT"
    fi

    if [[ ! -s /usr/lib/firmware/qcom/sdx55m/sbl1.mbn && -f "$SDX_DIR/sbl1.mbn" ]]; then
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
      if [[ ! -f "$f" ]]; then
        echo "[modem] Missing firmware image $f; aborting without restart loop." >&2
        write_status "false" "缺少基带固件 ${e#*:}"
        exit 2
      fi
      echo "${e%%:*} $f" >> "$RUN_DIR/images.map"
    done
    for e in 16:mdm1m9kefs1 17:mdm1m9kefs2 20:mdm1m9kefs3; do
      b="/dev/disk/by-partlabel/${e#*:}"
      if [[ ! -b "$b" ]]; then
        echo "[modem] Missing EFS partition $b; aborting without restart loop." >&2
        write_status "false" "缺少基带分区 ${e#*:}"
        exit 2
      fi
      echo "${e%%:*} $b" >> "$RUN_DIR/images.map"
    done

    for mod in qrtr qrtr_mhi mhi_net rmnet; do
      modprobe "$mod" 2>/dev/null || true
    done
    modprobe mhi_pci_generic sdx55_flashless=1 2>/dev/null || true
    ;;

  setup-sim-and-net)
    setup_sim_and_net
    ;;

  on-connect)
    # Invoked by sdx55-qmi connect -H with environment IP, PREFIX, MTU, DNS1, DNS2
    IP="${IP:?Missing IP from sdx55-qmi}"
    EFF_MTU="${MTU:-1400}"
    if ! [[ "$EFF_MTU" =~ ^[0-9]+$ ]] || (( EFF_MTU < 1280 || EFF_MTU > 1500 )); then
      EFF_MTU="1400"
    fi
    if [[ -w /proc/sys/net/ipv4/conf/rmnet_data0/rp_filter ]]; then
      echo 0 > /proc/sys/net/ipv4/conf/rmnet_data0/rp_filter 2>/dev/null || true
    fi
    ip link set rmnet_data0 mtu "$EFF_MTU" up
    ip -4 addr flush dev rmnet_data0
    ip -4 addr add "${IP}/${PREFIX:-32}" dev rmnet_data0
    ip -4 route replace default dev rmnet_data0 metric 400 mtu "$EFF_MTU"

    DNS_LIST=()
    [[ -n "${DNS1:-}" ]] && DNS_LIST+=("$DNS1")
    [[ -n "${DNS2:-}" ]] && DNS_LIST+=("$DNS2")
    [[ -n "${FALLBACK_DNS:-}" ]] && DNS_LIST+=("$FALLBACK_DNS")

    if (( ${#DNS_LIST[@]} > 0 )); then
      if command -v resolvectl >/dev/null 2>&1 && systemctl is-active --quiet systemd-resolved; then
        resolvectl dns rmnet_data0 "${DNS_LIST[@]}" || true
        resolvectl domain rmnet_data0 "~." || true
      else
        mkdir -p "$RUN_DIR"
        printf 'nameserver %s\n' "${DNS_LIST[@]}" > "$RUN_DIR/resolv.conf"
        # Only touch /etc/resolv.conf when neither systemd-resolved nor an active Wi-Fi/Ethernet DNS owns it
        if [[ ! -L /etc/resolv.conf ]] && ! grep -q '^nameserver ' /etc/resolv.conf 2>/dev/null; then
          cp -f "$RUN_DIR/resolv.conf" /etc/resolv.conf
        fi
      fi
    fi
    ;;

  start)
    trap '' USR1
    setup_sim_and_net
    run_bearer_loop
    ;;

  bearer-loop)
    run_bearer_loop
    ;;

  stop)
    exit 0
    ;;

  *)
    echo "Usage: $0 {prepare|setup-sim-and-net|on-connect|bearer-loop|poweroff}" >&2
    exit 2
    ;;
esac
