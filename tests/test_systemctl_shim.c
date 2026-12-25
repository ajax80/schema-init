#include "systemctl_shim.h"
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <unistd.h>
#include <sys/stat.h>
#include <fcntl.h>
#include <time.h>
#include <sys/wait.h>

static void test_strip_suffix(void) {
    char b[256];
    assert(strcmp(strip_service_suffix("foo.service", b, sizeof b), "foo") == 0);
    assert(strcmp(strip_service_suffix("foo", b, sizeof b), "foo") == 0);
    assert(strcmp(strip_service_suffix("foo.socket", b, sizeof b), "foo") == 0);
    assert(strcmp(unit_queue_name("foo.socket", b, sizeof b), "foo.socket") == 0);
    assert(strcmp(strip_service_suffix("foo.timer", b, sizeof b), "foo") == 0);
    assert(strcmp(unit_queue_name("foo.timer", b, sizeof b), "foo.timer") == 0);
    assert(strcmp(unit_queue_name("foo.path", b, sizeof b), "foo.path") == 0);
    assert(strcmp(unit_queue_name("foo", b, sizeof b), "foo.service") == 0);
}

static void test_supported(void) {
    assert(unit_supported("foo.service") == 1);
    assert(unit_supported("foo") == 1);
    assert(unit_supported("foo@bar.service") == 0);
    assert(unit_supported("getty@tty1.service") == 0);
    assert(unit_supported("foo.socket") == 1);
    assert(unit_supported("foo@.socket") == 0);
    assert(unit_supported("foo.timer") == 1);
    assert(unit_supported("foo@.timer") == 0);
    assert(unit_supported("foo.path") == 1);
    assert(unit_supported("foo@.path") == 0);
    assert(unit_supported("foo.target") == 0);
    assert(unit_supported("foo.mount") == 0);
    assert(unit_supported("foo.slice") == 0);
    assert(unit_supported("foo.scope") == 0);
}

static char sandbox[256];

/* time(NULL) differences count second boundaries, not elapsed time */
static long long now_ms(void) {
    struct timespec ts;
    assert(clock_gettime(CLOCK_MONOTONIC, &ts) == 0);
    return ts.tv_sec * 1000LL + ts.tv_nsec / 1000000;
}

static void setup_sandbox(void) {
    /* the template runner refuses group-writable templates: Fedora's user
     * umask 0002 would make every test template one */
    umask(022);
    char tmpl[] = "/tmp/shimtestXXXXXX";
    char *d = mkdtemp(tmpl);
    assert(d);
    snprintf(sandbox, sizeof sandbox, "%s", d);
    char state[300], svc[300], unitdir[300];
    snprintf(state, sizeof state, "%s/state", sandbox);
    snprintf(svc, sizeof svc, "%s/svc", sandbox);
    snprintf(unitdir, sizeof unitdir, "%s/units", sandbox);
    mkdir(state, 0755); mkdir(svc, 0755); mkdir(unitdir, 0755);
    setenv("SCHEMA_STATE_DIR", state, 1);
    setenv("SCHEMA_SVC_DIR", svc, 1);
    setenv("SCHEMA_UNIT_DIR", unitdir, 1);
    char noshm[300];
    snprintf(noshm, sizeof noshm, "%s/no-shm", sandbox);
    setenv("SCHEMA_SHM_PATH", noshm, 1);
}

static int run(const char *a, const char *b) {
    char *argv[4]; int n = 0;
    argv[n++] = (char *)"systemctl";
    argv[n++] = (char *)a;
    if (b) argv[n++] = (char *)b;
    argv[n] = NULL;
    return shim_dispatch(n, argv);
}

static int run3(const char *a, const char *b, const char *c) {
    char *argv[5]; int n = 0;
    argv[n++] = (char *)"systemctl";
    argv[n++] = (char *)a;
    if (b) argv[n++] = (char *)b;
    if (c) argv[n++] = (char *)c;
    argv[n] = NULL;
    return shim_dispatch(n, argv);
}

static void write_unit(const char *name) {
    char p[400], *d = getenv("SCHEMA_UNIT_DIR");
    snprintf(p, sizeof p, "%s/%s", d, name);
    FILE *f = fopen(p, "w"); assert(f); fputs("[Service]\n", f); fclose(f);
}

static void test_enable_queue(void) {
    setup_sandbox();
    write_unit("foo.service");
    assert(run("enable", "foo.service") == 0);
    char qp[400];
    snprintf(qp, sizeof qp, "%s/state/pending.list", sandbox);
    FILE *f = fopen(qp, "r"); assert(f);
    char line[400]; int count = 0;
    while (fgets(line, sizeof line, f)) count++;
    fclose(f);
    assert(count == 1);
    /* dedup */
    assert(run("enable", "foo.service") == 0);
    f = fopen(qp, "r"); count = 0;
    while (fgets(line, sizeof line, f)) count++;
    fclose(f);
    assert(count == 1);
    /* is-enabled true */
    assert(run("is-enabled", "foo") == 0);
    /* disable removes */
    assert(run("disable", "foo") == 0);
    assert(run("is-enabled", "foo") == 1);
    /* skip unsupported, still exit 0, not queued */
    assert(run("enable", "foo@bar.service") == 0);
    assert(run("is-enabled", "foo@bar.service") == 1);
    /* preset behaves like enable */
    assert(run("preset", "foo.service") == 0);
    assert(run("is-enabled", "foo") == 0);
    /* a timer is queued under its own name, and disable takes it back */
    assert(run("enable", "bar.timer") == 0);
    assert(run("is-enabled", "bar.timer") == 0);
    assert(run("disable", "bar.timer") == 0);
    assert(run("is-enabled", "bar.timer") == 1);
    /* so is a socket */
    assert(run("enable", "baz.socket") == 0);
    assert(run("is-enabled", "baz.socket") == 0);
    assert(run("disable", "baz.socket") == 0);
    assert(run("is-enabled", "baz.socket") == 1);
}

static void make_ctl_stub(const char *active_name) {
    char p[400];
    snprintf(p, sizeof p, "%s/schema-ctl", sandbox);
    FILE *f = fopen(p, "w"); assert(f);
    fprintf(f,
        "#!/bin/sh\n"
        "echo \"$@\" >> \"%s/ctl.log\"\n"
        "[ \"$1\" = --user ] && shift\n"
        "[ \"$1\" = daemon-reload ] && [ -n \"$SHIM_FAIL_RELOAD\" ] && exit 1\n"
        "if [ \"$1\" = status ]; then\n"
        "  echo 'service.%s.state=FULL_TRUST'\n"
        "  echo 'service.sleeper.state=DORMANT'\n"
        "  echo 'service.handled.state=skipped'\n"
        "fi\n"
        "exit 0\n", sandbox, active_name);
    fchmod(fileno(f), 0755);
    fclose(f);
    char ctl[400];
    snprintf(ctl, sizeof ctl, "%s/schema-ctl", sandbox);
    setenv("SCHEMA_CTL", ctl, 1);
}

static int ctl_log_has(const char *needle) {
    char p[400]; snprintf(p, sizeof p, "%s/ctl.log", sandbox);
    FILE *f = fopen(p, "r"); if (!f) return 0;
    char line[400]; int hit = 0;
    while (fgets(line, sizeof line, f)) if (strstr(line, needle)) { hit = 1; break; }
    fclose(f); return hit;
}

static void test_lifecycle(void) {
    setup_sandbox();
    make_ctl_stub("running");
    char svc[512];
    snprintf(svc, sizeof svc, "%s/svc/running.svc", sandbox);
    FILE *f = fopen(svc, "w"); assert(f); fputs("name=running\n", f); fclose(f);
    assert(run("start", "running.service") == 0);
    assert(ctl_log_has("start running"));
    assert(run("start", "ghost.service") == 0);
    assert(!ctl_log_has("start ghost"));
    assert(run("daemon-reload", NULL) == 0);
    assert(ctl_log_has("reload"));
    assert(run("is-active", "running") == 0);
    assert(run("is-active", "sleeper") == 3);
    assert(run("is-active", "nope") == 3);
    assert(run("is-active", "handled") == 3);   /* schema-user's skip manifest */
    /* a timer: start/restart would fire the job, stop passes through */
    snprintf(svc, sizeof svc, "%s/svc/tick.svc", sandbox);
    f = fopen(svc, "w"); assert(f); fputs("name=tick\non_calendar=00:00\n", f); fclose(f);
    assert(run("start", "tick.timer") == 0);
    assert(run("restart", "tick.timer") == 0);
    assert(!ctl_log_has("tick"));
    assert(run("stop", "tick.timer") == 0);
    assert(ctl_log_has("stop tick"));
    /* a socket is held whenever its .svc is loaded: start is a no-op, stop stops the service */
    snprintf(svc, sizeof svc, "%s/svc/sock.svc", sandbox);
    f = fopen(svc, "w"); assert(f); fputs("name=sock\nlisten=stream:/run/sock\n", f); fclose(f);
    assert(run("start", "sock.socket") == 0);
    assert(run("restart", "sock.socket") == 0);
    assert(!ctl_log_has("sock"));
    assert(run("stop", "sock.socket") == 0);
    assert(ctl_log_has("stop sock"));
}

