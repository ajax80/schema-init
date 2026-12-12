# alice's compositor never acks: the switch still completes on the ack deadline
. "$R/lib.sh"
ACKS_A=withhold two_users
t=$(date +%s%N)
timeout 10 chvt 3
wait_for 5 is_fg 3
el=$(ms_since "$t")
sleep 1
expect "switch done within 2 s without an ack (${el} ms)" [ "$el" -lt 2000 ]
expect "missing ack logged" logged "ack(s) missing"
expect "bob owns VT3" front B "$BOB"
expect "alice isolated" back A "$ALICE"
finish
