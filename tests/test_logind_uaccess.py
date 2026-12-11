#!/usr/bin/env python3
"""Login-time uaccess re-scan tests for schema-logind.

Coldplug applies uaccess ACLs before anyone is logged in, so a device present
at boot only ever gets its ACL granted to whoever was active then (nobody).
logind — like real systemd's logind-acl.c devnode_acl_all — must re-apply on
seat-active-uid change. This covers node enumeration, the setfacl apply, and
the registry change-detection that drives it.

Temp trees via SCHEMA_LOGIND_{RUN_DIR,UDEV_DATA,DEV_DIR}; real setfacl/getfacl
on stand-in files (ACLs apply to any file, no root needed).

  ./tests/test_logind_uaccess.py     exit 0 all pass, 1 any fail
"""
import os
import sys
import tempfile
import subprocess
import time
import importlib.util

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

RUNDIR = tempfile.mkdtemp(prefix='schema-logind-uaccess-')
for _d in ('sessions', 'seats', 'users'):
    os.makedirs(os.path.join(RUNDIR, _d), exist_ok=True)
UDEV = os.path.join(RUNDIR, 'udev-data'); os.makedirs(UDEV)
DEV = os.path.join(RUNDIR, 'dev'); os.makedirs(DEV)
os.environ['SCHEMA_LOGIND_RUN_DIR'] = RUNDIR
os.environ['SCHEMA_LOGIND_UDEV_DATA'] = UDEV
os.environ['SCHEMA_LOGIND_DEV_DIR'] = DEV

spec = importlib.util.spec_from_file_location(
    'schema_logind', os.path.join(REPO, 'scripts', 'schema-logind.py'))
L = importlib.util.module_from_spec(spec)
spec.loader.exec_module(L)

uid = os.getuid()
results = []


def check(name, ok, detail=''):
    results.append(ok)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ''))
    return ok


