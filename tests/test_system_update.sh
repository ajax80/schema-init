#!/bin/sh
# schema-system-update runs the offline update /system-update points at (#694).
set -e
cd "$(dirname "$0")/.."
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
fail=0
ok() { if eval "$2"; then echo "  ok  $1"; else echo "  FAIL $1"; cat "$T/calls" 2>/dev/null; fail=1; fi; }

# pk writes its results file the way pk-offline-update does, when STUB_RESULTS is set
printf '#!/bin/sh\n[ -n "$STUB_RESULTS" ] && printf "[PackageKit Offline Update Results]\\nSuccess=%%s\\n" "$STUB_RESULTS" > "%s/results"\n' "$T" > "$T/pk.pre"
for s in pk dnf5 reboot poweroff; do
    printf '#!/bin/sh\necho "%s $*${DNF_SYSTEM_UPGRADE_NO_REBOOT:+ NO_REBOOT}" >> "%s/calls"\nexit ${STUB_RC:-0}\n' "$s" "$T" > "$T/$s"
    chmod +x "$T/$s"
done
for s in reboot poweroff; do sed -i 's/exit ${STUB_RC:-0}/exit 0/' "$T/$s"; done
{ cat "$T/pk.pre"; tail -n +2 "$T/pk"; } > "$T/pk.new" && mv "$T/pk.new" "$T/pk" && chmod +x "$T/pk"
# plymouthd/plymouth/pgrep stubs; STUB_PLY=1 has a daemon up already
mkdir -p "$T/PackageKit/prepared-update" "$T/libdnf5/offline" "$T/bin" "$T/nobin"
printf '#!/bin/sh\necho "plymouthd $*" >> "%s/calls"\n: > "%s/ply.up"\n' "$T" "$T" > "$T/bin/plymouthd"
printf '#!/bin/sh\n[ "$1" = --ping ] && { [ -e "%s/ply.up" ]; exit; }\necho "plymouth $*" >> "%s/calls"\n' "$T" "$T" > "$T/bin/plymouth"
chmod +x "$T/bin"/*
echo "root=/dev/x quiet" > "$T/cmdline"
PLY=$T/nobin
# $T/mnt lists what is mounted; the mount stub stands in for schema-mount-fstab, STUB_NOMOUNT names what fails
: > "$T/mnt"; : > "$T/fstab"
cat > "$T/mount" <<EOF
#!/bin/sh
cp "\$SCHEMA_FSTAB" "$T/given"
while read -r _ m _ o _; do
    case ",\$o," in *,noauto,*) continue ;; esac
    grep -qx "\$m" "$T/mnt" && continue
    [ "\$m" != "\$STUB_NOMOUNT" ] || continue
    echo "mount \$m" >> "$T/calls"; echo "\$m" >> "$T/mnt"
done < "\$SCHEMA_FSTAB"
EOF
printf '#!/bin/sh\necho "umount $1" >> "%s/calls"\ngrep -vx "$1" "%s/mnt" > "%s/mnt.new"; mv "%s/mnt.new" "%s/mnt"\n' "$T" "$T" "$T" "$T" "$T" > "$T/umount"
printf '#!/bin/sh\ngrep -qx "$1" "%s/mnt"\n' "$T" > "$T/mountpoint"
chmod +x "$T/mount" "$T/umount" "$T/mountpoint"
run() {
    : > "$T/calls"
    SCHEMA_SYSUPD_LINK="$T/system-update" SCHEMA_SYSUPD_CONSOLE="$T/console" \
    SCHEMA_SYSUPD_TTY="$T/tty" SCHEMA_SYSUPD_PLYMOUTH="$PLY" SCHEMA_SYSUPD_CMDLINE="$T/cmdline" \
    SCHEMA_PK_OFFLINE="$T/pk" SCHEMA_PK_ACTION="$T/action" SCHEMA_PK_RESULTS="$T/results" SCHEMA_DNF5="$T/dnf5" \
    SCHEMA_FSTAB="$T/fstab" SCHEMA_SYSUPD_BOOT="$T/boot" SCHEMA_RUN="$T" SCHEMA_SYSUPD_MOUNT="$T/mount" \
    SCHEMA_SYSUPD_UMOUNT="$T/umount" SCHEMA_SYSUPD_MOUNTPOINT="$T/mountpoint" \
    SCHEMA_DNF5_STATE="$T/libdnf5/offline/offline-transaction-state.toml" \
    SCHEMA_REBOOT="$T/reboot" SCHEMA_POWEROFF="$T/poweroff" SCHEMA_SYSUPD_HOLD="echo held >> $T/calls" \
        ${WRAP:-} sh scripts/schema-system-update > "$T/out" 2>&1 && rc=0 || rc=$?
}

run
ok "no link: nothing runs" '[ $rc = 0 ] && [ ! -s "$T/calls" ]'

ln -sfn "$T/PackageKit/prepared-update" "$T/system-update"
run
ok "PackageKit link: pk-offline-update runs, then reboot" '[ "$(cat "$T/calls")" = "$(printf "pk \nreboot \nheld")" ]'
ok "link removed so the next boot is normal" '[ ! -e "$T/system-update" ] && [ ! -L "$T/system-update" ]'
ok "told the console" 'grep -q "do not power off" "$T/console"'

# Optiplex, 2026-12-25: hand-made mount services are held in update mode, and a
# Fedora upgrade wrote its kernel under the /boot mountpoint
stage() { ln -sfn "$T/PackageKit/prepared-update" "$T/system-update"; : > "$T/mnt"; }
refused() { [ $rc = 0 ] && ! grep -q "^pk\|^reboot" "$T/calls" && [ ! -L "$T/system-update" ] && grep -q "nothing installed" "$T/console"; }
printf 'UUID=c / btrfs defaults 0 0\nUUID=a /boot ext4 defaults 1 2\n#UUID=x /efi vfat defaults 0 0\nUUID=b /boot/efi vfat umask=0077 0 2\n' > "$T/fstab"
stage; run
ok "/boot and the ESP not mounted: mounted first" '[ "$(cat "$T/calls")" = "$(printf "mount /boot\nmount /boot/efi\npk \nreboot \nheld")" ]'
ok "only they are given to the mount script, fsck pass kept, no rescue shell" '[ "$(grep -vc " /tmp " "$T/given")" = 2 ] && grep -q "^UUID=a /boot ext4 defaults,nofail,.* 0 2$" "$T/given"'
stage; printf '/boot\n/boot/efi\n' > "$T/mnt"; run
ok "already mounted: left alone" '! grep -q mount "$T/calls" && grep -q "^pk" "$T/calls"'
: > "$T/console"; stage; STUB_NOMOUNT=/boot run
ok "/boot can't be mounted: nothing installed, normal boot" refused
ok "what was mounted goes again, for its own service" '[ "$(cat "$T/calls")" = "$(printf "mount /boot/efi\numount /boot/efi")" ]'
stage; STUB_NOMOUNT=/boot/efi run
ok "ESP can't be mounted (an old line, say): said, update runs" 'grep -q "^pk" "$T/calls" && grep -q "/boot/efi is in fstab" "$T/out"'
printf 'UUID=a /boot/ ext4 noauto,nofail 0 0\n' > "$T/fstab"
stage; run
ok "/boot/ with noauto: mounted all the same" '[ "$(head -2 "$T/calls")" = "$(printf "mount /boot\npk ")" ]'
: > "$T/console"; stage; STUB_NOMOUNT=/boot run
ok "nofail does not let a kernel under the mountpoint" refused
: > "$T/fstab"; mkdir -p "$T/boot/efi"
: > "$T/console"; stage; run
ok "no fstab line, /boot empty and not mounted: nothing installed" refused
: > "$T/boot/vmlinuz-1"; stage; run
ok "/boot part of /: update runs" 'grep -q "^pk" "$T/calls"'
rm -r "$T/boot"
: > "$T/fstab"
if unshare -rm true 2>/dev/null && [ -d /boot ] && command -v findmnt >/dev/null; then
    mkdir -p "$T/realboot"; : > "$T/realboot/seen"
    echo "$T/realboot /boot none bind 0 0" > "$T/real"
    printf '#!/bin/sh\n[ -e /boot/seen ] && echo saw-boot >> "%s/calls"\n' "$T" > "$T/pkreal"; chmod +x "$T/pkreal"
    cat > "$T/ns" <<EOF
mount --make-rprivate /
while mountpoint -q /boot; do umount -l /boot || exit 9; done
: > "$T/calls"
SCHEMA_SYSUPD_LINK="$T/system-update" SCHEMA_SYSUPD_CONSOLE="$T/console" SCHEMA_SYSUPD_TTY="$T/tty" \
SCHEMA_SYSUPD_PLYMOUTH="$T/nobin" SCHEMA_PK_OFFLINE="$T/pkreal" SCHEMA_PK_RESULTS="$T/results" SCHEMA_RUN="$T" \
SCHEMA_FSTAB="$T/real" SCHEMA_REBOOT=false SCHEMA_SYSUPD_HOLD=: sh scripts/schema-system-update
mountpoint -q /boot || echo unmounted >> "$T/calls"
EOF
    stage; unshare -rm sh "$T/ns" > "$T/out" 2>&1 && nsrc=0 || nsrc=$?
    if [ $nsrc = 9 ]; then echo "  skip real mount script (/boot is locked here)"
    else ok "real mount script: /boot is there for the updater, gone when booting on" '[ "$(cat "$T/calls")" = "$(printf "saw-boot\nunmounted")" ]'; fi
fi

ln -sfn "$T/PackageKit/prepared-update" "$T/system-update"
echo power-off > "$T/action"
run
ok "PackageKit power-off action: poweroff, not reboot" 'grep -qx "poweroff " "$T/calls" && ! grep -q reboot "$T/calls"'
rm -f "$T/action"

ln -sfn "$T/libdnf5/offline" "$T/system-update"
printf '[offline-transaction-state]\npoweroff_after = false\nstatus = "ready"\n' > "$T/libdnf5/offline/offline-transaction-state.toml"
run
ok "dnf5 link: dnf5 offline _execute runs, then reboot" '[ "$(cat "$T/calls")" = "$(printf "dnf5 offline _execute NO_REBOOT\nreboot \nheld")" ]'

ln -sfn "$T/libdnf5/offline/" "$T/system-update"
printf '[offline-transaction-state]\npoweroff_after = true\n' > "$T/libdnf5/offline/offline-transaction-state.toml"
run
ok "dnf5 poweroff_after (link with trailing /): poweroff" 'grep -q "^dnf5 offline _execute" "$T/calls" && grep -qx "poweroff " "$T/calls"'

ln -sfn "$T/PackageKit/prepared-update" "$T/system-update"
STUB_RC=1 run
ok "failed update: link still removed, still reboots, exit nonzero" '[ $rc != 0 ] && [ ! -L "$T/system-update" ] && grep -q "^reboot" "$T/calls"'

# pk-offline-update exits 1 when its D-Bus reboot request fails, after the
# install went through (DBox 12-15): its results file is what Discover reads
ln -sfn "$T/PackageKit/prepared-update" "$T/system-update"
STUB_RESULTS=true STUB_RC=1 run
ok "PackageKit exit 1 but results Success=true: success, reboot" '[ $rc = 0 ] && grep -q "updates installed" "$T/out" && grep -q "^reboot" "$T/calls"'
ln -sfn "$T/PackageKit/prepared-update" "$T/system-update"
STUB_RESULTS=false STUB_RC=1 run
ok "PackageKit results Success=false: failure" '[ $rc != 0 ] && grep -q "update failed" "$T/out"'
printf '[PackageKit Offline Update Results]\nSuccess=true\n' > "$T/results"
ln -sfn "$T/PackageKit/prepared-update" "$T/system-update"
STUB_RC=1 run
ok "a stale Success=true from an earlier run does not count" '[ $rc != 0 ]'


# a distro upgrade from Discover points the link at prepared-upgrade
mkdir -p "$T/PackageKit/prepared-upgrade"
ln -sfn "$T/PackageKit/prepared-upgrade" "$T/system-update"
run
ok "PackageKit prepared-upgrade: pk-offline-update runs" 'grep -q "^pk" "$T/calls" && grep -q "^reboot" "$T/calls"'

# reboot only asks PID 1: the oneshot must not exit and release the desktop
ok "holds after asking to reboot (desktop stays ordered after it)" 'grep -qx held "$T/calls"'
ln -sfn "$T/PackageKit/prepared-update" "$T/system-update"
printf '#!/bin/sh\necho "reboot $*" >> "%s/calls"\nexit 1\n' "$T" > "$T/reboot"
run
ok "reboot refused: no hold, exit nonzero so the failure shows" '! grep -qx held "$T/calls" && [ $rc != 0 ]'
printf '#!/bin/sh\necho "reboot $*" >> "%s/calls"\n' "$T" > "$T/reboot"

ln -sfn "$T/elsewhere" "$T/system-update"
run
ok "unknown target: nothing runs, link removed, boot continues" '[ $rc = 0 ] && [ ! -s "$T/calls" ] && [ ! -L "$T/system-update" ]'

# progress on the screen (#699): the updaters report to plymouth, so one must
# be up in update mode before they start
printf '#!/bin/sh\necho "dnf5 $*" >> "%s/calls"\necho "[ 42/100] Installing glibc"\nexit ${STUB_RC:-0}\n' "$T" > "$T/dnf5"
dnf_link() { ln -sfn "$T/libdnf5/offline" "$T/system-update"; : > "$T/tty"; rm -f "$T/ply.up"; }
dnf_link; PLY=$T/bin run
ok "plymouth: daemon, update mode, splash, then the updater" \
   '[ "$(sed "s/^plymouthd .*/plymouthd/" "$T/calls" | head -4 | tr "\n" ";")" = "plymouthd;plymouth change-mode --updates;plymouth show-splash;dnf5 offline _execute;" ]'
