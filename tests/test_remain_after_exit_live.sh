#!/bin/sh
# remain_after_exit=1 (#702): a oneshot that exited cleanly stays active, and
# its stop commands run on stop, restart, eviction and shutdown, in order.
set -u
cd "$(dirname "$0")/.."
[ "$(id -u)" = 0 ] && { echo "test_remain_after_exit_live: skipped (root)"; exit 0; }
[ -x ./schema-user ] && [ -x ./schema-ctl ] || { echo "FAIL: build schema-user and schema-ctl first"; exit 1; }
T=$(mktemp -d)
export XDG_RUNTIME_DIR=$T/run XDG_STATE_HOME=$T/state XDG_CACHE_HOME=$T/cache XDG_CONFIG_HOME=$T/cfg SCHEMA_USER_IMPORT=
unset WAYLAND_DISPLAY DBUS_SESSION_BUS_ADDRESS
PID=
# pids whose command line starts with $1; CI's container has no pgrep, and under
# qemu-user (armhf CI) the emulator's own path comes first
running() { for p in /proc/[0-9]*; do case "$(tr '\0' ' ' 2>/dev/null < "$p/cmdline")" in "$1"*|*/qemu-*" $1"*) echo "${p#/proc/}" ;; esac; done 2>/dev/null; }
cleanup() { [ -n "$PID" ] && kill -KILL "$PID" 2>/dev/null; for p in $(running "$T/sl"); do kill -KILL "$p" 2>/dev/null; done; rm -rf "$T"; }
trap cleanup EXIT
fail() { echo "FAIL: $*"; ./schema-ctl --user status 2>&1 | tail -20; cat "$T/log"; tail -25 "$T/out"; exit 1; }
until_ok() { i=0; while ! eval "$1"; do i=$((i + 1)); [ $i -ge "${2:-80}" ] && return 1; sleep 0.1; done; }
ctl() { ./schema-ctl --user "$@" 2>&1; }
state() { ctl status | sed -n "s/^ *$1 .*state=\([A-Z_]*\).*/\1/p"; }
n() { grep -cx "$1" "$T/log"; }
at() { grep -nx "$1" "$T/log" | head -1 | cut -d: -f1; }

