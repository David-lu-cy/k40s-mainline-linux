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

echo "==> Enabling lean EFI Stub, USB rescue NCM, DisplayLink UDL, and full Docker/container kernel support..."
CFG="$LINUX_DIR/scripts/config"
"$CFG" --file "$LINUX_DIR/.config" \
  --disable WERROR \
  --disable CMDLINE_FORCE \
  --set-str CMDLINE "console=tty0 clk_ignore_unused pd_ignore_unused regulator_ignore_unused root=LABEL=LINUX_ROOT rw rootwait irqchip.gicv3_pseudo_nmi=1 cgroup_no_v1=all systemd.unified_cgroup_hierarchy=1" \
  --enable IKCONFIG \
  --enable IKCONFIG_PROC \
  --enable EFI \
  --enable EFI_STUB \
  --enable BLK_DEV_INITRD \
  --enable DEVTMPFS \
  --enable DEVTMPFS_MOUNT \
  --enable SCSI_UFS_QCOM \
  --enable EXT4_FS \
  --enable EXT4_FS_POSIX_ACL \
  --enable EXT4_FS_SECURITY \
  --enable VFAT_FS \
  --enable NLS_CODEPAGE_437 \
  --enable NLS_ISO8859_1 \
  --enable NLS_UTF8 \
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
  --enable SYSVIPC \
  --enable POSIX_MQUEUE \
  --enable KEYS \
  --enable CHECKPOINT_RESTORE \
  --enable USERFAULTFD \
  --enable IO_URING \
  --enable BINFMT_MISC \
  --enable SECCOMP \
  --enable SECURITY \
  --enable SECURITYFS \
  --enable SECURITY_LANDLOCK \
  --enable SECURITY_APPARMOR \
  --set-str LSM "landlock,lockdown,yama,loadpin,safesetid,apparmor,bpf" \
  --enable CGROUPS \
  --enable MEMCG \
  --enable CGROUP_SCHED \
  --enable FAIR_GROUP_SCHED \
  --enable CFS_BANDWIDTH \
  --enable BLK_CGROUP \
  --enable BLK_DEV_THROTTLING \
  --enable CGROUP_PIDS \
  --enable CGROUP_BPF \
  --enable CGROUP_DEVICE \
  --enable CGROUP_FREEZER \
  --enable CGROUP_HUGETLB \
  --enable CGROUP_CPUACCT \
  --enable CGROUP_PERF \
  --enable CPUSETS \
  --enable CGROUP_NET_PRIO \
  --module NET_CLS_CGROUP \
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
  --enable TMPFS_POSIX_ACL \
  --enable TMPFS_XATTR \
  --enable AUTOFS_FS \
  --module OVERLAY_FS \
  --enable FUSE_PASSTHROUGH \
  --module BTRFS_FS \
  --enable BTRFS_FS_POSIX_ACL \
  --module SQUASHFS \
  --enable SQUASHFS_ZSTD \
  --enable SQUASHFS_XZ \
  --module EROFS_FS \
  --enable MD \
  --module BLK_DEV_DM \
  --module DM_CRYPT \
  --module DM_THIN_PROVISIONING \
  --module DM_SNAPSHOT \
  --module EXFAT_FS \
  --module NTFS3_FS \
  --enable NETWORK_FILESYSTEMS \
  --module CIFS \
  --module NFS_FS \
  --module NFS_V4 \
  --enable NFS_V4_1 \
  --enable NFS_V4_2 \
  --enable NET_CORE \
  --enable TUN \
  --module VETH \
  --module VLAN_8021Q \
  --module BRIDGE \
  --enable BRIDGE_IGMP_SNOOPING \
  --enable BRIDGE_VLAN_FILTERING \
  --module BRIDGE_NETFILTER \
  --module MACVLAN \
  --module MACVTAP \
  --module IPVLAN \
  --module VXLAN \
  --module GENEVE \
  --module DUMMY \
  --module WIREGUARD \
  --module INET_DIAG \
  --module INET_UDP_DIAG \
  --module INET_RAW_DIAG \
  --enable INET_DIAG_DESTROY \
  --module UNIX_DIAG \
  --module PACKET_DIAG \
  --module NETLINK_DIAG \
  --enable NETFILTER \
  --enable NETFILTER_ADVANCED \
  --module NF_CONNTRACK \
  --enable NF_CONNTRACK_EVENTS \
  --enable NF_CONNTRACK_ZONES \
  --enable NF_CONNTRACK_LABELS \
  --module NF_CONNTRACK_FTP \
  --module NF_CONNTRACK_TFTP \
  --module NFNETLINK \
  --module NF_CT_NETLINK \
  --module NF_NAT \
  --module NF_NAT_FTP \
  --module NF_NAT_TFTP \
  --module NF_TABLES \
  --enable NF_TABLES_INET \
  --enable NF_TABLES_NETDEV \
  --module NFT_NUMGEN \
  --module NFT_CT \
  --module NFT_CONNLIMIT \
  --module NFT_LOG \
  --module NFT_LIMIT \
  --module NFT_MASQ \
  --module NFT_REDIR \
  --module NFT_NAT \
  --module NFT_TUNNEL \
  --module NFT_QUOTA \
  --module NFT_REJECT \
  --module NFT_COMPAT \
  --module NFT_HASH \
  --module NFT_FIB_IPV4 \
  --module NFT_FIB_IPV6 \
  --module NFT_FIB_INET \
  --module NFT_XFRM \
  --module NFT_SOCKET \
  --module NFT_TPROXY \
  --module NFT_SYNPROXY \
  --module NFT_DUP_NETDEV \
  --module NFT_FWD_NETDEV \
  --module NF_SOCKET_IPV4 \
  --module NF_SOCKET_IPV6 \
  --module NF_TPROXY_IPV4 \
  --module NF_TPROXY_IPV6 \
  --module IP_SET \
  --module IP_SET_HASH_IP \
  --module IP_SET_HASH_IPPORT \
  --module IP_SET_HASH_NET \
  --module IP_SET_HASH_NETPORT \
  --module IP_SET_LIST_SET \
  --module NETFILTER_XTABLES \
  --enable NETFILTER_XTABLES_LEGACY \
  --module NETFILTER_XT_MARK \
  --module NETFILTER_XT_CONNMARK \
  --module NETFILTER_XT_SET \
  --module NETFILTER_XT_NAT \
  --module NETFILTER_XT_TARGET_MASQUERADE \
  --module NETFILTER_XT_TARGET_REDIRECT \
  --module NETFILTER_XT_TARGET_TPROXY \
  --module NETFILTER_XT_TARGET_CHECKSUM \
  --module NETFILTER_XT_TARGET_CT \
  --module NETFILTER_XT_TARGET_LOG \
  --module NETFILTER_XT_TARGET_NFLOG \
  --module NETFILTER_XT_TARGET_TCPMSS \
  --module NETFILTER_XT_MATCH_ADDRTYPE \
  --module NETFILTER_XT_MATCH_BPF \
  --module NETFILTER_XT_MATCH_COMMENT \
  --module NETFILTER_XT_MATCH_CONNBYTES \
  --module NETFILTER_XT_MATCH_CONNLIMIT \
  --module NETFILTER_XT_MATCH_CONNMARK \
  --module NETFILTER_XT_MATCH_CONNTRACK \
  --module NETFILTER_XT_MATCH_IPRANGE \
  --module NETFILTER_XT_MATCH_IPVS \
  --module NETFILTER_XT_MATCH_LENGTH \
  --module NETFILTER_XT_MATCH_LIMIT \
  --module NETFILTER_XT_MATCH_MAC \
  --module NETFILTER_XT_MATCH_MULTIPORT \
  --module NETFILTER_XT_MATCH_OWNER \
  --module NETFILTER_XT_MATCH_PKTTYPE \
  --module NETFILTER_XT_MATCH_POLICY \
  --module NETFILTER_XT_MATCH_PHYSDEV \
  --module NETFILTER_XT_MATCH_RECENT \
  --module NETFILTER_XT_MATCH_SOCKET \
  --module NETFILTER_XT_MATCH_STATE \
  --module NETFILTER_XT_MATCH_STATISTIC \
  --module NETFILTER_XT_MATCH_TIME \
  --module IP_NF_IPTABLES \
  --module IP_NF_IPTABLES_LEGACY \
  --module IP_NF_FILTER \
  --module IP_NF_NAT \
  --module IP_NF_MANGLE \
  --module IP_NF_RAW \
  --module IP_NF_TARGET_REJECT \
  --module IP6_NF_IPTABLES \
  --module IP6_NF_IPTABLES_LEGACY \
  --module IP6_NF_FILTER \
  --module IP6_NF_NAT \
  --module IP6_NF_MANGLE \
  --module IP6_NF_RAW \
  --module IP6_NF_TARGET_REJECT \
  --module IP_VS \
  --enable IP_VS_IPV6 \
  --enable IP_VS_NFCT \
  --enable IP_VS_PROTO_TCP \
  --enable IP_VS_PROTO_UDP \
  --module IP_VS_RR \
  --module IP_VS_WRR \
  --module IP_VS_SH \
  --enable XFRM \
  --module XFRM_USER \
  --module XFRM_INTERFACE \
  --module INET_ESP \
  --module INET6_ESP \
  --module CRYPTO_GCM \
  --module CRYPTO_SEQIV \
  --module IP_SCTP \
  --module NET_CLS_BPF \
  --module NET_ACT_BPF \
  --enable BPF_STREAM_PARSER \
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
if grep -Eq '^CONFIG_CMDLINE_FORCE=y$' "$LINUX_DIR/.config"; then
  echo "ERROR: CONFIG_CMDLINE_FORCE remained enabled and would override GRUB cgroup/rescue parameters" >&2
  exit 1
