from __future__ import annotations

NEW_L2_SLUG = "it-rd-grape-platform"
NEW_L2_PARENT_SLUG = "it-rd"


def seed_dict_and_retire_legacy(conn=None) -> None:
    from src.domains.mgmt.user.db import seed_category_dict
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    seed_category_dict()
    with db_lock:
        c = conn.cursor()
        cur = c.execute("UPDATE skill_category SET is_active=0 WHERE is_active=1")
        conn.commit()
        log.info(f"202611230001 skill_category 停用重申 "
                 f"{getattr(cur, 'rowcount', 0)} 行（is_active=0，可逆）")


def verify_dict_cutover(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.session_manager import db

    if conn is None:
        conn = db
    c = conn.cursor()
    seed_hit = int(c.execute(
        "SELECT COUNT(*) FROM grape_t_category_dict "
        "WHERE slug=? AND parent_id=(SELECT id FROM grape_t_category_dict WHERE slug=?)",
        (NEW_L2_SLUG, NEW_L2_PARENT_SLUG)).fetchone()[0] or 0)
    active_legacy = int(c.execute(
        "SELECT COUNT(*) FROM skill_category WHERE is_active=1").fetchone()[0] or 0)
    problems: list = []
    if not seed_hit:
        problems.append("grape_t_category_dict 缺二级「grape平台应用」种子行"
                        f"（slug={NEW_L2_SLUG}）")
    if active_legacy:
        problems.append(f"老 skill_category 仍有 {active_legacy} 行 is_active=1")
    if problems:
        raise RuntimeError(
            "202611230001 post_check 未收敛: " + "; ".join(problems))
    log.info("202611230001 post_check 通过：种子行在位、老分类全停用")


MIGRATION = {
    "version": "202611230001",
    "name": "skill-category-cutover-dict-seed",
    "kind": "backfill",
    "fn": seed_dict_and_retire_legacy,
    "domains": ("mgmt",),
    "post_check": verify_dict_cutover,
}
