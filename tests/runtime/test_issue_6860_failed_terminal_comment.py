"""Issue #6860：failed 终态需求的普通评论分型 + 自动恢复 / 人工提示回归。

覆盖可重试分型、业务侧分型、failure_info 为空、cancelled 回归、bot 自回声回归，
以及同节点 10 分钟防抖与 24h 自动恢复上限。
"""
import json
import time

import pytest

from src.kernel.session_manager import db, db_lock

RK = "gitcode:test/issue6860"
NUM = 686001
ISSUE_ID = f"#{NUM}"
REPO = "test/issue6860"


def _clean():
    with db_lock:
        c = db.cursor()
        for table in ("events", "event_skipped", "issue", "agent_tasks",
                      "event_active_guard"):
            c.execute(f"DELETE FROM {table} WHERE repo_key=?", (RK,))
        db.commit()


def _seed_issue(status="failed", stage="coding", owner="coding"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (RK, NUM))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage, owner_agent) VALUES (?,?,?,?,?,?,?,?,?)",
            ("0", "", RK, NUM, "failed 评论分型", "d", status, stage, owner))
        db.commit()


def _seed_completed_event(agent="coding"):
    from src.domains.runtime.event_store import append_event
    append_event(RK, "a2a_event", title=agent, issue_id=ISSUE_ID,
                 agent_type=agent, status="completed", payload={})


def _seed_failed_event(failure_info, node="qa", agent="qa"):
    from src.domains.runtime.event_store import append_event
    seq = append_event(RK, "a2a_event", title=agent, issue_id=ISSUE_ID,
                       agent_type=agent, status="failed", payload={})
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET failure_info=?, failed_node=? WHERE seq=?",
                  (json.dumps(failure_info, ensure_ascii=False), node, seq))
        db.commit()
    return seq


def _issue_status_stage():
    with db_lock:
        return db.cursor().execute(
            "SELECT status, stage FROM issue WHERE repo_key=? AND issue_number=?",
            (RK, NUM)).fetchone()


def _comment_payload(note="补充需求细节", username="realuser6860"):
    return {
        "object_kind": "note",
        "project": {"path_with_namespace": REPO},
        "object_attributes": {"noteable_type": "Issue", "iid": NUM,
                              "note": note, "id": NUM + 99},
        "issue": {"iid": NUM, "number": NUM},
        "user": {"username": username},
    }


class _Harness:
    def __init__(self):
        self.dispatches = []
        self.comments = []

    def install(self, monkeypatch):
        harness = self
        import src.domains.mgmt.public as pub
        import src.domains.runtime.pipeline.event_pipeline as ep

        def _urlopen(req, timeout=0):
            harness.dispatches.append(json.loads(req.data.decode()))

            class _Resp:
                def read(self):
                    return b"{}"

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            return _Resp()

        monkeypatch.setattr("urllib.request.urlopen", _urlopen)
        monkeypatch.setattr(
            "src.domains.runtime.a2a_dispatch.run_a2a_dispatch",
            lambda repo_key, seq, agent, evt, **kw: {"status": "ok", "seq": seq})
        monkeypatch.setattr(ep, "resolve_skill_from_pipeline", lambda *a, **k: "qa-cli")
        monkeypatch.setattr(pub, "get_repo_token_with_refresh", lambda rk: "tok")
        monkeypatch.setattr("src.kernel.repo_key.from_repo_key", lambda rk: REPO)
        monkeypatch.setattr(
            ep, "post_issue_comment_ledgered",
            lambda repo, num, body, tok, repo_key="", origin_task="":
            harness.comments.append(body) or True)

    def run_comment(self, note="补充需求细节", username="realuser6860"):
        from src.domains.runtime.pipeline.event_pipeline import run_pipeline
        raw = json.dumps(_comment_payload(note, username)).encode()
        return run_pipeline(raw, {"X-GitCode-Event": "Note Hook"},
                            account=REPO, repo_key_override=REPO)


@pytest.fixture(autouse=True)
def _setup():
    _clean()
    yield
    _clean()


def _pending():
    from src.domains.runtime.engine.terminal_replay import (
        list_pending_terminal_comments,
    )
    return list_pending_terminal_comments(RK, ISSUE_ID)


def _a2a_event_count():
    with db_lock:
        row = db.cursor().execute(
            "SELECT COUNT(*) FROM events WHERE repo_key=? AND event_type='a2a_event'",
            (RK,)).fetchone()
    return int(row[0] or 0)


class TestRetryableTriage:
    def test_timeout_failure_comment_auto_resumes_once(self, monkeypatch):
        _seed_issue(status="failed")
        _seed_completed_event()
        _seed_failed_event({"root_cause": "timeout", "phase": "timeout",
                            "error_type": "TimeoutError", "message": "task timeout"},
                           node="qa")
        h = _Harness()
        h.install(monkeypatch)
        before = _a2a_event_count()

        res = h.run_comment()

        assert res.get("skipped") == "issue_terminal_pending"
        status, stage = _issue_status_stage()
        assert status == "processing"
        assert stage == "qa"
        assert [d["agent"] for d in h.dispatches] == ["qa"]
        assert _a2a_event_count() > before
        assert _pending() == []
        assert h.comments and "自动恢复" in h.comments[0]
        assert "第 1 次自动重试" in h.comments[0]
        assert "qa" in h.comments[0]

    def test_multistage_resume_redispatches_failed_node(self, monkeypatch):
        _seed_issue(status="failed")
        for agent in ("vod", "issue", "coding"):
            _seed_completed_event(agent)
        _seed_failed_event({"root_cause": "timeout", "phase": "timeout",
                            "error_type": "TimeoutError"}, node="qa")
        h = _Harness()
        h.install(monkeypatch)

        res = h.run_comment()

        assert res.get("skipped") == "issue_terminal_pending"
        assert _issue_status_stage() == ("processing", "qa")
        assert [d["agent"] for d in h.dispatches] == ["qa"]


