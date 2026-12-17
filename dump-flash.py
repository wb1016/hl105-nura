#!/usr/bin/env python3
"""dump-flash.py — back up the HL105 stock eMMC from Rockchip Loader/MaskROM.

Reads the active Rockchip parameter block, derives the partition map, and
dumps every selected partition to <out>/<name>.img with the rkbin
`rkdeveloptool` (rkbin/tools/rkdeveloptool in this repo). It never writes to
the tablet's flash.

Notes for HL105:
  * The active parameter block is at LBA 0x2000 (4 MiB) on this unit (LBA 0
    is zero), and the loader adds that LBA as a base to every mtdparts
    @offset. The script auto-probes LBA 0 and LBA 0x2000 and uses
    effective_start = parameter_lba + mtdparts_offset. Use --param-lba N to
    override.
  * Reads are done in 32 MiB chunks with rkdeveloptool rl. A 100%-0xCC chunk
    aborts the dump (that is a broken/restricted read path, not data).
  * Do NOT interrupt an rl read: a killed read wedges the USB gadget until a
    physical power-cycle. If a read fails, power-cycle the tablet, enter
    Loader mode again, and re-run the same command; finished partitions and
    complete chunks are resumed.
  * By default every partition is read a second time and compared against
    the saved file (--no-verify skips this; it roughly halves the time).
  * If the device is in MaskROM or exposes a restricted reader (0xCC above
    32 MiB), the script resets to MaskROM and uploads the RK3288 loader built
    by `bash build-loader.sh`.

Usage:
    python3 dump-flash.py [--out DIR] [--partitions NAME[,NAME...]]
                          [--loader FILE] [--rkdeveloptool FILE]
                          [--param-lba N] [--no-verify] [--force]

Outputs in --out (default: dumps/):
    <partition>.img   partition images (boot.img, recovery.img, resource.img, ...)
    parameter.bin     raw 1024-byte active parameter block
    parameter.txt     parameter text (header stripped)
    partitions.tsv    effective map: name, start LBA, sectors, bytes, sha256
    manifest.json     machine-readable dump metadata and sha256 sums
    SHA256SUMS        `sha256sum -c SHA256SUMS` compatible list
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SECTOR = 512
CHUNK_SECTORS = 65536          # 32 MiB, same chunk size as the bring-up dump
PARAM_SECTORS = 2              # 1024-byte parameter block
PARAM_CANDIDATES = (0, 0x2000)  # HL105's active block is at LBA 0x2000
LOADER_INI = HERE / "rkbin" / "RKBOOT" / "RK3288MINIALL.ini"
COPY_BLOCK = 1 << 20


def log(msg):
    print(msg, flush=True)


def die(msg, code=1):
    print(f"error: {msg}", file=sys.stderr, flush=True)
    raise SystemExit(code)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(COPY_BLOCK)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def is_all_cc(path):
    """True if the (non-empty) file consists entirely of 0xCC bytes."""
    size = os.path.getsize(path)
    if size == 0:
        return False
    seen = 0
    with open(path, "rb") as f:
        while True:
            b = f.read(COPY_BLOCK)
            if not b:
                break
            seen += len(b)
            if b.count(0xCC) != len(b):
                return False
    return seen > 0


def files_equal_at(path_a, path_b, offset=0):
    """Compare path_b with a region of path_a starting at byte offset."""
    with open(path_a, "rb") as fa, open(path_b, "rb") as fb:
        fa.seek(offset)
        while True:
            ba = fa.read(COPY_BLOCK)
            bb = fb.read(COPY_BLOCK)
            if ba != bb:
                return False
            if not ba:
                return True


def parse_int(s):
    s = s.decode() if isinstance(s, bytes) else s
    s = s.strip()
    if s.lower().startswith("0x"):
        return int(s, 16)
    return int(s, 10)


def parse_parameter(blob):
    """Return {'parts': [(name, raw_size, raw_off)], 'text': bytes} or None."""
    if len(blob) < 16 or blob[:4] != b"PARM":
        return None
    m = re.search(rb"mtdparts=[^:\r\n]*:([^\s\r\n\x00]+)", blob)
    if not m:
        return None
    raw_parts = []
    for item in m.group(1).split(b","):
        em = re.match(
            rb"^(-|0x[0-9A-Fa-f]+|\d+)@(0x[0-9A-Fa-f]+|\d+)\(([^)]+)\)$",
            item.strip(),
        )
        if not em:
            return None
        size_s = em.group(1)
        off = parse_int(em.group(2))
        name = em.group(3).decode("ascii", "replace")
        if size_s == b"-":
            size = None
        else:
            size = parse_int(size_s)
        raw_parts.append((name, size, off))
    if not raw_parts:
        return None
    return {"parts": raw_parts, "text": m.group(1)}


def extract_parameter_text(blob):
    if len(blob) >= 8:
        n = int.from_bytes(blob[4:8], "little")
        if 0 < n <= len(blob) - 8:
            return blob[8:8 + n]
    text = blob[8:].split(b"\x00", 1)[0]
    return text


def find_rkdeveloptool(arg):
    if arg:
        p = Path(arg)
        if not p.is_file():
            die(f"rkdeveloptool not found: {p}")
        if not os.access(p, os.X_OK):
            die(f"rkdeveloptool is not executable: {p}")
        return str(p)
    env = os.environ.get("RKDEVELOPTOOL")
    if env:
        p = Path(env)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        die(f"RKDEVELOPTOOL is not an executable file: {env}")
    bundled = HERE / "rkbin" / "tools" / "rkdeveloptool"
    if bundled.is_file() and os.access(bundled, os.X_OK):
        return str(bundled)
    which = shutil.which("rkdeveloptool")
    if which:
        return which
    die("rkdeveloptool not found; run `git submodule update --init --recursive` "
        "(uses rkbin/tools/rkdeveloptool), or pass --rkdeveloptool PATH")


def ini_loader_name():
    try:
        txt = LOADER_INI.read_text(errors="replace")
    except OSError:
        return None
    in_output = False
    for line in txt.splitlines():
        line = line.strip()
        if line.startswith("["):
            in_output = line == "[OUTPUT]"
            continue
        if in_output and line.startswith("PATH="):
            return line.split("=", 1)[1].strip()
    return None


def find_loader(arg):
    if arg:
        p = Path(arg)
        if not p.is_file():
            die(f"loader not found: {p}")
        return p
    candidates = []
    iname = ini_loader_name() or "rk3288_loader_v1.12.263.bin"
    candidates += [HERE / "build" / iname, HERE / iname]
    for base in (HERE / "build", HERE):
        if base.is_dir():
            candidates += sorted(base.glob("rk3288_loader_v*.bin"))
    seen = set()
    for p in candidates:
        key = str(p)
        if key in seen:
            continue
        seen.add(key)
        if p.is_file():
            return p
    return None


class Tool:
    def __init__(self, path):
        self.path = path

    def run(self, args, timeout=None):
        cmd = [self.path] + [str(a) for a in args]
        try:
            p = subprocess.run(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, errors="replace", timeout=timeout,
            )
        except FileNotFoundError:
            die(f"cannot execute {self.path}")
        except subprocess.TimeoutExpired:
            return 124, f"timed out after {timeout}s"
        except OSError as e:
            die(f"cannot execute {self.path}: {e}")
        return p.returncode, p.stdout or ""

    def tail(self, out, n=5):
        lines = [ln.strip() for ln in out.replace("\r", "\n").splitlines()
                 if ln.strip() and "Read LBA to file" not in ln]
        return " | ".join(lines[-n:])


def get_total_sectors(tool):
    rc, out = tool.run(["rfi"], timeout=30)
    if rc != 0:
        return None
    m = re.search(r"Flash Size:\s*(\d+)\s*Sectors", out)
    if m:
        n = int(m.group(1))
        return n if n > 0 else None
    return None


def read_to_file(tool, lba, sectors, path):
    """Run rl and validate exact size; return (ok, detail). No timeout: a
    killed rl read wedges the gadget."""
    p = Path(path)
    try:
        p.unlink()
    except FileNotFoundError:
        pass
    rc, out = tool.run(["rl", str(lba), str(sectors), str(p)])
    expected = sectors * SECTOR
    if rc != 0:
        try:
            p.unlink()
        except OSError:
            pass
        return False, f"rkdeveloptool rl rc={rc} ({tool.tail(out)})"
    if not p.is_file() or p.stat().st_size != expected:
        got = p.stat().st_size if p.is_file() else "missing"
        try:
            p.unlink()
        except OSError:
            pass
        return False, f"rkdeveloptool rl output {got}, expected {expected} bytes ({tool.tail(out)})"
    if is_all_cc(p):
        try:
            p.unlink()
        except OSError:
            pass
        return False, "chunk is 100% 0xCC (broken/restricted read path)"
    return True, ""


def device_present(tool):
    rc, out = tool.run(["ld"], timeout=30)
    return "DevNo=" in out or ("Vid=0x" in out and "Pid=0x" in out)


def enter_loader(tool, outdir, loader_arg):
    """Make sure a full-read loader is running. Returns total sectors."""
    if not device_present(tool):
        die(
            "no Rockchip USB device found.\n"
            "On HL105: power off, connect the DC jack, hold VOLUME UP, then plug\n"
            "the micro-USB cable (VBUS comes from the DC jack, not the USB-B port).\n"
            "Check `rkbin/tools/rkdeveloptool ld`; it must report a Loader device."
        )

    total = get_total_sectors(tool)
    probe = outdir / ".probe.bin"

    def reader_ok(n):
        if not n:
            return False
        lba = 65536 if n > 65536 + 512 else max(0, n - 512)
        try:
            ok, detail = read_to_file(tool, lba, 512, probe)
            if not ok:
                log(f"  read probe at LBA {lba} failed: {detail}")
            return ok
        finally:
            try:
                probe.unlink()
            except FileNotFoundError:
                pass

    if total and reader_ok(total):
        return total

    loader = find_loader(loader_arg)
    if loader is None:
        hint = (f"missing loader; run `bash {HERE / 'build-loader.sh'}` first"
                if not loader_arg else f"loader not found: {loader_arg}")
        die(
            f"device is in MaskROM or the current loader cannot read past 32 MiB; {hint}.\n"
            "(Alternatively re-enter Loader mode and check `rkdeveloptool ld`.)"
        )

    log("read path is not usable — resetting to MaskROM (rd 3) and uploading loader")
    tool.run(["rd", "3"], timeout=30)
    time.sleep(3)
    rc, out = tool.run(["db", str(loader)], timeout=180)
    if rc != 0 or "succeeded" not in out.lower():
        die(
            "loader upload failed: " + (tool.tail(out) or f"rc={rc}") + "\n"
            "Power-cycle the tablet (power off, hold VOLUME UP, replug USB) and retry."
        )
    log(f"uploaded loader {loader}")

    total = None
    for _ in range(15):
        time.sleep(1)
        total = get_total_sectors(tool)
        if total and reader_ok(total):
            return total
    die(
        "loader uploaded but rfi/read probe failed.\n"
        "Power-cycle the tablet: unplug, hold VOLUME UP, replug USB, then retry."
    )


def read_parameter(tool, outdir, forced_lba):
    candidates = [forced_lba] if forced_lba is not None else list(PARAM_CANDIDATES)
    tmp = outdir / ".parameter.tmp"
    try:
        for lba in candidates:
            ok, _detail = read_to_file(tool, lba, PARAM_SECTORS, tmp)
            if not ok:
                continue
            blob = tmp.read_bytes()
            parsed = parse_parameter(blob)
            if parsed is not None:
                return lba, blob, parsed
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
    if forced_lba is not None:
        die(f"no valid Rockchip parameter with mtdparts at LBA {forced_lba}")
    die(
        "no Rockchip parameter block (PARM ... mtdparts=...) found at LBA 0 "
        "or LBA 0x2000; pass --param-lba N"
    )


def build_map(parsed, param_lba, total_sectors):
    parts = []
    for idx, (name, raw_size, off) in enumerate(parsed["parts"]):
        start = param_lba + off
        if raw_size is None:
            if idx != len(parsed["parts"]) - 1:
                die(f"partition {name}: '-' size is only valid for the last entry")
            sectors = total_sectors - start
        else:
            sectors = raw_size
        if start < 0 or sectors <= 0:
            die(f"partition {name}: invalid start/size {start}/{sectors}")
        if start + sectors > total_sectors:
            die(f"partition {name}: LBA {start}+{sectors} exceeds flash size "
                f"{total_sectors} (wrong --param-lba?)")
        parts.append({
            "name": name,
            "start_lba": start,
            "sectors": sectors,
            "bytes": sectors * SECTOR,
        })
    return parts


def write_manifest(outdir, manifest):
    path = outdir / "manifest.json"
    tmp = outdir / "manifest.json.tmp"
    tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def write_sha256sums(outdir, manifest):
    lines = []
    seen = set()
    param = manifest.get("parameter")
    if param and (outdir / param["file"]).is_file():
        lines.append((param["sha256"], param["file"]))
        seen.add(param["file"])
    for name in sorted(manifest.get("partitions", {})):
        e = manifest["partitions"][name]
        f = e.get("file")
        if f and f not in seen and (outdir / f).is_file():
            lines.append((e["sha256"], f))
            seen.add(f)
    lines.sort(key=lambda x: x[1])
    (outdir / "SHA256SUMS").write_text(
        "".join(f"{sha}  {fname}\n" for sha, fname in lines)
    )


def write_partitions_tsv(outdir, manifest, parts):
    entries = manifest.get("partitions", {})
    lines = ["name\tstart_lba\tstart_hex\tsectors\tbytes\tsha256\n"]
    for p in parts:
        e = entries.get(p["name"], {})
        sha = e.get("sha256", "") if e.get("start_lba") == p["start_lba"] and \
            e.get("sectors") == p["sectors"] else ""
        lines.append(
            f"{p['name']}\t{p['start_lba']}\t0x{p['start_lba']:x}\t"
            f"{p['sectors']}\t{p['bytes']}\t{sha}\n"
        )
    (outdir / "partitions.tsv").write_text("".join(lines))


def progress(label, done, total):
    if total <= 0:
        return
    pct = int(done * 100 / total)
    width = 30
    filled = min(width, done * width // total)
    bar = "#" * filled + "-" * (width - filled)
    sys.stdout.write(f"\r  {label} [{bar}] {pct:3d}%")
    sys.stdout.flush()


def read_partition(tool, outdir, p, do_verify, force=False):
    name = p["name"]
    start = p["start_lba"]
    sectors = p["sectors"]
    expected = p["bytes"]
    out_path = outdir / f"{name}.img"
    tmp = outdir / f".{name}.chunk.tmp"
    chunk_bytes = CHUNK_SECTORS * SECTOR

    if force and out_path.exists():
        out_path.unlink()

    # Resume a partial file after a failed/interrupted run. Only append chunks
    # that were fully read before; round down to a chunk boundary first.
    have_sectors = 0
    if out_path.is_file():
        size = out_path.stat().st_size
        if size > expected:
            die(f"{out_path} is larger than partition ({size} > {expected}); use --force")
        if size == expected:
            die(f"{out_path} already has full size; use --force to re-dump")
        have_sectors = (size // chunk_bytes) * CHUNK_SECTORS
        with open(out_path, "r+b") as f:
            f.truncate(have_sectors * SECTOR)
        if have_sectors:
            log(f"  resuming {name} at LBA {start + have_sectors} "
                f"({have_sectors}/{sectors} sectors already present)")

    mode = "ab" if have_sectors else "wb"
    total_chunks = (sectors + CHUNK_SECTORS - 1) // CHUNK_SECTORS

    try:
        with open(out_path, mode) as dst:
            done = have_sectors
            while done < sectors:
                n = min(CHUNK_SECTORS, sectors - done)
                ok, detail = read_to_file(tool, start + done, n, tmp)
                if not ok:
                    die(
                        f"read failed at LBA {start + done} ({name}): {detail}\n"
                        "Do NOT kill rkdeveloptool. Check USB/DC power; power-cycle the\n"
                        "tablet, re-enter Loader mode and re-run the same command to resume."
                    )
                with open(tmp, "rb") as src:
                    shutil.copyfileobj(src, dst, COPY_BLOCK)
                tmp.unlink()
                done += n
                progress(f"read {name}", done, sectors)
            dst.flush()
            os.fsync(dst.fileno())
        if not sys.stdout.isatty():
            sys.stdout.write("\n")
        else:
            sys.stdout.write("\n")
        sys.stdout.flush()
        if out_path.stat().st_size != expected:
            die(f"{out_path}: size is {out_path.stat().st_size}, expected {expected}")
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass

    if do_verify:
        done = 0
        try:
            while done < sectors:
                n = min(CHUNK_SECTORS, sectors - done)
                ok, detail = read_to_file(tool, start + done, n, tmp)
                if not ok:
                    die(
                        f"verify read failed at LBA {start + done} ({name}): {detail}\n"
                        "Power-cycle, re-enter Loader mode and re-run to resume/verify."
                    )
                if not files_equal_at(out_path, tmp, done * SECTOR):
                    die(
                        f"VERIFY MISMATCH for {name} at LBA {start + done}: "
                        "the dump is not trustworthy. Power-cycle the device and "
                        "re-run with --force."
                    )
                tmp.unlink()
                done += n
                progress(f"verify {name}", done, sectors)
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass
        sys.stdout.write("\n")
        sys.stdout.flush()
    return sha256_file(out_path)


def main():
    ap = argparse.ArgumentParser(
        description="Dump the HL105 stock eMMC partitions in Rockchip Loader mode.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("Usage:", 1)[1].split("Outputs", 1)[0],
    )
    ap.add_argument("--out", default=str(HERE / "dumps"),
                    help="output directory (default: dumps/)")
    ap.add_argument("--partitions", metavar="NAME[,NAME...]",
                    help="comma-separated partitions to dump (default: all)")
    ap.add_argument("--loader", metavar="FILE",
                    help="RK3288 loader for MaskROM upload "
                         "(default: build/rk3288_loader_v1.12.263.bin)")
    ap.add_argument("--rkdeveloptool", metavar="FILE",
                    help="rkdeveloptool binary (default: rkbin/tools/rkdeveloptool)")
    ap.add_argument("--param-lba", metavar="N", default=None,
                    help="parameter block LBA (default: auto-detect 0 or 0x2000)")
    ap.add_argument("--no-verify", action="store_true",
                    help="skip the second read/compare pass")
    ap.add_argument("--force", action="store_true",
                    help="re-dump partitions even if manifest says complete")
    args = ap.parse_args()

    try:
        forced_param_lba = int(args.param_lba, 0) if args.param_lba is not None else None
    except ValueError:
        die(f"invalid --param-lba: {args.param_lba}")

    outdir = Path(args.out).resolve()
    outdir.mkdir(parents=True, exist_ok=True)

    tool_path = find_rkdeveloptool(args.rkdeveloptool)
    tool = Tool(tool_path)
    log(f"using rkdeveloptool: {tool_path}")

    total_sectors = enter_loader(tool, outdir, args.loader)
    log(f"flash size: {total_sectors} sectors ({total_sectors * SECTOR / (1 << 30):.2f} GiB)")

    param_lba, param_blob, parsed = read_parameter(
        tool, outdir, forced_param_lba)
    if forced_param_lba is None and param_lba not in PARAM_CANDIDATES:
        die(f"unexpected parameter LBA {param_lba}")
    log(f"parameter block: LBA {param_lba} (0x{param_lba:x})")

    parts = build_map(parsed, param_lba, total_sectors)
    by_name = {p["name"]: p for p in parts}
    if len(by_name) != len(parts):
        die("duplicate partition names in parameter")

    if args.partitions:
        want = []
        for n in args.partitions.split(","):
            n = n.strip()
            if not n:
                continue
            if n not in by_name:
                die(f"unknown partition '{n}'; available: "
                    + ", ".join(p["name"] for p in parts))
            if n not in want:
                want.append(n)
        selected = [by_name[n] for n in want]
    else:
        selected = list(parts)

    # Parameter block files (raw + text). Preserve exact 1024 bytes.
    param_bin = outdir / "parameter.bin"
    param_bin.write_bytes(param_blob)
    (outdir / "parameter.txt").write_bytes(extract_parameter_text(param_blob))
    param_sha = sha256_file(param_bin)

    if not args.no_verify:
        # Re-read parameter and compare (cheap; catches broken reads early).
        tmp = outdir / ".parameter.verify.tmp"
        try:
            ok, detail = read_to_file(tool, param_lba, PARAM_SECTORS, tmp)
            if not ok or tmp.read_bytes() != param_blob:
                die(f"parameter verification failed at LBA {param_lba}: "
                    f"{detail or 'content mismatch'}")
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass

    # Load previous manifest only if it describes the same device map.
    manifest_path = outdir / "manifest.json"
    manifest = {}
    if manifest_path.is_file():
        try:
            old = json.loads(manifest_path.read_text())
            if old.get("total_sectors") == total_sectors and \
                    old.get("parameter_lba") == param_lba:
                manifest = old
        except (OSError, ValueError):
            pass
    manifest.update({
        "total_sectors": total_sectors,
        "flash_bytes": total_sectors * SECTOR,
        "parameter_lba": param_lba,
        "parameter": {
            "file": "parameter.bin",
            "lba": param_lba,
            "sectors": PARAM_SECTORS,
            "bytes": PARAM_SECTORS * SECTOR,
            "sha256": param_sha,
        },
        "partitions": manifest.get("partitions", {}),
    })
    # Drop entries not present in the current map.
    manifest["partitions"] = {
        k: v for k, v in manifest["partitions"].items() if k in by_name
    }
    write_manifest(outdir, manifest)
    write_partitions_tsv(outdir, manifest, parts)
    write_sha256sums(outdir, manifest)

    # Sketch the map and free-space requirement.
    log("")
    log(f"{'name':16s} {'start LBA':>10s} {'start hex':>10s} "
        f"{'sectors':>10s} {'size':>10s}")
    for p in parts:
        mark = "*" if p in selected else " "
        log(f"{mark}{p['name']:15s} {p['start_lba']:10d} "
            f"0x{p['start_lba']:08x} {p['sectors']:10d} "
            f"{p['bytes'] / (1 << 20):8.2f} MiB")

    # Work out what still needs space (completed entries are skipped).
    need = PARAM_SECTORS * SECTOR
    for p in selected:
        e = manifest["partitions"].get(p["name"])
        f = outdir / f"{p['name']}.img"
        complete = (
            not args.force and e and
            e.get("start_lba") == p["start_lba"] and
            e.get("sectors") == p["sectors"] and
            e.get("bytes") == p["bytes"] and
            e.get("sha256") and f.is_file() and
            f.stat().st_size == p["bytes"]
        )
        if complete:
            continue
        have = f.stat().st_size if f.is_file() and not args.force else 0
        have = min(have, p["bytes"])
        need += max(0, p["bytes"] - have)
    free = shutil.disk_usage(outdir).free
    if need + (64 << 20) > free:
        die(
            f"not enough free space in {outdir}: need ~{need / (1 << 30):.2f} GiB "
            f"(+64 MiB temp), have {free / (1 << 30):.2f} GiB.\n"
            "Use --out elsewhere or select smaller partitions, e.g. "
            "--partitions boot,recovery,resource"
        )

    log("")
    ok_count = 0
    for idx, p in enumerate(selected, 1):
        name = p["name"]
        f = outdir / f"{name}.img"
        e = manifest["partitions"].get(name)
        complete = (
            not args.force and e and
            e.get("start_lba") == p["start_lba"] and
            e.get("sectors") == p["sectors"] and
            e.get("bytes") == p["bytes"] and
            e.get("sha256") and f.is_file() and
            f.stat().st_size == p["bytes"]
        )
        if complete:
            log(f"[{idx}/{len(selected)}] {name}: already complete, skipping "
                f"(sha256 {e['sha256'][:16]}…)")
            ok_count += 1
            continue

        # Drop any stale manifest entry before touching the file so an
        # interrupted re-dump never leaves a hash claiming the old content.
        if manifest["partitions"].pop(name, None) is not None:
            write_manifest(outdir, manifest)
            write_partitions_tsv(outdir, manifest, parts)
            write_sha256sums(outdir, manifest)

        log(f"[{idx}/{len(selected)}] {name}: LBA {p['start_lba']} "
            f"+{p['sectors']} sectors ({p['bytes'] / (1 << 20):.2f} MiB)")
        if f.is_file() and f.stat().st_size == p["bytes"] and not args.force:
            # Crash after finishing the read but before manifest update:
            # verify/hash the existing file instead of reading it all again.
            log("  file has full size but no manifest entry; verifying/hashing")
            if not args.no_verify:
                tmp = outdir / f".{name}.chunk.tmp"
                done = 0
                try:
                    while done < p["sectors"]:
                        n = min(CHUNK_SECTORS, p["sectors"] - done)
                        ok, detail = read_to_file(
                            tool, p["start_lba"] + done, n, tmp)
                        if not ok:
                            die(f"verify read failed for {name}: {detail}")
                        if not files_equal_at(f, tmp, done * SECTOR):
                            die(f"VERIFY MISMATCH for {name}; re-run with --force")
                        tmp.unlink()
                        done += n
                        progress(f"verify {name}", done, p["sectors"])
                finally:
                    try:
                        tmp.unlink()
                    except FileNotFoundError:
                        pass
                sys.stdout.write("\n")
            sha = sha256_file(f)
        else:
            sha = read_partition(tool, outdir, p, not args.no_verify,
                                 force=args.force)

        manifest["partitions"][name] = {
            "file": f"{name}.img",
            "start_lba": p["start_lba"],
            "sectors": p["sectors"],
            "bytes": p["bytes"],
            "sha256": sha,
        }
        write_manifest(outdir, manifest)
        write_partitions_tsv(outdir, manifest, parts)
        write_sha256sums(outdir, manifest)
        log(f"  sha256 {sha}")
        ok_count += 1

    log("")
    log(f"=== done: {ok_count}/{len(selected)} partition(s) dumped to {outdir} ===")
    log(f"parameter: LBA {param_lba} -> {param_bin} (sha256 {param_sha})")
    if "recovery" in by_name:
        r = by_name["recovery"]
        log(f"recovery:  LBA {r['start_lba']} (0x{r['start_lba']:x}), "
            f"{r['sectors']} sectors")
    log(f"verify with: (cd {outdir} && sha256sum -c SHA256SUMS)")
    if "boot" in selected or "recovery" in selected or "resource" in selected:
        log("next step (logos): python3 hl105-image.py logos "
            "--boot-image dumps/boot.img --out logos")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\ninterrupted — do NOT unplug mid-read; if a read was running, "
              "power-cycle the tablet before retrying", file=sys.stderr)
        sys.exit(130)
    except BrokenPipeError:
        try:
            sys.stdout.close()
        except OSError:
            pass
        sys.exit(0)
