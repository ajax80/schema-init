# a late ack from release N lands during release N+1 of the same device
. "$R/lib.sh"
ACKS_A=late=800 two_users
timeout 10 chvt 3 &
j1=$!
sleep 0.6
timeout 10 chvt 2 &
j2=$!
sleep 0.1
timeout 10 chvt 3 &
j3=$!
sleep 4
wait "$j1" "$j2" "$j3"
expect "settled: front VT's owner has the seat, the other none" settled_ok
chvt_to 2
expect "alice owns VT2" front A "$ALICE"
chvt_to 3
expect "bob owns VT3" front B "$BOB"
finish
