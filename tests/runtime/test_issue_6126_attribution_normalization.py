import pytest

from src.kernel.session_manager import db, db_lock

UID = "61261"
UID_BOT = "61262"
LOGIN = "issue6126_user"
RAW_LOGIN = "  Issue6126_User  "
REPO = "gitcode:acme/attr6126"
REPO_NAME = "acme/attr6126"
BOT_REPO = "gitcode:acme/attr6126bot"
PLAIN_REPO = "gitcode:acme/attr6126plain"
GH_REPO = "github:acme/attr6126"
GCW_LOGIN = "gcw_6126host"


def _cleanup():
    with db_lock:
        c = db.cursor()
        for _uid in (UID, UID_BOT):
            c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (_uid,))
            c.execute("DELETE FROM grape_accounts WHERE id=?", (_uid,))
            c.execute("DELETE FROM unified_user_mapping WHERE user_id=?", (_uid,))
        for _repo_key, _name in ((REPO, REPO_NAME),
                                 (BOT_REPO, "acme/attr6126bot"),
                                 (PLAIN_REPO, "acme/attr6126plain")):
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (_repo_key,))
        c.execute("DELETE FROM grape_t_user_attribution_pending "
                  "WHERE platform_login IN (?, ?, 'gcw_no_such_6126')",
                  (LOGIN, GCW_LOGIN))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _cleanup()
    from src.domains.runtime.issues_center import clear_attribution_cache

    clear_attribution_cache()
    yield
    _cleanup()
    clear_attribution_cache()


def _seed_account(uid: str, username: str):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO grape_accounts (id, username, email, status) "
            "VALUES (?, ?, ?, 1)", (uid, username, f"{username}@t.local"))
        db.commit()


def _seed_identity(uid: str, provider: str, login: str):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO external_identities "
            "(grape_user_id, provider, external_id, external_login, status) "
            "VALUES (?, ?, ?, ?, 1)", (uid, provider, f"ext-{uid}", login))
        db.commit()


def _seed_repo_bot(repo_key: str, name: str, bot_login: str):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name, bot_username) "
            "VALUES (?, ?, ?, ?, ?)",
            (repo_key, name.split("/")[0], name.split("/")[1], name, bot_login))
        db.commit()


def _seed_um(uid: str, gitcode_user: str):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO unified_user_mapping (user_id, gitcode_user) "
            "VALUES (?, ?)", (uid, gitcode_user))
        db.commit()


def _pending_rows(login: str, provider: str):
    from src.domains.mgmt.public import list_attribution_pending

    return [r for r in list_attribution_pending(provider, 100)
            if r["platform_login"] == login and r["provider"] == provider]




def test_miss_is_explicit_unknown_not_silent_zero(caplog):
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    with caplog.at_level("WARNING"):
        assert _get_user_id_by_gitcode(RAW_LOGIN, repo_key=REPO) is None

    rows = _pending_rows(LOGIN, "gitcode")
    assert len(rows) == 1, rows
    assert rows[0]["repo_key"] == REPO
    assert rows[0]["miss_count"] == 1

    msg = " | ".join(r.message for r in caplog.records)
    assert "explicit unknown" in msg
    assert "unified_user_mapping" in msg
    assert LOGIN in msg
    assert "provider='gitcode'" in msg
    assert REPO in msg




def test_normalized_login_hits_identity_domain():
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    _seed_account(UID, "issue6126_reg")
    _seed_identity(UID, "gitcode", LOGIN)
    assert str(_get_user_id_by_gitcode(RAW_LOGIN, repo_key=REPO)) == UID


def test_normalized_login_hits_um_fallback():
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    _seed_account(UID, "issue6126_reg")
    _seed_um(UID, LOGIN)
    assert str(_get_user_id_by_gitcode(RAW_LOGIN, repo_key=REPO)) == UID


def test_provider_case_normalized_for_lookup():
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    _seed_account(UID, "issue6126_reg")
    _seed_identity(UID, "gitcode", LOGIN)
    assert str(_get_user_id_by_gitcode(LOGIN, repo_key="GitCode:acme/attr6126")) == UID




def test_tenant_isolation_by_provider():
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    _seed_account(UID, "issue6126_reg")
    _seed_identity(UID, "gitcode", LOGIN)
    assert _get_user_id_by_gitcode(LOGIN, repo_key=GH_REPO) is None
    assert _pending_rows(LOGIN, "github") and not _pending_rows(LOGIN, "gitcode")
    assert str(_get_user_id_by_gitcode(LOGIN, repo_key=REPO)) == UID




def test_query_failure_is_true_failure_not_unmapped(monkeypatch, caplog):
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    def _boom(*a, **kw):
        raise RuntimeError("db down")

    monkeypatch.setattr("src.domains.mgmt.public.resolve_user_id_by_platform_login", _boom)
    monkeypatch.setattr("src.domains.mgmt.public.mapping_user_id_preferring_account", _boom)
    monkeypatch.setattr("src.domains.mgmt.public.mapping_user_id_by_column", _boom)
    with caplog.at_level("WARNING"):
        assert _get_user_id_by_gitcode(RAW_LOGIN, repo_key=REPO) is None

    assert _pending_rows(LOGIN, "gitcode") == [], "真失败不得写待认领台账（那是未映射语义）"
    msg = " | ".join(r.message for r in caplog.records)
    assert "true failure" in msg
    assert "NOT recorded as unmapped" in msg
    assert LOGIN in msg and "provider='gitcode'" in msg and REPO in msg
    assert "explicit unknown" not in msg

    _seed_account(UID, "issue6126_reg")
    _seed_identity(UID, "gitcode", LOGIN)
    monkeypatch.setattr("src.domains.mgmt.public.resolve_user_id_by_platform_login",
                        lambda provider, login: UID if login == LOGIN else 0)
    assert str(_get_user_id_by_gitcode(RAW_LOGIN, repo_key=REPO)) == UID




def test_gcw_internal_account_resolves_to_host_principal():
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    _seed_account(UID, GCW_LOGIN)
    assert str(_get_user_id_by_gitcode(GCW_LOGIN, repo_key=REPO)) == UID
    assert _pending_rows(GCW_LOGIN, "gitcode") == []


def test_gcw_internal_account_without_host_account_is_explicit_unknown():
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    assert _get_user_id_by_gitcode("gcw_no_such_6126", repo_key=REPO) is None
    rows = _pending_rows("gcw_no_such_6126", "gitcode")
    assert len(rows) == 1 and rows[0]["repo_key"] == REPO




def test_miss_in_one_repo_does_not_suppress_bot_hit_in_another():
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    assert _get_user_id_by_gitcode(LOGIN, repo_key=REPO) is None
    assert [r["repo_key"] for r in _pending_rows(LOGIN, "gitcode")] == [REPO]

    _seed_account(UID_BOT, LOGIN)
    _seed_repo_bot(BOT_REPO, "acme/attr6126bot", LOGIN)
    assert str(_get_user_id_by_gitcode(LOGIN, repo_key=BOT_REPO)) == UID_BOT


def test_miss_is_recorded_per_repo_not_shared_across_repos():
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    assert _get_user_id_by_gitcode(LOGIN, repo_key=REPO) is None
    assert _get_user_id_by_gitcode(LOGIN, repo_key=PLAIN_REPO) is None

    assert {r["repo_key"] for r in _pending_rows(LOGIN, "gitcode")} == {REPO, PLAIN_REPO}
