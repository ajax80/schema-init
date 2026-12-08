# Bench desktop readiness probe — design (2026-12-08, approved)

## Why
The A/B boot bench's `desktop_drawn` (start time of a `kioworker … desktop.so`) was withdrawn after Charles's and Gary's reviews. It is an on-demand worker, missing in 20 of 60 boots, and a respawn reads as late. The published comparison needs a readiness time measured identically under systemd and schema-init.

## Goals
- Three CLOCK_BOOTTIME timestamps per boot, taken the same way under both inits:
  - `ready_wayland`: first successful Wayland connection
  - `ready_shell`: first reply to `org.freedesktop.DBus.Peer.Ping` from `org.kde.plasmashell` on the session bus
  - `ready_frame`: compositor presentation feedback for the probe's first frame
- Collected by `bench-metrics`; `ready_frame` required by `bench-summary`.

## Non-goals / limits (stated in any write-up)
- Input responsiveness is not measured: a presented frame does not prove the desktop accepts input.
- plasmashell may answer Ping before its containments are drawn.
- Camera-based power-on → usable validation is a later, separate check.

## Approaches
1. **Chosen:** C Wayland client launched from a `~/.config/plasma-workspace/env/` script. Both inits source those scripts before the compositor starts (stock: startplasma-wayland; schema: `distros/fedora-kde/scripts/plasma-session-start.sh`), so the launch point is shared.
2. XDG autostart: rejected. schema fires autostart from its own runner, stock from systemd's generator; the probe would time the launcher.
3. Bus-only (Gary): kept as `ready_shell`, rejected as the whole probe: registration is not drawing.
4. External camera: later validation.

## Design
- `tests/livetest/bench-ready.c`, libwayland-client only; xdg-shell and presentation-time glue generated with wayland-scanner at build time. Built on blakbox (Fedora 44, same libwayland as the targets).
- Started by `00-bench-ready.sh` (`setsid -f`, returns at once). Polls `$XDG_RUNTIME_DIR/wayland-0` (or `$WAYLAND_DISPLAY`) for up to 300 s.
- Ping via `gdbus call --session` polled from the probe (fork/exec), every 100 ms, after the Wayland connection; the window is mapped only after Ping succeeds (Charles's sequence: compositor → shell → test app → presented).
- 64×64 xdg_toplevel with a wl_shm buffer; on `wp_presentation_feedback.presented`, records CLOCK_BOOTTIME, destroys the window, exits. On `discarded`, commits again.
- Output: `$XDG_RUNTIME_DIR/bench-ready`, `key=seconds` lines; written atomically (tmp + rename).
- `bench-metrics` reads `/run/user/*/bench-ready` (as root) and prints `ready_wayland= ready_shell= ready_frame=` (`-` if absent).
- Installed on a bench box only for the run (binary in `/usr/local/bin`, env script in the autologin user's env dir), removed afterwards.

## Left to the builder
Exact poll intervals, buffer colour, error output.
