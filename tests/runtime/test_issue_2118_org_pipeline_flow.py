from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime import scene_precheck
import src.domains.mgmt.pipeline_config as pipeline_config
import src.api.session_store as session_store
import src.domains.runtime.engine.service as engine_service
from src.domains.runtime.engine.service import _auto_advance_after_complete
from src.domains.runtime.pipeline.event_pipeline import (
    _resolve_issue_opened_agent,
    _scene_entry_role,
)
from src.domains.runtime.routes.webhook import _scene_node_check, _scene_node_order


ORG_REPO = "gitcode:issue2118/org-repo"
NORMAL_REPO = "gitcode:issue2118/normal-repo"
SCENE_ID = "custom-org-issue2118-flow"

ORG_NODES = [
    {
        "id": "org_intake", "tag": "issue", "skill": "org-intake-cli",
        "mode": "emit", "next": "org_dispatch", "handoff": "a2a",
        "skip": [], "enabled": True, "auto_advance": True, "engine_runtime_ids": [],
    },
    {
        "id": "org_dispatch", "tag": "coding", "skill": "org-dispatch-cli",
        "mode": "emit", "next": "org_aggregate", "handoff": "a2a",
        "skip": [], "enabled": True, "auto_advance": True, "engine_runtime_ids": [],
    },
    {
        "id": "org_aggregate", "tag": "qa", "skill": "org-aggregate-cli",
        "mode": "emit", "next": "done", "handoff": "complete",
        "skip": [], "enabled": True, "auto_advance": True, "engine_runtime_ids": [],
    },
]


def _with_vod_node(nodes):
    vod = {
        "id": "org_vod", "tag": "vod", "skill": "vod-cli",
        "mode": "emit", "next": "org_intake", "handoff": "a2a",
        "skip": [], "enabled": True, "auto_advance": True, "engine_runtime_ids": [],
    }
    return [dict(vod)] + [dict(n) for n in nodes]


ORG_NODES_V4 = _with_vod_node(ORG_NODES)


def _patch_scene(monkeypatch, nodes=None, scene_id=SCENE_ID, scene_type="org"):
    cfg = {"scene_id": scene_id, "scene_type": scene_type, "nodes": nodes or ORG_NODES}

    def _fake(scene_id_arg="default", repo_key="", **kw):
        return cfg

    monkeypatch.setattr(pipeline_config, "get_pipeline_config", _fake)
    monkeypatch.setattr(session_store, "get_issue_scene",
                        lambda repo_key, issue: (scene_id, 0))
    return cfg



def test_scene_node_check_matches_org_tag(monkeypatch):
    _patch_scene(monkeypatch)

    for role, node_id in (("issue", "org_intake"),
                          ("coding", "org_dispatch"),
                          ("qa", "org_aggregate")):
        ck = _scene_node_check(ORG_REPO, 42, role)
        assert ck["in_scene"] is True, role
        assert ck["node"]["id"] == node_id

    assert _scene_node_check(ORG_REPO, 42, "sre")["in_scene"] is False
    assert _scene_node_check(ORG_REPO, 42, "org_dispatch")["in_scene"] is True


def test_scene_node_order_exposes_id_and_tag_aliases(monkeypatch):
    _patch_scene(monkeypatch)

    order = _scene_node_order(ORG_REPO, 42)

    assert order["issue"] == "coding"
    assert order["coding"] == "qa"
    assert order["qa"] == "done"
    assert order["org_intake"] == "coding"
    assert order["org_dispatch"] == "qa"
    assert order["org_aggregate"] == "done"


def test_scene_entry_role_bootstraps_first_node(monkeypatch):
    _patch_scene(monkeypatch)

    evt = {"issue_id": "#42", "payload": {"issue": {"number": 42}}}
    assert _scene_entry_role(ORG_REPO, evt) == "issue"

    _patch_scene(monkeypatch, nodes=ORG_NODES, scene_type="standard")
    assert _scene_entry_role(NORMAL_REPO, evt) == "issue"


