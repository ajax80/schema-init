# Event-driven schema-logind Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace schema-logind's 250 ms `registry.poll` timer with a fixed set of event sources
(inotify, VT POLLPRI, a SIGCHLD self-pipe), one deadline timer and a 10 s safety-net reconcile.
If anything misbehaves, an idempotent fallback returns to the 250 ms legacy tick.

**Architecture:** Everything lives in `scripts/schema-logind.py`, the single file that ships.
- Three small watcher classes: `InotifyWatch`, `VtNotify`, `ChildPipe`.
- One `EventDriver`, which owns modes, sources, the coalesced sync, the timers and the guards.
- `SessionRegistry.poll()` stays the single reconciler.

**Tech Stack:** Python 3, dbus-python, PyGObject GLib, ctypes (libc inotify). No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-10-event-driven-logind-design.md`

## Global Constraints

- No fd per session or per process. Dedicated fds are fixed at 4: inotify, VT, pipe r, pipe w.
- `GLib.unix_signal_add(SIGCHLD)` is not usable (glib2 2.88.4 asserts). Use the self-pipe.
- Never `waitpid(-1)` outside `UserSupervisors.adopt()`.
- VT watch: `GLib.IO_PRI | GLib.IO_ERR` only, never `IO_IN`. Ack (lseek 0 + read) first, then the
  mediation check.
- Constants: `RECONCILE_S = 10`, `SPIN_LIMIT = 50` dispatches per source per 1 s,
  `AGG_LIMIT = 20` syncs/s for `AGG_SECS = 5` consecutive seconds, `MIN_DEADLINE_MS = 250`,
  inotify read ≤ 4 × 65536 bytes per dispatch. Env overrides `SCHEMA_LOGIND_RECONCILE_S` and
  `SCHEMA_LOGIND_SPIN_LIMIT` for tests.
- Teardown order is always `GLib.source_remove`, then `os.close`, then `= None`, and only
  inside `enter_legacy`. Re-exec does not close event fds (CLOEXEC does it).
- Deploy with `kill -HUP` only. Never restart logind live.
- No docstrings. Why-comments only. Keep the existing CPU-spin warnings and reword "250 ms tick" to
  match the new mechanism.

## Review Focus

1. **logind's own writes into `/run/systemd/sessions`.** `_write_back_active` and the `.tmp` rename
   wake inotify. The expectation: after one extra pass the loop goes quiet, with no ping-pong.
   Owned by Task 1 (skip unchanged) and Task 3 (`test_self_write_converges`).
2. **A burst of udev-data churn on hotplug.** One device produces dozens of
   `/run/udev/data` events. The expectation: a handful of syncs, and the ACL still lands.
   Owned by Task 3 (`test_burst_coalesces`).
3. **Re-exec in EVENT mode with a session holding VT mediation.** The new image must come up in
   EVENT mode with no leaked fds from the old image. Owned by Task 4 (`test_exec_fds_cloexec`)
   and Task 5 (live HUP).
4. **Starting with no sysfs VT** (container or test override). The expectation: logind starts
   in LEGACY and stays correct. Owned by Task 3 (`test_no_sysfs_vt_starts_legacy`).
5. **A child exiting while `subprocess.run(setfacl)` is in flight.** The expectation:
   `subprocess.run` still gets its own rc. Owned by Task 2 (`test_childpipe_no_steal`).

---

### Task 1: Reconciler prerequisites (deadline, skip-unchanged, auth-boundary liveness)

**Files:**
- Modify: `scripts/schema-logind.py`. `UserSupervisors.reconcile` (~2300),
  `Login1Session._write_back_active` (~1270), `SessionRegistry._resolve` (~1791),
  `SessionRegistry.sync` (~1892, where it calls reconcile, ~1970).
- Test: `tests/test_logind_events.py` (new). It copies the env/importlib/`check`/`main`
  scaffolding of `tests/test_logind_user_supervisor.py`. CI picks it up through the
  `tests/test_*.py` glob.

**Interfaces:**
- Produces: `UserSupervisors.reconcile(session_uids, now=None) -> float | None`. That is the
  earliest pending monotonic deadline across all uids: `absent_since + USER_GRACE_S` while
  waiting out the grace, `term_at + USER_STOP_TIMEOUT_S` while stopping and not killed, and
  `next_start` when it is in the future and not `gave_up`. Otherwise None.
- Produces: `SessionRegistry.next_deadline() -> float | None`. The min of the last reconcile's
  return and each `_seat_uaccess_retry[seat][1]`. `sync()` stores the reconcile result in
  `self._supervisor_deadline`.

- [ ] **Step 1: Write failing tests**
  - `test_reconcile_grace_deadline`: a state entry with a live pid whose uid is not wanted.
    The first `reconcile([], now=100.0)` returns `100.0 + USER_GRACE_S`.
  - `test_reconcile_backoff_deadline`: after `_crashed(uid, st, 100.0)` with one crash,
    `reconcile(...)` returns `101.0` (USER_BACKOFF_S[0]).
  - `test_reconcile_idle_none`: no state gives `reconcile([], now=1.0) is None`.
  - `test_write_back_unchanged_skips`: a session file that already has `ACTIVE=1` and
    `STATE=active`. `_write_back_active(True)` leaves `st_ino` and `st_mtime_ns` unchanged.
  - `test_resolve_dead_leader`: a session file whose `LEADER` is a sleeping child, with its
    real `LEADER_STARTTIME`. Run `registry.sync()` and the session is present. Kill and reap
    the child with no sync in between. `registry.find(sid)` must then return None, and
    `sid not in registry.sessions`.
- [ ] **Step 2: Run** `python3 tests/test_logind_events.py`. Expected: those checks FAIL.
- [ ] **Step 3: Implement.**
  - `reconcile` computes and returns the min deadline.
  - In `_write_back_active`, if `'\n'.join(body) + '\n' == text`, return before the tmp write.
  - In `_resolve`, on a hit, if `obj.record.leader_alive()` is false, call `self.sync()` and
    re-lookup.
  - Add `next_deadline()`.
- [ ] **Step 4: Run** `python3 tests/test_logind_events.py && python3 tests/test_logind_user_supervisor.py && python3 tests/test_logind_registry.py && python3 tests/test_logind_lookup_resync.py`. Expected: all pass.
- [ ] **Step 5: Commit** `logind: reconcile reports its next deadline; skip unchanged write-back; check leader at lookup (#644)`

### Task 2: Watchers (`InotifyWatch`, `VtNotify`, `ChildPipe`)

**Files:**
- Modify: `scripts/schema-logind.py`. Add the three classes after `SessionRegistry`.
- Test: `tests/test_logind_events.py`

**Interfaces (each one: `fd` attribute, `close()` idempotent, no GLib inside):**
- `InotifyWatch()` uses `inotify_init1(IN_NONBLOCK|IN_CLOEXEC)` via `ctypes.CDLL(None, use_errno=True)`.
  - `add(path, mask) -> int | None` returns the wd, or None on OSError.
  - `drain(max_bytes=4*65536) -> list[tuple[int, int, str]]` returns `(wd, mask, name)`; it
    stops at max_bytes or EAGAIN.
  - Constants: `IN_CREATE, IN_DELETE, IN_MOVED_TO, IN_MOVED_FROM, IN_CLOSE_WRITE, IN_DELETE_SELF, IN_MOVE_SELF, IN_IGNORED, IN_Q_OVERFLOW, IN_ONLYDIR`.
- `VtNotify(path)` opens `O_RDONLY|O_CLOEXEC`.
  - `ack() -> str` does `os.lseek(fd, 0, 0)` + `os.read(fd, 64)` and returns the stripped
    text. It raises OSError on failure.
  - `is_sysfs(path) -> bool` is a staticmethod: `os.statvfs` can't tell, so read
    `/proc/self/mountinfo` and check that the longest mount prefix of `path` has fstype `sysfs`.
- `ChildPipe()` makes `r, w = os.pipe2(O_NONBLOCK|O_CLOEXEC)`.
  - `install()` sets `signal.signal(SIGCHLD, handler)`. The handler writes `b'x'` and
    swallows BlockingIOError.
  - `drain() -> int` returns the number of bytes read.
  - `uninstall()` restores `SIG_DFL`.
  - `close()`.

- [ ] **Step 1: Write failing tests**
  - `test_inotify_create_rename`: watch a tmp dir. Create an empty file, then `os.rename` a
    `.tmp` over it. `drain()` contains IN_CREATE and IN_MOVED_TO for that name.
  - `test_inotify_bounded`: create 20000 files. `drain(max_bytes=4096)` returns at most
    `4096 // 16` events, and a second `drain()` returns more.
  - `test_inotify_dir_removed`: rmdir the watched dir. `drain()` includes IN_DELETE_SELF or
    IN_IGNORED for that wd.
  - `test_vt_ack_reads_regular_file`: VtNotify on a tmp file containing `tty3\n`. `ack()` gives
    `tty3`. Rewrite the file to `tty4`, and `ack()` gives `tty4` (it seeks).
  - `test_vt_is_sysfs`: `is_sysfs('/sys/class/tty/tty0/active')` is True when that path
    exists (skip if not), and `is_sysfs(tmpfile)` is False.
  - `test_childpipe_wakes`: install, fork a child that `os._exit(0)`s, and wait ≤1 s for
    `select([r])`. `drain() >= 1`, and `os.waitpid(child, 0)` still returns the child's status.
  - `test_childpipe_no_steal`: with the pipe installed, `subprocess.run(['sh','-c','exit 7']).returncode == 7`.
- [ ] **Step 2: Run.** Expected: FAIL, because the classes are undefined.
- [ ] **Step 3: Implement the three classes.** Parse inotify with `struct.unpack_from('iIII', buf, off)`. The name is `len` bytes, NUL-stripped.
- [ ] **Step 4: Run** `python3 tests/test_logind_events.py`. Expected: PASS.
- [ ] **Step 5: Commit** `logind: inotify, sysfs-VT and SIGCHLD self-pipe watchers (#644)`

### Task 3: `EventDriver` (modes, coalesced sync, timers, guards)

**Files:**
- Modify: `scripts/schema-logind.py`. Add `EventDriver` after the watchers. In
  `SessionRegistry.poll()`, split the VT read into `poll_vt(vt=None)` so the VT source can pass
  the text it already acked.
- Test: `tests/test_logind_events.py`

**Interfaces:**
- Consumes: Task 1 `registry.next_deadline()` and Task 2 classes.
- Produces:
  - `EventDriver(registry, vt_path=ACTIVE_VT_PATH, dirs=(SESSIONS_DIR, UDEV_DATA_DIR), linger=LINGER_DIR)`.
  - `.start() -> str` returns `'event'` or `'legacy'`.
  - `.mode` is `'event' | 'legacy'`.
  - `.request_sync()`.
  - `.enter_legacy(reason: str)`.
  - `.counters` is a dict with keys `syncs`, `noop_syncs`, `poll_ms`, `src:<name>`.
  - Sources are named `inotify`, `vt`, `child`, `deadline`, `reconcile`.
- `poll()` returns a bool `changed` to the driver; this feeds `noop_syncs`. Compare
  `self._sigs`, the session set, `_last_vt` and the `_derived` dict size/identity before and
  after. The GLib-facing wrapper still returns True.

**Behaviour the tests pin:**
- **`start()`:**
  - Watches the `dirs` as essential (`IN_ONLYDIR`, the spec masks), plus `linger` if it exists
    and `dirname(linger)` filtered to `basename(linger)`.
  - Opens `VtNotify` only when `is_sysfs(vt_path)`; otherwise it returns `'legacy'` through
    `enter_legacy('no sysfs VT')`.
  - Installs `ChildPipe` and arms `RECONCILE_S` and the deadline timer.
- **`request_sync`** arms at most one `GLib.idle_add`. The idle callback runs `registry.poll()`,
  re-arms the deadline timer from `next_deadline()` as `max(MIN_DEADLINE_MS, ms_until)`, and
  returns False.
- **Spin guard:** a per-source count in a 1 s window. `> SPIN_LIMIT` calls
  `enter_legacy(f'{name} spinning')`. Aggregate: `> AGG_LIMIT` syncs in each of `AGG_SECS`
  consecutive 1 s windows calls `enter_legacy('sync not converging')`.
- **`enter_legacy`** is idempotent.
  - It removes all sources (event, idle, deadline, reconcile), closes the watchers, uninstalls
    the child pipe, and arms exactly one `GLib.timeout_add(VT_POLL_MS, registry.poll)`.
  - It prints `login1-stub: event sources off (<reason>) — 250 ms tick` plus the counters, once.
- **inotify handling:**
  - Losing an essential dir (`IN_IGNORED`/`*_SELF` on its wd) means an immediate re-add; if the
    re-add fails, `enter_legacy`.
  - `IN_Q_OVERFLOW` means `request_sync`.
  - The linger parent watch seeing `linger` created means add a linger watch, then `request_sync`.
- **VT callback:** `ack()` first, then `registry.poll_vt(text)`, which keeps the mediation
  early return, then `request_sync()`. An OSError from `ack` calls `enter_legacy('vt read failed')`.

- [ ] **Step 1: Write failing tests.** Drive them with `ctx = GLib.MainContext.default(); while ctx.iteration(False): pass` and a fake registry (a counting `poll`, `poll_vt`, and `next_deadline` returning a settable value).
  - `test_session_file_wakes_sync`: write a file into the sessions dir, iterate, `polls == 1`.
  - `test_burst_coalesces`: 1000 file creates in the udev dir, iterate, `polls <= 5`.
  - `test_self_write_converges`: a fake poll that rewrites one session file unchanged. That
    triggers via Task 1's skip, so a no-op leaves `polls <= 2` and `mode == 'event'`.
  - `test_feedback_loop_trips_aggregate`: a fake poll that always writes a new file. After
    `AGG_SECS + 1` s of iterating, `mode == 'legacy'`.
  - `test_spin_guard`: inject an always-readable source by `os.write`-ing to a pipe registered
    under the driver's guard as `'inotify'` without draining (use the guard's wrapper directly).
    Then `mode == 'legacy'` within 1 s.
  - `test_enter_legacy_idempotent`: call twice. Exactly one legacy timer id is held, the log
    line is printed once, and every event fd is closed (`os.fstat` raises EBADF).
  - `test_deadline_never_zero`: `next_deadline()` returns a time in the past every time. Over
    2 s, `polls <= 2 / 0.25 + 2`.
  - `test_essential_dir_replaced`: rmdir and recreate the sessions dir, iterate, the watch is
    re-added (a new file there wakes a sync), and `mode == 'event'`.
  - `test_no_sysfs_vt_starts_legacy`: `vt_path` is a tmp file, so `start() == 'legacy'`.
  - `test_storm_does_not_starve`: a background thread creates files nonstop for 1 s while a
    `GLib.timeout_add(10, ...)` marker fires. The marker fires at least 20 times.
  - `test_vt_ack_under_mediation`: give the driver a spy `VtNotify` (counts `ack()`) and a fake
    registry whose `poll_vt` returns early (mediation held). Call the VT callback directly:
    `acks == 1`, and the source stays installed.
  - `test_child_wakes_sync`: fork a child that exits, iterate, `polls >= 1`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement `EventDriver` and `poll_vt`/`changed` in the registry.**
