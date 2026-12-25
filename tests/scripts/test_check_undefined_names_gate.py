"""Issue #5177：`scripts/check_undefined_names.py` 损坏基线的恢复口径。

基线 JSON 不可解析时，校验路径 fail-closed（exit 1）；报错文案指引的修复入口
`--update` 必须可达：按空基线（0）重建落盘，当前计数非 0 仍须 `--allow-increase`。
"""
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
    """在临时仓库根上跑 main()：ROOT/BASELINE 一并指向临时位置，避免误写仓库文件。"""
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
        """损坏基线 + --update → 以空基线重建落盘并 rc=0（报错指引的修复路径可达）。"""
        rc, baseline = _main(monkeypatch, tmp_path, baseline_text=CORRUPT,
                             argv=["--update"], hits=[])
        assert rc == 0
        data = json.loads(baseline.read_text(encoding="utf-8"))
        assert data["undefined_names"] == 0

    def test_update_rebuild_of_corrupt_baseline_requires_allow_when_nonzero(
            self, monkeypatch, tmp_path):
        """空基线重建后当前计数非 0 = 抬升：无 --allow-increase 拒绝且不落盘。"""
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
