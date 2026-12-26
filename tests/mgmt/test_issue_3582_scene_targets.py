import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_issue_3582_scene_targets.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

sys.path.insert(0, ROOT)

import json

import pytest

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock
from src.domains.runtime.routes.webhook import _scene_node_check
from src.api.scene_targets import resolve_scene_targets
from src.domains.mgmt.pipeline_config import invalidate_scene_cache

init_database()

REPO = "gitcode:org/issue3582"


@pytest.fixture(autouse=True)
def _clean():
    invalidate_scene_cache()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM skill WHERE skill_name LIKE 'issue3582-%'")
        db.commit()
    yield
    invalidate_scene_cache()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM skill WHERE skill_name LIKE 'issue3582-%'")
        db.commit()


@pytest.fixture(autouse=True, scope="module")
def _restore_shared_db_env():
    yield
    os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_sessions.db")


def _set_issue(number, scene_id):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, scene_id) "
            "VALUES (0,'',?,?,?)", (REPO, number, scene_id))
        db.commit()


def _set_scene(scene_id, nodes):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, "
            "is_active) VALUES (?,?,?,?,1)",
            (scene_id, scene_id, REPO, json.dumps(nodes)))
        db.commit()


def _mk_user_skill(sname):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO skill (skill_name, display_name, description, agent_type, "
            "skill_path, file_path, scope, owner_id, is_active) "
            "VALUES (?,?,?,?,?,?, 'user', 'u1', 1)",
            (sname, sname, "desc", "issue", sname, ""))
        db.commit()


def test_t1_same_source_valid_targets():
    nodes = [{"id": "issue"}, {"id": "coding", "skill": "coding-cli"},
             {"id": "qa", "enabled": False}]
    _set_issue(1, "scene-3582")
    _set_scene("scene-3582", nodes)
    detail = resolve_scene_targets("scene-3582", repo_key=REPO)
    ck = _scene_node_check(REPO, 1, "coding")
    assert ck["in_scene"] is True
    assert ck["valid_targets"] == detail["valid_targets"] == ["issue", "coding"]


def test_t2_every_valid_target_passes_handoff_check():
    nodes = [{"id": "vod"}, {"id": "issue"}, {"id": "coding"}, {"id": "qa"}]
    _set_issue(2, "scene-3582")
    _set_scene("scene-3582", nodes)
    for target in resolve_scene_targets("scene-3582", repo_key=REPO)["valid_targets"]:
        assert _scene_node_check(REPO, 2, target)["in_scene"] is True, target


def test_t3_invalid_target_409_structured_reason_and_targets():
    _set_issue(3, "scene-3582")
    _set_scene("scene-3582", [{"id": "coding"}, {"id": "qa"}])
    ck = _scene_node_check(REPO, 3, "nonexistent-agent")
    assert ck["in_scene"] is False
    assert ck["conflict_reason"] == "not_in_scene"
    assert sorted(ck["valid_targets"]) == ["coding", "qa"]


def test_t4_disabled_node_excluded_and_conflict_reason():
    _set_issue(4, "scene-3582")
    _set_scene("scene-3582", [{"id": "coding"}, {"id": "qa", "enabled": False}])
    detail = resolve_scene_targets("scene-3582", repo_key=REPO)
    assert "qa" not in detail["valid_targets"]
    ck = _scene_node_check(REPO, 4, "qa")
    assert ck["in_scene"] is False
    assert ck["conflict_reason"] == "node_disabled"
    assert ck["valid_targets"] == ["coding"]


def test_t5_unresolvable_skill_excluded_and_conflict_reason():
    _mk_user_skill("issue3582-user-skill")
    _set_issue(5, "scene-3582")
    _set_scene("scene-3582",
               [{"id": "coding"},
                {"id": "issue", "skill": "issue3582-user-skill"}])
    detail = resolve_scene_targets("scene-3582", repo_key=REPO)
    assert "issue" not in detail["valid_targets"]
    ck = _scene_node_check(REPO, 5, "issue")
    assert ck["in_scene"] is False
    assert ck["conflict_reason"] == "skill_unresolvable"
    assert ck["valid_targets"] == ["coding"]


