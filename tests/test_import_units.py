#!/usr/bin/env python3
"""schema-import unit tests — pure translation + a temp-tree drain. No systemctl."""
import os, sys, tempfile, subprocess, importlib.util
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MOD = os.path.join(REPO, "distros/fedora-installer/migrate/schema-import.py")
spec = importlib.util.spec_from_file_location("schema_import", MOD)
si = importlib.util.module_from_spec(spec); spec.loader.exec_module(si)

results = []
def check(n, ok): results.append(ok); print(f"  {'PASS' if ok else 'FAIL'}  {n}")

# --- parse_unit ---
s = si.parse_unit(
    "[Unit]\nDescription=x\n\n[Service]\n# comment\nType=simple\n"
    "ExecStart=/usr/bin/foo \\\n  --flag a\nEnvironment=A=1\nEnvironment=B=2\n"
    "[Install]\nWantedBy=multi-user.target\n")
check("sections parsed", set(s) == {"Unit", "Service", "Install"})
check("line continuation joined", si._get_last(s["Service"], "ExecStart") == "/usr/bin/foo --flag a")
check("duplicate keys collected", si._get_all(s["Service"], "Environment") == ["A=1", "B=2"])

# --- unit_to_svc: simple daemon, no Restart, no User ---
body = si.unit_to_svc("foo", si.parse_unit(
    "[Service]\nExecStart=/usr/bin/foo -D --x\n[Install]\nWantedBy=multi-user.target\n"))
check("exec extracted", "exec=/usr/bin/foo\n" in body)
check("args split one per line", "args=-D\n" in body and "args=--x\n" in body)
check("no User -> needs_root", "needs_root=1\n" in body)
check("Restart absent -> no_restart", "no_restart=1\n" in body)
check("critical default", "critical=0\n" in body)

try:
    si.unit_to_svc("console-getty", si.parse_unit(
        "[Service]\nExecStart=-/sbin/agetty --noclear --keep-baud - 115200 $TERM\n"
        "StandardInput=tty\nTTYPath=/dev/console\n"))
    check("StandardInput=tty skipped", False)
except si.Skip as e:
    check("StandardInput=tty skipped", "StandardInput=tty" in str(e))

# --- Restart / Type / User / Environment ---
b2 = si.unit_to_svc("bar", si.parse_unit(
    "[Service]\nType=oneshot\nRestart=on-failure\nUser=nobody\n"
    "Environment=\"FOO=a b\" BAR=c\nExecStart=/bin/bar\n[Install]\nWantedBy=x\n"))
check("Type=oneshot", "oneshot=1\n" in b2)
check("Restart=on-failure -> restart kept", "no_restart" not in b2)
check("no RestartSec -> no restart_sec", "restart_sec" not in b2)
def _rs(v, restart="always"):
    return si.unit_to_svc("rs", si.parse_unit("[Service]\nExecStart=/bin/rs\nRestart=%s\nRestartSec=%s\n" % (restart, v)))
check("RestartSec=5 -> restart_sec=5", "restart_sec=5\n" in _rs("5"))
check("RestartSec=500ms rounds up to 1", "restart_sec=1\n" in _rs("500ms"))
check("RestartSec=1min 30s", "restart_sec=90\n" in _rs("1min 30s"))
check("RestartSec=0 -> none", "restart_sec" not in _rs("0"))
check("RestartSec with Restart=no -> none", "restart_sec" not in _rs("5", "no"))
check("RestartSec=2h clamped to 3600", "restart_sec=3600\n" in _rs("2h"))
check("User=nobody -> user=, no needs_root", "user=nobody\n" in b2 and "needs_root" not in b2)
# Group= becomes group=; redundant or privileged ones are dropped
_g = si.unit_to_svc("g1", si.parse_unit("[Service]\nExecStart=/bin/g\nGroup=games\n"))
check("Group= with no User= -> group=, still root", "group=games\n" in _g and "needs_root=1\n" in _g)
_g = si.unit_to_svc("g2", si.parse_unit("[Service]\nExecStart=/bin/g\nUser=nobody\nGroup=games\n"))
check("Group= beside User= -> group=", "user=nobody\n" in _g and "group=games\n" in _g)
_g = si.unit_to_svc("g3", si.parse_unit("[Service]\nExecStart=+/bin/g\nUser=foo\nGroup=games\n"))
check("ExecStart=+ ignores Group= like User=", "group=" not in _g)
_g = si.unit_to_svc("g4", si.parse_unit("[Service]\nExecStart=/bin/g\nGroup=root\n"))
check("Group=root with no User= is the default: dropped", "group=" not in _g)
_g = si.unit_to_svc("g5", si.parse_unit("[Service]\nExecStart=/bin/g\nUser=nobody\nGroup=root\n"))
check("Group=root beside User= is a real override: kept", "group=root\n" in _g)
si.set_user_mode(si.user_context("/h", 1000, "u", {"XDG_RUNTIME_DIR": "/r"}))
_g = si.unit_to_svc("g6", si.parse_unit("[Service]\nExecStart=/bin/g\nGroup=games\n"))
check("user mode never emits group= (schema-user cannot setgid)", "group=" not in _g)
si.set_user_mode(None)
# F44 GA chrony: User=chrony with ExecStart=! — systemd runs the main process as
# root (chronyd drops privileges itself); as user=chrony it dies "Not superuser".
for pfx in ("!", "+", "-!"):
    bp = si.unit_to_svc("chronyd", si.parse_unit(
        "[Service]\nType=notify\nUser=chrony\nExecStart=%s/usr/sbin/chronyd -n\n" % pfx))
    check("ExecStart=%s ignores User= -> needs_root" % pfx, "needs_root=1\n" in bp and "user=" not in bp)
bp = si.unit_to_svc("capd", si.parse_unit("[Service]\nUser=foo\nExecStart=!!/usr/bin/foo\n"))
check("ExecStart=!! keeps User= (ambient caps exist on F44)", "user=foo\n" in bp)
# + is full privileges: the sandbox goes too; ! only drops User=
_sb = "[Service]\nUser=foo\nNoNewPrivileges=yes\nPrivateTmp=yes\nProtectSystem=strict\nProtectHome=yes\nExecStart=%s/usr/bin/foo\n"
bp = si.unit_to_svc("sbx", si.parse_unit(_sb % "+"))
check("ExecStart=+ drops the sandbox", all(k + "=0\n" in bp for k in
      ("no_new_privs", "private_tmp", "protect_system", "protect_home")) and "unsandboxed" in bp)
bp = si.unit_to_svc("sbx", si.parse_unit(_sb.replace("ExecStart=", "ExecStartPre=/usr/bin/setup\nExecStart=") % "+"))
check("ExecStart=+ with a plain ExecStartPre keeps the sandbox",
      "protect_system=full\n" in bp and "kept the sandbox" in bp)
bp = si.unit_to_svc("sbx", si.parse_unit(_sb % "!"))
check("ExecStart=! keeps the sandbox", "protect_system=full\n" in bp and "private_tmp=1\n" in bp)
check("quoted env pair", "env=FOO=a b\n" in b2)
check("second env pair", "env=BAR=c\n" in b2)

# --- EnvironmentFile -> env_file= + runtime expansion ---
be = si.unit_to_svc("chronyd", si.parse_unit(
    "[Service]\nEnvironment=A=1\nEnvironmentFile=-/etc/sysconfig/chronyd\n"
    "ExecStart=/usr/sbin/chronyd -n $OPTIONS --a=${A}\n[Install]\nWantedBy=x\n"))
check("env_file= emitted with - prefix", "env_file=-/etc/sysconfig/chronyd\n" in be)
check("$OPTIONS kept raw for PID1", "args=$OPTIONS\n" in be and "args=--a=${A}\n" in be)
check("expand_args=1 set", "expand_args=1\n" in be)
check("Environment= still env=", "env=A=1\n" in be)
check("no dropped-EnvironmentFile note", "dropped EnvironmentFile" not in be and "unresolved" not in be)
bn = si.unit_to_svc("irq", si.parse_unit(
    "[Service]\nEnvironmentFile=/etc/sysconfig/irq\nExecStart=/usr/sbin/irq --foreground\n[Install]\nWantedBy=x\n"))
check("env_file without $ args -> no expand_args", "env_file=/etc/sysconfig/irq\n" in bn and "expand_args" not in bn)
br = si.unit_to_svc("r", si.parse_unit(
    "[Service]\nEnvironmentFile=/etc/a\nEnvironmentFile=\nEnvironmentFile=%h/x\n"
    "ExecStart=/bin/r $X\n[Install]\nWantedBy=x\n"))
check("empty EnvironmentFile= resets; specifier dropped with note",
      "env_file=" not in br and "dropped EnvironmentFile=%h/x" in br and "dropped 1 unresolved" in br)
try:
    si.unit_to_svc("v", si.parse_unit(
        "[Service]\nEnvironmentFile=/etc/v\nExecStart=$BIN -x\n[Install]\nWantedBy=x\n"))
    check("variable binary with env file skipped", False)
except si.Skip:
    check("variable binary with env file skipped", True)
bb = si.unit_to_svc("bx", si.parse_unit(
    "[Service]\nEnvironment=BIN=/usr/sbin/x\nEnvironmentFile=-/etc/sysconfig/x\n"
    "ExecStart=${BIN} -n $OPTS\n[Install]\nWantedBy=x\n"))
check("binary from Environment= resolved even with env file",
      "exec=/usr/sbin/x\n" in bb and "args=$OPTS\n" in bb and "expand_args=1\n" in bb)

# --- WorkingDirectory -> working_dir= ---
def _wd(v, name="w"):
    return si.unit_to_svc(name, si.parse_unit(
        "[Service]\nWorkingDirectory=%s\nExecStart=/bin/w\n[Install]\nWantedBy=x\n" % v), unit=name)
check("WorkingDirectory absolute", "working_dir=/etc/openvpn/client\n" in _wd("/etc/openvpn/client"))
check("WorkingDirectory - prefix kept", "working_dir=-/root\n" in _wd("-/root"))
check("WorkingDirectory ~ kept", "working_dir=~\n" in _wd("~"))
check("WorkingDirectory specifier resolved", "working_dir=/run/wsvc\n" in _wd("%t/%N", "wsvc"))
bw = _wd("relative")
check("relative WorkingDirectory dropped with note",
      "working_dir" not in bw and "dropped WorkingDirectory=relative" in bw)
bw = _wd("%Q/x")
check("unknown specifier dropped with note", "working_dir" not in bw and "dropped WorkingDirectory" in bw)

# --- ExecStartPre -> exec_pre= ---
bp = si.unit_to_svc("sssd", si.parse_unit(
    "[Service]\nUser=sssd\nExecStartPre=+-/bin/chown -f -R root:sssd /etc/sssd\n"
    "ExecStartPre=+-/bin/sh -c \"/bin/chown -f -h sssd:sssd /var/lib/sss/db/*.ldb\"\n"
    "ExecStart=/usr/bin/sssd -i\n[Install]\nWantedBy=x\n"))
check("+- prefix kept, plain words unquoted", "exec_pre=+-/bin/chown -f -R root:sssd /etc/sssd\n" in bp)
check("sh -c script double-quoted", 'exec_pre=+-/bin/sh -c "/bin/chown -f -h sssd:sssd /var/lib/sss/db/*.ldb"\n' in bp)
check("no dropped-ExecStartPre note", "ExecStartPre" not in bp)
bq = si.unit_to_svc("q", si.parse_unit(
    "[Service]\nExecStartPre=/bin/sh -c \"grep '^X' /etc/a && echo \\\"y\\\" \\\\ z\"\n"
    "ExecStart=/bin/q\n[Install]\nWantedBy=x\n"))
check("quotes and backslashes escaped", 'exec_pre=/bin/sh -c "grep \'^X\' /etc/a && echo \\"y\\" \\\\ z"\n' in bq)
bm = si.unit_to_svc("mariadb", si.parse_unit(
    "[Service]\nExecStartPre=/usr/libexec/mariadb-prepare-db-dir %n\nExecStartPre=/bin/sh -c \"echo 100%% %t\"\n"
    "ExecStart=/bin/m\n[Install]\nWantedBy=x\n"))
check("%n / %t / %% specifiers expanded", "exec_pre=/usr/libexec/mariadb-prepare-db-dir mariadb.service\n" in bm
      and 'exec_pre=/bin/sh -c "echo 100% /run"\n' in bm)
try:
    si.unit_to_svc("u", si.parse_unit("[Service]\nExecStartPre=/bin/a %h\nExecStart=/bin/u\n[Install]\nWantedBy=x\n"))
    check("unknown specifier skipped", False)
except si.Skip:
    check("unknown specifier skipped", True)
be = si.unit_to_svc("e", si.parse_unit("[Service]\nExecStart=/bin/e --pid %t/e.pid --unit %n 100%%\n[Install]\nWantedBy=x\n"))
check("ExecStart specifiers expanded", "args=/run/e.pid\n" in be and "args=e.service\n" in be and "args=100%\n" in be)
for bad in ("/bin/a 100%", "/bin/a %h"):
    try:
        si.unit_to_svc("u", si.parse_unit("[Service]\nExecStart=%s\n[Install]\nWantedBy=x\n" % bad))
        check("unmappable ExecStart specifier skipped: " + bad, False)
    except si.Skip:
        check("unmappable ExecStart specifier skipped: " + bad, True)
bt = si.timer_to_svc("foo", si.parse_unit("[Timer]\nOnCalendar=daily\nUnit=bar.service\n"),
                     si.parse_unit("[Service]\nType=oneshot\nExecStartPre=/bin/prep %n\nExecStart=/bin/bar %N\n"), unit="bar")
check("timer: specifiers name the service, not the timer", "exec_pre=/bin/prep bar.service\n" in bt and "args=bar\n" in bt)
bi = si.unit_to_svc("vsh", si.parse_unit(
    "[Service]\nWorkingDirectory=/tmp/%i\nExecStartPre=/bin/prep x%Iy\nExecStart=/bin/v\n[Install]\nWantedBy=x\n"))
check("%i/%I empty on a non-instance unit (systemd semantics)",
      "working_dir=/tmp/\n" in bi and "exec_pre=/bin/prep xy\n" in bi and "Skip" not in bi)
bo = si.unit_to_svc("o", si.parse_unit(
    "[Service]\nExecStartPre=/bin/a\nExecStartPre=+/bin/b\nExecStart=/bin/o\n[Install]\nWantedBy=x\n"))
check("plain before + warns of reorder", "order changed" in bo)
br2 = si.unit_to_svc("r2", si.parse_unit(
    "[Service]\nExecStartPre=/bin/a\nExecStartPre=\nExecStartPre=/bin/b\nExecStart=/bin/r\n[Install]\nWantedBy=x\n"))
check("empty ExecStartPre= resets", "exec_pre=/bin/a" not in br2 and "exec_pre=/bin/b\n" in br2)
bv = si.unit_to_svc("v2", si.parse_unit(
    "[Service]\nEnvironmentFile=/etc/v\nExecStartPre=/bin/prep $OPTS\nExecStart=/bin/v\n[Install]\nWantedBy=x\n"))
check("$VAR only in exec_pre still sets expand_args", "exec_pre=/bin/prep $OPTS\n" in bv and "expand_args=1\n" in bv)
for bad, why in (("@/bin/a x", "prefix"), ("/bin/sh -c \"open", "quotes"), ("no-such-cmd-zz", "not found")):
    try:
        si.unit_to_svc("b", si.parse_unit("[Service]\nExecStartPre=%s\nExecStart=/bin/b\n[Install]\nWantedBy=x\n" % bad))
        check("ExecStartPre skip: " + why, False)
    except si.Skip:
        check("ExecStartPre skip: " + why, True)
try:
    si.unit_to_svc("n9", si.parse_unit("[Service]\n" + "ExecStartPre=/bin/true\n" * 9 + "ExecStart=/bin/b\n[Install]\nWantedBy=x\n"))
    check("9 ExecStartPre skipped", False)
except si.Skip:
    check("9 ExecStartPre skipped", True)

# --- ExecStart prefix stripping ---
b3 = si.unit_to_svc("p", si.parse_unit("[Service]\nExecStart=@-/bin/p p arg\n[Install]\nWantedBy=x\n"))
check("prefix chars stripped", "exec=/bin/p\n" in b3 and "args=arg\n" in b3)

# --- $VAR expansion / dropping ---
b4 = si.unit_to_svc("v", si.parse_unit(
    "[Service]\nEnvironment=OPTS=-x\nExecStart=/bin/v $OPTS $UNSET -z\n[Install]\nWantedBy=x\n"))
check("known $VAR expanded", "args=-x\n" in b4)
check("unresolved $VAR dropped", "$UNSET" not in b4 and "args=-z\n" in b4)
check("drop noted", "dropped 1 unresolved" in b4)

# --- hardening knobs: always all four, explicit ---
def hard(txt):
    return si.unit_to_svc("h", si.parse_unit("[Service]\nExecStart=/bin/h\n" + txt + "[Install]\nWantedBy=x\n"))
h0 = hard("")
check("no directives -> four explicit =0",
      all(k + "=0\n" in h0 for k in ("no_new_privs", "private_tmp", "protect_system", "protect_home")))
check("no directives -> no warning", si.WARN_PREFIX not in h0)
h1 = hard("NoNewPrivileges=yes\nPrivateTmp=true\nProtectSystem=yes\nProtectHome=yes\n")
check("all yes -> four =1",
      all(k + "=1\n" in h1 for k in ("no_new_privs", "private_tmp", "protect_system", "protect_home")))
check("all yes -> no warning", si.WARN_PREFIX not in h1)
check("ProtectSystem=full", "protect_system=full\n" in hard("ProtectSystem=full\n"))
hs = hard("ProtectSystem=strict\n")
check("ProtectSystem=strict -> full + warning",
      "protect_system=full\n" in hs and si.WARN_PREFIX + "ProtectSystem=strict" in hs)
for v in ("read-only", "tmpfs"):
    hh = hard("ProtectHome=%s\n" % v)
    check("ProtectHome=%s -> 0 + warning" % v,
          "protect_home=0\n" in hh and si.WARN_PREFIX + "ProtectHome=" + v in hh)
hn = hard("NoNewPrivileges=maybe\n")
check("unknown bool -> 0 + warning", "no_new_privs=0\n" in hn and "NoNewPrivileges=maybe" in hn)
check("last assignment wins", "private_tmp=0\n" in hard("PrivateTmp=yes\nPrivateTmp=no\n"))
hw = hard("ProtectSystem=strict\nProtectHome=tmpfs\n")
check("warnings lead the file", hw.startswith(si.WARN_PREFIX) and hw.count(si.WARN_PREFIX) == 2)

# --- SocketBindAllow/Deny= -> landlock_bind_tcp= ---
si._landlock_tcp_ok = lambda: True
# ReadWritePaths= under protect_system's read-only dirs -> rw_path= (engine
# re-binds it writable); under protect_home's empty tmpfs there is nothing to
# bind back, so that level is still lowered and warned
hp = hard("User=pihole\nProtectSystem=full\nReadWriteDirectories=/etc/pihole\n")
check("pihole-FTL: ReadWriteDirectories=/etc/pihole -> full + rw_path, no warning",
      "protect_system=full\n" in hp and "rw_path=/etc/pihole\n" in hp and si.WARN_PREFIX not in hp)
hp = hard("ProtectSystem=strict\nReadWritePaths=/etc/x\n")
check("strict + /etc path -> full + rw_path", "protect_system=full\n" in hp and "rw_path=/etc/x\n" in hp)
hp = hard("ProtectSystem=yes\nReadWritePaths=-/usr/local/state\n")
check("ProtectSystem=yes + -/usr path -> 1 + rw_path without the -",
      "protect_system=1\n" in hp and "rw_path=/usr/local/state\n" in hp)
hp = hard("ProtectSystem=yes\nReadWritePaths=/etc/x\n")
check("ProtectSystem=yes + /etc path (not read-only at 1) -> no rw_path", "rw_path" not in hp)
hp = hard("ProtectSystem=full\nProtectHome=yes\nReadWritePaths=/ /run\n")
check("a parent of the read-only dirs (/, /run) -> unchanged: the narrower mount wins",
      "protect_system=full\n" in hp and "protect_home=1\n" in hp and "rw_path" not in hp)
hp = hard("ProtectSystem=full\nProtectHome=yes\nReadWritePaths=/var/lib/x /run/x\n")
check("paths outside the read-only dirs -> unchanged, no warning",
      "protect_system=full\n" in hp and "protect_home=1\n" in hp and si.WARN_PREFIX not in hp and "rw_path" not in hp)
hp = hard("ProtectHome=yes\nReadWritePaths=/home/x\n")
check("ProtectHome=yes + /home path -> protect_home=0, warned", "protect_home=0\n" in hp and "/home/x" in hp)
hp = hard("ProtectSystem=full\nReadWritePaths=/etc/a\nReadWritePaths=\nReadWritePaths=/var/b\n")
check("ReadWritePaths= empty resets", "protect_system=full\n" in hp and "rw_path" not in hp)
hp = hard('ProtectSystem=full\nReadWritePaths="/etc/my app" -"/etc/b c"\n')
check("quoted ReadWritePaths= entries keep their spaces",
      "rw_path=/etc/my app\n" in hp and "rw_path=/etc/b c\n" in hp and '"' not in hp)
hp = hard('ProtectSystem=full\nReadWritePaths="/etc/x\n')
check("unbalanced quote -> whitespace split, warned", si.WARN_PREFIX in hp and "unbalanced" in hp)
hp = hard("ProtectSystem=full\nReadWritePaths=/etc/a/../b\n")
check("a .. path is never an rw_path: level lowered as before",
      "rw_path" not in hp and "protect_system=1\n" in hp)
hp = hard("ProtectSystem=full\nReadWritePaths=" + " ".join("/etc/p%d" % i for i in range(9)) + "\n")
check("more than 8 rw paths -> level lowered (all of /etc writable), no stale rw_path",
      "rw_path" not in hp and "protect_system=1\n" in hp and si.WARN_PREFIX + "ReadWritePaths=/etc/p8" in hp)
hp = hard("ProtectSystem=full\nReadWritePaths=/etc/a /etc/a/\n")
check("duplicate rw paths collapse", hp.count("rw_path=") == 1)
hp = si.unit_to_svc("h", si.parse_unit("[Service]\nExecStart=+/bin/h\nProtectSystem=full\nReadWritePaths=/etc/x\n"))
check("ExecStart=+ drops rw_path instead of writing rw_path=0",
      "rw_path" not in hp and "protect_system=0\n" in hp)
hp = hard("ProtectSystem=full\nReadWritePaths=-/etc/gdm/custom.conf /etc\n")
check("an rw path inside another kept one is dropped (accounts-daemon)",
      hp.count("rw_path=") == 1 and "rw_path=/etc\n" in hp)
# the cap counts emitted paths only: a covered path takes no slot
hp = hard("ProtectSystem=full\nReadWritePaths=/etc " + " ".join("/etc/p%d" % i for i in range(9)) + "\n")
check("paths under a kept parent take no cap slot",
      "protect_system=full\n" in hp and hp.count("rw_path=") == 1 and "rw_path=/etc\n" in hp and si.WARN_PREFIX not in hp)
hp = hard("ProtectSystem=full\nReadWritePaths=" + " ".join("/etc/p%d" % i for i in range(8)) + " /etc /etc/q\n")
check("a parent arriving after a full cap replaces its children",
      "protect_system=full\n" in hp and hp.count("rw_path=") == 1 and "rw_path=/etc\n" in hp and si.WARN_PREFIX not in hp)
hp = hard("ProtectSystem=full\nReadWritePaths=" + " ".join("/etc/p%d" % i for i in range(8)) + " /etc/p0/sub\n")
check("a child of a kept path with a full cap keeps the level",
      "protect_system=full\n" in hp and hp.count("rw_path=") == 8 and si.WARN_PREFIX not in hp)
hp = hard("ProtectSystem=full\nReadWritePaths=" + " ".join("/etc/p%d" % i for i in range(9)) + " /etc\n")
check("a parent arriving after an overflow still collapses its children",
      "protect_system=full\n" in hp and hp.count("rw_path=") == 1 and "rw_path=/etc\n" in hp and si.WARN_PREFIX not in hp)
hp = hard("ProtectSystem=full\nReadWritePaths=" + " ".join("/etc/p%d" % i for i in range(9)) + " /usr/lib/x\n")
check("an /etc overflow lowers to 1 and keeps the /usr path",
      "protect_system=1\n" in hp and hp.count("rw_path=") == 1 and "rw_path=/usr/lib/x\n" in hp)
hp = hard("ProtectSystem=full\nReadWritePaths=" + " ".join("/etc/p%d" % i for i in range(8)) + " /etc//p0\n")
check("a doubled-slash spelling of a kept path takes no cap slot",
      "protect_system=full\n" in hp and hp.count("rw_path=") == 8 and si.WARN_PREFIX not in hp)
with open(os.path.join(REPO, "include/ns.h")) as f:
    ns_max = next(int(l.split()[2]) for l in f if l.startswith("#define MAX_RW_PATHS"))
check("_MAX_RW_PATHS matches ns.h MAX_RW_PATHS", getattr(si, "_MAX_RW_PATHS", None) == ns_max)

def sb(txt):
    return hard(txt)
s1 = sb("SocketBindAllow=tcp:443\nSocketBindAllow=80\nSocketBindDeny=any\n")
check("SocketBind allow-list over deny any -> landlock_bind_tcp (+0 for ephemeral)",
      "landlock_bind_tcp=0,80,443\n" in s1)
check("SocketBind deny any -> UDP-not-enforced warning", si.WARN_PREFIX + "SocketBindDeny" in s1 and "UDP" in s1)
s2 = sb("SocketBindAllow=tcp:8000-8002\nSocketBindDeny=tcp\n")
check("port range expanded, TCP-only deny -> no warning",
      "landlock_bind_tcp=0,8000,8001,8002\n" in s2 and si.WARN_PREFIX not in s2)
check("deny all TCP, no allow -> ephemeral only", "landlock_bind_tcp=0\n" in sb("SocketBindDeny=tcp\n"))
check("allow without deny -> nothing (systemd allows anyway)",
      "\nlandlock_bind_tcp=" not in sb("SocketBindAllow=tcp:443\n"))
s3 = sb("SocketBindAllow=tcp\nSocketBindDeny=any\n")
check("all TCP allowed -> no landlock_bind_tcp", "\nlandlock_bind_tcp=" not in s3)
s4 = sb("SocketBindAllow=10000-65535\nSocketBindDeny=tcp\n")
check("more than 15 ports -> not translated + warning",
      "\nlandlock_bind_tcp=" not in s4 and si.WARN_PREFIX + "SocketBindAllow" in s4)
s5 = sb("SocketBindDeny=tcp:22\n")
check("partial deny -> not translated + warning",
      "\nlandlock_bind_tcp=" not in s5 and si.WARN_PREFIX + "SocketBindDeny" in s5)
s6 = sb("SocketBindDeny=ipv6:tcp\n")
check("one-family deny -> not translated + warning",
      "\nlandlock_bind_tcp=" not in s6 and si.WARN_PREFIX + "SocketBindDeny" in s6)
