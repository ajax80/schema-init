#!/usr/bin/env python3
"""kernel-install plugin tests: the schema-init per-kernel BLS entry generator.

Drives distros/shared/kernel-install/99-schema-init.install with the arguments
and env kernel-install passes (COMMAND KERNEL_VERSION, KERNEL_INSTALL_BOOT_ROOT,
KERNEL_INSTALL_ENTRY_TOKEN), against a temp /boot tree. A stub grub2-editenv on
PATH records the saved_entry the hook would set, so the marker-gated default
tracking is checked without a real bootloader.

  ./tests/test_kernel_install_hook.py    exit 0 all pass, 1 any fail
"""
import os
import sys
import stat
import tempfile
import subprocess

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK = os.path.join(REPO, 'distros/shared/kernel-install/99-schema-init.install')
TOKEN = '8ac661a02a5647aaa4f14e6f78f77879'
VER = '7.1.12-200.fc44.x86_64'

results = []


def check(name, ok, detail=''):
    results.append(ok)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ''))
    return ok


def new_tree(marker=True, extras=True):
    root = tempfile.mkdtemp(prefix='schema-ki-')
    boot = os.path.join(root, 'boot')
    entries = os.path.join(boot, 'loader/entries')
    os.makedirs(entries)
    with open(os.path.join(entries, f'{TOKEN}-{VER}.conf'), 'w') as f:
        f.write(
            f'title Fedora Linux ({VER}) 44 (KDE Plasma Desktop Edition)\n'
            f'version {VER}\n'
            f'linux /vmlinuz-{VER}\n'
            f'initrd /initramfs-{VER}.img $tuned_initrd\n'
            f'options root=UUID=abc ro rootflags=subvol=root rhgb quiet $tuned_params\n'
            f'grub_users $grub_users\ngrub_arg --unrestricted\ngrub_class fedora\n')
    # a rescue + a stock older kernel that must NOT be picked as the clone source
    with open(os.path.join(entries, f'{TOKEN}-0-rescue.conf'), 'w') as f:
        f.write('title rescue\nversion 0-rescue\noptions ro\n')

    conf_root = os.path.join(root, 'etc/schema-init')
    os.makedirs(conf_root)
    if extras:
        os.makedirs(os.path.join(conf_root, 'kernel-cmdline.d'))
        with open(os.path.join(conf_root, 'kernel-cmdline.d/10-radeon.conf'), 'w') as f:
            f.write('# optiplex GPU\nmodprobe.blacklist=radeon\n')
    if marker:
        open(os.path.join(conf_root, 'boot-default'), 'w').close()

    # stub grub2-editenv on PATH that records "set saved_entry=..."
    bind = os.path.join(root, 'bin')
    os.makedirs(bind)
    rec = os.path.join(root, 'grubenv-set.log')
    stub = os.path.join(bind, 'grub2-editenv')
    with open(stub, 'w') as f:
        f.write('#!/bin/sh\nfor a in "$@"; do case "$a" in saved_entry=*) '
                f'echo "$a" >> "{rec}";; esac; done\nexit 0\n')
    os.chmod(stub, 0o755)
    # a schema-init on PATH so the auto-resolve path (empty SCHEMA_INIT_BIN) has
    # something deterministic to find
    si = os.path.join(bind, 'schema-init')
    open(si, 'w').close(); os.chmod(si, 0o755)
    return root, boot, entries, conf_root, rec, bind


def run(cmd, ver, boot, conf_root, bind, extra_env=None):
    env = dict(os.environ)
    env['KERNEL_INSTALL_BOOT_ROOT'] = boot
    env['KERNEL_INSTALL_ENTRY_TOKEN'] = TOKEN
    env['SCHEMA_INIT_CONF_ROOT'] = conf_root
    env['SCHEMA_INIT_BIN'] = '/usr/bin/schema-init'   # deterministic; host-independent
    env['PATH'] = bind + os.pathsep + env['PATH']
    # never read the host's /sys, /proc/cmdline, /lib/modules or /var/lib
    root = os.path.dirname(boot)
    env['SCHEMA_INIT_SYSFS'] = os.path.join(root, 'sys')
    env['SCHEMA_INIT_MODULES'] = os.path.join(root, 'lib/modules')
    env['SCHEMA_INIT_PROC_CMDLINE'] = os.path.join(root, 'proc-cmdline')
    env['SCHEMA_INIT_STATE_DIR'] = os.path.join(root, 'var/lib/schema-init')
    env['SCHEMA_INIT_RUNNING_KERNEL'] = '7.0.1-200.fc44.x86_64'
    if extra_env:
        env.update(extra_env)
    return subprocess.run(['sh', HOOK, cmd, ver, os.path.join(boot, 'x')],
                          env=env, capture_output=True, text=True)


