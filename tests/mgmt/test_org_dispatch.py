"""Issue #2112: organization demand cross-repo dispatch tests."""
from __future__ import annotations

import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.kernel.session_manager import db, db_lock

UID = 22112
OTHER_UID = 22113
USERNAME = "issue2112-admin"
MEMBER_UID = 22114
MEMBER_NAME = "issue2112-member"
SLUG = "issue2112-team"

ORG_REPO_KEY = "gitcode:issue2112/org-repo"
TARGET_A = "gitcode:issue2112/svc-a"
TARGET_B = "gitcode:issue2112/svc-b"
UNLINKED = "gitcode:issue2112/not-linked"
ORG_ISSUE = 2112
SCENE_A = "scene-2112-a"
SCENE_B = "scene-2112-b"
SCENE_A_ALT = "scene-2112-a-alt"


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup

    db_setup.init_database()


def _cleanup():
    with db_lock:
        c = db.cursor()
        org_ids = [
            r[0]
            for r in c.execute(
                "SELECT id FROM organization WHERE owner_id IN (?, ?)", (UID, OTHER_UID)
            ).fetchall()
        ]
        for org_id in org_ids:
            c.execute("DELETE FROM org_member WHERE org_id=?", (org_id,))
            c.execute("DELETE FROM grape_t_org_context_snapshot WHERE org_id=?", (org_id,))
            try:
                import shutil
                from src.kernel.config import WORKSPACE_DIR
                shutil.rmtree(
                    os.path.join(WORKSPACE_DIR, "context-snapshots", f"org-{org_id}"),
                    ignore_errors=True)
            except Exception:
                pass
        c.execute("DELETE FROM organization WHERE owner_id IN (?, ?)", (UID, OTHER_UID))
        repo_keys = (ORG_REPO_KEY, TARGET_A, TARGET_B, UNLINKED)
        for repo_key in repo_keys:
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
            c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (repo_key,))
            c.execute("DELETE FROM issue WHERE repo_key=?", (repo_key,))
            c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (repo_key,))
            c.execute("DELETE FROM events WHERE repo_key=?", (repo_key,))
        c.execute("DELETE FROM grape_t_org_dispatch_target WHERE repo_key IN (?, ?, ?)", repo_keys[:3])
        c.execute(
            "DELETE FROM grape_t_org_dispatch_closure WHERE dispatch_id NOT IN "
            "(SELECT id FROM grape_t_org_dispatch)"
        )
        c.execute(
            "DELETE FROM grape_t_org_dispatch_comment_outbox WHERE dispatch_id NOT IN "
            "(SELECT id FROM grape_t_org_dispatch)"
        )
        c.execute(
            "DELETE FROM grape_t_org_dispatch WHERE org_id NOT IN (SELECT id FROM organization)"
        )
        c.execute(
            "DELETE FROM grape_t_org_dispatch_closure WHERE dispatch_id NOT IN "
            "(SELECT id FROM grape_t_org_dispatch)"
        )
        c.execute(
            "DELETE FROM grape_t_org_dispatch_comment_outbox WHERE dispatch_id NOT IN "
            "(SELECT id FROM grape_t_org_dispatch)"
        )
        c.execute("DELETE FROM audit_logs WHERE detail LIKE '%issue2112%'")
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _cleanup()
    yield
    _cleanup()


def _seed_org() -> int:
    from src.domains.mgmt.user.org_db import create_org

    org = create_org(slug=SLUG, name=SLUG, owner_id=UID)
    assert org
    return org["id"]


def _seed_repo(repo_key: str, org_id: int, *, dev_scene: str = "", scene_id: str = ""):
    from src.domains.mgmt.user.db import add_managed_repo
    from src.kernel.repo_key import parse_repo_key

    provider, owner, name = parse_repo_key(repo_key)
    assert provider == "gitcode"
    add_managed_repo(
        repo_key,
        owner,
        name,
        webhook_id=100,
        dev_scene=dev_scene,
        org_id=org_id,
    )
    if scene_id:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR REPLACE INTO devops_pipeline_scene "
                "(scene_id, name, repo_key, nodes_json, is_active) VALUES (?,?,?,'[]',1)",
                (scene_id, scene_id, repo_key),
            )
            db.commit()


def _seed_scene(repo_key: str, scene_id: str, *, nodes=None, advanced_options: str = ""):
    import json as _json

    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, advanced_options, is_active) "
            "VALUES (?,?,?,?,?,1)",
            (scene_id, scene_id, repo_key, _json.dumps(nodes or [], ensure_ascii=False),
             advanced_options),
        )
        db.commit()


def _seed_org_issue(org_id: int):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, org_id) VALUES (?,?,?,?,?,?,'active',?)",
            (UID, USERNAME, ORG_REPO_KEY, ORG_ISSUE, "组织需求标题", "组织需求描述", org_id),
        )
        db.commit()


def _make_fake_create():
    """Fake create_task_via_issue that records calls and creates an issue row."""
    calls = []
    seq = {"n": 0}

    async def _fake(body, user=None):
        seq["n"] += 1
        number = 8000 + seq["n"]
        def _f(name, default=None):
            return body.get(name, default) if isinstance(body, dict) else getattr(body, name, default)
        calls.append({"repo_key": _f("repo_key"), "title": _f("title"),
                      "scene_id": _f("scene_id"), "description": _f("description"),
                      "user": user,
                      "skip_terminal_sre": bool(_f("skip_terminal_sre", False)),
                      "precheck_skip_terminal_sre": bool(_f("precheck_skip_terminal_sre", False))})
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR REPLACE INTO issue (user_id, assignee, repo_key, issue_number, "
                "title, task_description, status, scene_id, org_id, stage) "
                "VALUES (?,?,?,?,?,?,'active',?,0,'vod')",
                (int((user or {}).get("id") or 0), "", body.repo_key, number,
                 body.title, body.description, body.scene_id),
            )
            db.commit()
            task_id = c.lastrowid
        return {"ok": True, "issue_id": task_id, "task_id": task_id,
                "issue_number": number, "created": True}

    return calls, _fake


@pytest.fixture
def client(monkeypatch):
    from src.domains.mgmt.user import db as user_db
    from src.domains.mgmt import org_dispatch
    from src.domains.runtime import issues_center

    state = {"role_uid": UID}
    calls, fake = _make_fake_create()
    triggers = []

    def _fake_user():
        return {"id": state["role_uid"], "username": USERNAME, "auth_type": "jwt"}

    monkeypatch.setattr(issues_center, "create_task_via_issue", fake)
    monkeypatch.setattr(user_db, "get_gitcode_token", lambda repo_key="", user_id=0: "bot-token-ok")
    monkeypatch.setattr(user_db, "get_repo_bot_token", lambda repo_key="": "bot-token-ok")
    monkeypatch.setattr(
        org_dispatch, "_trigger_child_issue",
        lambda repo_key, issue_number, scene_id: triggers.append(
            (repo_key, issue_number, scene_id)
        ) or {"ok": True},
    )
    app.dependency_overrides[get_current_user_or_api_key] = _fake_user
    yield TestClient(app), state, calls, triggers
    app.dependency_overrides.clear()


def _seed_standard(org_id: int):
    _seed_repo(ORG_REPO_KEY, org_id)
    _seed_repo(TARGET_A, org_id, dev_scene=SCENE_A, scene_id=SCENE_A)
    _seed_repo(TARGET_B, org_id, dev_scene=SCENE_B, scene_id=SCENE_B)
    _seed_org_issue(org_id)


def _create(api, org_id, targets, **extra):
    payload = {"org_issue_number": ORG_ISSUE, "targets": targets,
               "context": {"goal": "mvp"}, "title": "统一登录改造"}
    payload.update(extra)
    return api.post(f"/api/orgs/{org_id}/dispatches", json=payload)


def test_create_dispatch_creates_child_issues(client):
    api, _state, calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)

    resp = _create(api, org_id, [TARGET_A, TARGET_B])
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["dispatch_id"]
    assert body["status"] == "running", body
    assert len(body["targets"]) == 2
    assert all(t["status"] == "running" for t in body["targets"])
    assert all(t["child_issue_number"] > 0 for t in body["targets"])
    assert len(calls) == 2
    # 并发创建不保证回调顺序：按 repo_key 映射断言
    _by_repo = {c["repo_key"]: c for c in calls}
    assert all(c["title"].startswith(f"[Org #{ORG_ISSUE}]") for c in calls)
    assert _by_repo[TARGET_A]["scene_id"] == SCENE_A
    assert _by_repo[TARGET_B]["scene_id"] == SCENE_B
    assert all(c["user"]["auth_type"] == "internal" for c in calls)
    assert all(c["user"]["token"] == "bot-token-ok" for c in calls)
    # P0-4：预检容忍 SRE，但不写执行跳过标记（SRE 仍会跑）
    assert all(c["skip_terminal_sre"] is False for c in calls)
    # 标准场景无末尾 SRE：预检也不放宽
    assert all(c["precheck_skip_terminal_sre"] is False for c in calls)

    with db_lock:
        c = db.cursor()
        events = [r[0] for r in c.execute(
            "SELECT event_type FROM audit_logs WHERE detail LIKE ?",
            (f"%{TARGET_A}%",)).fetchall()]
    assert "dispatch_created" in events
    assert "target_created" in events


def test_dispatch_sre_scene_precheck_tolerated_but_execution_not_skipped(client):
    """P0-4：末尾 SRE 只在预检放宽；执行跳过标记必须为 False（SRE 仍会跑）。"""
    api, _state, calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    _seed_scene(TARGET_A, SCENE_A, nodes=[
        {"id": "vod", "tag": "vod", "skill": "vod-cli", "next": "issue", "handoff": "a2a"},
        {"id": "issue", "tag": "issue", "skill": "issue-cli", "next": "coding", "handoff": "a2a"},
        {"id": "coding", "tag": "coding", "skill": "coding-cli", "next": "qa", "handoff": "a2a"},
        {"id": "qa", "tag": "qa", "skill": "qa-cli", "next": "sre", "handoff": "a2a"},
        {"id": "sre", "tag": "sre", "skill": "deploy-cli", "next": "done", "handoff": "complete"},
    ])
    resp = _create(api, org_id, [TARGET_A])
    assert resp.status_code == 201, resp.text
    assert len(calls) == 1
    call = calls[0]
    assert call["skip_terminal_sre"] is False
    assert call["precheck_skip_terminal_sre"] is True
    # 目标行仍记录 sre_skipped=1（父收口忽略 SRE），但子 Issue 不写执行跳过标记
    with db_lock:
        c = db.cursor()
        trow = c.execute(
            "SELECT sre_skipped FROM grape_t_org_dispatch_target WHERE repo_key=?",
            (TARGET_A,)).fetchone()
        irow = c.execute(
            "SELECT skip_terminal_sre FROM issue WHERE repo_key=? ORDER BY issue_number DESC LIMIT 1",
            (TARGET_A,)).fetchone()
    assert int(trow[0] or 0) == 1
    assert int(irow[0] or 0) == 0


