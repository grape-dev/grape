"""Issue #6704：serial_pr_blocked 明细去重 / 年龄分级升级 / 人工放行回归。

覆盖验收口径：
1. 状态未变化不重复打印明细；每轮一条按仓聚合摘要；
2. 年龄跨越 24h/72h/7d 档位各触发一次 warning（阈值只升不降由年龄单调性保证）；
3. 指纹在解除阻塞时清理，再次阻塞重新打明细；
4. 人工放行：写入审计行、blocked 归 0、firing 事件收口、幂等；
5. GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT 开启后指标归 0（6274 已覆盖计数，此处覆盖年龄）。
"""
import json
import logging
import os
import sys
import time

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from src.domains.insight.observability import alerts as al  # noqa: E402
from src.domains.runtime import public as rt  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

RK = "gitcode:org/alert6704"
SERIAL_RULES = ("serial_pr_blocked", "serial_pr_max_age_24h",
                "serial_pr_max_age_72h", "serial_pr_max_age_168h")


def _purge():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM obs_alert_events WHERE repo_key=?", (RK,))
        for name in SERIAL_RULES:
            c.execute("DELETE FROM obs_alert_rules WHERE name=?", (name,))
        try:
            c.execute("DELETE FROM grape_t_serial_pr_releases WHERE repo_key=?", (RK,))
        except Exception:
            pass
        db.commit()
    al._SERIAL_PR_LOG_STATE.pop(RK, None)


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


def _insert_merged(pr_number, created_at):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, event_type, payload, created_at) VALUES (?,?,?,?)",
            (RK, "pull_request_merged",
             json.dumps({"pr_number": pr_number}), created_at))
        db.commit()


def _serial_records(records):
    return [r for r in records if r.getMessage().startswith("serial_pr_blocked")]


def test_seed_rules_for_age_tiers():
    by_name = {r["name"]: r for r in al.SEED_RULES if r["name"] in SERIAL_RULES}
    assert set(by_name) == set(SERIAL_RULES)
    assert by_name["serial_pr_max_age_24h"]["metric"] == "serial_pr_max_age_hours"
    assert by_name["serial_pr_max_age_24h"]["threshold"] == 24
    assert by_name["serial_pr_max_age_24h"]["severity"] == "warning"
    assert by_name["serial_pr_max_age_72h"]["threshold"] == 72
    assert by_name["serial_pr_max_age_72h"]["severity"] == "severe"
    assert by_name["serial_pr_max_age_168h"]["threshold"] == 168
    assert by_name["serial_pr_max_age_168h"]["severity"] == "critical"
    for r in by_name.values():
        if r["name"] != "serial_pr_blocked":
            assert r["comparator"] == "gte"
            assert int(r["for_sec"]) == 0
    # 阈值与常量口径一一对应
    assert al.SERIAL_PR_AGE_TIERS == (24.0, 72.0, 168.0)


def test_detail_log_dedup_on_stable_state(monkeypatch, caplog):
    """状态未变的轮次不再打印明细；每轮一条聚合摘要（Issue #6704 验收 1）。"""
    monkeypatch.delenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", raising=False)
    _insert_opened(201, _iso(time.time() - 5 * 3600), issue_id="#901")
    with caplog.at_level(logging.INFO, logger="devops-bot"):
        al._repo_metrics()
        al._repo_metrics()
        al._repo_metrics()
    details = [r for r in _serial_records(caplog.records)
               if r.getMessage().startswith("serial_pr_blocked:")]
    summaries = [r for r in _serial_records(caplog.records)
                 if r.getMessage().startswith("serial_pr_blocked_summary:")]
    assert len(details) == 1
    assert len(summaries) == 3
    assert f"repo={RK}" in details[0].getMessage()
    assert "oldest_age_hours=5.0" in summaries[0].getMessage()
    assert "blocked_repos=1" in summaries[0].getMessage()


def test_detail_log_warns_on_age_tier_crossing(monkeypatch, caplog):
    """年龄跨越 24h 档位打 warning，且只打一次（Issue #6704 验收 2）。"""
    monkeypatch.delenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", raising=False)
    _insert_opened(202, _iso(time.time() - 20 * 3600))
    with caplog.at_level(logging.INFO, logger="devops-bot"):
        al._repo_metrics()
    caplog.clear()

    # 仍在 24h 档内（20h→23h）：不重复打明细
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET created_at=? WHERE repo_key=? AND event_type="
                  "'pull_request_opened'", (_iso(time.time() - 23 * 3600), RK))
        db.commit()
    with caplog.at_level(logging.INFO, logger="devops-bot"):
        al._repo_metrics()
    details = [r for r in _serial_records(caplog.records)
               if r.getMessage().startswith("serial_pr_blocked:")]
    assert details == []      # 档内年龄变化（20h→23h）不重复打明细，摘要照常
    caplog.clear()
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET created_at=? WHERE repo_key=? AND event_type="
                  "'pull_request_opened'", (_iso(time.time() - 25 * 3600), RK))
        db.commit()
    with caplog.at_level(logging.INFO, logger="devops-bot"):
        al._repo_metrics()
        al._repo_metrics()
    warns = [r for r in _serial_records(caplog.records)
             if r.getMessage().startswith("serial_pr_blocked:")
             and r.levelno >= logging.WARNING]
    assert len(warns) == 1
    assert "oldest_age_hours=25" in warns[0].getMessage()


