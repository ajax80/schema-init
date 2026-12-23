#!/bin/sh
# An upgrade changes the .svc files the package itself owns. verify must not ask the
# user to accept those (v0.4.42: PID 1 refused to re-exec on every upgraded box), and
# must still report an edit to the same files.
# $F/<name>@<first release>.svc is each version a release shipped before the current one.
set -u
# the .svc loader refuses group-writable files
umask 022
cd "$(dirname "$0")/.."
TD=${TESTDIR:-$PWD/build/test}
T=$TD/shipped F=tests/fixtures/shipped-svc
rm -rf "$T"; mkdir -p "$T"
trap 'rm -rf "$T"' EXIT
fail() { echo "FAIL shipped_svc: $*"; exit 1; }

pkg=$(sed -n 's/^%config(noreplace).*\/services\/\([^/]*\)\.svc$/\1/p' schema-init.spec)
[ -n "$pkg" ] || fail "no packaged .svc found in the spec"

snap() { # out, name, file
    rm -rf "$T/r"; mkdir -p "$T/r/etc/schema-init/services"
    cp "$3" "$T/r/etc/schema-init/services/$2.svc"
    chmod 644 "$T/r/etc/schema-init/services/$2.svc" # a checkout made under umask 002
    ./schema-init --check --root "$T/r" --cmdline "root=UUID=x" > "$1" 2> /dev/null || fail "--check on $3: exit $?"
}

n=0
for old in "$F"/*@*.svc; do
    b=${old##*/} name=
    name=${b%@*}
    snap "$T/old" "$name" "$old"
    snap "$T/new" "$name" "services/$name.svc"
    "$TD/verify-diff" --files "$T/old" "$T/new" > "$T/out" || fail "$b: diff"
    grep -q '^CHANGE\|^FAIL' "$T/out" && fail "$b -> current needs accepting (add it to shipped[] in src/verify_diff.c): $(cat "$T/out")"
    cmp -s "$old" "services/$name.svc" || grep -q '^NOTE' "$T/out" || fail "$b: nothing says it changed"

    # the user's own edit on top of the new file is still theirs to accept
    sed 's/^exec=.*/exec=\/bin\/false/' "services/$name.svc" > "$T/edit.svc"
    snap "$T/new" "$name" "$T/edit.svc"
    "$TD/verify-diff" --files "$T/old" "$T/new" > "$T/out" || fail "$b: diff"
    grep -q '^CHANGE' "$T/out" || fail "$b: an edited exec= went unreported"
    n=$((n + 1))
done
[ "$n" -gt 0 ] || fail "no fixtures"

# every version a release shipped is current or has a fixture. Needs the tags: a
# shallow CI clone has none.
tags=$(git tag -l 'v0.4.*' 2> /dev/null | sort -V | sed -n '/^v0\.4\.29$/,$p')
[ -n "$tags" ] || { echo "ok shipped_svc ($n fixtures; no release tags here, history not checked)"; exit 0; }
for name in $pkg; do
    for t in $tags; do
        git show "$t:services/$name.svc" > "$T/tag.svc" 2> /dev/null || continue
        cmp -s "$T/tag.svc" "services/$name.svc" && continue
        hit=
        for f in "$F/$name"@*.svc; do cmp -s "$T/tag.svc" "$f" && hit=1; done
        [ -n "$hit" ] || fail "$t shipped another $name.svc: save it as $F/$name@${t#v}.svc"
    done
done
echo "ok shipped_svc ($n fixtures)"
