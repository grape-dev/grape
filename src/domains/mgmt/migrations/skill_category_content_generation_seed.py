from __future__ import annotations

SEED_NAME = "内容生成"
SEED_SLUG = "content-generation"
SEED_ICON = "✍️"
SEED_ORDER_NUM = 16


def seed_content_generation_category(conn=None) -> None:
    from src.domains.mgmt.migrations_ddl import INSERT_IGNORE_SKILL_CATEGORY
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        c.execute(INSERT_IGNORE_SKILL_CATEGORY,
                  (SEED_NAME, SEED_SLUG, SEED_ICON, SEED_ORDER_NUM))
        cur = c.execute(
            "UPDATE skill_category SET is_active=1 WHERE slug=? AND is_active<>1",
            (SEED_SLUG,))
        conn.commit()
        log.info(f"202611250008 skill_category 补种 {SEED_SLUG} 完成"
                 f"（本次启用 {getattr(cur, 'rowcount', 0)} 行）")


def verify_content_generation_category(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    c = conn.cursor()
    row = c.execute("SELECT id, is_active FROM skill_category WHERE slug=?",
                    (SEED_SLUG,)).fetchone()
    problems: list = []
    if row is None:
        problems.append(f"skill_category 缺 slug={SEED_SLUG} 的种子行")
    elif int(row[1] or 0) != 1:
        problems.append(f"slug={SEED_SLUG} 行未启用（is_active={row[1]}），"
                        "同步侧仍会判未命中")
    if problems:
        raise RuntimeError(
            "202611250008 post_check 未收敛: " + "; ".join(problems))
    log.info(f"202611250008 post_check 通过：{SEED_SLUG} 行在位且启用")


MIGRATION = {
    "version": "202611250008",
    "name": "skill-category-seed-content-generation",
    "kind": "backfill",
    "fn": seed_content_generation_category,
    "domains": ("mgmt",),
    "post_check": verify_content_generation_category,
}