def test_t6_scene_change_syncs_both_reads():
    _set_issue(6, "scene-3582")
    _set_scene("scene-3582", [{"id": "coding"}])
    assert _scene_node_check(REPO, 6, "qa")["in_scene"] is False
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE devops_pipeline_scene SET nodes_json=? "
                  "WHERE scene_id=? AND repo_key=?",
                  (json.dumps([{"id": "coding"}, {"id": "qa"}]), "scene-3582", REPO))
        db.commit()
    invalidate_scene_cache()
    detail = resolve_scene_targets("scene-3582", repo_key=REPO)
    ck = _scene_node_check(REPO, 6, "qa")
    assert detail["valid_targets"] == ["coding", "qa"]
    assert ck["in_scene"] is True
    assert ck["valid_targets"] == detail["valid_targets"]



def test_t7_valid_targets_are_dispatchable_roles_only():
    _set_issue(7, "scene-3582")
    _set_scene("scene-3582", [
        {"id": "coding", "tag": "开发编码"},
        {"id": "qa", "tag": "qa"},
        {"tag": "sre"},
        {"id": "chat", "tag": "chat"},
    ])
    detail = resolve_scene_targets("scene-3582", repo_key=REPO)
    assert detail["valid_targets"] == ["coding", "qa", "sre"]
    assert _scene_node_check(REPO, 7, "coding")["in_scene"] is True
    assert _scene_node_check(REPO, 7, "开发编码")["in_scene"] is False
    assert _scene_node_check(REPO, 7, "chat")["in_scene"] is False


def test_t7b_node_with_id_and_tag_both_dispatchable_emits_both_roles():
    _set_issue(70, "scene-3582")
    _set_scene("scene-3582", [
        {"id": "sre", "tag": "qa"},
    ])
    detail = resolve_scene_targets("scene-3582", repo_key=REPO)
    assert detail["valid_targets"] == ["sre", "qa"]
    assert _scene_node_check(REPO, 70, "sre")["in_scene"] is True
    assert _scene_node_check(REPO, 70, "qa")["in_scene"] is True


def test_t8_unresolved_skill_kept_dispatchable_by_compat_policy():
    _set_issue(8, "scene-3582")
    _set_scene("scene-3582", [
        {"id": "coding", "skill": "issue3582-not-in-skill-table"},
    ])
    detail = resolve_scene_targets("scene-3582", repo_key=REPO)
    assert detail["valid_targets"] == ["coding"]
    assert _scene_node_check(REPO, 8, "coding")["in_scene"] is True


def _client_and_managed_repo(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.deps import get_user_or_none, get_current_user_or_api_key
    import src.api.session_store as store
    import src.domains.mgmt.user.db as user_db

    user = {"id": 1, "username": "alice", "auth_type": "jwt"}
    app.dependency_overrides[get_user_or_none] = lambda: user
    app.dependency_overrides[get_current_user_or_api_key] = lambda: user
    monkeypatch.setattr(user_db, "get_managed_repos",
                        lambda *a, **k: [{"repo_key": REPO}])
    monkeypatch.setattr(store, "is_agent_enabled", lambda *a, **k: True)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR IGNORE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (REPO, "org", "issue3582", "org/issue3582"))
        db.commit()
    return TestClient(app), app


def test_t9_route_scene_detail_exposes_available_targets(monkeypatch):
    _set_issue(9, "scene-3582")
    _set_scene("scene-3582", [
        {"id": "coding", "tag": "coding-agent"},
        {"id": "qa", "tag": "qa", "enabled": False},
    ])
    client, app = _client_and_managed_repo(monkeypatch)
    try:
        r = client.get("/api/scenes/scene-3582?repo=org/issue3582")
        assert r.status_code == 200, r.text
        body = r.json()
        assert [n["id"] for n in body["available_nodes"]] == ["coding"]
        assert [n["id"] for n in body["nodes"]] == ["coding", "qa"]
        assert body["valid_targets"] == ["coding"]
        assert body["valid_targets"] == _scene_node_check(
            REPO, 9, "coding")["valid_targets"]
    finally:
        app.dependency_overrides.clear()


