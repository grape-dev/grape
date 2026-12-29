"""Issue #7725 regression: repo default scene resolution and scene node counts."""

import asyncio
import json
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock


def _repo_key(prefix="r7725"):
    return f"gitcode:test7725/{prefix}-{uuid.uuid4().hex[:10]}"


def _create_scene(repo_key, scene_id, nodes):
    from src.domains.mgmt.pipeline_config import create_custom_scene
    create_custom_scene(
        scene_id=scene_id, name=f"name-{scene_id}", description="",
        repo_key=repo_key, nodes=nodes)


def _add_repo(repo_key, dev_scene=""):
    from src.domains.mgmt.user.db import add_managed_repo
    owner, name = repo_key.split(":", 1)[1].split("/", 1)
    add_managed_repo(repo_key, owner, name, dev_scene=dev_scene)


def _cleanup(repo_key):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (repo_key,))
        c.execute("DELETE FROM issue_state WHERE repo_key=?", (repo_key,))
        c.execute("DELETE FROM events WHERE repo_key=?", (repo_key,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (repo_key,))
        db.commit()


@pytest.fixture
def repo():
    repo_key = _repo_key()
    yield repo_key
    _cleanup(repo_key)


def _dashboard(repo_key, monkeypatch):
    from src.domains.insight.routes import dashboard as dash
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda user, rk: None)
    monkeypatch.setattr("src.api.session_store.get_agent_type_enable", lambda at: True)
    owner, name = repo_key.split(":", 1)[1].split("/", 1)
    return dash.get_dashboard(owner, name, user={"id": "7725", "username": "tester"})


def _create_issue_scene(repo_key, monkeypatch):
    from src.domains.runtime.issues_center import create_task_via_issue, TaskCreateBody
    from src.api import session_store as _ss
    calls = []

    def _fake_set_issue_scene(rk, iid, sid, scene_user_id=0):
        calls.append((rk, iid, sid, scene_user_id))

    monkeypatch.setattr("src.domains.runtime.issues_center._find_open_issue_by_title",
                        lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.issues_center._create_issue_unified",
                        lambda *a, **k: {"number": 9117725})
    monkeypatch.setattr("src.api.deps.get_user_token_for_repo",
                        lambda *a, **k: "fake_token")
    monkeypatch.setattr("src.domains.runtime.issues_center._get_user_id_by_gitcode",
                        lambda *a, **k: 1)
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                        lambda *a, **k: {"seq": 0, "ok": True})
    monkeypatch.setattr(_ss, "set_issue_scene", _fake_set_issue_scene)
    asyncio.run(create_task_via_issue(
        TaskCreateBody(repo_key=repo_key, title="T7725", description="d", scene_id=""),
        {"id": 1, "username": "tester", "auth_type": "jwt"}))
    return calls[-1][2] if calls else ""


