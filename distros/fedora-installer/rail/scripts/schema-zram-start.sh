#!/bin/sh
# schema-zram-start.sh — zram swap under schema-init as PID 1, set up the way
# systemd's zram-generator would set it up on this machine.
#
# zram-generator never runs without systemd, so this reads its configuration:
# the first of /etc, /run, /usr/local/lib, /usr/lib systemd/zram-generator.conf,
# plus zram-generator.conf.d/*.conf drop-ins from all four (an earlier
# directory overrides a later one by name; applied in name order). Only
# [zram0] and swap are supported. No config, no [zram0], an empty
# zram-size, or systemd.zram=0 on the kernel command line: no device, as under
# systemd.
#
# Policy is the machine owner's: this sets no sysctls and leaves zswap alone.
# For schema-init's aggressive low-memory tuning see
# /usr/share/schema-init/examples/99-schema-zram-aggressive.conf.
#
# Env overrides (from the .svc): SCHEMA_ZRAM_DISKSIZE, SCHEMA_ZRAM_MEM_LIMIT.
# SCHEMA_ZRAM_SIZES_ONLY=1 prints the plan and exits (tests).

CONF_DIRS=${SCHEMA_ZRAM_CONF_DIRS:-/etc/systemd /run/systemd /usr/local/lib/systemd /usr/lib/systemd}
CMDLINE=${SCHEMA_CMDLINE:-/proc/cmdline}
ram_kb=${SCHEMA_ZRAM_RAM_KB:-$(awk '/MemTotal/{print $2}' /proc/meminfo)}
DEV=/sys/block/zram0

# Timer mode (zram-recompress.svc): only when the config named recompression
# algorithms; pages untouched since the last run are recompressed, then
# everything is marked idle again.
if [ "${1:-}" = recompress ]; then
    [ -e "$DEV/recomp_algorithm" ] && grep -q '\[' "$DEV/recomp_algorithm" 2>/dev/null \
        && [ "$(cat "$DEV/disksize")" != "0" ] || exit 0
    echo type=idle > "$DEV/recompress" 2>/dev/null
    echo all > "$DEV/idle"
    exit 0
fi

conf_files() {
    for d in $CONF_DIRS; do
        [ -f "$d/zram-generator.conf" ] && { echo "$d/zram-generator.conf"; break; }
    done
    seen=" "
    for d in $CONF_DIRS; do
        for f in "$d"/zram-generator.conf.d/*.conf; do
            [ -f "$f" ] || continue
            n=${f##*/}
            case "$seen" in *" $n "*) continue ;; esac
            seen="$seen$n "
            printf '%s\t%s\n' "$n" "$f"
        done
    done | sort | cut -f2
}

