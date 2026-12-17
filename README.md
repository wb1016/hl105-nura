# Nura port for Homelearn HL105

Build and flash a Nura image for the HL105 education tablet,
using a mainline kernel and the stock Rockchip boot chain.

## Device specs (short)

| Field | Value |
| --- | --- |
| Manufacturer | homelearn |
| Name | HL105 |
| Codename | `homelearn-hl105` |
| Released | 2016 |
| Type | tablet |
| SoC | Rockchip RK3288W |
| CPU | 4× Cortex-A17 (32-bit ARMv7) |
| GPU | Mali-T760 MP4 (mainline `panfrost`) |
| Display | 9.4″ 800×1280 MIPI-DSI, native portrait (Android rotates 180°), ~59.7 Hz |
| Storage | 32 GB eMMC (Samsung BJTD4R) |
| Memory | 2 GB LPDDR2 (2012 MiB) |
| Architecture | `armv7` |
| Original OS | Android 6.0.1 (API 23), build `SIGONG101-V2.0.31-20220419`, vendor kernel 3.10.0 |

# Installation

## Prerequisites

- Linux host (x86-64 for the prebuilt rkbin tools)
- `git`
- `pmbootstrap` 3.13.0+
- `adb`
- `clang` and `lld` (for the static ARM BT helper, `build-hl105-btup.sh`)
- Python 3 (stdlib only for the scripts)
- `e2fsprogs` (`tune2fs` and `resize2fs`)
- ~10 GB free space for building, plus ~32 GB if dumping the full stock flash
- `rkbin/tools/rkdeveloptool` needs `libusb-1.0`

## Cloning repository

```sh
git clone https://github.com/wb1016/hl105-nura.git
./repo-init.sh
```

`repo-init.sh` initializes the `pmaports` and `rkbin` submodules,
clones the two package repos and downloads `twrp_hl105.img`.

## Extracting the firmware blobs

These are proprietary vendor files.
Extract them from your own device, do not redistribute them.
No root adb is needed here. Readable without root on stock Android system.
The stock Android system has USB ADB enabled without auth dialog,
allowing all incomming ADB connections.

Wi-Fi (`brcmfmac`) and Bluetooth (`hci_bcm`) are built into the kernel,
so the initramfs needs the stock blobs.
Pull them from the stock Android system and rename them.

```sh
adb pull /system/etc/firmware/fw_bcm4339a0_ag.bin blobs/brcmfmac4339-sdio.bin
adb pull /system/etc/firmware/nvram_AP6335.txt blobs/brcmfmac4339-sdio.txt
adb pull /vendor/firmware/bcm4339a0.hcd blobs/BCM4335C0.hcd
```

| File | Size | sha256 (stock build) |
| --- | --- | --- |
| `brcmfmac4339-sdio.bin` | 541,314 B | `16cbdac88d49c2f76eea461cf6c81e3866572f850fe29be726555549ac1c8f55` |
| `brcmfmac4339-sdio.txt` | 2,366 B | `3d3581679a62149393faf7852558b65a1459222957b439df45a252ecafc6d9de` |
| `BCM4335C0.hcd` | 57,291 B | `020f532b7a327321a4955101c6f358f6187f01e25e3ff5e3b8c72c6f55a8d125` |

Hashes may differ per unit, as they might have different Android builds.

## Building rkbin loader

Build the RK3288 MaskROM/download loader from the pinned rkbin tree:

```sh
./build-loader.sh
```

## Dumping stock flash storage

Enter Loader mode by:
1. power off the device
2. unplug DC jack and plug USB cable
3. hold Vol Up
4. plug DC jack

`rkbin/tools/rkdeveloptool ld` should then report a Loader device (`DevNo=...`).
on HL105 the micro-USB type-B port has no VBUS. DC connector has the VBUS broken out instead.
because RK3288 detects VBUS connection to enter loader, re-plugging DC jack is enough to trigger loader mode.

Keep the dump as rollback and verify it before any write. In Loader mode:

```sh
python3 dump-flash.py --out dumps
# or only the partitions needed for the next step:
python3 dump-flash.py --out dumps --partitions boot,recovery,resource
```

The full dump includes `userdata` and needs ~30 GiB free.
use `--partitions` to dump only what you need.
The stock `boot.img`, `recovery.img` and `resource.img` from the dump
are the inputs for the next step. Verify with:

```sh
cd dumps && sha256sum -c SHA256SUMS
```

## Extracting boot logos

`--logos DIR` expects `logo.bmp` (170,326 B) and `logo_kernel.bmp`(19,160 B).
They are inside an RSCE (Rockchip resource) image.

The logos are optional. Without them, the boot logo is blank.

