#include "../sdbus_conn.h"
#include <assert.h>
#include <fcntl.h>
#include <stdio.h>
#include <sys/stat.h>
#include <sys/resource.h>

static int fd_open(int fd) { return fcntl(fd, F_GETFD) != -1; }

static char g_subpath[] = "/tmp/sdbus-subuid-XXXXXX";

/* rewrite the test subuid file; a fresh inode each time, so the cache sees it */
static void write_subuid(const char *text, mode_t mode) {
    char tmp[64];
    snprintf(tmp, sizeof tmp, "%s.new", g_subpath);
    FILE *f = fopen(tmp, "w");
    assert(f && fputs(text, f) >= 0 && fchmod(fileno(f), mode) == 0 && fclose(f) == 0);
    assert(rename(tmp, g_subpath) == 0);
}

/* uids well above any real account on a test box, so is_account stays 0 */
static void test_subuid_principal(void) {
    int fd = mkstemp(g_subpath);
    assert(fd >= 0); close(fd);
    sdbus__subuid_path = g_subpath;
    sdbus__subuid_trusted_owner = getuid();
    const uid_t A = 1000, B = 1001, AMB = SDBUS_PRINCIPAL_AMBIGUOUS;

    struct passwd *me = getpwuid(getuid());
    assert(me && getuid() != 0);
    char text[2048];
    snprintf(text, sizeof text,
                 "1000:100000:65536\n"
                 "1000:300000:10\n"                  /* second range, same owner */
                 "1001:200000:65536\n"
                 "1001:300005:10\n"                  /* overlaps 1000's second range */
                 "no-such-user-sdbus:400000:10\n"    /* owner doesn't resolve: not folded */
                 "0:500000:10\n"                     /* root's range: not folded */
                 "root:510000:10\n1000:510005:10\n"           /* root overlaps 1000 */
                 "no-such-user-sdbus:520000:10\n1000:520005:10\n"  /* unresolved overlaps 1000 */
                 "ghost-sdbus:530000:10\nghost-sdbus:530005:10\n" /* one unresolved name twice */
                 "%s:540000:10\n%u:540005:10\n"      /* a name and its own number */
                 "ghost-a-sdbus:550000:10\nghost-b-sdbus:550005:10\n"  /* two unresolved names */
                 "root:560000:10\nghost-sdbus:560005:10\n"       /* root, then unresolved */
                 "ghost-sdbus:570000:10\nroot:570005:10\n"       /* unresolved, then root */
                 "garbage\n1000:600000:x\n1000:700000:0\n"
                 "1000:4294967290:10\n"              /* past the uid space */
                 "1000:800000:5", me->pw_name, (unsigned)getuid());   /* no trailing newline */
    write_subuid(text, 0644);
    assert(sdbus_subuid_principal(99999, 0) == 99999);    /* unmapped */
    assert(sdbus_subuid_principal(100000, 0) == A);       /* first of range */
    assert(sdbus_subuid_principal(165535, 0) == A);       /* last of range */
    assert(sdbus_subuid_principal(165536, 0) == 165536);  /* one past: unmapped */
    assert(sdbus_subuid_principal(200123, 0) == B);
    assert(sdbus_subuid_principal(300002, 0) == A);       /* 1000 only */
    assert(sdbus_subuid_principal(300005, 0) == AMB);     /* both owners */
    assert(sdbus_subuid_principal(300012, 0) == B);       /* 1001 only */
    assert(sdbus_subuid_principal(400001, 0) == 400001);
    assert(sdbus_subuid_principal(500001, 0) == 500001);
    assert(sdbus_subuid_principal(510002, 0) == 510002);  /* root only */
    assert(sdbus_subuid_principal(510006, 0) == AMB);     /* root and 1000: never 1000's */
    assert(sdbus_subuid_principal(510012, 0) == A);
    assert(sdbus_subuid_principal(520006, 0) == AMB);
    assert(sdbus_subuid_principal(530006, 0) == 530006);
    assert(sdbus_subuid_principal(540006, 0) == getuid());
    assert(sdbus_subuid_principal(550006, 0) == AMB);
    assert(sdbus_subuid_principal(560006, 0) == AMB && sdbus_subuid_principal(570006, 0) == AMB);
    assert(sdbus_subuid_principal(600000, 0) == 600000);
    assert(sdbus_subuid_principal(700000, 0) == 700000);
    assert(sdbus_subuid_principal(4294967291u, 0) == 4294967291u);
    assert(sdbus_subuid_principal(800004, 0) == A);
    /* a first read that fails (out of fds) isn't stamped: the same unchanged
       file folds once the read can succeed */
    assert(unlink(g_subpath) == 0);
    assert(sdbus_subuid_principal(100000, 0) == 100000);
    write_subuid("1000:100000:65536\n", 0644);
    struct rlimit rl; assert(getrlimit(RLIMIT_NOFILE, &rl) == 0);
    struct rlimit tight = { 3, rl.rlim_max };
    assert(setrlimit(RLIMIT_NOFILE, &tight) == 0);
    assert(sdbus_subuid_principal(100000, 0) == 100000);
    assert(setrlimit(RLIMIT_NOFILE, &rl) == 0);
    assert(sdbus_subuid_principal(100000, 0) == A);
    /* a changed file that can't be read keeps the last good mapping (fail
       closed), and is picked up once it can */
    write_subuid("1001:100000:65536\n", 0644);
    assert(setrlimit(RLIMIT_NOFILE, &tight) == 0);
    assert(sdbus_subuid_principal(100000, 0) == A);
    assert(setrlimit(RLIMIT_NOFILE, &rl) == 0);
    assert(sdbus_subuid_principal(100000, 0) == B);
    write_subuid("1000:100000:65536\n", 0644);
    assert(sdbus_subuid_principal(100000, 0) == A);
    /* a real account is its own principal even inside a range; root and the
       no-creds uid never move */
    assert(sdbus_subuid_principal(100005, 1) == 100005);
    assert(sdbus_subuid_principal(0, 0) == 0 && sdbus_subuid_principal((uid_t)-1, 0) == (uid_t)-1);

    /* pinned at connect: a later edit moves new conns, not existing ones */
    sdbus_conn c; memset(&c, 0, sizeof c);
    c.uid = 100007;
    sdbus_conn_pin_principal(&c, 0);
    assert(sdbus_conn_principal(&c) == A);
    write_subuid("1001:100000:65536\n", 0644);
    assert(sdbus_conn_principal(&c) == A);
    assert(sdbus_subuid_principal(100007, 0) == B);
    /* an unpinned conn is charged to its own uid */
    sdbus_conn u; memset(&u, 0, sizeof u); u.uid = 100007;
    assert(sdbus_conn_principal(&u) == 100007);

    /* an untrusted replacement keeps the last good mapping (B here), never
       its own content */
    write_subuid("1000:100000:65536\n", 0666);
    assert(sdbus_subuid_principal(100000, 0) == B);
    sdbus__subuid_trusted_owner = getuid() + 1;
    write_subuid("1000:100000:65536\n", 0640);
    assert(sdbus_subuid_principal(100000, 0) == B);
    sdbus__subuid_trusted_owner = getuid();
    write_subuid("1000:100000:65536\n", 0600);
    assert(sdbus_subuid_principal(100000, 0) == A);
    /* a stat that fails for any reason but absence (a directory turned
       unsearchable) keeps the last good mapping too */
    {
        char dir[] = "/tmp/sdbus-subdir-XXXXXX", path[64];
        assert(mkdtemp(dir));
        snprintf(path, sizeof path, "%s/subuid", dir);
        /* fd-relative ops throughout: CodeQL flags path re-use after fopen as TOCTOU */
        int dfd = open(dir, O_RDONLY | O_DIRECTORY);
        int ffd = openat(dfd, "subuid", O_WRONLY | O_CREAT | O_EXCL, 0600);
        FILE *f = fdopen(ffd, "w");
        assert(f && fputs("1001:100000:65536\n", f) >= 0);
        assert(fchmod(ffd, 0644) == 0 && fclose(f) == 0);   /* not left to the umask */
        sdbus__subuid_path = path;
        assert(sdbus_subuid_principal(100000, 0) == B);
        assert(fchmod(dfd, 0) == 0);
        assert(sdbus_subuid_principal(100000, 0) == B);
        assert(fchmod(dfd, 0700) == 0 && unlinkat(dfd, "subuid", 0) == 0);
        assert(close(dfd) == 0 && rmdir(dir) == 0);
        sdbus__subuid_path = g_subpath;
        assert(sdbus_subuid_principal(100000, 0) == A);
    }
    /* file gone: the mapping is dropped */
    assert(unlink(g_subpath) == 0);
    assert(sdbus_subuid_principal(100000, 0) == 100000);
    /* untrusted with no good mapping before it (first load, or after a
       re-exec): its ranges only ever make uids AMBIGUOUS, never fold them to
       an owner or leave them their own budgets; uids outside stay their own */
    write_subuid("1000:100000:65536\n", 0666);
    assert(sdbus_subuid_principal(100000, 0) == AMB);
    assert(sdbus_subuid_principal(99999, 0) == 99999);
    /* made trusted: folds normally */
    write_subuid("1000:100000:65536\n", 0644);
    assert(sdbus_subuid_principal(100000, 0) == A);
    /* not a regular file (a FIFO): never opened, so it can't block; the good
       mapping stays */
    assert(unlink(g_subpath) == 0 && mkfifo(g_subpath, 0644) == 0);
    assert(sdbus_subuid_principal(100000, 0) == A);
    /* ENOTDIR is not absence: the mapping stays */
    {
        char np[80];
        snprintf(np, sizeof np, "%s/x", g_subpath);   /* g_subpath is a FIFO, not a dir */
        sdbus__subuid_path = np;
        assert(sdbus_subuid_principal(100000, 0) == A);
        sdbus__subuid_path = g_subpath;
    }
    assert(unlink(g_subpath) == 0);
}

