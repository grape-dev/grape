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


def test_new_counter_detected_from_diff_added_lines():
    assert gate.new_counter_names(DIFF) == ["grape_new_total"]


def test_cross_line_counter_definition_detected():
    assert gate.new_counter_names(CROSS_LINE_DIFF) == [
        "grape_factory_total", "grape_literal_total"]


def test_cross_line_match_does_not_span_files():
    assert gate.new_counter_names(CROSS_FILE_DIFF) == []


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
