# the incoming VT is left while its grant is in flight: the stale acquire is
# abandoned and its grant revoked
. "$R/lib.sh"
reset
start_logind
session 11 alice 2
session 12 bob 3
chvt_to 2
comp A 11 alice
echo 0.6 > $O/setfacl-sleep
timeout 10 chvt 3
sleep 0.3
timeout 10 chvt 4
sleep 3
rm -f $O/setfacl-sleep
sleep 2
expect "VT4 in front" is_fg 4
expect "abandon logged" logged "VT moved during the acquire of session 12"
expect "bob holds nothing" no_acl "$BOB"
expect "alice isolated" back A "$ALICE"
finish
