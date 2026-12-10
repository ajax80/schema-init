#!/bin/sh
# schema-init sysprep — one-shot, runs every boot before the desktop rail.
# Lays the runtime scaffolding a systemd-less box otherwise never gets:
# runtime dirs, tmpfiles, per-user XDG_RUNTIME_DIR, cold-plugged /dev, and the
# render/input group grants the autologin compositor needs to open the GPU.
mkdir -p /run/systemd/system /run/dbus /run/udev /run/lock /run/user 2>/dev/null
rm -f /run/nologin 2>/dev/null

# /tmp first: where the distro makes it a tmpfs (Fedora's tmp.mount), it must
# be mounted before anything below is laid out in it. Mounted later, by
# mount-fstab.svc, it hid /tmp/.X11-unix: kwin could make no X socket and the
# session waited out its 30 s for one (12-09 R5 pilot: plasmashell +28 s).
[ -x /usr/libexec/schema-init/schema-mount-fstab ] && /usr/libexec/schema-init/schema-mount-fstab --tmp

# x11.conf's D!/r! boot semantics: tmpfiles below runs --create only, and /tmp
# may be on disk, so stale X sockets and locks would otherwise survive a reboot
# (and fake ready_path=/tmp/.X11-unix/X1 for vnc).
for d in /tmp/.X11-unix /tmp/.ICE-unix /tmp/.XIM-unix /tmp/.font-unix; do
    [ -L "$d" ] && rm -f "$d"
    mkdir -p "$d"
    find "$d" -mindepth 1 -delete 2>/dev/null
    chown root:root "$d" && chmod 1777 "$d"
done
rm -f /tmp/.X[0-9]*-lock
/usr/bin/systemd-tmpfiles --create 2>/dev/null &
tmpfiles_pid=$!

# cold-plug /dev so the DRM card, input devices and /dev/disk/by-uuid exist
# before mount-fstab and the compositor come up. The LIVE flag chooses the owner:
# armed -> schema-udev (walks /sys itself, writes /run/schema-udev/ready, owns
# real /dev); absent -> stock systemd-udevd. The headless seatbelt rolls a bad
# schema-udev come-up back to systemd-udevd, so the armed path is safe to try.
# udevd.svc runs the daemon supervised; installs that predate it start it here.
# Polled, not a dep: a crash-looping udevd must not hold the rail.
if [ -e /etc/schema-init/schema-udev.live ] && [ -x /usr/bin/schema-udev ]; then
    if [ ! -e /etc/schema-init/services/udevd.svc ]; then
        mkdir -p /run/schema-udev /var/log/schema-init
        /usr/bin/schema-udev >> /var/log/schema-init/udevd.log 2>&1 &
    fi
    i=0; while [ $i -lt 600 ]; do [ -e /run/schema-udev/ready ] && break; i=$((i+1)); sleep 0.05; done
else
    if [ -e /etc/schema-init/services/udevd.svc ]; then
        i=0; while [ $i -lt 600 ] && [ ! -S /run/udev/control ]; do i=$((i+1)); sleep 0.05; done
    else
        /usr/lib/systemd/systemd-udevd --daemon
    fi
    udevadm trigger --type=subsystems --action=add
    udevadm trigger --type=devices --action=add
    udevadm settle --timeout=30
fi

wait $tmpfiles_pid

# XDG_RUNTIME_DIR per user — logind normally delegates this to a systemd unit
# that cannot run here, so create it for root and every human account.
for uid in 0 $(awk -F: '$3>=1000 && $3<65000 {print $3}' /etc/passwd); do
    d=/run/user/$uid
    mkdir -p "$d" && chown "$uid:$uid" "$d" 2>/dev/null && chmod 700 "$d"
done

# kwin's DRM backend opens the card directly (NoopSession) when it cannot get a
# device fd from logind; that needs the login user in video/input/render. Grant
# it here so a fresh install's user (whatever Dad named it) can start a session.
for u in $(awk -F: '$3>=1000 && $3<65000 {print $1}' /etc/passwd); do
    usermod -aG video,input,render "$u" 2>/dev/null || true
done

# KDE's bluedevil kded module hot-loops org.bluez.obex activation on a machine
# with no bluetooth adapter — it pegs a CPU and freezes the desktop. Disable it
# only when no adapter is present; leave it on where bluetooth actually exists.
if [ -z "$(ls -A /sys/class/bluetooth 2>/dev/null)" ]; then
    for rc in /etc/xdg/kded5rc /etc/xdg/kded6rc; do
        printf '[Module-bluedevil]\nautoload=false\n' > "$rc"
    done
fi

exit 0