s7 = sb("SocketBindAllow=ipv4:tcp:80\nSocketBindDeny=tcp\n")
check("one-family allow -> both families + warning",
      "landlock_bind_tcp=0,80\n" in s7 and si.WARN_PREFIX + "SocketBindAllow" in s7)
check("same ports both families -> no warning",
      si.WARN_PREFIX not in sb("SocketBindAllow=ipv4:tcp:80\nSocketBindAllow=ipv6:tcp:80\nSocketBindDeny=tcp\n"))
check("empty assignment resets the list",
      "landlock_bind_tcp=0,443\n" in sb("SocketBindAllow=80\nSocketBindAllow=\nSocketBindAllow=443\nSocketBindDeny=tcp\n"))
check("udp-only allow ignored", "landlock_bind_tcp=0\n" in sb("SocketBindAllow=udp:53\nSocketBindDeny=tcp\n"))
s8 = sb("SocketBindAllow=tcp:http\nSocketBindDeny=tcp\n")
check("bad rule -> not translated + warning", "\nlandlock_bind_tcp=" not in s8 and "tcp:http" in s8)
s9 = si.unit_to_svc("p", si.parse_unit(
    "[Service]\nExecStart=+/bin/p\nSocketBindAllow=443\nSocketBindDeny=tcp\n[Install]\nWantedBy=x\n"))
check("ExecStart=+ keeps SocketBind (cgroup-level in systemd)", "landlock_bind_tcp=0,443\n" in s9)

s10 = sb("SocketBindAllow=ipv4\nSocketBindAllow=ipv6:tcp:443\nSocketBindDeny=tcp\n")
check("one family all, other limited -> not translated, honest warning",
      "\nlandlock_bind_tcp=" not in s10 and "not translated: one address family" in s10
      and "applied to both" not in s10)
for bad in ("tcp:", "ipv4:", "ipv6:tcp:", "tcp:80:"):
    sx = sb("SocketBindDeny=%s\n" % bad)
    check("trailing colon %r rejected like systemd" % bad,
          "\nlandlock_bind_tcp=" not in sx and "SocketBindDeny=%s not understood" % bad in sx)
s11 = sb("SocketBindAllow=443\nSocketBindAllow=\nSocketBindAllow=tcp:http\nSocketBindDeny=tcp\n")
check("bad-rule warning names only the bad rule", "SocketBindAllow=tcp:http not understood" in s11)
check("all TCP + ports allowed -> no bogus too-many warning",
      si.WARN_PREFIX not in sb("SocketBindAllow=tcp\nSocketBindAllow=443\nSocketBindDeny=tcp\n"))
check("huge range repeated -> too-many warning", "more than 15 ports" in
      sb("SocketBindAllow=1-65535\n" * 128 + "SocketBindDeny=tcp\n"))
s12 = si.unit_to_svc("p", si.parse_unit(
    "[Service]\nExecStart=+/bin/p\nSocketBindAllow=443\nSocketBindDeny=tcp\n[Install]\nWantedBy=x\n"))
check("ExecStart=+ warning admits SocketBind kept", "SocketBind kept" in s12)
si._landlock_tcp_ok = lambda: False
s13 = sb("SocketBindAllow=443\nSocketBindDeny=tcp\n")
check("no Landlock TCP -> not translated + warning",
      "\nlandlock_bind_tcp=" not in s13 and "kernel lacks Landlock" in s13)
si._landlock_tcp_ok = lambda: True

check("system mode: Environment= specifiers left alone",
      "env=FMT=100%%\n" in hard("Environment=FMT=100%%\n"))

# --- ExecStop= / ExecStopPost= -> exec_stop= / exec_stop_post= ---
si.set_user_mode(si.user_context("/home/u", 1000, "u", {"XDG_RUNTIME_DIR": "/run/user/1000"}))
q = si.unit_to_svc("probe", si.parse_unit(
    "[Service]\nType=notify\nExecStart=/usr/bin/podman run --name systemd-%N -d img\n"
    "ExecStop=/usr/bin/podman rm -v -f -i systemd-%N\n"
    "ExecStopPost=-/usr/bin/podman rm -v -f -i systemd-%N\n[Install]\nWantedBy=x\n"))
check("ExecStop mapped, specifiers expanded",
      "exec_stop=/usr/bin/podman rm -v -f -i systemd-probe\n" in q)
check("ExecStopPost keeps its - prefix",
      "exec_stop_post=-/usr/bin/podman rm -v -f -i systemd-probe\n" in q)
check("no ExecStop -> no exec_stop", "exec_stop" not in hard(""))
check("empty ExecStop resets",
      "exec_stop=" not in hard("ExecStop=/bin/a\nExecStop=\n"))
check("ExecStop=+ dropped with a warning, unit still imported",
      "exec_stop" not in hard("ExecStop=+/bin/a\n") and "ExecStop not translated" in hard("ExecStop=+/bin/a\n"))
hv = hard("Environment=OPT=-q\nExecStop=/bin/foo $OPT\nExecStop=/bin/kill -s TERM $MAINPID\n")
check("ExecStop $VAR expanded from Environment=", "exec_stop=/bin/foo -q\n" in hv)
check("ExecStop with $MAINPID dropped with a warning",
      "exec_stop=/bin/kill" not in hv and si.WARN_PREFIX + "ExecStop=/bin/kill" in hv)
hl40 = hard("ExecStop=/bin/a " + " ".join(["x"] * 40) + "\n")
check("ExecStop over 32 words dropped with a warning", "exec_stop=" not in hl40 and "ExecStop" in hl40)
si.set_user_mode(None)
check("system mode: ExecStop not mapped", "exec_stop" not in hard("ExecStop=/bin/a\n"))

check("system mode: no main_pid_notify", "main_pid_notify" not in hard("Type=notify\nNotifyAccess=all\n"))
si.set_user_mode(si.user_context("/home/u", 1000, "u", {"XDG_RUNTIME_DIR": "/run/user/1000"}))
check("Type=notify + NotifyAccess=all -> main_pid_notify=1",
      "main_pid_notify=1\n" in hard("Type=notify\nNotifyAccess=all\n"))
check("Type=notify alone -> no main_pid_notify", "main_pid_notify" not in hard("Type=notify\n"))
check("NotifyAccess=all without notify -> no main_pid_notify",
      "main_pid_notify" not in hard("NotifyAccess=all\n"))
si.set_user_mode(None)

# --- podman limits -> verify_*_max= (user mode) ---
si.set_user_mode(si.user_context("/home/u", 1000, "u", {"XDG_RUNTIME_DIR": "/run/user/1000"}))
def pod(args, tail=""):
    return si.unit_to_svc("p", si.parse_unit(
        "[X-Container]\nImage=img\n[Service]\nType=notify\nExecStart=/usr/bin/podman run --name x %s -d img%s\n"
        "[Install]\nWantedBy=x\n" % (args, tail)))
check("verify_keys_forms: --memory=64m", "verify_memory_max=67108864\n" in pod("--memory=64m"))
check("notify with verify_* limits and no TimeoutStartSec= -> start_timeout_sec=90: READY=1 is its only road to ready",
      "start_timeout_sec=90\n" in pod("--memory=64m") and "start_timeout_sec" not in pod(""))
check("verify_keys_forms: -m 1g", "verify_memory_max=1073741824\n" in pod("-m 1g"))
check("verify_keys_forms: --memory 512k", "verify_memory_max=524288\n" in pod("--memory 512k"))
check("verify_keys_forms: --cpus=1.5", "verify_cpu_max=150000 100000\n" in pod("--cpus=1.5"))
check("verify_keys_forms: --cpus 0.25", "verify_cpu_max=25000 100000\n" in pod("--cpus 0.25"))
check("verify_keys_forms: --pids-limit 100", "verify_pids_max=100\n" in pod("--pids-limit 100"))
check("verify_keys_forms: --pids-limit=50", "verify_pids_max=50\n" in pod("--pids-limit=50"))
bm = pod("--memory 64x")
check("verify_keys_forms: bad memory -> no key + warning",
      "verify_memory_max" not in bm and si.WARN_PREFIX in bm and "--memory" in bm)
check("verify_keys_forms: no limits -> no keys", "verify_" not in pod(""))
check("verify_keys_forms: args after the image are the container's",
      "verify_" not in pod("", " app --memory 64m"))
check("verify_keys_forms: not a Quadlet unit -> no keys",
      "verify_" not in hard("ExecStart=/usr/bin/podman run --memory 64m -d img\n"))
check("verify_keys_forms: non-podman exec -> no keys", "verify_" not in hard("ExecStart=/usr/bin/foo --memory 64m\n"))
check("verify: --cpus truncated like podman", "verify_cpu_max=28999 100000\n" in pod("--cpus=0.29"))
check("verify: zero means no limit", "verify_" not in pod("--memory=0 --cpus=0 --pids-limit=0"))
check("verify: attached -m512m", "verify_memory_max=536870912\n" in pod("-m512m"))
nf = si.unit_to_svc("p", si.parse_unit("[X-Container]\nImage=img\nExec=a b c d e f g\n[Service]\nType=notify\nExecStart=/usr/bin/podman run --memory 64m -d img\n"))
check("verify: image position unknown -> warning, not silence", "verify_" not in nf and "not verified" in nf)
nn = si.unit_to_svc("p", si.parse_unit("[X-Container]\nImage=img\n[Service]\nType=simple\nExecStart=/usr/bin/podman run --memory 64m img\n"))
check("verify: no keys without Type=notify", "verify_" not in nn)
# final review (I2-I4)
def quad(xc, args, image, tail=""):
    return si.unit_to_svc("q", si.parse_unit(
        "[X-Container]\n%s\n[Service]\nType=notify\nExecStart=/usr/bin/podman run --name x %s -d %s%s\n"
        "[Install]\nWantedBy=x\n" % (xc, args, image, tail)))
qh = quad("Image=nginx\nExec=app run", "--memory 1g --hostname nginx --cpus=1.5 --pids-limit 100", "nginx", " app run")
check("I3: image found by position, not first match",
      "verify_memory_max=1073741824\n" in qh and "verify_cpu_max=150000 100000\n" in qh and "verify_pids_max=100\n" in qh)
qi = quad("Image=web.image", "--memory 64m", "docker.io/library/nginx:latest")
check("I3: .image unit -> resolved image still found", "verify_memory_max=67108864\n" in qi)
for form, want in (("1.5g", 1610612736), ("512MiB", 536870912), ("64mb", 67108864), ("1t", 1 << 40), ("2048", 2048)):
    check("I4: memory %s" % form, "verify_memory_max=%d\n" % want in pod("--memory %s" % form))
check("I4: cpus .5", "verify_cpu_max=50000 100000\n" in pod("--cpus .5"))
check("I2: Quadlet unit without TimeoutStopSec -> stop grace past podman's 10 s",
      "stop_timeout_sec=15\n" in quad("Image=img", "", "img"))
check("I2: StopTimeout= honoured", "stop_timeout_sec=35\n" in quad("Image=img\nStopTimeout=30", "", "img"))
check("I2: TimeoutStopSec= still wins", "stop_timeout_sec=7\n" in si.unit_to_svc("q", si.parse_unit(
      "[X-Container]\nImage=img\n[Service]\nType=notify\nTimeoutStopSec=7\nExecStart=/usr/bin/podman run -d img\n")))
POD = ("[X-Pod]\nPodName=web\n%s\n[Service]\nType=forking\nPIDFile=/run/web-pod.pid\n"
       "ExecStart=/usr/bin/podman pod start web\nExecStop=/usr/bin/podman pod stop --ignore --time=%s web\n")
pod_svc = lambda st, t: si.unit_to_svc("web-pod", si.parse_unit(POD % (st, t)))
check("I2: Quadlet pod -> stop grace past podman pod stop's 10 s", "stop_timeout_sec=15\n" in pod_svc("", "10"))
check("I2: pod StopTimeout= honoured", "stop_timeout_sec=35\n" in pod_svc("StopTimeout=30", "30"))
check("I2: StopTimeout=0 is 0, not unset", "stop_timeout_sec=5\n" in pod_svc("StopTimeout=0", "0"))
check("I2: a larger --time in ExecStop wins (drop-in)", "stop_timeout_sec=65\n" in pod_svc("", "60"))
b = pod_svc("StopTimeout=2min30x", "10")
check("I2: unparseable StopTimeout= warns, 10 s assumed",
      "stop_timeout_sec=15\n" in b and "StopTimeout=2min30x unrecognised" in b)
check("I2: Quadlet kube -> kube down's 10 s", "stop_timeout_sec=15\n" in si.unit_to_svc("k", si.parse_unit(
      "[X-Kube]\n[Service]\nType=notify\nExecStart=/usr/bin/podman kube play --replace k.yaml\n"
      "ExecStopPost=/usr/bin/podman kube down k.yaml\n")))
check("I2: hand-written podman stop -t 20 -> 25", "stop_timeout_sec=25\n" in si.unit_to_svc("h", si.parse_unit(
      "[Service]\nExecStart=/usr/bin/podman run img\nExecStop=/usr/bin/podman stop -t 20 h\n")))
check("I2: plain unit keeps the default grace", "stop_timeout_sec" not in si.unit_to_svc("p", si.parse_unit(
      "[Service]\nExecStart=/bin/p\nExecStop=/bin/kill -t 5\n")))
si.set_user_mode(None)
check("verify_keys_forms: system mode -> no keys", "verify_" not in pod("--memory=64m"))

# --- Limit*= -> limit_*= ---
hl = hard("LimitNOFILE=1024:524288\nLimitMEMLOCK=infinity\nLimitNICE=-19\nLimitRTPRIO=70\nLimitCORE=8M\n")
check("Limit*= translated",
      all(x in hl for x in ("limit_nofile=1024:524288\n", "limit_memlock=infinity\n",
                            "limit_nice=-19\n", "limit_rtprio=70\n", "limit_core=8M\n")))
check("Limit*= -> no warning", si.WARN_PREFIX not in hl)
hb = hard("LimitCPU=30s\nLimitNOFILE=-5\nLimitAS=1P\n")
check("unsupported Limit values dropped + warned",
      "limit_" not in hb and hb.count(si.WARN_PREFIX) == 3)
hr = hard("LimitNOFILE=infinity:4096\nLimitSTACK=8192:1024\nLimitNICE=-25\nLimitAS=99999999999999T\n")
check("Limit values PID 1 rejects are dropped + warned",
      "limit_" not in hr and hr.count(si.WARN_PREFIX) == 4)
check("Limit last assignment wins", "limit_nofile=2048\n" in hard("LimitNOFILE=1024\nLimitNOFILE=2048\n"))

# --- ratholes -> Skip ---
def skipped(name, txt):
    try:
        si.unit_to_svc(name, si.parse_unit(txt))
        return False
    except si.Skip:
        return True
bn = si.unit_to_svc("n", si.parse_unit("[Service]\nType=notify\nExecStart=/bin/n\n"))
check("Type=notify -> notify=1", "notify=1\n" in bn and "oneshot=1" not in bn)
bnr = si.unit_to_svc("nr", si.parse_unit("[Service]\nType=notify-reload\nExecStart=/bin/nr\n"))
check("Type=notify-reload -> notify=1", "notify=1\n" in bnr)
bw = si.unit_to_svc("w", si.parse_unit("[Service]\nType=notify\nWatchdogSec=3min\nExecStart=/bin/w\n"))
check("WatchdogSec=3min -> watchdog_sec=180", "watchdog_sec=180\n" in bw)
bw = si.unit_to_svc("w", si.parse_unit("[Service]\nType=notify\nWatchdogSec=1min 30s\nExecStart=/bin/w\n"))
check("WatchdogSec=1min 30s -> 90", "watchdog_sec=90\n" in bw)
bw = si.unit_to_svc("w", si.parse_unit("[Service]\nType=notify\nWatchdogSec=500ms\nExecStart=/bin/w\n"))
check("WatchdogSec=500ms rounds up to 1", "watchdog_sec=1\n" in bw)
bw = si.unit_to_svc("w", si.parse_unit("[Service]\nType=notify\nWatchdogSec=0\nExecStart=/bin/w\n"))
check("WatchdogSec=0 -> off", "watchdog_sec" not in bw)
bw = si.unit_to_svc("w", si.parse_unit("[Service]\nType=notify\nWatchdogSec=30bogus\nExecStart=/bin/w\n"))
check("WatchdogSec bad unit -> warn, off", "watchdog_sec=" not in bw and "WatchdogSec=30bogus unrecognised" in bw)
bw = si.unit_to_svc("w", si.parse_unit("[Service]\nWatchdogSec=30\nExecStart=/bin/w\n"))
check("WatchdogSec without notify -> dropped w/ warn", "watchdog_sec=" not in bw and "without Type=notify" in bw)
def stopsvc(extra):
    return si.unit_to_svc("t", si.parse_unit("[Service]\n" + extra + "ExecStart=/bin/t\n"))
check("TimeoutStopSec=30 -> stop_timeout_sec=30", "stop_timeout_sec=30\n" in stopsvc("TimeoutStopSec=30\n"))
check("TimeoutStopSec=2min -> 120", "stop_timeout_sec=120\n" in stopsvc("TimeoutStopSec=2min\n"))
check("TimeoutSec= sets the stop grace too", "stop_timeout_sec=45\n" in stopsvc("TimeoutSec=45\n"))
check("later TimeoutStopSec wins over TimeoutSec", "stop_timeout_sec=20\n" in stopsvc("TimeoutSec=45\nTimeoutStopSec=20\n"))
check("later TimeoutSec wins over TimeoutStopSec", "stop_timeout_sec=120\n" in stopsvc("TimeoutStopSec=30\nTimeoutSec=120\n"))
b = stopsvc("TimeoutStopSec=infinity\n")
check("TimeoutStopSec=infinity -> 300 w/ warn", "stop_timeout_sec=300\n" in b and "no limit" in b)
check("TimeoutStopSec=0 -> 300 w/ warn", "stop_timeout_sec=300\n" in stopsvc("TimeoutStopSec=0\n"))
check("TimeoutSec=0 warning names TimeoutSec", "TimeoutSec=0 (no limit)" in stopsvc("TimeoutSec=0\n"))
b = stopsvc("TimeoutStopSec=10min\n")
check("TimeoutStopSec=10min capped at 300 w/ warn", "stop_timeout_sec=300\n" in b and "capped at 300" in b)
b = stopsvc("TimeoutStopSec=30bogus\n")
check("TimeoutStopSec bad unit -> warn, default", "stop_timeout_sec=" not in b and "TimeoutStopSec=30bogus unrecognised" in b)
check("no TimeoutStopSec -> default", "stop_timeout_sec=" not in stopsvc(""))
bs = si.unit_to_svc("s", si.parse_unit("[Service]\nType=simple\nExecStart=/bin/s\n"))
check("Type=simple has no notify", "notify=" not in bs)
check("Type=forking skipped", skipped("f", "[Service]\nType=forking\nExecStart=/bin/f\n"))
check("Type=forking with %t PIDFile skipped", skipped("f", "[Service]\nType=forking\nPIDFile=%t/f.pid\nExecStart=/bin/f\n"))
bf = si.unit_to_svc("f", si.parse_unit("[Service]\nType=forking\nPIDFile=/run/f.pid\nExecStart=/bin/f\n"))
check("Type=forking + PIDFile -> pid_file", "pid_file=/run/f.pid\n" in bf and "notify=" not in bf)
check("Type=dbus without BusName skipped", skipped("d", "[Service]\nType=dbus\nExecStart=/bin/d\n"))
bd = si.unit_to_svc("nm", si.parse_unit("[Service]\nType=dbus\nBusName=org.freedesktop.NetworkManager\nExecStart=/usr/sbin/NetworkManager --no-daemon\n"))
check("Type=dbus -> ready_bus_name", "ready_bus_name=org.freedesktop.NetworkManager\n" in bd and "notify=" not in bd)
check("template skipped", skipped("t@", "[Service]\nExecStart=/bin/t\n"))
check("no ExecStart skipped", skipped("e", "[Service]\nType=simple\n"))

# --- .timer translation ---
for cal, want in (("daily", "00:00"), ("weekly", "Mon 00:00"), ("monthly", "1 00:00"),
                  ("Sun *-*-* 01:00:00", "Sun 01:00"), ("*-*-15 03:30", "15 03:30"),
                  ("hourly", "*:00"), ("*-*-* *:00:00", "*:00"),
                  ("Sun *-*-1..7 1:00:00", "Sun 1..7 01:00"), ("Mon..Fri 09:00", "Mon..Fri 09:00"),
                  ("Mon *-*-15 01:00", "Mon 15 01:00"), ("Sat", "Sat 00:00"), ("*:0/15", "*:0,15,30,45"),
                  ("*-*-1,15 00:00", "1,15 00:00"), ("Sat,Sun 10:00", "Sun,Sat 10:00"), ("4:10", "04:10"),
                  ("*-*-* 8..17:30", "8..17:30"), ("Mon..Fri *-*-* 09:00:00", "Mon..Fri 09:00"),
                  ("*-01-01 00:00", None), ("12:00:30", None), ("quarterly", None), ("*:*/0", None),
                  ("Fri..Mon 00:00", None), ("*-*-* 8..17/2:00", "8,10,12,14,16:00"),
                  ("*-*-* 5/1:00", "5..23:00"), ("Sat..Sun *-*-* 02:00", "Sun,Sat 02:00"),
                  ("Mon..Sun 00:00", "00:00"), ("Sun..Sat 00:00", None)):
    check("calendar %r -> %r" % (cal, want), si._calendar(cal) == want)
svcu = si.parse_unit("[Service]\nType=oneshot\nExecStart=/usr/sbin/logrotate /etc/logrotate.conf\n")
bt = si.timer_to_svc("logrotate", si.parse_unit("[Timer]\nOnCalendar=daily\nRandomizedDelaySec=1h\nPersistent=true\n"), svcu)
check("timer -> on_calendar + persistent, no oneshot/no_restart, notes drop",
      "on_calendar=00:00\n" in bt and "persistent=1\n" in bt and "oneshot=" not in bt
      and "no_restart=" not in bt and "randomized_delay_sec=3600\n" in bt and "RandomizedDelaySec" not in bt
      and "no [Install]" not in bt)
bt = si.timer_to_svc("mc", si.parse_unit("[Timer]\nOnBootSec=10min\nOnUnitInactiveSec=3h\n"), svcu)
check("OnBootSec/OnUnitInactiveSec -> on_boot_sec/on_active_sec", "on_boot_sec=600\n" in bt and "on_active_sec=10800\n" in bt)
bt = si.timer_to_svc("mc", si.parse_unit("[Timer]\nOnUnitActiveSec=1d\n"), svcu)
check("OnUnitActiveSec alone also arms the first fire", "on_boot_sec=86400\n" in bt and "on_active_sec=86400\n" in bt)
try:
    si.timer_to_svc("x", si.parse_unit("[Timer]\nOnCalendar=*-01-01 09:00\n"), svcu); ok = False
except si.Skip:
    ok = True
check("inexpressible OnCalendar skipped", ok)
bt = si.timer_to_svc("h", si.parse_unit("[Timer]\nOnCalendar=hourly\nRandomizedDelaySec=1h\n"), svcu)
check("hourly -> wall-aligned on_calendar=*:00", "on_calendar=*:00\n" in bt and "on_boot_sec" not in bt and "on_active_sec" not in bt)
bt = si.timer_to_svc("two", si.parse_unit("[Timer]\nOnCalendar=Mon 03:00\nOnCalendar=Thu 03:00\n"), svcu)
check("two OnCalendar= -> two on_calendar= lines", "on_calendar=Mon 03:00\non_calendar=Thu 03:00\n" in bt)
try:
    si.timer_to_svc("five", si.parse_unit("[Timer]\n" + "".join("OnCalendar=%d:00\n" % i for i in range(5))), svcu); ok = False
except si.Skip as e:
    ok = "limit 4" in str(e)
check("five OnCalendar= skipped (limit 4)", ok)
bt = si.timer_to_svc("ga", si.parse_unit("[Timer]\nOnActiveSec=2min\n"), svcu)
check("OnActiveSec= alone -> on_boot_sec", "on_boot_sec=120\n" in bt and "on_active_sec" not in bt)
bt = si.timer_to_svc("rd", si.parse_unit("[Timer]\nOnCalendar=daily\nRandomizedDelaySec=1week\n"), svcu)
check("RandomizedDelaySec=1week -> 604800", "randomized_delay_sec=604800\n" in bt)
bb = si.unit_to_svc("b", si.parse_unit("[Service]\nExecStart=/bin/bash -c 'echo $X; run ${Y}'\nEnvironment=Y=1\n"))
check("$VAR inside a word left for the shell, ${VAR} expanded", "args=echo $X; run 1\n" in bb)

# --- .socket translation ---
sl, sn = si.socket_lines(si.parse_unit(
    "[Socket]\nListenStream=/run/pcscd/pcscd.comm\nListenFIFO=/run/x.fifo\nListenDatagram=514\n"
    "ListenStream=[::1]:631\nSocketMode=0666\nSocketUser=pcscd\nSocketGroup=pcscd\nRemoveOnStop=on\n"))
check("socket listeners + owner/mode", sl == ["listen=stream:/run/pcscd/pcscd.comm", "listen=fifo:/run/x.fifo",
      "listen=dgram:514", "listen=stream:[::1]:631", "socket_mode=0666", "socket_user=pcscd",
      "socket_group=pcscd"] and sn == ["dropped RemoveOnStop"])
sl, _ = si.socket_lines(si.parse_unit("[Socket]\nListenStream=/a\nListenStream=\nListenSequentialPacket=@ISCSI\nListenStream=%t/b.sock\n"))
check("empty Listen resets, @abstract kept, %t -> /run", sl == ["listen=seqpacket:@ISCSI", "listen=stream:/run/b.sock"])
for bad in ("Accept=yes\nListenStream=22", "ListenNetlink=kobject-uevent 1", "ListenStream=%h/x",
            "ListenFIFO=@x", "SocketMode=0600", "ListenStream=" + "\nListenStream=".join("/%d" % i for i in range(5)),
            "ListenStream=localhost:80"):
    try:
        si.socket_lines(si.parse_unit("[Socket]\n" + bad + "\n")); ok = False
    except si.Skip:
        ok = True
    check("socket skipped: " + bad.split("\n")[0], ok)
cu = si.unit_to_svc("cups", si.parse_unit("[Service]\nExecStart=/usr/bin/cupsd -l\nType=notify\nRestart=on-failure\n"),
                    si.parse_unit("[Socket]\nListenStream=/run/cups/cups.sock\n"), lazy=True)
check("socket service: listen + lazy, no [Install] note", "listen=stream:/run/cups/cups.sock\n" in cu
      and "listen_lazy=1\n" in cu and "no [Install]" not in cu and "notify=1\n" in cu)

# --- Condition*/Assert* ---
si._FACTS = {"virt": "none", "virt_kind": None, "userns": False, "security": {"audit"}, "cgroup_v2": True,
             "controllers": {"cpu", "memory", "io"}, "cpus": 4, "arch": "x86-64"}
