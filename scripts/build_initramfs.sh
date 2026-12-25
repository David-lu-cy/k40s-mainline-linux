#!/usr/bin/env bash
set -euo pipefail

OUT_DIR="${1:-build/out}"
mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

echo "==> Fetching verified arm64 static BusyBox from Debian Trixie archive..."
python3 - "$STAGE" <<'PY'
import gzip
import hashlib
import struct
import subprocess
import sys
import urllib.request
from pathlib import Path

stage = Path(sys.argv[1])
mirror = "https://deb.debian.org/debian"
pkgs_url = f"{mirror}/dists/trixie/main/binary-arm64/Packages.gz"

with urllib.request.urlopen(pkgs_url, timeout=60) as resp:
    raw_pkgs = gzip.decompress(resp.read()).decode("utf-8", errors="replace")

filename = sha256 = None
for stanza in raw_pkgs.split("\n\n"):
    if "Package: busybox-static\n" in stanza:
        for line in stanza.splitlines():
            if line.startswith("Filename: "):
                filename = line.split(": ", 1)[1].strip()
            elif line.startswith("SHA256: "):
                sha256 = line.split(": ", 1)[1].strip()
        break

if not filename or not sha256:
    raise RuntimeError("Could not locate busybox-static arm64 in Debian trixie Packages.gz")

deb_path = stage / "busybox-static.deb"
with urllib.request.urlopen(f"{mirror}/{filename}", timeout=60) as resp:
    data = resp.read()

actual_sha = hashlib.sha256(data).hexdigest()
if actual_sha != sha256:
    raise RuntimeError(f"SHA256 mismatch for {filename}: {actual_sha} != {sha256}")

deb_path.write_bytes(data)
extract_dir = stage / "deb"
extract_dir.mkdir()
subprocess.run(["dpkg-deb", "-x", str(deb_path), str(extract_dir)], check=True)

bb = extract_dir / "bin" / "busybox"
if not bb.is_file():
    bb = extract_dir / "usr" / "bin" / "busybox"
hdr = bb.read_bytes()[:20]
magic, ei_class, _, _, e_machine = struct.unpack("<4sBB10xHH", hdr)
if magic != b"\x7fELF" or ei_class != 2 or e_machine != 183:
    raise RuntimeError(f"Unexpected ELF header on busybox binary (machine={e_machine})")

target = stage / "busybox-arm64"
target.write_bytes(bb.read_bytes())
target.chmod(0o755)
print(f"Verified arm64 static busybox ({len(data)} bytes .deb)")
PY

ROOT="$STAGE/initramfs"
mkdir -p "$ROOT"/{bin,sbin,etc,proc,sys,dev,run,mnt/root,mnt/backing,usr/share/udhcpc}
cp "$STAGE/busybox-arm64" "$ROOT/bin/busybox"
chmod 0755 "$ROOT/bin/busybox"

for applet in sh ash mount umount switch_root sleep cat echo ls mkdir mknod ln rm cp mv \
              tar gzip gunzip zcat sync chroot \
              dmesg blkid findfs losetup mdev ip ifconfig udhcpd telnetd uname grep sed cut tr; do
  ln -sf busybox "$ROOT/bin/$applet"
done

cat > "$ROOT/etc/udhcpd.conf" <<'EOF'
start           172.16.42.20
end             172.16.42.50
interface       usb0
max_leases      16
option subnet   255.255.255.0
option lease    3600
EOF

cat > "$ROOT/init" <<'EOF'
#!/bin/sh
export PATH=/bin:/sbin

mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
mkdir -p /dev/pts /sys/kernel/config /run
mount -t devpts devpts /dev/pts
mount -t configfs configfs /sys/kernel/config 2>/dev/null || true

echo ""
echo "===================================================="
echo " Redmi K40S (munch) Mainline Linux Initramfs"
echo " Kernel: $(uname -r)"
echo "===================================================="

