import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

from src.kernel.worker_package import MANIFEST, legacy_entry_members


def test_worker_package_injects_src_lock_alias_shim():
    members = dict(legacy_entry_members())
    assert "src/lock.py" in members, sorted(members)
    assert Path(members["src/lock.py"]).is_file()
    assert "src/lock.py" not in MANIFEST


def test_src_lock_alias_importable_without_package_alias_finder(tmp_path):
    repo = tmp_path / "tree"
    pkg = repo / "src"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "kernel").mkdir()
    (pkg / "kernel" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "kernel" / "lock.py").write_text(
        "SENTINEL = object()\n\n\ndef acquire_lock(*args, **kwargs):\n    return True\n",
        encoding="utf-8",
    )
    shim = dict(legacy_entry_members())["src/lock.py"]
    shutil.copyfile(shim, pkg / "lock.py")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo)
    code = (
        "from src import lock\n"
        "import src.kernel.lock as canonical\n"
        "assert lock is canonical\n"
        "assert lock.SENTINEL is canonical.SENTINEL\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_src_lock_alias_import_resolves_to_canonical_module():
    from src import lock
    canonical = importlib.import_module("src.kernel.lock")
    assert lock is canonical
