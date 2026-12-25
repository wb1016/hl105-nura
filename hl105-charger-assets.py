#!/usr/bin/env python3
"""Pack the HL105 charger-mode sprites into the little binary embedded in
hl105-charger (the initramfs charger/animation helper).

Inputs are the stock Android healthd charger PNGs extracted from the stock
HL105 boot ramdisk:

    battery_0.png .. battery_5.png   120x186 battery fill frames (0..5)
    battery_charge.png               120x186 battery with lightning cut-out
    battery_fail.png                 120x186 unknown battery icon
    capacity_text_top.png            30x704  digits 0..9 + '%' (11 x 30x64)

The helper only needs a 16-level grayscale 4-bit representation, so this
script decodes the PNGs with the Python standard library (zlib + PNG row
filters) and writes a compact asset blob.  It also derives the lightning
bolt mask from battery_5.png & battery_charge.png (the bolt is the dark
cut-out inside the full battery).  The percentage glyphs are cropped to
rows 20..63 (the digits occupy rows 22..63; the top padding is discarded)
and stored as 11 glyphs of 30x44 pixels.

Layout (little-endian):
    0x00  char[8]  "HL105CHG"
    0x08  u32      version = 1
    0x0c  u32      battery_count = 6
    0x10  u32      battery_w = 120
    0x14  u32      battery_h = 186
    0x18  u32      fail_w = 120
    0x1c  u32      fail_h = 186
    0x20  u32      bolt_w = 120
    0x24  u32      bolt_h = 186
    0x28  u32      digit_w = 30
    0x2c  u32      digit_h = 44
    0x30  u32      digit_count = 11
    0x34  data:    6 * battery_w*battery_h    (4-bit, high nibble first)
                   fail_w*fail_h              4-bit
                   bolt_w*bolt_h              4-bit
                   digit_count*digit_w*digit_h 4-bit
"""

import argparse
import hashlib
import struct
import sys
import zlib
from pathlib import Path

MAGIC = b"HL105CHG"
VERSION = 1
N_BATTERY = 6
BATTERY_W, BATTERY_H = 120, 186
FAIL_W, FAIL_H = 120, 186
BOLT_W, BOLT_H = 120, 186
DIGIT_W, DIGIT_H = 30, 44
DIGIT_COUNT = 11
DIGIT_CROP_Y = 20  # rows 20..63 of each 30x64 cell


def read_png_gray(path: Path):
    """Decode an 8-bit non-interlaced PNG to a width x height list of 0..255.

    Supports grayscale and RGB/RGBA inputs (the stock charger PNGs are RGB or
    grayscale with no alpha and no interlacing).
    """
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"{path}: not a PNG")
    pos = 8
    idat = bytearray()
    palette = None
    width = height = depth = ctype = None
    while pos + 8 <= len(data):
        length = struct.unpack_from(">I", data, pos)[0]
        kind = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            width, height, depth, ctype, comp, filt, inter = struct.unpack(
                ">IIBBBBB", chunk)
            if comp != 0 or filt != 0 or inter != 0:
                raise ValueError(f"{path}: unsupported PNG encoding")
        elif kind == b"PLTE":
            palette = chunk
        elif kind == b"IDAT":
            idat += chunk
        elif kind == b"IEND":
            break
    if width is None:
        raise ValueError(f"{path}: missing IHDR")
    if ctype == 3:
        if depth != 8 or palette is None:
            raise ValueError(f"{path}: unsupported paletted PNG")
        bpp = 1
    elif ctype == 0:
        if depth != 8:
            raise ValueError(f"{path}: unsupported grayscale depth {depth}")
        bpp = 1
    elif ctype == 2:
        if depth != 8:
            raise ValueError(f"{path}: unsupported RGB depth {depth}")
        bpp = 3
    elif ctype == 4:
        if depth != 8:
            raise ValueError(f"{path}: unsupported gray+alpha depth {depth}")
        bpp = 2
    elif ctype == 6:
        if depth != 8:
            raise ValueError(f"{path}: unsupported RGBA depth {depth}")
        bpp = 4
    else:
        raise ValueError(f"{path}: unsupported PNG color type {ctype}")

    raw = zlib.decompress(bytes(idat))
    stride = width * bpp
    if len(raw) != (stride + 1) * height:
        raise ValueError(f"{path}: unexpected decompressed size")
    prev = bytearray(stride)
    gray = []
    off = 0
    for _y in range(height):
        ftype = raw[off]
        off += 1
        line = bytearray(raw[off:off + stride])
        off += stride
        if ftype == 1:  # Sub
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa = abs(p - a)
                pb = abs(p - b)
                pc = abs(p - c)
                if pa <= pb and pa <= pc:
                    pr = a
                elif pb <= pc:
                    pr = b
                else:
                    pr = c
                line[i] = (line[i] + pr) & 0xFF
        elif ftype != 0:
            raise ValueError(f"{path}: bad PNG filter {ftype}")
        prev = line

        if ctype == 3:
            # Grayscale palette (the stock battery_scale uses a gray palette).
            for i in range(0, stride):
                idx = line[i]
                rgb = palette[idx * 3:idx * 3 + 3]
                gray.append(max(rgb) if len(rgb) == 3 else idx)
        elif ctype in (0, 4):
            gray.extend(line[0::bpp])
        else:
            for i in range(0, stride, bpp):
                r, g, b = line[i], line[i + 1], line[i + 2]
                # All stock assets are neutral gray; max() is safe for any
                # stray tint while staying exact for r==g==b.
                gray.append(r if r == g == b else max(r, g, b))
    return width, height, gray


