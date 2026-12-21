"""CS3-01/CS4-23：/metrics 抓取刷新 pending 指标只调用一次，失败限频告警不吞异常。"""
from __future__ import annotations

import logging

from src.domains.insight import observability as obs


def test_refresh_pending_records_once(monkeypatch):
    import src.kernel.security_rotation as rot
    import src.kernel.security_rotation_metrics as metrics
    calls = []
    status = {"pending": {"jwt": {"since": None}}}
    monkeypatch.setattr(rot, "rotation_status", lambda: status)
    monkeypatch.setattr(metrics, "record_pending_status",
                        lambda value: calls.append(value))
    obs._refresh_security_rotation_pending()
    assert calls == [status]


def test_refresh_pending_failure_warns_with_stage_and_is_throttled(
        monkeypatch, caplog):
    import src.kernel.security_rotation as rot

    def boom():
        raise RuntimeError("config read failed")

    monkeypatch.setattr(rot, "rotation_status", boom)
    monkeypatch.setattr(obs, "_rotation_pending_warn_last", None)
    with caplog.at_level(logging.WARNING, logger="devops-bot"):
        obs._refresh_security_rotation_pending()
        obs._refresh_security_rotation_pending()
    msgs = [r.message for r in caplog.records
            if "security rotation pending metrics refresh failed" in r.message]
    assert len(msgs) == 1
    assert "rotation_status" in msgs[0]
    assert "RuntimeError" in msgs[0]
