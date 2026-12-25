#!/bin/sh
set -eu

for m in qcom_usb_vbus_regulator typec tcpm qcom_pmic_tcpm libcomposite usb_f_ncm; do
  modprobe "$m" 2>/dev/null || true
done
mountpoint -q /sys/kernel/config || mount -t configfs none /sys/kernel/config 2>/dev/null || true

GADGET=/sys/kernel/config/usb_gadget/g1
HOST_MODE=0

for rs in /sys/class/usb_role/*/role; do
  [ -r "$rs" ] || continue
  cur_role="$(cat "$rs" 2>/dev/null || true)"
  if [ "$cur_role" = "host" ]; then
    HOST_MODE=1
  elif [ "$cur_role" = "none" ] || [ -z "$cur_role" ]; then
    # USB-A to USB-C cables without Type-C PD negotiation report "none"; default to peripheral NCM
    if [ -w "$rs" ]; then
      echo device > "$rs" 2>/dev/null || true
    fi
  fi
done

if [ "$HOST_MODE" -eq 1 ]; then
  # Cleanly release gadget UDC so dwc3 XHCI host mode enumerates OTG drives & DisplayLink displays
  if [ -w "$GADGET/UDC" ]; then
    cur_udc="$(cat "$GADGET/UDC" 2>/dev/null || true)"
    if [ -n "$cur_udc" ]; then
      echo "" > "$GADGET/UDC" 2>/dev/null || true
    fi
  fi
  exit 0
fi

sleep 1
UDC=""
for u in /sys/class/udc/*; do
  if [ -e "$u" ]; then
    UDC="${u##*/}"
    break
  fi
done
[ -z "$UDC" ] && exit 0

if [ ! -d "$GADGET" ]; then
  mkdir -p "$GADGET/strings/0x409" "$GADGET/configs/c.1/strings/0x409" "$GADGET/functions/ncm.usb0"
  echo 0x1d6b > "$GADGET/idVendor"
  echo 0x0104 > "$GADGET/idProduct"
  echo "munch-linux" > "$GADGET/strings/0x409/serialnumber"
  echo "Xiaomi" > "$GADGET/strings/0x409/manufacturer"
  echo "Redmi K40S Mainline Server" > "$GADGET/strings/0x409/product"
  echo "USB NCM" > "$GADGET/configs/c.1/strings/0x409/configuration"
  ln -sf "$GADGET/functions/ncm.usb0" "$GADGET/configs/c.1/ncm.usb0"
fi

CUR_UDC="$(cat "$GADGET/UDC" 2>/dev/null || true)"
if [ "$CUR_UDC" != "$UDC" ]; then
  if [ -n "$CUR_UDC" ]; then
    echo "" > "$GADGET/UDC" 2>/dev/null || true
  fi
  echo "$UDC" > "$GADGET/UDC" 2>/dev/null || true
fi

ip link set usb0 up 2>/dev/null || true
ip addr replace 172.16.42.1/24 dev usb0 2>/dev/null || true
