# alice's revoke fails: tracked, bob is not granted that node until it's resolved
. "$R/lib.sh"
two_users
setfacl_fail x "$CARDN"
chvt_to 3
expect "alice's ACL still there (revoke failed)" acl "$ALICE"
expect "bob not granted while alice's revoke is owed" no_acl "$BOB"
expect "bob's DRM paused" dev_paused B "$CARD"
expect "alice's DRM not master" st_is A master False
heal
expect "alice revoked on retry" wait_for 10 no_acl "$ALICE"
expect "then bob granted and resumed" wait_for 10 front B "$BOB"
finish
