#!/usr/bin/env python3
# Migrated rails had no text login (DBox, Eli and Optiplex, 2026-12-26). The
# migrate %posttrans adds the tty2 one, once; this runs that block.
import os, subprocess, sys, tempfile
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = open(os.path.join(REPO, "schema-init.spec")).read()
i = SPEC.index("# A migrated rail had no text login at all")
block = SPEC[i:SPEC.index("# network-manager.svc had no stop_timeout_sec", i)]
assert SPEC.rindex("%posttrans migrate", 0, i) > SPEC.rindex("%posttrans daemons", 0, i)
res = []
def check(name, cond):
    res.append(bool(cond)); print(("  ok  " if cond else "  FAIL ") + name)

def run(files, marker=False):
    with tempfile.TemporaryDirectory() as t:
        svcd, st = os.path.join(t, "services"), os.path.join(t, "state")
        os.makedirs(svcd)
        for n, body in files.items():
            open(os.path.join(svcd, n), "w").write(body)
        if marker:
            os.makedirs(st); open(os.path.join(st, "rail-getty-added"), "w").close()
        sh = 'svcd=%s; st=%s\n' % (svcd, st) + (
            block.replace("%{_datadir}/%{name}/migrate", REPO).replace("%{_bindir}/schema-ctl", "false"))
        assert "%{" not in sh, sh
        subprocess.run(["sh", "-ec", sh], check=True, capture_output=True)
        return (os.path.exists(os.path.join(svcd, "getty-tty2.svc")),
                os.path.exists(os.path.join(st, "rail-getty-added")))

D = {"dbus.svc": "name=dbus\n"}
check("migrated rail: added, marked", run(D) == (True, True))
check("deleted after being added: stays deleted", run(D, marker=True) == (False, True))
check("a getty under another name: marked, not added",
      run(dict(D, **{"mine.svc": "name=mine\nexec=/sbin/agetty\nargs=tty3\n"})) == (False, True))
check("already has it: kept, marked", run(dict(D, **{"getty-tty2.svc": "exec=/sbin/agetty\n"})) == (True, True))
check("no rail: untouched", run({}) == (False, False))
print("PASS" if all(res) else "FAIL"); sys.exit(0 if all(res) else 1)
