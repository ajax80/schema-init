#ifndef UDEV_WATCH_H
#define UDEV_WATCH_H

#include "schema-udev.h"
#include "udev_sched.h"
#include <sys/inotify.h>
#include <sys/sysmacros.h>
#include <errno.h>

struct watch_target {
    char node[UE_VAL_MAX + 16], path[UE_VAL_MAX + 16], index[64];
    dev_t number, fs;
    ino_t inode, sysino;
    unsigned long long diskseq;
    int block, partition, previous;
};

struct node_watch {
    struct node_watch *next;
    struct watch_target target;
    int wd;
    double due;
};

struct watch_set {
    int fd, high, overflow, warned;
    const char *dev, *sys;
    struct node_watch *head;
};

static inline void watch_error(struct watch_set *s) {
    if (!s->warned)
        fprintf(stderr, "[schema-udev] device watch unavailable: %s (further errors suppressed)\n", strerror(errno));
    s->warned = 1;
}

static inline void watch_init(struct watch_set *s, const char *dev, const char *sys) {
    s->high = 0;
    s->dev = dev;
    s->sys = sys;
    s->fd = inotify_init1(IN_NONBLOCK | IN_CLOEXEC);
    if (s->fd < 0) watch_error(s);
}

static inline void watch_drop(struct watch_set *s, struct node_watch **p) {
    struct node_watch *w = *p;
    *p = w->next;
    inotify_rm_watch(s->fd, w->wd);
    free(w);
}

static inline void watch_close(struct watch_set *s) {
    while (s->head) watch_drop(s, &s->head);
    if (s->fd >= 0) close(s->fd);
    s->fd = -1;
}

static inline int watch_node(const struct watch_target *t, struct stat *st) {
    return lstat(t->node, st) == 0 && st->st_rdev == t->number &&
           (t->block ? S_ISBLK(st->st_mode) : S_ISCHR(st->st_mode));
}

static inline void watch_begin(struct watch_set *s, const struct uevent *ev, struct watch_target *t) {
    memset(t, 0, sizeof *t);
    if (s->fd < 0) return;
    struct sched_meta m;
    sched_meta_from(ev, &m);
    t->number = makedev(m.major, m.minor);
    t->block = m.is_block;
    snprintf(t->path, sizeof t->path, "%s%s", s->sys, m.devpath);
    for (struct node_watch **p = &s->head; *p;) {
        struct watch_target *old = &(*p)->target;
        if ((m.has_devnum && old->number == t->number && old->block == t->block) ||
            !strcmp(old->path, t->path) || (m.devpath_old[0] && !strcmp(old->path + strlen(s->sys), m.devpath_old))) {
            t->previous = 1;
            watch_drop(s, p);
        } else p = &(*p)->next;
    }
    const char *name = uevent_get(ev, "DEVNAME");
    if (!m.has_devnum || !name || !*name || *name == '/' || strstr(name, "..") ||
        strncmp(m.devpath, "/devices/", 9) || strstr(m.devpath, "/../") || !strcmp(m.action, "remove"))
        return;
    snprintf(t->node, sizeof t->node, "%s/%s", s->dev, name);
    snprintf(t->index, sizeof t->index, "%s/dev/%s/%u:%u", s->sys, t->block ? "block" : "char", m.major, m.minor);
    struct stat node, sys;
    if (!watch_node(t, &node) || stat(t->path, &sys) < 0) return;
    const char *seq = uevent_get(ev, "DISKSEQ"), *type = uevent_get(ev, "DEVTYPE");
    if (m.is_block && seq) {
        t->diskseq = strtoull(seq, NULL, 10);
        t->partition = type && !strcmp(type, "partition");
    }
    t->fs = node.st_dev;
    t->inode = node.st_ino;
    t->sysino = sys.st_ino;
}

