/*
 * hl105-charger.c — freestanding static ARM helper for HL105 charger mode.
 *
 * Runs from the postmarketOS initramfs before the Nura rootfs on
 * `userdata` is mounted:
 *
 *   hl105-charger detect   print the PMIC/boot-reset state and mode=...
 *                          (never fails; mode=charger or mode=normal)
 *   hl105-charger run      enter the stock-style charging animation on
 *                          /dev/fb0, poll the RC5T619 PMIC and the power
 *                          key, and either return 0 (boot normal OS on a
 *                          2 s POWER hold) or cut power through the PMIC
 *                          (AC unplugged for 10 s).
 *
 * The RC5T619 is accessed through /dev/i2c-0 using I2C_RDWR (no kernel
 * power-supply/IRQ plumbing needed):
 *   CHGSTATE 0xbd   bit6 AC/ADP input, bit7 USB input, low 5 bits charge state
 *   SOC      0xe1   battery capacity 0..100
 *   PWRMON   0x14   bit0 power key pressed
 *
 * Cold-boot detection reads the RK3288 CRU GLB_RST_ST register at
 * 0xff7601f8: 0 is power-on reset; a warm Linux reboot (CRU GLB_SRST_FST)
 * or watchdog reset sets a status bit.  This mirrors the stock vendor
 * charger condition (cold boot with charger online => charger mode) and
 * adds the low-battery override.
 *
 * The animation uses the stock charger sprites embedded at link time from
 * the generated asset blob (see hl105-charger-assets.py): cycling battery
 * fill frames 0..5 with the stock capacity glyphs below, plus the stock
 * lightning bolt cut-out as a pulsing green overlay.  No libc: raw ARM EABI
 * syscalls, so the binary is small enough for the nearly full 32 MiB boot
 * partition.
 */
typedef unsigned char u8;
typedef unsigned short u16;
typedef unsigned int u32;
typedef signed int s32;
typedef unsigned long ulong;
typedef long long s64;

#define NULL ((void *)0)

#define O_RDONLY 0
#define O_WRONLY 1
#define O_RDWR   2
#define PROT_READ  1
#define PROT_WRITE 2
#define MAP_SHARED 1

#define SYS_exit         1
#define SYS_read         3
#define SYS_write        4
#define SYS_open         5
#define SYS_close        6
#define SYS_sync         36
#define SYS_ioctl        54
#define SYS_reboot       88
#define SYS_munmap       91
#define SYS_nanosleep    162
#define SYS_mmap2        192
#define SYS_clock_gettime 263

#define FBIOGET_VSCREENINFO 0x4600
#define FBIOGET_FSCREENINFO 0x4602
#define I2C_RDWR            0x0707
#define I2C_M_RD            1

#define PMIC_ADDR        0x32
#define PMIC_REG_CHGSTATE 0xbd
#define PMIC_REG_SOC      0xe1
#define PMIC_REG_PWRMON   0x14
#define PMIC_REG_SLPCNT   0x0e
#define PMIC_REG_REPCNT   0x0f

#define CRU_PHYS_BASE    0xff760000UL
#define CRU_GLB_RST_ST   0x1f8

#define LOW_BATTERY_PCT         5
#define POWER_ON_KEY_MS         2000
#define UNPLUGGED_SHUTDOWN_MS   10000
#define POLL_MS                 50
#define FRAME_MS                750
#define PULSE_MS                100

#define BATT_SRC_W 120
#define BATT_SRC_H 186
#define BATT_SCALE 3
#define BATT_DW (BATT_SRC_W * BATT_SCALE)
#define BATT_DH (BATT_SRC_H * BATT_SCALE)
#define BATT_STACK_GAP 92

#define DIGIT_SRC_W 30
#define DIGIT_SRC_H 44
#define DIGIT_SCALE 4
#define DIGIT_DW (DIGIT_SRC_W * DIGIT_SCALE)
#define DIGIT_DH (DIGIT_SRC_H * DIGIT_SCALE)
#define DIGIT_COUNT 11
#define DIGIT_BYTES (DIGIT_SRC_W * DIGIT_SRC_H / 2)

#define BATT_BYTES (BATT_SRC_W * BATT_SRC_H / 2)

struct timespec {
	long tv_sec;
	long tv_nsec;
};

struct i2c_msg {
	u16 addr;
	u16 flags;
	u16 len;
	u8 *buf;
};

struct i2c_rdwr_ioctl_data {
	struct i2c_msg *msgs;
	u32 nmsgs;
};

struct fb_bitfield {
	u32 offset;
	u32 length;
	u32 msb_right;
};

struct fb_var_screeninfo {
	u32 xres, yres, xres_virtual, yres_virtual, xoffset, yoffset;
	u32 bits_per_pixel, grayscale;
	struct fb_bitfield red, green, blue, transp;
	u32 nonstd, activate, height, width, accel_flags;
	u32 pixclock, left_margin, right_margin, upper_margin, lower_margin;
	u32 hsync_len, vsync_len, sync, vmode, rotate, colorspace;
	u32 reserved[4];
};

