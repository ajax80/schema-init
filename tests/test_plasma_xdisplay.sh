#!/bin/sh
# plasma-session-start.sh hands the session the X display kwin serves, so X11
# clients (kaccess, xembedsniproxy, any X-only app) reach Xwayland. Without it
# they all exited at once (2026-12-08 DBox). The display comes from kwin's own
# process, never from socket names or ages (r3 review R3-07): a newer socket
# from a dead attempt or the user's own X server is not kwin's.
set -u
cd "$(dirname "$0")/.."
S=distros/fedora-kde/scripts/plasma-session-start.sh
R=distros/fedora-kde/scripts/schema-autostart-runner.sh
T=$(mktemp -d)
trap 'chmod -R u+rwx "$T" 2>/dev/null; rm -rf "$T"' EXIT
fail() { echo "FAIL plasma_xdisplay: $*"; exit 1; }
fn() { sed -n '/^_schema_kwin_xdisplay() {$/,/^}$/p' "$1"; }
fn "$S" > "$T/fn.sh"
[ -s "$T/fn.sh" ] || fail "no _schema_kwin_xdisplay() in $S"
fn "$R" | cmp -s - "$T/fn.sh" || fail "$R and $S carry different _schema_kwin_xdisplay()"

command -v python3 >/dev/null || { echo "SKIP: plasma_xdisplay (no python3 to make sockets)"; exit 0; }
P=$T/proc X=$T/x
mkdir -p "$P/net" "$P/100/fd" "$X"
xd() { sh -c ". '$T/fn.sh'; _schema_kwin_xdisplay 100 '$P' '$X' '${M:-}'"; }
proc() {   # pid ppid comm argv...
    pid=$1 pp=$2 comm=$3; shift 3
    mkdir -p "$P/$pid/fd"
    echo "$pid ($comm) S $pp 1 1 0" > "$P/$pid/stat"
    printf '%s\0' "$@" > "$P/$pid/cmdline"
}
sock() { python3 -c 'import socket,sys; socket.socket(socket.AF_UNIX).bind(sys.argv[1])' "$X/$1"; }
listening() {   # inode path...: /proc/net/unix with these listening
    echo "Num       RefCount Protocol Flags    Type St Inode Path"
    while [ $# -gt 1 ]; do echo "0000: 00000002 00000000 00010000 0001 01 $1 $2"; shift 2; done
}
proc 100 1 kwin_wayland kwin_wayland --drm --xwayland

listening > "$P/net/unix"
xd >/dev/null && fail "found a display with no X socket listening"
sock X3   # a dead attempt's socket file: nothing listens on it any more
xd >/dev/null && fail "took a stale socket file nobody listens on: $(xd)"
sock X2; sock X7
listening 555 "$X/X2" 556 "@$X/X2" 777 "$X/X7" > "$P/net/unix"
proc 400 1 Xvnc Xvnc :7; ln -s 'socket:[777]' "$P/400/fd/3"   # the user's own X server
chmod 000 "$P/100/fd"   # Fedora's kwin has cap_sys_nice: its fds are root's
[ "$(xd)" = ":2" ] || fail "kwin's listening X2 not found with its fds unreadable (X7 is Xvnc's), got '$(xd)'"
chmod 755 "$P/100/fd"; ln -s 'socket:[555]' "$P/100/fd/3"
[ "$(xd)" = ":2" ] || fail "kwin's X2 not found from its own fds, got '$(xd)'"
# A previous attempt's kwin, still shutting down, holds X1 unreadably too: a
# socket made before this kwin started ($M) is never this kwin's.
sock X1; touch -d '-1 min' "$X/X1"; touch -d '-30 sec' "$T/mark"
listening 111 "$X/X1" > "$P/net/unix"
chmod 000 "$P/100/fd"
xd >/dev/null || fail "unmarked: the lone unclaimed X1 should be taken"
M=$T/mark; export M
xd >/dev/null && fail "took X1, older than this kwin, for its display: $(xd)"
listening 111 "$X/X1" 555 "$X/X2" > "$P/net/unix"
[ "$(xd)" = ":2" ] || fail "with the old kwin's X1 still up, kwin's X2 not chosen, got '$(xd)'"
# kwin 6.8 holds its real display and the Xwayland init display made right
# after it (2026-12-10 blakbox: X0 real, X1 init; X1 never accepts clients).
rm -f "$X/X1"; sock X8; sock X9; touch "$X/X8" "$X/X9"
listening 888 "$X/X8" 999 "$X/X9" > "$P/net/unix"
[ "$(xd)" = ":8" ] || fail "kwin's two sockets after the mark: real (lower) display not chosen, got '$(xd)'"
listening 999 "$X/X9" 888 "$X/X8" > "$P/net/unix"
[ "$(xd)" = ":8" ] || fail "first-made display not chosen when listed second, got '$(xd)'"
# Creation order, not display number: a lower number freed between kwin's two
# sockets goes to the init display, made second (higher inode).
listening 999 "$X/X8" 888 "$X/X9" > "$P/net/unix"
[ "$(xd)" = ":9" ] || fail "init display (made second) taken for its lower number, got '$(xd)'"
sock X10; touch "$X/X10"
listening 888 "$X/X8" 999 "$X/X9" 1000 "$X/X10" > "$P/net/unix"
xd >/dev/null && fail "three unclaimed sockets after the mark: guessed $(xd)"
rm -f "$X/X8" "$X/X9" "$X/X10"
chmod 755 "$P/100/fd"; unset M
sock X4; listening 555 "$X/X2" 777 "$X/X7" 444 "$X/X4" > "$P/net/unix"; rm "$P/100/fd/3"
xd >/dev/null && fail "guessed between two unclaimed X sockets: $(xd)"
listening 555 "$X/X2" > "$P/net/unix"
proc 300 1 Xwayland Xwayland :6 -rootless
[ "$(xd)" = ":2" ] || fail "another parent's Xwayland was taken for kwin's, got '$(xd)'"
proc 200 100 Xwayland Xwayland :5 -listenfd 8 -rootless
[ "$(xd)" = ":5" ] || fail "kwin's running Xwayland names the display, got '$(xd)'"
mkdir "$P/999"   # a process that exited mid-scan: no stat left to read
[ -z "$(xd 2>&1 >/dev/null)" ] || fail "an exited process put noise on stderr: $(xd 2>&1 >/dev/null)"
echo "PASS: plasma_xdisplay"
