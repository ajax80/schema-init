#ifndef SERVICE_H
#define SERVICE_H

#include <sys/types.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <limits.h>
#include <stdint.h>
#include "group.h"
#include <time.h>
#include <pwd.h>
#include <ctype.h>
#include <string.h>
#include <stdlib.h>
#include "watch.h"
#include "calendar.h"
#include "seccomp.h"
#include <stdio.h>
#include "schema.h"
#include "landlock.h"
#include "ns.h"

/* the tables are touched only up to the loaded count, so PID 1's RSS follows
 * the services it has, not this cap (engine.c svc_tables_alloc). Keep
 * whole-table memsets out */
#define MAX_SERVICES    512
#define MAX_ARGV        64
#define MAX_ENV         16
#define MAX_ENV_FILES   4
#define MAX_EXEC_PRE    8
#define MAX_CARDS       4
#ifndef CARD_TIMEOUT_SECS
#define CARD_TIMEOUT_SECS 30   /* tests build with a short one */
#endif
#define MAX_LISTEN      4
#define MAX_COND        8
#define MAX_DEPS        8
#define MAX_ORDER       24  /* after= / before= lines each */
#define MAX_RESTARTS    5
#define COOLDOWN_SECS   5
#define RESTART_RESET_SECS 300 /* a run this long before dying earns a fresh restart budget */
#define STABLE_SECS     10   /* seconds running before FULL_TRUST -> FUNDAMENTAL */
#define ONESHOT_START_TIMEOUT 90 /* default kill window for a oneshot stuck in FULL_TRUST */
#define MEM_MIN_KB      8192 /* minimum free memory to attempt spawn */

#define RECLAIM_FLOOR   (4L * 1024 * 1024)   /* skip cgroups holding < 4 MiB */
#define RECLAIM_CAP     (128L * 1024 * 1024) /* reclaim at most this per service */

/* how many bytes of cold memory to ask the kernel to reclaim from a cgroup
 * currently holding `current` bytes: half of it, never more than `cap`, and
 * nothing at all below the floor. Pure — unit-tested in tests/test_reclaim.c. */
static inline long reclaim_target(long long current, long cap) {
    long long half;
    if (current < RECLAIM_FLOOR) return 0;
    half = current / 2;
    return half < cap ? (long)half : cap;
}

#define PSI_MEM_TRIGGER        "some 100000 1000000"
#define THAW_DELAY_MS          5000
#define RECLAIM_MIN_GAP_MS     10000

enum { PRESSURE_NONE = 0, PRESSURE_ENTER = 1, PRESSURE_EXIT = -1 };

/* Survival is a host-wide posture: it answers the machine running out of
 * memory, not one cgroup hitting its own memory.high/max (those limits throttle
 * and reclaim within the cgroup by themselves).
 *
 * A psi memory stall counts only when memory is short or the kernel is
 * reclaiming. Boot I/O trips the trigger with most of RAM free (DBox: 3.1 of
 * 3.8 GB available, pgscan 0), and freezing or reclaiming then only pushes
 * the session stack into swap. Page-cache thrash can leave MemAvailable high
 * but shows as pgscan advancing.
 *
 * The memory latch is separate from the survival posture, so a CPU-entered
 * survival never makes a benign stall count. It enters below MEM_ENTER_PCT
 * available (or while the kernel reclaims). For MEM_MIN_HOLD_MS after entry
 * it holds, stall or not: psi goes quiet for seconds at a time in a sustained
 * climb, and our own reclaim of frozen services can lift MemAvailable past the
 * hold line, so without this the posture thaws and re-enters every few seconds
 * (seen in tests/livetest/pressure-vm.sh). After that it holds only below MEM_HOLD_PCT or while the
 * kernel reclaims, so an episode always ends once the evidence does. The
 * thresholds are starting values for small machines, not tuned for large ones.
 *
 * scanning: 1 pgscan advanced, 0 it did not, -1 no fresh baseline. A stall
 * that only reclaim could justify, with no baseline, is decided by a re-check
 * MEM_RECHECK_MS later (recheck=1), which never defers again. Unknown meminfo
 * (avail < 0 or total <= 0) leaves reclaim alone to decide.
 * Pure — unit-tested in tests/test_mem_policy.c. */
#define MEM_ENTER_PCT          20
#define MEM_HOLD_PCT           25
#define MEM_MIN_HOLD_MS        30000
#define MEM_RECHECK_MS         1000
enum { MEM_NO = 0, MEM_YES = 1, MEM_RECHECK = 2 };

typedef struct {
    int      under;
    uint64_t since_ms;   /* when the latch was entered */
} mem_latch_t;

/* 1 below pct% of total, 0 not, -1 unknown. long long: 32-bit long overflows. */
static inline int mem_below(long avail_kb, long total_kb, int pct) {
    if (avail_kb < 0 || total_kb <= 0) return -1;
    return (long long)avail_kb * 100 < (long long)total_kb * pct;
}

static inline int mem_policy(mem_latch_t *l, uint64_t now_ms, int stall, long avail_kb,
                             long total_kb, int scanning, int recheck) {
    if (l->under && now_ms - l->since_ms < MEM_MIN_HOLD_MS) return MEM_YES;
    if (!stall) return MEM_NO;
    if (mem_below(avail_kb, total_kb, l->under ? MEM_HOLD_PCT : MEM_ENTER_PCT) == 1 || scanning == 1) {
        if (!l->under) { l->under = 1; l->since_ms = now_ms; }
        return MEM_YES;
    }
    l->under = 0;
    return scanning < 0 && !recheck ? MEM_RECHECK : MEM_NO;
}

/* pgscan (kswapd + direct) advanced since a baseline under THAW_DELAY_MS old.
 * own_ms: when PID 1 last wrote memory.reclaim, on a kernel that counts that as
 * direct scanning (no pgscan_proactive); 0 otherwise. A delta whose window
 * overlaps OWN_RECLAIM_MS after that write may be ours, so it reads as 0. The
 * window is shorter than THAW_DELAY_MS, so it cannot force a thaw by itself.
 * Pure — unit-tested in tests/test_mem_policy.c. */
#define OWN_RECLAIM_MS         3000
static inline int scan_signal(uint64_t prev_ms, unsigned long long prev, uint64_t now_ms,
                              unsigned long long sum, uint64_t own_ms) {
    if (!prev_ms || now_ms - prev_ms > THAW_DELAY_MS) return -1;
    if (own_ms && own_ms <= now_ms && own_ms + OWN_RECLAIM_MS >= prev_ms) return 0;
    return sum > prev;
}