S=$T/run/schema-user/services
mkdir -m700 "$T/run"; mkdir -p "$S" "$T/cfg"; chmod 700 "$T/run/schema-user" "$S"
: > "$T/log"
ln -s "$(command -v sleep)" "$T/sl"
say() { printf '/bin/sh -c "echo %s >> %s/log"' "$1" "$T"; }
# NAME [extra lines]: start, stop and post each log a line
one() {
    printf 'name=%s\nexec=/bin/sh\nargs=-c\nargs=echo %s.start >> %s/log\noneshot=1\nremain_after_exit=1\nexec_stop=%s\nexec_stop_post=%s\n%b' \
        "$1" "$1" "$T" "$(say "$1.stop")" "$(say "$1.post")" "${2:-}" > "$S/$1.svc"
}
daemon() {
    printf 'name=%s\nexec=/bin/sh\nargs=-c\nargs=trap "echo %s.term >> %s/log; exit 0" TERM; while :; do sleep 0.2 & wait; done\nstable_secs=1\n%b' \
        "$1" "$1" "$T" "${2:-}" > "$S/$1.svc"
}
one r
one gone
one keep
one skip "condition=path_exists:/nonexistent\n"
one bad "no_restart=1\n"; sed -i 's/^args=echo .*/args=exit 1/' "$S/bad.svc"
# without the key nothing changes: exec_stop has no running process to stop
one plain; sed -i '/^remain_after_exit/d' "$S/plain.svc"
# listed before the oneshots, so its "stop 1:" line is being built when their notes go out
daemon aaa
# shutdown order: top (a daemon) needs mid, mid needs base (a daemon)
daemon base
one mid 'dep=base\n'
daemon top 'dep=mid\n'
# a long stop command keeps what it depends on up, past the 12 s after which
# shutdown stops waiting for the order (akmods builds for minutes)
# ...also through a daemon (lmid) and a oneshot still waiting its turn (wait)
daemon lbase
daemon lmid 'dep=lbase\n'
one wait 'dep=lbase\n'
one long 'dep=lmid\ndep=wait\nstop_timeout_sec=30\n'; sed -i "s|^exec_stop=.*|exec_stop=/bin/sh -c \"$T/sl 13; echo long.stop >> $T/log\"|" "$S/long.svc"
# a hung stop command is bounded, and its post still runs
one hung 'stop_timeout_sec=2\n'; sed -i "s|^exec_stop=.*|exec_stop=$T/sl 100|" "$S/hung.svc"
# bind=: follows its bound though it has no process
daemon pod
one bset 'bind=pod\n'
# killed half way is not finished
one half; sed -i "s|^args=echo.*|args=echo half.start >> $T/log; exec $T/sl 50|" "$S/half.svc"
# its stop command is still running when it is evicted; it leaves its pid because a
# running() scan under qemu-user takes longer than the 2 s it gets
one ev 'stop_timeout_sec=2\n'; sed -i "s|^exec_stop=.*|exec_stop=/bin/sh -c \"echo ev.stop >> $T/log; echo \$\$ > $T/ev.pid; exec $T/sl 60\"|" "$S/ev.svc"
# the key goes away, or arrives, with a reload
one was
one gain; sed -i '/^remain_after_exit/d' "$S/gain.svc"
# finishes during shutdown: the second run waits for its dependent's stop
one fin; sed -i "s|^args=echo.*|args=echo fin.start >> $T/log; [ -e $T/fin.hold ] \|\| exit 0; while [ ! -e $T/fin.go ]; do sleep 0.1; done|" "$S/fin.svc"
daemon finh "dep=fin\nexec_stop=/bin/sh -c \"touch $T/fin.go; sleep 1\"\n"
chmod 600 "$S"/*.svc

./schema-user > "$T/out" 2>&1 &
PID=$!
until_ok '[ -S "$T/run/schema-user/ctl.sock" ]' || fail "no ctl.sock"
until_ok '[ "$(state top)" = FUNDAMENTAL ] && [ "$(state long)" = PERFECT ] && [ "$(state r)" = PERFECT ] && [ "$(state keep)" = PERFECT ] && [ "$(state bad)" = EXCISED ]' || fail "not up"
grep -q '^\(r\|keep\|gone\|mid\|hung\|skip\)\.\(stop\|post\)$' "$T/log" && fail "stop commands ran while active"
ctl status r | grep -q 'active (exited)' || fail "status r: $(ctl status r | head -3)"
ctl status plain | grep -q 'active (exited)' && fail "plain reads as active"

# start on an active one does nothing; restart stops it first, then runs it again
ctl start r | grep -q 'already active' || fail "start on active"
sleep 0.5; [ "$(n r.start)" = 1 ] || fail "start ran an active oneshot again"
ctl restart r > /dev/null
until_ok '[ "$(n r.start)" = 2 ] && [ "$(state r)" = PERFECT ]' || fail "restart"
[ "$(n r.stop)" = 1 ] && [ "$(n r.post)" = 1 ] || fail "restart: stop commands"
[ "$(tr '\n' ' ' < "$T/log" | grep -o 'r\.start.*' | tr ' ' '\n' | grep '^r\.' | tr '\n' ' ')" = "r.start r.stop r.post r.start " ] || fail "restart order"

# stop runs them once; a second stop has nothing to do
ctl stop r > /dev/null
until_ok '[ "$(n r.post)" = 2 ]' || fail "stop: no exec_stop_post"
[ "$(state r)" = EXCISED ] || fail "r after stop: $(state r)"
ctl status r | grep -q 'active (exited)' && fail "r still active after stop"
ctl stop r > /dev/null; sleep 0.5
[ "$(n r.stop)" = 2 ] || fail "a second stop ran exec_stop again"

# bind=
until_ok '[ "$(state pod)" = FUNDAMENTAL ] && [ "$(state bset)" = PERFECT ]' || fail "pod/bset not up"
ctl stop pod > /dev/null
until_ok '[ "$(n bset.post)" = 1 ]' || fail "bset's stop commands did not follow its bound"
[ "$(state bset)" = EXCISED ] || fail "bset after pod stopped: $(state bset)"
ctl start pod > /dev/null
until_ok '[ "$(n bset.start)" = 2 ] && [ "$(state bset)" = PERFECT ]' || fail "bset did not come back with pod"

# a signal is not a finished run
kill -TERM "$(ctl status half | sed -n '1s/.*pid=\([0-9]*\).*/\1/p')"
until_ok '[ "$(ctl status half | sed -n "1s/.*pid=\([0-9]*\).*/\1/p")" = 0 ]' || fail "half still running"
ctl status half | grep -q 'active (exited)' && fail "a SIGTERMed oneshot reads as finished"
ctl start half | grep -q queued || fail "a SIGTERMed oneshot can't be started again"

