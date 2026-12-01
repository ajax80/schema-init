#!/usr/bin/env python3
# Regression test for fds and bus activation, on the live broker (session mode, so
# activation needs no privilege drop). A method call carrying an fd to a name that
# is not running is held while the broker spawns the service:
#   - the spawned service must inherit none of the broker's client fds (the held
#     message's own copy and the received fds pending on the connection);
#   - the fd the service finally receives must be the one the caller sent, even
#     when new connections arrive while it starts and take the lowest free numbers.
import os, socket, stat, subprocess, sys, tempfile, time

try:
    import dbus, dbus.mainloop.glib
    from gi.repository import GLib
except ImportError:
    print("test_dbus_activation_fds: skipped (no dbus-python or PyGObject)")
    sys.exit(0)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BROKER = os.path.join(REPO, "schema-dbus")
NAME = "org.schema.TestActFd"
results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("  ok  " if cond else "  FAIL ") + name + ("" if cond else "  " + str(detail)))


d = tempfile.mkdtemp(prefix="sdbus-actfd-")
bus = os.path.join(d, "bus")
svcdir = os.path.join(d, "svc")
os.mkdir(svcdir)
fdlist = os.path.join(d, "fds-at-exec")
result = os.path.join(d, "received")
marker = os.path.join(d, "marker")
with open(marker, "w") as f:
    f.write("MARKER-A\n")

# the wrapper records what the broker's exec handed it, then gives the test time to
# open connections before the service claims the name and the held call is released
wrapper = os.path.join(d, "svc.sh")
with open(wrapper, "w") as f:
    f.write("#!/bin/sh\nfor x in /proc/$$/fd/*; do printf '%%s %%s\\n' \"${x##*/}\" \"$(readlink \"$x\")\"; done > %s\n"
            "sleep 0.5\nexec %s -I %s\n" % (fdlist, sys.executable, os.path.join(d, "svc.py")))
os.chmod(wrapper, 0o755)
with open(os.path.join(d, "svc.py"), "w") as f:
    f.write("""import os, stat, dbus, dbus.service
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib
DBusGMainLoop(set_as_default=True)
b = dbus.bus.BusConnection(%r)
class S(dbus.service.Object):
    @dbus.service.method(%r, in_signature="h", out_signature="")
    def Take(self, fd):
        n = fd.take()
        st = os.fstat(n)
        got = os.pread(n, 64, 0).decode() if stat.S_ISREG(st.st_mode) else "not-a-file mode=%%o" %% st.st_mode
        with open(%r, "w") as o: o.write(got)
        loop.quit()
name = dbus.service.BusName(%r, b)
S(b, "/t")
loop = GLib.MainLoop()
GLib.timeout_add_seconds(10, loop.quit)
loop.run()
""" % ("unix:path=" + bus, NAME, result, NAME))
with open(os.path.join(svcdir, NAME + ".service"), "w") as f:
    f.write("[D-BUS Service]\nName=%s\nExec=%s\n" % (NAME, wrapper))

env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": d,
       "SCHEMA_DBUS_SOCKET": bus, "SCHEMA_DBUS_SVCDIRS": svcdir,
       "SCHEMA_DBUS_OVERRIDE_DIR": d + "/ovr", "SCHEMA_DBUS_MASKFILE": d + "/masked",
       "SCHEMA_DBUS_SYSTEM_CONF": d + "/system.conf"}
log = open(os.path.join(d, "broker.log"), "w")
proc = subprocess.Popen([BROKER], env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
for _ in range(100):
    if os.path.exists(bus):
        break
    time.sleep(0.05)

raw = []
try:
    c = dbus.bus.BusConnection("unix:path=" + bus)
    with open(marker) as mf:
        c.call_async(NAME, "/t", NAME, "Take", "h", (dbus.types.UnixFd(mf.fileno()),),
                     None, None, require_main_loop=False)
        c.flush()
    # these take the lowest free fd numbers in the broker while the service starts
    time.sleep(0.15)
    for _ in range(4):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(bus)
        raw.append(s)
    for _ in range(100):
        if os.path.exists(result):
            break
        time.sleep(0.05)

    lines = open(fdlist).read().split("\n") if os.path.exists(fdlist) else []
    leaked = [l for l in lines if l and (marker in l or "socket:" in l)]
    check("the activated service inherits no client fd from the broker", lines and not leaked,
          leaked or "no fd list written")
    got = open(result).read() if os.path.exists(result) else "nothing received"
    check("the service receives the fd the caller sent", got == "MARKER-A\n", got)
    alive = 0
    for s in raw:
        s.settimeout(0.2)
        try:
            alive += s.recv(1) != b""
        except socket.timeout:
            alive += 1
        except ConnectionResetError:
            pass
    check("connections opened meanwhile are left alone", alive == len(raw), "%d of %d alive" % (alive, len(raw)))

    # more fds in one sendmsg than the broker's control buffer holds: the kernel
    # drops the rest (MSG_CTRUNC), so the connection's fd accounting is gone
    def fd_flood(batches):
        t = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        t.connect(bus)
        t.settimeout(2)
        t.sendall(b"\0AUTH EXTERNAL " + str(os.getuid()).encode().hex().encode() + b"\r\n")
        ok = t.recv(256).startswith(b"OK")
        t.sendall(b"NEGOTIATE_UNIX_FD\r\n")
        ok = ok and t.recv(256).startswith(b"AGREE")
        t.sendall(b"BEGIN\r\n")
        with open(marker) as mf:
            for n in batches:      # one byte each: never a whole message, the fds stay pending
                socket.send_fds(t, [b"l"], [mf.fileno()] * n)
                time.sleep(0.05)
        try:
            dropped = t.recv(1) == b""
        except socket.timeout:
            dropped = False
        except ConnectionResetError:
            dropped = True
        t.close()
        return ok and dropped
    check("a connection whose fds the kernel truncated is dropped", fd_flood([40]))
    check("a connection with more fds pending than the broker holds is dropped", fd_flood([10, 10]))
    check("broker still running", proc.poll() is None)
finally:
    for s in raw:
        s.close()
    proc.terminate()
    proc.wait(timeout=5)

if all(results):
    print("test_dbus_activation_fds: ALL OK")
    sys.exit(0)
print(open(os.path.join(d, "broker.log")).read())
sys.exit(1)
