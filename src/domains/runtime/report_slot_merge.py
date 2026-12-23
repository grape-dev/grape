"""报告发布单槽合并（Issue #7179）。

派发幂等闸把「同一 (repo, pr, head_sha) 只执行一次」收敛在派发层；报告发布侧
再加一道兜底：同一幂等键的报告按 marker 归到单槽，并发发布只落地一条评论。

marker 形如 ``<!-- grape-report:a2aev:<32hex> -->``，由发布方随正文带出；平台
对同一槽位先原子占位再写上游。命中已发布槽位时复用已有评论（不再新建），
命中「正在发布」槽位时短暂等待，超时按冲突返回且不写上游——宁可不发，不可
重复。

台账键 ``(repo_key, slot_key)``，槽位绑定上游评论 id；写上游失败释放占位，
下一次发布可重占。与派发台账 ``grape_t_a2a_event_dispatch`` 分表，避免把
「派发权」与「发布权」混在同一行。
"""
from __future__ import annotations

import os
import re
import time
import uuid

from src.kernel.config import log

TABLE = "grape_t_report_slot"

_MARKER_RE = re.compile(r"<!--\s*grape-report:([^\s<>]+)\s*-->")

# ---- B2 数值五源（架构守护 MR !4448）：本批 Issue #7179 报告单槽合并新增的
# 4 个数值均为临时工作值，待决策登记：docs/issue-7179/pending-values.md。 ----

# 同槽「正在发布」的短暂等待窗口（命中他人占位时等它让位）。
# 五源注释（pending-values 登记：docs/issue-7179/pending-values.md）：
#   1. 取值来源：本批 report_slot_merge.py 新增，非既有配置迁移
#   2. 上游约束：无——本服务自管
#   3. 影响面：并发同槽发布的最大额外等待=值本身
#   4. 回退路径：env GRAPE_REPORT_SLOT_WAIT_SECONDS 可覆盖
#   5. 定案证据：<undecided: 需要上游评论写入 p95 耗时实测来收敛
#      （过大拖慢调用方，过小并发发布被误判冲突）>
DEFAULT_WAIT_SECONDS = float(
    os.environ.get("GRAPE_REPORT_SLOT_WAIT_SECONDS", "5") or 5)  # <undecided: pending-values>

# 未绑定的 pending 占位在此窗口内是「正在发布」；超过即视为崩溃残留，同槽下次
# 发布可直接接管（远大于同步发布耗时，正常发布不会被误抢）。
# 五源注释（pending-values 登记：docs/issue-7179/pending-values.md）：
#   1. 取值来源：本批 report_slot_merge.py 新增，非既有配置迁移
#   2. 上游约束：无——本服务自管
#   3. 影响面：进程崩溃后同槽被占用不可重新发布的最长时间=值本身
#   4. 回退路径：env GRAPE_REPORT_SLOT_STALE_PENDING_SECONDS 可覆盖
#   5. 定案证据：<undecided: 需要发布耗时分布与崩溃残留观测频率实测来收敛
#      （过大崩溃后同槽长时间不可用，过小正常发布被误抢）>
DEFAULT_STALE_PENDING_SECONDS = float(
    os.environ.get("GRAPE_REPORT_SLOT_STALE_PENDING_SECONDS", "600") or 600)  # <undecided: pending-values>

# 已发布槽位保留期；过期且未绑定的残留由周期清理回收。
# 五源注释（pending-values 登记：docs/issue-7179/pending-values.md）：
#   1. 取值来源：本批 report_slot_merge.py 新增，非既有配置迁移
#   2. 上游约束：无——本服务自管
#   3. 影响面：槽位台账最长保留时长=值本身（对账/去重的回看窗口）
#   4. 回退路径：env GRAPE_REPORT_SLOT_RETENTION_SECONDS 可覆盖
#   5. 定案证据：<undecided: 需要重复发布/对账回看窗口的实测需求来收敛
#      （过大台账膨胀，过小跨长窗口的重复发布不再被去重）>
DEFAULT_RETENTION_SECONDS = float(
    os.environ.get("GRAPE_REPORT_SLOT_RETENTION_SECONDS", "86400") or 86400)  # <undecided: pending-values>