static void test_flags_and_safety(void) {
    setup_sandbox();
    write_unit("foo.service");
    assert(run3("enable", "--now", "foo.service") == 0);
    assert(run("is-enabled", "foo") == 0);
    assert(run("frobnicate", "foo") == 0);
    char *argv[1] = { (char *)"systemctl" };
    assert(shim_dispatch(1, argv) == 0);
    setup_sandbox();
    write_unit("bar.service");
    assert(run3("--global", "enable", "bar.service") == 0);
    assert(run("is-enabled", "bar") == 1);
    unsetenv("XDG_RUNTIME_DIR");
    assert(run3("--user", "enable", "bar.service") == 1);
    assert(run("is-enabled", "bar") == 1);
    make_ctl_stub("baz");
    char svc[512];
    snprintf(svc, sizeof svc, "%s/svc/baz.svc", sandbox);
    FILE *f = fopen(svc, "w"); assert(f); fputs("name=baz\n", f); fclose(f);
    write_unit("baz.service");
    assert(run3("enable", "--now", "baz.service") == 0);
    assert(ctl_log_has("start baz"));
}

static void ctl_log_clear(void) {
    char p[400]; snprintf(p, sizeof p, "%s/ctl.log", sandbox); unlink(p);
}

static char *sb(const char *rel) {
    static char b[4][512];
    static int k;
    k = (k + 1) % 4;
    snprintf(b[k], sizeof b[k], "%s/%s", sandbox, rel);
    return b[k];
}

static void put(const char *rel, const char *text) {
    char p[512], *c;
    snprintf(p, sizeof p, "%s", sb(rel));
    for (c = p + 1; *c; c++)
        if (*c == '/') { *c = '\0'; mkdir(p, 0755); *c = '/'; }
    FILE *f = fopen(p, "w"); assert(f); fputs(text, f); fclose(f);
}

/* audit 2026-11-12, 1.5 + 1.6 */
static int sb_exists(const char *rel) {
    return access(sb(rel), F_OK) == 0;
}

static int sb_has(const char *rel, const char *text) {
    char buf[256] = "";
    FILE *f = fopen(sb(rel), "r");
    if (!f) return 0;
    size_t n = fread(buf, 1, sizeof buf - 1, f);
    fclose(f);
    buf[n] = '\0';
    return strcmp(buf, text) == 0;
}

/* FNV-1a 64, as schema-import's _stamped() */
static void put_generated(const char *rel, const char *body) {
    unsigned long long h = 0xcbf29ce484222325ULL;
    for (const char *c = body; *c; c++) h = (h ^ (unsigned char)*c) * 0x100000001b3ULL;
    char text[512];
    snprintf(text, sizeof text, "# generated by schema-import fnv=%016llx\n%s", h, body);
    put(rel, text);
}

static void test_disable_and_mask(void) {
    setup_sandbox();
    make_ctl_stub("none");
    /* generated: disable deletes it, and re-enable or a reinstall's preset
     * queues it for the drain to make again; nothing stale comes back */
    put_generated("svc/gen.svc", "name=gen\nexec=/bin/true\n");
    assert(run("disable", "gen.service") == 0);
    assert(!sb_exists("svc/gen.svc") && !sb_exists("svc/gen.svc.disabled"));
    assert(run("enable", "gen.service") == 0 && queue_contains("gen.service"));
    assert(run("disable", "gen.service") == 0 && !queue_contains("gen.service"));
    assert(run("preset", "gen.service") == 0 && queue_contains("gen.service"));
    assert(!sb_exists("svc/gen.svc"));
    /* generated, then tuned: the hash no longer matches, so it is kept */
    put("svc/gen.svc", "# generated by schema-import fnv=0000000000000000\nname=gen\nexec=/bin/true\nmem_limit=1G\n");
    assert(run("disable", "gen.service") == 0);
    assert(!sb_exists("svc/gen.svc") && sb_exists("svc/gen.svc.disabled"));
    unlink(sb("svc/gen.svc.disabled"));

    /* hand-written: renamed, never deleted; enable puts it back */
    put("svc/tuned.svc", "name=tuned\nexec=/bin/v1\n");
    assert(run("disable", "tuned.service") == 0);
    assert(!sb_exists("svc/tuned.svc") && sb_has("svc/tuned.svc.disabled", "name=tuned\nexec=/bin/v1\n"));
    assert(run("disable", "tuned.service") == 0);            /* nothing left to move */
    assert(sb_has("svc/tuned.svc.disabled", "name=tuned\nexec=/bin/v1\n"));
    assert(run("enable", "tuned.service") == 0);
    assert(sb_has("svc/tuned.svc", "name=tuned\nexec=/bin/v1\n") && !sb_exists("svc/tuned.svc.disabled"));
    /* a second hand-written copy never overwrites the saved one */
    assert(run("disable", "tuned.service") == 0);
    put("svc/tuned.svc", "name=tuned\nexec=/bin/v2\n");
    assert(run("disable", "tuned.service") == 1);
    assert(sb_has("svc/tuned.svc.disabled", "name=tuned\nexec=/bin/v1\n"));
    assert(sb_has("svc/tuned.svc", "name=tuned\nexec=/bin/v2\n"));
    unlink(sb("svc/tuned.svc.disabled"));
    /* enable --now of a restored file loads it: add, not a start of nothing */
    assert(run("disable", "tuned.service") == 0);
    ctl_log_clear();
    assert(run3("enable", "--now", "tuned.service") == 0);
    assert(ctl_log_has("add tuned") && !ctl_log_has("start tuned"));

    /* mask: a twin, no stop and no reload (one would orphan it running);
     * stops and unloads only with --now; enable refuses */
    ctl_log_clear();
    assert(run("mask", "tuned.service") == 0);
    assert(sb_exists("svc/tuned.svc.masked"));
    assert(!ctl_log_has("reload") && !ctl_log_has("stop tuned"));
    assert(run("is-enabled", "tuned.service") == 1);
    assert(run("enable", "tuned.service") == 1 && sb_exists("svc/tuned.svc.masked"));
    assert(run("preset", "tuned.service") == 0);
    assert(run("unmask", "tuned.service") == 0 && !sb_exists("svc/tuned.svc.masked"));
    assert(run("is-enabled", "tuned.service") == 0);
    ctl_log_clear();
    assert(run3("mask", "--now", "tuned.service") == 0 && ctl_log_has("stop tuned") && ctl_log_has("reload"));
    assert(run("unmask", "tuned.service") == 0);
    /* never the bus, --now or not */
    put("svc/dbus.svc", "name=dbus\nexec=/bin/true\n");
    ctl_log_clear();
    assert(run3("mask", "--now", "dbus-broker.service") == 0 && sb_exists("svc/dbus.svc.masked"));
    assert(!ctl_log_has("stop") && !ctl_log_has("reload"));
    assert(run3("disable", "--now", "dbus-broker.service") == 0 && !ctl_log_has("stop"));
    assert(sb_exists("svc/dbus.svc") && !sb_exists("svc/dbus.svc.disabled"));
    /* a socket or timer shares its service's .svc: masking it masks nothing,
     * and disabling the socket leaves the service's file */
    put("svc/sock.svc", "name=sock\nexec=/bin/true\n");
    assert(run("mask", "sock.socket") == 1 && !sb_exists("svc/sock.svc.masked"));
    assert(run("mask", "sock.timer") == 1 && !sb_exists("svc/sock.svc.masked"));
    assert(run("disable", "sock.socket") == 0 && sb_exists("svc/sock.svc") && !sb_exists("svc/sock.svc.disabled"));
    assert(run("mask", "foo.target") == 0 && !sb_exists("svc/foo.svc.masked"));
}

static int urun(const char *a, const char *b, const char *c) {
    char *argv[6]; int n = 0;
    argv[n++] = (char *)"systemctl";
    argv[n++] = (char *)"--user";
    argv[n++] = (char *)a;
    if (b) argv[n++] = (char *)b;
    if (c) argv[n++] = (char *)c;
    argv[n] = NULL;
    return shim_dispatch(n, argv);
}

