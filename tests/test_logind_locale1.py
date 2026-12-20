#!/usr/bin/env python3
"""locale1 backing-store tests for schema-logind.

Exercises the /etc/locale.conf, /etc/vconsole.conf and
/etc/X11/xorg.conf.d/00-keyboard.conf read/write helpers that back the
org.freedesktop.locale1 interface — no bus, no live state. SCHEMA_LOGIND_ETC
points the module's backing files at a temp tree before import.

  ./tests/test_logind_locale1.py        exit 0 all pass, 1 any fail
"""
import os
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ETC = tempfile.mkdtemp(prefix='schema-logind-locale-')
os.environ['SCHEMA_LOGIND_ETC'] = ETC

sys.path.insert(0, os.path.join(REPO, 'scripts'))
import importlib.util
spec = importlib.util.spec_from_file_location(
    'schema_logind', os.path.join(REPO, 'scripts', 'schema-logind.py'))
L = importlib.util.module_from_spec(spec)
spec.loader.exec_module(L)

results = []


def check(name, ok, detail=''):
    results.append(ok)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ''))
    return ok


def read(path):
    with open(path) as f:
        return f.read()


def test_locale_empty_when_absent():
    for f in (L.LOCALE_CONF,):
        if os.path.exists(f):
            os.remove(f)
    check('locale: empty list when no file', L.get_locale() == [])


def test_locale_roundtrip():
    L.set_locale(['LANG=en_US.UTF-8', 'LC_TIME=en_GB.UTF-8'])
    got = L.get_locale()
    check('locale: LANG round-trips', 'LANG=en_US.UTF-8' in got, str(got))
    check('locale: LC_TIME round-trips', 'LC_TIME=en_GB.UTF-8' in got, str(got))
    body = read(L.LOCALE_CONF)
    check('locale: file has LANG line', 'LANG=en_US.UTF-8' in body, body)


def test_locale_replaces_not_appends():
    L.set_locale(['LANG=de_DE.UTF-8'])
    got = L.get_locale()
    check('locale: replaced clean (only LANG now)', got == ['LANG=de_DE.UTF-8'], str(got))


def test_locale_rejects_bad_key():
    try:
        L.set_locale(['NOTALOCALE=x'])
        check('locale: rejects unknown var', False, 'no exception raised')
    except Exception:
        check('locale: rejects unknown var', True)


def test_locale_rejects_malformed():
    try:
        L.set_locale(['LANG'])
        check('locale: rejects missing =', False, 'no exception raised')
    except Exception:
        check('locale: rejects missing =', True)


def test_vconsole_roundtrip():
    L.set_vconsole('us', 'grp:alt_shift_toggle')
    check('vconsole: keymap round-trips', L.get_vconsole()[0] == 'us')
    check('vconsole: toggle round-trips', L.get_vconsole()[1] == 'grp:alt_shift_toggle')
    body = read(L.VCONSOLE_CONF)
    check('vconsole: KEYMAP written', 'KEYMAP=us' in body, body)


def test_vconsole_empty_when_absent():
    if os.path.exists(L.VCONSOLE_CONF):
        os.remove(L.VCONSOLE_CONF)
    check('vconsole: empty when no file', L.get_vconsole() == ('', ''))


def test_x11_roundtrip_creates_dir():
    L.set_x11_keyboard('us', 'pc105', 'dvorak', 'ctrl:nocaps')
    lay, model, variant, opts = L.get_x11_keyboard()
    check('x11: layout round-trips', lay == 'us', lay)
    check('x11: model round-trips', model == 'pc105', model)
    check('x11: variant round-trips', variant == 'dvorak', variant)
    check('x11: options round-trip', opts == 'ctrl:nocaps', opts)
    check('x11: keyboard conf created under X11 dir',
          os.path.isfile(L.X11_KEYMAP_CONF), L.X11_KEYMAP_CONF)
    body = read(L.X11_KEYMAP_CONF)
    check('x11: uses InputClass evdev stanza',
          'MatchIsKeyboard' in body and 'XkbLayout' in body, body)


def test_x11_empty_when_absent():
    if os.path.exists(L.X11_KEYMAP_CONF):
        os.remove(L.X11_KEYMAP_CONF)
    check('x11: empty tuple when no file', L.get_x11_keyboard() == ('', '', '', ''))


# a kbd-model-map and an xkb keymap dir like Fedora's
def _kbd(tmp):
    L.KBD_MODEL_MAP = os.path.join(tmp, 'kbd-model-map')
    L.KEYMAP_DIRS = (os.path.join(tmp, 'absent'), os.path.join(tmp, 'keymaps'))
    os.makedirs(os.path.join(tmp, 'keymaps', 'xkb'), exist_ok=True)
    for n in ('cz', 'cz-qwerty', 'us-colemak'):
        open(os.path.join(tmp, 'keymaps', 'xkb', n + '.map.gz'), 'w').close()
    with open(L.KBD_MODEL_MAP, 'w') as f:
        f.write('# comment\n\n'
                'uk\tgb\tpc105\t-\tterminate:ctrl_alt_bksp\n'
                'us\tus\tpc105+inet\t-\tterminate:ctrl_alt_bksp\n'
                'dvorak\tus\tpc105\tdvorak\tterminate:ctrl_alt_bksp\n'
                'ua-utf\tua,us\tpc105\t-\tgrp:shifts_toggle\n'
                'sg\tch\tpc105\tde_nodeadkeys\t-\n'
                'short\trow\n')


