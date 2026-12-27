#!/usr/bin/env bash
set -euo pipefail

KERNEL_IMAGE="${1:?Usage: build_uefi_and_efi_super.sh <Image> <dtb> <initramfs.cpio.gz> <out_dir>}"
DTB_FILE="${2:?}"
INITRAMFS_FILE="${3:?}"
OUT_DIR="${4:?}"

mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"
STAGE="$(mktemp -d)"
LOOP_DEV=""
cleanup_uefi() {
  sudo umount -lf "$STAGE/efi_mnt" 2>/dev/null || true
  if [[ -n "$LOOP_DEV" ]]; then
    sudo losetup -d "$LOOP_DEV" 2>/dev/null || true
  fi
  rm -rf "$STAGE"
}
trap cleanup_uefi EXIT

echo "==> Building standalone BootShim (FD_BASE=0xCE000000, FD_SIZE=0x00700000) & fetching munch_UEFI.fd..."
# 12GB-unlocked UEFI fork (adds DDR 0x200000000-0x380000000 to munch memory map)
EDK2_REPO="David-lu-cy/edk2-msm-munch"
EDK2_COMMIT="2992b3e3dbe9fa89575f37530539671a57f738c1"
EDK2_TAG="munch-uefi-${EDK2_COMMIT}"
UEFI_ZIP_SHA256="63f2a276cf55f2f390b52c43f17c6801297a58e89533a18daac7755f76a7a9b9"

mkdir -p "$STAGE/edk2-munch"
git -C "$STAGE/edk2-munch" init -q
git -C "$STAGE/edk2-munch" remote add origin "https://github.com/${EDK2_REPO}.git"
git -C "$STAGE/edk2-munch" fetch --depth=1 origin "$EDK2_COMMIT"
git -C "$STAGE/edk2-munch" checkout -q FETCH_HEAD
[[ "$(git -C "$STAGE/edk2-munch" rev-parse HEAD)" == "$EDK2_COMMIT" ]]

make -C "$STAGE/edk2-munch/tools/BootShim" \
  CROSS_COMPILE=aarch64-linux-gnu- \
  UEFI_BASE=0xCE000000 \
  UEFI_SIZE=0x00700000 \
  BootShim.bin

UEFI_ZIP_URL="https://github.com/${EDK2_REPO}/releases/download/${EDK2_TAG}/uefi-installer-munch.zip"
curl -fL --retry 3 -o "$STAGE/uefi-installer-munch.zip" "$UEFI_ZIP_URL"
echo "${UEFI_ZIP_SHA256}  $STAGE/uefi-installer-munch.zip" | sha256sum -c -
python3 - "$STAGE/uefi-installer-munch.zip" "$STAGE/munch_UEFI.fd" <<'PY'
import sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as zf:
    data = zf.read("munch_UEFI.fd")
open(sys.argv[2], "wb").write(data)
print(f"Extracted munch_UEFI.fd ({len(data):,} bytes)")
PY

cat "$STAGE/edk2-munch/tools/BootShim/BootShim.bin" "$STAGE/munch_UEFI.fd" | gzip -9 > "$STAGE/uefi-kernel.gz"
EMPTY_DIR="$STAGE/empty" && mkdir -p "$EMPTY_DIR"
(cd "$EMPTY_DIR" && find . -mindepth 1 -print0 | cpio --null -o -H newc | gzip -9 > "$STAGE/empty.cpio.gz")

python3 - "$STAGE/uefi-kernel.gz" "$STAGE/empty.cpio.gz" "$OUT_DIR/uefi-munch-boot.img" <<'PY'
import struct, sys
from pathlib import Path

kernel = Path(sys.argv[1]).read_bytes()
ramdisk = Path(sys.argv[2]).read_bytes()
out = Path(sys.argv[3])

def pad4096(b: bytes) -> bytes:
    rem = len(b) % 4096
    return b if rem == 0 else b + b"\x00" * (4096 - rem)

# Exact Android Boot Image Header v3 matching K40S stock boot_a.img (hdr_sz=1580, osv=0x1a000193, page=4096)
hdr = struct.pack(
    "<8s9I1536s",
    b"ANDROID!",
    len(kernel),
    len(ramdisk),
    0x1A000193,
    1580,
    0, 0, 0, 0,
    3,
    b"",
)
assert len(hdr) == 1580
img = pad4096(hdr) + pad4096(kernel) + pad4096(ramdisk)
out.write_bytes(img)
print(f"Packed Header v3 boot.img: {out} ({len(img):,} bytes)")
PY

echo "==> Building standalone ARM64 GRUB EFI & 4096-sector FAT32 super partition image (MUNCHEFI)..."
cat > "$STAGE/grub.cfg" <<'EOF'
set timeout=2
set default=0

menuentry "Redmi K40S Mainline Linux 7.4 (224GB UFS Native)" {
    search --no-floppy --label MUNCHEFI --set=root
    echo "Loading K40S mainline Device Tree & Linux 7.4 kernel..."
    devicetree /boot/sm8250-xiaomi-munch.dtb
    linux /boot/Image console=tty0 earlycon clk_ignore_unused pd_ignore_unused regulator_ignore_unused irqchip.gicv3_pseudo_nmi=1 cgroup_no_v1=all systemd.unified_cgroup_hierarchy=1 transparent_hugepage=madvise root=LABEL=LINUX_ROOT rootwait rw
    initrd /boot/initramfs.cpio.gz
}