# a reload keeps what is active, and evicts what is gone
ctl stop ev > /dev/null; until_ok '[ -s "$T/ev.pid" ] && kill -0 "$(cat "$T/ev.pid")" 2>/dev/null' || fail "ev: exec_stop not running"
rm "$S/gone.svc" "$S/ev.svc"
sed -i '/^remain_after_exit/d' "$S/was.svc"; echo remain_after_exit=1 >> "$S/gain.svc"
ctl reload --evict > /dev/null || fail "reload"
until_ok '[ "$(n gone.post)" = 1 ]' || fail "eviction ran no stop commands"
[ "$(at gone.stop)" -lt "$(at gone.post)" ] || fail "eviction order"
[ "$(n keep.stop)" = 0 ] || fail "reload stopped keep"
ctl status keep | grep -q 'active (exited)' || fail "reload lost keep's active state"
until_ok '[ "$(n ev.post)" = 1 ]' || fail "evicted while stopping: exec_stop_post did not run"
until_ok '! kill -0 "$(cat "$T/ev.pid")" 2>/dev/null' || fail "evicted while stopping: a hung exec_stop was never killed"
ctl status gain | grep -q 'active (exited)' || fail "gaining remain_after_exit on a reload: not active"
ctl status was | grep -q 'active (exited)' && fail "dropping remain_after_exit on a reload: still active"
ctl start was | grep -q queued || fail "was can't be started again"
until_ok '[ "$(n was.start)" = 2 ]' || fail "was did not run again"

# so does a re-exec; qemu-user can't fexecve() a foreign-arch ELF, arm64 runs this natively
case "$(tr '\0' ' ' < "/proc/$PID/cmdline")" in
*/qemu-*) echo "re-exec step skipped under qemu-user" ;;
*)
    cp ./schema-user "$T/su-new"
    ctl reexec "$T/su-new" | grep -q '^ok: re-executed' || fail "reexec"
    [ "$(n keep.start)" = 1 ] && [ "$(n keep.stop)" = 0 ] || fail "re-exec ran keep again or stopped it"
    ctl status keep | grep -q 'active (exited)' || fail "re-exec lost keep's active state"
    ;;
esac

touch "$T/fin.hold"; ctl restart fin > /dev/null
until_ok '[ "$(n fin.start)" = 2 ]' || fail "fin restart"
fs=$(n fin.stop)

t0=$(date +%s)
kill -TERM "$PID"
until_ok '! kill -0 "$PID" 2>/dev/null' 250 || fail "still running 25 s after SIGTERM"
wait "$PID"; PID=
took=$(($(date +%s) - t0))
for s in keep mid hung long; do [ "$(n $s.post)" = 1 ] || fail "shutdown: $s.post ran $(n $s.post) times"; done
for s in keep mid; do [ "$(n $s.stop)" = 1 ] || fail "shutdown: $s.stop ran $(n $s.stop) times"; done
[ "$(at top.term)" -lt "$(at mid.stop)" ] && [ "$(at mid.stop)" -lt "$(at mid.post)" ] && [ "$(at mid.post)" -lt "$(at base.term)" ] ||
    fail "shutdown order"
[ "$(at long.stop)" -lt "$(at long.post)" ] && [ "$(at long.post)" -lt "$(at lbase.term)" ] || fail "lbase stopped under long's exec_stop"
[ "$(at hung.post)" -lt "$(at long.stop)" ] || fail "a hung exec_stop was not cut off at its 2 s"
[ $took -ge 13 ] && [ $took -le 18 ] || fail "shutdown took $took s"
[ -n "$(running "$T/sl")" ] && fail "hung exec_stop survived"
# each note once, and none of them in place of a round's "stop N:" line
for s in keep long; do [ "$(grep -c "$s: running its stop commands" "$T/out")" = 1 ] || fail "$s: stop note not logged once"; done
grep -q 'stop 1 (+.*: aaa' "$T/out" || fail "the first stop round was not logged"
[ "$(at long.post)" -lt "$(at lmid.term)" ] && [ "$(at wait.post)" -lt "$(at lbase.term)" ] || fail "late shutdown order"
[ "$(n fin.stop)" = $((fs + 1)) ] || fail "fin finished during shutdown: exec_stop ran $(($(n fin.stop) - fs)) times"
[ "$(n gain.stop)" = 1 ] || fail "shutdown: gain.stop ran $(n gain.stop) times"
[ "$(n was.stop)" = 0 ] || fail "shutdown: was.stop ran without the key"
# stopped, skipped by a condition, failed or without the key: nothing to stop
[ "$(n r.stop)" = 2 ] || fail "shutdown ran a stopped service's exec_stop"
for s in skip bad plain; do [ "$(n $s.stop)" = 0 ] || fail "shutdown ran $s.stop"; done

echo "test_remain_after_exit_live: ok"
