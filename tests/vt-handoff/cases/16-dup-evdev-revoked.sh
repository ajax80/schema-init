# a dup of the paused session's evdev fd is dead too (one open file)
. "$R/lib.sh"
two_users
chvt_to 3
expect "alice's evdev fd reads ENODEV" st_is A evdev ENODEV
expect "and its dup" st_is A dup ENODEV
expect "recorded at the pause itself" grep -q '"dup": "ENODEV"' $O/A.jsonl
finish
