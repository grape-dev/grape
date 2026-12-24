"""交接校验（handoff guard）判定单测：模拟数据覆盖三出口 + 全部 fail-open 分支。

这些用例不经过 HTTP——直接拿库里的模拟 issue/events/场景配置喂给
`check_task_handoff`，保证「判定逻辑本身」被验过（端点用例见
tests/runtime/test_handoff_complete_endpoint.py）。
"""

from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

from src.domains.runtime import handoff_guard as hg
from src.domains.runtime.event_store import append_event

REPO = "gitcode:ho/repo"

NODES_CODING_QA = [
    {"id": "vod", "tag": "vod", "next": "issue", "handoff": "a2a"},
    {"id": "issue", "tag": "issue", "next": "coding", "handoff": "a2a"},
    {"id": "coding", "tag": "coding", "next": "qa", "handoff": "a2a"},
    {"id": "qa", "tag": "qa", "next": "done", "handoff": "complete"},
]


def _fresh(scene_id: str, nodes=NODES_CODING_QA):
    """独立场景 + 独立 issue 号，避免 get_pipeline_config 的 (scene,repo) 缓存串用例。

    同时清掉本仓库遗留事件：判定会按 ``(repo_key, seq)`` 读 payload，用例复用固定
    ``event_seq`` 时不能读到上一个用例追加的事件。
    """
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id=?", (scene_id,))
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, nodes_json, is_active, repo_key) "
            "VALUES (?, ?, ?, 1, '')",
            (scene_id, scene_id, json.dumps(nodes, ensure_ascii=False)),
        )
        db.commit()


def _issue(scene_id: str, number: int, status: str = "processing"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO, str(number)))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, scene_id) "
            "VALUES (0, 'u', ?, ?, 't', ?, ?)",
            (REPO, str(number), status, scene_id),
        )
        db.commit()
    return number


def _task(number: int, agent_type: str = "coding", event_seq: int = 0,
          started_at: str = "2026-11-30T00:00:00+00:00"):
    return {
        "id": f"t-{number}-{agent_type}",
        "repo_key": REPO,
        "agent_type": agent_type,
        "issue_id": f"#{number}",
        "event_seq": event_seq,
        "started_at": started_at,
        "created_at": started_at,
    }


def _handoff_event(number: int, event_type: str = "a2a_event", status: str = "queued") -> int:
    return append_event(
        repo_key=REPO, event_type=event_type, agent_type="qa",
        payload={"issue_number": number}, status=status,
    )


# ---------------------------------------------------------------- 义务判定


def test_terminal_node_is_not_required():
    """handoff=complete 的末节点不要求交接（否则 auto_finalize 会 noop:pending_review）。"""
    scene = "scene-terminal"
    _fresh(scene)
    n = _issue(scene, 1001)
    rep = hg.check_task_handoff(_task(n, agent_type="qa"))
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "node_handoff_complete"
    assert rep["commands"] == [] and rep["guidance"] == ""


def test_node_next_done_with_a2a_is_not_required():
    """历史场景里 handoff=a2a 但 next=done：无法确定目标 → 不要求（fail-open）。"""
    scene = "scene-a2a-done"
    _fresh(scene, [{"id": "coding", "tag": "coding", "next": "done", "handoff": "a2a"}])
    n = _issue(scene, 1002)
    rep = hg.check_task_handoff(_task(n))
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "node_terminal"


def test_unresolved_node_is_fail_open():
    scene = "scene-unknown-node"
    _fresh(scene)
    n = _issue(scene, 1003)
    rep = hg.check_task_handoff(_task(n, agent_type="sre"))
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "node_unresolved"


def test_unresolved_target_base_sha_is_rejected():
    scene = "scene-base-unresolved"
    _fresh(scene)
    n = _issue(scene, 1004)
    seq = append_event(
        repo_key=REPO, event_type="a2a_event", agent_type="coding",
        payload={"issue_number": n, "target_base_sha_unresolved": True,
                 "target_base_sha_error": "vcs_unreachable"},
        status="failed")
    rep = hg.check_task_handoff(_task(n, event_seq=seq))
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "target_base_sha_unresolved"


