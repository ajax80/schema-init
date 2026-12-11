# alice's evdev isn't revoked: bob's same device isn't resumed until it is
. "$R/lib.sh"
two_users
fault EVIOCREVOKE EIO
chvt_to 3
expect "bob's evdev paused" dev_paused B "$EVDEV"
expect "bob's DRM fine" dev_live B "$CARD"
heal
expect "alice's revoked on retry" wait_for 10 st_is A evdev ENODEV
expect "then bob's resumed" wait_for 10 dev_live B "$EVDEV"
finish