def _reset(vconsole=None):
    for f in (L.VCONSOLE_CONF, L.X11_KEYMAP_CONF):
        if os.path.exists(f):
            os.remove(f)
    if vconsole is not None:
        with open(L.VCONSOLE_CONF, 'w') as f:
            f.write(vconsole)


def test_convert_vconsole_to_x11():
    _kbd(tempfile.mkdtemp())
    _reset()
    L.set_vconsole('us', '', convert=True)
    check('convert: us gives a layout (the F44 installer waits for one)',
          L.get_x11_keyboard() == ('us', 'pc105+inet', '', 'terminate:ctrl_alt_bksp'), str(L.get_x11_keyboard()))
    L.set_vconsole('dvorak', '', convert=True)
    check('convert: the variant comes along', L.get_x11_keyboard()[0::2] == ('us', 'dvorak'), str(L.get_x11_keyboard()))
    L.set_vconsole('us-colemak', '', convert=True)
    check('convert: a keymap only the xkb dir has', L.get_x11_keyboard()[0::2] == ('us', 'colemak'), str(L.get_x11_keyboard()))
    L.set_vconsole('dvorak', '', convert=True)
    L.set_vconsole('no-such-map', '', convert=True)
    check('convert: an unknown keymap leaves the layout', L.get_x11_keyboard()[0::2] == ('us', 'dvorak'))
    check('convert: and is itself still set', L.get_vconsole()[0] == 'no-such-map')
    L.set_vconsole('uk', '')
    check('convert: not asked for, not done', L.get_x11_keyboard()[0::2] == ('us', 'dvorak'))
    L.set_vconsole('', '', convert=True)
    check('convert: no keymap clears the layout', L.get_x11_keyboard() == ('', '', '', ''), str(L.get_x11_keyboard()))


def test_convert_x11_to_vconsole():
    _kbd(tempfile.mkdtemp())
    _reset('KEYMAP=us\nFONT=eurlatgr\n')

    def to(want, *x11):
        L.set_x11_keyboard(*x11, convert=True)
        check('convert: %s -> %s' % (','.join(x11), want), L.get_vconsole()[0] == want, L.get_vconsole()[0])
    to('cz-qwerty', 'cz', 'pc105', 'qwerty', '')
    to('cz', 'cz', 'pc105', '', '')
    to('uk', 'gb', 'pc105', '', '')
    to('dvorak', 'us', 'pc105', 'dvorak', '')
    to('ua-utf', 'ua', 'pc105', '', '')
    to('cz', 'cz', 'pc105', 'no-map-for-this', '')
    to('sg', 'ch', 'pc105', '', '')
    to('us-colemak', 'us,ru', 'pc105', 'colemak,', '')
    to('us', 'us,ru', 'pc105', ',phonetic', '')
    to('us', 'zz', 'pc105', '', '')
    check('convert: the font line survives', 'FONT=eurlatgr' in read(L.VCONSOLE_CONF))
    L.set_x11_keyboard('gb', 'pc105', '', '')
    check('convert: not asked for, keymap kept', L.get_vconsole()[0] == 'us')
    L.set_x11_keyboard('../../x', '', '', '', convert=True)
    check('convert: a path in the layout finds nothing', L.get_vconsole()[0] == 'us')
    L.KBD_MODEL_MAP = '/nonexistent'
    L.set_x11_keyboard('gb', '', '', '', convert=True)
    check('convert: no map file, no error', L.get_vconsole()[0] == 'us')


def test_x11_from_vconsole_conf():
    _reset('KEYMAP=de\nXKBLAYOUT=de\nXKBMODEL=pc105\nXKBVARIANT=nodeadkeys\nXKBOPTIONS=a:b\n')
    check('x11: read from vconsole.conf when xorg has no layout',
          L.get_x11_keyboard() == ('de', 'pc105', 'nodeadkeys', 'a:b'), str(L.get_x11_keyboard()))
    L.set_x11_keyboard('us', 'pc105', '', '')
    body = read(L.VCONSOLE_CONF)
    check('x11: a set leaves no stale copy there', 'XKBLAYOUT=us' in body and 'nodeadkeys' not in body
          and 'KEYMAP=de' in body, body)
    L.set_x11_keyboard('', 'pc105', '', '')
    check('x11: cleared in both', L.get_x11_keyboard()[0] == '', str(L.get_x11_keyboard()))
    _reset('KEYMAP=de\n')
    L.set_x11_keyboard('us', '', '', '')
    check('x11: vconsole.conf without XKB lines is left alone', read(L.VCONSOLE_CONF) == 'KEYMAP=de\n')


