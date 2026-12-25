import pytest
import json
import os

from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:XOcto/simispr-repo"


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (_REPO,))
        c.execute("DELETE FROM issue_state WHERE repo_key=?", (_REPO,))
        db.commit()


def _seed_events(rows):
    with db_lock:
        c = db.cursor()
        for et, iid in rows:
            c.execute(
                "INSERT INTO events (repo_key, event_type, issue_id, title, status, created_at) "
                "VALUES (?,?,?,?, 'completed', datetime('now'))",
                (_REPO, et, iid, f"sim {et}"))
        db.commit()


def _call():
    from src.domains.runtime.issues_center import _batch_fetch_pr_issue_keys
    keys = [(_REPO, "#3"), (_REPO, "#7"), (_REPO, "#99")]
    return _batch_fetch_pr_issue_keys(keys)


class TestIsPrLabel:
    @pytest.fixture(autouse=True)
    def _setup(self):
        _clean()
        yield
        _clean()

    def test_real_issue_with_delivery_pr_not_flagged(self):
        _seed_events([
            ("issue_opened", "#3"),
            ("pull_request_merged", "#3"),
        ])
        hits = _call()
        print(f"\n[拟真] Issue#3+PR交付 → is_pr命中: {hits}")
        assert (_REPO, "#3") not in hits, "真实 Issue 的 PR 交付关联不应判为 PR"

    def test_a2a_pr_form_requirement_flagged(self):
        _seed_events([
            ("pull_request_opened", "#7"),
            ("pull_request_updated", "#7"),
        ])
        hits = _call()
        print(f"\n[拟真] A2A PR#7 → is_pr命中: {hits}")
        assert (_REPO, "#7") in hits, "A2A PR 形态需求应判为 PR"

    def test_mixed_both_correct(self):
        _seed_events([
            ("issue_opened", "#3"),
            ("issue_comment", "#3"),
            ("pull_request_review", "#3"),
            ("pull_request_merged", "#3"),
            ("pull_request_opened", "#7"),
        ])
        hits = _call()
        print(f"\n[拟真] 混合 → is_pr命中: {hits}")
        assert (_REPO, "#3") not in hits
        assert (_REPO, "#7") in hits
        assert (_REPO, "#99") not in hits

    def test_qa_review_stage_pr_event_not_flagged(self):
        _seed_events([
            ("issue_opened", "#3"),
            ("pull_request_review", "#3"),
        ])
        hits = _call()
        print(f"\n[拟真] 待审核阶段 → is_pr命中: {hits}")
        assert (_REPO, "#3") not in hits, "待审核阶段 PR 审查事件不应把 Issue 错标为 PR"