def test_add_full():
    root, boot, entries, conf_root, rec, bind = new_tree()
    r = run('add', VER, boot, conf_root, bind)
    check('add: exits 0', r.returncode == 0, r.stderr)
    conf = os.path.join(entries, f'schema-{VER}.conf')
    check('add: schema entry created', os.path.isfile(conf))
    body = open(conf).read() if os.path.isfile(conf) else ''
    check('add: title suffixed', '(schema-init)' in body and 'title ' in body)
    opts = next((l for l in body.splitlines() if l.startswith('options ')), '')
    check('add: init= injected', 'init=/usr/bin/schema-init' in opts, opts)
    check('add: host extra args appended', 'modprobe.blacklist=radeon' in opts, opts)
    check('add: original args preserved', 'rootflags=subvol=root' in opts, opts)
    check('add: no double spaces in options', '  ' not in opts, opts)
    check('add: kernel image copied', f'linux /vmlinuz-{VER}' in body)
    check('add: default repointed (marker present)',
          os.path.isfile(rec) and f'saved_entry=schema-{VER}' in open(rec).read(),
          open(rec).read() if os.path.isfile(rec) else '<no grubenv call>')


def test_no_marker_leaves_default():
    root, boot, entries, conf_root, rec, bind = new_tree(marker=False)
    run('add', VER, boot, conf_root, bind)
    check('no-marker: no schema entry (box has not opted in)',
          not os.path.isfile(os.path.join(entries, f'schema-{VER}.conf')))
    check('no-marker: default NOT touched', not os.path.isfile(rec),
          open(rec).read() if os.path.isfile(rec) else '')


def test_no_default_knob():
    root, boot, entries, conf_root, rec, bind = new_tree()
    run('add', VER, boot, conf_root, bind, {'SCHEMA_INIT_NO_DEFAULT': '1'})
    check('no-default knob: entry still cloned',
          os.path.isfile(os.path.join(entries, f'schema-{VER}.conf')))
    check('no-default knob: default NOT touched', not os.path.isfile(rec),
          open(rec).read() if os.path.isfile(rec) else '')


def test_no_extras():
    root, boot, entries, conf_root, rec, bind = new_tree(extras=False)
    run('add', VER, boot, conf_root, bind)
    opts = next((l for l in open(os.path.join(entries, f'schema-{VER}.conf'))
                 if l.startswith('options ')), '')
    check('no-extras: init= present', 'init=/usr/bin/schema-init' in opts)
    check('no-extras: no stray radeon', 'radeon' not in opts, opts)


def test_idempotent_add():
    root, boot, entries, conf_root, rec, bind = new_tree()
    run('add', VER, boot, conf_root, bind)
    run('add', VER, boot, conf_root, bind)
    opts = next((l for l in open(os.path.join(entries, f'schema-{VER}.conf'))
                 if l.startswith('options ')), '')
    check('idempotent: init= not duplicated', opts.count('init=/usr/bin/schema-init') == 1, opts)


def test_init_path_override():
    root, boot, entries, conf_root, rec, bind = new_tree()
    run('add', VER, boot, conf_root, bind,
        extra_env={'SCHEMA_INIT_BIN': '/sbin/schema-init'})
    opts = next((l for l in open(os.path.join(entries, f'schema-{VER}.conf'))
                 if l.startswith('options ')), '')
    check('override: uses SCHEMA_INIT_BIN path', 'init=/sbin/schema-init' in opts, opts)
    check('override: not the default path', 'init=/usr/bin/schema-init' not in opts, opts)


def test_no_double_init():
    # a stock entry that already carries a (differently-pathed) schema init must
    # not get a second init= appended
    root, boot, entries, conf_root, rec, bind = new_tree(extras=False)
    stock = os.path.join(entries, f'{TOKEN}-{VER}.conf')
    body = open(stock).read().replace(
        'options root=UUID=abc ro',
        'options root=UUID=abc ro init=/sbin/schema-init')
    open(stock, 'w').write(body)
    run('add', VER, boot, conf_root, bind)
    opts = next((l for l in open(os.path.join(entries, f'schema-{VER}.conf'))
                 if l.startswith('options ')), '')
    check('no-double: exactly one init=', opts.count('init=') == 1, opts)


def test_auto_resolve_from_path():
    root, boot, entries, conf_root, rec, bind = new_tree(extras=False)
    run('add', VER, boot, conf_root, bind, extra_env={'SCHEMA_INIT_BIN': ''})
    opts = next((l for l in open(os.path.join(entries, f'schema-{VER}.conf'))
                 if l.startswith('options ')), '')
    check('auto-resolve: uses schema-init found on PATH',
          f'init={os.path.join(bind, "schema-init")}' in opts, opts)


