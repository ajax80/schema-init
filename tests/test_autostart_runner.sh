#!/bin/sh
# schema-autostart-runner must hand autostart entries the compositor's
# WAYLAND_DISPLAY when plasmashell is slow (first login on a fresh install took
# >20 s; the wizard launched with no display and yad never drew, #486), and
# fall back to kwin's socket when plasmashell never comes.
# Runs in a user+pid namespace so the host's own plasmashell is invisible.
# SCHEMA_RUNNER_TICK=0.05 shrinks the runner's 20 s socket grace to 2 s.
set -eu
HERE=$(cd "$(dirname "$0")/.." && pwd)
RUNNER="$HERE/distros/fedora-kde/scripts/schema-autostart-runner.sh"
# Docker's default seccomp profile refuses user namespaces.
unshare -r -p -f --mount-proc true 2>/dev/null \
    || { echo "SKIP: autostart runner (no unprivileged pid namespace)"; exit 0; }
T=$(mktemp -d)
trap '[ -n "${KEEP:-}" ] && echo "kept $T" || rm -rf "$T"' EXIT

mkdir -p "$T/home/.config/autostart" "$T/home/.local/bin" "$T/run" "$T/bin" "$T/xdg/autostart"
chmod 700 "$T/run"
printf '#!/bin/sh\nexit 0\n' > "$T/home/.local/bin/schema-plasma-watchdog.sh"
chmod +x "$T/home/.local/bin/schema-plasma-watchdog.sh"
# A script, not a copy of sleep: multi-call coreutils picks its applet from argv[0].
printf '#!/bin/sh\nwhile :; do sleep 1; done\n' > "$T/bin/plasmashell"
chmod +x "$T/bin/plasmashell"
printf '[Desktop Entry]\nType=Application\nExec=sh -c "env > %s/seen"\n' "$T" \
    > "$T/home/.config/autostart/probe.desktop"