def quant4(values):
    """Map 0..255 to 0..15, rounded."""
    return [(v * 15 + 127) // 255 for v in values]


def pack4(values):
    out = bytearray((len(values) + 1) // 2)
    for i in range(0, len(values), 2):
        hi = values[i] & 0xF
        lo = values[i + 1] & 0xF if i + 1 < len(values) else 0
        out[i // 2] = (hi << 4) | lo
    return bytes(out)


def load(path: Path, want_w, want_h):
    w, h, gray = read_png_gray(path)
    if (w, h) != (want_w, want_h):
        raise ValueError(f"{path}: expected {want_w}x{want_h}, got {w}x{h}")
    return gray


def build(src: Path):
    frames = [quant4(load(src / f"battery_{i}.png", BATTERY_W, BATTERY_H))
              for i in range(N_BATTERY)]
    fail = quant4(load(src / "battery_fail.png", FAIL_W, FAIL_H))

    # Derived lightning-bolt mask: pixels that are part of the filled battery
    # in battery_5.png but cut out (black) in battery_charge.png.
    b5 = load(src / "battery_5.png", BATTERY_W, BATTERY_H)
    charge = load(src / "battery_charge.png", BATTERY_W, BATTERY_H)
    bolt = [15 if (a > 128 and b < 128) else 0 for a, b in zip(b5, charge)]

    text = load(src / "capacity_text_top.png", DIGIT_W, 64 * DIGIT_COUNT)
    digits = []
    for i in range(DIGIT_COUNT):
        rows = []
        for y in range(i * 64 + DIGIT_CROP_Y, (i + 1) * 64):
            start = y * DIGIT_W
            rows.extend(text[start:start + DIGIT_W])
        if len(rows) != DIGIT_W * DIGIT_H:
            raise AssertionError("bad digit crop")
        digits.append(quant4(rows))

    header = struct.pack(
        "<8s11I", MAGIC, VERSION, N_BATTERY, BATTERY_W, BATTERY_H,
        FAIL_W, FAIL_H, BOLT_W, BOLT_H, DIGIT_W, DIGIT_H, DIGIT_COUNT)
    blob = bytearray(header)
    for frame in frames:
        blob += pack4(frame)
        if len(blob) % 2:
            blob += b"\0"
    blob += pack4(fail)
    blob += pack4(bolt)
    for glyph in digits:
        blob += pack4(glyph)
    return bytes(blob), {
        "battery_frames": N_BATTERY,
        "fail_pixels": FAIL_W * FAIL_H,
        "bolt_pixels": sum(1 for v in bolt if v),
        "digits": DIGIT_COUNT,
        "bytes": len(blob),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("png_dir", type=Path,
                    help="directory with the stock charger PNGs")
    ap.add_argument("output", type=Path, help="output asset binary")
    args = ap.parse_args()
    blob, info = build(args.png_dir)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(blob)
    print(f"wrote {args.output} ({len(blob)} B, sha256 "
          f"{hashlib.sha256(blob).hexdigest()})")
    print("  " + " ".join(f"{k}={v}" for k, v in info.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
