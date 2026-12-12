# SET_MASTER fails: no DRM ResumeDevice for bob until it succeeds
. "$R/lib.sh"
two_users
fault SET_MASTER EIO
chvt_to 3
expect "logged" logged "SET_MASTER failed"
expect "bob's DRM paused" dev_paused B "$CARD"
heal
expect "bob resumed after recovery" wait_for 10 front B "$BOB"
finish
