#!/bin/bash
# bench-ab.sh end to end against a fake target (a stand-in ssh): the run it
# writes must pass bench-summary's strict checks, carry the session uid in its
# header and in every record, and with several settle points record each boot
# once per point. bench-summary then catches a run cut short.
set -u
cd "$(dirname "$0")/.."
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
command -v python3 >/dev/null || { echo "SKIP: bench_ab (no python3)"; exit 0; }
fail() { echo "FAIL bench_ab: $*"; exit 1; }
mkdir "$T/bin" "$T/state"
cat > "$T/bin/ssh" <<'EOF'
#!/bin/bash
# Fake target: skips ssh options and the host, then plays the command.
S=$FAKE_STATE
while [ $# -gt 0 ]; do case $1 in -o) shift 2;; -*) shift;; *) break;; esac; done
shift   # host
c="$*"
boot=$(cat "$S/boot" 2>/dev/null || echo 0)
case $c in
    true) [ -e "$S/down" ] && { rm "$S/down"; exit 255; }; exit 0;;
    "cat /proc/sys/kernel/random/boot_id") echo "boot-$boot";;
    "sudo -n grub2-set-default "*) eval "set -- $c"; echo "$4" > "$S/entry";;
    "sudo -n grub2-editenv list") echo "saved_entry=$(cat "$S/entry")";;
    "(sleep 1; sudo -n reboot)"*) echo $((boot + 1)) > "$S/boot"; : > "$S/down";;
    "id -u") echo 4242;;
    "sudo -n test -f '/boot/loader/entries/"*) [[ $c != *"/${FAKE_NO_ENTRY:-none}.conf'" ]];;
    "sudo -n sed -n "*"/stock.conf'") echo 'root=UUID=x ro quiet $tuned_params selinux=0';;
    "sudo -n sed -n "*"/schema.conf'") echo 'root=UUID=x ro quiet init=/sbin/schema-init';;
    "cat /proc/cmdline")
        # FAKE_DEFAULT_BOOT: GRUB booted its default for stock (no selinux=0)
        if [ "$(cat "$S/entry")" = stock ]; then
            [ -n "${FAKE_DEFAULT_BOOT:-}" ] && echo "BOOT_IMAGE=k root=UUID=x ro quiet" || echo "BOOT_IMAGE=k root=UUID=x ro quiet tuned selinux=0"
        else echo "BOOT_IMAGE=k root=UUID=x ro quiet init=/sbin/schema-init"; fi;;
    "cut -d. -f1 /proc/uptime") echo 999;;
    "cat > /tmp/bench-metrics"*) cat > /dev/null;;
    "cat /proc/1/comm") [ "$(cat "$S/entry")" = stock ] && echo systemd || echo schema-init;;
    "systemd-analyze time"*) echo "Startup finished in 1.0s (kernel) + 2.0s (userspace) = 3.0s";;
    "sudo -n env BENCH_UID="*)
        u=${c#sudo -n env BENCH_UID=}; u=${u%% *}
        if [ "$(cat "$S/entry")" = stock ]; then i=systemd cl="BOOT_IMAGE=k|ro|selinux=0"; else i=schema-init cl="BOOT_IMAGE=k|ro|init=/sbin/schema-init"; fi
        n=$(cat "$S/n" 2>/dev/null || echo 0); echo $((n + 1)) > "$S/n"
        [ -n "${FAKE_FAIL_AT:-}" ] && [ "$((n + 1))" = "$FAKE_FAIL_AT" ] && exit 1
        printf 'init=%s init_sha=x kernel=6.19 uptime=999 boot_id=boot-%s selinux=off\ncmdline=%s\n' "$i" "$boot" "$cl"
        printf 'earliest_surviving_pid1_child=6.5\nkwin=28 plasmashell=42\n'
        printf 'ready_wayland=40 ready_shell=46 ready_frame=47 ready_uid=%s\n' "$u"
        printf 'stack_procs=1 stack_pss_kb=1 pid1_pss_kb=1 pss_read_failures=0\nunavail_kib=1\n'
        printf 'stack_ctxt_per_s=1 system_ctxt_per_s=1\n  proc pid=1 stack=1\n';;
    *) echo "fake ssh: unexpected command: $c" >&2; exit 99;;
