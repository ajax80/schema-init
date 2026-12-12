# Shared by matrix.sh and cases/*.sh, in the guest, as root.
# A case calls a scenario helper, then `expect "what" test-command...` per
# check, and `finish` last: it adds the checks every case owes (logind alive,
# no traceback, every ResumeDevice past the readiness gate) and prints one
# line, PASS or FAIL with the failed checks.
R=${R:-/var/tmp/vtc}
O=/run/vtc
LOG=$O/logind.log
CARDN=$(ls /dev/dri/card* | head -1)
CARD=$(cat /sys/class/drm/$(basename "$CARDN")/dev)
for e in /sys/class/input/event*; do
    case $(cat "$e/device/name") in *[Kk]eyboard*) EVN=/dev/input/$(basename "$e"); break ;; esac
done
EVDEV=$(cat /sys/class/input/$(basename "$EVN")/dev)
ALICE=$(id -u alice); BOB=$(id -u bob)
FAILS=""
NOTE=""

expect() {
    d=$1; shift
    "$@" || FAILS="$FAILS; $d"
}

# wait_for SECS cmd... : poll until cmd succeeds
wait_for() {
    n=$(( $1 * 5 )); shift
    while [ "$n" -gt 0 ]; do "$@" && return 0; sleep 0.2; n=$((n - 1)); done
    return 1
}

fg() { sed 's/tty//' /sys/class/tty/tty0/active; }
is_fg() { [ "$(fg)" = "$1" ]; }

chvt_to() {
    timeout 10 chvt "$1"
    wait_for 5 is_fg "$1"
    sleep "${SETTLE:-1}"
}

# st NAME KEY: a field of compositor NAME's live state
st() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$O/$1.state" "$2" 2>/dev/null; }
st_is() { [ "$(st "$1" "$2")" = "$3" ]; }

acl() { getfacl -cn "${2:-$CARDN}" 2>/dev/null | grep -q "^user:$1:"; }
no_acl() { ! acl "$@"; }

logged() { grep -q -- "$1" "$LOG"; }
not_logged() { ! logged "$1"; }
logind_pid() { cat $O/logind.pid; }

fault() {
    python3 - "$O/faults.json" "$1" "$2" <<'PY'
import json, sys
p, k, v = sys.argv[1:]
try:
    d = json.load(open(p))
except (OSError, ValueError):
    d = {}
d[k] = v
json.dump(d, open(p + '.tmp', 'w'))
__import__('os').rename(p + '.tmp', p)
PY
}
setfacl_fail() { echo "$1 $2" >> $O/setfacl-fail; }      # m|x NODE
heal() { rm -f $O/faults.json $O/setfacl-fail $O/setfacl-sleep; }

start_logind() {
    : >> "$LOG"
    SCHEMA_LOGIND_FAULTS=$O/faults.json PATH=$R/bin:$PATH \
        setsid python3 "$R/schema-logind.py" >>"$LOG" 2>&1 &
    echo $! > $O/logind.pid
    wait_for 10 logged "Successfully acquired 'org.freedesktop.login1'"
}

stop_logind() {
    [ -f $O/logind.pid ] || return 0
    kill "$(logind_pid)" 2>/dev/null
    wait_for 5 sh -c "! kill -0 $(logind_pid) 2>/dev/null"
    kill -9 "$(logind_pid)" 2>/dev/null
    return 0
}

has_session() {
    python3 -c 'import dbus,sys; dbus.Interface(dbus.SystemBus().get_object("org.freedesktop.login1","/org/freedesktop/login1"),"org.freedesktop.login1.Manager").GetSession(sys.argv[1])' "$1" 2>/dev/null
}

# session SID USER VT: a state file the way the login path writes one, led
# by a process of that user
session() {
    setsid runuser -u "$2" -- bash -c "exec -a vtc-holder-$1 sleep infinity" </dev/null >/dev/null 2>&1 &
    wait_for 5 pgrep -f "^vtc-holder-$1\$" >/dev/null
    pid=$(pgrep -f "^vtc-holder-$1\$")
    start=$(awk '{print $22}' /proc/$pid/stat)
    printf 'UID=%s\nUSER=%s\nACTIVE=0\nSTATE=online\nSEAT=seat0\nVTNR=%s\nTYPE=wayland\nCLASS=user\nLEADER=%s\nLEADER_STARTTIME=%s\nSERVICE=vtc\n' \
        "$(id -u "$2")" "$2" "$3" "$pid" "$start" > /run/systemd/sessions/.$1
    mv /run/systemd/sessions/.$1 /run/systemd/sessions/$1
    wait_for 5 has_session "$1"
}

