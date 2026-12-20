#!/bin/sh
# schema-init GUI session launcher — DIRECT-LAUNCH model.
#
# 2026-09-16 (Claire): replaced `startplasma-wayland` with a direct
# kwin_wayland + plasmashell launch. startplasma-wayland's bring-up depends on
# the reclaimed session-bus org.freedesktop.systemd1 shim (StartUnit cascade)
# and xdg-desktop-portal (impl.portal.desktop.kde) activation ORDERING; under
# schema-init (no `systemd --user`) that cascade intermittently mis-orders and
# kwin never finishes coming up -> black screen forever (~1-in-N boots: the hung
# boot 2026-09-16 10:06 vs the clean 10:07 differed ONLY here — kwin never
# requested org.kde.NightTime, KSplash/portal never completed). Every
# hand-recovery in the 2026-09-15 fight used this direct launch and it never
# once hung, because it bypasses startplasma/ksmserver and the racing dbus
# cascade. Cost: no ksmserver session save/restore; the pieces it used to
# provide (env.d replay, PipeWire, KDE daemons, XDG-autostart) are launched
# explicitly below. See project_schema_logind_seat_devices.md /
# project_schema_dbus_session_portal_stall.md.

# Load system and user profiles (PATH, XDG_DATA_DIRS, etc.)
if [ -f /etc/profile ]; then
    . /etc/profile
fi
if [ -f "$HOME/.profile" ]; then
    . "$HOME/.profile"
elif [ -f "$HOME/.bash_profile" ]; then
    . "$HOME/.bash_profile"
fi

# schema-init has no PAM/login step, so SHELL is otherwise inherited as
# /bin/bash from dbus-run-session; set it from passwd here (the session root) so
# the whole tree inherits it. Guard against empty getent so SHELL is never "".
_uid=$(id -u)
_sh="$(getent passwd "$(id -un)" | cut -d: -f7)"
[ -n "$_sh" ] && export SHELL="$_sh"

# Replay the session env startplasma-wayland would normally source:
# ~/.config/plasma-workspace/env/*.sh — HOME (00), XDG_MENU_PREFIX/CONFIG_DIRS
# to avoid the ksycoca-rebuild war (05), XAUTHORITY (06), flatpak XDG_DATA_DIRS,
# ssh-agent sock, environment.d(5) replay (zzz), XDG_DATA_DIRS dedup (zzzz) —
# and fire the XDG-autostart runner (zz-schema-autostart.sh ->
# schema-autostart-runner.sh: xauth cookie merge, ssh key, ~/.config/autostart
# sweep, plasmashell watchdog). Sourced in glob (lexical) order, exactly as
# startplasma iterates them. NB: 06 deliberately does NOT export DISPLAY, so
# kwin's platform autodetect is not tricked into nested-X11.
_envdir="$HOME/.config/plasma-workspace/env"
if [ -d "$_envdir" ]; then
    for _f in "$_envdir"/*.sh; do
        [ -f "$_f" ] && . "$_f"
    done
    unset _f
fi
# Installer boxes ship the same hooks system-wide; a per-user file of the same
# name wins.
_sysenv=/usr/local/lib/schema/plasma-env
if [ -d "$_sysenv" ]; then
    for _f in "$_sysenv"/*.sh; do
        [ -f "$_f" ] && [ ! -f "$_envdir/${_f##*/}" ] && . "$_f"
    done
    unset _f
fi
unset _sysenv
# Installer boxes never get the per-user hooks; replay environment.d anyway.
[ -f "$_envdir/zzz-environment-d.sh" ] || { [ -f /usr/local/lib/schema/zzz-environment-d.sh ] && . /usr/local/lib/schema/zzz-environment-d.sh; }

# Qt routes qWarning/qCritical to the journal socket when /run/systemd/journal/
# socket exists (it does -- schema-init's journal-sink owns it), NOT to stderr.
# Every Qt abort in this session was therefore SILENT in this log: the real
# message for the 2026-09-22 black screen ("kf.dbusaddons: DBus session bus not
# found") only appeared once stderr logging was forced by hand, after the dead
# broker had already been misdiagnosed as a stale plasmashell-shim. Force it so
# the next failure names itself here. (Crystal 2026-09-22)
export QT_FORCE_STDERR_LOGGING=1

