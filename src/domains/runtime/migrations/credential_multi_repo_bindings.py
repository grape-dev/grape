"""repo 作用域凭据多仓绑定集合表 + 存量回填（迁移 202611280004，Issue #5237）。

背景：`runtime_credentials.scope='repo'` 原先只支持单仓（`owner_id` / `repo_key`
单值），多仓项目必须为每个仓库各建一条凭据、机器装多份 worker；改选 `global`
又会把机器暴露给非本项目人员。本迁移把「绑定集合」落成独立表
`runtime_credential_repos`，作为授权与派发判定的事实源；`repo_key` / `owner_id`
保留为**主仓库**（集合首个）供引擎注册（`agent_runtimes.repo_key`）、场景同步等
单值消费方继续使用（不重构下游，见 docs/issue-5237/plan.md）。

新装库的建表已加进 `db_setup._NEW_TABLES`；本迁移负责存量库（已盖 legacy-stamp，
启动不跑 `_create_tables()`）的建表 + 索引 + 存量单仓行回填——只加 `_NEW_TABLES`
对存量库无效（Issue #4385 / #4088 同类判例）。

幂等：`CREATE TABLE/INDEX IF NOT EXISTS` + `INSERT OR IGNORE` / `INSERT IGNORE`，
重复执行零写入。失败必须抛出（不盖章、下次启动重试，Issue #995 口径）。

版本号：取号前已 `git fetch origin arch-weekly-11-yaw`，本地树 = 基线尖端，已占用
最大号 `202611280003` → 本次 `202611280004`（AGENTS §7）。
"""
from __future__ import annotations

_TABLE = "runtime_credential_repos"

_DDL = (
    f"CREATE TABLE IF NOT EXISTS {_TABLE} (\n"
    "    id            INTEGER PRIMARY KEY AUTOINCREMENT,\n"
    "    credential_id INTEGER NOT NULL,\n"
    "    repo_key      TEXT NOT NULL,\n"
    "    created_at    TEXT DEFAULT (datetime('now')),\n"
    "    UNIQUE (credential_id, repo_key)\n"
    ")"
)

INDEXES = (
    # 按凭据取集合（详情/列表）
    f"CREATE INDEX IF NOT EXISTS idx_cred_repos_credential ON {_TABLE}(credential_id)",
    # 按仓反查可用凭据（作用域判定 / 引擎候选）
    f"CREATE INDEX IF NOT EXISTS idx_cred_repos_repo_key ON {_TABLE}(repo_key)",
)


def _is_mysql() -> bool:
    from src.kernel.session_manager import _is_mysql_backend

    return bool(_is_mysql_backend())


def ensure_credential_repo_bindings() -> None:
    """建表 + 索引 + 存量 `scope='repo'` 单仓凭据回填一条绑定行。

    锁纪律（check_async_blocking A7）：DDL 与回填写入都在 `db_lock` 内做**短**操作，
    候选扫描（`SELECT ... FROM runtime_credentials WHERE scope='repo'`）放在锁外，
    回填按批提交——不让长扫描持进程级锁把心跳/认领一起排队。
    """
    from src.kernel.config import log
    from src.kernel.repo_key import to_repo_key
    from src.kernel.session_manager import _is_mysql_backend, db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute(_DDL)
        for idx in INDEXES:
            c.execute(idx)
        db.commit()

    # 锁外读候选（历史「仓库 scope 存 owner_id」的行退回 owner_id；两者皆空的行不猜——
    # 留空集合，读侧仍按主仓库双读兜底）。
    rows = db.cursor().execute(
        "SELECT id, COALESCE(repo_key, ''), COALESCE(owner_id, '') "
        "FROM runtime_credentials WHERE scope='repo'").fetchall() or []

    ignore = "INSERT IGNORE" if _is_mysql_backend() else "INSERT OR IGNORE"
    backfilled = 0
    batch: list[tuple[int, str]] = []
    for cid, repo_key, owner_id in rows:
        raw = (repo_key or "").strip() or (owner_id or "").strip()
        if not raw:
            continue
        try:
            key = to_repo_key(raw)
        except Exception as _e:  # noqa: BLE001 - 单行脏值不阻断整条迁移
            log.warning(f"202611280004: 凭据 {cid} repo_key 归一失败，跳过: {_e}")
            continue
        batch.append((int(cid), key))
    for i in range(0, len(batch), 200):
        chunk = batch[i:i + 200]
        with db_lock:
            c = db.cursor()
            for cid, key in chunk:
                cur = c.execute(
                    f"{ignore} INTO {_TABLE} (credential_id, repo_key) VALUES (?,?)",
                    (cid, key))
                backfilled += int(getattr(cur, "rowcount", 0) or 0)
            db.commit()
    log.info(f"202611280004: ensured {_TABLE} + 2 索引，存量回填 {backfilled} 行"
             f"（候选 {len(rows)} 条 scope=repo 凭据）")


def verify_credential_repo_bindings() -> None:
    """后置校验：表与两条索引在位，且无「仍有主仓库却缺绑定」的 scope=repo 行。"""
    from src.kernel.config import log
    from src.kernel.session_manager import db as conn

    c = conn.cursor()
    rows = c.execute(f"PRAGMA index_list({_TABLE})").fetchall() or []
    names = {r[1] for r in rows}
    missing = [i for i in ("idx_cred_repos_credential", "idx_cred_repos_repo_key")
               if i not in names]
    if missing:
        raise RuntimeError(f"202611280004 post_check 未收敛：{_TABLE} 缺索引 {missing}"
                           "（不盖章，下次启动重试）")
    left = c.execute(
        "SELECT COUNT(*) FROM runtime_credentials rc WHERE rc.scope='repo' "
        "AND (COALESCE(rc.repo_key,'')<>'' OR COALESCE(rc.owner_id,'')<>'') "
        f"AND NOT EXISTS (SELECT 1 FROM {_TABLE} b WHERE b.credential_id=rc.id)"
    ).fetchone()
    if left and int(left[0] or 0) > 0:
        raise RuntimeError(f"202611280004 post_check 未收敛：仍缺绑定的 repo 凭据 "
                           f"{int(left[0])} 条（不盖章，下次启动重试）")
    log.info(f"202611280004 post_check 通过：{_TABLE} 表与 2 索引在位，存量回填无缺口")


MIGRATION = {
    "version": "202611280004",
    "name": "credential-multi-repo-bindings",
    "kind": "safe",
    "fn": ensure_credential_repo_bindings,
    "domains": ("runtime",),
    "post_check": verify_credential_repo_bindings,
}