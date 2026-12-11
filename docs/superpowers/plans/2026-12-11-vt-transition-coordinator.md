# VT Transition Coordinator Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give schema-logind one owner per seat for every VT handoff (release, acquire, ACLs, device readiness, recovery, re-exec), so two users on one machine get the six spec invariants by construction and a two-UID VM matrix proves it.

**Architecture:** A per-seat `VTTransitionCoordinator` owns the single SIGUSR1/SIGUSR2 pair, the state machine (STABLE / RELEASING / SWITCH_PENDING / DEGRADED), generations, the watchdog and the active session. `SeatAuth` owns ordered, deadline-bounded ACL steps. `Obligations` holds security obligations (seat-bound, survive HUP) and gen-bound pending work. `Login1Session` keeps fds and exposes primitives that each return an `Outcome`; it no longer reacts to signals or VT changes. Re-exec carries a v2 handoff of all of it, blocks VT signals across `execv`, and refuses unsafe downgrades.

**Tech Stack:** Python 3, dbus-python, GLib main loop (`GLib.unix_signal_add`), `fcntl.ioctl`, `setfacl` (acl package), QEMU/KVM for the rig.

**Spec:** `docs/superpowers/specs/2026-12-11-vt-transition-coordinator-design.md` (rev 3). Read it before any task; this plan cites its sections by name and does not repeat them.

## Global Constraints

- Everything lives in `scripts/schema-logind.py` (the `distros/*/scripts/schema-logind.py` files are symlinks to it; never edit them separately).
- No new runtime dependencies. setfacl stays; no libacl binding.
- No new timers while STABLE with no recovery records (#644 idle cost). The existing `RECONCILE_S` safety net stays exactly as is.
- No new D-Bus API. Same login1 surface; evdev `ResumeDevice` carries a new fd.
- `KDSKBMODE=K_OFF` is never set.
- Kernel navigation always completes: every path that pauses ends in `VT_RELDISP(1)` within `VT_RELEASE_ACK_MS` (500 ms) + one ACL budget, or the watchdog's re-RELDISP.
- Fail closed for cross-user device authorization; fail open only for console navigation.
- Fault injection (`SCHEMA_LOGIND_FAULTS`) is honored only when that env var is set; production never sets it.
- Logging prefix stays `login1-stub:`. Comments: why-only, no docstrings on new code.
- One draft PR on `feat/vt-transition-coordinator`, commits in spec Rollout order. No blakbox deploy until Task 8 and Task 9's KDE check pass; Charles reviews the code before prod.

## Review Focus

1. **KWin calls `TakeDevice` again for a device it already holds after a resume** (it does on GPU re-add). Expected: the old fd is closed and any obligation naming it is resolved by that close, not left dangling. Test in Task 1.
2. **A session ends while it is the departing session in RELEASING.** Expected: the release still finishes with `VT_RELDISP(1)`, its obligations stay, and the coordinator returns to STABLE. Test in Task 4.
3. **The udev DB re-enumerates (hotplug, nvidia re-mknod) while an acl_revoke obligation names a node path that has gone away.** Expected: the obligation resolves (the node is gone), and a re-created node with the same path is granted only to the current owner. Test in Task 2.
4. **SIGHUP arrives during DEGRADED.** Expected: the re-exec goes ahead, and the new process starts DEGRADED-or-better from the kernel's state without granting anything blind. Test in Task 6.
5. **`Seat.SwitchTo` and the kernel's own chord both fire for one keypress** (the duplicate today's `_on_vt_release` guards against). Expected: one pause, no re-pause, one RELDISP. Test in Task 4.

---

### Task 1: Device primitives with outcomes, EVIOCREVOKE, verified-inactive TakeDevice

**Files:**
- Modify: `scripts/schema-logind.py` (constants near line 331–342; new module-level primitives after `vt_activate` ~line 1104; `Login1Session.__init__`, `_drm_master` ~1272, `TakeDevice` ~1721, `ReleaseDevice` ~1752)
- Create: `tests/test_logind_vtc.py` (new unit file, same harness style as `tests/test_logind_events.py`: module import via `importlib`, private dbus-daemon, `check()`, `TESTS` list, `main()`)

