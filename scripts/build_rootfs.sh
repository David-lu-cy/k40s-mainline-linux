#!/usr/bin/env bash
# Build Debian 13 (trixie) arm64 rootfs for Redmi K40S (munch).
# Supports both single-step local execution and split parallel CI execution:
#   All-in-one: build_rootfs.sh <modules_dir> <modem_bins_dir> <out_dir> [ui_mode]
#   Stage 1:    build_rootfs.sh --stage base <modem_bins_dir> <out_dir> [ui_mode]
#   Stage 2:    build_rootfs.sh --stage assemble <base_tar_zst> <modules_dir> <out_dir> [ui_mode]
set -euo pipefail

SUITE="trixie"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SSH_AUTHORIZED_KEY="${SSH_AUTHORIZED_KEY:-}"
ENABLE_DOCKER="${ENABLE_DOCKER:-1}"

STAGE_MODE="all"
if [[ "${1:-}" == "--stage" ]]; then
  STAGE_MODE="${2:?Missing stage name (base|assemble)}"
  shift 2
fi

MNT=""
WORK_DIR=""
cleanup() {
  if [[ -n "$MNT" && -d "$MNT" ]]; then
    for sub in dev/pts dev proc sys run; do
      sudo umount -lf "$MNT/$sub" 2>/dev/null || true
    done
    sudo umount -lf "$MNT" 2>/dev/null || true
    rmdir "$MNT" 2>/dev/null || true
  fi
  if [[ -n "$WORK_DIR" && -d "$WORK_DIR" ]]; then
    sudo rm -rf "$WORK_DIR" 2>/dev/null || true
  fi
}
trap cleanup EXIT