def cond(txt):
    return si.condition_lines(si.parse_unit("[Unit]\n" + txt + "\n"))
def cond_skip(txt):
    try:
        cond(txt); return False
    except si.Skip:
        return True
check("runtime conditions translated with | and !",
      cond("ConditionPathExists=!/etc/plasma-setup-done\nConditionKernelCommandLine=!rd.live.image\n"
           "AssertPathExists=/etc/mdadm.conf\nConditionDirectoryNotEmpty=|/etc/sssd/conf.d/\nConditionACPower=true")
      == ["condition=path_exists:!/etc/plasma-setup-done", "condition=kernel_cmdline:!rd.live.image",
          "condition=path_exists:/etc/mdadm.conf", "condition=dir_not_empty:|/etc/sssd/conf.d/",
          "condition=ac_power:true"])
check("empty Condition resets", cond("ConditionPathExists=/a\nConditionPathExists=\nConditionPathExists=/b")
      == ["condition=path_exists:/b"])
check("static true dropped", cond("ConditionVirtualization=no\nConditionCPUs=>1\nConditionVirtualization=!container\n"
      "ConditionControlGroupController=v2\nConditionCapability=CAP_SYS_ADMIN\nConditionSecurity=!selinux\n"
      "ConditionFirstBoot=no\nConditionArchitecture=x86-64") == [])
for t in ("ConditionVirtualization=vm", "ConditionVirtualization=yes", "ConditionVirtualization=kvm",
          "ConditionCPUs=>=8", "ConditionSecurity=selinux", "ConditionFirstBoot=yes",
          "ConditionControlGroupController=v1", "ConditionControlGroupController=cpu rdma",
          "ConditionNeedsUpdate=/etc", "ConditionSecurity=ima", "ConditionPathExists=%t/x",
          "ConditionArchitecture=arm64"):
    check("skipped: " + t, cond_skip(t))
check("static |-condition true satisfies the group",
      cond("ConditionVirtualization=|no\nConditionPathExists=|/nope") == [])
check("static |-condition false leaves runtime triggers",
      cond("ConditionVirtualization=|vm\nConditionPathExists=|/x") == ["condition=path_exists:|/x"])
check("only static |-conditions, none true -> skip", cond_skip("ConditionVirtualization=|vm\nConditionCPUs=|>8"))
check("BindsTo .device -> device path condition",
      cond("BindsTo=dev-virtio\\x2dports-org.qemu.guest_agent.0.device") ==
      ["condition=path_exists:/dev/virtio-ports/org.qemu.guest_agent.0"])
si._FACTS["virt"], si._FACTS["virt_kind"] = "kvm", "vm"
check("in a VM: Virtualization=vm/kvm hold, =no skips",
      cond("ConditionVirtualization=vm\nConditionVirtualization=kvm") == [] and cond_skip("ConditionVirtualization=no"))
si._FACTS["virt"], si._FACTS["virt_kind"] = "none", None
check("private-users: !private-users holds outside a userns, private-users skips",
      cond("ConditionVirtualization=!private-users") == [] and cond_skip("ConditionVirtualization=private-users"))
si._FACTS["userns"] = True
check("in a userns: private-users holds", cond("ConditionVirtualization=private-users") == [])
si._FACTS["userns"] = False
sm = si.unit_to_svc("smartd", si.parse_unit("[Unit]\nConditionVirtualization=no\nConditionPathExists=/etc/smartd.conf\n"
                                            "[Service]\nType=notify\nExecStart=/usr/sbin/smartd -n\n[Install]\nWantedBy=x\n"))
check("unit_to_svc carries condition lines", "condition=path_exists:/etc/smartd.conf\n" in sm)
tm = si.timer_to_svc("logrotate", si.parse_unit("[Unit]\nConditionACPower=true\n[Timer]\nOnCalendar=daily\n"),
                     si.parse_unit("[Unit]\nConditionPathExists=/etc/logrotate.conf\n[Service]\nType=oneshot\nExecStart=/usr/sbin/logrotate /etc/logrotate.conf\n"))
check("non-/dev device unit skipped", cond_skip("BindsTo=sys-subsystem-net-devices-wg0.device"))
try:
    si.timer_to_svc("t", si.parse_unit("[Unit]\nConditionPathExists=|/a\n[Timer]\nOnCalendar=daily\n"),
                    si.parse_unit("[Unit]\nConditionPathExists=|/b\nConditionPathExists=|/c\n[Service]\nExecStart=/bin/t\n")); ok = False
except si.Skip:
    ok = True
check("|-groups on both timer and service skipped", ok)
try:
    si.timer_to_svc("t", si.parse_unit("[Unit]\n" + "".join("ConditionPathExists=/t%d\n" % i for i in range(5)) + "[Timer]\nOnCalendar=daily\n"),
                    si.parse_unit("[Unit]\n" + "".join("ConditionPathExists=/s%d\n" % i for i in range(4)) + "[Service]\nExecStart=/bin/t\n")); ok = False
except si.Skip:
    ok = True
check("timer + service conditions over 8 skipped", ok)
check("timer + service conditions both kept", "condition=ac_power:true" in tm and "condition=path_exists:/etc/logrotate.conf" in tm)

# --- Requires=/After= -> dep= ---
known = {"dbus", "polkitd", "tuned", "auditd", "network-manager", "cups"}
dl, dn = si.dep_lines("tuned-ppd", si.parse_unit(
    "[Unit]\nRequires=tuned.service\nAfter=tuned.service network.target auditd.service\n[Service]\nType=dbus\nBusName=x\n"), known)
check("Type=dbus + Requires -> dbus, polkitd, then tuned; plain After= not a dep", dl == ["dep=dbus", "dep=polkitd", "dep=tuned"] and dn == [])
# --- After=/Before= -> after=/before= (ordering only) ---
u = si.parse_unit("[Unit]\nRequires=tuned.service\nAfter=tuned.service network.target auditd.service cups.socket"
                  " getty@tty1.service gone.service tuned-ppd.service\nBefore=network-manager.service\n"
                  "[Service]\nExecStart=/bin/x\n")
ol, on = si.order_lines("tuned-ppd", u, known, ["dep=tuned"])
check("After= -> after= for known units; dep'd, targets, templates, unknown and self left out",
      ol == ["after=auditd", "after=cups", "before=network-manager"] and on == [])
ol, _ = si.order_lines("x", si.parse_unit("[Unit]\nRequires=cups.service\nBefore=cups.service auditd.service\n"), known, ["dep=cups"])
check("Before= on a dep'd unit left out (PID 1 would drop it as a cycle)", ol == ["before=auditd"])
ol, _ = si.order_lines("x", si.parse_unit("[Unit]\nAfter=dbus-broker.service NetworkManager.service\n"), known, [])
check("After= resolves aliases", ol == ["after=dbus", "after=network-manager"])
ol, _ = si.order_lines("x", si.parse_unit("[Unit]\nAfter=auditd.service\n"), set(), [])
check("no known set -> no order lines", ol == [])
kn = known | {"o%d" % i for i in range(18)}
ol, on = si.order_lines("x", si.parse_unit("[Unit]\nAfter=" + " ".join("o%d.service" % i for i in range(18)) + "\n"), kn, [])
check("after= capped at 16 with a note", len(ol) == 16 and on == ["dropped After on o16 o17 (limit 16)"])
body = si.unit_to_svc("tuned-ppd", u, known=known)
check("unit_to_svc writes after=/before=", "after=auditd" in body and "before=network-manager" in body
      and "after=tuned" not in body)
dl, _ = si.dep_lines("bd", si.parse_unit("[Service]\nType=dbus\nBusName=x\n"), {"dbus"})
check("Type=dbus without a polkitd.svc -> dbus only", dl == ["dep=dbus"])
fw = "[Unit]\nPartOf=dbus.service\n[Service]\nExecStart=/usr/bin/firewalld --nofork\n[Install]\nAlias=dbus-org.fedoraproject.FirewallD1.service\n"
dl, _ = si.dep_lines("firewalld", si.parse_unit(fw), known)
check("simple bus daemon (firewalld: PartOf=dbus + Alias=dbus-org.*) -> dbus, polkitd", dl == ["dep=dbus", "dep=polkitd"])
dl, _ = si.dep_lines("x", si.parse_unit("[Unit]\nPartOf=dbus.service\n[Service]\nExecStart=/bin/x\n"), known)
check("PartOf=dbus.service alone -> bus daemon", dl == ["dep=dbus", "dep=polkitd"])
# DefaultDependencies=yes = after local-fs.target: crond/auditd died before a
# separate /var subvol mounted. Only when the box has the barrier.
kf = known | {"mount-fstab"}
dl, _ = si.dep_lines("crond", si.parse_unit("[Service]\nExecStart=/usr/sbin/crond -n\n"), kf)
check("default deps -> dep=mount-fstab", dl == ["dep=mount-fstab"])
dl, _ = si.dep_lines("crond", si.parse_unit("[Service]\nExecStart=/usr/sbin/crond -n\n"), known)
check("no mount-fstab.svc -> no dangling dep", dl == [])
dl, _ = si.dep_lines("early", si.parse_unit("[Unit]\nDefaultDependencies=no\n[Service]\nExecStart=/bin/x\n"), kf)
check("DefaultDependencies=no -> no mount-fstab", dl == [])
for extra in ("After=local-fs.target systemd-tmpfiles-setup.service", "RequiresMountsFor=/var/log/audit"):
    dl, _ = si.dep_lines("auditd", si.parse_unit("[Unit]\nDefaultDependencies=no\n%s\n[Service]\nExecStart=/usr/bin/auditd\n" % extra), kf)
    check("DefaultDependencies=no + %s -> mount-fstab" % extra.split("=")[0], dl == ["dep=mount-fstab"])
many = "[Unit]\nRequires=" + " ".join("s%d.service" % i for i in range(9)) + "\n[Service]\nExecStart=/bin/x\n"
dl, _ = si.dep_lines("x", si.parse_unit(many), kf | {"s%d" % i for i in range(9)})
check("mount-fstab survives the 8-dep cap", dl[0] == "dep=mount-fstab" and len(dl) == 8)
dl, _ = si.dep_lines("x", si.parse_unit("[Service]\nBusName=org.x\nExecStart=/bin/x\n"), known)
check("BusName= without Type=dbus -> bus daemon", dl == ["dep=dbus", "dep=polkitd"])
dl, _ = si.dep_lines("x", si.parse_unit("[Service]\nExecStart=/bin/x\n[Install]\nAlias=x-alt.service\n"), known)
check("plain simple unit, non-dbus Alias -> no bus deps", dl == [])
dl, _ = si.dep_lines("polkit", si.parse_unit("[Service]\nBusName=org.freedesktop.PolicyKit1\nExecStart=/p\n"), known)
check("polkit never deps on itself via alias", dl == ["dep=dbus"])
dl, _ = si.dep_lines("x", si.parse_unit("[Unit]\nPartOf=dbus-broker.service\n[Service]\nExecStart=/bin/x\n"), known)
check("PartOf=dbus-broker.service -> bus daemon", dl == ["dep=dbus", "dep=polkitd"])
dl, _ = si.dep_lines("x", si.parse_unit("[Unit]\nPartOf=dbus.socket\n[Service]\nExecStart=/bin/x\n"), known)
check("PartOf=dbus.socket -> bus daemon", dl == ["dep=dbus", "dep=polkitd"])
dl, _ = si.dep_lines("firewalld", si.parse_unit(fw), {"dbus", "polkit", "firewalld"})
check("polkit queued under its raw name -> dep=polkit", dl == ["dep=dbus", "dep=polkit"])
dl, _ = si.dep_lines("polkit", si.parse_unit("[Service]\nType=dbus\nBusName=org.freedesktop.PolicyKit1\nExecStart=/p\n"), {"dbus", "polkit"})
check("raw-named polkit never deps on itself", dl == ["dep=dbus"])
dl, _ = si.dep_lines("tuned", si.parse_unit(
    "[Unit]\nRequires=dbus.service polkit.service NetworkManager.service ghost.service\n"
    "BindsTo=dbus.service\nWants=auditd.service\nRequisite=cups.socket getty@tty1.service tuned.service\n"), known)
check("aliases mapped, unknown/self/template/Wants dropped, deduped",
      dl == ["dep=dbus", "dep=polkitd", "dep=network-manager", "dep=cups"])
check("no known set -> no deps", si.dep_lines("x", si.parse_unit("[Unit]\nAfter=dbus.service\n"), None) == ([], []))
many = {"d%d" % i for i in range(10)}
dl, dn = si.dep_lines("x", si.parse_unit("[Unit]\nRequires=" + " ".join("d%d.service" % i for i in range(10)) + "\n"), many)
check("more than 8 deps -> first 8 + note", len(dl) == 8 and dn and "d8 d9" in dn[0])
tp = si.unit_to_svc("tuned-ppd", si.parse_unit("[Unit]\nRequires=tuned.service\n[Service]\nType=dbus\nBusName=net.hadess.PowerProfiles\n"
                    "ExecStart=/usr/sbin/tuned-ppd -l\n[Install]\nWantedBy=x\n"), known=known)
check("unit_to_svc emits dep= lines", "dep=dbus\ndep=polkitd\ndep=tuned\n" in tp)

# --- drain against a temp tree ---
tmp = tempfile.mkdtemp()
os.environ["MIGRATE_ROOT"] = tmp
os.environ["SCHEMA_STATE_DIR"] = os.path.join(tmp, "state")
os.environ["SCHEMA_SVC_DIR"] = os.path.join(tmp, "svc")
unitdir = os.path.join(tmp, "usr/lib/systemd/system")
os.makedirs(unitdir); os.makedirs(os.environ["SCHEMA_STATE_DIR"])
open(os.path.join(unitdir, "good.service"), "w").write(
    "[Service]\nExecStart=/usr/bin/good -D\n[Install]\nWantedBy=multi-user.target\n")
open(os.path.join(unitdir, "strict.service"), "w").write(
    "[Service]\nExecStart=/usr/bin/strict\nProtectSystem=strict\n[Install]\nWantedBy=x\n")
open(os.path.join(unitdir, "noisy.service"), "w").write(
    "[Service]\nType=forking\nExecStart=/usr/bin/noisy\n[Install]\nWantedBy=x\n")
open(os.path.join(unitdir, "tick.timer"), "w").write("[Timer]\nOnCalendar=weekly\nPersistent=true\nUnit=tock.service\n")
open(os.path.join(unitdir, "tock.service"), "w").write("[Service]\nType=oneshot\nExecStart=/usr/bin/tock\n")
open(os.path.join(unitdir, "bell.timer"), "w").write("[Timer]\nOnCalendar=daily\n")
open(os.path.join(unitdir, "bell.service"), "w").write("[Service]\nType=oneshot\nExecStart=/usr/bin/bell\n")
open(os.path.join(unitdir, "inst.timer"), "w").write("[Timer]\nOnCalendar=daily\nUnit=job@x.service\n")
open(si.queue_path(), "w").write("good\nnoisy\nghost\ntick.timer\nbell.service\nbell.timer\ninst.timer\n")

logged = []
counts = si.drain(units=["strict"], log=logged.append)
check("drain logs a WARN naming unit + directive",
      any(l.startswith("WARN    strict: ProtectSystem=strict") for l in logged))

counts = si.drain(log=lambda *_: None)
check("three imported (good, tick.timer, bell.timer)", counts["imported"] == 3)
bl = open(os.path.join(os.environ["SCHEMA_SVC_DIR"], "bell.svc")).read()
check("timer-driven bell.service skipped, bell.timer owns bell.svc", "on_calendar=00:00\n" in bl)
check("timer -> template instance skipped", os.path.exists(os.path.join(os.environ["SCHEMA_SVC_DIR"], "inst.svc.skipped")))
tk = open(os.path.join(os.environ["SCHEMA_SVC_DIR"], "tick.svc")).read()
check("tick.timer -> tick.svc running Unit= target weekly", "exec=/usr/bin/tock\n" in tk and "on_calendar=Mon 00:00\n" in tk)
check("three skipped (noisy, bell.service, inst.timer)", counts["skipped"] == 3)
check("one not-found", counts["not-found"] == 1)
check("good.svc written", os.path.exists(os.path.join(os.environ["SCHEMA_SVC_DIR"], "good.svc")))
check("noisy.svc NOT written", not os.path.exists(os.path.join(os.environ["SCHEMA_SVC_DIR"], "noisy.svc")))
stub = os.path.join(os.environ["SCHEMA_SVC_DIR"], "noisy.svc.skipped")
st = open(stub).read() if os.path.exists(stub) else ""
check("noisy.svc.skipped written with reason + commented unit",
      st.startswith("# schema-import skipped noisy: Type=forking") and "# ExecStart=/usr/bin/noisy\n" in st
      and all(l.startswith("#") for l in st.splitlines()))
remaining = [l.strip() for l in open(si.queue_path()) if l.strip()]
check("queue keeps only the transient miss", remaining == ["ghost"])

# re-drain the queue: only the transient miss remains
counts2 = si.drain(log=lambda *_: None)
check("re-drain: only ghost, still missing", counts2["not-found"] == 1 and counts2["imported"] == 0)
# direct re-import of an already-present unit hits the 'exists' path, writes nothing
counts3 = si.drain(units=["good"], log=lambda *_: None)
check("existing .svc not overwritten", counts3["exists"] == 1 and counts3["imported"] == 0)

# --- sockets through the drain ---
open(os.path.join(unitdir, "cupsd.socket"), "w").write("[Socket]\nListenStream=/run/cups/cups.sock\n[Install]\nWantedBy=sockets.target\n")
open(os.path.join(unitdir, "cupsd.service"), "w").write("[Service]\nExecStart=/usr/bin/cupsd -l\n[Install]\nWantedBy=multi-user.target\n")
open(os.path.join(unitdir, "mdns.socket"), "w").write("[Socket]\nListenStream=/run/mdns/socket\n")
open(os.path.join(unitdir, "mdns.service"), "w").write("[Service]\nExecStart=/usr/bin/mdnsd -s\n[Install]\nWantedBy=multi-user.target\n")
open(os.path.join(unitdir, "kcm.socket"), "w").write("[Socket]\nListenStream=/run/kcm\nService=kcm-responder.service\n")
open(os.path.join(unitdir, "kcm-responder.service"), "w").write("[Service]\nExecStart=/usr/libexec/kcm\n")
open(os.path.join(unitdir, "inetd.socket"), "w").write("[Socket]\nListenStream=2222\nAccept=yes\n")
open(os.path.join(unitdir, "inetd@.service"), "w").write("[Service]\nExecStart=/usr/bin/inetd\n")
open(os.path.join(unitdir, "dup.socket"), "w").write("[Socket]\nListenStream=/run/dup\n")
open(os.path.join(unitdir, "dup.service"), "w").write("[Service]\nExecStart=/usr/bin/good\n")
wants = os.path.join(tmp, "etc/systemd/system/multi-user.target.wants")
os.makedirs(wants)
os.symlink(os.path.join(unitdir, "cupsd.service"), os.path.join(wants, "cupsd.service"))
c4 = si.drain(units=["cupsd.socket", "mdns.socket", "mdns.service", "kcm.socket", "inetd.socket", "dup.socket"],
              log=lambda *_: None)
SD = os.environ["SCHEMA_SVC_DIR"]
cs = open(os.path.join(SD, "cupsd.svc")).read()
check("socket of a wants-enabled service -> eager", "listen=stream:/run/cups/cups.sock\n" in cs and "listen_lazy" not in cs)
md = open(os.path.join(SD, "mdns.svc")).read()
check("socket + its service queued together -> eager", "listen=stream:/run/mdns/socket\n" in md and "listen_lazy" not in md)
kc = open(os.path.join(SD, "kcm-responder.svc")).read()
check("Service= names the .svc; socket-only enable -> lazy", "exec=/usr/libexec/kcm\n" in kc and "listen_lazy=1\n" in kc)
check("Accept=yes socket skipped", os.path.exists(os.path.join(SD, "inetd.svc.skipped")))
check("binary already run by good.svc -> skipped, not a second copy",
      not os.path.exists(os.path.join(SD, "dup.svc")) and "already runs as good.svc" in open(os.path.join(SD, "dup.svc.skipped")).read())
check("socket drain counts", c4["imported"] == 3 and c4["skipped"] == 2 and c4["exists"] == 1)
os.makedirs(os.path.join(tmp, "usr/sbin"), exist_ok=True); os.makedirs(os.path.join(tmp, "usr/bin"), exist_ok=True)
open(os.path.join(tmp, "usr/bin/avahi-daemon"), "w").close()
os.symlink("../bin/avahi-daemon", os.path.join(tmp, "usr/sbin/avahi-daemon"))
open(os.path.join(SD, "avahi.svc"), "w").write("name=avahi\nexec=/usr/sbin/avahi-daemon\n")
open(os.path.join(unitdir, "avahi-daemon.service"), "w").write("[Service]\nExecStart=/usr/bin/avahi-daemon -s\n")
check("usr-merge alias counts as the same binary",
      si.import_one("avahi-daemon.socket")[0] == "not-found" and si.import_one("avahi-daemon")[0] == "skipped")

open(os.path.join(unitdir, "sshd.socket"), "w").write("[Socket]\nListenStream=22\nAccept=yes\n")
open(os.path.join(unitdir, "sshd.service"), "w").write("[Service]\nExecStart=/usr/sbin/sshd -D\n[Install]\nWantedBy=multi-user.target\n")
st, det = si.import_one("sshd")
check("an Accept=yes sibling socket does not block the service", st == "imported" and "listen=" not in det[1])
open(os.path.join(unitdir, "other.socket"), "w").write("[Socket]\nListenStream=/run/o\nService=elsewhere.service\n")
open(os.path.join(unitdir, "other.service"), "w").write("[Service]\nExecStart=/usr/bin/other\n")
st, det = si.import_one("other")
check("a same-name socket for another Service= is not attached", st == "imported" and "listen=" not in det[1])
# audit 2026-11-12, 1.5 + 1.6: a `systemctl mask` twin is never regenerated, --force or not;
# a saved hand-written .disabled copy never blocks an import
open(os.path.join(SD, "other.svc.masked"), "w").close()
check("a masked name is not regenerated", si.import_one("other", force=True)[0] == "masked")
_q = open(si.queue_path()).read()
open(si.queue_path(), "w").write("other.service\n")
_ml = []
_c = si.drain(log=_ml.append)
check("a masked queue entry stays queued for unmask", _c["masked"] == 1
      and open(si.queue_path()).read() == "other.service\n" and any(l.startswith("masked  other") for l in _ml))
os.unlink(os.path.join(SD, "other.svc.masked"))
open(os.path.join(SD, "other.svc.disabled"), "w").close()
_c = si.drain(log=lambda *_: None)
check("a .disabled twin doesn't block the import", _c["imported"] == 1 and not open(si.queue_path()).read())
_ot = open(os.path.join(SD, "other.svc")).read()
check("the drain stamps what it writes", _ot.startswith(si.SYS_MARK) and _ot == si._stamped(_ot.split("\n", 1)[1]))
os.unlink(os.path.join(SD, "other.svc.disabled")); os.unlink(os.path.join(SD, "other.svc"))
open(si.queue_path(), "w").write(_q)
# an older importer's unmarked file is stamped once, by the first drain; a hand-edited one is not
_body = si.import_one("other", force=True)[1][1]
open(os.path.join(SD, "other.svc"), "w").write(_body)
os.chmod(os.path.join(SD, "other.svc"), 0o600)
_good = open(os.path.join(SD, "good.svc")).read()
open(os.path.join(SD, "good.svc"), "w").write(_good.split("\n", 1)[1] + "# tuned\n")
os.unlink(os.path.join(os.environ["SCHEMA_STATE_DIR"], "svc-stamped"))
si.drain(units=[], log=lambda *_: None)
check("legacy generated .svc stamped, mode kept", open(os.path.join(SD, "other.svc")).read() == si._stamped(_body)
      and os.stat(os.path.join(SD, "other.svc")).st_mode & 0o777 == 0o600)
check("hand-edited .svc left unstamped", not open(os.path.join(SD, "good.svc")).read().startswith(si.SYS_MARK))
# one written before syscall_deny= existed has no pin line and is still the importer's
_old = _body.replace("syscall_deny=0\n", "", 1)
check("fixture carries the syscall_deny pin", _old != _body)
open(os.path.join(SD, "other.svc"), "w").write(_old)
os.unlink(os.path.join(os.environ["SCHEMA_STATE_DIR"], "svc-stamped"))
si.drain(units=[], log=lambda *_: None)
check("pre-syscall_deny generated .svc stamped", open(os.path.join(SD, "other.svc")).read() == si._stamped(_old))
os.unlink(os.path.join(SD, "other.svc"))
# systemd only uses a socket that is enabled or pulled in (Debian ssh.socket ships disabled)
open(os.path.join(unitdir, "ssh.socket"), "w").write("[Socket]\nListenStream=22\nAccept=no\n[Install]\nWantedBy=sockets.target\n")
open(os.path.join(unitdir, "ssh.service"), "w").write("[Service]\nExecStart=/usr/sbin/sshd -D\n[Install]\nWantedBy=multi-user.target\n")
os.symlink(os.path.join(unitdir, "ssh.service"), os.path.join(wants, "ssh.service"))
st, det = si.import_one("ssh.service", force=True, queued=si.enabled_units())
check("--enabled: service enabled, its socket not -> no listen=", st == "imported" and "listen=" not in det[1])
st, det = si.import_one("ssh", force=True)
check("direct import: a disabled sibling socket is not attached", st == "imported" and "listen=" not in det[1])
st, det = si.import_one("ssh.service", force=True, queued=["ssh.service", "ssh.socket"])
check("socket queued in the same drain -> attached", "listen=stream:22\n" in det[1])
_sw = os.path.join(tmp, "etc/systemd/system/sockets.target.wants")
os.makedirs(_sw, exist_ok=True)
os.symlink(os.path.join(unitdir, "ssh.socket"), os.path.join(_sw, "ssh.socket"))
st, det = si.import_one("ssh.service", force=True, queued=si.enabled_units())
check("--enabled: socket enabled too -> listen= stays", st == "imported" and "listen=stream:22\n" in det[1])
os.unlink(os.path.join(_sw, "ssh.socket"))
open(os.path.join(unitdir, "ssh.service"), "w").write("[Unit]\nRequires=ssh.socket\n[Service]\nExecStart=/usr/sbin/sshd -D\n")
st, det = si.import_one("ssh", force=True)
check("Requires= pulls the socket in -> attached", "listen=stream:22\n" in det[1])
open(os.path.join(unitdir, "ssh.service"), "w").write("[Service]\nSockets=ssh.socket\nExecStart=/usr/sbin/sshd -D\n")
st, det = si.import_one("ssh", force=True)
check("[Service] Sockets= names the socket -> attached", "listen=stream:22\n" in det[1])
open(os.path.join(unitdir, "ssh.service"), "w").write("[Service]\nExecStart=/usr/sbin/sshd -D\n[Install]\nWantedBy=x\nAlso=foo.socket ssh.socket\n")
st, det = si.import_one("ssh", force=True)
check("[Install] Also= alone does not attach (enable-time only)", "listen=" not in det[1])
open(os.path.join(unitdir, "ssh.service"), "w").write("[Service]\nSockets=other.socket\nExecStart=/usr/sbin/sshd -D\n")
st, det = si.import_one("ssh", force=True)
check("Sockets= naming another socket -> same-name one not attached", "listen=" not in det[1])
os.unlink(os.path.join(wants, "ssh.service"))
open(os.path.join(unitdir, "goodcheck.service"), "w").write("[Service]\nType=oneshot\nExecStart=/usr/bin/good --check\n")
check("a oneshot sharing a daemon's binary still imports", si.import_one("goodcheck")[0] == "imported")

