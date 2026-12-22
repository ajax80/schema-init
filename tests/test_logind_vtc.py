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
import signal
import struct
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


AUTH_MAGIC = 0x40046402


def test_is_master_ignores_auth_magic():
    fd = os.open('/dev/null', os.O_RDWR)
    seen = []

    # kernel 6.19: AUTH_MAGIC succeeds on a fd that is not master; only a
    # DRM_MASTER-gated ioctl tells (seen in the VT matrix guest)
    def ioctl(f, req, arg=0):
        seen.append(req)
        if req == AUTH_MAGIC:
            return 0
        raise OSError(errno.EACCES, 'not master')
    try:
        with Patch(L.fcntl, ioctl=ioctl):
            got = L.drm_is_master(fd)
        check('is_master: decided by a master-only ioctl, not AUTH_MAGIC',
              got is False and AUTH_MAGIC not in seen, repr((got, seen)))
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
                Patch(obj, _require_controller=lambda *a: None, coordinator=None), \
                Patch(L.fcntl, ioctl=lambda *a: 0):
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
    subprocess.run(['setfacl', '-m', 'u:1001:rw'] + nodes, check=True)   # 1001 holds them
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
        auth.reconcile(1002)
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
    # VTC-671-02: the session ending proves nothing while another process still
    # holds the drm file DROP_MASTER failed on, and a /proc scan can't prove the
    # last reference either (a file in flight over SCM_RIGHTS is in no fd
    # table): only the kernel saying the card has no master resolves it
    ob = L.Obligations()
    src = os.open('/dev/null', os.O_RDWR)
    ob.add_drop_master('41', (226, 0), src)
    os.close(src)                                  # the session's own copy is gone
    faults({'DROP_MASTER': 'EIO'})
    try:
        with Patch(L, drm_is_master=lambda fd: True, drm_file_held_elsewhere=lambda fd: True,
                   drm_master_free=lambda key: True):
            ob.retry(lambda sid: None, None)
            held = not ob.empty()
        with Patch(L, drm_is_master=lambda fd: True, drm_file_held_elsewhere=lambda fd: False,
                   drm_master_free=lambda key: False):
            ob.retry(lambda sid: None, None)
            racy = not ob.empty()
        with Patch(L, drm_is_master=lambda fd: True, drm_file_held_elsewhere=lambda fd: False,
                   drm_master_free=lambda key: True):
            ob.retry(lambda sid: None, None)
        check('drop_master obligation: kept after the session is gone while its drm file is held elsewhere (VTC-671-02)',
              held)
        check('drop_master obligation: no fd table holds it, but the card still has a master: kept',
              racy)
        check('drop_master obligation: resolved once a fresh open of the card finds no master',
              ob.empty())
    finally:
        faults(None)


def test_drop_master_obligation_keeps_every_file():
    ob = L.Obligations()
    a, b = os.open('/dev/null', os.O_RDWR), os.open('/dev/null', os.O_RDWR)
    ob.add_drop_master('42', (226, 0), a)
    ob.add_drop_master('42', (226, 0), b)          # a re-take's different file, failed too
    b2 = os.dup(b)
    ob.add_drop_master('42', (226, 0), b2)         # the same file again: one entry
    os.close(b2)
    owed = [d for d in ob.security() if d['kind'] == 'drop_master']
    me = os.getpid()
    known = L._kcmp_file(me, a, me, b) is not None
    # kcmp refused (a container's seccomp, say): sameness unknown, so both stay
    check('drop_master obligation: a second failed file for the same session device is tracked too, the same file once '
          '(both kept when kcmp can\'t tell)', len(owed) == (2 if known else 3), repr((known, owed)))
    n = len(owed)
    c = os.open('/dev/null', os.O_RDWR)

    def nodup(fd):
        raise OSError(errno.EMFILE, 'test')
    with Patch(L.os, dup=nodup):
        ob.add_drop_master('42', (226, 0), c)     # can't keep a dup of a third file
    owed = [d for d in ob.security() if d['kind'] == 'drop_master']
    check('drop_master obligation: a file it could not dup still stands, as lost',
          len(owed) == n + 1 and owed[-1]['fd'] is None, repr(owed))
    os.close(c)
    for f in (a, b):
        os.close(f)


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


# -- Task 4: the coordinator ---------------------------------------------------

def spin(secs):
    ctx = GLib.MainContext.default()
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if not ctx.iteration(False):
            time.sleep(0.002)


DRM, EVDEV = (226, 0), (13, 64)


class Rig:
    """Sessions on a private bus with faked kernel and setfacl; one ordered
    log of (who, what) for every step that matters to the invariants."""

    def __init__(self, sessions, fg):
        clear_sessions()
        for sid, uid, vt in sessions:
            write_session(sid, UID=uid, VTNR=vt)
        self.fg = [fg]
        self.log = []
        self.fail_grant = set()
        self.on_setfacl = None
        self.card = mknodes('rigcard', 1)[0]
        self.nodes = [self.card]
        self.fdsid = {}
        L_patches = dict(
            setfacl_batch=self._setfacl,
            open_device=self._open,
            read_active_vt=lambda: self.fg[0])
        self._p = [Patch(L, **L_patches), Patch(L.fcntl, ioctl=self._ioctl)]
        for p in self._p:
            p.__enter__()
        self.reg = L.SessionRegistry(private_bus())
        self.co = self.reg.coordinators['seat0']
        auth = self.co.auth
        auth.nodes = lambda: list(self.nodes)
        auth.node_for = lambda key: self.card if key[0] == 226 else None
        self.reg.sync()
        for sid, uid, vt in sessions:
            o = self.reg.sessions[sid]
            o.vt_fd = self._fd(sid)
            o.devices = {DRM: self._fd(sid), EVDEV: self._fd(sid)}
            o.live = set()
            o.PauseDevice = lambda M, m, kind, sid=sid: self.log.append((sid, 'pause', (int(M), int(m)), kind))
            o.ResumeDevice = lambda M, m, fd, sid=sid: self.log.append((sid, 'resume', (int(M), int(m))))
            real_set = o._set_active
            o._set_active = lambda a, sid=sid, real=real_set: (self.log.append((sid, 'active', a)), real(a))

    def _fd(self, sid):
        fd = os.open('/dev/null', os.O_RDWR)
        self.fdsid[fd] = sid
        return fd

    def _open(self, major, minor):
        fd = os.open('/dev/null', os.O_RDWR)
        self.fdsid[fd] = 'new'
        self.log.append(('?', 'open', (major, minor)))
        return fd, L.OK

    def _setfacl(self, op, uid, nodes, deadline):
        self.log.append((uid, op, tuple(nodes)))
        if self.on_setfacl:
            self.on_setfacl(op, uid)
        return [n for n in nodes if (op, uid) in self.fail_grant]

    def _ioctl(self, fd, req, arg=0):
        names = {L.DRM_IOCTL_SET_MASTER: 'SET_MASTER', L.DRM_IOCTL_DROP_MASTER: 'DROP_MASTER',
                 L.EVIOCREVOKE: 'EVIOCREVOKE', L.VT_SETMODE: 'SETMODE', L.KDSETMODE: 'KDSETMODE'}
        if req == L.VT_GETSTATE:
            raise OSError(errno.ENOTTY, 'not a tty')
        if req == L.VT_GETMODE:     # still ours: a re-exec keeps the pid
            return struct.pack('bbhhh', L.VT_PROCESS, 0, _signal.SIGUSR1, _signal.SIGUSR2, 0)
        if req == L.VT_RELDISP:
            self.log.append((self.fdsid.get(fd, '?'), 'RELDISP(%d)' % arg))
            return 0
        self.log.append((self.fdsid.get(fd, '?'), names.get(req, hex(req))))
        return 0

    def take_control(self, sid):
        o = self.reg.sessions[sid]
        self.co.on_take_control(o)

    def start(self, sid):
        """Make `sid` the settled active owner of the fg VT with live devices."""
        o = self.reg.sessions[sid]
        self.co.on_fg_changed(self.fg[0])
        o.live = set(o.devices)
        for fd in o.devices.values():
            self.fdsid[fd] = sid
        del self.log[:]

    def chvt(self, vt):
        self.co.on_release()
        self.fg[0] = vt

    def idx(self, entry):
        return self.log.index(entry)

    def close(self):
        for p in reversed(self._p):
            p.__exit__()
        teardown(self.reg)
        faults(None)


def test_signal_pair_armed_once():
    r = Rig([('50', 1001, 2)], fg=2)
    try:
        r.co.arm_signals()
        first = list(r.co._srcs)
        o = r.reg.sessions['50']
        for _ in range(3):
            o.controller = None
            o._setup_vt_mediation()
            o._teardown_vt_mediation()
        check('coordinator: one SIGUSR1/SIGUSR2 pair, armed once, never re-added',
              len(first) == 2 and r.co._srcs == first, repr((first, r.co._srcs)))
    finally:
        r.close()


def test_release_order():
    r = Rig([('51', 1001, 2), ('52', 1002, 3)], fg=2)
    try:
        r.start('51')
        r.co.on_release()                    # fg still reports VT2 during release
        o = r.reg.sessions['51']
        log = list(r.log)
        revoke = r.idx((1001, 'revoke', (r.card,)))
        drop = r.idx(('51', 'DROP_MASTER'))
        evrev = r.idx(('51', 'EVIOCREVOKE'))
        pause = r.idx(('51', 'pause', DRM, 'pause'))
        reldisp_early = any(e[1] == 'RELDISP(1)' for e in log)
        r.co.on_ack(o, DRM)
        r.co.on_ack(o, EVDEV)
        check('release: ACL revoke < DROP_MASTER < EVIOCREVOKE < PauseDevice',
              revoke < drop < evrev < pause, repr(log))
        check('release: no RELDISP before the acks', not reldisp_early)
        check('release: RELDISP(1) once both acks are in, then SWITCH_PENDING',
              ('51', 'RELDISP(1)') in r.log and r.co.state == 'SWITCH_PENDING', r.co.state)
        check('release: the revoked evdev fd is closed and recorded as None',
              o.devices[EVDEV] is None and o.devices[DRM] is not None, repr(o.devices))
    finally:
        r.close()


