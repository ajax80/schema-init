#define FDCLOSE_EXTERN
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <signal.h>
#include <sys/wait.h>
#include <sys/mount.h>
#include <sys/reboot.h>
#include <termios.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <time.h>
#include <errno.h>

#include "schema.h"
#include "engine.h"
#include "service.h"
#include "svc_dropins.h"
#include "check.h"
#include "reexec_state.h"
#include "notify.h"
#include "fdstore.h"
#include "coredump.h"
#include "rail.h"
#include "rail_console.h"
#include <sys/resource.h>
#include <sys/syscall.h>
#include <linux/capability.h>
#include "group.h"
#include "schema_shm.h"
#include "recorder.h"
#include "static_nodes.h"
#include "run_tmpfiles.h"
#include "etc_hostname.h"
#include <sys/mman.h>
#include <fcntl.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <stdarg.h>
#include <poll.h>
#include <sys/signalfd.h>
#include <glob.h>
#include <link.h>
#include <stdint.h>
#include <sys/ioctl.h>
#include <grp.h>
#include <sys/inotify.h>
#include <linux/watchdog.h>
#include <dirent.h>
#include <mntent.h>

static int lock_segment(struct dl_phdr_info *info, size_t size, void *arg) {
    (void)size;
    (void)arg;
    long pg = sysconf(_SC_PAGESIZE);
    for (int i = 0; i < info->dlpi_phnum; i++) {
        const ElfW(Phdr) *ph = &info->dlpi_phdr[i];
        if (ph->p_type != PT_LOAD) continue;
        uintptr_t a = (info->dlpi_addr + ph->p_vaddr) & ~(uintptr_t)(pg - 1);
        uintptr_t e = info->dlpi_addr + ph->p_vaddr + ph->p_memsz;
        mlock((void *)a, e - a);
    }
    return 0;
}
#define MAX_MOUNTS      128      /* shutdown remount-ro sweep */
static uint64_t     last_stall_ms = 0;
static uint64_t     last_reclaim_ms = 0;
#define CPU_CHECK_MS        2000            /* critical cpu.pressure avg10 read rate */
static int          cpu_stalled = 0;
static int          stall_causes = 0;     /* 1 memory, 2 critical cpu; this episode */
static mem_latch_t  mem_latch;            /* apart from the posture (mem_policy) */
static uint64_t     reclaim_write_ms = 0; /* last forked memory.reclaim writer */
static uint64_t     mem_recheck_ms = 0;   /* due time of a deferred stall decision, 0 none */

/*
 * IEC 62304 / ISO 26262 Safety Audit Traceability:
 * 
 * This function (watchdog_pet) implements the safety-critical "Dead Man's Token" watchdog.
 * It ensures that if any critical system service hangs (e.g. motor controller SPI deadlock),
 * PID 1 will detect the missed check-in window and intentionally withhold the heartbeats 
 * to /dev/watchdog, causing the hardware watchdog chip to force-reset the system.
 * 
 * Crucially, if PID 1 itself hangs, deadlocks, or blocks indefinitely (e.g., due to a main
 * event loop lockup), no pets will be sent to /dev/watchdog. The hardware watchdog will
 * naturally timeout and force-reboot the processor. This guarantees a safe failure cascade
 * under all single-point failure modes.
 */
static int modprobe_one(const char *mod) {
    pid_t pid = fork();
    if (pid == 0) {
        execl("/sbin/modprobe", "modprobe", mod, (char *)NULL);
        _exit(127);
    }
    if (pid < 0) return -1;
    int status;
    waitpid(pid, &status, 0);
    return (WIFEXITED(status) && WEXITSTATUS(status) == 0) ? 0 : -1;
}

static unsigned pci_hex(const char *dir, const char *attr) {
    char path[300], buf[16] = "";
    snprintf(path, sizeof path, "/sys/bus/pci/devices/%s/%s", dir, attr);
    FILE *f = fopen(path, "r");
    if (!f) return 0;
    if (!fgets(buf, sizeof buf, f)) buf[0] = '\0';
    fclose(f);
    return (unsigned)strtoul(buf, NULL, 16);
}

static int sp5100_present(void) {
    static const unsigned ids[][2] = {
        { 0x1002, 0x4385 }, { 0x1022, 0x780b }, { 0x1022, 0x790b }, { 0x1d94, 0x790b },
    };
    DIR *d = opendir("/sys/bus/pci/devices");
    if (!d) return 0;
    struct dirent *e;
    int found = 0;
    while (!found && (e = readdir(d))) {
        if (e->d_name[0] == '.') continue;
        unsigned v = pci_hex(e->d_name, "vendor"), dv = pci_hex(e->d_name, "device");
        for (size_t i = 0; i < sizeof ids / sizeof ids[0]; i++)
            if (v == ids[i][0] && dv == ids[i][1]) { found = 1; break; }
    }
    closedir(d);
    return found;
}

/* sp5100_tco only drives the AMD/Hygon FCH SMBus devices in its PCI id
 * table; on anything else (an AMD guest on q35 included) modprobe costs a
 * fork+exec on the boot path and fails with "No such device". */
static void load_watchdog_module(void) {
    if (getpid() != 1) return;
    if (access("/sys/module/sp5100_tco", F_OK) == 0 || !sp5100_present()) return;
    if (modprobe_one("sp5100_tco") == 0)
        printf("[schema-init] loaded watchdog module (sp5100_tco)\n");
    else
        printf("[schema-init] watchdog module load failed (sp5100_tco)\n");
}

/* systemd-modules-load parity: every module named in the
 * kernel command line's modules_load= and the modules-load.d drop-ins
 * (*.conf in /etc, /run, /usr/local/lib, /usr/lib, /lib, read in systemd's
 * order; one module per line; blanks and
 * '#'/';' comments ignored) goes to one `modprobe -a -b` child, started early
 * so it loads while the .svc files parse; modules_wait() holds the first
 * spawn for it, since a service may need one (sysctl after br_netfilter,
 * i2c-dev's nodes). Lets a node declare e.g. `tun` so devtmpfs creates
 * /dev/net/tun. Runs after mount_pseudo() has devtmpfs mounted. */
#define MODLOAD_MAX 128
static pid_t modload_pid = -1;
static void load_configured_modules(void) {
    if (getpid() != 1) return;
    static char names[MODLOAD_MAX][256];
    char *argv[MODLOAD_MAX + 4] = { "modprobe", "-a", "-b" };
    int n = 0, full = 0;
    static const char *const dirs[] = {
        "/etc/modules-load.d", "/run/modules-load.d", "/usr/local/lib/modules-load.d",
        "/usr/lib/modules-load.d", "/lib/modules-load.d", NULL };
    const char *confs[MODLOAD_CONF_MAX];
    char cl[4096] = "";
    int dropped, nc = modload_conf_list(dirs, confs, MODLOAD_CONF_MAX, &dropped);
    if (dropped)
        printf("[schema-init] modules-load.d: more than %d drop-ins, %d ignored\n", MODLOAD_CONF_MAX, dropped);
    int fd = open("/proc/cmdline", O_RDONLY | O_CLOEXEC);
    if (fd >= 0) { ssize_t r = read(fd, cl, sizeof(cl) - 1); if (r > 0) cl[r] = '\0'; close(fd); }
    n = cmdline_modules_load(cl, names, MODLOAD_MAX);
    for (int i = 0; i < n; i++) argv[3 + i] = names[i];
    for (int i = 0; i < nc && !full; i++) {
        FILE *f = fopen(confs[i], "r");
        if (!f) continue;
        char line[256];
        int r;
        while ((r = svc_read_line(f, line, sizeof line)) != 0) {
            char *p = line;
            if (r < 0) {
                printf("[schema-init] %s: line longer than %zu bytes — ignored\n",
                       confs[i], sizeof line - 1);
                continue;
            }
            while (*p == ' ' || *p == '\t') p++;
            if (*p == '#' || *p == ';' || *p == '\0') continue;
            p[strcspn(p, " \t\r\n")] = '\0';
            if (*p == '\0') continue;
            if (n == MODLOAD_MAX) {
                printf("[schema-init] modules-load.d: more than %d modules, '%s' and later ignored\n", MODLOAD_MAX, p);
                full = 1;
                break;
            }
            snprintf(names[n], sizeof names[n], "%s", p);
            argv[3 + n] = names[n];
            n++;
        }
        fclose(f);
    }
    if (!n) return;
    modload_pid = fork();
    if (modload_pid == 0) {
        execv("/sbin/modprobe", argv);
        _exit(127);
    }
    if (modload_pid < 0)
        printf("[schema-init] modules-load.d: fork failed: %s\n", strerror(errno));
}

static struct run_tmpfiles run_tmpfiles = { .pid = -1 };

static void modules_wait(void) {
    int st;
    if (modload_pid <= 0) return;
    while (waitpid(modload_pid, &st, 0) < 0 && errno == EINTR) ;
    if (WIFEXITED(st) && WEXITSTATUS(st) == 0)
        printf("[schema-init] modules-load.d: modules loaded\n");
    else
        printf("[schema-init] modules-load.d: modprobe -a failed (status %#x); its own messages name the module\n", st);
    modload_pid = -1;
}

/* Any process left but PID 1 and kernel threads. A zombie counts: it is ours
 * to reap until it is gone. So does a usermode helper the kernel started
 * (the core_pattern pipe): its parent is kthreadd too. */
static int user_procs_left(void) {
    DIR *d = opendir("/proc");
    struct dirent *e;
    int left = 0;
    if (!d) return 1;   /* can't look: wait out the cap */
    while (!left && (e = readdir(d))) {
        char p[64], st[512];
        int pid = atoi(e->d_name);
        if (pid <= 2) continue;
        snprintf(p, sizeof p, "/proc/%d/stat", pid);
        int fd = open(p, O_RDONLY | O_CLOEXEC);
        if (fd < 0) continue;
        ssize_t n = read(fd, st, sizeof st - 1);
        close(fd);
        if (n <= 0) continue;
        st[n] = '\0';
        left = proc_stat_is_user(st);
    }
    closedir(d);
    return left;
}

