#!/usr/bin/env python3
"""schema-doctor — diagnose-and-heal the schema-init logind seam.

Runs late (after a session exists) as a critical=0 oneshot and as a CLI.
Each invariant is a Check; the run loop snapshots before every SAFE heal and
backs out on failure or collateral so the box is never left worse. systemd,
still installed, is the oracle. Stdlib only — dbus is reached via busctl.
"""
import configparser
import fcntl
import glob
import json
import os
import pwd
import re
import shutil
import stat
import struct
import tempfile
import subprocess
import sys
import time
import contextlib
import fcntl
from dataclasses import dataclass
from typing import Any, Optional

SAFE, DEFERRED = "SAFE", "DEFERRED"
ROOT = os.environ.get("DOCTOR_ROOT") or "/"
GREEN, AMBER, RED = "GREEN", "AMBER", "RED"


@dataclass
class Finding:
    detail: str
    oracle_said: str = ""
    healable: bool = True
    color: str = ""     # overrides the grade's colour (one check, more than one severity)


@dataclass
class CheckResult:
    name: str
    summary: str
    state: str          # clean | healed | reported
    detail: str = ""
    oracle_said: str = ""
    action: str = ""
    grade: str = SAFE
    color: str = ""


class Check:
    name = "check"
    summary = ""
    grade = SAFE

    def detect(self) -> Optional[Finding]:
        raise NotImplementedError

    def explain(self, f: Finding) -> str:
        return f.detail

    def snapshot(self) -> Any:
        return None

    def heal(self, f: Finding) -> None:
        pass

    def verify(self) -> bool:
        return self.detect() is None

    def back_out(self, snap: Any) -> None:
        pass


def run_checks(checks, heal, force, flap=None, now=None):
    if now is None:
        now = time.time()
    results = {}
    order = []
    clean = []          # checks that detected healthy — watched for collateral
    aborted = False
    for c in checks:
        order.append(c.name)
        if aborted:
            results[c.name] = CheckResult(c.name, c.summary, "reported",
                                          "not run — earlier heal was rolled back",
                                          "", "run aborted", grade=c.grade)
            continue
        f = c.detect()
        if f is None:
            results[c.name] = CheckResult(c.name, c.summary, "clean", grade=c.grade)
            clean.append(c)
            if flap is not None:
                flap.recovered(c.name)
            continue
        will_heal = heal and f.healable and (c.grade == SAFE or c.name in force)
        if not will_heal:
            results[c.name] = CheckResult(c.name, c.summary, "reported",
                                          c.explain(f), f.oracle_said,
                                          "left as found (deferred)" if c.grade == DEFERRED
                                          else "detect-only", grade=c.grade, color=f.color)
            continue
        if flap is not None and c.grade == SAFE and c.name not in force:
            if not flap.should_heal(c.name, now):
                results[c.name] = CheckResult(
                    c.name, c.summary, "chronic", c.explain(f), f.oracle_said,
                    f"chronic — {FLAP_THRESHOLD}+ heals in {FLAP_WINDOW // 60}m, not re-healing",
                    grade=c.grade)
                continue
        snap = c.snapshot()
        c.heal(f)
        # collateral: did any previously-clean check just break?
        broke = next((x for x in clean if x.detect() is not None), None)
        if broke is not None:
            c.back_out(snap)
            results[c.name] = CheckResult(c.name, c.summary, "reported",
                                          c.explain(f), f.oracle_said,
                                          f"rolled back — heal broke {broke.name}", grade=c.grade)
            aborted = True
            continue
        if c.verify():
            results[c.name] = CheckResult(c.name, c.summary, "healed",
                                          c.explain(f), f.oracle_said, "healed", grade=c.grade)
            clean.append(c)
            if flap is not None:
                flap.record_heal(c.name, now)
        else:
            c.back_out(snap)
            results[c.name] = CheckResult(c.name, c.summary, "reported",
                                          c.explain(f), f.oracle_said,
                                          "heal did not resolve — rolled back", grade=c.grade)
    return [results[n] for n in order]


def result_color(r):
    if r.color:
        return r.color
    if r.state == "clean":
        return GREEN
    if r.state == "healed":
        return AMBER
    if r.state == "chronic":
        return RED
    return AMBER if r.grade == DEFERRED else RED   # reported


def overall_color(results):
    rank = {GREEN: 0, AMBER: 1, RED: 2}
    worst = GREEN
    for r in results:
        c = result_color(r)
        if rank[c] > rank[worst]:
            worst = c
    return worst


FLAP_THRESHOLD = 3
FLAP_WINDOW = 1800   # seconds


HARDENING_KEYS = ("no_new_privs", "private_tmp", "protect_system", "protect_home")


def hardening_default_on():
    try:
        return open(os.path.join(ROOT, "etc/schema-init/hardening-default")).read().strip() == "on"
    except OSError:
        return False


def svc_files(path):
    """path, then its drop-ins in the order PID 1 applies them (svc_dropins.h)."""
    d, base = os.path.split(path)
    stem = base[:-4]
    dirs = []
    if "@" in stem and stem.split("@", 1)[1]:
        dirs.append(os.path.join(d, stem.split("@", 1)[0] + "@.svc.d"))
    dirs.append(path + ".d")
    out = [path]
    for dd in dirs:
        try:
            names = sorted(os.listdir(dd))
        except OSError:
            continue
        for n in names:
            p = os.path.join(dd, n)
            if not n.startswith(".") and len(n) > 5 and n.endswith(".conf") and os.path.isfile(p):
                out.append(p)
    return out


def hardening_unannotated():
    """[(svc file, [knobs it leaves to the host default])], sorted by file."""
    out = []
    for path in sorted(glob.glob(os.path.join(ROOT, "etc/schema-init/services/*.svc"))):
        try:
            keys = {ln.split("=", 1)[0].strip()
                    for f in svc_files(path) for ln in open(f, errors="replace") if "=" in ln}
        except OSError:
            continue
        missing = [k for k in HARDENING_KEYS if k not in keys]
        if missing:
            out.append((os.path.basename(path), missing))
    return out


def _boot_id():
    try:
        return open(os.path.join(ROOT, "proc/sys/kernel/random/boot_id")).read().strip()
    except OSError:
        return ""


