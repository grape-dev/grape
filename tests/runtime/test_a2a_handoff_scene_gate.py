import json
import os
from unittest.mock import patch

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault(
    "DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_a2a_handoff_scene_gate.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

from src.domains.runtime.routes import webhook as wh
from src.kernel.repo_key import (
    A2A_TARGET_SCENE_NOT_FOUND,
    A2A_TARGET_SCENE_NOT_IN_REPO,
)

REPO = "gitcode:example-org/gate-repo"
ISSUE = "42"
CATALOG_ONLY_SCENE = "template-only-scene"
LOCAL_SCENE = "default"


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO,))
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (REPO, "example-org", "gate-repo", "example-org/gate-repo"))
        db.commit()


def _add_scene(scene_id, name, nodes=()):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO devops_pipeline_scene "
            "(scene_id, name, display_name, repo_key, nodes_json, is_active) "
            "VALUES (?,?,?,?,?,1)",
            (scene_id, name, name, REPO, json.dumps(list(nodes))))
        db.commit()


def _add_issue(scene_id=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, scene_id) "
            "VALUES (0, '', ?, ?, 'processing', ?)", (REPO, ISSUE, scene_id))
        db.commit()


def _issue_scene():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT scene_id FROM issue WHERE repo_key=? AND issue_number=?",
                  (REPO, ISSUE))
        row = c.fetchone()
    return row[0] if row else None


def _event_count(event_type=None):
    with db_lock:
        c = db.cursor()
        if event_type:
            c.execute("SELECT COUNT(*) FROM events WHERE repo_key=? AND event_type=?",
                      (REPO, event_type))
        else:
            c.execute("SELECT COUNT(*) FROM events WHERE repo_key=?", (REPO,))
        return c.fetchone()[0]


def _a2a_body(target_scene, target_node="coding"):
    return {
        "agent": "coding",
        "payload": {
            "repository": "example-org/gate-repo",
            "account": "example-org/gate-repo",
            "issue_number": ISSUE,
            "pr_number": "",
            "context": "handoff scene gate case",
            "target_scene_id": target_scene,
            "target_node": target_node,
        },
    }


_UNSET = object()


def _post(body, config_patch=_UNSET):
    from fastapi.testclient import TestClient

    from src.api.main import app
    _session = {"session_key": "sess-42", "user_id": 0, "username": ""}
    ctx = [
        patch("src.domains.runtime.routes.webhook._authorize_a2a", return_value=_session),
        patch("src.domains.runtime.routes.webhook._a2a_repo_fallback_check", return_value="ok"),
        patch("src.domains.runtime.routes.webhook._a2a_register_repo"),
    ]
    if config_patch is not _UNSET:
        ctx.append(patch("src.domains.mgmt.pipeline_config.get_pipeline_config",
                         return_value=config_patch))
    for _p in ctx:
        _p.start()
    try:
        return TestClient(app).post("/api/a2a", json=body)
    finally:
        for _p in reversed(ctx):
            _p.stop()


def setup_function(_fn):
    _clean()


def teardown_function(_fn):
    _clean()



def test_catalog_only_scene_rejected_even_if_resolver_would_hit():
    _add_issue("")
    _add_scene(LOCAL_SCENE, "Safety Review",
               [{"id": "vod", "tag": "vod"}, {"id": "coding", "tag": "coding"}])
    catalog_cfg = {"display_name": "Skill Authoring Flow",
                   "nodes": [{"id": "coding", "tag": "coding"}]}

    resp = _post(_a2a_body(CATALOG_ONLY_SCENE), config_patch=catalog_cfg)

    assert resp.status_code == 409, resp.text
    data = resp.json()
    assert data["ok"] is False
    assert data["skipped"] == "target_scene_not_in_repo"
    assert data["error_code"] == A2A_TARGET_SCENE_NOT_IN_REPO
    detail = data["detail"]
    assert detail["requested_scene_id"] == CATALOG_ONLY_SCENE
    assert detail["available_scenes"] == [{"id": LOCAL_SCENE, "name": "Safety Review"}]
    assert detail["code"] == 409
    assert detail["message"] == data["message"] and detail["message"]
    assert detail["reason_code"] == data["reason_code"]
    assert CATALOG_ONLY_SCENE in data["error_message"]
    assert "Safety Review" in data["error_message"]
    assert data["hint"]
    assert data["missing_fields"] == ["target_scene_id"]


