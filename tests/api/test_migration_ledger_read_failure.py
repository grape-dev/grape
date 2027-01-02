"""台账读不到 ≠ 台账是空的。

`_run_migrations_with_conn` 里曾经是：

    except Exception as _read_err:
        log.warning(f"读取 grape_t_schema_migrations 失败，按空表处理: {_read_err}")
        return {}

于是三种状态被折叠成同一个「空台账」：

1. 表不存在 —— 真的首次启动 → 走 legacy 首跑，正确
2. 表在、零行 —— 首次启动但表已被 `_ensure_migrations_ledger` 建好 → 同上，正确
3. **表在、有几百行，只是这次读不到** —— 连接被 MySQL `wait_timeout` 掐掉、
   锁等待超时、账号权限被改…… → 错误地按新库处理

第 3 种会把存量库当新库，把 `_run_all_migrations()` 里 27 步手工迁移重放一遍，
再 UPSERT 一个 `legacy-run-all-migrations` 章，而启动日志里只有一行 warning。

本文件钉住：只有「表确实不存在」才允许走 legacy 首跑；「表在但读不到」必须
跳过本次迁移段（schema 保持现状，下次启动重试），绝不重放。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

LEDGER_DDL = (
    "CREATE TABLE grape_t_schema_migrations ("
    "version TEXT PRIMARY KEY, name TEXT, kind TEXT, "
    "applied_at TEXT, duration_ms INTEGER, checksum TEXT)"
)


@pytest.fixture()
def db_setup():
    import src.api.db_setup as ds

    return ds


@pytest.fixture()
def legacy_calls(db_setup, monkeypatch):
    """把 legacy 全量重跑换成计数器，避免用例真的去建表。"""
    calls = {"n": 0}

    def _fake():
        calls["n"] += 1

    monkeypatch.setattr(db_setup, "_run_all_migrations", _fake)
    return calls


@pytest.fixture()
def broken_select(monkeypatch):
    """让台账 SELECT 抛异常，但表其实在（模拟瞬时读失败）。"""
    from src.domains.mgmt import migrations_ddl as mgmt_mig

    monkeypatch.setattr(
        mgmt_mig, "SELECT_GRAPE_T_SCHEMA_MIGRATIONS",
        "SELECT version, name, checksum FROM this_ledger_is_unreadable")


def _conn_with_rows(n: int = 3) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(LEDGER_DDL)
    for i in range(n):
        conn.execute(
            "INSERT INTO grape_t_schema_migrations VALUES (?,?,?,?,?,?)",
            ("20260101%04d" % i, "existing-%d" % i, "safe", "2026-01-01", 0, "cs%d" % i))
    conn.commit()
    return conn


def test_unreadable_ledger_does_not_replay_legacy(db_setup, legacy_calls, broken_select):
    """表在、有数据、这次读不到 → 不能当成新库重放 27 步 legacy 迁移。"""
    conn = _conn_with_rows(3)

    db_setup._run_migrations_with_conn(conn, registry=[])

    assert legacy_calls["n"] == 0, (
        "台账读失败被当成了空台账：`_run_all_migrations()` 被调用，"
        "存量库会重放 27 步手工迁移并盖一个假的 legacy 章")


def test_unreadable_ledger_does_not_raise(db_setup, legacy_calls, broken_select):
    """跳过迁移段，但不阻断启动——异常要留到下次启动重试，不是崩在这里。"""
    conn = _conn_with_rows(1)

    db_setup._run_migrations_with_conn(conn, registry=[])


def test_missing_ledger_still_bootstraps(db_setup, legacy_calls):
    """真的首次启动（表都不存在）必须继续走 legacy 首跑，不能被上面的修复误伤。"""
    conn = sqlite3.connect(":memory:")

    db_setup._run_migrations_with_conn(conn, registry=[])

    assert legacy_calls["n"] == 1


def test_empty_ledger_still_bootstraps(db_setup, legacy_calls):
    """表在但零行，也是首次启动，同样要走 legacy 首跑。"""
    conn = sqlite3.connect(":memory:")
    conn.execute(LEDGER_DDL)
    conn.commit()

    db_setup._run_migrations_with_conn(conn, registry=[])

    assert legacy_calls["n"] == 1


def test_probe_failure_is_treated_as_unknown(db_setup, legacy_calls, monkeypatch):
    """连「表在不在」都探不出来时，按不可读处理——不重放就是安全方向。"""
    conn = _conn_with_rows(2)

    def _boom(*_a, **_k):
        raise RuntimeError("probe failed")

    monkeypatch.setattr(db_setup, "_table_present", _boom)
    from src.domains.mgmt import migrations_ddl as mgmt_mig

    monkeypatch.setattr(
        mgmt_mig, "SELECT_GRAPE_T_SCHEMA_MIGRATIONS",
        "SELECT version, name, checksum FROM this_ledger_is_unreadable")

    db_setup._run_migrations_with_conn(conn, registry=[])

    assert legacy_calls["n"] == 0


def test_readable_ledger_skips_stamped_and_runs_pending(db_setup, legacy_calls, monkeypatch):
    """正常路径不受影响：已盖章的不重跑，未盖章的照常跑。"""
    conn = _conn_with_rows(1)  # 只有 202601010000 盖章
    ran = []

    class _Mig:
        version = "209912310001"
        name = "brand-new"
        kind = "safe"
        domains = ("mgmt",)
        fn = staticmethod(lambda: ran.append("ran"))
        post_check = None

    db_setup._run_migrations_with_conn(conn, registry=[_Mig()])

    assert ran == ["ran"]
    assert legacy_calls["n"] == 0