def test_shell_characters_refused():
    _reset('KEYMAP=us\nXKBLAYOUT=us\nFONT="a $(b)"\n')
    before = read(L.VCONSOLE_CONF)
    for bad in ('us$(id)', 'us;id', '`id`', 'us\nX=1', 'a b', "a'b", 'a"b'):
        for fn, args in ((L.set_vconsole, (bad, '')), (L.set_vconsole, ('us', bad)),
                         (L.set_x11_keyboard, (bad, '', '', '')), (L.set_x11_keyboard, ('us', '', '', bad))):
            try:
                fn(*args)
                check('refused: %r' % bad, False, fn.__name__)
            except ValueError:
                pass
    for bad in ('/home/u/x.map', '../x', '.x', '-u'):
        for args in ((bad, ''), ('us', bad)):
            try:
                L.set_vconsole(*args)
                check('refused: keymap %r' % bad, False)
            except ValueError:
                pass
    check('refused: nothing written', read(L.VCONSOLE_CONF) == before and not os.path.exists(L.X11_KEYMAP_CONF))
    L.set_vconsole('uk', '')
    check('an existing value stays quoted', "FONT='a $(b)'" in read(L.VCONSOLE_CONF), read(L.VCONSOLE_CONF))
    L.set_x11_keyboard('us,ru', 'pc105+inet', ',phonetic_mac', 'grp:alt_shift_toggle,terminate:ctrl_alt_bksp')
    check('real values pass', L.get_x11_keyboard()[3] == 'grp:alt_shift_toggle,terminate:ctrl_alt_bksp')


def test_change_signal():
    _kbd(tempfile.mkdtemp())
    _reset('KEYMAP=us\n')
    L.set_x11_keyboard('us', 'pc105', '', '')
    sent = []

    class Loc(L.Locale1):
        def PropertiesChanged(self, interface, changed, invalidated):
            sent.append((interface, {str(k): v for k, v in changed.items()}))
    loc = Loc.__new__(Loc)
    loc._change(L.set_x11_keyboard, 'gb', 'pc105', '', '')
    check('signal: a layout change sends the whole X11 group',
          len(sent) == 1 and sent[0][0] == 'org.freedesktop.locale1' and sent[0][1].get('X11Layout') == 'gb'
          and set(sent[0][1]) == {'X11Layout', 'X11Model', 'X11Variant', 'X11Options'}, str(sent))
    loc._change(L.set_x11_keyboard, 'gb', 'pc105', '', '')
    check('signal: nothing changed, nothing sent', len(sent) == 1, str(sent))
    loc._change(L.set_vconsole, 'dvorak', '', True)
    check('signal: a conversion sends both groups', {'VConsoleKeymap', 'X11Layout'} <= set(sent[-1][1]), str(sent[-1]))
    loc._change(L.set_locale, ['LANG=nl_NL.UTF-8'])
    check('signal: locale', list(sent[-1][1]) == ['Locale'], str(sent[-1]))
    n = len(sent)
    try:
        loc._change(L.set_vconsole, 'a;b', '')
        check('signal: a refused value is a D-Bus error', False)
    except L.dbus.exceptions.DBusException:
        check('signal: a refused value is a D-Bus error, no signal', len(sent) == n)

    def half(*_):
        L.set_vconsole('de', '')
        raise OSError('disk full')
    try:
        loc._change(half)
        check('signal: a half-done change is an error', False)
    except L.dbus.exceptions.DBusException:
        check('signal: a half-done change announces what it wrote',
              len(sent) == n + 1 and sent[-1][1].get('VConsoleKeymap') == 'de', str(sent[n:]))
    with open(L.X11_KEYMAP_CONF, 'wb') as f:
        f.write(b'# caf\xe9\n')
    loc._change(L.set_locale, ['LANG=en_GB.UTF-8'])
    check('signal: an unreadable keyboard file does not stop a locale change', list(sent[-1][1]) == ['Locale'], str(sent[-1]))
    loc._change(L.set_x11_keyboard, 'fr', 'pc105', '', '')
    check('signal: nor the change that replaces it', sent[-1][1].get('X11Layout') == 'fr', str(sent[-1]))


def main():
    print('schema-logind locale1 backing-store tests\n')
    for fn in (test_locale_empty_when_absent, test_locale_roundtrip,
               test_locale_replaces_not_appends, test_locale_rejects_bad_key,
               test_locale_rejects_malformed, test_vconsole_roundtrip,
               test_vconsole_empty_when_absent, test_x11_roundtrip_creates_dir,
               test_x11_empty_when_absent, test_convert_vconsole_to_x11,
               test_convert_x11_to_vconsole, test_x11_from_vconsole_conf,
               test_shell_characters_refused, test_change_signal):
        print(fn.__name__)
        fn()
        print()
    passed = sum(1 for r in results if r)
    print(f"{passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


if __name__ == '__main__':
    sys.exit(main())
