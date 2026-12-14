#ifndef SDBUS_CONN_H
#define SDBUS_CONN_H

/* Per-connection state and credential capture. The broker owns connection
   lifecycle; libdbus never sees the socket. Credentials come from SO_PEERCRED
   (authoritative uid/gid/pid) plus getgrouplist for the full supplementary set
   — the same derivation as the SP0 corpus's GetConnectionCredentials.
   UnixGroupIDs, so the policy engine sees identical gids. */

#include <sys/socket.h>
#include <sys/types.h>
#include <pwd.h>
#include <grp.h>
#include <unistd.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <stdint.h>
#include <errno.h>
#include <fcntl.h>
#include <sys/stat.h>
#include "sdbus_match.h"

#define SDBUS_MAX_GIDS 64
#define SDBUS_MAX_PENDING_FDS 16
/* Pre-auth input ceiling. The SASL handshake is line-based (CRLF); an unauthed
   peer that never sends a CRLF would otherwise grow c->in without bound (and the
   per-feed CRLF scan is linear in it). The D-Bus spec caps an auth line at 16384
   bytes; hold a little slack for pipelined lines, then reject. */
#define SDBUS_MAX_AUTH_BYTES (16 * 1024)
/* Per-connection match-rule ceiling and per-uid connection ceiling — the same
   defaults dbus-daemon enforces (max_match_rules_per_connection / max_connections
   _per_user). Both bound memory a single local user can pin in the root broker. */
#define SDBUS_MAX_MATCH_RULES 512
#define SDBUS_MAX_CONN_PER_UID 256
/* per-connection outbound backlog ceiling. A reader that stops draining must not
   grow the broker's memory without bound: the broadcast path keeps enqueuing onto
   it (25k PropertiesChanged/session), and a stuck reader emits no epoll event of
   its own, so the cap is enforced here, at enqueue, not on the victim's events. */
#define SDBUS_MAX_OUTGOING_BYTES (16 * 1024 * 1024)

/* one queued outbound message: its bytes and the unix fds bound to it. Keeping
   fds per-chunk is what makes SCM_RIGHTS relay correct under partial writes. */
typedef struct { unsigned char *b; int len, off; int fds[SDBUS_MAX_PENDING_FDS]; int nfds; } sdbus_outchunk;

/* per-connection inbound ceiling. A client that dribbles a never-completing
   message grows c->in toward the message's declared length (up to SDBUS_MAX_MSG),
   and 256 such conns/uid would pin ~32 GB in the root broker. Cap it so a fully
   received message can always be relayed in one outbound chunk: the outbound
   enqueue refuses at oq_bytes + len + sizeof(chunk) > SDBUS_MAX_OUTGOING_BYTES,
   so leave room for that chunk struct -- otherwise an exactly-limit message is
   accepted inbound only to reap the recipient on delivery. */
#define SDBUS_MAX_CONN_PENDING (SDBUS_MAX_OUTGOING_BYTES - (long)sizeof(sdbus_outchunk))

typedef struct {
    int fd, id;
    int authed, auth_ok, said_hello, negotiated_fd, saw_nul;   /* auth_ok: an AUTH succeeded (OK sent) */
    uid_t uid; gid_t gid; pid_t pid;
    int gids[SDBUS_MAX_GIDS]; int n_gids;
    const char *unique;                 /* ":1.N", set at Hello */
    unsigned char *in;  int in_len, in_cap, in_over;   /* in_over: pending exceeded the cap -> drop */
    unsigned char *out; int out_len, out_cap;   /* scratch for auth/driver bytes */
    int pending_fds[SDBUS_MAX_PENDING_FDS]; int n_pending_fds;   /* received, awaiting a full msg */
    sdbus_outchunk *oq; int n_oq, oq_head, oq_cap;   /* ordered outbound queue */
    long oq_bytes;                              /* unsent bytes across oq[oq_head..n_oq), plus each live chunk's struct */
    int oq_over;                                /* backlog exceeded the cap -> reap */
    sdbus_matchset *matches;
    int is_monitor;                             /* BecomeMonitor: receive-only copy tap */
    sdbus_matchset *mon_matches;                /* its rules; NULL = everything */
    size_t match_charged;                       /* bytes of both sets charged to sdbus__mq */
    uid_t principal; int principal_set;         /* resource-accounting identity, pinned at connect */
} sdbus_conn;

