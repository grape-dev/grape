"""Issue #7659: 仓库级「默认场景」开关（use_fallback_as_default）。

覆盖：配置读写含字段/旧配置默认关闭/开启时校验、API 建单优先落兜底、
显式场景优先、开关关闭走智能推荐（不用 dev_scene 兜底）、开关开启兜底失效时直接报错
（不再回退）、仓库无任何场景时直接报错（不再空转智能推荐）、issue_opened 路由写绑定跳过推荐、
自检不丢字段且不静默关开关。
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
    from src.domains.runtime.issues_center import create_task_via_issue, TaskCreateBody
    from src.api import session_store as _ss
    calls = []

    def _fake_set(rk, iid, sid, scene_user_id=None):
        calls.append((rk, iid, sid))

    with patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
         patch("src.domains.runtime.issues_center._create_issue_unified", return_value={"number": 7659}), \
         patch("src.api.deps.get_user_token_for_repo", return_value="fake_token"), \
         patch("src.domains.runtime.issues_center._get_user_id_by_gitcode", return_value=1), \
         patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline", return_value={"seq": 0, "ok": True}), \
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


def test_create_task_flag_off_ignores_dev_scene_for_recommend():
    """开关关闭：不写 dev_scene 作为默认，保持空由 issue_opened 走智能推荐。"""
    _add_scene(DEV_SCENE)
    _add_repo(dev_scene=DEV_SCENE)
    _raw_config({"fallback_scene": "", "rules": [], "use_fallback_as_default": False})
    calls = _create_task("")
    assert calls == []


def test_create_task_flag_on_invalid_fallback_errors_even_with_dev_scene():
    from fastapi import HTTPException
    _add_scene(DEV_SCENE)
    _add_repo(dev_scene=DEV_SCENE)
    _raw_config({"fallback_scene": "deleted-scene", "rules": [], "use_fallback_as_default": True})
    assert user_db.get_default_fallback_scene(REPO) == ""
    with pytest.raises(HTTPException) as ei:
        _create_task("")
    assert ei.value.status_code == 400
    assert ei.value.detail.get("reason_code") == "fallback_scene_unavailable"


def test_create_task_no_scenes_errors_even_when_switch_off():
    from fastapi import HTTPException
    _add_repo()
    _raw_config({"fallback_scene": "", "rules": [], "use_fallback_as_default": False})
    with pytest.raises(HTTPException) as ei:
        _create_task("vod-auto")
    assert ei.value.status_code == 400
    assert ei.value.detail.get("reason_code") == "no_available_scene"


def test_create_task_explicit_scene_ignores_invalid_fallback():
    """显式场景优先：开关开启但兜底失效时，显式选择仍应成功。"""
    _add_scene("explicit-scene")
    _add_repo()
    _raw_config({"fallback_scene": "deleted-scene", "rules": [], "use_fallback_as_default": True})
    calls = _create_task("explicit-scene")
    assert calls and calls[-1][2] == "explicit-scene"


def test_issue_opened_binds_fallback_and_skips_recommend(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.mgmt import pipeline_config
    from src.api import session_store

    nodes = [{"id": "coding", "tag": "coding", "skill": "coding-cli"}]
    monkeypatch.setattr(session_store, "get_issue_bound_scene", lambda *a, **k: ("", 0))
    monkeypatch.setattr(session_store, "get_issue_scene", lambda *a, **k: ("", 0))
    monkeypatch.setattr(pipeline_config, "get_pipeline_config",
                        lambda *a, **k: {"nodes": nodes})
    monkeypatch.setattr(user_db, "get_default_fallback_scene", lambda rk: FB_SCENE)
    monkeypatch.setattr(user_db, "get_scene_recommend_config",
                        lambda rk: {"fallback_scene": FB_SCENE, "rules": [],
                                    "use_fallback_as_default": True})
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
    from src.domains.mgmt import pipeline_config
    from src.api import session_store

    monkeypatch.setattr(session_store, "get_issue_bound_scene", lambda *a, **k: ("", 0))
    monkeypatch.setattr(session_store, "get_issue_scene", lambda *a, **k: ("", 0))
    monkeypatch.setattr(user_db, "get_default_fallback_scene", lambda rk: "")
    monkeypatch.setattr(user_db, "get_scene_recommend_config",
                        lambda rk: {"fallback_scene": "", "rules": [],
                                    "use_fallback_as_default": False})
    monkeypatch.setattr(pipeline_config, "get_scenes",
                        lambda *a, **k: [{"id": FB_SCENE}])
    evt = {"issue_id": "#43", "payload": {"issue": {"number": 43}}}
    agent, scene, is_recommend = ep._resolve_issue_opened_agent(
        REPO, evt, attempts=1, interval=0)
    assert scene == ""
    assert is_recommend is True
    assert agent == "vod"
    assert not evt.get("_scene_required_error")


def test_issue_opened_switch_on_invalid_fallback_errors(monkeypatch):
    """开关开、兜底失效：直接阻断，不再回退 dev_scene 或智能推荐。"""
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.api import session_store

    monkeypatch.setattr(session_store, "get_issue_bound_scene", lambda *a, **k: ("", 0))
    monkeypatch.setattr(session_store, "get_issue_scene", lambda *a, **k: (DEV_SCENE, 0))
    monkeypatch.setattr(user_db, "get_default_fallback_scene", lambda rk: "")
    monkeypatch.setattr(user_db, "get_scene_recommend_config",
                        lambda rk: {"fallback_scene": "gone", "rules": [],
                                    "use_fallback_as_default": True})
    bound = []
    monkeypatch.setattr(session_store, "set_issue_scene",
                        lambda rk, rid, sid, **k: bound.append((rid, sid)))

    evt = {"issue_id": "#46", "payload": {"issue": {"number": 46}}}
    agent, scene, is_recommend = ep._resolve_issue_opened_agent(
        REPO, evt, attempts=1, interval=0)
    assert scene == ""
    assert agent == "vod"
    assert bound == []
    assert evt.get("_scene_required_error")
    assert evt.get("_scene_required_code") == "fallback_scene_unavailable"


def test_issue_opened_no_scenes_errors_even_when_switch_off(monkeypatch):
    """开关关但仓库零场景：不空转智能推荐，直接阻断。"""
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.mgmt import pipeline_config
    from src.api import session_store

    monkeypatch.setattr(session_store, "get_issue_bound_scene", lambda *a, **k: ("", 0))
    monkeypatch.setattr(session_store, "get_issue_scene", lambda *a, **k: ("", 0))
    monkeypatch.setattr(user_db, "get_default_fallback_scene", lambda rk: "")
    monkeypatch.setattr(user_db, "get_scene_recommend_config",
                        lambda rk: {"fallback_scene": "", "rules": [],
                                    "use_fallback_as_default": False})
    monkeypatch.setattr(pipeline_config, "get_scenes", lambda *a, **k: [])

    evt = {"issue_id": "#47", "payload": {"issue": {"number": 47}}}
    agent, scene, is_recommend = ep._resolve_issue_opened_agent(
        REPO, evt, attempts=1, interval=0)
    assert scene == ""
    assert agent == "vod"
    assert evt.get("_scene_required_error")
    assert evt.get("_scene_required_code") == "no_available_scene"


def test_stage_guard_skips_scene_node_check_for_recommend(monkeypatch):
    """智能推荐模式（场景未定）不能按仓库 dev_scene 做 not_in_scene 拦截。"""
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.api import session_store
    import src.domains.runtime.routes.webhook as wh

    monkeypatch.setattr(session_store, "is_agent_enabled", lambda *a, **k: True)
    called = []
    monkeypatch.setattr(wh, "_scene_node_check",
                        lambda *a, **k: called.append("check") or {
                            "in_scene": False, "scene_id": DEV_SCENE, "nodes": []})
    state = ep.PipelineState(
        raw_body=b"{}", headers={}, repo_key=REPO,
        agent_type="vod", event_type="issue_opened", result={"ok": True},
        _pre_issue_id="#9415", _is_scene_recommend=True, evt={})
    tag, ns = ep._stage_guard(state)
    assert tag is ep._PIPELINE_GO
    assert ns is state
    assert called == []


def test_stage_guard_bypasses_checks_for_scene_required_error(monkeypatch):
    """已打 scene_required 标记的事件必须绕过 not_in_scene/agent 检查，确保落失败事件。"""
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.api import session_store

    called = []
    monkeypatch.setattr(session_store, "is_agent_enabled",
                        lambda *a, **k: called.append("agent_enabled") or False)
    state = ep.PipelineState(
        raw_body=b"{}", headers={}, repo_key=REPO,
        agent_type="vod", event_type="issue_opened", result={"ok": True},
        evt={"_scene_required_error": "无可用场景",
             "_scene_required_code": "no_available_scene"})
    tag, ns = ep._stage_guard(state)
    assert tag is ep._PIPELINE_GO
    assert ns is state
    assert called == []


def test_issue_opened_fallback_wins_over_configured_dev_scene(monkeypatch):
    """仓库已配 dev_scene 且开关开：真实无绑定时应先落兜底，而非被 dev_scene 抢先。"""
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.mgmt import pipeline_config
    from src.api import session_store

    nodes = [{"id": "coding", "tag": "coding", "skill": "coding-cli"}]
    monkeypatch.setattr(session_store, "get_issue_bound_scene", lambda *a, **k: ("", 0))
    monkeypatch.setattr(session_store, "get_issue_scene", lambda *a, **k: (DEV_SCENE, 0))
    monkeypatch.setattr(pipeline_config, "get_pipeline_config",
                        lambda *a, **k: {"nodes": nodes})
    monkeypatch.setattr(user_db, "get_default_fallback_scene", lambda rk: FB_SCENE)
    monkeypatch.setattr(user_db, "get_scene_recommend_config",
                        lambda rk: {"fallback_scene": FB_SCENE, "rules": [],
                                    "use_fallback_as_default": True})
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


def test_issue_opened_switch_off_goes_recommend_even_with_dev_scene(monkeypatch):
    """开关关：一律走智能推荐，不再用仓库 dev_scene 作隐式默认。"""
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.mgmt import pipeline_config
    from src.api import session_store

    nodes = [{"id": "coding", "tag": "coding", "skill": "coding-cli"}]
    monkeypatch.setattr(session_store, "get_issue_bound_scene", lambda *a, **k: ("", 0))
    monkeypatch.setattr(session_store, "get_issue_scene", lambda *a, **k: (DEV_SCENE, 0))
    monkeypatch.setattr(pipeline_config, "get_pipeline_config",
                        lambda *a, **k: {"nodes": nodes})
    monkeypatch.setattr(user_db, "get_default_fallback_scene", lambda rk: "")
    monkeypatch.setattr(user_db, "get_scene_recommend_config",
                        lambda rk: {"fallback_scene": "", "rules": [],
                                    "use_fallback_as_default": False})
    monkeypatch.setattr(pipeline_config, "get_scenes",
                        lambda *a, **k: [{"id": DEV_SCENE}])
    bound = []
    monkeypatch.setattr(session_store, "set_issue_scene",
                        lambda rk, rid, sid, **k: bound.append((rid, sid)))

    evt = {"issue_id": "#45", "payload": {"issue": {"number": 45}}}
    agent, scene, is_recommend = ep._resolve_issue_opened_agent(
        REPO, evt, attempts=1, interval=0)
    assert bound == []
    assert scene == ""
    assert is_recommend is True
    assert agent == "vod"
    assert not evt.get("_scene_required_error")


def test_sanitize_keeps_switch_on_when_fallback_invalid(monkeypatch):
    """场景被删导致兜底失效时不自动改选/关开关：保留开关状态，由建单/派发直接报错。"""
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
    monkeypatch.setattr("src.domains.mgmt.pipeline_config.get_scenes", lambda *a, **k: [{"id": FB_SCENE}])

    out = pb._sanitize_recommend_config(REPO)
    assert out is None
    assert calls == []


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
    monkeypatch.setattr("src.domains.mgmt.pipeline_config.get_scenes", lambda *a, **k: [{"id": FB_SCENE}])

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
