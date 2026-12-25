#!/bin/busybox ash
# /init for the HL105 post-pmbootstrap initramfs.
#
# The Nura rootfs image is flashed directly into the `userdata` partition, and
# the HL105 boot image into `boot`. So this initramfs only has to mount
# `userdata` and switch_root into it. The useful parts of the Nura initramfs
# (configfs USB gadget with NCM networking, unudhcpd, firmware path) are kept.
#
# Injected into the exported initramfs by hl105-image.py export.

export PATH=/usr/bin:/bin:/usr/sbin:/sbin
export log_info=y

/bin/busybox --install -s 2>/dev/null
/bin/busybox-extras --install -s 2>/dev/null

KLOG=/tmp/hl105-initramfs.log
ROOTFS=/sysroot

log() {
	echo "$@" | tee -a "$KLOG" 2>/dev/null || echo "$@"
}

fail() {
	log "HL105 initramfs: $1"
	write_kpanic
	echo "HL105 initramfs: staying up for inspection" > /dev/kmsg 2>/dev/null
	exec /bin/sh
}

write_kpanic() {
	# Persistent mainline log target: the 4 MiB `kpanic` partition, found by
	# its fixed-partitions label. Never use a hard-coded LBA.
	KP=""
	for p in /sys/block/mmcblk*/mmcblk*p*; do
		[ -e "$p/uevent" ] || continue
		if grep -q '^PARTNAME=kpanic$' "$p/uevent" 2>/dev/null; then
			KP=/dev/$(basename "$p")
		fi
	done
	if [ -n "$KP" ] && [ -b "$KP" ]; then
		dd if="$KLOG" of="$KP" bs=4096 count=1024 conv=fsync 2>/dev/null
		sync
		log "kpanic log written to $KP"
	fi
}

# ---------------------------------------------------------------- base mounts
# /init_functions.sh is part of the Nura initramfs (00-initramfs-base.files).
# Mount /proc, /sys and /dev first: charger-mode detection only needs those,
# and must run before Nura USB/firmware setup and before userdata is mounted.
if [ -f /init_functions.sh ]; then
	. /init_functions.sh
	mount_proc_sys_dev
else
	log "WARNING: /init_functions.sh missing; using minimal mounts"
	mount -t proc proc /proc
	mount -t sysfs sysfs /sys
	mount -t devtmpfs devtmpfs /dev
	mount -t configfs configfs /sys/kernel/config
fi

{
	echo "=== HL105 initramfs ==="
	echo "uname: $(uname -a)"
	echo "cmdline: $(cat /proc/cmdline)"
	echo "date: $(date)"
	echo "--- /proc/partitions"
	cat /proc/partitions
	echo "--- UDC"
	ls /sys/class/udc 2>/dev/null
	echo "--- firmware path"
	cat /sys/module/firmware_class/parameters/path 2>/dev/null
} > "$KLOG" 2>&1

# --------------------------------------------- charger mode (animation)
# Cold power-on with the charger attached (or any boot at <= 5 % battery)
# stays out of Nura: /bin/hl105-charger reads RC5T619 CHGSTATE/SOC and the
# RK3288 CRU GLB_RST_ST register, then draws the charging animation on
# /dev/fb0 while polling the PMIC.  A 2 s POWER hold returns here and
# continues the normal boot below; unplugging the charger cuts PMIC power.
if [ -x /bin/hl105-charger ]; then
	CHG_INFO=$(/bin/hl105-charger detect 2>>"$KLOG")
	CHG_RC=$?
	log "charger detect rc=$CHG_RC: $CHG_INFO"
	case " $CHG_INFO " in
	*" mode=charger "*)
		CHG_MODE=charger
		;;
	*)
		CHG_MODE=normal
		;;
	esac
else
	CHG_MODE=normal
	log "charger helper missing; using normal boot"
fi

if [ "$CHG_MODE" = charger ]; then
	# Stop fbcon from drawing logs/cursor over the animation.  If we later
	# leave charger mode to boot Nura, rebind fbcon so tty0 logs stay visible.
	VTCON=""
	for v in /sys/class/vtconsole/vtcon*; do
		[ -f "$v/name" ] || continue
		if grep -q "frame buffer" "$v/name" 2>/dev/null; then
			VTCON="$v"
			if [ "$(cat "$v/bind" 2>/dev/null)" = "1" ]; then
				echo 0 > "$v/bind" 2>/dev/null || true
			fi
		fi
	done
	log "charger mode: fbcon vtcon=${VTCON:-none}"
	write_kpanic
	/bin/hl105-charger run >> "$KLOG" 2>&1
	CHG_RC=$?
	log "charger run exited rc=$CHG_RC; continuing normal boot"
	if [ -n "$VTCON" ] && [ -e "$VTCON/bind" ]; then
		if [ "$(cat "$VTCON/bind" 2>/dev/null)" != "1" ]; then
			echo 1 > "$VTCON/bind" 2>/dev/null || true
		fi
	fi
	write_kpanic