ok "plymouth: a splash even when the kernel command line has no rhgb" 'grep -q "^plymouthd.*--kernel-command-line=.* rhgb" "$T/calls"'
ok "rebooting: the splash stays" '! grep -q "^plymouth quit" "$T/calls"'
ok "plymouth up: nothing on the tty under it" '[ ! -s "$T/tty" ]'
dnf_link; : > "$T/ply.up"; PLY=$T/bin run
ok "plymouth already up (initramfs): switched to update mode, no second daemon" \
   'grep -qx "plymouth change-mode --updates" "$T/calls" && ! grep -q ^plymouthd "$T/calls"'
dnf_link; echo "quiet plymouth.enable=0" > "$T/cmdline"; PLY=$T/bin run
ok "plymouth.enable=0: no splash, progress on the tty" '! grep -q ^plymouth "$T/calls" && grep -q "42/100" "$T/tty"'
echo "rhgb quiet" > "$T/cmdline"
dnf_link; PLY=$T/nobin run
ok "no plymouth: the updater's own output on the tty, and still in the log" 'grep -q "42/100" "$T/tty" && grep -q "42/100" "$T/out"'
dnf_link; STUB_RC=3 PLY=$T/nobin run
ok "the tty copy keeps the updater's exit status" '[ $rc = 3 ]'

