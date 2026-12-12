# HUP while stable re-execs at once; HUP mid-release defers, then re-execs
. "$R/lib.sh"
ACKS_A=withhold two_users
pid=$(logind_pid)
kill -HUP "$pid"
expect "stable: re-exec'd" wait_for 10 logged "handing off"
sleep 2
expect "stable: same pid" kill -0 "$pid"
chvt_to 3
expect "after HUP: bob owns VT3" front B "$BOB"
chvt_to 2
expect "after HUP: alice owns VT2" front A "$ALICE"
timeout 10 chvt 3 &
j1=$!
sleep 0.1
kill -HUP "$pid"
wait "$j1"
expect "mid-release: deferred" wait_for 5 logged "deferring re-exec"
expect "mid-release: re-exec'd after" wait_for 10 sh -c "[ \$(grep -c 'handing off' $LOG) -ge 2 ]"
sleep 2
expect "same pid" kill -0 "$pid"
expect "bob owns VT3" front B "$BOB"
chvt_to 2
expect "alice owns VT2" front A "$ALICE"
finish
