# DROP_MASTER fails: bob's DRM stays paused (no SET_MASTER over alice) until
# the obligation drops alice's master
. "$R/lib.sh"
two_users
fault DROP_MASTER EIO
chvt_to 3
expect "logged" logged "DROP_MASTER failed"
expect "bob's DRM paused" dev_paused B "$CARD"
expect "bob not master" st_is B master False
heal
expect "alice's master dropped on retry" wait_for 10 st_is A master False
expect "bob resumed" wait_for 10 front B "$BOB"
finish