def test_acquire_order():
    r = Rig([('53', 1001, 2), ('54', 1002, 3)], fg=2)
    try:
        r.start('53')
        r.chvt(3)
        o = r.reg.sessions['53']
        r.co.on_ack(o, DRM); r.co.on_ack(o, EVDEV)
        del r.log[:]
        r.co.on_acquire()
        log = list(r.log)
        order = [r.idx((1002, 'grant', (r.card,))), r.idx(('54', 'RELDISP(2)')),
                 r.idx(('54', 'SET_MASTER')), r.idx(('54', 'resume', DRM)),
                 r.idx(('?', 'open', EVDEV)), r.idx(('54', 'resume', EVDEV)),
                 r.idx(('54', 'active', True))]
        check('acquire: grant < ACKACQ < SET_MASTER < Resume(drm) < reopen < Resume(evdev) < Active (case 1)',
              order == sorted(order), repr(log))
        check('acquire: STABLE with the incoming session active',
              r.co.state == 'STABLE' and r.co.active is r.reg.sessions['54'])
    finally:
        r.close()


def test_background_acquire_noop():
    r = Rig([('55', 1001, 2), ('56', 1002, 3)], fg=2)
    try:
        r.start('55')
        r.chvt(4)                            # a VT nobody owns
        o = r.reg.sessions['55']
        r.co.on_ack(o, DRM); r.co.on_ack(o, EVDEV)
        del r.log[:]
        r.co.on_acquire()
        touched = [e for e in r.log if e[0] in ('55', '56', 1001, 1002) and e[1] != 'revoke']
        check('acquire: a VT nobody owns gives no one ack, master, resume or active (case 4)',
              touched == [] and r.co.active is None and r.co.state == 'STABLE', repr(r.log))
    finally:
        r.close()


def test_ack_timeout():
    r = Rig([('57', 1001, 2), ('58', 1002, 3)], fg=2)
    try:
        r.start('57')
        t0 = time.monotonic()
        r.co.on_release()
        while ('57', 'RELDISP(1)') not in r.log and time.monotonic() - t0 < 2:
            spin(0.01)
        took = (time.monotonic() - t0) * 1000
        check('release: no acks → RELDISP(1) at the 500 ms ack deadline (case 2)',
              ('57', 'RELDISP(1)') in r.log and 450 <= took <= 650, '%.0f ms' % took)
    finally:
        r.close()


def test_late_ack_dropped():
    r = Rig([('59', 1001, 2), ('60', 1002, 3)], fg=2)
    try:
        r.start('59')
        r.chvt(3)
        o = r.reg.sessions['59']
        r.co.on_ack(o, DRM); r.co.on_ack(o, EVDEV)
        r.co.on_acquire()
        before = (r.co.state, r.co.gen, r.co.active)
        r.co.on_ack(o, DRM)
        check('ack: outside RELEASING is dropped (case 3)',
              (r.co.state, r.co.gen, r.co.active) == before)
    finally:
        r.close()


def test_late_ack_next_release():
    r = Rig([('61', 1001, 2), ('62', 1002, 3)], fg=2)
    try:
        r.start('61')
        o = r.reg.sessions['61']
        r.co.on_release()
        spin(0.6)                            # release N times out, no acks
        r.fg[0] = 3
        r.co.on_acquire()                    # 62 active
        r.fg[0] = 2
        r.co.on_fg_changed(2)                # back to 61 (unmediated path)
        o.live = set(o.devices)              # its devices resumed
        del r.log[:]
        r.co.on_release()                    # release N+1
        r.co.on_ack(o, DRM)                  # the ack left over from N
        log = list(r.log)
        check('ack: a leftover ack lands in release N+1, after its revoke and DROP_MASTER (case 23)',
              r.idx((1001, 'revoke', (r.card,))) < r.idx(('61', 'DROP_MASTER'))
              and DRM not in o.pending_acks, repr(log))
    finally:
        r.close()


def test_rapid_switch():
    r = Rig([('63', 1001, 2), ('64', 1002, 3)], fg=2)
    try:
        r.start('63')
        o = r.reg.sessions['63']
        r.co.on_release()
        r.co.on_ack(o, DRM); r.co.on_ack(o, EVDEV)
        r.fg[0] = 3                          # VT3's acquire never arrives
        del r.log[:]
        r.co.on_release()                    # VT3 -> VT4 already
        check('rapid: SIGUSR1 in SWITCH_PENDING → RELDISP(1) at once, VT3 never resumed (case 9)',
              ('64', 'RELDISP(1)') in r.log and not any(e[1] == 'resume' for e in r.log),
              repr(r.log))
    finally:
        r.close()


def test_duplicate_release_once():
    r = Rig([('65', 1001, 2)], fg=2)
    try:
        r.start('65')
        r.co.on_release()
        r.co.on_release()
        pauses = [e for e in r.log if e[1] == 'pause' and e[2] == DRM]
        drops = [e for e in r.log if e[1] == 'DROP_MASTER']
        check('release: a duplicate SIGUSR1 never re-pauses (Review Focus 5)',
              len(pauses) == 1 and len(drops) == 1, repr(r.log))
    finally:
        r.close()


def test_departing_ends_mid_release():
    r = Rig([('66', 1001, 2), ('67', 1002, 3)], fg=2)
    try:
        r.start('66')
        r.co.on_release()
        o = r.reg.sessions['66']
        r.co.obligations.add_acl_revoke(1001, '/dev/kept')
        r.co.on_session_removed(o)
        check('release: the departing session ending still RELDISPs and keeps obligations '
              '(Review Focus 2)',
              ('66', 'RELDISP(1)') in r.log and (1001, '/dev/kept') in r.co.obligations.acl_revokes()
              and r.co.state in ('SWITCH_PENDING', 'STABLE'), repr((r.co.state, r.log)))
    finally:
        r.close()


def test_same_uid_churn_bounded():
    r = Rig([('68', 1001, 2), ('69', 1001, 4)], fg=2)
    try:
        r.start('68')
        r.chvt(4)
        o = r.reg.sessions['68']
        r.co.on_ack(o, DRM); r.co.on_ack(o, EVDEV)
        r.co.on_acquire()
        acl = [e for e in r.log if e[1] in ('grant', 'revoke')]
        del r.log[:]
        for _ in range(100):
            r.reg._write_derived()
        quiet = [e for e in r.log if e[1] in ('grant', 'revoke')]
        check('same uid: one revoke + one grant on a switch (accepted churn) (case 11)',
              acl == [(1001, 'revoke', (r.card,)), (1001, 'grant', (r.card,))], repr(acl))
        check('same uid: no setfacl at all across 100 quiet syncs', quiet == [], repr(quiet))
    finally:
        r.close()


def test_grant_failure_recovers():
    r = Rig([('70', 1001, 2), ('71', 1002, 3)], fg=2)
    try:
        r.start('70')
        r.chvt(3)
        o = r.reg.sessions['70']
        r.co.on_ack(o, DRM); r.co.on_ack(o, EVDEV)
        r.fail_grant.add(('grant', 1002))
        r.co.on_acquire()
        b = r.reg.sessions['71']
        withheld = DRM not in b.live and any(w['kind'] in ('grant', 'resume')
                                             for w in r.co.obligations.work())
        r.fail_grant.clear()
        r.reg.retry_recovery()
        check('grant failure: card withheld, work recorded (case 5)', withheld, repr(r.log))
        check('grant failure: recovery grants then resumes', DRM in b.live
              and r.idx((1002, 'grant', (r.card,))) < r.log.index(('71', 'resume', DRM)),
              repr(r.log))
    finally:
        r.close()


def test_set_master_failure_withholds():
    r = Rig([('72', 1001, 2), ('73', 1002, 3)], fg=2)
    try:
        r.start('72')
        r.chvt(3)
        o = r.reg.sessions['72']
        r.co.on_ack(o, DRM); r.co.on_ack(o, EVDEV)
        faults({'SET_MASTER': 'EBUSY'})
        r.co.on_acquire()
        b = r.reg.sessions['73']
        held = ('73', 'resume', DRM) not in r.log and b.active and \
            any(w['kind'] == 'set_master' for w in r.co.obligations.work())
        faults(None)
        r.reg.retry_recovery()
        check('SET_MASTER failure: no DRM resume, session still active, work recorded (case 19)',
              held, repr(r.log))
        check('SET_MASTER failure: recovery resumes once it succeeds', ('73', 'resume', DRM) in r.log)
    finally:
        r.close()


def test_drop_master_failure_obligation():
    r = Rig([('74', 1001, 2), ('75', 1002, 3)], fg=2)
    try:
        r.start('74')
        faults({'DROP_MASTER': 'EIO'})
        r.chvt(3)
        o = r.reg.sessions['74']
        r.co.on_ack(o, DRM); r.co.on_ack(o, EVDEV)
        r.co.on_acquire()
        blocked = ('75', 'resume', DRM) not in r.log and \
            any(d['kind'] == 'drop_master' for d in r.co.obligations.security())
        faults(None)
        r.reg.retry_recovery()
        check('DROP_MASTER failure: obligation recorded, incoming DRM gated (case 18)', blocked,
              repr(r.log))
        check('DROP_MASTER failure: resolved by retry, then the incoming DRM resumes',
              ('75', 'resume', DRM) in r.log and r.co.obligations.empty(), repr(r.log))
    finally:
        r.close()


def test_evdev_revoke_failure_blocks():
    r = Rig([('76', 1001, 2), ('77', 1002, 3)], fg=2)
    try:
        r.start('76')
        faults({'EVIOCREVOKE': 'EIO'})
        r.chvt(3)
        o = r.reg.sessions['76']
        r.co.on_ack(o, DRM); r.co.on_ack(o, EVDEV)
        r.co.on_acquire()
        check('EVIOCREVOKE failure: recorded as isolation failed, not hidden (case 15)',
              EVDEV in o.isolation_failed
              and any(d['kind'] == 'evdev_revoke' for d in r.co.obligations.security()))
        check('EVIOCREVOKE failure: the other session\'s evdev is not resumed (case 31)',
              ('77', 'resume', EVDEV) not in r.log and ('77', 'resume', DRM) in r.log, repr(r.log))
    finally:
        r.close()


