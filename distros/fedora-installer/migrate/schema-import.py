#!/usr/bin/env python3
"""schema-import — drain the systemctl shim's enable-intent queue into schema
service files. Phase 2 of the compat translator: the runtime importer.

The shim (schema-systemctl) records `enable`/`preset` intent to
pending.list; this tool reads each queued unit, parses its [Service]/[Install]
sections, and emits a schema `.svc` on 80/20 field coverage. Ratholes
(Type=forking without PIDFile=, templates, missing ExecStart) are logged and skipped,
never half-translated. Type=notify maps to notify=1 (PID 1 speaks sd_notify);
Type=dbus maps to ready_bus_name=<BusName> (the schema-dbus broker reports it).

Stdlib only. MIGRATE_ROOT prefixes filesystem paths (tests inject a temp tree);
SCHEMA_STATE_DIR / SCHEMA_SVC_DIR override the queue and output locations, and
match the shim's own env knobs.
"""
import argparse
import errno
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile

_VAR_RE = re.compile(r"\$\{?(\w+)\}?")
_BRACED_RE = re.compile(r"\$\{(\w+)\}")

# ---------------------------------------------------------------------------
# Pure translation core (no filesystem) — unit-tested in test_import_units.py.
# ---------------------------------------------------------------------------

_EXEC_PREFIX = "@-:+!"
WARN_PREFIX = "# schema-import WARN: "   # systemd ExecStart special-char prefixes, stripped


def parse_unit(text):
    """Parse a systemd unit file into {section: [(key, value), ...]}.

    Handles backslash line-continuation and duplicate keys (kept in order).
    Comments (# or ;) and blank lines are dropped. Values are returned raw.
    """
    sections = {}
    cur = None
    pending = ""
    for raw in text.splitlines():
        line = raw.strip()
        if pending:
            line = pending + " " + line
            pending = ""
        if line.endswith("\\"):
            pending = line[:-1].rstrip()
            continue
        if not line or line[0] in "#;":
            continue
        if line.startswith("[") and line.endswith("]"):
            cur = line[1:-1]
            sections.setdefault(cur, [])
            continue
        if cur is None or "=" not in line:
            continue
        key, val = line.split("=", 1)
        sections[cur].append((key.strip(), val.strip()))
    return sections


def _get_last(section, key):
    """Last value for a key in a section (systemd 'last assignment wins'), or ''."""
    out = ""
    for k, v in section:
        if k == key:
            out = v
    return out


# An empty assignment clears the values before it, as in systemd: it's how a
# drop-in replaces a vendor Requires= or OnCalendar=.
def _get_all(section, key):
    out = []
    for k, v in section:
        if k == key:
            out = out + [v] if v.strip() else []
    return out


def _exec_tokens(execstart):
    """argv list from an ExecStart value: strip leading @-:+! prefix chars off
    the executable, then shell-split. Returns [] if empty."""
    s = execstart.strip()
    pre = ""
    while s and s[0] in _EXEC_PREFIX:
        pre += s[0]
        s = s[1:].lstrip()
    if not s:
        return []
    try:
        toks = shlex.split(s)
    except ValueError:
        toks = s.split()
    # @/path argv0 args: the second word is argv[0], not an argument
    return toks[:1] + toks[2:] if "@" in pre else toks


def _expand_argv(argv, env):
    """Resolve $VAR / ${VAR} tokens against captured Environment= values, since
    schema-init exec()s with no shell. A token that stays unresolved is dropped — matching systemd,
    which expands an unset variable to nothing. Returns (argv, dropped_count)."""
    out, dropped = [], 0
    for tok in argv:
        if "$" not in tok:
            out.append(tok)
            continue
        # systemd expands $FOO only as a whole word; inside a word only ${FOO}
        # (a bare $FOO there is left for the shell of an sh -c script).
        pat = _VAR_RE if re.fullmatch(r"\$\{?\w+\}?", tok) else _BRACED_RE
        rep = pat.sub(lambda m: env.get(m.group(1), "\0"), tok)
        if "\0" in rep:
            dropped += 1
            continue
        if rep:
            out.append(rep)
    return out, dropped


# the signals PID 1's reload_signal= takes (service.c svc_reload_signal_parse)
_RELOAD_SIGS = {"HUP", "INT", "QUIT", "USR1", "USR2", "TERM", "CONT", "URG", "WINCH", "PWR", "ALRM", "TRAP"}


# a ReloadSignal= / kill -SIG name as reload_signal= takes it, or None
def _reload_sig(name):
    n = name.upper()
    n = n[3:] if n.startswith("SIG") else n
    if n in _RELOAD_SIGS:
        return n
    if n.isdigit() and 1 <= int(n) <= 64 and int(n) not in (9, 19):
        return n
    return None


# an exit code 0-255 or a signal name, as success_exit_status= takes them
_EXIT_SIGS = {"HUP", "INT", "QUIT", "USR1", "USR2", "TERM", "CONT", "URG", "WINCH", "PWR", "ALRM", "TRAP",
              "KILL", "ABRT", "SEGV", "PIPE", "BUS", "FPE", "ILL", "SYS"}


def _exit_status_tok(t):
    if t.isdigit():
        return int(t) <= 255
    u = t.upper()
    return (u[3:] if u.startswith("SIG") else u) in _EXIT_SIGS


# kill -HUP $MAINPID / kill -s HUP $MAINPID / kill --signal=HUP $MAINPID:
# the signal name when the line is only that, else None
def _kill_mainpid_sig(argv):
    if not argv or os.path.basename(argv[0]) != "kill" or argv[-1] not in ("$MAINPID", "${MAINPID}"):
        return None
    mid = argv[1:-1]
    if len(mid) == 1 and mid[0].startswith("--signal="):
        return _reload_sig(mid[0][9:])
    if len(mid) == 1 and mid[0].startswith("-") and not mid[0].startswith("--"):
        return _reload_sig(mid[0][1:])
    if len(mid) == 2 and mid[0] in ("-s", "--signal"):
        return _reload_sig(mid[1])
    return None


# a signal name or number -> its number; None for what isn't one
def _signum(v):
    n = v.strip().upper()
    n = n[3:] if n.startswith("SIG") else n
    if n.isdigit():
        return int(n) if 1 <= int(n) <= 64 else None
    s = getattr(signal, "SIG" + n, None)
    return int(s) if isinstance(s, signal.Signals) else None


# kill [-SIG|-s SIG|--signal=SIG] $MAINPID -> the signal's number (TERM bare)
def _stop_kill_sig(argv):
    if len(argv) < 2 or os.path.basename(argv[0]) != "kill" or argv[-1] not in ("$MAINPID", "${MAINPID}"):
        return None
    mid = argv[1:-1]
    if not mid:
        return int(signal.SIGTERM)
    if len(mid) == 1 and mid[0].startswith("--signal="):
        return _signum(mid[0][9:])
    if len(mid) == 1 and mid[0].startswith("-") and not mid[0].startswith("--"):
        return _signum(mid[0][1:])
    if len(mid) == 2 and mid[0] in ("-s", "--signal"):
        return _signum(mid[1])
    return None


def _env_pairs(values):
    """Flatten Environment= lines into KEY=VALUE strings, honoring quoting and
    multiple pairs per line. Tokens without '=' are dropped."""
    out = []
    for v in values:
        try:
            toks = shlex.split(v)
        except ValueError:
            toks = v.split()
        for t in toks:
            if "=" in t:
                out.append(t)
    return out


_SAFE_RE = re.compile(r"[\w@%+=:,./${}-]+")
_PRE_SEARCH = ("usr/local/sbin", "usr/local/bin", "usr/sbin", "usr/bin", "sbin", "bin")


def _cmd_quote(tok):
    if _SAFE_RE.fullmatch(tok):
        return tok
    return '"%s"' % tok.replace("\\", "\\\\").replace('"', '\\"')


def _which(cmd):
    if "/" in cmd:   # systemd refuses a relative path; don't invent one
        return None
    root = os.environ.get("MIGRATE_ROOT") or "/"
    for d in _PRE_SEARCH:
        if os.access(os.path.join(root, d, cmd), os.X_OK):
            return "/" + d + "/" + cmd
    return None


def _specifiers(argv, name, strict=True):
    # %i/%I are empty on a non-instance unit, as in systemd; template units and
    # timers onto instances are skipped before reaching here.
    spec = {"n": name + ".service", "N": name, "p": name, "i": "", "I": "", "t": "/run", "%": "%"}
    if _USER:
        spec.update({"h": _USER["home"], "t": _USER["runtime"], "S": _USER["state"],
                     "C": _USER["cache"], "E": _USER["config"], "u": _USER["user"],
                     "U": str(_USER["uid"]), "T": "/tmp", "V": "/var/tmp"})
    out = []
    for w in argv:
        def rep(m):
            if m.group(1) not in spec:
                if not strict:
                    return m.group(0)
                raise Skip("specifier %%%s has no schema equivalent" % m.group(1))
            return spec[m.group(1)]
        out.append(re.sub(r"%(.?)", rep, w))
    return out


def _resolve_exe(argv, key):
    # systemd searches a fixed PATH for a bare name; exec= must be a path (execv)
    if argv[0].startswith("/"):
        return argv
    exe = _which(argv[0])
    if not exe:
        raise Skip("%s command %s not found" % (key, argv[0]))
    return [exe] + argv[1:]


def _exec_pre(svc, name, key="ExecStartPre", prefixes="+-"):
    out = []
    for v in _get_all(svc, key):
        if not v.strip():
            out = []
            continue
        s = v.strip()
        pre = ""
        while s and s[0] in _EXEC_PREFIX:
            pre += s[0]
            s = s[1:]
        if set(pre) - set(prefixes):
            raise Skip("%s=%s uses a prefix schema-init can't honour" % (key, v))
        try:
            argv = shlex.split(s)
        except ValueError:
            raise Skip("%s=%s has unbalanced quotes" % (key, v))
        if not argv:
            continue
        argv = _resolve_exe(argv, key)
        out.append(("".join(sorted(set(pre))), _specifiers(argv, name)))
    if len(out) > 8:
        raise Skip("%d %s= lines (limit 8)" % (len(out), key))
    return out


class Skip(Exception):
    """Raised when a unit falls in a known rathole and must not be translated."""


_TRUE = ("1", "yes", "true", "on")
_FALSE = ("", "0", "no", "false", "off")


_LIMITS = ("CPU", "FSIZE", "DATA", "STACK", "CORE", "RSS", "NOFILE", "AS", "NPROC",
           "MEMLOCK", "LOCKS", "SIGPENDING", "MSGQUEUE", "NICE", "RTPRIO", "RTTIME")
_LIMIT_VAL = re.compile(r"^(infinity|\d+[KMGT]?|[-+]\d+)$")
_INF = float("inf")


def _limit_num(x, nice):
    """A Limit value as PID 1 reads it, or None if PID 1 would reject it."""
    if not _LIMIT_VAL.match(x):
        return None
    if x == "infinity":
        return _INF
    if x[0] in "+-":
        return 20 - int(x) if nice and -20 <= int(x) <= 19 else None
    n = int(x.rstrip("KMGT")) << (10 * ("KMGT".index(x[-1]) + 1) if x[-1] in "KMGT" else 0)
    return n if n < 2 ** 64 - 1 else None


def limit_lines(svc):
    """Limit<X>=VALUE[:HARD] -> limit_<x>=. Values PID 1 can't parse (time
    spans like LimitCPU=30s, P/E suffixes) are dropped with a warning."""
    lines, warns = [], []
    for name in _LIMITS:
        v = _get_last(svc, "Limit" + name)
        if not v:
            continue
        parts = v.split(":")
        nums = [_limit_num(x, name == "NICE") for x in parts]
        if len(parts) > 2 or None in nums or (
                len(nums) == 2 and nums[1] != _INF and nums[0] > nums[1]):
            warns.append("Limit%s=%s not translated (unsupported value)" % (name, v))
            continue
        lines.append("limit_%s=%s" % (name.lower(), v))
    return lines, warns


_SIZE_SUFFIX = {"": 1, "B": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40, "P": 1 << 50, "E": 1 << 60}
# systemd's resource directives with no key here, and the values that ask for
# nothing; memory.high follows mem_limit on its own
_CG_UNMAPPED = {"MemoryHigh": "infinity", "MemoryZSwapMax": "infinity", "StartupCPUWeight": "100", "CPUShares": "1024",
                "StartupCPUShares": "1024", "CPUQuotaPeriodSec": "100ms", "AllowedCPUs": "",
                "AllowedMemoryNodes": "", "IOWeight": "100", "StartupIOWeight": "100", "IODeviceWeight": "",
                "IOReadBandwidthMax": "", "IOWriteBandwidthMax": "", "IOReadIOPSMax": "",
                "IOWriteIOPSMax": "", "IODeviceLatencyTargetSec": "", "BlockIOWeight": "500"}
# the roots every unit sits under anyway: their limits are machine-wide, not the member's
_ROOT_SLICES = {"-.slice", "system.slice", "user.slice", "machine.slice",
                "app.slice", "background.slice", "session.slice"}
_MEM_MB_MAX = 1 << 40   # the engine's MB * 2^20 must fit a long long


# one systemd value -> (engine key, int), None for no limit, ValueError for no equivalent
def _cg_value(key, v):
    if v in ("", "infinity"):
        return None
    if key in ("MemoryMax", "MemoryLow", "MemoryMin", "MemorySwapMax"):
        m = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGTPE]?)B?", v)
        if not m:
            raise ValueError
        b = float(m.group(1)) * _SIZE_SUFFIX[m.group(2)]
        if key == "MemorySwapMax":
            mb = math.ceil(b / (1 << 20))
            return None if mb > _MEM_MB_MAX else ("swap_max", mb)
        if key != "MemoryMax":
            # memory.min has no key here; memory.low is the soft form of it
            return None if b == 0 else ("mem_low", min(_MEM_MB_MAX, math.ceil(b / (1 << 20))))
        mb = max(1, math.ceil(b / (1 << 20)))
        return None if mb > _MEM_MB_MAX else ("mem_limit", mb)
    if key == "CPUQuota":
        m = re.fullmatch(r"(\d+(?:\.\d+)?)%", v)
        if not m or float(m.group(1)) <= 0:
            raise ValueError
        return ("cpu_limit", min(10000, math.ceil(float(m.group(1)))))
    if key == "CPUWeight":
        n = 1 if v == "idle" else int(v) if v.isdigit() else 0
        if not 1 <= n <= 10000:
            raise ValueError
        return ("cpu_weight", n)
    if not v.isdigit() or int(v) < 1:   # TasksMax
        raise ValueError
    # past the kernel's pid ceiling it can never bite
    return None if int(v) > 4194304 else ("pids_max", int(v))


def _cg_section(sec, where, warns):
    out = {}
    for key in ("MemoryMax", "MemoryLow", "MemoryMin", "MemorySwapMax", "CPUQuota", "CPUWeight", "TasksMax"):
        # MemoryLimit= is the cgroup-v1 name, used only when MemoryMax= is absent
        k = "MemoryLimit" if key == "MemoryMax" and not any(x == key for x, _ in sec) else key
        if not any(x == k for x, _ in sec):
            continue
        v = _get_last(sec, k)
        try:
            got = _cg_value(key, v)
        except ValueError:
            warns.append("%s%s=%s not translated (no equivalent here)" % (where, k, v))
            continue
        if got and got[0] == "mem_low" and "mem_low" in out:
            out["mem_low"] = max(out["mem_low"], got[1])
        elif got:
            out[got[0]] = got[1]
        if v == "idle":
            warns.append("%sCPUWeight=idle is cpu_weight=1 here, not cpu.idle: it still gets a share" % where)
    lost = [k for k, dflt in _CG_UNMAPPED.items() if _get_last(sec, k) not in ("", "infinity", dflt)]
    if lost:
        warns.append("%sresource limits with no key here, not enforced: %s" % (where, " ".join(lost)))
    return out


# A slice exists under systemd with no file of its own, so its drop-ins count
# alone; a-b.slice also takes a-.slice.d/ and the type-wide slice.d/.
def _slice_text(n):
    for d in _unit_dirs():
        p = os.path.join(d, n)
        if os.path.lexists(p):
            if _masked(p):
                raise Masked(n)
            _note_private(p)
            try:
                base = _read_root_file(p)
            except Untrusted:
                raise
            except OSError:
                base = ""
            break
    else:
        base = ""
    parts = n[:-len(".slice")].split("-")
    prefixes = ["-".join(parts[:i]) + "-.slice" for i in range(1, len(parts))]
    return base + _dropin_text(["slice"] + prefixes + [n])


# the named slice and its parents up to the root; systemd escapes a '-'
# inside one name as \x2d, so splitting on '-' finds exactly the parents
def _slice_chain(name):
    parts = name[:-len(".slice")].split("-")
    chain = []
    for i in range(len(parts), 0, -1):
        n = "-".join(parts[:i]) + ".slice"
        if n in _ROOT_SLICES:
            continue
        try:
            text = _slice_text(n)
        except Masked:
            raise Skip("Slice=%s: %s is masked, systemd would not start the unit" % (name, n))
        if text:
            chain.append((n, parse_unit(text).get("Slice", [])))
    return chain


# A slice caps its members together; here each member gets the whole ceiling,
# so the WARN names the slice values that won.
def cgroup_lines(svc):
    warns = []
    got = _cg_section(svc, "", warns)
    src = {}
    sl = _get_last(svc, "Slice")
    chain = []
    if sl and sl not in _ROOT_SLICES:
        if sl.endswith(".slice") and _name_ok(sl):
            chain = _slice_chain(sl)
        else:
            warns.append("Slice=%s not understood, its limits not applied" % sl)
    for n, sec in chain:
        for k, v in _cg_section(sec, "%s: " % n, warns).items():
            # a slice's protection covers its members together; handed to
            # each it would shield the slice many times over
            if k == "mem_low":
                warns.append("%s: MemoryLow/MemoryMin protect the slice as a whole, not applied" % n)
                continue
            # cpu_weight is relative, not a cap: the unit's own, else the nearest slice's
            # swap_max is a ceiling like the others: the tightest wins
            if k not in got or (k != "cpu_weight" and v < got[k]):
                got[k], src[k] = v, n
    order = ("mem_limit", "mem_low", "swap_max", "cpu_limit", "cpu_weight", "pids_max")
    if src:
        warns.append("Slice=%s ceilings now bind this service alone, not the slice's members "
                     "together: %s" % (sl, ", ".join("%s=%d (%s)" % (k, got[k], src[k]) for k in order if k in src)))
    return ["%s=%d" % (k, got[k]) for k in order if k in got], warns


_IO_CLASS = {"0": "none", "1": "realtime", "2": "best-effort", "3": "idle",
             "none": "none", "realtime": "realtime", "best-effort": "best-effort", "idle": "idle"}
_SCHED_POLICY = ("other", "batch", "idle", "fifo", "rr")


def _scheduling(svc):
    """Nice=, IOScheduling*=, CPUScheduling*= as audit 4.7's keys. Not
    hardening: ExecStart=+ keeps them. Returns (lines, warnings)."""
    lines, warns = [], []

    def num(directive, lo, hi):
        v = _get_last(svc, directive)
        if not v:
            return None
        if re.fullmatch(r"[+-]?\d+", v) and lo <= int(v) <= hi:
            return int(v)
        warns.append("%s=%s unrecognised, not applied" % (directive, v))
        return None

    n = num("Nice", -20, 19)
    if n is not None:
        lines.append("nice=%d" % n)
    v = _get_last(svc, "IOSchedulingClass").lower()
    if v:
        if v in _IO_CLASS:
            lines.append("io_class=%s" % _IO_CLASS[v])
        else:
            warns.append("IOSchedulingClass=%s unrecognised, not applied" % v)
    n = num("IOSchedulingPriority", 0, 7)
    if n is not None:
        lines.append("io_priority=%d" % n)
    v = _get_last(svc, "CPUSchedulingPolicy").lower()
    pol = None
    if v:
        if v in _SCHED_POLICY:
            pol = v
            lines.append("sched_policy=%s" % v)
        else:
            warns.append("CPUSchedulingPolicy=%s unrecognised, not applied" % v)
    n = num("CPUSchedulingPriority", 0, 99)
    # 0 is systemd's only valid value outside fifo/rr: asks for nothing
    if n is not None and (n or pol in ("fifo", "rr")):
        if pol in ("fifo", "rr") and n:
            lines.append("sched_priority=%d" % n)
        else:
            warns.append("CPUSchedulingPriority=%d needs CPUSchedulingPolicy=fifo or rr, dropped" % n)
    return lines, warns


def _hardening(svc):
    """The four hardening knobs, always explicit so the unit means the same
    thing whatever the host's hardening-default is, then any rw_path= lines
    (paths, not knobs). Returns (lines, warnings);
    a warning names each directive mapped weaker than the unit asked."""
    lines, warns = [], []

    def boolean(directive, key):
        v = _get_last(svc, directive).lower()
        if v in _TRUE:
            lines.append("%s=1" % key)
            return
        if v not in _FALSE:
            warns.append("%s=%s unrecognised, mapped to %s=0" % (directive, v, key))
        lines.append("%s=0" % key)

    boolean("NoNewPrivileges", "no_new_privs")
    boolean("PrivateTmp", "private_tmp")

    v = _get_last(svc, "ProtectSystem").lower()
    if v in _TRUE:
        lines.append("protect_system=1")
    elif v == "full":
        lines.append("protect_system=full")
    elif v == "strict":
        lines.append("protect_system=full")
        warns.append("ProtectSystem=strict mapped to protect_system=full (/ not read-only)")
    else:
        if v not in _FALSE:
            warns.append("ProtectSystem=%s unrecognised, mapped to protect_system=0" % v)
        lines.append("protect_system=0")

    v = _get_last(svc, "ProtectHome").lower()
    if v in _TRUE:
        lines.append("protect_home=1")
    else:
        if v not in _FALSE:
            warns.append("ProtectHome=%s has no equivalent, mapped to protect_home=0" % v)
        lines.append("protect_home=0")
    # explicit like the four above: no host-default syscall denylist on an
    # imported unit (it carries systemd's own SystemCallFilter= if it had one)
    lines.append("syscall_deny=0")
    # audit 4.5: only when asked, so units without them import byte-identical
    for d, key in (("ProtectKernelTunables", "protect_kernel_tunables"),
                   ("ProtectKernelModules", "protect_kernel_modules"),
                   ("ProtectControlGroups", "protect_control_groups"),
                   ("PrivateDevices", "private_devices"), ("ProtectHostname", "protect_hostname"),
                   ("PrivateNetwork", "private_network"),
                   ("MemoryDenyWriteExecute", "memory_deny_write_execute")):
        v = _get_last(svc, d).lower()
        if v in _TRUE or (d == "ProtectHostname" and v == "private"):
            lines.append("%s=1" % key)
        elif d == "ProtectHostname" and v.split(":", 1)[0] in _TRUE + ("private",) and ":" in v:
            lines.append("%s=1" % key)
            warns.append("ProtectHostname=%s: the hostname is not set, only isolated" % _get_last(svc, d))
        elif d == "ProtectControlGroups" and v == "strict":
            lines.append("%s=1" % key)
            warns.append("ProtectControlGroups=strict mapped to protect_control_groups=1 (no cgroup namespace)")
        elif v and v not in _FALSE:
            warns.append("%s=%s unrecognised, not applied" % (d, v))
    v = _get_last(svc, "UMask")
    if v:
        if re.fullmatch(r"[0-7]{1,4}", v) and int(v, 8) <= 0o777:
            if int(v, 8) != 0o022:
                lines.append("umask=%04o" % int(v, 8))
        else:
            warns.append("UMask=%s unrecognised, not applied" % v)
    _writable_lower(svc, lines, warns)
    return lines, warns


