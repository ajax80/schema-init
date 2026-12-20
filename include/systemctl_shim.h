#ifndef SYSTEMCTL_SHIM_H
#define SYSTEMCTL_SHIM_H

#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <sys/stat.h>
#include <unistd.h>
#include <sys/wait.h>
#include <sys/mman.h>
#include <fcntl.h>
#include <dirent.h>
#include <errno.h>
#include <limits.h>
#include <syslog.h>
#include <sys/file.h>
#include <signal.h>
#include "schema.h"
#include "schema_shm.h"

__attribute__((unused)) static const char *shim_state_dir(void) {
    const char *e = getenv("SCHEMA_STATE_DIR");
    return (e && *e) ? e : "/var/lib/schema-init";
}
/* systemctl --user: talk to schema-user (schema-ctl --user) about the
 * services it generated into $XDG_RUNTIME_DIR/schema-user/services */
__attribute__((unused)) static int shim_user;

__attribute__((unused)) static const char *shim_svc_dir(void) {
    static char ubuf[PATH_MAX];
    if (shim_user) {
        snprintf(ubuf, sizeof ubuf, "%s/schema-user/services", getenv("XDG_RUNTIME_DIR"));
        return ubuf;
    }
    const char *e = getenv("SCHEMA_SVC_DIR");
    return (e && *e) ? e : "/etc/schema-init/services";
}
__attribute__((unused)) static const char *shim_ctl(void) {
    const char *e = getenv("SCHEMA_CTL");
    return (e && *e) ? e : "schema-ctl";
}

/* PID 1 is still systemd (the -migrate RPM is installed but the box has not
 * booted schema-init, or never will): hand every call to the real systemctl.
 * So does --root, which only edits unit files under a directory: dracut runs
 * it in image-build chroots, where /proc/1 is the build host's init. So does
 * any call from inside a chroot.
 * Returns its path, or NULL to handle the call ourselves. */
__attribute__((unused)) static const char *shim_passthrough(int argc, char **argv) {
    const char *e = getenv("SCHEMA_REAL_SYSTEMCTL");
    const char *real = (e && *e) ? e : "/usr/bin/systemctl.real";
    for (int i = 1; i < argc; i++)
        if (strcmp(argv[i], "--root") == 0 || strncmp(argv[i], "--root=", 7) == 0)
            return access(real, X_OK) == 0 ? real : NULL;
    /* a root other than PID 1's is a chroot (kiwi's config.sh runs plain
     * `systemctl set-default` there): /proc/1 is the host's init, and the
     * real systemctl edits the chroot offline. No /proc at all is a bare
     * chroot too (booted schema-init always has it); EACCES (not root) = no. */
    e = getenv("SCHEMA_PID1_ROOT");
    struct stat r1, rs;
    int rc = stat((e && *e) ? e : "/proc/1/root", &r1);
    if ((rc < 0 && errno == ENOENT) ||
        (rc == 0 && stat("/", &rs) == 0 && (r1.st_dev != rs.st_dev || r1.st_ino != rs.st_ino)))
        return access(real, X_OK) == 0 ? real : NULL;
    e = getenv("SCHEMA_PID1_COMM");
    const char *comm = (e && *e) ? e : "/proc/1/comm";
    char buf[32] = {0};
    FILE *f = fopen(comm, "r");
    if (!f) return NULL;
    if (!fgets(buf, sizeof buf, f)) buf[0] = '\0';
    fclose(f);
    buf[strcspn(buf, "\n")] = '\0';
    if (strcmp(buf, "systemd") != 0) return NULL;
    return access(real, X_OK) == 0 ? real : NULL;
}

__attribute__((unused)) static const char *strip_service_suffix(const char *unit, char *buf, size_t n) {
    size_t len = strlen(unit);
    static const char *sufs[] = { ".service", ".timer", ".socket", ".path", NULL };
    for (int k = 0; sufs[k]; k++) {
        size_t slen = strlen(sufs[k]);
        if (len > slen && strcmp(unit + len - slen, sufs[k]) == 0) { len -= slen; break; }
    }
    if (len >= n) len = n - 1;
    memcpy(buf, unit, len);
    buf[len] = '\0';
    return buf;
}

__attribute__((unused)) static int ends_with(const char *s, const char *suf) {
    size_t ls = strlen(s), lu = strlen(suf);
    return ls >= lu && strcmp(s + ls - lu, suf) == 0;
}

__attribute__((unused)) static int unit_supported(const char *unit) {
    static const char *bad[] = {
        ".target",
        ".mount", ".slice", ".scope", NULL
    };
    int i;
    if (strchr(unit, '@')) return 0;
    for (i = 0; bad[i]; i++)
        if (ends_with(unit, bad[i])) return 0;
    return 1;
}

__attribute__((unused)) static char *unit_queue_name(const char *unit, char *buf, size_t n) {
    char base[256];
    strip_service_suffix(unit, base, sizeof base);
    snprintf(buf, n, "%s%s", base, ends_with(unit, ".timer") ? ".timer"
                                 : ends_with(unit, ".socket") ? ".socket"
                                 : ends_with(unit, ".path") ? ".path" : ".service");
    return buf;
}

__attribute__((unused)) static int queue_path(char *buf, size_t n) {
    snprintf(buf, n, "%s/pending.list", shim_state_dir());
    return 0;
}

__attribute__((unused)) static int queue_contains(const char *line) {
    char qp[512], cur[512];
    queue_path(qp, sizeof qp);
    FILE *f = fopen(qp, "r");
    if (!f) return 0;
    int found = 0;
    while (fgets(cur, sizeof cur, f)) {
        cur[strcspn(cur, "\n")] = '\0';
        if (strcmp(cur, line) == 0) { found = 1; break; }
    }
    fclose(f);
    return found;
}

__attribute__((unused)) static int queue_add(const char *line) {
    if (queue_contains(line)) return 0;
    mkdir(shim_state_dir(), 0755);
    char qp[512];
    queue_path(qp, sizeof qp);
    FILE *f = fopen(qp, "a");
    if (!f) return -1;
    fprintf(f, "%s\n", line);
    fclose(f);
    return 0;
}

__attribute__((unused)) static int queue_remove(const char *line) {
    char qp[512], tmp[520], cur[512];
    queue_path(qp, sizeof qp);
    FILE *f = fopen(qp, "r");
    if (!f) return 0;
    snprintf(tmp, sizeof tmp, "%s.tmp", qp);
    FILE *o = fopen(tmp, "w");
    if (!o) { fclose(f); return -1; }
    while (fgets(cur, sizeof cur, f)) {
        char trimmed[512];
        snprintf(trimmed, sizeof trimmed, "%s", cur);
        trimmed[strcspn(trimmed, "\n")] = '\0';
        if (strcmp(trimmed, line) != 0) fputs(cur, o);
    }
    fclose(f); fclose(o);
    rename(tmp, qp);
    return 0;
}

/* <dir>/<name>.svc<suffix>: suffix "" is the .svc, ".masked" the twin mask leaves */
__attribute__((unused)) static char *svc_path(const char *name, const char *suffix, char *buf, size_t n) {
    snprintf(buf, n, "%s/%s.svc%s", shim_svc_dir(), name, suffix);
    return buf;
}

__attribute__((unused)) static int svc_exists(const char *name) {
    char p[600];
    return access(svc_path(name, "", p, sizeof p), F_OK) == 0;
}

/* Where a systemd unit and its rail .svc are named differently. Mirrors
 * UNIT_TO_SVC in schema-migrate.py. An exact-name .svc still wins. */
__attribute__((unused)) static const char *unit_alias(const char *base) {
    static const char *map[][2] = {
        { "NetworkManager", "network-manager" },
        { "bluetooth",      "bluetoothd" },
        { "polkit",         "polkitd" },
        { "dbus-broker",    "dbus" },
        { NULL, NULL }
    };
    int i;
    for (i = 0; map[i][0]; i++)
        if (strcmp(base, map[i][0]) == 0) return map[i][1];
    return NULL;
}

__attribute__((unused)) static char *svc_name_for(const char *unit, char *buf, size_t n) {
    strip_service_suffix(unit, buf, n);
    const char *alias = shim_user ? NULL : unit_alias(buf);
    if (alias && !svc_exists(buf)) snprintf(buf, n, "%s", alias);
    return buf;
}

/* rename that never replaces: link() fails with EEXIST where rename() would
 * silently overwrite whatever appeared since the caller looked */
__attribute__((unused)) static int move_noreplace(const char *from, const char *to) {
    if (link(from, to) != 0) return -1;
    unlink(from);
    return 0;
}

__attribute__((unused)) static int svc_masked(const char *name) {
    char p[600];
    return access(svc_path(name, ".masked", p, sizeof p), F_OK) == 0;
}

/* SYS_MARK in schema-import.py, and its FNV-1a hash of the rest still matches:
 * the importer wrote this file, nobody has tuned it since, and it makes it again */
__attribute__((unused)) static int svc_generated(const char *path) {
    static const char mark[] = "# generated by schema-import fnv=";
    char ln[80] = "";
    unsigned long long want, h = 0xcbf29ce484222325ULL;
    int c, ok;
    FILE *f = fopen(path, "r");
    if (!f) return 0;
    ok = fgets(ln, sizeof ln, f) && strncmp(ln, mark, sizeof mark - 1) == 0 &&
         strlen(ln) == sizeof mark - 1 + 17 && ln[sizeof mark - 1 + 16] == '\n' &&
         sscanf(ln + sizeof mark - 1, "%16llx", &want) == 1;
    while (ok && (c = getc(f)) != EOF) h = (h ^ (unsigned char)c) * 0x100000001b3ULL;
    fclose(f);
    return ok && h == want;
}