def test_catalog_only_scene_reject_has_no_side_effects():
    _add_issue("")
    _add_scene(LOCAL_SCENE, "Safety Review", [{"id": "coding", "tag": "coding"}])

    resp = _post(_a2a_body(CATALOG_ONLY_SCENE),
                 config_patch={"display_name": "Skill Authoring Flow",
                               "nodes": [{"id": "coding", "tag": "coding"}]})

    assert resp.status_code == 409, resp.text
    assert _issue_scene() == "", "issue scene must not be rebound to a catalog scene"
    assert _event_count("cross_scene_handoff") == 0
    assert _event_count("a2a_event") == 0


def test_available_scenes_are_repo_scoped():
    _add_scene(LOCAL_SCENE, "Safety Review", [{"id": "coding", "tag": "coding"}])
    _add_scene("scene-alpha", "Shared Analysis", [{"id": "vod", "tag": "vod"}])
    _add_issue("")

    resp = _post(_a2a_body(CATALOG_ONLY_SCENE),
                 config_patch={"display_name": "Skill Authoring Flow",
                               "nodes": [{"id": "coding", "tag": "coding"}]})
    scenes = resp.json()["detail"]["available_scenes"]
    assert sorted(s["name"] for s in scenes) == ["Safety Review", "Shared Analysis"]
    assert CATALOG_ONLY_SCENE not in [s["id"] for s in scenes]



def test_unresolvable_scene_keeps_legacy_200_skipped_shape():
    _add_issue("")
    _add_scene(LOCAL_SCENE, "Safety Review", [{"id": "coding", "tag": "coding"}])

    resp = _post(_a2a_body("unknown-scene"), config_patch=None)

    data = resp.json()
    assert resp.status_code == 200, resp.text
    assert data.get("ok") is False
    assert data["skipped"] == "target_scene_not_found"
    assert data["error_code"] == A2A_TARGET_SCENE_NOT_FOUND


def test_repo_scene_handoff_succeeds_and_binds_scene():
    _add_issue("")
    _add_scene(LOCAL_SCENE, "Safety Review", [{"id": "coding", "tag": "coding"}])
    _cfg = {"display_name": "Safety Review",
            "nodes": [{"id": "coding", "tag": "coding"}]}
    ok_dispatch = {"status": "ok", "seq": 1, "agent": "coding"}

    with patch("src.domains.runtime.routes.webhook.run_a2a_dispatch",
               return_value=ok_dispatch):
        resp = _post(_a2a_body(LOCAL_SCENE), config_patch=_cfg)

    assert resp.status_code == 200, resp.text
    assert _issue_scene() == LOCAL_SCENE
    assert _event_count("cross_scene_handoff") == 1


def test_available_scenes_are_not_silently_truncated():
    for i in range(25):
        _add_scene(f"scene-{i:02d}", f"Scene {i:02d}", [])
    _add_issue("")

    resp = _post(_a2a_body(CATALOG_ONLY_SCENE),
                 config_patch={"display_name": "Skill Authoring Flow",
                               "nodes": [{"id": "coding", "tag": "coding"}]})

    detail = resp.json()["detail"]
    assert len(detail["available_scenes"]) == 25
    assert "Scene 24(scene-24)" in resp.json()["error_message"]


def test_repo_scene_options_shape():
    _add_scene(LOCAL_SCENE, "Safety Review", [])
    opts = wh._repo_scene_options(REPO)
    assert opts == [{"id": LOCAL_SCENE, "name": "Safety Review"}]



