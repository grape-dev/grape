from __future__ import annotations

TABLE = "issue"
COLUMNS = (
    ("skip_terminal_sre", "INTEGER NOT NULL DEFAULT 0"),
)


def _columns_of(c) -> set:
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, TABLE))


def _assert_owner_base_table(c) -> None:
    from src.api import db_setup as ds

    if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
        raise ds._NonOwnerObject(
            f"{TABLE} 不在本库或是视图（非 owner 域），skip_terminal_sre 由 runtime 库补齐")


def add_issue_skip_terminal_sre(conn=None) -> None:
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        _assert_owner_base_table(c)
        for col, ddl in COLUMNS:
            ds._ensure_column(c, TABLE, col, ddl, strict=True,
                              allow_copy=True, raise_on_guard=True)
        conn.commit()


def verify_issue_skip_terminal_sre(conn=None) -> None:
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    c = conn.cursor()
    _assert_owner_base_table(c)
    present = _columns_of(c)
    missing = [col for col, _ddl in COLUMNS if col not in present]
    if missing:
        raise RuntimeError(
            f"202611270003 post_check 未收敛：{TABLE} 缺列 {missing}（不盖章，下次启动重试）")


MIGRATION = {
    "version": "202611270003",
    "name": "org-dispatch-issue-skip-terminal-sre",
    "kind": "safe",
    "fn": add_issue_skip_terminal_sre,
    "domains": ("runtime",),
    "post_check": verify_issue_skip_terminal_sre,
}