# [zram0] key=value pairs, last assignment wins; "none" when there is no [zram0]
read_zram0() {
    files=$(conf_files)
    [ -n "$files" ] || { echo none; return; }
    # shellcheck disable=SC2086
    awk '
        /^[[:space:]]*[#;]/ || /^[[:space:]]*$/ { next }
        /^[[:space:]]*\[/ { s=$0; gsub(/[][[:space:]]/, "", s); sec=s; if (sec == "zram0") found=1; next }
        sec == "zram0" {
            i=index($0, "="); if (!i) next
            k=substr($0, 1, i - 1); v=substr($0, i + 1)
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", k); gsub(/^[[:space:]]+|[[:space:]]+$/, "", v)
            val[k]=v
        }
        END {
            if (!found) { print "none"; exit }
            for (k in val) print k "=" val[k]
        }' $files
}

# zram-generator's size expressions: numbers, ram (MiB), + - * / ( ), min(), max().
# Prints MiB (may be fractional), or nothing when the expression is not understood.
size_expr() {
    printf '%s\n' "$1" | awk -v ram="$2" '
        function next_tok(   c) {
            while (substr(e, p, 1) == " " || substr(e, p, 1) == "\t") p++
            c=substr(e, p, 1)
            if (c == "") { tok=""; return }
            if (match(substr(e, p), /^[0-9]+(\.[0-9]+)?/)) { tok=substr(e, p, RLENGTH); p+=RLENGTH; return }
            if (match(substr(e, p), /^[a-z_]+/)) { tok=substr(e, p, RLENGTH); p+=RLENGTH; return }
            tok=c; p++
        }
        function expr(   v, o) { v=term(); while (tok == "+" || tok == "-") { o=tok; next_tok(); if (o == "+") v+=term(); else v-=term() } return v }
        function term(   v, o, r) { v=factor(); while (tok == "*" || tok == "/") { o=tok; next_tok(); r=factor(); if (o == "*") v*=r; else { if (r == 0) bad=1; else v/=r } } return v }
        function factor(   v, f, a, b) {
            if (tok == "(") { next_tok(); v=expr(); if (tok != ")") bad=1; next_tok(); return v }
            if (tok == "-") { next_tok(); return -factor() }
            if (tok ~ /^[0-9]/) { v=tok + 0; next_tok(); return v }
            if (tok == "ram") { next_tok(); return ram }
            if (tok == "min" || tok == "max") {
                f=tok; next_tok(); if (tok != "(") { bad=1; return 0 }
                next_tok(); a=expr(); if (tok != ",") { bad=1; return 0 }
                next_tok(); b=expr(); if (tok != ")") { bad=1; return 0 }
                next_tok(); return (f == "min") ? (a < b ? a : b) : (a > b ? a : b)
            }
            bad=1; return 0
        }
        { e=$0; p=1; bad=0; next_tok(); v=expr(); if (tok != "") bad=1; if (!bad) print v }'
}

plan() {
    for w in $(cat "$CMDLINE" 2>/dev/null); do
        case "$w" in systemd.zram=0|systemd.zram=no|systemd.zram=false) echo "none (systemd.zram=0)"; return ;; esac
    done
    kv=$(read_zram0)
    [ "$kv" = none ] && { echo "none (no [zram0] in zram-generator config)"; return; }
    get() { printf '%s\n' "$kv" | sed -n "s/^$1=//p" | tail -1; }
    fst=$(get fs-type)
    [ -z "$fst" ] || [ "$fst" = swap ] || { echo "none (fs-type=$fst is not supported here)"; return; }
    if printf '%s\n' "$kv" | grep -q '^zram-size='; then sz=$(get zram-size); else sz='min(ram / 2, 4096)'; fi
    [ -n "$sz" ] || { echo "none (zram-size is empty)"; return; }
    mib=$(size_expr "$sz" $((ram_kb / 1024)))
    [ -n "$mib" ] || { echo "none (zram-size '$sz' not understood)"; return; }
    zdisk=$(awk -v m="$mib" 'BEGIN { printf "%d", m * 1048576 }')
    [ "$zdisk" -gt 0 ] || { echo "none (zram-size is 0)"; return; }
    zlimit=0
    rl=$(get zram-resident-limit)
    [ -z "$rl" ] || { m=$(size_expr "$rl" $((ram_kb / 1024))); [ -z "$m" ] || zlimit=$(awk -v m="$m" 'BEGIN { printf "%d", m * 1048576 }'); }
    zdisk=${SCHEMA_ZRAM_DISKSIZE:-$zdisk}
    zlimit=${SCHEMA_ZRAM_MEM_LIMIT:-$zlimit}
    algo=$(get compression-algorithm)
    prio=$(get swap-priority); prio=${prio:-100}
    printf 'disksize=%s mem_limit=%s prio=%s algo=%s\n' "$zdisk" "$zlimit" "$prio" "${algo:--}"
}

p=$(plan)
if [ -n "${SCHEMA_ZRAM_SIZES_ONLY:-}" ]; then
    printf '%s\n' "$p"
    exit 0
fi
case "$p" in none*) echo "schema-zram-start: no zram device: ${p#none }"; exit 0 ;; esac
eval "$(printf '%s\n' "$p" | sed -n 's/^disksize=\([^ ]*\) mem_limit=\([^ ]*\) prio=\([^ ]*\) algo=\(.*\)$/zdisk=\1 zlimit=\2 prio=\3 algo="\4"/p')"

modprobe zram num_devices=1 2>/dev/null || true
[ -d "$DEV" ] || exit 0
# already configured (disksize nonzero)? leave it be: reconfiguring a live
# device fails EBUSY.
[ "$(cat "$DEV/disksize" 2>/dev/null)" != "0" ] && exit 0
# comp_algorithm before disksize; unset keeps the kernel default, as under
# zram-generator. Extra algorithms are recompression ones ("zstd lz4"); a
# "(params)" group belongs to the recompress trigger, which zram-recompress.svc
# issues as type=idle, so it is dropped here.
if [ "$algo" != - ]; then
    first=1 rp=1
    for a in $(printf '%s\n' "$algo" | sed 's/([^)]*)//g'); do
        if [ $first = 1 ]; then
            echo "$a" > "$DEV/comp_algorithm" 2>/dev/null || echo "schema-zram-start: compression $a not supported, kernel default kept"
            first=0
        else
            echo "algo=$a priority=$rp" > "$DEV/recomp_algorithm" 2>/dev/null \
                || echo "schema-zram-start: recompression $a not supported"
            rp=$((rp + 1))
        fi
    done
fi
echo "$zdisk" > "$DEV/disksize"
[ "$zlimit" = 0 ] || echo "$zlimit" > "$DEV/mem_limit" 2>/dev/null || true
mkswap /dev/zram0 >/dev/null 2>&1
swapon -p "$prio" /dev/zram0
