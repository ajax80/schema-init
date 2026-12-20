#!/bin/sh
# schema-image-finish runs in the installed target from Anaconda's %post: ticket
# first, then the default entry; no ticket means plain Fedora with the gate gone.
set -eu
HERE=$(cd "$(dirname "$0")/.." && pwd)
F="$HERE/scripts/schema-image-finish"
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
fail() { echo "FAIL: $*"; cat "$R/var/log/schema-init/image-finish.log" 2>/dev/null; exit 1; }
MID=0123456789abcdef0123456789abcdef
K=7.3.9-300.fc45.x86_64
GATE="etc/systemd/system/schema-first-account-gate.service
etc/systemd/system/multi-user.target.wants/schema-first-account-gate.service
etc/systemd/system/plasma-setup.service.d/50-schema-first-account.conf
etc/systemd/system/selinux-autorelabel.service.d/50-schema-first-account.conf
etc/systemd/system/display-manager.service.d/50-schema-first-account.conf"

mkdir -p "$T/bin"
cat > "$T/bin/grub2-editenv" <<'STUB'
#!/bin/sh
[ "$1" = - ] || exit 9
case "$2" in
list) cat "$ENVF" ;;
set) [ -z "${SET_FAILS:-}" ] || exit 0
     sed -i /^saved_entry=/d "$ENVF"; echo "$3" >> "$ENVF" ;;
esac
STUB
cat > "$T/bin/first-account" <<'STUB'
#!/bin/sh
echo "$1 $(sed -n s/^saved_entry=//p "$ENVF")" >> "$CALLS"
exit "${ISSUE_RC:-0}"
STUB
chmod +x "$T/bin/"*

setup() {
    R="$T/root"; rm -rf "$R"; export ENVF="$T/env" CALLS="$T/calls"
    : > "$CALLS"
    mkdir -p "$R/boot/loader/entries" "$R/etc/schema-init"
    echo $MID > "$R/etc/machine-id"; touch "$R/etc/schema-init/boot-default"
    printf 'root:x:0:0::/root:/bin/bash\nplasma-setup:x:978:978::/run/plasma-setup:/bin/sh\nnobody:x:65534:65534::/:/sbin/nologin\n' > "$R/etc/passwd"
    for k in $K 9.9.9-1.fc45.x86_64; do
        touch "$R/boot/vmlinuz-$k" "$R/boot/initramfs-$k.img"
        for p in $MID schema; do
            x=; [ $p = schema ] && x=" init=/usr/sbin/schema-init"
            printf 'title x selinux=0 y\nversion %s\nlinux /vmlinuz-%s\ninitrd /initramfs-%s.img\noptions root=UUID=a ro%s\n' $k $k $k "$x" > "$R/boot/loader/entries/$p-$k.conf"
        done
    done
    printf '# GRUB Environment Block\nsaved_entry=%s-%s\nboot_success=1\n' $MID $K > "$ENVF"
    mkdir -p "$R/etc/selinux" "$R/etc/default" "$R/etc/kernel" "$R/proc"
    printf '# SELINUX=disabled is explained here\nSELINUX=disabled\nSELINUXTYPE=targeted\n' > "$R/etc/selinux/config"
    echo '# selinux=0 stays in comments
GRUB_CMDLINE_LINUX="selinux=0 rhgb selinux=0 quiet selinux=0"
GRUB_CMDLINE_LINUX_DEFAULT="selinux=0"
GRUB_DISTRIBUTOR="a selinux=0 b"' > "$R/etc/default/grub"
    echo 'selinux=0 root=UUID=a ro x.selinux=0 selinux=0-extra selinux=0' > "$R/etc/kernel/cmdline"
    echo 'root=live:CDLABEL=x quiet' > "$R/proc/cmdline"
    sed -i 's/ ro\b/ ro selinux=0/' "$R"/boot/loader/entries/*.conf
    for g in $GATE; do mkdir -p "$R/${g%/*}"; touch "$R/$g"; done
}
run() { PATH="$T/bin:$PATH" SCHEMA_ROOT="$R" SCHEMA_FIRST_ACCOUNT="$T/bin/first-account" sh "$F"; }
default() { sed -n s/^saved_entry=//p "$ENVF"; }
selinux_on() {
    grep -qx SELINUX=enforcing "$R/etc/selinux/config" && grep -q '^# SELINUX=disabled' "$R/etc/selinux/config" &&
        [ -e "$R/.autorelabel" ] && [ "$(cat "$R/etc/kernel/cmdline")" = 'root=UUID=a ro x.selinux=0 selinux=0-extra' ] &&
        [ "$(cat "$R/etc/default/grub")" = '# selinux=0 stays in comments
GRUB_CMDLINE_LINUX="rhgb quiet"
GRUB_CMDLINE_LINUX_DEFAULT=""
GRUB_DISTRIBUTOR="a selinux=0 b"' ] &&
        ! grep -q "^options.*selinux=0" "$R"/boot/loader/entries/*.conf &&
        [ "$(grep -l "^title x selinux=0 y$" "$R"/boot/loader/entries/*.conf | wc -l)" = 4 ]
}
gate() { n=0; for g in $GATE; do [ ! -e "$R/$g" ] || n=$((n+1)); done; echo $n; }

setup; run || fail "normal run"
[ "$(default)" = schema-$K ] || fail "default is $(default), not the twin of the installed kernel"
[ "$(cat "$CALLS")" = "issue $MID-$K" ] || fail "ticket must be issued before the default moves: $(cat "$CALLS")"
[ "$(gate)" = 5 ] || fail "gate removed on success"
selinux_on || fail "the installer's SELinux-off was left in place"

setup; export ISSUE_RC=1; run && fail "issue failure reported as success"; unset ISSUE_RC
[ "$(default)" = $MID-$K ] || fail "no ticket must leave the stock default"
[ "$(gate)" = 0 ] || fail "no ticket must remove the gate, or nobody can make an account"
selinux_on || fail "SELinux must come back without a ticket too"

setup; echo 'root=live:CDLABEL=x selinux=0' > "$R/proc/cmdline"; run || fail "selinux=0 run"
grep -qx SELINUX=disabled "$R/etc/selinux/config" && grep -q selinux=0 "$R/etc/kernel/cmdline" ||
    fail "overrode someone who booted the stick with selinux=0"

setup; echo 'ann:x:1000:1000::/home/ann:/bin/bash' >> "$R/etc/passwd"; run || fail "account run"
[ ! -s "$CALLS" ] || fail "issued a ticket over an existing account"
[ "$(default)" = schema-$K ] || fail "existing account: default"

bad() { run && fail "$1: reported success"; [ "$(default)" = "$2" ] || fail "$1: default $(default)"; [ "$(gate)" = 5 ] || fail "$1: gate"; }
setup; rm "$R/boot/loader/entries/schema-$K.conf"; bad "no twin" $MID-$K
setup; rm "$R/boot/initramfs-$K.img"; bad "no initramfs" $MID-$K
setup; sed -i 's/ init=.*//' "$R/boot/loader/entries/schema-$K.conf"; bad "twin without init" $MID-$K
setup; sed -i 's/$/ init=\/usr\/sbin\/schema-init/' "$R/boot/loader/entries/schema-$K.conf"; bad "two init args" $MID-$K
setup; sed -i "s/^saved_entry=.*/saved_entry=$MID-0-rescue/" "$ENVF"; bad "rescue default" $MID-0-rescue
setup; rm "$R/etc/schema-init/boot-default"; bad "not opted in" $MID-$K
setup; export SET_FAILS=1; bad "write not read back" $MID-$K; unset SET_FAILS
echo "PASS: image finish"
