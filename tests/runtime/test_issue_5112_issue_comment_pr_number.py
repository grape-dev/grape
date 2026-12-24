import logging
import sqlite3
import threading

import pytest

from src.domains.runtime.pipeline import event_pipeline as ep
from src.domains.runtime.pipeline.event_pipeline import (
    _inject_issue_pr_env,
    _pr_number_from_review_references,
)

RK = "gitcode:owner/repo"
NUM = 5112


class _Db:
    def __init__(self, conn):
        self._conn = conn

    def cursor(self):
        return self._conn.cursor()

    def commit(self):
        self._conn.commit()


@pytest.fixture()
def db(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(
        "CREATE TABLE issue (id INTEGER PRIMARY KEY AUTOINCREMENT, repo_key TEXT, "
        "issue_number INTEGER, status TEXT, review_refs TEXT)")
    monkeypatch.setattr(ep, "_rt_db", _Db(conn), raising=False)
    monkeypatch.setattr(ep, "db_lock", threading.RLock(), raising=False)
    monkeypatch.setattr(ep, "resolve_issue_card_id",
                        lambda repo_key, issue_number: "715112", raising=False)
    yield conn
    conn.close()


def _seed(conn, status="pending_review", refs="PR #39", number=NUM):
    conn.execute("DELETE FROM issue")
    conn.execute(
        "INSERT INTO issue (repo_key, issue_number, status, review_refs) "
        "VALUES (?,?,?,?)", (RK, number, status, refs))
    conn.commit()


def _evt(event_type="issue_comment", payload=None):
    return {
        "type": event_type,
        "issue_id": f"#{NUM}",
        "title": "issue_comment PR_NUMBER 注入",
        "payload": payload or {},
    }


class TestReviewReferencesParser:
    def test_extract_first_pr_number(self):
        assert _pr_number_from_review_references("PR #39") == "39"

    def test_extract_without_space(self):
        assert _pr_number_from_review_references("详见 PR#42") == "42"

    def test_multiple_refs_take_first(self):
        assert _pr_number_from_review_references("PR #39、PR #40") == "39"

    def test_zero_pr_is_skipped(self):
        assert _pr_number_from_review_references("PR #0, PR #39") == "39"

    def test_no_pr_marker_returns_empty(self):
        assert _pr_number_from_review_references("交付单见附件") == ""

    def test_empty_returns_empty(self):
        assert _pr_number_from_review_references("") == ""
        assert _pr_number_from_review_references(None) == ""


class TestIssueCommentInjection:
    def test_injects_pr_number_from_review_references(self, db):
        _seed(db, refs="PR #39")
        env = {}
        _inject_issue_pr_env(env, _evt(), RK)
        assert env.get("PR_NUMBER") == "39"
        assert env.get("ISSUE_NUMBER") == str(NUM)
        assert "PR_NUMBER_PARSE_FAILED" not in env

    def test_multiple_refs_inject_first(self, db):
        _seed(db, refs="PR #39, PR #40")
        env = {}
        _inject_issue_pr_env(env, _evt(), RK)
        assert env.get("PR_NUMBER") == "39"

    def test_payload_explicit_pr_number_wins(self, db):
        _seed(db, refs="PR #39")
        env = {}
        _inject_issue_pr_env(env, _evt(payload={"pr_number": 88}), RK)
        assert env.get("PR_NUMBER") == "88"

    def test_refs_without_pr_number_visible_prompt_no_error(self, db, caplog):
        _seed(db, refs="交付单见附件")
        env = {}
        with caplog.at_level(logging.INFO):
            _inject_issue_pr_env(env, _evt(), RK)
        assert "PR_NUMBER" not in env
        assert "PR_NUMBER_PARSE_FAILED" not in env
        assert "no usable PR number" in caplog.text

    def test_empty_refs_keeps_current_behavior(self, db, caplog):
        _seed(db, refs="")
        env = {}
        with caplog.at_level(logging.INFO):
            _inject_issue_pr_env(env, _evt(), RK)
        assert "PR_NUMBER" not in env
        assert env.get("ISSUE_NUMBER") == str(NUM)
        assert "no in-place review_point.references" in caplog.text

    def test_non_in_place_refs_not_injected(self, db):
        _seed(db, status="processing", refs="PR #39")
        env = {}
        _inject_issue_pr_env(env, _evt(), RK)
        assert "PR_NUMBER" not in env

    def test_issue_comment_noteable_iid_not_pr_number(self, db):
        _seed(db, refs="")
        env = {}
        _inject_issue_pr_env(env, _evt(payload={
            "object_attributes": {"noteable_type": "Issue", "noteable_iid": NUM},
        }), RK)
        assert "PR_NUMBER" not in env
        assert env.get("PR_NUMBER") != env.get("ISSUE_NUMBER")


class TestOtherEventTypesNoRegression:
    @pytest.mark.parametrize("event_type", ["issue_opened", "issue_updated"])
    def test_non_issue_comment_ignores_review_references(self, db, event_type):
        _seed(db, refs="PR #39")
        env = {}
        _inject_issue_pr_env(env, _evt(event_type=event_type), RK)
        assert "PR_NUMBER" not in env
        assert env.get("ISSUE_NUMBER") == str(NUM)
