#ifndef ENGINE_H
#define ENGINE_H

#include <sys/types.h>
#include "service.h"
#include "group.h"
#include "schema_shm.h"
#include "reexec_state.h"
#include <stdint.h>
#include <time.h>

#define CTL_SOCK_PATH   "/run/schema-init.sock"
#define TIMER_STAMP_DIR "/var/lib/schema-init/timers"

typedef struct {
    const char *ctl_sock;
    const char *run_dir;
    const char *notify_sock;
    const char *shm_name;
    const char *timer_stamp_dir;
    const char *svc_dir;
    const char *ctl_fallback;   /* NULL = no fallback */
    const char *env_fallback;
    const char *svc_fallback;
    const char *tag;            /* log line prefix */
    int dynamic_users;          /* dynamic_user=1 allocates uids (PID 1 only) */
} engine_paths_t;

extern engine_paths_t engine_paths;

int engine_mkdir_p(const char *path, mode_t mode);

/* 1 = reload refuses a .svc changed since boot (PID 1: config edits wait for
 * the next boot). A user supervisor's files are its user's to edit. */
extern int engine_reload_integrity;
/* 1 = a reload to zero services is adopted. PID 1 refuses it (an empty
 * config there is a broken box); a user with nothing enabled is normal. */
extern int engine_reload_allow_empty;
/* how long into a shutdown a remain_after_exit stop command may keep what it
 * depends on up; each one's own stop_timeout_sec= still bounds it */
extern uint64_t engine_shut_hold_ms;

typedef struct {
    void (*loop_pressure)(int psi_fired);
    /* absolute monotonic-ms deadline of the next host wake, or WAKE_NONE;
     * sets *tick for a source that needs the fixed tick */
    int64_t (*wake_due)(int64_t now_m, int *tick);
    void (*loop_tail)(void);
    int  (*ctl_extra)(int fd, char *line);
    void (*shut_log)(const char *msg);
    void (*on_sigcont)(void);
    int  (*on_reaped)(pid_t pid, int status);
    void (*after_sockets)(void);
    /* the shutdown sweep's verdict per service that was up when it began */
    void (*shut_outcome)(int idx, int outcome);
    /* re-exec: non-zero refuses with err (PID 1: under pressure) */
    int  (*reexec_refuse)(char *err, size_t errsz);
    /* host-only state into / out of the blob */
    void (*reexec_save_host)(reexec_global_t *g);
    void (*reexec_restore_host)(const reexec_global_t *g);
    /* the dry run, before it loads the config */
    void (*reexec_check_prep)(void);
    /* the new image refused and the old one is gone too (PID 1: reboot) */
    void (*reexec_last_resort)(void);
} engine_hooks_t;

enum { SHUT_STOPPED, SHUT_KILLED, SHUT_EXITED, SHUT_STUCK };
int svc_held_on_socket(const service_t *svc);
int svc_failed(const service_t *s);

extern engine_hooks_t engine_hooks;

void engine_hook_noop(void);
void engine_hook_outcome_none(int idx, int outcome);
void engine_hook_pressure_none(int psi_fired);
int64_t engine_hook_wake_none(int64_t now_m, int *tick);
int  engine_hook_ctl_none(int fd, char *line);
void engine_hook_log_none(const char *msg);
int  engine_hook_reaped_none(pid_t pid, int status);

extern service_t   *services;
extern service_t   *shadow_services;
extern int          svc_count;
extern group_t     *shadow_groups;
extern eviction_t evictions[MAX_EVICTIONS];
extern int        eviction_count;
void eviction_readded(void);
extern volatile int engine_running;
extern volatile int engine_do_reboot;
extern schema_shm_t *shm_ptr;
extern int          ctl_fd;
extern int          notify_fd;
extern int          watchdog_fd;
extern int64_t      watchdog_pet_ms;
extern time_t       notify_paused_since;
extern int          system_under_pressure;
extern int          psi_fd;
extern int64_t      cpu_check_due;
extern struct timespec init_start;
/* SCHEMA_INIT_VERSION at boot; a re-exec carries it, so a baseline writer can
 * tell the running image from the one that booted */
extern char booted_version[64];
extern char booted_image[64]; /* dev:ino of the image PID 1 booted from; "" unknown */
/* re-exec, shared by PID 1 and schema-user */
extern char  engine_reexec_argv0[256];   /* the argv[0] the host started with; carried */
extern int   engine_reexec_keep_argv0;   /* 1: every exec keeps it (logind finds schema-user by it) */
extern char **engine_reexec_env;         /* environment for the execs; NULL = environ */
extern int   engine_reexec_lock_fd;      /* host fd carried across as lock=; -1 none */
int  engine_reexec_start(int client, const char *path, char *err, size_t errsz);
int  engine_reexec_check_main(int blob_fd);
void engine_reexec_adopt(int blob_fd, int oldexe_fd);
void engine_reexec_finish(void);
void engine_reexec_tick(void);
int  engine_reexec_reaped(pid_t pid, int status);
extern pid_t   reexec_check_pid;
extern int64_t reexec_check_due;
extern int     reexec_check_killed;
time_t mono_sec(void);
uint64_t monotonic_ms(void);
void ctl_pend_abort(const char *why);
void ctl_writef(int fd, const char *fmt, ...);
void set_nonblock(int fd);
void notify_pause_track(void);
int validate_and_resolve(service_t *svc_table, int s_count, group_t *grp_table, int g_count);
int engine_load(const char *svc_dir);
const group_t *engine_groups(int *n);
int engine_reload(int evict, char *err, size_t errsz);
void listen_adopt(service_t *svc);

#define SHUT_GRACE_MS   3000
void engine_open(int adopting);
void engine_arm_timers(int adopting);
/* LINK (/system-update) staged: hold all but system-update and what it needs.
 * After engine_load, before anything starts. */
void engine_update_profile(const char *link);
void engine_update_tick(void);   /* the updater ended: let the rest go */
void engine_run(void);
void engine_friction_verdict(service_t *svc);
const char *excise_reason_name(uint8_t r);
uint8_t excise_reason_from_exit(const service_t *svc);
void engine_stop_services(void);
void engine_kill_services(void);
void engine_release(void);
void engine_free(void);

#endif
