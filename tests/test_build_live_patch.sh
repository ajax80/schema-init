#!/bin/bash
set -euo pipefail
live=distros/fedora-live
source "$live/patch-desc.sh"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export LOG="$tmp/log"
printf '%s\n' '#!/bin/bash' 'echo "$SCHEMA_IMAGE_BUILD $*" >> "$LOG"' 'exit "${RC:-0}"' > "$tmp/schema-migrate"
printf '%s\n' '#!/bin/bash' 'echo "grubenv $*" >> "$LOG"' > "$tmp/grub2-editenv"
chmod +x "$tmp/schema-migrate" "$tmp/grub2-editenv"
for dir in tests/fixtures/kiwi-f{44,45}; do
    config=$tmp/config.sh
    cp "$dir/config.sh" "$config"
    patch_config_sh "$config"
    bash -n "$config"
    tail -n "$(($(wc -l < "$live/image-hook.sh") + 1))" "$config" | sed "s|/usr/bin/schema-migrate|$tmp/schema-migrate|; s|grub2-editenv -|$tmp/grub2-editenv -|" > "$tmp/tail"
    grep -q "$tmp/grub2-editenv" "$tmp/tail"   # never the real one
    : > "$LOG"
    kiwi_profiles=FEX bash "$tmp/tail"
    kiwi_profiles=KDE-Desktop-Live bash "$tmp/tail"
    [[ $(cat "$LOG") == $'1 --image\ngrubenv - unset blsdir' ]]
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
touch "$svc/machine-id.svc"; echo dep=machine-id > "$svc/dbus.svc"; echo args=--exclude-prefix=/etc/resolv.conf > "$svc/tmpfiles.svc"; echo dep=tmpfiles > "$svc/plasma-autologin.svc"
echo uninitialized > "$tmp/etc/machine-id"
sd=$tmp/etc/systemd/system
mkdir -p "$sd"/{multi-user.target.wants,plasma-setup.service.d,display-manager.service.d,selinux-autorelabel.service.d} "$tmp/usr/libexec/schema-init" "$tmp/usr/share/anaconda" "$tmp/boot"
touch "$sd/schema-first-account-gate.service" "$sd"/{plasma-setup,display-manager,selinux-autorelabel}.service.d/50-schema-first-account.conf
ln -s ../schema-first-account-gate.service "$sd/multi-user.target.wants/"
install -m 755 /dev/null "$tmp/usr/libexec/schema-init/schema-first-account"
install -m 755 /dev/null "$tmp/usr/libexec/schema-init/schema-image-finish"
printf '%%post\n/usr/libexec/schema-init/schema-image-finish\n%%end\n' > "$tmp/usr/share/anaconda/interactive-defaults.ks"
touch "$svc/sshd.svc.disabled"
"$live/check-image.sh" "$tmp"
mkdir "$tmp/cwd"; echo 'raise SystemExit("imported from the current directory")' > "$tmp/cwd/json.py"
(check=$PWD/$live/check-image.sh; cd "$tmp/cwd" && "$check" "$tmp")
refuse() { if "$live/check-image.sh" "$tmp" 2>"$tmp/error"; then echo "accepted: $1"; exit 1; fi; grep -q "$1" "$tmp/error"; }
for ticket in boot/schema-init var/lib/schema-init; do
    mkdir -p "$tmp/$ticket"; touch "$tmp/$ticket/first-account"
    refuse "first-account ticket"
    rm "$tmp/$ticket/first-account"
done
mv "$sd/plasma-setup.service.d/50-schema-first-account.conf" "$tmp/held"
refuse plasma-setup.service.d
mv "$tmp/held" "$sd/plasma-setup.service.d/50-schema-first-account.conf"
mkdir -p "$tmp/boot/grub2"; printf '# GRUB Environment Block\nblsdir=/root/var/tmp/x/boot/loader/entries\n' > "$tmp/boot/grub2/grubenv"
refuse blsdir
if [ "$(id -u)" != 0 ]; then   # unreadable is not absent: the check once ran as the build user
    chmod 000 "$tmp/boot/grub2"; refuse PermissionError; chmod 755 "$tmp/boot/grub2"
fi
grep -q '^sudo "$live/check-image.sh"' "$live/build-live.sh"
dm=$live/units/display-manager.conf
pre=$(sed -n "s/^ExecStartPre=.*sh -c '\(.*\)'$/\1/p" "$dm")
[ -n "$pre" ]
dmrun() { sh -c "$(sed "s| /usr/libexec/| $tmp/dm/|g; s| /etc/| $tmp/dm/etc/|g" <<< "$pre")"; }
mkdir -p "$tmp/dm/etc/plasmalogin.conf.d" "$tmp/dm/schema-init"; touch "$tmp/dm/etc/plasmalogin.conf.d/99-plasma-setup.conf"
dmrun; [ ! -e "$tmp/dm/etc/plasmalogin.conf.d/99-plasma-setup.conf" ]   # package removed: login screen stays, autologin goes
printf '#!/bin/sh\necho "$1"; exit 3\n' > "$tmp/dm/schema-init/schema-first-account"; chmod +x "$tmp/dm/schema-init/schema-first-account"
rc=0; out=$(dmrun) || rc=$?; [ "$rc $out" = "3 stock-dm" ]
printf '# GRUB Environment Block\nsaved_entry=x\n' > "$tmp/boot/grub2/grubenv"
mv "$svc/sshd.svc.disabled" "$svc/sshd.svc"
refuse sshd.svc.disabled
mv "$svc/sshd.svc" "$svc/sshd.svc.disabled"
mv "$tmp/usr/share/anaconda/interactive-defaults.ks" "$tmp/held"
refuse interactive-defaults
mv "$svc/tmpfiles.svc" "$tmp/held2"
refuse tmpfiles
mv "$tmp/held2" "$svc/tmpfiles.svc"
cp "$svc/tmpfiles.svc" "$tmp/held3"; : > "$svc/tmpfiles.svc"
refuse "no DNS"
mv "$tmp/held3" "$svc/tmpfiles.svc"
mkdir -p "$tmp/usr/lib/systemd/system"; touch "$tmp/usr/lib/systemd/system/webui-cockpit-ws.service"
refuse webui-cockpit-ws.svc
rm "$tmp/usr/lib/systemd/system/webui-cockpit-ws.service"
mv "$tmp/held" "$tmp/usr/share/anaconda/interactive-defaults.ks"
echo 0123456789abcdef0123456789abcdef > "$tmp/etc/machine-id"
if "$live/check-image.sh" "$tmp" 2>"$tmp/error"; then exit 1; fi
grep -q "baked in" "$tmp/error"
echo uninitialized > "$tmp/etc/machine-id"
sed -i s/R3_DONE/R1_PENDING/ "$state/wizard-stage.json"
if "$live/check-image.sh" "$tmp" 2>"$tmp/error"; then exit 1; fi
grep -q R3_DONE "$tmp/error"
