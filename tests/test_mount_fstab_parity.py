#!/usr/bin/env python3
# schema-mount-fstab applies what systemd-remount-fs, the fstab tmpfs lines and
# tmp.mount would apply under stock systemd.
import os
import shutil
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, 'scripts', 'schema-mount-fstab')

FAKES = {
    'mount': '''#!/bin/sh
echo "mount $*" >> "$T/calls"
case "$*" in *"$FAKE_MOUNT_FAIL"*) [ -n "$FAKE_MOUNT_FAIL" ] && { echo "mount: bad option" >&2; exit 32; } ;; esac
for a; do t=$a; done
echo "$t" >> "$T/mounted"
''',
    'findmnt': '''#!/bin/sh
for a; do t=$a; done
for m in $FAKE_MOUNTED $(cat "$T/mounted" 2>/dev/null); do [ "$m" = "$t" ] && exit 0; done
exit 1
''',
    'blkid': '#!/bin/sh\necho /dev/fake-d\n',
    'fsck': '#!/bin/sh\nexit 0\n',
    'modprobe': '#!/bin/sh\n',
    'btrfs': '#!/bin/sh\nexit 0\n',
}

TMP_UNIT = '''[Unit]
Description=Temporary Directory /tmp
[Mount]
What=tmpfs
Where=/tmp
Type=tmpfs
Options=mode=1777,strictatime,nosuid,nodev,size=50%%,nr_inodes=1m,x-systemd.graceful-option=usrquota
'''

results = []


def check(name, ok, detail=''):
    results.append(ok)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail and not ok else ''))


