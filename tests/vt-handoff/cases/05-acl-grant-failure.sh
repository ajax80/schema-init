# bob's card grant fails: his DRM stays paused until it lands
. "$R/lib.sh"
two_users
setfacl_fail m "$CARDN"
chvt_to 3
expect "withheld logged" logged "withheld (not authorized yet)"
expect "bob not granted" no_acl "$BOB"
expect "bob's DRM paused" dev_paused B "$CARD"
expect "alice isolated" back A "$ALICE"
heal
expect "bob's DRM resumes once the grant lands" wait_for 10 front B "$BOB"
finish
