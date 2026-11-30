"""租约快照必须能对上安装：`live_channel_lease_owners` 的 installation_id 口径。

IM 页把「已配置 · 未连接」判成未连接时，根因有两处，都在租约表：
  1. `acquire_channel_lease`（runtime public → mgmt 的包装路径）只写 lease_key +
     channel_type，`installation_id` 留空；
  2. `live_channel_lease_owners` 的 SQL 又用 `WHERE installation_id<>''` 把空行整批滤掉。
   于是租约有效、渠道在连，页面却匹配不上 → 未连接。

修法：写入口补 installation_id（历史空行就地补写），读入口在列为空时回落到 lease_key 右半段。
"""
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
    """installation_id 列为空（另一条写入口留的历史行）→ 仍要按 lease_key 认出来。"""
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
    """写入口：INSERT 必须带 installation_id；UPDATE 遇到空列要就地补上。"""

    # 第一次 UPDATE 命中（不用 INSERT）
    c1 = _install(monkeypatch, RecCursor(rowcounts=[1]), attr="acquire_channel_lease")
    assert mgmt_public.acquire_channel_lease("feishu:abc-123", "tok", "inst-x", 60) is True
    upd = next(s for s in c1.statements if s[0].lstrip().upper().startswith("UPDATE"))
    assert "installation_id=CASE WHEN" in upd[0]
    assert "abc-123" in upd[1]

    # UPDATE 不命中 → INSERT，且带 installation_id
    c2 = _install(monkeypatch, RecCursor(rowcounts=[0, 1]), attr="acquire_channel_lease")
    assert mgmt_public.acquire_channel_lease("wechat:xyz-9", "tok2", "inst-y", 60) is True
    ins = next(s for s in c2.statements if s[0].lstrip().upper().startswith("INSERT"))
    assert "installation_id" in ins[0]
    assert "xyz-9" in ins[1] and "wechat" in ins[1]