setup_usb_network() {
  GADGET=/sys/kernel/config/usb_gadget/g1
  UDC="$(ls /sys/class/udc 2>/dev/null | head -n1)"
  [ -z "$UDC" ] && return 1
  mkdir -p "$GADGET/strings/0x409" "$GADGET/configs/c.1/strings/0x409" "$GADGET/functions/ncm.usb0"
  echo 0x1d6b > "$GADGET/idVendor"
  echo 0x0104 > "$GADGET/idProduct"
  echo "munch-mainline" > "$GADGET/strings/0x409/serialnumber"
  echo "Xiaomi" > "$GADGET/strings/0x409/manufacturer"
  echo "Redmi K40S Mainline Linux" > "$GADGET/strings/0x409/product"
  echo "USB NCM Network" > "$GADGET/configs/c.1/strings/0x409/configuration"
  ln -sf "$GADGET/functions/ncm.usb0" "$GADGET/configs/c.1/ncm.usb0" 2>/dev/null || true
  echo "$UDC" > "$GADGET/UDC" 2>/dev/null || true
  sleep 1
  ip link set usb0 up 2>/dev/null || ifconfig usb0 up 2>/dev/null || true
  ip addr add 172.16.42.1/24 dev usb0 2>/dev/null || ifconfig usb0 172.16.42.1 netmask 255.255.255.0 2>/dev/null || true
  mkdir -p /var/lib/misc
  : > /var/lib/misc/udhcpd.leases
  udhcpd /etc/udhcpd.conf 2>/dev/null || true
}

CMDLINE="$(cat /proc/cmdline)"
FORCE_RESCUE=0
case " $CMDLINE " in
  *" munch.rescue=1 "*) FORCE_RESCUE=1 ;;
esac

