import pytest

from src.kernel.session_manager import db, db_lock


def _seed_account(uid: int, username: str):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO grape_accounts (id, username, email, status) "
            "VALUES (?, ?, ?, 1)", (uid, username, f"{username}@t.local"))
        db.commit()


def _seed_identity(uid: int, provider: str, ext_id: str, login: str):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO external_identities "
            "(grape_user_id, provider, external_id, external_login, status) "
            "VALUES (?, ?, ?, ?, 1)", (uid, provider, ext_id, login))
        db.commit()


def _seed_um(uid: int, col: str, login: str, open_id: str = ""):
    with db_lock:
        db.cursor().execute(
            f"INSERT OR REPLACE INTO unified_user_mapping (user_id, {col}, feishu_open_id) "
            f"VALUES (?, ?, ?)", (uid, login, open_id))
        db.commit()


def _cleanup(uids):
    with db_lock:
        c = db.cursor()
        for uid in uids:
            c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (uid,))
            c.execute("DELETE FROM unified_user_mapping WHERE user_id=?", (uid,))
            c.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
        c.execute("DELETE FROM issue WHERE repo_key LIKE 'd34test/%'")
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _cleanup((701, 702, 703))
    with db_lock:
        db.cursor().execute("DELETE FROM issue WHERE repo_key LIKE 'd34test/%'")
        db.commit()
    yield
    _cleanup((701, 702, 703))


def _issue_row(repo_key: str, num: str):
    with db_lock:
        row = db.cursor().execute(
            "SELECT user_id, assignee FROM issue WHERE repo_key=? AND issue_number=?",
            (repo_key, num)).fetchone()
    return row



def test_s54_issue_row_insert_identity_first():
    from src.api.session_store import _sync_issue_fields
    _seed_account(701, "alice_reg")
    _seed_identity(701, "gitcode", "g-701", "alice_platform")
    _sync_issue_fields("d34test/web", "5", {"stage": "open"},
                       ensure_row=True, assignee="alice_platform")
    row = _issue_row("d34test/web", "5")
    assert row is not None
    assert str(row[0]) == "701"
    assert row[1] == "alice_platform"


def test_s54_issue_row_insert_um_fallback_unchanged():
    from src.api.session_store import _sync_issue_fields
    _seed_account(702, "bob_reg")
    _seed_um(702, "gitcode_user", "bob_platform")
    _sync_issue_fields("d34test/web", "6", {"stage": "open"},
                       ensure_row=True, assignee="bob_platform")
    row = _issue_row("d34test/web", "6")
    assert row is not None and str(row[0]) == "702"


def test_s54_issue_row_insert_no_source_zero():
    from src.api.session_store import _sync_issue_fields
    _sync_issue_fields("d34test/web", "7", {"stage": "open"},
                       ensure_row=True, assignee="nobody_here")
    row = _issue_row("d34test/web", "7")
    assert row is not None and str(row[0]) == "0"



def test_s54_feishu_open_id_identity_first():
    from src.domains.runtime.issues_center import _get_feishu_open_id
    _seed_account(703, "carol_reg")
    _seed_identity(703, "gitcode", "g-703", "carol_platform")
    _seed_um(703, "gitcode_user", "", open_id="ou-carol")
    got = _get_feishu_open_id("carol_platform", repo_key="gitcode:d34test/web")
    assert got == "ou-carol"


def test_s54_feishu_open_id_um_fallback_unchanged():
    from src.domains.runtime.issues_center import _get_feishu_open_id
    _seed_um(703, "gitcode_user", "dave_platform", open_id="ou-dave")
    got = _get_feishu_open_id("dave_platform", repo_key="gitcode:d34test/web")
    assert got == "ou-dave"


def test_s54_feishu_open_id_miss_empty():
    from src.domains.runtime.issues_center import _get_feishu_open_id
    assert _get_feishu_open_id("ghost_login", repo_key="gitcode:d34test/web") == ""
