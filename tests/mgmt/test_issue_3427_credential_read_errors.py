from __future__ import annotations

import asyncio
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import require_no_session_token
from src.kernel.session_manager import db, db_lock

client = TestClient(app)

RK = "github:i3427/sample"
RK2 = "github:i3427/sample2"
RK_PATH_B = "github:i3427/pathb"
RK_GC = "gitcode:i3427/bot401"


class _StubProvider:

    provider_name = "github"

    def __init__(self, verify_result=None, verify_exc=None):
        self._verify_result = verify_result or {"login": "stub-login"}
        self._verify_exc = verify_exc
        self.verify_calls = []

    def global_bot_status_meta_key(self):
        return "global_bot_github_status"

    def token_storage_field(self):
        return "bot_github_token"

    def verify_token(self, token):
        self.verify_calls.append(token)
        if self._verify_exc:
            raise self._verify_exc
        return self._verify_result


def _encrypt(raw: str) -> str:
    if not raw:
        return raw
    from src.domains.mgmt.auth.credential_crypto import encrypt
    return encrypt(raw)


def _upsert_rc(repo_key: str, value: str):
    from src.domains.insight import public as insight_public
    from datetime import datetime
    insight_public.upsert_repo_credential_value(
        repo_key, "bot", value, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))


def _add_managed(repo_key: str, full_name: str, host_user_id: str = "0"):
    o, r = repo_key.split(":", 1)[1].split("/", 1)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name, host_user_id) VALUES (?,?,?,?,?)",
            (repo_key, o, r, full_name, host_user_id))
        c.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) "
            "VALUES (?,?,?,?,0,1)", (2, repo_key, o, r))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    try:
        from src.api import db_setup
        db_setup.init_database()
    except Exception:
        pass
    with db_lock:
        c = db.cursor()
        for rk in (RK, RK2, RK_PATH_B, RK_GC):
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            c.execute("DELETE FROM user_repos WHERE repo_key=? AND user_id=2", (rk,))
            c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=?", (rk,))
        c.execute("DELETE FROM meta WHERE key IN "
                  "('global_bot_github_token','global_bot_github_status',"
                  "'global_bot_gitcode_token','global_bot_gitcode_status',"
                  "'global_github_bot_token_status')")
        db.commit()
    try:
        from src.domains.mgmt.user.db import _invalidate_global_bot_cache
        _invalidate_global_bot_cache()
    except Exception:
        pass
    yield
    with db_lock:
        c = db.cursor()
        for rk in (RK, RK2, RK_PATH_B, RK_GC):
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            c.execute("DELETE FROM user_repos WHERE repo_key=? AND user_id=2", (rk,))
            c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=?", (rk,))
        c.execute("DELETE FROM meta WHERE key IN "
                  "('global_bot_github_token','global_bot_github_status',"
                  "'global_bot_gitcode_token','global_bot_gitcode_status',"
                  "'global_github_bot_token_status')")
        db.commit()
    try:
        from src.domains.mgmt.user.db import _invalidate_global_bot_cache
        _invalidate_global_bot_cache()
    except Exception:
        pass


def _set_global_bot(value: str):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('global_bot_github_token', ?)",
            (value,))
        db.commit()
    from src.domains.mgmt.user.db import _invalidate_global_bot_cache
    _invalidate_global_bot_cache()



def test_resolve_order_rc_wins_over_global_and_user(monkeypatch):
    _add_managed(RK, "i3427/sample")
    _upsert_rc(RK, _encrypt("rc-token"))
    _set_global_bot("global-token")
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    res = resolve_credential_detailed(RK)
    assert res.ok and res.source == "rc" and res.token == "rc-token"
    assert res.level == "repo_bot"


def test_resolve_order_global_when_rc_missing(monkeypatch):
    _add_managed(RK, "i3427/sample")
    _set_global_bot("global-token")
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    res = resolve_credential_detailed(RK)
    assert res.ok and res.source == "global" and res.token == "global-token"


def test_resolve_order_user_identity_fallback(monkeypatch):
    _add_managed(RK, "i3427/sample", host_user_id="u-123")
    monkeypatch.setattr(
        "src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id",
        lambda uid: {"id": str(uid), "username": "u1"})
    monkeypatch.setattr(
        "src.domains.mgmt.public.stored_access_token_any",
        lambda uid, p: _encrypt("user-token"))
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    res = resolve_credential_detailed(RK)
    assert res.ok and res.source == "user" and res.token == "user-token"


def test_resolve_path_b_includes_rc_and_global(monkeypatch):
    """Issue #8312：host_user_id 非空不再跳过 rc/global（仓库级 bot 优先）。"""
    _add_managed(RK_PATH_B, "i3427/pathb", host_user_id="u-123")
    _upsert_rc(RK_PATH_B, _encrypt("rc-token"))
    _set_global_bot("global-token")
    monkeypatch.setattr(
        "src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id",
        lambda uid: {"id": str(uid), "username": "u1"})
    monkeypatch.setattr(
        "src.domains.mgmt.public.stored_access_token_any",
        lambda uid, p: _encrypt("user-token"))
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    res = resolve_credential_detailed(RK_PATH_B)
    assert res.ok and res.source == "rc" and res.token == "rc-token"
    assert res.agent_identity == "bot"



