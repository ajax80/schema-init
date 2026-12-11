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
            fd = obj.take_device_inactive((226, 0))
        check('inactive TakeDevice: DRM with DROP_MASTER ok returns an fd',
              isinstance(fd, int) and obj.devices.get((226, 0)) == fd, repr(fd))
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


TESTS = [
    test_outcomes_report_errno,
    test_fault_file_injects,
    test_is_master_classification,
    test_take_device_inactive_verified,
    test_take_device_inactive_evdev_revoke_fails,
    test_retake_closes_old_fd,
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
