#ifndef UDEV_RULESET_H
#define UDEV_RULESET_H

#include "schema-udev.h"   /* safe_copy */
#include "path_id.h"   /* pi_parent, pi_sysattr, pi_subsystem, pi_base, pi_driver */
#include "udev_db.h"        /* udev_db_filename, udev_db_read_eprops (IMPORT{db}/{parent}) */
#include "udev_builtins.h"  /* run_builtin_bit, UB_* (IMPORT{builtin}) */
#include "udev_exec.h"      /* udev_run_capture (PROGRAM) */
#include <sys/stat.h>   /* TEST clause: stat, st_mode */
#include <string.h>
#include <stdlib.h>
#include <stdio.h>
#include <dirent.h>

#define RK_KEY_MAX 32
#define RK_SUB_MAX 128
#define RK_VAL_MAX 512
#define RULE_MAX_CLAUSES 32

enum rule_op { OP_MATCH_EQ, OP_MATCH_NE, OP_ASSIGN, OP_ASSIGN_ADD, OP_ASSIGN_SUB, OP_ASSIGN_FINAL };

struct rule_clause {
    const char *key;
    const char *subkey;
    enum rule_op op;
    const char *val;
};

struct rule { struct rule_clause *clause; int nclause; int label_clause; };
struct ruleset { struct rule *rules; int n; int cap; };

struct rk_span { const char *k, *s, *v; size_t kl, sl, vl; enum rule_op op; };

static inline int rk_parse_span(const char *s, const char *end, struct rk_span *sp) {
    memset(sp, 0, sizeof *sp);
    while (s < end && (*s == ' ' || *s == '\t')) s++;
    const char *p = s;
    /* key = leading [A-Z_] run */
    while (p < end && ((*p >= 'A' && *p <= 'Z') || *p == '_')) p++;
    sp->k = s; sp->kl = (size_t)(p - s);
    if (sp->kl == 0 || sp->kl >= RK_KEY_MAX) return -1;
    /* optional {subkey} */
    if (p < end && *p == '{') {
        const char *e = memchr(p, '}', (size_t)(end - p));
        if (!e) return -1;
        sp->s = p + 1; sp->sl = (size_t)(e - (p + 1));
        if (sp->sl >= RK_SUB_MAX) return -1;
        p = e + 1;
    }
    /* operator */
    if (p >= end) return -1;
    if      (p[0] == '=' && p[1] == '=') { sp->op = OP_MATCH_EQ;     p += 2; }
    else if (p[0] == '!' && p[1] == '=') { sp->op = OP_MATCH_NE;     p += 2; }
    else if (p[0] == '+' && p[1] == '=') { sp->op = OP_ASSIGN_ADD;   p += 2; }
    else if (p[0] == '-' && p[1] == '=') { sp->op = OP_ASSIGN_SUB;   p += 2; }
    else if (p[0] == ':' && p[1] == '=') { sp->op = OP_ASSIGN_FINAL; p += 2; }
    else if (p[0] == '=')                { sp->op = OP_ASSIGN;       p += 1; }
    else return -1;
    /* quoted value */
    while (p < end && (*p == ' ' || *p == '\t')) p++;
    if (p >= end || *p != '"') return -1;
    p++;
    const char *e = p;
    while (e < end && *e != '"') e += (e[0] == '\\' && e + 1 < end && e[1] == '"') ? 2 : 1;
    if (e >= end) return -1;
    sp->v = p; sp->vl = (size_t)(e - p);
    if (sp->vl >= RK_VAL_MAX) return -1;
    return 0;
}

static inline size_t rk_span_size(const struct rk_span *sp) { return sp->kl + sp->sl + sp->vl + 3; }

static inline void rk_span_fill(const struct rk_span *sp, struct rule_clause *out, char **w) {
    out->op = sp->op;
    out->key = *w;    memcpy(*w, sp->k, sp->kl); *w += sp->kl; *(*w)++ = '\0';
    out->subkey = *w; if (sp->sl) memcpy(*w, sp->s, sp->sl); *w += sp->sl; *(*w)++ = '\0';
    out->val = *w;
    for (size_t i = 0; i < sp->vl; i++) {
        if (sp->v[i] == '\\' && i + 1 < sp->vl && sp->v[i + 1] == '"') i++;
        *(*w)++ = sp->v[i];
    }
    *(*w)++ = '\0';
}

/* Split on top-level commas (\" does not end a value), parse each as a clause. */
static inline int ruleset_parse_line(const char *line, struct rule *out) {
    struct rk_span sp[RULE_MAX_CLAUSES];
    int n = 0;
    size_t text = 0;
    out->clause = NULL;
    out->nclause = 0;
    out->label_clause = -1;
    const char *p = line;
    while (*p) {
        while (*p == ' ' || *p == '\t' || *p == ',') p++;
        if (!*p) break;
        /* find end of this clause: next top-level comma */
        const char *seg = p;
        int inq = 0;
        while (*p && !(*p == ',' && !inq)) {
            if (inq && p[0] == '\\' && p[1] == '"') { p += 2; continue; }
            if (*p == '"') inq = !inq;
            p++;
        }
        size_t seglen = (size_t)(p - seg);
        if (seglen == 0 || seglen >= RK_KEY_MAX + RK_SUB_MAX + RK_VAL_MAX + 8) { if (*p == ',') p++; continue; }
        if (n >= RULE_MAX_CLAUSES) return -1;
        if (rk_parse_span(seg, p, &sp[n]) != 0) return -1;
        text += rk_span_size(&sp[n]);
        n++;
        if (*p == ',') p++;
    }
    if (n == 0) return 0;
    struct rule_clause *cl = malloc((size_t)n * sizeof *cl + text);
    if (!cl) return -1;
    char *w = (char *)(cl + n);
    for (int i = 0; i < n; i++) {
        rk_span_fill(&sp[i], &cl[i], &w);
        if (out->label_clause < 0 && !strcmp(cl[i].key, "LABEL"))
            out->label_clause = i;
    }
    out->clause = cl;
    out->nclause = n;
    return n;
}

