# the foreground can't be read: the switch completes, nobody is granted, and
# the seat recovers once it can be read again
. "$R/lib.sh"
two_users
fault FG EIO
timeout 10 chvt 3
wait_for 5 is_fg 3
sleep 2
expect "unreadable logged" logged "foreground unreadable"
expect "bob not granted" no_acl "$BOB"
expect "bob's DRM paused" dev_paused B "$CARD"
expect "alice isolated" back A "$ALICE"
heal
expect "bob gets VT3 once fg reads again" wait_for 12 front B "$BOB"
finish
