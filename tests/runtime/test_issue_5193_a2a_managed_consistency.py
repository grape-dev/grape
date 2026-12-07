"""Issue #5193：a2a status 与 a2a handoff 对同一仓库的托管判定/候选键归一必须一致。

事故：对同一 repository 先 ``grape a2a handoff``（成功返回 seq），再以同值执行
``grape a2a status`` 却被 ``HTTP 400 A2A_TARGET_NOT_MANAGED`` 拒绝——handoff 走了
「可达性回退 + 事件落库」，而 status 只认 ``managed_repos`` 行，两侧判定分叉。

覆盖验收：
1. handoff 已受理过（候选键下有被受理 a2a 事件）的仓库，status 不再报
   ``A2A_TARGET_NOT_MANAGED``，且能查到交办事件；
2. status 与 handoff 复用同一 ``resolve_a2a_target`` 判定/候选键归一；
3. 确实未托管的仓库，两侧返回一致的 ``A2A_TARGET_NOT_MANAGED``（候选键可解释）；
4. 失败/跳过类事件不算「受理证据」。
"""
from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

from src.api.db_setup import init_database  # noqa: E402
from src.domains.runtime.a2a_repo_scope import (  # noqa: E402
    RESOLUTION_SOURCE_EVENT_EVIDENCE,
    RepoKeyResolution,
    resolve_a2a_target,
)
from src.domains.runtime.event_store import append_event  # noqa: E402
from src.kernel.repo_key import A2A_TARGET_NOT_MANAGED  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

REPO = "owner/repo5193"
REPO_KEY = "gitcode:owner/repo5193"
UNMANAGED = "someone/unmanaged5193"
ISSUE = "13"


@pytest.fixture(autouse=True)
def _init_db():
    init_database()
    _clean()
    yield
    _clean()


def _clean():
    with db_lock:
        c = db.cursor()
        for _rk in (REPO_KEY, "gitcode:someone/unmanaged5193",
                    "github:owner/repo5193", "gitee:owner/repo5193"):
            for _table in ("events", "managed_repos", "event_skipped"):
                try:
                    c.execute(f"DELETE FROM {_table} WHERE repo_key=?", (_rk,))
                except Exception:
                    pass
        db.commit()


def _seed_accepted_event(repo_key: str = REPO_KEY, status: str = "running",
                         agent: str = "qa") -> int:
    return append_event(
        repo_key=repo_key, event_type="a2a_event", title="A2A 交办",
        issue_id=f"#{ISSUE}", source="a2a", agent_type=agent, status=status,
        payload={"a2a_trace": True, "repository": REPO, "issue_number": ISSUE})


def _status(client, repository: str = REPO):
    return client.get("/api/a2a/status",
                      params={"repository": repository, "issue_number": ISSUE})


# ── 1. 共用判定：受理事件 = 已知目标 ─────────────────────────────────────

def test_event_evidence_resolves_previously_handed_off_repo():
    """managed_repos 无行，但候选键下有被受理事件 → 视为已知，不再判未托管。"""
    seq = _seed_accepted_event()
    assert seq > 0
    res = resolve_a2a_target(REPO)
    assert res.resolved is True
    assert res.repo_key == REPO_KEY
    assert res.resolution_source == RESOLUTION_SOURCE_EVENT_EVIDENCE
    assert res.error() is None
    assert REPO in res.attempted_keys


def test_failed_or_skipped_event_is_not_acceptance_evidence():
    """失败/跳过/取消/超时/阻塞事件不代表交办成功 → 不构成托管证据，仍按未托管报错。"""
    for st in ("failed", "skipped", "cancelled", "timeout", "timeout_failed", "blocked"):
        _seed_accepted_event(status=st)
    res = resolve_a2a_target(REPO)
    assert res.resolved is False
    err = res.error()
    assert err is not None and err.code == A2A_TARGET_NOT_MANAGED
    assert err.attempted_keys and all(k.endswith(REPO) for k in err.attempted_keys)


# ── 2. status 能查到 handoff 已受理的仓库事件 ──────────────────────────────

def test_status_finds_event_for_handed_off_repo_without_managed_row(monkeypatch):
    _seed_accepted_event()
    from src.domains.runtime.routes import webhook

    monkeypatch.setattr(webhook, "_authorize_a2a",
                        lambda request, repo_key: {"user_id": 1, "username": "u"})

    from fastapi.testclient import TestClient
    from src.api.main import app

    with TestClient(app) as client:
        r = _status(client)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["found"] is True
    assert data["repository"] == REPO
    assert data["events"] and data["events"][0]["seq"] > 0


