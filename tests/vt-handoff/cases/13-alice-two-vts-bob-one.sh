# alice on VT2 and VT4, bob on VT3: VT4→VT3 revokes alice before granting bob
. "$R/lib.sh"
reset
start_logind
session 11 alice 2
session 13 alice 4
session 12 bob 3
chvt_to 2; comp A 11 alice
chvt_to 4; comp A2 13 alice
chvt_to 3; comp B 12 bob
chvt_to 4
: > $O/setfacl.log
chvt_to 3
x=$(grep -n -- "-x u:$ALICE" $O/setfacl.log | head -1 | cut -d: -f1)
m=$(grep -n -- "-m u:$BOB" $O/setfacl.log | head -1 | cut -d: -f1)
expect "alice revoked ($x) before bob granted ($m)" sh -c '[ -n "$1" ] && [ -n "$2" ] && [ "$1" -lt "$2" ]' _ "$x" "$m"
expect "bob owns VT3" front B "$BOB"
expect "alice VT4 isolated" back A2 "$ALICE"
expect "alice VT2 isolated" back A "$ALICE"
finish