class FlapState:
    PATH = "var/lib/schema-init/doctor-state"

    def __init__(self, data):
        self.data = data

    @classmethod
    def load(cls):
        try:
            data = json.load(open(os.path.join(ROOT, cls.PATH)))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        data.setdefault("version", 1)
        data.setdefault("last_overall", GREEN)
        data.setdefault("last_run", 0)
        data.setdefault("checks", {})
        if not isinstance(data["checks"], dict):
            data["checks"] = {}
        bid = _boot_id()
        if data.get("boot_id") != bid:            # fresh boot -> fresh flap history
            data["boot_id"] = bid
            try:
                for c in data["checks"].values():
                    c["heals"] = []
                    c["chronic"] = False
                # its file is in /run: a red verify from the last boot is gone, not cleared
                if "verify" in data["checks"]:
                    data["checks"]["verify"]["last_state"] = GREEN
                    rank = {GREEN: 0, AMBER: 1, RED: 2}
                    data["last_overall"] = max((c.get("last_state", GREEN) for c in data["checks"].values()),
                                               key=lambda x: rank.get(x, 0), default=GREEN)
            except (AttributeError, TypeError):
                data["checks"] = {}
        return cls(data)

    @classmethod
    @contextlib.contextmanager
    def locked(cls):
        # the verify watch and the periodic run must not interleave load -> notify -> save
        p = os.path.join(ROOT, cls.PATH + ".lock")
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            fh = open(p, "a")
        except OSError:
            # non-root: the state it guards is root's and can't be saved anyway.
            # root must not lose the lock quietly: the watch and the periodic run
            # would interleave load -> notify -> save
            if os.geteuid() == 0:
                raise
            yield
            return
        with fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            yield

    def save(self, now=None):
        self.data["last_run"] = int(now if now is not None else time.time())
        p = os.path.join(ROOT, self.PATH)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + ".tmp", "w") as fh:
            json.dump(self.data, fh)
        os.replace(p + ".tmp", p)
        os.chmod(p, 0o644)

    def _c(self, name):
        return self.data["checks"].setdefault(
            name, {"heals": [], "chronic": False, "last_state": GREEN})

    def should_heal(self, name, now):
        c = self._c(name)
        c["heals"] = [t for t in c["heals"] if now - t < FLAP_WINDOW]
        if len(c["heals"]) >= FLAP_THRESHOLD:
            c["chronic"] = True
            return False
        c["chronic"] = False
        return True

    def record_heal(self, name, now):
        self._c(name)["heals"].append(int(now))

    def recovered(self, name):
        c = self._c(name)
        c["heals"] = []
        c["chronic"] = False

    def is_chronic(self, name):
        return self._c(name).get("chronic", False)


REGISTRY: list = []


# Active SSH sessions are ACTIVE=1 too, so the graphical one comes first.
def active_uid():
    sess = _sessions()
    names = sorted(n for n in sess if n != "31" and sess[n].get("UID", "").isdigit())
    def active(n):
        return sess[n].get("ACTIVE") == "1"
    for n in names:
        if active(n) and sess[n].get("TYPE") in ("wayland", "x11"):
            return int(sess[n]["UID"])
    for n in names:
        if active(n):
            return int(sess[n]["UID"])
    return int(sess[names[0]]["UID"]) if names else None


def _proc_table():
    tbl = []
    for d in sorted(glob.glob(os.path.join(ROOT, "proc/[0-9]*"))):
        try:
            uid = os.stat(d).st_uid
            cmd = open(os.path.join(d, "cmdline"), "rb").read() \
                    .replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:
            continue
        env = {}
        try:
            for kv in open(os.path.join(d, "environ"), "rb").read().split(b"\0"):
                k, sep, v = kv.partition(b"=")
                if sep:
                    env[k.decode(errors="replace")] = v.decode(errors="replace")
        except OSError:
            pass
        tbl.append({"pid": os.path.basename(d), "uid": uid, "cmd": cmd, "env": env})
    return tbl


# This runs as root and acts on what it finds in a process's environment, so any
# local user can present a process named or mentioning plasmashell. Only one the
# desktop user owns, with that name as argv0, counts.
def _desktop_proc(name, tbl=None):
    uid = active_uid()
    if uid in (None, 0):
        return None
    for p in tbl if tbl is not None else _proc_table():
        argv0 = p["cmd"].split(None, 1)[0] if p["cmd"] else ""
        if p["uid"] == uid and os.path.basename(argv0) == name:
            return p
    return None


# Paths under a user's home are theirs to swap at any moment: write with their uid,
# don't follow a final link, and don't block forever on a FIFO with no reader.
def _write_as_user(path, data, uid, mode):
    try:
        gid = pwd.getpwuid(uid).pw_gid
    except KeyError:
        gid = uid
    pid = os.fork()
    if pid == 0:
        try:
            if os.getuid() == 0:
                os.setgroups([])
                os.setgid(gid)
                os.setuid(uid)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_NONBLOCK, mode)
            os.write(fd, data.encode())
            os.fchmod(fd, mode)
            os.close(fd)
            os._exit(0)
        except BaseException:
            os._exit(1)
    _, st = os.waitpid(pid, 0)
    return os.WIFEXITED(st) and os.WEXITSTATUS(st) == 0


class CardInputAcl(Check):
    name = "card-input-acl"
    summary = "the logged-in user can open the uaccess-tagged devices (GPU, SDR/FIDO)"
    grade = SAFE

    def _nodes(self):
        return sorted(set(self._uaccess_db_nodes()))

    def _rdev_map(self):
        """(is_block, major, minor) -> real device-node path under ROOT/dev."""
        m = {}
        for dp, dirs, files in os.walk(os.path.join(ROOT, "dev")):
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

    def _uaccess_db_nodes(self):
        """Device nodes carrying the uaccess tag, per the udev database — this
        picks up usb/hidraw SDR and FIDO2 keys that the glob patterns miss."""
        dbdir = os.path.join(ROOT, "run/udev/data")
        try:
            entries = os.listdir(dbdir)
        except OSError:
            return []
        rdev = None
        out = []
        for name in entries:
            mm = re.fullmatch(r"([cb])(\d+):(\d+)", name)
            if not mm:
                continue
            try:
                body = open(os.path.join(dbdir, name)).read().splitlines()
            except OSError:
                continue
            if not any(ln == "Q:uaccess" or ln == "G:uaccess" for ln in body):
                continue
            path = None
            for ln in body:
                if ln.startswith("E:DEVNAME="):
                    path = os.path.join(ROOT, ln[10:].lstrip("/"))
                elif ln.startswith("N:"):
                    path = os.path.join(ROOT, "dev", ln[2:])
            if path is None:
                if rdev is None:
                    rdev = self._rdev_map()
                path = rdev.get((mm.group(1) == "b",
                                 int(mm.group(2)), int(mm.group(3))))
            if path and os.path.exists(path):
                out.append(path)
        return out

    def _getfacl(self, path):
        return subprocess.run(["getfacl", "-pn", path],
                              capture_output=True, text=True).stdout

    def _has_rw(self, path, uid):
        return f"user:{uid}:rw" in self._getfacl(path)

    def detect(self):
        uid = active_uid()
        if uid is None or uid == 0:
            return None
        missing = [n for n in self._nodes() if not self._has_rw(n, uid)]
        if not missing:
            return None
        return Finding(
            detail=f"uid {uid} lacks rw on: {', '.join(os.path.basename(m) for m in missing)}",
            oracle_said="systemd uaccess grants the active-seat user rw on these",
            healable=True)

    def snapshot(self):
        return {n: self._getfacl(n) for n in self._nodes()}

    def heal(self, f):
        uid = active_uid()
        for n in self._nodes():
            if not self._has_rw(n, uid):
                subprocess.run(["setfacl", "-m", f"u:{uid}:rw", n], check=False)

    def back_out(self, snap):
        for n, acl in snap.items():
            subprocess.run(["setfacl", "--set-file=-", n],
                           input=acl, text=True, check=False)


REGISTRY.append(CardInputAcl())


def _active_vtnr():
    rel = os.environ.get("SCHEMA_DOCTOR_ACTIVE_VT", "sys/class/tty/tty0/active")
    try:
        val = open(os.path.join(ROOT, rel)).read().strip()   # e.g. "tty1"
        return int(val[3:]) if val.startswith("tty") else None
    except (OSError, ValueError):
        return None


