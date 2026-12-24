#!/bin/sh
# schema-user re-execs in place: same pid, its services kept.
set -u
cd "$(dirname "$0")/.."
[ "$(id -u)" = 0 ] && { echo "test_schema_user_reexec: skipped (root)"; exit 0; }
[ -x ./schema-user ] || { echo "FAIL: no ./schema-user"; exit 1; }
T=$(mktemp -d)
export XDG_RUNTIME_DIR=$T/run XDG_STATE_HOME=$T/state XDG_CONFIG_HOME=$T/cfg
export SCHEMA_USER_IMPORT=
unset WAYLAND_DISPLAY DBUS_SESSION_BUS_ADDRESS
PID=
cleanup() {
    [ -n "$PID" ] && kill -KILL "$PID" 2>/dev/null
    pkill -KILL -f "$T/" 2>/dev/null
    rm -rf "$T"
}
trap cleanup EXIT
fail() { echo "FAIL: $*"; [ -f "$T/out" ] && tail -20 "$T/out"; exit 1; }
until_ok() { i=0; while ! eval "$1"; do i=$((i + 1)); [ $i -ge 100 ] && return 1; sleep 0.1; done; }

S=$T/run/schema-user/services
mkdir -m700 "$T/run"
mkdir -p "$S" "$T/cfg"
chmod 700 "$T/run/schema-user" "$S"
cp ./schema-user "$T/su-old"
cp ./schema-user "$T/su-new"
printf '#!/bin/sh\necho "err: nope"\nexit 1\n' > "$T/bad"
chmod +x "$T/bad"

st() { ./schema-ctl --user status 2>&1; }
rx() { ./schema-ctl --user reexec "$@" 2>&1; }
pid_of() { st | sed -n "s/^ *$1 *pid=\([0-9]*\) .*/\1/p"; }
start() {
    "$T/su-old" > "$T/out" 2>&1 &
    PID=$!
    until_ok '[ -S "$T/run/schema-user/ctl.sock" ]' || fail "no ctl.sock"
}
stop() {
    kill -TERM "$PID"
    until_ok '! kill -0 '"$PID"' 2>/dev/null' || fail "schema-user $PID did not stop"
    wait "$PID"
    PID=
}

# zero services: a user with nothing enabled re-execs too
start
r=$(rx "$T/su-new")
echo "$r" | grep -Eq "^ok: re-executed into .*, 0 services adopted, 0 new" || fail "zero services: $r"
stop

printf 'name=a\nexec=/bin/sh\nargs=-c\nargs=trap "date +%%s%%N > %s/a.stop; exit 0" TERM; while :; do sleep 1 & wait; done\nstable_secs=1\n' \
    "$T" > "$S/a.svc"
chmod 600 "$S/a.svc"
start
until_ok 'st | grep -Eq "^ +a +pid=[1-9][0-9]* +state=FUNDAMENTAL"' || { st; fail "a not FUNDAMENTAL"; }
A=$(pid_of a)
CG=$(cat "/proc/$A/cgroup")

# adopt: same schema-user pid, same service pid and cgroup, new binary, argv[0] kept
r=$(rx "$T/su-new")
echo "$r" | grep -Eq "^ok: re-executed into .*, 1 services adopted, 0 new" || fail "adopt: $r"
kill -0 "$PID" || fail "schema-user gone after re-exec"
[ "$(readlink "/proc/$PID/exe")" = "$T/su-new" ] || fail "exe is $(readlink "/proc/$PID/exe")"
[ "$(tr '\0' '\n' < "/proc/$PID/cmdline" | head -1)" = "$T/su-old" ] || fail "argv[0] changed: $(tr '\0' ' ' < "/proc/$PID/cmdline")"
[ "$(pid_of a)" = "$A" ] || fail "a pid $A -> $(pid_of a)"
[ "$(cat "/proc/$A/cgroup")" = "$CG" ] || fail "a cgroup changed"
# still supervised by the new image
kill -KILL "$A"
until_ok '[ -n "$(pid_of a)" ] && [ "$(pid_of a)" != 0 ] && [ "$(pid_of a)" != '"$A"' ]' || { st; fail "a not respawned after re-exec"; }
A=$(pid_of a)

# a .svc changed since it was loaded: the re-exec goes through, and the service
# keeps its old settings until a reload, over a second re-exec too
cp "$S/a.svc" "$T/a.orig"
printf 'env=CHANGED=1\n' >> "$S/a.svc"
for i in 1 2; do
    r=$(rx "$T/su-new")
    echo "$r" | grep -Eq "^ok: re-executed into .*, 1 services adopted, 0 new; 1 keeps its old settings until the next reload: a$" ||
        fail "changed .svc, re-exec $i: $r"
    [ "$(pid_of a)" = "$A" ] || fail "a moved, re-exec $i with a changed .svc"