static inline int watch_current(const struct watch_target *t, int dir) {
    if (t->diskseq) {
        int fd = openat(dir, t->partition ? "../diskseq" : "diskseq", O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
        if (fd < 0) return 0;
        char buf[32];
        ssize_t n = read(fd, buf, sizeof buf - 1);
        close(fd);
        if (n <= 0) return 0;
        buf[n] = 0;
        if (strtoull(buf, NULL, 10) != t->diskseq) return 0;
    }
    struct stat node, sys, index;
    return watch_node(t, &node) && node.st_dev == t->fs && node.st_ino == t->inode &&
           fstat(dir, &sys) == 0 && sys.st_ino == t->sysino &&
           stat(t->index, &index) == 0 && sys.st_dev == index.st_dev && sys.st_ino == index.st_ino;
}

static inline int watch_add(struct watch_set *s, const struct watch_target *t) {
    int wd = inotify_add_watch(s->fd, t->node, IN_CLOSE_WRITE | IN_MOVE_SELF | IN_DELETE_SELF |
                               IN_DONT_FOLLOW | IN_MASK_CREATE);
    if (wd < 0) {
        if (errno != ENOENT && errno != EEXIST) watch_error(s);
        return -1;
    }
    if (wd <= s->high) return -2;
    s->high = wd;
    return wd;
}

static inline void watch_arm(struct watch_set *s, const struct watch_target *t) {
    if (s->fd < 0 || !t->sysino) return;
    int dir = open(t->path, O_PATH | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
    if (dir < 0) return;
    if (watch_current(t, dir)) {
        int wd = watch_add(s, t);
        if (wd == -2) {
            struct node_watch *old = s->head;
            s->head = NULL;
            close(s->fd);
            watch_init(s, s->dev, s->sys);
            while (old) {
                struct node_watch *next = old->next;
                watch_arm(s, &old->target);
                free(old);
                old = next;
            }
            wd = s->fd < 0 ? -1 : watch_add(s, t);
        }
        if (wd >= 0) {
            struct node_watch *w = calloc(1, sizeof *w);
            if (!w) watch_error(s);
            if (w && watch_current(t, dir)) {
                w->wd = wd;
                w->target = *t;
                w->next = s->head;
                s->head = w;
            } else {
                inotify_rm_watch(s->fd, wd);
                free(w);
            }
        }
    }
    close(dir);
}

static inline void watch_event(struct watch_set *s, int wd, uint32_t mask, double now) {
    if (mask & IN_Q_OVERFLOW) {
        if (!s->overflow) fprintf(stderr, "[schema-udev] inotify queue overflow, refreshing watched devices\n");
        s->overflow = 1;
        for (struct node_watch *w = s->head; w; w = w->next)
            if (!w->due) w->due = now + 100;
        return;
    }
    for (struct node_watch **p = &s->head; *p; p = &(*p)->next) {
        struct node_watch *w = *p;
        if (wd != w->wd) continue;
        if (mask & (IN_IGNORED | IN_DELETE_SELF | IN_MOVE_SELF | IN_UNMOUNT)) watch_drop(s, p);
        else if ((mask & IN_CLOSE_WRITE) && !w->due) w->due = now + 100;
        return;
    }
}

static inline void watch_drain(struct watch_set *s, double now) {
    char events[4096] __attribute__((aligned(__alignof__(struct inotify_event))));
    ssize_t n = read(s->fd, events, sizeof events);
    if (n < 0 && errno != EAGAIN && errno != EINTR) watch_error(s);
    for (ssize_t i = 0; i < n;) {
        const struct inotify_event *e = (const struct inotify_event *)(events + i);
        watch_event(s, e->wd, e->mask, now);
        i += sizeof *e + e->len;
    }
}

static inline int watch_flush(struct watch_set *s, double now, int timeout) {
    int budget = 16;
    for (struct node_watch **p = &s->head; *p;) {
        struct node_watch *w = *p;
        if (w->due && w->due <= now) {
            if (!budget--) return 0;
            w->due = 0;
            int dir = open(w->target.path, O_PATH | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
            if (dir < 0 || !watch_current(&w->target, dir)) {
                if (dir >= 0) close(dir);
                watch_drop(s, p);
                continue;
            }
            int fd = openat(dir, "uevent", O_WRONLY | O_CLOEXEC | O_NOFOLLOW);
            close(dir);
            if (fd >= 0) {
                ssize_t n = write(fd, "change", 6);
                if (n < 0 && errno != ENODEV) watch_error(s);
                close(fd);
            } else if (errno != ENOENT && errno != ENODEV) watch_error(s);
        } else if (w->due) {
            int ms = (int)(w->due - now);
            if (ms < 1) ms = 1;
            if (timeout < 0 || ms < timeout) timeout = ms;
        }
        p = &w->next;
    }
    return timeout;
}
#endif
