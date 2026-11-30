"""Issue #4526 B 档：迁移 202611270006 的属主/基表守卫与 post_check 拦截。

复审 Required 命中的是「静默盖章」形态（2026-11-18 `category_dict` 事故）：
`_ensure_column` 被域归属守卫跳过时默认 `return False`，fn 正常返回 → 迁移照样
盖章 → 列永不创建也不再重试；`post_check` 又用裸 `PRAGMA` 探列，在 MySQL 后端
不成立，也没拦「非属主库」拓扑。

本文件是行为级回归：
  - 表不在本库 / 是跨库只读视图 → `_NonOwnerObject`（执行器跳过**不盖章**）；
  - 属主域守卫命中 → `raise_on_guard=True` 抛错（不得静默跳过）；
  - `post_check` 缺列 → 抛错不盖章；补列成功后 post_check 通过。
"""
import pathlib
import sqlite3
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from src.api import db_setup as ds  # noqa: E402
from src.domains.runtime.engine import model_alignment  # noqa: E402
from src.domains.runtime.migrations import model_alignment_columns as mig  # noqa: E402
from src.kernel.ddl_safety import table_columns  # noqa: E402


def _db_without_alignment_columns():
    """存量库形态：agent_runtimes 是基表但缺三列。"""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE agent_runtimes (id INTEGER PRIMARY KEY, name TEXT)")
    return conn


def test_migration_raises_when_table_absent_instead_of_stamping():
    """非 owner 库（表不在本库）→ 抛 _NonOwnerObject，执行器跳过**不盖章**。"""
    conn = sqlite3.connect(":memory:")   # 连 agent_runtimes 都没有
    with pytest.raises(ds._NonOwnerObject):
        mig.add_model_alignment_columns(conn)
    with pytest.raises(ds._NonOwnerObject):
        mig.verify_model_alignment_columns(conn)


def test_migration_raises_when_table_is_view(monkeypatch):
    """跨库只读视图 → 同样抛 _NonOwnerObject（不在本库盲试 ALTER）。"""
    conn = _db_without_alignment_columns()
    monkeypatch.setattr(ds, "_is_base_table", lambda c, tbl: False)
    with pytest.raises(ds._NonOwnerObject):
        mig.add_model_alignment_columns(conn)


def test_ensure_column_guard_skip_is_not_silent(monkeypatch):
    """域归属守卫命中必须抛错（`raise_on_guard=True`），不得静默跳过还盖章。

    2026-11-18 `category_dict` 事故形态：守卫跳过 → fn 正常返回 → 迁移盖章 →
    列永不创建也不再重试。本用例把守卫打成恒命中，断言 add() 抛错。
    """
    conn = _db_without_alignment_columns()
    monkeypatch.setattr(ds, "_owned_skip", lambda tbl, what="": True)
    with pytest.raises(RuntimeError, match="raise_on_guard"):
        mig.add_model_alignment_columns(conn)


def test_post_check_raises_when_columns_missing():
    """post_check 必须拦截缺列（缺列不盖章，下次启动重试）。"""
    conn = _db_without_alignment_columns()
    with pytest.raises(RuntimeError, match="post_check 未收敛"):
        mig.verify_model_alignment_columns(conn)
    # engine.model_alignment 侧的后置校验同样不得假装通过
    with pytest.raises(RuntimeError, match="post_check 未收敛"):
        model_alignment.verify_alignment_columns(conn)


def test_migration_adds_columns_then_post_check_passes():
    """正向：补列成功后 post_check 通过，且列定义可被 table_columns 探到。"""
    from src.kernel.ddl_safety import table_columns
    conn = _db_without_alignment_columns()
    mig.add_model_alignment_columns(conn)
    present = set(table_columns(conn.cursor(), "agent_runtimes"))
    for col, _ddl in mig.COLUMNS:
        assert col in present, f"迁移未补列 {col}"
    mig.verify_model_alignment_columns(conn)          # 不抛即通过
    model_alignment.verify_alignment_columns(conn)    # 不抛即通过