def test_t10_route_a2a_409_structured_reason_and_targets(monkeypatch):
    _set_issue(10, "scene-3582")
    _set_scene("scene-3582", [
        {"id": "coding", "tag": "coding-agent"},
        {"id": "qa", "tag": "qa", "enabled": False},
    ])
    client, app = _client_and_managed_repo(monkeypatch)
    try:
        payload = {"repository": "org/issue3582", "issue_number": "10",
                   "context": "issue3582 route 409"}
        r = client.post("/api/a2a", json={"agent": "sre", "payload": payload})
        assert r.status_code == 409, r.text
        data = r.json()
        assert data["conflict_reason"] == "not_in_scene"
        assert data["valid_targets"] == ["coding"]
        assert data["skipped"] == "not_in_scene"
        assert data["ok"] is False
        assert data["reason"] and isinstance(data["detail"], dict)
        assert data["handoff_result"] == "rejected"

        r2 = client.post("/api/a2a", json={"agent": "qa", "payload": payload})
        assert r2.status_code == 409, r2.text
        data2 = r2.json()
        assert data2["conflict_reason"] == "node_disabled"
        assert data2["skipped"] == "not_in_scene"
        assert data2["valid_targets"] == ["coding"]
        assert data2["ok"] is False and data2["reason"]
    finally:
        app.dependency_overrides.clear()


def test_t11_every_detail_valid_target_is_post_accepted(monkeypatch):
    _set_issue(11, "scene-3582")
    _set_scene("scene-3582", [
        {"id": "vod"}, {"id": "issue"},
        {"id": "coding", "tag": "开发编码"},
        {"id": "qa"}, {"id": "sre"},
    ])
    client, app = _client_and_managed_repo(monkeypatch)
    import src.api.a2a_terminal_guard as _tg
    monkeypatch.setattr(_tg, "guard_terminal_dispatch", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.routes.webhook.run_a2a_dispatch",
                        lambda *a, **k: {"status": "ok", "seq": 0})
    try:
        r = client.get("/api/scenes/scene-3582?repo=org/issue3582")
        assert r.status_code == 200, r.text
        targets = r.json()["valid_targets"]
        assert sorted(targets) == ["coding", "issue", "qa", "sre", "vod"]
        for target in targets:
            rr = client.post("/api/a2a", json={"agent": target, "payload": {
                "repository": "org/issue3582", "issue_number": "11",
                "context": f"t11 {target}"}})
            assert rr.status_code not in (400, 409), (target, rr.status_code, rr.text)
    finally:
        app.dependency_overrides.clear()


def test_t12_node_write_paths_invalidate_scene_cache():
    from src.domains.mgmt.public import scene_nodes_write_by_id
    _set_issue(12, "scene-3582")
    _set_scene("scene-3582", [{"id": "coding"}])
    assert resolve_scene_targets("scene-3582", repo_key=REPO)["valid_targets"] == ["coding"]
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM devops_pipeline_scene WHERE scene_id=? AND repo_key=?",
                  ("scene-3582", REPO))
        row_id = c.fetchone()[0]
        changed = scene_nodes_write_by_id(
            json.dumps([{"id": "coding"}, {"id": "qa"}]),
            "2026-11-20T00:00:00", row_id, c)
        db.commit()
    assert changed == 1
    assert resolve_scene_targets("scene-3582", repo_key=REPO)["valid_targets"] == ["coding", "qa"]
    assert _scene_node_check(REPO, 12, "qa")["in_scene"] is True


def test_t12b_set_scene_nodes_write_path_invalidates_cache(monkeypatch):
    from contextlib import contextmanager
    import src.kernel.db_registry as dbr
    import src.domains.mgmt.pipeline_config as pc
    from src.domains.mgmt import public as mgmt_pub

    class _FakeCursor:
        rowcount = 1

        def __init__(self):
            self.queries = []

        def execute(self, sql, params=()):
            self.queries.append(sql)

        def fetchone(self):
            return ('[{"id": "coding"}]',)

    fake = _FakeCursor()

    @contextmanager
    def _fake_cursor_ctx(domain):
        yield fake

    invalidated = []
    monkeypatch.setattr(dbr, "cursor", _fake_cursor_ctx)
    monkeypatch.setattr(pc, "invalidate_scene_cache",
                        lambda scene_id="", repo_key="": invalidated.append((scene_id, repo_key)))
    out = mgmt_pub.set_scene_nodes(
        json.dumps([{"id": "coding"}, {"id": "qa"}]),
        scene_id="scene-3582", repo_key=REPO)
    assert out["action"] == "updated"
    assert invalidated == [("scene-3582", REPO)]