/* Survival-posture hysteresis on CLOCK_MONOTONIC ms: enter on the first
 * stalled pass, leave after THAW_DELAY_MS with no stall, however far apart
 * the passes are. Pure — unit-tested in tests/test_pressure_step.c. */
static inline int pressure_step(int *under, uint64_t now_ms, uint64_t *last_stall_ms, int stalled) {
    if (stalled) {
        *last_stall_ms = now_ms;
        if (*under) return PRESSURE_NONE;
        *under = 1;
        return PRESSURE_ENTER;
    }
    if (*under && now_ms - *last_stall_ms >= THAW_DELAY_MS) {
        *under = 0;
        return PRESSURE_EXIT;
    }
    return PRESSURE_NONE;
}

/* FULL_TRUST stable-timer fallback. A ready_bus_name= service waits for its
 * name instead (up to BUS_NAME_WAIT_SECS, systemd's start timeout) once a
 * reporter has proven it is live: promoting a slow claimer like TuneD (~18 s)
 * on the 10 s timer lets its dependents start, find no name, and die. Without
 * a reporter, or a cgroup to attribute a helper-held name to, nothing may ever
 * say the name appeared, so the timer stays.
 * Pure — unit-tested in tests/test_ready_timer.c. */
#define BUS_NAME_WAIT_SECS 90
static inline int ready_timer_due(long ran_s, int stable_secs, int has_bus_name, int has_cgroup,
                                  int reporter_seen) {
    if (has_bus_name && has_cgroup && reporter_seen && ran_s < BUS_NAME_WAIT_SECS) return 0;
    return ran_s >= stable_secs;
}

/* notify=1 with no READY=1 yet: dependents wait for it, not the stable timer
 * (which started them before READY). Past the wait it promotes anyway with
 * ready-missing and keeps running, since a READY the engine couldn't
 * attribute (a send-and-exit helper) must not cost a healthy daemon; an
 * explicit start_timeout_sec kills it at that limit instead, and an explicit
 * 0 (TimeoutStartSec=infinity) waits for READY=1 for good, as systemd does.
 * Pure — unit-tested in tests/test_ready_timer.c. */
#define NOTIFY_READY_WAIT_SECS 90
static inline int notify_wait_over(long ran_s, int start_timeout_set) {
    return !start_timeout_set && ran_s >= NOTIFY_READY_WAIT_SECS;
}

#define WAKE_NONE        INT64_MAX
#define WAKE_CAL_CAP_MS  60000

/* Deadline arithmetic for the main loop's poll() timeout. Pure — unit-tested
 * in tests/test_next_wake.c. Deadlines round up so a wake never lands just
 * before the tv_nsec compare in tick_service and spins. */
static inline int64_t ts_ms_ceil(const struct timespec *ts) {
    return (int64_t)ts->tv_sec * 1000 + (ts->tv_nsec + 999999) / 1000000;
}

static inline int64_t wake_min(int64_t best, int64_t deadline_ms, int64_t now_ms, int64_t cap_ms) {
    int64_t d = deadline_ms <= now_ms ? 0 : deadline_ms - now_ms;
    if (d > cap_ms) d = cap_ms;
    return d < best ? d : best;
}

/* Hardware watchdog pet interval: a third of the device timeout, 5 s if the
 * timeout is unknown. Never a floor above timeout/3 — a 1 s chip needs 333 ms. */
static inline int64_t wd_pet_ms(int timeout_s) {
    return timeout_s > 0 ? (int64_t)timeout_s * 1000 / 3 : 5000;
}

static inline int wake_timeout(int64_t best, int tick, int tick_ms) {
    if (tick && best > tick_ms) return tick_ms;
    if (best == WAKE_NONE) return -1;
    return best > 0x7fffffff ? 0x7fffffff : (int)best;
}

#define READY_NOTIFY    1
#define READY_BUS       2
#define READY_PATH      3
#define READY_TIMER     4
#define READY_EXIT      5
#define READY_PIDFILE   6
#define READY_SOCKET    7
#define READY_CONDITION 8
#define READY_MISSING   9   /* notify=1 promoted with no READY=1 after the wait */

#define SVC_ONESHOT     (1 << 0)  /* 88 on clean exit, don't restart      */
#define SVC_NEEDS_ROOT  (1 << 1)  /* F8_PERM_AUTH requires uid 0          */
#define SVC_CRITICAL    (1 << 2)  /* EXCISED here = system friction        */
enum { SVC_OUT_INHERIT, SVC_OUT_LOG, SVC_OUT_NULL, SVC_OUT_FILE, SVC_OUT_APPEND, SVC_OUT_TRUNCATE };
enum { SVC_KEYRING_INHERIT, SVC_KEYRING_PRIVATE, SVC_KEYRING_SHARED };

#define SVC_NO_RESTART  (1 << 3)  /* 76 on any death, no recovery arc     */
#define SVC_TIMER       (1 << 4)  /* periodic: re-arm to NEW_PROCESS on clock */
#define SVC_TIMER_CALENDAR (1 << 5) /* timer_next is a CLOCK_REALTIME wall-clock target */
#define SVC_TIMER_PERSIST  (1 << 6) /* persistent=1: catch up a calendar fire missed while down */
#define SVC_NO_NEW_PRIVS   (1 << 7)  /* prctl(PR_SET_NO_NEW_PRIVS) in child   */
#define SVC_STOP_FIRST     (1 << 8)  /* shutdown: stopped before anything else */
#define SVC_MAIN_PID_NOTIFY (1 << 9) /* main_pid_notify=1: MAINPID= hands supervision to that pid */
/* notify_access=: who may send notify messages. MAIN is 0 so a zeroed service_t is main. */
enum { NOTIFY_ACCESS_MAIN = 0, NOTIFY_ACCESS_ALL, NOTIFY_ACCESS_NONE, NOTIFY_ACCESS_BAD };
#define SVC_PATH        (1 << 10) /* watch_path=: armed in PERFECT, started by a filesystem event */
#define SVC_REMAIN      (1 << 11) /* remain_after_exit=1: a oneshot stays active after a clean exit */

/* Why a service was excised; the systemd1 shim maps it to a unit Result. */
enum {
    EXC_NONE = 0,         /* not excised, or on purpose: stop, standby, fallback-down */
    EXC_BREAKER,
    EXC_START_TIMEOUT,
    EXC_MAIN_PID_TIMEOUT,
    EXC_EXIT_CODE,
    EXC_SIGNAL,
    EXC_CORE_DUMP,
    EXC_READINESS_LOST,
    EXC_NO_CGROUP,
    EXC_LISTEN_FAIL,
    EXC_FUSE,
    EXC_PROBE,            /* ready, but its binary and deps probed absent */
    EXC_BIND,             /* held: its bind= service went down (not a failure) */
    EXC_TRIGGER_LIMIT,    /* watch_path= fired more than trigger_limit_burst in the window */
};

