#!/bin/sh
# plasma-session-start.sh hands the session kwin's X display: the newest X
# socket this user owns, so X11 clients (kaccess, xembedsniproxy, any X-only
# app) reach Xwayland. Without it they all exited at once (2026-12-08 DBox).
set -u
cd "$(dirname "$0")/.."
S=distros/fedora-kde/scripts/plasma-session-start.sh
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
fail() { echo "FAIL plasma_xdisplay: $*"; exit 1; }
sed -n '/^_schema_xdisplay() {$/,/^}$/p' "$S" > "$T/fn.sh"
[ -s "$T/fn.sh" ] || fail "no _schema_xdisplay() in $S"
xd() { sh -c "_uid=$(id -u); . '$T/fn.sh'; _schema_xdisplay '$T/x'"; }
sock() { python3 -c 'import socket,sys; socket.socket(socket.AF_UNIX).bind(sys.argv[1])' "$T/x/$1"; }

mkdir "$T/x"
xd >/dev/null && fail "found a display in an empty socket dir"
: > "$T/x/X5"
xd >/dev/null && fail "a plain file counted as an X socket"
sock X0; touch -d '-1 min' "$T/x/X0"
[ "$(xd)" = ":0" ] || fail "X0 alone gave '$(xd)'"
sock X1
[ "$(xd)" = ":1" ] || fail "newest socket X1 not chosen, got '$(xd)'"
echo "PASS: plasma_xdisplay picks the newest X socket the user owns"
