#!/bin/bash
# schema-init Track B: classic XDG autostart sweep, user and system dirs.
# Plasma 6 defers ~/.config/autostart/*.desktop to xdg-desktop-autostart.target
# whenever sd_booted()==1 (now native via schema-init PR#10) -- but there is no
# `systemd --user` to run that target, so the entries are orphaned. We run the
# sweep ourselves. Launched from ~/.config/plasma-workspace/env/zz-schema-autostart.sh.

# Not /tmp: a first-login failure is only noticed after reboots that wipe it.
LOG_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/schema-user/log"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/autostart-runner.log"
# Appended, not truncated: the failing login is usually followed by good ones.
[ -f "$LOG" ] && tail -n 400 "$LOG" > "$LOG.tmp" && mv -f "$LOG.tmp" "$LOG"
echo "=== runner start $(date)" >> "$LOG"

# The env hooks start us before kwin exists, so the compositor's variables
# never reached us, and every entry launched without them: flatpak Kodi fell
# back to GBM and never showed, mpv lost its KWin rules. plasmashell started
# after kwin, so take them from it.
# A fresh install's first login took >20 s to bring plasmashell up; giving up
# then launched every entry with no display and the first-boot wizard never
# drew (#486). Past 20 s, settle for kwin's socket so a plasmashell that died
# at startup doesn't hold back the watchdog that respawns it.
TICK=${SCHEMA_RUNNER_TICK:-0.5}
_uid=$(id -u); _ps=""; _sock=""
for i in $(seq 1 600); do
    _ps=$(pgrep -x -u "$_uid" plasmashell | head -1)
    [ -n "$_ps" ] && break
    if [ "$i" -gt 40 ]; then
        for s in "${XDG_RUNTIME_DIR:-/run/user/$_uid}"/wayland-[0-9]*; do
            [ -S "$s" ] && { _sock=${s##*/}; break; }
        done
        [ -n "$_sock" ] && break
    fi
    sleep "$TICK"
done
echo "plasmashell=${_ps:-none} wayland-socket=${_sock:-none} after $i polls $(date)" >>"$LOG"
sleep 2
if [ -n "$_ps" ]; then
    while IFS= read -r -d '' _kv; do
        case "$_kv" in
            WAYLAND_DISPLAY=*|DISPLAY=*|XAUTHORITY=*) export "$_kv" ;;
        esac
    done < "/proc/$_ps/environ"
fi
[ -z "${WAYLAND_DISPLAY:-}" ] && [ -n "$_sock" ] && export WAYLAND_DISPLAY="$_sock"
# Without plasmashell's environ there is no DISPLAY either, and every X11 entry
# (xembedsniproxy, kaccess) died at launch: take the display kwin serves.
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
if [ -z "${DISPLAY:-}" ]; then
    # plasma-session-start.sh records the session's kwin: the newest kwin_wayland
    # could be a nested test compositor or an orphan from an earlier attempt.
    _rt=${XDG_RUNTIME_DIR:-/run/user/$_uid}
    _k=$(cat "$_rt/schema-kwin.pid" 2>/dev/null) _m=''
    # The start mark describes only the recorded kwin; with it the picker
    # breaks a tie, so a pgrep-found kwin goes without it.
    if [ "$(cat "/proc/$_k/comm" 2>/dev/null)" = kwin_wayland ]; then
        [ -e "$_rt/schema-kwin-start" ] && _m=$_rt/schema-kwin-start
    else
        _k=$(pgrep -n -u "$_uid" -x kwin_wayland)
    fi
    [ -n "$_k" ] && _x=$(_schema_kwin_xdisplay "$_k" "" "${SCHEMA_X11_DIR:-}" "$_m") && export DISPLAY="$_x"
fi
unset _ps _kv _sock _x _k _p _d _c _cm _pp _l _n _h _found _fi _cnt _rt _m

# No Xwayland cookie step: Plasma 6 kwin starts Xwayland on demand with no
# -auth and grants SI:localuser, so there is nothing to merge -- waiting for it
# only delayed every autostart app by 20s.

# ssh-agent on a fixed socket (matches env/ssh-agent-sock.sh) so git and
# Claude Code inherit a live agent. ssh-add -l: 0=keys, 1=running/empty, 2=no agent.
SSH_SOCK="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/ssh-agent.socket"
export SSH_AUTH_SOCK="$SSH_SOCK"
ssh-add -l >/dev/null 2>&1
if [ $? -eq 2 ]; then
    rm -f "$SSH_SOCK"
    ssh-agent -a "$SSH_SOCK" >/dev/null 2>&1 && echo "ssh-agent started at $SSH_SOCK" >>"$LOG"
else
    echo "ssh-agent already up at $SSH_SOCK" >>"$LOG"
fi
# load key unattended via KWallet (ksshaskpass prompts once, stores in wallet, silent after)
if [ ! -f ~/.ssh/id_ed25519 ]; then
    echo "no ssh key (~/.ssh/id_ed25519), skipping ssh-add" >>"$LOG"
elif ! ssh-add -l >/dev/null 2>&1; then
    SSH_ASKPASS=/usr/bin/ksshaskpass SSH_ASKPASS_REQUIRE=force ssh-add ~/.ssh/id_ed25519 </dev/null >>"$LOG" 2>&1 \
        && echo "ssh key loaded" >>"$LOG" || echo "ssh-add failed (wallet locked?)" >>"$LOG"
fi

_interp() {
    case "${1##*/}" in
        sh|bash|dash|zsh|env|python|python2|python3|perl|ruby|node) return 0 ;;
    esac
    return 1
}
# $1 is the program itself (argv[0], or an interpreter's first argument), not
# any word of a command line: `pgrep -f /usr/bin/foo` also matched
# /usr/bin/foobar, `less /usr/bin/foo` and shells that merely named it, and foo
# was never started. Compared as a string, so no regex escaping.
_running() {
    local pid a0 a1
    for pid in $(pgrep -U "$_uid"); do
        a0="" a1=""
        { IFS= read -r -d '' a0; IFS= read -r -d '' a1; } < "/proc/$pid/cmdline" 2>/dev/null
        _argmatch "$a0" "$1" && return 0
        _interp "$a0" && _argmatch "$a1" "$1" && return 0
    done
    return 1
}
# a bare name also matches the same program run by its path
_argmatch() {
    [ "$1" = "$2" ] && return 0
    case "$2" in */*) return 1 ;; esac
    [ "${1##*/}" = "$2" ]
}

