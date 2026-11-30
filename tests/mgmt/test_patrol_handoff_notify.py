"""巡检「交接异常飞书通知」测试：间隔窗、去重、无渠道降级、与扫描的接线。

覆盖两层：
- notify_handoff_findings 本体（间隔窗 / 失败不盖章 / 未配置渠道只记日志）；
- run_patrol_once 接线（只推本轮新增 finding，已落库的不重复推）。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

from src.api import patrol


def _finding(task_id="t-1", agent="coding", target="qa", reason="no_handoff_text"):
    return {
        "kind": "broken_chain",
        "task_id": task_id,
        "event_seq": 0,
        "repo_key": "gitcode:o/r",
        "issue_id": "#7",
        "detail": json.dumps({"agent_type": agent, "target_agent": target,
                              "reason": reason}, ensure_ascii=False),
        "suggestion": "补发交棒 → qa",
    }


def setup_function(_fn):
    """每个用例前清 meta 桩（模块级钩子，无装饰器）。"""
    for key in ("patrol:handoff_notify_last", "patrol:handoff_notify_interval_minutes",
                "patrol:handoff_notify_max_items", "patrol:handoff_notify_webhook"):
        with db_lock:
            db.cursor().execute("DELETE FROM meta WHERE key=?", (key,))
            db.commit()


def _set_meta(key, value):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM meta WHERE key=?", (key,))
        c.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (key, value))
        db.commit()


def test_no_findings_no_push(monkeypatch):
    monkeypatch.setattr(patrol, "handoff_notify_webhook", lambda: "https://hook/x")
    calls = []
    monkeypatch.setattr(patrol, "_post_webhook_text", lambda h, t: calls.append(t) or True)
    assert patrol.notify_handoff_findings([]) == 0
    assert calls == []


def test_missing_webhook_degrades_to_log(monkeypatch):
    monkeypatch.setattr(patrol, "handoff_notify_webhook", lambda: "")
    calls = []
    monkeypatch.setattr(patrol, "_post_webhook_text", lambda h, t: calls.append(t) or True)
    assert patrol.notify_handoff_findings([_finding()]) == 0
    assert calls == []


def test_first_push_sends_and_stamps(monkeypatch):
    monkeypatch.setattr(patrol, "handoff_notify_webhook", lambda: "https://hook/x")
    _set_meta("patrol:handoff_notify_interval_minutes", "60")
    sent = []
    monkeypatch.setattr(patrol, "_post_webhook_text",
                        lambda h, t: sent.append(t) or True)
    n = patrol.notify_handoff_findings([_finding(), _finding(task_id="t-2", agent="qa")])
    assert n == 1
    assert len(sent) == 1
    text = sent[0]
    assert "新增 2 条链路停摆" in text
    assert "gitcode:o/r #7" in text
    assert "coding → qa" in text
    # 时间戳已落 meta（下一轮据此判间隔窗）
    from src.domains.mgmt.user.db import get_meta_value
    assert (get_meta_value("patrol:handoff_notify_last") or "").strip()


def test_second_push_within_interval_is_deferred(monkeypatch):
    monkeypatch.setattr(patrol, "handoff_notify_webhook", lambda: "https://hook/x")
    _set_meta("patrol:handoff_notify_interval_minutes", "60")
    sent = []
    monkeypatch.setattr(patrol, "_post_webhook_text", lambda h, t: sent.append(t) or True)
    now = datetime.now(timezone.utc)
    _set_meta("patrol:handoff_notify_last", (now - timedelta(minutes=5)).isoformat())
    assert patrol.notify_handoff_findings([_finding()], now=now) == 0
    assert sent == []


def test_push_after_interval_elapsed(monkeypatch):
    monkeypatch.setattr(patrol, "handoff_notify_webhook", lambda: "https://hook/x")
    _set_meta("patrol:handoff_notify_interval_minutes", "60")
    sent = []
    monkeypatch.setattr(patrol, "_post_webhook_text", lambda h, t: sent.append(t) or True)
    now = datetime.now(timezone.utc)
    _set_meta("patrol:handoff_notify_last", (now - timedelta(minutes=61)).isoformat())
    assert patrol.notify_handoff_findings([_finding()], now=now) == 1
    assert len(sent) == 1


def test_interval_zero_disables(monkeypatch):
    monkeypatch.setattr(patrol, "handoff_notify_webhook", lambda: "https://hook/x")
    sent = []
    monkeypatch.setattr(patrol, "_post_webhook_text", lambda h, t: sent.append(t) or True)
    _set_meta("patrol:handoff_notify_interval_minutes", "0")
    assert patrol.notify_handoff_findings([_finding()]) == 0
    assert sent == []


def test_webhook_failure_does_not_stamp(monkeypatch):
    monkeypatch.setattr(patrol, "handoff_notify_webhook", lambda: "https://hook/x")
    _set_meta("patrol:handoff_notify_interval_minutes", "60")
    monkeypatch.setattr(patrol, "_post_webhook_text", lambda h, t: False)
    assert patrol.notify_handoff_findings([_finding()]) == 0
    from src.domains.mgmt.user.db import get_meta_value
    assert not (get_meta_value("patrol:handoff_notify_last") or "").strip()


def test_push_is_off_by_default(monkeypatch):
    """默认间隔为 0 = 不推送：上线观察期只落 finding，开启由运维写 meta。"""
    monkeypatch.setattr(patrol, "handoff_notify_webhook", lambda: "https://hook/x")
    sent = []
    monkeypatch.setattr(patrol, "_post_webhook_text", lambda h, t: sent.append(t) or True)
    assert patrol.notify_handoff_findings([_finding()]) == 0
    assert sent == []


def test_max_items_is_configurable(monkeypatch):
    """单条告警列出的条目数走 meta；超出的部分只给计数与页面入口。"""
    monkeypatch.setattr(patrol, "handoff_notify_webhook", lambda: "https://hook/x")
    _set_meta("patrol:handoff_notify_interval_minutes", "60")
    _set_meta("patrol:handoff_notify_max_items", "1")
    sent = []
    monkeypatch.setattr(patrol, "_post_webhook_text", lambda h, t: sent.append(t) or True)
    findings = [_finding(task_id=f"t-{i}") for i in range(3)]
    assert patrol.notify_handoff_findings(findings) == 1
    text = sent[0]
    assert text.count("- gitcode:o/r #7") == 1
    assert "其余 2 条" in text


def test_scan_wiring_notifies_only_new_findings(monkeypatch):
    """扫描接线：known 里已有的 finding 不重复推，只推本轮新增。"""
    old = _finding(task_id="t-old")
    new = _finding(task_id="t-new", agent="issue", target="coding")
    pushed = []

    monkeypatch.setattr(patrol, "_scan_probe_has_candidates", lambda cutoff, timings=None: True)
    monkeypatch.setattr(patrol, "_known_task_ids", lambda: {("broken_chain", "t-old")})
    monkeypatch.setattr(patrol, "detect_broken_chains",
                        lambda *a, **k: [old, new])
    monkeypatch.setattr(patrol, "detect_zombies", lambda *a, **k: [])
    monkeypatch.setattr(patrol, "detect_dispatch_stalled", lambda *a, **k: [])
    monkeypatch.setattr(patrol, "insert_findings_batch", lambda *a, **k: 1)
    monkeypatch.setattr(patrol, "cleanup_terminal_findings", lambda *a, **k: 0)
    monkeypatch.setattr(patrol, "notify_handoff_findings",
                        lambda fs, now=None: pushed.append(fs) or 1)

    out = patrol._run_patrol_once_inner("runtime")
    assert out["inserted"] == 1
    assert len(pushed) == 1
    assert [f["task_id"] for f in pushed[0]] == ["t-new"]


def test_notify_failure_does_not_break_scan(monkeypatch):
    """推送异常/失败不得影响扫描结果（通知是旁路）。"""
    monkeypatch.setattr(patrol, "_scan_probe_has_candidates", lambda cutoff, timings=None: True)
    monkeypatch.setattr(patrol, "_known_task_ids", lambda: set())
    monkeypatch.setattr(patrol, "detect_broken_chains", lambda *a, **k: [_finding()])
    monkeypatch.setattr(patrol, "detect_zombies", lambda *a, **k: [])
    monkeypatch.setattr(patrol, "detect_dispatch_stalled", lambda *a, **k: [])
    monkeypatch.setattr(patrol, "insert_findings_batch", lambda *a, **k: 1)
    monkeypatch.setattr(patrol, "cleanup_terminal_findings", lambda *a, **k: 0)
    monkeypatch.setattr(patrol, "notify_handoff_findings",
                        lambda fs, now=None: (_ for _ in ()).throw(RuntimeError("boom")))
    out = patrol._run_patrol_once_inner("runtime")
    assert out["broken"] == 1 and out["inserted"] == 1