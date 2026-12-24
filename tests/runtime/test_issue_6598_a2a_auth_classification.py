"""Issue #6598：A2A 鉴权失败信封区分「任务终态 token 撤销」与「token 不对」。

24 小时三台主控 32 次 `A2A: unauthorized` 中 29 次是「同仓任务终态后 token 按宽限
撤销」，调用方按可恢复处理继续轮询（单任务 13 次 403、空转 4 分 13 秒）。本用例锁住：

- 同仓 `tk_` + 任务终态 → 403 携带 `auth_code=TOKEN_REVOKED_OR_TASK_FINISHED` /
  `action=stop_task_no_recovery` / `retryable=false` / `reason_code=token_revoked_task_finished`，
  `error_code` 与 HTTP 状态保持 `invalid_token` / 403；
- 跨仓 `tk_`（即便它自己的任务已终态）→ 仍是不可区分的 `invalid_token`；
- 同仓 `tk_` 过期但任务未终态 → 仍是 `invalid_token`（无停机语义）；
- 有效 bot token → 两端点行为零变化。

bot token 取自凭据存储（加密形态），此处替换取值为测试常量——被测分支是分类与信封，
不是凭据解密。
"""
from __future__ import annotations

import json

import pytest

from src.kernel.session_manager import db, db_lock

REPO_KEY = "gitcode:issue6598/r"
REPO = "issue6598/r"
OTHER_REPO_KEY = "gitcode:issue6598/other"
OTHER_REPO = "issue6598/other"
BOT_TOKEN = "bot-token-issue6598"
ISSUE = "6598"


def _clean():
    from src.domains.mgmt.pipeline_config import invalidate_scene_cache
    invalidate_scene_cache()
    with db_lock:
        c = db.cursor()
        for table in ("events", "event_skipped", "managed_repos", "issue"):
            for _rk in (REPO_KEY, OTHER_REPO_KEY):
                c.execute(f"DELETE FROM {table} WHERE repo_key=?", (_rk,))
        for table in ("session_api_tokens", "agent_tasks"):
            c.execute(f"DELETE FROM {table} WHERE repo_key IN (?,?)",
                      (REPO_KEY, OTHER_REPO_KEY))
        for _rk in (REPO_KEY, OTHER_REPO_KEY):
            owner, _, name = _rk.split(":", 1)[-1].partition("/")
            c.execute(
                "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
                "VALUES (?,?,?,?)", (_rk, owner, name, f"{owner}/{name}"))
        db.commit()


@pytest.fixture(autouse=True)
def _env():
    from src.api.db_setup import init_database
    init_database()
    _clean()
    yield


@pytest.fixture(autouse=True)
def _repo_bot_token(monkeypatch):
    from src.domains.mgmt import public as mgmt_public
    monkeypatch.setattr(mgmt_public, "get_repo_bot_token_no_global",
                        lambda repo_key: BOT_TOKEN if repo_key == REPO_KEY else "")


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient
    from src.api.main import app
    return TestClient(app)


def _seed_task(task_id: str, status: str, repo_key: str = REPO_KEY):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, agent_type, prompt, status) "
            "VALUES (?,?,0,0,?,?,?,'p',?)",
            (task_id, f"sess-{task_id}", f"#{ISSUE}", repo_key, "coding", status))
        db.commit()


def _expired_session_token(session_key: str, repo_key: str = REPO_KEY) -> str:
    from src.kernel.auth_sdk.auth_token import _sha256, issue_session_token
    token = issue_session_token(session_key=session_key, repo_key=repo_key,
                                agent_type="coding")
    with db_lock:
        db.cursor().execute(
            "UPDATE session_api_tokens SET expires_at='0' WHERE token_sha256=?",
            (_sha256(token),))
        db.commit()
    return token