def test_resolve_all_missing_token_missing():
    _add_managed(RK, "i3427/sample")
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    res = resolve_credential_detailed(RK)
    assert not res.ok and res.error_code == "TOKEN_MISSING"


def test_resolve_decrypt_failed_distinct_code(monkeypatch):
    _add_managed(RK, "i3427/sample")
    _upsert_rc(RK, "k1:Zm9v:YmFkY2lwaGVydGV4dA==")
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    res = resolve_credential_detailed(RK)
    assert not res.ok and res.error_code == "TOKEN_DECRYPT_FAILED"


def test_resolve_user_identity_decrypt_failed(monkeypatch):
    _add_managed(RK, "i3427/sample", host_user_id="u-123")
    monkeypatch.setattr(
        "src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id",
        lambda uid: {"id": str(uid), "username": "u1"})
    monkeypatch.setattr(
        "src.domains.mgmt.public.stored_access_token_any",
        lambda uid, p: "k1:Zm9v:YmFkY2lwaGVydGV4dA==")
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    res = resolve_credential_detailed(RK)
    assert not res.ok and res.error_code == "TOKEN_DECRYPT_FAILED"


def test_resolve_probe_upstream_401_rejected(monkeypatch):
    _add_managed(RK, "i3427/sample")
    _upsert_rc(RK, _encrypt("stale-token"))

    class _Err(Exception):
        pass

    def _extract(exc):
        return 401

    monkeypatch.setattr("src.domains.runtime.vcs.token_error.extract_http_status_from_exc",
                        _extract)
    stub = _StubProvider(verify_exc=_Err("GitHub API ... 401"))
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    res = resolve_credential_detailed(RK, provider=stub, probe=True)
    assert not res.ok and res.error_code == "TOKEN_REJECTED_UPSTREAM"


def test_resolve_probe_non_401_keeps_token(monkeypatch):
    _add_managed(RK, "i3427/sample")
    _upsert_rc(RK, _encrypt("good-token"))

    class _Err(Exception):
        pass

    def _extract(exc):
        return 503

    monkeypatch.setattr("src.domains.runtime.vcs.token_error.extract_http_status_from_exc",
                        _extract)
    stub = _StubProvider(verify_exc=_Err("timeout"))
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    res = resolve_credential_detailed(RK, provider=stub, probe=True)
    assert res.ok and res.token == "good-token" and res.source == "rc"


def test_resolve_probe_401_rc_falls_through_to_global(monkeypatch):
    _add_managed(RK, "i3427/sample")
    _upsert_rc(RK, _encrypt("stale-rc"))
    _set_global_bot("global-token")

    class _Err(Exception):
        pass

    class _SelectiveStub(_StubProvider):
        def verify_token(self, token):
            self.verify_calls.append(token)
            if token == "stale-rc":
                raise _Err("401 Bad credentials")
            return {"login": "stub-login"}

    monkeypatch.setattr("src.domains.runtime.vcs.token_error.extract_http_status_from_exc",
                        lambda e: 401)
    stub = _SelectiveStub()
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    res = resolve_credential_detailed(RK, provider=stub, probe=True)
    assert res.ok and res.source == "global" and res.token == "global-token"
    assert "rc:rejected_upstream" in res.degraded
    assert stub.verify_calls == ["stale-rc", "global-token"]


def test_resolve_decrypt_failed_rc_then_lower_layer_hit(monkeypatch):
    _add_managed(RK, "i3427/sample")
    _upsert_rc(RK, "k1:Zm9v:YmFkY2lwaGVydGV4dA==")
    _set_global_bot("global-token")
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    res = resolve_credential_detailed(RK)
    assert res.ok and res.source == "global" and res.token == "global-token"
    assert "rc:decrypt_failed" in res.degraded


def test_three_failure_codes_and_messages_distinct():
    from src.kernel.credential_errors import (CREDENTIAL_ERROR_MESSAGES,
                                              CREDENTIAL_ERROR_HTTP_STATUS,
                                              credential_error_detail)
    codes = ["TOKEN_MISSING", "TOKEN_DECRYPT_FAILED", "TOKEN_REJECTED_UPSTREAM",
             "REPO_NOT_BOUND_TO_USER", "CREDENTIAL_EXPIRED"]
    msgs = [CREDENTIAL_ERROR_MESSAGES[c] for c in codes]
    assert len(set(msgs)) == len(msgs)
    for c, m in zip(codes, msgs):
        assert len(m) > 20, "文案必须可行动而非一句空话"
    assert CREDENTIAL_ERROR_HTTP_STATUS["TOKEN_REJECTED_UPSTREAM"] == 401
    assert CREDENTIAL_ERROR_HTTP_STATUS["REPO_NOT_BOUND_TO_USER"] == 403
    assert CREDENTIAL_ERROR_HTTP_STATUS["CREDENTIAL_EXPIRED"] == 401
    d = credential_error_detail("TOKEN_MISSING", "GitHub")
    assert d["error_code"] == "TOKEN_MISSING" and d["code"] == 400
    assert "bot-token" in d["message"]



