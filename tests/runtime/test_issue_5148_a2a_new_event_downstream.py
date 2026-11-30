"""Issue #5148: 新建交接事件不应在 POST /api/a2a 成功响应后立即回查未命中。

反馈：跨流水线 handoff 返回 handoff_result=ok/cross_pipeline=true/seq=N，但响应缺
`event` 字段时 CLI 会立刻 `GET /api/a2a/status` 回查；新建事件在读写最终一致窗口内
尚未可查 → downstream.status=unknown + warning='event not found via /api/a2a/status yet'，
只用响应判断的 Agent 会误判失败并重复交接。

覆盖三分支：
1. 新建即时：成功响应直接回显 `event.status=running`，调用方无需回查；
2. 延迟命中：事件稍后按 seq 查询 `/api/a2a/status` 命中；
3. 真实不存在：不存在的 seq 仍判 `found=false`（不被新逻辑吞掉）。
"""
from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_issue_5148_a2a.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

import pytest  # noqa: E402
from starlette.requests import Request  # noqa: E402

from src.api.db_setup import init_database  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.runtime.routes.webhook import (  # noqa: E402
    _cross_pipeline_handoff,
    a2a_status_endpoint,
)

init_database()

REPO = "gitcode:org/test-5148"
REPOSITORY = "org/test-5148"

_ACTIVITY_TABLES = ("issue", "events", "devops_pipeline_scene",
                    "event_active_guard", "managed_repos")


@pytest.fixture(autouse=True)
def _clean():
    def _wipe():
        with db_lock:
            c = db.cursor()
            for _t in _ACTIVITY_TABLES:
                c.execute(f"DELETE FROM {_t} WHERE repo_key=?", (REPO,))
            c.execute(
                "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
                "VALUES (?,?,?,?)", (REPO, "org", "test-5148", REPOSITORY))
            db.commit()

    _wipe()
    yield
    _wipe()


def _set_issue(number, scene_id="source-scene"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, scene_id) "
            "VALUES (0, '', ?, ?, 'processing', ?)",
            (REPO, number, scene_id))
        db.commit()


def _set_scene(scene_id, nodes):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, is_active) "
            "VALUES (?,?,?,?,1)", (scene_id, scene_id, REPO, json.dumps(nodes)))
        db.commit()


def _status(repository=REPOSITORY, event=None, issue=None):
    """直接调用 GET /api/a2a/status 端点（无 auth header；仓库已托管即放行）。"""
    req = Request({"type": "http", "method": "GET", "headers": [], "path": "/api/a2a/status"})
    return a2a_status_endpoint(
        req, repository=repository, event=str(event or ""),
        issue_number=str(issue or ""), agent="", idempotency_key="", issue="",
        user=None)


def _cross_success(issue_number=5148):
    _set_issue(issue_number)
    _set_scene("target-scene", [
        {"id": "vod", "skill": "vod-skill"},
        {"id": "issue", "skill": "issue-skill"},
        {"id": "coding", "skill": "coding-cli"},
    ])
    carried = {"source_issue_number": issue_number, "rating": "ready"}
    result = _cross_pipeline_handoff(
        REPO, str(issue_number), "target-scene", "vod",
        carried, "", None, "Issue #5148 cross-pipeline", REPOSITORY, REPOSITORY)
    assert result["ok"] is True, result
    return result["response"]


def _cli_downstream(response: dict) -> dict:
    """复刻 CLI `_validate_a2a_result` 的判定：响应带 event 即直接采用，不查询状态。"""
    event = response.get("event")
    if isinstance(event, dict) and event.get("status"):
        return {"seq": response.get("seq"), "status": str(event.get("status"))}
    return {"seq": response.get("seq"), "status": "unknown",
            "warning": "event not found via /api/a2a/status yet"}


def test_just_created_cross_pipeline_response_carries_event():
    """分支 1：新建即时——成功响应回显 event，CLI 不进入回查分支。"""
    response = _cross_success()
    assert response["status"] == "ok"
    assert response["cross_pipeline"] is True
    seq = response["seq"]
    assert seq > 0
    event = response.get("event")
    assert isinstance(event, dict)
    assert event["seq"] == seq
    assert event["status"] == "running"
    assert event["agent"] == "vod"
    assert event["issue_id"] == "#5148"

    downstream = _cli_downstream(response)
    assert downstream["status"] == "running"
    assert "warning" not in downstream


def test_created_event_is_queryable_after_delay():
    """分支 2：延迟命中——稍后按 seq 查询 /api/a2a/status 能查到该事件。"""
    response = _cross_success()
    seq = response["seq"]

    data = _status(event=seq)
    assert data["found"] is True
    assert data["event"] == seq
    assert seq in [e["seq"] for e in data["events"]]
    # 状态随派发推进（running/failed 均属可判定），关键是不再「未命中」。
    assert data["events"][0]["status"] != "unknown"


def test_truly_missing_seq_stays_not_found():
    """分支 3：真实不存在——未创建的 seq 仍返回 found=false，不被新逻辑吞掉。"""
    response = _cross_success()
    assert response["seq"] > 0
    missing_seq = int(response["seq"]) + 1000000

    data = _status(event=missing_seq)
    assert data["found"] is False
    assert data["events"] == []