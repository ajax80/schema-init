#!/bin/sh
# create --pin --json, arm --id and delete --uuid act on one exact snapshot (#701)
cd "$(dirname "$0")/.." || exit 1
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
rc=0
fail() { echo "FAIL: $*"; rc=1; }
mkdir "$T/bin"
stub() { printf '#!/bin/sh\n%s\n' "$2" > "$T/bin/$1"; chmod 755 "$T/bin/$1"; }
stub id 'echo 0'
stub findmnt 'case "$*" in *FSTYPE*) echo btrfs ;; *"-T "*) [ -z "$FAIL_FIND" ] || exit 1; case "$*" in *"/home") echo "/dev/fake[/${ON_HOME:-home}]" ;; *) echo "/dev/fake[/${ON:-root}]" ;; esac ;; *"SOURCE /home") echo "/dev/fake[/${ON:-}${ON:+-}home]" ;; *SOURCE*) echo "/dev/fake[/${ON:-root}]" ;; *) exit 1 ;; esac'
stub mktemp 'echo '"$T"'/top'
stub mount 'exit 0'
stub umount 'exit 0'
stub rmdir 'exit 0'
stub schema-bootok 'exit 0'
stub schema-ctl 'echo "$*" >> '"$T"'/ctl'
stub grubby 'printf "%s\n" "kernel=\"/boot/vmlinuz-1\"" "initrd=\"/boot/initramfs-1.img\"" "args=\"ro rootflags=subvol=root quiet\"" "root=\"UUID=x\""'
stub grub2-editenv 'case "$2" in list) [ -z "$FAIL_LIST" ] && cat '"$T"'/grubenv 2>/dev/null ;; *) shift; echo "$*" >> '"$T"'/editenv; [ "$1" = unset ] || [ -n "$LOSE_WRITES" ] || echo "$2" >> '"$T"'/grubenv; [ -e '"$T"'/no_block ] || echo env_block=512+1 >> '"$T"'/grubenv; if [ -n "$LOSE_BLOCK" ] && [ "$2" = boot_success=0 ]; then sed -i "/^env_block=/d" '"$T"'/grubenv; fi ;; esac'
# show prints the other UUIDs as the real one does
stub btrfs 'case "$2" in
snapshot) [ "$3" = "$FAIL_SNAP" ] && exit 1; mkdir -p "$4/etc" && printf "x / btrfs subvol=root 0 0\n" > "$4/etc/fstab" ;;
delete) case "$3" in *"${FAIL_DEL:-//}") exit 1 ;; esac; rm -r "$3" ;;
show) [ -z "$FAIL_SHOW" ] || exit 1; [ -d "$3" ] || exit 1; printf "%s\n\tName: \t\tx\n\tUUID: \t\t\taaaa-%s\n\tParent UUID: \t\tpppp\n\tReceived UUID: \t\t-\n" x "$(basename "$3")" ;;
esac'

export SCHEMA_SNAP_ENTRIES=$T/entries SCHEMA_GRUBENV=$T/grubenv SCHEMA_SNAP_LOCK=$T/lock SCHEMA_SNAP_BOOT=$T/boot
export SCHEMA_GRUBCFG=$T/grub.cfg SCHEMA_SNAP_RAIL=$T/rail
A=schema-snap-20261101-000000-a B=schema-snap-20261102-000000-b C=schema-snap-20261103-000000-c D=schema-snap-20261104-000000-d
setup() {
    rm -rf "$T/top" "$T/entries" "$T/boot" "$T/rail" "$T/ctl" "$T/editenv" "$T/grubenv"
    mkdir "$T/top" "$T/entries" "$T/boot" "$T/rail"
    for s in $A $B $C $D; do
        mkdir "$T/top/$s" "$T/top/$s-home" "$T/boot/$s"
        printf 'title %s\noptions root=UUID=x ro rootflags=subvol=%s quiet\n' "$s" "$s" > "$T/entries/$s.conf"
    done
    echo 'set default="${schema_fallback_id}"' > "$T/grub.cfg"
    : > "$T/rail/schema-bootok.svc"
    : > "$T/grubenv"
}
snap() { PATH=$T/bin:$PATH bash scripts/schema-snapshot "$@" > "$T/out" 2> "$T/err"; }
there() { [ -d "$T/top/$1" ] && [ -d "$T/top/$1-home" ] && [ -e "$T/entries/$1.conf" ]; }
gone() { [ ! -e "$T/top/$1" ] && [ ! -e "$T/top/$1-home" ] && [ ! -e "$T/entries/$1.conf" ] && [ ! -e "$T/boot/$1" ]; }
all() { cat "$T/out" "$T/err"; }

