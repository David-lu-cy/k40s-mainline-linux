#!/usr/bin/env bash
set -euo pipefail

WORK_DIR="${1:-build}"
KERNEL_GIT_URL="${KERNEL_GIT_URL:-}"
KERNEL_REF="${KERNEL_REF:-}"

mkdir -p "$WORK_DIR"
WORK_DIR="$(cd "$WORK_DIR" && pwd)"
LINUX_DIR="$WORK_DIR/linux"

echo "==> Fetching community SM8250 / alioth pmaports metadata..."
if [[ ! -d "$WORK_DIR/pmaports-alioth" ]]; then
  git clone --depth=1 https://github.com/nasaarmas/pmaports-alioth.git "$WORK_DIR/pmaports-alioth"
fi

APKBUILD_PATH="$(find "$WORK_DIR/pmaports-alioth" -maxdepth 3 -path '*/linux-*/APKBUILD' | head -n1 || true)"
if [[ -z "$APKBUILD_PATH" ]]; then
  echo "==> No linux-* APKBUILD in pmaports-alioth; falling back to upstream postmarketOS pmaports..."
  if [[ ! -d "$WORK_DIR/pmaports" ]]; then
    git clone --depth=1 https://gitlab.postmarketos.org/postmarketOS/pmaports.git "$WORK_DIR/pmaports"
  fi
  APKBUILD_PATH="$(find "$WORK_DIR/pmaports/device" -maxdepth 3 -name APKBUILD -path '*linux-postmarketos-qcom-sm8250*' | head -n1)"
fi

APK_DIR="$(cd "$(dirname "$APKBUILD_PATH")" && pwd)"
echo "==> Using kernel package definition: $APKBUILD_PATH"

eval "$(
  env -i PATH="$PATH" APK_DIR="$APK_DIR" sh -c '
    CARCH=aarch64
    cd "$APK_DIR"
    . ./APKBUILD
    printf "APK_URL=%s\n" "${url:-}"
    printf "APK_SOURCE_B64=%s\n" "$(printf "%s" "${source:-}" | base64 | tr -d "\n")"
  '
)"
APK_SOURCE="$(printf '%s' "$APK_SOURCE_B64" | base64 -d)"

rm -rf "$LINUX_DIR"
mkdir -p "$LINUX_DIR"

if [[ -n "$KERNEL_GIT_URL" ]]; then
  echo "==> Cloning override kernel tree: $KERNEL_GIT_URL (${KERNEL_REF:-default})"
  if [[ -n "$KERNEL_REF" ]]; then
    git clone --depth=1 --branch "$KERNEL_REF" "$KERNEL_GIT_URL" "$LINUX_DIR"
  else
    git clone --depth=1 "$KERNEL_GIT_URL" "$LINUX_DIR"
  fi