/* Accounting principal. Subordinate uids (/etc/subuid: rootless containers) are
   each a distinct uid to SO_PEERCRED, so one user owning a 65536-uid range would
   get 65536 times every per-uid limit (connections, match memory, pending
   replies). They are charged to the range's owner instead. Only accounting
   changes: authorization, policy, credentials and the root exemption all keep
   the authenticated uid. Pinned when the connection is made (and carried across
   a restart), so editing the file later never moves an existing conn's charge.
   - a uid that is a real account (getpwuid) is its own principal, even inside a
     range: a range proves what newuidmap may grant, not who runs a process;
   - a range owned by root, or by a name that doesn't resolve (podman's
     "containers" entry for rootful --userns=auto), isn't folded: no
     unprivileged user can be granted its uids, only root can use them;
   - a uid in ranges of two different owners (root and unresolved names count
     as owners here) goes to one shared AMBIGUOUS principal: an unclear mapping
     never yields more allowance, and never charges one owner for another's;
   - the file is trusted only if it's a regular file owned by root and not
     group/other-writable; an untrusted or unreadable file keeps the last good
     mapping, and with none an untrusted file's ranges are all AMBIGUOUS while
     an unreadable one gives no ranges (each subuid its own principal until a
     read succeeds; a documented gap); only an absent file drops it (see
     sdbus__subuid_load).
   Owner names are resolved at connect, for the matching ranges only, never
   cached: a slow NSS doesn't stall a reload, and a user re-created with a new
   uid is charged to the new one. Only /etc/subuid is read: subid ranges served
   by NSS (sss) are not folded. */
/* also a legal uid: a process running as 4294967294 shares the ambiguous
   bucket. Accepted: nothing runs as it, and it can only mean less allowance. */
#define SDBUS_PRINCIPAL_AMBIGUOUS ((uid_t)-2)

typedef struct { char *owner; uint64_t lo, hi; } sdbus__subrange;   /* [lo, hi) */
static const char *sdbus__subuid_path = "/etc/subuid";
static uid_t sdbus__subuid_trusted_owner = 0;   /* tests point both at a temp file */
static struct {
    sdbus__subrange *r; int n;
    int good;                                   /* r came from a trusted read */
    int have; dev_t dev; ino_t ino; off_t size; struct timespec mtim, ctim;
} sdbus__sub;

/* owner field: a numeric uid or a user name, as shadow accepts; 0 if unresolved */
static inline int sdbus__subuid_owner(const char *name, uid_t *out) {
    char *end;
    if (*name >= '0' && *name <= '9') {
        unsigned long long v = strtoull(name, &end, 10);
        if (!*end && v < (uid_t)-1) { *out = (uid_t)v; return 1; }
    }
    struct passwd *pw = getpwnam(name);
    if (pw) *out = pw->pw_uid;
    return pw != NULL;
}

static inline void sdbus__subuid_free(sdbus__subrange *r, int n) {
    for (int i = 0; i < n; i++) free(r[i].owner);
    free(r);
}

/* parse open file f into *out. Lines that don't parse are skipped, as
   newuidmap skips them: such a range was never grantable, so it can't hide
   extra uids. 0 on a read or allocation failure. */