def run(fstab, mounted='', fail='', units=None, args=(), parallel=1, hold=''):
    t = tempfile.mkdtemp(prefix='schema-parity-')
    try:
        b = os.path.join(t, 'bin')
        os.mkdir(b)
        for n, body in FAKES.items():
            open(os.path.join(b, n), 'w').write(body)
            os.chmod(os.path.join(b, n), 0o755)
        ud = []
        for i, (files, wants) in enumerate(units or []):
            d = os.path.join(t, f'u{i}')
            os.makedirs(os.path.join(d, 'local-fs.target.wants'))
            for name, body in files.items():
                p = os.path.join(d, name)
                if body is None:
                    os.symlink('/dev/null', p)
                else:
                    open(p, 'w').write(body)
            if wants:
                os.symlink('../tmp.mount', os.path.join(d, 'local-fs.target.wants', 'tmp.mount'))
            ud.append(d)
        if fstab is not None:
            open(os.path.join(t, 'fstab'), 'w').write(fstab)
        open(os.path.join(t, 'cmdline'), 'w').write('fsck.mode=skip\n')
        env = dict(os.environ, T=t, PATH=b + ':' + os.environ['PATH'],
                   SCHEMA_FSTAB=os.path.join(t, 'fstab'), SCHEMA_CONSOLE=os.path.join(t, 'console'),
                   SCHEMA_CMDLINE=os.path.join(t, 'cmdline'), SCHEMA_RUN=t,
                   SCHEMA_UNIT_DIRS=' '.join(ud) or os.path.join(t, 'none'),
                   FAKE_MOUNTED=mounted, FAKE_MOUNT_FAIL=fail, SCHEMA_TMP_LOCK_HOLD=hold)
        # args: one list for every process, or a list of lists, one per process
        per = args if args and isinstance(args[0], list) else [list(args)] * parallel
        ps = [subprocess.Popen(['sh', SCRIPT, *a], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
              for a in per]
        outs = [p.communicate(timeout=30)[0] for p in ps]
        r = subprocess.CompletedProcess(ps[0].args, max(p.returncode for p in ps), ''.join(outs), '')
        calls = open(os.path.join(t, 'calls')).read().splitlines() if os.path.exists(os.path.join(t, 'calls')) else []
        return r.returncode, calls, r.stdout + r.stderr
    finally:
        shutil.rmtree(t)


ROOT = 'UUID=abc / btrfs subvol=root,compress=zstd:1,x-systemd.device-timeout=0 0 0\n'

print('root remount')
rc, calls, out = run(ROOT, mounted='/')
check('/ remounted with its fstab options, x- and noise options dropped',
      calls == ['mount -o remount,subvol=root,compress=zstd:1 /'], calls)
check('exit 0', rc == 0)
rc, calls, out = run('UUID=abc /home btrfs subvol=home 0 0\n', mounted='/')
check('no / entry: no remount', not any('remount' in c for c in calls), calls)
rc, calls, out = run(ROOT + 'UUID=abc /home btrfs subvol=home,compress=zstd:1 0 0\n', mounted='/')
check('/ remounted before /home is mounted',
      len(calls) == 2 and 'remount' in calls[0] and calls[1].endswith('/home'), calls)
rc, calls, out = run(ROOT, mounted='/', fail='remount')
check('failed remount: logged, left as mounted, exit 0',
      rc == 0 and 'FAILED, left as mounted' in out and 'rescue' not in out.lower(), out)
rc, calls, out = run('UUID=abc / btrfs noauto 0 0\n', mounted='/')
check('noauto / entry: left alone', calls == [], calls)

print('pseudo entries')
rc, calls, out = run('tmpfs /tmp tmpfs size=2G,mode=1777 0 0\n')
check('fstab tmpfs /tmp not mounted yet: mounted with its options',
      calls == ['mount -t tmpfs -o size=2G,mode=1777 tmpfs /tmp'], calls)
rc, calls, out = run('tmpfs /dev/shm tmpfs nosuid,nodev,size=1G 0 0\n', mounted='/dev/shm')
check('already-mounted pseudo entry: remounted with its options',
      calls == ['mount -o remount,nosuid,nodev,size=1G /dev/shm'], calls)
rc, calls, out = run('proc /proc proc hidepid=2 0 0\n', mounted='/proc')
check('proc hidepid=2: remounted (systemd-remount-fs does the same)',
      calls == ['mount -o remount,hidepid=2 /proc'], calls)
rc, calls, out = run('binfmt_misc /proc/sys/fs/binfmt_misc binfmt_misc defaults 0 0\n')
check('pseudo kind that is not mounted from fstab here: skipped, logged',
      calls == [] and 'skipped' in out, (calls, out))
rc, calls, out = run('tmpfs /scratch tmpfs size=1G 0 0\n', fail='/scratch')
check('pseudo mount failure: logged, exit 0', rc == 0 and 'FAILED' in out, out)

print('tmp.mount')
WANTED = [({'tmp.mount': TMP_UNIT}, True)]
rc, calls, out = run('', units=WANTED)
check('wanted tmp.mount: /tmp tmpfs with %% unescaped and usrquota tried',
      calls == ['mount -t tmpfs -o mode=1777,strictatime,nosuid,nodev,size=50%,nr_inodes=1m,usrquota tmpfs /tmp'], calls)
rc, calls, out = run('', units=WANTED, fail='usrquota')
check('kernel refuses the graceful option: retried without it',
      bool(calls) and calls[-1] == 'mount -t tmpfs -o mode=1777,strictatime,nosuid,nodev,size=50%,nr_inodes=1m tmpfs /tmp'
      and rc == 0 and '/tmp mounted' in out, calls)
rc, calls, out = run('', units=[({'tmp.mount': TMP_UNIT}, False)])
check('unit present but not wanted: /tmp left alone', calls == [], calls)
rc, calls, out = run('', units=[({'tmp.mount': None}, False), ({'tmp.mount': TMP_UNIT}, True)])
check('masked in /etc: /tmp left alone', calls == [] and 'masked' in out, (calls, out))
rc, calls, out = run('', units=[({'tmp.mount': TMP_UNIT.replace('size=50%%', 'size=1G')}, False),
                                ({'tmp.mount': TMP_UNIT}, True)])
check('/etc copy overrides /usr/lib by name', len(calls) == 1 and 'size=1G' in calls[0], calls)
rc, calls, out = run('tmpfs /tmp tmpfs size=2G 0 0\n', units=WANTED)
check('fstab /tmp wins over tmp.mount', calls == ['mount -t tmpfs -o size=2G tmpfs /tmp'], calls)
rc, calls, out = run('UUID=x /tmp ext4 noauto 0 2\n', units=WANTED)
check('noauto fstab /tmp: no tmpfs in its place', calls == [], calls)
rc, calls, out = run('UUID=x /tmp ext4 nofail 0 0\n', units=WANTED, fail='/tmp')
check('nofail fstab /tmp that failed: no tmpfs in its place',
      not any(c.endswith('tmpfs /tmp') for c in calls), calls)
rc, calls, out = run('UUID=d /data ext4 defaults 0 0\n', units=WANTED)
check('tmp.mount applied before the disk mounts', calls[:1] and calls[0].endswith('tmpfs /tmp')
      and any('/data' in c for c in calls[1:]), calls)
print('--tmp (sysprep, before it lays out /tmp)')
rc, calls, out = run('UUID=d /data ext4 defaults 0 0\n', units=WANTED, args=['--tmp'])
check('--tmp: tmp.mount only, no disk mounts', len(calls) == 1 and calls[0].endswith('tmpfs /tmp') and rc == 0, calls)
rc, calls, out = run('tmpfs /tmp tmpfs size=2G 0 0\nUUID=d /data ext4 defaults 0 0\n', units=WANTED, args=['--tmp'])
check('--tmp: an fstab tmpfs /tmp is mounted, tmp.mount is not', calls == ['mount -t tmpfs -o size=2G tmpfs /tmp'], calls)
rc, calls, out = run('UUID=x /tmp ext4 defaults 0 2\n', units=WANTED, args=['--tmp'])
check('--tmp: a disk /tmp waits for the full pass', calls == [], calls)
rc, calls, out = run('', units=WANTED, args=[['--tmp'], ['--tmp']], hold='0.5')
check('two --tmp callers racing: one tmpfs on /tmp, not two',
      sum(c.endswith('tmpfs /tmp') for c in calls) == 1, calls)
rc, calls, out = run('UUID=d /data ext4 defaults 0 0\n', units=WANTED, args=[['--tmp'], []], hold='0.5')
check('--tmp racing the full pass: one tmpfs on /tmp, /data still mounted',
      sum(c.endswith('tmpfs /tmp') for c in calls) == 1 and any(c.endswith('/data') for c in calls), calls)
rc, calls, out = run('tmpfs /tmp tmpfs size=2G 0 0\n', args=[['--tmp'], []], hold='0.5')
check('fstab tmpfs /tmp, --tmp racing the full pass: mounted once, never remounted',
      [c for c in calls if '/tmp' in c] == ['mount -t tmpfs -o size=2G tmpfs /tmp'], calls)
rc, calls, out = run('tmpfs /tmp tmpfs size=2G 0 0\n', fail='size=2G')
check('fstab tmpfs /tmp that fails: one attempt, one FAILED line',
      len([c for c in calls if '/tmp' in c]) == 1 and out.count('/tmp mount FAILED') == 1, (calls, out))
DISK_UNIT = TMP_UNIT.replace('What=tmpfs', 'What=/dev/disk/by-uuid/x').replace('Type=tmpfs', 'Type=ext4')
rc, calls, out = run('', units=[({'tmp.mount': DISK_UNIT}, True)], args=['--tmp'])
check('--tmp: a device-backed tmp.mount waits for the full pass', calls == [] and 'FAILED' not in out, (calls, out))
rc, calls, out = run('tmpfs /tmp tmpfs size=2G 0 0\n')
check('full pass: an fstab tmpfs /tmp mounted once, not mounted then remounted',
      calls == ['mount -t tmpfs -o size=2G tmpfs /tmp'], calls)
rc, calls, out = run('', units=WANTED, mounted='/tmp')
check('/tmp already mounted: left alone', calls == [], calls)

# a live image has no /etc/fstab at all: under systemd that is nothing to mount,
# not a failure, and tmp.mount still applies
rc, calls, out = run(None, units=WANTED)
check('no fstab file: exit 0, wanted tmp.mount still mounted',
      rc == 0 and calls == ['mount -t tmpfs -o mode=1777,strictatime,nosuid,nodev,size=50%,nr_inodes=1m,usrquota tmpfs /tmp'],
      (rc, calls, out))
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