static inline int ruleset_append(struct ruleset *rs, const struct rule *r) {
    if (rs->n >= rs->cap) {
        int ncap = rs->cap ? rs->cap * 2 : 64;
        struct rule *nr = realloc(rs->rules, (size_t)ncap * sizeof *nr);
        if (!nr) return -1;
        rs->rules = nr; rs->cap = ncap;
    }
    rs->rules[rs->n++] = *r;
    return 0;
}

static inline void ruleset_free(struct ruleset *rs) {
    for (int i = 0; i < rs->n; i++) free(rs->rules[i].clause);
    free(rs->rules);
    memset(rs, 0, sizeof *rs);
}

/* -1: file unreadable (skipped, not fatal); 1: an append ran out of memory,
 * so the set is truncated and must not replace a live one; 0: loaded. */
static inline int ruleset_load_file(const char *path, struct ruleset *rs) {
    FILE *f = fopen(path, "r");
    if (!f) return -1;
    int oom = 0;
    char logical[4096]; size_t llen = 0; int cont = 0;
    char line[2048];
    while (fgets(line, sizeof line, f)) {
        size_t len = strlen(line);
        while (len && (line[len-1] == '\n' || line[len-1] == '\r')) line[--len] = '\0';
        const char *s = line;
        if (!cont) { while (*s == ' ' || *s == '\t') s++; }
        cont = 0;
        if (len && line[len-1] == '\\') { line[--len] = '\0'; cont = 1;
            /* re-trim s length after removing backslash */
            len = strlen(s); }
        else len = strlen(s);
        if (llen + strlen(s) < sizeof logical) { memcpy(logical + llen, s, strlen(s)); llen += strlen(s); logical[llen] = '\0'; }
        if (cont) continue;
        if (llen && logical[0] != '#') {
            struct rule r;
            if (ruleset_parse_line(logical, &r) > 0 && ruleset_append(rs, &r) != 0) {
                free(r.clause);
                oom = 1;
            }
        }
        llen = 0; logical[0] = '\0';
    }
    fclose(f);
    return oom;
}

/* Resolve *.rules basenames across dirs (later dir wins), process in lexical
 * basename order. Bounded to 1024 unique rule files. */
static inline int ruleset_load_dirs(const char *const *dirs, int ndirs, struct ruleset *rs) {
    char names[1024][64];
    char owner[1024][256];   /* full path of winning dir for that basename */
    int nn = 0, opened = 0, bad = 0;
    for (int di = 0; di < ndirs; di++) {
        DIR *d = opendir(dirs[di]);
        if (!d) continue;
        opened++;
        struct dirent *e;
        while ((e = readdir(d))) {
            size_t l = strlen(e->d_name);
            if (l < 7 || strcmp(e->d_name + l - 6, ".rules") != 0) continue;
            if (l >= sizeof names[0]) continue;
            int found = -1;
            for (int i = 0; i < nn; i++) if (strcmp(names[i], e->d_name) == 0) { found = i; break; }
            if (found < 0) {
                if (nn >= 1024) continue;
                found = nn++;
                safe_copy(names[found], e->d_name, sizeof names[0]);
            }
            snprintf(owner[found], sizeof owner[0], "%s/%s", dirs[di], names[found]);
        }
        closedir(d);
    }
    /* insertion sort basenames lexically, carrying owner path */
    for (int i = 1; i < nn; i++)
        for (int j = i; j > 0 && strcmp(names[j-1], names[j]) > 0; j--) {
            char tn[64]; safe_copy(tn, names[j-1], sizeof tn);
            safe_copy(names[j-1], names[j], sizeof tn); safe_copy(names[j], tn, sizeof tn);
            char to[256]; safe_copy(to, owner[j-1], sizeof to);
            safe_copy(owner[j-1], owner[j], sizeof to); safe_copy(owner[j], to, sizeof to);
        }
    for (int i = 0; i < nn; i++)
        if (ruleset_load_file(owner[i], rs) > 0) bad = 1;
    return (bad || (!opened && ndirs > 0)) ? -1 : 0;
}

/* Load into a fresh set and swap it in only when usable; a failed load (every
 * dir unreadable, OOM mid-append) or one that comes back empty while rules
 * are live keeps the old set: processing uevents with no rules is worse than
 * running on stale ones. */
static inline int ruleset_reload_swap(struct ruleset *live, const char *const *dirs, int ndirs) {
    struct ruleset fresh = {0};
    int r = ruleset_load_dirs(dirs, ndirs, &fresh);
    if (r != 0 || (fresh.n == 0 && live->n > 0)) {
        ruleset_free(&fresh);
        return -1;
    }
    ruleset_free(live);
    *live = fresh;
    return 0;
}

/* udev glob: split PAT on top-level '|' (respecting [..] classes), fnmatch each. */
static inline int udev_glob(const char *pat, const char *str) {
    const char *seg = pat, *p = pat;
    int inbr = 0;
    for (;; p++) {
        if (*p == '[') inbr = 1;
        else if (*p == ']') inbr = 0;
        if (*p == '\0' || (*p == '|' && !inbr)) {
            size_t len = (size_t)(p - seg);
            char buf[RK_VAL_MAX];
            if (len < sizeof buf) {
                memcpy(buf, seg, len); buf[len] = '\0';
                if (fnmatch(buf, str, 0) == 0) return 1;
            }
            if (*p == '\0') break;
            seg = p + 1;
        }
    }
    return 0;
}

#define DEVCTX_TAGS_MAX 32
#define DEVCTX_SYMLINKS_MAX 32
#define DEVCTX_FINAL_MAX    16
#define DEVCTX_RUNS_MAX 64
#define DEVCTX_ATTRS_CACHE 128

struct attrs_cache_ent {
    unsigned short anc_len;
    signed char    present;
    char           attr[UE_KEY_MAX];
    char           val[UE_VAL_MAX];
};

