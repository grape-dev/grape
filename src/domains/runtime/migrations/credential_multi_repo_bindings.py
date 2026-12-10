"""repo 作用域凭据多仓绑定集合表 + 存量回填（迁移 202612100001，Issue #5237）。

背景：`runtime_credentials.scope='repo'` 原先只支持单仓（`owner_id` / `repo_key`
单值），多仓项目必须为每个仓库各建一条凭据、机器装多份 worker；改选 `global`
又会把机器暴露给非本项目人员。本迁移把「绑定集合」落成独立表
`grape_t_runtime_credential_repos`，作为授权与派发判定的事实源；`repo_key` / `owner_id`
保留为**主仓库**（集合首个）供引擎注册（`agent_runtimes.repo_key`）、场景同步等
单值消费方继续使用（不重构下游，见 docs/issue-5237/plan.md）。

新装库的建表已加进 `db_setup._NEW_TABLES`；本迁移负责存量库（已盖 legacy-stamp，
启动不跑 `_create_tables()`）的建表 + 索引 + 存量单仓行回填——只加 `_NEW_TABLES`
对存量库无效（Issue #4385 / #4088 同类判例）。

幂等：`CREATE TABLE/INDEX IF NOT EXISTS` + `INSERT OR IGNORE` / `INSERT IGNORE`，
重复执行零写入。失败必须抛出（不盖章、下次启动重试，Issue #995 口径）。

连接：建表/索引/回填/后置校验都走 `db_pair("runtime")`（owner 域连接），
不借道进程库——本段代码在 mgmt/insight 进程被加载时也必须落 runtime 库
（`scripts/scan_pgconn.py` A11）。

版本号：取 `202612100001`——大于目标线最大号 `202612090002`
（issue4555-attachments-column）与已发布基线 max 202612060001，避免同号异名被台账
判已执行而永久跳过（AGENTS §7 / #3759 取号口径）。
"""
from __future__ import annotations

import os

_TABLE = "grape_t_runtime_credential_repos"

_DDL = (
    f"CREATE TABLE IF NOT EXISTS {_TABLE} (\n"
    "    id            VARCHAR(64) PRIMARY KEY,\n"
    "    credential_id INTEGER NOT NULL,\n"
    "    repo_key      TEXT NOT NULL,\n"
    "    seq           INTEGER NOT NULL DEFAULT 0,\n"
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


def _env_batch_size(name: str) -> int | None:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return None


#: 存量回填单批行数（每批一次加锁 + 一次提交，控制批内内存与锁持有长度）。
#: 默认不分批（一次性处理全部候选，不引入没有实测依据的固定值）；
#: env GRAPE_CREDENTIAL_REPO_BACKFILL_BATCH 显式设置时才分批。
_BACKFILL_BATCH_SIZE = _env_batch_size("GRAPE_CREDENTIAL_REPO_BACKFILL_BATCH")


def ensure_credential_repo_bindings(conn=None) -> None:
    """建表 + 索引 + 存量 `scope='repo'` 单仓凭据回填一条绑定行。

    锁纪律（check_async_blocking A7）：DDL 与回填写入都在 runtime owner 锁内做**短**
    操作，候选扫描（`SELECT ... FROM runtime_credentials WHERE scope='repo'`）放在锁外。
    回填默认一次性处理全部候选（不分批），设置 env
    `GRAPE_CREDENTIAL_REPO_BACKFILL_BATCH` 时才按批提交——批大小的取值依据
    <undecided: 待内存/锁时长实测，登记于 docs/issue-5237/pending-values.md>。
    """
    from src.kernel.config import log
    from src.kernel.id_gen import uuid7_str
    from src.kernel.mysql_compat import get_db_backend
    from src.kernel.owner_db import db_pair
    from src.kernel.repo_key import to_repo_key

    db, lock = db_pair("runtime")
    if conn is None:
        conn = db
    with lock:
        c = conn.cursor()
        c.execute(_DDL)
        for idx in INDEXES:
            c.execute(idx)
        conn.commit()

    # 锁外读候选（历史「仓库 scope 存 owner_id」的行退回 owner_id；两者皆空的行不猜——
    # 留空集合，读侧仍按主仓库双读兜底）。
    rows = conn.cursor().execute(
        "SELECT id, COALESCE(repo_key, ''), COALESCE(owner_id, '') "
        "FROM runtime_credentials WHERE scope='repo'").fetchall() or []

    ignore = "INSERT IGNORE" if get_db_backend() == "mysql" else "INSERT OR IGNORE"
    backfilled = 0
    batch: list[tuple[str, int, str]] = []
    for cid, repo_key, owner_id in rows:
        raw = (repo_key or "").strip() or (owner_id or "").strip()
        if not raw:
            continue
        try:
            key = to_repo_key(raw)
        except Exception as _e:  # noqa: BLE001 - 单行脏值不阻断整条迁移
            log.warning(f"202612100001: 凭据 {cid} repo_key 归一失败，跳过: {_e}")
            continue
        batch.append((uuid7_str(), int(cid), key))
    step = _BACKFILL_BATCH_SIZE or len(batch) or 1
    for i in range(0, len(batch), step):
        chunk = batch[i:i + step]
        with lock:
            c = conn.cursor()
            for rid, cid, key in chunk:
                cur = c.execute(
                    f"{ignore} INTO {_TABLE} (id, credential_id, repo_key) VALUES (?,?,?)",
                    (rid, cid, key))
                backfilled += int(getattr(cur, "rowcount", 0) or 0)
            conn.commit()
    log.info(f"202612100001: ensured {_TABLE} + 2 索引，存量回填 {backfilled} 行"
             f"（候选 {len(rows)} 条 scope=repo 凭据）")


def verify_credential_repo_bindings(conn=None) -> None:
    """后置校验：表与两条索引在位，且无「仍有主仓库却缺绑定」的 scope=repo 行。"""
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    if conn is None:
        conn = db
    c = conn.cursor()
    rows = c.execute(f"PRAGMA index_list({_TABLE})").fetchall() or []
    names = {r[1] for r in rows}
    missing = [i for i in ("idx_cred_repos_credential", "idx_cred_repos_repo_key")
               if i not in names]
    if missing:
        raise RuntimeError(f"202612100001 post_check 未收敛：{_TABLE} 缺索引 {missing}"
                           "（不盖章，下次启动重试）")
    left = c.execute(
        "SELECT COUNT(*) FROM runtime_credentials rc WHERE rc.scope='repo' "
        "AND (COALESCE(rc.repo_key,'')<>'' OR COALESCE(rc.owner_id,'')<>'') "
        f"AND NOT EXISTS (SELECT 1 FROM {_TABLE} b WHERE b.credential_id=rc.id)"
    ).fetchone()
    if left and int(left[0] or 0) > 0:
        raise RuntimeError(f"202612100001 post_check 未收敛：仍缺绑定的 repo 凭据 "
                           f"{int(left[0])} 条（不盖章，下次启动重试）")
    log.info(f"202612100001 post_check 通过：{_TABLE} 表与 2 索引在位，存量回填无缺口")
