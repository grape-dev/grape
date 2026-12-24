# -*- coding: utf-8 -*-
"""Issue #6092 B：任务类型前缀 → 必要节点链约束路由。

覆盖验收：
- `[deploy-verify]` / `[release]` 要求 sre；`[fix]` 要求 coding；
- 未知前缀不施加约束（保持原路由）；
- 显式错配场景判定 missing；自动路由从仓库场景中选出满足节点链的场景；
- 建单回显带实际场景 + 节点链 + 约束判定。
"""

from __future__ import annotations

import asyncio
import json
import os
from unittest.mock import patch

import pytest
from fastapi import HTTPException

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

from src.domains.runtime import task_type_routing as ttr

REPO = "gitcode:ttr/repo"
USER = {"id": 1, "username": "tester", "auth_type": "api_key"}


def _scene(scene_id: str, nodes: list, repo_key: str = REPO):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id=?", (scene_id,))
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, nodes_json, is_active, repo_key) "
            "VALUES (?, ?, ?, 1, ?)",
            (scene_id, scene_id, json.dumps(nodes, ensure_ascii=False), repo_key),
        )
        db.commit()


FULL_NODES = [
    {"id": "vod", "tag": "vod", "next": "issue", "handoff": "a2a"},
    {"id": "issue", "tag": "issue", "next": "coding", "handoff": "a2a"},
    {"id": "coding", "tag": "coding", "next": "qa", "handoff": "a2a"},
    {"id": "qa", "tag": "qa", "next": "sre", "handoff": "a2a"},
    {"id": "sre", "tag": "sre", "next": "done", "handoff": "complete"},
]

TWO_NODES = [
    {"id": "vod", "tag": "vod", "next": "issue", "handoff": "a2a"},
    {"id": "issue", "tag": "issue", "next": "done", "handoff": "complete"},
]


def test_prefix_and_required_nodes():
    assert ttr.task_type_prefix("[deploy-verify] 验证发布") == "deploy-verify"
    assert ttr.task_type_prefix("[FIX] 修复缺陷") == "fix"
    assert ttr.task_type_prefix("【release】上线") == "release"
    assert ttr.task_type_prefix("普通需求") == ""
    assert ttr.task_type_prefix("[unknown] x") == ""
    assert ttr.required_nodes_for_title("[deploy-verify] x") == ("sre",)
    assert ttr.required_nodes_for_title("[fix] x") == ("coding",)
    assert ttr.required_nodes_for_title("[release] x") == ("sre",)
    assert ttr.required_nodes_for_title("plain") == ()


def test_scene_check_missing_required_node():
    _scene("scene-6092-full", FULL_NODES)
    _scene("scene-6092-two", TWO_NODES)
    ok = ttr.check_scene_for_task("[deploy-verify] x", "scene-6092-full", REPO)
    assert ok["ok"] and ok["missing"] == []
    bad = ttr.check_scene_for_task("[deploy-verify] x", "scene-6092-two", REPO)
    assert not bad["ok"]
    assert bad["missing"] == ["sre"]
    fix_bad = ttr.check_scene_for_task("[fix] x", "scene-6092-two", REPO)
    assert not fix_bad["ok"] and fix_bad["missing"] == ["coding"]


def test_unknown_prefix_is_unconstrained():
    _scene("scene-6092-two", TWO_NODES)
    chk = ttr.check_scene_for_task("普通需求", "scene-6092-two", REPO)
    assert chk["ok"] and chk["prefix"] == "" and chk["missing"] == []


def test_select_scene_auto_routes_to_matching_chain():
    _scene("scene-6092-full", FULL_NODES)
    _scene("scene-6092-two", TWO_NODES)
    sel = ttr.select_scene_for_task("[deploy-verify] x", REPO, "scene-6092-two")
    assert sel["mode"] == "auto_routed"
    assert sel["scene_id"] == "scene-6092-full"
    # preferred 自身满足时保持原选择（不无谓改派）
    keep = ttr.select_scene_for_task("[deploy-verify] x", REPO, "scene-6092-full")
    assert keep["mode"] == "preferred" and keep["scene_id"] == "scene-6092-full"


