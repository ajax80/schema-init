#!/usr/bin/env python3
# Boxes installed before the rail had schema-systemd1.svc (DBox) had no
# org.freedesktop.systemd1, so `dnf5 offline reboot` failed (#694). The core
# package ships it; the ISO rail's copy must match it byte for byte, or every
# ISO install gets an .rpmnew.
import os, sys
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = open(os.path.join(REPO, "schema-init.spec")).read()
ok = [
    "install -Dm0644 services/schema-systemd1.svc %{buildroot}%{_sysconfdir}/schema-init/services/schema-systemd1.svc" in SPEC,
    "%config(noreplace) %{_sysconfdir}/schema-init/services/schema-systemd1.svc" in SPEC,
    open(os.path.join(REPO, "services/schema-systemd1.svc"), "rb").read()
    == open(os.path.join(REPO, "distros/fedora-installer/rail/services/schema-systemd1.svc"), "rb").read(),
]
for name, r in zip(("installed", "%config(noreplace) in %files", "same bytes as the ISO rail copy"), ok):
    print(("  ok  " if r else "  FAIL ") + name)
print("PASS" if all(ok) else "FAIL"); sys.exit(0 if all(ok) else 1)
