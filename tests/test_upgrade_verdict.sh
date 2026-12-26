#!/bin/sh
# schema-upgrade-verdict: may this boot count as good while a release upgrade is
# pending (#701)? And the baseline service, for boxes without schema-bootok, obeys it.
cd "$(dirname "$0")/.." || exit 1
T=$(mktemp -d); trap 'chmod -R u+rw "$T"; rm -rf "$T"' EXIT
rc=0
mkdir "$T/bin" "$T/upg"
printf '#!/bin/sh\n[ "$*" = "subvolume show /" ] && [ -n "$U" ] || exit 1\nprintf "root\\n\\tName: \\t\\troot\\n\\tUUID: \\t\\t\\t%%s\\n\\tParent UUID: \\t\\t%%s\\n\\tReceived UUID: \\t\\t-\\n" "$U" "$PU"\n' > "$T/bin/btrfs"
printf '#!/bin/sh\necho "$K"\n' > "$T/bin/uname"
chmod 755 "$T/bin/"*
export SCHEMA_UPGRADE_DIR=$T/upg SCHEMA_OS_RELEASE=$T/os SCHEMA_DNF5_STATE=$T/dnf
runfile() { printf 'id=r1\nphase=%s\ntarget=46\nkernel=k46\nmanifest=m1\nroot_uuid=orig\n' "$1" > "$T/upg/run"; }
result() { printf 'id=%s\nmanifest=%s\nstate=%s\nexit=%s\n' "${3:-r1}" "${4:-m1}" "$1" "${2:-0}" > "$T/upg/result"; }
# a finished install on the original root
setup() {
    chmod -R u+rw "$T/upg"; rm -f "$T/upg/"*; runfile armed; result ok
    U=orig PU=- K=k46; export U PU K
    printf 'NAME=x\nVERSION_ID=46\n' > "$T/os"; echo 'status = "transaction-incomplete"' > "$T/dnf"
}
want() {
    got=$(PATH=$T/bin:$PATH sh scripts/schema-upgrade-verdict); r=$?
    [ "$got" = "$2" ] && [ $r = 0 ] || { echo "FAIL: $1: '$got' (exit $r), want '$2'"; rc=1; }
}
bad="unconfirmed the upgrade's record can't be read"
setup
echo intent=rollback >> "$T/upg/run"
want "rollback interrupted" "unconfirmed finish the pending recovery decision"
export SCHEMA_UPGRADE_FLAG="$T/notice" SCHEMA_UPGRADE_TTY="$T/tty" SCHEMA_BOOTOK_TIMEOUT=0
export SCHEMA_UPGRADE_VERDICT="$PWD/scripts/schema-upgrade-verdict" SCHEMA_GRUBENV="$T/env"
printf '#!/bin/sh\necho boot_counter=1\necho boot_success=0\necho schema_fallback_id=snapshot\n' > "$T/bin/grub2-editenv"
printf '#!/bin/sh\necho "$*" > "%s/desktop"\n' "$T" > "$T/bin/notify-send"
chmod 755 "$T/bin/"*
printf '#!/bin/sh\n[ "$1 $2" = "-s --" ] || exit 1\nshift 2\n"$@" > "%s/text"\n' "$T" > "$T/bin/openvt"
printf '#!/bin/sh\necho 1\n' > "$T/bin/fgconsole"
printf '#!/bin/sh\necho text\n' > "$T/bin/kbdinfo"
chmod 755 "$T/bin/openvt" "$T/bin/fgconsole" "$T/bin/kbdinfo"
# a fresh boot each run: the console is switched to once per boot
export SCHEMA_UPGRADE_CONSOLE="$T/console"
for role in orig snap; do
    setup
    result failed 7
    U=$role PU=orig
    rm -f "$T/text" "$T/desktop" "$T/notice" "$T/tty" "$T/console"
    PATH=$T/bin:$PATH bash scripts/schema-bootok >/dev/null 2>&1
    PATH=$T/bin:$PATH sh scripts/schema-upgrade-verdict --notify
    for file in tty desktop text; do
        grep -q -- '--rollback' "$T/$file" && grep -q -- "$(if [ "$role" = orig ]; then echo --keep; else echo --retry; fi)" "$T/$file" ||
            { echo "FAIL: $role notice on $file"; rc=1; }
    done
