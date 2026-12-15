#!/bin/bash
# Fedora KDE live ISO with schema-init on board (#680). The live session runs
# stock systemd; the installed system opens schema-wizard at first login and
# migrates in place, the same proven path COPR users take.
#   distros/fedora-live/build-live.sh WORKDIR    (as yourself; it sudos for kiwi)
# WORKDIR needs ~25 GB; the ISO lands in WORKDIR/out.
set -euo pipefail
REPO=$(cd "$(dirname "$0")/../.." && pwd)
WORK=$(realpath "${1:?usage: build-live.sh WORKDIR}")
# fedora-kiwi-descriptions f44; bump deliberately, it is Fedora's own spin definition
KIWI_REF=dfc49a5
mkdir -p "$WORK"

# RPMs from git HEAD, so the ISO carries exactly the commit it is built from
sudo rm -rf "$WORK/rpmbuild" "$WORK/repo" "$WORK/out" "$WORK/out-build"
make -C "$REPO" srpm RELDIR="$WORK/rpmbuild/srpm" >/dev/null
ls "$WORK"/rpmbuild/srpm/*.src.rpm >/dev/null
rpmbuild --rebuild --define "_topdir $WORK/rpmbuild" "$WORK"/rpmbuild/srpm/*.src.rpm > "$WORK/rpmbuild.log" 2>&1 ||
    { tail -30 "$WORK/rpmbuild.log"; exit 1; }
mkdir -p "$WORK/repo"
cp "$WORK"/rpmbuild/RPMS/*/*.rpm "$WORK/repo/"
createrepo_c -q "$WORK/repo"

[ -d "$WORK/desc/.git" ] || git clone -q https://pagure.io/fedora-kiwi-descriptions.git "$WORK/desc"
git -C "$WORK/desc" fetch -q origin
git -C "$WORK/desc" checkout -q -f "$KIWI_REF"
git -C "$WORK/desc" clean -qfdx
# the COPR repo rides in the image, so the installed system takes updates through dnf
install -Dm0644 "$REPO/distros/fedora-live/copr-schema-init.repo" \
    "$WORK/desc/root/etc/yum.repos.d/_copr:copr.fedorainfracloud.org:ajax80:schema-init.repo"

cd "$WORK/desc"
# kiwi-build, Fedora's wrapper, passes --color-output, which kiwi 11 dropped;
# these are its two calls with its generators' arguments
release="schema.$(git -C "$REPO" rev-parse --short HEAD)"
sudo kiwi-ng --type=iso --profile=KDE-Desktop-Live --kiwi-file=Fedora.kiwi \
    system build --description . --target-dir "$WORK/out-build" \
    $(scripts/fedora-live-iso-label-generator Fedora.kiwi KDE-Desktop-Live --output-kiwi-args) \
    --add-repo "file://$WORK/repo,rpm-md,schema-local,1,false,false" \
    --add-package schema-init-wizard --add-package schema-init-session
sudo kiwi-ng result bundle --target-dir "$WORK/out-build" --bundle-dir "$WORK/out" --id="$release" \
    --bundle-format="$(scripts/fedora-kiwi-bundle-format-generator Fedora.kiwi KDE-Desktop-Live)"
ls -lh "$WORK"/out/*.iso