def test_keeps_booted_init_path():
    # rpm's scriptlet PATH finds /sbin/schema-init first; a box booted with another
    # path must keep it, or verify refuses the reboot (#701)
    def opts(entries, ver):
        return next((l for l in open(os.path.join(entries, f'schema-{ver}.conf'))
                     if l.startswith('options ')), '')
    def cmdline(root, words):
        with open(os.path.join(root, 'proc-cmdline'), 'w') as f:
            f.write(f'BOOT_IMAGE=/vmlinuz ro {words} quiet\n')
    auto = {'SCHEMA_INIT_BIN': ''}
    root, boot, entries, conf_root, rec, bind = new_tree(extras=False)
    booted, other = os.path.join(root, 'usr/sbin/schema-init'), os.path.join(root, 'sbin/schema-init')
    for b in (booted, other):
        os.makedirs(os.path.dirname(b), exist_ok=True)
        open(b, 'w').close(); os.chmod(b, 0o755)
    on_path = f'init={os.path.join(bind, "schema-init")}'
    conf = os.path.join(entries, f'schema-{VER}.conf')
    cmdline(root, f'rd.init=/x init={booted}')
    run('add', VER, boot, conf_root, bind, extra_env=auto)
    o = opts(entries, VER)
    check('booted-init: the running cmdline\'s path', f'init={booted}' in o and o.count('init=') == 1, o)
    # an earlier re-clone wrote the PATH one: the booted path repairs it
    run('add', VER, boot, conf_root, bind, extra_env={'SCHEMA_INIT_BIN': other})
    run('add', VER, boot, conf_root, bind, extra_env=auto)
    o = opts(entries, VER)
    check('booted-init: the booted path wins over the entry\'s', f'init={booted}' in o and o.count('init=') == 1, o)
    # booted from stock: this entry's path, else another schema entry's
    cmdline(root, 'init=/usr/lib/systemd/systemd')
    run('add', VER, boot, conf_root, bind, extra_env={'SCHEMA_INIT_BIN': other})
    run('add', VER, boot, conf_root, bind, extra_env=auto)
    o = opts(entries, VER)
    check('booted-init: a stock boot keeps the entry\'s path', f'init={other}' in o, o)
    os.rename(conf, os.path.join(entries, 'schema-6.0.0-100.fc44.x86_64.conf'))
    run('add', VER, boot, conf_root, bind, extra_env=auto)
    o = opts(entries, VER)
    check('booted-init: a new entry takes another schema entry\'s path', f'init={other}' in o, o)
    # a recorded path that no longer exists: PATH
    os.remove(other)
    os.remove(conf)
    run('add', VER, boot, conf_root, bind, extra_env=auto)
    o = opts(entries, VER)
    check('booted-init: a missing path falls back to PATH', on_path in o, o)
    cmdline(root, f'init={booted}')
    run('add', VER, boot, conf_root, bind, extra_env={'SCHEMA_INIT_BIN': other})
    o = opts(entries, VER)
    check('booted-init: SCHEMA_INIT_BIN still wins', f'init={other}' in o and o.count('init=') == 1, o)


def test_remove():
    root, boot, entries, conf_root, rec, bind = new_tree()
    run('add', VER, boot, conf_root, bind)
    conf = os.path.join(entries, f'schema-{VER}.conf')
    check('remove: entry exists before', os.path.isfile(conf))
    run('remove', VER, boot, conf_root, bind)
    check('remove: schema entry deleted', not os.path.isfile(conf))
    check('remove: stock entry untouched',
          os.path.isfile(os.path.join(entries, f'{TOKEN}-{VER}.conf')))


def test_pin_enforced_over_stock():
    root, boot, entries, conf_root, rec, bind = new_tree()
    pinned = 'schema-7.1.10-200.fc44.x86_64'
    with open(os.path.join(entries, f'{pinned}.conf'), 'w') as f:
        f.write('title pinned\nversion 7.1.10-200.fc44.x86_64\n'
                 'options ro init=/usr/bin/schema-init\n')
    with open(os.path.join(conf_root, 'boot-default'), 'w') as f:
        f.write(pinned)
    run('add', VER, boot, conf_root, bind)
    log = open(rec).read() if os.path.isfile(rec) else ''
    check('pin: saved_entry actively set to the pin, not the new kernel',
          f'saved_entry={pinned}' in log, log)
    check('pin: new kernel version NOT left as the default',
          f'saved_entry=schema-{VER}' not in log, log)


def test_pin_broken_falls_back_to_advance():
    root, boot, entries, conf_root, rec, bind = new_tree()
    with open(os.path.join(conf_root, 'boot-default'), 'w') as f:
        f.write('schema-9.9.9-nonexistent.fc44.x86_64')
    run('add', VER, boot, conf_root, bind)
    log = open(rec).read() if os.path.isfile(rec) else ''
    check('pin-broken: falls back to advancing to the new kernel',
          f'saved_entry=schema-{VER}' in log, log)


def test_marker_whitespace_and_conf_suffix_normalized():
    root, boot, entries, conf_root, rec, bind = new_tree()
    pinned = 'schema-7.1.10-200.fc44.x86_64'
    with open(os.path.join(entries, f'{pinned}.conf'), 'w') as f:
        f.write('title pinned\nversion 7.1.10-200.fc44.x86_64\n'
                 'options ro init=/usr/bin/schema-init\n')
    with open(os.path.join(conf_root, 'boot-default'), 'w') as f:
        f.write(f'  {pinned}.conf  \n')
    run('add', VER, boot, conf_root, bind)
    log = open(rec).read() if os.path.isfile(rec) else ''
    check('marker normalization: whitespace + .conf suffix still resolves the pin',
          f'saved_entry={pinned}' in log, log)


