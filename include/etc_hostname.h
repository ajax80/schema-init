#ifndef ETC_HOSTNAME_H
#define ETC_HOSTNAME_H

#include <string.h>
#include "karg.h"

#define ETC_HOSTNAME_MAX 64   /* the kernel's __NEW_UTS_LEN */

/* hostname(5): the first line that is neither blank nor a # comment. Its ? and
 * $ patterns are not expanded, so a name using them is refused.
 * 1 name in out, 0 none set, -1 a name we won't hand the kernel. */
static inline int etc_hostname_parse(const char *text, char out[ETC_HOSTNAME_MAX + 1]) {
    static const char ok[] = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.";
    const char *p = text;
    size_t n;

    out[0] = '\0';
    for (;;) {
        p += strspn(p, " \t\r\n");
        if (*p != '#') break;
        p += strcspn(p, "\n");
    }
    n = strcspn(p, "\n");
    while (n && strchr(" \t\r", p[n - 1])) n--;
    if (!n) return 0;
    if (n > ETC_HOSTNAME_MAX || strspn(p, ok) < n || *p == '-' || *p == '.') return -1;
    memcpy(out, p, n);
    out[n] = '\0';
    return 1;
}

/* systemd.hostname= on the kernel cmdline, the last one given; same returns */
static inline int etc_hostname_karg(const char *cmdline, char out[ETC_HOSTNAME_MAX + 1]) {
    static const char key[] = "systemd.hostname=";
    char w[128][512];
    int n = karg_split(cmdline, w, 128);

    out[0] = '\0';
    while (n-- > 0)
        if (!strncmp(w[n], key, sizeof key - 1)) return etc_hostname_parse(w[n] + sizeof key - 1, out);
    return 0;
}

#endif
