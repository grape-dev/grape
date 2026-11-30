"""接管 start 前置凭据门禁（S-3）。"""

import pytest

from src.domains.mgmt.routes.takeover import _require_user_git_token
from src.domains.runtime import public as svc


def _user(auth_type="jwt", token="", **kw):
    d = {"id": "u-1", "username": "alice", "auth_type": auth_type, "token": token}
    d.update(kw)
    return d


def test_jwt_without_token_is_blocked(monkeypatch):
    from src.api import deps
    monkeypatch.setattr(deps, "get_user_token_for_repo", lambda *a, **k: "")
    with pytest.raises(svc.TakeoverError) as e:
        _require_user_git_token(_user("jwt"), "gitcode:acme/demo")
    assert e.value.status == 424
    assert e.value.code == "TAKEOVER_USER_TOKEN_REQUIRED"


def test_jwt_with_token_passes(monkeypatch):
    from src.api import deps
    monkeypatch.setattr(deps, "get_user_token_for_repo", lambda *a, **k: "pat")
    _require_user_git_token(_user("jwt"), "gitcode:acme/demo")


def test_real_api_key_without_token_is_blocked(monkeypatch):
    from src.api import deps
    monkeypatch.setattr(deps, "get_user_token_for_repo", lambda *a, **k: "")
    with pytest.raises(svc.TakeoverError) as e:
        _require_user_git_token(_user("api_key", token="grape_abc"), "gitcode:acme/demo")
    assert e.value.code == "TAKEOVER_USER_TOKEN_REQUIRED"


def test_test_fixture_api_key_stays_compatible(monkeypatch):
    """历史/测试夹具的 api_key token 不带 grape_：不阻塞既有流程。"""
    from src.api import deps
    monkeypatch.setattr(deps, "get_user_token_for_repo", lambda *a, **k: "")
    _require_user_git_token(_user("api_key", token="x"), "gitcode:acme/demo")