# create --json: one line that names both subvolumes; nothing pruned; pinned
setup; snap create --no-prune --pin --json t || fail "json: exit $?: $(all)"
[ "$(wc -l < "$T/out")" = 1 ] || fail "json: stdout is not one line: $(cat "$T/out")"
get() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$T/out" "$1" 2>&1; }
N=$(get name)
case "$N" in schema-snap-*-t) ;; *) fail "json: name $N" ;; esac
[ "$(get root_uuid)" = "aaaa-$N" ] || fail "json: root_uuid $(get root_uuid)"
[ "$(get home_name)" = "$N-home" ] || fail "json: home_name $(get home_name)"
[ "$(get home_uuid)" = "aaaa-$N-home" ] || fail "json: home_uuid $(get home_uuid)"
grep -qxF "$N" "$T/top/schema-snapshot-pins" 2>/dev/null || fail "json: not pinned"
there "$N" || fail "json: snapshot or entry missing"
for s in $A $B $C $D; do there $s || fail "--no-prune: $s gone"; done

# without flags: as before, pruned to KEEP and not pinned
setup; snap create t || fail "plain: exit $?: $(all)"
grep -q '^created: schema-snap-.*-t (+ schema-snap-.*-t-home) -> ' "$T/out" || fail "plain: $(cat "$T/out")"
gone $A || fail "plain: oldest kept"
there $D || fail "plain: newest old one pruned"
[ ! -e "$T/top/schema-snapshot-pins" ] || fail "plain: pinned"

# a label the JSON can't hold as is
setup; snap create --json 'a"b' && fail "bad label: exited 0"
[ ! -s "$T/out" ] || fail "bad label: wrote stdout"
snap create --prune-not t && fail "unknown option: exited 0"

