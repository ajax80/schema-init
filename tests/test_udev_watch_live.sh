#!/bin/bash
set -euo pipefail
if (( EUID != 0 )); then
    echo "SKIP: requires root in a schema-udev VM"
    exit 0
fi
if [[ ! -e /etc/schema-init/schema-udev.live ]] || ! pgrep -x schema-udev >/dev/null; then
    echo "SKIP: requires live schema-udev"
    exit 0
fi
tmp=$(mktemp -d)
loop=
cleanup() {
    if [[ -n $loop ]]; then losetup -d "$loop"; fi
    rm -f "$tmp/disk"
    rmdir "$tmp"
}
trap cleanup EXIT
truncate -s 64M "$tmp/disk"
loop=$(losetup --find --show "$tmp/disk")
sleep 1
previous=
for pass in 1 2; do
    uuid=$(cat /proc/sys/kernel/random/uuid)
    mkfs.ext4 -qF -U "$uuid" "$loop"
    [[ $(blkid -p -o value -s UUID "$loop") == "$uuid" ]]
    for _ in {1..100}; do
        if udevadm info -q property "$loop" | grep -Fx "ID_FS_UUID=$uuid" &&
            [[ $(lsblk -ndo UUID "$loop") == "$uuid" && /dev/disk/by-uuid/$uuid -ef $loop ]] &&
            [[ -z $previous || ! -L /dev/disk/by-uuid/$previous ]]; then
            previous=$uuid
            break
        fi
        sleep 0.1
    done
    if [[ $previous != "$uuid" ]]; then
        echo "FAIL: format $pass on $loop did not publish $uuid and retire $previous" >&2
        exit 1
    fi
done
echo "PASS: both formats visible without a manual trigger"