populate_base_tree() {
  local root_dir="$1" modem_bins="$2" ui_mode="$3"

  if [[ ! -e "/usr/share/debootstrap/scripts/$SUITE" ]]; then
    sudo ln -sf /usr/share/debootstrap/scripts/sid "/usr/share/debootstrap/scripts/$SUITE"
  fi

  echo "==> Running Debian 13 ($SUITE / arm64) debootstrap..."
  local keyring_arg=()
  [[ -f /usr/share/keyrings/debian-archive-keyring.gpg ]] && keyring_arg=(--keyring=/usr/share/keyrings/debian-archive-keyring.gpg)
  sudo debootstrap "${keyring_arg[@]}" --arch=arm64 --components=main,contrib,non-free-firmware "$SUITE" "$root_dir" https://deb.debian.org/debian

  echo "==> Copying repository overlay & SDX55M modem binaries..."
  sudo mkdir -p "$root_dir/lib/modules" \
    "$root_dir/lib/firmware/qcom/sm8250/xiaomi/munch" \
    "$root_dir/lib/firmware/qcom/sdx55m" \
    "$root_dir/boot"
  sudo cp -a "$REPO_ROOT/overlay/." "$root_dir/"
  sudo find "$root_dir/usr/local" -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true
  sudo cp -f "$modem_bins"/* "$root_dir/usr/local/sbin/"
  sudo chmod 0755 \
    "$root_dir/usr/local/bin/munch-dashboard.py" \
    "$root_dir/usr/local/bin/munch-desktop-ctl" \
    "$root_dir/etc/munch-desktop/labwc/autostart" \
    "$root_dir/usr/local/sbin/"*

  for sub in proc sys dev dev/pts; do
    sudo mkdir -p "$root_dir/$sub"
  done
  sudo mount -t proc proc "$root_dir/proc"
  sudo mount -t sysfs sysfs "$root_dir/sys"
  sudo mount --bind /dev "$root_dir/dev"
  sudo mount --bind /dev/pts "$root_dir/dev/pts"
  sudo rm -f "$root_dir/etc/resolv.conf"
  sudo cp -L /etc/resolv.conf "$root_dir/etc/resolv.conf"

  echo "==> Installing packages, NTP/DNS daemons, hardened SSH, and systemd services ($ui_mode)..."
  sudo chroot "$root_dir" /bin/bash -euo pipefail -s "$ui_mode" "$SSH_AUTHORIZED_KEY" "$ENABLE_DOCKER" <<'CHROOT_EOF'
UI_MODE="$1"
INJECTED_SSH_KEY="$2"
ENABLE_DOCKER="$3"
export DEBIAN_FRONTEND=noninteractive

cat > /usr/sbin/policy-rc.d <<'EOF'
#!/bin/sh
exit 101
EOF
chmod 0755 /usr/sbin/policy-rc.d

apt-get update
apt-get install -y --no-install-recommends \
  systemd-sysv systemd-timesyncd systemd-resolved udev dbus sudo openssh-server \
  apparmor network-manager dnsmasq-base nftables iproute2 iputils-ping curl ca-certificates \
  kmod wireless-regdb wpasupplicant iw alsa-utils bluez python3 jq htop btop \
  nano less parted e2fsprogs dosfstools util-linux zstd

for opt_pkg in protection-domain-mapper rmtfs tqftpserv qrtr-tools libqmi-utils \
               alsa-ucm-conf firmware-qcom-soc firmware-ath11k; do
  if apt-cache show "$opt_pkg" >/dev/null 2>&1; then
    apt-get install -y --no-install-recommends "$opt_pkg" || true
  fi
done

# Never let stock rmtfs touch physical EFS partitions, nor stock tqftpserv (v1) collide with tqftpserv-v3 (v3)
systemctl disable rmtfs.service tqftpserv.service 2>/dev/null || true
systemctl mask rmtfs.service tqftpserv.service 2>/dev/null || true

if [[ "$UI_MODE" == "dashboard-a" ]]; then
  apt-get install -y --no-install-recommends \
    seatd cage cog wlopm wlr-randr bubblewrap xdg-dbus-proxy \
    libwpebackend-fdo-1.0-1 libgl1-mesa-dri \
    libegl-mesa0 mesa-vulkan-drivers fonts-noto-cjk
  apt-get install -y --no-install-recommends chromium chromium-sandbox || \
    echo "Chromium unavailable, using Cog for the kiosk" >&2
  systemctl enable seatd.service munch-kiosk.service
fi

if [[ "$UI_MODE" == "dashboard-a" || "$UI_MODE" == "remote-desktop" ]]; then
  apt-get install -y --no-install-recommends \
    labwc wayvnc foot waybar fuzzel wl-clipboard dbus-daemon openssl \
    wlr-randr fonts-noto-cjk xdg-utils libgl1-mesa-dri libegl-mesa0
  systemctl enable munch-desktop.service
fi

if ! id -u linux >/dev/null 2>&1; then
  useradd -m -s /bin/bash -G sudo,adm,video,render,input,audio,plugdev,netdev linux
  groupadd -f seat && usermod -aG seat linux
fi
if ! id -u munch-dash >/dev/null 2>&1; then
  useradd -r -s /usr/sbin/nologin -d /var/lib/munch-dashboard -G input,video munch-dash
fi
mkdir -p /var/lib/munch-dashboard /etc/munch-dashboard
chown munch-dash:munch-dash /var/lib/munch-dashboard
chmod 0700 /var/lib/munch-dashboard
chown root:munch-dash /etc/munch-dashboard
chmod 0750 /etc/munch-dashboard

echo "linux ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/90-linux-nopasswd
chmod 0440 /etc/sudoers.d/90-linux-nopasswd
passwd -l root

if [[ -n "$INJECTED_SSH_KEY" ]]; then
  install -d -m 0700 -o linux -g linux /home/linux/.ssh
  printf '%s\n' "$INJECTED_SSH_KEY" > /home/linux/.ssh/authorized_keys
  chown linux:linux /home/linux/.ssh/authorized_keys
  chmod 0600 /home/linux/.ssh/authorized_keys
  passwd -l linux
else
  # Allow initial login strictly over physical USB NCM cable, and force immediate password change
  echo "linux:linux" | chpasswd
  chage -d 0 linux
  cat >> /etc/ssh/sshd_config.d/20-hardening.conf <<'EOF'

Match Address 172.16.42.0/24,127.0.0.1,::1
    PasswordAuthentication yes
EOF
fi

if [[ "$ENABLE_DOCKER" == "1" && -x /usr/local/sbin/munch-install-docker-ce.sh ]]; then
  /usr/local/sbin/munch-install-docker-ce.sh --chroot-build
fi

systemctl enable ssh.service 2>/dev/null || systemctl enable sshd.service 2>/dev/null || true
systemctl enable NetworkManager.service apparmor.service nftables.service systemd-timesyncd.service systemd-resolved.service fstrim.timer
# munch-modem.service is intentionally NOT enabled by default so SIM-less devices never poll modem at boot
systemctl enable \
  munch-growfs.service \
  munch-ssh-keygen.service \
  munch-zram.service \
  munch-usb-gadget.service \
  munch-usb-dhcp.service \
  munch-charge-guard.service \
  munch-control-helper.service \
  munch-dashboard.service \
  munch-tqftpserv-v3.service \
  munch-modem-poweroff.service

apt-get clean
# Purge cloned host keys & machine-id so every device generates unique identity on first boot
rm -rf /var/lib/apt/lists/* /usr/sbin/policy-rc.d /etc/ssh/ssh_host_* /var/lib/dbus/machine-id
: > /etc/machine-id
CHROOT_EOF

  for sub in dev/pts dev proc sys; do
    sudo umount -lf "$root_dir/$sub" 2>/dev/null || true
  done
  # Point /etc/resolv.conf cleanly to systemd-resolved stub instead of leaving runner's resolv.conf
  sudo rm -f "$root_dir/etc/resolv.conf"
  sudo ln -s ../run/systemd/resolve/stub-resolv.conf "$root_dir/etc/resolv.conf"
}

assemble_sparse_ext4() {
  local src_tree_or_tar="$1" modules_dir="$2" out_dir="$3" ui_mode="$4"
  local img_size="5120M"
  local out_name="munch-rootfs-userdata.simg"
  if [[ "$ui_mode" == "headless-server" ]]; then
    img_size="3840M"
    out_name="munch-rootfs-userdata-headless.simg"
  elif [[ "$ui_mode" == "remote-desktop" ]]; then
    out_name="munch-rootfs-userdata-desktop.simg"
  fi

  local raw_img="$out_dir/munch-rootfs-raw-${ui_mode}.img"
  local sparse_img="$out_dir/$out_name"
  rm -f "$raw_img" "$sparse_img" "${sparse_img}.zst"

  echo "==> Allocating $img_size 4K-block ext4 rootfs (256M journal + fast_commit, LABEL=LINUX_ROOT)..."
  truncate -s "$img_size" "$raw_img"
  mkfs.ext4 -F -b 4096 -J size=256 -O fast_commit -L LINUX_ROOT "$raw_img"

  MNT="$(mktemp -d)"
  sudo mount -o loop "$raw_img" "$MNT"

  if [[ -f "$src_tree_or_tar" ]]; then
    echo "==> Extracting base rootfs archive $src_tree_or_tar..."
    sudo tar --numeric-owner -I zstd -xf "$src_tree_or_tar" -C "$MNT"
  elif [[ -n "$src_tree_or_tar" && -d "$src_tree_or_tar" ]]; then
    sudo cp -a "$src_tree_or_tar/." "$MNT/"
  fi

  local mod_src=""
  if [[ -d "$modules_dir/usr/lib/modules" ]]; then
    mod_src="$modules_dir/usr/lib/modules"
  elif [[ -d "$modules_dir/lib/modules" ]]; then
    mod_src="$modules_dir/lib/modules"
  fi
  if [[ -n "$mod_src" ]]; then
    echo "==> Installing kernel modules & running depmod..."
    sudo mkdir -p "$MNT/usr/lib/modules"
    sudo cp -a "$mod_src"/. "$MNT/usr/lib/modules/"
    for kver_dir in "$MNT"/usr/lib/modules/*; do
      [[ -d "$kver_dir" ]] || continue
      local kver
      kver="$(basename "$kver_dir")"
      sudo chroot "$MNT" /sbin/depmod -a "$kver"
    done
  fi

  sudo sync
  sudo umount "$MNT"
  rmdir "$MNT"
  MNT=""

  echo "==> Running strict e2fsck & converting to Android Sparse userdata image..."
  local fsck_rc=0
  e2fsck -fy "$raw_img" || fsck_rc=$?
  if (( fsck_rc >= 4 )); then
    echo "ERROR: e2fsck reported unrecoverable filesystem errors (rc=$fsck_rc)" >&2
    exit "$fsck_rc"
  fi

  img2simg "$raw_img" "$sparse_img" 4096
  rm -f "$raw_img"
  zstd -T0 -10 --rm "$sparse_img" -o "${sparse_img}.zst"
  echo "==> Sparse userdata rootfs ready: ${sparse_img}.zst ($(du -h "${sparse_img}.zst" | cut -f1))"
}

case "$STAGE_MODE" in
  base)
    MODEM_BINS_DIR="$(cd "${1:?Usage: build_rootfs.sh --stage base <modem_bins_dir> <out_dir> [ui_mode]}" && pwd)"
    mkdir -p "${2:?}"
    OUT_DIR="$(cd "$2" && pwd)"
    UI_MODE="${3:-dashboard-a}"
    WORK_DIR="$(mktemp -d)"
    populate_base_tree "$WORK_DIR" "$MODEM_BINS_DIR" "$UI_MODE"
    BASE_TAR="$OUT_DIR/munch-base-rootfs-${UI_MODE}.tar.zst"
    sudo tar --numeric-owner -C "$WORK_DIR" -I 'zstd -T0 -6' -cf "$BASE_TAR" .
    sudo chown "$(id -u):$(id -g)" "$BASE_TAR"
    echo "==> Base rootfs tarball ready: $BASE_TAR ($(du -h "$BASE_TAR" | cut -f1))"
    ;;

  assemble)
    BASE_TAR="$(cd "$(dirname "${1:?Usage: build_rootfs.sh --stage assemble <base_tar_zst> <modules_dir> <out_dir> [ui_mode]}")" && pwd)/$(basename "$1")"
    MODULES_DIR="$(cd "${2:?}" && pwd)"
    mkdir -p "${3:?}"
    OUT_DIR="$(cd "$3" && pwd)"
    UI_MODE="${4:-dashboard-a}"
    assemble_sparse_ext4 "$BASE_TAR" "$MODULES_DIR" "$OUT_DIR" "$UI_MODE"
    ;;

  all)
    MODULES_DIR="$(cd "${1:?Usage: build_rootfs.sh <modules_dir> <modem_bins_dir> <out_dir> [ui_mode]}" && pwd)"
    MODEM_BINS_DIR="$(cd "${2:?}" && pwd)"
    mkdir -p "${3:?}"
    OUT_DIR="$(cd "$3" && pwd)"
    UI_MODE="${4:-dashboard-a}"
    img_size="5120M"
    out_name="munch-rootfs-userdata.simg"
    if [[ "$UI_MODE" == "headless-server" ]]; then
      img_size="3840M"
      out_name="munch-rootfs-userdata-headless.simg"
    elif [[ "$UI_MODE" == "remote-desktop" ]]; then
      out_name="munch-rootfs-userdata-desktop.simg"
    fi
    RAW_IMG="$OUT_DIR/munch-rootfs-raw-${UI_MODE}.img"
    SPARSE_IMG="$OUT_DIR/$out_name"
    rm -f "$RAW_IMG" "$SPARSE_IMG" "${SPARSE_IMG}.zst"
    truncate -s "$img_size" "$RAW_IMG"
    mkfs.ext4 -F -b 4096 -J size=256 -O fast_commit -L LINUX_ROOT "$RAW_IMG"
    MNT="$(mktemp -d)"
    sudo mount -o loop "$RAW_IMG" "$MNT"
    populate_base_tree "$MNT" "$MODEM_BINS_DIR" "$UI_MODE"
    if [[ -d "$MODULES_DIR/usr/lib/modules" ]]; then
      sudo cp -a "$MODULES_DIR"/usr/lib/modules/. "$MNT/usr/lib/modules/"
    elif [[ -d "$MODULES_DIR/lib/modules" ]]; then
      sudo cp -a "$MODULES_DIR"/lib/modules/. "$MNT/usr/lib/modules/"
    fi
    for kver_dir in "$MNT"/usr/lib/modules/*; do
      if [[ -d "$kver_dir" ]]; then
        sudo chroot "$MNT" /sbin/depmod -a "$(basename "$kver_dir")"
      fi
    done
    sudo sync
    sudo umount "$MNT"
    rmdir "$MNT"
    MNT=""
    fsck_rc=0
    e2fsck -fy "$RAW_IMG" || fsck_rc=$?
    if (( fsck_rc >= 4 )); then
      echo "ERROR: e2fsck failed with code $fsck_rc" >&2
      exit "$fsck_rc"
    fi
    img2simg "$RAW_IMG" "$SPARSE_IMG" 4096
    rm -f "$RAW_IMG"
    zstd -T0 -10 --rm "$SPARSE_IMG" -o "${SPARSE_IMG}.zst"
    echo "==> Sparse userdata rootfs ready: ${SPARSE_IMG}.zst ($(du -h "${SPARSE_IMG}.zst" | cut -f1))"
    ;;

  *)
    echo "Unknown --stage: $STAGE_MODE (expected base or assemble)" >&2
    exit 2
    ;;
esac
