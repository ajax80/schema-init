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
DEV=${SCHEMA_ZRAM_DEV:-/sys/block/zram0}
# compression-algorithm's trailing "(params)" group, for the recompress timer
TRIGGER=${SCHEMA_ZRAM_TRIGGER:-/run/schema-zram-recompress}

# Timer mode (zram-recompress.svc): only when the config named recompression
# algorithms. Recompresses with the config's trigger params (default
# type=idle: pages untouched since the last run), then marks everything idle.
if [ "${1:-}" = recompress ]; then
    [ -e "$DEV/recomp_algorithm" ] && grep -q '\[' "$DEV/recomp_algorithm" 2>/dev/null \
        && [ "$(cat "$DEV/disksize")" != "0" ] || exit 0
    t=$(cat "$TRIGGER" 2>/dev/null)
    echo "${t:-type=idle}" > "$DEV/recompress" 2>/dev/null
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
        FNR == 1 { sec = "" }   # a drop-in starts outside any section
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

# Sets none (the reason there is no device, empty when there is one), zdisk,
# zlimit, prio and algo. No subshell, no eval: config values stay data.
plan() {
    none= zdisk= zlimit=0 prio=100 algo=
    for w in $(cat "$CMDLINE" 2>/dev/null); do
        case "$w" in systemd.zram=0|systemd.zram=no|systemd.zram=false) none="systemd.zram=0"; return ;; esac
    done
    kv=$(read_zram0)
    if [ "$kv" = none ]; then
        # SCHEMA_ZRAM_DISKSIZE in the .svc is the owner's explicit choice too
        if [ -n "${SCHEMA_ZRAM_DISKSIZE:-}" ]; then
            zdisk=$SCHEMA_ZRAM_DISKSIZE zlimit=${SCHEMA_ZRAM_MEM_LIMIT:-0}
            return
        fi
        none="no [zram0] in zram-generator config"
        return
    fi
    get() { printf '%s\n' "$kv" | sed -n "s/^$1=//p" | tail -1; }
    fst=$(get fs-type)
    [ -z "$fst" ] || [ "$fst" = swap ] || { none="fs-type=$fst is not supported here"; return; }
    if printf '%s\n' "$kv" | grep -q '^zram-size='; then sz=$(get zram-size); else sz='min(ram / 2, 4096)'; fi
    [ -n "$sz" ] || { none="zram-size is empty"; return; }
    mib=$(size_expr "$sz" $((ram_kb / 1024)))
    [ -n "$mib" ] || { none="zram-size '$sz' not understood"; return; }
    zdisk=$(awk -v m="$mib" 'BEGIN { printf "%d", m * 1048576 }')
    [ "$zdisk" -gt 0 ] || { none="zram-size is 0"; return; }
    rl=$(get zram-resident-limit)
    [ -z "$rl" ] || { m=$(size_expr "$rl" $((ram_kb / 1024))); [ -z "$m" ] || zlimit=$(awk -v m="$m" 'BEGIN { printf "%d", m * 1048576 }'); }
    zdisk=${SCHEMA_ZRAM_DISKSIZE:-$zdisk}
    zlimit=${SCHEMA_ZRAM_MEM_LIMIT:-$zlimit}
    algo=$(get compression-algorithm)
    p=$(get swap-priority); prio=${p:-100}
}

# compression-algorithm, as zram-generator reads it: "zstd(level=3) lz4 (type=huge)"
# is algorithms each with optional attached (params), then an optional
# free-standing (params) for the recompress trigger. One line each:
# "A name params" or "T params".
algos() {
    printf '%s\n' "$1" | awk '{
        s = $0; n = length(s); i = 1
        while (i <= n) {
            c = substr(s, i, 1)
            if (c ~ /[ \t]/) { i++; continue }
            if (c == "(") { j = index(substr(s, i), ")"); if (!j) j = n - i + 2; print "T " substr(s, i + 1, j - 2); i += j; continue }
            name = ""
            while (i <= n && substr(s, i, 1) !~ /[ \t(]/) { name = name substr(s, i, 1); i++ }
            prm = ""
            if (substr(s, i, 1) == "(") { j = index(substr(s, i), ")"); if (!j) j = n - i + 2; prm = substr(s, i + 1, j - 2); i += j }
            print "A " name " " prm
        }
    }'
}

plan
if [ -n "${SCHEMA_ZRAM_SIZES_ONLY:-}" ]; then
    if [ -n "$none" ]; then echo "none ($none)"
    else printf 'disksize=%s mem_limit=%s prio=%s algo=%s\n' "$zdisk" "$zlimit" "$prio" "${algo:--}"; fi
    exit 0
fi
if [ -n "$none" ]; then
    echo "schema-zram-start: no zram device: $none"
    case "$none" in "no [zram0]"*)
        echo "schema-zram-start: for zram swap install zram-generator-defaults, write [zram0] to /etc/systemd/zram-generator.conf, or set SCHEMA_ZRAM_DISKSIZE in the .svc" ;;
    esac
    exit 0
fi

[ -n "${SCHEMA_ZRAM_DEV:-}" ] || modprobe zram num_devices=1 2>/dev/null || true
[ -d "$DEV" ] || exit 0
# already configured (disksize nonzero)? leave it be: reconfiguring a live
# device fails EBUSY.
[ "$(cat "$DEV/disksize" 2>/dev/null)" != "0" ] && exit 0
# comp_algorithm before disksize; unset keeps the kernel default, as under
# zram-generator. Later algorithms are recompression ones, priority 1, 2, ...;
# per-algorithm params go to algorithm_params by the same priority.
rm -f "$TRIGGER"
if [ -n "$algo" ]; then
    rp=0
    algos "$algo" | while read -r kind a prm; do
        if [ "$kind" = T ]; then
            printf '%s\n' "$a${prm:+ $prm}" > "$TRIGGER"
            continue
        fi
        if [ $rp = 0 ]; then
            echo "$a" > "$DEV/comp_algorithm" 2>/dev/null || echo "schema-zram-start: compression $a not supported, kernel default kept"
        else
            echo "algo=$a priority=$rp" > "$DEV/recomp_algorithm" 2>/dev/null \
                || echo "schema-zram-start: recompression $a not supported"
        fi
        [ -z "$prm" ] || echo "priority=$rp $prm" > "$DEV/algorithm_params" 2>/dev/null \
            || echo "schema-zram-start: $a ($prm) not accepted"
        rp=$((rp + 1))
    done
fi
echo "$zdisk" > "$DEV/disksize"
[ "$zlimit" = 0 ] || echo "$zlimit" > "$DEV/mem_limit" 2>/dev/null || true
mkswap /dev/zram0 >/dev/null 2>&1
swapon -p "$prio" /dev/zram0
