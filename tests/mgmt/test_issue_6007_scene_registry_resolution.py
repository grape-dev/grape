# -*- coding: utf-8 -*-
"""Issue #6007: 注入的 GRAPE_SCENE_ID 失效导致 scenes detail 404。

覆盖验收：
  1. 派发/运行时注入侧按注册表实时解析：失效旧 id 不再注入，同名重建优先接续新 id，
     无同名映射时回退仓库默认场景 / 按未绑定处理；
  2. scenes detail 对失效 scene id 返回结构化错误码 + 同 scope/同名候选映射；
  3. 注册表查询异常（unknown）保守按有效处理，不误清空正确 scene id。
"""
import json
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(
    ROOT, "data", "test_issue_6007_scene_registry.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from src.api.db_setup import init_database  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.mgmt.pipeline_config import invalidate_scene_cache  # noqa: E402

init_database()

REPO = "gitcode:org/issue6007"
RK = REPO
N = 60071
OLD = "old-scene-6007"
NEW = "new-scene-6007"
DEV = "dev-scene-6007"


def _clean():
    invalidate_scene_cache()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM events WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM scene_market WHERE name LIKE ?", ("%6007%",))
        db.commit()


@pytest.fixture(autouse=True)
def _fixture_clean():
    _clean()
    yield
    _clean()


@pytest.fixture(autouse=True, scope="module")
def _restore_shared_db_env():
    yield
    os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_sessions.db")


def _seed_scene(scene_id, name="", active=1, nodes=None):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active) VALUES (?,?,?,?,?)",
            (scene_id, name or scene_id, RK, json.dumps(nodes or []), active))
        db.commit()


def _seed_market(name, scope="official", active=1):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO scene_market (name, display_name, scope, source, "
            "nodes_json, is_active) VALUES (?,?,?, 'official', ?, ?)",
            (name, name, scope, json.dumps([]), active))
        db.commit()


def _seed_issue(number, scene_id):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, scene_id) "
            "VALUES (0,'',?,?,?)", (RK, number, scene_id))
        db.commit()


def _seed_task(task_id, issue_id, event_type="a2a_event", event_seq=0):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, "
            "issue_id, repo_key, agent_type, event_type, event_seq) "
            "VALUES (?, 'sess-row', 0, ?, ?, ?, 'issue', ?, ?)",
            (task_id, "x", issue_id, RK, event_type, event_seq))
        db.commit()


def _seed_managed_repo(dev_scene):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name, dev_scene) "
            "VALUES (?,?,?,?,?)", (RK, "org", "issue6007", "org/issue6007", dev_scene))
        db.commit()


# ===== 注册表状态与候选映射 =====

def test_registration_status_missing_for_rebuilt_old_id():
    from src.domains.mgmt.pipeline_config import scene_registration_status
    _seed_scene(NEW)
    assert scene_registration_status(OLD, RK) == "missing"
    assert scene_registration_status(NEW, RK) == "active"


def test_registration_status_inactive_when_all_rows_disabled():
    from src.domains.mgmt.pipeline_config import scene_registration_status
    _seed_scene(OLD, active=0)
    assert scene_registration_status(OLD, RK) == "inactive"


def test_registration_status_builtin_pipeline_template_is_active(monkeypatch):
    import src.domains.mgmt.pipeline_config as cfg
    monkeypatch.setattr(cfg, "_load_pipelines_file", lambda: {
        "scenes": {"builtin-6007": {"name": "内置场景", "nodes": []}}})
    assert cfg.scene_registration_status("builtin-6007", RK) == "active"


def test_registration_status_unknown_on_db_error(monkeypatch):
    import src.domains.mgmt.pipeline_config as cfg

    def _boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(cfg, "_db", _boom)
    assert cfg.scene_registration_status(OLD, RK) == "unknown"


def test_same_name_rebuild_resolves_replacement_and_candidates():
    from src.domains.mgmt.pipeline_config import resolve_scene_replacement, scene_candidates
    _seed_scene(OLD, name="Rebuilt Scene", active=0)
    _seed_scene(NEW, name="Rebuilt Scene", active=1)
    assert resolve_scene_replacement(OLD, RK) == NEW
    cands = scene_candidates(OLD, RK)
    assert cands and cands[0]["id"] == NEW


def test_unknown_name_candidates_fall_back_to_repo_scope():
    from src.domains.mgmt.pipeline_config import (
        resolve_scene_replacement, resolve_unique_scene_candidate, scene_candidates)
    _seed_scene("loop-test")
    _seed_scene("loop-test-2")
    # 多个同 scope 候选不盲目猜测
    assert resolve_scene_replacement("ghost-6007", RK) == ""
    assert resolve_unique_scene_candidate("ghost-6007", RK) == ""
    cands = scene_candidates("ghost-6007", RK)
    assert any(c["id"] == "loop-test" for c in cands)
    assert all(c["id"] != "ghost-6007" for c in cands)


