# bob's compositor starts while alice is in front: inert devices, alice untouched
. "$R/lib.sh"
reset
start_logind
session 11 alice 2
session 12 bob 3
chvt_to 2
comp A 11 alice
comp B 12 bob
expect "alice keeps the seat" front A "$ALICE"
expect "bob's TakeDevice is inert" back B "$BOB"
expect "bob's devices reported inactive" grep -q '"inactive": true' $O/B.jsonl
chvt_to 3
expect "bob owns VT3 after the switch" front B "$BOB"
expect "alice isolated" back A "$ALICE"
finish
