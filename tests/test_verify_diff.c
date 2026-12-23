#include "verify_diff.h"
#include "svc_keys.h"
#include "sha256.h"
#include <assert.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#define HDR "schema-verify-baseline v1\nbinary_version=0.4.20\ncreated=1763500000\n" \
            "cmdline.root=UUID=abc\nhardening_default=on\nsvc_dir=/etc/schema-init/services\n"
#define NHDR "schema-verify-baseline v1\nbinary_version=0.4.21\n" \
             "cmdline.root=UUID=abc\nhardening_default=on\nsvc_dir=/etc/schema-init/services\n"

static char tmp[4096];
static char *mkdir_t(const char *tag);
static void put(const char *d, const char *name, const char *body);
static finding_t f[64];
static int nf;
static char hash[65];

static char *slurp(const char *path) {
    FILE *fp = fopen(path, "r");
    char *b = calloc(1, 1 << 20);
    assert(fp && b);
    fread(b, 1, (1 << 20) - 1, fp);
    fclose(fp);
    return b;
}

static int diff(const char *base, const char *next) {
    memset(f, 0, sizeof f);
    nf = diff_baseline(base, next, f, 64, hash);
    return nf;
}

static int count(fkind_t k) {
    int c = 0;
    for (int i = 0; i < nf && i < 64; i++) c += f[i].kind == k;
    return c;
}

static const char *find(fkind_t k, const char *sub) {
    for (int i = 0; i < nf && i < 64; i++)
        if (f[i].kind == k && strstr(f[i].text, sub)) return f[i].text;
    return NULL;
}

static int is_empty_hash(const char *h) {
    char e[65];
    sha256_hex("", 0, e);
    return !strcmp(h, e);
}

static void test_1118(void) {
    char *b = slurp("tests/fixtures/verify/diff/1118-base.txt"), *n = slurp("tests/fixtures/verify/diff/1118-next.txt");
    assert(diff(b, n) == 1);
    assert(count(F_CHANGE) == 1);
    assert(strstr(f[0].text, "syscall_deny  unset → default (default)   63 services: "));
    assert(strstr(f[0].text, " …"));
    assert(!is_empty_hash(hash));
    free(b); free(n);
    printf("ok test_1118\n");
}

/* more and longer service names than the run's name list holds: cut, never past the buffer */
static void test_long_names(void) {
    char *b = NULL, *n = NULL, name[121];
    size_t bl = 0, nl = 0;
    FILE *fb = open_memstream(&b, &bl), *fn = open_memstream(&n, &nl);
    fputs(HDR, fb);
    fputs(NHDR, fn);
    for (int i = 0; i < 10; i++) {
        memset(name, 'a' + i, 120);
        name[120] = '\0';
        fprintf(fb, "%s.exec=/bin/true\n", name);
        fprintf(fn, "%s.exec=/bin/false\n", name);
    }
    fclose(fb);
    fclose(fn);
    diff(b, n);
    assert(nf == 1 && f[0].kind == F_CHANGE && strstr(f[0].text, "10 services: "));
    memset(name, 'a', 63);
    name[63] = ' ';
    name[64] = '\0';
    assert(strstr(f[0].text, name));
    assert(!strstr(f[0].text, "gggg") && strstr(f[0].text, " …"));
    free(b); free(n);
    printf("ok test_long_names\n");
}

static void test_argv_change(void) {
    diff(HDR "mount-home.argv=/home\nmount-home.exec=/usr/bin/mount\n",
         NHDR "mount-home.argv=/tmp\nmount-home.exec=/usr/bin/mount\n");
    assert(nf == 1 && f[0].kind == F_CHANGE);
    assert(!strcmp(f[0].text, "argv  /home → /tmp   1 service: mount-home"));
    printf("ok test_argv_change\n");
}

static void test_source_only(void) {
    diff(HDR "a.protect_home=0\tsrc=default\n", NHDR "a.protect_home=0\tsrc=explicit\n");
    assert(nf == 1 && f[0].kind == F_NOTE);
    assert(strstr(f[0].text, "protect_home") && strstr(f[0].text, "default → explicit"));
    assert(is_empty_hash(hash));
    printf("ok test_source_only\n");
}

