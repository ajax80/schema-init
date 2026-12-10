#!/bin/sh
# bench-metrics reads readiness only from the session user the run declares
# (r3 review R3-02: the 12-07 stock side measured Fedora's first-run wizard
# user), keeps the accessibility bus out of the init stack and schema's
# waitpid helper in it (Gary), and summarizes the startup sample series.
set -u
cd "$(dirname "$0")/.."
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
command -v python3 >/dev/null || { echo "SKIP: bench_metrics (no python3)"; exit 0; }
python3 - tests/livetest/bench-metrics "$T" <<'EOF' || exit 1
import importlib.machinery, importlib.util, os, sys
loader = importlib.machinery.SourceFileLoader("bm", sys.argv[1])
spec = importlib.util.spec_from_loader("bm", loader)
bm = importlib.util.module_from_spec(spec)
loader.exec_module(bm)
T, me = sys.argv[2], os.getuid()

def fail(msg):
    print(f"FAIL bench_metrics: {msg}")
    sys.exit(1)

def put(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").write(text)

put(f"{T}/{me}/bench-ready", "ready_wayland=40.1\nready_shell=46.7\nready_frame=46.9\nuid=%d\nsession=2\nboot_id=B\nreconnects=1\n" % me)
put(f"{T}/{me}/bench-ready.launches", "\n\n")
r = bm.ready_record(T, me, "B")
if r.get("ready_frame") != "46.9" or r.get("launches") != "2" or r.get("reconnects") != "1":
    fail(f"own record not read: {r}")
if bm.ready_record(T, me, "OTHER-BOOT"):
    fail("accepted a probe file from another boot")
# A file in uid 980's dir that 980 does not own is not 980's measurement.
put(f"{T}/980/bench-ready", "ready_frame=30.0\nboot_id=B\n")
if me != 980 and bm.ready_record(T, 980, "B"):
    fail("accepted a bench-ready file not owned by the declared uid")
if bm.ready_record(T, 4242, "B"):
    fail("found a record for a uid with no file")
if bm.other_ready_uids(T, me) != ["980"]:
    fail(f"other users' probe files not reported: {bm.other_ready_uids(T, me)}")

ps = {
    10: dict(comm="dbus-broker-lau", args="/usr/bin/dbus-broker-launch --config-file=/usr/share/defaults/at-spi2/accessibility.conf --scope user", ppid=1),
    11: dict(comm="dbus-broker", args="dbus-broker --log 4 --controller 9 --machine-id x --max-bytes 100000000000000", ppid=10),
    20: dict(comm="sh", args="/bin/sh /usr/local/bin/schema-dbus-session-run.sh /usr/local/bin/plasma-session-start.sh", ppid=1),
    21: dict(comm="waitpid", args="waitpid -c 1 123", ppid=20),
    30: dict(comm="bash", args="bash -c work", ppid=1),
    31: dict(comm="waitpid", args="waitpid 99", ppid=30),
    40: dict(comm="python3", args="/usr/bin/python3 /usr/local/bin/schema-logind.py", ppid=1),
    50: dict(comm="dbus-broker", args="dbus-broker --log 4 --controller 9 --machine-id x", ppid=51),
    51: dict(comm="dbus-broker-lau", args="/usr/bin/dbus-broker-launch --scope system", ppid=1),
}
want = {10: False, 11: False, 20: True, 21: True, 30: False, 31: False, 40: True, 50: True, 51: True}
for pid, w in want.items():
    if bool(bm.is_stack(pid, ps[pid], ps)) != w:
        fail(f"is_stack({ps[pid]['args'][:50]}) should be {w}")

mk = lambda t, swap, avail, rd: dict(t=t, swaptotal_kib=1000.0, swapfree_kib=1000.0 - swap, memavailable_kib=avail,
                                     disk_read_kib=rd, psi_io_some_us=t * 10, psi_mem_some_us=t)
ss = [mk(40.0, 0, 900, 100), mk(41.0, 300, 500, 200), mk(47.0, 100, 700, 300), mk(48.0, 0, 800, 400)]
s = dict(w.split("=") for w in bm.sample_summary(ss, 47.5).split())
if (s["samples"], s["sample_window"], s["peak_swap_used_kib"], s["min_memavailable_kib"],
    s["disk_read_kib_last_sample_before_frame"]) != ("4", "session", "300", "500", "300"):
    fail(f"sample summary wrong: {s}")
if dict(w.split("=") for w in bm.sample_summary(ss, None).split())["disk_read_kib_last_sample_before_frame"] != "-":
    fail("a run with no frame reported disk reads at the frame")
if bm.sample_summary([], 47.5) != "samples=0":
    fail("empty series not reported as samples=0")
# The collector can read the series while the sampler is writing a line.
put(f"{T}/{me}/bench-samples", "t=40.0 memavailable_kib=900 swaptotal_kib=10 swapfree_kib=10 disk_read_kib=1\nt=41.0 memfree_kib=1\nt=4")
ss = bm.samples(T, me)
if len(ss) != 1:
    fail(f"partial sample lines kept: {ss}")
bm.sample_summary(ss, 47.0)
ps2 = {
    7: dict(comm="bench-ready", args="/usr/local/bin/bench-ready --sample", ppid=1, uid=me),
    8: dict(comm="bench-ready", args="/usr/local/bin/bench-ready", ppid=1, uid=me),
    9: dict(comm="bench-ready", args="/usr/local/bin/bench-ready --sample", ppid=1, uid=me + 1),
    10: dict(comm="sh", args="sh -c bench-ready --sample", ppid=1, uid=me),
}
if bm.samplers(ps2, me) != [7]:
    fail(f"wrong sampler processes picked to stop: {bm.samplers(ps2, me)}")

# Survival counts: this boot's freeze and reclaim seconds from the rail log;
# an earlier boot's lines, thaws and other events do not count.
import time
since = time.mktime(time.strptime("2026-12-09 12:00:00", "%Y-%m-%d %H:%M:%S"))
put(f"{T}/rail.log", "\n".join([
    "[2026-12-09 11:50:00] chronyd               freeze        state=FUNDAMENTAL   wt=8  pid=1",
    "[2026-12-09 12:01:00] chronyd               freeze        state=FUNDAMENTAL   wt=8  pid=1",
    "[2026-12-09 12:01:00] avahi                 freeze        state=FUNDAMENTAL   wt=8  pid=2",
    "[2026-12-09 12:01:01] dbus                  reclaim       state=FUNDAMENTAL   wt=8  pid=3",
    "[2026-12-09 12:01:11] dbus                  reclaim       state=FUNDAMENTAL   wt=8  pid=3",
    "[2026-12-09 12:01:11] polkitd               reclaim       state=FUNDAMENTAL   wt=8  pid=4",
    "[2026-12-09 12:02:00] chronyd               thaw          state=FUNDAMENTAL   wt=8  pid=1",
    "[2026-12-09 12:03:00] chronyd               spawn         state=FUNDAMENTAL   wt=8  pid=1"]) + "\n")
if bm.survival_counts(since, (f"{T}/none", f"{T}/rail.log")) != "survival_episodes=1 reclaim_passes=2":
    fail(f"survival counts wrong (or the /run fallback log not read): {bm.survival_counts(since, (T + '/none', T + '/rail.log'))}")
if bm.survival_counts(since, (f"{T}/none",)) != "survival_episodes=- reclaim_passes=-":
    fail("an unreadable rail log was not reported as unknown")
os.makedirs(f"{T}/j/sys")
put(f"{T}/j/sys/system.journal", "x" * 65536)
open(f"{T}/j/sys/system.journal").read()
import shutil
if shutil.which("fincore") and not isinstance(bm.journal_resident_kib((f"{T}/j",)), int) \
        or bm.journal_resident_kib((f"{T}/empty",)) != 0:
    fail("journal residency not read")
EOF
echo "PASS: bench_metrics"
