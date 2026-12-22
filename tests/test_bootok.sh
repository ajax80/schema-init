#!/bin/sh
# schema-bootok marks the boot good only when a login user's session is up: a
# Wayland compositor of theirs holding a DRM card, or an Xorg holding one beside
# their X11 session shell. A greeter's (system uid) must not count.
# Needs a user+pid+mount namespace with subordinate uids; /dev/dri is replaced
# there by a tmpfs holding a plain file named card0.
set -eu
HERE=$(cd "$(dirname "$0")/.." && pwd)
BOOTOK="$HERE/scripts/schema-bootok"
unshare -r --map-auto -p -f -m --mount-proc sh -c \
    '[ -d /dev/dri ] && mount -t tmpfs tmpfs /dev/dri && command -v setpriv' >/dev/null 2>&1 \
    || { echo "SKIP: schema-bootok (no namespace with subordinate uids, /dev/dri and setpriv)"; exit 0; }
T=$(mktemp -d -p /var/tmp)
trap 'rm -rf "$T"' EXIT
chmod 755 "$T"
mkdir -p "$T/bin"
chmod 755 "$T/bin"
# CARD=1: hold the card open, as a compositor or Xorg does
for n in kwin_wayland gnome-shell cinnamon Xorg X kwin_x11 plasmashell lightdm-greeter; do
    printf '#!/bin/sh\n[ "$CARD" = 1 ] && exec 3</dev/dri/card0\nwhile :; do sleep 1; done\n' > "$T/bin/$n"
done
: > "$T/envlist"
printf '#!/bin/sh\n[ "$2" = list ] && { cat "%s/envlist" 2>/dev/null; exit; }\ngrep -qxF -e "$2" -e "$2 $3" "%s/envfail" 2>/dev/null && exit 1\necho "$@" >> "%s/editenv"\necho "editenv $1 $2" >> "%s/order"\n' "$T" "$T" "$T" "$T" > "$T/bin/grub2-editenv"
# pinned, so the host's login.defs can't move 990/1000 across the line
printf 'UID_MIN 1000\nUID_MIN 500\nUID_MAX 60000\n' > "$T/login.defs"
printf '#!/bin/sh\necho "$@" >> "%s/ctl"\necho ctl >> "%s/order"\nexit "${CTL_RC:-0}"\n' "$T" "$T" > "$T/bin/schema-ctl"
# the active VT is in KD mode $T/vtmode (text unless told); openvt records its calls
printf '#!/bin/sh\necho 1\n' > "$T/bin/fgconsole"
printf '#!/bin/sh\n[ "$*" = "-C /dev/tty1 getmode" ] || exit 1\ncat "%s/vtmode" 2>/dev/null || echo text\n' "$T" > "$T/bin/kbdinfo"
printf '#!/bin/sh\necho "$*" >> "%s/openvt"\n' "$T" > "$T/bin/openvt"
chmod 755 "$T/bin/"*

