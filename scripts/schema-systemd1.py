#!/usr/bin/env python3
import sys
import os
import signal
import time
import subprocess
import json
import re
import ctypes
import errno
import gc
import threading
import mmap
import struct
import resource
import select
import tempfile
import stat
import dbus
import dbus.service
import dbus.server
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

# Mimic a modern systemd version so tools don't feature-gate us out of basic
# service management. One-line change if a client tries unmapped 256-era APIs.
SYSTEMD_COMPAT_VERSION = "256"

# Absolute path: services get no PATH, and an absolute path avoids PATH-hijack
# for this root daemon. The RPM installs /usr/bin/schema-ctl; kickstart and
# hand-built boxes have /usr/local/bin/schema-ctl.
SCHEMA_CTL = next((p for p in ("/usr/bin/schema-ctl", "/usr/local/bin/schema-ctl")
                   if os.access(p, os.X_OK)), "/usr/bin/schema-ctl")

# PID 1's shm export (schema_shm.h): magic, then a seq it bumps after every
# change a reader can see. Reading it is what lets the 1 s tick skip spawning
# schema-ctl while nothing moved (#644: that spawn was ~4 wake-ups/s idle).
SHM_PATH = os.environ.get('SCHEMA_SHM_PATH', '/dev/shm/schema-init')
SHM_MAGIC = 0x53434d04
# A full poll at least this often whatever seq says: excise_reason and
# CanReload are not in shm, and a missed seq must not freeze the units forever.
# Known lag: an excise_reason change while the unit stays EXCISED (failure
# <-> bind) shows in ActiveState/Result only at that full poll.
FULL_POLL_S = 30.0


class ShmSeq:
    def __init__(self, path=None):
        self.path = path or SHM_PATH
        self.mm = None

    def _open(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_CLOEXEC)
        except OSError:
            return
        try:
            self.mm = mmap.mmap(fd, 8, prot=mmap.PROT_READ)
        except (OSError, ValueError):
            self.mm = None
        finally:
            os.close(fd)

    # None = no usable export: the caller polls as it always did.
    def read(self):
        for _ in range(2):
            if self.mm is None:
                self._open()
                if self.mm is None:
                    return None
            magic, seq = struct.unpack_from('<II', self.mm, 0)
            if magic == SHM_MAGIC:
                return seq
            # a PID 1 with another layout, or an export recreated under us
            self.mm.close()
            self.mm = None
        return None


# PID 1 FUTEX_WAKEs seq after each bump, so a thread can sleep on it and the
# loop need not tick each second. Until a wake is seen (a PID 1 that predates
# it never sends one) the thread re-reads seq each second, as the tick did.
SEQ_WAIT_S = FULL_POLL_S
SWEEP_S = 5          # the fd/conn sweeps when woken by events, not a 1 s tick
_FUTEX_WAIT = 0      # shared (not FUTEX_PRIVATE_FLAG): the waker is PID 1


class _Timespec(ctypes.Structure):
    _fields_ = [('tv_sec', ctypes.c_long), ('tv_nsec', ctypes.c_long)]