def test_scene_entry_role_standard_scene_non_vod_first_node(monkeypatch):
    evt = {"issue_id": "#7", "payload": {"issue": {"number": 7}}}

    for nodes, expect in (
        ([{"id": "sre", "tag": "sre", "next": "done", "handoff": "complete"}], "sre"),
        ([{"id": "qa", "tag": "qa"}, {"id": "sre", "tag": "sre"}], "qa"),
        ([{"id": "issue", "tag": "issue", "next": "coding"},
          {"id": "coding", "tag": "coding"}], "issue"),
        ([{"id": "coding", "tag": "编码阶段", "next": "qa"}], "coding"),
    ):
        _patch_scene(monkeypatch, nodes=nodes, scene_type="standard")
        assert _scene_entry_role(NORMAL_REPO, evt) == expect


def test_scene_entry_role_skips_disabled_leading_node(monkeypatch):
    nodes = [
        {"id": "vod", "tag": "vod", "enabled": False},
        {"id": "qa", "tag": "qa", "next": "done", "handoff": "complete"},
    ]
    _patch_scene(monkeypatch, nodes=nodes, scene_type="standard")

    evt = {"issue_id": "#8", "payload": {"issue": {"number": 8}}}
    assert _scene_entry_role(NORMAL_REPO, evt) == "qa"


def test_issue_opened_routes_standard_scene_first_node(monkeypatch):
    nodes = [{"id": "sre", "tag": "sre", "next": "done", "handoff": "complete"}]
    cfg = {"scene_id": "sre-only-scene", "scene_type": "standard", "nodes": nodes}
    monkeypatch.setattr(pipeline_config, "get_pipeline_config", lambda *a, **kw: cfg)
    monkeypatch.setattr(session_store, "get_issue_scene",
                        lambda *a, **kw: ("sre-only-scene", 0))

    evt = {"issue_id": "#9", "payload": {"issue": {"number": 9}}}
    agent, scene, is_recommend = _resolve_issue_opened_agent(
        NORMAL_REPO, evt, attempts=1, interval=0)

    assert agent == "sre"
    assert scene == "sre-only-scene"
    assert is_recommend is False


def test_scene_entry_role_routes_vod_for_four_node_template(monkeypatch):
    _patch_scene(monkeypatch, nodes=ORG_NODES_V4)

    evt = {"issue_id": "#42", "payload": {"issue": {"number": 42}}}
    assert _scene_entry_role(ORG_REPO, evt) == "vod"

    cfg = {"scene_id": SCENE_ID, "scene_type": "org", "nodes": ORG_NODES_V4}
    monkeypatch.setattr(pipeline_config, "get_pipeline_config", lambda *a, **kw: cfg)
    monkeypatch.setattr(session_store, "get_issue_scene", lambda *a, **kw: (SCENE_ID, 0))
    agent, scene, is_recommend = _resolve_issue_opened_agent(
        ORG_REPO, evt, attempts=1, interval=0)
    assert agent == "vod"
    assert scene == SCENE_ID
    assert is_recommend is False


def test_org_four_node_transition_vod_to_intake(monkeypatch):
    _patch_scene(monkeypatch, nodes=ORG_NODES_V4)

    tr = pipeline_config.get_pipeline_transition(SCENE_ID, "vod", repo_key=ORG_REPO)
    assert tr["node"]["id"] == "org_vod"
    assert tr["next_node"]["id"] == "org_intake"
    assert tr["next_role"] == "issue"

    tr2 = pipeline_config.get_pipeline_transition(SCENE_ID, "issue", repo_key=ORG_REPO)
    assert tr2["node"]["id"] == "org_intake"
    assert tr2["next_role"] == "coding"


def test_issue_opened_waits_scene_binding_before_org_routing(monkeypatch):
    cfg = {"scene_id": SCENE_ID, "scene_type": "org", "nodes": ORG_NODES}
    monkeypatch.setattr(pipeline_config, "get_pipeline_config", lambda *a, **kw: cfg)
    _seq = iter(["", "", SCENE_ID])
    monkeypatch.setattr(session_store, "get_issue_scene",
                        lambda *a, **kw: (next(_seq), 0))

    evt = {"issue_id": "#42", "payload": {"issue": {"number": 42}}}
    agent, scene, is_recommend = _resolve_issue_opened_agent(
        ORG_REPO, evt, attempts=3, interval=0)

    assert agent == "issue"
    assert scene == SCENE_ID
    assert is_recommend is False