typedef enum {
    PRIO_PERIPHERAL = 0,
    PRIO_STANDARD,
    PRIO_CRITICAL
} prio_t;

/* cgroup v2 resource tiering derived from a service's priority class. Pure —
 * unit-tested in tests/test_cgroup_tiering.c. cpu_weight is 0 for PERIPHERAL
 * because cpu.idle=1 and cpu.weight are mutually exclusive: when cpu_idle is
 * set the caller writes cpu.idle and skips cpu.weight. */
typedef struct {
    int cpu_weight; /* 100 STANDARD, 1000 CRITICAL; 0 when cpu_idle set */
    int io_weight;  /* 10 PERIPHERAL, 100 STANDARD, 1000 CRITICAL */
    int cpu_idle;   /* 1 PERIPHERAL, 0 otherwise */
} cgroup_tier_t;

static inline cgroup_tier_t cgroup_tiering(prio_t priority, int cpu_weight) {
    cgroup_tier_t tier = {0, 0, 0};
    switch (priority) {
    case PRIO_PERIPHERAL:
        tier.cpu_idle = 1; tier.cpu_weight = 0;    tier.io_weight = 10;   break;
    case PRIO_CRITICAL:
        tier.cpu_idle = 0; tier.cpu_weight = 1000; tier.io_weight = 1000; break;
    case PRIO_STANDARD:
    default:
        tier.cpu_idle = 0; tier.cpu_weight = 100;  tier.io_weight = 100;  break;
    }
    /* cpu.idle=1 would override any weight written beside it */
    if (cpu_weight > 0) { tier.cpu_idle = 0; tier.cpu_weight = cpu_weight; }
    return tier;
}

/* cpu.max quota (us per 100000us period) for cpu_limit= percent of one core;
 * 0 = write nothing. Above 100 the quota spans cores. Pure. */
static inline long cpu_max_quota(int pct) {
    return pct > 0 && pct <= 10000 ? pct * 1000L : 0;
}

/* survival posture's cpu.max for a STANDARD service: half a core or the
 * service's own tighter cap, and on leaving its own cap back (0 = "max").
 * A fixed write here would lose cpu_limit= until the next spawn. Pure. */
static inline long survival_cpu_quota(int pct, int under_pressure) {
    long own = cpu_max_quota(pct);
    if (!under_pressure) return own;
    return own > 0 && own < 50000 ? own : 50000;
}

/* soft reclaim buffer (memory.high): 90% of the hard cap, in bytes; 0 (no
 * memory.high) when the service has no mem_limit. Pure. */
#define MEM_LIMIT_MB_MAX (1LL << 40)   /* MB * 2^20 must fit a long long */
static inline long long mem_high_bytes(long mem_limit_mb) {
    if (mem_limit_mb <= 0) return 0;
    /* floor(mb * 2^20 * 0.9) without the *9 that overflows at MEM_LIMIT_MB_MAX */
    return mem_limit_mb * 943718LL + mem_limit_mb * 2LL / 5LL;
}

/* memory.low in bytes, 0 = write nothing */
static inline long long mem_low_bytes(long mem_low_mb) {
    return mem_low_mb > 0 && mem_low_mb <= MEM_LIMIT_MB_MAX ? mem_low_mb * 1048576LL : 0;
}

/* memory.swap.max: bytes, CG_SWAP_SKIP (write nothing) or CG_SWAP_MAX ("max").
 * A CRITICAL service is kept out of swap unless swap_max= says otherwise. Pure. */
#define CG_SWAP_SKIP (-1LL)
#define CG_SWAP_MAX  (-2LL)
static inline long long swap_max_value(prio_t priority, int set, long mb) {
    if (set) return mb < 0 ? CG_SWAP_MAX : mb * 1048576LL;
    return priority == PRIO_CRITICAL ? 0 : CG_SWAP_SKIP;
}

enum {
    PART_MEMBER = 0,
    PART_ROOT,
    PART_ISOLATED
};

