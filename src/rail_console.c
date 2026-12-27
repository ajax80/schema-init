#include <errno.h>
#include <fcntl.h>
#include <linux/kd.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <unistd.h>

#include "rail_console.h"
#include "rail_glyphs.h"

static int real_ioctl(int fd, unsigned long req, void *arg) { return ioctl(fd, req, arg); }
static rc_ioctl_fn xioctl = real_ioctl;
void rc_set_ioctl(rc_ioctl_fn f) { xioctl = f ? f : real_ioctl; }

/* whole-word match in a space/newline separated list; '#' starts a comment line */
static int has_word(const char *list, const char *word) {
    size_t n = strlen(word);
    for (const char *p = list; p && *p;) {
        p += strspn(p, " \t\n");
        if (*p == '#') { p = strchr(p, '\n'); continue; }
        size_t k = strcspn(p, " \t\n");
        if (k == n && !strncmp(p, word, n)) return 1;
        p += k;
    }
    return 0;
}

int rc_styled(int fd, const char *cmdline, const char *rail_conf) {
    int mode = -1;
    if (xioctl(fd, KDGETMODE, &mode) < 0 || mode != KD_TEXT) return 0;
    return !has_word(cmdline, "schema.rail=plain") && !has_word(rail_conf, "plain");
}

int rc_vt_xres(int fd) {
    struct console_font_op op = { .op = KD_FONT_OP_GET, .width = 32, .height = 32, .charcount = 512 };   /* no .data: sizes only */
    struct winsize ws;
    if (xioctl(fd, KDFONTOP, &op) < 0 || xioctl(fd, TIOCGWINSZ, &ws) < 0) return -1;
    return (int)(op.width * ws.ws_col);
}

int rc_font_wanted(const char *cmdline, const char *rail_conf, const char *vconsole_font, int fb_xres) {
    /* 100 columns of ours. Not 1024: boot often asks on firmware's 1024x768, before the real
     * driver loads, and with our font on that screen measures 1020 (whole columns only) */
    if (fb_xres < 1000) return 0;
    if (has_word(cmdline, "schema.rail_font=off") || has_word(rail_conf, "nofont")) return 0;
    /* the box's own font choice wins; the stock ones (eurlatgr, Debian's Fixed) don't count as a choice */
    return !vconsole_font || !vconsole_font[0] || !strcmp(vconsole_font, "eurlatgr") ||
           !strcmp(vconsole_font, "Fixed") ||   /* Debian console-setup's stock FONTFACE */
           !strcmp(vconsole_font, "schema-10x20");
}

/* KD_FONT_OP_GET writes at a 32-row pitch, up to 512 glyphs, 32 px wide */
static unsigned char saved_font[512 * 32 * 4];
static struct unipair saved_map[8192];

static int font_set(int fd, unsigned w, unsigned h, unsigned n, unsigned char *data) {
    struct console_font_op op = { .op = KD_FONT_OP_SET, .width = w, .height = h, .charcount = n, .data = data };
    return xioctl(fd, KDFONTOP, &op);
}

static int map_set(int fd, struct unipair *e, unsigned short n) {
    struct unimapinit init = { 0 };
    struct unimapdesc d = { .entry_ct = n, .entries = e };
    if (xioctl(fd, PIO_UNIMAPCLR, &init) < 0) return -1;
    return xioctl(fd, PIO_UNIMAP, &d);
}

rc_font_result_t rc_font_load(int fd) {
    struct console_font_op get = { .op = KD_FONT_OP_GET, .width = 32, .height = 32, .charcount = 512,
                                   .data = saved_font };
    struct unimapdesc map = { .entry_ct = sizeof saved_map / sizeof *saved_map, .entries = saved_map };
    int font_changed = 0;

    if (xioctl(fd, KDFONTOP, &get) < 0 || xioctl(fd, GIO_UNIMAP, &map) < 0) return RC_FONT_SKIPPED;
    if (font_set(fd, 10, 20, 256, (unsigned char *)schema_font_glyphs) == 0) {
        font_changed = 1;
        if (map_set(fd, (struct unipair *)schema_font_unimap, (unsigned short)schema_font_unimap_len) == 0)
            return RC_FONT_OK;
    }
    /* put back what was there; a SET that failed changed nothing, but a
     * cleared or half-written map always needs its old entries */
    int bad = font_changed && font_set(fd, get.width, get.height, get.charcount, saved_font) < 0;
    if (font_changed) bad |= map_set(fd, saved_map, map.entry_ct) < 0;
    return bad ? RC_FONT_FAILED_UNRESTORED : RC_FONT_FAILED_RESTORED;
}