def test_duplicate_dispatch_is_idempotent(client):
    api, _state, calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)

    first = _create(api, org_id, [TARGET_A, TARGET_B])
    assert first.status_code == 201, first.text
    first_body = first.json()

    # 运行中重复下派 → 409，不重复建单
    busy = _create(api, org_id, [TARGET_B, TARGET_A])
    assert busy.status_code == 409, busy.text
    assert busy.json()["detail"]["error_code"] == "DISPATCH_IN_PROGRESS"
    assert len(calls) == 2

    # 终态后重复下派 → 复用既有 dispatch 与 child issue，200
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_org_dispatch SET status='completed' WHERE id=?",
                  (first_body["dispatch_id"],))
        db.commit()

    second = _create(api, org_id, [TARGET_B, TARGET_A])
    assert second.status_code == 200, second.text
    second_body = second.json()
    assert second_body["dispatch_id"] == first_body["dispatch_id"]
    assert {t["repo_key"] for t in second_body["targets"]} == {TARGET_A, TARGET_B}
    assert len(calls) == 2


def test_empty_targets_auto_routes_via_repo_map(client, monkeypatch):
    from src.domains.mgmt import org_repo_map

    api, _state, calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    monkeypatch.setattr(
        org_repo_map,
        "recall_targets",
        lambda org_id, q, limit=3: {
            "query": q, "tokens": ["登录"], "targets": [TARGET_A],
            "candidates": [{"repo_key": TARGET_A, "score": 3, "reason": "命中：登录"}],
            "fallback": False, "limit": limit,
        },
    )

    resp = _create(api, org_id, [])
    assert resp.status_code in (200, 201), resp.text
    body = resp.json()
    assert {t["repo_key"] for t in body["targets"]} == {TARGET_A}
    assert body["targets_requested"] == [TARGET_A]
    assert [c["repo_key"] for c in calls] == [TARGET_A]


def test_invalid_target_rejected(client):
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    # 关联到别的组织，等价于未关联该组织
    from src.domains.mgmt.user.org_db import create_org

    other = create_org(slug=f"{SLUG}-other", name="other", owner_id=OTHER_UID)
    _seed_repo(UNLINKED, other["id"])

    resp = _create(api, org_id, [TARGET_A, UNLINKED])
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["error_code"] == "INVALID_TARGET"


def test_non_admin_forbidden(client):
    """#3832：矩阵 create=allow(own_org)——成员可建批次，非成员仍不得建。"""
    api, state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    from src.domains.mgmt.user.org_db import add_org_member

    assert add_org_member(org_id, MEMBER_UID, "member")
    state["role_uid"] = MEMBER_UID
    assert _create(api, org_id, [TARGET_A]).status_code == 201

    state["role_uid"] = OTHER_UID
    resp = _create(api, org_id, [TARGET_A])
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["error_code"] == "PERMISSION_DENIED"


def test_bot_token_missing_isolated(client, monkeypatch):
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    from src.domains.mgmt.user import db as user_db

    monkeypatch.setattr(
        user_db, "get_gitcode_token",
        lambda repo_key="", user_id=0: "" if repo_key == TARGET_B else "bot-token-ok",
    )
    monkeypatch.setattr(
        user_db, "get_repo_bot_token",
        lambda repo_key="": "" if repo_key == TARGET_B else "bot-token-ok",
    )

    resp = _create(api, org_id, [TARGET_A, TARGET_B])
    assert resp.status_code == 201, resp.text
    body = resp.json()
    by_repo = {t["repo_key"]: t for t in body["targets"]}
    assert by_repo[TARGET_A]["status"] == "running"
    assert by_repo[TARGET_B]["status"] == "failed"
    assert "BOT_TOKEN_MISSING" in by_repo[TARGET_B]["error"]
    # 仍有 TARGET_A 在途：批次必须保持 running，不能提前终态收口（否则长尾会漏收口）
    assert body["status"] == "running"


def test_scene_resolution_failure_isolated(client):
    api, _state, calls, _triggers = client
    org_id = _seed_org()
    _seed_repo(ORG_REPO_KEY, org_id)
    _seed_repo(TARGET_A, org_id, dev_scene=SCENE_A, scene_id=SCENE_A)
    # TARGET_B 关联组织但没有任何 active 场景，且未配置默认场景
    _seed_repo(TARGET_B, org_id)
    _seed_org_issue(org_id)

    resp = _create(api, org_id, [TARGET_A, TARGET_B])
    assert resp.status_code == 201, resp.text
    body = resp.json()
    by_repo = {t["repo_key"]: t for t in body["targets"]}
    assert by_repo[TARGET_A]["status"] == "running"
    assert by_repo[TARGET_B]["status"] == "failed"
    assert "NO_TARGET_SCENE" in by_repo[TARGET_B]["error"]
    assert len(calls) == 1
    assert body["status"] == "running"


def test_sweep_aggregates_completion_and_timeout(client):
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    from src.domains.mgmt import org_dispatch

    created = _create(api, org_id, [TARGET_A, TARGET_B]).json()
    by_repo = {t["repo_key"]: t for t in created["targets"]}

    with db_lock:
        c = db.cursor()
        # TARGET_A 完成
        c.execute(
            "UPDATE issue SET status='completed', stage='done' WHERE repo_key=? AND issue_number=?",
            (TARGET_A, by_repo[TARGET_A]["child_issue_number"]),
        )
        # TARGET_B 超时（2h 前开始，仍 active）
        old = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        c.execute(
            "UPDATE grape_t_org_dispatch_target SET started_at=? WHERE repo_key=? AND dispatch_id=?",
            (old, TARGET_B, created["dispatch_id"]),
        )
        db.commit()

    org_dispatch.sweep_once()

    detail = api.get(f"/api/orgs/{org_id}/dispatches/{created['dispatch_id']}").json()
    by_repo = {t["repo_key"]: t for t in detail["targets"]}
    assert by_repo[TARGET_A]["status"] == "completed"
    assert by_repo[TARGET_B]["status"] == "failed"
    assert "timeout" in by_repo[TARGET_B]["error"]
    assert detail["status"] == "partial_failed"

    with db_lock:
        c = db.cursor()
        events = [r[0] for r in c.execute(
            "SELECT event_type FROM audit_logs WHERE detail LIKE ?",
            (f"%{TARGET_A}%",)).fetchall()]
    assert "dispatch_partial_failed" in events

    # 重试后完成 → dispatch completed
    resp = api.post(
        f"/api/orgs/{org_id}/dispatches/{created['dispatch_id']}"
        f"/targets/{TARGET_B}/retry"
    )
    assert resp.status_code == 200, resp.text
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE issue SET status='completed', stage='done' WHERE repo_key=? AND issue_number=?",
            (TARGET_B, by_repo[TARGET_B]["child_issue_number"]),
        )
        db.commit()
    org_dispatch.sweep_once()
    detail = api.get(f"/api/orgs/{org_id}/dispatches/{created['dispatch_id']}").json()
    assert detail["status"] == "completed"
    with db_lock:
        c = db.cursor()
        events = [r[0] for r in c.execute(
            "SELECT event_type FROM audit_logs WHERE detail LIKE ?",
            (f"%{TARGET_B}%",)).fetchall()]
    assert "dispatch_completed" in events


def test_cancel_cancels_children_and_dispatch(client):
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)

    created = _create(api, org_id, [TARGET_A, TARGET_B]).json()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, repo_key, "
            "issue_id, status) VALUES (?,?,?,?,?,?, 'running')",
            (f"t-{TARGET_A}", "sess-2112", 1, "p", TARGET_A,
             f"#{created['targets'][0]['child_issue_number']}"),
        )
        db.commit()

    resp = api.post(f"/api/orgs/{org_id}/dispatches/{created['dispatch_id']}/cancel")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "cancelled"

    detail = api.get(f"/api/orgs/{org_id}/dispatches/{created['dispatch_id']}").json()
    assert detail["status"] == "cancelled"
    assert all(t["status"] == "cancelled" for t in detail["targets"])
    with db_lock:
        c = db.cursor()
        statuses = {r[0] for r in c.execute(
            "SELECT status FROM issue WHERE repo_key IN (?, ?)", (TARGET_A, TARGET_B)
        ).fetchall()}
        events = [r[0] for r in c.execute(
            "SELECT event_type FROM audit_logs WHERE detail LIKE ?",
            (f"%{TARGET_A}%",)).fetchall()]
    assert statuses == {"cancelled"}
    assert "dispatch_cancelled" in events


def test_retry_reuses_child_issue(client):
    api, _state, _calls, triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)

    created = _create(api, org_id, [TARGET_A, TARGET_B]).json()
    target_b = next(t for t in created["targets"] if t["repo_key"] == TARGET_B)
    child = target_b["child_issue_number"]

    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE grape_t_org_dispatch_target SET status='failed', error='timeout' "
            "WHERE dispatch_id=? AND repo_key=?",
            (created["dispatch_id"], TARGET_B),
        )
        c.execute("UPDATE grape_t_org_dispatch SET status='partial_failed' WHERE id=?",
                  (created["dispatch_id"],))
        db.commit()

    resp = api.post(
        f"/api/orgs/{org_id}/dispatches/{created['dispatch_id']}"
        f"/targets/{TARGET_B}/retry"
    )
    assert resp.status_code == 200, resp.text
    target = resp.json()["target"]
    assert target["child_issue_number"] == child
    assert target["status"] == "running"
    assert triggers and triggers[-1][0] == TARGET_B and triggers[-1][1] == child

    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT COUNT(*) FROM issue WHERE repo_key=? AND issue_number=?",
            (TARGET_B, child),
        ).fetchone()
        events = [r[0] for r in c.execute(
            "SELECT event_type FROM audit_logs WHERE detail LIKE ?",
            (f"%{TARGET_B}%",)).fetchall()]
    assert row[0] == 1
    assert "target_retried" in events


def test_concurrent_dispatch_single_batch(client):
    """R1：并发发起同 targets 下派只落一条批次（幂等键唯一 + 同临界区查建）。"""
    api, _state, calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    from src.domains.mgmt import org_dispatch

    def _run():
        try:
            _payload, status = asyncio.run(org_dispatch.create_dispatch(
                org_id, org_issue_number=ORG_ISSUE, targets=[TARGET_A, TARGET_B],
                context={"goal": "race"}, title="并发下派", description="范围描述",
                scene_id="", user={"id": UID, "username": USERNAME}))
            return status
        except Exception as exc:  # HTTPException(409) 并发窗口落败
            return getattr(exc, "status_code", 500)

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted(f.result() for f in [pool.submit(_run), pool.submit(_run)])

    with db_lock:
        c = db.cursor()
        rows = c.execute(
            "SELECT id, idempotency_key FROM grape_t_org_dispatch WHERE org_id=?", (org_id,)
        ).fetchall()
    assert len(rows) == 1, statuses
    assert rows[0][1]
    assert statuses == [201, 409], statuses
    assert len(calls) == 2  # 仅胜出线程建了两个子单


