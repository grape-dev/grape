import json
import sqlite3

from tests._account_mirror_support import (
    configure_crypto as _configure_crypto,
    disable_crypto as _disable_crypto,
)

LEDGER_TABLE = "grape_t_account_mirror_ledger"


def _target_db(monkeypatch, domain="runtime", *, with_password_hash=False,
               with_ledger=True):
    from src.domains.contracts.account_mirror_schema import (
        account_table_ddl,
        ledger_table_ddl,
    )
    from src.kernel.account_mirror_fields import LEDGER_TABLE, MIRROR_TABLES

    table = MIRROR_TABLES[domain]
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(account_table_ddl(table))
    if with_password_hash:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN password_hash TEXT")
    if with_ledger:
        conn.execute(ledger_table_ddl(LEDGER_TABLE))
    return conn, table


def _core(domain="runtime"):
    from src.domains.contracts.account_mirror_core import AccountMirrorCore
    from src.kernel.account_mirror_fields import LEDGER_TABLE, MIRROR_TABLES

    return AccountMirrorCore(
        domain=domain,
        account_table=MIRROR_TABLES[domain],
        ledger_table=LEDGER_TABLE,
    )


def test_apply_encrypts_email_ledger_and_never_mirrors_password_hash(monkeypatch):
    crypto = _configure_crypto(monkeypatch)
    core = _core()
    tgt, table = _target_db(monkeypatch, with_password_hash=True)
    tgt.execute(
        f"INSERT INTO {table} (id, username, email, password_hash, status, "
        "token_version, nickname) VALUES "
        "('overlap','local_user','local@example.com','local-hash',1,7,'local-nick')"
    )
    columns = [
        "id", "username", "email", "password_hash", "status", "token_version",
        "nickname",
    ]
    rows = [
        ("overlap", "src_user", "alice@example.com", "hash-plaintext", 1, 0, "src-nick"),
        ("only-src", "bob", "bob@example.com", "hash-bob", 1, 0, "bob-nick"),
    ]
    out = core.mirror_from_source(columns, rows, tgt)
    assert out["status"] == "ok"
    assert out["inserted"] == 1 and out["updated"] == 1
    stored_email, stored_pw, stored_user = tgt.execute(
        f"SELECT email, password_hash, username FROM {table} WHERE id='overlap'"
    ).fetchone()
    assert stored_email.startswith(crypto.MIRROR_ENC_PREFIX)
    assert "alice@example.com" not in stored_email
    assert stored_pw == "local-hash"
    assert stored_user == "src_user"
    new_email, new_pw = tgt.execute(
        f"SELECT email, password_hash FROM {table} WHERE id='only-src'"
    ).fetchone()
    assert new_email.startswith(crypto.MIRROR_ENC_PREFIX)
    assert "bob@example.com" not in new_email
    assert new_pw is None
    assert core.read_mirrored_account_email("overlap", stored_email) == (
        "alice@example.com"
    )
    assert core.read_mirrored_account_email("only-src", new_email) == (
        "bob@example.com"
    )
    ledger = tgt.execute(
        f"SELECT action, pre_image FROM {LEDGER_TABLE} WHERE id='overlap'"
    ).fetchone()
    assert ledger[0] == "update"
    assert "local@example.com" not in ledger[1]
    assert "local-hash" not in ledger[1]
    pre = json.loads(ledger[1])
    assert pre["email"].startswith(crypto.MIRROR_ENC_PREFIX)
    assert "password_hash" not in pre
    assert pre["username"] == "local_user"
    assert pre["token_version"] == 7
    inserted_ledger = tgt.execute(
        f"SELECT action, pre_image FROM {LEDGER_TABLE} WHERE id='only-src'"
    ).fetchone()
    assert inserted_ledger == ("insert", "")