int rc_font_has(int fd, unsigned short cp) {
    struct unimapdesc map = { .entry_ct = sizeof saved_map / sizeof *saved_map, .entries = saved_map };
    if (xioctl(fd, GIO_UNIMAP, &map) < 0) return 0;
    for (unsigned i = 0; i < map.entry_ct; i++)
        if (saved_map[i].unicode == cp) return 1;
    return 0;
}

int rc_font_keep(int fd) {
    if (!rc_styled(fd, "", "")) return RC_KEEP_UNSEEN;
    if (rc_font_has(fd, 0xE000)) return 0;
    rc_font_result_t r = rc_font_load(fd);
    if (r == RC_FONT_OK) return 1;
    return r == RC_FONT_SKIPPED || rc_vt_xres(fd) < 0 ? RC_KEEP_LATER : -1;
}

/* the purples lean blue-violet, the blues deeper: Jonathan picked it live 2026-11-20 */
const unsigned char rc_schema_palette[48] = {
    0x07, 0x06, 0x0b,  0xff, 0x4d, 0x5e,  0x3d, 0xdc, 0x84,  0xff, 0xd2, 0x3f,
    0x3d, 0x7b, 0xff,  0x8a, 0x6c, 0xff,  0x3f, 0xe0, 0xff,  0xc8, 0xc8, 0xd0,
    0x5c, 0x58, 0x70,  0xff, 0x80, 0x90,  0x7d, 0xff, 0xb0,  0xff, 0xe6, 0x80,
    0x6f, 0xa0, 0xff,  0xa9, 0x9c, 0xff,  0x90, 0xf0, 0xff,  0xec, 0xec, 0xf2,
};

static int read48(const char *path, unsigned char *b) {
    unsigned char t[49];   /* one spare byte tells a longer file from a 48-byte one */
    int fd = open(path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    ssize_t n;
    if (fd < 0) return -1;
    n = read(fd, t, sizeof t);
    close(fd);
    if (n != 48) return -1;
    memcpy(b, t, 48);
    return 0;
}

static int write48(const char *path, const unsigned char *b) {
    char dir[256], tmp[300];
    int fd, ok;
    snprintf(dir, sizeof dir, "%s", path);
    char *slash = strrchr(dir, '/');
    if (slash) { *slash = '\0'; mkdir(dir, 0755); }
    snprintf(tmp, sizeof tmp, "%s.tmp", path);
    unlink(tmp);
    fd = open(tmp, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) return -1;
    ok = write(fd, b, 48) == 48;
    close(fd);
    if (!ok || rename(tmp, path) < 0) { unlink(tmp); return -1; }
    return 0;
}

int rc_palette_apply(int fd, const char *orig_path) {
    unsigned char orig[48];
    int have = read48(orig_path, orig) == 0;
    if (!have && xioctl(fd, GIO_CMAP, orig) < 0) return -1;
    /* save before applying: without the original, restore has nothing to put back */
    if (!have && write48(orig_path, orig) < 0) return -1;
    if (xioctl(fd, PIO_CMAP, (void *)rc_schema_palette) < 0) {
        if (!have) unlink(orig_path);
        return -1;
    }
    return 0;
}

int rc_palette_restore(const char *orig_path, const char *vt_path) {
    unsigned char orig[48];
    int fd, r;
    if (read48(orig_path, orig) < 0) return -1;
    fd = open(vt_path, O_WRONLY | O_NOCTTY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) return -1;
    r = xioctl(fd, PIO_CMAP, orig);
    close(fd);
    return r < 0 ? -1 : 0;
}

rc_late_t rc_style_late(int fd, const char *cmdline, const char *rail_conf, const char *vconsole_font,
                        const char *orig_path, int *font) {
    int xres;
    *font = 0;
    if (!rc_styled(fd, cmdline, rail_conf)) return RC_LATE_NOT_YET;
    /* any other failure (a font over 32 px reads as ENOSPC) is for good: colours only */
    if ((xres = rc_vt_xres(fd)) < 0 && errno == ENOSYS) return RC_LATE_NOT_YET;
    if (rc_font_wanted(cmdline, rail_conf, vconsole_font, xres)) {
        /* boot's font is still on this VT, unless it is another VT or an older build's font */
        if (!rc_font_has(fd, 0xE000)) {
            rc_font_result_t fr = rc_font_load(fd);
            if (fr == RC_FONT_SKIPPED) return RC_LATE_NOT_YET;
            if (fr != RC_FONT_OK) return RC_LATE_OFF;
        }
        *font = 1;
    }
    return rc_palette_apply(fd, orig_path) < 0 ? RC_LATE_OFF : RC_LATE_ON;
}
