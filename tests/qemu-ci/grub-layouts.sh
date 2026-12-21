#!/bin/sh
# What real GRUB boots after the boot guard fell back to a btrfs snapshot, and on
# the two boots after that (#701). GRUB's variables sit in different places per
# disk layout, so what the snapshot's own schema-bootok writes does too:
#   sepboot       /boot is its own ext4, one grubenv for root and snapshot
#   inroot-block  /boot inside each btrfs subvolume, counters in the raw env_block
#   inroot-file   the same without env_block, as an older grub2-editenv left it:
#                 today's adds the block at its first write. GRUB can't save to
#                 a file on btrfs, so nothing counts down and nothing falls back
# The guest runs the real grub2-editenv for every other write, setup included. The
# upgraded entry "new" is dead until the snapshot has booted once; then it works,
# so a boot that goes back to it can be seen.
set -eu
umask 022
cd "$(dirname "$0")/../.."
# the layouts share nothing: run them side by side
if [ -z "${LAYOUTS:-}" ]; then
    pids= rc=0
    for l in sepboot inroot-block inroot-file; do LAYOUTS=$l sh tests/qemu-ci/grub-layouts.sh & pids="$pids $!"; done
    for p in $pids; do wait "$p" || rc=1; done
    exit $rc
fi
KERNEL=${KERNEL:-/boot/vmlinuz-$(uname -r)}
BB=${BUSYBOX:-$(command -v busybox)}
GRUBDIR=${GRUBDIR:-/usr/lib/grub/x86_64-efi}
OVMF=${OVMF:-/usr/share/edk2/ovmf}
EDITENV=$(command -v grub2-editenv)
WORK=$(mktemp -d "${TMPDIR:-/var/tmp}/grub-layouts.XXXXXX")
trap 'rm -rf "$WORK"' EXIT

for t in grub2-mkstandalone sfdisk mkfs.vfat mkfs.ext4 mkfs.btrfs mcopy mmd qemu-system-x86_64; do
    command -v $t >/dev/null || { echo "FAIL: $t missing"; exit 1; }
done
[ -r "$KERNEL" ] || { echo "FAIL: kernel $KERNEL not readable"; exit 1; }
file -L "$BB" | grep -Eq 'static(ally|-pie) linked' || { echo "FAIL: $BB is not a static busybox"; exit 1; }
if [ -w /dev/kvm ]; then ACCEL=kvm CPU=host TIMEOUT=${TIMEOUT:-60}; else ACCEL=tcg CPU=max TIMEOUT=${TIMEOUT_TCG:-900}; fi

R=$WORK/initrd
mkdir -p "$R/bin" "$R/dev" "$R/proc" "$R/sys" "$R/top" "$R/sysroot" "$R/boot" "$R/tmp" "$R/usr/bin"
cp "$BB" "$R/bin/busybox"
for a in sh cat cp echo grep mkdir mount poweroff reboot sed sync touch umount wc; do ln -s busybox "$R/bin/$a"; done
cp "$EDITENV" "$R/usr/bin/"
ldd "$EDITENV" | grep -o '/[^ ]*' | while read -r l; do mkdir -p "$R${l%/*}"; cp -L "$l" "$R$l"; done
cat > "$R/init" <<'INIT'
#!/bin/sh
export PATH=/bin:/usr/bin
exec > /dev/console 2>&1
mount -t devtmpfs dev /dev; mount -t proc proc /proc; mount -t sysfs sys /sys
arg() { sed -n "s/.*\b$1=\([^ ]*\).*/\1/p" /proc/cmdline; }
entry=$(arg ci_entry) sub=$(sed -n 's/.*rootflags=subvol=\([^ ]*\).*/\1/p' /proc/cmdline)
E=/boot/grub2/grubenv
fin() { umount /boot; umount /sysroot; umount /top; sync; "$1" -f; }
die() { echo "CI-ERROR $*"; poweroff -f; }
mount -t btrfs -o subvolid=5 /dev/vda3 /top || die top
mount -t btrfs -o subvol=$sub /dev/vda3 /sysroot || die sysroot
if [ "$(arg ci_layout)" = sepboot ]; then mount -t ext4 /dev/vda2 /boot; else mount -o bind /sysroot/boot /boot; fi || die boot
if [ "$entry" = setup ]; then
    grub2-editenv $E create
    while read -r kv; do grub2-editenv $E set "$kv" || echo "CI-ERROR set $kv"; done < /top/ci-env
    # stale: the snapshot is older than the first write that added the env_block
    [ "$(arg ci_layout)" = sepboot ] || [ -e /top/ci-stale ] || cp $E /top/snap/boot/grub2/grubenv
    echo "CI-SETUP $(grep -ac '^env_block=' $E)"
    fin poweroff