def test_fingerprint_cleared_when_unblocked(monkeypatch, caplog):
    """解除阻塞后指纹清理；再次阻塞重新打明细（Issue #6704 验收：指纹清理）。"""
    monkeypatch.delenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", raising=False)
    _insert_opened(203, _iso(time.time() - 5 * 3600))
    with caplog.at_level(logging.INFO, logger="devops-bot"):
        al._repo_metrics()
    caplog.clear()
    assert RK in al._SERIAL_PR_LOG_STATE

    _insert_merged(203, _iso(time.time()))
    with caplog.at_level(logging.INFO, logger="devops-bot"):
        m = al._repo_metrics()
    caplog.clear()
    assert m[RK]["serial_pr_blocked"] == 0.0
    assert RK not in al._SERIAL_PR_LOG_STATE

    # 再次阻塞 → 明细重新出现
    _insert_opened(204, _iso(time.time() - 6 * 3600))
    with caplog.at_level(logging.INFO, logger="devops-bot"):
        al._repo_metrics()
    details = [r for r in _serial_records(caplog.records)
               if r.getMessage().startswith("serial_pr_blocked:")]
    assert len(details) == 1


def test_max_age_tier_rule_fires_and_resolves(monkeypatch):
    """25h 阻塞触发 serial_pr_max_age_24h 事件；放行/解除后归 0 → resolved。"""
    monkeypatch.delenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", raising=False)
    _insert_opened(205, _iso(time.time() - 25 * 3600), issue_id="#905")
    al.seed_rules()
    stats = al.evaluate_rules()
    assert stats["metric_fired"] >= 1
    with db_lock:
        row = db.cursor().execute(
            "SELECT status, severity, value FROM obs_alert_events"
            " WHERE rule_name='serial_pr_max_age_24h' AND repo_key=?", (RK,)).fetchone()
    assert row and row[0] == "firing"
    assert row[1] == "warning"
    assert float(row[2]) == 25.0

    # 超时解除开启 → 年龄归 0 → 事件 resolved（GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT 策略）
    monkeypatch.setenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", "1")
    stats2 = al.evaluate_rules()
    assert stats2["metric_resolved"] >= 1
    with db_lock:
        st = db.cursor().execute(
            "SELECT status FROM obs_alert_events WHERE rule_name='serial_pr_max_age_24h'"
            " AND repo_key=?", (RK,)).fetchone()[0]
    assert st == "resolved"


def test_manual_release_excludes_pr_and_resolves_events(monkeypatch):
    """人工放行：审计行 + blocked 归 0 + firing 事件收口 + 幂等（Issue #6704 验收 3）。"""
    monkeypatch.delenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", raising=False)
    _insert_opened(206, _iso(time.time() - 30 * 3600), issue_id="#906")
    al.seed_rules()
    al.evaluate_rules()

    # 手工放一条 firing 的 serial_pr_blocked 事件（for_sec=1800 挡住了自动触发，
    # 放行收口路径对整个 SERIAL_PR_RULE_NAMES 家族生效）
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO obs_alert_events (rule_id, rule_name, level, severity, status,"
            " source, metric, value, threshold, dim_key, repo_key, first_fired_at,"
            " last_seen_at) VALUES ((SELECT id FROM obs_alert_rules WHERE name="
            "'serial_pr_blocked'),'serial_pr_blocked','user','warning','firing','monitor',"
            "'serial_pr_blocked',1,0,?,?,?,?)",
            (f"repo:{RK}", RK, _iso(time.time()), _iso(time.time())))
        db.commit()

    res = rt.serial_pr_manual_release(RK, 206, released_by="tester", reason="ops")
    assert res["ok"] is True
    assert res["blocked_before"] == 1
    assert res["blocked_after"] == 0

    # 审计行已写入且带操作人
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT released_by, reason FROM grape_t_serial_pr_releases"
                        " WHERE repo_key=? AND pr_number=206", (RK,)).fetchone()
    assert row == ("tester", "ops")

    # 指标归 0（明细 + 年龄派生）
    m = al._repo_metrics()
    assert m[RK]["serial_pr_blocked"] == 0.0
    assert m[RK]["serial_pr_max_age_hours"] == 0.0

    # firing 事件（含 24h 分级 + 手工插入的明细规则）一并收口
    n = al.resolve_serial_pr_events(RK)
    assert n >= 2
    with db_lock:
        c = db.cursor()
        rows = c.execute("SELECT rule_name, status FROM obs_alert_events"
                         " WHERE repo_key=? AND status='firing'", (RK,)).fetchall()
    assert rows == []

    # 幂等：TTL 内重复放行不重复写
    res2 = rt.serial_pr_manual_release(RK, 206)
    assert res2["ok"] is True and res2["already_released"] is True
    with db_lock:
        n2 = db.cursor().execute("SELECT COUNT(*) FROM grape_t_serial_pr_releases"
                                 " WHERE repo_key=? AND pr_number=206", (RK,)).fetchone()[0]
    assert int(n2) == 1


