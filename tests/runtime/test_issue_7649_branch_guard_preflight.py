"""Issue #7649：worker 启动期分支守卫依赖预检与不可用标记。

守卫依赖 distributed_locks 表与 kernel 端口装配；缺失时不能只表现为一次静默
fail-open，必须记录含依赖名的状态并标记守卫不可用，供健康/诊断面读取。
"""
from __future__ import annotations

import pytest

from src.domains.runtime.engine import branch_guard as bg


class _LogRecorder:
    def __init__(self):
        self.warnings = []

    def warning(self, msg, *a, **k):
        self.warnings.append(msg % a if a else msg)

    def info(self, *a, **k):
        pass
    def debug(self, *a, **k):
        pass


@pytest.fixture
def recorder(monkeypatch):
    rec = _LogRecorder()
    monkeypatch.setattr(bg, "log", rec)
    return rec


def _reset_state():
    bg.GUARD_DEPENDENCY_STATE.update({
        "checked": False, "available": None, "missing": [],
        "checked_at": "", "reason": "",
    })


def test_dependency_preflight_marks_guard_available(monkeypatch, recorder):
    _reset_state()
    monkeypatch.setattr(bg, "_missing_hook_deps", lambda: [])
    monkeypatch.setattr(bg, "_probe_distributed_locks", lambda: "")
    monkeypatch.setattr(bg, "_probe_guard_ports", lambda: [])

    status = bg.dependency_preflight()

    assert status["checked"] is True
    assert status["available"] is True
    assert status["missing"] == []
    assert status["reason"] == ""
    assert recorder.warnings == []


def test_dependency_preflight_marks_guard_unavailable_with_names(monkeypatch, recorder):
    _reset_state()
    monkeypatch.setattr(bg, "_missing_hook_deps", lambda: ["src.kernel.lock"])
    monkeypatch.setattr(bg, "_probe_distributed_locks", lambda: "distributed_locks")
    monkeypatch.setattr(bg, "_probe_guard_ports",
                        lambda: ["kernel-port:pipeline"])

    status = bg.dependency_preflight()

    assert status["checked"] is True
    assert status["available"] is False
    assert set(status["missing"]) == {
        "src.kernel.lock", "distributed_locks", "kernel-port:pipeline"}
    assert status["reason"] == bg.ERR_CODE_DEPENDENCY_NOT_ASSEMBLED
    assert any("dependency not assembled" in w for w in recorder.warnings)
    assert any("distributed_locks" in w for w in recorder.warnings)