fi
if [ "$entry" = new ] && [ ! -e /top/ci-alive ]; then
    echo "CI-DEAD"; echo x >> /top/ci-dead
    # two dead boots are all the guard should need
    [ "$(wc -l < /top/ci-dead)" -lt 4 ] || { echo "CI-STUCK"; echo "CI-END counter=$(grub2-editenv $E list | sed -n 's/^boot_counter=//p')"; fin poweroff; }
    fin reboot
fi
touch /top/ci-alive
echo "$entry" >> /top/ci-boots
echo "CI-BOOTED ci_entry=$entry"
# schema-bootok's writes
if [ "$entry" = new ] || [ "$(cat /top/ci-snapwrites)" = yes ]; then
    grub2-editenv $E set boot_success=1
    grub2-editenv $E unset boot_counter
fi
if [ "$(wc -l < /top/ci-boots)" -ge 3 ]; then
    [ "$(arg ci_layout)" = sepboot ] || { umount /boot; mount -o bind /top/root/boot /boot; }
    echo "CI-END counter=$(grub2-editenv $E list | sed -n 's/^boot_counter=//p')"
    fin poweroff
fi
fin reboot
INIT
chmod +x "$R/init"
( cd "$R" && find . | cpio -o -H newc -R 0:0 2>/dev/null | gzip -1 ) > "$WORK/initrd.gz"

hook() {
    if [ -r "/etc/grub.d/$1" ] && sh "/etc/grub.d/$1" > /dev/null 2>&1; then sh "/etc/grub.d/$1"
    else sed -n "/^## $1\$/,/^## end\$/p" tests/qemu-ci/grub-stock-hooks | sed '1d;$d'; fi
}
# the header as F44 and F45's 00_header writes it
grubcfg() {
    cat <<'CFG'
serial --unit=0 --speed=115200
terminal_input serial console
terminal_output serial console
set timeout=0
if [ -f ${config_directory}/grubenv ]; then
  load_env -f ${config_directory}/grubenv
elif [ -s $prefix/grubenv ]; then
  load_env
fi
if [ "${env_block}" ] ; then
  if [ "${dev}" ]; then
    set env_block="(${dev})${env_block}"
  else
    set env_block="(${root})${env_block}"
  fi
  export env_block
  load_env -f "${env_block}"
fi
if [ "${next_entry}" ] ; then
   set default="${next_entry}"
   set next_entry=
   if [ "${env_block}" ] ; then
     save_env -f "${env_block}" next_entry
   else
     save_env next_entry
   fi
   set boot_once=true
else
   set default="${saved_entry}"
fi
CFG
    hook 08_fallback_counting
    [ -n "${CI_WITHOUT_09:-}" ] || sh scripts/09_schema_fallback
    hook 10_reset_boot_success
    printf 'echo "CI-GRUB counter=${boot_counter} default=${default}"\n'
    printf 'function load_video { true; }\nset boot=${root}\ninsmod blscfg\nblscfg\n'
}
grubcfg > "$WORK/grub.cfg"
printf 'search --no-floppy --file /ci-esp --set=root\nconfigfile ($root)/grub.cfg\n' > "$WORK/embed.cfg"
grub2-mkstandalone -d "$GRUBDIR" -O x86_64-efi -o "$WORK/BOOTX64.EFI" \
    --modules="part_gpt fat ext2 btrfs search search_fs_file configfile loadenv blscfg linux echo test increment true regexp serial terminal gzio all_video" \
    "boot/grub/grub.cfg=$WORK/embed.cfg"