fi

if [ -f /init_functions.sh ]; then
	setup_firmware_path
	setup_usb_network
	start_unudhcpd
fi

# --------------------------------------------- optional Bluetooth bring-up
# hci_bcm is built in; hci_register_dev auto-powers hci0 with HCI_AUTO_OFF
# (2 s). While the initramfs is the root, the kernel can load the HCD patchram
# from /lib/firmware. The hl105-btup helper keeps hci0 up (HCIDEVUP clears
# HCI_AUTO_OFF); without it bluetoothd will re-open hci0 later and request
# the HCD from the rootfs firmware path instead.
if [ -x /bin/hl105-btup ] && [ -e /sys/class/bluetooth/hci0 ]; then
	/bin/hl105-btup >> "$KLOG" 2>&1
	log "hl105-btup rc=$?"
fi

# --------------------------------------------- find userdata by PARTNAME
USR=""
for p in /sys/block/mmcblk*/mmcblk*p*; do
	[ -e "$p/uevent" ] || continue
	if grep -q '^PARTNAME=userdata$' "$p/uevent" 2>/dev/null; then
		USR=/dev/$(basename "$p")
	fi
done
log "userdata=$USR"
[ -n "$USR" ] && [ -b "$USR" ] || fail "userdata partition not found"

mkdir -p "$ROOTFS"
if ! mount -t ext4 -o rw,noatime "$USR" "$ROOTFS"; then
	fail "cannot mount $USR (was the rootfs image flashed?)"
fi
if [ ! -x "$ROOTFS/sbin/init" ] || \
   ! grep -Eq '^ID="?nura"?$' "$ROOTFS/etc/os-release" 2>/dev/null; then
	fail "$USR is not a Nura rootfs"
fi

# `pmbootstrap install --split` writes a /boot entry into the rootfs fstab for
# the separate ext2 boot partition it creates (UUID of homelearn-hl105-boot.img).
# The HL105 has no /boot partition: kernel, initramfs and DTB live in the stock
# Android `boot` partition. With that entry left in place, systemd waits for the
# missing UUID, fails /boot and local-fs.target, and drops to emergency mode.
# The root entry stays (its UUID is the flashed rootfs image).
if [ -f "$ROOTFS/etc/fstab" ] && \
   grep -Eq '^[[:space:]]*[^#[:space:]]+[[:space:]]+/boot([[:space:]]|$)' \
	"$ROOTFS/etc/fstab"; then
	log "removing stale /boot entry from $ROOTFS/etc/fstab"
	grep -vE '^[[:space:]]*[^#[:space:]]+[[:space:]]+/boot([[:space:]]|$)' \
		"$ROOTFS/etc/fstab" > "$ROOTFS/etc/fstab.hl105" 2>/dev/null || true
	cat "$ROOTFS/etc/fstab.hl105" > "$ROOTFS/etc/fstab"
	rm -f "$ROOTFS/etc/fstab.hl105"
fi

{
	echo "--- rootfs handoff"
	echo "root=$USR"
	ls -ld "$ROOTFS" "$ROOTFS/sbin/init"
	head -6 "$ROOTFS/etc/os-release"
	df -h "$ROOTFS"
	dmesg | tail -80
} >> "$KLOG" 2>&1
write_kpanic

# switch_root must run as PID 1 (exec). Move the live virtual filesystems
# first: the new init needs /dev/console before udev/devfs starts, and
# the initramfs devtmpfs (with the USB gadget nodes) must not be detached.
for m in dev proc sys; do
	mkdir -p "$ROOTFS/$m"
	mount -o move "/$m" "$ROOTFS/$m" 2>/dev/null || true
done
sync
log "switch_root -> $ROOTFS /sbin/init"
exec switch_root "$ROOTFS" /sbin/init

# Unreachable unless switch_root fails.
fail "switch_root failed"