static inline int sdbus__subuid_parse(FILE *f, sdbus__subrange **out, int *nout) {
    sdbus__subrange *t = NULL; int n = 0, cap = 0, ok = 1;
    char *line = NULL; size_t lcap = 0;
    while (ok && getline(&line, &lcap, f) > 0) {
        char *a = strchr(line, ':'), *b = a ? strchr(a + 1, ':') : NULL, *end;
        if (!a || !b || a == line) continue;
        *a = *b = 0;
        if (b[1] < '0' || b[1] > '9' || a[1] < '0' || a[1] > '9') continue;
        unsigned long long lo = strtoull(a + 1, &end, 10);
        if (*end) continue;
        unsigned long long cnt = strtoull(b + 1, &end, 10);
        if ((*end && *end != '\n') || cnt == 0 || lo > UINT32_MAX || cnt > (1ULL << 32) - lo) continue;
        if (n == cap) {
            int nc = cap ? cap * 2 : 16;
            sdbus__subrange *g = realloc(t, nc * sizeof *g);
            if (!g) { ok = 0; break; }
            t = g; cap = nc;
        }
        if (!(t[n].owner = strdup(line))) { ok = 0; break; }
        t[n].lo = lo; t[n].hi = lo + cnt; n++;
    }
    if (ferror(f)) ok = 0;
    free(line);
    if (!ok) { sdbus__subuid_free(t, n); return 0; }
    *out = t; *nout = n;
    return 1;
}

/* re-read the table only when the file changed (stat is per connect, the parse
   isn't). Fails closed: only a file that is genuinely absent (ENOENT) drops
   the mapping. A stat, open or read that fails keeps the last good mapping
   silently and isn't stamped, so the next connect tries again (logging it
   would be per connect, under exactly the pressure that caused it). An
   untrusted file (not a root-owned regular file closed to group/other writes)
   is logged once per change and keeps the last good mapping; with none (first
   load, or after a re-exec, which doesn't carry the table) its ranges are used
   but every uid in them is AMBIGUOUS, which can only mean less allowance.
   Never opened unless it's a regular file, and opened non-blocking, so a FIFO
   swapped in can't hang the broker. A trusted file truncated and rewritten in
   place is read as it stands; shadow's tools replace it by rename. */
static inline void sdbus__subuid_load(void) {
    struct stat st;
    if (stat(sdbus__subuid_path, &st) != 0) {
        if (errno == ENOENT) {
            sdbus__subuid_free(sdbus__sub.r, sdbus__sub.n);
            sdbus__sub.r = NULL; sdbus__sub.n = 0; sdbus__sub.have = 0; sdbus__sub.good = 0;
        }
        return;
    }
    if (sdbus__sub.have && st.st_dev == sdbus__sub.dev && st.st_ino == sdbus__sub.ino &&
        st.st_size == sdbus__sub.size &&
        st.st_mtim.tv_sec == sdbus__sub.mtim.tv_sec && st.st_mtim.tv_nsec == sdbus__sub.mtim.tv_nsec &&
        st.st_ctim.tv_sec == sdbus__sub.ctim.tv_sec && st.st_ctim.tv_nsec == sdbus__sub.ctim.tv_nsec)
        return;
    struct stat fs;
    FILE *f = NULL;
    int trusted = 0;
    if (S_ISREG(st.st_mode)) {
        int fd = open(sdbus__subuid_path, O_RDONLY | O_CLOEXEC | O_NONBLOCK | O_NOCTTY);
        if (fd < 0) return;
        if (fstat(fd, &fs) != 0 || !(f = fdopen(fd, "r"))) { close(fd); return; }
        trusted = S_ISREG(fs.st_mode) && fs.st_uid == sdbus__subuid_trusted_owner && !(fs.st_mode & 022);
    }
    sdbus__subrange *t = NULL; int n = 0;
    /* an untrusted file is read only when there's no good mapping to keep */
    int use = f && (trusted || !sdbus__sub.good) && S_ISREG(fs.st_mode);
    if (use && !sdbus__subuid_parse(f, &t, &n)) { fclose(f); return; }
    if (f) fclose(f);
    sdbus__sub.have = 1; sdbus__sub.dev = st.st_dev; sdbus__sub.ino = st.st_ino;
    sdbus__sub.size = st.st_size; sdbus__sub.mtim = st.st_mtim; sdbus__sub.ctim = st.st_ctim;
    if (!trusted)
        fprintf(stderr, "schema-dbus: %s is not a root-owned regular file closed to group/other writes; %s\n",
                sdbus__subuid_path, sdbus__sub.good ? "keeping the previous subordinate-uid mapping"
                : use ? "uids in its ranges are charged to one shared ambiguous principal"
                : "not read");
    if (!use) return;
    sdbus__subuid_free(sdbus__sub.r, sdbus__sub.n);
    sdbus__sub.r = t; sdbus__sub.n = n; sdbus__sub.good = trusted;
}

