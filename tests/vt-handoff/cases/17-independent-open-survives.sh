# The stated limit: a node alice opened herself while she held its ACL stays
# open after the switch. Revocation of an ACL stops new opens only.
. "$R/lib.sh"
two_users
runuser -u alice -- python3 -c '
import fcntl, os, struct, sys, time
fd = os.open(sys.argv[1], os.O_RDWR)
while True:
    try:
        fcntl.ioctl(fd, 0xC0406400, bytearray(64))   # DRM_IOCTL_VERSION, no master needed
        r = "ok"
    except OSError as e:
        r = str(e.errno)
    open(sys.argv[2], "w").write(r)
    time.sleep(0.2)' "$CARDN" $O/indep </dev/null >/dev/null 2>&1 &
sleep 1
chvt_to 3
expect "alice's own fd still usable after the switch" sh -c "[ \"\$(cat $O/indep)\" = ok ]"
expect "but she can't open it anew" no_acl "$ALICE"
expect "and bob owns the seat" front B "$BOB"
pkill -u alice -f 'DRM_IOCTL_VERSION'
NOTE="documented limit"
finish