printf '#!/bin/sh\nexit 1\n' > "$T/reboot"; cp "$T/reboot" "$T/poweroff"; dnf_link; PLY=$T/bin run
ok "reboot refused: the splash is taken down for the boot that follows" 'grep -qx "plymouth quit" "$T/calls"'
printf '#!/bin/sh\necho "reboot $*" >> "%s/calls"\n' "$T" > "$T/reboot"
ln -sfn "$T/elsewhere" "$T/system-update"; rm -f "$T/ply.up"; PLY=$T/bin run
ok "unknown target: no splash" '! grep -q ^plymouth "$T/calls"'

cp "$T/reboot" "$T/poweroff"
# no plymouth: a daemon left by a package script keeps the output pipe open
printf '#!/bin/sh\n(sleep 20) &\necho "[ 42/100] Installing glibc"\n' > "$T/dnf5"; dnf_link
t0=$(date +%s); PLY=$T/nobin run; t1=$(date +%s)
ok "a child the updater leaves behind does not hold up the reboot" '[ $((t1 - t0)) -lt 10 ] && grep -q "42/100" "$T/tty" && grep -q "42/100" "$T/out" && grep -q "^\(reboot\|poweroff\)" "$T/calls"'
printf '#!/bin/sh\n[ "$1" = --ping ] && exit 1\necho "plymouth $*" >> "%s/calls"\n' "$T" > "$T/bin/plymouth"; dnf_link; PLY=$T/bin run
ok "a splash that does not answer is taken down, progress on the tty" 'grep -qx "plymouth quit" "$T/calls" && grep -q "42/100" "$T/tty"'

