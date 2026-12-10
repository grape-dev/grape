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
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        c.execute(f"UPDATE {TABLE} SET stage=? WHERE {BACKFILL_WHERE}", (SYNTHETIC_STAGE,))
        conn.commit()


def verify_synthetic_stage(conn=None) -> None:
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
