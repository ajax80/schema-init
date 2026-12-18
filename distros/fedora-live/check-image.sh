#!/bin/bash
set -eu
python3 - "${1:?missing image root}" <<'PY'
import json
from pathlib import Path
import sys

root = Path(sys.argv[1])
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
for name in ("sddm.svc", "plasmalogin.svc", "display-manager.svc"):
    if (services / name).exists():
        sys.exit("unexpected " + name)
PY