# protect_system/protect_home levels, strongest first, with the dirs each makes
# read-only (ns.c apply_mount_ns)
_RO_LEVELS = {"protect_system": (("full", ("/usr", "/boot", "/efi", "/etc")),
                                 ("1", ("/usr", "/boot", "/efi")), ("0", ())),
              "protect_home": (("1", ("/home", "/root", "/run/user")), ("0", ()))}


# only paths inside a read-only dir: systemd lets the more specific mount win,
# so ReadWritePaths=/run leaves ProtectHome's /run/user alone
def _under(path, ro):
    path = path.rstrip("/") or "/"
    return path == ro or path.startswith(ro + "/")


# systemd list values (RuntimeDirectory=, ReadWritePaths=) may quote an entry
# that holds spaces; an unbalanced quote falls back to a plain split
def _list(directive, v, warns):
    try:
        return shlex.split(v)
    except ValueError:
        warns.append("%s=%s has unbalanced quotes, split on whitespace" % (directive, v))
        return v.split()


def _rw_path_ok(path):
    return path.startswith("/") and ".." not in path.split("/") and path.rstrip("/")


# A declared writable path under protect_system's read-only dirs becomes an
# rw_path= (the engine binds it writable again, like systemd). protect_home's
# dirs are an empty tmpfs with nothing to bind back, so a path there (or one
# rw_path= can't carry) still lowers the level until it is writable
# (pihole-FTL: ProtectSystem=full + ReadWriteDirectories=/etc/pihole).
# The cap is ns.h MAX_RW_PATHS: service.c refuses an rw_path= past it.
_MAX_RW_PATHS = 8


# ns.c's ProtectKernelTunables= read-only list (kt[])
_KERNEL_TUNABLES = ("/proc/sys", "/sys", "/proc/sysrq-trigger", "/proc/latency_stats", "/proc/acpi", "/proc/apm",
                    "/proc/asound", "/proc/bus", "/proc/fs", "/proc/irq", "/proc/scsi", "/proc/mtrr",
                    "/proc/timer_list", "/proc/timer_stats")


def _writable_lower(svc, lines, warns):
    rw = []
    for k, v in svc:
        if k in ("ReadWritePaths", "ReadWriteDirectories"):
            rw = rw + [(k, w) for w in _list(k, v, warns)] if v.strip() else []
    # (entry, raw path, normalised path): raw for _rw_path_ok, which must see
    # a .. that normpath would fold away
    rw = [("%s=%s" % (k, w), w.lstrip("-+"), os.path.normpath(w.lstrip("-+"))) for k, w in rw
          if "%" not in w and w.lstrip("-+").startswith("/")]
    keep = []
    for i, ln in enumerate(lines):
        key, val = ln.split("=", 1)
        levels = _RO_LEVELS.get(key)
        if not levels:
            continue
        idx = [lv for lv, _ in levels].index(val)
        hit = []
        # judge the whole list per level, so the result never depends on its order
        while True:
            under = [e for e in rw if any(_under(e[2], d) for d in levels[idx][1])]
            ok = [p for _, raw, p in under if key == "protect_system" and _rw_path_ok(raw)]
            cover = list(dict.fromkeys(p for p in ok if not any(q != p and _under(p, q) for q in ok)))
            over = cover[_MAX_RW_PATHS:]
            bad = [e for e, raw, p in under
                   if p in over or not (key == "protect_system" and _rw_path_ok(raw))]
            if not bad:
                break
            hit += bad
            idx += 1
        if hit:
            lines[i] = "%s=%s" % (key, levels[idx][0])
            warns.append("%s is read-only under %s=%s, lowered to %s=%s"
                         % (" ".join(dict.fromkeys(hit)), key, val, key, levels[idx][0]))
        if key == "protect_system":
            keep = cover
    # ProtectKernelTunables=/ProtectControlGroups= make /sys, /proc/sys (and the
    # rest of ns.c's list) and /sys/fs/cgroup read-only; a ReadWritePaths= under them (fprintd's
    # /sys/devices) is bound writable again the same way (ns.c binds rw_path last)
    kern = [p for _, raw, p in rw if _rw_path_ok(raw) and (
        ("protect_kernel_tunables=1" in lines and any(_under(p, t) for t in _KERNEL_TUNABLES))
        or ("protect_control_groups=1" in lines and _under(p, "/sys/fs/cgroup")))]
    for p in dict.fromkeys(kern):
        if not any(_under(p, q) for q in keep):
            if len(keep) < _MAX_RW_PATHS:
                keep.append(p)
            else:
                warns.append("ReadWritePaths=%s: past %d rw_path= lines, stays read-only" % (p, _MAX_RW_PATHS))
    lines.extend("rw_path=%s" % p for p in keep)


_PORTS = re.compile(r"^(\d+)(?:-(\d+))?$")


# SocketBind{Allow,Deny}= as (families, proto, ports) tuples: proto None = any,
# ports None = every positive port. A bad rule comes back as the string itself.
def _bind_rules(svc, directive):
    rules = []
    for v in _get_all(svc, directive):
        v = v.strip()
        if not v:
            rules = []
            continue
        if v == "any":
            rules.append(({4, 6}, None, None))
            continue
        parts = v.split(":")
        fams, proto, ports = {4, 6}, None, None
        if parts[0] in ("ipv4", "ipv6"):
            fams = {int(parts.pop(0)[3])}
        if parts and parts[0] in ("tcp", "udp"):
            proto = parts.pop(0)
        if parts:
            m = _PORTS.match(parts.pop(0))
            if not m:
                return v
            lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
            if not 1 <= lo <= hi <= 65535:
                return v
            ports = range(lo, hi + 1)
        # parts left over covers "tcp:" and other trailing junk systemd rejects
        if parts:
            return v
        rules.append((fams, proto, ports))
    return rules


def _landlock_tcp_ok():
    import ctypes
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        # landlock_create_ruleset(NULL, 0, LANDLOCK_CREATE_RULESET_VERSION): 444 on every arch
        return libc.syscall(444, None, ctypes.c_size_t(0), ctypes.c_uint32(1)) >= 4
    except (OSError, AttributeError):
        return False


# systemd allows a bind that matches Allow, else denies one that matches Deny;
# Landlock is a per-port TCP allow-list blind to address family, so only "deny
# all TCP, allow these ports" translates. Returns (lines, warnings).
def socket_bind_lines(svc):
    allow, deny = _bind_rules(svc, "SocketBindAllow"), _bind_rules(svc, "SocketBindDeny")
    for d, r in (("SocketBindAllow", allow), ("SocketBindDeny", deny)):
        if isinstance(r, str):
            return [], ["%s=%s not understood, SocketBind not translated" % (d, r)]
    if not deny:
        return [], []
    warns = []
    if any(p != "tcp" for _, p, _ in deny):
        warns.append("SocketBindDeny for UDP not enforced (Landlock is TCP-only)")
    denied = set()
    for fams, p, ports in deny:
        if p != "udp" and ports is None:
            denied |= fams
    if denied != {4, 6}:
        if any(p != "udp" for _, p, _ in deny):
            warns.append("SocketBindDeny not translated: only denying all TCP on both "
                         "IPv4 and IPv6 maps to landlock_bind_tcp")
        return [], warns
    allowed, too_many = {4: set(), 6: set()}, False
    for fams, p, ports in allow:
        if p == "udp":
            continue
        for f in fams:
            if ports is None:
                allowed[f] = None
            elif allowed[f] is not None:
                # a huge range never fits; don't build its set
                too_many = too_many or len(ports) > 15
                if not too_many:
                    allowed[f] |= set(ports)
    if allowed[4] is None and allowed[6] is None:
        return [], warns
    if allowed[4] is None or allowed[6] is None:
        warns.append("SocketBindAllow not translated: one address family unrestricted, "
                     "the other limited")
        return [], warns
    if allowed[4] != allowed[6]:
        warns.append("SocketBindAllow for one address family applied to both")
    ports = sorted(allowed[4] | allowed[6])
    if too_many or len(ports) > 15:
        warns.append("SocketBindAllow not translated: more than 15 ports "
                     "(landlock_bind_tcp takes 15 plus port 0)")
        return [], warns
    # Without Landlock ABI 4 the service would fail every start; systemd just
    # skips SocketBind when cgroup BPF is missing.
    if not _landlock_tcp_ok():
        warns.append("SocketBind not translated: kernel lacks Landlock TCP rules (6.7+)")
        return [], warns
    # systemd rules only match positive ports, so binding port 0 stays allowed
    return ["landlock_bind_tcp=%s" % ",".join(str(x) for x in [0] + ports)], warns


_POD_LIMITS = {"--memory": "memory", "-m": "memory", "--cpus": "cpus", "--pids-limit": "pids"}


# podman run's own limit flags -> verify_*_max= in the cgroup files' form.
# Only the options before IMAGE are podman's; after it they are the container's.
# Quadlet ends podman's argv with IMAGE then Exec='s words, so the image sits
# at a fixed distance from the end whatever Image= said (a .image unit is
# resolved to the real name, a HostName= may repeat it earlier).
def podman_limit_lines(argv, image, exec_words=0):
    if not argv or os.path.basename(argv[0]) != "podman" or "run" not in argv or not image:
        return [], []
    start = argv.index("run") + 1
    end = len(argv) - exec_words - 1
    if end < start or argv[end].startswith("-"):
        if any(t.split("=", 1)[0] in _POD_LIMITS or t.startswith("-m") for t in argv[start:]):
            return [], ["podman limits not verified: image position unknown in ExecStart"]
        return [], []
    found, warns, i = {}, [], start
    while i < end:
        tok, val = argv[i], None
        name = tok.split("=", 1)[0]
        if tok.startswith("-m") and len(tok) > 2 and tok[2] != "=":
            found["memory"] = (tok, tok[2:])
        elif name in _POD_LIMITS:
            if "=" in tok:
                val = tok.split("=", 1)[1]
            elif i + 1 < end:
                val = argv[i + 1]
                i += 1
            found[_POD_LIMITS[name]] = (tok if "=" in tok else "%s %s" % (tok, val), val)
        i += 1
    lines = []
    for kind, (shown, v) in sorted(found.items()):
        m = re.fullmatch(r"(\d+(?:\.\d+)?)\s?([kmgtp]?)i?b?", (v or "").lower()) if kind == "memory" else None
        # 0 is podman's "no limit": the file reads max, nothing to verify
        if kind == "memory" and m:
            # go-units RAMInBytes: binary multiples, truncated
            b = int(float(m.group(1)) * 1024 ** " kmgtp".index(m.group(2) or " "))
            if b:
                lines.append("verify_memory_max=%d" % b)
        elif kind == "cpus" and re.fullmatch(r"\d*\.?\d+", v or ""):
            # truncated, as podman's int64(cores * 100000) does
            if int(float(v) * 100000):
                lines.append("verify_cpu_max=%d 100000" % int(float(v) * 100000))
        elif kind == "pids" and re.fullmatch(r"\d+", v or ""):
            if int(v):
                lines.append("verify_pids_max=%s" % v)
        else:
            warns.append("podman %s not verified: value not understood" % shown)
    return lines, warns


_SPAN_UNITS = {"us": 1e-6, "usec": 1e-6, "ms": 1e-3, "msec": 1e-3, "": 1, "s": 1,
               "sec": 1, "second": 1, "seconds": 1, "m": 60, "min": 60,
               "minute": 60, "minutes": 60, "h": 3600, "hr": 3600,
               "hour": 3600, "hours": 3600, "d": 86400, "day": 86400,
               "days": 86400, "w": 604800, "week": 604800, "weeks": 604800}


def _timespan_sec(v):
    """systemd timespan ('30', '1min 30s', '500ms') to whole seconds, rounded up.
    None when unparseable or infinity."""
    v = v.strip().lower()
    if not v or v == "infinity":
        return None
    total = 0.0
    span = r"(\d+(?:\.\d+)?)\s*([a-z]*)"
    for num, unit in re.findall(span, v):
        if unit not in _SPAN_UNITS:
            return None
        total += float(num) * _SPAN_UNITS[unit]
    # what the spans leave behind, not a fullmatch of (digits)+: that backtracks
    # exponentially on a long run of digits with junk after it
    if re.sub(span, "", v).strip() or not math.isfinite(total):
        return None
    sec = int(total)
    return sec + (1 if total > sec else 0)


_DOW = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


_DOW_FULL = ("sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday")


def _cal_set(spec, lo, hi):
    # *, n, a..b, a/s, */s and comma lists, as the engine's calendar.h takes them
    out = set()
    for item in spec.split(","):
        step, stepped = 1, "/" in item
        if stepped:
            item, s = item.split("/", 1)
            if not s.isdigit() or not 1 <= int(s) <= hi:
                return None
            step = int(s)
        if item == "*":
            a, b = lo, hi
        elif ".." in item:
            a, b = item.split("..", 1)
            if not (a.isdigit() and b.isdigit()):
                return None
            a, b = int(a), int(b)
        elif item.isdigit():
            a = b = int(item)
        else:
            return None
        if stepped and ".." not in item:
            b = hi
        if not lo <= a <= b <= hi:
            return None
        out.update(range(a, b + 1, step))
    return out


def _cal_runs(vals, fmt):
    vals, out, i = sorted(vals), [], 0
    while i < len(vals):
        j = i
        while j + 1 < len(vals) and vals[j + 1] == vals[j] + 1:
            j += 1
        if j - i >= 2:
            out.append("%s..%s" % (fmt(vals[i]), fmt(vals[j])))
        else:
            out.extend(fmt(v) for v in vals[i:j + 1])
        i = j + 1
    return ",".join(out)


def _cal_dow(spec):
    out = set()
    for item in spec.split(","):
        ends = item.split("..")
        if len(ends) > 2:
            return None
        idx = []
        for e in ends:
            hit = [i for i, n in enumerate(_DOW_FULL) if e in (n, n[:3])]
            if not hit:
                return None
            idx.append(hit[0])
        # Monday-first ranges, as systemd: Sat..Sun is the weekend
        mf = [(i + 6) % 7 for i in idx]
        if mf[-1] < mf[0]:
            return None
        out.update((i + 1) % 7 for i in range(mf[0], mf[-1] + 1))
    return out


# systemd OnCalendar= to a schema on_calendar= value ([DOW] [DOM] H:M); None
# when not expressible (months, years, seconds other than :00)
def _calendar(v):
    v = " ".join(v.split()).lower()
    short = {"daily": "00:00", "midnight": "00:00", "weekly": "Mon 00:00",
             "monthly": "1 00:00", "hourly": "*:00"}
    if v in short:
        return short[v]
    toks = v.split(" ")
    dow = dom = None
    if toks and toks[0][:1].isalpha():
        dow = _cal_dow(toks.pop(0))
        if dow is None:
            return None
    if toks and "-" in toks[0]:
        parts = toks.pop(0).split("-")
        if len(parts) == 2:
            parts = ["*"] + parts
        if len(parts) != 3 or parts[0] != "*" or parts[1] != "*":
            return None
        if parts[2] != "*":
            dom = _cal_set(parts[2], 1, 31)
            if dom is None:
                return None
    if not toks:
        toks = ["00:00"]   # a bare weekday or date means midnight
    if len(toks) != 1:
        return None
    hms = toks[0].split(":")
    if len(hms) == 3:
        if hms[2] not in ("00", "0"):
            return None
        hms = hms[:2]
    if len(hms) != 2:
        return None
    hours, mins = _cal_set(hms[0], 0, 23), _cal_set(hms[1], 0, 59)
    if not hours or not mins:
        return None
    # one hour and one minute keep the zero-padded form every earlier import used
    if len(hours) == 1:
        hs = "%02d" % min(hours)
    elif len(hours) == 24:
        hs = "*"
    else:
        hs = _cal_runs(hours, str)
    if len(mins) == 1:
        ms = "%02d" % min(mins)
    elif len(mins) == 60:
        ms = "*"
    else:
        ms = _cal_runs(mins, str)
    out = "%s:%s" % (hs, ms)
    if dom is not None and len(dom) < 31:
        out = "%s %s" % (_cal_runs(dom, str), out)
    if dow is not None and len(dow) < 7:
        out = "%s %s" % (_cal_runs(dow, lambda i: _DOW_FULL[i][:3].capitalize()), out)
    return out


def timer_lines(sections):
    """[Timer] keys to schema timer lines plus notes. Raises Skip when the
    schedule has no schema equivalent."""
    t = sections.get("Timer", [])
    cals = [c for c in _get_all(t, "OnCalendar") if c.strip()]
    # OnActiveSec= counts from the timer's own start: boot (login for a user timer)
    boot = _get_last(t, "OnBootSec") or _get_last(t, "OnStartupSec") or _get_last(t, "OnActiveSec")
    active = _get_last(t, "OnUnitActiveSec") or _get_last(t, "OnUnitInactiveSec")
    lines, notes = [], []
    if len(cals) > 4:
        raise Skip("%d OnCalendar= (limit 4)" % len(cals))
    if cals:
        for cal in cals:
            c = _calendar(cal)
            if c is None:
                raise Skip("OnCalendar=%s has no schema on_calendar equivalent" % cal)
            lines.append("on_calendar=%s" % c)
        if boot or active:
            notes.append("OnBootSec/OnUnit*Sec ignored next to OnCalendar")
    else:
        if not boot and not active:
            raise Skip("timer has no OnCalendar=, OnBootSec=, OnActiveSec= or OnUnitActiveSec=")
        for key, val in (("on_boot_sec", boot), ("on_active_sec", active)):
            if val:
                sec = _timespan_sec(val)
                if sec is None:
                    raise Skip("%s timespan '%s' not understood" % (key, val))
                lines.append("%s=%d" % (key, sec))
        if active and not boot:
            lines.insert(0, "on_boot_sec=%d" % _timespan_sec(active))
    if _get_last(t, "Persistent").lower() in ("yes", "true", "1", "on"):
        if any(ln.startswith("on_calendar=") for ln in lines):
            lines.append("persistent=1")
        else:
            notes.append("Persistent= dropped (catch-up applies to calendar timers only)")
    rnd = _get_last(t, "RandomizedDelaySec")
    if rnd:
        sec = _timespan_sec(rnd)
        if sec is None:
            notes.append("dropped RandomizedDelaySec=%s" % rnd)
        elif sec:
            lines.append("randomized_delay_sec=%d" % min(sec, 2678400))
    if _get_last(t, "AccuracySec"):
        notes.append("dropped AccuracySec")
    return lines, notes


def _check_line_len(lines):
    for ln in lines:
        if not ln.lstrip().startswith(("#", ";")) and len(ln.encode()) > 511:
            raise Skip("%s= line is %d bytes (limit 511)" % (ln.split("=", 1)[0], len(ln.encode())))


# An activator (.timer, .path) and the .service it starts as one .svc named
# after the activator: the service's restart/oneshot lines go, because the
# activator decides when it runs (and oneshot would add a 90 s start timeout
# systemd does not have for Type=oneshot).
def _fold(name, what, tlines, tnotes, act_sections, svc_sections, known, unit):
    tconds = condition_lines(act_sections)
    sconds = condition_lines(svc_sections)
    if any(":|" in c for c in tconds) and any(":|" in c for c in sconds):
        raise Skip("%s and service both have |-conditions — schema has one group per service" % what)
    if len(tconds) + len(sconds) > 8:
        raise Skip("%d conditions across %s and service (limit 8)" % (len(tconds) + len(sconds), what))
    tlines = tlines + tconds
    # waiting for its next start is its resting state, so it can't also stay active
    svc_sections = dict(svc_sections, Service=[(k, v) for k, v in svc_sections.get("Service", [])
                                               if k != "RemainAfterExit"])
    body = unit_to_svc(name, svc_sections, known=known, unit=unit)
    out = []
    for ln in body.splitlines():
        if ln.startswith("# schema-import: "):
            kept = [n for n in ln[len("# schema-import: "):].split("; ")
                    if n != "no [Install] section"]
            kept += tnotes
            tnotes = []
            if kept:
                out.append("# schema-import: " + "; ".join(kept))
        elif ln in ("no_restart=1", "oneshot=1") or ln.startswith("restart="):
            continue
        else:
            out.append(ln)
    if tnotes:
        out.insert(0, "# schema-import: " + "; ".join(tnotes))
    _check_line_len(out + tlines)
    return "\n".join(out + tlines) + "\n"


def timer_to_svc(name, timer_sections, svc_sections, known=None, unit=None):
    """A .timer and the .service it starts as one schema timer .svc, named after
    the timer."""
    tlines, tnotes = timer_lines(timer_sections)
    return _fold(name, "timer", tlines, tnotes, timer_sections, svc_sections, known, unit)


_PATH_KINDS = (("PathExists", "exists"), ("PathExistsGlob", "exists_glob"), ("PathChanged", "changed"),
               ("PathModified", "modified"), ("DirectoryNotEmpty", "dir_not_empty"))


def path_lines(sections, name):
    p = sections.get("Path", [])
    lines, notes = [], []
    for key, kind in _PATH_KINDS:
        for v in _get_all(p, key):
            if not v.strip():
                continue
            v = _specifiers([v.strip()], name)[0]
            if not v.startswith("/") or (len(v) > 1 and v.endswith("/")):
                raise Skip("%s=%s is not an absolute path" % (key, v))
            if len(v.encode()) > 255:
                raise Skip("%s=%s is longer than 255 bytes" % (key, v))
            if kind == "exists_glob" and re.search(r"[*?\[]", v.rsplit("/", 1)[0]):
                raise Skip("%s=%s has a glob outside its last component" % (key, v))
            lines.append("watch_path=%s:%s" % (kind, v))
    if not lines:
        raise Skip("no PathExists=/PathExistsGlob=/PathChanged=/PathModified=/DirectoryNotEmpty=")
    if len(lines) > 8:
        raise Skip("%d paths watched (limit 8)" % len(lines))
    if _get_last(p, "MakeDirectory").lower() in ("yes", "true", "1", "on"):
        lines.append("make_directory=1")
    mode = _get_last(p, "DirectoryMode")
    if mode:
        if re.fullmatch(r"[0-7]{1,4}", mode):
            lines.append("directory_mode=%04o" % int(mode, 8))
        else:
            notes.append("DirectoryMode=%s not understood, 0755 used" % mode)
    burst = _get_last(p, "TriggerLimitBurst")
    if burst:
        if burst.isdigit() and int(burst) > 0:
            lines.append("trigger_limit_burst=%d" % min(int(burst), 1000000))
        else:
            notes.append("TriggerLimitBurst=%s dropped" % burst)
    ival = _get_last(p, "TriggerLimitIntervalSec")
    if ival:
        sec = _timespan_sec(ival)
        if sec and sec <= 86400:
            lines.append("trigger_limit_interval_sec=%d" % sec)
        else:
            notes.append("TriggerLimitIntervalSec=%s dropped" % ival)
    return lines, notes


def path_to_svc(name, path_sections, svc_sections, known=None, unit=None):
    plines, pnotes = path_lines(path_sections, unit or name)
    body = _fold(name, "path", plines, pnotes, path_sections, svc_sections, known, unit)
    if any(ln.startswith("pid_file=") for ln in body.splitlines()):
        # the launcher's exit would end the run while its daemon lives on
        raise Skip("forking service (pid_file=) cannot be started by a path unit")
    return body


_LISTEN_KINDS = {"ListenStream": "stream", "ListenDatagram": "dgram",
                 "ListenSequentialPacket": "seqpacket", "ListenFIFO": "fifo"}
_LISTEN_ADDR = re.compile(r"/\S+|@\S+|\d+|[\d.]+:\d+|\[[0-9a-fA-F:.]+\]:\d+")


