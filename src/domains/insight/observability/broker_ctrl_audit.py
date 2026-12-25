"""LLM broker 控制面调用审计（阶段 1 加固，2026-12-09）。

为什么独立成表：见 `schema_ddl._OBS_BROKER_CTRL_DDL` 的注释——`obs_llm_usage`
没有 result/node_id 等列，且其 broker 写入路径要求数字 seq、dedup 键与计量行同
键空间，审计行放进去会被丢弃或互相覆盖。

写入口径：
- 只存 `key_fp`（sha256(真实 key)[:8]）与 `ticket_fp`（sha256(整票)[:16]），
  **永不存明文 key / 明文票**；
- 写入失败**不内吞**：上抛由调用方记 ERROR + 计数（审计丢失必须可见）；
- 表归 insight 域，建表由注册式迁移与 `_NEW_TABLES` 双轨覆盖（同
  `runtime_credential_rejects` 的先例）。
"""
from __future__ import annotations

import hashlib
import os
import time
import uuid
from typing import Any

from src.kernel.config import log

TABLE = "grape_t_obs_broker_ctrl"

# 迁移注册号（db_setup 登记 + post_check 报错共用，杜绝两处手抄漂移）
MIGRATION_VERSION = "202612160011"

# 审计写入失败计数（进程内累计，端点暴露 + 日志告警用；不进 DB，避免「审计失败
# 再写一条审计」的递归）。
AUDIT_FAILURES = 0

_COLUMNS = ("task_id", "node_id", "result", "ticket_fp", "key_fp", "remote_ip", "http_status")


def _migration_conn():
    from src.api import db_setup as ds
    from src.kernel.session_manager import db as _db

    return ds._migration_conn("insight", default=_db)


def ensure_table(conn: Any = None) -> bool:
    """建表 + 两个索引（缺失才建；幂等）。返回 True=本次新建。"""
    from src.api import db_setup as ds
    from src.domains.insight.schema_ddl import (
        _OBS_BROKER_CTRL_DDL,
        _OBS_BROKER_CTRL_TASK_INDEX,
        _OBS_BROKER_CTRL_TS_INDEX,
    )

    target = conn if conn is not None else _migration_conn()
    c = target.cursor()
    created = False
    if not ds._table_present(c, TABLE):
        c.execute(_OBS_BROKER_CTRL_DDL)
        created = True
    c.execute(_OBS_BROKER_CTRL_TS_INDEX)
    c.execute(_OBS_BROKER_CTRL_TASK_INDEX)
    target.commit()
    return created


def verify_table(conn: Any = None) -> None:
    """后置校验：表在位才揭章；缺失 raise（不盖章，下次启动重试）。"""
    from src.api import db_setup as ds

    target = conn if conn is not None else _migration_conn()
    if not ds._table_present(target.cursor(), TABLE):
        raise RuntimeError(f"{MIGRATION_VERSION} post_check 未收敛：{TABLE} 缺失（不盖章，下次启动重试）")
    log.info(f"{MIGRATION_VERSION} post_check 通过：{TABLE} 在位")


def _now_iso() -> str:
    import datetime as _dt

    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _row_id() -> str:
    """32 位 UUID 串主键（本仓 grape_t_ 表口径：禁自增 id）。"""
    return uuid.uuid4().hex


def fingerprint_key(real_key: str) -> str:
    """真实 key 指纹（前 8 位 hex）。空值返回空串。"""
    if not real_key:
        return ""
    return hashlib.sha256(real_key.encode()).hexdigest()[:8]


def fingerprint_ticket(ticket: str) -> str:
    """整票指纹（前 16 位 hex），用于「一次性覆盖率」与重放取证。"""
    if not ticket:
        return ""
    return hashlib.sha256(ticket.encode()).hexdigest()[:16]


def record(task_id: str, result: str, node_id: str = "", ticket_fp: str = "",
           key_fp: str = "", remote_ip: str = "", http_status: int = 0,
           conn: Any = None) -> None:
    """落一行审计。失败**上抛**（调用方负责记 ERROR + 计数），不静默吞掉。"""
    global AUDIT_FAILURES
    try:
        if conn is None:
            from src.kernel.owner_db import db_pair

            target, lock = db_pair("insight")
        else:
            target, lock = conn, None
        sql = (
            "INSERT INTO " + TABLE + " (id, ts, task_id, node_id, result, ticket_fp, key_fp, remote_ip, http_status) "
            "VALUES (?,?,?,?,?,?,?,?,?)"
        )
        values = (_row_id(), _now_iso(), task_id, node_id, result, ticket_fp, key_fp,
                  remote_ip, int(http_status or 0))
        if lock is not None:
            with lock:
                c = target.cursor()
                c.execute(sql, values)
                target.commit()
        else:
            c = target.cursor()
            c.execute(sql, values)
            target.commit()
    except Exception:
        AUDIT_FAILURES += 1
        raise



