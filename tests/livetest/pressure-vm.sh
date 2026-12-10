#!/bin/bash
# Real memory pressure against schema-init's survival policy: a 512 MiB VM with
# zram swap, an idle peripheral service holding shmem, and a hog that
# over-commits into zram, churns, then releases. PASS: survival freezes the
# peripheral and reclaims during the hog, thaws after it, and the quiet phase
# before it enters nothing.
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
cc -static -O2 -o "$HERE/pressure-hog" "$HERE/pressure-hog.c" || { echo "HOG BUILD FAILED"; exit 1; }
REPO="${REPO:-$HOME/projects/schema-init}"
KERNEL="${KERNEL:-/lib/modules/$(uname -r)/vmlinuz}"
TIMEOUT="${TIMEOUT:-300}"
WORK=$(mktemp -d /var/tmp/schema-pressure.XXXX); ROOT="$WORK/root"; SERIAL="$WORK/serial.log"
trap 'rm -rf "$WORK"' EXIT
make -C "$REPO" >/dev/null 2>&1 || { echo "BUILD FAILED"; exit 1; }
mkdir -p "$ROOT"/{sbin,bin,usr/bin,lib,etc/schema-init/services,proc,sys,dev,run,tmp}
cp "$REPO/schema-init" "$ROOT/sbin/schema-init"; ln -sf /sbin/schema-init "$ROOT/init"
cp /usr/sbin/busybox "$ROOT/bin/busybox"
for a in sh cat sleep echo grep insmod mkswap swapon dd poweroff mount mkdir head tail; do ln -sf /bin/busybox "$ROOT/bin/$a"; done
for m in lz4hc_compress 842_decompress 842_compress zram; do zstd -dcq "$(modinfo -n $m)" > "$ROOT/lib/$m.ko"; done
cp "$HERE/pressure-hog" "$ROOT/usr/bin/hog"
S="$ROOT/etc/schema-init/services"
cat > "$ROOT/usr/bin/zram-up.sh" <<'X'
#!/bin/sh
{ for m in lz4hc_compress 842_decompress 842_compress; do insmod /lib/$m.ko; done; insmod /lib/zram.ko; echo "insmod=$?"; echo 768M > /sys/block/zram0/disksize; echo "disksize=$?"; mkswap /dev/zram0; echo "mkswap=$?"; swapon /dev/zram0; echo "swapon=$?"; grep zram /proc/swaps; } > /dev/console 2>&1
X
cat > "$ROOT/usr/bin/periph.sh" <<'X'
#!/bin/sh
dd if=/dev/urandom of=/dev/shm/periph bs=1M count=48 2>/dev/null
exec sleep 100000
X
cat > "$ROOT/usr/bin/hog.sh" <<'X'
#!/bin/sh
/usr/bin/hog 640 25 > /dev/console 2>&1
sleep 20
echo "HOG-AFTER $(grep -E 'MemAvailable|SwapFree' /proc/meminfo | tr -s ' ' | tr '\n' ' ')" > /dev/console
echo PRESSURE-END > /dev/console
poweroff -f
X
chmod +x "$ROOT"/usr/bin/*.sh
printf 'name=zram\nexec=/usr/bin/zram-up.sh\noneshot=1\nneeds_root=1\n' > "$S/zram.svc"
printf 'name=periph\nexec=/usr/bin/periph.sh\npriority=peripheral\nneeds_root=1\n' > "$S/periph.svc"
printf 'name=hog\nexec=/usr/bin/hog.sh\noneshot=1\nneeds_root=1\ndep=zram\ndep=periph\nstart_timeout_sec=0\n' > "$S/hog.svc"
( cd "$ROOT" && find . | cpio -o -H newc -R 0:0 2>/dev/null | gzip -9 ) > "$WORK/initramfs.cpio.gz"
timeout "$TIMEOUT" qemu-system-x86_64 -enable-kvm -m 512 -smp 2 -no-reboot -nographic -nic none \
  -kernel "$KERNEL" -initrd "$WORK/initramfs.cpio.gz" \
  -append "console=ttyS0 rdinit=/sbin/schema-init panic=1 loglevel=4" < /dev/null > "$SERIAL" 2>&1 || true
cp "$SERIAL" "$HERE/last-pressure-serial.log"
grep -E 'swapon=|HOG |HOG-AFTER|PRESSURE-END|periph .*(freeze|thaw|reclaim)|hog .*(reclaim)|memory pressure' "$SERIAL"
pass=1
grep -q 'PRESSURE-END' "$SERIAL" || { echo "MISS: run did not finish"; pass=0; }
# nothing may freeze before the hog starts allocating
q=$(grep -nE 'HOG t=[0-9]+ allocating' "$SERIAL" | head -1 | cut -d: -f1)
f=$(grep -nE 'periph .*freeze' "$SERIAL" | head -1 | cut -d: -f1)
t=$(grep -nE 'periph .*thaw' "$SERIAL" | tail -1 | cut -d: -f1)
r=$(grep -nE 'HOG t=[0-9]+ released' "$SERIAL" | head -1 | cut -d: -f1)
[ -n "$f" ] || { echo "MISS: survival never froze the peripheral under real pressure"; pass=0; }
[ -n "$f" ] && [ -n "$q" ] && [ "$f" -lt "$q" ] && { echo "FAIL: froze before pressure"; pass=0; }
grep -qE '(periph|hog) +reclaim' "$SERIAL" || { echo "MISS: no reclaim under pressure"; pass=0; }
[ -n "$t" ] && [ -n "$r" ] && [ "$t" -gt "$f" ] && [ "$t" -gt "$r" ] || { echo "MISS: no thaw after the hog released"; pass=0; }
# one episode: the posture must not flap during sustained pressure
n=$(grep -cE 'periph +freeze' "$SERIAL")
[ "$n" = 1 ] || { echo "FAIL: $n freezes (flapping)"; pass=0; }
[ $pass = 1 ] && echo ">> RESULT: PASS" || echo ">> RESULT: FAIL (serial: $HERE/last-pressure-serial.log)"
