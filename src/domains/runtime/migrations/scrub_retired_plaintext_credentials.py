"""退役凭据列清理（幂等）：把**活表**的已退役列里的明文凭据清空。

适用范围（只此一处）：
- ``agent_tasks.repo_gitcode_token``：D101 已把该列退役（``event_pipeline`` /
  ``scheduler`` / ``chat`` 写入口全部写 ``""``，注释「行值退役恒空，claim 现取」）；
  claim 侧 ``service.claim()`` 在列值为空时 ``task["repo_gitcode_token"] = _get_task_token(task)``
  现取注入（service.py:3578），列非空时才做过期检查。→ 清空后由 claim 现取，行为不变。
  （2026-12-19 补齐：VOD IM 路径此前仍在往 task 行写 token，已改为恒空。）

不做什么（语义边界）：**死表不写**。``user_accounts``（D32 后零读零写）与
``repo_platform_tokens``（全仓零引用）里的明文凭据属于死表问题，正确形态是整表退役
（``mgmt.migrations.dead_table_retirement.drop_dead_tables``，需人工备份后执行），不是对死表做 UPDATE。

拓扑注意：``agent_tasks`` 归 runtime 域，本迁移只登记 ``runtime``；三库部署下由 runtime
进程在基表上执行，非归属库（mgmt/insight 的视图）不参与，避免对视图 UPDATE 产生假成功。

幂等：只处理非空值；重复执行零写入。dry_run=True 只统计。真实数据库错误继续上抛，
由迁移执行器留待下次启动重试，不得吞掉后盖章。
"""
from __future__ import annotations

from src.kernel.db_errors import missing_schema

SCRUB_TARGETS = (
    # 只处理「活表的退役列」——死表（user_accounts / repo_platform_tokens）不写，
    # 见 mgmt/migrations/dead_table_retirement.py：死表要么整体 DROP（需拍板），要么不动。
    ("agent_tasks", "repo_gitcode_token"),
)

# 每批 LIMIT + 独立事务：线上 agent_tasks 有数十万行/近十万非空 token，
# 单条全表 UPDATE 会长时间持行锁阻塞任务写入，必须按主键 keyset 分批提交。
SCRUB_BATCH_SIZE = 500


def _columns(c, table: str) -> set[str]:
    try:
        c.execute(f"SELECT * FROM {table} WHERE 1=0")
        return {str(d[0]) for d in (c.description or ())}
    except Exception as e:
        if missing_schema(e):
            return set()
        raise


def scrub_retired_plaintext_credentials(dry_run: bool = False) -> dict:
    """清空退役列的明文凭据。

    返回 ``{dry_run, scrubbed, per_target, missing, non_owner_skip, error, batches}``；
    ``batches`` 为真实提交批次数（dry_run/无数据时为 0）；
    ``non_owner_skip`` 保留字段用于兼容旧报表（本迁移只在 runtime 域登记，恒为空）。
    表不存在/缺列记入 ``missing`` 跳过；其它数据库错误上抛。
    """
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    report = {
        "dry_run": bool(dry_run),
        "scrubbed": 0,
        "per_target": {},
        "missing": [],
        "non_owner_skip": [],
        "error": "",
        "batches": 0,
    }
    for table, col in SCRUB_TARGETS:
        key = f"{table}.{col}"
        with db_lock:
            c = db.cursor()
            cols = _columns(c, table)
            if col not in cols:
                report["missing"].append(key)
                report["per_target"][key] = 0
                continue
            row = c.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {col} IS NOT NULL AND {col} != ''"
            ).fetchone()
            n = int((row or (0,))[0] or 0)
            report["per_target"][key] = n
        if dry_run or not n:
            continue
        # keyset 分批：首轮任意 ORDER BY id LIMIT，后续 AND id > last_id；每批提交。
        last_id = None
        while True:
            with db_lock:
                c = db.cursor()
                if last_id is None:
                    cur = c.execute(
                        f"SELECT id FROM {table} "
                        f"WHERE {col} IS NOT NULL AND {col} != '' "
                        f"ORDER BY id LIMIT ?", (SCRUB_BATCH_SIZE,))
                else:
                    cur = c.execute(
                        f"SELECT id FROM {table} "
                        f"WHERE {col} IS NOT NULL AND {col} != '' AND id > ? "
                        f"ORDER BY id LIMIT ?", (last_id, SCRUB_BATCH_SIZE))
            rows = cur.fetchall()
            ids = [r[0] for r in rows]
            if not ids:
                break
            with db_lock:
                c = db.cursor()
                placeholders = ",".join("?" for _ in ids)
                cur = c.execute(
                    f"UPDATE {table} SET {col} = '' WHERE id IN ({placeholders})",
                    tuple(ids))
                _rc = getattr(cur, "rowcount", None)
                # rowcount==0 是合法结果（并发已清/条件不命中），不得回退为 len(ids) 虚增；
                # 仅驱动不提供 rowcount（None/负值）时按本批选中的行数计数。
                changed = len(ids) if _rc is None or _rc < 0 else int(_rc)
                db.commit()
            report["scrubbed"] += changed
            report["batches"] += 1
            last_id = ids[-1]
            if len(ids) < SCRUB_BATCH_SIZE:
                break
    log.info(
        f"202612190002 退役凭据列清理完成（dry_run={dry_run} scrubbed={report['scrubbed']} "
        f"per_target={report['per_target']} missing={report['missing']} "
        f"batches={report['batches']} non_owner_skip={report['non_owner_skip']}）")
    if not dry_run:
        try:
            from src.domains.mgmt.public import log_audit
            log_audit("security_plaintext_scrub", detail={
                "scrubbed": int(report["scrubbed"]),
                "batches": int(report["batches"]),
                "per_target": dict(report["per_target"]),
                "missing": list(report["missing"]),
            })
        except Exception:
            pass
    return report


MIGRATION = {
    "version": "202612190002",
    "name": "scrub-retired-plaintext-credentials",
    "kind": "backfill",
    "fn": scrub_retired_plaintext_credentials,
    "domains": ("runtime",),
}