struct dev_ctx {
    struct uevent *ev;                          /* properties; mutable (R3 grows) */
    const char    *sysroot;                     /* e.g. "/sys" */
    char           sysdir[PATH_MAX];            /* absolute sysfs dir of device */
    char           tags[DEVCTX_TAGS_MAX][UE_KEY_MAX];
    int            ntags;
    char           matched_parent[UE_KEY_MAX];  /* last parent-group match kname */
    char           matched_parent_dir[PATH_MAX]; /* full sysfs path of that ancestor */
    char symlinks[DEVCTX_SYMLINKS_MAX][UE_VAL_MAX];
    int  nsym;
    char mode[8];
    char group[UE_KEY_MAX];
    char owner[UE_KEY_MAX];
    char name[UE_VAL_MAX];
    char result[UE_VAL_MAX];      /* last PROGRAM stdout (trimmed); $result / %c */
    int  dry_run;                 /* skip ATTR{}= sysfs writes (verify tools) */
    int  warm;                    /* restart replay of a device already handled this boot */
    int  link_priority;
    int  watch;
    int  escape;                  /* 0=none, 1=replace */
    char final_keys[DEVCTX_FINAL_MAX][RK_KEY_MAX + RK_SUB_MAX + 2];
    int  nfinal;
    int  last_rule_deferred;
    int  deferred_applies;
    char runs[DEVCTX_RUNS_MAX][UE_VAL_MAX];
    int  run_builtin[DEVCTX_RUNS_MAX];   /* 1 = RUN{builtin}, 0 = RUN{program} */
    int  nruns;
    const char *dbroot;
    const char *cmdline_path;
    struct attrs_cache_ent attrs_cache[DEVCTX_ATTRS_CACHE];
    int  nattrs_cache;
};

static inline int dev_ctx_init(struct dev_ctx *ctx, struct uevent *ev, const char *sysroot) {
    memset(ctx, 0, sizeof *ctx);
    ctx->ev = ev;
    ctx->sysroot = sysroot;
    ctx->dbroot = "/run/udev/data";
    ctx->cmdline_path = "/proc/cmdline";
    const char *dp = uevent_get(ev, "DEVPATH");
    if (!dp) return -1;
    if ((size_t)snprintf(ctx->sysdir, sizeof ctx->sysdir, "%s%s", sysroot, dp) >= sizeof ctx->sysdir)
        return -1;
    return 0;
}

static inline void ctx_add_tag(struct dev_ctx *ctx, const char *t) {
    for (int i = 0; i < ctx->ntags; i++) if (!strcmp(ctx->tags[i], t)) return;
    if (ctx->ntags >= DEVCTX_TAGS_MAX) return;
    safe_copy(ctx->tags[ctx->ntags++], t, UE_KEY_MAX);
}

static inline void ctx_del_tag(struct dev_ctx *ctx, const char *t) {
    int w = 0;
    for (int i = 0; i < ctx->ntags; i++)
        if (strcmp(ctx->tags[i], t) != 0) {
            if (w != i) safe_copy(ctx->tags[w], ctx->tags[i], UE_KEY_MAX);
            w++;
        }
    ctx->ntags = w;
}

static inline void ctx_clear_tags(struct dev_ctx *ctx) { ctx->ntags = 0; }

