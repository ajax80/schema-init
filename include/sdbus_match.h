#ifndef SDBUS_MATCH_H
#define SDBUS_MATCH_H

/* AddMatch rule parsing + signal matching. Grammar: comma-separated
   key='value' pairs (D-Bus match rules). A key the spec doesn't define is
   refused, as dbus-daemon refuses it: ignored, it would only broaden the rule.
   argN= and argNpath= for N >= 1 are the spec's and clients send them, but the
   router decodes only arg0: they are accepted and don't narrow. An AddMatch
   client's library filters what it gets; a monitor (BecomeMonitor, privileged)
   sees the extra traffic unfiltered. arg0= and arg0namespace= also see an
   object-path arg0, which dbus-daemon matches only with arg0path= (follow-up). eavesdrop= is accepted and has no effect:
   only BecomeMonitor sees traffic not meant for it. Escaped quotes in values
   are not supported (interface/member/path names never contain them). */

#include <stdlib.h>
#include <string.h>

typedef struct {
    char *type, *interface, *member, *path, *path_namespace, *sender, *destination;
    char *arg0, *arg0namespace, *arg0path;
    char *raw;                 /* verbatim rule, for exact-string removal */
} sdbus_match_rule;

/* bytes: what the stored rules retain (sdbus_match_rule_cost each); peaks for
   Debug.Stats, which sizes the per-uid and broker-wide caps */
struct sdbus_matchset { sdbus_match_rule *rules; int n, peak_n; size_t bytes, peak_bytes; };
typedef struct sdbus_matchset sdbus_matchset;

static inline sdbus_matchset *sdbus_match_new(void) { return calloc(1, sizeof(sdbus_matchset)); }

static inline void sdbus__rule_clear(sdbus_match_rule *r) {
    free(r->type); free(r->interface); free(r->member);
    free(r->path); free(r->path_namespace); free(r->sender); free(r->destination);
    free(r->arg0); free(r->arg0namespace); free(r->arg0path); free(r->raw);
    memset(r, 0, sizeof *r);
}

/* argN or argNpath, 1 <= N <= 63, no leading zero */
static inline int sdbus__argn_key(const char *k, size_t klen) {
    if (klen < 4 || strncmp(k, "arg", 3) != 0) return 0;
    size_t i = 3, n = 0;
    if (k[i] < '1' || k[i] > '9') return 0;
    while (i < klen && k[i] >= '0' && k[i] <= '9') n = n * 10 + (size_t)(k[i++] - '0');
    if (n > 63 || i - 3 > 2) return 0;
    return i == klen || (klen - i == 4 && !strncmp(k + i, "path", 4));
}

/* the whitespace dbus-daemon skips around a key; no \v or \f */
static inline int sdbus__rule_space(char c) {
    return c == ' ' || c == '\t' || c == '\n' || c == '\r';
}

/* parse "key='value',key='value'" into r; returns 0 ok, -1 malformed. strict
   refuses keys the spec doesn't define (AddMatch); a restored rule, which an
   older broker accepted, isn't strict. */
static inline int sdbus__parse_rule(const char *rule, sdbus_match_rule *r, int strict) {
    memset(r, 0, sizeof *r);
    const char *p = rule;
    while (*p) {
        while (sdbus__rule_space(*p) || *p == ',') p++;
        if (!*p) break;
        const char *k = p;
        while (*p && *p != '=' && *p != ',') p++;
        if (*p != '=') { sdbus__rule_clear(r); return -1; }
        size_t klen = (size_t)(p - k);
        /* trim, don't stop at whitespace: a restored rule may have some inside an unknown key */
        while (klen && sdbus__rule_space(k[klen - 1])) klen--;
        p++;                                   /* skip '=' */
        if (*p != '\'') { sdbus__rule_clear(r); return -1; }
        p++;                                   /* skip opening quote */
        const char *v = p;
        while (*p && *p != '\'') p++;
        if (*p != '\'') { sdbus__rule_clear(r); return -1; }
        size_t vlen = (size_t)(p - v);
        p++;                                   /* skip closing quote */

        char *val = malloc(vlen + 1);
        memcpy(val, v, vlen); val[vlen] = '\0';
        char **slot = NULL;
        if (klen == 4 && !strncmp(k, "type", 4)) slot = &r->type;
        else if (klen == 9 && !strncmp(k, "interface", 9)) slot = &r->interface;
        else if (klen == 6 && !strncmp(k, "member", 6)) slot = &r->member;
        else if (klen == 4 && !strncmp(k, "path", 4)) slot = &r->path;
        else if (klen == 14 && !strncmp(k, "path_namespace", 14)) slot = &r->path_namespace;
        else if (klen == 6 && !strncmp(k, "sender", 6)) slot = &r->sender;
        else if (klen == 11 && !strncmp(k, "destination", 11)) slot = &r->destination;
        else if (klen == 4 && !strncmp(k, "arg0", 4)) slot = &r->arg0;
        else if (klen == 13 && !strncmp(k, "arg0namespace", 13)) slot = &r->arg0namespace;
        else if (klen == 8 && !strncmp(k, "arg0path", 8)) slot = &r->arg0path;
        else if (strict && !(klen == 9 && !strncmp(k, "eavesdrop", 9)) && !sdbus__argn_key(k, klen)) {
            free(val); sdbus__rule_clear(r); return -1;
        }
        if (slot) { free(*slot); *slot = val; } else free(val);
    }
    r->raw = strdup(rule);
    return 0;
}

