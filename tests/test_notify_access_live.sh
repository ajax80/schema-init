#!/bin/sh
# notify_access=: only the supervised main pid may notify unless the .svc says all
# (Charles 11-30 #5), through the real engine (schema-user runs PID 1's engine.c).
# Without a delegated cgroup a worker's message belongs to no service and is
# dropped unlogged, so most cases need one: run from a shell inside a cgroup
# you own, e.g. as root: mkdir /sys/fs/cgroup/nt; chown -R $USER /sys/fs/cgroup/nt;
# echo <your shell pid> > /sys/fs/cgroup/nt/cgroup.procs
set -u
cd "$(dirname "$0")/.."
[ "$(id -u)" = 0 ] && { echo "test_notify_access_live: skipped (root)"; exit 0; }
[ -x ./schema-user ] && [ -x ./schema-ctl ] || { echo "FAIL: build schema-user and schema-ctl first"; exit 1; }
PY=$(command -v python3) || { echo "test_notify_access_live: skipped (no python3)"; exit 0; }
T=$(mktemp -d)
export XDG_RUNTIME_DIR=$T/run XDG_STATE_HOME=$T/state XDG_CONFIG_HOME=$T/cfg SCHEMA_USER_IMPORT=
unset WAYLAND_DISPLAY DBUS_SESSION_BUS_ADDRESS
PID=
cleanup() { [ -n "$PID" ] && kill -KILL "$PID" 2>/dev/null; pkill -KILL -f "$T/" 2>/dev/null; rm -rf "$T"; }
trap cleanup EXIT
fail() { echo "FAIL: $*"; [ -n "${KEEP_OUT:-}" ] && cp "$T/out" "$KEEP_OUT"; tail -30 "$T/out"; exit 1; }
until_ok() { i=0; while ! eval "$1"; do i=$((i + 1)); [ $i -ge 80 ] && return 1; sleep 0.1; done; }
ev() { grep -E "^\[[^]]*\] $1 +($2)" "$T/out"; }
nev() { ev "$1" "$2" | wc -l; }

# nt.py MODE ...: sends to $NOTIFY_SOCKET from the pid the mode names; {self}
# in a message is the sender's own pid. The main pid always stays alive.
cat > "$T/nt.py" <<'EOF'
import os, socket, sys, time, array
def send(msg, fds=None):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    a = os.environ["NOTIFY_SOCKET"]
    a = "\0" + a[1:] if a.startswith("@") else a
    msg = msg.replace("{self}", str(os.getpid())).replace("\\n", "\n").encode()
    if fds: s.connect(a); socket.send_fds(s, [msg], fds)
    else: s.sendto(msg, a)
    s.close()
mode, args = sys.argv[1], sys.argv[2:]
if mode == "main":                      # main sends each message
    for m in args: send(m)
elif mode == "worker":                  # a child sends MSG COUNT times, INTERVAL apart, then lingers
    msg, n, iv = args[0], int(args[1]), float(args[2])
    if os.fork() == 0:
        for _ in range(n): send(msg); time.sleep(iv)
        time.sleep(1); os._exit(0)
elif mode == "petter":                  # main READY; a child pets forever, main never does
    send("READY=1")
    if os.fork() == 0:
        while True: send("WATCHDOG=1"); time.sleep(0.3)
elif mode == "fds":                     # main stores two fds against fdstore=1
    send("READY=1")
    r, w = os.pipe(); r2, w2 = os.pipe()
    send("FDSTORE=1\\nFDNAME=x", [r, r2])
elif mode == "handoff":                 # launcher names a child MAINPID= and exits; the child sends READY
    c = os.fork()
    if c == 0:
        time.sleep(0.5); send("READY=1"); time.sleep(600); os._exit(0)
    send("MAINPID=%d" % c)
    os._exit(0)
while True: time.sleep(60)
EOF

