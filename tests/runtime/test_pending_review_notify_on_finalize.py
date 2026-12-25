"""待审核通知：末节点全绿收口必须主动触达用户。

全绿收口只写 status/stage 不进任何通知通道时，结论里带阻塞
（如「部署未完全成功：公网访问地址未生成」）的单会静默躺在待审核列。
本用例覆盖该路径的通知调度与幂等。
"""
import json
import os
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock          # noqa: E402
from src.api.db_setup import init_database                  # noqa: E402

_REPO = "gitcode:org/notifygate"
_NUM = 9701
_IDENT = "IKTVZQ"

_ALL_COMPLETED = {"vod": "completed", "issue": "completed", "coding": "completed",
                  "qa": "completed", "sre": "completed"}

_LAST_CFG = {"nodes": [
    {"id": "vod", "next": "issue"}, {"id": "issue", "next": "coding"},
    {"id": "coding", "next": "qa"}, {"id": "qa", "next": "sre"},
    {"id": "sre", "next": "done"},
]}

_CONCLUSION = "部署未完全成功：公网访问地址因临时通道配额已满无法生成"


def setup_module():
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name, webhook_id, bot_gitcode_token) "
            "VALUES (?,?,?,?,?,?)",
            (_REPO, "org", "notifygate", "org/notifygate", 1, "bot_notifygate_token"))
        db.commit()


def teardown_module():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (_REPO,))
        db.commit()


def _seed(status="processing", stage="sre"):
    from src.api.session_store import set_issue_stage
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (_REPO,))
        c.execute(
            "INSERT OR REPLACE INTO issue (user_id, assignee, repo_key, issue_number, status, "
            "completed_at, completed_reason) VALUES (0, '', ?, ?, ?, NULL, NULL)",
            (_REPO, _NUM, status))
        for _ag, _st in _ALL_COMPLETED.items():
            c.execute(
                "INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, "
                "structured_output, payload) VALUES (?,?,?,?,?,?,?)",
                (_REPO, f"#{_NUM}", "pull_request_merged", _ag, _st,
                 json.dumps({"conclusion": _CONCLUSION}, ensure_ascii=False),
                 json.dumps({"pull_request": {"number": 1}})))
        db.commit()
    set_issue_stage(_REPO, f"#{_NUM}", stage, stage)


def _finalize_with_notify_spy(calls, issue_number=_NUM):
    """跑一次收口，把通知调度替换成记录器（只替换 core 侧调用点）。"""
    import src.domains.runtime.issues_center as _ic_core

    def _spy(repo_key, issue_number, review_points="", references=""):
        calls.append((repo_key, issue_number, review_points, references))

    with patch("src.domains.mgmt.pipeline_config.get_pipeline_config", return_value=_LAST_CFG), \
            patch.object(_ic_core, "_schedule_pending_review_notify", _spy):
        return _ic_core.finalize_issue_to_pending_review(_REPO, f"#{issue_number}", "sre", source="test")


def _seed_ident(status="processing", stage="sre"):
    """按 gitee 字符串 ident 建档与落事件（events.issue_id='#IK*'）。"""
    from src.api.session_store import set_issue_stage
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (_REPO,))
        c.execute(
            "INSERT OR REPLACE INTO issue (user_id, assignee, repo_key, issue_number, status, "
            "completed_at, completed_reason) VALUES (0, '', ?, ?, ?, NULL, NULL)",
            (_REPO, _IDENT, status))
        for _ag, _st in _ALL_COMPLETED.items():
            c.execute(
                "INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, "
                "structured_output, payload) VALUES (?,?,?,?,?,?,?)",
                (_REPO, f"#{_IDENT}", "pull_request_merged", _ag, _st,
                 json.dumps({"conclusion": _CONCLUSION}, ensure_ascii=False),
                 json.dumps({"pull_request": {"number": 1}})))
        db.commit()
    set_issue_stage(_REPO, f"#{_IDENT}", stage, stage)


def test_finalize_schedules_pending_review_notify_with_conclusion():
    _seed()
    calls = []
    _res = _finalize_with_notify_spy(calls)
    assert _res == "pending_review", _res
    assert len(calls) == 1, calls
    _repo, _num, _rp, _refs = calls[0]
    assert (_repo, _num) == (_REPO, _NUM)
    assert _rp == _CONCLUSION, _rp
    assert _refs == "PR #1", _refs


def test_finalize_schedules_notify_for_string_ident():
    """gitee 字符串 ident（IK*）流经收口：归一与投递走真实调度入口，不替换掉被测函数。"""
    _seed_ident()
    seen = {}

    def _targets(repo_key, issue_number):
        seen["repo"] = repo_key
        seen["num"] = issue_number
        return {"user_id": 1, "assignee": "", "title": "", "conv_id": "",
                "open_id": "ou_test", "ctx": None, "api": None, "cfg": {}}

    def _fire(coro):
        seen["fired"] = True
        coro.close()

    import src.domains.runtime.issues_center as _ic_core
    with patch("src.domains.mgmt.pipeline_config.get_pipeline_config", return_value=_LAST_CFG), \
            patch.object(_ic_core, "_resolve_issue_notify_targets", _targets), \
            patch.object(_ic_core, "_fire_notify_coro", _fire):
        _res = _ic_core.finalize_issue_to_pending_review(_REPO, f"#{_IDENT}", "sre", source="test")

    assert _res == "pending_review", _res
    # 归一后按原生 ident 透传给目标解析——改回 int() 会在这一步之前抛异常，
    # 两个断言同时变红
    assert seen.get("num") == _IDENT, seen
    assert seen.get("fired") is True, seen