def test_idempotency_key_unique_index_blocks_duplicate(client):
    """R1：批次幂等键唯一索引在 DB 层阻断重复批次（跨进程并发兜底）。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    key = "dupe-key-2112"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_org_dispatch "
            "(id, org_id, org_issue_number, status, idempotency_key) "
            "VALUES (?,?,?, 'running', ?)",
            (uuid.uuid4().hex, org_id, ORG_ISSUE, key),
        )
        db.commit()
        with pytest.raises(Exception):
            c.execute(
                "INSERT INTO grape_t_org_dispatch "
                "(id, org_id, org_issue_number, status, idempotency_key) "
                "VALUES (?,?,?, 'running', ?)",
                (uuid.uuid4().hex, org_id, ORG_ISSUE, key),
            )
            db.commit()
        db.rollback()


def test_sweep_recovers_stale_pending_target(client):
    """R2：建单中途重启遗留的 pending 目标被超时回收，dispatch 收敛且可再次下派。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    from src.domains.mgmt import org_dispatch

    created = _create(api, org_id, [TARGET_A]).json()
    did = created["dispatch_id"]
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE grape_t_org_dispatch_target SET status='pending', child_issue_number=0, "
            "child_task_id=0, started_at=NULL, created_at=? WHERE dispatch_id=?",
            (old, did),
        )
        db.commit()

    org_dispatch.sweep_once()

    detail = api.get(f"/api/orgs/{org_id}/dispatches/{did}").json()
    assert detail["status"] == "failed", detail
    assert detail["targets"][0]["status"] == "failed"
    assert "timeout" in detail["targets"][0]["error"]

    # 终态后同 targets 再下派不再永久 409
    again = _create(api, org_id, [TARGET_A])
    assert again.status_code == 200, again.text
    assert again.json()["dispatch_id"] == did


def test_timeout_query_uses_parameterized_utc_cutoff():
    """R2'：MySQL 兼容层只翻译无参 datetime('now')，带修饰符方言不得进入 SQL。"""
    import inspect

    from src.domains.mgmt import org_dispatch

    # 超时改为证据判定：_timeout_targets 委托 refresh，时间基准走参数化 helper
    source = inspect.getsource(org_dispatch._timeout_targets)
    assert "_refresh_targets_from_issues" in source
    helper = inspect.getsource(org_dispatch._target_timeout_cutoff)
    assert "TARGET_TIMEOUT_SECONDS" in helper
    assert "datetime('now'," not in helper


def test_cancel_held_when_target_already_completed(client):
    """R3：子单已完成时取消不下发 cancelled，返回未取消目标且状态不漂移。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)

    created = _create(api, org_id, [TARGET_A, TARGET_B]).json()
    did = created["dispatch_id"]
    child_a = next(
        t for t in created["targets"] if t["repo_key"] == TARGET_A
    )["child_issue_number"]
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE issue SET status='completed', stage='done' "
            "WHERE repo_key=? AND issue_number=?",
            (TARGET_A, child_a),
        )
        db.commit()

    resp = api.post(f"/api/orgs/{org_id}/dispatches/{did}/cancel")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is False
    assert body["status"] != "cancelled"
    assert TARGET_A in body["unresolved_targets"]

    detail = api.get(f"/api/orgs/{org_id}/dispatches/{did}").json()
    assert detail["status"] != "cancelled"
    by_repo = {t["repo_key"]: t for t in detail["targets"]}
    assert by_repo[TARGET_A]["status"] == "completed"


def test_retry_cancels_inflight_and_marks_trigger_failure(client, monkeypatch):
    """R4：重试前终止原在途 agent；pipeline 跳过（ok=false）时立即置 TRIGGER_FAILED。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    from src.domains.mgmt import org_dispatch

    created = _create(api, org_id, [TARGET_A]).json()
    did = created["dispatch_id"]
    child = created["targets"][0]["child_issue_number"]
    at_id = f"inflight-{TARGET_A}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, repo_key, "
            "issue_id, status) VALUES (?,?,?,?,?,?, 'running')",
            (at_id, "sess-r4", 1, "p", TARGET_A, f"#{child}"),
        )
        c.execute(
            "UPDATE grape_t_org_dispatch_target SET status='failed', error='timeout' "
            "WHERE dispatch_id=? AND repo_key=?",
            (did, TARGET_A),
        )
        c.execute("UPDATE grape_t_org_dispatch SET status='partial_failed' WHERE id=?", (did,))
        db.commit()

    seen = {}

    def _reject(repo_key, issue_number, scene_id):
        with db_lock:
            c = db.cursor()
            seen["agent_status"] = c.execute(
                "SELECT status FROM agent_tasks WHERE id=?", (at_id,)
            ).fetchone()[0]
        return {"ok": False, "seq": 0}

    monkeypatch.setattr(org_dispatch, "_trigger_child_issue", _reject)

    resp = api.post(
        f"/api/orgs/{org_id}/dispatches/{did}/targets/{TARGET_A}/retry"
    )
    assert resp.status_code == 200, resp.text
    assert seen.get("agent_status") == "cancelled"
    target = resp.json()["target"]
    assert target["status"] == "failed"
    assert "TRIGGER_FAILED" in target["error"]


def test_concurrent_retry_only_triggers_once(client, monkeypatch):
    """R4'：并发重试只有一个请求能抢占 failed→running 并触发 pipeline。"""
    import asyncio
    import threading
    from concurrent.futures import ThreadPoolExecutor

    api, _state, _calls, triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    from src.domains.mgmt import org_dispatch

    created = _create(api, org_id, [TARGET_A]).json()
    did = created["dispatch_id"]
    child = created["targets"][0]["child_issue_number"]
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE grape_t_org_dispatch_target SET status='failed', error='timeout' "
            "WHERE dispatch_id=? AND repo_key=?",
            (did, TARGET_A),
        )
        c.execute("UPDATE grape_t_org_dispatch SET status='partial_failed' WHERE id=?", (did,))
        db.commit()

    barrier = threading.Barrier(2)
    original_claim = org_dispatch._claim_failed_target_for_retry

    def _coordinated_claim(target_id, next_status):
        barrier.wait(timeout=5)
        return original_claim(target_id, next_status)

    monkeypatch.setattr(
        org_dispatch, "_claim_failed_target_for_retry", _coordinated_claim
    )

    async def _retry():
        return await org_dispatch.retry_target(
            org_id, did, TARGET_A, user={"id": UID, "username": USERNAME}
        )

    def _run_retry():
        try:
            result = asyncio.run(_retry())
            return ("ok", result["target"]["status"])
        except Exception as exc:
            return ("error", getattr(exc, "status_code", 500))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [f.result() for f in [pool.submit(_run_retry), pool.submit(_run_retry)]]

    assert len(triggers) == 1, (results, triggers)
    assert sorted(results) == [("error", 409), ("ok", "running")], results
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT child_issue_number, status FROM grape_t_org_dispatch_target "
            "WHERE dispatch_id=? AND repo_key=?",
            (did, TARGET_A),
        ).fetchone()
    assert str(row[0]) == str(child)
    assert row[1] == "running"


def test_retry_rebuild_preserves_description(client, monkeypatch):
    """R5：无子单目标重试重建后，子 Issue 目标范围与首次一致。"""
    api, _state, calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    from src.domains.mgmt.user import db as user_db

    desc = "仅改造登录与鉴权模块"
    monkeypatch.setattr(
        user_db, "get_gitcode_token",
        lambda repo_key="", user_id=0: "" if repo_key == TARGET_B else "bot-token-ok",
    )
    monkeypatch.setattr(
        user_db, "get_repo_bot_token",
        lambda repo_key="": "" if repo_key == TARGET_B else "bot-token-ok",
    )
    resp = api.post(
        f"/api/orgs/{org_id}/dispatches",
        json={"org_issue_number": ORG_ISSUE, "targets": [TARGET_A, TARGET_B],
              "context": {"goal": "mvp"}, "title": "统一登录改造", "description": desc},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    did = body["dispatch_id"]
    by_repo = {t["repo_key"]: t for t in body["targets"]}
    assert by_repo[TARGET_B]["status"] == "failed"
    assert not by_repo[TARGET_B]["child_issue_number"]
    assert len(calls) == 1  # 仅 TARGET_A 建成子单

    # 修复 token 后重试 → 重建子单，保留原目标范围描述
    monkeypatch.setattr(
        user_db, "get_gitcode_token", lambda repo_key="", user_id=0: "bot-token-ok",
    )
    monkeypatch.setattr(
        user_db, "get_repo_bot_token", lambda repo_key="": "bot-token-ok",
    )
    retry = api.post(
        f"/api/orgs/{org_id}/dispatches/{did}/targets/{TARGET_B}/retry"
    )
    assert retry.status_code == 200, retry.text
    assert len(calls) == 2
    rebuilt = calls[-1]
    assert rebuilt["repo_key"] == TARGET_B
    assert desc in rebuilt["description"]
    rebuilt_target = retry.json()["target"]
    assert rebuilt_target["status"] == "running"
    assert rebuilt_target["child_issue_number"] > 0
    with db_lock:
        c = db.cursor()
        stored = c.execute(
            "SELECT child_issue_number, status FROM grape_t_org_dispatch_target "
            "WHERE dispatch_id=? AND repo_key=?",
            (did, TARGET_B),
        ).fetchone()
    assert str(stored[0]) == str(rebuilt_target["child_issue_number"])
    assert stored[1] == "running"


def test_org_dispatch_openapi_is_dual_scope(client):
    """#1264 依赖：组织下派 CLI 可由 session token 调用，组织权限仍由路由显式校验。"""
    schema = app.openapi()
    operations = {
        "/api/orgs/{org_id}/dispatches": ("post", "get"),
        "/api/orgs/{org_id}/dispatches/{dispatch_id}": ("get",),
        "/api/orgs/{org_id}/dispatches/{dispatch_id}/cancel": ("post",),
        "/api/orgs/{org_id}/dispatches/{dispatch_id}/targets/{repo_key}/retry": ("post",),
    }
    for path, methods in operations.items():
        for method in methods:
            op = schema["paths"][path][method]
            expected = (
                "user_only"
                if path.endswith("/cancel") or path.endswith("/retry")
                else "dual"
            )
            assert op["x-token-scope"] == expected, (method, path, op["x-token-scope"])


def test_sweep_marks_target_failed_on_a2a_dispatch_failure(client):
    """A2A 派发失败后子 Issue 停在 processing/issue，target 不能永久 running。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    resp = _create(api, org_id, [TARGET_A])
    assert resp.status_code == 201, resp.text
    body = resp.json()
    dispatch_id = body["dispatch_id"]
    child = body["targets"][0]["child_issue_number"]
    assert child > 0

    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE issue SET status='processing', stage='issue' "
            "WHERE repo_key=? AND issue_number=?",
            (TARGET_A, child),
        )
        c.execute(
            "INSERT INTO events (repo_key, event_type, source, issue_id, title, "
            "status, result, created_at) VALUES (?,?,?,?,?,?,?,datetime('now'))",
            (TARGET_A, "a2a_event", "a2a", f"#{child}", "handoff", "failed",
             "[a2a_dispatch_failed] _enqueue_pipeline_task() got an unexpected keyword"),
        )
        db.commit()

    from src.domains.mgmt.org_dispatch import _refresh_targets_from_issues

    _refresh_targets_from_issues(dispatch_id)
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT status, error FROM grape_t_org_dispatch_target "
            "WHERE dispatch_id=? AND repo_key=?",
            (dispatch_id, TARGET_A),
        )
        status, error = c.fetchone()
    assert status == "failed"
    assert "A2A_DISPATCH_FAILED" in (error or "")


def test_transient_a2a_failure_recovers_after_real_qa_completion(client):
    """attempt 语义：早期 A2A 失败不得永久钉死；后续 QA completed 覆盖旧失败。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    _seed_scene(TARGET_A, SCENE_A, nodes=[
        {"id": "vod", "tag": "vod", "skill": "vod-cli", "next": "issue", "handoff": "a2a"},
        {"id": "issue", "tag": "issue", "skill": "issue-cli", "next": "coding", "handoff": "a2a"},
        {"id": "coding", "tag": "coding", "skill": "coding-cli", "next": "qa", "handoff": "a2a"},
        {"id": "qa", "tag": "qa", "skill": "qa-cli", "next": "sre", "handoff": "a2a"},
        {"id": "sre", "tag": "sre", "skill": "deploy-cli", "next": "done", "handoff": "complete"},
    ])
    body = _create(api, org_id, [TARGET_A]).json()
    dispatch_id = body["dispatch_id"]
    child = body["targets"][0]["child_issue_number"]
    from src.domains.mgmt import org_dispatch
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE issue SET status='processing', stage='coding' WHERE repo_key=? AND issue_number=?",
                  (TARGET_A, child))
        c.execute("INSERT INTO events (repo_key, event_type, source, issue_id, title, status, result, created_at) "
                  "VALUES (?,?,?,?,?,?,?,datetime('now'))",
                  (TARGET_A, "a2a_event", "a2a", f"#{child}", "handoff", "failed",
                   "[a2a_dispatch_failed] enqueue failed"))
        db.commit()
    org_dispatch._refresh_targets_from_issues(dispatch_id)
    with db_lock:
        c = db.cursor()
        status, fc = c.execute("SELECT status, failure_class FROM grape_t_org_dispatch_target "
                               "WHERE dispatch_id=? AND repo_key=?", (dispatch_id, TARGET_A)).fetchone()
    assert status == "failed" and fc == "transient", (status, fc)

    # 后续 QA 真实完成：旧 attempt 失败被覆盖
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE issue SET status='pending_review', stage='qa' WHERE repo_key=? AND issue_number=?",
                  (TARGET_A, child))
        c.execute("INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, issue_id, "
                  "repo_key, agent_type, status, attempts, event_seq) "
                  "VALUES (?,?,?,?,?,?,?,?,0,?)",
                  ("t_test_qa_after_a2a_fail", "sess", 1, "p", f"#{child}", TARGET_A,
                   "qa", "completed", 99))
        db.commit()
    org_dispatch._refresh_targets_from_issues(dispatch_id)
    with db_lock:
        c = db.cursor()
        status, outcome = c.execute("SELECT status, outcome FROM grape_t_org_dispatch_target "
                                    "WHERE dispatch_id=? AND repo_key=?", (dispatch_id, TARGET_A)).fetchone()
    assert status == "completed" and outcome == "qa_passed", (status, outcome)


