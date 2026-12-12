# alice's revoke keeps failing: bob is never granted that node
. "$R/lib.sh"
two_users
setfacl_fail x "$CARDN"
chvt_to 3
sleep 8
expect "bob still not granted after the fast-retry window" no_acl "$BOB"
expect "bob's DRM still paused" dev_paused B "$CARD"
chvt_to 2
expect "alice still works" front A "$ALICE"
heal
chvt_to 3
expect "after healing bob gets VT3" wait_for 10 front B "$BOB"
finish
