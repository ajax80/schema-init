#!/bin/bash
# A/B boot bench (docs/benchmarks.md): A = stock systemd entry, B = schema-init
# entry, same kernel. Run from another machine:
#   bench-ab.sh OUT ROUNDS STOCK_ID SCHEMA_ID [ssh-opts...] HOST
# STOCK_ID and SCHEMA_ID are BLS entry ids: /boot/loader/entries/ID.conf.
# ROUNDS is per side and must be even. BENCH_STOCK_HOST: where the target
# answers when booted stock, if not HOST (Eli gets another DHCP address and no
# tailscale under stock systemd). BENCH_SEED fixes the boot order. BENCH_UID:
# the session user whose readiness is measured (default: the ssh user's uid on
# the target). BENCH_SETTLE_SEC may list several settle points (120,240,480),
# each measured in the same boot and recorded as "### A1 @120".
# The target needs passwordless sudo and grub2-set-default; tests/livetest/bench-metrics
# is copied to /tmp/bench-metrics each boot (/tmp is cleared). One A and one B
# warm-up boot come first and are marked discarded.
#
# Order: blocks of two rounds, each ABBA or BAAB at random. Fixed ABAB puts
# every A after a B (and after whatever B leaves behind, such as a relabel
# boot); balanced random blocks spread that carryover over both sides. The seed
# and the whole sequence go in the header so the order can be checked.
set -u
(( $# >= 5 )) || { echo "usage: $0 OUT ROUNDS STOCK_ID SCHEMA_ID [ssh-opts...] HOST" >&2; exit 2; }
out=$1 rounds=$2 stock=$3 schema=$4; shift 4
(( rounds > 0 && rounds % 2 == 0 )) || { echo "ROUNDS must be even and > 0" >&2; exit 2; }
ssh_opts=(-o ConnectTimeout=5 -o ServerAliveInterval=5 -o ServerAliveCountMax=2 -o BatchMode=yes "${@:1:$#-1}")
schema_host=${!#}
stock_host=${BENCH_STOCK_HOST:-$schema_host}
host=$schema_host
here=$(cd "$(dirname "$0")" && pwd)
settle=${BENCH_SETTLE_SEC:-240}
IFS=, read -ra settles <<< "$settle"
# Each point measures for BENCH_IDLE_SEC plus collection time: later points must
# be far enough apart, or a record would carry a settle time it was not taken at.
prev=
for s in "${settles[@]}"; do
    [[ $s =~ ^[0-9]+$ ]] || { echo "BENCH_SETTLE_SEC: '$settle' is not a list of seconds" >&2; exit 2; }
    [ -z "$prev" ] || (( s >= prev + ${BENCH_IDLE_SEC:-60} + 30 )) \
        || { echo "BENCH_SETTLE_SEC: $s comes less than idle + 30 s after $prev" >&2; exit 2; }
    prev=$s
done
idle=${BENCH_IDLE_SEC:-60}
seed=${BENCH_SEED:-$(od -An -N2 -tu2 /dev/urandom | tr -d ' ')}

r() { timeout "${tmo:-120}" ssh "${ssh_opts[@]}" "$host" "$@"; }

wait_down() { for _ in $(seq 1 120); do r true 2>/dev/null || return 0; sleep 2; done; return 1; }
wait_up()   { for _ in $(seq 1 150); do r true 2>/dev/null && return 0; sleep 4; done; return 1; }

# $1 entry, $2 the host it will answer on.
# grub2-set-default, not grub2-reboot: on Fedora 44 GRUB clears next_entry but
# still boots saved_entry (DBox, 12-07).
boot_into() {
    local before after
    before=$(r "cat /proc/sys/kernel/random/boot_id") || return 1
    r "sudo -n grub2-set-default '$1'" || return 1
    r "(sleep 1; sudo -n reboot) >/dev/null 2>&1 &" || return 1
    wait_down || { echo "### never went down" >> "$out"; return 1; }
    host=$2
    wait_up || { echo "### never came back" >> "$out"; return 1; }
    after=$(r "cat /proc/sys/kernel/random/boot_id") || return 1
    [ "$before" != "$after" ] || { echo "### boot_id unchanged: did not reboot" >> "$out"; return 1; }
}

# $1 entry id: its BLS options line. grub2-set-default takes a name that no
# entry has and GRUB then boots its default, so a missing entry ran the wrong
# kernel cmdline unnoticed (DBox R5, 12-10: stock booted without selinux=0).
entry_opts() {
    local f="/boot/loader/entries/$1.conf"
    r "sudo -n test -f '$f'" || { echo "no BLS entry '$1' on the target (or ssh/sudo failed)" >&2; return 1; }
    r "sudo -n sed -n 's/^options[[:space:]]*//p' '$f'"
}

# $1 the entry's options, $2 /proc/cmdline: every option word must be there.
# GRUB expands $tuned_params and the like, so those words are not compared.
opts_booted() {
    local w words
    read -ra words <<< "$1"
    for w in "${words[@]}"; do
        [[ $w == \$* ]] && continue
        [[ " $2 " == *" $w "* ]] || return 1
    done
}

# $1 the record tag. One record per settle point, all in this boot.
measure() {
    local up s suffix
    r "cat > /tmp/bench-metrics && chmod +x /tmp/bench-metrics" < "$here/bench-metrics" || return 1
    for s in "${settles[@]}"; do
        up=$(r "cut -d. -f1 /proc/uptime") || return 1
        [ "$up" -lt "$s" ] && sleep $(( s - up ))
        suffix=; (( ${#settles[@]} > 1 )) && suffix=" @$s"
        echo "### $1$suffix $(date +%T)" >> "$out"
        # Collector status checked on its own: a pipeline after it would hide a failure.
        tmo=$(( idle + 180 )) r "sudo -n env BENCH_UID=$uid BENCH_IDLE_SEC=$idle /tmp/bench-metrics" >> "$out" || return 1
        if [ "$(r "cat /proc/1/comm")" = systemd ]; then
            r "systemd-analyze time 2>/dev/null | head -1" >> "$out"
        fi
    done
}

RANDOM=$seed
seq_=""
for (( b = 0; b < rounds / 2; b++ )); do
    if (( RANDOM % 2 )); then seq_+="ABBA"; else seq_+="BAAB"; fi
done
warm=AB; (( RANDOM % 2 )) && warm=BA

r true 2>/dev/null || host=$stock_host
orig=$(r "sudo -n grub2-editenv list" | sed -n 's/^saved_entry=//p')
[ -n "$orig" ] || { echo "cannot read saved_entry on the target" >&2; exit 1; }
uid=${BENCH_UID:-$(r "id -u")}
[[ $uid =~ ^[0-9]+$ ]] || { echo "cannot read the session uid on the target" >&2; exit 1; }
restore() {
    for host in "$schema_host" "$stock_host"; do
        r "sudo -n grub2-set-default '$orig'" >/dev/null 2>&1 && return
    done
    echo "### could not restore saved_entry: run grub2-set-default '$orig' on the target" | tee -a "$out" >&2
}
trap restore EXIT
opts_a=$(entry_opts "$stock") && [ -n "$opts_a" ] || { echo "cannot read entry '$stock' options" >&2; exit 1; }
opts_b=$(entry_opts "$schema") && [ -n "$opts_b" ] || { echo "cannot read entry '$schema' options" >&2; exit 1; }
echo "# $(date -Is) rounds=$rounds stock=$stock schema=$schema settle=${settle}s target=$schema_host stock_target=$stock_host" >> "$out"
echo "# seed=$seed warmup=$warm sequence=$seq_ restore=$orig bench_metrics_sha=$(sha256sum < "$here/bench-metrics" | cut -c1-16) bench_uid=$uid" >> "$out"
# "#:" not "# ": the header parser would read option words as header keys
echo "#: stock options: $opts_a" >> "$out"
echo "#: schema options: $opts_b" >> "$out"
na=0 nb=0
for (( i = 0; i < ${#warm} + ${#seq_}; i++ )); do
    if (( i < ${#warm} )); then side=${warm:i:1}; else side=${seq_:i-${#warm}:1}; fi
    if [ "$side" = A ]; then id=$stock h=$stock_host want=systemd opts=$opts_a; else id=$schema h=$schema_host want=schema-init opts=$opts_b; fi
    if (( i < ${#warm} )); then
        tag="${side}0 discarded (warm-up)"
    elif [ "$side" = A ]; then
        tag="A$(( ++na ))"
    else
        tag="B$(( ++nb ))"
    fi
    boot_into "$id" "$h" || exit 1
    got=$(r "cat /proc/1/comm")
    [ "$got" = "$want" ] || { echo "### ${tag%% *} booted $got, wanted $want" >> "$out"; exit 1; }
    got=$(r "cat /proc/cmdline")
    opts_booted "$opts" "$got" || { echo "### ${tag%% *} cmdline '$got' lacks entry $id's options '$opts'" >> "$out"; exit 1; }
    measure "$tag" || { echo "### measure failed" >> "$out"; exit 1; }
done
echo "### DONE $(date +%T)" >> "$out"
