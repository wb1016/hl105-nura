/*
 * hl105-btup.c — tiny freestanding ARM helper for the HL105 initramfs.
 *
 * Opens an AF_BLUETOOTH/HCI raw socket and issues HCIDEVUP(0) so the kernel
 * runs hci_uart/hci_bcm setup and loads the BCM4335C0 HCD patchram while the
 * initramfs (with /lib/firmware) is still the root, then queries
 * HCIGETDEVINFO and prints the BD address + flags.
 *
 * HCIDEVUP returns -EALREADY (-114) when the HCI core auto-powered hci0 at
 * registration; the ioctl still clears HCI_AUTO_OFF first, so hci0 stays up.
 * Treat -EALREADY as success.
 *
 * No libc: raw ARM EABI syscalls only, so the binary is a few hundred bytes
 * and can be packed into the initramfs. Run as root (CAP_NET_ADMIN).
 *
 * Optional: without it bluetoothd re-opens hci0 later and requests the HCD
 * from the rootfs firmware path instead. See build-hl105-btup.sh.
 */
typedef unsigned long u32;

static inline long sys6(long n, long a, long b, long c, long d, long e, long f)
{
	register long r7 __asm__("r7") = n;
	register long r0 __asm__("r0") = a;
	register long r1 __asm__("r1") = b;
	register long r2 __asm__("r2") = c;
	register long r3 __asm__("r3") = d;
	register long r4 __asm__("r4") = e;
	register long r5 __asm__("r5") = f;
	__asm__ volatile("svc #0"
			 : "+r"(r0)
			 : "r"(r1), "r"(r2), "r"(r3), "r"(r4), "r"(r5), "r"(r7)
			 : "memory");
	return r0;
}

static long slen(const char *s)
{
	long n = 0;

	while (s[n])
		n++;
	return n;
}

static void puts(const char *s)
{
	sys6(4, 1, (long)s, slen(s), 0, 0, 0);
}

static void puthex(u32 v)
{
	char buf[11] = "0x00000000\n";
	int i;

	for (i = 9; i >= 2; i--) {
		u32 d = v & 0xf;

		buf[i] = d < 10 ? '0' + d : 'a' + d - 10;
		v >>= 4;
	}
	sys6(4, 1, (long)buf, 11, 0, 0, 0);
}

static void puthex2(unsigned char v)
{
	char buf[2];
	unsigned char hi = v >> 4, lo = v & 0xf;

	buf[0] = hi < 10 ? '0' + hi : 'a' + hi - 10;
	buf[1] = lo < 10 ? '0' + lo : 'a' + lo - 10;
	sys6(4, 1, (long)buf, 2, 0, 0, 0);
}

static void putcolon(void)
{
	puts(":");
}

/* struct hci_dev_info (include/net/bluetooth/hci_sock.h), >= 92 bytes */
static unsigned char devinfo[128] __attribute__((aligned(4)));

void _start(void)
{
	/* AF_BLUETOOTH=31, SOCK_RAW=3, BTPROTO_HCI=1 */
	long fd = sys6(281, 31, 3, 1, 0, 0, 0);

	if (fd < 0) {
		puts("hl105-btup: socket failed, ret=");
		puthex((u32)fd);
		sys6(1, 1, 0, 0, 0, 0, 0);
	}

	/* HCIDEVUP = _IOW('H', 201, int) = 0x400448c9, dev_id hci0 = 0 */
	long r = sys6(54, fd, 0x400448c9UL, 0, 0, 0, 0);
	if (r == 0) {
		puts("hl105-btup: HCIDEVUP hci0 ok\n");
	} else if (r == -114) {
		puts("hl105-btup: HCIDEVUP hci0 already up (EALREADY)\n");
		r = 0;
	} else {
		puts("hl105-btup: HCIDEVUP failed, ret=");
		puthex((u32)r);
	}

	/* HCIGETDEVINFO = _IOR('H', 211, int) = 0x800448d3 */
	devinfo[0] = 0;
	devinfo[1] = 0;
	r = sys6(54, fd, 0x800448d3UL, (long)devinfo, 0, 0, 0);
	if (r == 0) {
		/* bdaddr at offset 10..15, stored LSB-first like the kernel */
		puts("hl105-btup: hci0 bdaddr=");
		puthex2(devinfo[15]); putcolon();
		puthex2(devinfo[14]); putcolon();
		puthex2(devinfo[13]); putcolon();
		puthex2(devinfo[12]); putcolon();
		puthex2(devinfo[11]); putcolon();
		puthex2(devinfo[10]);
		puts(" flags=");
		puthex(*(u32 *)(devinfo + 16));
	} else {
		puts("hl105-btup: HCIGETDEVINFO failed, ret=");
		puthex((u32)r);
	}

	sys6(6, fd, 0, 0, 0, 0, 0);
	sys6(1, r == 0 ? 0 : 1, 0, 0, 0, 0, 0);
	__builtin_unreachable();
}
