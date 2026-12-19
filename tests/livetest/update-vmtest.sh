#!/bin/bash
# The offline update profile under a real PID 1 (#699): boot 1 has an update
# staged, boot 2 a link to no known updater. Run from anywhere; needs KVM.
set -euo pipefail
REPO=$(cd "$(dirname "$0")/../.." && pwd)
KERNEL=${KERNEL:-/boot/vmlinuz-$(uname -r)}
BB=${BB:-/usr/sbin/busybox}
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
R=$W/root
[ -r "$KERNEL" ] || { echo "cannot read $KERNEL (set KERNEL=)"; exit 1; }
[ -x "$REPO/schema-init" ] || { echo "build schema-init first"; exit 1; }
mkdir -p "$R"/{sbin,bin,usr/bin,usr/libexec/schema-init,etc/schema-init/services,proc,sys,dev,run,tmp}
cp "$REPO/schema-init" "$R/sbin/"; ln -s /sbin/schema-init "$R/init"
make -s -C "$REPO" vm-schema-ctl SCTL="$R/bin/schema-ctl"
cp "$BB" "$R/bin/busybox"
for a in mkfifo kill ls sh cat sleep echo grep readlink rm mkdir mktemp tee stty env head timeout; do ln -s /bin/busybox "$R/bin/$a"; done
cp "$REPO/scripts/schema-system-update" "$R/usr/libexec/schema-init/"
cp "$REPO/services/system-update.svc" "$R/etc/schema-init/services/"
printf '#!/bin/sh\necho REBOOT-ASKED > /dev/console\ngrep -rh "progress line" /run /var/log > /dev/console 2>/dev/null\nexec /bin/schema-ctl reboot\n' > "$R/usr/bin/reboot"
cat > "$R/usr/bin/dnf5" <<'EOF'
#!/bin/sh
echo "UPDATER-START $*" > /dev/console
sleep 3
echo "HELD: $(schema-ctl status desktop | grep held)" > /dev/console
schema-ctl reload > /dev/console 2>&1
schema-ctl add /etc/late.svc > /dev/console 2>&1
(sleep 50) &
sleep 2
echo "AFTER-RELOAD: $(schema-ctl status desktop | grep held)" > /dev/console
echo "[1/1] progress line"
EOF
chmod +x "$R"/usr/bin/*
svc() { printf 'name=%s\nexec=/bin/sh\nargs=-c\nargs=%s\nneeds_root=1\n%s' "$1" "$2" "$3" > "$R/etc/schema-init/services/$1.svc"; }
svc dbus 'echo DBUS-UP > /dev/console; exec sleep 1000' ''
svc desktop 'echo DESKTOP-UP > /dev/console; exec sleep 1000' ''
svc unrelated 'echo UNRELATED-UP > /dev/console; exec sleep 1000' ''
svc stopper 'sleep 4; echo BOOTED-ON > /dev/console; exec schema-ctl poweroff' $'oneshot=1\ndep=desktop\n'
chmod 644 "$R"/etc/schema-init/services/*

printf 'name=late\nexec=/bin/sh\nargs=-c\nargs=echo LATE-UP > /dev/console; exec sleep 1000\nneeds_root=1\n' > "$R/etc/late.svc"; chmod 644 "$R/etc/late.svc"

boot() { # name link-target
    ln -sfn "$2" "$R/system-update"
    (cd "$R" && find . | cpio -o -H newc -R 0:0 2>/dev/null | gzip -1) > "$W/$1.img"
    timeout 60 qemu-system-x86_64 -enable-kvm -m 512 -smp 2 -no-reboot -nographic -nic none \
        -kernel "$KERNEL" -initrd "$W/$1.img" \
        -append "console=ttyS0 rdinit=/sbin/schema-init panic=1 loglevel=4" \
        < /dev/null > "$W/$1.log" 2>&1 || echo "boot $1: no clean end"
}
boot staged /usr/lib/sysimage/libdnf5/offline
boot unknown /nowhere
fail=0
has()  { grep -aq "$2" "$W/$1.log" && echo "  ok  $3" || { echo "  FAIL $3"; fail=1; }; }
hasnt() { ! grep -aq "$2" "$W/$1.log" && echo "  ok  $3" || { echo "  FAIL $3"; fail=1; }; }
has staged "UPDATER-START offline _execute" "staged: the updater runs"
has staged DBUS-UP "staged: what it needs starts"
has staged "HELD: held" "staged: status says held"
has staged "AFTER-RELOAD: held" "staged: a reload mid-update holds too"
hasnt staged "DESKTOP-UP\|UNRELATED-UP\|BOOTED-ON\|LATE-UP" "staged: nothing else starts, up to the reboot"
has staged "late held until" "staged: a service added mid-update is held"
has staged "progress line" "staged: progress reaches the log"
has staged REBOOT-ASKED "staged: reboots when done, though a child of the updater lives on"
has unknown "DESKTOP-UP" "unknown link: the desktop starts"
has unknown "UNRELATED-UP" "unknown link: so does the rest"
has unknown BOOTED-ON "unknown link: the boot completes"
if [ $fail = 1 ]; then cp "$W"/*.log "${OUT:-/tmp}/"; echo "serial logs in ${OUT:-/tmp}"; fi
exit $fail
