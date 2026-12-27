import io
import sys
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
    link = root / "1/root"
    link.parent.mkdir()
    os.environ["SCHEMA_IMAGE_BUILD"] = "1"
    for target, expected in ((None, True), (root, False), (root.parent, True)):
        if target:
            link.symlink_to(target)
        with patch.dict(os.environ):
            del os.environ["SCHEMA_IMAGE_BUILD"]
            check("requires opt-in", not m.image_context(root, root))
        check(str(target), m.image_context(root, root) == expected)
        link.unlink(missing_ok=True)
    check("missing target", not m.image_context(root, root / "missing"))
    for error in (PermissionError, OSError):
        with patch.object(os, "stat", side_effect=[root.stat(), error]):
            check(error.__name__, not m.image_context(root, root))


def fixture(root):
    for name in ("usr/bin/schema-init", "usr/bin/schema-ctl", "usr/bin/schema-subreaper",
                 "usr/bin/plasmashell", "usr/lib/systemd/systemd-udevd",
                 "lib/modules/6.18.0/vmlinuz", "etc/systemd/system/multi-user.target.wants/example.service"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    (root / "etc/os-release").write_text("ID=fedora\n")
    ks = root / "usr/share/anaconda/interactive-defaults.ks"
    ks.parent.mkdir(parents=True)
    ks.write_text("# defaults\n")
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
    m.install_image_service(manifest, "mount-fstab")
    check("runtime fstab", "exec=/usr/libexec/schema-init/schema-mount-fstab"
          in (services / "mount-fstab.svc").read_text())


def snapshot(root):
    return {p.relative_to(root): p.read_bytes() if p.is_file() else None
            for p in root.rglob("*")}


def run(cmd, **kwargs):
    calls.append(cmd)
    if "--enabled" in cmd and (root / "etc/systemd/system/multi-user.target.wants/livesys.service").exists():
        (root / "etc/schema-init/services/livesys.svc").touch()
    if cmd[-1] == "webui-cockpit-ws":
        (root / "etc/schema-init/services/webui-cockpit-ws.svc").write_text("name=webui-cockpit-ws\n")
    return subprocess.CompletedProcess(cmd, 0, "", "")


def flip(step):
    flips.append(step)
    mid = root / "etc/machine-id"
    if step == "dbus-arm" and mid.exists():
        # the broker smoke test needs a real id, which must not ship
        assert len(mid.read_text().strip()) == 32, mid.read_text()
    assert not (root / m.stage.STAGE_PATH).exists()
    if failure == step:
        return subprocess.CompletedProcess([step], 1)
    if step == "dbus-confirm":
        for rel in ("etc/schema-init/schema-udev.live", "etc/schema-init/dbus-broker",
                    "var/lib/schema-init/dbus.svc.stock", "usr/bin/schema-udev.bak-preflip"):
            if failure != rel:
                (root / rel).touch()
        (root / "var/lib/schema-init/firstboot.state").write_text("done\n")
        (root / "var/lib/schema-init/dbus-flip.state").write_text(
            "armed" if failure == "armed" else "done\n")
    return subprocess.CompletedProcess([step], 0)


for failure in ("dbus-arm", "armed", "usr/bin/schema-udev.bak-preflip", None):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        m = fixture(root)
        calls, flips = [], []
        (root / "etc/systemd/system/multi-user.target.wants/livesys.service").touch()
        (root / "etc/machine-id").write_text("uninitialized\n")
        (root / "usr/lib/systemd/system").mkdir(parents=True, exist_ok=True)
        (root / "usr/lib/systemd/system/webui-cockpit-ws.service").touch()
        before = snapshot(root)
        with patch.dict(os.environ, {"SCHEMA_IMAGE_BUILD": ""}):
            try:
                m.do_image_deploy(run, flip)
            except m.ImageRefused:
                pass
            else:
                raise AssertionError("unguarded image deploy")
        assert before == snapshot(root) and not calls and not flips
        with patch.object(m, "image_context", return_value=True), \
             patch.object(m, "_rpm_owned", return_value=False), \
             patch.object(os, "uname", side_effect=AssertionError), \
             patch.object(m, "_boot_id", side_effect=AssertionError):
            try:
                m.do_image_deploy(run, flip)
            except RuntimeError as exc:
                assert failure and failure in str(exc), exc
                check(failure, m.stage.read_stage(tmp) == m.stage.INSTALLED
                      and not (root / m.stage.STAGE_PATH).exists())
                if failure == "dbus-arm":
                    assert flips == ["arm", "confirm", "dbus-arm"]
                    check("machine-id restored after failed flip",
                          (root / "etc/machine-id").read_text() == "uninitialized\n")
                continue
        assert failure is None
        services = root / "etc/schema-init/services"
        check("text login on tty2", (services / "getty-tty2.svc").exists())
        check("machine-id unit", (services / "machine-id.svc").exists()
              and "dep=machine-id" in (services / "dbus.svc").read_text().splitlines())
        check("desktop ordering", "dep=desktop-groups" in (services / "plasma-autologin.svc").read_text().splitlines())
        for unit in ("desktop-groups", "plasma-autologin"):
            check(unit, "dep=livesys" in (services / (unit + ".svc")).read_text().splitlines())
        tmpf = (services / "tmpfiles.svc").read_text().splitlines()
        check("boot-time tmpfiles", "args=--boot" in tmpf and "args=--exclude-prefix=/run/nologin" in tmpf
              and "args=--exclude-prefix=/etc/resolv.conf" in tmpf
              and {"dep=mount-fstab", "dep=machine-id"} <= set(tmpf))
        check("desktop waits for /tmp/.X11-unix", "dep=tmpfiles" in (services / "plasma-autologin.svc").read_text().splitlines())
        check("flips", flips == ["arm", "confirm", "dbus-arm", "dbus-confirm"])
        check("machine-id left uninitialized", (root / "etc/machine-id").read_text() == "uninitialized\n")
        check("only import", [c[1:] for c in calls] == [[m._import_script(), "--enabled"], [m._import_script(), "webui-cockpit-ws"]])
        check("web UI only on a live boot, only once asked for", (services / "webui-cockpit-ws.svc").read_text().splitlines()[1:]
              == ["condition=kernel_cmdline:rd.live.image", "condition=path_exists:/tmp/webui-cockpit-ws.env"])
        check("stage", m.stage.read_stage(tmp) == m.stage.R3_DONE
              and m.stage.read_extra(tmp)["image"] is True)
        manifest = m.Manifest.load()
        check("image manifest", manifest.image is True and not manifest.grub and not manifest.packages)
        check("boot", (root / m.BOOT_DEFAULT).exists() and (root / m.HOOK_REL).exists())
        units = root / "etc/systemd/system"
        gate = units / "schema-first-account-gate.service"
        link = units / "multi-user.target.wants/schema-first-account-gate.service"
        drops = [units / (u + ".service.d/50-schema-first-account.conf") for u in ("plasma-setup", "display-manager", "selinux-autorelabel")]
        check("stock gate", "stock-gate" in gate.read_text() and link.resolve() == gate.resolve())
        check("single-use passes", "ExecCondition=/usr/bin/rm /run/schema-init/first-account/setup\n" in drops[0].read_text()
              and "schema-first-account stock-dm" in drops[1].read_text())
        check("relabel returns to stock", "ExecStartPre=-/usr/libexec/schema-init/schema-first-account stock-relabel" in drops[2].read_text())
        check("gate in manifest", all("/" + str(p.relative_to(root)) in manifest.files for p in [gate, link] + drops))
        ks = (root / "usr/share/anaconda/interactive-defaults.ks").read_text()
        check("post script", ks == "# defaults\n\n%post\n/usr/libexec/schema-init/schema-image-finish\n%end\n")
        check("no static home mount", not (root / "etc/schema-init/services/mount-home.svc").exists())


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    m = fixture(root)
    calls, flips = [], []
    before = snapshot(root)
    with patch.dict(os.environ, {"SCHEMA_IMAGE_BUILD": ""}), patch.object(sys, "stderr", io.StringIO()) as err:
        check("CLI requires opt-in", m.main(["--image"], run=run) == 2 and "SCHEMA_IMAGE_BUILD" in err.getvalue())
    with patch.object(m, "image_context", return_value=False), patch.object(sys, "stderr", io.StringIO()):
        check("CLI rejects init", m.main(["--image"], run=run) == 2)
    with patch.object(m, "image_context", return_value=True), patch.object(sys, "stderr", io.StringIO()):
        check("real helper requires chroot", m.main(["--image"], run=run) == 2)
        check("no mixed actions", m.main(["--image", "--uninstall"], run=run, flip=flip) == 2)
    check("no refusal writes", before == snapshot(root) and not calls)
    with patch.object(m, "image_context", return_value=True), patch.object(m, "_rpm_owned", return_value=False):
        failure = "dbus-arm"
        log = root / "var/log/schema-init/image-build.log"
        with patch.object(sys, "stderr", io.StringIO()):
            check("CLI failure", m.main(["--image"], run=run, flip=flip) == 1
                  and "dbus-arm" in log.read_text())
        failure = None
        check("CLI deploy", m.main(["--image"], run=run, flip=flip) == 0
              and m.stage.read_stage(tmp) == m.stage.R3_DONE)
        before = snapshot(root)
        calls.clear()
        with patch.object(sys, "stderr", io.StringIO()) as err:
            check("uninstall refused", m.main(["--uninstall"], run=run) == 1
                  and "has no stock boot entry yet" in err.getvalue())
        check("uninstall preserved image", before == snapshot(root) and not calls)
        m.restore_grub({}, run=run)
        check("empty grub state", not calls)
        entry = root / "boot/loader/entries/f-6.18.0.conf"
        entry.parent.mkdir(parents=True)
        entry.write_text("version 6.18.0\n")
        rail = root / "etc/schema-init/services/mount-fstab.svc"
        check("uninstall with fallback", rail.exists() and m.main(["--uninstall"], run=run) == 0
              and not rail.exists() and entry.exists())
        check("no empty saved entry", all("saved_entry=" not in cmd for cmd in calls))

    # An image has no resolv.conf link to record at build time; NetworkManager has
    # written a file there since, and tmpfiles only links it when nothing is there.
    rc = root / "etc/resolv.conf"
    enabled = root / "etc/systemd/system/sysinit.target.wants/systemd-resolved.service"
    enabled.parent.mkdir(parents=True, exist_ok=True)
    stub = "../run/systemd/resolve/stub-resolv.conf"
    nm = "# Generated by NetworkManager\nnameserver 192.0.2.1\n"

    masked = root / "etc/systemd/system/systemd-resolved.service"

    def after(image=True, text=nm, on=True, links=None, mask=False):
        for p in (rc, enabled, masked):
            p.unlink(missing_ok=True)
        if on:
            enabled.symlink_to("/usr/lib/systemd/system/systemd-resolved.service")
        if mask:
            masked.symlink_to("/dev/null")
        if text is not None:
            rc.write_text(text, encoding="latin-1")
        manifest = m.Manifest(image=image)
        manifest.links.update(links or {})
        manifest.save()
        m.uninstall(run=run)
        return os.readlink(rc) if rc.is_symlink() else rc.read_text(encoding="latin-1") if rc.exists() else None

    check("uninstall links resolv.conf to systemd-resolved", after() == stub)
    check("also when it is missing", after(text=None) == stub)
    check("the user's own resolv.conf stays", after(text="nameserver 192.0.2.9\n") == "nameserver 192.0.2.9\n")
    check("systemd-resolved turned off: file stays", after(on=False) == nm)
    check("systemd-resolved masked: file stays", after(mask=True) == nm)
    check("a file that isn't UTF-8 stays", after(text="# caf\xe9\n") == "# caf\xe9\n")
    check("converted install without a recorded link: file stays", after(image=False) == nm)
    for up in (False, True):
        after()
        if up:
            (root / "run/systemd/resolve").mkdir(parents=True)
            (root / "run/systemd/resolve/stub-resolv.conf").touch()
        with patch.object(sys, "stdout", io.StringIO()) as out:
            m.main(["--uninstall"], run=run)
        check("says when DNS is gone until the restart", ("no DNS until" in out.getvalue()) != up)
    check("a recorded link wins", after(links={"/etc/resolv.conf": "elsewhere"}) == "elsewhere")


for release in (44, 45):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        m = fixture(root)
        units = root / "usr/lib/systemd/system"
        units.mkdir()
        wants = root / "etc/systemd/system/multi-user.target.wants"
        fixtures = Path(__file__).parent / f"fixtures/livesys-f{release}"
        for name in ("livesys", "livesys-late", "plasmalogin", "sddm"):
            unit = name + ".service"
            if name.startswith("livesys"):
                (units / unit).write_bytes((fixtures / unit).read_bytes())
            else:
                (units / unit).write_text("[Service]\nExecStart=/usr/bin/" + name + "\n")
            (wants / unit).symlink_to("/usr/lib/systemd/system/" + unit)
        (wants.parent / "display-manager.service").symlink_to("/usr/lib/systemd/system/plasmalogin.service")
        failure = None
        flips = []
        with patch.object(m, "image_context", return_value=True), patch.object(m, "_rpm_owned", return_value=False):
            m.do_image_deploy(flip=flip)
        services = root / "etc/schema-init/services"
        for name in ("livesys", "livesys-late"):
            check(name, "condition=kernel_cmdline:rd.live.image" in (services / (name + ".svc")).read_text())
        for name in ("desktop-groups", "plasma-autologin"):
            lines = (services / (name + ".svc")).read_text().splitlines()
            check(name, "dep=livesys" in lines)
            # livesys-late is Before=display-manager too: the session waits for it
            check(name + " after livesys-late", "dep=livesys-late" in lines)
        for name in ("plasmalogin", "sddm", "display-manager"):
            check(name, not (services / (name + ".svc")).exists())
