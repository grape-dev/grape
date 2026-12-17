"""Issue #5177：`scripts/run_runtime_tests.py` 的失败分类口径。

替身只替换「跑 pytest」这一步（写出 junit xml），分类、退出码与摘要行都走脚本真实实现：
已知失败不判红、新增失败判红、清单滞留判红、收集期错误判红（空清单下同样判红）、
空清单只跳过新增/滞留判定。
"""
from __future__ import annotations

import importlib.util
import json
import os

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_SCRIPT = os.path.join(_REPO, "scripts", "run_runtime_tests.py")

_spec = importlib.util.spec_from_file_location("run_runtime_tests_under_test", _SCRIPT)
assert _spec is not None and _spec.loader is not None
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)


def _case(classname: str, name: str, outcome: str = "pass") -> str:
    if outcome == "failure":
        return f'<testcase classname="{classname}" name="{name}"><failure message="boom"/></testcase>'
    if outcome == "error":
        return f'<testcase classname="{classname}" name="{name}"><error message="import"/></testcase>'
    if outcome == "skipped":
        return f'<testcase classname="{classname}" name="{name}"><skipped/></testcase>'
    return f'<testcase classname="{classname}" name="{name}"/>'


def _fake_pytest(cases: list[str]):
    def _run(paths, extra, xml_path):
        xml_path.write_text(
            "<testsuites><testsuite>" + "".join(cases) + "</testsuite></testsuites>",
            encoding="utf-8")
        return 1
    return _run


def _quarantine(tmp_path, nodeids: list[str]):
    path = tmp_path / "quarantine.json"
    path.write_text(json.dumps({
        "schema_version": 1, "generated_at": "", "note": "",
        "tests": [{"nodeid": n, "reason": "既有失败", "tracking_issue": "5177",
                   "added_at": "2026-12-01"} for n in nodeids],
    }, ensure_ascii=False), encoding="utf-8")
    return path


CORRUPT = "{ 不是 JSON"
CORRUPT_NON_OBJECT = "[]"


def _main(monkeypatch, argv: list[str]) -> int:
    monkeypatch.setattr(runner.sys, "argv", ["run_runtime_tests.py", *argv])
    return runner.main()


class TestParseJunit:
    def test_splits_failures_collection_errors_and_passed(self, tmp_path):
        xml = tmp_path / "j.xml"
        xml.write_text(
            "<testsuites><testsuite>" + _case("tests.runtime.test_a", "test_ok", "skipped")
            + _case("tests.runtime.test_a", "test_bad", "failure")
            + _case("", "tests/runtime/test_c.py", "error")
            + _case("tests.runtime.test_a", "test_pass") + "</testsuite></testsuites>",
            encoding="utf-8")
        failed, observed, errors, passed = runner._parse_junit(xml)
        assert failed == {"tests.runtime.test_a::test_bad"}
        assert observed == {"tests.runtime.test_a::test_ok", "tests.runtime.test_a::test_bad",
                            "tests.runtime.test_a::test_pass"}
        assert errors == ["tests/runtime/test_c.py"]
        assert passed == 1


