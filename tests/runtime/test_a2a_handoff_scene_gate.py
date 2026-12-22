"""Cross-pipeline handoff must only target scenes this repository has applied.

Background: the handoff used to validate the target scene through the generic
pipeline-config resolver, whose lookup chain falls back to global rows and the
shared scene template catalog. An agent could therefore hand an issue over to a
catalog-only scene name; the handoff passed, the issue was pinned to a scene the
repository never applied, and dispatch degraded to scene_missing and broadcast
the task to any idle engine with the wrong skill set.

This module uses constructed SQLite rows (never a live database) to cover:
    1. catalog-only scene -> 409 with a structured, actionable error body;
    2. the rejection has no side effects (no issue scene write, no events);
    3. repository-owned scenes still pass the gate and keep the old checks;
    4. the optional dispatch-side strict mode fails explicit dirty bindings.
"""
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
CATALOG_ONLY_SCENE = "template-only-scene"  # exists in the shared catalog only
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


# ───────── 1. catalog-only scene -> 409 with an actionable body ─────────

def test_catalog_only_scene_rejected_even_if_resolver_would_hit():
    """Even when the generic resolver could return a catalog config, reject."""
    _add_issue("")
    _add_scene(LOCAL_SCENE, "Safety Review",
               [{"id": "vod", "tag": "vod"}, {"id": "coding", "tag": "coding"}])
    # Simulates the old fallback: the resolver knows the catalog scene.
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
    # Issue #6516：409 detail 必须含可读 message/reason_code，与顶层一致。
    assert detail["code"] == 409
    assert detail["message"] == data["message"] and detail["message"]
    assert detail["reason_code"] == data["reason_code"]
    assert CATALOG_ONLY_SCENE in data["error_message"]
    assert "Safety Review" in data["error_message"]
    assert data["hint"]
    # Contract parity: a 409 handoff rejection carries the field to fix.
    assert data["missing_fields"] == ["target_scene_id"]


def test_catalog_only_scene_reject_has_no_side_effects():
    """Rejection happens before any write: no scene binding, no events."""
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
    """The suggestion list only contains scenes applied in this repository."""
    _add_scene(LOCAL_SCENE, "Safety Review", [{"id": "coding", "tag": "coding"}])
    _add_scene("scene-alpha", "Shared Analysis", [{"id": "vod", "tag": "vod"}])
    _add_issue("")

    resp = _post(_a2a_body(CATALOG_ONLY_SCENE),
                 config_patch={"display_name": "Skill Authoring Flow",
                               "nodes": [{"id": "coding", "tag": "coding"}]})
    scenes = resp.json()["detail"]["available_scenes"]
    assert sorted(s["name"] for s in scenes) == ["Safety Review", "Shared Analysis"]
    assert CATALOG_ONLY_SCENE not in [s["id"] for s in scenes]


# ───────── 2. repository-owned scene -> gate passes, old checks intact ─────────

def test_unresolvable_scene_keeps_legacy_200_skipped_shape():
    """Unresolvable scenes keep the legacy 200 + skipped shape (not 409).

    The repo gate runs only after a successful resolve, so "scene unknown" and
    "scene known but not applied here" stay distinguishable for callers.
    """
    _add_issue("")
    _add_scene(LOCAL_SCENE, "Safety Review", [{"id": "coding", "tag": "coding"}])

    resp = _post(_a2a_body("unknown-scene"), config_patch=None)  # resolver returns None

    data = resp.json()
    assert resp.status_code == 200, resp.text
    assert data.get("ok") is False
    assert data["skipped"] == "target_scene_not_found"
    assert data["error_code"] == A2A_TARGET_SCENE_NOT_FOUND


def test_repo_scene_handoff_succeeds_and_binds_scene():
    """Positive path: repo scene handoff succeeds and refreshes the issue scene."""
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
    """Every applied scene is returned so callers never read a partial set."""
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
    """The suggestion list uses a stable id + display-name shape."""
    _add_scene(LOCAL_SCENE, "Safety Review", [])
    opts = wh._repo_scene_options(REPO)
    assert opts == [{"id": LOCAL_SCENE, "name": "Safety Review"}]


# ───────── 3. optional dispatch-side strict mode (default off) ─────────

def test_strict_dispatch_flag_default_off(monkeypatch):
    from src.domains.runtime import a2a_dispatch
    monkeypatch.delenv("GRAPE_DISPATCH_SCENE_STRICT", raising=False)
    assert a2a_dispatch._scene_strict_dispatch() is False
    monkeypatch.setenv("GRAPE_DISPATCH_SCENE_STRICT", "1")
    assert a2a_dispatch._scene_strict_dispatch() is True


def test_strict_dispatch_fails_explicit_missing_scene(monkeypatch):
    """Explicit dirty binding + strict mode -> failed event, no dispatch."""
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
    # A hard failure, not a soft skip: no `skipped` key that would imply
    # ok/reason/detail semantics.
    assert "skipped" not in res


def test_deterministic_rejection_is_not_retried(monkeypatch):
    """A scene-gate rejection is terminal: the retry loop must not re-dispatch."""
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
    """Tasks with no explicit scene binding keep the legacy dispatch path."""
    from src.domains.runtime import a2a_dispatch
    from src.domains.runtime.event_store import append_event

    monkeypatch.setenv("GRAPE_DISPATCH_SCENE_STRICT", "1")
    _add_issue("")  # no explicit binding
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