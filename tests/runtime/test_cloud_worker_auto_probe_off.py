"""P0 自动 Engine Probe 收口：默认关闭 + 单一开关，任何自动调用点不得绕过。

历史根因：``cloud_worker.py`` 有两处自动探测调用点——
1) 启动/上报时的全量探测（原本就读 env）；
2) provider-report 响应 ``auto_probe=true`` 时的补探（**不读 env**）。
第 2 处让「env=0 仍然自动建探针箱」在重启后复发。本文件锁死单一开关语义。
"""
from __future__ import annotations

from pathlib import Path

import pytest

CW_PATH = (Path(__file__).resolve().parents[2]
           / "src" / "domains" / "runtime" / "engine" / "cloud_worker.py")


def test_auto_probe_default_off(monkeypatch):
    from src.domains.runtime.engine.cloud_worker import _auto_template_probe_enabled

    monkeypatch.delenv("CLOUD_WORKER_AUTO_TEMPLATE_PROBE", raising=False)
    assert _auto_template_probe_enabled() is False


@pytest.mark.parametrize("value,expected", [
    ("0", False), ("", False), ("false", False), ("off", False), ("no", False),
    ("1", True), ("true", True), ("TRUE", True), ("yes", True), (" on ", True),
])
def test_auto_probe_single_switch(monkeypatch, value, expected):
    from src.domains.runtime.engine.cloud_worker import _auto_template_probe_enabled

    monkeypatch.setenv("CLOUD_WORKER_AUTO_TEMPLATE_PROBE", value)
    assert _auto_template_probe_enabled() is expected


def test_report_auto_probe_branch_is_removed():
    """服务端驱动 probe job 后，Worker 不得在 provider-report 响应里自动补探。"""
    src = CW_PATH.read_text(encoding="utf-8")
    assert 'if _auto_probe and _rep.get("auto_probe") and not _tpl_engines:' not in src
    assert 'if _rep.get("auto_probe") and not _tpl_engines:' not in src


def test_auto_probe_call_sites_use_single_switch():
    """自动探测只允许经 `_auto_template_probe_enabled()`，不得各自读 env。"""
    src = CW_PATH.read_text(encoding="utf-8")
    # env 只允许出现在单一开关函数内部（1 次），调用点一律走函数。
    assert src.count('os.environ.get("CLOUD_WORKER_AUTO_TEMPLATE_PROBE", "0")') == 1
    assert src.count("_auto_template_probe_enabled()") >= 2


def test_startup_logs_auto_probe_disabled():
    """重启后必须能在日志里看到 auto probe disabled（运维证据）。"""
    src = CW_PATH.read_text(encoding="utf-8")
    assert "[engine-probe] auto probe disabled" in src