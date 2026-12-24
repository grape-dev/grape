from __future__ import annotations

import os
import sys
from contextlib import contextmanager

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from src.domains.mgmt import public as mgmt_public


class RecCursor:
    def __init__(self, rows=(), rowcounts=(1,)):
        self.rows = list(rows)
        self.rowcounts = list(rowcounts)
        self.statements: list[tuple[str, tuple]] = []
        self.rowcount = 0

    def execute(self, sql, params=()):
        self.statements.append((sql, tuple(params or ())))
        self.rowcount = self.rowcounts.pop(0) if self.rowcounts else 0
        return self

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None


def _install(monkeypatch, cursor, attr="live_channel_lease_owners"):
    c = RecCursor() if cursor is None else cursor
    if attr == "live_channel_lease_owners":
        @contextmanager
        def _cur(_cursor=None):
            yield c
        monkeypatch.setattr(mgmt_public, "_owner_cursor", _cur)
    else:
        @contextmanager
        def _cur(*_a, **_kw):
            yield c
        monkeypatch.setattr(mgmt_public, "_any_cursor", _cur)
    return c


def test_snapshot_falls_back_to_lease_key_when_column_blank(monkeypatch):
    from datetime import datetime, timedelta, timezone

    exp = (datetime.now(timezone.utc) + timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
    _install(monkeypatch, RecCursor(rows=[
        ("feishu:aaaa1111-0001", "", "instance-a", exp),
        ("wechat:bbbb2222-0002", "", "instance-b", exp),
    ]))
    got = mgmt_public.live_channel_lease_owners()
    assert got == {"aaaa1111-0001": "instance-a",
                   "bbbb2222-0002": "instance-b"}


def test_snapshot_skips_expired_and_ownerless(monkeypatch):
    from datetime import datetime, timedelta, timezone

    past = (datetime.now(timezone.utc) - timedelta(seconds=120)).strftime("%Y-%m-%d %H:%M:%S")
    future = (datetime.now(timezone.utc) + timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
    _install(monkeypatch, RecCursor(rows=[
        ("feishu:dead-beef", "dead-beef", "inst-a", past),
        ("feishu:no-owner", "no-owner", "", future),
        ("feishu:alive", "alive", "inst-b", future),
    ]))
    assert mgmt_public.live_channel_lease_owners() == {"alive": "inst-b"}


def test_acquire_writes_installation_id_on_insert_and_heals_on_update(monkeypatch):

    c1 = _install(monkeypatch, RecCursor(rowcounts=[1]), attr="acquire_channel_lease")
    assert mgmt_public.acquire_channel_lease("feishu:abc-123", "tok", "inst-x", 60) is True
    upd = next(s for s in c1.statements if s[0].lstrip().upper().startswith("UPDATE"))
    assert "installation_id=CASE WHEN" in upd[0]
    assert "abc-123" in upd[1]

    c2 = _install(monkeypatch, RecCursor(rowcounts=[0, 1]), attr="acquire_channel_lease")
    assert mgmt_public.acquire_channel_lease("wechat:xyz-9", "tok2", "inst-y", 60) is True
    ins = next(s for s in c2.statements if s[0].lstrip().upper().startswith("INSERT"))
    assert "installation_id" in ins[0]
    assert "xyz-9" in ins[1] and "wechat" in ins[1]
