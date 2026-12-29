import inspect
import os
import sys
from types import SimpleNamespace

import pytest

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()


@pytest.fixture(autouse=True)
def _clean():
    _keys = ("gitcode:i5472/rc", "github:i5472/rc", "gitcode:i5472/unregistered",
             "github:i5472/unregistered")
    with db_lock:
        c = db.cursor()
        for sql, params in (
            ("DELETE FROM managed_repos WHERE repo_key IN (?,?,?,?)", _keys),
            ("DELETE FROM grape_t_repo_host_failures WHERE repo_key IN (?,?,?,?)", _keys),
        ):
            try:
                c.execute(sql, params)
            except Exception:
                pass
        try:
            c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key IN (?,?,?,?)",
                      _keys)
        except Exception:
            pass
        db.commit()
    yield


def _seed_rc(repo_key, *rows):
    from src.domains.insight import public as _insight
    from datetime import datetime
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for cred_type, value in rows:
        _insight.upsert_repo_credential_value(repo_key, cred_type, value, now)


def _rc_exists(repo_key, cred_type="bot"):
    from src.domains.insight import public as _insight
    return bool(_insight.repo_credential_value(repo_key, cred_type))


def _upstream(code, msg="boom"):
    from src.domains.mgmt.user.repo_manager import UpstreamAPIError
    return UpstreamAPIError("GET", "https://example.invalid", code, msg)



def test_validate_github_permission_matrix(monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm
    monkeypatch.setattr(rm, "_dialect_of", lambda _p: "github_web")

    monkeypatch.setattr(rm, "_github_req",
                        lambda *_a, **_k: {"permissions": {"admin": True}})
    assert rm.validate_repo_bot_credential("github", "t", "o", "r", "bot")["state"] == "valid"

    monkeypatch.setattr(rm, "_github_req",
                        lambda *_a, **_k: {"permissions": {"pull": True}})
    assert rm.validate_repo_bot_credential("github", "t", "o", "r", "bot")["state"] == "invalid"
    assert rm.validate_repo_bot_credential(
        "github", "t", "o", "r", "bot")["reason"] == "insufficient_permission"

    for code in (401, 403, 404):
        monkeypatch.setattr(rm, "_github_req",
                            lambda *_a, _code=code, **_k: (_ for _ in ()).throw(_upstream(_code)))
        val = rm.validate_repo_bot_credential("github", "t", "o", "r", "bot")
        assert val["state"] == "invalid" and val["http_code"] == code

    monkeypatch.setattr(rm, "_github_req",
                        lambda *_a, **_k: (_ for _ in ()).throw(_upstream(500)))
    assert rm.validate_repo_bot_credential("github", "t", "o", "r", "bot")["state"] == "unknown"

    monkeypatch.setattr(rm, "_github_req",
                        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("network down")))
    assert rm.validate_repo_bot_credential("github", "t", "o", "r", "bot")["state"] == "unknown"