def _sessions():
    d = os.path.join(ROOT, "run/systemd/sessions")
    out = {}
    try:
        names = [n for n in os.listdir(d) if not n.endswith(".ref")]
    except FileNotFoundError:
        return out
    for n in names:
        kv = {}
        # what schema-logind counts (read_state_text): no link, no fifo to
        # hang on, root's (or ours, for a test root), not group/world writable
        try:
            fd = os.open(os.path.join(d, n), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                         | os.O_NOCTTY | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_uid not in (0, os.geteuid())
                    or st.st_mode & 0o022 or st.st_size > 64 * 1024):
                continue
            text = os.read(fd, 64 * 1024 + 1).decode("utf-8", "replace")
        except OSError:
            continue
        finally:
            os.close(fd)
        for line in text.splitlines():
            k, _, v = line.strip().partition("=")
            kv[k] = v
        out[n] = kv
    return out


class SessionSingle(Check):
    name = "session-single"
    summary = "one real desktop session, no orphaned placeholder"
    grade = DEFERRED

    def detect(self):
        sess = _sessions()
        if not sess:
            return None
        vtnr = _active_vtnr()
        orphan = "31" in sess and sess["31"].get("VTNR", "0") == "0"
        backed = any(s.get("VTNR") == str(vtnr) for s in sess.values()) if vtnr else False
        active_is_orphan = orphan and (len(sess) == 1 or not backed)
        if active_is_orphan:
            return Finding(
                detail="the active session is the synthesised placeholder #31 "
                       "(VTNR=0) — session registration lost the boot-time race",
                oracle_said=f"a real session should own the live VT (tty{vtnr})",
                healable=False)
        if vtnr and not backed:
            return Finding(
                detail=f"no registered session owns the active VT (tty{vtnr})",
                oracle_said=f"the logged-in session should carry VTNR={vtnr}",
                healable=False)
        return None


REGISTRY.append(SessionSingle())


class Login1Power(Check):
    name = "login1-power"
    summary = "login1 answers power, suspend, and inhibitor queries"
    grade = DEFERRED

    METHODS = ["CanPowerOff", "CanReboot", "CanSuspend", "CanHibernate", "ListInhibitors"]

    def probe(self, method):
        cmd = os.environ.get("SCHEMA_DOCTOR_BUSCTL", "busctl")
        try:
            r = subprocess.run(
                [cmd, "call", "org.freedesktop.login1", "/org/freedesktop/login1",
                 "org.freedesktop.login1.Manager", method],
                capture_output=True, text=True, timeout=5)
            return r.returncode, (r.stdout + r.stderr).strip()
        except Exception as e:
            return 1, str(e)

    def detect(self):
        failed = [m for m in self.METHODS if self.probe(m)[0] != 0]
        if not failed:
            return None
        return Finding(
            detail=f"login1 did not answer: {', '.join(failed)} "
                   "(this is why PowerDevil says settings could not be loaded)",
            oracle_said="systemd-logind answers all of these on the Manager interface",
            healable=False)


REGISTRY.append(Login1Power())


class DbusBus(Check):
    name = "dbus-bus"
    summary = "the D-Bus system bus is up (socket present and answering)"
    grade = DEFERRED

    def socket_path(self):
        return os.path.join(ROOT, "run/dbus/system_bus_socket")

    def socket_present(self):
        try:
            return stat.S_ISSOCK(os.stat(self.socket_path()).st_mode)
        except OSError:
            return False

    def probe(self):
        cmd = os.environ.get("SCHEMA_DOCTOR_BUSCTL", "busctl")
        try:
            r = subprocess.run(
                [cmd, "call", "org.freedesktop.DBus", "/org/freedesktop/DBus",
                 "org.freedesktop.DBus", "GetId"],
                capture_output=True, text=True, timeout=5)
            return r.returncode, (r.stdout + r.stderr).strip()
        except Exception as e:
            return 1, str(e)

    def detect(self):
        if not self.socket_present():
            return Finding(
                detail=f"{self.socket_path()} is missing — the D-Bus system bus did "
                       "not come up, so login1/systemd1 and every desktop service "
                       "that needs the bus are unreachable",
                oracle_said="dbus.service binds /run/dbus/system_bus_socket at boot",
                healable=False)
        rc, out = self.probe()
        if rc != 0:
            return Finding(
                detail="the system bus socket exists but org.freedesktop.DBus did not "
                       f"answer GetId: {out}",
                oracle_said="the bus driver answers GetId on every healthy bus",
                healable=False)
        return None


REGISTRY.append(DbusBus())


# linux/vt.h
VT_GETMODE = 0x5601
VT_AUTO, VT_PROCESS = 0x00, 0x01


class VtMediation(Check):
    name = "vt-mediation"
    summary = "Ctrl+Alt+F-keys are mediated (VT switching won't freeze the screen)"
    grade = SAFE

    def vt_mode(self):
        env = os.environ.get("SCHEMA_DOCTOR_VT_MODE")
        if env:
            return env
        try:
            fd = os.open(os.path.join(ROOT, "dev/tty0"), os.O_RDONLY | os.O_NOCTTY)
        except OSError:
            return "unknown"
        try:
            buf = fcntl.ioctl(fd, VT_GETMODE, struct.pack("bbhhh", 0, 0, 0, 0, 0))
            mode = struct.unpack("bbhhh", buf)[0]
            return "process" if mode == VT_PROCESS else "auto"
        except OSError:
            return "unknown"
        finally:
            os.close(fd)

    def rearm(self):
        cmd = os.environ.get("SCHEMA_DOCTOR_BUSCTL", "busctl")
        subprocess.run(
            [cmd, "call", "org.freedesktop.login1", "/org/freedesktop/login1",
             "org.schema.logind1.Manager", "RearmVtMediation"],
            capture_output=True, text=True, check=False, timeout=5)

    def detect(self):
        m = self.vt_mode()
        if m in ("process", "unknown"):     # unknown = can't prove broken; don't cry wolf
            return None
        return Finding(
            detail="the active VT is in kernel-native switching (VT_AUTO), not "
                   "mediated by schema-logind — switching consoles can freeze the screen",
            oracle_said="logind puts the session's VT in VT_PROCESS mode",
            healable=True)

    def heal(self, f):
        try:
            self.rearm()
        except Exception:
            pass

    def verify(self):
        return self.vt_mode() == "process"


REGISTRY.append(VtMediation())


class HardeningAnnotation(Check):
    name = "hardening-annotation"
    summary = "every .svc sets each hardening knob explicitly (host default is on)"
    grade = DEFERRED

    def detect(self):
        if not hardening_default_on():
            return None
        bad = hardening_unannotated()
        if not bad:
            return None
        return Finding(
            detail=f"{len(bad)} .svc leave knobs to the host hardening default: "
                   + "; ".join(f"{n} ({','.join(m)})" for n, m in bad),
            oracle_said="each unit's own hardening directives decide; nothing is implied",
            healable=False)


REGISTRY.append(HardeningAnnotation())


def orphan_dropins():
    """*.svc.d directories no .svc will ever read."""
    svcdir = os.path.join(ROOT, "etc/schema-init/services")
    svcs = {os.path.basename(p) for p in glob.glob(os.path.join(svcdir, "*.svc"))}
    out = []
    for d in sorted(glob.glob(os.path.join(svcdir, "*.svc.d"))):
        base = os.path.basename(d)[:-2]
        if base.endswith("@.svc"):
            prefix = base[:-4]
            used = any(s.startswith(prefix) and s != base for s in svcs)
        else:
            used = base in svcs
        if not used:
            out.append(os.path.basename(d))
    return out


