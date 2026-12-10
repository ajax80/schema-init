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
         frame="", ruid="", extra_done="0", shell="", v="1", b_swappiness="60", drift="",
         wempty="", wnoframe="", wdup="", drop_key="", a_label="", runk="765955k", runk_b2="765951k", drift_key="", b_run="765955k", mem="", a_inodes="")
o.update(a.split("=", 1) for a in sys.argv[2:])
L = [f"# 2026-12-09T08:00:00-06:00 rounds={o['rounds']} stock=a schema=b settle={o['settle']}s target=x stock_target=x",
     f"# seed=1 warmup={o['warm']} sequence={o['seq']} restore=b bench_metrics_sha=0"
     + (f" bench_uid={o['uid']}" if o['uid'] else "")]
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
        bid = "id-1-" + st if o["wdup"] and tag == "B1" else f"id-{boot}-{st}"
        if warm and o["wempty"] == side:
            continue
        ver = f"record_version={o['v']} " if o["v"] != "1" else ""
        L.append(f"{ver}init={init} init_sha={side}sha kernel=6.19 uptime={st} boot_id={bid} selinux={sel}")
        L.append(f"cmdline={cmd}")
        L.append("earliest_surviving_pid1_child=6.5")
        L.append("kwin=28.8 plasmashell=42.9 desktop_kioworker=-")
        frame = o["frame"] if o["frame"] and tag == "B1" else "46.9"
        shell = o["shell"] if o["shell"] and tag == "B1" else "46.7"
        ruid = o["ruid"] if o["ruid"] and tag == "A1" else o["uid"]
        rf = "-" if warm and o["wnoframe"] == side else frame
        L.append(f"ready_wayland=40.1 ready_shell={shell} ready_frame={rf} ready_files=1 ready_uid={ruid}")
        if o["v"] == "2":
            sw = o["b_swappiness"] if side == "B" else "60"
            if o["drift"] and tag == o["drift"]:
                sw = "100"
            cfg = (f"vm_swappiness={sw} vm_watermark_scale_factor=10 vm_watermark_boost_factor=15000 vm_page_cluster=3 "
                   "vm_vfs_cache_pressure=100 vm_min_free_kbytes=67584 vm_dirty_ratio=20 vm_dirty_background_ratio=10 "
                   "mnt_root=btrfs:rw,compress=zstd:1 mnt_home=btrfs:rw,compress=zstd:1 mnt_tmp=tmpfs:rw "
                   "mnt_run=tmpfs:rw,nosuid,size=RUNK mnt_dev_shm=tmpfs:rw,nosuid mnt_stacked=0 "
                   "zram_algo=lzo-rle zram_disksize=3916431360 swaps=zram0:100 zswap=N")
            rk = o["runk_b2"] if tag == "B2" else o["runk"] if side == "A" else o["b_run"]
            cfg = cfg.replace(",size=RUNK", "" if rk == "NONE" else ",size=" + rk)
            if side == "A" and o["a_label"]:
                cfg = cfg.replace("tmpfs:rw,", "tmpfs:rw,seclabel,").replace("btrfs:rw,", "btrfs:rw,seclabel,") \
                         .replace("mnt_tmp=tmpfs:rw ", "mnt_tmp=tmpfs:rw,seclabel ")
            if o["a_inodes"] and side == "A":
                cfg = cfg.replace("mnt_dev_shm=tmpfs:rw,nosuid ", f"mnt_dev_shm=tmpfs:rw,nosuid,nr_inodes={o['a_inodes']} ")
            if o["drift_key"] and tag == "B2":
                cfg = cfg.replace(o["drift_key"] + "=0", o["drift_key"] + "=1")
            L.append(cfg)
            L.append("disk_read_kib_at_frame=811000 disk_write_kib_at_frame=9000 survival_episodes=0 reclaim_passes=0")
            L.append("disk_write_kib=41000 journal_resident_kib=52000")
        L.append("stack_procs=14 stack_threads=15 stack_pss_kb=54146 stack_rss_kb=1 pid1_pss_kb=3893 pid1_rss_kb=1 pss_read_failures=0")
        L.append("all_pss_kb=1537336 user_procs=111 load1=0.39")
        L.append("unavail_kib=1949870 slab_kib=143886" + (f" memtotal_kib={o['mem']}" if o["mem"] else ""))
        L.append("journal_kib=476880")
        L.append("samples=190 peak_swap_used_kib=98000 min_memavailable_kib=700000 disk_read_kib_at_frame=812000")
        L.append("psi_mem_some_us=1200 psi_io_some_us=90000 pswpout=24500 disk_read_kib=990000 active_file_kib=1 inactive_file_kib=2 anonpages_kib=3")
        L.append("stack_ctxt_per_s=6.13 system_ctxt_per_s=262.8 idle_elapsed_s=60.0")
        L.append("  proc pid=1 stack=1 pss_kb=3893")