shopt -s nullglob
# Programs stock Plasma starts from systemd --user units: what its session
# targets pull in (Wants=/Requires= and .wants/ dirs, through nested targets),
# by ExecStart basename; drop-ins and template instances count, as for systemd.
# Not followed: BindsTo=/Upholds= and socket, timer or path activation. An X-systemd-skip entry is one of those units' job on
# stock, so it runs here only if stock would run it: kaccess, baloo and the
# tray proxies do; localsearch-3 has a unit nothing wants and never ran on
# stock (r3 bench, 2026-12-09); at-spi's bus is D-Bus activated on demand, as
# schema-dbus does. Shells and env are left out: they name no program.
declare -A _stockprog
_stock_programs() {
    local -a q=(plasma-workspace-wayland.target default.target)
    local -A seen svc
    local u p d x e
    while [ ${#q[@]} -gt 0 ]; do
        u=${q[0]}; q=("${q[@]:1}")
        [ -n "${seen[$u]:-}" ] && continue
        seen[$u]=1
        for p in $_sdirs; do
            [ "$u" = plasma-workspace-wayland.target ] && [ -f "$p/$u" ] && _root_found=1
            for x in $(sed -n 's/^\(Wants\|Requires\)=//p' "$p/$u" "$p/$u.d"/*.conf 2>/dev/null); do
                case $x in *.target) q+=("$x") ;; *.service) svc[$x]=1 ;; esac
            done
            for d in "$p/$u.wants" "$p/$u.requires"; do
                for x in "$d"/*; do
                    x=${x##*/}
                    case $x in *.target) q+=("$x") ;; *.service) svc[$x]=1 ;; esac
                done
            done
        done
    done
    for u in "${!svc[@]}"; do
        case $u in *@?*.service) u=${u%%@*}@.service ;; esac
        for p in $_sdirs; do
            [ -f "$p/$u" ] || continue
            e=$(sed -n 's/^ExecStart=[-@:+!]*//p' "$p/$u" "$p/$u.d"/*.conf 2>/dev/null | grep . | tail -1)
            e=${e%% *}; e=${e##*/}
            case $e in ''|sh|bash|env|dash) ;; *) _stockprog[$e]=1 ;; esac
            break
        done
    done
}
_sdirs=${SCHEMA_SYSTEMD_USER_DIRS:-${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user /etc/systemd/user /usr/local/lib/systemd/user /usr/lib/systemd/user}
# Only a walk that found stock's session target, and programs under it, can say
# what stock runs; without one (plasma units missing or renamed) every entry
# runs, as before: skipping the polkit agent or powerdevil is worse.
_root_found=
_stock_programs
_have_units=
[ -n "$_root_found" ] && [ ${#_stockprog[@]} -gt 0 ] && _have_units=1

# The user's dir, then every system config dir (/etc/xdg): stock Plasma runs
# both, and without the system ones kaccess, DiscoverNotifier, kalendarac,
# xembedsniproxy and the rest never started here (2026-12-08 DBox bench). The
# first file of a name wins, so a user copy with Hidden=true turns one off.
declare -A _seen
IFS=: read -ra _cfgdirs <<< "${XDG_CONFIG_HOME:-$HOME/.config}:${XDG_CONFIG_DIRS:-/etc/xdg}"
_entries=()
for _d in "${_cfgdirs[@]}"; do _entries+=("$_d"/autostart/*.desktop); done
for f in "${_entries[@]}"; do
    name=${f##*/}
    [ -n "${_seen[$name]:-}" ] && continue
    _seen[$name]=1
    val() { grep -m1 "^$1=" "$f" | cut -d= -f2-; }

    t=$(val Type); [ -n "$t" ] && [ "$t" != "Application" ] && { echo "skip type=$t $name" >>"$LOG"; continue; }
    [ "$(val Hidden)" = "true" ] && { echo "skip hidden $name" >>"$LOG"; continue; }
    [ "$(val X-GNOME-Autostart-enabled)" = "false" ] && { echo "skip gnome-off $name" >>"$LOG"; continue; }

    only=$(val OnlyShowIn); notin=$(val NotShowIn)
    [ -n "$only" ]  && [[ ";$only;"  != *";KDE;"* ]] && { echo "skip onlyshowin $name" >>"$LOG"; continue; }
    [ -n "$notin" ] && [[ ";$notin;" == *";KDE;"* ]] && { echo "skip notshowin $name" >>"$LOG"; continue; }

    if [ "$(val X-systemd-skip)" = true ] && [ -n "$_have_units" ]; then
        # The program, past env, VAR=value and quotes: Exec=env FOO=1 "/usr/bin/x"
        _e=
        for _w in $(val Exec); do
            _w=${_w//\"/}
            case $_w in env|*=*) continue ;; esac
            _e=${_w##*/}; break
        done
        [ -n "${_stockprog[$_e]:-}" ] || { echo "skip systemd-skip $name (no stock session unit runs $_e)" >>"$LOG"; continue; }
    fi
    cond=$(val X-KDE-autostart-condition)
    if [ -n "$cond" ]; then
        IFS=: read -r _cf _cg _ck _cd <<< "$cond"
        # Plasma starts an entry whose condition it can't parse; so do we
        if [ -z "$_cf" ] || [ -z "$_ck" ] || [ -z "$_cd" ]; then
            :
        # --type bool answers in the exit status and prints nothing
        elif command -v kreadconfig6 >/dev/null 2>&1; then
            kreadconfig6 --file "$_cf" --group "$_cg" --key "$_ck" --default "$_cd" --type bool
        else
            case "${_cd,,}" in true|yes|on|1) ;; *) false ;; esac
        fi || { echo "skip condition $name ($cond)" >>"$LOG"; continue; }
    fi

    tryexec=$(val TryExec)
    [ -n "$tryexec" ] && ! command -v "$tryexec" >/dev/null 2>&1 && [ ! -x "$tryexec" ] && { echo "skip tryexec $name" >>"$LOG"; continue; }

    cmd=$(val Exec | sed 's/ *%[A-Za-z]//g')
    [ -z "$cmd" ] && continue

    set -f; set -- $cmd; set +f
    prog=$1
    _interp "$prog" && { shift; [ -n "$1" ] && prog=$1; }
    # `sh -c "sleep 5; exec foo"` left prog=-c, and `pgrep -f -- -c` matches
    # nearly any process, so such entries were always skipped as running. Use the
    # last exec target in the command; with none, launch without the check.
    case "$prog" in
        -*) prog=""
            case "$cmd" in
                *exec\ *) _t=${cmd##*exec }; _t=${_t#[\"\']}; prog=${_t%%[ ;&|\"\']*} ;;
            esac ;;
    esac
    key=${prog##*/}
    # this user's copy only: root's, sddm's or another login's is not running
    # here. -U (real uid): a setuid program the user started is still theirs.
    # the watchdog below owns plasmashell's respawn; two would race for the shell
    [ "$key" = plasmashell ] && { echo "skip plasmashell $name (watchdog owns it)" >>"$LOG"; continue; }
    if [ -n "$prog" ] && { _running "$prog" ||
                           pgrep -U "$_uid" -x "$key" >/dev/null 2>&1; }; then
        echo "skip running $name ($key)" >>"$LOG"; continue
    fi

    echo "launch $name -> $cmd" >>"$LOG"
    setsid nohup sh -c "$cmd" >/dev/null 2>&1 &
done
# --- plasmashell watchdog -------------------------------------------------
# Extracted to its own script and launched DETACHED. The runner is a setsid
# session leader; a bare `( ) &` child took SIGHUP on runner exit and died
# before it could respawn anything (caught via boot-capture, 2026-06-14).
# setsid+nohup puts the watchdog in its own session so it outlives the runner.
WD="$HOME/.local/bin/schema-plasma-watchdog.sh"
[ -x "$WD" ] || WD=/usr/local/lib/schema/schema-plasma-watchdog.sh
if [ -x "$WD" ]; then
    setsid nohup "$WD" >/dev/null 2>&1 &
    echo "watchdog launched (detached) $(date)" >> "$LOG"
else
    echo "watchdog script missing: $WD" >> "$LOG"
fi

echo "runner done $(date)" >> "$LOG"
