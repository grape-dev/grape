"""Issue #6274 问题 3：同段在途 PR 阻塞判定 + 超时解除串行（纯逻辑 + events 指标）。"""
import os
import sys
import time

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from src.domains.runtime.engine import serial_pr_guard as g  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

RK = "gitcode:org/serial6274"
RK_OTHER = "gitcode:org/serial6274-other"


def _purge():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key IN (?, ?)", (RK, RK_OTHER))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _purge()
    yield
    _purge()


def _insert_event(repo_key, pr_number, event_type, created_at, issue_id=""):
    import json
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (repo_key, issue_id, event_type, json.dumps({"pr_number": pr_number}), created_at))
        db.commit()


def _iso(ts):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def test_parse_event_ts_accepts_sqlite_and_iso():
    assert g.parse_event_ts("2026-12-08 08:00:00") is not None
    assert g.parse_event_ts("2026-12-08T08:00:00+00:00") is not None
    assert g.parse_event_ts("2026-12-08T08:00:00Z") is not None
    assert g.parse_event_ts("") is None
    assert g.parse_event_ts("not-a-time") is None


def test_config_defaults_and_env(monkeypatch):
    monkeypatch.delenv("GRAPE_SERIAL_PR_BLOCK_HOURS", raising=False)
    monkeypatch.delenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", raising=False)
    assert g.serial_pr_block_hours() == 4.0
    assert g.serial_pr_block_threshold_seconds() == 4 * 3600.0
    assert g.serial_pr_release_on_timeout() is False
    monkeypatch.setenv("GRAPE_SERIAL_PR_BLOCK_HOURS", "2")
    monkeypatch.setenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", "true")
    assert g.serial_pr_block_hours() == 2.0
    assert g.serial_pr_release_on_timeout() is True


def test_evaluate_blocks_open_pr_over_threshold():
    now = time.time()
    lifecycle = [
        (RK, "101", "opened", now - 5 * 3600),   # 5h open → blocked
        (RK, "102", "opened", now - 1 * 3600),   # 1h open → not blocked
        (RK, "103", "merged", now - 6 * 3600),   # merged → not blocked
        (RK_OTHER, "201", "closed", now - 8 * 3600),
    ]
    out = g.evaluate_serial_pr_blocks(lifecycle, now, 4 * 3600, release_enabled=False)
    assert out[RK]["serial_pr_blocked"] == 1
    assert out[RK]["pr_numbers"] == [101]
    assert out[RK]["oldest_pr"] == 101
    assert out[RK]["max_age_hours"] == pytest.approx(5.0)
    # 其它仓库即使阻塞 0 也出现在结果中（供告警 resolved 收口）
    assert out[RK_OTHER]["serial_pr_blocked"] == 0


def test_evaluate_release_on_timeout_clears_block():
    now = time.time()
    lifecycle = [(RK, "101", "opened", now - 5 * 3600)]
    out = g.evaluate_serial_pr_blocks(lifecycle, now, 4 * 3600, release_enabled=True)
    assert out[RK]["serial_pr_blocked"] == 0
    assert out[RK]["pr_numbers"] == []


def test_metrics_from_events(monkeypatch):
    from src.domains.runtime import public as rt
    now = time.time()
    _insert_event(RK, 101, "pull_request_opened", _iso(now - 5 * 3600))
    _insert_event(RK, 102, "pull_request_opened", _iso(now - 1 * 3600))
    _insert_event(RK, 103, "pull_request_opened", _iso(now - 6 * 3600))
    _insert_event(RK, 103, "pull_request_merged", _iso(now - 5 * 3600))

    monkeypatch.delenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", raising=False)
    out = rt.serial_pr_block_metrics()
    assert out is not None
    assert out[RK]["serial_pr_blocked"] == 1
    assert out[RK]["pr_numbers"] == [101]
    assert out[RK]["oldest_pr"] == 101

    # 超时解除串行开启 → 不再判阻塞（指标归 0）
    monkeypatch.setenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", "1")
    out2 = rt.serial_pr_block_metrics()
    assert out2[RK]["serial_pr_blocked"] == 0
    assert out2[RK]["pr_numbers"] == []


def test_metrics_scan_failure_returns_none(monkeypatch):
    from src.domains.runtime import public as rt

    def _boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(rt, "_any_cursor", _boom)
    assert rt.serial_pr_block_metrics() is None

def _insert_coding_wait(issue_id, created_at, status="running"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, payload, created_at) "
            "VALUES (?, ?, 'a2a_event', 'coding', ?, '{}', ?)",
            (RK, issue_id, status, created_at))
        db.commit()


def test_evaluate_waiting_issue_over_threshold_blocks():
    """后序 issue 超过阈值仍未建 PR → 判为阻塞（Spec Required）。"""
    now = time.time()
    out = g.evaluate_serial_pr_blocks(
        [], now, 4 * 3600, release_enabled=False,
        waiting_issues=[(RK, "#901", now - 5 * 3600), (RK, "#902", now - 1 * 3600)])
    assert out[RK]["serial_pr_blocked"] == 1
    items = out[RK]["blocked_items"]
    assert items[0]["issue_id"] == "#901"
    assert items[0]["reason"] == g.REASON_ISSUE_NO_PR
    assert items[0]["pr_number"] == 0


def test_waiting_issue_not_double_counted_when_pr_blocked():
    """同一 issue 既有超阈值 PR 又有等待派发 → 只计一次（避免告警虚高）。"""
    now = time.time()
    out = g.evaluate_serial_pr_blocks(
        [(RK, "101", "opened", now - 5 * 3600, "#901")],
        now, 4 * 3600, release_enabled=False,
        waiting_issues=[(RK, "#901", now - 6 * 3600)])
    assert out[RK]["serial_pr_blocked"] == 1
    assert out[RK]["blocked_items"][0]["reason"] == g.REASON_PR_PENDING_REVIEW


def test_metrics_waiting_issue_without_pr(monkeypatch):
    """events 中 coding 派发超过阈值仍无 PR → issue_no_pr 阻塞明细含 issue 号。"""
    from src.domains.runtime import public as rt
    monkeypatch.delenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", raising=False)
    _insert_coding_wait("#901", _iso(time.time() - 5 * 3600))
    out = rt.serial_pr_block_metrics()
    assert out is not None
    assert out[RK]["serial_pr_blocked"] == 1
    item = out[RK]["blocked_items"][0]
    assert item["issue_id"] == "#901"
    assert item["reason"] == "issue_no_pr"

    monkeypatch.setenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", "1")
    out2 = rt.serial_pr_block_metrics()
    assert out2[RK]["serial_pr_blocked"] == 0


def test_creation_allowed_gate_wired(monkeypatch):
    """coding 建 PR 放行闸门：默认阻塞后序 issue、开启超时解除串行后放行、本 issue 放行。"""
    from src.domains.runtime import public as rt
    monkeypatch.delenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", raising=False)
    _insert_event(RK, 101, "pull_request_opened", _iso(time.time() - 5 * 3600), issue_id="#900")

    gate = rt.serial_pr_creation_allowed(RK, "902")
    assert gate["allowed"] is False
    assert gate["reason"] == "serial_pr_blocked"
    assert gate["blocked"][0]["issue_id"] == "#900"

    # 本 issue 自己的在途 PR 不阻塞自己（更新/重建可放行）
    assert rt.serial_pr_creation_allowed(RK, "900")["allowed"] is True

    # 开启超时解除串行 → 恒放行
    monkeypatch.setenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", "1")
    assert rt.serial_pr_creation_allowed(RK, "902")["allowed"] is True