**Interfaces:**
- Produces:
  - `Outcome = collections.namedtuple('Outcome', 'ok errno')`; `OK = Outcome(True, 0)`
  - `EVIOCREVOKE = 0x40044591`, `DRM_IOCTL_AUTH_MAGIC = 0x40046402`, `INPUT_MAJOR = 13`
  - `fault(name: str) -> int` returns an errno to inject (0 = none). Reads the JSON object in the file named by `$SCHEMA_LOGIND_FAULTS` on every call (so the VM rig can flip it live); missing env/file/key → 0. Names: `SET_MASTER`, `DROP_MASTER`, `EVIOCREVOKE`, `REOPEN`, `RELDISP`, `FG` (→ fg read returns 0).
  - `drm_set_master(fd) -> Outcome`, `drm_drop_master(fd) -> Outcome`, `evdev_revoke(fd) -> Outcome`
  - `drm_is_master(fd) -> bool | None`: `AUTH_MAGIC(0)` → `EACCES` = False, success or `EINVAL` = True, anything else = None (uncertain = failed, R2-03)
  - `open_device(major, minor) -> tuple[int | None, Outcome]` (`/dev/char/M:m`, `O_RDWR|O_CLOEXEC|O_NONBLOCK`; fault `REOPEN` for evdev)
  - `Login1Session.devices: dict[(major, minor), int | None]`: `None` = revoked and closed, still taken, to be reopened at acquire
  - `Login1Session.isolation_failed: set[(major, minor)]`
  - `Login1Session.take_device_inactive(key) -> int`: opens, then verifies deactivation (DRM: `drm_drop_master` ok or `drm_is_master` is False; evdev: `evdev_revoke` ok); on failure closes the fd and raises `DBusException(name='org.freedesktop.login1.DeviceIsTaken')`
  - `TakeDevice` returns `(fd, inactive)` where `inactive` comes from `registry.coordinator.device_should_start_inactive(self)` (Task 4 supplies it; until then a module stub returning False keeps behaviour unchanged)

- [ ] **Step 1: Write the failing tests** in `tests/test_logind_vtc.py`:
  - `test_outcomes_report_errno`: with `L.fcntl.ioctl` patched to raise `OSError(EBUSY)`, `drm_set_master(fd)` == `Outcome(False, errno.EBUSY)`; patched to return, == `OK`.
  - `test_fault_file_injects`: write `{"SET_MASTER": "EBUSY"}` to a temp file, set `SCHEMA_LOGIND_FAULTS`, `drm_set_master` returns `ok=False, errno=EBUSY` without calling ioctl; unset env → `fault('SET_MASTER') == 0`.
  - `test_is_master_classification`: ioctl raising `EACCES` → False; returning → True; raising `EINVAL` → True; raising `EIO` → None.
  - `test_take_device_inactive_verified`: DRM key with drop ok → fd returned, `inactive=True`; DRM key with drop failing and `drm_is_master` None → `DeviceIsTaken` raised, fd closed (assert `os.fstat(fd)` raises `EBADF`).
  - `test_take_device_inactive_evdev_revoke_fails`: `EVIOCREVOKE` fault `EIO` → `DeviceIsTaken`, no fd leaked.
  - `test_retake_closes_old_fd` (Review Focus 1): TakeDevice twice for one key; the first fd is closed and `devices[key]` is the second.

- [ ] **Step 2: Run to verify they fail**
  Run: `python3 tests/test_logind_vtc.py`
  Expected: FAIL / `AttributeError: module 'schema_logind' has no attribute 'Outcome'`

- [ ] **Step 3: Implement** the primitives and `take_device_inactive` in `scripts/schema-logind.py`. Replace `_drm_master` callers with the outcome primitives (keep logging at the call sites, not inside the primitives). `fault()` maps a symbolic errno name with `getattr(errno, name)`.

- [ ] **Step 4: Run the new file and the existing suites**
  Run: `python3 tests/test_logind_vtc.py && python3 tests/test_logind_events.py && python3 tests/test_logind_uaccess.py`
  Expected: all PASS, `N/N passed` on each

- [ ] **Step 5: Commit**
  ```bash
  git add scripts/schema-logind.py tests/test_logind_vtc.py
  git commit -m "logind: device primitives return outcomes; EVIOCREVOKE; verified-inactive TakeDevice"
  ```

---

### Task 2: SeatAuth — revoke-before-grant, one deadline per step, recorded grants

**Files:**
- Modify: `scripts/schema-logind.py` (replace `apply_uaccess_acl` ~679; move the enumeration/fingerprint/retry state out of `SessionRegistry._reconcile_uaccess` ~2160 into `SeatAuth`; `_write_derived` stops calling `_reconcile_uaccess` with a chosen uid)
- Test: `tests/test_logind_vtc.py`; update `tests/test_logind_uaccess.py` callers of `apply_uaccess_acl` / `_reconcile_uaccess`