for n in ("rsyslog", "abrtd", "abrt-oops", "plasma-setup", "initial-setup", "schema-first-account-gate"):
    open(os.path.join(unitdir, n + ".service"), "w").write("[Service]\nExecStart=/usr/sbin/%s -n\n[Install]\nWantedBy=x\n" % n)
    check("deny-listed: " + n, si.import_one(n)[0] == "skipped")
open(os.path.join(unitdir, "intel_lpmd.service"), "w").write("[Service]\nExecStart=/usr/bin/intel_lpmd --systemd\n[Install]\nWantedBy=x\n")
for vendor, flags, want in (("GenuineIntel", {"fpu"}, "skipped"), ("AuthenticAMD", {"hybrid_cpu"}, "skipped"),
                            ("GenuineIntel", {"fpu", "hybrid_cpu"}, "imported")):
    si._FACTS["cpu_vendor"], si._FACTS["cpu_flags"] = vendor, flags
    check("intel_lpmd quirk: %s %s -> %s" % (vendor, sorted(flags), want), si.import_one("intel_lpmd", force=True)[0] == want)
open(os.path.join(unitdir, "vmonly.service"), "w").write("[Unit]\nConditionVirtualization=vm\n[Service]\nExecStart=/usr/bin/vmonly\n[Install]\nWantedBy=x\n")
st, det = si.import_one("vmonly")
check("condition failing on this host -> skip stub", st == "skipped" and "does not hold" in det[0])

open(os.path.join(unitdir, "ppd.service"), "w").write("[Unit]\nRequires=pwr.service\nAfter=pwr.service\n[Service]\nExecStart=/usr/bin/ppd\n[Install]\nWantedBy=x\n")
open(os.path.join(unitdir, "pwr.service"), "w").write("[Service]\nExecStart=/usr/bin/pwr\n[Install]\nWantedBy=x\n")
si.drain(units=["ppd", "pwr"], log=lambda *_: None)
check("dep on a unit imported in the same drain", "dep=pwr\n" in open(os.path.join(SD, "ppd.svc")).read())
open(os.path.join(SD, "loopa.svc"), "w").write("name=loopa\nexec=/usr/bin/la\ndep=loopb\n")
open(os.path.join(SD, "mid.svc"), "w").write("name=mid\nexec=/usr/bin/mid\ndep=loopa\n")
open(os.path.join(unitdir, "loopb.service"), "w").write("[Unit]\nRequires=mid.service pwr.service\n[Service]\nExecStart=/usr/bin/lb\n[Install]\nWantedBy=x\n")
st, det = si.import_one("loopb")
check("dep closing a loop (loopb->mid->loopa->loopb) dropped, others kept",
      st == "imported" and "dep=mid" not in det[1] and "dep=pwr\n" in det[1] and "dependency loop" in det[1])
open(os.path.join(SD, "rot.svc"), "w").write("name=rot\nexec=/usr/sbin/rot\non_calendar=00:00\n")
check("a timer .svc is never a dep", "rot" not in si._known_svcs([]) and "pwr" in si._known_svcs([]))

for w, u in (("multi-user", "crond.service"), ("multi-user", "systemd-resolved.service"),
             ("timers", "fstrim.timer"), ("sockets", "dbus.socket"), ("sockets", "cups.socket"),
             ("getty", "getty@tty1.service"), ("network-online", "NetworkManager-wait-online.service"),
             ("graphical", "crond.service"), ("multi-user", "README")):
    d = os.path.join(tmp, "etc/systemd/system", w + ".target.wants")
    os.makedirs(d, exist_ok=True)
    open(os.path.join(d, u), "w").close()
os.makedirs(os.path.join(tmp, "etc/systemd/system/dev-x.device.wants"))
open(os.path.join(tmp, "etc/systemd/system/dev-x.device.wants/qga.service"), "w").close()
check("enabled_units: targets only, reclaimed/template/dup/non-unit dropped",
      si.enabled_units() == ["crond.service", "cupsd.service", "cups.socket", "fstrim.timer"])


act = os.path.join(tmp, "usr/share/dbus-1/system-services")
os.makedirs(act, exist_ok=True)
def actfile(fn, body): open(os.path.join(act, fn), "w").write(body)
actfile("org.x.Disks.service", "[D-BUS Service]\nName=org.x.Disks\nExec=/usr/libexec/disksd\nUser=root\nSystemdService=disksd.service\n")
actfile("org.x.Alias.service", "[D-BUS Service]\nName=org.x.Alias\nExec=/bin/false\nUser=root\nSystemdService=dbus-org.x.Alias.service\n")
actfile("org.x.Color.service", "[D-BUS Service]\nName=org.x.Color\nExec=/usr/libexec/colord\nUser=colord\nSystemdService=color.service\n")
actfile("org.x.Nounit.service", "[D-BUS Service]\nName=org.x.Nounit\nExec=/usr/libexec/n\nUser=root\nSystemdService=nounit.service\n")
actfile("org.x.Nosd.service", "[D-BUS Service]\nName=org.x.Nosd\nExec=/usr/libexec/k\nUser=root\n")
actfile("org.x.Pk.service", "[D-BUS Service]\nName=org.x.Pk\nExec=/usr/lib/polkit-1/polkitd\nUser=root\nSystemdService=polkit.service\n")
for u in ("disksd", "realalias", "color", "polkit"):
    open(os.path.join(unitdir, u + ".service"), "w").write("[Service]\nExecStart=/usr/bin/" + u + "\n")
os.symlink(os.path.join(unitdir, "realalias.service"), os.path.join(unitdir, "dbus-org.x.Alias.service"))
for n in ("disksd", "realalias", "color", "polkitd"):
    open(os.path.join(SD, n + ".svc"), "w").write("name=%s\nexec=/usr/bin/%s\n" % (n, n))
bd = os.path.join(tmp, "usr/local/share/dbus-1/system-services")
os.makedirs(bd, exist_ok=True)
actfile("org.x.Raw.service", "[D-BUS Service]\nName=org.x.Raw\nExec=/usr/bin/bluetoothd\nUser=root\nSystemdService=bluetooth.service\n")
open(os.path.join(unitdir, "bluetooth.service"), "w").write("[Service]\nExecStart=/usr/bin/bluetoothd\n")
open(os.path.join(SD, "bluetooth.svc"), "w").write("name=bluetooth\nexec=/usr/bin/bluetoothd\n")
actfile("org.x.NoUser.service", "[D-BUS Service]\nName=org.x.NoUser\nExec=/usr/libexec/disksd\nSystemdService=disksd.service\n")
actfile("org.x.NoUserFalse.service", "[D-BUS Service]\nName=org.x.NoUserFalse\nExec=/bin/false\nSystemdService=disksd.service\n")
open(os.path.join(act, "org.x.Latin.service"), "wb").write(b"[D-BUS Service]\n# caf\xe9\nName=org.x.Latin\n")
open(os.path.join(bd, "org.x.Pk.service"), "w").write("hand-made\n")
open(os.path.join(bd, "org.x.Gone.service"), "w").write(si.BUS_MARK + "\nName=org.x.Gone\n")
c = si.bus_overrides(log=lambda *_: None)
ov = lambda n: open(os.path.join(bd, n + ".service")).read()
check("bus override routes a .svc-backed name through PID 1",
      "Exec=%s disksd org.x.Disks /usr/libexec/disksd\n" % si.BUS_HELPER in ov("org.x.Disks")
      and "SystemdService=disksd.service\n" in ov("org.x.Disks") and ov("org.x.Disks").startswith(si.BUS_MARK + "\n"))
check("bus override follows a dbus-org alias to the real unit", " realalias org.x.Alias /bin/false\n" in ov("org.x.Alias"))
check("bus override skips non-root User, missing .svc, no SystemdService",
      not any(os.path.exists(os.path.join(bd, n + ".service")) for n in ("org.x.Color", "org.x.Nounit", "org.x.Nosd")))
check("bus override never touches a hand-made file", ov("org.x.Pk") == "hand-made\n" and c["skipped"] == 1)
check("stale generated override removed", not os.path.exists(os.path.join(bd, "org.x.Gone.service")) and c["removed"] == 1)
check("bus override uses the raw-stem .svc when it exists (bluetooth, not bluetoothd)", " bluetooth org.x.Raw " in ov("org.x.Raw"))
check("missing User= skipped unless the daemon is /bin/false",
      not os.path.exists(os.path.join(bd, "org.x.NoUser.service")) and "User=root\n" in ov("org.x.NoUserFalse"))
check("undecodable activation file skipped, pass still completes", not os.path.exists(os.path.join(bd, "org.x.Latin.service")))
check("no .tmp left behind", not any(f.endswith(".tmp") for f in os.listdir(bd)))
check("bus override rerun is a no-op", si.bus_overrides(log=lambda *_: None) == {"written": 0, "kept": 4, "removed": 0, "skipped": 1})
# schema-pi's trial run writes overrides to scratch on a live root: the bus must not be told to reload
_calls, _ud, _orig = [], si._unit_dirs(), (si._unit_dirs, si._root, si.act_dir, si.subprocess, si.bus_dir)
class _FakeSP:
    SubprocessError, DEVNULL = subprocess.SubprocessError, subprocess.DEVNULL
    @staticmethod
    def run(a, **k): _calls.append(a)
si._unit_dirs, si._root, si.act_dir, si.subprocess = (lambda: _ud), (lambda: "/"), (lambda: act), _FakeSP
os.environ["SCHEMA_BUS_OVERRIDE_DIR"] = tempfile.mkdtemp()
_c = si.bus_overrides(log=lambda *_: None)
os.environ.pop("SCHEMA_BUS_OVERRIDE_DIR")
check("redirected override dir on / -> written, no bus reload", _c["written"] > 0 and not _calls)
_bd = tempfile.mkdtemp()
si.bus_dir = lambda: _bd
si.bus_overrides(log=lambda *_: None)
check("default override dir on / -> bus reloaded", len(_calls) == 1 and "ReloadConfig" in " ".join(_calls[0]))
si._unit_dirs, si._root, si.act_dir, si.subprocess, si.bus_dir = _orig
os.remove(os.path.join(SD, "disksd.svc"))
si.bus_overrides(log=lambda *_: None)
check("override dropped when its .svc goes away", not os.path.exists(os.path.join(bd, "org.x.Disks.service")))

for unit, why in (("ExecStart=/bin/x " + " ".join(["a"] * 63), "arguments (limit 62)"),
                  ("ExecStartPre=/bin/p " + " ".join(["a"] * 32) + "\nExecStart=/bin/x", "words (limit 32)")):
    try:
        si.unit_to_svc("big", si.parse_unit("[Service]\n" + unit + "\n")); check("over-cap skipped: " + why, False)
    except si.Skip as e:
        check("over-cap skipped: " + why, why in str(e))
try:
    si.unit_to_svc("env", si.parse_unit("[Service]\nEnvironment=" + " ".join("K%d=v" % i for i in range(17)) + "\nExecStart=/bin/x\n"))
    check("over-cap skipped: 17 Environment= variables", False)
except si.Skip as e:
    check("over-cap skipped: 17 Environment= variables", "limit 16" in str(e))
check("repeated Environment= key counts once, last wins", si.unit_to_svc("env", si.parse_unit(
    "[Service]\nEnvironment=" + " ".join("K%d=v" % i for i in range(16)) + "\nEnvironment=K0=last\nExecStart=/bin/x\n")).count("\nenv=K") == 16)
check("16 Environment= variables kept", si.unit_to_svc("env", si.parse_unit(
    "[Service]\nEnvironment=" + " ".join("K%d=v" % i for i in range(16)) + "\nExecStart=/bin/x\n")).count("\nenv=K") == 16)
check("62 args kept", si.unit_to_svc("big", si.parse_unit("[Service]\nExecStart=/bin/x " + " ".join(["a"] * 62) + "\n")).count("args=a\n") == 62)

try:
    si.unit_to_svc("long", si.parse_unit("[Service]\nExecStart=/bin/x " + "a" * 600 + "\n")); check("over-long line skipped", False)
except si.Skip as e:
    check("over-long line skipped", "args= line is" in str(e))

_names = ["d%03d%s" % (i, "x" * 20) for i in range(40)]
_lb = si.unit_to_svc("deps", si.parse_unit("[Unit]\nRequires=" + " ".join(n + ".service" for n in _names)
                                           + "\n[Service]\nExecStart=/bin/x\n"), known=set(_names))
check("long notes comment does not skip the unit",
      "exec=/bin/x\n" in _lb and max(len(l) for l in _lb.splitlines()) > 511)

rc = tempfile.mkdtemp()
os.environ["MIGRATE_ROOT"] = rc
os.environ["SCHEMA_SVC_DIR"] = os.path.join(rc, "svc")
os.environ["SCHEMA_STATE_DIR"] = os.path.join(rc, "state")
for d in ("etc/init.d", "etc/rc3.d", "lib/systemd/system", "svc"):
    os.makedirs(os.path.join(rc, d))
open(os.path.join(rc, "etc/inittab"), "w").write("#id:5:initdefault:\nid:3:initdefault:\n")
open(os.path.join(rc, "svc/mount-fstab.svc"), "w").write("name=mount-fstab\nexec=/bin/true\noneshot=1\n")
_lsb = ("#!/bin/sh\n### BEGIN INIT INFO\n# Provides: %s\n# Required-Start:    $remote_fs $syslog %s\n"
        "# Default-Start: 2 3 4 5\n### END INIT INFO\nPIDFILE=/run/x.pid\n")
for n, extra in (("plain", "dbus"), ("masked", ""), ("withunit", ""), ("covered", ""), ("noexec", ""), ("udevonly", "")):
    open(os.path.join(rc, "etc/init.d", n), "w").write(_lsb % (n, extra))
    os.symlink("../init.d/" + n, os.path.join(rc, "etc/rc3.d", "S02" + n))
os.symlink("../init.d/plain", os.path.join(rc, "etc/rc3.d", "K01plain"))
os.symlink("/dev/null", os.path.join(rc, "lib/systemd/system/masked.service"))
open(os.path.join(rc, "lib/systemd/system/withunit.service"), "w").write("[Service]\nExecStart=/usr/bin/withunitd -f\n[Install]\nWantedBy=multi-user.target\n")
open(os.path.join(rc, "lib/systemd/system/udevonly.service"), "w").write("[Service]\nExecStart=/usr/bin/udevonlyd\n[Install]\nAlso=udevonly.socket\n")
open(os.path.join(rc, "lib/systemd/system/noexec.service"), "w").write("[Unit]\nDescription=x\n")
_skipf = os.path.join(rc, "skip")
open(_skipf, "w").write("# comment\ncovered other  # trailing\n")
check("read_skip: words, comments dropped", si.read_skip(_skipf) == {"covered", "other"})
check("runlevel from inittab initdefault", si._runlevel() == "3")
_u = si.rc_units(si.read_skip(_skipf))
check("rc_units: unit when boot starts it, script when masked/no ExecStart/no WantedBy, skip honored, K links ignored",
      _u == ["/etc/init.d/masked", "/etc/init.d/noexec", "/etc/init.d/plain", "/etc/init.d/udevonly", "withunit.service"])
si.drain(units=_u, log=lambda *_: None)
_p = open(os.path.join(rc, "svc/plain.svc")).read()
check("lsb: runs start once, like sysvinit", "exec=/etc/init.d/plain\nargs=start\noneshot=1\n" in _p)
check("lsb: no pid_file (an /etc/default-disabled script would restart-loop)", "pid_file" not in _p)
check("lsb: $remote_fs -> mount-fstab kept, unknown $syslog/dbus deps dropped",
      "dep=mount-fstab\n" in _p and "journal-sink" not in _p and "dep=dbus" not in _p)
check("lsb: runnable unit translated from the unit, not the script",
      "exec=/usr/bin/withunitd\n" in open(os.path.join(rc, "svc/withunit.svc")).read())
check("lsb: rerun leaves existing .svc", si.import_one("/etc/init.d/plain")[0] == "exists")
check("lsb: missing script -> not-found", si.import_one("/etc/init.d/gone")[0] == "not-found")
_ld = si.lsb_to_svc("many", _lsb % ("many", " ".join("s%d" % i for i in range(9))), {"s%d" % i for i in range(9)})
check("lsb: more than 8 deps capped at 8, the rest noted", _ld.count("\ndep=") == 8 and "dropped dep on s8 (limit 8)" in _ld)
check("lsb_header parses the INFO block only", si.lsb_header(_lsb % ("h", ""))["Provides"] == "h")
open(os.path.join(rc, "svc/udevd.svc"), "w").write("name=udevd\nexec=/sbin/udevd\n")
check("lsb: Devuan dep names mapped (udev -> udevd, bluetooth alias)",
      "dep=udevd\n" in si.lsb_to_svc("x", _lsb % ("x", "udev bluetooth"), {"udevd", "bluetoothd", "mount-fstab"})
      and "dep=bluetoothd\n" in si.lsb_to_svc("x", _lsb % ("x", "bluetooth"), {"bluetoothd"}))
open(os.path.join(rc, "etc/init.d/rsyslog"), "w").write(_lsb % ("rsyslog", ""))
check("lsb: denied script skipped with a stub", si.import_one("/etc/init.d/rsyslog")[0] == "skipped")
for n, unit in (("ttyd", "[Service]\nExecStart=/usr/bin/ttyd\nStandardInput=tty\n[Install]\nWantedBy=multi-user.target\n"),
                ("twin", "[Service]\nExecStart=/usr/bin/withunitd\n[Install]\nWantedBy=multi-user.target\n")):
    open(os.path.join(rc, "lib/systemd/system", n + ".service"), "w").write(unit)
    open(os.path.join(rc, "etc/init.d", n), "w").write(_lsb % (n, ""))
si.drain(units=["ttyd.service", "twin.service"], log=lambda *_: None, lsb_fallback={"ttyd.service", "twin.service"})
check("rc: unit the importer refuses falls back to its init script",
      "exec=/etc/init.d/ttyd\n" in open(os.path.join(rc, "svc/ttyd.svc")).read())
check("rc: no fallback when another .svc already runs the daemon (no second copy)",
      not os.path.exists(os.path.join(rc, "svc/twin.svc")) and os.path.exists(os.path.join(rc, "svc/twin.svc.skipped")))

rv = tempfile.mkdtemp()
os.environ["MIGRATE_ROOT"] = rv
os.environ["SCHEMA_SVC_DIR"] = os.path.join(rv, "svc")
os.makedirs(os.path.join(rv, "etc/runit/runsvdir/default"))
os.makedirs(os.path.join(rv, "svc"))
for n, run in (("dbus", "#!/bin/sh\nexec dbus-daemon --system --nofork\n"),
               ("elogind", "#!/bin/sh\nsv check dbus >/dev/null || exit 1\nexec /usr/libexec/elogind\n"),
               ("nm", "#!/bin/sh\nsv -w 30 check /var/service/dbus/ || exit 1\nsv start ghost || exit 1\nexec NetworkManager -n\n"),
               ("parked", "#!/bin/sh\nexec parkedd\n"), ("covered", "#!/bin/sh\nexec x\n")):
    os.makedirs(os.path.join(rv, "etc/sv", n))
    open(os.path.join(rv, "etc/sv", n, "run"), "w").write(run)
    os.symlink("/etc/sv/" + n, os.path.join(rv, "etc/runit/runsvdir/default", n))
os.symlink("/etc/sv/gone", os.path.join(rv, "etc/runit/runsvdir/default/gone"))
os.makedirs(os.path.join(rv, "etc/sv/held"))
open(os.path.join(rv, "etc/sv/held/down"), "w").close()
os.symlink("/etc/sv/held", os.path.join(rv, "etc/runit/runsvdir/default/held"))
os.symlink("../../../sv/parked", os.path.join(rv, "etc/runit/runsvdir/default/alias"))
os.symlink("/home/x/sv/mine", os.path.join(rv, "etc/runit/runsvdir/default/mine"))
_r = si.runit_units({"covered"})
check("runit_units: link targets in /etc/sv (relative too), skip honored, down file left out, outside /etc/sv refused",
      _r == ["/etc/sv/parked", "/etc/sv/dbus", "/etc/sv/elogind", "/etc/sv/gone", "/etc/sv/nm"])
si.runit_after = "void-boot"
_c = si.drain(units=_r, log=lambda *_: None)
si.runit_after = None
_e = open(os.path.join(rv, "svc/elogind.svc")).read()
check("runit: ./run from its own directory, supervised",
      "exec=/bin/sh\nargs=-c\nargs=cd /etc/sv/elogind && exec ./run\n" in _e and "oneshot" not in _e)
check("runit: sv check -> dep, after= first", "dep=void-boot\ndep=dbus\n" in _e)
_n = open(os.path.join(rv, "svc/nm.svc")).read()
check("runit: sv -w N check /path/ -> dep on the name; unknown service dropped",
      "dep=dbus\n" in _n and "ghost" not in _n)
_nine = ["s%d" % i for i in range(9)]
_rd = si.runit_to_svc("many", "".join("sv check %s\n" % d for d in _nine), set(_nine))
check("runit: more than 8 deps capped at 8, the rest noted", _rd.count("\ndep=") == 8 and "dropped dep on s8 (limit 8)" in _rd)
check("runit: after= not added to itself", "dep=" not in si.runit_to_svc("void-boot", "", set(), "void-boot"))
check("runit: missing run -> not-found, rest imported", _c["not-found"] == 1 and _c["imported"] == 4)
check("runit: no check script -> ready once running (stable_secs=0)", "stable_secs=0\n" in _e)
check("runit: dbus check -> its socket", "ready_path=/run/dbus/system_bus_socket\n" in si.runit_to_svc("dbus", "", set(), None, True)
      and "stable_secs" not in si.runit_to_svc("dbus", "", set(), None, True))
check("runit: unknown check -> 1 s, noted", "not translated" in si.runit_to_svc("pg", "", set(), None, True)
      and "stable_secs=1\n" in si.runit_to_svc("pg", "", set(), None, True))

# --- AmbientCapabilities= / RuntimeDirectory= / multi-hour OnCalendar= (Debian) ---
_amb = si.unit_to_svc("pihole-FTL", si.parse_unit(
    "[Service]\nUser=pihole\nAmbientCapabilities=CAP_NET_BIND_SERVICE CAP_NET_RAW\nExecStart=/usr/bin/pihole-FTL -f\n"))
check("AmbientCapabilities= + User= -> ambient_caps= comma list",
      "ambient_caps=CAP_NET_BIND_SERVICE,CAP_NET_RAW\n" in _amb and "user=pihole\n" in _amb)
check("AmbientCapabilities= never brings keep_caps=", "keep_caps" not in _amb)
_amb = si.unit_to_svc("a", si.parse_unit(
    "[Service]\nUser=a\nAmbientCapabilities=cap_net_raw\nAmbientCapabilities=CAP_SYS_TIME CAP_NET_RAW\nExecStart=/bin/a\n"))
check("AmbientCapabilities= lines merge, upper-cased, deduped", "ambient_caps=CAP_NET_RAW,CAP_SYS_TIME\n" in _amb)
_amb = si.unit_to_svc("a", si.parse_unit(
    "[Service]\nUser=a\nAmbientCapabilities=CAP_NET_RAW\nAmbientCapabilities=\nExecStart=/bin/a\n"))
check("AmbientCapabilities= empty resets", "ambient_caps" not in _amb)
_amb = si.unit_to_svc("a", si.parse_unit("[Service]\nAmbientCapabilities=CAP_NET_RAW\nExecStart=/bin/a\n"))
check("AmbientCapabilities= without User= -> no ambient_caps (root has them), noted",
      "ambient_caps" not in _amb and "dropped AmbientCapabilities" in _amb)
_amb = si.unit_to_svc("a", si.parse_unit("[Service]\nUser=a\nAmbientCapabilities=CAP_NET_RAW CAP_NET_RAWW CAP_FUTURE\nExecStart=/bin/a\n"))
check("AmbientCapabilities= unknown names dropped with a WARN, known kept",
      "ambient_caps=CAP_NET_RAW\n" in _amb and si.WARN_PREFIX + "AmbientCapabilities= CAP_NET_RAWW" in _amb
      and "CAP_FUTURE" in _amb.split("ambient_caps=")[0])
import re as _re
_engine_caps = set(_re.findall(r'\{ "(CAP_[A-Z_]+)",', open(os.path.join(REPO, "src/caps.c")).read()))
check("importer cap list matches caps.c cap_table", _engine_caps and set(si._ENGINE_CAPS) == _engine_caps)
_amb = si.unit_to_svc("a", si.parse_unit("[Service]\nUser=a\nAmbientCapabilities=~CAP_NET_RAW\nExecStart=/bin/a\n"))
check("AmbientCapabilities=~ -> not translated, warned", "ambient_caps" not in _amb and "AmbientCapabilities=~" in _amb)

_rt = si.unit_to_svc("ssh", si.parse_unit(
    "[Service]\nEnvironmentFile=-/etc/default/ssh\nExecStartPre=/usr/sbin/sshd -t\nExecStart=/usr/sbin/sshd -D $SSHD_OPTS\n"
    "Type=notify\nRuntimeDirectory=sshd\nRuntimeDirectoryMode=0755\n"))
check("RuntimeDirectory= -> runtime_dir=, no install line, default mode not written",
      "runtime_dir=sshd\n" in _rt and "install -d" not in _rt and "runtime_dir_mode" not in _rt
      and "exec_pre=/usr/sbin/sshd -t\n" in _rt)
check("RuntimeDirectory= adds no order-changed warning", "order changed" not in _rt)
_rt = si.unit_to_svc("r", si.parse_unit("[Service]\nUser=foo\nGroup=bar\nRuntimeDirectory=r\nRuntimeDirectoryMode=750\nExecStart=/bin/r\n"))
check("RuntimeDirectory= + User=/Group=: the engine owns it to them; mode kept",
      "runtime_dir=r\n" in _rt and "runtime_dir_mode=750\n" in _rt and "-o " not in _rt)
_rt = si.unit_to_svc("r", si.parse_unit("[Service]\nRuntimeDirectory=a b\nRuntimeDirectory=%N\nExecStart=/bin/r\n"))
check("several RuntimeDirectory= entries share a line, %N expanded", "runtime_dir=a b r\n" in _rt)
_rt = si.unit_to_svc("r", si.parse_unit("[Service]\nRuntimeDirectory=cockpit/tls\nExecStart=/bin/r\n"))
check("RuntimeDirectory= nested kept for a root unit (cockpit, networkd)",
      "runtime_dir=cockpit/tls\n" in _rt and "dropped" not in _rt)
