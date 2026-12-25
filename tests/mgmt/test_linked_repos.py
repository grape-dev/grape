import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest

from src.kernel.session_manager import db, db_lock

RK = "gitcode:org/linked-repos-test"


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (RK,))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (RK,))
        db.commit()


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()



def test_linked_repos_column_exists():
    from src.api import db_setup
    db_setup.init_database()
    with db_lock:
        c = db.cursor()
        cols = {r[1] for r in c.execute("PRAGMA table_info(devops_pipeline_scene)").fetchall()}
    assert "linked_repos" in cols, f"linked_repos column missing, got {cols}"



def test_create_scene_with_linked_repos():
    from src.domains.mgmt.pipeline_config import create_custom_scene, get_scenes
    linked = [
        {"repo_key": "gitcode:org/repo-a", "branch": "main"},
        {"repo_key": "gitcode:org/repo-b", "branch": "dev"},
    ]
    create_custom_scene(
        "test-lr-scene", "LR Scene", "", RK,
        [{"id": "issue", "skill": "issue-v2"}],
        linked_repos=linked)
    scenes = get_scenes(repo_key=RK)
    assert len(scenes) == 1
    assert scenes[0]["linked_repos"] == linked


def test_create_scene_without_linked_repos_defaults_empty():
    from src.domains.mgmt.pipeline_config import create_custom_scene, get_scenes
    create_custom_scene("test-lr-empty", "Empty", "", RK, [{"id": "issue"}])
    scenes = get_scenes(repo_key=RK)
    assert len(scenes) == 1
    assert scenes[0]["linked_repos"] == []



def test_update_scene_linked_repos():
    from src.domains.mgmt.pipeline_config import create_custom_scene, update_custom_scene, get_scenes
    create_custom_scene("test-lr-update", "Update", "", RK, [{"id": "issue"}])
    new_linked = [{"repo_key": "gitcode:org/repo-c", "branch": "feature"}]
    update_custom_scene("test-lr-update", RK, [{"id": "issue"}], linked_repos=new_linked)
    scenes = get_scenes(repo_key=RK)
    assert len(scenes) == 1
    assert scenes[0]["linked_repos"] == new_linked


def test_update_scene_clear_linked_repos():
    from src.domains.mgmt.pipeline_config import create_custom_scene, update_custom_scene, get_scenes
    create_custom_scene("test-lr-clear", "Clear", "", RK, [{"id": "issue"}],
                        linked_repos=[{"repo_key": "gitcode:org/repo-a", "branch": "main"}])
    update_custom_scene("test-lr-clear", RK, [{"id": "issue"}], linked_repos=[])
    scenes = get_scenes(repo_key=RK)
    assert len(scenes) == 1
    assert scenes[0]["linked_repos"] == []


def test_update_scene_without_linked_repos_preserves():
    from src.domains.mgmt.pipeline_config import create_custom_scene, update_custom_scene, get_scenes
    original = [{"repo_key": "gitcode:org/repo-a", "branch": "main"}]
    create_custom_scene("test-lr-preserve", "Preserve", "", RK, [{"id": "issue"}],
                        linked_repos=original)
    update_custom_scene("test-lr-preserve", RK, [{"id": "issue"}])
    scenes = get_scenes(repo_key=RK)
    assert len(scenes) == 1
    assert scenes[0]["linked_repos"] == original



def test_query_scene_by_id_returns_linked_repos():
    from src.domains.mgmt.pipeline_config import create_custom_scene, _query_scene_by_id
    linked = [{"repo_key": "gitcode:org/repo-x", "branch": "main"}]
    create_custom_scene("test-lr-byid", "ByID", "", RK, [{"id": "issue"}],
                        linked_repos=linked)
    scene = _query_scene_by_id("test-lr-byid", repo_key=RK)
    assert scene is not None
    assert scene["linked_repos"] == linked



