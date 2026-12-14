#ifndef NOTIFY_H
#define NOTIFY_H

/* sd_notify readiness protocol, PID 1 side. A service with notify=1 gets
 * NOTIFY_SOCKET pointing at a datagram socket PID 1 owns; the daemon sends
 * newline-separated KEY=VALUE assignments (READY=1, STATUS=..., ...). The
 * sender is identified by kernel-attested credentials (SO_PASSCRED), and a
 * message counts only for the service whose cgroup holds that pid. */

#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include "fdclose.h"
#include "service.h"

#define NOTIFY_SOCK_PATH "/run/schema-init/notify"
#define NOTIFY_MSG_MAX   4096
#define NOTIFY_STATUS_MAX 128
#define NOTIFY_BATCH_MAX  32
#define NOTIFY_DRAIN_MAX  1024
#define NOTIFY_CGROUP_TEXT_MAX 4096
#define NOTIFY_MAX_FDS    253

struct notify_msg {
    int  ready;
    int  reloading;
    int  stopping;
    int  watchdog;
    char status[NOTIFY_STATUS_MAX];
    char busname[256];          /* BUSNAME= (from the schema-dbus broker only) */
    int  bus_owner_pid;         /* BUSOWNERPID= */
    int  fdstore;               /* FDSTORE=1 */
    int  fdstore_remove;        /* FDSTOREREMOVE=1 */
    char fdname[64];            /* FDNAME= */
    pid_t mainpid;              /* MAINPID=, 0 if absent or not a pid */
};

/* Parse one datagram. Unknown keys are ignored, as sd_notify expects.
 * Returns 1 if anything this side acts on was present, else 0. */
static inline int notify_parse(const char *buf, size_t len, struct notify_msg *m) {
    memset(m, 0, sizeof *m);
    int any = 0;
    const char *p = buf, *end = buf + len;
    while (p < end) {
        const char *nl = memchr(p, '\n', (size_t)(end - p));
        size_t l = nl ? (size_t)(nl - p) : (size_t)(end - p);
        if (l == 7 && !memcmp(p, "READY=1", 7))          { m->ready = 1; any = 1; }
        else if (l == 11 && !memcmp(p, "RELOADING=1", 11)) { m->reloading = 1; any = 1; }
        else if (l == 10 && !memcmp(p, "STOPPING=1", 10))  { m->stopping = 1; any = 1; }
        else if (l == 10 && !memcmp(p, "WATCHDOG=1", 10))  { m->watchdog = 1; any = 1; }
        else if (l == 9 && !memcmp(p, "FDSTORE=1", 9))     { m->fdstore = 1; any = 1; }
        else if (l == 15 && !memcmp(p, "FDSTOREREMOVE=1", 15)) { m->fdstore_remove = 1; any = 1; }
        else if (l > 7 && !memcmp(p, "FDNAME=", 7)) {
            size_t nl2 = l - 7;
            if (nl2 >= sizeof m->fdname) {
                m->fdname[0] = ':';
                m->fdname[1] = '\0';
            } else {
                memcpy(m->fdname, p + 7, nl2);
                m->fdname[nl2] = '\0';
            }
        }
        else if (l > 8 && l - 8 < sizeof m->busname && !memcmp(p, "BUSNAME=", 8)) {
            memcpy(m->busname, p + 8, l - 8);
            m->busname[l - 8] = '\0';
            any = 1;
        }
        else if (l > 12 && l < 24 && !memcmp(p, "BUSOWNERPID=", 12)) {
            char tmp[16];
            memcpy(tmp, p + 12, l - 12);
            tmp[l - 12] = '\0';
            m->bus_owner_pid = atoi(tmp);
            any = 1;
        }
        else if (l > 8 && l < 19 && !memcmp(p, "MAINPID=", 8)) {
            long v = 0;
            size_t k;
            for (k = 8; k < l && p[k] >= '0' && p[k] <= '9'; k++) v = v * 10 + (p[k] - '0');
            if (k == l && v > 0 && v <= INT_MAX) { m->mainpid = (pid_t)v; any = 1; }
        }
        else if (l > 7 && !memcmp(p, "STATUS=", 7)) {
            size_t sl = l - 7;
            if (sl >= NOTIFY_STATUS_MAX) sl = NOTIFY_STATUS_MAX - 1;
            memcpy(m->status, p + 7, sl);
            m->status[sl] = '\0';
            for (char *c = m->status; *c; c++)
                if ((unsigned char)*c < 0x20) *c = ' ';
            any = 1;
        }
        p += l + 1;
    }
    return any;
}

