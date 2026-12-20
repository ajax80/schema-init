import contextlib
import io
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch


class Account(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.main = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/schema-first-account"))["main"]
        self.g = self.main.__globals__
        self.filesystem = self.g["filesystem"]
        self.g.update(ROOT=self.root, OWNER=os.getuid(), filesystem=lambda: "uuid", kernel=lambda: "6.1")
        self.boot = self.root / "boot/schema-init/first-account"
        self.tie = self.root / "var/lib/schema-init/first-account"
        self.run = self.root / "run/schema-init/first-account"
        self.write("etc/passwd", "root:x:0:0::/root:/bin/bash\n")
        self.write("proc/cmdline", "quiet")
        self.write("proc/sys/kernel/random/boot_id", "boot1")
        self.write("boot/loader/entries/fedora-6.1.conf", "version 6.1\noptions root=UUID=uuid\n")

    def write(self, name, text=""):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def call(self, action, ok=True):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            rc = self.main(action)
        self.assertEqual(rc == 0, ok, (action, err.getvalue()))
        self.assertNotIn("secret", err.getvalue())
        return out.getvalue().strip()

    def success(self):
        self.write("etc/plasma-setup-done")
        self.write("etc/passwd", "alice:x:1000:1000::/home/alice:/bin/bash\n")
        self.write("etc/shadow", "alice:secret:1::::::\n")
        self.write("etc/shells", "/bin/bash\n")
        self.write("etc/group", "wheel:x:10:alice\n")
        self.write("bin/bash").chmod(0o755)
        (self.root / "home/alice").mkdir(parents=True)

    def test_claim(self):
        self.assertEqual(self.call("claim"), "normal")
        self.call("issue")
        self.call("issue", False)
        self.assertEqual(self.call("claim"), "setup")
        self.call("claim", False)
        self.call("recover", False)
        self.success()
        self.call("verify")
        self.assertFalse(self.boot.exists() or self.tie.exists())
        self.assertEqual(self.call("claim"), "normal")

    def test_stock(self):
        self.call("issue")
        self.call("stock-gate")
        (self.run / "setup").unlink()
        conf = self.write("etc/sddm.conf.d/99-plasma-setup.conf")
        self.call("stock-dm")
        self.assertTrue(conf.exists())
        self.call("stock-dm")
        self.assertFalse(conf.exists())
        self.call("stock-gate")
        self.assertFalse((self.run / "setup").exists())
        self.call("claim", False)


    def reboot(self):
        for p in self.run.iterdir():
            p.unlink()
        self.write("proc/sys/kernel/random/boot_id", "boot2")

    def ready(self):
        self.call("issue")
        self.call("claim")
        self.reboot()
        self.assertEqual(self.call("claim"), "interrupted")
        with patch.dict(self.g, command=unittest.mock.Mock(side_effect=["", "", "next_entry=fedora-6.1"])):
            self.assertEqual(self.call("recover"), "reboot")

    def test_recovery(self):
        self.ready()
        self.call("claim", False)
        self.call("recover", False)
        self.call("stock-gate")
        self.assertEqual(self.call("status"), "stock-used")
        self.assertTrue((self.run / "setup").exists())
        self.call("stock-gate")
        self.assertFalse((self.run / "setup").exists() or (self.run / "login").exists())
        self.success()
        self.call("stock-gate")
        self.assertEqual(self.call("status"), "normal")

    def test_relabel(self):
        # The stock boot relabels and reboots before the gate: it must come back to
        # stock, without spending the ticket, and only while setup is still owed.
        self.call("stock-relabel")
        self.call("issue")
        for state in self.g["STATES"]:
            record = self.g["json"].loads(self.boot.read_text())
            self.g["write"](self.boot, nonce=record["nonce"], state=state)
            before = self.boot.read_bytes()
            with patch.dict(self.g, select_stock=unittest.mock.Mock()) as g:
                self.assertEqual(self.call("stock-relabel"), "")
                self.assertEqual(g["select_stock"].called, state == "stock-ready")
            if state != "stock-ready":
                self.assertEqual(self.boot.read_bytes(), before)
            self.assertEqual(self.call("status"), state)
            self.assertFalse((self.run / "setup").exists() or (self.run / "login").exists())

    def test_relabel_is_bounded(self):
        # /.autorelabel that will not go away must not reboot the machine forever.
        # More than one, because the power can fail during the relabel too.
        self.ready()
        order = []
        grub = unittest.mock.Mock(side_effect=lambda: order.append(self.g["json"].loads(self.boot.read_text())["relabels"]))
        with patch.dict(self.g, select_stock=grub):
            for _ in range(3):
                self.call("stock-relabel")
            for _ in range(3):
                self.call("stock-relabel", False)
        self.assertEqual(order, [1, 2, 3])
        self.call("stock-gate")
        self.assertTrue((self.run / "setup").exists())

    def test_grub(self):
        self.call("issue")
        self.call("claim")
        self.reboot()
        for replies in (["next_entry=other"], ["", "", ""], ["", OSError()]):
            with patch.dict(self.g, command=unittest.mock.Mock(side_effect=replies)):
                self.call("recover", False)
            self.assertEqual(self.call("status"), "claimed")

    def test_refusals(self):
        self.call("issue")
        for name, text in (("etc/schema-init/user.conf", "SCHEMA_USER=alice"),
                           ("proc/cmdline", "quiet rd.live.image=1"), ("etc/plasma-setup-done", ""),
                           ("etc/passwd", "bob:x:64999:1000::/home/bob:/bin/bash"),
                           ("etc/passwd", "garbage")):
            p = self.root / name
            old = p.read_text() if p.exists() else None
            self.write(name, text)
            self.call("claim", False)
            self.call("stock-gate")
            self.assertEqual(self.call("status"), "issued")
            if old is None:
                p.unlink()
            else:
                p.write_text(old)
        with patch.dict(self.g, filesystem=lambda: "other"):
            self.call("claim", False)
        original = self.boot.read_text()
        self.g["write"](self.boot, state="issued", nonce="bad")
        self.call("claim", False)
        self.boot.write_text(original)
        self.boot.chmod(0o644)
        self.call("claim", False)
        self.boot.unlink()
        self.boot.symlink_to(self.tie)
        self.call("claim", False)
        self.boot.unlink()
        self.call("claim", False)
        self.call("stock-gate")
        self.assertFalse((self.run / "setup").exists())

    def test_second_account_before_reboot(self):
        self.call("issue")
        self.call("stock-gate")
        self.success()
        with (self.root / "etc/passwd").open("a") as f:
            f.write("bob:x:1001:1001::/home/bob:/bin/bash\n")
        self.reboot()
        self.assertEqual(self.call("claim"), "normal")
        self.assertFalse(self.boot.exists() or self.tie.exists())

    def test_invalid_account(self):
        self.call("issue")
        self.call("claim")
        self.success()
        for name, text in (("shadow", "alice:!secret:1::::::"), ("shadow", "alice::1::::::"),
                           ("group", "wheel:x:10:"), ("shells", "/bin/sh"),
                           ("passwd", "alice:x:1000:1000::/missing:/bin/bash"),
                           ("passwd", "b:x:1001:1::/:/bin/bash\nalice:x:1000:1000::/home/alice:/bin/bash")):
            p = self.root / "etc" / name
            old = p.read_text()
            p.write_text(text)
            self.call("verify", False)
            p.write_text(old)
        flag = self.root / "etc/plasma-setup-done"
        flag.unlink()
        self.call("verify", False)
        flag.symlink_to(self.tie)
        self.call("verify", False)
        self.reboot()
        self.call("recover", False)

    def test_snapshots(self):
        self.call("issue")
        snapshots = []
        for state in self.g["STATES"]:
            if state == "claimed":
                self.call("claim")
            if state == "stock-ready":
                self.reboot()
                with patch.dict(self.g, select_stock=lambda: None):
                    self.call("recover")
            if state == "stock-used":
                self.call("stock-gate")
            for snapshot in snapshots:
                self.tie.write_bytes(snapshot)
                self.assertEqual(self.call("status"), state)
            snapshots.append(self.tie.read_bytes())
        self.success()
        self.reboot()
        self.assertEqual(self.call("claim"), "normal")
        (self.root / "etc/plasma-setup-done").unlink()
        self.write("etc/passwd")
        for snapshot in snapshots:
            self.tie.write_bytes(snapshot)
            self.tie.chmod(0o600)
            self.call("claim", False)
            self.call("stock-gate")
            self.assertFalse((self.run / "login").exists())
            self.tie.unlink()

    def test_concurrent(self):
        self.call("issue")
        children = []
        for _ in range(2):
            pid = os.fork()
            if not pid:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    os._exit(self.main("claim"))
            children.append(pid)
        self.assertEqual(sorted(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) for pid in children), [0, 1])

    def test_separate_boot(self):
        (self.root / "boot").mkdir(exist_ok=True)
        with patch.dict(self.g, filesystem=self.filesystem):
            self.call("issue", False)
            self.assertFalse(self.tie.exists() or self.boot.exists())

    def test_uuid_comes_from_the_disk(self):
        # Right after mkfs the udev database still holds nothing: findmnt UUID is empty.
        disk = {"/dev/vda3": "AB-12", "/dev/vda2": "cd-34"}
        def command(*a):
            if a[0] == "findmnt":
                return "" if "UUID" in a else "/dev/vda2" if a[-1] == "/boot" else "/dev/vda3"
            self.assertEqual(a[:2], ("blkid", "-p"))
            return disk[a[-1]]
        with patch.dict(self.g, filesystem=self.filesystem, command=command):
            with patch.object(Path, "stat", side_effect=[unittest.mock.Mock(st_dev=1), unittest.mock.Mock(st_dev=2)]):
                self.assertEqual(self.filesystem(), "AB-12")

    def test_boot_subvolume(self):
        with patch.dict(self.g, filesystem=self.filesystem, command=lambda *a: "ab12"):
            with patch.object(Path, "stat", side_effect=[unittest.mock.Mock(st_dev=1), unittest.mock.Mock(st_dev=2)]):
                with self.assertRaises(self.g["Refused"]):
                    self.filesystem()

    def test_stock_all_states(self):
        for state in (None, *self.g["STATES"]):
            with self.subTest(state=state):
                if self.run.exists():
                    self.reboot()
                if state:
                    self.call("issue")
                    nonce = self.g["read"](self.tie)["nonce"]
                    self.g["write"](self.boot, nonce=nonce, state=state)
                self.call("stock-gate")
                allowed = state in ("issued", "stock-ready")
                for name in ("setup", "login"):
                    self.assertEqual((self.run / name).exists(), allowed)
                self.call("stock-gate")
                for name in ("setup", "login"):
                    self.assertFalse((self.run / name).exists())
                self.boot.unlink(missing_ok=True)
                self.tie.unlink(missing_ok=True)

    def test_recovery_crash(self):
        self.call("issue")
        self.call("claim")
        self.reboot()
        grub = unittest.mock.Mock(side_effect=["", "", "next_entry=fedora-6.1"])
        with patch.dict(self.g, command=grub, write=unittest.mock.Mock(side_effect=OSError())):
            self.call("recover", False)
        self.assertEqual(grub.call_count, 3)
        self.call("stock-gate")
        self.assertEqual(self.call("status"), "claimed")
        self.assertFalse((self.run / "setup").exists())

    def test_gate_unsafe_run(self):
        self.run.parent.mkdir(parents=True)
        self.run.symlink_to(self.root)
        self.call("stock-gate", False)

    def test_spent_stock_pass(self):
        self.call("issue")
        self.call("stock-gate")
        setup = self.run / "setup"
        setup.unlink()
        self.call("stock-dm")
        self.success()
        for _ in range(2):
            self.call("stock-gate")
            self.assertFalse(setup.exists())
            config = self.write("etc/plasmalogin.conf.d/99-plasma-setup.conf")
            self.call("stock-dm")
            self.assertFalse(config.exists())

    def test_gate_deletion_failure(self):
        bad = self.root / "etc/plasmalogin.conf.d/99-plasma-setup.conf"
        bad.mkdir(parents=True)
        self.call("stock-dm", False)

    def test_wrong_owner(self):
        self.call("issue")
        inspect = self.g["metadata"]
        def foreign(path):
            info = inspect(path)
            if path == target:
                return unittest.mock.Mock(st_uid=os.getuid() + 1, st_mode=info.st_mode)
            return info
        with patch.dict(self.g, metadata=foreign):
            for target in (self.tie, self.boot):
                self.call("claim", False)
            target = self.root / "etc/plasma-setup-done"
            self.success()
            self.call("verify", False)

    def test_mismatched_root(self):
        self.call("issue")
        self.tie.unlink()
        self.call("claim", False)
        self.call("stock-gate")
        self.assertFalse((self.run / "setup").exists())

    def test_same_boot_success_before_teardown(self):
        self.call("issue")
        self.call("claim")
        self.success()
        self.call("claim", False)
        self.assertEqual(self.call("status"), "claimed")
        self.reboot()
        self.assertEqual(self.call("claim"), "normal")
        self.reboot()
        self.assertEqual(self.call("claim"), "normal")

    def test_verify_every_state(self):
        self.success()
        for action in ("claim", "stock-gate"):
            for state in self.g["STATES"]:
                with self.subTest(action=action, state=state):
                    self.boot.parent.mkdir(exist_ok=True, parents=True)
                    self.tie.parent.mkdir(exist_ok=True, parents=True)
                    self.g["write"](self.tie, nonce="a" * 64, uuid="uuid")
                    self.g["write"](self.boot, nonce="a" * 64, state=state)
                    self.call(action)
                    self.assertFalse(self.boot.exists() or self.tie.exists())
                    self.assertFalse((self.run / "setup").exists())

    def test_directory_modes(self):
        self.tie.parent.mkdir(parents=True, mode=0o755)
        self.tie.parent.chmod(0o755)
        self.call("issue")
        for path in (self.tie, self.boot):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.boot.parent.stat().st_mode & 0o777, 0o700)
        # never closed, not even during setup: the wizard launcher reads its stage file there
        self.assertEqual(self.tie.parent.stat().st_mode & 0o777, 0o755)
        self.success()
        self.call("verify")
        self.assertEqual(self.tie.parent.stat().st_mode & 0o777, 0o755)

    def test_interrupted_writes(self):
        real = self.g["write"]
        for action, fail in (("issue", self.boot), ("claim", self.boot),
                             ("stock-gate", self.run / "setup"), ("stock-gate", self.run / "login")):
            if action != "issue":
                self.call("issue")
            def crash(path, **kwargs):
                if path == fail:
                    raise OSError()
                real(path, **kwargs)
            with patch.dict(self.g, write=crash):
                self.call(action, False)
            self.reboot()
            if action == "claim":
                self.assertEqual(self.call("status"), "issued")
            else:
                self.call("claim", False)
                self.call("stock-gate")
                self.assertFalse((self.run / "setup").exists())
            self.boot.unlink(missing_ok=True)
            self.tie.unlink(missing_ok=True)

    def test_cleanup_crash(self):
        self.call("issue")
        self.success()
        real = self.g["remove"]
        def crash(path):
            if path == self.tie:
                raise OSError()
            real(path)
        with patch.dict(self.g, remove=crash):
            self.call("verify", False)
        self.assertFalse(self.boot.exists())
        self.assertEqual(self.call("claim"), "normal")
        self.assertFalse(self.tie.exists())

    def test_gate_failure(self):
        for dm in ("sddm", "plasmalogin"):
            self.write(f"etc/{dm}.conf.d/99-plasma-setup.conf")
        self.call("issue")
        with patch.dict(self.g, filesystem=unittest.mock.Mock(side_effect=OSError())):
            self.call("stock-gate", False)
        self.call("stock-dm")
        self.assertFalse(list(self.root.glob("etc/*/99-plasma-setup.conf")))


if __name__ == "__main__":
    unittest.main()
