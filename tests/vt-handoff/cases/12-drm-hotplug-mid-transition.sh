# a new seat node appears while alice's release waits on its ack deadline:
# it ends up bob's, never alice's
. "$R/lib.sh"
ACKS_A=withhold two_users
timeout 10 chvt 3 &
j1=$!
sleep 0.1
mknod /dev/dri/card9 c 226 9
printf 'G:uaccess\nQ:uaccess\nE:DEVNAME=/dev/dri/card9\n' > /run/udev/data/.c226:9
mv /run/udev/data/.c226:9 /run/udev/data/c226:9
wait "$j1"
sleep 2
expect "bob granted the new node" wait_for 5 acl "$BOB" /dev/dri/card9
expect "alice never holds it" no_acl "$ALICE" /dev/dri/card9
expect "bob owns VT3" front B "$BOB"
finish