def test_acquire_ignores_retry_gate():
    r = Rig([('80', 1001, 2), ('81', 1002, 3)], fg=2)
    try:
        r.start('80')
        r.chvt(3)
        o = r.reg.sessions['80']
        r.co.on_ack(o, DRM); r.co.on_ack(o, EVDEV)
        r.co.auth.retry = (1002, time.monotonic() + 60)
        r.co.on_acquire()
        check('acquire: grants through a pending retry gate (a compositor is about to open the card)',
              (1002, 'grant', (r.card,)) in r.log, repr(r.log))
    finally:
        r.close()


def test_active_session_is_coordinators():
    r = Rig([('78', 1001, 2), ('79', 1002, 3)], fg=2)
    try:
        r.start('78')
        a = r.reg.active_session_for_seat('seat0')[0]
        r.chvt(3)
        o = r.reg.sessions['78']
        r.co.on_ack(o, DRM); r.co.on_ack(o, EVDEV)
        mid = r.reg.active_session_for_seat('seat0')[0]
        r.co.on_acquire()
        b = r.reg.active_session_for_seat('seat0')[0]
        check('seat: active session is the coordinator\'s, nobody mid-switch',
              (a, mid, b) == ('78', '', '79'), repr((a, mid, b)))
    finally:
        r.close()



# -- Task 5: ownership, unmediated, revalidation, watchdog --------------------

def test_takecontrol_transfer():
    r = Rig([('87', 990, 1), ('88', 1001, 1)], fg=1)
    try:
        r.take_control('87')
        g = r.reg.sessions['87']
        g.live = set(g.devices)
        for fd in g.devices.values():
            r.fdsid[fd] = '87'
        greeter_active = r.co.active is g
        del r.log[:]
        r.take_control('88')
        log = list(r.log)
        check('ownership: before any transfer two uids on VT1 → the first TakeControl owns it',
              greeter_active)
        check('ownership: the user session\'s TakeControl releases the greeter fully '
              '(ACL revoke, DROP_MASTER, EVIOCREVOKE, pause) before it is granted',
              r.idx((990, 'revoke', (r.card,))) < r.idx((1001, 'grant', (r.card,)))
              and ('87', 'DROP_MASTER') in log and ('87', 'EVIOCREVOKE') in log
              and any(e[0] == '87' and e[1] == 'pause' for e in log)
              and r.co.active is r.reg.sessions['88'], repr(log))
    finally:
        r.close()


def test_takecontrol_transfer_same_uid_no_churn():
    r = Rig([('91', 1001, 1), ('92', 1001, 1)], fg=1)
    try:
        r.take_control('91')
        del r.log[:]
        r.take_control('92')
        check('ownership: a same-uid transfer on one VT revokes no ACL',
              not any(e[1] == 'revoke' for e in r.log) and r.co.active is r.reg.sessions['92'],
              repr(r.log))
    finally:
        r.close()


def test_captured_vt_cannot_take_the_seat():
    r = Rig([('105', 1001, 2)], fg=2)
    try:
        r.start('105')
        write_session('106', UID=1002, VTNR='')       # no VT from the login path
        r.reg.sync()
        b = r.reg.sessions['106']
        b.vtnr = 2                                     # what TakeControl captures
        r.take_control('106')
        check('ownership: a VT captured at TakeControl never transfers the seat (review)',
              r.co.active is r.reg.sessions['105'] and r.co.vt_owner.get(2) != '106',
              repr((r.co.active and r.co.active.sid, r.co.vt_owner)))
    finally:
        r.close()


def test_captured_vt_never_owns():
    r = Rig([], fg=2)
    try:
        write_session('115', UID=1002, VTNR='')
        r.reg.sync()
        b = r.reg.sessions['115']
        b.vtnr = 2
        r.take_control('115')
        r.co.on_fg_changed(2)
        check('ownership: a session whose VT was only captured never owns it (review)',
              r.co.active is None and not any(e[1] == 'grant' for e in r.log), repr(r.log))
    finally:
        r.close()


def test_acquire_sweeps_stray_live():
    r = Rig([('107', 1001, 2), ('108', 1002, 3)], fg=2)
    try:
        r.start('107')
        a = r.reg.sessions['107']
        r.co.active = None                     # e.g. lost across a re-exec
        r.fg[0] = 3
        r.co.on_fg_changed(3)
        check('acquire: a session still holding live devices is paused first (review)',
              not a.live and ('107', 'DROP_MASTER') in r.log
              and r.idx((1001, 'revoke', (r.card,))) < r.idx((1002, 'grant', (r.card,))),
              repr(r.log))
    finally:
        r.close()


def test_two_uids_no_transfer_zero_active():
    r = Rig([('89', 990, 1), ('90', 1001, 1)], fg=1)
    try:
        r.co.on_fg_changed(1)
        check('ownership: two uids on a VT with no transfer → zero active, no grants',
              r.co.active is None and not any(e[1] == 'grant' for e in r.log), repr(r.log))
    finally:
        r.close()


def test_unmediated_ordering():
    r = Rig([('82', 1001, 2), ('83', 1002, 5)], fg=2)
    try:
        r.start('82')
        r.reg.sessions['83'].vt_fd = None          # a tty login: not mediated
        r.fg[0] = 5
        r.co.on_fg_changed(5)
        log = list(r.log)
        g = r.idx((1002, 'grant', (r.card,)))
        check('unmediated: the old owner\'s revoke, DROP_MASTER and EVIOCREVOKE precede the grant (case 7)',
              r.idx((1001, 'revoke', (r.card,))) < g and r.idx(('82', 'DROP_MASTER')) < g
              and r.idx(('82', 'EVIOCREVOKE')) < g and r.co.active is r.reg.sessions['83'],
              repr(log))
    finally:
        r.close()


def test_unknown_fg():
    r = Rig([('93', 1001, 2), ('94', 1002, 3)], fg=2)
    try:
        r.start('93')
        faults({'FG': 'EIO'})
        r.co.on_fg_changed(r.co.read_fg())
        r.reg.poll()
        kept = r.co.active is r.reg.sessions['93']
        r.co.on_release()
        o = r.reg.sessions['93']
        r.co.on_ack(o, DRM); r.co.on_ack(o, EVDEV)
        del r.log[:]
        r.co.on_acquire()
        check('unknown fg: the mediated owner keeps the seat across syncs (case 8)', kept)
        check('unknown fg: an acquire grants nobody and activates nobody',
              not any(e[1] in ('grant', 'resume') for e in r.log) and r.co.active is None,
              repr(r.log))
    finally:
        r.close()


def _switch(r, frm_sid, to_vt):
    r.chvt(to_vt)
    o = r.reg.sessions[frm_sid]
    r.co.on_ack(o, DRM); r.co.on_ack(o, EVDEV)
    r.co.on_acquire()


def test_alice_two_vts_bob():
    r = Rig([('84', 1001, 2), ('85', 1002, 3), ('86', 1001, 4)], fg=2)
    try:
        r.start('84')
        _switch(r, '84', 3)
        a = (r.idx((1001, 'revoke', (r.card,))), r.idx((1002, 'grant', (r.card,))))
        del r.log[:]
        _switch(r, '85', 4)
        b = (r.idx((1002, 'revoke', (r.card,))), r.idx((1001, 'grant', (r.card,))))
        check('alice VT2+VT4, bob VT3: alice revoked before bob is granted, and back (case 13)',
              a[0] < a[1] and b[0] < b[1] and r.co.active is r.reg.sessions['86'], repr((a, b)))
    finally:
        r.close()


def test_fg_moves_during_acl():
    r = Rig([('95', 1001, 2), ('96', 1002, 3), ('97', 1001, 4)], fg=2)
    try:
        r.start('95')
        r.chvt(3)
        o = r.reg.sessions['95']
        r.co.on_ack(o, DRM); r.co.on_ack(o, EVDEV)

        def move(op, uid):
            if op == 'grant' and uid == 1002:
                r.fg[0] = 4                 # chvt 4 lands while bob's grant runs
                r.on_setfacl = None
        r.on_setfacl = move
        del r.log[:]
        r.co.on_acquire()
        log = list(r.log)
        check('revalidate: the stale acquire is abandoned — bob never resumed (case 21)',
              not any(e[0] == '96' and e[1] in ('resume', 'SET_MASTER') for e in log)
              and r.co.active is r.reg.sessions['97'], repr(log))
        check('revalidate: bob\'s landed grant is revoked before alice is granted (case 32)',
              r.idx((1002, 'revoke', (r.card,))) < log.index((1001, 'grant', (r.card,)))
              and 1002 not in r.co.auth.granted, repr(log))
    finally:
        r.close()


def test_watchdog_stuck_pending():
    r = Rig([('98', 1001, 2), ('99', 1002, 3)], fg=2)
    try:
        r.start('98')
        o = r.reg.sessions['98']
        r.co.on_release()
        r.co.on_ack(o, DRM); r.co.on_ack(o, EVDEV)
        r.fg[0] = 3                         # switched; SIGUSR2 and the sysfs event both lost
        t0 = time.monotonic()
        while r.co.state != 'STABLE' and time.monotonic() - t0 < 4:
            spin(0.02)
        took = (time.monotonic() - t0) * 1000
        check('watchdog: a stuck SWITCH_PENDING recovers to STABLE (case 22)',
              r.co.state == 'STABLE' and r.co.active is r.reg.sessions['99']
              and took <= L.VT_WATCHDOG_MS + 150, '%.0f ms' % took)
    finally:
        r.close()


def test_watchdog_back_to_departing():
    r = Rig([('100', 1001, 2)], fg=2)
    try:
        r.start('100')
        o = r.reg.sessions['100']
        r.co.on_release()                    # chvt to a VT the kernel refuses
        r.co.on_ack(o, DRM); r.co.on_ack(o, EVDEV)
        t0 = time.monotonic()
        while r.co.state != 'STABLE' and time.monotonic() - t0 < 4:
            spin(0.02)
        check('watchdog: a switch that never happened gives the departing desktop back',
              r.co.active is o and ('100', 'resume', DRM) in r.log, repr(r.co.state))
    finally:
        r.close()


