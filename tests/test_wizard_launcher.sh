#!/bin/sh
# schema-wizard --autostart must stay quiet in KDE's first-boot setup session
# (plasma-setup runs as a system account, uid 978 on F45, #705) and in the live
# session, and start for a human login. A stub python3 records whether it ran.
set -eu
HERE=$(cd "$(dirname "$0")/.." && pwd)
W="$HERE/distros/fedora-installer/wizard/schema-wizard"
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin"
printf '#!/bin/sh\necho ran >> "%s/ran"\n' "$T" > "$T/bin/python3"
chmod +x "$T/bin/python3"
printf 'BOOT_IMAGE=/vmlinuz root=UUID=x ro\n' > "$T/cmdline"
printf 'rd.live.image BOOT_IMAGE=/vmlinuz\n' > "$T/live"
printf 'MAIL_DIR /var/spool/mail\nUID_MIN                  1000\nUID_MAX 60000\n' > "$T/login.defs"

fail() { echo "FAIL: $*"; exit 1; }
# $1 uid, $2 cmdline file, $3.. args; prints "ran" or "quiet"
run() {
    uid=$1 cl=$2; shift 2
    : > "$T/ran"
    PATH="$T/bin:$PATH" SCHEMA_UID=$uid SCHEMA_CMDLINE="$T/$cl" SCHEMA_STAGE="$T/stage" SCHEMA_LOGIN_DEFS="$T/login.defs" sh "$W" "$@" >/dev/null 2>&1 || :
    [ -s "$T/ran" ] && echo ran || echo quiet
}

[ "$(run 978 cmdline --autostart)" = quiet ] || fail "autostart ran for the plasma-setup account"
[ "$(run 1000 cmdline --autostart)" = ran ] || fail "autostart skipped a human login"
[ "$(run 978 cmdline)" = ran ] || fail "a launch from the menu must not be blocked by uid"
[ "$(run 1000 live --autostart)" = quiet ] || fail "autostart ran in the live session"
# installed from the live ISO: both flips were done in the image, nothing to set up
printf '{\n  "stage": "R3_DONE",\n  "image": true\n}' > "$T/stage"
[ "$(run 1000 cmdline --autostart)" = quiet ] || fail "autostart nagged on an image install"
[ "$(run 1000 cmdline)" = ran ] || fail "a launch from the menu must work on an image install"
printf '{\n  "stage": "R3_DONE"\n}' > "$T/stage"
[ "$(run 1000 cmdline --autostart)" = ran ] || fail "a migrated box must still see the final page"
rm "$T/stage"
printf 'UID_MIN 500\n' > "$T/login.defs"
[ "$(run 978 cmdline --autostart)" = ran ] || fail "UID_MIN from login.defs not honoured"
rm "$T/login.defs"
[ "$(run 978 cmdline --autostart)" = quiet ] || fail "no login.defs: default 1000 not used"

echo "PASS: wizard launcher"