static void test_removed(void) {
    diff(HDR "a.exec=/a\nb.exec=/b\n", NHDR "a.exec=/a\n");
    assert(nf == 1 && f[0].kind == F_CHANGE && strstr(f[0].text, "b") && strstr(f[0].text, "removed"));
    assert(!is_empty_hash(hash));
    printf("ok test_removed\n");
}

static void test_retired(void) {
    diff(HDR "a.exec=/a\nnv.argv=/usr/bin/nvidia-sleep.sh suspend\nnv.exec=/usr/bin/nvidia-sleep.sh\n", NHDR "a.exec=/a\n");
    assert(nf == 1 && f[0].kind == F_NOTE && strstr(f[0].text, "nv  removed by the schema-init package"));
    assert(is_empty_hash(hash));
    diff(HDR "a.exec=/a\nnv.argv=/usr/bin/nvidia-powerd\nnv.exec=/usr/bin/nvidia-powerd\n", NHDR "a.exec=/a\n");
    assert(nf == 1 && f[0].kind == F_CHANGE);
    printf("ok test_retired\n");
}

static void test_refused(void) {
    diff(HDR "a.exec=/a\nb.exec=/b\n", NHDR "error: b.svc: protect_home hides exec\na.exec=/a\n");
    assert(nf == 1 && f[0].kind == F_FAIL && strstr(f[0].text, "b.svc: protect_home hides exec"));
    printf("ok test_refused\n");
}

static void test_new_service(void) {
    diff(HDR "a.exec=/a\n", NHDR "a.exec=/a\nb.exec=/b\n");
    assert(nf == 1 && f[0].kind == F_WARN && strstr(f[0].text, "b"));
    assert(is_empty_hash(hash));
    printf("ok test_new_service\n");
}

/* a key one serializer writes empty and another leaves out: no change either
 * way (v0.4.35 wrote dir_owner= for every service, 0.4.34 and 0.4.36 don't) */
static void test_empty_vs_missing(void) {
    diff(HDR "a.exec=/a\nb.exec=/b\n", NHDR "a.dir_owner=\na.exec=/a\nb.dir_owner=\nb.exec=/b\n");
    assert(nf == 0 && is_empty_hash(hash));
    diff(HDR "a.dir_owner=\na.exec=/a\n", NHDR "a.exec=/a\n");
    assert(nf == 0 && is_empty_hash(hash));
    /* a value that is set still counts, both ways */
    diff(HDR "a.exec=/a\n", NHDR "a.dir_owner=chrony\na.exec=/a\n");
    assert(nf == 1 && f[0].kind == F_CHANGE && strstr(f[0].text, "dir_owner  unset → chrony"));
    diff(HDR "a.dir_owner=chrony\na.exec=/a\n", NHDR "a.exec=/a\n");
    assert(nf == 1 && f[0].kind == F_CHANGE && strstr(f[0].text, "dir_owner  chrony → unset"));
    printf("ok test_empty_vs_missing\n");
}

/* ruling 1 */
static void test_header(void) {
    diff(HDR "a.exec=/a\n", NHDR "a.exec=/a\n");
    assert(nf == 0 && is_empty_hash(hash));
    diff("schema-verify-baseline v1\nbinary_version=1\ncreated=1\ncmdline.root=A\ncmdline.root=B\n"
         "hardening_default=on\nsvc_dir=/s\na.exec=/a\n",
         "schema-verify-baseline v1\nbinary_version=2\ncmdline.root=B\ncmdline.root=A\n"
         "hardening_default=on\nsvc_dir=/s\na.exec=/a\n");
    assert(nf == 1 && f[0].kind == F_CHANGE && strstr(f[0].text, "cmdline.root=  root=A root=B → root=B root=A"));
    diff(HDR "a.exec=/a\n", "schema-verify-baseline v1\nbinary_version=0.4.21\ncmdline.root=UUID=abc\n"
         "cmdline.rd.break\nhardening_default=off\nsvc_dir=/x\nnext_init=known-good\na.exec=/a\n");
    assert(nf == 4 && count(F_CHANGE) == 4);
    assert(find(F_CHANGE, "cmdline.rd.break  unset → rd.break") && find(F_CHANGE, "hardening_default  on → off") &&
           find(F_CHANGE, "svc_dir  /etc/schema-init/services → /x") && find(F_CHANGE, "next_init  unset → known-good"));
    printf("ok test_header\n");
}