# $1: shell snippet run in the background beside the runner
run() {
    rm -f "$T/seen"
    unshare -r -p -f --mount-proc env -i PATH="$PATH" HOME="$T/home" XDG_RUNTIME_DIR="$T/run" XDG_CONFIG_DIRS="$T/xdg" SCHEMA_X11_DIR="$T/x11" \
        SCHEMA_RUNNER_TICK=0.05 T="$T" LISTEN="${LISTEN:-}" SCHEMA_SYSTEMD_USER_DIRS="${SDIRS:-$T/sd}" RUNNER="$RUNNER" SETUP="$1" WAITFOR="${2:-}" sh -c '
        (eval "$SETUP") &
        "$RUNNER"
        i=0; while [ ! -s "$T/seen" ] && [ $i -lt 50 ]; do sleep 0.2; i=$((i+1)); done
        # the namespace dies with this shell, taking launches not yet run with it
        i=0; while [ -n "$WAITFOR" ] && [ ! -e "$WAITFOR" ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done
        sleep 0.3
    '
}

fail=0
run 'sleep 3; WAYLAND_DISPLAY=wayland-ps exec "$T/bin/plasmashell"'
grep -qx 'WAYLAND_DISPLAY=wayland-ps' "$T/seen" 2>/dev/null \
    || { echo "FAIL: slow plasmashell: entry did not get its WAYLAND_DISPLAY"; fail=1; }

mkdir -p "$T/x11"
# kwin listens on X3; a newer X8 that another X server holds (a dead attempt's,
# the user's Xvnc) must not be taken for kwin's.
ln -s "$(command -v python3)" "$T/bin/kwin_wayland"
LISTEN='import socket,sys,time
for p in sys.argv[1:]:
    s=socket.socket(socket.AF_UNIX); s.bind(p); s.listen(1); globals().setdefault("k",[]).append(s)
time.sleep(30)'
# A second, newer kwin (a nested test compositor) serves X9: the runner follows
# the session's kwin, which plasma-session-start.sh records.
run '"$T/bin/kwin_wayland" -c "$LISTEN" "$T/x11/X3" "$T/run/wayland-7" & echo $! > "$T/run/schema-kwin.pid"; sleep 0.5; python3 -c "$LISTEN" "$T/x11/X8" & "$T/bin/kwin_wayland" -c "$LISTEN" "$T/x11/X9" & wait' 
grep -qx 'WAYLAND_DISPLAY=wayland-7' "$T/seen" 2>/dev/null \
    || { echo "FAIL: no plasmashell: entry did not get kwin's socket"; fail=1; }
grep -qx 'DISPLAY=:3' "$T/seen" 2>/dev/null \
    || { echo "FAIL: no plasmashell: entry did not get kwin's X display"; fail=1; }

LOG="$T/home/.local/state/schema-user/log/autostart-runner.log"
[ "$(grep -c '^=== runner start' "$LOG" 2>/dev/null)" = 2 ] \
    || { echo "FAIL: log does not keep both logins ($LOG)"; fail=1; }

# System entries (XDG_CONFIG_DIRS) run too, as stock Plasma runs them; a user
# file of the same name overrides one; X-systemd-skip is ignored (no systemd
# --user unit starts those here); X-KDE-autostart-condition is honoured.
# sh -c: entries sharing one program (touch) would trip the runner's skip-running check
mark() { printf '[Desktop Entry]\nType=Application\nExec=sh -c "touch %s/launched-%s"\n%b' "$T" "$1" "${2:-}"; }
# X-systemd-skip entries run only if a stock session unit runs their program:
# sysprog is wanted (through a nested target), lsprog has a unit nothing wants.
for p in sysprog lsprog dropprog tmplprog envprog; do printf '#!/bin/sh\ntouch "%s/launched-%s"\n' "$T" "$p" > "$T/bin/$p"; chmod +x "$T/bin/$p"; done
mkdir -p "$T/sd/plasma-core.target.wants"
printf '[Unit]\nRequires=plasma-core.target\n' > "$T/sd/plasma-workspace-wayland.target"
printf '[Service]\nExecStart=/usr/bin/sysprog --x\n' > "$T/sd/plasma-sysprog.service"
ln -s ../plasma-sysprog.service "$T/sd/plasma-core.target.wants/plasma-sysprog.service"
printf '[Service]\nExecStart=-/usr/libexec/lsprog\n' > "$T/sd/lsprog.service"
# Also pulled in by stock: a drop-in Wants=, a template instance, and an entry
# whose Exec starts with env and a variable.
mkdir -p "$T/sd/plasma-workspace-wayland.target.d"
printf '[Unit]\nWants=dropprog.service\n' > "$T/sd/plasma-workspace-wayland.target.d/x.conf"
printf '[Service]\nExecStart=/usr/bin/dropprog\n' > "$T/sd/dropprog.service"
printf '[Service]\nExecStart=/usr/bin/tmplprog %%i\n' > "$T/sd/tmpl@.service"
ln -s ../tmpl@.service "$T/sd/plasma-core.target.wants/tmpl@inst.service"
printf '[Service]\nExecStart=/usr/bin/envprog\n' > "$T/sd/envprog.service"
ln -s ../envprog.service "$T/sd/plasma-core.target.wants/envprog.service"
for p in dropprog tmplprog; do printf '[Desktop Entry]\nType=Application\nExec=%s\nX-systemd-skip=true\n' "$T/bin/$p" > "$T/xdg/autostart/$p.desktop"; done
printf '[Desktop Entry]\nType=Application\nExec=env FOO=1 "%s"\nX-systemd-skip=true\n' "$T/bin/envprog" > "$T/xdg/autostart/envprog.desktop"
printf '[Desktop Entry]\nType=Application\nExec=%s\nX-systemd-skip=true\n' "$T/bin/sysprog" > "$T/xdg/autostart/sys.desktop"
printf '[Desktop Entry]\nType=Application\nExec=%s\nX-systemd-skip=true\n' "$T/bin/lsprog" > "$T/xdg/autostart/ls.desktop"
mark over > "$T/xdg/autostart/over.desktop"
printf '[Desktop Entry]\nHidden=true\n' > "$T/home/.config/autostart/over.desktop"
mark condoff 'X-KDE-autostart-condition=testrc:G:K:false\n' > "$T/xdg/autostart/condoff.desktop"
mark condon 'X-KDE-autostart-condition=testrc:G:K:true\n' > "$T/xdg/autostart/condon.desktop"
mark condshort 'X-KDE-autostart-condition=testrc:G:K\n' > "$T/xdg/autostart/condshort.desktop"
printf '[Desktop Entry]\nType=Application\nExec=plasmashell\n' > "$T/xdg/autostart/org.kde.plasmashell.desktop"
if command -v kreadconfig6 >/dev/null; then
    printf '[G]\nK=true\n' > "$T/home/.config/testrc2"
    mark condrc 'X-KDE-autostart-condition=testrc2:G:K:false\n' > "$T/xdg/autostart/condrc.desktop"
fi
rm -f "$T"/launched-*
run 'WAYLAND_DISPLAY=wayland-ps exec "$T/bin/plasmashell"' "$T/launched-sysprog"
[ -e "$T/launched-sysprog" ] || { echo "FAIL: X-systemd-skip entry a stock session unit runs did not launch"; fail=1; }
[ ! -e "$T/launched-lsprog" ] || { echo "FAIL: X-systemd-skip entry no stock session unit runs was launched"; fail=1; }
for p in dropprog tmplprog envprog; do
    [ -e "$T/launched-$p" ] || { echo "FAIL: X-systemd-skip entry $p, which stock runs, did not launch"; fail=1; }
done
grep -q "skip systemd-skip ls.desktop" "$LOG" || { echo "FAIL: skipped systemd-skip entry not logged"; fail=1; }
# No Plasma session target among the units (the dir exists, as
# /etc/systemd/user always does): nothing else would start these entries.
rm -f "$T"/launched-*
mkdir -p "$T/none"
SDIRS="$T/none" run 'WAYLAND_DISPLAY=wayland-ps exec "$T/bin/plasmashell"' "$T/launched-lsprog"
[ -e "$T/launched-lsprog" ] || { echo "FAIL: with no systemd user units, an X-systemd-skip entry did not launch"; fail=1; }
[ ! -e "$T/launched-over" ] || { echo "FAIL: user Hidden=true file did not override the system entry"; fail=1; }
[ ! -e "$T/launched-condoff" ] || { echo "FAIL: entry whose condition defaults false launched"; fail=1; }
[ -e "$T/launched-condshort" ] || { echo "FAIL: entry with a 3-field condition did not launch"; fail=1; }
[ -e "$T/launched-condon" ] || { echo "FAIL: entry whose condition defaults true did not launch"; fail=1; }
if command -v kreadconfig6 >/dev/null; then
    [ -e "$T/launched-condrc" ] || { echo "FAIL: condition set true in the user's rc file did not launch"; fail=1; }
fi
grep -q "skip plasmashell org.kde.plasmashell.desktop" "$LOG" \
    || { echo "FAIL: runner did not leave plasmashell alone"; fail=1; }
rm -f "$T/xdg/autostart/"*.desktop "$T/home/.config/autostart/over.desktop"

# "skip running" means running for this user: another uid's copy of the same
# program (root's, sddm's, a second login's) must not stop it starting here.
# Needs subordinate uids (newuidmap) to have a second user in the namespace.
if unshare -r --map-auto -p -f --mount-proc true 2>/dev/null; then
    chmod 755 "$T" "$T/bin"
    printf '#!/bin/sh\ntouch "%s/launched.$(id -u)" 2>/dev/null\nwhile :; do sleep 1; done\n' "$T" > "$T/bin/agent"
    chmod 755 "$T/bin/agent"
    printf '[Desktop Entry]\nType=Application\nExec=%s/bin/agent\n' "$T" > "$T/home/.config/autostart/agent.desktop"
    # a different program whose path starts with the agent's, run with the
    # agent's path as its argument
    printf '#!/bin/sh\nwhile :; do sleep 1; done\n' > "$T/bin/agent-helper"
    chmod 755 "$T/bin/agent-helper"
    # $1: uid to run a copy of $2 (default: the agent) as before the runner starts
    run_agent() {
        rm -f "$T"/launched.* "$T/seen" "$T/agent-up"
        : > "$LOG"
        unshare -r --map-auto -p -f --mount-proc env -i PATH="$PATH" HOME="$T/home" XDG_RUNTIME_DIR="$T/run" XDG_CONFIG_DIRS="$T/xdg" SCHEMA_X11_DIR="$T/x11" \
            SCHEMA_RUNNER_TICK=0.05 T="$T" RUNNER="$RUNNER" AS="$1" PRE="${2:-$T/bin/agent}" sh -c '
            WAYLAND_DISPLAY=wayland-ps "$T/bin/plasmashell" &
            setpriv --reuid "$AS" --regid "$AS" --clear-groups $PRE &
            # the copy is up, and (the agent as uid 0) has written its marker, before the runner looks
            i=0; until pgrep -U "$AS" -f "$PRE" >/dev/null && { [ "$AS" != 0 ] || [ "$PRE" != "$T/bin/agent" ] || [ -e "$T/launched.0" ]; }; do
                [ $i -lt 50 ] || exit 0; sleep 0.1; i=$((i+1))
            done
            : > "$T/agent-up"
            rm -f "$T"/launched.*
            "$RUNNER"
            [ "$AS" = 0 ] && [ "$PRE" = "$T/bin/agent" ] && exit 0      # nothing should launch: the log says so
            i=0; while [ ! -e "$T/launched.0" ] && [ $i -lt 25 ]; do sleep 0.2; i=$((i+1)); done
        '
    }
    run_agent 1000
    [ -e "$T/agent-up" ] || { echo "FAIL: the other user's copy never started"; fail=1; }
    [ -e "$T/launched.0" ] || { echo "FAIL: another user's copy of an autostart program stopped it starting"; fail=1; }
    run_agent 0
    [ -e "$T/agent-up" ] || { echo "FAIL: the user's own copy never started"; fail=1; }
    [ ! -e "$T/launched.0" ] && grep -q "skip running agent.desktop" "$LOG" \
        || { echo "FAIL: the user's own running copy did not skip the launch"; fail=1; }
    run_agent 0 "$T/bin/agent-helper $T/bin/agent"
    [ -e "$T/agent-up" ] || { echo "FAIL: agent-helper never started"; fail=1; }
    [ -e "$T/launched.0" ] || { echo "FAIL: a running program whose path starts with the entry's or naming it counted as the entry"; fail=1; }
else
    echo "SKIP: autostart runner, other user's process (no subordinate uids)"
fi

[ $fail -eq 0 ] && echo "PASS: autostart runner waits for plasmashell, falls back to kwin socket, runs system entries, skips only its own user's copy of the same program"
exit $fail