def test_esp_boot_root_falls_back_to_grub_entries():
    # kernel-install hands BOOT_ROOT=/boot/efi (no loader/entries) on Fedora GRUB
    root, boot, entries, conf_root, rec, bind = new_tree()
    esp = os.path.join(root, 'esp')
    os.makedirs(esp)
    r = run('add', VER, esp, conf_root, bind,
            extra_env={'SCHEMA_INIT_GRUB_ENTRIES': entries})
    check('esp-root: exits 0', r.returncode == 0, r.stderr)
    check('esp-root: schema entry created in grub entries dir',
          os.path.isfile(os.path.join(entries, f'schema-{VER}.conf')))
    check('esp-root: default repointed',
          os.path.isfile(rec) and f'saved_entry=schema-{VER}' in open(rec).read())


def test_add_refreshes_older_schema_entries():
    # grub2-mkconfig (run by 20-grub.install) rewrote every entry's options,
    # stripping init= from the older kernel's schema entry
    root, boot, entries, conf_root, rec, bind = new_tree()
    old = '6.19.10-300.fc44.x86_64'
    wiped = 'options root=UUID=abc ro rootflags=subvol=root rhgb quiet\n'
    with open(os.path.join(entries, f'{TOKEN}-{old}.conf'), 'w') as f:
        f.write(f'title Fedora Linux ({old}) 44\nversion {old}\nlinux /vmlinuz-{old}\n' + wiped)
    with open(os.path.join(entries, f'schema-{old}.conf'), 'w') as f:
        f.write(f'title Fedora Linux ({old}) 44 (schema-init)\nversion {old}\nlinux /vmlinuz-{old}\n' + wiped)
    run('add', VER, boot, conf_root, bind)
    body = open(os.path.join(entries, f'schema-{old}.conf')).read()
    opts = next((l for l in body.splitlines() if l.startswith('options ')), '')
    check('refresh: older schema entry gets init= back', 'init=/usr/bin/schema-init' in opts, opts)
    check('refresh: older title not double-suffixed', body.count('(schema-init)') == 1, body)
    check('refresh: new kernel still the default',
          f'saved_entry=schema-{VER}' in open(rec).read().splitlines()[-1])


def test_add_leaves_orphan_schema_entry():
    # a schema entry whose stock twin is gone is left as-is, not deleted
    root, boot, entries, conf_root, rec, bind = new_tree()
    orphan = os.path.join(entries, 'schema-5.0.0.conf')
    with open(orphan, 'w') as f:
        f.write('title orphan (schema-init)\noptions ro init=/usr/bin/schema-init\n')
    r = run('add', VER, boot, conf_root, bind)
    check('orphan: add exits 0', r.returncode == 0, r.stderr)
    check('orphan: untouched', os.path.isfile(orphan) and 'orphan' in open(orphan).read())


def test_remove_ignores_non_kernel_schema_entries():
    # schema-init.conf (migrate) and schema-good-* (snapshot) sort above kernel
    # versions; removing a kernel must fall back to a real kernel entry
    root, boot, entries, conf_root, rec, bind = new_tree()
    old = '7.0.1-200.fc44.x86_64'
    with open(os.path.join(entries, f'{TOKEN}-{old}.conf'), 'w') as f:
        f.write(f'title Fedora ({old})\nversion {old}\noptions ro\n')
    run('add', old, boot, conf_root, bind)
    run('add', VER, boot, conf_root, bind)
    for n in ('schema-init.conf', 'schema-good-fallback-20260915.conf'):
        with open(os.path.join(entries, n), 'w') as f:
            f.write('title pinned (schema-init)\noptions ro init=/usr/bin/schema-init\n')
    os.remove(os.path.join(entries, f'{TOKEN}-{VER}.conf'))
    open(rec, 'w').close()
    run('remove', VER, boot, conf_root, bind)
    got = open(rec).read().strip().splitlines()
    check('remove: default falls back to the surviving kernel entry',
          got[-1:] == [f'saved_entry=schema-{old}'], repr(got))


SVER = '7.3.9-cachyos1-schema.fc44.x86_64'
RUNNING = '7.0.1-200.fc44.x86_64'


def write_entry(entries, ver, initrd=True, opts='root=UUID=abc ro rootflags=subvol=root init=/sbin/schema-init'):
    path = os.path.join(entries, f'{TOKEN}-{ver}.conf')
    with open(path, 'w') as f:
        f.write(f'title Fedora Linux ({ver}) 44\nversion {ver}\nlinux /vmlinuz-{ver}\n'
                + (f'initrd /initramfs-{ver}.img $tuned_initrd\n' if initrd else '')
                + f'options {opts}\ngrub_class fedora\n')
    return path