class OrphanDropins(Check):
    name = "orphan-dropins"
    summary = "every .svc.d drop-in directory belongs to a .svc"
    grade = DEFERRED

    def detect(self):
        bad = orphan_dropins()
        if not bad:
            return None
        return Finding(
            detail="drop-in directories with no matching .svc (never applied): " + ", ".join(bad),
            oracle_said="a drop-in only modifies an existing .svc; it never creates one",
            healable=False)


REGISTRY.append(OrphanDropins())


_TIMER_KEYS = ("on_calendar=", "on_boot_sec=", "on_active_sec=")
# PID 1 owns these jobs itself (tmpfiles, journal, …); schema-import skips them too.
_RECLAIMED_TIMERS = ("systemd-",)


def _unit_sections(path):
    out, sec = {}, None
    try:
        for ln in open(path, errors="replace"):
            ln = ln.strip()
            if ln.startswith("[") and ln.endswith("]"):
                sec = ln[1:-1]
            elif sec and "=" in ln and not ln.startswith(("#", ";")):
                k, v = ln.split("=", 1)
                out.setdefault(sec, {})[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def _find_unit(name):
    for d in ("etc/systemd/system", "run/systemd/system", "usr/lib/systemd/system", "lib/systemd/system"):
        p = os.path.join(ROOT, d, name)
        if os.path.exists(p):
            return p
    return None


def _real(exe):
    return os.path.realpath(os.path.join(ROOT, exe.lstrip("/")))


def unported_timers():
    """[(timer, shipped equivalent or None)] for timers systemd enabled that no
    .svc schedules. Matched by the name schema-import gives it, or by a timer
    .svc running the same binary as the timer's service."""
    svcdir = os.path.join(ROOT, "etc/schema-init/services")
    names, timer_exes = set(), set()
    for p in glob.glob(os.path.join(svcdir, "*.svc")):
        names.add(os.path.basename(p)[:-4])
        try:
            lines = open(p, errors="replace").read().splitlines()
        except OSError:
            continue
        exe = [ln[5:].strip() for ln in lines if ln.startswith("exec=")]
        if exe and any(ln.startswith(_TIMER_KEYS) for ln in lines):
            timer_exes.add(_real(exe[-1]))
    out = []
    for link in sorted(glob.glob(os.path.join(ROOT, "etc/systemd/system/*.wants/*.timer"))):
        t = os.path.basename(link)
        if "@" in t or t.startswith(_RECLAIMED_TIMERS) or any(t == o for o, _ in out):
            continue
        if os.path.islink(link) and os.readlink(link) == "/dev/null":
            continue
        stem = t[:-6]
        unit = _unit_sections(_find_unit(t) or "").get("Timer", {}).get("Unit") or stem + ".service"
        if {stem, unit.rsplit(".", 1)[0]} & names:
            continue
        svc = _find_unit(unit)
        if not svc:
            continue                    # nothing to run; systemd would fail it too
        argv = _unit_sections(svc).get("Service", {}).get("ExecStart", "").lstrip("@-:+!").split()
        if argv and argv[0].startswith("/") and _real(argv[0]) in timer_exes:
            continue
        shipped = os.path.join(ROOT, "usr/share/schema-init/services", stem + ".svc")
        out.append((t, shipped if os.path.exists(shipped) else None))
    return out


class UnportedTimers(Check):
    name = "unported-timers"
    summary = "every timer systemd enabled has a schema .svc that schedules it"
    grade = DEFERRED

    def detect(self):
        bad = unported_timers()
        if not bad:
            return None
        fixes = []
        for t, shipped in bad:
            if shipped:
                fixes.append(f"{t}: cp {shipped[len(ROOT.rstrip('/')):]} /etc/schema-init/services/ "
                             f"&& schema-ctl add /etc/schema-init/services/{os.path.basename(shipped)}")
            else:
                fixes.append(f"{t}: schema-import {t}")
        return Finding(
            detail=f"{len(bad)} enabled systemd timer(s) never run under schema-init — "
                   + "; ".join(fixes)
                   + " (or remove its timers.target.wants link if the job is moot here)",
            oracle_said="systemd fires each enabled .timer from timers.target",
            healable=False)


REGISTRY.append(UnportedTimers())


class PowerDevilRunning(Check):
    name = "powerdevil-running"
    summary = "PowerDevil is running so power and screen-lock settings load"
    grade = DEFERRED

    def detect(self):
        if active_uid() in (None, 0):
            return None
        tbl = _proc_table()
        # The boot run fires when the session registers, ~5 s before
        # plasma-session-start brings up plasmashell and then PowerDevil;
        # checking then flagged it on every boot (#490). The periodic run
        # catches one that never starts. _desktop_proc, not a substring: the
        # session scripts' own `pgrep ... plasmashell` polls would match.
        if (not _desktop_proc("plasmashell", tbl)
                or _desktop_proc("org_kde_powerdevil", tbl)):
            return None
        return Finding(
            detail="PowerDevil is not running — its /etc/xdg/autostart entry carries "
                   "X-systemd-skip=true and there is no systemd --user to start it, so "
                   "the power and screen-lock settings report the service is not running "
                   "and cannot load",
            oracle_said="systemd --user starts plasma-powerdevil.service at login",
            healable=False)


REGISTRY.append(PowerDevilRunning())


class SessionAgents(Check):
    name = "session-agents"
    summary = "KDE's global-shortcut and polkit auth agents are running"
    grade = DEFERRED

    AGENTS = [
        (("kglobalacceld", "kwin_wayland", "kglobalaccel5"), "kglobalacceld (global shortcuts)"),
        (("polkit-kde-authentication-agent-1",), "polkit-kde-authentication-agent-1 (authorization prompts)"),
    ]

    def detect(self):
        if active_uid() in (None, 0):
            return None
        tbl = _proc_table()
        # _desktop_proc, not a substring: earlyoom's --avoid list names
        # plasmashell and kwin_wayland, and session scripts pgrep for them
        if not _desktop_proc("plasmashell", tbl):
            return None                              # not a live KDE desktop
        missing = [label for needles, label in self.AGENTS
                   if not any(_desktop_proc(n, tbl) for n in needles)]
        if not missing:
            return None
        return Finding(
            detail="not running: " + "; ".join(missing) + " — their /etc/xdg/autostart "
                   "entries carry X-systemd-skip=true and there is no systemd --user to "
                   "start them, so global shortcuts and authorization prompts are dead",
            oracle_said="systemd --user starts these from the plasma session at login",
            healable=False)


REGISTRY.append(SessionAgents())


class KsycocaLoop(Check):
    name = "ksycoca-loop"
    summary = "Plasma processes agree on the menu prefix (no ksycoca rebuild storm)"
    grade = DEFERRED

    def detect(self):
        tbl = _proc_table()
        pl = _desktop_proc("plasmashell", tbl)
        kd = _desktop_proc("kded6", tbl)
        if not pl or not kd:
            return None
        a = pl["env"].get("XDG_MENU_PREFIX", "")
        b = kd["env"].get("XDG_MENU_PREFIX", "")
        if a == b:
            return None
        return Finding(
            detail=f"plasmashell and kded6 disagree on XDG_MENU_PREFIX "
                   f"(plasmashell={a or 'unset'!r}, kded6={b or 'unset'!r}) — each "
                   "rebuilds ksycoca to its own menu view about once a second, pinning "
                   "a CPU core; that is the ~2-second desktop and video stutter",
            oracle_said="systemd --user gives every session process one consistent "
                        "XDG_MENU_PREFIX",
            healable=False)


REGISTRY.append(KsycocaLoop())


class PanelLauncherPaths(Check):
    name = "panel-launcher-paths"
    summary = "panel pins resolve by app-id, not by fragile file:// drive paths"
    grade = DEFERRED

    APPLETS_REL = ".config/plasma-org.kde.plasma.desktop-appletsrc"

    def detect(self):
        p = _desktop_proc("plasmashell")
        home = p["env"].get("HOME") if p else None
        if not home:
            return None
        path = os.path.join(home, self.APPLETS_REL)
        # root reading a path the user controls: no links, no blocking on a FIFO
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, errors="replace") as fh:
                lines = fh.read().splitlines()
        except OSError:
            return None
        bad = []
        for line in lines:
            if line.startswith("launchers="):
                bad += [e for e in line[len("launchers="):].split(",")
                        if e.startswith("file://")]
        if not bad:
            return None
        return Finding(
            detail=f"{len(bad)} panel pin(s) are stored as file:// absolute paths "
                   f"(e.g. {bad[0]}); when the drive mounts after login the pin can't "
                   "resolve and Plasma silently drops it. Rewriting them to "
                   "applications:<app-id>.desktop resolves through ksycoca instead",
            oracle_said="app-id pins resolve via XDG_DATA_DIRS, independent of mount order",
            healable=False)


