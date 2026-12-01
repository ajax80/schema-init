# NotifyAccess: only the main process may notify, unless the service asks

## Why

Charles's 11-30 deep security pass, finding #5. PID 1 takes READY, STATUS,
WATCHDOG and MAINPID from **any** process in a `notify=1` service's cgroup
(`engine.c` notify loop) — `NotifyAccess=all` for everyone. READY is an
authorization: it releases dependents. A worker, a child the daemon spawned for
an untrusted client, or a compromised helper should not be able to say the
service is ready, pet its watchdog, or rename its main pid.

Decided 12-01 (Jonathan + Charles): **`main` is the default for every service,
native and imported.** Broader authority must be asked for. One rule, not two
trust models split by where the unit came from.

## Goals

- New `.svc` key `notify_access=main|all|none`, default `main`.
- Imported units map from systemd's `NotifyAccess=` with systemd's semantics.
- An old main pid loses authority the moment supervision moves. (As built:
  under `main` supervision moves only by restart, and the new run's pid is the
  only one that counts; the `MAINPID=` hand-off exists only under `all`, where
  every cgroup member counts by design.)
- Operators find a service that relied on the old behaviour before it bites:
  a verify warning, and a log line naming the fix when a message is refused.

## Non-goals

- `exec` as its own mode (main + control processes). schema-init has no
  separate control-process notion for notify; `exec` maps to `main`.
- Changing the D-Bus `BUSNAME=` path (already broker-only, `notify_sender_is_broker`).
- Changing FDSTORE (already main-pid only under every setting).

## Anti-goals

- A refused READY that fails silently. Every refusal is logged with the pid and
  the key to set.

## Design

**Who is "main".** `svc->child_pid`, the pid PID 1 supervises. After a
`MAINPID=` hand-off is adopted (`main_adopt`), that is the new pid and the old
one is no longer authorized. A pending `MAINPID=` (stored while the launcher
runs) grants nothing until adopted.

**One authorization decision per datagram** (Charles, P1). The sender's
authority is decided once, against the supervision state as it stood *before*
any field of the datagram is applied; no field can raise the sender's authority
for another field in the same datagram. Concretely: `authorized` and `stores`
(FDSTORE, child_pid only) are computed at the top of the per-service match and
never recomputed after a `MAINPID=` adoption in that datagram. A `MAINPID=`
target is still validated on its own (`mainpid_why`: alive, in the cgroup, our
child) — the sender's authority does not vouch for it.

**Process identity** (Charles, P2). The sender pid is kernel-attested
(`SO_PASSCRED` → `SCM_CREDENTIALS`), never message content. `child_pid` is PID
1's own unreaped child (an adopted main must pass `pid_parent == getpid()`), so
its number cannot be reused while it holds the role; reaping clears it. The one
residue: a datagram queued by a main that is then reaped, and read only after a
new child received the *same* pid number — that needs a full pid_max wrap
(4 194 304 on Fedora) between reap and respawn, and the notify socket is drained
every loop. Accepted and documented; `SO_PASSPIDFD` (6.5+) is the follow-up if
it ever matters. No new subsystem.

**Modes.**
- `main`: messages count only when the sender pid is `child_pid`. Others are
  dropped (enforcement never rate-limited) and logged as a fact, not advice:
  `notify-refused pid=<n> main_pid=<m> notify_access=main fields=READY,WATCHDOG`.
  The first refusal of an invocation also logs one advisory line: "only the
  supervised main process may notify; if helper notifications are intentional,
  set notify_access=all" — a refusal may be a misbehaving or compromised worker,
  not a config error. Logging is rate-limited per service (first, then at most
  one per 10 s), reset at each spawn.
- `all`: today's behaviour — sender in the service's cgroup or below.
- `none`: every notify message refused. `notify=1` + `none` is refused at load
  (it can never become ready).

**`main_pid_notify=1`.** The hand-off sender is by definition not the launcher,
and after the launcher exits there is no child_pid to be. So:
`main_pid_notify=1` with `notify_access` unset implies `all`, and verify WARNs
that it does (set `notify_access=all` to acknowledge); with an explicit `main` or
`none` the load is refused. The importer always writes `all` explicitly there.
A narrower "may nominate MAINPID only" grant is a later design, not this patch.

