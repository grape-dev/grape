"""Issue #4354：assignee/PR 订阅合成卡 `stage` 回填（迁移 202611260006）。

背景：`issue` 表 `stage` 由后加列产生、无有效默认值，assignee/PR 订阅合成卡
（`issue_number=0`）两处建档 INSERT 未写 `stage` → 落 NULL；`/mine` 出口对
空 stage 逐行归一 `vod` 并打 WARNING（3 行 × ~80 请求/小时 ≈ 244 条/h）。

本迁移只做**存量数据口径修正**：把 `issue_number='0'` 且 stage 不是
`synthetic/pr` 的行统一置为 `synthetic/pr`。基线 #4356 的
`issue_stage_backfill`（202611250010）会把 0 号空行先回填成 `vod`，本条
（版本号更大、后执行）负责再收敛成合成卡专用阶段，避免列表出口把订阅卡
展示成真实 VOD 单；新增建档路径已显式写 stage，不再依赖 DB 默认值。迁移
幂等可重入（同一 UPDATE 重复执行结果不变），与 #3055 的 `pr:<id>` 改写顺序
无关（本迁移只匹配 0 号行，改写后的 `pr:` 行由出口合成判定识别）。

归属：`issue` 归 runtime（configs/table_ownership.json），补数实现住本域
migrations 下；注册由 `src/api/db_setup.py` 引导器做（register_migration）。
失败语义：抛错即不盖章，下次启动重试；post_check 断言无残留才盖章。
"""
from __future__ import annotations

from src.kernel.issue_ident import SYNTHETIC_CARD_STAGE

TABLE = "issue"
SYNTHETIC_STAGE = SYNTHETIC_CARD_STAGE
# 谓词口径 = src/kernel/issue_ident.is_synthetic_card_ident 的 0 号分支（单一来源）。
# 必须写 `issue_number='0'`：MySQL 的 VARCHAR 列与整数 0 比较会把非数字 ident
# （'IKW28R' → 0）一并命中，误杀真实 ident 行（Issue #3055 同款教训）。
# 基线 #4356 的 issue_stage_backfill（202611250010，先执行）会把 0 号空行回填成
# `vod`；本迁移版本更大、后执行，故谓词再纳入 `stage <> 'synthetic/pr'`，把它收敛
# 回合成卡专用阶段。
BACKFILL_WHERE = "issue_number='0' AND (stage IS NULL OR TRIM(stage)='' OR stage <> 'synthetic/pr')"


def backfill_synthetic_stage(conn=None) -> None:
    """幂等回填 `issue_number='0'` 合成卡的 stage 为 `synthetic/pr`。"""
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        c.execute(f"UPDATE {TABLE} SET stage=? WHERE {BACKFILL_WHERE}", (SYNTHETIC_STAGE,))
        conn.commit()


def verify_synthetic_stage(conn=None) -> None:
    """后置校验：0 号行 stage 全部为 `synthetic/pr` 才盖章。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        c.execute(f"SELECT COUNT(*) FROM {TABLE} WHERE {BACKFILL_WHERE}")
        row = c.fetchone()
    remaining = int((row or [0])[0] or 0)
    if remaining:
        raise RuntimeError(
            f"202611260006 post_check 未收敛：{TABLE} 仍有 {remaining} 行 0 号非 synthetic/pr"
            "（不盖章，下次启动重试）")
    log.info("202611260006 post_check 通过：合成卡 stage 已回填 synthetic/pr")


MIGRATION = {
    "version": "202611260006",
    "name": "issue4354-synthetic-stage-backfill",
    "kind": "safe",
    "fn": backfill_synthetic_stage,
    "domains": ("runtime",),
    "post_check": verify_synthetic_stage,
}