- [ ] **Step 4: Run** `python3 tests/test_logind_events.py` and every `tests/test_logind_*.py`. Expected: PASS.
- [ ] **Step 5: Commit** `logind: EventDriver — event sources, coalesced sync, guards, legacy fallback (#644)`

### Task 4: Wire into `main()`, re-exec, comments

**Files:**
- Modify: `scripts/schema-logind.py`.
  - `main()` (~3608): replace `GLib.timeout_add(VT_POLL_MS, registry.poll)` with
    `driver = EventDriver(registry); mode = driver.start()`.
  - Log `login1-stub: event-driven (inotify+vt+child, reconcile 10 s)` or the legacy line.
  - Print the hourly counters from the reconcile callback.
  - Update the tick comments at ~825, 1011, 1754, 1786, 1903, 2112, 2176 and 2816.
  - Leave the re-exec path (`reexec`, `hup_handler` bare execv) with no fd closing.
- Mirror: copy the result to `distros/fedora-kde/scripts/schema-logind.py` and
  `distros/fedora-cinnamon/scripts/schema-logind.py`, but only if they are byte-identical to
  `scripts/` today (`diff -q` was clean 12-10). Otherwise stop and report.
- Test: `tests/test_logind_events.py`

- [ ] **Step 1: Write failing tests**
  - `test_main_uses_driver`: `'timeout_add(VT_POLL_MS, registry.poll)' not in main source`
    (`inspect.getsource(L.main)`) and `'EventDriver(registry)' in` it.
  - `test_exec_fds_cloexec`: after `driver.start()`, every watcher fd has
    `fcntl(fd, F_GETFD) & FD_CLOEXEC`.
  - `test_failed_exec_keeps_watches`: monkeypatch `os.execv` to raise OSError and call the
    bare-exec branch of the HUP path (extract it as `_exec_self()` if needed). Afterwards
    `driver.mode == 'event'` and a session-file write still wakes a sync.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement the wiring and the comment rewording.** Mirror the distro copies.
