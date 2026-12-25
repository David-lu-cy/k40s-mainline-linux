#!/usr/bin/env bash
set -euo pipefail

WORK_DIR="${1:-build}"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# Upstream stable tree. To follow v7.4.y, bump KERNEL_TAG and DEFAULT_KERNEL_SHA together.
KERNEL_GIT_URL="${KERNEL_GIT_URL:-https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git}"
KERNEL_TAG="${KERNEL_TAG:-v7.4}"
DEFAULT_KERNEL_SHA="87b69755cfd30f028f8f8822a7f1ea88036f7d88"
KERNEL_SHA="${KERNEL_SHA:-$DEFAULT_KERNEL_SHA}"
# patches/<set>: device = munch hardware + munch_defconfig (required), cachy = CachyOS/BORE scheduler
# tweaks (interactive/remote-desktop latency), mglru = out-of-tree MGLRU-FG + zram rework (off: core-mm risk).
KERNEL_PATCH_SETS="${KERNEL_PATCH_SETS:-device cachy}"

mkdir -p "$WORK_DIR"
WORK_DIR="$(cd "$WORK_DIR" && pwd)"
LINUX_DIR="$WORK_DIR/linux"

rm -rf "$LINUX_DIR"
mkdir -p "$LINUX_DIR"
echo "==> Fetching upstream Linux $KERNEL_TAG from $KERNEL_GIT_URL..."
git -C "$LINUX_DIR" init -q
git -C "$LINUX_DIR" remote add origin "$KERNEL_GIT_URL"
git -C "$LINUX_DIR" fetch --depth=1 --no-tags origin "refs/tags/$KERNEL_TAG:refs/tags/$KERNEL_TAG"
git -C "$LINUX_DIR" checkout -q "$KERNEL_TAG^{commit}"
ACTUAL_KERNEL_SHA="$(git -C "$LINUX_DIR" rev-parse HEAD)"
if [[ "$ACTUAL_KERNEL_SHA" != "$KERNEL_SHA" ]]; then
  echo "ERROR: $KERNEL_TAG resolves to $ACTUAL_KERNEL_SHA, expected pinned $KERNEL_SHA" >&2
  exit 1
fi
echo "==> Checked out $KERNEL_TAG at $ACTUAL_KERNEL_SHA"

PATCHES=()
for set in $KERNEL_PATCH_SETS; do
  if [[ ! -d "$REPO_ROOT/patches/$set" ]]; then
    echo "ERROR: unknown patch set '$set' (expected a directory under patches/)" >&2
    exit 1
  fi
  PATCHES+=("$REPO_ROOT/patches/$set"/*.patch)
done
[[ " $KERNEL_PATCH_SETS " == *" device "* ]] || { echo "ERROR: patch set 'device' is required" >&2; exit 1; }
# Apply across sets in the original global NNNN order so cross-set context stays identical to the source branch.
mapfile -t PATCHES < <(for p in "${PATCHES[@]}"; do printf '%s\t%s\n' "$(basename "$p")" "$p"; done | sort | cut -f2)
echo "==> Applying ${#PATCHES[@]} patches (sets: $KERNEL_PATCH_SETS)..."
git -C "$LINUX_DIR" -c user.name=munch -c user.email=munch@builder am -q --whitespace=nowarn "${PATCHES[@]}"

CROSS_COMPILE="${CROSS_COMPILE:-aarch64-linux-gnu-}"
echo "==> Loading munch_defconfig (from patches/device; BORE only when the cachy set is applied)..."
make -C "$LINUX_DIR" ARCH=arm64 CROSS_COMPILE="$CROSS_COMPILE" munch_defconfig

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
  --enable BPF_JIT \
  --disable CC_OPTIMIZE_FOR_PERFORMANCE_O3 \
  --enable CC_OPTIMIZE_FOR_PERFORMANCE \
  --enable DEBUG_KERNEL \
  --enable WATCHDOG \
  --enable WATCHDOG_CORE \
  --enable QCOM_WDT \
  --enable SOFTLOCKUP_DETECTOR \
  --set-val BOOTPARAM_SOFTLOCKUP_PANIC 1 \
  --enable HARDLOCKUP_DETECTOR \
  --enable BOOTPARAM_HARDLOCKUP_PANIC \
  --set-val PANIC_TIMEOUT 10 \
  --enable NET_SCH_CAKE \
  --disable DEBUG_INFO_NONE \
  --enable DEBUG_INFO_DWARF_TOOLCHAIN_DEFAULT \
  --disable DEBUG_INFO_REDUCED \
  --disable DEBUG_INFO_SPLIT \
  --enable DEBUG_INFO_BTF \
  --enable DEBUG_INFO_BTF_MODULES

make -C "$LINUX_DIR" ARCH=arm64 CROSS_COMPILE="$CROSS_COMPILE" olddefconfig
for sym in QCOM_WDT NET_SCH_CAKE DEBUG_INFO_BTF DEBUG_INFO_BTF_MODULES BOOTPARAM_HARDLOCKUP_PANIC CC_OPTIMIZE_FOR_PERFORMANCE; do
  grep -Eq "^CONFIG_${sym}=(y|m)" "$LINUX_DIR/.config" || { echo "ERROR: CONFIG_$sym dropped by olddefconfig" >&2; exit 1; }
done
grep -Eq '^CONFIG_BOOTPARAM_SOFTLOCKUP_PANIC=1$' "$LINUX_DIR/.config" || { echo "ERROR: CONFIG_BOOTPARAM_SOFTLOCKUP_PANIC!=1" >&2; exit 1; }
grep -Eq '^CONFIG_PANIC_TIMEOUT=10$' "$LINUX_DIR/.config" || { echo "ERROR: CONFIG_PANIC_TIMEOUT!=10" >&2; exit 1; }
test -f "$LINUX_DIR/arch/arm64/boot/dts/qcom/sm8250-xiaomi-munch.dts"
echo "==> Kernel tree configured at: $LINUX_DIR"
