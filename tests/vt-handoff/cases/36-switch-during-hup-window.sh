. "$R/lib.sh"
two_users
pid=$(logind_pid)
count_log() { grep -Fc "$1" "$LOG"; }
for i in 1 2 3 4 5; do
    a=$(count_log "adopted handoff — VT 2,")
    b=$(count_log "adopted handoff — VT 3,")
    overlap=$(timeout 10 python3 - "$pid" "$LOG" <<'PY'
import fcntl, os, signal, sys, time

pid = int(sys.argv[1])
VT_ACTIVATE = 0x5606
with open(sys.argv[2], 'rb') as log, open('/dev/tty0', 'rb') as tty:
    log.seek(0, os.SEEK_END)
    os.kill(pid, signal.SIGHUP)
    deadline = time.monotonic() + 5
    lines = b''
    while b'handing off' not in lines:
        if time.monotonic() >= deadline:
            sys.exit('handoff timed out')
        time.sleep(0.002)
        lines += log.read()
    fcntl.ioctl(tty, VT_ACTIVATE, 3)
    with open(f'/proc/{pid}/status') as status:
        pending = any(int(line.split()[1], 16) & (1 << (signal.SIGUSR1 - 1))
                      for line in status if line.startswith(('SigPnd:', 'ShdPnd:')))
    lines += log.read()
    print('pending-before-adoption-log' if pending and b'adopted handoff' not in lines
          else 'unobserved')
PY
    ) || FAILS="$FAILS; handoff or VT_ACTIVATE $i failed"
    NOTE="$NOTE $i=${overlap:-failed}"
    expect "switch $i: VT3 foreground" wait_for 10 is_fg 3
    expect "switch $i: bob owns VT3" wait_for 5 front B "$BOB"
    expect "handoff $i: VT2 adopted once" test "$(count_log "adopted handoff — VT 2,")" -eq "$((a + 1))"
    expect "handoff $i: VT3 adopted once" test "$(count_log "adopted handoff — VT 3,")" -eq "$((b + 1))"
    chvt_to 2
    expect "switch $i: alice owns VT2" wait_for 5 front A "$ALICE"
done
expect "same pid, alive" kill -0 "$pid"
# the pre-fix build still completed each switch, but only through the
# pending-switch fallback after the kernel had forgotten the release
expect "the kernel never forgot a pending release" not_logged "VT_RELDISP(1) failed: Invalid argument"
expect "settled" settled_ok
finish