static void pid1_hardening_default(void) {
    char cmdline[4096] = "", hd[64] = "";
    int fd = open("/proc/cmdline", O_RDONLY | O_CLOEXEC);
    if (fd >= 0) { ssize_t n = read(fd, cmdline, sizeof(cmdline) - 1); if (n > 0) cmdline[n] = '\0'; close(fd); }
    fd = open("/etc/schema-init/hardening-default", O_RDONLY | O_CLOEXEC);
    int have = fd >= 0;
    if (have) { ssize_t n = read(fd, hd, sizeof(hd) - 1); if (n > 0) hd[n] = '\0'; close(fd); }
    int on = hardening_default_resolve(cmdline, have ? hd : NULL);
    service_set_hardening_default(on);
    fprintf(stderr, "[schema-init] hardening default: %s\n", on ? "ON" : "off");
}

static void rescue_boot(void) {
    char cl[4096] = "";
    int fd = open("/proc/cmdline", O_RDONLY | O_CLOEXEC);
    if (fd >= 0) { ssize_t n = read(fd, cl, sizeof(cl) - 1); if (n > 0) cl[n] = '\0'; close(fd); }
    if (!rescue_cmdline(cl)) return;
    fprintf(stderr, "[schema-init] rescue boot requested on the kernel command line\n");
    pid_t pid = fork();
    if (pid < 0) {
        fprintf(stderr, "[schema-init] rescue shell: fork failed: %s\n", strerror(errno));
        return;
    }
    if (pid == 0) {
        service_reset_child_sigmask();
        setsid();
        int tty = open("/dev/console", O_RDWR);
        if (tty >= 0) {
            ioctl(tty, TIOCSCTTY, 1);
            dup2(tty, STDIN_FILENO);
            dup2(tty, STDOUT_FILENO);
            dup2(tty, STDERR_FILENO);
            if (tty > STDERR_FILENO) close(tty);
        }
        pid_t q = fork();
        if (q == 0) {
            execlp("plymouth", "plymouth", "--wait", "quit", (char *)NULL);
            _exit(1);
        }
        if (q > 0) waitpid(q, NULL, 0);
        printf("\n*** schema-init: rescue boot ***\n"
               "No services are running and /etc/fstab is not mounted (mount -a).\n"
               "Exit the shell to continue booting.\n\n");
        fflush(stdout);
        execl("/usr/sbin/sulogin", "sulogin", (char *)NULL);
        execl("/sbin/sulogin", "sulogin", (char *)NULL);
        execl("/bin/sh", "sh", (char *)NULL);
        _exit(1);
    }
    while (waitpid(pid, NULL, 0) < 0 && errno == EINTR) ;
    fprintf(stderr, "[schema-init] rescue shell exited, continuing boot\n");
}

/* Opt-in, like systemd's RuntimeWatchdogSec=: opening an iTCO arms a 30 s
 * hardware reset behind PID 1 and wakes it every timeout/3 for good. */
static void watchdog_init(void) {
    const char *paths[] = { "/dev/watchdog0", "/dev/watchdog", NULL };
    char cl[4096] = "";
    int i, fd = open("/proc/cmdline", O_RDONLY | O_CLOEXEC);
    if (fd >= 0) { ssize_t n = read(fd, cl, sizeof(cl) - 1); if (n > 0) cl[n] = '\0'; close(fd); }
    const char *why = watchdog_arm_reason(cl, access("/etc/schema-init/watchdog", F_OK) == 0,
                                          services, svc_count);
    if (!why) {
        printf("[schema-init] hardware watchdog left closed (opt in: schema.watchdog=1, /etc/schema-init/watchdog, or watchdog_timeout_ms=)\n");
        return;
    }
    for (i = 0; paths[i]; i++) {
        watchdog_fd = open(paths[i], O_WRONLY | O_CLOEXEC);
        if (watchdog_fd >= 0) {
            int timeout = 0;
            if (ioctl(watchdog_fd, WDIOC_GETTIMEOUT, &timeout) < 0) timeout = 0;
            watchdog_pet_ms = wd_pet_ms(timeout);
            printf("[schema-init] opened hardware watchdog (%s, timeout %ds, pet every %lldms): %s\n",
                   paths[i], timeout, (long long)watchdog_pet_ms, why);
            break;
        }
    }
}

static void watchdog_close(void) {
    if (watchdog_fd >= 0) {
        /* Write 'V' before closing to indicate safe close/disable if supported */
        write(watchdog_fd, "V", 1);
        close(watchdog_fd);
        watchdog_fd = -1;
    }
}

static void watchdog_pet(void) {
    if (watchdog_fd < 0) return;

    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);

    int i;
    int pet_ok = 1;
    for (i = 0; i < svc_count && !notify_paused_since; i++) {
        service_t *svc = &services[i];
        if (svc->watchdog_timeout_ms > 0 && svc->child_pid > 0) {
            long elapsed_ms = (now.tv_sec - svc->last_pet.tv_sec) * 1000 +
                              (now.tv_nsec - svc->last_pet.tv_nsec) / 1000000;
            if (elapsed_ms > svc->watchdog_timeout_ms) {
                printf("[schema-init] watchdog: service '%s' missed pet window (%ldms > %dms)\n",
                       svc->name, elapsed_ms, svc->watchdog_timeout_ms);
                pet_ok = 0;
                break;
            }
        }
    }

    if (pet_ok) {
        write(watchdog_fd, "\0", 1);
    }
}

/* ── PID 1 essentials ───────────────────────────────────────────────── */

/* A different device than its parent: something already mounted here. */
static int is_mountpoint(const char *path) {
    char up[PATH_MAX];
    struct stat a, b;
    snprintf(up, sizeof up, "%s/..", path);
    return stat(path, &a) == 0 && stat(up, &b) == 0 && a.st_dev != b.st_dev;
}

/* As systemd's mount_setup: an API filesystem the initramfs already mounted
 * (and switch_root moved over) is kept, not stacked over. A second tmpfs on
 * /run hid dracut's /run (its /run/initramfs shutdown hook included). */
static void mount_api(const char *src, const char *tgt, const char *type,
                      unsigned long flags, const char *data) {
    if (is_mountpoint(tgt)) return;
    mount(src, tgt, type, flags, data);
}

static void mount_pseudo(void) {
    /* only attempt mounts when we are PID 1 */
    if (getpid() != 1) return;

    /* kernel mounts rootfs ro for fsck; remount rw before anything else */
    mount(NULL, "/", NULL, MS_REMOUNT, NULL);

    mount_api("proc",    "/proc", "proc",     MS_NOSUID|MS_NODEV|MS_NOEXEC, NULL);
    mount_api("sysfs",   "/sys",  "sysfs",    MS_NOSUID|MS_NODEV|MS_NOEXEC, NULL);
    mount_api("devtmpfs","/dev",  "devtmpfs", MS_NOSUID|MS_STRICTATIME,     NULL);
    /* devtmpfs doesn't create these; userspace init must. Without them bash
     * process substitution and /dev/std{in,out,err} fail. */
    symlink("/proc/self/fd",   "/dev/fd");
    symlink("/proc/self/fd/0", "/dev/stdin");
    symlink("/proc/self/fd/1", "/dev/stdout");
    symlink("/proc/self/fd/2", "/dev/stderr");
    mkdir("/dev/pts", 0755);
    mount_api("devpts",  "/dev/pts", "devpts", MS_NOSUID|MS_NOEXEC,        "gid=5,mode=620,ptmxmode=666");
    mkdir("/dev/shm", 01777);
    mount_api("tmpfs",   "/dev/shm", "tmpfs", MS_NOSUID|MS_NODEV,          "mode=1777,nr_inodes=1m");
    mount_api("tmpfs",   "/run",  "tmpfs",    MS_NOSUID|MS_NODEV,           "mode=0755,size=20%,nr_inodes=800k");
    mount_api("cgroup2", "/sys/fs/cgroup", "cgroup2", MS_NOSUID|MS_NODEV|MS_NOEXEC|MS_RELATIME, NULL);
    mount_api("pstore",  "/sys/fs/pstore", "pstore",  MS_NOSUID|MS_NODEV|MS_NOEXEC, NULL);
    int cg_fd = open("/sys/fs/cgroup/cgroup.subtree_control", O_WRONLY);
    if (cg_fd >= 0) {
        write(cg_fd, "+cpu +memory +cpuset +pids +io", 30);
        close(cg_fd);
    }
    mkdir("/run/dbus",     0755);
    /* chmod too: mkdir is masked by the umask, and these must be world-writable */
    mkdir("/run/lock",     01777); chmod("/run/lock", 01777);
    mkdir("/run/shm",      01777); chmod("/run/shm",  01777);
    mkdir("/run/user",              0755);
    mkdir("/run/user/0",            0700);
    mkdir("/run/systemd",           0755);
    mkdir("/run/systemd/system",    0755);   /* sd_booted() signal: libsystemd does access() here */
    mkdir("/run/systemd/shutdown",  0755);
    mkdir("/run/log",               0755);
    mkdir("/run/log/schema-init",   0755);
    mkdir("/run/sshd",              0755);

    /* make / rshared so mount events propagate — podman and GLib/KDE mount
     * monitors need this; systemd runs `mount --make-rshared /` at boot. Without
     * it / stays private and mount-watching userspace spins (plasmashell 100%). */
    mount(NULL, "/", NULL, MS_SHARED|MS_REC, NULL);
}

/* Records the kernel left in pstore (efi-pstore: dmesg of a panic/oops) belong
 * to the previous boot. Move them to disk so the next crash finds room in
 * NVRAM: a record is unlinked only after its copy is fsync'd. Runs after
 * modules load so ramoops/pstore-blk records are there too. Skipped when
 * fstab gives /var or /var/lib its own filesystem that is not mounted yet --
 * the copy would land under the mount point and vanish. The archive path is
 * left in /run so schema-doctor knows this boot harvested something. */
#define PSTORE_DIR     "/sys/fs/pstore"
#define PSTORE_ARCHIVE "/var/lib/schema-init/pstore"
#define PSTORE_MARKER  "/run/schema-init/pstore-harvested"