/* stopping or restarting it live takes every session down with it */
__attribute__((unused)) static int svc_is_bus(const char *name) {
    return strcmp(name, "dbus") == 0 || strcmp(name, "dbus-daemon") == 0;
}

__attribute__((unused)) static int run_ctl(const char *verb, const char *name) {
    pid_t pid = fork();
    if (pid < 0) return -1;
    if (pid == 0) {
        const char *a[5];
        int k = 0;
        a[k++] = shim_ctl();
        if (shim_user) a[k++] = "--user";
        a[k++] = verb;
        if (name) a[k++] = name;
        a[k] = NULL;
        execvp(a[0], (char **)a);
        _exit(127);
    }
    int st;
    if (waitpid(pid, &st, 0) < 0) return -1;
    return WIFEXITED(st) ? WEXITSTATUS(st) : -1;
}

/* run_ctl, keeping PID 1's reply (truncated to the buffer) for the caller */
__attribute__((unused)) static int run_ctl_out(const char *verb, const char *name, char *out, size_t outsz) {
    int p[2];
    out[0] = '\0';
    if (pipe2(p, O_CLOEXEC) < 0) return -1;
    pid_t pid = fork();
    if (pid < 0) { close(p[0]); close(p[1]); return -1; }
    if (pid == 0) {
        dup2(p[1], 1);
        const char *a[5];
        int k = 0;
        a[k++] = shim_ctl();
        if (shim_user) a[k++] = "--user";
        a[k++] = verb;
        if (name) a[k++] = name;
        a[k] = NULL;
        execvp(a[0], (char **)a);
        _exit(127);
    }
    close(p[1]);
    size_t n = 0;
    for (;;) {
        char tmp[256];
        ssize_t r = read(p[0], tmp, sizeof tmp);
        if (r < 0 && errno == EINTR) continue;
        if (r <= 0) break;
        size_t c = (size_t)r < outsz - 1 - n ? (size_t)r : outsz - 1 - n;
        memcpy(out + n, tmp, c);
        n += c;
    }
    out[n] = '\0';
    close(p[0]);
    int st;
    while (waitpid(pid, &st, 0) < 0)
        if (errno != EINTR) return -1;
    return WIFEXITED(st) ? WEXITSTATUS(st) : -1;
}

__attribute__((unused)) static const char *shim_shm_path(void) {
    static char ubuf[64];
    const char *e = getenv("SCHEMA_SHM_PATH");
    if (e && *e) return e;
    if (!shim_user) return "/dev/shm/schema-init";
    snprintf(ubuf, sizeof ubuf, "/dev/shm/schema-user-%u", (unsigned)geteuid());
    return ubuf;
}

/* PID 1 publishes its service table world-readable, so any user can ask
 * is-active; the control socket is root-only. 1/0 = active/not, -1 = no
 * table (PID 1 is not schema-init) or no stable read. */
/* The running states, by shm value and by the name status --kv prints.
 * Anything else (DORMANT, EXCISED, schema-user's "skipped") is inactive. */
static const struct { uint8_t st; const char *name; } shim_up_states[] = {
    { STATE_FUNDAMENTAL, "FUNDAMENTAL" }, { STATE_FRICTION, "FRICTION" },
    { STATE_SETTLED, "SETTLED" },         { STATE_NEW_PROCESS, "NEW_PROCESS" },
    { STATE_RECOVERY, "RECOVERY" },       { STATE_FULL_TRUST, "FULL_TRUST" },
    { STATE_PERFECT, "PERFECT" },
};
#define SHIM_N_UP ((int)(sizeof shim_up_states / sizeof shim_up_states[0]))

__attribute__((unused)) static int shm_is_active(const char *name) {
    int fd = open(shim_shm_path(), O_RDONLY | O_CLOEXEC);
    if (fd < 0) return -1;
    const schema_shm_t *live = schema_shm_map(fd);
    close(fd);
    if (!live) return -1;
    static schema_shm_t snap;
    const volatile uint32_t *seqp = &live->seq;
    int tries, stable = 0;
    for (tries = 0; tries < 1000 && !stable; tries++) {
        uint32_t s1 = *seqp;
        memcpy(&snap, live, sizeof snap);
        stable = (s1 == *seqp);
    }
    munmap((void *)live, sizeof *live);
    if (!stable) return -1;
    int i, n = snap.count;
    if (n < 0) n = 0;
    if (n > SCHEMA_SHM_MAX) n = SCHEMA_SHM_MAX;
    for (i = 0; i < n; i++) {
        if (strncmp(snap.svc[i].name, name, sizeof snap.svc[i].name) != 0) continue;
        for (int k = 0; k < SHIM_N_UP; k++)
            if (snap.svc[i].state == shim_up_states[k].st) return 1;
        return 0;
    }
    return 0;
}

__attribute__((unused)) static int ctl_is_active(const char *name) {
    int shm = shm_is_active(name);
    if (shm >= 0) return shm;
    char cmd[512];
    snprintf(cmd, sizeof cmd, "%s%s status --kv 2>/dev/null", shim_ctl(), shim_user ? " --user" : "");
    FILE *p = popen(cmd, "r");
    if (!p) return 0;
    char want[300], line[512];
    snprintf(want, sizeof want, "service.%s.state=", name);
    int active = 0;
    while (fgets(line, sizeof line, p)) {
        char *eq = strstr(line, want);
        if (eq != line) continue;
        char *st = line + strlen(want);
        st[strcspn(st, "\n")] = '\0';
        for (int k = 0; k < SHIM_N_UP; k++)
            if (strcmp(st, shim_up_states[k].name) == 0) active = 1;
        break;
    }
    pclose(p);
    return active;
}

__attribute__((unused)) static void user_dir(char *buf, size_t n, const char *xdg_var,
                                             const char *home_rel, const char *sub) {
    const char *e = getenv(xdg_var), *h = getenv("HOME");
    if (e && *e) snprintf(buf, n, "%.3500s/%s", e, sub);
    else         snprintf(buf, n, "%.3500s/%s/%s", h ? h : "", home_rel, sub);
}

/* ~/.config/systemd/user: the only place --user enable writes, and the only
 * .wants/ schema-import --user reads (Phase 1: user-enabled units only) */
__attribute__((unused)) static void user_conf_dir(char *buf, size_t n) {
    user_dir(buf, n, "XDG_CONFIG_HOME", ".config", "systemd/user");
}

/* The unit file, searched in schema-import's user order (_unit_dirs). A
 * dangling symlink still names it. 0 = found. */
__attribute__((unused)) static int user_unit_path(const char *unit, char *out, size_t n) {
    static const char *sys[] = { "/usr/local/share/systemd/user", "/usr/share/systemd/user",
        "/usr/local/lib/systemd/user", "/usr/lib/systemd/user" };
    const char *root = getenv("SCHEMA_UNIT_ROOT");
    char dirs[9][PATH_MAX];
    struct stat st;
    int i, k = 0;
    if (!root) root = "";
    user_conf_dir(dirs[k++], PATH_MAX);
    snprintf(dirs[k++], PATH_MAX, "%s/etc/systemd/user", root);
    snprintf(dirs[k++], PATH_MAX, "%.4000s/systemd/user", getenv("XDG_RUNTIME_DIR"));
    snprintf(dirs[k++], PATH_MAX, "%s/run/systemd/user", root);
    user_dir(dirs[k++], PATH_MAX, "XDG_DATA_HOME", ".local/share", "systemd/user");
    for (i = 0; i < 4; i++)
        snprintf(dirs[k++], PATH_MAX, "%.3000s%s", root, sys[i]);
    for (i = 0; i < k; i++) {
        if ((size_t)snprintf(out, n, "%.3800s/%.255s", dirs[i], unit) >= n) continue;
        if (lstat(out, &st) == 0) return 0;
    }
    return -1;
}

__attribute__((unused)) static int user_unit_masked(const char *path) {
    char r[PATH_MAX];
    return realpath(path, r) && strcmp(r, "/dev/null") == 0;
}

#define USER_INSTALL_MAX 16

/* [Install] WantedBy=/RequiredBy= as "<target>.wants"/"<target>.requires";
 * an empty assignment resets the list, as in systemd. Returns the count. */
__attribute__((unused)) static int user_install_dirs(const char *path, char out[][300]) {
    FILE *f = fopen(path, "re");
    char line[1024];
    int n = 0, inst = 0;
    if (!f) return 0;
    while (fgets(line, sizeof line, f)) {
        char *l = line, *eq, *e;
        line[strcspn(line, "\r\n")] = '\0';
        while (*l == ' ' || *l == '\t') l++;
        for (e = l + strlen(l); e > l && (e[-1] == ' ' || e[-1] == '\t'); ) *--e = '\0';
        if (*l == '[') { inst = strcmp(l, "[Install]") == 0; continue; }
        if (!inst || !(eq = strchr(l, '='))) continue;
        for (e = eq; e > l && (e[-1] == ' ' || e[-1] == '\t'); ) e--;
        *e = '\0';
        char *v = eq + 1;
        while (*v == ' ' || *v == '\t') v++;
        const char *kind = strcmp(l, "WantedBy") == 0 ? "wants"
                         : strcmp(l, "RequiredBy") == 0 ? "requires" : NULL;
        if (!kind) continue;
        if (!*v) { n = 0; continue; }
        char *save = NULL, *t;
        for (t = strtok_r(v, " \t", &save); t && n < USER_INSTALL_MAX; t = strtok_r(NULL, " \t", &save))
            snprintf(out[n++], 300, "%s.%s", t, kind);
    }
    fclose(f);
    return n;
}

