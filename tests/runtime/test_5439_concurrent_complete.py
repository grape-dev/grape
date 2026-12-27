from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_5439_concurrent_complete.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from src.kernel.auth_sdk import auth_token
from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.api.db_setup import init_database
from src.kernel import db_lock_metrics as dlm
from src.kernel.session_manager import db, db_lock

init_database()

REPO = "gitcode:o/r5439"
TASKS = [f"t_5439_{i}" for i in range(4)]
_client = TestClient(app)


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_5439_%'")
        c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE 't_5439_%'")
        db.commit()


@pytest.fixture(autouse=True)
def _isolate():
    _clean()
    yield
    _clean()


def _seed_task(task_id: str) -> str:
    with db_lock:
        db.cursor().execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "prompt, status, self_reported, result_text, event_seq) "
            "VALUES (?, 'sess', 1, ?, 'vod', 'p', 'running', 0, '', NULL)",
            (task_id, REPO),
        )
        db.commit()
    return auth_token.issue_session_token(
        session_key=task_id, repo_key=REPO, agent_type="vod")


def _task_row(task_id: str):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, self_reported, result_text FROM agent_tasks WHERE id=?",
            (task_id,)).fetchone()


def _hold_lock(hold_s: float):
    ready = threading.Event()

    def _holder():
        with db_lock:
            ready.set()
            time.sleep(hold_s)

    t = threading.Thread(target=_holder, name="docs-hold", daemon=True)
    t.start()
    assert ready.wait(5), "holder failed to take db_lock"
    return t


def test_four_concurrent_completes_all_succeed_without_duplicate_writes():
    tokens = {tid: _seed_task(tid) for tid in TASKS}

    def _complete(item):
        tid, tok = item
        return _client.post(
            "/api/tasks/complete",
            json={"task_id": tid, "result_text": f"收口 {tid}", "actions": ["done"]},
            headers={"Authorization": f"Bearer {tok}"},
        )

    with ThreadPoolExecutor(max_workers=len(TASKS)) as ex:
        responses = list(ex.map(_complete, tokens.items()))

    assert [r.status_code for r in responses] == [200] * len(TASKS), \
        [r.text for r in responses]
    for tid in TASKS:
        row = _task_row(tid)
        assert row is not None and row[1] == 1, f"{tid} 未落自报标记: {row}"

    for tid, tok in tokens.items():
        again = _client.post(
            "/api/tasks/complete",
            json={"task_id": tid, "result_text": "重复自报"},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert again.status_code == 200, again.text
        assert again.json().get("already") is True or again.json().get("self_reported") is True
    for tid in TASKS:
        assert _task_row(tid)[1] == 1


def _worker_override(task_id: str):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": "u_5439", "username": "u_5439", "auth_type": "session_token",
        "session_key": task_id, "repo_key": REPO, "agent_type": "vod",
    }


def _post_without_auth(task_id: str):
    _worker_override(task_id)
    try:
        return _client.post(
            "/api/tasks/complete",
            json={"task_id": task_id, "result_text": "退避后收口"},
        )
    finally:
        app.dependency_overrides.pop(get_current_user_or_api_key, None)


def test_four_concurrent_completes_after_hold_exceeding_single_budget(monkeypatch):
    tokens = {tid: _seed_task(tid) for tid in TASKS}
    monkeypatch.setenv(dlm.ACQUIRE_TIMEOUT_ENV, "0.1")
    monkeypatch.setenv(dlm.COMPLETE_RETRY_BUDGET_ENV, "10")

    retry_attempts: list[int] = []
    _orig_on_retry = dlm.TrackedRLock._on_retry

    def _spy_on_retry(self, attempt, delay, waited, holder_before):
        retry_attempts.append(attempt)
        return _orig_on_retry(self, attempt, delay, waited, holder_before)

    monkeypatch.setattr(dlm.TrackedRLock, "_on_retry", _spy_on_retry)

    tok_to_tid = {tok: tid for tid, tok in tokens.items()}

    def _header_override(request: Request):
        tok = request.headers.get("Authorization", "").split(" ", 1)[-1]
        return {"id": "u_5439", "username": "u_5439", "auth_type": "session_token",
                "session_key": tok_to_tid[tok], "repo_key": REPO, "agent_type": "vod"}

    def _complete(item):
        tid, tok = item
        return _client.post(
            "/api/tasks/complete",
            json={"task_id": tid, "result_text": f"拥塞收口 {tid}", "actions": ["done"]},
            headers={"Authorization": f"Bearer {tok}"},
        )

    holder = _hold_lock(0.9)
    app.dependency_overrides[get_current_user_or_api_key] = _header_override
    try:
        with ThreadPoolExecutor(max_workers=len(TASKS)) as ex:
            responses = list(ex.map(_complete, tokens.items()))
    finally:
        app.dependency_overrides.pop(get_current_user_or_api_key, None)
        holder.join(5)

    assert [r.status_code for r in responses] == [200] * len(TASKS), \
        [r.text for r in responses]
    assert retry_attempts, \
        "持锁 0.9s > 单次预算 0.1s，必须发生退避重试；无重试说明预算链路失效"
    for tid in TASKS:
        row = _task_row(tid)
        assert row is not None and row[1] == 1, f"{tid} 未落自报标记: {row}"


def test_transient_lock_contention_is_retried_then_succeeds(monkeypatch):
    _seed_task(TASKS[0])
    monkeypatch.setenv(dlm.ACQUIRE_TIMEOUT_ENV, "0.05")
    monkeypatch.setenv(dlm.COMPLETE_RETRY_BUDGET_ENV, "5")
    holder = _hold_lock(0.8)
    try:
        resp = _post_without_auth(TASKS[0])
    finally:
        holder.join(5)

    assert resp.status_code == 200, resp.text
    assert _task_row(TASKS[0])[1] == 1


def test_retry_budget_exhausted_returns_503_with_retry_after(monkeypatch):
    _seed_task(TASKS[1])
    monkeypatch.setenv(dlm.ACQUIRE_TIMEOUT_ENV, "0.05")
    monkeypatch.setenv(dlm.COMPLETE_RETRY_BUDGET_ENV, "0.12")
    monkeypatch.setenv("DB_LOCK_RETRY_AFTER_S", "30")
    holder = _hold_lock(4.0)
    try:
        resp = _post_without_auth(TASKS[1])
    finally:
        holder.join(5)

    assert resp.status_code == 503, resp.text
    assert resp.headers.get("Retry-After") == "30"
    body = resp.json()
    assert body["reason"] == "db_lock_acquire_timeout"
    assert body["retryable"] is True
    assert 30 <= body["retry_after_s"] <= 60
    assert _task_row(TASKS[1])[1] == 0, "未拿到锁不得落自报（假成功）"
