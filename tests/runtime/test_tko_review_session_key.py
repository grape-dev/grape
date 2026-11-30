"""P0-3：review 上下文必须按出示 token 的 session_key/task_id 点查。

旧实现 `WHERE user_id=? AND status='active' ORDER BY created_at DESC LIMIT 1` 会
让 token A 借到同用户名下最新会话 B 的 issue 边界。本用例固定两条 active 会话，
确保 A 只能拿到 A，不能拿到更新的 B。
"""
import os
import sqlite3
import sys

import pytest
from fastapi import HTTPException

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_tko_review.db"))

from src.domains.runtime.routes.issues import _takeover_review_context


def _db():
    conn = sqlite3.connect(":memory:")
    conn.execute("""
        CREATE TABLE takeover_sessions (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            repo_key TEXT NOT NULL,
            issue_id TEXT NOT NULL,
            agent_type TEXT NOT NULL,
            user_id TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    conn.execute(
        "INSERT INTO takeover_sessions VALUES (?,?,?,?,?,?,?,?)",
        ("tkos_A", "tA", "gitcode:grape-dev/grape", "#1", "qa", "u-demo", "active",
         "2026-11-27 10:00:00"))
    conn.execute(
        "INSERT INTO takeover_sessions VALUES (?,?,?,?,?,?,?,?)",
        ("tkos_B", "tB", "gitcode:grape-dev/grape", "#2", "qa", "u-demo", "active",
         "2026-11-27 11:00:00"))
    conn.commit()
    return conn


def test_token_a_gets_its_own_session_not_latest_b():
    conn = _db()
    got = _takeover_review_context(
        {"id": "u-demo", "session_key": "takeover:tA"}, conn.cursor())
    assert got == {"session_id": "tkos_A", "task_id": "tA",
                   "repo_key": "gitcode:grape-dev/grape", "issue_id": "#1",
                   "agent_type": "qa"}


def test_token_b_gets_b():
    conn = _db()
    got = _takeover_review_context(
        {"id": "u-demo", "session_key": "takeover:tB"}, conn.cursor())
    assert got["issue_id"] == "#2"


def test_unknown_task_fails_closed():
    conn = _db()
    with pytest.raises(HTTPException) as ei:
        _takeover_review_context({"id": "u-demo", "session_key": "takeover:tX"}, conn.cursor())
    assert ei.value.status_code == 403


def test_other_user_cannot_reuse_task_id():
    conn = _db()
    with pytest.raises(HTTPException) as ei:
        _takeover_review_context({"id": "u-other", "session_key": "takeover:tA"}, conn.cursor())
    assert ei.value.status_code == 403


def test_missing_or_malformed_session_key_fails_closed():
    conn = _db()
    for _u in ({"id": "u-demo"}, {"id": "u-demo", "session_key": "worker:tA"}):
        with pytest.raises(HTTPException) as ei:
            _takeover_review_context(_u, conn.cursor())
        assert ei.value.status_code == 403


def test_inactive_session_fails_closed():
    conn = _db()
    conn.execute("UPDATE takeover_sessions SET status='finished' WHERE task_id='tA'")
    conn.commit()
    with pytest.raises(HTTPException) as ei:
        _takeover_review_context({"id": "u-demo", "session_key": "takeover:tA"}, conn.cursor())
    assert ei.value.status_code == 403