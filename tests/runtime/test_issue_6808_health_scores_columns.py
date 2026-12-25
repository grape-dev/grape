"""Issue #6808：runtime_health_scores 补列迁移与读/写路径缺列告警去重的回归。

行为级断言（对应 Spec 一期验收）：
  - 迁移 202612150004 幂等（连跑两次不报错）、缺列 post_check 抛错不盖章、
    非 owner（表缺失/视图）抛 _NonOwnerObject 跳过不盖章；
  - read_score 缺列态不再每请求刷 WARNING：按列名只发一次 ERROR（含 remediation），
    其余重复失败只 log.debug；_reset_column_alarm() 重置后恢复告警；
  - _persist_score 降级旧列集写入时同样按列名只告警一次 WARNING。
"""
import logging
import pathlib
import sqlite3
import sys
from contextlib import nullcontext

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from src.api import db_setup as ds  # noqa: E402
from src.domains.runtime.engine import health_scorer as hs  # noqa: E402
from src.domains.runtime.migrations import runtime_health_scores_columns as mig  # noqa: E402
from src.kernel.ddl_safety import table_columns  # noqa: E402

_OLD_SCHEMA_COLS = (
    "runtime_id INTEGER PRIMARY KEY, health_score INTEGER NOT NULL DEFAULT 100,"
    " total_tasks INTEGER NOT NULL DEFAULT 0, failed_tasks INTEGER NOT NULL DEFAULT 0,"
    " completed_tasks INTEGER NOT NULL DEFAULT 0,"
    " consecutive_failures INTEGER NOT NULL DEFAULT 0,"
    " failure_rate REAL NOT NULL DEFAULT 0.0, last_status TEXT DEFAULT '',"
    " window_days INTEGER NOT NULL DEFAULT 7, updated_at TEXT DEFAULT (datetime('now'))"
)


def _legacy_db():
    """存量库形态：runtime_health_scores 是基表但缺 Issue #498/#6405 三列。"""
    conn = sqlite3.connect(":memory:")
    conn.execute(f"CREATE TABLE runtime_health_scores ({_OLD_SCHEMA_COLS})")
    return conn


def test_migration_raises_when_table_absent_instead_of_stamping():
    """非 owner 库（表不在本库）→ 抛 _NonOwnerObject，执行器跳过**不盖章**。"""
    conn = sqlite3.connect(":memory:")
    with pytest.raises(ds._NonOwnerObject):
        mig.add_runtime_health_scores_columns(conn)
    with pytest.raises(ds._NonOwnerObject):
        mig.verify_runtime_health_scores_columns(conn)


def test_migration_raises_when_table_is_view(monkeypatch):
    """跨库只读视图 → 同样抛 _NonOwnerObject（不在本库盲试 ALTER）。"""
    conn = _legacy_db()
    monkeypatch.setattr(ds, "_is_base_table", lambda c, tbl: False)
    with pytest.raises(ds._NonOwnerObject):
        mig.add_runtime_health_scores_columns(conn)


def test_post_check_raises_when_columns_missing():
    """post_check 必须拦截缺列（缺列不盖章，下次启动重试）。"""
    conn = _legacy_db()
    with pytest.raises(RuntimeError, match="post_check 未收敛"):
        mig.verify_runtime_health_scores_columns(conn)


def test_migration_adds_columns_idempotent_then_post_check_passes():
    """正向：补列后三列在位，连跑两次幂等不报错，post_check 通过。"""
    conn = _legacy_db()
    mig.add_runtime_health_scores_columns(conn)
    mig.add_runtime_health_scores_columns(conn)          # 幂等重跑
    present = set(table_columns(conn.cursor(), mig.TABLE))
    for col, _ddl in mig.COLUMNS:
        assert col in present, f"迁移未补列 {col}"
    mig.verify_runtime_health_scores_columns(conn)       # 不抛即通过


@pytest.fixture()
def read_db(monkeypatch):
    conn = _legacy_db()
    monkeypatch.setattr(hs, "_db", lambda: conn)
    monkeypatch.setattr(hs, "_lock", lambda: nullcontext())
    hs._reset_column_alarm()
    return conn


def test_read_path_missing_column_alarm_once_per_column(read_db, caplog):
    """缺列态读路径按列名只发一次 ERROR（含 remediation），其余重复只 debug。"""
    with caplog.at_level(logging.DEBUG):
        assert hs.get_health_score(1, allow_compute=False) is None   # 无档不现算
        assert hs.get_health_score(1, allow_compute=False) is None   # 同列重复失败
    errors = [r for r in caplog.records
              if r.levelno == logging.ERROR and "缺列" in r.getMessage()]
    assert {r.getMessage().split("缺列 ", 1)[1].split("，")[0] for r in errors} \
        == {"failed_tasks_effective", "last_failure_at", "zero_delivery_tasks"}
    assert all("remediation" in r.getMessage() for r in errors)
    assert len(errors) == 3, "两次失败 → 三列各只 1 条 ERROR"
    assert not any("read_score failed" in r.getMessage() for r in caplog.records), \
        "缺列态不得再刷 read_score failed WARNING"


def test_read_path_alarm_reset_refires(read_db, caplog):
    """_reset_column_alarm() 清空去重态后告警恢复（单测可重置口径）。"""
    with caplog.at_level(logging.ERROR):
        hs.get_health_score(1, allow_compute=False)
    first = len([r for r in caplog.records if r.levelno == logging.ERROR])
    hs._reset_column_alarm()
    with caplog.at_level(logging.ERROR):
        hs.get_health_score(1, allow_compute=False)
    again = len([r for r in caplog.records if r.levelno == logging.ERROR])
    assert first == 3 and again - first == 3


def test_read_path_other_error_keeps_original_warning(read_db, caplog, monkeypatch):
    """非缺列异常（探测无缺列）保留原 WARNING 口径。"""
    monkeypatch.setattr(
        "src.domains.runtime.schema_probe.column_exists",
        lambda cursor, table, column: True)   # 探测恒有列 → 走原 WARNING
    with caplog.at_level(logging.WARNING):
        hs.get_health_score(1, allow_compute=False)
    assert any("read_score failed" in r.getMessage() for r in caplog.records)


def test_write_path_degraded_alarm_once_per_column(monkeypatch, caplog):
    """写路径降级旧列集时同样按列名只告警一次 WARNING，且旧列写入成功。"""
    conn = _legacy_db()
    monkeypatch.setattr(hs, "_db", lambda: conn)
    monkeypatch.setattr(hs, "_lock", lambda: nullcontext())
    monkeypatch.setattr(hs, "lock_owner", lambda _key: nullcontext())
    hs._reset_column_alarm()
    data = {
        "runtime_id": 1, "health_score": 88, "total_tasks": 10, "failed_tasks": 1,
        "completed_tasks": 9, "consecutive_failures": 0, "failure_rate": 0.1,
        "last_status": "completed", "window_days": 7, "updated_at": "2026-12-16T00:00:00",
    }
    with caplog.at_level(logging.WARNING):
        hs._persist_score(data)
        hs._persist_score(dict(data))      # 第二次同样降级 → 不得重复告警
    warns = [r for r in caplog.records
             if r.levelno == logging.WARNING and "缺列" in r.getMessage()]
    assert len(warns) == 3, "两次降级写入 → 三列各只 1 条 WARNING"
    assert all("remediation" in r.getMessage() for r in warns)
    row = conn.execute(
        "SELECT health_score FROM runtime_health_scores WHERE runtime_id=1").fetchone()
    assert row == (88,), "降级旧列集写入必须落库成功"
