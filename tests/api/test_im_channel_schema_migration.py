import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))


def test_channel_tables_migration_registered():
    from src.api import db_setup

    mig = next((m for m in db_setup._MIGRATIONS if m.version == "202611184000"), None)
    assert mig is not None, "存量库补建 IM 渠道表的迁移必须注册（否则新表永不创建；\n    202611182001 已被 create-org-dispatch-tables 占用，本迁移改号 202611184000）"
    assert mig.name == "ensure-im-channel-tables"
    assert mig.kind == "safe"
    assert callable(mig.fn)


def test_ensure_channel_schema_is_idempotent(tmp_path):
    from src.domains.runtime.im.engine_wiring import (ensure_channel_schema,
                                                      ensure_notify_outbox_schema)

    db_file = tmp_path / "im_schema.db"
    conn = sqlite3.connect(str(db_file))
    try:
        ensure_channel_schema(conn)
        ensure_notify_outbox_schema(conn)
        first = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'grape_t_channel%'")}
        ensure_channel_schema(conn)
        ensure_notify_outbox_schema(conn)
        second = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'grape_t_channel%'")}
    finally:
        conn.close()
    expected = {
        "grape_t_channel_installation",
        "grape_t_channel_chat_session_binding",
        "grape_t_channel_inbound_dedup",
        "grape_t_channel_sender_identity",
        "grape_t_channel_outbound_card",
        "grape_t_channel_lease",
        "grape_t_channel_inbound_message",
    }
    assert expected <= first, f"缺表: {expected - first}"
    assert first == second, "第二次执行不应新建/丢失表（必须幂等）"


def test_default_db_path_matches_session_manager(monkeypatch):
    monkeypatch.delenv("DEVOPS_DB_PATH", raising=False)
    from src.domains.runtime.im.engine_wiring import default_db_path
    from src.kernel import session_manager

    got = os.path.abspath(default_db_path())
    want = os.path.abspath(session_manager._db_path)
    assert got == want, f"IM 仓储库路径必须与 session_manager 同源: {got} != {want}"
    assert got.endswith(".db"), got
    assert "/src/domains/data/" not in got, "历史 bug：三层 dirname 拼到 src/domains/data"