static inline uid_t sdbus_subuid_principal(uid_t uid, int is_account) {
    if (uid == 0 || uid == (uid_t)-1 || is_account) return uid;
    sdbus__subuid_load();
    const char *first = NULL; uid_t who = 0; int known = 0;
    for (int i = 0; i < sdbus__sub.n; i++) {
        const sdbus__subrange *r = &sdbus__sub.r[i];
        if (uid < r->lo || uid >= r->hi) continue;
        if (!sdbus__sub.good) return SDBUS_PRINCIPAL_AMBIGUOUS;   /* untrusted ranges */
        uid_t o = 0;
        int k = sdbus__subuid_owner(r->owner, &o);
        if (!first) { first = r->owner; who = o; known = k; continue; }
        /* same owner: the same uid, or the same unresolved name */
        if (k != known || (k ? o != who : strcmp(r->owner, first) != 0)) return SDBUS_PRINCIPAL_AMBIGUOUS;
    }
    return first && who != 0 ? who : uid;   /* unresolved leaves who 0 */
}

static inline void sdbus_conn_pin_principal(sdbus_conn *c, int is_account) {
    c->principal = sdbus_subuid_principal(c->uid, is_account);
    c->principal_set = 1;
}

/* unpinned (a conn built without creds capture): the uid itself */
static inline uid_t sdbus_conn_principal(const sdbus_conn *c) {
    return c->principal_set ? c->principal : c->uid;
}

/* Aggregate match-rule memory. The per-conn ceilings (512 rules, 1024 B each) still
   let one uid retain ~320 MB through 256 conns (rule text ~128 MB), and nothing
   bounded uids together. Per-uid means per accounting principal (above). The
   total is a shared ceiling for unprivileged uids only, not a broker-wide bound:
   root and system accounts sit outside it. Charged at sdbus_match_rule_cost per stored rule, both
   sets, duplicates included. Root is exempt from both ceilings and not counted.
   System accounts (uid < SDBUS_SYS_UID_END: polkitd, colord, avahi...) have the
   per-uid ceiling but stay out of the shared total, so login and subordinate uids
   filling the total cannot starve the daemons the bus exists for. Sized from
   Debug.Stats on a KDE desktop over 3 days: the largest per-uid peak was 1.25 MB
   (session bus; 0.34 MB on the system bus), so 16 MiB/uid is ~13x, and the total
   lets four uids sit at their ceiling at once. */
#define SDBUS_MAX_MATCH_BYTES_PER_UID ((size_t)16 << 20)
#define SDBUS_MAX_MATCH_BYTES_TOTAL   ((size_t)64 << 20)
#define SDBUS_SYS_UID_END 1000                  /* Fedora/Debian SYS_UID_MAX 999 */

typedef struct { uid_t uid; size_t bytes; } sdbus__uid_bytes;
/* one table per broker process: distinct uids, not conns, so the lookup stays
   short. total: login and subordinate uids only (see above). */
static struct { sdbus__uid_bytes *u; int n, cap; size_t total; } sdbus__mq;

/* in the shared total if either identity is unprivileged: a subordinate range
   reaching below SDBUS_SYS_UID_END must not take an unprivileged owner's uids
   outside the ceiling. Root's exemption stays on the authenticated uid. */
static inline int sdbus__mq_shared(const sdbus_conn *c) {
    return c->uid >= SDBUS_SYS_UID_END || sdbus_conn_principal(c) >= SDBUS_SYS_UID_END;
}

static inline size_t sdbus_conn_match_bytes(const sdbus_conn *c) {
    return (c->matches ? c->matches->bytes : 0) + (c->mon_matches ? c->mon_matches->bytes : 0);
}