struct fb_fix_screeninfo {
	char id[16];
	ulong smem_start;
	u32 smem_len, type, type_aux, visual;
	u16 xpanstep, ypanstep, ywrapstep;
	u32 line_length;
	ulong mmio_start;
	u32 mmio_len, accel;
	u16 capabilities;
	u16 reserved[2];
};

_Static_assert(sizeof(struct i2c_msg) == 12, "i2c_msg ABI");
_Static_assert(sizeof(struct i2c_rdwr_ioctl_data) == 8, "i2c_rdwr ABI");
_Static_assert(sizeof(struct fb_var_screeninfo) == 160, "fb_var ABI");
_Static_assert(sizeof(struct fb_fix_screeninfo) == 68, "fb_fix ABI");

/* Embedded asset blob from hl105-charger-assets.py (via build .S). */
extern const u8 hl105_assets_start[];
extern const u8 hl105_assets_end[];

/* ------------------------------------------------------------------ */
/* Syscall helpers                                                    */
/* ------------------------------------------------------------------ */
static inline long sys6(long n, long a, long b, long c, long d, long e,
			long f)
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

static long sys_open(const char *path, long flags)
{
	return sys6(SYS_open, (long)path, flags, 0, 0, 0, 0);
}

static long sys_close(long fd)
{
	return sys6(SYS_close, fd, 0, 0, 0, 0, 0);
}

static long sys_read(long fd, void *buf, ulong len)
{
	return sys6(SYS_read, fd, (long)buf, (long)len, 0, 0, 0);
}

static long sys_write(long fd, const void *buf, ulong len)
{
	return sys6(SYS_write, fd, (long)buf, (long)len, 0, 0, 0);
}

static long sys_ioctl(long fd, ulong req, void *arg)
{
	return sys6(SYS_ioctl, fd, (long)req, (long)arg, 0, 0, 0);
}

static void *sys_mmap2(ulong addr, ulong len, long prot, long flags,
		       long fd, ulong pgoff)
{
	return (void *)sys6(SYS_mmap2, (long)addr, (long)len, prot, flags, fd,
			    (long)pgoff);
}

static void sys_exit(int code)
{
	sys6(SYS_exit, code, 0, 0, 0, 0, 0);
	for (;;)
		;
}

static void sleep_ms(long ms)
{
	struct timespec req;

	req.tv_sec = ms / 1000;
	req.tv_nsec = (ms % 1000) * 1000000L;
	sys6(SYS_nanosleep, (long)&req, 0, 0, 0, 0, 0);
}

