"""Issue #6677：托管人 PAT 失效感知（401/403 回流、两态呈现、成功自愈、绑定拒绝）。

覆盖验收里可确定性验证的部分：
- 401→expired / 403→denied；429/5xx 不改状态；
- 凭据级状态投影到仓库 host_status 与 push_credential_health；
- 任意一次成功使用清除失效状态（同凭据/同仓）；
- 过期/被撤销 PAT 在补绑入口被上游校验拒绝，不写 host_user_id；
- 到期登记字段为可选（不传仍保存），只作提示。
"""
import os
import sys

import pytest

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock  # noqa: E402

RK_HOST = "gitcode:c6677/hostpat"
RK_BOT = "gitcode:c6677/repobot"
_KEYS = (RK_HOST, RK_BOT)
_UID = "u-6677-host"


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()


@pytest.fixture(autouse=True)
def _clean():
    def _wipe():
        with db_lock:
            c = db.cursor()
            _ph = ",".join("?" * len(_KEYS))
            for sql in (
                f"DELETE FROM managed_repos WHERE repo_key IN ({_ph})",
                f"DELETE FROM grape_t_repo_credentials WHERE repo_key IN ({_ph})",
                "DELETE FROM user_credentials WHERE user_id=?",
            ):
                try:
                    if "user_credentials" in sql:
                        c.execute(sql, (_UID,))
                    else:
                        c.execute(sql, _KEYS)
                except Exception:
                    pass
            db.commit()

    _wipe()
    yield
    _wipe()


def _insert(repo_key, webhook_id=0, host_user_id="", webhook_secret="wh"):
    owner, name = repo_key.split(":", 1)[1].split("/", 1)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, host_user_id, webhook_secret) VALUES (?,?,?,?,?,?,?)",
            (repo_key, owner, name, f"{owner}/{name}", webhook_id, host_user_id, webhook_secret))
        db.commit()


def _seed_host_pat():
    from src.domains.mgmt.user.db import set_credential
    assert set_credential(_UID, "gitcode", {"token": "pat-6677"}, kind="pat")


def _seed_rc_bot(repo_key):
    from datetime import datetime
    from src.domains.insight import public as ins
    ins.upsert_repo_credential_value(repo_key, "bot", "enc-bot",
                                     datetime.now().strftime("%Y-%m-%d %H:%M:%S"))


def _health(repo_key):
    from src.domains.mgmt.user.credential_health import push_credential_health_for_repo
    return push_credential_health_for_repo(repo_key)


class TestStatusCodeMapping:
    def test_only_401_403_matter(self):
        from src.domains.mgmt.user.credential_health import health_from_http_status
        assert health_from_http_status(401) == "expired"
        assert health_from_http_status(403) == "denied"
        for s in (400, 404, 429, 500, 502, 503, None, ""):
            assert health_from_http_status(s) == ""


class TestHostPatReflow:
    def test_401_marks_expired_and_projects(self):
        from src.domains.mgmt.user.credential_health import record_repo_use_failure
        from src.domains.mgmt.user.db import get_host_status, get_credential
        _insert(RK_HOST, webhook_id=1, host_user_id=_UID)
        _seed_host_pat()
        out = record_repo_use_failure(RK_HOST, 401)
        assert out and out["push_credential_health"] == "expired"
        assert get_host_status(RK_HOST) == "credential_expired"
        cfg = get_credential(_UID, "gitcode", "pat") or {}
        assert cfg["token"] == "pat-6677"  # 状态不碰令牌本体

    def test_403_marks_denied(self):
        from src.domains.mgmt.user.credential_health import record_repo_use_failure
        from src.domains.mgmt.user.db import get_host_status
        _insert(RK_HOST, webhook_id=1, host_user_id=_UID)
        _seed_host_pat()
        out = record_repo_use_failure(RK_HOST, 403)
        assert out and out["push_credential_health"] == "denied"
        assert get_host_status(RK_HOST) == "credential_denied"

    def test_429_and_5xx_do_not_change_state(self):
        from src.domains.mgmt.user.credential_health import (
            record_repo_use_failure, push_credential_health_for_repo,
        )
        from src.domains.mgmt.user.db import get_host_status
        _insert(RK_HOST, webhook_id=1, host_user_id=_UID)
        _seed_host_pat()
        for status in (429, 500, 502, 503, 504):
            assert record_repo_use_failure(RK_HOST, status) is None
        assert get_host_status(RK_HOST) == ""
        assert push_credential_health_for_repo(RK_HOST)["push_credential_health"] in ("", "unknown")

    def test_success_self_heals(self):
        from src.domains.mgmt.user.credential_health import (
            record_repo_use_failure, record_repo_use_success,
        )
        from src.domains.mgmt.user.db import get_host_status
        _insert(RK_HOST, webhook_id=1, host_user_id=_UID)
        _seed_host_pat()
        record_repo_use_failure(RK_HOST, 401)
        assert get_host_status(RK_HOST) == "credential_expired"
        out = record_repo_use_success(RK_HOST)
        assert out and out["push_credential_health"] == "valid"
        assert get_host_status(RK_HOST) == ""

    def test_same_credential_other_repo_recovers(self):
        """同凭据名下其它仓同步恢复（凭据单一状态源 + 仓投影）。"""
        from src.domains.mgmt.user.credential_health import (
            record_repo_use_failure, record_repo_use_success,
        )
        from src.domains.mgmt.user.db import get_host_status
        rk2 = "gitcode:c6677/hostpat2"
        try:
            _insert(RK_HOST, webhook_id=1, host_user_id=_UID)
            _insert(rk2, webhook_id=1, host_user_id=_UID)
            _seed_host_pat()
            record_repo_use_failure(RK_HOST, 401)
            record_repo_use_failure(rk2, 401)
            assert get_host_status(RK_HOST) == "credential_expired"
            assert get_host_status(rk2) == "credential_expired"
            # 任一仓使用成功 → 凭据恢复；另一仓的失效投影同步清除
            record_repo_use_success(RK_HOST)
            assert get_host_status(RK_HOST) == ""
            assert get_host_status(rk2) == ""
            assert _health(rk2)["push_credential_health"] == "valid"
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk2,))
                db.commit()


