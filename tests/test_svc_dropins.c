#include "service.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static char dir[64];

static void put(const char *rel, const char *body) {
    char p[512];
    snprintf(p, sizeof p, "%s/%s", dir, rel);
    FILE *f = fopen(p, "w");
    assert(f);
    fputs(body, f);
    fclose(f);
}

static void mk(const char *rel) {
    char p[512];
    snprintf(p, sizeof p, "%s/%s", dir, rel);
    assert(mkdir(p, 0755) == 0);
}

static void drop(service_t *s) {
    for (int i = 1; i < MAX_ARGV; i++) free(s->argv[i]);
    for (int i = 0; i < s->env_count; i++) free(s->envp[i]);
    service_free_landlock(s);
}

static int load(const char *rel, service_t *s) {
    char p[512];
    snprintf(p, sizeof p, "%s/%s", dir, rel);
    return service_load_one(p, s);
}

/* what the old image handed on */
static service_t old;
static char *kept;
static size_t kept_len;
static uint32_t kept_hash;
static const char *keep_src(const char *path, const char *name, size_t *len, uint32_t *hash) {
    if (!(old.src && !strcmp(path, old.src)) && !(name && !strcmp(name, "k"))) return NULL;
    *len = kept_len;
    *hash = kept_hash;
    return kept;
}

static int in_old(const char *name) { return !strcmp(name, "k") || !strcmp(name, "j"); }

static int load_dir(service_t *t) {
    service_src_keep = keep_src;
    service_relexec_keep = in_old;
    int n = services_load(dir, t, 8);
    service_src_keep = NULL;
    service_relexec_keep = NULL;
    return n;
}

static void test_kept_src(void) {
    static service_t t[8];
    char sub[64], conf[128];
    memcpy(sub, dir, sizeof sub);
    snprintf(dir, sizeof dir, "/tmp/schema-keptXXXXXX");
    assert(mkdtemp(dir));
    put("j.svc", "name=j\nexec=/bin/j\n");
    put("k.svc", "name=k\nexec=/bin/k\nargs=old\ndep=j\n");
    mk("k.svc.d");
    put("k.svc.d/10.conf", "mem_limit=100\n");
    put("k.svc.d/20.conf", "");
    assert(load("k.svc", &old) == 0 && old.src && !old.src_kept);
    kept = old.src; kept_len = old.src_len; kept_hash = old.content_hash;

    /* unchanged: from disk */
    assert(load_dir(t) == 2 && !t[1].src_kept && t[1].content_hash == kept_hash);
    drop(&t[0]); drop(&t[1]);

    /* changed: the old text, its deps resolved, and handed on again whole */
    put("k.svc", "name=k\nexec=/bin/k2\nargs=new\n");
    put("k.svc.d/10.conf", "mem_limit=200\n");
    put("k.svc.d/30.conf", "args=more\n");
    put("j.svc", "name=j\nexec=/bin/j2\n");
    assert(load_dir(t) == 2);
    assert(!strcmp(t[0].exec, "/bin/j2") && !t[0].src_kept);          /* no text for j: disk */
    assert(t[1].src_kept && t[1].content_hash == kept_hash && t[1].mem_limit_mb == 100);
    assert(!strcmp(t[1].exec, "/bin/k") && !strcmp(t[1].argv[1], "old") && !t[1].argv[2] && t[1].dep_idx[0] == 0);
    assert(t[1].src_len == kept_len && !memcmp(t[1].src, kept, kept_len));
    drop(&t[0]); drop(&t[1]);

    /* a new .svc waits with it, and with nothing kept it loads */
    put("a.svc", "name=a\nexec=/bin/a\n");
    assert(load_dir(t) == 2 && service_new_held == 1 && !strcmp(t[0].name, "j") && t[1].src_kept && t[1].dep_idx[0] == 0);
    drop(&t[0]); drop(&t[1]);
    {
        const char *k = kept;
        service_t was = old;
        kept = NULL; old.src = NULL;
        assert(load_dir(t) == 3 && service_new_held == 0 && !strcmp(t[0].name, "a"));
        kept = (char *)k; old = was;
        drop(&t[0]); drop(&t[1]); drop(&t[2]);
    }
    snprintf(conf, sizeof conf, "%s/a.svc", dir);
    assert(unlink(conf) == 0);

    /* changed so that it no longer loads, goes by another name, or is masked */
    put("k.svc", "name=k\nexec=/bin/k2\nmem_limit=junk\n");
    assert(load("k.svc", &t[2]) != 0);
    assert(load_dir(t) == 2 && t[1].src_kept && !strcmp(t[1].exec, "/bin/k"));
    drop(&t[0]); drop(&t[1]);
    put("k.svc", "name=other\nexec=/bin/k2\n");
    assert(load_dir(t) == 2 && t[1].src_kept && !strcmp(t[1].name, "k"));
    drop(&t[0]); drop(&t[1]);
    put("k.svc", "name=k\nexec=/bin/k2\nargs=new\n");
    put("k.svc.masked", "");
    assert(load_dir(t) == 2 && t[1].src_kept && !strcmp(t[1].exec, "/bin/k"));
    drop(&t[0]); drop(&t[1]);
    snprintf(conf, sizeof conf, "%s/k.svc.masked", dir);
    assert(unlink(conf) == 0);

    /* text that does not hash to what the old image had: disk, for reexec_compare to refuse */
    kept_hash++;
    assert(load_dir(t) == 2 && !t[1].src_kept && !strcmp(t[1].exec, "/bin/k2") && t[1].content_hash != kept_hash);
    drop(&t[0]); drop(&t[1]);
    kept_hash--;
    kept = NULL;
    assert(load_dir(t) == 2 && !t[1].src_kept && !strcmp(t[1].exec, "/bin/k2"));
    drop(&t[0]); drop(&t[1]);

    /* a NUL can't be handed on: loads as before, with no text */
    snprintf(conf, sizeof conf, "%s/k.svc.d/30.conf", dir);
    FILE *f = fopen(conf, "w");
    fwrite("args=m\n#\0\n", 1, 10, f);
    fclose(f);
    assert(load("k.svc", &t[0]) == 0 && !t[0].src && !t[0].src_len);
    drop(&t[0]);
    drop(&old);
    snprintf(conf, sizeof conf, "rm -rf %s", dir);
    assert(system(conf) == 0);
    memcpy(dir, sub, sizeof dir);
}