def test_issue_opened_without_binding_stays_vod(monkeypatch):
    monkeypatch.setattr(session_store, "get_issue_scene", lambda *a, **kw: ("", 0))

    evt = {"issue_id": "#43", "payload": {"issue": {"number": 43}}}
    agent, scene, is_recommend = _resolve_issue_opened_agent(
        NORMAL_REPO, evt, attempts=2, interval=0)

    assert agent == "vod"
    assert scene == ""
    assert is_recommend is True



def _precheck_nodes():
    return [dict(n) for n in ORG_NODES]


def test_scene_precheck_reuses_official_skill_bundle(monkeypatch):
    _patch_scene(monkeypatch, nodes=_precheck_nodes())
    import src.domains.mgmt.user.db as udb
    monkeypatch.setattr(udb, "resolve_skill_id", lambda *a, **kw: 0)

    out = scene_precheck.precheck_scene(SCENE_ID, ORG_REPO, {"username": "me"})

    assert out["ok"] is True, out.get("problems")
    assert not any(p["reason_code"] == "skill_unresolvable" for p in out["problems"])


def test_scene_precheck_still_blocks_unknown_skill(monkeypatch):
    nodes = _precheck_nodes()
    nodes[0]["skill"] = "ghost-skill"
    _patch_scene(monkeypatch, nodes=nodes)
    import src.domains.mgmt.user.db as udb
    monkeypatch.setattr(udb, "resolve_skill_id", lambda *a, **kw: 0)

    out = scene_precheck.precheck_scene(SCENE_ID, ORG_REPO, {"username": "me"})

    assert out["ok"] is False
    assert any(p["reason_code"] == "skill_unresolvable" for p in out["problems"])



def test_org_scene_real_issue_creation_passes_precheck(monkeypatch):
    import src.domains.runtime.issues_center as ic

    _patch_scene(monkeypatch)
    monkeypatch.setattr(ic, "_find_open_issue_by_title", lambda *a, **kw: None)
    monkeypatch.setattr(ic, "_post_gitcode_issue", lambda *a, **kw: {"number": 2188})
    from src.domains.runtime.vcs.api_client import VcsApiClient
    monkeypatch.setattr(VcsApiClient, "create_issue",
                        lambda self, title, body="", assignee="": {"number": 2188})
    monkeypatch.setattr(ic, "ensure_issue_task", lambda *a, **kw: 2188)
    monkeypatch.setattr(ic, "_attach_list", lambda *a, **kw: [])
    captured = {}
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline.run_pipeline",
        lambda *a, **kw: captured.setdefault("called", True) or {"seq": 1},
    )

    body = ic.TaskCreateBody(repo_key=ORG_REPO, title="组织需求", description="下派到两个仓库",
                             scene_id=SCENE_ID)
    user = {"id": 22118, "username": "issue2118-owner", "auth_type": "internal",
            "token": "internal-token"}

    result = asyncio.run(ic.create_task_via_issue(body, user=user))

    assert result["issue_number"] == 2188
    assert result["created"] is True
    assert captured.get("called") is True



def _patch_advance(monkeypatch, *, stage, transition, events, stages, stage_sets,
                   dispatch_result=None):
    monkeypatch.setattr(session_store, "get_issue_stage",
                        lambda repo_key, issue_id: {"stage": stage, "owner_agent": stage})
    monkeypatch.setattr(session_store, "get_issue_scene",
                        lambda repo_key, issue_id: (SCENE_ID, 0))
    monkeypatch.setattr(session_store, "set_issue_stage",
                        lambda repo_key, issue_id, st, owner, **kw: stage_sets.append((st, owner)))
    monkeypatch.setattr(pipeline_config, "get_pipeline_transition",
                        lambda *a, **kw: transition)
    import src.domains.runtime.event_store as es
    monkeypatch.setattr(es, "append_event", lambda **kw: events.append(kw) or 777)
    import src.domains.runtime.a2a_dispatch as ad
    dispatched = []
    _result = dispatch_result or {"status": "ok", "seq": 777}
    monkeypatch.setattr(ad, "run_a2a_dispatch",
                        lambda *a, **kw: dispatched.append((a, kw)) or _result)
    import src.domains.runtime.issues_center as ic
    monkeypatch.setattr(ic, "_get_issue_title", lambda *a, **kw: "组织需求")
    return dispatched


