# one session: HUP onto the older build is allowed and its VT switching works
. "$R/lib.sh"
reset
start_logind
session 11 alice 2
chvt_to 2
comp A 11 alice
pid=$(logind_pid)
cp "$R/schema-logind.py.old" "$R/schema-logind.py"
kill -HUP "$pid"
expect "legacy handoff" wait_for 10 logged "(legacy handoff)"
sleep 3
expect "same pid" kill -0 "$pid"
for i in 1 2 3 4 5; do
    chvt_to 4
    expect "switch $i: alice not master on VT4" st_is A master False
    chvt_to 2
    expect "switch $i: alice master again" wait_for 5 st_is A master True
done
finish