end_session() {
    rm -f /run/systemd/sessions/$1
    pkill -f "^vtc-holder-$1\$"
    sleep 1
}

# comp NAME SID USER [ACKS]
comp() {
    setsid runuser -u "$3" -- python3 "$R/vtc-compositor.py" --sid "$2" --card "$CARD" \
        --evdev "$EVDEV" --acks "${4:-ack}" --out "$O/$1" >"$O/$1.err" 2>&1 &
    wait_for 5 test -s "$O/$1.state"
    sleep 0.5
}

reset() {
    pkill -f vtc-compositor.py
    pkill -f '^vtc-holder-'
    stop_logind
    rm -rf $O /run/systemd/sessions/[0-9]* /dev/dri/card9 /run/udev/data/c226:9
    mkdir -p $O /run/systemd/sessions
    chmod 1777 $O
    cp "$R/schema-logind.py.branch" "$R/schema-logind.py"
    setfacl -b "$CARDN" "$EVN"
    timeout 10 chvt 1
    sleep 0.5
}

# the common start: alice on VT2 (compositor A), bob on VT3 (B), VT2 in front
two_users() {
    reset
    start_logind
    session 11 alice 2
    session 12 bob 3
    chvt_to 2
    comp A 11 alice "${ACKS_A:-ack}"
    chvt_to 3
    comp B 12 bob "${ACKS_B:-ack}"
    chvt_to 2
}

# dev_paused NAME KEY / dev_live NAME KEY: per the compositor's own record
dev_paused() { python3 -c 'import json,sys; sys.exit(sys.argv[2] not in json.load(open(sys.argv[1]))["paused"])' "$O/$1.state" "$2"; }
dev_live() { ! dev_paused "$@"; }

# whichever of VT2/VT3 is in front, its owner has the seat and the other none
settled_ok() {
    case $(fg) in
        2) front A "$ALICE" && back B "$BOB" ;;
        3) front B "$BOB" && back A "$ALICE" ;;
        *) back A "$ALICE" && back B "$BOB" ;;
    esac
}

# ms_since START_NS
ms_since() { echo $(( ($(date +%s%N) - $1) / 1000000 )); }

front() {   # NAME UID: owns the seat
    st_is "$1" master True && st_is "$1" evdev EAGAIN && acl "$2"
}
back() {    # NAME UID: fully isolated
    st_is "$1" master False && st_is "$1" evdev ENODEV && st_is "$1" dup ENODEV \
        && no_acl "$2"
}

# every ResumeDevice any compositor saw passed the gate
gate_held() {
    python3 - "$O" "$CARD" <<'PY'
import glob, json, sys
o, card = sys.argv[1], [int(x) for x in sys.argv[2].split(':')]
bad = []
for f in glob.glob(o + '/*.jsonl'):
    for ln in open(f):
        e = json.loads(ln)
        if e['ev'] != 'resume':
            continue
        # evdev nodes are not uaccess: their access is the fd logind passes
        if (e['key'] == card and (e['acl'] != 'ok' or e['master'] is not True)) \
                or (e['key'] != card and e['reads'] != 'EAGAIN'):
            bad.append((f.rsplit('/', 1)[1], e))
if bad:
    print(bad)
    sys.exit(1)
PY
}

finish() {
    kill -0 "$(logind_pid)" 2>/dev/null || FAILS="$FAILS; logind died"
    ! grep -q Traceback "$LOG" || FAILS="$FAILS; traceback in log"
    gate_held >$O/gate.txt || FAILS="$FAILS; ResumeDevice past the gate: $(cut -c1-200 $O/gate.txt)"
    if [ -z "$FAILS" ]; then
        echo "PASS${NOTE:+ ($NOTE)}"
    else
        echo "FAIL${FAILS}"
    fi
}
