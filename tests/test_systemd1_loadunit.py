#!/usr/bin/env python3
# dnf5 offline reboot: LoadUnit("system-update.target"), then requires that
# unit's Wants to hold dnf5-offline-transaction.service (#694). systemd's
# LoadUnit answers for any unit name; a not-found unit still gets a path.
import importlib.util
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("systemd1", os.path.join(HERE, "..", "scripts", "schema-systemd1.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

results = []
def check(name, cond):
    results.append(bool(cond)); print(("  ok  " if cond else "  FAIL ") + name)

with tempfile.TemporaryDirectory() as t:
    etc, usr = os.path.join(t, "etc"), os.path.join(t, "usr")
    os.makedirs(os.path.join(usr, "system-update.target.wants"))
    os.makedirs(os.path.join(etc, "system-update.target.wants"))
    os.symlink("../dnf5-offline-transaction.service",
               os.path.join(usr, "system-update.target.wants", "dnf5-offline-transaction.service"))
    os.symlink("../packagekit-offline-update.service",
               os.path.join(etc, "system-update.target.wants", "packagekit-offline-update.service"))
    os.symlink("../dnf5-offline-transaction.service",
               os.path.join(etc, "system-update.target.wants", "dnf5-offline-transaction.service"))
    dirs = [etc, usr]

    w = m.unit_wants("system-update.target", dirs)
    check("Wants read from every .wants dir, no duplicates",
          w == ["dnf5-offline-transaction.service", "packagekit-offline-update.service"])
    check("no .wants dir: empty", m.unit_wants("graphical.target", dirs) == [])

    # a decoded fallback path is caller-chosen: it must not walk out of the
    # unit dirs and list some other directory as root
    os.makedirs(os.path.join(t, "secret.wants"))
    open(os.path.join(t, "secret.wants", "leak"), "w").close()
    for bad in ("../secret", "../../" + os.path.basename(t) + "/secret", "/" + t.strip("/") + "/secret",
                "..", ".hidden", "a\0b"):
        check("refuses %r" % bad, m.unit_wants(bad, dirs) == [])

    os.environ["SCHEMA_UNIT_DIRS"] = ":".join(dirs)
    fb = object.__new__(m.UnknownUnitFallback)
    p = fb._props("/org/freedesktop/systemd1/unit/" + m.escape_unit_name("system-update.target"))
    check("fallback unit reports Wants", "dnf5-offline-transaction.service" in list(p["Wants"]))

# systemd's bus_label_escape: every byte outside [A-Za-z0-9] is _XX, '_' too
check("escape matches systemd", m.escape_unit_name("getty@tty1.service") == "getty_40tty1_2eservice"
      and m.escape_unit_name("foo_bar.target") == "foo_5fbar_2etarget" and m.escape_unit_name("") == "_")
for n in ("a_2db.target", "getty@tty1.service", "foo_bar.target", "x\\y:z+w.service", "dbus-:1.2-org.x"):
    check("round-trips " + n, m.unescape_unit_name(m.escape_unit_name(n)) == n)
import dbus
for n in ("getty@tty1.service", "", "a:b+c\\d.service"):
    check("valid object path for %r" % n, dbus.ObjectPath(m.unit_object_path(n)) is not None)

# a managed unit reports Wants too
src = open(os.path.join(HERE, "..", "scripts", "schema-systemd1.py")).read()
i = src.index("def _unit_props(self):")
check("managed units report Wants", "'Wants'" in src[i:src.index("\n    def ", i + 10)])

path = m.unit_object_path("system-update.target")
check("LoadUnit path for an unmanaged unit is the systemd one",
      path == "/org/freedesktop/systemd1/unit/system_2dupdate_2etarget")

print("PASS" if all(results) else "FAIL")
sys.exit(0 if all(results) else 1)
