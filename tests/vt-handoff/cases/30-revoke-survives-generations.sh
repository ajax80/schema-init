# a failed revoke outlives several switches and alice's logout
. "$R/lib.sh"
two_users
setfacl_fail x "$CARDN"
chvt_to 3
chvt_to 2
chvt_to 3
end_session 11
sleep 3
expect "alice's ACL still there" acl "$ALICE"
expect "bob still not granted" no_acl "$BOB"
expect "bob's DRM paused" dev_paused B "$CARD"
heal
expect "alice revoked" wait_for 10 no_acl "$ALICE"
expect "bob resumed" wait_for 10 front B "$BOB"
finish
