#ifndef RAIL_CONSOLE_H
#define RAIL_CONSOLE_H

/* Every VT ioctl the styled rail makes. Best-effort: nothing here may block
 * or fail a boot, and a half-changed console is always put back. */

typedef int (*rc_ioctl_fn)(int fd, unsigned long req, void *arg);
void rc_set_ioctl(rc_ioctl_fn f);   /* tests inject failures; default ioctl(2) */

/* fd is a VT in KD_TEXT and nothing switched the styling off */
int rc_styled(int fd, const char *cmdline, const char *rail_conf);
/* the console's width in pixels, asked of the VT itself: Fedora 45 kernels have no
 * /dev/fb0. -1 when it can't tell, errno ENOSYS
 * on the dummy console before fbcon takes over */
int rc_vt_xres(int fd);
/* fb_xres -1: not known */
int rc_font_wanted(const char *cmdline, const char *rail_conf, const char *vconsole_font, int fb_xres);

typedef enum { RC_FONT_OK, RC_FONT_SKIPPED, RC_FONT_FAILED_RESTORED, RC_FONT_FAILED_UNRESTORED } rc_font_result_t;
rc_font_result_t rc_font_load(int fd);
/* our font again if something replaced it on a text VT; 1 when it had to,
 * -1 when that failed. RC_KEEP_LATER: the console takes no font right now (it
 * sits on the dummy console while one graphics driver replaces another) */
#define RC_KEEP_LATER 2
#define RC_KEEP_UNSEEN 3   /* not a text VT now, so nothing checked */
int rc_font_keep(int fd);
int rc_font_has(int fd, unsigned short cp); /* in the map of the font on fd right now */

/* Style the shutdown console, asked again before each line until it is ON or OFF:
 * boot may have left it plain because a splash held the VT. NOT_YET while the
 * desktop still holds it in KD_GRAPHICS, or while fbcon is deferred (a `quiet`
 * boot): the dummy console has no font to set until some text is printed. */
typedef enum { RC_LATE_NOT_YET, RC_LATE_ON, RC_LATE_OFF } rc_late_t;
rc_late_t rc_style_late(int fd, const char *cmdline, const char *rail_conf, const char *vconsole_font,
                        const char *orig_path, int *font);

extern const unsigned char rc_schema_palette[48];
/* saves the pre-schema palette to orig_path on the first apply only (a
 * re-exec'd PID 1 finds it there), then loads ours. 0 ok, -1 failed */
int rc_palette_apply(int fd, const char *orig_path);
/* the saved palette back, through vt_path; -1 when there is none or it fails */
int rc_palette_restore(const char *orig_path, const char *vt_path);

#endif
