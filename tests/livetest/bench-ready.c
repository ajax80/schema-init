// Desktop readiness probe for the A/B boot bench (docs/benchmarks.md).
// Started from ~/.config/plasma-workspace/env/ (00-bench-ready.sh), which
// both systemd's startplasma-wayland and schema-init's plasma-session-start
// source before the compositor, so the launch point is the same under both.
// Records CLOCK_BOOTTIME seconds to $XDG_RUNTIME_DIR/bench-ready:
//   ready_wayland  first successful Wayland connection
//   ready_shell    first reply to Peer.Ping from org.kde.plasmashell
//   ready_frame    compositor presentation feedback for our first frame,
//                  which is only submitted once the shell has answered: a
//                  composite milestone, not the compositor's earliest frame
// plus who and what it measured: uid, session, boot_id, and reconnects (a
// compositor that went away and was replaced). A presented frame does not
// prove the desktop takes input.
//
// `bench-ready --sample` instead appends one line a second of memory, swap,
// pressure and disk counters to $XDG_RUNTIME_DIR/bench-samples until uptime
// reaches BENCH_SAMPLE_UNTIL (230 s), for transient startup pressure that a
// snapshot at the settle point cannot see.
#define _GNU_SOURCE
#include <errno.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>
#include "xdg-shell-client-protocol.h"
#include "presentation-time-client-protocol.h"

#define W 64
#define H 64

static double t_wayland = -1, t_shell = -1, t_frame = -1;
// Whole-disk KiB read when the frame was presented (R4-07): read at the
// event, not from the nearest 1 s sample before it.
static long long frame_rd = -1, frame_wr = -1;
static void disk_kib(long long *rd, long long *wr);
static int reconnects = -1;
static char path[4096], boot_id[64] = "-";

static struct wl_compositor *compositor;
static struct wl_shm *shm;
static struct xdg_wm_base *wm_base;
static struct wp_presentation *presentation;
static struct wl_surface *surface;
static struct wl_buffer *buffer;
static clockid_t pres_clock = CLOCK_MONOTONIC;
static int configured, done;

static double now(clockid_t c)
{
	struct timespec ts;
	clock_gettime(c, &ts);
	return ts.tv_sec + ts.tv_nsec / 1e9;
}

static void write_result(void)
{
	char tmp[4200];
	snprintf(tmp, sizeof tmp, "%s.tmp", path);
	FILE *f = fopen(tmp, "w");
	if (!f)
		return;
	if (t_wayland >= 0) fprintf(f, "ready_wayland=%.1f\n", t_wayland);
	if (t_shell >= 0) fprintf(f, "ready_shell=%.1f\n", t_shell);
	if (t_frame >= 0) fprintf(f, "ready_frame=%.1f\n", t_frame);
	if (frame_rd >= 0) fprintf(f, "frame_disk_read_kib=%lld\nframe_disk_write_kib=%lld\n", frame_rd, frame_wr);
	const char *sess = getenv("XDG_SESSION_ID");
	fprintf(f, "uid=%u\nsession=%s\nboot_id=%s\nreconnects=%d\n", (unsigned)getuid(),
		sess && *sess ? sess : "-", boot_id, reconnects < 0 ? 0 : reconnects);
	fclose(f);
	rename(tmp, path);
}

// Ping the name's current owner, never the well-known name: a call to an
// activatable name would start plasmashell, and the probe must only watch.
static int shell_answers(void)
{
	FILE *p = popen("gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus "
			"--method org.freedesktop.DBus.GetNameOwner org.kde.plasmashell --timeout 1 2>/dev/null", "r");
	if (!p)
		return 0;
	char out[256] = "", owner[128] = "";
	size_t n = fread(out, 1, sizeof out - 1, p);
	out[n] = 0;
	if (pclose(p) != 0 || sscanf(out, "('%127[^']'", owner) != 1 || owner[0] != ':')
		return 0;
	pid_t pid = fork();
	if (pid == 0) {
		freopen("/dev/null", "w", stdout);
		freopen("/dev/null", "w", stderr);
		execlp("gdbus", "gdbus", "call", "--session", "--dest", owner,
		       "--object-path", "/", "--method", "org.freedesktop.DBus.Peer.Ping",
		       "--timeout", "1", (char *)NULL);
		_exit(127);
	}
	int st;
	if (pid < 0 || waitpid(pid, &st, 0) < 0)
		return 0;
	return WIFEXITED(st) && WEXITSTATUS(st) == 0;
}

