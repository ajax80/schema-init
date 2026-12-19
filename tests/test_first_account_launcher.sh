#!/bin/bash
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
launcher=distros/fedora-kde/scripts/schema-plasma-autologin.sh
sed -n '/^choose_login() {/,/^}/p; /^login_identity() {/,/^}/p; /^finish_setup() {/,/^}/p; /^stop_setup() {/,/^}/p' "$launcher" |
    sed "s|/etc/schema-init/user.conf|$tmp/user.conf|g; s|/etc/passwd|$tmp/passwd|g; s|/run/plasma-setup|$tmp/home|g" > "$tmp/functions"
source "$tmp/functions"
declare -A defaults=([SEAT]=seat1)
ACCOUNT=$tmp/account
export tmp mode claim_rc verify_rc
cat > "$ACCOUNT" <<'SH'
#!/bin/bash
echo "$1" >> "$tmp/actions"
case $1 in
    claim) echo "$mode"; exit "$claim_rc" ;;
    verify) exit "$verify_rc" ;;
    recover) echo reboot ;;
esac
SH
chmod +x "$ACCOUNT"
getent() { grep "^$2:" "$tmp/passwd"; }
id() {
    case "$1 $2" in
        "-u plasma-setup") echo 978 ;;
        "-g "*) echo 1010 ;;
        *) echo 1001 ;;
    esac
}
systemd-tmpfiles() {
    [[ $1 == --create && $2 == /usr/lib/tmpfiles.d/plasma-setup-tmpfiles.conf ]] || return 1
    mkdir -p "$tmp/home/.config/autostart"
    touch "$tmp/home/.config/autostart/plasma-setup.desktop"
}
pgrep() { return "$left"; }
pkill() { [[ $* == "-KILL -u 978" ]]; }
schema-ctl() { echo "$*" >> "$tmp/actions"; }
printf 'plasma-setup:x:978:976::%s/home:/bin/sh\n' "$tmp" > "$tmp/passwd"
echo 'SCHEMA_USER=wrong' > "$tmp/user.conf"
claim_rc=1
mode=normal
if choose_login; then exit 1; fi
claim_rc=0
mode=interrupted
( choose_login )
grep -qx recover "$tmp/actions"
: > "$tmp/actions"
mode=setup
choose_login
login_identity
[[ $SCHEMA_USER == plasma-setup && $SCHEMA_UID == 978 && $SCHEMA_GID == 976 && $SCHEMA_SHELL == /bin/sh ]]
[[ $SCHEMA_DATA_DIRS == "$tmp/home/"* && $SCHEMA_SEAT == "${defaults[SEAT]}" ]]
left=1
SCHEMA_UID=123
if stop_setup; then exit 1; fi
SCHEMA_UID=978
left=2
verify_rc=0
if finish_setup; then exit 1; fi
if grep -q verify "$tmp/actions"; then exit 1; fi
left=1
verify_rc=1
if finish_setup; then exit 1; fi
if grep -q reboot "$tmp/actions"; then exit 1; fi
verify_rc=0
finish_setup
[[ $(grep -c '^reboot --force$' "$tmp/actions") == 1 ]]
rm "$tmp/user.conf"
mode=normal
for who in alice bob; do
    printf '%s:x:1001:1001::/home/%s:/bin/bash\n' "$who" "$who" > "$tmp/passwd"
    choose_login
    login_identity
    [[ $SCHEMA_USER == "$who" && $SCHEMA_UID == 1001 && $SCHEMA_GID == 1010 && $SCHEMA_HOME == "/home/$who" ]]
    [[ $SCHEMA_DATA_DIRS == "/home/$who/"* && $SCHEMA_SHELL == /bin/bash ]]
done
