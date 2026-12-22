#!/usr/bin/env python3
import sys
import os
import fcntl
import struct
import termios
import shlex
import signal
import time
import threading
import json
import re
import stat
import subprocess
import dbus
import dbus.service
import dbus.lowlevel
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib
try:
    from gi.repository import GLibUnix
    unix_signal_add = GLibUnix.signal_add
except ImportError:
    unix_signal_add = GLib.unix_signal_add
import socket
import pwd
import glob
import errno
import collections

def read_file_line(path):
    try:
        with open(path, 'r') as f:
            return f.read().strip()
    except Exception:
        return ""

def get_os_release_val(key):
    try:
        with open('/etc/os-release', 'r') as f:
            for line in f:
                if line.startswith(key + '='):
                    val = line.split('=', 1)[1].strip()
                    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                        val = val[1:-1]
                    return val
    except Exception:
        pass
    return ""

def _valid_hostname(name):
    if len(name) > 64:
        return False
    return all(c.isalnum() or c in '-._' for c in name)

def _update_machine_info(key, value):
    if value and any(c in value for c in '\r\n\0'):
        raise dbus.exceptions.DBusException(
            'Invalid value', name='org.freedesktop.DBus.Error.InvalidArgs')
    lines = []
    try:
        with open('/etc/machine-info', 'r') as f:
            lines = [l for l in f if not l.startswith(key + '=')]
    except FileNotFoundError:
        pass
    if value:
        lines.append('%s=%s\n' % (key, value))
    tmp = '/etc/machine-info.new'
    with open(tmp, 'w') as f:
        f.writelines(lines)
    os.replace(tmp, '/etc/machine-info')

def get_active_uid():
    # SECURITY: resolve the active-session uid ONLY from root-created
    # /run/user/<uid> entries. Do NOT derive it from /proc/<pid>/environ
    # (e.g. XDG_VTNR mapped to the active VT) — environ is forgeable by the
    # process owner, so a low-pid unprivileged daemon could forge the active VT
    # number and make this return ITS uid, defeating caller_authorized() and
    # granting PowerOff/Reboot/TakeDevice. (/dev/ttyN is root-owned under
    # schema-init, so the device-owner signal is unavailable too.) min() gives a
    # deterministic pick from the trusted set; true foreground-session selection
    # on a multi-user box is a follow-up that must use a trusted seat source.
    # See docs/reviews/logind_authz_gate_review.md.
    #
    # A lingering user gets a /run/user entry with no login behind it, so a
    # uid that owns a (root-written) session file wins, and a lingering uid
    # without one never counts.
    try:
        uids = {int(d) for d in os.listdir(RUN_USER_DIR) if d.isdigit() and int(d) >= 1000}
        with_session = uids & {r.uid for r in scan_session_files().values()
                               if not r.synthesised}
        uids = with_session or (uids - linger_uids())
        if uids:
            return min(uids)
    except Exception:
        pass
    return 1000


# The uid allowed to drive the console (power, devices, /etc), or None.
# Not get_active_uid(): that one must name *some* uid for runtime dirs and
# ACLs, so it guesses 1000 at the login screen and min() with two users, and
# any uid-1000 process then passed the gate with nobody logged in. Here the
# root-written session files decide: the local session on the VT the kernel
# says is in front, else the one active local session, else nobody.
_run_user_authz_hinted = False


def authz_uid():
    files = [r for r in scan_session_files().values() if not r.synthesised and r.data.get('UID')]
    # a dead leader's session loses the console now, not at the next reconcile
    recs = [r for r in files if not r.remote and r.state != 'closing' and r.leader_alive()]
    if not files:
        # No session files (a legacy login script that registers none). Strict
        # by default: a lingering user's background jobs keep /run/user/<uid>
        # alive with nobody at the console. RUN_USER_AUTHZ_FLAG opts back in
        # to trusting the sole uid there; two stay ambiguous and closed, since
        # subtracting lingerers would hand the console to an ssh login.
        if not os.path.exists(RUN_USER_AUTHZ_FLAG):
            global _run_user_authz_hinted
            if not _run_user_authz_hinted:
                _run_user_authz_hinted = True
                print("login1-stub: no session files; console requests are denied. "
                      f"To trust the sole /run/user uid, create {RUN_USER_AUTHZ_FLAG}",
                      file=sys.stderr)
            return None
        try:
            uids = {int(d) for d in os.listdir(RUN_USER_DIR) if d.isdigit() and int(d) >= 1000}
        except OSError:
            return None
        return uids.pop() if len(uids) == 1 else None
    vt = vtnr_from_tty(read_file_line(ACTIVE_VT_PATH) or '')
    if vt:
        on_vt = {r.uid for r in recs if r.vtnr == vt}
        if len(on_vt) == 1:
            return on_vt.pop()
    active = {r.uid for r in recs if r.active}
    return active.pop() if len(active) == 1 else None