def setup_module():
    app.dependency_overrides[require_no_session_token] = lambda: {
        "id": 2, "username": "i3427-user", "login_provider": "gitcode",
        "auth_type": "api_key", "role": "admin"}


def teardown_module():
    app.dependency_overrides.clear()


def _patch_host_network(monkeypatch, rec):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "http://test.local/webhook/github")
    monkeypatch.setattr("src.domains.mgmt.routes.repos.with_oauth_token",
                        lambda *a, **k: None)
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager.setup_webhook",
                        lambda *a, **k: 1000)
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager.find_existing_webhook",
                        lambda *a, **k: None)

    def _fake_gh_req(method, url, token=None, *a, **k):
        if method == "GET" and str(url).endswith("/hooks"):
            return []
        return {"id": 999, "permissions": {"admin": True},
                "owner": {"login": "i3427-user"}}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._github_req", _fake_gh_req)


def test_host_no_credentials_400_token_missing_and_host_error(monkeypatch):
    _add_managed(RK2, "i3427/sample2")
    rec = {}
    _patch_host_network(monkeypatch, rec)
    r = client.post("/api/repos/host?provider=github",
                    json={"full_name": "i3427/sample2"})
    assert r.status_code == 400, r.text
    assert r.json()["detail"].get("error_code") == "TOKEN_MISSING"
    assert "未检测到任何可用凭据" in r.json()["detail"]["message"]
    from src.domains.mgmt.user.db import get_host_detail
    d = get_host_detail(RK2)
    assert d.get("error"), "host 失败必须写 managed_repos.host_error"
    assert d.get("status") == "failed" and d.get("step") == "resolve_token"


def test_host_uses_rc_bot_token_no_false_missing(monkeypatch):
    _add_managed(RK2, "i3427/sample2")
    _upsert_rc(RK2, _encrypt("pat-valid"))
    monkeypatch.setattr("src.domains.mgmt.routes.repos.get_user_token_for",
                        lambda *a, **k: "")
    rec = {"tokens": []}
    _patch_host_network(monkeypatch, rec)
    stub = _StubProvider()
    monkeypatch.setattr(
        "src.kernel.token_resolver.create_provider_from_repo_key", lambda rk: stub)
    r = client.post("/api/repos/host?provider=github",
                    json={"full_name": "i3427/sample2"})
    assert r.status_code == 200, r.text
    assert stub.verify_calls and set(stub.verify_calls) == {"pat-valid"}, \
        "解析命中后必须探活（rc 命中另取绑定 login，可能再 verify 一次）"
    from src.domains.mgmt.user.db import get_managed_repo_bot_username
    assert get_managed_repo_bot_username(RK2) == "stub-login"
    from src.domains.mgmt.user.db import get_host_user_id
    assert str(get_host_user_id(RK2) or "") in ("", "0")


def test_host_rc_uses_bound_bot_username_skips_global_invite(monkeypatch):
    from src.domains.mgmt.user.db import update_managed_repo_bot_username
    _add_managed(RK2, "i3427/sample2")
    _upsert_rc(RK2, _encrypt("rc-pat"))
    update_managed_repo_bot_username(RK2, "bound-bot")
    _set_global_bot("global-token")
    monkeypatch.setattr("src.domains.mgmt.routes.repos.get_user_token_for",
                        lambda *a, **k: "")
    _patch_host_network(monkeypatch, {})
    stub = _StubProvider()
    monkeypatch.setattr(
        "src.kernel.token_resolver.create_provider_from_repo_key", lambda rk: stub)

    def _no_invite(*a, **k):
        raise AssertionError("source=rc 不得走全局 bot 邀请流程")
    monkeypatch.setattr("src.domains.mgmt.routes.repos._try_github_bot_collaborator",
                        _no_invite)
    r = client.post("/api/repos/host?provider=github",
                    json={"full_name": "i3427/sample2"})
    assert r.status_code == 200, r.text
    from src.domains.mgmt.user.db import get_managed_repo_bot_username, get_host_user_id
    assert get_managed_repo_bot_username(RK2) == "bound-bot"
    assert str(get_host_user_id(RK2) or "") in ("", "0")
    assert stub.verify_calls == ["rc-pat"]


