# Bench readiness probe Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace `desktop_drawn` with three CLOCK_BOOTTIME readiness timestamps taken identically under systemd and schema-init.

**Architecture:** A libwayland C client, started from a plasma-workspace env script (sourced by both inits before the compositor), records compositor-up, plasmashell-Ping and presented-frame times to `$XDG_RUNTIME_DIR/bench-ready`; `bench-metrics` reads it.

**Tech Stack:** C (gcc, libwayland-client, wayland-scanner), bash, python3.

**Spec:** `docs/superpowers/specs/2026-12-08-bench-readiness-probe-design.md`

## Global Constraints
- Timestamps: CLOCK_BOOTTIME seconds, one decimal place, keys `ready_wayland`, `ready_shell`, `ready_frame`.
- Output file `$XDG_RUNTIME_DIR/bench-ready`, written via tmp + rename.
- Wayland wait limit 300 s; Ping poll 100 ms via `gdbus call --session --dest org.kde.plasmashell --object-path / --method org.freedesktop.DBus.Peer.Ping`.
- Window mapped only after Ping succeeds. Window 64×64 wl_shm; on `discarded` commit again; on `presented` record, destroy, exit 0.
- Only dependency: libwayland-client. Protocol XML: `stable/xdg-shell`, `stable/presentation-time` from wayland-protocols.
- Env script returns at once (`setsid -f`).

## Review Focus
1. Probe started when `WAYLAND_DISPLAY` is unset (env scripts run before kwin) → falls back to `wayland-0` and keeps waiting, not exit.
2. Probe started twice (env script sourced twice) → second instance exits: `flock -n` on `$XDG_RUNTIME_DIR/bench-ready.lock` in `00-bench-ready.sh`. Stale file: `/run/user` is tmpfs per boot, and the probe truncates on start.
3. plasmashell never answers (session broken) → probe gives up at 300 s and writes what it has; `bench-metrics` prints `-` for missing keys; `bench-summary` errors on missing `ready_frame`.
4. Two logged-in users / several `/run/user/*` dirs → `bench-metrics` reports the autologin user's file only (the only one present on a bench box); if more than one exists, it uses the earliest `ready_frame` and prints `ready_files=N`.
5. `gdbus` absent → probe records no `ready_shell` and never maps; caught by test in Task 1 step 4 (`command -v gdbus` checked by the env script, which logs and does not start the probe).

---

### Task 1: probe binary + env script

**Files:**
- Create: `tests/livetest/bench-ready.c`, `tests/livetest/bench-ready.mk`, `tests/livetest/00-bench-ready.sh`

**Interfaces:**
- Produces: `$XDG_RUNTIME_DIR/bench-ready` with lines `ready_wayland=S.S`, `ready_shell=S.S`, `ready_frame=S.S` (any may be absent).

- [ ] **Step 1:** `bench-ready.mk`: target `bench-ready` from `bench-ready.c` + generated `xdg-shell-protocol.c`/`-client-protocol.h` and `presentation-time-protocol.c`/`-client-protocol.h` (wayland-scanner `private-code` / `client-header`), `pkg-config wayland-client`. Needs `wayland-protocols-devel` on the build host.
- [ ] **Step 2:** Write `bench-ready.c`: `static double boottime(void)`; `static void write_result(void)` (tmp+rename); main loop per Global Constraints. Ping via fork/exec of gdbus with stdout to /dev/null, success = exit 0.
- [ ] **Step 3:** Build: `make -f tests/livetest/bench-ready.mk` → binary, no warnings with `-Wall -Wextra`.
- [ ] **Step 4:** Test on blakbox's live Plasma session (schema-init PID 1): `XDG_RUNTIME_DIR=$(mktemp -d) WAYLAND_DISPLAY=$WAYLAND_DISPLAY ./bench-ready` with the real socket path symlinked in → exits 0 within 2 s, file has all three keys with `ready_wayland ≤ ready_shell ≤ ready_frame`. Then with `--dest` unreachable (run with `DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent` and `BENCH_READY_LIMIT=3`) → exits non-zero after ~3 s, file has `ready_wayland` only. (`BENCH_READY_LIMIT` overrides 300 for tests.)
- [ ] **Step 5:** `00-bench-ready.sh`: if `command -v gdbus` and `/usr/local/bin/bench-ready` exist, `setsid -f /usr/local/bin/bench-ready >/dev/null 2>&1`. Test: `bash -n`; source it in a shell with a fake `bench-ready` on a temp prefix → returns immediately; sourcing it twice starts one probe.
- [ ] **Step 6:** Commit.

### Task 2: collector + summarizer

**Files:**
- Modify: `tests/livetest/bench-metrics` (after the kwin/plasmashell line), `tests/livetest/bench-summary` (REQUIRED, METRICS), `docs/benchmarks.md` (A/B section)

**Interfaces:**
- Consumes: Task 1 file format.
- Produces: line `ready_wayland=… ready_shell=… ready_frame=… ready_files=N`.

- [ ] **Step 1:** bench-metrics: glob `/run/user/*/bench-ready`, parse, choose the file with the earliest `ready_frame`, print the line (`-` for missing).
- [ ] **Step 2:** bench-summary: add `ready_frame` to REQUIRED; add the three keys first in METRICS.
- [ ] **Step 3:** Test: on blakbox after Task 1 step 4 wrote a real file into `/run/user/$UID/bench-ready`, `sudo env BENCH_IDLE_SEC=1 tests/livetest/bench-metrics | grep ready_` shows three numbers and `ready_files=1`; remove the file → shows `-` and `ready_files=0`. Feed a synthetic raw file lacking `ready_frame` to bench-summary → exit 1 with `missing ready_frame`.
- [ ] **Step 4:** docs/benchmarks.md: install/remove steps for the probe, and the stated limits (no input responsiveness; plasmashell may answer before drawn).
- [ ] **Step 5:** Commit; draft PR; `/code-review`; merge when green.
