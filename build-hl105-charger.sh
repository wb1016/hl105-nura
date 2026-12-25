#!/usr/bin/env bash
# Build the static ARM hl105-charger initramfs helper (clang + lld + python3).
# Pass the result to hl105-image.py export with --charger-helper.
#
# The stock charger sprites in charger/ are packed into a small 4-bit asset
# blob and embedded in the helper binary at link time, so the initramfs only
# gains one file.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
OUT=${1:-"$HERE/hl105-charger-arm"}
BUILD="$HERE/build"
mkdir -p "$BUILD"

python3 "$HERE/hl105-charger-assets.py" "$HERE/charger" \
	"$BUILD/charger-assets.bin"

cat > "$BUILD/charger-assets.S" <<EOF
	.section .rodata
	.balign 4
	.global hl105_assets_start
	.global hl105_assets_end
hl105_assets_start:
	.incbin "$BUILD/charger-assets.bin"
hl105_assets_end:
	.byte 0
	.balign 4
EOF

clang --target=armv7a-linux-gnueabihf -march=armv7-a -marm -nostdlib -static \
	-fno-pic -fno-pie -fno-stack-protector -ffreestanding -fno-builtin -O2 \
	-fuse-ld=lld -Wl,-e,_start -Wl,--build-id=none \
	-o "$OUT" "$HERE/hl105-charger.c" "$BUILD/charger-assets.S"

echo "built $OUT ($(stat -c%s "$OUT") B)"
file "$OUT"
