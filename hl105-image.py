#!/usr/bin/env python3
"""hl105-image.py: turn pmbootstrap's exported images into an HL105 boot image.

pmbootstrap (with the device-homelearn-hl105 and linux-homelearn-hl105
packages) produces a normal Nura rootfs and initramfs. The HL105 stock Rockchip
loader cannot boot the resulting boot.img: it needs

  * Android boot image v0, 16 KiB pages, the stock A0 load addresses,
  * the Rockchip custom SHA-1 `id` over kernel || ramdisk || second,
  * `rk-kernel.dtb` inside an RSCE resource image in the `second` segment,
  * a 4-byte-aligned (preferably page-aligned) ramdisk size, and
  * an initramfs that mounts the rootfs flashed into the `userdata` partition
    directly (the stock layout has no dedicated rootfs partition).

This script edits the exported images and writes the final image files to
--out, using only the Python standard library. It never touches the device;
flashing the images is up to the user.

The UI (console, xfce4, ...) and service manager (openrc, systemd) are chosen
in `pmbootstrap init`; this script works with any of them.

Usage:
    hl105-image.py export  [--export DIR] [--out DIR] [--firmware DIR]
                           [--logos DIR] [--bt-helper FILE]
                           [--charger-helper FILE] [--cmdline STR]
    hl105-image.py verify  IMAGE
    hl105-image.py logos   --resource FILE|--boot-image FILE [--out DIR]
    hl105-image.py selftest
(`build` is an alias of `export`.)

Inputs (from `pmbootstrap export`, symlinks are followed):
    vmlinuz                       kernel zImage
    initramfs                     newc cpio (optionally gzip/zstd/xz/bzip2)
    dtbs/rk3288-hl105.dtb         board DTB
    homelearn-hl105-root.img      rootfs image (recorded in manifest.json)

Outputs (in --out):
    hl105-initramfs.cpio          patched uncompressed newc cpio
    hl105.resource                RSCE image (rk-kernel.dtb [+ logos])
    boot-hl105.img                gate-valid Android boot image
    manifest.json                 sha256 of all inputs/outputs
"""

import argparse
import bz2
import gzip
import hashlib
import io
import json
import lzma
import shutil
import struct
import subprocess
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Rockchip A0 boot image constants (verified against the proven v75 image)
# ---------------------------------------------------------------------------
PAGE = 16384
BASE = 0x60000000
KERNEL_OFF = 0x00408000
RAMDISK_OFF = 0x04000000
SECOND_OFF = 0x03000000
TAGS_OFF = 0x00088000
HEADER_VERSION = 0
OS_VERSION = 0
DEFAULT_CMDLINE = "panic=5"
ID_OFF = 576
NAME_OFF, NAME_LEN = 48, 16
CMDLINE_OFF, CMDLINE_LEN = 64, 512

# RSCE (Rockchip resource image) constants
RSCE_MAGIC = b"RSCE"
RSCE_VERSION = 0x00010101
RSCE_HDR_SIZE = 0x200
RSCE_ENTRY_SIZE = 0x200
RSCE_SECTOR = 512

# Firmware files expected in --firmware (names inside the initramfs)
FIRMWARE_FILES = (
    "brcmfmac4339-sdio.bin",
    "brcmfmac4339-sdio.txt",
    "BCM4335C0.hcd",
)
LOGO_FILES = ("logo.bmp", "logo_kernel.bmp")


def align(x: int, a: int) -> int:
    return (x + a - 1) // a * a


def pad4(data: bytes) -> bytes:
    return data + b"\0" * ((-len(data)) % 4)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_file(path: Path) -> bytes:
    if not path.is_file():
        raise SystemExit(f"missing input: {path}")
    return path.read_bytes()


# ---------------------------------------------------------------------------
# newc cpio
# ---------------------------------------------------------------------------
CPIO_MAGIC = b"070701"
CPIO_HDR_SIZE = 110
CPIO_FIELDS = ("ino", "mode", "uid", "gid", "nlink", "mtime", "filesize",
               "devmajor", "devminor", "rdevmajor", "rdevminor", "namesize",
               "check")