def _task(agent="issue"):
    return {"id": "t_2118", "repo_key": ORG_REPO, "issue_id": "#42",
            "agent_type": agent, "event_seq": 100, "account": "issue2118-owner"}


def test_auto_advance_creates_a2a_when_skill_did_not_handoff(monkeypatch):
    events, stages, stage_sets = [], [], []
    dispatched = _patch_advance(
        monkeypatch, stage="issue",
        transition={"node": ORG_NODES[0], "next_node": ORG_NODES[1],
                    "next_id": "org_dispatch", "next_role": "coding",
                    "terminal": False, "handoff": "a2a"},
        events=events, stages=stages, stage_sets=stage_sets)

    out = _auto_advance_after_complete(_task("issue"))

    assert out["action"] == "a2a"
    assert out["next_role"] == "coding"
    assert events and events[0]["agent_type"] == "coding"
    assert events[0]["payload"]["auto_advance"] is True
    assert stage_sets == [("coding", "coding")]
    assert dispatched and dispatched[0][0][1] == 777


def _plain_node(**kw):
    node = {"id": "qa", "skill": "qa-cli", "mode": "emit", "next": "sre",
            "handoff": "a2a", "skip": [], "enabled": True}
    node.update(kw)
    return node


def _transition_to(node, next_role="sre", next_id="sre", terminal=False):
    return {"node": node, "next_node": {"id": next_id} if not terminal else None,
            "next_id": next_id, "next_role": next_role,
            "terminal": terminal, "handoff": node.get("handoff") or "a2a"}


def test_auto_advance_requires_node_opt_in(monkeypatch):
    events, stages, stage_sets = [], [], []
    dispatched = _patch_advance(
        monkeypatch, stage="qa",
        transition=_transition_to(_plain_node()),
        events=events, stages=stages, stage_sets=stage_sets)

    out = _auto_advance_after_complete(_task("qa"))

    assert out["action"] == "none"
    assert out["reason"] == "auto_advance_not_declared"
    assert events == [] and stage_sets == [] and dispatched == []


def test_auto_advance_runs_when_node_opts_in(monkeypatch):
    events, stages, stage_sets = [], [], []
    node = _plain_node(auto_advance=True)
    dispatched = _patch_advance(
        monkeypatch, stage="qa", transition=_transition_to(node),
        events=events, stages=stages, stage_sets=stage_sets)

    out = _auto_advance_after_complete(_task("qa"))

    assert out["action"] == "a2a"
    assert out["next_role"] == "sre"
    assert events and events[0]["agent_type"] == "sre"
    assert events[0]["payload"]["auto_advance"] is True
    assert stage_sets == [("sre", "sre")]
    assert dispatched


def test_auto_advance_accepts_string_flag(monkeypatch):
    events, stages, stage_sets = [], [], []
    node = _plain_node(auto_advance="true")
    _patch_advance(monkeypatch, stage="qa", transition=_transition_to(node),
                   events=events, stages=stages, stage_sets=stage_sets)

    out = _auto_advance_after_complete(_task("qa"))

    assert out["action"] == "a2a"


def test_terminal_pending_review_is_not_gated_by_opt_in(monkeypatch):
    events, stages, stage_sets = [], [], []
    node = _plain_node(id="sre", skill="sre-cli", next="done", handoff="complete")
    _patch_advance(monkeypatch, stage="sre",
                   transition=_transition_to(node, next_role="done",
                                             next_id="done", terminal=True),
                   events=events, stages=stages, stage_sets=stage_sets)

    out = _auto_advance_after_complete(_task("sre"))

    assert out["action"] == "pending_review"
    assert stage_sets == [("pending_review", "sre")]


def test_auto_advance_skips_when_stage_already_advanced(monkeypatch):
    events, stages, stage_sets = [], [], []
    dispatched = _patch_advance(
        monkeypatch, stage="coding",
        transition={"node": ORG_NODES[0], "next_node": ORG_NODES[1],
                    "next_id": "org_dispatch", "next_role": "coding",
                    "terminal": False, "handoff": "a2a"},
        events=events, stages=stages, stage_sets=stage_sets)

    out = _auto_advance_after_complete(_task("issue"))

    assert out["action"] == "none"
    assert out["reason"] == "stage_already_advanced"
    assert events == [] and stage_sets == [] and dispatched == []