typedef struct {
    char             name[64];
    char             instance[32];    /* template instance ID, e.g. "12" from motor@12.svc */
    char             exec[256];
    char            *argv[MAX_ARGV];
    char            *envp[MAX_ENV];      /* env= entries, each "KEY=VALUE"  */
    int              env_count;
    char             env_file[MAX_ENV_FILES][256];
    int              env_file_count;
    int              expand_args;
    char            *exec_pre[MAX_EXEC_PRE];
    int              exec_pre_count;
    char            *exec_stop[MAX_EXEC_PRE];       /* run before SIGTERM on every stop */
    int              exec_stop_count;
    char            *exec_stop_post[MAX_EXEC_PRE];  /* run once the service is gone, crash included */
    int              exec_stop_post_count;
    uint8_t          update_held;         /* kept back while an offline update runs */
    uint8_t          active_exited;       /* SVC_REMAIN: ran cleanly, exec_stop still owed */
    pid_t            stop_pid;            /* runner for exec_stop(_post), 0 if none; a respawn waits for it */
    int              stop_phase;          /* 1 exec_stop, 2 exec_stop_post, 3 both (eviction) */
    struct timespec  stop_start;
    char            *exec_reload[MAX_EXEC_PRE];     /* schema-ctl reload <svc>; wins over reload_signal */
    int              exec_reload_count;
    int              reload_signal;       /* reload_signal= (or reload=1 = SIGHUP), 0 = none */
    int              reload_signal_set;   /* reload_signal= given: reload=1 doesn't override it */
    pid_t            reload_pid;          /* exec_reload runner, 0 if none */
    struct timespec  reload_start;
    pid_t            main_pid;            /* main_pid_notify: pid from MAINPID=, supervised once the launcher exits 0 */
    int              main_wait;           /* launcher exited 0 before MAINPID=: waiting until main_wait_due */
    struct timespec  main_wait_due;
    pid_t            main_rejected;       /* last refused MAINPID=: a resend is not logged again */
    char            *card[MAX_CARDS];    /* card=exec:CMD, played one per retry, in order */
    int              card_count;
    int              card_next;           /* next card to play; reset with the restart budget */
    pid_t            card_pid;            /* running card, 0 if none; the spawn waits for it */
    uint8_t          card_killed;         /* card_pid timed out and got SIGKILL; reap() collects it */
    struct timespec  card_start;
    uint8_t          fallback_live;       /* card=fallback: played; its service runs while this is down */
    uint8_t          standby_up;          /* named by a card=fallback:, and started by it */
    char             listen[MAX_LISTEN][112]; /* listen= specs: stream|dgram|seqpacket|fifo:ADDR */
    int              listen_count;
    int              listen_lazy;         /* bind at boot, spawn on the first connection */
    int              socket_mode;         /* 0 = 0666 */
    char             socket_user[32];
    char             socket_group[32];
    int              listen_fd[MAX_LISTEN]; /* held by PID 1 across restarts, valid when listen_open */
    int              listen_open;
    int              listen_hold;         /* park on the sockets instead of spawning */
    char             cond[MAX_COND][128]; /* condition=KIND:[|][!]ARG, checked before each spawn */
    int              cond_count;
    char             dep_name[MAX_DEPS][64]; /* dep names as written in .svc    */
    int              dep_idx[MAX_DEPS];      /* resolved service indices, -1=none */
    int              grp_dep_idx[MAX_DEPS];  /* resolved group indices, -1=none */
    char             after_name[MAX_ORDER][64];  /* after=: start once it has finished starting */
    char             before_name[MAX_ORDER][64]; /* before=: the same edge, written on the other end */
    int              order_idx[MAX_SERVICES];    /* resolved after edges, own after= + others' before=, unique */
    int              order_count;
    int              flags;                  /* SVC_* flags above               */

    schema_instance_t inst;
    pid_t            child_pid;
    pid_t            last_pid;
    int              restart_count;
    int              max_restarts;
    time_t           last_start;
    uid_t            run_uid;            /* if non-zero: drop to this uid before exec */
    gid_t            run_gid;            /* companion gid for run_uid                 */
    char             run_user[32];       /* username string for initgroups            */
    char             run_group[32];      /* group= overrides the gid; alone = root:<group> */
    struct { int res; rlim_t cur, max; } rlim[16]; /* limit_*= keys, set before the uid drop */
    int              rlim_count;



    time_t           start_time;       /* when current run began              */
    int              stable_secs;      /* seconds until FULL_TRUST->FUNDAMENTAL; default STABLE_SECS */
    char             ready_path[256];  /* if set, promote when this path exists (fallback: stable_secs) */
    char             working_dir[256]; /* chdir before exec_pre/exec/stop cmds; "-" prefix = ignore if missing, "~" = user home */
    char             pid_file[256];    /* forking daemon: launcher exits 0, main PID read from here */
    char             verify_memory_max[24];  /* after READY=1 some populated cgroup below the */
    char             verify_cpu_max[40];     /* service must carry these values (podman's own */
    char             verify_pids_max[24];    /* limits), else the service is failed */
    char             wait_socket[108]; /* if set, hold in NEW_PROCESS until this AF_UNIX socket accepts */
    uint8_t          sock_waiting;     /* runtime: held on wait_socket (recomputed each pass) */
    int              fork_state;       /* pid_file: 0 launcher running, 1 main PID adopted, -1 waiting for the file */
    struct timespec  fork_wait;        /* fork_state -1: give up at this CLOCK_MONOTONIC time */
    prio_t           priority;         /* priority class for resource throttling */
    int              fuse;             /* 1 to enable quarantine cascade */
    char             fuse_cmd[256];    /* shell command executed on fuse trip */
    char             failsafe_cmd[256]; /* shell command executed on failsafe */
    int              failsafe_timeout_ms; /* timeout for failsafe execution */
    int              ready_poll_hz;    /* polling rate for ready_path check at runtime */
    int              ready_check_ticks; /* tick counter for ready_path polling */
    int              ready_path_verified; /* 1 if ready_path has been verified at least once */
    uint64_t         ready_stale_dev;  /* ready_path's file left by a previous run, ignored for readiness */
    uint64_t         ready_stale_ino;
    struct timespec  ready_stale_ctime;
    int              ready_watched;    /* 1 inotify watch on dirname(ready_path), -1 add failed (poll), 0 not yet */
    int              oom_adj_set;      /* oom_score_adj= given in the .svc */
    int              oom_score_adj;    /* -1000..1000, written before exec; inherited by children */
    uint8_t          out_mode[2];      /* stdout=, stderr=: SVC_OUT_*; 0 = the log (stderr: what stdout gets) */
    char             out_path[2][128]; /* the file of SVC_OUT_FILE/APPEND/TRUNCATE */
    uint8_t          sigpipe_dfl;      /* ignore_sigpipe=0: SIGPIPE back to SIG_DFL before exec */
    uint8_t          keyring_mode;     /* keyring_mode=: SVC_KEYRING_* */
    int              notify;           /* notify=1: gets NOTIFY_SOCKET; READY=1 promotes (fallback: ready_path, else the 90 s wait) */
    uint8_t          notify_access;    /* NOTIFY_ACCESS_*: effective, after main_pid_notify's implied all */
    uint8_t          notify_access_set;/* notify_access= written (verify warns when a notify service omits it) */
    int              fdstore_max;      /* fdstore=N: PID 1 keeps up to N fds the daemon sends (FDSTORE=1) */
    int              notify_ready;     /* READY=1 received since the last spawn */
    char             ready_bus_name[256]; /* promote once this system-bus name has an owner in our cgroup */
    char             notify_status[128]; /* last STATUS= from the daemon */
    struct timespec  notify_refused_at;  /* last notify-refused logged this run (logging only, never enforcement) */
    uint8_t          notify_advised;     /* the notify_access advisory was logged this run */
    int              ctl_killed;       /* 1 after schema-ctl stop/restart SIGTERM; readiness check paused until respawn */
    pid_t            failsafe_pid;     /* PID of running failsafe command, 0 if none */
    struct timespec  failsafe_start;   /* CLOCK_MONOTONIC when failsafe execution began */
    int              no_excise;        /* 1 to prevent transition to STATE_EXCISED */
    int              watchdog_timeout_ms; /* service watchdog window (0 = disabled) */
    struct timespec  last_pet;            /* CLOCK_MONOTONIC timestamp of last pet */
    int              watchdog_sec;        /* restart the service if it goes this long without WATCHDOG=1 (0 = off) */
    int              wd_armed_sec;        /* the window this spawn was handed in WATCHDOG_USEC (0 = none) */
    struct timespec  wd_abort_at;         /* CLOCK_MONOTONIC when the missed window sent SIGABRT, 0 if not */
    int              is_frozen;        /* status tracker for frozen services */
    struct timespec  stable_time;      /* CLOCK_MONOTONIC when FUNDAMENTAL/PERFECT reached */
    int              exit_status;
    int              term_signal;      /* signal that ended the last run (0 = exited) */
    int              core_dumped;      /* that signal produced a core */
    int              has_exited;       /* a run has ended at least once */
    int              cpu_limit_pct;    /* 1-10000: % of one CPU core via cpu.max; 0 = unlimited */
    long             mem_limit_mb;     /* MB hard cap via memory.max; 0 = unlimited */
    long             mem_low_mb;       /* MB shielded from reclaim via memory.low; 0 = none */
    long             swap_max_mb;      /* memory.swap.max in MB, -1 = "max"; read only if swap_max_set */
    int              swap_max_set;     /* swap_max= given; unset leaves the priority default */
    int              pids_max;         /* pids.max; 0 = unlimited */
    int              cpu_weight;       /* 1-10000 cpu.weight over the priority tier; 0 = tier */
    char             cpuset[64];       /* CPU affinity list for cpuset.cpus (e.g. "2,3"); empty = unconstrained */
    int              cpuset_partition; /* PART_MEMBER/ROOT/ISOLATED; cgroupv2 cpuset.cpus.partition */
    int              allowed_slot_min; /* slot boundary gate: -1 = unconstrained */
    int              allowed_slot_max; /* slot boundary gate: -1 = unconstrained */
    uint32_t         content_hash;     /* FNV-1a hash of the parsed .svc file at load time */
    char            *src;              /* the text behind content_hash: path NUL text NUL, the .svc then each
                                        * drop-in. A re-exec hands it on; NULL = not kept */
    size_t           src_len;
    int              src_kept;         /* loaded from the handed-on text: the files on disk have changed */
    uint64_t         cap_keep_mask;    /* keep_caps allowlist; bit N = CAP_N       */
    uint8_t          cap_restrict;     /* 1 if keep_caps= was present in the .svc  */
    uint64_t         cap_ambient_mask; /* ambient_caps= raised after the uid drop  */
    uint64_t         cap_bound_drop;   /* bounding_caps=: caps it takes out of the bounding set */
    uint8_t          cap_bound_set;    /* 1 if bounding_caps= was present          */
    uint8_t          ns_private_tmp;    /* private /tmp + /var/tmp                 */
    uint8_t          ns_protect_system; /* PROTECT_SYSTEM_* (ns.h)                 */
    uint8_t          ns_protect_home;   /* hide /home /root /run/user              */
    uint8_t          ns_kernel;         /* NS_K_* (ns.h)                           */
    int16_t          umask_val;         /* umask= for every child; -1 unset        */
    int8_t           nice_val;          /* nice=, valid when nice_set              */
    uint8_t          nice_set;
    int8_t           io_class;          /* IOPRIO_CLASS_*: 0 none 1 rt 2 be 3 idle; -1 unset */
    int8_t           io_prio;           /* io_priority= 0..7; -1 unset             */
    int8_t           sched_policy;      /* SCHED_*; -1 unset                       */
    uint8_t          sched_prio;        /* sched_priority= 1..99 (fifo/rr), 0 unset */
    char            *rw_path[MAX_RW_PATHS]; /* writable inside protect_system   */
    int              rw_path_count;
    char            *landlock[MAX_LANDLOCK]; /* landlock_ro= / landlock_rw= paths    */
    uint32_t         landlock_rw;      /* bit i: landlock[i] is read-write          */
    int              landlock_count;
    int              landlock_tcp_n[2];   /* bind / connect: ports allowed, -1 = unrestricted */
    uint16_t         landlock_tcp[2][MAX_LANDLOCK];
    uint8_t          hard_set;          /* HARD_* knobs given explicitly in .svc   */
    uint8_t          hard_default;      /* HARD_* knobs taken from host default    */
    uint8_t          hard_dropped;      /* HARD_* defaults dropped (ns conflict)   */
    uint8_t          hard_dyn;          /* HARD_* knobs implied by dynamic_user=1   */
    char             cgroup_path[256]; /* /sys/fs/cgroup/schema-init/<name>   */
    struct timespec  dormant_until;    /* CLOCK_MONOTONIC when DORMANT->NEW_PROCESS fires */
    int              restart_sec;      /* wait this long before respawning a dead service; 0 = at once */
    uint8_t          restart_sec_set;  /* restart_sec= written: unset means the default backoff */
    struct timespec  restart_at;       /* CLOCK_MONOTONIC before which a retry may not spawn */
    uint8_t          dormant_count;    /* backoff multiplier: delay = min(300<<n, 3600) */
    uint8_t          circuit_broken;   /* crash-loop breaker excised it; reset/start clears */
    uint8_t          excise_reason;    /* EXC_*: why the last excise happened; cleared on spawn */
    uint8_t          no_restart_cfg;   /* the .svc's no_restart=; SVC_NO_RESTART is also a stop's hold */
    uint8_t          restart_policy;   /* restart= (RESTART_*); restart=no is SVC_NO_RESTART, never stored here */
    uint8_t          restart_set;      /* restart= given: a start timeout follows its policy */
    uint8_t          success_codes[256 / 8];   /* success_exit_status= exit codes (bitmap) */
    uint64_t         success_sigs;             /* ...and signals, bit sig-1 */
    uint8_t          prevent_codes[256 / 8];   /* restart_prevent_exit_status= */
    uint64_t         prevent_sigs;
    uint8_t          wd_fired;         /* watchdog SIGABRT sent this run: its death is a watchdog death */
    uint8_t          slow_logged;      /* start-slow logged this run */
    uint8_t          start_timeout_set;/* start_timeout_sec= given (0 included): notify never promotes without READY=1 */
    uint8_t          kill_mode;        /* kill_mode= (KILL_MODE_*); DEFAULT keeps the pre-4.3 behaviour */
    int              kill_signal;      /* kill_signal=, 0 = SIGTERM */
    int              final_kill_signal;/* final_kill_signal=, 0 = SIGKILL */
    struct timespec  kill_sent;        /* when a schema-ctl stop/restart signalled it; 0 = not waiting */
    char            *exec_dir[4][8];   /* runtime_dir=/state_dir=/cache_dir=/logs_dir= (EXEC_DIR_*), relative */
    uint8_t          exec_dir_count[4];
    uint16_t         exec_dir_mode[4]; /* *_dir_mode=, used when its bit in exec_dir_mode_set is on */
    uint8_t          exec_dir_mode_set;/* bit k: *_dir_mode= given (0000 is a real mode); else 0755 */
    char             dir_owner[64];    /* dir_owner=USER[:GROUP]: owns exec_dir in place of the run user */
    uint8_t          rt_made;          /* a spawn created the runtime dirs; removed once stopped for good */
    char             bind_name[64];    /* bind=: stop with it, start again with it; also a dep */
    uint8_t          bind_held;        /* stopped because its bound went down; restarts with it */
    uint8_t          bind_was_up;      /* this service was up at the last tick's tail (edge detection) */
    struct timespec  bind_seen_spawn;  /* its spawn_time_mono at that tail: a respawn is a down edge too */
    struct timespec  bind_held_since;  /* when this binder was held: its bound must spawn after it */
    struct timespec  bind_died_at;     /* own exit while bound up: reclassified if bound follows soon */
    int              bind_saved_restarts; /* restart_count before that exit, restored on reclassify */
    uint8_t          bind_saved_dormant;  /* dormant_count likewise */
    int              start_timeout_sec;  /* kill if not promoted by spawn+N; -1=unset, 0=off */
    int              stop_timeout_sec;   /* stop grace before final_kill_signal; 0 = default (3 s shutdown, 90 s runtime) */
    struct timespec  spawn_time_mono;    /* CLOCK_MONOTONIC when spawned                    */
    struct timespec  boot_spawn;         /* first spawn since PID 1 started (analyze)       */
    struct timespec  boot_ready;         /* first FUNDAMENTAL/PERFECT since PID 1 started   */
    int              boot_how;           /* READY_* that proved boot_ready                  */
    int              timer_boot_sec;     /* on_boot_sec: delay from boot to first fire     */
    int              timer_interval_sec; /* on_active_sec: gap after each completion        */
    cal_spec_t       timer_cal[4];       /* on_calendar= lines; the earliest next one fires */
    uint8_t          timer_cal_n;
    int              timer_jitter_sec;   /* randomized_delay_sec: 0..N s added at every arm */
    struct timespec  timer_next;         /* next-fire deadline: CLOCK_MONOTONIC, or CLOCK_REALTIME if SVC_TIMER_CALENDAR */
    int              timer_catchup_wait; /* persistent: stamp not read until mount-fstab has made one attempt */
    watch_t          watch[MAX_WATCH];   /* watch_path= */
    uint8_t          watch_count;
    uint8_t          make_directory;
    uint16_t         directory_mode;
    int              trigger_burst;
    int              trigger_interval_sec;
    uint8_t          path_due;           /* a watch fired: start on the next tick */
    uint8_t          path_rerun;         /* an edge watch fired while running: run once more */
    int              trigger_count;      /* fires inside the current trigger window */
    struct timespec  trigger_window;     /* CLOCK_MONOTONIC start of that window */
    time_t           path_last_fire;
    uint8_t          path_armed;         /* born armed once: later arms keep the state */
    uint8_t          path_which;         /* the watch that fired last, for the rail line */
    uint8_t          path_stop;          /* schema-ctl stop: the run's end parks it, not a restart */
    sc_spec_t        sc;                 /* syscall_filter= and the seccomp siblings */
    char             sc_deny[400];       /* syscall_deny= as written ("default", "0", or a list) */
    char             supp_groups[16][64]; /* supplementary_groups=: names or gids, resolved in the child */
    uint8_t          supp_count;
    uint8_t          dynamic_user;
    int              dyn_uid;            /* allocated dynamic uid (= gid), 0 none yet */
} service_t;