/* 1 if some ~/.config/systemd/user/<x>.wants|.requires/ holds the unit;
 * with `rm`, unlink every such link instead */
__attribute__((unused)) static int user_links(const char *unit, int rm) {
    char conf[PATH_MAX], p[PATH_MAX];
    struct dirent *de;
    struct stat st;
    int found = 0;
    user_conf_dir(conf, sizeof conf);
    DIR *d = opendir(conf);
    if (!d) return 0;
    while ((de = readdir(d))) {
        if (!ends_with(de->d_name, ".wants") && !ends_with(de->d_name, ".requires")) continue;
        snprintf(p, sizeof p, "%.3500s/%.255s/%.255s", conf, de->d_name, unit);
        /* removing: unlink outright, no lstat first to race against */
        if (rm ? unlink(p) != 0 : lstat(p, &st) != 0) continue;
        found = 1;
        if (rm) fprintf(stderr, "Removed \"%s\".\n", p);
    }
    closedir(d);
    return found;
}

/* 1 = linked, 0 = nothing to link, -1 = failed */
__attribute__((unused)) static int user_enable(const char *unit) {
    char path[PATH_MAX], conf[PATH_MAX], dirs[USER_INSTALL_MAX][300], d[PATH_MAX], link[PATH_MAX];
    int i, n;
    if (user_unit_path(unit, path, sizeof path) != 0) {
        fprintf(stderr, "Failed to enable unit: Unit file %s does not exist.\n", unit);
        return -1;
    }
    if (user_unit_masked(path)) {
        fprintf(stderr, "Failed to enable unit: Unit %s is masked.\n", unit);
        return -1;
    }
    n = user_install_dirs(path, dirs);
    if (n == 0) {
        fprintf(stderr, "The unit files have no installation config (WantedBy=, RequiredBy=); "
                "%s was not enabled.\n", unit);
        return 0;
    }
    user_conf_dir(conf, sizeof conf);
    for (i = 0; i < n; i++) {
        snprintf(d, sizeof d, "%.3700s/%.299s", conf, dirs[i]);
        snprintf(link, sizeof link, "%.3800s/%.255s", d, unit);
        /* mkdir -p: a fresh home has no ~/.config/systemd/user yet */
        for (char *c = d + 1; *c; c++)
            if (*c == '/') { *c = '\0'; mkdir(d, 0755); *c = '/'; }
        mkdir(d, 0755);
        if (symlink(path, link) == 0)
            fprintf(stderr, "Created symlink '%s' → '%s'.\n", link, path);
        else if (errno != EEXIST) {
            fprintf(stderr, "Failed to enable unit: %s: %s\n", link, strerror(errno));
            return -1;
        }
    }
    return 1;
}

/* enabled / static / disabled / masked, as systemctl prints them */
__attribute__((unused)) static int user_is_enabled(const char *unit) {
    char path[PATH_MAX], dirs[USER_INSTALL_MAX][300];
    if (user_unit_path(unit, path, sizeof path) != 0) {
        fprintf(stderr, "Failed to get unit file state for %s: No such file or directory\n", unit);
        return 1;
    }
    if (user_unit_masked(path))         { printf("masked\n");   return 1; }
    if (user_links(unit, 0))            { printf("enabled\n");  return 0; }
    if (!user_install_dirs(path, dirs)) { printf("static\n");   return 0; }
    printf("disabled\n");
    return 1;
}

static const char power_refused[] = "refused";
__attribute__((unused)) static const char *power_refuse(const char *name, const char *what) {
    fprintf(stderr, "%s %s: not supported under schema-init "
            "(use 'sudo reboot', 'sudo poweroff' or 'sudo shutdown -r now')\n", name, what);
    return power_refused;
}

/* systemd reads a bare number as minutes, so 0 / +00 is now too */
__attribute__((unused)) static int time_is_now(const char *t) {
    if (strcmp(t, "now") == 0) return 1;
    if (*t == '+') t++;
    if (!*t) return 0;
    for (; *t; t++) if (*t != '0') return 0;
    return 1;
}

/* reboot/poweroff/halt -f or --force: schema-ctl's --force, the override its
 * verify gate names. shutdown -f was skip-fsck, not a force. */
static int power_force;

/* Same table as scripts/schema-pi-halt, except there --help/-w/-f go to
 * systemd's own; here there is none, so help and wtmp-only do nothing and -f
 * still asks PID 1 (skipping the verify gate). Nothing is ever pending under schema-init: a delay done
 * now is not what was asked, so it is refused, and -c has nothing to cancel. */
__attribute__((unused)) static const char *power_args(const char *name, int argc, char **argv) {
    int shutdown = strcmp(name, "shutdown") == 0, seen_time = 0, j;
    const char *action = strcmp(name, "reboot") == 0 ? "reboot" : "poweroff";
    for (j = 1; j < argc && shutdown; j++)
        if (argv[j][0] == '-' && argv[j][1] != '-' && strchr(argv[j] + 1, 'c')) return "";
    for (j = 1; j < argc; j++) {
        const char *a = argv[j];
        if (strcmp(a, "--help") == 0 || strcmp(a, "--wtmp-only") == 0) {
            if (a[2] == 'h') printf("%s: under schema-init, '%s' or '%s now' (no delay)\n", name, name, name);
            return "";
        }
        if (strcmp(a, "--reboot") == 0) action = "reboot";
        else if (strcmp(a, "--poweroff") == 0 || strcmp(a, "--halt") == 0) action = "poweroff";
        else if (strcmp(a, "--force") == 0) power_force = !shutdown;
        else if (strcmp(a, "--no-wall") == 0 || strcmp(a, "--no-wtmp") == 0) ;
        else if (a[0] == '-' && a[1] && a[1] != '-') {
            for (const char *c = a + 1; *c; c++) {
                if (*c == 'w') return "";
                if (*c == 'r') action = "reboot";
                else if (strchr("pPhH", *c)) action = "poweroff";
                else if (*c == 'f') power_force = !shutdown;
                else if (!strchr("ndif", *c)) return power_refuse(name, a);
            }
        }
        else if (a[0] == '-') return power_refuse(name, a);
        /* the first word is the time; any after it is the wall message, which
         * nobody gets, but the power action itself is the one asked for */
        else if (!shutdown) return power_refuse(name, a);
        else if (!seen_time) { if (!time_is_now(a)) return power_refuse(name, a); seen_time = 1; }
    }
    if (shutdown && !seen_time) return power_refuse(name, "without a time (systemd's default is +1 minute)");
    return action;
}

/* reboot/poweroff/halt/shutdown are symlinks to systemctl, so they land here
 * too; so do `systemctl reboot|poweroff|halt`. PID 1's control socket takes
 * reboot and poweroff. Returns the schema-ctl verb, "" for a no-op,
 * power_refused, or NULL when this is not a power request. */
__attribute__((unused)) static const char *power_action(int argc, char **argv) {
    const char *base = strrchr(argv[0], '/');
    base = base ? base + 1 : argv[0];
    int j, force = 0;
    power_force = 0;
    if (strcmp(base, "reboot") == 0 || strcmp(base, "poweroff") == 0 || strcmp(base, "halt") == 0 ||
        strcmp(base, "shutdown") == 0)
        return power_args(base, argc, argv);
    for (j = 1; j < argc; j++)
        if (strcmp(argv[j], "--force") == 0 || (argv[j][0] == '-' && argv[j][1] != '-' && strchr(argv[j] + 1, 'f')))
            force = 1;
    for (j = 1; j < argc; j++) {
        if (argv[j][0] == '-') continue;
        power_force = force;
        if (strcmp(argv[j], "reboot") == 0) return "reboot";
        if (strcmp(argv[j], "poweroff") == 0 || strcmp(argv[j], "halt") == 0) return "poweroff";
        power_force = 0;
        return NULL;
    }
    return NULL;
}


/* A template instance (akmods@<kver>.service) has no .svc: schema-import skips
 * templates. Package scriptlets still start them (95-akmodsposttrans builds
 * the nvidia kmod for a new kernel that way), and the shim used to answer
 * rc=0 having done nothing. A oneshot template whose unit uses only the keys
 * below is run here, once, as systemd would; anything else is refused aloud. */
#define INST_MAX_CMDS 16
#define INST_MAX_ARGS 32
#define INST_MAX_WANTS 8
/* how deep Wants= is followed: a cycle stops here, as it would at a unit
 * already in systemd's transaction */
#define INST_MAX_DEPTH 4

struct inst_cmd { int ignore_fail; int argc; char *argv[INST_MAX_ARGS + 1]; };
/* want_late: also named in Before=, so started after the job, not before it */
struct inst_unit {
    int ncmd, remain, nwants;
    struct inst_cmd cmd[INST_MAX_CMDS];
    char want[INST_MAX_WANTS][256];
    int want_late[INST_MAX_WANTS];
};

__attribute__((unused)) static void shim_note(int prio, const char *fmt, const char *a, const char *b) {
    fprintf(stderr, "systemctl: ");
    fprintf(stderr, fmt, a, b ? b : "");
    fputc('\n', stderr);
    /* scriptlets often send our stderr to /dev/null (95-akmodsposttrans does) */
    openlog("schema-systemctl", 0, LOG_DAEMON);
    syslog(prio, fmt, a, b ? b : "");
    closelog();
}