# 周期清理的最小间隔（进程内去抖，避免每次发布都扫过期行）。
# 五源注释（pending-values 登记：docs/issue-7179/pending-values.md）：
#   1. 取值来源：本批 report_slot_merge.py 新增，非既有配置迁移
#   2. 上游约束：无——本服务自管
#   3. 影响面：过期槽位的最长滞留≈该间隔+保留期
#   4. 回退路径：env GRAPE_REPORT_SLOT_PURGE_INTERVAL_SECONDS 可覆盖
#   5. 定案证据：<undecided: 需要过期槽位产生频率与清理耗时实测来收敛
#      （过大过期行滞留拉长，过小发布热路径频繁带清理扫描）>
_PURGE_INTERVAL_SECONDS = float(
    os.environ.get("GRAPE_REPORT_SLOT_PURGE_INTERVAL_SECONDS", "300") or 300)  # <undecided: pending-values>

_last_purge_at = 0.0


def _rt_pair():
    from src.kernel.owner_db import db_pair
    return db_pair("runtime")


def _ensure_table() -> None:
    from src.domains.runtime.migrations.report_slot import DDL
    db, lock = _rt_pair()
    with lock:
        c = db.cursor()
        c.execute(DDL)
        db.commit()


def report_marker(slot_key: str) -> str:
    """报告槽位 marker（纯 HTML 注释放进正文末尾）。"""
    return f"<!-- grape-report:{str(slot_key or '').strip()} -->"


def extract_report_marker(body) -> str:
    """从评论正文取首个报告槽位键；无 marker 返回空串。"""
    m = _MARKER_RE.search(str(body or ""))
    return m.group(1) if m else ""


def attach_report_marker(body: str, slot_key: str) -> str:
    """把 marker 追加到正文末尾；已带同一 marker 时保持不变。"""
    _key = str(slot_key or "").strip()
    if not _key:
        return body
    _marker = report_marker(_key)
    if _marker in str(body or ""):
        return body
    return f"{body or ''}\n{_marker}"


def find_report_slot(repo_key: str, slot_key: str) -> dict:
    """读取槽位行；无记录返回 ``{}``。"""
    if not (repo_key and slot_key):
        return {}
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                f"SELECT id, comment_id, status, comment_scope, target_number, "
                f"created_at, updated_at FROM {TABLE} "
                "WHERE repo_key=? AND slot_key=? LIMIT 1",
                (repo_key, slot_key))
            row = c.fetchone()
        if not row:
            return {}
        return {"id": str(row[0] or ""), "comment_id": str(row[1] or ""),
                "status": str(row[2] or ""), "comment_scope": str(row[3] or ""),
                "target_number": str(row[4] or ""),
                "created_at": float(row[5] or 0), "updated_at": float(row[6] or 0),
                "slot_key": slot_key}
    except Exception as exc:  # noqa: BLE001
        log.warning(f"report slot: read failed key={slot_key}: {exc}")
        return {}


def _maybe_purge_stale(interval_seconds: float = _PURGE_INTERVAL_SECONDS) -> None:
    """节流调用过期残留清理，避免每次发布都全表 DELETE。"""
    global _last_purge_at
    now = time.time()
    if now - _last_purge_at < interval_seconds:
        return
    _last_purge_at = now
    purge_stale_report_slot()