/* notify_access: may SENDER (kernel-attested) notify for a service whose
 * supervised pid is CHILD_PID? Decided once per datagram, before any field of
 * it is applied, so no field can widen the sender's say over another. */
static inline int notify_sender_ok(int access, pid_t sender, pid_t child_pid, int has_cgroup, int sender_in_cgroup) {
    if (sender <= 0) return 0;
    if (access == NOTIFY_ACCESS_MAIN) return child_pid > 0 && sender == child_pid;
    if (access == NOTIFY_ACCESS_ALL)
        return (child_pid > 0 && sender == child_pid) || (has_cgroup && sender_in_cgroup);
    return 0;
}

/* the fields a datagram carried, for the refusal log: "READY,WATCHDOG" or "-" */
static inline void notify_fields(const struct notify_msg *m, char *out, size_t sz) {
    const struct { int on; const char *n; } f[] = {
        { m->ready, "READY" }, { m->reloading, "RELOADING" }, { m->stopping, "STOPPING" },
        { m->watchdog, "WATCHDOG" }, { m->status[0] != 0, "STATUS" }, { m->mainpid > 0, "MAINPID" },
        { m->fdstore, "FDSTORE" }, { m->fdstore_remove, "FDSTOREREMOVE" },
    };
    size_t n = 0;
    out[0] = 0;
    for (size_t i = 0; i < sizeof f / sizeof *f; i++)
        if (f[i].on && n < sz) n += (size_t)snprintf(out + n, sz - n, "%s%s", n ? "," : "", f[i].n);
    if (!out[0]) snprintf(out, sz, "-");
}

/* Does the "0::<path>" line of a /proc/<pid>/cgroup text place the process
 * inside CG_PATH (a /sys/fs/cgroup/... directory) or a child of it? */
static inline int notify_cgroup_text_matches(const char *text, const char *cg_path) {
    const char *root = "/sys/fs/cgroup";
    size_t rl = strlen(root);
    if (strncmp(cg_path, root, rl) != 0) return 0;
    const char *want = cg_path + rl;               /* "/schema-init/<svc>" */
    size_t wl = strlen(want);
    if (wl == 0) return 0;
    const char *line = strstr(text, "0::");
    if (!line || (line != text && line[-1] != '\n')) return 0;
    const char *have = line + 3;
    size_t hl = strcspn(have, "\n");
    if (hl < wl || memcmp(have, want, wl) != 0) return 0;
    return hl == wl || have[wl] == '/';
}

/* Read /proc/<pid>/cgroup into TEXT. Returns 1 on success. A sender that has
 * already exited cannot be attributed (its pid may be reused), so a
 * send-and-exit helper like `systemd-notify --no-block` is held the 90 s
 * READY wait (NOTIFY_READY_WAIT_SECS); plain `systemd-notify --ready` waits and is attributed. */
static inline int notify_read_cgroup(pid_t pid, char *text, size_t sz) {
    char path[64];
    snprintf(path, sizeof path, "/proc/%d/cgroup", (int)pid);
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return 0;
    size_t off = 0;
    ssize_t n;
    while (off + 1 < sz && (n = read(fd, text + off, sz - 1 - off)) > 0) off += (size_t)n;
    close(fd);
    text[off] = '\0';
    return off > 0;
}

/* A bus-name report is trusted only from root running the schema-dbus
 * binary: the broker is the one party that knows which pid owns a name.
 * Both install prefixes are real (kickstart/RPM: /usr/bin; make install and
 * the SP1 run script: /usr/local/bin), and a broker whose binary was replaced
 * by an upgrade shows " (deleted)". Only root can write either directory. */
static inline int notify_broker_exe_ok(const char *exe) {
    static const char *const ok[] = { "/usr/bin/schema-dbus", "/usr/local/bin/schema-dbus" };
    size_t l = strlen(exe);
    const char *del = " (deleted)";
    size_t dl = strlen(del);
    if (l > dl && strcmp(exe + l - dl, del) == 0) l -= dl;
    for (size_t i = 0; i < sizeof ok / sizeof ok[0]; i++)
        if (strlen(ok[i]) == l && memcmp(exe, ok[i], l) == 0) return 1;
    return 0;
}