class TestBusinessTriage:
    def test_unrelated_output_does_not_auto_resume(self, monkeypatch):
        _seed_issue(status="failed")
        _seed_completed_event()
        _seed_failed_event({"error_code": "RESULT_UNRELATED_OUTPUT",
                            "error_type": "ResultValidityBlocked",
                            "phase": "completion_gate",
                            "failure_category": "result_blocked",
                            "message": "result unrelated"}, node="qa")
        h = _Harness()
        h.install(monkeypatch)
        before = _a2a_event_count()

        res = h.run_comment()

        assert res.get("skipped") == "issue_terminal_pending"
        assert _issue_status_stage() == ("failed", "coding")
        assert _a2a_event_count() == before
        assert len(_pending()) == 1
        assert h.comments and "需人工确认后恢复" in h.comments[0]
        assert "1 条评论待恢复后补投" in h.comments[0]


class TestEmptyFailureInfo:
    def test_missing_failure_info_falls_to_manual(self, monkeypatch):
        _seed_issue(status="failed")
        _seed_completed_event()
        h = _Harness()
        h.install(monkeypatch)
        before = _a2a_event_count()

        h.run_comment()

        assert _issue_status_stage() == ("failed", "coding")
        assert _a2a_event_count() == before
        assert h.comments and "需人工确认后恢复" in h.comments[0]
        assert "缺少失败分型信息" in h.comments[0]


class TestCancelledUnchanged:
    def test_cancelled_comment_stays_pending_without_recovery(self, monkeypatch):
        _seed_issue(status="cancelled")
        _seed_completed_event()
        h = _Harness()
        h.install(monkeypatch)
        before = _a2a_event_count()

        res = h.run_comment()

        assert res.get("skipped") == "issue_terminal_pending"
        assert _issue_status_stage() == ("cancelled", "coding")
        assert _a2a_event_count() == before
        assert len(_pending()) == 1
        assert h.comments == []


class TestBotSelfEcho:
    def test_bot_comment_does_not_trigger_recovery(self, monkeypatch):
        _seed_issue(status="failed")
        _seed_completed_event()
        _seed_failed_event({"root_cause": "timeout", "phase": "timeout",
                            "error_type": "TimeoutError", "message": "task timeout"},
                           node="qa")
        h = _Harness()
        h.install(monkeypatch)
        import src.domains.mgmt.public as pub
        monkeypatch.setattr(pub, "get_all_bot_usernames", lambda: {"botuser"})
        before = _a2a_event_count()

        h.run_comment(username="botuser")

        assert _issue_status_stage() == ("failed", "coding")
        assert _a2a_event_count() == before
        assert len(_pending()) == 0
        assert h.comments == []


class TestDebounceAndCap:
    def _seed_auto_record(self, ts, node="qa"):
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(
            RK, "issue_comment", "issue_terminal_auto_resume",
            detail=json.dumps({"ts": ts, "failed_node": node, "attempt": 1}),
            issue_id=ISSUE_ID)

    def test_same_node_within_window_does_not_resume_again(self, monkeypatch):
        from src.domains.runtime.engine import terminal_failed_recovery as m
        _seed_issue(status="failed")
        _seed_completed_event()
        _seed_failed_event({"root_cause": "timeout", "phase": "timeout"},
                           node="qa")
        h = _Harness()
        h.install(monkeypatch)
        self._seed_auto_record(time.time() - 60, node="qa")
        before = _a2a_event_count()

        out = m.recover_failed_issue_from_comment(RK, ISSUE_ID)

        assert out["action"] == "debounced"
        assert h.dispatches == []
        assert _a2a_event_count() == before

    def test_daily_cap_falls_to_manual_and_labels(self, monkeypatch):
        from src.domains.runtime.engine import terminal_failed_recovery as m
        _seed_issue(status="failed")
        _seed_completed_event()
        _seed_failed_event({"root_cause": "timeout", "phase": "timeout"},
                           node="qa")
        h = _Harness()
        h.install(monkeypatch)
        self._seed_auto_record(time.time() - 3600, node="qa")
        self._seed_auto_record(time.time() - 7200, node="qa")
        before = _a2a_event_count()

        out = m.recover_failed_issue_from_comment(RK, ISSUE_ID)

        assert out["action"] == "manual"
        assert h.dispatches == []
        assert _a2a_event_count() == before
        assert h.comments and "24 小时内自动恢复已达 2 次上限" in h.comments[0]
        with db_lock:
            row = db.cursor().execute(
                "SELECT detail FROM event_skipped WHERE repo_key=? "
                "AND reason='issue_terminal_manual_notice' ORDER BY id DESC LIMIT 1",
                (RK,)).fetchone()
        assert row and json.loads(row[0]).get("capped") is True