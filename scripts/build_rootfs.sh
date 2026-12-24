#!/usr/bin/env bash
set -euo pipefail

MODULES_DIR="${1:?Usage: build_rootfs.sh <modules_dir> <modem_bins_dir> <out_dir> [ui_mode]}"
MODEM_BINS_DIR="${2:?}"
OUT_DIR="${3:?}"
UI_MODE="${4:-dashboard-a}"
SUITE="trixie"

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"
MODULES_DIR="$(cd "$MODULES_DIR" && pwd)"
MODEM_BINS_DIR="$(cd "$MODEM_BINS_DIR" && pwd)"

if [[ ! -e "/usr/share/debootstrap/scripts/$SUITE" ]]; then
  sudo ln -sf /usr/share/debootstrap/scripts/sid "/usr/share/debootstrap/scripts/$SUITE"
fi

IMG_SIZE="3584M"
[[ "$UI_MODE" == "headless-server" ]] && IMG_SIZE="2560M"

RAW_IMG="$OUT_DIR/munch-rootfs-raw.img"
SPARSE_IMG="$OUT_DIR/munch-rootfs-userdata.simg"
MNT="$(mktemp -d)"

cleanup() {
  for sub in dev/pts dev proc sys run; do
    sudo umount -lf "$MNT/$sub" 2>/dev/null || true
  done
  sudo umount -lf "$MNT" 2>/dev/null || true
  rmdir "$MNT" 2>/dev/null || true
}
trap cleanup EXIT

echo "==> Allocating $IMG_SIZE 4K-block ext4 rootfs (LABEL=LINUX_ROOT)..."
rm -f "$RAW_IMG" "$SPARSE_IMG" "${SPARSE_IMG}.zst"
truncate -s "$IMG_SIZE" "$RAW_IMG"
mkfs.ext4 -F -b 4096 -L LINUX_ROOT "$RAW_IMG"

sudo mount -o loop "$RAW_IMG" "$MNT"

echo "==> Running Debian 13 ($SUITE / arm64) debootstrap..."
KEYRING_ARG=()
[[ -f /usr/share/keyrings/debian-archive-keyring.gpg ]] && KEYRING_ARG=(--keyring=/usr/share/keyrings/debian-archive-keyring.gpg)
sudo debootstrap "${KEYRING_ARG[@]}" --arch=arm64 --components=main,contrib,non-free-firmware "$SUITE" "$MNT" https://deb.debian.org/debian

echo "==> Installing kernel modules, SDX55M modem binaries, and dashboard overlay..."
sudo mkdir -p "$MNT/lib/modules" \
  "$MNT/lib/firmware/qcom/sm8250/xiaomi/munch" \
  "$MNT/lib/firmware/qcom/sdx55m" \
  "$MNT/usr/local/bin" \
  "$MNT/usr/local/sbin" \
  "$MNT/etc/munch-dashboard" \
  "$MNT/boot"

if [[ -d "$MODULES_DIR/lib/modules" ]]; then
  sudo cp -a "$MODULES_DIR"/lib/modules/. "$MNT/lib/modules/"
fi
sudo cp -f "$MODEM_BINS_DIR"/* "$MNT/usr/local/sbin/"
sudo cp -f "$REPO_ROOT/overlay/usr/local/bin/munch-dashboard.py" "$MNT/usr/local/bin/munch-dashboard.py"
sudo cp -f "$REPO_ROOT/overlay/usr/local/sbin/munch-modem-ctl.sh" "$MNT/usr/local/sbin/munch-modem-ctl.sh"
sudo cp -f "$REPO_ROOT/overlay/usr/local/sbin/munch-modem-daemon.py" "$MNT/usr/local/sbin/munch-modem-daemon.py"
sudo cp -f "$REPO_ROOT/overlay/usr/local/sbin/tqftpserv-v3" "$MNT/usr/local/sbin/tqftpserv-v3"
sudo chmod 0755 "$MNT/usr/local/bin/munch-dashboard.py" "$MNT/usr/local/sbin/"*

sudo mkdir -p "$MNT/etc/modprobe.d" "$MNT/etc/modules-load.d"
echo "options mhi_pci_generic sdx55_flashless=1" | sudo tee "$MNT/etc/modprobe.d/sdx55m.conf" >/dev/null
cat <<'EOF' | sudo tee "$MNT/etc/modules-load.d/sdx55m-qrtr.conf" >/dev/null
qrtr
qrtr_mhi
mhi_net
rmnet
EOF

cat <<'EOF' | sudo tee "$MNT/etc/munch-modem.conf" >/dev/null
# Pre-configured with China Unicom 5G SA parameters captured on Redmi K40S
APN="3GNET"
MTU="1400"
MUX_ID="8"
SIM_SLOT="auto"
EOF

cat <<'EOF' | sudo tee "$MNT/etc/munch-dashboard/custom.json" >/dev/null
[
  {"label": "引导与存储", "value": "UEFI + UFS 3.1", "sub": "原生裸分区直挂"},
  {"label": "蜂窝配置", "value": "中国联通 3GNET", "sub": "5G SA 双栈 · SMS-over-IMS"}
]
EOF

cat <<'EOF' | sudo tee "$MNT/usr/local/sbin/munch-usb-gadget.sh" >/dev/null
#!/bin/sh
set -eu
for m in qcom_usb_vbus_regulator typec tcpm qcom_pmic_tcpm libcomposite usb_f_ncm; do
  modprobe "$m" 2>/dev/null || true
done
mountpoint -q /sys/kernel/config || mount -t configfs none /sys/kernel/config 2>/dev/null || true
for rs in /sys/class/usb_role/*/role; do
  if [ -w "$rs" ]; then
    cur_role="$(cat "$rs" 2>/dev/null || true)"
    if [ "$cur_role" = "none" ] || [ -z "$cur_role" ]; then
      echo device > "$rs" 2>/dev/null || true
    fi
  fi