def test_select_scene_no_match_keeps_preferred(monkeypatch):
    _scene("scene-6092-two", TWO_NODES)
    monkeypatch.setattr(
        "src.domains.mgmt.public.get_scenes",
        lambda repo_key=None: [{"id": "scene-6092-two", "name": "two",
                                "display_name": "two", "nodes": TWO_NODES}])
    sel = ttr.select_scene_for_task("[deploy-verify] x", REPO, "scene-6092-two")
    assert sel["mode"] == "no_match"
    assert sel["scene_id"] == "scene-6092-two"


def test_route_echo_contains_node_chain_and_constraint():
    _scene("scene-6092-full", FULL_NODES)
    echo = ttr.route_echo("[release] x", "scene-6092-full", REPO)
    assert echo["scene_id"] == "scene-6092-full"
    assert echo["node_chain"] == ["vod", "issue", "coding", "qa", "sre"]
    assert echo["task_prefix"] == "release"
    assert echo["required_nodes"] == ["sre"]
    assert echo["constraint_ok"] is True
    assert echo["missing_nodes"] == []

def test_create_task_explicit_scene_mismatch_returns_400_with_suggestions():
    """端点级：显式 scene_id 缺必要节点 → 400 + suggested_scenes（越过纯函数层）。"""
    _scene("scene-6092-ep-two", TWO_NODES)
    _scene("scene-6092-ep-full", FULL_NODES)
    from src.domains.runtime.issues_center import TaskCreateBody, create_task_via_issue

    body = TaskCreateBody(
        repo_key=REPO, title="[deploy-verify] 验证发布", description="desc",
        scene_id="scene-6092-ep-two", trigger_pipeline=False)
    with patch("src.domains.runtime.scene_precheck.precheck_scene",
               return_value={"ok": True, "problems": [], "trace_id": "t"}), \
         patch("src.api.deps.get_user_token_for_repo", return_value="fake_token"), \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.create_issue",
               return_value={"number": 200}), \
         patch("src.domains.runtime.issues_center._get_user_id_by_gitcode", return_value=1), \
         patch("src.domains.runtime.issues_center._get_issue_title", return_value=""):
        with pytest.raises(HTTPException) as ei:
            asyncio.run(create_task_via_issue(body, USER))
    assert ei.value.status_code == 400
    detail = ei.value.detail
    assert detail["error_code"] == "task_type_scene_mismatch"
    assert detail["task_prefix"] == "deploy-verify"
    assert detail["missing_nodes"] == ["sre"]
    assert any(s["id"] == "scene-6092-ep-full" for s in detail["suggested_scenes"])


def test_handoff_switch_scene_preserves_issue_number():
    """端点级：换场景沿用 handoff，payload/source 保留 Issue 编号（不废弃重建）。"""
    from src.domains.runtime.routes.issues import IssueHandoffBody, handoff_issue

    captured = {}

    async def _fake_dispatch(agent, payload, user, force=False):
        captured["agent"] = agent
        captured["payload"] = dict(payload)
        return {"status": "ok", "seq": 1}

    async def _run():
        with patch("src.api.deps.check_repo_access", lambda *a, **k: None), \
             patch("src.domains.runtime.routes.issues._load_issue_repo_scene",
                   lambda iid: (REPO, 6092, "source-scene")), \
             patch("src.domains.runtime.issues_center.get_handoff_targets",
                   lambda *a, **k: {"targets": [{"id": "target-scene"}]}), \
             patch("src.domains.mgmt.public.get_meta_value", lambda k: ""), \
             patch("src.domains.mgmt.public.set_meta_value", lambda k, v: None), \
             patch("src.api.session_store.get_carried_context", lambda *a, **k: {}), \
             patch("src.domains.mgmt.pipeline_config.get_pipeline_config", lambda *a, **k: {}), \
             patch("src.domains.runtime.routes.issues._dispatch_a2a", _fake_dispatch):
            return await handoff_issue(
                6092, IssueHandoffBody(target_scene_id="target-scene"), USER)

    res = asyncio.run(_run())
    assert res["status"] == "ok"
    assert captured["payload"]["issue_number"] == 6092
    assert captured["payload"]["target_scene_id"] == "target-scene"
    assert captured["payload"]["carried_context"]["source_issue_number"] == 6092
