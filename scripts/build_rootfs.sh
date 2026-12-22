#!/usr/bin/env bash
set -euo pipefail

MODULES_DIR="${1:?Usage: build_rootfs.sh <modules_staging_dir> <out_dir> [suite] [ui_profile]}"
OUT_DIR="${2:?Usage: build_rootfs.sh <modules_staging_dir> <out_dir> [suite] [ui_profile]}"
SUITE="${3:-trixie}"
UI_PROFILE="${4:-server}"

mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"
MODULES_DIR="$(cd "$MODULES_DIR" && pwd)"

if [[ "$SUITE" == "noble" ]]; then
  MIRROR="http://ports.ubuntu.com/ubuntu-ports"
  COMPONENTS="main,restricted,universe,multiverse"
else
  MIRROR="https://deb.debian.org/debian"
  COMPONENTS="main,contrib,non-free-firmware"
  if [[ ! -e "/usr/share/debootstrap/scripts/$SUITE" ]]; then
    sudo ln -sf /usr/share/debootstrap/scripts/sid "/usr/share/debootstrap/scripts/$SUITE"
  fi
fi

IMG_SIZE="3G"
[[ "$UI_PROFILE" != "server" ]] && IMG_SIZE="6G"

RAW_IMG="$OUT_DIR/rootfs-munch-${SUITE}-${UI_PROFILE}.img"
MNT="$(mktemp -d)"

cleanup() {
  for sub in dev/pts dev proc sys run; do
    sudo umount -lf "$MNT/$sub" 2>/dev/null || true
  done
  sudo umount -lf "$MNT" 2>/dev/null || true
  rmdir "$MNT" 2>/dev/null || true
}
trap cleanup EXIT

echo "==> Allocating $IMG_SIZE ext4 image (LABEL=LINUX_ROOT)..."
rm -f "$RAW_IMG" "${RAW_IMG}.zst"
truncate -s "$IMG_SIZE" "$RAW_IMG"
mkfs.ext4 -F -L LINUX_ROOT "$RAW_IMG"

sudo mount -o loop "$RAW_IMG" "$MNT"

echo "==> Running debootstrap ($SUITE / arm64)..."
sudo debootstrap --arch=arm64 --components="$COMPONENTS" "$SUITE" "$MNT" "$MIRROR"

echo "==> Installing kernel modules & creating munch firmware directory..."
sudo mkdir -p "$MNT/lib/modules" "$MNT/lib/firmware/qcom/sm8250/xiaomi/munch"
if [[ -d "$MODULES_DIR/lib/modules" ]]; then
  sudo cp -a "$MODULES_DIR"/lib/modules/. "$MNT/lib/modules/"
fi

for sub in proc sys dev dev/pts; do
  sudo mkdir -p "$MNT/$sub"
done
sudo mount -t proc proc "$MNT/proc"
sudo mount -t sysfs sysfs "$MNT/sys"
sudo mount --bind /dev "$MNT/dev"
sudo mount --bind /dev/pts "$MNT/dev/pts"

cat <<'EOF' | sudo tee "$MNT/usr/local/sbin/munch-usb-gadget.sh" >/dev/null
#!/bin/sh
set -eu
modprobe libcomposite 2>/dev/null || true
mountpoint -q /sys/kernel/config || mount -t configfs none /sys/kernel/config 2>/dev/null || true

GADGET=/sys/kernel/config/usb_gadget/g1
UDC="$(ls /sys/class/udc 2>/dev/null | head -n1 || true)"
[ -z "$UDC" ] && exit 0

if [ ! -d "$GADGET" ]; then
  mkdir -p "$GADGET/strings/0x409" "$GADGET/configs/c.1/strings/0x409" "$GADGET/functions/ncm.usb0"
  echo 0x1d6b > "$GADGET/idVendor"
  echo 0x0104 > "$GADGET/idProduct"
  echo "munch-linux" > "$GADGET/strings/0x409/serialnumber"
  echo "Xiaomi" > "$GADGET/strings/0x409/manufacturer"
  echo "Redmi K40S Linux" > "$GADGET/strings/0x409/product"
  echo "USB NCM" > "$GADGET/configs/c.1/strings/0x409/configuration"
  ln -sf "$GADGET/functions/ncm.usb0" "$GADGET/configs/c.1/ncm.usb0"
fi

