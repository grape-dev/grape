from __future__ import annotations

#: 列清单复用 runtime 域列迁移模块的单一来源（QA：三处重复易漂移）。
from .skill_detail_tables import SKILL_CLASSIFICATION_COLUMNS

#: 种子显式 id（一级 = 1000+order）：it-rd=1001 / operations=1002 / other=1010。
#: 单一真源在 src/kernel/category.py（mgmt 侧停用判定引用同一常量，api 层
#: 启动校验同样引用；跨域共享走 kernel，不直接 import mgmt 模块）。
from src.kernel.category import KEEP_L1_IDS


def collapse_skill_categories() -> None:
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        marks = ",".join(str(i) for i in KEEP_L1_IDS)
        # 指向被删一级的 skill 行归入 1010（其他）；指向保留一级 / 0 的不动。
        # 列由基线迁移 202611210001（runtime 域）保证存在。
        c.execute(
            f"UPDATE skill SET cat_l1_id=1010 "
            f"WHERE cat_l1_id<>0 AND cat_l1_id NOT IN ({marks})")
        c.execute("UPDATE skill SET category_id=0 WHERE category_id<>0")
        db.commit()


def verify_skill_category_collapse(conn=None) -> None:
    if conn is None:
        from src.kernel.session_manager import db as conn
    c = conn.cursor()
    rows = c.execute("PRAGMA table_info(skill)").fetchall()
    cols = {r[1] for r in rows or []}
    missing = [col for col in SKILL_CLASSIFICATION_COLUMNS if col not in cols]
    if missing:
        raise RuntimeError(
            f"skill 缺分类列 {missing}（分类列迁移未到位；不盖章，下次启动重试）")
    marks = ",".join(str(i) for i in KEEP_L1_IDS)
    stale = c.execute(
        f"SELECT COUNT(*) FROM skill WHERE cat_l1_id<>0 AND cat_l1_id NOT IN ({marks})"
    ).fetchone()
    if stale and int(stale[0] or 0) > 0:
        raise RuntimeError(
            f"skill 仍有 {int(stale[0])} 行挂在已删除一级分类"
            "（收敛未生效；不盖章，下次启动重试）")


MIGRATION = {
    "version": "202611210003",
    "name": "category-collapse-three-domains-runtime",
    "kind": "safe",
    "fn": collapse_skill_categories,
    "domains": ("runtime",),
    "post_check": verify_skill_category_collapse,
}