static void fake_proc(const char *pid, const char *start, const char *env, size_t n) {
    char p[256], d[256];
    snprintf(d, sizeof d, "proc/%s", pid);
    mkdir(sb("proc"), 0755); mkdir(sb(d), 0755);
    snprintf(p, sizeof p, "%s/stat", d);
    char st[256];
    /* a comm with a space and ')' in it must not shift the fields */
    snprintf(st, sizeof st, "%s (a b) c) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 %s 0 0\n", pid, start);
    put(p, st);
    snprintf(p, sizeof p, "%s/environ", d);
    FILE *f = fopen(sb(p), "w");
    assert(f && fwrite(env, 1, n, f) == n);
    fclose(f);
}

static void test_show_environment(void) {
    char buf[2048], out[300];
    setup_sandbox();
    setenv("XDG_RUNTIME_DIR", "/run/user/7", 1);
    setenv("SCHEMA_SHIM_PROC", sb("proc"), 1);
    mkdir(sb("proc"), 0755);
    snprintf(out, sizeof out, "%s", sb("out"));
    fflush(stdout);
    int keep = dup(1), fd = open(out, O_CREAT | O_RDWR | O_TRUNC, 0644);
    dup2(fd, 1);
    int none = urun("show-environment", NULL, NULL);
#define E(s) s, sizeof(s) - 1
    /* not the desktop: no display; another runtime dir; a later ssh -X shell */
    fake_proc("10", "5", E("XDG_RUNTIME_DIR=/run/user/7\0DBUS_SESSION_BUS_ADDRESS=unix:path=/b\0"));
    fake_proc("11", "6", E("XDG_RUNTIME_DIR=/run/user/8\0WAYLAND_DISPLAY=wrong\0DBUS_SESSION_BUS_ADDRESS=x\0"));
    fake_proc("9", "900", E("XDG_RUNTIME_DIR=/run/user/7\0DISPLAY=:10\0DBUS_SESSION_BUS_ADDRESS=x\0"));
    fake_proc("300", "70", E("XDG_RUNTIME_DIR=/run/user/7\0WAYLAND_DISPLAY=wayland-0\0LD_PRELOAD=/evil\0"
                             "PATH=/evil\0XAUTHORITY=\0DISPLAY=:0\nLD_PRELOAD=/evil\0NOTWAYLAND_DISPLAY=1\0"
                             "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/7/bus\0"));
    int found = urun("show-environment", NULL, NULL);
    fflush(stdout);
    dup2(keep, 1); close(keep); close(fd);
    FILE *f = fopen(out, "r");
    size_t n = fread(buf, 1, sizeof buf - 1, f);
    buf[n] = 0; fclose(f);
    assert(none == 1 && found == 0);
    assert(strcmp(buf, "WAYLAND_DISPLAY=wayland-0\nXDG_RUNTIME_DIR=/run/user/7\n"
                       "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/7/bus\n") == 0);
    unsetenv("SCHEMA_SHIM_PROC");
}

static void test_user(void) {
    char link[512], tgt[512];
    ssize_t n;
    setup_sandbox();
    make_ctl_stub("up");
    setenv("XDG_RUNTIME_DIR", sb("run"), 1);
    setenv("XDG_CONFIG_HOME", sb("conf"), 1);
    setenv("XDG_DATA_HOME", sb("data"), 1);
    setenv("SCHEMA_UNIT_ROOT", sb("root"), 1);
    put("root/usr/lib/systemd/user/foo.service", "[Unit]\n[Service]\nExecStart=/bin/foo\n[Install]\nWantedBy=default.target\n");
    put("root/usr/lib/systemd/user/bar.service", "[Service]\nExecStart=/bin/bar\n");
    put("root/usr/lib/systemd/user/tick.timer", "[Timer]\nOnCalendar=daily\n[Install]\nWantedBy=timers.target\n");
    put("root/usr/lib/systemd/user/ws.service", "  [Install] \n  WantedBy = default.target  \n");
    put("root/usr/lib/systemd/user/fresh.service", "[Install]\nWantedBy=default.target\n");
    put("root/usr/lib/systemd/user/reset.service",
        "[Install]\nWantedBy=a.target\nWantedBy=\nRequiredBy=b.target\n");
    put("run/schema-user/services/foo.svc", "name=foo\n");
    put("run/schema-user/services/tick.svc", "name=tick\non_calendar=daily\n");
    put("run/schema-user/services/up.svc", "name=up\n");
    put("root/usr/lib/systemd/user/up.service", "[Install]\nWantedBy=default.target\n");
    mkdir(sb("conf"), 0755); mkdir(sb("conf/systemd"), 0755); mkdir(sb("conf/systemd/user"), 0755);
    assert(symlink("/dev/null", sb("conf/systemd/user/masked.service")) == 0);
    /* PID 1's .svc dir and pending queue are never touched */
    put("svc/foo.svc", "name=foo\n");

    assert(urun("is-enabled", "foo", NULL) == 1);
    assert(urun("enable", "--now", "foo.service") == 0);
    snprintf(link, sizeof link, "%s", sb("conf/systemd/user/default.target.wants/foo.service"));
    n = readlink(link, tgt, sizeof tgt - 1); assert(n > 0); tgt[n] = '\0';
    assert(strcmp(tgt, sb("root/usr/lib/systemd/user/foo.service")) == 0);
    assert(ctl_log_has("--user daemon-reload"));
    assert(ctl_log_has("--user start foo"));
    assert(urun("is-enabled", "foo", NULL) == 0);
    assert(access(sb("state/pending.list"), F_OK) != 0);

    /* already up after the reload: no second start */
    ctl_log_clear();
    assert(urun("enable", "--now", "up") == 0);
    assert(ctl_log_has("--user daemon-reload") && !ctl_log_has("start up"));

    /* not loaded before: the reload starts it, a second start would rerun a oneshot */
    ctl_log_clear();
    assert(urun("enable", "--now", "fresh") == 0);
    assert(ctl_log_has("--user daemon-reload") && !ctl_log_has("start fresh"));

    /* whitespace around the section, key and value */
    assert(urun("enable", "ws.service", NULL) == 0);
    assert(access(sb("conf/systemd/user/default.target.wants/ws.service"), F_OK) == 0);

    /* a failed reload fails the enable */
    setenv("SHIM_FAIL_RELOAD", "1", 1);
    assert(urun("disable", "ws.service", NULL) == 1);
    unsetenv("SHIM_FAIL_RELOAD");

    /* a timer is armed by the reload: no start */
    ctl_log_clear();
    assert(urun("enable", "--now", "tick.timer") == 0);
    assert(access(sb("conf/systemd/user/timers.target.wants/tick.timer"), F_OK) == 0);
    assert(ctl_log_has("--user daemon-reload") && !ctl_log_has("start tick"));

    /* no [Install]: static, nothing linked */
    ctl_log_clear();
    assert(urun("enable", "bar", NULL) == 0);
    assert(urun("is-enabled", "bar.service", NULL) == 0);
    assert(!ctl_log_has("daemon-reload"));

    /* an empty WantedBy= resets the list */
    assert(urun("enable", "reset.service", NULL) == 0);
    assert(access(sb("conf/systemd/user/a.target.wants/reset.service"), F_OK) != 0);
    assert(access(sb("conf/systemd/user/b.target.requires/reset.service"), F_OK) == 0);
    assert(urun("is-enabled", "reset", NULL) == 0);

    assert(urun("enable", "masked.service", NULL) == 1);
    assert(urun("is-enabled", "masked", NULL) == 1);
    assert(urun("enable", "nope.service", NULL) == 1);
    assert(urun("is-enabled", "nope.service", NULL) == 1);
    assert(urun("preset", "foo.service", NULL) == 0);

    ctl_log_clear();
    assert(urun("disable", "--now", "foo") == 0);
    assert(access(link, F_OK) != 0);
    assert(ctl_log_has("--user stop foo") && ctl_log_has("--user daemon-reload"));
    assert(urun("is-enabled", "foo", NULL) == 1);
    assert(urun("disable", "reset.service", NULL) == 0);
    assert(access(sb("conf/systemd/user/b.target.requires/reset.service"), F_OK) != 0);

    ctl_log_clear();
    assert(urun("restart", "foo.service", NULL) == 0);
    assert(ctl_log_has("--user restart foo"));
    assert(urun("start", "ghost.service", NULL) == 0);
    assert(!ctl_log_has("ghost"));
    assert(urun("daemon-reload", NULL, NULL) == 0);
    assert(ctl_log_has("--user daemon-reload"));
    assert(urun("is-active", "up", NULL) == 0);
    assert(urun("is-active", "foo", NULL) == 3);
    assert(urun("is-active", "handled", NULL) == 3);
    assert(urun("is-active", "sleeper", NULL) == 3);

    unsetenv("XDG_RUNTIME_DIR");
    assert(urun("start", "foo", NULL) == 1);
    unsetenv("XDG_CONFIG_HOME"); unsetenv("XDG_DATA_HOME"); unsetenv("SCHEMA_UNIT_ROOT");
}

