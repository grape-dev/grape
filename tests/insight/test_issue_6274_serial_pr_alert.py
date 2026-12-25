"""Issue #6274 问题 3：serial_pr_blocked 告警种子规则 + 指标合并进 _repo_metrics。"""
import json
import os
import sys
import time

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from src.domains.insight.observability import alerts as al  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

RK = "gitcode:org/alert6274"


def _purge():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM obs_alert_events WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM obs_alert_rules WHERE name='serial_pr_blocked'")
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _purge()
    yield
    _purge()


def _iso(ts):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _insert_opened(pr_number, created_at, issue_id=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, payload, created_at) "
            "VALUES (?,?,?,?,?)",
            (RK, issue_id, "pull_request_opened",
             json.dumps({"pr_number": pr_number}), created_at))
        db.commit()


def test_seed_rule_present():
    rule = next((r for r in al.SEED_RULES if r["name"] == "serial_pr_blocked"), None)
    assert rule is not None
    assert rule["metric"] == "serial_pr_blocked"
    assert rule["level"] == "user"
    assert float(rule["threshold"]) == 0.0
    assert rule["comparator"] == "gt"
    assert int(rule["for_sec"]) > 0


def test_seed_rules_idempotent_for_serial_pr_blocked():
    al.seed_rules()
    al.seed_rules()
    with db_lock:
        n = db.cursor().execute(
            "SELECT COUNT(*) FROM obs_alert_rules WHERE name='serial_pr_blocked'").fetchone()[0]
    assert int(n) == 1


def test_repo_metrics_include_serial_pr_blocked(monkeypatch):
    monkeypatch.delenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", raising=False)
    _insert_opened(101, _iso(time.time() - 5 * 3600))
    m = al._repo_metrics()
    assert m[RK]["serial_pr_blocked"] == 1.0

    # 超时解除串行开启 → 指标归 0（已 firing 事件随后走 resolved）
    monkeypatch.setenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", "1")
    m2 = al._repo_metrics()
    assert m2[RK]["serial_pr_blocked"] == 0.0

def test_repo_metrics_carry_issue_and_reason_detail(monkeypatch):
    """告警明细含 issue 号与阻塞原因（Spec Required #2）。"""
    monkeypatch.delenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", raising=False)
    _insert_opened(101, _iso(time.time() - 5 * 3600), issue_id="#900")
    m = al._repo_metrics()
    detail = m[RK]["_serial_pr_detail"]
    assert detail and detail[0]["issue_id"] == "#900"
    assert detail[0]["reason"] == "pr_pending_review"
    text = al._serial_pr_detail_text(m, RK)
    assert "issue=#900" in text
    assert "pr_pending_review" in text


def test_repo_metrics_carry_max_age_hours(monkeypatch):
    """Issue #6704：阻塞年龄派生指标（供 24h/72h/7d 分级规则求值）。"""
    monkeypatch.delenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", raising=False)
    _insert_opened(102, _iso(time.time() - 30 * 3600))
    m = al._repo_metrics()
    assert m[RK]["serial_pr_max_age_hours"] == 30.0

    # 超时解除串行开启 → 年龄指标一并归 0（分级规则随后走 resolved）
    monkeypatch.setenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", "1")
    m2 = al._repo_metrics()
    assert m2[RK]["serial_pr_max_age_hours"] == 0.0
