#!/bin/sh
# schema-ctl verify end to end, unprivileged: every path from SCHEMA_VERIFY_* env
# to fixtures made here; the mount+chroot inspection replaced by a stub that
# emits root_inspect's records and a canned --check report.
set -u
cd "$(dirname "$0")/.."
TD=${TESTDIR:-$PWD/build/test}
# the SCHEMA_VERIFY_* overrides exist only in a -DSCHEMA_VERIFY_TESTHOOKS build
CTL=${1:-$TD/schema-ctl-testhooks}
[ -x "$CTL" ] || { echo "FAIL verify_cli: no $CTL"; exit 1; }
[ -x ./schema-ctl ] || { echo "FAIL verify_cli: no ./schema-ctl"; exit 1; }
mkdir -p "$TD"
# under TESTDIR, not /tmp: the state dir refuses a tmpfs
T=$TD/vc
rm -rf "$T"
mkdir -p "$T"
trap 'chmod -R u+rwx "$T" 2>/dev/null; [ -n "${KEEP:-}" ] || rm -rf "$T"' EXIT
umask 022
# VC_CONT=1: report every failing check, not just the first (to list what an older build gets wrong)
failed=0
fail() {
    echo "FAIL verify_cli: $*"
    [ -n "${VC_CONT:-}" ] && { failed=1; return; }
    [ -f "$T/out" ] && sed 's/^/  | /' "$T/out"
    exit 1
}

PU=3e078549-8379-4ae4-9ae3-bacc2ea36956
mkdir -p "$T/dev/disk/by-partuuid" "$T/dev/disk/by-uuid" "$T/bls" "$T/state" "$T/fx" "$T/esp/EFI/fedora"
: > "$T/dev/nvme0n1p3"
ln -s ../../nvme0n1p3 "$T/dev/disk/by-partuuid/$PU"
ln -s ../../nvme0n1p3 "$T/dev/disk/by-uuid/aaaa-1111"
cp tests/fixtures/verify/inspect-stub.sh "$T/inspect"
chmod 755 "$T/inspect"

entry() { # id subvol [extra option words]
    printf 'title %s\nversion 7.2.11\nlinux /%s/boot/vmlinuz-7.2.11\noptions root=PARTUUID=%s ro rootflags=subvol=%s init=/sbin/schema-init%s\ngrub_class fedora\n' \
        "$1" "$2" "$PU" "$2" "${3:+ $3}" > "$T/bls/$1.conf"
}
entry m-7.2.11 root
entry schema-snap-20261118-175630-post-bootfix schema-snap-20261118-175630-post-bootfix
entry schema-snap-20261011-200415-post-update schema-snap-20261011-200415-post-update
printf 'saved_entry=m-7.2.11\nschema_fallback_id=schema-snap-20261118-175630-post-bootfix\n' > "$T/grubenv"
cp tests/fixtures/verify/boot/grub-real.cfg "$T/grub.cfg"
printf 'search --no-floppy --fs-uuid --set=dev 1\nset prefix=($dev)/root/boot/grub2\nconfigfile $prefix/grub.cfg\n' > "$T/esp/EFI/fedora/grub.cfg"
printf 'UUID=aaaa-1111 / btrfs subvol=root 0 0\ntmpfs /tmp tmpfs defaults 0 0\n' > "$T/fstab"
: > "$T/kmsg"

HDR="schema-verify-baseline v1
binary_version=0.4.29
cmdline.init=/sbin/schema-init
cmdline.root=PARTUUID=$PU
cmdline.rootflags=subvol=root
hardening_default=on
svc_dir=/etc/schema-init/services"
report() { # file, then service lines
    f=$1; shift
    { printf '%s\n' "$HDR"; printf '%s\n' "$@"; } > "$f"
}
GOOD="a.exec=/bin/true
schema-bootok.exec=/usr/bin/schema-bootok"
report "$T/fx/check.out" "$GOOD"
report "$T/state/baseline" "$GOOD"
: > "$T/state/established"
chmod 700 "$T/state"

export SCHEMA_VERIFY_DIR="$T/state" SCHEMA_VERIFY_GRUBENV="$T/grubenv" SCHEMA_VERIFY_BLS_DIR="$T/bls" \
    SCHEMA_VERIFY_GRUBCFG="$T/grub.cfg" SCHEMA_VERIFY_FSTAB="$T/fstab" SCHEMA_VERIFY_KMSG="$T/kmsg" \
    SCHEMA_VERIFY_DEVDIR="$T/dev" SCHEMA_VERIFY_ESP="$T/esp" SCHEMA_VERIFY_INSPECT="$T/inspect" \
    SCHEMA_VERIFY_CMDLINE_TXT="$T/no-cmdline.txt" VFX="$T/fx"

v() { "$CTL" verify "$@" > "$T/out" 2>&1; rc=$?; }
has() { grep -qF -- "$1" "$T/out"; }
expect() { [ "$rc" -eq "$1" ] || fail "$2: exit $rc, want $1"; }

# clean
v
expect 0 clean
has "Result: 0 fail, 0 change, 0 warn" || fail "clean: result line"
for s in "Next boot" Services "Ways back" Disks; do grep -qx "$s" "$T/out" || fail "clean: no section $s"; done
has "[PASS] actual next boot m-7.2.11" || fail "clean: actual entry"
has "[PASS] guard fallback schema-snap-20261118-175630-post-bootfix" || fail "clean: fallback entry"
has "[PASS] 09_schema_fallback is live" || fail "clean: live fallback"
has "[PASS] schema-bootok" || fail "clean: bootok"
grep -q '^\[FAIL\]\|^\[UNRESOLVED\]\|^\[CHANGE' "$T/out" && fail "clean: non-pass line"
# sections in the spec's order
[ "$(grep -x 'Next boot\|Services\|Ways back\|Disks' "$T/out" | tr '\n' ,)" = "Next boot,Services,Ways back,Disks," ] ||
    fail "clean: section order"

# --quiet: findings and the result only
v --quiet
expect 0 quiet
grep -q '^\[PASS\]\|^\[note\]\|^Next boot$' "$T/out" && fail "quiet: PASS/note/heading shown"
[ "$(wc -l < "$T/out")" -eq 1 ] && has "Result:" || fail "quiet: want only the result line"

