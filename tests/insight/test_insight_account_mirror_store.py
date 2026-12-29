import sqlite3

from tests._account_mirror_support import configure_crypto as _configure_crypto

LEDGER_TABLE = "grape_t_account_mirror_ledger"


def _target_db():
    from src.domains.contracts.account_mirror_schema import (
        account_table_ddl,
        ledger_table_ddl,
    )

    table = "grape_t_insight_account_mirror"
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(account_table_ddl(table))
    conn.execute(ledger_table_ddl(LEDGER_TABLE))
    return conn, table


def test_insight_public_roundtrip_uses_insight_mirror_table(monkeypatch):
    crypto = _configure_crypto(monkeypatch)
    from src.domains.insight import public as insight_public

    tgt, table = _target_db()
    tgt.execute(
        f"INSERT INTO {table} (id, username, email, status, token_version, nickname) "
        "VALUES ('overlap','local_user','local@example.com',1,7,'local-nick')"
    )
    columns = ["id", "username", "email", "status", "token_version", "nickname"]
    rows = [
        ("overlap", "src_user", "carol@example.com", 1, 0, "src-nick"),
        ("only-src", "dave", "dave@example.com", 1, 0, "dave-nick"),
    ]
    out = insight_public.mirror_grape_accounts(columns, rows, tgt)
    assert out["status"] == "ok"
    assert out["inserted"] == 1 and out["updated"] == 1
    stored_email = tgt.execute(
        f"SELECT email FROM {table} WHERE id='overlap'"
    ).fetchone()[0]
    assert stored_email.startswith(crypto.MIRROR_ENC_PREFIX)
    assert "carol@example.com" not in stored_email
    assert insight_public.read_mirrored_account_email(
        "overlap", stored_email
    ) == "carol@example.com"
    status = insight_public.grape_accounts_mirror_status(
        ["overlap", "only-src"], tgt
    )
    assert status["status"] == "ok" and status["missing"] == 0
    assert status["target_rows"] == 2 and status["ledger_rows"] == 2
    dry = insight_public.revert_grape_accounts_mirror(tgt, dry_run=True)
    assert dry["status"] == "dry_run" and dry["reverted"] == 2
    assert tgt.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 2
    reverted = insight_public.revert_grape_accounts_mirror(tgt)
    assert reverted["status"] == "ok"
    assert reverted["restored"] == 1 and reverted["deleted"] == 1
    assert reverted["skipped"] == 0
    restored = tgt.execute(
        f"SELECT username, email, token_version FROM {table} WHERE id='overlap'"
    ).fetchone()
    assert restored[0] == "local_user" and restored[2] == 7
    assert restored[1].startswith(crypto.MIRROR_ENC_PREFIX)
    assert insight_public.read_mirrored_account_email(
        "overlap", restored[1]
    ) == "local@example.com"
    assert tgt.execute(
        f"SELECT COUNT(*) FROM {table} WHERE id='only-src'"
    ).fetchone()[0] == 0
    for name in (
        "mirror_grape_accounts",
        "apply_mirrored_grape_accounts",
        "revert_grape_accounts_mirror",
        "grape_accounts_mirror_status",
        "read_mirrored_account_email",
    ):
        assert name in insight_public.__all__


def test_insight_public_apply_prepared_and_isolated_from_mgmt(monkeypatch):
    crypto = _configure_crypto(monkeypatch)
    import src.domains.mgmt.public as mgmt_public
    from src.domains.insight import public as insight_public
    from src.kernel import account_mirror_fields as fields

    for name in (
        "read_grape_accounts_mirror_source",
        "prepare_grape_accounts_mirror_rows",
    ):
        monkeypatch.setattr(
            mgmt_public,
            name,
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("mgmt called")
            ),
        )
    prepared, errors, skipped = fields.prepare_mirror_rows(
        ["id", "username", "email", "password_hash"],
        [("u1", "alice", "alice@example.com", "hidden-hash")],
        domain="insight",
    )
    assert errors == [] and skipped == 0
    assert "password_hash" not in prepared[0]
    assert prepared[0]["email"].startswith(crypto.MIRROR_ENC_PREFIX)
    tgt, table = _target_db()
    out = insight_public.apply_mirrored_grape_accounts(
        prepared, tgt, read_count=1
    )
    assert out["status"] == "ok"
    assert out["inserted"] == 1 and out["updated"] == 0
    stored = tgt.execute(f"SELECT email FROM {table} WHERE id='u1'").fetchone()[0]
    assert insight_public.read_mirrored_account_email("u1", stored) == (
        "alice@example.com"
    )
    status = insight_public.grape_accounts_mirror_status(["u1"], tgt)
    assert status["status"] == "ok" and status["target_rows"] == 1