# Bench readiness probe launcher (docs/benchmarks.md). Install for a bench run
# only, as ~/.config/plasma-workspace/env/00-bench-ready.sh of the autologin
# user; both inits source that directory before the compositor starts.
# Sourced, not executed: must return at once. A probe from an earlier session
# attempt is replaced, not kept: schema-init's first attempt can die and
# respawn with a new session bus the old probe could never reach.
_br=${BENCH_READY_BIN:-/usr/local/bin/bench-ready}
if [ -x "$_br" ] && command -v gdbus >/dev/null && [ -n "$XDG_RUNTIME_DIR" ]; then
    if [ -f "$XDG_RUNTIME_DIR/bench-ready.pid" ]; then
        _p=$(cat "$XDG_RUNTIME_DIR/bench-ready.pid")
        [ "$(cat "/proc/$_p/comm" 2>/dev/null)" = bench-ready ] && kill "$_p"
        unset _p
    fi
    setsid -f sh -c 'echo $$ > "$1/bench-ready.pid"; exec "$2"' sh "$XDG_RUNTIME_DIR" "$_br" >/dev/null 2>&1 </dev/null
    # One line per session attempt, so retries show in the record instead of
    # only the attempt that survived.
    echo >> "$XDG_RUNTIME_DIR/bench-ready.launches"
    # One sampler per boot: a later attempt must not restart its series.
    [ -e "$XDG_RUNTIME_DIR/bench-samples" ] || {
        : > "$XDG_RUNTIME_DIR/bench-samples"
        setsid -f "$_br" --sample >/dev/null 2>&1 </dev/null
    }
fi
unset _br