fi
for sym in QCOM_WDT NET_SCH_CAKE DEBUG_INFO_BTF DEBUG_INFO_BTF_MODULES BOOTPARAM_HARDLOCKUP_PANIC \
           CC_OPTIMIZE_FOR_PERFORMANCE IKCONFIG_PROC CHECKPOINT_RESTORE USERFAULTFD IO_URING \
           BINFMT_MISC SECCOMP_FILTER SECURITY_APPARMOR CFS_BANDWIDTH BLK_CGROUP BLK_DEV_THROTTLING \
           CGROUP_NET_PRIO NET_CLS_CGROUP TUN OVERLAY_FS FUSE_PASSTHROUGH BTRFS_FS SQUASHFS \
           BLK_DEV_DM DM_THIN_PROVISIONING DM_CRYPT EXFAT_FS NTFS3_FS CIFS NFS_FS NFS_V4 \
           VETH BRIDGE BRIDGE_VLAN_FILTERING BRIDGE_NETFILTER MACVLAN IPVLAN VXLAN WIREGUARD \
           NF_TABLES_NETDEV NFT_FWD_NETDEV NFT_REDIR NFT_TPROXY NFT_SOCKET NFT_FIB_INET \
           NETFILTER_XT_NAT NETFILTER_XT_TARGET_MASQUERADE NETFILTER_XT_TARGET_REDIRECT \
           NETFILTER_XT_TARGET_TPROXY NETFILTER_XT_MATCH_SOCKET NETFILTER_XT_SET IP_SET \
           IP_NF_FILTER IP_NF_NAT IP_NF_MANGLE IP_NF_RAW IP6_NF_FILTER IP6_NF_NAT IP_VS \
           NF_CT_NETLINK INET_DIAG UNIX_DIAG NETLINK_DIAG PACKET_DIAG; do
  grep -Eq "^CONFIG_${sym}=(y|m)" "$LINUX_DIR/.config" || { echo "ERROR: CONFIG_$sym dropped by olddefconfig" >&2; exit 1; }
done
grep -Eq '^CONFIG_BOOTPARAM_SOFTLOCKUP_PANIC=1$' "$LINUX_DIR/.config" || { echo "ERROR: CONFIG_BOOTPARAM_SOFTLOCKUP_PANIC!=1" >&2; exit 1; }
grep -Eq '^CONFIG_PANIC_TIMEOUT=10$' "$LINUX_DIR/.config" || { echo "ERROR: CONFIG_PANIC_TIMEOUT!=10" >&2; exit 1; }
test -f "$LINUX_DIR/arch/arm64/boot/dts/qcom/sm8250-xiaomi-munch.dts"
echo "==> Kernel tree configured at: $LINUX_DIR"