def get_username_for_uid(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except Exception:
        return "root"

def get_gid_for_uid(uid):
    try:
        return pwd.getpwuid(uid).pw_gid
    except Exception:
        return uid

def caller_uid(connection, sender):
    """uid of the D-Bus caller, or None if it can't be determined."""
    if sender is None:
        return None
    try:
        return int(connection.get_unix_user(sender))
    except Exception:
        return None

def caller_authorized(connection, sender, owner=None):
    """Ownership gate real logind/ConsoleKit enforce via session/seat membership.

    Without it, ANY bus client can TakeDevice() an input-device fd (a
    keylogger) or power off the box via login1 PowerOff/Reboot or ConsoleKit
    Restart/Stop. We allow root (covers the root-run X server / greeter) and
    the active local session's uid (the user's session), and deny everyone
    else — e.g. a compromised low-privilege daemon.
    """
    uid = caller_uid(connection, sender)
    if uid is None:
        return False
    # owner: a session's own root-written uid; its compositor may run its
    # session from the background VT, as with real logind
    return uid == 0 or (owner is not None and uid == owner) or uid == authz_uid()

def own_extra_names(connect, uid):
    """Serve hostname1/timedate1/locale1/ConsoleKit, each on its own connection.

    A bus policy send_destination rule matches any name the receiving connection
    owns. Those four ship `allow send_destination=<name>` for everyone, so on
    login1's connection they opened every login1 method to any uid, past
    login1.conf's deny and member whitelist. Their own connections keep each
    name's policy to itself, as systemd's separate daemons do.
    """
    held = []
    for name, make in (
            ('org.freedesktop.hostname1', lambda b: [Hostname1(b)]),
            ('org.freedesktop.timedate1', lambda b: [Timedate1(b)]),
            ('org.freedesktop.locale1', lambda b: [Locale1(b)]),
            ('org.freedesktop.ConsoleKit', lambda b: [ConsoleKitSession(b, uid), ConsoleKitManager(b)])):
        try:
            bus = connect()
            held += make(bus)
            bus.request_name(name, dbus.bus.NAME_FLAG_REPLACE_EXISTING)
            print("login1-stub: Successfully acquired '%s' name" % name)
        except Exception as e:
            print("login1-stub: Failed to acquire name '%s': %s" % (name, e), file=sys.stderr)
    return held


def authz_check(connection, sender, what, owner=None):
    """Gate a mutator the stock bus policy leaves open to any local caller.

    hostname1/timedate1/locale1 ship `allow send_destination` for everyone
    because real systemd checks polkit inside the daemon; we do not, so without
    this any uid rewrites /etc or unlocks the screen. Root and the active
    session's own user pass (matching PowerOff/TakeDevice); everyone else, and
    any unresolved sender, is refused. Fail-closed before any side effect.
    """
    uid = caller_uid(connection, sender)
    if uid == 0 or (uid is not None and (uid == owner or uid == authz_uid())):
        return
    print("login1-stub: DENY %s from uid=%s" % (what, uid), file=sys.stderr)
    raise dbus.exceptions.DBusException(
        "Not authorized: " + what, name='org.freedesktop.DBus.Error.AccessDenied')


def get_timezone():
    try:
        target = os.readlink('/etc/localtime')
        if 'zoneinfo/' in target:
            return target.split('zoneinfo/', 1)[1]
    except OSError:
        pass
    return read_file_line('/etc/timezone') or 'UTC'

def get_session_type():
    """Detect wayland vs x11 at runtime instead of hardcoding per distro —
    a Wayland socket in the active user's runtime dir means a Wayland session.
    This is what made the KDE and Cinnamon copies diverge."""
    try:
        rundir = '/run/user/%d' % get_active_uid()
        for name in os.listdir(rundir):
            if name.startswith('wayland-'):
                return 'wayland'
    except OSError:
        pass
    return 'x11'

_COMPOSITORS = ('kwin_wayland', 'cinnamon', 'gnome-shell', 'Xorg', 'plasmashell')

def get_session_leader():
    """(pid, comm) of the session leader, or (0, '').

    Found as getsid() of a live compositor owned by the active uid — on a real
    login that resolves to the display-manager session process (sddm-logged
    here), which is exactly what logind calls Leader. Deliberately NOT read from
    /proc/<pid>/environ: see the note in get_active_uid(). Worst case a caller
    gets Leader=0, which is what it already got before this existed."""
    uid = get_active_uid()
    for entry in os.listdir('/proc'):
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            if os.stat('/proc/%d' % pid).st_uid != uid:
                continue
            if read_file_line('/proc/%d/comm' % pid) not in _COMPOSITORS:
                continue
            sid = os.getsid(pid)
            return sid, (read_file_line('/proc/%d/comm' % sid) or '')
        except (OSError, ProcessLookupError):
            continue
    return 0, ''

def get_desktop_name():
    # Runtime-detected for the same reason get_session_type() is: hardcoding it
    # is what made the KDE and Cinnamon copies of this file diverge.
    for entry in os.listdir('/proc'):
        if not entry.isdigit():
            continue
        comm = read_file_line('/proc/%s/comm' % entry)
        if comm == 'kwin_wayland' or comm == 'plasmashell':
            return 'KDE'
        if comm == 'cinnamon':
            return 'X-Cinnamon'
        if comm == 'gnome-shell':
            return 'GNOME'
    return ''

def proc_start_usec(pid):
    """(realtime, monotonic) session start in usec, from /proc/<pid>/stat field
    22. That field is already ticks-since-boot, so it IS the monotonic stamp;
    adding /proc/stat btime converts it to realtime. loginctl needs both — with
    TimestampMonotonic=0 it prints the session duration as '(null)'."""
    try:
        with open('/proc/%d/stat' % pid) as f:
            fields = f.read().rsplit(') ', 1)[1].split()
        ticks = int(fields[19])
        hz = os.sysconf('SC_CLK_TCK')
        monotonic = int(ticks / hz * 1000000)
        with open('/proc/stat') as f:
            for line in f:
                if line.startswith('btime '):
                    btime = int(line.split()[1])
                    return int(btime * 1000000) + monotonic, monotonic
    except (OSError, IndexError, ValueError):
        pass
    return 0, 0

def proc_starttime_ticks(pid):
    """Field 22 of /proc/<pid>/stat: process start time in clock ticks since
    boot. Unique to a process incarnation, so it distinguishes a live leader
    from a recycled pid. Returns None if the stat cannot be read. comm (field
    2) may contain spaces/parens, so split on the last ') '."""
    try:
        with open('/proc/%d/stat' % pid) as f:
            return int(f.read().rsplit(') ', 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None

def svc_name(unit):
    for suffix in ('.service', '.target', '.socket', '.timer', '.mount', '.path'):
        if unit.endswith(suffix):
            return unit[:-len(suffix)]
    return unit

def schema_ctl(action, name):
    try:
        subprocess.run(['schema-ctl', action, name], capture_output=True, timeout=5)
    except Exception as e:
        print(f"systemd1-stub: schema-ctl {action} {name} failed: {e}", file=sys.stderr)

# --- VT / session-device handoff -------------------------------------------
# A compositor that TakeDevice()s the DRM node becomes DRM master and owns the
# scanout. If nothing tells it the console went away, it keeps master forever
# and ctrl-alt-F<n> switches the VT in the kernel with no visible effect. That
# is exactly what schema-init shipped with. We watch the active VT, emit
# PauseDevice/ResumeDevice, and drop/reacquire DRM master ourselves the way
# systemd-logind's session_device_stop()/start() do.
ACTIVE_VT_PATH = os.environ.get('SCHEMA_LOGIND_ACTIVE_VT', '/sys/class/tty/tty0/active')
VT_POLL_MS = 250
DRM_MAJOR = 226
VT_ACTIVATE = 0x5606
VT_GETMODE = 0x5601
VT_SETMODE = 0x5602
VT_RELDISP = 0x5605
VT_AUTO = 0
VT_PROCESS = 1
VT_ACKACQ = 2
VT_RELEASE_ACK_MS = 500
KDSETMODE = 0x4B3A
KD_TEXT = 0
DRM_IOCTL_SET_MASTER = 0x641E
DRM_IOCTL_DROP_MASTER = 0x641F
# master-only ioctl: EACCES = not master, EINVAL (magic 0) = master (libdrm drmIsMaster)
# DRM_IOCTL_MODE_ATOMIC is DRM_MASTER-gated: a TEST_ONLY commit of nothing has
# no effect, and the gate's EACCES is the one reliable "not master" answer.
# AUTH_MAGIC is not: on 6.19 it succeeds on a fd that isn't master.
DRM_IOCTL_MODE_ATOMIC = 0xC03864BC
DRM_MODE_ATOMIC_TEST_ONLY = 0x0100
EVIOCREVOKE = 0x40044591
INPUT_MAJOR = 13
SESSION_IFACE = 'org.freedesktop.login1.Session'
SEAT_IFACE = 'org.freedesktop.login1.Seat'
MANAGER_IFACE = 'org.freedesktop.login1.Manager'
# Overridable for the same reason SCHEMA_LOGIND_ACTIVE_VT is: a test must be
# able to point the bridge at a temp tree. This one matters more than the VT
# path — the registry writes the seat/user files and sweeps stale session
# files, so a test run against the real /run/systemd would edit live state.
_RUN_SYSTEMD = os.environ.get('SCHEMA_LOGIND_RUN_DIR', '/run/systemd')
SESSIONS_DIR = _RUN_SYSTEMD + '/sessions'
SEATS_DIR = _RUN_SYSTEMD + '/seats'
USERS_DIR = _RUN_SYSTEMD + '/users'
# localed backing files, systemd-compatible paths so KDE/GNOME panels and
# desktop tooling read/write the same locations. Overridable for tests, same
# reason as SCHEMA_LOGIND_RUN_DIR.
_ETC = os.environ.get('SCHEMA_LOGIND_ETC', '/etc')
LOCALE_CONF = _ETC + '/locale.conf'
VCONSOLE_CONF = _ETC + '/vconsole.conf'
KBD_MODEL_MAP = '/usr/share/systemd/kbd-model-map'
KEYMAP_DIRS = ('/usr/lib/kbd/keymaps', '/usr/share/kbd/keymaps', '/usr/share/keymaps')
X11_KEYMAP_CONF = _ETC + '/X11/xorg.conf.d/00-keyboard.conf'
# Same override, same reason: CreateSession() creates session scope cgroups and
# ReleaseSession() rmdirs them, so a test must be able to aim that at a temp
# tree rather than the real hierarchy.
CGROUP_ROOT = os.environ.get('SCHEMA_CGROUP_ROOT', '/sys/fs/cgroup')
# The id the stub served when it could only serve one session. Still used as
# the synthesised id when /run/systemd/sessions/ is empty, which is what a
# login script that predates id allocation leaves behind.
LEGACY_SESSION_ID = '31'
SESSION_REGISTER = os.environ.get(
    'SCHEMA_SESSION_REGISTER',
    os.path.join(os.path.dirname(os.path.abspath(__file__)), 'schema-session-register'))
SESSION_UNREGISTER = os.environ.get(
    'SCHEMA_SESSION_UNREGISTER',
    os.path.join(os.path.dirname(os.path.abspath(__file__)), 'schema-session-unregister'))
# uaccess re-scan: coldplug tags and ACLs devices before any user is active, so
# a device present at boot is only granted to whoever was active then (nobody).
# Real systemd's logind (logind-acl.c devnode_acl_all) re-applies the ACL when a
# seat's active session changes; schema-udev only tags at device-add, so logind
# owns the login-time re-application. Both dirs are overridable so a test can aim
# the scan at a temp tree instead of the live /dev and udev database.
UDEV_DATA_DIR = os.environ.get('SCHEMA_LOGIND_UDEV_DATA', '/run/udev/data')
DEV_DIR = os.environ.get('SCHEMA_LOGIND_DEV_DIR', '/dev')
_UDEV_DB_RE = re.compile(r'([cb])(\d+):(\d+)')
# A node setfacl failed on is retried, but no sooner than this: derive runs on
# every sync (up to 50/s under events, 4 Hz in legacy) and a persistent failure
# must not become a setfacl spawn loop.
UACCESS_RETRY_S = 5.0
UACCESS_ENUM_GAP_S = 0.25  # udev-DB enumeration at most this often (the old tick)

# --- per-user supervisor (schema-user) --------------------------------------
# Overridable for the same reason as the dirs above: a test aims these at a
# temp tree and a shell stand-in instead of the live box.
LINGER_DIR = os.environ.get('SCHEMA_LINGER_DIR', '/var/lib/systemd/linger')
# The only uid CreateSession answers: pam_systemd's, i.e. root. Overridable so
# the integration test can drive it as itself on a throwaway bus.
PAM_UID = int(os.environ.get('SCHEMA_LOGIND_PAM_UID', '0'))
SCHEMA_USER_BIN = os.environ.get('SCHEMA_USER_BIN', '/usr/bin/schema-user')
USER_KILLSWITCH = os.environ.get('SCHEMA_USER_KILLSWITCH',
                                 '/etc/schema-init/user-supervisor.disabled')
KERNEL_CMDLINE = os.environ.get('SCHEMA_LOGIND_CMDLINE', '/proc/cmdline')
RUN_USER_DIR = os.environ.get('SCHEMA_LOGIND_RUN_USER', '/run/user')
# Opt-in: with no session files at all, trust the sole /run/user uid (see authz_uid)
RUN_USER_AUTHZ_FLAG = os.environ.get('SCHEMA_LOGIND_RUN_USER_AUTHZ',
                                     '/etc/schema-init/logind-run-user-authz')
USER_LOG_DIR = os.environ.get('SCHEMA_USER_LOG_DIR', '/var/log/schema-init')
_USER_SVC_RE = re.compile(r'/user@(\d+)\.service/')


def user_service_cgroup(uid):
    return '%s/user.slice/user-%d.slice/user@%d.service' % (CGROUP_ROOT, uid, uid)


def delegate_user_cgroup(uid):
    path = user_service_cgroup(uid)
    try:
        pw = pwd.getpwuid(uid)
        os.makedirs(path, exist_ok=True)
        with open(CGROUP_ROOT + '/cgroup.subtree_control') as f:
            ctls = f.read().split()
        # A controller is only available in user@ if every ancestor enables
        # it for its children; schema-user enables its own level itself.
        for d in (CGROUP_ROOT + '/user.slice',
                  '%s/user.slice/user-%d.slice' % (CGROUP_ROOT, uid)):
            for c in ctls:
                try:
                    with open(d + '/cgroup.subtree_control', 'w') as f:
                        f.write('+' + c)
                except OSError:
                    pass
        for p in ('', '/cgroup.procs', '/cgroup.subtree_control', '/cgroup.threads'):
            os.chown(path + p, uid, pw.pw_gid)
    except (OSError, KeyError) as e:
        print(f"login1-stub: schema-user uid={uid}: cgroup delegation failed: {e}",
              file=sys.stderr)
        return None
    return path


def remove_user_cgroup(uid):
    path = user_service_cgroup(uid)
    for root, _dirs, _files in os.walk(path, topdown=False):
        try:
            os.rmdir(root)
        except OSError:
            pass


def kill_user_cgroup(uid):
    try:
        with open(user_service_cgroup(uid) + '/cgroup.kill', 'w') as f:
            f.write('1')
    except OSError as e:
        if e.errno != errno.ENOENT:
            print(f"login1-stub: schema-user uid={uid} cgroup.kill: {e}",
                  file=sys.stderr)


def user_cgroup_pids(uid):
    pids = set()
    for d, _, _ in os.walk(user_service_cgroup(uid)):
        try:
            with open(d + '/cgroup.procs') as f:
                pids.update(int(p) for p in f.read().split())
        except (OSError, ValueError):
            pass
    return pids


def user_cgroup_populated(uid):
    try:
        with open(user_service_cgroup(uid) + '/cgroup.events') as f:
            return 'populated 1' in f.read().splitlines()
    except OSError:
        return False


def ensure_runtime_dir(uid):
    runtime_dir = f'{RUN_USER_DIR}/{uid}'
    try:
        os.makedirs(runtime_dir, exist_ok=True)
        if os.geteuid() == 0:
            os.chmod(runtime_dir, 0o700)
            os.chown(runtime_dir, uid, -1)
    except OSError as e:
        print(f"login1-stub: {runtime_dir}: {e}", file=sys.stderr)
    return runtime_dir


def spawn_user_supervisor(uid, delegated=True):
    pw = pwd.getpwuid(uid)
    os.makedirs(USER_LOG_DIR, exist_ok=True)
    env = {
        'HOME': pw.pw_dir, 'USER': pw.pw_name, 'LOGNAME': pw.pw_name,
        'SHELL': pw.pw_shell or '/bin/sh', 'PATH': '/usr/local/bin:/usr/bin:/bin',
        'XDG_RUNTIME_DIR': f'{RUN_USER_DIR}/{uid}',
    }
    # Moving a process between cgroups needs write access to the common
    # ancestor's cgroup.procs, which the user never has: the shell moves
    # itself while still root, and only then becomes the user.
    # With no delegated cgroup $1 is empty and it runs where it is, without
    # per-service cgroups, rather than failing every start.
    move = '{ [ -z "$1" ] || echo $$ > "$1"; } && { cd "$5" || cd /; } && '
    if os.geteuid() == 0:
        script = move + 'exec setpriv --reuid="$2" --regid="$3" --init-groups -- "$4"'
    else:
        script = move + 'exec "$4"'
    argv = ['/bin/sh', '-c', script, 'sh',
            user_service_cgroup(uid) + '/cgroup.procs' if delegated else '',
            str(uid), str(pw.pw_gid),
            SCHEMA_USER_BIN, pw.pw_dir]
    log = os.path.join(USER_LOG_DIR, 'schema-user-%d.log' % uid)
    # posix_spawn, not subprocess: a Popen object reaps behind our back, and
    # the tick's own waitpid is what tells a crash from a stop.
    return os.posix_spawn('/bin/sh', argv, env, setsid=True, file_actions=[
        (os.POSIX_SPAWN_OPEN, 0, '/dev/null', os.O_RDONLY, 0),
        (os.POSIX_SPAWN_OPEN, 1, log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640),
        (os.POSIX_SPAWN_DUP2, 1, 2),
    ])


def _is_schema_user(pid):
    try:
        exe = os.readlink('/proc/%d/exe' % pid)
    except OSError:
        exe = ''
    if exe.removesuffix(' (deleted)') == SCHEMA_USER_BIN:
        return True
    try:
        with open('/proc/%d/cmdline' % pid, 'rb') as f:
            argv = f.read().decode(errors='replace').split('\0')
    except OSError:
        return False
    return SCHEMA_USER_BIN in argv[:2]


def find_user_supervisors():
    found = {}
    pattern = CGROUP_ROOT + '/user.slice/user-*.slice/user@*.service'
    for procs in glob.glob(pattern + '/init.scope/cgroup.procs') + \
            glob.glob(pattern + '/cgroup.procs'):
        m = _USER_SVC_RE.search(procs)
        if not m:
            continue
        uid = int(m.group(1))
        try:
            with open(procs) as f:
                pids = [int(p) for p in f.read().split()]
        except (OSError, ValueError):
            continue
        for pid in pids:
            if uid not in found and _is_schema_user(pid):
                found[uid] = pid
    return found


def user_supervisor_disabled():
    if os.path.exists(USER_KILLSWITCH):
        return True
    try:
        with open(KERNEL_CMDLINE) as f:
            return 'schema.user=0' in f.read().split()
    except OSError:
        return False


def linger_uids():
    try:
        names = os.listdir(LINGER_DIR)
    except OSError:
        return set()
    uids = set()
    for name in names:
        try:
            uids.add(pwd.getpwnam(name).pw_uid)
        except KeyError:
            pass
    return uids


def set_linger(uid, enable):
    try:
        name = pwd.getpwuid(uid).pw_name
    except KeyError:
        raise ValueError('no such user: %d' % uid)
    path = os.path.join(LINGER_DIR, name)
    if enable:
        os.makedirs(LINGER_DIR, mode=0o755, exist_ok=True)
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o644))
    else:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


# The uid SetUserLinger may act on for this caller, or None.
def linger_allowed(caller, target, session_uids):
    if caller is None:
        return None
    # UID_INVALID is systemd's "the caller", what a bare `loginctl enable-linger` sends.
    if target == 0xFFFFFFFF:
        target = caller
    if target == 0:
        return None
    if caller == 0 or (caller == target and target in session_uids):
        return target
    return None


def _rebase_devname(devname):
    """An absolute E:DEVNAME (/dev/...) resolved under DEV_DIR for test trees."""
    if devname.startswith('/dev/'):
        return os.path.join(DEV_DIR, devname[len('/dev/'):])
    return os.path.join(DEV_DIR, devname.lstrip('/'))


def _dev_rdev_map():
    """(is_block, major, minor) -> real device-node path under DEV_DIR."""
    m = {}
    for dp, _dirs, files in os.walk(DEV_DIR):
        for n in files:
            p = os.path.join(dp, n)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISCHR(st.st_mode) or stat.S_ISBLK(st.st_mode):
                key = (stat.S_ISBLK(st.st_mode),
                       os.major(st.st_rdev), os.minor(st.st_rdev))
                m.setdefault(key, p)
    return m


def uaccess_seat_nodes(seat_id='seat0'):
    """/dev nodes tagged uaccess that belong to `seat_id`, per the udev db.

    A record belongs to the seat when its E:ID_SEAT equals seat_id, or it has no
    ID_SEAT and seat_id is seat0 (the udev/systemd default). Nodes are resolved
    by N:/E:DEVNAME when present, else by major:minor -> st_rdev — real records
    on this fleet carry neither name field, so the rdev map is the live path.
    """
    try:
        entries = os.listdir(UDEV_DATA_DIR)
    except OSError:
        return []
    rdev = None
    out = []
    for name in entries:
        mm = _UDEV_DB_RE.fullmatch(name)
        if not mm:
            continue
        try:
            body = open(os.path.join(UDEV_DATA_DIR, name)).read().splitlines()
        except OSError:
            continue
        if not any(ln == 'Q:uaccess' or ln == 'G:uaccess' for ln in body):
            continue
        id_seat = 'seat0'
        path = None
        for ln in body:
            if ln.startswith('E:ID_SEAT='):
                id_seat = ln[len('E:ID_SEAT='):] or 'seat0'
            elif ln.startswith('E:DEVNAME='):
                path = _rebase_devname(ln[len('E:DEVNAME='):])
            elif ln.startswith('N:'):
                path = os.path.join(DEV_DIR, ln[2:])
        if id_seat != seat_id:
            continue
        if path is None:
            if rdev is None:
                rdev = _dev_rdev_map()
            path = rdev.get((mm.group(1) == 'b',
                             int(mm.group(2)), int(mm.group(3))))
        if path and os.path.exists(path):
            out.append(path)
    return out


ACL_STEP_BUDGET_S = 1.0
ACL_CHUNK = 64      # nodes per setfacl call, far under ARG_MAX


def _setfacl(args, deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        return False
    try:
        return subprocess.run(['setfacl'] + args, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=left).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# Does `node`'s access ACL have an entry for `uid`? None when it can't be read:
# callers treat that as "may have one" and fail closed.
def acl_has_uid(node, uid):
    try:
        raw = os.getxattr(node, 'system.posix_acl_access')
    except OSError as e:
        return False if e.errno == errno.ENODATA else None
    for off in range(4, len(raw) - 7, 8):
        tag, _perm, ident = struct.unpack_from('<HHI', raw, off)
        if tag == 0x02 and ident == uid:        # ACL_USER
            return True
    return False


# One ACL step = one absolute deadline: every subprocess gets only what's left,
# so a hung or slow setfacl can't hold a VT switch past the budget. A failed
# batch falls back to per-node calls to name exactly the nodes that failed;
# whatever the budget doesn't reach counts as failed.
def setfacl_batch(op, uid, nodes, deadline):
    spec = ['-m', 'u:%d:rw' % uid] if op == 'grant' else ['-x', 'u:%d' % uid]
    failed = []
    for i in range(0, len(nodes), ACL_CHUNK):
        chunk = nodes[i:i + ACL_CHUNK]
        if _setfacl(spec + chunk, deadline):
            continue
        for n in chunk:
            if not _setfacl(spec + [n], deadline):
                failed.append(n)
    return failed


FAST_RETRY_MS = 100
FAST_RETRY_WINDOW_S = 5.0


# Does any process of `uid` (None: of anyone) hold an open fd on char device `key`? Only asked
# for an evdev obligation that lost its fd across a re-exec, which should not
# happen at all, so the /proc walk never runs on a healthy box.
_KCMP_NR = {'x86_64': 312, 'aarch64': 272, 'armv7l': 378, 'armv6l': 378}.get(os.uname().machine)
_KCMP_FILE = 0


def _kcmp_file(pid1, fd1, pid2, fd2):
    """True/False: same open file description; None: can't tell."""
    if _KCMP_NR is None:
        return None
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    r = libc.syscall(_KCMP_NR, pid1, pid2, _KCMP_FILE, fd1, fd2)
    return None if r < 0 else r == 0


# Does any fd but `fd` itself refer to the same drm open file? kcmp() answers
# for every driver (virtio-gpu has no drm-client-id in fdinfo). Unknown counts
# as held: fail closed.
def drm_file_held_elsewhere(fd):
    try:
        want = os.fstat(fd).st_rdev
    except OSError:
        return True
    me = os.getpid()
    for pid in os.listdir('/proc'):
        if not pid.isdigit():
            continue
        try:
            fds = os.listdir(f'/proc/{pid}/fd')
        except OSError:
            continue
        for f in fds:
            if int(pid) == me and int(f) == fd:
                continue
            try:
                if os.stat(f'/proc/{pid}/fd/{f}').st_rdev != want:
                    continue
            except OSError:
                continue
            same = _kcmp_file(me, fd, int(pid), int(f))
            if same is None or same:
                return True
    return False


# Kernel evidence that no file holds master on the card: a fresh open becomes
# master only when none does (drm_master_open). Ours is let go at once.
def drm_master_free(key):
    fd, _ = open_device(*key)
    if fd is None:
        return False
    try:
        free = drm_is_master(fd) is True
        if free:
            drm_drop_master(fd)
        return free
    finally:
        os.close(fd)


def rdev_held_by_uid(uid, key):
    want = os.makedev(*key)
    for pid in os.listdir('/proc'):
        if not pid.isdigit():
            continue
        try:
            if uid is not None and os.stat('/proc/' + pid).st_uid != uid:
                continue
            fds = os.listdir('/proc/%s/fd' % pid)
        except OSError:
            continue
        for fd in fds:
            try:
                st = os.stat('/proc/%s/fd/%s' % (pid, fd))
            except OSError:
                continue
            if stat.S_ISCHR(st.st_mode) and st.st_rdev == want:
                return True
    return False


class Obligations:
    """A seat's security obligations and its pending work.

    Obligations (a revoke that did not land) are kept until verified
    resolved, across generations, session end and re-exec: never dropped to
    make progress. Pending work (a grant, SET_MASTER, reopen or resume still
    owed to the incoming session) is bound to the generation that wanted it
    and dropped as soon as ownership moves on."""

    def __init__(self):
        self._acl = set()       # (uid, node)
        self._evdev = {}        # (sid, key) -> [fd we own and must revoke, or None (lost)]
        self._evdev_uid = {}    # (sid, key) -> uid of the session whose client held it
        # (sid, key) -> [our own dup of each drm file DROP_MASTER failed on, or
        # None: lost]. Owned, so the session ending or closing its copy can't
        # discard the evidence the obligation needs.
        self._master = {}
        self._master_uid = {}
        self._work = []         # {'gen', 'kind', 'sid', 'target'}

    def add_acl_revoke(self, uid, node):
        self._acl.add((uid, node))

    def resolve_acl_revoke(self, uid, node):
        self._acl.discard((uid, node))

    def acl_revokes(self):
        return set(self._acl)

    # The obligation takes ownership of the fd: the session forgets it (its
    # device becomes None) so a retake or session end can't close it before
    # the revoke lands.
    # One entry per client: closing an earlier unrevoked fd is not a revoke
    # while the compositor still holds its dup.
    def add_evdev_revoke(self, sid, key, fd, uid=None):
        k = (sid, tuple(key))
        self._evdev_uid[k] = uid
        fds = self._evdev.setdefault(k, [])
        if fd is None or fd not in fds:
            fds.append(fd)

    def add_drop_master(self, sid, key, fd=None, uid=None):
        k = (sid, tuple(key))
        held = self._master.setdefault(k, [])
        self._master_uid[k] = uid
        if fd is None:
            if not held:
                held.append(None)
            return
        me = os.getpid()
        if any(f is not None and _kcmp_file(me, f, me, fd) for f in held):
            return
        try:
            own = os.dup(fd)
            os.set_inheritable(own, False)
        except OSError:
            own = None
        if own is not None or None not in held:
            held.append(own)

    def _drop_master_entry(self, k):
        for own in self._master.pop(k, ()):
            if own is not None:
                try:
                    os.close(own)
                except OSError:
                    pass
        self._master_uid.pop(k, None)

    def resolve_master_for(self, sid, keep=()):
        for k in [k for k in self._master if k[0] == sid and k[1] not in keep]:
            self._drop_master_entry(k)

    def add_work(self, gen, kind, sid, target):
        self._work.append({'gen': gen, 'kind': kind, 'sid': sid, 'target': target})

    def drop_stale_work(self, gen):
        self._work = [w for w in self._work if w['gen'] >= gen]

    def drop_work_for(self, sid):
        self._work = [w for w in self._work if w['sid'] != sid]

    def work(self):
        return list(self._work)

    def security(self):
        out = [{'kind': 'acl_revoke', 'uid': u, 'node': n} for u, n in sorted(self._acl)]
        out += [{'kind': 'evdev_revoke', 'sid': sid, 'key': list(k), 'fd': fd,
                 'uid': self._evdev_uid.get((sid, k))}
                for (sid, k), fds in sorted(self._evdev.items()) for fd in fds]
        out += [{'kind': 'drop_master', 'sid': sid, 'key': list(k), 'fd': fd,
                 'uid': self._master_uid.get((sid, k))}
                for (sid, k), fds in sorted(self._master.items()) for fd in fds]
        return out

    def conflicts_device(self, sid, uid, key, node):
        key = tuple(key)
        if any(u != uid and n == node for u, n in self._acl):
            return True
        if any(s != sid and k == key for s, k in self._evdev):
            return True
        return any(s != sid and k == key for s, k in self._master)

    def empty(self):
        return not (self._acl or self._evdev or self._master)

    def retry(self, lookup, auth):
        """Retry every security obligation once; `lookup(sid)` is the live
        session or None. Returns True while anything is left."""
        by_uid = {}
        for u, n in list(self._acl):
            if not os.path.exists(n):
                self._acl.discard((u, n))
            else:
                by_uid.setdefault(u, []).append(n)
        if by_uid:
            deadline = time.monotonic() + ACL_STEP_BUDGET_S
            for u, nodes in by_uid.items():
                bad = set(setfacl_batch('revoke', u, sorted(nodes), deadline))
                for n in nodes:
                    if n not in bad or acl_has_uid(n, u) is False:
                        self._acl.discard((u, n))
                        if auth is not None:
                            auth.granted.get(u, set()).discard(n)
        for (sid, key), fds in list(self._evdev.items()):
            uid = self._evdev_uid.get((sid, key))
            left = []
            for fd in fds:
                if fd is None:
                    # Lost across a re-exec: nothing left to revoke with. Fail
                    # closed: it stands while any process of that uid (or, uid
                    # unknown, anyone) still has the device open.
                    if lookup(sid) is not None or rdev_held_by_uid(uid, key):
                        left.append(fd)
                elif evdev_revoke(fd).ok:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                else:
                    left.append(fd)
            if left:
                self._evdev[(sid, key)] = left
            else:
                del self._evdev[(sid, key)]
                self._evdev_uid.pop((sid, key), None)
        for (sid, key), fds in list(self._master.items()):
            sess = lookup(sid)
            left = []
            for own in fds:
                if own is not None:
                    if drm_drop_master(own).ok or drm_is_master(own) is False:
                        os.close(own)
                        continue
                    if sess is not None or drm_file_held_elsewhere(own):
                        left.append(own)
                        continue
                    # no fd table holds it but ours; a file in flight over
                    # SCM_RIGHTS is in none, so let it go and ask the kernel
                    os.close(own)
                left.append(None)
            if None in left and drm_master_free(key):
                left = [f for f in left if f is not None]
            if left:
                self._master[(sid, key)] = left
                continue
            self._drop_master_entry((sid, key))
            fd = sess.devices.get(key) if sess is not None else None
            if sess is not None and key in sess.released:
                sess.released.discard(key)
                sess.devices.pop(key, None)
                try:
                    os.close(fd)
                except OSError:
                    pass
        return not self.empty()

    def to_json(self):
        return self.security()

    @classmethod
    def from_json(cls, blob, fd_check=None):
        fd_check = fd_check or fd_matches_device
        ob = cls()
        for d in blob or ():
            kind = d.get('kind')
            if kind == 'acl_revoke':
                ob._acl.add((int(d['uid']), d['node']))
            elif kind in ('evdev_revoke', 'drop_master'):
                key = tuple(int(x) for x in d['key'])
                fd = d.get('fd')
                if fd is not None and fd_check(fd, *key):
                    os.set_inheritable(fd, False)
                else:
                    fd = None
                k = (str(d['sid']), key)
                uid = int(d['uid']) if d.get('uid') is not None else None
                if kind == 'evdev_revoke':
                    ob._evdev.setdefault(k, []).append(fd)
                    ob._evdev_uid[k] = uid
                else:
                    ob._master.setdefault(k, []).append(fd)
                    ob._master_uid[k] = uid
        return ob


class SeatAuth:
    """Ordered, bounded uaccess ACL steps for one seat. It never picks the
    user: the caller says who owns the seat (the coordinator)."""

    def __init__(self, seat_id):
        self.seat_id = seat_id
        self.obligations = Obligations()
        self.granted = {}       # uid -> nodes whose grant landed
        self.owner = None       # uid the seat's nodes were last granted to
        self.fp = {}            # node -> (ino, mtime_ns) as last granted
        self.retry = None       # (uid, monotonic) earliest retry after a failed step
        self._nodes = None
        self._udev_mtime = None
        self.enum_at = 0
        self.enum_due = None

    # Every udev DB write wakes a sync (up to 50/s in a storm); a full
    # enumeration can fall through to an os.walk of /dev, so it is held to
    # the old 4 Hz and the deadline owes the last one.
    def nodes(self):
        try:
            udev_mtime = os.stat(UDEV_DATA_DIR).st_mtime_ns
        except OSError:
            udev_mtime = None
        now = time.monotonic()
        if self._nodes is None:
            stale = True
        elif udev_mtime != self._udev_mtime:
            due = self.enum_at + UACCESS_ENUM_GAP_S
            stale = now >= due
            if not stale:
                self.enum_due = due
        else:
            stale = False
        if stale:
            self._nodes = uaccess_seat_nodes(self.seat_id)
            self._udev_mtime = udev_mtime
            self.enum_at = now
            self.enum_due = None
        return self._nodes

    def next_deadline(self):
        due = [t for t in (self.enum_due, self.retry and self.retry[1]) if t]
        return min(due) if due else None

    def withheld_for(self, uid):
        return {n for u, n in self.obligations.acl_revokes() if u != uid}

    def revoke_uid(self, uid, deadline, nodes=None):
        targets = sorted(set(self.nodes() if nodes is None else nodes)
                         | self.granted.get(uid, set()))
        failed = setfacl_batch('revoke', uid, targets, deadline)
        for n in targets:
            # a uid with no entry has nothing to revoke: a failure there is
            # not an obligation, or it would withhold the node from everyone
            if n in failed and acl_has_uid(n, uid) is not False:
                self.obligations.add_acl_revoke(uid, n)
            else:
                self.obligations.resolve_acl_revoke(uid, n)
                self.granted.get(uid, set()).discard(n)
        if not self.granted.get(uid):
            self.granted.pop(uid, None)
        return failed

    def grant_uid(self, uid, deadline, withhold=(), nodes=None):
        targets = [n for n in (self.nodes() if nodes is None else nodes)
                   if n not in withhold]
        failed = setfacl_batch('grant', uid, targets, deadline)
        landed = self.granted.setdefault(uid, set())
        for n in targets:
            if n not in failed:
                landed.add(n)
                # a revoke of this uid still owed here would strip it again
                self.obligations.resolve_acl_revoke(uid, n)
        return failed

    def node_for(self, key):
        want = os.makedev(*key)
        for n in self.nodes():
            try:
                st = os.stat(n)
            except OSError:
                continue
            if stat.S_ISCHR(st.st_mode) and st.st_rdev == want:
                return n
        return None

    # The coordinator granted `uid` directly: record it as the owner, with
    # the nodes that landed, so the next reconcile is a no-op.
    def adopt_owner(self, uid):
        self.owner = uid
        landed = self.granted.get(uid, set())
        self.fp = {n: sig for n, sig in _uaccess_fingerprint(self.nodes()).items()
                   if n in landed}

    def _resolve_vanished(self):
        for u, n in self.obligations.acl_revokes():
            if not os.path.exists(n):
                self.obligations.resolve_acl_revoke(u, n)

    def reconcile(self, active_uid):
        """Bring the seat's ACLs to `active_uid` (None: nobody): revoke every
        other uid first, then grant; on the same uid, only nodes that appeared
        or were re-created (nvidia re-mknod, late coldplug, replug)."""
        nodes = self.nodes()
        self._resolve_vanished()
        fp = _uaccess_fingerprint(nodes)
        others = ({self.owner} | set(self.granted)
                  | {u for u, _ in self.obligations.acl_revokes()}) - {None, active_uid}
        if self.owner == active_uid and self.fp == fp and not others:
            # a kept retry would hold a past deadline and a 4 Hz timer forever
            self.retry = None
            return
        if self.retry and self.retry[0] == active_uid and time.monotonic() < self.retry[1]:
            return
        deadline = time.monotonic() + ACL_STEP_BUDGET_S
        failed = []
        for u in sorted(others):
            failed += self.revoke_uid(u, deadline)
        if active_uid is not None:
            if self.owner != active_uid or others:
                targets = list(fp)
            else:
                targets = [n for n, sig in fp.items() if self.fp.get(n) != sig]
            bad = self.grant_uid(active_uid, deadline, self.withheld_for(active_uid), targets)
            failed += bad
            fp = {n: sig for n, sig in fp.items()
                  if n not in bad and n not in self.withheld_for(active_uid)}
        self.retry = (active_uid, time.monotonic() + UACCESS_RETRY_S) if failed else None
        self.owner = active_uid
        self.fp = fp if active_uid is not None else {}

    def idle(self):
        return (self.owner is None and not self.granted and self.retry is None
                and self.obligations.empty())


def _uaccess_fingerprint(nodes):
    # {path: (inode, mtime_ns)} for each node that still exists. inode+mtime
    # catch an in-place re-create (nvidia re-mknod); the key set catches
    # appear/vanish. mtime not ctime: setfacl bumps ctime, which would self-
    # trigger every cycle.
    fp = {}
    for n in nodes:
        try:
            st = os.stat(n)
        except OSError:
            continue
        fp[n] = (st.st_ino, st.st_mtime_ns)
    return fp


def session_path_for(sid):
    return '/org/freedesktop/login1/session/_' + str(sid)


def user_path_for(uid):
    return '/org/freedesktop/login1/user/_%d' % int(uid)


def session_file_for(sid):
    return SESSIONS_DIR + '/' + str(sid)

# --- restart handoff --------------------------------------------------------
# TakeDevice() opens the DRM node and passes THAT fd to the compositor, so our
# fd and the compositor's are the same open file description -- which is the
# only reason DROP_MASTER on our side takes master away from theirs. A plain
# kill+respawn loses those fds, and a fresh open() is a different description
# that cannot drop anyone's master. The bridge then re-arms VT_PROCESS, fails
# to drop master on ctrl-alt-F<n>, and hands the VT over anyway: a black tty.
#
# So on SIGHUP we execv() OURSELVES instead of dying. exec preserves the pid
# (the kernel records the VT_PROCESS owner by pid, so mediation survives) and
# preserves every fd we mark inheritable. The device map travels through the
# environment. Upgrading the bridge = `kill -HUP`, never `restart`.
HANDOFF_ENV = 'SCHEMA_LOGIND_HANDOFF'
# The handoff formats this build reads. Kept on one line of its own: the
# running daemon greps it out of the file it is about to exec, so it can refuse
# a downgrade that would lose state instead of attempting it. A build with this
# line also restores the SIGUSR1/SIGUSR2 mask it inherits.
HANDOFF_VERSIONS = {1, 2}
TTY_MAJOR = 4
SCRIPT_PATH = os.path.abspath(__file__)


def read_file_value(path, key):
    """One KEY=value out of a /run/systemd/sessions/<id> file, or ''."""
    try:
        with open(path, 'r') as f:
            for line in f:
                if line.startswith(key + '='):
                    return line.split('=', 1)[1].strip()
    except Exception:
        pass
    return ""


# A session file decides who holds the console, so only root's counts: a
# regular file (no link followed, no fifo to hang on), not group/world
# writable, of sane size. Our own euid too, so a test tree can stand in.
STATE_FILE_OWNERS = {0, os.geteuid()}
STATE_FILE_MAX = 64 * 1024
STATE_KEY_MAX, STATE_VALUE_MAX, STATE_KEYS_MAX = 64, 4096, 256


def read_state_text(path):
    """The file's text if it passes the trust checks above, else None."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid not in STATE_FILE_OWNERS
                or st.st_mode & 0o022 or st.st_size > STATE_FILE_MAX):
            return None
        raw = b''
        while len(raw) <= STATE_FILE_MAX:
            chunk = os.read(fd, STATE_FILE_MAX + 1 - len(raw))
            if not chunk:
                break
            raw += chunk
    except OSError:
        return None
    finally:
        os.close(fd)
    return None if len(raw) > STATE_FILE_MAX else raw.decode('utf-8', 'replace')


def parse_state_text(text):
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        k, v = k.strip(), v.strip()
        if len(k) > STATE_KEY_MAX or len(v) > STATE_VALUE_MAX:
            continue
        if k not in out and len(out) >= STATE_KEYS_MAX:
            continue
        out[k] = v
    return out


def read_state_file(path):
    """Whole KEY=value file as a dict. Comment lines and junk are skipped."""
    text = read_state_text(path)
    return parse_state_text(text) if text is not None else {}


def _int_or(val, default):
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


class SessionRecord:
    """One parsed /run/systemd/sessions/<id>.

    Any field the login script did not write falls back to runtime detection,
    because the two files deploy independently: a bridge running against an
    un-updated sddm-logged still has to produce a complete session. Missing
    keys are the normal case during a partial rollout, not an error.

    Those fallbacks are LAZY and cached. get_session_leader() and
    get_desktop_name() each walk all of /proc, and this object is rebuilt on
    every scan — resolving them eagerly would put two full /proc scans per
    session on every sync (4 Hz in legacy mode), which is the shape of both prior CPU-spin
    incidents. Nothing here touches /proc until D-Bus actually asks for a
    property that needs it.
    """

    def __init__(self, sid, data=None, synthesised=False):
        self.sid = str(sid)
        self.data = data or {}
        self.synthesised = synthesised
        self._cache = {}

    # -- cheap: straight off the file, safe to touch at poll cadence ---------

    @property
    def uid(self):
        if self.data.get('UID'):
            return _int_or(self.data['UID'], 0)
        return self._lazy('uid', get_active_uid)

    @property
    def seat(self):
        return self.data.get('SEAT') or 'seat0'

    @property
    def vtnr(self):
        return _int_or(self.data.get('VTNR'), 0)

    @property
    def klass(self):
        return self.data.get('CLASS') or 'user'

    @property
    def state(self):
        if self.data.get('STATE'):
            return self.data['STATE']
        # A synthesised record stands in for a session the legacy login script
        # created and never described. It is by definition the live one — the
        # single-session bridge hardcoded active=True for exactly that reason.
        return 'active' if self.synthesised else 'online'

    @property
    def active(self):
        if 'ACTIVE' in self.data:
            return self.data['ACTIVE'] == '1'
        return self.state == 'active'

    @property
    def remote(self):
        return self.data.get('REMOTE', '0') == '1'

    @property
    def is_display(self):
        return self.data.get('IS_DISPLAY', '0') == '1'

    # -- lazy: only resolved when something actually reads them --------------

    def _lazy(self, key, fn):
        if key not in self._cache:
            self._cache[key] = fn()
        return self._cache[key]

    @property
    def user(self):
        return self.data.get('USER') \
            or self._lazy('user', lambda: get_username_for_uid(self.uid))

    @property
    def type(self):
        return self.data.get('TYPE') or self._lazy('type', get_session_type)

    @property
    def desktop(self):
        return self.data.get('DESKTOP') or self._lazy('desktop', get_desktop_name)

    def _resolve_leader(self):
        pid = _int_or(self.data.get('LEADER'), 0)
        if pid:
            return pid, ''
        return get_session_leader()

    @property
    def leader(self):
        return self._lazy('leader_pair', self._resolve_leader)[0]

    @property
    def service(self):
        if self.data.get('SERVICE'):
            return self.data['SERVICE']
        comm = self._lazy('leader_pair', self._resolve_leader)[1]
        return comm.split('-', 1)[0] if comm else ''

    def _resolve_times(self):
        rt = _int_or(self.data.get('REALTIME'), 0)
        mono = _int_or(self.data.get('MONOTONIC'), 0)
        if rt:
            return rt, mono
        return proc_start_usec(self.leader) if self.leader else (0, 0)

    @property
    def realtime(self):
        return self._lazy('times', self._resolve_times)[0]

    @property
    def monotonic(self):
        return self._lazy('times', self._resolve_times)[1]

    # -- change detection ----------------------------------------------------

    # State-file key -> the D-Bus property whose value it backs. Used to emit
    # PropertiesChanged for only the keys that actually moved, rather than
    # invalidating the whole interface on every touch of the file.
    KEY_TO_PROP = {
        'UID': 'User', 'USER': 'Name', 'SEAT': 'Seat', 'VTNR': 'VTNr',
        'TYPE': 'Type', 'CLASS': 'Class', 'DESKTOP': 'Desktop',
        'STATE': 'State', 'ACTIVE': 'Active', 'REMOTE': 'Remote',
        'LEADER': 'Leader', 'SERVICE': 'Service',
    }

    def signature(self):
        """What a change looks like.

        Deliberately the raw file contents, not the resolved properties: this
        is compared on every scan, so it must not force a single lazy lookup.
        """
        return tuple(sorted(self.data.items()))

    def changed_properties(self, other):
        """D-Bus property names whose backing key differs from `other`."""
        props = []
        for key in set(self.data) | set(other.data):
            if self.data.get(key) != other.data.get(key):
                prop = self.KEY_TO_PROP.get(key)
                if prop and prop not in props:
                    props.append(prop)
        return props

    def leader_alive(self):
        pid = _int_or(self.data.get('LEADER'), 0)
        if not pid:
            return True     # nothing claimed a leader; not ours to declare dead
        if not os.path.isdir('/proc/%d' % pid):
            return False    # pid is gone outright
        stored = _int_or(self.data.get('LEADER_STARTTIME'), 0)
        if not stored:
            return True     # no baseline recorded (pre-upgrade session): prior behavior
        live = proc_starttime_ticks(pid)
        if live is None:
            return True     # can't read start-time — never false-reap
        return live == stored   # same incarnation; a mismatch means the pid was recycled


def _uptime():
    try:
        if os.environ.get('SCHEMA_LOGIND_UPTIME'):     # tests
            return float(os.environ['SCHEMA_LOGIND_UPTIME'])
        with open('/proc/uptime') as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


def scan_session_files():
    """All /run/systemd/sessions/<id> as {sid: SessionRecord}.

    Falls back to synthesising the legacy id when the directory is empty, so
    the bridge works unchanged against a login script that never learned to
    allocate one. Deployment order between the two files is therefore free.
    """
    records = {}
    try:
        names = os.listdir(SESSIONS_DIR)
    except OSError:
        names = []
    for name in names:
        # Real logind ids can be alphanumeric ('c1' for a greeter); ours are
        # integers. Accept both, reject dotfiles and rotation leftovers.
        if not name or not name.isalnum():
            continue
        data = read_state_file(session_file_for(name))
        if not data:
            # An id claimed but not yet described. schema-session-register
            # allocates by creating an EMPTY file (the shell's O_EXCL) and
            # only then renames the real content over it, so this is the
            # normal half-built moment of a login in progress — not a
            # session, and not something to put on the bus even briefly.
            continue
        records[name] = SessionRecord(name, data)

    if not records:
        records[LEGACY_SESSION_ID] = SessionRecord(LEGACY_SESSION_ID,
                                                   None, synthesised=True)
    return records




def vtnr_from_tty(tty):
    """The VT number a tty name refers to, or 0. 'tty3' -> 3, 'pts/2' -> 0."""
    if tty.startswith('tty') and tty[3:].isdigit():
        return int(tty[3:])
    return 0


def load_handoff():
    """Consume the handoff blob left by our pre-exec self, or None on cold start.

    Popped from the environment, never merely read: a stale blob inherited by a
    grandchild would name fds that mean something else entirely by then.
    """
    raw = os.environ.pop(HANDOFF_ENV, '')
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception as e:
        print(f"login1-stub: unreadable {HANDOFF_ENV} ({e}) — cold start",
              file=sys.stderr)
        return None


def fd_matches_device(fd, major, minor):
    """True if `fd` is open on exactly the char device major:minor.

    An inherited fd number is a claim, not a fact. Everything downstream issues
    DRM and VT ioctls on these, so a handoff that lost a race and now points at
    a logfile must be rejected here rather than discovered by ioctl.
    """
    try:
        st = os.fstat(fd)
    except OSError:
        return False
    return os.major(st.st_rdev) == major and os.minor(st.st_rdev) == minor


def read_active_vt():
    """Current active VT number ('tty3' -> 3), or 0 when it can't be read."""
    val = read_file_line(ACTIVE_VT_PATH)
    if val.startswith('tty'):
        val = val[3:]
    try:
        return int(val)
    except ValueError:
        return 0


VT_GETSTATE = 0x5603


def foreground_vt(fd=None):
    """The kernel's foreground VT, via VT_GETSTATE on a tty fd we hold, else
    sysfs; 0 when neither can be read."""
    if fd is not None:
        try:
            buf = fcntl.ioctl(fd, VT_GETSTATE, b'\0' * 6)
            return struct.unpack('HHH', buf)[0]
        except OSError:
            pass
    return read_active_vt()


def vt_activate(vtnr):
    """Ask the kernel to switch to VT `vtnr`. Returns True on success."""
    try:
        fd = os.open('/dev/tty0', os.O_RDWR | os.O_NOCTTY)
    except Exception as e:
        print(f"login1-stub: VT_ACTIVATE open failed: {e}", file=sys.stderr)
        return False
    try:
        fcntl.ioctl(fd, VT_ACTIVATE, vtnr)
        return True
    except Exception as e:
        print(f"login1-stub: VT_ACTIVATE({vtnr}) failed: {e}", file=sys.stderr)
        return False
    finally:
        os.close(fd)


Outcome = collections.namedtuple('Outcome', 'ok errno')
OK = Outcome(True, 0)
FAULTS_ENV = 'SCHEMA_LOGIND_FAULTS'


# Test hook for the VM rig and unit tests: an errno to inject for a named
# primitive. Re-read on every call so a rig can flip it live; production never
# sets the env var.
def fault(name):
    path = os.environ.get(FAULTS_ENV)
    if not path:
        return 0
    try:
        with open(path) as f:
            val = json.load(f).get(name)
    except (OSError, ValueError, AttributeError):
        return 0
    if not val:
        return 0
    return getattr(errno, str(val), 0) or (int(val) if str(val).isdigit() else errno.EIO)


def _ioctl_outcome(name, fd, req, arg=0):
    err = fault(name)
    if err:
        return Outcome(False, err)
    try:
        fcntl.ioctl(fd, req, arg)
        return OK
    except OSError as e:
        return Outcome(False, e.errno or errno.EIO)


def drm_set_master(fd):
    return _ioctl_outcome('SET_MASTER', fd, DRM_IOCTL_SET_MASTER)


# ENODEV: the device is unplugged (DRM, evdev) or this evdev fd is already
# revoked. Either way the fd can't reach the hardware: inert, as wanted. Kept
# a failure, an unplug would leave an obligation that never resolves.
def drm_drop_master(fd):
    r = _ioctl_outcome('DROP_MASTER', fd, DRM_IOCTL_DROP_MASTER)
    return OK if r.errno == errno.ENODEV else r


def evdev_revoke(fd):
    r = _ioctl_outcome('EVIOCREVOKE', fd, EVIOCREVOKE)
    return OK if r.errno == errno.ENODEV else r


def drm_is_master(fd):
    req = bytearray(struct.pack('IIQQQQQQ', DRM_MODE_ATOMIC_TEST_ONLY, 0, 0, 0, 0, 0, 0, 0))
    try:
        fcntl.ioctl(fd, DRM_IOCTL_MODE_ATOMIC, req)
        return True
    except OSError as e:
        if e.errno in (errno.EACCES, errno.ENODEV):
            return False
        # past the master gate: the handler's own refusal of an empty commit
        if e.errno in (errno.EINVAL, errno.EOPNOTSUPP):
            return True
        return None


# Debug tracing of every device step of a VT transition, for timing a stall
# against the compositor's log: one line per step, CLOCK_BOOTTIME (what Qt's
# %{time boot} uses) and the generation. On when this root-owned file exists at
# startup; a file, not an env var, because a HUP re-exec can't add env.
TRACE_FILE = '/run/schema-logind-trace'
TRACE = os.path.exists(TRACE_FILE)


def vtrace(gen, sid, key, what):
    if TRACE:
        dev = f" dev={key[0]}:{key[1]}" if key else ""
        print(f"login1-stub: TRACE t={time.clock_gettime(time.CLOCK_BOOTTIME):.6f} "
              f"gen={gen} sid={sid}{dev} {what}", flush=True)


def open_vt(vtnr):
    return os.open(f'/dev/tty{vtnr}', os.O_RDWR | os.O_NOCTTY)


def open_device(major, minor):
    if major == INPUT_MAJOR:
        err = fault('REOPEN')
        if err:
            return None, Outcome(False, err)
    try:
        return os.open(f"/dev/char/{major}:{minor}",
                       os.O_RDWR | os.O_CLOEXEC | os.O_NONBLOCK), OK
    except OSError as e:
        return None, Outcome(False, e.errno or errno.EIO)


class Login1Session(dbus.service.Object):
    def __init__(self, bus, record, handoff=None, reexec=False, coordinator=None):
        self.record = record
        self.sid = record.sid
        self.path = session_path_for(self.sid)
        dbus.service.Object.__init__(self, bus, self.path)
        # (major, minor) -> fd, or None: revoked and closed, still taken, reopened at acquire
        self.devices = {}
        self.isolation_failed = set()
        self.released = set()   # DRM the client released that is still master: never resumed
        self.live = set()           # keys resumed (DRM master held / evdev fd live)
        self.coordinator = coordinator
        # Unique bus name of the session's controller (TakeControl). Only it
        # gets device fds, as with real logind: with Yama ptrace_scope=1 a
        # same-uid process can't read the compositor's input, and handing it
        # evdev fds would undo that (a keylogger).
        self.controller = None
        # Created during a re-exec: whoever controlled this session is still
        # running and won't TakeControl again. Only one session's state is
        # handed over; the others lose their controller too.
        self.controller_unknown = reexec
        env_vt = os.environ.get('SCHEMA_LOGIND_VTNR', '')
        # The session's VT is captured at TakeControl() time — that is when the
        # compositor announces itself, and it is the only trusted moment we
        # have. Deriving it from /proc/<pid>/environ would be forgeable (see
        # get_active_uid). A VTNR in the state file is trusted, though: it is
        # root-written by the login path.
        if env_vt.isdigit():
            self.vtnr = int(env_vt)
        else:
            self.vtnr = record.vtnr or None
        self.active = record.active
        self.vt_fd = None
        self.pending_acks = set()
        self.locked_hint = False
        self.idle_hint = False
        self.idle_since = 0
        print(f"login1-stub: Registered Session {self.sid} at {self.path}"
              + (" (synthesised — no state file)" if record.synthesised else ""))
        if handoff:
            self._adopt_handoff(handoff)

    # -- restart handoff -----------------------------------------------------

    def _adopt_handoff(self, state):
        """Re-inherit a live session's fds and VT mediation across execv()."""
        self.vtnr = state.get('vtnr') or self.vtnr
        self.active = bool(state.get('active', True))
        self.locked_hint = bool(state.get('locked_hint', False))
        self.idle_hint = bool(state.get('idle_hint', False))
        self.idle_since = int(state.get('idle_since', 0))
        self.controller = state.get('controller')
        # a bridge older than controller tracking handed this over
        self.controller_unknown = not self.controller

        live = {tuple(k) for k in state.get('live') or ()}
        self.isolation_failed = {tuple(k) for k in state.get('isolation_failed') or ()}
        self.released = {tuple(k) for k in state.get('released') or ()}
        for key, fd in (state.get('devices') or {}).items():
            try:
                major, minor = (int(p) for p in key.split(':'))
            except ValueError:
                continue
            if fd is None:
                self.devices[(major, minor)] = None     # revoked, reopened at acquire
                continue
            if fd_matches_device(fd, major, minor):
                os.set_inheritable(fd, False)
                self.devices[(major, minor)] = fd
                if (major, minor) in live or ('live' not in state and self.active):
                    self.live.add((major, minor))   # still in use across the exec
            else:
                # Cleared but deliberately NOT closed: we just established that
                # this fd is not what the blob claimed, so we have no idea what
                # it actually is and closing it could take out stderr.
                try:
                    os.set_inheritable(fd, False)
                except OSError:
                    pass
                print(f"login1-stub: handoff fd={fd} is not {key} — dropped",
                      file=sys.stderr)

        vt_fd = state.get('vt_fd')
        if vt_fd is not None and self.vtnr is not None \
                and fd_matches_device(vt_fd, TTY_MAJOR, self.vtnr):
            os.set_inheritable(vt_fd, False)
            self.vt_fd = vt_fd
            # exec kept the pid, so the kernel still has us down as the VT owner
            # and mediation never lapsed. Re-issuing VT_SETMODE is belt-and-braces
            # and re-states the signal numbers; the signal handlers themselves did
            # NOT survive exec and must be re-armed or the next ctrl-alt-F<n>
            # would leave the kernel waiting for a VT_RELDISP nobody sends.
            if self.coordinator is not None:
                self.coordinator.arm_signals()
            # Only if the mode was lost: VT_SETMODE resets the kernel's pending
            # switch (vt_newvt), and one may have begun during the exec.
            mode = struct.pack('bbhhh', VT_PROCESS, 0,
                               signal.SIGUSR1, signal.SIGUSR2, 0)
            try:
                cur = struct.unpack('bbhhh', fcntl.ioctl(self.vt_fd, VT_GETMODE, bytes(8)))
                if (cur[0], cur[2], cur[3]) != (VT_PROCESS, signal.SIGUSR1, signal.SIGUSR2):
                    fcntl.ioctl(self.vt_fd, VT_SETMODE, mode)
            except Exception as e:
                print(f"login1-stub: re-arming VT_SETMODE failed: {e}",
                      file=sys.stderr)
        elif vt_fd is not None:
            print(f"login1-stub: handoff vt_fd={vt_fd} is not tty{self.vtnr} — "
                  f"mediation NOT adopted", file=sys.stderr)

        print(f"login1-stub: adopted handoff — VT {self.vtnr}, "
              f"{len(self.devices)} device(s), mediation "
              f"{'live' if self.vt_fd is not None else 'LOST'}, active={self.active}")

    # -- session-device handoff ---------------------------------------------

    @dbus.service.signal(SESSION_IFACE, signature='uus')
    def PauseDevice(self, major, minor, kind):
        pass

    @dbus.service.signal(SESSION_IFACE, signature='uuh')
    def ResumeDevice(self, major, minor, fd):
        pass

    @dbus.service.signal('org.freedesktop.DBus.Properties', signature='sa{sv}as')
    def PropertiesChanged(self, interface, changed, invalidated):
        pass

    def _drm_master(self, major, fd, acquire):
        """Drop or reacquire DRM master on a taken device. No-op for non-DRM."""
        if major != DRM_MAJOR or fd is None:
            return OK
        r = drm_set_master(fd) if acquire else drm_drop_master(fd)
        word = 'SET' if acquire else 'DROP'
        if r.ok:
            print(f"login1-stub: {word}_MASTER ok on fd={fd}")
        else:
            print(f"login1-stub: {word}_MASTER failed on fd={fd}: {os.strerror(r.errno)}",
                  file=sys.stderr)
        return r

    def _set_active(self, active):
        if self.active == active:
            return
        self.active = active
        self._write_back_active(active)
        self.PropertiesChanged(SESSION_IFACE, {
            'Active': dbus.Boolean(active),
            'State': dbus.String('active' if active else 'online'),
        }, [])

    def _write_back_active(self, active):
        """Keep ACTIVE=/STATE= in the state file agreeing with D-Bus.

        sd_session_is_active() parses the file, not the bus, and polkit is one
        of its callers — so leaving the file saying active while D-Bus says
        otherwise is not a cosmetic disagreement, it is two answers to the same
        question. Skipped for a synthesised session, which has no file.
        """
        if self.record.synthesised:
            return
        path = session_file_for(self.sid)
        text = read_state_text(path)
        if not text or not parse_state_text(text):
            return
        # edit the two lines in place: a re-serialised parse would lose any
        # line the parser's limits skip
        want = {'ACTIVE': '1' if active else '0', 'STATE': 'active' if active else 'online'}
        body = []
        for line in text.splitlines():
            k = line.split('=', 1)[0].strip() if '=' in line and not line.lstrip().startswith('#') else None
            if k in want:
                if want[k] is not None:
                    body.append('%s=%s' % (k, want[k]))
                    want[k] = None
                continue
            body.append(line)
        body += ['%s=%s' % (k, v) for k, v in want.items() if v is not None]
        # logind watches this directory: a no-op rewrite would wake our own sync
        if '\n'.join(body) + '\n' == text:
            return
        tmp = path + '.tmp'
        try:
            with open(tmp, 'w') as f:
                f.write('\n'.join(body) + '\n')
            os.chmod(tmp, 0o644)        # read_state_file drops a group/world-writable one
            os.rename(tmp, path)
            self.record.data = parse_state_text('\n'.join(body))
        except OSError as e:
            print(f"login1-stub: cannot update {path}: {e}", file=sys.stderr)
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def shutdown(self):
        """Session is gone: drop mediation, close taken devices, leave the bus."""
        unmediated = self.vt_fd is None and not self.record.synthesised
        try:
            self._teardown_vt_mediation()
        except Exception:
            pass
        if unmediated:
            self._restore_text_mode(_session_vt(self))
        for fd in list(self.devices.values()):
            if fd is None:
                continue
            try:
                os.close(fd)
            except OSError:
                pass
        self.devices.clear()
        try:
            self.remove_from_connection()
        except Exception:
            pass

    # -- VT_PROCESS mediation -----------------------------------------------
    #
    # Watching the active VT and cleaning up afterwards is too late: the kernel
    # completes the switch synchronously, and fbcon's mode restore runs during
    # that switch while the compositor still holds DRM master. It fails silently
    # and is never retried, so the console never repaints. VT_PROCESS makes the
    # kernel ask first -- it signals us and waits for VT_RELDISP -- which is the
    # only way to drop master BEFORE the switch instead of after it.

    def _setup_vt_mediation(self):
        if self.vtnr is None or self.vt_fd is not None:
            return
        try:
            fd = open_vt(self.vtnr)
        except Exception as e:
            print(f"login1-stub: VT mediation open failed: {e}", file=sys.stderr)
            return
        mode = struct.pack('bbhhh', VT_PROCESS, 0, signal.SIGUSR1, signal.SIGUSR2, 0)
        # Handlers before VT_PROCESS: at SIG_DFL a switch would kill the daemon.
        # The coordinator's pair is armed at startup; this is belt and braces.
        if self.coordinator is None:
            os.close(fd)
            print("login1-stub: no VT coordinator for this seat — not mediating",
                  file=sys.stderr)
            return
        self.coordinator.arm_signals()
        try:
            fcntl.ioctl(fd, VT_SETMODE, mode)
        except Exception as e:
            os.close(fd)
            print(f"login1-stub: VT_SETMODE(VT_PROCESS) failed: {e}", file=sys.stderr)
            return
        self.vt_fd = fd
        self._disarm_vt_flow_control(fd)
        print(f"login1-stub: VT {self.vtnr} now mediated (VT_PROCESS)")

    def _disarm_vt_flow_control(self, fd):
        # The session VT stays in KD_TEXT with a live line discipline
        # (KDGKBMODE=K_UNICODE), so every keystroke the compositor consumes is
        # ALSO fed to the console's line discipline. With IXON on, one stray ^S
        # sets tty->flow.stopped, do_con_write() then accepts 0 bytes forever,
        # and every later write to /dev/console sleeps in n_tty_write() with
        # MAX_SCHEDULE_TIMEOUT -- no timeout, no signal. On 2026-07-26 that
        # caught PID 1's own shutdown log and hung the box twice. ECHO goes too:
        # desktop typing otherwise paints onto the text console under the
        # compositor, visible whenever it lets go of the display.
        #
        # Deliberately NOT KDSKBMODE=K_OFF, which is what systemd-logind does
        # here. K_OFF would also stop the kernel from handling ctrl-alt-F<n>,
        # and that kernel-level switch is the limp-mode escape hatch for a
        # wedged compositor -- the whole point of the recovery console.
        try:
            termios.tcflow(fd, termios.TCOON)          # clear any existing stop
            attrs = termios.tcgetattr(fd)
            attrs[0] &= ~(termios.IXON | termios.IXANY)
            attrs[3] &= ~(termios.ECHO | termios.ECHONL)
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            termios.tcflush(fd, termios.TCIFLUSH)
            print(f"login1-stub: VT {self.vtnr} flow control disarmed (IXON off, echo off)")
        except Exception as e:
            print(f"login1-stub: disarming VT {self.vtnr} flow control failed: {e}",
                  file=sys.stderr)

    def _teardown_vt_mediation(self):
        if self.vt_fd is None:
            return
        co = self.coordinator
        shared = co is not None and any(
            o is not self and o.vt_fd is not None and o.vtnr == self.vtnr
            for o in co.registry.sessions.values())
        if not shared:          # either reset here would unmediate the session still on it
            # A compositor that dies leaves KD_GRAPHICS, and in KD_GRAPHICS +
            # VT_AUTO the kernel ignores every switch, ctrl-alt-F<n> included
            # (change_console). systemd-logind's vt_restore resets it too.
            try:
                fcntl.ioctl(self.vt_fd, KDSETMODE, KD_TEXT)
            except Exception as e:
                print(f"login1-stub: restoring KD_TEXT failed: {e}", file=sys.stderr)
            try:
                fcntl.ioctl(self.vt_fd, VT_SETMODE,
                            struct.pack('bbhhh', VT_AUTO, 0, 0, 0, 0))
            except Exception as e:
                print(f"login1-stub: restoring VT_AUTO failed: {e}", file=sys.stderr)
        try:
            os.close(self.vt_fd)
        except Exception:
            pass
        self.vt_fd = None
        print("login1-stub: VT mediation released (KD_TEXT, VT_AUTO restored)")

    # plymouth quit --retain-splash hands the VT over in KD_GRAPHICS. A desktop
    # that died before TakeControl was never mediated, so no teardown resets it,
    # and the kernel would ignore every switch away from it.
    def _restore_text_mode(self, vt):
        co = self.coordinator
        if not vt or co is None or any(_session_vt(o) == vt for o in co.registry.sessions.values()):
            return
        try:
            fd = open_vt(vt)
        except OSError as e:
            print(f"login1-stub: restoring KD_TEXT on VT {vt} failed: {e}", file=sys.stderr)
            return
        try:
            fcntl.ioctl(fd, KDSETMODE, KD_TEXT)
            print(f"login1-stub: VT {vt} back in KD_TEXT (its session never took control)")
        except OSError as e:
            print(f"login1-stub: restoring KD_TEXT on VT {vt} failed: {e}", file=sys.stderr)
        finally:
            os.close(fd)

    @dbus.service.method(SESSION_IFACE, in_signature='', out_signature='', sender_keyword='sender')
    def Activate(self, sender=None):
        authz_check(self._connection, sender, "Activate")
        print(f"login1-stub: Session.Activate() -> VT {self.vtnr}")
        if self.vtnr:
            vt_activate(self.vtnr)

    def _emit_bare_signal(self, member):
        """Emit Lock/Unlock on login1.Session.

        These exist as BOTH a method and a signal on the real interface. The
        method is the request ("please lock"); the signal is what the session's
        own screen locker subscribes to and acts on. dbus-python derives the
        D-Bus member name from the Python function __name__, so a class cannot
        carry both under one name — send the signal message directly instead.
        Without this, Lock() printed a line and nothing ever locked."""
        msg = dbus.lowlevel.SignalMessage(self.path, SESSION_IFACE, member)
        self._connection.send_message(msg)

    @dbus.service.method('org.freedesktop.login1.Session', in_signature='', out_signature='', sender_keyword='sender')
    def Lock(self, sender=None):
        authz_check(self._connection, sender, "Lock", self._owner())
        print("login1-stub: Session.Lock() requested")
        self._emit_bare_signal('Lock')

    @dbus.service.method('org.freedesktop.login1.Session', in_signature='', out_signature='', sender_keyword='sender')
    def Unlock(self, sender=None):
        authz_check(self._connection, sender, "Unlock")
        print("login1-stub: Session.Unlock() requested")
        self._emit_bare_signal('Unlock')

    @dbus.service.method('org.freedesktop.login1.Session', in_signature='b', out_signature='', sender_keyword='sender')
    def SetLockedHint(self, locked, sender=None):
        authz_check(self._connection, sender, "SetLockedHint", self._owner())
        # The screen locker reports its state here; everything that asks "is the
        # screen locked" reads the resulting LockedHint property.
        locked = bool(locked)
        if locked == self.locked_hint:
            return
        self.locked_hint = locked
        print(f"login1-stub: Session.SetLockedHint({locked})")
        self.PropertiesChanged(SESSION_IFACE,
                               {'LockedHint': dbus.Boolean(locked)}, [])

    @dbus.service.method('org.freedesktop.login1.Session', in_signature='b', out_signature='', sender_keyword='sender')
    def SetIdleHint(self, idle, sender=None):
        authz_check(self._connection, sender, "SetIdleHint", self._owner())
        idle = bool(idle)
        if idle == self.idle_hint:
            return
        self.idle_hint = idle
        self.idle_since = int(time.time() * 1000000) if idle else 0
        print(f"login1-stub: Session.SetIdleHint({idle})")
        self.PropertiesChanged(SESSION_IFACE, {
            'IdleHint': dbus.Boolean(idle),
            'IdleSinceHint': dbus.UInt64(self.idle_since),
        }, [])

    @dbus.service.method('org.freedesktop.login1.Session', in_signature='b', out_signature='',
                         sender_keyword='sender')
    def TakeControl(self, force, sender=None):
        if not caller_authorized(self._connection, sender, self._owner()):
            print(f"login1-stub: DENY TakeControl from uid={caller_uid(self._connection, sender)}",
                  file=sys.stderr)
            raise dbus.exceptions.DBusException(
                "Not the active session owner",
                name='org.freedesktop.login1.AccessDenied')
        print(f"login1-stub: Session.TakeControl({force}) requested")
        if self.controller and self.controller != sender and self._controller_alive() and \
                not (force and caller_uid(self._connection, sender) == 0):
            raise dbus.exceptions.DBusException(
                "Session already has a controller",
                name='org.freedesktop.login1.DeviceIsTaken')
        self.controller = sender
        self.controller_unknown = False
        if self.vtnr is None:
            self.vtnr = read_active_vt() or None
            print(f"login1-stub: session VT captured as {self.vtnr}")
        self._setup_vt_mediation()
        if self.coordinator is not None:
            self.coordinator.on_take_control(self)

    @dbus.service.method('org.freedesktop.login1.Session', in_signature='', out_signature='', sender_keyword='sender')
    def ReleaseControl(self, sender=None):
        authz_check(self._connection, sender, "ReleaseControl", self._owner())
        # controller or root only, never "nobody holds it": after a handoff that
        # lost the controller the compositor is still live on this session
        if sender != self.controller and caller_uid(self._connection, sender) != 0:
            raise dbus.exceptions.DBusException(
                "Not the session controller", name='org.freedesktop.login1.NotInControl')
        print("login1-stub: Session.ReleaseControl() requested")
        self.controller = None
        self._teardown_vt_mediation()

    # A session's root-written uid, or None for a stand-in record (its uid is a guess).
    def _owner(self):
        rec = getattr(self, 'record', None)
        return rec.uid if rec and not rec.synthesised and rec.data.get('UID') else None

    # Device calls come from the controller only (root exempt).
    def _require_controller(self, sender, what):
        if sender == self.controller or caller_uid(self._connection, sender) == 0:
            return
        if self.controller_unknown and self._is_compositor(sender):
            self.controller, self.controller_unknown = sender, False
            print(f"login1-stub: controller adopted as {sender} (re-exec lost it)")
            return
        print(f"login1-stub: DENY {what} from {sender}: not the controller ({self.controller})",
              file=sys.stderr)
        raise dbus.exceptions.DBusException(
            "TakeControl first", name='org.freedesktop.login1.NotInControl')

    # After a re-exec that lost the controller, only a compositor binary may be
    # adopted: /proc/<pid>/exe can't be forged by a same-uid process the way
    # comm can, so a keylogger racing the compositor to the first device call
    # does not win it.
    def _is_compositor(self, sender):
        try:
            pid = int(self._connection.call_blocking(
                'org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                'GetConnectionUnixProcessID', 's', (sender,)))
            exe = os.readlink('/proc/%d/exe' % pid)
        except Exception:
            return False
        return os.path.basename(exe.split(' (deleted)')[0]) in _COMPOSITORS

    # A crashed compositor's name is gone; its restart must not be locked out.
    def _controller_alive(self):
        try:
            return bool(self._connection.name_has_owner(self.controller))
        except Exception:
            return False

    # Compat: KDE/loginctl call these on logout / session setup. schema-init
    # owns session lifecycle, so Terminate is a logged no-op (never tear down
    # the live session answering the call); SetType just records intent.
    @dbus.service.method('org.freedesktop.login1.Session', in_signature='', out_signature='')
    def Terminate(self):
        print("login1-stub: Session.Terminate() (no-op; not managed here)")

    @dbus.service.method('org.freedesktop.login1.Session', in_signature='s', out_signature='')
    def SetType(self, type_):
        print(f"login1-stub: Session.SetType({type_}) (no-op)")

    @dbus.service.method('org.freedesktop.login1.Session', in_signature='uu', out_signature='hb',
                         sender_keyword='sender')
    def TakeDevice(self, major, minor, sender=None):
        if not caller_authorized(self._connection, sender, self._owner()):
            print(f"login1-stub: DENY TakeDevice({major},{minor}) from "
                  f"uid={caller_uid(self._connection, sender)}", file=sys.stderr)
            raise dbus.exceptions.DBusException(
                "Not the active session owner",
                name='org.freedesktop.login1.AccessDenied')
        self._require_controller(sender, f"TakeDevice({major},{minor})")
        print(f"login1-stub: Session.TakeDevice({major}, {minor}) requested")
        key = (major, minor)
        if key in self.devices:
            old = self.devices[key]
            if old is not None and not self._retire_device(key, old):
                raise dbus.exceptions.DBusException(
                    f"Device {major}:{minor} is taken and its old fd cannot be deactivated",
                    name='org.freedesktop.login1.DeviceIsTaken')
            print(f"login1-stub: Device {major}:{minor} already taken, closing existing")
            self.live.discard(key)
            self.devices.pop(key)
            if old is not None:
                try:
                    os.close(old)
                except OSError:
                    pass

        if self.coordinator is not None and self.coordinator.device_should_start_inactive(self, key):
            return self.take_device_inactive(key), dbus.Boolean(True)
        fd, r = open_device(major, minor)
        if not r.ok:
            print(f"login1-stub: Failed to open {major}:{minor}: {os.strerror(r.errno)}",
                  file=sys.stderr)
            raise dbus.exceptions.DBusException(
                f"Failed to open device {major}:{minor}: {os.strerror(r.errno)}",
                name='org.freedesktop.login1.FailedToOpenDevice')
        self.devices[key] = fd
        self.live.add(key)
        print(f"login1-stub: Opened {major}:{minor} as fd={fd}")
        return dbus.types.UnixFd(fd), dbus.Boolean(False)

    # The caller holds a dup of every fd we hand out, and closing ours does
    # nothing to it: an fd we let go of is made inert first, or a later pause
    # would have nothing left to revoke (systemd: session_device_stop).
    def _retire_device(self, key, fd):
        if key[0] == DRM_MAJOR:
            return drm_drop_master(fd).ok or drm_is_master(fd) is False
        if key[0] == INPUT_MAJOR:
            return evdev_revoke(fd).ok
        return True

    # KWin uses TakeDevice's fd at once, so a session that isn't the active
    # owner can't be given a deferred open: it gets a live fd only once that
    # fd is verifiably inert (not DRM master / evdev revoked), else nothing.
    def take_device_inactive(self, key):
        major, minor = key
        fd, r = open_device(major, minor)
        if not r.ok:
            raise dbus.exceptions.DBusException(
                f"Failed to open device {major}:{minor}: {os.strerror(r.errno)}",
                name='org.freedesktop.login1.FailedToOpenDevice')
        if major == DRM_MAJOR:
            inert = drm_drop_master(fd).ok or drm_is_master(fd) is False
        elif major == INPUT_MAJOR:
            inert = evdev_revoke(fd).ok
        else:
            inert = True
        if not inert:
            os.close(fd)
            print(f"login1-stub: {major}:{minor} could not be made inactive — refused",
                  file=sys.stderr)
            raise dbus.exceptions.DBusException(
                f"Device {major}:{minor} could not be deactivated",
                name='org.freedesktop.login1.DeviceIsTaken')
        ufd = dbus.types.UnixFd(fd)     # dups: the caller's copy is independent of ours
        if major == INPUT_MAJOR:
            # a revoked evdev fd is dead for good: our copy is closed, and a
            # None placeholder makes acquire reopen a live one
            os.close(fd)
            self.devices[key] = None
        else:
            self.devices[key] = fd
        print(f"login1-stub: {major}:{minor} handed out inactive")
        return ufd

    @dbus.service.method('org.freedesktop.login1.Session', in_signature='uu', out_signature='', sender_keyword='sender')
    def ReleaseDevice(self, major, minor, sender=None):
        authz_check(self._connection, sender, "ReleaseDevice", self._owner())
        self._require_controller(sender, "ReleaseDevice")
        print(f"login1-stub: Session.ReleaseDevice({major}, {minor}) requested")
        key = (major, minor)
        fd = self.devices.get(key)
        self.live.discard(key)
        if fd is not None and not self._retire_device(key, fd):
            ob = self.coordinator.obligations if self.coordinator is not None else None
            if key[0] == INPUT_MAJOR and ob is not None:
                self.devices.pop(key)
                ob.add_evdev_revoke(self.sid, key, fd, self.record.uid)   # owns fd now
                self.coordinator.registry.schedule_recovery()
            elif key[0] == DRM_MAJOR and ob is not None:
                ob.add_drop_master(self.sid, key, fd, self.record.uid)
                self.released.add(key)
                self.coordinator.registry.schedule_recovery()
            else:
                self.isolation_failed.add(key)
            print(f"login1-stub: released {major}:{minor} could not be deactivated",
                  file=sys.stderr)
            return
        self.devices.pop(key, None)
        self.isolation_failed.discard(key)
        if fd is not None:
            try:
                os.close(fd)
                print(f"login1-stub: Closed fd={fd} for device {major}:{minor}")
            except Exception as e:
                print(f"login1-stub: Error closing fd={fd}: {e}", file=sys.stderr)

    @dbus.service.method('org.freedesktop.login1.Session', in_signature='uu', out_signature='', sender_keyword='sender')
    def PauseDeviceComplete(self, major, minor, sender=None):
        authz_check(self._connection, sender, "PauseDeviceComplete", self._owner())
        self._require_controller(sender, "PauseDeviceComplete")
        print(f"login1-stub: Session.PauseDeviceComplete({major}, {minor}) requested")
        if self.coordinator is not None:
            self.coordinator.on_ack(self, (int(major), int(minor)))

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
        if interface_name == 'org.freedesktop.login1.Session' or not interface_name:
            rec = self.record
            uid = rec.uid
            vtnr = self.vtnr if self.vtnr is not None else rec.vtnr
            seat = rec.seat
            return {
                'Id': dbus.String(self.sid),
                'User': dbus.Struct((dbus.UInt32(uid), dbus.ObjectPath(user_path_for(uid))), signature='uo'),
                'Name': dbus.String(rec.user),
                'Active': dbus.Boolean(self.active),
                'State': dbus.String('active' if self.active else 'online'),
                'VTNr': dbus.UInt32(vtnr or 0),
                'Remote': dbus.Boolean(rec.remote),
                'Type': dbus.String(rec.type),
                'Class': dbus.String(rec.klass),
                'Seat': dbus.Struct((dbus.String(seat), dbus.ObjectPath('/org/freedesktop/login1/seat/' + seat)), signature='so'),
                'CanReboot': dbus.String('yes'),
                'CanPowerOff': dbus.String('yes'),
                'Leader': dbus.UInt32(rec.leader),
                'TTY': dbus.String('tty%d' % vtnr if vtnr else ''),
                'Display': dbus.String(''),
                'Desktop': dbus.String(rec.desktop),
                'Service': dbus.String(rec.service),
                'Scope': dbus.String('session-%s.scope' % self.sid),
                'IdleHint': dbus.Boolean(self.idle_hint),
                'IdleSinceHint': dbus.UInt64(self.idle_since),
                'IdleSinceHintMonotonic': dbus.UInt64(0),
                'LockedHint': dbus.Boolean(self.locked_hint),
                'Timestamp': dbus.UInt64(rec.realtime),
                'TimestampMonotonic': dbus.UInt64(rec.monotonic),
            }
        return {}

class SessionRegistry:
    """Projects /run/systemd/sessions/ onto the login1 D-Bus surface.

    The login path owns the directory; this owns the bus objects and the
    derived seat/user files. Neither side hardcodes an id.

    Watch mechanism is EventDriver (#644): one inotify fd for the whole
    directory, never an fd per session. Per-session descriptors in a GLib loop
    are the exact shape of both prior CPU-spin incidents (the pidfd leak and
    the half-open peer wedge); a fixed handful behind a spin guard is not. A readdir of a directory
    holding single-digit entries at 4 Hz costs nothing, and SessionRecord
    keeps every /proc-walking fallback lazy so a scan stays pure file I/O.
    """

    def __init__(self, bus):
        self.bus = bus
        self.sessions = {}      # sid -> Login1Session
        self.users = {}         # uid -> Login1User
        self.seat = None        # Login1Seat, attached by main()
        self.manager = None     # Login1Manager, attached by main()
        self._sigs = {}         # sid -> record signature at last sync
        self._derived = {}      # path -> last content written
        self.auth = {}               # seat_id -> SeatAuth
        # Only seat0 has VTs; seats without VTs keep the flag-based answer.
        self.coordinators = {'seat0': VTTransitionCoordinator(self, 'seat0')}
        self._recovery_timer = None
        self._recovery_started = 0.0
        self.supervisors = None      # UserSupervisors, attached by main()
        self._supervisor_deadline = None   # monotonic, from the last reconcile
        # A sync outside the reconciler (a lookup, a D-Bus call). EventDriver
        # swaps in one that also arms the deadline that sync may leave owed.
        self.resync = self.sync

    # -- lookup --------------------------------------------------------------

    def get(self, sid):
        return self.sessions.get(str(sid))

    def fingerprint(self):
        vt = tuple((k, c.state, c.gen, c.active.sid if c.active else None)
                   for k, c in sorted(self.coordinators.items()))
        return (tuple(sorted(self._sigs.items())), vt,
                tuple(sorted(self._derived.items())))

    def next_deadline(self):
        due = [t for t in (a.next_deadline() for a in self.auth.values()) if t]
        if self._supervisor_deadline is not None:
            due.append(self._supervisor_deadline)
        return min(due) if due else None

    # A lookup that misses re-reads the directory before answering when it
    # holds an entry the registry doesn't: a compositor asks for its session a
    # few ms after the login script's rename, before the event-triggered sync
    # has run, and the last sync's answer was NoSuchSession. Only then: polkit asks for pids in
    # no session at all, and those cost one listdir. The seat and other reads
    # are covered by the login script asking once (GetSession) before it
    # starts the desktop -- see schema-plasma-autologin.sh.
    def _resolve(self, lookup, key):
        obj = lookup(key)
        # Leader death has no event (no per-session fd, see above) and the
        # safety-net sync is seconds away: never hand a dead session to an
        # authorizer in that window.
        if obj is not None and not obj.record.leader_alive():
            self.resync()
            obj = lookup(key)
        if obj is None:
            try:
                names = os.listdir(SESSIONS_DIR)
            except OSError:
                names = []
            if any(n.isalnum() and n not in self.sessions for n in names):
                self.resync()
                obj = lookup(key)
        return obj

    def find(self, sid):
        return self._resolve(self.get, str(sid))

    def find_pid(self, pid):
        return self._resolve(self.session_for_pid, pid)

    def primary(self):
        """The session an unqualified request means: the active one, else any.

        Callers like `loginctl lock-session` with no argument used to reach the
        only session there was; this keeps that working without pretending the
        choice is meaningful on a multi-session box.
        """
        for obj in self.sessions.values():
            if obj.active:
                return obj
        return next(iter(self.sessions.values()), None)

    def uids(self):
        seen = []
        for obj in self.sessions.values():
            uid = obj.record.uid
            if uid not in seen:
                seen.append(uid)
        return seen

    def session_uids(self):
        # The synthesised legacy record stands for "nobody registered yet",
        # not a login: starting a supervisor for it would run one at boot
        # for whoever owns the lowest /run/user entry.
        return {obj.record.uid for obj in self.sessions.values()
                if not obj.record.synthesised}

    def seats(self):
        seen = []
        for obj in self.sessions.values():
            if obj.record.seat not in seen:
                seen.append(obj.record.seat)
        return seen or ['seat0']

    def sessions_for_seat(self, seat_id):
        return [(o.sid, o.path) for o in self.sessions.values()
                if o.record.seat == seat_id]

    def active_session_for_seat(self, seat_id):
        co = getattr(self, 'coordinators', {}).get(seat_id)
        if co is not None:
            a = co.active
            if a is not None and self.sessions.get(a.sid) is a:
                return a.sid, a.path
            return '', '/'
        # A session counts only while its VT is in front (Charles VT-04): an
        # unmediated one (a tty login) is never cleared while poll() defers to
        # mediation, and a mediated flag can go stale. Release clears the
        # flag before the switch, so the departing session never needs the
        # in-flight exception. Foreground unreadable: a mediated session's
        # signal-driven flag stands, a tty session's does not, so a stale
        # flag never grants and one failed read never revokes the desktop.
        fg = read_active_vt()
        for obj in self.sessions.values():
            if obj.record.seat != seat_id or not obj.active:
                continue
            vt = obj.vtnr or obj.record.vtnr
            if vt and fg and vt != fg:
                continue
            if vt and not fg and obj.vt_fd is None:
                continue
            return obj.sid, obj.path
        return '', '/'

    def display_session_path(self, uid):
        """The user's graphical session, which is what User.Display means."""
        for obj in self.sessions.values():
            if obj.record.uid == uid and obj.record.is_display:
                return obj.path
        for obj in self.sessions.values():
            if obj.record.uid == uid:
                return obj.path
        return '/'

    def user_is_active(self, uid):
        return any(o.active for o in self.sessions.values()
                   if o.record.uid == uid)

    def session_for_pid(self, pid):
        """Resolve a pid to a session the way sd_pid_get_session() does.

        The cgroup scope is authoritative — that is what real logind keys on —
        with getsid() as a fallback for a process that escaped its scope.
        """
        try:
            with open('/proc/%d/cgroup' % pid) as f:
                blob = f.read()
        except OSError:
            blob = ''
        for sid in self.sessions:
            if ('session-%s.scope' % sid) in blob:
                return self.sessions[sid]
        try:
            leader = os.getsid(pid)
        except OSError:
            return None
        for obj in self.sessions.values():
            if obj.record.leader and obj.record.leader == leader:
                return obj
        return None

    # -- sync ----------------------------------------------------------------

    def sync(self, handoff=None):
        """Diff the directory against the live objects. Returns True (GLib)."""
        try:
            records = scan_session_files()
        except Exception as e:
            print(f"login1-stub: session scan failed: {e}", file=sys.stderr)
            return True

        # Reap sessions whose leader is gone. This is the only reaping there
        # is: CreateSession() hands back a fifo_fd but nothing watches it for
        # EOF, because one long-lived fd per session in the GLib loop is the
        # shape of both prior CPU-spin incidents. Nothing reliably calls
        # ReleaseSession either — pam_systemd just drops the fifo.
        #
        # Safe to run every tick rather than only at startup: a file is only
        # considered at all once it has keys, and both writers (the register
        # script and CreateSession) rename a complete file with LEADER over
        # the empty claim. So there is no window where a live session looks
        # leaderless. A file with no LEADER key at all is the legacy
        # sddm-logged's, and leader_alive() leaves those alone.
        #
        # leader_alive() also guards against a recycled pid: it compares the
        # leader's live /proc start-ticks against the LEADER_STARTTIME baseline
        # recorded at registration, so a dead leader's pid being reused by an
        # unrelated process is still detected and reaped. A session registered
        # before that baseline existed (no LEADER_STARTTIME key) falls back to
        # bare pid-existence, same as before.
        for sid in [s for s, r in records.items() if not r.leader_alive()]:
            print(f"login1-stub: session {sid} leader is gone — reaping",
                  file=sys.stderr)
            rec = records.pop(sid)
            try:
                os.unlink(session_file_for(sid))
            except OSError:
                pass
            try:
                os.rmdir('%s/user.slice/user-%d.slice/session-%s.scope'
                         % (CGROUP_ROOT, rec.uid, sid))
            except OSError:
                pass

        for sid in [s for s in self.sessions if s not in records]:
            obj = self.sessions.pop(sid)
            self._sigs.pop(sid, None)
            path = obj.path
            if obj.coordinator is not None:
                try:
                    obj.coordinator.on_session_removed(obj)
                except Exception as e:
                    print(f"login1-stub: coordinator on removal of {sid}: {e!r}",
                          file=sys.stderr)
            obj.shutdown()
            print(f"login1-stub: session {sid} gone")
            if self.manager:
                self.manager.SessionRemoved(sid, path)

        added = False
        for sid, rec in records.items():
            obj = self.sessions.get(sid)
            if obj is None:
                if (handoff or {}).get('v') == 2:
                    adopt = next((e for e in handoff['sessions'] if e['sid'] == sid), None)
                else:
                    adopt = handoff if (handoff or {}).get(
                        'sid', LEGACY_SESSION_ID) == sid else None
                obj = Login1Session(self.bus, rec, adopt, reexec=handoff is not None,
                                    coordinator=getattr(self, 'coordinators', {}).get(rec.seat))
                added = True
                self.sessions[sid] = obj
                self._sigs[sid] = rec.signature()
                if self.manager:
                    self.manager.SessionNew(sid, obj.path)
                continue

            sig = rec.signature()
            if sig != self._sigs.get(sid):
                changed = rec.changed_properties(obj.record)
                obj.record = rec
                self._sigs[sid] = sig
                if changed:
                    obj.PropertiesChanged(
                        SESSION_IFACE,
                        {k: v for k, v in obj.GetAll(SESSION_IFACE).items()
                         if k in changed}, [])

        self._sync_users()
        if (handoff or {}).get('v') == 2:
            self._adopt_coordinators(handoff)
        if handoff:
            release_unadopted(self, handoff)
        # A new session on the front VT is the seat's at once: the autologin
        # script asks GetSession once and then reads the seat, with no wait.
        if added:
            for co in getattr(self, 'coordinators', {}).values():
                if co.is_stable():
                    try:
                        co.on_fg_changed(co.read_fg())
                        co._settle_active()
                    except Exception as e:
                        print(f"login1-stub: VT converge failed: {e!r}", file=sys.stderr)
        self._write_derived()
        if self.supervisors:
            # A bug here must never stop the session projection above, and a
            # past deadline kept from before it would re-arm a 4 Hz timer forever.
            self._supervisor_deadline = None
            try:
                self._supervisor_deadline = self.supervisors.reconcile(
                    self.session_uids())
            except Exception as e:
                print(f"login1-stub: schema-user reconcile failed: {e}",
                      file=sys.stderr)
        return True

    def _sync_users(self):
        live = set(self.uids())
        for uid in [u for u in self.users if u not in live]:
            obj = self.users.pop(uid)
            path = obj.path
            obj.remove_from_connection()
            if self.manager:
                self.manager.UserRemoved(dbus.UInt32(uid), path)
        for uid in live:
            if uid not in self.users:
                obj = Login1User(self.bus, uid, self)
                self.users[uid] = obj
                if self.manager:
                    self.manager.UserNew(dbus.UInt32(uid), obj.path)

    # -- derived state files -------------------------------------------------

    def _write_derived(self):
        """Populate /run/systemd/seats and /run/systemd/users.

        These are derived from the whole picture, so the bridge writes them
        rather than the login script. They were created empty purely so
        sd_login_monitor_new(NULL) would not fail with -ENOENT; nothing could
        read real seat or user state off disk until now.
        """
        seats = self.seats()
        for seat_id in seats:
            members = self.sessions_for_seat(seat_id)
            active_sid, _ = self.active_session_for_seat(seat_id)
            uids = []
            for sid, _p in members:
                uid = self.sessions[sid].record.uid
                if uid not in uids:
                    uids.append(uid)
            body = ['# This is private data. Do not parse.']
            if active_sid:
                active_uid = self.sessions[active_sid].record.uid
                body.append('ACTIVE=%s' % active_sid)
                body.append('ACTIVE_UID=%d' % active_uid)
            co = getattr(self, 'coordinators', {}).get(seat_id)
            # mid-transition the coordinator owns every ACL step
            if co is None or co.is_stable():
                self._reconcile_uaccess(seat_id, active_uid if active_sid else None)
            body.append('SESSIONS=%s' % ' '.join(s for s, _ in members))
            body.append('UIDS=%s' % ' '.join(str(u) for u in uids))
            self._write_if_changed(SEATS_DIR + '/' + seat_id, '\n'.join(body) + '\n')
        for seat_id in [s for s in self.auth if s not in seats]:
            self._reconcile_uaccess(seat_id, None)

        for uid in self.uids():
            mine = [o for o in self.sessions.values() if o.record.uid == uid]
            display = self.display_session_path(uid).rsplit('_', 1)[-1]
            body = [
                '# This is private data. Do not parse.',
                'NAME=%s' % get_username_for_uid(uid),
                'STATE=%s' % ('active' if self.user_is_active(uid) else 'online'),
                'SESSIONS=%s' % ' '.join(o.sid for o in mine),
                'SEATS=%s' % ' '.join(sorted({o.record.seat for o in mine})),
                'ACTIVE_SESSIONS=%s' % ' '.join(o.sid for o in mine if o.active),
                'ONLINE_SESSIONS=%s' % ' '.join(o.sid for o in mine),
                'ACTIVE_SEATS=%s' % ' '.join(sorted({o.record.seat for o in mine
                                                     if o.active and o.record.seat})),
                'ONLINE_SEATS=%s' % ' '.join(sorted({o.record.seat for o in mine
                                                     if o.record.seat})),
            ]
            if display != '/':
                body.append('DISPLAY=%s' % display)
            self._write_if_changed(USERS_DIR + '/%d' % uid, '\n'.join(body) + '\n')

    def _adopt_coordinators(self, handoff):
        for seat_id, c in (handoff.get('coordinators') or {}).items():
            co = self.coordinators.get(seat_id)
            if co is None:
                continue
            co.vt_owner = {int(vt): sid for vt, sid in (c.get('vt_owner') or {}).items()}
            co.gen = int(c.get('gen', 0))
            co.active = self.sessions.get(c.get('active') or '')
            co.state = 'DEGRADED' if c.get('state') == 'DEGRADED' else 'STABLE'
            co.auth.obligations = Obligations.from_json(c.get('obligations'))
            if not co.is_stable():
                # it can't wait on a recovery that might never come: start
                # from the kernel's state, retried on the watchdog's backoff
                co.on_fg_changed(co.read_fg())
                if not co.is_stable():
                    co._arm_watchdog()
            else:
                co.retry_work()
        self.schedule_recovery()

    # -- recovery: obligations and pending work ------------------------------

    def recovery_owed(self):
        return any(not a.obligations.empty() or a.obligations.work()
                   for a in self.auth.values())

    def retry_recovery(self):
        for auth in list(self.auth.values()):
            try:
                auth.obligations.retry(self.get, auth)
            except Exception as e:
                print(f"login1-stub: recovery retry failed on {auth.seat_id}: {e!r}",
                      file=sys.stderr)
        for c in getattr(self, 'coordinators', {}).values():
            c.retry_work()
        return self.recovery_owed()

    # Fast retries (FAST_RETRY_MS) for FAST_RETRY_WINDOW_S after a failure,
    # then only the existing RECONCILE_S safety net: no timer at all while
    # nothing is owed (#644's idle cost).
    def schedule_recovery(self):
        if self._recovery_timer is not None or not self.recovery_owed():
            return
        self._recovery_started = time.monotonic()
        self._recovery_timer = GLib.timeout_add(FAST_RETRY_MS, self._fast_retry)

    def _fast_retry(self):
        owed = self.retry_recovery()
        if owed and time.monotonic() - self._recovery_started < FAST_RETRY_WINDOW_S:
            return True
        self._recovery_timer = None
        return False

    def _reconcile_uaccess(self, seat_id, active_uid):
        auth = self.auth.get(seat_id)
        if auth is None:
            if active_uid is None:
                return
            auth = self.auth[seat_id] = SeatAuth(seat_id)
        try:
            auth.reconcile(active_uid)
        except Exception as e:
            print(f"login1-stub: uaccess reconcile failed on {seat_id}: {e!r}",
                  file=sys.stderr)
            auth.retry = (active_uid, time.monotonic() + UACCESS_RETRY_S)
        # nobody active and nothing owed: forget a seat without VTs (a
        # coordinator's seat is kept; owner None already makes the next
        # login a full grant)
        if auth.idle() and seat_id not in getattr(self, 'coordinators', {}):
            self.auth.pop(seat_id, None)

    def _write_if_changed(self, path, content):
        # Compared against what we last wrote rather than re-read: this runs on
        # every sync and the point is to touch the filesystem only when
        # something actually moved.
        if self._derived.get(path) == content:
            return
        tmp = path + '.tmp'
        try:
            with open(tmp, 'w') as f:
                f.write(content)
            os.rename(tmp, path)
            self._derived[path] = content
        except OSError as e:
            print(f"login1-stub: cannot write {path}: {e}", file=sys.stderr)
            try:
                os.unlink(tmp)
            except OSError:
                pass

    # -- VT ------------------------------------------------------------------

    def poll(self):
        """The one reconciler: the directory, then the active VT. EventDriver
        calls it on change and every RECONCILE_S; legacy mode every 250 ms."""
        self.sync()
        for co in self.coordinators.values():
            try:
                co.on_fg_changed(co.read_fg())
            except Exception as e:
                print(f"login1-stub: VT poll error: {e!r}", file=sys.stderr)
        return True


# -- VT transition coordinator --------------------------------------------------
#
# One owner per seat for the whole VT handoff. Kernel VT/DRM ownership and seat
# ACL ownership used to be two independent state machines (per-session signal
# handlers vs the registry's reconcile loop), and every fix patched one
# interleaving (Charles, 12-11). Here one object takes the signal, decides who
# is leaving and who is arriving, orders the ACL and device steps, and is the
# only thing that says which session is active.
#
# The kernel facts it rests on: SIGUSR1/SIGUSR2 don't say which VT (all
# mediated VTs are ours); during a release VT_GETSTATE still reports the
# departing VT, at acquire the new one; GLib can coalesce signals, so identity
# always comes from the foreground read, never from the signal count.

VT_WATCHDOG_MS = VT_RELEASE_ACK_MS + 2000
DEGRADED_BACKOFF_MS = (250, 500, 1000, 2000, 5000)
ACQUIRE_RESTARTS = 3


def _session_vt(o):
    return o.vtnr or o.record.vtnr or None


# The VT a session may OWN: what the login path wrote (root-written state
# file), or for the legacy synthesised record the VT it was given. A VT
# captured at TakeControl is the caller's claim and opens mediation only.
def _owned_vt(o):
    return o.record.vtnr or (o.vtnr if o.record.synthesised else None)


def _drm_first(keys):
    return sorted(keys, key=lambda k: (k[0] != DRM_MAJOR, k))


class VTTransitionCoordinator:

    def __init__(self, registry, seat_id='seat0'):
        self.registry = registry
        self.seat_id = seat_id
        self.state = 'STABLE'
        self.gen = 0
        self.active = None
        self.vt_owner = {}          # vt -> sid: the last TakeControl on that VT while in front
        self.departing = None
        self._from_vt = 0
        self._ack_timer = None
        self._watchdog = None
        self._backoff = 0
        self._srcs = []

    @property
    def auth(self):
        auth = self.registry.auth.get(self.seat_id)
        if auth is None:
            auth = self.registry.auth[self.seat_id] = SeatAuth(self.seat_id)
        return auth

    @property
    def obligations(self):
        return self.auth.obligations

    def is_stable(self):
        return self.state == 'STABLE'

    # The one per-device gate, for resume and for TakeDevice alike: a device
    # another uid's unresolved revoke covers, or whose grant hasn't landed, is
    # never handed out live, foreground or not (VTC-671-01).
    def withheld_reason(self, s, key):
        node = self.auth.node_for(key)
        if self.obligations.conflicts_device(s.sid, s.record.uid, key, node):
            return 'obligation conflict'
        if node is not None and node not in self.auth.granted.get(s.record.uid, ()):
            return 'grant not landed'
        return None

    def device_should_start_inactive(self, session, key=None):
        if not (session is self.active and self.state == 'STABLE'):
            return True
        if key is not None and self.withheld_reason(session, key):
            # owed readiness: retry_work resumes it once the gate clears
            self.registry.schedule_recovery()
            return True
        return False

    # -- signals ------------------------------------------------------------

    # Once, at daemon start, never removed: with no VT in VT_PROCESS the kernel
    # sends neither signal, and removing the pair would restore SIG_DFL (a
    # switch would then kill the daemon).
    def arm_signals(self):
        if self._srcs:
            return
        self._srcs = [unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGUSR1, self._sig_release),
                      unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGUSR2, self._sig_acquire)]

    # Always True: returning False or raising would lose the source, and the
    # kernel would then wait forever on a VT_RELDISP nobody sends.
    def _sig_release(self, *_):
        try:
            self.on_release()
        except Exception as e:
            print(f"login1-stub: VT release failed ({e!r}) — releasing VT anyway",
                  file=sys.stderr)
            self._reldisp(self._fd_for_vt(self.read_fg()), 1)
        return True

    def _sig_acquire(self, *_):
        try:
            self.on_acquire()
        except Exception as e:
            print(f"login1-stub: VT acquire failed: {e!r}", file=sys.stderr)
        return True

    # -- kernel reads -------------------------------------------------------

    def _mediated(self):
        return [o for o in self.registry.sessions.values()
                if o.record.seat == self.seat_id and o.vt_fd is not None]

    def read_fg(self):
        if fault('FG'):
            return 0
        med = self._mediated()
        return foreground_vt(med[0].vt_fd if med else None)

    def _fd_for_vt(self, vt):
        for o in self._mediated():
            if _session_vt(o) == vt:
                return o.vt_fd
        return None

    def _reldisp(self, fd, arg):
        if fd is None:
            for o in self._mediated():
                if self._reldisp(o.vt_fd, arg).ok:
                    return OK
            return Outcome(False, errno.EBADF)
        r = _ioctl_outcome('RELDISP', fd, VT_RELDISP, arg)
        if r.errno == errno.EIO:
            fresh = self._reopen_vt(fd)
            if fresh is not None:
                r = _ioctl_outcome('RELDISP', fresh, VT_RELDISP, arg)
        if r.ok:
            print(f"login1-stub: VT_RELDISP({arg}) ok")
        else:
            print(f"login1-stub: VT_RELDISP({arg}) failed: {os.strerror(r.errno)}",
                  file=sys.stderr)
        return r

    # A getty's vhangup() on a session's VT hangs up every fd open on it, ours
    # included: each VT ioctl then fails EIO, and a switch waiting on our
    # VT_RELDISP would wait forever. VT_PROCESS belongs to the VT and this
    # process, not the fd, so a fresh fd answers for it. Only re-state the
    # mode if it was lost: VT_SETMODE cancels a pending switch (vt_newvt = -1)
    # and the RELDISP it waits for would then fail EINVAL.
    def _reopen_vt(self, dead):
        o = next((x for x in self._mediated() if x.vt_fd == dead), None)
        if o is None or not o.vtnr:
            return None
        try:
            fd = open_vt(o.vtnr)
        except OSError as e:
            print(f"login1-stub: VT {o.vtnr} fd hung up, reopen failed: {e}", file=sys.stderr)
            return None
        mode = struct.pack('bbhhh', VT_PROCESS, 0, signal.SIGUSR1, signal.SIGUSR2, 0)
        try:
            if struct.unpack('bbhhh', fcntl.ioctl(fd, VT_GETMODE, bytes(8)))[0] != VT_PROCESS:
                fcntl.ioctl(fd, VT_SETMODE, mode)
        except OSError as e:
            os.close(fd)
            print(f"login1-stub: VT {o.vtnr} reopened but its mode could not be kept: {e}", file=sys.stderr)
            return None
        o.vt_fd = fd
        try:
            os.close(dead)
        except OSError:
            pass
        print(f"login1-stub: VT {o.vtnr} mediation fd was hung up — reopened")
        return fd

    # -- ownership ------------------------------------------------------------

    def owner_of(self, vt):
        if not vt:
            return None
        sessions = self.registry.sessions
        sid = self.vt_owner.get(vt)
        if sid in sessions and _owned_vt(sessions[sid]) == vt:
            return sessions[sid]
        cands = [o for o in sessions.values()
                 if o.record.seat == self.seat_id and _owned_vt(o) == vt]
        if len({o.record.uid for o in cands}) != 1:
            # none, or two users on one VT with no recorded transfer: nobody,
            # never "newest wins"
            return None
        return next((o for o in cands if o.vt_fd is not None), cands[0])

    # A TakeControl on the front VT transfers it (the user's KWin after the
    # greeter) — but only for a session the login path itself put on that VT:
    # a VT captured at TakeControl is the caller's claim, and would let a
    # background session take someone else's seat.
    def on_take_control(self, session):
        fg = self.read_fg()
        if not fg or _owned_vt(session) != fg:
            return
        self.vt_owner[fg] = session.sid
        if self.state == 'STABLE':
            self.on_fg_changed(fg)

    def on_session_removed(self, session):
        self.obligations.drop_work_for(session.sid)
        self.vt_owner = {vt: s for vt, s in self.vt_owner.items() if s != session.sid}
        if session is self.departing:
            if self.state == 'RELEASING':
                self._finish_release(self.gen)
            self.departing = None
        if session is self.active:
            self._deactivate(session, 'gone')
            self.active = None
            self._publish()
        self.registry.schedule_recovery()

    # -- release --------------------------------------------------------------

    # Isolation before anything else: the departing uid loses its ACLs before
    # master is dropped (the kernel makes the next opener of the card master),
    # then master goes and evdev clients are revoked. Failures become
    # obligations; nothing here waits on the compositor.
    def _deactivate(self, d, kind, revoke_acl=True):
        d._set_active(False)
        if self.active is d:
            self.active = None
        if revoke_acl:
            self.auth.owner, self.auth.fp = None, {}
            self.auth.revoke_uid(d.record.uid, time.monotonic() + ACL_STEP_BUDGET_S)
        paused = set()
        # A DRM fd held but never resumed can still be master: the first open
        # of a card makes it master, and an obligation is dropped once its
        # session is incoming again. Paused means not master, whatever we think.
        for key, fd in d.devices.items():
            if key[0] == DRM_MAJOR and key not in d.live and fd is not None \
                    and drm_is_master(fd) is not False and not drm_drop_master(fd).ok:
                self.obligations.add_drop_master(d.sid, key, fd, d.record.uid)
        for key in _drm_first(d.live):
            fd = d.devices.get(key)
            if key[0] == DRM_MAJOR:
                r = drm_drop_master(fd)
                vtrace(self.gen, d.sid, key, 'drop_master ' + ('ok' if r.ok else os.strerror(r.errno)))
                if not r.ok:
                    print(f"login1-stub: DROP_MASTER failed on session {d.sid}: "
                          f"{os.strerror(r.errno)} — obligation", file=sys.stderr)
                    self.obligations.add_drop_master(d.sid, key, fd, d.record.uid)
            elif key[0] == INPUT_MAJOR and fd is not None:
                r = evdev_revoke(fd)
                vtrace(self.gen, d.sid, key, 'revoke ' + ('ok' if r.ok else os.strerror(r.errno)))
                if r.ok:
                    os.close(fd)
                else:
                    print(f"login1-stub: EVIOCREVOKE failed on session {d.sid} "
                          f"{key}: {os.strerror(r.errno)} — isolation NOT established",
                          file=sys.stderr)
                    d.isolation_failed.add(key)
                    self.obligations.add_evdev_revoke(d.sid, key, fd, d.record.uid)
                d.devices[key] = None
            paused.add(key)
        # only once every device is inert: the compositor's pause handling
        # never races a device that is still live
        for key in _drm_first(paused):
            d.PauseDevice(dbus.UInt32(key[0]), dbus.UInt32(key[1]), kind)
            vtrace(self.gen, d.sid, key, f'pause emitted ({kind})')
        d.live.clear()
        return paused

    def on_release(self):
        if self.state == 'RELEASING':
            # the chord arrives twice: the kernel's own handler and the
            # compositor's Seat.SwitchTo for the same keypress
            print("login1-stub: VT release already in flight — ignoring duplicate")
            return
        fg = self.read_fg()
        if self.state == 'SWITCH_PENDING':
            # VT2→VT3→VT4: VT3 was never resumed, let it go at once
            print(f"login1-stub: VT release during a pending switch — releasing VT {fg} at once")
            self._reldisp(self._fd_for_vt(fg), 1)
            self._from_vt = fg
            return
        departing = self.owner_of(fg) if fg else self.active
        if departing is None or departing.vt_fd is None:
            print("login1-stub: VT release with no mediated owner in front — releasing")
            self.gen += 1
            if self.active is not None:
                self._deactivate(self.active, 'pause')
            self._reldisp(self._fd_for_vt(fg), 1)
            self.state, self._from_vt = 'SWITCH_PENDING', fg
            self._arm_watchdog()
            self.registry.schedule_recovery()
            return
        self.gen += 1
        self.state, self.departing, self._from_vt = 'RELEASING', departing, fg
        print(f"login1-stub: VT release requested — session {departing.sid} leaves VT {fg}")
        vtrace(self.gen, departing.sid, None, f'release VT {fg}')
        self._from_vt = fg or _session_vt(departing)
        self._arm_watchdog()
        departing.pending_acks = self._deactivate(departing, 'pause')
        if departing.pending_acks:
            gen = self.gen
            self._ack_timer = GLib.timeout_add(VT_RELEASE_ACK_MS,
                                               lambda: self._ack_timeout(gen))
        else:
            self._finish_release(self.gen)
        self.registry.schedule_recovery()

    def _ack_timeout(self, gen):
        self._ack_timer = None
        if gen == self.gen and self.state == 'RELEASING':
            print(f"login1-stub: {len(self.departing.pending_acks)} device ack(s) missing — "
                  f"releasing anyway", file=sys.stderr)
            vtrace(gen, self.departing.sid, None, 'ack deadline: ' +
                   ','.join(f'{a}:{b}' for a, b in sorted(self.departing.pending_acks)))
            self._finish_release(gen)
        return False

    def on_ack(self, session, key):
        vtrace(self.gen, session.sid, key, f'ack received (state {self.state})')
        if self.state != 'RELEASING' or session is not self.departing \
                or key not in session.pending_acks:
            print(f"login1-stub: PauseDeviceComplete{key} outside a release — dropped")
            return
        session.pending_acks.discard(key)
        if not session.pending_acks:
            self._finish_release(self.gen)

    def _finish_release(self, gen):
        if gen != self.gen or self.state != 'RELEASING':
            return
        if self._ack_timer is not None:
            GLib.source_remove(self._ack_timer)
            self._ack_timer = None
        d = self.departing
        d.pending_acks.clear()
        self._reldisp(d.vt_fd if d.vt_fd is not None else self._fd_for_vt(self._from_vt), 1)
        self.state = 'SWITCH_PENDING'
        self._arm_watchdog()

    # -- acquire --------------------------------------------------------------

    def on_acquire(self):
        fg = self.read_fg()
        if self.state == 'RELEASING':
            print("login1-stub: VT acquire while a release is pending — ignored")
            return
        if not fg:
            print("login1-stub: VT acquire with the foreground unreadable — nobody granted")
            if self.active is not None:
                self._deactivate(self.active, 'gone')
            if self.state == 'STABLE':
                self.state = 'SWITCH_PENDING'
            self._arm_watchdog()
            return
        if self.state == 'STABLE' and self.active is not None \
                and _session_vt(self.active) == fg:
            self._reldisp(self.active.vt_fd, VT_ACKACQ)
            return
        if self.state == 'STABLE' and self.active is not None:
            self._deactivate(self.active, 'gone')
        self.acquire(fg)

    def on_fg_changed(self, vt):
        if not vt or self.state == 'RELEASING':
            return
        if self.state == 'SWITCH_PENDING':
            if vt != self._from_vt:
                self.acquire(vt)
            return
        if self.state == 'DEGRADED':
            self.acquire(vt)
            return
        owner = self.owner_of(vt)
        if owner is self.active:
            return
        if self.active is not None:
            a = self.active
            if _session_vt(a) == vt:
                # a TakeControl transfer on the same VT: the user keeps their
                # ACLs when it is the same user
                print(f"login1-stub: VT {vt} transferred from session {a.sid}")
                self._deactivate(a, 'pause',
                                 revoke_acl=owner is None or owner.record.uid != a.record.uid)
            else:
                # an unmediated change: the switch already happened, nothing to wait for
                print(f"login1-stub: VT {vt} in front (unmediated) — session {a.sid} leaves")
                self._deactivate(a, 'gone')
        self.acquire(vt)

    # The kernel can move again while setfacl runs: the front VT is re-read
    # before the grant, after it, before each device step and before going
    # active. A stale acquisition is dropped at the first boundary that sees
    # the move, and what it already did (grants, master, reopened fds) is
    # undone as release input, never left behind untracked.
    def acquire(self, fg, _restarts=0):
        self._cancel_timers()
        self.gen += 1
        gen = self.gen
        self.obligations.drop_stale_work(gen)
        self.departing = None
        incoming = self.owner_of(fg)
        # one owner: anyone else still active, or still holding live devices
        # (a re-exec, a missed signal), is released first
        for o in list(self.registry.sessions.values()):
            if o is not incoming and o.record.seat == self.seat_id and (o.live or o is self.active):
                self._deactivate(o, 'gone')
        self.state = 'STABLE'
        if incoming is None:
            self.active = None
            print(f"login1-stub: VT {fg} acquired — no session owns it")
            self._publish()
            return
        if not self._still(fg):
            return self._restart(incoming, _restarts)
        print(f"login1-stub: VT {fg} acquired — session {incoming.sid} (uid "
              f"{incoming.record.uid})")
        vtrace(gen, incoming.sid, None, f'acquire VT {fg}')
        uid = incoming.record.uid
        withhold = self.auth.withheld_for(uid)
        bad = self.auth.grant_uid(uid, time.monotonic() + ACL_STEP_BUDGET_S, withhold)
        if not self._still(fg):
            return self._restart(incoming, _restarts)
        for n in sorted(set(bad) | withhold):
            self.obligations.add_work(gen, 'grant', incoming.sid, n)
        self.auth.adopt_owner(uid)
        if incoming.vt_fd is not None:
            self._reldisp(incoming.vt_fd, VT_ACKACQ)
        self.obligations.resolve_master_for(incoming.sid, keep=incoming.released)
        for key in _drm_first(incoming.devices):
            if not self._still(fg):
                return self._restart(incoming, _restarts)
            self._ready_device(incoming, key, gen)
        if not self._still(fg):
            return self._restart(incoming, _restarts)
        self.active = incoming
        incoming._set_active(True)
        vtrace(gen, incoming.sid, None, 'active')
        self._publish()
        self.registry.schedule_recovery()

    def _still(self, fg):
        return self.read_fg() == fg

    def _restart(self, abandoned, restarts):
        print(f"login1-stub: VT moved during the acquire of session {abandoned.sid} — "
              f"abandoned", file=sys.stderr)
        self._deactivate(abandoned, 'pause')
        fg = self.read_fg()
        if fg and restarts < ACQUIRE_RESTARTS:
            return self.acquire(fg, restarts + 1)
        self.state = 'SWITCH_PENDING'
        self._from_vt = 0
        self._arm_watchdog()

    # -- watchdog -------------------------------------------------------------

    def _cancel_timers(self):
        for name in ('_ack_timer', '_watchdog'):
            t = getattr(self, name)
            if t is not None:
                GLib.source_remove(t)
                setattr(self, name, None)
        self._backoff = 0

    def _arm_watchdog(self, ms=VT_WATCHDOG_MS):
        if self._watchdog is not None:
            GLib.source_remove(self._watchdog)
        self._watchdog = GLib.timeout_add(ms, self._on_watchdog)

    # Every transient state ends here at the latest. Re-release if the kernel
    # may still be waiting on us; take whatever is in front once it can be
    # read (the departing VT itself if the switch never happened). Neither
    # possible: DEGRADED — no grants, nobody active, retried on a backoff.
    def _on_watchdog(self):
        self._watchdog = None
        if self.state == 'STABLE':
            return False
        if self.state == 'RELEASING':
            self._finish_release(self.gen)
        fg = self.read_fg()
        if fg:
            print(f"login1-stub: VT watchdog — VT {fg} in front, settling "
                  f"(was {self.state})", file=sys.stderr)
            self.acquire(fg)
            return False
        r = self._reldisp(self._fd_for_vt(self._from_vt), 1)
        if not r.ok and self.state != 'DEGRADED':
            print("login1-stub: VT DEGRADED — foreground unreadable and VT_RELDISP "
                  "failing; no grants until it clears", file=sys.stderr)
            self.state = 'DEGRADED'
        ms = DEGRADED_BACKOFF_MS[min(self._backoff, len(DEGRADED_BACKOFF_MS) - 1)]
        self._backoff += 1
        self._watchdog = GLib.timeout_add(ms, self._on_watchdog)
        return False

    # The device-readiness gate: ResumeDevice only for a device whose node is
    # granted to this uid, with no other user's unresolved obligation on it,
    # and whose own step (SET_MASTER / fresh open) succeeded.
    def _ready_device(self, s, key, gen):
        if key in s.live or key in s.released:
            return
        why = self.withheld_reason(s, key)
        if why:
            self.obligations.add_work(gen, 'resume', s.sid, list(key))
            print(f"login1-stub: {key} for session {s.sid} withheld (not authorized yet)")
            vtrace(gen, s.sid, key, 'withheld: ' + why)
            return
        major, minor = key
        if major == DRM_MAJOR:
            fd = s.devices.get(key)
            r = drm_set_master(fd) if fd is not None else Outcome(False, errno.EBADF)
            vtrace(gen, s.sid, key, 'set_master ' + ('ok' if r.ok else os.strerror(r.errno)))
            if not r.ok:
                self.obligations.add_work(gen, 'set_master', s.sid, list(key))
                print(f"login1-stub: SET_MASTER failed for session {s.sid}: "
                      f"{os.strerror(r.errno)} — DRM stays paused", file=sys.stderr)
                return
        elif major == INPUT_MAJOR:
            old = s.devices.get(key)
            if old is not None:
                evdev_revoke(old)
                os.close(old)
                s.devices[key] = None
            fd, r = open_device(major, minor)
            vtrace(gen, s.sid, key, 'reopen ' + ('ok' if r.ok else os.strerror(r.errno)))
            if not r.ok:
                self.obligations.add_work(gen, 'reopen', s.sid, list(key))
                print(f"login1-stub: reopening {key} failed: {os.strerror(r.errno)}",
                      file=sys.stderr)
                return
            s.devices[key] = fd
            s.isolation_failed.discard(key)
        fd = s.devices.get(key)
        if fd is None:
            return
        s.ResumeDevice(dbus.UInt32(major), dbus.UInt32(minor), dbus.types.UnixFd(fd))
        vtrace(gen, s.sid, key, f'resume emitted fd={fd}')
        s.live.add(key)

    def retry_work(self):
        a = self.active
        if self.state != 'STABLE' or a is None:
            return
        items = [w for w in self.obligations.work() if w['sid'] == a.sid]
        # work isn't carried across a re-exec: a paused device of the active
        # session is owed readiness whether or not a record says so
        if not items and set(a.devices) <= a.live:
            return
        self.obligations.drop_work_for(a.sid)
        uid = a.record.uid
        grants = [w['target'] for w in items if w['kind'] == 'grant']
        if grants:
            withhold = self.auth.withheld_for(uid)
            bad = self.auth.grant_uid(uid, time.monotonic() + ACL_STEP_BUDGET_S,
                                      withhold, [n for n in grants if os.path.exists(n)])
            for n in sorted((set(bad) | withhold) & set(grants)):
                self.obligations.add_work(self.gen, 'grant', a.sid, n)
            self.auth.adopt_owner(uid)
        for key in _drm_first(a.devices):
            self._ready_device(a, key, self.gen)

    # A session's ACTIVE= comes from its state file at registration; only the
    # coordinator decides who is active on its seat.
    def _settle_active(self):
        for o in list(self.registry.sessions.values()):
            if o.record.seat == self.seat_id and o is not self.active and o.active:
                o._set_active(False)

    def _publish(self):
        self._settle_active()
        reg = self.registry
        reg._write_derived()
        if reg.seat is not None and reg.seat.seat_id == self.seat_id:
            sid, path = reg.active_session_for_seat(self.seat_id)
            reg.seat.PropertiesChanged(SEAT_IFACE, {
                'ActiveSession': dbus.Struct(
                    (dbus.String(sid), dbus.ObjectPath(path)), signature='so'),
            }, [])


# -- event sources (#644) -----------------------------------------------------
# A fixed handful of fds for the whole daemon, never one per session or
# process: per-object fds in the GLib loop were the shape of both prior CPU-spin
# incidents. These classes hold an fd and know how to read it; EventDriver owns
# the GLib side and the only teardown path.

class InotifyWatch:
    IN_MODIFY = 0x2
    IN_CLOSE_WRITE = 0x8
    IN_MOVED_FROM = 0x40
    IN_MOVED_TO = 0x80
    IN_CREATE = 0x100
    IN_DELETE = 0x200
    IN_DELETE_SELF = 0x400
    IN_MOVE_SELF = 0x800
    IN_Q_OVERFLOW = 0x4000
    IN_IGNORED = 0x8000
    IN_ONLYDIR = 0x1000000
    _EV = struct.Struct('iIII')

    def __init__(self):
        import ctypes
        self._libc = ctypes.CDLL(None, use_errno=True)
        fd = self._libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0:
            e = ctypes.get_errno()
            raise OSError(e, os.strerror(e))
        self.fd = fd

    def add(self, path, mask):
        wd = self._libc.inotify_add_watch(self.fd, os.fsencode(path), mask)
        return wd if wd >= 0 else None

    def rm(self, wd):
        self._libc.inotify_rm_watch(self.fd, wd)

    def drain(self, max_bytes=4 * 65536):
        out, total = [], 0
        while total < max_bytes:
            # the kernel only hands out whole events: the buffer must fit one
            # with a NAME_MAX name
            try:
                buf = os.read(self.fd, max(min(65536, max_bytes - total), 16 + 256))
            except BlockingIOError:
                break
            if not buf:
                break
            total += len(buf)
            off = 0
            while off + self._EV.size <= len(buf):
                wd, mask, _cookie, ln = self._EV.unpack_from(buf, off)
                off += self._EV.size
                name = buf[off:off + ln].split(b'\0', 1)[0].decode(errors='replace')
                off += ln
                out.append((wd, mask, name))
        return out

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


class VtNotify:
    def __init__(self, path):
        self.fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)

    # The seek+read is also what re-arms sysfs_notify: an unread notification
    # stays pending and the watch dispatches forever.
    def ack(self):
        os.lseek(self.fd, 0, os.SEEK_SET)
        return os.read(self.fd, 64).decode(errors='replace').strip()

    @staticmethod
    def is_sysfs(path):
        try:
            real = os.path.realpath(path)
            with open('/proc/self/mountinfo') as f:
                mounts = []
                for line in f:
                    left, _, right = line.partition(' - ')
                    mounts.append((left.split()[4], right.split()[0]))
        except (OSError, IndexError):
            return False
        best, fstype = '', None
        for mnt, fs in mounts:
            if (real == mnt or real.startswith(mnt.rstrip('/') + '/')) and len(mnt) >= len(best):
                best, fstype = mnt, fs
        return fstype == 'sysfs'

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


# GLib cannot watch SIGCHLD (g_unix_signal_source_new asserts on it, glib
# 2.88), so a self-pipe carries it. The handler never waits on anything:
# waitpid(-1) would steal the status subprocess.run is waiting for.
class ChildPipe:
    def __init__(self):
        self.fd, self._w = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)

    def _on_signal(self, signum, frame):
        try:
            os.write(self._w, b'x')
        except (BlockingIOError, OSError):
            pass

    def install(self):
        signal.signal(signal.SIGCHLD, self._on_signal)

    def uninstall(self):
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)

    def drain(self):
        n = 0
        while True:
            try:
                b = os.read(self.fd, 512)
            except BlockingIOError:
                break
            if not b:
                break
            n += len(b)
        return n

    def close(self):
        for attr in ('fd', '_w'):
            fd = getattr(self, attr)
            if fd is not None:
                os.close(fd)
                setattr(self, attr, None)