def test_consecutive_transient_a2a_failures_exhaust_budget(client):
    """连续瞬时 A2A 失败按失败事件计数：预算耗尽才转 needs_review。

    retry_count 是「连续瞬时失败次数」：同一条失败事件不重复计数，人工重试清零。
    """
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    body = _create(api, org_id, [TARGET_A]).json()
    dispatch_id = body["dispatch_id"]
    child = body["targets"][0]["child_issue_number"]
    from src.domains.mgmt import org_dispatch
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE issue SET status='processing', stage='coding' "
                  "WHERE repo_key=? AND issue_number=?", (TARGET_A, child))
        db.commit()
    limit = org_dispatch.ORG_DISPATCH_TRANSIENT_RETRY_MAX
    for attempt in range(1, limit + 1):
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO events (repo_key, event_type, source, issue_id, "
                "title, status, result, created_at) "
                "VALUES (?,?,?,?,?,?,?,datetime('now'))",
                (TARGET_A, "a2a_event", "a2a", f"#{child}", "handoff", "failed",
                 "[a2a_dispatch_failed] enqueue failed"))
            db.commit()
        org_dispatch._refresh_targets_from_issues(dispatch_id)
        with db_lock:
            c = db.cursor()
            status, failure_class, retry_count = c.execute(
                "SELECT status, failure_class, retry_count FROM grape_t_org_dispatch_target "
                "WHERE dispatch_id=? AND repo_key=?", (dispatch_id, TARGET_A)).fetchone()
        assert retry_count == attempt, (status, failure_class, retry_count)
        if attempt < limit:
            assert status == "failed" and failure_class == "transient", (status, failure_class)
        else:
            assert status == "needs_review", (status, failure_class)
            assert failure_class == "retry_exhausted", failure_class


def test_a2a_failure_seq_reads_event_field_not_result_text(client):
    """失败计数读事件序号字段，而不是从 result 文案里反解 seq（QA CS5-16）。"""
    from src.domains.mgmt import org_dispatch

    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, event_type, source, issue_id, title, status, "
            "result, created_at) VALUES (?,?,?,?,?,?,?,datetime('now'))",
            (TARGET_A, "a2a_event", "a2a", "#7999", "handoff", "failed",
             "dispatch exploded without a seq token"),
        )
        db.commit()
        seq = c.lastrowid
    got_seq, err = org_dispatch._latest_failed_a2a(TARGET_A, "#7999")
    assert got_seq == seq, (got_seq, seq)
    assert err.startswith(f"A2A_DISPATCH_FAILED(seq={seq})"), err


def test_terminal_same_conclusion_decision_is_evidence_only():
    """终态同结论只刷新证据（不抬 revision）：防止聚合 recheck 每分钟重派。"""
    import json
    from src.domains.mgmt.org_dispatch import _target_decision

    t = {"id": "t-evidence-only", "status": "needs_review", "revision": 3,
         "outcome": "needs_review", "failure_class": "needs_review", "error": "",
         "pr_number": 8, "retry_count": 0, "attempt_started_seq": 0,
         "evidence_json": json.dumps({"merged": False, "task_seq": 20})}
    ev = {"attempt_seq": 0, "issue_number": 17, "timed_out": False,
          "issue_status": "awaiting_input", "stage": "coding",
          "task_status": "completed", "task_agent_type": "coding",
          "task_seq": 28, "qa_done": False, "merged": False, "pr_number": 8,
          "last_progress": "2026-12-11T10:50:53"}
    d = _target_decision(t, ev)
    assert d is not None and d.get("evidence_only") is True, d
    assert d["status"] == "needs_review"


def test_evidence_only_write_keeps_revision(client):
    """evidence_only 写回只更新证据，不动 revision / 不触发终态收口。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    import json
    from src.domains.mgmt import org_dispatch

    body = _create(api, org_id, [TARGET_A]).json()
    dispatch_id = body["dispatch_id"]
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE grape_t_org_dispatch_target SET status='needs_review', "
            "outcome='needs_review', failure_class='needs_review', error='', "
            "pr_number=8, revision=5, evidence_json=? "
            "WHERE dispatch_id=? AND repo_key=?",
            (json.dumps({"merged": False, "task_seq": 20}), dispatch_id, TARGET_A),
        )
        rev_before = c.execute(
            "SELECT revision FROM grape_t_org_dispatch WHERE id=?", (dispatch_id,)
        ).fetchone()[0]
        db.commit()
        tid = c.execute(
            "SELECT id FROM grape_t_org_dispatch_target WHERE dispatch_id=? AND repo_key=?",
            (dispatch_id, TARGET_A),
        ).fetchone()[0]
    decision = {"id": tid, "old": "needs_review", "status": "needs_review",
                "revision": 5, "pr_number": 8, "attempt_started_seq": 0,
                "evidence_only": True, "last_progress": "2026-12-11T10:50:53",
                "evidence": {"task_seq": 28, "merged": False}}
    org_dispatch._apply_target_decisions(dispatch_id, [decision])
    with db_lock:
        c = db.cursor()
        rev_after = c.execute(
            "SELECT revision FROM grape_t_org_dispatch WHERE id=?", (dispatch_id,)
        ).fetchone()[0]
        target_rev, ev_json = c.execute(
            "SELECT revision, evidence_json FROM grape_t_org_dispatch_target "
            "WHERE dispatch_id=? AND repo_key=?", (dispatch_id, TARGET_A)
        ).fetchone()
        closure = c.execute(
            "SELECT COUNT(*) FROM grape_t_org_dispatch_closure WHERE dispatch_id=?",
            (dispatch_id,),
        ).fetchone()[0]
    assert rev_after == rev_before, (rev_before, rev_after)
    assert target_rev == 5, target_rev
    assert json.loads(ev_json).get("task_seq") == 28
    assert closure == 0, closure


def test_timeout_with_pr_evidence_is_needs_review_not_failed(client):
    """超时但有 PR 证据：不能判失败，交人工补 QA。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    body = _create(api, org_id, [TARGET_A]).json()
    dispatch_id = body["dispatch_id"]
    child = body["targets"][0]["child_issue_number"]
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
    import json
    from src.domains.mgmt import org_dispatch
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_org_dispatch_target SET started_at=? WHERE dispatch_id=? AND repo_key=?",
                  (old, dispatch_id, TARGET_A))
        c.execute("INSERT INTO events (repo_key, event_type, source, issue_id, title, status, payload, created_at) "
                  "VALUES (?,?,?,?,?,?,?,datetime('now'))",
                  (TARGET_A, "pull_request_opened", "vcs", f"#{child}", "pr", "completed",
                   json.dumps({"pull_request": {"number": 6}})))
        db.commit()
    org_dispatch._refresh_targets_from_issues(dispatch_id)
    with db_lock:
        c = db.cursor()
        status, err = c.execute("SELECT status, error FROM grape_t_org_dispatch_target "
                                "WHERE dispatch_id=? AND repo_key=?", (dispatch_id, TARGET_A)).fetchone()
    assert status == "needs_review", (status, err)
    assert "PR" in (err or "")


def test_transient_failed_target_times_out_to_needs_review(client):
    """瞬时失败后无新失败事件、又越过超时：预算视为耗尽转人工，批次可收口。

    QA CS5-16 回归：此前 timeout_status 与原 failed 相同直接返回 None，
    transient failed 被聚合视为非终态，批次永久 running。
    """
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    body = _create(api, org_id, [TARGET_A]).json()
    dispatch_id = body["dispatch_id"]
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
    from src.domains.mgmt import org_dispatch
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE grape_t_org_dispatch_target SET started_at=?, status='failed', "
            "failure_class='transient', outcome='failed_retryable', retry_count=1, "
            "attempt_started_seq=10, error='A2A_DISPATCH_FAILED(seq=9)' "
            "WHERE dispatch_id=? AND repo_key=?",
            (old, dispatch_id, TARGET_A),
        )
        db.commit()
    org_dispatch._refresh_targets_from_issues(dispatch_id)
    with db_lock:
        c = db.cursor()
        status, failure_class, outcome = c.execute(
            "SELECT status, failure_class, outcome FROM grape_t_org_dispatch_target "
            "WHERE dispatch_id=? AND repo_key=?", (dispatch_id, TARGET_A)
        ).fetchone()
    assert status == "needs_review", (status, failure_class)
    assert failure_class == "retry_exhausted", failure_class
    assert outcome == "needs_review", outcome
    assert org_dispatch._aggregate_dispatch(dispatch_id) == "needs_review"