static inline sdbus__uid_bytes *sdbus__mq_slot(uid_t uid, int create) {
    for (int i = 0; i < sdbus__mq.n; i++) if (sdbus__mq.u[i].uid == uid) return &sdbus__mq.u[i];
    if (!create) return NULL;
    if (sdbus__mq.n == sdbus__mq.cap) {
        int nc = sdbus__mq.cap ? sdbus__mq.cap * 2 : 8;
        sdbus__uid_bytes *t = realloc(sdbus__mq.u, nc * sizeof *t);
        if (!t) return NULL;
        sdbus__mq.u = t; sdbus__mq.cap = nc;
    }
    sdbus__mq.u[sdbus__mq.n] = (sdbus__uid_bytes){ uid, 0 };
    return &sdbus__mq.u[sdbus__mq.n++];
}

static inline size_t sdbus_mquota_uid_bytes(uid_t uid) {
    sdbus__uid_bytes *s = sdbus__mq_slot(uid, 0);
    return s ? s->bytes : 0;
}

/* would c retaining `add` more bytes cross a ceiling? Written so neither the sum
   nor a total already past its cap (restored after a re-exec) can wrap. Makes the
   uid's slot now, so the sync after the add can always charge it; no slot (OOM)
   refuses. */
static inline int sdbus_mquota_refuses(const sdbus_conn *c, size_t add) {
    if (c->uid == 0) return 0;
    sdbus__uid_bytes *s = sdbus__mq_slot(sdbus_conn_principal(c), 1);
    if (!s) return 1;
    size_t u = s->bytes, t = sdbus__mq.total;
    if (u > SDBUS_MAX_MATCH_BYTES_PER_UID || add > SDBUS_MAX_MATCH_BYTES_PER_UID - u) return 1;
    return sdbus__mq_shared(c) && (t > SDBUS_MAX_MATCH_BYTES_TOTAL || add > SDBUS_MAX_MATCH_BYTES_TOTAL - t);
}

/* charge or refund the difference between what c's sets retain now and what it
   was last charged. Called after every change to them, and from free_fields, so
   a disconnect gives everything back. Also drops a slot left empty (one refuses()
   made for an add that was then refused or invalid). */
static inline void sdbus_mquota_sync(sdbus_conn *c) {
    if (c->uid == 0) return;
    size_t now = sdbus_conn_match_bytes(c);
    sdbus__uid_bytes *s = sdbus__mq_slot(sdbus_conn_principal(c), now != c->match_charged);
    if (!s) return;                             /* nothing to change, or OOM on a restore */
    s->bytes = s->bytes - c->match_charged + now;
    if (sdbus__mq_shared(c)) sdbus__mq.total = sdbus__mq.total - c->match_charged + now;
    c->match_charged = now;
    if (!s->bytes) *s = sdbus__mq.u[--sdbus__mq.n];
}

/* enqueue one outbound message (its bytes are copied). fds may be NULL. Once the
   unsent backlog would exceed the cap the message is dropped and the connection is
   flagged for reap: silently dropping only this message would desync its byte
   stream, so the whole connection goes. fds handed to us are ours to close either
   way, so close them on the drop path to avoid a leak. */
static inline void sdbus_conn_enqueue(sdbus_conn *c, const unsigned char *b, int len,
                                      const int *fds, int nfds) {
    int nf = nfds > SDBUS_MAX_PENDING_FDS ? SDBUS_MAX_PENDING_FDS : nfds;
    if (c->oq_bytes + len + (long)sizeof *c->oq > SDBUS_MAX_OUTGOING_BYTES) {
        c->oq_over = 1;
        for (int i = 0; i < nf; i++) close(fds[i]);
        return;
    }
    if (c->n_oq == c->oq_cap) {
        if (c->oq_head > 0 && c->oq_head * 2 >= c->n_oq) {
            memmove(c->oq, c->oq + c->oq_head, (c->n_oq - c->oq_head) * sizeof *c->oq);
            c->n_oq -= c->oq_head;
            c->oq_head = 0;
        } else {
            c->oq_cap = c->oq_cap ? c->oq_cap * 2 : 16;
            c->oq = realloc(c->oq, c->oq_cap * sizeof *c->oq);
        }
    }
    sdbus_outchunk *ch = &c->oq[c->n_oq++];
    ch->b = malloc(len); memcpy(ch->b, b, len); ch->len = len; ch->off = 0;
    ch->nfds = nf;
    for (int i = 0; i < ch->nfds; i++) ch->fds[i] = fds[i];
    c->oq_bytes += len + (long)sizeof *ch;
}

