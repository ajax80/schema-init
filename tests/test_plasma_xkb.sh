#!/bin/sh
# plasma-session-start.sh hands kwin the system keyboard layout, as
# startplasma-wayland does; without it every install typed US.
set -u
cd "$(dirname "$0")/.."
S=distros/fedora-kde/scripts/plasma-session-start.sh
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
fail() { echo "FAIL plasma_xkb: $*"; exit 1; }
sed -n '/^_schema_xkb_defaults() {$/,/^}$/p' "$S" > "$T/fn.sh"
[ -s "$T/fn.sh" ] || fail "no _schema_xkb_defaults() in $S"
call=$(grep -n '^_schema_xkb_defaults$' "$S" | cut -d: -f1)
kwin=$(grep -n '^/usr/bin/kwin_wayland ' "$S" | cut -d: -f1)
[ -n "$call" ] && [ "$call" -lt "$kwin" ] || fail "not called before kwin starts"
cat > "$T/busctl" <<'B'
#!/bin/sh
for p; do :; done
[ -f "$D/$p" ] || exit 1
cat "$D/$p"
B
chmod +x "$T/busctl"
run() { env -i D="$T" PATH="$T:$PATH" "$@" sh -c ". '$T/fn.sh'; _schema_xkb_defaults; env | grep ^XKB_ | sort | tr '\n' ' '"; }
is() { [ "$1" = "$2" ] || fail "$3: got '$1'"; }

is "$(run)" "" "no locale1"
echo 's "pc105"' > "$T/X11Model"; echo 's "gb"' > "$T/X11Layout"
echo 's ""' > "$T/X11Variant"; echo 's ""' > "$T/X11Options"
is "$(run)" "XKB_DEFAULT_LAYOUT=gb XKB_DEFAULT_MODEL=pc105 " "gb"
echo 's "us,de"' > "$T/X11Layout"; echo 's ",nodeadkeys"' > "$T/X11Variant"
echo 's "grp:alt_shift_toggle"' > "$T/X11Options"
is "$(run)" "XKB_DEFAULT_LAYOUT=us,de XKB_DEFAULT_MODEL=pc105 XKB_DEFAULT_OPTIONS=grp:alt_shift_toggle XKB_DEFAULT_VARIANT=,nodeadkeys " "two layouts"
is "$(run XKB_DEFAULT_LAYOUT=fr)" "XKB_DEFAULT_LAYOUT=fr " "the user's own wins"
echo "plasma_xkb: PASS"
