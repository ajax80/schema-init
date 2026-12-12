# Same uid, nothing changed → no ACL churn: an idle seat with session files
# rewritten makes no setfacl call, and a same-uid hand-off on one VT (greeter
# → session) moves the seat without revoking. (A switch between two VTs does
# revoke: the release can't know the target, and the departing uid loses its
# ACLs first, per the design.)
. "$R/lib.sh"
reset
start_logind
session 11 alice 2
chvt_to 2
comp A 11 alice
: > $O/setfacl.log
touch /run/systemd/sessions/11
sleep 3
expect "idle: no setfacl call" test ! -s $O/setfacl.log
session 13 alice 2
comp A2 13 alice
sleep 1
expect "hand-off: no revoke for alice" sh -c "! grep -q -- '-x u:$ALICE' $O/setfacl.log"
expect "hand-off: the new session owns VT2" front A2 "$ALICE"
expect "hand-off: the old one is paused" st_is A master False
expect "hand-off: transfer logged" logged "VT 2 transferred from session 11"
finish
