#!/bin/sh
set -eu

FORCE=0
case "$*" in
  "") ;;
  --force-rebind) FORCE=1 ;;
  *) echo "Usage: $0 [--force-rebind]" >&2; exit 2 ;;
esac

# Serialize boot, role changes and manual invocations before inspecting UDC.
exec 9>/run/munch-usb-gadget.lock
flock 9
for m in qcom_usb_vbus_regulator typec tcpm qcom_pmic_tcpm libcomposite usb_f_ncm; do
  modprobe "$m" 2>/dev/null || true
done
mountpoint -q /sys/kernel/config || mount -t configfs none /sys/kernel/config

GADGET=/sys/kernel/config/usb_gadget/g1
NCM="$GADGET/functions/ncm.usb0"
CUR_UDC="$(cat "$GADGET/UDC" 2>/dev/null || true)"

ensure_link() {
  ip link set usb0 up
  ip addr replace 172.16.42.1/24 dev usb0
  /usr/local/bin/munch-usb-ctl tune || true
}

# Role and link changes arrive separately. A stale host event must never
# interrupt a configured peripheral. The monitor retries after disconnect.
for role in /sys/class/usb_role/*/role; do
  [ -r "$role" ] || continue
  if [ "$(cat "$role")" = host ]; then
    if [ -n "$CUR_UDC" ] && [ -w "$GADGET/UDC" ]; then
      if [ "$FORCE" -eq 0 ] && [ -e "/sys/class/udc/$CUR_UDC" ]; then
        state="$(cat "/sys/class/udc/$CUR_UDC/state" 2>/dev/null || true)"
        carrier="$(cat /sys/class/net/usb0/carrier 2>/dev/null || true)"
        if [ "$state" != "not attached" ] || [ "$carrier" = 1 ]; then
          ensure_link
          exit 0
        fi
      fi
      # The peripheral has gone away. Release the controller for OTG.
      printf '\n' > "$GADGET/UDC"
    fi
    exit 0
  fi
done

# Prefer the live controller even if a second UDC sorts before it.
UDC=""
if [ -n "$CUR_UDC" ] && [ -e "/sys/class/udc/$CUR_UDC" ]; then
  UDC="$CUR_UDC"
else
  for role in /sys/class/usb_role/*/role; do
    [ -w "$role" ] || continue
    case "$(cat "$role")" in
      none|"") echo device > "$role" || true ;;
    esac
  done
  for controller in /sys/class/udc/*; do
    [ -e "$controller" ] || continue
    UDC="$(basename "$controller")"
    break
  done
fi
[ -n "$UDC" ] || exit 0

if [ "$CUR_UDC" = "$UDC" ] && [ "$FORCE" -eq 0 ]; then
  ensure_link
  exit 0
fi

# Never source mac.env as shell code. The helper returns two validated MACs.
DEV_ADDR=""
if [ ! -L "$GADGET/configs/c.1/ncm.usb0" ] || [ "$FORCE" -eq 1 ]; then
  MACS="$(/usr/local/bin/munch-usb-ctl mac)"
  read -r DEV_ADDR HOST_ADDR <<EOF
$MACS
EOF
fi
if [ -n "$CUR_UDC" ]; then
  printf '\n' > "$GADGET/UDC"
fi

optional() {
  if [ -w "$1" ]; then
    printf '%s\n' "$2" > "$1" || echo "USB descriptor unavailable: $1" >&2
  fi
}

if [ -n "$DEV_ADDR" ]; then
  mkdir -p "$GADGET/strings/0x409" "$GADGET/configs/c.1/strings/0x409" "$NCM"
  echo 0x1d6b > "$GADGET/idVendor"
  echo 0x0104 > "$GADGET/idProduct"
  echo munch-linux > "$GADGET/strings/0x409/serialnumber"
  echo Xiaomi > "$GADGET/strings/0x409/manufacturer"
  echo "Redmi K40S Mainline Server" > "$GADGET/strings/0x409/product"
  echo "USB NCM" > "$GADGET/configs/c.1/strings/0x409/configuration"

  # ConfigFS holds a reference to the function while its link exists.
  if [ -L "$GADGET/configs/c.1/ncm.usb0" ]; then
    unlink "$GADGET/configs/c.1/ncm.usb0"
  fi
  echo "$DEV_ADDR" > "$NCM/dev_addr"
  echo "$HOST_ADDR" > "$NCM/host_addr"
  optional "$GADGET/os_desc/use" 1
  optional "$GADGET/os_desc/b_vendor_code" 0xcd
  optional "$GADGET/os_desc/qw_sign" MSFT100
  optional "$NCM/os_desc/interface.ncm/compatible_id" WINNCM
  ln -sf "$NCM" "$GADGET/configs/c.1/ncm.usb0"
  if [ -w "$GADGET/os_desc" ] && [ ! -L "$GADGET/os_desc/c.1" ]; then
    ln -sf "$GADGET/configs/c.1" "$GADGET/os_desc/c.1" || echo "OS descriptors unavailable" >&2
  fi
fi

echo "$UDC" > "$GADGET/UDC"
ensure_link