def test_unique_repo_scene_is_used_when_old_name_unrecoverable():
    from src.domains.mgmt.pipeline_config import resolve_unique_scene_candidate
    _seed_scene(NEW)
    assert resolve_unique_scene_candidate(OLD, RK) == NEW


# ===== 派发 / 运行时注入 =====

def test_build_task_env_does_not_inject_deleted_scene():
    from src.domains.runtime.pipeline.event_pipeline import build_task_env
    _seed_scene(DEV)
    _seed_managed_repo(DEV)
    _seed_issue(N, OLD)
    env = build_task_env(RK, "coding", f"#{N}", runtime_id=0,
                         account="org/issue6007", issue_number=f"#{N}")
    assert env.get("GRAPE_SCENE_ID") == DEV


def test_build_task_env_uses_same_name_replacement_after_rebuild():
    from src.domains.runtime.pipeline.event_pipeline import build_task_env
    _seed_scene(OLD, name="Rebuilt Scene", active=0)
    _seed_scene(NEW, name="Rebuilt Scene", active=1)
    _seed_issue(N, OLD)
    env = build_task_env(RK, "coding", f"#{N}", runtime_id=0,
                         account="org/issue6007", issue_number=f"#{N}")
    assert env.get("GRAPE_SCENE_ID") == NEW


def test_build_task_env_unbound_when_no_replacement_or_dev_scene():
    from src.domains.runtime.pipeline.event_pipeline import build_task_env
    # 仓库有多个在用场景 → 失效旧 id 判定 missing 且无唯一候选；无 dev_scene 时清空
    _seed_scene("loop-test")
    _seed_scene("loop-test-2")
    _seed_issue(N, OLD)
    env = build_task_env(RK, "coding", f"#{N}", runtime_id=0,
                         account="org/issue6007", issue_number=f"#{N}")
    assert env.get("GRAPE_SCENE_ID") == ""


def test_build_task_env_uses_unique_repo_scene_after_hard_delete():
    from src.domains.runtime.pipeline.event_pipeline import build_task_env
    _seed_scene(NEW)
    _seed_issue(N, OLD)
    env = build_task_env(RK, "coding", f"#{N}", runtime_id=0,
                         account="org/issue6007", issue_number=f"#{N}")
    assert env.get("GRAPE_SCENE_ID") == NEW


def test_reconcile_task_scene_env_replaces_deleted_snapshot():
    from src.domains.runtime.pipeline.event_pipeline import reconcile_task_scene_env
    _seed_scene(NEW)
    _seed_issue(N, NEW)
    _seed_task("t_6007_replace", f"#{N}", event_type="a2a_event")
    env = {"GRAPE_SCENE_ID": OLD}
    out = reconcile_task_scene_env("t_6007_replace", env)
    assert out == NEW
    assert env["GRAPE_SCENE_ID"] == NEW


def test_org_market_template_excluded_from_replacement_and_candidates():
    """非 org 仓库不得把 scope=org 同名模板当成替代/候选（否则仍 404）。"""
    from src.domains.mgmt.pipeline_config import (
        resolve_scene_replacement, resolve_registered_scene_id, scene_candidates)
    _seed_scene(OLD, name="OrgFlow-6007", active=0)
    _seed_market("OrgFlow-6007", scope="org")
    assert resolve_scene_replacement(OLD, RK) == ""
    assert resolve_registered_scene_id(OLD, RK) == ""
    cands = scene_candidates(OLD, RK)
    assert all(c["id"] != "OrgFlow-6007" for c in cands)


def test_build_task_env_does_not_inject_org_market_replacement():
    from src.domains.runtime.pipeline.event_pipeline import build_task_env
    _seed_scene(OLD, name="OrgFlow-6007", active=0)
    _seed_market("OrgFlow-6007", scope="org")
    _seed_issue(N, OLD)
    env = build_task_env(RK, "coding", f"#{N}", runtime_id=0,
                         account="org/issue6007", issue_number=f"#{N}")
    assert env.get("GRAPE_SCENE_ID") == ""


def test_hard_delete_multiple_scenes_no_arbitrary_guess():
    """真实硬删除（旧行完全不存在）+ 多场景：不猜测、候选列出同 scope 全部场景。"""
    from src.domains.mgmt.pipeline_config import (
        resolve_scene_replacement, resolve_registered_scene_id,
        resolve_unique_scene_candidate, scene_candidates)
    _seed_scene("alpha-6007")
    _seed_scene("beta-6007")
    assert resolve_scene_replacement(OLD, RK) == ""
    assert resolve_unique_scene_candidate(OLD, RK) == ""
    assert resolve_registered_scene_id(OLD, RK) == ""
    ids = {c["id"] for c in scene_candidates(OLD, RK)}
    assert {"alpha-6007", "beta-6007"} <= ids