def test_strict_dispatch_flag_default_off(monkeypatch):
    from src.domains.runtime import a2a_dispatch
    monkeypatch.delenv("GRAPE_DISPATCH_SCENE_STRICT", raising=False)
    assert a2a_dispatch._scene_strict_dispatch() is False
    monkeypatch.setenv("GRAPE_DISPATCH_SCENE_STRICT", "1")
    assert a2a_dispatch._scene_strict_dispatch() is True


def test_strict_dispatch_fails_explicit_missing_scene(monkeypatch):
    from src.domains.runtime import a2a_dispatch
    from src.domains.runtime.event_store import append_event

    monkeypatch.setenv("GRAPE_DISPATCH_SCENE_STRICT", "1")
    _add_scene(LOCAL_SCENE, "Safety Review", [{"id": "coding", "tag": "coding"}])
    _add_issue(CATALOG_ONLY_SCENE)
    seq = append_event(repo_key=REPO, event_type="a2a_event", title="t",
                       issue_id=f"#{ISSUE}", agent_type="coding", source="a2a",
                       status="dispatched")

    def _boom(*a, **kw):
        raise AssertionError("strict mode must not reach pick_engine/broadcast")

    with patch("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode",
               return_value=False), \
            patch("src.domains.runtime.event_store.find_terminal_event_replay", return_value=None), \
            patch("src.domains.runtime.a2a_dispatch._maybe_pre_dispatch_hold", return_value=None), \
            patch("src.domains.runtime.engine.engine_select.pick_engine", side_effect=_boom):
        res = a2a_dispatch.run_a2a_dispatch(
            REPO, seq, "coding", {"payload": {}}, issue_number=f"#{ISSUE}",
            repository="example-org/gate-repo", guard_state={})

    assert res["status"] == "failed"
    assert res["error_code"] == A2A_TARGET_SCENE_NOT_IN_REPO
    assert "skipped" not in res


def test_deterministic_rejection_is_not_retried(monkeypatch):
    from src.domains.runtime.routes import webhook as _wh

    calls = []

    def _fake_dispatch(*a, **kw):
        calls.append(1)
        return {"status": "failed", "seq": 1, "agent": "coding",
                "error": "scene not applied in repo",
                "error_code": A2A_TARGET_SCENE_NOT_IN_REPO}

    monkeypatch.setattr(_wh, "run_a2a_dispatch", _fake_dispatch)
    res = _wh._dispatch_handoff_a2a(REPO, 1, "coding", {"payload": {}},
                                    ISSUE, "example-org/gate-repo")

    assert len(calls) == 1, f"expected a single dispatch attempt, got {len(calls)}"
    assert res["status"] == "failed"
    assert res["dispatch"]["error_code"] == A2A_TARGET_SCENE_NOT_IN_REPO


def test_strict_dispatch_ignores_issues_without_explicit_scene(monkeypatch):
    from src.domains.runtime import a2a_dispatch
    from src.domains.runtime.event_store import append_event

    monkeypatch.setenv("GRAPE_DISPATCH_SCENE_STRICT", "1")
    _add_issue("")
    seq = append_event(repo_key=REPO, event_type="a2a_event", title="t",
                       issue_id=f"#{ISSUE}", agent_type="coding", source="a2a",
                       status="dispatched")
    seen = {}

    def _pick(*a, **kw):
        seen["picked"] = True

    with patch("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode",
               return_value=False), \
            patch("src.domains.runtime.event_store.find_terminal_event_replay", return_value=None), \
            patch("src.domains.runtime.a2a_dispatch._maybe_pre_dispatch_hold", return_value=None), \
            patch("src.domains.runtime.engine.engine_select.pick_engine", side_effect=_pick):
        res = a2a_dispatch.run_a2a_dispatch(
            REPO, seq, "coding", {"payload": {}}, issue_number=f"#{ISSUE}",
            repository="example-org/gate-repo", guard_state={})

    assert seen.get("picked") is True
    assert res.get("error_code") != A2A_TARGET_SCENE_NOT_IN_REPO
