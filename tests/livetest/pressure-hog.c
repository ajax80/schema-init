/* Memory-pressure driver for pressure-vm.sh: a quiet phase, a sustained
 * over-commit into zram (touching pages so they churn), then release. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <time.h>

static void meminfo(const char *tag) {
    char l[128]; long avail = -1, total = -1, swfree = -1;
    FILE *f = fopen("/proc/meminfo", "r");
    while (f && fgets(l, sizeof l, f)) {
        sscanf(l, "MemTotal: %ld", &total);
        sscanf(l, "MemAvailable: %ld", &avail);
        sscanf(l, "SwapFree: %ld", &swfree);
    }
    if (f) fclose(f);
    struct timespec t; clock_gettime(CLOCK_BOOTTIME, &t);
    printf("HOG t=%ld %s avail_pct=%ld swapfree_mb=%ld\n", (long)t.tv_sec, tag,
           total > 0 ? avail * 100 / total : -1, swfree / 1024);
    fflush(stdout);
}

int main(int argc, char **argv) {
    int target_mb = argc > 1 ? atoi(argv[1]) : 600, hold_s = argc > 2 ? atoi(argv[2]) : 25;
    enum { CH = 32 };
    int n = target_mb / CH, i, k;
    char **p = calloc(n, sizeof *p);
    meminfo("quiet");
    sleep(15);
    meminfo("allocating");
    for (i = 0; i < n; i++) {
        p[i] = malloc((size_t)CH << 20);
        for (size_t o = 0; o < (size_t)CH << 20; o += 4096) p[i][o] = (char)(o * 2654435761u >> 13);
        meminfo("alloc");
        sleep(1);   /* gradual, so psi windows see a sustained climb */
    }
    for (k = 0; k < hold_s; k++) {          /* churn: re-touch everything once a second */
        for (i = 0; i < n; i++)
            for (size_t o = 0; o < (size_t)CH << 20; o += 4096) p[i][o]++;
        meminfo("hold");
        sleep(1);
    }
    for (i = 0; i < n; i++) free(p[i]);
    meminfo("released");
    return 0;
}