int main(void) {
    test_subuid_principal();
    /* F3: fds bound to un-flushed outbound chunks must be closed on teardown,
       not leaked. Enqueue two chunks carrying live pipe read-ends, then free
       the conn's fields with the queue never flushed. */
    sdbus_conn c;
    memset(&c, 0, sizeof c);

    int p0[2], p1[2];
    assert(pipe(p0) == 0 && pipe(p1) == 0);
    int f0 = p0[0], f1 = p1[0];
    assert(fd_open(f0) && fd_open(f1));

    unsigned char body[] = {1, 2, 3, 4};
    int fds0[] = { f0 };
    int fds1[] = { f1 };
    sdbus_conn_enqueue(&c, body, sizeof body, fds0, 1);
    sdbus_conn_enqueue(&c, body, sizeof body, fds1, 1);
    assert(c.n_oq == 2 && sdbus_conn_has_out(&c));

    sdbus_conn_free_fields(&c);
    assert(!fd_open(f0) && !fd_open(f1));      /* both closed, no leak */

    /* the write-ends are unrelated fds; free them so a later reuse can't mask
       an accidental close above */
    close(p0[1]); close(p1[1]);

    /* an already-relayed chunk (marked nfds=0 by the flush path) must NOT be
       closed again on teardown — its number may have been reused elsewhere. */
    sdbus_conn c2;
    memset(&c2, 0, sizeof c2);
    int keep[2];
    assert(pipe(keep) == 0);
    int survivor = keep[0];
    sdbus_conn_enqueue(&c2, body, sizeof body, &survivor, 1);
    c2.oq[0].nfds = 0;                          /* simulate: fds already sent */
    sdbus_conn_free_fields(&c2);
    assert(fd_open(survivor));                  /* untouched by teardown */
    close(survivor); close(keep[1]);

    /* a normal enqueue tracks its unsent bytes and never flags overflow */
    sdbus_conn c3; memset(&c3, 0, sizeof c3);
    sdbus_conn_enqueue(&c3, body, sizeof body, NULL, 0);
    assert(c3.oq_bytes == (long)(sizeof body + sizeof(sdbus_outchunk)) && c3.oq_over == 0 && c3.n_oq == 1);
    sdbus_conn_free_fields(&c3);
    assert(c3.oq_bytes == 0 && c3.oq_over == 0);

    /* backlog cap: a message that would exceed the ceiling is dropped (not queued),
       the connection is flagged for reap, and the fd it carried is closed. The
       oversized len never reaches the memcpy because the drop path returns first. */
    sdbus_conn c4; memset(&c4, 0, sizeof c4);
    int big[2]; assert(pipe(big) == 0);
    int bigfd = big[0];
    sdbus_conn_enqueue(&c4, body, SDBUS_MAX_OUTGOING_BYTES + 1, &bigfd, 1);
    assert(c4.oq_over == 1 && c4.n_oq == 0 && c4.oq_bytes == 0);
    assert(!fd_open(bigfd));                     /* dropped msg's fd closed, no leak */
    close(big[1]);
    sdbus_conn_free_fields(&c4);

    /* a reader that keeps up but never fully drains: one message always in
       flight. The chunk array must stay bounded, not grow by one per message. */
    sdbus_conn c5; memset(&c5, 0, sizeof c5);
    sdbus_conn_enqueue(&c5, body, sizeof body, NULL, 0);
    for (int i = 0; i < 100000; i++) {
        sdbus_conn_enqueue(&c5, body, sizeof body, NULL, 0);
        free(c5.oq[c5.oq_head].b);              /* simulate flush_conn sending the head */
        c5.oq_bytes -= sizeof body + sizeof(sdbus_outchunk);
        c5.oq_head++;
    }
    assert(c5.n_oq - c5.oq_head == 1 && c5.oq_cap <= 16 && c5.oq_over == 0);
    assert(c5.oq_bytes == (long)(sizeof body + sizeof(sdbus_outchunk)));
    sdbus_conn_free_fields(&c5);

    /* tiny messages: the cap counts each chunk's struct, so a flood of 4-byte
       messages stops at the ceiling instead of costing 20x it in structs */
    sdbus_conn c6; memset(&c6, 0, sizeof c6);
    long n6 = 0;
    while (!c6.oq_over) { sdbus_conn_enqueue(&c6, body, sizeof body, NULL, 0); n6++; }
    assert(c6.oq_bytes <= SDBUS_MAX_OUTGOING_BYTES);
    assert((long)c6.oq_cap * (long)sizeof(sdbus_outchunk) <= 2L * SDBUS_MAX_OUTGOING_BYTES);
    assert(n6 - 1 == SDBUS_MAX_OUTGOING_BYTES / (long)(sizeof body + sizeof(sdbus_outchunk)));
    sdbus_conn_free_fields(&c6);

    /* inbound pending is capped: a client dribbling a never-completing message
       flags in_over and stops growing c->in, so one uid can't pin unbounded
       memory in the broker. on_readable drops the connection on in_over. */
    sdbus_conn c7; memset(&c7, 0, sizeof c7);
    unsigned char chunk[65536] = {0};
    while (!c7.in_over) sdbus_conn_in_append(&c7, chunk, sizeof chunk);
    assert(c7.in_len <= SDBUS_MAX_CONN_PENDING);                 /* never grew past the cap */
    assert((long)c7.in_cap <= 2L * SDBUS_MAX_CONN_PENDING);      /* realloc doubling bounded */
    assert(c7.in_len + (int)sizeof chunk > SDBUS_MAX_CONN_PENDING); /* tripped at the boundary */
    /* the refused append was whole, not partial: in_len did not move */
    int at_cap = c7.in_len;
    sdbus_conn_in_append(&c7, chunk, sizeof chunk);
    assert(c7.in_over == 1 && c7.in_len == at_cap);
    free(c7.in);

    /* a message of exactly the cap can still be relayed in one outbound chunk --
       the inbound cap leaves room for the chunk struct the outbound cap counts */
    sdbus_conn c8; memset(&c8, 0, sizeof c8);
    assert((long)SDBUS_MAX_CONN_PENDING + (long)sizeof(sdbus_outchunk) <= SDBUS_MAX_OUTGOING_BYTES);
    (void)c8;

    printf("all sdbus_conn tests passed\n");
    return 0;
}
