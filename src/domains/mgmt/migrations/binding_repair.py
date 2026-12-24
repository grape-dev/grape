"""binding_repair：binding 状态归一 + 同构/唯一约束 + scan 租约（202612230007）。

合并自 202612180004（engines/probe 同构 + binding 唯一 + scan 租约）与
202612180005（binding status 归一）：

- ``grape_t_engine_template_binding.status`` 空值统一为 ``active``（存量上报
  handler 曾写空串，列表按 active 过滤会漏行）。
- engines/probe 同构：``engines`` 归一为引擎名数组，``probe_status`` 与发布门禁
  同构（engines 非空才 ok，空则 pending）。
- 唯一约束：binding 三元组 ``(provider_id, engine_type, template_id)`` 与模板
  ``(provider_id, template_id)``；建前先按 ``MAX(id)`` 清重复，**两表同一口径**：
  去重集合 / 唯一索引 / post_check 都不给空 ``template_id`` 开例外（MySQL 普通
  唯一索引无法「部分索引」，任何一处例外都会让另外两处永远对不上）。
- scan 租约：``locked_until`` 由 scan 台账并入 worker_jobs（列常量定义在
  ``worker_core``，避免两处 DDL 漂移）。

幂等：条件 UPDATE + ``CREATE UNIQUE INDEX IF NOT EXISTS``；建索引只吞 1061
（Duplicate key name = 索引已存在，幂等放行）。1062（Duplicate entry = 去重没
收敛）必须显式报冲突键并中断迁移——既不静默跳过、也不把重复数据留在库里。
"""
from __future__ import annotations

import json
import logging

from src.domains.mgmt.migrations.worker_core import LEASE_COLUMNS, WORKER_JOBS

log = logging.getLogger(__name__)

TEMPLATES = "grape_t_sandbox_templates"
BINDINGS = "grape_t_engine_template_binding"

UNIQUE_INDEXES = (
    ("uq_engine_template_binding", BINDINGS,
     "CREATE UNIQUE INDEX IF NOT EXISTS uq_engine_template_binding "
     f"ON {BINDINGS}(provider_id, engine_type, template_id)"),
    ("uq_sandbox_template_provider_template", TEMPLATES,
     "CREATE UNIQUE INDEX IF NOT EXISTS uq_sandbox_template_provider_template "
     f"ON {TEMPLATES}(provider_id, template_id)"),
)

# 建唯一索引前清重复：同 (provider_id, template_id) 只留 MAX(id)。
# MySQL 禁止 DELETE 子查询直接引用目标表（1093），故包一层派生表。
_DEDUPE_TEMPLATES = (
    f"DELETE FROM {TEMPLATES} WHERE id NOT IN ("
    f"SELECT id FROM (SELECT MAX(id) AS id FROM {TEMPLATES} "
    "GROUP BY provider_id, template_id) x)"
)

# binding 三元组同一口径：同 (provider_id, engine_type, template_id) 只留 MAX(id)。
_DEDUPE_BINDINGS = (
    f"DELETE FROM {BINDINGS} WHERE id NOT IN ("
    f"SELECT id FROM (SELECT MAX(id) AS id FROM {BINDINGS} "
    "GROUP BY provider_id, engine_type, template_id) x)"
)

# 模板去重会删掉重复行，而 binding.template_id 锚的就是 templates.id：顺手清理
# 悬空绑定（否则唯一索引建好了，claim/列表仍会读到指向不存在模板的幽灵行）。
_DEDUPE_DANGLING_BINDINGS = (
    f"DELETE FROM {BINDINGS} WHERE template_id<>'' AND template_id NOT IN "
    f"(SELECT id FROM {TEMPLATES})"
)


def _error_code(exc) -> int:
    """异常里的 MySQL errno（pymysql/mysql-connector 放 args[0]；取不到 → 0）。"""
    for arg in getattr(exc, "args", ()) or ():
        if isinstance(arg, int) and not isinstance(arg, bool):
            return arg
    return 0


def create_unique_index(c, name: str, ddl: str) -> None:
    """建唯一索引：只吞 1061，1062 显式报冲突键（去重未收敛必须红，不盖章）。"""
    try:
        c.execute(ddl)
        return
    except Exception as exc:  # noqa: BLE001 - 只按错误码/驱动原文分流，其余原样抛
        code = _error_code(exc)
        msg = str(exc)
        low = msg.lower()
        if code == 1061 or "duplicate key name" in low:
            # 索引已存在：CREATE ... IF NOT EXISTS 在旧 MySQL/并发启动下的等价态。
            return
        if code == 1062 or "duplicate entry" in low or "unique constraint failed" in low:
            raise RuntimeError(
                f"202612230007 唯一索引 {name} 建失败：仍有重复键（1062 Duplicate entry），"
                f"去重未收敛，拒绝盖章。detail={msg}") from exc
        raise


