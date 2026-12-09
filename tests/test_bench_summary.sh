#!/bin/sh
# bench-summary must reject a raw file that is not the run its header declares
# (Charles, r3 review R3-01): a truncated run with its DONE marker kept, a
# missing side or warm-up, boots out of the recorded order, the wrong init or
# SELinux state on a side, impossible numbers, or another user's probe file.
set -u
cd "$(dirname "$0")/.."
S=tests/livetest/bench-summary
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
command -v python3 >/dev/null || { echo "SKIP: bench_summary (no python3)"; exit 0; }
fail() { echo "FAIL bench_summary: $*"; exit 1; }

# gen OUT [key=value...]: a valid raw file; keys override the generator's knobs
gen() {
    out=$1; shift
    python3 - "$out" "$@" <<'EOF'
import sys
o = dict(rounds="4", seq="ABBABAAB", warm="AB", settle="240", uid="1000", done="1",
         drop="", a_init="systemd", a_sel="off", a_cmd="selinux=0", b_init="schema-init",
         frame="", ruid="", extra_done="0", shell="")
o.update(a.split("=", 1) for a in sys.argv[2:])
L = [f"# 2026-12-09T08:00:00-06:00 rounds={o['rounds']} stock=a schema=b settle={o['settle']}s target=x stock_target=x",
     f"# seed=1 warmup={o['warm']} sequence={o['seq']} restore=b bench_metrics_sha=0 bench_uid={o['uid']}"]
settles = o["settle"].split(",")
n = {"A": 0, "B": 0}
boot = 0
order = [(s, True) for s in o["warm"]] + [(s, False) for s in o["seq"]]
for side, warm in order:
    tag = f"{side}0" if warm else f"{side}{n[side] + 1}"
    if not warm:
        n[side] += 1
    boot += 1
    if tag in o["drop"].split(","):
        continue
    for st in settles:
        suffix = f" @{st}" if len(settles) > 1 else ""
        L.append(f"### {tag}{' discarded (warm-up)' if warm else ''}{suffix} 08:00:00")
        init = o["a_init"] if side == "A" else o["b_init"]
        sel = o["a_sel"] if side == "A" else "off"
        cmd = "BOOT_IMAGE=k|ro|" + (o["a_cmd"] if side == "A" else "init=/sbin/schema-init|enforcing=0")
        L.append(f"init={init} init_sha={side}sha kernel=6.19 uptime={st} boot_id=id-{boot}-{st} selinux={sel}")
        L.append(f"cmdline={cmd}")
        L.append("earliest_surviving_pid1_child=6.5")
        L.append("kwin=28.8 plasmashell=42.9 desktop_kioworker=-")
        frame = o["frame"] if o["frame"] and tag == "B1" else "46.9"
        shell = o["shell"] if o["shell"] and tag == "B1" else "46.7"
        ruid = o["ruid"] if o["ruid"] and tag == "A1" else o["uid"]
        L.append(f"ready_wayland=40.1 ready_shell={shell} ready_frame={frame} ready_files=1 ready_uid={ruid}")
        L.append("stack_procs=14 stack_threads=15 stack_pss_kb=54146 stack_rss_kb=1 pid1_pss_kb=3893 pid1_rss_kb=1 pss_read_failures=0")
        L.append("all_pss_kb=1537336 user_procs=111 load1=0.39")
        L.append("unavail_kib=1949870 slab_kib=143886")
        L.append("journal_kib=476880")
        L.append("samples=190 peak_swap_used_kib=98000 min_memavailable_kib=700000 disk_read_kib_at_frame=812000")
        L.append("psi_mem_some_us=1200 psi_io_some_us=90000 pswpout=24500 disk_read_kib=990000 active_file_kib=1 inactive_file_kib=2 anonpages_kib=3")
        L.append("stack_ctxt_per_s=6.13 system_ctxt_per_s=262.8 idle_elapsed_s=60.0")
        L.append("  proc pid=1 stack=1 pss_kb=3893")
if o["done"] == "1":
    L.append("### DONE 09:00:00")
if o["extra_done"] == "1":
    L.append("### DONE 09:00:01")
open(sys.argv[1], "w").write("\n".join(L) + "\n")
EOF
}
ok()  { gen "$T/r" "$@"; python3 "$S" "$T/r" >"$T/out" 2>"$T/err" || fail "rejected a valid run ($*): $(cat "$T/err")"; }
bad() { want=$1; shift; gen "$T/r" "$@"; python3 "$S" "$T/r" >/dev/null 2>"$T/err" && fail "accepted: $want ($*)"
        grep -q -- "$want" "$T/err" || fail "($*) error lacks '$want': $(cat "$T/err")"; }

ok
grep -q '^ready_frame  *4 ' "$T/out" || fail "valid run did not summarize 4 boots per side"
for k in peak_swap_used_kib min_memavailable_kib disk_read_kib_at_frame disk_read_kib psi_io_some_us pswpout inactive_file_kib; do
    grep -q "^$k  *4 " "$T/out" || fail "summary lacks the startup/memory metric $k"
done
bad "declares 4 rounds" drop=A3,A4,B3,B4
bad "declares 4 rounds" drop=A4
bad "no B boots" b_init=schema-init seq=AAAA rounds=4
bad "warm-up" drop=A0
bad "DONE" done=0
bad "DONE" extra_done=1
bad "side A init" a_init=schema-init
bad "side B init" b_init=systemd
bad "selinux" a_sel=enforcing
bad "selinux" a_cmd=enforcing=1 a_sel=permissive
ok a_cmd=enforcing=1 a_sel=enforcing
bad "ready_frame" frame=nan
bad "ready_frame" frame=-3
bad "ready_shell" shell=50.0
bad "ready_uid" ruid=980
ok settle=120,240
grep -q 'settle=120' "$T/out" && grep -q 'settle=240' "$T/out" || fail "multi-settle run not summarized per settle point"
bad "declares 4 rounds" settle=120,240 drop=B4

# A record order that differs from the header's sequence, built by hand.
gen "$T/r"
python3 - "$T/r" <<'EOF'
import sys, re
s = open(sys.argv[1]).read()
blocks = re.split(r"(?m)^(?=### )", s)
i, j = next(k for k, b in enumerate(blocks) if b.startswith("### A1 ")), next(k for k, b in enumerate(blocks) if b.startswith("### B1 "))
blocks[i], blocks[j] = blocks[j], blocks[i]
open(sys.argv[1], "w").write("".join(blocks))
EOF
python3 "$S" "$T/r" >/dev/null 2>"$T/err" && fail "accepted boots out of the recorded sequence"
grep -q "sequence" "$T/err" || fail "out-of-order error lacks 'sequence': $(cat "$T/err")"
echo "PASS: bench_summary"
