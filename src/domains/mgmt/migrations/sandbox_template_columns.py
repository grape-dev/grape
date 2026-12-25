"""sandbox_template_columns：模板治理三列补齐与删除/解绑保护表（202612250008）。

存量库缺少 ``source`` / ``review_status`` / ``visibility`` 三列时，
``/api/settings/sandbox-templates`` 会因 ``Unknown column 't.review_status'`` 返回 500。
本迁移以 ``ensure_column`` 幂等补齐三列，并创建删除墓碑与绑定抑制记录表；
post_check 缺列/缺表即抛，不盖章。

已盖章的 202612230005 不改，本迁移使用更大版本号。
202612250002 曾被 IM 通知偏好表占用，后续 dev 又占用 202612250006/007（llm-broker nodes），本迁移 renumber 到 202612250008。
"""
from __future__ import annotations

from src.domains.mgmt.schema_ddl import SANDBOX_CONFIG_DDL
from src.kernel.ddl_safety import table_columns, table_exists

TEMPLATES = "grape_t_sandbox_templates"
NEW_TABLES = (
    "grape_t_sandbox_template_tombstones",
    "grape_t_engine_template_binding_suppressions",
)

TEMPLATE_COLUMNS = (
    ("source", "VARCHAR(16) NOT NULL DEFAULT 'manual'"),
    ("review_status", "VARCHAR(16) NOT NULL DEFAULT 'published'"),
    ("visibility", "VARCHAR(16) NOT NULL DEFAULT 'global'"),
)

_NEW_TABLE_DDL = {name: ddl for name, ddl in SANDBOX_CONFIG_DDL if name in NEW_TABLES}


def ensure_sandbox_template_columns(conn=None) -> None:
    from src.kernel.ddl_safety import ensure_column
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    c = conn.cursor()
    for col, ddl in TEMPLATE_COLUMNS:
        ensure_column(c, TEMPLATES, col, ddl, allow_copy=True, strict=True,
                      raise_on_guard=True)
    for name in NEW_TABLES:
        c.execute(_NEW_TABLE_DDL[name])
    conn.commit()


def verify_sandbox_template_columns(conn=None) -> None:
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    c = conn.cursor()
    present = set(table_columns(c, TEMPLATES))
    missing = [col for col, _ddl in TEMPLATE_COLUMNS if col not in present]
    if missing:
        raise RuntimeError(f"202612250008 post_check 未收敛：{TEMPLATES} 缺列 {missing}")
    missing_tables = [name for name in NEW_TABLES if not table_exists(c, name)]
    if missing_tables:
        raise RuntimeError(f"202612250008 post_check 未收敛：缺表 {missing_tables}")


MIGRATION = {
    "version": "202612250008",
    "name": "sandbox-template-governance-columns-and-guards",
    "kind": "safe",
    "fn": ensure_sandbox_template_columns,
    "domains": ("mgmt",),
    "post_check": verify_sandbox_template_columns,
}
