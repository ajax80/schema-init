#!/bin/sh
# schema-machine-id gives a box with no usable /etc/machine-id one, as systemd
# does at first boot; libdbus aborts on "uninitialized"
set -eu
t=$(mktemp -d); trap 'rm -rf "$t"' EXIT
f=$t/machine-id
hex='^[0-9a-f]\{32\}$'
for seed in uninitialized "" missing; do
    rm -f "$f"
    if [ "$seed" = missing ]; then :; else printf '%s\n' "$seed" > "$f"; fi
    SCHEMA_MACHINE_ID=$f sh scripts/schema-machine-id
    grep -q "$hex" "$f" || { echo "FAIL: '$seed' not replaced: $(cat "$f")"; exit 1; }
done
rm -f "$f"; printf '0123456789abcdef0123456789abcdef\n' > "$f"
SCHEMA_MACHINE_ID=$f sh scripts/schema-machine-id
[ "$(cat "$f")" = 0123456789abcdef0123456789abcdef ] || { echo "FAIL: valid id changed"; exit 1; }
echo "test_machine_id: ok"
