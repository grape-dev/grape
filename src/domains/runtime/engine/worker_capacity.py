"""Worker（凭据）总并发规则（Issue #6734）。

一个 ``runtime_credentials`` 可托管多台引擎：引擎维度上限由
``agent_runtimes.max_concurrent`` 约束单台，凭据维度上限由
``runtime_credentials.max_concurrent`` 约束该凭据下全部引擎的 active 合计。认领链
（``service``）与派发判定（``dispatch_decision``）必须读同一份槽位集合与同一阈值，
故槽位状态、计数 SQL 与 ``blocked`` 比较只在本模块出现一次。

失败取向：上限列缺失 / 凭据行缺失（未迁移老库）→ 不限额，存量行为不变；上限已配置
但 active 计数读失败 → 判为满载（与 ``_engine_task_busy`` 库抖动即判忙同口径，宁可少接
不可超卖）。所有函数接收调用方传入的 cursor，不自行开连接——保持调用方的事务/锁口径。
"""
import logging

log = logging.getLogger(__name__)

from src.kernel.task_states import SLOT_OCCUPYING_TASK_STATUSES

# 占用并发槽的任务状态：queued 尚未占槽，故不等于 ACTIVE_TASK_STATUSES。
# 词表唯一真源在 kernel.task_states，本模块复导出供认领链与派发判定共用。
SLOT_OCCUPYING_STATUSES = SLOT_OCCUPYING_TASK_STATUSES


def worker_active_count(cursor, credential_id: int) -> int:
    """该凭据下全部引擎当前 active 合计（按 ``SLOT_OCCUPYING_STATUSES`` 计数）。"""
    cid = int(credential_id or 0)
    if cid <= 0:
        return 0
    _slot_ph = ",".join("?" for _ in SLOT_OCCUPYING_STATUSES)
    cursor.execute(
        "SELECT COUNT(*) FROM agent_tasks WHERE status IN (" + _slot_ph + ") "
        "AND runtime_id IN (SELECT id FROM agent_runtimes WHERE credential_id=?)",
        tuple(SLOT_OCCUPYING_STATUSES) + (cid,))
    r = cursor.fetchone()
    return int(r[0] or 0) if r else 0


def _worker_active_counts(cursor, credential_ids) -> dict:
    """批量：``{credential_id: active 合计}``（一次分组计数，machine-health 用）。"""
    cids = sorted({int(c) for c in (credential_ids or []) if c and int(c) > 0})
    if not cids:
        return {}
    ph = ",".join("?" for _ in cids)
    _slot_ph = ",".join("?" for _ in SLOT_OCCUPYING_STATUSES)
    cursor.execute(
        "SELECT ar.credential_id, COUNT(*) FROM agent_tasks t "
        "JOIN agent_runtimes ar ON t.runtime_id=ar.id "
        f"WHERE ar.credential_id IN ({ph}) AND t.status IN ({_slot_ph}) "
        "GROUP BY ar.credential_id",
        tuple(cids) + tuple(SLOT_OCCUPYING_STATUSES))
    return {int(r[0]): int(r[1] or 0) for r in (cursor.fetchall() or [])}


def worker_verdict(cursor, credential_id: int, *, count_when_unlimited: bool = False) -> dict | None:
    """单凭据判定：``{active, max_concurrent, blocked[, query_failed]}``。

    ``credential_id<=0``（本机直连）/ 上限列缺失 / 凭据行缺失 → None（无 worker 概念、
    不限额）。``max_concurrent<=0`` 时不限额：默认不计数（认领热路径省一次 COUNT），
    ``count_when_unlimited=True`` 时仍计数以便观测面展示 active。
    """
    cid = int(credential_id or 0)
    if cid <= 0:
        return None
    try:
        cursor.execute(
            "SELECT COALESCE(max_concurrent, 0) FROM runtime_credentials WHERE id=?",
            (cid,))
        row = cursor.fetchone()
    except Exception as e:  # noqa: BLE001 - 缺列=未迁移，按不限额放行
        log.warning(f"worker_verdict: max_concurrent read failed cred={cid}: {e}")
        return None
    if row is None:
        return None
    mc = int(row[0] or 0)
    if mc <= 0 and not count_when_unlimited:
        return {"active": None, "max_concurrent": 0, "blocked": False}
    try:
        active = worker_active_count(cursor, cid)
    except Exception as e:  # noqa: BLE001 - 已配置上限时计数不可读 → 判满载
        log.warning(f"worker_verdict: active count failed cred={cid}: {e}")
        return {"active": None, "max_concurrent": mc, "query_failed": True,
                "blocked": bool(mc > 0)}
    blocked = bool(mc > 0 and active >= mc)
    if blocked:
        log.info(f"worker saturated: cred={cid} active={active} max={mc} (Issue #6734)")
    return {"active": active, "max_concurrent": mc, "blocked": blocked}


def worker_verdicts(cursor, credential_ids) -> dict:
    """批量判定：``{credential_id: {active, max_concurrent, blocked[, query_failed]}}``。

    只对存在凭据行的 cid 出条目（与单引擎路径「凭据行缺失 → None」同口径）。列缺失
    （未迁移老库）→ 空 dict（不限额）；计数失败按配置态判阻断。
    """
    cids = sorted({int(c) for c in (credential_ids or []) if c and int(c) > 0})
    if not cids:
        return {}
    ph = ",".join("?" for _ in cids)
    try:
        cursor.execute(
            "SELECT id, COALESCE(max_concurrent, 0) FROM runtime_credentials "
            f"WHERE id IN ({ph})", tuple(cids))
        mc_map = {int(r[0]): int(r[1] or 0) for r in (cursor.fetchall() or [])}
    except Exception as e:  # noqa: BLE001 - 缺列=未迁移
        log.warning(f"worker_verdicts: max_concurrent batch read failed: {e}")
        return {}
    if not mc_map:
        return {}
    try:
        active_map = _worker_active_counts(cursor, list(mc_map))
    except Exception as e:  # noqa: BLE001
        log.warning(f"worker_verdicts: active batch count failed: {e}")
        return {cid: {"active": None, "max_concurrent": mc, "query_failed": True,
                      "blocked": bool(mc > 0)}
                for cid, mc in mc_map.items()}
    return {cid: {"active": active_map.get(cid, 0), "max_concurrent": mc,
                  "blocked": bool(mc > 0 and active_map.get(cid, 0) >= mc)}
            for cid, mc in mc_map.items()}