# /home can't be snapshotted: no half-made snapshot, no JSON, no pin
setup; FAIL_SNAP=/home snap create --no-prune --pin --json t && fail "home fails: exited 0"
[ ! -s "$T/out" ] || fail "home fails: wrote stdout"
[ ! -e "$T/top/schema-snapshot-pins" ] || fail "home fails: pinned"
ls -d "$T"/top/*-t "$T"/entries/*-t.conf 2>/dev/null | grep -q . && fail "home fails: left $(ls "$T/top")"
there $A || fail "home fails: another snapshot went"

# a pin outlives prune and delete, until unpin
pin() { echo "$1" > "$T/top/schema-snapshot-pins"; }
setup; pin $A; SCHEMA_SNAP_KEEP=1 snap create x || fail "pin: exit $?: $(all)"
there $A || fail "pin: pruned"
grep -qxF "kept: $A (pinned)" "$T/out" || fail "pin: not reported: $(cat "$T/out")"
gone $B || fail "pin: b kept"
snap delete $A && fail "delete pinned: exited 0"
all | grep -q pinned || fail "delete pinned: $(all)"
there $A || fail "delete pinned: went"
snap unpin $A || fail "unpin: exit $?: $(all)"
snap delete $A || fail "delete unpinned: exit $?: $(all)"
gone $A || fail "delete unpinned: kept"

# arm --id: the named one, counter last (a crash before it leaves the box unarmed)
setup; snap arm --id $B 3 || fail "arm --id: exit $?: $(all)"
[ "$(cat "$T/editenv")" = "set schema_fallback_id=$B
set boot_success=0
set boot_counter=3" ] || fail "arm --id: wrote $(cat "$T/editenv")"
setup; snap arm 3 || fail "arm: exit $?: $(all)"
grep -qx "set schema_fallback_id=$D" "$T/editenv" || fail "arm: not the newest: $(cat "$T/editenv")"

# on btrfs GRUB counts only in the env_block, which an older grub2-editenv doesn't add
setup; : > "$T/no_block"; snap arm --id $B 3 && fail "no env_block: exited 0"
all | grep -q 'not armed: GRUB' || fail "no env_block: $(all)"
grep -q boot_counter "$T/editenv" && fail "no env_block: counter written"
rm "$T/no_block"
setup; LOSE_BLOCK=1 snap arm --id "$B" 3 && fail "lost env_block: armed"
grep -q boot_counter "$T/editenv" && fail "lost env_block: counter written"

refused() {
    [ ! -e "$T/editenv" ] || fail "$1: wrote $(cat "$T/editenv")"
}
setup; echo boot_counter=2 > "$T/grubenv"
snap arm --id $B 3 && fail "armed: exited 0"
all | grep -q 'already armed' || fail "armed: $(all)"
snap arm --force --id $B 3 && fail "armed --force: exited 0"
refused armed
# what a finished guard leaves behind
setup; printf 'schema_fallback_id=%s\nboot_counter=\n' $A > "$T/grubenv"
snap arm --id $B 3 || fail "stale fallback id: exit $?: $(all)"

setup; snap arm --id schema-snap-20261109-000000-z 3 && fail "no entry: exited 0"; refused "no entry"
setup; sed -i "s/subvol=$B/subvol=$B-home/" "$T/entries/$B.conf"
snap arm --id $B 3 && fail "wrong rootflags: exited 0"; refused "wrong rootflags"
setup; snap arm 3 --id && fail "--id alone: exited 0"
all | grep -q usage || fail "--id alone: $(all)"
[ ! -e "$T/ctl" ] || fail "--id alone: verify ran"
refused "--id alone"

# delete --uuid: both must match before either goes
setup
snap delete --uuid aaaa-$B - $B && fail "partial delete accepted unexpected home"
there $B || fail "partial delete removed an existing pair"
rmdir "$T/top/$B-home"
snap delete --uuid wrong - $B && fail "partial delete accepted wrong root"
[ -d "$T/top/$B" ] || fail "partial delete removed wrong root"
snap delete --uuid aaaa-$B - $B || fail "partial root delete refused"
gone $B || fail "partial root delete left files"
setup; snap delete --uuid aaaa-$B aaaa-$B-home $B || fail "delete --uuid: exit $?: $(all)"
gone $B || fail "delete --uuid: something left"
for bad in "nope aaaa-$C-home" "aaaa-$C nope"; do
    setup; snap delete --uuid $bad $C && fail "delete --uuid $bad: exited 0"
    there $C || fail "delete --uuid $bad: something went"
done
setup; rm -r "$T/top/$C-home"; snap delete --uuid aaaa-$C aaaa-$C-home $C && fail "home missing: exited 0"
[ -d "$T/top/$C" ] && [ -e "$T/entries/$C.conf" ] || fail "home missing: something went"
setup; pin $C; snap delete --uuid aaaa-$C aaaa-$C-home $C && fail "uuid pinned: exited 0"
there $C || fail "uuid pinned: went"
setup; echo "schema_fallback_id=$C" > "$T/grubenv"
snap delete --uuid aaaa-$C aaaa-$C-home $C && fail "uuid armed: exited 0"
there $C || fail "uuid armed: went"
setup; FAIL_DEL=$C snap delete --uuid aaaa-$C aaaa-$C-home $C && fail "root stays: exited 0"
all | grep -q '^deleted:' && fail "root stays: says deleted"
there $C || fail "root stays: something went"
# the entry has no root any more
setup; FAIL_DEL=$C-home snap delete --uuid aaaa-$C aaaa-$C-home $C && fail "home stays: exited 0"
all | grep -q "$C-home" || fail "home stays: not named: $(all)"
[ ! -e "$T/entries/$C.conf" ] || fail "home stays: entry without a root kept"

# run again, it finishes what is left, and only that
snap delete --uuid aaaa-$C nope $C && fail "resume, wrong home: exited 0"
[ -d "$T/top/$C-home" ] || fail "resume, wrong home: went"
snap delete --uuid aaaa-$C aaaa-$C-home $C || fail "resume: exit $?: $(all)"
gone $C || fail "resume: something left"

# a failed create never touches what was there before, whichever part of the name is taken
stub date 'echo 20261101-000000'
for left in "$T/top/$A-home" "$T/entries/$A.conf" "$T/boot/$A"; do
    setup; mv "$left" "$T/keep"; rm -rf "$T/top/$A" "$T/top/$A-home" "$T/entries/$A.conf" "$T/boot/$A"; mv "$T/keep" "$left"
    FAIL_SNAP=/home snap create --no-prune a && fail "taken $left: exited 0"
    [ -e "$left" ] || fail "taken: $left deleted"
    [ ! -e "$T/top/$A" ] || fail "taken $left: snapshot made"
done
rm "$T/bin/date"
for bad in a/b 'a b' x-home; do setup; snap create "$bad" && fail "label '$bad': exited 0"; done

# a half can't be deleted on its own
setup; pin $A; snap delete $A-home && fail "delete -home: exited 0"
there $A || fail "delete -home: went"

# only --json needs the UUIDs
setup; FAIL_SHOW=1 snap create --no-prune t || fail "no uuid, plain: exit $?: $(all)"
setup; FAIL_SHOW=1 snap create --no-prune --json t && fail "no uuid, json: exited 0"
all | grep -q UUIDs || fail "no uuid, json: no reason: $(all)"
# the prune can't remove an old boot directory: the identity is printed all the same
setup; mkdir "$T/boot/$A/x"; : > "$T/boot/$A/x/y"; chmod 500 "$T/boot/$A/x"
snap create --json t; chmod 700 "$T/boot/$A/x"
[ "$(wc -l < "$T/out")" = 1 ] || fail "prune fails: no identity: $(all)"

# the system that is running, and its home, stay
setup; export ON=$A; SCHEMA_SNAP_KEEP=1 snap prune || fail "running: exit $?: $(all)"
there $A || fail "running: pruned"
snap delete $A && fail "running: delete exited 0"
there $A || fail "running: deleted"
unset ON

# verify judges the one it arms
setup; snap arm --id $B 3; grep -qx -- "verify --quiet --arming=$B" "$T/ctl" || fail "arm --id: verify judged $(cat "$T/ctl")"

# arm --id: unreadable grubenv, lost writes, a pending one-shot boot, a second rootflags
setup; FAIL_LIST=1 snap arm --id $B 3 && fail "list fails: exited 0"; refused "list fails"
setup; LOSE_WRITES=1 snap arm --id $B 3 && fail "lost writes: exited 0"
setup; echo next_entry=other > "$T/grubenv"; snap arm --id $B 3 && fail "next_entry: exited 0"; refused "next_entry"
# the file's stale copy comes first in the list, the block's value last
setup; printf 'next_entry=old\nenv_block=512+1\nnext_entry=\n' > "$T/grubenv"
snap arm --id $B 3 || fail "stale next_entry: exit $?: $(all)"
setup; sed -i 's/^options .*/& rootflags=subvol=root/' "$T/entries/$B.conf"
snap arm --id $B 3 && fail "two rootflags: exited 0"; refused "two rootflags"