done
sleep 1
GADGET=/sys/kernel/config/usb_gadget/g1
UDC="$(ls /sys/class/udc 2>/dev/null | head -n1 || true)"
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
[ -z "$CUR_UDC" ] && echo "$UDC" > "$GADGET/UDC"
ip link set usb0 up 2>/dev/null || true
ip addr replace 172.16.42.1/24 dev usb0 2>/dev/null || true
EOF
sudo chmod 0755 "$MNT/usr/local/sbin/munch-usb-gadget.sh"

sudo mkdir -p "$MNT/etc/udev/rules.d"
cat <<'EOF' | sudo tee "$MNT/etc/udev/rules.d/90-munch-usb-gadget.rules" >/dev/null
SUBSYSTEM=="udc", ACTION=="add", RUN+="/usr/local/sbin/munch-usb-gadget.sh"
SUBSYSTEM=="usb_role", ACTION=="change", RUN+="/usr/local/sbin/munch-usb-gadget.sh"
EOF

cat <<'EOF' | sudo tee "$MNT/usr/local/sbin/munch-kiosk-launch.sh" >/dev/null
#!/bin/sh
set -eu
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/munch-kiosk}"
export WLR_LIBINPUT_NO_DEVICES=1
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
fi

# Wait up to 15s for local dashboard HTTP server (:8090)
j=0
while [ "$j" -lt 30 ]; do
  curl -sf http://127.0.0.1:8090/api/stats >/dev/null 2>&1 && break
  j=$((j + 1))
  sleep 0.5
done

if command -v cog >/dev/null 2>&1; then
  exec cage -s -- /bin/sh -c 'cog --platform=wl http://127.0.0.1:8090 || cog --platform=wayland http://127.0.0.1:8090 || cog http://127.0.0.1:8090'
elif command -v chromium >/dev/null 2>&1; then
  exec cage -s -- chromium --kiosk --noerrdialogs --disable-infobars --ozone-platform=wayland http://127.0.0.1:8090
fi
EOF
sudo chmod 0755 "$MNT/usr/local/sbin/munch-kiosk-launch.sh"

cat <<'EOF' | sudo tee "$MNT/etc/systemd/system/munch-growfs.service" >/dev/null
[Unit]
Description=Expand native UFS 3.1 rootfs to full 224.8 GiB userdata partition on first boot
DefaultDependencies=no
After=systemd-remount-fs.service
Before=local-fs.target
ConditionPathExists=!/var/lib/munch-growfs.done

[Service]
Type=oneshot
ExecStart=/bin/sh -c 'DEV="$(findmnt -n -o SOURCE /)" && resize2fs "$DEV" && touch /var/lib/munch-growfs.done'

[Install]
WantedBy=local-fs.target
EOF

cat <<'EOF' | sudo tee "$MNT/etc/systemd/system/munch-zram.service" >/dev/null
[Unit]
Description=Configure 2 GiB ZSTD ZRAM compressed RAM swap
After=local-fs.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'modprobe zram && echo zstd > /sys/block/zram0/comp_algorithm 2>/dev/null || true; echo 2G > /sys/block/zram0/disksize && mkswap /dev/zram0 && swapon -p 100 /dev/zram0'

