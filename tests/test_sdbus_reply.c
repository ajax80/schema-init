#include "../sdbus_reply.h"
#include <assert.h>
#include <stdio.h>

int main(void) {
    sdbus_replies *t = sdbus_replies_new();

    /* record caller 1 -> callee 2 (serial 42); reply from 2 routes to 1 once */
    sdbus_replies_record(t, 2, 42, 1, 1000);
    assert(sdbus_replies_match(t, 2, 42, -1) == 1);
    assert(sdbus_replies_match(t, 2, 42, -1) == -1);      /* consumed */

    /* reply from the wrong connection does not match */
    sdbus_replies_record(t, 2, 43, 1, 1000);
    assert(sdbus_replies_match(t, 5, 43, -1) == -1);      /* wrong callee */
    assert(sdbus_replies_match(t, 2, 99, -1) == -1);      /* wrong serial */
    assert(sdbus_replies_match(t, 2, 43, -1) == 1);       /* correct */

    /* purge by caller removes pending entries where conn is the caller */
    sdbus_replies_record(t, 2, 50, 1, 1000);
    sdbus_replies_purge(t, 1);
    assert(sdbus_replies_match(t, 2, 50, -1) == -1);

    /* purge by callee removes pending entries where conn is the callee */
    sdbus_replies_record(t, 7, 60, 3, 1000);
    sdbus_replies_purge(t, 7);
    assert(sdbus_replies_match(t, 7, 60, -1) == -1);

    /* independent entries survive an unrelated purge */
    sdbus_replies_record(t, 8, 70, 4, 1000);
    sdbus_replies_purge(t, 999);
    assert(sdbus_replies_match(t, 8, 70, -1) == 4);

    sdbus_replies_free(t);

    /* F2: per-connection serials collide across callers. Two callers (10, 11)
       each send serial 1 to the same callee (2); the reply's resolved
       destination (want_caller) disambiguates so each reply reaches its own
       caller, not merely the first (callee, serial) entry found. */
    sdbus_replies *t2 = sdbus_replies_new();
    sdbus_replies_record(t2, 2, 1, 10, 1000);
    sdbus_replies_record(t2, 2, 1, 11, 1000);
    assert(sdbus_replies_match(t2, 2, 1, 11) == 11);      /* reply destined for 11 */
    assert(sdbus_replies_match(t2, 2, 1, 10) == 10);      /* the other -> 10, not 11 */
    assert(sdbus_replies_match(t2, 2, 1, 10) == -1);      /* both consumed */
    /* unknown destination (-1) still falls back to first live (callee, serial) */
    sdbus_replies_record(t2, 3, 5, 20, 1000);
    assert(sdbus_replies_match(t2, 3, 5, -1) == 20);
    sdbus_replies_free(t2);

    /* pending_on: when a callee vanishes, enumerate the callers awaiting its reply
       so each can be sent a NoReply. Skip the disconnecting conn itself (except). */
    sdbus_replies *t3 = sdbus_replies_new();
    sdbus_replies_record(t3, 9, 100, 1, 1000);   /* caller 1 awaits callee 9 */
    sdbus_replies_record(t3, 9, 101, 2, 1000);   /* caller 2 awaits callee 9 */
    sdbus_replies_record(t3, 9, 102, 9, 1000);   /* callee 9 called itself */
    sdbus_replies_record(t3, 5, 103, 3, 1000);   /* unrelated callee */
    int callers[8]; uint32_t serials[8];
    int np = sdbus_replies_pending_on(t3, 9, 9, callers, serials, 8);
    assert(np == 2);                        /* callers 1 and 2, not the self-call (except=9) */
    int got1 = 0, got2 = 0;
    for (int i = 0; i < np; i++) {
        if (callers[i] == 1 && serials[i] == 100) got1 = 1;
        if (callers[i] == 2 && serials[i] == 101) got2 = 1;
    }
    assert(got1 && got2);
    /* the enumerator must not mutate: entries still route normally afterward */
    assert(sdbus_replies_match(t3, 9, 100, 1) == 1);
    assert(sdbus_replies_match(t3, 5, 103, -1) == 3);
    sdbus_replies_free(t3);

    /* reply timeout: a pending call has a future deadline; before it, nothing is
       reaped; at/after it, the entry is reaped and its caller reported for NoReply. */
    sdbus_replies *t4 = sdbus_replies_new();
    long before = sdbus__now_ms();
    sdbus_replies_record(t4, 2, 200, 1, 1000);
    long dl = sdbus_replies_next_deadline(t4);
    assert(dl >= before + SDBUS_REPLY_TIMEOUT_MS);       /* deadline is in the future */
    int ec[4]; uint32_t es[4];
    assert(sdbus_replies_reap_expired(t4, before, ec, es, 4) == 0);   /* not yet due */
    assert(sdbus_replies_match(t4, 2, 200, -1) == 1);    /* still live, routes normally */
    /* re-record (match consumed it), then reap past the deadline */
    sdbus_replies_record(t4, 2, 201, 5, 1000);
    long past = sdbus__now_ms() + SDBUS_REPLY_TIMEOUT_MS + 1000;
    int ne = sdbus_replies_reap_expired(t4, past, ec, es, 4);
    assert(ne == 1 && ec[0] == 5 && es[0] == 201);
    assert(sdbus_replies_match(t4, 2, 201, -1) == -1);   /* reaped -> gone */
    assert(sdbus_replies_next_deadline(t4) == -1);       /* nothing pending */
    sdbus_replies_free(t4);

    /* caps: one conn can't hold more than SDBUS_MAX_REPLIES_PER_CONN outstanding
       calls; a uid can't exceed SDBUS_MAX_REPLIES_PER_UID across conns. Refusal
       doesn't disturb existing entries, and consuming one frees a slot. */
    sdbus_replies *t5 = sdbus_replies_new();
    for (int i = 0; i < SDBUS_MAX_REPLIES_PER_CONN; i++)
        assert(sdbus_replies_record(t5, 2, (uint32_t)i, 1, 1000) == 0);
    assert(sdbus_replies_record(t5, 2, 9999, 1, 1000) == -1);
    assert(t5->n == SDBUS_MAX_REPLIES_PER_CONN);
    assert(sdbus_replies_record(t5, 2, 9999, 7, 1000) == 0);       /* other conn, same uid: ok */
    assert(sdbus_replies_match(t5, 2, 3, 1) == 1);
    assert(sdbus_replies_record(t5, 2, 9999, 1, 1000) == 0);       /* slot freed */
    sdbus_replies_free(t5);

    sdbus_replies *t6 = sdbus_replies_new();
    int conns_needed = SDBUS_MAX_REPLIES_PER_UID / SDBUS_MAX_REPLIES_PER_CONN;
    for (int c = 0; c < conns_needed; c++)
        for (int i = 0; i < SDBUS_MAX_REPLIES_PER_CONN; i++)
            assert(sdbus_replies_record(t6, 2, (uint32_t)i, 100 + c, 1000) == 0);
    assert(sdbus_replies_record(t6, 2, 1, 999, 1000) == -1);       /* fresh conn, uid full */
    assert(sdbus_replies_record(t6, 2, 1, 999, 0) == 0);           /* other uid unaffected */
    sdbus_replies_purge(t6, 100);                                  /* one conn leaves */
    assert(t6->n == SDBUS_MAX_REPLIES_PER_UID - SDBUS_MAX_REPLIES_PER_CONN + 1);
    assert(sdbus_replies_record(t6, 2, 1, 999, 1000) == 0);
    sdbus_replies_free(t6);

    /* root has no per-uid cap (a user callee could otherwise starve every root
       daemon), but each root conn keeps its per-conn cap */
    sdbus_replies *t8 = sdbus_replies_new();
    for (int c = 0; c <= conns_needed; c++)
        for (int i = 0; i < SDBUS_MAX_REPLIES_PER_CONN; i++)
            assert(sdbus_replies_record(t8, 2, (uint32_t)i, 100 + c, 0) == 0);
    assert(t8->n > SDBUS_MAX_REPLIES_PER_UID);
    assert(sdbus_replies_record(t8, 2, 9999, 100, 0) == -1);
    sdbus_replies_free(t8);

    /* compaction: interleaved consume/reap/purge leave no dead slots and lose no
       live entry (swap-remove must not skip the element swapped into i) */
    sdbus_replies *t7 = sdbus_replies_new();
    for (int i = 0; i < 10; i++) assert(sdbus_replies_record(t7, 2, (uint32_t)i, i % 2 ? 5 : 6, 1000) == 0);
    sdbus_replies_purge(t7, 5);                                    /* odd serials */
    assert(t7->n == 5);
    for (int i = 0; i < 10; i += 2) assert(sdbus_replies_match(t7, 2, (uint32_t)i, 6) == 6);
    assert(t7->n == 0);
    for (int i = 0; i < 6; i++) assert(sdbus_replies_record(t7, 2, (uint32_t)i, 6, 1000) == 0);
    t7->ents[0].deadline = t7->ents[1].deadline = t7->ents[5].deadline = 0;
    int rc7[8]; uint32_t rs7[8];
    assert(sdbus_replies_reap_expired(t7, 1, rc7, rs7, 8) == 3);
    assert(t7->n == 3);
    for (int i = 2; i < 5; i++) assert(sdbus_replies_match(t7, 2, (uint32_t)i, 6) == 6);
    sdbus_replies_free(t7);

    printf("all sdbus_reply tests passed\n");
    return 0;
}
