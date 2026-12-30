import json
import types
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import queue_starve as qs
from src.domains.runtime.engine import service as engine_service

REPO = "gitcode:u8313/repoA"
TAG = "vod"
CRED_ID = 983131
RT_ID = 983131


def _iso(seconds_ago: float = 5) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        for uid in _CLEAN_UIDS:
            c.execute("DELETE FROM user_credentials WHERE user_id=?", (uid,))
            c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (uid,))
            c.execute("DELETE FROM unified_user_mapping WHERE user_id=?", (uid,))
            c.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
        c.execute("DELETE FROM grape_t_user_attribution_pending "
                  "WHERE platform_login LIKE 'u8313%'")
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id=?", (RT_ID,))
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (RT_ID,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (CRED_ID,))
        db.commit()


_CLEAN_UIDS: list[str] = []


def _mk_user(username: str, status: int = 1) -> str:
    uid = str(uuid.uuid4())
    _CLEAN_UIDS.append(uid)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_accounts (id, username, email, password_hash, status) "
            "VALUES (?,?,?,?,?)",
            (uid, username, f"{username}@t.local", "x-test-only", status))
        db.commit()
    return uid


def _put_pat(uid: str, login: str, *, provider: str = "gitcode",
             token: str = "tok-8313", canonical: bool = True, legacy: bool = True):
    from src.domains.mgmt.auth.credential_crypto import encrypt
    raw = encrypt(json.dumps({"token": token, "login": login}))
    with db_lock:
        c = db.cursor()
        if canonical:
            c.execute(
                "INSERT OR REPLACE INTO user_credentials "
                "(id, user_id, provider, kind, config_json, updated_at) "
                "VALUES (?,?,?,?,?,datetime('now'))",
                (str(uuid.uuid4()), uid, provider, "pat", raw))
        if legacy:
            c.execute(
                "INSERT OR REPLACE INTO user_credentials "
                "(id, user_id, provider, kind, config_json, updated_at) "
                "VALUES (?,?,?,?,?,datetime('now'))",
                (str(uuid.uuid4()), uid, f"{provider}_pat", "", raw))
        db.commit()


def _mk_user_scope_engine(uid: str, username: str):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO runtime_credentials "
            "(id, token_hash, name, device_name, scope, owner_id, owner_name, status) "
            "VALUES (?,?,?,?,?,?,?,'active')",
            (CRED_ID, f"h{CRED_ID}", f"c-{CRED_ID}", f"dev-{CRED_ID}",
             "user", uid, username))
        c.execute(
            "INSERT OR REPLACE INTO agent_runtimes "
            "(id, name, display_name, credential_id, status, healthy, installed, "
            "probe_status, last_seen_at, scope, owner_id) "
            "VALUES (?,?,?,?,'online',1,1,'ok',?,'global','')",
            (RT_ID, f"eng-{RT_ID}", f"eng-{RT_ID}", CRED_ID, _iso()))
        c.execute(
            "INSERT OR REPLACE INTO engine_capabilities (runtime_id, tag, enabled) "
            "VALUES (?,?,1)", (RT_ID, TAG))
        db.commit()


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    from src.domains.runtime.issues_center import clear_attribution_cache
    _CLEAN_UIDS.clear()
    _clean()
    clear_attribution_cache()
    monkeypatch.setattr("src.domains.platform.public.on_pat_saved", lambda *a, **k: None)
    yield
    clear_attribution_cache()
    _clean()
    _CLEAN_UIDS.clear()