[Install]
WantedBy=multi-user.target
EOF

cat <<'EOF' | sudo tee "$MNT/etc/systemd/system/munch-usb-gadget.service" >/dev/null
[Unit]
Description=Redmi K40S USB NCM Rescue & Management Network (172.16.42.1)
After=systemd-modules-load.service
Before=NetworkManager.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/munch-usb-gadget.sh

[Install]
WantedBy=multi-user.target
EOF

cat <<'EOF' | sudo tee "$MNT/etc/systemd/system/munch-dashboard.service" >/dev/null
[Unit]
Description=Redmi K40S OLED Metrics & Burn-in Guard Server (:8090)
After=network.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/bin/munch-dashboard.py
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

cat <<'EOF' | sudo tee "$MNT/etc/systemd/system/munch-kiosk.service" >/dev/null
[Unit]
Description=Redmi K40S Wayland OLED Touch Dashboard Kiosk
After=systemd-user-sessions.service munch-dashboard.service seatd.service
Wants=munch-dashboard.service seatd.service
Conflicts=getty@tty7.service

[Service]
Type=simple
User=linux
Group=linux
SupplementaryGroups=video render input seat tty
RuntimeDirectory=munch-kiosk
RuntimeDirectoryMode=0700
Environment=XDG_RUNTIME_DIR=/run/munch-kiosk
TTYPath=/dev/tty7
TTYReset=yes
TTYVHangup=yes
StandardInput=tty
ExecStartPre=+/bin/sh -c 'chvt 7 || true'
ExecStart=/usr/local/sbin/munch-kiosk-launch.sh
Restart=always
RestartSec=4

[Install]
WantedBy=multi-user.target
EOF

cat <<'EOF' | sudo tee "$MNT/etc/systemd/system/munch-usb-dhcp.service" >/dev/null
[Unit]
Description=Redmi K40S USB NCM DHCPv4 Server (172.16.42.10-50)
After=munch-usb-gadget.service
Requires=munch-usb-gadget.service

[Service]
Type=simple
ExecStartPre=/bin/sh -c 'ip link set usb0 up && ip addr replace 172.16.42.1/24 dev usb0'
ExecStart=/usr/sbin/dnsmasq --keep-in-foreground --port=0 --interface=usb0 --bind-dynamic --dhcp-range=172.16.42.10,172.16.42.50,255.255.255.0,12h --dhcp-option=3 --dhcp-option=6 --pid-file=/run/dnsmasq-usb0.pid
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

cat <<'EOF' | sudo tee "$MNT/etc/systemd/system/munch-tqftpserv-v3.service" >/dev/null
[Unit]
Description=Redmi K40S QRTR TFTP v3 Server for Snapdragon X55 (service 4096 v3)
After=qrtr-ns.service
Wants=qrtr-ns.service
Before=munch-modem.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/sbin/tqftpserv-v3 -d -v 3
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

cat <<'EOF' | sudo tee "$MNT/etc/systemd/system/munch-modem-poweroff.service" >/dev/null
[Unit]
Description=Cleanly power down SDX55M before host reboot/shutdown
DefaultDependencies=no
Before=shutdown.target reboot.target halt.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/true
ExecStop=/usr/local/sbin/munch-modem-ctl.sh poweroff
TimeoutStopSec=6

[Install]
WantedBy=multi-user.target
EOF

cat <<'EOF' | sudo tee "$MNT/etc/systemd/system/munch-modem.service" >/dev/null
[Unit]
Description=Redmi K40S Snapdragon X55 (SDX55M) 5G/4G Data & SMS Service (Read-Only EFS)
After=network.target qrtr-ns.service pd-mapper.service tqftpserv.service munch-tqftpserv-v3.service
Wants=qrtr-ns.service pd-mapper.service munch-tqftpserv-v3.service

[Service]
Type=simple
ExecStart=/usr/local/sbin/munch-modem-ctl.sh start
ExecStop=/usr/local/sbin/munch-modem-ctl.sh stop
TimeoutStopSec=10
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

for sub in proc sys dev dev/pts; do
  sudo mkdir -p "$MNT/$sub"
done
sudo mount -t proc proc "$MNT/proc"
sudo mount -t sysfs sysfs "$MNT/sys"
sudo mount --bind /dev "$MNT/dev"
sudo mount --bind /dev/pts "$MNT/dev/pts"
sudo rm -f "$MNT/etc/resolv.conf"
sudo cp -L /etc/resolv.conf "$MNT/etc/resolv.conf"