/* restart_sec: systemd's RestartSec=. Unset, retries back off 250 ms, 500 ms,
 * 1 s, 2 s, then 4 s: a service that dies at once (its bus not up yet) used to
 * burn all five within a second and go DORMANT. restart_sec=0 written out
 * keeps the immediate retries. */
#define SVC_BACKOFF_BASE_MS 250
#define SVC_BACKOFF_MAX_SHIFT 4
static inline void svc_hold_retry(service_t *svc, const struct timespec *now) {
    long ms;
    int shift;
    if (svc->restart_sec > 0) {
        svc->restart_at.tv_sec  = now->tv_sec + svc->restart_sec;
        svc->restart_at.tv_nsec = now->tv_nsec;
        return;
    }
    if (svc->restart_sec_set) {
        svc->restart_at.tv_sec = svc->restart_at.tv_nsec = 0;
        return;
    }
    shift = svc->restart_count > 0 ? svc->restart_count - 1 : 0;
    if (shift > SVC_BACKOFF_MAX_SHIFT) shift = SVC_BACKOFF_MAX_SHIFT;
    ms = (long)SVC_BACKOFF_BASE_MS << shift;
    svc->restart_at.tv_sec  = now->tv_sec + ms / 1000;
    svc->restart_at.tv_nsec = now->tv_nsec + (ms % 1000) * 1000000L;
    if (svc->restart_at.tv_nsec >= 1000000000L) {
        svc->restart_at.tv_sec++;
        svc->restart_at.tv_nsec -= 1000000000L;
    }
}

