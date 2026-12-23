"""Issue #6475 回归：派发可用性判定 + engine_unavailable 结构化错误 + 兜底终态收敛。

复现 seq=202435 同类形态：引擎心跳在线，但旧健康档残留低分被当成不可用；以及
派发失败落下的 0 秒 failed 快照在同一事件被兜底执行成功后仍与成功 event 并存。
"""
import json
import os
import sys
import uuid
from datetime import datetime, timezone, timedelta

import pytest

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.runtime.engine import health_scorer  # noqa: E402

_PREFIX = "i6475-rt-"
REPO = "gitcode:owner/test-issue-6475"


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture()
def engines():
    tag = uuid.uuid4().hex[:6]
    online_rid = offline_rid = 0
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO agent_runtimes "
                  "(name, display_name, credential_id, status, healthy, installed, "
                  "last_seen_at) VALUES (?, '在线引擎', 1, 'online', 1, 1, ?)",
                  (_PREFIX + tag + "-online", _now().isoformat()))
        online_rid = c.lastrowid
        c.execute("INSERT INTO agent_runtimes "
                  "(name, display_name, credential_id, status, healthy, installed, "
                  "last_seen_at) VALUES (?, '失联引擎', 1, 'online', 1, 1, ?)",
                  (_PREFIX + tag + "-offline",
                   (_now() - timedelta(seconds=3600)).isoformat()))
        offline_rid = c.lastrowid
        # 在线引擎：旧健康档残留 0 分（上次心跳失联时被强制 0）且已过期，
        # 心跳现已恢复——派发不得拿这条过期 0 分拒派。
        c.execute("INSERT OR REPLACE INTO runtime_health_scores "
                  "(runtime_id, health_score, total_tasks, failed_tasks, completed_tasks, "
                  "consecutive_failures, failure_rate, last_status, window_days, updated_at) "
                  "VALUES (?, 0, 0, 0, 0, 0, 0.0, 'failed', 7, ?)",
                  (online_rid, (_now() - timedelta(hours=1)).isoformat()))
        # 失联引擎：档内分数很高，但心跳超时。
        c.execute("INSERT OR REPLACE INTO runtime_health_scores "
                  "(runtime_id, health_score, total_tasks, failed_tasks, completed_tasks, "
                  "consecutive_failures, failure_rate, last_status, window_days, updated_at) "
                  "VALUES (?, 100, 10, 0, 10, 0, 0.0, 'completed', 7, ?)",
                  (offline_rid, _now().isoformat()))
        db.commit()
    yield {"online": online_rid, "offline": offline_rid}
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_health_scores WHERE runtime_id IN (?, ?)",
                  (online_rid, offline_rid))
        c.execute("DELETE FROM agent_runtimes WHERE id IN (?, ?)",
                  (online_rid, offline_rid))
        db.commit()


def test_online_engine_with_stale_zero_score_is_healthy(engines):
    """心跳在线时，旧档残留 0 分不得继续把引擎判成不可用（seq=202435 根因）。"""
    rid = engines["online"]
    assert health_scorer.is_healthy(rid) is True
    # 现算后档内分数已按当前心跳/统计回升。
    data = health_scorer.get_health_score(rid, force_refresh=True)
    assert data["heartbeat_alive"] is True
    assert int(data["health_score"]) >= health_scorer._HEALTH_THRESHOLD


def test_offline_engine_not_healthy_even_with_high_score(engines):
    """可用性 = 心跳存活 AND 健康分达标：分数再高，心跳超时也不可用。"""
    assert health_scorer.is_healthy(engines["offline"]) is False


def test_fresh_low_score_engine_stays_unhealthy(engines):
    """新鲜落表的低分仍是写侧真实结论（如任务刚失败），不被心跳在线推翻。"""
    rid = engines["online"]
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE runtime_health_scores SET health_score=0, updated_at=? "
                  "WHERE runtime_id=?", (_now().isoformat(), rid))
        db.commit()
    health_scorer._cache.clear()
    assert health_scorer.is_healthy(rid) is False


