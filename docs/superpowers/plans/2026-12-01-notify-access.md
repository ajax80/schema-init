# NotifyAccess Enforcement Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** PID 1 accepts notify messages only from a service's supervised main pid unless the `.svc` says `notify_access=all`.

**Architecture:** A new config field `notify_access` on `service_t` (parsed in `service.c`, refused combos at load). A pure decision function in `notify.h` judges each datagram once, before any field is applied; `engine.c`'s notify loop calls it and logs refusals. The loader's WARN lines reach `schema-ctl verify` through `check.c` notes; the importer maps systemd's `NotifyAccess=`.

**Tech Stack:** C (PID 1, `make test`), POSIX sh live tests under `schema-user`, Python importer + tests.

**Spec:** `docs/superpowers/specs/2026-12-01-notify-access-design.md`

## Global Constraints

- Default is `main` for every service, native and imported. Enum: `NOTIFY_ACCESS_MAIN = 0, NOTIFY_ACCESS_ALL, NOTIFY_ACCESS_NONE`.
- Accepted spellings: `main`, `all`, `none` (case-insensitive). Anything else: load refused.
- Load refused: `notify=1` + `none`; `main_pid_notify=1` + explicit `main` or `none`; invalid value. Refusal style matches `"[schema-init] %s: main_pid_notify=1 needs notify=1 — not loaded\n"`.
- `main_pid_notify=1` with `notify_access` unset → effective `all` + loader WARN.
- `notify=1` with `notify_access` unset → loader WARN "defaults to main; a service whose READY comes from a wrapper script or helper needs notify_access=all".
- Enforcement is never rate-limited. Refusal logging: first per invocation, then at most one per 10 s; reset at spawn.
- Refusal event text: `notify-refused pid=<n> main_pid=<m> notify_access=<mode> fields=<A,B>`; advisory (once per invocation): `only the supervised main process may notify; if helper notifications are intentional, set notify_access=all`.
- FDSTORE stays child_pid-only under every mode. BUSNAME= path untouched.
- No docstrings; why-comments only where a reader needs them.

## Review Focus

- A worker datagram `MAINPID=<worker>\nREADY=1` under `main`: wholly refused, supervision unchanged → Task 3 live test `mixed-datagram`.
- Service with no cgroup (unprivileged CI) under `all`: only child_pid accepted; `none` never widened → Task 2 unit `no-cgroup` cases.
- Re-exec while a `main` service runs with an adopted main pid: policy and authority survive → Task 3 live test `reexec`.
- Refusal flood from a busy worker: every message refused, log bounded → Task 3 live test `ratelimit` (count log lines ≤ 2 over 50 sends in < 10 s).
- Blakbox's own 4 notify `.svc` files: verify stays 0/0/0 after this lands → Task 5 adds explicit `notify_access=main`; Task 4 test asserts explicit `main` gives no note.

---

### Task 1: `notify_access=` config key

**Files:**
- Modify: `service.h` (~line 357, beside `notify`), `service.c` (key parse ~3888; load checks ~4386), `svc_serial.c` (`em_ready` + its key list ~437), `docs/svc-reference.md`
- Test: `tests/test_svc_verify.c` (beside the `main_pid_notify` refusal at ~105)

**Interfaces:**
- Produces: `enum { NOTIFY_ACCESS_MAIN = 0, NOTIFY_ACCESS_ALL, NOTIFY_ACCESS_NONE };` in `service.h`; `uint8_t notify_access;` (effective) and `uint8_t notify_access_set;` on `service_t` (config, not in `SVC_RUNTIME_FIELDS`).

- [ ] **Step 1: Failing tests** in `test_svc_verify.c`, using the file's `put()` + `service_load_one()` pattern:
  - `notify=1\n` → loads, `notify_access == NOTIFY_ACCESS_MAIN`, `notify_access_set == 0`.
  - `notify=1\nnotify_access=ALL\n` → `NOTIFY_ACCESS_ALL`, set.
  - `notify=1\nnotify_access=none\n` → `service_load_one != 0`.
  - `notify=1\nnotify_access=bogus\n` → `!= 0`.
  - `notify=1\nmain_pid_notify=1\n` → loads, effective `NOTIFY_ACCESS_ALL`, `notify_access_set == 0`.
  - `notify=1\nmain_pid_notify=1\nnotify_access=main\n` and `…=none` → `!= 0`.
  - `exec=/bin/true\nnotify_access=all\n` (no notify) → loads (key inert; mirrors systemd).
- [ ] **Step 2:** `make test` → test_svc_verify FAILs (field missing).
- [ ] **Step 3: Implement.** Parse in the key chain; resolve effective value after all keys/drop-ins are read, in the load-check block. Emit WARN lines there to stderr in the existing `[schema-init] WARN: '%s' …` style for: notify=1 unset → the Global Constraints text; main_pid_notify=1 unset → `main_pid_notify=1 implies notify_access=all; set notify_access=all to acknowledge`. `svc_serial` emits `notify_access` (main|all|none) for notify services so `schema-ctl show` displays it.
- [ ] **Step 4:** `make test` → PASS. Mutation-check: drop the `none` refusal → test fails; restore.
- [ ] **Step 5:** Doc row in `svc-reference.md` (modes, default, refusals, main_pid_notify implication). Commit `service: notify_access=main|all|none, main by default`.