class SeqWaiter:
    def __init__(self, notify_fd, path=None):
        self.notify_fd = notify_fd
        libc = ctypes.CDLL(None, use_errno=True)
        libc.mmap.restype = ctypes.c_void_p
        libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int,
                              ctypes.c_int, ctypes.c_int, ctypes.c_long]
        libc.syscall.restype = ctypes.c_long
        # without argtypes ctypes passes ints as C int and cuts the address
        libc.syscall.argtypes = [ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.c_uint32,
                                 ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
        self.libc = libc
        self.nr = {'x86_64': 202, 'aarch64': 98, 'armv7l': 240, 'armv6l': 240}.get(os.uname().machine)
        if self.nr is None:
            raise OSError('no futex syscall number for ' + os.uname().machine)
        fd = os.open(path or SHM_PATH, os.O_RDONLY | os.O_CLOEXEC)
        try:
            addr = libc.mmap(None, 8, mmap.PROT_READ, mmap.MAP_SHARED, fd, 0)
        finally:
            os.close(fd)
        if addr in (None, ctypes.c_void_p(-1).value):
            raise OSError(ctypes.get_errno(), 'mmap shm')
        self.magic = ctypes.c_uint32.from_address(addr)
        self.seq = ctypes.c_uint32.from_address(addr + 4)
        self.seq_addr = addr + 4
        if self.magic.value != SHM_MAGIC:
            raise OSError('shm layout %#x' % self.magic.value)
        self.proven = False
        self.alive = False

    def _wait(self, val, secs):
        ts = _Timespec(int(secs), int((secs - int(secs)) * 1e9))
        r = self.libc.syscall(self.nr, self.seq_addr, _FUTEX_WAIT, val,
                              ctypes.addressof(ts), None, 0)
        return 0 if r == 0 else ctypes.get_errno()

    def _notify(self):
        try:
            os.write(self.notify_fd, b'.')
        except BlockingIOError:
            pass                    # a wake is already pending

    def run(self):
        seen = self.seq.value
        while self.magic.value == SHM_MAGIC:
            err = self._wait(seen, SEQ_WAIT_S if self.proven else 1.0)
            now = self.seq.value
            if now == seen:
                continue            # timeout, EINTR or a spurious wake
            if err == 0:
                self.proven = True
            elif err == errno.ETIMEDOUT:
                self.proven = False  # moved with no wake: PID 1 does not send them
            seen = now
            self._notify()
        self.alive = False
        self._notify()              # layout changed under us: the 1 s tick takes over

    def start(self):
        self.alive = True
        threading.Thread(target=self.run, name='seq-waiter', daemon=True).start()


# Unit names reach schema_ctl() from D-Bus callers (any local client on the
# system bus) and we run as root. schema-ctl's wire protocol is newline-
# delimited text, so an unvalidated name with a newline/space could smuggle a
# second root command into the control socket. Allow only safe chars and reject
# a leading '-'; this still permits real names like getty-tty2 / mount-efi.
_UNIT_RE = re.compile(r'^[A-Za-z0-9:_.@-]+$')

# returns PID 1's reply line ('' when it never answered)
def schema_ctl(action, name):
    if not name or name.startswith('-') or not _UNIT_RE.match(name):
        print(f"systemd1: refusing unsafe unit name {_q(name)}", file=sys.stderr)
        return ''
    try:
        r = subprocess.run([SCHEMA_CTL, action, name], capture_output=True, timeout=5, text=True)
        return r.stdout.strip()
    except Exception as e:
        print(f"systemd1: schema-ctl {action} {_q(name)} failed: {e}", file=sys.stderr)
        return ''

def _cannot_reload(reply):
    return 'cannot-reload' in reply or reply.startswith('ok: reload (')

MANAGE_UNITS = 'org.freedesktop.systemd1.manage-units'
RELOAD_DAEMON = 'org.freedesktop.systemd1.reload-daemon'
SET_ENVIRONMENT = 'org.freedesktop.systemd1.set-environment'
AUTHORITY = ('org.freedesktop.PolicyKit1', '/org/freedesktop/PolicyKit1/Authority',
             'org.freedesktop.PolicyKit1.Authority')
# A prompt waits on a person; the caller's own D-Bus timeout ends its wait first.
POLKIT_TIMEOUT_SEC = 300

UNIT_VERBS = {'StartUnit': 'start', 'StopUnit': 'stop', 'RestartUnit': 'restart',
              'TryRestartUnit': 'try-restart', 'ReloadUnit': 'reload',
              'ReloadOrRestartUnit': 'reload-or-restart',
              'ReloadOrTryRestartUnit': 'reload-or-try-restart'}

# Any local user can put a string in our log: escaped so it can't forge a line,
# bounded so it can't fill the disk.
def _q(value):
    text = ' '.join(map(str, value)) if isinstance(value, list) else str(value)
    return repr(text[:200])

# The stock bus policy lets any user send StartUnit and friends, because systemd
# checks polkit inside the daemon. So must we, or any local user can stop any
# service. Anything that goes wrong asking is a refusal.
def authorize(bus, sender, interactive, action, details, what, proceed, deny):
    # No sender: the 0600 private socket, root's by its file mode.
    if sender is None:
        proceed()
        return
    def refuse(uid, reason, name='AccessDenied'):
        print(f"systemd1: {what} uid={uid} -> denied ({reason})", flush=True)
        deny(dbus.exceptions.DBusException(
            f"Not authorized: {action}", name='org.freedesktop.DBus.Error.' + name))
    def ask_polkit(uid):
        uid = int(uid)
        if uid == 0:
            print(f"systemd1: {what} uid=0 -> allowed", flush=True)
            proceed()
            return
        def answered(result):
            if result[0]:
                print(f"systemd1: {what} uid={uid} -> allowed by polkit", flush=True)
                proceed()
            elif result[1] and not interactive:
                refuse(uid, 'needs authentication', 'InteractiveAuthorizationRequired')
            else:
                refuse(uid, 'polkit')
        subject = ('system-bus-name', {'name': dbus.String(sender, variant_level=1)})
        # Interactive only when the client asked: background callers must not
        # raise password dialogs on the desktop.
        bus.call_async(*AUTHORITY, 'CheckAuthorization', '(sa{sv})sa{ss}us',
                       (subject, action, details, 1 if interactive else 0, ''),
                       answered, lambda e: refuse(uid, f"polkit unavailable: {e.get_dbus_name()}"),
                       timeout=POLKIT_TIMEOUT_SEC)
    # Async: during a ReloadConfig dissolve the bus can stall for seconds, and a
    # blocking lookup would stall the bridge's only main loop with it.
    bus.call_async('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                   'GetConnectionUnixUser', 's', (sender,), ask_polkit,
                   lambda e: refuse('?', e.get_dbus_name()))


def escape_unit_name(name):
    # systemd's bus_label_escape: every byte outside [A-Za-z0-9] becomes _XX,
    # '_' included, and "" is "_". sd-bus clients (systemctl) build unit
    # paths this way themselves, so anything else misses them.
    if not name:
        return '_'
    return ''.join(chr(b) if chr(b).isascii() and chr(b).isalnum() else '_%02x' % b
                   for b in name.encode())

def unit_object_path(name):
    return '/org/freedesktop/systemd1/unit/' + escape_unit_name(name)

def unit_wants(name, dirs=None):
    # what systemd reads into Wants= from the .wants/ symlink dirs; dnf5
    # offline reboot checks system-update.target's for its service (#694)
    # the name can come from a caller-built fallback path: a unit name never
    # holds '/' or NUL nor starts with '.', so nothing else gets listed as root
    if not name or '/' in name or '\0' in name or name.startswith('.'):
        return []
    if dirs is None:
        dirs = os.environ.get('SCHEMA_UNIT_DIRS',
                              '/etc/systemd/system:/run/systemd/system:/usr/lib/systemd/system').split(':')
    wants = set()
    for d in dirs:
        try:
            wants.update(os.listdir(os.path.join(d, name + '.wants')))
        except OSError:
            pass
    return sorted(wants)

def unescape_unit_name(escaped):
    if escaped == '_':
        return ''
    out, i = bytearray(), 0
    while i < len(escaped):
        if escaped[i] == '_' and re.fullmatch('[0-9a-fA-F]{2}', escaped[i+1:i+3]):
            out.append(int(escaped[i+1:i+3], 16))
            i += 3
        else:
            out += escaped[i].encode()
            i += 1
    return out.decode(errors='replace')

def svc_name(unit):
    for suffix in ('.service', '.target', '.socket', '.timer', '.mount', '.path'):
        if unit.endswith(suffix):
            return unit[:-len(suffix)]
    return unit

CGROUP_ROOT = os.environ.get('SCHEMA_CGROUP_ROOT', '/sys/fs/cgroup')
_ATTACH_SUB_RE = re.compile(r'^/user\.slice/podman-[A-Za-z0-9_-]{1,64}\.scope$')
_ATTACH_MAX_PIDS = 4


class AttachRefused(Exception):
    def __init__(self, kind, why):
        super().__init__(why)
        self.kind = kind


def _owned_dir(path, uid):
    try:
        st = os.lstat(path)
    except OSError:
        raise AttachRefused('InvalidArgs', 'no such cgroup %s' % path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
        raise AttachRefused('AccessDenied', '%s is not a directory owned by %d' % (path, uid))


def attach_validate(caller_uid, unit, subcgroup, pids, cg_root=None):
    # Only what systemd --user asks PID 1 for on podman's behalf: a user's own
    # process into a podman scope inside that user's own delegated tree.
    cg_root = cg_root or CGROUP_ROOT
    if caller_uid == 0:
        raise AttachRefused('AccessDenied', 'root needs no attach')
    if unit != 'user@%d.service' % caller_uid:
        raise AttachRefused('AccessDenied', 'unit %s is not the caller\'s user@ unit' % unit)
    if not _ATTACH_SUB_RE.match(subcgroup):
        raise AttachRefused('InvalidArgs', 'subcgroup %r not allowed' % subcgroup)
    if not 1 <= len(pids) <= _ATTACH_MAX_PIDS:
        raise AttachRefused('InvalidArgs', '%d pids' % len(pids))
    user_svc = '%s/user.slice/user-%d.slice/%s' % (cg_root, caller_uid, unit)
    target = user_svc + subcgroup
    # lstat every component we own a claim on: a symlink anywhere below
    # user@ would let root write outside the user's tree.
    for path in (user_svc, user_svc + '/user.slice', target):
        _owned_dir(path, caller_uid)
    if os.path.commonpath([user_svc, os.path.realpath(target)]) != user_svc:
        raise AttachRefused('AccessDenied', '%s resolves outside %s' % (target, user_svc))
    return target


def _exited(fd):
    p = select.poll()
    p.register(fd, select.POLLIN)
    return bool(p.poll(0))


def _pid_uids(pid):
    with open('/proc/%d/status' % pid) as f:
        for line in f:
            if line.startswith('Uid:'):
                return tuple(int(x) for x in line.split()[1:5])
    return ()


def _pid_cgroup(pid):
    with open('/proc/%d/cgroup' % pid) as f:
        for line in f:
            if line.startswith('0::'):
                return line[3:].strip()
    return ''


def attach_pids(target, pids, caller_uid):
    for pid in pids:
        try:
            fd = os.pidfd_open(pid)
        except OSError:
            raise AttachRefused('InvalidArgs', 'pid %d is gone' % pid)
        try:
            try:
                uids = _pid_uids(pid)
            except OSError:
                raise AttachRefused('InvalidArgs', 'pid %d is gone' % pid)
            # All four (real, effective, saved, fs): a setuid helper is not the
            # user's to move. Gid is not checked -- cgroup access is uid-bound.
            if uids != (caller_uid,) * 4:
                raise AttachRefused('AccessDenied', 'pid %d is not wholly uid %d' % (pid, caller_uid))
            # Only out of the user's own sessions/tree: a system service that
            # merely runs as this uid stays under root's limits and kill.
            try:
                src = _pid_cgroup(pid)
            except OSError:
                raise AttachRefused('InvalidArgs', 'pid %d is gone' % pid)
            if not src.startswith('/user.slice/user-%d.slice/' % caller_uid):
                raise AttachRefused('AccessDenied', 'pid %d is in %s, not uid %d\'s slice' % (pid, src, caller_uid))
            # Not exited after the status read: the uids belonged to the
            # process fd holds, not to a recycled number.
            if _exited(fd):
                raise AttachRefused('InvalidArgs', 'pid %d exited during attach' % pid)
            try:
                with open(target + '/cgroup.procs', 'w') as f:
                    f.write('%d\n' % pid)
            except ProcessLookupError:
                raise AttachRefused('InvalidArgs', 'pid %d exited during attach' % pid)
            except OSError as e:
                raise AttachRefused('AccessDenied', 'write %s: %s' % (target, e))
            # Never "undo" by moving the number elsewhere: if it was recycled,
            # the new holder never lived in the old cgroup.
            if _exited(fd):
                raise AttachRefused('InvalidArgs', 'pid %d exited during attach' % pid)
        finally:
            os.close(fd)


def _reload_dbus(done, fail):
    # what dbus-broker's ExecReload= does; safe on every schema-dbus version and
    # on stock dbus-daemon, unlike SIGHUP, which kills a pre-reload broker.
    # Async: the dissolve can take seconds and a blocking call would stall every
    # other systemd1 caller; the caller's reply waits instead (async_callbacks).
    bus = dbus.SystemBus()
    bus.call_async('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                   'ReloadConfig', '', [], reply_handler=lambda *a: done(), error_handler=fail,
                   timeout=60)


def _is_bus_unit(name):
    return str(name) in ('dbus.service', 'dbus-broker.service', 'dbus-daemon.service')


# schema excise_reason -> systemd unit Result
EXCISE_RESULT = {
    'breaker': 'start-limit-hit',
    'start-timeout': 'timeout',
    'main-pid-timeout': 'timeout',
    'exit-code': 'exit-code',
    'signal': 'signal',
    'core-dump': 'core-dump',
    'readiness-lost': 'protocol',
    'no-cgroup': 'resources',
    'listen-fail': 'resources',
    'fuse': 'resources',
    'probe-failed': 'resources',
    'trigger-limit-hit': 'trigger-limit-hit',
    'bind': 'success',
}


def excise_result(status_dict):
    # a reason is a failure only while the unit sits excised
    if status_dict.get('state') != 'EXCISED':
        return 'success'
    # circuit_broken still counts: it survives a re-exec from a PID 1 that predates excise_reason
    if status_dict.get('circuit_broken'):
        return 'start-limit-hit'
    return EXCISE_RESULT.get(status_dict.get('excise_reason'), 'success')


def svc_files(path):
    """path, then its drop-ins in the order PID 1 applies them (svc_dropins.h)."""
    d, base = os.path.split(path)
    stem = base[:-4]
    dirs = []
    if '@' in stem and stem.split('@', 1)[1]:
        dirs.append(os.path.join(d, stem.split('@', 1)[0] + '@.svc.d'))
    dirs.append(path + '.d')
    out = [path]
    for dd in dirs:
        try:
            names = sorted(os.listdir(dd))
        except OSError:
            continue
        for n in names:
            p = os.path.join(dd, n)
            if not n.startswith('.') and len(n) > 5 and n.endswith('.conf') and os.path.isfile(p):
                out.append(p)
    return out


class UnknownUnitFallback(dbus.service.FallbackObject):
    """Answers Properties on unit paths we do not manage.

    systemctl builds the unit object path CLIENT-SIDE and calls
    Properties.Get on it directly -- it never asks GetUnit first. So for a
    unit schema-init does not run, there was no object at that path and
    dbus-python replied
        Method "Get" with signature "ss" ... doesn't exist
    which is what `systemctl is-active psacct` and NetworkManager's
    nm_dispatcher have been logging all along. Fixing GetUnit alone does not
    touch this path.

    A dbus.service.FallbackObject serves its whole subtree -- NOT
    Object(..., fallback=True), which is not a kwarg this dbus-python accepts
    and raises TypeError at construction. It covers
    /org/freedesktop/systemd1/unit EXCEPT the exact paths real units occupy;
    dbus-python prefers the more specific registration. Reports what
    systemd reports for a unit that is not loaded: LoadState=not-found,
    ActiveState=inactive. `systemctl is-active` then prints "inactive" and
    exits non-zero, which is a real answer instead of an error.
    """

    def __init__(self, bus):
        dbus.service.FallbackObject.__init__(
            self, bus, '/org/freedesktop/systemd1/unit')

    def _name_from_path(self, path):
        leaf = str(path).rsplit('/', 1)[-1]
        return unescape_unit_name(leaf) if leaf else 'unknown.service'

    def _props(self, path):
        name = self._name_from_path(path)
        return {
            'Id': dbus.String(name),
            'Names': dbus.Array([dbus.String(name)], signature='s'),
            'Description': dbus.String(name),
            'Wants': dbus.Array([dbus.String(w) for w in unit_wants(name)], signature='s'),
            'LoadState': dbus.String('not-found'),
            'ActiveState': dbus.String('inactive'),
            'SubState': dbus.String('dead'),
            'UnitFileState': dbus.String(''),
            'LoadError': dbus.Struct(
                (dbus.String('org.freedesktop.systemd1.NoSuchUnit'),
                 dbus.String('Unit %s not found.' % name)), signature='ss'),
            'Job': dbus.Struct((dbus.UInt32(0), dbus.ObjectPath('/')), signature='uo'),
            'CanStart': dbus.Boolean(False),
            'CanStop': dbus.Boolean(False),
            'CanReload': dbus.Boolean(False),
            'CanRestart': dbus.Boolean(False),
            'ActiveEnterTimestamp': dbus.UInt64(0),
            'MainPID': dbus.UInt32(0),
            'ExecMainPID': dbus.UInt32(0),
            'NRestarts': dbus.UInt32(0),
            'Result': dbus.String('success'),
            'Type': dbus.String('simple'),
        }

    @dbus.service.method('org.freedesktop.DBus.Properties', in_signature='ss',
                         out_signature='v', path_keyword='path')
    def Get(self, interface_name, property_name, path=None):
        props = self._props(path)
        if property_name not in props:
            raise dbus.exceptions.DBusException(
                'No such property: ' + str(property_name),
                name='org.freedesktop.DBus.Error.UnknownProperty')
        return props[property_name]

    @dbus.service.method('org.freedesktop.DBus.Properties', in_signature='s',
                         out_signature='a{sv}', path_keyword='path')
    def GetAll(self, interface_name, path=None):
        return self._props(path)


class Systemd1Unit(dbus.service.Object):
    def __init__(self, bus, name, status_dict, manager):
        self.name = name  # e.g., 'frigate.service'
        self.short_name = svc_name(name)
        self.escaped = escape_unit_name(name)
        self.path = f'/org/freedesktop/systemd1/unit/{self.escaped}'
        self.manager = manager
        
        dbus.service.Object.__init__(self, bus, self.path)
        
        self.update_state(status_dict)
        print(f"systemd1: Registered Unit {self.name} at {self.path}")

    def _read_can_reload(self):
        """exec_reload=, reload_signal= or reload=1 in the .svc opt a service
        into ReloadUnit; PID 1 runs the commands or sends the signal.

        Cached: this is read per unit and update_state runs on every poll.
        A service that does not handle SIGHUP dies on it, so reload is never
        assumed from the mere existence of a pid.
        """
        if hasattr(self, 'can_reload'):
            return self.can_reload
        if self.short_name == 'dbus':      # ReloadUnit routes it to ReloadConfig
            self.can_reload = True
            return True
        cmds, sig, old = False, False, False
        try:
            for path in svc_files('/etc/schema-init/services/%s.svc' % self.short_name):
                with open(path) as f:
                    for line in f:
                        k, _, v = line.strip().partition('=')
                        v = v.strip()
                        if k == 'exec_reload':
                            cmds = bool(v)
                        elif k == 'reload_signal':
                            sig = bool(v)
                            if not v:       # PID 1's clear drops reload=1's HUP too
                                old = False
                        elif k == 'reload':
                            old = v in ('1', 'yes')
        except OSError:
            pass
        self.can_reload = cmds or sig or old
        return self.can_reload

    def update_state(self, status_dict):
        prev_active = getattr(self, 'active_state', None)
        # PID 1's loaded config; the .svc on disk may say otherwise until the
        # unit is stopped. A PID 1 that predates the key leaves the file read.
        if 'can_reload' in status_dict and self.short_name != 'dbus':
            self.can_reload = bool(status_dict['can_reload'])
        else:
            self._read_can_reload()
        self.pid = status_dict.get('pid', 0)
        self.raw_state = status_dict.get('state', 'UNKNOWN')
        self.restarts = status_dict.get('restarts', 0)
        self.result = excise_result(status_dict)

        # State Mapping logic
        self.service_type = 'simple'
        if self.pid == 0 and self.raw_state in ('PERFECT', 'FUNDAMENTAL', 'SETTLED', 'FULL_TRUST'):
            self.active_state = 'active'
            self.sub_state = 'exited'
            self.service_type = 'oneshot'
        elif self.raw_state in ('PERFECT', 'FUNDAMENTAL', 'SETTLED', 'FULL_TRUST'):
            self.active_state = 'active'
            self.sub_state = 'running'
        elif self.raw_state in ('NEW_PROCESS', 'FRICTION', 'RECOVERY'):
            self.active_state = 'activating'
            self.sub_state = 'start'
        elif self.raw_state == 'DORMANT':
            self.active_state = 'activating'
            self.sub_state = 'auto-restart'
        elif self.raw_state == 'EXCISED':
            # held by bind=: stopped with its bound, as systemd's BindsTo= -- not failed
            if self.name in self.manager.recently_stopped or status_dict.get('excise_reason') == 'bind':
                self.active_state = 'inactive'
                self.sub_state = 'dead'
            else:
                self.active_state = 'failed'
                self.sub_state = 'failed'
        else:
            self.active_state = 'inactive'
            self.sub_state = 'dead'

        if self.active_state != 'inactive' and self.name in self.manager.recently_stopped:
            self.manager.recently_stopped.remove(self.name)

        # Basic metadata
        self.description = f"Schema service {self.short_name}"
        self.unit_file_state = 'enabled'

        # ActiveEnterTimestamp must reflect when the unit *entered* active, not
        # "now on every poll" — otherwise `systemctl status` always shows "1s ago".
        if self.active_state == 'active' and prev_active != 'active':
            self.active_enter_timestamp = int(time.time() * 1_000_000)
        elif not hasattr(self, 'active_enter_timestamp'):
            self.active_enter_timestamp = 0

    @dbus.service.method('org.freedesktop.DBus.Properties', in_signature='ss', out_signature='v')
    def Get(self, interface_name, property_name):
        props = self.GetAll(interface_name)
        if property_name not in props:
            raise dbus.exceptions.DBusException(
                'No such property: ' + str(property_name),
                name='org.freedesktop.DBus.Error.UnknownProperty')
        return props[property_name]

    def _unit_props(self):
        return {
            'Id': dbus.String(self.name),
            'Names': dbus.Array([dbus.String(self.name)], signature='s'),
            'Wants': dbus.Array([dbus.String(w) for w in unit_wants(self.name)], signature='s'),
            'Description': dbus.String(self.description),
            'LoadState': dbus.String('loaded'),
            'ActiveState': dbus.String(self.active_state),
            'SubState': dbus.String(self.sub_state),
            'UnitFileState': dbus.String(self.unit_file_state),
            'UnitFilePreset': dbus.String('enabled'),
            'FragmentPath': dbus.String(f'/etc/schema-init/services/{self.short_name}.svc'),
            'DropInPaths': dbus.Array(
                [dbus.String(p) for p in svc_files(f'/etc/schema-init/services/{self.short_name}.svc')[1:]],
                signature='s'),
            'ActiveEnterTimestamp': dbus.UInt64(self.active_enter_timestamp),
            'Job': dbus.Struct((dbus.UInt32(0), dbus.ObjectPath('/')), signature='uo'),
            'CanStart': dbus.Boolean(True),
            'CanStop': dbus.Boolean(True),
            'CanReload': dbus.Boolean(self.can_reload),
            'CanRestart': dbus.Boolean(True),
        }

    def _service_props(self):
        return {
            'Type': dbus.String(self.service_type),
            'MainPID': dbus.UInt32(self.pid),
            'ExecMainPID': dbus.UInt32(self.pid),
            'NRestarts': dbus.UInt32(self.restarts),
            'Result': dbus.String(self.result),
        }

    @dbus.service.method('org.freedesktop.DBus.Properties', in_signature='s', out_signature='a{sv}')
    def GetAll(self, interface_name):
        # systemctl/sd-bus calls GetAll("") to fetch every property across all
        # interfaces at once; an empty interface must return the union, or
        # status/show get nothing and systemctl aborts on the null Id.
        if interface_name == 'org.freedesktop.systemd1.Unit':
            return self._unit_props()
        if interface_name == 'org.freedesktop.systemd1.Service':
            return self._service_props()
        if not interface_name:
            props = self._unit_props()
            props.update(self._service_props())
            return props
        return {}

    @dbus.service.signal('org.freedesktop.DBus.Properties', signature='sa{sv}as')
    def PropertiesChanged(self, interface_name, changed_properties, invalidated_properties):
        pass

def _read_btime_usec():
    """CLOCK_REALTIME of monotonic-zero (boot) in usec, from /proc/stat btime."""
    try:
        with open('/proc/stat') as f:
            for line in f:
                if line.startswith('btime '):
                    return int(line.split()[1]) * 1_000_000
    except Exception:
        pass
    return 0


def _pid1_start_usec():
    """Monotonic usec at which PID 1 (schema-init) started — ~= userspace start."""
    try:
        with open('/proc/1/stat') as f:
            data = f.read()
        after = data[data.rindex(')') + 2:].split()  # skip pid + (comm)
        starttime_ticks = int(after[19])              # field 22 = starttime
        return int(starttime_ticks * 1_000_000 / os.sysconf('SC_CLK_TCK'))
    except Exception:
        return 0


def manager_boot_timestamps():
    """Best-effort systemd Manager boot-timing properties. schema-init has no
    firmware/loader/initrd handoff timing, so those are 0; kernel monotonic base
    is 0; userspace ~= PID1 start. Enough for clients (Ferrix, systemd-analyze)
    to render 'Startup finished in ...' instead of erroring on UnknownProperty."""
    btime = _read_btime_usec()
    usp = _pid1_start_usec()
    z = dbus.UInt64(0)
    return {
        'FirmwareTimestamp': z, 'FirmwareTimestampMonotonic': z,
        'LoaderTimestamp': z, 'LoaderTimestampMonotonic': z,
        'KernelTimestamp': dbus.UInt64(btime), 'KernelTimestampMonotonic': z,
        'InitRDTimestamp': z, 'InitRDTimestampMonotonic': z,
        'UserspaceTimestamp': dbus.UInt64(btime + usp),
        'UserspaceTimestampMonotonic': dbus.UInt64(usp),
        'FinishTimestamp': dbus.UInt64(btime + usp),
        'FinishTimestampMonotonic': dbus.UInt64(usp),
    }


class Systemd1Manager(dbus.service.Object):
    def __init__(self, bus):
        dbus.service.Object.__init__(self, bus, '/org/freedesktop/systemd1')
        self.bus = bus
        self.units = {}
        self.recently_stopped = set()
        self.next_job_id = 1
        self._last_poll = 0.0
        self._poll_cache_sec = 0.8
        self._shm = ShmSeq()
        self._seen_seq = None
        self._kick = None
        self._retry = False          # last status read failed: re-read at 1 s
        self._waiter = None
        self._tick_src = self._tick_ms = None
        self._main = False           # per-peer managers never tick; main() sets it
        self._priv_server = None
        # Overlay on PID 1's environment for SetEnvironment/UnsetEnvironment.
        # schema-init is the real spawner and we cannot mutate /proc/1/environ,
        # so this only affects what the Environment property reads back -- but
        # accepting the calls is what stops the UnknownMethod tracebacks.
        self.env_set = {}
        self.env_unset = set()
        self.poll_and_update()
        print("systemd1: Registered Manager at /org/freedesktop/systemd1")

    def poll_and_update(self, force=False):
        # Read-path D-Bus calls (GetUnit/ListUnits/...) each used to spawn a
        # schema-ctl subprocess. Under the session-bus relay, KDE/Ferrix poll
        # these ~10x/sec; the child pidfds outlived the call and the fd table
        # hit RLIMIT_NOFILE -> EMFILE -> libdbus busy-spin (100% CPU). Cache for
        # _poll_cache_sec, and spawn only when PID 1's seq moved; tick() sweeps
        # the lingering pidfds.
        now = time.monotonic()
        if not force and (now - self._last_poll) < self._poll_cache_sec:
            return True
        seq = self._shm.read()
        if (not force and seq is not None and seq == self._seen_seq
                and now - self._last_poll < FULL_POLL_S):
            return True
        self._last_poll = now
        # Read before the spawn: a change landing during it bumps seq again
        # and the next tick looks, instead of being lost.
        self._seen_seq = seq
        try:
            # Query schema-ctl status --json
            res = subprocess.run([SCHEMA_CTL, 'status', '--json'], capture_output=True, text=True, timeout=5)
            if res.returncode != 0:
                raise RuntimeError('schema-ctl status exited %d' % res.returncode)
            services_list = json.loads(res.stdout).get('services', [])
        except Exception as e:
            # Keep the units we have and look again next tick: seq will not
            # move for a failed read, and an empty list would drop every unit
            # (NoSuchUnit to every caller) until the next full poll.
            print(f"systemd1: Failed to poll status: {e}", file=sys.stderr)
            self._seen_seq = None
            self._retry = True
            self.arm_tick()
            return True
        self._retry = False

        current_names = set()
        for s in services_list:
            short_name = s.get('name')
            if not short_name:
                continue
            name = f"{short_name}.service"
            current_names.add(name)

            if name not in self.units:
                # New unit discovered
                unit_obj = Systemd1Unit(self.bus, name, s, self)
                self.units[name] = unit_obj
                self.UnitNew(name, dbus.ObjectPath(unit_obj.path))
            else:
                # Existing unit: update and detect state transitions
                unit = self.units[name]
                old_active = unit.active_state
                old_sub = unit.sub_state
                old_pid = unit.pid
                old_result = unit.result
                unit.update_state(s)
                
                # If properties changed, emit PropertiesChanged signal
                changed = {}
                if unit.active_state != old_active:
                    changed['ActiveState'] = dbus.String(unit.active_state)
                if unit.sub_state != old_sub:
                    changed['SubState'] = dbus.String(unit.sub_state)
                if unit.pid != old_pid:
                    changed['MainPID'] = dbus.UInt32(unit.pid)
                    changed['ExecMainPID'] = dbus.UInt32(unit.pid)
                
                if changed:
                    unit.PropertiesChanged('org.freedesktop.systemd1.Unit', changed, [])
                if unit.result != old_result:
                    unit.PropertiesChanged('org.freedesktop.systemd1.Service',
                                           {'Result': dbus.String(unit.result)}, [])

        # Clean up removed units
        for name in list(self.units.keys()):
            if name not in current_names:
                unit = self.units.pop(name)
                self.UnitRemoved(name, dbus.ObjectPath(unit.path))
                unit.remove_from_connection()

        return True

    # seq moved: poll now, or when the read-path cache lets us, so a change
    # landing inside _poll_cache_sec is not dropped
    def _on_seq(self, fd, cond):
        try:
            os.read(fd, 64)
        except BlockingIOError:
            pass
        if self._waiter is not None and not self._waiter.alive:
            self.arm_tick()
        wait = self._poll_cache_sec - (time.monotonic() - self._last_poll)
        if wait <= 0:
            self.poll_and_update()
        elif self._kick is None:
            self._kick = GLib.timeout_add(int(wait * 1000) + 1, self._kicked)
        return True

    def _kicked(self):
        self._kick = None
        self.poll_and_update()
        return False

    def tick(self):
        self._tick_src = None
        self.poll_and_update()
        # Every tick, spawn or not: action calls spawn schema-ctl too, and a
        # half-closed private peer busy-spins the loop until swept.
        self._reap_dead_pidfds()
        self._reap_dead_conns()
        gc.collect()
        self.arm_tick()
        return False

    # 1 s while there is something only a tick catches: a private peer that
    # may half-close (it spins the loop until swept), a failed read to retry,
    # no live seq waiter. Otherwise SWEEP_S.
    def arm_tick(self):
        if not self._main:
            return
        srv = self._priv_server
        fast = (self._waiter is None or not self._waiter.alive or self._retry
                or bool(srv is not None and srv.conn_mgrs))
        ms = 1000 if fast else SWEEP_S * 1000
        if self._tick_src is not None:
            if ms >= self._tick_ms:
                return
            GLib.source_remove(self._tick_src)
        self._tick_src, self._tick_ms = GLib.timeout_add(ms, self.tick), ms

    def _reap_dead_conns(self):
        # A private-socket peer that half-closes (data queued, write side gone)
        # never fires connection_removed, so its fd stays armed in the GLib main
        # loop -> readable-but-inert -> 100% busy-spin. WirePlumber's failed
        # logind-monitor attempts leave exactly these. Sweep them each poll.
        srv = self._priv_server
        if srv is None:
            return
        for cid, mgr in list((srv.conn_mgrs or {}).items()):
            conn = getattr(mgr, 'bus', None)
            try:
                alive = conn is not None and conn.get_is_connected()
            except Exception:
                alive = False
            if not alive:
                srv.connection_removed(conn)
                try:
                    conn.close()
                except Exception:
                    pass

    def _reap_dead_pidfds(self):
        # A library beneath the private-socket server opens a pidfd per spawned
        # schema-ctl child and never closes it; once the child exits the pidfd
        # lingers (Pid: -1) until the fd table fills -> EMFILE -> 100% busy-spin.
        # A pidfd to a dead, reaped process is inert, so closing it is safe. This
        # runs single-threaded in the GLib callback, so no fd is in flight.
        try:
            fds = os.listdir('/proc/self/fd')
        except OSError:
            return
        for name in fds:
            try:
                if os.readlink(f'/proc/self/fd/{name}') != 'anon_inode:[pidfd]':
                    continue
                with open(f'/proc/self/fdinfo/{name}') as fi:
                    info = fi.read()
            except OSError:
                continue
            if 'Pid:\t-1' in info:
                try:
                    os.close(int(name))
                except OSError:
                    pass

    # proceed may run after polkit answers, outside dbus-python's dispatch: an
    # exception it raises would otherwise leave the caller waiting for a reply.
    def _gated(self, message, action, proceed, error):
        def run():
            try:
                proceed()
            except Exception as e:
                error(e)
        member, args = message.get_member(), message.get_args_list()
        # schema_ctl strips the suffix: sshd, sshd.service and sshd.target all
        # reach sshd, so a polkit rule must see the one unit that will be acted on.
        details = {'unit': svc_name(str(args[0])) + '.service', 'verb': UNIT_VERBS[member]} \
            if member in UNIT_VERBS else {}
        what = f"{member}({', '.join(_q(a) for a in args)})"
        authorize(self.bus, message.get_sender(), message.get_allow_interactive_authorization(),
                  action, details, what, run, error)

    def _trigger_job_signals(self, unit_name):
        job_id = self.next_job_id
        self.next_job_id += 1
        job_path = dbus.ObjectPath(f'/org/freedesktop/systemd1/job/{job_id}')
        
        self.JobNew(dbus.UInt32(job_id), job_path, unit_name)
        # Force a poll update immediately to propagate states
        self.poll_and_update()
        self.JobRemoved(dbus.UInt32(job_id), job_path, unit_name, "done")
        return job_path

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='s', out_signature='s')
    def GetUnitFileState(self, name):
        self.poll_and_update()
        if name in self.units:
            return self.units[name].unit_file_state
        return "disabled"

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='s', out_signature='o')
    def GetUnit(self, name):
        self.poll_and_update()
        if name in self.units:
            return dbus.ObjectPath(self.units[name].path)
        # Real logind raises NoSuchUnit here. Handing back a synthesised path
        # for a unit we do not manage was actively worse than an error: no
        # D-Bus object is registered there, so the caller's very next
        # Properties.Get lands on nothing and dbus-python answers
        #   Method "Get" with signature "ss" ... doesn't exist
        # which reads like a broken shim rather than "no such unit". That is
        # exactly what `systemctl is-active psacct` and NetworkManager's
        # nm_dispatcher were hitting.
        raise dbus.exceptions.DBusException(
            "Unit %s not loaded." % name,
            name='org.freedesktop.systemd1.NoSuchUnit')

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='s', out_signature='o')
    def LoadUnit(self, name):
        # systemd's LoadUnit answers for any name (a missing one loads as
        # not-found), unlike GetUnit; the fallback object serves its path
        self.poll_and_update()
        if name in self.units:
            return dbus.ObjectPath(self.units[name].path)
        return dbus.ObjectPath(unit_object_path(name))

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='', out_signature='a(ssssssouso)')
    def ListUnits(self):
        self.poll_and_update()
        result = []
        for name, unit in self.units.items():
            result.append(dbus.Struct((
                dbus.String(name),
                dbus.String(unit.description),
                dbus.String('loaded'),
                dbus.String(unit.active_state),
                dbus.String(unit.sub_state),
                dbus.String(''),
                dbus.ObjectPath(unit.path),
                dbus.UInt32(0),
                dbus.String(''),
                dbus.ObjectPath('/')
            ), signature='ssssssouso'))
        return result

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='as', out_signature='a(ssssssouso)')
    def ListUnitsFiltered(self, states):
        units = self.ListUnits()
        if not states:
            return units
        return [u for u in units if u[3] in states]

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='as', out_signature='a(ssssssouso)')
    def ListUnitsByNames(self, names):
        want = {str(n) for n in names} | {svc_name(str(n)) for n in names}
        return [u for u in self.ListUnits() if u[0] in want]

    # Compat stubs: management verbs systemctl/KDE may issue that this shim does
    # not faithfully back (schema-init owns unit lifecycle, not systemd). They
    # return correctly-shaped replies so a caller sees a no-op, not a crash.
    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='', out_signature='')
    def ResetFailed(self):
        print("systemd1: ResetFailed (no-op; schema-init auto-recovers)")

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='s', out_signature='')
    def ResetFailedUnit(self, name):
        print(f"systemd1: ResetFailedUnit({_q(name)}) (no-op)")

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='ssi', out_signature='')
    def KillUnit(self, name, whom, sig):
        print(f"systemd1: KillUnit({_q(name)}, {_q(whom)}, {sig}) (no-op)")

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='', out_signature='s')
    def GetDefaultTarget(self):
        return dbus.String('graphical.target')

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='', out_signature='a(ss)')
    def ListUnitFiles(self):
        self.poll_and_update()
        return [dbus.Struct((dbus.String(name), dbus.String('enabled')), signature='ss')
                for name in self.units]

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='asb', out_signature='a(sss)')
    def UnmaskUnitFiles(self, names, runtime):
        print(f"systemd1: UnmaskUnitFiles({_q(list(names))})")
        return []

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='asbb', out_signature='ba(sss)')
    def PresetUnitFiles(self, names, runtime, force):
        print(f"systemd1: PresetUnitFiles({_q(list(names))})")
        return dbus.Boolean(True), []

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='', out_signature='a(usssoo)')
    def ListJobs(self):
        return []

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='u', out_signature='')
    def CancelJob(self, job_id):
        print(f"systemd1: CancelJob({job_id}) (no-op)")

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='ss', out_signature='o',
                         message_keyword='message', async_callbacks=('reply', 'error'))
    def StartUnit(self, name, mode, message=None, reply=None, error=None):
        def run():
            print(f"systemd1: StartUnit({_q(name)}, {_q(mode)})")
            schema_ctl('start', svc_name(str(name)))
            reply(self._trigger_job_signals(str(name)))
        self._gated(message, MANAGE_UNITS, run, error)

    @dbus.service.method('org.freedesktop.systemd1.Manager',
                         in_signature='ssa(sv)a(sa(sv))', out_signature='o')
    def StartTransientUnit(self, name, mode, properties, aux):
        # KDE/Plasma launches every desktop app as a transient app-*.scope,
        # adopting an already-forked child PID. schema-init has no cgroup scope
        # manager, so we don't build a real scope -- we just acknowledge the job
        # (JobNew + JobRemoved=done) so the launcher releases its waiting child
        # and the app actually starts. Without this every menu/krunner launch
        # (Konsole, Ghostty, Helium) dies on UnknownMethod.
        name = str(name)
        print(f"systemd1: StartTransientUnit({_q(name)}, {_q(mode)}) [ack; no real scope]")
        job_id = self.next_job_id
        self.next_job_id += 1
        job_path = dbus.ObjectPath(f'/org/freedesktop/systemd1/job/{job_id}')
        self.JobNew(dbus.UInt32(job_id), job_path, name)
        self.JobRemoved(dbus.UInt32(job_id), job_path, name, "done")
        return job_path

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='ssau',
                         out_signature='', sender_keyword='sender')
    def AttachProcessesToUnit(self, unit, subcgroup, pids, sender=None):
        unit, subcgroup, pids = str(unit), str(subcgroup), [int(p) for p in pids]
        uid = int(self.bus.get_unix_user(sender))
        try:
            attach_pids(attach_validate(uid, unit, subcgroup, pids), pids, uid)
        except AttachRefused as e:
            print(f"systemd1: AttachProcessesToUnit({_q(unit)}, {_q(subcgroup)}, {pids}) uid={uid} -> refused: {_q(e)}", flush=True)
            raise dbus.exceptions.DBusException(str(e), name='org.freedesktop.DBus.Error.' + e.kind)
        print(f"systemd1: AttachProcessesToUnit({_q(unit)}, {_q(subcgroup)}, {pids}) uid={uid} -> ok", flush=True)

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='ss', out_signature='o',
                         message_keyword='message', async_callbacks=('reply', 'error'))
    def StopUnit(self, name, mode, message=None, reply=None, error=None):
        def run():
            print(f"systemd1: StopUnit({_q(name)}, {_q(mode)})")
            self.recently_stopped.add(str(name))
            schema_ctl('stop', svc_name(str(name)))
            # Stopping an already-failed unit moves nothing in shm, but it
            # re-maps to inactive here: the next tick must re-read.
            self._seen_seq = None
            reply(self._trigger_job_signals(str(name)))
        self._gated(message, MANAGE_UNITS, run, error)

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='ss', out_signature='o',
                         message_keyword='message', async_callbacks=('reply', 'error'))
    def RestartUnit(self, name, mode, message=None, reply=None, error=None):
        def run():
            print(f"systemd1: RestartUnit({_q(name)}, {_q(mode)})")
            schema_ctl('restart', svc_name(str(name)))
            reply(self._trigger_job_signals(str(name)))
        self._gated(message, MANAGE_UNITS, run, error)

    def _is_active(self, name):
        u = self.units.get(name)
        return bool(u and u.active_state in ('active', 'activating'))

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='ss', out_signature='o',
                         message_keyword='message', async_callbacks=('reply', 'error'))
    def TryRestartUnit(self, name, mode, message=None, reply=None, error=None):
        def run():
            print(f"systemd1: TryRestartUnit({_q(name)}, {_q(mode)})")
            self.poll_and_update()
            if self._is_active(str(name)):
                schema_ctl('restart', svc_name(str(name)))
            reply(self._trigger_job_signals(str(name)))
        self._gated(message, MANAGE_UNITS, run, error)

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='ss', out_signature='o',
                         message_keyword='message', async_callbacks=('reply', 'error'))
    def ReloadUnit(self, name, mode, message=None, reply=None, error=None):
        """schema-ctl reload: the unit's exec_reload= commands, or its
        reload_signal= (reload=1 is SIGHUP) sent to the supervised pid.

        logrotate's postrotate hooks call this: rsyslog reopens its files on
        SIGHUP. NOT a restart, and never assumed: a service that doesn't
        handle the signal would die, so a unit without one of the keys is
        refused, as systemd refuses a unit without ExecReload=.
        """
        self._gated(message, MANAGE_UNITS, lambda: self._reload_unit(name, mode, reply, error), error)

    def _reload_unit(self, name, mode, reply, error):
        name = str(name)
        print(f"systemd1: ReloadUnit({_q(name)}, {_q(mode)})")
        if _is_bus_unit(name):
            _reload_dbus(lambda: reply(self._trigger_job_signals(name)), error)
            return
        self.poll_and_update(force=True)     # can_reload as PID 1 holds it now
        unit = self.units.get(name)
        if unit is None:
            raise dbus.exceptions.DBusException(
                "Unit %s not loaded." % name,
                name='org.freedesktop.systemd1.NoSuchUnit')
        if not unit.can_reload:
            raise dbus.exceptions.DBusException(
                "Unit %s does not support reload; give its .svc exec_reload= "
                "or reload_signal=." % name,
                name='org.freedesktop.systemd1.NoSuchUnit')
        if not unit.pid:
            raise dbus.exceptions.DBusException(
                "Unit %s is not running." % name,
                name='org.freedesktop.systemd1.NoSuchUnit')
        out = schema_ctl('reload', svc_name(name))
        if _cannot_reload(out) or not out.startswith('ok:'):
            raise dbus.exceptions.DBusException(
                "Could not reload %s: %s" % (name, out or 'no reply from PID 1'),
                name='org.freedesktop.systemd1.NoSuchUnit')
        reply(self._trigger_job_signals(name))

    # restart only when PID 1 can't reload it (no key, or a PID 1 older than
    # `reload <svc>`, which re-read its config instead); like the systemctl
    # shim, never on "already reloading" or other errors
    def _reload_or_restart(self, name):
        self.poll_and_update(force=True)     # can_reload as PID 1 holds it now
        unit = self.units.get(name)
        if unit is not None and unit.can_reload and unit.pid:
            out = schema_ctl('reload', svc_name(name))
            if not _cannot_reload(out):
                return
        schema_ctl('restart', svc_name(name))

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='ss', out_signature='o',
                         message_keyword='message', async_callbacks=('reply', 'error'))
    def ReloadOrRestartUnit(self, name, mode, message=None, reply=None, error=None):
        def run():
            print(f"systemd1: ReloadOrRestartUnit({_q(name)}, {_q(mode)})")
            if _is_bus_unit(name):
                _reload_dbus(lambda: reply(self._trigger_job_signals(str(name))), error)
                return
            self._reload_or_restart(str(name))
            reply(self._trigger_job_signals(str(name)))
        self._gated(message, MANAGE_UNITS, run, error)

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='ss', out_signature='o',
                         message_keyword='message', async_callbacks=('reply', 'error'))
    def ReloadOrTryRestartUnit(self, name, mode, message=None, reply=None, error=None):
        def run():
            print(f"systemd1: ReloadOrTryRestartUnit({_q(name)}, {_q(mode)})")
            if _is_bus_unit(name):
                _reload_dbus(lambda: reply(self._trigger_job_signals(str(name))), error)
                return
            self.poll_and_update()
            if self._is_active(str(name)):
                self._reload_or_restart(str(name))
            reply(self._trigger_job_signals(str(name)))
        self._gated(message, MANAGE_UNITS, run, error)

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='', out_signature='ao')
    def EnqueueMarkedJobs(self):
        print("systemd1: EnqueueMarkedJobs (no marker tracking; returning empty)")
        return dbus.Array([], signature='o')

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='', out_signature='')
    def Reexecute(self):
        print("systemd1: Reexecute (no-op; schema-init is PID 1, not systemd)")

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='sba(sv)', out_signature='')
    def SetUnitProperties(self, name, runtime, properties):
        print(f"systemd1: SetUnitProperties({_q(name)}) (no-op)")

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='asbb', out_signature='ba(sss)')
    def EnableUnitFiles(self, names, runtime, force):
        print(f"systemd1: EnableUnitFiles({_q(list(names))})")
        return dbus.Boolean(True), []

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='asb', out_signature='a(sss)')
    def DisableUnitFiles(self, names, runtime):
        print(f"systemd1: DisableUnitFiles({_q(list(names))})")
        return []

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='asbb', out_signature='a(sss)')
    def MaskUnitFiles(self, names, runtime, force):
        print(f"systemd1: MaskUnitFiles({_q(list(names))})")
        return []

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='', out_signature='')
    def Subscribe(self):
        pass

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='', out_signature='')
    def Unsubscribe(self):
        pass

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='', out_signature='',
                         message_keyword='message', async_callbacks=('reply', 'error'))
    def Reload(self, message=None, reply=None, error=None):
        def run():
            print("systemd1: Reload requested")
            try:
                subprocess.run([SCHEMA_CTL, 'reload'], capture_output=True, timeout=5)
            except Exception as e:
                print(f"systemd1: schema-ctl reload failed: {e}", file=sys.stderr)
            reply()
        self._gated(message, RELOAD_DAEMON, run, error)

    def _env_apply(self, unset, assignments):
        for n in unset:
            k = str(n).split('=', 1)[0]
            self.env_set.pop(k, None)
            self.env_unset.add(k)
        for a in assignments:
            if '=' not in a:
                continue
            k, v = str(a).split('=', 1)
            self.env_set[k] = v
            self.env_unset.discard(k)
        print(f"systemd1: environment unset={_q(list(unset))} set={_q(list(assignments))}")

    def _gated_env(self, message, unset, assignments, reply, error):
        def run():
            self._env_apply(unset, assignments)
            reply()
        self._gated(message, SET_ENVIRONMENT, run, error)

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='as', out_signature='',
                         message_keyword='message', async_callbacks=('reply', 'error'))
    def SetEnvironment(self, assignments, message=None, reply=None, error=None):
        self._gated_env(message, [], assignments, reply, error)

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='as', out_signature='',
                         message_keyword='message', async_callbacks=('reply', 'error'))
    def UnsetEnvironment(self, names, message=None, reply=None, error=None):
        self._gated_env(message, names, [], reply, error)

    @dbus.service.method('org.freedesktop.systemd1.Manager', in_signature='asas', out_signature='',
                         message_keyword='message', async_callbacks=('reply', 'error'))
    def UnsetAndSetEnvironment(self, unset, assignments, message=None, reply=None, error=None):
        self._gated_env(message, unset, assignments, reply, error)

    def _effective_environment(self):
        base = {}
        try:
            with open('/proc/1/environ', 'rb') as f:
                raw = f.read()
            for p in raw.split(b'\x00'):
                if not p:
                    continue
                s = p.decode('utf-8', 'replace')
                if '=' in s:
                    k, v = s.split('=', 1)
                    base[k] = v
        except Exception:
            pass
        for k in self.env_unset:
            base.pop(k, None)
        base.update(self.env_set)
        return dbus.Array([dbus.String(f"{k}={v}") for k, v in base.items()],
                          signature='s')

    @dbus.service.method('org.freedesktop.DBus.Properties', in_signature='ss', out_signature='v')
    def Get(self, interface_name, property_name):
        props = self.GetAll(interface_name)
        if property_name not in props:
            raise dbus.exceptions.DBusException(
                'No such property: ' + str(property_name),
                name='org.freedesktop.DBus.Error.UnknownProperty')
        return props[property_name]

    @dbus.service.method('org.freedesktop.DBus.Properties', in_signature='s', out_signature='a{sv}')
    def GetAll(self, interface_name):
        # As on units, GetAll("") must return the Manager's properties too.
        if interface_name == 'org.freedesktop.systemd1.Manager' or not interface_name:
            props = {
                'Version': dbus.String(SYSTEMD_COMPAT_VERSION),
                'SystemState': dbus.String('running'),
                # Keep Features empty: don't advertise PAM/SELINUX/etc. we don't
                # back, so clients don't try APIs we deliberately don't implement.
                'Features': dbus.String(''),
                'Architecture': dbus.String('x86-64'),
                'Environment': self._effective_environment(),
            }
            props.update(manager_boot_timestamps())
            return props
        return {}

    # Signals
    @dbus.service.signal('org.freedesktop.systemd1.Manager', signature='so')
    def UnitNew(self, unit_id, unit_path):
        pass

    @dbus.service.signal('org.freedesktop.systemd1.Manager', signature='so')
    def UnitRemoved(self, unit_id, unit_path):
        pass

    @dbus.service.signal('org.freedesktop.systemd1.Manager', signature='uos')
    def JobNew(self, job_id, job_path, unit_id):
        pass

    @dbus.service.signal('org.freedesktop.systemd1.Manager', signature='uoss')
    def JobRemoved(self, job_id, job_path, unit_id, result):
        pass