def test_host_source_user_explicit_when_no_global_bot(monkeypatch):
    """Issue #8312：未配置全局 bot 时才允许个人凭据，并显式保留 owner 身份。"""
    _add_managed(RK2, "i3427/sample2", host_user_id="2")
    monkeypatch.setattr(
        "src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id",
        lambda uid: {"id": str(uid), "username": "i3427-user"})
    monkeypatch.setattr(
        "src.domains.mgmt.public.stored_access_token_any",
        lambda uid, p: _encrypt("user-token"))
    _patch_host_network(monkeypatch, {})
    stub = _StubProvider()
    monkeypatch.setattr(
        "src.kernel.token_resolver.create_provider_from_repo_key", lambda rk: stub)

    r = client.post("/api/repos/host?provider=github",
                    json={"full_name": "i3427/sample2"})
    assert r.status_code == 200, r.text
    assert "user-token" in stub.verify_calls
    from src.domains.mgmt.user.db import get_host_user_id
    assert str(get_host_user_id(RK2) or "") not in ("", "0")


def test_credential_errors_token_verify_unavailable_layered():
    from src.kernel.credential_errors import (CREDENTIAL_ERROR_HTTP_STATUS,
                                               credential_error_detail)
    assert CREDENTIAL_ERROR_HTTP_STATUS["TOKEN_VERIFY_UNAVAILABLE"] == 502
    d = credential_error_detail("TOKEN_VERIFY_UNAVAILABLE", "GitHub")
    assert d["error_code"] == "TOKEN_VERIFY_UNAVAILABLE" and d["code"] == 502
    assert "校验通道" in d["message"]



