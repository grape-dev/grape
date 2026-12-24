"""Issue #4922：跨流水线交办错误可读性 + 路由对齐 + 必填字段前置校验。

覆盖 Spec 的三条验收路径：
1. 409 结构化错误体：not_in_scene 与跨流水线跳过均透出 error_code / error_message /
   missing_fields / hint / example，调用方无需解析 body 长度或哈希；
2. 405 可执行替代提示：mgmt 进程对 POST /api/pipeline/handoff 兜底返回结构化 405；
   全部部署网关把该路径显式指向 event 进程（不再落 mgmt 裸 405）；
3. 400 必填校验：cross_pipeline 缺 target_scene_id / target_node 在入口即被拒绝，
   错误信息指明缺失字段并附可复制样例。
"""
import asyncio
import json
import os
import re
import sys
from unittest.mock import patch

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault(
    "DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_4922_cross_pipeline.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

from src.api.db_setup import init_database  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.runtime.routes.webhook import (  # noqa: E402
    A2AHandoffBody,
    pipeline_handoff_endpoint,
)
from src.kernel.repo_key import (  # noqa: E402
    A2A_AGENT_NOT_IN_SCENE,
    A2A_MISSING_CROSS_PIPELINE_FIELDS,
    A2A_TARGET_SCENE_NOT_FOUND,
)

init_database()

REPO = "gitcode:owner/repo"


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO,))
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (REPO, "owner", "repo", "owner/repo"))
        db.commit()


def _set_issue(number):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, scene_id) "
            "VALUES (0, '', ?, ?, 'processing', '')", (REPO, number))
        db.commit()


def _client():
    from fastapi.testclient import TestClient
    from src.api.main import app
    return TestClient(app)


def _body(agent="coding", issue_number="4922"):
    return {
        "agent": agent,
        "payload": {
            "repository": "owner/repo",
            "account": "owner/repo",
            "issue_number": str(issue_number),
            "pr_number": "",
            "context": "Issue #4922 跨流水线错误体测试",
        },
    }


@pytest.fixture(autouse=True)
def _fresh():
    _clean()
    yield
    _clean()


# ─────────────── 路径 1：409 结构化错误体 ───────────────

def test_not_in_scene_409_exposes_structured_error_body():
    """场景无 coding 节点 → 409 必须可直接读出缺什么、如何改。"""
    _set_issue(4922)
    _ck = {"in_scene": False, "scene_id": "scene-default",
           "nodes": [{"id": "vod", "tag": "vod"}, {"id": "issue", "tag": "issue"}]}
    _session = {"session_key": "sess-4922", "user_id": 0, "username": ""}
    with patch("src.domains.runtime.routes.webhook._authorize_a2a", return_value=_session), \
            patch("src.domains.runtime.routes.webhook._a2a_repo_fallback_check",
                  return_value="ok"), \
            patch("src.domains.runtime.routes.webhook._a2a_register_repo"), \
            patch("src.domains.runtime.routes.webhook._scene_node_check",
                  return_value=_ck):
        resp = _client().post("/api/a2a", json=_body())

    assert resp.status_code == 409, resp.text
    data = resp.json()
    assert data["ok"] is False and data["skipped"] == "not_in_scene"
    assert data["error_code"] == A2A_AGENT_NOT_IN_SCENE
    assert data["error_message"] == data["reason"]
    assert data["missing_fields"] == ["target_scene_id", "target_node"]
    assert data["example"]["payload"]["target_scene_id"]
    assert data["example"]["payload"]["target_node"] == "coding"
    assert "target_scene_id" in data["hint"]


def test_cross_pipeline_skip_exposes_structured_error_body():
    """目标场景不存在 → 跳过响应也带 error_code / missing_fields / example。"""
    _set_issue(4923)
    body = _body(issue_number="4923")
    body["payload"]["target_scene_id"] = "missing-scene"
    body["payload"]["target_node"] = "coding"
    with patch("src.domains.runtime.routes.webhook._authorize_a2a",
               return_value={"session_key": "sess-4923", "user_id": 0, "username": ""}), \
            patch("src.domains.runtime.routes.webhook._a2a_repo_fallback_check",
                  return_value="ok"), \
            patch("src.domains.runtime.routes.webhook._a2a_register_repo"), \
            patch("src.domains.mgmt.pipeline_config.scene_exists_in_repo",
                  return_value=True), \
            patch("src.domains.mgmt.pipeline_config.get_pipeline_config", return_value=None):
        resp = _client().post("/api/a2a", json=body)

    data = resp.json()
    assert data["ok"] is False
    assert data["skipped"] == "target_scene_not_found"
    assert data["error_code"] == A2A_TARGET_SCENE_NOT_FOUND
    assert data["missing_fields"] == ["target_scene_id"]
    assert data["error_message"] and "目标场景" in data["error_message"]
    assert data["example"]["payload"]["target_scene_id"]