def socket_lines(sections):
    """[Socket] keys to schema listen=/socket_* lines plus notes. Raises Skip
    when a listener has no schema equivalent."""
    sock = sections.get("Socket", [])
    if _get_last(sock, "Accept").lower() in _TRUE:
        raise Skip("Accept=yes starts one service instance per connection — instances unsupported")
    listens, lines, notes = [], [], []
    for k, v in sock:
        if k in _LISTEN_KINDS:
            if v == "":
                listens = []
                continue
            v = v.replace("%t", _USER["runtime"] if _USER else "/run")
            if "%" in v or not _LISTEN_ADDR.fullmatch(v) or (k == "ListenFIFO" and v[0] != "/"):
                raise Skip("%s=%s not understood" % (k, v))
            listens.append("listen=%s:%s" % (_LISTEN_KINDS[k], v))
        elif k.startswith("Listen"):
            raise Skip("%s= has no schema equivalent" % k)
        elif k == "SocketMode":
            lines.append("socket_mode=%s" % v)
        elif k in ("SocketUser", "SocketGroup"):
            lines.append("socket_%s=%s" % (k[6:].lower(), v))
        elif k not in ("Service", "Accept") and "dropped %s" % k not in notes:
            notes.append("dropped %s" % k)
    if not listens:
        raise Skip("socket has no Listen*= line")
    if len(listens) > 4:
        raise Skip("%d Listen*= lines (limit 4)" % len(listens))
    return listens + lines, notes


_COND_RUNTIME = {
    "PathExists": "path_exists", "PathExistsGlob": "path_exists_glob",
    "PathIsDirectory": "path_is_dir", "PathIsSymbolicLink": "path_is_symlink",
    "PathIsMountPoint": "path_is_mount", "PathIsReadWrite": "path_is_rw",
    "DirectoryNotEmpty": "dir_not_empty", "FileNotEmpty": "file_not_empty",
    "FileIsExecutable": "file_is_exec", "ACPower": "ac_power",
    "KernelCommandLine": "kernel_cmdline",
}
_COND_STATIC = ("Virtualization", "Security", "ControlGroupController", "Capability",
                "CPUs", "FirstBoot", "Architecture", "User")
def _sys_uid_max():
    # systemd's @system: uid <= SYS_UID_MAX from login.defs (999 when unset)
    try:
        with open(os.path.join(os.environ.get("MIGRATE_ROOT") or "/", "etc/login.defs")) as f:
            for ln in f:
                w = ln.split()
                if len(w) >= 2 and w[0] == "SYS_UID_MAX" and w[1].isdigit():
                    return int(w[1])
    except OSError:
        pass
    return 999
_ARCH = {"x86_64": "x86-64", "aarch64": "arm64", "i686": "x86", "armv7l": "arm",
         "riscv64": "riscv64", "ppc64le": "ppc64-le", "s390x": "s390x"}
_FACTS = None   # tests inject host facts here


