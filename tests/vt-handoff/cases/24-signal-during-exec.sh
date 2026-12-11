# switches racing re-execs: every signal is handled by the live process
. "$R/lib.sh"
two_users
pid=$(logind_pid)
for i in 1 2 3 4 5; do
    kill -HUP "$pid"
    timeout 10 chvt 3
    timeout 10 chvt 2
done
sleep 3
expect "same pid, alive" kill -0 "$pid"
expect "re-exec'd" logged "handing off"
expect "VT2 in front" is_fg 2
expect "settled" settled_ok
chvt_to 3
expect "bob owns VT3 after" front B "$BOB"
finish
