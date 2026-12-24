#ifndef RUN_TMPFILES_H
#define RUN_TMPFILES_H

#include <errno.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/types.h>
#include <sys/wait.h>

/* /run is empty at every boot, and packages have systemd-tmpfiles make their
 * folders in it. systemd does that before sysinit.target, so no unit says it
 * needs it; here it runs before the first spawn. Only /run: /tmp and /var may
 * not be mounted yet, and the rail's own tmpfiles run does those later. */
#define RUN_TMPFILES_LIMIT_MS 10000

struct run_tmpfiles {
    pid_t pid;
    struct timespec start;
};

static inline long rt_ms_since(const struct timespec *t) {
    struct timespec n;
    clock_gettime(CLOCK_MONOTONIC, &n);
    return (n.tv_sec - t->tv_sec) * 1000L + (n.tv_nsec - t->tv_nsec) / 1000000L;
}

static inline void run_tmpfiles_start(struct run_tmpfiles *rt, const char *bin) {
    rt->pid = -1;
    if (access(bin, X_OK) != 0) return;
    clock_gettime(CLOCK_MONOTONIC, &rt->start);
    rt->pid = fork();
    if (rt->pid == 0) {
        /* its notes about legacy /var/run paths would land on the boot screen */
        char *env[] = { "PATH=/usr/sbin:/usr/bin:/sbin:/bin", "SYSTEMD_LOG_LEVEL=err", NULL };
        /* /run/nologin refuses every non-root login until something removes it.
         * /run/systemd/seats is the login daemon's: units wait on it as its ready_path= */
        execle(bin, "systemd-tmpfiles", "--create", "--boot", "--prefix=/run",
               "--exclude-prefix=/run/nologin", "--exclude-prefix=/run/systemd/seats", (char *)NULL, env);
        _exit(127);
    }
    if (rt->pid < 0)
        printf("[schema-init] tmpfiles: fork failed: %s\n", strerror(errno));
}

/* Never blocks past the limit: a user lookup can hang on a network that is not
 * up. Returns 0 when the folders are made, or when there was nothing to run. */
static inline int run_tmpfiles_wait(struct run_tmpfiles *rt, long limit_ms) {
    int st = 0;
    pid_t r;
    if (rt->pid <= 0) return 0;
    while ((r = waitpid(rt->pid, &st, WNOHANG)) == 0 || (r < 0 && errno == EINTR)) {
        if (rt_ms_since(&rt->start) >= limit_ms) {
            /* not waited for: stuck on a dead disk it may never die. PID 1's reaper gets it */
            kill(rt->pid, SIGKILL);
            printf("[schema-init] tmpfiles: /run not done after %ld ms, going on without it\n", limit_ms);
            rt->pid = -1;
            return -1;
        }
        nanosleep(&(struct timespec){ 0, 2000000 }, NULL);
    }
    rt->pid = -1;
    /* 65, 73: a line it could not use. systemd's own unit accepts both */
    if (r > 0 && WIFEXITED(st) &&
        (WEXITSTATUS(st) == 0 || WEXITSTATUS(st) == 65 || WEXITSTATUS(st) == 73)) {
        printf("[schema-init] tmpfiles: /run ready in %ld ms\n", rt_ms_since(&rt->start));
        return 0;
    }
    printf("[schema-init] tmpfiles: /run failed (status %#x)\n", (unsigned)st);
    return -1;
}

#endif