# a link that can't be removed would run the update at every boot
mkdir "$T/ro"; ln -s "$T/PackageKit/prepared-update" "$T/ro/link"; chmod 555 "$T/ro"
: > "$T/calls"
SCHEMA_SYSUPD_LINK="$T/ro/link" SCHEMA_SYSUPD_CONSOLE="$T/console" SCHEMA_SYSUPD_TTY="$T/tty" SCHEMA_SYSUPD_PLYMOUTH="$T/nobin" \
SCHEMA_SYSUPD_CMDLINE="$T/cmdline" SCHEMA_PK_OFFLINE="$T/pk" SCHEMA_PK_ACTION="$T/action" SCHEMA_PK_RESULTS="$T/results" \
SCHEMA_REBOOT="$T/reboot" SCHEMA_POWEROFF="$T/poweroff" SCHEMA_SYSUPD_HOLD="echo held >> $T/calls" \
    sh scripts/schema-system-update > "$T/out" 2>&1 && rc=0 || rc=$?
chmod 755 "$T/ro"
[ "$(id -u)" = 0 ] || ok "link can't be removed: no reboot loop, boots on" '[ $rc != 0 ] && ! grep -q "^reboot" "$T/calls"'

# a release upgrade by schema-upgrade (#701): what happened to it is on disk before
# and after, and it never runs twice
printf '#!/bin/sh\necho "reboot $*" >> "%s/calls"\n' "$T" > "$T/reboot"
printf '#!/bin/sh\necho "dnf5 $*" >> "%s/calls"\ncp "%s/upg/result" "%s/during" 2>/dev/null\nexit ${STUB_RC:-0}\n' "$T" "$T" "$T" > "$T/dnf5"
PLY=$T/nobin; export SCHEMA_UPGRADE_DIR=$T/upg
echo '{"rpms":[]}' > "$T/libdnf5/offline/transaction.json"
printf 'status = "ready"\n' > "$T/libdnf5/offline/offline-transaction-state.toml"
SUM=$(sha256sum < "$T/libdnf5/offline/transaction.json" | cut -d' ' -f1)
OTHER=$(echo other | sha256sum | cut -d' ' -f1)
upg() {
    chmod -Rf u+w "$T/upg" || :; rm -rf "$T/upg" "$T/during"; mkdir "$T/upg"; dnf_link
    printf 'id=r1\nphase=%s\ntarget=46\nkernel=k\nmanifest=%s\nroot_uuid=u\n' "$1" "${2:-$SUM}" > "$T/upg/run"
}
res() { [ "$(cat "$T/upg/result" 2>/dev/null)" = "$(printf "id=r1\nmanifest=$SUM\nstate=$1${2:+\nexit=$2}")" ]; }
old() { printf "id=${2:-r1}\nmanifest=${3:-$SUM}\nstate=$1\n" > "$T/upg/result"; }
ran() { grep -q ^dnf5 "$T/calls"; }
boots() { grep -q ^reboot "$T/calls"; }
nolink() { [ ! -L "$T/system-update" ]; }
export SCHEMA_INIT_GRUB_ENTRIES="$T/entries" SCHEMA_INIT_STATE_DIR="$T/state" SCHEMA_INIT_CONF_ROOT="$T/etc" PATH="$T/bin:$PATH"
mkdir "$T/entries" "$T/state" "$T/etc"
cat > "$T/bin/grub2-editenv" <<'SH'
#!/bin/sh
test "$1" = - || exit 1
case "$2" in
set) echo "$3" >> "$SCHEMA_INIT_STATE_DIR/writes"
     test -e "$SCHEMA_INIT_STATE_DIR/ignore" || test -e "$SCHEMA_INIT_STATE_DIR/ignore-${3%%=*}" || {
         sed -i "/^${3%%=*}=/d" "$SCHEMA_INIT_STATE_DIR/grubenv"; echo "$3" >> "$SCHEMA_INIT_STATE_DIR/grubenv"; };;
