#!/bin/sh
# zram follows zram-generator's own configuration (inherit host policy):
# precedence, drop-ins, size expressions, systemd.zram=0, env overrides.
set -e
cd "$(dirname "$0")/.."
fail=0
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
mkdir -p "$T/etc" "$T/usr" "$T/etc/zram-generator.conf.d" "$T/usr/zram-generator.conf.d"
: > "$T/cmdline"

# script ram_kb expected [env...]; conf dirs $T/etc then $T/usr
check() {
    s=$1 r=$2 want=$3; shift 3
    got=$(env SCHEMA_ZRAM_SIZES_ONLY=1 SCHEMA_ZRAM_RAM_KB="$r" SCHEMA_ZRAM_CONF_DIRS="$T/etc $T/usr" \
          SCHEMA_CMDLINE="$T/cmdline" "$@" sh "$s")
    if [ "$got" = "$want" ]; then echo "  ok  $name"; else echo "  FAIL $name ($s): got '$got' want '$want'"; fail=1; fi
}
reset() { rm -f "$T"/etc/zram-generator.conf "$T"/usr/zram-generator.conf "$T"/*/zram-generator.conf.d/*; : > "$T/cmdline"; }

for s in scripts/zram-swap.sh distros/fedora-installer/rail/scripts/schema-zram-start.sh; do
    reset
    name="no config: no device"
    check $s 4000000 "none (no [zram0] in zram-generator config)"

    # Fedora's zram-generator-defaults
    printf '[zram0]\nzram-size = min(ram, 8192)\n' > "$T/usr/zram-generator.conf"
    name="Fedora defaults, 3.8 GB: RAM-sized, kernel default algorithm, prio 100"
    check $s 3825068 "disksize=3916431360 mem_limit=0 prio=100 algo=-"
    name="Fedora defaults, 16 GB: capped at 8 GiB"
    check $s 16000000 "disksize=8589934592 mem_limit=0 prio=100 algo=-"
    name="env overrides from the .svc still win"
    check $s 3825068 "disksize=1G mem_limit=256M prio=100 algo=-" SCHEMA_ZRAM_DISKSIZE=1G SCHEMA_ZRAM_MEM_LIMIT=256M

    printf 'systemd.zram=0 quiet\n' > "$T/cmdline"
    name="systemd.zram=0: no device"
    check $s 3825068 "none (systemd.zram=0)"
    : > "$T/cmdline"

    : > "$T/etc/zram-generator.conf"
    name="empty /etc file overrides /usr/lib: no device"
    check $s 3825068 "none (no [zram0] in zram-generator config)"

    printf '[zram0]\nzram-size = ram / 2\ncompression-algorithm = zstd lz4 (type=huge)\nswap-priority = 50\n' > "$T/etc/zram-generator.conf"
    name="/etc config: ram / 2, algorithms, priority"
    check $s 4194304 "disksize=2147483648 mem_limit=0 prio=50 algo=zstd lz4 (type=huge)"

    rm -f "$T/etc/zram-generator.conf"
    printf '[zram0]\nzram-size = 2048\n' > "$T/usr/zram-generator.conf.d/10-size.conf"
    printf '[zram0]\nzram-size = 1024\n' > "$T/etc/zram-generator.conf.d/10-size.conf"
    printf '[zram0]\ncompression-algorithm = lzo-rle\n' > "$T/usr/zram-generator.conf.d/20-algo.conf"
    name="drop-ins: /etc overrides /usr/lib by name, applied in name order"
    check $s 4194304 "disksize=1073741824 mem_limit=0 prio=100 algo=lzo-rle"

    reset
    printf '[zram0]\n' > "$T/usr/zram-generator.conf"
    name="[zram0] without zram-size: generator default min(ram / 2, 4096)"
    check $s 16000000 "disksize=4294967296 mem_limit=0 prio=100 algo=-"
    printf '[zram0]\nzram-size = max(512, (ram - 1024) * 3 / 4)\nzram-resident-limit = ram / 4\n' > "$T/usr/zram-generator.conf"
    name="nested expression and resident limit"
    check $s 4194304 "disksize=2415919104 mem_limit=1073741824 prio=100 algo=-"
    printf '[zram0]\nzram-size = ram ** 2\n' > "$T/usr/zram-generator.conf"
    name="expression not understood: no device, said so"
    check $s 4194304 "none (zram-size 'ram ** 2' not understood)"
    printf '[zram1]\nzram-size = ram\n' > "$T/usr/zram-generator.conf"
    name="only [zram1]: no device here"
    check $s 4194304 "none (no [zram0] in zram-generator config)"
    printf '[zram0]\nfs-type = ext4\n' > "$T/usr/zram-generator.conf"
    name="fs-type other than swap: not supported, no device"
    check $s 4194304 "none (fs-type=ext4 is not supported here)"
done

# the two copies are one script
cmp -s scripts/zram-swap.sh distros/fedora-installer/rail/scripts/schema-zram-start.sh \
    || { echo "  FAIL scripts/zram-swap.sh and rail schema-zram-start.sh differ"; fail=1; }
# policy is the owner's: no sysctl and no zswap writes
if grep -nE '^[^#]*(sysctl|zswap)' scripts/zram-swap.sh; then echo "  FAIL zram script changes host policy"; fail=1; fi
exit $fail