class TestMain:
    def test_known_failure_passes(self, monkeypatch, tmp_path):
        monkeypatch.setattr(runner, "_run_pytest", _fake_pytest(
            [_case("tests.runtime.test_a", "test_bad", "failure")]))
        manifest = _quarantine(tmp_path, ["tests.runtime.test_a::test_bad"])
        rc = _main(monkeypatch, ["--quarantine", str(manifest), "tests/runtime"])
        assert rc == 0

    def test_new_failure_fails(self, monkeypatch, tmp_path):
        monkeypatch.setattr(runner, "_run_pytest", _fake_pytest(
            [_case("tests.runtime.test_a", "test_new", "failure")]))
        manifest = _quarantine(tmp_path, ["tests.runtime.test_a::test_bad"])
        rc = _main(monkeypatch, ["--quarantine", str(manifest), "tests/runtime"])
        assert rc == 1

    def test_stale_quarantine_entry_fails(self, monkeypatch, tmp_path):
        """清单里的条目本次通过 = 已修复项滞留，必须报「需收紧」而不是静默放行。"""
        monkeypatch.setattr(runner, "_run_pytest", _fake_pytest(
            [_case("tests.runtime.test_a", "test_bad")]))
        manifest = _quarantine(tmp_path, ["tests.runtime.test_a::test_bad"])
        rc = _main(monkeypatch, ["--quarantine", str(manifest), "tests/runtime"])
        assert rc == 1

    def test_collection_error_fails(self, monkeypatch, tmp_path):
        monkeypatch.setattr(runner, "_run_pytest", _fake_pytest(
            [_case("", "tests/runtime/test_c.py", "error")]))
        manifest = _quarantine(tmp_path, ["tests.runtime.test_a::test_bad"])
        rc = _main(monkeypatch, ["--quarantine", str(manifest), "tests/runtime"])
        assert rc == 1

    def test_uninitialized_manifest_only_collects(self, monkeypatch, tmp_path, capsys):
        monkeypatch.setattr(runner, "_run_pytest", _fake_pytest(
            [_case("tests.runtime.test_a", "test_new", "failure")]))
        manifest = _quarantine(tmp_path, [])
        rc = _main(monkeypatch, ["--quarantine", str(manifest), "tests/runtime"])
        assert rc == 0
        summary = [ln for ln in capsys.readouterr().out.splitlines()
                   if ln.startswith(runner.SUMMARY_PREFIX)]
        assert summary and json.loads(summary[-1].split(" ", 1)[1])["initialized"] == 0

    def test_uninitialized_manifest_still_fails_on_collection_error(self, monkeypatch, tmp_path):
        """空清单只跳过新增/滞留判定：收集期错误与环境缺依赖相关，不能跟着一起变绿。"""
        monkeypatch.setattr(runner, "_run_pytest", _fake_pytest(
            [_case("", "tests/runtime/test_c.py", "error")]))
        manifest = _quarantine(tmp_path, [])
        rc = _main(monkeypatch, ["--quarantine", str(manifest), "tests/runtime"])
        assert rc == 1

    def test_update_refuses_increase_without_allow(self, monkeypatch, tmp_path):
        monkeypatch.setattr(runner, "_run_pytest", _fake_pytest(
            [_case("tests.runtime.test_a", "test_new", "failure")]))
        manifest = _quarantine(tmp_path, [])
        before = manifest.read_text(encoding="utf-8")
        rc = _main(monkeypatch, ["--quarantine", str(manifest), "--update-quarantine",
                                 "tests/runtime"])
        assert rc == 1
        assert manifest.read_text(encoding="utf-8") == before

    def test_update_with_allow_writes_snapshot(self, monkeypatch, tmp_path):
        monkeypatch.setattr(runner, "_run_pytest", _fake_pytest(
            [_case("tests.runtime.test_a", "test_new", "failure")]))
        manifest = _quarantine(tmp_path, [])
        rc = _main(monkeypatch, ["--quarantine", str(manifest), "--update-quarantine",
                                 "--allow-increase", "tests/runtime"])
        assert rc == 0
        rows = json.loads(manifest.read_text(encoding="utf-8"))["tests"]
        assert [r["nodeid"] for r in rows] == ["tests.runtime.test_a::test_new"]

    def test_update_refuses_snapshot_on_collection_error(self, monkeypatch, tmp_path):
        """`--update-quarantine` 是首次落盘唯一入口：缺依赖的采集不完整，不能当成功快照落盘。"""
        monkeypatch.setattr(runner, "_run_pytest", _fake_pytest(
            [_case("", "tests/runtime/test_c.py", "error")]))
        manifest = _quarantine(tmp_path, [])
        before = manifest.read_text(encoding="utf-8")
        rc = _main(monkeypatch, ["--quarantine", str(manifest), "--update-quarantine",
                                 "--allow-increase", "tests/runtime"])
        assert rc == 1
        assert manifest.read_text(encoding="utf-8") == before

    def test_update_refuses_swap_keeping_entry_count(self, monkeypatch, tmp_path):
        """等数替换（旧失败修好 + 新失败出现）条目总数不变，仍须 --allow-increase。

        按总数判定会把全新失败静默写进清单，与「清单只允许减少」相反。
        """
        monkeypatch.setattr(runner, "_run_pytest", _fake_pytest(
            [_case("tests.runtime.test_a", "test_old"),
             _case("tests.runtime.test_a", "test_new", "failure")]))
        manifest = _quarantine(tmp_path, ["tests.runtime.test_a::test_old"])
        before = manifest.read_text(encoding="utf-8")
        rc = _main(monkeypatch, ["--quarantine", str(manifest), "--update-quarantine",
                                 "tests/runtime"])
        assert rc == 1
        assert manifest.read_text(encoding="utf-8") == before

    def test_subset_run_does_not_flag_uncollected_entries(self, monkeypatch, tmp_path):
        """只跑子集时，清单里没跑到的条目不算滞留（模块文档把子集运行列为用法）。"""
        monkeypatch.setattr(runner, "_run_pytest", _fake_pytest(
            [_case("tests.runtime.test_a", "test_bad", "failure")]))
        manifest = _quarantine(tmp_path, ["tests.runtime.test_a::test_bad",
                                          "tests.runtime.im.test_x::test_y"])
        rc = _main(monkeypatch, ["--quarantine", str(manifest), "tests/runtime"])
        assert rc == 0

    def test_update_keeps_entries_outside_run_scope(self, monkeypatch, tmp_path):
        """子集 --update-quarantine 不能把没跑到的条目当成已修复删掉。"""
        monkeypatch.setattr(runner, "_run_pytest", _fake_pytest(
            [_case("tests.runtime.test_a", "test_bad", "failure")]))
        manifest = _quarantine(tmp_path, ["tests.runtime.test_a::test_bad",
                                          "tests.runtime.im.test_x::test_y"])
        rc = _main(monkeypatch, ["--quarantine", str(manifest), "--update-quarantine",
                                 "tests/runtime"])
        assert rc == 0
        rows = json.loads(manifest.read_text(encoding="utf-8"))["tests"]
        assert [r["nodeid"] for r in rows] == ["tests.runtime.im.test_x::test_y",
                                               "tests.runtime.test_a::test_bad"]

    def test_corrupt_manifest_fails_closed_without_update(self, monkeypatch, tmp_path):
        """清单不可解析时校验路径 fail-closed：exit 1 且字节级不动。"""
        monkeypatch.setattr(runner, "_run_pytest", _fake_pytest([]))
        manifest = tmp_path / "quarantine.json"
        manifest.write_text(CORRUPT, encoding="utf-8")
        rc = _main(monkeypatch, ["--quarantine", str(manifest), "tests/runtime"])
        assert rc == 1
        assert manifest.read_text(encoding="utf-8") == CORRUPT

    def test_update_rebuilds_corrupt_manifest(self, monkeypatch, tmp_path):
        """损坏清单 + --update-quarantine → 以空清单重建（报错指引的修复路径可达）。"""
        monkeypatch.setattr(runner, "_run_pytest", _fake_pytest(
            [_case("tests.runtime.test_a", "test_new", "failure")]))
        manifest = tmp_path / "quarantine.json"
        manifest.write_text(CORRUPT, encoding="utf-8")
        rc = _main(monkeypatch, ["--quarantine", str(manifest), "--update-quarantine",
                                 "--allow-increase", "tests/runtime"])
        assert rc == 0
        rows = json.loads(manifest.read_text(encoding="utf-8"))["tests"]
        assert [r["nodeid"] for r in rows] == ["tests.runtime.test_a::test_new"]

    def test_update_rebuild_of_corrupt_manifest_requires_allow(self, monkeypatch, tmp_path):
        """空清单重建后失败条目就是新增：无 --allow-increase 拒绝且不落盘。"""
        monkeypatch.setattr(runner, "_run_pytest", _fake_pytest(
            [_case("tests.runtime.test_a", "test_new", "failure")]))
        manifest = tmp_path / "quarantine.json"
        manifest.write_text(CORRUPT, encoding="utf-8")
        rc = _main(monkeypatch, ["--quarantine", str(manifest), "--update-quarantine",
                                 "tests/runtime"])
        assert rc == 1
        assert manifest.read_text(encoding="utf-8") == CORRUPT

    def test_non_object_manifest_fails_closed_without_update(self, monkeypatch, tmp_path):
        """顶层非对象的合法 JSON（如 `[]`）同样走损坏清单分支：fail-closed 不崩溃。"""
        monkeypatch.setattr(runner, "_run_pytest", _fake_pytest([]))
        manifest = tmp_path / "quarantine.json"
        manifest.write_text(CORRUPT_NON_OBJECT, encoding="utf-8")
        rc = _main(monkeypatch, ["--quarantine", str(manifest), "tests/runtime"])
        assert rc == 1
        assert manifest.read_text(encoding="utf-8") == CORRUPT_NON_OBJECT

    def test_update_rebuilds_non_object_manifest(self, monkeypatch, tmp_path):
        """顶层非对象的合法 JSON 也必须可经 --update-quarantine 重建（恢复入口可达）。"""
        monkeypatch.setattr(runner, "_run_pytest", _fake_pytest(
            [_case("tests.runtime.test_a", "test_new", "failure")]))
        manifest = tmp_path / "quarantine.json"
        manifest.write_text(CORRUPT_NON_OBJECT, encoding="utf-8")
        rc = _main(monkeypatch, ["--quarantine", str(manifest), "--update-quarantine",
                                 "--allow-increase", "tests/runtime"])
        assert rc == 0
        rows = json.loads(manifest.read_text(encoding="utf-8"))["tests"]
        assert [r["nodeid"] for r in rows] == ["tests.runtime.test_a::test_new"]
