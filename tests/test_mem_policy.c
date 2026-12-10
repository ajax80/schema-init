#include "../service.h"
#include <assert.h>
#include <stdio.h>

#define T 3825072L                       /* DBox MemTotal, kB */
#define PCT(p) (T * (p) / 100)

int main(void) {
    int u = 0;

    /* boot-I/O stall, 80% available, kernel not reclaiming: never counts */
    assert(mem_policy(&u, 1, PCT(80), T, 0, 0) == MEM_NO && !u);
    /* genuinely short */
    assert(mem_policy(&u, 1, PCT(10), T, 0, 0) == MEM_YES && u);
    u = 0;
    /* page-cache thrash: plenty "available" but the kernel is scanning */
    assert(mem_policy(&u, 1, PCT(40), T, 1, 0) == MEM_YES && u);
    u = 0;
    /* first stall with no (or a stale) pgscan baseline: decide on a re-check */
    assert(mem_policy(&u, 1, PCT(40), T, -1, 0) == MEM_RECHECK && !u);
    /* the re-check itself never defers again */
    assert(mem_policy(&u, 1, PCT(40), T, 1, 1) == MEM_YES && u);
    u = 0;
    assert(mem_policy(&u, 1, PCT(40), T, 0, 1) == MEM_NO && !u);
    assert(mem_policy(&u, 1, PCT(40), T, -1, 1) == MEM_NO && !u);
    /* short memory needs no re-check */
    assert(mem_policy(&u, 1, PCT(10), T, -1, 0) == MEM_YES && u);

    /* hysteresis: once in, stalls hold it below 25%... */
    assert(mem_policy(&u, 1, PCT(22), T, 0, 0) == MEM_YES && u);
    /* ...but not above it: a stall alone never holds the latch */
    assert(mem_policy(&u, 1, PCT(30), T, 0, 0) == MEM_NO && !u);
    /* out again, 22% is not enough to re-enter */
    assert(mem_policy(&u, 1, PCT(22), T, 0, 0) == MEM_NO && !u);

    /* no stall: never counts, latch left to the thaw */
    u = 1;
    assert(mem_policy(&u, 0, PCT(5), T, 1, 0) == MEM_NO && u);

    /* unknown telemetry: availability is ignored, reclaim alone decides */
    u = 0;
    assert(mem_policy(&u, 1, -1, T, 0, 0) == MEM_NO && !u);
    assert(mem_policy(&u, 1, -1, 0, 0, 0) == MEM_NO && !u);
    assert(mem_policy(&u, 1, -1, T, -1, 0) == MEM_RECHECK && !u);
    assert(mem_policy(&u, 1, -1, T, 1, 0) == MEM_YES && u);
    assert(mem_policy(&u, 1, -1, T, 0, 0) == MEM_NO && !u);

    /* 32-bit: 22 GB available must not overflow into "short" */
    u = 0;
    assert(mem_policy(&u, 1, 22000000, 24000000, 0, 0) == MEM_NO);
    assert(mem_below(1000000 * MEM_ENTER_PCT / 100, 1000000, MEM_ENTER_PCT) == 0);
    assert(mem_below(1000000 * MEM_ENTER_PCT / 100 - 1, 1000000, MEM_ENTER_PCT) == 1);

    /* pgscan signal */
    assert(scan_signal(0, 0, 5000, 100, 0) == -1);                       /* no baseline */
    assert(scan_signal(1000, 100, 1000 + THAW_DELAY_MS + 1, 200, 0) == -1); /* stale */
    assert(scan_signal(1000, 100, 2000, 200, 0) == 1);
    assert(scan_signal(1000, 100, 2000, 100, 0) == 0);
    /* our own memory.reclaim counted as direct scanning (kernels without
     * pgscan_proactive): untrusted, so it cannot hold survival by itself */
    assert(scan_signal(1000, 100, 2000, 200, 1) == 0);

    /* CPU-entered survival does not make a benign memory stall count: the
     * memory latch is separate from system_under_pressure */
    int under = 0; uint64_t last = 0;
    u = 0;
    assert(pressure_step(&under, 1000, &last, 1) == PRESSURE_ENTER);   /* cpu */
    int mem = mem_policy(&u, 1, PCT(80), T, 0, 0) == MEM_YES;
    assert(!mem && !u);
    assert(pressure_step(&under, 1000 + THAW_DELAY_MS, &last, mem) == PRESSURE_EXIT);

    /* sustained memory pressure resolves: thaw THAW_DELAY_MS after the last
     * counting stall, even though stalls keep firing */
    under = 0; last = 0; u = 0;
    uint64_t t = 10000;
    assert(pressure_step(&under, t, &last, mem_policy(&u, 1, PCT(10), T, 0, 0) == MEM_YES) == PRESSURE_ENTER);
    for (int i = 1; i <= 5; i++)
        assert(pressure_step(&under, t + i * 1000, &last, mem_policy(&u, 1, PCT(15), T, 0, 0) == MEM_YES) == PRESSURE_NONE);
    uint64_t recovered = t + 6000;
    int act = PRESSURE_NONE;
    for (uint64_t now = recovered; act != PRESSURE_EXIT; now += 1000) {
        act = pressure_step(&under, now, &last, mem_policy(&u, 1, PCT(40), T, 0, 0) == MEM_YES);
        assert(now - (t + 5000) <= THAW_DELAY_MS);
    }
    assert(!under && !u);

    printf("all mem_policy tests passed\n");
    return 0;
}