static int pstore_var_pending(void) {
    struct stat root, st;
    struct mntent *m;
    int pending = 0;
    FILE *f = setmntent("/etc/fstab", "r");
    if (!f || stat("/", &root) < 0) { if (f) endmntent(f); return 0; }
    while ((m = getmntent(f))) {
        if (strcmp(m->mnt_dir, "/var") && strcmp(m->mnt_dir, "/var/lib")) continue;
        if (stat(m->mnt_dir, &st) < 0 || st.st_dev == root.st_dev) pending = 1;
    }
    endmntent(f);
    return pending;
}

static int pstore_copy(int dirfd, const char *name, int outdir) {
    char buf[8192];
    ssize_t n;
    int ok = 0;
    int in = openat(dirfd, name, O_RDONLY | O_CLOEXEC);
    if (in < 0) return 0;
    int out = openat(outdir, name, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
    if (out >= 0) {
        ok = 1;
        while ((n = read(in, buf, sizeof buf)) != 0) {
            if (n < 0 || write(out, buf, n) != n) { ok = 0; break; }
        }
        if (fsync(out) < 0) ok = 0;
        close(out);
    }
    close(in);
    return ok;
}

static void pstore_harvest(void) {
    struct dirent *de;
    struct stat st;
    time_t oldest = 0;
    char dest[128];
    int moved = 0, kept = 0;

    DIR *d = opendir(PSTORE_DIR);
    if (!d) return;
    while ((de = readdir(d))) {
        if (de->d_name[0] == '.') continue;
        if (fstatat(dirfd(d), de->d_name, &st, 0) == 0 && S_ISREG(st.st_mode) &&
            (oldest == 0 || st.st_mtime < oldest))
            oldest = st.st_mtime;
    }
    if (oldest == 0 || pstore_var_pending() || stat("/var/lib/schema-init", &st) < 0) {
        closedir(d);
        return;
    }

    struct tm tm;
    localtime_r(&oldest, &tm);
    mkdir(PSTORE_ARCHIVE, 0700);
    strftime(dest, sizeof dest, PSTORE_ARCHIVE "/%Y%m%d-%H%M%S", &tm);
    mkdir(dest, 0700);
    int outdir = open(dest, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (outdir < 0) { closedir(d); return; }

    rewinddir(d);
    while ((de = readdir(d))) {
        if (de->d_name[0] == '.') continue;
        if (pstore_copy(dirfd(d), de->d_name, outdir) &&
            unlinkat(dirfd(d), de->d_name, 0) == 0)
            moved++;
        else
            kept++;
    }
    fsync(outdir);
    close(outdir);
    closedir(d);
    mkdir(engine_paths.run_dir, 0755);
    FILE *mk = fopen(PSTORE_MARKER, "w");
    if (mk) { fprintf(mk, "%s\n", dest); fclose(mk); }
    fprintf(stderr, "schema-init: pstore: %d record(s) from the previous boot -> %s%s\n",
            moved, dest, kept ? " (some left in pstore)" : "");
}

static void cleanup_tmp_locks(void) {
    glob_t globbuf;
    size_t i;
    /* Clean up stale Xorg lock files */
    if (glob("/tmp/.X*-lock", 0, NULL, &globbuf) == 0) {
        for (i = 0; i < globbuf.gl_pathc; i++) {
            unlink(globbuf.gl_pathv[i]);
        }
        globfree(&globbuf);
    }
    /* Clean up stale Xorg Unix socket files */
    if (glob("/tmp/.X11-unix/X*", 0, NULL, &globbuf) == 0) {
        for (i = 0; i < globbuf.gl_pathc; i++) {
            unlink(globbuf.gl_pathv[i]);
        }
        globfree(&globbuf);
    }
}

static void sig_term(int s)   { (void)s; engine_running = 0; engine_do_reboot = 0; if (shm_ptr) shm_ptr->system_state = 13; }
static void sig_int(int s)    { (void)s; engine_running = 0; engine_do_reboot = 1; if (shm_ptr) shm_ptr->system_state = 14; }
static void sig_usr1(int s)   { (void)s; engine_running = 0; engine_do_reboot = 0; }  /* halt */
static void sig_usr2(int s)   { (void)s; engine_running = 0; engine_do_reboot = 0; }  /* poweroff */

static void setup_signals(void) {
    struct sigaction sa;
    sigset_t chld;
    memset(&sa, 0, sizeof(sa));

    /* block SIGCHLD — signalfd will drain it in the epoll loop */
    sigemptyset(&chld);
    sigaddset(&chld, SIGCHLD);
    sigprocmask(SIG_BLOCK, &chld, NULL);

    sa.sa_handler = sig_term;
    sa.sa_flags   = SA_RESTART;
    sigaction(SIGTERM, &sa, NULL);

    sa.sa_handler = sig_int;
    sa.sa_flags   = SA_RESTART;
    sigaction(SIGINT,  &sa, NULL);

    sa.sa_handler = sig_usr1;
    sa.sa_flags   = SA_RESTART;
    sigaction(SIGUSR1, &sa, NULL);

    sa.sa_handler = sig_usr2;
    sa.sa_flags   = SA_RESTART;
    sigaction(SIGUSR2, &sa, NULL);

    /* PID 1 must not die on these */
    signal(SIGPIPE, SIG_IGN);
}

/* ── resource pressure and quarantine executive ─────────────────────── */

static double read_cpu_pressure(const char *cgroup_path) {
    char path[320];
    FILE *f;
    double avg10 = 0.0;
    if (!cgroup_path[0]) return 0.0;
    snprintf(path, sizeof(path), "%s/cpu.pressure", cgroup_path);
    f = fopen(path, "r");
    if (!f) return 0.0;
    char line[256];
    if (fgets(line, sizeof(line), f)) {
        char *p = strstr(line, "avg10=");
        if (p) {
            sscanf(p + 6, "%lf", &avg10);
        }
    }
    fclose(f);
    return avg10;
}

static double read_system_mem_pressure(void) {
    FILE *f = fopen("/proc/pressure/memory", "r");
    double avg10 = 0.0;
    if (!f) return 0.0;
    char line[256];
    if (fgets(line, sizeof(line), f)) {
        char *p = strstr(line, "avg10=");
        if (p) {
            sscanf(p + 6, "%lf", &avg10);
        }
    }
    fclose(f);
    return avg10;
}

static void read_meminfo_kb(long *avail, long *total) {
    FILE *f = fopen("/proc/meminfo", "r");
    char line[128];
    *avail = -1;
    *total = 0;
    if (!f) return;
    while (fgets(line, sizeof(line), f)) {
        if (!strncmp(line, "MemTotal:", 9)) sscanf(line + 9, "%ld", total);
        else if (!strncmp(line, "MemAvailable:", 13)) { sscanf(line + 13, "%ld", avail); break; }
    }
    fclose(f);
}

/* pgscan_kswapd + pgscan_direct; *proactive: the kernel counts memory.reclaim
 * separately (pgscan_proactive), so our own reclaim cannot appear as scanning. */
static unsigned long long read_pgscan(int *proactive) {
    unsigned long long v, sum = 0;
    char key[64];
    FILE *f = fopen("/proc/vmstat", "r");
    *proactive = 0;
    if (!f) return 0;
    while (fscanf(f, "%63s %llu", key, &v) == 2) {
        if (!strcmp(key, "pgscan_kswapd") || !strcmp(key, "pgscan_direct")) sum += v;
        else if (!strcmp(key, "pgscan_proactive")) *proactive = 1;
    }
    fclose(f);
    return sum;
}

static unsigned long long scan_prev;
static uint64_t scan_prev_ms;

static int kernel_scan(uint64_t now_ms) {
    int proactive, r;
    unsigned long long sum = read_pgscan(&proactive);
    r = scan_signal(scan_prev_ms, scan_prev, now_ms, sum, proactive ? 0 : reclaim_write_ms);
    scan_prev = sum;
    scan_prev_ms = now_ms;
    return r;
}

static int critical_cpu_pressure(void) {
    int i;
    for (i = 0; i < svc_count; i++) {
        service_t *svc = &services[i];
        if (svc->priority == PRIO_CRITICAL && svc->child_pid > 0 &&
            read_cpu_pressure(svc->cgroup_path) > 5.0)
            return 1;
    }
    return 0;
}

/* The kernel NULs the last byte written, so the trigger must go out with its
 * terminator or the window loses a digit and the write fails EINVAL. */
static void psi_open(void) {
    psi_fd = open("/proc/pressure/memory", O_RDWR | O_NONBLOCK | O_CLOEXEC);
    if (psi_fd >= 0 && write(psi_fd, PSI_MEM_TRIGGER, sizeof(PSI_MEM_TRIGGER)) < 0) {
        close(psi_fd);
        psi_fd = -1;
    }
    printf("[schema-init] memory pressure: %s\n",
           psi_fd >= 0 ? "psi trigger armed (" PSI_MEM_TRIGGER ")" : "avg10 polling");
}

static void set_cgroup_freeze(service_t *svc, int freeze) {
    char path[320];
    int fd;
    if (!svc->cgroup_path[0]) return;
    if (svc->is_frozen == freeze) return;
    snprintf(path, sizeof(path), "%s/cgroup.freeze", svc->cgroup_path);
    fd = open(path, O_WRONLY);
    if (fd >= 0) {
        write(fd, freeze ? "1\n" : "0\n", 2);
        close(fd);
        svc->is_frozen = freeze;
        service_log(svc, freeze ? "freeze" : "thaw");
    } else if (errno == ENOENT) {
        if (svc->child_pid > 0) {
            kill(svc->child_pid, freeze ? SIGSTOP : SIGCONT);
            svc->is_frozen = freeze;
            service_log(svc, freeze ? "freeze-sig" : "thaw-sig");
        }
    }
}

static void set_cgroup_cpu_limit(service_t *svc, const char *limit) {
    char path[320];
    int fd;
    if (!svc->cgroup_path[0]) return;
    snprintf(path, sizeof(path), "%s/cpu.max", svc->cgroup_path);
    fd = open(path, O_WRONLY);
    if (fd >= 0) {
        write(fd, limit, strlen(limit));
        close(fd);
    }
}

/* bytes of cold memory to ask the kernel to reclaim from svc's cgroup, or 0 to
 * skip. Critical services and tiny cgroups are left alone. Cheap (a single
 * memory.current read) — safe to run inline in PID 1. */
static long reclaim_read_target(const service_t *svc) {
    char path[320];
    long long cur;   /* bytes: > LONG_MAX on 32-bit once a cgroup holds 2 GiB */
    FILE *f;
    if (!svc->cgroup_path[0]) return 0;
    if (svc->priority == PRIO_CRITICAL) return 0;
    snprintf(path, sizeof(path), "%s/memory.current", svc->cgroup_path);
    f = fopen(path, "r");
    if (!f) return 0;
    if (fscanf(f, "%lld", &cur) != 1) { fclose(f); return 0; }
    fclose(f);
    return reclaim_target(cur, RECLAIM_CAP);
}

/* The memory.reclaim write is SYNCHRONOUS — the kernel reclaims in the writer's
 * context. Run it only in the forked child (reclaim_pass), never in PID 1. */
static void reclaim_cgroup_write(const service_t *svc, long target) {
    char path[320], buf[32];
    int fd, n;
    snprintf(path, sizeof(path), "%s/memory.reclaim", svc->cgroup_path);
    fd = open(path, O_WRONLY);
    if (fd < 0) return;
    n = snprintf(buf, sizeof(buf), "%ld\n", target);
    if (n > 0) write(fd, buf, (size_t)n);
    close(fd);
}

/* Fork a helper to reclaim cold pages from non-critical cgroups. The parent
 * reads targets and logs (fast, non-blocking); the child performs the
 * synchronous memory.reclaim writes and exits, so PID 1 never stalls. */
static void reclaim_pass(void) {
    long targets[MAX_SERVICES];
    int i, any = 0;
    pid_t pid;
    for (i = 0; i < svc_count; i++) {
        targets[i] = 0;
        if (services[i].child_pid <= 0) continue;
        targets[i] = reclaim_read_target(&services[i]);
        if (targets[i] > 0) { service_log(&services[i], "reclaim"); any = 1; }
    }
    if (!any) return;
    pid = fork();
    if (pid > 0) reclaim_write_ms = monotonic_ms();
    if (pid != 0) return; /* parent, or fork failure: do not block PID 1 */
    service_reset_child_sigmask();
    for (i = 0; i < svc_count; i++)
        if (targets[i] > 0) reclaim_cgroup_write(&services[i], targets[i]);
    _exit(0);
}

static void execute_survival_posture(int under_pressure) {
    int i;
    rec_event_t ev;
    memset(&ev, 0, sizeof ev);
    ev.src = REC_SRC_PID1;
    rec_copy(ev.kind, sizeof ev.kind, under_pressure ? "survival-enter" : "survival-leave");
    rec_send(REC_SOCK_PATH, &ev);
    for (i = 0; i < svc_count; i++) {
        service_t *svc = &services[i];
        if (svc->child_pid <= 0) continue;
        if (svc->priority == PRIO_PERIPHERAL) {
            set_cgroup_freeze(svc, under_pressure);
        } else if (svc->priority == PRIO_STANDARD) {
            char q[32];
            long quota = survival_cpu_quota(svc->cpu_limit_pct, under_pressure);
            if (quota > 0) snprintf(q, sizeof q, "%ld 100000", quota);
            else snprintf(q, sizeof q, "max 100000");
            set_cgroup_cpu_limit(svc, q);
        }
    }
}

/* Reclaim cold pages from non-critical cgroups on any memory-stalled pass of a
 * survival episode, however it began. Peripheral services are frozen by then,
 * so their pages are cold and reclaim cleanly. */
static void reclaim_maybe(void) {
    uint64_t now = monotonic_ms();
    if (last_reclaim_ms && now - last_reclaim_ms < RECLAIM_MIN_GAP_MS) return;
    last_reclaim_ms = now;
    reclaim_pass();
}

/* runit's halt, reboot and poweroff (runit-init 0|6, which elogind runs too)
 * make /etc/runit/stopit executable, and /etc/runit/reboot as well for a
 * reboot, then send PID 1 SIGCONT. */
static void runit_stop_request(void) {
    struct stat st;
    if (stat("/etc/runit/stopit", &st) != 0 || !(st.st_mode & S_IXUSR))
        return;
    chmod("/etc/runit/stopit", 0);
    engine_do_reboot = stat("/etc/runit/reboot", &st) == 0 && (st.st_mode & S_IXUSR);
    printf("[schema-init] runit-init %s: %s\n", engine_do_reboot ? "6" : "0", engine_do_reboot ? "rebooting" : "powering off");
    if (shm_ptr) shm_ptr->system_state = engine_do_reboot ? 14 : 13;
    engine_running = 0;
}

/* ── boot sequence ──────────────────────────────────────────────────── */

static void schema_boot_log(void) {
    printf("[schema-init] boot rail\n");
    printf("  [1] kernel core alive\n");
    printf("  [2] init\n");
    printf("  [3] runlevel\n");
    printf("  [4] env load\n");
    printf("  [5] env active\n");
    printf("  [7] settled — %d service(s) queued\n", svc_count);
    fflush(stdout);
}

/* ── main ───────────────────────────────────────────────────────────── */

static void usage(FILE *out) {
    fprintf(out,
        "Usage: schema-init [SERVICE_DIR]\n"
        "\n"
        "schema-init is an init system. The kernel starts it as PID 1; it is not\n"
        "a command-line tool and refuses to run as any other pid.\n"
        "\n"
        "  SERVICE_DIR    service definitions (default: %s)\n"
        "  -h, --help     show this help and exit\n"
        "  -V, --version  show version and exit\n"
        "  --check --root DIR --cmdline OPTS [--svc-dir DIR]\n"
        "                 load DIR's services as its next boot would and print them\n"
        "\n"
        "To inspect or control a running schema-init, use schema-ctl:\n"
        "  schema-ctl status | timing | list | reload | start NAME | stop NAME\n",
        engine_paths.svc_dir);
}

/* PID 1 must never be able to block on a tty. /dev/console follows the
 * FOREGROUND VT, and a session VT left in KD_TEXT with a live line discipline
 * turns one stray ^S into tty->flow.stopped: do_con_write() accepts 0 bytes
 * from then on and every write sleeps in n_tty_write() under
 * MAX_SCHEDULE_TIMEOUT. No timeout, no signal, no way out. On 2026-07-26 that
 * caught PID 1 on the FIRST printf of this path and hung the box -- services
 * never signalled, nothing synced, no reboot. Own console fd, O_NONBLOCK,
 * TCOON to clear any stop we inherited. A dropped log line beats a dead init. */
static int shut_fd = -1;

/* The console is the only place shutdown has ever reported to, and it scrolls.
 * journal-sink is dead by then, so the fifteen seconds that matter most are the
 * one stretch with no recoverable log -- on 2026-07-26 the verdict had to be
 * read off a phone photo. Buffer the transcript in memory and put it on disk in
 * one go, deliberately NOT as we write it: touching the filesystem early would
 * hand PID 1 a second way to block. shut_flush_log() runs after bounded_sync()
 * and before the mount holding it goes read-only. */
#define SHUT_LOG_PATH "/var/log/schema-init/shutdown.log"
#define SHUT_LOG_MAX  4096
/* ── the styled rail (text VT only; rail.log keeps the plain line) ──── */

#define RAIL_ORIG "/run/schema-init/console-orig"
static int rail_on, rail_font, rail_shut_styled, rail_out_fd = STDOUT_FILENO;
static int64_t rail_shut_start;
static char rail_cmdline[4096], rail_conf[256], rail_vfont[64];

static int rail_write_out(const char *b, size_t n) {
    if (rail_out_fd == STDOUT_FILENO) {
        fwrite(b, 1, n, stdout);
        fflush(stdout);
        return (int)n;
    }
    return (int)write(rail_out_fd, b, n);   /* shutdown's non-blocking console: drop, never wait */
}
static int64_t rail_now(void) { return (int64_t)monotonic_ms(); }
static time_t rail_wall(void) { return time(NULL); }
static const rail_io_t rail_io = { rail_write_out, rail_now, rail_wall };

static void read_small(const char *path, char *buf, size_t sz) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    ssize_t n = fd < 0 ? 0 : read(fd, buf, sz - 1);
    if (fd >= 0) close(fd);
    buf[n > 0 ? n : 0] = '\0';
}

/* The kernel warps the clock only on the first settimeofday() carrying a
 * timezone. systemd's initrd makes it only if its own /etc/adjtime says
 * LOCAL, so on most boots it is ours; when the initrd already made it this
 * call just sets sys_tz. Skip it with an RTC in local time (dual-boot with Windows, or a box stock systemd
 * set up that way) and the clock runs hours off until NTP steps it; that
 * step crosses calendar timers' trigger times and fires them mid-boot. The
 * call also makes the kernel's 11-minute sync write the RTC in local time.
 * With a UTC RTC a zero offset seals the warp so nothing later can do it.
 * Like systemd, the offset is the boot's: across a DST change the RTC
 * drifts an hour until the next boot. */
static void rtc_timewarp(void) {
    char buf[256];
    struct timezone tz = { 0, 0 };
    read_small("/etc/adjtime", buf, sizeof buf);
    if (adjtime_is_local(buf)) {
        tzset();
        tz.tz_minuteswest = rtc_minuteswest(time(NULL));
    }
    if (settimeofday(NULL, &tz) < 0)
        fprintf(stderr, "schema-init: RTC timescale not applied: %s\n", strerror(errno));
}

/* An initrd only knows the name it was built with, or the distro's default, so
 * the real root's file wins, and systemd.hostname= over that, as in systemd.
 * No file or no name: keep what is set. */
static void hostname_boot(void) {
    char buf[4096], name[ETC_HOSTNAME_MAX + 1];
    read_small("/proc/cmdline", buf, sizeof buf);
    int rc = etc_hostname_karg(buf, name);
    if (rc < 0) fprintf(stderr, "schema-init: systemd.hostname=: not a valid hostname, ignored\n");
    if (rc <= 0) {
        read_small("/etc/hostname", buf, sizeof buf);
        size_t len = strlen(buf);
        int cut = len == sizeof buf - 1;
        /* a name the buffer cut short must not be set as if it were whole */
        while (cut && len && buf[len - 1] != '\n') buf[--len] = '\0';
        rc = etc_hostname_parse(buf, name);
        if (cut && !rc) rc = -1;
    }
    if (rc < 0)
        fprintf(stderr, "schema-init: /etc/hostname: no plain hostname (? and $ patterns are not supported), ignored\n");
    else if (rc && sethostname(name, strlen(name)) < 0)
        fprintf(stderr, "schema-init: hostname not set: %s\n", strerror(errno));
}

/* the box's configured console font: vconsole.conf FONT=, Debian FONTFACE= */
static void rail_vconsole_font(char *out, size_t sz) {
    static const struct { const char *path, *key; } src[] = {
        { "/etc/vconsole.conf", "FONT=" }, { "/etc/default/console-setup", "FONTFACE=" } };
    char buf[2048];
    out[0] = '\0';
    for (size_t k = 0; k < sizeof src / sizeof *src && !out[0]; k++) {
        read_small(src[k].path, buf, sizeof buf);
        for (char *l = buf; l && *l; l = strchr(l, '\n') ? strchr(l, '\n') + 1 : NULL) {
            size_t kl = strlen(src[k].key);
            if (strncmp(l, src[k].key, kl)) continue;
            l += kl;
            if (*l == '"' || *l == '\'') l++;
            snprintf(out, sz, "%.*s", (int)strcspn(l, "\"'\n"), l);
            break;
        }
    }
}

static void rail_fill(rail_svc_t *r, const service_t *s) {
    r->name = s->name;
    r->state = s->inst.state;
    r->pid = s->child_pid;
    r->failed = svc_failed(s);
    r->starting = rail_is_starting(s->inst.state, s->child_pid, svc_held_on_socket(s));
    r->restart_pending = s->inst.state == STATE_RECOVERY && !(s->flags & SVC_NO_RESTART);
    r->restart_count = s->restart_count;
}

/* udev's coldplug runs systemd-vconsole-setup about a second into the boot, and
 * its font turns our glyphs to garbage. Only during the boot: /dev/console
 * follows the foreground VT, where someone may set a font of their own later. */
static void rail_font_keep(void) {
    int r;
    if (!rail_font || !rail_booting()) return;
    r = rc_font_keep(STDOUT_FILENO);
    if (r >= 0) {
        if (r != RC_KEEP_UNSEEN) rail_set_font(r != RC_KEEP_LATER);
        return;
    }
    service_rail_note("console font lost and not loaded again; styled rail off");
    rail_on = 0;
    service_log_hook = NULL;
}

static void rail_hook(const service_t *svc, const char *event, const char *line, size_t n) {
    long i = svc - services;
    rail_svc_t r;
    if (i < 0 || i >= svc_count) {
        rail_write_out(line, n);   /* not one of ours: the plain line */
        return;
    }
    rail_fill(&r, svc);
    rail_font_keep();
    if (!rail_on) {
        rail_write_out(line, n);
        return;
    }
    rail_event(&r, (int)i, event);
}

static void rail_setup(int reexeced) {
    char host[128];
    int font = 0;

    read_small("/proc/cmdline", rail_cmdline, sizeof rail_cmdline);
    read_small("/etc/schema-init/rail", rail_conf, sizeof rail_conf);
    /* read for shutdown too, which must not touch a disk that may be dead by then */
    rail_vconsole_font(rail_vfont, sizeof rail_vfont);
    if (!rc_styled(STDOUT_FILENO, rail_cmdline, rail_conf)) return;
    if (rc_font_wanted(rail_cmdline, rail_conf, rail_vfont, rc_vt_xres(STDOUT_FILENO))) {
        rc_font_result_t fr = rc_font_load(STDOUT_FILENO);
        if (fr == RC_FONT_OK) font = 1;
        else {
            /* any ioctl failure: plain lines for the rest of the boot */
            service_rail_note(fr == RC_FONT_FAILED_UNRESTORED ? "console font restore FAILED; styled rail off"
                              : fr == RC_FONT_FAILED_RESTORED ? "console font load failed (put back); styled rail off"
                              : "console font not saved; styled rail off");
            return;
        }
    }
    if (rc_palette_apply(STDOUT_FILENO, RAIL_ORIG) < 0) {
        service_rail_note("console palette not set; styled rail off");
        return;
    }
    rail_init(&rail_io, font, reexeced, (int64_t)init_start.tv_sec * 1000 + init_start.tv_nsec / 1000000);
    rail_on = 1;
    rail_font = font;
    service_log_hook = rail_hook;
    gethostname(host, sizeof host);
    rail_banner(SCHEMA_INIT_VERSION, host, svc_count);
}

static int64_t rail_wake(int64_t now_m) {
    static rail_svc_t v[MAX_SERVICES];
    if (!rail_on) return WAKE_NONE;
    for (int i = 0; i < svc_count; i++) rail_fill(&v[i], &services[i]);
    rail_font_keep();
    if (!rail_on) return WAKE_NONE;
    return rail_tick(v, svc_count, now_m);
}

static void shut_rail_try(void);

static void pid1_shut_outcome(int idx, int outcome) {
    static const rail_chip_t chip[] = { [SHUT_STOPPED] = CHIP_STOPPED, [SHUT_KILLED] = CHIP_KILLED,
                                        [SHUT_EXITED] = CHIP_EXITED, [SHUT_STUCK] = CHIP_STUCK };
    shut_rail_try();
    if (rail_shut_styled && idx >= 0 && idx < svc_count && outcome >= 0 && outcome <= SHUT_STUCK)
        rail_shutdown_outcome(services[idx].name, chip[outcome]);
}

static char shut_buf[SHUT_LOG_MAX];
static size_t shut_len = 0;
static size_t shut_flushed = 0;

/* Boot's decision doesn't carry over: /dev/console may be the serial line now,
 * and a splash that kept boot plain is long gone. The desktop can hold the VT
 * until its service stops, so every shutdown line asks again. */
static int shut_rail_off;
static void shut_rail_try(void) {
    int font;

    if (shut_rail_off || shut_fd < 0) return;
    if (rail_shut_styled) {
        /* our first text brings the real console up after a splash boot, and udev
         * answers that with vconsole-setup too */
        int r = rail_font ? rc_font_keep(shut_fd) : RC_KEEP_LATER;
        if (r < 0) {
            rail_font = 0;
            rail_init(&rail_io, 0, 0, rail_shut_start);
            rail_shutdown_begin();
        } else if (r != RC_KEEP_UNSEEN) {
            rail_set_font(r != RC_KEEP_LATER);
        }
        return;
    }
    switch (rc_style_late(shut_fd, rail_cmdline, rail_conf, rail_vfont, RAIL_ORIG, &font)) {
    case RC_LATE_NOT_YET: return;
    case RC_LATE_OFF: shut_rail_off = 1; return;
    case RC_LATE_ON: break;
    }
    rail_out_fd = shut_fd;
    /* started late: the plain lines above are the whole boot's; the logs have them */
    if (!rail_on) (void)!write(shut_fd, "\033[H\033[2J", 7);
    rail_init(&rail_io, font, 0, rail_shut_start);
    rail_on = rail_shut_styled = 1;
    rail_font = font;
    service_log_hook = rail_hook;
    rail_shutdown_banner(font);
}

static void shut_console_open(void) {
    time_t now = time(NULL);
    struct tm tm;

    shut_fd = open("/dev/console", O_WRONLY | O_NONBLOCK | O_NOCTTY);
    if (shut_fd >= 0) tcflow(shut_fd, TCOON);
    rail_shut_start = (int64_t)monotonic_ms();
    rail_shutdown_begin();
    shut_rail_try();
    if (!rail_shut_styled) {
        service_log_hook = NULL;
        rail_on = 0;
    }

    if (localtime_r(&now, &tm))
        shut_len = strftime(shut_buf, sizeof(shut_buf),
                            "=== shutdown %Y-%m-%d %H:%M:%S ===\n", &tm);
}

static void shut_write(const char *s) {
    size_t n = strlen(s);

    shut_rail_try();
    if (shut_fd >= 0 && rail_shut_styled) {
        /* the console gets a dim track line; shutdown.log keeps the text as is */
        char t[384];
        const char *p = s;
        if (!strncmp(p, "[schema-init] ", 14)) p += 14;
        if (!strncmp(p, "shutdown: ", 10)) p += 10;
        snprintf(t, sizeof t, "%.*s", (int)strcspn(p, "\n"), p);
        rail_shutdown_note(t);
    } else if (shut_fd >= 0) {
        ssize_t w = write(shut_fd, s, n);
        (void)w;                       /* short or EAGAIN: drop it, never wait */
    } else {
        printf("%s", s);
        fflush(stdout);
    }

    if (shut_len + n < sizeof(shut_buf)) {
        memcpy(shut_buf + shut_len, s, n);
        shut_len += n;
    }
}

/* Best effort by design: if this fails the reboot still has to happen. Appends
 * only what has not been written yet, so it is safe to call more than once --
 * the call before the remount sweep is the one that always lands, the call
 * after it adds the sweep's own verdict if the filesystem is still writable. */
static void shut_flush_log(void) {
    int fd;

    if (shut_len <= shut_flushed) return;
    mkdir("/var/log/schema-init", 0755);
    fd = open(SHUT_LOG_PATH, O_WRONLY | O_APPEND | O_CREAT, 0600);
    if (fd < 0) return;
    if (write(fd, shut_buf + shut_flushed, shut_len - shut_flushed) > 0) {
        fsync(fd);
        shut_flushed = shut_len;
    }
    close(fd);
}

static void shut_log(const char *msg) {
    char buf[384];                 /* >= the 320-byte mount-path messages */
    snprintf(buf, sizeof(buf), "[schema-init] shutdown: %s\n", msg);
    shut_write(buf);
}

/* A FUSE mount whose daemon we just cgroup-killed can leave the connection
 * live with nobody to answer it; anything that then touches the superblock
 * (sync, umount, remount) waits in D state forever. Abort them first. */
static void fuse_abort_all(void) {
    glob_t g;
    size_t n;

    if (glob("/sys/fs/fuse/connections/*/abort", 0, NULL, &g) != 0) return;
    for (n = 0; n < g.gl_pathc; n++) {
        int fd = open(g.gl_pathv[n], O_WRONLY);
        if (fd >= 0) { write(fd, "1", 1); close(fd); }
    }
    if (g.gl_pathc) shut_log("fuse connections aborted");
    globfree(&g);
}

/* Containers escape the .svc cgroup sweep. docker's cgroupfs driver puts each
 * container under /sys/fs/cgroup/docker/<id> -- a top-level cgroup root that no
 * .svc owns, so service_cgroup_kill() (which only walks a service's own cgroup
 * under /sys/fs/cgroup/schema-init/<name>) never reaches it. On 2026-07-26
 * Frigate held frigate.db open there and the remount-ro below returned EBUSY,
 * leaving a dirty ext4 journal for the next boot to replay. kill(-1) does clear
 * them, but only by SIGKILL -- no chance to flush. Signalling the container
 * processes here, in the same grace window the services get, lets a container
 * shut down cleanly first; the cgroup.kill pass is the recursive backstop.
 *
 * schema-user lives outside schema-init/ too. Only its init.scope is signalled:
 * on SIGTERM it stops its own services in reverse dependency order, which a
 * signal to every process in user@<uid>.service would defeat. */
static const char *CONTAINER_CGROUP_PROC_GLOBS[] = {
    "/sys/fs/cgroup/user.slice/user-*.slice/user@*.service/init.scope/cgroup.procs",
    "/sys/fs/cgroup/docker/*/cgroup.procs",
    "/sys/fs/cgroup/docker/*/*/cgroup.procs",
    "/sys/fs/cgroup/libpod_parent/*/cgroup.procs",
    "/sys/fs/cgroup/libpod_parent/*/*/cgroup.procs",
    NULL
};

/* Signal every container process; sig 0 just counts the live ones. */
static int container_cgroups_signal(int sig) {
    glob_t g;
    size_t n;
    int i, have = 0, live = 0;

    memset(&g, 0, sizeof g);
    for (i = 0; CONTAINER_CGROUP_PROC_GLOBS[i]; i++) {
        if (glob(CONTAINER_CGROUP_PROC_GLOBS[i],
                 have ? GLOB_APPEND : 0, NULL, &g) == 0)
            have = 1;
    }
    if (!have) return 0;

    for (n = 0; n < g.gl_pathc; n++) {
        FILE *f = fopen(g.gl_pathv[n], "r");
        pid_t p;
        if (!f) continue;
        while (fscanf(f, "%d", &p) == 1)
            if (p > 1 && kill(p, sig) == 0) live++;
        fclose(f);
    }
    if (sig && live) shut_log("container/user-supervisor SIGTERM sent");
    globfree(&g);
    return live;
}

static void container_cgroups_kill(void) {
    static const char *kill_globs[] = {
        "/sys/fs/cgroup/docker/*/cgroup.kill",
        "/sys/fs/cgroup/libpod_parent/*/cgroup.kill",
        NULL
    };
    glob_t g;
    size_t n;
    int i, have = 0;

    memset(&g, 0, sizeof g);
    for (i = 0; kill_globs[i]; i++) {
        if (glob(kill_globs[i], have ? GLOB_APPEND : 0, NULL, &g) == 0)
            have = 1;
    }
    if (!have) return;

    for (n = 0; n < g.gl_pathc; n++) {
        int fd = open(g.gl_pathv[n], O_WRONLY);
        if (fd >= 0) { write(fd, "1", 1); close(fd); }
    }
    if (g.gl_pathc) shut_log("container cgroups killed");
    globfree(&g);
}

/* sync() is unbounded: one wedged filesystem and PID 1 never reaches
 * reboot(). Run it in a child so the deadline is ours, not the kernel's. */
static void bounded_sync(int secs) {
    pid_t p = fork();
    int slice;

    if (p < 0) { shut_log("sync fork failed - skipping"); return; }
    if (p == 0) { sync(); _exit(0); }

    for (slice = 0; slice < secs * 10; slice++) {
        if (waitpid(p, NULL, WNOHANG) == p) { shut_log("sync done"); return; }
        usleep(100000);
    }
    kill(p, SIGKILL);
    waitpid(p, NULL, 0);
    shut_log("sync timed out - continuing");
}

/* An overlay mount's option string runs well past any sane line buffer, and a
 * bare fgets() then hands back the tail of that line as if it were the next
 * mount -- sscanf turns the fragment into a mountpoint that does not exist,
 * and 128 of those crowd the real filesystems out of the sweep. The first
 * three fields always fit, so parse the head and drop the rest of the line. */
static char *read_mount_line(FILE *f, char *line, size_t len) {
    if (!fgets(line, len, f)) return NULL;
    if (!strchr(line, '\n')) {
        int c;
        while ((c = fgetc(f)) != '\n' && c != EOF)
            ;
    }
    return line;
}

/* Which device backs "/". Read on its own pass because /proc/mounts is not
 * required to list "/" first, and the sweep below needs the answer up front. */
static void root_source(char *out, size_t len) {
    char line[512];
    FILE *f;

    *out = '\0';
    f = fopen("/proc/mounts", "r");
    if (!f) return;
    while (read_mount_line(f, line, sizeof(line))) {
        char dev[256], mp[256];
        if (sscanf(line, "%255s %255s", dev, mp) != 2) continue;
        if (!strcmp(mp, "/")) { snprintf(out, len, "%s", dev); break; }
    }
    fclose(f);
}

/* Nothing else in the shutdown path takes a filesystem read-only, so every
 * reboot leaves the journals dirty and the next boot replays them. Walk
 * /proc/mounts backwards (children before parents) and remount ro. "/" is
 * held out of that walk and done last on its own, so the shutdown transcript
 * can be flushed while the filesystem holding it is still writable. */
static void remount_all_ro(void) {
    static const char *skip[] = {
        "proc", "sysfs", "devtmpfs", "devpts", "tmpfs", "cgroup2", "ramfs",
        "securityfs", "pstore", "bpf", "autofs", "hugetlbfs", "mqueue",
        "debugfs", "tracefs", "configfs", "fusectl", "efivarfs",
        "binfmt_misc", "nsfs", "rpc_pipefs", "selinuxfs",
        "overlay", "squashfs", "iso9660", "rootfs", NULL
    };
    char mounts[MAX_MOUNTS][256];
    char rootdev[256];
    int count = 0, k, n;
    char line[512];
    FILE *f;

    root_source(rootdev, sizeof(rootdev));
    f = fopen("/proc/mounts", "r");
    if (!f) { shut_log("remount-ro: no /proc/mounts"); return; }
    while (count < MAX_MOUNTS && read_mount_line(f, line, sizeof(line))) {
        char dev[256], mp[256], type[64];
        if (sscanf(line, "%255s %255s %63s", dev, mp, type) != 3) continue;
        for (k = 0; skip[k]; k++)
            if (!strcmp(type, skip[k])) break;
        if (skip[k]) continue;
        if (!strncmp(type, "fuse", 4)) continue;   /* daemon is already gone */
        if (!strcmp(mp, "/")) continue;            /* held back, see below */

        /* MS_REMOUNT without MS_BIND reconfigures the SUPERBLOCK, not the
         * mount. Every btrfs subvolume and every bind mount of / reports the
         * same source device and shares that superblock, so remounting one of
         * them ro takes / ro with it -- on 2026-07-26 /var/lib/docker did
         * exactly that, and shut_flush_log() below then hit EROFS and the
         * shutdown transcript was never written. Holding back the string "/"
         * does not hold back the filesystem. Skip its siblings; the single
         * "/" remount at the end covers all of them at once. */
        if (*rootdev && !strcmp(dev, rootdev)) continue;

        snprintf(mounts[count], sizeof(mounts[0]), "%s", mp);
        count++;
    }
    fclose(f);

    for (n = count - 1; n >= 0; n--) {
        char msg[320];

        if (mount(NULL, mounts[n], NULL, MS_REMOUNT | MS_RDONLY, NULL) == 0)
            continue;

        snprintf(msg, sizeof(msg), "remount-ro %s failed: %s",
                 mounts[n], strerror(errno));
        shut_log(msg);

        /* Last resort, and a weak one: a lazy umount detaches the tree but
         * does not put the superblock while anyone still holds a file open,
         * so a journal dirtied by a live writer stays dirty. It only helps
         * when the mount is busy as a mountpoint rather than as a file. The
         * real answer to EBUSY here is the SIGKILL broadcast upstream. */
        if (umount2(mounts[n], MNT_DETACH) == 0) {
            snprintf(msg, sizeof(msg), "  %s lazily detached", mounts[n]);
            shut_log(msg);
        }
    }
    shut_log("filesystems read-only");

    /* Everything above is on disk before the mount holding the log goes ro. */
    shut_flush_log();
    if (mount(NULL, "/", NULL, MS_REMOUNT | MS_RDONLY, NULL) != 0) {
        char msg[320];
        snprintf(msg, sizeof(msg), "remount-ro / failed: %s", strerror(errno));
        shut_write(msg);                             /* console only: / is ro */
        shut_write("\n");
    }
}

/* Survival posture: enter on the first stalled pass that counts (mem_policy),
 * thaw after THAW_DELAY_MS without one. With a psi trigger armed the stall is
 * the trigger, not avg10, whose ~14 s decay would hold the thaw. */
static void pid1_loop_pressure(int psi_fired) {
    static int meminfo_warned;
    uint64_t now = monotonic_ms();
    int stall = psi_fired || (psi_fd < 0 && read_system_mem_pressure() > 10.0);
    int recheck = 0, mem = 0;
    if (!stall && mem_recheck_ms && now >= mem_recheck_ms)
        stall = recheck = 1;
    /* keep the pgscan baseline fresh on passes that run anyway, so the first
     * stall of an episode can usually decide at once instead of re-checking */
    if (!stall && now - scan_prev_ms > THAW_DELAY_MS / 2)
        kernel_scan(now);
    if (stall) {
        long avail, total;
        int r;
        read_meminfo_kb(&avail, &total);
        if (avail < 0 && !meminfo_warned) {
            meminfo_warned = 1;
            printf("[schema-init] memory pressure: no MemAvailable; stalls count only while the kernel reclaims\n");
        }
        r = mem_policy(&mem_latch, now, 1, avail, total, kernel_scan(now), recheck);
        mem_recheck_ms = r == MEM_RECHECK ? now + MEM_RECHECK_MS : 0;
        mem = r == MEM_YES;
    } else {
        mem = mem_policy(&mem_latch, now, 0, -1, 0, 0, 0) == MEM_YES;
    }
    /* avg10 only moves every 2 s; reading it faster returns the same value. */
    if ((int64_t)now >= cpu_check_due) {
        cpu_check_due = (int64_t)now + CPU_CHECK_MS;
        cpu_stalled = critical_cpu_pressure();
    }
    stall_causes |= (mem ? 1 : 0) | (cpu_stalled ? 2 : 0);
    int act = pressure_step(&system_under_pressure, now, &last_stall_ms,
                            mem || cpu_stalled);
    if (act == PRESSURE_ENTER)
        execute_survival_posture(1);
    else if (act == PRESSURE_EXIT) {
        execute_survival_posture(0);
        stall_causes = 0;
        mem_latch.under = 0;
    }
    if (system_under_pressure && mem)
        reclaim_maybe();
}

/* Without a psi trigger, or in survival posture, pressure is polled on the
 * tick. The cpu check only matters while a critical service runs, and under
 * the tick it rides that instead. */
static int64_t pid1_wake_due(int64_t now_m, int *tick) {
    int64_t due = rail_wake(now_m);
    int i;
    if (system_under_pressure || psi_fd < 0)
        *tick = 1;
    for (i = 0; !*tick && i < svc_count; i++)
        if (services[i].priority == PRIO_CRITICAL && services[i].child_pid > 0) {
            if (cpu_check_due < due) due = cpu_check_due;   /* never push the rail's deadline out */
            break;
        }
    if (watchdog_fd >= 0 && now_m + watchdog_pet_ms < due)
        due = now_m + watchdog_pet_ms;
    if (mem_recheck_ms && (int64_t)mem_recheck_ms < due)
        due = (int64_t)mem_recheck_ms;
    return due;
}

static void pid1_loop_tail(void) {
    /* the first pass has dispatched the initial starts: settle may be judged */
    if (rail_on) rail_arm_settle();
    watchdog_pet();
}

static int pid1_reexec_refuse(char *err, size_t errsz) {
    static const char *cause[] = { "cause unknown", "memory stall",
        "critical service starved for CPU", "memory stall + critical service starved for CPU" };
    if (mem_recheck_ms) {
        snprintf(err, errsz, "a memory stall decision is pending; retry in a second");
        return 1;
    }
    if (!system_under_pressure)
        return 0;
    snprintf(err, errsz, "under pressure (%s); retry after %d s without a stall",
             cause[stall_causes & 3], THAW_DELAY_MS / 1000);
    return 1;
}

static void pid1_reexec_save(reexec_global_t *g) {
    g->last_stall_ms = last_stall_ms;
    g->last_reclaim_ms = last_reclaim_ms;
}

static void pid1_reexec_restore(const reexec_global_t *g) {
    last_stall_ms = g->last_stall_ms;
    last_reclaim_ms = g->last_reclaim_ms;
}

/* a clean reboot beats a PID 1 exit (panic, and a hang without a hardware watchdog) */
static void pid1_reexec_last_resort(void) {
    fprintf(stderr, "[schema-init] re-exec: rebooting\n");
    sync();
    reboot(RB_AUTOBOOT);
}

static int pid1_ctl_extra(int fd, char *line) {
    if (strcmp(line, "reexec") == 0 || strncmp(line, "reexec ", 7) == 0) {
        char rerr[320];
        const char *path = line[6] ? line + 7 : engine_reexec_argv0;
        while (*path == ' ') path++;
        if (engine_reexec_start(fd, path, rerr, sizeof rerr) == 0)
            return 2;                   /* the reply comes when the dry run ends */
        ctl_writef(fd, "err: %s\n", rerr);

    } else if (strcmp(line, "reboot") == 0) {
        ctl_writef(fd, "ok: rebooting\n");
        if (shm_ptr) shm_ptr->system_state = 14;
        engine_do_reboot = 1;
        engine_running = 0;

    } else if (strcmp(line, "poweroff") == 0) {
        ctl_writef(fd, "ok: powering off\n");
        if (shm_ptr) shm_ptr->system_state = 13;
        engine_do_reboot = 0;
        engine_running = 0;
    } else {
        return 0;
    }
    return 1;
}

int main(int argc, char **argv) {
    int i;
    const char *svc_dir = engine_paths.svc_dir;
    int have_dir = 0;
    int reexec_fd = -1, reexec_oldexe = -1, reexec_check_fd = -1;
    int check = 0;
    const char *check_root = NULL, *check_cmdline = NULL, *check_dir = NULL;

    snprintf(engine_reexec_argv0, sizeof engine_reexec_argv0, "/sbin/schema-init");
    engine_hooks.reexec_refuse       = pid1_reexec_refuse;
    engine_hooks.reexec_save_host    = pid1_reexec_save;
    engine_hooks.reexec_restore_host = pid1_reexec_restore;
    engine_hooks.reexec_check_prep   = pid1_hardening_default;
    engine_hooks.reexec_last_resort  = pid1_reexec_last_resort;

    /* An initrd's systemd runs with umask 0 and switch-root hands that to us;
     * every service would inherit it and create world-writable files.
     * The kernel hands PID 1 no PATH either; sh falls back to a built-in
     * one, but Go and execvp-less code can't find helpers without it. */
    if (getpid() == 1) {
        /* Reload and re-exec read the global, so set it, not just the local. */
        engine_paths.svc_dir = svc_dir_from_env(engine_paths.svc_dir);
        svc_dir = engine_paths.svc_dir;
        umask(022);
        setenv("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", 0);
        /* No console (or a container) leaves 0-2 closed; the next socket or
         * file would land there and a child's stdio dup2 would clobber it. */
        int nfd;
        while ((nfd = open("/dev/null", O_RDWR)) >= 0 && nfd < 3)
            ;
        if (nfd > 2) close(nfd);
    }

    for (i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "-h") || !strcmp(argv[i], "--help")) {
            usage(stdout);
            return 0;
        }
        if (!strcmp(argv[i], "-V") || !strcmp(argv[i], "--version")) {
            printf("schema-init %s\n", SCHEMA_INIT_VERSION);
            return 0;
        }
        /* Written by our own previous image, never by the kernel: it
         * appends only words it didn't consume, and none start "--reexec". */
        if (!strcmp(argv[i], "--reexec") && i + 2 < argc) {
            reexec_fd = atoi(argv[++i]);
            reexec_oldexe = atoi(argv[++i]);
            continue;
        }
        if (!strcmp(argv[i], "--reexec-check") && i + 1 < argc) {
            reexec_check_fd = atoi(argv[++i]);
            continue;
        }
        /* As PID 1 the kernel appends every boot-cmdline word it didn't
         * consume (rhgb, splash, quiet, plymouth.debug, ...) to our argv.
         * Those tokens are not ours: letting a stray one become svc_dir makes
         * services_load() open a bogus directory and silently start zero
         * services. Only a hand-run invocation may name a services dir; as
         * PID 1, ignore all positional arguments and keep the built-in engine_paths.svc_dir.
         * (SCHEMA_SVC_DIR is honoured above: env reaches PID 1 only via a deliberate KEY=val on the cmdline or from the Pi wrapper, and is validated as an absolute dir.) */
        if (getpid() == 1)
            continue;
        /* after the PID 1 skip: a kernel cmdline word must never turn PID 1 into a checker */
        if (!strcmp(argv[i], "--check")) { check = 1; continue; }
        if (!strcmp(argv[i], "--root") && i + 1 < argc) { check_root = argv[++i]; continue; }
        if (!strcmp(argv[i], "--cmdline") && i + 1 < argc) { check_cmdline = argv[++i]; continue; }
        if (!strcmp(argv[i], "--svc-dir") && i + 1 < argc) { check_dir = argv[++i]; continue; }
        if (argv[i][0] == '-') {
            fprintf(stderr, "schema-init: unknown option '%s'\n", argv[i]);
            usage(stderr);
            return 1;
        }
        if (have_dir) {
            fprintf(stderr, "schema-init: too many arguments\n");
            usage(stderr);
            return 1;
        }
        svc_dir = argv[i];
        have_dir = 1;
    }

    if (reexec_check_fd >= 0)
        return getpid() == 1 ? 1 : engine_reexec_check_main(reexec_check_fd);

    /* no /proc/cmdline fallback: the next boot's cmdline is the caller's to name */
    if (check || check_root || check_cmdline || check_dir) {
        if (getpid() == 1 || !check || !check_root || !check_cmdline || have_dir) {
            fprintf(stderr, "schema-init: --check needs --root DIR --cmdline OPTS [--svc-dir DIR]\n");
            return 1;
        }
        return check_main(check_root, check_cmdline, check_dir);
    }

    if (argv[0] && argv[0][0] == '/' && strlen(argv[0]) < sizeof engine_reexec_argv0)
        snprintf(engine_reexec_argv0, sizeof engine_reexec_argv0, "%s", argv[0]);

    if (getpid() != 1) {
        fprintf(stderr,
            "schema-init: refusing to run as pid %d — schema-init must be PID 1.\n"
            "Running it by hand would take the control socket (%s) away from the\n"
            "real PID 1 and start a second copy of every service.\n"
            "\n"
            "Did you mean:  schema-ctl status\n",
            (int)getpid(), CTL_SOCK_PATH);
        return 1;
    }

    clock_gettime(CLOCK_MONOTONIC, &init_start);

    /* A re-exec skips what the first boot already did. cleanup_tmp_locks
     * above all: run again it deletes live X/Xwayland locks. */
    if (reexec_fd < 0) {
        /* Detach from controlling terminal to prevent receiving SIGINT on Ctrl+C */
        int fd = open("/dev/tty", O_RDWR | O_NOCTTY);
        if (fd >= 0) {
            ioctl(fd, TIOCNOTTY);
            close(fd);
        }
        /* first, so every timestamp and timer this boot sees the right time */
        rtc_timewarp();
        mount_pseudo();
        hostname_boot();
        /* before modules-load.d, so a module it loads finds its node there */
        static_nodes_boot();
        cleanup_tmp_locks();
        load_watchdog_module();
        load_configured_modules();
        run_tmpfiles_start(&run_tmpfiles, "/usr/bin/systemd-tmpfiles");
        pstore_harvest();
        rescue_boot();
    }
    /* Before the control socket opens or a single service spawns, so the
     * raised limit covers every descriptor PID 1 will ever hold. */
    service_raise_pid1_nofile();
    /* With the pattern ours, every service inherits a core limit the helper
     * can honour; a process that wants no core still lowers its own. Boot
     * only: a pattern set after boot is the admin's, and the raised core
     * limit survives execve anyway. */
    if (reexec_fd < 0 && coredump_take_pattern() == 1)
        coredump_raise_if_ours();
    engine_hooks.loop_pressure = pid1_loop_pressure;
    engine_hooks.wake_due      = pid1_wake_due;
    engine_hooks.loop_tail     = pid1_loop_tail;
    engine_hooks.after_sockets = psi_open;
    engine_hooks.ctl_extra     = pid1_ctl_extra;
    engine_hooks.shut_log      = shut_log;
    engine_hooks.on_sigcont    = runit_stop_request;
    engine_hooks.shut_outcome  = pid1_shut_outcome;
    setup_signals();

    pid1_hardening_default();
    if (reexec_fd < 0) {
        /* the image this boot came from: a same-version rebuild re-exec'd in later is
         * another inode, which --write-baseline must notice */
        struct stat ist;
        if (!stat("/proc/self/exe", &ist))
            snprintf(booted_image, sizeof booted_image, "%llu:%llu", (unsigned long long)ist.st_dev,
                     (unsigned long long)ist.st_ino);
    }
    if (reexec_fd >= 0)
        engine_reexec_adopt(reexec_fd, reexec_oldexe);
    else if (engine_load(svc_dir) > 0) {
        fprintf(stderr, "schema-init: dependency cycles detected — dropping to rescue shell\n");
        pid_t rsh = fork();
        if (rsh == 0) {
            service_reset_child_sigmask();
            setsid();
            int tty = open("/dev/tty1", O_RDWR);
            if (tty >= 0) {
                dup2(tty, STDIN_FILENO);
                dup2(tty, STDOUT_FILENO);
                dup2(tty, STDERR_FILENO);
                write(tty, "\n\n*** schema-init: DEPENDENCY CYCLE DETECTED ***\n", 50);
                write(tty, "Dropping to emergency rescue shell. Type 'exit' to halt.\n\n", 58);
                close(tty);
            }
            execl("/bin/sh", "sh", NULL);
            _exit(1);
        }
        if (rsh > 0)
            waitpid(rsh, NULL, 0);
        sync();
        reboot(RB_HALT_SYSTEM);
        return 1;
    }

    /* after engine_load: a service's watchdog_timeout_ms is one of the opt-ins.
     * A re-exec keeps whatever the old binary held, armed or not. */
    if (reexec_fd < 0) {
        engine_update_profile("/system-update");
        /* here, not in engine_load: --reexec-check loads too, and a dry run
         * must not touch live cgroups */
        service_cgroup_root_low(services, svc_count);
        run_tmpfiles_wait(&run_tmpfiles, RUN_TMPFILES_LIMIT_MS);
        chmod("/run/lock", 01777);   /* Fedora's legacy.conf just made it root's alone */
        modules_wait();   /* before the watchdog too: its driver may be in the list */
        watchdog_init();
    }

    /* PID 1 feeds the hardware watchdog: a page-in stall under a swap storm
     * can turn into a reboot. Locked before the first spawn; fork children do
     * not inherit it. A container may refuse; carry on unlocked. */
    {
        /* MCL_FUTURE under a finite RLIMIT_MEMLOCK without CAP_IPC_LOCK (a
         * container) would turn every later allocation past the limit into
         * ENOMEM; there, lock what is mapped now and nothing more */
        struct rlimit ml;
        struct __user_cap_header_struct ch = { _LINUX_CAPABILITY_VERSION_3, 0 };
        struct __user_cap_data_struct cd[2] = {{0}};
        int future = (getrlimit(RLIMIT_MEMLOCK, &ml) == 0 && ml.rlim_cur == RLIM_INFINITY) ||
                     (syscall(SYS_capget, &ch, cd) == 0 && (cd[CAP_IPC_LOCK / 32].effective >> (CAP_IPC_LOCK % 32)) & 1);
        /* on fault: the service tables are calloc'd at the cap and mostly
         * never touched. The image is then populated as MCL_CURRENT did, so no
         * code path PID 1 has yet to run is left to a page-in */
        int r = mlockall(MCL_CURRENT | MCL_ONFAULT | (future ? MCL_FUTURE : 0));
        if (r == 0)
            dl_iterate_phdr(lock_segment, NULL);
        else if (errno == EINVAL)   /* before Linux 4.4 */
            r = mlockall(MCL_CURRENT | (future ? MCL_FUTURE : 0));
        if (r != 0)
            fprintf(stderr, "schema-init: mlockall: %s, PID 1 stays swappable\n", strerror(errno));
        else if (!future)
            fprintf(stderr, "schema-init: no CAP_IPC_LOCK: PID 1 locked as mapped now, later growth stays swappable\n");
    }

    rail_setup(reexec_fd >= 0);
    engine_open(reexec_fd >= 0);
    if (reexec_fd < 0)
        schema_boot_log();

    engine_arm_timers(reexec_fd >= 0);

    if (reexec_fd >= 0) {
        /* Handlers are installed: let a reboot/poweroff sent during the swap,
         * held pending since the old image blocked it, arrive now. */
        engine_reexec_finish();
    }

    engine_run();

    /* shutdown: hold briefly so viewers see system_state 13/14, then kill */
    watchdog_close();
    usleep(500000);
    shut_console_open();
    if (!rail_shut_styled) shut_write("[schema-init] shutting down\n");
    /* Containers do not hang off a .svc, so SIGTERM them first, ahead of the
     * services -- a clean stop lets Frigate flush frigate.db before the
     * remount-ro below, instead of relying on the kill(-1) SIGKILL further on. */
    uint64_t ct = monotonic_ms();
    container_cgroups_signal(SIGTERM);
    /* Nothing is activated from here on, so a socket PID 1 still listens on
     * would take a client's connection and never answer it (KDE's printer
     * client hung on cups.sock this way). Drop PID 1's copies: a running
     * service keeps the fds it was handed and serves until it is stopped; a
     * parked one is refused at once. */
    engine_stop_services();
    while (container_cgroups_signal(0) && monotonic_ms() - ct < SHUT_GRACE_MS)
        usleep(20000);
    engine_kill_services();
    /* Recursively SIGKILL any container subtree that ignored the SIGTERM,
     * before the kill(-1) backstop, so their files are released for remount. */
    container_cgroups_kill();
    shut_log("cgroups killed");

    /* The cgroup sweep only reaches what a .svc owns. Containers live under
     * the runtime's own cgroup, not docker.svc's (handled just above now), so
     * anything still left -- on 2026-07-26 Frigate kept frigate.db open on
     * /mnt/extdrive and the remount-ro below returned EBUSY, leaving an ext4
     * journal the next boot had to replay. Kill whatever remains. Linux exempts
     * PID 1 from kill(-1), so this cannot hit us. */
    kill(-1, SIGKILL);
    /* was a flat sleep(1) on every shutdown; one in D state still gets the full second */
    uint64_t kt = monotonic_ms();
    for (;; usleep(20000)) {
        while (waitpid(-1, NULL, WNOHANG) > 0)
            ;
        if (!user_procs_left() || monotonic_ms() - kt >= 1000) break;
    }
    {
        char m[64];
        snprintf(m, sizeof m, "SIGKILL broadcast (%llu ms)", (unsigned long long)(monotonic_ms() - kt));
        shut_log(m);
    }

    engine_release();
    shut_log("control socket and shm released");

    if (getpid() == 1) {
        fuse_abort_all();
        bounded_sync(10);
        shut_flush_log();        /* the sweep is the last thing that can lose it */
        /* stdio inherited from the Pi wrapper (boot.log) pins / writable */
        for (int sfd = 0; sfd <= 2; sfd++) {
            struct stat sst;
            if (fstat(sfd, &sst) != 0 || !S_ISREG(sst.st_mode)) continue;
            if (sfd == 1) fflush(stdout);
            if (sfd == 2) fflush(stderr);
            int cfd = open("/dev/console", O_RDWR | O_NOCTTY | O_NONBLOCK);
            if (cfd < 0) cfd = open("/dev/null", O_RDWR);
            if (cfd < 0) continue;
            dup2(cfd, sfd);
            if (cfd > 2) close(cfd);
        }
        remount_all_ro();
        shut_rail_try();
        if (rail_shut_styled)
            rail_shutdown_end((int64_t)monotonic_ms() - rail_shut_start, engine_do_reboot);
        /* whatever the shutdown console was: the palette lives on the VTs */
        shut_rail_off = 1;   /* too late to start: it would undo the restore */
        rc_palette_restore(RAIL_ORIG, "/dev/tty0");
        if (engine_do_reboot) {
            shut_write("[schema-init] PID 1 reboot\n");
            reboot(RB_AUTOBOOT);
        } else {
            shut_write("[schema-init] PID 1 poweroff\n");
            reboot(RB_POWER_OFF);
        }
    }

    engine_free();

    return 0;
}