REGISTRY.append(PanelLauncherPaths())


DEDUP_GUARD_REL = ".config/plasma-workspace/env/zzzz-dedup-xdg-data-dirs.sh"
DEDUP_GUARD = """#!/bin/sh
# schema-doctor: collapse duplicate XDG_DATA_DIRS entries (snapd double-add).
# Named zzzz-* so it sources LAST, after the env.d replay re-adds the double.
if [ -n "$XDG_DATA_DIRS" ]; then
    _out=""
    _oldifs=$IFS
    IFS=:
    for _d in $XDG_DATA_DIRS; do
        case ":$_out:" in
            *":$_d:"*) ;;
            *) _out="${_out:+$_out:}$_d" ;;
        esac
    done
    IFS=$_oldifs
    export XDG_DATA_DIRS="$_out"
fi
"""


class XdgDataDirsDup(Check):
    name = "xdg-data-dirs-dup"
    summary = "XDG_DATA_DIRS carries no duplicate entries (the cause under the ksycoca stutter)"
    grade = SAFE

    def _plasma(self):
        return _desktop_proc("plasmashell")

    def _guard(self, home):
        return os.path.join(home, DEDUP_GUARD_REL)

    def detect(self):
        p = self._plasma()
        if not p:
            return None
        home = p["env"].get("HOME")
        parts = [d for d in p["env"].get("XDG_DATA_DIRS", "").split(":") if d]
        if len(parts) == len(set(parts)):
            return None
        if home and os.path.exists(self._guard(home)):
            return None
        dupes = sorted({d for d in parts if parts.count(d) > 1})
        return Finding(
            detail=f"plasmashell's XDG_DATA_DIRS repeats {', '.join(dupes)} — snapd is "
                   "added twice, so session apps keep the doubled value while deduped "
                   "ones do not; that fingerprint split drives the ksycoca rebuild loop. "
                   "A persistent dedup guard fixes it from the next login",
            oracle_said="systemd --user sources environment.d once, without doubling",
            healable=bool(home))

    def snapshot(self):
        p = self._plasma()
        home = p["env"].get("HOME") if p else None
        g = self._guard(home) if home else None
        return {"guard": g, "existed": bool(g and os.path.exists(g))}

    def heal(self, f):
        p = self._plasma()
        home = p["env"].get("HOME") if p else None
        if not home:
            return
        _write_as_user(self._guard(home), DEDUP_GUARD, p["uid"], 0o755)

    def verify(self):
        p = self._plasma()
        home = p["env"].get("HOME") if p else None
        return bool(home and os.path.exists(self._guard(home)))

    def back_out(self, snap):
        if snap and snap.get("guard") and not snap.get("existed"):
            try:
                os.remove(snap["guard"])
            except OSError:
                pass


REGISTRY.append(XdgDataDirsDup())


NVIDIA_EGL_DIR = "usr/share/egl/egl_external_platform.d"
NVIDIA_WAYLAND_JSON = NVIDIA_EGL_DIR + "/10_nvidia_wayland.json"
NVIDIA_GBM_JSON = NVIDIA_EGL_DIR + "/15_nvidia_gbm.json"
NVIDIA_WAYLAND_ICD = {
    "file_format_version": "1.0.0",
    "ICD": {"library_path": "libnvidia-egl-wayland.so.1"},
}


class NvidiaWaylandEgl(Check):
    name = "nvidia-wayland-egl"
    summary = "NVIDIA's Wayland EGL platform is registered (no llvmpipe CPU burn)"
    grade = SAFE

    def _p(self, rel):
        return os.path.join(ROOT, rel)

    def detect(self):
        if not os.path.exists(self._p("dev/nvidia0")):
            return None                              # no NVIDIA → irrelevant
        if not os.path.exists(self._p(NVIDIA_GBM_JSON)):
            return None                              # egl-wayland not installed → not this wound
        if os.path.exists(self._p(NVIDIA_WAYLAND_JSON)):
            return None
        return Finding(
            detail="the packaged egl_external_platform.d/10_nvidia_wayland.json is "
                   "missing while its 15_nvidia_gbm.json sibling is present — EGL has no "
                   "NVIDIA provider for Wayland, so GL clients fall back to the llvmpipe "
                   "software rasteriser and burn CPU. Restoring the registration puts new "
                   "windows back on the GPU",
            oracle_said="egl-wayland ships this file; rpm -V lists it as missing",
            healable=True)

    def snapshot(self):
        return {"existed": os.path.exists(self._p(NVIDIA_WAYLAND_JSON))}

    def heal(self, f):
        p = self._p(NVIDIA_WAYLAND_JSON)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            json.dump(NVIDIA_WAYLAND_ICD, fh, indent=4)
            fh.write("\n")
        os.chmod(p, 0o644)

    def verify(self):
        return os.path.exists(self._p(NVIDIA_WAYLAND_JSON))

    def back_out(self, snap):
        if snap and not snap.get("existed"):
            try:
                os.remove(self._p(NVIDIA_WAYLAND_JSON))
            except OSError:
                pass


REGISTRY.append(NvidiaWaylandEgl())

def _has_valid_init(options_line):
    for tok in (options_line or "").split():
        if tok.startswith("init=") and "schema-init" in tok:
            return True
    return False


def _cmdline_extra_tokens():
    """Host-specific kernel cmdline tokens from kernel-cmdline.d/*.conf, parsed
    the same way the kernel-install hook's extra_args() does."""
    d = os.path.join(ROOT, "etc/schema-init/kernel-cmdline.d")
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return []
    tokens = []
    for n in names:
        if not n.endswith(".conf"):
            continue
        try:
            fh = open(os.path.join(d, n))
        except OSError:
            continue
        for line in fh:
            line = line.split("#", 1)[0].strip()
            if line:
                tokens.extend(line.split())
    return tokens


def _resolve_schema_init_bin():
    override = os.environ.get("SCHEMA_INIT_BIN")
    if override:
        return override
    return shutil.which("schema-init")


