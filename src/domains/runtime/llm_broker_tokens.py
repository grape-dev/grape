"""LLM broker 任务票据映射（随机串方案，spec docs/design/llm-broker-random-token-spec.md §C）。

沙箱拿到的 `_LLM_API_KEY` 从结构化 HMAC 票（tkh1，明文 base64 task_id/backend）
换为**不透明随机串**：本模块生成 ≥256-bit 随机串、落映射行
`token_hash(SHA-256) → (task_id, backend, exp)`，数据面凭串查映射取真 key。

安全纪律（spec §C 执行纪律）：
- 表只存 `token_hash`（SHA-256），**不存明文 token**——库泄露不产可用票据；
- token 只走 Authorization header，不进 URL/日志；
- 吊销=删映射行，即时生效（取代失效名单表的 TTL 窗口）；
- 权威不可达 → 调用方 fail-closed（签发侧 llm_cred_missing / 验票侧 401）。

表归 runtime 域：唯一写方（签发，跑在 server）与主要读方（embedded 数据面
verify，跑在 worker）都在 runtime 侧；external 数据面经控制面 resolve 读。

SQL 方言约定同仓规：全部写 SQLite 方言（`?` 占位 + `datetime('now')`），
`db_registry` 兼容游标经 mysql_compat.translate_sql 翻译；写 `%s` 在单库
SQLite 主库上直接 `near "%"` 报错（架构守护 B1 实测形态）。
"""

from __future__ import annotations

import hashlib
import os
import secrets
import time

from src.kernel.config import log

TABLE = "grape_t_llm_broker_tokens"

# 迁移注册号（db_setup 登记 + post_check 报错共用，杜绝两处手抄漂移）
MIGRATION_VERSION = "202612210002"

# 票据有效期（秒）：沿用 HMAC 票 TTL 口径（≤65min = 任务时长+5min 余量）。
TOKEN_TTL_S = int(os.environ.get("GRAPE_LLM_BROKER_TOKEN_TTL_S", "3900") or 3900)

DDL = (
    "CREATE TABLE IF NOT EXISTS " + TABLE + " ("
    "token_hash TEXT PRIMARY KEY, "
    "task_id TEXT NOT NULL, "
    "backend TEXT NOT NULL, "
    "exp INTEGER NOT NULL, "
    "created_at TEXT NOT NULL DEFAULT (datetime('now'))"
    ")"
)

def _pair():
    """runtime 域 owner 连接（同 llm_broker_settings 口径：三库走域 DSN、
    单库回落进程主库，方言由兼容代理翻译）。"""
    from src.kernel.owner_db import db_pair
    return db_pair("runtime")


def hash_token(token: str) -> str:
    """票据查找键。明文 token 不落库——只落它的 SHA-256。"""
    return hashlib.sha256(token.encode()).hexdigest()


def _new_token() -> str:
    """生成不透明随机串：sk-grape- 前缀 + 47B（376-bit）URL-safe，总长 72 字符。

    前缀用途：is_ticket 形态判定（worker 侧建箱防御/rebase 分支共用）；
    sk- 形态同时落进 CubeSandbox 输出脱敏层与 audit._TOKEN_PREFIX_RE——票据
    不以明文进任何日志。前缀不是数据面校验的一部分——数据面只认 sha256(token)
    查映射表。平台不改写 env 值（长度/MD5 实证），脱敏仅发生在输出显示层。
    """
    from src.domains.runtime.agents.sandbox.token import _RANDOM_TOKEN_PREFIX
    return _RANDOM_TOKEN_PREFIX + secrets.token_urlsafe(47)


def ensure_table(conn=None) -> bool:
    """建表（幂等）。映射语义是「有行=有效票据」，空表=无票据，无需种子行。"""
    if conn is not None:
        conn.cursor().execute(DDL)
        conn.commit()
        return True
    conn, lock = _pair()
    with lock:
        conn.cursor().execute(DDL)
        conn.commit()
    return True


def _check_table(c) -> None:
    c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (TABLE,))
    if not c.fetchone():
        raise RuntimeError(f"{MIGRATION_VERSION} post_check 未收敛："
                           f"{TABLE} 缺表（不盖章，下次启动重试）")


def ensure_table_migration() -> None:
    """迁移入口（db_setup 注册的 fn，签名须为 () -> None）：mgmt 进程统一执行，
    连接口径与 llm_broker_revocations.ensure_table_migration 同款（域有 DSN 切
    owner 库，单库回落进程库；owner 域连接按域锁互斥）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    conn = ds._migration_conn("runtime", default=db)
    from src.kernel.owner_db import owner_lock
    with (db_lock if conn is db else owner_lock("runtime")):
        conn.cursor().execute(DDL)
        conn.commit()


def verify_table_migration() -> None:
    """迁移 post_check（与 ensure_table_migration 同连接口径）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    conn = ds._migration_conn("runtime", default=db)
    from src.kernel.owner_db import owner_lock
    with (db_lock if conn is db else owner_lock("runtime")):
        _check_table(conn.cursor())