class TestRepoBotReflow:
    def test_401_marks_repo_bot_status(self):
        from src.domains.mgmt.user.credential_health import record_repo_use_failure
        from src.domains.mgmt.public import repo_bot_token_status_any
        _insert(RK_BOT, webhook_id=1)
        _seed_rc_bot(RK_BOT)
        out = record_repo_use_failure(RK_BOT, 401)
        assert out and out["push_credential_health"] == "expired"
        assert repo_bot_token_status_any(RK_BOT) == "expired"

    @pytest.mark.parametrize("stored,expected", [
        ("invalid", "expired"), ("expired", "expired"),
        ("denied", "denied"), ("valid", "valid"),
    ])
    def test_legacy_and_new_vocab_agree(self, stored, expected):
        """既有 invalid 与新写 expired/denied 在两条读路径上结论一致。

        同一次失败落在 ``managed_repos.bot_token_status``：凭据健康投影与
        repo_bot_status 对外三态必须读出同一份答案（历史 invalid 不得读成 unknown，
        denied 不得被报成 ok）。
        """
        from src.domains.mgmt.public import set_repo_bot_token_status_any
        from src.domains.mgmt.repo_bot_status import public_status
        _insert(RK_BOT, webhook_id=1)
        _seed_rc_bot(RK_BOT)
        set_repo_bot_token_status_any(RK_BOT, stored)
        assert _health(RK_BOT)["push_credential_health"] == expected
        assert public_status(RK_BOT, True) == (
            "invalid" if stored in ("invalid", "expired", "denied") else "ok")

    def test_success_clears_legacy_invalid_memory(self):
        from src.domains.mgmt.public import (
            repo_bot_token_status_any, set_repo_bot_token_status_any,
        )
        from src.domains.mgmt.repo_bot_status import public_status
        from src.domains.mgmt.user.credential_health import record_repo_use_success
        _insert(RK_BOT, webhook_id=1)
        _seed_rc_bot(RK_BOT)
        set_repo_bot_token_status_any(RK_BOT, "invalid")
        record_repo_use_success(RK_BOT)
        # 路径 A 成功后只清失效记忆（无正向探测就不宣称 valid）：两条读路径都回到「无失效」。
        assert repo_bot_token_status_any(RK_BOT) == ""
        assert public_status(RK_BOT, True) == "ok"
        assert _health(RK_BOT)["push_credential_health"] == "unknown"


class TestExpiryHintOnly:
    def test_registered_future_date_is_hint_not_failure(self):
        from src.domains.mgmt.user.credential_health import push_credential_health_for_repo
        from src.domains.mgmt.user.db import set_credential
        from datetime import date, timedelta
        _insert(RK_HOST, webhook_id=1, host_user_id=_UID)
        soon = (date.today() + timedelta(days=3)).isoformat()
        assert set_credential(_UID, "gitcode",
                              {"token": "t", "expires_at": soon,
                               "expires_source": "manual"}, kind="pat")
        out = push_credential_health_for_repo(RK_HOST)
        assert out["push_credential_health"] == "expiring_soon"
        assert out["expires_at"] == soon

    def test_registered_past_date_does_not_claim_expired(self):
        from src.domains.mgmt.user.credential_health import push_credential_health_for_repo
        from src.domains.mgmt.user.db import set_credential, get_host_status
        _insert(RK_HOST, webhook_id=1, host_user_id=_UID)
        assert set_credential(_UID, "gitcode",
                              {"token": "t", "expires_at": "2000-01-01",
                               "expires_source": "manual"}, kind="pat")
        out = push_credential_health_for_repo(RK_HOST)
        assert out["push_credential_health"] == "unknown"
        assert get_host_status(RK_HOST) == ""


