#!/usr/bin/env python3
"""schema-systemd1 spawns `schema-ctl status` only when PID 1's shm seq moved
(#644), with a FULL_POLL_S safety net and the old behaviour when there is no
usable export."""
import importlib.util
import os
import struct
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("systemd1", os.path.join(HERE, "..", "scripts", "schema-systemd1.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

results = []
def check(name, ok, detail=''):
    results.append(bool(ok)); print(("  PASS  " if ok else "  FAIL  ") + name + (f"  — {detail}" if detail else ''))

TMP = tempfile.mkdtemp(prefix='systemd1-shm-')
SHM = os.path.join(TMP, 'schema-init')

def write_shm(seq, magic=m.SHM_MAGIC):
    # in place, like PID 1: the shim's mapping must see the new bytes
    mode = 'r+b' if os.path.exists(SHM) else 'wb'
    with open(SHM, mode) as f:
        f.seek(0)
        f.write(struct.pack('<II', magic, seq) + b'\0' * 56)

clock = [1000.0]
m.time.monotonic = lambda: clock[0]
spawns = [0]
class Res:
    returncode, stdout = 0, '{"services": []}'
def fake_run(*a, **k):
    spawns[0] += 1
    return Res()
m.subprocess.run = fake_run

def manager(path=SHM):
    mgr = m.Systemd1Manager.__new__(m.Systemd1Manager)
    mgr.units = {}
    mgr._last_poll = 0.0
    mgr._poll_cache_sec = 0.8
    mgr._shm = m.ShmSeq(path)
    mgr._seen_seq = None
    mgr._kick = None
    mgr._retry = False
    mgr._waiter = None
    mgr._tick_src = mgr._tick_ms = None
    mgr._main = False
    mgr._priv_server = None
    return mgr

def step(mgr, secs=1.0):
    clock[0] += secs
    mgr.poll_and_update()


write_shm(7)
mgr = manager()
step(mgr)
check('first poll spawns', spawns[0] == 1, str(spawns[0]))
for _ in range(10):
    step(mgr)
check('idle: seq still, no spawn for 10 ticks', spawns[0] == 1, str(spawns[0]))
write_shm(8)
step(mgr)
check('seq moved: spawns once', spawns[0] == 2, str(spawns[0]))
step(mgr)
check('then quiet again', spawns[0] == 2, str(spawns[0]))
step(mgr, m.FULL_POLL_S)
check('safety net: a full poll every FULL_POLL_S', spawns[0] == 3, str(spawns[0]))

spawns[0] = 0
write_shm(9, magic=0x12345678)
step(mgr); step(mgr)
check('foreign layout: falls back to polling every tick', spawns[0] == 2, str(spawns[0]))
write_shm(9)
step(mgr); step(mgr)
check('layout back: gated again', spawns[0] == 3, str(spawns[0]))

spawns[0] = 0
mgr = manager(os.path.join(TMP, 'missing'))
step(mgr); step(mgr)
check('no export: polls every tick as before', spawns[0] == 2, str(spawns[0]))

spawns[0] = 0
mgr = manager()
step(mgr); step(mgr)
mgr.poll_and_update(force=True)
check('force still spawns with seq unchanged', spawns[0] == 2, str(spawns[0]))

spawns[0] = 0
mgr = manager()
step(mgr)
class Stub:
    path = '/org/freedesktop/systemd1/unit/foo_2eservice'
    def remove_from_connection(self):
        pass
mgr.units = {'foo.service': Stub()}
mgr.UnitRemoved = lambda *a: None
def failing_run(*a, **k):
    spawns[0] += 1
    raise m.subprocess.TimeoutExpired('schema-ctl', 5)
m.subprocess.run = failing_run
write_shm(10)
step(mgr)
check('failed read keeps the units', 'foo.service' in mgr.units, repr(mgr.units))
m.subprocess.run = fake_run
step(mgr)
check('failed read: next tick polls again with seq still', spawns[0] == 3, str(spawns[0]))

# -- arm_tick: 1 s only while something needs it ---------------------------
armed, removed = [], []
m.GLib.timeout_add = lambda ms, fn, *a: (armed.append(ms), len(armed))[1]
m.GLib.source_remove = lambda src: removed.append(src)
class Live:
    alive = True
class Srv:
    conn_mgrs = None
mgr = manager(); mgr._main = True; mgr._waiter = Live(); mgr._priv_server = Srv()
mgr.arm_tick()
check('tick: idle with a live waiter is SWEEP_S', armed[-1] == m.SWEEP_S * 1000, repr(armed))
Srv.conn_mgrs = {1: object()}
mgr.arm_tick()
check('tick: a private peer brings it back to 1 s at once', armed[-1] == 1000 and removed, repr((armed, removed)))
Srv.conn_mgrs = None
mgr._tick_src = None; mgr._retry = True; mgr.arm_tick()
check('tick: a failed read retries at 1 s', armed[-1] == 1000, repr(armed))
mgr._tick_src = None; mgr._retry = False; mgr._waiter.alive = False; mgr.arm_tick()
check('tick: a dead waiter falls back to 1 s', armed[-1] == 1000, repr(armed))
n = len(armed)
peer = manager(); peer.arm_tick()
check('tick: a per-peer manager never arms one', len(armed) == n, repr(armed))

# -- SeqWaiter: sleeps on seq as a futex, woken by PID 1's FUTEX_WAKE -------
import ctypes, mmap, threading, time as _t
real_mono = __import__('time').perf_counter

def waiter_case(wake):
    path = os.path.join(TMP, 'w%d' % wake)
    with open(path, 'wb') as f:
        f.write(struct.pack('<II', m.SHM_MAGIC, 1) + b'\0' * 56)
    rfd, wfd = os.pipe2(os.O_NONBLOCK)
    w = m.SeqWaiter(wfd, path)
    w.start()
    rw = open(path, 'r+b'); mm = mmap.mmap(rw.fileno(), 8)
    buf = (ctypes.c_char * 8).from_buffer(mm)
    lat = []
    for seq in (2, 3, 4):
        real_sleep(0.3)
        struct.pack_into('<I', mm, 4, seq)
        t = real_mono()
        if wake:
            w.libc.syscall(w.nr, ctypes.addressof(buf) + 4, 1, 0x7fffffff, None, None, 0)
        while real_mono() - t < 3:
            try:
                if os.read(rfd, 64):
                    break
            except BlockingIOError:
                real_sleep(0.005)
        lat.append(real_mono() - t)
    struct.pack_into('<I', mm, 0, 0)        # layout gone: the thread must exit
    w.libc.syscall(w.nr, ctypes.addressof(buf) + 4, 1, 0x7fffffff, None, None, 0)
    real_sleep(0.1)
    del buf; mm.close(); rw.close()
    return w, lat

real_sleep = __import__('time').sleep
w, lat = waiter_case(True)
check('waiter: PID 1 wake notifies at once', max(lat) < 0.1, '%r' % lat)
check('waiter: a seen wake proves PID 1 sends them', w.proven)
w, lat = waiter_case(False)
check('waiter: no wakes (older PID 1) still notices within ~1 s', max(lat) < 1.6, '%r' % lat)
check('waiter: never proven without a wake', not w.proven)

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