def _engine_names(raw: str) -> list[str]:
    try:
        items = json.loads(raw) if raw else []
    except Exception:  # noqa: BLE001 - 脏 JSON 视为无引擎
        return []
    out = []
    for item in items:
        name = item.get("engine") if isinstance(item, dict) else item
        name = (name or "").strip()
        if name and name not in out:
            out.append(name)
    return out


def ensure_binding_repair(conn=None) -> None:
    from src.kernel.ddl_safety import ensure_column
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        # scan 租约列（合并自 scan_jobs.locked_until）
        for col, ddl in LEASE_COLUMNS:
            ensure_column(c, WORKER_JOBS, col, ddl, allow_copy=True, strict=True,
                          raise_on_guard=True)

        c.execute(f"UPDATE {BINDINGS} SET status='active' "
                  "WHERE status IS NULL OR status=''")

        c.execute(f"SELECT id, engines, probe_status FROM {TEMPLATES}")
        for row in c.fetchall():
            names = _engine_names(row[1])
            status = str(row[2] or "")
            # 与发布门禁同构：只有 engines 非空才允许 ok；空 engines 一律 pending。
            if names:
                if status in ("", "pending"):
                    status = "ok"
            elif status == "ok":
                status = "pending"
            c.execute(f"UPDATE {TEMPLATES} SET engines=?, probe_status=? WHERE id=?",
                      (json.dumps(names, ensure_ascii=False), status, row[0]))

        # 唯一约束建前清重复（两表同一 MAX(id) 口径），再清模板去重留下的悬空绑定。
        c.execute(_DEDUPE_TEMPLATES)
        c.execute(_DEDUPE_DANGLING_BINDINGS)
        c.execute(_DEDUPE_BINDINGS)
        for _name, _table, ddl in UNIQUE_INDEXES:
            create_unique_index(c, _name, ddl)
        conn.commit()


def _index_names(cursor, table: str) -> set:
    """表上的索引名集合：SQLite 走 PRAGMA，MySQL 走 information_schema。"""
    from src.kernel.mysql_compat import get_db_backend

    if get_db_backend() == "mysql":
        cursor.execute(
            "SELECT DISTINCT index_name FROM information_schema.statistics "
            "WHERE table_schema=DATABASE() AND table_name=?", (table,))
        return {str(r[0]) for r in (cursor.fetchall() or [])}
    rows = cursor.execute(f"PRAGMA index_list({table})").fetchall() or []
    return {str(r[1]) for r in rows}


def verify_binding_repair(conn=None) -> None:
    from src.kernel.ddl_safety import table_columns
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    c = conn.cursor()
    if "locked_until" not in set(table_columns(c, WORKER_JOBS)):
        raise RuntimeError(f"202612230007 post_check 未收敛：{WORKER_JOBS} 缺 locked_until")
    c.execute(f"SELECT COUNT(*) FROM {BINDINGS} WHERE status IS NULL OR status=''")
    if int((c.fetchone() or [0])[0] or 0) > 0:
        raise RuntimeError(f"202612230007 post_check 失败：{BINDINGS} 仍有空 status")
    c.execute(f"SELECT COUNT(*) FROM (SELECT provider_id, engine_type, template_id "
              f"FROM {BINDINGS} GROUP BY provider_id, engine_type, template_id "
              "HAVING COUNT(*)>1) x")
    if int((c.fetchone() or [0])[0] or 0) > 0:
        raise RuntimeError(f"202612230007 post_check 失败：{BINDINGS} 仍有重复行")
    # 模板侧与去重/唯一索引同口径：不排除空 template_id（空值也参与去重）。
    c.execute(f"SELECT COUNT(*) FROM (SELECT provider_id, template_id "
              f"FROM {TEMPLATES} GROUP BY provider_id, template_id HAVING COUNT(*)>1) x")
    if int((c.fetchone() or [0])[0] or 0) > 0:
        raise RuntimeError(f"202612230007 post_check 失败：{TEMPLATES} 仍有重复行")
    missing = [name for name, table, _ddl in UNIQUE_INDEXES
               if name not in _index_names(c, table)]
    if missing:
        raise RuntimeError(f"202612230007 post_check 未收敛：缺唯一索引 {missing}")


MIGRATION = {
    "version": "202612230007",
    "name": "binding-repair-status-unique-lease",
    "kind": "backfill",
    "fn": ensure_binding_repair,
    "domains": ("mgmt",),
    "post_check": verify_binding_repair,
}