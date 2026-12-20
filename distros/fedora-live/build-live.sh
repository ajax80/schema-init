#!/bin/bash
# Fedora KDE live ISO that boots schema-init by default (#680). Inside kiwi's
# chroot, schema-migrate --image lays down the rail with both flips done, so
# the live session and any install from it run schema-init; a stock systemd
# entry stays in the boot menu as the fallback.
#   distros/fedora-live/build-live.sh WORKDIR [RELEASE]    (as yourself; it sudos for kiwi)
# RELEASE is 44 (default) or 45. WORKDIR needs ~25 GB; the ISO lands in WORKDIR/out.
set -euo pipefail
REPO=$(cd "$(dirname "$0")/../.." && pwd)
WORK=$(realpath "${1:?usage: build-live.sh WORKDIR [RELEASE]}")
REL=${2:-44}
# Fedora's own spin definitions (moved off pagure to the forge in 2026); bump
# each pin deliberately
KIWI_URL=https://forge.fedoraproject.org/releng/fedora-kiwi-descriptions.git
case "$REL" in
44) KIWI_REF=dfc49a5 ;;
45) KIWI_REF=daf3593 ;;
*) echo "no kiwi pin for Fedora $REL" >&2; exit 1 ;;
esac
mkdir -p "$WORK"

# RPMs from git HEAD, so the ISO carries exactly the commit it is built from,
# built in a fedora:$REL container: built on the host they would be the
# host's release (an fc44 schema-init in an F45 image)
sudo rm -rf "$WORK/rpmbuild" "$WORK/repo" "$WORK/out" "$WORK/out-build"
mkdir -p "$WORK/rpmbuild"
git -C "$REPO" diff --quiet HEAD -- . ':!tests/livetest/boot-logs' ||
    { echo "uncommitted changes in $REPO: commit them first (the RPMs build from HEAD)" >&2; exit 1; }
podman run --rm -v "$REPO":/src:ro,Z -v "$WORK/rpmbuild":/out:Z "registry.fedoraproject.org/fedora:$REL" sh -euc '
    dnf -y -q --disablerepo=fedora-cisco-openh264 install git-core make rpm-build dnf-plugins-core
    git config --global --add safe.directory "*"
    git clone -q /src /work && cd /work
    dnf -y -q --disablerepo=fedora-cisco-openh264 builddep schema-init.spec
    make srpm RELDIR=/out/srpm >/dev/null
    rpmbuild --rebuild --define "_topdir /out" /out/srpm/*.src.rpm' > "$WORK/rpmbuild.log" 2>&1 ||
    { tail -30 "$WORK/rpmbuild.log"; exit 1; }
mkdir -p "$WORK/repo"
cp "$WORK"/rpmbuild/RPMS/*/*.rpm "$WORK/repo/"
createrepo_c -q "$WORK/repo"

[ -d "$WORK/desc/.git" ] || git clone -q "$KIWI_URL" "$WORK/desc"
git -C "$WORK/desc" remote set-url origin "$KIWI_URL"
git -C "$WORK/desc" fetch -q origin
git -C "$WORK/desc" checkout -q -f "$KIWI_REF"
git -C "$WORK/desc" clean -qfdx
# the COPR repo rides in the image, so the installed system takes updates through dnf
install -Dm0644 "$REPO/distros/fedora-live/copr-schema-init.repo" \
    "$WORK/desc/root/etc/yum.repos.d/_copr:copr.fedorainfracloud.org:ajax80:schema-init.repo"

live="$REPO/distros/fedora-live"
source "$live/patch-desc.sh"
patch_config_sh "$WORK/desc/config.sh"
patch_grub_template "$WORK/desc/grub-x86.cfg.iso-template"
packages=(schema-init schema-init-migrate schema-init-wizard schema-init-session seatd egl-wayland)
if [[ $REL == 45 ]]; then packages+=(dbus-daemon); fi
args=()
for package in "${packages[@]}"; do args+=(--add-package "$package"); done

cd "$WORK/desc"
# kiwi-build, Fedora's wrapper, passes --color-output, which kiwi 11 dropped;
# these are its two calls with its generators' arguments
# kaccounts-fedora rides in on kaccounts-integration-qt6's Supplements (stock
# 45-1.4 lacks it); its kded plugin reads a secret, and the passwordless live
# user gets KWallet's create-a-wallet popup over the Welcome Center.
release="schema.$(git -C "$REPO" rev-parse --short HEAD)"
sudo kiwi-ng --type=iso --profile=KDE-Desktop-Live --kiwi-file=Fedora.kiwi \
    system build --description . --target-dir "$WORK/out-build" \
    $(scripts/fedora-live-iso-label-generator Fedora.kiwi KDE-Desktop-Live --output-kiwi-args) \
    --add-repo "file://$WORK/repo,rpm-md,schema-local,1,false,false" \
    "${args[@]}" \
    --delete-package kaccounts-fedora
# root: some of what it checks is unreadable to the build user
sudo "$live/check-image.sh" "$WORK/out-build/build/image-root"
sudo kiwi-ng result bundle --target-dir "$WORK/out-build" --bundle-dir "$WORK/out" --id="$release" \
    --bundle-format="$(scripts/fedora-kiwi-bundle-format-generator Fedora.kiwi KDE-Desktop-Live)"
ls -lh "$WORK"/out/*.iso