ORG_SCENE_NODES = [
    {"id": "org_intake", "tag": "issue", "skill": "org-intake-cli",
     "enabled": True, "next": "org_dispatch", "handoff": "a2a"},
    {"id": "org_dispatch", "tag": "coding", "skill": "org-dispatch-cli",
     "enabled": True, "next": "org_aggregate", "handoff": "a2a"},
    {"id": "org_aggregate", "tag": "qa", "skill": "org-aggregate-cli",
     "enabled": True, "next": "done", "handoff": "complete"},
]


def test_t13_org_scene_tag_roles_resolve_and_route_accepts(monkeypatch):
    _set_issue(13, "org-scene-3582")
    _set_scene("org-scene-3582", ORG_SCENE_NODES)
    detail = resolve_scene_targets("org-scene-3582", repo_key=REPO)
    assert detail["valid_targets"] == ["issue", "coding", "qa"]
    assert [n["id"] for n in detail["available_nodes"]] == [
        "org_intake", "org_dispatch", "org_aggregate"]
    for role, node_id in (("issue", "org_intake"),
                           ("coding", "org_dispatch"),
                           ("qa", "org_aggregate")):
        ck = _scene_node_check(REPO, 13, role)
        assert ck["in_scene"] is True, role
        assert ck["node"]["id"] == node_id, role
        assert ck["valid_targets"] == ["issue", "coding", "qa"]
    assert _scene_node_check(REPO, 13, "org_dispatch")["in_scene"] is True
    ck_sre = _scene_node_check(REPO, 13, "sre")
    assert ck_sre["in_scene"] is False
    assert ck_sre["conflict_reason"] == "not_in_scene"
    assert ck_sre["node"] is None

    client, app = _client_and_managed_repo(monkeypatch)
    import src.api.a2a_terminal_guard as _tg
    monkeypatch.setattr(_tg, "guard_terminal_dispatch", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.routes.webhook.run_a2a_dispatch",
                        lambda *a, **k: {"status": "ok", "seq": 0})
    try:
        for target in ("issue", "coding", "qa"):
            rr = client.post("/api/a2a", json={"agent": target, "payload": {
                "repository": "org/issue3582", "issue_number": "13",
                "context": f"t13 org {target}"}})
            assert rr.status_code not in (400, 409), (target, rr.status_code, rr.text)
        r409 = client.post("/api/a2a", json={"agent": "sre", "payload": {
            "repository": "org/issue3582", "issue_number": "13",
            "context": "t13 org sre"}})
        assert r409.status_code == 409, r409.text
        body = r409.json()
        assert body["skipped"] == "not_in_scene"
        assert body["conflict_reason"] == "not_in_scene"
        assert body["valid_targets"] == ["issue", "coding", "qa"]
    finally:
        app.dependency_overrides.clear()


def test_t13b_org_scene_409_contract_fields_restored(monkeypatch):
    _set_issue(14, "org-scene-3582")
    _set_scene("org-scene-3582", [
        ORG_SCENE_NODES[0],
        dict(ORG_SCENE_NODES[2], enabled=False),
    ])
    client, app = _client_and_managed_repo(monkeypatch)
    try:
        r = client.post("/api/a2a", json={"agent": "qa", "payload": {
            "repository": "org/issue3582", "issue_number": "14",
            "context": "t13b disabled org qa"}})
        assert r.status_code == 409, r.text
        body = r.json()
        assert body["skipped"] == "not_in_scene"
        assert body["conflict_reason"] == "node_disabled"
        assert body["ok"] is False
        assert body["reason"]
        assert isinstance(body["detail"], dict)
        assert body["detail"]["conflict_reason"] == "node_disabled"
        assert body["handoff_result"] == "rejected"
        assert body["source_seq"] == 0
        assert body["valid_targets"] == ["issue"]
    finally:
        app.dependency_overrides.clear()