def test_pat_connection_saved_from_repos_route_resolves_task_owner_and_user_scope(monkeypatch):
    from src.domains.mgmt.routes import repos as repos_mod
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode
    from src.domains.runtime.engine.engine_select import _repo_user_id

    username = "u8313_pat_owner"
    login = "u8313_pat_owner_login"
    uid = _mk_user(username)
    _mk_user_scope_engine(uid, username)

    class _Provider:
        def verify_token(self, token):
            assert token == "tok-8313"
            return {"id": "8313-ext", "username": login}

    monkeypatch.setattr(repos_mod, "_provider_card_or_404", lambda p: None)
    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider",
                        lambda p: _Provider())
    monkeypatch.setattr(repos_mod, "log_audit", lambda *a, **k: None)
    monkeypatch.setattr(repos_mod.user_db, "invalidate_user_repos",
                        lambda uid: None)

    out = repos_mod.set_repo_connection(
        "gitcode", types.SimpleNamespace(token="tok-8313", login=""), user={"id": uid})
    assert out["configured"] is True and out["login"] == login

    assert _repo_user_id(REPO, issue_creator=login) == uid
    assert _repo_user_id(REPO, issue_creator=login.upper()) == uid
    assert _get_user_id_by_gitcode(login, repo_key=REPO) == uid

    with db_lock:
        c = db.cursor()
        probe = qs.probe_claim_candidates(
            c, pool_tag=TAG, repo_key=REPO, user_id=uid, engine_ids=[RT_ID])
        assert probe.reason_code == ""
        assert probe.scope_engines == 1
        assert engine_service._engine_scope_ok(
            c, RT_ID, repo_key=REPO, task_user_id=uid, broadcast=False) is True


def test_pat_legacy_row_unbind_rebind_and_provider_isolation(monkeypatch):
    from src.domains.mgmt.routes import repos as repos_mod
    from src.domains.mgmt.public import resolve_user_id_by_pat_login
    from src.domains.runtime.engine.engine_select import _repo_user_id

    username = "u8313_legacy"
    old_login = "u8313_legacy_old"
    new_login = "u8313_legacy_new"
    uid = _mk_user(username)
    _put_pat(uid, old_login, canonical=False, legacy=True)

    assert resolve_user_id_by_pat_login("gitcode", old_login) == uid
    assert _repo_user_id(REPO, issue_creator=old_login) == uid
    assert resolve_user_id_by_pat_login("github", old_login) == 0

    monkeypatch.setattr(repos_mod, "_provider_card_or_404", lambda p: None)
    monkeypatch.setattr(repos_mod, "log_audit", lambda *a, **k: None)
    monkeypatch.setattr(repos_mod.user_db, "invalidate_user_repos",
                        lambda uid: None)

    class _ProviderNew:
        def verify_token(self, token):
            return {"id": "8313-ext-2", "username": new_login}

    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider",
                        lambda p: _ProviderNew())
    repos_mod.delete_repo_connection("gitcode", user={"id": uid})
    assert resolve_user_id_by_pat_login("gitcode", old_login) == 0
    assert _repo_user_id(REPO, issue_creator=old_login) == 0

    out = repos_mod.set_repo_connection(
        "gitcode", types.SimpleNamespace(token="tok-new", login=""), user={"id": uid})
    assert out["login"] == new_login
    assert resolve_user_id_by_pat_login("gitcode", old_login) == 0
    assert resolve_user_id_by_pat_login("gitcode", new_login) == uid
    assert _repo_user_id(REPO, issue_creator=new_login) == uid


def test_shared_pat_login_is_ambiguous_and_fails_closed():
    from src.domains.mgmt.public import resolve_user_id_by_pat_login
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode
    from src.domains.runtime.engine.engine_select import _repo_user_id

    login = "u8313_shared_login"
    uid_a = _mk_user("u8313_shared_a")
    uid_b = _mk_user("u8313_shared_b")
    _put_pat(uid_a, login, token="tok-a")
    _put_pat(uid_b, login, token="tok-b")
    _mk_user_scope_engine(uid_a, "u8313_shared_a")

    assert resolve_user_id_by_pat_login("gitcode", login) == 0
    assert _get_user_id_by_gitcode(login, repo_key=REPO) is None
    assert _repo_user_id(REPO, issue_creator=login) == 0

    with db_lock:
        c = db.cursor()
        probe = qs.probe_claim_candidates(
            c, pool_tag=TAG, repo_key=REPO, user_id=0, engine_ids=[RT_ID])
        assert probe.reason_code == qs.REASON_NO_SCOPE_COVERAGE