static inline int svc_retry_held(const service_t *svc, const struct timespec *now) {
    return svc->restart_at.tv_sec &&
           (now->tv_sec < svc->restart_at.tv_sec ||
            (now->tv_sec == svc->restart_at.tv_sec && now->tv_nsec < svc->restart_at.tv_nsec));
}

/* reload/re-exec carry restart_at but parse restart_sec fresh: a lowered or
 * removed restart_sec must not leave the old, longer hold in place */
static inline void svc_clamp_hold(service_t *svc, const struct timespec *now) {
    if (!svc_retry_held(svc, now)) return;
    if (svc->restart_sec <= 0 || svc->restart_at.tv_sec > now->tv_sec + svc->restart_sec)
        svc_hold_retry(svc, now);
}

/* build the F8 flag word by inspecting the real system */
uint32_t service_probe_f8(service_t *svc, service_t *table, int count);

/* build F9 flag word after a service death */
uint32_t service_probe_f9(service_t *svc, service_t *table, int count);

/* build F6 flag word after recovery fails */
uint32_t service_probe_f6(service_t *svc);

/* fork+exec the service; sets child_pid and last_start */
int service_spawn(service_t *svc);
pid_t service_card_spawn(const service_t *svc, int idx);
/* one child running PHASE's commands in order (1 exec_stop, 2 exec_stop_post,
 * 3 both); exits non-zero when a command without '-' fails */
pid_t service_stop_spawn(service_t *svc, int phase);

/* kill_mode= (systemd KillMode=). DEFAULT: a stop signals the main process
 * and sweeps the rest once it is gone; shutdown signals them all */
enum { KILL_MODE_DEFAULT, KILL_MODE_CGROUP, KILL_MODE_MIXED, KILL_MODE_PROCESS };

