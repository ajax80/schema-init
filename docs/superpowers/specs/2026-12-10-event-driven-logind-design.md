# Event-driven schema-logind (#644, item 2)

## Why

On the 12-07/12-10 bench, schema-logind's 250 ms timer (`GLib.timeout_add(VT_POLL_MS, registry.poll)`)
caused 4.2 of DBox's 5.9 idle wakeups/s. The schema stack idles at 6.15 ctxt/s against stock's
2.14, and that gap is the most visible bad number we still have. The goal is for an idle logind to
cost work in proportion to changes on the machine, not to elapsed time (Charles's principle).

## Goals

- Idle logind wakes about 0.1×/s, down from 4/s.
- Behaviour visible to users is unchanged: sessions, seat/user files, uaccess ACLs, VT switching,
  schema-user supervision, re-exec handoff.
- The failure modes behind both earlier CPU spins (the pidfd leak, the half-open peer wedge) become
  regression tests that stay in the suite.

## Non-goals

- The schema-systemd1 shim's 4.3/s on Eli. It gets its own PR, as Charles advised, and the
  combined DBox/Eli benchmark runs after both land.
- The SELinux policy load (#644 item 1).
- Watching the CreateSession fifo for EOF. The leader-alive check stays the way sessions get reaped.

## Anti-goals (a failure even if the numbers improve)

- Any new CPU spin, or descriptors that grow with uptime or with the number of sessions.
- Any long-lived fd per session or per process. That is the shape of both earlier incidents.
- Weaker device authorisation: uaccess revocation on VT switch must stay at least as prompt as
  it is today.

## Approaches considered

- **A. Adaptive tick.** Stretch the poll to about 5 s when idle and snap back to 250 ms on bus
  activity. It adds no fds, but a switch to a plain getty VT and hotplug ACLs could each lag up
  to 5 s. Rejected because of the hotplug and VT lag.
- **B. Full event-driven (Charles's draft).** inotify, one pidfd per leader, a udev netlink
  socket, POLLPRI on the VT file, deadline timers and a slow reconcile. Rejected: it opens one
  fd per session (the old spin shape) and has the largest surface.
- **C. Few fixed watches, nothing per session. PICKED by Jonathan, 12-10.** Details below.

## Design (C)

Three wake sources, a deadline timer, and a slow safety net. The number of fds in the loop is
fixed and does not grow with the number of sessions.

1. **One inotify fd** watching `SESSIONS_DIR`, `LINGER_DIR` and `UDEV_DATA_DIR`, plus
   `LINGER_DIR`'s parent (filtered to the `linger` name) so a linger dir that is created late is
   seen at once. Masks:
   `IN_CREATE|IN_DELETE|IN_MOVED_TO|IN_MOVED_FROM|IN_CLOSE_WRITE|IN_DELETE_SELF|IN_MOVE_SELF`.
   Implemented through ctypes on libc `inotify_init1(IN_NONBLOCK|IN_CLOEXEC)`. The callback
   drains the fd completely. It reads events only as "something changed" and never trusts
   their contents. Each dispatch reads at most 4 × 64 KiB and then returns `True`; the fd is
   level-triggered, so whatever is left dispatches next time and a storm cannot starve D-Bus
   (LOGIND-03). `IN_Q_OVERFLOW` means a full sync. `IN_IGNORED` or `*_SELF` on the sessions or
   udev-data dir means re-adding that watch at once, and if the re-add fails, falling back to
   LEGACY (LOGIND-07). Those two are essential. Linger is optional: its parent watch covers a
   re-create.
2. **POLLPRI on `ACTIVE_VT_PATH`** (`/sys/class/tty/tty0/active`). The kernel calls
   `sysfs_notify` on it at every console switch, and stock systemd-logind uses the same
   mechanism. Hold the file open and watch `GLib.IO_PRI | IO_ERR` only, never `IO_IN`: a sysfs
   attribute is always readable, so watching `IO_IN` is exactly how this would spin. On wake,
   `lseek(0)` and read the file again, which also re-arms the notification. The ack
   (seek+read) runs **first, unconditionally**. Only after it does the existing "a session holds
   `vt_fd` → skip" mediation check run, so a suppressed update still clears the notification
   (LOGIND-06). `sysfs_notify` raises `POLLERR|POLLPRI` together, so `IO_ERR` is a
   notification, not a fatal error. The source counts as dead only if the seek or read itself
   fails, and that sends us to LEGACY. If the path is not on sysfs (test overrides) or the open
   fails at startup, we start in LEGACY.
3. **SIGCHLD via a self-pipe** (one `os.pipe2(O_NONBLOCK|O_CLOEXEC)`, read end on one
   `GLib.io_add_watch(IO_IN)`). The `signal.signal(SIGCHLD, ...)` handler writes one byte,
   ignoring `BlockingIOError`, and the watch drains the pipe and calls `request_sync()`.
   `GLib.unix_signal_add(SIGCHLD)` is **not usable**: Charles (LOGIND-01) found it, and it was
   re-verified on blakbox's glib2 2.88.4, which asserts and returns source id 0. A spike on blakbox
   showed the self-pipe waking the loop 2–5 ms after a child exits; PyGObject's own signal-wakeup fd
   during `loop.run()` is what lets the Python handler run promptly, which a test must pin. The
   handler only schedules a sync. It **never calls `waitpid(-1)`**,
   because `subprocess.run` (setfacl, schema-ctl, the unregister script) reaps its own child
   and a `waitpid(-1)` would steal that status. `UserSupervisors` keeps its per-pid
   `waitpid(WNOHANG)`.
4. **One deadline timer.** `UserSupervisors.reconcile` returns the nearest monotonic deadline
   it is waiting on: grace expiry (`absent_since + USER_GRACE_S`), stop timeout
   (`term_at + USER_STOP_TIMEOUT_S`), backoff (`next_start`), and the uaccess retry in
   `_seat_uaccess_retry`. The registry keeps one `GLib.timeout_add` armed for the earliest
   of those and replaces it whenever the earliest changes.
5. **Safety-net reconcile every 10 s** (`RECONCILE_S`). It runs the full `poll()` as today and
   stays the authority. It is the only thing that notices a dead session leader (`leader_alive`
   has no event, by design), an adopted schema-user that was not our child, a watch that
   silently died, and a directory that appeared late. A leader's death can therefore take up to
   10 s. Session-file removal by the unregister script is still instant (inotify); the 10 s
   window applies only to a leader that dies without unregistering (a crash or kill).
   **Authorization boundary (LOGIND-02):** `_resolve()` (the funnel behind `find` and
   `find_pid`, which is how polkit's `GetSessionByPID` gets to a session) checks
   `obj.record.leader_alive()` on a hit. If the leader is dead, it runs `sync()` and looks the
   session up again, so a dead session is never handed to an authorizer. That costs one `/proc`
   stat per lookup. VT-switch uaccess handover is not affected: POLLPRI makes it immediate.

**One reconciler, coalesced.** Every wake source above calls `request_sync()`. That function
arms a single `GLib.idle_add`, or does nothing if one is already pending, and the idle callback
runs `poll()` once. A burst of inotify events or SIGCHLDs therefore costs one sync. A full sync
is a readdir over a handful of files and keeps every `/proc` fallback lazy, so it is cheap
enough to stay the single reconciler. This deliberately departs from Charles's "reconcile only
the affected state": five partial reconcilers would add bugs and save only microseconds. The
VT-only path calls `on_vt_changed` and then `request_sync()`.

**Self-writes converge.** `Login1Session` writes its own session file (around line 1286) and
the sync unlinks reaped ones, so inotify fires on logind's own writes. `_write_if_changed`, and
the session writer's equivalent, must write only when the content changed, so a self-triggered sync
finds nothing to do and the loop stops after one extra pass. `_write_if_changed` already skips
unchanged content. The session-file writer currently renames unconditionally. **My call:** add
an "unchanged → return" check before its tmp write. Without it, an inotify-triggered sync that
called the writer again would loop. Its `.tmp` rename also wakes inotify, but `request_sync`
coalesces that wake and the scan ignores the non-alnum name.

**Two modes, one transition (LOGIND-05).** `EVENT` (the sources above) and `LEGACY` (today's
single 250 ms `poll()` timer, nothing else). `enter_legacy(reason)` is idempotent. It logs once,
then removes every event source, the deadline timer, the reconcile timer and any pending idle,
closes the inotify, VT and pipe fds once each, and arms exactly one `VT_POLL_MS` timer. It also
restores the default SIGCHLD disposition. A second call does nothing. LEGACY ends only at a
re-exec.

**Spin guard.** Every source gets a dispatch counter. If one source dispatches more than
`SPIN_LIMIT` times (50) inside one second, the guard removes that source, closes its fd once,
calls `enter_legacy('<source> spinning')`. That gives back today's behaviour, never worse.
**Aggregate guard (LOGIND-04):** `poll()` itself is counted too. More than 20 syncs in each of
5 consecutive seconds means non-convergence (a feedback loop across sources) → `enter_legacy`.
Counters (dispatches per source, syncs, syncs that changed nothing, time in poll) are kept in
memory. They are printed on every fallback and once an hour while EVENT (piggybacked on a
reconcile, not a new timer), so the soak can read them from the log.

**fd ownership.** The registry owns the inotify fd, the VT fd and the pipe fds, each read fd
with exactly one GLib source id. Teardown follows one path (inside `enter_legacy` and nowhere
else): `source_remove` first, then `os.close`, then set to None. Re-exec does **not** close them
(LOGIND-08): they are CLOEXEC, so a successful `execv` drops them, and a failed `execv` returns
into a daemon whose watches are still intact. The new image opens fresh ones; nothing about
them is handed over.

**Deadlines never spin (LOGIND-09).** The timer delay is clamped to at least 250 ms, so the
worst case is today's rate. Each deadline whose operation fails is advanced: uaccess already
has `_seat_uaccess_retry`, `_start` failures go through `_crashed` backoff, and a stop timeout
fires `kill_user_cgroup` once (`st['killed']`). The callback clears its stored source id before
re-arming and returns False.

Review: Charles, 12-10. Approach C approved with revisions; LOGIND-01..10 are folded in
above, each tagged where it lands.

## Constraints

- Python plus GLib/dbus-python as it stands. No new dependencies: ctypes is stdlib.
- Hard rule: session-holding daemons are never restarted live. Deploy with `kill -HUP`
  (re-exec handoff). The re-exec path must keep working with the new watches.
- Kernels in use: 7.3.x (blakbox, DBox, Eli). Every target has `sysfs_notify` on tty0/active.

## Acceptance

- **Tests** in `tests/test_logind_*.py` style:
  - creating a session file wakes a sync without any tick;
  - linger add/remove starts/stops the supervisor on schedule;
  - a supervisor child exit leads to a restart after the backoff delay;
  - a grace deadline fires once, not repeatedly;
  - a burst of 1000 inotify events gives a bounded number of syncs;
  - overflow or watch loss leads to re-add plus a full sync;
  - spin injection (an always-readable fd fed to the guard) leads to fallback and one log line,
    with no CPU spin;
  - the descriptor count after 100 session create/reap cycles equals the baseline.
- **Live on blakbox, deployed with HUP:**
  - Ctrl-Alt-F switches to and from a getty move ActiveSession and uaccess within ~100 ms;
  - logout/login works, and so do two sessions on different VTs;
  - a webcam replug gets its ACL;
  - `ls /proc/$(pgrep -x ...)/fd | wc -l` is flat over a 1 h idle;
  - logind's own counters show about 0.1 syncs/s at idle. Measure separately (LOGIND-10):
    context switches from `/proc/PID/status` (`voluntary_ctxt_switches`) or `pidstat -w`,
    scheduler wakeups from the `sched:sched_wakeup` tracepoint filtered to the pid (`perf`),
    and CPU from `pidstat -u`.
- **Extra regression tests (Charles):**
  - SIGCHLD wakes a sync while `subprocess.run` still gets its own status;
  - `find_pid` on a dead-leader session returns NoSuchSession with no tick in between;
  - an inotify storm still lets a D-Bus call through;
  - a self-write loop trips the aggregate guard;
  - calling `enter_legacy` twice leaves exactly one timer;
  - a VT notify while mediation is held is still acked, with no re-dispatch;
  - a replaced udev-data dir is re-watched immediately;
  - a failed `execv` (bad interpreter path) leaves the watches working;
  - a deadline whose operation keeps failing re-arms at ≥250 ms, not 0;
  - an overnight idle soak shows a flat fd count.
- **Re-measure on DBox:** stack ctxt/s, including a 600 s sample. Targeted idle numbers only,
  not a full boot campaign.

## Left to the builder

- Exact ctypes struct parsing for inotify events, the names of the helpers, and where the guard
  lives.
- Whether `RECONCILE_S` and `SPIN_LIMIT` get env overrides for tests (recommended, in the same
  style as `SCHEMA_LOGIND_ACTIVE_VT`).
- Updating the comments that say "the existing 250 ms tick" (lines ~1754, 1786, 1903, 2176,
  2816) so they describe the new mechanism. Keep the CPU-spin warnings: they still explain why
  nothing here is per-session.

## Build notes (12-10, during implementation)

- **Sync rate cap.** `request_sync` waits out `SYNC_GAP_MS = 20` after the previous sync, so
  event-triggered syncs are capped at 50/s. Without the cap, a loop that never converged ran
  about 6000 syncs/s for the 5 s before the aggregate guard tripped (31k syncs). With it, the
  same loop ran 237 syncs and an inotify storm about 48/s. The deadline and reconcile timers are
  already ≥250 ms apart, so they bypass the gap.
- **The spin guard counts *empty* readiness** for inotify and the child pipe: a dispatch that
  finds nothing to read, which is exactly the shape of both earlier incidents. A busy udev storm
  drains real events and never trips it. Every VT dispatch counts.
- **The VT callback is just ack + `request_sync()`.** `poll()` reads the VT again and keeps the
  only mediation check, so there is no separate `poll_vt` path.
