"""P0-1 2026-12-19：task 访问必须用真实 SQL（runtime 属主库，WHERE id=?）。

覆盖：本人 task 200、他人 task 403、缺 task 404；repo 作用域同理；
路由（proxy-token）集成验证 403/404/200。禁止 monkeypatch 读取函数。
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.domains.runtime.routes import runtime as rr
from src.kernel import db_registry

UID = "1"
OTHER = "2"


def _cred(uid=UID, scope="user", repo_key=""):
    return rr.CredentialContext(id=9001, scope=scope, owner_id=uid,
                                owner_name=uid, repo_key=repo_key)


@pytest.fixture(autouse=True)
def _seed():
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("DELETE FROM agent_tasks WHERE id IN "
                  "('p0-own','p0-other','p0-repo','p0-norepo')")
        for tid, uid, repo in (("p0-own", UID, ""), ("p0-other", OTHER, ""),
                               ("p0-repo", UID, "gitcode:me/repo"),
                               ("p0-norepo", UID, "")):
            c.execute("INSERT INTO agent_tasks "
                      "(id, agent_session_id, runtime_id, user_id, repo_key, status, prompt) "
                      "VALUES (?,?,?,?,?,?,?)",
                      (tid, "sess-" + tid, 1, uid, repo, "running", ""))
    yield
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("DELETE FROM agent_tasks WHERE id IN "
                  "('p0-own','p0-other','p0-repo','p0-norepo')")


def test_user_scope_own_task_ok():
    assert rr._check_task_access("p0-own", _cred()) == "1"


def test_user_scope_other_task_403():
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        rr._check_task_access("p0-other", _cred())
    assert ei.value.status_code == 403


def test_user_scope_missing_task_404():
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        rr._check_task_access("p0-missing", _cred())
    assert ei.value.status_code == 404
    assert ei.value.detail["error_code"] == "TASK_NOT_FOUND"


def test_repo_scope_match_and_mismatch():
    from fastapi import HTTPException
    assert rr._check_task_access("p0-repo", _cred(scope="repo", repo_key="gitcode:me/repo")) == "1"
    with pytest.raises(HTTPException) as ei:
        rr._check_task_access("p0-repo", _cred(scope="repo", repo_key="gitcode:other/x"))
    assert ei.value.status_code == 403
    # 任务是空 repo、凭据是 repo scope -> fail-closed 403，不能跳过校验
    with pytest.raises(HTTPException) as ei:
        rr._check_task_access("p0-norepo", _cred(scope="repo", repo_key="gitcode:me/repo"))
    assert ei.value.status_code == 403


def _client():
    app = FastAPI()
    app.include_router(rr.router)
    app.dependency_overrides[rr._require_credential_ctx] = lambda: _cred()
    return TestClient(app)


@pytest.mark.parametrize("task_id,code", [("p0-own", 200), ("p0-other", 403),
                                          ("p0-missing", 404)])
def test_proxy_token_route_access(task_id, code):
    r = _client().delete(f"/api/runtime/tasks/{task_id}/proxy-token")
    assert r.status_code == code, r.text