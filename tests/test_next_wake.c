#include "service.h"
#include <assert.h>
#include <limits.h>
#include <stdio.h>
#include <string.h>

int main(void) {
    struct timespec ts = { 10, 1 };
    assert(ts_ms_ceil(&ts) == 10001);
    ts.tv_nsec = 0;
    assert(ts_ms_ceil(&ts) == 10000);
    ts.tv_nsec = 999999999;
    assert(ts_ms_ceil(&ts) == 11000);

    assert(wake_min(WAKE_NONE, 5000, 1000, WAKE_NONE) == 4000);
    assert(wake_min(3000, 5000, 1000, WAKE_NONE) == 3000);
    assert(wake_min(WAKE_NONE, 1000, 1000, WAKE_NONE) == 0);
    assert(wake_min(WAKE_NONE, 500, 1000, WAKE_NONE) == 0);
    assert(wake_min(WAKE_NONE, INT64_MIN / 2, 1000, WAKE_NONE) == 0);
    assert(wake_min(WAKE_NONE, 1000 + 3600000, 1000, WAKE_CAL_CAP_MS) == WAKE_CAL_CAP_MS);
    assert(wake_min(WAKE_NONE, 1000 + 30000, 1000, WAKE_CAL_CAP_MS) == 30000);

    assert(wake_timeout(WAKE_NONE, 0, 250) == -1);
    assert(wake_timeout(WAKE_NONE, 1, 250) == 250);
    assert(wake_timeout(4000, 1, 250) == 250);
    assert(wake_timeout(100, 1, 250) == 100);
    assert(wake_timeout(4000, 0, 250) == 4000);
    assert(wake_timeout(0, 0, 250) == 0);
    assert(wake_timeout((int64_t)INT_MAX + 5, 0, 250) == INT_MAX);

    struct timespec pet = { 100, 0 }, ab = { 0, 0 };
    assert(svc_wd_due(&pet, &ab, 30) == 130000);
    pet.tv_nsec = 1;
    assert(svc_wd_due(&pet, &ab, 30) == 130001);
    ab.tv_sec = 140;
    assert(svc_wd_due(&pet, &ab, 30) == 140000 + 90000);

    assert(wd_pet_ms(60) == 20000);
    assert(wd_pet_ms(30) == 10000);
    assert(wd_pet_ms(2) == 666);
    assert(wd_pet_ms(1) == 333);
    assert(wd_pet_ms(0) == 5000);
    assert(wd_pet_ms(-1) == 5000);

    service_t r;
    memset(&r, 0, sizeof r);
    struct timespec now = { 100, 500 };
    /* restart_sec unset: 250 ms doubling per retry, capped at 4 s */
    static const long step_ms[] = { 250, 250, 500, 1000, 2000, 4000, 4000 };
    for (int n = 0; n < 7; n++) {
        r.restart_count = n;
        svc_hold_retry(&r, &now);
        long ms = (r.restart_at.tv_sec - now.tv_sec) * 1000 + (r.restart_at.tv_nsec - now.tv_nsec) / 1000000;
        assert(ms == step_ms[n]);
        assert(svc_retry_held(&r, &now));
    }
    r.restart_count = 0;
    r.restart_sec_set = 1;
    svc_hold_retry(&r, &now);
    assert(!svc_retry_held(&r, &now));
    r.restart_sec = 5;
    svc_hold_retry(&r, &now);
    assert(r.restart_at.tv_sec == 105 && r.restart_at.tv_nsec == 500);
    assert(svc_retry_held(&r, &now));
    struct timespec later = { 105, 499 };
    assert(svc_retry_held(&r, &later));
    later.tv_nsec = 500;
    assert(!svc_retry_held(&r, &later));
    r.restart_sec = 0;
    svc_hold_retry(&r, &now);
    assert(!svc_retry_held(&r, &now));

    r.restart_sec = 3600;
    svc_hold_retry(&r, &now);
    r.restart_sec = 5;
    svc_clamp_hold(&r, &now);
    assert(r.restart_at.tv_sec == 105);
    svc_clamp_hold(&r, &later);
    assert(r.restart_at.tv_sec == 105);
    r.restart_sec = 3600;
    svc_hold_retry(&r, &now);
    r.restart_sec = 0;
    svc_clamp_hold(&r, &now);
    assert(!svc_retry_held(&r, &now) && r.restart_at.tv_sec == 0);

    printf("all next_wake tests passed\n");
    return 0;
}
