"""grape_t_cloud_sandboxes 终态扫描复合索引（runtime 域，迁移 202612160003）。

对账 sweeper 的终态查询（``engine/sandbox_orphan_sweep._collect_rows``）形如

  WHERE task_id IS NOT NULL AND task_id <> ''
    AND state IN ('killed','lost','kill_failed')
    AND last_refresh_at >= ?
  ORDER BY last_refresh_at DESC LIMIT ?

既有索引只有 state / task_id / repo_key 三条单列索引：state 命中后仍需回表过滤
last_refresh_at 并对命中集做全量排序。终态行无删除路径、随任务量单调累积，排序成本随
历史增长。列序按最左前缀取等值列在前、范围+排序列在后：state 等值最左，
last_refresh_at 同时承担范围下界与 ORDER BY DESC（反向扫描直接吃索引序）。

MySQL 走 INPLACE DDL 加索引；TEXT 列由 mysql_compat 翻译器自动加 (191) 前缀长度。
幂等：IF NOT EXISTS，重跑零写入。

取号：202612160002 已被本分支 issue6759-worker-instances-table 占用，顺延取
202612160003（同号异名会被迁移台账判已执行而永久跳过）。
"""
from __future__ import annotations

INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_cloud_sandboxes_state_refresh "
    "ON grape_t_cloud_sandboxes(state, last_refresh_at)",
)

INDEX_NAMES = ("idx_cloud_sandboxes_state_refresh",)


def ensure_cloud_sandboxes_state_refresh_index() -> None:
    """在 owner 域（runtime）库建终态扫描复合索引；幂等（IF NOT EXISTS）。

    失败必须抛出（不吞）——执行器约定「抛错=不盖章，下次启动重试」。
    """
    from src.kernel.config import log

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip("grape_t_cloud_sandboxes"):
            log.info("[DDL_SKIP] `grape_t_cloud_sandboxes`: 归属 runtime，非本域跳过建索引")
            return
    except Exception as _e:  # noqa: BLE001 - 归属清单不可用时按本域表处理
        log.warning(f"table_ownership 不可用，按本域处理建索引: {_e}")

    from src.kernel.owner_db import db_pair

    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        for idx in INDEXES:
            c.execute(idx)
        db.commit()
    log.info("202612160003 沙箱终态扫描复合索引已在 owner 域（runtime）就位: "
             "idx_cloud_sandboxes_state_refresh(state, last_refresh_at)")


def verify_cloud_sandboxes_state_refresh_index() -> None:
    """后置校验：索引必须真的在位；缺则 raise 不盖章（Issue #995 教训）。"""
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    cur = db.cursor()
    rows = cur.execute("PRAGMA index_list(grape_t_cloud_sandboxes)").fetchall() or []
    names = {r[1] for r in rows}
    missing = [name for name in INDEX_NAMES if name not in names]
    if missing:
        raise RuntimeError(
            f"202612160003 post_check 未收敛：grape_t_cloud_sandboxes 缺索引 {missing}"
            "（不盖章，下次启动重试）")


MIGRATION = {
    "version": "202612160003",
    "name": "issue4809-cloud-sandboxes-state-refresh-index",
    "kind": "safe",
    "fn": ensure_cloud_sandboxes_state_refresh_index,
    "domains": ("runtime",),
    "post_check": verify_cloud_sandboxes_state_refresh_index,
}
