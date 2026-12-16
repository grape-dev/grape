"""chat_conversations 防重索引形态健康检查（Issue #6660，迁移 010 状态可巡检）。

问题：`idx_chat_conv_repo_issue` 正确形态是「生成列 `conv_dedupe_key` 上的唯一索引」
（general 行在生成列上为 NULL → 不受约束）。MySQL 端这一等价实现由迁移
`scripts/migrations/010_chat_conv_partial_unique_mysql.py` 手工执行；存量库上仍是旧的
四列全列唯一索引时，同一 `(user_id, repo_key)` 的第二条 general 会话必然撞 1062，
`create_conversation` 抛 `ConversationDuplicateUnresolved` → `POST /api/chat/conversations`
持续 500。该形态不一致此前只在业务 500 时暴露，`mysql_compat` 建索引分支也只有一条
启动期 WARNING。

本模块把它变成主动可巡检信号：启动时检查一次 + 轻量周期巡检，不健康时输出显式告警
事件（ERROR 日志 + `/metrics` 计数），修复命令写进告警正文。检查本身不抛异常——启动期
自检不得阻断启动，巡检失败只降级为 WARNING。

SQLite 跳过：SQLite 支持部分索引，建表语句原样生效，不存在本问题。
"""
from __future__ import annotations

import asyncio
import os

from src.kernel.config import log

TABLE = "chat_conversations"
INDEX_NAME = "idx_chat_conv_repo_issue"
DEDUPE_COLUMN = "conv_dedupe_key"
#: 旧形态：mysql_compat 丢弃 WHERE 子句后降级成的四列全列唯一索引
FULL_COLUMNS = ("user_id", "repo_key", "issue_number", "conv_type")

REMEDIATION = ("python3 scripts/migrations/010_chat_conv_partial_unique_mysql.py "
               "--dry-run  # 确认重复键后 --apply")

STATE_OK = "ok"
STATE_LEGACY_FULL_UNIQUE = "legacy_full_unique"
STATE_INDEX_MISSING = "index_missing"
STATE_INDEX_SHAPE_MISMATCH = "index_shape_mismatch"
STATE_DEDUPE_COLUMN_MISSING = "dedupe_column_missing"
STATE_SKIPPED = "skipped"
STATE_UNKNOWN = "unknown"

CHECK_INTERVAL_DEFAULT = 3600
CHECK_INTERVAL_MIN = 60
LOCK_KEY = "chat_conv_index_health"
LOCK_TTL = 600


def classify_index_state(index_columns, has_dedupe_column: bool) -> str:
    """把 information_schema 读到的索引列序 + 生成列存在性判成状态枚举。

    判据与迁移 010 的 `inspect()` 同口径：索引列序必须恰为 `[conv_dedupe_key]`，
    且生成列存在——两者缺一都不是目标形态（列在、索引不在 = 迁移做了一半）。
    """
    cols = [str(c) for c in (index_columns or [])]
    if not cols:
        return STATE_INDEX_MISSING
    if cols == [DEDUPE_COLUMN]:
        return STATE_OK if has_dedupe_column else STATE_DEDUPE_COLUMN_MISSING
    if cols == list(FULL_COLUMNS):
        return STATE_LEGACY_FULL_UNIQUE
    return STATE_INDEX_SHAPE_MISMATCH


