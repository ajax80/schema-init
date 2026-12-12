# the grant keeps failing past the fast-retry window, then the dependency
# comes back at ~8 s: bob resumes with nothing else happening
. "$R/lib.sh"
two_users
setfacl_fail m "$CARDN"
chvt_to 3
sleep 7
expect "still paused at 8 s" dev_paused B "$CARD"
heal
expect "resumes on its own" wait_for 15 front B "$BOB"
finish
