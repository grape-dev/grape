from __future__ import annotations

import importlib.util
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "check_read_path_lock.py"


def _load(monkeypatch, src_dir, baseline_path):
    spec = importlib.util.spec_from_file_location("check_read_path_lock", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "REPO", src_dir.parent)
    monkeypatch.setattr(mod, "SRC", src_dir)
    monkeypatch.setattr(mod, "BASELINE", baseline_path)
    return mod


def _write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def test_new_pure_read_lock_fails_and_baseline_ratchets(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _write(src, "a.py", '''
def read_only(c):
    with db_lock:
        c.execute("SELECT 1 FROM events")
        return c.fetchall()

def write_path(c):
    with db_lock:
        c.execute("SELECT 1 FROM events WHERE seq=?", (1,))
        c.execute("UPDATE events SET status='x' WHERE seq=?", (1,))
''')
    baseline = tmp_path / "baseline.json"
    mod = _load(monkeypatch, src, baseline)
    assert mod.main([]) == 1, "new pure-read db_lock must fail"
    assert mod.main(["--update-baseline"]) == 0
    data = json.loads(baseline.read_text())
    assert list(data["items"]) == ["src/a.py::read_only"]
    assert mod.main([]) == 0, "registered baseline passes; write path not flagged"


def test_docstring_sql_words_do_not_mark_function_as_write(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _write(src, "d.py", '''
def stale_read(c):
    """Legacy note: UPDATE events SET status='x' WHERE seq=?"""
    with db_lock:
        c.execute("SELECT 1 FROM events")
        return c.fetchall()
''')
    mod = _load(monkeypatch, src, tmp_path / "baseline.json")
    assert mod.main([]) == 1


def test_duplicate_column_probe_in_same_function_fails(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _write(src, "b.py", '''
def bad(c):
    if _events_column_exists(c, "failure_info"):
        pass
    return _events_column_exists(c, "failure_info")
''')
    mod = _load(monkeypatch, src, tmp_path / "baseline.json")
    assert mod.main([]) == 1


def test_initial_repo_gate_passes():
    spec = importlib.util.spec_from_file_location("check_read_path_lock_repo", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.main([]) == 0


def test_dotted_permission_string_is_not_treated_as_write_sql(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    _write(src, "c.py", '''
def read_only(c, user):
    check_repo_write_access(user, "repo", "repo.issue.update")
    with db_lock:
        c.execute("SELECT 1 FROM issue")
        return c.fetchone()
''')
    mod = _load(monkeypatch, src, tmp_path / "baseline.json")
    assert mod.main([]) == 1