PRIVATE_SOCKET_PATH = '/run/systemd/private'

class PrivateSocketServer(dbus.server.Server):
    conn_mgrs = None
    on_peer = None

    def connection_added(self, conn):
        if self.conn_mgrs is None:
            self.conn_mgrs = {}
        try:
            conn.set_exit_on_disconnect(False)
        except Exception:
            pass
        self.conn_mgrs[id(conn)] = Systemd1Manager(conn)
        if self.on_peer:
            self.on_peer()

    def connection_removed(self, conn):
        m = (self.conn_mgrs or {}).pop(id(conn), None)
        if m is not None:
            try:
                m.remove_from_connection()
            except Exception:
                pass

def _bind_private_socket(path):
    # dbus binds the listening socket at mode 0777 regardless of umask, and a
    # narrowing chmod only runs afterward; a local user who connect()s in that
    # window is served as root, because a private-peer call has sender=None,
    # which authorize() trusts. So bind inside a 0700 throwaway dir where
    # non-root can't reach it, narrow it to 0600, then rename it onto the real
    # path. The rename is atomic and the listening inode is unaffected, so
    # clients reach the final path while /run/systemd's own mode is never
    # touched -- no abnormal exit in the window can corrupt a shared directory.
    sockdir = os.path.dirname(path) or '/'
    os.makedirs(sockdir, exist_ok=True)
    staging = tempfile.mkdtemp(prefix='.private-', dir=sockdir)
    os.chmod(staging, 0o700)
    tmp = os.path.join(staging, 'sock')
    try:
        server = PrivateSocketServer('unix:path=' + tmp)
        os.chmod(tmp, 0o600)
        os.rename(tmp, path)   # atomic; replaces any stale socket at path
        return server
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    finally:
        try:
            os.rmdir(staging)
        except OSError:
            pass