/* ruling 2 */
static void test_dotted_names(void) {
    int have = 0;
    for (int i = 0; i < svc_keys_n; i++)
        have += !strcmp(svc_keys[i], "sc.hash") + !strcmp(svc_keys[i], "argv") + !strcmp(svc_keys[i], "syscall_deny");
    assert(have == 3);
    diff(HDR "a.b.sc.hash=111\na.b.sc.mode=deny\nx.sc.exec=/x\n",
         NHDR "a.b.sc.hash=222\na.b.sc.mode=deny\nx.sc.exec=/y\n");
    assert(nf == 2 && count(F_CHANGE) == 2);
    assert(find(F_CHANGE, "sc.hash  111 → 222   1 service: a.b"));
    assert(find(F_CHANGE, "exec  /x → /y   1 service: x.sc"));
    diff(HDR "grp.net.members=a b\n", NHDR "grp.net.members=a\n");
    assert(nf == 1 && f[0].kind == F_CHANGE && strstr(f[0].text, "net") && strstr(f[0].text, "a b → a"));
    printf("ok test_dotted_names\n");
}

/* ruling 3 */
static void test_notes(void) {
    diff(HDR "note: dependency graph: no cycles\na.exec=/a\n",
         NHDR "note: dependency graph: no cycles\nnote: x.svc: masked\n"
         "note: a: protect_system dropped (default would hide exec)\na.exec=/a\n");
    assert(nf == 1 && f[0].kind == F_WARN && strstr(f[0].text, "dropped"));
    /* notify_access defaults are the loader's WARNs: verify warns on them too */
    diff(HDR "a.exec=/a\n",
         NHDR "note: WARN: 'a' notify=1 without notify_access= defaults to main; a service whose READY "
         "comes from a wrapper script or helper needs notify_access=all\n"
         "note: WARN: 'c' main_pid_notify=1 implies notify_access=all; set notify_access=all to acknowledge\n"
         "note: x.svc: masked\na.exec=/a\n");
    assert(nf == 2 && count(F_WARN) == 2 && find(F_WARN, "defaults to main") && find(F_WARN, "implies notify_access=all"));
    assert(is_empty_hash(hash));
    printf("ok test_notes\n");
}

/* ruling 4 */
static void test_errors(void) {
    diff(HDR "error: z.svc: not loaded\na.exec=/a\n",
         NHDR "error: y.svc: not loaded\nerror: z.svc: not loaded\na.exec=/a\n");
    assert(nf == 2 && count(F_FAIL) == 1 && count(F_WARN) == 1);
    assert(find(F_FAIL, "y.svc: not loaded"));
    assert(find(F_WARN, "z.svc: not loaded") && find(F_WARN, "already failing at the last good boot"));
    printf("ok test_errors\n");
}