done
setup

setup
rm -f "$T/text" "$T/console"
PATH=$T/bin:$PATH bash scripts/schema-bootok >/dev/null 2>&1
grep -q 'desktop did not start' "$T/text" && grep -qi 'restart.*snapshot' "$T/text" ||
    { echo "FAIL: desktop timeout notice"; rc=1; }
setup
runfile confirmed
rm -f "$T/text" "$T/console"
PATH=$T/bin:$PATH bash scripts/schema-bootok >/dev/null 2>&1
[ ! -e "$T/text" ] || { echo "FAIL: switched after confirmation"; rc=1; }
setup; want "installed, right release and kernel" good
(
    mkdir "$T/session"
    export T TEST_PID=$$ PATH="$T/session:$T/bin:$PATH" SCHEMA_BOOTOK_TIMEOUT=4 SCHEMA_SNAP_LOCK="$T/lock"
    export SCHEMA_LOGIN_DEFS="$T/login.defs"
    echo UID_MIN 0 > "$T/login.defs"
    printf '#!/bin/sh\necho "$TEST_PID"\n' > "$T/session/pgrep"
    printf '#!/bin/sh\necho /dev/dri/card0\n' > "$T/session/find"
    cp /bin/true "$T/session/schema-ctl"
    chmod +x "$T/session/pgrep" "$T/session/find"
    cat > "$T/session/grub2-editenv" <<'EOF'
#!/bin/sh
if [ "$2" = list ]; then
    if [ -e "$1.fail" ]; then
        [ ! -e "$1.empty" ] || exit 1
        touch "$1.empty"
        exit 0
    fi
    [ -e "$1.ready" ] || { touch "$1.ready"; exit 1; }
    exec "$T/bin/grub2-editenv"
fi
echo "$2 $3" >> "$1.writes"
EOF
    chmod +x "$T/session/grub2-editenv"
    bash scripts/schema-bootok &&
        grep -qx 'set boot_success=1' "$T/env.writes" &&
        grep -qx 'unset boot_counter' "$T/env.writes" &&
        grep -qx phase=confirmed "$T/upg/run" || exit 1
    rm "$T/env.writes"
    touch "$T/env.fail"
    bash scripts/schema-bootok && exit 1
    [ ! -e "$T/env.writes" ]
) || { echo "FAIL: grubenv read failure"; rc=1; }
setup; rm "$T/upg/run"; want "no run" none
setup; : > "$T/upg/run"; want "empty run" "$bad"
[ "$(id -u)" = 0 ] || { setup; chmod 000 "$T/upg/run"; want "unreadable run" "$bad"; }
for k in id phase target kernel manifest root_uuid; do
    setup; sed -i "/^$k=/d" "$T/upg/run"; want "run without $k" "$bad"
done
for p in confirmed kept rolled-back cancelled finished; do setup; runfile $p; want "$p" none; done
# a rollback chosen on an accepted run must survive a boot check later in the same boot
for p in confirmed kept; do
    setup; runfile $p; echo "rollback_boot=$(cat /proc/sys/kernel/random/boot_id)" >> "$T/upg/run"
    want "$p, rollback chosen" "unconfirmed rollback selected for next boot"
    setup; runfile $p; echo rollback_boot=earlier >> "$T/upg/run"; want "$p, old rollback" none
done
# a closed run needs nothing else any more
setup; runfile confirmed; U=; want "confirmed, no uuid" none
for p in check update download modules snapshot; do
    setup; rm "$T/upg/result"; runfile $p; sed -i '/^kernel=/d; /^manifest=/d' "$T/upg/run"; want "phase $p" clean