list) cat "$SCHEMA_INIT_STATE_DIR/grubenv";;
esac
SH
chmod +x "$T/bin/grub2-editenv"
held=$T/state/held-kernel
saved=$T/state/grubenv
printf 'linux /vmlinuz-k\noptions root=UUID=x init=/usr/bin/schema-init\n' > "$T/entries/schema-k.conf"
cp "$T/entries/schema-k.conf" "$T/entries/stock-k.conf"
echo k > "$held"
echo saved_entry=schema-newer > "$saved"
upg armed; run
ok "upgrade: boot target even when older, release matching hold" 'res ok 0 && grep -qx saved_entry=schema-k "$saved" && [ ! -e "$held" ]'
echo different > "$held"
rm "$T/entries/schema-k.conf"
upg armed; old ok; run
ok "upgrade: replay selects stock without reinstalling, keeps unrelated hold" '! ran && grep -qx saved_entry=stock-k "$saved" && grep -qx different "$held"'
echo k > "$held"
echo saved_entry=other > "$saved"
touch "$T/state/ignore"
upg armed; run
ok "upgrade: default readback failed, keep hold and report" 'res ok 0 && grep -q "guard remains armed" "$T/out" && grep -qx k "$held"'
rm -f "$T/state/ignore" "$T/state/writes"
touch "$T/etc/boot-default"
upg armed; run
ok "upgrade: missing twin on opted-in box never selects stock" 'grep -q "guard remains armed" "$T/out" && [ ! -e "$T/state/writes" ]'
rm "$T/etc/boot-default"
upg armed; STUB_RC=1 run
ok "upgrade: failed install leaves default alone" '[ ! -e "$T/state/writes" ]'
# a power cut on the install boot, before the install, spends one of the guard's boots:
# GRUB would then go to the snapshot without ever trying the upgraded system
genv() { printf 'saved_entry=schema-k\nboot_success=0\nschema_fallback_id=%s\n%s' "${2:-snap1}" "${1:+boot_counter=$1
}" > "$saved"; rm -f "$T/state/writes"; }
named() { echo name=snap1 >> "$T/upg/run"; }
for c in 1 0 -1; do
    upg armed; named; genv $c; run
    ok "upgrade: counter down to $c after the install: one boot left for the new system" 'res ok 0 && grep -qx boot_counter=2 "$saved" && grep -qx schema_fallback_id=snap1 "$saved" && boots'
