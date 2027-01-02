from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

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


def test_new_counter_detected_from_diff_added_lines():
    assert gate.new_counter_names(DIFF) == ["grape_new_total"]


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
    assert gate.main(["--base", "origin/dev", "--warn"]) == 0
    assert gate.main(["--base", "origin/dev"]) == 1


# --- diff 文件头识别（合并时被整段删掉的两个 helper 的回归面） -----------------


def test_header_path_strips_repo_prefix():
    assert gate._header_path("+++ b/src/a.py", "+++ ", "b/") == "src/a.py"
    assert gate._header_path("--- a/src/a.py", "--- ", "a/") == "src/a.py"


def test_header_path_dev_null_returns_empty_string():
    # 空串而不是 None：文件头合法但指向 /dev/null，调用方要据此把当前文件置空。
    assert gate._header_path("+++ /dev/null", "+++ ", "b/") == ""
    assert gate._header_path("--- /dev/null", "--- ", "a/") == ""


def test_header_path_foreign_prefix_is_none():
    # `--- a.txt` 以 "--- " 开头但不是仓库内路径：返回 None，调用方不得据此重置。
    assert gate._header_path("--- a.txt", "--- ", "a/") is None
    assert gate._header_path("+++ b/x.py", "--- ", "a/") is None


def test_header_path_unquotes_git_escaped_path():
    # git 对含非 ASCII 的路径会加引号并把字节写成八进制：src/中.py
    assert gate._header_path('+++ "b/src/\\344\\270\\255.py"', "+++ ", "b/") == "src/中.py"


def test_deleted_file_adds_no_blocks():
    diff = '''diff --git a/src/gone.py b/src/gone.py
--- a/src/gone.py
+++ /dev/null
@@
-X = Counter("grape_gone_total")
'''
    assert gate.added_lines(diff) == []
    assert gate.new_counter_names(diff) == []


def test_multiline_counter_within_one_hunk_is_detected():
    diff = '''diff --git a/src/a.py b/src/a.py
--- a/src/a.py
+++ b/src/a.py
@@ -1,0 +2,2 @@
+NEW = Counter(
+    "grape_multiline_total", "doc")
'''
    assert gate.new_counter_names(diff) == ["grape_multiline_total"]


def test_lines_from_different_hunks_are_not_joined():
    diff = '''diff --git a/src/a.py b/src/a.py
--- a/src/a.py
+++ b/src/a.py
@@ -1,0 +2,1 @@
+X = Counter(
@@ -9,0 +20,1 @@
+    "grape_split_hunk_total", "doc")
'''
    assert gate.new_counter_names(diff) == []


def test_lines_from_different_files_are_not_joined():
    diff = '''diff --git a/src/a.py b/src/a.py
--- a/src/a.py
+++ b/src/a.py
@@
+X = Counter(
diff --git a/src/b.py b/src/b.py
--- a/src/b.py
+++ b/src/b.py
@@
+    "grape_split_file_total", "doc")
'''
    assert gate.new_counter_names(diff) == []


def test_content_line_looking_like_a_header_is_not_a_header():
    # 删除行内容以 "-- " 开头时整行是 "--- ..."，不能被当成文件头把当前文件清掉。
    diff = '''diff --git a/src/a.py b/src/a.py
--- a/src/a.py
+++ b/src/a.py
@@
--- 这行只是被删掉的注释，不是文件头
+NEW = Counter("grape_after_fake_header_total")
'''
    assert gate.new_counter_names(diff) == ["grape_after_fake_header_total"]


# --- 无基线 / 算不出 diff 时的判决 ------------------------------------------


def test_no_base_is_explicit_skip_not_silent_pass(monkeypatch, capsys):
    monkeypatch.setattr(gate, "_default_base", lambda: "")
    assert gate.main([]) == 0
    err = capsys.readouterr().err
    assert "SKIP" in err and "基线" in err


def test_diff_failure_fails_closed_even_in_warn_mode(monkeypatch):
    # --warn 只降级「判定结果」，不掩盖门禁自身失效：有基线却算不出 diff 一律非 0。
    monkeypatch.setattr(gate, "_default_base", lambda: "origin/dev")

    def _boom(base, head, root):
        raise RuntimeError("git diff 失败")

    monkeypatch.setattr(gate, "collect", _boom)
    assert gate.main(["--warn"]) == 1
    assert gate.main([]) == 1


def test_collect_raises_without_base():
    with pytest.raises(RuntimeError):
        gate.collect("")