/* "akmods@7.3.6.service" -> prefix "akmods", inst "7.3.6"; 0 = an instance */
__attribute__((unused)) static int inst_split(const char *unit, char *prefix, size_t pn,
                                              char *inst, size_t in) {
    char base[256];
    const char *at;
    size_t len = strlen(unit);
    if (len >= sizeof base) return -1;
    memcpy(base, unit, len + 1);
    if (ends_with(base, ".service")) base[len - 8] = '\0';
    else {
        /* systemd adds .service unless the name ends in another unit type;
         * an instance like a kernel version has dots of its own */
        static const char *types[] = { ".socket", ".timer", ".path", ".target", ".mount",
            ".automount", ".swap", ".slice", ".scope", ".device", NULL };
        int t;
        for (t = 0; types[t]; t++) if (ends_with(base, types[t])) return -1;
    }
    if (strchr(base, '/')) return -1;
    at = strchr(base, '@');
    if (!at || at == base || !at[1] || strchr(at + 1, '@')) return -1;
    if ((size_t)(at - base) >= pn || strlen(at + 1) >= in) return -1;
    snprintf(prefix, pn, "%.*s", (int)(at - base), base);
    snprintf(inst, in, "%s", at + 1);
    return 0;
}

/* systemd's unit_name_unescape: \xNN, and '-' stands for '/' */
__attribute__((unused)) static void inst_unescape(const char *in, char *out, size_t n) {
    size_t k = 0;
    while (*in && k + 1 < n) {
        unsigned v;
        if (in[0] == '\\' && in[1] == 'x' && sscanf(in + 2, "%2x", &v) == 1 && in[2] && in[3]) {
            out[k++] = (char)v; in += 4;
        } else {
            out[k++] = *in == '-' ? '/' : *in; in++;
        }
    }
    out[k] = '\0';
}

/* the template file, in systemd's system search order; 0 = found and no
 * drop-in that could change what it runs */
__attribute__((unused)) static int inst_template(const char *prefix, const char *inst,
                                                 char *out, size_t n) {
    static const char *dirs[] = { "/etc/systemd/system", "/run/systemd/system",
        "/usr/local/lib/systemd/system", "/usr/lib/systemd/system" };
    const char *root = getenv("SCHEMA_UNIT_ROOT");
    char p[PATH_MAX];
    int i, found = 0;
    if (!root) root = "";
    for (i = 0; i < 4; i++) {
        snprintf(p, sizeof p, "%s%s/%s@%s.service", root, dirs[i], prefix, inst);
        if (access(p, F_OK) == 0) return -1;
        snprintf(p, sizeof p, "%s%s/%s@.service.d", root, dirs[i], prefix);
        if (access(p, F_OK) == 0) return -1;
        snprintf(p, sizeof p, "%s%s/%s@%s.service.d", root, dirs[i], prefix, inst);
        if (access(p, F_OK) == 0) return -1;
        snprintf(p, sizeof p, "%s%s/%s@.service", root, dirs[i], prefix);
        if (!found && access(p, R_OK) == 0) { snprintf(out, n, "%s", p); found = 1; }
    }
    if (!found) return -1;
    /* its commands run as root: trust it as the .svc loader trusts a .svc.
     * The file it resolves to must be a regular file, and it and every
     * directory above it root-owned and writable by no one else, so no one
     * can swap it or a directory on its path. The euid counts as root only
     * under the test hook (SCHEMA_UNIT_ROOT), and the walk stops there. */
    char real[PATH_MAX], top[PATH_MAX] = "/";
    struct stat st;
    if (stat(out, &st) != 0) return -1;
    if (!S_ISREG(st.st_mode)) return -3;
    if (!realpath(out, real)) return -2;
    if (*root && !realpath(root, top)) return -2;
    for (;;) {
        if (stat(real, &st) != 0 || (st.st_mode & 022) ||
            (st.st_uid != 0 && !(*root && st.st_uid == geteuid())))
            return -2;
        if (strcmp(real, top) == 0 || strcmp(real, "/") == 0) break;
        char *slash = strrchr(real, '/');
        if (slash == real) slash[1] = '\0';
        else *slash = '\0';
    }
    /* hand back the checked path, not the one that resolved to it: a path
     * with no symlink in it, all of it root's, is the file inst_load opens */
    if (!realpath(out, real)) return -2;
    snprintf(out, n, "%s", real);
    return 0;
}

/* specifiers in one word; NULL = one this runner doesn't know */
__attribute__((unused)) static char *inst_expand(const char *w, const char *prefix, const char *inst) {
    char ui[256], up[256], out[1024];
    size_t k = 0;
    inst_unescape(inst, ui, sizeof ui);
    inst_unescape(prefix, up, sizeof up);
    for (; *w; w++) {
        char tmp[600];
        const char *add = tmp;
        if (*w != '%') { tmp[0] = *w; tmp[1] = '\0'; }
        else switch (*++w) {
            case 'i': add = inst; break;
            case 'I': add = ui; break;
            case 'p': add = prefix; break;
            case 'P': add = up; break;
            case 'n': snprintf(tmp, sizeof tmp, "%s@%s.service", prefix, inst); break;
            case 'N': snprintf(tmp, sizeof tmp, "%s@%s", prefix, inst); break;
            case '%': add = "%"; break;
            default: return NULL;
        }
        size_t l = strlen(add);
        if (k + l >= sizeof out) return NULL;
        memcpy(out + k, add, l); k += l;
    }
    out[k] = '\0';
    return strdup(out);
}

/* one Exec*= value -> argv, systemd quoting; -1 = refused */
__attribute__((unused)) static int inst_parse_exec(const char *v, struct inst_cmd *c,
                                                   const char *prefix, const char *inst) {
    char word[1024];
    memset(c, 0, sizeof *c);
    for (; *v == '-' || *v == '@' || *v == ':' || *v == '+' || *v == '!'; v++) {
        if (*v != '-') return -1;
        c->ignore_fail = 1;
    }
    while (*v) {
        size_t k = 0;
        int any = 0;
        while (*v == ' ' || *v == '\t') v++;
        if (!*v) break;
        while (*v && *v != ' ' && *v != '\t') {
            char q = 0;
            if (*v == '"' || *v == '\'') q = *v++;
            any = 1;
            for (; *v && (q ? *v != q : (*v != ' ' && *v != '\t' && *v != '"' && *v != '\'')); v++) {
                char ch = *v;
                if (ch == '$') { if (v[1] != '$') return -1; v++; }
                if (ch == '\\') {
                    ch = *++v;
                    if (ch == 'n') ch = '\n';
                    else if (ch == 't') ch = '\t';
                    /* \xNN, octal, \; ... : refused rather than half-decoded */
                    else if (ch != '\\' && ch != '"' && ch != '\'' && ch != ' ') return -1;
                }
                if (k + 1 >= sizeof word) return -1;
                word[k++] = ch;
            }
            if (q) { if (*v != q) return -1; v++; }
        }
        if (!any) continue;
        word[k] = '\0';
        if (c->argc >= INST_MAX_ARGS) return -1;
        if (!(c->argv[c->argc] = inst_expand(word, prefix, inst))) return -1;
        c->argc++;
    }
    return c->argc > 0 && c->argv[0][0] == '/' ? 0 : -1;
}

/* the commands to run, Pre then Start then Post; NULL reason = ok, else the
 * first thing that makes the runner refuse the unit */
__attribute__((unused)) static const char *inst_load(const char *path, const char *prefix,
                                                     const char *inst, struct inst_unit *u) {
    static char why[300];
    static const char *unit_ok[] = { "Description", "Documentation", "After", "Before",
                                     "Wants", NULL };
    static const char *svc_ok[] = { "Type", "RemainAfterExit", "ExecStartPre", "ExecStart",
                                    "ExecStartPost", NULL };
    struct inst_cmd pre[INST_MAX_CMDS], start[INST_MAX_CMDS], post[INST_MAX_CMDS];
    char before[INST_MAX_WANTS * 2][256];
    int np = 0, ns = 0, npost = 0, nbefore = 0, oneshot = 0, i;
    char line[2048], sect[64] = "";
    struct stat st;
    /* the path inst_template checked; no symlink, and the same checks on
     * what was opened, so the file read is the file that was judged */
    int fd = open(path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return "unreadable";
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || (st.st_mode & 022) ||
        (st.st_uid != 0 && !(getenv("SCHEMA_UNIT_ROOT") && st.st_uid == geteuid()))) {
        close(fd);
        return "a file that changed under the trust check";
    }
    FILE *f = fdopen(fd, "r");
    if (!f) { close(fd); return "unreadable"; }
    memset(u, 0, sizeof *u);
    while (fgets(line, sizeof line, f)) {
        char *k = line, *v, *e;
        line[strcspn(line, "\r\n")] = '\0';
        while (*k == ' ' || *k == '\t') k++;
        if (!*k || *k == '#' || *k == ';') continue;
        if (line[strlen(line) - 1] == '\\') { fclose(f); return "continued line"; }
        if (*k == '[') {
            char *close = strchr(k, ']');
            if (close) close[1] = '\0';
            snprintf(sect, sizeof sect, "%.63s", k);
            continue;
        }
        if (!(v = strchr(k, '='))) continue;
        for (e = v; e > k && (e[-1] == ' ' || e[-1] == '\t'); e--) ;
        *e = '\0';
        for (v++; *v == ' ' || *v == '\t'; v++) ;
        const char **ok = strcmp(sect, "[Unit]") == 0 ? unit_ok
                        : strcmp(sect, "[Service]") == 0 ? svc_ok : NULL;
        if (!ok) continue;
        for (i = 0; ok[i] && strcmp(ok[i], k) != 0; i++) ;
        if (!ok[i]) { snprintf(why, sizeof why, "%s= in %s", k, sect); fclose(f); return why; }
        if (strcmp(k, "Type") == 0) oneshot = strcmp(v, "oneshot") == 0;
        if (strcmp(k, "RemainAfterExit") == 0)
            u->remain = !strcmp(v, "yes") || !strcmp(v, "true") || !strcmp(v, "1") || !strcmp(v, "on");
        /* Wants= pulls units in; Before= decides which of them start after the
         * job. After= needs nothing: the wanted units already start first, and
         * ordering against a unit not in this job does nothing in systemd either. */
        if (strcmp(k, "Wants") == 0 || strcmp(k, "Before") == 0) {
            int w = k[0] == 'W';
            char *tok, *save = NULL;
            if (!*v) { if (w) u->nwants = 0; else nbefore = 0; }
            for (tok = strtok_r(v, " \t", &save); tok; tok = strtok_r(NULL, " \t", &save)) {
                char *x = inst_expand(tok, prefix, inst);
                if (!x || strlen(x) >= sizeof before[0] ||
                    (w ? u->nwants >= INST_MAX_WANTS : nbefore >= INST_MAX_WANTS * 2)) {
                    free(x);
                    snprintf(why, sizeof why, "%s=%.200s", k, tok); fclose(f); return why;
                }
                snprintf(w ? u->want[u->nwants++] : before[nbefore++], sizeof before[0], "%s", x);
                free(x);
            }
            continue;
        }
        if (strncmp(k, "ExecStart", 9) != 0) continue;
        struct inst_cmd *list = k[9] == '\0' ? start : strcmp(k + 9, "Pre") == 0 ? pre : post;
        int *cnt = k[9] == '\0' ? &ns : strcmp(k + 9, "Pre") == 0 ? &np : &npost;
        if (!*v) { *cnt = 0; continue; }
        if (*cnt >= INST_MAX_CMDS || inst_parse_exec(v, &list[*cnt], prefix, inst) != 0) {
            snprintf(why, sizeof why, "%s=%.200s", k, v); fclose(f); return why;
        }
        (*cnt)++;
    }
    fclose(f);
    if (!oneshot) return "not Type=oneshot";
    if (!ns) return "no ExecStart=";
    if (np + ns + npost > INST_MAX_CMDS) return "too many commands";
    for (i = 0; i < np; i++) u->cmd[u->ncmd++] = pre[i];
    for (i = 0; i < ns; i++) u->cmd[u->ncmd++] = start[i];
    for (i = 0; i < npost; i++) u->cmd[u->ncmd++] = post[i];
    for (i = 0; i < u->nwants; i++) {
        int b;
        for (b = 0; b < nbefore; b++)
            if (strcmp(u->want[i], before[b]) == 0) u->want_late[i] = 1;
    }
    return NULL;
}