def test_target_transition_writes_audit(client):
    """证据驱动的目标级收口/重开必须写 audit_logs（QA F-1 C3）。

    批次仍在 running 时 target 已终态，批次终态审计覆盖不到该判定；按 dispatch
    过滤应恰好 2 条（有 PR → needs_review，无 PR → failed），重复 sweep 不再新增。
    """
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    body = _create(api, org_id, [TARGET_A, TARGET_B]).json()
    dispatch_id = body["dispatch_id"]
    child_a = next(t["child_issue_number"] for t in body["targets"]
                   if t["repo_key"] == TARGET_A)
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
    import json as _json
    from src.domains.mgmt import org_dispatch
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_org_dispatch_target SET started_at=? "
                  "WHERE dispatch_id=?", (old, dispatch_id))
        c.execute("INSERT INTO events (repo_key, event_type, source, issue_id, title, "
                  "status, payload, created_at) VALUES (?,?,?,?,?,?,?,datetime('now'))",
                  (TARGET_A, "pull_request_opened", "vcs", f"#{child_a}", "pr",
                   "completed", _json.dumps({"pull_request": {"number": 6}})))
        db.commit()
    org_dispatch._refresh_targets_from_issues(dispatch_id)

    def _audit_rows():
        with db_lock:
            c = db.cursor()
            return c.execute(
                "SELECT detail FROM audit_logs WHERE event_type='target_transition' "
                "AND detail LIKE ?", (f"%{dispatch_id}%",)
            ).fetchall()

    rows = _audit_rows()
    parsed = [_json.loads(r[0]) for r in rows]
    assert len(parsed) == 2, parsed
    by_repo = {p["repo_key"]: p for p in parsed}
    a, b = by_repo[TARGET_A], by_repo[TARGET_B]
    assert a["from_status"] == "running" and a["to_status"] == "needs_review", a
    assert a["outcome"] == "needs_review" and a["failure_class"] == "timeout", a
    assert a["evidence"]["pr_number"] == 6, a
    assert b["to_status"] == "failed" and b["failure_class"] == "timeout", b
    assert b["outcome"] == "failed_retryable", b
    # 重复 sweep 不再新增审计（同状态同证据不重复落库）
    org_dispatch._refresh_targets_from_issues(dispatch_id)
    assert len(_audit_rows()) == 2


def test_repeated_refresh_on_timed_out_target_does_not_rewrite(client):
    """连续 sweep 不重写已超时终态目标：target revision / outbox / closure 不增长。

    覆盖两条超时终态：有 PR → needs_review，无 PR → failed。
    """
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    body = _create(api, org_id, [TARGET_A, TARGET_B]).json()
    dispatch_id = body["dispatch_id"]
    child_a = next(t["child_issue_number"] for t in body["targets"]
                   if t["repo_key"] == TARGET_A)
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
    import json

    from src.domains.mgmt import org_dispatch
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_org_dispatch_target SET started_at=? "
                  "WHERE dispatch_id=?", (old, dispatch_id))
        c.execute("INSERT INTO events (repo_key, event_type, source, issue_id, title, "
                  "status, payload, created_at) "
                  "VALUES (?,?,?,?,?,?,?,datetime('now'))",
                  (TARGET_A, "pull_request_opened", "vcs", f"#{child_a}", "pr",
                   "completed", json.dumps({"pull_request": {"number": 6}})))
        db.commit()
    org_dispatch._refresh_targets_from_issues(dispatch_id)
    with db_lock:
        c = db.cursor()
        states = dict(c.execute(
            "SELECT repo_key, status FROM grape_t_org_dispatch_target "
            "WHERE dispatch_id=?", (dispatch_id,)).fetchall())
    assert states[TARGET_A] == "needs_review", states
    assert states[TARGET_B] == "failed", states

    def _snapshot() -> tuple:
        with db_lock:
            c = db.cursor()
            revs = tuple(sorted(c.execute(
                "SELECT repo_key, revision FROM grape_t_org_dispatch_target "
                "WHERE dispatch_id=?", (dispatch_id,)).fetchall()))
            outbox = c.execute(
                "SELECT COUNT(*) FROM grape_t_org_dispatch_comment_outbox "
                "WHERE dispatch_id=?", (dispatch_id,)).fetchone()[0]
            closure = c.execute(
                "SELECT COUNT(*) FROM grape_t_org_dispatch_closure "
                "WHERE dispatch_id=?", (dispatch_id,)).fetchone()[0]
        return revs, int(outbox or 0), int(closure or 0)

    settled = _snapshot()
    org_dispatch._refresh_targets_from_issues(dispatch_id)
    org_dispatch._refresh_targets_from_issues(dispatch_id)
    assert _snapshot() == settled, (settled, _snapshot())


def test_batch_with_completed_and_transient_failure_stays_running(client):
    """一个完成 + 一个瞬时失败：批次不能提前 partial_failed。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    body = _create(api, org_id, [TARGET_A, TARGET_B]).json()
    dispatch_id = body["dispatch_id"]
    from src.domains.mgmt import org_dispatch
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_org_dispatch_target SET status='completed' "
                  "WHERE dispatch_id=? AND repo_key=?", (dispatch_id, TARGET_A))
        c.execute("UPDATE grape_t_org_dispatch_target SET status='failed', failure_class='transient', "
                  "error='A2A_DISPATCH_FAILED(seq=1)' WHERE dispatch_id=? AND repo_key=?",
                  (dispatch_id, TARGET_B))
        db.commit()
    status = org_dispatch._aggregate_dispatch(dispatch_id)
    assert status == "running", status


def test_retry_increments_attempt_and_clears_evidence(client):
    """重试必须开启新 attempt，旧失败证据不再参与。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    body = _create(api, org_id, [TARGET_A]).json()
    dispatch_id = body["dispatch_id"]
    from src.domains.mgmt import org_dispatch
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_org_dispatch_target SET status='failed', failure_class='timeout', "
                  "outcome='failed_retryable', attempt_no=1, retry_count=0 WHERE dispatch_id=? AND repo_key=?",
                  (dispatch_id, TARGET_A))
        db.commit()
    resp = api.post(f"/api/orgs/{org_id}/dispatches/{dispatch_id}/targets/{TARGET_A}/retry")
    assert resp.status_code == 200, resp.text
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT status, attempt_no, retry_count, outcome, failure_class "
                        "FROM grape_t_org_dispatch_target WHERE dispatch_id=? AND repo_key=?",
                        (dispatch_id, TARGET_A)).fetchone()
    assert row[0] == "running" and row[1] == 2 and row[2] == 0
    assert row[3] == "" and row[4] == ""


def test_join_policy_none_failed_min_one_success_completes_batch(client):
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    body = _create(api, org_id, [TARGET_A, TARGET_B]).json()
    dispatch_id = body["dispatch_id"]
    from src.domains.mgmt import org_dispatch
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_org_dispatch SET join_policy='none_failed_min_one_success' WHERE id=?",
                  (dispatch_id,))
        c.execute("UPDATE grape_t_org_dispatch_target SET status='completed' "
                  "WHERE dispatch_id=? AND repo_key=?", (dispatch_id, TARGET_A))
        c.execute("UPDATE grape_t_org_dispatch_target SET status='needs_review', failure_class='needs_review' "
                  "WHERE dispatch_id=? AND repo_key=?", (dispatch_id, TARGET_B))
        db.commit()
    status = org_dispatch._aggregate_dispatch(dispatch_id)
    assert status == "completed", status


@pytest.mark.parametrize("status_a,status_b,expected", [
    ("failed", "cancelled", "failed"),
    ("completed", "failed", "partial_failed"),
    ("completed", "needs_review", "needs_review"),
    ("needs_review", "needs_review", "needs_review"),
])
def test_join_policy_all_terminal_aggregates(client, status_a, status_b, expected):
    """all_terminal 三分支：全失败 → failed，部分失败 → partial_failed，其余 → needs_review。

    QA CS8-02 回归：该分支排在 transient/默认口径之前，写错会静默错误收口。
    """
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    body = _create(api, org_id, [TARGET_A, TARGET_B]).json()
    dispatch_id = body["dispatch_id"]
    from src.domains.mgmt import org_dispatch
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_org_dispatch SET join_policy='all_terminal' "
                  "WHERE id=?", (dispatch_id,))
        c.execute("UPDATE grape_t_org_dispatch_target SET status=? "
                  "WHERE dispatch_id=? AND repo_key=?",
                  (status_a, dispatch_id, TARGET_A))
        c.execute("UPDATE grape_t_org_dispatch_target SET status=? "
                  "WHERE dispatch_id=? AND repo_key=?",
                  (status_b, dispatch_id, TARGET_B))
        db.commit()
    status = org_dispatch._aggregate_dispatch(dispatch_id)
    assert status == expected, (status_a, status_b, status)


def test_sweep_marks_target_failed_on_failed_task(client):
    """issue_done 目标的最新中国任务失败且无在途重试时，不能等 2h 超时。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    resp = _create(api, org_id, [TARGET_A])
    assert resp.status_code == 201, resp.text
    body = resp.json()
    dispatch_id = body["dispatch_id"]
    child = body["targets"][0]["child_issue_number"]
    assert child > 0

    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE issue SET status='processing', stage='qa' "
            "WHERE repo_key=? AND issue_number=?",
            (TARGET_A, child),
        )
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, "
            "issue_id, repo_key, agent_type, status, attempts) "
            "VALUES (?,?,?,?,?,?,?,?,0)",
            ("t_test_failed_task", "sess", 1, "p", f"#{child}", TARGET_A,
             "qa", "failed"),
        )
        db.commit()

    from src.domains.mgmt.org_dispatch import _refresh_targets_from_issues

    _refresh_targets_from_issues(dispatch_id)
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT status, error FROM grape_t_org_dispatch_target "
            "WHERE dispatch_id=? AND repo_key=?",
            (dispatch_id, TARGET_A),
        )
        status, error = c.fetchone()
    assert status == "failed"
    assert "task_terminal" in (error or "")


def test_sweep_marks_task_terminal_target_failed_on_blocked_task(client):
    """Issue #4412：done_when=task_terminal 的 blocked 子任务须终态化，不能等 2h 超时。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    resp = _create(api, org_id, [TARGET_A], done_when="task_terminal")
    assert resp.status_code == 201, resp.text
    body = resp.json()
    dispatch_id = body["dispatch_id"]
    child = body["targets"][0]["child_issue_number"]
    assert child > 0

    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE issue SET status='processing', stage='coding' "
            "WHERE repo_key=? AND issue_number=?",
            (TARGET_A, child),
        )
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, "
            "issue_id, repo_key, agent_type, status, attempts) "
            "VALUES (?,?,?,?,?,?,?,?,0)",
            ("t_test_blocked_task_terminal", "sess", 1, "p", f"#{child}", TARGET_A,
             "coding", "blocked"),
        )
        db.commit()

    from src.domains.mgmt.org_dispatch import _refresh_targets_from_issues

    _refresh_targets_from_issues(dispatch_id)
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT status, error FROM grape_t_org_dispatch_target "
            "WHERE dispatch_id=? AND repo_key=?",
            (dispatch_id, TARGET_A),
        )
        status, error = c.fetchone()
    assert status == "failed", (status, error)
    assert "blocked" in (error or "")


