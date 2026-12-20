#!/usr/bin/env python3
"""hostname1/timedate1/locale1 list their properties in Introspect.

dasbus (Anaconda) builds proxies from the introspection XML: a property served
by Get but missing from the XML is "DBus object has no attribute 'Hostname'",
which killed the F45 live installer's storage step under schema-init.
"""
import os
import sys
import tempfile
import xml.etree.ElementTree as ET

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ['SCHEMA_LOGIND_ETC'] = tempfile.mkdtemp(prefix='schema-logind-intro-')
import importlib.util
spec = importlib.util.spec_from_file_location(
    'schema_logind', os.path.join(REPO, 'scripts', 'schema-logind.py'))
L = importlib.util.module_from_spec(spec)
spec.loader.exec_module(L)

results = []


def check(name, ok, detail=''):
    results.append(ok)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail and not ok else ''))


class Conn:
    def list_exported_child_objects(self, path):
        return []


for cls, path, iface in ((L.Hostname1, '/org/freedesktop/hostname1', 'org.freedesktop.hostname1'),
                         (L.Timedate1, '/org/freedesktop/timedate1', 'org.freedesktop.timedate1'),
                         (L.Locale1, '/org/freedesktop/locale1', 'org.freedesktop.locale1')):
    obj = cls.__new__(cls)
    xml = obj.Introspect(path, Conn())
    root = ET.fromstring(xml)
    node = [i for i in root.findall('interface') if i.get('name') == iface]
    got = {p.get('name'): p.get('type') for n in node for p in n.findall('property')}
    want = obj.GetAll(iface)
    check(iface + ': one interface element', len(node) == 1, xml)
    check(iface + ': every GetAll property listed', set(got) == set(want), (sorted(got), sorted(want)))
    check(iface + ': types match the values', all(got[k] == L._dbus_sig(v) for k, v in want.items() if k in got), got)
    check(iface + ': methods still listed', bool(node and node[0].findall('method')) or iface == 'org.freedesktop.timedate1'
          or not [m for m in dir(cls) if m.startswith('Set')], xml)

# a stray byte in a hand-edited file: Anaconda must still get a proxy, and can replace it
for path, text in ((L.VCONSOLE_CONF, b'# caf\xe9\nKEYMAP=de\n'), (L.LOCALE_CONF, b'# caf\xe9\nLANG=C\n'), (L.X11_KEYMAP_CONF, b'# caf\xe9\n')):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(text)
loc = L.Locale1.__new__(L.Locale1)
check('locale1 introspects with undecodable files', 'VConsoleKeymap' in loc.Introspect('/org/freedesktop/locale1', Conn()))
check('and still reads what it can', loc.GetAll('org.freedesktop.locale1')['VConsoleKeymap'] == 'de')

# what a bus caller reaches: dbus-python dispatches through its metaclass
# table, so a plain mixin's Introspect is invisible to D-Bus even though a
# direct Python call finds it
import dbus, dbus.service
for cls in (L.Hostname1, L.Timedate1, L.Locale1):
    fn, _ = dbus.service._method_lookup(cls.__new__(cls), 'Introspect', dbus.INTROSPECTABLE_IFACE)
    check(cls.__name__ + ': bus dispatch reaches the property-listing Introspect',
          fn is L.PropsIntrospect.__dict__['Introspect'], fn)
check('hostname1 has Hostname', 'Hostname' in L.Hostname1.__new__(L.Hostname1).GetAll('org.freedesktop.hostname1'))
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