# Compositor: direct kwin_wayland on the DRM backend. --drm forces the DRM
# platform (never the DISPLAY-autodetect nested-X11 trap); KWIN_DRM_DEVICES
# (=/dev/dri/card1, from the autologin env) selects the KMS node. Running
# outside any cgroup session-scope, sd_pid_get_session returns -ENODATA, so kwin
# skips schema-logind's incomplete Properties.Get(ss) seat path and opens the
# card directly. No trailing app arg — plasmashell is launched separately below
# (a kwin-argv-launched plasmashell crash-looped in testing; standalone is
# stable). kwin's stderr (kwin_*.debug rules from the autologin env) -> debug log.
# Attempt 1's reason (2026-09-24): /dev/char/226:1 missing + renderD128 EACCES.
# nvidia-drm registers the card after schema-udev writes its ready file, and
# the autologin's `udevadm settle` is systemd's (fails instantly), so kwin ran
# ~1s before schema-udev created the /dev/char link and uaccess ACL. Wait for both.
DRM="${KWIN_DRM_DEVICES:-/dev/dri/card1}"
for _ in $(seq 1 150); do
    if [ -r "$DRM" ] && [ -w "$DRM" ]; then
        [ -e "/dev/char/$(printf '%d:%d' $(stat -c '0x%t 0x%T' "$DRM"))" ] && break
    fi
    sleep 0.1
done
# startplasma-wayland's job: kwin falls back to XKB_DEFAULT_* for a user with no
# layout of their own, so without this a UK install typed US (2026-12-20). What
# the user set wins, but a variant means nothing without its layout, so those two
# go together. One call, one timeout: a stuck schema-logind must not hold up kwin.
_schema_xkb_defaults() {
    [ -n "${XKB_DEFAULT_LAYOUT:-}" ] && return 0
    _x=$(timeout 3 busctl --system get-property org.freedesktop.locale1 /org/freedesktop/locale1 \
        org.freedesktop.locale1 X11Layout X11Variant X11Model X11Options 2>/dev/null |
        sed -n 's/^s "\([A-Za-z0-9_.,:+()/-]*\)"$/=\1/p')
    if [ "$(printf '%s\n' "$_x" | grep -c '^=')" != 4 ]; then
        echo "plasma-session-start: no usable system keyboard layout from locale1; kwin picks its own" >&2
        unset _x
        return 0
    fi
    _l=$(printf '%s\n' "$_x" | sed -n '1s/^=//p')
    _v=$(printf '%s\n' "$_x" | sed -n '2s/^=//p')
    _m=$(printf '%s\n' "$_x" | sed -n '3s/^=//p')
    _o=$(printf '%s\n' "$_x" | sed -n '4s/^=//p')
    if [ -n "$_l" ]; then
        export XKB_DEFAULT_LAYOUT="$_l" XKB_DEFAULT_VARIANT="$_v"
        [ -z "$_m" ] || export XKB_DEFAULT_MODEL="${XKB_DEFAULT_MODEL-$_m}"
        [ -z "$_o" ] || export XKB_DEFAULT_OPTIONS="${XKB_DEFAULT_OPTIONS-$_o}"
    fi
    unset _x _l _v _m _o
}
_schema_xkb_defaults
# Every boot's first session attempt exits rc=1 and the respawn succeeds; the
# truncating redirect below erased attempt 1's reason. Keep the prior log.
[ -f "$HOME/kwin-debug.log" ] && mv -f "$HOME/kwin-debug.log" "$HOME/kwin-debug.log.prev"
# Touched before kwin starts: only an X socket newer than this can be kwin's.
# The pid file tells the autostart runner which kwin is this session's.
_kwin_mark="${XDG_RUNTIME_DIR:-/tmp}/schema-kwin-start"
: > "$_kwin_mark"
/usr/bin/kwin_wayland --drm --xwayland >"$HOME/kwin-debug.log" 2>&1 &
KWIN=$!
echo "$KWIN" > "${XDG_RUNTIME_DIR:-/tmp}/schema-kwin.pid"
# schema-dbus-session-run.sh's broker-health watchdog kills this script's PID
# with a plain TERM when the session bus dies mid-session -- but a bare
# `kill` on a shell process doesn't propagate to backgrounded children, so
# without this trap kwin was left orphaned and running (still holding the
# card) while the bus and everything depending on it was gone -- the exact
# stuck state hand-recovered twice on 2026-09-22 (both SP4 cutover reboots).
# Killing kwin here makes `wait $KWIN` below return, so the script exits
# normally and the outer autologin loop's respawn actually takes over.
trap 'kill "$KWIN" 2>/dev/null' TERM INT HUP
i=0
while [ $i -lt 60 ]; do
    [ -S "${XDG_RUNTIME_DIR}/wayland-0" ] && break
    sleep 0.5
    i=$((i+1))
