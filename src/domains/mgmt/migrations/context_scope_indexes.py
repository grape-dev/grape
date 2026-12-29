from __future__ import annotations

INDEXES = (
    ("org_member", "idx_org_member_user",
     "CREATE INDEX IF NOT EXISTS idx_org_member_user ON org_member (user_id)"),
    ("managed_repos", "idx_managed_repos_org",
     "CREATE INDEX IF NOT EXISTS idx_managed_repos_org ON managed_repos (org_id)"),
    ("managed_repos", "idx_managed_repos_host_user",
     "CREATE INDEX IF NOT EXISTS idx_managed_repos_host_user "
     "ON managed_repos (host_user_id)"),
    ("grape_t_org_repo_map", "idx_org_repo_map_repo",
     "CREATE INDEX IF NOT EXISTS idx_org_repo_map_repo "
     "ON grape_t_org_repo_map (repo_key)"),
)


def _index_present(c, table: str, name: str) -> bool:
    from src.kernel.mysql_compat import get_db_backend

    if get_db_backend() == "mysql":
        c.execute(
            "SELECT COUNT(*) FROM information_schema.statistics "
            "WHERE table_schema=DATABASE() AND table_name=%s AND index_name=%s",
            (table, name))
        row = c.fetchone()
        return bool(row and int(row[0] or 0) > 0)
    c.execute("SELECT name FROM sqlite_master WHERE type='index' AND name=?", (name,))
    return c.fetchone() is not None


def ensure_context_scope_indexes() -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_exists
    from src.kernel.owner_db import db_pair

    db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        for table, name, ddl in INDEXES:
            if not table_exists(c, table):
                continue
            if not _index_present(c, table, name):
                c.execute(ddl)
        db.commit()
    log.info("202612290004: context scope discovery indexes ensured")


def verify_context_scope_indexes() -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import table_exists
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("mgmt")
    c = db.cursor()
    missing: list[str] = []
    for table, name, _ddl in INDEXES:
        if not table_exists(c, table):
            continue
        if not _index_present(c, table, name):
            missing.append(f"{table}.{name}")
    if missing:
        raise RuntimeError(
            f"202612290004 post_check 未收敛：缺索引 {missing}（不盖章，下次启动重试）")
    log.info("202612290004 post_check 通过：context 发现索引在位")


MIGRATION = {
    "version": "202612290004",
    "name": "context-scope-discovery-indexes",
    "kind": "safe",
    "fn": ensure_context_scope_indexes,
    "domains": ("mgmt",),
    "post_check": verify_context_scope_indexes,
}
