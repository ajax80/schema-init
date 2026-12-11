# VT2→3→4→2 with no settling between
. "$R/lib.sh"
two_users
timeout 10 chvt 3; timeout 10 chvt 4; timeout 10 chvt 2
sleep 3
expect "VT2 in front" is_fg 2
expect "alice owns it" front A "$ALICE"
expect "bob isolated" back B "$BOB"
chvt_to 3
expect "still switching afterwards" front B "$BOB"
finish