static void wm_ping(void *d, struct xdg_wm_base *b, uint32_t serial)
{
	(void)d;
	xdg_wm_base_pong(b, serial);
}
static const struct xdg_wm_base_listener wm_listener = { wm_ping };

static void clock_id(void *d, struct wp_presentation *p, uint32_t id)
{
	(void)d; (void)p;
	pres_clock = id;
}
static const struct wp_presentation_listener pres_listener = { clock_id };

static void reg_global(void *d, struct wl_registry *r, uint32_t name, const char *iface, uint32_t v)
{
	(void)d;
	if (!strcmp(iface, wl_compositor_interface.name))
		compositor = wl_registry_bind(r, name, &wl_compositor_interface, v < 4 ? v : 4);
	else if (!strcmp(iface, wl_shm_interface.name))
		shm = wl_registry_bind(r, name, &wl_shm_interface, 1);
	else if (!strcmp(iface, xdg_wm_base_interface.name)) {
		wm_base = wl_registry_bind(r, name, &xdg_wm_base_interface, 1);
		xdg_wm_base_add_listener(wm_base, &wm_listener, NULL);
	} else if (!strcmp(iface, wp_presentation_interface.name)) {
		presentation = wl_registry_bind(r, name, &wp_presentation_interface, 1);
		wp_presentation_add_listener(presentation, &pres_listener, NULL);
	}
}
static void reg_remove(void *d, struct wl_registry *r, uint32_t n) { (void)d; (void)r; (void)n; }
static const struct wl_registry_listener reg_listener = { reg_global, reg_remove };

static void submit(void);

static void fb_sync(void *d, struct wp_presentation_feedback *f, struct wl_output *o)
{
	(void)d; (void)f; (void)o;
}

static void fb_presented(void *d, struct wp_presentation_feedback *f, uint32_t sec_hi,
			 uint32_t sec_lo, uint32_t nsec, uint32_t refresh, uint32_t seq_hi,
			 uint32_t seq_lo, uint32_t flags)
{
	(void)d; (void)refresh; (void)seq_hi; (void)seq_lo; (void)flags;
	// The event is stamped in the compositor's clock; move it onto
	// CLOCK_BOOTTIME by the offset between the two clocks right now.
	double ts = (((uint64_t)sec_hi << 32) | sec_lo) + nsec / 1e9;
	t_frame = now(CLOCK_BOOTTIME) - (now(pres_clock) - ts);
	disk_kib(&frame_rd, &frame_wr);
	wp_presentation_feedback_destroy(f);
	done = 1;
}

static void fb_discarded(void *d, struct wp_presentation_feedback *f)
{
	(void)d;
	wp_presentation_feedback_destroy(f);
	submit();
}
static const struct wp_presentation_feedback_listener fb_listener = { fb_sync, fb_presented, fb_discarded };

static void submit(void)
{
	struct wp_presentation_feedback *fb = wp_presentation_feedback(presentation, surface);
	wp_presentation_feedback_add_listener(fb, &fb_listener, NULL);
	wl_surface_attach(surface, buffer, 0, 0);
	wl_surface_damage(surface, 0, 0, W, H);
	wl_surface_commit(surface);
}

static void xs_configure(void *d, struct xdg_surface *s, uint32_t serial)
{
	(void)d;
	xdg_surface_ack_configure(s, serial);
	if (!configured) {
		configured = 1;
		submit();
	}
}
static const struct xdg_surface_listener xs_listener = { xs_configure };

static struct wl_buffer *make_buffer(void)
{
	int fd = memfd_create("bench-ready", MFD_CLOEXEC);
	if (fd < 0)
		return NULL;
	uint32_t *px = MAP_FAILED;
	if (ftruncate(fd, W * H * 4) == 0)
		px = mmap(NULL, W * H * 4, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
	if (px == MAP_FAILED) {
		close(fd);
		return NULL;
	}
	for (int i = 0; i < W * H; i++)
		px[i] = 0xff2080ff;
	munmap(px, W * H * 4);
	struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, W * H * 4);
	struct wl_buffer *b = wl_shm_pool_create_buffer(pool, 0, W, H, W * 4, WL_SHM_FORMAT_ARGB8888);
	wl_shm_pool_destroy(pool);
	close(fd);
	return b;
}

static void nap(void)
{
	struct timespec ts = { 0, 100 * 1000 * 1000 };
	nanosleep(&ts, NULL);
}

