# Bench readiness probe launcher (docs/benchmarks.md). Install for a bench run
# only, as ~/.config/plasma-workspace/env/00-bench-ready.sh of the autologin
# user; both inits source that directory before the compositor starts.
# Sourced, not executed: must return at once. The lock keeps it to one probe
# if the directory is sourced twice.
if [ -x "${BENCH_READY_BIN:-/usr/local/bin/bench-ready}" ] && command -v gdbus >/dev/null && [ -n "$XDG_RUNTIME_DIR" ]; then
    setsid -f flock -n "$XDG_RUNTIME_DIR/bench-ready.lock" "${BENCH_READY_BIN:-/usr/local/bin/bench-ready}" >/dev/null 2>&1 </dev/null
fi
