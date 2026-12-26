#!/usr/bin/env python3
# Rails from before the ISO shipped schema-systemd1.svc (DBox) had no
# org.freedesktop.systemd1, so `dnf5 offline reboot` failed (#694). %posttrans
# adds it once, beside a dbus.svc, when its Python deps import; then runs it.
import os, re, subprocess, sys, tempfile
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = open(os.path.join(REPO, "schema-init.spec")).read()
res = []
def check(name, cond):
    res.append(bool(cond)); print(("  ok  " if cond else "  FAIL ") + name)

check("pristine copy shipped to datadir",
      "install -Dm0644 services/schema-systemd1.svc %{buildroot}%{_datadir}/%{name}/schema-systemd1.svc" in SPEC
      and "%{_datadir}/%{name}/schema-systemd1.svc\n" in SPEC)
check("not an RPM-owned rail file (a deleted copy must stay deleted)",
      "%{_sysconfdir}/schema-init/services/schema-systemd1.svc" not in SPEC)
check("same bytes as the ISO rail copy",
      open(os.path.join(REPO, "services/schema-systemd1.svc"), "rb").read()
      == open(os.path.join(REPO, "distros/fedora-installer/rail/services/schema-systemd1.svc"), "rb").read())

# run the %posttrans block itself against a fake root
i = SPEC.index("# Rails from before the ISO shipped schema-systemd1.svc")
j = SPEC.index("\n%files", i)
block = SPEC[i:j]
def run(setup, pyok=True):
    with tempfile.TemporaryDirectory() as t:
        svcd, st, share = (os.path.join(t, d) for d in ("services", "state", "share"))
        os.makedirs(svcd); os.makedirs(share)
        open(os.path.join(share, "schema-systemd1.svc"), "w").write("name=schema-systemd1\n")
        setup(svcd, st)
        sh = (block.replace("%{_sysconfdir}/schema-init/services", svcd)
                   .replace("%{_sharedstatedir}/schema-init", st)
                   .replace("%{_datadir}/%{name}", share)
                   .replace("%{_bindir}/schema-ctl", "false"))
        if not pyok:
            sh = sh.replace("python3 -c", "false")
        subprocess.run(["sh", "-c", sh], check=True, capture_output=True)
        return (os.path.exists(os.path.join(svcd, "schema-systemd1.svc")),
                os.path.exists(os.path.join(st, "rail-systemd1-added")))
def rail(*names):
    def f(svcd, st):
        for n in names:
            open(os.path.join(svcd, n), "w").write("name=%s\n" % n[:-4])
    return f
def mk(*names, marker=False, other=None):
    def f(svcd, st):
        rail(*names)(svcd, st)
        if marker:
            os.makedirs(st, exist_ok=True); open(os.path.join(st, "rail-systemd1-added"), "w").close()
        if other:
            open(os.path.join(svcd, "mine.svc"), "w").write(other)
    return f

pyok = subprocess.run([sys.executable, "-c", "import dbus, dbus.service; from gi.repository import GLib"],
                      capture_output=True).returncode == 0
if pyok:
    check("old rail with dbus.svc: added, marked", run(mk("sysprep.svc", "dbus.svc")) == (True, True))
check("deleted after being added: stays deleted", run(mk("sysprep.svc", "dbus.svc", marker=True)) == (False, True))
check("no dbus.svc: not added", run(mk("sysprep.svc"))[0] is False)
check("python deps missing: not added", run(mk("sysprep.svc", "dbus.svc"), pyok=False)[0] is False)
check("already runs the shim under another name: not added",
      run(mk("sysprep.svc", "dbus.svc", other="exec=/usr/local/bin/schema-systemd1.py\n"))[0] is False)
# Optiplex, 2026-12-25: migrated by hand, so no sysprep.svc; dnf5 offline reboot failed there
if pyok:
    check("hand-migrated rail (no sysprep.svc): added, marked", run(mk("dbus.svc")) == (True, True))
check("hand-migrated rail that has it: marked", run(mk("dbus.svc", "schema-systemd1.svc")) == (True, True))
check("no rail: untouched", run(mk()) == (False, False))
print("PASS" if all(res) else "FAIL"); sys.exit(0 if all(res) else 1)
