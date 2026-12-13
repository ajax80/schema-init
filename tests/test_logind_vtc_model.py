#!/usr/bin/env python3
"""Model-based check of the VT transition coordinator.

A fake kernel (foreground VT, pending release, DRM master per open file,
evdev revocation per open file, an ACL table) and a fake timer queue stand in
for everything the coordinator touches. Random event sequences over 2-3
sessions and 2 uids run against it, and every invariant from the design is
asserted after every event. A failure prints the seed and the events.

  ./tests/test_logind_vtc_model.py            200 seeds (CI)
  VTC_MODEL_RUNS=20000 ./tests/...            the long run
"""
import errno
import json
import os
import pwd
import random
import struct
import subprocess
import sys
import tempfile
import types

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='schema-logind-model-')
RUNDIR = os.path.join(TMP, 'run-systemd')
for _d in ('sessions', 'seats', 'users'):
    os.makedirs(os.path.join(RUNDIR, _d), exist_ok=True)
os.makedirs(os.path.join(TMP, 'udev'), exist_ok=True)
os.environ.update({
    'SCHEMA_LOGIND_RUN_DIR': RUNDIR,
    'SCHEMA_LOGIND_UDEV_DATA': os.path.join(TMP, 'udev'),
    'SCHEMA_LOGIND_DEV_DIR': TMP,
    'SCHEMA_LOGIND_ACTIVE_VT': os.path.join(TMP, 'vt'),
    'SCHEMA_CGROUP_ROOT': TMP,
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
DBusGMainLoop(set_as_default=True)

ME = pwd.getpwuid(os.getuid()).pw_name
DRM, EVDEV = (226, 0), (13, 64)
CARD = os.path.join(TMP, 'card0')
open(CARD, 'w').close()
FAULTS = ('SET_MASTER', 'DROP_MASTER', 'EVIOCREVOKE', 'REOPEN', 'RELDISP', 'FG', 'SETFACL')
_busd = subprocess.Popen(['dbus-daemon', '--session', '--print-address', '--nofork'],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
BUS_ADDR = _busd.stdout.readline().strip()


class Violation(Exception):
    pass


class Timers:
    """GLib.timeout_add/source_remove on a fake clock."""

    def __init__(self):
        self.now = 1000.0
        self.q = {}             # id -> [due, ms, fn]
        self.next = 1

    def timeout_add(self, ms, fn, *a):
        i = self.next
        self.next += 1
        self.q[i] = [self.now + ms / 1000, ms, fn]
        return i

    def source_remove(self, i):
        self.q.pop(i, None)

    def advance(self, ms):
        end = self.now + ms / 1000
        while True:
            due = [(t[0], i) for i, t in self.q.items() if t[0] <= end]
            if not due:
                break
            at, i = min(due)
            self.now = max(self.now, at)
            entry = self.q.pop(i)
            if entry[2]():
                self.q[i] = [self.now + entry[1] / 1000, entry[1], entry[2]]
        self.now = end


class Kernel:
    def __init__(self, fg):
        self.fg = fg
        self.pending = None         # target VT of a release we must answer
        self.mediated = set()       # VTs in VT_PROCESS
        self.vt_of_fd = {}
        self.ofd = {}               # fd -> open file description id
        self.dev_of = {}            # ofd -> device key
        self.master = None          # ofd holding DRM master on the card
        self.revoked = set()        # evdev ofds
        self.acl = {CARD: set()}
        self.signals = []
        self.faults = {}
        self.n = 0

    def new_ofd(self, fd, key):
        self.n += 1
        self.ofd[fd] = self.n
        self.dev_of[self.n] = key
        if key[0] == 226 and self.master is None:
            self.master = self.n        # drm_master_open: first opener is master
        return self.n

    def fault(self, name):
        return self.faults.get(name, 0)

    def of(self, fd):
        return self.ofd.get(fd)

    def ioctl(self, fd, req, arg=0):
        o = self.of(fd)
        if req == L.VT_GETSTATE:
            raise OSError(errno.ENOTTY, 'fake')
        if req == L.VT_RELDISP:
            if arg == 1:
                if self.pending is None:
                    raise OSError(errno.EINVAL, 'no release pending')
                self.switch(self.pending)
            return 0
        if req == L.VT_GETMODE:
            vt = self.vt_of_fd.get(fd)
            mode = L.VT_PROCESS if vt in self.mediated else L.VT_AUTO
            return struct.pack('bbhhh', mode, 0, 10, 12, 0)
        if req == L.VT_SETMODE:
            mode = struct.unpack('bbhhh', arg)[0]
            vt = self.vt_of_fd.get(fd)
            if vt is not None:
                if mode == L.VT_PROCESS:
                    self.mediated.add(vt)
                else:
                    self.mediated.discard(vt)
                    if self.pending is not None and self.fg == vt:
                        self.switch(self.pending)
            return 0
        if req == L.DRM_IOCTL_SET_MASTER:
            if self.master not in (None, o):
                raise OSError(errno.EBUSY, 'master held')
            self.master = o
            return 0
        if req == L.DRM_IOCTL_DROP_MASTER:
            if self.master != o:
                raise OSError(errno.EINVAL, 'not master')
            self.master = None
            return 0
        if req == L.DRM_IOCTL_MODE_ATOMIC:
            if self.master == o:
                raise OSError(errno.EINVAL, 'magic 0')
            raise OSError(errno.EACCES, 'not master')
        if req == L.EVIOCREVOKE:
            self.revoked.add(o)
            return 0
        return 0

    def switch(self, vt):
        self.pending = None
        self.fg = vt
        if vt in self.mediated:
            self.signals.append('USR2')

    def chvt(self, vt):
        if vt == self.fg and self.pending is None:
            return
        if self.fg in self.mediated:
            self.pending = vt
            self.signals.append('USR1')
        else:
            self.switch(vt)

    def setfacl(self, op, uid, nodes, deadline):
        if self.fault('SETFACL'):
            return list(nodes)
        for n in nodes:
            s = self.acl.setdefault(n, set())
            (s.add if op == 'grant' else s.discard)(uid)
        return []


class World:
    def __init__(self, rng):
        self.rng = rng
        self.events = []
        self.vts = {}
        sessions = [('1', 1001, 2), ('2', 1002, 3)]
        if rng.random() < 0.6:
            sessions.append(('3', 1001 if rng.random() < 0.5 else 1002, 4))
        self.k = Kernel(rng.choice([s[2] for s in sessions] + [5]))
        self.t = Timers()
        self.comp = {}              # sid -> {key: ofd the compositor holds}
        self.resume_violations = []
        fake_glib = types.SimpleNamespace(
            timeout_add=self.t.timeout_add, source_remove=self.t.source_remove,
            PRIORITY_HIGH=0, PRIORITY_DEFAULT=0, idle_add=self.t.timeout_add)
        k = self.k
        self.patches = dict(
            GLib=fake_glib, unix_signal_add=lambda *a: 1,
            fault=lambda name: k.faults.get(name, 0),
            setfacl_batch=k.setfacl, read_active_vt=lambda: k.fg,
            fd_matches_device=self.fd_matches,
            drm_file_held_elsewhere=self.held_elsewhere,
            open_device=self.open_device,
            time=types.SimpleNamespace(monotonic=lambda: self.t.now, time=lambda: self.t.now,
                                       sleep=lambda s: None))
        self.saved = {n: getattr(L, n) for n in self.patches}
        self.saved_ioctl = L.fcntl.ioctl
        self.saved_dup = os.dup
        for n, v in self.patches.items():
            setattr(L, n, v)
        L.fcntl.ioctl = k.ioctl

        # a dup is the same open file description: the obligation keeps its own
        # dup of a drm file, and a reused fd number must not keep a stale one
        def dup(fd, real=self.saved_dup):
            new = real(fd)
            k.ofd[new] = k.ofd.get(fd)
            if fd in k.vt_of_fd:
                k.vt_of_fd[new] = k.vt_of_fd[fd]
            return new
        os.dup = dup
        for f in os.listdir(os.path.join(RUNDIR, 'sessions')):
            os.unlink(os.path.join(RUNDIR, 'sessions', f))
        for sid, uid, vt in sessions:
            self.write(sid, uid, vt)
            self.vts[sid] = vt
        self.uids = {sid: uid for sid, uid, vt in sessions}
        self.reg = self.registry()
        self.reg.sync()

    def registry(self, handoff=None):
        reg = L.SessionRegistry(dbus.bus.BusConnection(BUS_ADDR))
        auth = reg.coordinators['seat0'].auth
        auth.nodes = lambda: [CARD]
        auth.node_for = lambda key: CARD if key[0] == 226 else None
        orig = L.Login1Session.__init__

        def init(obj, *a, **kw):
            orig(obj, *a, **kw)
            self.wrap(obj)
        L.Login1Session.__init__ = init
        try:
            reg.sync(handoff)
        finally:
            L.Login1Session.__init__ = orig
        return reg

    def wrap(self, s):
        s.PauseDevice = lambda M, m, kind: None
        s.ResumeDevice = lambda M, m, fd, s=s: self.on_resume(s, (int(M), int(m)))

    def close(self):
        for n, v in self.saved.items():
            setattr(L, n, v)
        L.fcntl.ioctl = self.saved_ioctl
        os.dup = self.saved_dup

    def write(self, sid, uid, vt):
        body = {'UID': uid, 'USER': ME, 'SEAT': 'seat0', 'VTNR': vt, 'TYPE': 'wayland',
                'CLASS': 'user', 'ACTIVE': 0, 'STATE': 'online', 'LEADER': os.getpid()}
        start = L.proc_starttime_ticks(os.getpid())
        if start:
            body['LEADER_STARTTIME'] = start
        tmp = os.path.join(RUNDIR, 'sessions', '.%s' % sid)
        with open(tmp, 'w') as f:
            f.write(''.join('%s=%s\n' % kv for kv in body.items()))
        os.rename(tmp, os.path.join(RUNDIR, 'sessions', sid))

    def fd_matches(self, fd, major, minor):
        if major == L.TTY_MAJOR:
            return self.k.vt_of_fd.get(fd) == minor
        return self.k.dev_of.get(self.k.of(fd)) == (major, minor)

    # the compositors' dups are model state, not real fds a /proc scan sees
    def held_elsewhere(self, fd):
        o = self.k.of(fd)
        if any(o in held.values() for held in self.comp.values()):
            return True
        return any(f is not None and f != fd and self.k.of(f) == o
                   for s in self.reg.sessions.values() for f in s.devices.values())

    def open_device(self, major, minor):
        if major == 13 and self.k.faults.get('REOPEN'):
            return None, L.Outcome(False, self.k.faults['REOPEN'])
        fd = os.open('/dev/null', os.O_RDWR)
        self.k.new_ofd(fd, (major, minor))
        self.last_ofd = self.k.ofd[fd]
        return fd, L.OK

    @property
    def co(self):
        return self.reg.coordinators['seat0']

    # -- events -----------------------------------------------------------------

    def ev_take_control(self, sid):
        s = self.reg.sessions.get(sid)
        if s is None:
            return
        if s.vt_fd is None:
            fd = os.open('/dev/null', os.O_RDWR)
            self.k.vt_of_fd[fd] = self.vts[sid]
            self.k.mediated.add(self.vts[sid])
            s.vt_fd = fd
        self.co.on_take_control(s)

    def ev_take_device(self, sid, key):
        s = self.reg.sessions.get(sid)
        if s is None or s.vt_fd is None:
            return
        saved = (L.caller_authorized, s._require_controller)
        L.caller_authorized = lambda *a: True
        s._require_controller = lambda *a: None
        try:
            ufd, inactive = s.TakeDevice(dbus.UInt32(key[0]), dbus.UInt32(key[1]), sender=':1.1')
        except dbus.exceptions.DBusException:
            return
        finally:
            L.caller_authorized, s._require_controller = saved
        os.close(ufd.take())        # the compositor's dup shares the open file
        fd = s.devices.get(key)
        self.comp.setdefault(sid, {})[key] = self.k.ofd[fd] if fd is not None else self.last_ofd

    def on_resume(self, s, key):
        fd = s.devices.get(key)
        o = self.k.ofd.get(fd)
        self.comp.setdefault(s.sid, {})[key] = o
        uid = self.uids.get(s.sid)
        why = []
        if self.k.fg != self.vts.get(s.sid):
            why.append('not in front')
        if key == DRM:
            if uid not in self.k.acl.get(CARD, ()):
                why.append('no ACL')
            if self.k.master != o:
                why.append('not master')
            if any(u != uid and n == CARD for u, n in self.co.obligations.acl_revokes()):
                why.append('another uid still owed a revoke')
        if key == EVDEV and o in self.k.revoked:
            why.append('dead fd')
        if why:
            self.resume_violations.append((s.sid, key, why))

    def ev_ack(self, sid, key):
        s = self.reg.sessions.get(sid)
        if s is not None:
            self.co.on_ack(s, key)

    def ev_deliver(self):
        sigs, self.k.signals = self.k.signals, []
        last = None
        for sig in sigs:
            if sig == last:
                continue            # GLib coalesces a repeated signal
            last = sig
            (self.co._sig_release if sig == 'USR1' else self.co._sig_acquire)()

    def ev_poll(self):
        self.reg.poll()

    def ev_remove(self, sid):
        p = os.path.join(RUNDIR, 'sessions', sid)
        if os.path.exists(p):
            os.unlink(p)
            self.reg.sync()

    def ev_hup(self):
        # state is only comparable when we're level with the kernel: a switch
        # nothing has seen yet is rightly picked up by the new process
        in_sync = (not self.k.signals and self.k.pending is None and self.co.is_stable()
                   and not self.k.faults)
        if in_sync:
            self.ev_poll()
            self.reg.retry_recovery()
            in_sync = self.co.is_stable()
        before = self.snapshot()
        blob = json.loads(json.dumps(L.handoff_blob(self.reg)))
        self.t.q.clear()            # the old process's timers die with it
        old = self.reg
        self.reg = self.registry(blob)
        for o in old.sessions.values():
            try:
                o.remove_from_connection()
            except Exception:
                pass
        after = self.snapshot()
        if in_sync and before != after:
            raise Violation('HUP changed state: %r -> %r' % (before, after))

    def snapshot(self):
        co = self.co
        return (co.active.sid if co.active else None,
                {sid: (sorted((k, fd is None) for k, fd in o.devices.items()), sorted(o.live))
                 for sid, o in self.reg.sessions.items()},
                sorted(json.dumps(d, sort_keys=True) for d in co.obligations.security()),
                dict(co.vt_owner))

    def ev_settle(self):
        self.k.faults.clear()
        for _ in range(6):
            self.ev_deliver()
            for sid in list(self.reg.sessions):
                s = self.reg.sessions[sid]
                for key in list(s.pending_acks):
                    self.co.on_ack(s, key)
            self.ev_poll()
            self.t.advance(3000)
            self.reg.retry_recovery()
        self.check(settled=True)

    def step(self):
        r, rng = self.rng.random(), self.rng
        sids = sorted(self.vts)
        if r < 0.14:
            e = ('chvt', rng.choice([2, 3, 4, 5]))
            self.k.chvt(e[1])
        elif r < 0.30:
            e = ('deliver',)
            self.ev_deliver()
        elif r < 0.40:
            e = ('take_control', rng.choice(sids))
            self.ev_take_control(e[1])
        elif r < 0.52:
            e = ('take_device', rng.choice(sids), rng.choice([DRM, EVDEV]))
            self.ev_take_device(e[1], e[2])
        elif r < 0.62:
            sid = rng.choice(sids)
            s = self.reg.sessions.get(sid)
            key = rng.choice(sorted(s.pending_acks)) if s and s.pending_acks else DRM
            e = ('ack', sid, key)
            self.ev_ack(sid, key)
        elif r < 0.72:
            e = ('tick', rng.choice([50, 300, 600, 2600]))
            self.t.advance(e[1])
        elif r < 0.78:
            e = ('fail', rng.choice(FAULTS))
            self.k.faults[e[1]] = errno.EIO
        elif r < 0.85:
            e = ('heal',)
            self.k.faults.clear()
        elif r < 0.91:
            e = ('poll',)
            self.ev_poll()
        elif r < 0.94:
            e = ('remove', rng.choice(sids))
            self.ev_remove(e[1])
        elif r < 0.97:
            e = ('hup',)
            self.ev_hup()
        else:
            e = ('settle',)
            self.ev_settle()
        self.events.append(e)
        self.check()

    # -- invariants -----------------------------------------------------------

    def check(self, settled=False):
        co, k = self.co, self.k
        actives = [o.sid for o in self.reg.sessions.values() if o.active]
        if len(actives) > 1:
            raise Violation('1: two active sessions %r' % actives)
        if co.active is not None and actives != [co.active.sid]:
            raise Violation('1: coordinator active %s, flags %r' % (co.active.sid, actives))
        if settled:
            want = next((s for s in self.reg.sessions.values()
                         if self.vts.get(s.sid) == k.fg and s.vt_fd is not None), None)
            owner = co.owner_of(k.fg)
            if co.state != 'STABLE':
                raise Violation('5: not STABLE after settling (%s)' % co.state)
            if co.active is not owner:
                raise Violation('1: active %r is not the owner of fg %d (%r)'
                                % (co.active and co.active.sid, k.fg, owner and owner.sid))
            if want is not None and owner is want and co.active is None:
                raise Violation('1: the owner of the front VT is not active')
        owed = co.obligations.acl_revokes()
        for u, node in owed:
            # a holder that is itself owed a revoke is the same failure, not a grant
            other = k.acl.get(node, set()) - {u} - {v for v, n in owed if n == node}
            if other:
                raise Violation('2: uid %r holds %s while %d\'s revoke is owed' % (other, node, u))
        for sid, held in self.comp.items():
            s = self.reg.sessions.get(sid)
            if s is not None and s is co.active:
                continue
            o = held.get(EVDEV)
            if o is not None and o not in k.revoked:
                if s is None:
                    if settled or not any(d['kind'] == 'evdev_revoke' and d['sid'] == sid
                                          and k.of(d['fd']) == o for d in co.obligations.security()):
                        raise Violation('3: removed session %s still reads input without recovery' % sid)
                elif EVDEV not in s.isolation_failed:
                    raise Violation('3: paused session %s still reads input' % sid)
            o = held.get(DRM)
            if o is not None and k.master == o and not any(
                    d['kind'] == 'drop_master' and d['sid'] == sid
                    for d in co.obligations.security()):
                raise Violation('3: paused session %s still holds DRM master' % sid)
        if self.resume_violations:
            raise Violation('4: ResumeDevice past a closed gate: %r' % self.resume_violations)
        if co.state != 'STABLE' and co._watchdog is None and co._ack_timer is None:
            raise Violation('5: %s with no deadline' % co.state)
        if co.state == 'STABLE' and (co._watchdog or co._ack_timer):
            raise Violation('5: a VT timer left running while STABLE')


def run(seed, n_events=60):
    w = World(random.Random(seed))
    try:
        for _ in range(n_events):
            w.step()
        w.ev_settle()
        w.events.append(('settle',))
        return None
    except Violation as v:
        return '%s\n    events: %r' % (v, w.events)
    except Exception as e:
        import traceback
        return 'raised %r\n%s    events: %r' % (e, traceback.format_exc(), w.events)
    finally:
        w.close()


def main():
    runs = int(os.environ.get('VTC_MODEL_RUNS', '200'))
    print(f"schema-logind VT coordinator model ({runs} seeds, tmp {TMP})\n")
    real_stdout = sys.stdout
    executed = 0
    failed = []
    try:
        for seed in range(runs):
            sys.stdout = open(os.devnull, 'w')
            try:
                err = run(seed)
            finally:
                sys.stdout.close()
                sys.stdout = real_stdout
            executed += 1
            if err:
                failed.append(seed)
                print(f"  FAIL  seed {seed}: {err}")
                if len(failed) >= 5:
                    break
    finally:
        _busd.terminate()
    print(f"\n{executed} executed, {executed - len(failed)} passed, {len(failed)} failed, {runs - executed} skipped")
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
