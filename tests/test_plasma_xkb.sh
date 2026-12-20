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
echo x >> "$D/calls"
[ -f "$D/props" ] && cat "$D/props"
B
chmod +x "$T/busctl"
run() { : > "$T/calls"; env -i D="$T" PATH="$T:$PATH" "$@" sh -c ". '$T/fn.sh'; _schema_xkb_defaults; env | grep ^XKB_ | sort | sed 's/XKB_DEFAULT_//' | tr '\n' ' '" 2>"$T/err"; }
is() { [ "$1" = "$2" ] || fail "$3: got '$1'"; }
props() { printf 's "%s"\n' "$@" > "$T/props"; }   # layout variant model options

is "$(run)" "" "no locale1"
grep -q 'no usable' "$T/err" || fail "a missing layout is not logged"
[ "$(wc -l < "$T/calls")" = 1 ] || fail "more than one bus call: each can time out"
props gb '' pc105 ''
is "$(run)" "LAYOUT=gb MODEL=pc105 VARIANT= " "gb"
props us,de ,nodeadkeys pc105 grp:alt_shift_toggle
is "$(run)" "LAYOUT=us,de MODEL=pc105 OPTIONS=grp:alt_shift_toggle VARIANT=,nodeadkeys " "two layouts"
is "$(run XKB_DEFAULT_LAYOUT=fr)" "LAYOUT=fr " "the user's layout wins"
is "$(run XKB_DEFAULT_OPTIONS=ctrl:nocaps)" "LAYOUT=us,de MODEL=pc105 OPTIONS=ctrl:nocaps VARIANT=,nodeadkeys " "the user's options win"
props de '' pc105 ''
is "$(run XKB_DEFAULT_VARIANT=dvorak)" "LAYOUT=de MODEL=pc105 VARIANT= " "a variant without its layout goes"
props 'us, de' ,nodeadkeys pc105 ''
is "$(run)" "" "an unusable layout takes its variant with it"
grep -q 'no usable' "$T/err" || fail "an unusable layout is not logged"
props '' '' '' ''
is "$(run)" "" "none set"
echo "plasma_xkb: PASS"