__attribute__((unused)) static const char *inst_log_path(void) {
    const char *e = getenv("SCHEMA_INSTANCE_LOG");
    return (e && *e) ? e : "/var/log/schema-init/systemctl-instances.log";
}

/* in a forked child: callers (rpm scriptlets) leave fds open without
 * CLOEXEC, and neither a command nor a detached job may keep them. keep (a
 * lock the child must go on holding) survives; -1 for none. */
static void shim_close_from_3(int keep) {
    if (keep < 3 ? close_range(3, ~0U, 0) == 0
                 : (keep == 3 || close_range(3, keep - 1, 0) == 0) &&
                   close_range(keep + 1, ~0U, 0) == 0) return;
    DIR *d = opendir("/proc/self/fd");          /* no close_range (kernel < 5.9, seccomp) */
    if (!d) {                                    /* nor /proc (build chroot): every possible fd */
        long max = sysconf(_SC_OPEN_MAX);
        for (int fd = 3; fd < (max > 0 ? max : 65536); fd++) if (fd != keep) close(fd);
        return;
    }
    int dfd = dirfd(d);
    for (struct dirent *de; (de = readdir(d)); ) {
        int fd = atoi(de->d_name);
        if (fd > 2 && fd != dfd && fd != keep) close(fd);
    }
    closedir(d);
}

/* a blocking start interrupted (Ctrl-C, SIGTERM to systemctl): the command
 * is in its own group, so pass the signal on and stop the job, rather than
 * leave it running without the lock that keeps a second start out */
static volatile sig_atomic_t inst_cur_pg, inst_interrupted;
static char inst_stop_path[PATH_MAX];
static void inst_on_signal(int sig) {
    int fd;
    inst_interrupted = 1;
    if (inst_cur_pg > 1) kill(-inst_cur_pg, sig);
    if ((fd = open(inst_stop_path, O_WRONLY | O_CREAT | O_CLOEXEC, 0644)) >= 0) close(fd);
}

/* the commands in order, as systemd's manager would: clean env, cwd /, stdin
 * /dev/null, output to the log; a failure stops the rest unless '-'. Each
 * command leads a process group, named in <base>.pid while it runs, so a stop
 * can signal all of it; a stop (<base>.stop) ends the job, rc 1. */
__attribute__((unused)) static int inst_exec_all(const struct inst_unit *u, const char *unit,
                                                 const char *base) {
    static const int sigs[] = { SIGINT, SIGTERM, SIGHUP };
    struct sigaction sa, old[3];
    char pidp[PATH_MAX], stopp[PATH_MAX];
    int i, rc = 0, logfd = open(inst_log_path(), O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0640);
    snprintf(pidp, sizeof pidp, "%s.pid", base);
    snprintf(stopp, sizeof stopp, "%s.stop", base);
    snprintf(inst_stop_path, sizeof inst_stop_path, "%s", stopp);
    inst_cur_pg = 0;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = inst_on_signal;
    sigemptyset(&sa.sa_mask);
    for (i = 0; i < 3; i++) {
        sigaction(sigs[i], NULL, &old[i]);
        /* a detached job ignores SIGHUP: keep that */
        if (old[i].sa_handler != SIG_IGN) sigaction(sigs[i], &sa, NULL);
    }
    for (i = 0; i <= u->ncmd; i++) {
        if (inst_interrupted || access(stopp, F_OK) == 0) {
            if (logfd >= 0) dprintf(logfd, "%s: stopped\n", unit);
            rc = 1;
            break;
        }
        if (i == u->ncmd) break;
        pid_t pid = fork();
        if (pid < 0) { rc = 1; break; }
        if (pid == 0) {
            setpgid(0, 0);
            for (int k = 0; k < 3; k++) sigaction(sigs[k], &old[k], NULL);
            int dn = open("/dev/null", O_RDWR);
            if (dn >= 0) dup2(dn, 0);
            if (logfd >= 0) { dup2(logfd, 1); dup2(logfd, 2); }
            if (chdir("/") != 0) _exit(127);
            umask(022);
            shim_close_from_3(-1);
            clearenv();
            setenv("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin", 1);
            setenv("LANG", "C.UTF-8", 1);
            execv(u->cmd[i].argv[0], u->cmd[i].argv);
            _exit(127);
        }
        /* both sides set it: a stop that reads the pid file must find the group */
        setpgid(pid, pid);
        inst_cur_pg = pid;
        FILE *pf = fopen(pidp, "w");
        if (pf) { fprintf(pf, "%d\n", (int)pid); fclose(pf); }
        /* wait without reaping, drop the pid file, then reap: until then the
         * pid can't be reused, so a stop never signals someone else's group */
        siginfo_t si;
        int w, st;
        while ((w = waitid(P_PID, pid, &si, WEXITED | WNOWAIT)) < 0 && errno == EINTR) ;
        unlink(pidp);
        inst_cur_pg = 0;
        while (waitpid(pid, &st, 0) < 0 && errno == EINTR) ;
        if (w < 0) { rc = 1; break; }
        int ok = WIFEXITED(st) && WEXITSTATUS(st) == 0;
        if (logfd >= 0)
            dprintf(logfd, "%s: %s exited %d\n", unit, u->cmd[i].argv[0],
                    WIFEXITED(st) ? WEXITSTATUS(st) : 128 + WTERMSIG(st));
        /* a command a stop killed fails: the top of the loop says stopped */
        if (!ok && !u->cmd[i].ignore_fail && !inst_interrupted && access(stopp, F_OK) != 0) {
            rc = 1;
            break;
        }
    }
    for (i = 0; i < 3; i++) sigaction(sigs[i], &old[i], NULL);
    if (logfd >= 0) close(logfd);
    return rc;
}

/* /run: an instance's lock, last result and RemainAfterExit "active" mark
 * last until reboot, as systemd's job and unit state do */
__attribute__((unused)) static const char *inst_run_dir(void) {
    const char *e = getenv("SCHEMA_INSTANCE_RUN_DIR");
    if (e && *e) return e;
    mkdir("/run/schema-init", 0755);
    return "/run/schema-init/instances";
}

static int inst_run_d(const char *unit, int no_block, int restart, int depth);

/* one Wants= unit, started as `systemctl start` would, waiting for it. Wants=
 * is best effort, as in systemd: whatever happens to it, the job goes on. */
__attribute__((unused)) static void inst_want(const char *unit, const char *by, int depth) {
    char name[256];
    if (strchr(unit, '@') && inst_run_d(unit, 0, 0, depth + 1) >= 0) return;
    if (ends_with(unit, ".timer") || ends_with(unit, ".socket")) {
        /* as `systemctl start` treats them: starting would fire the job */
        shim_note(LOG_NOTICE, "%s: wanted by %s, a timer or socket, not started", unit, by);
        return;
    }
    if (unit_supported(unit)) {
        svc_name_for(unit, name, sizeof name);
        if (svc_exists(name)) {
            if (!ctl_is_active(name)) run_ctl("start", name);
            return;
        }
    }
    shim_note(LOG_NOTICE, "%s: wanted by %s, not managed by schema-init, skipped", unit, by);
}

