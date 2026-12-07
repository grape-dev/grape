"""scenes custom-env 路由：仓库越权与 lang 传递（handler 级）。"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

import src.domains.mgmt.routes.scenes as scenes_mod


def _user():
    return {"id": "u-1", "username": "tester"}


def test_cross_repo_is_rejected(monkeypatch):
    def _deny(repo, user):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "REPO_OUT_OF_SESSION_SCOPE"})

    monkeypatch.setattr(scenes_mod, "_resolve_scene_repo_key", _deny)
    with pytest.raises(HTTPException) as ei:
        scenes_mod.detect_scene_custom_env("custom-x", repo="other/repo", lang="zh", user=_user())
    assert ei.value.status_code == 403


def test_scene_in_other_repo_is_forbidden(monkeypatch):
    monkeypatch.setattr(scenes_mod, "_resolve_scene_repo_key", lambda repo, user: "gitcode:o/r")
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda user, repo_key: None, raising=False)
    monkeypatch.setattr(scenes_mod, "_scene_row_exists", lambda sid, repo_key: False)
    monkeypatch.setattr(scenes_mod, "_scene_row_exists_in_other_repo", lambda sid, repo_key: True)
    with pytest.raises(HTTPException) as ei:
        scenes_mod.detect_scene_custom_env("custom-x", repo="o/r", lang="zh", user=_user())
    assert ei.value.status_code in (403, 404)


def test_lang_is_forwarded_to_the_job(monkeypatch):
    seen = {}

    def _start(scene_id, repo_key="", user_id=None, lang="zh", owner_user_id=None):
        seen.update({"lang": lang, "scene": scene_id, "owner": owner_user_id})
        return "job-1"

    monkeypatch.setattr(scenes_mod, "_resolve_scene_repo_key", lambda repo, user: "gitcode:o/r")
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda user, repo_key: None, raising=False)
    monkeypatch.setattr(scenes_mod, "_scene_row_exists", lambda sid, repo_key: True)
    import src.domains.mgmt.scene_env_detect as detect_mod

    monkeypatch.setattr(detect_mod, "start_detect_job", _start)

    resp = scenes_mod.detect_scene_custom_env("custom-x", repo="o/r", lang="en", user=_user())
    assert resp.status_code == 202
    assert seen == {"lang": "en", "scene": "custom-x", "owner": "u-1"}