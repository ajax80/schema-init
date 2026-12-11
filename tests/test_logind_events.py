#!/usr/bin/env python3
"""Event-driven schema-logind (#644): watchers, EventDriver, and the reconciler
changes they rely on.

Own private bus and temp rundir; never touches the live logind.

  ./tests/test_logind_events.py        exit 0 all pass, 1 any fail
"""
import os
import pwd
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

TMP = tempfile.mkdtemp(prefix='schema-logind-events-')
RUNDIR = os.path.join(TMP, 'run-systemd')
CG = os.path.join(TMP, 'cgroup')
LINGER = os.path.join(TMP, 'lib', 'linger')
UDEV = os.path.join(TMP, 'udev-data')
VTFILE = os.path.join(TMP, 'activevt')
for _d in (RUNDIR + '/sessions', RUNDIR + '/seats', RUNDIR + '/users', CG,
           os.path.dirname(LINGER), UDEV):
    os.makedirs(_d, exist_ok=True)
with open(VTFILE, 'w') as f:
    f.write('tty2\n')

os.environ.update({
    'SCHEMA_LOGIND_RUN_DIR': RUNDIR,
    'SCHEMA_CGROUP_ROOT': CG,
    'SCHEMA_LINGER_DIR': LINGER,
    'SCHEMA_LOGIND_UDEV_DATA': UDEV,
    'SCHEMA_LOGIND_DEV_DIR': TMP,
    'SCHEMA_LOGIND_ACTIVE_VT': VTFILE,
    'SCHEMA_LOGIND_RECONCILE_S': '10',
})

sys.path.insert(0, os.path.join(REPO, 'scripts'))
import importlib.util
spec = importlib.util.spec_from_file_location(
    'schema_logind', os.path.join(REPO, 'scripts', 'schema-logind.py'))
L = importlib.util.module_from_spec(spec)
spec.loader.exec_module(L)

import dbus
import dbus.bus
from dbus.mainloop.glib import DBusGMainLoop
DBusGMainLoop(set_as_default=True)

UID = os.getuid()
ME = pwd.getpwuid(UID).pw_name
results = []
_busd = None


def check(name, ok, detail=''):
    results.append((name, ok, detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ''))
    return ok


