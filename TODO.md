# Current state

## TWRP 3.0.2-0 / e2fsprogs 1.42.9 compatibility workaround

- TWRP is still based on the Android 6.0.1 / `twrp-6.0` tree (`twrp-src/`).
- Its `external/e2fsprogs` is 1.42.9 (28-Dec-2013).
- Modern host `mkfs.ext4` enables ext4 features that TWRP 1.42.9 does not
  support. `README.md` therefore currently tells users to prepare the exported
  rootfs image before flashing.

  ```sh
  sudo tune2fs -O ^metadata_csum,^metadata_csum_seed,^orphan_file \
      /tmp/postmarketOS-export/homelearn-hl105-root.img
  sudo resize2fs -s /tmp/postmarketOS-export/homelearn-hl105-root.img
  ```

### What that workaround does
- removes `metadata_csum` (metadata checksums), `metadata_csum_seed`
  (incompat feature `0x2000`), and `orphan_file` (compat feature `0x1000`).
- converts the filesystem to older `gdt_csum`/`uninit_bg` metadata checksum
  style;
- `resize2fs -s` disables the `64bit` feature, converting to 32-bit block
  addressing (26.25 GiB userdata is far below the 32-bit limit).
- It keeps files, UUID, label, and filesystem size unchanged.
### Why it is required
- TWRP's e2fsprogs 1.42.9 feature masks do not include `metadata_csum`,
  `metadata_csum_seed`, or `orphan_file`. its `e2fsck`/`resize2fs`
  would reject a modern ext4 image.
- The old `resize2fs` is also the only reason the rootfs is prepared in this way.
  `hl105-recovery-zip.py` itself needs the image to have only features understood by TWRP.
### Risk/tradeoff of the workaround
- Not a data-loss/security conversion when done offline on an unmounted
  image, but disabling metadata checksums reduces silent metadata-corruption
  detection. Ext4 still has journaling and group descriptor checksums; file
  data blocks are not checksummed by ext4 anyway.
- It is a compatibility workaround, not the preferred long-term state.

## Relevant kernel / e2fsprogs facts

- TWRP's prebuilt kernel is the vendor Linux 3.10.0 kernel
  (`twrp-hl105/kernel`, zImage without embedded IKCONFIG visible).
- Older TWRP kernel cannot mount newest ext4 features such as
  `metadata_csum_seed` (added ~Linux 4.13) or `orphan_file` (~Linux 5.15),
  even if TWRP has modern e2fsprogs. Modern userland e2fsck/resize2fs can still
  operate offline on the raw block device; TWRP's own `/data` auto-mount of
  such a new image may fail until reboot into the mainline kernel.
- LineageOS `android_external_e2fsprogs` modern branches use Soong/`Android.bp`
  and newer bionic/NDK APIs. TWRP 3.0.2 uses the old Android 6 Make build and
  clang 3.6, so a modern e2fsprogs drop-in is not trivial.
  - would need a compatible branch/build port, or static ARM cross-built
    binaries.
  - TWRP `bootable/recovery/prebuilt/Android.mk` relinks `e2fsck`,
    `resize2fs`, `tune2fs`, `mke2fs` and libs, so binaries and libraries must
    be updated together.
  - an e2fsprogs version supporting `orphan_file` needs 1.47+.
- Mainline Nura kernel currently has F2FS disabled:
  - `linux-homelearn-hl105/config-homelearn-hl105.armv7`:
    `# CONFIG_F2FS_FS is not set`;
- TWRP F2FS userland:
  - ramdisk `/sbin/mkfs.f2fs` exists (static ARM, F2FS-tools 1.4.0,
    "modified by Motorola to reserve space");
  - ramdisk `/sbin/fsck.f2fs` exists (dynamic ARM);
  - no `resize.f2fs` seen in the TWRP ramdisk;
  - `twrp-hl105/BoardConfig.mk` has `TARGET_USERIMAGES_USE_F2FS := true`;
  - TWRP recovery code/UI already has f2fs format/repair paths.
