# VT transition coordinator — design

2026-12-11 (rev 3: Charles's VTC-01..13 + R2-01..07; **approved for implementation** by Charles, pending Jonathan) · schema-logind (`scripts/schema-logind.py`) · follows Charles's 12-11 review of `c3eb048` (VT-01..05) and #670

## Why

The README's Known limitations section says schema-logind "models multiple concurrent sessions and seats … enough for a Wayland compositor to take KMS and hand it back on a VT switch … and for `uaccess` device ACLs to follow the active session." Jonathan runs one user per machine, but other people share machines, and until #670 that sentence was false with two graphical logins (VT-01: a background session could take DRM master, resume and go active on someone else's switch). #670 closed the holes we know about. This work makes the claim true by construction and proves it with two real users, so it stays true as the code changes.

Root cause, per Charles: two state machines run independently — kernel VT/DRM ownership (per-session signal handlers) and seat ACL ownership (the registry's reconcile loop). Each fix so far has patched one interleaving. The fix is one owner for the whole handoff.

## Invariants (the guarantees, each one an assertion in the tests)

1. **Unique ownership.** At most one active session per VT-backed seat, and it is a session on the foreground VT. Zero is valid.
2. **Authorization isolation.** No user is granted a seat device node while a different user's managed grant on that node is unresolved (a failed revoke). Fail closed for cross-user device authorization; fail open only for console navigation (the kernel VT switch always completes).
3. **Managed input revocation.** A paused session's logind-managed evdev clients (the fds logind opened and every dup of them) are revoked with `EVIOCREVOKE`. If the revoke fails, isolation is recorded as *not* established. Limit, stated plainly: this can't revoke a device a user opened independently while they held the ACL. systemd-logind has the same limit. ACL revocation only stops *new* opens.
4. **Verified device readiness.** `ResumeDevice` is sent only for a device whose required steps all succeeded (ACL on its node, `SET_MASTER` for DRM, a fresh open for evdev). Three separate facts per session: *foreground* (its VT is in front), *authorized* (its grants landed), *device-ready* (per device). A foreground session can be degraded, but it is never reported as resumed when it isn't.
5. **Bounded transitions.** Every transient state has a deadline and a defined recovery. No timer runs while stable (#644's idle cost is kept).
6. **Recoverable lifecycle.** HUP re-exec keeps ownership and device state, and a VT signal arriving across `execv` is never lost or fatal. A live downgrade that would lose state is refused, not attempted.

Plus: same user, nothing changed → no ACL churn. Charles's 12 acceptance tests + his 15 supplemental + ours pass on a two-UID VM rig before blakbox. The work stays one focused PR with no other features.

## Non-goals

- Seats without VTs / real multiseat (seat1+). Today's seat model stays; the coordinator is per seat but only seat0 has VTs.
- `KDSKBMODE=K_OFF` — still deliberately not set (README explains why).
- New D-Bus API. Compositors see the same login1 surface; `ResumeDevice` for evdev now carries a new fd, which is what the spec and KWin already expect.
- Performance work. Idle cost must stay where #644 left it (no new timers while stable).
- An outside security audit. The README's first limitation stays as written.

## Anti-goals (a failure even if every test passes)

- The desktop on blakbox comes back slower or less reliably on F1 than it does now (5/5 instant after #668/#670).
- Any path that can leave the screen black with no automatic retry (including after the fast-retry window).
- Losing the HUP re-exec handoff (pid kept, devices and mediation adopted).
- A design that only works because the rig has one compositor per user — real KWin + KWin must work too.

## Constraints

- Python, dbus-python, GLib main loop; same file. No new runtime dependencies (setfacl stays; no libacl binding).
- Session-holding daemons are never restarted live: deploy is `kill -HUP` re-exec. Re-exec must stay safe mid-transition.
- Kernel facts the design rests on:
  - All mediated VTs belong to one process (us), so SIGUSR1/SIGUSR2 don't say which VT. During a release the kernel still reports the departing VT as foreground (`VT_GETSTATE`); at acquire it reports the new one. The coordinator resolves identity from that, never from the signal.
  - The kernel holds a switch until `VT_RELDISP(1)`; `VT_RELDISP(VT_ACKACQ)` on acquire is an ack only and does not block. A second chvt while a release is pending re-signals SIGUSR1 with a new target.
  - GLib can coalesce repeated signals; the coordinator reconciles against observed foreground, not signal count.
  - Unmediated VT changes (text ttys, failed VT_PROCESS) arrive only through the `tty0/active` watch.
- `PauseDeviceComplete(major, minor)` carries no cookie, so an ack cannot be tied to a generation on the wire (see Acks).

## Approaches considered

- **A. Full coordinator** (chosen by Jonathan): one daemon-wide signal pair and one per-seat `VTTransitionCoordinator` that owns the transition and the active choice; sessions keep fds but stop deciding.
- **B. Thin dispatcher**: one signal pair routing to the involved session, plus revoke-before-grant and bounded setfacl, keeping per-session release logic. Half the work, but stale acks and rapid multi-switch sequences still ride per-session timers — the class Charles is pointing at.
- **C. Patch each finding in place**: done for VT-01/03/04 in #670; leaves the two loops independent, the root cause.

## Design

### Ownership

- `VTTransitionCoordinator` (one per seat with VTs) owns the single SIGUSR1/SIGUSR2 source pair, the transition state and generation counter, the transition watchdog, the authoritative active session, recovery records, and the ordered ACL steps.
- The pair is armed once at daemon start and never removed. With no VT in `VT_PROCESS` the kernel sends neither signal. This replaces `_arm_vt_signals` / `_disarm_vt_signals` and the #669 bookkeeping.
- `Login1Session` keeps its devices, `vt_fd`, controller and the device primitives. **Every primitive returns an outcome** (ok / failed + errno): drop/set master, `EVIOCREVOKE`, reopen evdev. No primitive only logs. The session doesn't react to signals or VT changes itself.
- `active_session_for_seat` returns the coordinator's active session. `_reconcile_uaccess` keeps handling hotplug and re-mknod for the active uid but never chooses the uid, and doesn't run its own revoke or grant while a transition is in flight.

### VT ownership when sessions share a VT (VTC-08)

Ownership of a VT is explicit, not inferred: the session whose controller most recently called `TakeControl` while that VT was in front owns it. Typical case: the user session's KWin after the SDDM greeter. That `TakeControl` is a transfer, and the previous owner on that VT is deactivated with the full release steps (pause, revoke evdev, revoke ACL if the uid differs). Before any `TakeControl` on that VT (a tty login), the only session on it owns it. Two candidate sessions of different uids with no recorded transfer (for example after a re-exec of an old blob): **zero active** (valid by invariant 1) until a `TakeControl` or a switch settles it, never "newest wins". The owner is carried in the handoff.

### States (per seat)

```
STABLE(active=sid|None)
  └─ SIGUSR1, departing = owner of fg VT, mediated ─▶ RELEASING(gen, departing)
RELEASING
  ├─ all acks | ack deadline ─▶ VT_RELDISP(1) ─▶ SWITCH_PENDING(gen)
  └─ SIGUSR1 again (re-targeted chvt) ─▶ stay; no re-pause
SWITCH_PENDING
  ├─ SIGUSR2 | tty0/active change ─▶ acquire(incoming = owner of fg VT) ─▶ STABLE
  ├─ SIGUSR1 (rapid VT2→VT3→VT4: VT3 never resumed) ─▶ VT_RELDISP(1) at once, stay
  └─ watchdog ─▶ reconcile against the read fg ─▶ STABLE
STABLE, unmediated fg change ─▶ release steps for the old owner ─▶ acquire ─▶ STABLE
```

- `gen` increments on each release and each acquire. Timers, retries and deferred work capture `gen` and do nothing once it has moved on.
- **Transition watchdog (VTC-06, R2-05).** Armed on entry to RELEASING and SWITCH_PENDING, cancelled on STABLE. On expiry (about 2 s past the ack deadline), read the fg VT. If the kernel still waits on our release, `VT_RELDISP(1)` again. If fg is readable, acquire whatever is in front (or nobody) and go STABLE. If **neither** works (fg unreadable and RELDISP failing): enter **DEGRADED**, where no new grants are made, no session is made active, obligations are kept, and it's logged loudly. The watchdog keeps retrying on a backoff, and the safety-net tick retries too. DEGRADED is never reported as STABLE. Re-exec is allowed from DEGRADED (it can't wait on a recovery that might never come), and the new process starts its reconcile from the kernel's state.
- **Unknown fg** (`VT_GETSTATE` and sysfs both unreadable): never grant, and never make a session active by guess. A mediated session that already owns the seat keeps it (#670 rule). The watchdog or the `tty0/active` watch retries the read.

### Release (SIGUSR1 or the old owner leaving on an unmediated change)

The destination is unknown at release: the kernel doesn't name it, and a departing user's other session says nothing about who is coming (VTC-04: Alice VT1 + Alice VT2 + Bob VT3). So release is conservative:

1. Departing = the mediated owner of the fg VT. None found (stale signal): `VT_RELDISP(1)` on any mediated fd mid-release, so the kernel is never left waiting.
2. `_set_active(False)`.
3. Revoke the departing uid's ACL on **every** seat node (bounded, below), *before* dropping master. Once master is dropped, the kernel makes the next opener of the card master (`drm_master_open`), and the ACL is what keeps the departing user's other processes out. A same-user switch then re-grants at acquire. That churn is the accepted price, because isolation wins over zero churn when the destination is unknown. Failed nodes go into the seat's **unresolved-revoke set** with a recovery record.
4. Drop DRM master (outcome kept: a failure means this compositor may still be master; recorded, and the incoming `SET_MASTER` will fail and recover by itself), `EVIOCREVOKE` each evdev fd (failure → that device recorded *isolation not established*; the fd is kept open so a retry has something to revoke, never closed and forgotten), then emit `PauseDevice('pause')`. Revoked evdev fds are closed, and the device stays recorded as taken (fd `None`) for reopening.
5. Wait for acks or `VT_RELEASE_ACK_MS` (500 ms). The security steps (3, 4) are already done, so an ack only gates timing (VTC-09).
6. `VT_RELDISP(1)`, SWITCH_PENDING.

### Acquire

1. Incoming = the owner of the fg VT, or None (bare getty: no active session, no grant).
2. **Revalidate** the fg VT; if it moved, abandon and re-run acquire for the new fg (VTC-07). The same check runs again after the grant (setfacl takes real time) and again right before `SET_MASTER` / `ResumeDevice` and before publishing active. A stale acquisition is dropped at the first boundary that sees the change.
3. Retry outstanding obligations. Grant the incoming uid on every seat node **except nodes with an unresolved conflicting obligation** (invariant 2). Those stay withheld until it's resolved. Each grant is recorded as it lands (R2-04). Devices then pass the readiness gate above.
4. Mediated incoming: `VT_RELDISP(VT_ACKACQ)`. Then per device: DRM → node granted and `SET_MASTER` ok → `ResumeDevice` (held fd); evdev → node granted and fresh open ok → `ResumeDevice` (new fd); otherwise the device stays paused with a recovery record. Unmediated incoming with devices: same steps, no ACKACQ.
5. `_set_active(True)` (foreground and owned, even if degraded), seat `ActiveSession`, derived files, STABLE.

### Recovery: work vs obligations (VT-02, VTC-05, VTC-13, R2-01, R2-04)

**Cancel obsolete intentions, never unresolved obligations.**

- **Pending work** (gen-bound, dropped when ownership moves or the session ends): failed incoming grant, failed `SET_MASTER`, withheld `ResumeDevice`, failed incoming evdev reopen.
- **Security obligations** (seat-bound, kept until *verified* resolved, surviving generations, session end and HUP, carried in the handoff): failed outgoing ACL revoke (uid, node), failed `EVIOCREVOKE` (fd kept open so it can be retried), failed outgoing `DROP_MASTER`. A logout doesn't discharge one: the fds that user received may still be open. An obligation is resolved by a successful retry, or when the fd it names is gone (closed by us, and for a session-held fd: session ended *and* `EVIOCREVOKE`/close confirmed on our copy).
- **Partial acquisition (R2-04):** each successful step of an acquire (grant, `SET_MASTER`, reopen, resume) is recorded the moment it happens. If revalidation abandons the acquire, what already succeeded becomes the next transition's release input: the granted uid's ACLs join the revoke set, master is dropped, reopened evdev fds are revoked. Nothing granted for a stale acquire is left behind untracked.
- Retry: fast (about 100 ms backoff) for ~5 s, then on the existing `RECONCILE_S` safety-net tick for as long as any work or obligation exists. The existing 10 s safety net stays exactly as it is; this only adds recovery work to it while records exist.

### Device-readiness gate (R2-02)

`ResumeDevice` for a device is sent only when all of these hold:
1. The session is the verified foreground owner (just revalidated).
2. No security obligation conflicts on that device: no unresolved revoke of another uid on its node, no unrevoked managed evdev client of another session on it, no outgoing master not confirmed dropped (DRM).
3. The incoming grant on its node succeeded.
4. Its device step succeeded (`SET_MASTER` / fresh open).

Otherwise the device stays paused with pending work, and is resumed when the gate opens.

### TakeDevice from a session not active (VTC-03)

The login1 API must return an fd from `TakeDevice` (KWin uses it immediately), so a deferred open isn't possible. For a session that isn't the active owner, or while a transition is in flight: open the node, then **verify** deactivation. DRM: `DROP_MASTER` succeeded, or `DRM_IOCTL_AUTH_MAGIC(0)` failed with exactly `EACCES` (libdrm `drmIsMaster`'s own test: the ioctl is master-only, so `EACCES` = not master, `EINVAL` = master; any other errno = uncertain). Evdev: `EVIOCREVOKE` succeeded. Uncertain = failed (R2-03). Only then return it with `inactive=True`, to be resumed at that session's acquire. If verification fails, close the fd and raise `org.freedesktop.login1.DeviceIsTaken`-style failure. A live device is never handed over as inactive.

### Bounded setfacl (VTC-12)

- Each ACL step has **one absolute monotonic deadline** (about 1 s). Every subprocess gets only the time that's left. A batched call per uid (`setfacl -x u:N node…`, `setfacl -m u:M:rw node…`, chunked well under `ARG_MAX`); on failure, per-node calls within the same remaining budget. Budget exhausted → every unresolved node counts as failed (recovery record).
- Kernel navigation never waits on this beyond the one budget per step.

### Acks

Accepted only while the session is RELEASING, for devices in that gen's pending set. Outside RELEASING: logged and dropped. Known limit: `PauseDeviceComplete` carries no cookie, so an ack left over from a timed-out release N, arriving during release N+1 of the same device, is accepted as N+1's. That is harmless to the invariants, because steps 3–4 precede any ack wait. The behavioural cost is that the compositor loses its preparation time for that one switch. It's tested exactly (VTC-09).

### Re-exec (VTC-10, VTC-11)

- Deferred while not STABLE, and bounded by the watchdog.
- **Signals across exec (VTC-11, R2-07):** block SIGUSR1/SIGUSR2 right before `execv`. The mask survives exec and a pending signal stays queued. The new process installs the GLib sources, reconciles against the read fg VT, then unblocks. If `execv` fails, restore the mask. This also closes a window in **today's** code, where a VT switch during `execv` hits `SIG_DFL` and kills logind.
  - `pthread_sigmask` is per thread: the build verifies the thread set (`/proc/self/task`) at that point. A process-directed signal can only land on a thread that doesn't block it, so every thread must block it. If any thread can't be made to (one we don't own), the build documents and tests what actually happens, and the design adjusts rather than assuming.
  - Signals coalesce. The promise is not "every signal is delivered" but "the kernel transition in progress is reconciled correctly after the exec".
- **Handoff format:** a v2 blob carries every session (owner record, devices including `null` = revoked/closed, `isolation_failed` marks). The legacy top-level fields stay present and stay **legacy-safe**: only the mediating session, and only devices with real fds, so the old parser (which crashes on `os.fstat(None)`) never sees a `null`.
- **Downgrade is refused when unsafe (R2-06):** every build declares `HANDOFF_VERSIONS = {…}` (the handoff formats it can read) on one line the old process can parse without importing it. Before exec the running code reads the target's declaration. If the target supports the current version, exec. If not (an older build), exec only if the state is **legacy-safe**: exactly one session holding mediation, a controller, or devices; no revoked-device placeholders; no security obligations; no pending device work; and the target restores the signal mask (any build without the declaration doesn't, so the new code unblocks SIGUSR1/2 before exec'ing it). Otherwise → refuse the re-exec and log why. The daemon keeps running the current code, and rollback is a reboot. A legacy-safe state (one session, nothing revoked) downgrades as today. This is the "reject rather than silently lose state" rule. A two-stage compatibility release isn't needed, because the marker check gives the same safety in one release.

### Code that goes away

`Login1Session._on_vt_release` / `_on_vt_acquire` / `on_vt_changed`'s pause/resume, `before_resume`, `_grant_on_acquire`, `_arm_vt_signals` / `_disarm_vt_signals`, per-session `release_timer`, and `poll()`'s "a mediated session exists → skip the VT read" early return.

## Testing

**Unit** (`tests/test_logind_events.py` style: real registry, private bus, faked fg / ioctls / setfacl): each state edge, generation guards, ordering (revoke < DROP_MASTER; grant < SET_MASTER < ResumeDevice), every primitive failure, recovery records, the watchdog, revalidation, signal mask across a faked exec, legacy-safe blob and downgrade refusal.

**Model-based**: a randomized event-sequence generator (release, acquire, fg change, ack, late ack, timeout, setfacl/ioctl failure and recovery, TakeControl, TakeDevice, session removal, HUP) over 2–3 sessions and 2 uids, with fixed seeds in CI and a longer run on demand. Every invariant above is asserted after every event.

**VM rig** (extends `tests/vt-handoff/`; each session's VT comes from `VTNR=` in its state file, because `SCHEMA_LOGIND_VTNR` sets every session's VT): a QEMU guest running the branch's logind, uids `alice` and `bob`, a fake compositor per session that does TakeControl + TakeDevice (card + one evdev), records Pause/Resume, and can withhold acks. Probes: master holder (`probe-master.py`), card/evdev ACLs, and whether a paused session's evdev fd *and a dup of it* still read (must be `ENODEV`). Failure injection: a setfacl wrapper on PATH, and an ioctl-failure env hook in logind (test builds only, off by default).

Cases. Charles's 12:
1. Two users alternate.
2. Ack timeout.
3. Late ack.
4. Background acquire.
5. ACL grant failure.
6. Revoke failure tracked.
7. Unmediated ordering.
8. Unreadable fg.
9. Rapid VT2→3→4→2.
10. HUP stable and mid-transition.
11. Same uid, nothing changed → no churn.
12. DRM hotplug mid-transition.

His 15 supplemental:
13. Alice VT1+VT2, Bob VT3, VT1→VT3 ordering.
14. Persistent revoke failure → Bob not granted on that node.
15. `EVIOCREVOKE` failure classified, not hidden.
16. Dup'd evdev fd revoked.
17. Independent open documented as surviving (the stated limit).
18. `DROP_MASTER` failure.
19. `SET_MASTER` failure → no DRM ResumeDevice until recovery.
20. Background TakeDevice verify failure → error, no fd.
21. fg changes during ACL work → stale acquire abandoned.
22. Stuck SWITCH_PENDING → watchdog recovers, HUP proceeds.
23. Late ack during the next release.
24. Signal during exec → delivered after re-arm, daemon alive.
25. Downgrade with revoked fds / two sessions → refused, both compositors keep working through further switches.
26. Recovery after the fast-retry window (dependency restored at ~8 s → resumes automatically).
27. Total ACL deadline holds with many failing nodes.

Ours:
28. Background `TakeDevice` gets an inactive device.
29. Legacy-safe downgrade works end to end (one session), **including VT switches afterwards** (signals delivered).

Charles's R2 additions:
30. A failed revoke survives several ownership generations and the session's removal.
31. A failed `EVIOCREVOKE` blocks the conflicting device's readiness.
32. A partial acquisition is cleaned up when fg changes.
33. The watchdog hits repeated ioctl and fg-read failures → DEGRADED, no grants, recovers when they clear.
34. Security obligations survive a HUP.

**Real KDE check** (once): two real users in Plasma on two VTs, a dozen switches each way, each desktop returns, and a background-input check. Then blakbox via HUP: the tty3 cycle check, the F1 return Jonathan watches, and an idle context-switch re-measure against #644's numbers.

## Rollout

- One draft PR, no other features, in reviewable commits: (1) device primitives with outcomes, `EVIOCREVOKE`/reopen, safe inactive `TakeDevice`; (2) the authorization transaction: revoke-before-grant, deadline budget, recovery records; (3) the coordinator: signals, states, generations, watchdog, revalidation; (4) re-exec: signal mask, v2 handoff, downgrade refusal; (5) the unit, model-based and VM tests; (6) README.
- A code review and a security review pass. Merge on green checks for the head commit. Deploy to blakbox **only after** the VM matrix and the real-KDE check pass, by HUP with a `.bak` copy. Rollback is a reboot if the downgrade check refuses.
- README: the multi-user sentence is only reworded once the matrix and KDE check pass, and even then as "tested with two users (N-case suite)" with invariant 3's limit stated. The "not independently audited" caveat stays.
- Report to Charles with the matrix results. He reviews the actual implementation before production deploy (his condition).

## Left to the builder

- Exact retry, backoff and watchdog constants inside the stated bounds.
- How the VM rig injects setfacl failure and unknown fg (PATH wrapper, env stub, bind mount) — any way that's honest and leaves the guest clean.
- Whether ACQUIRING is a named state or a synchronous function (it never spans a dispatch; revalidation covers the kernel moving underneath).
- Splitting the work into commits inside the PR.