def private_bus():
    global _busd
    if _busd is None:
        _busd = subprocess.Popen(['dbus-daemon', '--session', '--print-address', '--nofork'],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        private_bus.addr = _busd.stdout.readline().strip()
    return dbus.bus.BusConnection(private_bus.addr)


def write_session(sid, leader, **extra):
    body = {'UID': UID, 'USER': ME, 'ACTIVE': 1, 'STATE': 'active', 'SEAT': 'seat0',
            'VTNR': 2, 'TYPE': 'wayland', 'CLASS': 'user', 'LEADER': leader}
    start = L.proc_starttime_ticks(leader)
    if start:
        body['LEADER_STARTTIME'] = start
    body.update(extra)
    tmp = os.path.join(RUNDIR, 'sessions', '.%s.tmp' % sid)
    with open(tmp, 'w') as f:
        f.write(''.join('%s=%s\n' % kv for kv in body.items()))
    os.rename(tmp, os.path.join(RUNDIR, 'sessions', str(sid)))


def clear_sessions():
    d = os.path.join(RUNDIR, 'sessions')
    for n in os.listdir(d):
        os.unlink(os.path.join(d, n))


# -- Task 1: reconciler prerequisites ----------------------------------------

def test_reconcile_grace_deadline():
    sv = L.UserSupervisors()
    sleeper = subprocess.Popen(['sleep', '30'])
    try:
        st = sv._st(UID)
        st['pid'], st['start'] = sleeper.pid, L.proc_starttime_ticks(sleeper.pid)
        d = sv.reconcile([], now=100.0)
        check('reconcile: grace deadline returned',
              d == 100.0 + L.USER_GRACE_S, repr(d))
    finally:
        sleeper.kill(); sleeper.wait()


def test_reconcile_backoff_deadline():
    sv = L.UserSupervisors()
    st = sv._st(UID)
    sv._crashed(UID, st, 100.0)
    # uid stays wanted so the entry is kept; _start declines (now < next_start)
    d = sv.reconcile([UID], now=100.5)
    check('reconcile: backoff deadline returned',
          d == 100.0 + L.USER_BACKOFF_S[0], repr(d))


def test_reconcile_idle_none():
    d = L.UserSupervisors().reconcile([], now=1.0)
    check('reconcile: nothing pending is None', d is None, repr(d))


def test_write_back_unchanged_skips():
    clear_sessions()
    write_session(7, os.getpid())
    path = os.path.join(RUNDIR, 'sessions', '7')
    rec = L.scan_session_files()['7']
    obj = L.Login1Session.__new__(L.Login1Session)
    obj.sid, obj.record = '7', rec
    before = os.stat(path)
    obj._write_back_active(True)
    after = os.stat(path)
    check('write-back: unchanged content is not rewritten',
          (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns))
    obj._write_back_active(False)
    check('write-back: a real change is still written',
          L.read_state_file(path).get('ACTIVE') == '0')
    clear_sessions()


def test_resolve_dead_leader():
    clear_sessions()
    leader = subprocess.Popen(['sleep', '30'])
    write_session(8, leader.pid)
    reg = L.SessionRegistry(private_bus())
    reg.sync()
    present = '8' in reg.sessions
    leader.kill(); leader.wait()
    got = reg.find('8')
    check('resolve: live session found first', present)
    check('resolve: dead-leader session is not handed out',
          got is None and '8' not in reg.sessions, repr(got))
    for o in list(reg.sessions.values()):
        o.shutdown()
    clear_sessions()


# -- Task 2: watchers ---------------------------------------------------------

def _names(events):
    return {(m, n) for _, m, n in events}


def test_inotify_create_rename():
    d = tempfile.mkdtemp(dir=TMP)
    w = L.InotifyWatch()
    try:
        wd = w.add(d, L.InotifyWatch.IN_CREATE | L.InotifyWatch.IN_MOVED_TO)
        open(os.path.join(d, '.3.tmp'), 'w').close()
        os.rename(os.path.join(d, '.3.tmp'), os.path.join(d, '3'))
        ev = w.drain()
        check('inotify: create seen',
              any(m & L.InotifyWatch.IN_CREATE and n == '.3.tmp' for _, m, n in ev), repr(ev))
        check('inotify: rename-over seen',
              any(m & L.InotifyWatch.IN_MOVED_TO and n == '3' and x == wd for x, m, n in ev),
              repr(ev))
        check('inotify: drained queue is empty', w.drain() == [])
    finally:
        w.close(); w.close()


def test_inotify_bounded():
    d = tempfile.mkdtemp(dir=TMP)
    w = L.InotifyWatch()
    try:
        w.add(d, L.InotifyWatch.IN_CREATE)
        for i in range(2000):
            open(os.path.join(d, 'f%d' % i), 'w').close()
        first = w.drain(max_bytes=4096)
        second = w.drain(max_bytes=4096)
        check('inotify: one drain is bounded', 0 < len(first) <= 4096 // 16, str(len(first)))
        check('inotify: the rest waits for the next drain', len(second) > 0)
    finally:
        w.close()


def test_inotify_dir_removed():
    d = tempfile.mkdtemp(dir=TMP)
    w = L.InotifyWatch()
    try:
        wd = w.add(d, L.InotifyWatch.IN_CREATE)
        os.rmdir(d)
        ev = w.drain()
        gone = L.InotifyWatch.IN_DELETE_SELF | L.InotifyWatch.IN_IGNORED
        check('inotify: removed dir reported', any(x == wd and m & gone for x, m, _ in ev),
              repr(ev))
        check('inotify: add on a missing dir is None', w.add(d, L.InotifyWatch.IN_CREATE) is None)
    finally:
        w.close()


def test_vt_ack_reads_regular_file():
    f = os.path.join(TMP, 'vt-ack')
    with open(f, 'w') as fh:
        fh.write('tty3\n')
    v = L.VtNotify(f)
    try:
        first = v.ack()
        with open(f, 'r+') as fh:
            fh.write('tty4\n')
        check('vt: ack reads and seeks', (first, v.ack()) == ('tty3', 'tty4'))
    finally:
        v.close(); v.close()


def test_vt_is_sysfs():
    real = '/sys/class/tty/tty0/active'
    if os.path.exists(real):
        check('vt: tty0/active is sysfs', L.VtNotify.is_sysfs(real))
    check('vt: a tmp file is not sysfs', not L.VtNotify.is_sysfs(VTFILE))


def test_childpipe_wakes():
    import select
    cp = L.ChildPipe()
    cp.install()
    try:
        pid = os.fork()
        if pid == 0:
            os._exit(3)
        r, _, _ = select.select([cp.fd], [], [], 1.0)
        n = cp.drain()
        got, status = os.waitpid(pid, 0)
        check('childpipe: SIGCHLD wakes the pipe', bool(r) and n >= 1, str(n))
        check('childpipe: our child is still ours to reap',
              got == pid and os.WEXITSTATUS(status) == 3)
    finally:
        cp.uninstall(); cp.close(); cp.close()


def test_childpipe_no_steal():
    cp = L.ChildPipe()
    cp.install()
    try:
        rc = subprocess.run(['sh', '-c', 'exit 7']).returncode
        check('childpipe: subprocess.run keeps its status', rc == 7, str(rc))
    finally:
        cp.uninstall(); cp.close()


# -- Task 3: EventDriver ------------------------------------------------------

from gi.repository import GLib

SYSVT = '/sys/class/tty/tty0/active'
HAVE_SYSVT = os.access(SYSVT, os.R_OK)


def spin(secs):
    ctx = GLib.MainContext.default()
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if not ctx.iteration(False):
            time.sleep(0.002)


class FakeReg:
    def __init__(self):
        self.polls = 0
        self.deadline = None
        self.on_poll = None

    def poll(self):
        self.polls += 1
        if self.on_poll:
            self.on_poll()
        return True

    def fingerprint(self):
        return self.polls

    def next_deadline(self):
        return self.deadline() if callable(self.deadline) else self.deadline


def driver(reg=None, vt=None):
    reg = reg or FakeReg()
    d = L.EventDriver(reg, vt_path=vt or SYSVT,
                      dirs=(os.path.join(RUNDIR, 'sessions'), UDEV), linger=LINGER)
    return reg, d


def stop(d):
    d.enter_legacy('test end')
    if d._legacy is not None:
        GLib.source_remove(d._legacy)
        d._legacy = None
    spin(0.05)


def needs_vt(name):
    if not HAVE_SYSVT:
        check(name + ' (skipped: no readable %s)' % SYSVT, True)
        return False
    return True


def test_session_file_wakes_sync():
    if not needs_vt('driver: session file wakes a sync'):
        return
    clear_sessions()
    reg, d = driver()
    try:
        check('driver: starts event-driven', d.start() == 'event', str(d.mode))
        spin(0.2)
        reg.polls = 0
        write_session(9, os.getpid())
        spin(0.3)
        check('driver: session file wakes a sync', 1 <= reg.polls <= 2, str(reg.polls))
    finally:
        stop(d); clear_sessions()


def test_burst_coalesces():
    if not needs_vt('driver: burst coalesces'):
        return
    reg, d = driver()
    d.start(); spin(0.2); reg.polls = 0
    try:
        for i in range(1000):
            open(os.path.join(UDEV, 'b%d' % i), 'w').close()
        spin(0.5)
        check('driver: 1000 events coalesce to a few syncs', 1 <= reg.polls <= 5, str(reg.polls))
    finally:
        stop(d)
        for n in os.listdir(UDEV):
            os.unlink(os.path.join(UDEV, n))


def test_self_write_converges():
    if not needs_vt('driver: real registry converges'):
        return
    clear_sessions()
    write_session(10, os.getpid(), ACTIVE=0, STATE='online')
    reg = L.SessionRegistry(private_bus())
    n = [0]
    real = reg.poll
    def counted():
        n[0] += 1
        return real()
    reg.poll = counted
    _, d = driver(reg)
    try:
        d.start()
        spin(1.0)
        settled = n[0]
        spin(1.0)
        check('driver: real registry settles after its own writes',
              settled <= 4 and n[0] == settled and d.mode == 'event',
              'settled=%d later=%d mode=%s' % (settled, n[0], d.mode))
    finally:
        stop(d)
        for o in list(reg.sessions.values()):
            o.shutdown()
        clear_sessions()


def test_feedback_loop_trips_aggregate():
    if not needs_vt('driver: feedback loop falls back'):
        return
    reg, d = driver()
    i = [0]
    def churn():
        i[0] += 1
        open(os.path.join(UDEV, 'loop%d' % i[0]), 'w').close()
    reg.on_poll = churn
    d.start()
    try:
        spin(L.AGG_SECS + 1.5)
        check('driver: a sync that never converges falls back', d.mode == 'legacy',
              'mode=%s syncs=%d' % (d.mode, reg.polls))
        check('driver: a non-converging loop is rate-capped while it lasts',
              reg.polls <= 1000 / L.SYNC_GAP_MS * (L.AGG_SECS + 1.5) + 10, str(reg.polls))
    finally:
        reg.on_poll = None
        stop(d)
        for n in os.listdir(UDEV):
            os.unlink(os.path.join(UDEV, n))


def test_spin_guard():
    if not needs_vt('driver: empty readiness falls back'):
        return
    reg, d = driver()
    d.start(); spin(0.1)
    r, w = os.pipe()
    os.write(w, b'x')       # readable forever, never drained
    class Empty:
        fd = r
        def drain(self, max_bytes=0):
            return []
        def close(self):
            pass
    real = d._ino
    d._ino = Empty()
    GLib.source_remove(d._sources['inotify'])
    d._sources['inotify'] = GLib.io_add_watch(r, GLib.PRIORITY_DEFAULT, GLib.IO_IN, d._on_inotify)
    try:
        spin(1.2)
        check('driver: empty readiness falls back', d.mode == 'legacy', str(d.mode))
    finally:
        real.close(); stop(d); os.close(r); os.close(w)


def test_enter_legacy_idempotent():
    if not needs_vt('driver: enter_legacy idempotent'):
        return
    import io
    reg, d = driver()
    d.start(); spin(0.05)
    fds = [d._ino.fd, d._vt.fd, d._child.fd]
    old, sys.stderr = sys.stderr, io.StringIO()
    try:
        d.enter_legacy('one'); first = d._legacy
        d.enter_legacy('two')
        log = sys.stderr.getvalue()
    finally:
        sys.stderr = old
    closed = []
    for fd in fds:
        try:
            os.fstat(fd); closed.append(False)
        except OSError:
            closed.append(True)
    check('driver: legacy timer armed once', first is not None and d._legacy == first)
    check('driver: fallback logged once', log.count('event sources off') == 1, log)
    check('driver: event fds closed', all(closed), str(closed))
    check('driver: no event sources left', not d._sources and d._idle is None
          and d._deadline is None and d._reconcile is None)
    stop(d)


def test_deadline_never_zero():
    if not needs_vt('driver: past deadline is clamped'):
        return
    reg, d = driver()
    reg.deadline = lambda: time.monotonic() - 1
    d.start()
    try:
        spin(2.0)
        check('driver: a past deadline re-arms at >=250 ms', reg.polls <= 2 / 0.25 + 2,
              str(reg.polls))
    finally:
        reg.deadline = None; stop(d)


def test_essential_dir_replaced():
    if not needs_vt('driver: replaced dir re-watched'):
        return
    clear_sessions()
    reg, d = driver()
    d.start(); spin(0.1)
    sdir = os.path.join(RUNDIR, 'sessions')
    try:
        os.rmdir(sdir); os.mkdir(sdir)
        spin(0.2); reg.polls = 0
        write_session(11, os.getpid())
        spin(0.3)
        check('driver: replaced sessions dir is re-watched',
              d.mode == 'event' and reg.polls >= 1, 'mode=%s polls=%d' % (d.mode, reg.polls))
    finally:
        stop(d); clear_sessions()


def test_no_sysfs_vt_starts_legacy():
    reg, d = driver(vt=VTFILE)
    check('driver: no sysfs VT starts legacy', d.start() == 'legacy')
    stop(d)


def test_storm_does_not_starve():
    if not needs_vt('driver: storm does not starve'):
        return
    import threading
    reg, d = driver()
    d.start(); spin(0.1)
    ticks = [0]
    def tick():
        ticks[0] += 1
        return True
    marker = GLib.timeout_add(10, tick)
    halt = threading.Event()
    def storm():
        i = 0
        while not halt.is_set():
            open(os.path.join(UDEV, 's%d' % (i % 500)), 'w').close()
            i += 1
    t = threading.Thread(target=storm); t.start()
    try:
        spin(1.0)
    finally:
        halt.set(); t.join()
        GLib.source_remove(marker)
    check('driver: an inotify storm does not starve the loop', ticks[0] >= 20, str(ticks[0]))
    check('driver: a busy (non-empty) storm is not a spin', d.mode == 'event', str(d.mode))
    check('driver: storm syncs are rate-capped', reg.polls <= 1000 / L.SYNC_GAP_MS + 5, str(reg.polls))
    stop(d)
    for n in os.listdir(UDEV):
        os.unlink(os.path.join(UDEV, n))


def test_vt_ack_under_mediation():
    if not needs_vt('driver: vt ack under mediation'):
        return
    reg, d = driver()
    d.start(); spin(0.05)
    class Spy:
        acks = 0
        fd = None
        def ack(self):
            Spy.acks += 1
            return 'tty2'
        def close(self):
            pass
    real, d._vt = d._vt, Spy()
    try:
        keep = d._on_vt(None, GLib.IO_PRI | GLib.IO_ERR)
        check('driver: vt notify acked first, source kept (IO_ERR is not fatal)',
              Spy.acks == 1 and keep is True and d.mode == 'event')
    finally:
        d._vt = real; stop(d)


def test_child_wakes_sync():
    if not needs_vt('driver: child exit wakes a sync'):
        return
    reg, d = driver()
    d.start(); spin(0.1); reg.polls = 0
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    try:
        spin(0.3)
        check('driver: child exit wakes a sync', reg.polls >= 1, str(reg.polls))
    finally:
        os.waitpid(pid, 0); stop(d)


# -- Task 4: wiring -----------------------------------------------------------

def test_main_uses_driver():
    import inspect
    src = inspect.getsource(L.main)
    check('main: no unconditional 250 ms tick',
          'timeout_add(VT_POLL_MS, registry.poll)' not in src)
    check('main: runs on EventDriver', 'EventDriver(registry)' in src)


def test_exec_fds_cloexec():
    if not needs_vt('wiring: event fds are CLOEXEC'):
        return
    import fcntl
    reg, d = driver()
    d.start()
    try:
        fds = [d._ino.fd, d._vt.fd, d._child.fd, d._child._w]
        check('wiring: every event fd is CLOEXEC',
              all(fcntl.fcntl(fd, fcntl.F_GETFD) & fcntl.FD_CLOEXEC for fd in fds))
    finally:
        stop(d)


def test_failed_exec_keeps_watches():
    if not needs_vt('wiring: failed exec keeps watches'):
        return
    clear_sessions()
    reg, d = driver()
    d.start(); spin(0.1)
    real = os.execv
    def boom(*a):
        raise OSError(2, 'no such interpreter')
    os.execv = boom
    try:
        L._exec_self()
        reg.polls = 0
        write_session(12, os.getpid())
        spin(0.3)
        check('wiring: a failed bare exec leaves the daemon event-driven',
              d.mode == 'event' and reg.polls >= 1, 'mode=%s polls=%d' % (d.mode, reg.polls))
    finally:
        os.execv = real
        stop(d); clear_sessions()


# -- final review fixes --------------------------------------------------------

def test_stale_uaccess_retry_cleared():
    reg = L.SessionRegistry.__new__(L.SessionRegistry)
    reg._seat_active_uid = {'seat0': UID}
    reg._seat_uaccess_fp = {'seat0': {}}
    reg._seat_uaccess_nodes = {'seat0': []}
    reg._seat_udev_mtime = {'seat0': os.stat(L.UDEV_DATA_DIR).st_mtime_ns}
    reg._seat_uaccess_stale = {}
    reg._seat_enum_at = {}; reg._seat_enum_due = {}
    reg._seat_uaccess_retry = {'seat0': (UID, time.monotonic() - 1)}
    reg._supervisor_deadline = None
    reg._reconcile_uaccess('seat0', UID)
    check('review: a retry with no work left is dropped', reg.next_deadline() is None,
          repr(reg._seat_uaccess_retry))


def test_udev_dir_late():
    if not needs_vt('review: late udev dir'):
        return
    late = os.path.join(TMP, 'udev-late')
    reg = FakeReg()
    d = L.EventDriver(reg, vt_path=SYSVT, dirs=(os.path.join(RUNDIR, 'sessions'), late),
                      linger=LINGER)
    try:
        mode = d.start()
        check('review: missing udev dir at start stays event-driven', mode == 'event', str(mode))
        os.mkdir(late)
        d._on_reconcile()
        spin(0.1); reg.polls = 0
        open(os.path.join(late, 'c1:1'), 'w').close()
        spin(0.3)
        check('review: late udev dir is picked up by the reconcile', reg.polls >= 1,
              str(reg.polls))
    finally:
        stop(d)


def test_udev_storm_not_legacy():
    if not needs_vt('review: long udev storm stays event'):
        return
    reg, d = driver()
    reg.fingerprint = lambda: 0      # a storm: syncs that change nothing
    i = [0]
    def churn():
        i[0] += 1
        open(os.path.join(UDEV, 'st%d' % (i[0] % 50)), 'w').close()
    reg.on_poll = churn
    d.start()
    try:
        spin(L.AGG_SECS + 1.5)
        check('review: a long storm of no-change syncs is not "not converging"',
              d.mode == 'event', '%s syncs=%d' % (d.mode, reg.polls))
    finally:
        reg.on_poll = None; stop(d)
        for n in os.listdir(UDEV):
            os.unlink(os.path.join(UDEV, n))


def test_failed_bare_hup_survives():
    class NoSessions:
        sessions = {}
        def primary(self):
            return None
    real = os.execv
    def boom(*a):
        raise OSError(2, 'no such interpreter')
    os.execv = boom
    try:
        ok = L._reexec_via(NoSessions())
        check('review: failed bare re-exec keeps the HUP source', ok is True, repr(ok))
    finally:
        os.execv = real


def test_sigchld_under_loop_run():
    if not needs_vt('review: SIGCHLD under loop.run'):
        return
    reg, d = driver()
    d.start(); spin(0.1); reg.polls = 0
    loop = GLib.MainLoop()
    pid = [None]
    def kick():
        pid[0] = os.fork()
        if pid[0] == 0:
            os._exit(0)
        return False
    GLib.timeout_add(50, kick)
    GLib.timeout_add(400, loop.quit)
    loop.run()
    os.waitpid(pid[0], 0)
    check('review: SIGCHLD wakes a sync inside loop.run()', reg.polls >= 1, str(reg.polls))
    stop(d)


def test_fd_count_flat_over_churn():
    if not needs_vt('pin: fd count flat over 100 sessions'):
        return
    clear_sessions()
    reg = L.SessionRegistry(private_bus())
    _, d = driver(reg)
    # ~16 real session changes/s is past what the convergence guard allows by
    # design; this test is about descriptors, not that guard
    agg, L.AGG_LIMIT = L.AGG_LIMIT, 10 ** 6
    d.start(); spin(0.2)
    base = len(os.listdir('/proc/self/fd'))
    try:
        for i in range(100):
            leader = subprocess.Popen(['sleep', '30'])
            write_session(100 + i, leader.pid, ACTIVE=0, STATE='online')
            spin(0.03)
            leader.kill(); leader.wait()
            reg.find(str(100 + i))
            spin(0.03)
        now = len(os.listdir('/proc/self/fd'))
        check('pin: fd count flat over 100 session create/reap cycles',
              now == base and d.mode == 'event'
              and all(o.record.synthesised for o in reg.sessions.values()),
              'base=%d now=%d left=%s mode=%s' % (base, now, sorted(reg.sessions), d.mode))
    finally:
        L.AGG_LIMIT = agg
        stop(d)
        for o in list(reg.sessions.values()):
            o.shutdown()
        clear_sessions()


def test_inotify_overflow_syncs():
    if not needs_vt('pin: inotify overflow syncs'):
        return
    reg, d = driver()
    d.start(); spin(0.1); reg.polls = 0
    try:
        for i in range(17000):          # past the default 16384 queue
            open(os.path.join(UDEV, 'o%d' % i), 'w').close()
        spin(0.5)
        check('pin: an overflowed inotify queue still syncs, stays event',
              reg.polls >= 1 and d.mode == 'event', '%d %s' % (reg.polls, d.mode))
    finally:
        stop(d)
        for n in os.listdir(UDEV):
            os.unlink(os.path.join(UDEV, n))


def test_reconcile_survives_poll_error():
    if not needs_vt('review: reconcile survives a poll error'):
        return
    reg, d = driver()
    d.start(); spin(0.1)
    def boom():
        raise RuntimeError('derive failed')
    reg.on_poll = boom
    try:
        try:
            keep = d._on_reconcile()
        except RuntimeError:
            keep = None
        check('review: a poll error does not drop the safety net', keep is True, repr(keep))
    finally:
        reg.on_poll = None; stop(d)


def test_udev_dir_late_event():
    if not needs_vt('review2: late udev dir via parent'):
        return
    late = os.path.join(TMP, 'udev-late2')
    reg = FakeReg()
    d = L.EventDriver(reg, vt_path=SYSVT, dirs=(os.path.join(RUNDIR, 'sessions'), late),
                      linger=LINGER)
    try:
        d.start(); spin(0.1)
        os.mkdir(late)
        spin(0.1); reg.polls = 0
        open(os.path.join(late, 'c1:2'), 'w').close()
        spin(0.3)
        check('review2: late udev dir is watched without waiting for the reconcile',
              reg.polls >= 1 and d.mode == 'event', '%s polls=%d' % (d.mode, reg.polls))
    finally:
        stop(d)


def test_reconcile_error_clears_deadline():
    class Boom:
        def reconcile(self, uids):
            raise RuntimeError('cgroup')
    reg = L.SessionRegistry.__new__(L.SessionRegistry)
    reg._seat_uaccess_retry = {}; reg._seat_enum_due = {}
    reg._supervisor_deadline = time.monotonic() - 5
    reg.supervisors = Boom()
    reg.session_uids = lambda: set()
    reg._sync_users = reg._write_derived = lambda: None
    reg.sessions = {}; reg._sigs = {}
    real_scan = L.scan_session_files
    L.scan_session_files = lambda: {}
    try:
        reg.sync()
    except Exception as e:
        check('review2: sync with a failing reconcile', False, repr(e))
        return
    finally:
        L.scan_session_files = real_scan
    check('review2: a failed reconcile leaves no past deadline (no 4 Hz forever)',
          reg.next_deadline() is None, repr(reg.next_deadline()))


def test_supervisor_recheck_deadlines():
    sv = L.UserSupervisors()
    st = sv._st(UID)
    real = (L.user_supervisor_disabled, L.user_cgroup_populated, L.user_cgroup_pids,
            L.kill_user_cgroup)
    L.user_supervisor_disabled = lambda: False
    L.user_cgroup_populated = lambda uid: True
    L.user_cgroup_pids = lambda uid: set()
    L.kill_user_cgroup = lambda uid: None
    try:
        d = sv.reconcile([UID], now=100.0)
        check('review2: killed leftover tree is re-checked at the old tick',
              d == 100.0 + L.USER_RECHECK_S, repr(d))
    finally:
        (L.user_supervisor_disabled, L.user_cgroup_populated, L.user_cgroup_pids,
         L.kill_user_cgroup) = real
    sleeper = subprocess.Popen(['sleep', '30'])
    try:
        sv = L.UserSupervisors()
        st = sv._st(UID)
        st['pid'], st['start'] = sleeper.pid, L.proc_starttime_ticks(sleeper.pid)
        st['stopping'], st['killed'], st['term_at'] = True, True, 50.0
        check('review2: a killed stop still pending is re-checked at the old tick',
              sv._next_deadline(100.0) == 100.0 + L.USER_RECHECK_S,
              repr(sv._next_deadline(100.0)))
    finally:
        sleeper.kill(); sleeper.wait()


def test_resolve_resync_arms_deadline():
    if not needs_vt('minor: lookup resync arms the deadline'):
        return
    clear_sessions()
    leader = subprocess.Popen(['sleep', '30'])
    write_session(12, leader.pid)
    reg = L.SessionRegistry(private_bus())
    d = L.EventDriver(reg, vt_path=SYSVT, dirs=(os.path.join(RUNDIR, 'sessions'), UDEV),
                      linger=LINGER)
    try:
        d.start(); spin(0.2)
        if d._deadline is not None:
            GLib.source_remove(d._deadline); d._deadline = None
        # a retry the lookup's sync leaves owed must get a timer, as an event sync's does
        reg.next_deadline = lambda: time.monotonic() + 5
        leader.kill(); leader.wait()
        syncs = d.counters['syncs']
        reg.find('12')
        check('minor: a lookup-triggered sync re-arms the deadline', d._deadline is not None)
        check('minor: a lookup sync is not a reconcile (no VT read, no convergence count)',
              d.counters['syncs'] == syncs, str(d.counters['syncs'] - syncs))
    finally:
        stop(d)
        for o in list(reg.sessions.values()):
            o.shutdown()
        clear_sessions()


def test_linger_parent_unrelated_quiet():
    if not needs_vt('minor: unrelated entry beside linger'):
        return
    reg, d = driver()
    other = os.path.join(os.path.dirname(LINGER), 'coredump')
    try:
        d.start(); spin(0.2); reg.polls = 0
        os.mkdir(other)
        open(other + '.state', 'w').close()
        spin(0.3)
        check('minor: an unrelated entry beside the linger dir wakes no sync',
              reg.polls == 0, str(reg.polls))
    finally:
        stop(d)
        os.rmdir(other); os.unlink(other + '.state')


def test_moved_dir_watch_dropped():
    if not needs_vt('minor: moved linger dir'):
        return
    os.makedirs(LINGER, exist_ok=True)
    moved = LINGER + '.old'
    reg, d = driver()
    try:
        d.start(); spin(0.2)
        os.rename(LINGER, moved)
        spin(0.3); reg.polls = 0
        open(os.path.join(moved, ME), 'w').close()
        spin(0.3)
        check('minor: a moved-away dir is no longer watched', reg.polls == 0, str(reg.polls))
    finally:
        stop(d)
        subprocess.run(['rm', '-rf', moved, LINGER])



def test_acquire_grants_acl_before_resume():
    # KWin 6.8 re-adds its GPU on ResumeDevice by open()ing the card node as the
    # user; without the ACL already back it fails and stays GPU-less (the rail
    # shows through). systemd-logind applies seat ACLs before resuming, so do we.
    clear_sessions()
    write_session(14, os.getpid())
    reg = L.SessionRegistry(private_bus())
    reg.sync()
    obj = reg.sessions['14']
    order = []
    reg._reconcile_uaccess = lambda seat, uid, **k: order.append(('acl', seat, uid))
    obj._reldisp = lambda *a: None
    obj._drm_master = lambda *a, **k: None
    obj.ResumeDevice = lambda *a: order.append(('resume',))
    obj._set_active = lambda *a: None
    rfd = os.open('/dev/null', os.O_RDWR)
    obj.devices = {(226, 1): rfd}
    obj.vt_fd = rfd                 # mediated; _reldisp is stubbed
    real_vt = L.read_active_vt
    try:
        L.read_active_vt = lambda: obj.vtnr
        obj._on_vt_acquire()
        check('vt: seat ACL granted to the session user before ResumeDevice',
              order[:2] == [('acl', 'seat0', UID), ('resume',)], repr(order))
        # another session's VT came to the front: its SIGUSR2 runs this handler too
        del order[:]
        L.read_active_vt = lambda: obj.vtnr + 5
        obj._on_vt_acquire()
        check('vt: a background session never grants itself the seat ACL',
              not any(e[0] == 'acl' for e in order), repr(order))
        del order[:]
        L.read_active_vt = lambda: obj.vtnr
        obj.vt_fd = None            # what shutdown leaves behind
        obj._on_vt_acquire()
        check('vt: an ended session neither grants nor resumes on a later switch',
              order == [], repr(order))
    finally:
        L.read_active_vt = real_vt
        obj.vt_fd = None
        obj.devices = {}
        os.close(rfd)
        for o in list(reg.sessions.values()):
            o.shutdown()
        clear_sessions()



def test_acquire_grant_skips_retry_gate():
    reg = L.SessionRegistry(private_bus())
    calls = []
    real = L.apply_uaccess_acl, L.uaccess_seat_nodes
    L.uaccess_seat_nodes = lambda seat: ['/dev/null']
    L.apply_uaccess_acl = lambda nodes, uid, revoke=(): calls.append(uid) or []
    try:
        reg._seat_uaccess_retry['seat0'] = (UID, time.monotonic() + 60)
        reg._reconcile_uaccess('seat0', UID)
        gated = list(calls)
        reg._reconcile_uaccess('seat0', UID, force=True)
        check('uaccess: a sync waits out the retry gate', gated == [], repr(gated))
        check('uaccess: a VT acquire grants through the retry gate', calls == [UID], repr(calls))
    finally:
        L.apply_uaccess_acl, L.uaccess_seat_nodes = real


def test_seat_active_ignores_backgrounded_tty():
    clear_sessions()
    write_session(15, os.getpid(), VTNR=1, TYPE='wayland')
    write_session(16, os.getpid(), VTNR=2, TYPE='tty')
    reg = L.SessionRegistry(private_bus())
    reg.sync()
    real_vt = L.read_active_vt
    try:
        g, t = reg.sessions['15'], reg.sessions['16']
        g.active, t.active = False, True   # left the mediated session; the tty flag is stale
        L.read_active_vt = lambda: 3       # a VT with no session in front
        check('seat: an unmediated session off its VT is not the active one',
              reg.active_session_for_seat('seat0')[0] == '', repr(reg.active_session_for_seat('seat0')))
        L.read_active_vt = lambda: 2
        check('seat: an unmediated session on the front VT is active',
              reg.active_session_for_seat('seat0')[0] == '16')
    finally:
        L.read_active_vt = real_vt
        for o in list(reg.sessions.values()):
            o.shutdown()
        clear_sessions()



def test_vt_signal_sources_released():
    clear_sessions()
    write_session(17, os.getpid())
    reg = L.SessionRegistry(private_bus())
    reg.sync()
    obj = reg.sessions['17']
    ctx = GLib.MainContext.default()
    live = lambda ids: [i for i in ids if ctx.find_source_by_id(i) is not None]
    real_ioctl = L.fcntl.ioctl
    try:
        obj._arm_vt_signals(); first = list(obj._vt_sig_srcs)
        obj._arm_vt_signals(); second = list(obj._vt_sig_srcs)
        check('vt signals: re-arming replaces the pair, never stacks a second',
              live(first) == [] and len(live(second)) == 2, '%r %r' % (first, second))
        obj.vt_fd = os.open('/dev/null', os.O_RDWR)   # VT_SETMODE fails: ENOTTY
        obj._teardown_vt_mediation()
        check('vt signals: kept while the VT may still be in VT_PROCESS',
              len(live(second)) == 2)
        L.fcntl.ioctl = lambda *a: None
        obj._arm_vt_signals(); third = list(obj._vt_sig_srcs)
        obj.vt_fd = os.open('/dev/null', os.O_RDWR)
        obj._teardown_vt_mediation()
        check('vt signals: removed once VT_AUTO is back',
              live(third) == [] and obj._vt_sig_srcs == [], repr(live(third)))
        # setup: handlers must exist before VT_PROCESS, and go if it fails
        seen = []
        def ioctl(fd, req, arg):
            seen.append(len(live(obj._vt_sig_srcs)))
            raise OSError(25, 'ENOTTY')
        L.fcntl.ioctl = ioctl
        real_open = os.open
        os.open = lambda *a, **k: real_open('/dev/null', os.O_RDWR)
        try:
            obj._setup_vt_mediation()
        finally:
            os.open = real_open
        check('vt signals: armed before VT_SETMODE(VT_PROCESS)', seen == [2], repr(seen))
        check('vt signals: a failed VT_SETMODE leaves none behind',
              obj._vt_sig_srcs == [] and obj.vt_fd is None)
    finally:
        L.fcntl.ioctl = real_ioctl
        obj._disarm_vt_signals()
        for o in list(reg.sessions.values()):
            o.shutdown()
        clear_sessions()



def test_background_acquire_touches_nothing():
    # Charles VT-01: a session whose VT is not in front must not ack, take
    # master, resume or go active when another session's acquire fires.
    clear_sessions()
    write_session(18, os.getpid(), VTNR=1)
    reg = L.SessionRegistry(private_bus())
    reg.sync()
    obj = reg.sessions['18']
    calls = []
    obj._reldisp = lambda *a: calls.append('ack')
    obj._drm_master = lambda *a, **k: calls.append('master')
    obj.ResumeDevice = lambda *a: calls.append('resume')
    obj._set_active = lambda a: calls.append('active=%s' % a)
    obj.before_resume = lambda fg: calls.append('acl')
    rfd = os.open('/dev/null', os.O_RDWR)
    obj.devices, obj.vt_fd = {(226, 1): rfd}, rfd
    real = L.read_active_vt
    try:
        L.read_active_vt = lambda: 2
        obj._on_vt_acquire()
        check('VT-01: a background session does nothing on another VT\'s acquire', calls == [], repr(calls))
        L.read_active_vt = lambda: 1
        obj._on_vt_acquire()
        check('VT-01: the foreground session acks, grants, takes master, resumes, goes active',
              calls == ['ack', 'acl', 'master', 'resume', 'active=True'], repr(calls))
        del calls[:]
        L.read_active_vt = lambda: 0
        obj._on_vt_acquire()
        check('VT-01: an unreadable foreground still resumes (never leave the owner black)',
              'resume' in calls and 'active=True' in calls, repr(calls))
    finally:
        L.read_active_vt = real
        obj.devices, obj.vt_fd = {}, None
        os.close(rfd)
        for o in list(reg.sessions.values()):
            o.shutdown()
        clear_sessions()


def test_unmediated_resume_grants_first():
    # Charles VT-03: the poll path resumes too, and needs the ACL first
    clear_sessions()
    write_session(19, os.getpid(), VTNR=4)
    reg = L.SessionRegistry(private_bus())
    reg.sync()
    obj = reg.sessions['19']
    order = []
    obj.before_resume = lambda fg: order.append('acl')
    obj._drm_master = lambda *a, **k: None
    obj.ResumeDevice = lambda *a: order.append('resume')
    rfd = os.open('/dev/null', os.O_RDWR)
    obj.devices = {(226, 1): rfd}
    try:
        obj.active = False
        obj.on_vt_changed(4)
        check('VT-03: unmediated resume grants the ACL before ResumeDevice',
              order[:2] == ['acl', 'resume'], repr(order))
    finally:
        obj.devices = {}
        os.close(rfd)
        for o in list(reg.sessions.values()):
            o.shutdown()
        clear_sessions()


def test_seat_active_needs_the_front_vt():
    clear_sessions()
    write_session(20, os.getpid(), VTNR=1)
    write_session(21, os.getpid(), VTNR=2, TYPE='tty')
    reg = L.SessionRegistry(private_bus())
    reg.sync()
    real = L.read_active_vt
    try:
        g, t = reg.sessions['20'], reg.sessions['21']
        g.vt_fd = -1                       # mediated
        g.active = t.active = True         # g's flag is stale: VT2 is in front
        L.read_active_vt = lambda: 2
        check('VT-04: a mediated session off the front VT is not the active one',
              reg.active_session_for_seat('seat0')[0] == '21', repr(reg.active_session_for_seat('seat0')))
        L.read_active_vt = lambda: 0       # foreground unreadable
        check('VT-04: unknown foreground keeps a mediated flag, drops a tty one',
              reg.active_session_for_seat('seat0')[0] == '20', repr(reg.active_session_for_seat('seat0')))
        g.active = False
        check('VT-04: unknown foreground never selects a tty session on its stale flag',
              reg.active_session_for_seat('seat0')[0] == '', repr(reg.active_session_for_seat('seat0')))
    finally:
        L.read_active_vt = real
        reg.sessions['20'].vt_fd = None
        for o in list(reg.sessions.values()):
            o.shutdown()
        clear_sessions()



def test_grant_uses_the_callers_foreground():
    reg = L.SessionRegistry(private_bus())
    got = []
    reg._reconcile_uaccess = lambda seat, uid, **k: got.append(uid)
    o = type('S', (), {})()
    o.record = type('R', (), {'seat': 'seat0', 'uid': UID})()
    o.vtnr = 1
    real = L.read_active_vt
    try:
        L.read_active_vt = lambda: 0          # sysfs disagrees: must not matter
        reg._grant_on_acquire(o, 1)
        reg._grant_on_acquire(o, 2)
        reg._grant_on_acquire(o, 0)
        check('grant follows the foreground the resume decided on, unknown grants nothing',
              got == [UID], repr(got))
    finally:
        L.read_active_vt = real


TESTS = [
    test_grant_uses_the_callers_foreground,
    test_background_acquire_touches_nothing,
    test_unmediated_resume_grants_first,
    test_seat_active_needs_the_front_vt,
    test_vt_signal_sources_released,
    test_acquire_grant_skips_retry_gate,
    test_seat_active_ignores_backgrounded_tty,
    test_acquire_grants_acl_before_resume,
    test_resolve_resync_arms_deadline,
    test_linger_parent_unrelated_quiet,
    test_moved_dir_watch_dropped,
    test_reconcile_grace_deadline,
    test_reconcile_backoff_deadline,
    test_reconcile_idle_none,
    test_write_back_unchanged_skips,
    test_resolve_dead_leader,
    test_inotify_create_rename,
    test_inotify_bounded,
    test_inotify_dir_removed,
    test_vt_ack_reads_regular_file,
    test_vt_is_sysfs,
    test_childpipe_wakes,
    test_childpipe_no_steal,
    test_session_file_wakes_sync,
    test_burst_coalesces,
    test_self_write_converges,
    test_feedback_loop_trips_aggregate,
    test_spin_guard,
    test_enter_legacy_idempotent,
    test_deadline_never_zero,
    test_essential_dir_replaced,
    test_no_sysfs_vt_starts_legacy,
    test_storm_does_not_starve,
    test_vt_ack_under_mediation,
    test_child_wakes_sync,
    test_main_uses_driver,
    test_exec_fds_cloexec,
    test_failed_exec_keeps_watches,
    test_stale_uaccess_retry_cleared,
    test_udev_dir_late,
    test_udev_storm_not_legacy,
    test_failed_bare_hup_survives,
    test_sigchld_under_loop_run,
    test_fd_count_flat_over_churn,
    test_inotify_overflow_syncs,
    test_reconcile_survives_poll_error,
    test_udev_dir_late_event,
    test_reconcile_error_clears_deadline,
    test_supervisor_recheck_deadlines,
]


def main():
    print(f"schema-logind event tests (tmp {TMP})\n")
    try:
        for t in TESTS:
            try:
                t()
            except Exception as e:
                check(t.__name__, False, 'raised %r' % e)
    finally:
        if _busd:
            _busd.terminate()
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