class TestBindRejectsInvalidPat:
    def _client(self, monkeypatch, user):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.api.deps import require_no_session_token
        from src.domains.mgmt.routes import repos as repos_mod
        monkeypatch.setattr(repos_mod, "_require_repo_bot_token_owner", lambda *a, **k: None)
        monkeypatch.setattr(repos_mod, "get_user_token_for",
                            lambda username, user_id="", provider="gitcode": "stale-pat")
        app.dependency_overrides[require_no_session_token] = lambda: user
        return TestClient(app), app

    def _verify_raises(self, monkeypatch, exc):
        import src.domains.mgmt.vcs as vcs_mod

        class _P:
            def verify_token(self, token):
                raise exc

        monkeypatch.setattr(vcs_mod, "create_provider", lambda p: _P())

    def test_expired_pat_is_rejected_without_binding(self, monkeypatch):
        from src.domains.mgmt.user.db import get_host_user_id, get_host_status
        _insert(RK_HOST, webhook_id=1)
        self._verify_raises(monkeypatch, RuntimeError("GET /user failed (401)"))
        client, app = self._client(
            monkeypatch, {"id": _UID, "username": "u6677", "role": "admin",
                          "auth_type": "api_key"})
        try:
            r = client.put(f"/api/repos/c6677/hostpat/host-user", json={})
            assert r.status_code == 400, r.text
            assert r.json()["detail"]["error_code"] == "CREDENTIAL_TOKEN_REJECTED_UPSTREAM"
            assert str(get_host_user_id(RK_HOST) or "") in ("", "0")
            assert get_host_status(RK_HOST) not in ("credential_expired", "credential_denied")
        finally:
            app.dependency_overrides.clear()

    def test_denied_pat_is_rejected_without_binding(self, monkeypatch):
        from src.domains.mgmt.user.db import get_host_user_id
        _insert(RK_HOST, webhook_id=1)
        self._verify_raises(monkeypatch, RuntimeError("GET /user failed (403)"))
        client, app = self._client(
            monkeypatch, {"id": _UID, "username": "u6677", "role": "admin",
                          "auth_type": "api_key"})
        try:
            r = client.put(f"/api/repos/c6677/hostpat/host-user", json={})
            assert r.status_code == 403, r.text
            assert r.json()["detail"]["error_code"] == "CREDENTIAL_PERMISSION_DENIED"
            assert str(get_host_user_id(RK_HOST) or "") in ("", "0")
        finally:
            app.dependency_overrides.clear()


class TestBindRestoresSibling:
    def test_bind_success_clears_sibling_credential_projection(self, monkeypatch):
        """补绑成功：同凭据名下兄弟仓的失效投影同步清除（Issue #6677 验收 #4）。"""
        from src.domains.mgmt.user.db import get_host_status, set_host_status
        import src.domains.mgmt.vcs as vcs_mod
        _client = TestBindRejectsInvalidPat()
        rk2 = "gitcode:c6677/hostpat2"
        try:
            _insert(RK_HOST, webhook_id=1, host_user_id=_UID)
            _insert(rk2, webhook_id=1, host_user_id=_UID)
            set_host_status(RK_HOST, "credential_expired")
            set_host_status(rk2, "credential_denied")

            class _P:
                def verify_token(self, token):
                    return True

            monkeypatch.setattr(vcs_mod, "create_provider", lambda p: _P())
            client, app = _client._client(
                monkeypatch, {"id": _UID, "username": "u6677", "role": "admin",
                              "auth_type": "api_key"})
            try:
                r = client.put("/api/repos/c6677/hostpat/host-user", json={})
                assert r.status_code == 200, r.text
                assert get_host_status(RK_HOST) == ""
                assert get_host_status(rk2) == ""
            finally:
                app.dependency_overrides.clear()
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk2,))
                db.commit()


def test_host_user_repo_hides_repo_level_bot_credential():
    """路径 B 守卫：host_user_id 非空的仓库即使有仓库级 bot 行也不被当作 bot 凭据。"""
    from src.domains.mgmt.user.db import add_managed_repo, repo_has_bot_credential
    rk = "gitcode:c6677/hostguard"
    try:
        assert add_managed_repo(rk, "c6677", "hostguard", webhook_id=1,
                                bot_gitcode_token="bot-6677", host_user_id=_UID)
        assert repo_has_bot_credential(rk) is False
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            db.commit()


class TestPatFieldRegistry:
    def test_expiry_fields_optional(self):
        from src.domains.mgmt.user.credential_registry import validate_fields
        ok, missing = validate_fields("gitcode_pat", {"token": "x"})
        assert ok and missing == ()
        ok2, _ = validate_fields("gitcode_pat", {
            "token": "x", "expires_at": "2026-12-31", "expires_source": "manual"})
        assert ok2