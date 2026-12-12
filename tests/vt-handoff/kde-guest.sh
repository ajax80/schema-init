# guest side of kde-check.sh, as root: setup | konsoles | typed
U=$(id -u bob 2>/dev/null)
A=$(awk -F: '$3>=1000 && $3<65000 {print $1; exit}' /etc/passwd)
senv() {    # USER UID: run as that user inside their Plasma session
    u=$1; id=$2; shift 2
    runuser -u "$u" -- env HOME="$(getent passwd "$u" | cut -d: -f6)" XDG_RUNTIME_DIR=/run/user/$id \
        WAYLAND_DISPLAY=wayland-0 QT_QPA_PLATFORM=wayland DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$id/bus "$@"
}
case $1 in
setup)
    L=/usr/local/bin/schema-logind.py
    pid=$(pgrep -f "^/usr/bin/python3 $L")
    cp -p $L $L.bak; install -m 0755 /tmp/branch-logind.py $L
    kill -HUP "$pid"; sleep 4
    echo "upgrade: pid $pid -> $(pgrep -f "^/usr/bin/python3 $L"), adopted=$(grep -c 'adopted handoff' /var/log/schema-init/schema-logind.log)"
    useradd -m bob; U=$(id -u bob)
    # a VT no getty holds: a getty respawning under the session vhangup()s it
    for BVT in 2 3 4 5 6 7 8; do
        pgrep -f "getty.*tty$BVT( |$)" >/dev/null || break
    done
    echo "$BVT" > /tmp/bob-vt
    chvt $BVT
    setsid sleep infinity </dev/null >/dev/null 2>&1 &
    LEADER=$!
    install -d -o bob -g bob -m 700 /run/user/$U
    SID=$(/usr/local/bin/schema-session-register --uid $U --user bob --seat seat0 --vtnr $BVT \
          --type wayland --class user --desktop KDE --display --service vtc-kde --leader $LEADER)
    echo "bob: session $SID"
    setsid runuser -u bob -- env HOME=/home/bob USER=bob LOGNAME=bob SHELL=/bin/bash \
      XDG_RUNTIME_DIR=/run/user/$U XDG_DATA_DIRS=/usr/local/share:/usr/share \
      XDG_CONFIG_DIRS=/etc/xdg:/usr/share/kde-settings/kde-profile/default/xdg XDG_MENU_PREFIX=plasma- \
      QT_LOGGING_RULES="kwin_wayland_drm.debug=true;kwin_core.debug=true" \
      XDG_SESSION_ID=$SID LANG=en_US.UTF-8 PLASMA_USE_SYSTEMD_SCOPE=0 XDG_CURRENT_DESKTOP=KDE \
      XDG_SESSION_TYPE=wayland XDG_SESSION_CLASS=user XDG_SESSION_DESKTOP=KDE XDG_SEAT=seat0 XDG_VTNR=$BVT \
      DESKTOP_SESSION=plasma KDE_FULL_SESSION=true KDE_SESSION_VERSION=6 KDE_SESSION_UID=$U \
      /usr/local/bin/schema-dbus-session-run.sh /usr/local/bin/plasma-session-start.sh \
      </dev/null >/tmp/bob-session.log 2>&1 &
    for _ in $(seq 60); do [ -S /run/user/$U/wayland-0 ] && break; sleep 1; done
    echo "bob: VT $BVT, kwin $(pgrep -u bob -x kwin_wayland), fg $(cat /sys/class/tty/tty0/active)"
    ;;
konsoles)
    pkill -x plasma-welcome; sleep 2
    for who in "bob $U" "$A $(id -u "$A")"; do
        set -- $who
        # a check longer than Plasma's idle timeouts gets blanked and locked,
        # and the locker swallows the typed keys
        senv "$1" "$2" kwriteconfig6 --file kscreenlockerrc --group Daemon --key Autolock false
        senv "$1" "$2" kwriteconfig6 --file kscreenlockerrc --group Daemon --key LockOnResume false
        senv "$1" "$2" dbus-send --session --dest=org.freedesktop.ScreenSaver /ScreenSaver org.kde.screensaver.configure
        senv "$1" "$2" setsid kde-inhibit --power --screenSaver sleep infinity </dev/null >/dev/null 2>&1 &
        rm -f /tmp/typed-$1; install -o "$1" -m 600 /dev/null /tmp/typed-$1
        senv "$1" "$2" setsid konsole --hold -e sh -c "echo I AM $1; cat > /tmp/typed-$1" </dev/null >/dev/null 2>&1 &
    done
    ;;
diag)    # state while a desktop fails to come back
    mount -t debugfs none /sys/kernel/debug 2>/dev/null
    echo "fg $(cat /sys/class/tty/tty0/active)"
    cat /sys/kernel/debug/dri/*/clients 2>/dev/null | awk '!seen[$0]++' | head -12
    for u in bob "$A"; do
        k=$(pgrep -u "$u" -x kwin_wayland)
        echo "$u kwin $k: state $(awk '{print $3}' /proc/$k/stat) wchan $(cat /proc/$k/wchan) cpu $(ps -o %cpu= -p $k)"
        senv "$u" "$(id -u "$u")" timeout 5 kscreen-doctor -o 2>&1 | sed 's/\x1b\[[0-9;]*m//g' | head -4
    done
    ps -eo pid,user,%cpu,comm --sort=-%cpu | head -6
    tail -30 /var/log/schema-init/schema-logind.log | grep -av Inhibit
    ;;
typed)
    for u in bob "$A"; do echo "$u: $(tr -d '\n' < /tmp/typed-$u)"; done
    ;;
esac