### Task 2: Per-datagram authorization decision

**Files:**
- Modify: `notify.h`
- Test: `tests/test_notify.c`

**Interfaces:**
- Consumes: the enum from Task 1.
- Produces: `static inline int notify_sender_ok(int access, pid_t sender, pid_t child_pid, int has_cgroup, int sender_in_cgroup);` → 1 accept, 0 refuse. `static inline void notify_fields(const struct notify_msg *m, char *out, size_t sz);` → comma list of present fields in this order: `READY,RELOADING,STOPPING,WATCHDOG,STATUS,MAINPID,FDSTORE,FDSTOREREMOVE` (`-` when none).

- [ ] **Step 1: Failing tests** in `test_notify.c`:
  - `main`: sender==child → 1; sender!=child, in cgroup → 0; child_pid ≤ 0 → 0.
  - `all`: sender in cgroup → 1; outside → 0; `has_cgroup=0` and sender!=child → 0; sender==child → 1.
  - `none`: every combination → 0 (including sender==child, has_cgroup=0).
  - `notify_fields` on `READY=1\nWATCHDOG=1\nMAINPID=7\n` → `"READY,WATCHDOG,MAINPID"`; empty → `"-"`.
- [ ] **Step 2:** `make test` → FAIL.
- [ ] **Step 3: Implement** both functions; `sender <= 0` always refuses.
- [ ] **Step 4:** PASS. Mutation-check: make `all` ignore `has_cgroup` → a test fails; restore.
- [ ] **Step 5:** Commit `notify: one authorization decision per datagram`.

### Task 3: Engine enforcement, logging, live tests