CUR_UDC="$(cat "$GADGET/UDC" 2>/dev/null || true)"
[ -z "$CUR_UDC" ] && echo "$UDC" > "$GADGET/UDC"
ip link set usb0 up 2>/dev/null || true
ip addr replace 172.16.42.1/24 dev usb0 2>/dev/null || true
EOF
sudo chmod 0755 "$MNT/usr/local/sbin/munch-usb-gadget.sh"

cat <<'EOF' | sudo tee "$MNT/etc/systemd/system/munch-usb-gadget.service" >/dev/null
[Unit]
Description=Redmi K40S USB NCM Network Gadget (172.16.42.1)
After=systemd-modules-load.service
Before=NetworkManager.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/munch-usb-gadget.sh

[Install]
WantedBy=multi-user.target
EOF

echo "==> Configuring system packages, user 'linux', SSH, and Qualcomm services..."
sudo chroot "$MNT" /bin/bash -euo pipefail -s "$UI_PROFILE" <<'CHROOT_EOF'
UI_PROFILE="$1"
export DEBIAN_FRONTEND=noninteractive

echo "k40s-linux" > /etc/hostname
cat > /etc/hosts <<'EOF'
127.0.0.1   localhost
127.0.1.1   k40s-linux
EOF

cat > /etc/fstab <<'EOF'
LABEL=LINUX_ROOT  /  ext4  errors=remount-ro,noatime  0  1
EOF

apt-get update
apt-get install -y --no-install-recommends \
  systemd-sysv udev dbus sudo openssh-server network-manager dnsmasq-base \
  iproute2 iputils-ping curl ca-certificates kmod alsa-utils bluez \
  wireless-regdb parted e2fsprogs zstd nano less htop

for opt_pkg in protection-domain-mapper rmtfs tqftpserv qrtr-tools alsa-ucm-conf \
               firmware-qcom-soc firmware-ath11k linux-firmware; do
  if apt-cache show "$opt_pkg" >/dev/null 2>&1; then
    apt-get install -y --no-install-recommends "$opt_pkg" || true
  fi
done

# Keep rmtfs disabled by default so dual-boot phones never write raw modemst1/modemst2 EFS partitions unintentionally
systemctl disable rmtfs.service 2>/dev/null || true

if [[ "$UI_PROFILE" == "phosh" ]]; then
  apt-get install -y --no-install-recommends \
    phosh phoc squeekboard kgx mesa-vulkan-drivers libgl1-mesa-dri fonts-noto-cjk
  systemctl enable phosh.service 2>/dev/null || true
elif [[ "$UI_PROFILE" == "xfce4" ]]; then
  apt-get install -y --no-install-recommends \
    xfce4 xfce4-terminal lightdm xserver-xorg-core xserver-xorg-input-libinput \
    mesa-vulkan-drivers libgl1-mesa-dri fonts-noto-cjk
  systemctl enable lightdm.service 2>/dev/null || true
fi

if ! id -u linux >/dev/null 2>&1; then
  useradd -m -s /bin/bash -G sudo,adm,video,audio,plugdev,netdev linux
fi
echo "linux:linux" | chpasswd
echo "root:linux" | chpasswd

mkdir -p /etc/NetworkManager/system-connections
cat > /etc/NetworkManager/system-connections/usb0-shared.nmconnection <<'EOF'
[connection]
id=usb0-shared
type=ethernet
interface-name=usb0
autoconnect=true

[ipv4]
method=shared
address1=172.16.42.1/24

[ipv6]
method=ignore
EOF
chmod 0600 /etc/NetworkManager/system-connections/usb0-shared.nmconnection

systemctl enable ssh.service 2>/dev/null || systemctl enable sshd.service 2>/dev/null || true
systemctl enable NetworkManager.service
systemctl enable munch-usb-gadget.service

for kver_dir in /lib/modules/*; do
  [[ -d "$kver_dir" ]] && depmod -a "$(basename "$kver_dir")" || true
done

apt-get clean
rm -rf /var/lib/apt/lists/*
CHROOT_EOF

cleanup
trap - EXIT

echo "==> Checking & compressing rootfs image..."
e2fsck -fy "$RAW_IMG" || true
zstd -T0 -10 --rm "$RAW_IMG" -o "${RAW_IMG}.zst"
echo "==> Rootfs ready: ${RAW_IMG}.zst ($(du -h "${RAW_IMG}.zst" | cut -f1))"
