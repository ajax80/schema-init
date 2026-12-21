# Release Upgrade PR 2: State and Verdict

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** While a release upgrade is pending, a boot is marked good only if the upgrade is recorded as complete.

**Architecture:** The installer step writes down what happened. One small sh script, `schema-upgrade-verdict`, turns that and the running system into one word. `schema-bootok` and the baseline service act on it. With no run file, all three behave as today; nothing creates a run file until PR 4.

**Tech Stack:** POSIX sh, bash (`schema-bootok`), `.svc` files, sh tests.

**Spec:** `docs/superpowers/specs/2026-12-20-release-upgrade-design.md`, "The run" to "When a boot counts as good"

## Global Constraints

- No run file, or a closed run: behaviour is exactly as today.
- Missing or unreadable evidence means unconfirmed, never good.
- Nothing here uses Python: it may be half replaced during the install.
- Never reboot or roll back because of a verdict. Only leave the guard as it is.
- No test needs root or touches the host's grubenv, `/system-update` or `/var/lib`.
- No docstrings; comments only for a reason the code can't show.

## Files on disk

`/var/lib/schema-upgrade/run`, written only by `schema-upgrade` (PR 4) and, for the phase, `schema-bootok`:

```
id=20261220-211400-46
phase=armed
target=46
kernel=7.4.1-200.fc46.x86_64
manifest=<sha256 of dnf's offline/transaction.json>
root_uuid=<subvolume UUID of the original root>
```

Phases before the install: `check`, `update`, `download`, `modules`, `snapshot`, `arming`. Then `armed`. Closed: `confirmed`, `kept`, `rolled-back`, `cancelled`, `finished`.

`/var/lib/schema-upgrade/result`, written only by `schema-system-update`:

```
id=20261220-211400-46
manifest=<sha256>
state=started | ok | failed | refused | interrupted
exit=<dnf's exit code, with ok and failed>
```

## Review Focus

- An ordinary Discover update during a pending run: it installs as today and leaves the run's result alone (Task 1).
- The disk is full, so `started` can't be written: dnf doesn't run, and the box boots on (Task 1).
- A kernel update weeks after a confirmed upgrade: the run is closed, so the boot isn't called unconfirmed (Task 3).
- A run file cut to zero bytes by a power cut: unconfirmed, not "no run" (Task 2).
- A box without `schema-bootok.svc`: its baseline service must hold back as well (Task 3).

---

### Task 1: Record what the installer did

**Files:**
- Modify: `scripts/schema-system-update` (the `*/libdnf5/offline` case)
- Test: `tests/test_system_update.sh`

**Interfaces:**
- Produces: the `result` file above; environment override `SCHEMA_UPGRADE_DIR` (default `/var/lib/schema-upgrade`)
- Produces: a run is "this install's" when its phase is `arming` or `armed` and the link points at dnf's offline directory

- [ ] **Step 1: Write the failing tests.** The `dnf5` stub also copies `result` to `$T/during`, to show what was on disk while it ran.
  - Run `armed`, manifest matches, dnf exits 0: `during` has `state=started`; afterwards `state=ok`, `exit=0`, and the run's `id` and `manifest`; the link is gone; it reboots.
  - dnf exits 1: `state=failed`, `exit=1`; it reboots.
  - `transaction.json` doesn't match `manifest`, or is missing: dnf isn't called, `state=refused`, link gone, reboot.
  - `result` already says `started` for this ID: dnf isn't called, `state=interrupted`, link gone, no reboot, exit 0.
  - `result` already says `ok` or `failed` for this ID (cut off before the link went): dnf isn't called, the result stays, reboot.
  - The directory isn't writable: dnf isn't called, link gone, no reboot, exit 0, the console says why.
  - `started` for another run's ID: treated as no result.
  - PackageKit link with a run pending: runs as today, no `result` written.
  - No run file, and a run with phase `confirmed`: the calls are as today, no `result` written.
- [ ] **Step 2:** Run `sh tests/test_system_update.sh`. Expected: FAIL on the first new case; the old ones pass.
- [ ] **Step 3: Implement** `record STATE [EXIT]`: write `result.new`, `sync` the file, `mv`, `sync` the directory, return nonzero on any failure. Record `ok` or `failed` before the link is removed.
- [ ] **Step 4:** Run `sh tests/test_system_update.sh`. Expected: all pass.
- [ ] **Step 5:** Commit: `schema-system-update: record how a release upgrade's install ended (#701)`

### Task 2: One verdict

**Files:**
- Create: `scripts/schema-upgrade-verdict`, installed to `/usr/libexec/schema-init/`
- Create: `tests/test_upgrade_verdict.sh`
- Modify: `Makefile` (install, test), `schema-init.spec` (install, `%files`)

