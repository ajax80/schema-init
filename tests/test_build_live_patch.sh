#!/bin/bash
set -euo pipefail
live=distros/fedora-live
source "$live/patch-desc.sh"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export LOG="$tmp/log"
printf '%s\n' '#!/bin/bash' 'echo "$SCHEMA_IMAGE_BUILD $*" >> "$LOG"' 'exit "${RC:-0}"' > "$tmp/schema-migrate"
chmod +x "$tmp/schema-migrate"
for dir in tests/fixtures/kiwi-f{44,45}; do
    config=$tmp/config.sh
    cp "$dir/config.sh" "$config"
    patch_config_sh "$config"
    bash -n "$config"
    tail -n 4 "$config" | sed "s|/usr/bin/schema-migrate|$tmp/schema-migrate|" > "$tmp/tail"
    : > "$LOG"
    kiwi_profiles=FEX bash "$tmp/tail"
    kiwi_profiles=KDE-Desktop-Live bash "$tmp/tail"
    [[ $(cat "$LOG") == "1 --image" ]]
    if RC=1 kiwi_profiles=KDE-Desktop-Live bash "$tmp/tail"; then exit 1; fi
    if patch_config_sh "$config"; then exit 1; fi
    sed '/^exit 0$/d' "$dir/config.sh" > "$config"
    if patch_config_sh "$config"; then exit 1; fi
    grub=$tmp/grub
    cp "$dir/grub-x86.cfg.iso-template" "$grub"
    patch_grub_template "$grub"
    grep -qx 'set default="0"' "$grub"
    grep -q '^menuentry "Start Fedora KDE with schema-init"' "$grub"
    grep -q '^menuentry "Start Fedora KDE (stock systemd)"' "$grub"
    mapfile -t linux < <(grep '^[[:space:]]*linux ' "$grub")
    [[ ${#linux[@]} == 4 && ${linux[1]} != *init=* ]]
    for i in 0 2 3; do
        [[ $(grep -o 'init=/usr/bin/schema-init' <<< "${linux[i]}" | wc -l) == 1 ]]
    done
    if patch_grub_template "$grub"; then exit 1; fi
done
svc=$tmp/etc/schema-init/services
state=$tmp/var/lib/schema-init
mkdir -p "$svc" "$state" "$tmp/usr/lib/kernel/install.d"
touch "$svc"/{1..20}.svc "$svc/../boot-default" "$tmp/usr/lib/kernel/install.d/99-schema-init.install"
echo condition=kernel_cmdline:rd.live.image > "$svc/livesys.svc"
echo done | tee "$state/firstboot.state" > "$state/dbus-flip.state"
echo '{"stage":"R3_DONE","image":true}' > "$state/wizard-stage.json"
touch "$svc/machine-id.svc"; echo dep=machine-id > "$svc/dbus.svc"
echo uninitialized > "$tmp/etc/machine-id"
"$live/check-image.sh" "$tmp"
echo 0123456789abcdef0123456789abcdef > "$tmp/etc/machine-id"
if "$live/check-image.sh" "$tmp" 2>"$tmp/error"; then exit 1; fi
grep -q "baked in" "$tmp/error"
echo uninitialized > "$tmp/etc/machine-id"
sed -i s/R3_DONE/R1_PENDING/ "$state/wizard-stage.json"
if "$live/check-image.sh" "$tmp" 2>"$tmp/error"; then exit 1; fi
grep -q R3_DONE "$tmp/error"