def test_watchdog_degraded():
    r = Rig([('101', 1001, 2), ('102', 1002, 3)], fg=2)
    try:
        r.start('101')
        o = r.reg.sessions['101']
        faults({'FG': 'EIO', 'RELDISP': 'EIO'})
        r.co.on_release()
        o.pending_acks.clear()
        t0 = time.monotonic()
        while r.co.state != 'DEGRADED' and time.monotonic() - t0 < 5:
            spin(0.02)
        degraded = r.co.state == 'DEGRADED' and not r.co.is_stable()
        del r.log[:]
        spin(0.6)
        no_grants = not any(e[1] == 'grant' for e in r.log) and r.co.active is None
        r.fg[0] = 3
        faults(None)
        t0 = time.monotonic()
        while r.co.state != 'STABLE' and time.monotonic() - t0 < 7:
            spin(0.02)
        check('DEGRADED: fg unreadable and RELDISP failing → DEGRADED, never STABLE (case 33)',
              degraded, r.co.state)
        check('DEGRADED: no grants, nobody active', no_grants, repr(r.log))
        check('DEGRADED: recovers once the faults clear',
              r.co.state == 'STABLE' and r.co.active is r.reg.sessions['102'], r.co.state)
    finally:
        r.close()


def test_drm_hotplug_mid_transition():
    r = Rig([('103', 1001, 2), ('104', 1002, 3)], fg=2)
    try:
        r.start('103')
        r.co.on_release()
        new = mknodes('hotcard', 1)[0]
        r.nodes.append(new)
        del r.log[:]
        r.reg._write_derived()               # a udev event wakes a sync mid-release
        mid = [e for e in r.log if e[1] == 'grant']
        o = r.reg.sessions['103']
        r.co.on_ack(o, DRM); r.co.on_ack(o, EVDEV)
        r.fg[0] = 3
        r.co.on_acquire()
        grants = [e for e in r.log if e[1] == 'grant']
        check('hotplug: a card appearing mid-release is granted to nobody then (case 12)',
              mid == [], repr(mid))
        check('hotplug: it goes to the incoming uid only, at acquire',
              any(e[0] == 1002 and new in e[2] for e in grants)
              and not any(e[0] == 1001 and new in e[2] for e in grants), repr(grants))
    finally:
        r.close()


def _as_controller(o):
    return [Patch(L, caller_authorized=lambda *a: True, authz_check=lambda *a: None),
            Patch(o, _require_controller=lambda *a: None)]


def _within(patches, fn):
    for p in patches:
        p.__enter__()
    try:
        return fn()
    finally:
        for p in reversed(patches):
            p.__exit__()


def test_release_device_isolates_old_fd():
    r = Rig([('120', 1001, 2)], fg=2)
    try:
        r.start('120')
        o = r.reg.sessions['120']
        _within(_as_controller(o), lambda: (o.ReleaseDevice(13, 64, sender=':1.1'),
                                            o.ReleaseDevice(226, 0, sender=':1.1')))
        check('ReleaseDevice: the compositor\'s dup of an evdev fd is revoked, DRM master dropped',
              ('120', 'EVIOCREVOKE') in r.log and ('120', 'DROP_MASTER') in r.log, repr(r.log))
    finally:
        r.close()


def test_retake_isolates_old_fd():
    r = Rig([('121', 1001, 2)], fg=2)
    try:
        r.start('121')
        o = r.reg.sessions['121']
        ufd = _within(_as_controller(o), lambda: o.TakeDevice(13, 64, sender=':1.1')[0])
        os.close(ufd.take())
        check('TakeDevice again: the old evdev fd is revoked before it is closed',
              r.log.index(('121', 'EVIOCREVOKE')) < r.log.index(('?', 'open', EVDEV)), repr(r.log))
    finally:
        r.close()


def test_release_revoke_failure_owed():
    r = Rig([('122', 1001, 2)], fg=2)
    try:
        r.start('122')
        o = r.reg.sessions['122']
        fd = o.devices[EVDEV]
        faults({'EVIOCREVOKE': 'EIO'})
        real = r._ioctl

        def ioctl(f, req, arg=0):
            if req == L.EVIOCREVOKE:
                raise OSError(errno.EIO, 'test')
            return real(f, req, arg)
        with Patch(L.fcntl, ioctl=ioctl):
            _within(_as_controller(o), lambda: o.ReleaseDevice(13, 64, sender=':1.1'))
        owed = [d for d in r.co.obligations.security() if d['kind'] == 'evdev_revoke']
        check('ReleaseDevice: a failed evdev revoke becomes an obligation that owns the fd',
              owed and owed[0]['fd'] == fd and os.fstat(fd), repr(owed))
    finally:
        r.close()


def test_retake_refused_when_old_fd_stays_live():
    r = Rig([('123', 1001, 2)], fg=2)
    try:
        r.start('123')
        o = r.reg.sessions['123']
        fd = o.devices[EVDEV]
        real = r._ioctl

        def ioctl(f, req, arg=0):
            if req == L.EVIOCREVOKE:
                raise OSError(errno.EIO, 'test')
            return real(f, req, arg)
        err = None
        with Patch(L.fcntl, ioctl=ioctl):
            try:
                _within(_as_controller(o), lambda: o.TakeDevice(13, 64, sender=':1.1'))
            except dbus.exceptions.DBusException as e:
                err = e.get_dbus_name()
        check('TakeDevice again: refused, old fd kept, when it cannot be revoked',
              err == 'org.freedesktop.login1.DeviceIsTaken' and o.devices[EVDEV] == fd
              and EVDEV in o.live, repr((err, o.devices)))
    finally:
        r.close()


# -- Task 6: re-exec ------------------------------------------------------------

import signal as _signal


