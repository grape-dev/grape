from __future__ import annotations

from src.kernel.category import KEEP_L1_IDS

KEEP_L1_SLUGS = ("it-rd", "operations", "other")


def collapse_category_dict() -> None:
    from src.kernel.session_manager import db, db_lock
    from src.kernel.config import log

    with db_lock:
        c = db.cursor()
        rows = c.execute(
            "SELECT id, slug FROM grape_t_category_dict WHERE level=1").fetchall()
        drop_ids = []
        for rid, slug in rows or []:
            rid = int(rid or 0)
            if (slug or "") not in KEEP_L1_SLUGS:
                drop_ids.append(rid)
        if drop_ids:
            marks = ",".join("?" for _ in drop_ids)
            c.execute(
                f"UPDATE grape_t_category_dict SET is_active=0 "
                f"WHERE parent_id IN ({marks})", tuple(drop_ids))
            c.execute(
                f"UPDATE grape_t_category_dict SET is_active=0 "
                f"WHERE id IN ({marks})", tuple(drop_ids))
            try:
                c.execute(
                    f"UPDATE scene_market SET cat_l1_id=1010 "
                    f"WHERE cat_l1_id IN ({marks})", tuple(drop_ids))
            except Exception as exc:
                log.warning(f"202611210002 remap scene_market.cat_l1_id failed: {exc}")
        c.execute("UPDATE skill_category SET is_active=0 WHERE is_active=1")
        db.commit()


def verify_category_collapse(conn=None) -> list:
    if conn is None:
        from src.kernel.session_manager import db as conn
    c = conn.cursor()
    try:
        rows = c.execute(
            "SELECT id FROM grape_t_category_dict "
            "WHERE level=1 AND is_active=1").fetchall()
    except Exception as exc:
        raise RuntimeError(
            f"grape_t_category_dict 一级活跃校验失败（表/列缺失）: {exc}") from exc
    ids = sorted(int(r[0] or 0) for r in rows or [])
    if ids != list(KEEP_L1_IDS):
        raise RuntimeError(
            f"分类收敛未到位：一级活跃 id={ids}，期望 {list(KEEP_L1_IDS)}"
            "（不盖章，下次启动重试）")
    return ids


MIGRATION = {
    "version": "202611210002",
    "name": "category-collapse-three-domains-mgmt",
    "kind": "safe",
    "fn": collapse_category_dict,
    "domains": ("mgmt",),
    "post_check": verify_category_collapse,
}
