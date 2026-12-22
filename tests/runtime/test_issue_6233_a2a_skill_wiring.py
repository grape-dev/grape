"""Issue #6233：A2A 入口把 context 点名目标技能随 a2a_event / 任务书下发。

本用例覆盖入口接线（选择层本身由 test_issue_6233_a2a_skill_selection 覆盖）：
点名技能时，a2a_event payload 携带 skill_name / skill_id / skill_origin，
且 `run_a2a_dispatch` 收到目标 skill（而非场景节点 bound 技能）。
"""
import json
import os
from unittest.mock import patch

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault(
    "DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_6233_skill_wiring.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

REPO = "gitcode:example-org/skill-repo"
ISSUE = "6233"


def _clean():
    with db_lock:
        c = db.cursor()
        for table in ("issue", "events", "devops_pipeline_scene", "managed_repos"):
            c.execute(f"DELETE FROM {table} WHERE repo_key=?", (REPO,))
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (REPO, "example-org", "skill-repo", "example-org/skill-repo"))
        c.execute(
            "INSERT INTO devops_pipeline_scene "
            "(scene_id, name, display_name, repo_key, nodes_json, is_active) "
            "VALUES (?,?,?,?,?,1)",
            ("default", "Default", "Default", REPO,
             json.dumps([{"id": "coding", "tag": "coding",
                          "skill": "flywheel-review"}])))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, scene_id) "
            "VALUES (0, '', ?, ?, 'processing', ?)", (REPO, ISSUE, "default"))
        db.commit()


def _body(context):
    return {
        "agent": "coding",
        "payload": {
            "repository": "example-org/skill-repo",
            "account": "example-org/skill-repo",
            "issue_number": ISSUE,
            "context": context,
        },
    }


def _post(body):
    from fastapi.testclient import TestClient

    from src.api.main import app
    _session = {"session_key": "sess-6233", "user_id": 0, "username": ""}
    ctx = [
        patch("src.domains.runtime.routes.webhook._authorize_a2a",
              return_value=_session),
        patch("src.domains.runtime.routes.webhook._a2a_repo_fallback_check",
              return_value="ok"),
        patch("src.domains.runtime.routes.webhook._a2a_register_repo"),
        patch("src.domains.mgmt.pipeline_config.get_pipeline_config",
              return_value={"display_name": "Default",
                            "nodes": [{"id": "coding", "tag": "coding",
                                       "skill": "flywheel-review"}]}),
    ]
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


def test_context_named_skill_carried_in_event_and_task_book():
    captured = {}

    def _fake_dispatch(repo_key, seq, agent_name, evt, **kwargs):
        captured["evt"] = evt
        captured["kwargs"] = kwargs
        return {"status": "ok", "seq": seq, "agent": agent_name}

    target = {"skill_name": "flywheel-gate", "skill_id": 77,
              "skill_path": "flywheel-gate", "origin": "context_named",
              "reason": "context_named_skill"}
    with patch("src.domains.runtime.engine.a2a_skill_selection.select_target_skill",
               return_value=target), \
            patch("src.domains.runtime.routes.webhook.run_a2a_dispatch",
                  side_effect=_fake_dispatch):
        resp = _post(_body("flywheel-gate 接办后续审查"))

    assert resp.status_code == 200, resp.text
    payload = captured["evt"]["payload"]
    assert payload["skill_name"] == "flywheel-gate"
    assert payload["skill_id"] == 77
    assert payload["skill_origin"] == "context_named"
    assert captured["evt"]["_skill_origin"] == "context_named"
    assert captured["evt"]["_env_extra"]["GRAPE_SKILL_ORIGIN"] == "context_named"
    # 任务书（派发参数）使用点名技能，而非场景节点绑定的 flywheel-review。
    assert captured["kwargs"]["skill_name"] == "flywheel-gate"
    assert captured["kwargs"]["skill_id"] == 77

def test_cross_pipeline_handoff_carries_context_named_skill():
    # 跨流水线交办路径同样使用 context 点名技能，不退回目标节点 bound 技能。
    from src.domains.runtime.routes import webhook

    target = {"skill_name": "flywheel-gate", "skill_id": 77,
              "skill_path": "flywheel-gate", "origin": "context_named",
              "reason": "context_named_skill"}
    captured = {}

    def _fake_handoff(repo_key, seq, node, evt, **kwargs):
        captured["evt"] = evt
        captured["kwargs"] = kwargs
        return {"status": "ok", "seq": seq, "agent": node}

    patches = [
        patch("src.domains.runtime.engine.a2a_skill_selection.select_target_skill",
              return_value=target),
        patch("src.domains.mgmt.pipeline_config.get_pipeline_config",
              return_value={"display_name": "Vod",
                            "nodes": [{"id": "vod", "tag": "vod",
                                       "skill": "flywheel-review"}]}),
        patch("src.domains.mgmt.pipeline_config.scene_exists_in_repo",
              return_value=True),
        patch("src.api.session_store.get_scene_work_branch", return_value=""),
        patch.object(webhook, "_resolve_cross_repo_issue_number",
                     return_value=(ISSUE, "")),
        patch.object(webhook, "_has_active_a2a_event", return_value=0),
        patch("src.api.session_store.get_issue_assignee", return_value=""),
        patch("src.api.session_store.set_issue_stage"),
        patch.object(webhook, "_refresh_issue_scene_after_handoff",
                     return_value="target-scene"),
        patch("src.api.session_store._sync_issue_fields"),
        patch("src.domains.runtime.event_store.append_event", return_value=1),
        patch.object(webhook, "_dispatch_handoff_a2a", side_effect=_fake_handoff),
    ]
    for _p in patches:
        _p.start()
    try:
        res = webhook._cross_pipeline_handoff(
            REPO, ISSUE, "target-scene", "vod", {}, "assignee",
            None, "flywheel-gate 接办后续审查", "example-org/skill-repo",
            "example-org/skill-repo")
    finally:
        for _p in reversed(patches):
            _p.stop()

    assert res.get("ok") is True, res
    payload = captured["evt"]["payload"]
    assert payload["skill_name"] == "flywheel-gate"
    assert payload["skill_origin"] == "context_named"
    assert captured["evt"]["_skill_origin"] == "context_named"
    assert captured["kwargs"]["skill_name"] == "flywheel-gate"


def test_resolve_continuation_target_uses_context_named_skill():
    from src.domains.runtime import a2a_dispatch

    target = {"skill_name": "flywheel-gate", "skill_id": 77,
              "skill_path": "flywheel-gate", "origin": "context_named",
              "reason": "context_named_skill"}
    patches = [
        patch("src.domains.runtime.engine.a2a_skill_selection.select_target_skill",
              return_value=target),
        patch("src.api.session_store.get_issue_stage",
              return_value={"owner_agent": "coding", "stage": "coding"}),
        patch("src.api.session_store.get_issue_scene",
              return_value=("default", 0)),
        patch("src.domains.mgmt.pipeline_config.get_node_by_tag",
              return_value={"id": "coding", "skill": "flywheel-review"}),
    ]
    for _p in patches:
        _p.start()
    try:
        info = a2a_dispatch._resolve_continuation_target(
            REPO, ISSUE, "flywheel-gate 接办后续审查")
    finally:
        for _p in reversed(patches):
            _p.stop()

    assert info["skill_name"] == "flywheel-gate"
    assert info["skill_origin"] == "context_named"