# the engine walks with O_NOFOLLOW, so a parent the user owns is no hazard any more
_rt = si.unit_to_svc("r", si.parse_unit("[Service]\nUser=foo\nRuntimeDirectory=a/b ok\nExecStart=/bin/r\n"))
check("RuntimeDirectory= nested kept under a non-root User=", "runtime_dir=a/b ok\n" in _rt and "dropped" not in _rt)
_rt = si.unit_to_svc("r", si.parse_unit("[Service]\nRuntimeDirectory=a//b a/./b a/../b\nExecStart=/bin/r\n"))
check("RuntimeDirectory= nested with empty, . or .. component dropped", "runtime_dir" not in _rt.replace("RUNTIME_DIRECTORY", ""))
_rt = si.unit_to_svc("r", si.parse_unit('[Service]\nRuntimeDirectory="my dir" b\nExecStart=/bin/r\n'))
check("RuntimeDirectory= quoted entry with a blank: dropped and warned, the rest kept",
      "runtime_dir=b\n" in _rt and "dropped RuntimeDirectory=my dir" in _rt)
_rt = si.unit_to_svc("r", si.parse_unit("[Service]\nUser=foo\nRuntimeDirectory=. ..\nExecStart=/bin/r\n"))
check("RuntimeDirectory=. and .. dropped", "runtime_dir=" not in _rt)
_rt = si.unit_to_svc("r", si.parse_unit("[Service]\nRuntimeDirectory=irqbalance/\nExecStart=/bin/r\n"))
check("RuntimeDirectory= trailing slash is not nesting (Fedora irqbalance)", "runtime_dir=irqbalance\n" in _rt)
_rt = si.unit_to_svc("r", si.parse_unit("[Service]\nRuntimeDirectory=a\nRuntimeDirectory=\nRuntimeDirectory=b\nExecStart=/bin/r\n"))
check("RuntimeDirectory= empty resets", "runtime_dir=b\n" in _rt)
_rt = si.unit_to_svc("r", si.parse_unit("[Service]\nRuntimeDirectory=../x /abs ok %Z\nExecStart=/bin/r\n"))
check("RuntimeDirectory= bad entries dropped and noted, good kept",
      "runtime_dir=ok\n" in _rt and "dropped RuntimeDirectory=../x" in _rt
      and "dropped RuntimeDirectory=/abs" in _rt and "dropped RuntimeDirectory=%Z" in _rt)
_rt = si.unit_to_svc("r", si.parse_unit("[Service]\nRuntimeDirectory=r\nRuntimeDirectoryMode=bogus\nExecStart=/bin/r\n"))
check("RuntimeDirectoryMode= unrecognised -> 0755, warned", "runtime_dir_mode" not in _rt and "RuntimeDirectoryMode=bogus" in _rt)
_rt = si.unit_to_svc("r", si.parse_unit(
      "[Service]\nRuntimeDirectory=a b\n" + "".join("ExecStartPre=/bin/p%d\n" % i for i in range(8)) + "ExecStart=/bin/r\n"))
check("RuntimeDirectory= no longer uses an exec_pre slot", "runtime_dir=a b\n" in _rt and _rt.count("exec_pre=") == 8)
_rt = si.unit_to_svc("r", si.parse_unit("[Service]\nRuntimeDirectory=" + " ".join("d%d" % i for i in range(10)) + "\nExecStart=/bin/r\n"))
check("RuntimeDirectory= over 8: the rest dropped and warned (the engine's cap)",
      "runtime_dir=d0 d1 d2 d3 d4 d5 d6 d7\n" in _rt and "dropped RuntimeDirectory=d8" in _rt)

for cal, want in (("*-*-* 6,18:00", "6,18:00"), ("Mon 18,6:30", "Mon 6,18:30"),
                  ("*-*-15 0,12:00:00", "15 0,12:00"), ("*-*-* 6,24:00", None), ("*-*-* 6,,18:00", None)):
    check("calendar %r -> %r" % (cal, want), si._calendar(cal) == want)
_ad = si.timer_to_svc("apt-daily", si.parse_unit("[Timer]\nOnCalendar=*-*-* 6,18:00\nRandomizedDelaySec=12h\nPersistent=true\n"),
                      si.parse_unit("[Service]\nType=oneshot\nExecStart=/usr/lib/apt/apt.systemd.daily update\n"))
check("apt-daily.timer imports with on_calendar=6,18:00", "on_calendar=6,18:00\npersistent=1\n" in _ad)

check("syscall_deny=0 always written, like the other knobs: the unit means the same on any host",
      "syscall_deny=0\n" in si.unit_to_svc("x", si.parse_unit("[Service]\nExecStart=/bin/x\n")))
# Fedora units that use none of the new keys: byte-identical to the output before they existed
_F_SSHD = ("[Unit]\nAfter=network.target sshd-keygen.target\nWants=sshd-keygen.target\n[Service]\nType=notify\nEnvironment=OPTIONS=\n"
           "EnvironmentFile=-/etc/sysconfig/sshd\nExecStart=/usr/sbin/sshd -D $OPTIONS\nExecReload=/bin/kill -HUP $MAINPID\n"
           "KillMode=process\nRestart=on-failure\nRestartSec=42s\n[Install]\nWantedBy=multi-user.target\n")
_F_CHRONY = ("[Service]\nType=notify\nPIDFile=/run/chrony/chronyd.pid\nEnvironment=\"OPTIONS=\"\nEnvironmentFile=-/etc/sysconfig/chronyd\n"
             "ExecStart=/usr/sbin/chronyd -n $OPTIONS\nCapabilityBoundingSet=~CAP_AUDIT_CONTROL CAP_AUDIT_READ\nNoNewPrivileges=yes\n"
             "PrivateTmp=yes\nProtectHome=yes\nProtectSystem=strict\nReadWritePaths=/run /var/lib/chrony -/var/log\nNoNewPrivileges=no\n"
             "[Install]\nWantedBy=multi-user.target\n")
_F_FSTRIM_T = "[Timer]\nOnCalendar=weekly\nAccuracySec=1h\nPersistent=true\nRandomizedDelaySec=100min\n[Install]\nWantedBy=timers.target\n"
_F_FSTRIM_S = ("[Service]\nType=oneshot\nExecStart=/usr/bin/fstrim --listed-in /etc/fstab:/proc/self/mountinfo --verbose "
               "--quiet-unsupported\nProtectKernelTunables=yes\n")
# 4.1: ExecReload=/bin/kill -HUP $MAINPID is reload_signal=HUP; 4.2: Restart=on-failure is restart=;
# 4.3: KillMode=process is kill_mode=process (a stop keeps the sessions)
check("Fedora sshd.service output unchanged but for reload_signal, restart, kill_mode, syscall_deny, keyring_mode, notify_access", si.unit_to_svc("sshd", si.parse_unit(_F_SSHD)) ==
      'name=sshd\nexec=/usr/sbin/sshd\nargs=-D\nargs=$OPTIONS\nenv=OPTIONS=\nenv_file=-/etc/sysconfig/sshd\nexpand_args=1\nreload_signal=HUP\nnotify=1\nnotify_access=main\n'
      'restart=on-failure\nrestart_sec=42\nkill_mode=process\nneeds_root=1\ncritical=0\nno_new_privs=0\nprivate_tmp=0\nprotect_system=0\nprotect_home=0\nsyscall_deny=0\nkeyring_mode=private\n')
check("Fedora chronyd.service output unchanged but for syscall_deny, bounding_caps, keyring_mode, notify_access", si.unit_to_svc("chronyd", si.parse_unit(_F_CHRONY)) ==
      '# schema-import WARN: ProtectSystem=strict mapped to protect_system=full (/ not read-only)\nname=chronyd\n'
      'exec=/usr/sbin/chronyd\nargs=-n\nargs=$OPTIONS\nenv=OPTIONS=\nenv_file=-/etc/sysconfig/chronyd\nexpand_args=1\nnotify=1\nnotify_access=main\n'
      'no_restart=1\nneeds_root=1\ncritical=0\nno_new_privs=0\nprivate_tmp=1\nprotect_system=full\nprotect_home=1\nsyscall_deny=0\n'
      'bounding_caps=~CAP_AUDIT_CONTROL,CAP_AUDIT_READ\nkeyring_mode=private\n')
check("Fedora fstrim.timer output unchanged but for randomized_delay_sec, syscall_deny, keyring_mode, start_timeout_sec",
      si.timer_to_svc("fstrim", si.parse_unit(_F_FSTRIM_T), si.parse_unit(_F_FSTRIM_S)) ==
      '# schema-import: dropped AccuracySec\nname=fstrim\nexec=/usr/bin/fstrim\nargs=--listed-in\n'
      'args=/etc/fstab:/proc/self/mountinfo\nargs=--verbose\nargs=--quiet-unsupported\nneeds_root=1\ncritical=0\nno_new_privs=0\n'
      'private_tmp=0\nprotect_system=0\nprotect_home=0\nsyscall_deny=0\nprotect_kernel_tunables=1\nkeyring_mode=private\nstart_timeout_sec=0\non_calendar=Mon 00:00\npersistent=1\n'
      'randomized_delay_sec=6000\n')

# --- audit 4.5: kernel-surface knobs ---
def _kn(body):
    return si.unit_to_svc("k", si.parse_unit("[Service]\nExecStart=/usr/bin/true\n" + body))
for _d, _k in (("ProtectKernelTunables", "protect_kernel_tunables"), ("ProtectKernelModules", "protect_kernel_modules"),
               ("ProtectControlGroups", "protect_control_groups"), ("PrivateDevices", "private_devices"),
               ("ProtectHostname", "protect_hostname")):
    _o = _kn("%s=yes\n" % _d)
    check("%s=yes -> %s=1, not unenforced" % (_d, _k), "\n%s=1\n" % _k in _o and _d not in _o)
    check("%s=no -> no line" % _d, _k not in _kn("%s=no\n" % _d))
for _d, _k in (("PrivateNetwork", "private_network"), ("MemoryDenyWriteExecute", "memory_deny_write_execute")):
    _o = _kn("%s=yes\n" % _d)
    check("%s=yes -> %s=1, not unenforced" % (_d, _k), "\n%s=1\n" % _k in _o and _d not in _o)
    check("%s=no -> no line" % _d, _k not in _kn("%s=no\n" % _d))
_o = si.unit_to_svc("k", si.parse_unit("[Unit]\nJoinsNamespaceOf=back.service\n[Service]\nExecStart=/usr/bin/true\nPrivateNetwork=yes\n"))
check("PrivateNetwork + JoinsNamespaceOf warns the netns is not shared",
      "\nprivate_network=1\n" in _o and "JoinsNamespaceOf=back.service" in _o)
# --- audit 4.7: scheduling ---
check("Nice=19 -> nice=19", "\nnice=19\n" in _kn("Nice=19\n"))
check("Nice=-20 -> nice=-20", "\nnice=-20\n" in _kn("Nice=-20\n"))
_o = _kn("Nice=40\n")
check("Nice=40 warns, no line", "Nice=40 unrecognised, not applied" in _o and "\nnice=" not in _o)
check("IOSchedulingClass=idle -> io_class=idle", "\nio_class=idle\n" in _kn("IOSchedulingClass=idle\n"))
check("IOSchedulingClass=2 -> io_class=best-effort", "\nio_class=best-effort\n" in _kn("IOSchedulingClass=2\n"))
check("IOSchedulingClass=realtime + IOSchedulingPriority=1",
      "\nio_class=realtime\nio_priority=1\n" in _kn("IOSchedulingClass=realtime\nIOSchedulingPriority=1\n"))
check("CPUSchedulingPolicy=idle -> sched_policy=idle", "\nsched_policy=idle\n" in _kn("CPUSchedulingPolicy=idle\n"))
check("CPUSchedulingPolicy=fifo + CPUSchedulingPriority=50",
      "\nsched_policy=fifo\nsched_priority=50\n" in _kn("CPUSchedulingPolicy=fifo\nCPUSchedulingPriority=50\n"))
check("ExecStart=+ keeps Nice= (scheduling isn't sandbox)", "\nnice=19\n" in si.unit_to_svc("p", si.parse_unit(
    "[Service]\nExecStart=+/usr/bin/true\nNice=19\nPrivateTmp=yes\n")))
_o = _kn("CPUSchedulingPolicy=batch\nCPUSchedulingPriority=0\n")
check("CPUSchedulingPriority=0 with batch is silent", "WARN" not in _o and "\nsched_priority=" not in _o)
_o = _kn("CPUSchedulingPolicy=batch\nCPUSchedulingPriority=50\n")
check("CPUSchedulingPriority without fifo/rr warns, dropped",
      "\nsched_priority=" not in _o and "CPUSchedulingPriority=50" in _o and "\nsched_policy=batch\n" in _o)
check("UMask=0022 -> no line", "umask" not in _kn("UMask=0022\n").lower())
check("UMask=0077 -> umask=0077", "\numask=0077\n" in _kn("UMask=0077\n"))
check("UMask=027 -> umask=0027", "\numask=0027\n" in _kn("UMask=027\n"))
_o = _kn("UMask=bogus\n")
check("UMask=bogus warns, no line", "UMask=bogus unrecognised, not applied" in _o and "\numask=" not in _o)
_o = _kn("ProtectHostname=bogus\n")
check("ProtectHostname=bogus warns, no line",
      "ProtectHostname=bogus unrecognised, not applied" in _o and "protect_hostname" not in _o)
_o = _kn("ProtectHostname=private\n")
check("ProtectHostname=private -> 1, no warning", "\nprotect_hostname=1\n" in _o and "WARN" not in _o)
_o = _kn("ProtectHostname=yes:box1\n")
check("ProtectHostname=yes:NAME -> 1, warns the name is not set",
      "\nprotect_hostname=1\n" in _o and "ProtectHostname=yes:box1" in _o)
_o = _kn("ProtectControlGroups=strict\n")
check("ProtectControlGroups=strict -> 1 with a warning",
      "\nprotect_control_groups=1\n" in _o and "ProtectControlGroups=strict" in _o)

# --- audit 4.2: Restart= / SuccessExitStatus= / RestartPreventExitStatus= ---
def _rp(body):
    return [l for l in si.unit_to_svc("p", si.parse_unit("[Service]\nExecStart=/usr/bin/true\n" + body)).splitlines()
            if "restart" in l.lower() or "exit_status" in l or "ExitStatus" in l]
check("no Restart= -> no_restart=1", _rp("") == ["no_restart=1"])
check("Restart=always -> nothing (the default)", _rp("Restart=always\n") == [])
for v in ("on-success", "on-failure", "on-abnormal", "on-abort", "on-watchdog"):
    check("Restart=%s -> restart=%s" % (v, v), _rp("Restart=%s\n" % v) == ["restart=%s" % v])
check("Restart=on-falure (typo) -> WARN + no_restart=1, as systemd keeps Restart=no",
      _rp("Restart=on-falure\n") == ["# schema-import WARN: Restart=on-falure is not a Restart= value: systemd keeps Restart=no",
                                      "no_restart=1"])
check("SuccessExitStatus= lines join, signals kept",
      "success_exit_status=143 SIGTERM 3" in _rp("Restart=on-failure\nSuccessExitStatus=143 SIGTERM\nSuccessExitStatus=3\n"))
check("RestartPreventExitStatus= mapped", "restart_prevent_exit_status=6 SIGKILL" in
      _rp("Restart=always\nRestartPreventExitStatus=6 SIGKILL\n"))
check("a bad ExitStatus token is dropped with a WARN, the rest kept",
      any("dropped EXIT_BOGUS" in l for l in _rp("SuccessExitStatus=EXIT_BOGUS 2\n")) and
      "success_exit_status=2" in _rp("SuccessExitStatus=EXIT_BOGUS 2\n"))

check("a timer's service drops restart= (the timer runs it)",
      "restart=" not in si.timer_to_svc("t", si.parse_unit("[Timer]\nOnCalendar=daily\n"),
                                        si.parse_unit("[Service]\nExecStart=/usr/bin/true\nRestart=on-failure\n")))

# --- audit 4.3: KillMode= / KillSignal= / FinalKillSignal= ---
def _km(body):
    return [l for l in si.unit_to_svc("k", si.parse_unit("[Service]\nExecStart=/usr/bin/true\nRestart=always\n" + body)).splitlines()
            if "kill" in l.lower()]
check("no KillMode= -> nothing", _km("") == [])
for v in ("control-group", "mixed", "process"):
    check("KillMode=%s -> kill_mode=%s" % (v, v), _km("KillMode=%s\n" % v) == ["kill_mode=%s" % v])
check("KillMode=none -> process + WARN", _km("KillMode=none\n") ==
      ["# schema-import WARN: KillMode=none mapped to kill_mode=process (the main process still gets the stop signal)",
       "kill_mode=process"])
check("KillSignal= / FinalKillSignal= mapped", _km("KillSignal=SIGINT\nFinalKillSignal=SIGQUIT\n") ==
      ["kill_signal=SIGINT", "final_kill_signal=SIGQUIT"])
check("an unknown KillSignal= dropped with a WARN", any("KillSignal=SIGRTMIN+3 dropped" in l for l in _km("KillSignal=SIGRTMIN+3\n")))
for bad in ("19", "0", "65"):
    check("KillSignal=%s (the parser refuses it) dropped, not emitted" % bad,
          not any(l.startswith("kill_signal=") for l in _km("KillSignal=%s\n" % bad)))

# --- audit 4.1: ExecReload= / notify-reload ---
def _rl(body):
    return [l for l in si.unit_to_svc("r", si.parse_unit("[Service]\nExecStart=/usr/bin/true\n" + body)).splitlines()
            if "reload" in l.lower()]
for form in ("/bin/kill -HUP $MAINPID", "/usr/bin/kill -s HUP $MAINPID", "/bin/kill -SIGHUP ${MAINPID}",
             "/bin/kill --signal=HUP $MAINPID", "-/bin/kill -HUP $MAINPID"):
    check("ExecReload=%s -> reload_signal=HUP" % form, _rl("ExecReload=%s\n" % form) == ["reload_signal=HUP"])
check("kill -URG $MAINPID -> reload_signal=URG", _rl("ExecReload=/bin/kill -URG $MAINPID\n") == ["reload_signal=URG"])
check("kill -KILL stays a command (reload_signal= refuses KILL)",
      _rl("ExecReload=/bin/kill -KILL $MAINPID\n") == ["exec_reload=/bin/kill -KILL $MAINPID"])
check("mixed ExecReload= lines all run as exec_reload, $MAINPID kept",
      _rl("ExecReload=/usr/sbin/nginx -s reload\nExecReload=/bin/kill -s USR2 ${MAINPID}\n") ==
      ["exec_reload=/usr/sbin/nginx -s reload", "exec_reload=/bin/kill -s USR2 $MAINPID"])
check("ExecReload= keeps '-' and expands Environment=",
      _rl("Environment=CONF=/etc/x.conf\nExecReload=-/usr/bin/true --conf ${CONF}\n") ==
      ["exec_reload=-/usr/bin/true --conf /etc/x.conf"])
check("ExecReload=+ is refused with a WARN, nothing emitted",
      _rl("ExecReload=+/usr/bin/true\n") == ["# schema-import WARN: ExecReload not translated: ExecReload=+/usr/bin/true uses a prefix schema-init can't honour"])
check("Type=notify-reload -> reload_signal=HUP", "reload_signal=HUP" in _rl("Type=notify-reload\n"))
check("Type=notify-reload ReloadSignal=SIGUSR1 -> USR1", "reload_signal=USR1" in _rl("Type=notify-reload\nReloadSignal=SIGUSR1\n"))
check("Type=notify-reload: ExecReload= wins", _rl("Type=notify-reload\nExecReload=/usr/bin/true r\n") ==
      ["exec_reload=/usr/bin/true r"])
check("no ExecReload=: no reload key", _rl("") == [])

# --- security audit 2026-11-05 ---
def warns(body):
    return [l[len(si.WARN_PREFIX):] for l in body.splitlines() if l.startswith(si.WARN_PREFIX)]
def svc(extra):
    return si.unit_to_svc("a", si.parse_unit("[Service]\nExecStart=/usr/bin/a\n" + extra))

# audit 4.10: DynamicUser= and SupplementaryGroups= are mapped, not warned about
_b = svc("DynamicUser=yes\nAmbientCapabilities=CAP_KILL CAP_IPC_LOCK\n")
check("DynamicUser (earlyoom shape) -> dynamic_user=1, its caps kept, no root",
      "dynamic_user=1\n" in _b and "ambient_caps=CAP_KILL,CAP_IPC_LOCK\n" in _b and "needs_root=1" not in _b
      and not any("root" in w for w in warns(_b)))
check("DynamicUser leaves the sandbox it implies to the engine",
      all(k not in _b for k in ("no_new_privs=", "private_tmp=", "protect_system=", "protect_home=")))
_b = svc("DynamicUser=yes\nPrivateTmp=no\n")
check("DynamicUser with an explicit PrivateTmp=no keeps it", "private_tmp=0\n" in _b and "dynamic_user=1\n" in _b)
_b = svc("DynamicUser=yes\nUser=wsdd\n")
check("DynamicUser with User= keeps both", "user=wsdd\n" in _b and "dynamic_user=1\n" in _b
      and not any("static user" in w for w in warns(_b)))
_b = svc("SupplementaryGroups=a b\nSupplementaryGroups=c\nUser=x\n")
check("SupplementaryGroups= lines add up", "supplementary_groups=a b c\n" in _b and not any("Supplementary" in w for w in warns(_b)))
_b = si.unit_to_svc("a", si.parse_unit("[Service]\nExecStart=+/usr/bin/a\nSupplementaryGroups=video\n"))
check("SupplementaryGroups= on an ExecStart=+ unit is noted, not dropped silently", "SupplementaryGroups" in _b)
_b = svc("SupplementaryGroups=a b\nSupplementaryGroups=\nSupplementaryGroups=c\n")
check("an empty SupplementaryGroups= resets", "supplementary_groups=c\n" in _b)
_b = svc("SupplementaryGroups=" + " ".join("g%d" % i for i in range(17)) + "\n")
check("SupplementaryGroups= past 16 is cut and said", "supplementary_groups=" + " ".join("g%d" % i for i in range(16)) + "\n" in _b
      and "SupplementaryGroups= past 16 dropped: g16" in _b)
check("DynamicUser=no is silent", not warns(svc("DynamicUser=no\n")))
check("ExecStart=+ is root under systemd too: no DynamicUser warning", not any(
    "DynamicUser" in w for w in warns(si.unit_to_svc("a", si.parse_unit(
        "[Service]\nExecStart=+/usr/bin/a\nDynamicUser=yes\n")))))
_b = warns(svc("CapabilityBoundingSet=CAP_KILL\nSystemCallFilter=@system-service\nRestrictNamespaces=yes\n"
               "IPAddressDeny=any\nInaccessiblePaths=/secret\nReadOnlyPaths=/data\nProtectClock=yes\n"))
check("dropped sandbox directives are all named (seccomp ones and the bounding set are mapped now)",
      all(any(k in w for w in _b) for k in ("IPAddressDeny", "InaccessiblePaths", "ReadOnlyPaths", "ProtectClock"))
      and not any("SystemCallFilter" in w or "RestrictNamespaces" in w or "CapabilityBoundingSet" in w for w in _b))
check("sandbox directives at their defaults are silent", not warns(svc(
    "PrivateDevices=no\nUMask=0022\nDevicePolicy=auto\nProtectProc=default\nProcSubset=all\n"
    "SystemCallFilter=\nMemoryDenyWriteExecute=false\n")))
check("CapabilityBoundingSet= with no value is the empty set, the strictest",
      "bounding_caps=\n" in svc("CapabilityBoundingSet=\n"))


def _bc(body, head="ExecStart=/bin/a\n"):
    out = si.unit_to_svc("a", si.parse_unit("[Service]\n" + head + body))
    return [ln for ln in out.splitlines() if ln.startswith("bounding_caps=")], out


check("CapabilityBoundingSet= list -> bounding_caps= in kernel order", _bc(
    "CapabilityBoundingSet=CAP_NET_BIND_SERVICE CAP_CHOWN\n")[0] == ["bounding_caps=CAP_CHOWN,CAP_NET_BIND_SERVICE"])
check("CapabilityBoundingSet=~ -> a drop list (newer kernel caps stay, as under systemd)", _bc(
    "CapabilityBoundingSet=~CAP_SYS_ADMIN\n")[0] == ["bounding_caps=~CAP_SYS_ADMIN"])
check("CapabilityBoundingSet= lines OR together", _bc(
    "CapabilityBoundingSet=CAP_KILL\nCapabilityBoundingSet=CAP_CHOWN\n")[0] == ["bounding_caps=CAP_CHOWN,CAP_KILL"])
check("CapabilityBoundingSet=~ after a list takes out of it", _bc(
    "CapabilityBoundingSet=CAP_KILL CAP_CHOWN\nCapabilityBoundingSet=~CAP_KILL\n")[0] == ["bounding_caps=CAP_CHOWN"])
check("CapabilityBoundingSet= empty value resets to the empty set", _bc(
    "CapabilityBoundingSet=CAP_KILL\nCapabilityBoundingSet=\n")[0] == ["bounding_caps="])
check("CapabilityBoundingSet= that ends at the full set writes nothing", _bc(
    "CapabilityBoundingSet=~CAP_KILL\nCapabilityBoundingSet=CAP_KILL\n")[0] == [])
check("CapabilityBoundingSet= a later line naming no known cap replaces, as systemd's sum==0", _bc(
    "CapabilityBoundingSet=CAP_KILL\nCapabilityBoundingSet=CAP_FROB\n")[0] == ["bounding_caps="]
    and _bc("CapabilityBoundingSet=CAP_KILL\nCapabilityBoundingSet=~CAP_FROB\n")[0] == [])
_o = _bc("CapabilityBoundingSet=CAP_KILL CAP_FROB\n")
check("CapabilityBoundingSet= unknown name is said and left out", _o[0] == ["bounding_caps=CAP_KILL"]
      and "CAP_FROB not a capability schema-init knows" in _o[1])
_o = _bc("CapabilityBoundingSet=CAP_KILL\nAmbientCapabilities=CAP_NET_RAW\n", "ExecStart=/bin/a\nUser=u\n")
check("CapabilityBoundingSet= widened by an AmbientCapabilities= cap it lacks (engine refuses otherwise)",
      _o[0] == ["bounding_caps=CAP_KILL,CAP_NET_RAW"] and "widened by AmbientCapabilities= CAP_NET_RAW" in _o[1])
check("CapabilityBoundingSet= with ExecStart=+: unsandboxed, no bounding_caps",
      _bc("CapabilityBoundingSet=CAP_KILL\n", "ExecStart=+/bin/a\n")[0] == [])
check("CapabilityBoundingSet= with ExecStart=!: still applies (! only skips User=)",
      _bc("CapabilityBoundingSet=CAP_KILL\n", "ExecStart=!/bin/a\nUser=u\n")[0] == ["bounding_caps=CAP_KILL"])