**No cgroup.** `all` falls back to child_pid only (no cgroup to widen to);
the fallback only ever narrows, never overrides `none`.

**Importer** (`schema-import.py`), for `Type=notify` / `notify-reload`:

| systemd `NotifyAccess=` | emitted | note |
|---|---|---|
| unset, `main` | `notify_access=main` | explicit, so verify stays quiet |
| `exec` | `notify_access=main` | warning: notifications from ExecStartPre/Post-style control processes are refused |
| `all` | `notify_access=all` | system units: still warns MAINPID= not honoured |
| `none` | `notify_access=main` | warning: systemd forces main too |

Non-notify types: unchanged (warn, no key). The "not enforced: NotifyAccess"
warnings for `main`/default go away — it is now enforced.

**Verify.** Uses the same parser PID 1 does (`check.c` → `service_load_one`),
so it judges the effective policy, not the spelling:

| configuration | verify |
|---|---|
| `notify=1`, access unset | WARN: defaults to main; helper/wrapper READY needs `all` |
| `notify=1`, `main` or `all` | pass |
| `notify=1`, `none` | FAIL (load refused) |
| `main_pid_notify=1`, access unset | WARN: implies all |
| `main_pid_notify=1`, `all` | pass |
| `main_pid_notify=1`, `main` or `none` | FAIL (load refused) |
| invalid value | FAIL (load refused) | Shipped and host `.svc`
files with `notify=1` (blakbox chronyd, smbd, sshd, tailscaled — all daemons
notifying from their own main pid) gain an explicit `notify_access=main`.

**Docs.** `svc-reference.md` row; `compat-corpus.md:222` deviation row rewritten
(only `exec`'s control-process half and `all`'s system MAINPID remain).

**Re-exec** (Charles, P2). `notify_access` is configuration: a re-exec or
reload re-parses every `.svc` and carries only runtime fields
(`reexec_state.h` SVC_RUNTIME_FIELDS: child_pid, main_pid, notify_ready…). There
is no serialized value to restore and no old-state default to get wrong; the new
image applies the parsed policy to running services at once. On blakbox that
means `main` for the 4 notify services the moment `dnf upgrade` re-execs —
correct, they notify from main. `main` is the zero enum value anyway.

## Tests

Live, PID 1 under the existing notify harness. Each mutation-checked.

- Authorization under `main`: a worker's READY does not release a dependent;
  worker WATCHDOG does not move the deadline; worker STATUS does not overwrite;
  worker MAINPID changes nothing. Main pid's READY accepted.
- Under `all`: worker READY accepted; a process outside the cgroup refused.
- Lifecycle: pending `MAINPID=` grants nothing; after adoption the old launcher
  is refused and the new main accepted; one datagram `MAINPID=x\nREADY=1` from a
  worker is wholly refused; FDSTORE in the adopting datagram is judged against
  the pre-adoption main; FDSTORE ceiling holds (Charles's owed test).
- Config: `notify=1`+`none`, `main_pid_notify=1`+`main`/`none`, bad value refused
  at load; verify table above; importer table incl. the `exec` and `none`
  warnings.
- Re-exec: a running `main` service keeps its policy and its adopted main pid's
  authority across a re-exec, and a worker is still refused after it.
- Diagnostics: first refusal logged at once with fields; repeats rate-limited
  but still refused; a new spawn resets the limiter.

## Risk / rollout

Behaviour change for any third-party native `.svc` with `notify=1` whose READY
comes from a non-main pid: it now hits `start_timeout`. The refusal log line
and the verify WARN name the fix. Release note under "Changed". PID 1 picks
up the code at the `dnf upgrade` re-exec; blakbox's 4 edited `.svc` files take
effect at the next reboot (a changed `.svc` needs reboot or stop). Dev canary
first.

## Left to the builder

Where the rate-limit timestamp lives on `service_t`; exact verify message
wording; whether the load-refusal messages match existing `main_pid_notify`
refusal style (they should).