- [ ] **Step 4: Run** `make test` (or the Makefile python-suite target), plus `bash .github/ci-python-suite.sh`. Expected: all pass.
- [ ] **Step 5: Commit** `logind: run on EventDriver; 250 ms tick only as fallback (#644)`, then push and open a **draft** PR `Event-driven schema-logind (#644)` whose body links the spec and Charles's LOGIND-01..10.

### Task 5: Live verification on blakbox (HUP deploy)

Nothing gets committed here except the results, which go into the PR body.

- [ ] **Step 1:** Install the branch's script (`sudo install -m755 scripts/schema-logind.py <deployed path from services/schema-logind.svc>`), then `sudo kill -HUP $(pgrep -f schema-logind.py)`. Expected: the log shows the re-exec handoff and `event-driven`; the desktop survives.
- [ ] **Step 2:** VT check: Ctrl-Alt-F3 to a getty and back. `busctl get-property org.freedesktop.login1 /org/freedesktop/login1/seat/seat0 org.freedesktop.login1.Seat ActiveSession` follows. The uaccess ACL on `/dev/dri/card*` (`getfacl`) moves within about 100 ms by eye.
- [ ] **Step 3:** Hotplug: replug a USB webcam or audio device. `getfacl` shows the user ACL.
- [ ] **Step 4:** Measure 600 s idle, before (from a legacy run or the R5 numbers) and after:
  - voluntary + nonvoluntary ctxt from `/proc/PID/status`;
  - wakeups with `sudo perf stat -e sched:sched_wakeup --filter "pid == PID" -a sleep 600`, or `perf trace`;
  - CPU from `pidstat -u -p PID 60 10`;
  - the fd count;
  - the logind counters line.
  Expected: syncs ≈ 0.1/s and a flat fd count.
- [ ] **Step 5:** Overnight soak: sample `ls /proc/PID/fd | wc -l` and the counters hourly. Expected: flat, and `mode` still event.
- [ ] **Step 6:** DBox re-measure (stack ctxt/s, including 600 s) once the dev COPR build lands there. Record it in the PR, run one `/code-review`, mark the PR ready, and merge when checks are green.