def issue_token(task_id: str, backend: str) -> str:
    """签发：生成随机串 + 落映射行，返回明文 token（只此一次，之后库里只有 hash）。

    失败 raise——调用方（runtime._apply_broker_token_server_side）按现行
    签发失败语义转 llm_cred_missing / LLM_BROKER_TOKEN_ISSUE_FAILED，不下发
    真 key 兜底。exp 写应用层 UTC epoch（int），与验证侧 time.time() 直接比。
    """
    if not task_id:
        raise ValueError("issue_token requires task_id")
    backend = backend or "worker"
    token = _new_token()
    exp = int(time.time()) + TOKEN_TTL_S
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(
            f"INSERT INTO {TABLE} (token_hash, task_id, backend, exp) "
            f"VALUES (?, ?, ?, ?)",
            (hash_token(token), task_id, backend, exp))
        conn.commit()
    return token


class TokenError(LookupError):
    """票据验票失败基类（LookupError 兼容旧 except；新代码按子类分发）。"""


class TokenInvalidError(TokenError):
    """未命中/空串：行不存在（含已吊销——吊销=删行）。"""


class TokenExpiredError(TokenError):
    """命中但过 exp：保留窗内仍可追溯，验证必拒。"""


class TokenStoreError(TokenError):
    """查库故障（权限/连接）：fail-closed，调用方 502/503，绝不放行。"""


def lookup_token(token: str) -> "tuple[str, str]":
    """验票：按 hash 查映射行，返回 (task_id, backend)。

    - 未命中 → TokenInvalidError；已过期 → TokenExpiredError（数据面均转 401）；
    - 查库失败 → TokenStoreError（调用方 fail-closed 401/503，绝不回退放行）；
    - 命中且有效 → 返回归属。**不删行**——同一票据在有效期内可多次使用
      （引擎启动+多轮请求），过期后由 purge 清理；
    """
    if not token:
        raise TokenInvalidError("empty token")
    th = hash_token(token)
    try:
        conn, lock = _pair()
        with lock:
            c = conn.cursor()
            c.execute(
                f"SELECT task_id, backend, exp FROM {TABLE} WHERE token_hash=?",
                (th,))
            row = c.fetchone()
    except Exception as e:
        raise TokenStoreError(f"token lookup failed: {e}") from e
    if not row:
        raise TokenInvalidError("unknown token")
    task_id, backend, exp = row[0], row[1], int(row[2])
    if time.time() > exp:
        raise TokenExpiredError("token expired")
    return task_id, backend


def revoke_token(token: str) -> None:
    """按明文 token 删映射行（即时吊销）。幂等：行不存在即无操作。"""
    if not token:
        return
    conn, lock = _pair()
    with lock:
        conn.cursor().execute(
            f"DELETE FROM {TABLE} WHERE token_hash=?", (hash_token(token),))
        conn.commit()


def revoke_task(task_id: str) -> int:
    """按 task 删全部映射行（任务级吊销，即时）。返回删除行数。"""
    if not task_id:
        return 0
    conn, lock = _pair()
    with lock:
        c = conn.cursor()
        c.execute(f"DELETE FROM {TABLE} WHERE task_id=?", (task_id,))
        n = c.rowcount
        conn.commit()
    if n:
        log.info(f"llm-broker tokens revoked for task={task_id} rows={n}")
    return n


# 过期行保留窗口：过期后对验证无影响（lookup 判 exp），保留是为吊销追溯/排障
# 回看。默认 1 天，obs_rollup 日巡检调 purge_expired 清理防膨胀。
# 来源：运维约定——与票据 TTL（65min）同量级的排障回看窗；吊销=删行即时生效，
# 保留窗只服务「过期票的排障回看」，无需更长。env 可覆盖。
KEEP_HOURS = int(os.environ.get("GRAPE_LLM_BROKER_TOKENS_KEEP_HOURS", "24") or 24)
# 单批删除上限：来源：运维约定——分批避免单事务长锁（与 audit/revocation purge 同口径）
_PURGE_BATCH = 5000


def purge_expired(keep_hours: int = KEEP_HOURS, batch: int = _PURGE_BATCH) -> int:
    """删掉过期超窗的映射行（exp 升序分批）。返回删除数；失败抛给巡检吞掉。

    exp 是应用层 UTC epoch int，cutoff 同源同口径，纯整数比较跨方言无翻译问题。
    SELECT + 分批 executemany DELETE：避免同表 IN 子查询在 MySQL 触发 1093/1235。
    """
    conn, lock = _pair()
    cut = int(time.time()) - keep_hours * 3600
    deleted = 0
    while True:
        with lock:
            c = conn.cursor()
            c.execute(
                f"SELECT token_hash FROM {TABLE} WHERE exp < ? ORDER BY exp LIMIT ?",
                (cut, int(batch)))
            rows = c.fetchall()
            if rows:
                c.executemany(
                    f"DELETE FROM {TABLE} WHERE token_hash = ?",
                    [(r[0],) for r in rows])
                conn.commit()
        if not rows:
            break
        deleted += len(rows)
    if deleted:
        log.info(f"llm-broker token purge removed {deleted} expired rows")
    return deleted