def test_sweep_marks_target_failed_on_blocked_task(client):
    """Issue #4412：issue_done 目标的最新任务 blocked 时同样收口失败，不等 2h 超时。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    resp = _create(api, org_id, [TARGET_A])
    assert resp.status_code == 201, resp.text
    body = resp.json()
    dispatch_id = body["dispatch_id"]
    child = body["targets"][0]["child_issue_number"]
    assert child > 0

    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE issue SET status='processing', stage='coding' "
            "WHERE repo_key=? AND issue_number=?",
            (TARGET_A, child),
        )
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, "
            "issue_id, repo_key, agent_type, status, attempts) "
            "VALUES (?,?,?,?,?,?,?,?,0)",
            ("t_test_blocked_task_issue_done", "sess", 1, "p", f"#{child}", TARGET_A,
             "coding", "blocked"),
        )
        db.commit()

    from src.domains.mgmt.org_dispatch import _refresh_targets_from_issues

    _refresh_targets_from_issues(dispatch_id)
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT status, error FROM grape_t_org_dispatch_target "
            "WHERE dispatch_id=? AND repo_key=?",
            (dispatch_id, TARGET_A),
        )
        status, error = c.fetchone()
    assert status == "failed", (status, error)
    assert "blocked" in (error or "")


def test_create_dispatch_accepts_non_numeric_issue_ident(client):
    """Gitee IK* 等非数字 issue ident 可正常下派（D105）。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    ident = "IKW28R"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, org_id) VALUES (?,?,?,?,?,?,'active',?)",
            (UID, USERNAME, ORG_REPO_KEY, ident, "字符串编号需求", "描述", org_id),
        )
        db.commit()
    resp = api.post(
        f"/api/orgs/{org_id}/dispatches",
        json={"org_issue_number": ident, "targets": [TARGET_A],
              "title": "字符串编号需求", "description": "描述"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert str(body["org_issue_number"]) == ident
    assert body["targets"][0]["status"] == "running"


def test_scene_catalog_lists_linked_repo_scenes_without_secrets(client):
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_repo(ORG_REPO_KEY, org_id)
    _seed_repo(TARGET_A, org_id, dev_scene=SCENE_A, scene_id=SCENE_A)
    _seed_scene(TARGET_A, SCENE_A_ALT, advanced_options='{"secret":"do-not-leak"}')

    resp = api.get(
        f"/api/orgs/{org_id}/dispatch/scene-catalog",
        params={"repo_key": TARGET_A, "include": "executable"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["org_id"] == str(org_id)
    assert len(body["repos"]) == 1
    repo = body["repos"][0]
    assert repo["repo_key"] == TARGET_A
    assert repo["dev_scene"] == SCENE_A
    assert {"fallback_scene", "rules"} <= set(repo["scene_recommend_config"])
    scenes = {s["scene_id"]: s for s in repo["scenes"]}
    assert {SCENE_A, SCENE_A_ALT} <= set(scenes)
    assert scenes[SCENE_A]["is_default"] is True
    assert scenes[SCENE_A]["executable"] is True
    assert "advanced_options" not in resp.text
    assert "do-not-leak" not in resp.text


def test_scene_catalog_rejects_unlinked_repo(client):
    api, _state, _calls, _triggers = client
    org_id = _seed_org()

    resp = api.get(
        f"/api/orgs/{org_id}/dispatch/scene-catalog",
        params={"repo_key": UNLINKED},
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["error_code"] == "INVALID_TARGET"


def test_scene_catalog_marks_unexecutable_scene(client, monkeypatch):
    from src.domains.mgmt import org_dispatch_scene

    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_repo(ORG_REPO_KEY, org_id)
    _seed_repo(TARGET_A, org_id, dev_scene=SCENE_A, scene_id=SCENE_A)
    _seed_scene(TARGET_A, SCENE_A_ALT)

    def _fake_precheck(scene_id, repo_key="", user=None, explicit=True,
                       skip_terminal_sre=False):
        if scene_id == SCENE_A_ALT:
            return {"ok": False, "problems": [
                {"reason_code": "engine_missing", "message": "SRE 节点 sre 未绑定机器"},
            ]}
        return {"ok": True, "problems": []}

    monkeypatch.setattr(org_dispatch_scene.runtime_public, "precheck_scene", _fake_precheck)
    resp = api.get(
        f"/api/orgs/{org_id}/dispatch/scene-catalog",
        params={"repo_key": TARGET_A, "include": "executable"},
    )
    assert resp.status_code == 200, resp.text
    scenes = {s["scene_id"]: s for s in resp.json()["repos"][0]["scenes"]}
    assert scenes[SCENE_A_ALT]["executable"] is False
    assert scenes[SCENE_A_ALT]["problems"][0]["code"] == "engine_missing"


def test_target_scene_override_wins_over_repo_default(client):
    api, _state, calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    _seed_scene(TARGET_A, SCENE_A_ALT)

    resp = _create(
        api, org_id, [TARGET_A],
        target_scenes={TARGET_A: SCENE_A_ALT},
        scene_reasons={TARGET_A: "需求包含前端改动"},
    )
    assert resp.status_code == 201, resp.text
    assert calls[0]["scene_id"] == SCENE_A_ALT
    body = resp.json()
    assert body["target_scenes"][TARGET_A] == SCENE_A_ALT
    target = body["targets"][0]
    assert target["scene_id"] == SCENE_A_ALT
    assert target["scene_requested"] == SCENE_A_ALT
    assert target["scene_reason"] == "需求包含前端改动"


def test_invalid_target_scene_falls_back_to_repo_default(client):
    api, _state, calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)

    resp = _create(
        api, org_id, [TARGET_A],
        target_scenes={TARGET_A: "scene-missing"},
    )
    assert resp.status_code == 201, resp.text
    target = resp.json()["targets"][0]
    # 源默认场景末尾若带 SRE，按组织下派策略派生 no-SRE 场景；否则原样回退。
    assert target["scene_id"] == calls[0]["scene_id"]
    assert target["scene_id"] == SCENE_A
    assert target["scene_requested"] == "scene-missing"


def test_unexecutable_target_scene_falls_back_to_repo_default(client, monkeypatch):
    from src.domains.mgmt import org_dispatch_scene

    api, _state, calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    _seed_scene(TARGET_A, SCENE_A_ALT)

    def _fake_precheck(scene_id, repo_key="", user=None, explicit=True,
                       skip_terminal_sre=False):
        if scene_id == SCENE_A_ALT:
            return {"ok": False, "problems": [
                {"reason_code": "engine_missing", "message": "SRE 节点 sre 未绑定机器"},
            ]}
        return {"ok": True, "problems": []}

    monkeypatch.setattr(org_dispatch_scene.runtime_public, "precheck_scene", _fake_precheck)
    resp = _create(
        api, org_id, [TARGET_A],
        target_scenes={TARGET_A: SCENE_A_ALT},
    )
    assert resp.status_code == 201, resp.text
    assert calls[0]["scene_id"] == SCENE_A


def test_list_dispatches_filters_by_source_repo():
    """同一组织需求编号在多个关联仓库并存时，派发详情必须按来源仓库收敛。

    需求详情按「当前 issue 编号 + 当前仓库」取批次；只按编号过滤会把另一仓库
    的批次串到本仓需求上（Issue #6879）。
    """
    from src.domains.mgmt import org_dispatch

    org_id = _seed_org()
    other_repo = "gitcode:issue2112/svc-b"
    cross_platform_repo = "github:issue2112/svc-a"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_org_dispatch "
            "(id, org_id, org_issue_number, org_repo_key, status, plan_json) "
            "VALUES ('disp-repo-a', ?, ?, ?, 'completed', '{}')",
            (str(org_id), str(ORG_ISSUE), TARGET_A),
        )
        c.execute(
            "INSERT INTO grape_t_org_dispatch "
            "(id, org_id, org_issue_number, org_repo_key, status, plan_json) "
            "VALUES ('disp-repo-b', ?, ?, ?, 'completed', '{}')",
            (str(org_id), str(ORG_ISSUE), other_repo),
        )
        c.execute(
            "INSERT INTO grape_t_org_dispatch "
            "(id, org_id, org_issue_number, org_repo_key, status, plan_json) "
            "VALUES ('disp-repo-cross', ?, ?, ?, 'completed', '{}')",
            (str(org_id), str(ORG_ISSUE), cross_platform_repo),
        )
        db.commit()

    scoped_a = org_dispatch.list_dispatches(
        org_id, org_issue_number=ORG_ISSUE, org_repo_key=TARGET_A)
    assert [i["id"] for i in scoped_a["items"]] == ["disp-repo-a"]

    scoped_b = org_dispatch.list_dispatches(
        org_id, org_issue_number=ORG_ISSUE, org_repo_key=other_repo)
    assert [i["id"] for i in scoped_b["items"]] == ["disp-repo-b"]

    # 过滤走 repo_key_casefold：大小写/前缀写法差异不得过滤成 0 条（静默丢弃有效批次）。
    mixed_case = org_dispatch.list_dispatches(
        org_id, org_issue_number=ORG_ISSUE,
        org_repo_key="GitCode:Issue2112/Svc-A")
    assert [i["id"] for i in mixed_case["items"]] == ["disp-repo-a"]

    # 跨平台同名仓（owner/repo 相同、provider 不同）不得互相放行。
    github_same_name = org_dispatch.list_dispatches(
        org_id, org_issue_number=ORG_ISSUE, org_repo_key=cross_platform_repo)
    assert [i["id"] for i in github_same_name["items"]] == ["disp-repo-cross"]

    unscoped = org_dispatch.list_dispatches(org_id, org_issue_number=ORG_ISSUE)
    assert {i["id"] for i in unscoped["items"]} == {
        "disp-repo-a", "disp-repo-b", "disp-repo-cross"}


def test_lookup_org_issue_prefers_org_repo(monkeypatch):
    """关联仓库与组织仓库存在同名 issue_number 时，必须命中组织仓库。"""
    from src.domains.mgmt import org_dispatch
    from src.domains.mgmt.user import org_db

    repos = [
        {"repo_key": TARGET_A, "full_name": "issue2112/svc-a", "is_org_repo": 0},
        {"repo_key": ORG_REPO_KEY, "full_name": "issue2112/org-repo", "is_org_repo": 1},
    ]
    monkeypatch.setattr(org_db, "list_org_repos", lambda org_id: list(repos))
    monkeypatch.setattr(
        org_dispatch.runtime_public, "issue_brief",
        lambda repo_key, num: {"repo_key": repo_key, "issue_number": num}
        if str(num) == "1" else None)

    found = org_dispatch._lookup_org_issue("org-2112", 1)

    assert found and found["repo_key"] == ORG_REPO_KEY


def test_resolve_target_scene_ambiguous_without_recommendation(monkeypatch):
    """多场景且无默认/推荐时不得随便挑一个，交给 AI 明确选择。"""
    from src.domains.mgmt import org_dispatch_scene as ods

    monkeypatch.setattr(ods, "get_repo_scene", lambda repo_key: "")
    monkeypatch.setattr(ods, "get_scenes",
                        lambda repo_key="", **kw: [{"id": "s1"}, {"id": "s2"}])
    monkeypatch.setattr(ods, "scene_exists_in_repo", lambda sid, rk: True)
    monkeypatch.setattr(ods.runtime_public, "precheck_scene",
                        lambda *a, **kw: {"ok": True, "problems": []})

    detail = ods.resolve_target_scene_detail("gitcode:acme/svc", "")

    assert detail["scene_id"] == ""
    assert detail["source"] == "none"
    assert any("ambiguous scene" in w for w in detail["warnings"])


def test_resolve_target_scene_prefers_explicit_recommendation(monkeypatch):
    """显式推荐（AI 选场景）优先于默认/唯一，且必须可执行。"""
    from src.domains.mgmt import org_dispatch_scene as ods

    monkeypatch.setattr(ods, "get_repo_scene", lambda repo_key: "s_default")
    monkeypatch.setattr(ods, "get_scenes",
                        lambda repo_key="", **kw: [{"id": "s_default"}, {"id": "s_topic"}])
    monkeypatch.setattr(ods, "scene_exists_in_repo", lambda sid, rk: True)
    monkeypatch.setattr(ods.runtime_public, "precheck_scene",
                        lambda *a, **kw: {"ok": True, "problems": []})

    detail = ods.resolve_target_scene_detail("gitcode:acme/svc", "s_topic")

    assert detail["scene_id"] == "s_topic"
    assert detail["source"] == "explicit"


def test_child_body_org_follows_target_repo_org_after_rebind(client):
    """#4352：建单正文内嵌 org_id 取子 Issue 所属组织（目标仓当前托管组织）。

    模拟下派后仓库跨组织重绑定：重试重建子单时正文应内嵌新组织，而不是批次归属组织，
    保证与 ``issue.org_id``（managed_repos.org_id 权威）一致。
    """
    api, _state, calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    from src.domains.mgmt.user.org_db import create_org

    new_org = create_org(slug=f"{SLUG}-rebind", name="rebind", owner_id=OTHER_UID)
    assert new_org

    created = _create(api, org_id, [TARGET_A])
    assert created.status_code == 201, created.text
    did = created.json()["dispatch_id"]
    assert f'--org_id "{org_id}"' in calls[-1]["description"]

    with db_lock:
        c = db.cursor()
        c.execute("UPDATE managed_repos SET org_id=? WHERE repo_key=?",
                  (new_org["id"], TARGET_A))
        c.execute(
            "UPDATE grape_t_org_dispatch_target SET status='failed', child_issue_number=0, "
            "child_task_id=0 WHERE dispatch_id=? AND repo_key=?",
            (did, TARGET_A),
        )
        db.commit()

    retry = api.post(f"/api/orgs/{org_id}/dispatches/{did}/targets/{TARGET_A}/retry")
    assert retry.status_code == 200, retry.text
    rebuilt = calls[-1]["description"]
    assert f'--org_id "{new_org["id"]}"' in rebuilt
    assert f'--org_id "{org_id}"' not in rebuilt
    with db_lock:
        c = db.cursor()
        repo_org = c.execute(
            "SELECT org_id FROM managed_repos WHERE repo_key=?", (TARGET_A,)
        ).fetchone()[0]
    assert repo_org == new_org["id"]
    assert f'--org_id "{repo_org}"' in rebuilt


def test_child_issue_org_falls_back_to_dispatch_org(monkeypatch):
    """#4352：目标仓库无托管组织时，正文 org_id 回退 dispatch 归属组织。"""
    from src.domains.mgmt import org_dispatch

    monkeypatch.setattr("src.domains.mgmt.user.org_db.get_org_id_by_repo_key",
                        lambda repo_key: "")
    assert org_dispatch._child_issue_org_id("gitcode:x/unbound", "dispatch-org") == "dispatch-org"


def _seed_org_context_files(monkeypatch):
    monkeypatch.setattr(
        "src.domains.mgmt.org_context_repo._render_files",
        lambda org_id: {
            "org-context/rules.md": "# 组织硬规则\n\n安全合规",
            "org-context/profile.md": "# 组织简介",
        },
    )


def _create_context_dispatch(api, org_id) -> str:
    resp = _create(api, org_id, [TARGET_A])
    assert resp.status_code == 201, resp.text
    return resp.json()["dispatch_id"]


def test_context_route_visible_to_child_issue_org_member(client, monkeypatch):
    """#4352：子 Issue 所属组织成员经路由读取批次快照 → 200 且 files 非空。

    调用者需为子 Issue 所属组织成员（路由先校验组织存在 + 成员身份）。
    """
    from src.domains.mgmt.user.org_db import add_org_member, create_org

    api, state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    dispatch_id = _create_context_dispatch(api, org_id)

    child_org = create_org(slug=f"{SLUG}-child", name="child", owner_id=OTHER_UID)
    assert child_org
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE managed_repos SET org_id=? WHERE repo_key=?",
                  (child_org["id"], TARGET_A))
        db.commit()
    assert add_org_member(child_org["id"], MEMBER_UID, "member")
    state["role_uid"] = MEMBER_UID
    _seed_org_context_files(monkeypatch)

    resp = api.get(f"/api/orgs/{child_org['id']}/dispatches/{dispatch_id}/context")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["org_id"] == str(child_org["id"])
    assert body["dispatch_org_id"] == str(org_id)
    assert body["files"], body
    assert "org-context/rules.md" in body["files"]


def test_context_route_forbidden_for_other_org_member(client):
    """#4352：已存在的他组织成员读取不可见批次 → 403 ORG_DISPATCH_FORBIDDEN。"""
    from src.domains.mgmt.user.org_db import add_org_member, create_org

    api, state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)
    dispatch_id = _create_context_dispatch(api, org_id)

    foreign_org = create_org(slug=f"{SLUG}-foreign", name="foreign", owner_id=OTHER_UID)
    assert foreign_org
    assert add_org_member(foreign_org["id"], MEMBER_UID, "member")
    state["role_uid"] = MEMBER_UID

    resp = api.get(f"/api/orgs/{foreign_org['id']}/dispatches/{dispatch_id}/context")
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["error_code"] == "ORG_DISPATCH_FORBIDDEN"


def test_context_route_not_found_for_missing_dispatch(client):
    """#4352：dispatch 不存在 → 404 ORG_DISPATCH_NOT_FOUND（成员校验通过后）。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)

    resp = api.get(f"/api/orgs/{org_id}/dispatches/999999999/context")
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"]["error_code"] == "ORG_DISPATCH_NOT_FOUND"


def _patch_comment_post(monkeypatch):
    posted: list[tuple[int, str]] = []
    from src.domains.runtime.vcs.api_client import VcsApiClient

    def _fake(self, issue_number, body):
        posted.append((int(issue_number), body or ""))
        return {"id": 9001}

    monkeypatch.setattr(VcsApiClient, "post_issue_comment", _fake)
    return posted


def _closure_rows(dispatch_id: str) -> list[tuple]:
    with db_lock:
        return db.cursor().execute(
            "SELECT revision, terminal_status, status, comment_posted FROM "
            "grape_t_org_dispatch_closure WHERE dispatch_id=? ORDER BY revision",
            (dispatch_id,),
        ).fetchall()


def _org_issue_status(issue_number: int = ORG_ISSUE) -> str:
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM issue WHERE repo_key=? AND issue_number=? "
            "ORDER BY id DESC LIMIT 1",
            (ORG_REPO_KEY, issue_number),
        ).fetchone()
    return (row[0] if row else "") or ""


def test_failed_target_keeps_running_until_long_tail_completes(client, monkeypatch):
    """一个目标失败 + 另一个仍在跑：批次必须保持 running，完成后一次收口。

    旧实现会在这里提前 partial_failed 并占用收口幂等键，2h recheck 窗口
    耗尽后长尾目标完成也不会再收口。
    """
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_repo(ORG_REPO_KEY, org_id)
    _seed_repo(TARGET_A, org_id, dev_scene=SCENE_A, scene_id=SCENE_A)
    _seed_repo(TARGET_B, org_id)  # 无场景 → 建单时立即失败
    _seed_org_issue(org_id)
    posted = _patch_comment_post(monkeypatch)

    created = _create(api, org_id, [TARGET_A, TARGET_B]).json()
    by_repo = {t["repo_key"]: t for t in created["targets"]}
    assert by_repo[TARGET_A]["status"] == "running"
    assert by_repo[TARGET_B]["status"] == "failed"
    assert created["status"] == "running"
    assert not _closure_rows(created["dispatch_id"])

    # 长尾目标（模拟长尾 2h 窗口内完成）完成后，下一轮 sweep 才收口。
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE issue SET status='completed', stage='done' "
            "WHERE repo_key=? AND issue_number=?",
            (TARGET_A, by_repo[TARGET_A]["child_issue_number"]),
        )
        db.commit()
    from src.domains.mgmt import org_dispatch

    org_dispatch.sweep_once()

    detail = api.get(
        f"/api/orgs/{org_id}/dispatches/{created['dispatch_id']}").json()
    assert detail["status"] == "partial_failed", detail
    assert _org_issue_status() == "pending_review"
    rows = _closure_rows(created["dispatch_id"])
    assert rows and rows[-1][1] == "partial_failed" and rows[-1][2] == "finalized"
    assert posted, "长尾收口后必须写聚合评论"


def test_cancel_allowed_after_one_target_failed_while_other_running(client, monkeypatch):
    """旧实现 partial_failed 后 cancel 直接 400；新实现允许取消仍在途的目标。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_repo(ORG_REPO_KEY, org_id)
    _seed_repo(TARGET_A, org_id)  # 无场景 → 立即失败
    _seed_repo(TARGET_B, org_id, dev_scene=SCENE_B, scene_id=SCENE_B)
    _seed_org_issue(org_id)
    _patch_comment_post(monkeypatch)

    created = _create(api, org_id, [TARGET_A, TARGET_B]).json()
    by_repo = {t["repo_key"]: t for t in created["targets"]}
    assert created["status"] == "running"
    assert by_repo[TARGET_A]["status"] == "failed"

    resp = api.post(
        f"/api/orgs/{org_id}/dispatches/{created['dispatch_id']}/cancel")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True, body
    assert body["status"] == "partial_failed", body
    detail = api.get(
        f"/api/orgs/{org_id}/dispatches/{created['dispatch_id']}").json()
    by_repo = {t["repo_key"]: t for t in detail["targets"]}
    assert by_repo[TARGET_B]["status"] == "cancelled"


def test_target_terminal_comment_outbox_is_sent_once(client, monkeypatch):
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_repo(ORG_REPO_KEY, org_id)
    _seed_repo(TARGET_A, org_id, dev_scene=SCENE_A, scene_id=SCENE_A)
    _seed_repo(TARGET_B, org_id)  # 失败目标
    _seed_org_issue(org_id)
    posted = _patch_comment_post(monkeypatch)

    created = _create(api, org_id, [TARGET_A, TARGET_B]).json()
    with db_lock:
        outbox = db.cursor().execute(
            "SELECT status FROM grape_t_org_dispatch_comment_outbox "
            "WHERE dispatch_id=? AND target_status='failed'",
            (created["dispatch_id"],),
        ).fetchall()
    assert outbox, "目标失败必须落终态评论 outbox"

    from src.domains.mgmt import org_dispatch

    org_dispatch.drain_comment_outbox()
    assert len(posted) == 1, posted
    assert TARGET_B in posted[0][1], posted[0][1]
    assert "失败" in posted[0][1]
    org_dispatch.drain_comment_outbox()
    assert len(posted) == 1, "sent 后不得重复发送"


def test_retry_after_partial_failed_creates_new_closure_revision(client, monkeypatch):
    """重试后回到同一 terminal_status 也要重新收口，不能被旧幂等键锁死。"""
    api, _state, _calls, _triggers = client
    from src.domains.mgmt.user import db as user_db
    from src.domains.mgmt import org_dispatch

    org_id = _seed_org()
    _seed_standard(org_id)
    posted = _patch_comment_post(monkeypatch)
    # A 建单失败、B 正常 running
    monkeypatch.setattr(
        user_db, "get_repo_bot_token",
        lambda repo_key="": "" if repo_key == TARGET_A else "bot-token-ok",
    )
    created = _create(api, org_id, [TARGET_A, TARGET_B]).json()
    by_repo = {t["repo_key"]: t for t in created["targets"]}
    assert by_repo[TARGET_A]["status"] == "failed"

    # 完成 B → 第一次收口（A failed + B completed = partial_failed）
    with db_lock:
        db.cursor().execute(
            "UPDATE issue SET status='completed', stage='done' "
            "WHERE repo_key=? AND issue_number=?",
            (TARGET_B, by_repo[TARGET_B]["child_issue_number"]),
        )
        db.commit()
    org_dispatch.sweep_once()
    first_rows = _closure_rows(created["dispatch_id"])
    assert first_rows and first_rows[-1][2] == "finalized"

    # 重试 A，且再次失败：dispatch 仍 partial_failed，但 revision 必须前进并重新收口
    monkeypatch.setattr(
        org_dispatch, "_trigger_child_issue",
        lambda repo_key, issue_number, scene_id: {"ok": False, "seq": 0},
    )
    resp = api.post(
        f"/api/orgs/{org_id}/dispatches/{created['dispatch_id']}"
        f"/targets/{TARGET_A}/retry")
    assert resp.status_code == 200, resp.text
    org_dispatch.sweep_once()
    rows = _closure_rows(created["dispatch_id"])
    assert len(rows) >= 2, rows
    assert len({r[0] for r in rows}) == len(rows), "closure revision 必须唯一"


def test_second_different_target_batch_rejected_while_active(client):
    """同一 org issue 只允许一个 active batch，避免跨批次互相改写父状态。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_standard(org_id)

    first = _create(api, org_id, [TARGET_A])
    assert first.status_code == 201, first.text
    second = _create(api, org_id, [TARGET_A, TARGET_B])
    assert second.status_code == 409, second.text
    assert second.json()["detail"]["error_code"] == "ORG_DISPATCH_IN_PROGRESS"


def test_comment_outbox_handles_multiple_rows(client, monkeypatch):
    """一次 drain 多行时，UPDATE 会把 cursor.description 清空，不能复用列描述。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_repo(ORG_REPO_KEY, org_id)
    _seed_repo(TARGET_A, org_id)  # 两个都无场景 → 两条失败 outbox
    _seed_repo(TARGET_B, org_id)
    _seed_org_issue(org_id)
    posted = _patch_comment_post(monkeypatch)

    created = _create(api, org_id, [TARGET_A, TARGET_B]).json()
    assert created["status"] == "failed"
    from src.domains.mgmt import org_dispatch

    with db_lock:
        rows = db.cursor().execute(
            "SELECT kind,status FROM grape_t_org_dispatch_comment_outbox "
            "WHERE dispatch_id=?", (created["dispatch_id"],)).fetchall()
    assert len(rows) == 2, rows

    org_dispatch.drain_comment_outbox()
    assert len(posted) == 2, posted
    org_dispatch.drain_comment_outbox()
    assert len(posted) == 2, "sent 多行后不得重复发送"


def test_needs_review_target_advances_to_completed_after_human_confirm(client, monkeypatch):
    """人审通过（child completed）必须把 needs_review target 推进到 completed。"""
    api, _state, _calls, _triggers = client
    org_id = _seed_org()
    _seed_repo(ORG_REPO_KEY, org_id)
    _seed_repo(TARGET_A, org_id, dev_scene=SCENE_A, scene_id=SCENE_A)
    _seed_org_issue(org_id)
    _patch_comment_post(monkeypatch)
    from src.domains.mgmt import org_dispatch

    created = _create(api, org_id, [TARGET_A]).json()
    child = created["targets"][0]["child_issue_number"]
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE issue SET status='pending_review', stage='pending_review' "
                  "WHERE repo_key=? AND issue_number=?", (TARGET_A, child))
        db.commit()
    org_dispatch.sweep_once()
    d = api.get(f"/api/orgs/{org_id}/dispatches/{created['dispatch_id']}").json()
    assert d["status"] == "needs_review", d

    with db_lock:
        c = db.cursor()
        c.execute("UPDATE issue SET status='completed', stage='done' "
                  "WHERE repo_key=? AND issue_number=?", (TARGET_A, child))
        db.commit()
    org_dispatch.sweep_once()
    d = api.get(f"/api/orgs/{org_id}/dispatches/{created['dispatch_id']}").json()
    assert d["targets"][0]["status"] == "completed", d
    assert d["status"] == "completed", d
    # 全部 target completed 即确定收口，不再让人工点第二次确认。
    assert _org_issue_status() == "completed"