RECONCILE_S = float(os.environ.get('SCHEMA_LOGIND_RECONCILE_S', '10'))
SPIN_LIMIT = int(os.environ.get('SCHEMA_LOGIND_SPIN_LIMIT', '50'))
AGG_LIMIT = 20          # syncs in one second ...
AGG_SECS = 5            # ... for this many seconds running = not converging
MIN_DEADLINE_MS = 250   # never faster than the old tick, whatever the deadline says
SYNC_GAP_MS = 20        # event-triggered syncs at most 50/s: bounded work under a storm or a loop
REPORT_S = 3600
_DIR_MASK = (InotifyWatch.IN_CREATE | InotifyWatch.IN_DELETE | InotifyWatch.IN_MOVED_TO
             | InotifyWatch.IN_MOVED_FROM | InotifyWatch.IN_CLOSE_WRITE
             | InotifyWatch.IN_DELETE_SELF | InotifyWatch.IN_MOVE_SELF
             | InotifyWatch.IN_ONLYDIR)
_GONE = InotifyWatch.IN_DELETE_SELF | InotifyWatch.IN_MOVE_SELF | InotifyWatch.IN_IGNORED


# Wakes registry.poll() on change instead of every 250 ms (#644). Events only
# say "look again"; poll() stays the one reconciler and the 10 s safety net
# stays the authority (leader death has no event by design). Any source that
# misbehaves drops the whole daemon back to the old 250 ms tick via
# enter_legacy(), the only teardown path, until the next re-exec.
class EventDriver:

    def __init__(self, registry, vt_path=None, dirs=None, linger=None):
        self.registry = registry
        self.vt_path = vt_path or ACTIVE_VT_PATH
        self.dirs = tuple(dirs or (SESSIONS_DIR, UDEV_DATA_DIR))
        self.linger = linger or LINGER_DIR
        self.mode = None
        self.counters = {'syncs': 0, 'noop_syncs': 0, 'poll_ms': 0.0}
        self._sources = {}
        self._idle = self._deadline = self._reconcile = self._legacy = None
        self._ino = self._vt = self._child = None
        self._wd = {}           # wd -> (role, path); role essential|linger|parent
        self._spin = {}         # source -> (window start, count)
        self._agg = [0.0, 0, 0]  # window start, syncs in it, hot windows in a row
        self._reported = time.monotonic()
        self._last_sync = 0.0

    def start(self):
        if not VtNotify.is_sysfs(self.vt_path):
            self.enter_legacy('no sysfs VT at %s' % self.vt_path)
            return self.mode
        try:
            self._ino = InotifyWatch()
            # A dir that does not exist yet (udev not up) is picked up when its
            # parent reports it, else by the reconcile; once watched, losing it
            # is handled at once.
            self._watch_missing()
            parent = os.path.dirname(self.linger)
            wd = self._ino.add(parent, InotifyWatch.IN_CREATE | InotifyWatch.IN_MOVED_TO
                               | InotifyWatch.IN_ONLYDIR)
            if wd is not None:
                self._wd[wd] = ('parent', parent)
            self._watch_linger()
            self._vt = VtNotify(self.vt_path)
            self._vt.ack()
            self._child = ChildPipe()
            self._child.install()
        except OSError as e:
            self.enter_legacy('event setup failed: %s' % e)
            return self.mode
        self.mode = 'event'
        self.registry.resync = self.resync
        self._sources['inotify'] = GLib.io_add_watch(
            self._ino.fd, GLib.PRIORITY_DEFAULT, GLib.IO_IN, self._on_inotify)
        # IO_IN never: a sysfs attribute is always readable
        self._sources['vt'] = GLib.io_add_watch(
            self._vt.fd, GLib.PRIORITY_DEFAULT, GLib.IO_PRI | GLib.IO_ERR, self._on_vt)
        self._sources['child'] = GLib.io_add_watch(
            self._child.fd, GLib.PRIORITY_DEFAULT, GLib.IO_IN, self._on_child)
        self._reconcile = GLib.timeout_add(int(RECONCILE_S * 1000), self._on_reconcile)
        self.request_sync()
        return self.mode

    def _watch(self, path, role):
        wd = self._ino.add(path, _DIR_MASK)
        if wd is None:
            raise OSError(errno.ENOENT, 'cannot watch %s' % path)
        self._wd[wd] = (role, path)

    def _watch_missing(self):
        have = {p for r, p in self._wd.values() if r == 'essential'}
        parents = {p for r, p in self._wd.values() if r == 'parent'}
        for d in self.dirs:
            if d in have:
                continue
            if os.path.isdir(d):
                self._watch(d, 'essential')
                continue
            # udev not up yet: its data dir appears in moments, and uaccess
            # must follow at once, not at the 10 s reconcile.
            parent = os.path.dirname(d)
            if parent not in parents:
                wd = self._ino.add(parent, InotifyWatch.IN_CREATE | InotifyWatch.IN_MOVED_TO
                                   | InotifyWatch.IN_ONLYDIR)
                if wd is not None:
                    self._wd[wd] = ('parent', parent)
                    parents.add(parent)

    def _watch_linger(self):
        if self._ino is None or any(r == 'linger' for r, _ in self._wd.values()):
            return
        wd = self._ino.add(self.linger, _DIR_MASK)
        if wd is not None:
            self._wd[wd] = ('linger', self.linger)

    # -- wake sources ---------------------------------------------------------

    def _spinning(self, name):
        now = time.monotonic()
        start, n = self._spin.get(name, (now, 0))
        if now - start >= 1.0:
            start, n = now, 0
        self._spin[name] = (start, n + 1)
        if n + 1 > SPIN_LIMIT:
            self.enter_legacy('%s spinning' % name)
            return True
        return False

    def _count(self, name):
        self.counters['src:' + name] = self.counters.get('src:' + name, 0) + 1

    def _on_inotify(self, fd, cond):
        if self.mode != 'event':
            return False
        self._count('inotify')
        events = self._ino.drain()
        if not events:
            return not self._spinning('inotify')
        wake = False
        for wd, mask, name in events:
            role, path = self._wd.get(wd, (None, None))
            if role == 'parent':
                # the parent (/var/lib/systemd) sees every daemon's state dir
                # come and go; only ours are news
                if os.path.join(path, name) == self.linger:
                    self._watch_linger()
                    wake = True
                elif os.path.join(path, name) in self.dirs:
                    try:
                        self._watch_missing()
                    except OSError as e:
                        self.enter_legacy('cannot watch: %s' % e)
                        return False
                    wake = True
                continue
            wake = True
            if role and mask & _GONE:
                del self._wd[wd]
                # a moved dir keeps its watch in the kernel, reporting from
                # wherever it went
                if mask & InotifyWatch.IN_MOVE_SELF:
                    self._ino.rm(wd)
                if role == 'essential':
                    try:
                        self._watch(path, 'essential')
                    except OSError as e:
                        self.enter_legacy('lost watch on %s: %s' % (path, e))
                        return False
        if wake:
            self.request_sync()
        return True

    def _on_vt(self, fd, cond):
        if self.mode != 'event':
            return False
        self._count('vt')
        # ack before anything can return early: an unread sysfs notification
        # stays pending and re-dispatches forever. POLLERR comes with every
        # sysfs_notify, so IO_ERR alone is not a failure; a failed read is.
        try:
            self._vt.ack()
        except OSError as e:
            self.enter_legacy('vt read failed: %s' % e)
            return False
        if self._spinning('vt'):
            return False
        self.request_sync()
        return True

    def _on_child(self, fd, cond):
        if self.mode != 'event':
            return False
        self._count('child')
        if not self._child.drain():
            return not self._spinning('child')
        self.request_sync()
        return True

    def _on_reconcile(self):
        self._count('reconcile')
        try:
            self._watch_missing()
        except OSError as e:
            self.enter_legacy('cannot watch: %s' % e)
            return False
        self._watch_linger()
        # The safety net is the only leader-death reaper: an exception escaping
        # here would make GLib drop this timer for good.
        try:
            self.sync_now()
        except Exception as e:
            print('login1-stub: reconcile failed: %r' % e, file=sys.stderr)
        try:
            if self.registry.recovery_owed():
                self.registry.retry_recovery()
        except Exception as e:
            print('login1-stub: recovery failed: %r' % e, file=sys.stderr)
        if self.mode == 'event' and time.monotonic() - self._reported >= REPORT_S:
            self._reported = time.monotonic()
            print('login1-stub: event counters %s' % self._report())
        return self.mode == 'event'

    def _on_deadline(self):
        self._deadline = None
        self._count('deadline')
        self.sync_now()
        return False

    # -- the one reconciler ---------------------------------------------------

    def request_sync(self):
        if self.mode != 'event' or self._idle is not None:
            return
        wait = SYNC_GAP_MS - (time.monotonic() - self._last_sync) * 1000
        self._idle = (GLib.idle_add(self._run_idle) if wait <= 0
                      else GLib.timeout_add(int(wait) + 1, self._run_idle))

    # Not sync_now: a D-Bus caller must not read the VT, emit from inside its
    # call, or count toward the convergence trip.
    def resync(self):
        self.registry.sync()
        if self.mode == 'event':
            self._arm_deadline()

    def _run_idle(self):
        self._idle = None
        self.sync_now()
        return False

    def sync_now(self):
        before = self.registry.fingerprint()
        t = time.monotonic()
        self.registry.poll()
        now = self._last_sync = time.monotonic()
        self.counters['syncs'] += 1
        self.counters['poll_ms'] += (now - t) * 1000
        changed = self.registry.fingerprint() != before
        if not changed:
            self.counters['noop_syncs'] += 1
        if self.mode != 'event':
            return
        if now - self._agg[0] >= 1.0:
            self._agg[2] = self._agg[2] + 1 if self._agg[1] > AGG_LIMIT else 0
            self._agg[0], self._agg[1] = now, 0
        # Only syncs that changed state count: a feedback loop keeps changing
        # it, a udev storm (coldplug, udevadm trigger) does not and is already
        # rate-capped.
        if changed:
            self._agg[1] += 1
        if self._agg[2] >= AGG_SECS:
            self.enter_legacy('sync not converging')
            return
        self._arm_deadline()

    def _arm_deadline(self):
        if self._deadline is not None:
            GLib.source_remove(self._deadline)
            self._deadline = None
        due = self.registry.next_deadline()
        if due is None:
            return
        ms = max(MIN_DEADLINE_MS, int((due - time.monotonic()) * 1000) + 1)
        self._deadline = GLib.timeout_add(ms, self._on_deadline)

    # -- fallback -------------------------------------------------------------

    def _report(self):
        return ' '.join('%s=%s' % (k, round(v, 1) if isinstance(v, float) else v)
                        for k, v in sorted(self.counters.items()))

    def enter_legacy(self, reason):
        if self.mode == 'legacy':
            return
        self.mode = 'legacy'
        for sid in list(self._sources.values()) + [self._idle, self._deadline, self._reconcile]:
            if sid is not None:
                GLib.source_remove(sid)
        self._sources.clear()
        self._idle = self._deadline = self._reconcile = None
        if self._child is not None:
            self._child.uninstall()
        for w in (self._ino, self._vt, self._child):
            if w is not None:
                w.close()
        self._ino = self._vt = self._child = None
        self._wd.clear()
        self._legacy = GLib.timeout_add(VT_POLL_MS, self.registry.poll)
        print('login1-stub: event sources off (%s) — %d ms tick; %s'
              % (reason, VT_POLL_MS, self._report()), file=sys.stderr)