/* does the connection have unsent outbound data? */
static inline int sdbus_conn_has_out(sdbus_conn *c) { return c->oq_head < c->n_oq; }

static inline void sdbus_conn_capture_creds(sdbus_conn *c) {
    struct ucred cred;
    socklen_t len = sizeof cred;
    c->uid = (uid_t)-1; c->gid = (gid_t)-1; c->pid = 0; c->n_gids = 0;
    c->principal = (uid_t)-1; c->principal_set = 1;
    if (getsockopt(c->fd, SOL_SOCKET, SO_PEERCRED, &cred, &len) != 0) return;
    c->uid = cred.uid; c->gid = cred.gid; c->pid = cred.pid;

    gid_t grps[SDBUS_MAX_GIDS];
    int ng = SDBUS_MAX_GIDS;
    struct passwd *pw = getpwuid(cred.uid);
    if (pw) {
        gid_t *g = grps;
        gid_t *heap = NULL;
        if (getgrouplist(pw->pw_name, cred.gid, g, &ng) < 0) {
            /* buffer too small: ng now holds the real count -> retry on the heap */
            heap = malloc((size_t)ng * sizeof *heap);
            if (heap && getgrouplist(pw->pw_name, cred.gid, heap, &ng) >= 0)
                g = heap;
            else
                ng = -1;
        }
        if (ng >= 0) {
            if (ng > SDBUS_MAX_GIDS) ng = SDBUS_MAX_GIDS;
            for (int i = 0; i < ng; i++) c->gids[i] = (int)g[i];
            c->n_gids = ng;
        }
        free(heap);
    }
    sdbus_conn_pin_principal(c, pw != NULL);
    if (c->n_gids == 0) {
        c->gids[0] = (int)cred.gid;    /* fall back to the primary gid */
        c->n_gids = 1;
    }
}

static inline void sdbus_conn_out_append(sdbus_conn *c, const void *data, int len) {
    if (c->out_len + len > c->out_cap) {
        c->out_cap = (c->out_len + len) * 2 + 64;
        c->out = realloc(c->out, c->out_cap);
    }
    memcpy(c->out + c->out_len, data, len);
    c->out_len += len;
}

static inline void sdbus_conn_in_append(sdbus_conn *c, const void *data, int len) {
    if (c->in_len + len > SDBUS_MAX_CONN_PENDING) { c->in_over = 1; return; }
    if (c->in_len + len > c->in_cap) {
        c->in_cap = (c->in_len + len) * 2 + 64;
        c->in = realloc(c->in, c->in_cap);
    }
    memcpy(c->in + c->in_len, data, len);
    c->in_len += len;
}

/* drop the first n bytes of the inbound buffer */
static inline void sdbus_conn_in_consume(sdbus_conn *c, int n) {
    if (n >= c->in_len) { c->in_len = 0; return; }
    memmove(c->in, c->in + n, c->in_len - n);
    c->in_len -= n;
}

static inline void sdbus_conn_free_fields(sdbus_conn *c) {
    free(c->in); free(c->out);
    for (int i = c->oq_head; i < c->n_oq; i++) {
        for (int j = 0; j < c->oq[i].nfds; j++) close(c->oq[i].fds[j]);
        free(c->oq[i].b);
    }
    free(c->oq); c->oq = NULL; c->n_oq = c->oq_head = c->oq_cap = 0;
    c->oq_bytes = 0; c->oq_over = 0;
    if (c->matches) sdbus_match_free(c->matches);
    if (c->mon_matches) sdbus_match_free(c->mon_matches);
    c->in = c->out = NULL; c->matches = NULL; c->mon_matches = NULL;
    sdbus_mquota_sync(c);
}

#endif
