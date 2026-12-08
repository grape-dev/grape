"""交接缺失检测（detect_no_handoff_tasks）单测：模拟数据覆盖真阳性与全部豁免。

判据只有一条硬边界「任务完成之后该 issue 再没有任何流水线事件」，
所以每个用例都是围绕这条边界构造的。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

from src.api import patrol
from src.domains.runtime.event_store import append_event

REPO = "gitcode:nh/repo"


def _wipe():
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "issue", "events"):
            c.execute(f"DELETE FROM {t} WHERE repo_key=?", (REPO,))
        db.commit()


def _task(tid: str, issue_number: int, minutes_ago: int = 30,
          status: str = "completed") -> str:
    done = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type,"
            " prompt, status, issue_id, self_reported, completed_at) "
            "VALUES (?, 's', 1, ?, 'coding', 'p', ?, ?, 1, ?)",
            (tid, REPO, status, f"#{issue_number}", done.strftime("%Y-%m-%d %H:%M:%S")))
        db.commit()
    return tid


def _issue(issue_number: int, status: str = "processing"):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
                  "VALUES (0, 'u', ?, ?, 't', ?)", (REPO, str(issue_number), status))
        db.commit()


def _find():
    return patrol.detect_no_handoff_tasks("", known=set())


def setup_function(_fn):
    _wipe()


def test_completed_task_with_dead_chain_is_reported():
    """完成 30 分钟、issue 还 processing、之后再无任何事件 → 报交接缺失。"""
    _issue(9001)
    _task("nh-1", 9001)
    out = _find()
    assert len(out) == 1
    f = out[0]
    assert f["kind"] == "broken_chain"
    assert json.loads(f["detail"])["reason"] == "no_handoff_evidence"
    assert f["issue_id"] == "#9001"


def test_chain_advanced_after_completion_is_exempt():
    """完成后又有 a2a 事件 = 链在推进，不报。"""
    _issue(9002)
    _task("nh-2", 9002)
    append_event(repo_key=REPO, event_type="a2a_event", agent_type="qa",
                 payload={"issue_number": 9002}, status="queued")
    assert _find() == []


def test_pending_review_issue_is_exempt():
    """挂待审核是合法出口，不报。"""
    _issue(9003, status="pending_review")
    _task("nh-3", 9003)
    assert _find() == []


def test_awaiting_input_issue_is_exempt():
    """挂待澄清同样是合法出口，不报（对应 PAUSED_ISSUE_STATUSES）。"""
    _issue(9004, status="awaiting_input")
    _task("nh-4", 9004)
    assert _find() == []


def test_structured_handoff_event_is_exempt():
    """结构化交棒（handoff:{task}:{agent} 幂等键）已发生 → 不报。"""
    _issue(9005)
    _task("nh-5", 9005)
    append_event(repo_key=REPO, event_type="a2a_event", agent_type="qa",
                 payload={"issue_number": 9005}, status="queued",
                 idempotency_key="handoff:nh-5:qa")
    assert _find() == []


def test_within_confirm_window_is_exempt():
    """刚完成（未过确认窗）不判，避免误报正在收尾的任务。"""
    _issue(9006)
    _task("nh-6", 9006, minutes_ago=1)
    assert _find() == []


def test_pr_subscription_chain_is_exempt():
    _issue(9007)
    _task("nh-7", 9007)
    with db_lock:
        db.cursor().execute("UPDATE agent_tasks SET issue_id='#pr_9007' WHERE id='nh-7'")
        db.commit()
    assert _find() == []


def test_already_recorded_finding_is_not_recounted():
    """已落库的 (broken_chain, task_id) 不再产出，避免同一条链重复告警。"""
    _issue(9008)
    tid = _task("nh-8", 9008)
    assert len(patrol.detect_no_handoff_tasks("", known={("broken_chain", tid)})) == 0


def test_missing_issue_row_is_not_reported():
    """issue 行不存在（子任务/已清理）时无从判定，宁可漏报不误报。"""
    _task("nh-9", 9009)
    assert _find() == []

def _set_result(tid: str, text: str):
    with db_lock:
        db.cursor().execute("UPDATE agent_tasks SET result_text=? WHERE id=?", (text, tid))
        db.commit()


def test_result_with_question_is_attributed_question_unanswered():
    """Issue #5453 形态②：结果含提问但 issue 未进 awaiting_input → question_unanswered。"""
    _issue(9010)
    tid = _task("nh-10", 9010)
    _set_result(tid, "我需要你确认：是否继续使用当前方案？")
    out = _find()
    assert len(out) == 1
    detail = json.loads(out[0]["detail"])
    assert detail["reason"] == "question_unanswered"
    assert "是否继续" in detail["question_text"]


def test_result_without_question_stays_no_handoff_evidence():
    _issue(9011)
    tid = _task("nh-11", 9011)
    _set_result(tid, "已完成实现并提交 PR，测试通过。")
    out = _find()
    detail = json.loads(out[0]["detail"])
    assert detail["reason"] == "no_handoff_evidence"
    assert "question_text" not in detail


def test_same_task_new_episode_is_rejudged():
    """Issue #5453 AC4：同任务 completed_at 变化=新停滞期，已知集不得整条短路。"""
    _issue(9012)
    tid = _task("nh-12", 9012)
    first = _find()
    assert len(first) == 1
    episode = json.loads(first[0]["detail"])["completed_at"]
    known = {("broken_chain", tid)}
    same = patrol.detect_no_handoff_tasks(
        "", known=known,
        known_episodes={("broken_chain", tid): {episode}})
    assert same == []
    newer = patrol.detect_no_handoff_tasks(
        "", known=known,
        known_episodes={("broken_chain", tid): {"2000-01-01T00:00:00"}})
    assert len(newer) == 1
    assert json.loads(newer[0]["detail"])["completed_at"] == episode
