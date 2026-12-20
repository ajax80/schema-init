#!/usr/bin/env python3
"""sshd follows the box: off where Fedora left it off, saved as .svc.disabled."""
import os, re, subprocess, sys, tempfile, importlib.util
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MOD = os.path.join(REPO, "distros/fedora-installer/migrate/schema-migrate.py")
SVC = "etc/schema-init/services/sshd.svc"
WANTS = "etc/systemd/system/multi-user.target.wants/sshd.service"
SOCK = "etc/systemd/system/sockets.target.wants/sshd.socket"
results = []
def check(n, ok): results.append(ok); print(f"  {'PASS' if ok else 'FAIL'}  {n}")

def touch(root, rel, text=""):
    p = os.path.join(root, rel); os.makedirs(os.path.dirname(p), exist_ok=True)
    open(p, "w").write(text)

def link(root, rel):
    p = os.path.join(root, rel); os.makedirs(os.path.dirname(p), exist_ok=True)
    os.symlink("/usr/lib/systemd/system/" + os.path.basename(rel), p)  # dangles in a test root

def deploy(setup):
    root = tempfile.mkdtemp(); os.environ["MIGRATE_ROOT"] = root; os.environ["MIGRATE_REPO"] = REPO
    setup(root)
    spec = importlib.util.spec_from_file_location("schema_migrate", MOD)
    sm = importlib.util.module_from_spec(spec); spec.loader.exec_module(sm)
    m = sm.Manifest(); sm.deploy_prevent_set(m)
    return root, sm, m, os.path.exists(os.path.join(root, SVC)), os.path.exists(os.path.join(root, SVC + ".disabled"))

root, sm, m, on, off = deploy(lambda r: None)
check("stock left sshd off: not live, saved as .disabled", not on and off)
check("the other services are live", os.path.exists(os.path.join(root, "etc/schema-init/services/network-manager.svc")))
# the owner enables it later (systemctl enable renames it back); uninstall still takes it
os.rename(os.path.join(root, SVC + ".disabled"), os.path.join(root, SVC))
m.save()
sm.uninstall(run=lambda *a, **k: type("R", (), {"returncode": 0, "stdout": ""})())
check("uninstall removes it after a later enable", not os.path.exists(os.path.join(root, SVC)))

_, _, _, on, off = deploy(lambda r: link(r, WANTS))
check("sshd.service enabled: live", on and not off)
_, _, _, on, off = deploy(lambda r: link(r, SOCK))
check("sshd.socket enabled: live", on and not off)
def mask(r, unit):
    link(r, WANTS); link(r, SOCK)
    os.symlink("/dev/null", os.path.join(r, "etc/systemd/system", unit))
_, _, _, on, off = deploy(lambda r: mask(r, "sshd.service"))
check("sshd.service masked over stale enable links: off", not on and off)
_, _, _, on, off = deploy(lambda r: touch(r, SVC, "name=sshd\n"))
check("already running under schema-init: a re-run keeps it", on and not off)
_, _, _, on, off = deploy(lambda r: (link(r, WANTS), touch(r, SVC + ".disabled", "name=sshd\n")))
check("turned off under schema-init: a re-run leaves it off", not on and off)

def mask_socket(r):
    link(r, SOCK); os.symlink("/dev/null", os.path.join(r, "etc/systemd/system/sshd.socket"))
_, _, _, on, off = deploy(mask_socket)
check("sshd.socket masked over its stale link: off", not on and off)
_, _, _, on, off = deploy(lambda r: (mask_socket(r), link(r, WANTS)))
check("only the socket masked, sshd.service enabled: live", on and not off)

# the whole deploy: the bulk import that follows must not bring it back
def unit(r):
    touch(r, "usr/lib/systemd/system/sshd.service",
          "[Service]\nExecStart=/usr/bin/sshd -D\n[Install]\nWantedBy=multi-user.target\n")
    touch(r, "usr/bin/sshd"); os.chmod(os.path.join(r, "usr/bin/sshd"), 0o755)
    link(r, WANTS)
def live(r): return os.path.exists(os.path.join(r, SVC))
root, sm, m, on, off = deploy(lambda r: (unit(r), touch(r, SVC + ".disabled", "name=sshd\n")))
sm.import_enabled_units(m, run=subprocess.run)
check("turned off: the enabled-unit import leaves it off", not live(root))
IMP = os.path.join(REPO, "distros/fedora-installer/migrate/schema-import.py")
subprocess.run([sys.executable, IMP, "sshd.service"], env=dict(os.environ, MIGRATE_ROOT=root), capture_output=True)
check("naming the unit still imports it", live(root))

# the installer ISO's %post makes the same choice
ks = open(os.path.join(REPO, "distros/fedora-installer/schema.ks")).read()
hit = re.search(r"^# sshd stays off.*?^fi$", ks, re.M | re.S)
check("schema.ks has the sshd step", bool(hit))
for name, rel, want in (("off", None, False), ("on", WANTS, True), ("socket", SOCK, True)):
    r = tempfile.mkdtemp(); touch(r, SVC)
    if rel: link(r, rel)
    if hit: subprocess.run(["sh", "-ec", hit.group(0).replace("/etc/", r + "/etc/")], check=True)
    check("schema.ks, stock " + name, os.path.exists(os.path.join(r, SVC)) == want
          and os.path.exists(os.path.join(r, SVC + ".disabled")) == (not want))

print(f"{sum(results)}/{len(results)} passed"); sys.exit(0 if all(results) else 1)
