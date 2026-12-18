patch_config_sh() {
    python3 - "$1" "$(dirname "${BASH_SOURCE[0]}")/image-hook.sh" <<'PY'
from pathlib import Path
import sys

path, hook = map(Path, sys.argv[1:])
text = path.read_text()
if text.splitlines().count("exit 0") != 1 or not text.rstrip().endswith("\nexit 0") or "SCHEMA_IMAGE_BUILD" in text:
    sys.exit("unexpected kiwi config.sh exit or existing image hook")
path.write_text(text.rsplit("exit 0", 1)[0] + hook.read_text() + "exit 0\n")
PY
}

patch_grub_template() {
    python3 - "$1" <<'PY'
from pathlib import Path
import re
import sys

path = Path(sys.argv[1])
text = path.read_text()
default = 'set default="1"'
if text.splitlines().count(default) != 1 or "init=" in text:
    sys.exit("unexpected grub default or existing init argument")
text = text.replace(default, 'set default="0"')
for title in ("Start ${title}", "Test this media & start ${title}", "Start ${title} in basic graphics mode"):
    anchor = 'menuentry "' + title + '"'
    entries = re.findall(r'^[ \t]*' + re.escape(anchor) + r'[^\n]*\{\n.*?^[ \t]*\}', text, re.M | re.S)
    if len(entries) != 1:
        sys.exit("unexpected grub entry " + title)
    entry, = entries
    patched, count = re.subn(r'^[ \t]*linux [^\n]*\$\{boot_options\}[^\n]*$', r'\g<0> init=/usr/bin/schema-init', entry, flags=re.M)
    if count != 1:
        sys.exit("unexpected linux command in " + title)
    patched = patched.replace(anchor, anchor.replace("${title}", "Fedora KDE with schema-init"))
    if title == "Start ${title}":
        patched += "\n" + entry.replace(anchor, 'menuentry "Start Fedora KDE (stock systemd)"')
    text = text.replace(entry, patched)
path.write_text(text)
PY
}