**Interfaces:**
- Consumes: `run`, `result` (Task 1)
- Produces: one line on stdout, always exit 0: `none`, `clean`, `good`, `snapshot`, or `unconfirmed <reason>`
- Produces: test overrides `SCHEMA_UPGRADE_DIR`, `SCHEMA_OS_RELEASE`, `SCHEMA_DNF5_STATE`; `btrfs` and `uname` come from `PATH`

- [ ] **Step 1: Write the failing tests**, one per row, first match wins:

| Situation | Output |
|---|---|
| no run file | `none` |
| run file empty, unreadable, or missing `id`, `phase`, `target`, `kernel`, `manifest` or `root_uuid` at `arming` or later | `unconfirmed the upgrade's record can't be read` |
| a closed phase | `none` |
| the root's UUID can't be read | `unconfirmed can't tell which system this is` |
| the root's UUID isn't `root_uuid`, and its `Parent UUID` is | `snapshot` |
| neither | `unconfirmed this isn't the system the upgrade ran on` |
| a phase before `arming` (after the identity: a snapshot's own copy says `snapshot`) | `clean` |
| `result` is this run's `refused` | `clean` |
| no `result`, dnf's status is `download-complete` or `ready` | `clean` |
| no `result`, any other or no dnf status | `unconfirmed nothing says how the install ended` |
| `result` has another ID or manifest | `unconfirmed the install's record belongs to another upgrade` |
| `started` or `interrupted` | `unconfirmed the install was cut off` |
| `failed` | `unconfirmed the install failed (exit N)` |
| `ok`, `VERSION_ID` isn't `target` | `unconfirmed this is still Fedora X` |
| `ok`, `uname -r` isn't `kernel` | `unconfirmed kernel X is running, not Y` |
| `ok`, both match | `good` |

- [ ] **Step 2:** Run `sh tests/test_upgrade_verdict.sh`. Expected: FAIL, no such script.
- [ ] **Step 3: Implement.** Read the files with `sed`; never source them. The snapshot test relies on `create` snapshotting the running root, so its parent is `root_uuid`.
- [ ] **Step 4:** Run it again. Expected: all pass. Then `sudo btrfs subvolume show /` on blakbox, to compare the field names with the stub's.
- [ ] **Step 5:** Commit: `schema-upgrade-verdict: did the upgrade finish? (#701)`

### Task 3: Act on the verdict

**Files:**
- Modify: `scripts/schema-bootok`, `services/schema-verify-baseline.svc`, `docs/boot-success-guard.md`
- Test: `tests/test_bootok.sh`; `tests/test_upgrade_verdict.sh` for the service's command line

**Interfaces:**
- Consumes: `schema-upgrade-verdict` (Task 2), `/run/schema-snapshot.lock` (PR 1)
- Produces: phase `confirmed` in the run file after a `good` boot
- Produces: `/run/schema-upgrade-unconfirmed` holding the reason, which PR 5's notices read

- [ ] **Step 1: Write the failing tests** for `schema-bootok`, with a desktop up:
  - `none` and `clean`: grubenv writes and baseline as today.
  - `good`: the same, then the run's phase is `confirmed` and its other lines are unchanged.
  - `unconfirmed …`: no grubenv write, no baseline, the reason on stderr and in the `/run` file, exit 1.
  - `snapshot`: no grubenv write, no baseline, exit 0.
  - The verdict script is missing or prints nothing: as today without a run file, `unconfirmed` with one.
  - No desktop: as today, whatever the verdict.
  - The lock is held for 1 s: it waits, then writes.

  And for the baseline service: it writes with `none`, `clean` and `good`, not otherwise.
- [ ] **Step 2:** Run both tests. Expected: FAIL on `unconfirmed`.
- [ ] **Step 3: Implement.** Ask for the verdict after the desktop is up. Take the lock only around the writes, for at most 60 s. If it can't be had, say so and write anyway: a good boot left unmarked would roll back. If the phase can't be written after a `good` boot, say so but leave the boot marked good.
- [ ] **Step 4:** Run both tests, then `make test`. Expected: all pass.
- [ ] **Step 5: Boot it.** Use the schema-vmtest skill: a VM with no run file reaches the desktop and `schema-bootok` marks it good; the same VM with a run file whose result is `started` reaches the desktop, and `boot_counter` and `boot_success=0` are still there.
- [ ] **Step 6:** Commit: `schema-bootok: an unfinished upgrade isn't a good boot (#701)`

### Finish

- [ ] `/code-review`, then Troy's review of the diff; one fix pass each.
- [ ] Draft PR; ready and merged once the fixes are pushed and every check is green.
