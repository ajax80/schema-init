#!/usr/bin/env python3
"""VT transition coordinator: device primitives, seat authorization,
obligations, the coordinator state machine and re-exec.

Own private bus and temp rundir; never touches the live logind, real VTs or
real device nodes (ioctls and setfacl are faked).

  ./tests/test_logind_vtc.py        exit 0 all pass, 1 any fail
"""
import errno
import json
import os
import pwd
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

TMP = tempfile.mkdtemp(prefix='schema-logind-vtc-')
RUNDIR = os.path.join(TMP, 'run-systemd')
UDEV = os.path.join(TMP, 'udev-data')
DEVDIR = os.path.join(TMP, 'dev')
VTFILE = os.path.join(TMP, 'activevt')
for _d in (RUNDIR + '/sessions', RUNDIR + '/seats', RUNDIR + '/users', UDEV, DEVDIR,
           os.path.join(TMP, 'cgroup')):
    os.makedirs(_d, exist_ok=True)
with open(VTFILE, 'w') as f:
    f.write('tty2\n')

os.environ.update({
    'SCHEMA_LOGIND_RUN_DIR': RUNDIR,
    'SCHEMA_CGROUP_ROOT': os.path.join(TMP, 'cgroup'),
    'SCHEMA_LINGER_DIR': os.path.join(TMP, 'linger'),
    'SCHEMA_LOGIND_UDEV_DATA': UDEV,
    'SCHEMA_LOGIND_DEV_DIR': DEVDIR,
    'SCHEMA_LOGIND_ACTIVE_VT': VTFILE,
})
os.environ.pop('SCHEMA_LOGIND_FAULTS', None)

import importlib.util
spec = importlib.util.spec_from_file_location(
    'schema_logind', os.path.join(REPO, 'scripts', 'schema-logind.py'))
L = importlib.util.module_from_spec(spec)
spec.loader.exec_module(L)

import dbus
import dbus.bus
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib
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


def write_session(sid, **extra):
    body = {'UID': UID, 'USER': ME, 'ACTIVE': 0, 'STATE': 'online', 'SEAT': 'seat0',
            'VTNR': 2, 'TYPE': 'wayland', 'CLASS': 'user', 'LEADER': os.getpid()}
    start = L.proc_starttime_ticks(os.getpid())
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


class Patch:
    """Assign attributes for the duration of a with-block."""
    def __init__(self, obj, **kw):
        self.obj, self.kw, self.old = obj, kw, {}

    def __enter__(self):
        for k, v in self.kw.items():
            self.old[k] = getattr(self.obj, k)
            setattr(self.obj, k, v)
        return self

    def __exit__(self, *a):
        for k, v in self.old.items():
            setattr(self.obj, k, v)


def raising(err):
    def f(*a, **k):
        raise OSError(err, os.strerror(err))
    return f


def fd_closed(fd):
    try:
        os.fstat(fd)
        return False
    except OSError as e:
        return e.errno == errno.EBADF


def faults(d):
    path = os.path.join(TMP, 'faults.json')
    if d is None:
        os.environ.pop('SCHEMA_LOGIND_FAULTS', None)
        return
    with open(path, 'w') as f:
        json.dump(d, f)
    os.environ['SCHEMA_LOGIND_FAULTS'] = path


def one_session(sid='40', **extra):
    clear_sessions()
    write_session(sid, **extra)
    reg = L.SessionRegistry(private_bus())
    reg.sync()
    return reg, reg.sessions[sid]


def teardown(reg):
    for o in list(reg.sessions.values()):
        o.shutdown()
    clear_sessions()


# -- Task 1: device primitives -------------------------------------------------

def test_outcomes_report_errno():
    fd = os.open('/dev/null', os.O_RDWR)
    try:
        with Patch(L.fcntl, ioctl=raising(errno.EBUSY)):
            r = L.drm_set_master(fd)
        check('primitive: a failed SET_MASTER reports its errno',
              r == L.Outcome(False, errno.EBUSY), repr(r))
        with Patch(L.fcntl, ioctl=lambda *a: 0):
            r = L.drm_set_master(fd)
            d = L.drm_drop_master(fd)
            e = L.evdev_revoke(fd)
        check('primitive: successful ioctls report OK', r == d == e == L.OK, repr((r, d, e)))
    finally:
        os.close(fd)


def test_fault_file_injects():
    fd = os.open('/dev/null', os.O_RDWR)
    calls = []
    try:
        faults({'SET_MASTER': 'EBUSY'})
        with Patch(L.fcntl, ioctl=lambda *a: calls.append(a) or 0):
            r = L.drm_set_master(fd)
        check('fault: SET_MASTER=EBUSY injected without the ioctl',
              r == L.Outcome(False, errno.EBUSY) and calls == [], repr((r, calls)))
        faults(None)
        check('fault: no env, no fault', L.fault('SET_MASTER') == 0)
    finally:
        faults(None)
        os.close(fd)


