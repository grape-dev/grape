from __future__ import annotations

ORG_REPO_COLUMN_DDL = (
    ("org_repo_provider", "TEXT"),
    ("org_repo_owner", "TEXT"),
    ("org_repo_name", "TEXT"),
    ("org_repo_path", "TEXT"),
    ("org_repo_private", "INTEGER DEFAULT 1"),
)


def ensure_org_repo_create_columns(conn=None) -> None:
    from contextlib import nullcontext

    from src.kernel.ddl_safety import ensure_column
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with (db_lock if conn is db else nullcontext()):
        c = conn.cursor()
        for name, ddl in ORG_REPO_COLUMN_DDL:
            ensure_column(c, "organization", name, ddl,
                          allow_copy=True, strict=True, raise_on_guard=True)
        conn.commit()


def verify_org_repo_create_columns(conn=None) -> list:
    from src.kernel.ddl_safety import table_columns
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    c = conn.cursor()
    present = set(table_columns(c, "organization"))
    if not present:
        raise RuntimeError(
            "organization 表/列缺失（仓库创建选项列后置校验失败）：表不存在")
    missing = [name for name, _ in ORG_REPO_COLUMN_DDL if name not in present]
    if missing:
        raise RuntimeError(
            f"organization 表/列缺失（仓库创建选项列后置校验失败）：缺列 {missing}")
    return []