def node_alert_counts() -> dict:
    """按 node_id 聚合控制面异常（401/403/fingerprint_mismatch/待确认）。"""
    from src.kernel.owner_db import db_pair
    conn, lock = db_pair("insight")
    with lock:
        c = conn.cursor()
        c.execute(
            f"SELECT node_id, result, COUNT(*) FROM {TABLE} "
            f"WHERE node_id <> '' AND (result IN ('denied', 'pending') "
            f"OR http_status IN (401, 403)) GROUP BY node_id, result")
        rows = c.fetchall()
    out: dict = {}
    for node_id, result, cnt in rows:
        entry = out.setdefault(str(node_id), {"total": 0, "by_result": {}})
        n = int(cnt or 0)
        entry["total"] += n
        entry["by_result"][str(result)] = entry["by_result"].get(str(result), 0) + n
    return out

def safe_record(**kwargs) -> bool:
    """record 的告警包装：失败只记 ERROR + 计数，不影响主流程（端点可用性优先）。"""
    global AUDIT_FAILURES
    try:
        record(**kwargs)
        return True
    except Exception as e:  # pragma: no cover - 依赖真实 DB 故障
        log.error(f"llm-broker ctrl audit write failed (total={AUDIT_FAILURES}): {e}")
        return False

# 保留期（A7）：审计行是排障诊断面，非计费依据——超期直删（无归档表）。
# 调用点与 obs_llm_usage 年度归档同一轮巡检（server_tasks obs_rollup 循环）。
KEEP_DAYS = int(os.environ.get("GRAPE_LLM_BROKER_CTRL_AUDIT_KEEP_DAYS", "90") or 90)
# ↑ 来源 <undecided: 需审计留存合规要求/业务排障窗口>——90 为占位默认（季度窗口），
#   env 可覆盖；定值后在此登记五源。


def purge_old_rows(keep_days: int = KEEP_DAYS, batch: int = 5000) -> int:
    """删掉超期审计行（ts 升序分批）。返回删除数；失败抛给调用方巡检吞掉。

    batch 5000 <undecided: 需单批 DELETE 锁持有时长与 p95 实测>——批大小
    决定同一把锁上其它读写可被阻塞的最长时长，实测前为占位整数。
    """
    from src.kernel.owner_db import db_pair
    conn, lock = db_pair("insight")
    # ts 写入侧 _now_iso() 实为空格分隔的本地时间串——截断串必须同格式：
    # T 形态与空格串比较时 ' ' < 'T'，边界日会整日提前删除。
    cut = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - keep_days * 86400))
    deleted = 0
    # 锁按批持有（与 llm_broker_revocations.purge_old_rows 同口径）：整轮持锁会让
    # 积压库首次清理期间 insight 域锁长持，record_broker_usage/控制面审计写入全部
    # 排队——meter 上报被清理拖住。
    c = conn.cursor()
    while True:
        # id 排序兜底同刻多行；ts 前缀一致性由写入侧 _now_iso 保证（本地时间 ISO，与下方 localtime cutoff 同口径）
        with lock:
            c.execute(
                f"SELECT id FROM {TABLE} WHERE ts < ? AND ts != '' ORDER BY ts, id LIMIT ?",
                (cut, int(batch)))
            rows = c.fetchall()
            if not rows:
                break
            c.executemany(
                f"DELETE FROM {TABLE} WHERE id = ?",
                [(r[0],) for r in rows])
            conn.commit()
        deleted += len(rows)
    if deleted:
        log.info(f"llm-broker ctrl audit purged rows={deleted} keep_days={keep_days}")
    return deleted


# 注册登记（db_setup 用 register_migration(**MIGRATION) 展开注册）：版本号单一来源
# 在本模块的 MIGRATION_VERSION，api 层引导器只做接线。
MIGRATION = {
    "version": MIGRATION_VERSION,
    "name": "llm-broker-ctrl-audit-table",
    "kind": "safe",
    "domains": ("insight",),
    "fn": ensure_table,
    "post_check": verify_table,
}