_o = _bc("CapabilityBoundingSet=" + " ".join(si._ENGINE_CAPS_ORDER[:-1]) + "\n")
check("bounding_caps= long keep list -> a drop list under the 511-byte line, said",
      _o[0] == ["bounding_caps=~CAP_CHECKPOINT_RESTORE"] and "written as a drop list" in _o[1])
# colord.service (Fedora, Debian): a 36-name ~ list is 530 bytes as written
_o = _bc("CapabilityBoundingSet=~" + " ".join(si._ENGINE_CAPS_ORDER[5:]) + "\n")
check("bounding_caps= long drop list -> a keep list under the 511-byte line, said",
      _o[0] == ["bounding_caps=" + ",".join(si._ENGINE_CAPS_ORDER[:5])] and "written as a keep list" in _o[1])
check("mandatory access control and PID isolation are named", all(any(k in w for w in warns(svc(
    "SELinuxContext=x\nAppArmorProfile=x\nSecureBits=keep-caps\nPrivatePIDs=yes\n"))) for k in (
    "SELinuxContext", "AppArmorProfile", "SecureBits", "PrivatePIDs")))
check("DynamicUser names what it implies that isn't enforced yet",
      any("RemoveIPC" in w and "RestrictSUIDSGID" in w for w in warns(svc("DynamicUser=yes\n"))))
check("ExecCondition= is named: the unit starts unconditionally",
      any("ExecCondition" in w for w in warns(svc("ExecCondition=/bin/check\n"))))
check("ExecStartPost= is named: it never runs",
      any("ExecStartPost" in w for w in warns(svc("ExecStartPost=/bin/after\n"))))
check("RootDirectory= says the unit is no longer confined",
      any("RootDirectory" in w for w in warns(svc("RootDirectory=/srv/jail\n"))))
_ur = tempfile.mkdtemp(); os.makedirs(os.path.join(_ur, "etc"))
open(os.path.join(_ur, "etc/passwd"), "w").write("foo:x:900:900::/:/bin/sh\n")
open(os.path.join(_ur, "etc/group"), "w").write("foo:x:900:\nbar:x:901:\n")
_saved_env = {k: os.environ.get(k) for k in ("MIGRATE_ROOT", "SCHEMA_SVC_DIR", "SCHEMA_STATE_DIR", "SCHEMA_BUS_OVERRIDE_DIR")}
for k in _saved_env:
    os.environ.pop(k, None)
os.environ["MIGRATE_ROOT"] = _ur
check("Group= no longer warns: the engine applies group=",
      not any("Group=" in w for w in warns(svc("User=foo\nGroup=bar\n"))))
check("SupplementaryGroups= is mapped, not warned about",
      not any("SupplementaryGroups" in w for w in warns(svc("User=foo\nSupplementaryGroups=bar\n"))))
si.set_user_mode(si.user_context("/h", 1000, "u", {"XDG_RUNTIME_DIR": "/r"}))
check("user mode runs as the user: no privilege warnings", not warns(svc("PrivateNetwork=yes\nGroup=bar\n")))
si.set_user_mode(None)

# drop-ins, modes, a bad unit, names
_ar = tempfile.mkdtemp()
os.environ["MIGRATE_ROOT"] = _ar
_ul, _et = os.path.join(_ar, "usr/lib/systemd/system"), os.path.join(_ar, "etc/systemd/system")
_sd = os.path.join(_ar, "etc/schema-init/services")
for d in (_ul, _et, _sd, os.path.join(_ar, "var/lib/schema-init"), os.path.join(_ar, "tmp"),
          os.path.join(_ar, "etc/init.d")):
    os.makedirs(d)
def put(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)
def body_of(n):
    return open(os.path.join(_sd, n + ".svc")).read()
def mode_of(n):
    return os.stat(os.path.join(_sd, n)).st_mode & 0o777
def quiet(units, **kw):
    return si.drain(units=units, log=lambda *_: None, **kw)

put(os.path.join(_ul, "di.service"), "[Service]\nExecStart=/usr/bin/base\nEnvironment=OLD=1\n")
put(os.path.join(_et, "di.service.d/h.conf"),
    "[Service]\nUser=nobody\nNoNewPrivileges=yes\nExecStart=\nExecStart=/usr/bin/over\nEnvironment=\nEnvironment=NEW=2\n")
quiet(["di.service"])
_b = body_of("di")
check("system mode: a drop-in's User= applies", "user=nobody\n" in _b and "needs_root" not in _b)
check("system mode: a drop-in's hardening applies", "no_new_privs=1\n" in _b)
check("system mode: a drop-in replaces ExecStart=", "exec=/usr/bin/over\n" in _b)
check("Environment= with no value resets the list", "env=NEW=2\n" in _b and "OLD" not in _b)
put(os.path.join(_ul, "pr.service"), "[Service]\nExecStart=/usr/bin/pr\n")
put(os.path.join(_ul, "pr.service.d/same.conf"), "[Service]\nUser=vendor\n")
put(os.path.join(_et, "pr.service.d/same.conf"), "[Service]\nUser=admin\n")
quiet(["pr.service"])
check("/etc drop-in hides a vendor one of the same name", "user=admin\n" in body_of("pr"))
put(os.path.join(_ul, "mk.service"), "[Service]\nExecStart=/usr/bin/mk\n")
os.symlink("/dev/null", os.path.join(_et, "mk.service"))
put(os.path.join(_et, "mk.service.d/x.conf"), "[Service]\nExecStart=/usr/bin/mk2\n")
check("a masked unit stays masked whatever its drop-ins say", si.import_one("mk.service")[0] == "skipped")
put(os.path.join(_ul, "jobt.timer"), "[Timer]\nOnCalendar=daily\n")
put(os.path.join(_ul, "jobt.service"), "[Service]\nType=oneshot\nExecStart=/usr/bin/j\n")
put(os.path.join(_et, "jobt.service.d/u.conf"), "[Service]\nUser=nobody\n")
quiet(["jobt.timer"])
check("a timer's service takes its drop-ins", "user=nobody\n" in body_of("jobt"))

put(os.path.join(_et, "sec.service"), "[Service]\nEnvironment=T=hunter2\nExecStart=/usr/bin/sec\n", 0o600)
quiet(["sec.service"])
check("a private unit's .svc is private", mode_of("sec.svc") == 0o600)
put(os.path.join(_et, "sec2.service"), "[Service]\nType=forking\nEnvironment=T=hunter2\nExecStart=/usr/bin/s\n", 0o600)
quiet(["sec2.service"])
check("a private unit's skip stub is private", mode_of("sec2.svc.skipped") == 0o600)
put(os.path.join(_ul, "sdi.service"), "[Service]\nExecStart=/usr/bin/sdi\n")
put(os.path.join(_et, "sdi.service.d/s.conf"), "[Service]\nEnvironment=T=hunter2\n", 0o600)
quiet(["sdi.service"])
check("a private drop-in makes the .svc private", mode_of("sdi.svc") == 0o600)
put(os.path.join(_ul, "pub.service"), "[Service]\nExecStart=/usr/bin/pub\n")
quiet(["pub.service"])
check("a world-readable unit keeps a 0644 .svc", mode_of("pub.svc") == 0o644)
os.chmod(os.path.join(_ul, "pub.service"), 0o600)
quiet(["pub.service"], force=True)
check("--force over a 0644 .svc tightens it", mode_of("pub.svc") == 0o600)
check("no temp file left behind", not [e for e in os.listdir(_sd) if e.endswith(".tmp")])

with open(os.path.join(_ul, "bad8.service"), "wb") as f:
    f.write(b"[Service]\nExecStart=/bin/x\n# \xff\xfe\n")
put(os.path.join(_ul, "goodafter.service"), "[Service]\nExecStart=/usr/bin/goodafter\n")
put(os.path.join(_ul, "hugesec.service"), "[Service]\nExecStart=/usr/bin/hugesec\nRestart=always\nRestartSec=%s\n" % ("1" * 400))
_q = os.path.join(_ar, "var/lib/schema-init/pending.list")
put(_q, "bad8.service\ngoodafter.service\n")
_c = si.drain(log=lambda *_: None)
check("a non-UTF-8 unit is one error, not the end of the drain",
      _c["error"] == 1 and _c["imported"] == 1 and os.path.exists(os.path.join(_sd, "goodafter.svc")))
check("the unit that failed stays queued", open(_q).read() == "bad8.service\n")
os.remove(_q)
check("an overflowing timespan is just not understood", si._timespan_sec("1" * 400) is None)
import signal
signal.alarm(10)    # the old regex hangs here for far longer than the suite runs
check("a long bad timespan answers at once", si._timespan_sec("1" * 64 + "!") is None)
signal.alarm(0)
check("timespans still parse", si._timespan_sec("1min 30s") == 90 and si._timespan_sec("500ms") == 1
      and si._timespan_sec("30") == 30 and si._timespan_sec("1.") is None and si._timespan_sec("x") is None)
with open(os.path.join(_ul, "other8.timer"), "wb") as f:
    f.write(b"[Timer]\nOnCalendar=daily\n# \xff\n")
put(os.path.join(_ul, "bystander.service"), "[Service]\nExecStart=/usr/bin/bystander\n")
check("someone else's unreadable timer doesn't fail this unit", si.import_one("bystander.service")[0] == "imported")
os.remove(os.path.join(_ul, "other8.timer"))
with open(_q, "wb") as f:
    f.write(b"b\xff.service\ngoodq.service\n")
put(os.path.join(_ul, "goodq.service"), "[Service]\nExecStart=/usr/bin/goodq\n")
_c = si.drain(log=lambda *_: None)
check("a non-UTF-8 queue line doesn't stop the drain", _c["imported"] == 1 and _c["not-found"] == 1)
os.remove(_q)
put(os.path.join(_ul, "shh.service"), "[Service]\nExecStart=/usr/bin/shh\n")
_dd = os.path.join(_et, "shh.service.d")
put(os.path.join(_dd, "s.conf"), "[Service]\nEnvironment=T=hunter2\n", 0o644)
os.chmod(_dd, 0o700)
quiet(["shh.service"])
check("a 0644 drop-in in a 0700 directory is still private", mode_of("shh.svc") == 0o600)

put(os.path.join(_ar, "tmp/evil.service"), "[Service]\nExecStart=/usr/bin/evil\n")
put(os.path.join(_ar, "tmp/evil"), "#!/bin/sh\n", 0o755)
for _n in ("../../../../tmp/evil", "/etc/init.d/../../tmp/evil", "/etc/sv/../../tmp/evil", "/etc/sv/a;b", "a\nb"):
    check("name refused: %r" % _n, si.import_one(_n)[0] == "error")
put(os.path.join(_ul, "trav.socket"), "[Socket]\nListenStream=1\nService=../../../../tmp/evil.service\n")
check("Socket Service= can't leave the service dir", si.import_one("trav.socket")[0] == "error")
put(os.path.join(_ul, "travt.timer"), "[Timer]\nOnCalendar=daily\nUnit=../../../../tmp/evil.service\n")
put(os.path.join(_ul, "travt.service"), "[Service]\nExecStart=/usr/bin/t\n")
check("Timer Unit= can't leave the unit dir", si.import_one("travt.timer")[0] == "skipped")
check("templates and escapes are still legal names", si.import_one("ghost@x\\x2dy.service")[0] == "not-found")
try:
    si.condition_lines(si.parse_unit("[Unit]\nRequires=dev-a\\x0aexec=/bin/evil.device\n"))
    check("a control character in a device unit is refused", False)
except si.Skip:
    check("a control character in a device unit is refused", True)
try:
    si.condition_lines(si.parse_unit("[Unit]\nRequires=dev-a\\x85exec=/bin/evil.device\n"))
    check("NEL in a device unit is refused: splitlines() breaks on it", False)
except si.Skip:
    check("NEL in a device unit is refused: splitlines() breaks on it", True)
check("a reset Requires= takes back its device condition", not si.condition_lines(si.parse_unit(
    "[Unit]\nRequires=dev-tty.device\nRequires=\n")))
check("a reset Requires= takes back its dep=", "dep=x" not in si.unit_to_svc("a", si.parse_unit(
    "[Unit]\nDefaultDependencies=no\nRequires=x.service\nRequires=\n[Service]\nExecStart=/bin/a\n"), known={"x"}))
check("a drop-in's OnCalendar= reset is one schedule", "on_calendar=Mon 00:00" in "\n".join(si.timer_lines(si.parse_unit(
    "[Timer]\nOnCalendar=daily\nOnCalendar=\nOnCalendar=weekly\n"))[0]))
check("OnCalendar= reset to OnBootSec= is a boot timer", "on_boot_sec=60" in si.timer_lines(si.parse_unit(
    "[Timer]\nOnCalendar=daily\nOnCalendar=\nOnBootSec=1min\n"))[0])

_b = si.unit_to_svc("a", si.parse_unit("[Service]\nExecStart=@/usr/bin/a argv0 --flag\n"))
check("ExecStart=@ does not pass argv0 as an argument",
      "exec=/usr/bin/a\nargs=--flag\n" in _b and "argv0\n" not in _b.replace("WARN", ""))
check("ExecStart=@ warns argv[0] was lost", any("argv[0]" in w for w in warns(_b)))
_b = si.unit_to_svc("a", si.parse_unit(
    "[Service]\nType=oneshot\nExecStartPre=/bin/pre\nExecStart=-/bin/one x\nExecStart=/bin/sh -c 'a || b'\nExecStart=/bin/last y\n"))
check("a oneshot's earlier ExecStart= lines run first, in order",
      'exec_pre=/bin/pre\nexec_pre=-/bin/one x\nexec_pre=/bin/sh -c "a || b"\n' in _b
      and "exec=/bin/last\nargs=y\n" in _b)
_b = si.timer_to_svc("a", si.parse_unit("[Timer]\nOnCalendar=daily\n"), si.parse_unit(
    "[Service]\nType=oneshot\nExecStart=/bin/backup\nExecStart=/bin/prune\n"))
check("so does a timer's", "exec_pre=/bin/backup\n" in _b and "exec=/bin/prune\n" in _b)
try:
    si.unit_to_svc("a", si.parse_unit("[Service]\nType=oneshot\n" + "".join("ExecStart=/bin/c%d\n" % i for i in range(10))))
    check("too many for exec_pre is refused, not half-run", False)
except si.Skip:
    check("too many for exec_pre is refused, not half-run", True)
for _p in "!+":
    try:
        si.unit_to_svc("a", si.parse_unit("[Service]\nType=oneshot\nUser=foo\nExecStart=/bin/one\nExecStart=%s/bin/two\n" % _p))
        check("ExecStart=%s last can't take User= from the lines before it" % _p, False)
    except si.Skip:
        check("ExecStart=%s last can't take User= from the lines before it" % _p, True)
_b = si.unit_to_svc("a", si.parse_unit("[Service]\nType=oneshot\nExecStart=/bin/one\nExecStart=\nExecStart=/bin/two\n"))
check("a reset ExecStart= leaves only what follows", "exec=/bin/two\n" in _b and "/bin/one" not in _b)

for k, v in _saved_env.items():
    if v is None:
        os.environ.pop(k, None)
    else:
        os.environ[k] = v

# --- $RUNTIME_DIRECTORY: systemd sets it, and cockpit-certificate-ensure exits 1 without it ---
def _rtenv(extra):
    return si.unit_to_svc("r", si.parse_unit("[Service]\nExecStart=/bin/r\n" + extra))
# the engine sets $RUNTIME_DIRECTORY (audit 4.4); the importer still knows the path
# for expanding ${RUNTIME_DIRECTORY} in commands
check("RUNTIME_DIRECTORY left to the engine", "RUNTIME_DIRECTORY" not in _rtenv("RuntimeDirectory=r1\n") and "runtime_dir=r1\n" in _rtenv("RuntimeDirectory=r1\n"))
check("no RuntimeDirectory=, no key", "runtime_dir" not in _rtenv(""))
check("an emptied RuntimeDirectory=, no key", "runtime_dir" not in _rtenv("RuntimeDirectory=x\nRuntimeDirectory=\n"))
check("only dropped directories, no key", "runtime_dir=" not in _rtenv("RuntimeDirectory=../bad\n"))
check("duplicates merge", "runtime_dir=dd\n" in _rtenv("RuntimeDirectory=dd\nRuntimeDirectory=dd\n"))
check("a value the unit sets wins", "env=RUNTIME_DIRECTORY=/mine\n" in _rtenv("RuntimeDirectory=q\nEnvironment=RUNTIME_DIRECTORY=/mine\n")
      and _rtenv("RuntimeDirectory=q\nEnvironment=RUNTIME_DIRECTORY=/mine\n").count("env=RUNTIME_DIRECTORY") == 1)
def _rtcmd(cmd, extra="RuntimeDirectory=q\n"):
    return si.unit_to_svc("r", si.parse_unit("[Service]\nExecStart=" + cmd + "\n" + extra))
check("${RUNTIME_DIRECTORY} in an argument survives", "args=--sock=/run/q/s\n" in _rtcmd("/bin/r --sock=${RUNTIME_DIRECTORY}/s"))
check("in a shell script too", "RUNTIME_DIRECTORY" in _rtcmd("/bin/sh -c 'cd ${RUNTIME_DIRECTORY} && exec r'") or "/run/q" in _rtcmd("/bin/sh -c 'cd ${RUNTIME_DIRECTORY} && exec r'"))
check("the script isn't lost", "exec r" in _rtcmd("/bin/sh -c 'cd ${RUNTIME_DIRECTORY} && exec r'"))
check("in ExecStartPre= too", "/run/q/x" in _rtcmd("/bin/r", "RuntimeDirectory=q\nExecStartPre=/bin/p ${RUNTIME_DIRECTORY}/x\n"))
check("with an EnvironmentFile= it waits for runtime (the engine sets the variable)",
      "args=--sock=${RUNTIME_DIRECTORY}/s\n" in _rtcmd("/bin/r --sock=${RUNTIME_DIRECTORY}/s", "RuntimeDirectory=q\nEnvironmentFile=/etc/x\n"))
_long = _rtenv("RuntimeDirectory=" + " ".join("d%d" % i + "x" * 60 for i in range(8)) + "\n")
check("long names split over several runtime_dir= lines under the line limit",
      _long.count("runtime_dir=") >= 2 and all(len(l) <= 511 for l in _long.splitlines()) and all("d%d" % i in _long for i in range(8)))
# --- the rest of the family, each expectation seen on real systemd (VM 202) ---
for key, base, var, nk in (("StateDirectory", "/var/lib", "STATE_DIRECTORY", "state_dir"),
                           ("CacheDirectory", "/var/cache", "CACHE_DIRECTORY", "cache_dir"),
                           ("LogsDirectory", "/var/log", "LOGS_DIRECTORY", "logs_dir")):
    _d = _rtenv("User=nobody\nGroup=nobody\n" + key + "=fam\n")
    check(key + ": native key, no install line, no env line", "%s=fam\n" % nk in _d and "install -d" not in _d and var not in _d)
    check(key + ": mode honoured", "%s_mode=0700\n" % nk in _rtenv(key + "=fam\n" + key + "Mode=0700\n"))
    check(key + ": variable expands in a command", "args=--d=%s/fam/x\n" % base in si.unit_to_svc("r", si.parse_unit(
        "[Service]\nExecStart=/bin/r --d=${%s}/x\n%s=fam\n" % (var, key))))
# ConfigurationDirectory=: real systemd leaves an existing one alone. Handing a packaged
# root:adm 0750 config dir to the service user would let it rewrite its own config.
_c = _rtenv("User=nobody\nConfigurationDirectory=fam\n")
check("config dir: only made if absent", "test -e /etc/fam ||" in _c)
check("config dir: fresh one stays root's, not User='s (systemd.exec)", "install -d -m 0755 /etc/fam\"" in _c
      and "-o nobody" not in _c and "-g " not in _rtenv("Group=adm\nConfigurationDirectory=fam\n"))
check("config dir: never an unconditional install", "exec_pre=+-/usr/bin/install" not in _c)
check("config dir: variable set", "env=CONFIGURATION_DIRECTORY=/etc/fam\n" in _c)
check("config dir: mode honoured when fresh", "-m 0700 " in _rtenv("ConfigurationDirectory=fam\nConfigurationDirectoryMode=0700\n"))
check("config dir: expands", "args=--d=/etc/fam/x\n" in si.unit_to_svc("r", si.parse_unit(
      "[Service]\nExecStart=/bin/r --d=${CONFIGURATION_DIRECTORY}/x\nConfigurationDirectory=fam\n")))
_cq = _rtenv("ConfigurationDirectory=\"a b\" ok\n")
check("config dir: a name the shell line can't carry is warned, not run", "a b" not in "".join(l for l in _cq.splitlines() if l.startswith("exec_pre=")) and "test -e /etc/ok ||" in _cq and si.WARN_PREFIX in _cq)
for _p in ("full", "strict"):
    check("config dir stays writable under ProtectSystem=" + _p, "rw_path=" in _rtenv("ProtectSystem=%s\nConfigurationDirectory=qp\n" % _p) and "/etc/qp" in [l for l in _rtenv("ProtectSystem=%s\nConfigurationDirectory=qp\n" % _p).splitlines() if l.startswith("rw_path=")][0])
check("no protection, no rw_path", "rw_path=" not in _rtenv("ConfigurationDirectory=qp\n"))
_bang = si.unit_to_svc("ch", si.parse_unit("[Service]\nUser=_chrony\nExecStart=!/usr/sbin/chronyd\nStateDirectory=chrony\n"
                                           "LogsDirectory=chrony\n"))
check("ExecStart=! with User= and *Directory=: dirs go to User=, process stays root",
      "dir_owner=_chrony\n" in _bang and "needs_root=1\n" in _bang and "user=" not in _bang
      and "owned by root" not in _bang)
check("... with Group=, to that group",
      "dir_owner=_chrony:adm\n" in si.unit_to_svc("ch", si.parse_unit(
          "[Service]\nUser=_chrony\nGroup=adm\nExecStart=+/usr/sbin/chronyd\nRuntimeDirectory=chrony\n")))
check("... Group= alone: root:GROUP", "dir_owner=root:adm\n" in si.unit_to_svc("ch", si.parse_unit(
      "[Service]\nGroup=adm\nExecStart=!/usr/sbin/chronyd\nStateDirectory=chrony\n")))
check("... not when an empty value cleared the list", "dir_owner" not in si.unit_to_svc("ch", si.parse_unit(
      "[Service]\nUser=_chrony\nExecStart=!/usr/sbin/chronyd\nStateDirectory=chrony\nStateDirectory=\n")))
check("... not without a *Directory=", "dir_owner" not in si.unit_to_svc("ch", si.parse_unit(
      "[Service]\nUser=_chrony\nExecStart=!/usr/sbin/chronyd\n")))
check("... not for ExecStart=!! (runs as User=)", "dir_owner" not in si.unit_to_svc("ch", si.parse_unit(
      "[Service]\nUser=_chrony\nExecStart=!!/usr/sbin/chronyd\nStateDirectory=chrony\n")))
check("... not for a ConfigurationDirectory= alone (root's anyway)", "dir_owner" not in si.unit_to_svc("ch", si.parse_unit(
      "[Service]\nUser=_chrony\nExecStart=!/usr/sbin/chronyd\nConfigurationDirectory=chrony\n")))
_ls = lambda body: si.unit_to_svc("ls", si.parse_unit("[Unit]\nDescription=x\n" + body))
check("RemainAfterExit=yes on a oneshot: kept as is, no warning",
      "RemainAfterExit" not in _ls("[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/bin/true\n"))
# akmods-shutdown: the whole job is its ExecStop= (#702)
_ak = ("[Unit]\nBefore=shutdown.service\n[Service]\nType=oneshot\nRemainAfterExit=yes\n"
       "ExecStart=/bin/true\nExecStop=-/bin/false\n%s[Install]\nWantedBy=multi-user.target\n")
_aks = _ls(_ak % "TimeoutStopSec=5min\n")
check("RemainAfterExit oneshot: remain_after_exit=1 + exec_stop in system mode, no warning",
      "oneshot=1\nremain_after_exit=1\n" in _aks and "exec_stop=-/bin/false\n" in _aks
      and "stop_timeout_sec=300\n" in _aks and "not run" not in _aks)
check("RemainAfterExit oneshot: no TimeoutStopSec= -> systemd's 90 s", "stop_timeout_sec=90\n" in _ls(_ak % ""))
check("RemainAfterExit oneshot without ExecStop: no stop timeout written",
      "remain_after_exit=1\n" in _ls("[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/bin/true\n")
      and "stop_timeout_sec" not in _ls("[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/bin/true\n"))
check("oneshot without RemainAfterExit: ExecStop still only warned about",
      "exec_stop" not in _ls(_ak.replace("RemainAfterExit=yes\n", "") % "")
      and "not enforced: ExecStop" in _ls(_ak.replace("RemainAfterExit=yes\n", "") % ""))
_akp = lambda pre, idl: _ls((_ak % "").replace("ExecStart=", idl + "ExecStart=" + pre))
check("ExecStart=+ with User=: ExecStop would run as root, dropped with a warning",
      "exec_stop=" not in _akp("+", "User=nobody\n") and "not enforced: ExecStop" in _akp("+", "User=nobody\n")
      and "exec_stop=" not in _akp("!", "Group=nobody\n") and "exec_stop=" not in _akp("+", "DynamicUser=yes\n"))
check("ExecStart=+ without another identity, or User= without +: ExecStop kept",
      "exec_stop=" in _akp("+", "") and "exec_stop=" in _akp("+", "User=root\n")
      and "exec_stop=" in _akp("", "User=nobody\n"))
_akl = _ls(_ak.replace("ExecStop=-/bin/false", "ExecStop=/bin/false " + "x" * 520) % "")
check("ExecStop= over the line limit: dropped with a warning, unit still imported",
      "\nexec_stop=" not in _akl and "remain_after_exit=1\n" in _akl and "ExecStop" in _akl)
_akv = _ls(_ak.replace("ExecStop=-/bin/false", "ExecStop=/bin/false --config ${FOO_CONF} down") % "")
check("ExecStop= with an unresolved variable: dropped with a warning, not run short",
      "\nexec_stop=" not in _akv and "not enforced: ExecStop" in _akv)
_akt = si.timer_to_svc("t", si.parse_unit("[Timer]\nOnCalendar=daily\n"), si.parse_unit(_ak % ""))
check("timer-started RemainAfterExit unit: not kept active, ExecStop only warned about",
      "remain_after_exit" not in _akt and "exec_stop" not in _akt and "not enforced: ExecStop" in _akt)
check("RemainAfterExit=yes on Type=forking: warned",
      "not enforced: RemainAfterExit" in _ls("[Service]\nType=forking\nPIDFile=/run/x.pid\n"
                                            "RemainAfterExit=yes\nExecStart=/bin/x\n"))
check("Conflicts= on targets only: no warning",
      "Conflicts" not in _ls("Conflicts=shutdown.target emergency.target\n[Service]\nExecStart=/bin/x\n"))