USER_GRACE_S = 30
USER_RECHECK_S = 0.25   # a short-lived state no event reports: the old tick
USER_STOP_TIMEOUT_S = 20
USER_BACKOFF_S = (1, 2, 4, 8, 16, 32, 60)
USER_CRASH_LIMIT = 5
USER_CRASH_WINDOW_S = 300


# One schema-user per user with a session or a linger file. Driven from
# SessionRegistry.sync(), for the same reason the registry is: no child watch,
# no pidfd, nothing per-child held open in the GLib loop. SIGCHLD (via
# EventDriver's self-pipe) and the deadline reconcile() returns only say when
# to look. Liveness is a waitpid(WNOHANG) per sync for our own children; an
# instance adopted from an earlier logind is checked by its /proc start ticks
# instead, which also guards every signal against a recycled pid.
class UserSupervisors:

    def __init__(self):
        self.state = {}         # uid -> dict, see _st()
        self.killed = set()     # pids _start cgroup-killed: waited on so ours never linger as zombies

    def _st(self, uid):
        return self.state.setdefault(uid, {
            'pid': None, 'start': None, 'absent_since': None, 'term_at': None,
            'crashes': [], 'next_start': 0, 'gave_up': False,
            'stopping': False, 'killed': False, 'held': False,
        })

    def pid(self, uid):
        st = self.state.get(uid)
        return st['pid'] if st else None

    def adopt(self):
        # An instance that exited just before a re-exec is a zombie of this
        # image, invisible in cgroup.procs; nothing else would ever reap it.
        try:
            while os.waitpid(-1, os.WNOHANG)[0] > 0:
                pass
        except ChildProcessError:
            pass
        for uid, pid in find_user_supervisors().items():
            start = proc_starttime_ticks(pid)
            if start is None:
                continue
            st = self._st(uid)
            st['pid'], st['start'] = pid, start
            print(f"login1-stub: schema-user uid={uid} pid={pid} adopted")

    # None while alive, else a wait status. An instance an earlier logind
    # started is not our child and has none; its clean exit unlinks ctl.sock
    # (engine_release) and a crash leaves it, so that stands in for 0 / -1.
    def _exit_status(self, uid, st):
        pid = st['pid']
        try:
            got, status = os.waitpid(pid, os.WNOHANG)
            return status if got == pid else None
        except ChildProcessError:
            if proc_starttime_ticks(pid) == st['start']:
                return None
            sock = f'{RUN_USER_DIR}/{uid}/schema-user/ctl.sock'
            return -1 if os.path.exists(sock) else 0

    def _signal(self, st, sig):
        if proc_starttime_ticks(st['pid']) == st['start']:
            try:
                os.kill(st['pid'], sig)
            except OSError:
                pass

    def _crashed(self, uid, st, now):
        st['crashes'] = [t for t in st['crashes']
                         if now - t < USER_CRASH_WINDOW_S] + [now]
        n = len(st['crashes'])
        if n >= USER_CRASH_LIMIT:
            st['gave_up'] = True
            print(f"login1-stub: schema-user uid={uid} crashed {n} times in "
                  f"{USER_CRASH_WINDOW_S} s — giving up until next login",
                  file=sys.stderr)
            return
        delay = USER_BACKOFF_S[min(n - 1, len(USER_BACKOFF_S) - 1)]
        st['next_start'] = now + delay
        print(f"login1-stub: schema-user uid={uid} exited — restart in {delay} s",
              file=sys.stderr)

    def _start(self, uid, st, now):
        if st['gave_up'] or now < st['next_start']:
            return
        if user_supervisor_disabled():
            if not st['held']:
                st['held'] = True
                print(f"login1-stub: schema-user uid={uid} not started: kill switch")
            return
        try:
            pwd.getpwuid(uid)
        except KeyError:
            return
        # Leftovers of an instance that died unseen (while logind was down):
        # kill them and start on a later tick, once the tree is empty.
        if user_cgroup_populated(uid):
            self.killed |= user_cgroup_pids(uid)
            kill_user_cgroup(uid)
            # Emptying a cgroup raises no event we watch, and the pids need not
            # be our children (no SIGCHLD): ask the deadline to look again.
            st['next_start'] = now + USER_RECHECK_S
            return
        ensure_runtime_dir(uid)
        # A dead instance's tree has controllers enabled for its children, and
        # cgroup v2 refuses a process in such a cgroup (EBUSY): start from an
        # empty user@ every time.
        remove_user_cgroup(uid)
        delegated = delegate_user_cgroup(uid) is not None
        try:
            pid = spawn_user_supervisor(uid, delegated)
        except OSError as e:
            print(f"login1-stub: schema-user uid={uid} spawn failed: {e}",
                  file=sys.stderr)
            self._crashed(uid, st, now)
            return
        st['pid'], st['start'] = pid, proc_starttime_ticks(pid)
        print(f"login1-stub: schema-user uid={uid} started pid={pid}")

    # An instance adoption missed is still our child when _start kills it,
    # and no state entry would ever wait on it. Only pids that were in the
    # user's tree, and only while they stay ours: a pid is not reused before
    # it is reaped, so this never takes another child's status.
    def _reap_killed(self):
        for pid in list(self.killed):
            try:
                got, status = os.waitpid(pid, os.WNOHANG)
                if got == 0:
                    continue
                print(f"login1-stub: reaped pid={pid} from a killed user tree "
                      f"(status {status:#x})", file=sys.stderr)
            except ChildProcessError:
                pass
            self.killed.discard(pid)

    def reconcile(self, session_uids, now=None):
        now = time.monotonic() if now is None else now
        self._reap_killed()
        wanted = (set(session_uids) | linger_uids()) - {0}
        for uid in wanted | set(self.state):
            st = self._st(uid)
            status = self._exit_status(uid, st) if st['pid'] else None
            if status is not None:
                st['pid'] = None
                if st['stopping']:
                    # schema-user stopped its own services; what is left is not
                    # its (podman exec scopes): systemd's user@U stop takes them
                    # too. Their dirs go at the next _start, once empty.
                    if user_cgroup_populated(uid):
                        self.killed |= user_cgroup_pids(uid)
                        kill_user_cgroup(uid)
                    remove_user_cgroup(uid)
                    del self.state[uid]
                    print(f"login1-stub: schema-user uid={uid} stopped")
                    continue
                # schema-user exits 0 only after an ordered stop on SIGTERM or
                # SIGINT: PID 1 shutting down, or someone stopping it on purpose.
                # Restarting it there would spawn a fresh one mid-shutdown.
                if os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0:
                    st['gave_up'] = True
                    print(f"login1-stub: schema-user uid={uid} exited cleanly — "
                          f"not restarting until next login")
                    continue
                # Its services outlive it (it was their subreaper) and would run
                # unsupervised, then twice once the next instance starts them.
                kill_user_cgroup(uid)
                self._crashed(uid, st, now)
            if (st['stopping'] and not st['killed']
                    and now - st['term_at'] >= USER_STOP_TIMEOUT_S):
                st['killed'] = True
                kill_user_cgroup(uid)
            if uid in wanted:
                st['absent_since'] = None
                if st['pid'] is None:
                    self._start(uid, st, now)
            elif st['pid'] is None:
                # Forgetting resets gave_up: the next login starts fresh.
                del self.state[uid]
            elif not st['stopping']:
                if st['absent_since'] is None:
                    st['absent_since'] = now
                elif now - st['absent_since'] >= USER_GRACE_S:
                    self._signal(st, signal.SIGTERM)
                    st['stopping'], st['term_at'] = True, now
        return self._next_deadline(now)

    # What the event loop arms its one timer for; None means nothing is
    # waiting on the clock and only an event or the safety net wakes us.
    def _next_deadline(self, now):
        due = []
        for st in self.state.values():
            if st['stopping']:
                if not st['killed']:
                    due.append(st['term_at'] + USER_STOP_TIMEOUT_S)
                elif st['pid'] is not None:
                    # SIGKILLed: gone in moments, but an adopted pid sends no SIGCHLD.
                    due.append(now + USER_RECHECK_S)
            elif st['absent_since'] is not None:
                due.append(st['absent_since'] + USER_GRACE_S)
            if st['pid'] is None and not st['gave_up'] and st['next_start'] > now:
                due.append(st['next_start'])
        return min(due) if due else None


