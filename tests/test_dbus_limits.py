#!/usr/bin/env python3
# Regression test for the broker's resource limits, on the live broker:
#   - a caller holding SDBUS_MAX_REPLIES_PER_CONN unanswered calls gets
#     LimitsExceeded for the next one (pending-reply table stays bounded), and a
#     reply frees a slot;
#   - calls held while an activatable service starts stop at
#     SDBUS_MAX_HELD_PER_CONN per connection (implicit and StartServiceByName);
#   - AddMatch and BecomeMonitor refuse a rule over 1024 bytes with LimitsExceeded.
#   - Debug.Stats GetConnectionStats / GetStats report rules and retained bytes.
#   - one uid's connections together stop at the per-uid match-memory quota
#     (AddMatch and BecomeMonitor), RemoveMatch and disconnect give bytes back.
import os, re, subprocess, sys, tempfile, time

try:
    import dbus
except ImportError:
    print("test_dbus_limits: skipped (no dbus-python)")
    sys.exit(0)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BROKER = os.path.join(REPO, "schema-dbus")
with open(os.path.join(REPO, "include/sdbus_reply.h")) as f:
    CAP = int(re.search(r"#define SDBUS_MAX_REPLIES_PER_CONN (\d+)", f.read()).group(1))
with open(os.path.join(REPO, "include/sdbus_activate.h")) as f:
    HOLD_CAP = int(re.search(r"#define SDBUS_MAX_HELD_PER_CONN (\d+)", f.read()).group(1))
with open(os.path.join(REPO, "include/sdbus_match.h")) as f:
    RULE_MAX = int(re.search(r"#define SDBUS_MAX_MATCH_RULE_LEN (\d+)", f.read()).group(1))
with open(os.path.join(REPO, "include/sdbus_conn.h")) as f:
    _h = f.read()
    PER_CONN = int(re.search(r"#define SDBUS_MAX_MATCH_RULES (\d+)", _h).group(1))
    UID_QUOTA = int(re.search(r"#define SDBUS_MAX_MATCH_BYTES_PER_UID \(\(size_t\)(\d+) << 20\)", _h).group(1)) << 20
LIMITS = "org.freedesktop.DBus.Error.LimitsExceeded"
SINK = "org.schema.TestSink"
SLOW = "org.schema.TestSlow"
results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("  ok  " if cond else "  FAIL ") + name + ("" if cond else "  " + str(detail)))


def err_name(fn):
    try:
        fn()
        return None
    except dbus.exceptions.DBusException as e:
        return e.get_dbus_name()


d = tempfile.mkdtemp(prefix="sdbus-limits-")
os.mkdir(d + "/svc")
# activatable, but never claims its name: calls to it stay held until the spawn timeout
with open(os.path.join(d, "svc", SLOW + ".service"), "w") as f:
    f.write("[D-BUS Service]\nName=%s\nExec=/bin/sleep 60\n" % SLOW)
bus = os.path.join(d, "bus")
env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": d,
       "SCHEMA_DBUS_SOCKET": bus, "SCHEMA_DBUS_SVCDIRS": d + "/svc",
       "SCHEMA_DBUS_OVERRIDE_DIR": d + "/ovr", "SCHEMA_DBUS_MASKFILE": d + "/masked",
       "SCHEMA_DBUS_SYSTEM_CONF": d + "/system.conf"}
