# alice acks 1.5 s late, past the deadline: the ack is dropped, nothing breaks
. "$R/lib.sh"
ACKS_A=late=1500 two_users
SETTLE=2.5 chvt_to 3
expect "late ack dropped" logged "outside a release — dropped"
expect "bob owns VT3" front B "$BOB"
expect "alice isolated" back A "$ALICE"
SETTLE=2.5 chvt_to 2
expect "alice back on VT2" front A "$ALICE"
expect "bob isolated" back B "$BOB"
finish
