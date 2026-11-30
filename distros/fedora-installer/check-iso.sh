#!/bin/bash
# Check a built installer ISO without booting it: every boot entry (BIOS grub,
# the ISO's UEFI grub, and the El Torito UEFI image mkefiboot rebuilt) carries
# inst.ks, and the kickstart and payload on the ISO are the ones this tree built.
# No root: reads the ISO with xorriso and the FAT boot image with mtools.
#
#   ./check-iso.sh out.iso
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ISO="${1:?usage: check-iso.sh <iso>}"
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT
fail=0
bad() { echo "FAIL: $*"; fail=1; }

volid=$(xorriso -indev "$ISO" -pvd_info 2>/dev/null | sed -n 's/^Volume Id *: //p')
[ -n "$volid" ] || { echo "FAIL: no volume id in $ISO"; exit 1; }
want="inst.ks=hd:LABEL=$volid:/schema.ks"

xorriso -osirrox on -indev "$ISO" \
    -extract /EFI/BOOT/grub.cfg "$T/efi-grub.cfg" \
    -extract /boot/grub2/grub.cfg "$T/bios-grub.cfg" \
    -extract /schema.ks "$T/schema.ks" \
    -extract_boot_images "$T/boot/" >/dev/null 2>&1 || { echo "FAIL: extracting from $ISO"; exit 1; }
# the UEFI firmware boots this image's own grub.cfg, not the ISO's: a mkksiso run
# that skipped mkefiboot leaves it without inst.ks
mtype -i "$T"/boot/eltorito_img*_uefi.img ::/EFI/BOOT/grub.cfg > "$T/eltorito-grub.cfg" ||
    bad "no EFI/BOOT/grub.cfg in the El Torito UEFI image"

for cfg in efi-grub bios-grub eltorito-grub; do
    n=$(grep -cE '^\s*linux(efi)?\s' "$T/$cfg.cfg" || true)
    [ "$n" -gt 0 ] || { bad "$cfg.cfg has no boot entries"; continue; }
    miss=$(grep -E '^\s*linux(efi)?\s' "$T/$cfg.cfg" | grep -vcF -- "$want" || true)
    if [ "$miss" = 0 ]; then echo "ok: $cfg.cfg: $n entries carry $want"; else bad "$cfg.cfg: $miss of $n entries lack $want"; fi
done

if cmp -s "$T/schema.ks" "$HERE/schema.ks"; then echo "ok: /schema.ks is this tree's"; else bad "/schema.ks differs from $HERE/schema.ks"; fi

ls=$(xorriso -indev "$ISO" -find /schema -type f 2>/dev/null)
for f in /schema/bin/schema-init /schema/bin/schema-udev /schema/kernel-install/99-schema-init.install; do
    grep -qxF "'$f'" <<<"$ls" || bad "missing $f"
done
for p in schema-init schema-init-daemons schema-init-session schema-init-migrate; do
    n=$(grep -cE "^'/schema/rpms/$p-[0-9][^/]*\.x86_64\.rpm'$" <<<"$ls" || true)
    [ "$n" = 1 ] || bad "/schema/rpms has $n $p rpms, want 1"
done
[ "$fail" = 0 ] && echo "ok: payload present ($(grep -c . <<<"$ls") files)"
exit "$fail"