esac
EOF
chmod +x "$T/bin/ssh"
run() {   # $1 out, rest env
    out=$1; shift
    rm -f "$T/state"/*; echo schema > "$T/state/entry"
    env PATH="$T/bin:$PATH" FAKE_STATE="$T/state" BENCH_SEED=7 "$@" \
        tests/livetest/bench-ab.sh "$out" 2 stock schema fakehost >/dev/null 2>"$T/err"
}

run "$T/one" BENCH_SETTLE_SEC=240 || fail "run failed: $(cat "$T/err")"
grep -q '^# seed=7 .* bench_uid=4242$' "$T/one" || fail "header lacks bench_uid: $(sed -n 2p "$T/one")"
[ "$(grep -c '^ready_wayland=.* ready_uid=4242$' "$T/one")" = 6 ] || fail "BENCH_UID not passed to every collector run"
[ "$(cat "$T/state/entry")" = schema ] || fail "saved_entry not restored"
python3 tests/livetest/bench-summary "$T/one" >/dev/null 2>"$T/err" || fail "summary rejected the run: $(cat "$T/err")"
grep -q '^#: stock options: root=UUID=x ro quiet \$tuned_params selinux=0$' "$T/one" || fail "header lacks the stock entry's options"

# grub2-set-default takes an unknown id and GRUB boots its default entry
run "$T/noent" BENCH_SETTLE_SEC=240 FAKE_NO_ENTRY=stock && fail "ran with the stock entry missing"
grep -q "no BLS entry 'stock'" "$T/err" || fail "missing entry refused without saying why: $(cat "$T/err")"
[ -s "$T/noent" ] && fail "a run refused at preflight still wrote to OUT"
run "$T/dflt" BENCH_SETTLE_SEC=240 FAKE_DEFAULT_BOOT=1 && fail "measured a boot whose cmdline lacks the entry's options"
grep -q '^### A[0-9]* cmdline .* lacks entry stock' "$T/dflt" || fail "wrong-cmdline boot not noted: $(grep '^###' "$T/dflt")"

run "$T/multi" BENCH_SETTLE_SEC=120,240 || fail "multi-settle run failed: $(cat "$T/err")"
[ "$(grep -c '^### [AB][0-9].* @120 ' "$T/multi")" = 6 ] && [ "$(grep -c '^### [AB][0-9].* @240 ' "$T/multi")" = 6 ] \
    || fail "each boot not recorded once per settle point: $(grep '^###' "$T/multi")"
[ "$(cat "$T/state/boot")" = 6 ] || fail "multi-settle rebooted $(cat "$T/state/boot") times, want 6"
python3 tests/livetest/bench-summary "$T/multi" >"$T/sum" 2>"$T/err" || fail "summary rejected the multi-settle run: $(cat "$T/err")"
grep -q '^## settle=120s' "$T/sum" && grep -q '^## settle=240s' "$T/sum" || fail "summary not split by settle point"

run "$T/bad" BENCH_SETTLE_SEC=1,x && fail "accepted a settle list with a non-number"
# Each point measures for BENCH_IDLE_SEC and more: points out of order, repeated
# or too close would be labelled earlier than they were measured.
for l in 240,120 240,240 120,150; do
    run "$T/bad" BENCH_SETTLE_SEC=$l && fail "accepted settle list $l"
    grep -q "BENCH_SETTLE_SEC" "$T/err" || fail "settle list $l rejected without saying why: $(cat "$T/err")"
done

run "$T/cut" BENCH_SETTLE_SEC=240 FAKE_FAIL_AT=4 && fail "a failed collector run did not stop the run"
printf '### DONE 00:00:00\n' >> "$T/cut"   # a run cut short, DONE added by hand
python3 tests/livetest/bench-summary "$T/cut" >/dev/null 2>&1 && fail "summary accepted a run cut short"
echo "PASS: bench_ab"
