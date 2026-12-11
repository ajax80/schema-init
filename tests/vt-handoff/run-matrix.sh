#!/bin/bash
# Host side of the VT coordinator matrix.
#
#   SUDO_PASS=… tests/vt-handoff/run-matrix.sh          all 34 cases
#   ONLY=05 SUDO_PASS=… tests/vt-handoff/run-matrix.sh  one case
#
# Boots a throwaway overlay of an installed schema-init KDE disk (DISK, the
# ISO gate's install), stages this tree's logind, the rig and the downgrade
# target (OLD_REV's logind) into the guest over ssh, runs matrix.sh as root and
# copies the results back. The netinst ISO is an installer, not a live image,
# so a real install is what gives the rig KDE, schema-udev and uaccess nodes.
# REUSE=1 runs against an overlay VM that is already up.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
DISK=${DISK:-$HOME/Ocean/vm/isotest/isotest.qcow2}
RUN=${RUN:-$(dirname "$DISK")/vtc}
PORT=${PORT:-2224}
GUSER=${GUSER:-ajax80}
PASS=${SUDO_PASS:?SUDO_PASS = the guest user\'s sudo password}
OLD_REV=${OLD_REV:-256bdba}
SSHO=(-o ConnectTimeout=5 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -p "$PORT")
g() { ssh -o BatchMode=yes "${SSHO[@]}" "$GUSER@127.0.0.1" "$@"; }

if [ "${REUSE:-0}" != 1 ]; then
    [ -f "$RUN/qemu.pid" ] && kill "$(cat "$RUN/qemu.pid")" 2>/dev/null && sleep 2
    mkdir -p "$RUN"
    rm -f "$RUN/overlay.qcow2"
    qemu-img create -q -f qcow2 -b "$DISK" -F qcow2 "$RUN/overlay.qcow2" || exit 1
    cp "$(dirname "$DISK")/vars.fd" "$RUN/vars.fd"
    qemu-system-x86_64 -name vtc -enable-kvm -machine q35 -cpu host -smp 4 -m 4096 \
        -drive if=pflash,format=raw,readonly=on,file=/usr/share/edk2/ovmf/OVMF_CODE.fd \
        -drive if=pflash,format=raw,file="$RUN/vars.fd" \
        -drive file="$RUN/overlay.qcow2",if=none,id=hd,format=qcow2 -device virtio-blk-pci,drive=hd,bootindex=1 \
        -nic user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:$PORT-:22 -device virtio-vga -display none \
        -monitor unix:"$RUN/mon.sock",server,nowait -serial file:"$RUN/serial.log" \
        -pidfile "$RUN/qemu.pid" -daemonize || exit 1
    for _ in $(seq 1 60); do
        sshpass -p "$PASS" ssh-copy-id "${SSHO[@]}" "$GUSER@127.0.0.1" >/dev/null 2>&1 && break
        sleep 4
    done
    g true || { echo "guest never answered ssh" >&2; exit 1; }
    sleep 20    # let the autologin desktop finish starting before taking the seat
fi

STAGE=$(mktemp -d)
cp -r "$HERE"/. "$STAGE/"
cp "$REPO/scripts/schema-logind.py" "$STAGE/schema-logind.py"
git -C "$REPO" show "$OLD_REV:scripts/schema-logind.py" > "$STAGE/schema-logind.py.old" || exit 1
tar -C "$STAGE" -czf - . | g 'cat > /tmp/vtc-stage.tgz'
g "echo '$PASS' | sudo -S -p '' sh -c 'rm -rf /var/tmp/vtc && mkdir -p /var/tmp/vtc && tar -xzf /tmp/vtc-stage.tgz -C /var/tmp/vtc && chown -R root:root /var/tmp/vtc && chmod -R a+rX /var/tmp/vtc'"
rm -rf "$STAGE"

g "echo '$PASS' | sudo -S -p '' env ONLY='${ONLY:-}' sh /var/tmp/vtc/matrix.sh" | tee "$RUN/matrix.out"
rm -rf "$RUN/out"
g 'tar -czf - -C /var/tmp/vtc out' | tar -xzf - -C "$RUN"
cp "$RUN/out/results.tsv" "$HERE/last-results.tsv"
echo ">> results: $HERE/last-results.tsv  logs: $RUN/out/"
if [ "${KEEP:-0}" != 1 ] && [ "${REUSE:-0}" != 1 ]; then
    g "echo '$PASS' | sudo -S -p '' poweroff" >/dev/null 2>&1
    sleep 10
    [ -f "$RUN/qemu.pid" ] && kill "$(cat "$RUN/qemu.pid")" 2>/dev/null
fi
! cut -f2 "$HERE/last-results.tsv" | grep -qvx PASS
