import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

REPO = "gitcode:foo/bar"


def _patch_scenes_module(monkeypatch, cfgs, pool_results):
    import src.domains.mgmt.pipeline_config as pc
    import src.domains.runtime.engine.engine_select as es

    monkeypatch.setattr(pc, "get_pipeline_config",
                        lambda scene_id, repo_key="": cfgs.get(scene_id))

    def _fake_pool(scene_id, agent_type, repo_key="", user_id=0, issue_creator=""):
        return pool_results.get((scene_id, agent_type), "")

    monkeypatch.setattr(es, "get_scene_pool_engine_ids", _fake_pool)


def _scene(sid, nodes):
    return {"name": sid, "nodes": nodes}

    import src.domains.mgmt.routes.scenes as scenes_mod
    res = scenes_mod.list_scenes_with_pipeline(repo="gitcode:foo/bar")
    s = res["scenes"][0]
    assert s["all_offline"] is True
    assert s["offline_nodes"] == ["coding", "qa"]


def test_partial_offline_node_not_flagged_when_pool_ok(monkeypatch):
    scene_list = [{
        "id": "scene_ok", "name": "ok", "display_name": "ok",
        "description": "", "work_branch": "main", "created_by": "",
        "scene_type": "standard", "pr_subscription_enabled": 0, "linked_repos": [],
        "nodes": [{"tag": "coding", "skill": "s1", "engine_runtime_ids": [1]}],
    }]
    _patch_scenes_module(monkeypatch, scene_list,
                         {("scene_ok", "coding"): "[1]"})
    import src.domains.mgmt.routes.scenes as scenes_mod
    res = scenes_mod.list_scenes_with_pipeline(repo="gitcode:foo/bar")
    s = res["scenes"][0]
    assert s["all_offline"] is False
    assert s["offline_nodes"] == []


def test_no_engine_binding_node_skipped(monkeypatch):
    scene_list = [{
        "id": "scene_nb", "name": "nb", "display_name": "nb",
        "description": "", "work_branch": "main", "created_by": "",
        "scene_type": "standard", "pr_subscription_enabled": 0, "linked_repos": [],
        "nodes": [{"tag": "coding", "skill": "s1"}],
    }]
    _patch_scenes_module(monkeypatch, scene_list, {})
    import src.domains.mgmt.routes.scenes as scenes_mod
    res = scenes_mod.list_scenes_with_pipeline(repo="gitcode:foo/bar")
    s = res["scenes"][0]
    assert s["all_offline"] is False
    assert s["offline_nodes"] == []


def test_disabled_node_skipped(monkeypatch):
    scene_list = [{
        "id": "scene_dis", "name": "dis", "display_name": "dis",
        "description": "", "work_branch": "main", "created_by": "",
        "scene_type": "standard", "pr_subscription_enabled": 0, "linked_repos": [],
        "nodes": [{"tag": "coding", "skill": "s1", "engine_runtime_ids": [1],
                   "enabled": False}],
    }]
    _patch_scenes_module(monkeypatch, scene_list,
                         {("scene_dis", "coding"): None})
    import src.domains.mgmt.routes.scenes as scenes_mod
    res = scenes_mod.list_scenes_with_pipeline(repo="gitcode:foo/bar")
    s = res["scenes"][0]
    assert s["all_offline"] is False


def test_sre_unbound_flagged(monkeypatch):
    scene_list = [{
        "id": "scene_sre", "name": "sre", "display_name": "sre",
        "description": "", "work_branch": "main", "created_by": "",
        "scene_type": "standard", "pr_subscription_enabled": 0, "linked_repos": [],
        "nodes": [
            {"tag": "sre", "skill": "s3"},
            {"tag": "coding", "skill": "s1", "engine_runtime_ids": [1]},
        ],
    }]
    _patch_scenes_module(monkeypatch, scene_list,
                         {("scene_sre", "coding"): "[1]"})
    import src.domains.mgmt.routes.scenes as scenes_mod
    res = scenes_mod.list_scenes_with_pipeline(repo="gitcode:foo/bar")
    s = res["scenes"][0]
    assert s["sre_unbound"] is False
    assert s["all_offline"] is False
    assert s["offline_nodes"] == []


def test_pool_check_exception_degrades(monkeypatch):
    scene_list = [{
        "id": "scene_err", "name": "err", "display_name": "err",
        "description": "", "work_branch": "main", "created_by": "",
        "scene_type": "standard", "pr_subscription_enabled": 0, "linked_repos": [],
        "nodes": [{"tag": "coding", "skill": "s1", "engine_runtime_ids": [1]}],
    }]
    import src.domains.runtime.engine.engine_select as es

    def _boom(*a, **kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(es, "get_scene_pool_engine_ids", _boom)
    import src.domains.mgmt.pipeline_config as pc
    import src.domains.mgmt.routes.scenes as scenes_mod
    monkeypatch.setattr(pc, "get_scenes", lambda repo_key="": scene_list)
    monkeypatch.setattr(pc, "get_pipeline_config",
                        lambda scene_id, repo_key="": None)
    res = scenes_mod.list_scenes_with_pipeline(repo="gitcode:foo/bar")
    s = res["scenes"][0]
    assert s["all_offline"] is False
    assert s["offline_nodes"] == []