### Using the stock boot/recovery image from dump

```sh
python3 hl105-image.py logos --boot-image dumps/boot.img --out logos
```

This reads the `second` segment and unpacks its RSCE (validating each entry's
SHA1) into `logos/logo.bmp` and `logos/logo_kernel.bmp`.

Equivalently, use Rockchip's `resource_tool` from rkbin on the dumped
`resource` partition image (or the extracted `second` segment):

```sh
mkdir -p unpack && cd unpack
resource_tool --unpack --image=/path/to/dumps/resource.img --verbose
ls -l out/
```

Both produce `rk-kernel.dtb` (vendor DTB, 133,827 B), `logo.bmp` and
`logo_kernel.bmp`. RSCE layout: `RSCE` header at offset 0, 0x200-byte `ENTR`
index entries starting at 0x200, then 512-byte-aligned data; each entry holds
a SHA1 of its content and its data offset in 512-byte sectors. A whole
16 MiB partition image works as input (trailing zeros are ignored).

### Using TWRP (if you already have it running)

```sh
adb exec-out 'dd if=/dev/block/platform/ff0f0000.rksdmmc/by-name/resource bs=4096 count=4096 2>/dev/null' > dumps/resource.img
python3 hl105-image.py logos --resource dumps/resource.img --out logos
```

## Flashing TWRP

Derive the `recovery` partition LBA from your own `parameter` block/dump
(`dumps/partitions.tsv` / `dumps/parameter.txt` from `dump-flash.py`).
Use the offset from the active `parameter` text (`0x26000` / 155648 on my unit),
not the TWRP sysfs physical start.
This unit's active parameter block sits at physical LBA `0x2000`
and the stock loader's `rkdeveloptool` LBA addresses
are relative to it (physical start = loader LBA + `0x2000`.
`rl 0` reads the `PARM` block at physical `0x2000` and `rl 0x16000` reads
the physical `0x18000` boot partition).
Passing the physical sysfs start (`0x28000`) to `rkdeveloptool wl`
writes 4 MiB into the partition and overflows into the next one.
Check your own unit's map with a small `rkdeveloptool rl` probe before writing.

Enter rockchip loader by plugging in USB cable and DC power while powered off, and holding Vol Up.

```sh
rkdeveloptool ld
# must report a Loader
rkdeveloptool wl <RECOVERY_LBA> twrp_hl105.img
rkdeveloptool rl <RECOVERY_LBA> <image_sectors> recovery-readback.img
sha256sum twrp_hl105.img recovery-readback.img
# must match
```
then boot TWRP. The POWER+VOLUME UP combo does not boot recovery on the
HL105: the stock loader uses the same Volume Up ADC key for rockusb and
recovery and selects with its VBUS check (`rockusb && VBUS != 0` vs
`recovery && VBUS == 0`), and on this board that check is high even with the
DC jack and micro-USB unplugged, so POWER+VOLUME UP always enters Loader mode.

Boot TWRP from the stock Android still in `boot` with `adb reboot recovery`
(stock Android has adb enabled, as used above). If stock Android is no longer
available, write a Rockchip BCB (`boot-recovery` at byte offset `0x4000` /
16 KiB of `misc`, i.e. a 48 KiB `misc.img`-layout image) and do a normal
power-on without keys: the loader then boots `recovery`. Note that this TWRP
3.0.2-0 was built without `BOARD_RECOVERY_BLDRMSG_OFFSET`, so it reads and
clears the BCB at offset 0, not 16 KiB; zero the 16 KiB BCB (first 48 KiB of
`misc`) before leaving recovery or the loader will boot recovery again on the
next power-on. After TWRP is up, reboot to `boot` for the installed system.

TWRP now boots with root adb (`adb shell id` -> `uid=0(root)`), which is the
flashing environment for the remaining steps. `boot` keeps the stock boot
image for now; it receives the HL105 boot image later.

## Building Nura images

`pmbootstrap` builds the system. The stock Rockchip loader cannot boot its plain `boot.img`,
so `hl105-image.py` turns the exported files into the image the loader accepts.
`hl105-recovery-zip.py` wraps both images in a TWRP flashable ZIP and expands
the rootfs ext4 filesystem to fill the whole `userdata` partition after
flashing.

The rootfs image is intentionally small.
It only needs to hold the installed Nura rootfs, not the 26 GiB `userdata` partition.
The TWRP package grows the ext4 filesystem to the full partition after writing the image.

### Choosing the UI and service manager

```sh
pmbootstrap init
```

Select channel `edge` and device `homelearn-hl105`
(arch `armv7` and flash method `none` come from `deviceinfo`).
The UI (`console`, `xfce4`, ...) and service manager (`openrc`, `systemd`) are your choice.
The image scripts work with any of them.

