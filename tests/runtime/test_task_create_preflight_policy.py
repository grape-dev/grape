"""普通建单的可选强预检开关。"""

import pytest
from fastapi import HTTPException

from src.domains.runtime.issues_center import (
    _require_task_git_token,
    _task_preflight_required,
)


def _user(uid="u-1", username="alice", auth_type="jwt"):
    return {"id": uid, "username": username, "auth_type": auth_type}


def test_default_off(monkeypatch):
    monkeypatch.delenv("GRAPE_TASK_PREFLIGHT_REQUIRED", raising=False)
    assert _task_preflight_required() is False
    _require_task_git_token("gitcode:acme/demo", _user())


def test_enabled_blocks_missing_token(monkeypatch):
    monkeypatch.setenv("GRAPE_TASK_PREFLIGHT_REQUIRED", "1")
    from src.api import deps

    monkeypatch.setattr(deps, "get_user_token_for_repo", lambda *a, **k: "")
    with pytest.raises(HTTPException) as e:
        _require_task_git_token("gitcode:acme/demo", _user())
    assert e.value.status_code == 424
    assert e.value.detail["error_code"] == "TASK_GIT_TOKEN_NOT_CONFIGURED"
    assert e.value.detail["settings_endpoint"] == "/api/settings/credentials"


def test_enabled_allows_token(monkeypatch):
    monkeypatch.setenv("GRAPE_TASK_PREFLIGHT_REQUIRED", "true")
    from src.api import deps

    monkeypatch.setattr(deps, "get_user_token_for_repo", lambda *a, **k: "pat")
    _require_task_git_token("gitcode:acme/demo", _user())


def test_enabled_skips_internal(monkeypatch):
    monkeypatch.setenv("GRAPE_TASK_PREFLIGHT_REQUIRED", "yes")
    _require_task_git_token("gitcode:acme/demo", _user(auth_type="internal"))