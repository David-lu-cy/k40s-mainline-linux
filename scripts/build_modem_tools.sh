#!/usr/bin/env bash
set -euo pipefail

OUT_BIN_DIR="${1:?Usage: build_modem_tools.sh <target_usr_local_sbin_dir>}"
mkdir -p "$OUT_BIN_DIR"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

MODEM_TOOLS_COMMIT="0a313cb75eda7af518f3a11e15ca78bd4e342286"
MODEM_BASE_URL="https://raw.githubusercontent.com/olzhas0986/munch-6.18/${MODEM_TOOLS_COMMIT}/mainline/modem"

echo "==> Fetching & verifying SHA256 of pinned SDX55M modem tools (${MODEM_TOOLS_COMMIT})..."
for src in sdx55-boot.c sdx55-qmi.c rmnetctl.c; do
  curl -fL --retry 3 "${MODEM_BASE_URL}/${src}" -o "$STAGE/$src"
done

(
  cd "$STAGE"
  sha256sum -c - <<'SHA256_EOF'
5fbd6c3ff38ca9e3c947453c25bac8778b59b0d7f49dcff416a5ba2ef42a2d50  sdx55-boot.c
bdea505b6857cbadeab7398c359be129120bd51d389b33b482d663fcb1a3ce69  sdx55-qmi.c
183ff165fe5529045911ee99ff7f4e5dbaf819d6685ede840d8e16e6fef9c597  rmnetctl.c
SHA256_EOF
)

for src in sdx55-boot.c sdx55-qmi.c rmnetctl.c; do
  bin="${src%.c}"
  aarch64-linux-gnu-gcc -O2 -pthread -Wall -Wno-unused-result "$STAGE/$src" -o "$OUT_BIN_DIR/$bin"
  aarch64-linux-gnu-strip "$OUT_BIN_DIR/$bin"
done
chmod 0755 "$OUT_BIN_DIR/sdx55-boot" "$OUT_BIN_DIR/sdx55-qmi" "$OUT_BIN_DIR/rmnetctl"
echo "==> Compiled lean SDX55M modem binaries: $(ls -lh "$OUT_BIN_DIR"/sdx55-* "$OUT_BIN_DIR"/rmnetctl)"