def blkid_stub(bind, mapping):
    # blkid -t UUID=<u> -s PARTUUID -o value
    cases = ''.join(f'  UUID={u}) echo {p};;\n' for u, p in mapping.items())
    stub = os.path.join(bind, 'blkid')
    with open(stub, 'w') as f:
        f.write('#!/bin/sh\ncase "$2" in\n' + cases + '  *) exit 2;;\nesac\n')
    os.chmod(stub, 0o755)


def schema_box(nvidia=False, with_module=False, marker=False):
    # blakbox shape: no marker, init= on the running cmdline, nvidia loaded
    root, boot, entries, conf_root, rec, bind = new_tree(marker=marker, extras=False)
    os.remove(os.path.join(entries, f'{TOKEN}-{VER}.conf'))
    write_entry(entries, RUNNING, initrd=False,
                opts='root=PARTUUID=p1 ro rootflags=subvol=root init=/sbin/schema-init')
    write_entry(entries, SVER)
    with open(os.path.join(root, 'proc-cmdline'), 'w') as f:
        f.write('BOOT_IMAGE=/vmlinuz root=PARTUUID=p1 ro init=/sbin/schema-init\n')
    if nvidia:
        os.makedirs(os.path.join(root, 'sys/module/nvidia'))
    os.makedirs(os.path.join(root, 'lib/modules', SVER))
    if with_module:
        add_module(root, SVER)
    blkid_stub(bind, {'abc': 'p1'})
    return root, boot, entries, conf_root, rec, bind


def add_module(root, ver):
    d = os.path.join(root, 'lib/modules', ver, 'extra/nvidia-580xx')
    os.makedirs(d, exist_ok=True)
    open(os.path.join(d, 'nvidia.ko'), 'w').close()


def held(root):
    p = os.path.join(root, 'var/lib/schema-init/held-kernel')
    return open(p).read().strip() if os.path.isfile(p) else None


def saved(rec):
    return open(rec).read().split() if os.path.isfile(rec) else []


def test_noinitrd_entry_fixed():
    root, boot, entries, conf_root, rec, bind = schema_box()
    r = run('add', SVER, boot, conf_root, bind)
    check('noinitrd: exits 0', r.returncode == 0, r.stderr)
    body = open(os.path.join(entries, f'{TOKEN}-{SVER}.conf')).read()
    check('noinitrd: initrd line dropped', 'initrd' not in body, body)
    check('noinitrd: root=UUID= turned into root=PARTUUID=',
          'options root=PARTUUID=p1 ro rootflags=subvol=root init=/sbin/schema-init\n' in body, body)
    check('noinitrd: other lines kept', 'grub_class fedora' in body and f'linux /vmlinuz-{SVER}' in body)


def test_noinitrd_rpm_uname():
    # kernel-cachyos-schema rpm: rpm allows one '-', so the tag is ".schema."
    root, boot, entries, conf_root, rec, bind = schema_box()
    v = '7.3.6-1.cachyos1.schema.fc44.x86_64'
    write_entry(entries, v)
    run('add', v, boot, conf_root, bind)
    body = open(os.path.join(entries, f'{TOKEN}-{v}.conf')).read()
    check('rpm uname: initrd dropped + PARTUUID', 'initrd' not in body and 'root=PARTUUID=p1' in body, body)


def test_noinitrd_leaves_initramfs_kernels():
    root, boot, entries, conf_root, rec, bind = schema_box()
    write_entry(entries, VER)
    run('add', VER, boot, conf_root, bind)
    body = open(os.path.join(entries, f'{TOKEN}-{VER}.conf')).read()
    check('initramfs kernel: initrd kept', f'initrd /initramfs-{VER}.img' in body, body)
    check('initramfs kernel: root=UUID= kept', 'root=UUID=abc' in body, body)


def test_noinitrd_twin_fixed():
    root, boot, entries, conf_root, rec, bind = schema_box(marker=True)
    run('add', SVER, boot, conf_root, bind)
    body = open(os.path.join(entries, f'schema-{SVER}.conf')).read()
    check('noinitrd twin: no initrd', 'initrd' not in body, body)
    check('noinitrd twin: PARTUUID', 'root=PARTUUID=p1' in body and 'UUID=abc' not in body, body)


def test_noinitrd_unresolvable_uuid():
    root, boot, entries, conf_root, rec, bind = schema_box()
    blkid_stub(bind, {})
    r = run('add', SVER, boot, conf_root, bind)
    body = open(os.path.join(entries, f'{TOKEN}-{SVER}.conf')).read()
    check('unresolvable: exits 0', r.returncode == 0, r.stderr)
    check('unresolvable: warns', 'no single PARTUUID' in r.stderr, r.stderr)
    check('unresolvable: root left as-is, initrd still dropped',
          'root=UUID=abc' in body and 'initrd' not in body, body)


def test_fixup_after_mkconfig():
    root, boot, entries, conf_root, rec, bind = schema_box()
    run('add', SVER, boot, conf_root, bind)
    # 10_linux rewrote the options back to root=UUID=
    write_entry(entries, SVER, initrd=False)
    r = run('fixup', '', boot, conf_root, bind)
    body = open(os.path.join(entries, f'{TOKEN}-{SVER}.conf')).read()
    check('fixup: exits 0', r.returncode == 0, r.stderr)
    check('fixup: PARTUUID restored', 'root=PARTUUID=p1' in body, body)