# unaccepted CHANGE -> 2; --accept -> 0, [CHANGE accepted]; an edit after -> 2
report "$T/fx/check.out" "a.exec=/bin/false" "schema-bootok.exec=/usr/bin/schema-bootok"
v
expect 2 change
has "[CHANGE] exec  /bin/true → /bin/false" || fail "change: line"
has "1 change (not accepted)" || fail "change: result"
v --quiet
expect 2 change-quiet
has "[CHANGE] exec" || fail "change-quiet: CHANGE hidden"
v --accept
expect 0 accept
has "[CHANGE accepted] exec" && has "1 change (accepted)" || fail "accept: tag"
[ "$(stat -c %a "$T/state/accepted")" = 600 ] || fail "accept: mode"
v
expect 0 accepted-rerun
has "[CHANGE accepted]" || fail "accepted-rerun: tag"
report "$T/fx/check.out" "a.exec=/bin/sleep" "schema-bootok.exec=/usr/bin/schema-bootok"
v
expect 2 edit-after-accept
has "[CHANGE] exec  /bin/true → /bin/sleep" || fail "edit-after-accept: line"
report "$T/fx/check.out" "$GOOD"
rm -f "$T/state/accepted"

# a FAIL is never accepted
report "$T/fx/check.out" "a.exec=/bin/false" "schema-bootok.exec=/usr/bin/schema-bootok"
printf 'UUID=gone-0000 /home btrfs defaults 0 0\n' >> "$T/fstab"
v --accept
expect 1 accept-with-fail
[ -e "$T/state/accepted" ] && fail "accept-with-fail: accepted written"
has "[FAIL] /home — required btrfs device UUID=gone-0000 not present" || fail "accept-with-fail: disk line"
printf 'UUID=aaaa-1111 / btrfs subvol=root 0 0\ntmpfs /tmp tmpfs defaults 0 0\n' > "$T/fstab"
report "$T/fx/check.out" "$GOOD"

# the status file schema-doctor reads: only where SCHEMA_VERIFY_STATUS names it (the shipped
# build's /run/schema-init/verify-status), dir made if missing, rewritten on every run
ST=$T/st/verify-status
v
[ -e "$T/st" ] && fail "status: written with SCHEMA_VERIFY_STATUS unset"
report "$T/fx/check.out" "a.exec=/bin/false" "schema-bootok.exec=/usr/bin/schema-bootok"
printf 'UUID=gone-0000 /home btrfs defaults 0 0\n' >> "$T/fstab"
SCHEMA_VERIFY_STATUS=$ST v --quiet
expect 1 status-fail
grep -qx 'exit=1' "$ST" || fail "status-fail: no exit=1"
grep -Eqx 'ts=[0-9]+' "$ST" || fail "status-fail: no ts="
grep -q '^result=1 fail' "$ST" || fail "status-fail: no result="
grep -qx 'fail=/home — required btrfs device UUID=gone-0000 not present' "$ST" || fail "status-fail: no fail= line"
[ "$(stat -c %a "$ST")" = 644 ] || fail "status-fail: mode"
# fstab's \012 decodes to a newline in the mount point: it must not start a line of its own
printf 'UUID=gone-0001 /mnt/a\\012exit=0 btrfs defaults 0 0\n' >> "$T/fstab"
SCHEMA_VERIFY_STATUS=$ST v --quiet
expect 1 status-newline
grep -q '^fail=/mnt/a exit=0 ' "$ST" || fail "status-newline: no flattened fail= line"
grep -vEq '^(exit|ts|result|fail)=' "$ST" && fail "status-newline: a line outside the keys"
ls "$T/st" | grep -qv '^verify-status$' && fail "status: temp file left behind"
printf 'UUID=aaaa-1111 / btrfs subvol=root 0 0\ntmpfs /tmp tmpfs defaults 0 0\n' > "$T/fstab"
SCHEMA_VERIFY_STATUS=$ST v
expect 2 status-change
grep -qx 'exit=2' "$ST" && ! grep -q '^fail=' "$ST" || fail "status-change: want exit=2 and no fail="
SCHEMA_VERIFY_STATUS=$ST v --accept
expect 0 status-accept
grep -qx 'exit=0' "$ST" && grep -q '^result=.*(accepted)' "$ST" || fail "status-accept: want exit=0, accepted"
rm -f "$T/state/accepted"
report "$T/fx/check.out" "$GOOD"

# blank line before the fallback entry's last key: GRUB drops the rest -> 1
F=schema-snap-20261118-175630-post-bootfix
printf 'title x\nlinux /%s/boot/vmlinuz-7.2.11\ninitrd\noptions root=PARTUUID=%s ro rootflags=subvol=%s init=/sbin/schema-init\n' \
    "$F" "$PU" "$F" > "$T/bls/$F.conf"
v
expect 1 blank-fallback
has "[FAIL] guard fallback $F: blank line" || fail "blank-fallback: line"
v --quiet
has "[FAIL] guard fallback $F" || fail "blank-fallback: quiet"
# guard exhausted: the fallback is the actual next boot, its FAIL reported and counted once
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\nboot_counter=0\nboot_success=0\n' "$F" > "$T/grubenv"
v
expect 1 fallback-is-actual
[ "$(grep -c "^\[FAIL\] .*$F: blank line" "$T/out")" -eq 1 ] || fail "fallback-is-actual: FAIL not once"
has "Result: 1 fail" || fail "fallback-is-actual: count"
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\n' "$F" > "$T/grubenv"
entry "$F" "$F"

# an older snapshot entry broken: WARN only
printf 'title x\nlinux /y/boot/vmlinuz\n\noptions root=PARTUUID=%s\n' "$PU" > "$T/bls/schema-snap-20261011-200415-post-update.conf"
v
expect 0 other-snap
has "[WARN] schema-snap-20261011-200415-post-update: blank line" || fail "other-snap: line"
entry schema-snap-20261011-200415-post-update schema-snap-20261011-200415-post-update