S=$T/run/schema-user/services
mkdir -m700 "$T/run"; mkdir -p "$S" "$T/cfg"; chmod 700 "$T/run/schema-user" "$S"
svc() { # name, nt.py args (space-separated, no quoting), extra keys
    { printf 'name=%s\nexec=%s\nargs=%s/nt.py\nnotify=1\nrestart_sec=0\n' "$1" "$PY" "$T"
      for a in $2; do printf 'args=%s\n' "$a"; done
      printf '%b' "$3"; } > "$S/$1.svc"
}
runner() { printf 'name=%s\nexec=/bin/sh\nargs=-c\nargs=echo r >> %s/%s.runs; exec sleep 600\ndep=%s\n' "$1" "$T" "$1" "$2" > "$S/$1.svc"; }
svc m-main  'main READY=1'              'notify_access=main\n'
svc w-main  'worker READY=1 1 0'        'notify_access=main\n'
svc w-mix   'worker MAINPID={self}\nREADY=1 1 0' 'notify_access=main\n'
svc w-flood 'worker READY=1 50 0.02'    'notify_access=main\n'
svc w-wd    'petter'                    'notify_access=main\nwatchdog_sec=2\n'
svc w-all   'worker READY=1 1 0'        'notify_access=all\n'
svc fds     'fds'                       'fdstore=1\n'
svc hand    'handoff'                   'main_pid_notify=1\nnotify_access=all\nwatchdog_sec=3\n'
runner after-m m-main
runner after-w w-main
chmod 600 "$S"/*.svc

./schema-user > "$T/out" 2>&1 &
PID=$!
until_ok '[ -S "$T/run/schema-user/ctl.sock" ]' || fail "no ctl.sock"
CG=1; grep -q 'no delegated cgroup' "$T/out" && CG=0

# main's READY counts, and releases its dependent
until_ok 'ev m-main notify-ready >/dev/null' || fail "m-main: main pid's READY not taken"
until_ok '[ -f "$T/after-m.runs" ]' || fail "after-m: not released by m-main's READY"

# a worker's READY never counts and holds its dependent back
sleep 2
ev w-main notify-ready >/dev/null && fail "w-main: worker READY taken under main"
[ -f "$T/after-w.runs" ] && fail "after-w: released by a worker's READY"
ev w-all notify-ready >/dev/null && [ $CG = 0 ] && fail "w-all: worker READY taken without a cgroup"
until_ok 'ev fds fdstore-refused >/dev/null' || fail "fds: FDSTORE ceiling not enforced"
if [ $CG = 0 ]; then
    echo "test_notify_access_live: OK (no delegated cgroup: refusal logging, w-all, hand-off, re-exec not run)"
    exit 0
fi

# with a cgroup the refusal is attributed and logged as a fact
until_ok 'ev w-main notify-refused >/dev/null' || fail "w-main: no notify-refused"
ev w-main notify-refused | grep -q "notify_access=main fields=READY" || fail "w-main: refusal line: $(ev w-main notify-refused)"
grep -q "only the supervised main process may notify" "$T/out" || fail "no advisory line"

# MAINPID= plus READY from a worker, one datagram: nothing of it counts. MAINPID=
# acts only under main_pid_notify (refused with main), so this pins the refusal
# and its field list; the decided-before-any-field order is structural
until_ok 'ev w-mix notify-refused >/dev/null' || fail "w-mix: no notify-refused"
ev w-mix notify-refused | grep -q "fields=READY,MAINPID" || fail "w-mix: $(ev w-mix notify-refused)"
ev w-mix 'notify-ready|main-pid' >/dev/null && fail "w-mix: a field of the refused datagram acted"

# worker pets never feed the watchdog
until_ok 'ev w-wd "watchdog-(abort|kill)" >/dev/null' || fail "w-wd: worker WATCHDOG=1 kept it alive"

# a flood is still refused every time, but logged at most twice in 10 s, advised once
sleep 1.5
[ "$(nev w-flood notify-refused)" -le 2 ] || fail "w-flood: $(nev w-flood notify-refused) refusal lines"
ev w-flood notify-ready >/dev/null && fail "w-flood: READY taken"
[ "$(grep -c 'w-flood: only the supervised main process may notify' "$T/out")" = 1 ] || fail "w-flood: advisory not once per run"
# a new run logs its first refusal at once
n=$(nev w-flood notify-refused)
./schema-ctl --user restart w-flood >/dev/null 2>&1
until_ok '[ "$(nev w-flood notify-refused)" -gt "$n" ]' || fail "w-flood: limiter not reset by a new run"

until_ok 'ev w-all notify-ready >/dev/null' || fail "w-all: worker READY refused under all"
# MAINPID= hand-off under all: the adopted main's READY counts
until_ok 'ev hand notify-ready >/dev/null' || fail "hand: adopted main's READY"

# re-exec: policy and authority survive
kv() { ./schema-ctl --user status --kv 2>&1 | sed -n "s/^service\.$1\.$2=//p"; }
mp=$(kv m-main pid)
[ "${mp:-0}" -gt 0 ] || fail "m-main has no pid before re-exec"
./schema-ctl --user reexec "$PWD/schema-user" >/dev/null 2>&1 || fail "reexec"
grep -q "re-exec: $PWD/schema-user" "$T/out" || fail "re-exec did not run the built binary"
n=$(nev w-main notify-refused)
./schema-ctl --user restart w-main >/dev/null 2>&1
until_ok '[ "$(nev w-main notify-refused)" -gt "$n" ]' || fail "w-main: not refused after re-exec"
ev w-main notify-ready >/dev/null && fail "w-main: READY taken after re-exec"
[ "$(kv m-main pid)" = "$mp" ] || fail "m-main: pid $mp not kept across re-exec ($(kv m-main pid))"
ev m-main notify-refused >/dev/null && fail "m-main: its own messages refused"
echo "test_notify_access_live: OK"