done
# the rest of the old config stays with it: a new .svc waits, a changed .grp or a
# service gone from disk refuses
printf 'name=n\nexec=/bin/sleep\nargs=99\n' > "$S/n.svc"
chmod 600 "$S/n.svc"
r=$(rx "$T/su-new")
echo "$r" | grep -Eq "0 new; 1 keeps its old settings until the next reload: a; 1 new waits too$" || fail "new beside a kept one: $r"
st | grep -Eq "^ +n " && fail "a new service started beside a kept one"
rm "$S/n.svc"
printf 'name=g\nmember=a\n' > "$S/g.grp"
chmod 600 "$S/g.grp"
r=$(rx "$T/su-new")
echo "$r" | grep -q "^err: a .grp and a .svc have changed" || fail "changed .grp beside a kept .svc: $r"
rm "$S/g.grp"
# broken on disk: still kept, not lost
cp "$S/a.svc" "$T/a.changed"
echo 'mem_limit=junk' >> "$S/a.svc"
r=$(rx "$T/su-new")
echo "$r" | grep -Eq "^ok: .*; 1 keeps its old settings until the next reload: a$" || fail "broken .svc: $r"
[ "$(pid_of a)" = "$A" ] || fail "a moved with a broken .svc"
cp "$T/a.changed" "$S/a.svc"
respawn() {
    kill -KILL "$A"
    until_ok '[ -n "$(pid_of a)" ] && [ "$(pid_of a)" != 0 ] && [ "$(pid_of a)" != '"$A"' ]' || { st; fail "a not respawned"; }
    A=$(pid_of a)
}
respawn
tr '\0' '\n' < "/proc/$A/environ" | grep -qx CHANGED=1 && fail "a took the changed .svc before a reload"
./schema-ctl --user reload > /dev/null || fail "reload of the changed .svc"
respawn
tr '\0' '\n' < "/proc/$A/environ" | grep -qx CHANGED=1 || fail "a did not take the changed .svc after the reload"
cp "$T/a.orig" "$S/a.svc"
./schema-ctl --user reload > /dev/null || fail "reload back"
r=$(rx "$T/su-new")
echo "$r" | grep -Eq "^ok: re-executed into .*, 1 services adopted, 0 new$" || fail "re-exec after the reload: $r"

# a binary that fails its dry run: refused, nothing moves
r=$(rx "$T/bad")
echo "$r" | grep -q "^err:" || fail "bad binary accepted: $r"
kill -0 "$PID" || fail "schema-user gone after refused re-exec"
[ "$(readlink "/proc/$PID/exe")" = "$T/su-new" ] || fail "exe after refusal: $(readlink "/proc/$PID/exe")"
[ "$(pid_of a)" = "$A" ] || fail "a moved after refusal"

# a dependency cycle: refused at the dry run
printf 'name=x\nexec=/bin/true\noneshot=1\ndep=y\n' > "$S/x.svc"
printf 'name=y\nexec=/bin/true\noneshot=1\ndep=x\n' > "$S/y.svc"
r=$(rx "$T/su-new")
echo "$r" | grep -q "^err:.*cycle" || fail "cycle not refused: $r"
rm "$S/x.svc" "$S/y.svc"
[ "$(pid_of a)" = "$A" ] || fail "a moved after cycle refusal"

# again, from the re-exec'd image: the lock and the default path are carried
r=$(rx)
echo "$r" | grep -Eq "^ok: re-executed into .*, 1 services adopted" || fail "second re-exec: $r"
[ "$(readlink "/proc/$PID/exe")" = "$T/su-old" ] || fail "default path is not argv[0]: $(readlink "/proc/$PID/exe")"
"$T/su-new" > "$T/second" 2>&1 && fail "second instance started after re-exec"
grep -q "already running" "$T/second" || fail "second instance: $(cat "$T/second")"

# environment survives: a service added now still sees XDG_RUNTIME_DIR
printf 'name=envdump\nexec=/bin/sh\nargs=-c\nargs=env > %s/env\noneshot=1\n' "$T" > "$S/envdump.svc"
chmod 600 "$S/envdump.svc"
./schema-ctl --user add envdump > /dev/null || fail "add envdump"
until_ok '[ -s "$T/env" ]' || fail "envdump did not run"
grep -qx "XDG_RUNTIME_DIR=$T/run" "$T/env" || fail "XDG_RUNTIME_DIR lost: $(grep XDG_RUNTIME_DIR "$T/env")"

# SIGTERM still stops it in order (held signals unblocked after adopt)
kill -TERM "$PID"
until_ok '! kill -0 '"$PID"' 2>/dev/null' || fail "SIGTERM ignored after re-exec"
wait "$PID"; rc=$?
PID=
[ "$rc" = 0 ] || fail "exit $rc after SIGTERM"
[ -s "$T/a.stop" ] || fail "a never got SIGTERM"

# a loop pass held past the dry run's 5 s deadline (a slow daemon-reload
# import) must not turn a dry run that already finished into a timeout
printf '#!/bin/sh\n[ -e %s/slow ] && sleep 7\nexit 0\n' "$T" > "$T/imp"
chmod +x "$T/imp"
SCHEMA_USER_IMPORT=$T/imp "$T/su-old" > "$T/out" 2>&1 &
PID=$!
until_ok '[ -S "$T/run/schema-user/ctl.sock" ]' || fail "no ctl.sock (slow import)"
until_ok 'st | grep -Eq "^ +a +pid=[1-9][0-9]* +state=FUNDAMENTAL"' || { st; fail "a not up (slow import)"; }
# a dry run that takes 1 s, so the reload lands while it is pending
printf '#include <string.h>\n#include <unistd.h>\nint main(int c, char **v) { if (c > 1 && !strcmp(v[1], "--reexec-check")) sleep(1); execv("%s/su-new", v); return 127; }\n' "$T" > "$T/slow.c"
${CC:-cc} -o "$T/su-slow" "$T/slow.c" || fail "cannot build the slow wrapper"
touch "$T/slow"
rx "$T/su-slow" > "$T/rx.slow" &
RXP=$!
sleep 0.3
./schema-ctl --user daemon-reload > /dev/null 2>&1
wait "$RXP"
rm -f "$T/slow"
grep -Eq "^ok: re-executed into " "$T/rx.slow" || fail "finished dry run judged as a timeout: $(cat "$T/rx.slow")"
stop

echo "test_schema_user_reexec: ok"
