#!/usr/bin/env python3
"""migrate-package tests — fake /proc and /usr under DOCTOR_ROOT, a fake rpm on PATH, no root."""
import os, sys, tempfile, importlib.util

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
root = tempfile.mkdtemp()
os.environ["DOCTOR_ROOT"] = root
bindir = os.path.join(root, "bin")
for d in ("bin", "proc/1"):
    os.makedirs(os.path.join(root, d))

spec = importlib.util.spec_from_file_location(
    "schema_doctor", os.path.join(REPO, "scripts", "schema-doctor.py"))
sd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sd)

results = []
def check(n, ok): results.append(ok); print(f"  {'PASS' if ok else 'FAIL'}  {n}")

def pid1(comm):
    with open(os.path.join(root, "proc/1/comm"), "w") as fh:
        fh.write(comm + "\n")

def rpm(*installed):
    p = os.path.join(bindir, "rpm")
    with open(p, "w") as fh:
        fh.write('#!/bin/sh\n[ "$1" = -q ] || exit 9\ncase " %s " in *" $2 "*) exit 0;; esac\nexit 1\n'
                 % " ".join(installed))
    os.chmod(p, 0o755)

c = next(x for x in sd.REGISTRY if x.name == "migrate-package")
os.environ["PATH"] = bindir

pid1("schema-init")
check("clean without rpm (deb, source build)", c.detect() is None)
rpm()
check("clean when schema-init is not from an RPM", c.detect() is None)
rpm("schema-init")
f = c.detect()
check("flags an RPM box without the package", f is not None)
check("gives the install command", f is not None and "sudo dnf install schema-init-migrate" in f.detail)
check("never installs it by itself", f is not None and not f.healable)
pid1("systemd")
check("clean while systemd is PID 1", c.detect() is None)
pid1("schema-init")
status = sd.render_status(sd.run_checks([c], False, set()), "periodic")
check("--status carries the command", "sudo dnf install schema-init-migrate" in status)
os.makedirs(os.path.join(root, "usr/share/schema-init/migrate"))
check("the folder alone does not count", c.detect() is not None)
rpm("schema-init", "schema-init-migrate")
check("clean once the package is there", c.detect() is None)

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