# a pin list that can't be read stays as it is, and nothing is taken for unpinned
stub cat 'case "$*" in *schema-snapshot-pins) exit 1 ;; esac; exec /bin/cat "$@"'
setup; pin $A; snap create --no-prune --pin --json t && fail "pins unreadable, create: exited 0"
[ "$(/bin/cat "$T/top/schema-snapshot-pins")" = $A ] || fail "pins unreadable, create: list changed"
snap unpin $A && fail "pins unreadable, unpin: exited 0"
[ "$(/bin/cat "$T/top/schema-snapshot-pins")" = $A ] || fail "pins unreadable, unpin: list changed"
snap delete $A && fail "pins unreadable, delete: exited 0"
SCHEMA_SNAP_KEEP=1 snap prune && fail "pins unreadable, prune: exited 0"
for s in $A $B $C $D; do there $s || fail "pins unreadable: $s went"; done
rm "$T/bin/cat"
setup; printf '%s\n' $A $B > "$T/top/schema-snapshot-pins"; snap unpin $A || fail "unpin one: $(all)"
[ "$(cat "$T/top/schema-snapshot-pins")" = $B ] || fail "unpin one: left $(cat "$T/top/schema-snapshot-pins")"

# a path is not a name
setup; pin $A
for bad in "$B/../$A" "$B/" "schema-snap-/../$A"; do
    snap delete "$bad" && fail "delete '$bad': exited 0"
    snap delete --uuid aaaa-$A aaaa-$A-home "$bad" && fail "delete --uuid '$bad': exited 0"
    snap unpin "$bad" && fail "unpin '$bad': exited 0"
    snap arm --id "$bad" 3 && fail "arm --id '$bad': exited 0"