done
upg armed; named; old ok; genv 1; run
ok "upgrade: cut between the install and the counter: set on the replay" '! ran && grep -qx boot_counter=2 "$saved" && boots'
for c in 2 3 ""; do
    upg armed; named; genv "$c"; run
    ok "upgrade: counter '$c' needs nothing: not written" 'res ok 0 && ! grep -q boot_counter "$T/state/writes"'
done
upg armed; named; genv 1 other; run
ok "upgrade: the guard of another snapshot is left alone" 'res ok 0 && grep -qx boot_counter=1 "$saved"'
upg armed; named; genv 1; STUB_RC=1 run
ok "upgrade: a failed install gets no extra boot" 'res failed 1 && grep -qx boot_counter=1 "$saved"'
upg armed; named; genv 1; touch "$T/state/ignore-boot_counter"; run; rm "$T/state/ignore-boot_counter"
ok "upgrade: the counter doesn't take: said, still reboots" 'grep -q "without trying the upgrade" "$T/out" && boots'
upg armed; named; genv 1; sed -i s/^saved_entry=.*/saved_entry=old/ "$saved"; touch "$T/state/ignore-saved_entry"; run; rm "$T/state/ignore-saved_entry"
ok "upgrade: the new kernel can't be selected: no extra boot on the wrong one" 'res ok 0 && grep -qx boot_counter=1 "$saved" && boots'
for p in arming armed; do
    upg $p; run
    ok "upgrade ($p): started while dnf runs, ok after" 'grep -qx state=started "$T/during" && res ok 0 && nolink && boots'
done
upg armed; STUB_RC=4 run
ok "upgrade: a failed install is recorded with dnf's exit" 'res failed 4 && nolink && boots'
upg armed $OTHER; run
ok "upgrade: another transaction than the one agreed to is refused" '! ran && grep -qx state=refused "$T/upg/result" && nolink && boots'
upg armed; mv "$T/libdnf5/offline/transaction.json" "$T/tj"; run; mv "$T/tj" "$T/libdnf5/offline/transaction.json"
ok "upgrade: no transaction to compare is refused" '! ran && grep -qx state=refused "$T/upg/result" && nolink && boots'
for s in started interrupted; do
    upg armed; old $s; run
    ok "upgrade: $s before, so never again; boots on" '! ran && res interrupted && nolink && ! boots && [ $rc = 0 ]'
done
upg armed; old ok; run
ok "upgrade: done, but the link was left: not again, reboot" '! ran && res ok && nolink && boots'
upg armed; old refused; run
ok "upgrade: refused earlier, right this time: runs" 'ran && res ok 0'
upg armed; old started r0; run
ok "upgrade: another run's record doesn't count" 'ran && res ok 0'
if [ "$(id -u)" != 0 ]; then
    upg armed; chmod 555 "$T/upg"; : > "$T/console"; run
    ok "upgrade: can't be recorded, so not installed; boots on" '! ran && nolink && ! boots && [ $rc = 0 ] && grep -q "record" "$T/console"'