static int has_frame(void)
{
	char buf[256] = "";
	FILE *f = fopen(path, "r");
	if (!f)
		return 0;
	size_t n = fread(buf, 1, sizeof buf - 1, f);
	buf[n] = 0;
	fclose(f);
	return strstr(buf, "ready_frame=") != NULL;
}

// Connected means a compositor answered a roundtrip: stock's
// kwin_wayland_wrapper holds wayland-0 before kwin runs, so a bare connect()
// would succeed earlier on stock than on schema.
static struct wl_display *connect_live(double deadline)
{
	for (;;) {
		struct wl_display *d = wl_display_connect(NULL);
		if (d && wl_display_roundtrip(d) >= 0)
			return d;
		if (d)
			wl_display_disconnect(d);
		if (now(CLOCK_BOOTTIME) > deadline)
			return NULL;
		nap();
	}
}

static void reset_globals(void)
{
	compositor = NULL; shm = NULL; wm_base = NULL; presentation = NULL;
	surface = NULL; buffer = NULL; configured = 0; done = 0;
}

// Value after "key" in a /proc file, as /proc/meminfo, vmstat and pressure
// files write it; -1 if absent.
static long long proc_val(const char *file, const char *key, const char *after)
{
	char line[512];
	long long v = -1;
	size_t kl = strlen(key);
	FILE *f = fopen(file, "r");
	if (!f)
		return -1;
	while (fgets(line, sizeof line, f)) {
		if (strncmp(line, key, kl) || (line[kl] != ' ' && line[kl] != ':'))
			continue;
		char *q = after ? strstr(line, after) : line + kl + 1;
		if (q)
			v = atoll(q + (after ? strlen(after) : 0));
		break;
	}
	fclose(f);
	return v;
}

// KiB read and written by whole disks since boot. Partitions, device-mapper
// and md would count the same I/O twice; loop, ram and zram are not the disk.
static void disk_kib(long long *rd, long long *wr)
{
	char line[512], name[64], sys[128];
	unsigned long long f[11];
	*rd = *wr = -1;   // unknown, never a measured zero
	FILE *fp = fopen("/proc/diskstats", "r");
	if (!fp)
		return;
	*rd = *wr = 0;
	while (fgets(line, sizeof line, fp)) {
		if (sscanf(line, "%*u %*u %63s %llu %llu %llu %llu %llu %llu %llu", name, &f[0], &f[1], &f[2],
			   &f[3], &f[4], &f[5], &f[6]) != 8)
			continue;
		if (!strncmp(name, "loop", 4) || !strncmp(name, "ram", 3) || !strncmp(name, "zram", 4) ||
		    !strncmp(name, "dm-", 3) || !strncmp(name, "md", 2))
			continue;
		snprintf(sys, sizeof sys, "/sys/block/%s", name);
		if (access(sys, F_OK))
			continue;
		*rd += f[2] / 2;
		*wr += f[6] / 2;
	}
	fclose(fp);
}

static int sample(const char *rt)
{
	char out[4096];
	snprintf(out, sizeof out, "%s/bench-samples", rt);
	const char *u = getenv("BENCH_SAMPLE_UNTIL");
	double until = u ? atof(u) : 230;
	FILE *f = fopen(out, "a");
	if (!f)
		return 2;
	setvbuf(f, NULL, _IOLBF, 0);
	static const char *mem[] = { "MemFree", "MemAvailable", "Cached", "AnonPages", "Active(file)",
				     "Inactive(file)", "SwapFree", "SwapTotal" };
	static const char *mkey[] = { "memfree_kib", "memavailable_kib", "cached_kib", "anon_kib",
				      "active_file_kib", "inactive_file_kib", "swapfree_kib", "swaptotal_kib" };
	for (double t; (t = now(CLOCK_BOOTTIME)) < until;) {
		long long rd, wr;
		disk_kib(&rd, &wr);
		fprintf(f, "t=%.1f", t);
		for (size_t i = 0; i < sizeof mem / sizeof *mem; i++)
			fprintf(f, " %s=%lld", mkey[i], proc_val("/proc/meminfo", mem[i], NULL));
		fprintf(f, " psi_mem_some_us=%lld psi_mem_full_us=%lld psi_io_some_us=%lld psi_io_full_us=%lld",
			proc_val("/proc/pressure/memory", "some", "total="),
			proc_val("/proc/pressure/memory", "full", "total="),
			proc_val("/proc/pressure/io", "some", "total="),
			proc_val("/proc/pressure/io", "full", "total="));
		fprintf(f, " pswpout=%lld pgmajfault=%lld disk_read_kib=%lld disk_write_kib=%lld\n",
			proc_val("/proc/vmstat", "pswpout", NULL), proc_val("/proc/vmstat", "pgmajfault", NULL),
			rd, wr);
		struct timespec ts = { 1, 0 };
		nanosleep(&ts, NULL);
	}
	fclose(f);
	return 0;
}