class TestDefaultSceneConsistency:
    def test_set_default_scene_dashboard_and_new_issue_agree(self, repo, monkeypatch):
        from src.domains.mgmt.routes import repos as repos_route
        from src.domains.mgmt.routes.repos import SetDefaultSceneBody
        from src.domains.mgmt.user.db import get_repo_scene

        _add_repo(repo)
        scene_a = f"custom-{uuid.uuid4().hex[:8]}"
        scene_b = f"custom-{uuid.uuid4().hex[:8]}"
        _create_scene(repo, scene_a, [{"id": "vod", "skill": "vod-cli"}])
        _create_scene(repo, scene_b, [{"id": "vod", "skill": "vod-cli"},
                                      {"id": "issue", "skill": "issue-cli"}])
        monkeypatch.setattr(repos_route, "_resolve_scene_recommend_repo_key",
                            lambda owner, r: repo)
        monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a: None)
        monkeypatch.setattr(repos_route, "log_audit", lambda *a, **k: None)
        owner, name = repo.split(":", 1)[1].split("/", 1)

        out = repos_route.set_default_scene(
            owner, name, SetDefaultSceneBody(scene_id=scene_a), {"id": 1, "username": "u"})
        assert out["dev_scene"] == scene_a == get_repo_scene(repo)

        dash = _dashboard(repo, monkeypatch)
        assert dash["dev_scene"] == scene_a
        assert _create_issue_scene(repo, monkeypatch) == scene_a

        out2 = repos_route.set_default_scene(
            owner, name, SetDefaultSceneBody(scene_id=scene_b), {"id": 1, "username": "u"})
        assert out2["dev_scene"] == scene_b == get_repo_scene(repo)
        dash2 = _dashboard(repo, monkeypatch)
        assert dash2["dev_scene"] == scene_b
        assert len(dash2["scene_nodes"]) == 2
        assert _create_issue_scene(repo, monkeypatch) == scene_b

    def test_invalid_foreign_dev_scene_falls_back_consistently(self, repo, monkeypatch):
        from src.domains.mgmt.user.db import get_repo_scene
        from src.domains.mgmt.pipeline_config import resolve_repo_default_scene

        _add_repo(repo)
        scene_a = f"custom-{uuid.uuid4().hex[:8]}"
        scene_b = f"custom-{uuid.uuid4().hex[:8]}"
        _create_scene(repo, scene_a, [{"id": "vod", "skill": "vod-cli"}])
        _create_scene(repo, scene_b, [{"id": "vod", "skill": "vod-cli"}])
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE managed_repos SET dev_scene=? WHERE repo_key=?",
                      ("market-legacy-scene", repo))
            db.commit()

        resolved = resolve_repo_default_scene(repo)
        assert resolved["scene_id"] == ""
        assert resolved["source"] == "invalid_default"
        assert get_repo_scene(repo) == ""

        dash = _dashboard(repo, monkeypatch)
        assert dash["dev_scene"] == ""
        assert _create_issue_scene(repo, monkeypatch) == ""

    def test_builtin_default_without_repo_copy_falls_back_empty_both_ends(self, repo, monkeypatch):
        from src.domains.mgmt.user.db import get_repo_scene
        from src.domains.mgmt.pipeline_config import resolve_repo_default_scene

        _add_repo(repo, dev_scene="default")
        resolved = resolve_repo_default_scene(repo)
        assert resolved["scene_id"] == ""
        assert resolved["source"] == "invalid_default"
        assert get_repo_scene(repo) == ""

        dash = _dashboard(repo, monkeypatch)
        assert dash["dev_scene"] == ""
        assert _create_issue_scene(repo, monkeypatch) == ""

    def test_repo_dev_scene_lookup_error_is_undetermined_and_fails_closed(self, repo, monkeypatch):
        import src.domains.runtime.pipeline.event_pipeline as ep
        from src.domains.mgmt import pipeline_config as pc

        _add_repo(repo, dev_scene="default")
        monkeypatch.setattr(
            "src.domains.mgmt.user.db.get_repo_scene_raw",
            lambda repo_key: (_ for _ in ()).throw(RuntimeError("db down")))
        monkeypatch.setattr(ep, "_issue_authoritative_scene", lambda *a, **k: "")
        assert ep._repo_dev_scene(repo) is None
        assert ep._gate_scene_context(repo, {}, issue_id="#1") == ("", "repo")

        monkeypatch.setattr(
            "src.domains.mgmt.user.db.get_repo_scene_raw",
            lambda repo_key: "some-scene")
        monkeypatch.setattr(
            pc, "scene_exists_in_repo",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("check down")))
        resolved = pc.resolve_repo_default_scene(repo)
        assert resolved["scene_id"] == ""
        assert resolved["source"] == "error"
        assert resolved["valid"] is False

    def test_scene_catalog_reads_row_default_without_per_repo_resolver(self, repo, monkeypatch):
        from src.domains.mgmt import org_dispatch_scene as ods

        scene_a = f"custom-{uuid.uuid4().hex[:8]}"
        _add_repo(repo, dev_scene=scene_a)
        _create_scene(repo, scene_a, [{"id": "vod", "skill": "vod-cli"}])
        monkeypatch.setattr(ods, "list_org_repos", lambda org_id: [{
            "repo_key": repo, "full_name": "test7725/demo", "dev_scene": scene_a,
        }])
        monkeypatch.setattr(
            ods, "get_repo_scene",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("must not be called")))

        catalog = ods.scene_catalog("org-7725")
        row = next(r for r in catalog["repos"] if r["repo_key"] == repo)
        assert row["dev_scene"] == scene_a