echo "==> Configuring Debian 13 packages, nftables IPv6 firewall, and lean Wayland kiosk..."
sudo chroot "$MNT" /bin/bash -euo pipefail -s "$UI_MODE" <<'CHROOT_EOF'
UI_MODE="$1"
export DEBIAN_FRONTEND=noninteractive

cat > /usr/sbin/policy-rc.d <<'EOF'
#!/bin/sh
exit 101
EOF
chmod 0755 /usr/sbin/policy-rc.d

echo "k40s-linux" > /etc/hostname
cat > /etc/hosts <<'EOF'
127.0.0.1   localhost
127.0.1.1   k40s-linux
EOF

cat > /etc/fstab <<'EOF'
LABEL=LINUX_ROOT  /      ext4  errors=remount-ro,noatime,discard  0  1
LABEL=MUNCHEFI    /boot  vfat  nofail,noatime                     0  2
EOF

apt-get update
apt-get install -y --no-install-recommends \
  systemd-sysv udev dbus sudo openssh-server network-manager dnsmasq-base \
  nftables iproute2 iputils-ping curl ca-certificates kmod wireless-regdb \
  wpasupplicant iw alsa-utils bluez python3 jq htop btop nano less \
  parted e2fsprogs dosfstools util-linux zstd

for opt_pkg in protection-domain-mapper rmtfs tqftpserv qrtr-tools libqmi-utils \
               alsa-ucm-conf firmware-qcom-soc firmware-ath11k; do
  if apt-cache show "$opt_pkg" >/dev/null 2>&1; then
    apt-get install -y --no-install-recommends "$opt_pkg" || true
  fi
done

# Never let stock rmtfs touch physical EFS partitions; SDX55M uses RAM-backed sdx55-boot
systemctl disable rmtfs.service 2>/dev/null || true

if [[ "$UI_MODE" == "dashboard-a" ]]; then
  apt-get install -y --no-install-recommends \
    seatd cage cog libwpebackend-fdo-1.0-1 libgl1-mesa-dri libegl-mesa0 \
    mesa-vulkan-drivers fonts-noto-cjk
  systemctl enable seatd.service munch-kiosk.service
fi

if ! id -u linux >/dev/null 2>&1; then
  useradd -m -s /bin/bash -G sudo,adm,video,render,input,audio,plugdev,netdev linux
  groupadd -f seat && usermod -aG seat linux
fi
echo "linux:linux" | chpasswd
echo "root:linux" | chpasswd
echo "linux ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/90-linux-nopasswd
chmod 0440 /etc/sudoers.d/90-linux-nopasswd

mkdir -p /etc/ssh/sshd_config.d
cat > /etc/ssh/sshd_config.d/10-fast.conf <<'EOF'
UseDNS no
GSSAPIAuthentication no
EOF

cat > /etc/nftables.conf <<'EOF'
#!/usr/sbin/nft -f
flush ruleset

table inet filter {
  chain input {
    type filter hook input priority filter; policy drop;
    iif "lo" accept
    iifname "usb0" accept
    ct state established,related accept
    ip protocol icmp accept
    ip6 nexthdr ipv6-icmp accept
    ip saddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 } tcp dport { 22, 8090 } accept
    ip6 saddr { fe80::/10, fc00::/7 } tcp dport { 22, 8090 } accept
  }
  chain forward {
    type filter hook forward priority filter; policy accept;
  }
  chain output {
    type filter hook output priority filter; policy accept;
  }
}
EOF

systemctl enable ssh.service 2>/dev/null || systemctl enable sshd.service 2>/dev/null || true
systemctl enable NetworkManager.service nftables.service
systemctl enable munch-growfs.service munch-zram.service munch-usb-gadget.service munch-usb-dhcp.service munch-dashboard.service munch-tqftpserv-v3.service munch-modem-poweroff.service munch-modem.service

for kver_dir in /lib/modules/*; do
  [[ -d "$kver_dir" ]] && depmod -a "$(basename "$kver_dir")" || true
done

apt-get clean
rm -rf /var/lib/apt/lists/* /usr/sbin/policy-rc.d
CHROOT_EOF

cleanup
trap - EXIT

echo "==> Running fsck & converting raw ext4 image to Android Sparse userdata image..."
e2fsck -fy "$RAW_IMG" || true
img2simg "$RAW_IMG" "$SPARSE_IMG" 4096
rm -f "$RAW_IMG"
zstd -T0 -10 --rm "$SPARSE_IMG" -o "${SPARSE_IMG}.zst"
echo "==> Sparse userdata rootfs ready: ${SPARSE_IMG}.zst ($(du -h "${SPARSE_IMG}.zst" | cut -f1))"
