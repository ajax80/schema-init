#ifndef SDBUS_REPLY_H
#define SDBUS_REPLY_H

/* Pending-reply table: records that a caller sent a method_call (serial) to a
   callee awaiting a reply. A method_return/error from that callee carrying the
   reply_serial routes back to the caller (and consumes the entry). This both
   routes replies and is the fact the requested-reply policy exemption relies on.
   Unmatched replies are dropped by the caller (spec: prevents reply spoofing). */

#include <stdint.h>
#include <stdlib.h>
#include <time.h>

/* A method_call whose callee never replies (a hung or buggy service) would leave
   its entry live forever, growing the table. Each entry carries a monotonic
   deadline; the broker reaps expired ones and sends the caller a NoReply. The
   window is generous — longer than libdbus's 25s client default so a legitimately
   slow call is not preempted, short enough to bound an abandoned-call leak. */
#define SDBUS_REPLY_TIMEOUT_MS 120000L

/* Outstanding calls a caller may hold. The table is compact (every stored entry
   is live), so record/match cost O(live) and live is bounded by these: one conn
   can't grow it past 512, one uid (256 conns) past 8192. dbus-daemon defaults
   max_replies_per_connection to 128 (system) / 50000 (session); 512 sits between
   so a busy session client isn't refused while a flood stays bounded. Root is
   exempt from the per-uid cap (as from the per-uid connection cap): the callee
   decides when a call ends, so a user service that never answers could otherwise
   run every root daemon's shared budget out. */
#define SDBUS_MAX_REPLIES_PER_CONN 512
#define SDBUS_MAX_REPLIES_PER_UID  8192

typedef struct { int callee, caller; uint32_t serial; long deadline; long uid; } sdbus_reply_ent;
struct sdbus_replies { sdbus_reply_ent *ents; int n; };
typedef struct sdbus_replies sdbus_replies;

static inline long sdbus__now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (long)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

static inline sdbus_replies *sdbus_replies_new(void) { return calloc(1, sizeof(sdbus_replies)); }

/* Returns 0 recorded, -1 over a cap (the call must be refused, not forwarded). */
static inline int sdbus_replies_record(sdbus_replies *t, int callee, uint32_t serial,
                                       int caller, long caller_uid) {
    int per_conn = 0, per_uid = 0;
    for (int i = 0; i < t->n; i++) {
        if (t->ents[i].caller == caller) per_conn++;
        if (t->ents[i].uid == caller_uid) per_uid++;
    }
    if (per_conn >= SDBUS_MAX_REPLIES_PER_CONN) return -1;
    if (caller_uid != 0 && per_uid >= SDBUS_MAX_REPLIES_PER_UID) return -1;
    sdbus_reply_ent *ne = realloc(t->ents, (t->n + 1) * sizeof *t->ents);
    if (!ne) return -1;
    t->ents = ne;
    t->ents[t->n] = (sdbus_reply_ent){ callee, caller, serial,
                                       sdbus__now_ms() + SDBUS_REPLY_TIMEOUT_MS, caller_uid };
    t->n++;
    return 0;
}

/* swap-remove keeps the table compact; callers iterating must not advance i */
static inline void sdbus__reply_drop(sdbus_replies *t, int i) { t->ents[i] = t->ents[--t->n]; }

/* Returns the caller conn to deliver the reply to, consuming the entry; -1 if no
   matching pending call (the reply should be dropped). Serials are per-connection,
   so two callers can hold the same (callee, serial); `want_caller` (the reply's
   resolved destination, or -1 if unknown) disambiguates them so a reply is never
   cross-delivered to the wrong caller. -1 takes any live (callee, serial) match;
   which one is unspecified (swap-remove reorders the table). */
static inline int sdbus_replies_match(sdbus_replies *t, int from, uint32_t reply_serial,
                                      int want_caller) {
    for (int i = 0; i < t->n; i++)
        if (t->ents[i].callee == from && t->ents[i].serial == reply_serial
            && (want_caller < 0 || t->ents[i].caller == want_caller)) {
            int caller = t->ents[i].caller;
            sdbus__reply_drop(t, i);
            return caller;
        }
    return -1;
}

/* Collect the callers still awaiting a reply from `callee` into callers[]/serials[]
   (up to max), skipping any whose caller is `except` (the disconnecting conn
   itself). Non-mutating: the caller purges afterward. Returns the count. Used to
   synthesize a NoReply error to each stranded caller when a callee vanishes. */
static inline int sdbus_replies_pending_on(sdbus_replies *t, int callee, int except,
                                           int *callers, uint32_t *serials, int max) {
    int n = 0;
    for (int i = 0; i < t->n && n < max; i++)
        if (t->ents[i].callee == callee && t->ents[i].caller != except) {
            callers[n] = t->ents[i].caller;
            serials[n] = t->ents[i].serial;
            n++;
        }
    return n;
}

/* Earliest deadline (monotonic ms), or -1 if none pending. Lets the
   event loop wake exactly when the next reply expires instead of polling. */
static inline long sdbus_replies_next_deadline(sdbus_replies *t) {
    long best = -1;
    for (int i = 0; i < t->n; i++)
        if ((best < 0 || t->ents[i].deadline < best))
            best = t->ents[i].deadline;
    return best;
}

/* Reap entries whose deadline has passed: mark them dead and report their callers
   (into callers[]/serials[], up to max) so the broker can send each a NoReply.
   Returns the count reaped. */
static inline int sdbus_replies_reap_expired(sdbus_replies *t, long now_ms,
                                             int *callers, uint32_t *serials, int max) {
    int n = 0;
    for (int i = 0; i < t->n; )
        if (t->ents[i].deadline <= now_ms) {
            if (n < max) { callers[n] = t->ents[i].caller; serials[n] = t->ents[i].serial; n++; }
            sdbus__reply_drop(t, i);
        } else i++;
    return n;
}

/* Purge every entry where conn is caller or callee (on disconnect). */
static inline void sdbus_replies_purge(sdbus_replies *t, int conn) {
    for (int i = 0; i < t->n; )
        if (t->ents[i].caller == conn || t->ents[i].callee == conn) sdbus__reply_drop(t, i);
        else i++;
}

static inline void sdbus_replies_free(sdbus_replies *t) {
    if (!t) return;
    free(t->ents); free(t);
}

#endif