log = open(os.path.join(d, "broker.log"), "w")
proc = subprocess.Popen([BROKER], env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
for _ in range(100):
    if os.path.exists(bus):
        break
    time.sleep(0.05)

addr = "unix:path=" + bus
try:
    # the sink owns a name and never answers: every call to it stays pending
    sink = dbus.bus.BusConnection(addr)
    sink.request_name(SINK, dbus.bus.NAME_FLAG_DO_NOT_QUEUE)
    caller = dbus.bus.BusConnection(addr)
    sent = []
    for i in range(CAP):
        m = dbus.lowlevel.MethodCallMessage(SINK, "/", "org.schema.Test", "Hang")
        caller.send_message(m)
        sent.append(m)
    over = err_name(lambda: caller.call_blocking(SINK, "/", "org.schema.Test", "Hang",
                                                 "", (), timeout=5))
    check("call %d with %d unanswered gets LimitsExceeded" % (CAP + 1, CAP), over == LIMITS, over)

    other = dbus.bus.BusConnection(addr)
    ping = err_name(lambda: other.call_blocking("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                                "org.freedesktop.DBus", "GetId", "", (), timeout=5))
    check("another connection is unaffected", ping is None, ping)

    # the sink answers one pending call: the caller gets a slot back
    first = sent[0]
    r = dbus.lowlevel.MethodReturnMessage(first)
    r.set_destination(caller.get_unique_name())
    # MethodReturnMessage copies reply_serial from the call, which was stamped on send
    sink.send_message(r)
    sink.flush()
    time.sleep(0.2)
    again = None
    for _ in range(10):
        again = err_name(lambda: caller.call_blocking(SINK, "/", "org.schema.Test", "Hang",
                                                      "", (), timeout=0.3))
        if again != LIMITS:
            break
    check("a reply frees a slot (next call is delivered, then times out)",
          again == "org.freedesktop.DBus.Error.NoReply", again)

    holder = dbus.bus.BusConnection(addr)
    for i in range(HOLD_CAP):
        holder.send_message(dbus.lowlevel.MethodCallMessage(SLOW, "/", "org.schema.Test", "Wait"))
    e = err_name(lambda: holder.call_blocking(SLOW, "/", "org.schema.Test", "Wait", "", (), timeout=5))
    check("held call %d for a starting service gets LimitsExceeded" % (HOLD_CAP + 1), e == LIMITS, e)
    e = err_name(lambda: holder.call_blocking("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                              "org.freedesktop.DBus", "StartServiceByName", "su",
                                              (SLOW, 0), timeout=5))
    check("StartServiceByName over the hold cap gets LimitsExceeded", e == LIMITS, e)
    holder2 = dbus.bus.BusConnection(addr)
    e = err_name(lambda: holder2.call_blocking(SLOW, "/", "org.schema.Test", "Wait", "", (), timeout=0.3))
    check("another connection can still be held", e == "org.freedesktop.DBus.Error.NoReply", e)

    rule_ok = "type='signal',member='" + "M" * (RULE_MAX - len("type='signal',member=''")) + "'"
    rule_long = rule_ok[:-1] + "M'"
    assert len(rule_ok) == RULE_MAX and len(rule_long) == RULE_MAX + 1
    m2 = dbus.bus.BusConnection(addr)
    check("AddMatch of a %d-byte rule succeeds" % RULE_MAX,
          err_name(lambda: m2.add_match_string(rule_ok)) is None)
    e = err_name(lambda: m2.add_match_string(rule_long))
    check("AddMatch of a %d-byte rule gets LimitsExceeded" % (RULE_MAX + 1), e == LIMITS, e)

    # Debug.Stats through the live router: the refused rule left the accounting as it was
    def stats(method, *args):
        return m2.call_blocking("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                "org.freedesktop.DBus.Debug.Stats", method,
                                "s" if args else "", args, timeout=5)
    cs = stats("GetConnectionStats", m2.get_unique_name())
    check("GetConnectionStats counts the stored rule only", cs["MatchRules"] == 1, cs)
    check("its retained bytes cover the raw and parsed copies", cs["MatchBytes"] >= 2 * RULE_MAX, cs)
    gs = stats("GetStats")
    me = gs["Users"].get(os.getuid())
    check("GetStats breaks rules down by uid", me is not None and me[2] == gs["MatchBytes"], gs)

    mon = dbus.bus.BusConnection(addr)
    e = err_name(lambda: mon.call_blocking("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                           "org.freedesktop.DBus.Monitoring", "BecomeMonitor",
                                           "asu", ([rule_long], 0), timeout=5))
    check("BecomeMonitor with an over-long rule gets LimitsExceeded", e == LIMITS, e)

    if os.getuid() == 0:
        print("  skip match-quota checks (root is exempt)")
    else:
        # aggregate match memory: one uid's connections together stop at the per-uid quota
        # (root is exempt, so a run as root has nothing to hit)
        def uid_bytes():
            return stats("GetStats")["Users"].get(os.getuid(), (0, 0, 0, 0))[2]
        base = uid_bytes()
        conns, refused, nrules = [], None, 0
        while refused is None and len(conns) < 64:
            cn = dbus.bus.BusConnection(addr)
            conns.append(cn)
            for i in range(PER_CONN):
                r = "type='signal',member='Q%d_%d" % (len(conns), i)
                r += "x" * (RULE_MAX - len(r) - 1) + "'"
                refused = err_name(lambda: cn.add_match_string(r))
                if refused:
                    break
                nrules += 1
        held = uid_bytes()
        check("AddMatch past the per-uid match quota gets LimitsExceeded", refused == LIMITS, refused)
        check("it took several connections to get there (%d rules, %d conns)" % (nrules, len(conns)),
              len(conns) > 1)
        check("the uid holds no more than its quota", held <= UID_QUOTA and held > UID_QUOTA - 4096, held)
        fresh = dbus.bus.BusConnection(addr)
        e = err_name(lambda: fresh.add_match_string(rule_ok))
        check("a new connection of the same uid is refused too", e == LIMITS, e)
        e = err_name(lambda: fresh.call_blocking("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                                 "org.freedesktop.DBus.Monitoring", "BecomeMonitor",
                                                 "asu", ([rule_ok], 0), timeout=5))
        check("BecomeMonitor past the quota gets LimitsExceeded", e == LIMITS, e)
        check("and the refusal left the connection usable",
              err_name(lambda: fresh.call_blocking("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                                   "org.freedesktop.DBus", "GetId", "", (), timeout=5)) is None)
        check("refusals left the accounting unchanged", uid_bytes() == held)
        first = "type='signal',member='Q1_0" + "x" * (RULE_MAX - len("type='signal',member='Q1_0") - 1) + "'"
        check("RemoveMatch frees room", err_name(lambda: conns[0].remove_match_string(first)) is None
              and uid_bytes() < held)
        check("which another connection can use", err_name(lambda: fresh.add_match_string(rule_ok)) is None)
        for cn in conns + [fresh]:
            cn.close()
        for _ in range(50):
            if uid_bytes() <= base:
                break
            time.sleep(0.1)
        check("disconnecting gives the bytes back", uid_bytes() <= base, (uid_bytes(), base))
    check("the broker is still running", proc.poll() is None)
finally:
    proc.terminate()
    proc.wait(5)

if not all(results):
    log.flush()
    print(open(os.path.join(d, "broker.log")).read()[-2000:])
    print("test_dbus_limits: FAILED")
    sys.exit(1)
print("test_dbus_limits: all %d passed" % len(results))