def test_pr_subscription_and_autopilot_are_exempt():
    for ident in ("#pr_123_abc", "", "not-a-number-xx"):
        rep = hg.check_task_handoff({"id": "t", "repo_key": REPO,
                                     "agent_type": "qa", "issue_id": ident})
        assert rep["status"] == hg.STATUS_NOT_REQUIRED
        assert rep["reason"] == "no_issue_binding"


def test_missing_issue_row_is_exempt():
    scene = "scene-missing-issue"
    _fresh(scene)
    rep = hg.check_task_handoff(_task(999999))
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "issue_missing"


# ---------------------------------------------------------------- 三出口


def test_a2a_event_after_source_seq_is_ok():
    scene = "scene-a2a-ok"
    _fresh(scene)
    n = _issue(scene, 1010)
    base = _handoff_event(n, event_type="issue_opened", status="completed")
    _handoff_event(n, event_type="a2a_event", status="queued")   # 排队态也算已交
    rep = hg.check_task_handoff(_task(n, event_seq=base))
    assert rep["status"] == hg.STATUS_OK
    assert rep["reason"] == "a2a_event"


def test_only_historical_a2a_event_is_missing():
    """任务源事件之后的 a2a 才算本次交接；历史 a2a（seq 更小且时间更早）不得冒充。"""
    scene = "scene-a2a-history"
    _fresh(scene)
    n = _issue(scene, 1011)
    old = _handoff_event(n, event_type="a2a_event")
    with db_lock:
        db.cursor().execute("UPDATE events SET created_at='2020-01-01 00:00:00' WHERE seq=?",
                            (old,))
        db.commit()
    rep = hg.check_task_handoff(_task(n, event_seq=old,
                                      started_at="2026-11-30T00:00:00+00:00"))
    assert rep["status"] == hg.STATUS_MISSING


def test_cross_scene_handoff_counts_as_a2a():
    scene = "scene-cross"
    _fresh(scene)
    n = _issue(scene, 1012)
    base = _handoff_event(n, event_type="issue_opened", status="completed")
    _handoff_event(n, event_type="cross_scene_handoff", status="completed")
    rep = hg.check_task_handoff(_task(n, event_seq=base))
    assert rep["status"] == hg.STATUS_OK


def test_pending_review_and_awaiting_input_are_ok():
    for scene, status in (("scene-pending", "pending_review"),
                          ("scene-awaiting", "awaiting_input")):
        _fresh(scene)
        n = _issue(scene, 1013 if status == "pending_review" else 1014, status=status)
        rep = hg.check_task_handoff(_task(n))
        assert rep["status"] == hg.STATUS_OK
        assert rep["reason"] == f"issue_waiting:{status}"


def test_completed_issue_is_exempt():
    scene = "scene-done-issue"
    _fresh(scene)
    n = _issue(scene, 1015, status="completed")
    rep = hg.check_task_handoff(_task(n))
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "issue_terminal:completed"


def test_closed_issue_is_not_required(monkeypatch):
    """平台侧 state=closed（含 duplicate 归并关闭）视为终态，即使内部 status 仍 processing。"""
    scene = "scene-closed-issue"
    _fresh(scene)
    n = _issue(scene, 1016, status="processing")
    monkeypatch.setattr(hg, "_platform_issue_state", lambda repo, ident: "closed")
    rep = hg.check_task_handoff(_task(n, event_seq=1))
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "issue_closed"
    assert rep["commands"] == [] and rep["guidance"] == ""


def test_closed_issue_short_circuits_before_handoff_event_check(monkeypatch):
    """终态短路优先：closed Issue 即使没有交棒事件也不得进入 missing/告警。"""
    scene = "scene-closed-no-a2a"
    _fresh(scene)
    n = _issue(scene, 1017, status="processing")
    monkeypatch.setattr(hg, "_platform_issue_state", lambda repo, ident: "closed")
    rep = hg.check_task_handoff(_task(n, event_seq=0))
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "issue_closed"


def test_open_issue_without_handoff_still_alerts(monkeypatch):
    """open 且未交接仍照常判缺失（不因新增加 closed 分支而放宽真实停滞告警）。"""
    scene = "scene-open-missing"
    _fresh(scene)
    n = _issue(scene, 1018, status="processing")
    monkeypatch.setattr(hg, "_platform_issue_state", lambda repo, ident: "open")
    rep = hg.check_task_handoff(_task(n, event_seq=1))
    assert rep["status"] == hg.STATUS_MISSING
    assert rep["reason"] == "no_handoff"
    assert rep["target_agent"] == "qa"
    assert len(rep["commands"]) == 3