/* the job, with the lock held: its result for anyone waiting on it. A stop
 * while it ran leaves it inactive: RemainAfterExit marks only a finished job. */
__attribute__((unused)) static int inst_job(const struct inst_unit *u, const char *name,
                                            const char *base, int depth) {
    char p[PATH_MAX], stopp[PATH_MAX];
    int i, rc;
    snprintf(stopp, sizeof stopp, "%s.stop", base);
    if (depth >= INST_MAX_DEPTH && u->nwants)
        shim_note(LOG_WARNING, "%s: Wants= nested too deep, not followed%s", name, NULL);
    /* a stop while a wanted unit starts lets that unit finish, as systemd
     * would (it is a unit of its own), and this job doesn't start */
    for (i = 0; depth < INST_MAX_DEPTH && i < u->nwants; i++)
        if (!u->want_late[i] && !inst_interrupted && access(stopp, F_OK) != 0)
            inst_want(u->want[i], name, depth);
    rc = inst_exec_all(u, name, base);
    snprintf(p, sizeof p, "%s.rc", base);
    FILE *f = fopen(p, "w");
    if (f) { fprintf(f, "%d\n", rc); fclose(f); }
    snprintf(p, sizeof p, "%s.active", base);
    if (rc == 0 && u->remain) { int fd = open(p, O_WRONLY | O_CREAT, 0644); if (fd >= 0) close(fd); }
    for (i = 0; rc == 0 && depth < INST_MAX_DEPTH && i < u->nwants; i++)
        if (u->want_late[i] && !inst_interrupted && access(stopp, F_OK) != 0)
            inst_want(u->want[i], name, depth);
    return rc;
}

/* the instances whose lock this process holds, outermost first: a Wants=
 * chain that comes back to one of them is a cycle, not a job to wait for */
static char inst_held[INST_MAX_DEPTH + 2][300];
static int inst_nheld;

/* start/restart of a template instance. -1 = not an instance (caller goes
 * on); else systemctl's rc. A unit the runner refuses exits 0 with the
 * reason, as any other unmanaged unit does: a %pre that fails aborts the
 * package. A start while the job runs is that job: --no-block returns at
 * once, a blocking start waits for its result, unless this process holds
 * that lock itself (a Wants= cycle): then running counts as started. */
static int inst_run_d(const char *unit, int no_block, int restart, int depth) {
    char prefix[128], inst[128], path[PATH_MAX], name[300], base[PATH_MAX], p[PATH_MAX];
    struct inst_unit u;
    const char *why, *dir;
    if (inst_split(unit, prefix, sizeof prefix, inst, sizeof inst) != 0) return -1;
    snprintf(name, sizeof name, "%s@%s.service", prefix, inst);
    int t = inst_template(prefix, inst, path, sizeof path);
    if (t == -2) {
        shim_note(LOG_WARNING, "%s: not run, %s or a directory above it is not root-owned "
                  "or is writable by others", name, path);
        return 0;
    }
    if (t == -3) {
        shim_note(LOG_WARNING, "%s: not run, the template is masked%s", name, "");
        return 0;
    }
    if (t != 0) {
        shim_note(LOG_WARNING, "%s: no template unit, or one with a drop-in; not run", name, NULL);
        return 0;
    }
    if ((why = inst_load(path, prefix, inst, &u))) {
        shim_note(LOG_WARNING, "%s: not run, the template has %s", name, why);
        return 0;
    }
    dir = inst_run_dir();
    mkdir(dir, 0755);
    snprintf(base, sizeof base, "%s/%s", dir, name);
    snprintf(p, sizeof p, "%s.active", base);
    if (!restart && access(p, F_OK) == 0) return 0;
    snprintf(p, sizeof p, "%s.lock", base);
    int lfd = open(p, O_WRONLY | O_CREAT | O_CLOEXEC, 0600);
    if (lfd < 0) { shim_note(LOG_WARNING, "%s: cannot open its lock %s", name, p); return 1; }
    if (flock(lfd, LOCK_EX | LOCK_NB) != 0) {
        int rc = 0, k, mine = 0;
        for (k = 0; k < inst_nheld; k++) if (strcmp(inst_held[k], name) == 0) mine = 1;
        shim_note(LOG_NOTICE, "%s: already running%s", name, no_block || mine ? "" : ", waiting for it");
        if (!no_block && !mine) {
            FILE *f;
            if (flock(lfd, LOCK_EX) != 0) rc = 1;
            snprintf(p, sizeof p, "%s.rc", base);
            if (!rc && (f = fopen(p, "r"))) { if (fscanf(f, "%d", &rc) != 1) rc = 1; fclose(f); }
        }
        close(lfd);
        return rc;
    }
    snprintf(p, sizeof p, "%s.active", base);
    unlink(p);
    /* with the lock: a stop mark here is from a job that is over (a stop that
     * came while its Before= units ran, or one whose job was killed) */
    snprintf(p, sizeof p, "%s.stop", base);
    unlink(p);
    shim_note(LOG_NOTICE, "%s: running %s", name, u.cmd[0].argv[0]);
    if (inst_nheld < INST_MAX_DEPTH + 2) snprintf(inst_held[inst_nheld++], sizeof inst_held[0], "%s", name);
    if (!no_block) {
        int rc = inst_job(&u, name, base, depth);
        inst_nheld--;
        close(lfd);
        return rc;
    }
    pid_t pid = fork();
    if (pid < 0) { close(lfd); return 1; }
    if (pid == 0) {
        /* detached, so it outlives the rpm transaction that asked for it; the
         * lock fd goes with it. Our caller's stdio must not stay open in it,
         * or a caller reading our output through a pipe waits for the job. */
        int dn = open("/dev/null", O_RDWR);
        if (dn >= 0) { dup2(dn, 0); dup2(dn, 1); dup2(dn, 2); if (dn > 2) close(dn); }
        shim_close_from_3(lfd);
        setsid();
        signal(SIGHUP, SIG_IGN);
        pid_t g = fork();
        if (g < 0) { shim_note(LOG_WARNING, "%s: fork failed, not run%s", name, NULL); _exit(1); }
        if (g > 0) _exit(0);
        _exit(inst_job(&u, name, base, depth));
    }
    inst_nheld--;
    close(lfd);
    int st;
    if (waitpid(pid, &st, 0) < 0 || !WIFEXITED(st) || WEXITSTATUS(st) != 0) return 1;
    return 0;
}

__attribute__((unused)) static int inst_run(const char *unit, int no_block, int restart) {
    return inst_run_d(unit, no_block, restart, 0);
}

/* stop: the instance isn't active any more, so the next start runs it. A job
 * still running is stopped as systemd stops a unit: SIGTERM to the running
 * command's process group, SIGKILL after TimeoutStopSec's default 90 s, and
 * the rest of its commands don't run. Waits up to that long; --no-block
 * leaves the same to a detached helper. */
__attribute__((unused)) static void inst_stop(const char *unit, int no_block) {
    char prefix[128], inst[128], base[PATH_MAX], p[PATH_MAX], stopp[PATH_MAX];
    int lfd, i;
    if (inst_split(unit, prefix, sizeof prefix, inst, sizeof inst) != 0) return;
    snprintf(base, sizeof base, "%s/%s@%s.service", inst_run_dir(), prefix, inst);
    snprintf(p, sizeof p, "%s.active", base);
    unlink(p);
    snprintf(p, sizeof p, "%s.lock", base);
    if ((lfd = open(p, O_WRONLY | O_CLOEXEC)) < 0) return;
    if (flock(lfd, LOCK_EX | LOCK_NB) == 0) { close(lfd); return; }
    snprintf(stopp, sizeof stopp, "%s.stop", base);
    shim_note(LOG_NOTICE, "%s@%s.service: stopping the running job", prefix, inst);
    if (no_block) {
        pid_t pid = fork();
        if (pid != 0) {
            int st;
            if (pid > 0) waitpid(pid, &st, 0);
            close(lfd);
            return;
        }
        int dn = open("/dev/null", O_RDWR);
        if (dn >= 0) { dup2(dn, 0); dup2(dn, 1); dup2(dn, 2); if (dn > 2) close(dn); }
        shim_close_from_3(lfd);
        setsid();
        signal(SIGHUP, SIG_IGN);
        if (fork() != 0) _exit(0);
    }
    /* the pid file names the command running now; the next one finds the mark
     * before it starts. Each round re-reads it and re-marks: a job may be
     * between commands, or have taken the lock just as this stop began. */
    const char *e = getenv("SCHEMA_INSTANCE_STOP_SEC");
    int rounds = (e && atoi(e) > 0 ? atoi(e) : 90) * 10;
    for (i = 0; i < rounds; i++) {
        FILE *f;
        int pg = 0, fd;
        if (i && flock(lfd, LOCK_EX | LOCK_NB) == 0) break;
        if ((fd = open(stopp, O_WRONLY | O_CREAT | O_CLOEXEC, 0644)) >= 0) close(fd);
        snprintf(p, sizeof p, "%s.pid", base);
        if ((f = fopen(p, "r"))) { if (fscanf(f, "%d", &pg) != 1) pg = 0; fclose(f); }
        if (pg > 1 && i == rounds - 1) kill(-pg, SIGKILL);
        else if (pg > 1 && i % 10 == 0) kill(-pg, SIGTERM);
        usleep(100000);
    }
    close(lfd);
    if (no_block) _exit(0);
}

/* `--user show-environment`: no user manager holds an environment here, so report
 * the desktop's own, from this user's oldest process that has a display and a
 * session bus. Anaconda's liveinst exports every line it gets as root: only these
 * names go out, and no value that could smuggle in another line. */