done
export WAYLAND_DISPLAY=wayland-0

# kwin --xwayland owns an X socket from the start and runs Xwayland on the first
# connection; stock's kwin_wayland_wrapper exports DISPLAY to the whole session.
# Without it every X11 client (kaccess, xembedsniproxy, xwaylandvideobridge, an
# X-only app from the menu) exited at once (2026-12-08 DBox). Exported only now,
# after kwin started: see the 06 env hook note on nested X11.
# The X display kwin ($1) serves, from processes, never from socket names or
# ages: a stale socket from a dead attempt or the user's own X server can be
# newer than kwin's (r3 review R3-07). Once kwin has started Xwayland, its
# child's command line names the display. Before that (Xwayland starts on the
# first X client) kwin holds the listening socket itself, but Fedora's kwin
# has cap_sys_nice, so its fds are root's to read. Then: a socket still
# listening has a live holder, one held by any process we can read is not
# kwin's, and what remains, owned by this user and made after this kwin
# started ($4, a file touched just before it), is: a previous attempt's kwin,
# still shutting down, is as unreadable as this one. Two left: with $4,
# both are this kwin's, since kwin 6.8 also makes an Xwayland init display
# (-initfd, only for its own startup client) right after the real one; the
# first made (lower socket inode, not lower number: a freed lower number can
# go to the second) is the real one. Taking the init display hung every X
# client (2026-12-10 blakbox). Without $4, or three left: no guess.
# $2 /proc, $3 the X socket dir, for tests.
_schema_kwin_xdisplay() {
    _p=${2:-/proc} _d=${3:-/tmp/.X11-unix}
    for _c in "$_p"/[0-9]*; do
        read -r _ _cm _ _pp _ 2>/dev/null < "$_c/stat" || continue
        [ "$_cm" = "(Xwayland)" ] && [ "$_pp" = "$1" ] || continue
        _x=$(tr '\0' '\n' < "$_c/cmdline" 2>/dev/null | grep -m1 '^:[0-9][0-9]*$') && { echo "$_x"; return 0; }
    done
    _found='' _fi='' _cnt=0
    for _l in $(awk -v d="$_d/X" 'FNR > 1 && $4 == "00010000" && index($8, d) == 1 {
            n = substr($8, length(d) + 1); if (n ~ /^[0-9]+$/) print $7 ":" n }' "$_p/net/unix" 2>/dev/null); do
        _n=${_l#*:}
        [ -n "$(find "$_d" -maxdepth 1 -name "X$_n" -type s -user "${_uid:-$(id -u)}" ${4:+-newer "$4"} 2>/dev/null)" ] || continue
        _h=$(find "$_p"/[0-9]*/fd -lname "socket:\[${_l%%:*}\]" 2>/dev/null | sed "s|^$_p/||; s|/.*||" | sort -u)
        [ -z "$_h" ] || [ "$_h" = "$1" ] || continue
        _cnt=$((_cnt + 1))
        [ "$_cnt" -eq 1 ] || { [ -n "${4:-}" ] && [ "$_cnt" -eq 2 ]; } || return 1
        [ -z "$_fi" ] || [ "${_l%%:*}" -lt "$_fi" ] || continue
        _found=":$_n" _fi=${_l%%:*}
    done
    [ -n "$_found" ] && echo "$_found"
}
i=0
while [ $i -lt 60 ]; do
    _x=$(_schema_kwin_xdisplay "$KWIN" "" "" "$_kwin_mark") && { export DISPLAY="$_x"; break; }
    sleep 0.5
    i=$((i+1))
done
[ -n "${DISPLAY:-}" ] || echo "plasma-session-start: kwin made no X socket in 30 s; DISPLAY unset, X11 clients will fail" >&2
unset _x

# PipeWire stack. Normally systemd --user units; with schema-init as PID 1
# nothing provides the pipewire-0 socket -> no audio and kpipewire spins. Start
# in-session (seat access -> real ALSA sinks). Guarded: skip if already running.
if [ -x /usr/bin/pipewire ] && ! pgrep -U "$_uid" -x pipewire >/dev/null 2>&1; then
    /usr/bin/pipewire &
    sleep 1
    /usr/bin/wireplumber &
    sleep 1
    /usr/bin/pipewire-pulse &
fi
i=0
while [ $i -lt 20 ]; do
    [ -S "${XDG_RUNTIME_DIR}/pipewire-0" ] && break
    sleep 0.5
    i=$((i+1))
done
sleep 1

# Shell. plasmashell-shim (LD_PRELOAD=mock_sd.so, fakes sd_booted so
# plasmashell doesn't idle-spin on absent systemd --user) crash-aborts on
# every automatic boot post-SP4 (silent abort, no stderr) -- schema-dbus now
# emulates enough of org.freedesktop.systemd1.Manager that plain plasmashell
# runs fine without the fake; schema-plasma-watchdog.sh's fallback respawn
# (plain plasmashell, no shim) proved this live 2026-09-22, stable 15+ min.
# Launch bare directly instead of waiting on the watchdog's ~60-90s recovery.
#
# kactivitymanagerd must own its bus name BEFORE plasmashell starts: plasmashell
# calls org.kde.ActivityManager immediately, and if nobody owns it yet the bus
# activates a second instance alongside the direct launch below. The loser
# never claims the name but keeps the stats database open; the two lock each
# other and plasmashell's main thread spins re-querying a locked database
# (taskbar dead; 2026-10-10 blakbox, 1.6M "database is locked"/hour).
if [ -x /usr/libexec/kactivitymanagerd ] && ! busctl --user status org.kde.ActivityManager >/dev/null 2>&1; then
    pgrep -U "$_uid" -x kactivitymanage >/dev/null 2>&1 || /usr/libexec/kactivitymanagerd &
    i=0
    while [ $i -lt 20 ]; do
        busctl --user status org.kde.ActivityManager >/dev/null 2>&1 && break
        sleep 0.25
        i=$((i+1))
    done
fi
# A first-run panel cut short (a shutdown while plasmashell was still building
# it, as the first-boot wizard's "Switch and restart" can do) is saved
# half-made and plasmashell reuses that file at every login. The cut leaves an
# applet section with no plugin= (or a panel with no applets at all) and never
# gets as far as the clock; asking for both keeps a lived-in desktop with a
# stray orphan group from ever being reset. Set aside (kept, timestamped) so
# plasmashell builds the default panel again. Not caught: a cut after the tray
# applet but before the tray's own containment (an empty tray, clock present).
_schema_heal_layout() {
    [ -f "$1" ] || return 0
    awk '
        function check() { if (inapp && !hasplug) cut = 1 }
        /^\[/ {
            check(); inapp = 0; cont = ""
            h = $0; gsub(/[\[\]]/, " ", h); n = split(h, w, " ")
            if (n == 2 && w[1] == "Containments") cont = w[2]
            if (n == 4 && w[1] == "Containments" && w[3] == "Applets") { inapp = 1; hasapp[w[2]] = 1 }
            hasplug = 0; next
        }
        /^plugin=/ { hasplug = 1 }
        cont != "" && $0 == "plugin=org.kde.panel" { panel[cont] = 1 }
        $0 == "plugin=org.kde.plasma.digitalclock" { clock = 1 }
        END { check(); for (c in panel) if (!(c in hasapp)) cut = 1; exit (cut && !clock) ? 0 : 1 }
    ' "$1" || return 0
    mv "$1" "$1.broken-$(date +%Y%m%d%H%M%S)" &&
        echo "plasma-session-start: half-built panel layout set aside ($1.broken-*); plasmashell will rebuild the default" >&2
}
# Healing only here, where no plasmashell is up: moving the file out from under
# a running one would have it save a near-empty layout of its own.
_schema_start_plasmashell() {
    pgrep -U "$_uid" -x plasmashell >/dev/null && return 0
    _schema_heal_layout "${SCHEMA_LAYOUT:-$HOME/.config/plasma-org.kde.plasma.desktop-appletsrc}"
    "${PLASMASHELL:-/usr/bin/plasmashell}" &
}
_schema_start_plasmashell


# KDE session daemons ksmserver/startplasma normally start. Their
# /etc/xdg/autostart entries carry X-systemd-skip=true, so the KDE autostart
# fallback skips them too -> no ksycoca service daemon (kded6), no power
# management, no global shortcuts, no polkit auth prompts. Start in-session so
# they inherit the logind session (polkit-kde needs it to resolve its subject).
# Guarded against doubles (each is also a single-instance bus name): this
# user's copy (real uid, as the autostart runner checks), matched as argv[0],
# not any command line that merely mentions the path.
#
# kactivitymanagerd (above, before plasmashell) and xdg-desktop-portal-kde are launched here too, not left
# to D-Bus activation: both have .service files under
# /usr/share/dbus-1/services, but an activated child only inherits
# schema-dbus's own process environ (see sdbus_activate_build_env in
# sdbus_activate.h), and that environ can be missing DBUS_SESSION_BUS_ADDRESS
# depending on how the broker itself was started (schema-dbus-session-run.sh
# always exports it first, but a hand-restarted broker may not) -- the
# activated child then can't reach dbus_bus_get(DBUS_BUS_SESSION) and exits
# before claiming its name. Direct launch here sidesteps that: it inherits
# this script's own env, which is always correct. Found 2026-09-22 (first
# reboot of the SP4 session-bus cutover): without kactivitymanagerd,
# plasmashell aborted shell load; without xdg-desktop-portal-kde,
# xdg-desktop-portal silently fell back to the gtk backend, breaking every
# KDE-only portal interface (InputCapture, ScreenCast, GlobalShortcuts,
# Clipboard, Wallpaper, RemoteDesktop, Usb) -- e.g. deskflow-core's
# InputCapture call failed with UnknownMethod.
for _svc in /usr/bin/kded6 \
            /usr/libexec/org_kde_powerdevil \
            /usr/libexec/kglobalacceld \
            /usr/libexec/kf6/polkit-kde-authentication-agent-1 \
            /usr/libexec/xdg-desktop-portal-kde; do
    _re="^$(printf '%s' "$_svc" | sed 's/[][\\.*^$+?(){}|]/\\&/g')( |\$)"
    [ -x "$_svc" ] && ! pgrep -U "$_uid" -f "$_re" >/dev/null 2>&1 && "$_svc" &
done

# xdg-desktop-portal probes its backends ONCE at startup and never re-probes.
# If anything activates it before kwin's socket exists (2026-09-23 boot: a
# crashed first session attempt, respawn, frontend activated ~0.1s into the new
# bus), portal-kde can't open a display, exits before claiming its name, and the
# frontend serves only its built-ins for the whole session -- no InputCapture,
# deskflow-core crash-loops. Once portal-kde owns its name, restart a frontend
# that is missing InputCapture; the next caller re-activates it with the full set.
(
    _bus=org.freedesktop.DBus
    i=0
    while [ $i -lt 60 ]; do
        busctl --user status org.freedesktop.impl.portal.desktop.kde >/dev/null 2>&1 && break
        sleep 0.5
        i=$((i+1))
    done
    _pid=$(busctl --user call $_bus /org/freedesktop/DBus $_bus GetConnectionUnixProcessID \
        s org.freedesktop.portal.Desktop 2>/dev/null | cut -d' ' -f2)
    [ -n "$_pid" ] || exit 0
    busctl --user introspect org.freedesktop.portal.Desktop /org/freedesktop/portal/desktop 2>/dev/null \
        | grep -q org.freedesktop.portal.InputCapture && exit 0
    echo "plasma-session-start: portal frontend $_pid missing InputCapture, restarting" >&2
    kill "$_pid"
) &

# The session lives as long as the compositor. When kwin exits, the autologin
# loop re-evaluates its exit code (0 -> respawn, non-zero -> stop at console).
wait $KWIN