def test_create_scene_reactivate_updates_linked_repos():
    from src.domains.mgmt.pipeline_config import create_custom_scene, get_scenes
    create_custom_scene("test-lr-react", "React", "", RK, [{"id": "issue"}],
                        linked_repos=[{"repo_key": "gitcode:org/old", "branch": "main"}])
    new_linked = [{"repo_key": "gitcode:org/new", "branch": "dev"}]
    create_custom_scene("test-lr-react", "React", "", RK, [{"id": "issue"}],
                        linked_repos=new_linked)
    scenes = get_scenes(repo_key=RK)
    assert len(scenes) == 1
    assert scenes[0]["linked_repos"] == new_linked



def _seed_repo(dev_scene=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, dev_scene) "
            "VALUES (?,?,?,?,?)",
            (RK, "org", "linked-repos-test", "linked-repos-test", dev_scene))
        db.commit()


def _seed_issue(issue_number, scene_id):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, scene_id) VALUES (?,?,?,?,?)",
            (0, "", RK, issue_number, scene_id))
        db.commit()


def _seed_scene(scene_id, linked_repos=None, advanced_options=None):
    lr_json = json.dumps(linked_repos or [], ensure_ascii=False) if linked_repos else "[]"
    ao = advanced_options or "{}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active, linked_repos, advanced_options) "
            "VALUES (?,?,?,?,?,?,?)",
            (scene_id, "LR Scene", RK, "[]", 1, lr_json, ao))
        db.commit()


def test_read_scene_linked_repos_from_column():
    from src.domains.runtime.pipeline.event_pipeline import _read_scene_linked_repos
    _seed_repo("lr-scene")
    _seed_issue(10, "lr-scene")
    linked = [{"repo_key": "gitcode:org/repo-a", "branch": "main"}]
    _seed_scene("lr-scene", linked_repos=linked)
    result = _read_scene_linked_repos(RK, "#10")
    assert result == linked


def test_read_scene_linked_repos_fallback_to_advanced_options():
    from src.domains.runtime.pipeline.event_pipeline import _read_scene_linked_repos
    _seed_repo("lr-scene-ao")
    _seed_issue(11, "lr-scene-ao")
    linked = [{"repo_key": "gitcode:org/repo-b", "branch": "dev"}]
    ao = json.dumps({"work_branch": "main", "linked_repos": linked})
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active, linked_repos, advanced_options) "
            "VALUES (?,?,?,?,?,?,?)",
            ("lr-scene-ao", "LR Scene", RK, "[]", 1, None, ao))
        db.commit()
    result = _read_scene_linked_repos(RK, "#11")
    assert result == linked


def test_read_scene_linked_repos_empty_when_no_scene():
    from src.domains.runtime.pipeline.event_pipeline import _read_scene_linked_repos
    result = _read_scene_linked_repos(RK, "#999")
    assert result == []


def test_inject_linked_repos_env():
    from src.domains.runtime.pipeline.event_pipeline import _read_scene_linked_repos
    _seed_repo("lr-scene-env")
    _seed_issue(12, "lr-scene-env")
    linked = [{"repo_key": "gitcode:org/repo-c", "branch": "feature"}]
    _seed_scene("lr-scene-env", linked_repos=linked)
    lr = _read_scene_linked_repos(RK, "#12")
    assert lr == linked
    env_val = json.dumps(lr, ensure_ascii=False)
    assert json.loads(env_val) == linked



def test_repogit_ensure_repo_base_multi_exists():
    from src.domains.runtime.engine import repogit
    assert callable(repogit.ensure_repo_base_multi)
    result = repogit.ensure_repo_base_multi([], token="")
    assert result == {}


def test_repogit_ensure_linked_repo_worktrees_exists():
    from src.domains.runtime.engine import repogit
    assert callable(repogit.ensure_linked_repo_worktrees)
    result = repogit.ensure_linked_repo_worktrees([], "invalid-agent", "999", token="")
    assert result == []


def test_repogit_ensure_linked_repo_worktrees_non_git_agent():
    from src.domains.runtime.engine import repogit
    linked = [{"repo_key": "gitcode:org/repo-a", "branch": "main"}]
    result = repogit.ensure_linked_repo_worktrees(linked, "issue", "999", token="")
    assert result == []



def test_create_pr_for_repo_exists():
    from src.domains.runtime.vcs.api_client import create_pr_for_repo
    assert callable(create_pr_for_repo)