static void test_flag_before_verb(void) {
    setup_sandbox();
    write_unit("foo.service");
    assert(run3("--no-reload", "preset", "foo.service") == 0);
    char qp[400];
    snprintf(qp, sizeof qp, "%s/state/pending.list", sandbox);
    FILE *f = fopen(qp, "r"); assert(f);
    char line[400]; int has_foo = 0, has_preset = 0;
    while (fgets(line, sizeof line, f)) {
        line[strcspn(line, "\n")] = '\0';
        if (strstr(line, "foo.service")) has_foo = 1;
        if (strcmp(line, "preset") == 0) has_preset = 1;
    }
    fclose(f);
    assert(has_foo);
    assert(!has_preset);
    assert(run3("--quiet", "is-enabled", "foo") == 0);
}

static int run_as(const char *argv0, const char *a, const char *b) {
    char *argv[4]; int n = 0;
    argv[n++] = (char *)argv0;
    if (a) argv[n++] = (char *)a;
    if (b) argv[n++] = (char *)b;
    argv[n] = NULL;
    return shim_dispatch(n, argv);
}

static int run_as3(const char *argv0, const char *a, const char *b, const char *c) {
    char *argv[] = { (char *)argv0, (char *)a, (char *)b, (char *)c, NULL };
    return shim_dispatch(4, argv);
}

static void test_power(void) {
    setup_sandbox();
    make_ctl_stub("x");
    ctl_log_clear(); assert(run_as("systemctl", "reboot", NULL) == 0); assert(ctl_log_has("reboot"));
    ctl_log_clear(); assert(run_as("systemctl", "poweroff", NULL) == 0); assert(ctl_log_has("poweroff"));
    ctl_log_clear(); assert(run_as("systemctl", "halt", NULL) == 0); assert(ctl_log_has("poweroff"));
    ctl_log_clear(); assert(run_as("/usr/sbin/reboot", NULL, NULL) == 0); assert(ctl_log_has("reboot"));
    ctl_log_clear(); assert(run_as("poweroff", NULL, NULL) == 0); assert(ctl_log_has("poweroff"));
    ctl_log_clear(); assert(run_as("shutdown", "-r", "now") == 0); assert(ctl_log_has("reboot"));
    ctl_log_clear(); assert(run_as("shutdown", "now", NULL) == 0); assert(ctl_log_has("poweroff"));
    ctl_log_clear(); assert(run_as("shutdown", "-c", NULL) == 0); assert(!ctl_log_has("poweroff") && !ctl_log_has("reboot"));
    ctl_log_clear(); assert(run_as("shutdown", "-h", "now") == 0); assert(ctl_log_has("poweroff"));
    ctl_log_clear(); assert(run_as("shutdown", "+0", NULL) == 0); assert(ctl_log_has("poweroff"));
    ctl_log_clear(); assert(run_as3("shutdown", "-r", "--no-wall", "now") == 0); assert(ctl_log_has("reboot"));
    /* nothing can be pending under schema-init: a delay done now is not what was asked */
    ctl_log_clear(); assert(run_as("shutdown", "+10", NULL) == 1); assert(!ctl_log_has("poweroff"));
    ctl_log_clear(); assert(run_as("shutdown", "-r", "+5") == 1); assert(!ctl_log_has("reboot"));
    ctl_log_clear(); assert(run_as("shutdown", "22:00", NULL) == 1); assert(!ctl_log_has("poweroff"));
    ctl_log_clear(); assert(run_as("shutdown", NULL, NULL) == 1); assert(!ctl_log_has("poweroff"));  /* systemd: +1 min */
    ctl_log_clear(); assert(run_as("shutdown", "-r", NULL) == 1); assert(!ctl_log_has("reboot"));
    ctl_log_clear(); assert(run_as("shutdown", "-k", "now") == 1); assert(!ctl_log_has("poweroff"));
    ctl_log_clear(); assert(run_as("shutdown", "-x", "now") == 1); assert(!ctl_log_has("poweroff"));
    ctl_log_clear(); assert(run_as("shutdown", "\"msg\"", NULL) == 1); assert(!ctl_log_has("poweroff"));  /* not a time */
    /* systemd reads a bare number as minutes: 0 is now (Ansible: -r +0 "Reboot initiated by Ansible") */
    ctl_log_clear(); assert(run_as("shutdown", "-r", "0") == 0); assert(ctl_log_has("reboot"));
    ctl_log_clear(); assert(run_as3("shutdown", "-r", "+00", "Reboot initiated by Ansible") == 0); assert(ctl_log_has("reboot"));
    /* a wall message after an immediate time: done as asked, only nobody is told */
    ctl_log_clear(); assert(run_as3("shutdown", "-r", "now", "kernel update") == 0); assert(ctl_log_has("reboot"));
    ctl_log_clear(); assert(run_as("shutdown", "+5", "kernel update") == 1); assert(!ctl_log_has("poweroff"));
    /* combined short options */
    ctl_log_clear(); assert(run_as("shutdown", "-rn", "now") == 0); assert(ctl_log_has("reboot"));
    ctl_log_clear(); assert(run_as("shutdown", "-hP", "now") == 0); assert(ctl_log_has("poweroff"));
    ctl_log_clear(); assert(run_as("shutdown", "-rk", "now") == 1); assert(!ctl_log_has("reboot"));
    /* -c cancels wherever it is: nothing is ever pending */
    ctl_log_clear(); assert(run_as("shutdown", "+5", "-c") == 0); assert(!ctl_log_has("poweroff"));
    /* help and wtmp-only never power anything off */
    ctl_log_clear(); assert(run_as("poweroff", "--help", NULL) == 0); assert(!ctl_log_has("poweroff"));
    ctl_log_clear(); assert(run_as("halt", "--help", NULL) == 0); assert(!ctl_log_has("poweroff"));
    ctl_log_clear(); assert(run_as("reboot", "-w", NULL) == 0); assert(!ctl_log_has("reboot"));
    ctl_log_clear(); assert(run_as("shutdown", "--help", NULL) == 0); assert(!ctl_log_has("poweroff"));
    /* reboot/poweroff/halt take no time */
    ctl_log_clear(); assert(run_as("reboot", "now", NULL) == 1); assert(!ctl_log_has("reboot"));
    ctl_log_clear(); assert(run_as("halt", "--reboot", NULL) == 0); assert(ctl_log_has("reboot"));
    ctl_log_clear(); assert(run_as("reboot", "-p", NULL) == 0); assert(ctl_log_has("poweroff"));
    /* -f / --force is the verify gate's override: `sudo reboot -f` after a refusal must get through */
    ctl_log_clear(); assert(run_as("reboot", "-f", NULL) == 0); assert(ctl_log_has("reboot --force"));
    ctl_log_clear(); assert(run_as("reboot", "--force", NULL) == 0); assert(ctl_log_has("reboot --force"));
    ctl_log_clear(); assert(run_as("poweroff", "-f", NULL) == 0); assert(ctl_log_has("poweroff --force"));
    ctl_log_clear(); assert(run_as("halt", "--force", NULL) == 0); assert(ctl_log_has("poweroff --force"));
    ctl_log_clear(); assert(run_as("reboot", "-nf", NULL) == 0); assert(ctl_log_has("reboot --force"));
    ctl_log_clear(); assert(run_as("systemctl", "reboot", "--force") == 0); assert(ctl_log_has("reboot --force"));
    ctl_log_clear(); assert(run_as("systemctl", "-f", "poweroff") == 0); assert(ctl_log_has("poweroff --force"));
    ctl_log_clear(); assert(run_as("systemctl", "halt", "-f") == 0); assert(ctl_log_has("poweroff --force"));
    ctl_log_clear(); assert(run_as("reboot", NULL, NULL) == 0); assert(!ctl_log_has("--force"));
    ctl_log_clear(); assert(run_as("systemctl", "reboot", NULL) == 0); assert(!ctl_log_has("--force"));
    /* shutdown -f is not a force (it was skip-fsck): stays gated */
    ctl_log_clear(); assert(run_as("shutdown", "-rf", "now") == 0); assert(ctl_log_has("reboot") && !ctl_log_has("--force"));
    ctl_log_clear(); assert(run_as("systemctl", "--no-wall", "reboot") == 0); assert(ctl_log_has("reboot"));
    ctl_log_clear(); run_as("systemctl", "status", "reboot"); assert(!ctl_log_has("reboot"));   /* a unit arg, not a verb */
}