def node(name):
    p = os.path.join(DEV, name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    open(p, 'w').close()
    return p


def record(fname, body):
    with open(os.path.join(UDEV, fname), 'w') as f:
        f.write(body)


def getfacl(p):
    return subprocess.run(['getfacl', '-pn', p], capture_output=True, text=True).stdout


# -- node enumeration --------------------------------------------------------

def test_enumerate():
    sdr = node('bus/usb/002/005')      # RTL-SDR, seat0 by default (no ID_SEAT)
    hid = node('hidraw9')              # FIDO2 key, explicit ID_SEAT=seat0
    other = node('sda')                # not uaccess
    otherseat = node('ttyS9')          # uaccess but a different seat
    record('c189:132', 'N:bus/usb/002/005\nG:uaccess\nQ:uaccess\nQ:seat\n')
    record('c239:0', 'N:hidraw9\nE:ID_SEAT=seat0\nQ:uaccess\nQ:seat\n')
    record('b8:0', 'N:sda\nQ:seat\n')
    record('c4:73', 'N:ttyS9\nE:ID_SEAT=seat1\nQ:uaccess\nQ:seat\n')

    got = set(L.uaccess_seat_nodes('seat0'))
    check('enumerate: seat0 uaccess nodes found', got == {sdr, hid},
          str(sorted(got)))
    check('enumerate: non-uaccess excluded', other not in got)
    check('enumerate: other-seat excluded', otherseat not in got)
    check('enumerate: seat1 sees only its node',
          set(L.uaccess_seat_nodes('seat1')) == {otherseat},
          str(L.uaccess_seat_nodes('seat1')))


# -- setfacl apply -----------------------------------------------------------

def test_apply():
    a = node('apply/a'); b = node('apply/b')
    for p in (a, b):
        subprocess.run(['setfacl', '-b', p], check=True)
    L.apply_uaccess_acl([a, b], uid)
    check('apply: new uid granted rw', all(f'user:{uid}:rw' in getfacl(p) for p in (a, b)))

    # a later login by uid+1 revokes the old, grants the new
    L.apply_uaccess_acl([a, b], uid + 1, [uid])
    check('apply: new login granted', all(f'user:{uid + 1}:rw' in getfacl(p) for p in (a, b)))
    check('apply: prior login revoked', all(f'user:{uid}:rw' not in getfacl(p) for p in (a, b)))

    # revoke-only: no active user left on the seat
    L.apply_uaccess_acl([a, b], None, [uid + 1])
    check('apply: revoke-only drops the old uid',
          all(f'user:{uid + 1}:' not in getfacl(p) for p in (a, b)))
    L.apply_uaccess_acl([a, b], uid + 1)

    # idempotent re-apply of the same uid is a no-op that still holds
    L.apply_uaccess_acl([a, b], uid + 1, [uid + 1])
    check('apply: idempotent', all(f'user:{uid + 1}:rw' in getfacl(p) for p in (a, b)))


# -- registry change-detection ----------------------------------------------

def _set_active(reg, active_uid, sid='1', seat='seat0'):
    body = ['# This is private data. Do not parse.']
    for k, v in dict(UID=active_uid, USER='u%d' % active_uid, SEAT=seat,
                     VTNR=1, ACTIVE=1, STATE='active', IS_DISPLAY=1).items():
        body.append('%s=%s' % (k, v))
    with open(os.path.join(RUNDIR, 'sessions', sid), 'w') as f:
        f.write('\n'.join(body) + '\n')
    reg.sessions = {}
    for s, rec in L.scan_session_files().items():
        obj = type('S', (), {})()
        obj.sid, obj.record, obj.path = s, rec, L.session_path_for(s)
        obj.active = rec.active
        obj.vtnr, obj.vt_fd = rec.vtnr, -1   # mediated: its active flag is the truth
        reg.sessions[s] = obj


def _bare_registry():
    reg = L.SessionRegistry.__new__(L.SessionRegistry)
    reg.sessions = {}; reg._derived = {}
    reg._seat_active_uid = {}; reg._seat_uaccess_fp = {}
    reg._seat_uaccess_nodes = {}; reg._seat_udev_mtime = {}
    reg._seat_uaccess_retry = {}; reg._seat_uaccess_stale = {}
    reg._seat_enum_at = {}; reg._seat_enum_due = {}
    return reg


def _recorder(calls, key=tuple):
    def apply(nodes, new, old):
        calls.append((key(nodes), new, tuple(old)))
        return []
    return apply


def _logout(reg):
    for f in os.listdir(os.path.join(RUNDIR, 'sessions')):
        os.unlink(os.path.join(RUNDIR, 'sessions', f))
    reg.sessions = {}


def test_registry_fires_on_change():
    calls = []
    real_nodes, real_apply = L.uaccess_seat_nodes, L.apply_uaccess_acl
    fake = node('fake0')
    L.uaccess_seat_nodes = lambda seat='seat0': [fake]
    L.apply_uaccess_acl = _recorder(calls)
    try:
        reg = _bare_registry()

        _set_active(reg, 1000)
        reg._write_derived()
        check('registry: fires on first active uid',
              calls == [((fake,), 1000, ())], str(calls))

        calls.clear()
        reg._write_derived()
        check('registry: no re-fire when uid unchanged', calls == [], str(calls))

        calls.clear()
        _set_active(reg, 1001)
        reg._write_derived()
        check('registry: re-fires with old uid on change',
              calls == [((fake,), 1001, (1000,))], str(calls))
    finally:
        L.uaccess_seat_nodes, L.apply_uaccess_acl = real_nodes, real_apply


def test_registry_refires_on_node_readd():
    # systemd re-runs uaccess on every device-add; schema-logind used to fire
    # only on active-uid change, so a node that appeared or was re-created
    # (nvidia re-mknod, late coldplug, replug) AFTER the first login was left
    # ACL-less until a reboot or schema-doctor. Reconcile must re-apply when
    # the live node set moves, not just when the uid does.
    calls = []
    real_apply = L.apply_uaccess_acl
    L.apply_uaccess_acl = _recorder(calls, lambda n: tuple(sorted(n)))
    try:
        a = node('readd/card0')
        record('c226:0', 'N:readd/card0\nE:ID_SEAT=seat0\nQ:uaccess\n')
        reg = _bare_registry()

        _set_active(reg, 1000)
        reg._write_derived()
        check('readd: first apply grants the node present at login',
              any(a in c[0] and c[1] == 1000 for c in calls), str(calls))

        # a new uaccess node appears AFTER the latch, same active uid
        calls.clear()
        b = node('readd/card1')
        record('c226:1', 'N:readd/card1\nE:ID_SEAT=seat0\nQ:uaccess\n')
        real_clock = L.time.monotonic
        L.time.monotonic = lambda: real_clock() + 1   # past the 4 Hz enumeration gap
        try:
            reg._write_derived()
        finally:
            L.time.monotonic = real_clock
        check('readd: re-applies when a new node appears at the same uid',
              any(b in c[0] for c in calls), str(calls))

        # the SAME node re-created (new inode/mtime), same active uid
        calls.clear()
        os.unlink(a)
        node('readd/card0')
        reg._write_derived()
        check('readd: re-applies when an existing node is re-created',
              any(a in c[0] for c in calls), str(calls))

        # steady state: nothing moved, no re-fire (still cheap at 4 Hz)
        calls.clear()
        reg._write_derived()
        check('readd: no re-fire when the node set is unchanged',
              calls == [], str(calls))
    finally:
        L.apply_uaccess_acl = real_apply


def test_registry_enumerates_only_on_udev_change():
    # The enumeration can fall through to an os.walk of /dev, so it must NOT
    # run on every 4 Hz derive cycle — only when the udev DB actually moves.
    n_enum = [0]
    real_nodes, real_apply = L.uaccess_seat_nodes, L.apply_uaccess_acl
    def counting_nodes(seat='seat0'):
        n_enum[0] += 1
        return [node('lazy/card0')]
    L.uaccess_seat_nodes = counting_nodes
    L.apply_uaccess_acl = lambda *a: []
    try:
        reg = _bare_registry()

        _set_active(reg, 1000)
        for _ in range(20):                    # five seconds of polling
            reg._write_derived()
        check('lazy: enumerates once across 20 quiet cycles',
              n_enum[0] == 1, 'enum count=%d' % n_enum[0])

        # a udev DB change re-enumerates (once the 4 Hz gap has passed)
        real_clock = L.time.monotonic
        L.time.monotonic = lambda: real_clock() + 1
        try:
            record('c226:9', 'N:lazy/card9\nE:ID_SEAT=seat0\nQ:uaccess\n')
            reg._write_derived()
        finally:
            L.time.monotonic = real_clock
        check('lazy: re-enumerates when the udev DB moves',
              n_enum[0] == 2, 'enum count=%d' % n_enum[0])
    finally:
        L.uaccess_seat_nodes, L.apply_uaccess_acl = real_nodes, real_apply


def test_registry_enumeration_rate_capped():
    # Review #659: a udev storm wakes a sync per DB write (up to 50/s); the
    # full enumeration must stay at the old 4 Hz, with the last one owed.
    n_enum = [0]
    real_nodes, real_apply, real_clock = L.uaccess_seat_nodes, L.apply_uaccess_acl, L.time.monotonic
    def counting_nodes(seat='seat0'):
        n_enum[0] += 1
        return [node('cap/card0')]
    clock = [1000.0]
    L.uaccess_seat_nodes = counting_nodes
    L.apply_uaccess_acl = lambda *a: []
    L.time.monotonic = lambda: clock[0]
    try:
        reg = _bare_registry()
        reg._supervisor_deadline = None
        _set_active(reg, 1000)
        reg._write_derived()
        for i in range(25):                    # half a second of storm at 50/s
            clock[0] += 0.02
            time.sleep(0.005)              # past the fs timestamp granularity
            record('c226:%d' % (100 + i), 'N:cap/x%d\nE:ID_SEAT=seat0\nQ:uaccess\n' % i)
            reg._write_derived()
        check('cap: storm enumerations held to 4 Hz', n_enum[0] <= 3,
              'enum count=%d' % n_enum[0])
        due = reg.next_deadline()
        check('cap: a deferred enumeration arms a deadline', due is not None and due > clock[0],
              repr(due))
        clock[0] = due
        before = n_enum[0]
        reg._write_derived()
        check('cap: the owed enumeration runs at its deadline', n_enum[0] == before + 1
              and reg.next_deadline() is None, 'enum=%d due=%r' % (n_enum[0], reg.next_deadline()))
    finally:
        L.uaccess_seat_nodes, L.apply_uaccess_acl = real_nodes, real_apply
        L.time.monotonic = real_clock


def test_apply_reports_failures():
    # setfacl's rc used to be dropped, so a node it failed on was cached as
    # granted and never retried. The apply must say which nodes failed.
    ok = node('fail/ok')
    gone = os.path.join(DEV, 'fail/vanished')
    failed = L.apply_uaccess_acl([ok, gone], uid)
    check('failures: vanished node reported', list(failed) == [gone], str(failed))


def test_registry_revokes_when_no_active():
    # The old uid's ACLs must go when the seat has no active session (logout,
    # or a switch to a tty nobody owns) — they used to stay until the next login.
    real_nodes = L.uaccess_seat_nodes
    n = node('noactive/card0')
    subprocess.run(['setfacl', '-b', n], check=True)
    L.uaccess_seat_nodes = lambda seat='seat0': [n]
    try:
        reg = _bare_registry()
        _set_active(reg, uid + 7)
        reg._write_derived()
        check('noactive: granted while active', f'user:{uid + 7}:rw' in getfacl(n))

        _logout(reg)
        reg._write_derived()
        check('noactive: revoked after logout', f'user:{uid + 7}:' not in getfacl(n),
              getfacl(n))
        check('noactive: cache cleared', 'seat0' not in reg._seat_active_uid
              and 'seat0' not in reg._seat_uaccess_fp, str(reg._seat_active_uid))

        # the same uid logging back in is a fresh grant, not a cached no-op
        _set_active(reg, uid + 7)
        reg._write_derived()
        check('noactive: same uid re-granted on return', f'user:{uid + 7}:rw' in getfacl(n))
        _logout(reg)
        reg._write_derived()
    finally:
        L.uaccess_seat_nodes = real_nodes


def test_registry_revokes_vanished_seat():
    # seats() only lists seats that have sessions (plus seat0), so a seat whose
    # last session ends drops out of the loop entirely; it must still be revoked.
    calls = []
    real_nodes, real_apply = L.uaccess_seat_nodes, L.apply_uaccess_acl
    L.uaccess_seat_nodes = lambda seat='seat0': [node('vseat/' + seat)]
    L.apply_uaccess_acl = _recorder(calls)
    try:
        reg = _bare_registry()
        _set_active(reg, 1000, seat='seat1')
        reg._write_derived()
        calls.clear()
        _logout(reg)
        reg._write_derived()
        check('vseat: seat1 revoked after its last session ends',
              any(c[1] is None and c[2] == (1000,) and any('seat1' in p for p in c[0])
                  for c in calls), str(calls))
        check('vseat: seat1 cache cleared', 'seat1' not in reg._seat_active_uid)
    finally:
        L.uaccess_seat_nodes, L.apply_uaccess_acl = real_nodes, real_apply


def test_registry_retries_failed_nodes():
    # A node setfacl failed on must not be cached as done — but retrying it on
    # every 4 Hz cycle would spawn setfacl forever on a persistent failure, so
    # retries are gated by UACCESS_RETRY_S.
    calls, fail = [], set()
    now = [1000.0]
    real_nodes, real_apply, real_clock = L.uaccess_seat_nodes, L.apply_uaccess_acl, L.time.monotonic
    a, b = node('retry/a'), node('retry/b')
    L.uaccess_seat_nodes = lambda seat='seat0': [a, b]
    def apply(nodes, new, old):
        calls.append((tuple(sorted(nodes)), new, tuple(old)))
        return [x for x in nodes if x in fail]
    L.apply_uaccess_acl = apply
    L.time.monotonic = lambda: now[0]
    try:
        reg = _bare_registry()
        fail.add(b)
        _set_active(reg, 1000)
        reg._write_derived()
        calls.clear()
        reg._write_derived()
        check('retry: not retried inside the gate', calls == [], str(calls))

        now[0] += L.UACCESS_RETRY_S + 0.1
        fail.clear()
        reg._write_derived()
        check('retry: failed node retried after the gate',
              any(b in c[0] and c[1] == 1000 for c in calls), str(calls))

        calls.clear()
        now[0] += L.UACCESS_RETRY_S + 0.1
        reg._write_derived()
        check('retry: settles once it succeeds', calls == [], str(calls))

        # a uid switch is never held back by an earlier failure's gate
        fail.add(b)
        _set_active(reg, 1001)
        reg._write_derived()
        calls.clear()
        _set_active(reg, 1002)
        reg._write_derived()
        check('retry: uid switch bypasses the gate',
              any(c[1] == 1002 for c in calls), str(calls))
    finally:
        L.uaccess_seat_nodes, L.apply_uaccess_acl = real_nodes, real_apply
        L.time.monotonic = real_clock


def test_registry_partial_switch_failure_revokes_both():
    # A->B switch where setfacl fails on one node: B already holds the nodes
    # that took. If B leaves (or C arrives) before the retry, B must be revoked
    # too, not just A — real setfacl, one node made to fail by vanishing.
    real_nodes = L.uaccess_seat_nodes
    a, b = node('partial/a'), node('partial/b')
    for p_ in (a, b):
        subprocess.run(['setfacl', '-b', p_], check=True)
    L.uaccess_seat_nodes = lambda seat='seat0': [a, b]
    A, B = uid + 11, uid + 12
    real_apply = L.apply_uaccess_acl
    def flaky(nodes, new, revoke):
        # b fails this one time (as if it vanished mid-scan), a takes
        flaky.n += 1
        if flaky.n == 2:
            return real_apply([n for n in nodes if n != b], new, revoke) + [b]
        return real_apply(nodes, new, revoke)
    flaky.n = 0
    L.apply_uaccess_acl = flaky
    try:
        reg = _bare_registry()
        _set_active(reg, A)
        reg._write_derived()                     # A granted on a, b
        _set_active(reg, B)
        reg._write_derived()                     # B on a; b failed, A still on b
        _logout(reg)
        reg._write_derived()
        for who, n_ in ((A, a), (A, b), (B, a), (B, b)):
            check('partial: uid %d gone from %s after logout' % (who, os.path.basename(n_)),
                  f'user:{who}:' not in getfacl(n_), getfacl(n_))
    finally:
        L.uaccess_seat_nodes, L.apply_uaccess_acl = real_nodes, real_apply


def test_registry_first_login_partial_failure_then_logout():
    calls, fail = [], set()
    real_nodes, real_apply = L.uaccess_seat_nodes, L.apply_uaccess_acl
    a, b = node('first/a'), node('first/b')
    L.uaccess_seat_nodes = lambda seat='seat0': [a, b]
    def apply(nodes, new, old):
        calls.append((tuple(sorted(nodes)), new, tuple(old)))
        return [x for x in nodes if x in fail]
    L.apply_uaccess_acl = apply
    try:
        reg = _bare_registry()
        fail.add(b)
        _set_active(reg, 1000)
        reg._write_derived()                     # 1000 holds a; b failed
        calls.clear()
        _logout(reg)
        reg._write_derived()
        check('first: logout revokes the uid that partially took',
              any(c[1] is None and 1000 in c[2] and a in c[0] for c in calls), str(calls))
    finally:
        L.uaccess_seat_nodes, L.apply_uaccess_acl = real_nodes, real_apply


def test_registry_exception_is_gated():
    # setfacl missing raises from subprocess.run; that must not retry at 4 Hz.
    n_calls = [0]
    real_nodes, real_apply = L.uaccess_seat_nodes, L.apply_uaccess_acl
    L.uaccess_seat_nodes = lambda seat='seat0': [node('exc/a')]
    def boom(*a):
        n_calls[0] += 1
        raise FileNotFoundError('setfacl')
    L.apply_uaccess_acl = boom
    try:
        reg = _bare_registry()
        _set_active(reg, 1000)
        for _ in range(8):
            reg._write_derived()
        check('exception: gated, not retried every cycle', n_calls[0] == 1,
              'calls=%d' % n_calls[0])
    finally:
        L.uaccess_seat_nodes, L.apply_uaccess_acl = real_nodes, real_apply


def test_fresh_registry_grants_ungranted_node():
    # Stands in for schema-udev's ACL apply having failed: a fresh registry
    # (as after a logind restart) holds no cache and must grant the node on
    # its first pass, with real setfacl.
    real_nodes = L.uaccess_seat_nodes
    n = node('restart/a')
    subprocess.run(['setfacl', '-b', n], check=True)
    L.uaccess_seat_nodes = lambda seat='seat0': [n]
    reg = _bare_registry()
    try:
        _set_active(reg, uid)
        reg._write_derived()
        check('fresh registry grants an ungranted node', f'user:{uid}:rw' in getfacl(n))
    finally:
        L.uaccess_seat_nodes = real_nodes
        _logout(reg)


def main():
    print(f"schema-logind uaccess re-scan tests (run dir {RUNDIR})\n")
    for fn in (test_enumerate, test_apply, test_registry_fires_on_change,
               test_registry_refires_on_node_readd,
               test_registry_enumerates_only_on_udev_change,
    test_registry_enumeration_rate_capped,
               test_apply_reports_failures, test_registry_revokes_when_no_active,
               test_registry_revokes_vanished_seat, test_registry_retries_failed_nodes,
               test_registry_partial_switch_failure_revokes_both,
               test_registry_first_login_partial_failure_then_logout,
               test_registry_exception_is_gated, test_fresh_registry_grants_ungranted_node):
        print(fn.__name__)
        fn()
        print()
    passed = sum(1 for r in results if r)
    print(f"{passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


if __name__ == '__main__':
    sys.exit(main())
