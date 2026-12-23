#!/bin/sh
# Fedora's relabel ends in a plain reboot, which takes GRUB's default entry. On a
# box that defaults to schema-init that undoes the choice of the stock entry (#722).
set -eu
HERE=$(cd "$(dirname "$0")/.." && pwd)
F="$HERE/scripts/schema-relabel-return"
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
fail() { echo "FAIL: $*"; cat "$T/out" "$T/env" 2>/dev/null; exit 1; }
MID=0123456789abcdef0123456789abcdef
K=7.3.9-300.fc45.x86_64
OLD=7.3.8-300.fc45.x86_64
OPTS="root=UUID=a ro rootflags=subvol=root rhgb quiet"
E="$T/root/boot/loader/entries"

mkdir -p "$T/bin"
cat > "$T/bin/grub2-editenv" <<'STUB'
#!/bin/sh
[ -z "${READ_FAILS:-}" ] || exit 1
case "$2" in
list) cat "$1" ;;
set) case "$3" in "${SET_FAILS:-none}"=*) exit 0 ;; esac
     echo "$3" >> "$WRITES"
     sed -i "/^${3%%=*}=/d" "$1"; echo "$3" >> "$1"
     [ -z "${ADDS_BLOCK:-}" ] || grep -q ^env_block= "$1" || echo env_block=512+1 >> "$1" ;;
unset) sed -i "/^$3=/d" "$1" ;;
esac
STUB
printf '#!/bin/sh\necho "${FS:-ext4}"\n' > "$T/bin/findmnt"
printf '#!/bin/sh\n[ -z "${PROBE_FAILS:-}" ] || exit 1\necho "${ABSTRACTION:-}"\n' > "$T/bin/grub2-probe"
printf '#!/bin/sh\necho "${RELPATH:-/grub2}"\n' > "$T/bin/grub2-mkrelpath"
chmod +x "$T/bin/"*

entry() { # id kernel options
    printf 'title Fedora %s\nversion %s\nlinux /vmlinuz-%s\noptions %s\n' "$1" "$2" "$2" "$3" > "$E/$1.conf"
}
stub() { printf 'search --fs-uuid --set=dev x\nset prefix=($dev)%s\nexport $prefix\nconfigfile $prefix/grub.cfg\n' "$2" > "$T/root/boot/efi/EFI/$1/grub.cfg"; }
setup() {
    rm -rf "$T/root"; mkdir -p "$E" "$T/root/proc" "$T/root/boot/grub2" "$T/root/sys/firmware/efi" "$T/root/boot/efi/EFI/fedora" "$T/root/boot/efi/EFI/ubuntu"
    stub fedora /grub2; stub ubuntu /boot/grub
    ENVF="$T/root/boot/grub2/grubenv"; ln -sfn "$ENVF" "$T/env"
    export WRITES="$T/writes"; : > "$WRITES"
    echo "saved_entry=schema-$K" > "$ENVF"
    echo 'if [ "${env_block}" ] ; then' > "$T/root/boot/grub2/grub.cfg"
    touch -d @1000 "$T/root/.autorelabel"
    entry $MID-$K $K "$OPTS "
    entry $MID-$OLD $OLD "$OPTS"
    entry $MID-0-rescue 0-rescue-$MID "$OPTS"
    entry schema-$K $K "$OPTS init=/sbin/schema-init enforcing=0"
    entry schema-snap-1 $K "root=UUID=a ro rootflags=subvol=schema-snap-1 rhgb quiet"
    cmdline "$OPTS"
}
cmdline() { echo "BOOT_IMAGE=(hd0,gpt2)/vmlinuz-${2:-$K} $1" > "$T/root/proc/cmdline"; }
run() { PATH="$T/bin:$PATH" SCHEMA_RELABEL_ROOT="$T/root" bash "$F" > "$T/out" 2>&1; }
next() { sed -n 's/^next_entry=//p' "$ENVF"; }
returns() { run || fail "$1: exit $?"; [ "$(next)" = "$2" ] || fail "$1: next_entry is '$(next)', not $2"; }
stays() { if run; then fail "$1: exit 0"; fi; [ -z "$(next)" ] || fail "$1: next_entry set to $(next)"; }

setup; returns "stock entry" $MID-$K
grep -q "restarts into Fedora $MID-$K" "$T/out" || fail "does not say where it goes"
grep -qx "saved_entry=schema-$K" "$ENVF" || fail "the default entry changed"

