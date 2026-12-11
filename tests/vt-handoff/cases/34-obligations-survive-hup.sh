# a failed revoke is carried across a re-exec
. "$R/lib.sh"
two_users
setfacl_fail x "$CARDN"
chvt_to 3
pid=$(logind_pid)
kill -HUP "$pid"
expect "re-exec'd" wait_for 10 logged "handing off"
sleep 3
expect "same pid" kill -0 "$pid"
expect "bob still not granted after the exec" no_acl "$BOB"
expect "alice's revoke still owed" acl "$ALICE"
heal
expect "alice revoked by the new process" wait_for 10 no_acl "$ALICE"
expect "bob resumed" wait_for 10 front B "$BOB"
finish
