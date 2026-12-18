import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
from unittest.mock import patch

source = Path(__file__).resolve().parents[1] / "distros/fedora-installer/migrate/schema-migrate.py"


def check(name, ok):
    assert ok, name
    print("ok", name)


def load(root):
    os.environ["MIGRATE_ROOT"] = str(root)
    spec = importlib.util.spec_from_file_location("migrate", source)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    m = load(root)
    comm = root / "1/comm"
    comm.parent.mkdir()
    os.environ.pop("SCHEMA_IMAGE_BUILD", None)
    check("requires opt-in", not m.image_context(root))
    os.environ["SCHEMA_IMAGE_BUILD"] = "1"
    check("missing comm", m.image_context(root))
    for name in ("systemd", "schema-init", "init", "bash"):
        comm.write_text(name + "\n")
        check(name, m.image_context(root) == (name == "bash"))


def fixture(root):
    for name in ("usr/bin/schema-init", "usr/bin/schema-ctl", "usr/bin/schema-subreaper",
                 "usr/bin/plasmashell", "usr/lib/systemd/systemd-udevd",
                 "lib/modules/6.18.0/vmlinuz", "etc/systemd/system/multi-user.target.wants/example.service"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    (root / "etc/os-release").write_text("ID=fedora\n")
    (root / "etc/fstab").write_text("UUID=a /home ext4 defaults 0 1\n")
    return load(root)


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    m = fixture(root)
    check("single kernel", m.image_kernel() == "6.18.0")
    profile = m.build_image_profile()
    check("image profile", profile["mounts"] == [] and profile["user"] is None
          and profile["uid"] is None and profile["bootloader"] == "image"
          and "example" in profile["services"]["leftover"])
    debug = root / "lib/modules/6.18.0+debug/vmlinuz"
    debug.parent.mkdir()
    debug.touch()
    for count in (2, 0):
        if count == 0:
            debug.unlink()
            (root / "lib/modules/6.18.0/vmlinuz").unlink()
        try:
            m.image_kernel()
        except m.ImageRefused:
            pass
        else:
            raise AssertionError(count)
    manifest = m.Manifest()
    real_open = open

    def guarded(path, *args, **kwargs):
        assert str(path) != "/proc/modules"
        return real_open(path, *args, **kwargs)

    with patch("builtins.open", guarded):
        m.generate_module_load(manifest, image=True)
    check("empty coldplug", (root / "usr/local/bin/schema-coldplug-modules.sh").read_text()
          == "#!/bin/sh\nexit 0\n")
    services = root / "etc/schema-init/services"
    m.install_runtime_mount_fstab(manifest)
    check("runtime fstab", "exec=/usr/libexec/schema-init/schema-mount-fstab"
          in (services / "mount-fstab.svc").read_text())
    m.deploy_prevent_set(manifest)
    check("desktop ordering", "dep=desktop-groups" in (services / "plasma-autologin.svc").read_text()
          and "dep=livesys" not in (services / "desktop-groups.svc").read_text())
    (services / "livesys.svc").touch()
    m.deploy_prevent_set(manifest)
    check("live ordering", "dep=livesys" in (services / "desktop-groups.svc").read_text())
