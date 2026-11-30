"""Issue #3635 / PR #2440 (A8): single source for the 900s hard-window
queued-baseline SQL fragments.

Previously ``_queued_baseline_set_fragment`` existed in both ``service.py``
and ``scheduler.py`` (two copies of the same timing-baseline logic — the exact
drift the #3635 liveness work is meant to prevent). Both modules now alias the
functions below.

Column probing is schema-compatible: the fragment is only emitted when the
``serial_wait_since`` column is positively present; on old/test schemas or
probe failure the fragment is empty and callers fall back to ``created_at``
as the baseline (same fail-safe semantics the service-side copy used).
"""
from __future__ import annotations

from datetime import datetime, timezone

from src.kernel.session_manager import db


def agent_task_columns() -> set:
    """agent_tasks 实际列（旧库/精简测试 schema 兼容探测；PRAGMA 失败则回退）。"""
    try:
        return {str(r[1]) for r in
                db.cursor().execute("PRAGMA table_info('agent_tasks')").fetchall()}
    except Exception:
        try:
            # MySQL 等无 PRAGMA：借 service 的 _table_columns（进程内缓存）。
            from src.domains.runtime.engine.service import _table_columns
            return _table_columns("agent_tasks")
        except Exception:
            return set()


def queued_baseline_set_fragment() -> tuple[str, tuple]:
    """任务进入 queued 时刷新 900s 硬窗口计时基线（专用列）。

    返回 ``(SQL 片段, 参数)``：片段须插在 UPDATE 的 SET 末尾（WHERE 之前），参数
    紧跟其它 SET 参数。``serial_wait_since`` 列不在场（旧库/精简测试 schema/探测
    失败）时返回空片段，基线回落 ``created_at``。每次回收/回炉/重派都必须调用本
    helper，否则旧基线存活会立即误判死。
    """
    if "serial_wait_since" not in agent_task_columns():
        return "", ()
    return ", serial_wait_since=?", (datetime.now(timezone.utc).isoformat(),)


def queued_baseline_clear_fragment() -> tuple[str, tuple]:
    """claim 转 running 时清空 900s 硬窗口计时基线（避免旧值存活）。"""
    if "serial_wait_since" not in agent_task_columns():
        return "", ()
    return ", serial_wait_since=NULL", ()
