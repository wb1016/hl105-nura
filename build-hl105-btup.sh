#!/usr/bin/env bash
# Build the optional static ARM hl105-btup helper (clang + lld required).
# Pass the result to hl105-image.py build with --bt-helper.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
OUT=${1:-"$HERE/hl105-btup-arm"}

clang --target=armv7a-linux-gnueabihf -march=armv7-a -marm -nostdlib -static \
    -fno-pic -fno-pie -fno-stack-protector -O2 -fuse-ld=lld \
    -Wl,-e,_start -Wl,--build-id=none \
    -o "$OUT" "$HERE/hl105-btup.c"

echo "built $OUT ($(stat -c%s "$OUT") B)"
file "$OUT"
