#!/bin/sh
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export SCHEMA_PASSWD="$tmp/passwd" SCHEMA_GROUP="$tmp/group" PATH="$tmp:$PATH" LOG="$tmp/calls"
printf '%s\n' root:x:0:0::: "" garbage liveuser:x:1000:1000::: second:x:1001:1001::: nobody:x:65534:65534::: > "$SCHEMA_PASSWD"
printf '%s\n' audio:x:1: video:x:2: input:x:3: > "$SCHEMA_GROUP"
printf '%s\n' '#!/bin/sh' 'echo "$*" >> "$LOG"' 'exit 1' > "$tmp/usermod"
chmod +x "$tmp/usermod"
sh distros/fedora-installer/rail/scripts/schema-desktop-groups.sh 2>"$tmp/err"
test "$(cat "$LOG")" = "-aG video,input,audio liveuser"
test ! -s "$tmp/err"
: > "$LOG"
printf '%s\n' root:x:0:0::: nobody:x:65534:65534::: > "$SCHEMA_PASSWD"
sh distros/fedora-installer/rail/scripts/schema-desktop-groups.sh
test ! -s "$LOG"
