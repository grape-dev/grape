
from __future__ import annotations

from src.kernel.config import log
from src.kernel.session_manager import db, db_lock

from src.domains.mgmt.schema_ddl import OFFICIAL_SANDBOX_DOMAINS, SANDBOX_CONFIG_DDL

_GUARD_TABLE = "grape_t_engine_sandbox_whitelist"


def ensure_sandbox_config_tables(*, seed: bool = True) -> bool:
    from src.kernel import table_ownership as _own

    if _own.should_skip(_GUARD_TABLE):
        log.info("[DDL_SKIP] 沙箱配置面 6 表：owner 非本进程，跳过")
        return False

    try:
        with db_lock:
            for name, ddl in SANDBOX_CONFIG_DDL:
                db.executescript(ddl.strip() + ";")
            db.commit()
        log.info("沙箱配置面 6 表已确保存在")
    except Exception as e:
        log.warning(f"沙箱配置面建表失败（将在首次读写时暴露）: {e}")
        return False

    if seed:
        try:
            _seed_official_domains()
        except Exception as e:
            log.warning(f"沙箱官方域名 seed 失败: {e}")
    return True


def _seed_official_domains() -> None:
    from src.kernel.sandbox_uid import new_row_uid

    with db_lock:
        cur = db.cursor()
        cur.execute("SELECT COUNT(1) FROM grape_t_engine_sandbox_whitelist")
        row = cur.fetchone()
        count = (row[0] if row else 0) or 0
        if count:
            log.info(
                "grape_t_engine_sandbox_whitelist 已有 %s 行，跳过 seed（不覆盖运营改动）", count
            )
            return
        for domain, method, path_prefix, scheme, port in OFFICIAL_SANDBOX_DOMAINS:
            db.execute(
                "INSERT OR IGNORE INTO grape_t_engine_sandbox_whitelist "
                "(id, backend_name, domain, method, path_prefix, scheme, port) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (new_row_uid(), "*", domain, method, path_prefix, scheme, port),
            )
        db.commit()
    log.info("Seeded grape_t_engine_sandbox_whitelist: %s official domains", len(OFFICIAL_SANDBOX_DOMAINS))