def test_engine_unavailable_errors_carry_candidates_and_reasons(engines):
    """engine_unavailable 的 errors 必须列出候选 runtime 与各自排除原因。"""
    from src.domains.runtime.engine.dispatch_decision import (
        build_dispatch_failure_detail, build_engine_unavailable_errors)
    rid = engines["offline"]
    detail = build_dispatch_failure_detail([rid], scene_id="s6475", agent_type="sre")
    raw = build_engine_unavailable_errors(detail)
    parsed = json.loads(raw)
    assert isinstance(parsed, list) and len(parsed) == 2
    structured = parsed[1]
    assert structured["error_code"] == "engine_unavailable"
    cand = structured["candidates"][0]
    assert cand["runtime_id"] == rid
    assert cand["reason_code"] == "engine_offline"


def _clean_repo():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,))
        db.commit()


def test_create_failed_task_persists_structured_errors(engines):
    """失败快照 errors 落结构化候选判定，而非只有一句笼统文案。"""
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.runtime.engine.dispatch_decision import build_dispatch_failure_detail
    _clean_repo()
    seq = 96475
    detail = build_dispatch_failure_detail([engines["offline"]], scene_id="s6475",
                                           agent_type="sre")
    try:
        ep._create_failed_task(REPO, seq, "sre", "opencode", "sre", skill_path="",
                               skill_id=0, evt={"type": "issue_opened", "issue_id": "#6475"},
                               issue_id="#6475", runtime_id=0,
                               failure_detail=detail)
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT errors, completed_at, created_at FROM agent_tasks "
                "WHERE repo_key=? AND event_seq=?", (REPO, seq)).fetchone()
        assert row is not None
        parsed = json.loads(row[0])
        assert any(isinstance(e, dict) and e.get("error_code") == "engine_unavailable"
                   for e in parsed)
        structured = next(e for e in parsed if isinstance(e, dict)
                          and e.get("error_code") == "engine_unavailable")
        assert structured["candidates"][0]["runtime_id"] == engines["offline"]
    finally:
        _clean_repo()


def test_compensation_dispatched_reconciles_failed_snapshot(engines):
    """兜底成功后回写原 failed 快照为 superseded 终态，消除失败/成功并存。"""
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.runtime.engine.a2a_dispatch_compensate import (
        record_compensation_outcome)
    from src.kernel.task_states import SUPERSEDED_ERROR_CODE, SUPERSEDED_TASK_STATUS
    _clean_repo()
    seq = 96476
    try:
        ep._create_failed_task(REPO, seq, "sre", "opencode", "sre", skill_path="",
                               skill_id=0, evt={"type": "issue_opened", "issue_id": "#6476"},
                               issue_id="#6476", runtime_id=0)
        record_compensation_outcome(seq, "dispatched")
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT status, errors FROM agent_tasks WHERE repo_key=? AND event_seq=?",
                (REPO, seq)).fetchone()
        assert row is not None
        assert row[0] == SUPERSEDED_TASK_STATUS
        parsed = json.loads(row[1])
        assert any(isinstance(e, dict) and e.get("error_code") == SUPERSEDED_ERROR_CODE
                   for e in parsed)
    finally:
        _clean_repo()


def test_compensation_failed_keeps_failed_snapshot(engines):
    """补偿未成功不得改判失败快照（只有兜底成功才收敛终态）。"""
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.runtime.engine.a2a_dispatch_compensate import (
        record_compensation_outcome)
    _clean_repo()
    seq = 96477
    try:
        ep._create_failed_task(REPO, seq, "sre", "opencode", "sre", skill_path="",
                               skill_id=0, evt={"type": "issue_opened", "issue_id": "#6477"},
                               issue_id="#6477", runtime_id=0)
        record_compensation_outcome(seq, "failed", error="still unavailable")
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT status FROM agent_tasks WHERE repo_key=? AND event_seq=?",
                (REPO, seq)).fetchone()
        assert row is not None and row[0] == "failed"
    finally:
        _clean_repo()