qemu() {
    timeout "$TIMEOUT" qemu-system-x86_64 -accel "$ACCEL" -cpu "$CPU" -machine q35 -m 768 -nographic -nic none \
        -drive file="$WORK/disk.img",format=raw,if=virtio "$@" < /dev/null
}

# $1 layout, $2 the snapshot runs bootok's writes (yes/no), $3 "new" already works (yes/no); the rest grubenv KEY=VALUE
run() {
    layout=$1 snapwrites=$2 alive=$3; shift 3
    rm -rf "$WORK/fs" "$WORK/bootfs"
    F=$WORK/fs
    mkdir -p "$F/root/boot/grub2" "$F/snap/boot/grub2" "$WORK/bootfs/grub2" "$WORK/bootfs/snap"
    echo "$snapwrites" > "$F/ci-snapwrites"
    if [ -n "${STALE:-}" ]; then
        touch "$F/ci-stale"
        { printf '# GRUB Environment Block\nsaved_entry=new\n'; head -c 1024 /dev/zero | tr '\0' '#'; } | head -c 1024 > "$F/snap/boot/grub2/grubenv"
    fi
    [ "$alive" = no ] || touch "$F/ci-alive"
    if [ "$layout" = sepboot ]; then
        B=$WORK/bootfs part=2 prefix=/grub2 newdir= snapdir=/snap
        cp "$KERNEL" "$B/snap/vmlinuz"; cp "$WORK/initrd.gz" "$B/snap/initrd.gz"
    else
        B=$F/root/boot part=3 prefix=/root/boot/grub2 newdir=/root/boot snapdir=/snap/boot
        cp "$KERNEL" "$F/snap/boot/vmlinuz"; cp "$WORK/initrd.gz" "$F/snap/boot/initrd.gz"
    fi
    cp "$KERNEL" "$B/vmlinuz"; cp "$WORK/initrd.gz" "$B/initrd.gz"; cp "$WORK/grub.cfg" "$B/grub2/grub.cfg"
    mkdir -p "$B/loader/entries"
    bls() {
        printf 'title %s\nversion %s\nlinux %s/vmlinuz\ninitrd %s/initrd.gz\noptions console=ttyS0 panic=1 loglevel=4 rootflags=subvol=%s ci_layout=%s ci_entry=%s\n' \
            "$1" "$2" "$3" "$3" "$4" "$layout" "$1" > "$B/loader/entries/$1.conf"
    }
    bls new 2 "$newdir" root
    bls snap 1 "$snapdir" snap
    { [ "$layout" = sepboot ] || echo blsdir=/root/boot/loader/entries; for kv; do echo "$kv"; done; } > "$F/ci-env"
    if [ "$layout" = inroot-file ]; then
        { printf '# GRUB Environment Block\n'; cat "$F/ci-env"; head -c 1024 /dev/zero | tr '\0' '#'; } | head -c 1024 > "$F/root/boot/grub2/grubenv"
        cp "$F/root/boot/grub2/grubenv" "$F/snap/boot/grub2/grubenv"
    fi

    D=$WORK/disk.img
    rm -f "$D"; truncate -s 720M "$D"
    printf 'label: gpt\nstart=2048, size=64M, type=C12A7328-F81F-11D2-BA4B-00A0C93EC93B\nsize=128M\nsize=512M\n' | sfdisk -q "$D"
    truncate -s 64M "$WORK/p1"; mkfs.vfat -F 32 "$WORK/p1" > /dev/null
    printf 'search --no-floppy --file /ci-esp --set=esp\nregexp --set=1:disk "^([^,]*)," "$esp"\nset dev="${disk},gpt%s"\nset root="$dev"\nset prefix=($dev)%s\nexport prefix\nexport dev\nconfigfile $prefix/grub.cfg\n' "$part" "$prefix" > "$WORK/stub.cfg"
    mmd -i "$WORK/p1" ::/EFI ::/EFI/BOOT
    mcopy -i "$WORK/p1" "$WORK/BOOTX64.EFI" ::/EFI/BOOT/BOOTX64.EFI
    mcopy -i "$WORK/p1" "$WORK/stub.cfg" ::/grub.cfg
    : > "$WORK/ci-esp"; mcopy -i "$WORK/p1" "$WORK/ci-esp" ::/ci-esp
    truncate -s 128M "$WORK/p2"; mkfs.ext4 -q -F -d "$WORK/bootfs" "$WORK/p2"
    truncate -s 512M "$WORK/p3"; mkfs.btrfs -q --rootdir "$F" --subvol root --subvol snap "$WORK/p3" > /dev/null
    s=2048
    for p in p1 p2 p3; do
        dd if="$WORK/$p" of="$D" bs=1M seek=$((s / 2048)) conv=notrunc,sparse status=none
        s=$((s + $(stat -c %s "$WORK/$p") / 512)); rm "$WORK/$p"
    done
    cp "$OVMF/OVMF_VARS.fd" "$WORK/vars.fd"

    if [ "$layout" != inroot-file ]; then
        want=0; [ "$layout" = sepboot ] || want=1
        qemu -no-reboot -kernel "$KERNEL" -initrd "$WORK/initrd.gz" \
            -append "console=ttyS0 panic=1 loglevel=4 rootflags=subvol=root ci_layout=$layout ci_entry=setup" > "$WORK/setup.log" 2>&1 || true
        tr -d '\r' < "$WORK/setup.log" | grep -q "^CI-SETUP $want\$" ||
            { echo "FAIL: $layout: setup did not give the wanted grubenv"; tail -20 "$WORK/setup.log"; exit 1; }
    fi
    rc=0
    qemu -drive if=pflash,format=raw,readonly=on,file="$OVMF/OVMF_CODE.fd" -drive if=pflash,format=raw,file="$WORK/vars.fd" \
        > "$WORK/boot.log" 2>&1 || rc=$?
    tr -d '\r' < "$WORK/boot.log" > "$WORK/boot.txt"
    boots=$(sed -n 's/^.*CI-BOOTED ci_entry=//p' "$WORK/boot.txt" | paste -sd, -)
    dead=$(grep -c CI-DEAD "$WORK/boot.txt" || true)
    ! grep -q CI-STUCK "$WORK/boot.txt" || boots=stuck
    left=$(sed -n 's/^.*CI-END counter=//p' "$WORK/boot.txt")
}

