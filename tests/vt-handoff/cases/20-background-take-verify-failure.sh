# bob's background TakeDevice can't make his evdev fd inert: an error, no fd
. "$R/lib.sh"
reset
start_logind
session 11 alice 2
session 12 bob 3
chvt_to 2
comp A 11 alice
fault EVIOCREVOKE EIO
comp B 12 bob
heal
expect "evdev take refused with DeviceIsTaken" grep -q '"key": \[13, [0-9]*\], "error": "org.freedesktop.login1.DeviceIsTaken"' $O/B.jsonl
expect "bob holds no evdev fd" st_is B evdev nofd
expect "bob's DRM fd inert" st_is B master False
expect "alice untouched" front A "$ALICE"
finish