/* runtime_dir= and friends (systemd RuntimeDirectory= etc.); index of exec_dir */
enum { EXEC_DIR_RUNTIME, EXEC_DIR_STATE, EXEC_DIR_CACHE, EXEC_DIR_LOGS, EXEC_DIR_KINDS };
/* the .svc key of each EXEC_DIR_* kind; its mode key adds "_mode" */
extern const char *const service_exec_dir_key[EXEC_DIR_KINDS];
/* limit_*= keys and the RLIMIT_* each sets */
#define SERVICE_RLIM_KEYS 16
struct service_rlim_key { const char *key; int res; };
extern const struct service_rlim_key service_rlim_keys[];
#define MAX_EXEC_DIRS 8
/* /run, /var/lib, ... as root; the XDG dirs in schema-user. -1 if unknown */
int service_exec_dir_base(int kind, char *out, size_t n);
/* create BASE/REL without following any symlink below BASE; the leaf gets
 * uid:gid (-1 = keep) and MODE. -1 with errno and *step on failure */
/* tests re-root the system state/cache/logs/runtime bases; NULL in PID 1 */
extern const char *service_exec_dir_root;
int service_private_binds(const service_t *svc);
/* 0 in schema-user: dynamic_user=1 is ignored there, and so what it implies */
extern int service_dynamic_users;
int service_make_dir(const char *base, const char *rel, mode_t mode, uid_t uid, gid_t gid,
                     const char **step);
/* delete BASE/REL and everything in it, never through a symlink; 0 if gone */
int service_remove_tree(const char *base, const char *rel);
/* KIND's dirs as full paths, sorted, ':'-joined (RUNTIME_DIRECTORY= etc.) */
int service_exec_dir_env(const service_t *svc, int kind, const char *base, char *out, size_t n);
/* bytes service_exec_dir_env needs, NUL included */
size_t service_exec_dir_env_size(const service_t *svc, int kind, const char *base);
/* move the runtime dirs aside and delete them in a child PID 1 doesn't wait for */
void service_runtime_dirs_remove(const service_t *svc);

/* restart= (systemd Restart=); ALWAYS = 0 is the default, today's behaviour */
enum { RESTART_ALWAYS, RESTART_NO, RESTART_ON_SUCCESS, RESTART_ON_FAILURE,
       RESTART_ON_ABNORMAL, RESTART_ON_ABORT, RESTART_ON_WATCHDOG };
/* how a run ended, in systemd's Restart= table terms */
enum { DEATH_CLEAN, DEATH_EXIT, DEATH_SIGNAL, DEATH_WATCHDOG, DEATH_TIMEOUT };
/* from the recorded exit (exit_status/term_signal/wd_fired) */
int service_death_class(const service_t *svc);
/* restart= and restart_prevent_exit_status= say this death restarts */
int service_restart_wanted(const service_t *svc, int death);
/* one child running exec_reload in order, $MAINPID replaced by MAINPID */
pid_t service_reload_spawn(service_t *svc, pid_t mainpid);
service_t *service_fallback(const service_t *svc, service_t *table, int count);
int  service_is_standby(const service_t *svc, const service_t *table, int count);

/* apply opt-in hardening in the child, before setuid/execv; -1 -> fail closed */
int service_apply_hardening(const service_t *svc);

/* free the landlock_ro=/landlock_rw=/rw_path= path and exec_pre= strings */
void service_free_landlock(service_t *svc);
int  service_landlock_on(const service_t *svc);
int service_env_file_read(const char *path, char **pairs, int max);
int service_expand_argv(char *const *argv, char **out, int max);
int service_split_cmdline(const char *s, char **out, int max);

/* listen= spec → socket type (0 = FIFO) and address; -1 if malformed */
int  service_listen_parse(const char *spec, int *type, struct sockaddr_storage *ss,
                          socklen_t *len);
/* bind every listen= spec into listen_fd[]; -1 (nothing left open) on failure */
int  service_listen_open(service_t *svc);
void service_listen_close(service_t *svc);
/* listen_fd[k] is still the socket listen[k] asks for (type and address) */
int  service_listen_matches(const service_t *svc, int k);
/* condition= lines: every plain one holds, and any one of the |-marked ones
 * if there are some (systemd's rule). why gets the first failing line. */
int  service_condition_check(const char *c);

/* ConditionKernelCommandLine=: a word equal to arg, or, for an arg without
 * '=', a word "arg=anything". Pure — unit-tested. */
static inline int cmdline_word_match(const char *cmdline, const char *arg) {
    size_t al = strlen(arg);
    int has_eq = strchr(arg, '=') != NULL;
    for (const char *p = cmdline; *p; ) {
        p += strspn(p, " \t\n");
        size_t wl = strcspn(p, " \t\n");
        if (!wl) break;
        if ((wl == al && !strncmp(p, arg, al)) ||
            (!has_eq && wl > al && p[al] == '=' && !strncmp(p, arg, al)))
            return 1;
        p += wl;
    }
    return 0;
}
/* /proc/<pid>/stat: 1 unless PF_KTHREAD is set in flags (field 9). Not the
 * parent: a usermode helper (core_pattern pipe) is kthreadd's child too.
 * comm may hold spaces and ')', so the fields after the last ')'. Pure. */
#define PROC_PF_KTHREAD 0x00200000u
static inline int proc_stat_is_user(const char *stat) {
    const char *r = strrchr(stat, ')');
    char state;
    int ppid, pgrp, sess, tty, tpgid;
    unsigned flags;
    if (!r || sscanf(r + 1, " %c %d %d %d %d %d %u", &state, &ppid, &pgrp, &sess, &tty, &tpgid, &flags) != 7)
        return 0;
    return !(flags & PROC_PF_KTHREAD);
}
static inline int rescue_cmdline(const char *cmdline) {
    static const char *w[] = { "schema.rescue", "single", "s", "S", "1", "rescue", NULL };
    for (int i = 0; w[i]; i++)
        if (cmdline_word_match(cmdline, w[i])) return 1;
    return 0;
}
int  service_conditions_met(const service_t *svc, char *why, size_t n);

/* PID 1 holds the sockets and the service has exited: a connection starts it */
static inline int service_listen_waiting(const service_t *svc) {
    return svc->listen_open && svc->child_pid == 0 && svc->inst.state == STATE_PERFECT;
}

/* log one line about the service's current schema state */
void service_log(const service_t *svc, const char *event);
/* PID 1 on a text VT draws the rail itself: set, it gets each event and the
 * plain line in place of stdout. rail.log and the recorder are unchanged. */