def test_manual_release_rejects_unblocked_pr(monkeypatch):
    """放行只接受当前被阻塞的 PR：未阻塞的 PR 拒绝且不落审计行（防审计表被污染）。"""
    monkeypatch.delenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", raising=False)
    res = rt.serial_pr_manual_release(RK, 299, released_by="tester")
    assert res["ok"] is False
    assert res["reason"] == "pr_not_blocked"
    with db_lock:
        n = db.cursor().execute("SELECT COUNT(*) FROM grape_t_serial_pr_releases"
                                " WHERE repo_key=? AND pr_number=299", (RK,)).fetchone()[0]
    assert int(n) == 0


def test_release_ttl_expiry_reblocks_and_reinserts(monkeypatch):
    """TTL 过期回归：过期后重新计阻塞、重新插行；幂等仅对 TTL 内的放行生效。"""
    monkeypatch.delenv("GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT", raising=False)
    _insert_opened(207, _iso(time.time() - 30 * 3600), issue_id="#907")
    res = rt.serial_pr_manual_release(RK, 207)
    assert res["ok"] is True and res["blocked_after"] == 0
    assert al._repo_metrics()[RK]["serial_pr_blocked"] == 0.0

    # 放行行 created_at 回拨到 TTL（默认 30 天）之外 → PR 重新计阻塞
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_serial_pr_releases SET created_at=?"
                  " WHERE repo_key=? AND pr_number=207",
                  (_iso(time.time() - 31 * 86400), RK))
        db.commit()
    assert al._repo_metrics()[RK]["serial_pr_blocked"] == 1.0

    # 重新放行：插入新审计行（幂等只对 TTL 内生效）
    res2 = rt.serial_pr_manual_release(RK, 207)
    assert res2["ok"] is True and res2["already_released"] is False
    with db_lock:
        n = db.cursor().execute("SELECT COUNT(*) FROM grape_t_serial_pr_releases"
                                " WHERE repo_key=? AND pr_number=207", (RK,)).fetchone()[0]
    assert int(n) == 2


def test_release_route_status_mapping(monkeypatch):
    """路由状态码：未阻塞 → 404；非法参数 → 400；写库失败 → 5xx（非 404）。"""
    from fastapi.testclient import TestClient
    from src.api.deps import require_org_member
    from src.api.main import app

    uid = 6704
    owner, _, name = RK.split(":", 1)[1].partition("/")
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_repos WHERE user_id=?", (uid,))
        c.execute("INSERT INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join)"
                  " VALUES (?,?,?,?,1,1)", (uid, RK, owner, name))
        db.commit()
    user = {"id": uid, "username": "u6704", "org_id": 0, "org_role": "owner"}
    app.dependency_overrides[require_org_member] = lambda: user
    try:
        with TestClient(app) as cli:
            url = "/api/obs/alerts/serial-pr/release"
            r = cli.post(url, json={"repo": "org/alert6704", "pr_number": 299})
            assert r.status_code == 404, r.text
            r = cli.post(url, json={"repo": "org/alert6704", "pr_number": 0})
            assert r.status_code == 400, r.text
            monkeypatch.setattr(rt, "serial_pr_manual_release",
                                lambda *a, **k: {"ok": False, "reason": "write_failed"})
            r = cli.post(url, json={"repo": "org/alert6704", "pr_number": 1})
            assert r.status_code == 500, r.text
    finally:
        app.dependency_overrides.pop(require_org_member, None)
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM user_repos WHERE user_id=?", (uid,))
            db.commit()
