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
    src = CW_PATH.read_text(encoding="utf-8")
    assert src.count('os.environ.get("CLOUD_WORKER_AUTO_TEMPLATE_PROBE", "0")') == 1
    assert src.count("_auto_template_probe_enabled()") >= 2


def test_startup_logs_auto_probe_disabled():
    src = CW_PATH.read_text(encoding="utf-8")
    assert "[engine-probe] auto probe disabled" in src