def test_auto_advance_terminal_node_goes_pending_review(monkeypatch):
    events, stages, stage_sets = [], [], []
    dispatched = _patch_advance(
        monkeypatch, stage="qa",
        transition={"node": ORG_NODES[2], "next_node": None,
                    "next_id": "done", "next_role": "done",
                    "terminal": True, "handoff": "complete"},
        events=events, stages=stages, stage_sets=stage_sets)

    out = _auto_advance_after_complete(_task("qa"))

    assert out["action"] == "pending_review"
    assert stage_sets == [("pending_review", "qa")]
    assert events == [] and dispatched == []


def test_auto_advance_aggregate_remaining_schedules_recheck(monkeypatch):
    events, stages, stage_sets = [], [], []
    _patch_advance(
        monkeypatch, stage="qa",
        transition={"node": ORG_NODES[2], "next_node": None,
                    "next_id": "done", "next_role": "done",
                    "terminal": True, "handoff": "complete"},
        events=events, stages=stages, stage_sets=stage_sets)
    timers = []
    monkeypatch.setattr(engine_service, "_start_timer",
                        lambda delay, fn, args: timers.append((delay, fn, args)) or object())

    out = _auto_advance_after_complete(
        _task("qa"),
        output={"remaining": [{"repo_key": "gitcode:org/repo-b", "status": "running"}],
                "next_step": "a2a-qa"})

    assert out["action"] == "recheck"
    assert out["round"] == 1
    assert stage_sets == [], "未终态不得提前 pending_review"
    assert len(timers) == 1
    assert timers[0][1] is engine_service._run_aggregate_recheck
    assert timers[0][2][3] == 1


def test_aggregate_recheck_fast_path_dispatches_persisted_seq(monkeypatch):
    events, stages, stage_sets = [], [], []
    _patch_advance(
        monkeypatch, stage="qa",
        transition={"node": ORG_NODES[2], "next_node": None,
                    "next_id": "done", "next_role": "done",
                    "terminal": True, "handoff": "complete"},
        events=events, stages=stages, stage_sets=stage_sets)
    import src.api.patrol as patrol
    monkeypatch.setattr(patrol, "issue_terminal", lambda *a, **kw: "")
    import src.domains.runtime.pipeline.event_pipeline as ep
    captured = {}
    monkeypatch.setattr(
        ep, "dispatch_delayed_recheck",
        lambda seq: captured.setdefault("seq", seq) or True)

    engine_service._run_aggregate_recheck(
        _task("qa"),
        {"node": ORG_NODES[2], "next_node": None, "next_id": "done",
         "next_role": "done", "terminal": True, "handoff": "complete"},
        SCENE_ID, 2, 555)

    assert captured.get("seq") == 555


def test_auto_advance_dispatch_failure_keeps_stage(monkeypatch):
    events, stages, stage_sets = [], [], []
    dispatched = _patch_advance(
        monkeypatch, stage="issue",
        transition={"node": ORG_NODES[0], "next_node": ORG_NODES[1],
                    "next_id": "org_dispatch", "next_role": "coding",
                    "terminal": False, "handoff": "a2a"},
        events=events, stages=stages, stage_sets=stage_sets,
        dispatch_result={"status": "failed", "seq": 0, "error": "no available engine"})
    fails = []
    import src.domains.runtime.pipeline.event_pipeline as ep
    monkeypatch.setattr(ep, "_fail_event", lambda seq, msg, **kw: fails.append((seq, msg)))

    out = _auto_advance_after_complete(_task("issue"))

    assert out["action"] == "none"
    assert out["reason"] == "dispatch_failed"
    assert stage_sets == [], "派发失败不得先推进 stage"
    assert events, "事件已创建，需置失败留痕"
    assert fails and fails[0][0] == 777 and dispatched



