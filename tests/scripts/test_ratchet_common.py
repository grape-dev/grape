"""Issue #5177：棘轮漂移判定与「只许收紧」的基线更新守卫。

各棘轮共用 `scripts/ratchet_common.py` 的口径，这里锁住的不变量：漂移的上升与下降都要被识别、
报错文案必须带基线/实测/刷新指引、抬升基线必须显式确认。名单式基线另按新增条目判。
"""
from __future__ import annotations

import importlib.util
import os

import pytest

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_SCRIPT = os.path.join(_REPO, "scripts", "ratchet_common.py")

_spec = importlib.util.spec_from_file_location("ratchet_common_under_test", _SCRIPT)
assert _spec is not None and _spec.loader is not None
ratchet = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ratchet)


class TestEvaluateDrift:
    def test_measured_above_baseline_is_drift_up(self):
        assert ratchet.evaluate_drift("x", 273, 276) == ratchet.DRIFT_UP

    def test_measured_below_baseline_is_drift_down(self):
        """下降同样算漂移：基线陈旧时「比基线少」会把已修掉的存量伪装成正常。"""
        assert ratchet.evaluate_drift("x", 276, 273) == ratchet.DRIFT_DOWN

    def test_equal_is_ok(self):
        assert ratchet.evaluate_drift("x", 276, 276) == ratchet.OK


class TestEmitDrift:
    def test_message_carries_baseline_measured_and_hint(self):
        msg = ratchet.emit_drift("async-blocking", 273, 276, "--update-baseline")
        assert "RATCHET-DRIFT async-blocking" in msg
        assert "基线 273" in msg
        assert "实测 276" in msg
        assert "需刷新基线" in msg
        assert "--update-baseline" in msg
        assert "实测值=276" in msg


class TestGuardUpdate:
    def test_refuses_increase_without_allow(self):
        with pytest.raises(ratchet.BaselineIncreaseRefused) as exc:
            ratchet.guard_update("async-blocking", 273, 276, allow_increase=False)
        assert "RATCHET-INCREASE-REFUSED" in str(exc.value)
        assert "--allow-increase" in str(exc.value)

    def test_allows_increase_with_allow(self):
        ratchet.guard_update("async-blocking", 273, 276, allow_increase=True)

    def test_allows_tightening(self):
        ratchet.guard_update("f811", 72, 66, allow_increase=False)

    def test_allows_unchanged(self):
        ratchet.guard_update("f811", 72, 72, allow_increase=False)