- Modern pmbootstrap F2FS image creation uses
  `mkfs.f2fs -O extra_attr,inode_checksum,sb_checksum`; old TWRP
  F2FS-tools 1.4.0 likely cannot fsck/resize modern feature sets, and there is
  no `resize.f2fs` in TWRP 3.0.2-0. Current Nura initramfs and ZIP builder are
  hardcoded to ext4 (`mount -t ext4`, `/sbin/e2fsck`, `/sbin/resize2fs`).

# TODO plans

## Update TWRP base (latest stable manifest + kernel)

- Decide/update to a newer stable TWRP manifest and a kernel suitable for
  HL105/RK3288W (keep stock loader/boot compatibility, Android boot image
  packing, and existing device tree/partitions/RSCE second stage).
- Re-verify TWRP boot, root adb, external SD / sideload, partition by-name
  symlinks, backup/restore, and existing HL105 device tree/Kconfig.
- Re-check kernel config for:
  - ext4 feature support (`metadata_csum`, `metadata_csum_seed`,
    `orphan_file` if desired);
  - F2FS (`CONFIG_F2FS_FS`, XATTR, POSIX ACL, SECURITY as needed).

##  Update e2fsprogs in TWRP

- Replace Android 6 `external/e2fsprogs` 1.42.9 with a modern LineageOS
  `android_external_e2fsprogs` (or a carefully tested static ARM build)
  supporting modern ext4 features.
- Rebuild/relink `e2fsck`, `resize2fs`, `tune2fs`, `mke2fs` and required libs
  into TWRP ramdisk; verify SELinux labels and paths (`/sbin/...`).
- After modern e2fsprogs + capable kernel are in TWRP:
  - remove the README `tune2fs -O ^metadata_csum,^metadata_csum_seed,^orphan_file`
    and `resize2fs -s` workaround;
  - allow small rootfs images with modern ext4 features to flash and resize;
  - keep a note/fallback for users of the old TWRP 3.0.2-0 flow if still
    supported.

## Add F2FS support to hl105-nura

- Enable mainline F2FS in `linux-homelearn-hl105` config as needed
  (`CONFIG_F2FS_FS=y`, etc.), rebuild/verify kernel package.
- Update TWRP F2FS tools if needed:
  - modern `mkfs.f2fs`/`fsck.f2fs`/`resize.f2fs` (newer LineageOS
    external/f2fs-tools or compatible static ARM build);
  - ensure tools understand the feature set used by pmbootstrap-created F2FS.
- Update `hl105-init.sh`:
  - detect ext4 vs f2fs on `userdata` (e.g. `blkid` or explicit config) and
    mount with the correct filesystem type;
  - keep rootfs `/sbin/init`/`os-release` validation and `switch_root` flow.
- Update `hl105-recovery-zip.py`:
  - add optional filesystem selection/detection (`ext4` default, `f2fs`
    optional), with matching offline check/resize:
    - ext4: `e2fsck -f -y`, `resize2fs`;
    - f2fs: `fsck.f2fs`, `resize.f2fs` (or equivalent modern tool);
  - preserve pre-resize read-back sha1 verification;
  - keep unmount `/data` requirement and external SD/sideload caveat.
- Update README with optional F2FS build/flash instructions, including
  filesystem feature compatibility with TWRP tools and mainline kernel.
- Test end-to-end later on the unit with a gated flash:
  ext4 image with modern features (verifies e2fsprogs update) and
  optional F2FS image (boot, TWRP flash/resize, read-only checks, rollback).

## Open questions / verification before the future work

- Confirm TWRP vendor kernel's actual F2FS support via `/proc/filesystems` on the device;
  confirm ext4 features supported by vendor 3.10 kernel.
- Choose target TWRP/LineageOS manifest version and kernel source/config
  that still works with HL105's stock loader and boot image constraints.
- Decide whether to integrate modern e2fsprogs/f2fs-tools into the
  Android build tree or ship tested static ARM binaries in the ramdisk.
- Decide whether to keep current compatibility workaround documented for
  old TWRP 3.0.2-0 users after the new TWRP flow exists.