def test_org_dispatch_skips_terminal_sre_without_copying_scene():
    """不复制场景：源场景末尾 SRE 通过 skip 预检查放行，target 只打跳过标记。"""
    from src.domains.mgmt import org_dispatch
    from src.domains.mgmt.pipeline_config import create_custom_scene, get_pipeline_config

    nodes = [
        {"id": "vod", "tag": "vod", "skill": "vod-cli", "mode": "emit",
         "next": "issue", "handoff": "a2a"},
        {"id": "issue", "tag": "issue", "skill": "issue-cli", "mode": "emit",
         "next": "coding", "handoff": "a2a"},
        {"id": "coding", "tag": "coding", "skill": "coding-cli", "mode": "emit",
         "next": "qa", "handoff": "a2a"},
        {"id": "qa", "tag": "qa", "skill": "qa-cli", "mode": "emit",
         "next": "sre", "handoff": "a2a"},
        {"id": "sre", "tag": "sre", "skill": "deploy-cli", "mode": "emit",
         "next": "done", "handoff": "complete"},
    ]
    create_custom_scene(scene_id=SCENE_A, name="sre-scene", description="",
                        repo_key=TARGET_A, nodes=nodes)
    assert org_dispatch._scene_ends_with_sre(TARGET_A, SCENE_A) is True
    detail = org_dispatch._resolve_target_scene_detail(
        TARGET_A, SCENE_A, skip_terminal_sre=True)
    assert detail["scene_id"] == SCENE_A, detail
    cfg = get_pipeline_config(SCENE_A, repo_key=TARGET_A, use_cache=False) or {}
    assert [n.get("id") for n in cfg.get("nodes") or []] == ["vod", "issue", "coding", "qa", "sre"]
    # QA 真正完成（最新任务=qa/completed）才收口
    status, _ = org_dispatch._terminal_status_for(
        "issue_done", issue_status="pending_review", stage="qa",
        task_status="completed", merged=False, sre_skipped=True,
        task_agent_type="qa")
    assert status == "completed"

    # QA 还在跑：即使 issue pending_review 也不能提前收口
    status, _ = org_dispatch._terminal_status_for(
        "issue_done", issue_status="pending_review", stage="qa",
        task_status="running", merged=False, sre_skipped=True,
        task_agent_type="qa")
    assert status == "", status

    # 非 QA 的最新任务 completed + issue pending_review：不能冒充 QA 完成
    status, _ = org_dispatch._terminal_status_for(
        "issue_done", issue_status="pending_review", stage="qa",
        task_status="completed", merged=False, sre_skipped=True,
        task_agent_type="coding")
    assert status == "", status

    # QA 已过、SRE 失败/在跑：父 target 仍收口 completed（P0-1）
    for _stage, _status, _task in (("sre", "failed", "failed"),
                                   ("sre", "active", "running"),
                                   ("deploy", "failed", "failed")):
        status, _ = org_dispatch._terminal_status_for(
            "issue_done", issue_status=_status, stage=_stage,
            task_status=_task, merged=False, sre_skipped=True)
        assert status == "completed", (_stage, _status, status)

    # QA 自身失败：不得伪装成功
    status, _ = org_dispatch._terminal_status_for(
        "issue_done", issue_status="failed", stage="qa",
        task_status="failed", merged=False, sre_skipped=True)
    assert status == "", status


