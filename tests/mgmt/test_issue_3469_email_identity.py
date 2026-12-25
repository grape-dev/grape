import pytest

from src.domains.mgmt.auth.grape_account_db import (
    clear_placeholder_email,
    create_grape_account,
    create_grape_account_oauth,
    get_grape_account_by_id,
    is_email_registered,
    update_email,
)
from src.kernel.session_manager import db, db_lock

TAG = "i3469_mail"
PROVIDER = "gitcode"


def _cleanup():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM external_identities WHERE external_id LIKE ?", (TAG + "%",))
        c.execute("DELETE FROM grape_accounts WHERE username LIKE ?", (TAG + "%",))
        c.execute("DELETE FROM grape_accounts WHERE email LIKE ?", (TAG + "%",))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _cleanup()
    yield
    _cleanup()


def _raw_row(user_id):
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT email, email_source, email_is_placeholder, email_verified, updated_at "
            "FROM grape_accounts WHERE id=?",
            (user_id,),
        )
        row = c.fetchone()
    assert row is not None, f"账号不存在: {user_id}"
    return row


def _oauth_placeholder(username):
    created = create_grape_account_oauth(username, email="", provider=PROVIDER)
    assert isinstance(created, dict), created
    uid = created["id"]
    row = _raw_row(uid)
    assert row and row[0] is None and row[2] == 1 and row[1] == PROVIDER
    return uid


class TestUpdateEmailSyncsIdentityColumns:

    def test_real_email_sets_source_placeholder_verified(self):
        uid = _oauth_placeholder(TAG + "_oauth_a")

        assert update_email(uid, "Real.User@Example.com") is True

        row = _raw_row(uid)
        assert row[0] == "real.user@example.com"
        assert row[1] == "user"
        assert row[2] == 0
        assert row[3] == 1
        assert row[4]

        acct = get_grape_account_by_id(uid)
        assert acct["email"] == "real.user@example.com"
        assert acct["email_source"] == "user"
        assert acct["email_is_placeholder"] == 0
        assert acct["email_verified"] == 1

    def test_empty_email_resets_to_placeholder_state(self):
        uid = _oauth_placeholder(TAG + "_oauth_b")
        assert update_email(uid, "tmp.user@example.com") is True

        assert update_email(uid, "") is True

        row = _raw_row(uid)
        assert row[0] is None
        assert row[1] is None
        assert row[2] == 1
        assert row[3] == 0

        acct = get_grape_account_by_id(uid)
        assert acct["email"] == ""
        assert acct["email_is_placeholder"] == 1
        assert acct["email_verified"] == 0


class TestUnbindKeepsUserRealEmail:

    def test_clear_placeholder_email_keeps_real_email(self):
        uid = _oauth_placeholder(TAG + "_oauth_c")
        assert update_email(uid, "keep.me@example.com") is True

        assert clear_placeholder_email(uid, PROVIDER) is True

        row = _raw_row(uid)
        assert row[0] == "keep.me@example.com"
        assert row[1] == "user"
        assert row[2] == 0

        acct = get_grape_account_by_id(uid)
        assert acct["email"] == "keep.me@example.com"

    def test_clear_requires_both_placeholder_and_provider_source(self):
        uid = _oauth_placeholder(TAG + "_oauth_d")
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_accounts SET email=?, email_is_placeholder=1, "
                "email_source=? WHERE id=?",
                (TAG + ".p@example.com", "github", uid),
            )
            db.commit()

        assert clear_placeholder_email(uid, PROVIDER) is True

        row = _raw_row(uid)
        assert row[0] == TAG + ".p@example.com"
        assert row[1] == "github"


class TestIsEmailRegisteredAlignment:

    def test_placeholder_row_holding_real_email_is_visible(self):
        uid = _oauth_placeholder(TAG + "_oauth_e")
        email = TAG + ".hidden@example.com"
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_accounts SET email=?, email_is_placeholder=1 WHERE id=?",
                (email, uid),
            )
            db.commit()

        assert is_email_registered(email) is True

    def test_private_email_form_still_excluded(self):
        assert is_email_registered("someone@noreply.gitcode.com") is False
        assert is_email_registered("未公开邮箱") is False

    def test_empty_string_not_counted(self):
        uid = _oauth_placeholder(TAG + "_oauth_f")
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_accounts SET email='' WHERE id=?", (uid,))
            db.commit()

        assert is_email_registered("") is False


class TestDuplicateBindingConflict:

    def test_second_account_gets_conflict(self):
        uid1 = _oauth_placeholder(TAG + "_oauth_g1")
        uid2 = _oauth_placeholder(TAG + "_oauth_g2")
        email = TAG + ".dup@example.com"

        assert update_email(uid1, email) is True
        assert update_email(uid2, email) == "conflict"

        assert _raw_row(uid2)[0] is None
        assert _raw_row(uid1)[0] == email

    def test_register_path_precheck_and_create_agree(self):
        email = TAG + ".precheck@example.com"
        first = create_grape_account(TAG + "_reg_a", email, "Pw#12345678")
        assert isinstance(first, dict), first
        assert is_email_registered(email) is True
        assert create_grape_account(TAG + "_reg_b", email, "Pw#12345678") == "email_conflict"


def test_clear_placeholder_email_zeroes_verified():
    uid = _oauth_placeholder(TAG + "_oauth_clear")
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE grape_accounts SET email=?, email_source=?, email_is_placeholder=1, "
            "email_verified=1 WHERE id=?",
            ("1+u@noreply." + PROVIDER + ".com", PROVIDER, uid))
        db.commit()

    assert clear_placeholder_email(uid, PROVIDER) is True

    row = _raw_row(uid)
    assert row[0] is None
    assert row[2] == 1
    assert int(row[3] or 0) == 0
