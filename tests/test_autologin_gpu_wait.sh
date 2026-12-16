#!/bin/sh
# schema-plasma-autologin.sh must not start kwin on the firmware framebuffer
# while akmods is still building the GPU module for a new kernel (blakbox F45,
# 12-16: the 30 s wait ran out ~4.5 min before nvidia bound, desktop drew
# nothing). Runs in a pid namespace so the host's own akmods is invisible.
set -eu
HERE=$(cd "$(dirname "$0")/.." && pwd)
AUTOLOGIN="$HERE/distros/fedora-kde/scripts/schema-plasma-autologin.sh"
unshare -r -p -f --mount-proc true 2>/dev/null \
    || { echo "SKIP: autologin gpu wait (no unprivileged pid namespace)"; exit 0; }
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin" "$T/drv/simple-framebuffer" "$T/drv/nvidia" "$T/sys/class/drm/card0/device"

bind() { ln -sfn "$T/drv/$1" "$T/sys/class/drm/card0/device/driver"; }

# $1: setup run in the background beside the wait; prints the wait's output
run() {
    unshare -r -p -f --mount-proc env PATH="$T/bin:$PATH" T="$T" SETUP="$1" \
        SCHEMA_SYSFS="$T/sys" SCHEMA_GPU_TICK=0.01 SCHEMA_GPU_GRACE=5 SCHEMA_VTNR=999 A="$AUTOLOGIN" sh -c '
        (eval "$SETUP") &
        sleep 0.1
        "$A" --gpu-wait'
}

fail() { echo "FAIL: $*"; exit 1; }

bind nvidia
out=$(run :)
[ "$out" = "gpu_ready card0 nvidia" ] || fail "real driver: got '$out'"

bind simple-framebuffer
out=$(run :)
[ "$out" = "gpu_wait_timeout" ] || fail "firmware only: got '$out'"

# akmods far outlives the 5-tick grace, then the driver binds when it is done
printf '#!/bin/sh\nsleep 5\nln -sfn "$T/drv/nvidia" "$T/sys/class/drm/card0/device/driver"\n' > "$T/bin/akmods"
chmod +x "$T/bin/akmods"
bind simple-framebuffer
out=$(run 'akmods')
[ "$out" = "gpu_wait_akmods
gpu_ready card0 nvidia" ] || fail "akmods build: got '$out'"

echo "PASS: autologin gpu wait"
