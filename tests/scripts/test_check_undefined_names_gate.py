from __future__ import annotations

import importlib.util
import json
import os
import sys

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_SCRIPT = os.path.join(_REPO, "scripts", "check_undefined_names.py")

_spec = importlib.util.spec_from_file_location("check_undefined_names_under_test", _SCRIPT)
assert _spec is not None and _spec.loader is not None
undef = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(undef)

CORRUPT = "{ 不是 JSON"


def _main(monkeypatch, tmp_path, *, baseline_text: str, argv: list[str],
          hits: list[str]) -> tuple[int, object]:
    root = tmp_path / "repo"
    (root / "configs").mkdir(parents=True)
    baseline = root / "configs" / "undefined_names_baseline.json"
    baseline.write_text(baseline_text, encoding="utf-8")
    monkeypatch.setattr(undef, "ROOT", root)
    monkeypatch.setattr(undef, "BASELINE", baseline)
    monkeypatch.setattr(undef, "_count", lambda: (len(hits), "ruff", list(hits)))
    monkeypatch.setattr(sys, "argv", ["check_undefined_names.py", *argv])
    return undef.main(), baseline


class TestCorruptBaseline:
    def test_corrupt_baseline_fails_closed_without_update(self, monkeypatch, tmp_path):
        rc, _ = _main(monkeypatch, tmp_path, baseline_text=CORRUPT, argv=[], hits=[])
        assert rc == 1

    def test_update_rebuilds_corrupt_baseline(self, monkeypatch, tmp_path):
        rc, baseline = _main(monkeypatch, tmp_path, baseline_text=CORRUPT,
                             argv=["--update"], hits=[])
        assert rc == 0
        data = json.loads(baseline.read_text(encoding="utf-8"))
        assert data["undefined_names"] == 0

    def test_update_rebuild_of_corrupt_baseline_requires_allow_when_nonzero(
            self, monkeypatch, tmp_path):
        rc, baseline = _main(monkeypatch, tmp_path, baseline_text=CORRUPT,
                             argv=["--update"], hits=["src/a.py:1: F821 x"])
        assert rc == 1
        assert baseline.read_text(encoding="utf-8") == CORRUPT

    def test_update_rebuild_with_allow_writes_nonzero_baseline(
            self, monkeypatch, tmp_path):
        rc, baseline = _main(monkeypatch, tmp_path, baseline_text=CORRUPT,
                             argv=["--update", "--allow-increase"],
                             hits=["src/a.py:1: F821 x"])
        assert rc == 0
        data = json.loads(baseline.read_text(encoding="utf-8"))
        assert data["undefined_names"] == 1


class TestCountingSemantics:
    """计数口径：只算 F821，且覆盖 scripts/。"""

    STAR_IMPORT = ("src/api/a2a_dispatch.py:2:1: 'from src.domains.runtime.a2a_dispatch "
                   "import *' used; unable to detect undefined names")

    def test_star_import_notice_is_not_counted(self):
        # pyflakes 的这条提示含 "undefined name" 子串，但它不是 F821；算进来会把
        # 0 基线直接顶成 DRIFT_UP，而且换 ruff 就消失——同一份代码两个数。
        assert undef._is_undefined_name_hit(self.STAR_IMPORT) is False

    def test_real_undefined_name_is_counted(self):
        assert undef._is_undefined_name_hit(
            "scripts/doctor.py:76:13: undefined name 'fix'") is True

    def test_targets_cover_scripts_not_just_src(self):
        # issue #176：三个门禁脚本的 8 处未定义名全在 scripts/，此前完全不在视野里。
        assert "scripts" in undef.TARGETS

    def test_real_drift_is_fail_closed(self, monkeypatch, tmp_path):
        rc, _ = _main(monkeypatch, tmp_path,
                      baseline_text='{"undefined_names": 0}', argv=[],
                      hits=["scripts/doctor.py:76:13: undefined name 'fix'"])
        assert rc == 1
