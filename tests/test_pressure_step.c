#include "../service.h"
#include <assert.h>
#include <stdio.h>

static uint64_t run_until_exit(uint64_t spacing) {
    int under = 0;
    uint64_t last = 0, t = 1000;
    assert(pressure_step(&under, t, &last, 1) == PRESSURE_ENTER);
    uint64_t stall_end = t;
    for (;;) {
        t += spacing;
        if (pressure_step(&under, t, &last, 0) == PRESSURE_EXIT)
            return t - stall_end;
        assert(t - stall_end < 60000);
    }
}

int main(void) {
    int under = 0;
    uint64_t last = 0;

    assert(pressure_step(&under, 1000, &last, 0) == PRESSURE_NONE && !under);

    assert(pressure_step(&under, 1000, &last, 1) == PRESSURE_ENTER && under);
    assert(last == 1000);
    assert(pressure_step(&under, 1250, &last, 1) == PRESSURE_NONE && under);
    assert(last == 1250);

    assert(pressure_step(&under, 1250 + THAW_DELAY_MS - 1, &last, 0) == PRESSURE_NONE && under);
    assert(pressure_step(&under, 1250 + THAW_DELAY_MS - 1, &last, 1) == PRESSURE_NONE && under);
    uint64_t rearmed = 1250 + THAW_DELAY_MS - 1;
    assert(pressure_step(&under, rearmed + THAW_DELAY_MS - 1, &last, 0) == PRESSURE_NONE && under);
    assert(pressure_step(&under, rearmed + THAW_DELAY_MS, &last, 0) == PRESSURE_EXIT && !under);
    assert(pressure_step(&under, rearmed + THAW_DELAY_MS + 250, &last, 0) == PRESSURE_NONE && !under);

    assert(run_until_exit(250) == THAW_DELAY_MS);
    assert(run_until_exit(5000) == THAW_DELAY_MS);

    /* DBox 12-09 B8: psi tripped at boot with 3.1 of 3.8 GB available */
    assert(!mem_short(3139012, 3825072));
    assert(!mem_short(1961656, 3825072));
    assert(mem_short(700000, 3825072));
    assert(!mem_short(1000000 * MEM_SHORT_PCT / 100, 1000000));
    assert(mem_short(1000000 * MEM_SHORT_PCT / 100 - 1, 1000000));
    /* unreadable meminfo keeps the old behaviour: psi alone decides */
    assert(mem_short(0, 0));
    assert(mem_short(-1, 3825072));
    /* 22 GB available would overflow a 32-bit long times 100 */
    assert(!mem_short(22000000, 24000000));

    printf("all pressure_step tests passed\n");
    return 0;
}