/* dbus-daemon's DBUS_MAXIMUM_MATCH_RULE_LENGTH. Without it one rule could be as
   large as a whole message (~16 MB), x512 rules x every conn, held in the root broker. */
#define SDBUS_MAX_MATCH_RULE_LEN 1024
#define SDBUS_MATCH_TOO_LONG (-2)

/* Conservative retained cost of a len-byte rule: its slot in the rules array, the
   raw copy, parsed copies of up to 10 fields (values together <= len), and malloc
   overhead for those 11 allocations (glibc: <= 24 B each, rounded up). */
#define SDBUS_MATCH_ALLOC_OVERHEAD 32
static inline size_t sdbus_match_rule_cost(size_t len) {
    return sizeof(sdbus_match_rule) + (len + 1) + (len + 10) + 11 * SDBUS_MATCH_ALLOC_OVERHEAD;
}

static inline int sdbus__match_append(sdbus_matchset *m, const char *rule, int strict) {
    sdbus_match_rule r;
    if (sdbus__parse_rule(rule, &r, strict) != 0) return -1;
    m->rules = realloc(m->rules, (m->n + 1) * sizeof *m->rules);
    m->rules[m->n++] = r;
    m->bytes += sdbus_match_rule_cost(strlen(rule));
    if (m->n > m->peak_n) m->peak_n = m->n;
    if (m->bytes > m->peak_bytes) m->peak_bytes = m->bytes;
    return 0;
}

/* 0 added, -1 malformed, SDBUS_MATCH_TOO_LONG over the length limit. */
static inline int sdbus_match_add(sdbus_matchset *m, const char *rule) {
    if (strlen(rule) > SDBUS_MAX_MATCH_RULE_LEN) return SDBUS_MATCH_TOO_LONG;
    return sdbus__match_append(m, rule, 1);
}

static inline int sdbus_match_remove(sdbus_matchset *m, const char *rule) {
    for (int i = 0; i < m->n; i++) {
        if (!strcmp(m->rules[i].raw, rule)) {
            m->bytes -= sdbus_match_rule_cost(strlen(m->rules[i].raw));
            sdbus__rule_clear(&m->rules[i]);
            m->rules[i] = m->rules[--m->n];
            /* give the slot back, so bytes (which refunded it) stays true */
            if (!m->n) { free(m->rules); m->rules = NULL; }
            else { sdbus_match_rule *t = realloc(m->rules, m->n * sizeof *m->rules); if (t) m->rules = t; }
            return 0;
        }
    }
    return -1;                                  /* not found */
}

static inline int sdbus__eqornull(const char *constraint, const char *field) {
    if (!constraint) return 1;                  /* absent constraint = wildcard */
    return field && !strcmp(constraint, field);
}

/* path_namespace matches path itself or any path under it. */
static inline int sdbus__ns_match(const char *ns, const char *path) {
    if (!ns) return 1;
    if (!path) return 0;
    size_t nl = strlen(ns);
    if (strncmp(ns, path, nl) != 0) return 0;
    return path[nl] == '\0' || path[nl] == '/' || (nl == 1 && ns[0] == '/');
}

/* A rule's sender= may name the emitter by its unique name (":1.N") or by any
   well-known name it owns; on the wire a signal's sender is always the unique
   name, so match the constraint against the unique name AND the sender's owned
   well-known set. Without this, a sender='well.known.Name' subscription (what
   gvfs/Solid/gdbus register) never matches a service that emits as ":1.N". */