def _read(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def host_facts():
    """What the machine-fixed conditions are judged against: this host."""
    global _FACTS
    if _FACTS is not None:
        return _FACTS
    import glob
    import platform
    import subprocess

    def detect(*a):
        try:
            r = subprocess.run(["systemd-detect-virt"] + list(a), capture_output=True, text=True)
            return r.returncode, r.stdout.strip()
        except OSError:
            return None, ""
    rc, virt = detect()
    if rc is None:
        flags = _read("/proc/cpuinfo")
        virt, kind = ("vm-other", "vm") if " hypervisor" in flags else ("none", None)
    else:
        virt = virt or "none"
        kind = "vm" if detect("--vm")[0] == 0 else "container" if detect("--container")[0] == 0 else None
    sb = glob.glob("/sys/firmware/efi/efivars/SecureBoot-*")
    sec = set()
    if _read("/sys/module/apparmor/parameters/enabled") == "Y":
        sec.add("apparmor")
    if os.path.exists("/proc/self/loginuid"):
        sec.add("audit")
    if os.path.isdir("/sys/fs/smackfs"):
        sec.add("smack")
    if glob.glob("/sys/class/tpmrm/*"):
        sec.add("tpm2")
    try:
        if sb and open(sb[0], "rb").read()[-1:] == b"\x01":
            sec.add("uefi-secureboot")
    except OSError:
        pass
    ctl = _read("/sys/fs/cgroup/cgroup.controllers", None)
    cpu = dict(ln.split(":", 1) for ln in reversed(_read("/proc/cpuinfo").splitlines()) if ":" in ln)
    cpu = {k.strip(): v.strip() for k, v in cpu.items()}
    # systemd's private-users: a uid_map that isn't the initial namespace's identity
    userns = _read("/proc/self/uid_map").split() not in ([], ["0", "0", "4294967295"])
    _FACTS = {"virt": virt, "virt_kind": kind, "userns": userns, "security": sec,
              "cgroup_v2": ctl is not None, "controllers": set((ctl or "").split()),
              "cpus": len(os.sched_getaffinity(0)),
              "arch": _ARCH.get(platform.machine(), platform.machine()),
              "cpu_vendor": cpu.get("vendor_id", ""), "cpu_flags": set(cpu.get("flags", "").split())}
    return _FACTS


def _static_condition(name, arg, facts):
    """True/False for a machine-fixed condition on this host; None if the value
    is not one we can judge."""
    a = arg.strip().lower()
    if name == "Virtualization":
        if a in _TRUE:
            return facts["virt"] != "none"
        if a in _FALSE:
            return facts["virt"] == "none"
        if a in ("vm", "container"):
            return facts["virt_kind"] == a
        if a == "private-users":
            return facts["userns"]
        return facts["virt"] == a
    if name == "Security":
        known = ("selinux", "apparmor", "audit", "smack", "tpm2", "uefi-secureboot")
        return a in facts["security"] if a in known else None
    if name == "ControlGroupController":
        if a == "v2":
            return facts["cgroup_v2"]
        if a == "v1":
            return not facts["cgroup_v2"]
        return all(c in facts["controllers"] for c in a.split())
    if name == "Capability":
        return True                       # PID 1 starts services as root, all caps
    if name == "CPUs":
        m = re.fullmatch(r"(<=|>=|!=|<|>|=)?\s*(\d+)", a)
        if not m:
            return None
        op, n, c = m.group(1) or "=", int(m.group(2)), facts["cpus"]
        return {"<=": c <= n, ">=": c >= n, "!=": c != n, "<": c < n, ">": c > n, "=": c == n}[op]
    if name == "FirstBoot":
        return a not in _TRUE             # a migrated system is past its first boot
    if name == "Architecture":
        return a == "native" or a == facts["arch"]
    if name == "User":
        # the manager's user: the importing user under --user, root for PID 1
        user, uid = (_USER["user"], _USER["uid"]) if _USER else ("root", 0)
        a = {"%u": user, "%U": str(uid)}.get(arg.strip(), arg.strip())
        if "%" in a:
            return None
        if a == "@system":
            return uid <= _sys_uid_max()
        return a == str(uid) if a.isdigit() else a == user
    return None


def _device_path(unit):
    """dev-virtio\\x2dports-org.qemu.guest_agent.0.device -> /dev/virtio-ports/org.qemu.guest_agent.0"""
    body = unit[:-len(".device")]
    out = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: "\0" + m.group(1), body)
    out = out.replace("-", "/")
    out = re.sub(r"\0([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), out)
    return "/" + out


def condition_lines(sections, facts=None):
    """[Unit] Condition*/Assert* (and BindsTo/Requires on a .device) to schema
    condition= lines. Machine-fixed conditions are judged here, against this
    host. Raises Skip when one fails or has no equivalent."""
    unit = sections.get("Unit", [])
    conds = []
    for k, v in unit:
        if k.startswith("Condition") or k.startswith("Assert"):
            if v == "":
                conds = []
            else:
                conds.append((k[len("Condition"):] if k.startswith("Condition") else k[len("Assert"):], k, v))
    for k in ("BindsTo", "Requires"):
        for v in _get_all(unit, k):
            for dev in v.split():
                if dev.endswith(".device"):
                    if not dev.startswith("dev-"):
                        raise Skip("%s=%s: only /dev device units map to a path" % (k, dev))
                    path = _device_path(dev)
                    # printable ASCII only: \x85 breaks a line for str.splitlines()
                    if re.search(r"[^\x20-\x7e]", path):
                        raise Skip("%s=%s: unprintable character in the device path" % (k, dev))
                    conds.append(("PathExists", k, path))
    lines, static_trig, static_any = [], 0, False
    facts = facts or None
    for name, key, v in conds:
        trig = v.startswith("|")
        rest = v[1:] if trig else v
        neg = rest.startswith("!")
        arg = rest[1:] if neg else rest
        if name in _COND_RUNTIME:
            if "%" in arg or not arg:
                raise Skip("%s=%s uses a specifier" % (key, v))
            lines.append("condition=%s:%s%s%s" % (_COND_RUNTIME[name], "|" if trig else "",
                                                  "!" if neg else "", arg))
        elif name in _COND_STATIC:
            facts = facts or host_facts()
            r = _static_condition(name, arg, facts)
            if r is None:
                raise Skip("%s=%s not understood" % (key, v))
            r = r != neg
            if trig:
                static_trig += 1
                static_any |= r
            elif not r:
                raise Skip("%s=%s does not hold on this host" % (key, v))
        else:
            raise Skip("%s= has no schema equivalent" % key)
    if static_trig:
        runtime_trig = [ln for ln in lines if ":|" in ln]
        if static_any:
            lines = [ln for ln in lines if ":|" not in ln]
        elif not runtime_trig:
            raise Skip("none of the |-conditions holds on this host")
    if len(lines) > 8:
        raise Skip("%d conditions (limit 8)" % len(lines))
    return lines


_FIRSTBOOT = ("first-boot wizard; a schema-init install or migration has made the user "
              "already, and its done-marker is often missing, so it would run")
_DENY = {"rsyslog": "journal-sink owns /dev/log under schema-init",
         "abrtd": "schema-coredump owns kernel core dumps under schema-init",
         "schema-first-account-gate": "guards the stock entry; the autologin asks the ticket itself",
         "plasma-setup": _FIRSTBOOT, "initial-setup": _FIRSTBOOT,
         "initial-setup-graphical": _FIRSTBOOT, "gnome-initial-setup": _FIRSTBOOT}
for _ap in ("console", "wall", "plymouth"):
    _DENY["systemd-ask-password-" + _ap] = "boot password prompts are not run through watch_path= yet"


_QUIRKS = {"intel_lpmd": lambda f: None if f.get("cpu_vendor") == "GenuineIntel" and "hybrid_cpu" in f.get("cpu_flags", ())
           else "intel_lpmd supports only Intel hybrid CPUs and exits on this one"}


def _denied(name):
    if os.environ.get("SCHEMA_IMAGE_BUILD") == "1" and name in ("display-manager", "plasmalogin", "sddm"):
        return "image desktop is started by plasma-autologin"
    if name in _DENY:
        return _DENY[name]
    if name.startswith("abrt-"):
        return _DENY["abrtd"]
    if name in _QUIRKS:
        return _QUIRKS[name](host_facts())
    return None


_SLEEP = ("suspend", "hibernate", "hybrid-sleep", "suspend-then-hibernate")
_NOT_BOOT = {"sleep.target", "shutdown.target", "poweroff.target", "reboot.target", "halt.target",
             "kexec.target", "final.target", "soft-reboot.target", "umount.target"} \
    | {n + ".target" for n in _SLEEP} | {"systemd-" + n + ".service" for n in _SLEEP} \
    | {"systemd-" + n + ".service" for n in ("poweroff", "reboot", "halt", "kexec", "soft-reboot")}


NOT_BOOT = "runs only at sleep or shutdown, and a .svc starts at boot"


_at_any_time = False    # _stamp_generated: write what an older importer would have


def _not_at_boot(unit, sections, queued=()):
    """Enabled only into sleep or shutdown. A .svc starts at boot, where
    nvidia-suspend would suspend the GPU under the desktop."""
    import glob
    by = [u for k in ("WantedBy", "RequiredBy", "UpheldBy") for u in _unit_tokens(sections, "Install", k)]
    if _at_any_time or not by or not set(by) <= _NOT_BOOT:
        return False
    # [Install] is only a default: systemctl add-wants links it elsewhere too
    for d in _unit_dirs():
        for kind in (".wants", ".requires", ".upholds"):
            for p in glob.glob(os.path.join(d, "*" + kind, unit)):
                if os.path.basename(os.path.dirname(p))[:-len(kind)] not in _NOT_BOOT:
                    return False
    for q in queued:
        path = find_unit(q) if q != unit and _name_ok(q) else None
        try:
            other = parse_unit(read_unit(path)) if path else {}
        except (OSError, ValueError):
            continue
        if any(unit in _unit_tokens(other, "Unit", k) for k in ("Requires", "BindsTo", "Wants")):
            return False
    return True


_UNIT_ALIAS = {"dbus-broker": "dbus", "polkit": "polkitd", "NetworkManager": "network-manager",
               "bluetooth": "bluetoothd", "systemd-logind": "schema-logind",
               "systemd-journald": "journal-sink"}


def dep_lines(name, sections, known):
    """Requires=/Requisite=/BindsTo= on a service or socket that has a schema
    .svc (known) -> dep= lines; Type=dbus also waits for the bus, as systemd's
    implicit After=dbus.socket, and for polkitd: a bus daemon that asks for
    PolicyKit1 before polkitd.svc owns it gets a bus-activated polkitd, and
    the supervised one then loses the name and crash-loops. Bus daemons that
    are not Type=dbus (firewalld) count too: BusName=, Alias=dbus-org.*, or
    PartOf=dbus.service. Plain After= is ordering only in systemd and
    never keeps a unit from starting, while dep= waits for the dep to settle:
    order_lines makes it after=. Returns (lines, notes)."""
    unit = sections.get("Unit", [])
    svc = sections.get("Service", [])
    tokens = lambda sec, k: " ".join(_get_all(sec, k)).split()
    # read up front: the or-chains below stop early, and a key they skip looks unread
    mounts = _get_all(unit, "RequiresMountsFor")
    aliases = tokens(sections.get("Install", []), "Alias")
    if not known:
        return [], []
    cands = []
    # DefaultDependencies=yes orders a service after local-fs.target, and early
    # units (auditd) say so themselves: crond and auditd die when started before
    # a separate /var subvol is mounted. First, so the 8-dep cap never drops it.
    if (_get_last(unit, "DefaultDependencies").lower() not in ("no", "false", "0", "off")
            or {"local-fs.target", "remote-fs.target"} & set(tokens(unit, "After"))
            or mounts
            or any(_get_all(svc, k) for k in ("StateDirectory", "CacheDirectory", "LogsDirectory"))):
        cands.append("mount-fstab")
    part_of = {_UNIT_ALIAS.get(u.rsplit(".", 1)[0], u.rsplit(".", 1)[0])
               for u in tokens(unit, "PartOf") if u.endswith((".service", ".socket"))}
    if (_get_last(svc, "Type").lower() == "dbus" or _get_last(svc, "BusName")
            or any(a.startswith("dbus-org.") for a in aliases)
            or "dbus" in part_of):
        cands += ["dbus", "polkitd"]
    for k in ("Requires", "Requisite", "BindsTo"):
        for u in tokens(unit, k):
            if u.endswith((".service", ".socket")) and "@" not in u:
                base = u.rsplit(".", 1)[0]
                cands.append(_UNIT_ALIAS.get(base, base))
    raw = {v: k for k, v in _UNIT_ALIAS.items()}
    self_names = {name, _UNIT_ALIAS.get(name, name)}
    deps = []
    for d in cands:
        d = d if d in known else raw.get(d, d)
        if d not in self_names and _UNIT_ALIAS.get(d, d) not in self_names and d in known and d not in deps:
            deps.append(d)
    lines, notes = _cap_deps(deps)
    # BindsTo= also stops with its target and starts again with it: bind= (one;
    # its dep= above stays, PID 1 counts it once). User mode only, so system
    # re-imports don't change; a Quadlet Pod= container is the case.
    if _USER:
        binds = []
        for u in tokens(unit, "BindsTo"):
            if not u.endswith(".service") or "@" in u:
                continue
            base = u.rsplit(".", 1)[0]
            d = _UNIT_ALIAS.get(base, base)
            d = d if d in known else raw.get(d, d)   # as the deps above resolve it
            if d in known and d not in self_names and _UNIT_ALIAS.get(d, d) not in self_names:
                binds.append(d)
        if binds:
            if "dep=%s" % binds[0] in lines:
                lines.append("bind=%s" % binds[0])
            else:
                notes.append("BindsTo=%s not bound: its dep= was dropped (limit 8)" % binds[0])
            if len(binds) > 1:
                notes.append("BindsTo=%s: only the first is bind=, the rest dep= only" % " ".join(binds[1:]))
    return lines, notes


def order_lines(name, sections, known, deps):
    """After=/Before= on a service or socket that has a schema .svc -> after=/
    before= lines: ordering only, as in systemd. PID 1 holds a unit until the
    other has finished starting, either way, and never fails it for that. A dep=
    already orders: its after= is redundant and its before= a cycle PID 1 would
    drop, so both are left out. Targets have no .svc here."""
    if not known:
        return [], []
    raw = {v: k for k, v in _UNIT_ALIAS.items()}
    self_names = {name, _UNIT_ALIAS.get(name, name)}
    have = {l[4:] for l in deps if l.startswith("dep=")}
    lines, notes = [], []
    for key, out in (("After", "after"), ("Before", "before")):
        names = []
        for u in " ".join(_get_all(sections.get("Unit", []), key)).split():
            if not u.endswith((".service", ".socket")) or "@" in u:
                continue
            base = u.rsplit(".", 1)[0]
            d = _UNIT_ALIAS.get(base, base)
            d = d if d in known else raw.get(d, d)
            if (d in known and d not in self_names and _UNIT_ALIAS.get(d, d) not in self_names
                    and d not in names and d not in have):
                names.append(d)
        if len(names) > 16:   # MAX_ORDER: PID 1 refuses a 17th
            notes.append("dropped %s on %s (limit 16)" % (key, " ".join(names[16:])))
        lines += ["%s=%s" % (out, d) for d in names[:16]]
    return lines, notes


# Hard deps with no .svc: systemd would have started them or failed. Reclaimed
# units and aliases already run here under their own names. A timer's .svc is never
# in known, so only a missing unit file counts; the walk imports one that exists.
def unmet_deps(name, sections, known):
    unmet = []
    for k in ("Requires", "Requisite", "BindsTo"):
        for u in _unit_tokens(sections, "Unit", k):
            base = u.rsplit(".", 1)[0]
            if not u.endswith((".service", ".socket", ".timer")) or "@" in u or u.startswith(_RECLAIMED) \
                    or base in _UNIT_ALIAS or base == name or u in unmet:
                continue
            if (not find_unit(u)) if u.endswith(".timer") else base not in known:
                unmet.append(u)
    return unmet


def _cap_deps(deps):
    """PID 1 refuses a ninth dep=: keep the first 8, note the rest."""
    notes = ["dropped dep on %s (limit 8)" % " ".join(deps[8:])] if len(deps) > 8 else []
    return ["dep=%s" % d for d in deps[:8]], notes


# caps.c cap_table, the names PID 1 parses: one it doesn't know rejects the
# whole .svc. test_import_units.py checks this list against caps.c.
# in kernel order: the bit each name is
_ENGINE_CAPS_ORDER = (
    "CAP_CHOWN", "CAP_DAC_OVERRIDE", "CAP_DAC_READ_SEARCH", "CAP_FOWNER", "CAP_FSETID",
    "CAP_KILL", "CAP_SETGID", "CAP_SETUID", "CAP_SETPCAP", "CAP_LINUX_IMMUTABLE",
    "CAP_NET_BIND_SERVICE", "CAP_NET_BROADCAST", "CAP_NET_ADMIN", "CAP_NET_RAW",
    "CAP_IPC_LOCK", "CAP_IPC_OWNER", "CAP_SYS_MODULE", "CAP_SYS_RAWIO",
    "CAP_SYS_CHROOT", "CAP_SYS_PTRACE", "CAP_SYS_PACCT", "CAP_SYS_ADMIN",
    "CAP_SYS_BOOT", "CAP_SYS_NICE", "CAP_SYS_RESOURCE", "CAP_SYS_TIME",
    "CAP_SYS_TTY_CONFIG", "CAP_MKNOD", "CAP_LEASE", "CAP_AUDIT_WRITE",
    "CAP_AUDIT_CONTROL", "CAP_SETFCAP", "CAP_MAC_OVERRIDE", "CAP_MAC_ADMIN",
    "CAP_SYSLOG", "CAP_WAKE_ALARM", "CAP_BLOCK_SUSPEND", "CAP_AUDIT_READ",
    "CAP_PERFMON", "CAP_BPF", "CAP_CHECKPOINT_RESTORE",
)
_ENGINE_CAPS = frozenset(_ENGINE_CAPS_ORDER)


def _ambient_caps(svc):
    caps, warns = {}, []
    for v in _get_all(svc, "AmbientCapabilities"):
        v = v.strip()
        if not v:
            caps = {}
        elif v.startswith("~"):
            warns.append("AmbientCapabilities=%s (inverted) not translated" % v)
            return [], warns
        else:
            for c in v.upper().split():
                if c in _ENGINE_CAPS:
                    caps[c] = True
                else:
                    warns.append("AmbientCapabilities= %s not a capability schema-init knows, dropped" % c)
    return list(caps), warns


# CapabilityBoundingSet= as systemd folds it: an empty value is no caps at all,
# a line onto the unset (full) set, or one naming no known cap, replaces; later lines
# OR in or (~) take out. rest: caps the engine has no name for stay too
def _bounding_caps(svc, amb):
    kept, rest, warns, seen = set(), True, [], False
    for k, v in svc:
        if k != "CapabilityBoundingSet":
            continue
        v = v.strip()
        inv = v.startswith("~")
        names = v[inv:].upper().split()
        bad = [c for c in names if c not in _ENGINE_CAPS]
        if bad:
            warns.append("CapabilityBoundingSet= %s not a capability schema-init knows, %s" %
                         (" ".join(bad), "not dropped" if inv else "dropped"))
        got = {c for c in names if c in _ENGINE_CAPS}
        if not got or not seen or (kept == _ENGINE_CAPS and rest):
            kept, rest = (_ENGINE_CAPS - got, True) if inv else (got, False)
        else:
            kept = kept - got if inv else kept | got
        seen = True
    if not seen or (kept == _ENGINE_CAPS and rest):
        return [], warns
    # the engine refuses an ambient cap the bounding set drops; systemd starts
    # the unit and the cap just never arrives, so keep it working here
    if amb and not set(amb) <= kept:
        warns.append("CapabilityBoundingSet= widened by AmbientCapabilities= %s" %
                     " ".join(c for c in amb if c not in kept))
        kept = kept | set(amb)
    order = [c for c in _ENGINE_CAPS_ORDER if c in kept]
    drop = [c for c in _ENGINE_CAPS_ORDER if c not in kept]
    pos, neg = "bounding_caps=" + ",".join(order), "bounding_caps=~" + ",".join(drop)
    line = neg if rest else pos
    # the engine reads 511 bytes a line; the other form is then under 21 names
    if len(line) > 500:
        line = pos if rest else neg
        warns.append("CapabilityBoundingSet= written as %s: capabilities newer than schema-init's table %s" %
                     (("a keep list", "are dropped too") if rest else ("a drop list", "stay")))
    return [line], warns


# the errno names the engine's syscall_error_number= takes (seccomp.c)
_SC_ERRNOS = {"EPERM", "EACCES", "ENOSYS", "EINVAL", "ENOENT", "EIO", "EBADF", "EAGAIN", "ENOMEM", "EFAULT",
              "EBUSY", "EEXIST", "ENODEV", "EOPNOTSUPP", "ENOTSUP", "EROFS", "ENOTTY", "ESRCH", "EINTR", "ENOTDIR"}


# the groups the engine's tables know (seccomp_groups.h; a test keeps the two
# in sync): another one refuses the service at load, so it is dropped here
_SC_GROUPS = {"@default", "@aio", "@basic-io", "@chown", "@clock", "@cpu-emulation", "@debug", "@file-system", "@io-event", "@ipc", "@keyring", "@memlock", "@module", "@mount", "@network-io", "@obsolete", "@pkey", "@privileged", "@process", "@raw-io", "@reboot", "@resources", "@sandbox", "@setuid", "@signal", "@swap", "@sync", "@system-service", "@timer", "@known"}


def _sc_errno_ok(v):
    return v.lower() == "kill" or v in _SC_ERRNOS or (v.isdigit() and int(v) <= 4095)


# SystemCallFilter= and the seccomp siblings, as systemd means them (the
# engine skips syscall names it doesn't know, as systemd does)
def _seccomp(svc):
    lines, warns, filt = [], [], []
    for v in _get_all(svc, "SystemCallFilter"):
        filt = filt + [v.strip()] if v.strip() else []
    first = None
    for v in filt:
        neg = "~" if v.startswith("~") else ""
        first = neg if first is None else first
        keep, bad = [], []
        for e in v[len(neg):].split():
            if (":" in e and not _sc_errno_ok(e.split(":", 1)[1])) or \
                    (e.startswith("@") and e.split(":", 1)[0] not in _SC_GROUPS):
                bad.append(e)
            else:
                keep.append(e)
        if bad:
            warns.append("SystemCallFilter= entries the engine doesn't know dropped: %s" % " ".join(bad))
        # the engine reads lines up to 511 bytes: split long lists, same sign
        cur = []
        for e in keep:
            if cur and len("syscall_filter=" + neg + " ".join(cur + [e])) > 500:
                lines.append("syscall_filter=%s%s" % (neg, " ".join(cur)))
                cur = []
            cur.append(e)
        started = any(ln.startswith("syscall_filter=") for ln in lines)
        if not keep and not started:
            # an all-unknown first line must keep its meaning: an allowlist
            # of nothing is still an allowlist (@default), and plain lines
            # after a lost denylist would only take names out of it
            if not neg:
                lines.append("syscall_filter=@default")
            continue
        if not started and first == "~" and not neg:
            continue
        if cur:
            lines.append("syscall_filter=%s%s" % (neg, " ".join(cur)))
    err = _get_last(svc, "SystemCallErrorNumber")
    if err:
        if _sc_errno_ok(err):
            lines.append("syscall_error_number=%s" % err)
        else:
            warns.append("SystemCallErrorNumber=%s not known here, blocked calls get EPERM" % err)
    arch = _get_last(svc, "SystemCallArchitectures")
    if arch == "native":
        lines.append("syscall_architectures=native")
    elif arch:
        warns.append("SystemCallArchitectures=%s: only native is enforced (and is, with any filter)" % arch)
    for directive, key in (("RestrictSUIDSGID", "restrict_suid_sgid"), ("LockPersonality", "lock_personality"),
                           ("RestrictRealtime", "restrict_realtime")):
        if _get_last(svc, directive).lower() in _TRUE:
            lines.append("%s=1" % key)
    ns = _get_last(svc, "RestrictNamespaces").lower()
    if ns in _TRUE:
        lines.append("restrict_namespaces=1")
    elif ns and ns not in _FALSE:
        warns.append("RestrictNamespaces=%s not enforced: only yes/no" % ns)
    return lines, warns


# Directives that confine a unit under systemd and that the engine has no key
# for. _UNENFORCED_DEFAULT: the values that ask for nothing, so lose nothing.
_UNENFORCED = (
    "RestrictAddressFamilies",
    "RestrictFileSystems", "ProtectKernelLogs",
    "ProtectClock", "ProtectProc", "ProcSubset", "PrivateUsers", "PrivateIPC", "PrivateMounts", "RemoveIPC",
    "NetworkNamespacePath", "IPCNamespacePath", "ReadOnlyPaths", "ReadOnlyDirectories",
    "InaccessiblePaths", "InaccessibleDirectories", "NoExecPaths", "ExecPaths",
    "TemporaryFileSystem", "BindPaths", "BindReadOnlyPaths", "DevicePolicy", "DeviceAllow",
    "IPAddressDeny", "IPAddressAllow", "PrivatePIDs", "SecureBits",
    "SELinuxContext", "AppArmorProfile",
)
_UNENFORCED_DEFAULT = {"DevicePolicy": "auto", "ProtectProc": "default", "ProcSubset": "all"}


# What the .svc can't carry, named so the loss isn't silent. privileged: + or !
# run the main process as root under systemd too; only + also skips the sandbox.
# Not user mode: those services run as the user, with nothing to drop to.
def _unenforced_warns(svc, user, privileged, unsandboxed):
    if _USER:
        return []
    warns = []
    if not privileged:
        if _get_last(svc, "DynamicUser").lower() in _TRUE:
            # led by what's lost: a warning is credited to the directive it starts with
            warns.append("RemoveIPC= RestrictSUIDSGID= implied by DynamicUser=yes; not enforced: RemoveIPC RestrictSUIDSGID")
    if _get_all(svc, "ExecCondition"):
        warns.append("ExecCondition= not run: the unit starts unconditionally")
    if _get_all(svc, "ExecStartPost"):
        warns.append("ExecStartPost= not run")
    if unsandboxed:
        return warns
    for k in ("RootDirectory", "RootImage"):
        if _get_last(svc, k):
            warns.append("%s= not applied: runs in the real root" % k)
    lost = [k for k in _UNENFORCED
            if _get_last(svc, k).lower() not in _FALSE and _get_last(svc, k).lower() != _UNENFORCED_DEFAULT.get(k)]
    if lost:
        warns.append("no equivalent here, not enforced: " + " ".join(lost))
    return warns


# Directives outside the sandbox: stdio, keyring and SIGPIPE map; those the
# engine has no key for are each named in a warning, so none is lost without a word
def _misc_losses(name, sections, svc):
    unit = sections.get("Unit", [])
    lines, warns = [], []
    low = lambda sec, k: _get_last(sec, k).lower()
    for a in " ".join(_get_all(sections.get("Install", []), "Alias")).split():
        if not a.startswith("dbus-org."):
            warns.append("Alias=%s not kept: other units can't name this service by it" % a)
    if low(svc, "Delegate") not in _FALSE:
        warns.append("Delegate=%s not enforced (the service can't manage its own cgroup subtree)" % low(svc, "Delegate"))
    keep = low(svc, "RuntimeDirectoryPreserve")
    if keep in _TRUE or keep == "restart":
        if any(v.strip() for v in _get_all(svc, "RuntimeDirectory")):
            warns.append("RuntimeDirectoryPreserve=%s not enforced (runtime_dir is kept across a crash respawn, "
                         "emptied by schema-ctl restart and removed once stopped for good)" % keep)
    if low(svc, "SendSIGKILL") in _FALSE[1:]:
        warns.append("SendSIGKILL=no not enforced (a stop past its timeout kills the cgroup)")
    if low(svc, "SendSIGHUP") in _TRUE:
        warns.append("SendSIGHUP=yes not enforced (no SIGHUP follows the kill signal)")
    if low(svc, "NonBlocking") in _TRUE:
        warns.append("NonBlocking=yes not enforced (listen= sockets are passed as created)")
    for sec, keys in ((unit, ("FailureAction", "SuccessAction")), (svc, ("FailureAction", "SuccessAction"))):
        for k in keys:
            if low(sec, k) not in ("", "none"):
                warns.append("%s=%s not enforced (nothing is done when the service ends)" % (k, low(sec, k)))
    for k in ("SyslogIdentifier", "SyslogFacility", "SyslogLevel", "LogLevelMax"):
        if _get_last(svc, k):
            warns.append("%s=%s not applied: output goes to the service's log as written" % (k, _get_last(svc, k)))
    other = [x for x in " ".join(_get_all(svc, "Sockets")).split() if x != name + ".socket"]
    if other:
        warns.append("Sockets=%s not passed: only a .socket named after the service is" % " ".join(other))
    # stop/kill hold: the engine sets memory.oom.group, so an OOM kill takes the whole service
    if low(svc, "OOMPolicy") == "continue":
        warns.append("OOMPolicy=continue not enforced (an OOM kill takes the whole service down)")
    if low(svc, "MemoryKSM") in _TRUE:
        warns.append("MemoryKSM=yes not enforced (memory is not offered for merging)")
    if _get_last(svc, "FileDescriptorStoreMax") not in ("", "0"):
        warns.append("FileDescriptorStoreMax=%s not enforced (no fd store)" % _get_last(svc, "FileDescriptorStoreMax"))
    for k in ("LoadCredentialEncrypted", "SetCredentialEncrypted"):
        if _get_all(svc, k):
            warns.append("%s= not loaded: no encrypted credentials here" % k)
    if _get_all(unit, "OnSuccess"):
        warns.append("OnSuccess=%s not started: nothing follows a clean exit" % " ".join(_get_all(unit, "OnSuccess")))
    for k in ("RefuseManualStart", "RefuseManualStop"):
        if low(unit, k) in _TRUE:
            warns.append("%s=yes not enforced (schema-ctl may start and stop it)" % k)
    # system mode runs no ExecStartPost=/ExecStop*= (warned elsewhere); exec_reload
    # drops to the service's identity, where systemd kept root
    if (low(svc, "PermissionsStartOnly") in _TRUE and not _USER
            and (_get_last(svc, "User") not in ("", "root") or _get_last(svc, "Group")
                 or low(svc, "DynamicUser") in _TRUE)
            and any(v.strip() for v in _get_all(svc, "ExecReload"))):
        warns.append("PermissionsStartOnly=yes: ExecReload= runs as the service's user, not root")
    if low(svc, "IgnoreSIGPIPE") in _FALSE[1:]:
        lines.append("ignore_sigpipe=0")
    # systemd: private for system services, inherit under the user manager; a
    # bad value keeps that default. The engine's unset is inherit.
    km = low(svc, "KeyringMode")
    if km == "shared":
        lines.append("keyring_mode=shared")
    elif km == "private" or (km != "inherit" and not _USER):
        lines.append("keyring_mode=private")
    for k, out in (("StandardOutput", "stdout"), ("StandardError", "stderr")):
        v = _get_last(svc, k)
        kind, _, path = v.partition(":")
        kind = kind.lower()
        if v.lower() in ("", "inherit", "journal", "kmsg", "syslog"):
            # the log; stderr's inherit follows stdout, as the engine's unset does,
            # so a journal stderr under a redirected stdout has to say so
            if out == "stderr" and v.lower() not in ("", "inherit") and any(l.startswith("stdout=") for l in lines):
                lines.append("stderr=log")
            continue
        if v.lower() == "null":
            lines.append("%s=null" % out)
            continue
        if kind in ("file", "append", "truncate"):
            try:
                path = " ".join(_specifiers([path], name)) if path else ""
            except Skip:
                path = ""   # a specifier with no equivalent: lose the redirect, not the unit
            if path.startswith("/") and len(path.encode()) < 128:
                lines.append("%s=%s:%s" % (out, kind, path))
                continue
            warns.append("%s=%s not applied: the engine takes an absolute path under 128 bytes; "
                         "output goes to the service's log" % (k, v))
        else:
            # +console, tty, socket, fd: the log alone
            warns.append("%s=%s not applied: output goes to the service's log" % (k, v))
        # unset, the engine's stderr follows a redirected stdout: keep the log the warning names
        if out == "stderr" and any(l.startswith("stdout=") for l in lines):
            lines.append("stderr=log")
    if _get_all(unit, "OnFailure"):
        warns.append("OnFailure=%s not started: nothing follows a failure" % " ".join(_get_all(unit, "OnFailure")))
    if _get_all(unit, "BindTo"):
        warns.append("BindTo=%s not read: the old spelling of BindsTo=" % " ".join(_get_all(unit, "BindTo")))
    return lines, warns


def _own_oom():
    try:
        with open("/proc/self/oom_score_adj") as f:
            return int(f.read())
    except (OSError, ValueError):
        return 0


# TimeoutStartSec=, StartLimitBurst=/StartLimitIntervalSec= and OOMScoreAdjust=
# onto the engine's start_timeout_sec=, max_restarts= and oom_score_adj=
def _start_limits(sections, svc, stype, restarts, lines_so_far):
    lines, warns = [], []
    # TimeoutSec= sets start too; the later of the two wins, as in systemd
    tkey, tval = "", ""
    for k, v in svc:
        if k in ("TimeoutStartSec", "TimeoutSec"):
            tkey, tval = k, v
    if tval:
        sec = 0 if tval.strip().lower() == "infinity" else _timespan_sec(tval)
        if sec is None:
            warns.append("%s=%s unrecognised, dropped" % (tkey, tval))
        elif stype in ("notify", "notify-reload", "oneshot", "forking"):
            # the engine's timer runs until READY=1, the oneshot's exit or the
            # pid file's adoption, as systemd's
            lines.append("start_timeout_sec=%d" % sec)
        elif stype == "dbus":
            # promoted by bus name, at worst after the 90 s bus fallback: only a
            # timeout past that can't kill a healthy one
            if sec == 0 or sec > 90:
                lines.append("start_timeout_sec=%d" % sec)
            else:
                warns.append("%s=%s not enforced on Type=dbus: up to 90 s to promote" % (tkey, tval))
        # simple/exec: systemd's start is done at fork/exec, the timeout never runs
    elif stype == "forking" or (stype in ("notify", "notify-reload")
                                and any(l.startswith("verify_") for l in lines_so_far)):
        # systemd's DefaultTimeoutStartSec= (a host's own system.conf value is
        # not read): a launcher that never exits, or a notify unit whose verify_*
        # limits make READY=1 its only road to ready, waits forever on the
        # engine's unset. Other notify units are held 90 s for READY=1 and
        # then promoted anyway (ready-missing), never killed, unless the unit
        # sets TimeoutStartSec=.
        lines.append("start_timeout_sec=90")
    elif stype == "oneshot":
        # systemd: no limit on a oneshot; the engine's unset kills it at 90 s
        lines.append("start_timeout_sec=0")
    # [Unit] StartLimit*=, or the old [Service] spellings; the last one wins
    both = sections.get("Unit", []) + svc
    burst, ival = _get_last(both, "StartLimitBurst"), ""
    for k, v in both:
        if k in ("StartLimitIntervalSec", "StartLimitInterval"):
            ival = v
    # with Restart=no only manual starts are limited, which PID 1 doesn't count
    if restarts and (burst or ival):
        # infinity: the window never closes, the strictest; only 0 is no limit
        inf = ival.strip().lower() == "infinity"
        isec = None if inf else _timespan_sec(ival) if ival else 10
        n = int(burst) if burst.strip().isdigit() else 5 if not burst else None
        rsec = next((int(ln.split("=")[1]) for ln in lines_so_far if ln.startswith("restart_sec=")), 0)
        if n is None or (isec is None and not inf):
            warns.append("StartLimitBurst=%s StartLimitIntervalSec=%s unrecognised, dropped" % (burst, ival))
        elif n == 0 or isec == 0 or n > 10000:
            warns.append("StartLimit*: no limit under systemd; here 5 restarts, then a 300 s pause")
        elif not inf and rsec * (n - 1) >= isec:
            pass   # RestartSec= spaces the starts past the window: systemd never hits the limit
        else:
            # systemd's burst counts the first start; max_restarts doesn't
            lines.append("max_restarts=%d" % (n - 1))
            warns.append("StartLimitIntervalSec= window not kept: %d restarts, counted until a "
                         "5-minute run" % (n - 1))
    action = _get_last(both, "StartLimitAction").lower()
    if action and action != "none":
        warns.append("StartLimitAction=%s not enforced" % action)
    oom = _get_last(svc, "OOMScoreAdjust").strip()
    if oom:
        if not re.fullmatch(r"-?\d+", oom) or not -1000 <= int(oom) <= 1000:
            warns.append("OOMScoreAdjust=%s out of range, dropped" % oom)
        elif _USER and int(oom) < _own_oom():
            # unprivileged: the kernel refuses a score below the one inherited
            warns.append("OOMScoreAdjust=%s not applied: schema-user can't go below its own %d" % (oom, _own_oom()))
        else:
            lines.append("oom_score_adj=%d" % int(oom))
    return lines, warns


# what systemd chowns to when Group= is unset; the user name if it can't be read
def _primary_group(user):
    def rows(f):
        try:
            with open(os.path.join(_root(), "etc", f)) as fh:
                return [ln.rstrip("\n").split(":") for ln in fh]
        except OSError:
            return []
    gid = next((r[3] for r in rows("passwd") if len(r) > 3 and r[0] == user), None)
    return next((r[0] for r in rows("group") if len(r) > 2 and r[2] == gid), user)


# (directive, system base, user-mode base, variable). RuntimeDirectory= first: it is
# the one a daemon cannot do without, so it is the last to lose an exec_pre slot.
_EXEC_DIRS = (("RuntimeDirectory", "/run", lambda u: u["runtime"], "RUNTIME_DIRECTORY"),
              ("StateDirectory", "/var/lib", lambda u: u["state"], "STATE_DIRECTORY"),
              ("CacheDirectory", "/var/cache", lambda u: u["cache"], "CACHE_DIRECTORY"),
              ("LogsDirectory", "/var/log", lambda u: os.path.join(u["state"], "log"), "LOGS_DIRECTORY"),
              ("ConfigurationDirectory", "/etc", lambda u: u["config"], "CONFIGURATION_DIRECTORY"))
_EXEC_DIR_LINE = 400
_EXEC_DIR_WORDS = 24   # with install's own words, under the engine's 32 per exec_pre
# the engine creates these itself (audit 4.4), owned by user=/group=, through no symlink
_NATIVE_DIRS = {"RuntimeDirectory": "runtime_dir", "StateDirectory": "state_dir",
                "CacheDirectory": "cache_dir", "LogsDirectory": "logs_dir"}


# systemd creates these dirs before ExecStartPre=, and schema-init does not: a root
# install -d ahead of the unit's own exec_pre lines does (Debian ssh.service's sshd -t
# needs /run/sshd). A family shares lines, so it can't use up the exec_pre limit. Not
# done: systemd also chowns an existing directory's contents when the owner changes.
# Returns (lines, notes, warns, paths).
def exec_dir_lines(svc, name, key, sys_base, user_base):
    dirs, notes, warns = [], [], []
    for v in _get_all(svc, key):
        dirs = dirs + _list(key, v, warns) if v.strip() else []
    dirs = list(dict.fromkeys(dirs))
    if not dirs:
        return [], [], warns, []
    mode = _get_last(svc, key + "Mode") or "0755"
    if not re.fullmatch(r"[0-7]{3,4}", mode):
        warns.append("%sMode=%s unrecognised, 0755 used" % (key, mode))
        mode = "0755"
    # user mode: under the user's own dirs, and the runner is the user already
    base, pfx = (user_base(_USER), "") if _USER else (sys_base, "+")
    native = _NATIVE_DIRS.get(key)
    # ConfigurationDirectory= was not translated before: a unit whose directory
    # already exists must not stop starting because install failed.
    pfx += "-"
    user, group, own = _get_last(svc, "User"), _get_last(svc, "Group"), ""
    # systemd.exec: every *Directory= but ConfigurationDirectory= goes to User=/Group=;
    # a config dir stays root's, so the service can't rewrite its own config
    if key == "ConfigurationDirectory":
        pass
    elif not _USER and user and user != "root":
        own = " -o %s -g %s" % (_cmd_quote(user), _cmd_quote(group or _primary_group(user)))
    elif not _USER and group:
        own = " -g %s" % _cmd_quote(group)
    if not base:
        return [], ["dropped %s=%s (no XDG_RUNTIME_DIR)" % (key, " ".join(dirs))], warns, []
    paths, make, rels = [], [], []
    for d in dirs:
        try:
            x = _specifiers([d], name)[0].rstrip("/")
        except Skip:
            x = None
        # dir:symlink (systemd 254) is not translated. Nested only without -o: a root
        # install -d -o through a parent the user owns follows a symlink the user put there.
        # The path is still the daemon's to use: only creating it is the risk.
        parts = x.split("/") if x else []
        if not parts or ":" in x or any(c in ("", ".", "..") for c in parts):
            warns.append("dropped %s=%s: not created, and the daemon may need it" % (key, d))
            continue
        p = base + "/" + x
        if p in paths:
            continue
        if native:
            # the engine splits its value on blanks and caps each kind at 8
            if any(c.isspace() for c in x) or len(x) > 200:
                warns.append("dropped %s=%s: not created, its name has a blank or is too long" % (key, d))
            elif len(rels) == 8:
                warns.append("dropped %s=%s: not created, limit 8" % (key, d))
            else:
                paths.append(p)
                rels.append(x)
            continue
        paths.append(p)
        if own and " -o " in own and len(parts) > 1:
            warns.append("dropped %s=%s: not created, and the daemon may need it" % (key, d))
        else:
            make.append(p)
    out, cur = [], []
    if native:
        for r in rels:
            if cur and len(native) + 1 + sum(len(c) + 1 for c in cur) + len(r) > _EXEC_DIR_LINE:
                out.append("%s=%s" % (native, " ".join(cur)))
                cur = []
            cur.append(r)
        if cur:
            out.append("%s=%s" % (native, " ".join(cur)))
        if out and int(mode, 8) != 0o755:
            out.append("%s_mode=%s" % (native, mode))
        return out, notes, warns, paths
    start = "exec_pre=%s/usr/bin/install -d -m %s%s" % (pfx, mode, own)
    # systemd leaves an existing config dir alone, unlike the others: install -o would
    # hand a packaged root:adm 0750 one to the service user to rewrite.
    if key == "ConfigurationDirectory":
        for p in make:
            if re.fullmatch(r"[A-Za-z0-9._/+@-]+", p) and re.fullmatch(r"[A-Za-z0-9._ +@-]*", own):
                out.append('exec_pre=%s/bin/sh -c "test -e %s || exec /usr/bin/install -d -m %s%s %s"'
                           % (pfx, p, mode, own, p))
            else:
                warns.append("dropped %s=%s: not created, its name can't go in the check" % (key, p))
        return out, notes, warns, paths
    for q in (_cmd_quote(p) for p in make):
        if cur and (len(cur) >= _EXEC_DIR_WORDS
                    or len(start) + sum(len(c) + 1 for c in cur) + len(q) + 1 > _EXEC_DIR_LINE):
            out.append(" ".join([start] + cur))
            cur = []
        cur.append(q)
    if cur:
        out.append(" ".join([start] + cur))
    return out, notes, warns, paths


def unit_to_svc(name, sections, sock=None, lazy=False, known=None, unit=None):
    """Translate parsed unit sections into schema .svc text. sock: the parsed
    .socket that activates it; lazy: start on the first connection, not at boot.

    Returns the .svc file body (str). Raises Skip(reason) for units we refuse
    to half-translate (Type=forking without an absolute PIDFile=, Type=dbus
    without BusName, template, no ExecStart).
    """
    if "@" in name:
        raise Skip("template unit (%s) — instances unsupported" % name)

    svc = sections.get("Service", [])
    inst = sections.get("Install", [])

    stype = _get_last(svc, "Type").lower()
    pidfile = _get_last(svc, "PIDFile")
    unexpanded = "%$"
    if stype == "forking" and _USER and "%" in pidfile:
        # Quadlet's pods use PIDFile=%t/%N.pid, the same %t/%N their ExecStartPre= writes;
        # user mode only, so system re-imports don't change. Once expanded, a '%'
        # left over is a literal one (%%).
        pidfile, unexpanded = _specifiers([pidfile], unit or name)[0], "$"
    if stype == "forking" and not (pidfile.startswith("/") and not any(c in pidfile for c in unexpanded)):
        raise Skip("Type=forking without an absolute PIDFile= — nothing to "
                   "find the daemon's main PID by")
    if _get_last(svc, "StandardInput").lower().startswith("tty"):
        raise Skip("StandardInput=tty: schema-init gives services /dev/null on stdin; "
                   "write a .svc that names the terminal (agetty ... tty1)")
    busname = _get_last(svc, "BusName")
    # systemd: no Type= with a BusName= is Type=dbus
    if not stype and busname:
        stype = "dbus"
    if stype == "dbus" and not busname:
        raise Skip("Type=dbus without BusName= — nothing to wait for")

    execstarts = _get_all(svc, "ExecStart")
    execstart = execstarts[-1] if execstarts else ""
    argv = _exec_tokens(execstart)
    if not argv:
        raise Skip("no usable ExecStart")
    argv = _specifiers(argv, unit or name)

    env_pairs = _env_pairs(_get_all(svc, "Environment"))
    if _USER:
        # user mode only, so system re-imports don't change; unknown specifiers
        # stay literal: a value is data, not argv
        env_pairs = _specifiers(env_pairs, unit or name, strict=False)
    env_files, env_file_notes = [], []
    for ef in _get_all(svc, "EnvironmentFile"):
        if ef == "":
            env_files = []
        elif "%" in ef or not ef.lstrip("-").startswith("/"):
            env_file_notes.append("dropped EnvironmentFile=%s" % ef)
        else:
            env_files.append(ef)
    if len(env_files) > 4:
        env_file_notes.append("dropped EnvironmentFile=%s (limit 4)" % " ".join(env_files[4:]))
        env_files = env_files[:4]
    pres = _exec_pre(svc, unit or name)
    # the old spelling of + on every ExecStartPre= (ExecStart= keeps User=)
    if _get_last(svc, "PermissionsStartOnly").lower() in _TRUE and not _USER:
        pres = [("".join(sorted(set(pre + "+"))), pa) for pre, pa in pres]
    # a oneshot runs its ExecStart= lines in turn; a .svc has one exec=. User= is
    # service-wide here, so a privileged last line would take it from the others.
    if stype == "oneshot" and len(execstarts) > 1:
        lead = execstart.strip()
        if re.match(r"[@\-:]*(\+|!(?!!))", lead) and _get_last(svc, "User") not in ("", "root"):
            raise Skip("ExecStart=%s runs as root but the lines before it as User=" % execstart)
        pres += _exec_pre([("ExecStart", v) for v in execstarts[:-1]], unit or name, "ExecStart")
    expand = bool(env_files) and any("$" in a for a in argv[1:] + [w for _, pa in pres for w in pa])
    dropped_args = 0
    env_map = dict(p.split("=", 1) for p in env_pairs)
    # systemd sets these for the daemon, sorted and merged; a value the unit sets
    # wins. Before expansion, or ${STATE_DIRECTORY} counts as unset and is dropped.
    rt_pres, rt_notes, rt_warns, dir_env, later_dirs, config_rw = [], [], [], [], [], []
    dir_keys = []
    for key, sys_base, user_base, var in _EXEC_DIRS:
        d_lines, d_notes, d_warns, d_paths = exec_dir_lines(svc, unit or name, key, sys_base, user_base)
        if key in _NATIVE_DIRS:
            dir_keys += d_lines
        elif d_lines:
            later_dirs.append((key, d_lines))
        rt_notes += d_notes
        rt_warns += d_warns
        if key == "ConfigurationDirectory":   # systemd keeps it writable under ProtectSystem=
            config_rw = [("ReadWritePaths", p) for p in d_paths]
        if d_paths and var not in env_map:
            value = ":".join(sorted(d_paths))
            if key not in _NATIVE_DIRS:   # the engine sets the others
                dir_env.append((var, value))
            env_map[var] = value
    if env_files and "$" in argv[0]:
        exe, _ = _expand_argv(argv[:1], env_map)
        if not exe:
            raise Skip("ExecStart binary path uses a variable from an EnvironmentFile")
        argv = exe + argv[1:]
    if not env_files:
        argv, dropped_args = _expand_argv(argv, env_map)
        if not argv:
            raise Skip("ExecStart is entirely unresolved variables")
        expanded = []
        for pre, pa in pres:
            pa, d = _expand_argv(pa, env_map)
            dropped_args += d
            if pa:
                expanded.append((pre, pa))
        pres = expanded

    argv = _resolve_exe(argv, "ExecStart")
    if len(pres) > 8:
        raise Skip("%d ExecStartPre= lines (limit 8 exec_pre)" % len(pres))
    # Over the limit these warn: they imported before, and the dir may already exist.
    for key, d_lines in later_dirs:
        if len(rt_pres) + len(pres) + len(d_lines) > 8:
            rt_warns.append("%s= not created: no room in the limit of 8 exec_pre lines" % key)
        elif any(len(ln) > 511 for ln in d_lines):
            rt_warns.append("%s= not created: its path is longer than a line (limit 511)" % key)
        else:
            rt_pres = rt_pres + d_lines

    if len(argv) > 63:
        raise Skip("ExecStart= has %d arguments (limit 62)" % (len(argv) - 1))
    env_pairs = list({p.split("=", 1)[0]: p for p in env_pairs}.values())
    if len(env_pairs) > 16:
        raise Skip("Environment= sets %d variables (limit 16)" % len(env_pairs))
    for var, value in dir_env:
        if len(env_pairs) >= 16:
            rt_warns.append("%s not set: Environment= already uses all 16 variables" % var)
        elif len("env=%s=%s" % (var, value)) > 511:
            rt_warns.append("%s not set: its value is longer than a line (limit 511)" % var)
        else:
            env_pairs.append("%s=%s" % (var, value))
    for pre, pa in pres:
        if len(pa) > 32:
            raise Skip("ExecStartPre= has %d words (limit 32)" % len(pa))

    lines = ["name=%s" % name, "exec=%s" % argv[0]]
    for a in argv[1:]:
        lines.append("args=%s" % a)

    for e in env_pairs:
        lines.append("env=%s" % e)
    for ef in env_files:
        lines.append("env_file=%s" % ef)
    if expand:
        lines.append("expand_args=1")
    lines.extend(dir_keys)
    lines.extend(rt_pres)
    for pre, pa in pres:
        lines.append("exec_pre=%s%s" % (pre, " ".join(_cmd_quote(w) for w in pa)))
    wd_note = None
    wd = (_get_last(svc, "WorkingDirectory") or "").strip()
    if wd:
        ign = "-" if wd.startswith("-") else ""
        d = wd[len(ign):]
        try:
            d = _specifiers([d], unit or name)[0]
        except Skip:
            d = ""
        if (d.startswith("/") or d == "~") and len(ign + d) < 256 and "\n" not in d:
            lines.append("working_dir=%s%s" % (ign, d))
        else:
            wd_note = "dropped WorkingDirectory=%s" % wd
    # user mode, and a oneshot that stays active: that one has no process, its
    # ExecStop= is all its stop does (akmods-shutdown, #702). Other system units
    # have always been stopped by SIGTERM alone, and a re-import must not change
    # that. The runner drops to the service's user, so + and ! can't be honoured.
    rae = _get_last(svc, "RemainAfterExit").lower() in _TRUE
    remain = rae and stype == "oneshot" and sock is None
    stop_warns = []
    # ExecStart=+/! runs as root and the .svc drops User= for the whole service,
    # but systemd still gives ExecStop= that user: never run it as root instead
    lead = execstart.strip()
    pfx = lead[:len(lead) - len(lead.lstrip(_EXEC_PREFIX))]
    privileged = "+" in pfx or ("!" in pfx and "!!" not in pfx)
    if (remain and privileged and not _USER
            and ((_get_last(svc, "User") or "root") != "root" or (_get_last(svc, "Group") or "root") != "root"
                 or _get_last(svc, "DynamicUser").lower() in _TRUE)):
        for key in ("ExecStop", "ExecStopPost"):
            for v in _get_all(svc, key):
                if v.strip():
                    stop_warns.append("%s=%s not run: it would run as root, not as the unit's own user; "
                                      "not enforced: %s" % (key, v.strip(), key))
    elif _USER or remain:
        for key, out_key in (("ExecStop", "exec_stop"), ("ExecStopPost", "exec_stop_post")):
            try:
                stops = _exec_pre(svc, unit or name, key, "-")
            except Skip as e:
                stop_warns.append("%s not translated: %s" % (key, e))
                continue
            for pre, pa in stops:
                shown = "%s=%s%s" % (key, pre, " ".join(pa))
                # the runner has no main pid to hand; SIGTERM already does `kill $MAINPID`
                if any("$MAINPID" in w or "${MAINPID}" in w for w in pa):
                    stop_warns.append("%s dropped: $MAINPID has no equivalent" % shown)
                    continue
                pa, lost = _expand_argv(pa, env_map)
                # a variable from EnvironmentFile=: the runner has no such
                # environment, and the command minus a word is another command
                if lost and not _USER:
                    stop_warns.append("%s not run: a variable is not set by Environment=; not enforced: %s" % (shown, key))
                    continue
                if not pa or len(pa) > 32:
                    stop_warns.append("%s dropped: %s" % (shown, "empty after $VAR expansion"
                                                          if not pa else "more than 32 words"))
                    continue
                line = "%s=%s%s" % (out_key, pre, " ".join(_cmd_quote(w) for w in pa))
                if len(line.encode()) > 511:
                    stop_warns.append("%s... not run: over the 511-byte line limit; not enforced: %s" % (shown[:60], key))
                    continue
                lines.append(line)

    else:
        # SIGTERM alone, as above: said out loud, unless the command is that
        # signal to the main process anyway (kill_signal reaches it the same way)
        ks = _signum(_get_last(svc, "KillSignal") or "TERM")
        for key in ("ExecStop", "ExecStopPost"):
            for v in _get_all(svc, key):
                if not v.strip():
                    continue
                try:
                    pa = shlex.split(v.lstrip(_EXEC_PREFIX))
                except ValueError:
                    pa = []
                if key == "ExecStop" and ks and _stop_kill_sig(pa) == ks:
                    continue
                stop_warns.append("%s=%s not run: a system service is stopped by its kill_signal alone; "
                                  "not enforced: %s" % (key, v.strip(), key))

    # ExecReload=: kill -SIG $MAINPID is reload_signal= (no runner fork);
    # anything else runs as exec_reload=, $MAINPID left for PID 1
    reload_warns, has_reload = [], False
    try:
        reloads = _exec_pre(svc, unit or name, "ExecReload", "-")
    except Skip as e:
        reload_warns.append("ExecReload not translated: %s" % e)
        reloads = []
    sigs = [_kill_mainpid_sig(pa) for _, pa in reloads]
    if reloads and all(sigs) and len(set(sigs)) == 1:
        lines.append("reload_signal=%s" % sigs[0])
        has_reload = True
    else:
        renv = dict(env_map, MAINPID="$MAINPID")
        for pre, pa in reloads:
            shown = "ExecReload=%s%s" % (pre, " ".join(pa))
            pa, _ = _expand_argv(pa, renv)
            if not pa or len(pa) > 32:
                reload_warns.append("%s dropped: %s" % (shown, "empty after $VAR expansion"
                                                        if not pa else "more than 32 words"))
                continue
            lines.append("exec_reload=%s%s" % (pre, " ".join(_cmd_quote(w) for w in pa)))
            has_reload = True
    if stype == "notify-reload" and not has_reload:
        rs = _get_last(svc, "ReloadSignal") or "SIGHUP"
        sig = _reload_sig(rs)
        if sig:
            lines.append("reload_signal=%s" % sig)
        else:
            reload_warns.append("ReloadSignal=%s dropped: not a signal reload_signal= takes" % rs)

    life_warns = []
    # schema-init starts no targets, and its shutdown stops every service: a
    # conflict with one (shutdown.target, umount.target, emergency.target) is
    # kept. The activating socket's own Conflicts= counts too
    for src, secs in (("", sections), (".socket", sock or {})):
        clash = [u for u in " ".join(_get_all(secs.get("Unit", []), "Conflicts")).split()
                 if not u.endswith(".target")]
        if clash:
            life_warns.append("Conflicts=%s%s: starting one doesn't stop the other; not enforced: Conflicts"
                              % (" ".join(clash), " (on its .socket)" if src else ""))
    # any other type than oneshot: its exit is supervised as usual
    if rae and stype != "oneshot":
        life_warns.append("RemainAfterExit=yes on Type=%s: the main process's exit is supervised (restart=, "
                     "recovery), not left active; not enforced: RemainAfterExit" % (stype or "simple"))
    if stype == "oneshot":
        lines.append("oneshot=1")
        if remain:
            lines.append("remain_after_exit=1")
    elif stype in ("notify", "notify-reload"):
        lines.append("notify=1")
        # main_pid_notify: user mode only, like exec_stop: a system re-import
        # must not change which pid PID 1 supervises
        na = _get_last(svc, "NotifyAccess").lower()
        lines.append("notify_access=%s" % ("all" if na == "all" else "main"))
        if _USER and na == "all":
            lines.append("main_pid_notify=1")
        elif na == "all":
            life_warns.append("NotifyAccess=all: MAINPID= from another process not honoured, PID 1 keeps "
                         "supervising the pid it started; not enforced: NotifyAccess")
        elif na == "exec":
            life_warns.append("NotifyAccess=exec: messages from a control process (ExecStartPre= and the like) are "
                              "refused, only the main process may notify; not enforced: NotifyAccess")
        elif na == "none":
            life_warns.append("NotifyAccess=none on a notify unit: systemd forces main, so does this import "
                              "(notify_access=main); not enforced: NotifyAccess")
    elif _get_last(svc, "NotifyAccess").lower() not in ("", "none"):
        # systemd hands NOTIFY_SOCKET to any type with it (STATUS=, MAINPID=)
        life_warns.append("NotifyAccess=%s on Type=%s: no notify socket without Type=notify; "
                          "not enforced: NotifyAccess" % (_get_last(svc, "NotifyAccess"), stype or "simple"))
    if stype == "dbus":
        lines.append("ready_bus_name=%s" % busname)
    elif stype == "forking":
        lines.append("pid_file=%s" % pidfile)

    # systemd defaults Restart=no; always is schema-init's default, the
    # on-* ones are restart= (audit 4.2)
    restart = _get_last(svc, "Restart").lower()
    restart_warns = []
    if restart in ("", "no"):
        lines.append("no_restart=1")
    else:
        if restart in ("on-success", "on-failure", "on-abnormal", "on-abort", "on-watchdog"):
            lines.append("restart=%s" % restart)
        elif restart != "always":
            # systemd ignores a bad assignment and keeps its default, no
            restart_warns.append("Restart=%s is not a Restart= value: systemd keeps Restart=no" % restart)
            lines.append("no_restart=1")
        rsec = _timespan_sec(_get_last(svc, "RestartSec"))
        if rsec:
            lines.append("restart_sec=%d" % min(rsec, 3600))
    # KillMode= (audit 4.3): unset keeps schema-init's own stop; explicit values map
    km = _get_last(svc, "KillMode").lower()
    if km in ("control-group", "mixed", "process"):
        lines.append("kill_mode=%s" % km)
    elif km == "none":
        restart_warns.append("KillMode=none mapped to kill_mode=process (the main process still gets the stop signal)")
        lines.append("kill_mode=process")
    elif km:
        restart_warns.append("KillMode=%s dropped: not a KillMode= value" % km)
    for key, out_key in (("KillSignal", "kill_signal"), ("FinalKillSignal", "final_kill_signal")):
        v = _get_last(svc, key)
        if not v:
            continue
        u = v.upper()
        # what the .svc parser takes: names, or 1-64 but STOP (19)
        if (v.isdigit() and 1 <= int(v) <= 64 and int(v) != 19) or \
                (not v.isdigit() and (u[3:] if u.startswith("SIG") else u) in _EXIT_SIGS):
            lines.append("%s=%s" % (out_key, v))
        else:
            restart_warns.append("%s=%s dropped: not a signal schema-init knows" % (key, v))
    for key, out_key in (("SuccessExitStatus", "success_exit_status"),
                         ("RestartPreventExitStatus", "restart_prevent_exit_status")):
        toks = " ".join(_get_all(svc, key)).split()
        good = [t for t in toks if _exit_status_tok(t)]
        if len(good) != len(toks):
            restart_warns.append("%s: dropped %s" % (key, " ".join(t for t in toks if t not in good)))
        if good:
            lines.append("%s=%s" % (out_key, " ".join(good)))

    named_user = user = _get_last(svc, "User")
    # ExecStart=! / + run the main process as root whatever User= says (F44 GA
    # chrony: User=chrony + ExecStart=!, the daemon drops privileges itself)
    # (!! is only the fallback for kernels without ambient caps; F44 has them)
    if privileged:
        user = ""
    amb, amb_warns = _ambient_caps(svc)
    # DynamicUser= runs as an allocated uid (or the static User=, which wins),
    # never root; schema-user's services already run as the user
    dynamic = not privileged and not _USER and _get_last(svc, "DynamicUser").lower() in _TRUE
    if dynamic and (not user or user == "root"):
        lines.append("dynamic_user=1")
        if amb:
            lines.append("ambient_caps=%s" % ",".join(amb))
    elif user and user != "root":
        lines.append("user=%s" % user)
        # ambient only: keep_caps= with user= fails initgroups unless
        # CAP_SETUID/CAP_SETGID are kept, and the engine widens the bounding
        # set for ambient caps on its own
        if amb:
            lines.append("ambient_caps=%s" % ",".join(amb))
    else:
        lines.append("needs_root=1")
        if amb:
            rt_notes.append("dropped AmbientCapabilities= (runs as root)")
    # Group= overrides the primary gid; ExecStart=!/+ keeps root's gid too.
    # Dropped only when it names what the process would get anyway. Never in
    # user mode: schema-user cannot setgid, so group= would fail every start.
    group = "" if privileged or _USER else _get_last(svc, "Group")
    if group and group != (_primary_group(user) if user and user != "root" else "root"):
        lines.append("group=%s" % group)
    if dynamic and user and user != "root":
        lines.append("dynamic_user=1")
    if not privileged and not _USER:
        supp = []
        for v in _get_all(svc, "SupplementaryGroups"):
            supp = supp + v.split() if v.strip() else []
        if len(supp) > 16:
            rt_notes.append("SupplementaryGroups= past 16 dropped: %s" % " ".join(supp[16:]))
            supp = supp[:16]
        if supp:
            lines.append("supplementary_groups=%s" % " ".join(supp))
    elif _get_last(svc, "SupplementaryGroups"):
        rt_notes.append("dropped SupplementaryGroups= (%s)" % ("user services run as the user" if _USER
                        else "ExecStart=!/+ runs as root"))

    lines.append("critical=0")

    hard, warns = _hardening(svc + config_rw)
    joins = _get_last(sections.get("Unit", []), "JoinsNamespaceOf")
    if joins and "private_network=1" in hard:
        warns.append("JoinsNamespaceOf=%s: private_network gives this service its own netns, "
                     "not that unit's" % joins)
    if "+" in pfx:
        # + is full privileges: systemd skips the sandbox too, not just User=.
        # The sandbox is service-wide here, so plain ExecStartPre lines that
        # systemd still confines keep it for all.
        if any("+" not in pre for pre, _ in pres):
            warns.append("ExecStart=+ main process kept the sandbox: plain ExecStartPre lines need it")
        else:
            hard = [ln.split("=", 1)[0] + "=0" for ln in hard if not ln.startswith("rw_path=")]
            warns = ["ExecStart=+ runs unsandboxed: hardening directives dropped"
                     " (SocketBind kept; exec_pre lines are not bind-restricted)"]
    seen_plain = False
    for pre, _ in pres:
        if "+" not in pre:
            seen_plain = True
        elif seen_plain:
            warns.append("ExecStartPre order changed: '+' lines run before the others")
            break
    if dynamic:
        # what DynamicUser= implies is left to the engine's dynamic_user=1,
        # unless the unit spells the directive out
        implied = {"no_new_privs": "NoNewPrivileges", "private_tmp": "PrivateTmp",
                   "protect_system": "ProtectSystem", "protect_home": "ProtectHome"}
        hard = [ln for ln in hard if ln.split("=", 1)[0] not in implied
                or _get_last(svc, implied[ln.split("=", 1)[0]])]
    lines.extend(hard)
    # + with no plain ExecStartPre runs unsandboxed under systemd: no filter
    if not ("+" in pfx and all("+" in pre for pre, _ in pres)):
        sc, sc_warns = _seccomp(svc)
        lines.extend(sc)
        warns.extend(sc_warns)
        # schema-user can't drop from the bounding set (no CAP_SETPCAP)
        if not _USER:
            bc, bc_warns = _bounding_caps(svc, amb if any(ln.startswith("ambient_caps=") for ln in lines) else [])
            lines.extend(bc)
            warns.extend(bc_warns)
    sched, sched_warns = _scheduling(svc)
    lines.extend(sched)
    warns.extend(sched_warns)
    # after the + handling: systemd enforces SocketBind on the cgroup, + or not;
    # here only the main process is confined
    warns.extend(stop_warns + life_warns)
    warns.extend(reload_warns)
    warns.extend(restart_warns)
    warns.extend(amb_warns + rt_warns)
    if "@" in pfx:
        warns.append("ExecStart=@ custom argv[0] not kept: the program sees its own path")
    warns.extend(_unenforced_warns(svc, named_user, privileged, "+" in pfx))
    misc, misc_warns = _misc_losses(name, sections, svc)
    lines.extend(misc)
    warns.extend(misc_warns)
    # systemd still hands *Directory= to User=/Group= under ExecStart=!/+, while
    # the process runs as root (chrony on Debian/Ubuntu)
    owned = False
    for k in _NATIVE_DIRS:
        cur = []
        for v in _get_all(svc, k):
            cur = cur + v.split() if v.strip() else []   # an empty value clears, as in exec_dir_lines
        owned = owned or bool(cur)
    g = _get_last(svc, "Group")
    if privileged and not _USER and owned and ((named_user and named_user != "root") or g):
        lines.append("dir_owner=%s%s" % (named_user or "root", ":" + g if g else ""))
    if _USER and stype in ("notify", "notify-reload"):
        # Quadlet's [X-Container] Image= says where podman's options end;
        # the check runs on READY=1, so only notify units can have it
        xc = sections.get("X-Container", [])
        image = _get_last(xc, "Image")
        try:
            exec_words = len(shlex.split(_get_last(xc, "Exec")))
        except ValueError:
            exec_words = -1
        vl, vl_warns = podman_limit_lines(argv, image, exec_words) if exec_words >= 0 else \
            ([], ["podman limits not verified: X-Container Exec= not understood"])
        lines.extend(vl)
        warns.extend(vl_warns)
    sb, sb_warns = socket_bind_lines(svc)
    lines.extend(sb)
    warns.extend(sb_warns)
    lim, lim_warns = limit_lines(svc)
    lines.extend(lim)
    warns.extend(lim_warns)
    cg, cg_warns = cgroup_lines(svc)
    lines.extend(cg)
    warns.extend(cg_warns)
    lines.extend(condition_lines(sections))
    deps, dep_notes = dep_lines(name, sections, known)
    # user services start after login, with fstab long mounted
    if _get_all(sections.get("Unit", []), "RequiresMountsFor") and not _USER and "dep=mount-fstab" not in deps:
        warns.append("RequiresMountsFor= not held: no mount-fstab service to wait for")
    lines.extend(deps)
    order, order_notes = order_lines(name, sections, known, deps)
    lines.extend(order)
    dep_notes = dep_notes + order_notes
    if known and not _USER:
        unmet = unmet_deps(name, sections, known)
        if unmet:
            warns.append("needs %s, which has no service here: it may fail without it" % " ".join(unmet))
    pod = _get_last(sections.get("X-Container") or [], "Pod")
    if pod and not any(l.startswith("bind=") for l in lines):
        # no bind= written (system mode, or its pod unit not imported): a pod
        # restart leaves it down, so say so
        warns.append("Pod=%s: stopping or restarting the pod does not restart this "
                     "container here; start it again with schema-ctl --user start %s"
                     % (pod, name))

    sock_notes = []
    if sock is not None:
        sl, sock_notes = socket_lines(sock)
        lines.extend(sl)
        if lazy:
            lines.append("listen_lazy=1")

    wd = _get_last(svc, "WatchdogSec")
    if wd:
        sec = _timespan_sec(wd)
        if sec is None:
            warns.append("WatchdogSec=%s unrecognised, no service watchdog" % wd)
        elif sec > 0 and stype in ("notify", "notify-reload"):
            if sec > 86400:   # the engine refuses the service above a day
                warns.append("WatchdogSec=%s above 1d, capped at 86400" % wd)
                sec = 86400
            lines.append("watchdog_sec=%d" % sec)
        elif sec > 0:
            warns.append("WatchdogSec= without Type=notify has no socket to pet over, dropped")

    lines_s, warns_s = _start_limits(sections, svc, stype, "no_restart=1" not in lines, lines)
    lines.extend(lines_s)
    warns.extend(warns_s)

    # TimeoutStopSec= (or TimeoutSec=, which sets start and stop; the later of
    # the two wins, as in systemd) is how long systemd waits after SIGTERM;
    # schema-init's shutdown grace is 3 s unless stop_timeout_sec= says
    # otherwise, capped at 300.
    skey, stop = "", ""
    for k, v in svc:
        if k in ("TimeoutStopSec", "TimeoutSec"):
            skey, stop = k, v
    if stop:
        sec = _timespan_sec(stop)
        if stop.strip().lower() == "infinity" or sec == 0:
            lines.append("stop_timeout_sec=300")
            warns.append("%s=%s (no limit) capped at 300 s" % (skey, stop))
        elif sec is None:
            warns.append("%s=%s unrecognised, default stop grace" % (skey, stop))
        elif sec > 300:
            lines.append("stop_timeout_sec=300")
            warns.append("%s=%s capped at 300 s" % (skey, stop))
        else:
            lines.append("stop_timeout_sec=%d" % sec)
    else:
        # Quadlet's stop commands wait podman's StopTimeout= (default 10 s)
        # before SIGKILL: podman rm -f (containers), pod stop --time=N (pods),
        # kube down (kube). 3 s would cut them short and leave debris (a pod
        # left Exited, its pod rm never reached). An explicit --time/-t in a
        # stop command (drop-in, hand-written unit) counts too; the larger wins.
        q = next((sections[k] for k in ("X-Container", "X-Pod", "X-Kube") if sections.get(k) is not None), None)
        st = None
        if q is not None:
            raw = _get_last(q, "StopTimeout")
            st = _timespan_sec(raw) if raw else 10
            if st is None:
                warns.append("StopTimeout=%s unrecognised, podman's 10 s assumed" % raw)
                st = 10
        # systemd's default TimeoutStopSec=: the stop command is the unit's real
        # work. Less for a user's: schema-logind ends the session after 20 s
        if remain and any(ln.startswith(("exec_stop=", "exec_stop_post=")) for ln in lines):
            st = max(st or 0, 10 if _USER else 85)
        # user mode runs exec_stop on every service (see above)
        for k in ("ExecStop", "ExecStopPost") if _USER else ():
            for v in _get_all(svc, k):
                toks = v.split()
                if not any(os.path.basename(t) == "podman" for t in toks[:2]):
                    continue
                for i, t in enumerate(toks):
                    m = re.fullmatch(r"(?:--time|-t)=(\d+)", t)
                    if m or (t in ("--time", "-t") and i + 1 < len(toks) and toks[i + 1].isdigit()):
                        st = max(st or 0, int(m.group(1) if m else toks[i + 1]))
        if st is not None:
            lines.append("stop_timeout_sec=%d" % min(st + 5, 300))

    # [Install] presence is why the unit was queued; note if it's missing.
    notes = []
    if dropped_args:
        notes.append("dropped %d unresolved $VAR arg(s)" % dropped_args)
    if not inst and sock is None:
        notes.append("no [Install] section")
    notes += env_file_notes
    notes += rt_notes
    notes += dep_notes
    notes += ["socket: " + n for n in sock_notes]
    if wd_note:
        notes.append(wd_note)
    if notes:
        lines.insert(0, "# schema-import: " + "; ".join(notes))
    for w in reversed(warns):
        lines.insert(0, "%s%s" % (WARN_PREFIX, w))

    _check_line_len(lines)
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Filesystem drain (impure) — thin wrapper around the core above.
# ---------------------------------------------------------------------------

def _root():
    return os.environ.get("MIGRATE_ROOT") or "/"


def state_dir():
    e = os.environ.get("SCHEMA_STATE_DIR")
    return e if e else os.path.join(_root(), "var/lib/schema-init")


_out_dir = None   # --out: where the drain writes; everything it reads stays live


def _out_path(p):
    return os.path.join(_out_dir, os.path.basename(p)) if _out_dir else p


def svc_dir():
    e = os.environ.get("SCHEMA_SVC_DIR")
    return e if e else os.path.join(_root(), "etc/schema-init/services")


def queue_path():
    return os.path.join(state_dir(), "pending.list")


def _unit_dirs():
    r = _root()
    if _USER:
        dirs = [os.path.join(_USER["config"], "systemd/user"),
                os.path.join(r, "etc/systemd/user")]
        if _USER["runtime"]:
            dirs.append(os.path.join(_USER["runtime"], "systemd/user"))
        dirs += [os.path.join(r, "run/systemd/user"), os.path.join(_USER["data"], "systemd/user")]
        dirs += [os.path.join(r, d) for d in _USER_SYS_DIRS]
        g = _generator_root()
        if g:
            # systemd.unit(5) user search path: early beats config, normal
            # sits right after /run/systemd/user, late comes last
            dirs.insert(0, os.path.join(g, "early"))
            dirs.insert(dirs.index(os.path.join(r, "run/systemd/user")) + 1, os.path.join(g, "normal"))
            dirs.append(os.path.join(g, "late"))
        return dirs
    return [os.path.join(r, d.lstrip("/")) for d in (
        "etc/systemd/system", "run/systemd/system",
        "usr/lib/systemd/system", "lib/systemd/system")]


_private_src = False    # a source of the unit in hand isn't world-readable


def _note_private(path):
    # the directories count too: a 0644 file in a 0700 dir is meant to be private
    global _private_src
    try:
        root, p = os.path.realpath(_root()), os.path.realpath(path)
        private = not os.stat(p).st_mode & stat.S_IROTH
        while not private:
            p = os.path.dirname(p)
            if p in (root, "/"):
                break
            private = not os.stat(p).st_mode & stat.S_IXOTH
        _private_src = _private_src or private
    except OSError:
        pass


class Untrusted(OSError):
    pass


# What the drain translates runs as root, and the drain itself runs as root
# from rpm triggers: read a unit or drop-in only if the file it resolves to
# is regular and it and every directory above it are root's and writable by
# no one else -- the template runner's and the .svc loader's rule. Opened
# without following a link at the checked path, then fstat'd: a file swapped
# in after the walk doesn't match. Under MIGRATE_ROOT (tests, an offline
# tree) the euid counts as root and the walk stops there. User mode reads
# the user's own files, as before.
def _read_root_file(path):
    if _USER:
        with open(path) as f:
            return f.read()
    test = _root() != "/"

    def ok(st):
        return not st.st_mode & 0o022 and (st.st_uid == 0 or (test and st.st_uid == os.geteuid()))

    top, real = os.path.realpath(_root()), os.path.realpath(path)
    leaf = os.stat(real)
    if not stat.S_ISREG(leaf.st_mode):
        raise Untrusted(errno.EPERM, "not a regular file: %s" % real)
    p = real
    while True:
        if not ok(os.stat(p)):
            raise Untrusted(errno.EPERM, "not root-owned, or writable by others: %s" % p)
        if p in (top, "/"):
            break
        p = os.path.dirname(p)
    fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd) as f:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != (leaf.st_dev, leaf.st_ino) or not ok(st):
            raise Untrusted(errno.EPERM, "replaced while it was read: %s" % real)
        return f.read()