def test_apply_is_idempotent_revert_is_reversible_and_dry_run_is_read_only(monkeypatch):
    crypto = _configure_crypto(monkeypatch)
    core = _core()
    tgt, table = _target_db(monkeypatch)
    tgt.execute(
        f"INSERT INTO {table} (id, username, email, status, token_version, nickname) "
        "VALUES ('overlap','local_user','local@example.com',1,7,'local-nick')"
    )
    columns = ["id", "username", "email", "status", "token_version", "nickname"]
    rows = [
        ("overlap", "src_user", "alice@example.com", 1, 0, "src-nick"),
        ("only-src", "bob", "bob@example.com", 1, 0, "bob-nick"),
    ]
    first = core.mirror_from_source(columns, rows, tgt)
    assert first["status"] == "ok"
    assert first["inserted"] == 1 and first["updated"] == 1
    first_email = tgt.execute(
        f"SELECT email FROM {table} WHERE id='overlap'"
    ).fetchone()[0]
    ledger_snapshot = tgt.execute(
        f"SELECT id, action, pre_image FROM {LEDGER_TABLE} ORDER BY id"
    ).fetchall()

    second = core.mirror_from_source(columns, rows, tgt)
    assert second["status"] == "ok"
    assert second["inserted"] == 0 and second["updated"] == 2
    assert tgt.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 2
    assert tgt.execute(f"SELECT COUNT(*) FROM {LEDGER_TABLE}").fetchone()[0] == 2
    assert tgt.execute(
        f"SELECT id, action, pre_image FROM {LEDGER_TABLE} ORDER BY id"
    ).fetchall() == ledger_snapshot
    second_email = tgt.execute(
        f"SELECT email FROM {table} WHERE id='overlap'"
    ).fetchone()[0]
    assert second_email != first_email
    assert second_email.startswith(crypto.MIRROR_ENC_PREFIX)
    assert core.read_mirrored_account_email("overlap", second_email) == (
        "alice@example.com"
    )

    status = core.mirror_status(["overlap", "only-src"], tgt)
    assert status == {
        "status": "ok",
        "source_rows": 2,
        "target_rows": 2,
        "missing": 0,
        "ledger_rows": 2,
        "pending_compensation": 0,
    }

    dry_revert = core.revert_mirrored_accounts(tgt, dry_run=True)
    assert dry_revert["status"] == "dry_run"
    assert dry_revert["reverted"] == 2
    assert dry_revert["restored"] == 1 and dry_revert["deleted"] == 1
    assert dry_revert["skipped"] == 0
    assert tgt.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 2
    assert tgt.execute(
        f"SELECT username FROM {table} WHERE id='overlap'"
    ).fetchone()[0] == "src_user"
    assert tgt.execute(
        f"SELECT COUNT(*) FROM {LEDGER_TABLE} WHERE COALESCE(reverted_at,'')!=''"
    ).fetchone()[0] == 0

    reverted = core.revert_mirrored_accounts(tgt)
    assert reverted["status"] == "ok"
    assert reverted["reverted"] == 2
    assert reverted["restored"] == 1 and reverted["deleted"] == 1
    assert reverted["skipped"] == 0
    restored = tgt.execute(
        f"SELECT username, email, token_version, nickname FROM {table} "
        "WHERE id='overlap'"
    ).fetchone()
    assert restored[0] == "local_user"
    assert restored[1].startswith(crypto.MIRROR_ENC_PREFIX)
    assert "local@example.com" not in restored[1]
    assert core.read_mirrored_account_email("overlap", restored[1]) == (
        "local@example.com"
    )
    assert restored[2] == 7 and restored[3] == "local-nick"
    assert tgt.execute(
        f"SELECT COUNT(*) FROM {table} WHERE id='only-src'"
    ).fetchone()[0] == 0
    ledger_after = tgt.execute(
        f"SELECT id, reverted_at, revert_status, revert_error FROM {LEDGER_TABLE} "
        "ORDER BY id"
    ).fetchall()
    assert all(row[1] for row in ledger_after)
    assert all(row[2] == "reverted" and row[3] == "" for row in ledger_after)

    again = core.revert_mirrored_accounts(tgt)
    assert again["status"] == "ok"
    assert again["reverted"] == 0 and again["skipped"] == 0
    after_status = core.mirror_status(["overlap", "only-src"], tgt)
    assert after_status["status"] == "degraded"
    assert after_status["missing"] == 1
    assert after_status["target_rows"] == 1
    assert after_status["pending_compensation"] == 0
    assert after_status["ledger_rows"] == 2


def test_apply_and_revert_fail_closed_when_encryption_key_missing(
        monkeypatch, tmp_path):
    _configure_crypto(monkeypatch)
    core = _core()
    tgt, table = _target_db(monkeypatch)
    tgt.execute(
        f"INSERT INTO {table} (id, username, email, status, token_version) "
        "VALUES ('overlap','local_user','local@example.com',1,7)"
    )
    columns = ["id", "username", "email", "status", "token_version"]
    rows = [
        ("overlap", "src_user", "alice@example.com", 1, 0),
        ("only-src", "bob", "bob@example.com", 1, 0),
    ]
    before = tgt.execute(
        f"SELECT username, email, status, token_version FROM {table} WHERE id='overlap'"
    ).fetchone()
    _disable_crypto(monkeypatch, tmp_path)
    out = core.mirror_from_source(columns, rows, tgt)
    assert out["status"] == "degraded"
    assert out["read"] == 2
    assert out["inserted"] == 0 and out["updated"] == 0
    assert out["skipped"] == 2 and out["failed"] == 2
    assert [err["reason"] for err in out.get("errors", [])] == [
        "encryption_unavailable",
        "encryption_unavailable",
    ]
    assert tgt.execute(
        f"SELECT username, email, status, token_version FROM {table} WHERE id='overlap'"
    ).fetchone() == before
    assert tgt.execute(
        f"SELECT COUNT(*) FROM {table} WHERE id='only-src'"
    ).fetchone()[0] == 0
    assert tgt.execute(f"SELECT COUNT(*) FROM {LEDGER_TABLE}").fetchone()[0] == 0

    _configure_crypto(monkeypatch)
    applied = core.mirror_from_source(columns, rows, tgt)
    assert applied["status"] == "ok"
    snapshot = tgt.execute(
        f"SELECT username, email, status, token_version FROM {table} WHERE id='overlap'"
    ).fetchone()
    _disable_crypto(monkeypatch, tmp_path)
    reverted = core.revert_mirrored_accounts(tgt)
    assert reverted["status"] == "degraded"
    assert reverted["restored"] == 0
    assert reverted["skipped"] == 1
    assert reverted["pending_compensation"] == 1
    assert tgt.execute(
        f"SELECT username, email, status, token_version FROM {table} WHERE id='overlap'"
    ).fetchone() == snapshot
    pending = tgt.execute(
        f"SELECT revert_status, revert_error FROM {LEDGER_TABLE} WHERE id='overlap'"
    ).fetchone()
    assert pending == ("pending_compensation", "encryption_unavailable")


