#!/bin/bash
# tests/vt-handoff/host-sudo.sh against a stand-in ssh that plays the remote
# command through sh with a fake sudo, consuming the password line or (as
# under NOPASSWD) skipping it. The canary must never reach an argv on either
# side, sudo must get its exact bytes, the command must see EOF, argument
# boundaries and exit codes must survive, and ssh-copy-id must get it only
# through sshpass -e's environment.
set -u
cd "$(dirname "$0")/.."
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
fail() { echo "FAIL vt_handoff_sudo: $*"; exit 1; }
mkdir "$T/bin" "$T/guest"
export LOG=$T/log; mkdir "$LOG"
# every hop appends its argv, NUL-separated, to argv.all
cat > "$T/bin/ssh" <<'EOF'
#!/bin/bash
printf '%s\0' ssh "$@" >> "$LOG/argv.all"
while [ $# -gt 0 ]; do case $1 in -o|-p) shift 2;; -*) shift;; *) break;; esac; done
shift   # host
PATH=$GUEST:$PATH exec sh -c "$*"
EOF
cat > "$T/guest/sudo" <<'EOF'
#!/bin/bash
printf '%s\0' sudo "$@" >> "$LOG/argv.all"
while [ $# -gt 0 ]; do case $1 in -p) shift 2;; -*) shift;; *) break;; esac; done
if [ "$SUDO_MODE" = consume ]; then IFS= read -r line; printf '%s' "$line" > "$LOG/pass"; fi
exec "$@"
EOF
cat > "$T/guest/probe" <<'EOF'
#!/bin/bash
printf '%s\0' probe "$@" >> "$LOG/argv.all"
printf '%s\0' "$@" > "$LOG/probe.argv"
cat > "$LOG/probe.stdin"
exit "${PROBE_RC:-0}"
EOF
cat > "$T/bin/sshpass" <<'EOF'
#!/bin/bash
printf '%s\0' sshpass "$@" >> "$LOG/argv.all"
printf '%s' "${SSHPASS-}" > "$LOG/sshpass.env"
EOF
chmod +x "$T/bin/"* "$T/guest/"*
export GUEST=$T/guest PATH=$T/bin:$PATH

PASS="can'ary \$(id) \`id\` ; | & \"q\" \\ * ~ \$HOME"
SSHO=(-o ConnectTimeout=5 -p 2224)
g() { ssh -o BatchMode=yes "${SSHO[@]}" "u@127.0.0.1" "$@"; }
. tests/vt-handoff/host-sudo.sh

want=$(printf '%s\0' "ack(s) missing" "" "a b" "it's" '$HOME;`id`' '*' | od -An -tx1)
for mode in consume skip; do
    export SUDO_MODE=$mode
    rm -f "$LOG/pass" "$LOG/probe.argv" "$LOG/probe.stdin"
    sg probe "ack(s) missing" "" "a b" "it's" '$HOME;`id`' '*' || fail "$mode: sg returned $?"
    [ "$(od -An -tx1 < "$LOG/probe.argv")" = "$want" ] || fail "$mode: argument boundaries lost"
    [ -f "$LOG/probe.stdin" ] && [ ! -s "$LOG/probe.stdin" ] || fail "$mode: command saw stdin (password fell through?)"
    if [ $mode = consume ]; then
        [ "$(cat "$LOG/pass")" = "$PASS" ] || fail "consume: sudo got the wrong password bytes"
    fi
    PROBE_RC=7 sg probe x; rc=$?
    [ $rc = 7 ] || fail "$mode: exit code $rc, want 7"
done

SSHPASS=stale copy_id -p 2224 u@127.0.0.1 || fail "copy_id returned $?"
[ "$(cat "$LOG/sshpass.env")" = "$PASS" ] || fail "sshpass -e did not get the password in SSHPASS"
grep -qz -- '^-e$' "$LOG/argv.all" || fail "sshpass was not called with -e"

# the canary is searched for by a fixed-bytes match fed through the
# environment, so the check itself never puts it in an argv
CANARY_HEX=$(printf '%s' "$PASS" | od -An -tx1 | tr -d ' \n') python3 -c '
import os, sys
sys.exit(bytes.fromhex(os.environ["CANARY_HEX"]) in open(sys.argv[1], "rb").read())' "$LOG/argv.all" \
    || fail "password appeared in an argv"
echo "PASS: vt_handoff_sudo"
