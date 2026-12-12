# a switch begun while the re-exec'd process is still starting (its VT signals
# blocked) completes: adoption must not re-issue VT_SETMODE, which resets the
# kernel's pending switch, on a VT still in VT_PROCESS
. "$R/lib.sh"
two_users
pid=$(logind_pid)
for i in 1 2 3 4 5; do
    n=$(grep -c "handing off" "$LOG")
    kill -HUP "$pid"
    wait_for 5 sh -c "[ \$(grep -c 'handing off' $LOG) -gt $n ]"
    timeout 10 chvt 3
    expect "switch $i begun during the exec window completed" is_fg 3
    expect "switch $i: bob owns VT3" wait_for 5 front B "$BOB"
    chvt_to 2
done
expect "same pid, alive" kill -0 "$pid"
expect "adopted each time" [ "$(grep -c 'adopted handoff' "$LOG")" -ge 5 ]
expect "settled" settled_ok
finish
