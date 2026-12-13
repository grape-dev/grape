"""Issue #6513：任务派发环境变量装配缺陷回归。

1. claim 时轮换出的新会话 token 必须回填进 claim 响应 env，否则执行端拿到刚被吊销的旧值；
2. 执行时按 pulls head 对齐后，注入的 ``GRAPE_REVIEW_HEAD_SHA`` 必须与工作区同源，
   并仅在执行时 pulls.get 真正核验时标注权威来源与取值时点。
"""
from __future__ import annotations

import hashlib
import json
import secrets

import pytest
from fastapi.testclient import TestClient

from src.domains.runtime.engine import service
from src.domains.runtime.engine.review_anchor import sync_env_anchor
from src.kernel.session_manager import db, db_lock

OLD_SHA = "8e8d315b" + "a" * 32
LIVE_SHA = "87b6014f" + "b" * 32


@pytest.fixture(autouse=True)
def _clean():
    _sql = (
        "DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:b6513/%'",
        "DELETE FROM engine_capabilities WHERE runtime_id IN "
        "(SELECT id FROM agent_runtimes WHERE credential_id IN "
        "(SELECT id FROM runtime_credentials WHERE name LIKE 'b6513-%'))",
        "DELETE FROM agent_runtimes WHERE credential_id IN "
        "(SELECT id FROM runtime_credentials WHERE name LIKE 'b6513-%')",
        "DELETE FROM runtime_credentials WHERE name LIKE 'b6513-%'",
        "DELETE FROM events WHERE repo_key LIKE 'gitcode:b6513/%'",
    )
    with db_lock:
        for _s in _sql:
            try:
                db.cursor().execute(_s)
            except Exception:
                pass
        db.commit()
    yield
    with db_lock:
        for _s in _sql:
            try:
                db.cursor().execute(_s)
            except Exception:
                pass
        db.commit()


@pytest.fixture
def client():
    return TestClient(__import__("src.api.main", fromlist=["app"]).app)


def _make_token(name: str) -> str:
    token = "rta_" + secrets.token_urlsafe(32)
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO runtime_credentials (token_hash, name, scope) VALUES (?,?, 'global')",
                  (hashlib.sha256(token.encode()).hexdigest(), name))
        db.commit()
    return token


def _register(client, token: str) -> int:
    r = client.post("/api/runtime/register", headers={"Authorization": f"Bearer {token}"},
                    json={"device_name": "b6513-dev", "runtimes": [{"name": "opencode"}]})
    assert r.status_code == 200, r.text
    return r.json()["runtimes"][0]["id"]


def _enqueue(tid: str, runtime_id: int, event_seq: int) -> str:
    return service.enqueue_task(
        agent_session_id=f"sess-{tid}",
        runtime_id=runtime_id,
        prompt="p", event_seq=event_seq,
        issue_id="#6513",
        repo_key="gitcode:b6513/repo", agent_type="issue", skill="issue",
    )


def _set_task_env(tid: str, env: dict) -> None:
    with db_lock:
        db.cursor().execute("UPDATE agent_tasks SET env_extra=? WHERE id=?",
                            (json.dumps(env), tid))
        db.commit()


def test_claim_backfills_rotated_session_token(client, monkeypatch):
    token = _make_token("b6513-cred-1")
    rid = _register(client, token)
    tid = _enqueue("a", rid, 65131)
    _set_task_env(tid, {"GRAPE_SESSION_TOKEN": "tk_revoked"})
    monkeypatch.setattr(service, "sync_task_session_token",
                        lambda *a, **k: "tk_fresh")

    claimed = service.claim(rid)

    assert claimed and claimed["id"] == tid
    assert claimed["env_extra"]["GRAPE_SESSION_TOKEN"] == "tk_fresh"
    assert "GRAPE_CLI_MODE" not in claimed["env_extra"]


def test_claim_keeps_old_token_when_sync_returns_empty(client, monkeypatch):
    token = _make_token("b6513-cred-2")
    rid = _register(client, token)
    tid = _enqueue("b", rid, 65132)
    _set_task_env(tid, {"GRAPE_SESSION_TOKEN": "tk_revoked"})
    monkeypatch.setattr(service, "sync_task_session_token",
                        lambda *a, **k: "")

    claimed = service.claim(rid)

    assert claimed and claimed["id"] == tid
    assert claimed["env_extra"]["GRAPE_SESSION_TOKEN"] == "tk_revoked"


def test_sync_env_anchor_labels_verified_live_head_with_source_and_timepoint():
    env = {
        "GRAPE_REVIEW_HEAD_SHA": OLD_SHA,
        "GRAPE_REVIEW_HEAD_SHA_SOURCE": "payload",
    }

    changed = sync_env_anchor(
        env, {"aligned": True, "sha": LIVE_SHA, "ref": "feat/issue-6513",
              "live_verified": True})

    assert changed == {"previous": OLD_SHA, "live": LIVE_SHA}
    assert env["GRAPE_REVIEW_HEAD_SHA"] == LIVE_SHA
    assert env["GRAPE_REVIEW_HEAD_REF"] == "feat/issue-6513"
    assert env["GRAPE_REVIEW_HEAD_SHA_SOURCE"] == "pulls.get:head.sha"
    assert env["GRAPE_REVIEW_HEAD_SHA_RESOLVED_AT"]


def test_sync_env_anchor_keeps_unverified_anchor_untouched():
    env = {
        "GRAPE_REVIEW_HEAD_SHA": OLD_SHA,
        "GRAPE_REVIEW_HEAD_SHA_SOURCE": "pulls.get:head.sha",
        "GRAPE_REVIEW_HEAD_SHA_RESOLVED_AT": "2026-01-01T00:00:00+00:00",
    }

    assert sync_env_anchor(
        env, {"aligned": True, "sha": OLD_SHA, "live_verified": False}) == {}
    assert env["GRAPE_REVIEW_HEAD_SHA"] == OLD_SHA
    assert env["GRAPE_REVIEW_HEAD_SHA_SOURCE"] == "pulls.get:head.sha"
    assert env["GRAPE_REVIEW_HEAD_SHA_RESOLVED_AT"] == "2026-01-01T00:00:00+00:00"


def test_sync_env_anchor_labels_branch_tip_with_its_own_source():
    env = {"GRAPE_REVIEW_HEAD_SHA": OLD_SHA, "GRAPE_REVIEW_HEAD_SHA_SOURCE": "payload"}

    sync_env_anchor(
        env, {"aligned": True, "sha": LIVE_SHA, "live_verified": False,
              "sha_source": "origin/feat/issue-6513"})

    assert env["GRAPE_REVIEW_HEAD_SHA"] == LIVE_SHA
    assert env["GRAPE_REVIEW_HEAD_SHA_SOURCE"] == "origin/feat/issue-6513"
    assert "GRAPE_REVIEW_HEAD_SHA_RESOLVED_AT" not in env


def test_sync_env_anchor_skips_unaligned_delivery():
    env = {"GRAPE_REVIEW_HEAD_SHA": OLD_SHA}

    assert sync_env_anchor(env, {"aligned": False, "sha": LIVE_SHA}) == {}
    assert env["GRAPE_REVIEW_HEAD_SHA"] == OLD_SHA
    assert "GRAPE_REVIEW_HEAD_SHA_RESOLVED_AT" not in env