static void test_unit_aliases(void) {
    setup_sandbox();
    make_ctl_stub("network-manager");
    char svc[512];
    snprintf(svc, sizeof svc, "%s/svc/network-manager.svc", sandbox);
    FILE *f = fopen(svc, "w"); assert(f); fputs("name=network-manager\n", f); fclose(f);
    assert(run("restart", "NetworkManager.service") == 0);
    assert(ctl_log_has("restart network-manager"));
    assert(run("is-active", "NetworkManager.service") == 0);
    assert(run("is-enabled", "NetworkManager.service") == 0);
    snprintf(svc, sizeof svc, "%s/svc/polkit.svc", sandbox);
    f = fopen(svc, "w"); assert(f); fputs("name=polkit\n", f); fclose(f);
    snprintf(svc, sizeof svc, "%s/svc/polkitd.svc", sandbox);
    f = fopen(svc, "w"); assert(f); fputs("name=polkitd\n", f); fclose(f);
    ctl_log_clear();
    assert(run("start", "polkit.service") == 0);
    assert(ctl_log_has("start polkit") && !ctl_log_has("start polkitd"));
    snprintf(svc, sizeof svc, "%s/svc/bluetoothd.svc", sandbox);
    f = fopen(svc, "w"); assert(f); fputs("name=bluetoothd\n", f); fclose(f);
    write_unit("bluetooth.service");
    assert(run("enable", "bluetooth.service") == 0);
    assert(run("disable", "bluetooth.service") == 0);
    assert(access(svc, F_OK) != 0);
}

static void test_is_active_from_shm(void) {
    setup_sandbox();
    char p[400];
    snprintf(p, sizeof p, "%s/schema-ctl", sandbox);
    FILE *f = fopen(p, "w"); assert(f);
    fprintf(f, "#!/bin/sh\necho \"$@\" >> \"%s/ctl.log\"\nexit 1\n", sandbox);
    fchmod(fileno(f), 0755); fclose(f);
    setenv("SCHEMA_CTL", p, 1);
    static schema_shm_t t;
    memset(&t, 0, sizeof t);
    t.magic = SCHEMA_SHM_MAGIC; t.seq = 7; t.count = 3;
    snprintf(t.svc[0].name, sizeof t.svc[0].name, "network-manager"); t.svc[0].state = STATE_FULL_TRUST;
    snprintf(t.svc[1].name, sizeof t.svc[1].name, "sleeper");         t.svc[1].state = STATE_DORMANT;
    snprintf(t.svc[2].name, sizeof t.svc[2].name, "gone");            t.svc[2].state = STATE_EXCISED;
    snprintf(p, sizeof p, "%s/shm", sandbox);
    f = fopen(p, "w"); assert(f); assert(fwrite(&t, sizeof t, 1, f) == 1); fclose(f);
    setenv("SCHEMA_SHM_PATH", p, 1);
    assert(run("is-active", "NetworkManager.service") == 0);
    assert(run("is-active", "sleeper") == 3);
    assert(run("is-active", "gone") == 3);
    assert(run("is-active", "nope") == 3);
    assert(!ctl_log_has("status"));
}

static void test_passthrough(void) {
    char *plain[] = { "systemctl", NULL };
    char *root_eq[] = { "systemctl", "-q", "--root=/sysroot", "add-wants", "initrd.target", "x.service", NULL };
    char *root_sep[] = { "systemctl", "--root", "/sysroot", "enable", "x.service", NULL };
    char *rootish[] = { "systemctl", "--rootless", NULL };
    char dir[] = "/tmp/shim-pt-XXXXXX";
    assert(mkdtemp(dir));
    char comm[256], real[256];
    snprintf(comm, sizeof comm, "%s/comm", dir);
    snprintf(real, sizeof real, "%s/systemctl.real", dir);
    setenv("SCHEMA_PID1_COMM", comm, 1);
    setenv("SCHEMA_REAL_SYSTEMCTL", real, 1);
    setenv("SCHEMA_PID1_ROOT", "/", 1);                         /* PID 1 shares our root */
    FILE *f;

    f = fopen(comm, "w"); fputs("systemd\n", f); fclose(f);
    assert(shim_passthrough(1, plain) == NULL);                 /* real missing -> handle it */
    f = fopen(real, "w"); fputs("#!/bin/sh\n", f); fclose(f);
    chmod(real, 0755);
    assert(shim_passthrough(1, plain) != NULL);                 /* PID 1 systemd -> real */
    assert(strcmp(shim_passthrough(1, plain), real) == 0);

    f = fopen(comm, "w"); fputs("schema-init\n", f); fclose(f);
    assert(shim_passthrough(1, plain) == NULL);                 /* schema-init PID 1 -> shim */
    /* --root edits files under a directory and never asks PID 1: dracut runs
     * it in build chroots, where /proc/1 is the build host's init */
    assert(shim_passthrough(6, root_eq) && strcmp(shim_passthrough(6, root_eq), real) == 0);
    assert(shim_passthrough(5, root_sep) && strcmp(shim_passthrough(5, root_sep), real) == 0);
    assert(shim_passthrough(2, rootish) == NULL);

    unlink(comm);
    assert(shim_passthrough(1, plain) == NULL);                 /* unreadable -> shim */
    assert(shim_passthrough(6, root_eq) != NULL);               /* --root needs no PID 1 */

    /* kiwi's config.sh runs plain `systemctl set-default` in the image chroot,
     * where /proc/1 is the build host's schema-init: a root other than PID 1's
     * means a chroot, and the real systemctl edits it offline */
    f = fopen(comm, "w"); fputs("schema-init\n", f); fclose(f);
    setenv("SCHEMA_PID1_ROOT", dir, 1);
    assert(shim_passthrough(1, plain) && strcmp(shim_passthrough(1, plain), real) == 0);
    setenv("SCHEMA_PID1_ROOT", "/nonexistent-shim-root", 1);    /* no /proc: bare chroot */
    assert(shim_passthrough(1, plain) && strcmp(shim_passthrough(1, plain), real) == 0);
    unlink(comm);

    unlink(real); rmdir(dir);
    unsetenv("SCHEMA_PID1_ROOT");
    unsetenv("SCHEMA_PID1_COMM");
    unsetenv("SCHEMA_REAL_SYSTEMCTL");
}


/* chmod through an fd: the test owns its sandbox, but CodeQL can't know that */
static int fd_chmod(const char *path, mode_t m) {
    int fd = open(path, O_RDONLY | O_CLOEXEC), r;
    if (fd < 0) return -1;
    r = fchmod(fd, m);
    close(fd);
    return r;
}

static void write_file(const char *path, const char *body) {
    FILE *f = fopen(path, "w"); assert(f); fputs(body, f); fclose(f);
}

static int slurp_has(const char *path, const char *needle) {
    char buf[4096] = { 0 };
    FILE *f = fopen(path, "r");
    if (!f) return 0;
    size_t n = fread(buf, 1, sizeof buf - 1, f);
    buf[n] = '\0';
    fclose(f);
    return strstr(buf, needle) != NULL;
}

static void test_instance_parse(void) {
    char p[128], in[128], u[128];
    struct inst_cmd c;
    assert(inst_split("akmods@7.3.6-3.x86_64.service", p, sizeof p, in, sizeof in) == 0);
    assert(strcmp(p, "akmods") == 0 && strcmp(in, "7.3.6-3.x86_64") == 0);
    assert(inst_split("getty@tty1", p, sizeof p, in, sizeof in) == 0);
    assert(strcmp(in, "tty1") == 0);
    assert(inst_split("foo@.service", p, sizeof p, in, sizeof in) != 0);
    assert(inst_split("@x.service", p, sizeof p, in, sizeof in) != 0);
    assert(inst_split("foo@x.timer", p, sizeof p, in, sizeof in) != 0);
    assert(inst_split("foo.service", p, sizeof p, in, sizeof in) != 0);
    /* no suffix: a dotted instance is still a .service, another type isn't */
    assert(inst_split("akmods@7.3.6-3.fc44.x86_64", p, sizeof p, in, sizeof in) == 0);
    assert(strcmp(in, "7.3.6-3.fc44.x86_64") == 0);
    assert(inst_split("foo@x.socket", p, sizeof p, in, sizeof in) != 0);
    assert(inst_split("foo@../../x", p, sizeof p, in, sizeof in) != 0);
    inst_unescape("dev-sda\\x2d1", u, sizeof u);
    assert(strcmp(u, "dev/sda-1") == 0);

    /* the real akmods@ line: quotes join into one word, %i is the instance */
    assert(inst_parse_exec("/usr/bin/systemd-inhibit --mode=block --who=\"akmods\" "
                           "--why=\"Akmods Transaction running\" /usr/sbin/akmods "
                           "--from-kernel-posttrans --kernels %i", &c, "akmods", "7.3.6") == 0);
    assert(c.argc == 8 && !c.ignore_fail);
    assert(strcmp(c.argv[2], "--who=akmods") == 0);
    assert(strcmp(c.argv[3], "--why=Akmods Transaction running") == 0);
    assert(strcmp(c.argv[7], "7.3.6") == 0);
    assert(inst_parse_exec("-/bin/echo %n %N %p %I %%", &c, "a", "x-y") == 0);
    assert(c.ignore_fail && strcmp(c.argv[1], "a@x-y.service") == 0);
    assert(strcmp(c.argv[2], "a@x-y") == 0 && strcmp(c.argv[3], "a") == 0);
    assert(strcmp(c.argv[4], "x/y") == 0 && strcmp(c.argv[5], "%") == 0);
    assert(inst_parse_exec("/bin/echo 'a b' c\\ d", &c, "a", "i") == 0);
    assert(c.argc == 3 && strcmp(c.argv[1], "a b") == 0 && strcmp(c.argv[2], "c d") == 0);
    /* what the runner can't do as systemd would is refused, never approximated */
    assert(inst_parse_exec("+/bin/true", &c, "a", "i") != 0);
    assert(inst_parse_exec("@/bin/true x", &c, "a", "i") != 0);
    assert(inst_parse_exec("!/bin/true", &c, "a", "i") != 0);
    assert(inst_parse_exec("/bin/echo $HOME", &c, "a", "i") != 0);
    assert(inst_parse_exec("/bin/echo $$x", &c, "a", "i") == 0 && strcmp(c.argv[1], "$x") == 0);
    assert(inst_parse_exec("/bin/echo %H", &c, "a", "i") != 0);
    assert(inst_parse_exec("true", &c, "a", "i") != 0);
    assert(inst_parse_exec("/bin/echo \"open", &c, "a", "i") != 0);
    assert(inst_parse_exec("/bin/echo a\\x20b", &c, "a", "i") != 0);
    assert(inst_parse_exec("/bin/echo a\\", &c, "a", "i") != 0);
}

