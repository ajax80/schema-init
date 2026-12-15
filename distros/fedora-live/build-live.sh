#!/bin/bash
# Fedora KDE live ISO with schema-init on board (#680). The live session runs
# stock systemd; the installed system opens schema-wizard at first login and
# migrates in place, the same proven path COPR users take.
#   sudo distros/fedora-live/build-live.sh WORKDIR
# WORKDIR needs ~25 GB; the ISO lands in WORKDIR/out.
set -euo pipefail
REPO=$(cd "$(dirname "$0")/../.." && pwd)
WORK=$(realpath "${1:?usage: build-live.sh WORKDIR}")
FEDORA=44
# fedora-kiwi-descriptions f44; bump deliberately, it is Fedora's own spin definition
KIWI_REF=dfc49a5
mkdir -p "$WORK"

# RPMs from git HEAD, so the ISO carries exactly the commit it is built from
rm -rf "$WORK/rpmbuild" "$WORK/repo"
make -C "$REPO" srpm RELDIR="$WORK/rpmbuild/srpm" >/dev/null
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

rm -rf "$WORK/out" "$WORK/out-build"
cd "$WORK/desc"
./kiwi-build --kiwi-file=Fedora.kiwi --image-type=iso --image-profile=KDE-Desktop-Live \
    --image-release="schema.$(git -C "$REPO" rev-parse --short HEAD)" --output-dir "$WORK/out" -- \
    --add-repo "file://$WORK/repo,rpm-md,schema-local,1,false,false" \
    --add-package schema-init-wizard --add-package schema-init-session
ls -lh "$WORK"/out/*.iso