# schema_fallback_id naming no entry -> 1
printf 'saved_entry=m-7.2.11\nschema_fallback_id=schema-snap-nope\n' > "$T/grubenv"
v
expect 1 fallback-unknown
has "[FAIL] schema_fallback_id=schema-snap-nope names no boot entry" || fail "fallback-unknown: line"
# guard exhausted with no fallback id: GRUB boots a menu position -> UNRESOLVED
printf 'saved_entry=m-7.2.11\nboot_counter=0\nboot_success=0\n' > "$T/grubenv"
v
expect 3 exhausted
has "[UNRESOLVED]" || fail "exhausted: no UNRESOLVED"
# next_entry: the one-shot is the actual next boot, saved_entry the normal one
printf 'saved_entry=m-7.2.11\nnext_entry=%s\nschema_fallback_id=%s\n' "$F" "$F" > "$T/grubenv"
v
expect 0 next-entry
has "[PASS] actual next boot $F" && has "[PASS] normal default m-7.2.11" || fail "next-entry: entries"
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\n' "$F" > "$T/grubenv"

# guard can't fire: fallback only in a comment -> 1
cp tests/fixtures/verify/boot/grub-comment.cfg "$T/grub.cfg"
v
expect 1 grubcfg-comment
has "[FAIL] 09_schema_fallback is not live" || fail "grubcfg-comment: line"
cp tests/fixtures/verify/boot/grub-real.cfg "$T/grub.cfg"

# GRUB_DEFAULT=0: the header sets default="0", so a stale saved_entry is not what boots;
# all three entries are version 7.2.11, so blscfg's tie-break by file name puts the newest snapshot first
sed 's/set default="${saved_entry}"/set default="0"/' tests/fixtures/verify/boot/grub-real.cfg > "$T/grub.cfg"
v
has "[PASS] actual next boot $F" || fail "default-0: actual is not menu position 0"
has "[PASS] actual next boot m-7.2.11" && fail "default-0: stale saved_entry taken"
# GRUB_DEFAULT=<title>: not an entry id verify can match
sed 's/set default="${saved_entry}"/set default="Fedora Linux (7.2.11)"/' tests/fixtures/verify/boot/grub-real.cfg > "$T/grub.cfg"
v
expect 3 default-title
has "[UNRESOLVED] actual next boot" || fail "default-title: not unresolved"
cp tests/fixtures/verify/boot/grub-real.cfg "$T/grub.cfg"

# a kernelopts longer than 255 (blakbox's is 270), init= at its end: read whole, never cut short
LONG=$(printf 'x%.0s' $(seq 1 300))
printf 'title m\nversion 7.2.11\nlinux /root/boot/vmlinuz-7.2.11\noptions $kernelopts\n' > "$T/bls/m-7.2.11.conf"
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\nkernelopts=root=PARTUUID=%s ro rootflags=subvol=root long=%s init=/sbin/schema-init\n' \
    "$F" "$PU" "$LONG" > "$T/grubenv"
v
expect 0 long-kernelopts
has "[PASS] actual next boot m-7.2.11: entry checks pass; init=/sbin/schema-init (schema-init)" || fail "long-kernelopts: init= lost"
entry m-7.2.11 root
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\n' "$F" > "$T/grubenv"

# $tuned_params: not in grubenv, but grub.cfg's 00_tuned sets it to "" at top level
entry m-7.2.11 root '$tuned_params'
v
expect 0 cfg-var
has "[PASS] actual next boot m-7.2.11: entry checks pass" || fail "cfg-var: entry not inspected"
# set in grubenv and in grub.cfg with different values: which one GRUB ends with depends on
# grub.cfg's order, which verify does not model
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\ntuned_params=root=PARTUUID=other\n' "$F" > "$T/grubenv"
v
expect 3 cfg-var-differ
has '[UNRESOLVED] actual next boot m-7.2.11: $tuned_params is set in both grubenv and grub.cfg with different values' ||
    fail "cfg-var-differ: line"
grep -q '^\[FAIL\]' "$T/out" && fail "cfg-var-differ: a FAIL from one of the two values"
# the same value in both: used
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\ntuned_params=\n' "$F" > "$T/grubenv"
v
expect 0 cfg-var-same
has "[PASS] actual next boot m-7.2.11: entry checks pass" || fail "cfg-var-same: entry not inspected"
# only in grubenv: used
entry m-7.2.11 root '$only_env'
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\nonly_env=quiet\n' "$F" > "$T/grubenv"
v
expect 0 env-var-only
has "[PASS] actual next boot m-7.2.11: entry checks pass" || fail "env-var-only: entry not inspected"
entry m-7.2.11 root
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\n' "$F" > "$T/grubenv"

# grub.cfg with more top-level sets than verify holds: the ones past the room are
# unknown, but only an entry whose options use one is unresolved
cp "$T/grub.cfg" "$T/grub.cfg.keep"
i=0; while [ $i -lt 24 ]; do printf 'set cfgpad%d=x\n' $i; i=$((i + 1)); done >> "$T/grub.cfg"
v
expect 0 cfg-overflow-unused
has "[PASS] actual next boot m-7.2.11: entry checks pass" || fail "cfg-overflow-unused: entry not inspected"
grep -q '^\[UNRESOLVED\]' "$T/out" && fail "cfg-overflow-unused: unresolved though no option uses a dropped name"
# a recorded one still expands
entry m-7.2.11 root '$cfgpad0'
v
expect 0 cfg-overflow-recorded
has "[PASS] actual next boot m-7.2.11: entry checks pass" || fail "cfg-overflow-recorded: entry not inspected"
# a dropped one is unknown
entry m-7.2.11 root '$cfgpad23'
v
expect 3 cfg-overflow-dropped
has '[UNRESOLVED] actual next boot m-7.2.11: grub.cfg sets $cfgpad23 past what verify holds; its value is unknown' ||
    fail "cfg-overflow-dropped: line"
grep -q '^\[PASS\] actual' "$T/out" && fail "cfg-overflow-dropped: PASS for the next boot"
# ...even when grubenv also sets it: grub.cfg's value may be the one GRUB ends with
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\ncfgpad23=quiet\n' "$F" > "$T/grubenv"
v
expect 3 cfg-overflow-dropped-env
has '[UNRESOLVED] actual next boot m-7.2.11: grub.cfg sets $cfgpad23 past what verify holds; its value is unknown' ||
    fail "cfg-overflow-dropped-env: grubenv's value used"