def _read_saved_entry():
    cmd = os.environ.get("SCHEMA_DOCTOR_GRUB2_EDITENV", "grub2-editenv")
    try:
        r = subprocess.run([cmd, "-", "list"], capture_output=True, text=True, timeout=5)
    except Exception:
        return None
    for line in r.stdout.splitlines():
        if line.startswith("saved_entry="):
            return line[len("saved_entry="):].strip()
    return None


def _set_saved_entry(name):
    cmd = os.environ.get("SCHEMA_DOCTOR_GRUB2_EDITENV", "grub2-editenv")
    try:
        subprocess.run([cmd, "-", "set", f"saved_entry={name}"], timeout=5, check=False)
    except Exception:
        pass


def _normalize_pin(raw):
    pin = raw.strip()
    if pin.endswith(".conf"):
        pin = pin[: -len(".conf")]
    return pin


class BootEntryIntegrity(Check):
    name = "boot-entry-integrity"
    summary = "schema BLS entries keep init=schema-init; saved_entry stays on one"
    grade = SAFE

    def _entries(self):
        return sorted(glob.glob(os.path.join(ROOT, "boot/loader/entries/schema-*.conf")))

    def _options_line(self, path):
        try:
            lines = open(path).readlines()
        except OSError:
            return None, None
        for i, line in enumerate(lines):
            if line.startswith("options "):
                return i, line.rstrip("\n")
        return None, None

    def _missing_tokens(self, options_line, extras):
        missing = []
        if not _has_valid_init(options_line):
            missing.append("init=schema-init")
        line_tokens = set((options_line or "").split())
        for tok in extras:
            if tok not in line_tokens:
                missing.append(tok)
        return missing

    def _saved_entry_problem(self):
        saved = _read_saved_entry()
        if saved is None:
            return None
        path = os.path.join(ROOT, "boot/loader/entries", saved + ".conf")
        if not os.path.isfile(path):
            return f"saved_entry={saved} has no entry file (dangling)"
        _, line = self._options_line(path)
        if not saved.startswith("schema-") and not _has_valid_init(line):
            return f"saved_entry={saved} is not a schema entry"
        return None

    def detect(self):
        entries = self._entries()
        extras = _cmdline_extra_tokens()
        broken = {}
        for path in entries:
            _, line = self._options_line(path)
            missing = self._missing_tokens(line, extras)
            if missing:
                broken[os.path.basename(path)] = missing
        saved_problem = self._saved_entry_problem() if entries else None
        if not broken and not saved_problem:
            return None
        parts = []
        if broken:
            parts.append("entries missing tokens: " + "; ".join(
                f"{name}: {','.join(toks)}" for name, toks in broken.items()))
        if saved_problem:
            parts.append(saved_problem)
        return Finding(
            detail="; ".join(parts),
            oracle_said="every schema-*.conf carries init=<schema-init> plus this "
                        "host's kernel-cmdline.d extras, and saved_entry points at "
                        "one of them",
            healable=True)

    def _rewrite_options(self, path, idx, new_line):
        lines = open(path).readlines()
        lines[idx] = new_line + "\n"
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            fh.writelines(lines)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        dirfd = os.open(os.path.dirname(path), os.O_RDONLY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)

    def _heal_entries(self, extras):
        for path in self._entries():
            idx, line = self._options_line(path)
            if line is None:
                continue
            missing = self._missing_tokens(line, extras)
            if not missing:
                continue
            body = line[len("options "):] if line.startswith("options ") else line
            tokens = body.split()
            needs_init = not _has_valid_init(line)
            if needs_init:
                init_bin = _resolve_schema_init_bin()
                if init_bin is None:
                    continue   # can't verify a real path -- leave reported, not healed
                tokens = [t for t in tokens if not t.startswith("init=")]
                tokens.append(f"init={init_bin}")
            for tok in extras:
                if tok not in tokens:
                    tokens.append(tok)
            new_line = "options " + " ".join(tokens)
            self._rewrite_options(path, idx, new_line)

    def _pin_target(self):
        marker = os.path.join(ROOT, "etc/schema-init/boot-default")
        try:
            raw = open(marker).read()
        except OSError:
            return None
        pin = _normalize_pin(raw)
        if pin and pin.startswith("schema-") and os.path.isfile(
                os.path.join(ROOT, "boot/loader/entries", pin + ".conf")):
            return pin
        return None

    def _newest_entry(self):
        entries = self._entries()
        if not entries:
            return None
        keyed = {}
        for e in entries:
            name = os.path.basename(e)[len("schema-"):-len(".conf")]
            m = re.search(r"\d.*", name)
            version_key = m.group(0) if m else name
            keyed[version_key] = name
        try:
            r = subprocess.run(["sort", "-V"], input="\n".join(keyed.keys()),
                                capture_output=True, text=True, timeout=5)
        except Exception:
            return None
        ordered = [k for k in r.stdout.splitlines() if k]
        if not ordered:
            return None
        return f"schema-{keyed[ordered[-1]]}"

    def _heal_saved_entry(self):
        problem = self._saved_entry_problem()
        if problem is None:
            return
        target = self._pin_target() or self._newest_entry()
        if target:
            _set_saved_entry(target)

    def heal(self, f):
        extras = _cmdline_extra_tokens()
        self._heal_entries(extras)
        self._heal_saved_entry()

    def snapshot(self):
        snap = {"entries": {}, "saved_entry": _read_saved_entry()}
        for path in self._entries():
            _, line = self._options_line(path)
            snap["entries"][path] = line
        return snap

    def back_out(self, snap):
        for path, line in snap.get("entries", {}).items():
            if line is None:
                continue
            idx, _ = self._options_line(path)
            if idx is not None:
                self._rewrite_options(path, idx, line)
        if snap.get("saved_entry") is not None:
            _set_saved_entry(snap["saved_entry"])


REGISTRY.append(BootEntryIntegrity())


class NmProfileIface(Check):
    name = "nm-profile-iface"
    summary = "NetworkManager profiles name interfaces that exist (kernel names, no rename)"
    grade = DEFERRED

    TYPES = {"ethernet", "802-3-ethernet", "wifi", "802-11-wireless"}

    def _nics(self):
        d = os.path.join(ROOT, "sys/class/net")
        out = {}
        try:
            names = os.listdir(d)
        except OSError:
            return out
        for n in names:
            try:
                out[n] = open(os.path.join(d, n, "address")).read().strip().lower()
            except OSError:
                out[n] = ""
        return out

    def detect(self):
        nics = self._nics()
        if not nics:
            return None
        by_mac = {mac: n for n, mac in nics.items() if mac}
        bad = []
        for path in sorted(glob.glob(os.path.join(
                ROOT, "etc/NetworkManager/system-connections/*.nmconnection"))):
            cp = configparser.ConfigParser(interpolation=None, strict=False)
            try:
                cp.read(path)
            except (configparser.Error, OSError, UnicodeDecodeError):
                continue
            if cp.get("connection", "type", fallback="") not in self.TYPES:
                continue
            ifname = cp.get("connection", "interface-name", fallback="").strip()
            if not ifname or ifname in nics:
                continue
            mac = (cp.get("ethernet", "mac-address", fallback="")
                   or cp.get("wifi", "mac-address", fallback="")).strip().lower()
            if mac and mac not in by_mac:
                continue                             # its NIC is simply absent
            pid = cp.get("connection", "id", fallback=os.path.basename(path))
            hint = f" (its MAC is on {by_mac[mac]})" if mac else ""
            bad.append(f"'{pid}' wants {ifname}{hint}")
        if not bad:
            return None
        return Finding(
            detail="NetworkManager profile(s) bound to an interface name that does not "
                   "exist: " + "; ".join(bad) + " — the NIC came up under a different "
                   "name than the profile was saved against (kernel eth0/wlan0 vs "
                   "predictable enp6s0, see /etc/schema-init/net-naming), so the profile "
                   "never activates and NM shows the link as disconnected. Fix with "
                   "nmcli con modify <id> connection.interface-name \"\" (unpin)",
            oracle_said="profile interface-name matches the NIC's current name",
            healable=False)