def test_second_finalize_does_not_renotify():
    _seed()
    calls = []
    first = _finalize_with_notify_spy(calls)
    second = _finalize_with_notify_spy(calls)
    assert first == "pending_review", first
    assert second == "noop:pending_review", second
    assert len(calls) == 1, calls

def test_summary_takes_final_node_conclusion_not_later_events():
    """正文取末棒自己的结论：末节点之后更高 seq 的其它 agent 事件不得顶替。"""
    _seed()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, status, "
            "structured_output, payload) VALUES (?,?,?,?,?,?,?)",
            (_REPO, f"#{_NUM}", "a2a_event", "qa", "completed",
             json.dumps({"conclusion": "QA 复核：另一条非末棒结论"}, ensure_ascii=False),
             json.dumps({"pull_request": {"number": 9}})))
        db.commit()
    calls = []
    _res = _finalize_with_notify_spy(calls)
    assert _res == "pending_review", _res
    assert len(calls) == 1, calls
    _rp, _refs = calls[0][2], calls[0][3]
    assert _CONCLUSION in _rp, _rp
    assert "另一条非末棒结论" not in _rp, _rp
    assert _refs == "PR #1", _refs


def test_qa_gate_blocked_schedules_notify_once():
    """QA 门禁拦截同样要触达：命中 blocked 时调度一次，重复收口不再重发。"""
    _seed()
    calls = []

    def _spy(repo_key, issue_number, review_points="", references=""):
        calls.append((repo_key, issue_number, review_points, references))

    import src.domains.runtime.issues_center as _ic_core
    with patch("src.domains.mgmt.pipeline_config.get_pipeline_config", return_value=_LAST_CFG), \
            patch("src.domains.runtime.qa_gate.gate_or_annotate",
                  return_value={"blocked": True, "event_seq": 1}), \
            patch.object(_ic_core, "_schedule_pending_review_notify", _spy):
        first = _ic_core.finalize_issue_to_pending_review(_REPO, f"#{_NUM}", "sre", source="test")
        second = _ic_core.finalize_issue_to_pending_review(_REPO, f"#{_NUM}", "sre", source="test")

    assert first == "qa_failed_blocked", first
    # 第二次进入时 stage 已是 pending_review，不再属于「末节点收口」——无论返回什么，
    # 通知都不得重发
    assert second != "qa_failed_blocked", second
    assert len(calls) == 1, calls
    assert "QA 门禁" in calls[0][2], calls[0][2]


def test_qa_gate_blocked_notifies_even_if_stage_setter_fails():
    """stage 二次写失败不得吞掉这次通知：claim 已翻转，下一次不会再给它机会。"""
    _seed()
    calls = []

    def _spy(repo_key, issue_number, review_points="", references=""):
        calls.append((repo_key, issue_number, review_points, references))

    import src.domains.runtime.issues_center as _ic_core
    with patch("src.domains.mgmt.pipeline_config.get_pipeline_config", return_value=_LAST_CFG), \
            patch("src.domains.runtime.qa_gate.gate_or_annotate",
                  return_value={"blocked": True, "event_seq": 1}), \
            patch("src.api.session_store.set_issue_stage",
                  side_effect=RuntimeError("setter down")), \
            patch.object(_ic_core, "_schedule_pending_review_notify", _spy):
        _res = _ic_core.finalize_issue_to_pending_review(_REPO, f"#{_NUM}", "sre", source="test")

    assert _res == "qa_failed_blocked", _res
    assert len(calls) == 1, calls


def test_empty_conclusion_falls_back_to_fact_text():
    """末棒 completed 但没有结论：正文传事实文案，不传空串让包装器去补引导语。"""
    _seed()
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET structured_output=?, result=NULL, payload=? "
                  "WHERE repo_key=? AND agent_type='sre'",
                  ("{}", "{}", _REPO))
        db.commit()
    calls = []
    _res = _finalize_with_notify_spy(calls)
    assert _res == "pending_review", _res
    assert len(calls) == 1, calls
    assert calls[0][2] == "本次结论未能读取", calls[0][2]


def test_claim_failure_notifies_but_reports_stage_error():
    """claim 未落地（异常）时仍要通知，但返回值只认真实写入，不能报「已落库」。"""
    _seed()
    calls = []

    import src.domains.runtime.issues_center as _ic_core

    class _PoisonClaim:
        """只让 claim 的那条条件写抛异常，其它查询照常走真实连接。"""

        class _Cur:
            def __init__(self, cur):
                self._cur = cur

            def execute(self, sql, params=()):
                if sql.lstrip().upper().startswith("UPDATE ISSUE"):
                    raise RuntimeError("claim boom")
                return self._cur.execute(sql, params)

            def fetchone(self):
                return self._cur.fetchone()

            def fetchall(self):
                return self._cur.fetchall()

            @property
            def rowcount(self):
                return self._cur.rowcount

        def __init__(self, real):
            self._real = real

        def cursor(self):
            return self._Cur(self._real.cursor())

        def commit(self):
            return self._real.commit()

    def _spy(repo_key, issue_number, review_points="", references=""):
        calls.append((repo_key, issue_number, review_points, references))

    with patch("src.domains.mgmt.pipeline_config.get_pipeline_config", return_value=_LAST_CFG), \
            patch("src.domains.runtime.qa_gate.gate_or_annotate",
                  return_value={"blocked": True, "event_seq": 1}), \
            patch.object(_ic_core, "_rt_db", _PoisonClaim(_ic_core._rt_db)), \
            patch("src.api.session_store.set_issue_stage",
                  side_effect=RuntimeError("setter down")), \
            patch.object(_ic_core, "_schedule_pending_review_notify", _spy):
        _res = _ic_core.finalize_issue_to_pending_review(_REPO, f"#{_NUM}", "sre", source="test")

    assert len(calls) == 1, calls
    assert _res == "qa_failed_blocked_stage_error", _res
