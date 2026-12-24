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

        c.execute("UPDATE grape_t_sandbox_templates SET probe_status='ok' "
                  "WHERE (probe_status IS NULL OR probe_status='' OR probe_status='pending') "
                  "AND engines IS NOT NULL AND engines NOT IN ('', '[]')")
        c.execute("UPDATE grape_t_sandbox_templates SET source_status='ready' "
                  "WHERE source_status='unknown' AND probe_status='ok'")
        c.execute("UPDATE grape_t_sandbox_templates SET source_status='failed' "
                  "WHERE source_status='unknown' AND probe_status='failed'")
        conn.commit()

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