class Login1User(dbus.service.Object):
    def __init__(self, bus, uid=1000, registry=None):
        self.uid = uid
        self.registry = registry
        self.path = user_path_for(uid)
        dbus.service.Object.__init__(self, bus, self.path)
        print(f"login1-stub: Registered User at {self.path}")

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
        if interface_name == 'org.freedesktop.login1.User' or not interface_name:
            uid = getattr(self, 'uid', 1000)
            username = get_username_for_uid(uid)
            gid = get_gid_for_uid(uid)
            display = self.registry.display_session_path(uid) if self.registry \
                else session_path_for(LEGACY_SESSION_ID)
            state = 'active' if (self.registry is None
                                 or self.registry.user_is_active(uid)) else 'online'
            return {
                'UID': dbus.UInt32(uid),
                'GID': dbus.UInt32(gid),
                'Name': dbus.String(username),
                'Display': dbus.ObjectPath(display),
                'State': dbus.String(state),
                'Linger': dbus.Boolean(uid in linger_uids()),
            }
        return {}

class Login1Seat(dbus.service.Object):
    def __init__(self, bus, registry=None, seat_id='seat0'):
        self.seat_id = seat_id
        self.registry = registry
        self.path = '/org/freedesktop/login1/seat/' + seat_id
        dbus.service.Object.__init__(self, bus, self.path)
        print(f"login1-stub: Registered Seat at {self.path}")

    @dbus.service.signal('org.freedesktop.DBus.Properties', signature='sa{sv}as')
    def PropertiesChanged(self, interface, changed, invalidated):
        pass

    @dbus.service.method('org.freedesktop.login1.Seat', in_signature='u', out_signature='',
                         sender_keyword='sender')
    def SwitchTo(self, vtnr, sender=None):
        if not caller_authorized(self._connection, sender):
            print(f"login1-stub: DENY SwitchTo({vtnr}) from "
                  f"uid={caller_uid(self._connection, sender)}", file=sys.stderr)
            raise dbus.exceptions.DBusException(
                "Not the active session owner",
                name='org.freedesktop.login1.AccessDenied')
        print(f"login1-stub: Seat.SwitchTo({vtnr}) requested")
        if not vt_activate(int(vtnr)):
            raise dbus.exceptions.DBusException(
                f"VT_ACTIVATE({vtnr}) failed",
                name='org.freedesktop.login1.FailedToSwitch')

    # Compat: single-seat box, so Seat.ActivateSession is a true no-op (the one
    # session is always active) and Terminate is a logged no-op.
    @dbus.service.method('org.freedesktop.login1.Seat', in_signature='s', out_signature='')
    def ActivateSession(self, session_id):
        print(f"login1-stub: Seat.ActivateSession({session_id}) (no-op; single seat)")

    @dbus.service.method('org.freedesktop.login1.Seat', in_signature='', out_signature='')
    def Terminate(self):
        print("login1-stub: Seat.Terminate() (no-op; not managed here)")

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
        if interface_name == 'org.freedesktop.login1.Seat' or not interface_name:
            sid, path = (self.registry.active_session_for_seat(self.seat_id)
                         if self.registry
                         else (LEGACY_SESSION_ID, session_path_for(LEGACY_SESSION_ID)))
            sessions = (self.registry.sessions_for_seat(self.seat_id)
                        if self.registry else [])
            return {
                'Id': dbus.String(self.seat_id),
                'ActiveSession': dbus.Struct((dbus.String(sid), dbus.ObjectPath(path)), signature='so'),
                'Sessions': dbus.Array(
                    [dbus.Struct((dbus.String(s), dbus.ObjectPath(p)), signature='so')
                     for s, p in sessions], signature='(so)'),
                'CanMultiSession': dbus.Boolean(True),
                'CanTTY': dbus.Boolean(True),
                'CanGraphical': dbus.Boolean(True),
            }
        return {}

