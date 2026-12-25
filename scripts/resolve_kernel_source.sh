#!/usr/bin/env bash
set -euo pipefail

WORK_DIR="${1:-build}"
KERNEL_GIT_URL="${KERNEL_GIT_URL:-https://github.com/olzhas0986/linux.git}"
DEFAULT_KERNEL_SHA="34ef473d9e33f7e44e675f58544547862d279390"
KERNEL_REF="${KERNEL_REF:-$DEFAULT_KERNEL_SHA}"

mkdir -p "$WORK_DIR"
WORK_DIR="$(cd "$WORK_DIR" && pwd)"
LINUX_DIR="$WORK_DIR/linux"

rm -rf "$LINUX_DIR"
mkdir -p "$LINUX_DIR"
echo "==> Fetching Redmi K40S (munch) mainline kernel: $KERNEL_GIT_URL (ref: $KERNEL_REF)..."
git -C "$LINUX_DIR" init -q
git -C "$LINUX_DIR" remote add origin "$KERNEL_GIT_URL"
git -C "$LINUX_DIR" fetch --depth=1 origin "$KERNEL_REF"
git -C "$LINUX_DIR" checkout -q FETCH_HEAD
ACTUAL_KERNEL_SHA="$(git -C "$LINUX_DIR" rev-parse HEAD)"
if [[ "$KERNEL_REF" =~ ^[0-9a-f]{40}$ && "$ACTUAL_KERNEL_SHA" != "$KERNEL_REF" ]]; then
  echo "ERROR: Kernel commit mismatch: expected $KERNEL_REF, got $ACTUAL_KERNEL_SHA" >&2
  exit 1
fi
echo "==> Checked out kernel commit: $ACTUAL_KERNEL_SHA"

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
  --module TUN \
  --enable TCP_CONG_ADVANCED \
  --enable TCP_CONG_BBR \
  --enable DEFAULT_BBR \
  --enable NET_SCH_FQ \
  --enable FTRACE \
  --enable FUNCTION_TRACER \
  --enable DYNAMIC_FTRACE \
  --enable KPROBES \
  --enable BPF_SYSCALL \
  --enable BPF_JIT

make -C "$LINUX_DIR" ARCH=arm64 olddefconfig
test -f "$LINUX_DIR/arch/arm64/boot/dts/qcom/sm8250-xiaomi-munch.dts"
echo "==> Kernel tree configured at: $LINUX_DIR"