pass=1
# $1 case, $2 the wanted live boots, $3 dead boots before them, $4 the counter at the end
check() {
    echo "LAYOUT $layout $1: boots=$boots dead=$dead counter=$left"
    [ "$boots $dead $left" != "$2 $3 $4" ] || [ "$rc" != 0 ] || ! grep -q CI-END "$WORK/boot.txt" || grep -q CI-ERROR "$WORK/boot.txt" || return 0
    echo "  MISS: wanted boots=$2 dead=$3 counter=$4 (qemu exit $rc)"; grep -aE 'CI-|error|panic' "$WORK/boot.txt" | head -20; pass=0
}

l=$LAYOUTS
set -- saved_entry=new schema_fallback_id=snap boot_success=0
if [ "$l" = inroot-file ]; then
    run $l yes no "$@" boot_counter=2;                  check bootok stuck 4 2
    run $l no yes "$@" boot_counter=3 next_entry=snap;  check next-left snap,snap,snap 0 3
    run $l no yes "$@" boot_counter=0 next_entry=new;   check next-spent snap,snap,snap 0 0
else
    run $l yes no "$@" boot_counter=2;                  check bootok snap,new,new 1 ""
    run $l no no "$@" boot_counter=2;                   check silent snap,snap,snap 1 -1
    run $l no yes "$@" boot_counter=3 next_entry=snap;  check next-left snap,new,new 0 ""
    run $l no yes "$@" boot_counter=0 next_entry=new;   check next-spent snap,snap,snap 0 -1
    if [ "$l" = inroot-block ]; then STALE=1; run $l yes no "$@" boot_counter=2; check stale snap,new,new 1 ""; fi
fi
[ "$pass" = 1 ] && echo ">> PASS: $LAYOUTS" || { echo ">> FAIL: $LAYOUTS"; exit 1; }