/* ruling 5 */
static void test_versions(void) {
    diff("schema-verify-baseline v0\nbinary_version=1\ncmdline.root=UUID=abc\nhardening_default=on\n"
         "svc_dir=/etc/schema-init/services\na.exec=/a\n", NHDR "a.exec=/b\nb.exec=/b\n");
    assert(nf == 1 && f[0].kind == F_WARN && strstr(f[0].text, "baseline from an older format; refreshed at the next good boot"));
    assert(is_empty_hash(hash));
    /* an older baseline drops only the service diff: the header is still compared */
    diff("schema-verify-baseline v0\nbinary_version=1\ncmdline.root=UUID=old\nhardening_default=on\n"
         "svc_dir=/etc/schema-init/services\na.exec=/a\n", NHDR "a.exec=/b\n");
    assert(nf == 2 && count(F_WARN) == 1 && find(F_CHANGE, "cmdline.root=  root=UUID=old → root=UUID=abc"));
    assert(diff("schema-verify-baseline v2\na.exec=/a\n", NHDR "a.exec=/a\n") == -1);
    assert(diff("garbage\n", NHDR "a.exec=/a\n") == -1);
    assert(diff("schema-verify-baseline v1x\n", NHDR "a.exec=/a\n") == -1);
    /* a candidate that printed usage instead of a snapshot can't pass */
    diff(HDR "a.exec=/a\n", "usage: schema-init ...\n");
    assert(count(F_FAIL) == 1);
    printf("ok test_versions\n");
}

/* repeated cmdline values are a sequence in the hash too; input order otherwise doesn't matter */
static void test_hash_order(void) {
    char h1[65], h2[65];
    const char *b = "schema-verify-baseline v1\nbinary_version=1\ncmdline.root=A\nhardening_default=on\nsvc_dir=/s\na.exec=/a\nb.exec=/b\n";
    diff(b, "schema-verify-baseline v1\nbinary_version=2\ncmdline.root=C\ncmdline.root=X\ncmdline.root=Y\n"
            "hardening_default=on\nsvc_dir=/s\na.exec=/a\nb.exec=/b\n");
    memcpy(h1, hash, 65);
    diff(b, "schema-verify-baseline v1\nbinary_version=2\ncmdline.root=C\ncmdline.root=Y\ncmdline.root=X\n"
            "hardening_default=on\nsvc_dir=/s\na.exec=/a\nb.exec=/b\n");
    memcpy(h2, hash, 65);
    assert(strcmp(h1, h2));
    diff(HDR "a.exec=/a\nb.exec=/b\nc.exec=/c\n", "schema-verify-baseline v1\nbinary_version=2\ncmdline.root=UUID=x\n"
         "hardening_default=off\nsvc_dir=/etc/schema-init/services\na.exec=/a2\nb.exec=/b2\n");
    memcpy(h1, hash, 65);
    diff(HDR "c.exec=/c\nb.exec=/b\na.exec=/a\n", "schema-verify-baseline v1\nbinary_version=2\nhardening_default=off\n"
         "cmdline.root=UUID=x\nsvc_dir=/etc/schema-init/services\nb.exec=/b2\na.exec=/a2\n");
    memcpy(h2, hash, 65);
    assert(nf == 5 && !strcmp(h1, h2));
    printf("ok test_hash_order\n");
}

static void test_crlf(void) {
    char *b = NULL, *d;
    assert(diff("schema-verify-baseline v1\r\n" "a.exec=/a\n", NHDR "a.exec=/a\n") == -1);
    diff(HDR "a.exec=/a\n", NHDR "a.exec=/a\r\n");
    assert(nf == 1 && find(F_CHANGE, "exec"));
    diff(HDR "a.exec=/a\n", "schema-verify-baseline v1\nbinary_version=0.4.21\ncmdline.root=UUID=abc\n"
         "hardening_default=on\r\nsvc_dir=/etc/schema-init/services\na.exec=/a\n");
    assert(nf == 1 && find(F_CHANGE, "hardening_default"));
    d = mkdir_t("crlf");
    put(d, "established", "");
    put(d, "baseline", "schema-verify-baseline v1\r\n");
    assert(baseline_state(d, &b) == BASE_LOST && !b);
    printf("ok test_crlf\n");
}

/* ruling 7 */
static void test_hash_values_only(void) {
    char h1[65], h2[65], h3[65];
    diff(HDR "a.private_tmp=0\tsrc=default\nb.exec=/b\n", NHDR "a.private_tmp=1\tsrc=default\nb.exec=/c\n");
    memcpy(h1, hash, 65);
    assert(count(F_CHANGE) == 2);
    diff(HDR "a.private_tmp=0\tsrc=default\nb.exec=/b\n", NHDR "a.private_tmp=1\tsrc=explicit\nb.exec=/c\n");
    memcpy(h2, hash, 65);
    assert(!strcmp(h1, h2));
    diff(HDR "a.private_tmp=0\tsrc=default\nb.exec=/b\n", NHDR "a.private_tmp=1\tsrc=default\nb.exec=/d\n");
    memcpy(h3, hash, 65);
    assert(strcmp(h1, h3));
    printf("ok test_hash_values_only\n");
}