def test_revert_reencrypts_decoded_email_even_with_mirror_prefix(monkeypatch):
    crypto = _configure_crypto(monkeypatch)
    from src.kernel import account_mirror_fields as fields

    core = _core()
    tgt, table = _target_db(monkeypatch)
    tgt.execute(
        f"INSERT INTO {table} (id, username, email, status) VALUES "
        "('u1','current_user','current@example.com',1)"
    )
    literal_email = "enc:mirror:v1:literal@example.com"
    pre_image = fields.encode_pre_image(
        "runtime", "u1", {"username": "old_user", "email": literal_email}
    )
    tgt.execute(
        f"INSERT INTO {LEDGER_TABLE} (id, action, pre_image, mirrored_at) "
        "VALUES ('u1','update',?,'2026-01-01 00:00:00')",
        (pre_image,),
    )
    out = core.revert_mirrored_accounts(tgt)
    assert out["status"] == "ok"
    assert out["restored"] == 1 and out["skipped"] == 0
    assert out["pending_compensation"] == 0
    stored_email, username = tgt.execute(
        f"SELECT email, username FROM {table} WHERE id='u1'"
    ).fetchone()
    assert username == "old_user"
    assert stored_email.startswith(crypto.MIRROR_ENC_PREFIX)
    assert stored_email != literal_email
    assert core.read_mirrored_account_email("u1", stored_email) == literal_email


def test_mirror_dry_run_is_read_only_and_needs_no_key_or_ledger(
        monkeypatch, tmp_path):
    _disable_crypto(monkeypatch, tmp_path)
    core = _core()
    tgt, table = _target_db(monkeypatch, with_ledger=False)
    tgt.execute(
        f"INSERT INTO {table} (id, username, email, status) VALUES "
        "('overlap','local_user','local@example.com','1')"
    )
    columns = ["id", "username", "email", "status"]
    rows = [
        ("overlap", "src_user", "alice@example.com", 1),
        ("only-src", "bob", "bob@example.com", 1),
    ]
    out = core.mirror_from_source(columns, rows, tgt, dry_run=True)
    assert out["status"] == "dry_run"
    assert out["read"] == 2
    assert out["inserted"] == 1 and out["updated"] == 1
    assert out["skipped"] == 0 and "errors" not in out
    assert tgt.execute(
        f"SELECT username, email, status FROM {table} WHERE id='overlap'"
    ).fetchone() == ("local_user", "local@example.com", "1")
    assert tgt.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1
    assert tgt.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
        (LEDGER_TABLE,),
    ).fetchone()[0] == 0


def test_status_reports_missing_ledger_table_as_degraded(monkeypatch):
    _configure_crypto(monkeypatch)
    core = _core()
    tgt, table = _target_db(monkeypatch, with_ledger=False)
    tgt.execute(
        f"INSERT INTO {table} (id, username, status) VALUES ('u1','alice',1)"
    )
    status = core.mirror_status(["u1", "u2"], tgt)
    assert status["status"] == "degraded"
    assert status["missing"] == 1
    assert status["source_rows"] == 2
    assert status["target_rows"] == 1
    assert status["ledger_status"] == "missing"
    assert status["ledger_rows"] == 0
    assert status["pending_compensation"] == 0


def test_apply_and_revert_handle_more_than_one_page_of_ids(monkeypatch):
    _configure_crypto(monkeypatch)
    core = _core()
    tgt, table = _target_db(monkeypatch)
    rows = [(f"u{i:04d}", f"user{i}", 1) for i in range(505)]
    out = core.mirror_from_source(["id", "username", "status"], rows, tgt)
    assert out["status"] == "ok"
    assert out["inserted"] == 505 and out["updated"] == 0
    assert tgt.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 505
    reverted = core.revert_mirrored_accounts(tgt)
    assert reverted["status"] == "ok"
    assert reverted["deleted"] == 505 and reverted["restored"] == 0
    assert reverted["skipped"] == 0
    assert tgt.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0