def test_is_master_classification():
    fd = os.open('/dev/null', os.O_RDWR)
    try:
        got = []
        for ioctl in (raising(errno.EACCES), lambda *a: 0, raising(errno.EINVAL),
                      raising(errno.EIO)):
            with Patch(L.fcntl, ioctl=ioctl):
                got.append(L.drm_is_master(fd))
        check('is_master: EACCES not master, ok/EINVAL master, other uncertain',
              got == [False, True, True, None], repr(got))
    finally:
        os.close(fd)


def _null_open(major, minor):
    return os.open('/dev/null', os.O_RDWR), L.OK


def test_take_device_inactive_verified():
    reg, obj = one_session()
    try:
        with Patch(L, open_device=_null_open), Patch(L.fcntl, ioctl=lambda *a: 0):
            ufd = obj.take_device_inactive((226, 0))
        held = obj.devices.get((226, 0))
        check('inactive TakeDevice: DRM with DROP_MASTER ok returns an fd and keeps ours',
              isinstance(ufd, dbus.types.UnixFd) and isinstance(held, int), repr(held))
        os.close(ufd.take())
        opened = []

        def track_open(major, minor):
            fd, r = _null_open(major, minor)
            opened.append(fd)
            return fd, r
        faults({'DROP_MASTER': 'EIO'})
        raised = None
        with Patch(L, open_device=track_open), Patch(L.fcntl, ioctl=raising(errno.EIO)):
            try:
                obj.take_device_inactive((226, 1))
            except dbus.exceptions.DBusException as e:
                raised = e.get_dbus_name()
        check('inactive TakeDevice: unverifiable DRM deactivation refuses the device',
              raised == 'org.freedesktop.login1.DeviceIsTaken' and (226, 1) not in obj.devices
              and all(fd_closed(f) for f in opened), repr((raised, opened)))
    finally:
        faults(None)
        teardown(reg)


def test_take_device_inactive_evdev_revoke_fails():
    reg, obj = one_session()
    opened = []

    def track_open(major, minor):
        fd, r = _null_open(major, minor)
        opened.append(fd)
        return fd, r
    try:
        faults({'EVIOCREVOKE': 'EIO'})
        raised = None
        with Patch(L, open_device=track_open):
            try:
                obj.take_device_inactive((13, 64))
            except dbus.exceptions.DBusException as e:
                raised = e.get_dbus_name()
        check('inactive TakeDevice: evdev revoke failure refuses, no fd leaked',
              raised == 'org.freedesktop.login1.DeviceIsTaken' and opened
              and all(fd_closed(f) for f in opened), repr((raised, opened)))
    finally:
        faults(None)
        teardown(reg)


def test_inactive_evdev_no_fd_leak():
    reg, obj = one_session()
    try:
        before = len(os.listdir('/proc/self/fd'))
        with Patch(L, open_device=_null_open), Patch(L.fcntl, ioctl=lambda *a: 0):
            ufd = obj.take_device_inactive((13, 65))
        os.close(ufd.take())
        after = len(os.listdir('/proc/self/fd'))
        check('inactive TakeDevice: the daemon keeps no copy of a revoked evdev fd',
              after == before and obj.devices.get((13, 65), 'x') is None, '%d -> %d' % (before, after))
    finally:
        teardown(reg)


def test_retake_closes_old_fd():
    reg, obj = one_session()
    closed = []
    real_close = os.close
    try:
        with Patch(L, open_device=_null_open, caller_authorized=lambda *a: True), \
                Patch(obj, _require_controller=lambda *a: None):
            first = obj.TakeDevice(13, 64, sender=':1.1')[0].take()
            kept = obj.devices[(13, 64)]
            with Patch(L.os, close=lambda fd: closed.append(fd) or real_close(fd)):
                second = obj.TakeDevice(13, 64, sender=':1.1')[0].take()
        check('TakeDevice twice: the first held fd is closed and replaced',
              closed == [kept] and obj.devices[(13, 64)] is not None, repr((closed, kept)))
        real_close(first)
        real_close(second)
    finally:
        teardown(reg)



# -- Task 2: seat authorization ------------------------------------------------

