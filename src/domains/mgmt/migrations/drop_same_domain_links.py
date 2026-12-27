from __future__ import annotations


def drop_same_domain_links() -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM grape_t_channel_repo_link"
                  " WHERE oauth_provider = repo_provider")
        n = (c.fetchone() or [0])[0]
        if n:
            c.execute("DELETE FROM grape_t_channel_repo_link WHERE oauth_provider = repo_provider")
        db.commit()
    log.info(f"202611170033 清理同域配对关系行 {n} 条（同域由运行时隐式提供）")


MIGRATION = {
    "version": "202611170033",
    "name": "drop-same-domain-channel-links",
    "kind": "backfill",
    "fn": drop_same_domain_links,
    "domains": ("mgmt",),
}