def test_platform_state_read_failure_keeps_obligation(monkeypatch):
    """平台态读失败（空串）不得误判为 closed；open 未交接的告警语义保持不变。"""
    scene = "scene-state-unknown"
    _fresh(scene)
    n = _issue(scene, 1019, status="processing")
    monkeypatch.setattr(hg, "_platform_issue_state", lambda repo, ident: "")
    rep = hg.check_task_handoff(_task(n, event_seq=1))
    assert rep["status"] == hg.STATUS_MISSING
    assert rep["reason"] == "no_handoff"


# ---------------------------------------------------------------- 缺交接报告


def test_missing_reports_three_exits_with_commands_and_guidance():
    scene = "scene-missing"
    _fresh(scene)
    n = _issue(scene, 1020)
    rep = hg.check_task_handoff(_task(n, event_seq=1))
    assert rep["status"] == hg.STATUS_MISSING
    assert rep["target_agent"] == "qa"
    assert rep["issue_number"] == n
    assert len(rep["commands"]) == 3
    assert "grape a2a handoff" in rep["commands"][0]
    assert '"agent":"<你判断的下一站>"' in rep["commands"][0]
    assert "grape issues pending-review" in rep["commands"][1]
    assert "grape issues awaiting-input" in rep["commands"][2]
    assert "由你判断" in rep["guidance"]
    assert "是否结束本单" in rep["guidance"]
    assert "现在不要结束本次会话" in rep["guidance"]


def test_missing_without_event_seq_uses_started_at_fallback():
    scene = "scene-fallback"
    _fresh(scene)
    n = _issue(scene, 1021)
    _handoff_event(n, event_type="a2a_event", status="completed")
    rep = hg.check_task_handoff(_task(n, event_seq=0,
                                      started_at="2020-01-01T00:00:00+00:00"))
    assert rep["status"] == hg.STATUS_OK
    assert rep["reason"] == "a2a_event_since_start"


def test_check_never_raises_on_db_failure(monkeypatch):
    """任何判定异常都必须 fail-open（不能把正常自报完成变成失败）。"""
    monkeypatch.setattr(hg, "_read_issue", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    rep = hg.check_task_handoff({"id": "t", "repo_key": REPO,
                                 "agent_type": "coding", "issue_id": "#1",
                                 "event_seq": 1})
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "error"


def test_repo_key_isolation():
    """同名 issue 号在别的 repo_key 下不构成证据/义务。"""
    scene = "scene-repo-iso"
    _fresh(scene)
    n = _issue(scene, 1022)
    task = _task(n, event_seq=1)
    task["repo_key"] = "gitcode:other/repo"
    rep = hg.check_task_handoff(task)
    assert rep["status"] == hg.STATUS_NOT_REQUIRED
    assert rep["reason"] == "issue_missing"


# ---------------------------------------------------------------- 终态自愈标记（Issue #7026）

RECOVERED = "HANDOFF_RECOVERED"


def _task_row(number: int, errors: list, status: str = "running"):
    tid = f"t-rec-{number}"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, prompt, status, issue_id, event_seq, started_at, errors) "
            "VALUES (?, 'sess', 0, ?, 'coding', 'p', ?, ?, 0, "
            "'2026-12-01T00:00:00+00:00', ?)",
            (tid, REPO, status, f"#{number}", json.dumps(errors, ensure_ascii=False)),
        )
        db.commit()
    task = _task(number)
    task["id"] = tid
    return task


def _task_errors(tid: str) -> list:
    with db_lock:
        raw = db.cursor().execute(
            "SELECT errors FROM agent_tasks WHERE id=?", (tid,)).fetchone()[0]
    return json.loads(raw) if raw else []


