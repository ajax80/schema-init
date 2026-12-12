# a getty's vhangup() on alice's VT while a switch waits on logind: the
# switch still completes, and the VT stays mediated for the next one
. "$R/lib.sh"
ACKS_A=withhold two_users
n0=$(grep -c "VT release requested" "$LOG")
timeout 10 chvt 3 &
c=$!
python3 -c 'import fcntl, os; fd = os.open("/dev/tty2", os.O_RDWR | os.O_NOCTTY); fcntl.ioctl(fd, 0x5437)'
wait_for 5 is_fg 3
wait "$c"
sleep 1
expect "switch completed after the hangup" is_fg 3
expect "hung-up fd reopened" logged "mediation fd was hung up"
expect "no wedge (no EIO left unhandled)" not_logged "VT watchdog"
expect "bob owns VT3" front B "$BOB"
expect "alice isolated" back A "$ALICE"
chvt_to 2
chvt_to 3
expect "VT2 still mediated: the next switch away is a release" \
    [ "$(grep -c "VT release requested" "$LOG")" -ge $((n0 + 2)) ]
expect "settled" settled_ok
finish