def test_status_real_jwt_channel_still_requires_managed_repo(monkeypatch):
    """真实 JWT/API-Key 鉴权分支：未进 managed_repos 的仓库（即便有事件证据）→ 403。

    受理事件证据只对携带该仓库 repo 作用域会话/bot token 的执行侧通道放行；
    JWT/API-Key 用户级身份仍按 `get_managed_repos` 归属校验，防止任意登录用户
    凭 owner/repo 猜键读取未注册仓库的历史交接（跨租户信息泄露）。
    """
    _seed_accepted_event()
    from src.domains.runtime.routes import webhook
    from src.domains.mgmt import public as mgmt_public
    from fastapi import HTTPException

    monkeypatch.setattr(webhook, "is_jwt_or_api_key", lambda _u: True)
    monkeypatch.setattr(mgmt_public, "get_managed_repos", lambda _uid: [])
    with pytest.raises(HTTPException) as ei:
        webhook.a2a_status_endpoint(
            None, repository=REPO, issue_number=ISSUE, user={"id": 1})
    assert ei.value.status_code == 403
    assert ei.value.detail["reason_code"] == "repo_forbidden"


def test_handoff_event_evidence_still_requires_reachability_probe(monkeypatch):
    """写侧 handoff：即便有受理事件证据，仍需实时可达性探测，不放行已下线仓库。"""
    _seed_accepted_event()
    from src.domains.runtime.routes import webhook
    from src.domains.mgmt import public as mgmt_public
    from fastapi import HTTPException
    import asyncio

    monkeypatch.setattr(mgmt_public, "repo_registered_any", lambda _rk: False)
    monkeypatch.setattr(webhook, "_authorize_a2a",
                        lambda request, repo_key: {"user_id": 1, "username": "u"})
    probed = {"n": 0}

    def _probe(_repo_key, _hint=None):
        probed["n"] += 1
        return "no_token"

    monkeypatch.setattr(webhook, "_a2a_repo_fallback_check", _probe)
    body = webhook.A2AHandoffBody(agent="coding", payload={
        "repository": REPO, "issue_number": ISSUE,
        "context": "review", "account": "songspace"})
    with pytest.raises(HTTPException) as ei:
        asyncio.run(webhook.a2a_endpoint(None, body, None))
    assert probed["n"] == 1, "event evidence must NOT skip reachability probe on handoff"
    assert ei.value.detail["error_code"] == A2A_TARGET_NOT_MANAGED


# ── 3. 真未托管：两侧一致报错 + 候选键可解释 ───────────────────────────────

def test_unmanaged_repo_status_and_handoff_share_error_and_candidates(monkeypatch):
    from src.domains.runtime.routes import webhook

    # status：未托管 + 无事件证据 → A2A_TARGET_NOT_MANAGED，带候选键
    monkeypatch.setattr(webhook, "_authorize_a2a",
                        lambda request, repo_key: {"user_id": 1, "username": "u"})
    from fastapi.testclient import TestClient
    from src.api.main import app

    with TestClient(app) as client:
        s = client.get("/api/a2a/status",
                       params={"repository": UNMANAGED, "issue_number": ISSUE})
    assert s.status_code == 400, s.text
    s_detail = s.json()["detail"]
    assert s_detail["error_code"] == A2A_TARGET_NOT_MANAGED
    assert s_detail["attempted_keys"]

    # handoff：未认证 + 未托管 + 无事件证据 → 同一错误码
    import asyncio

    body = webhook.A2AHandoffBody(agent="coding", payload={
        "repository": UNMANAGED, "issue_number": ISSUE,
        "context": "review", "account": "songspace"})
    from fastapi import HTTPException

    monkeypatch.setattr(webhook, "_a2a_repo_fallback_check",
                        lambda repo_key, hint: "no_token")
    with pytest.raises(HTTPException) as ei:
        asyncio.run(webhook.a2a_endpoint(None, body, None))
    h_detail = ei.value.detail
    assert h_detail["error_code"] == A2A_TARGET_NOT_MANAGED
    assert h_detail["attempted_keys"]

    # 两侧候选键归一一致（同一 owner/repo 的 provider 变体）
    assert set(s_detail["attempted_keys"]) == set(h_detail["attempted_keys"])


# ── 4. 归一/回读：候选键即 RepoKeyResolution 的候选集（单一来源）──────────

def test_status_attempted_keys_come_from_shared_resolution(monkeypatch):
    from src.domains.runtime.routes import webhook
    from fastapi.testclient import TestClient
    from src.api.main import app

    monkeypatch.setattr(webhook, "_authorize_a2a",
                        lambda request, repo_key: {"user_id": 1, "username": "u"})
    with TestClient(app) as client:
        s = client.get("/api/a2a/status",
                       params={"repository": UNMANAGED, "issue_number": ISSUE})
    expected = list(RepoKeyResolution.resolve(UNMANAGED).candidates)
    assert s.status_code == 400
    assert s.json()["detail"]["attempted_keys"] == expected
    assert json.loads(s.text)["detail"]["attempted_keys"]