#!/usr/bin/env bash
set -euo pipefail

OUT_BIN_DIR="${1:?Usage: build_modem_tools.sh <target_usr_local_sbin_dir>}"
mkdir -p "$OUT_BIN_DIR"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

echo "==> Fetching & cross-compiling SDX55M mainline modem tools (sdx55-boot, sdx55-qmi, rmnetctl)..."
for src in sdx55-boot.c sdx55-qmi.c rmnetctl.c; do
  curl -fL --retry 3 \
    "https://raw.githubusercontent.com/olzhas0986/munch-6.18/main/mainline/modem/$src" \
    -o "$STAGE/$src"
  bin="${src%.c}"
  aarch64-linux-gnu-gcc -O2 -pthread -Wall -Wno-unused-result "$STAGE/$src" -o "$OUT_BIN_DIR/$bin"
  aarch64-linux-gnu-strip "$OUT_BIN_DIR/$bin"
done
chmod 0755 "$OUT_BIN_DIR/sdx55-boot" "$OUT_BIN_DIR/sdx55-qmi" "$OUT_BIN_DIR/rmnetctl"
echo "==> Compiled lean SDX55M modem binaries: $(ls -lh "$OUT_BIN_DIR"/sdx55-* "$OUT_BIN_DIR"/rmnetctl)"