**Interfaces:**
- Consumes: `Outcome` (Task 1)
- Produces:
  - `ACL_STEP_BUDGET_S = 1.0`; `ACL_CHUNK = 64` nodes per setfacl call
  - `setfacl_batch(op: str, uid: int, nodes: list[str], deadline: float) -> list[str]` (failed nodes). `op` is `'grant'` (`-m u:N:rw`) or `'revoke'` (`-x u:N`). One call per chunk with `timeout=deadline - monotonic()`; on a nonzero rc, per-node calls inside the same remaining budget; budget exhausted → every unresolved node is failed. Deadline is `time.monotonic()` based.
  - `class SeatAuth(seat_id)`:
    - `nodes() -> list[str]` (the existing mtime-gated enumeration, `UACCESS_ENUM_GAP_S` kept)
    - `granted: dict[int, set[str]]` (uid → nodes whose grant landed, recorded per node as it lands, R2-04)
    - `revoke_uid(uid, deadline) -> list[str]` failed; each failed node → `obligations.add_acl_revoke(uid, node)`; each success removes the node from `granted[uid]`
    - `grant_uid(uid, deadline, withhold: set[str]) -> list[str]` failed (gen-bound pending work, not obligations)
    - `withheld_for(uid) -> set[str]`: nodes with an unresolved acl_revoke obligation for a different uid (invariant 2)
    - `hotplug(active_uid)`: fingerprint diff → grant only changed/new nodes to `active_uid` (never chooses the uid; `active_uid` None → nothing). Also resolves acl_revoke obligations whose node no longer exists.
  - `SessionRegistry.auth: dict[seat_id, SeatAuth]`, `SessionRegistry.obligations` (Task 3 fills the class; this task uses a minimal one with `add_acl_revoke(uid, node)` / `acl_revokes() -> set[(uid, node)]`)

- [ ] **Step 1: Write the failing tests** (setfacl faked by a script on `PATH` that logs argv and fails for nodes listed in `$FAKE_SETFACL_FAIL`, sleeps `$FAKE_SETFACL_SLEEP` per call):
  - `test_setfacl_batched`: 10 nodes, no failures → exactly one setfacl invocation with all 10 paths.
  - `test_setfacl_fallback_per_node`: one failing node in 10 → batch fails, per-node calls follow, `failed == [that node]`.
  - `test_setfacl_deadline_total` (case 27): 50 failing nodes, `FAKE_SETFACL_SLEEP=0.1`, budget 1.0 s → returns in < 1.3 s wall, every unfinished node in `failed`.
  - `test_revoke_failure_is_obligation`: revoke with one failing node → `obligations.acl_revokes() == {(1001, node)}`.
  - `test_grant_withholds_conflicting_node` (case 14): obligation (1001, n1) exists; `grant_uid(1002, …, withhold=auth.withheld_for(1002))` never passes n1 to setfacl.
  - `test_hotplug_never_chooses_uid`: `hotplug(None)` issues no grant.
  - `test_vanished_node_resolves_obligation` (Review Focus 3): obligation on a node path, unlink the node, `hotplug(1002)` → obligation gone; recreate the node → granted to 1002 only.

- [ ] **Step 2: Run to verify they fail**
  Run: `python3 tests/test_logind_vtc.py`
  Expected: FAIL, `no attribute 'SeatAuth'`

- [ ] **Step 3: Implement** `setfacl_batch` and `SeatAuth`; registry builds one `SeatAuth` per seat in `seats()`; `_write_derived` calls `auth.hotplug(coordinator-active uid or None)` instead of `_reconcile_uaccess`. Remove `apply_uaccess_acl`, `_grant_on_acquire`, `_reconcile_uaccess`, `_seat_uaccess_*` caches.

- [ ] **Step 4: Run**
  Run: `python3 tests/test_logind_vtc.py && python3 tests/test_logind_uaccess.py && python3 tests/test_logind_events.py`
  Expected: all PASS (uaccess tests updated to the new names, assertions unchanged in meaning)

- [ ] **Step 5: Commit**
  ```bash
  git add scripts/schema-logind.py tests/test_logind_vtc.py tests/test_logind_uaccess.py
  git commit -m "logind: SeatAuth — revoke before grant, one ACL deadline per step, recorded grants"
  ```

---

### Task 3: Obligations, pending work, and the recovery schedule

**Files:**
- Modify: `scripts/schema-logind.py` (new `Obligations` class near `SeatAuth`; `EventDriver._on_reconcile` ~2628 calls `registry.retry_recovery()`)
- Test: `tests/test_logind_vtc.py`

**Interfaces:**
- Consumes: `SeatAuth`, primitives (Tasks 1–2)
- Produces:
  - `class Obligations`:
    - security (seat-bound, never dropped on gen change or session end): `add_acl_revoke(uid, node)`, `add_evdev_revoke(sid, key, fd)`, `add_drop_master(sid, key, fd)`; `security() -> list[dict]`
    - pending work (gen-bound): `add_work(gen, kind, sid, key_or_node)` with kind in `{'grant', 'set_master', 'resume', 'reopen'}`; `drop_stale_work(gen)`, `drop_work_for(sid)`
    - `conflicts_device(sid, key, node) -> bool` (readiness gate condition 2: unresolved revoke of another uid on `node`, unrevoked evdev of another session on `key`, unconfirmed drop_master of another session on `key`)
    - `retry(registry) -> bool` (True while any record remains): retries each security obligation with its primitive; resolves on success, or when the named fd is gone (`os.fstat` → `EBADF`, or the session has ended *and* our copy was revoked/closed)
    - `to_json() -> list` / `from_json(list, fd_check) -> Obligations` (fd entries validated with `fd_matches_device`)
    - `empty() -> bool`
  - `FAST_RETRY_MS = 100`, `FAST_RETRY_WINDOW_S = 5.0`
  - `SessionRegistry.retry_recovery()`: called by a fast GLib timer while within the window, then only from `EventDriver._on_reconcile`; the fast timer is armed by `schedule_recovery()` and removed when `obligations.empty()`.