static char *mkdir_t(const char *tag) {
    static char p[4200];
    snprintf(p, sizeof p, "%s/vd-%s-XXXXXX", tmp, tag);
    assert(mkdtemp(p));
    return p;
}

static void put(const char *d, const char *name, const char *body) {
    char p[4300];
    snprintf(p, sizeof p, "%s/%s", d, name);
    FILE *fp = fopen(p, "w");
    assert(fp);
    fputs(body, fp);
    fclose(fp);
}

static void test_state(void) {
    char *d = mkdir_t("state"), *b = NULL;
    assert(baseline_state(d, &b) == BASE_NEVER && !b);
    put(d, "established", "");
    assert(baseline_state(d, &b) == BASE_LOST && !b);
    put(d, "baseline", "schema-verify-baseline v2\n");
    assert(baseline_state(d, &b) == BASE_LOST && !b);
    put(d, "baseline", "nonsense\n");
    assert(baseline_state(d, &b) == BASE_LOST && !b);
    put(d, "baseline", HDR "a.exec=/a\n");
    assert(baseline_state(d, &b) == BASE_OK && b && !strcmp(b, HDR "a.exec=/a\n"));
    free(b);
    b = NULL;
    /* older: readable, the diff says so */
    put(d, "baseline", "schema-verify-baseline v0\n");
    assert(baseline_state(d, &b) == BASE_OK && b);
    free(b);
    printf("ok test_state\n");
}

static void test_accept(void) {
    char *d = mkdir_t("accept"), p[4300];
    struct stat st;
    diff(HDR "a.exec=/a\n", NHDR "a.exec=/b\n");
    assert(accepted_matches(d, hash) == 0);
    assert(accept_write(d, hash) == 0);
    snprintf(p, sizeof p, "%s/accepted", d);
    assert(lstat(p, &st) == 0 && S_ISREG(st.st_mode) && (st.st_mode & 07777) == 0600);
    snprintf(p, sizeof p, "%s/accepted.tmp", d);
    assert(access(p, F_OK) < 0);
    assert(accepted_matches(d, hash) == 1);
    diff(HDR "a.exec=/a\nb.exec=/b\n", NHDR "a.exec=/b\nb.exec=/c\n");
    assert(accepted_matches(d, hash) == 0);
    printf("ok test_accept\n");
}

/* --files BASE NEXT: the findings between two real --check reports, for test_shipped_svc.sh */
static int diff_files(const char *base, const char *next) {
    static const char *const name[] = { [F_FAIL] = "FAIL", [F_CHANGE] = "CHANGE", [F_WARN] = "WARN", [F_NOTE] = "NOTE" };
    char *b = slurp(base), *n = slurp(next);
    int r = diff(b, n);
    for (int i = 0; i < r && i < 64; i++) printf("%s %s\n", name[f[i].kind], f[i].text);
    free(b);
    free(n);
    return r < 0;
}

int main(int argc, char **argv) {
    if (argc == 4 && !strcmp(argv[1], "--files")) return diff_files(argv[2], argv[3]);
    snprintf(tmp, sizeof tmp, "%s", argc > 1 ? argv[1] : "/tmp");
    test_1118();
    test_argv_change();
    test_long_names();
    test_source_only();
    test_removed();
    test_retired();
    test_refused();
    test_new_service();
    test_empty_vs_missing();
    test_header();
    test_dotted_names();
    test_notes();
    test_errors();
    test_versions();
    test_hash_values_only();
    test_hash_order();
    test_crlf();
    test_state();
    test_accept();
    printf("verify_diff: all ok\n");
    return 0;
}
