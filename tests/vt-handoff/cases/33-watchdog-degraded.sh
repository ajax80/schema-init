# fg unreadable and VT_RELDISP failing: DEGRADED, nobody granted, recovers
. "$R/lib.sh"
two_users
fault FG EIO
fault RELDISP EIO
timeout 20 chvt 3 &
j1=$!
expect "DEGRADED logged" wait_for 10 logged "VT DEGRADED"
expect "bob not granted" no_acl "$BOB"
expect "alice isolated" back A "$ALICE"
heal
wait "$j1"
expect "recovers: front VT's owner has the seat" wait_for 15 settled_ok
finish
