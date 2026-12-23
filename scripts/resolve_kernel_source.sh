#!/usr/bin/env bash
set -euo pipefail

WORK_DIR="${1:-build}"
KERNEL_GIT_URL="${KERNEL_GIT_URL:-https://github.com/olzhas0986/linux.git}"
KERNEL_REF="${KERNEL_REF:-munch}"

mkdir -p "$WORK_DIR"
WORK_DIR="$(cd "$WORK_DIR" && pwd)"
LINUX_DIR="$WORK_DIR/linux"

rm -rf "$LINUX_DIR"
echo "==> Cloning Redmi K40S (munch) mainline kernel: $KERNEL_GIT_URL (branch: $KERNEL_REF)..."
git clone --depth=1 --branch "$KERNEL_REF" "$KERNEL_GIT_URL" "$LINUX_DIR"

echo "==> Loading native munch_defconfig (BORE scheduler + MGLRU + L11R 120Hz + FT3658U + SDX55M)..."
make -C "$LINUX_DIR" ARCH=arm64 munch_defconfig

echo "==> Enabling lean EFI Stub, USB rescue NCM, DisplayLink UDL, and systemd/Docker kernel support..."
CFG="$LINUX_DIR/scripts/config"
"$CFG" --file "$LINUX_DIR/.config" \
  --disable WERROR \
  --enable EFI \
  --enable EFI_STUB \
  --enable BLK_DEV_INITRD \
  --enable DEVTMPFS \
  --enable DEVTMPFS_MOUNT \
  --enable SCSI_UFS_QCOM \
  --enable EXT4_FS \
  --enable VFAT_FS \
  --enable NLS_CODEPAGE_437 \
  --enable NLS_ISO8859_1 \
  --enable USB_DWC3_QCOM \
  --disable USB_G_SERIAL \
  --disable USB_ETH \
  --disable USB_ZERO \
  --enable USB_CONFIGFS \
  --enable USB_CONFIGFS_NCM \
  --enable REGULATOR_QCOM_USB_VBUS \
  --enable TYPEC \
  --enable TYPEC_TCPM \
  --enable TYPEC_QCOM_PMIC \
  --enable USB_STORAGE \
  --enable USB_UAS \
  --enable INPUT_EVDEV \
  --module DRM_UDL \
  --enable CGROUPS \
  --enable MEMCG \
  --enable CGROUP_SCHED \
  --enable CGROUP_PIDS \
  --enable CGROUP_BPF \
  --enable CGROUP_DEVICE \
  --enable CGROUP_FREEZER \
  --enable CPUSETS \
  --enable NAMESPACES \
  --enable USER_NS \
  --enable PID_NS \
  --enable NET_NS \
  --enable IPC_NS \
  --enable UTS_NS \
  --enable INOTIFY_USER \
  --enable SIGNALFD \
  --enable TIMERFD \
  --enable EPOLL \
  --enable POSIX_MQUEUE \
  --enable SECCOMP \
  --enable TMPFS_POSIX_ACL \
  --enable TMPFS_XATTR \
  --enable AUTOFS_FS \
  --module OVERLAY_FS \
  --module VETH \
  --module BRIDGE \
  --module BRIDGE_NETFILTER \
  --module NF_NAT \
  --module NFT_NAT \
  --module NFT_MASQ \
  --module NETFILTER_XT_TARGET_MASQUERADE \
  --module TUN

make -C "$LINUX_DIR" ARCH=arm64 olddefconfig
test -f "$LINUX_DIR/arch/arm64/boot/dts/qcom/sm8250-xiaomi-munch.dts"
echo "==> Kernel tree configured at: $LINUX_DIR"
