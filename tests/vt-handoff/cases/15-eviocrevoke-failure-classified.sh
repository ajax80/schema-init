# EVIOCREVOKE fails: logged as isolation NOT established, the fd honestly
# still reads, and the obligation revokes it once it can
. "$R/lib.sh"
two_users
fault EVIOCREVOKE EIO
chvt_to 3
expect "classified in the log" logged "isolation NOT established"
expect "not hidden: alice's evdev still reads" st_is A evdev EAGAIN
heal
expect "revoked on retry" wait_for 10 st_is A evdev ENODEV
expect "and its dup" st_is A dup ENODEV
finish
