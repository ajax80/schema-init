import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
from unittest.mock import patch

source = Path(__file__).resolve().parents[1] / "distros/fedora-installer/migrate/schema-migrate.py"


def check(name, ok):
    assert ok, name
    print("ok", name)


def load(root):
    os.environ["MIGRATE_ROOT"] = str(root)
    spec = importlib.util.spec_from_file_location("migrate", source)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    m = load(root)
    comm = root / "1/comm"
    comm.parent.mkdir()
    os.environ.pop("SCHEMA_IMAGE_BUILD", None)
    check("requires opt-in", not m.image_context(root))
    os.environ["SCHEMA_IMAGE_BUILD"] = "1"
    check("missing comm", m.image_context(root))
    for name in ("systemd", "schema-init", "init", "bash"):
        comm.write_text(name + "\n")
        check(name, m.image_context(root) == (name == "bash"))