# drop-in text in systemd's order for the unit known by these names; a
# same-named file higher up hides the rest
def _dropin_text(names):
    drop = {}
    for d in _unit_dirs():
        for name in names:
            dd = os.path.join(d, name + ".d")
            try:
                for e in os.listdir(dd):
                    if e.endswith(".conf"):
                        drop.setdefault(e, os.path.join(dd, e))
            except OSError:
                continue
    text = ""
    for e in sorted(drop):
        if _masked(drop[e]):
            continue        # a /dev/null link or empty file masks that drop-in
        _note_private(drop[e])
        try:
            text += "\n" + _read_root_file(drop[e])
        except Untrusted:
            raise           # half a unit is worse than none: refuse it all
        except OSError:
            pass
    return text


# The unit as systemd sees it. A masked unit stays masked (empty) whatever its
# drop-ins say; an alias shares the drop-ins of the file it points to.
def read_unit(path):
    _note_private(path)
    if _masked(path):
        return ""           # /dev/null or empty, which is what reading it gave
    text = _read_root_file(path)
    return text + _dropin_text(dict.fromkeys((os.path.basename(path), os.path.basename(os.path.realpath(path)))))


# systemd's unit name characters, plus + (some packages use it). Names reach
# output paths and, for runit, an sh -c line.
_NAME_OK = re.compile(r"[A-Za-z0-9:_.\\@+-]+")