else
  ARCHIVE_URL=""
  for token in $APK_SOURCE; do
    candidate="$token"
    [[ "$token" == *"::"* ]] && candidate="${token#*::}"
    if [[ "$candidate" =~ ^https?://.*\.(tar\.gz|tar\.xz|tar\.bz2|tgz)$ ]]; then
      ARCHIVE_URL="$candidate"
      break
    fi
  done

  if [[ -z "$ARCHIVE_URL" ]]; then
    echo "ERROR: Could not extract kernel tarball URL from $APKBUILD_PATH" >&2
    exit 1
  fi

  ARCHIVE_FILE="$WORK_DIR/kernel-src-archive"
  echo "==> Downloading kernel archive: $ARCHIVE_URL"
  curl -fL --retry 3 -o "$ARCHIVE_FILE" "$ARCHIVE_URL"
  tar -xf "$ARCHIVE_FILE" -C "$LINUX_DIR" --strip-components=1
  rm -f "$ARCHIVE_FILE"
fi

declare -A APPLIED_PATCHES=()
apply_once() {
  local p="$1"
  local rp
  rp="$(realpath "$p")"
  [[ -n "${APPLIED_PATCHES[$rp]:-}" ]] && return 0
  echo "==> Applying patch: $(basename "$p")"
  patch -d "$LINUX_DIR" -p1 < "$p"
  APPLIED_PATCHES["$rp"]=1
}

for token in $APK_SOURCE; do
  local_name="${token%%::*}"
  if [[ "$local_name" == *.patch && -f "$APK_DIR/$local_name" ]]; then
    apply_once "$APK_DIR/$local_name"
  fi
done

shopt -s nullglob
if [[ "${#APPLIED_PATCHES[@]}" -eq 0 ]]; then
  for p in "$APK_DIR"/*.patch; do
    apply_once "$p"
  done
fi
for p in "$WORK_DIR"/pmaports-alioth/*/*.patch; do
  apply_once "$p"
done
shopt -u nullglob

shopt -s nullglob
for dts in "$APK_DIR"/*.dts "$APK_DIR"/*.dtsi "$WORK_DIR"/pmaports-alioth/*/*.dts "$WORK_DIR"/pmaports-alioth/*/*.dtsi; do
  echo "==> Copying extra DTS file: $(basename "$dts")"
  cp -f "$dts" "$LINUX_DIR/arch/arm64/boot/dts/qcom/"
done
shopt -u nullglob

CONFIG_FILE="$(find "$APK_DIR" "$WORK_DIR/pmaports-alioth" -maxdepth 3 -name 'config-*.aarch64' | head -n1 || true)"
if [[ -n "$CONFIG_FILE" ]]; then
  echo "==> Installing base kernel config: $CONFIG_FILE"
  cp -f "$CONFIG_FILE" "$LINUX_DIR/.config"
else
  echo "==> Generating base defconfig + sm8250 config..."
  make -C "$LINUX_DIR" ARCH=arm64 defconfig
fi

echo "==> Enforcing built-in boot, UFS, USB OTG, USB gadget, SimpleFB, and systemd options..."
CFG="$LINUX_DIR/scripts/config"
"$CFG" --file "$LINUX_DIR/.config" \
  --enable BLK_DEV_INITRD \
  --enable DEVTMPFS \
  --enable DEVTMPFS_MOUNT \
  --enable SCSI \
  --enable BLK_DEV_SD \
  --enable SCSI_UFS_QCOM \
  --enable PHY_QCOM_QMP \
  --enable PHY_QCOM_QMP_UFS \
  --enable PHY_QCOM_QMP_USB \
  --enable PHY_QCOM_SNPS_FEMTO_V2 \
  --enable USB \
  --enable USB_XHCI_HCD \
  --enable USB_XHCI_PLATFORM \
  --enable USB_DWC3 \
  --enable USB_DWC3_QCOM \
  --enable USB_DWC3_DUAL_ROLE \
  --enable USB_STORAGE \
  --enable USB_UAS \
  --enable USB_GADGET \
  --enable USB_CONFIGFS \
  --enable USB_CONFIGFS_NCM \
  --enable USB_CONFIGFS_RNDIS \
  --enable USB_CONFIGFS_ECM \
  --enable BLK_DEV_LOOP \
  --enable EXT4_FS \
  --enable VFAT_FS \
  --enable NLS_CODEPAGE_437 \
  --enable NLS_ISO8859_1 \
  --enable SYSFB_SIMPLEFB \
  --enable DRM_SIMPLEDRM \
  --enable DRM_FBDEV_EMULATION \
  --enable FRAMEBUFFER_CONSOLE \
  --enable VT \
  --enable VT_CONSOLE \
  --enable CGROUPS \
  --enable CGROUP_SCHED \
  --enable CGROUP_PIDS \
  --enable CGROUP_BPF \
  --enable MEMCG \
  --enable NAMESPACES \
  --enable USER_NS \
  --enable PID_NS \
  --enable NET_NS \
  --enable INOTIFY_USER \
  --enable SIGNALFD \
  --enable TIMERFD \
  --enable EPOLL \
  --enable TMPFS \
  --enable TMPFS_POSIX_ACL \
  --enable TMPFS_XATTR \
  --enable SECCOMP \
  --enable AUTOFS_FS \
  --enable OVERLAY_FS \
  --enable PACKET \
  --enable UNIX \
  --enable INET \
  --enable IPV6

make -C "$LINUX_DIR" ARCH=arm64 olddefconfig
echo "==> Kernel tree ready at: $LINUX_DIR"
