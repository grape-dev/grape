"""scenes custom-env 路由：仓库越权、lang 传递、job 同主体回读与错误语义。"""
from __future__ import annotations

import json
import time

import pytest
from fastapi import HTTPException

import src.domains.mgmt.routes.scenes as scenes_mod
import src.domains.mgmt.scene_env_detect as detect_mod


def _user():
    return {"id": "u-1", "username": "tester"}


def _stub_scene(monkeypatch, repo_key: str = "gitcode:o/r"):
    monkeypatch.setattr(scenes_mod, "_resolve_scene_repo_key", lambda repo, user: repo_key)
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda user, repo_key: None, raising=False)
    monkeypatch.setattr(scenes_mod, "_scene_row_exists", lambda sid, rk: rk == repo_key)


def _session_user(session_key: str):
    return {"id": "0", "auth_type": "session_token", "session_key": session_key,
            "repo_key": "gitcode:o/r"}


def _api_user(uid: str = "42"):
    return {"id": uid, "auth_type": "api_key"}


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

    def _start(scene_id, repo_key="", user_id=None, lang="zh", owner_user_id=None, principal=""):
        seen.update({"lang": lang, "scene": scene_id, "owner": owner_user_id,
                     "principal": principal})
        return "job-1"

    monkeypatch.setattr(scenes_mod, "_resolve_scene_repo_key", lambda repo, user: "gitcode:o/r")
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda user, repo_key: None, raising=False)
    monkeypatch.setattr(scenes_mod, "_scene_row_exists", lambda sid, repo_key: True)
    monkeypatch.setattr(scenes_mod, "_start_detect_job", _start)

    resp = scenes_mod.detect_scene_custom_env("custom-x", repo="o/r", lang="en", user=_user())
    assert resp.status_code == 202
    assert seen == {"lang": "en", "scene": "custom-x", "owner": "u-1",
                    "principal": "user:u-1"}


def test_create_returns_route_and_ttl_and_same_session_polls_across_instance(monkeypatch):
    _stub_scene(monkeypatch)
    monkeypatch.setattr(detect_mod, "detect",
                        lambda *a, **k: ([{"name": "DEPLOY_PORT", "fill": "端口"}], [], {"skills": 1}, []))
    tk = _session_user("task-7585-roundtrip")
    resp = scenes_mod.detect_scene_custom_env("custom-round", lang="zh", user=tk)
    assert resp.status_code == 202
    body = json.loads(resp.body)
    assert body["status"] == "running" and (body["ttl_seconds"] is None or body["ttl_seconds"] > 0)
    assert body["route"]["method"] == "GET"
    assert body["route"]["path"] == (
        f"/api/scenes/custom-round/custom-env/detect/jobs/{body['job_id']}")
    assert body["route"]["query"] == {"repo": "gitcode:o/r"}

    # 清空进程内兜底缓存，模拟另一实例从共享表读取
    detect_mod._JOBS.clear()
    out = {}
    for _ in range(100):
        out = scenes_mod.poll_scene_custom_env("custom-round", body["job_id"], user=tk)
        if out.get("status") != "running":
            break
        time.sleep(0.02)
    assert out["status"] == "done"
    assert out["items"][0]["name"] == "DEPLOY_PORT"

    with pytest.raises(HTTPException) as ei:
        scenes_mod.poll_scene_custom_env("custom-round", body["job_id"], user=_api_user())
    assert ei.value.status_code == 403
    assert ei.value.detail.get("error_code") == "job_forbidden"

    api_resp = scenes_mod.detect_scene_custom_env("custom-round-api", lang="zh", user=_api_user())
    api_job_id = json.loads(api_resp.body)["job_id"]
    with pytest.raises(HTTPException) as ei:
        scenes_mod.poll_scene_custom_env("custom-round-api", api_job_id, user=tk)
    assert ei.value.status_code == 403
    assert ei.value.detail.get("error_code") == "job_forbidden"


def test_poll_expired_and_missing_are_distinguishable(monkeypatch):
    _stub_scene(monkeypatch)
    monkeypatch.setattr(detect_mod, "detect", lambda *a, **k: ([], [], {"skills": 0}, []))
    monkeypatch.setenv("GRAPE_CUSTOM_ENV_DETECT_JOB_TTL", "600")
    monkeypatch.setattr(detect_mod, "_JOB_TTL_SECONDS", 600)
    monkeypatch.setattr(detect_mod, "_JOB_TOMBSTONE_SECONDS", 200)
    monkeypatch.setattr(detect_mod, "_JOB_PRUNE_AFTER_SECONDS", 800)
    monkeypatch.setattr(scenes_mod, "_DETECT_JOB_TTL_SECONDS", 600)
    tk = _session_user("task-7585-expired")
    resp = scenes_mod.detect_scene_custom_env("custom-expired", lang="zh", user=tk)
    job_id = json.loads(resp.body)["job_id"]
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        cur = db.cursor()
        cur.execute("UPDATE grape_t_scene_custom_env_jobs SET started_at=? WHERE job_id=?",
                    (time.time() - 700, job_id))
        db.commit()

    out = scenes_mod.poll_scene_custom_env("custom-expired", job_id, user=tk)
    assert out["status"] == "expired"
    assert out["ttl_seconds"] > 0
    assert out["expired_at"]
    # 再次轮询仍是结构化 expired（墓碑态保留）
    assert scenes_mod.poll_scene_custom_env("custom-expired", job_id, user=tk)["status"] == "expired"

    with pytest.raises(HTTPException) as ei:
        scenes_mod.poll_scene_custom_env("custom-expired", "no-such-job", user=tk)
    assert ei.value.status_code == 404
    assert ei.value.detail.get("error_code") == "job_not_found"
    assert "过期" not in ei.value.detail.get("message", "")


def test_api_key_without_repo_resolves_scene_scope(monkeypatch):
    from src.kernel.session_manager import db, db_lock
    scene_id = "custom-apikey-7585-route"
    with db_lock:
        cur = db.cursor()
        cur.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, is_active) "
            "VALUES (?,?,?,?,1)",
            (scene_id, scene_id, "gitcode:o/r", "[]"))
        db.commit()
    try:
        monkeypatch.setattr(scenes_mod, "_resolve_scene_repo_key", lambda repo, user: "")
        monkeypatch.setattr("src.api.deps.check_repo_access", lambda user, repo_key: None, raising=False)
        monkeypatch.setattr(detect_mod, "detect", lambda *a, **k: ([], [], {"skills": 0}, []))
        api = _api_user()
        resp = scenes_mod.detect_scene_custom_env(scene_id, lang="zh", user=api)
        assert resp.status_code == 202
        body = json.loads(resp.body)
        assert body["route"]["query"] == {"repo": "gitcode:o/r"}
        out = scenes_mod.poll_scene_custom_env(scene_id, body["job_id"], user=api)
        assert out["status"] in ("running", "done")
    finally:
        with db_lock:
            cur = db.cursor()
            cur.execute("DELETE FROM devops_pipeline_scene WHERE scene_id=?", (scene_id,))
            db.commit()