int main(int argc, char **argv)
{
	const char *rt = getenv("XDG_RUNTIME_DIR");
	if (!rt) {
		fprintf(stderr, "bench-ready: XDG_RUNTIME_DIR unset\n");
		return 2;
	}
	if (argc > 1 && !strcmp(argv[1], "--sample"))
		return sample(rt);
	snprintf(path, sizeof path, "%s/bench-ready", rt);
	FILE *b = fopen("/proc/sys/kernel/random/boot_id", "r");
	if (b) {
		if (fscanf(b, "%63s", boot_id) != 1)
			strcpy(boot_id, "-");
		fclose(b);
	}
	// A later launch in the same boot (plasma restart, relogin) must not
	// replace the boot's result. /run/user is tmpfs, so a file is this boot's.
	if (has_frame())
		return 0;
	write_result();   // truncate a partial file from a replaced probe
	const char *lim = getenv("BENCH_READY_LIMIT");
	double limit = lim ? atof(lim) : 300;
	double deadline = now(CLOCK_BOOTTIME) + limit;
	// The deadline checks sit between calls, and wl_display_roundtrip blocks:
	// a compositor that accepts and never answers would hold the probe past
	// it. The alarm is the hard stop; the file keeps what was recorded.
	alarm((unsigned)limit + 10);

	// schema-init's first session attempt can die and respawn; a compositor
	// that goes away sends us back here, and the timestamps restart with the
	// compositor that survives.
	struct wl_display *dpy;
again:
	reconnects++;
	reset_globals();
	t_wayland = t_shell = -1;
	// Env scripts run before the compositor, so WAYLAND_DISPLAY is usually
	// unset here; libwayland then tries wayland-0, which is what kwin makes.
	if (!(dpy = connect_live(deadline)))
		goto out;
	t_wayland = now(CLOCK_BOOTTIME);
	write_result();

	while (!shell_answers()) {
		if (now(CLOCK_BOOTTIME) > deadline)
			goto out;
		if (wl_display_roundtrip(dpy) < 0) {
			wl_display_disconnect(dpy);
			goto again;
		}
		nap();
	}
	t_shell = now(CLOCK_BOOTTIME);
	write_result();

	struct wl_registry *reg = wl_display_get_registry(dpy);
	wl_registry_add_listener(reg, &reg_listener, NULL);
	if (wl_display_roundtrip(dpy) < 0 || wl_display_roundtrip(dpy) < 0) {   // 2nd: presentation clock_id
		wl_display_disconnect(dpy);
		goto again;
	}
	if (!compositor || !shm || !wm_base || !presentation || !(buffer = make_buffer())) {
		fprintf(stderr, "bench-ready: compositor lacks a required global\n");
		goto out;
	}
	surface = wl_compositor_create_surface(compositor);
	struct xdg_surface *xs = xdg_wm_base_get_xdg_surface(wm_base, surface);
	xdg_surface_add_listener(xs, &xs_listener, NULL);
	struct xdg_toplevel *top = xdg_surface_get_toplevel(xs);
	xdg_toplevel_set_title(top, "bench-ready");
	xdg_toplevel_set_app_id(top, "bench-ready");
	wl_surface_commit(surface);

	struct pollfd pfd = { wl_display_get_fd(dpy), POLLIN, 0 };
	while (!done && now(CLOCK_BOOTTIME) <= deadline) {
		while (wl_display_prepare_read(dpy) != 0)
			if (wl_display_dispatch_pending(dpy) < 0)
				break;
		if (wl_display_get_error(dpy)) {
			wl_display_disconnect(dpy);
			goto again;
		}
		wl_display_flush(dpy);
		if (poll(&pfd, 1, 100) > 0) {
			if (wl_display_read_events(dpy) < 0) {
				wl_display_disconnect(dpy);
				goto again;
			}
		} else {
			wl_display_cancel_read(dpy);
		}
		if (wl_display_dispatch_pending(dpy) < 0) {
			wl_display_disconnect(dpy);
			goto again;
		}
	}
	xdg_toplevel_destroy(top);
	xdg_surface_destroy(xs);
	wl_surface_destroy(surface);
	wl_display_flush(dpy);
out:
	write_result();
	return t_frame >= 0 ? 0 : 1;
}