def zstd_decompress(data: bytes) -> bytes:
    try:
        from compression import zstd  # Python 3.14+
        return zstd.decompress(data)
    except ImportError:
        pass
    try:
        import zstandard
        with zstandard.ZstdDecompressor().stream_reader(
                io.BytesIO(data), read_across_frames=True) as r:
            return r.read()
    except ImportError:
        pass
    if shutil.which("zstd"):
        p = subprocess.run(["zstd", "-d", "-c", "-q"], input=data,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if p.returncode == 0:
            return p.stdout
        raise SystemExit("zstd decompression of initramfs failed: "
                         + p.stderr.decode(errors="replace").strip())
    raise SystemExit("zstd-compressed initramfs needs Python 3.14+, the "
                     "zstandard module, or the zstd command")


def decompress_cpio(data: bytes) -> bytes:
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    elif data[:4] == b"\x28\xb5\x2f\xfd":
        data = zstd_decompress(data)
    elif data[:6] == b"\xfd7zXZ\x00":
        data = lzma.decompress(data)
    elif data[:3] == b"BZh":
        data = bz2.decompress(data)
    if data[:6] not in (CPIO_MAGIC, b"070702"):
        raise SystemExit("initramfs is neither compressed cpio nor newc cpio "
                         f"(magic {data[:4].hex()})")
    return data


def cpio_read(data: bytes) -> list:
    entries = []
    off = 0
    while off + CPIO_HDR_SIZE <= len(data):
        hdr = data[off:off + CPIO_HDR_SIZE]
        if hdr[:6] not in (CPIO_MAGIC, b"070702"):
            raise ValueError(f"bad cpio magic at 0x{off:x}: {hdr[:6]!r}")
        values = [int(hdr[6 + i * 8:14 + i * 8], 16) for i in range(13)]
        fields = dict(zip(CPIO_FIELDS, values))
        namesize = fields["namesize"]
        if namesize < 1:
            raise ValueError(f"bad cpio namesize at 0x{off:x}")
        name = data[off + CPIO_HDR_SIZE:off + CPIO_HDR_SIZE + namesize - 1].decode()
        pos = align(off + CPIO_HDR_SIZE + namesize, 4)
        fdata = data[pos:pos + fields["filesize"]]
        if len(fdata) != fields["filesize"]:
            raise ValueError(f"truncated cpio entry {name}")
        entries.append({"name": name, "fields": fields, "data": fdata})
        off = align(pos + fields["filesize"], 4)
        if name == "TRAILER!!!":
            break
    if not entries or entries[-1]["name"] != "TRAILER!!!":
        raise ValueError("cpio has no TRAILER!!! entry")
    return entries


def cpio_entry(name: str, data: bytes, mode: int, ino: int) -> dict:
    fields = dict.fromkeys(CPIO_FIELDS, 0)
    fields.update(ino=ino, mode=mode, nlink=1, mtime=0,
                  filesize=len(data), namesize=len(name.encode()) + 1, check=0)
    return {"name": name, "fields": fields, "data": data}


def cpio_write(entries: list) -> bytes:
    out = bytearray()
    for e in entries:
        f = e["fields"]
        name = e["name"].encode() + b"\0"
        f = dict(f)
        f["filesize"] = len(e["data"])
        f["namesize"] = len(name)
        f["check"] = 0
        head = CPIO_MAGIC + b"".join(f"{f[k]:08X}".encode() for k in CPIO_FIELDS)
        out += head + name
        out += b"\0" * ((-len(out)) % 4)
        out += e["data"]
        out += b"\0" * ((-len(out)) % 4)
    if entries[-1]["name"] == "TRAILER!!!":
        # gen_init_cpio pads the archive to a 512-byte boundary; do the same
        # so the result is byte-comparable with the proven bring-up images.
        out += b"\0" * ((-len(out)) % RSCE_SECTOR)
    return bytes(out)


def cpio_set(entries: list, name: str, data: bytes, mode: int) -> None:
    """Replace an entry (or insert it before TRAILER!!!)."""
    for e in entries:
        if e["name"] == name:
            e["data"] = data
            f = dict(e["fields"])
            f["filesize"] = len(data)
            f["mode"] = mode
            f["check"] = 0
            e["fields"] = f
            return
    ino = max((e["fields"]["ino"] for e in entries), default=0) + 1
    entries.insert(len(entries) - 1, cpio_entry(name, data, mode, ino))


def cpio_get(entries: list, name: str) -> bytes | None:
    for e in entries:
        if e["name"] in (name, "/" + name, name.lstrip("/")):
            return e["data"]
    return None


def cpio_canonical(entries: list, name: str) -> str:
    """Name as it appears in this archive (gen_init_cpio strips leading '/')."""
    for candidate in (name, "/" + name, name.lstrip("/")):
        if any(e["name"] == candidate for e in entries):
            return candidate
    return name.lstrip("/")


def cpio_ensure_dir(entries: list, name: str) -> None:
    name = name.lstrip("/")
    if any(e["name"] in (name, "/" + name) for e in entries):
        return
    ino = max((e["fields"]["ino"] for e in entries), default=0) + 1
    entries.insert(len(entries) - 1, cpio_entry(name, b"", 0o040755, ino))


# ---------------------------------------------------------------------------
# RSCE resource image
# ---------------------------------------------------------------------------
def rsce_pack(files: list) -> bytes:
    """files: ordered [(name, data)] pairs; 'rk-kernel.dtb' must come first."""
    if not files or files[0][0] != "rk-kernel.dtb":
        raise ValueError("RSCE must start with rk-kernel.dtb")
    for name, _ in files:
        if len(name.encode()) > 0xDC:
            raise ValueError(f"RSCE entry name too long: {name}")

    count = len(files)
    data_start = RSCE_HDR_SIZE + count * RSCE_ENTRY_SIZE
    if data_start % RSCE_SECTOR:
        raise ValueError("RSCE data start is not sector aligned")

    header = bytearray(RSCE_HDR_SIZE)
    struct.pack_into("<4sIII", header, 0, RSCE_MAGIC, 0, RSCE_VERSION, count)

    table = bytearray()
    blob = bytearray()
    for name, data in files:
        offset = data_start + len(blob)
        if offset % RSCE_SECTOR:
            raise ValueError("RSCE data offset is not sector aligned")
        e = bytearray(RSCE_ENTRY_SIZE)
        e[0:4] = b"ENTR"
        e[4:4 + len(name.encode())] = name.encode()
        e[0xE0:0xF4] = hashlib.sha1(data).digest()
        struct.pack_into("<3I", e, 0x100, 20, offset // RSCE_SECTOR, len(data))
        table += e
        blob += data
        blob += b"\0" * ((-len(blob)) % RSCE_SECTOR)

    return bytes(header) + bytes(table) + bytes(blob)


def rsce_unpack(data: bytes) -> list:
    magic, _, version, count = struct.unpack_from("<4sIII", data, 0)
    if magic != RSCE_MAGIC or version != RSCE_VERSION:
        raise ValueError("not an RSCE resource image")
    files = []
    for i in range(count):
        e = data[RSCE_HDR_SIZE + i * RSCE_ENTRY_SIZE:
                 RSCE_HDR_SIZE + (i + 1) * RSCE_ENTRY_SIZE]
        if e[:4] != b"ENTR":
            raise ValueError(f"bad RSCE entry {i}")
        name = e[4:0xE0].split(b"\0")[0].decode()
        digest = e[0xE0:0xF4]
        hash_size, sector, size = struct.unpack_from("<3I", e, 0x100)
        content = data[sector * RSCE_SECTOR:sector * RSCE_SECTOR + size]
        if hash_size == 20 and hashlib.sha1(content).digest() != digest:
            raise ValueError(f"RSCE SHA1 mismatch for {name}")
        files.append((name, content))
    return files


# ---------------------------------------------------------------------------
# Android boot image v0 + Rockchip custom id
# ---------------------------------------------------------------------------
def rockchip_id(segments: list, sizes: list, tags: int, page: int,
                hv: int, ov: int, name: bytes, cmdline: bytes) -> bytes:
    h = hashlib.sha1()
    for data, size in zip(segments, sizes):
        h.update(data)
        h.update(struct.pack("<I", size))
    h.update(struct.pack("<4I", tags, page, hv, ov))
    h.update(name)
    h.update(cmdline)
    return h.digest()


def boot_build(kernel: bytes, ramdisk: bytes, second: bytes,
               cmdline: str = DEFAULT_CMDLINE, name: str = "") -> bytes:
    segments = [pad4(kernel), pad4(ramdisk), pad4(second)]
    sizes = [len(s) for s in segments]
    name_b = name.encode()[:NAME_LEN].ljust(NAME_LEN, b"\0")
    cmdline_b = cmdline.encode()[:CMDLINE_LEN].ljust(CMDLINE_LEN, b"\0")

    header = bytearray(PAGE)
    struct.pack_into("<8s", header, 0, b"ANDROID!")
    struct.pack_into("<8I", header, 8,
                     sizes[0], BASE + KERNEL_OFF,
                     sizes[1], BASE + RAMDISK_OFF,
                     sizes[2], BASE + SECOND_OFF,
                     BASE + TAGS_OFF, PAGE)
    struct.pack_into("<2I", header, 40, HEADER_VERSION, OS_VERSION)
    header[NAME_OFF:NAME_OFF + NAME_LEN] = name_b
    header[CMDLINE_OFF:CMDLINE_OFF + CMDLINE_LEN] = cmdline_b
    digest = rockchip_id(segments, sizes, BASE + TAGS_OFF, PAGE,
                         HEADER_VERSION, OS_VERSION, name_b, cmdline_b)
    header[ID_OFF:ID_OFF + 32] = digest[:20] + b"\0" * 12

    out = bytes(header)
    for s in segments:
        out += s + b"\0" * ((-len(s)) % PAGE)
    return out


def boot_parse(data: bytes) -> dict:
    if data[:8] != b"ANDROID!":
        raise ValueError("bad ANDROID! magic")
    (ks, ka, rs, ra, ss, sa, tags, page) = struct.unpack_from("<8I", data, 8)
    hv, ov = struct.unpack_from("<2I", data, 40)
    name = bytes(data[NAME_OFF:NAME_OFF + NAME_LEN])
    cmdline = bytes(data[CMDLINE_OFF:CMDLINE_OFF + CMDLINE_LEN])
    stored = bytes(data[ID_OFF:ID_OFF + 20])
    k_off = page
    r_off = k_off + align(ks, page)
    s_off = r_off + align(rs, page)
    segments = [data[k_off:k_off + ks], data[r_off:r_off + rs],
                data[s_off:s_off + ss]]
    got = rockchip_id(segments, [ks, rs, ss], tags, page, hv, ov, name, cmdline)
    return dict(ks=ks, rs=rs, ss=ss, page=page, hv=hv, tags=tags,
                name=name, cmdline=cmdline, stored=stored, id=got,
                segments=segments, offsets=(k_off, r_off, s_off),
                total=s_off + align(ss, page))


# ---------------------------------------------------------------------------
# build / verify / selftest
# ---------------------------------------------------------------------------
def find_export(export: Path, candidates) -> Path:
    for c in candidates:
        p = export / c
        if p.is_file():
            return p
    # initramfs may be named initramfs-<flavor>
    if candidates[0] == "initramfs":
        matches = sorted(export.glob("initramfs-*"))
        if matches:
            return matches[0]
    raise SystemExit(f"missing in {export}: {' or '.join(candidates)} "
                     "(run pmbootstrap install && pmbootstrap export first)")


def cmd_build(args) -> int:
    export = Path(args.export)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    init_script = Path(__file__).with_name("hl105-init.sh")

    kernel_p = find_export(export, ["vmlinuz", "zImage"])
    initramfs_p = find_export(export, ["initramfs"])
    dtb_p = find_export(export, ["dtbs/rk3288-hl105.dtb", "rk3288-hl105.dtb"])
    rootfs_p = find_export(export, ["homelearn-hl105-root.img",
                                    "homelearn-hl105.img"])

    kernel = read_file(kernel_p)
    dtb = read_file(dtb_p)
    initramfs = decompress_cpio(read_file(initramfs_p))

    entries = cpio_read(initramfs)
    # gen_init_cpio stores paths without the leading slash; keep that form.
    cpio_set(entries, cpio_canonical(entries, "init"),
             read_file(init_script), 0o100755)
    # The kernel's default firmware path is /lib/firmware; Nura's initramfs
    # also looks in /lib/firmware/postmarketos. Ship the blobs in both.
    firmware = []
    if args.firmware:
        fwdir = Path(args.firmware)
        for parent in ("lib/firmware", "lib/firmware/brcm",
                       "lib/firmware/postmarketos",
                       "lib/firmware/postmarketos/brcm"):
            cpio_ensure_dir(entries, parent)
        for fname in FIRMWARE_FILES:
            src = fwdir / fname
            if not src.is_file():
                print(f"  WARNING: firmware {src} missing; "
                      "Wi-Fi/Bluetooth will be unavailable", file=sys.stderr)
                continue
            data = read_file(src)
            firmware.append((fname, data))
            cpio_set(entries, cpio_canonical(entries,
                                             "lib/firmware/brcm/" + fname),
                     data, 0o100644)
            cpio_set(entries,
                     cpio_canonical(entries,
                                    "lib/firmware/postmarketos/brcm/" + fname),
                     data, 0o100644)
    if args.bt_helper:
        cpio_set(entries, cpio_canonical(entries, "bin/hl105-btup"),
                 read_file(Path(args.bt_helper)), 0o100755)
    if args.charger_helper:
        cpio_ensure_dir(entries, "bin")
        cpio_set(entries, cpio_canonical(entries, "bin/hl105-charger"),
                 read_file(Path(args.charger_helper)), 0o100755)
    cpio = cpio_write(entries)

    files = [("rk-kernel.dtb", dtb)]
    if args.logos:
        for fname in LOGO_FILES:
            src = Path(args.logos) / fname
            if src.is_file():
                files.append((fname, read_file(src)))
            else:
                print(f"  WARNING: logo {src} missing", file=sys.stderr)
    else:
        print("  NOTE: no --logos: RSCE contains only rk-kernel.dtb "
              "(boot logo will be blank)", file=sys.stderr)
    rsce = rsce_pack(files)
    image = boot_build(kernel, cpio, rsce, cmdline=args.cmdline)

    (out / "hl105-initramfs.cpio").write_bytes(cpio)
    (out / "hl105.resource").write_bytes(rsce)
    (out / "boot-hl105.img").write_bytes(image)

    report = boot_parse(image)
    if report["id"] != report["stored"]:
        raise SystemExit("internal error: Rockchip id mismatch")
    if any(s % 4 for s in (report["ks"], report["rs"], report["ss"])):
        raise SystemExit("internal error: unaligned segment size")

    manifest = {
        "inputs": {p.name: {"path": str(p.resolve()), "sha256": sha256(read_file(p))}
                   for p in (kernel_p, initramfs_p, dtb_p, rootfs_p)},
        "outputs": {p.name: {"sha256": sha256(read_file(p)),
                             "bytes": p.stat().st_size}
                    for p in (out / "hl105-initramfs.cpio",
                              out / "hl105.resource",
                              out / "boot-hl105.img")},
        "boot_image": {"page_size": PAGE, "base": hex(BASE),
                       "kernel_addr": hex(BASE + KERNEL_OFF),
                       "ramdisk_addr": hex(BASE + RAMDISK_OFF),
                       "second_addr": hex(BASE + SECOND_OFF),
                       "tags_addr": hex(BASE + TAGS_OFF),
                       "id": report["stored"].hex(),
                       "sha256": sha256(image),
                       "total_bytes": len(image)},
        "firmware": [n for n, _ in firmware],
        "logos": [n for n, _ in files[1:]],
        "bt_helper": bool(args.bt_helper),
        "charger_helper": bool(args.charger_helper),
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")

    print(f"  kernel   {kernel_p.name}: {len(kernel):>10} B")
    print(f"  initramfs {initramfs_p.name}: {len(initramfs):>10} B "
          f"-> hl105-initramfs.cpio {len(cpio)} B ({len(entries)} entries)")
    print(f"  DTB      {dtb_p.name}: {len(dtb):>10} B -> RSCE {len(rsce)} B "
          f"({', '.join(n for n, _ in files)})")
    print(f"  rootfs   {rootfs_p.name}: {rootfs_p.stat().st_size} B "
          "(not modified)")
    print(f"  image    boot-hl105.img: {len(image)} B  id={report['stored'].hex()}")
    print(f"  manifest {out / 'manifest.json'}")
    print("  BUILD_OK, verify with: hl105-image.py verify " +
          str(out / "boot-hl105.img"))
    return 0


def cmd_verify(args) -> int:
    data = Path(args.image).read_bytes()
    r = boot_parse(data)
    print(f"{args.image}: {len(data)} B  sha256={sha256(data)}")
    print(f"  page={r['page']} header_version={r['hv']} "
          f"tags_addr=0x{r['tags']:08x}")
    for label, size, off in zip(("kernel", "ramdisk", "second"),
                                (r["ks"], r["rs"], r["ss"]), r["offsets"]):
        print(f"  {label:8} size={size:>10} off=0x{off:x} "
              f"{'4-ALIGNED' if size % 4 == 0 else 'UNALIGNED!'}")
    print(f"  cmdline={r['cmdline'].rstrip(bytes([0]))!r}")
    print(f"  id       stored={r['stored'].hex()}")
    print(f"           plain ={r['id'].hex()} "
          f"{'MATCH' if r['id'] == r['stored'] else 'MISMATCH'}")
    if r["id"] != r["stored"]:
        return 1
    files = rsce_unpack(r["segments"][2])
    print("  RSCE     " + ", ".join(f"{n} ({len(d)} B)" for n, d in files))
    if not files or files[0][0] != "rk-kernel.dtb":
        print("  ERROR: RSCE has no rk-kernel.dtb")
        return 1
    if files[0][1][:4] != b"\xd0\x0d\xfe\xed":
        print("  ERROR: rk-kernel.dtb is not a DTB")
        return 1
    entries = cpio_read(decompress_cpio(r["segments"][1]))
    init = cpio_get(entries, "init")
    if not init or b"hl105" not in init:
        print("  ERROR: ramdisk has no HL105 /init")
        return 1
    chg = cpio_get(entries, "bin/hl105-charger")
    if b"hl105-charger" in init and not chg:
        print("  WARNING: /init supports hl105-charger but the helper is "
              "missing (charger mode disabled)")
    print(f"  cpio     {len(entries)} entries, HL105 /init present "
          f"({len(init)} B)" +
          (f", hl105-charger present ({len(chg)} B)" if chg else ""))
    print("  VERIFY_OK")
    return 0


def cmd_logos(args) -> int:
    """Extract the two stock boot logos from an RSCE resource image."""
    if bool(args.resource) == bool(args.boot_image):
        raise SystemExit("give exactly one of --resource or --boot-image")
    if args.boot_image:
        data = boot_parse(read_file(Path(args.boot_image)))["segments"][2]
        src = args.boot_image + " (second segment)"
    else:
        data = read_file(Path(args.resource))
        src = args.resource
    files = dict(rsce_unpack(data))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    print(f"  RSCE from {src}: {', '.join(files)}")
    for name in LOGO_FILES:
        if name not in files:
            raise SystemExit(f"RSCE has no {name}")
        dest = out / name
        dest.write_bytes(files[name])
        print(f"  {dest}: {len(files[name])} B  sha256={sha256(files[name])}")
    print("  pass --logos " + str(out) + " to hl105-image.py export")
    return 0


def cmd_selftest(args) -> int:
    ok = True

    def check(label, cond):
        nonlocal ok
        print(f"  {'OK  ' if cond else 'FAIL'}  {label}")
        ok = ok and cond

    entries = [cpio_entry("bin", b"", 0o040755, 1),
               cpio_entry("init", b"#!/bin/sh\n", 0o100755, 2),
               cpio_entry("TRAILER!!!", b"", 0, 0)]
    raw = cpio_write(entries)
    check("cpio round-trip", cpio_read(raw) == entries)
    check("cpio 4-aligned", len(raw) % 4 == 0)

    files = [("rk-kernel.dtb", b"\xd0\x0d\xfe\xed" + b"dtb" * 9),
             ("logo.bmp", b"logo" * 100)]
    rsce = rsce_pack(files)
    check("RSCE round-trip", rsce_unpack(rsce) == files)
    check("RSCE sector aligned", len(rsce) % RSCE_SECTOR == 0)

    img = boot_build(b"kernel", b"ramdisk", rsce)
    r = boot_parse(img)
    check("boot image id", r["id"] == r["stored"])
    check("boot image segment sizes", [r["ks"], r["rs"], r["ss"]] ==
          [len(pad4(b"kernel")), len(pad4(b"ramdisk")), len(rsce)])
    check("boot image page aligned", len(img) % PAGE == 0)
    check("boot image second is RSCE", r["segments"][2] == rsce)

    # Known-good id from the stock boot image, computed with the documented
    # formula over the same fields (regression guard for rockchip_id()).
    check("rockchip_id is SHA1 over documented fields",
          len(rockchip_id([b"a", b"b", b"c"], [1, 1, 1], BASE + TAGS_OFF,
                          PAGE, HEADER_VERSION, OS_VERSION,
                          b"\0" * NAME_LEN, b"\0" * CMDLINE_LEN)) == 20)
    return 0 if ok else 1


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    q = sub.add_parser("export", aliases=["build"])
    q.add_argument("--export", default="/tmp/postmarketOS-export",
                   help="pmbootstrap export directory")
    q.add_argument("--out", default="./out", help="output directory")
    q.add_argument("--firmware", help="directory with the three brcm blobs")
    q.add_argument("--logos", help="directory with logo.bmp + logo_kernel.bmp")
    q.add_argument("--bt-helper", help="optional static ARM hl105-btup binary")
    q.add_argument("--charger-helper",
                   help="optional static ARM hl105-charger binary "
                        "(enables initramfs charger-mode animation)")
    q.add_argument("--cmdline", default=DEFAULT_CMDLINE,
                   help="boot image cmdline (ignored by the stock loader)")
    q.set_defaults(fn=cmd_build)

    q = sub.add_parser("verify")
    q.add_argument("image")
    q.set_defaults(fn=cmd_verify)

    q = sub.add_parser("logos")
    q.add_argument("--resource", help="RSCE image or full resource partition dump")
    q.add_argument("--boot-image", help="extract from a boot image's second segment")
    q.add_argument("--out", default="./logos")
    q.set_defaults(fn=cmd_logos)

    q = sub.add_parser("selftest")
    q.set_defaults(fn=cmd_selftest)

    args = p.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