REGISTRY.append(NmProfileIface())


class PstoreCrash(Check):
    name = "pstore-crash"
    summary = "the previous boot did not end in a kernel panic or oops"
    grade = DEFERRED

    def detect(self):
        try:
            dest = open(os.path.join(ROOT, "run/schema-init/pstore-harvested")).read().strip()
        except OSError:
            return None
        if not dest:
            return None
        return Finding(
            detail="the kernel left crash records from the previous boot in pstore; "
                   "PID 1 archived them to " + dest + " — read the dmesg-* "
                   "files there for the panic/oops trace",
            oracle_said="systemd-pstore archives /sys/fs/pstore to /var/lib/systemd/pstore",
            healable=False)


REGISTRY.append(PstoreCrash())


VERIFY_STATUS = "run/schema-init/verify-status"


def read_verify_status():
    st = {"fail": []}
    try:
        # FAIL lines carry fstab paths and entry ids verbatim: any bytes
        for ln in open(os.path.join(ROOT, VERIFY_STATUS), errors="replace"):
            k, sep, v = ln.rstrip("\n").partition("=")
            if not sep:
                continue
            if k == "fail":
                st["fail"].append(v)
            else:
                st[k] = v
    except OSError:
        pass
    return st


# The desktop's Restart is not verify-gated (Plasma has ended the session before it
# calls Reboot); the warning comes here instead, the moment a real verify run finds it
class MigratePackage(Check):
    name = "migrate-package"
    summary = "schema-init-migrate is installed, so upgrades bring the service fixes"
    grade = DEFERRED

    def detect(self):
        try:
            with open(os.path.join(ROOT, "proc/1/comm")) as fh:
                if fh.read().strip() != "schema-init":
                    return None
        except OSError:
            return None
        # Ask rpm, not the package's folder: make install-migrate fills that too. Only
        # the RPMs are split this way; the deb and a source build have no such package.
        try:
            base, migrate = (
                subprocess.run(["rpm", "-q", p], capture_output=True, timeout=20).returncode == 0
                for p in ("schema-init", "schema-init-migrate"))
        except (OSError, subprocess.SubprocessError):
            return None
        if migrate or not base:
            return None
        return Finding(
            detail="schema-init-migrate is not installed, so this box has no systemctl command for "
                   "schema-init and upgrades add no service fixes — run: "
                   "sudo dnf install schema-init-migrate",
            healable=False, color=AMBER)   # a set colour puts the command in --status


REGISTRY.append(MigratePackage())


class VerifyStatus(Check):
    name = "verify"
    summary = "the last verify run found nothing that breaks the next boot"
    grade = DEFERRED

    def detect(self):
        st = read_verify_status()
        code = st.get("exit")
        if code == "1":
            first = st["fail"][0] if st["fail"] else st.get("result", "a FAIL")
            return Finding(detail="next boot may fail: " + first + " — run schema-ctl verify",
                           oracle_said="systemd has no pre-reboot check", healable=False, color=RED)
        if code in ("2", "3"):
            return Finding(detail="verify: " + st.get("result", "") + " — see schema-ctl verify",
                           healable=False, color=AMBER)
        return None


REGISTRY.append(VerifyStatus())


def read_config():
    heal = True
    disabled = set()
    notify = True
    path = os.path.join(ROOT, "etc/schema-init/doctor.conf")
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip()
                if k == "heal" and v.lower() in ("no", "off", "0", "false"):
                    heal = False
                elif k == "disable":
                    disabled |= {x.strip() for x in v.split(",") if x.strip()}
                elif k == "notify" and v.lower() in ("no", "off", "0", "false"):
                    notify = False
    except FileNotFoundError:
        pass
    return heal, disabled, notify


def render_report(results):
    lines = ["=== schema-doctor report ===", ""]
    for r in results:
        lines.append(f"[{r.state.upper()}] {r.name} — {r.summary}")
        if r.detail:
            lines.append(f"    found:  {r.detail}")
        if r.oracle_said:
            lines.append(f"    systemd would: {r.oracle_said}")
        if r.action:
            lines.append(f"    action: {r.action}")
        lines.append("")
    return "\n".join(lines)


def render_json(results):
    return json.dumps([r.__dict__ for r in results], indent=2)


def write_report(text):
    d = os.path.join(ROOT, "var/log/schema-init")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "doctor-report.txt")
    with open(p, "w") as fh:
        fh.write(text)
    os.chmod(p, 0o644)
    return p


def render_status(results, mode):
    ov = overall_color(results)
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    lines = [f"schema-doctor: {ov}   {ts}   mode={mode}"]
    for r in results:
        lines.append(f"  {result_color(r):<6} {r.name:<22} {_shown(r) or ''}")
    return "\n".join(lines) + "\n"


def status_json(results, mode):
    return json.dumps({
        "overall": overall_color(results),
        "mode": mode,
        "ts": int(time.time()),
        "checks": [{"name": r.name, "color": result_color(r), "state": r.state,
                    "detail": r.detail, "action": r.action} for r in results],
    }, indent=2)


# --verify-only: replace one entry in the last full run's status, keep the rest
def patch_status(r):
    try:
        doc = json.loads(read_status_json())
    except ValueError:
        doc = {}
    if not isinstance(doc, dict):
        doc = {}
    raw = doc.get("checks")
    # a hand-edited or truncated file: keep only entries this code can render
    checks = [c for c in (raw if isinstance(raw, list) else [])
              if isinstance(c, dict) and isinstance(c.get("name"), str) and c["name"] != r.name]
    for c in checks:
        if c.get("color") not in (GREEN, AMBER, RED):
            c["color"] = GREEN
    checks.append({"name": r.name, "color": result_color(r), "state": r.state,
                   "detail": r.detail, "action": r.action})
    rank = {GREEN: 0, AMBER: 1, RED: 2}
    ov = max((c["color"] for c in checks), key=lambda x: rank[x], default=GREEN)
    doc.update(overall=ov, checks=checks, ts=int(time.time()))
    # before any full run the stored mode is "" (read_status_json's placeholder)
    if not doc.get("mode"):
        doc["mode"] = "verify"
    lines = [f"schema-doctor: {ov}   {time.strftime('%Y-%m-%d %H:%M:%S')}   mode={doc['mode']}"]
    for c in checks:
        tail = c["detail"] if c["name"] == r.name else (c.get("action") or c.get("detail") or "")
        lines.append(f"  {c['color']:<6} {c['name']:<22} {tail}")
    write_status("\n".join(lines) + "\n")
    write_status_json(json.dumps(doc, indent=2))