def test_vcs_api_client_class_intact():
    from src.domains.runtime.vcs.api_client import VcsApiClient
    client = VcsApiClient("gitcode", "fake-token", "owner", "repo")
    assert hasattr(client, "create_pr")
    assert hasattr(client, "get_pr")
    assert hasattr(client, "merge_pr")
    assert hasattr(client, "get_repo_info")
    assert hasattr(client, "post_issue_comment")
    assert hasattr(client, "get_issue")
    assert hasattr(client, "close_issue")
    assert hasattr(client, "_request")
    assert hasattr(client, "_do_request")



def test_create_scene_request_has_linked_repos():
    from src.domains.mgmt.routes.scenes import CreateSceneRequest
    req = CreateSceneRequest(name="test", nodes=[])
    assert hasattr(req, "linked_repos")
    assert req.linked_repos == []


def test_update_scene_request_has_linked_repos():
    from src.domains.mgmt.routes.scenes import UpdateSceneRequest
    req = UpdateSceneRequest()
    assert hasattr(req, "linked_repos")
    assert req.linked_repos is None


def test_advanced_options_request_has_linked_repos():
    from src.domains.mgmt.routes.scenes import AdvancedOptionsRequest
    req = AdvancedOptionsRequest()
    assert hasattr(req, "linked_repos")
    assert req.linked_repos == []


def test_create_market_scene_request_has_linked_repos():
    from src.domains.mgmt.routes.scenes import CreateMarketSceneRequest
    req = CreateMarketSceneRequest(name="test", nodes=[])
    assert hasattr(req, "linked_repos")


def test_update_market_scene_request_has_linked_repos():
    from src.domains.mgmt.routes.scenes import UpdateMarketSceneRequest
    req = UpdateMarketSceneRequest()
    assert hasattr(req, "linked_repos")



def test_submit_linked_repo_prs_function_exists():
    from src.domains.runtime.engine.agent import _submit_linked_repo_prs
    assert callable(_submit_linked_repo_prs)


def test_submit_linked_repo_prs_non_coding_agent():
    from src.domains.runtime.engine.agent import _submit_linked_repo_prs
    task = {"agent_type": "qa", "issue_id": "#42", "repo_gitcode_token": "fake"}
    env = {"GRAPE_LINKED_WORKTREES": '[{"repo_key":"gitcode:org/repo-a","branch":"main","dir":"/tmp/wt-a"}]'}
    _submit_linked_repo_prs(task, env)
    assert "_linked_pr_results" not in task


def test_submit_linked_repo_prs_no_linked_worktrees_env():
    from src.domains.runtime.engine.agent import _submit_linked_repo_prs
    task = {"agent_type": "coding", "issue_id": "#42", "repo_gitcode_token": "fake"}
    env = {}
    _submit_linked_repo_prs(task, env)
    assert "_linked_pr_results" not in task


def test_submit_linked_repo_prs_no_issue_num():
    from src.domains.runtime.engine.agent import _submit_linked_repo_prs
    task = {"agent_type": "coding", "issue_id": "#0", "repo_gitcode_token": "fake"}
    env = {"GRAPE_LINKED_WORKTREES": '[{"repo_key":"gitcode:org/repo-a","branch":"main","dir":"/tmp/wt-a"}]'}
    _submit_linked_repo_prs(task, env)
    assert "_linked_pr_results" not in task


def test_submit_linked_repo_prs_invalid_json():
    from src.domains.runtime.engine.agent import _submit_linked_repo_prs
    task = {"agent_type": "coding", "issue_id": "#42", "repo_gitcode_token": "fake"}
    env = {"GRAPE_LINKED_WORKTREES": "not-json{"}
    _submit_linked_repo_prs(task, env)
    assert "_linked_pr_results" not in task


def test_submit_linked_repo_prs_nonexistent_worktree_dir():
    from src.domains.runtime.engine.agent import _submit_linked_repo_prs
    task = {"agent_type": "coding", "issue_id": "#42", "repo_gitcode_token": "fake"}
    env = {"GRAPE_LINKED_WORKTREES": '[{"repo_key":"gitcode:org/repo-a","branch":"main","dir":"/tmp/nonexistent-wt-12345"}]'}
    _submit_linked_repo_prs(task, env)
    results = task.get("_linked_pr_results", [])
    assert isinstance(results, list)