done
setup; runfile nonsense; want "unknown phase" "$bad"
setup; U=; want "no uuid" "unconfirmed can't tell which system this is"
# the snapshot's copy of the run says "snapshot": it is still a fallback, not an untouched system
for p in armed snapshot; do setup; runfile $p; U=snap PU=orig; want "fallback root, phase $p" snapshot; done
setup; U=other PU=third; want "another root" "unconfirmed this isn't the system the upgrade ran on"
setup; result refused; want "refused" clean
for s in download-complete ready; do
    setup; rm "$T/upg/result"; echo "status = \"$s\"" > "$T/dnf"; want "never started ($s)" clean
done
setup; rm "$T/upg/result"; want "no result, dnf was at it" "unconfirmed nothing says how the install ended"
setup; rm "$T/upg/result" "$T/dnf"; want "no result, no dnf state" "unconfirmed nothing says how the install ended"
setup; : > "$T/upg/result"; want "empty result" "unconfirmed the install's record belongs to another upgrade"
setup; result ok 0 r0; want "another run's result" "unconfirmed the install's record belongs to another upgrade"
setup; result ok 0 r1 m0; want "another transaction's result" "unconfirmed the install's record belongs to another upgrade"
for s in started interrupted; do setup; result $s; want "$s" "unconfirmed the install was cut off"; done
setup; result failed 4; want "failed" "unconfirmed the install failed (exit 4)"
setup; result odd; want "unknown state" "unconfirmed nothing says how the install ended"
setup; printf 'VERSION_ID="45"\n' > "$T/os"; want "old release" "unconfirmed this is still Fedora 45"
setup; K=k45; want "old kernel" "unconfirmed kernel k45 is running, not k46"

# --close: a good upgrade is over, so a later kernel is not judged by it
setup; sum=$(grep -v ^phase= "$T/upg/run")
got=$(PATH=$T/bin:$PATH sh scripts/schema-upgrade-verdict --close)
[ "$got" = good ] && grep -qx phase=confirmed "$T/upg/run" && [ "$(grep -v ^phase= "$T/upg/run")" = "$sum" ] || { echo "FAIL: --close, good: '$got', $(cat "$T/upg/run")"; rc=1; }
K=k47; want "closed, later kernel" none
setup; result started; PATH=$T/bin:$PATH sh scripts/schema-upgrade-verdict --close > /dev/null
grep -qx phase=armed "$T/upg/run" || { echo "FAIL: --close closed an unconfirmed run"; rc=1; }

# services/schema-verify-baseline.svc: its sh -c line, with schema-ctl stubbed
line=$(sed -n 's/^args=//p' services/schema-verify-baseline.svc | sed -n 2p)
printf '#!/bin/sh\n[ "$1" = status ] && [ "$2" != "$RUNNING" ] && exit 1\n[ "$1" = verify ] && echo "$*" >> "%s/ctl"\nexit 0\n' "$T" > "$T/bin/schema-ctl"
chmod 755 "$T/bin/schema-ctl"
base() { # $1 verdict, $2 wrote or not
    rm -f "$T/ctl"; printf '#!/bin/sh\necho "$1" > "%s/how"\necho "%s"\n' "$T" "$1" > "$T/verdict"; chmod 755 "$T/verdict"
    PATH=$T/bin:$PATH SCHEMA_UPGRADE_VERDICT=${3:-$T/verdict} sh -c "$line"; r=$?
    got=not; [ "$(cat "$T/ctl" 2>/dev/null)" != "verify --write-baseline --wait-settled 60" ] || got=wrote
    [ $got = "$2" ] && [ $r = 0 ] || { echo "FAIL: baseline service, '$1': $got (exit $r), want $2"; rc=1; }
}
for v in none clean good; do base $v wrote; done
base snapshot not
base "unconfirmed the install was cut off" not
[ "$(cat "$T/how")" = --close ] || { echo "FAIL: baseline service does not close the run"; rc=1; }
# no answer is a yes only without a run
base "" not; base nonsense not; base none not /nonexistent
rm "$T/upg/run"; base none wrote /nonexistent
RUNNING=schema-bootok; export RUNNING; base none not

[ $rc = 0 ] && echo "upgrade_verdict: ok"
exit $rc
