# HUP onto an older build with two sessions: refused, and both compositors
# keep working through further switches
. "$R/lib.sh"
two_users
pid=$(logind_pid)
cp "$R/schema-logind.py.old" "$R/schema-logind.py"
kill -HUP "$pid"
expect "refused" wait_for 5 logged "re-exec REFUSED"
expect "same pid" kill -0 "$pid"
for i in 1 2 3 4 5; do
    chvt_to 3
    expect "switch $i: bob" front B "$BOB"
    expect "switch $i: alice isolated" back A "$ALICE"
    chvt_to 2
    expect "switch $i: alice" front A "$ALICE"
    expect "switch $i: bob isolated" back B "$BOB"
done
finish