_cf = _ls("Conflicts=shutdown.target tlp.service\n[Service]\nExecStart=/bin/x\n")
check("Conflicts= naming a service: warned as a WARN line, the target left out",
      si.WARN_PREFIX + "Conflicts=tlp.service: starting one" in _cf and "not enforced: Conflicts" in _cf)
check("Conflicts= on the activating socket: warned",
      "Conflicts=old.service (on its .socket)" in si.unit_to_svc("ls", si.parse_unit("[Service]\nExecStart=/bin/x\n"),
          sock=si.parse_unit("[Unit]\nConflicts=old.service\n[Socket]\nListenStream=/run/ls.sock\n")))
check("ExecStop=kill $MAINPID with KillSignal=15: same signal, no warning",
      "ExecStop" not in _ls("[Service]\nExecStart=/bin/x\nKillSignal=15\nExecStop=/bin/kill $MAINPID\n"))
check("ExecStop=kill -9 $MAINPID with KillSignal=SIGKILL: no warning",
      "ExecStop" not in _ls("[Service]\nExecStart=/bin/x\nKillSignal=SIGKILL\nExecStop=/bin/kill -9 $MAINPID\n"))
check("NotifyAccess=all on Type=simple: warned",
      "NotifyAccess=all on Type=simple" in _ls("[Service]\nNotifyAccess=all\nExecStart=/bin/x\n"))
check("ExecStop= on a system unit: warned, not run",
      "not enforced: ExecStop" in _ls("[Service]\nExecStart=/bin/x\nExecStop=/bin/x --quit\n")
      and "exec_stop=" not in _ls("[Service]\nExecStart=/bin/x\nExecStop=/bin/x --quit\n"))
for _st in ("/bin/kill $MAINPID", "/bin/kill -TERM $MAINPID", "/usr/bin/kill -s SIGTERM ${MAINPID}"):
    check("ExecStop=%s is the kill_signal itself: no warning" % _st,
          "ExecStop" not in _ls("[Service]\nExecStart=/bin/x\nExecStop=%s\n" % _st))
check("ExecStop=kill -INT $MAINPID with KillSignal=SIGINT: no warning",
      "ExecStop" not in _ls("[Service]\nExecStart=/bin/x\nKillSignal=SIGINT\nExecStop=/bin/kill -INT $MAINPID\n"))
check("ExecStop=kill -INT $MAINPID with the default kill_signal: warned",
      "not enforced: ExecStop" in _ls("[Service]\nExecStart=/bin/x\nExecStop=/bin/kill -INT $MAINPID\n"))
check("ExecStopPost= on a system unit: warned",
      "not enforced: ExecStopPost" in _ls("[Service]\nExecStart=/bin/x\nExecStopPost=/bin/rm -f /run/x\n"))
check("ExecStopPost=kill $MAINPID: warned (the main process is gone by then)",
      "not enforced: ExecStopPost" in _ls("[Service]\nExecStart=/bin/x\nExecStopPost=/bin/kill $MAINPID\n"))
check("NotifyAccess=main: no warning",
      "NotifyAccess" not in _ls("[Service]\nType=notify\nNotifyAccess=main\nExecStart=/bin/x\n"))
_na = _ls("[Service]\nType=notify\nNotifyAccess=all\nExecStart=/bin/x\n")
check("NotifyAccess=all on a system unit: warned, main_pid_notify not set",
      "not enforced: NotifyAccess" in _na and "main_pid_notify" not in _na)
# notify_access= (Charles 11-30 #5): systemd's default for a notify unit is main
_nx = lambda na, t="notify": _ls("[Service]\nType=%s\n%sExecStart=/bin/x\n" % (t, na and "NotifyAccess=%s\n" % na))
check("Type=notify, NotifyAccess unset -> notify_access=main, no warning",
      "notify_access=main\n" in _nx("") and "NotifyAccess" not in _nx(""))
check("NotifyAccess=main -> notify_access=main", "notify_access=main\n" in _nx("main"))
check("NotifyAccess=exec -> main, warned about control processes",
      "notify_access=main\n" in _nx("exec") and "NotifyAccess=exec" in _nx("exec")
      and "control process" in _nx("exec"))
check("NotifyAccess=all -> notify_access=all", "notify_access=all\n" in _na)
check("NotifyAccess=none on notify -> main, warned systemd forces main",
      "notify_access=main\n" in _nx("none") and "systemd forces main" in _nx("none"))
check("Type=notify-reload maps like notify", "notify_access=main\n" in _nx("", "notify-reload"))
check("NotifyAccess=all on Type=simple: no notify_access key",
      "notify_access" not in _ls("[Service]\nNotifyAccess=all\nExecStart=/bin/x\n"))
si.set_user_mode(si.user_context("/home/u", 1000, "u", {"XDG_RUNTIME_DIR": "/run/user/1000"}))
_ua = hard("Type=notify\nNotifyAccess=all\n")
check("user NotifyAccess=all -> main_pid_notify=1 + notify_access=all",
      "main_pid_notify=1\n" in _ua and "notify_access=all\n" in _ua)
si.set_user_mode(None)
_kt = lambda extra: si.unit_to_svc("kt", si.parse_unit("[Service]\nExecStart=/bin/kt\n" + extra))
check("ReadWritePaths= under /sys with ProtectKernelTunables= -> rw_path (fprintd)",
      "rw_path=/sys/devices\n" in _kt("ProtectKernelTunables=yes\nReadWritePaths=/sys/devices\n"))
check("... /proc/sys too", "rw_path=/proc/sys/net\n" in _kt("ProtectKernelTunables=yes\nReadWritePaths=/proc/sys/net\n"))
check("... and the rest of ns.c's list (/proc/irq)", "rw_path=/proc/irq\n" in _kt("ProtectKernelTunables=yes\nReadWritePaths=/proc/irq\n"))
check("... /sys/fs/cgroup with ProtectControlGroups=",
      "rw_path=/sys/fs/cgroup/x\n" in _kt("ProtectControlGroups=yes\nReadWritePaths=/sys/fs/cgroup/x\n"))
check("/sys writable already without ProtectKernelTunables=: no rw_path",
      "rw_path=" not in _kt("ReadWritePaths=/sys/devices\n"))
check("rw_path under protect_system and /sys together",
      "rw_path=/etc/a\n" in _kt("ProtectSystem=full\nProtectKernelTunables=yes\nReadWritePaths=/etc/a /sys/b\n")
      and "rw_path=/sys/b\n" in _kt("ProtectSystem=full\nProtectKernelTunables=yes\nReadWritePaths=/etc/a /sys/b\n"))
# hard to reach otherwise: /var can be a separate mount, and install must not run before it
_dl, _ = si.dep_lines("r", si.parse_unit("[Unit]\nDefaultDependencies=no\n[Service]\nStateDirectory=x\n"), {"mount-fstab"})
check("StateDirectory= waits for mounts", "dep=mount-fstab" in _dl)
_dl, _ = si.dep_lines("r", si.parse_unit("[Unit]\nDefaultDependencies=no\n[Service]\nLogsDirectory=x\n"), {"mount-fstab"})
check("LogsDirectory= waits for mounts", "dep=mount-fstab" in _dl)
_dl, _ = si.dep_lines("r", si.parse_unit("[Unit]\nDefaultDependencies=no\n[Service]\nExecStart=/x\n"), {"mount-fstab"})
check("none of them: DefaultDependencies=no still means no dep", "dep=mount-fstab" not in _dl)
_nv = si.unit_to_svc("r", si.parse_unit("[Service]\nUser=nobody\nStateDirectory=p/q\nExecStart=/bin/r --s=${STATE_DIRECTORY}/x\n"))
check("nested under User=: kept (no symlink hazard in the engine), path reaches the daemon",
      "state_dir=p/q\n" in _nv and "args=--s=/var/lib/p/q/x\n" in _nv and si.WARN_PREFIX not in _nv)
check("slash and specifier duplicates merge", "state_dir=qd\n" in _rtenv("StateDirectory=qd qd/\n")
      and "state_dir=r\n" in _rtenv("StateDirectory=%N r\n"))
_ll = _rtenv("StateDirectory=" + "n" * 520 + "\n")
check("one path over the engine's 200: the unit still imports, warned",
      "exec=/bin/r\n" in _ll and "state_dir=" not in _ll and "dropped StateDirectory=" in _ll)
check("paths merge", "state_dir=zb aa\n" in _rtenv("StateDirectory=zb aa aa\n"))
check("a value the unit sets wins", "env=STATE_DIRECTORY=/mine\n" in _rtenv("StateDirectory=q\nEnvironment=STATE_DIRECTORY=/mine\n"))
_all = _rtenv("RuntimeDirectory=a\nStateDirectory=b\nCacheDirectory=c\nLogsDirectory=d\nConfigurationDirectory=e\n")
check("all five together", all(v in _all for v in ("runtime_dir=a\n", "state_dir=b\n", "cache_dir=c\n", "logs_dir=d\n",
      "env=CONFIGURATION_DIRECTORY=/etc/e\n")))
_full = "".join("ExecStartPre=/bin/p%d\n" % i for i in range(8))
_b = _rtenv(_full + "RuntimeDirectory=rt\nStateDirectory=st\nCacheDirectory=ca\n")
check("a full exec_pre list: every directory still made", "runtime_dir=rt\n" in _b and "state_dir=st\n" in _b
      and "cache_dir=ca\n" in _b and _b.count("exec_pre=") == 8)
_b = _rtenv("".join("ExecStartPre=/bin/p%d\n" % i for i in range(8)) + "ConfigurationDirectory=cf\n")
check("over the exec_pre limit: ConfigurationDirectory= says so", "ConfigurationDirectory= not created" in _b)
_e16 = "".join("Environment=V%d=1\n" % i for i in range(16))
_r16 = _rtenv("RuntimeDirectory=r1\n" + _e16)
check("16 variables already: the engine's variable needs no slot", "env=V15=1\n" in _r16 and "runtime_dir=r1\n" in _r16
      and "RUNTIME_DIRECTORY" not in _r16)

# --- resource directives and Slice= -> per-service cgroup keys ---
def _cg(svc_body, name="cg"):
    return si.unit_to_svc(name, si.parse_unit("[Service]\nExecStart=/bin/c\n" + svc_body))
check("MemoryMax=512M -> mem_limit=512", "mem_limit=512\n" in _cg("MemoryMax=512M\n"))
check("MemoryMax=1.5G -> mem_limit=1536", "mem_limit=1536\n" in _cg("MemoryMax=1.5G\n"))
check("MemoryMax bytes round UP to a MB", "mem_limit=1\n" in _cg("MemoryMax=1000000\n"))
check("legacy MemoryLimit= -> mem_limit", "mem_limit=256\n" in _cg("MemoryLimit=256M\n"))
check("MemoryMax=infinity -> no key", "mem_limit=" not in _cg("MemoryMax=infinity\n"))
check("empty MemoryMax= clears the one before", "mem_limit=" not in _cg("MemoryMax=512M\nMemoryMax=\n"))
_p = _cg("MemoryMax=50%\n")
check("MemoryMax=50% -> warned, no key", "mem_limit=" not in _p and "MemoryMax=50%" in _p and si.WARN_PREFIX in _p)
check("CPUQuota=150% -> cpu_limit=150", "cpu_limit=150\n" in _cg("CPUQuota=150%\n"))
check("CPUQuota=12.5% rounds up", "cpu_limit=13\n" in _cg("CPUQuota=12.5%\n"))
check("CPUWeight=250 -> cpu_weight=250", "cpu_weight=250\n" in _cg("CPUWeight=250\n"))
check("CPUWeight=idle -> cpu_weight=1", "cpu_weight=1\n" in _cg("CPUWeight=idle\n"))
check("TasksMax=64 -> pids_max=64", "pids_max=64\n" in _cg("TasksMax=64\n"))
check("TasksMax=infinity -> no key", "pids_max=" not in _cg("TasksMax=infinity\n"))
_p = _cg("TasksMax=10%\n")
check("TasksMax=10% -> warned, no key", "pids_max=" not in _p and "TasksMax=10%" in _p)
_p = _cg("MemoryHigh=300M\n")
check("MemoryHigh= alone -> warned, no mem_limit", "mem_limit=" not in _p and "MemoryHigh" in _p.split("name=")[0])
check("MemoryMax=8E -> no key (past any machine, overflows the engine)", "mem_limit=" not in _cg("MemoryMax=8E\n"))
check("defaults ask for nothing: no WARN", si.WARN_PREFIX not in _cg("IOWeight=100\nMemoryLow=0\nCPUShares=1024\n"))
check("CPUQuotaPeriodSec= warned", "CPUQuotaPeriodSec" in _cg("CPUQuota=50%\nCPUQuotaPeriodSec=10ms\n"))
check("CPUWeight=idle says it is not cpu.idle", "cpu.idle" in _cg("CPUWeight=idle\n").split("name=")[0])
check("MemoryLow=256M -> mem_low=256", "mem_low=256\n" in _cg("MemoryLow=256M\n"))
check("MemoryMin= -> mem_low, the larger of the two", "mem_low=512\n" in _cg("MemoryLow=128M\nMemoryMin=512M\n"))
check("MemorySwapMax=0 -> swap_max=0", "swap_max=0\n" in _cg("MemorySwapMax=0\n"))
check("MemorySwapMax=1G -> swap_max=1024", "swap_max=1024\n" in _cg("MemorySwapMax=1G\n"))
check("MemorySwapMax=8E -> no key (past the engine's cap)", "swap_max=" not in _cg("MemorySwapMax=8E\n"))
check("MemorySwapMax=infinity -> no key", "swap_max=" not in _cg("MemorySwapMax=infinity\n"))
_p = _cg("MemoryLow=128M\nMemorySwapMax=0\n")
check("mapped protections raise no WARN", si.WARN_PREFIX not in _p)
check("no resource directives -> no cgroup keys", not any(k in _cg("") for k in ("mem_limit", "cpu_limit", "cpu_weight", "pids_max")))

_sroot = tempfile.mkdtemp()
_sd = os.path.join(_sroot, "etc/systemd/system")
os.makedirs(_sd)
def _sl(fname, body):
    with open(os.path.join(_sd, fname), "w") as f:
        f.write(body)
_sl("foo.slice", "[Slice]\nMemoryMax=512M\nCPUWeight=50\n")
_sl("foo-bar.slice", "[Slice]\nMemoryMax=1G\nTasksMax=100\n")
_sl("cups.slice", "[Unit]\nDescription=CUPS\n")
_sl("my\\x2dapp.slice", "[Slice]\nTasksMax=10\n")
_sl("masked.slice", "")
os.makedirs(os.path.join(_sd, "foo-bar.slice.d"))
_sl("foo-bar.slice.d/50-tight.conf", "[Slice]\nCPUQuota=75%\n")
_saved_root = os.environ.get("MIGRATE_ROOT")
os.environ["MIGRATE_ROOT"] = _sroot
try:
    _m = _cg("Slice=foo-bar.slice\nMemoryMax=2G\n")
    check("slice: the tightest cap up the chain wins over the unit's own",
          "mem_limit=512\n" in _m)
    check("slice: its TasksMax= reaches the member", "pids_max=100\n" in _m)
    check("slice: a drop-in on the slice counts", "cpu_limit=75\n" in _m)
    check("slice: nearest CPUWeight= up the chain", "cpu_weight=50\n" in _m)
    check("slice: warns the ceiling is per service now",
          si.WARN_PREFIX in _m and "foo-bar.slice" in _m.split("name=")[0])
    check("slice: the unit's own tighter cap wins", "mem_limit=100\n" in _cg("Slice=foo-bar.slice\nMemoryMax=100M\n"))
    check("slice: the unit's own CPUWeight= wins", "cpu_weight=300\n" in _cg("Slice=foo-bar.slice\nCPUWeight=300\n"))
    _sl("prot.slice", "[Slice]\nMemoryLow=1G\nMemorySwapMax=0\n")
    _c = _cg("Slice=prot.slice\n")
    check("slice: MemoryLow stays with the slice, warned", "mem_low=" not in _c and "MemoryLow" in _c.split("name=")[0])
    check("slice: MemorySwapMax is a ceiling, reaches the member", "swap_max=0\n" in _c)
    _c = _cg("Slice=cups.slice\n")
    check("slice: a limit-less slice is silent", si.WARN_PREFIX not in _c and "pids_max" not in _c)
    check("slice: \\x2d stays one name, not a parent", "pids_max=10\n" in _cg("Slice=my\\x2dapp.slice\n"))
    _c = _cg("Slice=nowhere.slice\n")
    check("slice: missing -> ignored", si.WARN_PREFIX not in _c)
    _w = _m.split("name=")[0]
    check("slice: the WARN names only what applied", "mem_limit=512 (foo.slice)" in _w and "1024" not in _w)
    _w = _cg("Slice=foo-bar.slice\nCPUWeight=300\n").split("name=")[0]
    check("slice: a CPUWeight= the unit overrode isn't in the WARN", "cpu_weight=50" not in _w)
    os.makedirs(os.path.join(_sd, "pre-.slice.d"))
    _sl("pre-.slice.d/10.conf", "[Slice]\nTasksMax=7\n")
    check("slice: prefix drop-in pre-.slice.d, no slice file needed", "pids_max=7\n" in _cg("Slice=pre-x.slice\n"))
    os.makedirs(os.path.join(_sd, "slice.d"))
    _sl("slice.d/10.conf", "[Slice]\nCPUQuota=300%\n")
    check("slice: type-wide slice.d drop-in", "cpu_limit=300\n" in _cg("Slice=pre-x.slice\n"))
    os.remove(os.path.join(_sd, "slice.d/10.conf"))
    try:
        _cg("Slice=masked.slice\n")
        check("slice: masked -> skipped, systemd won't start it", False)
    except si.Skip as e:
        check("slice: masked -> skipped, systemd won't start it", "masked.slice" in str(e))
    _sl("system.slice", "[Slice]\nMemoryMax=64M\n")
    _c = _cg("Slice=system.slice\n")
    check("slice: system.slice ignored", "mem_limit" not in _c and si.WARN_PREFIX not in _c)
    _c = _cg("Slice=../evil.slice\n")
    check("slice: a bad name -> warned, nothing read", "mem_limit" not in _c and "Slice=../evil.slice" in _c)
finally:
    if _saved_root is None:
        os.environ.pop("MIGRATE_ROOT", None)
    else:
        os.environ["MIGRATE_ROOT"] = _saved_root

# --- audit 4.8: .path units -> watch_path= ---
_psvc = si.parse_unit("[Service]\nType=oneshot\nExecStart=/usr/bin/job\n")
_p = si.path_to_svc("job", si.parse_unit("[Path]\nPathExists=/run/x\n"), _psvc)
check("path: PathExists -> watch_path=exists", "watch_path=exists:/run/x\n" in _p and "exec=/usr/bin/job\n" in _p)
check("path: the service's oneshot/no_restart lines are dropped", "oneshot=1" not in _p and "no_restart" not in _p)
_p = si.path_to_svc("job", si.parse_unit(
    "[Path]\nPathExistsGlob=/run/q/*.job\nPathChanged=/etc/a\nPathModified=/etc/b\nDirectoryNotEmpty=/run/d\n"
    "MakeDirectory=yes\nDirectoryMode=0700\nTriggerLimitBurst=4\nTriggerLimitIntervalSec=30 minutes\n"), _psvc)
check("path: each Path*= maps to its kind",
      all(l in _p for l in ("watch_path=exists_glob:/run/q/*.job\n", "watch_path=changed:/etc/a\n",
                            "watch_path=modified:/etc/b\n", "watch_path=dir_not_empty:/run/d\n")))
check("path: MakeDirectory/DirectoryMode", "make_directory=1\n" in _p and "directory_mode=0700\n" in _p)
check("path: TriggerLimit*", "trigger_limit_burst=4\n" in _p and "trigger_limit_interval_sec=1800\n" in _p)
check("path: MakeDirectory=no writes nothing",
      "make_directory" not in si.path_to_svc("job", si.parse_unit("[Path]\nPathExists=/a\nMakeDirectory=no\n"), _psvc))
for _txt, _why in (("[Path]\nPathChanged=/lib/modules/%v/modules.dep\n", "%v"),
                   ("[Path]\nMakeDirectory=yes\n", "no Path"),
                   ("[Path]\nPathExists=relative\n", "absolute"),
                   ("[Path]\n" + "".join("PathChanged=/p%d\n" % i for i in range(9)), "8")):
    try:
        si.path_to_svc("job", si.parse_unit(_txt), _psvc)
        check("path: skipped (%s)" % _why, False)
    except si.Skip as e:
        check("path: skipped (%s)" % _why, _why in str(e))

_saved_p = {k: os.environ.get(k) for k in ("MIGRATE_ROOT", "SCHEMA_SVC_DIR", "SCHEMA_STATE_DIR")}
_pr = tempfile.mkdtemp()
os.environ["MIGRATE_ROOT"] = _pr
os.environ["SCHEMA_STATE_DIR"] = os.path.join(_pr, "state")
os.environ["SCHEMA_SVC_DIR"] = os.path.join(_pr, "svc")
_pu = os.path.join(_pr, "usr/lib/systemd/system")
os.makedirs(_pu); os.makedirs(os.environ["SCHEMA_STATE_DIR"]); os.makedirs(os.environ["SCHEMA_SVC_DIR"])
def _put(fn, body): open(os.path.join(_pu, fn), "w").write(body)
try:
    _put("lvm-import.path", "[Path]\nPathExists=/run/lvm/import\nUnit=lvm-import-run.service\n")
    _put("lvm-import-run.service", "[Service]\nType=oneshot\nExecStart=/usr/sbin/lvm-import\n")
    _st, _det = si.import_one("lvm-import.path")
    check("path: import_one takes a .path with Unit=", _st == "imported" and
          "watch_path=exists:/run/lvm/import\n" in _det[1])
    _put("lonely.path", "[Path]\nPathExists=/run/l\n")
    _st, _det = si.import_one("lonely.path")
    check("path: a missing target service is skipped with a reason",
          _st == "skipped" and "lonely.service not found" in _det[0])
    _put("cupsish.path", "[Path]\nPathExists=/var/cache/c\n")
    _put("cupsish.socket", "[Socket]\nListenStream=/run/cupsish.sock\n")
    _put("cupsish.service", "[Service]\nExecStart=/usr/sbin/cupsish -l\n[Install]\nWantedBy=x\n")
    _st, _det = si.import_one("cupsish.path")
    check("path: a socket-activated target is skipped",
          _st == "skipped" and "cannot combine with socket or timer activation" in _det[0])
    _put("ticky.path", "[Path]\nPathExists=/run/t\n")
    _put("ticky.timer", "[Timer]\nOnCalendar=daily\n")
    _put("ticky.service", "[Service]\nType=oneshot\nExecStart=/usr/bin/ticky\n")
    _st, _det = si.import_one("ticky.path")
    check("path: a timer-started target is skipped",
          _st == "skipped" and "cannot combine with socket or timer activation" in _det[0])
    _put("systemd-ask-password-console.path", "[Path]\nDirectoryNotEmpty=/run/systemd/ask-password\nMakeDirectory=yes\n")
    _put("systemd-ask-password-console.service", "[Service]\nExecStart=/usr/bin/systemd-tty-ask-password-agent\n")
    _st, _det = si.import_one("systemd-ask-password-console.path")
    check("path: ask-password units are skipped", _st == "skipped")
    _put("onlypath.path", "[Path]\nPathExists=/run/op\n")
    _put("onlypath.service", "[Service]\nType=oneshot\nExecStart=/usr/bin/op\n")
    _st, _det = si.import_one("onlypath")
    check("path: a service only a .path starts is not imported as a boot daemon",
          _st == "skipped" and "onlypath.path" in _det[0])
    _put("forky.path", "[Path]\nPathExists=/run/fk\n")
    _put("forky.service", "[Service]\nType=forking\nPIDFile=/run/forky.pid\nExecStart=/usr/sbin/forky\n")
    _st, _det = si.import_one("forky.path")
    check("path: a forking target is skipped", _st == "skipped" and "pid_file" in _det[0])
finally:
    for _k, _v in _saved_p.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v

# --- audit 4.6: seccomp directives are mapped, not warned about ---
def _sc(extra, pfx=""):
    return si.unit_to_svc("a", si.parse_unit("[Service]\nExecStart=%s/usr/bin/a\n%s" % (pfx, extra)))
def _scw(body):
    return [l[len(si.WARN_PREFIX):] for l in body.splitlines() if l.startswith(si.WARN_PREFIX)]
_b = _sc("SystemCallFilter=@system-service\nSystemCallFilter=~@privileged @resources\nSystemCallErrorNumber=EPERM\n"
         "SystemCallArchitectures=native\nRestrictSUIDSGID=yes\nLockPersonality=true\nRestrictRealtime=yes\n"
         "RestrictNamespaces=yes\n")
check("seccomp: SystemCallFilter= lines carried in order",
      "syscall_filter=@system-service\nsyscall_filter=~@privileged @resources\n" in _b)
check("seccomp: error number, arch, siblings", all(l in _b for l in (
      "syscall_error_number=EPERM\n", "syscall_architectures=native\n", "restrict_suid_sgid=1\n",
      "lock_personality=1\n", "restrict_realtime=1\n", "restrict_namespaces=1\n")))
check("seccomp: mapped directives are no longer 'not enforced'", not any(any(k in w for k in (
      "SystemCallFilter", "SystemCallArchitectures", "RestrictSUIDSGID", "LockPersonality", "RestrictRealtime",
      "RestrictNamespaces")) for w in _scw(_b)))
check("seccomp: :ERRNO entries kept", "syscall_filter=@timer:EPERM\n" in _sc("SystemCallFilter=@timer:EPERM\n"))
_b = _sc("SystemCallFilter=@mount\nSystemCallFilter=\nSystemCallFilter=~@clock\n")
check("seccomp: an empty SystemCallFilter= resets", "syscall_filter=~@clock\n" in _b and "@mount" not in _b)
_b = _sc("SystemCallErrorNumber=ECONNRESET\n")
check("seccomp: an errno the engine doesn't know is dropped and said",
      "syscall_error_number" not in _b and any("SystemCallErrorNumber" in w for w in _scw(_b)))
_b = _sc("SystemCallArchitectures=native x86\n")
check("seccomp: other architectures warned", "syscall_architectures" not in _b and any("SystemCallArchitectures" in w for w in _scw(_b)))
_b = _sc("RestrictNamespaces=cgroup ipc\n")
check("seccomp: RestrictNamespaces= lists warned", "restrict_namespaces" not in _b and any("RestrictNamespaces" in w for w in _scw(_b)))
check("seccomp: false values write nothing", all(k not in _sc("RestrictSUIDSGID=no\nLockPersonality=false\nRestrictNamespaces=no\n")
      for k in ("restrict_suid_sgid", "lock_personality", "restrict_namespaces")))
import re as _re
check("seccomp: the importer's group list matches the engine's tables",
      si._SC_GROUPS == set(_re.findall(r'"(@[a-z-]+)"', open(os.path.join(REPO, "include/seccomp_groups.h")).read())))