def _handoff_body():
    return {
        "agent": "coding",
        "payload": {
            "repository": REPO,
            "account": REPO,
            "issue_number": ISSUE,
            "context": "Issue #6598 鉴权信封分类",
        },
    }


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def test_terminal_task_token_stops_polling_on_handoff(client, caplog):
    _seed_task("t_6598term", "failed")
    token = _expired_session_token("t_6598term")
    with caplog.at_level("WARNING"):
        r = client.post("/api/a2a", json=_handoff_body(), headers=_auth(token))
    assert r.status_code == 403, r.text
    data = r.json()
    assert data["code"] == 403
    assert data["auth_code"] == "TOKEN_REVOKED_OR_TASK_FINISHED"
    assert data["action"] == "stop_task_no_recovery"
    assert data["retryable"] is False
    assert data["reason_code"] == "token_revoked_task_finished"
    # 旧调用方按 error_code 读：契约不变，仅为附加语义
    assert data["error_code"] == "invalid_token"
    assert data["detail"]["error_code"] == "invalid_token"
    assert token not in r.text, "信封不得回显 token 明文"
    warnings = [rec.getMessage() for rec in caplog.records if rec.levelname == "WARNING"]
    assert any("任务已终态" in m for m in warnings), warnings
    assert not any(token in m for m in warnings), "日志不得打印 token 明文"


def test_terminal_task_token_stops_polling_on_status(client):
    _seed_task("t_6598term2", "completed")
    token = _expired_session_token("t_6598term2")
    r = client.get("/api/a2a/status",
                   params={"repository": REPO, "issue": ISSUE}, headers=_auth(token))
    assert r.status_code == 403, r.text
    data = r.json()
    assert data["auth_code"] == "TOKEN_REVOKED_OR_TASK_FINISHED"
    assert data["action"] == "stop_task_no_recovery"
    assert data["retryable"] is False
    assert data["reason_code"] == "token_revoked_task_finished"
    assert data["error_code"] == "invalid_token"


def test_expired_token_of_live_task_stays_invalid_token(client):
    """同仓 token 过期但任务未终态 → 仍是无停机语义的 invalid_token。

    停机信号只由「任务终态」给定；把过期本身也升级成 stop_task_no_recovery 会让
    任务进行中的调用方误停，比空转更难恢复。
    """
    _seed_task("t_6598live", "running")
    token = _expired_session_token("t_6598live")
    handoff = client.post("/api/a2a", json=_handoff_body(), headers=_auth(token))
    status = client.get("/api/a2a/status",
                        params={"repository": REPO, "issue": ISSUE}, headers=_auth(token))
    for r in (handoff, status):
        assert r.status_code == 403, r.text
        data = r.json()
        assert data["reason_code"] == "invalid_token", data
        assert "auth_code" not in data, data
        assert "action" not in data, data
        assert "TOKEN_REVOKED_OR_TASK_FINISHED" not in r.text, r.text


def test_foreign_repo_token_stays_indistinguishable(client):
    _seed_task("t_6598other", "completed", repo_key=OTHER_REPO_KEY)
    token = _expired_session_token("t_6598other", repo_key=OTHER_REPO_KEY)
    handoff = client.post("/api/a2a", json=_handoff_body(), headers=_auth(token))
    status = client.get("/api/a2a/status",
                        params={"repository": REPO, "issue": ISSUE}, headers=_auth(token))
    for r in (handoff, status):
        assert r.status_code == 403, r.text
        data = r.json()
        assert data["reason_code"] == "invalid_token", data
        # 现状信封无 error_code/auth_code：跨仓 token 不得附加任何停机语义
        assert "error_code" not in data, data
        assert "auth_code" not in data, data
        assert "TOKEN_REVOKED_OR_TASK_FINISHED" not in r.text, r.text
        assert "token_revoked_task_finished" not in r.text, r.text


def test_valid_bot_token_keeps_both_endpoints(client):
    created = client.post("/api/a2a", json=_handoff_body(), headers=_auth(BOT_TOKEN))
    assert created.status_code == 200, created.text
    seq = created.json()["seq"]
    assert seq > 0
    s = client.get("/api/a2a/status",
                   params={"repository": REPO, "event": str(seq)}, headers=_auth(BOT_TOKEN))
    assert s.status_code == 200, s.text
    data = s.json()
    assert data["found"] is True, data
    assert data["event"] == seq
    assert json.dumps(data, ensure_ascii=False).find("TOKEN_REVOKED") == -1