def test_submit_direct_linked_prs_function_exists():
    from src.domains.runtime.pipeline.event_pipeline import _submit_direct_linked_prs
    assert callable(_submit_direct_linked_prs)


def test_submit_direct_linked_prs_no_linked_worktrees():
    from src.domains.runtime.pipeline.event_pipeline import _submit_direct_linked_prs
    env_extra = {}
    _submit_direct_linked_prs(env_extra, "gitcode:org/main", "#42", "fake-token")


def test_submit_direct_linked_prs_invalid_json():
    from src.domains.runtime.pipeline.event_pipeline import _submit_direct_linked_prs
    env_extra = {"GRAPE_LINKED_WORKTREES": "not-json{"}
    _submit_direct_linked_prs(env_extra, "gitcode:org/main", "#42", "fake-token")


def test_submit_direct_linked_prs_nonexistent_dir():
    from src.domains.runtime.pipeline.event_pipeline import _submit_direct_linked_prs
    env_extra = {"GRAPE_LINKED_WORKTREES": '[{"repo_key":"gitcode:org/repo-a","branch":"main","dir":"/tmp/nonexistent-wt-direct-99999"}]'}
    _submit_direct_linked_prs(env_extra, "gitcode:org/main", "#42", "fake-token")



def test_repogit_submit_linked_repo_prs_removed():
    from src.domains.runtime.engine import repogit
    assert not hasattr(repogit, "submit_linked_repo_prs")


def test_issue_implementation_repo_is_added_to_task_scope(monkeypatch):
    from src.domains.runtime.pipeline.event_pipeline import _task_linked_repos
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._read_scene_linked_repos",
        lambda repo_key, issue_id: [])
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._issue_implementation_repo",
        lambda repo_key, issue_id: {"repo_key": "gitcode:org/repo-b",
                                    "branch": "main", "target": True})
    assert _task_linked_repos(RK, "#12", {}) == [
        {"repo_key": "gitcode:org/repo-b", "branch": "main", "target": True}
    ]


def test_a2a_target_repo_context_is_added_to_task_scope(monkeypatch):
    from src.domains.runtime.pipeline.event_pipeline import _task_linked_repos
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._read_scene_linked_repos",
        lambda repo_key, issue_id: [])
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._issue_implementation_repo",
        lambda repo_key, issue_id: {})
    evt = {"carried_context": {"target_repo_key": "gitcode:org/repo-b",
                               "target_branch": "main"}}
    assert _task_linked_repos(RK, "#12", evt) == [
        {"repo_key": "gitcode:org/repo-b", "branch": "main", "target": True}
    ]


def test_scene_and_issue_implementation_repos_are_merged(monkeypatch):
    from src.domains.runtime.pipeline.event_pipeline import _task_linked_repos
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._read_scene_linked_repos",
        lambda repo_key, issue_id: [{"repo_key": "gitcode:org/repo-a",
                                     "branch": "main"}])
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._issue_implementation_repo",
        lambda repo_key, issue_id: {"repo_key": "gitcode:org/repo-b", "branch": "dev",
                                    "target": True})
    assert _task_linked_repos(RK, "#12", {}) == [
        {"repo_key": "gitcode:org/repo-a", "branch": "main"},
        {"repo_key": "gitcode:org/repo-b", "branch": "dev", "target": True}
    ]


def test_a2a_target_repo_deduplicates_issue_repo(monkeypatch):
    from src.domains.runtime.pipeline.event_pipeline import _task_linked_repos
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._read_scene_linked_repos",
        lambda repo_key, issue_id: [])
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._issue_implementation_repo",
        lambda repo_key, issue_id: {"repo_key": "gitcode:org/repo-b",
                                    "branch": "main", "target": True})
    evt = {"carried_context": {"target_repo_key": "gitcode:org/repo-b",
                               "target_branch": "dev"}}
    assert _task_linked_repos(RK, "#12", evt) == [
        {"repo_key": "gitcode:org/repo-b", "branch": "dev", "target": True}
    ]