static void test_instance_run(void) {
    char root[300], dir[400], unit[500], mark[400], log[400], tmpl[1200];
    setup_sandbox();
    make_ctl_stub("none");
    snprintf(root, sizeof root, "%s/root", sandbox);
    snprintf(dir, sizeof dir, "%s/usr/lib/systemd/system", root);
    char cmd[600];
    snprintf(cmd, sizeof cmd, "mkdir -p %s %s/etc/systemd/system", dir, root);
    assert(system(cmd) == 0);
    setenv("SCHEMA_UNIT_ROOT", root, 1);
    snprintf(log, sizeof log, "%s/inst.log", sandbox);
    setenv("SCHEMA_INSTANCE_LOG", log, 1);
    char rdir[400];
    snprintf(rdir, sizeof rdir, "%s/run-inst", sandbox);
    setenv("SCHEMA_INSTANCE_RUN_DIR", rdir, 1);
    snprintf(mark, sizeof mark, "%s/mark", sandbox);

    snprintf(unit, sizeof unit, "%s/job@.service", dir);
    snprintf(tmpl, sizeof tmpl,
        "[Unit]\nDescription=job\nWants=x.target\nAfter=x.target\n\n"
        "[Service]\nType=oneshot\nRemainAfterExit=yes\n"
        "ExecStartPre=/bin/sh -c \"echo pre >> %s\"\n"
        "ExecStart=/bin/sh -c \"echo start %%i $${HOME:-nohome} >> %s\"\n"
        "ExecStart=/usr/bin/env\n"
        "ExecStart=-/bin/false\n"
        "ExecStartPost=/bin/sh -c \"echo post >> %s\"\n"
        "\n[Install]\nWantedBy=multi-user.target\n", mark, mark, mark);
    write_file(unit, tmpl);

    /* blocking: every command, in order, with %i and a clean environment */
    assert(run("start", "job@7.3.6.service") == 0);
    assert(slurp_has(mark, "pre\nstart 7.3.6 nohome\npost\n"));
    assert(slurp_has(log, "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin\n"));
    assert(!slurp_has(log, "SCHEMA_STATE_DIR="));
    assert(slurp_has(log, "job@7.3.6.service: /bin/false exited 1"));

    /* --no-block returns at once and the job still runs, detached */
    unlink(mark);
    assert(run3("restart", "--no-block", "job@k2") == 0);
    int tries;
    for (tries = 0; tries < 100 && !slurp_has(mark, "post"); tries++) usleep(20000);
    assert(slurp_has(mark, "start k2"));

    /* a failing command without '-' fails the job and stops the rest */
    write_file(unit, "[Service]\nType=oneshot\nExecStart=/bin/false\nExecStartPost=/bin/sh -c 'echo no > /dev/null'\n");
    assert(run("start", "job@x") == 1);

    /* refused: exit 0 like any unmanaged unit (a failing %pre aborts the
     * package), and nothing runs */
    char body[600];
    const char *refused[] = {
        "[Service]\nExecStart=/bin/sh -c 'echo ran > %s'\n",
        "[Service]\nType=oneshot\nUser=nobody\nExecStart=/bin/sh -c 'echo ran > %s'\n",
        "[Unit]\nConditionPathExists=/x\n[Service]\nType=oneshot\nExecStart=/bin/sh -c 'echo ran > %s'\n",
        "[Service]\nType=oneshot\nTimeoutStartSec=5\nExecStart=/bin/sh -c 'echo ran > %s'\n",
        NULL };
    int r;
    for (r = 0; refused[r]; r++) {
        unlink(mark);
        snprintf(body, sizeof body, refused[r], mark);
        write_file(unit, body);
        assert(run("start", "job@x") == 0);
        assert(!slurp_has(mark, "ran"));
    }
    /* a header with trailing blanks is still its section */
    unlink(mark);
    snprintf(body, sizeof body, "[Unit]  \nConditionPathExists=/x\n[Service] \nType=oneshot\nExecStart=/bin/sh -c 'echo ran > %s'\n", mark);
    write_file(unit, body);
    assert(run("start", "job@x") == 0);
    assert(!slurp_has(mark, "ran"));
    snprintf(body, sizeof body, "[Service] \nType=oneshot\nExecStart=/bin/sh -c 'echo ran > %s'\n", mark);
    write_file(unit, body);
    assert(run("start", "job@x") == 0);
    assert(slurp_has(mark, "ran"));
    unlink(mark);
    snprintf(cmd, sizeof cmd, "mkdir -p %s/etc/systemd/system/job@.service.d", root);
    assert(system(cmd) == 0);
    assert(run("start", "job@x") == 0);
    assert(!slurp_has(mark, "ran"));
    assert(run("start", "nope@x") == 0);

    /* a running instance is the job a second start asks for */
    snprintf(cmd, sizeof cmd, "rm -r %s/etc/systemd/system/job@.service.d", root);
    assert(system(cmd) == 0);
    char lock[400];
    snprintf(lock, sizeof lock, "%s/job@x.service.lock", rdir);
    int lfd = open(lock, O_WRONLY | O_CREAT, 0600);
    assert(lfd >= 0 && flock(lfd, LOCK_EX) == 0);
    unlink(mark);
    snprintf(tmpl, sizeof tmpl, "[Service]\nType=oneshot\nExecStart=/bin/sh -c 'echo ran > %s'\n", mark);
    write_file(unit, tmpl);
    assert(run3("start", "--no-block", "job@x") == 0);
    usleep(200000);
    assert(!slurp_has(mark, "ran"));
    close(lfd);
    assert(run("start", "job@x") == 0);
    assert(slurp_has(mark, "ran"));

    /* a blocking start while the job runs waits for it and takes its result */
    write_file(unit, "[Service]\nType=oneshot\nExecStart=/bin/sh -c 'sleep 1; exit 3'\n");
    pid_t bg = fork();
    assert(bg >= 0);
    if (bg == 0) _exit(run("start", "job@w"));
    usleep(300000);
    assert(run("start", "job@w") == 1);
    int bst;
    assert(waitpid(bg, &bst, 0) == bg && WEXITSTATUS(bst) == 1);

    /* RemainAfterExit=yes: active after success, so start doesn't run it
     * again; restart does; stop makes start run it again */
    unlink(mark);
    snprintf(body, sizeof body, "[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/bin/sh -c 'echo ran >> %s'\n", mark);
    write_file(unit, body);
    assert(run("start", "job@r") == 0);
    assert(run("start", "job@r") == 0);
    assert(slurp_has(mark, "ran\n") && !slurp_has(mark, "ran\nran"));
    assert(run("restart", "job@r") == 0);
    assert(slurp_has(mark, "ran\nran\n") && !slurp_has(mark, "ran\nran\nran"));
    assert(run("stop", "job@r") == 0);
    assert(run("start", "job@r") == 0);
    assert(slurp_has(mark, "ran\nran\nran\n"));

    /* --no-block: the caller's stdout is not held open by the detached job */
    write_file(unit, "[Service]\nType=oneshot\nExecStart=/bin/sleep 3\n");
    int pfd[2];
    assert(pipe(pfd) == 0);
    pid_t nb = fork();
    assert(nb >= 0);
    if (nb == 0) {
        close(pfd[0]);
        dup2(pfd[1], 1); dup2(pfd[1], 2); close(pfd[1]);
        _exit(run3("restart", "--no-block", "job@nb"));
    }
    close(pfd[1]);
    char drain[256];
    long long t0 = now_ms();
    while (read(pfd[0], drain, sizeof drain) > 0) ;
    assert(now_ms() - t0 < 2000);
    close(pfd[0]);
    assert(waitpid(nb, &bst, 0) == nb && WEXITSTATUS(bst) == 0);

    /* a command gets stdio and nothing else: not the caller's fds (rpm's, a
     * non-CLOEXEC one here), not the runner's own /dev/null */
    char leak[400];
    snprintf(leak, sizeof leak, "%s/leaked-fd", sandbox);
    write_file(leak, "");
    int lk = open(leak, O_RDONLY);
    assert(lk >= 0 && dup2(lk, 47) == 47);
    close(lk);
    unlink(mark);
    snprintf(body, sizeof body, "[Service]\nType=oneshot\nExecStart=/bin/sh -c 'ls -l /proc/self/fd > %s'\n", mark);
    write_file(unit, body);
    assert(run("start", "job@fd") == 0);
    assert(slurp_has(mark, "0 -> /dev/null"));
    assert(!slurp_has(mark, "leaked-fd"));
    char *fds = NULL;
    size_t fdn = 0;
    FILE *ff = fopen(mark, "r");
    assert(ff && getdelim(&fds, &fdn, '\0', ff) > 0);
    fclose(ff);
    char *dn1 = strstr(fds, "-> /dev/null");
    assert(dn1 && !strstr(dn1 + 1, "-> /dev/null"));
    free(fds);
    close(47);

    /* nor does a detached job hold the caller's other fds while it runs */
    write_file(unit, "[Service]\nType=oneshot\nExecStart=/bin/sleep 10\n");
    assert(pipe(pfd) == 0);
    nb = fork();
    assert(nb >= 0);
    if (nb == 0) {
        close(pfd[0]);
        if (pfd[1] != 5) { dup2(pfd[1], 5); close(pfd[1]); }
        _exit(run3("restart", "--no-block", "job@nb5"));
    }
    close(pfd[1]);
    t0 = now_ms();
    while (read(pfd[0], drain, sizeof drain) > 0) ;
    assert(now_ms() - t0 < 5000);
    close(pfd[0]);
    assert(waitpid(nb, &bst, 0) == nb && WEXITSTATUS(bst) == 0);
    setenv("SCHEMA_INSTANCE_STOP_SEC", "5", 1);
    assert(run("stop", "job@nb5") == 0);

    /* a caller with stdin closed: the detached job still holds its lock */
    nb = fork();
    assert(nb >= 0);
    if (nb == 0) { close(0); _exit(run3("restart", "--no-block", "job@c0")); }
    assert(waitpid(nb, &bst, 0) == nb && WEXITSTATUS(bst) == 0);
    snprintf(lock, sizeof lock, "%s/job@c0.service.lock", rdir);
    for (tries = 0; tries < 100 && access(lock, F_OK) != 0; tries++) usleep(20000);
    usleep(200000);
    lfd = open(lock, O_WRONLY);
    assert(lfd >= 0 && flock(lfd, LOCK_EX | LOCK_NB) != 0);
    close(lfd);
    assert(run("stop", "job@c0") == 0);
    unsetenv("SCHEMA_INSTANCE_STOP_SEC");

    /* stop / try-restart of an instance stay no-ops; --user is untouched */
    assert(run("stop", "job@x") == 0);
    assert(run("try-restart", "job@x") == 0);
    unsetenv("SCHEMA_UNIT_ROOT");
    unsetenv("SCHEMA_INSTANCE_LOG");
    unsetenv("SCHEMA_INSTANCE_RUN_DIR");
}