fi
# a result that is there but can't be read whole may have said "started"
for r in "" "id=r1" "id=r1\nmanifest=$SUM" "id=r1\nmanifest=$SUM\nstate=sta" "state=started"; do
    upg armed; printf "$r" > "$T/upg/result"; run
    ok "upgrade: a damaged result ($(printf "$r" | tr '\n' ' ' | cut -c1-9)...) is not a licence to run again" '! ran && nolink && ! boots && [ $rc = 0 ]'
done
# and it doesn't show that the upgrade had its turn, so another transaction isn't a repair yet
for r in "" "id=r1" "id=r1\nmanifest=$OTHER\nstate=sta" "state=started" "id=r1\nstate=failed"; do
    upg armed $OTHER; printf "$r" > "$T/upg/result"; run
    ok "upgrade: a damaged result ($(printf "$r" | tr '\n' ' ' | cut -c1-9)...) doesn't let another transaction in" '! ran && nolink && ! boots && [ $rc = 0 ]'
done
upg armed $OTHER; : > "$T/upg/result"; run; dnf_link; run
ok "upgrade: once that is recorded, a repair runs" 'ran && boots && grep -qx state=interrupted "$T/upg/result"'
# nor is a damaged run: only what it names, whole, may be installed
for k in phase id manifest; do
    upg armed; sed -i "/^$k=/d" "$T/upg/run"; run
    ok "upgrade: a run without its $k installs nothing" '! ran && nolink'
done
upg armed; : > "$T/upg/run"; run
ok "upgrade: an empty run installs nothing, and says what to do" '! ran && nolink && grep -q "$T/upg/run" "$T/console"'
upg nonsense $OTHER; run
ok "upgrade: an unknown phase doesn't skip the check" '! ran && nolink'
# with a result there too: what can't be compared is not "another transaction", and
# the result is the only good record left
for s in started interrupted ok failed refused; do
    for m in "" "$(echo "$SUM" | cut -c1-20)" "$OTHER"; do
        upg armed; old $s; cp "$T/upg/result" "$T/result.was"
        sed -i "s/^manifest=.*/manifest=$m/" "$T/upg/run"; [ -n "$m" ] || sed -i "/^manifest=/d" "$T/upg/run"
        run
        ok "upgrade: $s, and the run's manifest is '$(echo "$m" | cut -c1-6)': not again, result kept" \
           '! ran && nolink && ! boots && [ $rc = 0 ] && cmp -s "$T/upg/result" "$T/result.was" && grep -q "$T/upg/run" "$T/out"'
    done
done
# a full disk: the file can be made, the write fails
printf '#!/bin/sh\ncp "%s/upg/run" "%s/run.keep" && mount -t tmpfs -o size=4k full "%s/upg" && cp "%s/run.keep" "%s/upg/run" || exit 9\nexec "$@"\n' "$T" "$T" "$T" "$T" "$T" > "$T/fulldisk"
if unshare -rm true 2>/dev/null; then
    upg armed; WRAP="unshare -rm sh $T/fulldisk" run
    ok "upgrade: the disk is full, so not installed; boots on" '! ran && nolink && ! boots && [ $rc = 0 ]'
else echo "  SKIP upgrade: the disk is full (no user namespace)"; fi
# once the run has its result, another transaction is the user's own (a repair, say)
for s in started interrupted ok failed refused; do
    upg armed $OTHER; old $s r1 $OTHER; run
    ok "dnf update after the upgrade ended ($s): as always, record kept" 'ran && boots && grep -qx "state=$s" "$T/upg/result"'
done
upg armed; ln -sfn "$T/PackageKit/prepared-update" "$T/system-update"; run
ok "a Discover update during an upgrade: as always, no record" 'grep -q ^pk "$T/calls" && [ ! -e "$T/upg/result" ] && boots'
for p in confirmed download; do
    upg $p $OTHER; run
    ok "dnf update with a run in phase $p: as always, no record" 'ran && [ ! -e "$T/upg/result" ] && boots'
done
rm -rf "$T/upg"; dnf_link; run
ok "dnf update with no run: as always, no record" 'ran && [ ! -e "$T/upg" ] && boots'
exit $fail