FAKEBIN = os.path.join(TMP, 'bin')
SETFACL_LOG = os.path.join(TMP, 'setfacl.log')
os.makedirs(FAKEBIN, exist_ok=True)
with open(os.path.join(FAKEBIN, 'setfacl'), 'w') as f:
    f.write("""#!/bin/sh
echo "$*" >> "$FAKE_SETFACL_LOG"
[ -n "$FAKE_SETFACL_SLEEP" ] && sleep "$FAKE_SETFACL_SLEEP"
rc=0
for a; do case ":$FAKE_SETFACL_FAIL:" in *":$a:"*) rc=1;; esac; done
exit $rc
""")
os.chmod(os.path.join(FAKEBIN, 'setfacl'), 0o755)


class FakeSetfacl:
    """Put the fake setfacl first on PATH; .calls() lists argv lines."""
    def __init__(self, fail=(), sleep=None):
        self.env = {'PATH': FAKEBIN + ':' + os.environ['PATH'],
                    'FAKE_SETFACL_LOG': SETFACL_LOG,
                    'FAKE_SETFACL_FAIL': ':'.join(fail),
                    'FAKE_SETFACL_SLEEP': '' if sleep is None else str(sleep)}

    def __enter__(self):
        self.old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        open(SETFACL_LOG, 'w').close()
        return self

    def __exit__(self, *a):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def calls(self):
        with open(SETFACL_LOG) as f:
            return [ln.split() for ln in f.read().splitlines()]


def mknodes(prefix, n):
    out = []
    for i in range(n):
        p = os.path.join(DEVDIR, '%s%d' % (prefix, i))
        open(p, 'w').close()
        out.append(p)
    return out


def test_setfacl_batched():
    nodes = mknodes('batch', 10)
    with FakeSetfacl() as fs:
        failed = L.setfacl_batch('grant', 1001, nodes, time.monotonic() + 1.0)
        calls = fs.calls()
    check('setfacl: ten nodes, one call', failed == [] and len(calls) == 1
          and calls[0][:2] == ['-m', 'u:1001:rw'] and calls[0][2:] == nodes, repr(calls))


def test_setfacl_fallback_per_node():
    nodes = mknodes('fallback', 10)
    with FakeSetfacl(fail=[nodes[3]]) as fs:
        failed = L.setfacl_batch('revoke', 1001, nodes, time.monotonic() + 1.0)
        calls = fs.calls()
    check('setfacl: a failed batch falls back per node, naming only the bad one',
          failed == [nodes[3]] and len(calls) == 11 and calls[0][:2] == ['-x', 'u:1001'],
          repr((failed, len(calls))))


def test_setfacl_deadline_total():
    nodes = mknodes('deadline', 50)
    with FakeSetfacl(fail=nodes, sleep=0.1):
        t0 = time.monotonic()
        failed = L.setfacl_batch('grant', 1001, nodes, t0 + 1.0)
        took = time.monotonic() - t0
    check('setfacl: 50 failing nodes stay inside one 1 s budget (case 27)',
          took < 1.3 and sorted(failed) == sorted(nodes), 'took %.2fs failed=%d' % (took, len(failed)))


def seat_auth(nodes):
    auth = L.SeatAuth('seat0')
    auth.nodes = lambda: list(nodes)
    return auth


def test_revoke_failure_is_obligation():
    nodes = mknodes('oblig', 3)
    auth = seat_auth(nodes)
    with FakeSetfacl(fail=[nodes[1]]):
        failed = auth.revoke_uid(1001, time.monotonic() + 1.0)
    check('auth: a failed revoke becomes a security obligation (case 6)',
          failed == [nodes[1]] and auth.obligations.acl_revokes() == {(1001, nodes[1])},
          repr(auth.obligations.acl_revokes()))


def test_grant_withholds_conflicting_node():
    nodes = mknodes('withhold', 3)
    auth = seat_auth(nodes)
    auth.obligations.add_acl_revoke(1001, nodes[0])
    with FakeSetfacl() as fs:
        auth.grant_uid(1002, time.monotonic() + 1.0, withhold=auth.withheld_for(1002))
        touched = [a for c in fs.calls() for a in c[2:]]
    check('auth: a node with another uid\'s unresolved revoke is never granted (case 14)',
          nodes[0] not in touched and set(touched) == set(nodes[1:])
          and auth.granted.get(1002) == set(nodes[1:]), repr(touched))


def test_reconcile_never_chooses_uid():
    nodes = mknodes('nochoose', 2)
    auth = seat_auth(nodes)
    with FakeSetfacl() as fs:
        auth.reconcile(None)
        calls = fs.calls()
    check('auth: reconcile with nobody active grants nothing',
          not any(c[0] == '-m' for c in calls), repr(calls))