__attribute__((unused)) static int shim_show_environment(void) {
    static const char *names[] = { "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR",
                                   "DBUS_SESSION_BUS_ADDRESS", "XDG_SESSION_TYPE", "XDG_SESSION_ID",
                                   "XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP" };
    enum { N = sizeof names / sizeof names[0], CAP = 1 << 20 };
    const char *proc = getenv("SCHEMA_SHIM_PROC"), *want = getenv("XDG_RUNTIME_DIR");
    if (!proc) proc = "/proc";
    DIR *d = opendir(proc);
    char *buf = malloc(CAP), *best = malloc(CAP);
    unsigned long long best_start = 0;
    size_t best_n = 0, len;
    struct dirent *e;
    while (d && buf && best && (e = readdir(d))) {
        char p[PATH_MAX], st[1024];
        struct stat sb;
        unsigned long long start;
        if (e->d_name[0] < '1' || e->d_name[0] > '9') continue;
        snprintf(p, sizeof p, "%s/%s", proc, e->d_name);
        if (stat(p, &sb) != 0 || sb.st_uid != geteuid()) continue;
        snprintf(p, sizeof p, "%s/%s/stat", proc, e->d_name);
        FILE *f = fopen(p, "r");
        if (!f) continue;
        len = fread(st, 1, sizeof st - 1, f);
        fclose(f);
        st[len] = 0;
        char *q = strrchr(st, ')');   /* comm may hold spaces and parens */
        if (!q || sscanf(q + 1, " %*c %*d %*d %*d %*d %*d %*u %*u %*u %*u %*u %*u %*u %*d %*d %*d %*d %*d %*d %llu", &start) != 1) continue;
        if (best_n && start >= best_start) continue;
        snprintf(p, sizeof p, "%s/%s/environ", proc, e->d_name);
        if (!(f = fopen(p, "r"))) continue;
        len = fread(buf, 1, CAP - 1, f);
        fclose(f);
        buf[len] = 0;
        int display = 0, bus = 0, same = 0;
        for (char *v = buf; v < buf + len; v += strlen(v) + 1) {
            if (strncmp(v, "WAYLAND_DISPLAY=", 16) == 0 || strncmp(v, "DISPLAY=", 8) == 0) display = 1;
            else if (strncmp(v, "DBUS_SESSION_BUS_ADDRESS=", 25) == 0) bus = 1;
            else if (strncmp(v, "XDG_RUNTIME_DIR=", 16) == 0) same = want && strcmp(v + 16, want) == 0;
        }
        if (!display || !bus || !same) continue;
        char *t = best; best = buf; buf = t;
        best_n = len;
        best_start = start;
    }
    if (d) closedir(d);
    for (int i = 0; best_n && i < N; i++) {
        size_t k = strlen(names[i]);
        for (char *v = best; v < best + best_n; v += strlen(v) + 1)
            if (strncmp(v, names[i], k) == 0 && v[k] == '=') {
                const char *c = v;
                while (*c && (unsigned char)*c >= ' ' && *c != 127) c++;
                if (!*c && v[k + 1]) puts(v);
                break;
            }
    }
    free(buf);
    free(best);
    if (!best_n) fprintf(stderr, "systemctl --user: no desktop session found\n");
    return best_n ? 0 : 1;
}