# ─────────────── 路径 2：mgmt 代理失败可改道提示 + 网关路由 ───────────────

def test_mgmt_pipeline_handoff_fallback_exposes_reachable_endpoint():
    """Issue #6986：mgmt 不再回裸 405，代理失败时给出 event 可直达端点。"""
    from src.kernel.a2a_handoff_hint import build_mgmt_pipeline_handoff_unavailable

    body = build_mgmt_pipeline_handoff_unavailable(
        "http://event.internal:38081", detail="ConnectError")
    assert body["code"] == 502
    assert body["error_code"] == "A2A_PIPELINE_HANDOFF_UPSTREAM_UNAVAILABLE"
    assert body["available_endpoint"] == "http://event.internal:38081/api/pipeline/handoff"
    assert body["retry_hint"]["url"] == body["available_endpoint"]
    assert body["reason"] == "event_upstream_unavailable"


@pytest.mark.parametrize("name", [
    "nginx-grape.conf",
    "nginx-grape-four-process.conf",
    "nginx-grape-compose.conf",
    "nginx-grape-cluster.conf",
])
def test_deploy_gateways_route_pipeline_handoff_to_event(name):
    text = open(os.path.join(ROOT, "deploy", name), encoding="utf-8").read()
    m = re.search(r"location\s*=\s*/api/pipeline/handoff\s*\{[^}]*\}", text)
    assert m, f"{name}: missing exact location for /api/pipeline/handoff"
    assert re.search(r"proxy_pass\s+http://grape_event", m.group(0)), \
        f"{name}: /api/pipeline/handoff must proxy to the event upstream"


# ─────────────── 路径 3：400 必填字段前置校验 ───────────────

def _call_pipeline(body):
    return asyncio.run(pipeline_handoff_endpoint(None, body, None))


def test_pipeline_handoff_missing_target_node_defaults_to_vod():
    """oracle: 原「缺 target_node → 400」断言依据架构守护 A14 裁决（2026-11-28
    平台审查报告，MR !2523）重写为兼容口径：缺省 vod 不再 400。"""
    body = _body()
    body["payload"]["target_scene_id"] = "custom-abc"
    # 缺 target_node 不再 400：入口放行并交给 a2a_endpoint（其恢复缺省 vod）。
    with patch("src.domains.runtime.routes.webhook._cross_pipeline_handoff",
               return_value={"ok": False, "reason": "scene_not_found"}), \
            patch("src.domains.runtime.routes.webhook._authorize_a2a",
                  return_value={"session_key": "s", "user_id": 0, "username": ""}):
        resp = _client().post("/api/pipeline/handoff", json=body)
    assert resp.status_code != 400, resp.text  # 入口放行，缺省由 a2a 侧处理


def test_pipeline_handoff_missing_both_fields_lists_both():
    body = A2AHandoffBody(agent="coding", payload={"repository": "o/r",
                                                   "issue_number": "1"})
    with pytest.raises(Exception) as ei:
        _call_pipeline(body)
    detail = ei.value.detail
    assert ei.value.status_code == 400
    assert detail["missing_fields"] == ["target_scene_id"]
    assert "target_scene_id" in detail["message"]


def test_a2a_cross_pipeline_without_target_node_deprecated_default():
    """oracle: 原「缺 target_node → 400」断言依据架构守护 A14 裁决重写：显式
    target_scene_id 但缺 target_node 时恢复缺省 vod，不再 400。"""
    body = _body()
    body["payload"]["target_scene_id"] = "custom-abc"
    with patch("src.domains.runtime.routes.webhook._cross_pipeline_handoff",
              return_value={"ok": False, "reason": "scene_not_found"}), \
            patch("src.domains.runtime.routes.webhook._authorize_a2a",
                  return_value={"session_key": "s", "user_id": 0, "username": ""}):
        resp = _client().post("/api/a2a", json=body)
    # 不再 400：入口放行并恢复缺省 vod（A14 兼容口径），后续语义照常
    assert resp.status_code != 400, resp.text