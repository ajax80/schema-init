. "$R/lib.sh"
two_users
for i in 1 2 3; do
    chvt_to 3
    expect "round $i: bob owns VT3" front B "$BOB"
    expect "round $i: alice isolated" back A "$ALICE"
    chvt_to 2
    expect "round $i: alice owns VT2" front A "$ALICE"
    expect "round $i: bob isolated" back B "$BOB"
done
finish