def test_org_entry_scene_is_never_a_target_pipeline(monkeypatch):
    """组织入口场景挂在组织仓库上，下派目标不能拿它当编码线。"""
    from src.domains.mgmt import org_dispatch_scene

    monkeypatch.setattr(org_dispatch_scene, "get_scenes",
                        lambda repo_key="": [{"id": "custom-org-1",
                                              "scene_type": "org"}])
    monkeypatch.setattr(org_dispatch_scene, "get_repo_scene",
                        lambda repo_key: "custom-org-1")
    monkeypatch.setattr(org_dispatch_scene, "scene_exists_in_repo",
                        lambda scene_id, repo_key: True)

    resolved = org_dispatch_scene.resolve_target_scene_detail("gitcode:a/b")
    assert resolved["scene_id"] == ""
    assert any("org entry scene" in w for w in resolved["warnings"])


def test_sre_failure_is_reported_but_never_blocks_closure():
    """SRE 失败只回显结论，父需求收口仍 completed。"""
    from src.domains.mgmt import org_dispatch

    status, error = org_dispatch._terminal_status_for(
        "issue_done", issue_status="pending_review", stage="sre",
        task_status="failed", merged=False, sre_skipped=True,
        sre_status="failed")
    assert status == "completed"
    assert error.startswith("sre_failed:")

    status, error = org_dispatch._terminal_status_for(
        "issue_done", issue_status="pending_review", stage="sre",
        task_status="completed", merged=False, sre_skipped=True,
        sre_status="completed")
    assert status == "completed"
    assert error == ""
