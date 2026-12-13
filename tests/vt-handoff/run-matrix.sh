#!/bin/bash
# Host side of the VT coordinator matrix.
#
#   SUDO_PASS=… tests/vt-handoff/run-matrix.sh          every case
#   ONLY=05 SUDO_PASS=… tests/vt-handoff/run-matrix.sh  one case
#
# Boots a throwaway overlay of an installed schema-init KDE disk (DISK, the
# ISO gate's install), stages this tree's logind, the rig and the downgrade
# target (OLD_REV's logind) into the guest over ssh, runs matrix.sh as root and
# copies the results back. The netinst ISO is an installer, not a live image,
# so a real install is what gives the rig KDE, schema-udev and uaccess nodes.
# REUSE=1 runs against an overlay VM that is already up.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
RESULT=$HERE/last-results.tsv
rm -f "$RESULT"
REPO=$(cd "$HERE/../.." && pwd)
DISK=${DISK:-$HOME/Ocean/vm/isotest/isotest.qcow2}
RUN=${RUN:-$(dirname "$DISK")/vtc}
PORT=${PORT:-2224}
GUSER=${GUSER:-ajax80}
PASS=${SUDO_PASS:?SUDO_PASS = the guest user\'s sudo password}; unset SUDO_PASS; export -n PASS
OLD_REV=${OLD_REV:-256bdba}
SSHO=(-o ConnectTimeout=5 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -p "$PORT")
g() { ssh -o BatchMode=yes "${SSHO[@]}" "$GUSER@127.0.0.1" "$@"; }
. "$HERE/host-sudo.sh"

declare -A cases=()
ids=()
for file in "$HERE"/cases/[0-9][0-9]-*.sh; do
    [[ -f $file ]] || exit 1
    name=${file##*/}
    ids+=("${name:0:2}")
    cases[${name:0:2}]=${name%.sh}
done
if [[ -v ONLY ]]; then
    read -ra ids <<< "${ONLY//$'\n'/ }"
    (( ${#ids[@]} )) || { echo "Empty ONLY" >&2; exit 1; }
fi
expected=()
for id in "${ids[@]}"; do
    if [[ ! $id =~ ^[0-9]{2}$ || ! -v cases[$id] ]]; then
        echo "Unknown or duplicate case: $id" >&2
        exit 1
    fi
    expected+=("${cases[$id]}")
    unset 'cases[$id]'
done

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
        copy_id "${SSHO[@]}" "$GUSER@127.0.0.1" >/dev/null 2>&1 && break
        sleep 4
    done
    g true || { echo "guest never answered ssh" >&2; exit 1; }
    sleep 20    # let the autologin desktop finish starting before taking the seat
fi

STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
cp -r "$HERE"/. "$STAGE/"
cp "$REPO/scripts/schema-logind.py" "$STAGE/schema-logind.py"
git -C "$REPO" show "$OLD_REV:scripts/schema-logind.py" > "$STAGE/schema-logind.py.old" || exit 1
tar -C "$STAGE" -czf - . | g 'cat > /tmp/vtc-stage.tgz'
sg sh -c 'rm -rf /var/tmp/vtc && mkdir -p /var/tmp/vtc && tar -xzf /tmp/vtc-stage.tgz -C /var/tmp/vtc && chown -R root:root /var/tmp/vtc && chmod -R a+rX /var/tmp/vtc'
printf '%s\n' "${expected[@]}" > "$STAGE/expected"

sg env ONLY="${ids[*]}" sh /var/tmp/vtc/matrix.sh | tee "$RUN/matrix.out"
rm -rf "$RUN/out"
g 'tar -czf - -C /var/tmp/vtc out' | tar -xzf - -C "$RUN"
awk -F '\t' '
    NR == FNR { wanted[$1] = 1; next }
    NF != 3 || !($1 in wanted) || $2 !~ /^(PASS|FAIL)$/ { exit 1 }
    { delete wanted[$1] }
    END { if (length(wanted)) exit 1 }
' "$STAGE/expected" "$RUN/out/results.tsv" || { echo "Invalid or incomplete matrix results" >&2; exit 1; }
tmp=$(mktemp "$RESULT.XXXXXX")
trap 'rm -rf "$STAGE"; rm -f "$tmp"' EXIT
cp "$RUN/out/results.tsv" "$tmp"
mv -fT "$tmp" "$RESULT"
echo ">> results: $HERE/last-results.tsv  logs: $RUN/out/"
if [ "${KEEP:-0}" != 1 ] && [ "${REUSE:-0}" != 1 ]; then
    sg poweroff >/dev/null 2>&1 || true
    sleep 10
    [ -f "$RUN/qemu.pid" ] && kill "$(cat "$RUN/qemu.pid")" 2>/dev/null || true
fi
awk -F '\t' '$2 != "PASS" { exit 1 }' "$RESULT"
