"""Issue #5993 C 档：scripts/check_metric_collectable.py 正反用例。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_metric_collectable.py"
spec = importlib.util.spec_from_file_location("check_metric_collectable", _SCRIPT)
gate = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(gate)

DIFF = '''diff --git a/src/a.py b/src/a.py
--- a/src/a.py
+++ b/src/a.py
@@
+COUNTER = Counter("grape_new_total", "doc", ["kind"])
'''


CROSS_LINE_DIFF = '''diff --git a/src/a.py b/src/a.py
--- a/src/a.py
+++ b/src/a.py
@@
+LITERAL_COUNTER = Counter("grape_literal_total", "doc", ["kind"])
+FACTORY_COUNTER = Counter(
+    "grape_factory_total", "doc", ["kind"],
+)
'''

CROSS_FILE_DIFF = '''diff --git a/src/a.py b/src/a.py
--- a/src/a.py
+++ b/src/a.py
@@
+FACTORY_COUNTER = Counter(
diff --git a/src/b.py b/src/b.py
--- a/src/b.py
+++ b/src/b.py
@@
+    "not_a_counter_total")
'''

BARE_CROSS_LINE_DIFF = '''diff --git a/src/a.py b/src/a.py
--- a/src/a.py
+++ b/src/a.py
@@
+Counter(
+    "grape_bare_total", "doc", ["kind"],
+)
'''

CROSS_HUNK_DIFF = '''diff --git a/src/a.py b/src/a.py
--- a/src/a.py
+++ b/src/a.py
@@ -1,1 +1,2 @@
+COUNTER = Counter(
@@ -10,1 +11,2 @@
+    "not_a_counter_total")
'''

HUNK_DELETION_GAP_DIFF = '''diff --git a/src/a.py b/src/a.py
--- a/src/a.py
+++ b/src/a.py
@@ -1,2 +1,2 @@
+COUNTER = Counter(
-removed_line = 1
+    "not_a_counter_total")
'''

DELETED_DASHES_DIFF = '''diff --git a/src/a.py b/src/a.py
--- a/src/a.py
+++ b/src/a.py
@@ -1,2 +1,2 @@
--- old comment line
+COUNTER = Counter("grape_after_comment_total", "doc", ["kind"])
'''

QUOTED_PATH_DIFF = '''diff --git "a/src/a b.py" "b/src/a b.py"
--- "a/src/a b.py"
+++ "b/src/a b.py"
@@
+COUNTER = Counter("grape_quoted_total", "doc", ["kind"])
'''


def _init_repo(tmp_path):
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "tester"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=tmp_path, check=True)


def _commit(tmp_path, files, message):
    import subprocess

    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=tmp_path, check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path,
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def test_new_counter_detected_from_diff_added_lines():
    assert gate.new_counter_names(DIFF) == ["grape_new_total"]


def test_cross_line_counter_definition_detected():
    assert gate.new_counter_names(CROSS_LINE_DIFF) == [
        "grape_factory_total", "grape_literal_total"]


def test_bare_cross_line_counter_definition_detected():
    assert gate.new_counter_names(BARE_CROSS_LINE_DIFF) == ["grape_bare_total"]


def test_cross_line_match_does_not_span_files():
    assert gate.new_counter_names(CROSS_FILE_DIFF) == []


def test_cross_line_match_does_not_span_hunks():
    assert gate.new_counter_names(CROSS_HUNK_DIFF) == []


def test_cross_line_match_does_not_span_deleted_line():
    assert gate.new_counter_names(HUNK_DELETION_GAP_DIFF) == []


def test_deleted_line_starting_with_dashes_keeps_current_file():
    assert gate.new_counter_names(DELETED_DASHES_DIFF) == ["grape_after_comment_total"]


def test_quoted_file_path_is_recognized():
    assert gate.new_counter_names(QUOTED_PATH_DIFF) == ["grape_quoted_total"]


def test_counter_referenced_in_collect_function_is_collectable():
    src = 'def collect_metrics():\n    COUNTER.inc()\n'
    assert gate.is_collectable("grape_new_total", [src]) is False
    src2 = 'def collect_metrics():\n    grape_new_total.inc()\n'
    assert gate.is_collectable("grape_new_total", [src2]) is True


def test_collect_helper_with_suffix_is_accepted():
    src = 'async def collect_business_sampler():\n    return "grape_new_total"\n'
    assert gate.is_collectable("grape_new_total", [src]) is True


def test_missing_sample_is_reported(tmp_path):
    (tmp_path / "m.py").write_text('COUNTER = Counter("grape_new_total")\n', encoding="utf-8")
    assert gate.check_names(["grape_new_total"], tmp_path) == ["grape_new_total"]


def test_warn_mode_does_not_fail(monkeypatch):
    monkeypatch.setattr(gate, "collect",
                        lambda base, head, root: {"new_counters": ["x"], "missing": ["x"]})
    assert gate.main(["--warn"]) == 0
    assert gate.main([]) == 1


def test_cross_line_counter_main_fails_without_sample_then_passes(tmp_path, monkeypatch, capsys):
    _init_repo(tmp_path)
    base = _commit(
        tmp_path,
        {"src/app.py": "def collect_metrics():\n    return 0\n"},
        "base",
    )
    _commit(
        tmp_path,
        {"src/app.py": "FACTORY = Counter(\n    \"grape_e2e_total\",\n)\n\ndef collect_metrics():\n    return 0\n"},
        "add cross-line counter",
    )
    monkeypatch.chdir(tmp_path)
    assert gate.main(["--base", base, "--root", "src"]) == 1
    err = capsys.readouterr().err
    assert "FAIL" in err and "grape_e2e_total" in err
    _commit(
        tmp_path,
        {"src/app.py": "FACTORY = Counter(\n    \"grape_e2e_total\",\n)\n\ndef collect_metrics():\n    return grape_e2e_total\n"},
        "add collect sample",
    )
    assert gate.main(["--base", base, "--root", "src"]) == 0
    out = capsys.readouterr().out
    assert "OK" in out and "grape_e2e_total" not in out