# temp + rename: the panel and --status read these while a run rewrites them
def _write_atomic(name, text):
    d = os.path.join(ROOT, "run/schema-init")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, name)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=name + ".")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, p)
    except BaseException:
        os.unlink(tmp)
        raise
    return p


def write_status(text):
    return _write_atomic("doctor-status", text)


def read_status():
    try:
        return open(os.path.join(ROOT, "run/schema-init/doctor-status")).read()
    except OSError:
        return "schema-doctor: no status yet (run --heal or wait for the periodic timer)\n"


def write_status_json(text):
    return _write_atomic("doctor-status.json", text)


def read_status_json():
    try:
        return open(os.path.join(ROOT, "run/schema-init/doctor-status.json")).read()
    except OSError:
        return json.dumps({"overall": "UNKNOWN", "mode": "", "ts": 0, "checks": []})


def active_session_env():
    uid = active_uid()
    for p in _proc_table():
        if p["uid"] == uid and p["env"].get("DBUS_SESSION_BUS_ADDRESS"):
            return uid, p["env"]
    return uid, None


def _notify_argv(uid, summary, body):
    return ["setpriv", "--reuid", str(uid), "--regid", str(uid), "--clear-groups",
            "notify-send", "-a", "schema-doctor", "--", summary, body]


def notify_send(uid, env, summary, body):
    if uid is None or not env or not env.get("DBUS_SESSION_BUS_ADDRESS"):
        return
    child = {"DBUS_SESSION_BUS_ADDRESS": env["DBUS_SESSION_BUS_ADDRESS"],
             "DISPLAY": env.get("DISPLAY", ""),
             "WAYLAND_DISPLAY": env.get("WAYLAND_DISPLAY", ""),
             "XDG_RUNTIME_DIR": env.get("XDG_RUNTIME_DIR", f"/run/user/{uid}"),
             "PATH": "/usr/bin:/bin"}
    try:
        subprocess.run(_notify_argv(uid, summary, body), env=child,
                       timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def _shown(r):
    # a colour override is a check that judges, not heals: its detail is the news
    return r.detail if r.color else (r.action or r.detail)


# partial: results is a subset (--verify-only), so the overall comes from every
# check's stored state, not from these alone
def notify_transitions(results, flap, enabled, partial=False):
    events, cleared = [], []
    for r in results:
        col = result_color(r)
        prev = flap._c(r.name).get("last_state", GREEN)
        if col == RED and prev != RED:
            events.append((f"schema-doctor: {r.name}", _shown(r) or "needs attention"))
        elif prev == RED and col != RED:
            cleared.append(r.name)
        flap._c(r.name)["last_state"] = col          # bookkeeping, always
    if partial:
        rank = {GREEN: 0, AMBER: 1, RED: 2}
        new_overall = max((c.get("last_state", GREEN) for c in flap.data["checks"].values()),
                          key=lambda x: rank.get(x, 0), default=GREEN)
    else:
        new_overall = overall_color(results)
        # a check this run didn't produce (disabled, removed) must not keep a stored
        # RED that partial runs would read as the overall
        ran = {r.name for r in results}
        for n, c in flap.data["checks"].items():
            if n not in ran:
                c["last_state"] = GREEN
    if new_overall == GREEN and flap.data.get("last_overall", GREEN) != GREEN:
        events.append(("schema-doctor: all clear", "all seams healthy again"))
    else:
        # all clear needs every check green; one amber elsewhere would leave a fixed
        # RED with no follow-up at all, whichever run (watch or periodic) saw it go
        events += [(f"schema-doctor: {n} cleared", "no longer red") for n in cleared]
    flap.data["last_overall"] = new_overall
    if enabled and events:
        uid, env = active_session_env()
        for summ, body in events:
            notify_send(uid, env, summ, body)


def wait_for_session(timeout):
    d = os.path.join(ROOT, "run/systemd/sessions")
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if any(n != "31" and not n.endswith(".ref") for n in os.listdir(d)):
                return True
        except FileNotFoundError:
            pass
        time.sleep(0.25)
    return False


def _safe_detect_all(checks, heal, force, flap=None):
    try:
        return run_checks(checks, heal, force, flap=flap)
    except Exception as e:                       # never propagate — never block boot
        return [CheckResult("schema-doctor", "internal", "reported",
                            f"doctor aborted: {e}", "", "logged, exit 0")]


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="schema-doctor")
    ap.add_argument("--check", action="store_true", help="detect + report, no heal")
    ap.add_argument("--heal", action="store_true", help="detect + heal + re-check")
    ap.add_argument("--explain", metavar="NAME", help="plain-language why for one check")
    ap.add_argument("--dry-run", action="store_true", help="show heals, change nothing")
    ap.add_argument("--force", action="append", default=[], metavar="NAME",
                    help="run a DEFERRED check's heal anyway")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--wait", type=float, default=0.0, help="wait N s for a session first")
    ap.add_argument("--periodic", action="store_true", help="flap-aware run + notify (timer)")
    ap.add_argument("--verify-only", action="store_true",
                    help="re-read verify's last result and notify (the verify-status watch)")
    ap.add_argument("--status", action="store_true", help="print the last health status")
    ap.add_argument("--hardening-lint", action="store_true",
                    help="list .svc missing an explicit hardening knob; exit 1 if any")
    args = ap.parse_args(argv)

    if args.hardening_lint:
        bad = hardening_unannotated()
        for n, m in bad:
            print(f"{n}: {' '.join(m)}")
        print(f"hardening-lint: {len(bad)} .svc not fully annotated")
        return 1 if bad else 0

    cfg_heal, disabled, cfg_notify = read_config()
    checks = [c for c in REGISTRY if c.name not in disabled]

    if args.status:
        print(read_status_json() if args.json else read_status())
        return 0

    if args.explain:
        for c in checks:
            if c.name == args.explain:
                f = None
                try:
                    f = c.detect()
                except Exception as e:
                    print(f"{c.name}: detect failed: {e}"); return 0
                print(c.explain(f) if f else f"{c.name}: healthy")
                return 0
        print(f"unknown check: {args.explain}"); return 0

    if args.wait:
        wait_for_session(args.wait)

    if args.verify_only:
        if "verify" in disabled:
            return 0
        with FlapState.locked():
            flap = FlapState.load()
            r = run_checks([VerifyStatus()], False, set())[0]
            try:
                patch_status(r)
            except OSError:
                pass
            notify_transitions([r], flap, cfg_notify, partial=True)
            try:
                flap.save()
            except OSError:
                pass
        print(render_report([r]))
        return 0

    heal = (args.heal or (not args.check and not args.dry_run)) and cfg_heal and not args.dry_run
    lock = FlapState.locked() if args.periodic else contextlib.nullcontext()
    lock.__enter__()
    flap = FlapState.load() if args.periodic else None
    results = _safe_detect_all(checks, heal, set(args.force), flap)

    mode = "periodic" if args.periodic else ("boot" if args.wait else "manual")
    try:
        write_status(render_status(results, mode))
    except Exception:
        pass
    try:
        write_status_json(status_json(results, mode))
    except Exception:
        pass
    if flap is not None:
        try:
            notify_transitions(results, flap, cfg_notify)
            flap.save()
        except Exception:
            pass
    lock.__exit__(None, None, None)

    out = render_json(results) if args.json else render_report(results)
    print(out)
    # a non-root --check can't write /var/log; the results above still stand
    try:
        write_report(render_report(results))
    except OSError as e:
        print("schema-doctor: report not written: %s" % e, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
