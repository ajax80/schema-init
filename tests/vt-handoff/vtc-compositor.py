#!/usr/bin/env python3
"""A compositor stand-in for the VT coordinator matrix, run as the session's user.

  vtc-compositor.py --sid N --card 226:1 --evdev 13:65 [--acks ack|withhold|late=MS] --out DIR/NAME

TakeControl + TakeDevice for the card and one evdev node, then answers
PauseDevice/ResumeDevice the way KWin does. Every event goes to NAME.jsonl;
NAME.state is rewritten every 100 ms with what the kernel says right now:
is our DRM fd master, does our evdev fd (and a dup of it) still read.

At each ResumeDevice it also records whether the node was already
authorized for us (a fresh open as this user) and whether the DRM fd is
master: the readiness gate (invariant 4) checked from the client side.
"""
import argparse
import errno
import fcntl
import json
import os
import struct
import sys
import time

import dbus
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

DRM_IOCTL_MODE_ATOMIC = 0xC03864BC   # DRM_MASTER-gated; AUTH_MAGIC is not on 6.19
BUS = 'org.freedesktop.login1'


def is_master(fd):
    if fd is None:
        return None
    try:
        fcntl.ioctl(fd, DRM_IOCTL_MODE_ATOMIC, bytearray(struct.pack('IIQQQQQQ', 0x100, 0, 0, 0, 0, 0, 0, 0)))
        return True
    except OSError as e:
        return {errno.EACCES: False, errno.EINVAL: True, errno.EOPNOTSUPP: True}.get(e.errno)


def reads(fd):
    """EAGAIN: live, nothing queued. ENODEV: revoked."""
    if fd is None:
        return 'nofd'
    try:
        os.read(fd, 24 * 64)
        return 'DATA'
    except OSError as e:
        return errno.errorcode.get(e.errno, str(e.errno))


def node_for(key):
    with open('/sys/dev/char/%d:%d/uevent' % key) as f:
        for ln in f:
            if ln.startswith('DEVNAME='):
                return '/dev/' + ln.split('=', 1)[1].strip()


def fresh_open(key):
    try:
        os.close(os.open(node_for(key), os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC))
        return 'ok'
    except OSError as e:
        return errno.errorcode.get(e.errno, str(e.errno))


class Comp:
    def __init__(self, a):
        self.a = a
        self.card = tuple(int(x) for x in a.card.split(':'))
        self.evdev = tuple(int(x) for x in a.evdev.split(':'))
        self.fds = {}
        self.dups = {}
        self.paused = set()
        self.n = {'pause': 0, 'resume': 0}
        self.log = open(a.out + '.jsonl', 'a', buffering=1)
        bus = dbus.SystemBus()
        # follow the well-known name, as KWin does: a re-exec'd logind keeps the
        # pid but gets a new unique name
        mgr = dbus.Interface(bus.get_object(BUS, '/org/freedesktop/login1',
                                            follow_name_owner_changes=True),
                             'org.freedesktop.login1.Manager')
        path = mgr.GetSession(a.sid)
        self.sess = dbus.Interface(bus.get_object(BUS, path, follow_name_owner_changes=True),
                                   'org.freedesktop.login1.Session')
        bus.add_signal_receiver(self.on_pause, 'PauseDevice', 'org.freedesktop.login1.Session',
                                BUS, path)
        bus.add_signal_receiver(self.on_resume, 'ResumeDevice', 'org.freedesktop.login1.Session',
                                BUS, path)
        self.sess.TakeControl(False)
        self.emit('control')
        for key in (self.card, self.evdev):
            try:
                ufd, inactive = self.sess.TakeDevice(*key)
            except dbus.exceptions.DBusException as e:
                self.emit('take', key=key, error=e.get_dbus_name())
                continue
            self.set_fd(key, ufd.take())
            if inactive:
                self.paused.add(key)
            self.emit('take', key=key, inactive=bool(inactive),
                      master=is_master(self.fds[key]) if key == self.card else None,
                      reads=reads(self.fds[key]) if key == self.evdev else None)
        self.write_state()
        GLib.timeout_add(100, self.tick)

    def set_fd(self, key, fd):
        if key == self.evdev:
            fl = fcntl.fcntl(fd, fcntl.F_GETFL)
            fcntl.fcntl(fd, fcntl.F_SETFL, fl | os.O_NONBLOCK)
            self.dups[key] = os.dup(fd)
        self.fds[key] = fd

    def emit(self, ev, **kw):
        kw.update(ev=ev, t=round(time.monotonic(), 3))
        self.log.write(json.dumps(kw) + '\n')

    def on_pause(self, major, minor, kind):
        key = (int(major), int(minor))
        self.n['pause'] += 1
        self.paused.add(key)
        fd = self.fds.get(key)
        self.emit('pause', key=key, kind=str(kind),
                  master=is_master(fd) if key == self.card else None,
                  reads=reads(fd) if key == self.evdev else None,
                  dup=reads(self.dups.get(key)) if key == self.evdev else None)
        if kind != 'pause':
            return
        mode = self.a.acks
        if mode == 'ack':
            self.ack(key)
        elif mode.startswith('late='):
            GLib.timeout_add(int(mode[5:]), lambda: self.ack(key) and False)

    def ack(self, key):
        try:
            self.sess.PauseDeviceComplete(*key)
            self.emit('ack', key=key)
        except dbus.exceptions.DBusException as e:
            self.emit('ack', key=key, error=e.get_dbus_name())
        return False

    def on_resume(self, major, minor, ufd):
        key = (int(major), int(minor))
        self.n['resume'] += 1
        fd = ufd.take()
        old = self.fds.get(key)
        if key == self.evdev and old is not None and old != fd:
            os.close(old)
        self.set_fd(key, fd)
        self.paused.discard(key)
        self.emit('resume', key=key, acl=fresh_open(key),
                  master=is_master(fd) if key == self.card else None,
                  reads=reads(fd) if key == self.evdev else None)
        self.write_state()

    def write_state(self):
        st = {'sid': self.a.sid, 'pid': os.getpid(),
              'master': is_master(self.fds.get(self.card)),
              'evdev': reads(self.fds.get(self.evdev)),
              'dup': reads(self.dups.get(self.evdev)),
              'paused': sorted('%d:%d' % k for k in self.paused),
              'pauses': self.n['pause'], 'resumes': self.n['resume']}
        tmp = self.a.out + '.state.tmp'
        with open(tmp, 'w') as f:
            json.dump(st, f)
        os.rename(tmp, self.a.out + '.state')

    def tick(self):
        self.write_state()
        return True


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--sid', required=True)
    p.add_argument('--card', required=True)
    p.add_argument('--evdev', required=True)
    p.add_argument('--acks', default='ack')
    p.add_argument('--out', required=True)
    a = p.parse_args()
    DBusGMainLoop(set_as_default=True)
    try:
        Comp(a)
    except dbus.exceptions.DBusException as e:
        print('compositor: %s' % e, file=sys.stderr)
        sys.exit(2)
    GLib.MainLoop().run()


if __name__ == '__main__':
    main()
