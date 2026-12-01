"""outbox 归属连接：三库拓扑下写入与状态机必须命中同一个库（架构守护 A11）。

钉死的口径：`outbox._conn()` 是整张表（enqueue/get_row/mark_sent/counts）的唯一连接
入口。split 拓扑（domain_route -> owner）必须走归属库；单库/共库（process）沿用进程库。
"""

import sqlite3

from src.domains.runtime.im import outbox as OB


def _ledger():
    from src.domains.mgmt.schema_ddl import _CHANNEL_OUTBOUND_CARD_DDL

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.executescript(_CHANNEL_OUTBOUND_CARD_DDL)
    return conn


def test_split_topology_keeps_write_and_state_on_owner_db(monkeypatch):
    conn = _ledger()
    from src.kernel import db_registry as reg

    monkeypatch.setattr(reg, "domain_route", lambda d: "owner")
    monkeypatch.setattr(reg, "domain_db", lambda d: conn if d == "mgmt" else None)

    import src.domains.runtime.im.engine_wiring as ew

    def _forbidden(*_a, **_k):  # split 拓扑下再开进程库连接 = 同一流程跨库
        raise AssertionError("split topology must not open a runtime-local connection")

    monkeypatch.setattr(ew, "_connect", _forbidden)

    track = "t" * 40
    assert OB.enqueue(out_track_id=track, installation_id="inst", channel_type="feishu",
                      channel_chat_id="chat", payload={"k": 1},
                      expires_at=OB.new_expiry()) is True
    # 写入落在归属库，且读回走同一条连接
    row = OB.get_row(track)
    assert row is not None and row["status"] == "pending"
    # 状态机（认领 → 送达）同样落在归属库
    assert OB.claim_for_sending(track) is True
    OB.mark_sent(track)
    row = OB.get_row(track)
    assert row is not None and row["status"] == "sent"
    assert OB.counts().get("sent", 0) >= 1


def test_single_db_topology_still_uses_process_connection(monkeypatch):
    conn = _ledger()
    from src.kernel import db_registry as reg

    monkeypatch.setattr(reg, "domain_route", lambda d: "process")

    import src.domains.runtime.im.engine_wiring as ew

    monkeypatch.setattr(ew, "_connect", lambda _p: OB._SharedConn(conn))

    track = "u" * 40
    assert OB.enqueue(out_track_id=track, installation_id="inst", channel_type="feishu",
                      channel_chat_id="chat", payload={"k": 1},
                      expires_at=OB.new_expiry()) is True
    row = OB.get_row(track)
    assert row is not None and row["status"] == "pending"