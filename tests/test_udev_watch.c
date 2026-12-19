#include "udev_ruleset.h"
#include <assert.h>
#include <sys/sysmacros.h>
#include <sys/inotify.h>
#include <limits.h>

static int exhausted;
static int add_watch(int fd, const char *name, uint32_t mask) {
    if (exhausted) { errno = ENOSPC; return -1; }
    return inotify_add_watch(fd, name, mask);
}

static int node_stat(const char *path, struct stat *st) {
    int r = lstat(path, st);
    if (!r && S_ISREG(st->st_mode)) {
        st->st_mode = S_IFBLK | 0600;
        st->st_rdev = makedev(7, !strcmp(path, "dev/loop2") ? 2 : 1);
    }
    return r;
}

#define inotify_add_watch add_watch
#define lstat node_stat
#include "udev_watch.h"
#undef lstat
#undef inotify_add_watch

static void touch(const char *path) {
    int fd = open(path, O_CREAT | O_WRONLY | O_TRUNC, 0600);
    assert(fd >= 0);
    close(fd);
}

static off_t size(const char *path) {
    struct stat s;
    assert(stat(path, &s) == 0);
    return s.st_size;
}

int main(void) {
    char dir[] = "/tmp/schema-watch-XXXXXX";
    assert(mkdtemp(dir) && chdir(dir) == 0);
    assert(!mkdir("dev", 0700) && !mkdir("sys", 0700));
    assert(!mkdir("sys/dev", 0700) && !mkdir("sys/dev/block", 0700));
    assert(!mkdir("sys/devices", 0700) && !mkdir("sys/devices/loop1", 0700));
    assert(!symlink("../../devices/loop1", "sys/dev/block/7:1"));
    const char *node = "dev/loop1", *event = "sys/devices/loop1/uevent";
    touch(node);
    touch(event);
    struct uevent ev = {0};
    uevent_set(&ev, "ACTION", "add");
    uevent_set(&ev, "SUBSYSTEM", "block");
    uevent_set(&ev, "DEVPATH", "/devices/loop1");
    uevent_set(&ev, "DEVNAME", "loop1");
    uevent_set(&ev, "MAJOR", "7");
    uevent_set(&ev, "MINOR", "1");
    struct dev_ctx ctx;
    struct ruleset rs = {0};
    struct rule rule;
    assert(!dev_ctx_init(&ctx, &ev, "sys"));
    assert(ruleset_parse_line("ACTION!=\"remove\", SUBSYSTEM==\"block\", KERNEL==\"loop*\", OPTIONS+=\"watch\"", &rule) == 4);
    assert(!ruleset_append(&rs, &rule));
    assert(!ruleset_apply(&rs, &ctx) && ctx.watch);
    assert(ruleset_parse_line("OPTIONS+=\"nowatch\"", &rule) == 1);
    assert(!ruleset_append(&rs, &rule));
    assert(!ruleset_apply(&rs, &ctx) && !ctx.watch);
    ruleset_free(&rs);
    struct watch_set set = { .fd = -1 };
    watch_init(&set, "dev", "sys");
    struct watch_target t;
    watch_begin(&set, &ev, &t);
    exhausted = 1;
    watch_arm(&set, &t);
    watch_arm(&set, &t);
    assert(!set.head && set.warned);
    exhausted = 0;
    watch_arm(&set, &t);
    assert(set.head);
    int old = set.head->wd;
    for (int i = 0; i < 500; i++) touch(node);
    watch_drain(&set, 10);
    assert(watch_flush(&set, 10, -1) == 100);
    assert(!size(event));
    assert(watch_flush(&set, 110, -1) == -1);
    char buf[16] = {0};
    int fd = open(event, O_RDONLY);
    assert(read(fd, buf, sizeof buf) == 6 && !strcmp(buf, "change"));
    close(fd);
    touch(event);
    touch(node);
    watch_begin(&set, &ev, &t);
    assert(!set.head);
    touch(node);
    watch_arm(&set, &t);
    watch_drain(&set, 200);
    watch_event(&set, old, IN_CLOSE_WRITE, 200);
    watch_flush(&set, 400, -1);
    assert(!size(event));
    watch_event(&set, -1, IN_Q_OVERFLOW, 500);
    assert(set.overflow);
    watch_flush(&set, 600, -1);
    assert(size(event) == 6);
    touch(event);
    touch(node);
    assert(!rename(node, "dev/old"));
    touch(node);
    watch_drain(&set, 700);
    watch_flush(&set, 900, -1);
    assert(!size(event) && !set.head);
    watch_begin(&set, &ev, &t);
    watch_arm(&set, &t);
    assert(set.head);
    touch(node);
    assert(!rename("sys/devices/loop1", "sys/devices/old"));
    assert(!mkdir("sys/devices/loop1", 0700));
    touch(event);
    watch_drain(&set, 1000);
    watch_flush(&set, 1200, -1);
    assert(!size(event) && !size("sys/devices/old/uevent") && !set.head);
    watch_begin(&set, &ev, &t);
    watch_arm(&set, &t);
    assert(set.head);
    touch(node);
    uevent_set(&ev, "ACTION", "remove");
    watch_begin(&set, &ev, &t);
    watch_arm(&set, &t);
    watch_drain(&set, 1300);
    watch_flush(&set, 1500, -1);
    assert(!set.head && !size(event));
    uevent_set(&ev, "ACTION", "add");
    watch_begin(&set, &ev, &t);
    watch_arm(&set, &t);
    touch(node);
    assert(!mkdir("sys/devices/loop2", 0700));
    assert(!symlink("../../devices/loop2", "sys/dev/block/7:2"));
    touch("dev/loop2");
    touch("sys/devices/loop2/uevent");
    uevent_set(&ev, "DEVPATH", "/devices/loop2");
    uevent_set(&ev, "DEVNAME", "loop2");
    uevent_set(&ev, "MINOR", "2");
    watch_begin(&set, &ev, &t);
    set.high = INT_MAX;
    watch_arm(&set, &t);
    assert(set.head && set.head->next);
    watch_drain(&set, 1600);
    watch_flush(&set, 1800, -1);
    assert(!size("sys/devices/loop2/uevent"));
    touch("dev/loop2");
    watch_drain(&set, 2000);
    watch_flush(&set, 2200, -1);
    assert(size("sys/devices/loop2/uevent") == 6 && !size(event));
    assert(!unlink("sys/dev/block/7:1"));
    assert(!symlink("../../devices/loop2", "sys/dev/block/7:1"));
    touch(node);
    watch_drain(&set, 2400);
    watch_flush(&set, 2600, -1);
    assert(!size(event) && set.head && !set.head->next);
    watch_close(&set);
    watch_init(&set, "dev", "sys");
    FILE *cold = fopen("sys/devices/loop2/uevent", "w");
    assert(cold && fputs("MAJOR=7\nMINOR=2\nDEVNAME=loop2\nSUBSYSTEM=block\n", cold) >= 0 && !fclose(cold));
    assert(!uevent_from_sysfs("sys", "sys/devices/loop2", &ev));
    assert(!dev_ctx_init(&ctx, &ev, "sys"));
    assert(ruleset_parse_line("ACTION==\"add\", KERNEL==\"loop*\", OPTIONS+=\"watch\"", &rule) == 3);
    assert(!ruleset_append(&rs, &rule));
    watch_begin(&set, &ev, &t);
    assert(!ruleset_apply(&rs, &ctx) && ctx.watch);
    watch_arm(&set, &t);
    assert(set.head);
    ruleset_free(&rs);
    uevent_set(&ev, "DISKSEQ", "123");
    uevent_set(&ev, "DEVTYPE", "disk");
    const char *seq = "sys/devices/loop2/diskseq";
    FILE *f = fopen(seq, "w");
    assert(f && fputs("123\n", f) >= 0 && !fclose(f));
    watch_begin(&set, &ev, &t);
    watch_arm(&set, &t);
    assert(set.head);
    touch("sys/devices/loop2/uevent");
    touch("dev/loop2");
    f = fopen(seq, "w");
    assert(f && fputs("124\n", f) >= 0 && !fclose(f));
    watch_drain(&set, 2800);
    watch_flush(&set, 3000, -1);
    assert(!size("sys/devices/loop2/uevent") && !set.head);
    watch_close(&set);
    unlink(seq);
    unlink("dev/loop2"); unlink("sys/devices/loop2/uevent"); unlink("sys/dev/block/7:2");
    rmdir("sys/devices/loop2");
    unlink(node); unlink("dev/old"); unlink(event); unlink("sys/devices/old/uevent");
    unlink("sys/dev/block/7:1");
    rmdir("sys/devices/loop1"); rmdir("sys/devices/old"); rmdir("sys/devices");
    rmdir("sys/dev/block"); rmdir("sys/dev"); rmdir("sys"); rmdir("dev");
    assert(!chdir("/") && !rmdir(dir));
    puts("test_udev_watch: ok");
}
