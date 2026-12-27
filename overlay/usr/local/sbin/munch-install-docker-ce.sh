#!/usr/bin/env bash
# Install official Docker CE (docker-ce + compose + buildx) on Redmi K40S Debian 13 (trixie arm64)
# with cryptographic GPG fingerprint pinning and K40S UFS/5G/OLED runtime optimizations.
set -euo pipefail

EXPECTED_DOCKER_GPG_FPR="9DC858229FC7DD38854AE2D88D81803C0EBFCD88"
CHROOT_BUILD=0
MIRROR_SPEC="${DOCKER_APT_MIRROR:-}"

if [[ -f /etc/default/munch-docker ]]; then
  # shellcheck source=/dev/null
  . /etc/default/munch-docker
  MIRROR_SPEC="${MIRROR_SPEC:-${DOCKER_APT_MIRROR:-}}"
fi

usage() {
  cat <<'EOF'
Usage: munch-install-docker-ce.sh [--chroot-build] [--mirror official|tuna|aliyun|ustc|https://...]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --chroot-build)
      CHROOT_BUILD=1
      shift
      ;;
    --mirror)
      MIRROR_SPEC="${2:?Missing value for --mirror}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "${MIRROR_SPEC:-official}" in
  official|"")
    MIRROR_URL="https://download.docker.com/linux/debian"
    ;;
  tuna)
    MIRROR_URL="https://mirrors.tuna.tsinghua.edu.cn/docker-ce/linux/debian"
    ;;
  aliyun)
    MIRROR_URL="https://mirrors.aliyun.com/docker-ce/linux/debian"
    ;;
  ustc)
    MIRROR_URL="https://mirrors.ustc.edu.cn/docker-ce/linux/debian"
    ;;
  https://*)
    MIRROR_URL="${MIRROR_SPEC%/}"
    ;;
  *)
    echo "ERROR: --mirror must be official|tuna|aliyun|ustc or an https:// URL (got '$MIRROR_SPEC')" >&2
    exit 2
    ;;
esac

if [[ "$(id -u)" -ne 0 ]]; then
  echo "ERROR: munch-install-docker-ce.sh must run as root" >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive

echo "==> Installing Docker CE prerequisites (apparmor MAC, iptables-nft, pigz multi-core decompression, gpg)..."
apt-get update
apt-get install -y --no-install-recommends \
  apparmor ca-certificates curl gpg iptables pigz xz-utils

TMP_GPG="$(mktemp)"
cleanup_tmp() {
  rm -f "$TMP_GPG"
}
trap cleanup_tmp EXIT

echo "==> Fetching & verifying Docker official GPG key from $MIRROR_URL/gpg..."
curl -fsSL --retry 3 --connect-timeout 15 "$MIRROR_URL/gpg" -o "$TMP_GPG"
ACTUAL_FPRS="$(gpg --batch --with-colons --show-keys "$TMP_GPG" | awk -F: '$1 == "fpr" { print $10 }')"
if ! grep -Fxq "$EXPECTED_DOCKER_GPG_FPR" <<<"$ACTUAL_FPRS"; then
  echo "ERROR: GPG fingerprint mismatch! Expected $EXPECTED_DOCKER_GPG_FPR, got: $ACTUAL_FPRS" >&2
  exit 1
fi

install -d -m 0755 /etc/apt/keyrings
install -m 0644 "$TMP_GPG" /etc/apt/keyrings/docker.asc

SUITE="trixie"
if [[ -f /etc/os-release ]]; then
  # shellcheck source=/dev/null
  . /etc/os-release
  SUITE="${VERSION_CODENAME:-trixie}"
fi
ARCH="$(dpkg --print-architecture)"

cat > /etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: $MIRROR_URL
Suites: $SUITE
Components: stable
Architectures: $ARCH
Signed-By: /etc/apt/keyrings/docker.asc
EOF
chmod 0644 /etc/apt/sources.list.d/docker.sources

echo "==> Installing Docker CE Engine, containerd, Buildx & Compose v2 ($SUITE / $ARCH)..."
apt-get update
apt-get install -y --no-install-recommends \
  docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

if [[ -x /usr/libexec/docker/cli-plugins/docker-compose && ! -e /usr/local/bin/docker-compose ]]; then
  ln -s /usr/libexec/docker/cli-plugins/docker-compose /usr/local/bin/docker-compose
fi

if id -u linux >/dev/null 2>&1; then
  usermod -aG docker linux
fi

systemctl enable containerd.service docker.service munch-docker-stats.service

if [[ "$CHROOT_BUILD" -eq 1 ]]; then
  # Purge build-time state so first boot initializes fresh engine identity after munch-growfs expands userdata
  rm -rf /var/lib/docker/* /var/lib/containerd/*
else
  modprobe -a overlay br_netfilter nf_conntrack 2>/dev/null || true
  sysctl --system >/dev/null || true
  systemctl daemon-reload
  systemctl restart docker.service
  systemctl start munch-docker-stats.service || true
  echo "==> Docker CE is active: $(docker --version)"
fi