/* Wants= starts the wanted units, before the job unless also in Before=;
 * best effort; a cycle ends. stop ends a running job, which then stays
 * inactive. */
static void test_instance_wants_stop(void) {
    char root[300], dir[400], mark[400], log[400], rdir[400], p[500], body[1200], cmd[600];
    setup_sandbox();
    make_ctl_stub("none");
    snprintf(root, sizeof root, "%s/root", sandbox);
    snprintf(dir, sizeof dir, "%s/usr/lib/systemd/system", root);
    snprintf(cmd, sizeof cmd, "mkdir -p %s %s/etc/systemd/system", dir, root);
    assert(system(cmd) == 0);
    setenv("SCHEMA_UNIT_ROOT", root, 1);
    snprintf(log, sizeof log, "%s/inst.log", sandbox);
    setenv("SCHEMA_INSTANCE_LOG", log, 1);
    snprintf(rdir, sizeof rdir, "%s/run-inst", sandbox);
    setenv("SCHEMA_INSTANCE_RUN_DIR", rdir, 1);
    snprintf(mark, sizeof mark, "%s/mark", sandbox);
#define UNIT(n, fmt, ...) do { snprintf(p, sizeof p, "%s/%s", dir, n); \
        snprintf(body, sizeof body, fmt, __VA_ARGS__); write_file(p, body); } while (0)

    UNIT("dep@.service", "[Service]\nType=oneshot\nExecStart=/bin/sh -c 'echo dep %%i >> %s'\n", mark);
    UNIT("late@.service", "[Service]\nType=oneshot\nExecStart=/bin/sh -c 'echo late %%i >> %s'\n", mark);
    UNIT("bad@.service", "[Service]\nType=oneshot\nExecStart=/bin/false\n%s", "");
    UNIT("job@.service",
        "[Unit]\nWants=dep@%%i.service late@%%i.service\nWants=bad@x.service x.target\n"
        "After=dep@%%i.service\nBefore=late@%%i.service\n"
        "[Service]\nType=oneshot\nExecStart=/bin/sh -c 'echo job %%i >> %s'\n", mark);
    /* a wanted .svc schema-init manages is started through it */
    snprintf(p, sizeof p, "%s/svc/real.svc", sandbox);
    write_file(p, "name=real\n");
    UNIT("j2@.service", "[Unit]\nWants=real.service\n[Service]\nType=oneshot\nExecStart=/bin/true\n%s", "");

    assert(run("start", "job@k") == 0);
    assert(slurp_has(mark, "dep k\njob k\nlate k\n"));
    assert(run("start", "j2@k") == 0);
    assert(ctl_log_has("start real"));

    /* --no-block: the wanted units run in the detached job, still first */
    unlink(mark);
    assert(run3("start", "--no-block", "job@n") == 0);
    int tries;
    for (tries = 0; tries < 100 && !slurp_has(mark, "late n"); tries++) usleep(20000);
    assert(slurp_has(mark, "dep n\njob n\nlate n\n"));

    /* a job that fails starts nothing from Before= */
    unlink(mark);
    UNIT("job@.service", "[Unit]\nWants=late@%%i.service\nBefore=late@%%i.service\n"
         "[Service]\nType=oneshot\nExecStart=/bin/false\n%s", "");
    assert(run("start", "job@f") == 1);
    assert(!slurp_has(mark, "late"));

    /* a cycle ends, and each runs */
    unlink(mark);
    UNIT("ca@.service", "[Unit]\nWants=cb@%%i.service\n[Service]\nType=oneshot\n"
         "ExecStart=/bin/sh -c 'echo ca >> %s'\n", mark);
    UNIT("cb@.service", "[Unit]\nWants=ca@%%i.service\n[Service]\nType=oneshot\n"
         "ExecStart=/bin/sh -c 'echo cb >> %s'\n", mark);
    pid_t cy = fork();
    assert(cy >= 0);
    if (cy == 0) { alarm(20); _exit(run("start", "ca@1")); }
    int st;
    assert(waitpid(cy, &st, 0) == cy && WIFEXITED(st) && WEXITSTATUS(st) == 0);
    assert(slurp_has(mark, "ca") && slurp_has(mark, "cb"));

    /* a specifier the runner doesn't know refuses the unit */
    unlink(mark);
    UNIT("job@.service", "[Unit]\nWants=dep@%%H.service\n[Service]\nType=oneshot\n"
         "ExecStart=/bin/sh -c 'echo job >> %s'\n", mark);
    assert(run("start", "job@h") == 0);
    assert(!slurp_has(mark, "job"));

    /* stop of a running --no-block job: its command is killed, the rest
     * never run, RemainAfterExit doesn't mark it active, start runs it again */
    char pidf[400];
    snprintf(pidf, sizeof pidf, "%s/sleeper.pid", sandbox);
    unlink(mark);
    UNIT("job@.service", "[Service]\nType=oneshot\nRemainAfterExit=yes\n"
         "ExecStart=/bin/sh -c 'echo $$$$ > %s; echo began >> %s; exec sleep 30'\n"
         "ExecStartPost=/bin/sh -c 'echo post >> %s'\n", pidf, mark, mark);
    unlink(pidf);
    assert(run3("start", "--no-block", "job@s") == 0);
    for (tries = 0; tries < 100 && !slurp_has(mark, "began"); tries++) usleep(20000);
    assert(slurp_has(mark, "began"));
    FILE *f = fopen(pidf, "r");
    int sp = 0;
    assert(f && fscanf(f, "%d", &sp) == 1 && sp > 1);
    fclose(f);
    long long t0 = now_ms();
    assert(run("stop", "job@s") == 0);
    assert(now_ms() - t0 < 5000);
    assert(kill(sp, 0) != 0);
    usleep(200000);
    assert(!slurp_has(mark, "post"));
    snprintf(p, sizeof p, "%s/job@s.service.active", rdir);
    assert(access(p, F_OK) != 0);
    assert(slurp_has(log, "job@s.service: stopped"));
    unlink(mark);
    UNIT("job@.service", "[Service]\nType=oneshot\nRemainAfterExit=yes\n"
         "ExecStart=/bin/sh -c 'echo again >> %s'\n", mark);
    assert(run("start", "job@s") == 0);
    assert(slurp_has(mark, "again"));

    /* stop of a blocking start: that start returns failed */
    UNIT("job@.service", "[Service]\nType=oneshot\nExecStart=/bin/sleep 30\n%s", "");
    pid_t bg = fork();
    assert(bg >= 0);
    if (bg == 0) _exit(run("start", "job@b"));
    snprintf(p, sizeof p, "%s/job@b.service.pid", rdir);
    for (tries = 0; tries < 100 && access(p, F_OK) != 0; tries++) usleep(20000);
    t0 = now_ms();
    assert(run("stop", "job@b") == 0);
    assert(now_ms() - t0 < 5000);
    assert(waitpid(bg, &st, 0) == bg && WIFEXITED(st) && WEXITSTATUS(st) == 1);

    /* a template others can write is refused: its commands run as root */
    unlink(mark);
    UNIT("job@.service", "[Service]\nType=oneshot\nExecStart=/bin/sh -c 'echo w >> %s'\n", mark);
    snprintf(p, sizeof p, "%s/job@.service", dir);
    assert(fd_chmod(p, 0666) == 0);
    assert(run("start", "job@w2") == 0);
    assert(!slurp_has(mark, "w"));
    assert(fd_chmod(p, 0644) == 0 && fd_chmod(dir, 0777) == 0);
    assert(run("start", "job@w2") == 0);
    assert(!slurp_has(mark, "w"));
    assert(fd_chmod(dir, 0755) == 0);
    assert(run("start", "job@w2") == 0);
    assert(slurp_has(mark, "w"));
    /* a symlinked template is judged by where it points: a writable
     * directory there is refused too */
    char vend[400], vfile[500];
    snprintf(vend, sizeof vend, "%s/vendor", root);
    snprintf(vfile, sizeof vfile, "%s/job@.service", vend);
    assert(mkdir(vend, 0777) == 0 && fd_chmod(vend, 0777) == 0);
    assert(rename(p, vfile) == 0 && symlink(vfile, p) == 0);
    unlink(mark);
    assert(run("start", "job@w2") == 0);
    assert(!slurp_has(mark, "w"));
    assert(fd_chmod(vend, 0755) == 0);
    assert(run("start", "job@w2") == 0);
    assert(slurp_has(mark, "w"));
    /* a masked template is masked, not a trust failure */
    assert(unlink(p) == 0 && symlink("/dev/null", p) == 0);
    unlink(mark);
    assert(run("start", "job@w2") == 0);
    assert(!slurp_has(mark, "w"));
    assert(unlink(p) == 0 && rename(vfile, p) == 0);

    /* a stop mark left over from a job that is over doesn't stop the next one */
    snprintf(p, sizeof p, "%s/job@m.service.stop", rdir);
    write_file(p, "");
    unlink(mark);
    UNIT("job@.service", "[Service]\nType=oneshot\nExecStart=/bin/sh -c 'echo fresh >> %s'\n", mark);
    assert(run("start", "job@m") == 0);
    assert(slurp_has(mark, "fresh"));

    /* stop --no-block still ends a job that ignores SIGTERM: SIGKILL after
     * the stop timeout (90 s; 1 s here) */
    setenv("SCHEMA_INSTANCE_STOP_SEC", "1", 1);
    unlink(pidf);
    UNIT("job@.service", "[Service]\nType=oneshot\n"
         "ExecStart=/bin/sh -c 'trap \"\" TERM; echo $$$$ > %s; while :; do sleep 0.1; done'\n", pidf);
    assert(run3("start", "--no-block", "job@t") == 0);
    for (tries = 0; tries < 100 && !slurp_has(pidf, "\n"); tries++) usleep(20000);
    f = fopen(pidf, "r");
    assert(f && fscanf(f, "%d", &sp) == 1 && sp > 1);
    fclose(f);
    t0 = now_ms();
    assert(run3("stop", "--no-block", "job@t") == 0);
    assert(now_ms() - t0 < 1000);
    for (tries = 0; tries < 150 && kill(sp, 0) == 0; tries++) usleep(20000);
    assert(kill(sp, 0) != 0);
    unsetenv("SCHEMA_INSTANCE_STOP_SEC");

    /* Ctrl-C on a blocking start ends the job, not just the wait: the job
     * must not run on without its lock */
    unlink(pidf);
    UNIT("job@.service", "[Service]\nType=oneshot\n"
         "ExecStart=/bin/sh -c 'echo $$$$ > %s; exec sleep 30'\n", pidf);
    bg = fork();
    assert(bg >= 0);
    if (bg == 0) {
        /* a suite started with & inherits SIGINT ignored */
        signal(SIGINT, SIG_DFL);
        _exit(run("start", "job@c"));
    }
    for (tries = 0; tries < 100 && !slurp_has(pidf, "\n"); tries++) usleep(20000);
    f = fopen(pidf, "r");
    assert(f && fscanf(f, "%d", &sp) == 1 && sp > 1);
    fclose(f);
    kill(bg, SIGINT);
    assert(waitpid(bg, &st, 0) == bg && WIFEXITED(st) && WEXITSTATUS(st) == 1);
    usleep(100000);
    assert(kill(sp, 0) != 0);

    /* a wanted instance another process is running is waited for, so After=
     * holds; only this process's own chain (a cycle) isn't */
    unlink(mark);
    UNIT("dep@.service", "[Service]\nType=oneshot\nExecStart=/bin/sh -c 'sleep 1; echo dep done >> %s'\n", mark);
    UNIT("job@.service", "[Unit]\nWants=dep@%%i.service\nAfter=dep@%%i.service\n"
         "[Service]\nType=oneshot\nExecStart=/bin/sh -c 'echo job ran >> %s'\n", mark);
    bg = fork();
    assert(bg >= 0);
    if (bg == 0) _exit(run("start", "dep@k"));
    snprintf(p, sizeof p, "%s/dep@k.service.pid", rdir);
    for (tries = 0; tries < 100 && access(p, F_OK) != 0; tries++) usleep(20000);
    assert(run("start", "job@k") == 0);
    assert(slurp_has(mark, "dep done\njob ran\n"));
    assert(waitpid(bg, &st, 0) == bg);
#undef UNIT
    unsetenv("SCHEMA_UNIT_ROOT");
    unsetenv("SCHEMA_INSTANCE_LOG");
    unsetenv("SCHEMA_INSTANCE_RUN_DIR");
}

int main(void) {
    test_strip_suffix();
    test_supported();
    printf("task1 systemctl-shim tests passed\n");
    test_enable_queue();
    printf("task2 systemctl-shim tests passed\n");
    test_lifecycle();
    test_disable_and_mask();
    printf("task3 systemctl-shim tests passed\n");
    test_flags_and_safety();
    printf("task4 systemctl-shim tests passed\n");
    test_flag_before_verb();
    printf("task5 systemctl-shim tests passed\n");
    test_power();
    printf("power systemctl-shim tests passed\n");
    test_passthrough();
    test_unit_aliases();
    test_is_active_from_shm();
    printf("passthrough systemctl-shim tests passed\n");
    test_user();
    test_show_environment();
    printf("user systemctl-shim tests passed\n");
    test_instance_parse();
    test_instance_run();
    test_instance_wants_stop();
    printf("instance systemctl-shim tests passed\n");
    return 0;
}
