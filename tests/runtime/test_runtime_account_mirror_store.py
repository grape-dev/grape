import sqlite3

from tests._account_mirror_support import (
    configure_crypto as _configure_crypto,
    disable_crypto as _disable_crypto,
)

LEDGER_TABLE = "grape_t_account_mirror_ledger"


def _target_db():
    from src.domains.contracts.account_mirror_schema import (
        account_table_ddl,
        ledger_table_ddl,
    )

    table = "grape_t_runtime_account_mirror"
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(account_table_ddl(table))
    conn.execute(ledger_table_ddl(LEDGER_TABLE))
    return conn, table


def test_runtime_public_roundtrip_uses_runtime_mirror_table(monkeypatch):
    crypto = _configure_crypto(monkeypatch)
    from src.domains.runtime import public as runtime_public

    tgt, table = _target_db()
    tgt.execute(
        f"INSERT INTO {table} (id, username, email, status, token_version, nickname) "
        "VALUES ('overlap','local_user','local@example.com',1,7,'local-nick')"
    )
    columns = ["id", "username", "email", "status", "token_version", "nickname"]
    rows = [
        ("overlap", "src_user", "alice@example.com", 1, 0, "src-nick"),
        ("only-src", "bob", "bob@example.com", 1, 0, "bob-nick"),
    ]
    out = runtime_public.mirror_grape_accounts(columns, rows, tgt)
    assert out["status"] == "ok"
    assert out["inserted"] == 1 and out["updated"] == 1
    cols = {
        row[1] for row in tgt.execute(f"PRAGMA table_info({table})").fetchall()
    }
    assert "password_hash" not in cols
    assert tgt.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='grape_accounts'"
    ).fetchone()[0] == 0
    stored_email = tgt.execute(
        f"SELECT email FROM {table} WHERE id='overlap'"
    ).fetchone()[0]
    assert stored_email.startswith(crypto.MIRROR_ENC_PREFIX)
    assert "alice@example.com" not in stored_email
    assert runtime_public.read_mirrored_account_email("overlap", stored_email) == (
        "alice@example.com"
    )
    again = runtime_public.mirror_grape_accounts(columns, rows, tgt)
    assert again["status"] == "ok"
    assert again["inserted"] == 0 and again["updated"] == 2
    assert tgt.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 2
    status = runtime_public.grape_accounts_mirror_status(["overlap", "only-src"], tgt)
    assert status["status"] == "ok" and status["missing"] == 0
    assert status["pending_compensation"] == 0 and status["ledger_rows"] == 2
    dry = runtime_public.revert_grape_accounts_mirror(tgt, dry_run=True)
    assert dry["status"] == "dry_run" and dry["reverted"] == 2
    assert tgt.execute(
        f"SELECT COUNT(*) FROM {table}"
    ).fetchone()[0] == 2
    reverted = runtime_public.revert_grape_accounts_mirror(tgt)
    assert reverted["status"] == "ok"
    assert reverted["reverted"] == 2 and reverted["skipped"] == 0
    restored_email = tgt.execute(
        f"SELECT email FROM {table} WHERE id='overlap'"
    ).fetchone()[0]
    assert restored_email.startswith(crypto.MIRROR_ENC_PREFIX)
    assert runtime_public.read_mirrored_account_email(
        "overlap", restored_email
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
        assert name in runtime_public.__all__


def test_runtime_public_isolated_from_mgmt_and_fails_closed(monkeypatch, tmp_path):
    _configure_crypto(monkeypatch)
    import src.domains.mgmt.public as mgmt_public
    from src.domains.runtime import public as runtime_public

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
    tgt, table = _target_db()
    columns = ["id", "username", "email", "status"]
    rows = [("u1", "alice", "alice@example.com", 1)]
    assert runtime_public.mirror_grape_accounts(columns, rows, tgt)["status"] == "ok"
    stored = tgt.execute(f"SELECT email FROM {table} WHERE id='u1'").fetchone()[0]
    assert runtime_public.read_mirrored_account_email("u1", stored) == (
        "alice@example.com"
    )
    assert runtime_public.grape_accounts_mirror_status(["u1"], tgt)["status"] == "ok"
    assert runtime_public.revert_grape_accounts_mirror(tgt)["status"] == "ok"

    tgt.execute(
        f"INSERT INTO {table} (id, username, email, status) VALUES "
        "('local','local_user','local@example.com',1)"
    )
    _disable_crypto(monkeypatch, tmp_path)
    before = tgt.execute(
        f"SELECT username, email, status FROM {table} WHERE id='local'"
    ).fetchone()
    out = runtime_public.mirror_grape_accounts(
        columns, [("local", "src_user", "src@example.com", 1)], tgt
    )
    assert out["status"] == "degraded"
    assert out["inserted"] == 0 and out["updated"] == 0
    assert out["skipped"] == 1 and out["failed"] == 1
    assert out["errors"] == [{"id": "local", "reason": "encryption_unavailable"}]
    assert tgt.execute(
        f"SELECT username, email, status FROM {table} WHERE id='local'"
    ).fetchone() == before
    dry = runtime_public.mirror_grape_accounts(
        columns, [("local", "src_user", "src@example.com", 1)], tgt, dry_run=True
    )
    assert dry["status"] == "dry_run"
    assert dry["updated"] == 1 and dry["inserted"] == 0
    assert tgt.execute(
        f"SELECT username, email, status FROM {table} WHERE id='local'"
    ).fetchone() == before