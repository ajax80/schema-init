# leaving an unmediated session (no compositor on VT4): its uid loses the seat
# before alice's is granted
. "$R/lib.sh"
reset
start_logind
session 11 alice 2
session 13 bob 4
chvt_to 2
comp A 11 alice
chvt_to 4
expect "bob active on unmediated VT4" acl "$BOB"
: > $O/setfacl.log
chvt_to 2
x=$(grep -n -- "-x u:$BOB" $O/setfacl.log | head -1 | cut -d: -f1)
m=$(grep -n -- "-m u:$ALICE" $O/setfacl.log | head -1 | cut -d: -f1)
expect "bob revoked ($x) before alice granted ($m)" sh -c '[ -n "$1" ] && [ -n "$2" ] && [ "$1" -lt "$2" ]' _ "$x" "$m"
expect "unmediated leave logged" logged "(unmediated) — session 13 leaves"
expect "alice owns VT2" front A "$ALICE"
expect "bob holds nothing" no_acl "$BOB"
finish