def main():
    DBusGMainLoop(set_as_default=True)

    # Runtime priority floor: even if a client wedges a connection into a busy
    # loop, nice 19 keeps it from stealing PipeWire's timeslice (audio xruns).
    try:
        os.nice(19)
    except Exception as e:
        print(f"systemd1: could not lower priority: {e}", file=sys.stderr)

    # Insurance against fd exhaustion (pidfd leak under heavy polling): lift the
    # soft NOFILE limit toward the hard cap so a transient leak can't pin the
    # process in an EMFILE busy-spin before the GC pass reclaims handles.
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (min(65536, hard), hard))
    except Exception as e:
        print(f"systemd1: could not raise NOFILE limit: {e}", file=sys.stderr)

    try:
        bus = dbus.SystemBus()
    except Exception as e:
        print(f"systemd1: Failed to connect to System Bus: {e}", file=sys.stderr)
        sys.exit(1)

    manager = Systemd1Manager(bus)
    manager._main = True
    # Registered AFTER the manager so real units, which register at exact
    # paths, keep winning the dispatch; this only catches what is left.
    unknown_units = UnknownUnitFallback(bus)

    try:
        bus.request_name('org.freedesktop.systemd1', dbus.bus.NAME_FLAG_REPLACE_EXISTING)
        print("systemd1: Successfully acquired 'org.freedesktop.systemd1' name")
    except Exception as e:
        print(f"systemd1: Failed to acquire name 'org.freedesktop.systemd1': {e}", file=sys.stderr)
        sys.exit(1)

    try:
        manager._priv_server = _bind_private_socket(PRIVATE_SOCKET_PATH)
        print(f"systemd1: serving root private socket at {PRIVATE_SOCKET_PATH}")
    except Exception as e:
        print(f"systemd1: failed to start private socket: {e}", file=sys.stderr)

    loop = GLib.MainLoop()

    # The tick spawns schema-ctl only when PID 1's seq moved (or FULL_POLL_S).
    # With a seq waiter it only sweeps, every SWEEP_S; without one it is the
    # 1 s poll it always was.
    rfd, wfd = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        waiter = SeqWaiter(wfd)
        # the watch before the thread: a failure here must not leave a thread
        # writing into a closed (soon reused) fd
        GLib.io_add_watch(rfd, GLib.PRIORITY_DEFAULT, GLib.IO_IN, manager._on_seq)
        waiter.start()
        manager._waiter = waiter
        print("systemd1: waiting on PID 1's shm seq")
    except (OSError, AttributeError) as e:
        os.close(rfd)
        os.close(wfd)
        print(f"systemd1: no seq waiter ({e}); 1 s poll", file=sys.stderr)
    if manager._priv_server is not None:
        manager._priv_server.on_peer = manager.arm_tick
    manager.arm_tick()

    def shutdown_handler(sig, frame):
        print(f"systemd1: Received signal {sig}, shutting down...")
        try:
            os.unlink(PRIVATE_SOCKET_PATH)
        except OSError:
            pass
        loop.quit()

    signal.signal(signal.SIGINT, shutdown_handler)
    signal.signal(signal.SIGTERM, shutdown_handler)

    loop.run()

if __name__ == '__main__':
    main()