def claim_report_slot(repo_key: str, slot_key: str, *, comment_scope: str = "",
                      target_number="", wait_seconds: float = DEFAULT_WAIT_SECONDS,
                      stale_seconds: float = DEFAULT_STALE_PENDING_SECONDS) -> tuple:
    """原子抢占报告槽位，返回 ``(kind, info)``。

    - ``("claimed", {})``：本路获得发布权；
    - ``("published", {comment_id})``：同槽已发布，复用已有评论；
    - ``("in_progress", {})``：同槽正在发布且等待超时（本路不得写上游）；
    - ``("no_key", {})``：无槽位键（放行）；
    - ``("degraded", {})``：台账异常（放行，由派发闸兜底）。

    未绑定 ``pending`` 占位超过 ``stale_seconds`` 视为崩溃残留，本路可接管，
    避免同槽后续发布被永久阻塞。
    """
    if not (repo_key and slot_key):
        return "no_key", {}
    _maybe_purge_stale()
    try:
        _ensure_table()
        now = time.time()
        deadline = time.time() + max(float(wait_seconds or 0), 0.0)
        while True:
            db, lock = _rt_pair()
            with lock:
                c = db.cursor()
                c.execute(
                    f"SELECT comment_id, status, updated_at FROM {TABLE} "
                    "WHERE repo_key=? AND slot_key=? LIMIT 1",
                    (repo_key, slot_key))
                row = c.fetchone()
                if row is None:
                    try:
                        c.execute(
                            f"INSERT INTO {TABLE} "
                            "(id, repo_key, slot_key, comment_scope, target_number, "
                            "comment_id, status, created_at, updated_at) "
                            "VALUES (?,?,?,?,?,?,?,?,?)",
                            (uuid.uuid4().hex, repo_key, slot_key, comment_scope,
                             str(target_number or ""), "", "pending", now, now))
                        db.commit()
                        return "claimed", {}
                    except Exception:  # noqa: BLE001 - 并发同键，下一轮回读
                        try:
                            db.rollback()
                        except Exception:
                            pass
                else:
                    _cid = str(row[0] or "")
                    _status = str(row[1] or "")
                    _updated = float(row[2] or 0)
                    if _cid:
                        return "published", {"comment_id": _cid, "status": _status}
                    _stale = (time.time() - _updated) >= max(float(stale_seconds or 0), 0.0)
                    if _status in ("failed", "released") or _stale:
                        # 上次发布失败未清理 / 崩溃残留 → 条件抢占（updated_at 作
                        # 乐观锁，并发只有一路 rowcount=1）。
                        c.execute(
                            f"UPDATE {TABLE} SET status='pending', updated_at=? "
                            "WHERE repo_key=? AND slot_key=? AND comment_id='' "
                            "AND updated_at=?",
                            (time.time(), repo_key, slot_key, _updated))
                        won = int(getattr(c, "rowcount", 0) or 0) > 0
                        db.commit()
                        if won:
                            return "claimed", {}
            if time.time() >= deadline:
                return "in_progress", {}
            time.sleep(0.05)
    except Exception as exc:  # noqa: BLE001 - 台账异常 fail-open
        log.warning(f"report slot: claim failed (allow): repo={repo_key} "
                    f"key={slot_key}: {exc}")
        return "degraded", {}


def bind_report_slot(repo_key: str, slot_key: str, comment_id,
                     comment_scope: str = "", target_number="") -> bool:
    """把槽位绑定到上游评论 id（发布成功）。"""
    if not (repo_key and slot_key and str(comment_id or "").strip()):
        return False
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                f"UPDATE {TABLE} SET comment_id=?, status='published', "
                "comment_scope=?, target_number=?, updated_at=? "
                "WHERE repo_key=? AND slot_key=?",
                (str(comment_id).strip(), comment_scope or "",
                 str(target_number or ""), time.time(), repo_key, slot_key))
            db.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning(f"report slot: bind failed key={slot_key}: {exc}")
        return False


def release_report_slot(repo_key: str, slot_key: str) -> None:
    """发布失败时删除未绑定的占位，避免后续并发发布被空槽位阻塞。"""
    if not (repo_key and slot_key):
        return
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                f"DELETE FROM {TABLE} WHERE repo_key=? AND slot_key=? "
                "AND comment_id=''", (repo_key, slot_key))
            db.commit()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"report slot: release failed key={slot_key}: {exc}")


def purge_stale_report_slot(retention_seconds: float = DEFAULT_RETENTION_SECONDS) -> int:
    """清理过长未绑定的占位（崩溃残留），返回删除行数。"""
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                f"DELETE FROM {TABLE} WHERE comment_id='' AND created_at<?",
                (time.time() - float(retention_seconds or DEFAULT_RETENTION_SECONDS),))
            n = c.rowcount
            db.commit()
        return int(n or 0)
    except Exception as exc:  # noqa: BLE001
        log.warning(f"report slot: purge failed: {exc}")
        return 0