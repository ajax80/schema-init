/* An offline update staged at /system-update (#699): only system-update and
 * what it needs start; the rest is held until the updater ends. */
#include "engine.h"
#include "service.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static char dir[] = "/tmp/schema-updprof-XXXXXX", link_path[300];

static void svc(const char *name, const char *rest) {
    char p[400];
    snprintf(p, sizeof p, "%s/s/%s.svc", dir, name);
    FILE *f = fopen(p, "w");
    assert(f);
    fprintf(f, "name=%s\nexec=/bin/true\n%s", name, rest);
    assert(fchmod(fileno(f), 0644) == 0);
    fclose(f);
}

static service_t *get(const char *name) {
    for (int i = 0; i < svc_count; i++)
        if (!strcmp(services[i].name, name)) return &services[i];
    assert(!"no such service");
    return NULL;
}

static int held(const char *name) {
    service_t *s = get(name);
    if (s->update_held) assert(s->inst.state == STATE_EXCISED && !svc_failed(s));
    return s->update_held;
}

static void load(void) {
    char d[300];
    snprintf(d, sizeof d, "%s/s", dir);
    for (int i = 0; i < svc_count; i++) memset(&services[i], 0, sizeof services[i]);
    assert(engine_load(d) == 0);
}

int main(void) {
    char p[600];
    assert(mkdtemp(dir));
    snprintf(p, sizeof p, "%s/s", dir);
    assert(mkdir(p, 0755) == 0);
    snprintf(link_path, sizeof link_path, "%s/system-update", dir);
    snprintf(p, sizeof p, "oneshot=1\nno_restart=1\nafter=mounts\nafter=dbus\nafter=not-here\nbefore=desktop\n"
             "condition=path_is_symlink:%s\n", link_path);
    svc("system-update", p);
    svc("mounts", "oneshot=1\ndep=mod\n");
    svc("mod", "oneshot=1\n");
    svc("dbus", "");
    svc("early", "before=dbus\n");
    svc("desktop", "critical=1\n");
    svc("net", "no_restart=1\n");
    svc("docker", "dep=net\n");
    svc("job", "on_calendar=03:00\n");
    svc("watch", "watch_path=exists:/nonexistent-699\n");

    /* nothing staged: a normal boot */
    load();
    engine_update_profile(link_path);
    for (int i = 0; i < svc_count; i++) assert(!services[i].update_held);

    /* a real directory there is not a staged update */
    assert(mkdir(link_path, 0755) == 0);
    engine_update_profile(link_path);
    assert(!held("net"));
    assert(rmdir(link_path) == 0);

    /* staged: the closure over dep=, after= and the other side's before= */
    assert(symlink("/var/lib/PackageKit/prepared-update", link_path) == 0);
    load();
    engine_update_profile(link_path);
    assert(!held("system-update") && !held("mounts") && !held("mod") && !held("dbus") && !held("early"));
    assert(held("desktop") && held("net") && held("docker") && held("job") && held("watch"));
    engine_arm_timers(0);
    assert(held("job") && get("job")->timer_next.tv_sec == 0 && held("watch"));

    /* still queued, then running: held */
    engine_update_tick();
    assert(held("net"));
    get("system-update")->inst.state = STATE_FULL_TRUST;
    get("system-update")->child_pid = 12345;
    engine_update_tick();
    assert(held("net"));

    /* it ended without a reboot: the rest of the boot goes on as configured */
    get("system-update")->child_pid = 0;
    get("system-update")->inst.state = STATE_RECOVERY;   /* a failed spawn is tried again */
    engine_update_tick();
    assert(held("net"));
    get("docker")->child_pid = 4242;   /* came up meanwhile, as a fallback card */
    get("docker")->inst.state = STATE_FUNDAMENTAL;
    get("net")->bind_held = 1;
    get("system-update")->inst.state = STATE_EXCISED;
    engine_update_tick();
    assert(get("docker")->inst.state == STATE_FUNDAMENTAL && get("net")->bind_held == 0);
    get("docker")->child_pid = 0;
    assert(!held("net") && !held("desktop") && !held("docker") && !held("job") && !held("watch"));
    assert(get("desktop")->inst.state == STATE_NEW_PROCESS && !(get("desktop")->flags & SVC_NO_RESTART));
    assert(get("net")->inst.state == STATE_NEW_PROCESS && (get("net")->flags & SVC_NO_RESTART));
    assert(get("job")->inst.state == STATE_PERFECT && get("job")->timer_next.tv_sec > 0);
    assert(get("watch")->inst.state == STATE_PERFECT);

    /* a reload lost the updater's .svc while it runs: hold on until it is gone */
    load();
    engine_update_profile(link_path);
    get("system-update")->child_pid = getpid();
    engine_update_tick();
    strcpy(get("system-update")->name, "renamed");
    engine_update_tick();
    assert(held("net"));
    strcpy(get("renamed")->name, "system-update");
    get("system-update")->child_pid = 0;

    /* no updater service to run it: never hold a box back */
    snprintf(p, sizeof p, "%s/s/system-update.svc", dir);
    unlink(p);
    load();
    engine_update_profile(link_path);
    assert(!held("net"));

    snprintf(p, sizeof p, "rm -rf %s", dir);
    assert(system(p) == 0);
    puts("test_update_profile: PASS");
    return 0;
}