# $@: name:uid:card for each process, started in order. Writes bootok's exit
# code to $T/rc.
run() {
    rm -f "$T/editenv" "$T/rc" "$T/err" "$T/ctl" "$T/order" "$T/unconfirmed" "$T/bootok.err"
    # an earlier run's notice, still there
    [ -z "${STALE:-}" ] || echo stale > "$T/unconfirmed"
    unshare -r --map-auto -p -f -m --mount-proc env -i PATH="$T/bin:$PATH" T="$T" BOOTOK="$BOOTOK" PROCS="$*" CTL_RC="${CTL_RC:-0}" \
        SCHEMA_UPGRADE_DIR="$T/upg" SCHEMA_UPGRADE_VERDICT="$T/verdict" SCHEMA_UPGRADE_OPENVT="$T/bin/openvt" SCHEMA_UPGRADE_CONSOLE="$T/console" SCHEMA_UPGRADE_TTY="$T/tty" SCHEMA_UPGRADE_FLAG="$T/unconfirmed" SCHEMA_SNAP_LOCK="$T/lock" \
        SCHEMA_BOOTOK_TIMEOUT=4 SCHEMA_GRUBENV="$T/grubenv" SCHEMA_LOGIN_DEFS="$T/login.defs" sh -c '
        mount -t tmpfs tmpfs /dev/dri || exit 1
        : > /dev/dri/card0
        chmod 644 /dev/dri/card0
        for p in $PROCS; do
            n=${p%%:*}; c=${p##*:}; u=${p#*:}; u=${u%:*}
            setpriv --reuid "$u" --regid "$u" --clear-groups env CARD="$c" "$n" &
            # comm is cut to 15 chars
            k=$(printf "%.15s" "$n")
            i=0; until pgrep -U "$u" -x "$k" >/dev/null; do
                [ $i -lt 50 ] || { echo "$n as uid $u never started" > "$T/err"; exit 1; }
                sleep 0.1; i=$((i+1))
            done
        done
        rc=0; "$BOOTOK" >/dev/null 2>"$T/bootok.err" || rc=$?
        echo "$rc" > "$T/rc"
    ' || { echo "FAIL: $(cat "$T/err" 2>/dev/null || echo "namespace setup ($*)")"; exit 1; }
}

fail=0
# $1: good|bad, $2: what it means, rest: processes
expect() {
    want=$1 what=$2; shift 2
    run "$@"
    if [ "$want" = good ]; then
        [ "$(cat "$T/rc")" = 0 ] && grep -q "set boot_success=1" "$T/editenv" 2>/dev/null && return
    else
        [ "$(cat "$T/rc")" = 1 ] && [ ! -e "$T/editenv" ] && return
    fi
    echo "FAIL: $what (want $want, rc=$(cat "$T/rc"))"; fail=1
}

expect good "a login user's kwin_wayland"             kwin_wayland:1000:1
expect bad  "a greeter's kwin_wayland (system uid)"   kwin_wayland:990:1
# the greeter's comes first in pgrep's list and must not hide the user's
expect good "greeter's and user's kwin_wayland"       kwin_wayland:990:1 kwin_wayland:1000:1
expect good "a user above UID_MAX (homed, sssd)"      kwin_wayland:60100:1
expect bad  "a user's kwin_wayland with no card"      kwin_wayland:1000:0
expect good "a login user's GNOME on Wayland"         gnome-shell:1000:1
# Fedora Cinnamon: LightDM, a root Xorg holding the card, cinnamon as the user
expect good "root Xorg + the user's cinnamon"         Xorg:0:1 cinnamon:1000:0
expect bad  "root Xorg + LightDM's greeter only"      Xorg:0:1 lightdm-greeter:990:0
expect bad  "root Xorg + a system uid's cinnamon"     Xorg:0:1 cinnamon:990:0
expect bad  "the user's cinnamon with no Xorg"        cinnamon:1000:0
expect bad  "an Xorg not holding the card"           Xorg:0:0 cinnamon:1000:0
expect good "X (the LightDM default name)"            X:0:1 cinnamon:1000:0
expect good "root Xorg + the user's KDE on X11"       Xorg:0:1 kwin_x11:1000:0
expect good "root Xorg + the user's plasmashell"      Xorg:0:1 plasmashell:1000:0
expect bad  "a user's plasmashell alone"              plasmashell:1000:1

run kwin_wayland:1000:1
[ "$(cat "$T/ctl" 2>/dev/null)" = "verify --write-baseline" ] || { echo "FAIL: good boot did not write the baseline"; fail=1; }
# the write is unbounded; the guard must already be disarmed if it's killed there
[ "$(tail -n 1 "$T/order" 2>/dev/null)" = ctl ] || { echo "FAIL: baseline written before boot_counter unset: $(cat "$T/order" 2>/dev/null)"; fail=1; }
run kwin_wayland:990:1
[ ! -e "$T/ctl" ] || { echo "FAIL: timed-out boot wrote the baseline"; fail=1; }
CTL_RC=1 run kwin_wayland:1000:1
[ "$(cat "$T/rc")" = 0 ] || { echo "FAIL: a failed baseline write failed the boot"; fail=1; }

# a release upgrade is pending (#701): its verdict decides, not the desktop alone
mkdir "$T/upg"
verdict() { printf 'id=r1\nphase=armed\ntarget=46\n' > "$T/upg/run"; printf '#!/bin/sh\n[ "$1" = --close ] && echo closed > "%s/closed"\necho "%s"\n' "$T" "$1" > "$T/verdict"; rm -f "$T/closed"; chmod 755 "$T/verdict"; }
bad() { echo "FAIL: $*: rc=$(cat "$T/rc"), $(cat "$T/bootok.err")"; fail=1; }
marked() { grep -q 'set boot_success=1' "$T/editenv" 2>/dev/null && grep -q 'unset boot_counter' "$T/editenv" && [ -e "$T/ctl" ] && [ "$(cat "$T/rc")" = 0 ]; }
untouched() { [ ! -e "$T/editenv" ] && [ ! -e "$T/ctl" ]; }
for v in none clean; do
    verdict $v; run kwin_wayland:1000:1
    marked && [ ! -e "$T/closed" ] || bad "verdict $v"
done
verdict good; run kwin_wayland:1000:1
marked && [ -e "$T/closed" ] || bad "verdict good"
verdict good; run kwin_wayland:990:1
untouched && [ "$(cat "$T/rc")" = 1 ] && [ ! -e "$T/closed" ] || bad "verdict good, no desktop"
verdict "unconfirmed the install was cut off"; run kwin_wayland:1000:1
untouched && [ "$(cat "$T/rc")" = 1 ] && grep -qx "the install was cut off" "$T/unconfirmed" && grep -q "the install was cut off" "$T/bootok.err" || bad "verdict unconfirmed"
verdict snapshot; run kwin_wayland:1000:1
untouched && [ "$(cat "$T/rc")" = 0 ] || bad "verdict snapshot"
for v in "" nonsense; do
    verdict "$v"; run kwin_wayland:1000:1
    untouched && [ "$(cat "$T/rc")" = 1 ] || bad "verdict '$v' with a run"
done
rm "$T/verdict"; run kwin_wayland:1000:1
untouched && [ "$(cat "$T/rc")" = 1 ] || bad "no verdict script, with a run"
rm "$T/upg/run"; run kwin_wayland:1000:1
marked || bad "no verdict script, no run"
# schema-snapshot is at the grubenv: wait for it
flock "$T/lock" sh -c 'sleep 2; echo released >> "$1"' x "$T/order.lock" &
sleep 0.2; t0=$(date +%s%N); run kwin_wayland:1000:1; t1=$(date +%s%N)
marked && [ $(((t1 - t0) / 1000000)) -ge 1500 ] || bad "did not wait for the lock"
# the guard could not be cleared: this boot is not marked, whatever the desktop says
for what in set unset; do
    echo $what > "$T/envfail"
    verdict good; run kwin_wayland:1000:1
    [ "$(cat "$T/rc")" = 1 ] && [ ! -e "$T/closed" ] && [ ! -e "$T/ctl" ] && grep -q "could not mark" "$T/bootok.err" || bad "$what fails, upgrade pending"
    # GRUB skips the fallback on boot_success=1, whatever the counter says
    [ $what = set ] || [ "$(tail -1 "$T/editenv")" = "$(sed -n 's/boot_success=1$/boot_success=0/p' "$T/editenv" | head -1)" ] || bad "half a mark left behind: $(cat "$T/editenv")"
    rm "$T/upg/run" "$T/verdict"; run kwin_wayland:1000:1
    [ "$(cat "$T/rc")" = 1 ] && [ -e "$T/ctl" ] && grep -q "could not mark" "$T/bootok.err" || bad "$what fails, no upgrade"
done
# neither cleared nor taken back: GRUB will not fall back, so don't say it will
printf 'unset\nset boot_success=0\n' > "$T/envfail"
verdict good; run kwin_wayland:1000:1
[ "$(cat "$T/rc")" = 1 ] && [ ! -e "$T/closed" ] && grep -q "will not fall back" "$T/bootok.err" && ! grep -q "stays armed" "$T/bootok.err" || bad "half a mark that can't be taken back"
rm "$T/upg/run" "$T/verdict" "$T/envfail"
# no lock, no write
mv "$T/lock" "$T/lock.keep"; mkdir "$T/lock"; run kwin_wayland:1000:1
[ ! -e "$T/editenv" ] && [ "$(cat "$T/rc")" = 1 ] || bad "wrote without the lock"
rmdir "$T/lock"; mv "$T/lock.keep" "$T/lock"
# a guard armed since bootok started is for the next boot
printf 'boot_success=0\nboot_counter=1\nschema_fallback_id=a\n' > "$T/envlist"
run kwin_wayland:1000:1; marked || bad "the guard this boot is under"
flock "$T/lock" sh -c 'sleep 2; printf "boot_success=0\nboot_counter=3\nschema_fallback_id=b\n" > "$1"' x "$T/envlist" &
sleep 0.2; run kwin_wayland:1000:1
[ ! -e "$T/editenv" ] && [ -e "$T/ctl" ] && [ "$(cat "$T/rc")" = 0 ] || bad "disarmed a guard armed meanwhile"

# the text console: once per boot (PID 1 restarts this after each timeout), and
# never from a VT a dead session left in graphics mode, where openvt would wait for ever
mkdir -p "$T/upg"; rm -f "$T/openvt" "$T/console" "$T/vtmode"
verdict good; run kwin_wayland:990:1
[ "$(cat "$T/rc")" = 1 ] && [ "$(cat "$T/openvt" 2>/dev/null)" = "-s -- cat $T/unconfirmed" ] || bad "no console notice at the timeout"
run kwin_wayland:990:1
[ "$(wc -l < "$T/openvt")" = 1 ] && grep -q "desktop did not start" "$T/unconfirmed" || bad "switched twice in one boot"
# a dead session's graphics VT (no card holder): skipped, and the boot's one
# switch is not spent on it
rm -f "$T/openvt" "$T/console"; echo graphics > "$T/vtmode"
run kwin_wayland:990:0
[ ! -e "$T/openvt" ] && [ ! -e "$T/console" ] && grep -q "no display server" "$T/bootok.err" && grep -q "desktop did not start" "$T/unconfirmed" || bad "switched from a dead session's graphics VT"
rm -f "$T/vtmode"; run kwin_wayland:990:0
[ "$(wc -l < "$T/openvt" 2>/dev/null)" = 1 ] || bad "a skipped switch used up the boot's one"
# a live greeter holds the card and releases its VT
rm -f "$T/openvt" "$T/console"; echo graphics > "$T/vtmode"
run kwin_wayland:990:1
[ "$(wc -l < "$T/openvt" 2>/dev/null)" = 1 ] || bad "no switch from a live greeter"
rm -f "$T/openvt" "$T/console"; echo bogus > "$T/vtmode"
run kwin_wayland:990:1
[ ! -e "$T/openvt" ] || bad "switched with the VT mode unknown"
rm -f "$T/vtmode" "$T/console"
# a desktop that came up late: the timeout's notice is gone once the boot is good
verdict good; STALE=1 run kwin_wayland:1000:1
marked && [ ! -e "$T/unconfirmed" ] || bad "stale notice left after a good mark"
verdict snapshot; STALE=1 run kwin_wayland:1000:1
[ "$(cat "$T/rc")" = 0 ] && grep -q "fallback snapshot" "$T/unconfirmed" || bad "snapshot notice removed"
verdict "unconfirmed the install was cut off"; STALE=1 run kwin_wayland:1000:1
grep -qx "the install was cut off" "$T/unconfirmed" || bad "unconfirmed notice removed"
rm -f "$T/upg/run" "$T/verdict"; STALE=1 run kwin_wayland:1000:1
marked && [ ! -e "$T/unconfirmed" ] || bad "stale notice left, no upgrade"

[ $fail -eq 0 ] && echo "PASS: schema-bootok counts only a login user's session (Wayland or X11)"
exit $fail
