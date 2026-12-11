# stuck SWITCH_PENDING: the watchdog settles it and the deferred HUP proceeds
. "$R/lib.sh"
two_users
pid=$(logind_pid)
fault FG EIO
timeout 10 chvt 3
wait_for 5 is_fg 3
kill -HUP "$pid"
expect "HUP deferred" wait_for 5 logged "deferring re-exec"
heal
expect "watchdog settles" wait_for 12 logged "VT watchdog"
expect "bob owns VT3" wait_for 12 front B "$BOB"
expect "deferred re-exec happened" wait_for 12 logged "handing off"
expect "same pid" kill -0 "$pid"
chvt_to 2
expect "alice owns VT2" front A "$ALICE"
finish
