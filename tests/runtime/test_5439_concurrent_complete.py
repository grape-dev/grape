"""Issue #5439：tasks complete 多复盘链并发收口的锁竞争治理回归。

覆盖：
- ≥4 并发 complete（多链同日收口形态）最终全部成功，且每个任务只落一次自报；
- 瞬时锁等待超预算时，complete 路径在服务端预算内退避重试后成功（不直接 503）；
- 重试预算耗尽仍拿不到锁时返回 503 + Retry-After（30–60s 窗口）与 retryable 信号。
"""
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

    # 并发结束后再各自报一次：终态幂等 already，不产生重复写入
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
    """Issue #5439 验收压测：4 并发持锁窗口 > 单次等锁预算，但落在总预算内 → 最终成功。

    与上一个用例不同，这里**真的制造了等锁超时**：持锁 0.9s > 单次预算 0.1s，4 个
    complete 请求并发进入，每个都会先超预算、再退避重试，持锁释放后全部收敛为 200，
    覆盖 Issue 描述的「多复盘链同时收口、排队超过单次预算」拥塞场景。
    """
    tokens = {tid: _seed_task(tid) for tid in TASKS}
    monkeypatch.setenv(dlm.ACQUIRE_TIMEOUT_ENV, "0.1")
    monkeypatch.setenv(dlm.COMPLETE_RETRY_BUDGET_ENV, "10")

    # P2：断言「确实退避重试过」，而不是恰好锁空闲所以 200（防静默不重试回归）。
    retry_attempts: list[int] = []
    _orig_on_retry = dlm.TrackedRLock._on_retry

    def _spy_on_retry(self, attempt, delay, waited, holder_before):
        retry_attempts.append(attempt)
        return _orig_on_retry(self, attempt, delay, waited, holder_before)

    monkeypatch.setattr(dlm.TrackedRLock, "_on_retry", _spy_on_retry)

    # 认证层的 session token 校验本身也取 db_lock，持锁窗口里会被 0.1s 预算挡成 401；
    # 本用例只压收口路径的退避，故用按 Authorization 头映射的依赖覆盖绕过认证查库。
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
    # 单次等锁预算很短、总重试预算足够覆盖持锁窗口 → 服务端退避重试应收敛为成功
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
    # 预算只计等锁时长：0.12s 会在两次退避（1s+2s）后的第三次等锁后耗尽，
    # 持锁 4s 足以覆盖这段窗口，从而稳定复现「退避后仍拿不到锁 → 503」。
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