- [ ] **Step 1: Write the failing tests**
  - `test_obligation_survives_gen_and_session_end` (case 30): add acl_revoke, `drop_stale_work(gen+3)`, end the session → still in `security()`.
  - `test_work_dropped_on_gen`: add grant work at gen 4, `drop_stale_work(5)` → gone.
  - `test_evdev_obligation_resolved_by_close`: add evdev_revoke on fd, close that fd → `retry()` resolves it.
  - `test_recovery_after_fast_window` (case 26): fault `EVIOCREVOKE=EIO`; run the fast timer past `FAST_RETRY_WINDOW_S` (patch monotonic); clear the fault at "8 s"; one `_on_reconcile` call resolves it, and `schedule_recovery` left no GLib source behind afterwards.
  - `test_no_timer_when_clean`: with no records, `schedule_recovery()` arms nothing (count GLib sources by id before/after).
  - `test_obligations_json_roundtrip`: to_json → from_json with a valid and an invalid fd; the invalid one is kept as an fd-less acl/evdev record, never fstat'd as None.

- [ ] **Step 2: Run to verify they fail**
  Run: `python3 tests/test_logind_vtc.py`
  Expected: FAIL, `no attribute 'Obligations'`

- [ ] **Step 3: Implement** `Obligations`, `schedule_recovery`, `retry_recovery`, and the `_on_reconcile` hook.

- [ ] **Step 4: Run**
  Run: `python3 tests/test_logind_vtc.py && python3 tests/test_logind_events.py`
  Expected: all PASS; `test_deadline_never_zero` and the idle tests in events still pass (no new idle timer)

- [ ] **Step 5: Commit**
  ```bash
  git add scripts/schema-logind.py tests/test_logind_vtc.py
  git commit -m "logind: security obligations vs pending work, bounded recovery schedule"
  ```

---

### Task 4: The coordinator — one signal pair, states, generations, release, acquire, acks

**Files:**
- Modify: `scripts/schema-logind.py`: new `class VTTransitionCoordinator`; `main()` creates it per VT seat and arms the pair once; `SessionRegistry.active_session_for_seat` returns the coordinator's active; `PauseDeviceComplete` forwards to `coordinator.on_ack`; `sync()` calls `coordinator.on_session_removed(obj)` before `obj.shutdown()`. **Delete** `_on_vt_release`, `_on_vt_acquire`, `Login1Session.on_vt_changed`'s pause/resume, `before_resume`, `_arm_vt_signals`, `_disarm_vt_signals`, `release_timer`, `_release_ack_timeout`, and `poll()`'s mediated early return.
- Modify: `tests/test_logind_events.py`: delete `test_acquire_grants_acl_before_resume`, `test_background_acquire_touches_nothing`, `test_vt_signal_sources_released`, `test_unmediated_resume_grants_first`, `test_grant_uses_the_callers_foreground`; their guarantees move into `test_logind_vtc.py` as coordinator tests (below).
- Test: `tests/test_logind_vtc.py`