static uint32_t old_hash(const char *rel) {
    char p[512];
    snprintf(p, sizeof p, "%s/%s", dir, rel);
    FILE *f = fopen(p, "r");
    uint32_t h = 2166136261u;
    int c;
    while ((c = fgetc(f)) != EOF) { h ^= (unsigned char)c; h *= 16777619u; }
    fclose(f);
    return h;
}

int main(void) {
    umask(022);
    service_t s;
    uint32_t h0, h1;
    snprintf(dir, sizeof dir, "/tmp/schema-dropinXXXXXX");
    assert(mkdtemp(dir));
    test_kept_src();

    /* no drop-ins: hash identical to the pre-drop-in algorithm */
    put("a.svc", "exec=/bin/a\nargs=-1\nargs=-2\nenv=A=1\ndep=x\nmem_limit=100\nno_restart=1\n");
    assert(load("a.svc", &s) == 0);
    assert(s.content_hash == old_hash("a.svc"));
    h0 = s.content_hash;
    drop(&s);

    /* scalar override, list append, flag clear, order 10 < 50, junk ignored */
    mk("a.svc.d");
    put("a.svc.d/50-late.conf", "mem_limit=300\nargs=-4\n");
    put("a.svc.d/10-early.conf", "mem_limit=200\nargs=-3\nenv=B=2\ndep=y\nno_restart=0\n");
    put("a.svc.d/20-skip.txt", "mem_limit=999\n");
    put("a.svc.d/.#30-lock.conf", "mem_limit=999\n");
    put("a.svc.d/40-x.conf.swp", "mem_limit=999\n");
    assert(load("a.svc", &s) == 0);
    assert(s.mem_limit_mb == 300);
    assert(strcmp(s.argv[1], "-1") == 0 && strcmp(s.argv[2], "-2") == 0 &&
           strcmp(s.argv[3], "-3") == 0 && strcmp(s.argv[4], "-4") == 0 && !s.argv[5]);
    assert(s.env_count == 2 && strcmp(s.envp[1], "B=2") == 0);
    assert(strcmp(s.dep_name[0], "x") == 0 && strcmp(s.dep_name[1], "y") == 0);
    assert(!(s.flags & SVC_NO_RESTART));
    assert(s.content_hash != h0);
    h1 = s.content_hash;
    drop(&s);

    /* edit, remove and rename each change the hash */
    put("a.svc.d/50-late.conf", "mem_limit=301\nargs=-4\n");
    assert(load("a.svc", &s) == 0 && s.content_hash != h1);
    drop(&s);
    put("a.svc.d/50-late.conf", "mem_limit=300\nargs=-4\n");
    assert(load("a.svc", &s) == 0 && s.content_hash == h1);
    drop(&s);
    {
        char a[512], b[512];
        snprintf(a, sizeof a, "%s/a.svc.d/50-late.conf", dir);
        snprintf(b, sizeof b, "%s/a.svc.d/60-late.conf", dir);
        assert(rename(a, b) == 0);
        assert(load("a.svc", &s) == 0 && s.content_hash != h1);
        drop(&s);
        assert(unlink(b) == 0);
        assert(load("a.svc", &s) == 0 && s.content_hash != h1 && s.mem_limit_mb == 200);
        drop(&s);
    }

    /* empty assignment resets each list; exec= keeps args */
    put("b.svc", "exec=/bin/b\nargs=-1\nargs=-2\nenv=A=1\ndep=x\n");
    mk("b.svc.d");
    put("b.svc.d/10.conf", "exec=/bin/b2\nargs=\nargs=-n\nenv=\ndep= \ndep=z\n");
    assert(load("b.svc", &s) == 0);
    assert(strcmp(s.exec, "/bin/b2") == 0 && s.argv[0] == s.exec);
    assert(strcmp(s.argv[1], "-n") == 0 && !s.argv[2]);
    assert(s.env_count == 0);
    assert(strcmp(s.dep_name[0], "z") == 0 && !s.dep_name[1][0]);
    drop(&s);
    put("b.svc.d/10.conf", "exec=/bin/b3\n");
    assert(load("b.svc", &s) == 0);
    assert(s.argv[0] == s.exec && strcmp(s.argv[1], "-1") == 0 &&
           strcmp(s.argv[2], "-2") == 0 && !s.argv[3]);
    drop(&s);

    /* no_new_privs=0 in a drop-in clears what the base set */
    put("n.svc", "exec=/bin/n\nno_new_privs=1\n");
    mk("n.svc.d");
    put("n.svc.d/10.conf", "no_new_privs=0\n");
    assert(load("n.svc", &s) == 0 && !(s.flags & SVC_NO_NEW_PRIVS));
    drop(&s);
    put("n.svc.d/10.conf", "no_new_privs=1\n");
    put("n.svc", "exec=/bin/n\n");
    assert(load("n.svc", &s) == 0 && (s.flags & SVC_NO_NEW_PRIVS));
    drop(&s);

    /* an empty landlock_ro= drops only the ro paths; rw ones and their bits stay */
    put("l.svc", "exec=/usr/bin/l\nlandlock_ro=/usr\nlandlock_rw=/var/lib/l\nlandlock_ro=/etc\n");
    mk("l.svc.d");
    put("l.svc.d/10.conf", "landlock_ro=\nlandlock_ro=/usr/bin\n");
    assert(load("l.svc", &s) == 0 && s.landlock_count == 2);
    assert(strcmp(s.landlock[0], "/var/lib/l") == 0 && strcmp(s.landlock[1], "/usr/bin") == 0);
    assert(s.landlock_rw == 1);
    drop(&s);
    put("l.svc.d/10.conf", "landlock_ro=\n");
    assert(load("l.svc", &s) == -1);
    drop(&s);

    /* an empty rw_path= in a drop-in clears the list */
    put("w.svc", "exec=/usr/bin/w\nprotect_system=full\nrw_path=/etc/a\nrw_path=/etc/b\n");
    mk("w.svc.d");
    put("w.svc.d/10.conf", "rw_path=\nrw_path=/etc/c\n");
    assert(load("w.svc", &s) == 0 && s.rw_path_count == 1);
    assert(strcmp(s.rw_path[0], "/etc/c") == 0);
    drop(&s);

    /* base files keep their old meaning: empty args= is an argument, =0 is a no-op */
    put("c.svc", "exec=/bin/c\nno_restart=1\nno_restart=0\nargs=\n");
    assert(load("c.svc", &s) == 0);
    assert((s.flags & SVC_NO_RESTART) && s.argv[1] && s.argv[1][0] == '\0');
    drop(&s);

    /* name= in a drop-in, or a bad line, rejects the service */
    put("d.svc", "exec=/bin/d\n");
    mk("d.svc.d");
    put("d.svc.d/10.conf", "name=other\n");
    assert(load("d.svc", &s) == -1);
    put("d.svc.d/10.conf", "args=-a\nkeep_caps=CAP_NOPE\n");
    assert(load("d.svc", &s) == -1);
    put("d.svc.d/10.conf", "exec=/bin/has space\n");
    assert(load("d.svc", &s) == -1);

    /* symlink to a regular file is followed; a directory named *.conf is skipped */
    put("shared.conf", "mem_limit=64\n");
    put("e.svc", "exec=/bin/e\n");
    mk("e.svc.d");
    {
        char t[512], l[512];
        snprintf(t, sizeof t, "%s/shared.conf", dir);
        snprintf(l, sizeof l, "%s/e.svc.d/10-shared.conf", dir);
        assert(symlink(t, l) == 0);
    }
    mk("e.svc.d/20-dir.conf");
    assert(load("e.svc", &s) == 0 && s.mem_limit_mb == 64);
    drop(&s);

    /* template dir then instance dir */
    put("m@a.svc", "exec=/bin/m\n");
    put("m@b.svc", "exec=/bin/m\n");
    mk("m@.svc.d");
    mk("m@a.svc.d");
    put("m@.svc.d/50.conf", "mem_limit=10\ncpu_limit=5\n");
    put("m@a.svc.d/10.conf", "mem_limit=20\n");
    assert(load("m@a.svc", &s) == 0);
    assert(s.mem_limit_mb == 20 && s.cpu_limit_pct == 5 && strcmp(s.instance, "a") == 0);
    drop(&s);
    assert(load("m@b.svc", &s) == 0 && s.mem_limit_mb == 10);
    drop(&s);

    /* orphan .svc.d with no .svc creates nothing; services_load sees the drop-ins too */
    mk("ghost.svc.d");
    put("ghost.svc.d/10.conf", "exec=/bin/ghost\n");
    {
        static service_t table[16];
        int n = services_load(dir, table, 16);
        int found_a = 0;
        for (int i = 0; i < n; i++) {
            assert(strcmp(table[i].name, "ghost") != 0);
            if (strcmp(table[i].name, "a") == 0) found_a = table[i].mem_limit_mb == 200;
            drop(&table[i]);
        }
        assert(found_a);
    }

    put("st.svc", "name=st\nexec=/bin/st\n");
    assert(load("st.svc", &s) == 0 && s.stop_timeout_sec == 0);
    drop(&s);
    mk("st.svc.d");
    put("st.svc.d/50-stop.conf", "stop_timeout_sec=20\n");
    assert(load("st.svc", &s) == 0 && s.stop_timeout_sec == 20);
    drop(&s);
    put("st.svc.d/50-stop.conf", "stop_timeout_sec=9999\n");
    assert(load("st.svc", &s) == 0 && s.stop_timeout_sec == 0);
    drop(&s);
    assert(!(s.flags & SVC_STOP_FIRST));
    put("st.svc.d/50-stop.conf", "stop_first=1\nstop_timeout_sec=20\n");
    assert(load("st.svc", &s) == 0 && (s.flags & SVC_STOP_FIRST) && s.stop_timeout_sec == 20);
    drop(&s);
    put("st.svc.d/50-stop.conf", "restart_sec=5\n");
    assert(load("st.svc", &s) == 0 && s.restart_sec == 5);
    drop(&s);
    put("st.svc.d/50-stop.conf", "restart_sec=99999\n");
    assert(load("st.svc", &s) == 0 && s.restart_sec == 3600);
    drop(&s);
    put("st.svc.d/50-stop.conf", "restart_sec=-4\n");
    assert(load("st.svc", &s) == 0 && s.restart_sec == 0);
    drop(&s);

    {
        char p[512];
        snprintf(p, sizeof p, "%s/st.svc", dir);
        assert(chmod(p, 0664) == 0);
        assert(load("st.svc", &s) == -1);
        assert(chmod(p, 0646) == 0);
        assert(load("st.svc", &s) == -1);
        assert(chmod(p, 0644) == 0);
        assert(load("st.svc", &s) == 0);
        drop(&s);
        snprintf(p, sizeof p, "%s/st.svc.d/50-stop.conf", dir);
        assert(chmod(p, 0666) == 0);
        assert(load("st.svc", &s) == -1);
        assert(chmod(p, 0644) == 0);
        if (geteuid() == 0) {
            snprintf(p, sizeof p, "%s/st.svc", dir);
            assert(chown(p, 65534, 0) == 0);
            assert(load("st.svc", &s) == -1);
            assert(chown(p, 0, 0) == 0);
        }
        assert(load("st.svc", &s) == 0);
        drop(&s);
    }

    put("pe.svc", "name=pe\nargs=-v\n");
    mk("pe.svc.d");
    put("pe.svc.d/10.conf", "args=\nexec=/bin/e\nargs=-w\n");
    assert(load("pe.svc", &s) == 0);
    assert(s.argv[0] == s.exec && !strcmp(s.exec, "/bin/e"));
    assert(s.argv[1] && !strcmp(s.argv[1], "-w"));
    assert(!s.argv[2]);
    drop(&s);
    put("pf.svc", "name=pf\nargs=-v\n");
    mk("pf.svc.d");
    put("pf.svc.d/10.conf", "exec=/bin/f\nargs=-w\n");
    assert(load("pf.svc", &s) == 0);
    assert(s.argv[1] && !strcmp(s.argv[1], "-v"));
    assert(s.argv[2] && !strcmp(s.argv[2], "-w"));
    assert(!s.argv[3]);
    drop(&s);

    {
        char p[512];
        put("dd.svc", "name=dd\nexec=/bin/dd\n");
        mk("dd.svc.d");
        put("dd.svc.d/10.conf", "args=-x\n");
        snprintf(p, sizeof p, "%s/dd.svc.d", dir);
        assert(load("dd.svc", &s) == 0);
        drop(&s);
        assert(chmod(p, 0777) == 0);
        svc_refused = 0;
        assert(load("dd.svc", &s) == -1 && svc_refused == 1);
        assert(chmod(p, 01777) == 0);
        assert(load("dd.svc", &s) == -1);
        assert(chmod(p, 0775) == 0);
        assert(load("dd.svc", &s) == -1);
        assert(chmod(p, 0755) == 0);

        service_t tab[64];
        int n = services_load(dir, tab, 64);
        assert(n > 0 && svc_refused == 0);
        for (int i = 0; i < n; i++) drop(&tab[i]);
        assert(chmod(dir, 0777) == 0);
        assert(services_load(dir, tab, 64) == n && svc_refused == 1);
        for (int i = 0; i < n; i++) drop(&tab[i]);
        assert(chmod(dir, 01777) == 0);
        assert(services_load(dir, tab, 64) == n && svc_refused == 1);
        for (int i = 0; i < n; i++) drop(&tab[i]);
        assert(chmod(dir, 0700) == 0);
    }

    printf("all svc-dropins tests passed\n");
    return 0;
}