static inline int sdbus__sender_match(const char *constraint, const char *uniq,
                                      const char **owned, int n_owned) {
    if (!constraint) return 1;                  /* absent = wildcard */
    if (uniq && !strcmp(constraint, uniq)) return 1;
    for (int i = 0; i < n_owned; i++)
        if (owned[i] && !strcmp(constraint, owned[i])) return 1;
    return 0;
}

/* arg0 constrains the signal's first body argument (a string): arg0= is exact;
   arg0namespace= matches the value or any dotted name under it (NameOwnerChanged
   namespace watches). A rule with neither is unconstrained. arg0 is NULL when the
   signal's first argument is not a string, so an arg-constrained rule never matches
   such a signal. */
static inline int sdbus__arg0_match(const sdbus_match_rule *r, const char *arg0) {
    if (r->arg0 && (!arg0 || strcmp(r->arg0, arg0) != 0)) return 0;
    if (r->arg0namespace) {
        if (!arg0) return 0;
        size_t nl = strlen(r->arg0namespace);
        if (strncmp(r->arg0namespace, arg0, nl) != 0) return 0;
        if (arg0[nl] != '\0' && arg0[nl] != '.') return 0;
    }
    /* arg0path=: equal, or one is a '/'-ended prefix of the other (spec) */
    if (r->arg0path) {
        if (!arg0) return 0;
        size_t rl = strlen(r->arg0path), al = strlen(arg0);
        if (strcmp(r->arg0path, arg0) != 0 &&
            !(rl && rl < al && r->arg0path[rl - 1] == '/' && !strncmp(r->arg0path, arg0, rl)) &&
            !(al && al < rl && arg0[al - 1] == '/' && !strncmp(r->arg0path, arg0, al)))
            return 0;
    }
    return 1;
}

/* 1 if any stored rule accepts this signal. sender_uniq is the emitter's unique
   name; sender_owned/n_owned are the well-known names it owns (may be NULL/0).
   arg0 is the signal's first body argument when it is a string, else NULL. */
static inline int sdbus_match_signal(sdbus_matchset *m, const char *interface,
                              const char *member, const char *path,
                              const char *sender_uniq, const char **sender_owned,
                              int n_owned, const char *arg0) {
    for (int i = 0; i < m->n; i++) {
        sdbus_match_rule *r = &m->rules[i];
        if (r->type && strcmp(r->type, "signal") != 0) continue;
        /* these are broadcasts, which carry no destination; a directed signal
           goes to its destination without consulting matches */
        if (r->destination) continue;
        if (!sdbus__eqornull(r->interface, interface)) continue;
        if (!sdbus__eqornull(r->member, member)) continue;
        if (!sdbus__eqornull(r->path, path)) continue;
        if (!sdbus__sender_match(r->sender, sender_uniq, sender_owned, n_owned)) continue;
        if (!sdbus__ns_match(r->path_namespace, path)) continue;
        if (!sdbus__arg0_match(r, arg0)) continue;
        return 1;
    }
    return 0;
}

/* BecomeMonitor filtering: like sdbus_match_signal but for any message type
   (type= may name method_call/method_return/error/signal) and with destination=.
   sender/destination constraints match the peer's unique name or any well-known
   name it owns. A set with no rules accepts everything. */
static inline int sdbus_match_message(sdbus_matchset *m, const char *type,
                                      const char *interface, const char *member,
                                      const char *path, const char *arg0,
                                      const char *sender, const char **sender_owned, int n_sender_owned,
                                      const char *dest, const char **dest_owned, int n_dest_owned) {
    if (!m || m->n == 0) return 1;
    for (int i = 0; i < m->n; i++) {
        sdbus_match_rule *r = &m->rules[i];
        if (!sdbus__eqornull(r->type, type)) continue;
        if (!sdbus__eqornull(r->interface, interface)) continue;
        if (!sdbus__eqornull(r->member, member)) continue;
        if (!sdbus__eqornull(r->path, path)) continue;
        if (!sdbus__sender_match(r->sender, sender, sender_owned, n_sender_owned)) continue;
        if (!sdbus__sender_match(r->destination, dest, dest_owned, n_dest_owned)) continue;
        if (!sdbus__ns_match(r->path_namespace, path)) continue;
        if (!sdbus__arg0_match(r, arg0)) continue;
        return 1;
    }
    return 0;
}

static inline void sdbus_match_free(sdbus_matchset *m) {
    if (!m) return;
    for (int i = 0; i < m->n; i++) sdbus__rule_clear(&m->rules[i]);
    free(m->rules); free(m);
}

#endif
