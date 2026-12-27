#!/usr/bin/env python3
# schema-rail show/splash through the real kernel-install hook, on a temp /boot.
import os, subprocess, sys, tempfile
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK = os.path.join(REPO, "distros/shared/kernel-install/99-schema-init.install")
T = tempfile.mkdtemp()
ENT, CONF = os.path.join(T, "boot/loader/entries"), os.path.join(T, "etc")
os.makedirs(ENT); os.makedirs(os.path.join(CONF, "kernel-cmdline.d"))
res = []
def check(name, cond):
    res.append(bool(cond)); print(("  ok  " if cond else "  FAIL ") + name)
def put(p, s):
    with open(p, "w") as f: f.write(s)
def opts(name):
    return [l for l in open(os.path.join(ENT, name + ".conf")) if l.startswith("options ")][0].strip()
def entry(name, ver, o):
    put(os.path.join(ENT, name + ".conf"), "title F\nversion %s\nlinux /vmlinuz-%s\noptions %s\n" % (ver, ver, o))
env = dict(os.environ, SCHEMA_INIT_CONF_ROOT=CONF, SCHEMA_INIT_KI_HOOK=HOOK, KERNEL_INSTALL_BOOT_ROOT=T + "/boot",
           KERNEL_INSTALL_ENTRY_TOKEN="tok", SCHEMA_INIT_BIN="/usr/bin/schema-init", SCHEMA_INIT_NO_DEFAULT="1",
           SCHEMA_INIT_STATE_DIR=T, SCHEMA_INIT_PROC_CMDLINE="/dev/null", SCHEMA_INIT_SYSFS=T)
def rail(*a):
    return subprocess.run(["sh", os.path.join(REPO, "scripts/schema-rail"), *a], env=env, capture_output=True, text=True)
os.makedirs(T + "/bin")
put(T + "/bin/grub2-editenv", '#!/bin/sh\n[ "$2" != list ] || echo "saved_entry=$(cat %s/saved)"\n' % T)
os.chmod(T + "/bin/grub2-editenv", 0o755)
env["PATH"] = T + "/bin:" + env["PATH"]
put(T + "/saved", "schema-7.1.1")
def hook(*a):
    subprocess.run(["sh", HOOK, *a], env=env, check=True, capture_output=True)

STOCK = "root=UUID=abc ro rootflags=subvol=root rhgb quiet $tuned_params"
entry("tok-7.1.1", "7.1.1", STOCK)
entry("schema-snap-x", "7.1.1", "root=UUID=abc ro rootflags=subvol=snap-x rhgb quiet init=/usr/bin/schema-init")
r = rail("show")
check("not opted in: refused, nothing set", r.returncode == 1 and not os.path.exists(CONF + "/no-splash"))
put(CONF + "/boot-default", ""); put(CONF + "/kernel-cmdline.d/r.conf", "modprobe.blacklist=radeon\n")
hook("add", "7.1.1")
before, snap = opts("schema-7.1.1"), opts("schema-snap-x")
check("splash kept by default", " rhgb quiet " in before)

check("show", rail("show").returncode == 0 and opts("schema-7.1.1") ==
      "options root=UUID=abc ro rootflags=subvol=root loglevel=4 $tuned_params init=/usr/bin/schema-init modprobe.blacklist=radeon")
check("stock and snapshot entries untouched", opts("tok-7.1.1") == "options " + STOCK and opts("schema-snap-x") == snap)
check("status says rail", "shows the rail" in rail().stdout)
entry("tok-7.2.0", "7.2.0", STOCK); hook("add", "7.2.0")
check("a later kernel follows", "rhgb" not in opts("schema-7.2.0") and "init=/usr/bin/schema-init" in opts("schema-7.2.0"))
check("splash: exactly as before", rail("splash").returncode == 0 and opts("schema-7.1.1") == before)
check("whole words only", "schema.quiet=1" in (entry("tok-7.3.0", "7.3.0", "ro schema.quiet=1 splash"), hook("add", "7.3.0"),
      rail("show"), opts("schema-7.3.0"))[-1] and "splash" not in opts("schema-7.3.0"))
entry("schema-ssd-7.1.1", "7.1.1", "ro rhgb quiet init=/usr/bin/schema-init"); put(T + "/saved", "schema-ssd-7.1.1")
r = rail("show")
check("a hand-made default is named, not promised", r.returncode == 1 and "schema-ssd-7.1.1.conf" in r.stderr and "next boot" not in r.stdout)
check("bad word: usage", rail("nope").returncode == 64)
print("PASS" if all(res) else "FAIL"); sys.exit(0 if all(res) else 1)
