#!/usr/bin/env bash
# Extract Redmi K40S (munch) TrustZone-signed firmware blobs via ADB (from HyperOS/Android)
# into a mounted Linux rootfs or local firmware folder.
set -euo pipefail

DEST_ROOT="${1:-./munch-firmware-out}"
FW_TARGET="$DEST_ROOT/lib/firmware/qcom/sm8250/xiaomi/munch"
mkdir -p "$FW_TARGET"

echo "==> Checking ADB connection to Redmi K40S (munch)..."
adb wait-for-device

STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

for remote_dir in /vendor/firmware_mnt/image /vendor/firmware /odm/firmware; do
  echo "==> Scanning $remote_dir on device..."
  adb pull "$remote_dir" "$STAGE/$(basename "$remote_dir")" 2>/dev/null || true
done

copy_if_found() {
  local pattern="$1"
  find "$STAGE" -type f -name "$pattern" -exec cp -vf {} "$FW_TARGET/" \;
}

for pat in "a650_zap.*" "adsp.*" "cdsp.*" "slpi.*" "modem.*" "wlanmdsp.*" "venus.*" "*.jsn"; do
  copy_if_found "$pat"
done

echo "==> Done. Copy '$DEST_ROOT/lib/firmware/qcom/sm8250/xiaomi/munch/*' into your Linux rootfs '/lib/firmware/qcom/sm8250/xiaomi/munch/'."