def test_gate_holds_without_module():
    root, boot, entries, conf_root, rec, bind = schema_box(nvidia=True)
    r = run('add', SVER, boot, conf_root, bind)
    check('gate: default kept on running kernel',
          saved(rec)[-1:] == [f'saved_entry={TOKEN}-{RUNNING}'], saved(rec))
    check('gate: new kernel recorded as held', held(root) == SVER, held(root))
    check('gate: says why', 'no nvidia module' in r.stderr, r.stderr)


def test_gate_passes_with_module():
    root, boot, entries, conf_root, rec, bind = schema_box(nvidia=True, with_module=True)
    run('add', SVER, boot, conf_root, bind)
    check('gate ok: default not touched', saved(rec) == [], saved(rec))
    check('gate ok: nothing held', held(root) is None)


def test_gate_off_without_nvidia():
    root, boot, entries, conf_root, rec, bind = schema_box()
    run('add', SVER, boot, conf_root, bind)
    check('no nvidia: nothing held', held(root) is None and saved(rec) == [], saved(rec))


def test_gate_off_when_not_schema_box():
    root, boot, entries, conf_root, rec, bind = schema_box(nvidia=True)
    with open(os.path.join(root, 'proc-cmdline'), 'w') as f:
        f.write('BOOT_IMAGE=/vmlinuz root=UUID=abc ro rhgb quiet\n')
    run('add', SVER, boot, conf_root, bind)
    check('not opted in: default left to the distro', held(root) is None and saved(rec) == [], saved(rec))


def test_promote_once_module_built():
    root, boot, entries, conf_root, rec, bind = schema_box(nvidia=True)
    run('add', SVER, boot, conf_root, bind)
    open(rec, 'w').close()
    run('promote', '', boot, conf_root, bind)
    check('promote: still held while module missing', held(root) == SVER and saved(rec) == [], saved(rec))
    add_module(root, SVER)
    r = run('promote', '', boot, conf_root, bind)
    check('promote: default advanced', saved(rec)[-1:] == [f'saved_entry={TOKEN}-{SVER}'], saved(rec))
    check('promote: held cleared', held(root) is None)
    check('promote: says so', 'default now' in r.stderr, r.stderr)


def test_promote_marker_box_uses_twin():
    root, boot, entries, conf_root, rec, bind = schema_box(nvidia=True, marker=True)
    run('add', RUNNING, boot, conf_root, bind)
    run('add', SVER, boot, conf_root, bind)
    check('marker gate: held on the running twin, not its stock entry',
          held(root) == SVER and saved(rec)[-1:] == [f'saved_entry=schema-{RUNNING}'], saved(rec))
    add_module(root, SVER)
    open(rec, 'w').close()
    run('fixup', '', boot, conf_root, bind)
    check('marker promote via fixup: twin made default',
          saved(rec)[-1:] == [f'saved_entry=schema-{SVER}'], saved(rec))


def test_remove_clears_held():
    root, boot, entries, conf_root, rec, bind = schema_box(nvidia=True)
    run('add', SVER, boot, conf_root, bind)
    r = run('remove', SVER, boot, conf_root, bind)
    check('remove held: exits 0', r.returncode == 0, r.stderr)
    check('remove held: record cleared', held(root) is None)


def test_marker_gate_never_picks_stock():
    # no twin for the running kernel: its stock entry boots systemd, so it is no fallback
    root, boot, entries, conf_root, rec, bind = schema_box(nvidia=True, marker=True)
    r = run('add', SVER, boot, conf_root, bind)
    check('no twin: stock entry never made default',
          f'saved_entry={TOKEN}-{RUNNING}' not in saved(rec), saved(rec))
    check('no twin: says it could not hold', 'no schema-init entry' in r.stderr, r.stderr)


def test_hold_respects_pin_and_no_default():
    root, boot, entries, conf_root, rec, bind = schema_box(nvidia=True, marker=True)
    run('add', RUNNING, boot, conf_root, bind)
    with open(os.path.join(conf_root, 'boot-default'), 'w') as f:
        f.write(f'schema-{RUNNING}')
    open(rec, 'w').close()
    run('add', SVER, boot, conf_root, bind)
    check('pin: hold does not write the default', saved(rec) == [f'saved_entry=schema-{RUNNING}'], saved(rec))
    check('pin: nothing held', held(root) is None)
    root, boot, entries, conf_root, rec, bind = schema_box(nvidia=True)
    run('add', SVER, boot, conf_root, bind, {'SCHEMA_INIT_NO_DEFAULT': '1'})
    check('no-default knob: hold writes nothing', saved(rec) == [] and held(root) is None, saved(rec))


