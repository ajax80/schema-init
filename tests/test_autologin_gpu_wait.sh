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

# $1: setup run in the background beside the wait; prints the wait's output.
# 0.3 s grace, 3 s cap: each fake build below far outlives the grace.
run() {
    unshare -r -p -f --mount-proc env PATH="$T/bin:$PATH" T="$T" SETUP="$1" \
        SCHEMA_SYSFS="$T/sys" SCHEMA_GPU_TICK=0.01 SCHEMA_GPU_GRACE_CS=30 SCHEMA_GPU_CAP_CS=300 \
        SCHEMA_VTNR=999 A="$AUTOLOGIN" sh -c '
        (eval "$SETUP") &
        sleep 0.1
        "$A" --gpu-wait'
}

fail() { echo "FAIL: $*"; exit 1; }
# $1: name, $2: seconds it runs, $3: driver it binds when done (none: leave it)
builder() {
    printf '#!/bin/sh\nsleep %s\n[ %s = none ] || ln -sfn "$T/drv/%s" "$T/sys/class/drm/card0/device/driver"\n' \
        "$2" "$3" "$3" > "$T/bin/$1"
    chmod +x "$T/bin/$1"
}
expect() {
    bind simple-framebuffer
    out=$(run "$1")
    [ "$out" = "$2" ] || fail "$3: got '$out'"
}

bind nvidia
out=$(run :)
[ "$out" = "gpu_ready card0 nvidia" ] || fail "real driver: got '$out'"

expect : gpu_wait_timeout "firmware only"

builder akmods 1.5 nvidia
expect akmods "gpu_wait_akmods
gpu_ready card0 nvidia" "akmods build"

builder akmodsbuild 1.5 nvidia
expect akmodsbuild "gpu_wait_akmods
gpu_ready card0 nvidia" "akmodsbuild alone"

builder akmods 1 none
expect akmods "gpu_wait_akmods
gpu_wait_timeout" "build done, driver never binds"

builder akmods 100 none
start=$(date +%s)
expect akmods "gpu_wait_akmods
gpu_wait_timeout" "build outlives the cap"
[ $(( $(date +%s) - start )) -lt 10 ] || fail "cap not honoured"

echo "PASS: autologin gpu wait"
