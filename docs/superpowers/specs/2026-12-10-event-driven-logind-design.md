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

1. **One inotify fd** watching `SESSIONS_DIR`, `LINGER_DIR` and `UDEV_DATA_DIR`, with masks
   `IN_CREATE|IN_DELETE|IN_MOVED_TO|IN_MOVED_FROM|IN_CLOSE_WRITE|IN_DELETE_SELF|IN_MOVE_SELF`.
   Implemented through ctypes on libc `inotify_init1(IN_NONBLOCK|IN_CLOEXEC)`. The callback
   drains the fd completely. It reads events only as "something changed" and never trusts
   their contents. A watched directory that is missing at startup (linger often is) is
   re-added by the safety-net reconcile once it appears. `IN_Q_OVERFLOW`, `IN_IGNORED` or
   `*_SELF` means re-adding the watches and running a full sync.
2. **POLLPRI on `ACTIVE_VT_PATH`** (`/sys/class/tty/tty0/active`). The kernel calls
   `sysfs_notify` on it at every console switch, and stock systemd-logind uses the same
   mechanism. Hold the file open and watch `GLib.IO_PRI | IO_ERR` only, never `IO_IN`: a sysfs
   attribute is always readable, so watching `IO_IN` is exactly how this would spin. On wake,
   `lseek(0)` and read the file again, which also re-arms the notification. If the path is not
   on sysfs (test overrides) or the open fails, fall back to polling the VT alone at
   `VT_POLL_MS`. The existing `poll()` early return while a session holds `vt_fd` (mediation)
   is kept.
3. **SIGCHLD** through `GLib.unix_signal_add`, which shares GLib's existing signal wakeup, so
   there is no new fd. The handler only schedules a sync. It **never calls `waitpid(-1)`**,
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
   10 s to reap; the 30 s supervisor grace already covers that window.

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

**Spin guard.** Every source gets a dispatch counter. If one source dispatches more than
`SPIN_LIMIT` times (50) inside one second, the guard removes that source, closes its fd once,
logs `login1-stub: <source> spinning — falling back to 250 ms tick`, and re-arms the old
`VT_POLL_MS` timer running the full `poll()`. That gives back today's behaviour, never worse.
A fallback lasts until the next re-exec (SIGHUP) and is not retried automatically.

**fd ownership.** The registry owns the inotify fd and the VT fd, each with exactly one GLib
source id. Teardown follows one path: `source_remove` first, then `os.close`, then set to
None. Re-exec closes both before `execv` (they are CLOEXEC anyway) and the new image opens
fresh ones; nothing about them is handed over.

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
  - `pidstat -w` on logind shows about 0.1 wakeups/s.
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
