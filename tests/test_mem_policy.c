#include "../service.h"
#include <assert.h>
#include <stdio.h>

#define T 3825072L                       /* DBox MemTotal, kB */
#define PCT(p) (T * (p) / 100)

static int pol(mem_latch_t *l, uint64_t now, int stall, long avail, long total, int scan, int recheck) {
    return mem_policy(l, now, stall, avail, total, scan, recheck);
}

int main(void) {
    mem_latch_t l = {0, 0};
    uint64_t t = 100000;

    /* boot-I/O stall, 80% available, kernel not reclaiming: never counts */
    assert(pol(&l, t, 1, PCT(80), T, 0, 0) == MEM_NO && !l.under);
    /* genuinely short */
    assert(pol(&l, t, 1, PCT(10), T, 0, 0) == MEM_YES && l.under && l.since_ms == t);
    l = (mem_latch_t){0, 0};
    /* page-cache thrash: plenty "available" but the kernel is scanning */
    assert(pol(&l, t, 1, PCT(40), T, 1, 0) == MEM_YES && l.under);
    l = (mem_latch_t){0, 0};
    /* first stall with no (or a stale) pgscan baseline: decide on a re-check */
    assert(pol(&l, t, 1, PCT(40), T, -1, 0) == MEM_RECHECK && !l.under);
    /* the re-check itself never defers again */
    assert(pol(&l, t + 1000, 1, PCT(40), T, 1, 1) == MEM_YES && l.under);
    l = (mem_latch_t){0, 0};
    assert(pol(&l, t + 1000, 1, PCT(40), T, 0, 1) == MEM_NO && !l.under);
    assert(pol(&l, t + 1000, 1, PCT(40), T, -1, 1) == MEM_NO && !l.under);
    /* short memory needs no re-check */
    assert(pol(&l, t, 1, PCT(10), T, -1, 0) == MEM_YES && l.under);

    /* minimum hold: for MEM_MIN_HOLD_MS any stall holds, even at 60% after our
     * own reclaim lifted MemAvailable, so the posture cannot flap */
    l = (mem_latch_t){0, 0};
    assert(pol(&l, t, 1, PCT(18), T, 0, 0) == MEM_YES);
    assert(pol(&l, t + MEM_MIN_HOLD_MS - 1, 1, PCT(60), T, 0, 0) == MEM_YES && l.under);
    /* hysteresis after the minimum: hold below 25%... */
    assert(pol(&l, t + MEM_MIN_HOLD_MS, 1, PCT(22), T, 0, 0) == MEM_YES && l.under);
    /* ...or while the kernel reclaims */
    assert(pol(&l, t + MEM_MIN_HOLD_MS + 1000, 1, PCT(40), T, 1, 0) == MEM_YES && l.under);
    /* a stall alone never holds it past the minimum */
    assert(pol(&l, t + MEM_MIN_HOLD_MS + 2000, 1, PCT(30), T, 0, 0) == MEM_NO && !l.under);
    /* out again, 22% is not enough to re-enter */
    assert(pol(&l, t + MEM_MIN_HOLD_MS + 3000, 1, PCT(22), T, 0, 0) == MEM_NO && !l.under);

    /* no stall: holds within the minimum, else never counts (latch left to
     * the thaw) */
    l = (mem_latch_t){1, t};
    assert(pol(&l, t + 1, 0, PCT(60), T, 0, 0) == MEM_YES && l.under);
    assert(pol(&l, t + MEM_MIN_HOLD_MS, 0, PCT(5), T, 1, 0) == MEM_NO && l.under);
    l = (mem_latch_t){0, 0};
    assert(pol(&l, t, 0, PCT(5), T, 1, 0) == MEM_NO && !l.under);

    /* unknown telemetry: availability is ignored, reclaim alone decides */
    l = (mem_latch_t){0, 0};
    assert(pol(&l, t, 1, -1, T, 0, 0) == MEM_NO && !l.under);
    assert(pol(&l, t, 1, -1, 0, 0, 0) == MEM_NO && !l.under);
    assert(pol(&l, t, 1, -1, T, -1, 0) == MEM_RECHECK && !l.under);
    assert(pol(&l, t, 1, -1, T, 1, 0) == MEM_YES && l.under);
    assert(pol(&l, t + MEM_MIN_HOLD_MS, 1, -1, T, 0, 0) == MEM_NO && !l.under);

    /* 32-bit: 22 GB available must not overflow into "short" */
    l = (mem_latch_t){0, 0};
    assert(pol(&l, t, 1, 22000000, 24000000, 0, 0) == MEM_NO);
    assert(mem_below(1000000 * MEM_ENTER_PCT / 100, 1000000, MEM_ENTER_PCT) == 0);
    assert(mem_below(1000000 * MEM_ENTER_PCT / 100 - 1, 1000000, MEM_ENTER_PCT) == 1);

    /* pgscan signal */
    assert(scan_signal(0, 0, 5000, 100, 0) == -1);                          /* no baseline */
    assert(scan_signal(1000, 100, 1000 + THAW_DELAY_MS + 1, 200, 0) == -1); /* stale */
    assert(scan_signal(1000, 100, 2000, 200, 0) == 1);
    assert(scan_signal(1000, 100, 2000, 100, 0) == 0);
    /* our own memory.reclaim counted as direct scanning (no pgscan_proactive):
     * a delta overlapping the write's window may be ours */
    assert(scan_signal(1000, 100, 2000, 200, 1500) == 0);
    assert(scan_signal(4000, 100, 5000, 200, 1500) == 0);                   /* inside 3 s */
    /* the window ends well before a thaw could: later deltas count again */
    assert(scan_signal(5000, 100, 6000, 200, 1500) == 1);
    assert(1500 + OWN_RECLAIM_MS < 1500 + THAW_DELAY_MS);
    /* a write after this delta does not taint it */
    assert(scan_signal(1000, 100, 2000, 200, 2500) == 1);

    /* CPU-entered survival does not make a benign memory stall count: the
     * memory latch is separate from system_under_pressure */
    int under = 0; uint64_t last = 0;
    l = (mem_latch_t){0, 0};
    assert(pressure_step(&under, 1000, &last, 1) == PRESSURE_ENTER);        /* cpu */
    int mem = pol(&l, 1000, 1, PCT(80), T, 0, 0) == MEM_YES;
    assert(!mem && !l.under);
    assert(pressure_step(&under, 1000 + THAW_DELAY_MS, &last, mem) == PRESSURE_EXIT);

    /* sustained memory pressure resolves: thaw THAW_DELAY_MS after the last
     * counting stall, though stalls keep firing; at most one entry per episode */
    under = 0; last = 0; l = (mem_latch_t){0, 0};
    int entries = 0, act;
    uint64_t now = 10000, last_count = 0;
    for (; now < 10000 + MEM_MIN_HOLD_MS + 20000; now += 1000) {
        long avail = now < 10000 + 40000 ? PCT(15) : PCT(40);   /* pressure ends at +40 s */
        int c = pol(&l, now, 1, avail, T, 0, 0) == MEM_YES;
        if (c) last_count = now;
        act = pressure_step(&under, now, &last, c);
        if (act == PRESSURE_ENTER) entries++;
        if (act == PRESSURE_EXIT) break;
    }
    assert(entries == 1 && act == PRESSURE_EXIT && now - last_count == THAW_DELAY_MS && !l.under);

    printf("all mem_policy tests passed\n");
    return 0;
}