class TestSceneWriteSetsDefault:
    def test_apply_market_scene_preserves_configured_default(self, repo):
        from src.domains.mgmt.routes.scenes import apply_market_scene
        from src.domains.mgmt.user.db import get_repo_scene_raw
        market_id = None
        try:
            with db_lock:
                c = db.cursor()
                name = f"mkt-{uuid.uuid4().hex[:8]}"
                c.execute(
                    "INSERT INTO scene_market (name, display_name, source, is_active, nodes_json, onboarding) "
                    "VALUES (?,?,?,?,?,?)",
                    (name, name, "official", 1, "[]", "repo-onboarding"))
                market_id = c.lastrowid
                db.commit()
            user_scene = f"user-{uuid.uuid4().hex[:8]}"
            _add_repo(repo, dev_scene=user_scene)
            _create_scene(repo, user_scene, [{"id": "vod", "skill": "vod-cli"}])
            owner, name_part = repo.split(":", 1)[1].split("/", 1)
            out = apply_market_scene(
                market_id, user={"id": 1, "username": "tester"},
                owner=owner, repo=name_part, repo_key=repo)
            assert out["scene_id"]
            assert get_repo_scene_raw(repo) == user_scene
        finally:
            if market_id:
                with db_lock:
                    db.cursor().execute("DELETE FROM scene_market WHERE id=?", (market_id,))
                    db.commit()

    def test_verified_write_rejects_foreign_scene(self, repo):
        from src.domains.mgmt.user.db import set_repo_scene_verified, get_repo_scene_raw

        _add_repo(repo, dev_scene="keep-default")
        out = set_repo_scene_verified(repo, "foreign-scene")
        assert out["ok"] is False
        assert out["error"] == "scene_not_in_repo"
        assert get_repo_scene_raw(repo) == "keep-default"


class TestSceneNodeCounts:
    def test_lists_and_dashboard_share_node_count(self, repo, monkeypatch):
        from src.domains.mgmt.routes.scenes import list_scenes, list_scenes_with_pipeline
        _add_repo(repo, dev_scene="custom-three")
        nodes_three = [
            {"id": "vod", "skill": "vod-cli"},
            {"id": "issue", "skill": "issue-cli"},
            {"id": "coding", "skill": "coding-cli"},
        ]
        _create_scene(repo, "custom-three", nodes_three)
        _create_scene(repo, "custom-one", [{"id": "vod", "skill": "vod-cli"}])
        user = {"auth_type": "session_token", "repo_key": repo}
        repo_arg = repo.split(":", 1)[1]

        full = list_scenes(user=user, repo=repo_arg)
        by_id = {s["id"]: s for s in full["scenes"]}
        assert by_id["custom-three"]["node_count"] == 3
        assert by_id["custom-one"]["node_count"] == 1
        assert by_id["custom-three"]["node_count"] == len(by_id["custom-three"]["nodes"])

        minimal = list_scenes(user=user, repo=repo_arg, fields="minimal")
        by_id_min = {s["id"]: s for s in minimal["scenes"]}
        assert by_id_min["custom-three"]["nodes"] in ([], None)
        assert by_id_min["custom-three"]["node_count"] == 3
        assert by_id_min["custom-one"]["node_count"] == 1

        piped = list_scenes_with_pipeline(user=user, repo=repo_arg)
        piped_by_id = {s["id"]: s for s in piped["scenes"]}
        assert piped_by_id["custom-three"]["node_count"] == 3
        assert piped_by_id["custom-three"]["pipeline"]["node_count"] == 3
        assert piped_by_id["custom-one"]["node_count"] == 1

        dash = _dashboard(repo, monkeypatch)
        assert dash["dev_scene"] == "custom-three"
        assert len(dash["scene_nodes"]) == 3
        assert by_id["custom-three"]["node_count"] == len(dash["scene_nodes"])

    def test_minimal_node_count_parses_malformed_json_as_zero(self, repo):
        from src.domains.mgmt.routes.scenes import list_scenes
        _add_repo(repo)
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO devops_pipeline_scene "
                "(scene_id, name, repo_key, nodes_json, is_active) VALUES (?,?,?,?,1)",
                ("bad-json", "bad", repo, "{not-json"))
            db.commit()
        user = {"auth_type": "session_token", "repo_key": repo}
        out = list_scenes(user=user, repo=repo.split(":", 1)[1], fields="minimal")
        item = next(s for s in out["scenes"] if s["id"] == "bad-json")
        assert item["node_count"] == 0
        assert item["nodes"] == []
