"""Issue #6845：终态评论 /resume 与卡片恢复按钮语义一致。

cancelled/failed 的评论 /resume 恢复状态、按最后完成节点的 next 续派、补投终态
追补消息；completed/processing 上不再伪记 user_resume（记 user_resume_noop）。
"""
import json

import pytest

from src.kernel.session_manager import db, db_lock

RK = "gitcode:test/issue6845"
NUM = 684501
ISSUE_ID = f"#{NUM}"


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
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage, owner_agent) VALUES (?,?,?,?,?,?,?,?,?)",
            ("0", "", RK, NUM, "resume 语义", "d", status, stage, owner))
        db.commit()


def _seed_completed_event(agent="coding"):
    from src.domains.runtime.event_store import append_event
    append_event(RK, "a2a_event", title=agent, issue_id=ISSUE_ID,
                 agent_type=agent, status="completed", payload={})


def _seed_pending_comment(note="终态追补消息", cid=NUM + 1):
    from src.domains.runtime.event_store import append_terminal_suppressed_event
    seq = append_terminal_suppressed_event(
        RK, event_type="issue_comment", title="note", issue_id=ISSUE_ID,
        source="gitcode", actor="realuser6845", summary="note",
        payload={"object_attributes": {"note": note, "id": cid},
                 "issue": {"number": NUM}},
        entity_type="issue", comment_id=str(cid), reason="issue_terminal_pending")
    assert seq > 0
    return seq


def _issue_status_stage():
    with db_lock:
        return db.cursor().execute(
            "SELECT status, stage FROM issue WHERE repo_key=? AND issue_number=?",
            (RK, NUM)).fetchone()


def _last_skipped_reason():
    with db_lock:
        row = db.cursor().execute(
            "SELECT reason FROM event_skipped WHERE repo_key=? "
            "ORDER BY rowid DESC LIMIT 1", (RK,)).fetchone()
        return row[0] if row else ""


def _events_with_payload():
    with db_lock:
        rows = db.cursor().execute(
            "SELECT event_type, agent_type, status, payload FROM events "
            "WHERE repo_key=? ORDER BY seq ASC", (RK,)).fetchall()
    out = []
    for event_type, agent_type, status, payload in rows:
        try:
            body = json.loads(payload or "{}")
        except Exception:
            body = {}
        out.append({"event_type": event_type, "agent_type": agent_type or "",
                    "status": status, "payload": body})
    return out


def _comment_payload(note="/resume"):
    return {
        "object_kind": "note",
        "project": {"path_with_namespace": "test/issue6845"},
        "object_attributes": {"noteable_type": "Issue", "iid": NUM,
                              "note": note, "id": NUM + 99},
        "issue": {"iid": NUM, "number": NUM},
        "user": {"username": "realuser6845"},
    }


class _Harness:
    def __init__(self):
        self.dispatches = []

    def install(self, monkeypatch):
        harness = self

        def _urlopen(req, timeout=0):
            body = json.loads(req.data.decode())
            harness.dispatches.append(body)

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
            lambda repo_key, seq, agent, evt, **kw:
            {"status": "ok", "seq": seq})
        monkeypatch.setattr(
            "src.domains.runtime.pipeline.event_pipeline.resolve_skill_from_pipeline",
            lambda *a, **k: "coding-cli-1")

    def run_comment(self, note="/resume"):
        from src.domains.runtime.pipeline.event_pipeline import run_pipeline
        raw = json.dumps(_comment_payload(note)).encode()
        return run_pipeline(raw, {"X-GitCode-Event": "Note Hook"},
                            account="test/issue6845",
                            repo_key_override="test/issue6845")


@pytest.fixture(autouse=True)
def _setup():
    _clean()
    yield
    _clean()


def _resume(monkeypatch, status, note="/resume"):
    _seed_issue(status=status)
    _seed_completed_event()
    h = _Harness()
    h.install(monkeypatch)
    return h, h.run_comment(note)


