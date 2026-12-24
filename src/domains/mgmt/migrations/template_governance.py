"""template_governance：模板治理列 + 证据列 + template_uid 回填（202612230005）。

合并自 202612180003（probe 证据列）、202612180007（template_uid 回填）、
202612180009（source_status 模板源状态）与 202612220003 的
``provider_config.template_governance`` 列。

口径（docs/design/global-workers.md §10.23）：
- 平台模板是源、Grape 模板行是缓存：``source_status``（ready/failed/missing/unknown）
  表达平台侧事实；``review_status`` 仍管本地治理，两者不合成一个字段。
- Probe 证据列（``probe_status``/``probe_error``/``last_probe_at``）由 Worker probe
  回报写入；已有 engines 的存量模板视为已验证，避免上线后 publish 被新校验挡住。
- ``template_uid`` 是 Runtime 引擎身份锚的稳定分量；NULL 会退回 worker 上报的四段名，
  Provider/凭据改名后会产生重复 Runtime 行，故一次性回填。

幂等：ensure_column + 条件 UPDATE，可重跑；失败即抛不盖章。
"""
from __future__ import annotations

TEMPLATES = "grape_t_sandbox_templates"
PROVIDER_CONFIG = "grape_t_sandbox_provider_config"

PROVIDER_COLUMNS = (
    ("template_governance", "VARCHAR(16) NOT NULL DEFAULT 'legacy'"),
)

TEMPLATE_PROBE_COLUMNS = (
    ("probe_status", "VARCHAR(16) NOT NULL DEFAULT 'pending'"),
    ("probe_error", "VARCHAR(512) DEFAULT ''"),
    ("last_probe_at", "VARCHAR(64) DEFAULT ''"),
)

TEMPLATE_SOURCE_COLUMNS = (
    ("source_status", "VARCHAR(16) NOT NULL DEFAULT 'unknown'"),
    ("last_seen_at", "VARCHAR(64) DEFAULT ''"),
    ("source_checked_at", "VARCHAR(64) DEFAULT ''"),
    ("missing_since", "VARCHAR(64) DEFAULT ''"),
)

TEMPLATE_UID_COLUMN = (("template_uid", "VARCHAR(36) DEFAULT NULL"),)


def ensure_template_governance(conn=None) -> None:
    """幂等补列 + 存量回填（probe/source/template_uid）。"""
    from src.kernel.ddl_safety import ensure_column
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        for col, ddl in PROVIDER_COLUMNS:
            ensure_column(c, PROVIDER_CONFIG, col, ddl,
                          allow_copy=True, strict=True, raise_on_guard=True)
        for col, ddl in (TEMPLATE_PROBE_COLUMNS + TEMPLATE_SOURCE_COLUMNS
                         + TEMPLATE_UID_COLUMN):
            ensure_column(c, TEMPLATES, col, ddl,
                          allow_copy=True, strict=True, raise_on_guard=True)

        # 存量模板：engines 非空视为已通过 probe（与发布门禁同构）。
        c.execute("UPDATE grape_t_sandbox_templates SET probe_status='ok' "
                  "WHERE (probe_status IS NULL OR probe_status='' OR probe_status='pending') "
                  "AND engines IS NOT NULL AND engines NOT IN ('', '[]')")
        # 源状态初始归类：成功探明 → ready，失败 → failed，其余 unknown。
        c.execute("UPDATE grape_t_sandbox_templates SET source_status='ready' "
                  "WHERE source_status='unknown' AND probe_status='ok'")
        c.execute("UPDATE grape_t_sandbox_templates SET source_status='failed' "
                  "WHERE source_status='unknown' AND probe_status='failed'")
        conn.commit()

    # template_uid 回填（逐行 uid；幂等：只补空值）。
    from src.kernel.sandbox_uid import new_row_uid

    c = conn.cursor()
    c.execute(f"SELECT id FROM {TEMPLATES} "
              "WHERE template_uid IS NULL OR template_uid=''")
    rows = list(c.fetchall() or [])
    if rows:
        with db_lock:
            c = conn.cursor()
            for (tid,) in rows:
                c.execute(f"UPDATE {TEMPLATES} SET template_uid=? WHERE id=?",
                          (new_row_uid(), tid))
            conn.commit()


def verify_template_governance(conn=None) -> None:
    from src.kernel.ddl_safety import table_columns
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    c = conn.cursor()
    missing = [col for col, _ddl in PROVIDER_COLUMNS
               if col not in set(table_columns(c, PROVIDER_CONFIG))]
    missing += [col for col, _ddl in (TEMPLATE_PROBE_COLUMNS + TEMPLATE_SOURCE_COLUMNS
                                      + TEMPLATE_UID_COLUMN)
                if col not in set(table_columns(c, TEMPLATES))]
    if missing:
        raise RuntimeError(f"202612230005 post_check 未收敛：缺列 {missing}")
    c.execute(f"SELECT COUNT(*) FROM {TEMPLATES} "
              "WHERE template_uid IS NULL OR template_uid=''")
    n = int((c.fetchone() or [0])[0] or 0)
    if n:
        raise RuntimeError(f"202612230005 post_check 未收敛：{n} 个 template_uid 为空")


MIGRATION = {
    "version": "202612230005",
    "name": "template-governance-columns-and-uid",
    "kind": "backfill",
    "fn": ensure_template_governance,
    "domains": ("mgmt",),
    "post_check": verify_template_governance,
}