class Login1Manager(dbus.service.Object):
    def __init__(self, bus, registry=None):
        dbus.service.Object.__init__(self, bus, '/org/freedesktop/login1')
        self.registry = registry
        print("login1-stub: Registered Manager at /org/freedesktop/login1")

    @property
    def session(self):
        """The session a caller means when it does not name one."""
        return self.registry.primary() if self.registry else None

    def _lookup(self, session_id):
        obj = self.registry.find(str(session_id)) if self.registry else None
        if obj is None:
            raise dbus.exceptions.DBusException(
                "No session '%s'" % session_id,
                name='org.freedesktop.login1.NoSuchSession')
        return obj

    # -- session lifecycle signals ------------------------------------------

    @dbus.service.signal(MANAGER_IFACE, signature='so')
    def SessionNew(self, session_id, path):
        pass

    @dbus.service.signal(MANAGER_IFACE, signature='so')
    def SessionRemoved(self, session_id, path):
        pass

    @dbus.service.signal(MANAGER_IFACE, signature='uo')
    def UserNew(self, uid, path):
        pass

    @dbus.service.signal(MANAGER_IFACE, signature='uo')
    def UserRemoved(self, uid, path):
        pass

    # loginctl lock-session/unlock-session route through the Manager, not the
    # Session object. Before these existed dbus-python raised UnknownMethod as
    # an unhandled traceback, so `loginctl lock-session` failed outright.
    def _relay_lock(self, member, sender, session_id=None):
        # Gate here and emit directly: going through Session.Lock()/Unlock()
        # would re-gate with no sender, which refuses everyone, root included.
        if session_id:
            obj = self._lookup(session_id)
            authz_check(self._connection, sender, member + "Session", obj._owner())
            obj._emit_bare_signal(member)
            return
        authz_check(self._connection, sender, member + "Sessions")
        targets = list(self.registry.sessions.values()) if self.registry else []
        if not targets:
            raise dbus.exceptions.DBusException(
                "No session", name='org.freedesktop.login1.NoSuchSession')
        for obj in targets:
            obj._emit_bare_signal(member)

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='s', out_signature='', sender_keyword='sender')
    def LockSession(self, session_id, sender=None):
        self._relay_lock('Lock', sender, session_id)

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='s', out_signature='', sender_keyword='sender')
    def UnlockSession(self, session_id, sender=None):
        self._relay_lock('Unlock', sender, session_id)

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='', out_signature='', sender_keyword='sender')
    def LockSessions(self, sender=None):
        self._relay_lock('Lock', sender)

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='', out_signature='', sender_keyword='sender')
    def UnlockSessions(self, sender=None):
        self._relay_lock('Unlock', sender)

    # Compat stubs: methods KDE/loginctl may call that this stub does not
    # faithfully back. Accepting them keeps clients from crashing on
    # UnknownMethod; they are deliberate no-ops (single-seat box, and the stub
    # does not own session/user lifecycle -- schema-init does). ActivateSession
    # is a true no-op: the one session is always the active one here.
    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='s', out_signature='')
    def ActivateSession(self, session_id):
        print(f"login1-stub: ActivateSession({session_id}) (no-op; single seat)")

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='ss', out_signature='')
    def ActivateSessionOnSeat(self, session_id, seat_id):
        print(f"login1-stub: ActivateSessionOnSeat({session_id}, {seat_id}) (no-op)")

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='s', out_signature='')
    def TerminateSession(self, session_id):
        print(f"login1-stub: TerminateSession({session_id}) (no-op; not managed here)")

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='u', out_signature='')
    def TerminateUser(self, uid):
        print(f"login1-stub: TerminateUser({uid}) (no-op; not managed here)")

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='s', out_signature='')
    def TerminateSeat(self, seat_id):
        print(f"login1-stub: TerminateSeat({seat_id}) (no-op; not managed here)")

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='ubb', out_signature='',
                         sender_keyword='sender')
    def SetUserLinger(self, uid, enable, interactive, sender=None):
        caller = caller_uid(self._connection, sender)
        target = linger_allowed(caller, int(uid),
                                self.registry.session_uids() if self.registry else set())
        if target is None:
            print(f"login1-stub: DENY SetUserLinger({uid}) from uid={caller}",
                  file=sys.stderr)
            raise dbus.exceptions.DBusException(
                "Not allowed to change linger for this user",
                name='org.freedesktop.login1.AccessDenied')
        try:
            set_linger(target, bool(enable))
        except (ValueError, OSError) as e:
            raise dbus.exceptions.DBusException(
                str(e), name='org.freedesktop.DBus.Error.InvalidArgs')
        print(f"login1-stub: SetUserLinger({target}, {bool(enable)})")
        if self.registry:
            self.registry.resync()

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='st', out_signature='')
    def ScheduleShutdown(self, shutdown_type, usec):
        print(f"login1-stub: ScheduleShutdown({shutdown_type}, {usec}) (no-op)")

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='', out_signature='b')
    def CancelScheduledShutdown(self):
        print("login1-stub: CancelScheduledShutdown (nothing scheduled)")
        return dbus.Boolean(False)

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='sb', out_signature='')
    def SetWallMessage(self, wall_message, interactive):
        print("login1-stub: SetWallMessage (no-op; no wall broadcast)")

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='b', out_signature='',
                         sender_keyword='sender')
    def PowerOff(self, interactive, sender=None):
        if not caller_authorized(self._connection, sender):
            print(f"login1-stub: DENY PowerOff from uid={caller_uid(self._connection, sender)}",
                  file=sys.stderr)
            raise dbus.exceptions.DBusException(
                "Not authorized to power off",
                name='org.freedesktop.login1.AccessDenied')
        print(f"login1-stub: PowerOff (uid={caller_uid(self._connection, sender)}) -> SIGTERM to PID 1")
        try:
            os.kill(1, signal.SIGTERM)
        except ProcessLookupError:
            print("login1-stub: PID 1 not found (not running as init system)")
            sys.exit(0)

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='b', out_signature='',
                         sender_keyword='sender')
    def Reboot(self, interactive, sender=None):
        if not caller_authorized(self._connection, sender):
            print(f"login1-stub: DENY Reboot from uid={caller_uid(self._connection, sender)}",
                  file=sys.stderr)
            raise dbus.exceptions.DBusException(
                "Not authorized to reboot",
                name='org.freedesktop.login1.AccessDenied')
        print(f"login1-stub: Reboot (uid={caller_uid(self._connection, sender)}) -> SIGINT to PID 1")
        try:
            os.kill(1, signal.SIGINT)
        except ProcessLookupError:
            print("login1-stub: PID 1 not found (not running as init system)")
            sys.exit(0)

    @dbus.service.method('org.schema.logind1.Manager', in_signature='', out_signature='s')
    def RearmVtMediation(self):
        sess = self.registry.primary() if self.registry else None
        if sess is None:
            return "no active session"
        try:
            sess._setup_vt_mediation()
            return ""
        except Exception as e:
            return f"rearm failed: {e}"

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='', out_signature='s')
    def CanPowerOff(self):
        return "yes"

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='', out_signature='s')
    def CanReboot(self):
        return "yes"

    # The 50 ms delay on these four "na" replies is load-bearing. KDE's
    # LogindSessionBackend sends six CanXxx calls but counts only five
    # replies, so the last one is dropped. The delay makes CanPowerOff and
    # CanReboot land first; without it Plasma loses its Shut Down/Restart
    # buttons. "na" by design: schema-init has no suspend or hibernate.
    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='', out_signature='s',
                         async_callbacks=('reply_cb', 'error_cb'))
    def CanSuspend(self, reply_cb, error_cb):
        GLib.timeout_add(50, lambda: self._delayed_reply(reply_cb, "na"))

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='', out_signature='s',
                         async_callbacks=('reply_cb', 'error_cb'))
    def CanHibernate(self, reply_cb, error_cb):
        GLib.timeout_add(50, lambda: self._delayed_reply(reply_cb, "na"))

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='', out_signature='s',
                         async_callbacks=('reply_cb', 'error_cb'))
    def CanHybridSleep(self, reply_cb, error_cb):
        GLib.timeout_add(50, lambda: self._delayed_reply(reply_cb, "na"))

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='', out_signature='s',
                         async_callbacks=('reply_cb', 'error_cb'))
    def CanSuspendThenHibernate(self, reply_cb, error_cb):
        GLib.timeout_add(50, lambda: self._delayed_reply(reply_cb, "na"))

    def _delayed_reply(self, reply_cb, val):
        reply_cb(val)
        return False

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='', out_signature='a(susso)')
    def ListSessions(self):
        out = []
        for obj in (self.registry.sessions.values() if self.registry else []):
            rec = obj.record
            out.append(dbus.Struct((dbus.String(obj.sid), dbus.UInt32(rec.uid),
                                    dbus.String(rec.user), dbus.String(rec.seat),
                                    dbus.ObjectPath(obj.path)), signature='susso'))
        return out

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='', out_signature='a(uso)')
    def ListUsers(self):
        return [dbus.Struct((dbus.UInt32(uid), dbus.String(get_username_for_uid(uid)),
                             dbus.ObjectPath(user_path_for(uid))), signature='uso')
                for uid in (self.registry.uids() if self.registry
                            else [get_active_uid()])]

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='', out_signature='a(so)')
    def ListSeats(self):
        return [dbus.Struct((dbus.String(s), dbus.ObjectPath('/org/freedesktop/login1/seat/' + s)), signature='so')
                for s in (self.registry.seats() if self.registry else ['seat0'])]

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='ssss', out_signature='h')
    def Inhibit(self, what, who, why, mode):
        print(f"login1-stub: Inhibit({what}, {who}, {why}, {mode})")
        r, w = os.pipe()
        os.close(r)
        # UnixFd dups for the wire, so our copy has to be closed or every
        # inhibitor leaks one. PowerDevil and friends take these constantly;
        # this file has already been bitten once by an fd leak reaching EMFILE.
        try:
            return dbus.types.UnixFd(w)
        finally:
            os.close(w)

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='', out_signature='a(ssssuu)')
    def ListInhibitors(self):
        return []

    @dbus.service.method('org.freedesktop.login1.Manager',
                         in_signature='uusssssussbssa(sv)',
                         out_signature='soshusub', sender_keyword='sender')
    def CreateSession(self, uid, pid, service, type_, class_, desktop,
                      seat_id, vtnr, tty, display, remote, remote_user,
                      remote_host, properties, sender=None):
        """The call pam_systemd.so already makes on every login.

        pam_systemd is in the session stack at /etc/pam.d/system-auth, which
        /etc/pam.d/login includes, so this has been firing on every tty login
        all along and dying with UnknownMethod behind '-session optional'.
        Answering it is what gives tty logins a session; no PAM file needs
        editing, which is the whole point — a hand-added pam_exec line in
        system-auth would be reverted by the next authselect run anyway.

        Newer callers try CreateSessionWithPIDFD first and fall back here on
        UnknownMethod, so only this variant needs to exist.

        DELIBERATELY NARROW: a session is created only for a caller that names
        a real VT. pam_systemd also calls this for sudo and su with
        class=background/background-light and no tty, and inventing seat
        sessions for those would fill `loginctl list-sessions` with noise for
        every sudo on the box.

        The refusal is SessionBusy, what systemd-logind answers when the caller
        is already in a session: pam_systemd treats that as success and stays
        quiet, where any other error name is logged at err on every sudo.
        """
        # pam_systemd runs inside a root login stack; anyone else would be
        # naming an arbitrary pid for root to write into a session scope
        if caller_uid(self._connection, sender) != PAM_UID:
            print("login1-stub: DENY CreateSession from uid=%s" % caller_uid(self._connection, sender),
                  file=sys.stderr)
            raise dbus.exceptions.DBusException(
                "CreateSession is for pam_systemd, which runs as root",
                name='org.freedesktop.DBus.Error.AccessDenied')
        vtnr = int(vtnr) or vtnr_from_tty(str(tty))
        if vtnr <= 0:
            raise dbus.exceptions.DBusException(
                "schema-logind creates sessions only for real VTs; "
                "'%s' class=%s tty=%s named none" % (service, class_, tty),
                name='org.freedesktop.login1.SessionBusy')

        uid = int(uid)
        pid = int(pid)
        seat_id = str(seat_id) or 'seat0'
        username = get_username_for_uid(uid)

        # An existing session on that VT for that user is reused rather than
        # duplicated, which is what the 'existing' return flag is for.
        for obj in self.registry.sessions.values():
            if obj.record.vtnr == vtnr and obj.record.uid == uid \
                    and not obj.record.synthesised:
                return self._session_reply(obj.sid, uid, seat_id, vtnr, True)

        cmd = [SESSION_REGISTER,
               '--uid', str(uid), '--user', str(username or uid),
               '--seat', seat_id, '--vtnr', str(vtnr),
               '--type', str(type_) if str(type_) not in ('', 'unspecified') else 'tty',
               '--class', str(class_) or 'user',
               '--desktop', str(desktop),
               '--service', str(service) or 'login',
               '--leader', str(pid)]
        if str(desktop):  # a DM login is a display session
            cmd.append('--display')
        # The daemon's own env already carries SCHEMA_LOGIND_RUN_DIR /
        # SCHEMA_CGROUP_ROOT (real or test), so inheriting it is what makes the
        # helper write to the same tree the registry reads. Never block a login:
        # a helper failure still returns a reply on the legacy id.
        fell_back = False
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            sid = (out.stdout.strip().splitlines() or [''])[-1]
        except Exception as e:
            print("login1-stub: schema-session-register failed: %s" % e,
                  file=sys.stderr)
            sid = ''
        if not sid.isdigit():
            sid = LEGACY_SESSION_ID
            fell_back = True

        # sd_pid_get_session() is cgroup-based, so without the scope the polkit
        # auth agent for this session cannot register. The helper mkdirs the
        # scope; placing the leader in it stays caller-side (same as the GUI
        # autologin, which places its own subshell pid).
        #
        # The register helper always allocates a fresh, unused id (O_EXCL), so
        # its sid never collides. Only the exec-failure/non-digit fallback can
        # land on LEGACY_SESSION_ID while a DIFFERENT, already-live session by
        # that id exists -- writing this leader into that scope would misattribute
        # it to a stranger's session (sd_pid_get_session). Skip the placement in
        # that one case; the login still proceeds, just without VT mediation,
        # which is better than joining a stranger's scope.
        scope = '%s/user.slice/user-%d.slice/session-%s.scope' % (
            CGROUP_ROOT, uid, sid)
        try:
            if pid and not (fell_back and sid in self.registry.sessions
                            and not self.registry.sessions[sid].record.synthesised):
                with open(os.path.join(scope, 'cgroup.procs'), 'w') as f:
                    f.write('%d\n' % pid)
        except OSError as e:
            print(f"login1-stub: session {sid} scope cgroup: {e}",
                  file=sys.stderr)

        print(f"login1-stub: CreateSession -> {sid} uid={uid} vtnr={vtnr} "
              f"service={service} class={class_} leader={pid}")
        self.registry.resync()
        return self._session_reply(sid, uid, seat_id, vtnr, False)

    def _session_reply(self, sid, uid, seat_id, vtnr, existing):
        # fifo_fd: real logind hands back a pipe end and treats its EOF as
        # "session over". We deliberately do not watch it — one long-lived fd
        # per session inside the GLib loop is the shape of both prior CPU-spin
        # incidents here. Sessions are reaped by the LEADER-alive check on the
        # 10 s safety-net sync instead (and at every lookup), so this only has to be a valid fd the
        # caller can hold and close. Our copy is closed because UnixFd dups for
        # the wire; not closing it is exactly the leak just fixed in Inhibit().
        fd = os.open('/dev/null', os.O_RDONLY | os.O_CLOEXEC)
        try:
            return (dbus.String(sid),
                    dbus.ObjectPath(session_path_for(sid)),
                    dbus.String('/run/user/%d' % uid),
                    dbus.types.UnixFd(fd),
                    dbus.UInt32(uid),
                    dbus.String(seat_id),
                    dbus.UInt32(vtnr),
                    dbus.Boolean(existing))
        finally:
            os.close(fd)

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='s', out_signature='', sender_keyword='sender')
    def ReleaseSession(self, session_id, sender=None):
        sid = str(session_id)
        reg = getattr(self, 'registry', None)
        obj = reg.sessions.get(sid) if reg else None
        uid = obj.record.uid if obj else ''
        # a user may end their own session wherever it is, but only by a
        # root-written uid: a stand-in record's uid is the 1000 guess
        authz_check(self._connection, sender, "ReleaseSession", obj._owner() if obj else None)
        print(f"login1-stub: ReleaseSession({sid})")
        try:
            subprocess.run([SESSION_UNREGISTER, str(sid), str(uid)], timeout=5)
        except Exception as e:
            print("login1-stub: schema-session-unregister failed: %s" % e,
                  file=sys.stderr)
        if reg:
            reg.resync()

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='u', out_signature='o')
    def GetSessionByPID(self, pid):
        obj = self.registry.find_pid(int(pid)) if self.registry else None
        if obj is None:
            raise dbus.exceptions.DBusException(
                "PID %s is not part of any session" % pid,
                name='org.freedesktop.login1.NoSuchSession')
        return dbus.ObjectPath(obj.path)

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='u', out_signature='o')
    def GetUserByPID(self, pid):
        obj = self.registry.find_pid(int(pid)) if self.registry else None
        if obj is None:
            raise dbus.exceptions.DBusException(
                "PID %s is not part of any session" % pid,
                name='org.freedesktop.login1.NoSuchUser')
        return dbus.ObjectPath(user_path_for(obj.record.uid))

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='s', out_signature='o')
    def GetSession(self, session_id):
        return dbus.ObjectPath(self._lookup(session_id).path)

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='u', out_signature='o')
    def GetUser(self, uid):
        return dbus.ObjectPath(user_path_for(uid))

    @dbus.service.method('org.freedesktop.login1.Manager', in_signature='s', out_signature='o')
    def GetSeat(self, seat_id):
        return dbus.ObjectPath('/org/freedesktop/login1/seat/' + str(seat_id or 'seat0'))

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
        if interface_name == 'org.freedesktop.login1.Manager' or not interface_name:
            return {
                'NAutoVTs': dbus.UInt32(6),
                'KillUserProcesses': dbus.Boolean(False),
                'PreparingForShutdown': dbus.Boolean(False),
                'PreparingForSleep': dbus.Boolean(False),
                'PreparingForReboot': dbus.Boolean(False),
                'CanPowerOff': dbus.String('yes'),
                'CanReboot': dbus.String('yes'),
                'CanSuspend': dbus.String('na'),
                'CanHibernate': dbus.String('na'),
                'CanHybridSleep': dbus.String('na'),
                'CanSuspendThenHibernate': dbus.String('na'),
            }
        return {}