class TestFailedResumeComment:
    def test_failed_resume_dispatches_next_and_replays(self, monkeypatch):
        _seed_issue(status="failed")
        _seed_completed_event()
        pending_seq = _seed_pending_comment()
        h = _Harness()
        h.install(monkeypatch)

        h.run_comment("/resume")

        status, stage = _issue_status_stage()
        assert status == "processing"
        assert stage == "qa"
        assert _last_skipped_reason() == "user_resume"
        assert [d["agent"] for d in h.dispatches] == ["qa"]

        replay = [e for e in _events_with_payload()
                  if e["payload"].get("_terminal_replay")]
        assert len(replay) == 1
        assert replay[0]["agent_type"] == "qa"
        assert replay[0]["payload"].get("replay_of_seqs") == [pending_seq]

        source = [e for e in _events_with_payload()
                  if (e["payload"].get("_terminal_suppressed") or {}).get("reason")
                  == "issue_terminal_pending"]
        assert source and source[0]["payload"]["_terminal_suppressed"]["replayed"] is True

        from src.domains.runtime.engine.terminal_replay import (
            list_pending_terminal_comments,
        )
        assert list_pending_terminal_comments(RK, ISSUE_ID) == []


class TestCancelledResumeComment:
    def test_cancelled_resume_converges_to_processing(self, monkeypatch):
        h, _ = _resume(monkeypatch, "cancelled")

        status, stage = _issue_status_stage()
        assert status == "processing"
        assert stage == "qa"
        assert _last_skipped_reason() == "user_resume"
        assert [d["agent"] for d in h.dispatches] == ["qa"]


class TestNoopResumeComment:
    @pytest.mark.parametrize("status", ["completed", "processing"])
    def test_non_resumable_state_unchanged(self, monkeypatch, status):
        h, _ = _resume(monkeypatch, status)

        assert _issue_status_stage() == (status, "coding")
        assert _last_skipped_reason() == "user_resume_noop"
        assert h.dispatches == []


class TestDispatchFailure:
    def test_dispatch_failure_keeps_state_and_replay(self, monkeypatch):
        _seed_issue(status="failed")
        _seed_completed_event()
        _seed_pending_comment()
        h = _Harness()
        h.install(monkeypatch)

        def _timeout(req, timeout=0):
            raise TimeoutError("boom")

        monkeypatch.setattr("urllib.request.urlopen", _timeout)

        h.run_comment("/resume")

        assert _issue_status_stage() == ("processing", "qa")
        assert _last_skipped_reason() == "user_resume_dispatch_failed"
        from src.domains.runtime.engine.terminal_replay import (
            list_pending_terminal_comments,
        )
        assert list_pending_terminal_comments(RK, ISSUE_ID) == []


class TestTerminalNormalComment:
    def test_failed_normal_comment_stays_pending(self, monkeypatch):
        _seed_issue(status="failed")
        h = _Harness()
        h.install(monkeypatch)

        res = h.run_comment("补充需求细节，恢复后再处理")

        assert res.get("skipped") == "issue_terminal_pending"
        from src.domains.runtime.engine.terminal_replay import (
            list_pending_terminal_comments,
        )
        assert len(list_pending_terminal_comments(RK, ISSUE_ID)) == 1
        assert _issue_status_stage()[0] == "failed"


class TestActiveNarrowPaths:
    def test_active_stage_pending_review_still_promoted(self):
        from src.domains.runtime.issues_center import (
            close_issue_tasks, _close_issue_tasks_bot_takeover,
        )
        _seed_issue(status="active", stage="pending_review")
        close_issue_tasks(RK, NUM)
        assert _issue_status_stage()[0] == "pending_review"

        _clean()
        _seed_issue(status="active", stage="pending_review")
        _close_issue_tasks_bot_takeover(RK, NUM)
        assert _issue_status_stage()[0] == "pending_review"