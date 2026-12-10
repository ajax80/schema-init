#!/bin/sh
# schema-binfmt-apply registers binfmt.d handlers like systemd-binfmt.
set -e
cd "$(dirname "$0")/.."
T=$(mktemp -d)
pid=
trap '[ -z "$pid" ] || kill $pid 2>/dev/null; rm -rf "$T"' EXIT
mkdir -p "$T/etc" "$T/usr" "$T/bm"
mkfifo "$T/bm/register"
( while :; do cat "$T/bm/register" >> "$T/log"; echo >> "$T/log"; done ) &
pid=$!
fail=0
ok() { if eval "$2"; then echo "  ok  $1"; else echo "  FAIL $1"; cat "$T/log" "$T/status" 2>/dev/null; fail=1; fi; }

printf ':qemu-arm:M::\\x7fELF:\\xff:/usr/bin/qemu-arm-static:F\n# comment\n; also\n\n' > "$T/usr/qemu-arm.conf"
printf ':qemu-x:M::abc:ff:/usr/bin/qemu-x-usr:F\n' > "$T/usr/qemu-x.conf"
printf ':qemu-x:M::abc:ff:/usr/bin/qemu-x-etc:F\n' > "$T/etc/qemu-x.conf"
ln -s /dev/null "$T/etc/qemu-masked.conf"
printf ':qemu-masked:M::abc:ff:/usr/bin/nope:F\n' > "$T/usr/qemu-masked.conf"
out=$(SCHEMA_BINFMT_DIRS="$T/etc $T/usr" SCHEMA_BINFMT_MNT="$T/bm" sh scripts/schema-binfmt-apply)
sleep 0.3
ok "existing entries flushed first" '[ "$(cat "$T/bm/status")" = -1 ]'
ok "comments and blanks skipped; two handlers registered" 'echo "$out" | grep -qx "schema-binfmt-apply: 2 registered"'
ok "name order" '[ "$(grep -c . "$T/log")" = 2 ] && grep -n qemu-arm "$T/log" | grep -q "^1:"'
ok "/etc overrides /usr/lib by name" 'grep -q qemu-x-etc "$T/log" && ! grep -q qemu-x-usr "$T/log"'
ok "masked (/dev/null) file skipped" '! grep -q nope "$T/log"'

rm -rf "$T/etc"/* "$T/usr"/*
out=$(SCHEMA_BINFMT_DIRS="$T/etc $T/usr" SCHEMA_BINFMT_MNT="$T/bm" sh scripts/schema-binfmt-apply)
ok "no binfmt.d files: nothing touched, silent" '[ -z "$out" ]'
exit $fail