extern void (*service_log_hook)(const service_t *svc, const char *event, const char *line, size_t n);
/* one plain line in rail.log, for the rail's own notes */
void service_rail_note(const char *msg);

/* kill all processes in the service's cgroup and remove it */
int  cgroup_kill_path(const char *cg);
static inline int service_verifies_limits(const service_t *s) {
    return s->verify_memory_max[0] || s->verify_cpu_max[0] || s->verify_pids_max[0];
}
/* 1 if a populated cgroup below CG carries every verify_* value of SVC;
 * else 0 with the last mismatch in WHY */
int  verify_limits_match(const char *cg, const service_t *svc, char *why, size_t n);
/* rmdir CG and every cgroup below it, deepest first; best effort */
void cgroup_rmdir_tree(const char *cg);
/* 1 if CG has a cgroup below it */
int  cgroup_has_children(const char *cg);
void service_cgroup_release_partition(service_t *svc);
void service_cgroup_kill(service_t *svc);
extern const char *service_cgroup_root;   /* "" = no cgroups */
/* NULL = /var/log/schema-init, falling back to /run/log/schema-init. Set:
 * logs go only here, and the caller has already created its parents. */
extern const char *service_log_dir;
extern const char *service_notify_sock;
const char *service_cgroup_path_for(const service_t *svc);

/* 1 if all deps (service and group) are stable, 0 otherwise */
int service_deps_ready(service_t *svc, service_t *stable, int scount,
                       const uint8_t *grp_states, int gcount);

/* parse a simple service file; returns number loaded */
#define HARD_NNP 0x1
#define HARD_PT  0x2
#define HARD_PS  0x4
#define HARD_PH  0x8
#define HARD_SD  0x10   /* syscall_deny= */

/* Host-wide hardening default (default-flip spec 2026-09-26). cmdline may be
 * NULL; file is the content of /etc/schema-init/hardening-default or NULL.
 * cmdline schema.hardening_default=0|1 wins; else file trimmed == "on". */
int  hardening_default_resolve(const char *cmdline, const char *file);

/* Why PID 1 should open the hardware watchdog, or NULL to leave it closed.
 * cmdline schema.watchdog=0|1 wins; else /etc/schema-init/watchdog present;
 * else any loaded service with a watchdog_timeout_ms window. */
const char *watchdog_arm_reason(const char *cmdline, int conf_present,
                                const service_t *svcs, int n);

/* modules-load.d drop-ins in read order: a basename in an earlier dirs[]
 * entry hides it in later ones, a /dev/null symlink masks it, anything not a
 * regular file is ignored, survivors are sorted by basename. dirs is
 * NULL-terminated; a directory seen before (usrmerge's /lib) is skipped.
 * out points into static storage. *dropped counts files past a cap. */
#define MODLOAD_CONF_MAX 256
#define MODLOAD_PATH_MAX 512
int modload_conf_list(const char *const *dirs, const char **out, int max, int *dropped);

/* Names from every modules_load= / modules-load= word, comma-separated. */
int cmdline_modules_load(const char *cmdline, char (*names)[256], int max);

/* memory.low of the cgroup root = the sum of every loaded service's mem_low:
 * a child's memory.low only counts up to what its parent holds. */
void service_cgroup_root_low(const service_t *svcs, int n);
void service_set_hardening_default(int on);
int  service_hardening_default(void);
/* --check sets it: the loader's advisory WARNs are for verify, not every boot's console */
extern int service_warn_defaults;

int services_load(const char *dir, service_t *table, int max);

/* .svc files and drop-ins the last services_load refused on owner/mode */
extern int svc_refused;
/* set while re-exec or reload parses: a service already loaded whose exec= is
 * relative is kept (with a warning) rather than refused */
extern int (*service_relexec_keep)(const char *name);
/* set while re-exec parses, with service_relexec_keep: the text the old image
 * loaded from this path, else for this name (NULL: the file does not load), with
 * its length and hash; NULL if it has none */
extern const char *(*service_src_keep)(const char *path, const char *name, size_t *len, uint32_t *hash);
/* .svc files the last services_load left out: new, while another one is kept
 * on its old text */
extern int service_new_held;
/* append one file to a src buffer; 0, or -1 (out of memory) with it unchanged */
static inline int service_src_add(char **src, size_t *len, const char *path, const char *text) {
    size_t p = strlen(path) + 1, t = strlen(text) + 1;
    char *n = realloc(*src, *len + p + t);
    if (!n) return -1;
    memcpy(n + *len, path, p);
    memcpy(n + *len + p, text, t);
    *src = n;
    *len += p + t;
    return 0;
}

/* open read-only; -1 with errno EPERM unless a regular file owned by root
 * (or our euid) that only its owner can write */
int service_open_trusted(const char *path);

/* parse a single .svc file into svc; returns 0 on success, -1 on failure */
int service_load_one(const char *path, service_t *svc);

/* after=/before= names → order_idx; an edge that closes a cycle (through dep=,
 * a dep= group's members, or other order edges) is dropped and logged, as
 * systemd breaks ordering cycles */
void services_resolve_order(service_t *table, int count, const group_t *groups, int gcount);

/* 1 once every service it is ordered after has finished starting, either way,
 * or can never start (its deps can't be met) */
int service_order_ready(const service_t *svc, const service_t *table, int count,
                        const uint8_t *grp_states, int gcount);

/* detect dependency cycles; logs and returns number of cycles found */
int services_check_cycles(service_t *table, int count);

/* call between fork() and exec() in every child: clear the inherited mask */
void service_reset_child_sigmask(void);

/* call once, early in PID 1: raise our own soft RLIMIT_NOFILE to the hard one */
void service_raise_pid1_nofile(void);

rlim_t service_nofile_soft_at_boot(void);
void   service_set_nofile_soft_at_boot(rlim_t v);

/* call between fork() and exec(): give the child back PID 1's original soft
 * NOFILE, so nothing inherits a raised limit that breaks select() */
void service_restore_child_nofile(void);

#define WD_ABORT_GRACE_MS 90000

/* Service watchdog deadline (CLOCK_MONOTONIC ms): the end of the pet window,
 * or, once that window was missed and SIGABRT sent, the SIGKILL follow-up. */
static inline int64_t svc_wd_due(const struct timespec *last_pet,
                                 const struct timespec *abort_at, int watchdog_sec) {
    if (abort_at->tv_sec || abort_at->tv_nsec)
        return ts_ms_ceil(abort_at) + WD_ABORT_GRACE_MS;
    return ts_ms_ceil(last_pet) + (int64_t)watchdog_sec * 1000;
}

#endif
