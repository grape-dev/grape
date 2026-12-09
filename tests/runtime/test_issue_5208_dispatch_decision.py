# -*- coding: utf-8 -*-
"""Issue #5208 回归：派发判定明细 + 原因码拆分 + 阈值单一来源。

覆盖（对应 Spec 验收）：
1. 心跳正常、failure_rate=1.0、consecutive_failures 超阈值 → reason_code
   `engine_failure_rate_exceeded`（不是 engine_offline），错误体逐引擎含
   health_score/failure_rate/consecutive_failures/阈值/命中规则/gap。
2. 心跳真实超时（last_seen 超阈值）→ `engine_offline`，带 last_seen_at 与超时阈值。
3. 全部候选离线才出现「全部离线」措辞；心跳正常但被健康/失败率拒绝时不出现。
4. 场景编辑页 engine-status 条目与错误体共用同一阈值来源（threshold_source）。
"""
import os
import sys
import uuid
from datetime import datetime, timezone, timedelta

import pytest

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

_PREFIX = "i5208-rt-"


@pytest.fixture()
def engines():
    from src.kernel.session_manager import db, db_lock

    tag = uuid.uuid4().hex[:6]
    now = datetime.now(timezone.utc)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_health_scores WHERE runtime_id IN "
                  "(SELECT id FROM agent_runtimes WHERE name LIKE ?)", (_PREFIX + tag + "%",))
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (_PREFIX + tag + "%",))
        # 心跳正常但失败率高：online、last_seen 新鲜；cf=5 达到上限。
        c.execute("INSERT INTO agent_runtimes "
                  "(name, display_name, credential_id, status, healthy, installed, last_seen_at) "
                  "VALUES (?, '高失败率引擎', 1, 'online', 1, 1, ?)",
                  (_PREFIX + tag + "-bad", now.isoformat()))
        # 心跳真实超时：online 但 last_seen 很早。
        c.execute("INSERT INTO agent_runtimes "
                  "(name, display_name, credential_id, status, healthy, installed, last_seen_at) "
                  "VALUES (?, '心跳超时引擎', 1, 'online', 1, 1, ?)",
                  (_PREFIX + tag + "-offline",
                   (now - timedelta(seconds=3600)).isoformat()))
        # 心跳/健康分/失败率全达标：用于验证「达标却被下游门槛拦截」不误报门槛不足。
        c.execute("INSERT INTO agent_runtimes "
                  "(name, display_name, credential_id, status, healthy, installed, last_seen_at) "
                  "VALUES (?, '健康引擎', 1, 'online', 1, 1, ?)",
                  (_PREFIX + tag + "-good", now.isoformat()))
        db.commit()
        c.execute("SELECT id, name FROM agent_runtimes WHERE name LIKE ?",
                  (_PREFIX + tag + "%",))
        rows = {r[1]: r[0] for r in c.fetchall()}
        for _key, _rid in rows.items():
            if _key.endswith("-good"):
                c.execute("INSERT OR REPLACE INTO runtime_health_scores "
                          "(runtime_id, health_score, total_tasks, failed_tasks, completed_tasks, "
                          "consecutive_failures, failure_rate, last_status, window_days, updated_at) "
                          "VALUES (?, 90, 10, 0, 10, 0, 0.0, 'completed', 7, ?)",
                          (_rid, now.isoformat()))
                continue
            c.execute("INSERT OR REPLACE INTO runtime_health_scores "
                      "(runtime_id, health_score, total_tasks, failed_tasks, completed_tasks, "
                      "consecutive_failures, failure_rate, last_status, window_days, updated_at) "
                      "VALUES (?, 90, 10, 10, 0, 5, 1.0, 'failed', 7, ?)",
                      (_rid, now.isoformat()))
        db.commit()
    yield {"bad": rows[_PREFIX + tag + "-bad"], "offline": rows[_PREFIX + tag + "-offline"],
           "good": rows[_PREFIX + tag + "-good"]}
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_health_scores WHERE runtime_id IN "
                  "(SELECT id FROM agent_runtimes WHERE name LIKE ?)", (_PREFIX + tag + "%",))
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (_PREFIX + tag + "%",))
        db.commit()