def test_pipeline_executor_resolves_org_node_by_tag(monkeypatch):
    import src.api.pipeline_executor as pe

    monkeypatch.setattr(pe, "get_pipeline_config",
                        lambda scene_id, repo_key="": {"scene_id": SCENE_ID,
                                                      "scene_type": "org",
                                                      "nodes": ORG_NODES})
    seen = {}

    async def _fake_emit(node, *a, **kw):
        seen["node"] = node
        return {"status": "dispatched", "node": node["id"], "mode": "emit"}

    monkeypatch.setattr(pe, "_dispatch_emit", _fake_emit)

    async def _run():
        return await pe.dispatch_node(
            scene_id=SCENE_ID, node_id="coding", repo_key=ORG_REPO,
            issue_id="#42", event_seq=1, evt={},
        )

    out = asyncio.run(_run())
    assert out["status"] == "dispatched"
    assert seen["node"]["id"] == "org_dispatch"
    assert seen["node"]["tag"] == "coding"



def test_org_official_template_not_resolved_for_normal_repo(monkeypatch):
    monkeypatch.setattr(pipeline_config, "_repo_is_org_repo", lambda repo_key: False)
    pipeline_config.invalidate_scene_cache("org", NORMAL_REPO)

    assert pipeline_config.get_pipeline_config("org", repo_key=NORMAL_REPO) is None


def test_org_template_resolves_for_org_repo(monkeypatch):
    monkeypatch.setattr(pipeline_config, "_repo_is_org_repo", lambda repo_key: True)
    pipeline_config.invalidate_scene_cache("org", ORG_REPO)

    cfg = pipeline_config.get_pipeline_config("org", repo_key=ORG_REPO)

    assert cfg is not None
    assert [n["id"] for n in cfg["nodes"]] == [
        "org_vod", "org_intake", "org_dispatch", "org_aggregate",
    ]



def test_run_auto_advance_hook_assembles_task_and_parses_output(monkeypatch):
    captured = {}

    def _fake(task, output=None, result_text=""):
        captured.update(task=task, output=output, result_text=result_text)
        return {"action": "a2a", "next_role": "qa", "seq": 901}

    monkeypatch.setattr(engine_service, "_auto_advance_after_complete", _fake)

    out = engine_service.run_auto_advance_hook(
        "t_local", ORG_REPO, "#42", "coding", 123,
        '{"actions": ["x"], "conclusion": "ok"}')

    assert out == {"action": "a2a", "next_role": "qa", "seq": 901}
    assert captured["task"] == {"id": "t_local", "repo_key": ORG_REPO,
                                "issue_id": "#42", "agent_type": "coding",
                                "event_seq": 123}
    assert captured["output"]["conclusion"] == "ok"


def test_local_executors_call_auto_advance_hook():
    root = os.path.join(os.path.dirname(__file__), "..", "..")
    for rel in ("src/domains/runtime/pipeline/event_pipeline.py",
                "src/domains/runtime/engine/direct_executor.py"):
        with open(os.path.join(root, rel), encoding="utf-8") as f:
            src = f.read()
        assert "run_auto_advance_hook(" in src, f"{rel} 收尾未调用 run_auto_advance_hook"


def test_official_market_lookup_excludes_org_scope(monkeypatch):
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM scene_market WHERE name='org-iso-2118'")
        c.execute(
            "INSERT INTO scene_market (name, display_name, scope, source, nodes_json, is_active) "
            "VALUES (?,?,?,?,?,?)",
            ("org-iso-2118", "org-iso-2118", "org", "official", "[]", 1))
        db.commit()
    try:
        assert pipeline_config._load_official_scene_from_market("org-iso-2118") is None
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM scene_market WHERE name='org-iso-2118'")
            db.commit()


def test_org_official_template_declares_auto_advance():
    from src.domains.mgmt.pipeline_config import ORG_SCENE_NODES
    import json
    import os

    assert all(node.get("auto_advance") is True for node in ORG_SCENE_NODES)

    cfg_path = os.path.join(os.path.dirname(__file__), "..", "..",
                            "configs", "pipelines.json")
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    org_nodes = cfg["scenes"]["org"]["nodes"]
    assert all(node.get("auto_advance") is True for node in org_nodes)
    default_nodes = cfg["scenes"]["default"]["nodes"]
    assert all(node.get("auto_advance") is None for node in default_nodes)