_SIG = {dbus.Boolean: 'b', dbus.Byte: 'y', dbus.Int16: 'n', dbus.UInt16: 'q', dbus.Int32: 'i',
        dbus.UInt32: 'u', dbus.Int64: 'x', dbus.UInt64: 't', dbus.Double: 'd', dbus.String: 's',
        dbus.ObjectPath: 'o', bool: 'b', str: 's', int: 'x', float: 'd'}


def _dbus_sig(v):
    if type(v) in _SIG:
        return _SIG[type(v)]
    if isinstance(v, (dbus.Array, list)):
        sig = getattr(v, 'signature', None)
        return 'a' + (str(sig) if sig else (_dbus_sig(v[0]) if v else 's'))
    raise TypeError('no D-Bus signature for %r' % (v,))


class PropsIntrospect:
    # dbus-python leaves properties out of Introspect, and dasbus (Anaconda)
    # builds its proxies from that XML: a property only Get serves reads as
    # "DBus object has no attribute". List what GetAll returns.
    _props_iface = None

    @dbus.service.method(dbus.INTROSPECTABLE_IFACE, in_signature='', out_signature='s',
                         path_keyword='object_path', connection_keyword='connection')
    def Introspect(self, object_path, connection):
        xml = dbus.service.Object.Introspect(self, object_path, connection)
        props = ''.join('    <property name="%s" type="%s" access="read"/>\n' % (k, _dbus_sig(v))
                        for k, v in sorted(self.GetAll(self._props_iface).items()))
        tag = '<interface name="%s">' % self._props_iface
        if tag in xml:
            return xml.replace(tag, tag + '\n' + props, 1)
        return xml.replace('</node>', '  %s\n%s  </interface>\n</node>' % (tag, props), 1)


class Hostname1(PropsIntrospect, dbus.service.Object):
    _props_iface = 'org.freedesktop.hostname1'

    def __init__(self, bus):
        dbus.service.Object.__init__(self, bus, '/org/freedesktop/hostname1')
        print("login1-stub: Registered Hostname1 at /org/freedesktop/hostname1")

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
        if interface_name == 'org.freedesktop.hostname1' or not interface_name:
            hn = socket.gethostname() or "localhost"
            os_pretty = get_os_release_val('PRETTY_NAME') or "Fedora Linux"
            os_cpe = get_os_release_val('CPE_NAME') or "cpe:/o:fedoraproject:fedora"
            vendor = read_file_line('/sys/class/dmi/id/sys_vendor') or "Unknown"
            model = read_file_line('/sys/class/dmi/id/product_name') or "Unknown"
            firmware = read_file_line('/sys/class/dmi/id/bios_version') or "Unknown"
            chassis = read_file_line('/sys/class/dmi/id/chassis_type') or "desktop"
            if chassis in ('3', '4', '6', '7'):
                chassis_str = 'desktop'
            elif chassis in ('8', '9', '10', '14'):
                chassis_str = 'laptop'
            else:
                chassis_str = 'desktop'
            return {
                'Hostname': dbus.String(hn),
                'StaticHostname': dbus.String(hn),
                'PrettyHostname': dbus.String(hn),
                'IconName': dbus.String('computer'),
                'Chassis': dbus.String(chassis_str),
                'KernelName': dbus.String('Linux'),
                'KernelRelease': dbus.String(os.uname().release),
                'KernelVersion': dbus.String(os.uname().version),
                'OperatingSystemPrettyName': dbus.String(f"{os_pretty} (schema-init)"),
                'OperatingSystemCPEName': dbus.String(os_cpe),
                'HardwareVendor': dbus.String(vendor),
                'HardwareModel': dbus.String(model),
                'FirmwareVersion': dbus.String(firmware),
            }
        return {}

    # SetHostname is the transient (kernel) name; SetStaticHostname persists to
    # /etc/hostname; the rest live in /etc/machine-info. KDE's hostname panel and
    # nm-dispatcher call these in sequence, so implementing only SetHostname just
    # moves the UnknownMethod traceback to the next call.
    @dbus.service.method('org.freedesktop.hostname1', in_signature='sb', out_signature='', sender_keyword='sender')
    def SetHostname(self, hostname, interactive, sender=None):
        authz_check(self._connection, sender, "SetHostname")
        if hostname and not _valid_hostname(hostname):
            raise dbus.exceptions.DBusException(
                'Invalid hostname: ' + hostname,
                name='org.freedesktop.DBus.Error.InvalidArgs')
        try:
            socket.sethostname(hostname or 'localhost')
        except OSError as e:
            raise dbus.exceptions.DBusException(
                str(e), name='org.freedesktop.hostname1.Error.Failed')

    @dbus.service.method('org.freedesktop.hostname1', in_signature='sb', out_signature='', sender_keyword='sender')
    def SetStaticHostname(self, hostname, interactive, sender=None):
        authz_check(self._connection, sender, "SetStaticHostname")
        if hostname and not _valid_hostname(hostname):
            raise dbus.exceptions.DBusException(
                'Invalid hostname: ' + hostname,
                name='org.freedesktop.DBus.Error.InvalidArgs')
        try:
            if hostname:
                tmp = '/etc/hostname.new'
                with open(tmp, 'w') as f:
                    f.write(hostname + '\n')
                os.replace(tmp, '/etc/hostname')
                socket.sethostname(hostname)
            else:
                try:
                    os.remove('/etc/hostname')
                except FileNotFoundError:
                    pass
        except OSError as e:
            raise dbus.exceptions.DBusException(
                str(e), name='org.freedesktop.hostname1.Error.Failed')

    @dbus.service.method('org.freedesktop.hostname1', in_signature='sb', out_signature='', sender_keyword='sender')
    def SetPrettyHostname(self, hostname, interactive, sender=None):
        authz_check(self._connection, sender, "SetPrettyHostname")
        self._set_machine_info('PRETTY_HOSTNAME', hostname)

    @dbus.service.method('org.freedesktop.hostname1', in_signature='sb', out_signature='', sender_keyword='sender')
    def SetIconName(self, icon, interactive, sender=None):
        authz_check(self._connection, sender, "SetIconName")
        self._set_machine_info('ICON_NAME', icon)

    @dbus.service.method('org.freedesktop.hostname1', in_signature='sb', out_signature='', sender_keyword='sender')
    def SetChassis(self, chassis, interactive, sender=None):
        authz_check(self._connection, sender, "SetChassis")
        self._set_machine_info('CHASSIS', chassis)

    @dbus.service.method('org.freedesktop.hostname1', in_signature='sb', out_signature='', sender_keyword='sender')
    def SetDeployment(self, deployment, interactive, sender=None):
        authz_check(self._connection, sender, "SetDeployment")
        self._set_machine_info('DEPLOYMENT', deployment)

    @dbus.service.method('org.freedesktop.hostname1', in_signature='sb', out_signature='', sender_keyword='sender')
    def SetLocation(self, location, interactive, sender=None):
        authz_check(self._connection, sender, "SetLocation")
        self._set_machine_info('LOCATION', location)

    def _set_machine_info(self, key, value):
        try:
            _update_machine_info(key, value)
        except OSError as e:
            raise dbus.exceptions.DBusException(
                str(e), name='org.freedesktop.hostname1.Error.Failed')

class ConsoleKitSession(dbus.service.Object):
    def __init__(self, bus, uid=1000):
        dbus.service.Object.__init__(self, bus, '/org/freedesktop/ConsoleKit/Session1')
        self.uid = uid
        print(f"ck-stub: Registered Session at /org/freedesktop/ConsoleKit/Session1")

    @dbus.service.method('org.freedesktop.ConsoleKit.Session', in_signature='', out_signature='o')
    def GetId(self):
        return dbus.ObjectPath('/org/freedesktop/ConsoleKit/Session1')

    @dbus.service.method('org.freedesktop.ConsoleKit.Session', in_signature='', out_signature='o')
    def GetSeatId(self):
        return dbus.ObjectPath('/org/freedesktop/ConsoleKit/Seat1')

    @dbus.service.method('org.freedesktop.ConsoleKit.Session', in_signature='', out_signature='s')
    def GetSessionType(self):
        return "LoginSession"

    @dbus.service.method('org.freedesktop.ConsoleKit.Session', in_signature='', out_signature='u')
    def GetUser(self):
        return dbus.UInt32(self.uid)

    @dbus.service.method('org.freedesktop.ConsoleKit.Session', in_signature='', out_signature='u')
    def GetUnixUser(self):
        return dbus.UInt32(self.uid)

    @dbus.service.method('org.freedesktop.ConsoleKit.Session', in_signature='', out_signature='s')
    def GetXDisplay(self):
        return ":0"

    @dbus.service.method('org.freedesktop.ConsoleKit.Session', in_signature='', out_signature='s')
    def GetX11Display(self):
        return ":0"

    @dbus.service.method('org.freedesktop.ConsoleKit.Session', in_signature='', out_signature='s')
    def GetX11DisplayDevice(self):
        return "/dev/tty7"

    @dbus.service.method('org.freedesktop.ConsoleKit.Session', in_signature='', out_signature='s')
    def GetDisplayDevice(self):
        return "/dev/tty7"

    @dbus.service.method('org.freedesktop.ConsoleKit.Session', in_signature='', out_signature='s')
    def GetRemoteHostName(self):
        return ""

    @dbus.service.method('org.freedesktop.ConsoleKit.Session', in_signature='', out_signature='s')
    def GetLoginSessionId(self):
        return "1"

    @dbus.service.method('org.freedesktop.ConsoleKit.Session', in_signature='', out_signature='b')
    def IsActive(self):
        return dbus.Boolean(True)

    @dbus.service.method('org.freedesktop.ConsoleKit.Session', in_signature='', out_signature='b')
    def IsLocal(self):
        return dbus.Boolean(True)

    @dbus.service.method('org.freedesktop.ConsoleKit.Session', in_signature='', out_signature='b')
    def GetIdleHint(self):
        return dbus.Boolean(False)

    @dbus.service.method('org.freedesktop.ConsoleKit.Session', in_signature='b', out_signature='')
    def SetIdleHint(self, idle):
        pass

    @dbus.service.method('org.freedesktop.ConsoleKit.Session', in_signature='', out_signature='')
    def Lock(self):
        pass

    @dbus.service.method('org.freedesktop.ConsoleKit.Session', in_signature='', out_signature='')
    def Unlock(self):
        pass

    @dbus.service.method('org.freedesktop.ConsoleKit.Session', in_signature='', out_signature='')
    def Activate(self):
        pass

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
        if interface_name == 'org.freedesktop.ConsoleKit.Session' or not interface_name:
            return {
                'Id': dbus.ObjectPath('/org/freedesktop/ConsoleKit/Session1'),
                'User': dbus.UInt32(self.uid),
                'Active': dbus.Boolean(True),
                'IsLocal': dbus.Boolean(True),
                'SeatId': dbus.ObjectPath('/org/freedesktop/ConsoleKit/Seat1'),
                'SessionType': dbus.String('LoginSession'),
                'X11Display': dbus.String(':0'),
                'X11DisplayDevice': dbus.String('/dev/tty7'),
                'DisplayDevice': dbus.String('/dev/tty7'),
                'RemoteHostName': dbus.String(''),
                'IdleHint': dbus.Boolean(False),
            }
        return {}


class ConsoleKitManager(dbus.service.Object):
    def __init__(self, bus):
        dbus.service.Object.__init__(self, bus, '/org/freedesktop/ConsoleKit/Manager')
        print("ck-stub: Registered Manager at /org/freedesktop/ConsoleKit/Manager")

    @dbus.service.method('org.freedesktop.ConsoleKit.Manager', in_signature='u', out_signature='o')
    def GetSessionForUnixProcess(self, pid):
        print(f"ck-stub: GetSessionForUnixProcess({pid})")
        return dbus.ObjectPath('/org/freedesktop/ConsoleKit/Session1')

    @dbus.service.method('org.freedesktop.ConsoleKit.Manager', in_signature='', out_signature='o')
    def GetCurrentSession(self):
        return dbus.ObjectPath('/org/freedesktop/ConsoleKit/Session1')

    @dbus.service.method('org.freedesktop.ConsoleKit.Manager', in_signature='', out_signature='ao')
    def GetSessions(self):
        return [dbus.ObjectPath('/org/freedesktop/ConsoleKit/Session1')]

    @dbus.service.method('org.freedesktop.ConsoleKit.Manager', in_signature='', out_signature='ao')
    def GetSeats(self):
        return [dbus.ObjectPath('/org/freedesktop/ConsoleKit/Seat1')]

    @dbus.service.method('org.freedesktop.ConsoleKit.Manager', in_signature='', out_signature='b')
    def CanRestart(self):
        print("ck-stub: CanRestart -> True")
        return dbus.Boolean(True)

    @dbus.service.method('org.freedesktop.ConsoleKit.Manager', in_signature='', out_signature='b')
    def CanStop(self):
        return dbus.Boolean(True)

    @dbus.service.method('org.freedesktop.ConsoleKit.Manager', in_signature='', out_signature='',
                         sender_keyword='sender')
    def Restart(self, sender=None):
        if not caller_authorized(self._connection, sender):
            print(f"ck-stub: DENY Restart from uid={caller_uid(self._connection, sender)}",
                  file=sys.stderr)
            raise dbus.exceptions.DBusException(
                "Not authorized to restart",
                name='org.freedesktop.ConsoleKit.Manager.NotPrivileged')
        print(f"ck-stub: Restart (uid={caller_uid(self._connection, sender)}) -> SIGINT to PID 1")
        os.kill(1, signal.SIGINT)

    @dbus.service.method('org.freedesktop.ConsoleKit.Manager', in_signature='', out_signature='',
                         sender_keyword='sender')
    def Stop(self, sender=None):
        if not caller_authorized(self._connection, sender):
            print(f"ck-stub: DENY Stop from uid={caller_uid(self._connection, sender)}",
                  file=sys.stderr)
            raise dbus.exceptions.DBusException(
                "Not authorized to stop",
                name='org.freedesktop.ConsoleKit.Manager.NotPrivileged')
        print(f"ck-stub: Stop (uid={caller_uid(self._connection, sender)}) -> SIGTERM to PID 1")
        os.kill(1, signal.SIGTERM)

    @dbus.service.method('org.freedesktop.ConsoleKit.Manager', in_signature='', out_signature='s')
    def OpenSession(self):
        return dbus.String('schema-ck-cookie')

    @dbus.service.method('org.freedesktop.ConsoleKit.Manager', in_signature='s', out_signature='b')
    def CloseSession(self, cookie):
        return dbus.Boolean(True)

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
        return {}


class Timedate1(PropsIntrospect, dbus.service.Object):
    _props_iface = 'org.freedesktop.timedate1'

    def __init__(self, bus):
        dbus.service.Object.__init__(self, bus, '/org/freedesktop/timedate1')
        print("login1-stub: Registered Timedate1 at /org/freedesktop/timedate1")

    @dbus.service.method('org.freedesktop.DBus.Properties', in_signature='ss', out_signature='v')
    def Get(self, interface_name, property_name):
        return self.GetAll(interface_name).get(property_name)

    @dbus.service.method('org.freedesktop.DBus.Properties', in_signature='s', out_signature='a{sv}')
    def GetAll(self, interface_name):
        if interface_name == 'org.freedesktop.timedate1' or not interface_name:
            now_us = dbus.UInt64(int(time.time() * 1_000_000))
            return {
                'Timezone': dbus.String(get_timezone()),
                'LocalRTC': dbus.Boolean(False),
                'CanNTP': dbus.Boolean(True),
                'NTP': dbus.Boolean(True),
                'NTPSynchronized': dbus.Boolean(True),
                'TimeUSec': now_us,
                'RTCTimeUSec': now_us,
            }
        return {}

    @dbus.service.method('org.freedesktop.timedate1', in_signature='sb', out_signature='', sender_keyword='sender')
    def SetTimezone(self, timezone, interactive, sender=None):
        authz_check(self._connection, sender, "SetTimezone")
        zonefile = '/usr/share/zoneinfo/' + timezone
        if '..' in timezone or not os.path.isfile(zonefile):
            raise dbus.exceptions.DBusException(
                'Invalid time zone: ' + timezone,
                name='org.freedesktop.timedate1.Error.InvalidTimezone')
        try:
            tmp = '/etc/localtime.new'
            if os.path.lexists(tmp):
                os.remove(tmp)
            os.symlink(zonefile, tmp)
            os.replace(tmp, '/etc/localtime')
            with open('/etc/timezone', 'w') as f:
                f.write(timezone + '\n')
        except OSError as e:
            raise dbus.exceptions.DBusException(
                str(e), name='org.freedesktop.timedate1.Error.Failed')

    @dbus.service.method('org.freedesktop.timedate1', in_signature='bb', out_signature='')
    def SetLocalRTC(self, local_rtc, fix_system):
        pass

    @dbus.service.method('org.freedesktop.timedate1', in_signature='bb', out_signature='')
    def SetNTP(self, use_ntp, interactive):
        pass

    @dbus.service.method('org.freedesktop.timedate1', in_signature='xbb', out_signature='')
    def SetTime(self, usec_utc, relative, interactive):
        pass


# --- localed backing store (org.freedesktop.locale1) -------------------------
# The set of locale variables systemd's localed accepts; anything else in a
# SetLocale() call is rejected rather than written blindly to /etc/locale.conf.
_LOCALE_VARS = (
    'LANG', 'LANGUAGE', 'LC_CTYPE', 'LC_NUMERIC', 'LC_TIME', 'LC_COLLATE',
    'LC_MONETARY', 'LC_MESSAGES', 'LC_PAPER', 'LC_NAME', 'LC_ADDRESS',
    'LC_TELEPHONE', 'LC_MEASUREMENT', 'LC_IDENTIFICATION', 'LC_ALL',
)


def _read_kv_conf(path):
    """Parse a KEY=VALUE shell-ish conf (locale.conf / vconsole.conf)."""
    out = {}
    try:
        # a stray byte in a hand-edited file must not take locale1 down with it
        with open(path, errors='replace') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                k, v = line.split('=', 1)
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in '"\'':
                    v = v[1:-1]
                out[k.strip()] = v
    except FileNotFoundError:
        pass
    return out


def _atomic_write(path, text):
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    tmp = path + '.new'
    with open(tmp, 'w') as f:
        f.write(text)
    os.replace(tmp, path)


def get_locale():
    kv = _read_kv_conf(LOCALE_CONF)
    return ['%s=%s' % (k, kv[k]) for k in _LOCALE_VARS if k in kv]


def set_locale(assignments):
    parsed = []
    for a in assignments:
        if '=' not in a:
            raise ValueError('malformed locale assignment: %r' % a)
        k, v = a.split('=', 1)
        if k not in _LOCALE_VARS:
            raise ValueError('unknown locale variable: %r' % k)
        if any(c in v for c in '\r\n\0'):
            raise ValueError('invalid locale value: %r' % v)
        parsed.append('%s=%s' % (k, v))
    if parsed:
        _atomic_write(LOCALE_CONF, '\n'.join(parsed) + '\n')
    elif os.path.exists(LOCALE_CONF):
        os.remove(LOCALE_CONF)


def get_vconsole():
    kv = _read_kv_conf(VCONSOLE_CONF)
    return (kv.get('KEYMAP', ''), kv.get('KEYMAP_TOGGLE', ''))


# (keymap, layout, model, variant, options) rows; '-' is empty
def _kbd_model_rows():
    try:
        with open(KBD_MODEL_MAP) as f:
            rows = [ln.split() for ln in f if ln.strip() and not ln.lstrip().startswith('#')]
    except OSError:
        return []
    return [tuple('' if c == '-' else c for c in r[:5]) for r in rows if len(r) >= 5]


def _xkb_keymap(name):
    return '/' not in name and any(os.path.exists('%s/xkb/%s.map.gz' % (d, name)) for d in KEYMAP_DIRS)


def vconsole_to_x11(keymap):
    for r in _kbd_model_rows():
        if r[0] == keymap:
            return r[1:]
    if _xkb_keymap(keymap):   # made from that layout and variant, and named after them
        layout, _, variant = keymap.partition('-')
        return (layout, 'pc105', variant, '')
    return None


# The console keymap for an X11 layout, or None. Closest first: the whole list,
# its first layout, a map for that layout paired with another (ua,us), and last
# the layout without its variant.
def x11_to_vconsole(layout, variant):
    rows = _kbd_model_rows()
    lay, var = layout.split(',')[0], variant.split(',')[0]
    for l, v in dict.fromkeys(((layout, variant), (lay, var), (lay, ''))):
        name = l + ('-' + v if v else '')
        if _xkb_keymap(name):
            return name
        for r in rows:
            if (r[1], r[3]) == (l, v):
                return r[0]
        for r in rows:
            if (r[1].split(',')[0], r[3].split(',')[0]) == (l, v):
                return r[0]
    return next((r[0] for r in rows if r[1].split(',')[0] == lay), None)


