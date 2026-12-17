#!/usr/bin/env bash
# Build the RK3288 MaskROM/download loader for HL105 from the rkbin submodule.
#
# The loader is assembled by rkbin's tools/boot_merger from the blobs listed in
# RKBOOT/RK3288MINIALL.ini (rk3288_ddr_400MHz_v1.12.bin,
# rk3288_usbplug_v2.63.bin and rk3288_miniloader_v2.63.bin). It is the loader
# uploaded with `rkdeveloptool db` when the tablet enumerates in MaskROM mode;
# dump-flash.py also uses it automatically if the running loader cannot read
# the whole flash.
#
# Usage: bash build-loader.sh [OUT]
#   OUT defaults to build/rk3288_loader_v1.12.263.bin
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
RKBIN="$HERE/rkbin"
INI_REL="RKBOOT/RK3288MINIALL.ini"

if [ ! -f "$RKBIN/$INI_REL" ] || [ ! -x "$RKBIN/tools/boot_merger" ]; then
    echo "error: rkbin submodule is not initialized." >&2
    echo "run: git submodule update --init --recursive" >&2
    exit 1
fi

# Output filename is defined by the ini's [OUTPUT] PATH= entry.
LOADER_NAME=$(awk -F= '
    /^\[OUTPUT\]/ { in_output = 1; next }
    /^\[/ { in_output = 0 }
    in_output && $1 == "PATH" { gsub(/[[:space:]\r]/, "", $2); print $2; exit }
' "$RKBIN/$INI_REL")
if [ -z "${LOADER_NAME:-}" ]; then
    echo "error: no [OUTPUT] PATH in $RKBIN/$INI_REL" >&2
    exit 1
fi

case "${1:-}" in
    -h|--help)
        sed -n '2,12p' "$0"
        exit 0
        ;;
esac
if [ $# -gt 1 ]; then
    echo "usage: bash build-loader.sh [OUT]" >&2
    exit 2
fi
OUT=${1:-"$HERE/build/$LOADER_NAME"}
mkdir -p "$(dirname "$OUT")"

# boot_merger resolves the ini's blob paths relative to rkbin and writes its
# output there as well (the [OUTPUT] PATH is a bare filename). Run it inside
# the submodule, then move the result to OUT so the submodule stays clean.
BUILT="$RKBIN/$LOADER_NAME"
rm -f "$BUILT"
(
    cd "$RKBIN"
    ./tools/boot_merger "$INI_REL"
)
if [ ! -s "$BUILT" ]; then
    echo "error: boot_merger did not produce $BUILT" >&2
    exit 1
fi
mv -f "$BUILT" "$OUT"

echo "built $OUT"
ls -l "$OUT"
sha256sum "$OUT"