def inspect_chat_conv_index(conn=None) -> dict:
    """读取库上索引形态，返回报告字典（不改表、不抛异常）。

    返回 `healthy` 三值：True 健康 / False 不健康 / None 未判定（SQLite 跳过或
    读取失败）——`None` 既不算健康也不算不健康，避免查询失败被记成告警噪音。
    """
    from src.kernel import session_manager as _sm

    is_mysql = _sm._is_mysql_backend()
    report = {
        "backend": "mysql" if is_mysql else "sqlite",
        "state": STATE_SKIPPED,
        "healthy": None,
        "index_columns": [],
        "has_dedupe_column": False,
    }
    if not is_mysql:
        return report
    try:
        cur = (conn if conn is not None else _sm.db).cursor()
        cur.execute(
            "SELECT COLUMN_NAME FROM information_schema.statistics "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? AND INDEX_NAME=? "
            "ORDER BY SEQ_IN_INDEX", (TABLE, INDEX_NAME))
        cols = [str(r[0]) for r in (cur.fetchall() or [])]
        cur.execute(
            "SELECT COUNT(*) FROM information_schema.columns "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? AND COLUMN_NAME=?",
            (TABLE, DEDUPE_COLUMN))
        row = cur.fetchone()
        has_col = bool(row and int(row[0] or 0))
    except Exception as e:  # noqa: BLE001 - 巡检不得因查询失败中断/误报
        log.warning(f"[chat-conv-index] 索引形态读取失败，本轮跳过: {e}")
        report["state"] = STATE_UNKNOWN
        return report
    state = classify_index_state(cols, has_col)
    report.update({
        "state": state,
        "healthy": state == STATE_OK,
        "index_columns": cols,
        "has_dedupe_column": has_col,
    })
    return report


def check_chat_conv_index_health(conn=None) -> dict:
    """检查一次并输出告警事件；返回报告字典（不抛异常）。

    不健康时一条 ERROR（状态 + 索引列序 + 修复命令）并自增
    `grape_chat_conv_index_unhealthy_total{reason}`；健康时 gauge 置 1。
    未判定（skipped/unknown）不动指标——既不冒充健康也不制造误报。
    """
    from src.kernel import chat_conv_index_metrics as _metrics

    report = inspect_chat_conv_index(conn)
    state = report["state"]
    if report["healthy"] is True:
        _metrics.observe_healthy()
        log.info(f"[chat-conv-index] {TABLE}.{INDEX_NAME} 形态符合预期 "
                 f"(columns={report['index_columns']})")
    elif report["healthy"] is False:
        reason = _metrics.observe_unhealthy(state)
        log.error(
            f"[chat-conv-index] {TABLE}.{INDEX_NAME} 形态不健康 "
            f"(state={state}, reason={reason}, columns={report['index_columns']}, "
            f"dedupe_column={report['has_dedupe_column']})：general 会话会撞唯一键并返回 500。"
            f" 修复：迁移 010 未执行，核对后执行 {REMEDIATION}")
    return report


def check_interval_seconds() -> int:
    """巡检间隔（env `GRAPE_CHAT_CONV_INDEX_CHECK_SECONDS`，默认 3600、下限 60）。"""
    raw = os.environ.get("GRAPE_CHAT_CONV_INDEX_CHECK_SECONDS", "").strip()
    try:
        val = int(raw) if raw else CHECK_INTERVAL_DEFAULT
    except ValueError:
        return CHECK_INTERVAL_DEFAULT
    return max(CHECK_INTERVAL_MIN, val)


async def chat_conv_index_health_loop() -> None:
    while True:
        try:
            from src.kernel.lock import acquire_lock, release_lock
            if acquire_lock(LOCK_KEY, ttl=LOCK_TTL):
                try:
                    await asyncio.to_thread(check_chat_conv_index_health)
                finally:
                    release_lock(LOCK_KEY)
            # 未抢到锁 = 其它实例在巡检，跳过本轮
        except asyncio.CancelledError:
            log.info("[chat-conv-index] 巡检循环已取消")
            raise
        except Exception as e:  # noqa: BLE001 - 巡检异常不终止循环
            log.warning(f"[chat-conv-index] 巡检循环异常: {e}")
        await asyncio.sleep(check_interval_seconds())


def start_chat_conv_index_health():
    """幂等启动周期巡检（首轮立即检查）；无运行 loop 时返回 None。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        log.warning("[chat-conv-index] 无运行中的事件循环，未启动周期巡检")
        return None
    for t in asyncio.all_tasks(loop):
        coro = t.get_coro()
        if (coro is not None
                and getattr(coro, "__qualname__", "") == chat_conv_index_health_loop.__qualname__
                and not t.done()):
            return t
    return loop.create_task(chat_conv_index_health_loop(),
                            name="chat-conv-index-health")