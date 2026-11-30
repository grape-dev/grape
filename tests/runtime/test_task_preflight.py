"""任务启动前 Git 凭据预检（S-3 前置门禁）。"""

import pytest
from fastapi import HTTPException

from src.domains.runtime.routes.tasks import task_preflight


def _user(auth_type="jwt", **kw):
    d = {"id": "u-1", "username": "alice", "auth_type": auth_type}
    d.update(kw)
    return d


def test_worker_session_is_always_ready():
    r = task_preflight(repo_key="acme/demo", user=_user("session_token"))
    assert r == {"ready": True, "provider": "gitcode", "source": "session"}


def test_user_with_token_is_ready(monkeypatch):
    from src.api import deps
    monkeypatch.setattr(deps, "get_user_token_for_repo", lambda *a, **k: "pat")
    r = task_preflight(repo_key="acme/demo", user=_user("jwt"))
    assert r["ready"] is True
    assert r["source"] == "user"


def test_user_without_token_fails_closed(monkeypatch):
    from src.api import deps
    monkeypatch.setattr(deps, "get_user_token_for_repo", lambda *a, **k: "")
    with pytest.raises(HTTPException) as e:
        task_preflight(repo_key="acme/demo", user=_user("jwt"))
    assert e.value.status_code == 424
    assert e.value.detail["error_code"] == "GITCODE_TOKEN_NOT_CONFIGURED"


def test_github_repo_uses_github_error_code(monkeypatch):
    from src.api import deps
    monkeypatch.setattr(deps, "get_user_token_for_repo", lambda *a, **k: "")
    with pytest.raises(HTTPException) as e:
        task_preflight(repo_key="github:acme/demo", user=_user("api_key"))
    assert e.value.detail["error_code"] == "GITHUB_TOKEN_NOT_CONFIGURED"