def test_bind_bot_token_write_then_verify(monkeypatch):
    _add_managed(RK, "i3427/sample")
    stub = _StubProvider(verify_result={"login": "grapedev-bot"})
    monkeypatch.setattr(
        "src.kernel.token_resolver.create_provider_from_repo_key", lambda rk: stub)
    r = client.put("/api/repos/i3427/sample/bot-token",
                   json={"bot_token": "ghp_new_pat"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["bot_username"] == "grapedev-bot" and body["verified"] is True
    assert stub.verify_calls == ["ghp_new_pat"]
    from src.domains.insight import public as insight_public
    raw = insight_public.repo_credential_value(RK, "bot")
    assert raw and raw != "ghp_new_pat"
    from src.domains.mgmt.auth.credential_crypto import decrypt
    assert decrypt(raw) == "ghp_new_pat"
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    res = resolve_credential_detailed(RK)
    assert res.ok and res.source == "rc" and res.token == "ghp_new_pat"


def test_bind_bot_token_clears_path_b_host_user_id(monkeypatch):
    _add_managed(RK_PATH_B, "i3427/pathb", host_user_id="u-123")
    stub = _StubProvider()
    monkeypatch.setattr(
        "src.kernel.token_resolver.create_provider_from_repo_key", lambda rk: stub)
    r = client.put("/api/repos/i3427/pathb/bot-token",
                   json={"bot_token": "ghp_pathb_pat"})
    assert r.status_code == 200, r.text
    from src.domains.mgmt.user.db import get_host_user_id
    assert str(get_host_user_id(RK_PATH_B) or "") in ("", "0")
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    res = resolve_credential_detailed(RK_PATH_B)
    assert res.ok and res.source == "rc" and res.token == "ghp_pathb_pat"


def test_bind_bot_token_rejected_401(monkeypatch):
    _add_managed(RK, "i3427/sample")

    class _Err(Exception):
        pass

    monkeypatch.setattr(
        "src.domains.runtime.vcs.token_error.extract_http_status_from_exc",
        lambda e: 401)
    stub = _StubProvider(verify_exc=_Err("401 Bad credentials"))
    monkeypatch.setattr(
        "src.kernel.token_resolver.create_provider_from_repo_key", lambda rk: stub)
    r = client.put("/api/repos/i3427/sample/bot-token",
                   json={"bot_token": "ghp_bad"})
    assert r.status_code == 401, r.text
    assert r.json()["detail"].get("error_code") == "TOKEN_REJECTED_UPSTREAM"
    from src.domains.insight import public as insight_public
    assert insight_public.repo_credential_value(RK, "bot") == ""


def test_bind_bot_token_repo_not_found(monkeypatch):
    r = client.put("/api/repos/i3427/ghost/bot-token",
                   json={"bot_token": "ghp_x"})
    assert r.status_code == 404, r.text


def test_bind_bot_token_empty_body(monkeypatch):
    _add_managed(RK, "i3427/sample")
    r = client.put("/api/repos/i3427/sample/bot-token", json={"bot_token": ""})
    assert r.status_code == 400
    assert r.json()["detail"].get("error_code") == "TOKEN_MISSING"



def _run_create_task(repo_key: str):
    from fastapi import HTTPException
    from src.domains.runtime.issues_center import create_task_via_issue, TaskCreateBody
    body = TaskCreateBody(repo_key=repo_key, title="issue-3427", description="test")
    user = {"id": 2, "username": "i3427-user", "auth_type": "jwt", "role": "user"}
    try:
        asyncio.run(create_task_via_issue(body, user))
    except HTTPException as e:
        return e
    raise AssertionError("create_task_via_issue should raise HTTPException")


def _patch_scene_available(monkeypatch):
    monkeypatch.setattr(
        "src.domains.mgmt.pipeline_config.get_scenes",
        lambda **kwargs: [{"scene_id": "i3427-test-scene"}], raising=False)


def test_create_task_missing_layered_code(monkeypatch):
    _add_managed(RK2, "i3427/sample2")
    monkeypatch.setattr("src.api.deps.get_user_token_for_repo", lambda *a, **k: "")
    e = _run_create_task(RK2)
    assert e.status_code == 400
    assert e.detail.get("error_code") == "TOKEN_MISSING"


def test_create_task_decrypt_failed_layered_code(monkeypatch):
    _add_managed(RK2, "i3427/sample2")
    _upsert_rc(RK2, "k1:Zm9v:YmFkY2lwaGVydGV4dA==")
    monkeypatch.setattr("src.api.deps.get_user_token_for_repo", lambda *a, **k: "")
    e = _run_create_task(RK2)
    assert e.status_code == 400
    assert e.detail.get("error_code") == "TOKEN_DECRYPT_FAILED"


def test_create_task_rejected_upstream_status_401(monkeypatch):
    _add_managed(RK2, "i3427/sample2")
    _upsert_rc(RK2, _encrypt("stale-pat"))

    class _Err(Exception):
        pass

    stub = _StubProvider(verify_exc=_Err("401 Bad credentials"))
    monkeypatch.setattr(
        "src.kernel.token_resolver.create_provider_from_repo_key", lambda rk: stub)
    monkeypatch.setattr("src.domains.runtime.vcs.token_error.extract_http_status_from_exc",
                        lambda e: 401)
    monkeypatch.setattr("src.api.deps.get_user_token_for_repo", lambda *a, **k: "")
    e = _run_create_task(RK2)
    assert e.status_code == 401
    assert e.detail.get("error_code") == "TOKEN_REJECTED_UPSTREAM"



def test_a2a_403_decoupled_from_token_errors():
    from src.api.deps import get_user_or_none
    app.dependency_overrides[get_user_or_none] = lambda: {
        "id": 999999, "username": "i3427-unbound", "auth_type": "jwt", "role": "user"}
    try:
        r = client.post("/api/a2a", json={
            "agent": "qa",
            "payload": {"repository": "i3427/sample", "issue_number": 3427,
                        "context": "test"}})
    finally:
        app.dependency_overrides.pop(get_user_or_none, None)
    assert r.status_code == 403, r.text
    d = r.json()["detail"]
    assert d.get("error_code") == "REPO_NOT_BOUND_TO_USER"
    assert "user_repos" in d.get("message", "")
    assert "TOKEN" not in d.get("error_code", "")



def test_upsert_host_status_never_registers_repo():
    from src.domains.mgmt.user.db import upsert_host_status, managed_repo_exists
    _rk = "github:i3427/phantom"
    with db_lock:
        db.cursor().execute("DELETE FROM managed_repos WHERE repo_key=?", (_rk,))
        db.commit()
    try:
        assert managed_repo_exists(_rk) is False
        upsert_host_status(_rk, "failed", "resolve_token", "TOKEN_MISSING")
        assert managed_repo_exists(_rk) is False
        with db_lock:
            row = db.cursor().execute(
                "SELECT 1 FROM managed_repos WHERE repo_key=?", (_rk,)).fetchone()
        assert row is None
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM managed_repos WHERE repo_key=?", (_rk,))
            db.commit()


def test_upsert_host_status_updates_registered_repo():
    from src.domains.mgmt.user.db import upsert_host_status, get_host_status
    _add_managed(RK, "i3427/sample")
    upsert_host_status(RK, "failed", "resolve_token", "TOKEN_MISSING")
    assert get_host_status(RK) == "failed"
    upsert_host_status(RK, "", "", "")
    assert get_host_status(RK) == ""


def test_credential_error_code_for_converges_switch():
    from src.kernel.credential_errors import credential_error_code_for
    from src.domains.mgmt.auth.credential_resolver import CredentialResolution
    assert credential_error_code_for(None) == "TOKEN_MISSING"
    assert credential_error_code_for(CredentialResolution(ok=False)) == "TOKEN_MISSING"
    assert credential_error_code_for(
        CredentialResolution(ok=False, error_code="TOKEN_REJECTED_UPSTREAM")
    ) == "TOKEN_REJECTED_UPSTREAM"


def test_create_task_rejected_upstream_beats_legacy_user_token(monkeypatch):
    """建单入口：解析器已判 401 时，非空 legacy 用户 token 不再兜底（401 分层不被吞）。"""
    monkeypatch.setattr("src.domains.runtime.vcs.human_token.user_token", lambda *a, **k: "")
    _add_managed(RK2, "i3427/sample2")
    _upsert_rc(RK2, _encrypt("stale-pat"))

    class _Err(Exception):
        pass

    stub = _StubProvider(verify_exc=_Err("401 Bad credentials"))
    monkeypatch.setattr(
        "src.kernel.token_resolver.create_provider_from_repo_key", lambda rk: stub)
    monkeypatch.setattr("src.domains.runtime.vcs.token_error.extract_http_status_from_exc",
                        lambda e: 401)
    monkeypatch.setattr("src.api.deps.get_user_token_for_repo",
                        lambda *a, **k: "legacy-user-token")
    e = _run_create_task(RK2)
    assert e.status_code == 401
    assert e.detail.get("error_code") == "TOKEN_REJECTED_UPSTREAM"


def test_create_task_missing_falls_back_to_legacy_user_token(monkeypatch):
    _patch_scene_available(monkeypatch)
    _add_managed(RK2, "i3427/sample2")
    monkeypatch.setattr("src.api.deps.get_user_token_for_repo",
                        lambda *a, **k: "legacy-user-token")
    captured = {}

    from src.domains.runtime import issues_center as _ic

    def _fake_find(api_token, owner, repo, title, provider="", **kwargs):
        captured["token"] = api_token
        return None

    monkeypatch.setattr(_ic, "_find_open_issue_by_title", _fake_find)

    def _fake_create(self, title, body="", assignee="", **kwargs):
        return {"number": 3427}

    monkeypatch.setattr(
        "src.domains.runtime.vcs.api_client.VcsApiClient.create_issue", _fake_create)
    monkeypatch.setattr(_ic, "ensure_issue_task",
                        lambda *a, **k: (3427, True))
    from src.domains.runtime.issues_center import create_task_via_issue, TaskCreateBody
    body = TaskCreateBody(repo_key=RK2, title="issue-3427-fallback",
                          description="test", assignee="", scene_id="",
                          is_subtask_mode=0)
    user = {"id": 2, "username": "i3427-user", "auth_type": "jwt", "role": "user"}
    result = asyncio.run(create_task_via_issue(body, user))
    assert result.get("ok") is True, f"create failed: {result}"
    assert captured.get("token") == "legacy-user-token"



def _patch_gitcode_resolver_ok(monkeypatch):
    monkeypatch.setattr(
        "src.kernel.token_resolver.create_provider_from_repo_key",
        lambda rk: _StubProvider(verify_result={"login": "bot-login"}))


def _patch_no_user_refresh(monkeypatch):
    calls = []
    monkeypatch.setattr("src.domains.runtime.vcs.human_token.refresh_user_token",
                        lambda user, provider: calls.append((user, provider)) or "")
    return calls


def test_create_task_rc_bot_dedup_401_no_user_reauth(monkeypatch):
    _add_managed(RK_GC, "i3427/bot401")
    _upsert_rc(RK_GC, _encrypt("rc-bot-token"))
    _patch_gitcode_resolver_ok(monkeypatch)
    calls = _patch_no_user_refresh(monkeypatch)

    def _fake_find(api_token, owner, repo, title, provider="", **kwargs):
        raise RuntimeError("GitCode API 查重 failed (401): bad credentials")

    monkeypatch.setattr("src.domains.runtime.issues_center._find_open_issue_by_title",
                        _fake_find)
    e = _run_create_task(RK_GC)
    assert e.status_code == 401, e.detail
    assert e.detail.get("error_code") == "TOKEN_REJECTED_UPSTREAM"
    assert "Bot Token" in e.detail.get("message", "")
    assert "action" not in e.detail, "bot 来源 401 不得返回 reauth_required 跳 OAuth"
    assert calls == [], "bot 来源 401 不得触发用户 token 刷新"


def test_create_task_global_bot_dedup_401_no_user_reauth(monkeypatch):
    _add_managed(RK_GC, "i3427/bot401")
    _set_global_bot("global-bot-token")
    _patch_gitcode_resolver_ok(monkeypatch)
    calls = _patch_no_user_refresh(monkeypatch)

    def _fake_find(api_token, owner, repo, title, provider="", **kwargs):
        assert api_token == "global-bot-token"
        raise RuntimeError("GitCode API 查重 failed (401): bad credentials")

    monkeypatch.setattr("src.domains.runtime.issues_center._find_open_issue_by_title",
                        _fake_find)
    e = _run_create_task(RK_GC)
    assert e.status_code == 401, e.detail
    assert e.detail.get("error_code") == "TOKEN_REJECTED_UPSTREAM"
    assert "Bot Token" in e.detail.get("message", "")
    assert "action" not in e.detail
    assert calls == []


def test_create_task_rc_bot_create_401_no_user_reauth(monkeypatch):
    _patch_scene_available(monkeypatch)
    _add_managed(RK_GC, "i3427/bot401")
    _upsert_rc(RK_GC, _encrypt("rc-bot-token"))
    _patch_gitcode_resolver_ok(monkeypatch)
    calls = _patch_no_user_refresh(monkeypatch)
    monkeypatch.setattr("src.domains.runtime.issues_center._find_open_issue_by_title",
                        lambda *a, **k: None)

    def _fake_create(*a, **k):
        raise RuntimeError("GitCode API create failed (401): bad credentials")

    monkeypatch.setattr("src.domains.runtime.issues_center._create_issue_unified",
                        _fake_create)
    e = _run_create_task(RK_GC)
    assert e.status_code == 401, e.detail
    assert e.detail.get("error_code") == "TOKEN_REJECTED_UPSTREAM"
    assert "Bot Token" in e.detail.get("message", "")
    assert "action" not in e.detail, "bot 来源 401 不得返回 reauth_required 跳 OAuth"
    assert calls == [], "bot 来源 401 不得触发用户 token 刷新"


def test_create_task_user_source_dedup_401_keeps_reauth(monkeypatch):
    """对照：解析器 source=user 命中后查重 401，仍走用户登录失效引导（不回归）。"""
    monkeypatch.setattr("src.domains.runtime.vcs.human_token.user_token", lambda *a, **k: "")
    _add_managed(RK_GC, "i3427/bot401", host_user_id="u-9")
    monkeypatch.setattr(
        "src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id",
        lambda uid: {"id": str(uid), "username": "i3427-user"})
    monkeypatch.setattr(
        "src.domains.mgmt.public.stored_access_token_any",
        lambda uid, p: _encrypt("user-source-token"))
    _patch_gitcode_resolver_ok(monkeypatch)
    calls = _patch_no_user_refresh(monkeypatch)

    def _fake_find(api_token, owner, repo, title, provider="", **kwargs):
        assert api_token == "user-source-token"
        raise RuntimeError("GitCode API 查重 failed (401): bad credentials")

    monkeypatch.setattr("src.domains.runtime.issues_center._find_open_issue_by_title",
                        _fake_find)
    e = _run_create_task(RK_GC)
    assert e.status_code == 401, e.detail
    assert e.detail.get("action") == "reauth_required"
    assert "重新绑定/登录 GitCode" in e.detail.get("message", "")
    assert calls, "用户来源 401 必须尝试刷新一次"



def _set_legacy_bot(repo_key: str, token: str):
    with db_lock:
        db.cursor().execute(
            "UPDATE managed_repos SET bot_github_token=? WHERE repo_key=?",
            (_encrypt(token), repo_key))
        db.commit()


def test_resolve_reads_legacy_bot_column_when_rc_missing(monkeypatch):
    _add_managed(RK, "i3427/sample")
    _set_legacy_bot(RK, "legacy-bot-token")
    stub = _StubProvider()
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    res = resolve_credential_detailed(RK, provider=stub)
    assert res.ok and res.source == "rc" and res.token == "legacy-bot-token"


def test_host_error_text_token_missing_matches_layered_message(monkeypatch):
    from src.domains.mgmt.routes.repos import _host_error_text
    from src.kernel.credential_errors import CREDENTIAL_ERROR_MESSAGES
    assert _host_error_text("token_missing") == \
        CREDENTIAL_ERROR_MESSAGES["TOKEN_MISSING"]


class _NoopAccess:
    def __call__(self, *a, **k):
        return None


def _with_non_admin_user(fn):
    _orig = app.dependency_overrides.get(require_no_session_token)
    app.dependency_overrides[require_no_session_token] = lambda: {
        "id": 77, "username": "intruder", "auth_type": "jwt", "role": "user"}
    try:
        return fn()
    finally:
        if _orig is not None:
            app.dependency_overrides[require_no_session_token] = _orig


def test_bind_bot_token_not_repo_owner_403(monkeypatch):
    _add_managed(RK, "i3427/sample", host_user_id="u-owner")
    monkeypatch.setattr("src.api.deps.check_repo_access", _NoopAccess())

    def _run():
        return client.put("/api/repos/i3427/sample/bot-token",
                          json={"bot_token": "ghp_x"})
    r = _with_non_admin_user(_run)
    assert r.status_code == 403, r.text
    assert r.json()["detail"].get("error_code") == "NOT_REPO_OWNER"


def test_set_bot_token_not_repo_owner_403(monkeypatch):
    _add_managed(RK, "i3427/sample", host_user_id="u-owner")
    monkeypatch.setattr("src.api.deps.check_repo_access", _NoopAccess())

    def _run():
        return client.put("/api/repos/bot-token",
                          json={"full_name": "i3427/sample", "bot_token": "ghp_x"})
    r = _with_non_admin_user(_run)
    assert r.status_code == 403, r.text
    assert r.json()["detail"].get("error_code") == "NOT_REPO_OWNER"


def test_v5_host_precheck_records_fail_record_exits(monkeypatch):
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as R

    cases = [
        (HTTPException(status_code=403, detail={"error_code": "PERMISSION_DENIED"}),
         "permission_denied"),
        (RuntimeError("GitCode API GET x failed (404): missing"), "repo_not_found"),
        (RuntimeError("GitCode API GET x failed (401): bad token"), "permission_denied"),
        (RuntimeError("GitCode API GET x failed (403): forbidden"), "permission_denied"),
        (RuntimeError("GitCode API GET x failed (503): busy"), "upstream_unavailable"),
        (ValueError("boom"), "upstream_unavailable"),
    ]
    for exc, expected in cases:
        calls = []

        def _raise(*a, _exc=exc, **k):
            raise _exc

        monkeypatch.setattr(R, "with_oauth_token", _raise)
        try:
            R._v5_host_precheck("gitcode", "o", "r", "tok", {"id": 1},
                                lambda *a: calls.append(a))
        except Exception:
            pass
        assert calls, f"fail_record not called for {expected}"
        assert calls[0][1] == expected, calls


def test_bind_bot_token_provider_construction_structured_502(monkeypatch):
    _add_managed(RK, "i3427/sample")
    monkeypatch.setattr(
        "src.kernel.token_resolver.create_provider_from_repo_key",
        lambda rk: (_ for _ in ()).throw(ValueError("bad provider")))
    r = client.put("/api/repos/i3427/sample/bot-token",
                   json={"bot_token": "ghp_x"})
    assert r.status_code == 502, r.text
    assert r.json()["detail"].get("error_code") == "TOKEN_VERIFY_UNAVAILABLE"


def test_set_repo_bot_credential_rolls_back_rc_on_identity_clear_failure(monkeypatch):
    _add_managed(RK, "i3427/sample")
    from src.domains.mgmt.user import db as user_db
    from src.domains.insight import public as insight_public

    def _clear_fail(_rk):
        raise RuntimeError("clear identity failed")
    monkeypatch.setattr(user_db, "_clear_repo_path_b_identity", _clear_fail)
    with pytest.raises(RuntimeError):
        user_db.set_repo_bot_credential_encrypted(RK, "ghp_new")
    assert insight_public.repo_credential_value(RK, "bot") == ""


def test_create_task_github_user_source_401_not_bot_502(monkeypatch):
    """Spec-2：GitHub source=user 的 401 必须是 401（非 bot 502），且不跳 GitCode OAuth。"""
    monkeypatch.setattr("src.domains.runtime.vcs.human_token.user_token", lambda *a, **k: "")
    _add_managed(RK2, "i3427/sample2", host_user_id="u-9")
    monkeypatch.setattr(
        "src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id",
        lambda uid: {"id": str(uid), "username": "i3427-user"})
    monkeypatch.setattr(
        "src.domains.mgmt.public.stored_access_token_any",
        lambda uid, p: _encrypt("github-user-token"))
    _patch_gitcode_resolver_ok(monkeypatch)

    def _fake_find(api_token, owner, repo, title, provider="", **kwargs):
        assert api_token == "github-user-token"
        raise RuntimeError("GitHub API 查重 failed (401): bad credentials")

    monkeypatch.setattr("src.domains.runtime.issues_center._find_open_issue_by_title",
                        _fake_find)
    e = _run_create_task(RK2)
    assert e.status_code == 401, e.detail
    assert e.detail.get("provider") == "github"
    assert "GitHub" in e.detail.get("message", "")
    assert "GitCode" not in e.detail.get("message", "")



def test_resolve_rc_marked_expired_rejected_upstream(monkeypatch):
    _add_managed(RK, "i3427/sample")
    _upsert_rc(RK, _encrypt("expired-rc-token"))
    from src.domains.mgmt.public import set_repo_bot_token_status_any
    set_repo_bot_token_status_any(RK, "expired")
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    res = resolve_credential_detailed(RK)
    assert not res.ok and res.error_code == "TOKEN_REJECTED_UPSTREAM"
    assert "rc:marked_expired" in res.degraded


def test_resolve_global_marked_expired_rejected_upstream():
    _add_managed(RK, "i3427/sample")
    _set_global_bot("expired-global-token")
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) "
            "VALUES ('global_github_bot_token_status', 'expired')")
        db.commit()
    from src.domains.mgmt.user.db import _invalidate_global_bot_cache
    _invalidate_global_bot_cache()
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    res = resolve_credential_detailed(RK)
    assert not res.ok and res.error_code == "TOKEN_REJECTED_UPSTREAM"
    assert "global:marked_expired" in res.degraded


def test_resolve_global_platform_row_decrypt_failed(monkeypatch):
    _add_managed(RK, "i3427/sample")
    monkeypatch.setattr(
        "src.domains.mgmt.user.db._platform_bot_row",
        lambda provider: {"token_enc": "k1:Zm9v:YmFkY2lwaGVydGV4dA==",
                          "username": "", "token_status": "unknown",
                          "checked_at": ""})
    from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
    res = resolve_credential_detailed(RK)
    assert not res.ok and res.error_code == "TOKEN_DECRYPT_FAILED"
    assert "global:decrypt_failed" in res.degraded


def test_resolver_not_in_kernel_token_resolver():
    import src.kernel.token_resolver as _tr
    assert not hasattr(_tr, "resolve_credential_detailed")
