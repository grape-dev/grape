"""Issue #6516：A2A 三类 409 冲突响应的 detail 必须透出可读原因。

修复前 409 只在顶层带 `message`，`detail` 缺失 `message`/`reason_code`，仅解析
`detail` 的 CLI 退化为 `request failed`，调用方无法定位冲突类别。

覆盖验收：
- `not_in_scene` / `already_taken_over` / `target_scene_not_in_repo` 三类 409 的
  `detail` 均含非空 `code`/`message`/`reason_code`，且与顶层一致；
- `conflict_reason`/`valid_targets`/`available_scenes` 等既有明细保留；
- legacy 非冲突 skip 码维持 HTTP 200，且不会因本修复被镜像进 `detail`。
"""
import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault(
    "DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_6516_a2a_409.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

from src.domains.runtime.routes.webhook import (  # noqa: E402
    _a2a_skip_response,
)


def _envelope(resp):
    return json.loads(resp.body)


def _assert_detail_contract(resp, *, reason_code):
    data = _envelope(resp)
    assert resp.status_code == 409
    detail = data["detail"]
    assert detail["code"] == 409
    assert detail["message"] and detail["message"] == data["message"]
    assert detail["reason_code"] == reason_code
    assert detail["reason_code"] == data["reason_code"]
    assert detail["retryable"] is data["retryable"]
    assert detail["queue"] is data["queue"]
    return data


def test_not_in_scene_409_detail_carries_readable_reason():
    resp = _a2a_skip_response(
        "not_in_scene", agent="coding", status="skipped", status_code=409,
        reason="目标 Agent 不在当前场景流水线节点中",
        message="agent 'coding' is not accepted by the current scene",
        detail={"agent": "coding", "conflict_reason": "not_in_scene"},
        details={"conflict_reason": "not_in_scene", "valid_targets": ["issue"]},
        retryable=False, queue=False,
        reason_code="agent_not_in_scene")
    data = _assert_detail_contract(resp, reason_code="agent_not_in_scene")
    assert data["detail"]["agent"] == "coding"
    assert data["detail"]["conflict_reason"] == "not_in_scene"
    assert data["details"]["valid_targets"] == ["issue"]


def test_already_taken_over_409_detail_mirrors_takeover_message():
    message = "Issue #6516 正被某个用户接管中，禁止自动派发"
    resp = _a2a_skip_response(
        "already_taken_over", agent="coding", status="error", status_code=409,
        reason=message,
        reason_code="already_taken_over", retryable=False, queue=False,
        details={"takeover_id": "tko-1", "agent": "coding"},
        extra={"error": "already_taken_over", "takeover_id": "tko-1"})
    data = _assert_detail_contract(resp, reason_code="already_taken_over")
    assert data["detail"]["message"] == message
    assert data["details"]["takeover_id"] == "tko-1"


def test_target_scene_not_in_repo_409_detail_carries_reason_and_scenes():
    resp = _a2a_skip_response(
        "target_scene_not_in_repo", agent="vod", status="error", status_code=409,
        detail={"requested_scene_id": "scene-other",
                "available_scenes": [{"id": "scene-local", "name": "Local"}],
                "target_node": "vod"})
    data = _assert_detail_contract(resp, reason_code="target_scene_not_in_repo")
    assert data["detail"]["requested_scene_id"] == "scene-other"
    assert data["detail"]["available_scenes"] == [
        {"id": "scene-local", "name": "Local"}]


def test_legacy_skip_keeps_200_and_detail_shape():
    """A14 基线：非冲突 skip 码保持 200，且不会被 409 镜像逻辑污染 detail。"""
    resp = _a2a_skip_response(
        "target_scene_not_found", agent="vod",
        detail={"target_node": "vod"})
    data = _envelope(resp)
    assert resp.status_code == 200
    assert data["code"] == 200
    assert data["detail"] == {"target_node": "vod"}