# exactly at verify's read limit (256 names): all seen, nothing unresolved for it
cp "$T/grub.cfg.keep" "$T/grub.cfg"
base=$(awk '/^set [A-Za-z_]+=/' "$T/grub.cfg" | sed 's/=.*//' | sort -u | wc -l)
i=0; while [ $i -lt $((256 - base)) ]; do printf 'set cfgpad%d=x\n' $i; i=$((i + 1)); done >> "$T/grub.cfg"
entry m-7.2.11 root
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\n' "$F" > "$T/grubenv"
v
grep -q 'top-level variables; ones past that are not seen' "$T/out" && fail "cfg-limit-exact: flagged though every name was read"
# past it: a name grub.cfg never got to read can't take grubenv's value
printf 'set cfgpad999=x\n' >> "$T/grub.cfg"
entry m-7.2.11 root '$cfgpad999'
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\ncfgpad999=quiet\n' "$F" > "$T/grubenv"
v
expect 3 cfg-limit-over
has "top-level variables; ones past that are not seen" || fail "cfg-limit-over: global line"
has '[UNRESOLVED] actual next boot m-7.2.11: grub.cfg sets $cfgpad999 past what verify holds; its value is unknown' ||
    fail "cfg-limit-over: grubenv's value used for a name past the limit"
mv "$T/grub.cfg.keep" "$T/grub.cfg"
entry m-7.2.11 root
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\n' "$F" > "$T/grubenv"