def test_thresholds_single_source():
    from src.domains.runtime.engine.dispatch_decision import dispatch_thresholds
    th = dispatch_thresholds()
    assert th["health_score"] == 30
    assert th["max_consecutive_failures"] == 5
    assert th["min_samples"] == 5
    assert th["heartbeat_stale_seconds"] > 0
    assert "health_scorer" in th["source"]


def test_high_failure_rate_not_reported_as_offline(engines):
    from src.domains.runtime.engine.dispatch_decision import (
        build_dispatch_failure_detail, evaluate_engine_dispatch)
    rid = engines["bad"]
    dec = evaluate_engine_dispatch(rid)
    assert dec["reachable"] is True
    assert dec["heartbeat"]["overdue"] is False
    assert dec["health_score"] == 90
    assert dec["failure_rate"] == 1.0
    assert dec["consecutive_failures"] == 5
    assert dec["eligible"] is False
    assert dec["reason_code"] == "engine_failure_rate_exceeded"
    assert "engine_offline" not in dec["reason_codes"]
    rule = dec["matched_rules"][0]
    assert rule["rule"] == "consecutive_failures"
    assert rule["actual"] == 5 and rule["threshold"] == 5

    detail = build_dispatch_failure_detail([rid], scene_id="s1", agent_type="sre")
    assert detail["all_offline"] is False
    assert "全部离线" not in detail["summary"]
    assert detail["candidates"][0]["engine_id"] == rid
    assert "failure_rate=1.0" in detail["detail"]
    assert "health_score=90" in detail["detail"]


def test_real_heartbeat_timeout_reports_offline(engines):
    from src.domains.runtime.engine.dispatch_decision import build_dispatch_failure_detail
    rid = engines["offline"]
    detail = build_dispatch_failure_detail([rid], scene_id="s1", agent_type="sre")
    cand = detail["candidates"][0]
    assert cand["reason_code"] == "engine_offline"
    assert cand["heartbeat"]["overdue"] is True
    assert cand["heartbeat"]["last_seen_at"]
    assert cand["heartbeat"]["timeout_seconds"] > 0
    assert detail["all_offline"] is True
    assert "全部离线" in detail["summary"]


def test_mixed_candidates_not_all_offline(engines):
    from src.domains.runtime.engine.dispatch_decision import build_dispatch_failure_detail
    detail = build_dispatch_failure_detail(
        [engines["bad"], engines["offline"]], scene_id="s1", agent_type="sre")
    assert detail["all_offline"] is False
    assert "全部离线" not in detail["summary"]
    assert "engine_offline" in detail["reason_codes"]
    assert "engine_failure_rate_exceeded" in detail["reason_codes"]


def test_eligible_engine_does_not_claim_threshold_or_offline(engines):
    """达标引擎仍被下游门槛拦截时，不得误报「全部离线」或「门槛不足」。"""
    from src.domains.runtime.engine.dispatch_decision import build_dispatch_failure_detail
    detail = build_dispatch_failure_detail([engines["good"]], scene_id="s1", agent_type="sre")
    cand = detail["candidates"][0]
    assert cand["eligible"] is True
    assert cand["reason_code"] == "eligible"
    assert detail["all_offline"] is False
    assert "全部离线" not in detail["summary"]
    assert "门槛不足" not in detail["summary"]
    assert "心跳/健康分均达标" in detail["summary"]


def test_scene_status_entry_shares_thresholds_and_gap(engines):
    from src.domains.mgmt.routes.scenes import _engine_health_entry
    entry = _engine_health_entry(engines["bad"], "sre")
    assert entry["reason_code"] == "engine_failure_rate_exceeded"
    assert entry["failure_rate"] == 1.0
    assert entry["consecutive_failures"] == 5
    assert entry["consecutive_threshold"] == 5
    assert entry["health_threshold"] == 30
    assert "threshold" in entry["reason"] or "阈值" in entry["reason"]
    assert entry["threshold_source"]