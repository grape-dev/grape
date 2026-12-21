"""Issue #7659: 仓库级「默认场景」开关（use_fallback_as_default）。

覆盖：配置读写含字段/旧配置默认关闭/开启时校验、API 建单优先落兜底、
显式场景优先、开关关闭保持原逻辑、失效回落 dev_scene 并留痕、issue_opened
路由写绑定跳过推荐、自检不丢字段且失效收敛。
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest  # noqa: E402
from unittest.mock import patch  # noqa: E402

from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.mgmt.user import db as user_db  # noqa: E402

REPO = "gitcode:dfs/o/r"
FB_SCENE = "fb-scene"
DEV_SCENE = "dev-scene"


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()


def _cleanup():
    with db_lock:
        c = db.cursor()
        for table in ("issue", "issue_state", "events", "managed_repos",
                      "devops_pipeline_scene", "user_repos"):
            try:
                c.execute(f"DELETE FROM {table} WHERE repo_key LIKE 'gitcode:dfs/%'")
            except Exception:
                pass
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _cleanup()
    yield
    _cleanup()


def _add_scene(scene_id):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active) VALUES (?,?,?,?,1)",
            (scene_id, scene_id, REPO,
             json.dumps([{"id": "coding", "skill": "coding-cli"}])))
        db.commit()


def _add_repo(dev_scene=""):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name, dev_scene) VALUES (?,?,?,?,?)",
            (REPO, "dfr", "r", "dfr/r", dev_scene))
        db.commit()


def _raw_config(payload):
    with db_lock:
        db.cursor().execute(
            "UPDATE managed_repos SET scene_recommend_config=? WHERE repo_key=?",
            (json.dumps(payload), REPO))
        db.commit()


def _create_task(scene_id, title="T7659"):
    import asyncio
    from src.api.issues_center import create_task_via_issue, TaskCreateBody
    from src.api import session_store as _ss
    calls = []

    def _fake_set(rk, iid, sid, scene_user_id=None):
        calls.append((rk, iid, sid))

    with patch("src.api.issues_center._find_open_issue_by_title", return_value=None), \
         patch("src.api.issues_center._create_issue_unified", return_value={"number": 7659}), \
         patch("src.api.deps.get_user_token_for_repo", return_value="fake_token"), \
         patch("src.api.issues_center._get_user_id_by_gitcode", return_value=1), \
         patch("src.api.event_pipeline.run_pipeline", return_value={"seq": 0, "ok": True}), \
         patch("src.domains.runtime.scene_precheck.precheck_scene",
               return_value={"ok": True}), \
         patch.object(_ss, "set_issue_scene", side_effect=_fake_set):
        asyncio.run(create_task_via_issue(
            TaskCreateBody(repo_key=REPO, title=title, description="d", scene_id=scene_id),
            {"id": 1, "username": "tester", "auth_type": "jwt"}))
    return calls


def test_config_roundtrip_keeps_switch():
    _add_scene(FB_SCENE)
    _add_repo()
    assert user_db.set_scene_recommend_config(REPO, FB_SCENE, [], use_fallback_as_default=True)
    cfg = user_db.get_scene_recommend_config(REPO)
    assert cfg == {"fallback_scene": FB_SCENE, "rules": [], "use_fallback_as_default": True}


def test_legacy_config_defaults_switch_off():
    _add_repo()
    _raw_config({"fallback_scene": "", "rules": []})
    cfg = user_db.get_scene_recommend_config(REPO)
    assert cfg["use_fallback_as_default"] is False


def test_set_switch_on_rejects_invalid_fallback():
    _add_scene(FB_SCENE)
    _add_repo()
    with pytest.raises(ValueError):
        user_db.set_scene_recommend_config(REPO, "missing-scene", [], use_fallback_as_default=True)


def test_set_switch_on_rejects_empty_fallback():
    _add_scene(FB_SCENE)
    _add_repo()
    with pytest.raises(ValueError):
        user_db.set_scene_recommend_config(REPO, "", [], use_fallback_as_default=True)


def test_create_task_flag_on_uses_fallback_over_dev_scene():
    _add_scene(FB_SCENE)
    _add_scene(DEV_SCENE)
    _add_repo(dev_scene=DEV_SCENE)
    _raw_config({"fallback_scene": FB_SCENE, "rules": [], "use_fallback_as_default": True})
    calls = _create_task("")
    assert calls and calls[-1][2] == FB_SCENE


def test_create_task_flag_on_vod_auto_uses_fallback():
    _add_scene(FB_SCENE)
    _add_repo()
    _raw_config({"fallback_scene": FB_SCENE, "rules": [], "use_fallback_as_default": True})
    calls = _create_task("vod-auto")
    assert calls and calls[-1][2] == FB_SCENE


def test_create_task_explicit_scene_wins_over_fallback():
    _add_scene(FB_SCENE)
    _add_scene("explicit-scene")
    _add_repo()
    _raw_config({"fallback_scene": FB_SCENE, "rules": [], "use_fallback_as_default": True})
    calls = _create_task("explicit-scene")
    assert calls and calls[-1][2] == "explicit-scene"


def test_create_task_flag_off_keeps_dev_scene():
    _add_scene(DEV_SCENE)
    _add_repo(dev_scene=DEV_SCENE)
    _raw_config({"fallback_scene": "", "rules": [], "use_fallback_as_default": False})
    calls = _create_task("")
    assert calls and calls[-1][2] == DEV_SCENE


def test_create_task_flag_on_invalid_fallback_falls_back_to_dev_scene():
    _add_scene(DEV_SCENE)
    _add_repo(dev_scene=DEV_SCENE)
    _raw_config({"fallback_scene": "deleted-scene", "rules": [], "use_fallback_as_default": True})
    assert user_db.get_default_fallback_scene(REPO) == ""
    calls = _create_task("")
    assert calls and calls[-1][2] == DEV_SCENE


def test_issue_opened_binds_fallback_and_skips_recommend(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.api import session_store, pipeline_config

    nodes = [{"id": "coding", "tag": "coding", "skill": "coding-cli"}]
    monkeypatch.setattr(session_store, "get_issue_bound_scene", lambda *a, **k: ("", 0))
    monkeypatch.setattr(session_store, "get_issue_scene", lambda *a, **k: ("", 0))
    monkeypatch.setattr(pipeline_config, "get_pipeline_config",
                        lambda *a, **k: {"nodes": nodes})
    monkeypatch.setattr(user_db, "get_default_fallback_scene", lambda rk: FB_SCENE)
    bound = []
    monkeypatch.setattr(session_store, "set_issue_scene",
                        lambda rk, rid, sid, **k: bound.append((rid, sid)))

    evt = {"issue_id": "#42", "payload": {"issue": {"number": 42}}}
    agent, scene, is_recommend = ep._resolve_issue_opened_agent(
        REPO, evt, attempts=1, interval=0)
    assert bound == [("#42", FB_SCENE)]
    assert scene == FB_SCENE
    assert is_recommend is False
    assert agent == "coding"


def test_issue_opened_without_fallback_keeps_recommend(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.api import session_store

    monkeypatch.setattr(session_store, "get_issue_bound_scene", lambda *a, **k: ("", 0))
    monkeypatch.setattr(session_store, "get_issue_scene", lambda *a, **k: ("", 0))
    monkeypatch.setattr(user_db, "get_default_fallback_scene", lambda rk: "")
    evt = {"issue_id": "#43", "payload": {"issue": {"number": 43}}}
    agent, scene, is_recommend = ep._resolve_issue_opened_agent(
        REPO, evt, attempts=1, interval=0)
    assert scene == ""
    assert is_recommend is True
    assert agent == "vod"


def test_issue_opened_fallback_wins_over_configured_dev_scene(monkeypatch):
    """仓库已配 dev_scene 且开关开：真实无绑定时应先落兜底，而非被 dev_scene 抢先。"""
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.api import session_store, pipeline_config

    nodes = [{"id": "coding", "tag": "coding", "skill": "coding-cli"}]
    monkeypatch.setattr(session_store, "get_issue_bound_scene", lambda *a, **k: ("", 0))
    monkeypatch.setattr(session_store, "get_issue_scene", lambda *a, **k: (DEV_SCENE, 0))
    monkeypatch.setattr(pipeline_config, "get_pipeline_config",
                        lambda *a, **k: {"nodes": nodes})
    monkeypatch.setattr(user_db, "get_default_fallback_scene", lambda rk: FB_SCENE)
    bound = []
    monkeypatch.setattr(session_store, "set_issue_scene",
                        lambda rk, rid, sid, **k: bound.append((rid, sid)))

    evt = {"issue_id": "#44", "payload": {"issue": {"number": 44}}}
    agent, scene, is_recommend = ep._resolve_issue_opened_agent(
        REPO, evt, attempts=1, interval=0)
    assert bound == [("#44", FB_SCENE)]
    assert scene == FB_SCENE
    assert is_recommend is False
    assert agent == "coding"


def test_issue_opened_switch_off_keeps_dev_scene(monkeypatch):
    """开关关/兜底失效时保持原行为：回退仓库 dev_scene。"""
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.api import session_store, pipeline_config

    nodes = [{"id": "coding", "tag": "coding", "skill": "coding-cli"}]
    monkeypatch.setattr(session_store, "get_issue_bound_scene", lambda *a, **k: ("", 0))
    monkeypatch.setattr(session_store, "get_issue_scene", lambda *a, **k: (DEV_SCENE, 0))
    monkeypatch.setattr(pipeline_config, "get_pipeline_config",
                        lambda *a, **k: {"nodes": nodes})
    monkeypatch.setattr(user_db, "get_default_fallback_scene", lambda rk: "")
    bound = []
    monkeypatch.setattr(session_store, "set_issue_scene",
                        lambda rk, rid, sid, **k: bound.append((rid, sid)))

    evt = {"issue_id": "#45", "payload": {"issue": {"number": 45}}}
    agent, scene, is_recommend = ep._resolve_issue_opened_agent(
        REPO, evt, attempts=1, interval=0)
    assert bound == []
    assert scene == DEV_SCENE
    assert is_recommend is False
    assert agent == "coding"


def test_sanitize_preserves_switch_and_converges_on_invalid(monkeypatch):
    from src.kernel import prompt_builder as pb

    calls = []
    fake_tokens = type("T", (), {
        "get_scene_recommend_config": staticmethod(
            lambda rk: {"fallback_scene": "gone", "rules": [], "use_fallback_as_default": True}),
        "set_scene_recommend_config": staticmethod(
            lambda rk, fb, rules, use_fallback_as_default=False: calls.append(
                (fb, rules, use_fallback_as_default))),
    })()
    monkeypatch.setattr(pb, "_tokens", fake_tokens)
    monkeypatch.setattr("src.api.pipeline_config.get_scenes", lambda *a, **k: [{"id": FB_SCENE}])

    out = pb._sanitize_recommend_config(REPO)
    assert out["fallback_scene"] == FB_SCENE
    assert out["use_fallback_as_default"] is False
    assert calls == [(FB_SCENE, [], False)]


def test_sanitize_keeps_switch_when_fallback_valid(monkeypatch):
    from src.kernel import prompt_builder as pb

    calls = []
    fake_tokens = type("T", (), {
        "get_scene_recommend_config": staticmethod(
            lambda rk: {"fallback_scene": FB_SCENE,
                        "rules": [{"scene_id": "gone", "condition": "c"}],
                        "use_fallback_as_default": True}),
        "set_scene_recommend_config": staticmethod(
            lambda rk, fb, rules, use_fallback_as_default=False: calls.append(
                (fb, rules, use_fallback_as_default))),
    })()
    monkeypatch.setattr(pb, "_tokens", fake_tokens)
    monkeypatch.setattr("src.api.pipeline_config.get_scenes", lambda *a, **k: [{"id": FB_SCENE}])

    out = pb._sanitize_recommend_config(REPO)
    assert out["fallback_scene"] == FB_SCENE
    assert out["use_fallback_as_default"] is True
    assert calls == [(FB_SCENE, [], True)]


def test_config_api_readback_after_put(monkeypatch):
    """接口回读证据：PUT 保存后 GET 能读到开关开/关与兜底场景。"""
    from src.domains.mgmt.routes import repos as repos_routes

    _add_scene(FB_SCENE)
    _add_repo()
    monkeypatch.setattr(repos_routes, "_require_repo_access", lambda *a, **k: None)
    monkeypatch.setattr(repos_routes, "_resolve_scene_recommend_repo_key",
                        lambda *a, **k: REPO)
    user = {"id": 1, "username": "tester"}

    repos_routes.save_scene_recommend_config(
        "dfs", "o/r",
        repos_routes.SceneRecommendConfigBody(
            fallback_scene=FB_SCENE, rules=[], use_fallback_as_default=True),
        user=user)
    on = repos_routes.get_scene_recommend_config("dfs", "o/r", user=user)
    assert on == {"fallback_scene": FB_SCENE, "rules": [],
                  "use_fallback_as_default": True}

    repos_routes.save_scene_recommend_config(
        "dfs", "o/r",
        repos_routes.SceneRecommendConfigBody(
            fallback_scene=FB_SCENE, rules=[], use_fallback_as_default=False),
        user=user)
    off = repos_routes.get_scene_recommend_config("dfs", "o/r", user=user)
    assert off["use_fallback_as_default"] is False
