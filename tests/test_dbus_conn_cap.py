#!/usr/bin/env python3
# Regression test for the broker's per-uid connection cap (SDBUS_MAX_CONN_PER_UID):
# one local user connecting in a loop must not exhaust the root broker's fds. The
# live broker, raw sockets: the cap is enforced at accept, before any auth.
# As root (CI runs it so) it also checks the cap across subordinate uids (/etc/subuid ranges):
# they are charged to the range's owner, so a container's many uids get one
# user's allowance, not one each.
import os, re, resource, shutil, socket, subprocess, sys, tempfile, time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BROKER = os.path.join(REPO, "schema-dbus")
with open(os.path.join(REPO, "include/sdbus_conn.h")) as f:
    CAP = int(re.search(r"#define SDBUS_MAX_CONN_PER_UID (\d+)", f.read()).group(1))
results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("  ok  " if cond else "  FAIL ") + name + ("" if cond else "  " + str(detail)))




def raise_nofile(n):
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard < n:
        print("test_dbus_conn_cap: skipped (RLIMIT_NOFILE hard %d)" % hard)
        sys.exit(0)
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, n) if hard == resource.RLIM_INFINITY
                                                else min(hard, max(soft, n)), hard))


def start_broker(d, extra=None):
    bus = os.path.join(d, "bus")
    policy = os.path.join(d, "dbus.policy")
    with open(policy, "w") as f:
        f.write("allow = send_type:method_call\nallow = send_type:method_return\n")
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": d,
           "SCHEMA_DBUS_SOCKET": bus, "SCHEMA_DBUS_POLICY": policy,
           "SCHEMA_DBUS_SVCDIRS": d + "/svc", "SCHEMA_DBUS_OVERRIDE_DIR": d + "/ovr",
           "SCHEMA_DBUS_MASKFILE": d + "/masked", "SCHEMA_DBUS_SYSTEM_CONF": d + "/system.conf"}
    env.update(extra or {})
    log = open(os.path.join(d, "broker.log"), "w")
    proc = subprocess.Popen([BROKER], env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    for _ in range(100):
        if os.path.exists(bus):
            break
        time.sleep(0.05)
    return bus, proc, log


def stop_broker(proc, log, d):
    proc.terminate()
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    log.close()
    shutil.rmtree(d, ignore_errors=True)


def dropped(s, timeout=1.0):
    # the broker closes a refused connection at once: EOF. A kept one stays silent
    s.settimeout(timeout)
    try:
        return s.recv(1) == b""
    except socket.timeout:
        return False
    except ConnectionResetError:
        return True


def connect_as(bus, uid):
    # SO_PEERCRED is taken at connect: a child drops to uid, connects, and hands
    # the socket back
    a, b = socket.socketpair()
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            a.close()
            os.setgroups([])
            os.setresgid(uid, uid, uid)
            os.setresuid(uid, uid, uid)
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(bus)
            socket.send_fds(b, [b"x"], [s.fileno()])
            code = 0
        except Exception as e:
            print("  connect as uid %d failed: %s" % (uid, e), file=sys.stderr)
        finally:
            os._exit(code)
    b.close()
    _, fds, _, _ = socket.recv_fds(a, 1, 1)
    a.close()
    _, status = os.waitpid(pid, 0)
    if not fds or status != 0:
        raise SystemExit("test_dbus_conn_cap: FAILED (could not connect as uid %d)" % uid)
    return socket.socket(fileno=fds[0])


def subuid_case():
    d = tempfile.mkdtemp(prefix="sdbus-cap-sub-")
    os.chmod(d, 0o755)
    OWNER, BASE = 60000, 200000          # numeric owner: no account needed
    sub = os.path.join(d, "subuid")
    with open(sub, "w") as f:
        f.write("%d:%d:%d\n" % (OWNER, BASE, CAP + 10))
    os.chmod(sub, 0o644)
    bus, proc, log = start_broker(d, {"SCHEMA_DBUS_SUBUID": sub})
    os.chmod(bus, 0o666)
    try:
        held = [connect_as(bus, BASE + i) for i in range(CAP)]
        check("%d connections from %d distinct subordinate uids are kept" % (CAP, CAP),
              not dropped(held[0], 0.3) and not dropped(held[-1], 0.3))
        extra = connect_as(bus, BASE + CAP)
        check("one more subordinate uid of the same owner is closed", dropped(extra))
        extra.close()
        own = connect_as(bus, OWNER)
        check("the owner itself shares that allowance", dropped(own))
        own.close()
        other = connect_as(bus, BASE + CAP + 100)       # outside the range
        check("an unmapped uid has its own allowance", not dropped(other, 0.5))
        other.close()
        check("the broker is still running", proc.poll() is None)
        for s in held:
            s.close()
    finally:
        stop_broker(proc, log, d)


def plain_case(as_root):
    d = tempfile.mkdtemp(prefix="sdbus-cap-")
    os.chmod(d, 0o755)
    bus, proc, log = start_broker(d)
    if as_root:
        os.chmod(bus, 0o666)

    def connect():
        if as_root:                      # root is exempt: connect as one ordinary uid
            return connect_as(bus, 65000)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(bus)
        return s

    try:
        held = [connect() for _ in range(CAP)]
        check("the first %d connections from one uid are kept" % CAP,
              not dropped(held[0], 0.3) and not dropped(held[-1], 0.3))
        extra = connect()
        check("connection %d from the same uid is closed" % (CAP + 1), dropped(extra))
        extra.close()
        held.pop().close()
        # the broker may take the new connection before the closed one's EOF: retry
        for _ in range(20):
            again = connect()
            if not dropped(again, 0.5):
                break
            again.close()
        else:
            again = None
        check("closing one frees a slot", again is not None)
        check("the broker is still running", proc.poll() is None)
        for s in held + ([again] if again else []):
            s.close()
    finally:
        stop_broker(proc, log, d)


raise_nofile(CAP + 64)
plain_case(os.geteuid() == 0)
if os.geteuid() == 0:
    subuid_case()
else:
    print("  (subordinate-uid case needs root: skipped)")
print("test_dbus_conn_cap: %s" % ("ok" if all(results) else "FAILED"))
sys.exit(0 if all(results) else 1)