if [ "$FORCE_RESCUE" -eq 0 ]; then
  echo "[init] Scanning UFS & USB-C OTG storage for LABEL=LINUX_ROOT (up to 15s)..."
  i=0
  ROOT_DEV=""
  while [ "$i" -lt 15 ]; do
    mdev -s 2>/dev/null || true
    ROOT_DEV="$(findfs LABEL=LINUX_ROOT 2>/dev/null || true)"
    if [ -n "$ROOT_DEV" ] && [ -b "$ROOT_DEV" ]; then
      echo "[init] Found rootfs partition: $ROOT_DEV"
      if mount -o rw "$ROOT_DEV" /mnt/root; then
        HEALED=0
        for d in lib sbin bin; do
          if [ -d "/mnt/root/$d" ] && [ ! -L "/mnt/root/$d" ] && [ -d "/mnt/root/usr/$d" ]; then
            echo "[init] Healing broken usr-merge directory /$d -> symlink usr/$d..."
            cp -a "/mnt/root/$d/." "/mnt/root/usr/$d/" 2>/dev/null || true
            rm -rf "/mnt/root/$d"
            ln -s "usr/$d" "/mnt/root/$d"
            HEALED=1
          fi
        done
        if [ -x /mnt/root/sbin/init ] || [ -L /mnt/root/sbin/init ]; then
          EFI_DEV="$(findfs LABEL=MUNCHEFI 2>/dev/null || true)"
          INSTALLED_ANY=0
          if [ -n "$EFI_DEV" ] && mount -t vfat -o rw "$EFI_DEV" /mnt/backing 2>/dev/null; then
            for pkg in /mnt/backing/[Aa][Uu][Tt][Oo][Ii][Nn][Ss][Tt]/*.[Tt][Gg][Zz] /mnt/backing/[Aa][Uu][Tt][Oo][Ii][Nn][Ss][Tt]/*.tar.gz; do
              [ -f "$pkg" ] || continue
              echo "[init] Auto-installing $(basename "$pkg") into rootfs..."
              if tar -xzf "$pkg" -C /mnt/root; then
                rm -f "$pkg"
                INSTALLED_ANY=1
              fi
            done
            for d in lib sbin bin; do
              if [ -d "/mnt/root/$d" ] && [ ! -L "/mnt/root/$d" ] && [ -d "/mnt/root/usr/$d" ]; then
                cp -a "/mnt/root/$d/." "/mnt/root/usr/$d/" 2>/dev/null || true
                rm -rf "/mnt/root/$d"
                ln -s "usr/$d" "/mnt/root/$d"
                HEALED=1
              fi
            done
            sync
            umount /mnt/backing 2>/dev/null || true
          fi
          KREL="$(uname -r)"
          if [ "$INSTALLED_ANY" -eq 1 ] || [ "$HEALED" -eq 1 ] || [ ! -f "/mnt/root/usr/lib/modules/$KREL/modules.dep" ]; then
            chroot /mnt/root /usr/sbin/depmod -a "$KREL" 2>/dev/null || chroot /mnt/root /sbin/depmod -a "$KREL" 2>/dev/null || true
          fi
          rm -f /mnt/root/tmp/kernel-modules-munch.tar.zst /mnt/root/tmp/munch-efi-super.img.zst /mnt/root/tmp/munch-efi-super.img 2>/dev/null || true
          # BusyBox mdev defaults /dev/null to 0660; ensure world-writable character nodes before switch_root so early non-root dbus.service never hits EACCES
          chmod 0666 /dev/null /dev/zero /dev/full /dev/random /dev/urandom /dev/tty /dev/ptmx 2>/dev/null || true
          sync
          echo "[init] Switching root into $ROOT_DEV..."
          umount -l /dev/pts /sys/kernel/config 2>/dev/null || true
          exec switch_root /mnt/root /sbin/init
        fi
      fi
      umount /mnt/root 2>/dev/null || true
    fi

    for dev in /dev/sd*[0-9]; do
      [ -b "$dev" ] || continue
      if mount -o rw "$dev" /mnt/backing 2>/dev/null; then
        if [ -f /mnt/backing/linux/rootfs.img ]; then
          echo "[init] Found loop image /linux/rootfs.img on $dev"
          if mount -o loop,rw /mnt/backing/linux/rootfs.img /mnt/root && { [ -x /mnt/root/sbin/init ] || [ -L /mnt/root/sbin/init ]; }; then
            mkdir -p /mnt/root/run/host-backing
            mount --move /mnt/backing /mnt/root/run/host-backing 2>/dev/null || true
            umount -l /dev/pts /sys/kernel/config 2>/dev/null || true
            exec switch_root /mnt/root /sbin/init
          fi
        fi
        umount /mnt/backing 2>/dev/null || true
      fi
    done

    i=$((i + 1))
    sleep 1
  done
fi

echo "[init] Rootfs (LABEL=LINUX_ROOT) not found or rescue requested."
echo "[init] Starting USB NCM rescue network at 172.16.42.1 (telnet port 23)..."
setup_usb_network || true
telnetd -l /bin/sh -b 172.16.42.1 2>/dev/null || telnetd -l /bin/sh 2>/dev/null || true
echo "[init] Connect USB cable to PC -> 'telnet 172.16.42.1' for live root shell."
exec /bin/sh
EOF
chmod 0755 "$ROOT/init"

(cd "$ROOT" && find . -print0 | cpio --null -o -H newc | gzip -9 > "$OUT_DIR/initramfs.cpio.gz")

EMPTY_DIR="$STAGE/empty"
mkdir -p "$EMPTY_DIR"
(cd "$EMPTY_DIR" && find . -mindepth 1 -print0 | cpio --null -o -H newc | gzip -9 > "$OUT_DIR/empty-ramdisk.cpio.gz")

echo "==> Built initramfs: $OUT_DIR/initramfs.cpio.gz ($(du -h "$OUT_DIR/initramfs.cpio.gz" | cut -f1))"
