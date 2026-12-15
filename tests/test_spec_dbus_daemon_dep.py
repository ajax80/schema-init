#!/usr/bin/env python3
# Both buses run stock dbus-daemon until a broker flip (and after a rollback).
# F45 stopped pulling dbus-daemon in by default (dbus-broker only): an ISO
# install booted with no system bus. -daemons, which every package requires,
# must ask for it.
import os, re, sys
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = open(os.path.join(REPO, "schema-init.spec")).read()

m = re.search(r"^%package daemons\n(.*?)^%description daemons", SPEC, re.S | re.M)
ok = bool(m) and re.search(r"^Requires:\s+/usr/bin/dbus-daemon\s*$", m.group(1), re.M)
print(("  ok  " if ok else "  FAIL ") + "-daemons requires /usr/bin/dbus-daemon")
ok2 = re.search(r"^exec=/usr/bin/dbus-daemon$",
                open(os.path.join(REPO, "distros/fedora-installer/rail/services/dbus.svc")).read(), re.M)
print(("  ok  " if ok2 else "  FAIL ") + "the ISO rail's system bus still execs it (else drop this dep)")
print("PASS" if ok and ok2 else "FAIL"); sys.exit(0 if ok and ok2 else 1)
