import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest
from fastapi import HTTPException

from src.domains.mgmt.routes import scenes as scenes_routes
from src.domains.mgmt.routes.scenes import (
    experience_market_scene,
    _scene_user_login_via_card,
    _SceneUserIdentityMissing,
)


_USER = {"id": 1, "username": "p3b_user", "login_provider": "gitcode"}
_SCENE = {
    "id": 4321,
    "recommended_template": "tpl-p3b",
    "nodes_json": "{}",
    "onboarding": "",
}


@pytest.fixture()
def scene_env(monkeypatch):
    monkeypatch.setattr(
        "src.domains.mgmt.user.db.get_scene_market_by_id",
        lambda mid: dict(_SCENE) if int(mid) == 4321 else None,
    )
    monkeypatch.setattr(
        "src.domains.mgmt.routes.templates._find_template",
        lambda tid: {"template": {"id": tid, "default_repo_name": "p3b-repo"}},
    )
    monkeypatch.setattr(scenes_routes, "_scene_user_provider", lambda user: "gitcode")
    return monkeypatch


def _run(market_id=4321, user=_USER):
    return asyncio.run(experience_market_scene(market_id, user))


class TestIdentityMissing409:
    def test_empty_login_identity_missing_returns_409(self, scene_env):
        scene_env.setattr(
            scenes_routes, "_scene_user_login_via_card",
            lambda user, provider: (_ for _ in ()).throw(_SceneUserIdentityMissing(
                "GitCode API GET /user returned empty login (401): token may be invalid")),
        )
        with pytest.raises(HTTPException) as ei:
            _run()
        assert ei.value.status_code == 409
        detail = ei.value.detail
        assert detail["code"] == 409
        assert detail["error_code"] == "MISSING_IDENTITY"
        assert "绑定" in detail["message"] or "授权" in detail["message"]
        assert "gitcode" in detail["message"].lower()

    def test_empty_user_login_return_returns_409(self, scene_env):
        scene_env.setattr(scenes_routes, "_scene_user_login_via_card", lambda user, provider: "")
        with pytest.raises(HTTPException) as ei:
            _run()
        assert ei.value.status_code == 409
        assert ei.value.detail["error_code"] == "MISSING_IDENTITY"

    def test_upstream_failure_still_502(self, scene_env):
        scene_env.setattr(
            scenes_routes, "_scene_user_login_via_card",
            lambda user, provider: (_ for _ in ()).throw(ConnectionError("upstream connect timeout")),
        )
        with pytest.raises(HTTPException) as ei:
            _run()
        assert ei.value.status_code == 502

    def test_identity_missing_is_runtime_error_subclass(self):
        assert issubclass(_SceneUserIdentityMissing, RuntimeError)
        msg = str(_SceneUserIdentityMissing("GitCode API GET /user returned empty login: no usable user identity"))
        assert "empty login" in msg
        assert "(401)" not in msg

    def test_login_via_card_raises_identity_missing_on_empty_login(self, scene_env, monkeypatch):
        class _FakeProv:
            def get_user_login(self, token):
                return ""

        monkeypatch.setattr("src.domains.mgmt.vcs.create_provider", lambda p: _FakeProv())
        monkeypatch.setattr(
            "src.domains.runtime.vcs.platform_card.get_platform_card",
            lambda p: type("C", (), {"name": "GitCode"})(),
        )
        monkeypatch.setattr(
            scenes_routes, "with_oauth_token",
            lambda user, provider, fn, *a, **kw: fn("tok"),
        )
        with pytest.raises(_SceneUserIdentityMissing):
            _scene_user_login_via_card(_USER, "gitcode")