def test_validate_v5_permission_matrix(monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm
    import src.domains.runtime.public as rt_public
    monkeypatch.setattr(rm, "_dialect_of", lambda _p: "gitee_v5")
    monkeypatch.setattr(rt_public, "get_platform_card",
                        lambda _p: SimpleNamespace(api_base="https://example.invalid/api/v5"))

    monkeypatch.setattr(rm, "_req", lambda *_a, **_k: {"access_level": 40})
    assert rm.validate_repo_bot_credential("gitcode", "t", "o", "r", "bot")["state"] == "valid"

    monkeypatch.setattr(rm, "_req", lambda *_a, **_k: {"access_level": 30})
    val = rm.validate_repo_bot_credential("gitcode", "t", "o", "r", "bot")
    # Issue #8312：Agent 写门槛为 30（Maintainer 可写），管理门槛仍是 40。
    assert val["state"] == "valid"

    monkeypatch.setattr(rm, "_req", lambda *_a, **_k: {"access_level": 20})
    val = rm.validate_repo_bot_credential("gitcode", "t", "o", "r", "bot")
    assert val["state"] == "invalid" and val["reason"] == "insufficient_permission"

    for code in (401, 403, 404):
        monkeypatch.setattr(rm, "_req",
                            lambda *_a, _code=code, **_k: (_ for _ in ()).throw(_upstream(_code)))
        assert rm.validate_repo_bot_credential(
            "gitcode", "t", "o", "r", "bot")["state"] == "invalid"

    monkeypatch.setattr(rm, "_req",
                        lambda *_a, **_k: (_ for _ in ()).throw(_upstream(429)))
    assert rm.validate_repo_bot_credential("gitcode", "t", "o", "r", "bot")["state"] == "unknown"



def test_validate_gitlab_propagates_invalid_and_unknown(monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm
    import src.domains.mgmt.vcs as vcs
    monkeypatch.setattr(rm, "_dialect_of", lambda _p: "gitlab_v4")

    class _Prov:
        def __init__(self, code=0, perm=None):
            self._code = code
            self._perm = perm

        def get_collaborator_permission(self, *_a, **_k):
            if self._code:
                raise _upstream(self._code)
            return self._perm

    monkeypatch.setattr(vcs, "create_provider", lambda _p: _Prov(404))
    val = rm.validate_repo_bot_credential("gitlab", "t", "o", "r", "bot")
    assert val["state"] == "invalid" and val["http_code"] == 404

    monkeypatch.setattr(vcs, "create_provider", lambda _p: _Prov(500))
    assert rm.validate_repo_bot_credential("gitlab", "t", "o", "r", "bot")["state"] == "unknown"

    monkeypatch.setattr(vcs, "create_provider",
                        lambda _p: _Prov(perm={"access_level": 0, "permission": ""}))
    val = rm.validate_repo_bot_credential("gitlab", "t", "o", "r", "bot")
    assert val["state"] == "invalid" and val["reason"] == "insufficient_permission"


def test_gitlab_provider_permission_propagates_401(monkeypatch):
    from src.domains.mgmt.vcs.gitlab import GitLabProvider
    p = GitLabProvider.__new__(GitLabProvider)
    p._card = SimpleNamespace(api_base="https://example.invalid/api/v4", provider="gitlab")

    def _boom(method, path, token, data=None, form=False):
        raise RuntimeError(f"gitlab API {method} {path} failed (401): unauthorized")

    monkeypatch.setattr(GitLabProvider, "_http", _boom)
    with pytest.raises(RuntimeError):
        p.get_collaborator_permission("t", "o", "r", "bot")


def test_gitlab_provider_normalizes_non_member_404(monkeypatch):
    from src.domains.mgmt.vcs.gitlab import GitLabProvider
    p = GitLabProvider.__new__(GitLabProvider)
    p._card = SimpleNamespace(api_base="https://example.invalid/api/v4", provider="gitlab")

    def _http(method, path, token, data=None, form=False):
        if path.startswith("/users?"):
            return [{"id": 7, "username": "bot"}]
        raise RuntimeError(f"gitlab API {method} {path} failed (404): not found")

    monkeypatch.setattr(p, "_http", _http)
    assert p.get_collaborator_permission("t", "o", "r", "bot") == {
        "access_level": 0, "permission": ""}


def test_gitlab_precheck_non_member_404_maps_to_403(monkeypatch):
    from fastapi import HTTPException
    import src.domains.mgmt.vcs as vcs
    from src.domains.mgmt.vcs.gitlab import GitLabProvider
    from src.domains.mgmt.routes.repos import _gitlab_host_precheck

    p = GitLabProvider.__new__(GitLabProvider)
    p._card = SimpleNamespace(api_base="https://example.invalid/api/v4", provider="gitlab")

    def _http(method, path, token, data=None, form=False):
        if path == "/user":
            return {"id": 1, "username": "someone"}
        if path.startswith("/users?"):
            return [{"id": 7, "username": "someone"}]
        raise RuntimeError(f"gitlab API {method} {path} failed (404): not found")

    monkeypatch.setattr(p, "_http", _http)
    monkeypatch.setattr(vcs, "create_provider", lambda _p: p)
    with pytest.raises(HTTPException) as ei:
        _gitlab_host_precheck("gitlab", "account-a", "private-repo", "tok")
    assert ei.value.status_code == 403
    assert ei.value.detail.get("error_code") == "PERMISSION_DENIED"



def test_invalidate_removes_rc_and_clears_legacy_state():
    from src.domains.mgmt.user.db import add_managed_repo, get_host_status
    from src.domains.mgmt.user.repo_manager import invalidate_repo_bot_credentials

    rk = "gitcode:i5472/rc"
    add_managed_repo(rk, "i5472", "rc", webhook_id=1,
                     bot_gitcode_token="legacy-bot", bot_username="old-bot")
    _seed_rc(rk, ("bot", "enc-bot"), ("webhook", "enc-wh"))
    invalidate_repo_bot_credentials(rk, "gitcode", reason="credential_rejected", token="")

    assert _rc_exists(rk, "bot") is False
    assert _rc_exists(rk, "webhook") is False
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT bot_gitcode_token, gitcode_webhook_token, webhook_secret, "
                        "bot_token_status FROM managed_repos WHERE repo_key=?", (rk,)).fetchone()
    assert row[0] == "" and row[1] == "" and row[2] == ""
    assert get_host_status(rk) == ""



def test_cascade_cleanup_removes_repo_credentials():
    from src.kernel.repo_cleanup import cascade_cleanup_repo_data
    rk = "gitcode:i5472/rc"
    _seed_rc(rk, ("bot", "enc-bot"), ("webhook", "enc-wh"))
    assert _rc_exists(rk, "bot") is True
    stats = cascade_cleanup_repo_data(rk, "i5472", "rc", trigger="test")
    assert stats["by_table"].get("grape_t_repo_credentials", 0) >= 1
    assert _rc_exists(rk, "bot") is False
    assert _rc_exists(rk, "webhook") is False



def test_unregistered_host_failure_persists_without_managed_row():
    from src.domains.mgmt.user.db import (get_host_failure, managed_repo_exists,
                                          upsert_host_status)
    rk = "github:i5472/unregistered"
    assert managed_repo_exists(rk) is False
    upsert_host_status(rk, "failed", "resolve_token", "TOKEN_MISSING")
    assert managed_repo_exists(rk) is False
    with db_lock:
        row = db.cursor().execute(
            "SELECT 1 FROM managed_repos WHERE repo_key=?", (rk,)).fetchone()
    assert row is None
    rec = get_host_failure(rk)
    assert rec and rec["step"] == "resolve_token" and rec["status"] == "failed"
    upsert_host_status(rk, "", "", "")
    assert get_host_failure(rk) is None



def test_host_and_repair_reuse_credential_validation():
    from src.domains.mgmt.routes import repos as repos_mod
    host_src = inspect.getsource(repos_mod.host_repo)
    repair_src = inspect.getsource(repos_mod.repair_host)
    helper_src = inspect.getsource(repos_mod._validate_and_maybe_invalidate_rc)
    assert host_src.count("_validate_and_maybe_invalidate_rc") >= 2
    assert '_vcs_source == "rc":\n            _bot_usable = True' not in host_src
    assert "_validate_and_maybe_invalidate_rc" in repair_src
    assert "validate_repo_bot_credential" in helper_src
    assert "invalidate_repo_bot_credentials" in helper_src
    rc_idx = host_src.index('if _vcs_source == "rc":')
    assert rc_idx < host_src.index("_use_path_b = resolve_use_path_b")
    assert rc_idx < host_src.index("webhook_token = _path_b_owner_token()")


def test_public_cred_types_uses_domain_root_not_private_import():
    import inspect
    import src.domains.mgmt.public as pub
    from src.domains.mgmt import REPO_CRED_TYPES_ALL

    src = inspect.getsource(pub._mgmt_purge_cred_types)
    assert "_REPO_CRED_TYPES_ALL" not in src
    assert pub._mgmt_purge_cred_types() == REPO_CRED_TYPES_ALL


def test_unknown_state_never_invalidates(monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm
    from src.domains.mgmt.routes.repos import _validate_and_maybe_invalidate_rc

    calls = []
    monkeypatch.setattr(rm, "invalidate_repo_bot_credentials",
                        lambda *a, **k: calls.append((a, k)))

    monkeypatch.setattr(rm, "validate_repo_bot_credential",
                        lambda *a, **k: {"usable": False, "state": "unknown",
                                         "reason": "upstream_unavailable", "http_code": 500})
    val = _validate_and_maybe_invalidate_rc(
        "gitcode", "t", "o", "r", "bot", "gitcode:i5472/rc", "test")
    assert val["state"] == "unknown"
    assert calls == []

    monkeypatch.setattr(rm, "validate_repo_bot_credential",
                        lambda *a, **k: {"usable": False, "state": "invalid",
                                         "reason": "credential_rejected", "http_code": 401})
    val = _validate_and_maybe_invalidate_rc(
        "gitcode", "t", "o", "r", "bot", "gitcode:i5472/rc", "test")
    assert val["state"] == "invalid"
    assert len(calls) == 1
    assert calls[0][1].get("revoke_token") is False


def test_stale_credential_script_defaults_to_dry_run():
    import importlib.util
    path = os.path.join(os.path.dirname(__file__), "..", "..",
                        "scripts", "repair_stale_repo_credentials.py")
    spec = importlib.util.spec_from_file_location("repair_stale_creds_5472", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    args = mod._parser().parse_args([])
    assert args.execute is False
    assert args.limit == 0



def test_stale_repair_preserves_webhook_and_skips_revoke(monkeypatch):
    from src.domains.mgmt.user.db import add_managed_repo, get_webhook_secret
    import src.domains.mgmt.user.repo_manager as rm

    rk = "gitcode:i5472/rc"
    add_managed_repo(rk, "i5472", "rc", webhook_id=1, bot_username="old-bot",
                     webhook_secret="wh-secret")
    with db_lock:
        db.cursor().execute(
            "UPDATE managed_repos SET gitcode_webhook_token='wh-tok', "
            "bot_gitcode_token='legacy-bot' WHERE repo_key=?", (rk,))
        db.commit()
    _seed_rc(rk, ("bot", "enc-bot"), ("webhook", "enc-wh"),
             ("workflows_write", "enc-wf"))
    revoked = []
    monkeypatch.setattr(rm, "revoke_bot_token_best_effort",
                        lambda *a, **k: revoked.append(a) or True)

    rm.invalidate_stale_bot_credential(rk, "gitcode",
                                       reason="credential_rejected", token="tok")

    assert _rc_exists(rk, "bot") is False
    assert _rc_exists(rk, "webhook") is True
    assert _rc_exists(rk, "workflows_write") is True
    assert revoked == []
    with db_lock:
        row = db.cursor().execute(
            "SELECT bot_gitcode_token, gitcode_webhook_token, webhook_secret "
            "FROM managed_repos WHERE repo_key=?", (rk,)).fetchone()
    assert row[0] == ""
    assert row[1] == "wh-tok"
    assert get_webhook_secret(rk) == "wh-secret"


def test_stale_credential_script_uses_bot_only_repair():
    import importlib.util
    path = os.path.join(os.path.dirname(__file__), "..", "..",
                        "scripts", "repair_stale_repo_credentials.py")
    spec = importlib.util.spec_from_file_location("repair_stale_creds_5472_guard", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    assert "invalidate_stale_bot_credential" in src
    assert "invalidate_repo_bot_credentials(" not in src


def test_delete_repo_credential_invalidates_resolve_cache(monkeypatch):
    from src.domains.insight import public as ins

    rk = "gitcode:i5472/rc"
    _seed_rc(rk, ("bot", "enc-bot"))
    calls = []
    monkeypatch.setattr(ins, "_invalidate_token_resolve_cache",
                        lambda key: calls.append(key))
    assert ins.delete_repo_credential_value(rk, "bot") == 1
    assert calls == [rk]


def test_host_failure_probes_cross_platform_when_provider_omitted():
    from src.domains.mgmt.routes.repos import get_repo_host_failure
    from src.domains.mgmt.user.db import upsert_host_status

    upsert_host_status("github:i5472/unregistered", "failed", "resolve_token",
                       "TOKEN_MISSING")
    out = get_repo_host_failure("i5472", "unregistered", provider="", user={})
    assert out["repo_key"] == "github:i5472/unregistered"
    assert out["host_step"] == "resolve_token"
    assert out["host_status"] == "failed"


def test_unregistered_repo_host_failure_and_deploy_url_keep_public_payload():
    from src.domains.mgmt.routes.repos import get_deploy_url, get_repo_host_failure
    from src.domains.mgmt.user.db import upsert_host_status

    user = {"id": "i5472-user", "username": "i5472_user", "auth_type": "jwt"}
    rk = "gitcode:i5472/unregistered"

    out = get_repo_host_failure("i5472", "unregistered", provider="gitcode", user=user)
    assert out == {"repo_key": rk, "registered": False, "host_status": "",
                   "host_step": "", "host_error": "", "updated_at": ""}

    upsert_host_status(rk, "failed", "resolve_token", "TOKEN_MISSING")
    out = get_repo_host_failure("i5472", "unregistered", provider="gitcode", user=user)
    assert out["repo_key"] == rk
    assert out["registered"] is False
    assert out["host_status"] == "failed"
    assert out["host_step"] == "resolve_token"
    assert out["host_error"] == "TOKEN_MISSING"

    assert get_deploy_url("i5472", "unregistered", user=user) == {"deploy_url": ""}


def test_hosted_repo_cross_user_still_forbidden_for_diagnostics():
    from fastapi import HTTPException
    from src.domains.mgmt.routes.repos import get_deploy_url, get_repo_host_failure
    from src.domains.mgmt.user.db import upsert_host_status

    rk = "gitcode:i5472/rc"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, "
            "full_name, deploy_url) VALUES (?,?,?,?,?)",
            (rk, "i5472", "rc", "i5472/rc", "https://example.invalid/deploy"))
        db.commit()
    upsert_host_status(rk, "failed", "resolve_token", "TOKEN_MISSING")
    other = {"id": "i5472-other", "username": "i5472_other", "auth_type": "jwt"}

    with pytest.raises(HTTPException) as exc:
        get_repo_host_failure("i5472", "rc", provider="gitcode", user=other)
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        get_deploy_url("i5472", "rc", user=other)
    assert exc.value.status_code == 403
