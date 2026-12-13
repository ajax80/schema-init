#!/bin/sh
# Guest side of the VT coordinator matrix, as root: takes the seat from the
# installed desktop, creates alice and bob, runs cases/*.sh (ONLY="01 04" to pick)
# and writes $R/out/results.tsv as case<TAB>PASS|FAIL<TAB>detail.
R=${R:-/var/tmp/vtc}
export R
OUT=$R/out
rm -rf "$OUT" && mkdir -p "$OUT" || exit 1
: > "$OUT/results.tsv" || exit 1
# The installed logind is a FUNDAMENTAL service: stopped, PID 1 restarts it,
# and it would take the bus name back from the branch's. With its binary moved
# aside the restarts fail and it falls dormant.
schema-ctl stop plasma-autologin >/dev/null 2>&1
[ -f /usr/local/bin/schema-logind.py ] && mv /usr/local/bin/schema-logind.py /usr/local/bin/schema-logind.py.off
schema-ctl stop schema-logind >/dev/null 2>&1
pkill -x kwin_wayland
for p in $(pgrep -f /usr/local/bin/schema-logind.py); do kill "$p"; done
sleep 5
id alice >/dev/null 2>&1 || useradd -m alice
id bob >/dev/null 2>&1 || useradd -m bob
cp "$R/schema-logind.py" "$R/schema-logind.py.branch" || exit 1
for c in $(for p in ${ONLY:-[0-9]}; do ls "$R"/cases/$p*.sh; done); do
    n=$(basename "$c" .sh)
    res=$(cd "$R" && timeout 240 sh -x "$c" 2>"$OUT/$n.trace" | tail -1)
    [ -n "$res" ] || res="FAIL no result (timeout or crash)"
    cp /run/vtc/logind.log "$OUT/$n.logind.log" 2>/dev/null
    for j in /run/vtc/*.jsonl; do [ -f "$j" ] && cp "$j" "$OUT/$n.$(basename "$j")"; done
    cp /run/vtc/setfacl.log "$OUT/$n.setfacl.log" 2>/dev/null
    printf '%s\t%s\t%s\n' "$n" "${res%%[ (]*}" "$res" >> "$OUT/results.tsv" || exit 1
    echo "$n $res"
done
total=$(wc -l < "$OUT/results.tsv")
pass=$(cut -f2 "$OUT/results.tsv" | grep -cx PASS)
echo "$pass/$total PASS" | tee "$OUT/summary"
