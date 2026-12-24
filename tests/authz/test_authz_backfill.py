"""A14: legacy API Key backfill must accept main-DB tuple rows and freeze cutoff."""

from __future__ import annotations

import pytest


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeMainDB:
    """sqlite/MySQL default cursors return tuples, not sqlite3.Row."""

    def __init__(self, max_id=42, keys=((42, "u1"),)):
        self.max_id = max_id
        self.keys = list(keys)

    def execute(self, sql, params=()):
        if "MAX(id)" in sql:
            return _FakeCursor([(self.max_id,)])
        if "FROM api_tokens" in sql:
            return _FakeCursor(self.keys)
        raise AssertionError(sql)


def test_backfill_uses_tuple_main_rows_and_is_idempotent(tmp_path, monkeypatch):
    from src.domains.authz import db, service

    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    db.reset()
    db.init()
    service.seed_min()
    try:
        service.upsert_subject("grape:u1", "human")
        service.grant(subject_ref="grape:u1", bundle_code="repo-viewer",
                      scope_ref="org:acme/repo:web", granted_by="system")
        fake = _FakeMainDB()
        from src.kernel import session_manager
        monkeypatch.setattr(session_manager, "db", fake)

        first = service.backfill_legacy_api_keys()
        assert first["copied"] == 1
        meta = db.conn().execute(
            "SELECT v FROM grape_t_auth_meta WHERE k='api_key_legacy_backfill_cutoff'"
        ).fetchone()
        assert meta["v"] == "42"
        key_sub = service.get_subject("key:42")
        assert key_sub is not None
        assert db.conn().execute(
            "SELECT 1 FROM grape_t_auth_binding WHERE subject_id=? AND status='active'",
            (key_sub["id"],),
        ).fetchone()

        second = service.backfill_legacy_api_keys()
        assert second["copied"] == 0
    finally:
        db.reset()
