# every grant fails slowly: the switch still completes on the step deadline
. "$R/lib.sh"
two_users
echo 0.4 > $O/setfacl-sleep
setfacl_fail m '*'
t=$(date +%s%N)
timeout 10 chvt 3
wait_for 8 is_fg 3
el=$(ms_since "$t")
sleep 3
expect "switch done in under 4 s (${el} ms)" [ "$el" -lt 4000 ]
expect "bob not granted" no_acl "$BOB"
expect "bob's DRM paused" dev_paused B "$CARD"
heal
expect "recovers" wait_for 15 front B "$BOB"
finish
