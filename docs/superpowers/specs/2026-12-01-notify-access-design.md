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
- An old main pid loses authority the moment supervision moves.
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

**Modes.**
- `main`: messages count only when `sender pid == child_pid`. Others dropped,
  logged `notify-refused pid=<n> (notify_access=main; set notify_access=all if a
  helper sends READY)`, rate-limited per service (first one, then at most one
  per 10 s).
- `all`: today's behaviour — sender in the service's cgroup or below.
- `none`: every notify message refused. `notify=1` + `none` is refused at load
  (it can never become ready).

**`main_pid_notify=1`.** The hand-off sender is by definition not the launcher,
and after the launcher exits there is no child_pid to be. So:
`main_pid_notify=1` with `notify_access` unset implies `all`; with an explicit
`main` or `none` the load is refused.

**No cgroup.** Unchanged — already child_pid only (no cgroup to widen to).

**Importer** (`schema-import.py`), for `Type=notify` / `notify-reload`:

| systemd `NotifyAccess=` | emitted | note |
|---|---|---|
| unset, `main`, `exec` | `notify_access=main` | explicit, so verify stays quiet |
| `all` | `notify_access=all` | system units: still warns MAINPID= not honoured |
| `none` | `notify_access=main` | warning: systemd forces main too |

Non-notify types: unchanged (warn, no key). The "not enforced: NotifyAccess"
warnings for `main`/default go away — it is now enforced.

**Verify.** `schema-ctl verify` WARNs for a `notify=1` service with no
`notify_access=` line: "default is main; a service whose READY comes from a
wrapper script or helper needs notify_access=all". Shipped and host `.svc`
files with `notify=1` (blakbox chronyd, smbd, sshd, tailscaled — all daemons
notifying from their own main pid) gain an explicit `notify_access=main`.

**Docs.** `svc-reference.md` row; `compat-corpus.md:222` deviation row rewritten
(only `exec`'s control-process half and `all`'s system MAINPID remain).

## Tests

PID 1 (live, under the existing notify test harness): under `main` a worker's
READY is refused and logged, the main pid's READY is accepted; under `all` the
worker's READY is accepted; after `MAINPID=` adoption the old launcher's
WATCHDOG/READY is refused; `notify=1`+`none` and `main_pid_notify=1`+`main`
refused at load. FDSTORE ceiling still holds (Charles's owed test). Importer
mapping table. Verify warning present/absent. Each mutation-checked.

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
