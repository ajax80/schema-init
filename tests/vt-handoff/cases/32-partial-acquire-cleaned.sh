# the incoming VT is left mid-acquire for alice's: bob's partial grant is
# cleaned up and alice gets the seat back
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
timeout 10 chvt 2
sleep 3
rm -f $O/setfacl-sleep
sleep 2
expect "VT2 in front" is_fg 2
expect "bob holds nothing" no_acl "$BOB"
expect "alice owns VT2" front A "$ALICE"
finish