def test_promote_needs_the_file_without_nvidia_loaded():
    root, boot, entries, conf_root, rec, bind = schema_box(nvidia=True)
    run('add', SVER, boot, conf_root, bind)
    os.rmdir(os.path.join(root, 'sys/module/nvidia'))   # booted a nouveau fallback
    open(rec, 'w').close()
    run('promote', '', boot, conf_root, bind)
    check('no nvidia loaded: held kernel still held', held(root) == SVER and saved(rec) == [], saved(rec))


def test_promote_never_steps_back():
    root, boot, entries, conf_root, rec, bind = schema_box(nvidia=True)
    run('add', SVER, boot, conf_root, bind)
    newer = '7.3.10-cachyos1-schema.fc44.x86_64'
    write_entry(entries, newer)
    add_module(root, newer)
    run('add', newer, boot, conf_root, bind)
    add_module(root, SVER)
    open(rec, 'w').close()
    run('promote', '', boot, conf_root, bind)
    check('superseded: older held kernel not promoted', saved(rec) == [], saved(rec))
    check('superseded: hold dropped', held(root) is None)


def test_remove_does_not_default_to_held():
    root, boot, entries, conf_root, rec, bind = schema_box(nvidia=True, marker=True)
    add_module(root, RUNNING)
    run('add', RUNNING, boot, conf_root, bind)
    old = '6.9.0-cachyos1-schema.fc44.x86_64'
    write_entry(entries, old)
    run('add', old, boot, conf_root, bind)
    run('add', SVER, boot, conf_root, bind)
    check('remove setup: held', held(root) == SVER)
    open(rec, 'w').close()
    run('remove', old, boot, conf_root, bind)
    check('remove: default goes to the ready kernel, not the held one',
          saved(rec)[-1:] == [f'saved_entry=schema-{RUNNING}'], saved(rec))


def test_multidevice_root_left_alone():
    root, boot, entries, conf_root, rec, bind = schema_box()
    stub = os.path.join(bind, 'blkid')
    with open(stub, 'w') as f:
        f.write('#!/bin/sh\necho p1\necho p2\n')
    r = run('add', SVER, boot, conf_root, bind)
    body = open(os.path.join(entries, f'{TOKEN}-{SVER}.conf')).read()
    check('multi-device: root=UUID= kept', 'root=UUID=abc' in body, body)
    check('multi-device: warns', 'no single PARTUUID' in r.stderr, r.stderr)


DRACUT_SHIM = os.path.join(REPO, 'distros/shared/kernel-install/50-dracut.install')


def test_dracut_shim():
    with tempfile.TemporaryDirectory() as d:
        log = os.path.join(d, 'log')
        real = os.path.join(d, 'real')
        with open(real, 'w') as f:
            f.write('#!/bin/sh\necho "$@" >> %s\n' % log)
        os.chmod(real, 0o755)
        shim_copy = os.path.join(d, '50-dracut.install')
        src = open(DRACUT_SHIM).read()
        assert src.count('DRACUT=/usr/lib/kernel/install.d/50-dracut.install') == 1
        open(shim_copy, 'w').write(src.replace('DRACUT=/usr/lib/kernel/install.d/50-dracut.install', 'DRACUT=' + real))

        def shim(*args):
            if os.path.exists(log):
                os.remove(log)
            rc = subprocess.run(['sh', shim_copy, *args]).returncode
            return rc, open(log).read().strip() if os.path.exists(log) else None

        rc, got = shim('add', '7.3.6-1.cachyos1.schema.fc44.x86_64', '/boot/x', '/boot/vmlinuz')
        check('rpm schema kernel: no dracut on add', rc == 0 and got is None, got)
        rc, got = shim('add', '7.2.11-cachyos1-schema.fc44', '/boot/x', '/boot/vmlinuz')
        check('hand-built schema kernel: no dracut on add', rc == 0 and got is None, got)
        rc, got = shim('add', '6.17.1-300.fc44.x86_64', '/boot/x', '/boot/vmlinuz')
        check('stock kernel: dracut gets every arg', rc == 0 and got == 'add 6.17.1-300.fc44.x86_64 /boot/x /boot/vmlinuz', got)
        rc, got = shim('remove', '7.3.6-1.cachyos1.schema.fc44.x86_64', '/boot/x')
        check('schema kernel remove still reaches dracut', rc == 0 and got == 'remove 7.3.6-1.cachyos1.schema.fc44.x86_64 /boot/x', got)
        os.remove(real)
        rc, got = shim('add', '6.17.1-300.fc44.x86_64', '/boot/x', '/boot/vmlinuz')
        check('no dracut installed: stock add succeeds', rc == 0 and got is None, (rc, got))