def _name_ok(name):
    return bool(_NAME_OK.fullmatch(name)) and not name.startswith(".")


# 0600 when a source was: Environment= secrets in it are copied here. The old
# file is replaced, not rewritten, or --force would keep its mode.
def _write_output(path, body, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(body)
        os.fchmod(f.fileno(), mode if mode is not None else 0o600 if _private_src else 0o644)
    os.replace(tmp, path)


# First line of every system .svc the drain writes, with an FNV-1a hash of the
# rest. The systemctl shim's disable deletes a file whose hash still matches and
# only renames one that doesn't (hand-written, or tuned since) to .svc.disabled.
SYS_MARK = "# generated by schema-import fnv="


def _stamped(body):
    h = 0xcbf29ce484222325
    for b in body.encode():
        h = ((h ^ b) * 0x100000001b3) & 0xFFFFFFFFFFFFFFFF
    return "%s%016x\n%s" % (SYS_MARK, h, body)


def _svc_masked(out):
    # `systemctl mask` left this twin: never regenerated, --force or not
    return os.path.exists(out + ".masked")


def find_unit(name):
    """Locate a unit file by bare or .service name; None if not found."""
    cands = [name] if name.endswith(".service") else [name + ".service", name]
    for d in _unit_dirs():
        for c in cands:
            p = os.path.join(d, c)
            if os.path.exists(p):
                return p
    return None


def _read_queue():
    try:
        # the shim queues whatever it was given: bad bytes become a name that isn't found
        with open(queue_path(), errors="backslashreplace") as f:
            return [ln.strip() for ln in f if ln.strip()]
    except FileNotFoundError:
        return []


def skip_stub(name, path, reason, text):
    """A <name>.svc.skipped note for a unit we refused to translate: why, and
    the unit itself, so the admin can write the .svc by hand. PID 1 loads only
    *.svc, so the stub is inert."""
    lines = ["# schema-import skipped %s: %s" % (name, reason),
             "# Write %s.svc by hand if it should run under schema-init." % name,
             "# Original unit (%s):" % path, "#"]
    lines += ["# " + ln if ln else "#" for ln in text.splitlines()]
    return "\n".join(lines) + "\n"


def _timer_for(name):
    """The .timer that starts name.service (same name or Unit=), if any."""
    return _activator_for(name, ".timer", "Timer")


def _activator_for(name, suffix, section):
    for d in _unit_dirs():
        try:
            entries = os.listdir(d)
        except OSError:
            continue
        for e in entries:
            if not e.endswith(suffix) or "@" in e:
                continue
            if e == name + suffix:
                return e
            try:
                with open(os.path.join(d, e)) as f:
                    t = parse_unit(f.read())
            except (OSError, ValueError):
                continue
            if _get_last(t.get(section, []), "Unit") == name + ".service":
                return e
    return None


def _unit_enabled(unit, dirs=None):
    import glob
    return any(glob.glob(os.path.join(d, "*.wants", unit))
               for d in (dirs if dirs is not None else _unit_dirs()[:2]))


def _service_enabled(name):
    """name.service has a .wants/ symlink of its own (systemd enabled it)."""
    return _unit_enabled(name + ".service")


# systemd listens on a same-name socket only when it is enabled, queued with
# the service, or pulled in by it; a disabled one (Debian's ssh.socket) is
# just a file, and attaching it makes PID 1 hold the daemon's own port.
# Every unit dir: vendor wants/ (/usr/lib/systemd/user/sockets.target.wants)
# enable too.
def _socket_used(name, sections, queued):
    sock = name + ".socket"
    if sock in queued or _unit_enabled(sock, _unit_dirs()):
        return True
    # Sockets= is the service claiming it. Not Also=: that only acts at enable time,
    # and an enabled Also= socket is already in a wants/ dir.
    keys = [("Unit", k) for k in ("Requires", "Wants", "BindsTo", "Requisite")] + \
        [("Service", "Sockets")]
    return any(sock in v.split() for sec, k in keys for v in _get_all(sections.get(sec, []), k))


_RECLAIMED = ("systemd-", "dbus", "NetworkManager-wait-online")


def enabled_units():
    """Every service/timer/socket systemd enabled into a target, minus the
    pieces schema-init itself replaces and template instances."""
    import glob
    out = []
    for p in sorted(glob.glob(os.path.join(_unit_dirs()[0], "*.target.wants", "*"))):
        u = os.path.basename(p)
        if not u.endswith((".service", ".timer", ".socket")) or "@" in u \
                or u.startswith(_RECLAIMED) or u in out:
            continue
        # systemctl disable leaves systemd's link and saves a hand-written .svc as
        # .disabled: the owner turned it off here, whatever systemd still says
        base = u.rsplit(".", 1)[0]
        svc = os.path.join(svc_dir(), _UNIT_ALIAS.get(base, base) + ".svc")
        if os.path.exists(svc + ".disabled") and not os.path.exists(svc):
            continue
        out.append(u)
    return with_deps(out)


def _unit_tokens(sections, section, key):
    return " ".join(_get_all(sections.get(section, []), key)).split()


# The name to import a dep under, or None. Resolved first: an alias walks past
# every name check (syslog.service -> rsyslog.service, messagebus.service ->
# dbus-broker.service) and would start a second owner of /dev/log or the bus.
def _pulled_in(unit):
    if not unit.endswith((".service", ".socket", ".timer")) or "@" in unit or not _name_ok(unit):
        return None
    path = find_unit(unit)
    if not path or _masked(path):
        return None
    real = os.path.basename(os.path.realpath(path))
    base = real.rsplit(".", 1)[0]
    if "@" in real or real.startswith(_RECLAIMED) or base in _UNIT_ALIAS or _denied(base):
        return None
    return real


# units plus what systemd would start along with them: a service's Requires=,
# BindsTo= and Wants=. A socket or timer brings its own, but only the hard deps of
# the service it activates, whose Wants= wait for its first activation.
def with_deps(units):
    out, seen, queue = list(units), set(units), list(units)
    dirs = _unit_dirs()
    while queue:
        u = queue.pop(0)
        if u.startswith((INITD, SV)) or not _name_ok(u):   # import_one reports a bad name
            continue
        path = find_unit(u)
        if not path:
            continue
        try:
            sections = parse_unit(read_unit(path))
            follow = []
            for key in ("Requires", "BindsTo", "Wants"):
                follow += _unit_tokens(sections, "Unit", key)
            if u.endswith((".socket", ".timer")):
                sec, key = ("Socket", "Service") if u.endswith(".socket") else ("Timer", "Unit")
                target = _get_last(sections.get(sec, []), key) or u.rsplit(".", 1)[0] + ".service"
                tpath = find_unit(target) if _name_ok(target) else None
                if tpath:
                    tsections = parse_unit(read_unit(tpath))
                    for key in ("Requires", "BindsTo"):
                        follow += _unit_tokens(tsections, "Unit", key)
        except (OSError, ValueError):
            continue
        for w in follow + _wants_dir_units(dirs, u):
            if w in seen:
                continue
            seen.add(w)
            real = _pulled_in(w)
            # a timer's .svc is the timer job: its service must not replace it
            if real and real not in out and not (real.endswith(".service") and real[:-8] + ".timer" in out):
                seen.add(real)
                out.append(real)
                queue.append(real)
    return out


_INTERPRETERS = {"sh", "bash", "dash", "env", "python3", "python", "perl", "true", "busybox"}


def _exec_owner(body, out):
    """Another long-running .svc already running this daemon's binary
    (usr-merge aliases resolved), or None. Oneshots and timers share binaries
    with daemons legitimately."""
    def real(exe):
        return os.path.realpath(os.path.join(_root(), exe.lstrip("/")))

    def daemon(lines):
        return not any(ln.startswith(("oneshot=1", "on_calendar=", "on_boot_sec=", "on_active_sec="))
                       for ln in lines)

    exe = next((ln[5:] for ln in body.splitlines() if ln.startswith("exec=")), None)
    if not exe or os.path.basename(exe) in _INTERPRETERS or not daemon(body.splitlines()):
        return None
    mine = real(exe)
    try:
        entries = sorted(os.listdir(svc_dir()))
    except OSError:
        return None
    for e in entries:
        p = os.path.join(svc_dir(), e)
        if not e.endswith(".svc") or p == out:
            continue
        try:
            with open(p) as f:
                olines = f.read().splitlines()
        except (OSError, ValueError):
            continue
        other = [ln[5:].strip() for ln in olines if ln.startswith("exec=")]
        if other and daemon(olines) and real(other[-1]) == mine:
            return e
    return None


_TIMER_KEYS = ("on_calendar=", "on_boot_sec=", "on_active_sec=")


def _svc_graph():
    """{name: (deps, is_timer)} for the .svc files in the service dir."""
    g = {}
    try:
        entries = os.listdir(svc_dir())
    except OSError:
        return g
    for e in entries:
        if not e.endswith(".svc"):
            continue
        try:
            with open(os.path.join(svc_dir(), e)) as f:
                lines = f.read().splitlines()
        except (OSError, ValueError):
            continue
        g[e[:-4]] = ([ln[4:].strip() for ln in lines if ln.startswith("dep=")],
                     any(ln.startswith(_TIMER_KEYS) for ln in lines))
    return g


def _known_svcs(queued):
    """Schema services a dep= may name: the .svc files there, plus the units
    being imported in the same drain. A timer's .svc is the timer job, never
    something to wait on."""
    g = _svc_graph()
    known = {n for n, (_, timer) in g.items() if not timer}
    for q in queued:
        if not q.endswith(".timer"):
            known.add(re.sub(r"\.(service|socket)$", "", q.rsplit("/", 1)[-1]))
    return known


def _drop_cycles(name, body):
    """Drop each dep= of name's body that would close a dependency loop with
    the .svc files already written: PID 1 refuses to boot a cyclic graph."""
    g = _svc_graph()
    g[name] = ([], False)
    kept, dropped = [], []
    for ln in body.splitlines():
        if not ln.startswith("dep="):
            kept.append(ln)
            continue
        d = ln[4:]
        seen, stack, loop = set(), [d], False
        while stack and not loop:
            n = stack.pop()
            if n == name:
                loop = True
            elif n not in seen:
                seen.add(n)
                stack.extend(g.get(n, ([], False))[0])
        if loop:
            dropped.append(d)
        else:
            kept.append(ln)
            g[name][0].append(d)
    if dropped:
        kept.insert(0, "# schema-import: dropped dep on %s (would make a dependency loop)"
                    % " ".join(dropped))
    return "\n".join(kept) + "\n"


INITD = "/etc/init.d/"
LSB_DEPS = {"$local_fs": "mount-fstab", "$remote_fs": "mount-fstab", "$syslog": "journal-sink",
            "$network": "network-manager", "$time": "chrony", "udev": "udevd", "eudev": "udevd",
            "ssh": "sshd", "procps": "sysctl"}
OWNED = "its binary already runs as"


def initd_dir():
    return os.path.join(_root(), INITD.lstrip("/"))


def lsb_header(text):
    """Key -> value of the script's ### BEGIN INIT INFO block."""
    hdr, inside = {}, False
    for ln in text.splitlines():
        s = ln.strip()
        if s == "### BEGIN INIT INFO":
            inside = True
        elif s == "### END INIT INFO":
            break
        elif inside and s.startswith("#") and ":" in s:
            k, v = s.lstrip("# ").split(":", 1)
            hdr[k.strip()] = v.strip()
    return hdr


def lsb_to_svc(name, text, known=None):
    """An init script with no systemd unit, run the way sysvinit runs it:
    `start` once, no supervision (a pid_file would restart-loop a script its
    /etc/default turns off)."""
    deps = []
    for d in lsb_header(text).get("Required-Start", "").split():
        svc = LSB_DEPS.get(d) or _UNIT_ALIAS.get(d, d)
        if svc != name and svc not in deps and (known is None or svc in known):
            deps.append(svc)
    lines = ["# schema-import: from %s%s (init script; no usable systemd unit)" % (INITD, name),
             "name=" + name, "exec=" + INITD + name, "args=start", "oneshot=1", "needs_root=1"]
    dl, notes = _cap_deps(deps)
    lines += ["# schema-import: " + n for n in notes] + dl
    return "\n".join(lines) + "\n"


def _import_lsb(name, force, queued):
    out = os.path.join(svc_dir(), name + ".svc")
    if _svc_masked(out):
        return ("masked", out)
    if os.path.exists(out) and not force:
        return ("exists", out)
    path = os.path.join(initd_dir(), name)
    _note_private(path)
    try:
        with open(path) as f:
            text = f.read()
    except FileNotFoundError:
        return ("not-found", INITD + name)
    except OSError as e:
        return ("error", str(e))
    denied = _denied(name)
    if denied:
        return ("skipped", (denied, skip_stub(name, path, denied, text), out))
    body = _drop_cycles(name, lsb_to_svc(name, text, _known_svcs(queued)))
    return ("imported", (out, body))


def _runlevel():
    try:
        with open(os.path.join(_root(), "etc/inittab")) as f:
            for ln in f:
                if ln.lstrip().startswith("#"):
                    continue
                p = ln.split(":")
                if len(p) >= 3 and p[2] == "initdefault":
                    return p[1]
    except OSError:
        pass
    return "2"


def _runnable_unit(unit):
    """unit has an ExecStart and an [Install] target boot pulls it into. A
    masked unit (-> /dev/null) reads empty: Debian masks it when the init
    script is the real thing. A unit with no WantedBy=/RequiredBy= is started
    by something else on systemd (udev, a socket, D-Bus), so the init script,
    with its own checks, is what sysvinit actually runs."""
    p = find_unit(unit)
    if not p:
        return False
    try:
        sec = parse_unit(read_unit(p))
    except (OSError, ValueError):
        return False
    inst = sec.get("Install", [])
    return bool(_get_last(sec.get("Service", []), "ExecStart")) and \
        bool(_get_last(inst, "WantedBy") or _get_last(inst, "RequiredBy"))


def rc_units(skip=()):
    """What sysvinit starts in the default runlevel (/etc/rcN.d S links): the
    same-named systemd unit where the package ships one, else the init script
    itself (INITD + name). skip: script names to leave out."""
    d = os.path.join(_root(), "etc/rc%s.d" % _runlevel())
    try:
        links = sorted(os.listdir(d))
    except OSError:
        return []
    out = []
    for ln in links:
        m = re.match(r"S\d\d(.+)$", ln)
        if not m or m.group(1) in skip:
            continue
        script = m.group(1)
        item = script + ".service" if _runnable_unit(script + ".service") else INITD + script
        if item not in out:
            out.append(item)
    return out


SV = "/etc/sv/"
RUNSVDIR = "etc/runit/runsvdir/default"
runit_after = None
RUNIT_READY = {"dbus": "ready_path=/run/dbus/system_bus_socket"}


def runit_units(skip=()):
    """What runit starts at boot: the services the default runsvdir links to
    in /etc/sv, minus those with a down file. skip: service names to leave out."""
    d = os.path.join(_root(), RUNSVDIR)
    try:
        links = sorted(os.listdir(d))
    except OSError:
        return []
    out = []
    for n in links:
        p = os.path.join(d, n)
        t = os.readlink(p) if os.path.islink(p) else os.path.join("/", RUNSVDIR, n)
        t = os.path.normpath(t if t.startswith("/") else os.path.join("/", RUNSVDIR, t))
        name = os.path.basename(t)
        if os.path.dirname(t) + "/" != SV:
            print("runit: %s -> %s is outside %s, not imported" % (n, t, SV), file=sys.stderr)
            continue
        if name in skip or SV + name in out or os.path.exists(os.path.join(_root(), t.lstrip("/"), "down")):
            continue
        out.append(SV + name)
    return out


def runit_to_svc(name, text, known=None, after=None, check=False):
    """A runit service run the way runsv runs it: ./run from its own directory,
    restarted when it dies. `sv check X` / `sv start X` lines become dep=X;
    after: the service standing in for runit's stage 1, which all of them wait for.
    Ready as soon as it runs, as `sv check` sees it, unless it has a ./check
    script: then a known readiness signal, else one second."""
    deps = [after] if after and after != name else []
    for m in re.finditer(r"\bsv\s+(?:-\S+\s+(?:\d+\s+)?)*(?:check|start|status|up)\s+([^\s;|&)]+)", text):
        d = m.group(1).rstrip("/").rsplit("/", 1)[-1]
        if d != name and d not in deps and (known is None or d in known):
            deps.append(d)
    lines = ["# schema-import: from %s%s (runit)" % (SV, name),
             "name=" + name, "exec=/bin/sh", "args=-c",
             "args=cd %s%s && exec ./run" % (SV, name), "needs_root=1"]
    if not check:
        lines.append("stable_secs=0")
    elif name in RUNIT_READY:
        lines.append(RUNIT_READY[name])
    else:
        lines += ["# schema-import: %s%s/check not translated; ready after 1 s" % (SV, name),
                  "stable_secs=1"]
    dl, notes = _cap_deps(deps)
    lines += ["# schema-import: " + n for n in notes] + dl
    return "\n".join(lines) + "\n"


def _import_runit(name, force, queued):
    out = os.path.join(svc_dir(), name + ".svc")
    if _svc_masked(out):
        return ("masked", out)
    if os.path.exists(out) and not force:
        return ("exists", out)
    path = os.path.join(_root(), SV.lstrip("/"), name, "run")
    try:
        with open(path) as f:
            text = f.read()
    except FileNotFoundError:
        return ("not-found", SV + name)
    except OSError as e:
        return ("error", str(e))
    check = os.path.exists(os.path.join(os.path.dirname(path), "check"))
    return ("imported", (out, _drop_cycles(name, runit_to_svc(name, text, _known_svcs(queued),
                                                              runit_after, check))))


def read_skip(path):
    try:
        with open(path) as f:
            return {w for ln in f for w in ln.split("#", 1)[0].split()}
    except OSError:
        return set()


def import_one(name, force=False, queued=()):
    """Translate one queued unit. Returns (status, detail) where status is one
    of: imported, exists, masked, not-found, skipped, error. queued: the other names
    in the same drain (an enabled .service makes its socket eager)."""
    bare = name[len(INITD):] if name.startswith(INITD) else name[len(SV):] if name.startswith(SV) else name
    if not _name_ok(bare):
        return ("error", "invalid unit name %r" % name)
    if name.startswith(INITD):
        return _import_lsb(name[len(INITD):], force, queued)
    if name.startswith(SV):
        return _import_runit(name[len(SV):], force, queued)
    timer = name.endswith(".timer")
    socket = name.endswith(".socket")
    pathu = name.endswith(".path")
    name = name[:-len(".service")] if name.endswith(".service") else name
    name = name[:-len(".timer")] if timer else name
    name = name[:-len(".path")] if pathu else name
    sock_sections = sibling = None
    if socket:
        name = name[:-len(".socket")]
        spath = find_unit(name + ".socket")
        if not spath:
            return ("not-found", name + ".socket")
        try:
            stext = read_unit(spath)
        except OSError as e:
            return ("error", str(e))
        sock_sections = parse_unit(stext)
        try:
            socket_lines(sock_sections)
        except Skip as s:
            return ("skipped", (str(s), skip_stub(name, spath, str(s), stext),
                                os.path.join(svc_dir(), name + ".svc")))
        target = _get_last(sock_sections.get("Socket", []), "Service") or name + ".service"
        if not _name_ok(target):
            return ("error", "%s.socket: invalid Service=%r" % (name, target))
        name = target[:-len(".service")] if target.endswith(".service") else target
    else:
        spath = find_unit(name + ".socket") if not (timer or pathu) else None
        if spath and spath.endswith(name + ".socket"):
            try:
                cand = parse_unit(read_unit(spath))
                svc_target = _get_last(cand.get("Socket", []), "Service") or name + ".service"
                if svc_target == name + ".service":
                    socket_lines(cand)
                    sibling = cand
            except Untrusted as e:
                # without its socket the service would start at boot instead
                return ("error", "%s.socket: %s" % (name, e))
            except (OSError, ValueError, Skip):
                pass
    out = os.path.join(svc_dir(), name + ".svc")
    if _svc_masked(out):
        return ("masked", out)
    if os.path.exists(out) and not force:
        return ("exists", out)
    path = find_unit(name + ".timer" if timer else name + ".path" if pathu else name)
    if not path:
        return ("not-found", name)
    known = _known_svcs(queued)
    lazy = socket and not _service_enabled(name) and name + ".service" not in queued \
        and name not in queued
    try:
        text = read_unit(path)
        sections = parse_unit(text)
        if sibling is not None and _socket_used(name, sections, queued):
            sock_sections = sibling
        if "@" in name and sock_sections is not None:
            raise Skip("socket starts template %s — instances unsupported" % name)
        denied = _denied(name)
        if denied:
            raise Skip(denied)
        if timer:
            target = _get_last(sections.get("Timer", []), "Unit") or name + ".service"
            if not _name_ok(target):
                raise Skip("timer's Unit=%s is not a unit name" % target)
            if "@" in target:
                raise Skip("timer starts template instance %s — instances unsupported" % target)
            spath = find_unit(target)
            if not spath:
                raise Skip("timer's %s not found" % target)
            body = timer_to_svc(name, sections, parse_unit(read_unit(spath)), known,
                                target[:-len(".service")] if target.endswith(".service") else target)
        elif pathu:
            target = _get_last(sections.get("Path", []), "Unit") or name + ".service"
            if not _name_ok(target):
                raise Skip("path's Unit=%s is not a unit name" % target)
            if "@" in target:
                raise Skip("path starts template instance %s — instances unsupported" % target)
            spath = find_unit(target)
            if not spath:
                raise Skip("path's %s not found" % target)
            tb = target[:-len(".service")] if target.endswith(".service") else target
            if find_unit(tb + ".socket") or find_unit(tb + ".timer"):
                raise Skip("watch_path cannot combine with socket or timer activation (%s)" % tb)
            body = path_to_svc(name, sections, parse_unit(read_unit(spath)), known, tb)
        else:
            if not sections.get("Install") and _timer_for(name):
                raise Skip("started by %s, which owns %s.svc — enable the timer"
                           % (_timer_for(name), name))
            # a service only its .path starts would otherwise run at every boot
            owner = not sections.get("Install") and _activator_for(name, ".path", "Path")
            if owner:
                raise Skip("started by %s — enable the path unit" % owner)
            if sock_sections is None and _not_at_boot(name + ".service", sections, queued):
                raise Skip(NOT_BOOT)
            body = unit_to_svc(name, sections, sock_sections, lazy, known)
        body = _drop_cycles(name, body)
        owner = _exec_owner(body, out)
        if owner:
            raise Skip(OWNED + " %s — importing it would start a second copy"
                       % owner)
    except Skip as s:
        return ("skipped", (str(s), skip_stub(name, path, str(s), text), out))
    except OSError as e:
        return ("error", str(e))
    return ("imported", (out, body))


# Stamp each .svc an older importer wrote unmarked: one this importer
# regenerates byte for byte. A hand-edited one differs and stays unmarked, so
# disable keeps it -- as it does one the translator has changed since.
def _stamp_generated():
    global _private_src, _at_any_time
    d = svc_dir()
    try:
        entries = sorted(os.listdir(d))
    except OSError:
        return
    _at_any_time = True
    for e in entries:
        p = os.path.join(d, e)
        if not e.endswith(".svc") or os.path.islink(p):
            continue
        try:
            with open(p) as f:
                text = f.read()
        except (OSError, ValueError):
            continue
        if text.startswith(SYS_MARK):
            continue
        n = e[:-len(".svc")]
        # a socket queued with its service came out eager: try that drain too
        tries = [(c, ()) for c in (n, n + ".timer", n + ".socket", INITD + n, SV + n)]
        tries.append((n + ".socket", (n + ".socket", n + ".service")))
        for cand, queued in tries:
            try:
                st, det = import_one(cand, force=True, queued=queued)
                # files written before syscall_deny= existed lack its pin line
                if st == "imported" and det[0] == p and text in (det[1], det[1].replace("syscall_deny=0\n", "", 1)):
                    _write_output(p, _stamped(text), os.stat(p).st_mode & 0o7777)
                    break
            except Exception:
                pass
    _private_src = _at_any_time = False


# Importers before 0.4.44 made boot services of nvidia's sleep hooks, which its preset
# enables. Only those: verify knows them (is_retired), and a oneshot is never still
# running, which would block PID 1's re-exec. One the user edited stays.
def _retire_nvidia_sleep(log):
    import glob
    for p in sorted(glob.glob(os.path.join(svc_dir(), "*.svc"))):
        n = os.path.basename(p)[:-len(".svc")]
        try:
            if os.path.islink(p) or os.path.isdir(p + ".d"):
                continue
            with open(p) as f:
                text = f.read()
            body = text.partition("\n")[2]
            if "exec=/usr/bin/nvidia-sleep.sh" not in body.splitlines() or _stamped(body) != text:
                continue
            path = find_unit(n)
            unit = read_unit(path) if path else ""
            if _not_at_boot(n + ".service", parse_unit(unit)):
                _write_output(p + ".skipped", skip_stub(n, path, NOT_BOOT, unit))
                os.remove(p)
                log("retire  %s: %s" % (p, NOT_BOOT))
        except (OSError, ValueError) as x:
            log("WARN    %s: %s" % (p, x))


def drain(units=None, force=False, dry_run=False, log=print, written=None, lsb_fallback=()):
    """Drain the queue (or the given unit list). Writes .svc files, then rewrites
    the queue keeping only transient (not-found) and masked entries. Returns a
    counts dict."""
    global _private_src
    from_queue = units is None
    items = units if units is not None else with_deps(_read_queue())
    counts = {"imported": 0, "exists": 0, "masked": 0, "not-found": 0, "skipped": 0, "error": 0}
    flag = os.path.join(state_dir(), "svc-stamped")
    # --out promises only DIR is written; stamping rewrites live files in place
    if not dry_run and not _out_dir and not os.path.exists(flag):
        _stamp_generated()
        os.makedirs(state_dir(), exist_ok=True)
        open(flag, "w").close()
    if not dry_run and not _out_dir:
        _retire_nvidia_sleep(log)
    keep = []
    done, why_skipped, done_paths = {}, {}, []
    for name in items:
        _private_src = False
        # anything one unit can throw stays that unit's problem: dnf file triggers
        # run this, and the units after it (and the bus overrides) still need doing
        try:
            status, detail = import_one(name, force=force, queued=items)
            if status == "skipped" and name in lsb_fallback and not detail[0].startswith(OWNED):
                log("unit    %s: %s; using %s%s" % (name, detail[0], INITD, name[:-len(".service")]))
                status, detail = _import_lsb(name[:-len(".service")], force, items)
            if status == "imported":
                detail = (_out_path(detail[0]), detail[1])
                if not dry_run:
                    _write_output(detail[0], _stamped(detail[1]))
        except Exception as e:
            status, detail = "error", "%s: %s" % (type(e).__name__, e)
        counts[status] += 1
        if status == "imported":
            out, body = detail
            done[name] = body
            done_paths.append(out)
            log("import  %s -> %s" % (name, out))
            for ln in body.splitlines():
                if ln.startswith(WARN_PREFIX):
                    log("WARN    %s: %s" % (name, ln[len(WARN_PREFIX):]))
            if not dry_run and written is not None:
                written.append(out)
        elif status == "exists":
            log("have    %s (%s exists; --force to overwrite)" % (name, detail))
        elif status == "masked":
            # still queued: the enable stands, and unmask lets the next drain import it
            log("masked  %s (%s.masked; systemctl unmask to undo)" % (name, detail))
            keep.append(name)
        elif status == "not-found":
            log("MISS    %s (no unit file; left queued)" % name)
            keep.append(name)
        elif status == "skipped":
            reason, stub, out = detail
            why_skipped[os.path.basename(out)[:-len(".svc")]] = reason
            stub_path = _out_path(out) + ".skipped"
            log("skip    %s: %s (see %s)" % (name, reason, stub_path))
            if not dry_run:
                try:
                    _write_output(stub_path, stub)
                except OSError as e:
                    log("WARN    %s: could not write %s: %s" % (name, stub_path, e))
        else:
            log("ERROR   %s: %s" % (name, detail))
            keep.append(name)
    # Queued, so it counted as known when dep= was written, then skipped: only
    # the drain as a whole knows nothing will satisfy that dep.
    # A skipped socket doesn't mean its service is missing, so look for the .svc.
    written_names = {os.path.basename(o)[:-len(".svc")] for o in done_paths}
    for name, body in done.items():
        for ln in body.splitlines():
            if ln.startswith("dep=") and ln[4:] in why_skipped and ln[4:] not in written_names \
                    and not os.path.exists(os.path.join(svc_dir(), ln[4:] + ".svc")):
                log("WARN    %s: needs %s.service, which was not imported, so it may fail: %s"
                    % (name, ln[4:], why_skipped[ln[4:]]))
    if from_queue and not dry_run:
        os.makedirs(state_dir(), exist_ok=True)
        # Re-read so intents the shim appended while we processed survive, and
        # rewrite atomically (tmp + rename) so a crash can't truncate the queue.
        processed = set(items) - set(keep)
        remaining = [n for n in _read_queue() if n not in processed]
        # a dep the walk added was never in the file, but gets the same retry
        remaining += [n for n in keep if n not in remaining]
        tmp = queue_path() + ".tmp"
        with open(tmp, "w") as f:
            for n in remaining:
                f.write(n + "\n")
        os.replace(tmp, queue_path())
    return counts


BUS_MARK = "# generated by schema-import --bus-overrides"
BUS_HELPER = "/usr/libexec/schema-init/schema-bus-activate"


def parse_activation(text):
    sec = parse_unit(text).get("D-BUS Service", [])
    return {k: _get_last(sec, k) for k in ("Name", "Exec", "User", "SystemdService")}


def bus_override(act, svc):
    user, exe = act.get("User"), act.get("Exec") or "/bin/false"
    if user != "root" and not (not user and exe in ("/bin/false", "/usr/bin/false")):
        return None
    lines = [BUS_MARK, "[D-BUS Service]", "Name=" + act["Name"],
             "Exec=%s %s %s %s" % (BUS_HELPER, svc, act["Name"], exe),
             "User=root"]
    if act.get("SystemdService"):
        lines.append("SystemdService=" + act["SystemdService"])
    return "\n".join(lines) + "\n"


def _svc_for_unit(unit):
    p = find_unit(unit)
    if not p:
        return None
    stem = os.path.basename(os.path.realpath(p))
    if not stem.endswith(".service") or "@" in stem:
        return None
    stem = stem[:-len(".service")]
    for svc in (stem, _UNIT_ALIAS.get(stem)):
        if svc and os.path.exists(os.path.join(svc_dir(), svc + ".svc")):
            return svc
    return None


def act_dir():
    return os.path.join(_root(), "usr/share/dbus-1/system-services")


def bus_dir():
    e = os.environ.get("SCHEMA_BUS_OVERRIDE_DIR")
    return e if e else os.path.join(_root(), "usr/local/share/dbus-1/system-services")


def _generated(path):
    try:
        with open(path) as f:
            return f.readline().rstrip("\n") == BUS_MARK
    except (OSError, ValueError):
        return False


def bus_overrides(dry_run=False, log=print):
    want = {}
    try:
        names = sorted(os.listdir(act_dir()))
    except OSError:
        names = []
    for fn in names:
        if not fn.endswith(".service"):
            continue
        try:
            with open(os.path.join(act_dir(), fn)) as f:
                act = parse_activation(f.read())
        except (OSError, ValueError):
            continue
        if not act.get("Name") or not act.get("SystemdService"):
            continue
        svc = _svc_for_unit(act["SystemdService"])
        if not svc:
            continue
        body = bus_override(act, svc)
        if body:
            want[act["Name"] + ".service"] = body
    out = bus_dir()
    try:
        have = {fn for fn in os.listdir(out) if _generated(os.path.join(out, fn))}
    except OSError:
        have = set()
    counts = {"written": 0, "kept": 0, "removed": 0, "skipped": 0}
    for fn, body in sorted(want.items()):
        p = os.path.join(out, fn)
        if os.path.exists(p) and fn not in have:
            counts["skipped"] += 1
            continue
        try:
            with open(p) as f:
                same = f.read() == body
        except (OSError, ValueError):
            same = False
        if same:
            counts["kept"] += 1
            continue
        counts["written"] += 1
        log("bus-override  %s" % p)
        if not dry_run:
            try:
                os.makedirs(out, exist_ok=True)
                with open(p + ".tmp", "w") as f:
                    f.write(body)
                os.replace(p + ".tmp", p)
            except OSError as e:
                log("bus-override  %s: %s" % (p, e))
    for fn in sorted(have - set(want)):
        counts["removed"] += 1
        log("bus-override  remove %s" % os.path.join(out, fn))
        if not dry_run:
            try:
                os.remove(os.path.join(out, fn))
            except OSError:
                pass
    # a redirected dir is not one the bus reads (schema-pi's trial run on a live root)
    if not dry_run and (counts["written"] or counts["removed"]) and _root() == "/" \
            and not os.environ.get("SCHEMA_BUS_OVERRIDE_DIR"):
        try:
            subprocess.run(["dbus-send", "--system", "--type=method_call", "--dest=org.freedesktop.DBus",
                            "/org/freedesktop/DBus", "org.freedesktop.DBus.ReloadConfig"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass
    return counts


# ---------------------------------------------------------------------------
# User mode (--user): the user's own enabled units, for schema-user.
# ---------------------------------------------------------------------------

_USER = None
# after ~/.config, /etc, $XDG_RUNTIME_DIR, /run and $XDG_DATA_HOME (systemd's order)
_USER_SYS_DIRS = ("usr/local/share/systemd/user", "usr/share/systemd/user",
                  "usr/local/lib/systemd/user", "usr/lib/systemd/user")
USER_MARK = "# generated by schema-import --user"
# schema-user is unprivileged: it cannot unshare a mount namespace, so a unit
# carrying these would fail at every start
_USER_NO_HARDEN = ("private_tmp=", "protect_system=", "protect_home=", "rw_path=",
                   "protect_kernel_tunables=", "protect_kernel_modules=", "protect_control_groups=",
                   "private_devices=", "protect_hostname=", "private_network=")
# Phase 1 reads only what the user enabled: distro defaults under /etc and
# /usr/lib include dbus.socket, which would start a second session bus.
_USER_ROOTS = ("default.target", "sockets.target", "timers.target", "basic.target")
_SESSION_TARGETS = ("graphical-session.target", "graphical-session-pre.target",
                    "plasma-*.target", "gnome-session*.target")
_UNIT_SUFFIXES = (".service", ".socket", ".timer", ".path", ".target", ".mount")
# The session script runs the session bus; a generated copy would listen on
# $XDG_RUNTIME_DIR/bus too. Never generated, whatever pulls them in.
_NEVER = ("dbus.socket", "dbus.service", "dbus-broker.service")


class Masked(Exception):
    pass


def user_context(home, uid, user, env):
    def xdg(var, default):
        v = env.get(var)
        return v if v and os.path.isabs(v) else os.path.join(home, default)
    return {"home": home, "uid": uid, "user": user,
            "config": xdg("XDG_CONFIG_HOME", ".config"),
            "state": xdg("XDG_STATE_HOME", ".local/state"),
            "cache": xdg("XDG_CACHE_HOME", ".cache"),
            "data": xdg("XDG_DATA_HOME", ".local/share"),
            "runtime": env.get("XDG_RUNTIME_DIR", "")}


def set_user_mode(ctx):
    global _USER
    _USER = ctx


def _masked(path):
    if os.path.islink(path) and os.readlink(path) == "/dev/null":
        return True
    try:
        return os.path.getsize(path) == 0
    except OSError:
        return False


def user_unit_text(name):
    # winning file + drop-ins in systemd's order; None = nowhere; Masked = /dev/null or empty
    text = None
    for d in _unit_dirs():
        p = os.path.join(d, name)
        if os.path.lexists(p):
            if _masked(p):
                raise Masked(name)
            try:
                with open(p) as f:
                    text = f.read()
            except OSError:
                return None
            break
    if text is None:
        return None
    return text + _dropin_text((name,))


def _unit_name(n):
    return n if n.endswith(_UNIT_SUFFIXES) else n + ".service"


def read_skip_list(paths):
    return {_unit_name(n) for p in paths for n in read_skip(p)}


def _wants_dir_units(dirs, unit):
    out = []
    for d in dirs:
        for kind in (".wants", ".requires"):
            try:
                out += sorted(os.listdir(os.path.join(d, unit + kind)))
            except OSError:
                pass
    return out


# highest precedence first: a name found earlier hides (or, as /dev/null, masks) later ones
GENERATOR_DIRS = ("run/systemd/user-generators", "etc/systemd/user-generators",
                  "usr/local/lib/systemd/user-generators", "usr/lib/systemd/user-generators")
GENERATOR_BUDGET = 4   # seconds for all of them: schema-user kills the import at 10
GENERATOR_EACH = 2     # one hung generator must not starve Quadlet
PODMAN_WAIT = "podman-user-wait-network-online.service"


def _generator_root():
    if not _USER:
        return None
    if _USER.get("gen"):
        return _USER["gen"]
    if not _USER["runtime"]:
        return None
    return os.path.join(_USER["runtime"], "schema-user/generator")


def run_user_generators(log=print):
    # systemd.generator(7): argv normal early late; Quadlet writes its units and
    # their .wants links into normal. Emptied first so a deleted .container
    # takes its unit with it. Never fatal: units from ~/.config still import.
    g = _generator_root()
    if not g:
        return
    outs = [os.path.join(g, d) for d in ("normal", "early", "late")]
    try:
        for d in outs:
            shutil.rmtree(d, ignore_errors=True)
            os.makedirs(d, mode=0o700, exist_ok=True)
    except OSError as e:
        log("WARN    generator dir %s: %s" % (g, e))
        for d in outs:
            shutil.rmtree(d, ignore_errors=True)
        return
    import time
    deadline = time.monotonic() + GENERATOR_BUDGET
    seen = set()
    for gd in GENERATOR_DIRS:
        gd = os.path.join(_root(), gd)
        try:
            names = sorted(os.listdir(gd))
        except OSError:
            continue
        for n in names:
            path = os.path.join(gd, n)
            if n in seen:
                continue
            seen.add(n)
            if _masked(path) or os.path.isdir(path) or not os.access(path, os.X_OK):
                continue
            left = min(deadline - time.monotonic(), GENERATOR_EACH)
            if left <= 0:
                log("WARN    generator %s: not run, %d s budget spent" % (n, GENERATOR_BUDGET))
                continue
            # stderr to a file, own session: a background grandchild holding a
            # pipe can't stall us, and a timeout kills the whole group
            with tempfile.TemporaryFile() as err:
                try:
                    p = subprocess.Popen([path] + outs, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=err,
                                         start_new_session=True)
                except OSError as e:
                    log("WARN    generator %s: %s" % (n, e))
                    continue
                try:
                    rc = p.wait(timeout=left)
                except subprocess.TimeoutExpired:
                    os.killpg(p.pid, 9)
                    p.wait()
                    log("WARN    generator %s: killed after %.1f s" % (n, left))
                    continue
                if rc != 0:
                    err.seek(0)
                    text = err.read().decode(errors="replace").strip().splitlines()
                    # Quadlet's last line is a generic summary; the one naming
                    # the broken file says "converting"
                    keep = [l for l in text if "converting" in l or "error" in l.lower()][:10] or text[-1:]
                    log("WARN    generator %s: exit %d%s" % (n, rc, (": " + " | ".join(keep)) if keep else ""))

def user_enabled_set(skip):
    import fnmatch
    cfg = os.path.join(_USER["config"], "systemd/user")
    g = _generator_root()
    wants_dirs = [cfg] + ([os.path.join(g, "normal")] if g else [])
    # (unit, enabled directly by a .wants link rather than reached by Wants=)
    queue = []
    for root in _USER_ROOTS:
        queue += [(u, True) for u in _wants_dir_units(wants_dirs, root)]
    units, skipped, seen = [], [], set()
    while queue:
        u, direct = queue.pop(0)
        if u in seen:
            continue
        seen.add(u)
        if u in _NEVER:
            skipped.append((u, "the session bus is started by the session"))
            continue
        if u == PODMAN_WAIT:
            continue
        if u.endswith(".target"):
            # only the user's own .wants of a target, never its Wants= or the
            # distro's .wants (graphical-session.target -> basic.target ->
            # /etc sockets.target.wants/dbus.socket)
            if any(fnmatch.fnmatch(u, pat) for pat in _SESSION_TARGETS):
                skipped.append((u, "phase 2 session target"))
            else:
                queue += [(w, True) for w in _wants_dir_units(wants_dirs, u)]
            continue
        if not u.endswith((".service", ".socket", ".timer", ".path")):
            if direct:
                skipped.append((u, "unsupported unit type"))
            continue
        if u in skip:
            skipped.append((u, "handled elsewhere (skip list)"))
            continue
        if "@" in u:
            skipped.append((u, "template unit"))
            continue
        try:
            text = user_unit_text(u)
        except Masked:
            skipped.append((u, "masked"))
            continue
        except ValueError as e:
            skipped.append((u, "unreadable: %s" % e))
            continue
        if text is None:
            skipped.append((u, "not found"))
            continue
        parsed = parse_unit(text)
        unit = parsed.get("Unit", [])
        # BindsTo= starts its target like Requires= (Quadlet binds a Pod= container to its pod)
        for key in ("Wants", "Requires", "BindsTo"):
            for v in _get_all(unit, key):
                queue += [(w, False) for w in v.split()]
        # a socket's or timer's .svc runs its service, so that service's hard
        # deps must be in the set or their dep= lines are dropped. Not its
        # Wants=: systemd starts those at first activation, here they would
        # start at every login.
        try:
            act = _user_activates(u, parsed, skip)
        except Skip:
            act = None
        if act and "@" not in act:
            try:
                atext = user_unit_text(act)
            except (Masked, ValueError):
                atext = None
            if atext:
                aunit = parse_unit(atext).get("Unit", [])
                for key in ("Requires", "BindsTo"):
                    for v in _get_all(aunit, key):
                        queue += [(w, False) for w in v.split()]
                for d in wants_dirs:
                    try:
                        queue += [(w, True) for w in sorted(os.listdir(os.path.join(d, act + ".requires")))]
                    except OSError:
                        pass
        queue += [(w, True) for w in _wants_dir_units(wants_dirs, u)]
        units.append(u)
    entries = set()
    for d in wants_dirs:
        try:
            entries.update(os.listdir(d))
        except OSError:
            pass
    for e in sorted(entries):
        tgt = e.rsplit(".", 1)[0]
        if not e.endswith((".wants", ".requires")) or \
                not any(fnmatch.fnmatch(tgt, pat) for pat in _SESSION_TARGETS):
            continue
        for u in _wants_dir_units(wants_dirs, tgt):
            if u not in seen:
                seen.add(u)
                skipped.append((u, "phase 2 session target"))
    return units, skipped


def _user_sections(unit):
    try:
        text = user_unit_text(unit)
    except Masked:
        raise Skip("%s is masked" % unit)
    if text is None:
        raise Skip("%s not found" % unit)
    return parse_unit(text)


def _base(unit):
    return unit.rsplit(".", 1)[0]


def _activation_guard(target, skip):
    if target in _NEVER:
        raise Skip("activates %s: the session bus is started by the session" % target)
    if target in skip:
        raise Skip("activates skip-listed %s" % target)


def _user_activates(unit, sections, skip):
    """The service a .socket or .timer runs, or None for other units. Raises
    Skip where _user_translate would skip the unit."""
    if unit.endswith(".socket"):
        socket_lines(sections)
        target = _get_last(sections.get("Socket", []), "Service") or _base(unit) + ".service"
    elif unit.endswith(".timer"):
        target = _get_last(sections.get("Timer", []), "Unit") or _base(unit) + ".service"
        if "@" in target:
            raise Skip("timer starts template instance %s — instances unsupported" % target)
    elif unit.endswith(".path"):
        target = _get_last(sections.get("Path", []), "Unit") or _base(unit) + ".service"
        if "@" in target:
            raise Skip("path starts template instance %s — instances unsupported" % target)
    else:
        return None
    _activation_guard(target, skip)
    return target


NET_ONLINE = "network-online"


def _after_online(*sections):
    return any({"network-online.target", PODMAN_WAIT} &
               set(" ".join(_get_all(sec.get("Unit", []), "After")).split())
               for sec in sections)


def _net_online_svc():
    # schema-user has no network-online.target: one oneshot that After= units
    # dep= on, as NetworkManager-wait-online. Only where the system runs NM:
    # otherwise nm-online waits out its whole timeout for an NM that never comes.
    nm, true = _which("nm-online"), _which("true")
    if not (nm and true and os.path.exists(
            os.path.join(_root(), "etc/schema-init/services/network-manager.svc"))):
        return None
    # - : a timed-out wait still lets the dependents start, as in systemd
    return "%s\nname=%s\nexec=%s\nexec_pre=-%s -s -q -t 60\noneshot=1\ncritical=0\n" % (
        USER_MARK, NET_ONLINE, true, nm)


def _user_translate(unit, known, enabled, skip=(), net=False):
    sections = _user_sections(unit)
    name = _base(unit)
    svc_sections = sections
    target = _user_activates(unit, sections, skip)
    if unit.endswith(".socket"):
        name = _base(target)
        svc_sections = _user_sections(target)
        body = unit_to_svc(name, svc_sections, sections, target not in enabled, known)
    elif unit.endswith(".timer"):
        svc_sections = _user_sections(target)
        body = timer_to_svc(name, sections, svc_sections, known, _base(target))
    elif unit.endswith(".path"):
        svc_sections = _user_sections(target)
        for sib in (".socket", ".timer"):
            if user_unit_text(_base(target) + sib) is not None:
                raise Skip("watch_path cannot combine with socket or timer activation (%s)" % _base(target))
        body = path_to_svc(name, sections, svc_sections, known, _base(target))
    else:
        body = unit_to_svc(name, sections, None, False, known)
    lines = []
    if _after_online(sections, svc_sections):
        deps = sum(1 for ln in body.splitlines() if ln.startswith("dep="))
        if not net:
            lines.append("%sAfter=network-online.target not waited for: no NetworkManager"
                         % WARN_PREFIX)
        elif deps >= 8:
            lines.append("%sAfter=network-online.target not waited for: 8 dep= already"
                         % WARN_PREFIX)
        else:
            body = body.rstrip("\n") + "\ndep=%s\n" % NET_ONLINE
    for ln in _drop_cycles(name, body).splitlines():
        if ln == "needs_root=1":
            continue
        if ln.startswith(_USER_NO_HARDEN):
            k, v = ln.split("=", 1)
            # rw_path only loosens protect_system, whose own warning covers it
            if v != "0" and k != "rw_path":
                lines.insert(0, "%s%s=%s dropped: schema-user cannot set up a mount "
                             "namespace" % (WARN_PREFIX, k, v))
            continue
        if ln.startswith("landlock_bind_tcp="):
            # unprivileged schema-user can't restrict_self without no_new_privs
            lines.insert(0, "%sSocketBind dropped: schema-user cannot apply "
                         "landlock_bind_tcp" % WARN_PREFIX)
            continue
        if ln.startswith("user="):
            lines.insert(0, "%sUser=%s dropped: user services run as the user"
                         % (WARN_PREFIX, ln[5:]))
            continue
        lines.append(ln)
    return name, USER_MARK + "\n" + "\n".join(lines) + "\n"


def _write_svc(path, body):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(body)


def _keep_hand_written(out_dir, stage):
    # schema-ctl --user add and hand-written .svc files live in the same dir
    try:
        entries = os.listdir(out_dir)
    except OSError:
        return
    for e in entries:
        src, dst = os.path.join(out_dir, e), os.path.join(stage, e)
        if os.path.exists(dst):
            continue
        if os.path.isdir(src):
            shutil.copytree(src, dst, symlinks=True)
            continue
        try:
            with open(src) as f:
                if f.readline().rstrip("\n") == USER_MARK:
                    continue
        except (OSError, ValueError):
            pass
        shutil.copy2(src, dst, follow_symlinks=False)


USER_BUS_MARK = "# generated by schema-import --user (bus activation)"


# unit -> the .svc that runs it, for bus routing and schema-systemd1-session
# (written to <runtime>/schema-user/units). A socket's .svc is named after
# its service and runs it. Left out: timers, and a lazy socket's .svc, where
# "start" only arms the listener -- routing to it would wait on a name nobody
# brings up.
def user_unit_map(done, bodies):
    m = {}
    for n, u in done.items():
        # a timer's .svc is the timer: "start" would fire the job
        if u.endswith(".timer") or "\nlisten_lazy=1\n" in bodies.get(n, ""):
            continue
        m[u] = n
        if u.endswith(".socket"):
            m[n + ".service"] = n
    return m
# the session bus's own search order (schema-dbus-session-run.sh), minus the
# routed dir itself: the first file to define a Name wins
_SESSION_ACT_DIRS = ("usr/local/lib/schema/dbus-1/services", "usr/share/dbus-1/services")


def _session_act_dirs():
    return [os.path.join(_USER["data"], "dbus-1/services")] + \
           [os.path.join(_root(), d) for d in _SESSION_ACT_DIRS]


# Route session activation of a unit schema-user runs through
# schema-bus-activate --user, so the bus never spawns a second, unsupervised
# copy. unit_svc: unit name -> generated .svc name. True when `out` changed.
def user_bus_overrides(unit_svc, out, dry_run=False, log=print):
    want, seen = {}, set()
    for d in _session_act_dirs():
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for fn in names:
            if not fn.endswith(".service"):
                continue
            try:
                with open(os.path.join(d, fn)) as f:
                    act = parse_activation(f.read())
            except (OSError, ValueError):
                continue
            name, unit = act.get("Name"), act.get("SystemdService")
            if not name or name in seen:
                continue
            seen.add(name)
            if not unit:
                continue
            p = find_unit(unit)
            # SystemdService= is often an Alias= (dbus-org.*): follow the link
            svc = unit_svc.get(unit) or (p and unit_svc.get(os.path.basename(os.path.realpath(p))))
            if not svc:
                continue
            want[name + ".service"] = "\n".join([
                USER_BUS_MARK, "[D-BUS Service]", "Name=" + name,
                "Exec=%s --user %s %s %s" % (BUS_HELPER, svc, name, act.get("Exec") or "/bin/false"),
                "SystemdService=" + unit]) + "\n"
    try:
        have = {fn for fn in os.listdir(out) if _generated_user_bus(os.path.join(out, fn))}
    except OSError:
        have = set()
    changed = False
    for fn, body in sorted(want.items()):
        p = os.path.join(out, fn)
        try:
            with open(p) as f:
                if f.read() == body:
                    continue
        except (OSError, ValueError):
            pass
        changed = True
        log("bus-route  %s" % fn)
        if not dry_run:
            os.makedirs(out, mode=0o700, exist_ok=True)
            with open(p + ".tmp", "w") as f:
                f.write(body)
            os.replace(p + ".tmp", p)
    for fn in sorted(have - set(want)):
        changed = True
        log("bus-route  remove %s" % fn)
        if not dry_run:
            os.unlink(os.path.join(out, fn))
    return changed


def _generated_user_bus(path):
    try:
        with open(path) as f:
            return f.readline().rstrip("\n") == USER_BUS_MARK
    except (OSError, ValueError):
        return False


def _session_bus_reload(runtime):
    # the bus read its service dirs at start; a running one needs telling
    sock = os.path.join(runtime, "bus")
    if not os.path.exists(sock) or not shutil.which("dbus-send"):
        return
    env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS="unix:path=" + sock)
    try:
        subprocess.run(["dbus-send", "--session", "--type=method_call", "--print-reply",
                        "--dest=org.freedesktop.DBus", "/org/freedesktop/DBus",
                        "org.freedesktop.DBus.ReloadConfig"],
                       env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def run_user_import(ctx, out_dir, skip_paths, dry_run=False, log=print):
    # built in out_dir.new and swapped in, so a failure leaves out_dir as it was
    out_dir = out_dir.rstrip("/") or "/"
    old = out_dir + ".old"
    # killed between the two renames of a previous swap: put the old set back,
    # or _keep_hand_written finds nothing and its hand-written .svc are lost
    if not os.path.isdir(out_dir) and os.path.isdir(old) and not dry_run:
        os.rename(old, out_dir)
    ctx = dict(ctx)
    if dry_run:
        ctx["gen"] = tempfile.mkdtemp(prefix="schema-gen.")
    set_user_mode(ctx)
    stage = out_dir + ".new"
    saved = os.environ.get("SCHEMA_SVC_DIR")
    counts = {"generated": 0, "skipped": 0, "error": 0}
    lock = None
    try:
        if not dry_run and ctx["runtime"]:
            # one import at a time: another one emptying generator/ mid-read
            # would drop every Quadlet unit from this one's swap
            import fcntl
            try:
                lock = open(os.path.join(ctx["runtime"], "schema-user/import.lock"), "a")
                fcntl.flock(lock, fcntl.LOCK_EX)
            except OSError:
                lock = None
        run_user_generators(log)
        skip = read_skip_list(skip_paths)
        units, skipped = user_enabled_set(skip)
        enabled = set(units)
        known = {_base(u) for u in units if not u.endswith(".timer")}
        net_svc = None if NET_ONLINE in known else _net_online_svc()
        if not dry_run:
            shutil.rmtree(stage, ignore_errors=True)
            os.makedirs(stage, mode=0o700)
        os.environ["SCHEMA_SVC_DIR"] = stage
        done, bodies, by_name = {}, [], {}
        # sockets, then timers: a socket's .svc carries its service, and a
        # timer's schedule must not lose to its same-name service
        order = lambda u: 0 if u.endswith(".socket") else 1 if u.endswith(".timer") else 2
        for u in sorted(units, key=order):
            try:
                name, body = _user_translate(u, known, enabled, skip, net_svc is not None)
                if name in done:
                    if done[name] == name + ".socket" and u == name + ".service":
                        continue   # runs through its socket's .svc
                    raise Skip("started by %s" % done[name])
            except Skip as e:
                skipped.append((u, str(e)))
                continue
            except ValueError as e:
                skipped.append((u, "unreadable: %s" % e))
                continue
            done[name] = u
            bodies.append(body)
            by_name[name] = body
            log("import  %s -> %s.svc" % (u, name))
            if not dry_run:
                _write_svc(os.path.join(stage, name + ".svc"), body)
            counts["generated"] += 1
        if net_svc and any("\ndep=%s\n" % NET_ONLINE in b for b in bodies):
            log("import  network-online.target -> %s.svc" % NET_ONLINE)
            if not dry_run:
                _write_svc(os.path.join(stage, NET_ONLINE + ".svc"), net_svc)
            counts["generated"] += 1
        counts["skipped"] = len(skipped)
        manifest = "".join("%s\t%s\n" % (u, r) for u, r in skipped)
        unit_svc = user_unit_map(done, by_name)
        bus_out = os.path.join(os.path.dirname(out_dir), "dbus-services")
        if dry_run:
            log(manifest, end="")
            user_bus_overrides(unit_svc, bus_out, dry_run=True, log=log)
            return counts
        _keep_hand_written(out_dir, stage)
        shutil.rmtree(old, ignore_errors=True)
        if os.path.isdir(out_dir):
            os.rename(out_dir, old)
        try:
            os.rename(stage, out_dir)
        except OSError:
            if os.path.isdir(old):
                os.rename(old, out_dir)
            raise
        shutil.rmtree(old, ignore_errors=True)
        mpath = os.path.join(os.path.dirname(out_dir), "skipped")
        fd = os.open(mpath + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(manifest)
        os.rename(mpath + ".new", mpath)
        upath = os.path.join(os.path.dirname(out_dir), "units")
        fd = os.open(upath + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("".join("%s\t%s\n" % kv for kv in sorted(unit_svc.items())))
        os.rename(upath + ".new", upath)
        # the services are in place: a routing failure is logged, not an import failure
        try:
            if user_bus_overrides(unit_svc, bus_out, log=log) and ctx["runtime"]:
                _session_bus_reload(ctx["runtime"])
        except OSError as e:
            log("bus-route  failed: %s" % e)
    except OSError as e:
        print("user import failed: %s" % e, file=sys.stderr)
        counts["error"] += 1
        shutil.rmtree(stage, ignore_errors=True)
    finally:
        if saved is None:
            os.environ.pop("SCHEMA_SVC_DIR", None)
        else:
            os.environ["SCHEMA_SVC_DIR"] = saved
        set_user_mode(None)
        if lock:
            lock.close()
        if ctx.get("gen"):
            shutil.rmtree(ctx["gen"], ignore_errors=True)
    return counts


def _user_main(args):
    import pwd
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if not xdg:
        print("schema-import --user: XDG_RUNTIME_DIR is not set", file=sys.stderr)
        return 2
    pw = pwd.getpwuid(os.getuid())
    ctx = user_context(os.environ.get("HOME") or pw.pw_dir, pw.pw_uid, pw.pw_name, os.environ)
    out = args.out or os.path.join(xdg, "schema-user/services")
    skips = [os.path.join(_root(), "etc/schema-init/user-skip"),
             os.path.join(ctx["config"], "schema-user/skip")]
    c = run_user_import(ctx, out, skips, dry_run=args.dry_run)
    print("user-import generated=%(generated)d skipped=%(skipped)d error=%(error)d" % c)
    return 1 if c["error"] else 0


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="schema-import",
        description="Drain the systemctl-shim enable queue into schema .svc files.")
    ap.add_argument("units", nargs="*",
                    help="unit(s) to import directly; default drains pending.list")
    ap.add_argument("-n", "--dry-run", action="store_true",
                    help="show what would happen; touch nothing")
    ap.add_argument("-f", "--force", action="store_true",
                    help="overwrite an existing .svc")
    ap.add_argument("-e", "--enabled", action="store_true",
                    help="import every unit systemd enabled (/etc/systemd/system/*.target.wants)")
    ap.add_argument("-b", "--bus-overrides", action="store_true",
                    help="only regenerate the D-Bus activation overrides that route bus names to PID 1")
    ap.add_argument("--rc", action="store_true",
                    help="import what sysvinit starts in the default runlevel (/etc/rcN.d)")
    ap.add_argument("--runit", action="store_true",
                    help="import what runit starts at boot (/etc/runit/runsvdir/default)")
    ap.add_argument("--after", metavar="SVC",
                    help="with --runit: every imported service also waits for SVC (the boot oneshot)")
    ap.add_argument("--start", action="store_true",
                    help="when schema-init is PID 1, load and start each new .svc now (schema-ctl add)")
    ap.add_argument("--rc-skip", metavar="FILE",
                    help="init script or runit service names (whitespace-separated, # comments) "
                         "--rc or --runit leaves out")
    ap.add_argument("--user", action="store_true",
                    help="generate this user's enabled user units into "
                         "$XDG_RUNTIME_DIR/schema-user/services for schema-user")
    ap.add_argument("--out", metavar="DIR",
                    help="write the .svc files here instead (system mode: named units only; "
                         "a unit already in the live dir needs -f)")
    args = ap.parse_args(argv)
    if args.user:
        return _user_main(args)
    if args.bus_overrides and args.out and not args.user:
        ap.error("--bus-overrides writes the live overrides; it can't be used with --out")
    if args.bus_overrides:
        c = bus_overrides(dry_run=args.dry_run)
        print("bus-overrides written=%(written)d kept=%(kept)d removed=%(removed)d skipped=%(skipped)d" % c)
        return 0
    units = args.units or None
    if args.enabled:
        units = (units or []) + [u for u in enabled_units() if u not in (units or [])]
    fallback = ()
    if args.rc:
        skip = read_skip(args.rc_skip) if args.rc_skip else set()
        rc = rc_units(skip)
        fallback = {u for u in rc if u.endswith(".service")}
        units = (units or []) + [u for u in rc if u not in (units or [])]
    if args.runit:
        global runit_after
        runit_after = args.after
        skip = read_skip(args.rc_skip) if args.rc_skip else set()
        units = (units or []) + [u for u in runit_units(skip) if u not in (units or [])]
    if args.out:
        # only the writes move: deps, masks and "exists" are judged against the
        # live dir. The queue and bus overrides belong to it, so they're refused.
        if units is None:
            ap.error("--out needs named units (or -e/--rc/--runit): the queue drains into the live dir")
        if args.start:
            ap.error("--start loads from the live dir; it can't be used with --out")
        global _out_dir
        _out_dir = args.out
    written = []
    try:
        counts = drain(units=units, force=args.force, dry_run=args.dry_run, written=written,
                       lsb_fallback=fallback)
    finally:
        _out_dir = None
    if args.start and written and _read("/proc/1/comm").strip() == "schema-init":
        for out in written:
            try:
                if subprocess.run(["schema-ctl", "add", out]).returncode:
                    print("schema-ctl add %s failed" % out, file=sys.stderr)
            except OSError as e:
                print("schema-ctl add %s: %s" % (out, e), file=sys.stderr)
    print("imported=%(imported)d exists=%(exists)d masked=%(masked)d not-found=%(not-found)d "
          "skipped=%(skipped)d error=%(error)d" % counts)
    if args.out:
        return 1 if counts["error"] else 0
    try:
        bus_overrides(dry_run=args.dry_run)
    except Exception as e:
        print("bus-overrides failed: %s" % e, file=sys.stderr)
    return 1 if counts["error"] else 0


if __name__ == "__main__":
    sys.exit(main())