def test_vanished_node_resolves_obligation():
    nodes = mknodes('vanish', 2)
    auth = L.SeatAuth('seat0')
    live = list(nodes)
    auth.nodes = lambda: [n for n in live if os.path.exists(n)]
    auth.obligations.add_acl_revoke(1001, nodes[0])
    os.unlink(nodes[0])
    with FakeSetfacl():
        auth.reconcile(1002)
    gone = auth.obligations.acl_revokes() == set()
    open(nodes[0], 'w').close()
    with FakeSetfacl() as fs:
        auth.reconcile(1002, force=True)
        grants = [c for c in fs.calls() if c[0] == '-m']
    check('auth: an obligation on a vanished node resolves (Review Focus 3)', gone,
          repr(auth.obligations.acl_revokes()))
    check('auth: the re-created node goes to the current owner only',
          grants and all(c[1] == 'u:1002:rw' for c in grants)
          and any(nodes[0] in c for c in grants), repr(grants))



# -- Task 3: obligations and recovery ----------------------------------------

def test_obligation_survives_gen_and_session_end():
    reg, obj = one_session('41')
    try:
        auth = reg.auth.setdefault('seat0', L.SeatAuth('seat0'))
        n = mknodes('surv', 1)[0]
        auth.obligations.add_acl_revoke(1001, n)
        auth.obligations.add_work(4, 'grant', '41', n)
        auth.obligations.drop_stale_work(7)
        clear_sessions()
        reg.sync()                       # session 41 ends
        sec = auth.obligations.security()
        check('obligation: survives generations and session end (case 30)',
              {'kind': 'acl_revoke', 'uid': 1001, 'node': n} in sec
              and auth.obligations.work() == [], repr((sec, auth.obligations.work())))
    finally:
        teardown(reg)


def test_work_dropped_on_gen():
    ob = L.Obligations()
    ob.add_work(4, 'grant', '41', '/dev/x')
    ob.add_work(5, 'resume', '41', [226, 0])
    ob.drop_stale_work(5)
    check('work: older generations dropped, current kept',
          [w['gen'] for w in ob.work()] == [5], repr(ob.work()))
    ob.drop_work_for('41')
    check('work: dropped for an ended session', ob.work() == [])


def test_evdev_obligation_owns_and_closes_fd():
    ob = L.Obligations()
    fd = os.open('/dev/null', os.O_RDWR)
    ob.add_evdev_revoke('41', (13, 64), fd)
    faults({'EVIOCREVOKE': 'EIO'})
    try:
        ob.retry(lambda sid: None, None)
        still = not ob.empty() and not fd_closed(fd)
        faults(None)
        with Patch(L.fcntl, ioctl=lambda *a: 0):
            ob.retry(lambda sid: None, None)
        check('evdev obligation: kept (fd open) while EVIOCREVOKE fails', still)
        check('evdev obligation: a successful retry revokes, closes our fd and resolves',
              ob.empty() and fd_closed(fd), repr(ob.security()))
    finally:
        faults(None)


def test_drop_master_obligation_resolves_when_session_gone():
    ob = L.Obligations()
    ob.add_drop_master('41', (226, 0))
    sess = type('S', (), {})()
    sess.devices = {(226, 0): 99999}
    faults({'DROP_MASTER': 'EIO'})
    try:
        ob.retry(lambda sid: sess, None)
        kept = not ob.empty()
        ob.retry(lambda sid: None, None)
        check('drop_master obligation: kept while the session holds the fd and the ioctl fails',
              kept)
        check('drop_master obligation: resolved once the session (and its fd) is gone', ob.empty())
    finally:
        faults(None)


def test_fdless_evdev_obligation_fails_closed():
    ob = L.Obligations.from_json([{'kind': 'evdev_revoke', 'sid': '41', 'uid': 1001,
                                   'key': [13, 64], 'fd': 99997}])
    held = [True]
    with Patch(L, rdev_held_by_uid=lambda uid, key: held[0]):
        ob.retry(lambda sid: None, None)
        kept = not ob.empty()
        held[0] = False
        ob.retry(lambda sid: None, None)
    check('lost-fd evdev obligation: kept while a process of that uid still holds the device',
          kept)
    check('lost-fd evdev obligation: resolved once no process of that uid holds it', ob.empty())


def test_conflicts_device():
    ob = L.Obligations()
    ob.add_acl_revoke(1001, '/dev/dri/card0')
    ob.add_evdev_revoke('41', (13, 64), os.open('/dev/null', os.O_RDWR))
    ob.add_drop_master('41', (226, 0))
    c = [ob.conflicts_device('42', 1002, (226, 0), '/dev/dri/card0'),
         ob.conflicts_device('42', 1002, (13, 64), '/dev/input/event0'),
         ob.conflicts_device('42', 1001, (226, 1), '/dev/dri/card0'),
         ob.conflicts_device('41', 1001, (13, 64), '/dev/input/event0'),
         ob.conflicts_device('42', 1002, (13, 65), '/dev/input/event1')]
    check('gate: other uid revoke, other session evdev/master conflict; own and unrelated do not',
          c == [True, True, False, False, False], repr(c))