_b = _sc("SystemCallFilter=~ptrace:EBOGUS mount\n")
check("seccomp: a bad errno on a denylist's first entry is dropped too",
      "syscall_filter=~mount\n" in _b and "EBOGUS" not in _b.split("WARN")[-1].split("\n", 1)[-1])
_b = _sc("SystemCallFilter=@system-service @frobnicate\n")
check("seccomp: a group the engine doesn't know is dropped and said",
      "syscall_filter=@system-service\n" in _b and any("@frobnicate" in w for w in _scw(_b)))
_long = " ".join("sys%03d" % i for i in range(90))
_b = _sc("SystemCallFilter=~" + _long + "\n")
check("seccomp: a long line is split into lines the engine takes",
      all(len(l) <= 511 for l in _b.splitlines()) and _b.count("syscall_filter=~") >= 2
      and all(("sys%03d" % i) in _b for i in range(90)))
check("seccomp: an all-unknown allowlist stays an allowlist", "syscall_filter=@default\n" in _sc("SystemCallFilter=@frobnicate\n"))
check("seccomp: plain lines after an all-unknown denylist are not turned into an allowlist",
      "syscall_filter" not in _sc("SystemCallFilter=~@frobnicate\nSystemCallFilter=@clock\n"))
check("seccomp: ExecStart=+ runs unsandboxed, no filter",
      "syscall_filter" not in _sc("SystemCallFilter=@system-service\nRestrictSUIDSGID=yes\n", "+")
      and "restrict_suid_sgid" not in _sc("RestrictSUIDSGID=yes\n", "+"))

# --out in system mode; a bare-name final ExecStart= is resolved like systemd's
_or = tempfile.mkdtemp()
for k in ("SCHEMA_SVC_DIR", "SCHEMA_STATE_DIR", "SCHEMA_BUS_OVERRIDE_DIR"):
    os.environ.pop(k, None)
os.environ["MIGRATE_ROOT"] = _or
_oul, _olive = os.path.join(_or, "usr/lib/systemd/system"), os.path.join(_or, "etc/schema-init/services")
_obus = os.path.join(_or, "usr/local/share/dbus-1/system-services")
for d in (_oul, _olive, _obus, os.path.join(_or, "usr/bin")):
    os.makedirs(d, exist_ok=True)
put(os.path.join(_or, "usr/bin/touch"), "#!/bin/sh\n", 0o755)
put(os.path.join(_oul, "bare.service"), "[Service]\nType=oneshot\nExecStart=touch /var/lib/x\n")
put(os.path.join(_oul, "gone.service"), "[Service]\nExecStart=nosuchcmd -x\n")
put(os.path.join(_oul, "rel.service"), "[Service]\nExecStart=bin/touch\n")
put(os.path.join(_oul, "mskd.service"), "[Service]\nExecStart=/usr/bin/touch\n")
put(os.path.join(_olive, "mskd.svc.masked"), "")
put(os.path.join(_or, "usr/lib/systemd/system/legacy.service"), "[Service]\nExecStart=/usr/bin/touch\n")
_leg = si.import_one("legacy", force=True)[1][1]
put(os.path.join(_olive, "legacy.svc"), _leg)
put(os.path.join(_obus, "org.x.Live.service"), si.BUS_MARK + "\n[D-BUS Service]\nName=org.x.Live\n")
_od = os.path.join(_or, "preview")
import io, contextlib
with contextlib.redirect_stdout(io.StringIO()):
    _rc = si.main(["-f", "--out", _od, "bare.service", "gone.service", "rel.service", "mskd.service"])
check("--out: system-mode units land in DIR", _rc == 0 and os.path.exists(os.path.join(_od, "bare.svc")))
check("--out: the live services dir is untouched", sorted(os.listdir(_olive)) == ["legacy.svc", "mskd.svc.masked"]
      and open(os.path.join(_olive, "legacy.svc")).read() == _leg)
check("--out: no stamping pass, no stamped flag", not os.path.exists(os.path.join(si.state_dir(), "svc-stamped")))
check("--out: a mask in the live dir still holds", not os.path.exists(os.path.join(_od, "mskd.svc")))
check("--out: nothing redirected after the run", si._out_dir is None and "SCHEMA_SVC_DIR" not in os.environ)
check("a relative ExecStart= path is not made absolute",
      not os.path.exists(os.path.join(_od, "rel.svc")) and os.path.exists(os.path.join(_od, "rel.svc.skipped")))
check("--out: live bus overrides are left alone", os.path.exists(os.path.join(_obus, "org.x.Live.service")))
check("bare-name ExecStart= resolves on the search path",
      "exec=/usr/bin/touch\nargs=/var/lib/x\n" in open(os.path.join(_od, "bare.svc")).read())
check("bare-name ExecStart= not found is skipped, not exec'd as-is",
      not os.path.exists(os.path.join(_od, "gone.svc")) and os.path.exists(os.path.join(_od, "gone.svc.skipped")))
for _a in (["--out", _od], ["--start", "--out", _od, "bare.service"], ["-b", "--out", _od]):
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            si.main(_a)
        _ok = False
    except SystemExit as e:
        _ok = e.code == 2
    check("--out refused: %s" % " ".join(a for a in _a if a != _od), _ok)

def _sl(body, unit=""):
    return si.unit_to_svc("a", si.parse_unit(unit + "[Service]\nExecStart=/bin/a\n" + body))


check("TimeoutStartSec= on Type=notify -> start_timeout_sec=", "start_timeout_sec=120\n" in _sl("Type=notify\nTimeoutStartSec=2min\n"))
check("TimeoutSec= sets start too; the later wins", "start_timeout_sec=7\n" in _sl(
    "Type=notify\nTimeoutStartSec=30\nTimeoutSec=7\n"))
check("TimeoutStartSec=infinity on a oneshot -> start_timeout_sec=0 (no limit)", "start_timeout_sec=0\n" in _sl(
    "Type=oneshot\nTimeoutStartSec=infinity\n"))
check("TimeoutStartSec= unset on forking -> 90 (systemd's DefaultTimeoutStartSec=)",
      "start_timeout_sec=90\n" in _sl("Type=forking\nPIDFile=/run/a.pid\n"))
check("TimeoutStartSec= unset on notify writes nothing: the engine holds it 90 s for READY=1, then promotes",
      all("start_timeout_sec" not in _sl(b) for b in ("Type=notify\n", "Type=notify-reload\n")))
check("TimeoutStartSec= unset on a oneshot -> 0: systemd sets no limit", "start_timeout_sec=0\n" in _sl("Type=oneshot\n"))
check("TimeoutStartSec= unset on simple/exec/dbus writes nothing",
      all("start_timeout_sec" not in _sl(b) for b in ("", "Type=exec\n", "Type=dbus\nBusName=org.a\n")))
check("TimeoutStartSec= on Type=simple writes nothing, says nothing: systemd's start ends at fork",
      "start_timeout_sec" not in _sl("TimeoutStartSec=5\n") and "TimeoutStartSec" not in _sl("TimeoutStartSec=5\n"))
check("TimeoutStartSec= past the worst promotion (dbus 90 s) maps: NetworkManager's 600",
      "start_timeout_sec=600\n" in _sl("Type=dbus\nBusName=org.a\nTimeoutStartSec=600\n"))
check("TimeoutStartSec= under it on Type=dbus is warned", "not enforced on Type=dbus" in _sl(
    "Type=dbus\nBusName=org.a\nTimeoutStartSec=60\n"))
check("TimeoutStartSec= on Type=forking maps at any value: promoted on the pid file's adoption",
      "start_timeout_sec=5\n" in _sl("Type=forking\nPIDFile=/run/a.pid\nTimeoutStartSec=5\n"))
check("no Type= with BusName= is Type=dbus, as systemd", "ready_bus_name=org.a\n" in _sl("BusName=org.a\n")
      and "start_timeout_sec=300\n" in _sl("BusName=org.a\nTimeoutStartSec=300\n"))
_o = _sl("Restart=on-failure\n", "[Unit]\nStartLimitBurst=3\nStartLimitIntervalSec=60\n")
check("StartLimitBurst=N -> max_restarts=N-1 (systemd counts the first start), window warned",
      "max_restarts=2\n" in _o and "window not kept" in _o)
check("StartLimit* in [Service] (old spelling) maps too", "max_restarts=4\n" in _sl("Restart=always\nStartLimitInterval=30\n"))
check("StartLimitIntervalSec=0 is no limit: warned, engine default kept",
      "max_restarts" not in _sl("Restart=always\n", "[Unit]\nStartLimitIntervalSec=0\n")
      and "no limit under systemd" in _sl("Restart=always\n", "[Unit]\nStartLimitIntervalSec=0\n"))
check("StartLimit* with Restart=no: nothing to count, silent",
      "max_restarts" not in _sl("", "[Unit]\nStartLimitBurst=3\n") and "StartLimit" not in _sl("", "[Unit]\nStartLimitBurst=3\n"))
check("StartLimitIntervalSec=infinity is the strictest: the burst holds forever",
      "max_restarts=1\n" in _sl("Restart=always\n", "[Unit]\nStartLimitBurst=2\nStartLimitIntervalSec=infinity\n"))
check("RestartSec= spacing the starts past the window: systemd never hits the limit, nothing written",
      "max_restarts" not in _sl("Restart=always\nRestartSec=30\n", "[Unit]\nStartLimitBurst=3\nStartLimitIntervalSec=10\n")
      and "StartLimit" not in _sl("Restart=always\nRestartSec=30\n", "[Unit]\nStartLimitBurst=3\nStartLimitIntervalSec=10\n"))
check("StartLimitBurst= huge is no limit, not an int overflow in the engine",
      "max_restarts" not in _sl("Restart=always\n", "[Unit]\nStartLimitBurst=99999999999\n"))
check("StartLimitAction= other than none is warned", "StartLimitAction=reboot not enforced" in _sl(
    "Restart=always\n", "[Unit]\nStartLimitAction=reboot\n"))
check("OOMScoreAdjust= -> oom_score_adj=", "oom_score_adj=-900\n" in _sl("OOMScoreAdjust=-900\n"))
check("OOMScoreAdjust= out of range is dropped and said", "oom_score_adj" not in _sl("OOMScoreAdjust=1001\n")
      and "OOMScoreAdjust=1001 out of range" in _sl("OOMScoreAdjust=1001\n"))

# the rest of the silent list, each said out loud or mapped
check("PermissionsStartOnly=yes is + on every ExecStartPre=, ExecStart= keeps User=",
      "exec_pre=+/bin/true\n" in _sl("User=nobody\nPermissionsStartOnly=yes\nExecStartPre=/bin/true\n")
      and "user=nobody\n" in _sl("User=nobody\nPermissionsStartOnly=yes\nExecStartPre=/bin/true\n"))
check("PermissionsStartOnly=yes with ExecReload= as User= is warned, an ExecStartPost= doesn't hide it",
      "PermissionsStartOnly=yes: ExecReload= runs as the service's user" in _sl(
          "User=nobody\nPermissionsStartOnly=yes\nExecStartPost=/bin/true\nExecReload=/bin/true\n"))
check("PermissionsStartOnly=yes as root says nothing", "PermissionsStartOnly" not in _sl(
    "PermissionsStartOnly=yes\nExecReload=/bin/true\n"))
check("Sockets= naming the service's own socket is not warned", "Sockets=" not in _sl("Sockets=a.socket\n").split("ExecStart")[0]
      and si.WARN_PREFIX + "Sockets" not in _sl("Sockets=a.socket\n"))
check("Sockets= naming another socket is warned, every line", si.WARN_PREFIX + "Sockets=b.socket c.socket not passed" in _sl(
    "Sockets=a.socket b.socket\nSockets=c.socket\n"))
check("RequiresMountsFor= with no mount-fstab service to wait for is warned",
      si.WARN_PREFIX + "RequiresMountsFor=" in _sl("", "[Unit]\nRequiresMountsFor=/var/lib\n"))
check("RequiresMountsFor= -> dep=mount-fstab when there is one, not warned",
      "dep=mount-fstab\n" in si.unit_to_svc("a", si.parse_unit("[Unit]\nRequiresMountsFor=/var/lib\n[Service]\nExecStart=/bin/a\n"), known={"mount-fstab"})
      and "RequiresMountsFor" not in si.unit_to_svc("a", si.parse_unit("[Unit]\nRequiresMountsFor=/var/lib\n[Service]\nExecStart=/bin/a\n"), known={"mount-fstab"}))
check("OOMPolicy=stop is what memory.oom.group does: nothing said", "OOMPolicy" not in _sl("OOMPolicy=stop\n"))
check("OOMPolicy=continue is warned", "OOMPolicy=continue not enforced" in _sl("OOMPolicy=continue\n"))
check("Alias= other than dbus-org.* is warned", "Alias=display-manager.service not kept" in _sl(
    "", "[Install]\nAlias=display-manager.service\n"))
check("Alias=dbus-org.* is the dbus dep, not warned", "Alias" not in _sl("", "[Install]\nAlias=dbus-org.a.service\n"))
check("StandardOutput=journal is the service log: nothing said", "StandardOutput" not in _sl("StandardOutput=journal\n"))
check("StandardError=null -> stderr=null", "stderr=null\n" in _sl("StandardError=null\n"))
check("StandardOutput=null -> stdout=null, stderr follows it unwritten", "stdout=null\n" in _sl("StandardOutput=null\n")
      and "stderr=" not in _sl("StandardOutput=null\n"))
check("StandardOutput=null + StandardError=journal keeps stderr in the log", "stderr=log\n" in _sl(
    "StandardOutput=null\nStandardError=journal\n"))
check("StandardOutput=file: -> stdout=file:", "stdout=file:/var/log/dmesg\n" in _sl("StandardOutput=file:/var/log/dmesg\n"))
check("StandardOutput=append:%t/x resolves the specifier", "stdout=append:/run/x\n" in _sl("StandardOutput=append:%t/x\n"))
check("StandardOutput=journal+console is warned, stays the log", si.WARN_PREFIX + "StandardOutput=journal+console not applied" in _sl(
    "StandardOutput=journal+console\n") and "stdout=" not in _sl("StandardOutput=journal+console\n"))
check("StandardOutput=file: relative is warned", si.WARN_PREFIX + "StandardOutput=file:x" in _sl("StandardOutput=file:x\n"))
check("StandardOutput=append: with an unknown specifier warns, the unit still imports",
      si.WARN_PREFIX + "StandardOutput=append:/var/log/%H.log not applied" in _sl("StandardOutput=append:/var/log/%H.log\n"))
check("StandardError= warned under a redirected stdout keeps stderr in the log", "stderr=log\n" in _sl(
    "StandardOutput=null\nStandardError=journal+console\n"))
check("StandardOutput=file: + StandardError=null writes stderr=null alone",
      "stderr=null\n" in _sl("StandardOutput=file:/x\nStandardError=null\n")
      and "stderr=log" not in _sl("StandardOutput=file:/x\nStandardError=null\n"))
check("StandardOutput=File: (any case) maps", "stdout=file:/x\n" in _sl("StandardOutput=File:/x\n"))
check("StandardOutput= path over 128 bytes (UTF-8) is warned", "stdout=" not in _sl("StandardOutput=file:/" + "é" * 70 + "\n"))
check("KeyringMode=shared -> keyring_mode=shared", "keyring_mode=shared\n" in _sl("KeyringMode=shared\n"))
check("KeyringMode=inherit writes nothing", "keyring" not in _sl("KeyringMode=inherit\n"))
check("KeyringMode= unset -> keyring_mode=private (systemd's system default)", "keyring_mode=private\n" in _sl(""))
check("KeyringMode= bad value keeps the default, private", "keyring_mode=private\n" in _sl("KeyringMode=bogus\n"))
si.set_user_mode(si.user_context("/h", 1000, "u", {"XDG_RUNTIME_DIR": "/r"}))
check("user mode: KeyringMode= unset writes nothing (systemd's user manager inherits)", "keyring" not in _sl(""))
check("user mode: KeyringMode=private still maps", "keyring_mode=private\n" in _sl("KeyringMode=private\n"))
si.set_user_mode(None)
check("IgnoreSIGPIPE=no -> ignore_sigpipe=0", "ignore_sigpipe=0\n" in _sl("IgnoreSIGPIPE=no\n")
      and "IgnoreSIGPIPE" not in _sl("IgnoreSIGPIPE=no\n"))
check("RuntimeDirectoryPreserve= with no RuntimeDirectory= says nothing",
      "RuntimeDirectoryPreserve" not in _sl("RuntimeDirectoryPreserve=yes\n"))
check("RuntimeDirectoryPreserve=yes with a RuntimeDirectory= is warned", "RuntimeDirectoryPreserve=yes not enforced" in _sl(
    "RuntimeDirectory=a\nRuntimeDirectoryPreserve=yes\n"))
for _d, _v, _sec in (("Delegate", "yes", "Service"), ("SendSIGKILL", "no", "Service"), ("OnFailure", "x.service", "Unit"), ("SyslogIdentifier", "x", "Service"),
                     ("FailureAction", "reboot", "Unit"), ("RefuseManualStart", "yes", "Unit"), ("BindTo", "x.device", "Unit")):
    _o = _sl(_d + "=" + _v + "\n") if _sec == "Service" else _sl("", "[Unit]\n" + _d + "=" + _v + "\n")
    check("%s=%s is warned" % (_d, _v), si.WARN_PREFIX + _d + "=" in _o)

# --- trust (Charles audit 11-30, #9): units run as root, so only root's count ---
_tr = tempfile.mkdtemp()
os.environ["MIGRATE_ROOT"] = _tr
os.environ["SCHEMA_STATE_DIR"] = os.path.join(_tr, "var/lib/schema-init")
os.environ["SCHEMA_SVC_DIR"] = os.path.join(_tr, "etc/schema-init/services")
_tul, _tet = os.path.join(_tr, "usr/lib/systemd/system"), os.path.join(_tr, "etc/systemd/system")
for d in (_tul, _tet, os.environ["SCHEMA_STATE_DIR"], os.environ["SCHEMA_SVC_DIR"]):
    os.makedirs(d)
_U = "[Service]\nExecStart=/usr/bin/t\n[Install]\nWantedBy=multi-user.target\n"
def tput(path, text=_U, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)
def timport(n):
    return si.import_one(n, force=True)

tput(os.path.join(_tul, "ok.service"))
check("trust: a root-owned 0644 unit imports", timport("ok")[0] == "imported")
tput(os.path.join(_tul, "gw.service"), mode=0o664)
st, det = timport("gw")
check("trust: a group-writable unit is refused, nothing written",
      st == "error" and "writable" in det and not os.path.exists(os.path.join(os.environ["SCHEMA_SVC_DIR"], "gw.svc")))
tput(os.path.join(_tul, "ww.service"), mode=0o646)
check("trust: a world-writable unit is refused", timport("ww")[0] == "error")
_open = os.path.join(_tr, "srv/drop")
tput(os.path.join(_open, "evil.service"))
os.chmod(_open, 0o777)
os.symlink(os.path.join(_open, "evil.service"), os.path.join(_tet, "ev.service"))
check("trust: a link to a unit in a world-writable dir is refused", timport("ev")[0] == "error")
os.symlink(os.path.join(_tul, "ok.service"), os.path.join(_tet, "al.service"))
check("trust: a link to a trusted unit (an alias) imports", timport("al")[0] == "imported")
tput(os.path.join(_tul, "dr.service"))
tput(os.path.join(_tet, "dr.service.d/x.conf"), "[Service]\nUser=nobody\n", mode=0o664)
check("trust: a group-writable drop-in refuses the whole unit", timport("dr")[0] == "error")
tput(os.path.join(_tul, "dd.service"))
tput(os.path.join(_tet, "dd.service.d/x.conf"), "[Service]\nUser=nobody\n")
os.chmod(os.path.join(_tet, "dd.service.d"), 0o777)
check("trust: a drop-in in a world-writable dir refuses the unit", timport("dd")[0] == "error")
os.symlink("/dev/null", os.path.join(_tet, "mk.service"))
os.mkfifo(os.path.join(_tul, "ff.service"), 0o644)
check("trust: a fifo is no unit: reads as masked, never opened", timport("ff")[0] == "skipped" and si.read_unit(os.path.join(_tul, "ff.service")) == "")
os.makedirs(os.path.join(_tr, "srv/adir/x"))
os.symlink(os.path.join(_tr, "srv/adir"), os.path.join(_tet, "dir.service"))
st, det = timport("dir")
check("trust: a link to a directory is refused, not a regular file", st == "error" and "regular" in det)
tput(os.path.join(_tul, "md.service"))
os.makedirs(os.path.join(_tet, "md.service.d"))
os.symlink("/dev/null", os.path.join(_tet, "md.service.d/10-vendor.conf"))
check("trust: a drop-in masked by a /dev/null link is skipped, the unit imports", timport("md")[0] == "imported")
tput(os.path.join(_tul, "so.service"), "[Service]\nExecStart=/usr/bin/so\n[Install]\nWantedBy=multi-user.target\n")
tput(os.path.join(_tul, "so.socket"), "[Socket]\nListenStream=/run/so.sock\n[Install]\nWantedBy=sockets.target\n", mode=0o664)
st, det = timport("so")
check("trust: an untrusted sibling socket refuses its service", st == "error" and "so.socket" in det)
check("trust: a masked unit is still just masked", si.read_unit(os.path.join(_tet, "mk.service")) == "")
tput(os.path.join(_tul, "sw.service"))
tput(os.path.join(_tul, ".sw-new"), "[Service]\nExecStart=/usr/bin/swapped\n")
_real_open = os.open
def _swap_open(path, *a, **k):
    if path == os.path.join(_tul, "sw.service"):
        os.rename(os.path.join(_tul, ".sw-new"), path)
    return _real_open(path, *a, **k)
os.open = _swap_open
try:
    st, det = timport("sw")
finally:
    os.open = _real_open
check("trust: a unit swapped after the walk is refused", st == "error" and "replaced" in det)

# --- units enabled only into sleep or shutdown never become boot services (#729) ---
_nbroot = tempfile.mkdtemp()
os.environ.update(MIGRATE_ROOT=_nbroot, SCHEMA_STATE_DIR=os.path.join(_nbroot, "state"),
                  SCHEMA_SVC_DIR=os.path.join(_nbroot, "svc"))
_nbu = os.path.join(_nbroot, "usr/lib/systemd/system")
os.makedirs(_nbu); os.makedirs(os.environ["SCHEMA_SVC_DIR"])
def nb(name, install, extra=""):
    open(os.path.join(_nbu, name + ".service"), "w").write(
        "[Service]\nType=oneshot\nExecStart=/usr/bin/%s\n%s[Install]\n%s" % (name, extra, install))
def svcp(name): return os.path.join(si.svc_dir(), name + ".svc")
nb("gpu-suspend", "WantedBy=systemd-suspend.service\n")
nb("gpu-resume", "WantedBy=systemd-suspend.service\nWantedBy=systemd-hibernate.service\n")
nb("tv-off", "RequiredBy=poweroff.target\n")
nb("both", "WantedBy=multi-user.target sleep.target\n")
nb("nowant", "Alias=x.service\n")
_u = ["gpu-suspend.service", "gpu-resume.service", "tv-off.service", "both.service", "nowant.service"]
_c = si.drain(units=_u, log=lambda *_: None)
check("sleep/shutdown-only units skipped", _c["skipped"] == 3
      and not any(os.path.exists(svcp(n)) for n in ("gpu-suspend", "gpu-resume", "tv-off")))
check("the note says why", "only at sleep or shutdown" in open(svcp("gpu-suspend") + ".skipped").read())
check("also wanted at boot, or by nothing: imported", os.path.exists(svcp("both")) and os.path.exists(svcp("nowant")))

# started at boot after all: a link systemctl add-wants made, or a boot unit's Wants=
nb("linked", "WantedBy=sleep.target\n"); nb("needed", "WantedBy=sleep.target\n"); nb("sleepy", "WantedBy=sleep.target\n")
_w = os.path.join(_nbroot, "etc/systemd/system/multi-user.target.wants"); os.makedirs(_w)
os.symlink("/usr/lib/systemd/system/linked.service", os.path.join(_w, "linked.service"))
_w = os.path.join(_nbroot, "etc/systemd/system/sleep.target.wants"); os.makedirs(_w)
os.symlink("/usr/lib/systemd/system/sleepy.service", os.path.join(_w, "sleepy.service"))
open(os.path.join(_nbu, "needer.service"), "w").write(
    "[Unit]\nWants=needed.service\n[Service]\nExecStart=/usr/bin/needer\n[Install]\nWantedBy=multi-user.target\n")
si.drain(units=["linked.service", "needer.service", "needed.service", "sleepy.service"], log=lambda *_: None)
check("linked into a boot target, or wanted by a boot unit: imported",
      os.path.exists(svcp("linked")) and os.path.exists(svcp("needed")) and not os.path.exists(svcp("sleepy")))

def nv(name, edit="", stamp=True, exe="/usr/bin/nvidia-sleep.sh"):
    nb(name, "WantedBy=systemd-suspend.service\n")
    body = "name=%s\nexec=%s\nargs=suspend\noneshot=1\n" % (name, exe)
    open(svcp(name), "w").write((si._stamped(body) if stamp else body) + edit)
nv("nv-suspend"); nv("nv-edited", "nice=5\n"); nv("nv-hand", stamp=False); nv("tv-off", exe="/usr/bin/tv")
nv("nv-dropin"); os.mkdir(svcp("nv-dropin") + ".d")
nv("nv-boot"); nb("nv-boot", "WantedBy=multi-user.target\n")
open(svcp("cut"), "w").write(si.SYS_MARK + "00")
si.drain(units=[], dry_run=True, log=lambda *_: None)
check("a dry run retires nothing", os.path.exists(svcp("nv-suspend")))
_ml = []
si.drain(units=[], log=_ml.append)
check("nvidia's sleep hook from an older importer is retired, with a note",
      not os.path.exists(svcp("nv-suspend")) and os.path.exists(svcp("nv-suspend") + ".skipped")
      and sum(l.startswith("retire") for l in _ml) == 1)
check("edited, hand-written, drop-in, boot-enabled, cut-off and other ones stay",
      all(os.path.exists(svcp(n)) for n in ("nv-edited", "nv-hand", "nv-dropin", "nv-boot", "cut", "tv-off")))
# written before the stamp existed: still ours when it regenerates byte for byte
open(os.path.join(_nbu, "nv-old.service"), "w").write(
    "[Service]\nType=oneshot\nExecStart=/usr/bin/nvidia-sleep.sh suspend\n[Install]\nWantedBy=systemd-suspend.service\n")
si._at_any_time = True
_st, _det = si.import_one("nv-old", force=True)
si._at_any_time = False
open(svcp("nv-old"), "w").write(_det[1])
os.remove(os.path.join(si.state_dir(), "svc-stamped"))
si.drain(units=[], log=lambda *_: None)
check("an unstamped one is stamped, then retired", not os.path.exists(svcp("nv-old")))

print("PASS" if all(results) else "FAIL"); sys.exit(0 if all(results) else 1)