### Building and exporting the images

Build and export a split, content-sized rootfs image:

```sh
pmbootstrap build linux-homelearn-hl105
pmbootstrap build device-homelearn-hl105
pmbootstrap config extra_space 0
```

`--split` makes `pmbootstrap` create a standalone `homelearn-hl105-root.img`
instead of the combined whole-disk `homelearn-hl105.img`. It also writes a
`/boot` entry into the rootfs `/etc/fstab` for the separate ext2 boot image
(`homelearn-hl105-boot.img`) it creates; the HL105 has no `/boot` partition
(kernel, initramfs and DTB live in the Android `boot` partition), so the
injected initramfs `/init` removes that stale `/boot` line before
`switch_root`. (Without this, systemd waits for the missing boot UUID and
drops to emergency mode with "Dependency failed for /boot".)
```sh
pmbootstrap install --split --filesystem ext4
```
export as disk images.
```sh
pmbootstrap export
```

TWRP 3.0.2-0 ships e2fsprogs 1.42.9, which cannot resize newer ext4 features.
Strip them from the small exported rootfs image first. Removing `metadata_csum`
does not rewrite the existing journal superblock, which still carries the
`journal_checksum_v3` feature; recreate the journal so TWRP's e2fsck accepts it.
```sh
sudo tune2fs -O ^metadata_csum,^metadata_csum_seed,^orphan_file,^has_journal \
    /tmp/postmarketOS-export/homelearn-hl105-root.img
sudo tune2fs -j /tmp/postmarketOS-export/homelearn-hl105-root.img
sudo resize2fs -s /tmp/postmarketOS-export/homelearn-hl105-root.img
```

Execute image builder:
- 16 KiB pages, stock A0 addresses, Rockchip custom SHA-1 `id` over kernel/ramdisk/second
- packs `rk-kernel.dtb` into an RSCE resource image in `second`
- replaces the initramfs `/init` with that mounts the `userdata` partition ,`switch_root`s
- keeps Nura's configfs USB gadget the firmware path and `unudhcpd`
```sh
./build-hl105-btup.sh out/hl105-btup-arm
python3 hl105-image.py export --export /tmp/postmarketOS-export --out out \
    --firmware blobs --logos logos --bt-helper out/hl105-btup-arm

python3 hl105-image.py verify out/boot-hl105.img
```

`out/` contains `boot-hl105.img`, `hl105.resource`, `hl105-initramfs.cpio`
and `manifest.json` (sha256 of inputs/outputs, boot image constants and id).
The rootfs image is the exported (and TWRP-prepared) `homelearn-hl105-root.img`.
It is not modified by `hl105-image.py` and its hash is in `manifest.json`.

All options are optional, but `--firmware` is needed for Wi-Fi/BT and
`--bt-helper` (static ARM helper built by `build-hl105-btup.sh`, requires
`clang` and `lld`) is recommended: without it the built-in `hci_bcm` controller
auto-powers off before `bluetoothd` starts and the HCD blob is not present in
the rootfs. `--logos DIR` and `--cmdline STR` (default `panic=5`; the loader
ignores the header cmdline and builds bootargs from the CRC-protected
`parameter` block) are the remaining options.
`hl105-image.py selftest` checks the builders.

## Flashing with TWRP

Build a TWRP flashable ZIP from the two images:

```sh
python3 hl105-recovery-zip.py build --boot-image out/boot-hl105.img \
    --rootfs /tmp/postmarketOS-export/homelearn-hl105-root.img \
    --out out/hl105-flash.zip

python3 hl105-recovery-zip.py inspect out/hl105-flash.zip
```

The ZIP holds compressed images plus a shell `update-binary`
that streams `unzip -p | gunzip -c | dd` into the partitions,
with a sha1 check before and after each `dd`. It then runs TWRP's built-in
`e2fsck` and `resize2fs` on `userdata` so the small ext4 rootfs expands to
fill the whole partition.

The script unmounts `/data` before writing the raw `userdata` block device.
Put `hl105-flash.zip` on an external SD card or flash it with `adb sideload`,
not on internal storage (which lives on `userdata` itself).

| Partition | Image |
| --- | --- |
| `boot` | `out/boot-hl105.img` (HL105 boot image, not TWRP) |
| `userdata` | `homelearn-hl105-root.img` (small ext4 rootfs; expands to fill `userdata` after flashing) |

Flash `hl105-flash.zip` from TWRP (Install from external SD, or `adb sideload`),
keep the previous images as a rollback and verify hashes, then reboot.
Flashing replaces the whole `userdata` filesystem; back up anything on it first.
The initramfs writes its log to the `kpanic` partition.