# shell scripts source vconsole.conf: nothing but what a keyboard name is made of
def _check_kbd(*values):
    for v in values:
        if not re.fullmatch(r'[A-Za-z0-9_.,:+()/-]*', v):
            raise ValueError('invalid keyboard value: %r' % v)


def _write_vconsole(kv):
    _atomic_write(VCONSOLE_CONF, ''.join('%s=%s\n' % (k, shlex.quote(v) if v else '') for k, v in kv.items()))


def set_vconsole(keymap, toggle, convert=False):
    _check_kbd(keymap, toggle)
    # root's loadkeys gets these: a name from the keymap dirs, never a path or an option
    if any('/' in v or v[:1] in ('-', '.') for v in (keymap, toggle)):
        raise ValueError('invalid keymap name: %r' % keymap)
    # Preserve any FONT* lines already present; only rewrite the KEYMAP pair.
    kv = _read_kv_conf(VCONSOLE_CONF)
    kv.pop('KEYMAP', None)
    kv.pop('KEYMAP_TOGGLE', None)
    if keymap:
        kv['KEYMAP'] = keymap
    if toggle:
        kv['KEYMAP_TOGGLE'] = toggle
    _write_vconsole(kv)
    if convert:
        x11 = vconsole_to_x11(keymap) if keymap else ('',) * 4
        if x11:
            set_x11_keyboard(*x11)


def get_x11_keyboard():
    layout = model = variant = options = ''
    try:
        with open(X11_KEYMAP_CONF, errors='replace') as f:
            for line in f:
                m = re.search(r'Option\s+"Xkb(Layout|Model|Variant|Options)"\s+"([^"]*)"',
                              line)
                if not m:
                    continue
                which, val = m.group(1), m.group(2)
                if which == 'Layout':
                    layout = val
                elif which == 'Model':
                    model = val
                elif which == 'Variant':
                    variant = val
                elif which == 'Options':
                    options = val
    except FileNotFoundError:
        pass
    if not layout:
        # systemd 254+ keeps the X11 settings here as well
        kv = _read_kv_conf(VCONSOLE_CONF)
        if kv.get('XKBLAYOUT'):
            return tuple(kv.get(k, '') for k in _VC_XKB)
    return (layout, model, variant, options)


_VC_XKB = ('XKBLAYOUT', 'XKBMODEL', 'XKBVARIANT', 'XKBOPTIONS')


def set_x11_keyboard(layout, model, variant, options, convert=False):
    _check_kbd(layout, model, variant, options)
    opts = [('XkbLayout', layout), ('XkbModel', model),
            ('XkbVariant', variant), ('XkbOptions', options)]
    body = ['Section "InputClass"',
            '        Identifier "system-keyboard"',
            '        MatchIsKeyboard "on"']
    body += ['        Option "%s" "%s"' % (k, v) for k, v in opts if v]
    body += ['EndSection', '']
    _atomic_write(X11_KEYMAP_CONF, '\n'.join(body))
    kv = _read_kv_conf(VCONSOLE_CONF)
    if any(k in kv for k in _VC_XKB):
        # a stock systemd boot reads these before the xorg file
        kv = {k: v for k, v in kv.items() if k not in _VC_XKB}
        kv.update((k, v) for k, v in zip(_VC_XKB, (layout, model, variant, options)) if v)
        _write_vconsole(kv)
    if convert:
        keymap = x11_to_vconsole(layout, variant) if layout else ''
        if keymap is not None:
            set_vconsole(keymap, '')


class Locale1(PropsIntrospect, dbus.service.Object):
    _props_iface = 'org.freedesktop.locale1'

    def __init__(self, bus):
        dbus.service.Object.__init__(self, bus, '/org/freedesktop/locale1')
        print("login1-stub: Registered Locale1 at /org/freedesktop/locale1")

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
        if interface_name == 'org.freedesktop.locale1' or not interface_name:
            return {k: v for read in self._groups() for k, v in read().items()}
        return {}

    @dbus.service.signal('org.freedesktop.DBus.Properties', signature='sa{sv}as')
    def PropertiesChanged(self, interface, changed, invalidated):
        pass

    @staticmethod
    def _groups():
        def strings(names, read):
            return lambda: {n: dbus.String(v) for n, v in zip(names, read())}
        return (lambda: {'Locale': dbus.Array([dbus.String(s) for s in get_locale()], signature='s')},
                strings(('X11Layout', 'X11Model', 'X11Variant', 'X11Options'), get_x11_keyboard),
                strings(('VConsoleKeymap', 'VConsoleKeymapToggle'), get_vconsole))

    # A file that can't be read is an unknown group: it must not stop the write
    # that would replace it.
    def _snapshot(self):
        out = []
        for read in self._groups():
            try:
                out.append(read())
            except (ValueError, OSError):
                out.append(None)
        return out

    # Whole groups, as localed sends them: Anaconda reads X11Variant from the signal
    # whenever X11Layout is in it, and refreshes its keyboard page on nothing else.
    # Sent on failure too: with convert, one file can be written and the other not.
    def _change(self, setter, *args):
        old = self._snapshot()
        try:
            setter(*args)
        except (ValueError, OSError) as e:
            raise dbus.exceptions.DBusException(
                str(e), name='org.freedesktop.locale1.Error.Failed')
        finally:
            moved = {k: v for was, now in zip(old, self._snapshot()) if now and now != was for k, v in now.items()}
            if moved:
                self.PropertiesChanged('org.freedesktop.locale1', dbus.Dictionary(moved, signature='sv'), [])

    @dbus.service.method('org.freedesktop.locale1', in_signature='asb', out_signature='', sender_keyword='sender')
    def SetLocale(self, locale, interactive, sender=None):
        authz_check(self._connection, sender, "SetLocale")
        self._change(set_locale, [str(x) for x in locale])

    # `convert`: Fedora 44's installer sets a keymap and waits for the layout it becomes.
    @dbus.service.method('org.freedesktop.locale1', in_signature='ssbb', out_signature='', sender_keyword='sender')
    def SetVConsoleKeyboard(self, keymap, keymap_toggle, convert, interactive, sender=None):
        authz_check(self._connection, sender, "SetVConsoleKeyboard")
        self._change(set_vconsole, str(keymap), str(keymap_toggle), bool(convert))

    @dbus.service.method('org.freedesktop.locale1', in_signature='ssssbb', out_signature='', sender_keyword='sender')
    def SetX11Keyboard(self, layout, model, variant, options, convert, interactive, sender=None):
        authz_check(self._connection, sender, "SetX11Keyboard")
        self._change(set_x11_keyboard, str(layout), str(model), str(variant), str(options), bool(convert))


class VarlinkServer:
    """Minimal varlink socket — systemd 256+ systemctl tries this before dbus."""

    SOCKET_PATH = '/run/systemd/private/io.systemd.Manager'

    def __init__(self):
        os.makedirs('/run/systemd/private', exist_ok=True)
        if os.path.exists(self.SOCKET_PATH):
            os.unlink(self.SOCKET_PATH)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.SOCKET_PATH)
        os.chmod(self.SOCKET_PATH, 0o666)
        self.sock.listen(8)
        print(f"varlink-stub: Listening at {self.SOCKET_PATH}")

    def start(self):
        t = threading.Thread(target=self._accept_loop, daemon=True)
        t.start()

    def _accept_loop(self):
        while True:
            try:
                conn, _ = self.sock.accept()
                threading.Thread(target=self._handle, args=(conn,), daemon=True).start()
            except Exception:
                break

    def _handle(self, conn):
        buf = b''
        try:
            while True:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
                while b'\0' in buf:
                    msg, buf = buf.split(b'\0', 1)
                    if msg:
                        self._dispatch(conn, msg)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _dispatch(self, conn, msg):
        try:
            req = json.loads(msg)
            method = req.get('method', '')
            params = req.get('parameters', {})
            resp = self._route(method, params)
        except Exception as e:
            resp = {'error': 'io.systemd.Error.Failed', 'parameters': {'description': str(e)}}
        try:
            conn.sendall(json.dumps(resp).encode() + b'\0')
        except Exception:
            pass

    def _route(self, method, params):
        print(f"varlink-stub: {method}({params})")
        if method == 'io.systemd.Manager.StartUnit':
            schema_ctl('start', svc_name(params.get('name', '')))
            return {'parameters': {'job': '/org/freedesktop/systemd1/job/1'}}
        elif method == 'io.systemd.Manager.StopUnit':
            schema_ctl('stop', svc_name(params.get('name', '')))
            return {'parameters': {'job': '/org/freedesktop/systemd1/job/2'}}
        elif method == 'io.systemd.Manager.RestartUnit':
            schema_ctl('reset', svc_name(params.get('name', '')))
            return {'parameters': {'job': '/org/freedesktop/systemd1/job/3'}}
        elif method == 'io.systemd.Manager.EnableUnitFiles':
            return {'parameters': {'carries_install_info': False, 'install_changes': []}}
        elif method == 'io.systemd.Manager.DisableUnitFiles':
            return {'parameters': {'install_changes': []}}
        elif method == 'io.systemd.Manager.MaskUnitFiles':
            return {'parameters': {'install_changes': []}}
        elif method == 'io.systemd.Manager.GetUnitFileState':
            return {'parameters': {'state': 'disabled'}}
        elif method in ('io.systemd.Manager.Subscribe', 'io.systemd.Manager.Unsubscribe',
                        'io.systemd.Manager.Reload'):
            return {'parameters': {}}
        elif method == 'io.systemd.Manager.ListUnits':
            return {'parameters': {'units': []}}
        else:
            return {'error': 'io.systemd.Error.NoSuchMethod', 'parameters': {'method': method}}


# Event fds are not closed first: CLOEXEC drops them on success, and a failed
# exec has to return to a daemon whose watches still work.
VT_SIGNALS = {signal.SIGUSR1, signal.SIGUSR2}
_HANDOFF_RE = re.compile(r'^HANDOFF_VERSIONS = \{([0-9, ]+)\}$', re.M)
# A build that sets this unblocks SIGHUP itself once its handler exists, so a
# re-exec into it may carry SIGHUP blocked. Never into an older build: it would
# keep SIGHUP blocked forever and every later HUP would stall.
STARTUP_UNBLOCKS_SIGHUP = True
_SIGHUP_RE = re.compile(r'^STARTUP_UNBLOCKS_SIGHUP = True$', re.M)


def target_unblocks_sighup(path):
    try:
        with open(path) as f:
            return bool(_SIGHUP_RE.search(f.read()))
    except OSError:
        return False


def target_handoff_versions(path):
    try:
        with open(path) as f:
            m = _HANDOFF_RE.search(f.read())
    except OSError:
        return None
    return {int(x) for x in m.group(1).split(',') if x.strip()} if m else None


def vt_signal_unblocked_threads():
    """tids of this process's threads that would take SIGUSR1/SIGUSR2."""
    bits = (1 << (signal.SIGUSR1 - 1)) | (1 << (signal.SIGUSR2 - 1))
    out = []
    for tid in sorted(os.listdir('/proc/self/task'), key=int):
        try:
            with open('/proc/self/task/%s/status' % tid) as f:
                blk = next(ln for ln in f if ln.startswith('SigBlk:'))
        except (OSError, StopIteration):
            continue
        if int(blk.split()[1], 16) & bits != bits:
            out.append(int(tid))
    return out


def _session_state(o):
    return {
        'sid': o.sid, 'vtnr': o.vtnr, 'active': o.active,
        'uid': o.record.uid, 'seat': o.record.seat,
        'locked_hint': o.locked_hint, 'idle_hint': o.idle_hint,
        'idle_since': o.idle_since, 'controller': o.controller,
        'devices': {f"{maj}:{mn}": fd for (maj, mn), fd in o.devices.items()},
        'live': [list(k) for k in sorted(o.live)],
        'isolation_failed': [list(k) for k in sorted(o.isolation_failed)],
        'released': [list(k) for k in sorted(o.released)],
        'vt_fd': o.vt_fd,
    }


def _blob_fds(blob):
    """(fd, (major, minor)) for every fd a handoff blob names; vt fds carry
    (TTY_MAJOR, vtnr)."""
    entries = blob.get('sessions') if blob.get('v') == 2 else [blob]
    for e in entries or ():
        for key, fd in (e.get('devices') or {}).items():
            if isinstance(fd, int):
                try:
                    yield fd, tuple(int(p) for p in key.split(':'))
                except ValueError:
                    pass
        if isinstance(e.get('vt_fd'), int):
            yield e['vt_fd'], (TTY_MAJOR, e.get('vtnr') or 0)
    for c in (blob.get('coordinators') or {}).values():
        for d in c.get('obligations') or ():
            if isinstance(d.get('fd'), int):
                yield d['fd'], tuple(d.get('key') or ())


# Before anything can spawn: a handoff fd that is never adopted must not leak
# into a child as a live device.
def seal_handoff_fds(blob):
    for fd, _ in _blob_fds(blob or {}):
        try:
            os.set_inheritable(fd, False)
        except OSError:
            pass


# A session that ended during the exec was never adopted, but its compositor
# may still hold dups of what we gave it: make them inert, then close ours.
def release_unadopted(registry, blob):
    kept = set()
    for o in registry.sessions.values():
        kept |= {fd for fd in o.devices.values() if fd is not None}
        if o.vt_fd is not None:
            kept.add(o.vt_fd)
    for c in registry.coordinators.values():
        kept |= {d['fd'] for d in c.obligations.security()
                 if d.get('fd') is not None}
    owner = {}
    for e in (blob.get('sessions') if blob.get('v') == 2 else [blob]) or ():
        for fd in (e.get('devices') or {}).values():
            if isinstance(fd, int):
                owner[fd] = (str(e.get('sid')), e.get('uid'), e.get('seat') or 'seat0')
    for fd, key in _blob_fds(blob):
        if fd in kept or len(key) != 2 or not fd_matches_device(fd, *key):
            continue        # unverified: closing it could take out stderr
        if key[0] == TTY_MAJOR:
            # VT mode belongs to the VT, not the fd: leave it to an adopted
            # session that mediates the same VT
            if not any(o.vt_fd is not None and o.vtnr == key[1]
                       for o in registry.sessions.values()):
                try:
                    fcntl.ioctl(fd, VT_SETMODE, struct.pack('bbhhh', VT_AUTO, 0, 0, 0, 0))
                except OSError:
                    pass
        elif key[0] in (DRM_MAJOR, INPUT_MAJOR):
            inert = (drm_drop_master(fd).ok or drm_is_master(fd) is False) \
                if key[0] == DRM_MAJOR else evdev_revoke(fd).ok
            sid, uid, seat = owner.get(fd, ('?', None, 'seat0'))
            co = registry.coordinators.get(seat) or next(iter(registry.coordinators.values()), None)
            if not inert and co is not None:
                # its client may still hold a live dup: owed, never just closed
                if key[0] == DRM_MAJOR:
                    co.obligations.add_drop_master(sid, key, fd, uid)
                    os.close(fd)        # the obligation holds its own dup
                else:
                    co.obligations.add_evdev_revoke(sid, key, fd, uid)
                registry.schedule_recovery()
                print(f"login1-stub: handoff fd={fd} ({key[0]}:{key[1]}) not adopted and "
                      f"not inert — obligation", file=sys.stderr)
                continue
        try:
            os.close(fd)
        except OSError:
            pass
        print(f"login1-stub: handoff fd={fd} ({key[0]}:{key[1]}) not adopted — released")


def handoff_blob(registry):
    """v2: every session, the coordinators and their obligations. The legacy
    top-level fields describe only the mediating session and only devices
    with real fds: an older build's parser fstat()s every value."""
    blob = {
        'v': 2,
        'sessions': [_session_state(o) for o in registry.sessions.values()],
        'coordinators': {k: {'vt_owner': {str(vt): sid for vt, sid in c.vt_owner.items()},
                             'active': c.active.sid if c.active else None,
                             'gen': c.gen, 'state': c.state,
                             'obligations': c.obligations.to_json()}
                         for k, c in registry.coordinators.items()},
    }
    # An old build adopts one session: the front one, when it mediates; the
    # first mediating one would follow os.listdir order.
    primary = registry.primary()
    holder = primary if primary is not None and primary.vt_fd is not None else \
        next((o for o in registry.sessions.values() if o.vt_fd is not None), None) or primary
    if holder is not None:
        legacy = _session_state(holder)
        legacy['devices'] = {k: fd for k, fd in legacy['devices'].items() if fd is not None}
        for k in ('live', 'isolation_failed', 'released', 'uid', 'seat'):
            legacy.pop(k)
        if legacy['vt_fd'] is None:
            legacy.pop('vt_fd')
        blob.update(legacy)
    return blob


def legacy_safe(registry):
    holders = [o for o in registry.sessions.values()
               if o.vt_fd is not None or o.controller or o.devices]
    if len(holders) > 1:
        return False, '%d sessions hold devices or control' % len(holders)
    if any(fd is None for o in holders for fd in o.devices.values()):
        return False, 'a revoked device placeholder'
    if any(o.isolation_failed or o.released for o in registry.sessions.values()):
        return False, 'an unrevoked input device'
    for c in registry.coordinators.values():
        if not c.obligations.empty():
            return False, 'unresolved security obligations'
        if c.obligations.work():
            return False, 'pending device work'
        if c.state != 'STABLE':
            return False, 'a VT transition (%s)' % c.state
    return True, ''


def _handoff_fds(registry):
    fds = []
    for o in registry.sessions.values():
        fds += [fd for fd in o.devices.values() if fd is not None]
        if o.vt_fd is not None:
            fds.append(o.vt_fd)
    for c in registry.coordinators.values():
        fds += [d['fd'] for d in c.obligations.security()
                if d.get('fd') is not None]
    return fds


_reexec_pending = []


def _reexec_later(registry):
    _reexec_pending.clear()
    reexec_registry(registry)
    return False


# Replace ourselves with a fresh interpreter, keeping the pid, every session's
# fds and the coordinators' state. VT signals are blocked across the exec: the
# mask survives it and a pending signal stays queued, so a switch that lands
# mid-exec is handled by the new process instead of killing it at SIG_DFL.
def reexec_registry(registry):
    unstable = [c for c in registry.coordinators.values() if c.state in ('RELEASING', 'SWITCH_PENDING')]
    if unstable:
        # the kernel may be waiting on a VT_RELDISP only we can send; the
        # watchdog bounds how long this lasts
        _say("login1-stub: VT transition in flight — deferring re-exec")
        if not _reexec_pending:
            _reexec_pending.append(GLib.timeout_add(VT_RELEASE_ACK_MS,
                                                    lambda: _reexec_later(registry)))
        return
    versions = target_handoff_versions(SCRIPT_PATH)
    legacy = versions is None or 2 not in versions
    if legacy:
        ok, why = legacy_safe(registry)
        if not ok:
            _say(f"login1-stub: re-exec REFUSED — {SCRIPT_PATH} is an older build that "
                 f"cannot take this state ({why}); still running the current code, "
                 f"a reboot rolls back", err=True)
            return
    keep = _handoff_fds(registry)
    old_mask = None
    err = None
    # Everything from the first inheritable fd to execv is undone in finally:
    # execv only ever comes back by raising, and anything that raises before
    # it (a failing flush, a bad blob) must not leave signals blocked, the
    # handoff env set or session fds inheritable in a daemon that carries on.
    try:
        for fd in keep:
            os.set_inheritable(fd, True)
        os.environ[HANDOFF_ENV] = json.dumps(handoff_blob(registry))
        # SIGHUP too when the target will unblock it: python startup before its
        # main() is the widest window, and exec resets the handler to SIG_DFL
        hup = {signal.SIGHUP} if target_unblocks_sighup(SCRIPT_PATH) else set()
        old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, VT_SIGNALS | hup)
        stray = [t for t in vt_signal_unblocked_threads() if t != threading.get_native_id()]
        if stray:
            _say(f"login1-stub: threads {stray} do not block SIGUSR1/SIGUSR2 — a VT "
                 f"signal during exec could land there", err=True)
        if legacy:
            # an older build never unblocks them, and a blocked SIGUSR1 leaves the
            # kernel waiting forever on our VT_RELDISP
            signal.pthread_sigmask(signal.SIG_UNBLOCK, VT_SIGNALS)
        interp = sys.executable or os.path.realpath('/proc/self/exe')
        n = sum(len(o.devices) for o in registry.sessions.values())
        _say(f"login1-stub: re-exec {SCRIPT_PATH} via {interp} — handing off "
             f"{len(registry.sessions)} session(s), {n} device(s)"
             + (" (legacy handoff)" if legacy else ""))
        os.execv(interp, [interp, SCRIPT_PATH] + sys.argv[1:])
    except Exception as e:
        err = e
    finally:
        if old_mask is not None:
            signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
        os.environ.pop(HANDOFF_ENV, None)
        for fd in keep:
            try:
                os.set_inheritable(fd, False)
            except OSError:
                pass
    _say(f"login1-stub: re-exec FAILED ({err!r}) — continuing on old code", err=True)


# Diagnostics around a re-exec are best-effort: a broken log stream must not
# abort the rollback or raise out of the SIGHUP callback.
def _say(msg, err=False):
    try:
        stream = sys.stderr if err else sys.stdout
        print(msg, file=stream)
        stream.flush()
    except Exception:
        pass


# Always True: a callback that raises or returns False loses the SIGHUP source,
# and the next HUP would then kill logind instead of re-exec'ing it.
def _reexec_via(registry):
    try:
        reexec_registry(registry)
    except Exception as e:
        _say(f"login1-stub: re-exec failed: {e!r}", err=True)
    return True


def main():
    # PID 1 redirects our stdout to a logfile, which makes it block-buffered:
    # diagnostics sit in an 8K buffer and are invisible until the process exits.
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
    # Popped first thing so it cannot leak into the subprocesses we spawn.
    handoff = load_handoff()
    seal_handoff_fds(handoff)
    # VT signals stay blocked until the coordinator's sources exist and have
    # reconciled against the kernel: a switch that lands meanwhile (or during
    # the exec that started us) waits, queued, instead of hitting SIG_DFL.
    # Every helper thread started from here inherits the block for good.
    # SIGHUP likewise until its handler exists: a HUP during startup (or one
    # that lands in the exec that started us) would otherwise hit SIG_DFL and
    # kill logind under a live desktop. Unblocked on the main thread only.
    signal.pthread_sigmask(signal.SIG_BLOCK, VT_SIGNALS | {signal.SIGHUP})
    DBusGMainLoop(set_as_default=True)

    os.makedirs(_RUN_SYSTEMD + '/system', exist_ok=True)
    # sd_login_monitor_new(NULL) watches all four; missing dir -> ENOENT (-2) aborts WirePlumber's logind module.
    for _d in ('sessions', 'seats', 'users', 'machines'):
        os.makedirs(_RUN_SYSTEMD + '/' + _d, exist_ok=True)
    # NOTE: do NOT create /run/systemd/private — root systemctl connects there as a
    # peer sd-bus socket (to bypass polkit). We don't serve that socket, and creating
    # it as a directory makes root systemctl fail with "Connection refused" instead of
    # cleanly falling through. Non-root systemctl uses the D-Bus system bus and works.

    ensure_runtime_dir(get_active_uid())

    # systemctl on this systemd talks plain D-Bus to org.freedesktop.systemd1.Manager
    # over /run/dbus/system_bus_socket — it does NOT use varlink here. Creating a
    # varlink socket actually BREAKS systemctl (it prefers the local transport, then
    # the stub refuses the connection). So we do NOT start a varlink server.
    # NOTE: the org.freedesktop.systemd1 D-Bus surface now lives in its own service,
    # scripts/schema-systemd1.py — this logind shim no longer owns that name.

    try:
        bus = dbus.SystemBus()
    except Exception as e:
        print(f"login1-stub: Failed to connect to System Bus: {e}", file=sys.stderr)
        sys.exit(1)

    uid = get_active_uid()
    registry = SessionRegistry(bus)
    seat = Login1Seat(bus, registry)
    manager = Login1Manager(bus, registry)
    registry.seat = seat
    # Objects are built by the first sync, not by hand: the directory is the
    # source of truth from the very first tick, and the legacy fallback inside
    # scan_session_files() covers a login script that never allocated an id.
    # The manager is attached only afterwards so the initial population does
    # not emit SessionNew for sessions that predate us.
    supervisors = UserSupervisors()
    supervisors.adopt()
    registry.supervisors = supervisors
    for co in registry.coordinators.values():
        co.arm_signals()
    registry.sync(handoff)
    registry.manager = manager

    for obj in registry.sessions.values():
        # Not the placeholder at boot: it stands for "nobody registered yet",
        # which is every cold boot. Later it can be a legacy login running as
        # #31 under a restarted logind, which is what this warning is for.
        if handoff is None and obj.record.active and obj.vt_fd is None and \
                not (obj.record.synthesised and _uptime() < 120):
            # Cold start under a session that is already running: its compositor
            # took control of a bridge that no longer exists, so we hold none of
            # its fds and _setup_vt_mediation() is never called for it. Before
            # this line that failed in complete silence — ctrl-alt-F<n> simply
            # stopped working and nothing said why. Upgrade with `kill -HUP`.
            print(f"login1-stub: ORPHANED SESSION — session {obj.sid} is active "
                  f"on VT {obj.record.vtnr} but no fds were handed off. VT "
                  f"mediation is NOT armed: the recovery console is unreachable "
                  f"until that session logs out and back in.", file=sys.stderr)

    try:
        bus.request_name('org.freedesktop.login1', dbus.bus.NAME_FLAG_REPLACE_EXISTING)
        print("login1-stub: Successfully acquired 'org.freedesktop.login1' name")
    except Exception as e:
        print(f"login1-stub: Failed to acquire name 'org.freedesktop.login1': {e}", file=sys.stderr)
        sys.exit(1)

    # kept referenced for the life of the loop: they hold the connections
    extra = own_extra_names(lambda: dbus.SystemBus(private=True), uid)

    driver = EventDriver(registry)
    how = (f"on change (inotify+vt+child, reconcile {RECONCILE_S:g} s)"
           if driver.start() == 'event' else f"every {VT_POLL_MS}ms (legacy)")
    print(f"login1-stub: watching {ACTIVE_VT_PATH} and {SESSIONS_DIR} {how} "
          f"(active VT {read_active_vt()}, "
          f"{len(registry.sessions)} session(s): "
          f"{' '.join(sorted(registry.sessions)) or 'none'})")

    loop = GLib.MainLoop()

    def shutdown_handler(sig, frame):
        print(f"login1-stub: Received signal {sig}, shutting down...")
        loop.quit()

    signal.signal(signal.SIGINT, shutdown_handler)
    signal.signal(signal.SIGTERM, shutdown_handler)

    # Deliberately via GLib rather than signal.signal(): re-exec has to run on
    # the main loop, where no D-Bus reply is half-written and no VT release is
    # mid-flight, not from an async signal handler between two bytecodes.
    def hup_handler():
        _say("login1-stub: SIGHUP — re-exec requested")
        # Only one session can hold VT mediation and taken device fds, and only
        # those are what the handoff exists to preserve. Re-exec through that
        # session so its release-in-flight check is the one that runs; with no
        # mediation anywhere, any session will do and there is nothing to lose.
        return _reexec_via(registry)

    unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGHUP, hup_handler)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGHUP})

    signal.pthread_sigmask(signal.SIG_UNBLOCK, VT_SIGNALS)
    if os.environ.get('SCHEMA_LOGIND_TEST_STOP_BEFORE_LOOP'):
        print('VT_SIGNAL_THREADS ' + json.dumps({
            'main': threading.get_native_id(),
            'threads': len(os.listdir('/proc/self/task')),
            'unblocked': vt_signal_unblocked_threads()}))
        return
    loop.run()

if __name__ == '__main__':
    main()