static s64 now_ms(void)
{
	struct timespec ts;

	ts.tv_sec = 0;
	ts.tv_nsec = 0;
	sys6(SYS_clock_gettime, 1 /* CLOCK_MONOTONIC */, (long)&ts,
	     0, 0, 0, 0);
	return (s64)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

/* Compiler may turn loops into these; provide freestanding versions. */
void *memset(void *dst, int c, ulong n)
{
	u8 *p = dst;

	while (n--)
		*p++ = (u8)c;
	return dst;
}

void *memcpy(void *dst, const void *src, ulong n)
{
	u8 *d = dst;
	const u8 *s = src;

	while (n--)
		*d++ = *s++;
	return dst;
}

static ulong slen(const char *s)
{
	ulong n = 0;

	while (s[n])
		n++;
	return n;
}

static int streq(const char *a, const char *b)
{
	while (*a && *a == *b) {
		a++;
		b++;
	}
	return *a == *b;
}

static long write_all(long fd, const void *buf, ulong len)
{
	const u8 *p = buf;
	ulong done = 0;

	while (done < len) {
		long r = sys_write(fd, p + done, len - done);

		if (r == -4) /* EINTR */
			continue;
		if (r <= 0)
			return r;
		done += (ulong)r;
	}
	return 0;
}

/* Tiny string builder for log / detect lines. */
struct sbuf {
	char b[256];
	int n;
};

static void sb_init(struct sbuf *s)
{
	s->n = 0;
}

static void sb_ch(struct sbuf *s, char c)
{
	if (s->n < (int)sizeof(s->b))
		s->b[s->n++] = c;
}

static void sb_str(struct sbuf *s, const char *str)
{
	while (*str)
		sb_ch(s, *str++);
}

static void sb_uint(struct sbuf *s, u32 v)
{
	char tmp[12];
	int i = 0;

	if (!v) {
		sb_ch(s, '0');
		return;
	}
	while (v) {
		tmp[i++] = '0' + (v % 10);
		v /= 10;
	}
	while (i)
		sb_ch(s, tmp[--i]);
}

static void sb_int(struct sbuf *s, s32 v)
{
	u32 uv;

	if (v < 0) {
		sb_ch(s, '-');
		uv = (u32)(-(s64)v);
	} else {
		uv = (u32)v;
	}
	sb_uint(s, uv);
}

static const char hexchars[] = "0123456789abcdef";

static void sb_hex(struct sbuf *s, u32 v, int digits)
{
	int i;

	for (i = digits - 1; i >= 0; i--)
		sb_ch(s, hexchars[(v >> (i * 4)) & 0xf]);
}

static void sb_flush(struct sbuf *s, long fd)
{
	if (s->n > 0)
		write_all(fd, s->b, (ulong)s->n);
}

static void log_begin(struct sbuf *s, const char *msg)
{
	sb_init(s);
	sb_str(s, "hl105-charger: ");
	sb_str(s, msg);
}

static void log_end(struct sbuf *s)
{
	sb_ch(s, '\n');
	sb_flush(s, 2);
}

static void log_msg(const char *msg)
{
	struct sbuf s;

	log_begin(&s, msg);
	log_end(&s);
}

static int parse_uint(const char *p)
{
	int v = 0;
	int any = 0;

	while (*p >= '0' && *p <= '9') {
		v = v * 10 + (*p - '0');
		p++;
		any = 1;
	}
	return any ? v : -1;
}

/* ------------------------------------------------------------------ */
/* PMIC (RC5T619 on /dev/i2c-0)                                       */
/* ------------------------------------------------------------------ */
static int i2c_fd = -1;

static int i2c_open(void)
{
	if (i2c_fd >= 0)
		return 0;
	long fd = sys_open("/dev/i2c-0", O_RDWR | 0x80000 /* O_CLOEXEC */);

	if (fd < 0)
		fd = sys_open("/dev/i2c-0", O_RDWR);
	if (fd < 0)
		return -1;
	i2c_fd = (int)fd;
	return 0;
}

static int pmic_read_reg(u8 reg, u8 *val)
{
	u8 r = reg;
	u8 v = 0;
	struct i2c_msg msgs[2];
	struct i2c_rdwr_ioctl_data d;

	msgs[0].addr = PMIC_ADDR;
	msgs[0].flags = 0;
	msgs[0].len = 1;
	msgs[0].buf = &r;
	msgs[1].addr = PMIC_ADDR;
	msgs[1].flags = I2C_M_RD;
	msgs[1].len = 1;
	msgs[1].buf = &v;
	d.msgs = msgs;
	d.nmsgs = 2;
	long ret = sys_ioctl(i2c_fd, I2C_RDWR, &d);

	if (ret < 0)
		return (int)ret;
	*val = v;
	return 0;
}

static int pmic_write_reg(u8 reg, u8 val)
{
	u8 buf[2];
	struct i2c_msg msg;
	struct i2c_rdwr_ioctl_data d;

	buf[0] = reg;
	buf[1] = val;
	msg.addr = PMIC_ADDR;
	msg.flags = 0;
	msg.len = 2;
	msg.buf = buf;
	d.msgs = &msg;
	d.nmsgs = 1;
	long ret = sys_ioctl(i2c_fd, I2C_RDWR, &d);

	return ret < 0 ? (int)ret : 0;
}

static int pmic_poll(u8 *chg, u8 *soc, u8 *pwr)
{
	if (pmic_read_reg(PMIC_REG_CHGSTATE, chg))
		return -1;
	if (pmic_read_reg(PMIC_REG_SOC, soc))
		return -1;
	if (pmic_read_reg(PMIC_REG_PWRMON, pwr))
		return -1;
	return 0;
}

static int pmic_direct_poweroff(void)
{
	u8 v;
	int ret = 0;

	if (pmic_read_reg(PMIC_REG_REPCNT, &v) == 0)
		ret |= pmic_write_reg(PMIC_REG_REPCNT, v & ~1u);
	if (pmic_read_reg(PMIC_REG_SLPCNT, &v) == 0)
		ret |= pmic_write_reg(PMIC_REG_SLPCNT, v | 1u);
	return ret;
}

/* ------------------------------------------------------------------ */
/* MMIO reads via /dev/mem (CONFIG_STRICT_DEVMEM is not set)           */
/* ------------------------------------------------------------------ */
static int read_phys32(ulong phys, u32 *out)
{
	long fd = sys_open("/dev/mem", O_RDWR);

	if (fd < 0)
		fd = sys_open("/dev/mem", O_RDONLY);
	if (fd < 0)
		return -1;
	void *p = sys_mmap2(0, 4096, PROT_READ, MAP_SHARED, (int)fd,
			    phys >> 12);
	sys_close(fd);
	if ((ulong)p >= (ulong)-4095)
		return -2;
	*out = *(volatile u32 *)((u8 *)p + (phys & 0xfff));
	sys6(SYS_munmap, (long)p, 4096, 0, 0, 0, 0);
	return 0;
}

static int read_reset_status(u32 *out)
{
	return read_phys32(CRU_PHYS_BASE + CRU_GLB_RST_ST, out);
}

/* ------------------------------------------------------------------ */
/* Framebuffer rendering                                              */
/* ------------------------------------------------------------------ */
static int fb_fd = -1;
static u32 *fb_mem;
static u32 fb_stride; /* pixels per line */
static int fb_w, fb_h;
static u32 fb_red_off, fb_red_len;
static u32 fb_green_off, fb_green_len;
static u32 fb_blue_off, fb_blue_len;

static const u8 *as_battery[6];
static const u8 *as_fail;
static const u8 *as_bolt;
static const u8 *as_digits;

static u32 gray_pal[16];
static u32 bolt_pal[16];
static u32 rowbuf[1024];

static int batt_x, batt_y, digit_y, digit_box_x, digit_box_w;

static u32 read_le32(const u8 *p)
{
	return (u32)p[0] | ((u32)p[1] << 8) | ((u32)p[2] << 16) |
	       ((u32)p[3] << 24);
}

static int assets_parse(void)
{
	const u8 *a = hl105_assets_start;
	ulong len = (ulong)(hl105_assets_end - hl105_assets_start);
	static const char magic[8] = { 'H', 'L', '1', '0', '5', 'C', 'H', 'G' };
	int i;

	if (len < 52)
		return -1;
	for (i = 0; i < 8; i++)
		if (a[i] != (u8)magic[i])
			return -2;
	if (read_le32(a + 8) != 1 || read_le32(a + 12) != 6 ||
	    read_le32(a + 16) != BATT_SRC_W || read_le32(a + 20) != BATT_SRC_H ||
	    read_le32(a + 24) != 120 || read_le32(a + 28) != 186 ||
	    read_le32(a + 32) != 120 || read_le32(a + 36) != 186 ||
	    read_le32(a + 40) != DIGIT_SRC_W ||
	    read_le32(a + 44) != DIGIT_SRC_H ||
	    read_le32(a + 48) != DIGIT_COUNT)
		return -3;
	const u8 *p = a + 52;
	const u8 *end = a + len;

	for (i = 0; i < 6; i++) {
		if ((ulong)(end - p) < BATT_BYTES)
			return -4;
		as_battery[i] = p;
		p += BATT_BYTES;
	}
	if ((ulong)(end - p) < (ulong)(BATT_BYTES * 2 + DIGIT_COUNT * DIGIT_BYTES))
		return -5;
	as_fail = p;
	p += BATT_BYTES;
	as_bolt = p;
	p += BATT_BYTES;
	as_digits = p;
	return 0;
}

static u32 pack_color(u32 r, u32 g, u32 b)
{
	u32 v = 0;
	u32 mask_r = fb_red_len >= 32 ? 0xffffffffu : ((1u << fb_red_len) - 1);
	u32 mask_g = fb_green_len >= 32 ? 0xffffffffu : ((1u << fb_green_len) - 1);
	u32 mask_b = fb_blue_len >= 32 ? 0xffffffffu : ((1u << fb_blue_len) - 1);

	r >>= (8 - fb_red_len);
	g >>= (8 - fb_green_len);
	b >>= (8 - fb_blue_len);
	v |= (r & mask_r) << fb_red_off;
	v |= (g & mask_g) << fb_green_off;
	v |= (b & mask_b) << fb_blue_off;
	return v;
}

static void make_bolt_pal(int pulse)
{
	int i;

	for (i = 0; i < 16; i++) {
		u32 c = (u32)i * (u32)pulse; /* 0..225 */
		u32 r = (96u * c) / 225u;
		u32 g = (255u * c) / 225u;
		u32 b = (168u * c) / 225u;

		bolt_pal[i] = pack_color(r, g, b);
	}
}

static int fb_init(void)
{
	struct fb_var_screeninfo vi;
	struct fb_fix_screeninfo fi;

	memset(&vi, 0, sizeof(vi));
	memset(&fi, 0, sizeof(fi));
	fb_fd = (int)sys_open("/dev/fb0", O_RDWR);
	if (fb_fd < 0)
		return -1;
	if (sys_ioctl(fb_fd, FBIOGET_VSCREENINFO, &vi) < 0)
		return -2;
	if (sys_ioctl(fb_fd, FBIOGET_FSCREENINFO, &fi) < 0)
		return -3;
	if (vi.bits_per_pixel != 32 || (fi.line_length & 3) || !vi.xres || !vi.yres)
		return -4;
	fb_w = (int)vi.xres;
	fb_h = (int)vi.yres;
	fb_stride = fi.line_length >> 2;
	fb_red_off = vi.red.offset;
	fb_red_len = vi.red.length;
	fb_green_off = vi.green.offset;
	fb_green_len = vi.green.length;
	fb_blue_off = vi.blue.offset;
	fb_blue_len = vi.blue.length;
	if (fb_red_len > 8 || fb_green_len > 8 || fb_blue_len > 8 ||
	    !fb_red_len || !fb_green_len || !fb_blue_len)
		return -5;
	ulong maplen = (ulong)fi.line_length * (ulong)vi.yres;
	fb_mem = sys_mmap2(0, maplen, PROT_READ | PROT_WRITE, MAP_SHARED,
			   fb_fd, 0);
	if ((ulong)fb_mem >= (ulong)-4095)
		return -6;

	int i;
	for (i = 0; i < 16; i++) {
		u32 v = (u32)i * 17u;

		gray_pal[i] = pack_color(v, v, v);
	}
	return 0;
}

static void layout_init(void)
{
	int stack_h = BATT_DH + BATT_STACK_GAP + DIGIT_DH;

	batt_x = (fb_w - BATT_DW) / 2;
	batt_y = (fb_h - stack_h) / 2;
	if (batt_y < 16)
		batt_y = 16;
	digit_y = batt_y + BATT_DH + BATT_STACK_GAP;
	digit_box_w = DIGIT_DW * 4;
	if (digit_box_w > fb_w)
		digit_box_w = fb_w;
	digit_box_x = (fb_w - digit_box_w) / 2;
}

static void fill_rect(int x, int y, int w, int h, u32 color)
{
	int yy, xx;

	if (x < 0) {
		w += x;
		x = 0;
	}
	if (y < 0) {
		h += y;
		y = 0;
	}
	if (x + w > fb_w)
		w = fb_w - x;
	if (y + h > fb_h)
		h = fb_h - y;
	if (w <= 0 || h <= 0)
		return;
	for (yy = 0; yy < h; yy++) {
		u32 *p = fb_mem + (ulong)(y + yy) * fb_stride + x;

		for (xx = 0; xx < w; xx++)
			p[xx] = color;
	}
}

static void fb_clear_all(void)
{
	u32 *p = fb_mem;
	ulong n = (ulong)fb_stride * (ulong)fb_h;

	while (n--)
		*p++ = 0;
}

/* Draw a 4-bit grayscale sprite scaled by an integer factor (opaque). */
static void blit_gray4(const u8 *src, int sw, int sh, int scale,
		       int dx, int dy, const u32 *pal)
{
	int sy, sx, j, i;
	int dw = sw * scale;

	for (sy = 0; sy < sh; sy++) {
		const u8 *row = src + (ulong)sy * (sw >> 1);

		for (sx = 0; sx < sw; sx++) {
			u8 b = row[sx >> 1];
			u32 nib = (sx & 1) ? (b & 15u) : (b >> 4);
			u32 c = pal[nib];
			int k = sx * scale;

			for (j = 0; j < scale; j++)
				rowbuf[k + j] = c;
		}
		for (j = 0; j < scale; j++) {
			u32 *dst = fb_mem +
				(ulong)(dy + sy * scale + j) * fb_stride + dx;

			for (i = 0; i < dw; i++)
				dst[i] = rowbuf[i];
		}
	}
}

/* Draw only non-zero pixels (transparent overlay). */
static void blit_overlay4(const u8 *src, int sw, int sh, int scale,
			  int dx, int dy, const u32 *pal)
{
	int sy, sx, j, k;

	for (sy = 0; sy < sh; sy++) {
		const u8 *row = src + (ulong)sy * (sw >> 1);

		for (sx = 0; sx < sw; sx++) {
			u8 b = row[sx >> 1];
			u32 nib = (sx & 1) ? (b & 15u) : (b >> 4);
			u32 c;
			u32 *dst;

			if (!nib)
				continue;
			c = pal[nib];
			dst = fb_mem +
			      (ulong)(dy + sy * scale) * fb_stride + dx +
			      sx * scale;
			for (j = 0; j < scale; j++) {
				for (k = 0; k < scale; k++)
					dst[k] = c;
				dst += fb_stride;
			}
		}
	}
}

static int soc_to_frame(int cap)
{
	if (cap < 20)
		return 0;
	if (cap < 40)
		return 1;
	if (cap < 60)
		return 2;
	if (cap < 80)
		return 3;
	if (cap < 95)
		return 4;
	return 5;
}

static int next_anim_frame(int frame)
{
	/* Frame 4 (80..94 %) is level-only; the stock animation skips it. */
	if (frame >= 3)
		return frame >= 5 ? 0 : 5;
	return frame + 1;
}

static int chg_status_fail(u8 chg)
{
	u32 st = chg & 0x1f;

	return st == 7 || st == 8 || st == 13;
}

static void render_battery(int frame, int fail, int draw_bolt, int pulse)
{
	fill_rect(batt_x, batt_y, BATT_DW, BATT_DH, 0);
	if (fail) {
		blit_gray4(as_fail, BATT_SRC_W, BATT_SRC_H, BATT_SCALE,
			   batt_x, batt_y, gray_pal);
		return;
	}
	if (frame < 0 || frame > 5)
		frame = 0;
	blit_gray4(as_battery[frame], BATT_SRC_W, BATT_SRC_H, BATT_SCALE,
		   batt_x, batt_y, gray_pal);
	if (draw_bolt) {
		make_bolt_pal(pulse);
		blit_overlay4(as_bolt, BATT_SRC_W, BATT_SRC_H, BATT_SCALE,
			      batt_x, batt_y, bolt_pal);
	}
}

static int format_capacity(int cap, char *out)
{
	int n = 0;

	if (cap < 0)
		return 0;
	if (cap > 100)
		cap = 100;
	if (cap >= 100) {
		out[n++] = '1';
		out[n++] = '0';
		out[n++] = '0';
	} else if (cap >= 10) {
		int tens = 0;

		while (cap >= 10) {
			cap -= 10;
			tens++;
		}
		out[n++] = (char)('0' + tens);
		out[n++] = (char)('0' + cap);
	} else {
		out[n++] = (char)('0' + cap);
	}
	out[n++] = '%';
	return n;
}

static void render_capacity(int cap)
{
	char str[8];
	int len, i;
	int x;

	fill_rect(digit_box_x, digit_y, digit_box_w, DIGIT_DH, 0);
	len = format_capacity(cap, str);
	if (!len)
		return;
	x = (fb_w - len * DIGIT_DW) / 2;
	for (i = 0; i < len; i++) {
		int idx = str[i] == '%' ? 10 : str[i] - '0';

		blit_gray4(as_digits + (ulong)idx * DIGIT_BYTES, DIGIT_SRC_W,
			   DIGIT_SRC_H, DIGIT_SCALE, x, digit_y, gray_pal);
		x += DIGIT_DW;
	}
}

/* ------------------------------------------------------------------ */
/* Backlight sysfs (optional; screen toggle)                          */
/* ------------------------------------------------------------------ */
static const char bl_path[] = "/sys/class/backlight/backlight/brightness";
static int bl_saved = -1;

static int bl_read(void)
{
	char buf[16];
	long n;
	int fd = (int)sys_open(bl_path, O_RDONLY);

	if (fd < 0)
		return -1;
	n = sys_read(fd, buf, sizeof(buf) - 1);
	sys_close(fd);
	if (n <= 0)
		return -1;
	buf[n] = 0;
	return parse_uint(buf);
}

static void bl_write(int val)
{
	char buf[16];
	struct sbuf s;
	int fd;

	sb_init(&s);
	sb_int(&s, val);
	sb_ch(&s, '\n');
	fd = (int)sys_open(bl_path, O_WRONLY);
	if (fd < 0)
		return;
	sb_flush(&s, fd);
	sys_close(fd);
}

static void bl_save(void)
{
	int v = bl_read();

	if (v >= 0)
		bl_saved = v;
}

static void bl_restore(void)
{
	if (bl_saved >= 0)
		bl_write(bl_saved > 0 ? bl_saved : 130);
}

/* ------------------------------------------------------------------ */
/* Poweroff                                                           */
/* ------------------------------------------------------------------ */
static void do_poweroff(void)
{
	log_msg("shutting down");
	sys6(SYS_sync, 0, 0, 0, 0, 0, 0);
	/* Cut the PMIC rails directly first (this works even with an older
	 * DTB lacking system-power-controller), then also request the kernel
	 * poweroff so the standard rn5t618 pm_power_off path is exercised. */
	pmic_direct_poweroff();
	sleep_ms(200);
	sys6(SYS_reboot, 0xfee1dead, 672274793, 0x4321fedc, 0, 0, 0);

	log_msg("kernel poweroff returned; retrying direct RC5T619 SWPWROFF");
	for (;;) {
		pmic_direct_poweroff();
		sleep_ms(1000);
	}
}

/* ------------------------------------------------------------------ */
/* detect                                                             */
/* ------------------------------------------------------------------ */
static int cmd_detect(void)
{
	u8 chg = 0, soc = 0, pwr = 0;
	u32 rst = 0;
	int pmic_ok = 0, rst_ok;
	int ac, cap, cold, low, mode;
	struct sbuf s;

	if (i2c_open() == 0 && pmic_poll(&chg, &soc, &pwr) == 0)
		pmic_ok = 1;
	rst_ok = read_reset_status(&rst) == 0 ? 1 : 0;
	ac = pmic_ok && (chg & 0xc0) != 0;
	cap = (pmic_ok && soc <= 100) ? (int)soc : -1;
	cold = (rst_ok && rst == 0) ? 1 : 0;
	low = (cap >= 0 && cap <= LOW_BATTERY_PCT) ? 1 : 0;
	mode = ac && (cold || low);
	if (i2c_fd >= 0)
		sys_close(i2c_fd);

	sb_init(&s);
	sb_str(&s, "ac=");
	sb_int(&s, ac);
	sb_str(&s, " chgstate=0x");
	sb_hex(&s, chg, 2);
	sb_str(&s, " soc=");
	sb_int(&s, cap);
	sb_str(&s, " pwrkey=");
	sb_int(&s, pmic_ok ? (pwr & 1) : -1);
	sb_str(&s, " rst=0x");
	sb_hex(&s, rst, 8);
	sb_str(&s, " rst_ok=");
	sb_int(&s, rst_ok);
	sb_str(&s, " cold=");
	sb_int(&s, cold);
	sb_str(&s, " low=");
	sb_int(&s, low);
	sb_str(&s, " mode=");
	sb_str(&s, mode ? "charger" : "normal");
	sb_ch(&s, '\n');
	sb_flush(&s, 1);
	return 0;
}

/* ------------------------------------------------------------------ */
/* dump (read-only diagnostics)                                       */
/* ------------------------------------------------------------------ */
static int cmd_dump(void)
{
	static const u8 regs[] = {
		0x00, 0x01, 0x06, 0x07, 0x09, 0x0a, 0x0b, 0x0c, 0x0d, 0x0e,
		0x0f, 0x10, 0x12, 0x13, 0x14, 0x15, 0x9d, 0x9e, 0xb3, 0xb4,
		0xbd, 0xc2, 0xc3, 0xc4, 0xc5, 0xda, 0xe0, 0xe1,
	};
	struct sbuf s;
	u32 val;
	int i;

	if (i2c_open() == 0) {
		for (i = 0; i < (int)sizeof(regs); i++) {
			u8 v = 0;

			if (pmic_read_reg(regs[i], &v) == 0) {
				sb_init(&s);
				sb_str(&s, "pmic[0x");
				sb_hex(&s, regs[i], 2);
				sb_str(&s, "]=0x");
				sb_hex(&s, v, 2);
				sb_ch(&s, '\n');
				sb_flush(&s, 1);
			}
		}
	}
	if (read_phys32(0xff730094UL, &val) == 0) {
		sb_init(&s);
		sb_str(&s, "pmu[0xff730094]=0x");
		sb_hex(&s, val, 8);
		sb_ch(&s, '\n');
		sb_flush(&s, 1);
	}
	if (read_phys32(0xff730098UL, &val) == 0) {
		sb_init(&s);
		sb_str(&s, "pmu[0xff730098]=0x");
		sb_hex(&s, val, 8);
		sb_ch(&s, '\n');
		sb_flush(&s, 1);
	}
	if (read_phys32(CRU_PHYS_BASE + 0x1f0, &val) == 0) {
		sb_init(&s);
		sb_str(&s, "cru[0x1f0]=0x");
		sb_hex(&s, val, 8);
		sb_ch(&s, '\n');
		sb_flush(&s, 1);
	}
	if (read_phys32(CRU_PHYS_BASE + CRU_GLB_RST_ST, &val) == 0) {
		sb_init(&s);
		sb_str(&s, "cru[0x1f8]=0x");
		sb_hex(&s, val, 8);
		sb_ch(&s, '\n');
		sb_flush(&s, 1);
	}
	return 0;
}

/* ------------------------------------------------------------------ */
/* run                                                                */
/* ------------------------------------------------------------------ */
static int cmd_run(void)
{
	u8 chg = 0, soc = 0, pwr = 0;
	int ret, i;
	s64 t, next_poll, frame_deadline, next_pulse, unplug_at = -1;
	int ac, cap, fail, frame, animating;
	int pulse = 15, pulse_dir = -1;
	int screen_on = 1;
	int key_down, key_armed, key_long = 0;
	s64 key_down_at = 0;
	int last_cap_drawn = -2;
	int poll_errors = 0;
	struct sbuf s;

	if (i2c_open() != 0) {
		log_msg("cannot open /dev/i2c-0");
		return 3;
	}
	if (assets_parse() != 0) {
		log_msg("embedded charger assets invalid");
		return 5;
	}
	ret = fb_init();
	if (ret != 0) {
		log_begin(&s, "framebuffer init failed rc=");
		sb_int(&s, ret);
		log_end(&s);
		return 2;
	}
	bl_save();
	layout_init();

	for (i = 0; i < 5; i++) {
		if (pmic_poll(&chg, &soc, &pwr) == 0)
			break;
		sleep_ms(100);
	}
	if (i == 5) {
		log_msg("PMIC poll failed at startup");
		return 4;
	}

	ac = (chg & 0xc0) != 0;
	cap = soc <= 100 ? (int)soc : -1;
	fail = chg_status_fail(chg);
	frame = cap >= 0 ? soc_to_frame(cap) : 0;
	animating = ac && !fail;
	key_down = pwr & 1;
	key_armed = !key_down;

	t = now_ms();
	next_poll = t + POLL_MS;
	frame_deadline = t + 1500;
	next_pulse = t + PULSE_MS;
	if (!ac)
		unplug_at = t;

	/* Start with a clean panel (fbcon has been unbound by /init). */
	fb_clear_all();
	render_capacity(cap);
	last_cap_drawn = cap;
	render_battery(frame, fail, animating, pulse);

	log_begin(&s, "run start ac=");
	sb_int(&s, ac);
	sb_str(&s, " soc=");
	sb_int(&s, cap);
	sb_str(&s, " chgstate=0x");
	sb_hex(&s, chg, 2);
	sb_str(&s, " frame=");
	sb_int(&s, frame);
	sb_str(&s, " key_armed=");
	sb_int(&s, key_armed);
	log_end(&s);

	for (;;) {
		t = now_ms();

		if (t >= next_poll) {
			u8 nchg, nsoc, npwr;
			int redraw_batt = 0;

			next_poll = t + POLL_MS;
			if (pmic_poll(&nchg, &nsoc, &npwr) == 0) {
				int nac = (nchg & 0xc0) != 0;
				int ncap = nsoc <= 100 ? (int)nsoc : -1;
				int nfail = chg_status_fail(nchg);
				int nkey = npwr & 1;

				poll_errors = 0;
				if (nac != ac) {
					ac = nac;
					if (!ac) {
						unplug_at = t;
						animating = 0;
						if (ncap >= 0)
							frame = soc_to_frame(ncap);
						log_msg("device unplugged: shutting down in 10 s");
					} else {
						if (unplug_at >= 0)
							log_msg("device plugged in: shutdown cancelled");
						unplug_at = -1;
						animating = !nfail;
						if (ncap >= 0)
							frame = soc_to_frame(ncap);
						frame_deadline = t + 1500;
						pulse = 15;
						pulse_dir = -1;
					}
					redraw_batt = 1;
				}
				if (ncap != cap) {
					cap = ncap;
					if (!animating && cap >= 0) {
						frame = soc_to_frame(cap);
						redraw_batt = 1;
					}
				}
				if (nfail != fail) {
					fail = nfail;
					animating = ac && !fail;
					redraw_batt = 1;
				}
				if (screen_on) {
					if (cap != last_cap_drawn) {
						render_capacity(cap);
						last_cap_drawn = cap;
					}
					if (redraw_batt)
						render_battery(frame, fail,
							       animating && ac, pulse);
				}

				/* Power key state machine. */
				if (nkey) {
					if (!key_down) {
						key_down = 1;
						key_long = 0;
						if (key_armed) {
							key_down_at = t;
							log_msg("key[116] down");
						} else {
							log_msg("power key already held at start; waiting for release");
						}
					} else if (key_armed && !key_long &&
						   t - key_down_at >= POWER_ON_KEY_MS) {
						key_long = 1;
						if (cap >= 0 && cap < LOW_BATTERY_PCT) {
							log_begin(&s, "ignore power-button press: battery ");
							sb_int(&s, cap);
							sb_str(&s, "% < min ");
							sb_int(&s, LOW_BATTERY_PCT);
							sb_str(&s, "%");
							log_end(&s);
						} else {
							log_begin(&s, "long POWER: booting normal OS (soc=");
							sb_int(&s, cap);
							sb_str(&s, "%)");
							log_end(&s);
							bl_restore();
							sys_close(fb_fd);
							return 0;
						}
					}
				} else if (key_down) {
					if (!key_armed) {
						key_armed = 1;
						log_msg("initial power key released; armed");
					} else if (!key_long && key_down_at > 0) {
						s64 dur = t - key_down_at;

						if (dur >= 30 && dur < POWER_ON_KEY_MS) {
							screen_on = !screen_on;
							if (screen_on) {
								bl_restore();
								fb_clear_all();
								render_capacity(cap);
								last_cap_drawn = cap;
								render_battery(frame, fail,
									       animating && ac, pulse);
								frame_deadline = t + 1500;
							} else {
								bl_write(0);
								fb_clear_all();
							}
							log_begin(&s, screen_on ? "short POWER: screen on" :
								  "short POWER: screen off");
							log_end(&s);
						}
					}
					key_down = 0;
					key_long = 0;
					key_down_at = 0;
				}
			} else {
				poll_errors++;
				if (poll_errors == 1 || poll_errors == 50) {
					log_msg("PMIC read error (keeping state)");
				}
			}
		}

		if (!ac && unplug_at >= 0 &&
		    t - unplug_at >= UNPLUGGED_SHUTDOWN_MS)
			do_poweroff();

		if (screen_on && ac && animating && t >= frame_deadline) {
			frame = next_anim_frame(frame);
			frame_deadline = t + FRAME_MS;
			render_battery(frame, fail, 1, pulse);
		}

		if (screen_on && ac && !fail && t >= next_pulse) {
			next_pulse = t + PULSE_MS;
			pulse += pulse_dir;
			if (pulse <= 5) {
				pulse = 5;
				pulse_dir = 1;
			} else if (pulse >= 15) {
				pulse = 15;
				pulse_dir = -1;
			}
			render_battery(frame, fail, 1, pulse);
		}

		sleep_ms(20);
	}
}

/* ------------------------------------------------------------------ */
/* Entry                                                              */
/* ------------------------------------------------------------------ */
int helper_main(int argc, char **argv);

int helper_main(int argc, char **argv)
{
	if (argc >= 2 && streq(argv[1], "detect"))
		return cmd_detect();
	if (argc >= 2 && streq(argv[1], "dump"))
		return cmd_dump();
	if (argc >= 2 && streq(argv[1], "run"))
		return cmd_run();
	static const char usage[] = "usage: hl105-charger detect|dump|run\n";

	write_all(2, usage, sizeof(usage) - 1);
	return 2;
}

__attribute__((naked, noreturn)) void _start(void)
{
	__asm__ volatile(
		"ldr r0, [sp]\n\t"       /* argc */
		"add r1, sp, #4\n\t"     /* argv */
		"bl helper_main\n\t"
		"mov r7, #1\n\t"         /* __NR_exit */
		"svc #0\n\t"
		"b .\n\t");
}