menuentry "Redmi K40S Mainline Linux 7.4 (Power-Managed Domains Test)" {
    search --no-floppy --label MUNCHEFI --set=root
    devicetree /boot/sm8250-xiaomi-munch.dtb
    linux /boot/Image console=tty0 irqchip.gicv3_pseudo_nmi=1 cgroup_no_v1=all systemd.unified_cgroup_hierarchy=1 transparent_hugepage=madvise root=LABEL=LINUX_ROOT rootwait rw
    initrd /boot/initramfs.cpio.gz
}

menuentry "Redmi K40S Mainline Linux 7.4 (USB-C Host / OTG Mode)" {
    search --no-floppy --label MUNCHEFI --set=root
    devicetree /boot/sm8250-xiaomi-munch-host.dtb
    linux /boot/Image console=tty0 earlycon clk_ignore_unused pd_ignore_unused regulator_ignore_unused irqchip.gicv3_pseudo_nmi=1 cgroup_no_v1=all systemd.unified_cgroup_hierarchy=1 transparent_hugepage=madvise root=LABEL=LINUX_ROOT rootwait rw
    initrd /boot/initramfs.cpio.gz
}

menuentry "Redmi K40S USB Rescue Shell (172.16.42.1:23)" {
    search --no-floppy --label MUNCHEFI --set=root
    devicetree /boot/sm8250-xiaomi-munch.dtb
    linux /boot/Image console=tty0 earlycon clk_ignore_unused pd_ignore_unused regulator_ignore_unused irqchip.gicv3_pseudo_nmi=1 munch.rescue=1
    initrd /boot/initramfs.cpio.gz
}
EOF

# Embed a chain-loader stub without unquoted parentheses so GRUB's parser loads /EFI/BOOT/grub.cfg cleanly
cat > "$STAGE/grub-embed.cfg" <<'EOF'
search --no-floppy --label MUNCHEFI --set=root
if [ -f /EFI/BOOT/grub.cfg ]; then
    configfile /EFI/BOOT/grub.cfg
fi
EOF
cat "$STAGE/grub.cfg" >> "$STAGE/grub-embed.cfg"
grub-script-check "$STAGE/grub.cfg"
grub-script-check "$STAGE/grub-embed.cfg"

grub-mkstandalone \
  -O arm64-efi \
  -o "$STAGE/BOOTAA64.EFI" \
  --modules="part_gpt fat ext2 efi_gop normal boot linux fdt search search_label search_fs_uuid configfile echo test sleep gzio" \
  "boot/grub/grub.cfg=$STAGE/grub-embed.cfg"

EFI_IMG="$STAGE/munch-efi-super.img"
# FAT32 requires >=65,525 clusters; at 4096B/sector (-S 4096 -s 1), 512 MiB yields ~130k clusters
truncate -s 512M "$EFI_IMG"
mkfs.vfat -F 32 -S 4096 -s 1 -n MUNCHEFI "$EFI_IMG"

mkdir -p "$STAGE/efi_mnt"
LOOP_DEV="$(sudo losetup --find --show --sector-size 4096 "$EFI_IMG")"
sudo mount -t vfat "$LOOP_DEV" "$STAGE/efi_mnt"
sudo mkdir -p "$STAGE/efi_mnt/EFI/BOOT" "$STAGE/efi_mnt/boot" "$STAGE/efi_mnt/autoinst"
sudo cp -f "$STAGE/BOOTAA64.EFI" "$STAGE/efi_mnt/EFI/BOOT/BOOTAA64.EFI"
sudo cp -f "$STAGE/grub.cfg" "$STAGE/efi_mnt/EFI/BOOT/grub.cfg"
sudo cp -f "$KERNEL_IMAGE" "$STAGE/efi_mnt/boot/Image"
# Patch DTB: in Linux 7.4 dwc3-qcom-legacy + qcom-smbx-charger, extcon APSD & deferred pm8150b-typec
# clear QSCRATCH UTMI_OTG_VBUS_VALID and prevent USB NCM enumeration; remove extcon/usb-role-switch
# for deterministic peripheral NCM by default, and provide a companion host DTB for Type-C OTG drives/DisplayLink.
dtc -I dtb -O dtb -p 1024 "$DTB_FILE" -o "$STAGE/munch-patched.dtb"
fdtput -d "$STAGE/munch-patched.dtb" /soc@0/usb@a6f8800 extcon || true
fdtput -d "$STAGE/munch-patched.dtb" /soc@0/usb@a6f8800/usb@a600000 usb-role-switch || true
fdtput -t s "$STAGE/munch-patched.dtb" /soc@0/usb@a6f8800/usb@a600000 dr_mode peripheral
fdtput -t s "$STAGE/munch-patched.dtb" /soc@0/remoteproc@5c00000 status fail
cp -f "$STAGE/munch-patched.dtb" "$STAGE/munch-host.dtb"
fdtput -t s "$STAGE/munch-host.dtb" /soc@0/usb@a6f8800/usb@a600000 dr_mode host
sudo cp -f "$STAGE/munch-patched.dtb" "$STAGE/efi_mnt/boot/sm8250-xiaomi-munch.dtb"
sudo cp -f "$STAGE/munch-host.dtb" "$STAGE/efi_mnt/boot/sm8250-xiaomi-munch-host.dtb"
sudo cp -f "$INITRAMFS_FILE" "$STAGE/efi_mnt/boot/initramfs.cpio.gz"
sudo sync
sudo umount "$STAGE/efi_mnt"
sudo losetup -d "$LOOP_DEV"
LOOP_DEV=""

zstd -T0 -10 --rm "$EFI_IMG" -o "$OUT_DIR/munch-efi-super.img.zst"
echo "==> Built UEFI boot & MUNCHEFI super image in $OUT_DIR"