if o["done"] == "1":
    L.append("### DONE 09:00:00")
if o["extra_done"] == "1":
    L.append("### DONE 09:00:01")
if o["drop_key"]:
    L = [" ".join(w for w in l.split(" ") if not w.startswith(o["drop_key"] + "=")) for l in L]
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

# Record version 2 (r4 review R4-08): headline metrics and the booted
# configuration are required; bench_uid is mandatory; warm-ups are checked.
ok v=2
grep -q '^journal_resident_kib  *4 ' "$T/out" || fail "v2 summary lacks journal_resident_kib"
grep -q 'configuration: identical on both sides' "$T/out" || fail "v2 summary does not state configuration parity"
ok v=2 b_swappiness=180
grep -q 'vm_swappiness: A=60 B=180' "$T/out" || fail "v2 summary does not report a configuration difference between sides"
bad "missing.*mnt_root" v=2 drop_key=mnt_root
bad "missing.*journal_resident_kib" v=2 drop_key=journal_resident_kib
bad "vm_swappiness differs between boots" v=2 drift=B2
bad "bench_uid" v=2 uid=
bad "warm-up record is empty" v=2 wempty=A
ok wempty=A
bad "missing.*mnt_run" v=2 drop_key=mnt_run
bad "warm-up.*never drew" v=2 wnoframe=B
bad "same boot_id as a warm-up" v=2 wdup=1
bad "missing.*boot_id" v=2 wempty=A drop_key=boot_id
grep -q "same boot_id as a warm-up" "$T/err" && fail "records without a boot_id reported as a warm-up's duplicate"
bad "record_version=7" v=7
# 12-09 pilot: SELinux's seclabel on A and a /run size= that moved 4 KiB
# between boots are not configuration differences
ok v=2 a_label=1 a_sel=permissive a_cmd=enforcing=0
grep -q 'configuration: identical on both sides' "$T/out" || fail "seclabel or a few KiB of tmpfs size reported as a configuration difference"
ok v=2 a_label=1
grep -q 'mnt_tmp: A=tmpfs:rw,seclabel B=tmpfs:rw' "$T/out" || fail "seclabel on one side only, same SELinux state, not reported"
ok v=2 runk=1048576k
grep -q 'mnt_run: A=' "$T/out" || fail "a real /run size difference was hidden"
bad "mnt_run differs between boots" v=2 runk_b2=900k
ok v=2 runk=1912532k runk_b2=NONE b_run=NONE mem=3825068
grep -q 'configuration: identical on both sides' "$T/out" || fail "a tmpfs with no size= not compared as the default, half of RAM"
ok v=2 mem=3825068 a_inodes=478133
grep -q 'configuration: identical on both sides' "$T/out" || fail "a tmpfs with no nr_inodes= not compared as the default, half the RAM pages"
ok v=2 runk=1912532k runk_b2=NONE b_run=NONE
grep -q 'mnt_run: A=' "$T/out" || fail "without memtotal_kib, a size= on one side only was not reported"
bad "mnt_stacked differs between boots: \['0', '1'\]\|mnt_stacked differs between boots: \['1', '0'\]" v=2 drift_key=mnt_stacked
echo "PASS: bench_summary"