def _spawn_logind(extra_env=None, argv=None):
    d = tempfile.mkdtemp(prefix='vtc-daemon-')
    for sub in ('sessions', 'seats', 'users'):
        os.makedirs(os.path.join(d, sub))
    vt = os.path.join(d, 'vt')
    with open(vt, 'w') as f:
        f.write('tty1\n')
    busd = subprocess.Popen(['dbus-daemon', '--session', '--print-address', '--nofork'],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    addr = busd.stdout.readline().strip()
    log = os.path.join(d, 'log')
    env = dict(os.environ, DBUS_SYSTEM_BUS_ADDRESS=addr, SCHEMA_LOGIND_ACTIVE_VT=vt,
               SCHEMA_LOGIND_RUN_DIR=d, SCHEMA_LOGIND_UDEV_DATA=d, SCHEMA_LOGIND_DEV_DIR=d,
               SCHEMA_CGROUP_ROOT=d, SCHEMA_USER_KILLSWITCH=os.path.join(d, 'kill'))
    env.pop('SCHEMA_LOGIND_VTNR', None)
    env.update(extra_env or {})
    with open(os.path.join(d, 'kill'), 'w') as f:
        f.write('1\n')
    p = subprocess.Popen(argv or [sys.executable, os.path.join(REPO, 'scripts', 'schema-logind.py')],
                         env=env, stdout=open(log, 'w'), stderr=subprocess.STDOUT)
    return p, busd, log


# Runs the real daemon's main() with SIGHUP's handler registration held back,
# so a HUP lands in the startup window on any box. Only the first process is
# slowed: a re-exec runs the script itself.
SLOW_HUP_STARTUP = '''
import importlib.util, sys, time
spec = importlib.util.spec_from_file_location('__logind__', sys.argv[1])
m = importlib.util.module_from_spec(spec)
sys.argv = sys.argv[1:]
spec.loader.exec_module(m)
real = m.unix_signal_add
def slow(prio, sig, cb, *a):
    if sig == m.signal.SIGHUP:
        time.sleep(2)
    return real(prio, sig, cb, *a)
m.unix_signal_add = slow
m.main()
'''


def _wait_log(log, text, secs=10):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        with open(log) as f:
            if text in f.read():
                return True
        time.sleep(0.05)
    return False


def test_helper_threads_block_vt_signals():
    p, busd, log = _spawn_logind({'SCHEMA_LOGIND_TEST_STOP_BEFORE_LOOP': '1'})
    try:
        p.wait(timeout=20)
        out = open(log).read()
        line = [ln for ln in out.splitlines() if ln.startswith('VT_SIGNAL_THREADS ')]
        got = json.loads(line[0][len('VT_SIGNAL_THREADS '):]) if line else None
        check('re-exec: every thread but the main one blocks SIGUSR1/SIGUSR2',
              got is not None and got['unblocked'] == [got['main']] and got['threads'] >= 1,
              repr(got) if got else out[-400:])
    finally:
        busd.terminate()


def test_signal_during_exec():
    p, busd, log = _spawn_logind()
    try:
        ok = _wait_log(log, 'Successfully acquired \'org.freedesktop.login1\'')
        pid = p.pid
        p.send_signal(_signal.SIGHUP)
        # storm until the exec has happened and a second beyond it, so some
        # land inside the exec window and the new process's startup
        end, seen = time.monotonic() + 12, None
        while time.monotonic() < end and p.poll() is None:
            p.send_signal(_signal.SIGUSR1)
            time.sleep(0.005)
            if seen is None and 'handing off' in open(log).read():
                seen = time.monotonic()
            if seen is not None and time.monotonic() - seen > 1.0:
                break
        time.sleep(3.0)
        alive = p.poll() is None
        out = open(log).read()
        check('re-exec: VT signals during execv never kill the daemon (case 24)',
              ok and alive and p.pid == pid, 'rc=%r tail=%r' % (p.poll(), out[-300:]))
        new = out.split('handing off')[-1]
        check('re-exec: the release is handled by the new process after re-arm',
              'handing off' in out and 'Successfully acquired \'org.freedesktop.login1\'' in new
              and 'VT release' in new, new[:300])
    finally:
        p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
        busd.terminate()


# Runs the real daemon with stdout failing exactly once, on the SIGHUP
# callback's first diagnostic: the callback must still re-exec and keep its
# source. The re-exec'd process writes to the log normally.
FLAKY_HUP_LOG = '''
import importlib.util, sys
spec = importlib.util.spec_from_file_location('__logind__', sys.argv[1])
m = importlib.util.module_from_spec(spec)
sys.argv = sys.argv[1:]
spec.loader.exec_module(m)
class Flaky:
    def __init__(self, real):
        self.real, self.armed = real, True
    def write(self, s):
        if self.armed and 'SIGHUP' in s:
            self.armed = False
            sys.stderr.write('TEST-FAULT-FIRED\\n')
            sys.stderr.flush()
            raise OSError(5, 'test: one-shot log failure')
        return self.real.write(s)
    def __getattr__(self, k):
        return getattr(self.real, k)
m.main.__globals__['sys'].stdout = Flaky(sys.stdout)
m.main()
'''


def test_hup_callback_survives_a_failed_log_line():
    script = os.path.join(REPO, 'scripts', 'schema-logind.py')
    p, busd, log = _spawn_logind(argv=[sys.executable, '-c', FLAKY_HUP_LOG, script])
    acq, off = "Successfully acquired 'org.freedesktop.login1'", 'handing off'
    try:
        ok = _wait_count(log, acq, 1)
        pid = p.pid
        p.send_signal(_signal.SIGHUP)        # its first log line fails
        first = _wait_count(log, off, 1) and _wait_count(log, acq, 2)
        p.send_signal(_signal.SIGHUP)
        second = _wait_count(log, off, 2) and _wait_count(log, acq, 3)
        # the injection must have fired, or a reworded log line would pass vacuously
        check('re-exec: a failed log line in the SIGHUP callback still re-execs, and the next HUP works',
              ok and first and second and p.poll() is None and p.pid == pid
              and _count(log, 'TEST-FAULT-FIRED') == 1,
              'off=%d acq=%d rc=%r tail=%r' % (_count(log, off), _count(log, acq), p.poll(),
                                               open(log).read()[-200:]))
    finally:
        p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
        busd.terminate()


def _count(log, text):
    with open(log) as f:
        return f.read().count(text)


def _wait_count(log, text, n, secs=15):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if _count(log, text) >= n:
            return True
        time.sleep(0.05)
    return False


def test_hup_during_startup_is_queued():
    # SIGHUP's handler only exists once startup reaches the main loop; a HUP
    # before that (slow box, or a second HUP while a re-exec starts up) must
    # wait for it, not hit SIG_DFL and take logind down under a live desktop
    script = os.path.join(REPO, 'scripts', 'schema-logind.py')
    p, busd, log = _spawn_logind(argv=[sys.executable, '-c', SLOW_HUP_STARTUP, script])
    acq, req = "Successfully acquired 'org.freedesktop.login1'", 'SIGHUP — re-exec requested'
    try:
        ok = _wait_count(log, acq, 1)
        pid = p.pid
        p.send_signal(_signal.SIGHUP)        # inside the held-back window
        first = _wait_count(log, req, 1) and _wait_count(log, acq, 2)
        p.send_signal(_signal.SIGHUP)        # the re-exec'd daemon still takes HUPs
        second = _wait_count(log, req, 2) and _wait_count(log, acq, 3)
        check('startup: a HUP before the handler exists is queued, then re-execs',
              ok and first and p.poll() is None, 'rc=%r tail=%r' % (p.poll(), open(log).read()[-300:]))
        check('startup: the re-exec\'d daemon handles the next HUP, same pid',
              second and p.poll() is None and p.pid == pid,
              'acq=%d req=%d rc=%r' % (_count(log, acq), _count(log, req), p.poll()))
    finally:
        p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
        busd.terminate()


def test_reexec_rollback_survives_any_failure_before_exec():
    # whatever raises between the first inheritable fd and execv, the daemon
    # that carries on must have its mask, env and fd flags back
    blocked = lambda: set(_signal.pthread_sigmask(_signal.SIG_BLOCK, []))
    base = blocked()

    class Broken:
        def write(self, *a):
            raise OSError(errno.EIO, 'test: log stream broken')
        flush = write

    for label, patches in (
            ('a failure after the mask', [Patch(L, vt_signal_unblocked_threads=lambda: 1 / 0)]),
            ('broken stdout/stderr', [Patch(L.sys, stdout=Broken(), stderr=Broken())])):
        r, a, b = _handoff_rig()
        calls, fd = [], os.open('/dev/null', os.O_RDWR)
        try:
            with Patch(L, SCRIPT_PATH=_target({1, 2}, unblocks_hup=True),
                       _handoff_fds=lambda reg: [fd]), Patch(L.os, execv=_exec_recorder(calls)):
                for pt in patches:
                    pt.__enter__()
                try:
                    kept = L._reexec_via(r.reg)
                finally:
                    for pt in reversed(patches):
                        pt.__exit__(None, None, None)
            check('re-exec rollback after %s: mask, env and fd flags restored, HUP source kept' % label,
                  kept is True and blocked() == base and L.HANDOFF_ENV not in os.environ
                  and not os.get_inheritable(fd),
                  repr((kept, blocked() - base, L.HANDOFF_ENV in os.environ, os.get_inheritable(fd), calls)))
        finally:
            os.close(fd)
            r.close()


NULLKEY = (1, 3)        # /dev/null: a real char device an fd can be checked against


def _handoff_rig():
    r = Rig([('110', 1001, 2), ('111', 1002, 3)], fg=2)
    a, b = r.reg.sessions['110'], r.reg.sessions['111']
    for o in (a, b):
        for fd in o.devices.values():
            os.close(fd)
    a.devices = {NULLKEY: os.open('/dev/null', os.O_RDWR), EVDEV: None}
    a.live = {NULLKEY}
    b.devices = {NULLKEY: os.open('/dev/null', os.O_RDWR), EVDEV: None}
    b.live = set()
    r.co.vt_owner = {2: '110'}
    r.co.obligations.add_acl_revoke(1002, r.card)
    subprocess.run(['setfacl', '-m', 'u:1002:rw', r.card], check=True)   # the entry it owes
    return r, a, b


def test_v2_roundtrip_all_sessions():
    r, a, b = _handoff_rig()
    try:
        blob = json.loads(json.dumps(L.handoff_blob(r.reg)))
        r.fail_grant.add(('revoke', 1002))          # still failing after the exec
        reg2 = L.SessionRegistry(private_bus())
        reg2.coordinators['seat0'].auth.nodes = lambda: [r.card]
        reg2.coordinators['seat0'].auth.node_for = lambda key: None
        reg2.sync(blob)
        a2, b2 = reg2.sessions['110'], reg2.sessions['111']
        co2 = reg2.coordinators['seat0']
        check('handoff v2: every session keeps its devices, None placeholders included (case 10)',
              a2.devices.get(NULLKEY) == a.devices[NULLKEY] and EVDEV in b2.devices
              and b2.devices[EVDEV] is None and b2.devices.get(NULLKEY) == b.devices[NULLKEY]
              # the active session's placeholder is reopened at once
              and a2.devices[EVDEV] is not None,
              repr((a2.devices, b2.devices)))
        check('handoff v2: obligations, VT owner and the active session survive (case 34)',
              (1002, r.card) in co2.obligations.acl_revokes() and co2.vt_owner.get(2) == '110'
              and co2.active is a2 and NULLKEY in a2.live and not b2.live,
              repr((co2.obligations.acl_revokes(), co2.vt_owner, co2.active)))
        for o in list(reg2.sessions.values()):
            o.devices = {}
            o.shutdown()
    finally:
        r.close()


def test_legacy_fields_safe():
    r, a, b = _handoff_rig()
    try:
        a.vt_fd = os.open('/dev/null', os.O_RDWR)
        # registration follows os.listdir order: CI listed 111 first
        sess = r.reg.sessions
        for k in sorted(sess, reverse=True):
            sess[k] = sess.pop(k)
        blob = L.handoff_blob(r.reg)
        top = {k: v for k, v in blob.items() if k not in ('v', 'sessions', 'coordinators')}
        check('handoff v2: legacy top-level fields name only the mediating session, no nulls',
              top.get('sid') == '110' and None not in top.get('devices', {}).values()
              and list(top['devices']) == ['1:3'], repr(top))
        # what an old build's parser does with it
        for fd in top['devices'].values():
            os.fstat(fd)
        check('handoff v2: an old parser\'s fstat never sees None', True)
    finally:
        r.close()


def _target(versions, unblocks_hup=False):
    path = os.path.join(TMP, 'target-%s%s.py' % ('none' if versions is None else 'v', '-hup' if unblocks_hup else ''))
    with open(path, 'w') as f:
        f.write('#!/usr/bin/env python3\n')
        if versions is not None:
            f.write('HANDOFF_VERSIONS = {%s}\n' % ', '.join(map(str, sorted(versions))))
        if unblocks_hup:
            f.write('STARTUP_UNBLOCKS_SIGHUP = True\n')
    return path


def _exec_recorder(calls):
    def fake(*a):
        calls.append(_signal.SIGUSR1 in _signal.pthread_sigmask(_signal.SIG_BLOCK, []))
        raise OSError(errno.ENOENT, 'test: no exec')
    return fake


def test_handoff_fds_sealed_before_anything_spawns():
    fds = [os.open('/dev/null', os.O_RDWR) for _ in range(3)]
    for fd in fds:
        os.set_inheritable(fd, True)
    blob = {'v': 2, 'sessions': [{'sid': '9', 'devices': {'13:64': fds[0], '13:65': None},
                                  'vt_fd': fds[1]}],
            'coordinators': {'seat0': {'obligations': [
                {'kind': 'evdev_revoke', 'sid': '8', 'key': [13, 66], 'fd': fds[2], 'uid': 1}]}}}
    L.seal_handoff_fds(blob)
    check('handoff: every fd the blob names is close-on-exec before adoption',
          not any(os.get_inheritable(fd) for fd in fds))
    for fd in fds:
        os.close(fd)


def test_unadopted_handoff_session_released():
    r = Rig([('131', 1001, 2)], fg=2)
    try:
        r.start('131')
        gone = r._fd('130')
        os.set_inheritable(gone, True)
        blob = json.loads(json.dumps(L.handoff_blob(r.reg)))
        blob['sessions'].append({'sid': '130', 'vtnr': 3, 'active': False, 'controller': None,
                                 'devices': {'13:64': gone}, 'live': [[13, 64]],
                                 'isolation_failed': [], 'vt_fd': None})
        for o in list(r.reg.sessions.values()):
            o.devices = {}
            o.shutdown()
        r.reg.sessions.clear()
        del r.log[:]
        reg2 = L.SessionRegistry(private_bus())
        with Patch(L, fd_matches_device=lambda fd, M, m: True):
            reg2.sync(blob)
        closed = True
        try:
            os.fstat(gone)
            closed = False
        except OSError:
            pass
        check('handoff: a session that vanished across the exec has its fds revoked, then closed',
              ('130', 'EVIOCREVOKE') in r.log and closed, repr(r.log))
        for o in list(reg2.sessions.values()):
            o.devices = {}
            o.shutdown()
    finally:
        r.close()


def test_deactivate_drops_master_on_unready_drm():
    r = Rig([('124', 1001, 2)], fg=2)
    try:
        o = r.reg.sessions['124']
        o.live = set()              # DRM was withheld at acquire but still master
        r.co._deactivate(o, 'pause')
        check('deactivate: a held DRM fd that is master is dropped even if never resumed (model seed 1717)',
              ('124', 'DROP_MASTER') in r.log, repr(r.log))
    finally:
        r.close()


def test_master_obligation_resolves_when_not_master():
    r = Rig([('125', 1001, 2)], fg=2)
    try:
        o = r.reg.sessions['125']
        r.co.obligations.add_drop_master('125', DRM, o.devices[DRM])

        def ioctl(fd, req, arg=0):
            if req == L.DRM_IOCTL_DROP_MASTER:
                raise OSError(errno.EINVAL, 'not master')
            if req == L.DRM_IOCTL_MODE_ATOMIC:
                raise OSError(errno.EACCES, 'not master')
            return 0
        with Patch(L.fcntl, ioctl=ioctl):
            r.co.obligations.retry(r.reg.sessions.get, r.co.auth)
        check('obligation: drop_master resolves once the fd is verifiably not master',
              r.co.obligations.empty(), repr(r.co.obligations.security()))
    finally:
        r.close()


def test_unadopted_vt_fd_keeps_shared_vt_mediated():
    r = Rig([('132', 1001, 2)], fg=2)
    try:
        r.start('132')
        dup = os.dup(r.reg.sessions['132'].vt_fd)
        blob = json.loads(json.dumps(L.handoff_blob(r.reg)))
        blob['sessions'].append({'sid': '133', 'vtnr': 2, 'active': False, 'controller': None,
                                 'devices': {}, 'live': [], 'isolation_failed': [], 'vt_fd': dup})
        for o in list(r.reg.sessions.values()):
            o.devices = {}
            o.vt_fd = None
            o.shutdown()
        r.reg.sessions.clear()
        del r.log[:]
        reg2 = L.SessionRegistry(private_bus())
        with Patch(L, fd_matches_device=lambda fd, M, m: True):
            reg2.sync(blob)
        modes = [e for e in r.log if e[1] == 'SETMODE']
        check('handoff: an unadopted vt fd never resets a VT an adopted session mediates',
              not modes, repr(r.log))
        for o in list(reg2.sessions.values()):
            o.devices = {}
            o.shutdown()
    finally:
        r.close()


def test_failed_revoke_without_entry_owes_nothing():
    node = os.path.join(TMP, 'aclnode')
    open(node, 'w').close()
    other = os.getuid() + 4242
    subprocess.run(['setfacl', '-m', 'u:%d:rw' % other, node], check=True)
    auth = L.SeatAuth('seat0')
    auth.nodes = lambda: [node]
    with Patch(L, setfacl_batch=lambda op, uid, nodes, dl: list(nodes)):
        auth.revoke_uid(other + 1, time.monotonic() + 1)     # no entry for this uid
        auth.revoke_uid(other, time.monotonic() + 1)         # has one
    owed = auth.obligations.acl_revokes()
    check('revoke: a failed revoke owes only where the uid has an ACL entry (VT matrix case 14)',
          owed == {(other, node)}, repr(owed))
    check('acl: entry lookup reads the node\'s POSIX ACL',
          L.acl_has_uid(node, other) is True and L.acl_has_uid(node, other + 1) is False
          and L.acl_has_uid(node + '.missing', other) is None)


def test_adopted_active_session_paused_device_resumed():
    r = Rig([('126', 1001, 2)], fg=2)
    try:
        r.start('126')
        o = r.reg.sessions['126']
        o.live.discard(DRM)                 # withheld when the exec came
        blob = json.loads(json.dumps(L.handoff_blob(r.reg)))
        for x in list(r.reg.sessions.values()):
            x.devices = {}
            x.vt_fd = None
            x.shutdown()
        r.reg.sessions.clear()
        del r.log[:]
        reg2 = L.SessionRegistry(private_bus())
        reg2.coordinators['seat0'].auth.nodes = lambda: [r.card]
        reg2.coordinators['seat0'].auth.node_for = lambda key: r.card if key[0] == 226 else None
        with Patch(L, fd_matches_device=lambda fd, M, m: True):
            reg2.sync(blob)
        o2 = reg2.sessions['126']
        o2.ResumeDevice = lambda M, m, fd: r.log.append(('126', 'resume', (int(M), int(m))))
        reg2.retry_recovery()
        check('re-exec: the adopted active session\'s paused device is readied (VT matrix case 34)',
              DRM in o2.live, repr((o2.live, r.log)))
        for x in list(reg2.sessions.values()):
            x.devices = {}
            x.shutdown()
    finally:
        r.close()


def test_hung_up_vt_fd_reopened():
    # vhangup() leaves the VT in VT_PROCESS for us with the switch still
    # pending; a VT_SETMODE would cancel it (vt_newvt = -1) and RELDISP EINVAL
    r = Rig([('127', 1001, 2)], fg=2)
    try:
        r.start('127')
        o = r.reg.sessions['127']
        dead = o.vt_fd
        fresh = []
        pending = [True]

        def open_vt(vtnr):
            fd = r._fd('127-new')
            fresh.append((vtnr, fd))
            return fd

        def ioctl(fd, req, arg=0):
            if fd == dead and req in (L.VT_RELDISP, L.VT_SETMODE, L.VT_GETMODE):
                raise OSError(errno.EIO, 'hung up')
            if req == L.VT_GETMODE:
                return struct.pack('bbhhh', L.VT_PROCESS, 0, signal.SIGUSR1, signal.SIGUSR2, 0)
            if req == L.VT_SETMODE:
                pending[0] = False
            if req == L.VT_RELDISP and arg == 1 and not pending[0]:
                raise OSError(errno.EINVAL, 'no switch pending')
            return r._ioctl(fd, req, arg)
        with Patch(L, open_vt=open_vt), Patch(L.fcntl, ioctl=ioctl):
            got = r.co._reldisp(dead, 1)
        check('VT: a hung-up mediation fd is reopened and RELDISP retried, the pending switch kept (KDE check wedge)',
              got.ok and fresh and fresh[0][0] == 2 and o.vt_fd == fresh[0][1]
              and ('127-new', 'SETMODE') not in r.log and ('127-new', 'RELDISP(1)') in r.log,
              repr((got, fresh, o.vt_fd, r.log)))
    finally:
        r.close()


def test_reopened_vt_restores_lost_mediation():
    r = Rig([('128', 1001, 2)], fg=2)
    try:
        r.start('128')
        o = r.reg.sessions['128']
        dead = o.vt_fd

        def open_vt(vtnr):
            return r._fd('128-new')

        def ioctl(fd, req, arg=0):
            if fd == dead:
                raise OSError(errno.EIO, 'hung up')
            if req == L.VT_GETMODE:
                return struct.pack('bbhhh', L.VT_AUTO, 0, 0, 0, 0)
            return r._ioctl(fd, req, arg)
        with Patch(L, open_vt=open_vt), Patch(L.fcntl, ioctl=ioctl):
            r.co._reldisp(dead, 1)
        check('VT: a reopened VT that lost VT_PROCESS gets it re-stated',
              ('128-new', 'SETMODE') in r.log, repr(r.log))
    finally:
        r.close()


def test_unplugged_device_obligations_resolve():
    r = Rig([('140', 1001, 2)], fg=2)
    try:
        ob = r.co.obligations
        efd = r._fd('140-ev')
        ob.add_evdev_revoke('140', EVDEV, efd, 1001)
        ob.add_drop_master('140', DRM, r._fd('140-drm'))

        def ioctl(fd, req, arg=0):
            # an unplugged device, or an evdev fd already revoked, is ENODEV
            if req in (L.EVIOCREVOKE, L.DRM_IOCTL_DROP_MASTER, L.DRM_IOCTL_MODE_ATOMIC):
                raise OSError(errno.ENODEV, 'gone')
            return 0
        with Patch(L.fcntl, ioctl=ioctl):
            ob.retry(r.reg.sessions.get, r.co.auth)
        check('obligation: ENODEV (unplugged or already revoked) resolves evdev and DRM obligations',
              ob.empty(), repr(ob.security()))
    finally:
        r.close()


def test_own_grant_clears_own_revoke_obligation():
    node = os.path.join(TMP, 'grantnode')
    open(node, 'w').close()
    auth = L.SeatAuth('seat0')
    auth.nodes = lambda: [node]
    auth.obligations.add_acl_revoke(1001, node)
    with Patch(L, setfacl_batch=lambda op, uid, nodes, dl: []):
        auth.grant_uid(1001, time.monotonic() + 1, auth.withheld_for(1001))
    check('grant: a landed grant clears that uid\'s own pending revoke of the node',
          not auth.obligations.acl_revokes(), repr(auth.obligations.acl_revokes()))


def test_vanished_acl_node_does_not_abort_retry():
    r = Rig([('141', 1001, 2)], fg=2)
    try:
        ob = r.co.obligations
        ob.add_acl_revoke(1001, os.path.join(TMP, 'vanished-node'))
        ob.add_evdev_revoke('141', EVDEV, r._fd('141-ev'), 1001)
        err = None
        try:
            ob.retry(r.reg.sessions.get, r.co.auth)
        except Exception as e:
            err = e
        check('obligation: a vanished ACL node is dropped without aborting the rest of the retry',
              err is None and ob.empty(), repr((err, ob.security())))
    finally:
        r.close()


def test_released_drm_never_resumed():
    r = Rig([('142', 1001, 2), ('143', 1002, 3)], fg=2)
    try:
        r.start('142')
        o = r.reg.sessions['142']
        real = r._ioctl
        same = {o.devices[DRM]}
        real_dup = os.dup

        def dup(fd):
            new = real_dup(fd)
            if fd in same:
                same.add(new)
            return new

        def ioctl(fd, req, arg=0):
            # the obligation's own dup is the same drm file: it fails the same way
            if req == L.DRM_IOCTL_DROP_MASTER and fd in same:
                raise OSError(errno.EIO, 'test')
            if req == L.DRM_IOCTL_MODE_ATOMIC:
                return 0                                  # still master
            return real(fd, req, arg)
        with Patch(L.fcntl, ioctl=ioctl), Patch(L.os, dup=dup):
            _within(_as_controller(o), lambda: o.ReleaseDevice(*DRM, sender=':1.1'))
            r.co.on_release(); spin(0.6)
            r.fg[0] = 3
            r.co.on_acquire()
            r.co.on_release(); spin(0.6)
            r.fg[0] = 2
            del r.log[:]
            r.co.on_acquire()
        owed = [d for d in r.co.obligations.security() if d['kind'] == 'drop_master']
        check('ReleaseDevice: a released DRM fd that stayed master is never resumed, its obligation kept',
              ('142', 'SET_MASTER') not in r.log and DRM not in o.live and owed, repr((r.log, owed)))
    finally:
        r.close()


def test_registered_active_flag_settled_by_coordinator():
    r = Rig([('144', 1001, 2), ('145', 1002, 3)], fg=2)
    try:
        r.start('144')
        r.reg.sessions['145'].active = True        # ACTIVE=1 from its state file
        r.co.on_release(); spin(0.6)
        r.fg[0] = 4                                # a VT nobody owns
        r.co.on_acquire()
        check('active: a session the coordinator did not activate does not stay Active',
              not r.reg.sessions['145'].active and not r.reg.sessions['144'].active)
    finally:
        r.close()


def test_teardown_keeps_shared_vt_mediated():
    r = Rig([('146', 1001, 2), ('147', 1001, 2)], fg=2)
    try:
        r.start('146')
        a, b = r.reg.sessions['146'], r.reg.sessions['147']
        if b.vt_fd is None:
            b.vt_fd = r._fd('147-vt')
        if a.vt_fd is None:
            a.vt_fd = r._fd('146-vt')
        del r.log[:]
        a._teardown_vt_mediation()
        check('VT: one session\'s teardown leaves a VT another session still mediates in VT_PROCESS',
              not [e for e in r.log if e[1] == 'SETMODE'] and a.vt_fd is None, repr(r.log))
    finally:
        r.close()


def test_session_end_restores_text_mode():
    cases = (('mediated, alone', [], 'wayland', True, True),
             ('unmediated, alone', [], 'wayland', False, True),
             ('another session on the VT', [('157', 1002, 2)], 'wayland', False, False),
             ('a tty session', [], 'tty', False, False))
    for name, others, kind, mediated, want in cases:
        r = Rig([('156', 1001, 2)] + others, fg=2)
        try:
            for o in r.reg.sessions.values():
                if not mediated:
                    o.vt_fd = None
            o = r.reg.sessions['156']
            o.record.data['TYPE'] = kind
            del r.log[:]
            with Patch(L, open_vt=lambda vt: r._fd('vt%d' % vt)):
                r.reg.sessions.pop('156')
                o.shutdown()
            kd = [i for i, e in enumerate(r.log) if e == ('vt2', 'KDSETMODE')]
            ok = bool(kd) == want and not [e for e in r.log if e[1] == 'KDSETMODE' and e[0] != 'vt2']
            if want and mediated:
                ok = ok and r.log.index(('156', 'SETMODE')) < kd[0] and not o.devices
            check(f'VT: a gone session resets its VT to KD_TEXT only when it should ({name})', ok, repr(r.log))
        finally:
            r.close()


def test_release_control_keeps_mode():
    r = Rig([('158', 1001, 2)], fg=2)
    try:
        o = r.reg.sessions['158']
        del r.log[:]
        with Patch(L, open_vt=lambda vt: r._fd('vt%d' % vt)):
            o._teardown_vt_mediation()
        check('VT: ReleaseControl\'s teardown leaves the KD mode to a compositor that may still draw',
              not [e for e in r.log if e[1] == 'KDSETMODE'] and ('158', 'SETMODE') in r.log, repr(r.log))
    finally:
        r.close()


def test_trace_names_every_device_step():
    import contextlib, io
    r = Rig([('150', 1001, 2), ('151', 1002, 3)], fg=2)
    try:
        r.start('150')
        out = io.StringIO()
        with Patch(L, TRACE=True), contextlib.redirect_stdout(out):
            r.co.on_release(); spin(0.6)
            r.fg[0] = 3
            r.co.on_acquire()
        lines = [l for l in out.getvalue().splitlines() if 'TRACE' in l]
        want = ['sid=150 dev=226:0 drop_master ok', 'sid=150 dev=226:0 pause emitted',
                'sid=151 dev=226:0 set_master ok', 'sid=151 dev=226:0 resume emitted fd=']
        check('trace: one boottime-stamped line per device step, with the generation (Troy/Claire plan)',
              all(any(w in l for l in lines) for w in want)
              and all(' t=' in l and ' gen=' in l for l in lines), '\n'.join(lines))
    finally:
        r.close()


def test_active_take_device_withheld_on_conflict():
    # VTC-671-01: the foreground session's TakeDevice goes through the same gate
    r = Rig([('160', 1001, 2), ('161', 1002, 3)], fg=3)
    try:
        r.start('161')
        o = r.reg.sessions['161']
        r.co.obligations.add_acl_revoke(1001, r.card)       # alice's revoke still owed
        r.co.auth.node_for = lambda key: r.card if key == DRM else None
        del r.log[:]
        fd, inactive = _within(_as_controller(o), lambda: o.TakeDevice(*DRM, sender=':1.1'))
        os.close(fd.take())
        check('TakeDevice: the active session gets a withheld device inactive, made inert, never live (VTC-671-01)',
              bool(inactive) and DRM not in o.live and ('?', 'DROP_MASTER') in
              [(('?' if e[0] not in ('160', '161') else e[0]), e[1]) for e in r.log], repr(r.log))
        r.co.obligations.resolve_acl_revoke(1001, r.card)    # alice's revoke lands
        r.co.auth.granted.setdefault(1002, set()).add(r.card)
        r.co.retry_work()
        check('TakeDevice: the withheld device is resumed once the gate clears',
              DRM in o.live, repr((o.live, r.log)))
    finally:
        r.close()


def test_repeated_evdev_failures_keep_every_fd():
    # VTC-671-03
    r = Rig([('170', 1001, 2)], fg=2)
    clients = []
    try:
        r.start('170')
        o = r.reg.sessions['170']
        _within(_as_controller(o), lambda: o.ReleaseDevice(*EVDEV, sender=':1.1'))
        faults({'EVIOCREVOKE': 'EIO'})
        fds = []
        for _ in range(2):
            client, inactive = _within(_as_controller(o), lambda: o.TakeDevice(*EVDEV, sender=':1.1'))
            clients.append(client.take())
            fds.append(o.devices[EVDEV])
            _within(_as_controller(o), lambda: o.ReleaseDevice(*EVDEV, sender=':1.1'))
            owed = [d['fd'] for d in r.co.obligations.security() if d['kind'] == 'evdev_revoke']
            check('failed release %d retains every evdev fd (VTC-671-03)' % len(fds),
                  not inactive and EVDEV not in o.devices and sorted(owed) == sorted(fds)
                  and all(os.fstat(fd) for fd in fds + clients), repr(owed))
        faults(None)
        r.reg.retry_recovery()
        check('both failed releases recover and close the daemon fds',
              r.co.obligations.empty() and all(fd_closed(fd) for fd in fds))
    finally:
        for fd in clients:
            os.close(fd)
        r.close()


def test_unadopted_failed_revoke_becomes_obligation():
    r = Rig([('180', 1001, 2)], fg=2)
    try:
        r.start('180')
        ev = os.open('/dev/null', os.O_RDWR)
        blob = json.loads(json.dumps(L.handoff_blob(r.reg)))
        blob['sessions'].append({'sid': '181', 'vtnr': 3, 'active': False, 'controller': None,
                                 'devices': {'13:64': ev}, 'live': [], 'isolation_failed': [],
                                 'vt_fd': None})

        def ioctl(fd, req, arg=0):
            if req == L.EVIOCREVOKE and fd == ev:
                raise OSError(errno.EIO, 'test')
            return r._ioctl(fd, req, arg)
        with Patch(L, fd_matches_device=lambda fd, M, m: True), Patch(L.fcntl, ioctl=ioctl):
            L.release_unadopted(r.reg, blob)
        owed = [d for d in r.co.obligations.security() if d['kind'] == 'evdev_revoke']
        alive = True
        try:
            os.fstat(ev)
        except OSError:
            alive = False
        check('handoff: an unadopted fd whose revoke fails is kept as an obligation, not closed',
              alive and any(d['fd'] == ev and d['sid'] == '181' for d in owed), repr(owed))
    finally:
        r.close()


def test_adopted_vt_keeps_pending_switch():
    r = Rig([('190', 1001, 2)], fg=2)
    try:
        r.start('190')
        dup = os.dup(r.reg.sessions['190'].vt_fd)
        blob = json.loads(json.dumps(L.handoff_blob(r.reg)))
        for e in blob['sessions']:
            e['vt_fd'] = dup
        for o in list(r.reg.sessions.values()):
            o.devices, o.vt_fd = {}, None
            o.shutdown()
        r.reg.sessions.clear()
        del r.log[:]

        def ioctl(fd, req, arg=0):
            if req == L.VT_GETMODE:
                return struct.pack('bbhhh', L.VT_PROCESS, 0, signal.SIGUSR1, signal.SIGUSR2, 0)
            return r._ioctl(fd, req, arg)
        reg2 = L.SessionRegistry(private_bus())
        with Patch(L, fd_matches_device=lambda fd, M, m: True), Patch(L.fcntl, ioctl=ioctl):
            reg2.sync(blob)
        check('handoff: adoption leaves a VT still in our VT_PROCESS alone (a switch begun during exec stays pending)',
              not [e for e in r.log if e[1] == 'SETMODE'], repr(r.log))
        for o in list(reg2.sessions.values()):
            o.devices = {}
            o.shutdown()
    finally:
        r.close()


def test_kcmp_failure_never_merges_files():
    # Charles r2: if equivalence can't be established, keep both references
    me = os.getpid()
    a = os.open('/dev/null', os.O_RDWR)
    b = os.dup(a)
    real = L._KCMP_NR
    try:
        L._KCMP_NR = 9999                          # ENOSYS from the kernel
        enosys = L._kcmp_file(me, a, me, b)
        ob = L.Obligations()
        ob.add_drop_master('43', (226, 0), a)
        ob.add_drop_master('43', (226, 0), b)
        kept = len([d for d in ob.security() if d['kind'] == 'drop_master'])
        held = L.drm_file_held_elsewhere(a)
        L._KCMP_NR = None                          # arch without kcmp
        noarch = L._kcmp_file(me, a, me, b)
    finally:
        L._KCMP_NR = real
    check('kcmp ENOSYS or no syscall: equivalence unknown, never "the same" nor "different"',
          enosys is None and noarch is None, repr((enosys, noarch)))
    check('kcmp failing: two references to one file are both kept as obligations',
          kept == 2, repr(kept))
    check('kcmp failing: an fd of the same device elsewhere counts as held (fail closed)', held)
    if os.geteuid() != 0:
        check('kcmp EPERM (a process we may not inspect): unknown', L._kcmp_file(me, a, 1, 0) is None)
    os.close(a)
    os.close(b)


def test_master_probe_verifies_and_relinquishes():
    calls = []

    def opened(*key):
        fd = os.open('/dev/null', os.O_RDWR)
        calls.append(('open', fd))
        return fd, L.OK

    def run(answer):
        del calls[:]
        with Patch(L, open_device=opened, drm_is_master=lambda fd: answer,
                   drm_drop_master=lambda fd: calls.append(('drop', fd)) or L.OK):
            free = L.drm_master_free((226, 0))
        fd = calls[0][1]
        try:
            os.fstat(fd)
            closed = False
        except OSError:
            closed = True
        return free, [c[0] for c in calls], closed
    check('master probe: inconclusive leaves the obligation (not free), probe fd closed',
          run(None) == (False, ['open'], True), repr(run(None)))
    check('master probe: a fresh open that is not master means a master exists',
          run(False) == (False, ['open'], True), repr(run(False)))
    check('master probe: verified master is relinquished before the fd is closed',
          run(True) == (True, ['open', 'drop'], True), repr(run(True)))


def test_target_versions_parse():
    check('downgrade: a target\'s HANDOFF_VERSIONS is read without importing it',
          L.target_handoff_versions(_target({1, 2})) == {1, 2}
          and L.target_handoff_versions(_target(None)) is None)


def test_downgrade_refused():
    r, a, b = _handoff_rig()
    calls = []
    try:
        with Patch(L, SCRIPT_PATH=_target(None)), Patch(L.os, execv=_exec_recorder(calls)):
            L.reexec_registry(r.reg)
        blocked_after = _signal.SIGUSR1 in _signal.pthread_sigmask(_signal.SIG_BLOCK, [])
        check('downgrade: two sessions / a revoked fd / an obligation → refused, no exec (case 25)',
              calls == [], repr(calls))
        check('downgrade: the signal mask is left as it was', not blocked_after)
    finally:
        r.close()


def test_downgrade_legacy_safe_ok():
    r = Rig([('112', 1001, 2)], fg=2)
    calls = []
    try:
        r.start('112')
        o = r.reg.sessions['112']
        o.devices = {NULLKEY: o.devices[DRM]}
        o.live = {NULLKEY}
        with Patch(L, SCRIPT_PATH=_target(None)), Patch(L.os, execv=_exec_recorder(calls)):
            L.reexec_registry(r.reg)
        check('downgrade: a legacy-safe state execs an old build, VT signals unblocked first '
              '(case 29 unit half)', calls == [False], repr(calls))
        check('downgrade: a failed exec restores the mask',
              _signal.SIGUSR1 not in _signal.pthread_sigmask(_signal.SIG_BLOCK, []))
    finally:
        r.close()


def test_v2_target_execs_with_signals_blocked():
    r, a, b = _handoff_rig()
    calls = []
    try:
        with Patch(L, SCRIPT_PATH=_target({1, 2})), Patch(L.os, execv=_exec_recorder(calls)):
            L.reexec_registry(r.reg)
        check('re-exec: a v2 target is exec\'d with SIGUSR1/2 blocked', calls == [True], repr(calls))
    finally:
        r.close()


def test_sighup_blocked_across_exec_only_into_a_build_that_unblocks_it():
    def hup_recorder(calls):
        def fake(*a):
            calls.append(_signal.SIGHUP in _signal.pthread_sigmask(_signal.SIG_BLOCK, []))
            raise OSError(errno.ENOENT, 'test: no exec')
        return fake
    for marker, want in ((True, [True]), (False, [False])):
        r, a, b = _handoff_rig()
        calls = []
        try:
            with Patch(L, SCRIPT_PATH=_target({1, 2}, unblocks_hup=marker)), Patch(L.os, execv=hup_recorder(calls)):
                L.reexec_registry(r.reg)
            after = _signal.SIGHUP in _signal.pthread_sigmask(_signal.SIG_BLOCK, [])
            check('re-exec: SIGHUP %s across exec into a target %s the marker'
                  % ('blocked' if marker else 'left alone', 'with' if marker else 'without'),
                  calls == want and not after, repr((calls, after)))
        finally:
            r.close()
    check('this build carries the marker its successor checks for',
          L.target_unblocks_sighup(os.path.join(REPO, 'scripts', 'schema-logind.py')), '')


def test_reexec_deferred_mid_transition():
    r = Rig([('113', 1001, 2), ('114', 1002, 3)], fg=2)
    calls = []
    try:
        r.start('113')
        with Patch(L, SCRIPT_PATH=_target({1, 2})), Patch(L.os, execv=_exec_recorder(calls)):
            r.co.on_release()
            L.reexec_registry(r.reg)
            mid = list(calls)
            r.co.state = 'DEGRADED'
            L.reexec_registry(r.reg)
            degraded = list(calls)
        check('re-exec: deferred while RELEASING', mid == [], repr(mid))
        check('re-exec: allowed from DEGRADED (Review Focus 4)', len(degraded) == 1, repr(degraded))
        blob = json.loads(json.dumps(L.handoff_blob(r.reg)))
        faults({'FG': 'EIO'})
        reg2 = L.SessionRegistry(private_bus())
        grants = []
        with Patch(L, setfacl_batch=lambda op, uid, nodes, dl: grants.append(op) or []):
            reg2.sync(blob)
        co2 = reg2.coordinators['seat0']
        check('re-exec: adopted from DEGRADED with fg unreadable → not STABLE, no grants, watchdog armed',
              not co2.is_stable() and 'grant' not in grants and co2._watchdog is not None,
              repr((co2.state, grants)))
        co2._cancel_timers()
        for o in list(reg2.sessions.values()):
            o.devices = {}
            o.shutdown()
    finally:
        r.close()


TESTS = [
    test_outcomes_report_errno,
    test_fault_file_injects,
    test_is_master_classification,
    test_is_master_ignores_auth_magic,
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
    test_signal_pair_armed_once,
    test_release_order,
    test_acquire_order,
    test_background_acquire_noop,
    test_ack_timeout,
    test_late_ack_dropped,
    test_late_ack_next_release,
    test_rapid_switch,
    test_duplicate_release_once,
    test_departing_ends_mid_release,
    test_same_uid_churn_bounded,
    test_grant_failure_recovers,
    test_set_master_failure_withholds,
    test_drop_master_failure_obligation,
    test_evdev_revoke_failure_blocks,
    test_acquire_ignores_retry_gate,
    test_active_session_is_coordinators,
    test_takecontrol_transfer,
    test_takecontrol_transfer_same_uid_no_churn,
    test_captured_vt_cannot_take_the_seat,
    test_captured_vt_never_owns,
    test_acquire_sweeps_stray_live,
    test_two_uids_no_transfer_zero_active,
    test_unmediated_ordering,
    test_unknown_fg,
    test_alice_two_vts_bob,
    test_fg_moves_during_acl,
    test_watchdog_stuck_pending,
    test_watchdog_back_to_departing,
    test_watchdog_degraded,
    test_drm_hotplug_mid_transition,
    test_release_device_isolates_old_fd,
    test_retake_isolates_old_fd,
    test_release_revoke_failure_owed,
    test_retake_refused_when_old_fd_stays_live,
    test_helper_threads_block_vt_signals,
    test_signal_during_exec,
    test_hup_during_startup_is_queued,
    test_reexec_rollback_survives_any_failure_before_exec,
    test_hup_callback_survives_a_failed_log_line,
    test_v2_roundtrip_all_sessions,
    test_legacy_fields_safe,
    test_handoff_fds_sealed_before_anything_spawns,
    test_unadopted_handoff_session_released,
    test_deactivate_drops_master_on_unready_drm,
    test_master_obligation_resolves_when_not_master,
    test_unadopted_vt_fd_keeps_shared_vt_mediated,
    test_failed_revoke_without_entry_owes_nothing,
    test_adopted_active_session_paused_device_resumed,
    test_hung_up_vt_fd_reopened,
    test_reopened_vt_restores_lost_mediation,
    test_unplugged_device_obligations_resolve,
    test_own_grant_clears_own_revoke_obligation,
    test_vanished_acl_node_does_not_abort_retry,
    test_released_drm_never_resumed,
    test_registered_active_flag_settled_by_coordinator,
    test_teardown_keeps_shared_vt_mediated,
    test_session_end_restores_text_mode,
    test_release_control_keeps_mode,
    test_trace_names_every_device_step,
    test_active_take_device_withheld_on_conflict,
    test_repeated_evdev_failures_keep_every_fd,
    test_drop_master_obligation_keeps_every_file,
    test_unadopted_failed_revoke_becomes_obligation,
    test_adopted_vt_keeps_pending_switch,
    test_kcmp_failure_never_merges_files,
    test_master_probe_verifies_and_relinquishes,
    test_target_versions_parse,
    test_downgrade_refused,
    test_downgrade_legacy_safe_ok,
    test_v2_target_execs_with_signals_blocked,
    test_sighup_blocked_across_exec_only_into_a_build_that_unblocks_it,
    test_reexec_deferred_mid_transition,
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