def posttrans(saved, kernels, with_entry):
    """Run the spec's own %posttrans loop; returns the saved_entry it leaves."""
    root, boot, entries, conf_root, rec, bind = new_tree()
    for k in kernels:
        stock = open(os.path.join(entries, f'{TOKEN}-{VER}.conf')).read().replace(VER, k)
        open(os.path.join(entries, f'{TOKEN}-{k}.conf'), 'w').write(stock)
        os.makedirs(os.path.join(root, 'lib/modules', k))
        open(os.path.join(root, 'lib/modules', k, 'vmlinuz'), 'w').close()
        if k in with_entry:
            open(os.path.join(entries, f'schema-{k}.conf'), 'w').write(stock)
    env_file = os.path.join(root, 'grubenv')
    open(env_file, 'w').write(f'saved_entry={saved}\n' if saved else '')
    with open(os.path.join(bind, 'grub2-editenv'), 'w') as f:
        f.write('#!/bin/sh\ncase "$*" in *" set "*) echo "$3" > ' + env_file + ';; *list*) cat ' + env_file + ';; esac\n')
    spec = open(os.path.join(REPO, 'schema-init.spec')).read()
    block = spec.split('\n%posttrans\n')[1].split('\nfi\n')[0] + '\nfi\n'
    for a, b in (('%{_sysconfdir}/schema-init', conf_root), ('%{_prefix}/lib/kernel/install.d/99-schema-init.install', f'sh {HOOK}'),
                 ('%%', '%'), ('/lib/modules', os.path.join(root, 'lib/modules')), ('/boot/', boot + '/')):
        block = block.replace(a, b)
    env = dict(os.environ, PATH=bind + os.pathsep + os.environ['PATH'], KERNEL_INSTALL_BOOT_ROOT=boot,
               KERNEL_INSTALL_ENTRY_TOKEN=TOKEN, SCHEMA_INIT_CONF_ROOT=conf_root, SCHEMA_INIT_BIN='/usr/bin/schema-init',
               SCHEMA_INIT_SYSFS=os.path.join(root, 'sys'), SCHEMA_INIT_MODULES=os.path.join(root, 'lib/modules'),
               SCHEMA_INIT_PROC_CMDLINE=os.path.join(root, 'proc-cmdline'), SCHEMA_INIT_RUNNING_KERNEL='7.0.1-200.fc44.x86_64',
               SCHEMA_INIT_STATE_DIR=os.path.join(root, 'var/lib/schema-init'))
    r = subprocess.run(['sh', '-c', block], env=env, capture_output=True, text=True)
    made = all(os.path.isfile(os.path.join(entries, f'schema-{k}.conf')) for k in kernels)
    return open(env_file).read().strip(), made and r.returncode == 0, r.stderr


def test_posttrans_keeps_the_default():
    # Fedora 44 -> 45, 2026-12-21: F44 had the higher kernel, and this loop took the default back to it
    old, new = '7.3.10-200.fc44.x86_64', '7.3.9-300.fc45.x86_64'
    got, ok, err = posttrans(f'schema-{new}', [old, new], [old, new])
    check('posttrans: a default on a schema entry stays, whatever its version', got == f'saved_entry=schema-{new}' and ok, got + err)
    got, ok, err = posttrans(f'schema-{new}', [old, new], [new])
    check('posttrans: a missing entry is still made, the default stays', got == f'saved_entry=schema-{new}' and ok, got + err)
    for what, saved in (('none', ''), ('a stock entry', f'{TOKEN}-{new}'), ('a missing entry', 'schema-7.0.0-1.x86_64')):
        got, ok, err = posttrans(saved, [old, new], [])
        check(f'posttrans: default was {what}: the newest schema entry', got == f'saved_entry=schema-{old}' and ok, got + err)


def main():
    print('schema-init kernel-install hook tests\n')
    for fn in (test_add_full, test_no_marker_leaves_default, test_no_default_knob, test_no_extras,
               test_idempotent_add, test_init_path_override, test_no_double_init,
               test_auto_resolve_from_path, test_keeps_booted_init_path, test_remove, test_pin_enforced_over_stock,
               test_pin_broken_falls_back_to_advance, test_marker_whitespace_and_conf_suffix_normalized,
               test_esp_boot_root_falls_back_to_grub_entries,
               test_add_refreshes_older_schema_entries, test_add_leaves_orphan_schema_entry,
               test_remove_ignores_non_kernel_schema_entries,
               test_noinitrd_entry_fixed, test_noinitrd_rpm_uname, test_noinitrd_leaves_initramfs_kernels,
               test_noinitrd_twin_fixed, test_noinitrd_unresolvable_uuid, test_fixup_after_mkconfig,
               test_gate_holds_without_module, test_gate_passes_with_module,
               test_gate_off_without_nvidia, test_gate_off_when_not_schema_box,
               test_promote_once_module_built, test_promote_marker_box_uses_twin,
               test_remove_clears_held, test_marker_gate_never_picks_stock,
               test_hold_respects_pin_and_no_default, test_promote_needs_the_file_without_nvidia_loaded,
               test_promote_never_steps_back, test_remove_does_not_default_to_held,
               test_multidevice_root_left_alone, test_dracut_shim,
               test_posttrans_keeps_the_default):
        print(fn.__name__)
        fn()
        print()
    passed = sum(1 for r in results if r)
    print(f"{passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


if __name__ == '__main__':
    sys.exit(main())