def test_recovered_prefilter_skips_check(monkeypatch):
    """errors 无 MISSING/ALERTED → 直接返回 False，不做交接判定（零成本预过滤）。"""
    scene = "scene-rec-prefilter"
    _fresh(scene)
    n = _issue(scene, 1030)
    task = _task_row(n, [{"error_code": "BUSINESS_ERR"}])
    monkeypatch.setattr(hg, "check_task_handoff",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("must not check")))
    assert hg.mark_handoff_recovered(task) is False


def test_recovered_written_when_final_handoff_ok():
    """终态 ok（issue_waiting）→ 写入 RECOVERED（from/attempt/at），原始条目保留。"""
    scene = "scene-rec-ok"
    _fresh(scene)
    n = _issue(scene, 1031, status="pending_review")
    task = _task_row(n, [
        {"error_code": "HANDOFF_MISSING", "attempt": 2},
        {"error_code": "HANDOFF_RESUME_SKIPPED", "reason": "session_busy"},
        {"error_code": "HANDOFF_RESUME", "attempt": 1, "source": "stream_end"},
    ])
    assert hg.mark_handoff_recovered(task) is True
    entries = _task_errors(task["id"])
    codes = [e.get("error_code") for e in entries]
    assert codes.count(RECOVERED) == 1
    recovered = next(e for e in entries if e.get("error_code") == RECOVERED)
    assert recovered["from"] == "issue_waiting:pending_review"
    assert recovered["attempt"] == 2
    assert recovered.get("at")
    # 原始 MISSING/RESUME 保留；SKIPPED 被终态事实取代
    assert "HANDOFF_MISSING" in codes and "HANDOFF_RESUME" in codes
    assert "HANDOFF_RESUME_SKIPPED" not in codes
    missing = next(e for e in entries if e.get("error_code") == "HANDOFF_MISSING")
    assert missing["attempt"] == 2


def test_recovered_not_written_for_not_required():
    """not_required（issue 已终态）不是交棒证据，不判自愈。"""
    scene = "scene-rec-notreq"
    _fresh(scene)
    n = _issue(scene, 1032, status="completed")
    task = _task_row(n, [{"error_code": "HANDOFF_MISSING", "attempt": 1}])
    assert hg.mark_handoff_recovered(task) is False
    assert RECOVERED not in [e.get("error_code") for e in _task_errors(task["id"])]


def test_recovered_not_written_on_fail_open(monkeypatch):
    """check 异常 fail-open（not_required/error）不得洗白真断链。"""
    scene = "scene-rec-failopen"
    _fresh(scene)
    n = _issue(scene, 1033)
    task = _task_row(n, [{"error_code": "HANDOFF_MISSING", "attempt": 1}])
    monkeypatch.setattr(hg, "check_task_handoff",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    assert hg.mark_handoff_recovered(task) is False
    assert RECOVERED not in [e.get("error_code") for e in _task_errors(task["id"])]


def test_recovered_idempotent_on_reentry():
    """已有 RECOVERED → 直接 True，不重复追加。"""
    scene = "scene-rec-idem"
    _fresh(scene)
    n = _issue(scene, 1034, status="pending_review")
    task = _task_row(n, [
        {"error_code": "HANDOFF_MISSING", "attempt": 1},
        {"error_code": RECOVERED, "from": "issue_waiting:pending_review", "attempt": 1},
    ])
    assert hg.mark_handoff_recovered(task) is True
    assert [e.get("error_code") for e in _task_errors(task["id"])].count(RECOVERED) == 1


def test_recovered_marker_never_raises():
    """任务行缺失等异常 → False，不抛（标记失败绝不阻断收尾）。"""
    assert hg.mark_handoff_recovered({"id": ""}) is False
    assert hg.mark_handoff_recovered({"id": "t-not-exist",
                                       "repo_key": REPO, "agent_type": "coding",
                                       "issue_id": "#99999"}) is False


def test_carry_codes_single_source():
    """pin 集合收敛为单一事实源，含 RECOVERED 五码。"""
    assert hg.HANDOFF_CARRY_CODES == frozenset({
        "HANDOFF_MISSING", "HANDOFF_ALERTED", "HANDOFF_RESUME",
        "HANDOFF_RESUME_SKIPPED", "HANDOFF_RECOVERED",
    })
    import inspect
    src = inspect.getsource(hg)
    assert src.count("HANDOFF_CARRY_CODES = frozenset(") == 1