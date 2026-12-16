#!/bin/sh
# ready_path on a socket counts only once something listens on it, and a
# service with no restart_sec= backs off between retries instead of burning
# them all in one pass (F45 live ISO: polkitd went DORMANT within ~1 s of a
# dbus promoted on a socket file nobody was accepting on yet)
set -u
cd "$(dirname "$0")/.."
[ "$(id -u)" = 0 ] && { echo "test_ready_socket_backoff_live: skipped (root)"; exit 0; }
[ -x ./schema-user ] && [ -x ./schema-ctl ] || { echo "FAIL: build schema-user and schema-ctl first"; exit 1; }
command -v python3 >/dev/null || { echo "test_ready_socket_backoff_live: skipped (no python3)"; exit 0; }
T=$(mktemp -d)
export XDG_RUNTIME_DIR=$T/run XDG_STATE_HOME=$T/state XDG_CONFIG_HOME=$T/cfg SCHEMA_USER_IMPORT=
unset WAYLAND_DISPLAY DBUS_SESSION_BUS_ADDRESS
PID=
cleanup() { [ -n "$PID" ] && kill -KILL "$PID" 2>/dev/null; pkill -KILL -f "$T/" 2>/dev/null; rm -rf "$T"; }
trap cleanup EXIT
fail() { echo "FAIL: $*"; ./schema-ctl --user status 2>&1 | tail -12; exit 1; }
until_ok() { i=0; while ! eval "$1"; do i=$((i + 1)); [ $i -ge 80 ] && return 1; sleep 0.1; done; }
line() { ./schema-ctl --user status 2>&1 | grep -E "^ +$1 "; }
runs() { [ -f "$T/$1.runs" ] && wc -l < "$T/$1.runs" || echo 0; }

S=$T/run/schema-user/services
mkdir -m700 "$T/run"; mkdir -p "$S" "$T/cfg"; chmod 700 "$T/run/schema-user" "$S"

# binds at once, listens only after 2 s: the 2 s in between is a dead socket file
cat > "$T/late.py" <<EOF
import socket, time
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.bind("$T/late.sock")
open("$T/late.bound", "w").close()
time.sleep(2)
s.listen(4)
open("$T/late.listening", "w").close()
time.sleep(60)
EOF
cat > "$T/dgram.py" <<EOF
import socket, time
s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
s.bind("$T/dgram.sock")
time.sleep(60)
EOF
printf 'name=late\nexec=%s\nargs=%s/late.py\nready_path=%s/late.sock\n' "$(command -v python3)" "$T" "$T" > "$S/late.svc"
printf 'name=dgram\nexec=%s\nargs=%s/dgram.py\nready_path=%s/dgram.sock\n' "$(command -v python3)" "$T" "$T" > "$S/dgram.svc"
dies() { printf 'name=%s\nexec=/bin/sh\nargs=-c\nargs=echo r >> %s/%s.runs; exit 1\n%b' "$1" "$T" "$1" "$2" > "$S/$1.svc"; }
dies backoff ''
dies eager   'restart_sec=0\n'
chmod 600 "$S"/*.svc

./schema-user > "$T/out" 2>&1 &
PID=$!
until_ok '[ -S "$T/run/schema-user/ctl.sock" ]' || fail "no ctl.sock"

until_ok '[ -e "$T/late.bound" ]' || fail "late never bound"
sleep 0.5
[ -e "$T/late.listening" ] && fail "test too slow: late was listening before the check"
line late | grep -q 'state=FUNDAMENTAL' && fail "late promoted on a socket nobody listens on: $(line late)"
until_ok "line late | grep -q 'state=FUNDAMENTAL'" || fail "late never promoted once listening: $(line late)"
until_ok "line dgram | grep -q 'state=FUNDAMENTAL'" || fail "a bound datagram socket is ready: $(line dgram)"

# explicit restart_sec=0 keeps the old immediate retries
until_ok "line eager | grep -q 'state=DORMANT'" || fail "eager should go DORMANT quickly: $(line eager)"
# no restart_sec: still retrying ~1.5 s in, with only a few runs behind it
sleep 0.5
line backoff | grep -q 'state=DORMANT' && fail "backoff burned its retries at once ($(runs backoff) runs)"
[ "$(runs backoff)" -le 4 ] || fail "backoff ran $(runs backoff) times in ~1.5 s"
i=0; until line backoff | grep -q 'state=DORMANT'; do
    i=$((i + 1)); [ $i -ge 150 ] && fail "backoff never went DORMANT: $(line backoff)"; sleep 0.1
done
[ "$(runs backoff)" = "$(runs eager)" ] || fail "backoff ran $(runs backoff) times, eager $(runs eager): same retry budget"
echo "test_ready_socket_backoff_live: ok"
