#!/bin/bash
# Real-KDE half of the VT coordinator check (spec: two real users in Plasma
# on two VTs). Host side:
#   SUDO_PASS=… tests/vt-handoff/kde-check.sh   (never in an argv: see host-sudo.sh)
# Boots a fresh overlay of the installed disk (its autologin user's Plasma on
# VT1), HUP-upgrades the live logind to this tree's build, logs bob into Plasma
# on VT2 in the foreground, opens a labelled Konsole in each desktop that
# captures typed keys to a file, then switches 12 times each way with a
# screendump after each, and types into each desktop to check that only the
# front one receives input.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd); REPO=$(cd "$HERE/../.." && pwd)
DISK=${DISK:-$HOME/Ocean/vm/isotest/isotest.qcow2}
RUN=${RUN:-$(dirname "$DISK")/vtc}; PORT=${PORT:-2224}; GUSER=${GUSER:-ajax80}
PASS=${SUDO_PASS:?SUDO_PASS = the guest user\'s sudo password}; unset SUDO_PASS; export -n PASS
SSHO=(-o ConnectTimeout=5 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -p "$PORT")
g() { ssh -o BatchMode=yes "${SSHO[@]}" "$GUSER@127.0.0.1" "$@"; }
. "$HERE/host-sudo.sh"
root() { sg "$@"; }
mon() { printf '%s\n' "$1" | socat - "UNIX-CONNECT:$RUN/mon.sock" >/dev/null; }
shot() { rm -f "$OUT/$1.ppm"; mon "screendump $OUT/$1.ppm"; for _ in $(seq 25); do [ -s "$OUT/$1.ppm" ] && break; sleep 0.2; done; sleep 0.3; }
# share of pixels brighter than near-black: a desktop (wallpaper, or a
# Konsole window on a black one) is a large share, a console or a dead
# compositor a few percent
lit() { magick "$OUT/$1.ppm" -colorspace gray -threshold 9% -format '%[fx:int(100*mean)]' info:; }

OUT=${OUT:-$RUN/kde}; rm -rf "$OUT"; mkdir -p "$OUT"
[ -f "$RUN/qemu.pid" ] && kill "$(cat "$RUN/qemu.pid")" 2>/dev/null && sleep 2
rm -f "$RUN/overlay.qcow2" "$RUN/mon.sock"
qemu-img create -q -f qcow2 -b "$DISK" -F qcow2 "$RUN/overlay.qcow2" || exit 1
cp "$(dirname "$DISK")/vars.fd" "$RUN/vars.fd"
qemu-system-x86_64 -name vtc -enable-kvm -machine q35 -cpu host -smp 4 -m 6144 \
    -drive if=pflash,format=raw,readonly=on,file=/usr/share/edk2/ovmf/OVMF_CODE.fd \
    -drive if=pflash,format=raw,file="$RUN/vars.fd" \
    -drive file="$RUN/overlay.qcow2",if=none,id=hd,format=qcow2 -device virtio-blk-pci,drive=hd,bootindex=1 \
    -nic user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:$PORT-:22 -device virtio-vga -display none \
    -monitor unix:"$RUN/mon.sock",server,nowait -serial file:"$RUN/serial.log" \
    -pidfile "$RUN/qemu.pid" -daemonize || exit 1
for _ in $(seq 1 60); do
    copy_id "${SSHO[@]}" "$GUSER@127.0.0.1" >/dev/null 2>&1 && break; sleep 4
done
sleep 40
# LOGIND_REV=<rev> runs the same check against another build (a baseline)
if [ -n "${LOGIND_REV:-}" ]; then
    git -C "$REPO" show "$LOGIND_REV:scripts/schema-logind.py" | g 'cat > /tmp/branch-logind.py'
else
    g 'cat > /tmp/branch-logind.py' < "$REPO/scripts/schema-logind.py"
fi
g 'cat > /tmp/kde-guest.sh' < "$HERE/kde-guest.sh"
root env TRACE="${TRACE:-}" bash /tmp/kde-guest.sh setup | tee "$OUT/setup.txt"
grep -q '^ENV-FAIL' "$OUT/setup.txt" && { echo "FAIL: setup — see $OUT/setup.txt"; exit 1; }
# first login (plasmashell, Welcome Center) on llvmpipe saturates the guest
sleep 120
root bash /tmp/kde-guest.sh konsoles
sleep 8
BVT=$(g cat /tmp/bob-vt)
[ -n "${TRACE:-}" ] && root bash /tmp/kde-guest.sh sampler
fails=0; res=()
for i in $(seq 1 12); do
    for vt in 1 "$BVT"; do
        root chvt "$vt"; t0=$(date +%s%N)
        # time to a presented desktop, polled: a fixed sample catches a slow
        # repaint (llvmpipe) as a black frame
        while :; do
            shot "sw$i-vt$vt"; l=$(lit "sw$i-vt$vt"); ms=$(( ($(date +%s%N) - t0) / 1000000 ))
            [ "$l" -ge 20 ] || [ "$ms" -ge 30000 ] && break
        done
        fg=$(g 'cat /sys/class/tty/tty0/active')
        ok=PASS; { [ "$fg" = "tty$vt" ] && [ "$l" -ge 20 ]; } || { ok=FAIL; fails=$((fails+1))
            root bash /tmp/kde-guest.sh diag > "$OUT/diag-sw$i-vt$vt.txt" 2>&1; }
        res+=("switch $i → VT$vt: $fg lit=$l% after ${ms} ms $ok")
        sleep 1
    done
done
# input: bob in front gets the keys, alice's capture stays empty; then the reverse
root pkill -x plasma-welcome; sleep 2
root chvt "$BVT"; sleep 3
for k in b o b 1 ret; do mon "sendkey $k"; sleep 0.15; done; sleep 2
root chvt 1; sleep 3
for k in a j a x 1 ret; do mon "sendkey $k"; sleep 0.15; done; sleep 2
typed=$(root bash /tmp/kde-guest.sh typed)
echo "$typed" > "$OUT/typed.txt"
{ printf '%s\n' "${res[@]}"; echo "$typed"; } | tee "$OUT/results.txt"
grep -qx 'bob: bob1' "$OUT/typed.txt" && grep -qx "$GUSER: ajax1" "$OUT/typed.txt" || { echo "INPUT FAIL"; fails=$((fails+1)); }
root grep -ac "Traceback" /var/log/schema-init/schema-logind.log | sed 's/^/tracebacks=/'
# a compositor that stops answering D-Bus misses the ack deadline; logind
# releases anyway (VTC-09), and a slow return to it is that compositor's stall
root grep -a "ack(s) missing" /var/log/schema-init/schema-logind.log | sort | uniq -c | sed 's/^/acks: /'
if [ -n "${TRACE:-}" ]; then
    root bash /tmp/kde-guest.sh collect
    g 'tar -C /tmp -cf - kde-artifacts' | tar -C "$OUT" -xf -
fi
for f in "$OUT"/*.ppm; do magick "$f" "${f%.ppm}.png" 2>/dev/null && rm -f "$f"; done
echo "fails=$fails"
[ "$fails" = 0 ]