static inline int udev_wl_ok(char c) {
    return (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') ||
           (c >= '0' && c <= '9') ||
           c == '#' || c == '+' || c == '-' || c == '.' ||
           c == ':' || c == '=' || c == '@' || c == '_' || c == '/';
}

static inline void udev_replace_chars(const char *in, char *out, size_t sz) {
    size_t o = 0;
    for (const char *p = in; *p && o + 1 < sz; ) {
        if (p[0] == '\\' && p[1] == 'x') {          /* preserve \xNN hex encoding */
            out[o++] = *p++;
            if (o + 1 < sz) out[o++] = *p++;
            continue;
        }
        out[o++] = udev_wl_ok(*p) ? *p : '_';
        p++;
    }
    if (sz) out[o] = '\0';
}

static inline void ctx_add_symlink(struct dev_ctx *ctx, const char *link) {
    if (!link || !*link) return;
    for (int i = 0; i < ctx->nsym; i++) if (!strcmp(ctx->symlinks[i], link)) return;
    if (ctx->nsym >= DEVCTX_SYMLINKS_MAX) return;
    safe_copy(ctx->symlinks[ctx->nsym++], link, UE_VAL_MAX);
}

static inline void ctx_del_symlink(struct dev_ctx *ctx, const char *link) {
    int w = 0;
    for (int i = 0; i < ctx->nsym; i++)
        if (strcmp(ctx->symlinks[i], link) != 0) {
            if (w != i) safe_copy(ctx->symlinks[w], ctx->symlinks[i], UE_VAL_MAX);
            w++;
        }
    ctx->nsym = w;
}

static inline void ctx_clear_symlinks(struct dev_ctx *ctx) { ctx->nsym = 0; }

static inline int uevent_set(struct uevent *ev, const char *key, const char *val) {
    for (int i = 0; i < ev->n; i++)
        if (!strcmp(ev->key[i], key)) { safe_copy(ev->val[i], val, UE_VAL_MAX); return 0; }
    if (ev->n >= UE_MAX_KEYS) return -1;
    safe_copy(ev->key[ev->n], key, UE_KEY_MAX);
    safe_copy(ev->val[ev->n], val, UE_VAL_MAX);
    ev->n++;
    return 0;
}

static inline void rs_app(char *out, size_t sz, size_t *o, const char *s) {
    if (!s) return;
    while (*s && *o + 1 < sz) out[(*o)++] = *s++;
    if (sz) out[*o] = '\0';
}

/* Expand match-resolvable substitution tokens; deferred/unknown copied verbatim.
 * repl_ws: replace whitespace inside each substituted VALUE with '_' (SYMLINK/NAME
 * context) so value-internal spaces don't split into multiple links; literal
 * template spaces are preserved. */
static inline int ruleset_subst_ex(const char *in, const struct dev_ctx *ctx, char *out, size_t sz, int repl_ws) {
    size_t o = 0; if (sz) out[0] = '\0';
    const char *dp = uevent_get(ctx->ev, "DEVPATH");
    const char *kname = dp ? pi_base(dp) : "";
    for (const char *p = in; *p; ) {
        if (*p != '$' && *p != '%') { if (o + 1 < sz) { out[o++] = *p; out[o] = '\0'; } p++; continue; }
        char sig = *p;
        if (sig == '$' && p[1] == '$') { rs_app(out, sz, &o, "$"); p += 2; continue; }
        if (sig == '%' && p[1] == '%') { rs_app(out, sz, &o, "%"); p += 2; continue; }
        const char *q = p + 1;
        char name[32]; size_t nl = 0;
        if (sig == '$') { while (((*q >= 'a' && *q <= 'z') || (*q >= 'A' && *q <= 'Z')) && nl < sizeof name - 1) name[nl++] = *q++; }
        else if (*q) { name[nl++] = *q++; }   /* % form: single letter */
        name[nl] = '\0';
        char arg[128]; arg[0] = '\0';
        if (*q == '{') { const char *e = strchr(q, '}');
            if (e) { size_t al = (size_t)(e - (q + 1)); if (al < sizeof arg) { memcpy(arg, q + 1, al); arg[al] = '\0'; } q = e + 1; } }
        char tmp[UE_VAL_MAX];
        const char *rep = NULL; int known = 1;
        if      ((sig == '$' && !strcmp(name, "kernel"))  || (sig == '%' && !strcmp(name, "k"))) rep = kname;
        else if  (sig == '$' && !strcmp(name, "name")) {
            const char *dvn = uevent_get(ctx->ev, "DEVNAME");
            rep = ctx->name[0] ? ctx->name : (dvn && dvn[0]) ? (strncmp(dvn, "/dev/", 5) ? dvn : dvn + 5) : kname; }
        else if ((sig == '$' && !strcmp(name, "number"))  || (sig == '%' && !strcmp(name, "n"))) {
            const char *d = kname + strlen(kname); while (d > kname && d[-1] >= '0' && d[-1] <= '9') d--; rep = d; }
        else if ((sig == '$' && !strcmp(name, "devpath")) || (sig == '%' && !strcmp(name, "p"))) rep = dp ? dp : "";
        else if ((sig == '$' && !strcmp(name, "id"))      || (sig == '%' && !strcmp(name, "b"))) rep = ctx->matched_parent;
        else if ((sig == '$' && !strcmp(name, "major"))   || (sig == '%' && !strcmp(name, "M"))) rep = uevent_get(ctx->ev, "MAJOR");
        else if ((sig == '$' && !strcmp(name, "minor"))   || (sig == '%' && !strcmp(name, "m"))) rep = uevent_get(ctx->ev, "MINOR");
        else if  (sig == '$' && !strcmp(name, "driver"))  rep = uevent_get(ctx->ev, "DRIVER");
        else if ((sig == '$' && !strcmp(name, "sys"))     || (sig == '%' && !strcmp(name, "S"))) rep = ctx->sysroot;
        else if ((sig == '$' && !strcmp(name, "root"))    || (sig == '%' && !strcmp(name, "r"))) rep = "/dev";
        else if ((sig == '$' && !strcmp(name, "env"))     || (sig == '%' && !strcmp(name, "E"))) rep = uevent_get(ctx->ev, arg);
        else if ((sig == '$' && !strcmp(name, "attr"))    || (sig == '%' && !strcmp(name, "s"))) {
            if (pi_sysattr(ctx->sysdir, arg, tmp, sizeof tmp) == 0) rep = tmp;
            else if (ctx->matched_parent_dir[0] &&
                     pi_sysattr(ctx->matched_parent_dir, arg, tmp, sizeof tmp) == 0) rep = tmp;
            else rep = ""; }
        else if ((sig == '$' && !strcmp(name, "result")) || (sig == '%' && !strcmp(name, "c"))) {
            if (arg[0]) {
                int want = atoi(arg), idx = 0; rep = "";
                const char *s = ctx->result;
                while (*s) {
                    while (*s == ' ' || *s == '\t') s++;
                    if (!*s) break;
                    const char *e = s; while (*e && *e != ' ' && *e != '\t') e++;
                    if (++idx == want) { size_t l = (size_t)(e - s); if (l >= sizeof tmp) l = sizeof tmp - 1;
                        memcpy(tmp, s, l); tmp[l] = '\0'; rep = tmp; break; }
                    s = e;
                }
            } else rep = ctx->result;
        }
        else known = 0;
        if (known) {
            const char *use = rep ? rep : "";
            if (repl_ws && (strchr(use, ' ') || strchr(use, '\t'))) {
                char wsb[UE_VAL_MAX]; size_t k = 0;
                for (const char *s = use; *s && k + 1 < sizeof wsb; s++)
                    wsb[k++] = (*s == ' ' || *s == '\t') ? '_' : *s;
                wsb[k] = '\0'; rs_app(out, sz, &o, wsb);
            } else rs_app(out, sz, &o, use);
            p = q;
        }
        else {
            /* deferred/unknown token: copy [p, q) verbatim */
            size_t tl = (size_t)(q - p); char tk[160];
            if (tl < sizeof tk) { memcpy(tk, p, tl); tk[tl] = '\0'; rs_app(out, sz, &o, tk); }
            p = q;
        }
    }
    return 0;
}

static inline int ruleset_subst(const char *in, const struct dev_ctx *ctx, char *out, size_t sz) {
    return ruleset_subst_ex(in, ctx, out, sz, 0);
}

static inline int rk_is_match_op(enum rule_op op) { return op == OP_MATCH_EQ || op == OP_MATCH_NE; }

static inline int rk_cmp(enum rule_op op, const char *pat, const char *actual) {
    int m = udev_glob(pat, actual ? actual : "");
    return (op == OP_MATCH_NE) ? !m : m;
}

/* Like rk_cmp but an absent (NULL) actual never matches — real udev treats a
 * missing sysfs attribute as no-match, not as an empty string. */
static inline int rk_cmp_present(enum rule_op op, const char *pat, const char *actual) {
    int m = (actual != NULL) && udev_glob(pat, actual);
    return (op == OP_MATCH_NE) ? !m : m;
}

/* TEST{<octal>}=="path" / != : $-subst the path, stat it; optional mode mask.
 * A non-absolute path is resolved against the device's sysfs dir (ctx->sysdir),
 * matching real udev's TK_M_TEST SYSPATH-prepend behavior. */
static inline int test_clause_match(const struct rule_clause *c, const struct dev_ctx *ctx) {
    char sub[PATH_MAX], path[PATH_MAX];
    ruleset_subst(c->val, ctx, sub, sizeof sub);
    if (sub[0] == '/') safe_copy(path, sub, sizeof path);
    else if ((size_t)snprintf(path, sizeof path, "%s/%s", ctx->sysdir, sub) >= sizeof path)
        return (c->op == OP_MATCH_NE) ? 1 : 0;
    struct stat st;
    int exists = (stat(path, &st) == 0);
    if (exists && c->subkey[0]) {
        unsigned mode = (unsigned)strtoul(c->subkey, NULL, 8);
        exists = ((st.st_mode & mode) > 0);
    }
    return (c->op == OP_MATCH_NE) ? !exists : exists;
}

static inline const char *ctx_sysattr(struct dev_ctx *ctx, const char *anc, const char *attr) {
    size_t al = strlen(anc);
    int cacheable = !strncmp(anc, ctx->sysdir, al) && (ctx->sysdir[al] == '/' || ctx->sysdir[al] == '\0');
    for (int i = 0; cacheable && i < ctx->nattrs_cache; i++) {
        struct attrs_cache_ent *e = &ctx->attrs_cache[i];
        if (e->anc_len == al && !strcmp(e->attr, attr))
            return e->present ? e->val : NULL;
    }
    if (!cacheable || ctx->nattrs_cache >= DEVCTX_ATTRS_CACHE || al > USHRT_MAX || strlen(attr) >= UE_KEY_MAX) {
        static char b[UE_VAL_MAX];
        int ok = !strcmp(attr, ":subsystem") ? pi_subsystem(anc, b, sizeof b)
               : !strcmp(attr, ":driver")    ? pi_driver(anc, b, sizeof b)
               :                               pi_sysattr(anc, attr, b, sizeof b);
        return ok == 0 ? b : NULL;
    }
    struct attrs_cache_ent *e = &ctx->attrs_cache[ctx->nattrs_cache++];
    e->anc_len = (unsigned short)al;
    safe_copy(e->attr, attr, sizeof e->attr);
    if (!strcmp(attr, ":subsystem"))   e->present = pi_subsystem(anc, e->val, sizeof e->val) == 0;
    else if (!strcmp(attr, ":driver")) e->present = pi_driver(anc, e->val, sizeof e->val) == 0;
    else                               e->present = pi_sysattr(anc, attr, e->val, sizeof e->val) == 0;
    return e->present ? e->val : NULL;
}

/* 1 match / 0 nomatch / -1 not a device-level key */
static inline int match_dev_clause(const struct rule_clause *c, struct dev_ctx *ctx) {
    const struct uevent *ev = ctx->ev;
    if (!strcmp(c->key, "ACTION"))    return rk_cmp(c->op, c->val, uevent_get(ev, "ACTION"));
    if (!strcmp(c->key, "DEVPATH"))   return rk_cmp(c->op, c->val, uevent_get(ev, "DEVPATH"));
    if (!strcmp(c->key, "SUBSYSTEM")) return rk_cmp(c->op, c->val, uevent_get(ev, "SUBSYSTEM"));
    if (!strcmp(c->key, "DRIVER"))    { const char *d = ctx_sysattr(ctx, ctx->sysdir, ":driver");
                                        return rk_cmp(c->op, c->val, d ? d : uevent_get(ev, "DRIVER")); }
    if (!strcmp(c->key, "KERNEL"))    { const char *dp = uevent_get(ev, "DEVPATH");
                                        return rk_cmp(c->op, c->val, dp ? pi_base(dp) : NULL); }
    if (!strcmp(c->key, "ENV"))       return rk_cmp(c->op, c->val, uevent_get(ev, c->subkey));
    if (!strcmp(c->key, "ATTR"))      return rk_cmp_present(c->op, c->val, ctx_sysattr(ctx, ctx->sysdir, c->subkey));
    if (!strcmp(c->key, "TAG")) {
        int has = 0;
        for (int i = 0; i < ctx->ntags; i++) if (udev_glob(c->val, ctx->tags[i])) { has = 1; break; }
        return c->op == OP_MATCH_NE ? !has : has;
    }
    if (!strcmp(c->key, "TEST"))  return test_clause_match(c, ctx);
    if (!strcmp(c->key, "RESULT")) return rk_cmp(c->op, c->val, ctx->result);
    if (!strcmp(c->key, "NAME"))   return rk_cmp(c->op, c->val, ctx->name);
    return -1;   /* parent key (SUBSYSTEMS/…) or R4 conditional (PROGRAM) */
}

static inline int rk_is_parent_key(const char *k) {
    return !strcmp(k, "SUBSYSTEMS") || !strcmp(k, "KERNELS") ||
           !strcmp(k, "DRIVERS")    || !strcmp(k, "ATTRS")   || !strcmp(k, "TAGS");
}

static inline int parent_clause_on(const struct rule_clause *c, const char *anc,
                                   struct dev_ctx *ctx) {
    if (!strcmp(c->key, "SUBSYSTEMS"))
        return rk_cmp(c->op, c->val, ctx_sysattr(ctx, anc, ":subsystem"));
    if (!strcmp(c->key, "KERNELS"))
        return rk_cmp(c->op, c->val, pi_base(anc));
    if (!strcmp(c->key, "DRIVERS"))
        return rk_cmp(c->op, c->val, ctx_sysattr(ctx, anc, ":driver"));
    if (!strcmp(c->key, "ATTRS"))
        return rk_cmp_present(c->op, c->val, ctx_sysattr(ctx, anc, c->subkey));
    if (!strcmp(c->key, "TAGS")) {
        int has = 0;
        for (int i = 0; i < ctx->ntags; i++) if (udev_glob(c->val, ctx->tags[i])) { has = 1; break; }
        return c->op == OP_MATCH_NE ? !has : has;
    }
    return 0;
}

/* climb from ctx->sysdir (self first) up to sysroot; match iff one ancestor
 * satisfies ALL nc clauses. Records that ancestor's basename in matched_parent. */
static inline int parent_group_match(const struct rule_clause *cl, int nc, struct dev_ctx *ctx) {
    char anc[PATH_MAX];
    safe_copy(anc, ctx->sysdir, sizeof anc);
    for (;;) {
        int all = 1;
        for (int k = 0; k < nc; k++)
            if (!parent_clause_on(&cl[k], anc, ctx)) { all = 0; break; }
        if (all) { safe_copy(ctx->matched_parent, pi_base(anc), UE_KEY_MAX);
                   safe_copy(ctx->matched_parent_dir, anc, sizeof ctx->matched_parent_dir); return 1; }
        if (strlen(anc) <= strlen(ctx->sysroot)) return 0;   /* don't climb above sysroot */
        if (pi_parent(anc) != 0) return 0;
    }
}

/* Helpers that change device state (alsactl restore reloads mixers): never in
 * a dry run, and not in a restart's replay either. systemd-udevd never replays
 * on restart; a second restore here put every upgrade's volume back to the
 * last saved state. */
static inline int dry_run_skips(const struct dev_ctx *ctx, const char *cmd) {
    if (!ctx->dry_run && !ctx->warm) return 0;
    size_t n = strcspn(cmd, " \t");
    const char *b = cmd + n;
    while (b > cmd && b[-1] != '/') b--;
    return (size_t)(cmd + n - b) == 7 && !strncmp(b, "alsactl", 7);
}

static inline int rule_match(const struct rule *r, struct dev_ctx *ctx) {
    ctx->last_rule_deferred = 0;
    for (int i = 0; i < r->nclause; i++) {
        const struct rule_clause *c = &r->clause[i];
        if (!strcmp(c->key, "PROGRAM")) {
            char sv[UE_VAL_MAX]; ruleset_subst(c->val, ctx, sv, sizeof sv);
            if (dry_run_skips(ctx, sv)) return 0;
            char rout[UE_VAL_MAX];
            int rc = udev_run_capture(sv, rout, sizeof rout);
            if (rc != 0) return 0;               /* gate on exit status */
            size_t l = strlen(rout);
            while (l && (rout[l-1] == '\n' || rout[l-1] == '\r' ||
                         rout[l-1] == ' ' || rout[l-1] == '\t')) rout[--l] = '\0';
            safe_copy(ctx->result, rout, sizeof ctx->result);
            continue;
        }
        if (!rk_is_match_op(c->op)) {
            continue;    /* assignments: R3 */
        }
        int d = match_dev_clause(c, ctx);
        if (d == 0) return 0;
        if (d == 1) continue;
        /* d == -1: a parent-match group, or an unported match key */
        if (rk_is_parent_key(c->key)) {
            int j = i;
            while (j < r->nclause && rk_is_match_op(r->clause[j].op) &&
                   rk_is_parent_key(r->clause[j].key)) j++;
            if (!parent_group_match(&r->clause[i], j - i, ctx)) return 0;
            i = j - 1;   /* for-loop ++ advances past the group */
            continue;
        }
        ctx->last_rule_deferred = 1;   /* a deferred conditional was skipped */
        continue;   /* unknown match key: deferred */
    }
    return 1;
}

static inline void ctx_final_token(const struct rule_clause *c, char *out, size_t sz) {
    if (c->subkey[0]) snprintf(out, sz, "%s{%s}", c->key, c->subkey);
    else              snprintf(out, sz, "%s", c->key);
}

static inline int ctx_key_final(const struct dev_ctx *ctx, const struct rule_clause *c) {
    char tok[RK_KEY_MAX + RK_SUB_MAX + 2]; ctx_final_token(c, tok, sizeof tok);
    for (int i = 0; i < ctx->nfinal; i++) if (!strcmp(ctx->final_keys[i], tok)) return 1;
    return 0;
}

static inline void ctx_lock_final(struct dev_ctx *ctx, const struct rule_clause *c) {
    if (ctx_key_final(ctx, c) || ctx->nfinal >= DEVCTX_FINAL_MAX) return;
    ctx_final_token(c, ctx->final_keys[ctx->nfinal++], RK_KEY_MAX + RK_SUB_MAX + 2);
}

static inline void apply_options(struct dev_ctx *ctx, const char *val) {
    const char *p = val;
    while (*p) {
        while (*p == ',' || *p == ' ' || *p == '\t') p++;
        const char *s = p;
        while (*p && *p != ',' && *p != ' ' && *p != '\t') p++;
        size_t len = (size_t)(p - s);
        char tok[128];
        if (len == 0 || len >= sizeof tok) continue;
        memcpy(tok, s, len); tok[len] = '\0';
        if      (!strncmp(tok, "link_priority=", 14)) ctx->link_priority = atoi(tok + 14);
        else if (!strcmp(tok, "string_escape=replace")) ctx->escape = 1;
        else if (!strcmp(tok, "string_escape=none"))    ctx->escape = 0;
        else if (!strcmp(tok, "watch")) ctx->watch = 1;
        else if (!strcmp(tok, "nowatch")) ctx->watch = 0;
    }
}

/* add each whitespace-separated symlink token (escaped) from a SYMLINK value */
static inline void apply_symlink_value(struct dev_ctx *ctx, const char *v, enum rule_op op) {
    if (!uevent_get(ctx->ev, "DEVNAME")) return;   /* no devnode -> no symlinks (real udev) */
    if (op == OP_ASSIGN || op == OP_ASSIGN_FINAL) ctx_clear_symlinks(ctx);
    if (ctx->escape) {                    /* whole value -> one escaped link */
        char e[UE_VAL_MAX]; udev_replace_chars(v, e, sizeof e);
        if (op == OP_ASSIGN_SUB) ctx_del_symlink(ctx, e); else ctx_add_symlink(ctx, e);
        return;
    }
    const char *p = v;
    while (*p) {
        while (*p == ' ' || *p == '\t') p++;
        const char *s = p;
        while (*p && *p != ' ' && *p != '\t') p++;
        size_t len = (size_t)(p - s);
        if (!len) continue;
        char raw[UE_VAL_MAX], e[UE_VAL_MAX];
        if (len >= sizeof raw) len = sizeof raw - 1;
        memcpy(raw, s, len); raw[len] = '\0';
        udev_replace_chars(raw, e, sizeof e);
        if (op == OP_ASSIGN_SUB) ctx_del_symlink(ctx, e); else ctx_add_symlink(ctx, e);
    }
}

/* 1 if the key was present on the cmdline (property imported), 0 otherwise. */
static inline int import_cmdline(struct dev_ctx *ctx, const char *key) {
    FILE *f = fopen(ctx->cmdline_path, "r");
    if (!f) return 0;
    char buf[4096];
    size_t n = fread(buf, 1, sizeof buf - 1, f);
    fclose(f);
    buf[n] = '\0';
    char val[UE_VAL_MAX];
    int r = cmdline_get(buf, key, 0, 0, val, sizeof val);
    if (r < 0) return 0;
    uevent_set(ctx->ev, key, r ? val : "1");
    return 1;
}
static inline void import_db(struct dev_ctx *ctx, const char *key) {
    char fn[128];
    if (udev_db_filename(ctx->ev, fn, sizeof fn) != 0) return;
    char path[PATH_MAX];
    if ((size_t)snprintf(path, sizeof path, "%s/%s", ctx->dbroot, fn) >= sizeof path) return;
    struct uevent rec;
    if (udev_db_read_eprops(path, &rec) != 0) return;
    const char *v = uevent_get(&rec, key);
    if (v) uevent_set(ctx->ev, key, v);
}
static inline void import_parent(struct dev_ctx *ctx, const char *keypat) {
    char pdir[PATH_MAX];
    safe_copy(pdir, ctx->sysdir, sizeof pdir);
    if (pi_parent(pdir) != 0) return;                 /* no parent */
    struct uevent pev;
    if (uevent_from_sysfs(ctx->sysroot, pdir, &pev) != 0) return;
    char fn[128];
    if (udev_db_filename(&pev, fn, sizeof fn) != 0) return;
    char path[PATH_MAX];
    if ((size_t)snprintf(path, sizeof path, "%s/%s", ctx->dbroot, fn) >= sizeof path) return;
    struct uevent rec;
    if (udev_db_read_eprops(path, &rec) != 0) return;
    for (int i = 0; i < rec.n; i++)
        if (udev_glob(keypat, rec.key[i]))
            uevent_set(ctx->ev, rec.key[i], rec.val[i]);
}

static inline void import_kv_lines(struct dev_ctx *ctx, const char *text) {
    const char *p = text;
    while (*p) {
        const char *nl = strchr(p, '\n'); size_t len = nl ? (size_t)(nl - p) : strlen(p);
        char line[UE_VAL_MAX]; if (len >= sizeof line) len = sizeof line - 1;
        memcpy(line, p, len); line[len] = '\0';
        char *eq = strchr(line, '=');
        if (eq) { *eq = '\0'; uevent_set(ctx->ev, line, eq + 1); }
        if (!nl) break;
        p = nl + 1;
    }
}

static inline int builtin_name_bit(const char *name) {
    if (!strcmp(name, "hwdb"))     return UB_HWDB;
    if (!strcmp(name, "path_id"))  return UB_PATH;
    if (!strcmp(name, "usb_id"))   return UB_USB;
    if (!strcmp(name, "input_id")) return UB_INPUT;
    if (!strcmp(name, "net_id"))   return UB_NET;
    if (!strcmp(name, "net_setup_link")) return UB_NETLINK;
    if (!strcmp(name, "blkid"))    return UB_BLKID;
    if (!strcmp(name, "ata_id"))   return UB_ATA;
    if (!strcmp(name, "v4l_id"))   return UB_V4L;
    if (!strcmp(name, "cdrom_id")) return UB_CDROM;
    if (!strcmp(name, "fido_id"))  return UB_FIDO;
    if (!strcmp(name, "dissect_image")) return UB_DISSECT;
    return 0;   /* keyboard, factory_reset, btrfs, ... */
}

/* 1 = continue applying rule; 0 = hard gate (stop this rule). */
static inline int apply_import(struct dev_ctx *ctx, const struct rule_clause *c, const char *sv) {
    if (!strcmp(c->subkey, "cmdline")) { return import_cmdline(ctx, c->val); }
    if (!strcmp(c->subkey, "db"))      { import_db(ctx, c->val);      return 1; }
    if (!strcmp(c->subkey, "parent"))  { import_parent(ctx, c->val);  return 1; }
    if (!strcmp(c->subkey, "builtin")) {
        char bstore[32][UE_VAL_MAX]; char *bv[33];
        if (udev_argv_split(sv, bstore, bv, 32) <= 0) { ctx->last_rule_deferred = 1; return 1; }
        const char *bbase = strrchr(bv[0], '/'); bbase = bbase ? bbase + 1 : bv[0];
        int bit = builtin_name_bit(bbase);
        if (bit == 0) { ctx->last_rule_deferred = 1; return 1; }   /* un-ported: defer, no gate */
        char devnode[PATH_MAX]; const char *dn = NULL;
        const char *name = uevent_get(ctx->ev, "DEVNAME");
        if (name && *name) { snprintf(devnode, sizeof devnode, "/dev/%s", name); dn = devnode; }
        const char *dp = uevent_get(ctx->ev, "DEVPATH");
        int rc = run_builtin_bit(ctx->sysroot, dp ? dp : "", dn, ctx->ev, bit);
        return (rc < 0) ? 0 : 1;   /* hard gate on builtin failure */
    }
    if (!strcmp(c->subkey, "program")) {
        char store[32][UE_VAL_MAX]; char *pv[33];
        if (udev_argv_split(sv, store, pv, 32) <= 0) { ctx->last_rule_deferred = 1; return 1; }
        const char *base = strrchr(pv[0], '/'); base = base ? base + 1 : pv[0];
        int bit = builtin_name_bit(base);
        if (bit) {
            char devnode[PATH_MAX]; const char *dn = NULL;
            const char *name = uevent_get(ctx->ev, "DEVNAME");
            if (name && *name) { snprintf(devnode, sizeof devnode, "/dev/%s", name); dn = devnode; }
            const char *dp = uevent_get(ctx->ev, "DEVPATH");
            int rc = run_builtin_bit(ctx->sysroot, dp ? dp : "", dn, ctx->ev, bit);
            return (rc < 0) ? 0 : 1;
        }
        if (dry_run_skips(ctx, sv)) return 1;
        char rout[8192];   /* IMPORT{program} emits multi-line KEY=VAL; dmi_memory_id ~1.3KB */
        int rc = udev_run_capture(sv, rout, sizeof rout);
        if (rc != 0) return 0;
        import_kv_lines(ctx, rout);
        return 1;
    }
    /* file / other: deferred */
    ctx->last_rule_deferred = 1;
    return 1;
}

static inline void ctx_add_run(struct dev_ctx *ctx, const char *v, int is_builtin) {
    if (ctx->nruns >= DEVCTX_RUNS_MAX) return;
    /* only warm: a dry run still lists what RUN would do */
    if (ctx->warm && !is_builtin && dry_run_skips(ctx, v)) return;
    ctx->run_builtin[ctx->nruns] = is_builtin;
    safe_copy(ctx->runs[ctx->nruns++], v, UE_VAL_MAX);
}

static inline const char *apply_rule(const struct rule *r, struct dev_ctx *ctx) {
    for (int i = 0; i < r->nclause; i++) {
        const struct rule_clause *c = &r->clause[i];
        if (rk_is_match_op(c->op)) continue;
        if (!strcmp(c->key, "PROGRAM")) continue;   /* executed in match phase */

        if (!strcmp(c->key, "GOTO"))  return c->val;
        if (!strcmp(c->key, "LABEL")) continue;

        if (ctx_key_final(ctx, c)) continue;

        char sv[UE_VAL_MAX];
        ruleset_subst(c->val, ctx, sv, sizeof sv);

        if (!strcmp(c->key, "ENV")) {
            uevent_set(ctx->ev, c->subkey, sv);
        } else if (!strcmp(c->key, "TAG")) {
            if (c->op == OP_ASSIGN_SUB) ctx_del_tag(ctx, sv);
            else { if (c->op == OP_ASSIGN || c->op == OP_ASSIGN_FINAL) ctx_clear_tags(ctx);
                   ctx_add_tag(ctx, sv); }
        } else if (!strcmp(c->key, "SYMLINK")) {
            char svl[UE_VAL_MAX]; ruleset_subst_ex(c->val, ctx, svl, sizeof svl, 1);
            apply_symlink_value(ctx, svl, c->op);
        } else if (!strcmp(c->key, "OPTIONS")) {
            apply_options(ctx, sv);
        } else if (!strcmp(c->key, "MODE")) {
            safe_copy(ctx->mode, sv, sizeof ctx->mode);
        } else if (!strcmp(c->key, "GROUP")) {
            safe_copy(ctx->group, sv, sizeof ctx->group);
        } else if (!strcmp(c->key, "OWNER")) {
            safe_copy(ctx->owner, sv, sizeof ctx->owner);
        } else if (!strcmp(c->key, "NAME")) {
            safe_copy(ctx->name, sv, sizeof ctx->name);
        } else if (!strcmp(c->key, "IMPORT")) {
            if (apply_import(ctx, c, sv) == 0) return NULL;   /* hard gate: stop this rule */
        } else if (!strcmp(c->key, "RUN")) {
            ctx_add_run(ctx, sv, !strcmp(c->subkey, "builtin"));
        } else if (!strcmp(c->key, "ATTR")) {
            if (c->subkey[0] && !ctx->dry_run) {
                char p[PATH_MAX];
                if ((size_t)snprintf(p, sizeof p, "%s/%s", ctx->sysdir, c->subkey) < sizeof p) {
                    FILE *f = fopen(p, "w");
                    if (f) {
                        fputs(sv, f);
                        fclose(f);
                        ctx->nattrs_cache = 0;
                    }
                }
            }
        }

        if (c->op == OP_ASSIGN_FINAL) ctx_lock_final(ctx, c);
    }
    return NULL;
}

/* Find the first rule at index >= from carrying LABEL=="label"; -1 if none. */
static inline int ruleset_find_label(const struct ruleset *rs, int from, const char *label) {
    for (int i = from; i < rs->n; i++) {
        const struct rule *r = &rs->rules[i];
        if (r->label_clause < 0) continue;
        for (int k = r->label_clause; k < r->nclause; k++) {
            const struct rule_clause *c = &r->clause[k];
            if (!strcmp(c->key, "LABEL") && !strcmp(c->val, label)) return i;
        }
    }
    return -1;
}

static inline int ruleset_apply(const struct ruleset *rs, struct dev_ctx *ctx) {
    for (int i = 0; i < rs->n; ) {
        if (!rule_match(&rs->rules[i], ctx)) { i++; continue; }
        const char *goto_label = apply_rule(&rs->rules[i], ctx);
        if (ctx->last_rule_deferred) ctx->deferred_applies++;
        if (goto_label) {
            int t = ruleset_find_label(rs, i + 1, goto_label);
            if (t < 0) break;      /* forward label not found: stop */
            i = t;
        } else {
            i++;
        }
    }
    return 0;
}

#endif /* UDEV_RULESET_H */