def _sources():
    ctx = GLib.MainContext.default()
    return ctx


def test_recovery_after_fast_window():
    reg, obj = one_session('43')
    clock = [1000.0]
    fd = os.open('/dev/null', os.O_RDWR)
    try:
        auth = reg.auth.setdefault('seat0', L.SeatAuth('seat0'))
        auth.obligations.add_evdev_revoke('43', (13, 64), fd)
        faults({'EVIOCREVOKE': 'EIO'})
        with Patch(L.time, monotonic=lambda: clock[0]):
            reg.schedule_recovery()
            tid = reg._recovery_timer
            armed = tid is not None
            while reg._recovery_timer is not None and clock[0] < 1010:
                clock[0] += L.FAST_RETRY_MS / 1000
                if not reg._fast_retry():
                    reg._recovery_timer = None
            stopped = reg._recovery_timer is None and clock[0] < 1000 + L.FAST_RETRY_WINDOW_S + 1
            if tid:
                GLib.source_remove(tid)
            clock[0] = 1008.0
            faults(None)
            with Patch(L.fcntl, ioctl=lambda *a: 0):
                reg.retry_recovery()           # what EventDriver._on_reconcile calls
        check('recovery: fast retry armed, then stops after the window', armed and stopped,
              'clock=%.1f' % clock[0])
        check('recovery: the safety-net tick recovers at ~8 s (case 26)',
              auth.obligations.empty() and fd_closed(fd))
    finally:
        faults(None)
        teardown(reg)


def test_no_timer_when_clean():
    reg, obj = one_session('44')
    try:
        reg.schedule_recovery()
        check('recovery: nothing owed, no timer', reg._recovery_timer is None)
    finally:
        teardown(reg)


def test_obligations_json_roundtrip():
    ob = L.Obligations()
    good = os.open('/dev/null', os.O_RDWR)
    ob.add_acl_revoke(1001, '/dev/dri/card0')
    ob.add_evdev_revoke('41', (1, 3), good)
    ob.add_evdev_revoke('42', (13, 66), 99998)
    ob.add_drop_master('41', (226, 0))
    blob = json.loads(json.dumps(ob.to_json()))
    back = L.Obligations.from_json(blob)
    sec = back.security()
    kinds = sorted((d['kind'], d.get('sid')) for d in sec)
    ev = [d for d in sec if d['kind'] == 'evdev_revoke']
    check('obligations: JSON round trip keeps every record',
          kinds == [('acl_revoke', None), ('drop_master', '41'),
                    ('evdev_revoke', '41'), ('evdev_revoke', '42')], repr(kinds))
    check('obligations: an fd that is not the claimed device is kept fd-less, never fstat(None)',
          sorted((d['sid'], d['fd'] is None) for d in ev) == [('41', False), ('42', True)], repr(ev))


TESTS = [
    test_outcomes_report_errno,
    test_fault_file_injects,
    test_is_master_classification,
    test_take_device_inactive_verified,
    test_take_device_inactive_evdev_revoke_fails,
    test_inactive_evdev_no_fd_leak,
    test_retake_closes_old_fd,
    test_setfacl_batched,
    test_setfacl_fallback_per_node,
    test_setfacl_deadline_total,
    test_revoke_failure_is_obligation,
    test_grant_withholds_conflicting_node,
    test_reconcile_never_chooses_uid,
    test_vanished_node_resolves_obligation,
    test_obligation_survives_gen_and_session_end,
    test_work_dropped_on_gen,
    test_evdev_obligation_owns_and_closes_fd,
    test_drop_master_obligation_resolves_when_session_gone,
    test_fdless_evdev_obligation_fails_closed,
    test_conflicts_device,
    test_recovery_after_fast_window,
    test_no_timer_when_clean,
    test_obligations_json_roundtrip,
]


def main():
    print(f"schema-logind VT coordinator tests (tmp {TMP})\n")
    only = set(sys.argv[1:])
    try:
        for t in TESTS:
            if only and t.__name__ not in only:
                continue
            try:
                t()
            except Exception as e:
                import traceback
                traceback.print_exc()
                check(t.__name__, False, 'raised %r' % e)
    finally:
        if _busd:
            _busd.terminate()
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