setup; cmdline "$OPTS" $OLD; returns "older kernel" $MID-$OLD
setup; cmdline "$OPTS" 0-rescue-$MID; returns "rescue entry" $MID-0-rescue
setup; cmdline "root=UUID=a ro rootflags=subvol=schema-snap-1 rhgb quiet"; returns "snapshot" schema-snap-1
setup; cmdline "$OPTS systemd.unit=multi-user.target"; returns "option added at the menu" $MID-$K
setup; entry $MID-$K $K "$OPTS \$tuned_params"; cmdline "$OPTS skew_tick=1"; returns "GRUB variable in the entry" $MID-$K
setup; entry debug $K "$OPTS debug"; cmdline "$OPTS debug"; returns "closest entry" debug
setup; cmdline "root=UUID=a ro rootflags=subvol=root"; returns "options deleted at the menu" $MID-$K
setup; cmdline "root=UUID=a ro rootflags=subvol=root rhgb"; entry bare $K "root=UUID=a ro rootflags=subvol=other"
returns "deleted options, another root's entry" $MID-$K
setup; entry $MID-$K $K 'root=UUID=a ro rootflags=subvol=root dyndbg="file drivers/usb/* +p"'
cmdline 'root=UUID=a ro rootflags=subvol=root "dyndbg=file drivers/usb/* +p"'; returns "quoted option" $MID-$K
setup; entry $MID-$K $K "$OPTS init=/sbin/schema-init"; rm "$E/schema-$K.conf"; stays "only an entry with another init"
setup; entry twin $K "$OPTS"; stays "two equal entries"
setup; cmdline "root=UUID=b ro"; stays "no such entry"
setup; rm "$T/root/.autorelabel"; run || fail "no mark: exit $?"; [ ! -s "$WRITES" ] || fail "no mark: wrote grubenv"

# A mark that cannot be removed must not reboot the machine for ever; the power can
# fail during the relabel, so more than one.
setup
for i in 1 2 3; do sed -i /^next_entry=/d "$ENVF"; returns "try $i" $MID-$K; done
sed -i /^next_entry=/d "$ENVF"; stays "fourth try on one mark"
touch -d @2000 "$T/root/.autorelabel"; returns "a new mark starts over" $MID-$K
# snapshots carry a copy of the mark, with its inode and time: each root counts alone
cmdline "root=UUID=a ro rootflags=subvol=schema-snap-1 rhgb quiet"
for i in 1 2 3; do sed -i /^next_entry=/d "$ENVF"; returns "snapshot with the same mark, try $i" schema-snap-1; done
# the count goes in first: without it the cap is gone
[ "$(sed -n 's/=.*//p' "$WRITES" | tail -2 | tr '\n' ' ')" = "schema_relabel next_entry " ] || fail "order of writes"
setup; export SET_FAILS=schema_relabel; stays "count not kept"; unset SET_FAILS
setup; export SET_FAILS=next_entry; stays "next_entry not kept"; unset SET_FAILS
setup; export READ_FAILS=1; stays "unreadable grubenv"; unset READ_FAILS

setup; echo next_entry=other >> "$ENVF"; if run; then fail "pending: exit 0"; fi
[ "$(next)" = other ] || fail "another one-shot boot was replaced"
setup; echo "next_entry=$MID-$K" >> "$ENVF"; returns "already set to it" $MID-$K
setup; echo boot_counter=2 >> "$ENVF"; stays "armed boot guard"

# GRUB must be able to clear next_entry, or it becomes the default for good.
setup; export FS=btrfs; stays "btrfs, no env_block"
setup; export ADDS_BLOCK=1; returns "btrfs with env_block" $MID-$K
setup; : > "$T/root/boot/grub2/grub.cfg"; stays "grub.cfg from before env_block"
unset FS ADDS_BLOCK
setup; export ABSTRACTION="diskfilter mdraid1x"; stays "RAID"; unset ABSTRACTION
setup; export ABSTRACTION=lvm; stays "LVM"; unset ABSTRACTION
setup; export PROBE_FAILS=1; stays "probe fails"; unset PROBE_FAILS

# GRUB must read the grubenv this writes.
setup; echo '### BEGIN /etc/grub.d/00_header ###' > "$T/root/boot/efi/EFI/fedora/grub.cfg"; stays "full grub.cfg on the ESP"
setup; export RELPATH=/schema-snap-1/boot/grub2; stub fedora /root/boot/grub2; stays "snapshot with its own /boot"
export RELPATH=/root/boot/grub2; returns "/boot in the root" $MID-$K
unset RELPATH
setup; rm -r "$T/root/boot/efi/EFI" "$T/root/sys/firmware/efi"; returns "BIOS" $MID-$K
export RELPATH=/schema-snap-1/boot/grub2; setup; rm -r "$T/root/sys/firmware/efi"
cmdline "root=UUID=a ro rootflags=subvol=schema-snap-1 rhgb quiet"; stays "BIOS, snapshot with its own /boot"; unset RELPATH

D="$HERE/config/systemd/selinux-autorelabel.conf"
grep -qx 'ExecStartPre=-/usr/bin/bash /usr/libexec/schema-init/schema-relabel-return' "$D" || fail "drop-in does not run it, or can stop the relabel"
echo "PASS: relabel returns to the chosen entry"