static inline int notify_sender_is_broker(pid_t pid, uid_t uid) {
    if (uid != 0) return 0;
    char path[64], exe[256];
    snprintf(path, sizeof path, "/proc/%d/exe", (int)pid);
    ssize_t n = readlink(path, exe, sizeof exe - 1);
    if (n <= 0) return 0;
    exe[n] = '\0';
    return notify_broker_exe_ok(exe);
}

/* Anyone may send (daemons drop to their own uids); attribution is by the
 * kernel-attested pid, checked against the service's cgroup. */
static inline int notify_open(const char *path) {
    int fd = socket(AF_UNIX, SOCK_DGRAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (fd < 0) return -1;
    int one = 1;
    if (setsockopt(fd, SOL_SOCKET, SO_PASSCRED, &one, sizeof one) != 0) { close(fd); return -1; }
    struct sockaddr_un a;
    memset(&a, 0, sizeof a);
    a.sun_family = AF_UNIX;
    if (strlen(path) >= sizeof a.sun_path) { close(fd); return -1; }
    strcpy(a.sun_path, path);
    unlink(path);
    if (bind(fd, (struct sockaddr *)&a, sizeof a) != 0) { close(fd); return -1; }
    chmod(path, 0666);
    return fd;
}

/* Receive one datagram. Returns its length (NUL-terminated in buf) and the
 * sender pid, 0 when drained, -2 on a socket error, -1 for a message to
 * discard: no credentials, truncated, or empty. Received fds go to FDS
 * (room for NOTIFY_MAX_FDS) with their count in *NFDS; the caller owns them
 * on every return except -1, where they have all been closed. */
static inline ssize_t notify_recv(int fd, char *buf, size_t bufsz, pid_t *pid, uid_t *uid,
                                  int *fds, int *nfds) {
    *nfds = 0;
    struct iovec iov = { buf, bufsz - 1 };
    union {
        char b[CMSG_SPACE(sizeof(struct ucred)) + CMSG_SPACE(sizeof(int) * NOTIFY_MAX_FDS)];
        struct cmsghdr align;
    } ctl;
    struct msghdr mh;
    memset(&mh, 0, sizeof mh);
    mh.msg_iov = &iov;
    mh.msg_iovlen = 1;
    mh.msg_control = ctl.b;
    mh.msg_controllen = sizeof ctl.b;
    ssize_t n = recvmsg(fd, &mh, MSG_DONTWAIT | MSG_CMSG_CLOEXEC);
    if (n < 0) return (errno == EAGAIN || errno == EWOULDBLOCK) ? 0 : -2;
    int have_cred = 0, bad = (mh.msg_flags & (MSG_TRUNC | MSG_CTRUNC)) != 0;
    for (struct cmsghdr *c = CMSG_FIRSTHDR(&mh); c; c = CMSG_NXTHDR(&mh, c)) {
        if (c->cmsg_level != SOL_SOCKET) continue;
        if (c->cmsg_type == SCM_CREDENTIALS && c->cmsg_len >= CMSG_LEN(sizeof(struct ucred))) {
            struct ucred uc;
            memcpy(&uc, CMSG_DATA(c), sizeof uc);
            *pid = uc.pid;
            *uid = uc.uid;
            have_cred = 1;
        } else if (c->cmsg_type == SCM_RIGHTS) {
            int cnt = (int)((c->cmsg_len - CMSG_LEN(0)) / sizeof(int));
            for (int i = 0; i < cnt; i++) {
                int x;
                memcpy(&x, CMSG_DATA(c) + i * sizeof(int), sizeof x);
                if (*nfds < NOTIFY_MAX_FDS) fds[(*nfds)++] = x;
                else fd_close_detached(&x, 1);
            }
        }
    }
    if (!have_cred || bad || *pid <= 0 || n == 0) {
        fd_close_detached(fds, *nfds);
        *nfds = 0;
        return -1;
    }
    buf[n] = '\0';
    return n;
}

#endif /* NOTIFY_H */