# env_block=: GRUB loads it after grubenv and its values win; here it holds a spent guard
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\nboot_success=1\nenv_block=512+1\n' "$F" > "$T/grubenv"
B='# GRUB Environment Block
boot_counter=0
boot_success=0
'
{ head -c $((512 * 512)) /dev/zero; printf '%s' "$B"; head -c $((512 - ${#B})) /dev/zero | tr '\0' '#'; } > "$T/envdev"
export SCHEMA_VERIFY_ENVBLOCK_DEV="$T/envdev"
v
has "[PASS] actual next boot $F" || fail "envblock: guard in env_block not applied"
rm "$T/envdev"
v
expect 3 envblock-unread
has "[UNRESOLVED] grubenv env_block=512+1 on $T/envdev" || fail "envblock-unread: line"
grep -q '^\[PASS\] actual' "$T/out" && fail "envblock-unread: PASS for the next boot"
unset SCHEMA_VERIFY_ENVBLOCK_DEV
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\n' "$F" > "$T/grubenv"

# more variables than verify holds: the rest is unseen, so the next boot is unknown
{ printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\n' "$F"; i=0; while [ $i -lt 70 ]; do printf 'pad%d=x\n' $i; i=$((i + 1)); done; } > "$T/grubenv"
v
expect 3 grubenv-overflow
has "[UNRESOLVED] grubenv $T/grubenv: more than 64 variables" || fail "grubenv-overflow: line"
grep -q '^\[PASS\] actual' "$T/out" && fail "grubenv-overflow: PASS for the next boot"
# the env block's share overflowing is the same unknown
{ printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\nenv_block=512+1\n' "$F"; i=0; while [ $i -lt 60 ]; do printf 'pad%d=x\n' $i; i=$((i + 1)); done; } > "$T/grubenv"
B='# GRUB Environment Block
boot_counter=0
boot_success=0
b2=0
b3=0
b4=0
'
{ head -c $((512 * 512)) /dev/zero; printf '%s' "$B"; head -c $((512 - ${#B})) /dev/zero | tr '\0' '#'; } > "$T/envdev"
SCHEMA_VERIFY_ENVBLOCK_DEV="$T/envdev" v
expect 3 envblock-overflow
has "[UNRESOLVED] grubenv env_block=512+1 on $T/envdev: more than 64 variables with grubenv's" || fail "envblock-overflow: line"
rm "$T/envdev"
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\n' "$F" > "$T/grubenv"

# a full GRUB config on the ESP loads its own grubenv -> 1
printf '### BEGIN /etc/grub.d/00_header ###\nset default=0\n' > "$T/esp/EFI/fedora/grub.cfg"
v
expect 1 esp-full
has "[FAIL] ESP /EFI/fedora/grub.cfg is a full GRUB config" || fail "esp-full: line"
printf 'configfile $prefix/grub.cfg\n' > "$T/esp/EFI/fedora/grub.cfg"
# the ESP fstab names, at the path verify was given, not mounted: unresolved
printf 'UUID=aaaa-1111 / btrfs subvol=root 0 0\nUUID=cccc-0000 %s vfat defaults,nofail 0 2\n' "$T/esp-gone" > "$T/fstab"
SCHEMA_VERIFY_ESP="$T/esp-gone" v
has "[UNRESOLVED] ESP $T/esp-gone not mounted" || fail "esp-unmounted: line"
printf 'UUID=aaaa-1111 / btrfs subvol=root 0 0\ntmpfs /tmp tmpfs defaults 0 0\n' > "$T/fstab"
if [ "$(id -u)" != 0 ]; then
    # an ESP that can't be listed is unread, not "not mounted"
    chmod 000 "$T/esp"
    v
    has "[UNRESOLVED] needs root: ESP $T/esp/EFI" || fail "esp-unreadable: line"
    has "not mounted" && fail "esp-unreadable: called not mounted"
    chmod 755 "$T/esp"
fi

# schema-bootok: not on the next boot's rail; refused; exec not executable -> 1
report "$T/fx/check.out" "a.exec=/bin/true"
report "$T/state/baseline" "a.exec=/bin/true"
v
expect 1 bootok-missing
has "[FAIL] schema-bootok is not installed" || fail "bootok-missing: line"
report "$T/fx/check.out" "error: schema-bootok.svc: protect_home hides exec — not loaded" "a.exec=/bin/true"
v
expect 1 bootok-refused
has "[FAIL] schema-bootok.svc does not load on the next boot" || fail "bootok-refused: line"
report "$T/fx/check.out" "$GOOD"
report "$T/state/baseline" "$GOOD"
printf 2 > "$T/fx/bootok"
v
expect 1 bootok-noexec
has "[FAIL] schema-bootok exec=/usr/bin/schema-bootok is not executable" || fail "bootok-noexec: line"
rm "$T/fx/bootok"

# not armed and no guard anywhere: ways back noted, never FAIL
printf 'saved_entry=m-7.2.11\n' > "$T/grubenv"
cp tests/fixtures/verify/boot/grub-comment.cfg "$T/grub.cfg"
grep -v schema_fallback "$T/grub.cfg" > "$T/g2" && mv "$T/g2" "$T/grub.cfg"
mkdir "$T/bls-off"
mv "$T/bls/schema-snap-"* "$T/bls-off/"
v
expect 0 no-guard
has "[note] boot guard not in use" || fail "no-guard: note"
# just after install-bootguard: grub.cfg carries the guard, nothing armed, no snapshot yet
cp tests/fixtures/verify/boot/grub-real.cfg "$T/grub.cfg"
v
expect 0 guard-installed
has "[note] boot guard installed in $T/grub.cfg but not armed" || fail "guard-installed: note"
has "no schema-snap-* entry" && fail "guard-installed: FAIL before any snapshot"
# armed (boot_counter set) with no snapshot to fall back to: that is a FAIL
printf 'saved_entry=m-7.2.11\nboot_counter=2\nboot_success=1\n' > "$T/grubenv"
v
expect 1 guard-armed-nosnap
has "[FAIL] no schema-snap-* entry for the guard to fall back to" || fail "guard-armed-nosnap: line"
printf 'saved_entry=m-7.2.11\n' > "$T/grubenv"
mv "$T/bls-off/"* "$T/bls/"
rmdir "$T/bls-off"
cp tests/fixtures/verify/boot/grub-real.cfg "$T/grub.cfg"
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\n' "$F" > "$T/grubenv"

# BASE_LOST: marker without a baseline -> 2, and --accept can't clear it
mv "$T/state/baseline" "$T/state/baseline.off"
v
expect 2 base-lost
has "[CHANGE] baseline lost" || fail "base-lost: line"
v --accept
expect 2 base-lost-accept
[ -e "$T/state/accepted" ] && fail "base-lost-accept: accepted written"
mv "$T/state/baseline.off" "$T/state/baseline"

# never established: WARN, never blocks
mv "$T/state/established" "$T/state/established.off"
v
expect 0 base-never
has "[WARN] no baseline yet" || fail "base-never: line"
mv "$T/state/established.off" "$T/state/established"

# a baseline from an older format: diff_baseline's WARN
sed '1s/v1/v0/' "$T/state/baseline" > "$T/b0" && mv "$T/b0" "$T/state/baseline"
v
expect 0 base-old
has "[WARN] baseline from an older format" || fail "base-old: line"
report "$T/state/baseline" "$GOOD"

# --check errors on the next boot that the baseline did not have -> 1
report "$T/fx/check.out" "error: b.svc: dynamic_user=bogus" "$GOOD"
printf 1 > "$T/fx/rc-m-7.2.11"
v
expect 1 check-error
has "[FAIL] b.svc: dynamic_user=bogus" || fail "check-error: line"
rm "$T/fx/rc-m-7.2.11"
report "$T/fx/check.out" "$GOOD"

# init= not schema-init: a systemd next boot
printf /usr/lib/systemd/systemd > "$T/fx/init-m-7.2.11"
v
expect 0 systemd
has "[PASS] next boot is /usr/lib/systemd/systemd; services not checked" || fail "systemd: line"
rm "$T/fx/init-m-7.2.11"

# a way back whose schema-init predates --check still boots: WARN, services unchecked
: > "$VFX/check-$F.out"
printf 1 > "$VFX/rc-$F"
printf "E schema-init: unknown option '--check'\n" > "$VFX/ctl-$F"
v
expect 0 fallback-predates
has "[WARN] guard fallback $F: /sbin/schema-init predates --check; services not checked" || fail "fallback-predates: line"
has "[UNRESOLVED]" && fail "fallback-predates: unresolved"
# the actual next boot predating --check is not known to come back with its services
for x in check-%s.out rc-%s ctl-%s; do mv "$VFX/$(printf "$x" "$F")" "$VFX/$(printf "$x" m-7.2.11)"; done
v
expect 3 actual-predates
has "[UNRESOLVED] actual next boot m-7.2.11: /sbin/schema-init predates --check" || fail "actual-predates: line"
has "[PASS] actual next boot m-7.2.11" && fail "actual-predates: PASS"
rm "$VFX/check-m-7.2.11.out" "$VFX/rc-m-7.2.11" "$VFX/ctl-m-7.2.11"

# root_inspect's own unresolved line, as it would come from the child
printf 'U inspection did not finish within 30 s\n' > "$T/fx/ctl-m-7.2.11"
v
expect 3 inspect-unres
has "[UNRESOLVED] actual next boot m-7.2.11: inspection did not finish within 30 s" || fail "inspect-unres: line"
rm "$T/fx/ctl-m-7.2.11"

# disks: an I/O error in the kernel log is a WARN
printf '6,100,5,-;blk_update_request: I/O error, dev sdb, sector 8\n' > "$T/kmsg"
v
expect 0 kmsg
has "[WARN] sdb — 1 I/O error in the kernel log since boot" || fail "kmsg: line"
: > "$T/kmsg"

# no grubenv on a box that is not a Pi: not GRUB+BLS, which v1 does not judge; noted, never PASS
mv "$T/grubenv" "$T/grubenv.off"
v
expect 0 no-grubenv
[ "$(grep -c '^\[note\] not applicable: unsupported bootloader (v1)$' "$T/out")" -eq 3 ] || fail "no-grubenv: three notes"
grep -q '^\[PASS\] \(actual\|services\)\|^\[UNRESOLVED\]' "$T/out" && fail "no-grubenv: boot judged"
grep -qx Disks "$T/out" && has "[PASS] required local filesystems present" || fail "no-grubenv: disks not checked"
# but a grubenv symlink into an unmounted ESP is not "no GRUB"
ln -s "$T/esp-gone/grubenv" "$T/grubenv"
v
expect 3 grubenv-dangling
has "[UNRESOLVED] grubenv $T/grubenv is a dangling symlink" || fail "grubenv-dangling: line"
rm "$T/grubenv"
# nor is one on a /boot that fstab names and nothing has mounted
if ! grep -q ' /boot ' /proc/self/mountinfo; then
    printf 'UUID=bbbb-0000 /boot ext4 defaults 0 2\n' >> "$T/fstab"
    v
    expect 1 grubenv-boot-unmounted
    has "[UNRESOLVED] grubenv $T/grubenv is missing and /boot, in fstab, is not mounted" || fail "grubenv-boot-unmounted: line"
    printf 'UUID=aaaa-1111 / btrfs subvol=root 0 0\ntmpfs /tmp tmpfs defaults 0 0\n' > "$T/fstab"
fi
# grubenv without blsdir= and no entries dir: not BLS
printf 'saved_entry=x\n' > "$T/grubenv"
SCHEMA_VERIFY_BLS_DIR="$T/no-bls" v
expect 0 no-bls
has "[note] not applicable: unsupported bootloader (v1)" || fail "no-bls: note"
# with blsdir= naming it, a missing dir is a fault
printf 'saved_entry=x\nblsdir=/x\n' > "$T/grubenv"
SCHEMA_VERIFY_BLS_DIR="$T/no-bls" v
expect 3 blsdir-missing
has "[UNRESOLVED] boot entries $T/no-bls" || fail "blsdir-missing: line"
rm "$T/grubenv"

# the Pi's --check binary is the one schema-init-pi execs (v0.4.29 shipped /usr/sbin, which a deb lacks)
w=$(sed -n 's|.*P(path, "\(/[^"]*/schema-init\)").*|\1|p' src/schema-init-pi.c | head -n 1)
d=$(sed -n 's|.*F(pi_init, "SCHEMA_VERIFY_PI_INIT", "\([^"]*\)").*|\1|p' src/verify.c)
[ -n "$w" ] && [ "$w" = "$d" ] || fail "pi: verify checks '$d', schema-init-pi execs '$w'"

# a Pi: no grubenv, cmdline.txt; services from schema-init --check on it
printf 'console=tty1 root=PARTUUID=%s rootwait init=/usr/sbin/schema-init-pi\n' "$PU" > "$T/cmdline.txt"
printf '#!/bin/sh\necho "$@" > "%s/pi-args"\ncat "%s/fx/check.out"\n' "$T" "$T" > "$T/pi-init"
chmod 755 "$T/pi-init"
export SCHEMA_VERIFY_CMDLINE_TXT="$T/cmdline.txt" SCHEMA_VERIFY_PI_INIT="$T/pi-init"
v
expect 0 pi
has "[note] boot entries: not applicable" || fail "pi: boot note"
has "[PASS] services match the baseline" || fail "pi: services"
grep -qF -- "--check --root / --cmdline console=tty1 root=PARTUUID=$PU rootwait init=/usr/sbin/schema-init-pi" "$T/pi-args" ||
    fail "pi: --check args: $(cat "$T/pi-args")"
if [ "$(id -u)" != 0 ]; then
    # unprivileged, a 0700 state dir hides the baseline: that is not "no baseline yet"
    chmod 000 "$T/state"
    v
    expect 3 pi-nonroot-baseline
    has "[UNRESOLVED] needs root: baseline" || fail "pi-nonroot-baseline: line"
    has "no baseline yet" && fail "pi-nonroot-baseline: read as never established"
    chmod 700 "$T/state"
fi
# --check ran and gave no report (crashed, exit 2, not there): unresolved, never "not applicable"
printf '#!/bin/sh\nexit 2\n' > "$T/pi-init"
v
expect 3 pi-exit2
has "[UNRESOLVED] services: $T/pi-init --check on $T/cmdline.txt gave no report (exit 2)" || fail "pi-exit2: line"
has "not applicable (the next" && fail "pi-exit2: read as not applicable"
printf '#!/bin/sh\nkill -SEGV $$\n' > "$T/pi-init"
v
expect 3 pi-segv
has "gave no report (killed by signal 11)" || fail "pi-segv: line"
printf '#!/bin/sh\necho garbage\n' > "$T/pi-init"
v
expect 3 pi-noheader
has "gave no report (exit 0, no report header)" || fail "pi-noheader: line"
SCHEMA_VERIFY_PI_INIT="$T/pi-gone" v
expect 3 pi-missing
has "[UNRESOLVED] services: $T/pi-gone --check" || fail "pi-missing: line"
mv "$T/grubenv.off" "$T/grubenv"
export SCHEMA_VERIFY_CMDLINE_TXT="$T/no-cmdline.txt"
unset SCHEMA_VERIFY_PI_INIT

# usage errors are 64, never 1: a gate must not read them as a FAIL
v --bogus
expect 64 usage
v --write-baseline --wait-settled x
expect 64 usage-wait

# saved_entry unset: GRUB boots the first menu entry; F44 blscfg sorts by file name
# (name, version, release by vercmp), so of these kernels the newest version is first...
mkdir "$T/bls2"
for k in 7.2.9 7.2.11 7.3.0 7.2.10; do
    printf 'title k\nversion %s\nlinux /root/boot/vmlinuz-%s\noptions root=PARTUUID=%s ro rootflags=subvol=root init=/sbin/schema-init\n' \
        "$k" "$k" "$PU" > "$T/bls2/m-$k.conf"
done
printf 'blsdir=/x\n' > "$T/grubenv2"
SCHEMA_VERIFY_BLS_DIR="$T/bls2" SCHEMA_VERIFY_GRUBENV="$T/grubenv2" v
has "[PASS] actual next boot m-7.3.0:" || fail "newest: actual is not m-7.3.0"
# ...but a snapshot entry's name sorts above them all (the machine-id here starts with a
# letter; a digit-leading one sorts every kernel above it): GRUB boots the snapshot
cp "$T/bls/$F.conf" "$T/bls2/$F.conf"
SCHEMA_VERIFY_BLS_DIR="$T/bls2" SCHEMA_VERIFY_GRUBENV="$T/grubenv2" v
has "[PASS] actual next boot $F:" || fail "newest-snap: actual is not the snapshot"
# two file names vercmp calls equal: GRUB refuses the second, so no menu position is known
printf 'title k\nlinux /root/boot/vmlinuz\noptions root=PARTUUID=%s ro rootflags=subvol=root init=/sbin/schema-init\n' "$PU" > "$T/bls2/zz-1.0.conf"
cp "$T/bls2/zz-1.0.conf" "$T/bls2/zz-1.00.conf"
SCHEMA_VERIFY_BLS_DIR="$T/bls2" SCHEMA_VERIFY_GRUBENV="$T/grubenv2" v
expect 3 tie
has "[UNRESOLVED] actual next boot:" || fail "tie: actual not unresolved"
grep -q '^\[PASS\] actual' "$T/out" && fail "tie: PASS for a position"
# saved_entry, next_entry or schema_fallback_id naming one of two tied entries: GRUB keeps
# whichever readdir gives first, so the named one may not be in the menu
printf 'saved_entry=zz-1.0\nblsdir=/x\n' > "$T/grubenv5"
SCHEMA_VERIFY_BLS_DIR="$T/bls2" SCHEMA_VERIFY_GRUBENV="$T/grubenv5" v
expect 3 tie-saved
has "[UNRESOLVED] actual next boot zz-1.0: names an entry GRUB may have dropped (tie with zz-1.00)" || fail "tie-saved: line"
grep -q '^\[PASS\] \(actual\|normal\)' "$T/out" && fail "tie-saved: PASS for a tied entry"
printf 'saved_entry=m-7.3.0\nnext_entry=zz-1.00\nblsdir=/x\n' > "$T/grubenv5"
SCHEMA_VERIFY_BLS_DIR="$T/bls2" SCHEMA_VERIFY_GRUBENV="$T/grubenv5" v
expect 3 tie-next
has "[UNRESOLVED] actual next boot zz-1.00: names an entry GRUB may have dropped (tie with zz-1.0)" || fail "tie-next: line"
has "[PASS] normal default m-7.3.0" || fail "tie-next: normal default"
printf 'saved_entry=m-7.3.0\nschema_fallback_id=zz-1.0\nblsdir=/x\n' > "$T/grubenv5"
SCHEMA_VERIFY_BLS_DIR="$T/bls2" SCHEMA_VERIFY_GRUBENV="$T/grubenv5" v
expect 3 tie-fallback
has "[UNRESOLVED] guard fallback zz-1.0: names an entry GRUB may have dropped (tie with zz-1.00)" || fail "tie-fallback: line"
has "names no boot entry" && fail "tie-fallback: called missing"
rm "$T/bls2/zz-1.0.conf" "$T/bls2/zz-1.00.conf"

# schema-good* entries alone, unarmed: manual ways back, the guard's wiring only a note;
# --arming (schema-snapshot arm) judges it as armed
cp tests/fixtures/verify/boot/grub-comment.cfg "$T/grub.cfg"
grep -v schema_fallback "$T/grub.cfg" > "$T/g2" && mv "$T/g2" "$T/grub.cfg"
printf 'saved_entry=m-7.2.11\n' > "$T/grubenv"
mkdir "$T/bls-off"
mv "$T/bls/schema-snap-"* "$T/bls-off/"
entry schema-good-20260915 schema-good-20260915
v
expect 0 good-unarmed
has "[note] 09_schema_fallback is not live" || fail "good-unarmed: hook not noted"
has "[note] boot guard not armed" || fail "good-unarmed: not-armed note"
# unarmed, what the guard alone needs going unchecked is a note: it must not block reexec
printf none > "$T/fx/bootok"
v
expect 0 good-unarmed-bootok-unchecked
has "[note] schema-bootok exec=/usr/bin/schema-bootok: not checked" || fail "good-unarmed: bootok unchecked not a note"
v --arming
expect 1 good-arming-bootok-unchecked   # the dead 09 hook FAILs too; FAIL outranks
has "[UNRESOLVED] schema-bootok exec=/usr/bin/schema-bootok: not checked" || fail "good-arming: bootok unchecked not unresolved"
rm "$T/fx/bootok"
v --arming
expect 1 good-guard
has "[FAIL] 09_schema_fallback is not live" || fail "good-guard: guard not judged"
# --arming=ENTRY judges that entry, not the newest one or what a finished guard left behind
entry schema-good-20260901 schema-good-20260901
v --arming
has "guard fallback schema-good-20260915" || fail "arming newest: not judged"
v --arming=schema-good-20260901
has "guard fallback schema-good-20260901" || fail "arming=: not judged"
has "guard fallback schema-good-20260915" && fail "arming=: judged the newest as the fallback"
printf 'saved_entry=m-7.2.11\nschema_fallback_id=schema-snap-gone\n' > "$T/grubenv"
v --arming=schema-good-20260901
has "schema-snap-gone" && fail "arming=: judged the stale id"
v --arming=nope
expect 1 arming-missing
has "schema_fallback_id=nope names no boot entry" || fail "arming-missing: line"
v --arming=
expect 64 arming-empty
rm "$T/bls/schema-good-20260901.conf"
printf 'saved_entry=m-7.2.11\nboot_counter=2\n' > "$T/grubenv"
v
expect 1 good-armed
has "[FAIL] 09_schema_fallback is not live" || fail "good-armed: armed guard not judged"
printf 'saved_entry=m-7.2.11\n' > "$T/grubenv"
rm "$T/bls/schema-good-20260915.conf"
mv "$T/bls-off/"* "$T/bls/"
rmdir "$T/bls-off"
cp tests/fixtures/verify/boot/grub-real.cfg "$T/grub.cfg"
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\n' "$F" > "$T/grubenv"

# more entries than verify reads: unresolved, not a silent cut
mkdir "$T/bls3"
cp "$T/bls/"*.conf "$T/bls3/"
i=0
# fillers sort first, so the cut drops the entries grubenv names
while [ $i -lt 70 ]; do printf 'title x\nlinux /x\noptions root=PARTUUID=%s\n' "$PU" > "$T/bls3/a-$i.conf"; i=$((i + 1)); done
SCHEMA_VERIFY_BLS_DIR="$T/bls3" v
expect 3 many
has "[UNRESOLVED] too many boot entries" || fail "many: line"
grep -q "^\[FAIL\]" "$T/out" && fail "many: a cut entry FAILed"

# entries cut, no schema_fallback_id, the snapshots among the cut: unknown, not "no schema-snap-* entry"
printf 'saved_entry=m-7.2.11\nboot_counter=2\nboot_success=0\n' > "$T/grubenv"
SCHEMA_VERIFY_BLS_DIR="$T/bls3" v
expect 3 many-nofb
has "no schema-snap-* entry" && fail "many-nofb: FAIL for a cut entry"
printf 'saved_entry=m-7.2.11\nschema_fallback_id=%s\n' "$F" > "$T/grubenv"

if [ "$(id -u)" != 0 ]; then
    # an entry file that can't be read: a spare is a WARN; the guard's fallback is unresolved, not "no entry"
    chmod 000 "$T/bls/schema-snap-20261011-200415-post-update.conf"
    v
    has "[WARN] boot entry $T/bls/schema-snap-20261011-200415-post-update.conf could not be read" || fail "unreadable-spare: line"
    chmod 644 "$T/bls/schema-snap-20261011-200415-post-update.conf"
    chmod 000 "$T/bls/$F.conf"
    v
    expect 3 unreadable-fallback
    has "[UNRESOLVED] boot entry $T/bls/$F.conf could not be read" || fail "unreadable-fallback: line"
    has "names no boot entry" && fail "unreadable-fallback: called missing"
    chmod 644 "$T/bls/$F.conf"
    # saved_entry unset and the newest kernel unreadable: the menu positions shift, unknown
    rm "$T/bls2/$F.conf"
    chmod 000 "$T/bls2/m-7.3.0.conf"
    SCHEMA_VERIFY_BLS_DIR="$T/bls2" SCHEMA_VERIFY_GRUBENV="$T/grubenv2" v
    expect 3 skipped-newest
    has "[UNRESOLVED] actual next boot:" || fail "skipped-newest: actual not unresolved"
    has "[PASS] actual next boot m-7.2.11" && fail "skipped-newest: shifted position trusted"
    chmod 644 "$T/bls2/m-7.3.0.conf"

    # just after install-bootguard: grub.cfg knows the guard, no fallback id or snapshot
    # yet, and the saved entry unreadable
    mkdir "$T/bls4"
    printf 'title x\nlinux /root/boot/vmlinuz\noptions root=PARTUUID=%s ro rootflags=subvol=root init=/sbin/schema-init\n' "$PU" > "$T/bls4/m-1.conf"
    cp "$T/bls4/m-1.conf" "$T/bls4/m-2.conf"
    chmod 000 "$T/bls4/m-1.conf"
    printf 'saved_entry=m-1\n' > "$T/grubenv4"
    SCHEMA_VERIFY_BLS_DIR="$T/bls4" SCHEMA_VERIFY_GRUBENV="$T/grubenv4" v
    [ "$rc" -le 3 ] || fail "fresh-guard: exit $rc"
    has "[UNRESOLVED] boot entry $T/bls4/m-1.conf could not be read" || fail "fresh-guard: line"
    has "Result:" || fail "fresh-guard: no result"
    chmod 644 "$T/bls4/m-1.conf"
fi

# the time budget cuts only spares, as a WARN that never blocks; the fallback is always inspected
echo 1.2 > "$VFX/sleep-schema-snap-20261118-175630-post-bootfix"
SCHEMA_VERIFY_BUDGET_MS=1000 v
expect 0 budget-spare
has "[PASS] guard fallback schema-snap-20261118-175630-post-bootfix" || fail "budget-spare: fallback not inspected"
has "[WARN] schema-snap-20261011-200415-post-update: unresolved: not inspected: verify's 1 s went to the entries above" ||
    fail "budget-spare: spare line"
rm "$VFX/sleep-schema-snap-20261118-175630-post-bootfix"
echo 1.2 > "$VFX/sleep-m-7.2.11"
SCHEMA_VERIFY_BUDGET_MS=1000 v
expect 0 budget-fallback
has "[PASS] actual next boot m-7.2.11" || fail "budget-fallback: actual not inspected"
has "[PASS] guard fallback schema-snap-20261118-175630-post-bootfix" || fail "budget-fallback: fallback cut"
has "[WARN] schema-snap-20261011-200415-post-update: unresolved: not inspected" || fail "budget-fallback: spare not cut"
rm "$VFX/sleep-m-7.2.11"

# the shipped binary has no hooks: every SCHEMA_VERIFY_* path above is ignored
./schema-ctl verify > "$T/out" 2>&1
grep -qF "$T" "$T/out" && fail "shipped schema-ctl used a SCHEMA_VERIFY_* path"
printf 'UUID=hook-only-0000 /hook btrfs defaults 0 0\n' > "$T/fstab-hook"
SCHEMA_VERIFY_FSTAB="$T/fstab-hook" ./schema-ctl verify > "$T/out" 2>&1
grep -q "hook-only" "$T/out" && fail "shipped schema-ctl read SCHEMA_VERIFY_FSTAB"
SCHEMA_VERIFY_FSTAB="$T/fstab-hook" "$CTL" verify > "$T/out" 2>&1
grep -q "hook-only" "$T/out" || fail "testhooks build ignored SCHEMA_VERIFY_FSTAB"

# unprivileged with the real paths: unresolved, exit 3, no crash
if [ "$(id -u)" != 0 ]; then
    env -u SCHEMA_VERIFY_DIR -u SCHEMA_VERIFY_GRUBENV -u SCHEMA_VERIFY_BLS_DIR -u SCHEMA_VERIFY_GRUBCFG \
        -u SCHEMA_VERIFY_FSTAB -u SCHEMA_VERIFY_KMSG -u SCHEMA_VERIFY_DEVDIR -u SCHEMA_VERIFY_ESP \
        -u SCHEMA_VERIFY_INSPECT -u SCHEMA_VERIFY_CMDLINE_TXT "$CTL" verify > "$T/out" 2>&1
    rc=$?
    expect 3 non-root
    has "[UNRESOLVED]" || fail "non-root: no UNRESOLVED"
    # where the real boot files exist, unreadable ones are named for what they need
    if [ -e /boot/grub2/grubenv ] && ! [ -r /boot/grub2/grubenv ]; then
        has "[UNRESOLVED] needs root" || fail "non-root: needs root"
    fi
    grep -q '^\[PASS\] \(actual\|normal\|services\)' "$T/out" && fail "non-root: PASS for an unread input"
fi

[ "$failed" = 0 ] || exit 1
echo "verify_cli: ok"