__attribute__((unused)) static int shim_dispatch(int argc, char **argv) {
    shim_user = 0;
    /* a caller with stdio closed would have our lock or log land on 0-2,
     * where a child's dup2 of /dev/null over stdio silently replaces it */
    int nfd;
    while ((nfd = open("/dev/null", O_RDWR)) >= 0 && nfd < 3) ;
    if (nfd > 2) close(nfd);
    const char *power = power_action(argc, argv);
    if (power == power_refused) return 1;
    if (power) return *power ? (run_ctl(power, power_force ? "--force" : NULL) == 0 ? 0 : 1) : 0;
    if (argc < 2) return 0;
    int j;
    int now = 0, global = 0, no_block = 0;
    for (j = 1; j < argc; j++) {
        if (strcmp(argv[j], "--now") == 0) now = 1;
        else if (strcmp(argv[j], "--no-block") == 0) no_block = 1;
        else if (strcmp(argv[j], "--user") == 0) shim_user = 1;
        else if (strcmp(argv[j], "--global") == 0) global = 1;
    }
    if (global) return 0;
    if (shim_user) {
        const char *x = getenv("XDG_RUNTIME_DIR");
        /* root has no schema-user: a scriptlet's --user call stays the no-op it always was */
        if (geteuid() == 0) return 0;
        if (!x || !*x) {
            fprintf(stderr, "systemctl --user: XDG_RUNTIME_DIR is not set\n");
            return 1;
        }
    }
    const char *verb = NULL;
    int verb_idx = 0;
    for (j = 1; j < argc; j++) {
        if (argv[j][0] != '-') { verb = argv[j]; verb_idx = j; break; }
    }
    if (!verb) return 0;
    int i;

    if (shim_user && strcmp(verb, "show-environment") == 0) return shim_show_environment();

    if (shim_user && (strcmp(verb, "enable") == 0 || strcmp(verb, "disable") == 0 ||
                      strcmp(verb, "is-enabled") == 0)) {
        int rc = 0, seen = 0, changed = 0;
        char qn[300], name[256], loaded[64] = { 0 };
        for (i = verb_idx + 1; i < argc; i++) {
            if (argv[i][0] == '-') continue;
            seen = 1;
            if (!unit_supported(argv[i])) {
                fprintf(stderr, "%s: not supported under schema-user, skipped\n", argv[i]);
                if (verb[0] == 'i') { printf("disabled\n"); rc = 1; }
                continue;
            }
            unit_queue_name(argv[i], qn, sizeof qn);
            svc_name_for(argv[i], name, sizeof name);
            if (i < 64) loaded[i] = svc_exists(name);
            if (strcmp(verb, "is-enabled") == 0) {
                if (user_is_enabled(qn)) rc = 1;
            } else if (strcmp(verb, "enable") == 0) {
                int r = user_enable(qn);
                if (r < 0) rc = 1;
                else if (r) changed = 1;
            } else {
                if (now && svc_exists(name)) run_ctl("stop", name);
                user_links(qn, 1);
                changed = 1;
            }
        }
        if (verb[0] == 'i') return seen ? rc : 1;
        if (changed && run_ctl("daemon-reload", NULL) != 0) {
            fprintf(stderr, "systemctl --user: daemon-reload failed; the links are written, "
                    "nothing was (re)loaded\n");
            return 1;
        }
        /* timers and sockets are armed by being loaded, and the reload starts
         * a newly loaded service itself (a oneshot must not run twice): start
         * only one that was already loaded, i.e. enabled but stopped */
        for (i = verb_idx + 1; now && verb[0] == 'e' && i < argc && i < 64; i++) {
            if (argv[i][0] == '-' || !unit_supported(argv[i]) || !loaded[i]) continue;
            if (ends_with(argv[i], ".timer") || ends_with(argv[i], ".socket")) continue;
            svc_name_for(argv[i], name, sizeof name);
            if (svc_exists(name) && !ctl_is_active(name)) run_ctl("start", name);
        }
        return rc;
    }
    /* user presets are Phase 2 (the distro .wants are not imported yet) */
    if (shim_user && strcmp(verb, "preset") == 0) return 0;

    if (strcmp(verb, "enable") == 0 || strcmp(verb, "preset") == 0) {
        int rc = 0;
        for (i = verb_idx + 1; i < argc; i++) {
            if (argv[i][0] == '-') continue;
            if (!unit_supported(argv[i])) continue;
            char name[256], svc[520], off[600], qn[300];
            svc_name_for(argv[i], name, sizeof name);
            if (svc_masked(name)) {
                /* a preset of a masked unit is no error to systemd either */
                if (verb[0] == 'e') {
                    fprintf(stderr, "Failed to enable unit: Unit %s is masked.\n", argv[i]);
                    rc = 1;
                }
                continue;
            }
            /* only a hand-written file is ever saved as .disabled: a generated
             * one was deleted, and the drain makes it again from the queue */
            svc_path(name, "", svc, sizeof svc);
            svc_path(name, ".disabled", off, sizeof off);
            int restored = move_noreplace(off, svc) == 0;
            if (restored) printf("Restored %s from %s\n", svc, off);
            unit_queue_name(argv[i], qn, sizeof qn);
            queue_add(qn);
            if (now && !ends_with(argv[i], ".timer") && !ends_with(argv[i], ".socket") && svc_exists(name)) {
                /* a restored file isn't loaded: add loads and starts it. It fails
                 * if a disable without --now left it loaded; then a start does */
                if (!restored || run_ctl("add", name) != 0) run_ctl("start", name);
            }
        }
        return rc;
    }
    if (strcmp(verb, "disable") == 0) {
        int rc = 0;
        for (i = verb_idx + 1; i < argc; i++) {
            if (argv[i][0] == '-') continue;
            if (!unit_supported(argv[i])) continue;
            char qn[300], name[256], svc[520], off[600];
            svc_name_for(argv[i], name, sizeof name);
            svc_path(name, "", svc, sizeof svc);
            svc_path(name, ".disabled", off, sizeof off);
            /* the bus file stays: Fedora's dbus-broker/dbus-daemon switch disables
             * one of them, and both are dbus.svc here. A socket's listener lives
             * in its service's .svc, which the service still needs */
            int keep = svc_is_bus(name) || ends_with(argv[i], ".socket");
            int have = !keep && access(svc, F_OK) == 0, gen = have && svc_generated(svc);
            if (keep && access(svc, F_OK) == 0)
                fprintf(stderr, "%s: %s left in place (%s)\n", argv[i], svc,
                        svc_is_bus(name) ? "the system bus" : "its service runs from it");
            /* a hand-written file is renamed, never deleted (a package %preun
             * runs this too), and never over the copy already saved; enable
             * puts it back */
            if (have && !gen && move_noreplace(svc, off) != 0) {
                if (errno == EEXIST)
                    fprintf(stderr, "Not disabling %s: %s already holds a saved copy; move one of them aside\n",
                            argv[i], off);
                else
                    fprintf(stderr, "Not disabling %s: %s: %s\n", argv[i], off, strerror(errno));
                rc = 1;
                continue;
            }
            if (have && !gen) printf("Moved %s to %s\n", svc, off);
            unit_queue_name(argv[i], qn, sizeof qn);
            queue_remove(qn);
            if (gen && unlink(svc) == 0) printf("Removed %s\n", svc);
            if (now && !svc_is_bus(name)) run_ctl("stop", name);
        }
        return rc;
    }
    if (!shim_user && (strcmp(verb, "mask") == 0 || strcmp(verb, "unmask") == 0)) {
        int rc = 0, changed = 0;
        for (i = verb_idx + 1; i < argc; i++) {
            if (argv[i][0] == '-') continue;
            if (!unit_supported(argv[i])) continue;
            if (ends_with(argv[i], ".socket") || ends_with(argv[i], ".timer")) {
                fprintf(stderr, "%s: not %sed: schema-init runs it and its service from one .svc; "
                        "%s the service\n", argv[i], verb, verb);
                rc = 1;
                continue;
            }
            char name[256], tw[600];
            svc_name_for(argv[i], name, sizeof name);
            svc_path(name, ".masked", tw, sizeof tw);
            if (verb[0] == 'm') {
                /* the loader skips a .svc with this twin; the importer won't regenerate it */
                int fd = open(tw, O_WRONLY | O_CREAT | O_CLOEXEC, 0644);
                if (fd < 0) { fprintf(stderr, "Failed to mask %s: %s\n", argv[i], strerror(errno)); rc = 1; continue; }
                close(fd);
                printf("Masked %s (%s)\n", argv[i], tw);
                /* a reload drops a masked service from PID 1 and leaves it running
                 * unmanaged, where stop can't reach it and unmask starts a second
                 * copy: only one that was stopped is unloaded now, else at boot */
                if (now && svc_is_bus(name))
                    fprintf(stderr, "%s: not stopping the system bus live; it stays down from next boot\n", argv[i]);
                else if (now && run_ctl("stop", name) == 0) changed = 1;
            } else if (unlink(tw) == 0) {
                /* a queued enable stayed queued while masked: the next drain imports
                 * it. The reload loads one mask --now unloaded (and starts it, as
                 * boot would); one still loaded is unchanged */
                printf("Unmasked %s\n", argv[i]);
                changed = 1;
            }
        }
        if (changed) run_ctl("reload", NULL);
        return rc;
    }
    if (strcmp(verb, "is-enabled") == 0) {
        int rc = 0, seen = 0;
        for (i = verb_idx + 1; i < argc; i++) {
            if (argv[i][0] == '-') continue;
            seen = 1;
            char qn[300], name[256];
            svc_name_for(argv[i], name, sizeof name);
            if (svc_masked(name)) { printf("masked\n"); rc = 1; continue; }
            if (!unit_supported(argv[i])) { printf("disabled\n"); rc = 1; continue; }
            unit_queue_name(argv[i], qn, sizeof qn);
            if (queue_contains(qn) || svc_exists(name)) printf("enabled\n");
            else { printf("disabled\n"); rc = 1; }
        }
        return seen ? rc : 1;
    }
    if (strcmp(verb, "daemon-reload") == 0 || strcmp(verb, "daemon-reexec") == 0) {
        run_ctl(shim_user ? "daemon-reload" : "reload", NULL);
        return 0;
    }
    /* reload of the bus is ReloadConfig, what dbus-broker's ExecReload= does.
     * Falling through would turn it into `schema-ctl restart dbus`: a live
     * restart of the system bus from inside a package transaction. */
    int skip_bus = 0;
    if (!shim_user && (strcmp(verb, "reload") == 0 || strcmp(verb, "reload-or-restart") == 0 ||
                       strcmp(verb, "try-reload-or-restart") == 0)) {
        int bus = 0, other = 0;
        for (i = verb_idx + 1; i < argc; i++) {
            if (argv[i][0] == '-') continue;
            char name[256];
            svc_name_for(argv[i], name, sizeof name);
            if (svc_is_bus(name)) bus = 1;
            else other = 1;
        }
        if (bus) {
            pid_t pid = fork();
            if (pid < 0) return 1;
            if (pid == 0) {
                /* the empty reply ("()") is not the caller's output */
                int dn = open("/dev/null", O_WRONLY);
                if (dn >= 0) { dup2(dn, 1); if (dn != 1) close(dn); }
                execlp("gdbus", "gdbus", "call", "--system", "--dest", "org.freedesktop.DBus",
                       "--object-path", "/org/freedesktop/DBus",
                       "--method", "org.freedesktop.DBus.ReloadConfig", (char *)NULL);
                execlp("dbus-send", "dbus-send", "--system", "--print-reply", "--dest=org.freedesktop.DBus",
                       "/org/freedesktop/DBus", "org.freedesktop.DBus.ReloadConfig", (char *)NULL);
                _exit(127);
            }
            int st, rc = waitpid(pid, &st, 0) < 0 ? 1 : WIFEXITED(st) ? WEXITSTATUS(st) : 1;
            if (!other) return rc;
            skip_bus = 1;
        }
    }
    if (strcmp(verb, "start") == 0 || strcmp(verb, "stop") == 0 ||
        strcmp(verb, "restart") == 0 || strcmp(verb, "try-restart") == 0 ||
        strcmp(verb, "reload") == 0 || strcmp(verb, "reload-or-restart") == 0 ||
        strcmp(verb, "try-reload-or-restart") == 0) {
        const char *ctlverb = verb;
        int reloads = strcmp(verb, "reload") == 0 || strcmp(verb, "reload-or-restart") == 0 ||
                      strcmp(verb, "try-reload-or-restart") == 0;
        int fail = 0;
        if (strcmp(verb, "try-restart") == 0 || reloads)
            ctlverb = "restart";
        for (i = verb_idx + 1; i < argc; i++) {
            if (argv[i][0] == '-') continue;
            int starts = strcmp(verb, "start") == 0 || strcmp(verb, "restart") == 0 ||
                         strcmp(verb, "reload-or-restart") == 0;
            if (!shim_user && strchr(argv[i], '@') && strcmp(verb, "stop") == 0) inst_stop(argv[i], no_block);
            if (starts && !shim_user && strchr(argv[i], '@')) {
                int rc = inst_run(argv[i], no_block, strcmp(verb, "start") != 0);
                if (rc > 0) fail = rc;
                if (rc >= 0) continue;
            }
            /* a timer's .svc is the job itself: start/restart would fire it,
             * stop still stops it */
            if (!unit_supported(argv[i])) {
                if (starts) shim_note(LOG_WARNING, "%s: not managed by schema-init, nothing started", argv[i], NULL);
                continue;
            }
            if ((ends_with(argv[i], ".timer") || ends_with(argv[i], ".socket")) &&
                strcmp(verb, "stop") != 0) continue;
            char name[256];
            svc_name_for(argv[i], name, sizeof name);
            if (skip_bus && svc_is_bus(name)) continue;
            if (!svc_exists(name)) {
                if (starts) shim_note(LOG_WARNING, "%s: no .svc for it, nothing started", argv[i], NULL);
                continue;
            }
            if ((strcmp(verb, "try-restart") == 0 || strcmp(verb, "reload") == 0 ||
                 strcmp(verb, "reload-or-restart") == 0 || strcmp(verb, "try-reload-or-restart") == 0)
                && !ctl_is_active(name)) continue;
            if (reloads) {
                char reply[512];
                int rc = run_ctl_out("reload", name, reply, sizeof reply);
                /* a .svc without exec_reload=/reload_signal= restarts, as every
                 * reload did before; so does a supervisor older than
                 * `reload <svc>`, which re-read its config instead */
                if (!strstr(reply, "cannot-reload") && strncmp(reply, "ok: reload (", 12) != 0) {
                    if (rc != 0) {
                        fputs(reply[0] ? reply : "systemctl: no reply from schema-ctl\n", stderr);
                        fail = 1;
                    }
                    continue;
                }
            }
            run_ctl(ctlverb, name);
        }
        return fail;
    }
    if (strcmp(verb, "is-active") == 0) {
        int rc = 0, seen = 0;
        for (i = verb_idx + 1; i < argc; i++) {
            if (argv[i][0] == '-') continue;
            seen = 1;
            char name[256];
            svc_name_for(argv[i], name, sizeof name);
            if (ctl_is_active(name)) printf("active\n");
            else { printf("inactive\n"); rc = 3; }
        }
        return seen ? rc : 3;
    }
    if (strcmp(verb, "status") == 0) {
        /* schema-ctl status has no per-unit filter, so show the whole table for
           visibility and mirror systemctl's exit convention (3 if a named unit
           is not active, else 0). */
        int rc = 0, seen = 0;
        for (i = verb_idx + 1; i < argc; i++) {
            if (argv[i][0] == '-') continue;
            seen = 1;
            char name[256];
            svc_name_for(argv[i], name, sizeof name);
            if (!ctl_is_active(name)) rc = 3;
        }
        run_ctl("status", NULL);
        return seen ? rc : 0;
    }
    return 0;
}

#endif
