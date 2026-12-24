#include "run_tmpfiles.h"
#undef NDEBUG
#include <assert.h>
#include <stdlib.h>
#include <sys/stat.h>

static char dir[] = "/tmp/schema-rt-XXXXXX";
static char bin[64], out[64];

static void fake(const char *body) {
    FILE *f = fopen(bin, "w");
    assert(f);
    fprintf(f, "#!/bin/sh\n%s\n", body);
    fclose(f);
    assert(chmod(bin, 0755) == 0);
}

static int run(const char *body, long limit) {
    struct run_tmpfiles rt;
    fake(body);
    run_tmpfiles_start(&rt, bin);
    assert(rt.pid > 0);
    int r = run_tmpfiles_wait(&rt, limit);
    assert(rt.pid == -1);
    return r;
}

int main(void) {
    struct run_tmpfiles rt;
    char body[256], got[512] = "";
    assert(mkdtemp(dir));
    snprintf(bin, sizeof bin, "%s/tmpfiles", dir);
    snprintf(out, sizeof out, "%s/out", dir);

    run_tmpfiles_start(&rt, bin);
    assert(rt.pid == -1);
    assert(run_tmpfiles_wait(&rt, 1000) == 0);

    snprintf(body, sizeof body, "sleep 0.1; echo \"$* log=$SYSTEMD_LOG_LEVEL\" > %s", out);
    assert(run(body, 5000) == 0);
    FILE *f = fopen(out, "r");
    assert(f && fgets(got, sizeof got, f));
    fclose(f);
    assert(!strcmp(got, "--create --boot --prefix=/run --exclude-prefix=/run/nologin --exclude-prefix=/run/systemd/seats log=err\n"));

    assert(run("exit 65", 5000) == 0);
    assert(run("exit 73", 5000) == 0);
    assert(run("exit 1", 5000) == -1);
    assert(run("kill -9 $$", 5000) == -1);

    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    assert(run("exec sleep 30", 200) == -1);
    long ms = rt_ms_since(&t);
    assert(ms >= 200 && ms < 5000);
    int st;
    assert(waitpid(-1, &st, 0) > 0 && WIFSIGNALED(st) && WTERMSIG(st) == SIGKILL);

    unlink(bin); unlink(out); rmdir(dir);
    printf("run_tmpfiles: ok\n");
    return 0;
}
