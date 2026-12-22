#!/usr/bin/env bash
set -euo pipefail

KERNEL_IMAGE="${1:?Usage: build_uefi_and_efi_super.sh <Image> <dtb> <initramfs.cpio.gz> <out_dir>}"
DTB_FILE="${2:?}"
INITRAMFS_FILE="${3:?}"
OUT_DIR="${4:?}"

mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

echo "==> Building standalone BootShim (FD_BASE=0xCE000000, FD_SIZE=0x00700000) & fetching munch_UEFI.fd..."
git clone --depth=1 https://github.com/0xSelenicDove/edk2-msm-munch.git "$STAGE/edk2-munch"
make -C "$STAGE/edk2-munch/tools/BootShim" \
  CROSS_COMPILE=aarch64-linux-gnu- \
  UEFI_BASE=0xCE000000 \
  UEFI_SIZE=0x00700000

UEFI_ZIP_URL="https://github.com/0xSelenicDove/edk2-msm-munch/releases/download/munch-uefi-c5189007d8f73f1a09a884ec9d618f3ede54d64f/uefi-installer-munch.zip"
curl -fL --retry 3 -o "$STAGE/uefi-installer-munch.zip" "$UEFI_ZIP_URL"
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

mkbootimg \
  --header_version 3 \
  --kernel "$STAGE/uefi-kernel.gz" \
  --ramdisk "$STAGE/empty.cpio.gz" \
  --os_version 14.0.0 \
  --os_patch_level 2026-01 \
  -o "$OUT_DIR/uefi-munch-boot.img"

echo "==> Building standalone ARM64 GRUB EFI & 4096-sector FAT32 super partition image (MUNCHEFI)..."
cat > "$STAGE/grub.cfg" <<'EOF'
set timeout=2
set default=0

menuentry "Redmi K40S Mainline Linux 7.4 (224GB UFS Native)" {
    search --no-floppy --label MUNCHEFI --set=root
    echo "Loading K40S mainline Device Tree & Linux 7.4 kernel..."
    devicetree /boot/sm8250-xiaomi-munch.dtb
    linux /boot/Image console=tty0 earlycon clk_ignore_unused pd_ignore_unused root=LABEL=LINUX_ROOT rootwait rw
    initrd /boot/initramfs.cpio.gz
}

menuentry "Redmi K40S USB Rescue Shell (172.16.42.1:23)" {
    search --no-floppy --label MUNCHEFI --set=root
    devicetree /boot/sm8250-xiaomi-munch.dtb
    linux /boot/Image console=tty0 earlycon clk_ignore_unused pd_ignore_unused munch.rescue=1
    initrd /boot/initramfs.cpio.gz
}
EOF

grub-mkstandalone \
  -O arm64-efi \
  -o "$STAGE/BOOTAA64.EFI" \
  --modules="part_gpt fat ext2 normal boot linux fdt search search_label search_fs_uuid configfile echo test sleep gzio" \
  "boot/grub/grub.cfg=$STAGE/grub.cfg"

EFI_IMG="$STAGE/munch-efi-super.img"
truncate -s 192M "$EFI_IMG"
# K40S UFS logical block size is 4096 bytes; FAT32 MUST use -S 4096
mkfs.vfat -F 32 -S 4096 -n MUNCHEFI "$EFI_IMG"

export MTOOLS_SKIP_CHECK=1
mmd -i "$EFI_IMG" ::/EFI ::/EFI/BOOT ::/boot
mcopy -i "$EFI_IMG" "$STAGE/BOOTAA64.EFI" ::/EFI/BOOT/BOOTAA64.EFI
mcopy -i "$EFI_IMG" "$STAGE/grub.cfg" ::/EFI/BOOT/grub.cfg
mcopy -i "$EFI_IMG" "$KERNEL_IMAGE" ::/boot/Image
mcopy -i "$EFI_IMG" "$DTB_FILE" ::/boot/sm8250-xiaomi-munch.dtb
mcopy -i "$EFI_IMG" "$INITRAMFS_FILE" ::/boot/initramfs.cpio.gz

zstd -T0 -10 --rm "$EFI_IMG" -o "$OUT_DIR/munch-efi-super.img.zst"
echo "==> Built UEFI boot & MUNCHEFI super image in $OUT_DIR"
