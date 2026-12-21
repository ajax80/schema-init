import os
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/schema-akmod-test"
KERNEL = "7.3.9-1.custom.fc46.x86_64"


class AkmodTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.stage = self.dir / "packages"
        self.stage.mkdir()
        self.env = dict(os.environ, PATH=f"{self.dir}:/usr/bin:/bin", TMPDIR=tmp.name,
                        TRACE=str(self.dir / "trace"), KERNEL=KERNEL)
        self.args = [str(SCRIPT), str(self.stage), "46", KERNEL, "--enablerepo=extra"]
        self.stub("rpm", """
case "$1" in
-qa) [ "$FAIL" != query ] || exit 1
     [ "$FAIL" = empty ] || printf 'akmod-a akmod-a-1.x86_64\\nakmod-b akmod-b-1.x86_64\\n' ;;
-qp) shift 3; for f; do
        name=$(basename "$f" .rpm)
        printf '%s\\t%s = %s' "$name" "$name" "$KERNEL"
        case "$name" in
            kernel-custom-devel) printf '\\tkernel-devel-uname-r = %s' "$KERNEL" ;;
            kernel-old-devel) printf '\\tkernel-devel-uname-r = old' ;;
        esac
        echo
     done ;;
-ql) echo /usr/src/akmods/test.src.rpm ;;
*) exit 2 ;;
esac""")
        self.stub("rpmkeys", 'if [ "$1" = --export ]; then echo key; fi')
        self.stub("dnf5", '[ "$FAIL" != setup ]')
        self.stub("unshare", """
while [ "${1#--}" != "$1" ]; do shift; done
exec "$@" """)
        self.stub("mount", '[ "$FAIL" != mount ]')
        self.stub("chroot", """
[ "$1" = --userspec=65534:65534 ] && [ "$2" = --groups=65534 ] || exit 2
cd "$3" || exit 2
export TMPDIR="$PWD"
shift 3
exec "$@" """)
        self.stub("akmodsbuild", """
if [ "$FAIL" = wait ]; then touch "$TRACE.ready"; sleep 60; fi
[ "$FAIL" != build ] || exit 1
touch out.rpm""")
        self.stub("rpm2cpio", 'echo rpm')
        self.stub("cpio", 'cat >/dev/null; [ "$FAIL" = missing ] || touch one.ko two.ko.zst')
        self.stub("modinfo", """
if [ "$FAIL" = wrong ] && [ "${3##*/}" = two.ko.zst ]; then echo wrong; else echo "$KERNEL SMP"; fi""")
        for name in ("akmod-a", "a-kmodsrc", "kernel-custom-devel", "kernel-old-devel", "other"):
            (self.stage / (name + ".rpm")).touch()

    def stub(self, name, body):
        path = self.dir / name
        path.write_text('#!/bin/sh\necho "' + name + ' $*" >> "$TRACE"\n' + body + '\n')
        path.chmod(0o755)

    def check(self, failure, code):
        result = subprocess.run(self.args, env=dict(self.env, FAIL=failure),
                                text=True, capture_output=True, timeout=10)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, code, output)
        self.assertFalse(any(p.is_dir() and p != self.stage for p in self.dir.iterdir()))
        if code:
            logs = list(self.dir.glob("*.log"))
            self.assertTrue(any(str(log) in output for log in logs), output)
        return output

    def test_success(self):
        out = self.check("", 0)
        trace = (self.dir / "trace").read_text()
        install = next(line for line in trace.splitlines() if line.startswith("dnf5 "))
        for arg in ("--installroot=", "--releasever=46", "--enablerepo=extra", "akmod-b-1.x86_64",
                    "akmod-a.rpm", "a-kmodsrc.rpm", "kernel-custom-devel.rpm", "localpkg_gpgcheck=1"):
            self.assertIn(arg, install)
        self.assertNotIn("other.rpm", install)
        self.assertNotIn("kernel-old-devel.rpm", install)
        self.assertNotIn("kernel-devel-uname-r", install)
        self.assertEqual(trace.count("\nakmodsbuild -k " + KERNEL), 2)
        self.assertEqual(out.count(f"compiles for {KERNEL}; loading and signing not tested"), 2)

    def test_fetch_devel(self):
        (self.stage / "kernel-custom-devel.rpm").unlink()
        self.check("", 0)
        self.assertIn("kernel-devel-uname-r = " + KERNEL, (self.dir / "trace").read_text())

    def test_tools_devel_does_not_supply_headers(self):
        (self.stage / "kernel-custom-devel.rpm").unlink()
        (self.stage / "kernel-tools-libs-devel.rpm").touch()
        self.check("", 0)
        install = next(line for line in (self.dir / "trace").read_text().splitlines()
                       if line.startswith("dnf5 "))
        self.assertIn("kernel-devel-uname-r = " + KERNEL, install)
        self.assertNotIn("kernel-tools-libs-devel.rpm", install)

    def test_empty(self):
        self.check("empty", 0)
        self.assertNotIn("dnf5", (self.dir / "trace").read_text())

    def test_failures(self):
        for cause in ("query", "setup", "mount", "build", "wrong", "missing"):
            with self.subTest(cause=cause):
                code = 2 if cause in ("query", "setup", "mount") else 1
                out = self.check(cause, code)
                if code == 1:
                    self.assertIn("akmod-a", out)

    def test_signal(self):
        with subprocess.Popen(self.args, env=dict(self.env, FAIL="wait"), stderr=subprocess.PIPE) as p:
            for _ in range(200):
                if (self.dir / "trace.ready").exists() or p.poll() is not None:
                    break
                time.sleep(.02)
            p.send_signal(signal.SIGTERM)
            p.communicate(timeout=5)
            self.assertTrue((self.dir / "trace.ready").exists())
            self.assertEqual(p.returncode, 2)
        self.assertFalse(any(x.is_dir() and x != self.stage for x in self.dir.iterdir()))


if __name__ == "__main__":
    unittest.main()