**Interfaces:**
- Consumes: Tasks 1–3
- Produces:
  - `class VTTransitionCoordinator(registry, seat_id)`, fields `state: str` (`'STABLE' | 'RELEASING' | 'SWITCH_PENDING' | 'DEGRADED'`), `gen: int`, `active: Login1Session | None`, `vt_owner: dict[int, str]` (vt → sid), `departing: Login1Session | None`
  - `arm_signals()` (once; GLib `PRIORITY_HIGH` sources for SIGUSR1/SIGUSR2, never removed)
  - `read_fg() -> int` (any mediated `vt_fd` via `foreground_vt`, else sysfs; `fault('FG')` → 0)
  - `on_release()`, `on_acquire()`, `on_fg_changed(vt: int)`, `on_ack(session, key)`, `on_session_removed(session)`, `owner_of(vt) -> Login1Session | None`
  - `release(departing)` and `acquire(fg)` implementing the spec's Release steps 1–6 and Acquire steps 1–5 exactly, in that order
  - `ready(session, key) -> bool`: the Device-readiness gate (spec section), all four conditions
  - `device_should_start_inactive(session) -> bool` (replaces Task 1's stub): True unless `session is self.active and state == 'STABLE'`
  - `is_stable() -> bool`
  - `Login1Session.pending_acks: set[(major, minor)]` stays, owned and cleared by the coordinator

- [ ] **Step 1: Write the failing tests** (two sessions on a private bus, uids faked by state files `UID=1001` / `UID=1002`, ioctls and setfacl recorded into one ordered `log` list; fg driven by patching `read_fg`):
  - `test_signal_pair_armed_once`: after construction + 3 TakeControl/ReleaseControl cycles, exactly 2 GLib sources for SIGUSR1/2 exist.
  - `test_release_order`: release of alice (fg VT2) logs `revoke(1001, all nodes)` before `DROP_MASTER`, then `EVIOCREVOKE`, then `PauseDevice('pause')`, then (after acks) `RELDISP(1)`; evdev entry becomes `None`.
  - `test_acquire_order` (case 1): bob on VT3 → `grant(1002)` < `RELDISP(ACKACQ)` < `SET_MASTER` < `ResumeDevice(drm)` < reopen evdev < `ResumeDevice(evdev, new fd)` < `Active=True`.
  - `test_background_acquire_noop` (case 4): SIGUSR2 while fg is a VT alice doesn't own → alice gets no ack, master, resume or active.
  - `test_ack_timeout` (case 2): no acks → `RELDISP(1)` at 500 ms ± 50.
  - `test_late_ack_dropped` (case 3): ack after STABLE → logged, state unchanged.
  - `test_late_ack_next_release` (case 23): ack left from release N arrives in release N+1 → accepted; revoke and DROP_MASTER still precede it in `log`.
  - `test_rapid_switch` (case 9): SIGUSR1 in SWITCH_PENDING → `RELDISP(1)` at once, nobody resumed for the skipped VT.
  - `test_duplicate_release_once` (Review Focus 5): two SIGUSR1 in RELEASING → one pause, one RELDISP.
  - `test_departing_ends_mid_release` (Review Focus 2): `on_session_removed(departing)` in RELEASING → RELDISP(1) issued, obligations kept, STABLE.
  - `test_same_uid_churn_bounded` (case 11): alice VT2 → alice VT4 → revoke+grant of 1001 happen (accepted churn) and nothing else; with no switch, 100 syncs issue zero setfacl calls.
  - `test_grant_failure_recovers` (case 5): setfacl fails bob's grant on the card node → card not resumed, `grant` work recorded; heal → `retry_recovery()` grants then resumes.
  - `test_set_master_failure_withholds` (case 19): fault `SET_MASTER=EBUSY` → no DRM `ResumeDevice`, `set_master` work recorded, session still `Active=True`; clear fault, `retry_recovery()` → resumed.
  - `test_drop_master_failure_obligation` (case 18): fault `DROP_MASTER` → obligation recorded; incoming DRM device fails the readiness gate until retry succeeds.
  - `test_evdev_revoke_failure_blocks` (cases 15, 31): fault `EVIOCREVOKE` → `isolation_failed` marked, fd kept open, incoming session's evdev on that key not resumed.
  - `test_active_session_is_coordinators`: `registry.active_session_for_seat('seat0')` == coordinator's active across a switch.

- [ ] **Step 2: Run to verify they fail**
  Run: `python3 tests/test_logind_vtc.py`
  Expected: FAIL, `no attribute 'VTTransitionCoordinator'`

- [ ] **Step 3: Implement** the coordinator and the wiring; delete the per-session signal code listed under Files.

- [ ] **Step 4: Run every logind suite**
  Run: `for t in tests/test_logind_*.py; do [ "$t" = tests/test_logind_vt.py ] && continue; python3 "$t" || echo "FAIL $t"; done`
  Expected: no `FAIL` lines

- [ ] **Step 5: Commit**
  ```bash
  git add scripts/schema-logind.py tests/test_logind_vtc.py tests/test_logind_events.py
  git commit -m "logind: VTTransitionCoordinator owns release, acquire and the active session"
  ```

---

### Task 5: Ownership transfer, unmediated changes, revalidation, watchdog, DEGRADED

**Files:**
- Modify: `scripts/schema-logind.py` (coordinator; `TakeControl` → `coordinator.on_take_control(self)`; `EventDriver._on_vt` / `poll()` → `coordinator.on_fg_changed`)
- Modify: `tests/test_logind_vt.py` (it drives the active-VT file: update expectations to the coordinator's release/acquire signals)
- Test: `tests/test_logind_vtc.py`

**Interfaces:**
- Consumes: Task 4
- Produces:
  - `on_take_control(session)`: records `vt_owner[fg] = session.sid` only when `session.vtnr == read_fg()`; a different previous owner on that VT gets the full release steps (spec "VT ownership when sessions share a VT")
  - `VT_WATCHDOG_MS = 2500` (ack deadline + 2 s), `DEGRADED_BACKOFF_MS = (250, 500, 1000, 2000, 5000)`
  - `watchdog()` per the spec's Transition watchdog bullet, including DEGRADED (no grants, no active, obligations kept, loud log, backoff retry, safety-net tick retries too)
  - `revalidate(expected_vt) -> bool`, called at the four acquire boundaries (before grant, after grant, before SET_MASTER/ResumeDevice, before publishing active); on False the acquire is abandoned, its recorded partial steps (`acquired: list` of what landed) become release input, and acquire re-runs for the new fg

- [ ] **Step 1: Write the failing tests**
  - `test_takecontrol_transfer`: greeter (uid 990) owns VT1; user session TakeControl on VT1 → greeter released (pause, evdev revoke, ACL revoke since uid differs), user owns VT1.
  - `test_two_uids_no_transfer_zero_active`: two candidates of different uids on one VT with no recorded owner → `active is None`, no grants.
  - `test_unmediated_ordering` (case 7): fg 2 → 5 via `on_fg_changed` with no signals → alice release steps complete before any grant for VT5's owner.
  - `test_unknown_fg` (case 8): fault `FG` → no grant, no new active; an already-active mediated owner stays active.
  - `test_alice_two_vts_bob` (case 13): alice VT2+VT4, bob VT3; VT2 → VT3 → 1001 revoked on all nodes before 1002 granted; VT3 → VT4 → 1002 revoked before 1001 granted.
  - `test_fg_moves_during_acl` (cases 21, 32): fake setfacl changes fg mid-grant → acquire abandoned; the incoming uid's landed grants are revoked by the next transition; no ResumeDevice for the stale session.
  - `test_watchdog_stuck_pending` (case 22): SWITCH_PENDING, no SIGUSR2, fg readable → watchdog acquires fg, STABLE within `VT_WATCHDOG_MS` + 100.
  - `test_watchdog_degraded` (case 33): faults `FG` and `RELDISP` → DEGRADED, zero grants, `is_stable()` False; clear faults → next backoff tick recovers to STABLE.
  - `test_drm_hotplug_mid_transition` (case 12): udev DB mtime bump + new card node during RELEASING → node not granted to anyone until acquire; then granted to the incoming uid only.

- [ ] **Step 2: Run to verify they fail**
  Run: `python3 tests/test_logind_vtc.py`
  Expected: the new tests FAIL

- [ ] **Step 3: Implement** ownership transfer, the unmediated path, revalidation with partial-acquisition cleanup, watchdog and DEGRADED.

- [ ] **Step 4: Run**
  Run: `for t in tests/test_logind_*.py; do python3 "$t" || echo "FAIL $t"; done` (`test_logind_vt.py` included: it runs unprivileged against `/dev/null`)
  Expected: no `FAIL` lines

- [ ] **Step 5: Commit**
  ```bash
  git add scripts/schema-logind.py tests/test_logind_vtc.py tests/test_logind_vt.py
  git commit -m "logind: coordinator ownership transfer, revalidation, watchdog and DEGRADED"
  ```

---

### Task 6: Re-exec — signal mask across exec, v2 handoff, downgrade refusal

**Files:**
- Modify: `scripts/schema-logind.py` (`Login1Session.reexec` ~1203 → `reexec_registry(registry)`; `_reexec_via` ~4137 and `_exec_self` call it; `load_handoff` and `sync(handoff=…)` adopt v2; `main()` signal-mask ordering; `HANDOFF_VERSIONS` line near `HANDOFF_ENV` ~738)
- Test: `tests/test_logind_vtc.py`; `tests/test_logind_events.py` (`test_failed_bare_hup_survives`, `test_failed_exec_keeps_watches` keep passing)

**Interfaces:**
- Consumes: Tasks 1–5
- Produces:
  - Exact line, parseable without import: `HANDOFF_VERSIONS = {1, 2}`; `target_handoff_versions(path) -> set[int] | None` (regex `^HANDOFF_VERSIONS = \{([0-9, ]+)\}$` over the target file; None = an older build without the line)
  - `handoff_blob(registry) -> dict`: `{'v': 2, 'sessions': [...], 'coordinator': {'vt_owner', 'active', 'gen', 'state'}, 'obligations': Obligations.to_json()}` plus the legacy top-level fields (`sid, vtnr, active, locked_hint, idle_hint, idle_since, controller, devices, vt_fd`) for the mediating session only, with only real-fd devices (legacy-safe: no `null`)
  - `legacy_safe(registry) -> tuple[bool, str]` per spec "Downgrade is refused when unsafe"
  - `reexec_registry(registry) -> None`: defers while `not coordinator.is_stable()` except DEGRADED (bounded by the watchdog); checks the target; blocks SIGUSR1/SIGUSR2 with `signal.pthread_sigmask(SIG_BLOCK)`; checks `vt_signal_unblocked_threads()`; for a target with `None` versions, unblocks before exec; restores mask on exec failure
  - `vt_signal_unblocked_threads() -> list[int]`: tids from `/proc/self/task/*/status` whose `SigBlk` lacks the SIGUSR1/SIGUSR2 bits
  - Startup order in `main()`: block SIGUSR1/2 first thing (before any `threading.Thread`, so every helper thread inherits the block), build registry, adopt handoff, create coordinators, `arm_signals()`, reconcile from `read_fg()`, then unblock in the main thread only

- [ ] **Step 1: Write the failing tests**
  - `test_helper_threads_block_vt_signals`: run `main()`'s setup path in a subprocess up to the loop (env hook `SCHEMA_LOGIND_TEST_STOP_BEFORE_LOOP=1` that prints `vt_signal_unblocked_threads()` and exits) → only the main tid listed.
  - `test_signal_during_exec` (case 24): subprocess logind with a mediated fake session (`/dev/null` vt_fd, ioctls faulted ok), send SIGHUP then SIGUSR1 immediately; new process alive (pid unchanged), log shows the release handled after re-arm.
  - `test_v2_roundtrip_all_sessions` (case 10, 34): two sessions with devices (one evdev `None`), an obligation, `vt_owner`; `handoff_blob` → JSON → adopt in a fresh registry → same devices, `None` preserved, obligation present, `active` same.
  - `test_legacy_fields_safe`: blob from two sessions with a `None` device → top-level `devices` has no `null` and names only the mediating session; feed the top-level-only dict to the v1 adopt path → no exception.
  - `test_downgrade_refused` (case 25): target file without `HANDOFF_VERSIONS`, state with two sessions → `reexec_registry` does not exec (patch `os.execv` to record) and logs the reason; mask restored.
  - `test_downgrade_legacy_safe_ok` (case 29 unit half): one session, no `None`, no obligations → exec called, and SIGUSR1/2 unblocked before it.
  - `test_reexec_deferred_mid_transition`: RELEASING → no exec; STABLE → exec. DEGRADED → exec (Review Focus 4), and the adopted state starts in DEGRADED or STABLE per `read_fg()`, with no grants until fg is readable.

- [ ] **Step 2: Run to verify they fail**
  Run: `python3 tests/test_logind_vtc.py`
  Expected: new tests FAIL

- [ ] **Step 3: Implement.** If `vt_signal_unblocked_threads()` ever lists a thread we didn't create (dbus/GLib internals), do not paper over it: log it, add a test that pins the observed behaviour, and note it in the PR description for Charles (spec: "the design adjusts rather than assuming").

- [ ] **Step 4: Run**
  Run: `for t in tests/test_logind_*.py; do python3 "$t" || echo "FAIL $t"; done`
  Expected: no `FAIL` lines

- [ ] **Step 5: Commit**
  ```bash
  git add scripts/schema-logind.py tests/test_logind_vtc.py
  git commit -m "logind: v2 handoff, VT signals blocked across exec, unsafe downgrade refused"
  ```

---

### Task 7: Model-based invariant test

**Files:**
- Create: `tests/test_logind_vtc_model.py` (runs in CI via `.github/ci-python-suite.sh`'s `tests/test_*.py` glob)

**Interfaces:**
- Consumes: the coordinator, primitives (monkeypatched), `handoff_blob` / adopt
- Produces: `FakeKernel` (fg VT, pending release flag, per-card master holder by open file description, per-fd and per-dup evdev revoked flags, ACL table `{node: set(uid)}`), installed by patching `L.fcntl.ioctl`, `L.open_device`, `L.setfacl_batch`, `L.read_active_vt`

- [ ] **Step 1: Write the generator and invariant checks.** Events: `chvt(n)`, `sigusr1`, `sigusr2`, `ack(sid,key)`, `late_ack`, `tick(ms)` (advances a fake monotonic and runs due GLib-equivalent callbacks via a fake timer queue), `fail(name)` / `heal(name)`, `take_control(sid)`, `take_device(sid,key)`, `remove_session(sid)`, `hup` (blob → fresh registry → adopt). 2–3 sessions over uids 1001/1002. After every event assert:
  1. ≤1 active per seat and it owns `fg`;
  2. no uid holds an ACL on a node while another uid's acl_revoke obligation on it is open;
  3. every paused session's evdev fds and dups read `ENODEV` in FakeKernel, or the key is in `isolation_failed`;
  4. no ResumeDevice was emitted for a device whose gate was closed at that moment;
  5. when not STABLE, a watchdog deadline exists; when STABLE with no records, zero timers;
  6. after `hup`, ownership, devices and obligations equal the pre-hup state.
  Seeds `range(200)`, 60 events each in CI; `VTC_MODEL_RUNS=N` for a longer run. On failure print the seed and the event list.

- [ ] **Step 2: Run**
  Run: `python3 tests/test_logind_vtc_model.py`
  Expected: `200/200 seeds passed`. Any failure is a real bug: fix it in the owning code with a regression unit test in `test_logind_vtc.py`, not in the model.

- [ ] **Step 3: Long run**
  Run: `VTC_MODEL_RUNS=20000 python3 tests/test_logind_vtc_model.py`
  Expected: all pass

- [ ] **Step 4: Commit**
  ```bash
  git add tests/test_logind_vtc_model.py
  git commit -m "tests: model-based invariant check for the VT coordinator"
  ```

---

### Task 8: Two-UID VM rig and the 34-case matrix

**Files:**
- Create: `tests/vt-handoff/vtc-compositor.py` (generalises `fake-compositor.py`: args `--session PATH --card 226:N --evdev 13:N --acks ack|withhold|late=MS --out FILE`; does TakeControl + TakeDevice for both; records Pause/Resume as JSONL; on pause, reads its evdev fd **and a dup** and records the errno)
- Create: `tests/vt-handoff/matrix.sh` (guest side: creates `alice`/`bob`, writes `/run/systemd/sessions/N` state files with per-session `VTNR=`, starts the branch logind from the 9p share with `SCHEMA_LOGIND_FAULTS=/run/vtc-faults.json`, puts a `setfacl` wrapper first on logind's `PATH` that fails nodes listed in `/run/vtc-setfacl-fail`, runs `cases/*.sh`, writes `/mnt/out/results.tsv` as `case<TAB>PASS|FAIL<TAB>detail`)
- Create: `tests/vt-handoff/cases/NN-name.sh`, one per case 1–34 from the spec's Testing section (numbering identical), sharing `tests/vt-handoff/lib.sh` (`chvt_wait`, `master_holder` via `probe-master.py`, `acl_of NODE`, `compositor_events NAME`, `fault NAME ERRNO`, `heal`)
- Create: `tests/vt-handoff/run-matrix.sh` (host side: `ISO=… ./run-matrix.sh`; boots via `scripts/vmtest-gui.sh boot "$ISO"` with the repo staged into the 9p share, starts `matrix.sh` the same way `stage.sh` was started, waits for `/mnt/out/results.tsv` with a timeout, prints it, exits nonzero on any FAIL)
- Keep: `stage.sh`, `switch.sh`, `probe-master.py`, `fake-compositor.py` (the existing HUP/restart repro)

**Interfaces:**
- Consumes: `SCHEMA_LOGIND_FAULTS` names (Task 1), logind log lines `login1-stub:` for state assertions where kernel probes can't see state (DEGRADED, refused re-exec)

- [ ] **Step 1: Build the rig and cases 1, 4, 11** first (the happy path, background acquire, same-uid). Run: `ISO=<latest schema netinst ISO> tests/vt-handoff/run-matrix.sh` → those three PASS.
- [ ] **Step 2: Add the remaining cases 2–34.** Case 17 asserts the stated limit (an independently opened evdev fd keeps reading) and is reported as `PASS (documented limit)`. Case 25 additionally runs 5 more switches each way after the refusal. Case 29 boots the downgrade path with `git show 256bdba:scripts/schema-logind.py` as the target and then switches VTs 5 times.
- [ ] **Step 3: Run the full matrix**
  Run: `ISO=… tests/vt-handoff/run-matrix.sh`
  Expected: `34/34 PASS`, output saved to `tests/vt-handoff/last-results.tsv` (not committed; paste into the PR body)
- [ ] **Step 4: Commit**
  ```bash
  git add tests/vt-handoff/
  git commit -m "tests: two-UID VM rig and the 34-case VT coordinator matrix"
  ```

---

### Task 9: Real-KDE check, README, PR, deploy gate

**Files:**
- Modify: `README.md` (Known limitations: the multi-user sentence)

- [ ] **Step 1: Real two-user KDE check** in the ISO VM: add a second real user, log both into Plasma on two VTs, 12 switches each way; each desktop returns; with bob in front, alice's session gets no input (type into a text field on bob's desktop, then confirm alice's field is empty). Record results in the PR body.
- [ ] **Step 2: README** — only after Task 8 is 34/34 and Step 1 passes: reword the multi-user sentence to "tested with two users (34-case suite)", state invariant 3's limit (a device a user opened on their own while holding the ACL isn't revoked; systemd-logind has the same limit), keep "not independently audited".
- [ ] **Step 3: Draft PR** with the matrix table and KDE results; run `/code-review` and `/security-review`; fix findings; all checks green on the head commit.
- [ ] **Step 4: Charles reviews the implementation** (his condition). Send nothing yourself; draft the note for Jonathan.
- [ ] **Step 5: blakbox deploy** (only after Step 4 and with Jonathan present): `sudo cp -p /usr/local/bin/schema-logind.py /usr/local/bin/schema-logind.py.bak-256bdba`, install the merged file, `sudo kill -HUP $(pgrep -f schema-logind.py)`; confirm pid unchanged and `adopted handoff` in the log; tty3 cycle check; Jonathan watches the F1 return; idle context-switch re-measure against #644's numbers (no regression).
- [ ] **Step 6: Commit README** (before merge)
  ```bash
  git add README.md
  git commit -m "README: multi-user VT handoff tested with two users (34-case suite)"
  ```
