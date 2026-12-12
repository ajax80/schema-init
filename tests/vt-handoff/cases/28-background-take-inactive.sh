# a background TakeDevice gets devices that are already inert
. "$R/lib.sh"
reset
start_logind
session 11 alice 2
session 12 bob 3
chvt_to 2
comp A 11 alice
comp B 12 bob
expect "card handed out inactive, not master" grep -q "\"key\": \[226, [0-9]*\], \"inactive\": true, \"master\": false" $O/B.jsonl
expect "evdev handed out inactive, revoked" grep -q '"inactive": true, "master": null, "reads": "ENODEV"' $O/B.jsonl
expect "alice untouched" front A "$ALICE"
finish