done
refused "arm --id path"
for s in $A $B; do there $s || fail "path: $s went"; done

# a pin holds even when grep doesn't work, and matches whole names only
stub grep 'case "$1" in -*x*) exit 2 ;; esac; exec /bin/grep "$@"'
setup; pin $A; snap delete $A && fail "grep fails: exited 0"
there $A || fail "grep fails: pinned snapshot went"
rm "$T/bin/grep"
setup; pin $A-more; snap delete $A || fail "longer pin: exit $?: $(all)"
# two names in one argument
setup; printf '%s\n' $A $B > "$T/top/schema-snapshot-pins"
snap unpin "$A
$B" && fail "two lines: exited 0"
[ "$(wc -l < "$T/top/schema-snapshot-pins")" = 2 ] || fail "two lines: list changed"

# what is running, or armed, can't be told: nothing goes
setup; for what in FAIL_FIND FAIL_LIST; do
    export $what=1
    snap delete $A && fail "$what: delete exited 0"
    SCHEMA_SNAP_KEEP=1 snap prune && fail "$what: prune exited 0"
    unset $what
    for s in $A $B $C $D; do there $s || fail "$what: $s went"; done
done
# only the snapshot's home is mounted
setup; ON_HOME=$A-home snap delete $A && fail "home running: exited 0"
there $A || fail "home running: went"

setup
printf 'schema_fallback_id=%s\nboot_counter=3\n' "$A" > "$T/grubenv"
snap disarm --id "$B" && fail "wrong guard disarmed"
[ ! -s "$T/editenv" ] || fail "wrote to another guard"
snap disarm --id "$A" || fail "matching guard refused"
grep -qx 'unset boot_counter' "$T/editenv" || fail "counter not cleared"
setup
printf 'schema_fallback_id=%s\nboot_counter=2\n' "$A" > "$T/grubenv"
snap disarm --id "$A" && fail "unexpected counter accepted"
snap disarm --id "$A" 1 && fail "counter mismatch accepted"
snap disarm --id "$B" 2 && fail "foreign spent guard accepted"
[ ! -s "$T/editenv" ] || fail "changed a mismatched guard"
snap disarm --id "$A" 2 || fail "matching spent guard refused"
[ $rc = 0 ] && echo "snapshot_identity: ok"
exit $rc