def test_hard_delete_multiple_scenes_falls_back_to_dev_scene():
    from src.domains.runtime.pipeline.event_pipeline import build_task_env
    _seed_scene("alpha-6007")
    _seed_scene("beta-6007")
    _seed_scene(DEV)
    _seed_managed_repo(DEV)
    _seed_issue(N, OLD)
    env = build_task_env(RK, "coding", f"#{N}", runtime_id=0,
                         account="org/issue6007", issue_number=f"#{N}")
    assert env.get("GRAPE_SCENE_ID") == DEV


def test_hard_delete_multiple_scenes_unbound_without_dev_scene():
    from src.domains.runtime.pipeline.event_pipeline import build_task_env
    _seed_scene("alpha-6007")
    _seed_scene("beta-6007")
    _seed_issue(N, OLD)
    env = build_task_env(RK, "coding", f"#{N}", runtime_id=0,
                         account="org/issue6007", issue_number=f"#{N}")
    assert env.get("GRAPE_SCENE_ID") == ""


def test_inject_scene_env_recovers_stale_pr_subscription_override():
    """PR 订阅场景重建后 override 旧 id 不再原样注入（Issue #6007）。"""
    from src.domains.runtime.pipeline.event_pipeline import _inject_scene_env
    _seed_scene(NEW)
    env = {}
    _inject_scene_env(env, RK, "", "qa", scene_id_override=OLD)
    assert env.get("GRAPE_SCENE_ID") == NEW


def test_reconcile_skips_pr_subscription_task_by_design():
    """PR 订阅任务保留订阅场景语义，不按 Issue 归属改写（#6007 显式豁免）。"""
    from src.domains.runtime.pipeline.event_pipeline import reconcile_task_scene_env
    _seed_scene(NEW)
    _seed_issue(N, NEW)
    _seed_task("t_6007_prsub", f"#pr_123_{OLD}", event_type="pull_request_updated")
    env = {"GRAPE_SCENE_ID": OLD}
    out = reconcile_task_scene_env("t_6007_prsub", env)
    assert out == OLD
    assert env["GRAPE_SCENE_ID"] == OLD


def test_scene_binding_valid_unknown_is_conservative(monkeypatch):
    import src.domains.mgmt.pipeline_config as cfg
    from src.domains.runtime.pipeline import event_pipeline as ep
    monkeypatch.setattr(cfg, "scene_registration_status",
                        lambda *a, **k: "unknown")
    assert ep._scene_binding_valid(RK, OLD) is True


# ===== scenes detail 结构化错误 + 候选 =====

def _client(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.deps import get_user_or_none, get_current_user_or_api_key
    import src.api.session_store as store
    import src.domains.mgmt.user.db as user_db

    user = {"id": 1, "username": "alice", "auth_type": "jwt"}
    app.dependency_overrides[get_user_or_none] = lambda: user
    app.dependency_overrides[get_current_user_or_api_key] = lambda: user
    monkeypatch.setattr(user_db, "get_managed_repos",
                        lambda *a, **k: [{"repo_key": RK}])
    monkeypatch.setattr(store, "is_agent_enabled", lambda *a, **k: True)
    with db_lock:
        db.cursor().execute(
            "INSERT INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (RK, "org", "issue6007", "org/issue6007"))
        db.commit()
    return TestClient(app), app


def test_scenes_detail_not_found_returns_error_code_and_candidates(monkeypatch):
    import src.domains.mgmt.pipeline_config as cfg
    _seed_scene("loop-test")
    client, app = _client(monkeypatch)
    monkeypatch.setattr(cfg, "_load_official_scene_from_market", lambda *a, **k: None)
    monkeypatch.setattr(cfg, "_load_pipelines_file", lambda: {"scenes": {}})
    try:
        r = client.get("/api/scenes/ghost-6007?repo=org/issue6007")
        assert r.status_code == 404, r.text
        detail = r.json()["detail"]
        assert detail["error_code"] == "scene_not_found"
        assert any(c["id"] == "loop-test" for c in detail.get("candidates") or [])
    finally:
        app.dependency_overrides.clear()


def test_scenes_detail_same_name_rebuild_candidate(monkeypatch):
    import src.domains.mgmt.pipeline_config as cfg
    _seed_scene(OLD, name="Rebuilt Scene", active=0)
    _seed_scene(NEW, name="Rebuilt Scene", active=1)
    client, app = _client(monkeypatch)
    monkeypatch.setattr(cfg, "_load_official_scene_from_market", lambda *a, **k: None)
    monkeypatch.setattr(cfg, "_load_pipelines_file", lambda: {"scenes": {}})
    try:
        r = client.get(f"/api/scenes/{OLD}?repo=org/issue6007")
        assert r.status_code == 404, r.text
        detail = r.json()["detail"]
        assert detail["error_code"] == "scene_not_found"
        assert any(c["id"] == NEW for c in detail.get("candidates") or [])
    finally:
        app.dependency_overrides.clear()