**Files:**
- Modify: `engine.c` notify loop (~3071–3125), spawn path that resets per-invocation state (`service_spawn` in `service.c` or engine's spawn wrapper), `service.h` (runtime fields)
- Create: `tests/test_notify_access_live.sh`; add to `Makefile` beside `test_restart_policy_live.sh` (line ~327)

**Interfaces:**
- Consumes: `notify_sender_ok`, `notify_fields` (Task 2); `notify_access` (Task 1).
- Produces: runtime fields `time_t notify_refused_at; uint8_t notify_advised;` on `service_t`, added to `SVC_RUNTIME_FIELDS` in `reexec_state.h` (bump nothing else; reader defaults missing keys).

- [ ] **Step 1: Failing live test** `tests/test_notify_access_live.sh`, cloned from `test_restart_policy_live.sh` scaffolding (skip as root; `schema-user`, temp XDG dirs). Senders use `python3 -c` with `socket.AF_UNIX` DGRAM to `$NOTIFY_SOCKET` (abstract `@` handled) so the sending pid is chosen:
  - `w-main`: `notify=1`, exec sh: `python3 send.py READY=1 &` (worker sends) then sleeps; `start_timeout_sec=3`. Expect: never `notify-ready` in log; `notify-refused pid=… fields=READY` once; dependent `dep` (`after=w-main`, `requires`-style key the repo uses) does not start before the timeout.
  - `m-main`: main pid sends (`exec python3 send.py READY=1 --then-sleep`) → `notify-ready`.
  - `w-all`: as `w-main` + `notify_access=all` → `notify-ready` **only if** schema-user got a delegated cgroup (`grep -q 'cgroup' out` from `user_cgroup_root`'s log, else print `skip: no cgroup` for this case).
  - `watchdog`: `watchdog_sec=2` service whose worker sends `WATCHDOG=1` every 0.5 s and main never does → watchdog fires (worker pets ignored).
  - `status`: worker sends `STATUS=pwned` → `schema-ctl --user status` shows no `pwned`.
  - `mixed-datagram`: worker sends `MAINPID=<worker>\nREADY=1` under `main_pid_notify=1\nnotify_access=main` — load refused; under plain `main`: no ready, supervision pid unchanged in status.
  - `handoff`: `notify=1\nmain_pid_notify=1` (implied all, needs cgroup → skip without): launcher sends `MAINPID=<child>` and exits 0; child sends READY → accepted; then a surviving launcher-sibling sends `WATCHDOG=1` → refused (old authority gone). Pending case: child sends READY before launcher exits under `notify_access=main` is N/A (refused at load) — covered by Task 1.
  - `ratelimit`: worker sends READY 50× in 1 s → `notify-refused` lines for that service ≤ 2 and advisory line = 1; after `schema-ctl --user restart` one more refusal logs immediately.
  - `reexec`: `m-main` running + ready; `./schema-ctl --user reexec`; worker of `w-main2` (started after) still refused; `m-main` still `READY`, its WATCHDOG still accepted (`watchdog_sec` not tripped).
  - FDSTORE ceiling: `fdstore=1` service main sends 2 fds with `FDSTORE=1` → `fdstore-refused` logged (Charles's owed test).
- [ ] **Step 2:** `sh tests/test_notify_access_live.sh` → FAIL (worker READY accepted today).
- [ ] **Step 3: Implement** in the per-service match: compute `ok = notify_sender_ok(svc->notify_access, pid, svc->child_pid, svc->cgroup_path[0] != 0, in_cg)` **once**, before FDSTORE/MAINPID/STATUS/WATCHDOG/READY handling, reading the cgroup lazily as today. `stores` keeps its existing `child_pid == pid` test, also evaluated before any field. On refuse: close the datagram's fds, log via `service_log` per the rate limit, `break`. Reset `notify_refused_at`/`notify_advised` where the spawn sets `spawn_time_mono`.
- [ ] **Step 4:** live test PASS on blakbox (delegated cgroup → no skips; record that in the PR). `make test` PASS. Mutation-checks: (a) recompute `ok` after the MAINPID block → `mixed-datagram`/`handoff` fail; (b) remove the rate limit → `ratelimit` fails; (c) skip the reset at spawn → post-restart log check fails.
- [ ] **Step 5:** Commit `engine: enforce notify_access; log refusals as facts`.

### Task 4: verify surfaces the two WARNs

**Files:**
- Modify: `verify_diff.c:389-390`
- Test: `tests/test_check_mode.sh` (and/or the verify_diff unit test that already covers "dropped" notes — find with `grep -rn dropped tests/`)

**Interfaces:**
- Consumes: Task 1's loader WARN lines, which `check.c` prints as `note: …` (unclaimed captured lines, check.c:315).

- [ ] **Step 1: Failing test:** a root with `a.svc` `notify=1` (unset) → `--check` output has `note: …notify_access…` and the verify diff yields one F_WARN with "defaults to main"; `b.svc` with `notify_access=main` → no note, no warn; `c.svc` `main_pid_notify=1` unset → F_WARN "implies notify_access=all"; `d.svc` `notify_access=none` → existing load-error path (FAIL).
- [ ] **Step 2:** FAIL (notes containing `notify_access` are not promoted today).
- [ ] **Step 3: Implement:** promote notes containing `notify_access` to `F_WARN`, beside the `"dropped"` rule. Do not promote all `WARN:` notes (would change verify on existing hosts; out of scope).
- [ ] **Step 4:** PASS; mutation-check by removing the rule.
- [ ] **Step 5:** Commit `verify: warn on implicit notify_access`.

### Task 5: Importer, host files, docs

**Files:**
- Modify: `distros/fedora-installer/migrate/schema-import.py:2285-2300`; `distros/fedora-kde/hosts/blakbox/services/{chronyd,smbd,sshd,tailscaled}.svc`; any other in-repo `.svc` with `notify=1` (`grep -rl '^notify *= *1' services distros`); `docs/compat-corpus.md:222`; `schema-init.spec` changelog
- Test: `tests/test_import_units.py` (~381–387, ~1681–1701)

- [ ] **Step 1: Failing tests** (`hard()` / `_ls()` helpers already there):
  - `Type=notify` → `notify_access=main\n` emitted; no NotifyAccess warning.
  - `Type=notify\nNotifyAccess=main` → `main`, no warning (replaces the current "no warning" check).
  - `Type=notify\nNotifyAccess=exec` → `main` + warning containing `NotifyAccess=exec` and `control process`.
  - `Type=notify\nNotifyAccess=all` → `notify_access=all`; system mode still warns MAINPID not honoured; user mode also `main_pid_notify=1`.
  - `Type=notify\nNotifyAccess=none` → `main` + warning containing `systemd forces main`.
  - `Type=notify-reload` behaves as `Type=notify`.
  - Non-notify + `NotifyAccess=all` → unchanged warning, no key.
- [ ] **Step 2:** `python3 tests/test_import_units.py` → FAIL.
- [ ] **Step 3: Implement** the mapping; drop the "not enforced: NotifyAccess" warning for `main`/default. Add `notify_access=main` to every in-repo `notify=1` `.svc`.
- [ ] **Step 4:** PASS; `make test` PASS; importer dry-run on blakbox (`schema-import --dry-run` per #631 habit) shows `notify_access=main` on the 4 and nothing else changed. Mutation-check: map `exec`→`all` → test fails.
- [ ] **Step 5:** `compat-corpus.md:222` row: enforced now; deviations left are `exec`'s control-process half and system-mode `all` MAINPID. Spec changelog "Changed: notify_access, default main". Commit `import: map NotifyAccess=; hosts: explicit notify_access=main`.

### Close-out (after all tasks)

- [ ] One `/code-review` pass on the branch; fixes in-PR, each mutation-checked.
- [ ] Draft PR; mark ready after review; merge when every check is green on head.
- [ ] Install dev build on blakbox; `schema-ctl verify` 0/0/0; `schema-ctl show sshd | grep notify_access` = main; journal has no `notify-refused` for the 4.
- [ ] Send Charles the result; update `project-charles-audit-20261130-deep` (#5 closed, tests ticked).
