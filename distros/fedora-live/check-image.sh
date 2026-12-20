#!/bin/bash
set -eu
# -I: root runs this from inside the cloned kiwi repo; no imports from there
python3 -I - "${1:?missing image root}" <<'PY'
import json
from pathlib import Path
import sys

root = Path(sys.argv[1])


def there(path):   # not exists(): that reads "permission denied" as absent
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


services = root / "etc/schema-init/services"
state = root / "var/lib/schema-init"
if sum(p.is_file() for p in services.glob("*.svc")) < 20:
    sys.exit(f"{services}: fewer than 20 services")
stage = json.loads((state / "wizard-stage.json").read_text())
if stage.get("stage") != "R3_DONE" or stage.get("image") is not True:
    sys.exit("wizard-stage.json requires R3_DONE and image=true")
for name in ("etc/schema-init/boot-default", "usr/lib/kernel/install.d/99-schema-init.install"):
    if not (root / name).is_file():
        sys.exit("missing " + name)
for name in ("firstboot.state", "dbus-flip.state"):
    if (state / name).read_text().strip() != "done":
        sys.exit(name + " is incomplete")
if "condition=kernel_cmdline:rd.live.image" not in (services / "livesys.svc").read_text().splitlines():
    sys.exit("missing livesys.svc kernel_cmdline condition")
import re
mid = root / "etc/machine-id"
if there(mid) and re.fullmatch(r"[0-9a-f]{32}", mid.read_text().strip()):
    sys.exit("etc/machine-id is baked in: every boot and install would share it")
svc = services / "machine-id.svc"
if not svc.is_file() or "dep=machine-id" not in (services / "dbus.svc").read_text().splitlines():
    sys.exit("dbus does not wait for machine-id.svc")
for name in ("boot/schema-init/first-account", "var/lib/schema-init/first-account"):
    if there(root / name):
        sys.exit(name + ": the image carries a first-account ticket")
if not (services / "tmpfiles.svc").is_file() or "dep=tmpfiles" not in (services / "plasma-autologin.svc").read_text().splitlines():
    sys.exit("the desktop does not wait for tmpfiles.svc: no /tmp/.X11-unix, no X11 apps, no installer window")
if there(root / "usr/lib/systemd/system/webui-cockpit-ws.service") and not (services / "webui-cockpit-ws.svc").is_file():
    sys.exit("missing webui-cockpit-ws.svc: the installer would never open")
if "args=--exclude-prefix=/etc/resolv.conf" not in (services / "tmpfiles.svc").read_text().splitlines():
    sys.exit("tmpfiles.svc would link resolv.conf to systemd-resolved: no DNS")
units = root / "etc/systemd/system"
for name in ("schema-first-account-gate.service", "plasma-setup.service.d/50-schema-first-account.conf",
             "display-manager.service.d/50-schema-first-account.conf",
             "selinux-autorelabel.service.d/50-schema-first-account.conf"):
    if not (units / name).is_file():
        sys.exit("missing " + name)
if not (units / "multi-user.target.wants/schema-first-account-gate.service").is_symlink():
    sys.exit("schema-first-account-gate.service is not enabled")
for name in ("schema-first-account", "schema-image-finish"):
    if not (root / "usr/libexec/schema-init" / name).is_file():
        sys.exit("missing " + name)
ks = root / "usr/share/anaconda/interactive-defaults.ks"
if not ks.is_file() or "/usr/libexec/schema-init/schema-image-finish" not in ks.read_text().splitlines():
    sys.exit("interactive-defaults.ks does not run schema-image-finish")
env = root / "boot/grub2/grubenv"
if there(env) and b"\nblsdir=" in env.read_bytes():
    sys.exit("grubenv carries blsdir, a path on the build machine: an installed system's GRUB would be empty")
# disabled, not missing: `systemctl enable sshd` needs the file to rename back
if there(services / "sshd.svc") or not (services / "sshd.svc.disabled").is_file():
    sys.exit("sshd must ship as sshd.svc.disabled: the installed system would accept logins")
for name in ("sddm.svc", "plasmalogin.svc", "display-manager.svc"):
    if there(services / name):
        sys.exit("unexpected " + name)
PY
