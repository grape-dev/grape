"""insight 域对外 lib（进程内 import，使用 insight 自己的 DSN）。

与 mgmt/runtime public 的约定一致（方案 §3.5）：
- 只返回 JSON 友好类型；
- 写函数接受调用方给的幂等键/唯一键，SQL 固定、参数化；
- `available()` 要求 insight 自有 DSN（`GRAPE_DSN_INSIGHT` + `GRAPE_DOMAIN_LIB=1`），
  否则调用方必须走原路径（禁止静默串库）。

本模块当前只承载 W3 派生写（指标/日志落库）：`api_latency_log`、`grape_t_merge_gate_log`。
"""
from __future__ import annotations

from src.kernel.config import log

from contextlib import contextmanager
from typing import Any

from src.kernel import db_registry
from src.kernel.ddl_safety import table_columns_probe as _table_columns_probe


_REPO_CRED_QUERIES: dict[str, str] = {
    "repo_cred_rows": (
        "SELECT id, repo_key, cred_type, value, updated_at FROM grape_t_repo_credentials"),
    "repo_cred_rows_by_key": (
        "SELECT id, repo_key, cred_type, value, updated_at FROM grape_t_repo_credentials "
        "WHERE repo_key=?"),
    "repo_cred_value_id": (
        "SELECT value, id FROM grape_t_repo_credentials WHERE repo_key=? AND cred_type=?"),
    "repo_cred_value": (
        "SELECT value FROM grape_t_repo_credentials WHERE repo_key=? AND cred_type=?"),
    "repo_cred_repos_by_value": (
        # 前缀相等而非 LIKE：repo_key 前缀里可能带下划线，_ 是 LIKE 单字符通配符
        "SELECT repo_key FROM grape_t_repo_credentials WHERE cred_type=? "
        "AND (value=? OR value=?) AND substr(repo_key, 1, ?) = ? AND repo_key!=?"),
    "repo_cred_update": (
        "UPDATE grape_t_repo_credentials SET value=?, updated_at=? WHERE repo_key=? AND cred_type=?"),
    "repo_cred_insert": (
        "INSERT INTO grape_t_repo_credentials (id, repo_key, cred_type, value, updated_at) "
        "VALUES (?,?,?,?,?)"),
    "repo_cred_clear": (
        "UPDATE grape_t_repo_credentials SET value='', updated_at=? "
        "WHERE repo_key=? AND cred_type=?"),
    # 空值语义 = 没有这行（不是「有一行但是空的」）：凭据解析按档位下降，
    # 空行会被「显式 bot 闸」判成「配了但不可用」→ 424，比缺行更难查。
    "repo_cred_delete": (
        "DELETE FROM grape_t_repo_credentials WHERE repo_key=? AND cred_type=?"),
    "repo_cred_nonempty_keys": (
        "SELECT repo_key FROM grape_t_repo_credentials WHERE cred_type=? "
        "AND value IS NOT NULL AND value!=''"),
    "repo_bot_credential_pairs": (
        "SELECT repo_key, value FROM grape_t_repo_credentials WHERE cred_type='bot'"),
    "repo_cred_nonempty_keys_all": (
        "SELECT repo_key FROM grape_t_repo_credentials WHERE value IS NOT NULL AND value!=''"),
    # 存量回填面（D90-N3/N4）：列序与原回填 SQL 逐字一致；`!= ''` 在 sqlite/MySQL 同义，
    # 且 NULL 行两边都不命中（NULL 比较结果为 NULL，非真）——与改造前分流一致。
    "repo_cred_nonempty_rows": (
        "SELECT repo_key, cred_type, value FROM grape_t_repo_credentials WHERE value != ''"),
    "repo_cred_value_only_update": (
        "UPDATE grape_t_repo_credentials SET value=? WHERE repo_key=? AND cred_type=?"),
    "repo_cred_empty_id_rows": (
        "SELECT repo_key, cred_type FROM grape_t_repo_credentials WHERE id IS NULL OR id=''"),
}

# 指标留存（`obs_metric_rollup` 归 insight）：管理台 `scope=all` 需要枚举已出现过的维度键。
_ROLLUP_QUERIES: dict[str, str] = {
    "rollup_dim_keys": "SELECT DISTINCT dim_key FROM obs_metric_rollup WHERE dim_key != ?",
}


def available() -> bool:
    """insight lib 是否可用：必须配置 insight 自有 DSN。"""
    return db_registry.uses_own_dsn("insight")


def record_api_latency(request_id: str, method: str, path: str, status: int,
                       duration_ms: float, repo_key: str = "", user_id: str = "",
                       source: str = "", created_at: str = "") -> int:
    """API 延迟指标落库（W3）：纯派生数据，重放由调用方幂等键保证。"""
    with db_registry.cursor("insight") as c:
        c.execute("INSERT INTO api_latency_log "
                  "(request_id, method, path, status, duration_ms, repo_key, user_id, "
                  "source, created_at) "
                  "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, COALESCE(NULLIF(%s, ''), NOW()))",
                  (request_id, method, path, int(status), float(duration_ms), repo_key,
                   user_id, source, created_at or ""))
        return int(getattr(c, "lastrowid", 0) or 0)


def record_merge_gate_log(repo_key: str, pr_number: int, phase: str, decision: str,
                          hits_json: str = "", created_at: str = "") -> str:
    """合并门禁日志（W3）：流水，重放由调用方幂等键保证。

    `id` 为 varchar(191) 主键（非自增），由本函数生成 uuid7 并返回。
    """
    from src.kernel.id_gen import uuid7_str

    new_id = uuid7_str()
    with db_registry.cursor("insight") as c:
        c.execute("INSERT INTO grape_t_merge_gate_log "
                  "(id, repo_key, pr_number, phase, decision, hits_json, created_at) "
                  "VALUES (%s, %s, %s, %s, %s, %s, COALESCE(NULLIF(%s, ''), NOW()))",
                  (new_id, repo_key, int(pr_number), phase, decision, hits_json,
                   created_at or ""))
        return new_id


def record_metric(metric: str, value: float, dim_key: str = "global",
                  repo_key: str = "", cnt: int = 0,
                  resolution: str = "minute", bucket_start: str = "") -> None:
    """通用指标落库（A13）：按 (resolution, bucket_start, metric, dim_key) 幂等覆盖。

    走 insight 既有的 ``metric_rollup.write_bucket`` —— 那里用 ``?`` 占位 +
    ``ON CONFLICT ... DO UPDATE``，由兼容层翻译到 MySQL；直接写 MySQL 专有
    ``ON DUPLICATE KEY UPDATE`` 会在 sqlite 模式（双后端）下语法报错（架构审查 B1）。
    """
    from datetime import datetime, timezone

    from src.domains.insight.observability.metric_rollup import floor_bucket, write_bucket

    if bucket_start:
        try:
            dt = datetime.fromisoformat(bucket_start.replace("Z", "+00:00"))
        except ValueError:
            dt = datetime.now(timezone.utc)
    else:
        dt = datetime.now(timezone.utc)
    write_bucket(resolution, floor_bucket(dt, resolution),
                 {dim_key or "global": {metric: (float(value), int(cnt))}})


def health() -> dict[str, Any]:
    try:
        with db_registry.cursor("insight") as c:
            c.execute("SELECT COUNT(*) FROM api_latency_log")
            return {"ok": True, "api_latency_rows": int(c.fetchone()[0]),
                    "dsn_configured": bool(db_registry.dsn_of("insight"))}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:160],
                "dsn_configured": bool(db_registry.dsn_of("insight"))}


__all__ = ["available", "record_api_latency", "record_merge_gate_log",
           "record_metric", "health"]

# ---------- 任意拓扑原语（自有 DSN 走 db_registry；单库/测试拓扑回落进程主库）----------
#
# 与 mgmt/runtime public 的 `*_any` 组同口径：SQL 一律可移植方言（`?` 占位符 /
# `datetime('now')`），两条连接都能执行，因此调用方不必在外域文件里留本地兜底 SQL。


@contextmanager
def _any_cursor(write: bool = False):
    """insight 表游标：连接归属由 kernel.route_of 决定（本域/单库→主库，跨域→域连接）。

    缺 GRAPE_DSN_INSIGHT 时抛 DomainUnavailable —— 绝不回落进程主库，
    否则 rc 行会被读/写到非 owner 库（用错的密钥加密，生成解不开的毒行）。
    """
    with db_registry.cursor_for("insight", write=write) as c:
        yield c


@contextmanager
def _any_tx():
    """多语句组合写：连接归属同上（域连接 → 真事务；主库 → 进程锁 + 提交）。"""
    with db_registry.transaction_for("insight") as c:
        yield c


def _any_sql(name: str) -> str:
    sql = _REPO_CRED_QUERIES.get(name)
    if sql is None:
        sql = _ROLLUP_QUERIES.get(name)
    if sql is None:
        raise KeyError(f"unknown portable query: {name}")
    return sql


def read_one_any(name: str, params: tuple = ()) -> Any | None:
    with _any_cursor() as c:
        c.execute(_any_sql(name), params)
        return c.fetchone()


def read_all_any(name: str, params: tuple = ()) -> list[Any]:
    with _any_cursor() as c:
        c.execute(_any_sql(name), params)
        return list(c.fetchall() or [])


def exec_any(name: str, params: tuple = ()) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute(_any_sql(name), params)
        return int(getattr(cur, "rowcount", 0) or 0)


# ---------- 仓库凭据（grape_t_repo_credentials 归 insight：唯一权威读写口）----------

# ── Issue #6605：rc 读路径 schema 守卫（每进程一次探测）─────────────────────────
# 非 owner 库只有跨域视图（列快照）或没有视图：缺列/缺关系时 RepoBotToken 的 rc
# 查询必然 miss/报错并逐请求回落 legacy 列。kernel 的 token_resolver 经 tokens
# 端口调本原语做读前守卫；探测走 kernel 的双方言 table_columns（探列单一入口），
# 列缺失即「视图快照过期或关系缺失」（关系缺失表现为契约列全缺）。
_RC_CONTRACT_COLUMNS = ("id", "repo_key", "cred_type", "value")
_rc_schema_state: "dict | None" = None


def reset_rc_schema_probe() -> None:
    """清空 rc 契约探测缓存（测试/运维复检用；无外部副作用）。"""
    global _rc_schema_state
    _rc_schema_state = None


def repo_credential_schema_ready() -> dict:
    """rc 表契约列是否在位：``{ready, missing, probe_ok}``（每进程缓存）。

    - ``ready=False, probe_ok=True`` → 关系缺失（列全缺）或视图快照缺列，调用方
      应跳过 rc 查询并一次性告警；
    - ``probe_ok=False`` → 探测自身失败（连接/方言异常），调用方不得据此拦截读路径
      （保持原行为），与 #3897「探测异常只 WARN 不伪装缺列」同口径。
    """
    global _rc_schema_state
    if _rc_schema_state is not None:
        return _rc_schema_state
    state: dict = {"ready": False, "missing": list(_RC_CONTRACT_COLUMNS), "probe_ok": False}
    try:
        with _any_cursor() as c:
            present, probe_error = _table_columns_probe(c, "grape_t_repo_credentials")
        if probe_error:
            state = {"ready": False, "missing": [], "probe_ok": False, "error": probe_error}
        else:
            missing = [col for col in _RC_CONTRACT_COLUMNS if col not in present]
            state = {"ready": not missing, "missing": missing, "probe_ok": True}
    except Exception as _e:  # noqa: BLE001 - 探测失败不拦截读路径
        state = {"ready": False, "missing": [], "probe_ok": False, "error": str(_e)}
        log.warning(f"insight: rc schema probe failed: {_e}")
    _rc_schema_state = state
    return state


def _invalidate_token_resolve_cache(repo_key: str) -> None:
    """Issue #3740：rc 写路径失效 kernel 的 RepoBotToken 解析缓存。

    `token_resolver` 为消除同请求重复解析引入了 `(repo_key, field)` 短 TTL 缓存
    （≤60s）。没有这一步，轮换/回填写入后同进程解析仍要等一个 TTL 窗口才可见；
    失效范围仅本进程（跨进程受 TTL 约束，spec 已接受）。缓存失效失败绝不影响写入。
    """
    try:
        from src.kernel.token_resolver import invalidate_repo_bot_token_cache

        invalidate_repo_bot_token_cache(repo_key)
    except Exception as e:  # noqa: BLE001 - kernel 未就位/缓存空时不阻断写路径
        log.debug(f"insight: repo bot token cache invalidate skipped {repo_key}: {e}")


def repo_credential_value(repo_key: str, cred_type: str) -> str:
    """读单条凭据值（未解密，调用方自行 decrypt）；无行返回空串。"""
    row = read_one_any("repo_cred_value", (repo_key, cred_type))
    return (row[0] or "") if row else ""


def repo_credential_meta(repo_key: str, cred_type: str) -> tuple | None:
    """读 (value, 行 id) 一次查询（value 与审计锚点同事务一致）；无行返回 None。"""
    return read_one_any("repo_cred_value_id", (repo_key, cred_type))


#: 批量读单次最多带多少个 repo_key（IN 列表上限；与列表接口一页 ≤500 对齐）
_BULK_IN_LIMIT = 500


def repo_credential_values_map(repo_keys, cred_type: str) -> dict[str, str]:
    """批量读多仓同一凭据类型的值：``{repo_key: value}``（缺行不在字典里）。

    列表页此前逐仓 ``repo_credential_value`` 读到期日，N 个仓 = N 次查库（CS4-13）。
    仓库键按 ``_BULK_IN_LIMIT`` 分块执行 ``IN`` 查询取回全部，占位符按实际键数
    生成、值全部走参数绑定。
    """
    keys = [str(k) for k in dict.fromkeys(repo_keys or []) if k]
    if not keys:
        return {}
    out: dict[str, str] = {}
    for start in range(0, len(keys), _BULK_IN_LIMIT):
        chunk = keys[start:start + _BULK_IN_LIMIT]
        marks = ",".join("?" for _ in chunk)
        with _any_cursor() as c:
            rows = c.execute(
                "SELECT repo_key, value FROM grape_t_repo_credentials "
                f"WHERE cred_type=? AND repo_key IN ({marks})",
                (cred_type, *chunk),
            ).fetchall() or []
        for r in rows:
            out[str(r[0])] = str(r[1] or "")
    return out


def set_repo_credential_derived_from(cred_id: str, derived_from: str) -> int:
    """标记 rc 行的来源身份（derived_from）。owner 域写口，供平台迁移经契约调用。"""
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE grape_t_repo_credentials SET derived_from=? WHERE id=?",
            (derived_from, cred_id),
        )
        return int(getattr(cur, "rowcount", 0) or 0)


def upsert_repo_credential_value(repo_key: str, cred_type: str, value: str,
                                 updated_at: str) -> dict:
    """幂等 upsert：UPDATE → rowcount==0 → INSERT → 并发冲突再 UPDATE（同一事务）。

    返回 {"action": updated|inserted|updated_after_conflict, "id": 行 id 或 0}；
    只写不关心结果的调用方可忽略返回值。
    """
    from src.kernel.id_gen import uuid7_str

    with _any_tx() as c:
        cur = c.execute(_any_sql("repo_cred_update"), (value, updated_at, repo_key, cred_type))
        if int(getattr(cur, "rowcount", 0) or 0) > 0:
            result = {"action": "updated", "id": 0}
        else:
            try:
                new_id = uuid7_str()
                c.execute(_any_sql("repo_cred_insert"),
                          (new_id, repo_key, cred_type, value, updated_at))
                result = {"action": "inserted", "id": new_id}
            except Exception:
                # 并发插入撞唯一约束 → retry UPDATE（与原实现同语义）
                c.execute(_any_sql("repo_cred_update"), (value, updated_at, repo_key, cred_type))
                result = {"action": "updated_after_conflict", "id": 0}
    # Issue #3740：写入生效后失效解析缓存（轮换/回填同进程即时可见）。
    # 放在事务提交之后，避免回滚时把缓存清成已回滚值。
    _invalidate_token_resolve_cache(repo_key)
    return result


def delete_repo_credential_value(repo_key: str, cred_type: str) -> int:
    """删除该仓库该类型的凭据行（返回删除行数）。

    为什么需要：读写两侧对「空」必须同一语义。空值应该等于「没有这行」，
    这样解析链会继续往下一档（平台 bot / 归属者），而不是被
    「行存在但值为空」判成 `BOT_CREDENTIAL_INVALID stage=empty` 卡住。
    """
    with _any_tx() as c:
        cur = c.execute(_any_sql("repo_cred_delete"), (repo_key, cred_type))
        affected = int(getattr(cur, "rowcount", 0) or 0)
    # Issue #5472：删行即「无凭据」，解析缓存必须同步失效（与 clear 同口径，
    # 否则 60s TTL 内解析器仍可能返回已删 token）。
    _invalidate_token_resolve_cache(repo_key)
    return affected


def delete_repo_credentials(repo_key: str, cred_types: list[str] | tuple[str, ...]) -> int:
    """**多行同事务**删除：一次 `_any_tx()` 内清掉多个 cred_type（返回总删除行数）。

    为什么需要（Issue #5464 复审 CS3-08）：解绑要同时删 `bot` 与 `webhook` 两行，
    拆成两次 `delete_repo_credential_value` 就是两个独立事务，中途失败会留下
    「bot 已删、webhook 仍在」的半清状态。与 `upsert_repo_credentials` 对称。
    """
    total = 0
    with _any_tx() as c:
        for cred_type in cred_types:
            cur = c.execute(_any_sql("repo_cred_delete"), (repo_key, cred_type))
            total += int(getattr(cur, "rowcount", 0) or 0)
    return total


def upsert_repo_credentials(repo_key: str, items: list[tuple[str, str]],
                            updated_at: str) -> list[dict]:
    """**多行同事务**幂等 upsert：一次 `_any_tx()` 内写多条 (cred_type, value)。

    与 `upsert_repo_credential_value` 共用同一套两步法语句（UPDATE → rowcount==0 →
    INSERT → 撞唯一约束再 UPDATE），差别只在事务边界：全局 bot token 换发要同时写
    `bot` 与 `webhook` 两行，拆成两次单条调用就会在两次提交之间留下「bot 已换、
    webhook 仍旧」的半写状态。返回列表与 items 同序（`{"action", "id"}`）。
    """
    from src.kernel.id_gen import uuid7_str

    out: list[dict] = []
    with _any_tx() as c:
        for cred_type, value in items:
            cur = c.execute(_any_sql("repo_cred_update"), (value, updated_at, repo_key, cred_type))
            if int(getattr(cur, "rowcount", 0) or 0) > 0:
                out.append({"action": "updated", "id": 0})
                continue
            try:
                new_id = uuid7_str()
                c.execute(_any_sql("repo_cred_insert"),
                          (new_id, repo_key, cred_type, value, updated_at))
                out.append({"action": "inserted", "id": new_id})
            except Exception:
                # 并发插入撞唯一约束 → retry UPDATE（与单条版同语义，同一事务内）
                c.execute(_any_sql("repo_cred_update"),
                          (value, updated_at, repo_key, cred_type))
                out.append({"action": "updated_after_conflict", "id": 0})
    # Issue #3740：多行写入生效后失效解析缓存（bot + webhook 同事务换发一次清）。
    _invalidate_token_resolve_cache(repo_key)
    return out


def list_repo_credential_rows(repo_key: str = "") -> list[tuple]:
    """仓库凭据行（id, repo_key, cred_type, value, updated_at；value 为密文，解密归调用方）。"""
    if repo_key:
        return [tuple(r) for r in read_all_any("repo_cred_rows_by_key", (repo_key,))]
    return [tuple(r) for r in read_all_any("repo_cred_rows")]


def clear_repo_credential_value(repo_key: str, updated_at: str, cred_type: str = "bot") -> int:
    """把指定类型凭据置空（默认 bot；返回影响行数）。"""
    affected = exec_any("repo_cred_clear", (updated_at, repo_key, cred_type))
    # Issue #3740：清空即「无凭据」，解析缓存必须跟着失效（否则仍返回已被清除的值）。
    _invalidate_token_resolve_cache(repo_key)
    return affected


def any_repo_credential(repo_keys: list[str]) -> bool:
    """任一仓库有非空凭据（has_bot 闸门 rc 感知）。"""
    keys = [k for k in (repo_keys or []) if k]
    if not keys:
        return False
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(f"SELECT 1 FROM grape_t_repo_credentials WHERE repo_key IN ({ph}) "
                  "AND value IS NOT NULL AND value != '' LIMIT 1", tuple(keys))
        return c.fetchone() is not None


def repo_keys_sharing_value(cred_type: str, values: tuple, prefix: str, exclude_repo: str) -> list[str]:
    """同一凭据值被哪些仓库共用（凭据泄漏排查用）。

    `prefix` 是**前缀字面量**（如 `gitcode:`），由本域按 substr 前缀相等过滤——
    不接受 `%` 通配：repo_key 前缀可带下划线，LIKE 会把其它平台静默算进来。
    """
    return [r[0] for r in read_all_any(
        "repo_cred_repos_by_value",
        (cred_type, values[0], values[1], len(prefix or ""), prefix or "", exclude_repo))]


def repo_bot_credential_pairs() -> list[tuple]:
    """全部 bot 凭据 (repo_key, 密文 value) 对（config_store 的跨域 JOIN 拆分后需要全量行）。"""
    return [tuple(r) for r in read_all_any("repo_bot_credential_pairs")]


def list_repo_keys_with_nonempty_credential(cred_type: str) -> list[str]:
    """有非空凭据的仓库 repo_key 列表（**保序**，不去重）。

    与 `repo_keys_with_nonempty_credential` 同一份具名查询，差别只在返回形态：
    该集合版给「本域侧 NOT EXISTS 等价过滤」用（顺序无关），此列表版给
    「逐个仓库巡检」的调用方用——原语句没有 ORDER BY，`fetchall()` 的行序即表序，
    换成 set 会打散巡检分批顺序，因此单独留一个保序入口，而不是让调用方自己排序。
    """
    rows = read_all_any("repo_cred_nonempty_keys", (cred_type,))
    return [r[0] for r in rows if r[0]]


def repo_keys_with_nonempty_credential(cred_type: str = "") -> set[str]:
    """有非空凭据的仓库集合（cred_type 为空 → 不限类型；供本域侧 NOT EXISTS 等价过滤）。"""
    if cred_type:
        rows = read_all_any("repo_cred_nonempty_keys", (cred_type,))
    else:
        rows = read_all_any("repo_cred_nonempty_keys_all")
    return {r[0] for r in rows if r[0]}


# ---------- 存量回填面（D90-N3 加密回填 / D99 空 id 断言）----------
#
# 这两步原在 mgmt 的 `user/credentials_backfill_n1.py` 里持 insight 游标直发 SQL——
# 表归 insight，SQL 只该留本域一份。下面三个入口把「读什么 / 改哪列」收回本域：
# 回填只写 `value` 列（**不动 updated_at**，与原 SQL 逐字一致），批量写在同一事务内
# 全成或全回滚；缺行不插入（回填不新增凭据行，与原 UPDATE 语义一致）。


def list_repo_credentials_with_nonempty_value() -> list[tuple]:
    """全部非空凭据行 `(repo_key, cred_type, value)`；value 未解密，判定归调用方。

    **保序**（无 ORDER BY，行序即表序）：加密回填逐行改写，行序不影响结果，但保持
    与改造前 `fetchall()` 同序，日志里的 `rows[:3]` 抽样可对齐。
    """
    return [tuple(r) for r in read_all_any("repo_cred_nonempty_rows")]


def update_repo_credential_values(pairs: list[tuple]) -> int:
    """批量改写凭据值：`[(repo_key, cred_type, value), ...]`，**同一事务**。

    复合键 `(repo_key, cred_type)` 定位；只写 value 列。任一条失败 → 整批回滚
    （调用方按「回填是幂等整批重放」的语义处理，不会留下半批密文半批明文）。
    返回提交条数；空列表零写、不取连接。
    """
    items = [tuple(p) for p in (pairs or [])]
    if not items:
        return 0
    with _any_tx() as c:
        for repo_key, cred_type, value in items:
            c.execute(_any_sql("repo_cred_value_only_update"), (value, repo_key, cred_type))
    return len(items)


def list_repo_credentials_without_id() -> list[tuple]:
    """`id` 为 NULL/空串的凭据行 `(repo_key, cred_type)`（D99 主键化后应恒空）。

    只读断言口：调用方据此告警「旧库未走新 DDL」，本域不做任何修补。
    """
    return [tuple(r) for r in read_all_any("repo_cred_empty_id_rows")]


# ---------- 指标留存维度（obs_metric_rollup 归 insight）----------

def rollup_dim_keys(exclude: str = "global") -> list[str]:
    """指标留存里出现过的维度键（默认排除平台汇总维度 `global`）。

    对应原管理台 `_all_rollup_dims()` 的平台视角：`scope=all` 逐维展开，
    `global` 维度由调用方单独按全局口径给，不重复枚举。
    口径照抄原 SQL：`dim_key != exclude`，空串维度（未标注维度）仍返回。
    """
    return [r[0] for r in read_all_any("rollup_dim_keys", (exclude,))]


__all__ += ["repo_credential_schema_ready", "reset_rc_schema_probe",
            "list_repo_credential_rows", "aggregate_llm_usage", "read_one_any", "read_all_any", "exec_any",
            "rollup_dim_keys", "record_api_latency_any",
            "repo_credential_value", "repo_credential_meta", "upsert_repo_credential_value",
            "upsert_repo_credentials",
            "clear_repo_credential_value", "any_repo_credential", "repo_keys_sharing_value",
            "repo_keys_with_nonempty_credential",
            "list_repo_credentials_with_nonempty_value", "update_repo_credential_values",
            "list_repo_credentials_without_id", "list_usage_detail_window", "USAGE_DETAIL_COLS"]


# ---------- 观测表聚合（obs_llm_usage 归 insight）----------

def aggregate_llm_usage(engine_ids: list[int]) -> list[tuple]:
    """按引擎聚合模型用量：返回 [(engine_id, model_key, model_raw, cnt, last_used), ...]。

    仅聚合模型名字段，不取 base_url/api_key（Issue #865 安全约束）。
    """
    ids = [int(x) for x in (engine_ids or []) if x]
    if not ids:
        return []
    ph = ",".join(["?"] * len(ids))
    with _any_cursor() as c:
        c.execute(
            f"SELECT engine_id, model_key, model_raw, COUNT(*) AS cnt, MAX(created_at) AS last_used "
            f"FROM obs_llm_usage WHERE engine_id IN ({ph}) "
            f"GROUP BY engine_id, model_key, model_raw", tuple(ids))
        return list(c.fetchall() or [])


# ---------- LLM 用量明细窗口读（obs_llm_usage 归 insight）：token 三级归因 ----------
#
# 原实现在 insight 侧 tokens.py 里发一条跨库宽 SQL（obs_llm_usage 左连接 agent_tasks）。
# `agent_tasks` 归 runtime，三库独立后本进程库里没有该表（视图 0）→ 整条语句 1146，
# 被调用方 except 吞成「空窗口」。跨域 JOIN 的正解是拆开：
#   ① 本域明细窗口读（本函数）；② runtime public `task_issue_ids()` 批量取映射；
#   ③ 调用方在 Python 内连接补 issue_id（缺失即 LEFT JOIN 的 NULL 侧）。
#
# 列序即 `USAGE_DETAIL_COLS`（读方按同一常量取键名，不在别处重排）；`?` 占位符，双方言同一文本。
# 首列 `id` 是分页游标（PK，插入序单调）：LIMIT 只是页大小，截断顺序由 ORDER BY 定死。

USAGE_DETAIL_COLS: tuple[str, ...] = (
    "id", "task_id", "agent_type", "engine_id", "repo_key", "run_kind", "run_id", "created_at",
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens",
    "cost_usd")

_USAGE_DETAIL_SQL = ("SELECT " + ", ".join(USAGE_DETAIL_COLS) +
                     " FROM obs_llm_usage WHERE created_at >= ? AND created_at <= ?")


def list_usage_detail_window(start_lo: str, start_hi: str, repo_keys=None, engine_ids=None,
                             task_id: str = "", limit: int = 20000, after_id: int = 0) -> list[tuple]:
    """窗口内 LLM 用量明细（不含 issue_id，见本节头注释）。

    过滤口径与 `tokens._scope` 一致：
    - `repo_keys` / `engine_ids` 两组谓词**OR** 连接并整体加括号；两组皆空 → 不过滤（L2）；
    - `engine_ids` 里的假值（0/空串）丢弃，`repo_keys` 保留调用方给出的全部候选（不逐项过滤）；
    - `task_id` 非空 → 追加等值过滤；`after_id` 非零 → 键集游标 `id > ?`（AND，不并入
      repo/engine 的 OR 组），供调用方分页取尽窗口；
    - `limit` 恒附加（页大小）；末尾 `ORDER BY id ASC` 使截断面确定（无序截断会按存储顺序
      丢弃任意行）。
    """
    conds: list[str] = []
    args: list = [start_lo, start_hi]
    for col, values, drop_falsy in (("repo_key", repo_keys, False),
                                    ("engine_id", engine_ids, True)):
        vals = [v for v in (values or []) if v is not None]
        if drop_falsy:
            vals = [v for v in vals if v]
        if not vals:
            continue
        marks = ",".join(["?"] * len(vals))
        conds.append(f"{col} IN ({marks})")
        args.extend(vals)
    sql = _USAGE_DETAIL_SQL
    if conds:
        sql += " AND (" + " OR ".join(conds) + ")"
    if task_id:
        sql += " AND task_id = ?"
        args.append(str(task_id))
    if int(after_id) > 0:
        sql += " AND id > ?"
        args.append(int(after_id))
    sql += " ORDER BY id ASC LIMIT ?"
    args.append(max(1, int(limit)))
    with _any_cursor() as c:
        c.execute(sql, tuple(args))
        return list(c.fetchall() or [])


# ---------- API 延迟流水（api_latency_log 归 insight）：任意拓扑薄写口 ----------
#
# 原实现在 api 的慢请求中间件里直发 `INSERT INTO api_latency_log ...` 到 api 进程主库，
# 外面裹 `except: pass`。三库拆分后 api 进程库没有该表（视图 0）→ 慢请求指标整体静默丢
# 失，且丢在 except 里看不出。表归 insight，写口只留本域。
#
# 列序与 source 字面量 `'backend'` 与改造前逐字一致（created_at 由列默认值
# `datetime('now')` 给，原 SQL 也不写这一列）；`?` 占位符，sqlite / MySQL 同一文本。

_LATENCY_INSERT_SQL = (
    "INSERT INTO api_latency_log (request_id, method, path, status, duration_ms, "
    "repo_key, user_id, source) VALUES (?,?,?,?,?,?,?,'backend')")


def record_api_latency_any(request_id: str, method: str, path: str, status,
                           duration_ms, repo_key: str = "", user_id: str = "") -> int:
    """后端慢请求延迟落库（任意拓扑，返回影响行数）。

    纯派生数据，不做幂等去重（与原实现一致：每次慢请求一行）；status/duration_ms
    原样透传，调用方传什么存什么（与改造前同一口径）。
    """
    with _any_cursor(write=True) as c:
        cur = c.execute(_LATENCY_INSERT_SQL,
                        (request_id, method, path, status, duration_ms,
                         repo_key or "", user_id or ""))
        return int(getattr(cur, "rowcount", 0) or 0)


def merge_gate_log_insert(row_id: str, repo_key: str, pr_number: int, phase: str,
                          decision: str, hits_json: str, created_at: str) -> None:
    """合并门禁决策落库（表归本域，api 侧只调本原语）。"""
    with _any_cursor(write=True) as c:
        c.execute(
            "INSERT INTO grape_t_merge_gate_log "
            "(id, repo_key, pr_number, phase, decision, hits_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (row_id, repo_key, int(pr_number or 0), phase, decision, hits_json, created_at))


# ---------- 观测埋点 / 用量账本 / 反馈脱敏（observability 子包归 insight）----------
#
# 跨域调用方原本直接 import `insight.observability.<模块>` 的内部实现（mgmt / runtime 共 13 个
# 文件、23 个调用点）。埋点口径与用量表都归本域，这些入口收回 public。
#
# 两条硬约束，改这里之前先读：
# 1. 转发体一律**函数内 import**：observability 各模块在加载期会反向 import runtime / mgmt 的
#    public（如 events → runtime 事件总线、master_usage → runtime.engine.usage_collect），
#    顶层 import 会立刻成环。
# 2. 转发**不改语义**：埋点函数本身已保证「绝不拖垮主链路」（内部 try/except），这里再包一层
#    只会把真实 bug 藏进第二层 except。参数与返回值一律原样透传。


def redact_issue_text(text: str | None, max_len: int = 2000) -> str:
    """Issue 正文脱敏（feedback 落库前打码，出转时再打码一次兜存量明文；两层皆幂等）。"""
    from src.domains.insight.observability.redact_issue_body import redact_issue_text as _impl
    return _impl(text, max_len)


def normalize_tokens(raw: dict) -> dict:
    """把各家引擎的用量字段归一成 input/output/cache_read/cache_write/reasoning。"""
    from src.domains.insight.observability.llm_usage import normalize_tokens as _impl
    return _impl(raw)


def pipeline_trace_id(repo_key: str, issue_id: str, task_id: str = "") -> str:
    """流水线级 trace id（同一 (仓库, issue) 恒等；无 issue 退回任务级 id）。"""
    from src.domains.insight.observability.trace import pipeline_trace_id as _impl
    return _impl(repo_key, issue_id, task_id)


def record_task_enqueued(task_id: str, source: str, runtime_id: int) -> None:
    """任务入队埋点。"""
    from src.domains.insight.observability import record_task_enqueued as _impl
    return _impl(task_id, source, runtime_id)


def record_task_dispatched(task_id: str, source: str, runtime_id: int,
                           queue_wait_seconds: float = -1) -> None:
    """任务被 claim / dispatched 埋点（含排队等待秒数，-1 表示未知）。"""
    from src.domains.insight.observability import record_task_dispatched as _impl
    return _impl(task_id, source, runtime_id, queue_wait_seconds)


def record_task_terminal(task_id: str, source: str, runtime_id: int, terminal_status: str,
                         run_seconds: float = -1, total_seconds: float = -1) -> None:
    """任务到达终态埋点。"""
    from src.domains.insight.observability import record_task_terminal as _impl
    return _impl(task_id, source, runtime_id, terminal_status, run_seconds, total_seconds)


def record_task_failed(task_id: str, source: str, runtime_id: int,
                       failure_reason: str = "") -> None:
    """任务失败埋点（与 `record_task_terminal` 分开：失败面额外记原因）。"""
    from src.domains.insight.observability import record_task_failed as _impl
    return _impl(task_id, source, runtime_id, failure_reason)


def record_repo_dispatch_lease_wait(repo_key: str, seconds: float) -> None:
    """Issue #3963：repo-dispatch 租约等待耗时直方图埋点（repo 维度）。"""
    from src.domains.insight.observability import record_repo_dispatch_lease_wait as _impl
    return _impl(repo_key, seconds)


def record_repo_dispatch_busy(repo_key: str) -> None:
    """Issue #3963：repo-dispatch 租约等待预算耗尽（busy）计数埋点。"""
    from src.domains.insight.observability import record_repo_dispatch_busy as _impl
    return _impl(repo_key)


def record_no_progress_scan_failure() -> None:
    """no_progress 扫描失败计数（runtime scheduler → insight Prometheus 指标）。"""
    from src.domains.insight.observability import record_no_progress_scan_failure as _impl
    return _impl()


def record_no_progress_redispatch(engine_switched: bool = False) -> None:
    """停摆重派计数（runtime scheduler → insight Prometheus 指标，Issue #6792）。"""
    from src.domains.insight.observability import (
        record_no_progress_redispatch as _impl,
    )
    return _impl(engine_switched)


def set_no_progress_redispatch_success_ratio(ratio) -> None:
    """刷新停摆重派成功率 Gauge（Issue #6792）。"""
    from src.domains.insight.observability import (
        set_no_progress_redispatch_success_ratio as _impl,
    )
    return _impl(ratio)


def record_llm_usage(provider: str, model: str, input_tokens: int, output_tokens: int,
                     cache_tokens: int = 0) -> None:
    """Prometheus 侧 LLM token 埋点（与用量台账同源）。"""
    from src.domains.insight.observability import record_llm_usage as _impl
    return _impl(provider, model, input_tokens, output_tokens, cache_tokens)


def record_usage(task_id: str, usages, source: str = "report", run_kind: str = "task",
                 run_id: str = "", attr: dict | None = None) -> int:
    """LLM 用量台账写入，返回实际写入/更新行数；异常在实现内吞掉，不上抛。"""
    from src.domains.insight.observability.llm_usage import record_usage as _impl
    return _impl(task_id, usages, source=source, run_kind=run_kind, run_id=run_id, attr=attr)

def record_broker_usage(task_id: str, events) -> int:
    """llm-broker 数据面 meter 网络事实行写入（契约 §7 v1）；异常内吞不上抛。

    跨域入口（runtime 域 embedded 数据面直调本函数，external 经控制面
    /api/runtime/llm-broker/usage 端点同函数落库——两档同一路径）。
    """
    from src.domains.insight.observability.llm_usage import record_broker_usage as _impl
    return _impl(task_id, events)


def record_broker_ctrl(task_id: str, result: str, node_id: str = "", ticket_fp: str = "",
                       key_fp: str = "", remote_ip: str = "", http_status: int = 0) -> bool:
    """LLM broker 控制面调用审计（阶段 1 加固）。

    返回 True=已落库；False=失败（实现内记 ERROR + 计数，不静默）。
    审计不得影响端点可用性，因此不向上抛。
    """
    from src.domains.insight.observability.broker_ctrl_audit import safe_record
    return safe_record(task_id=task_id, result=result, node_id=node_id, ticket_fp=ticket_fp,
                       key_fp=key_fp, remote_ip=remote_ip, http_status=http_status)


def task_model_summary(task_id: str, runtime_id: int = 0) -> dict:
    """任务执行模型的统一取值口径（用量优先、配置模型回落、皆空 unknown）。"""
    from src.domains.insight.observability.llm_usage import task_model_summary as _impl
    return _impl(task_id, runtime_id)


def effective_model(m_key: Any, m_raw: Any = "") -> str:
    """读取侧统一模型名口径：model_key 无效（空/unknown）回落 model_raw，仍无效归一 unknown。"""
    from src.domains.insight.observability.llm_usage import effective_model as _impl
    return _impl(m_key, m_raw)


def model_unknown() -> str:
    """模型名缺失/无效的哨兵值（写侧归一与 effective_model 共用，Issue #6456）。"""
    from src.domains.insight.observability.llm_usage import MODEL_UNKNOWN as _impl
    return _impl


def master_usage_for_task(task_id: str, engine: str, cwd: str = "", session_id: str = "",
                          **kwargs) -> Any:
    """取「通常有 agent_tasks 行」的一次运行用量采集器（透传 master_usage.for_task）。

    返回的是进程内采集器对象（`MasterRun` 实例，`.start()/.finish()` 就地采集），
    不是数据行——跨进程跑引擎的调用方仍应走 GSB，不在这里。
    """
    from src.domains.insight.observability.master_usage import for_task as _impl
    return _impl(task_id, engine, cwd=cwd, session_id=session_id, **kwargs)


def master_run(*args, **kwargs) -> Any:
    """构造一次主控机内引擎运行的用量采集器（形状同 `master_usage.MasterRun`）。

    只做构造转发：调用方拿到的是真实实例，`attr` 归属口径与直接构造完全一致。
    """
    from src.domains.insight.observability.master_usage import MasterRun as _impl
    return _impl(*args, **kwargs)


def new_run_id(prefix: str) -> str:
    """给「一次运行」造主体标识（调用点拿不到现成 id 时用）。"""
    from src.domains.insight.observability.master_usage import new_run_id as _impl
    return _impl(prefix)


__all__ += ["redact_issue_text", "normalize_tokens", "pipeline_trace_id",
            "record_task_enqueued", "record_task_dispatched", "record_task_terminal",
            "record_task_failed", "record_no_progress_scan_failure",
            "record_no_progress_redispatch",
            "set_no_progress_redispatch_success_ratio",
            "record_llm_usage", "record_usage",
            "record_repo_dispatch_lease_wait", "record_repo_dispatch_busy",
            "task_model_summary", "effective_model", "model_unknown", "master_usage_for_task", "master_run", "new_run_id"]


# ===== observability 观测面（告警/循环/缺口/事件视图/指标序列/SLO/日志/注册表）=====
# 管理台与 runtime 只经本方 public 取用，不再 import
# `src.domains.insight.observability.*` 内部模块（跨域 import 收敛）。


def list_alert_rules(level: str = "") -> list:
    """全部告警规则（`level=''` 不过滤）。"""
    from src.domains.insight.observability import alerts as _impl
    return _impl.list_rules(level)


def set_alert_rule_policy(rule_id: int, payload: dict) -> dict:
    """写告警规则策略字段，返回 `{ok, applied, errors}`。"""
    from src.domains.insight.observability import alerts as _impl
    return _impl.set_rule_policy(int(rule_id), dict(payload or {}))


def alert_severities() -> list:
    """告警严重度取值全集（顺序即优先级）。常量以函数暴露，避免跨域再导出。"""
    from src.domains.insight.observability import alert_policy as _impl
    return list(_impl.SEVERITIES)


def alert_aggregate_modes() -> list:
    """聚合模式取值全集。"""
    from src.domains.insight.observability import alert_policy as _impl
    return list(_impl.AGG_MODES)


def obs_loop_snapshot() -> list:
    """观测后台循环健康快照（进程内）。"""
    from src.domains.insight.observability import loops as _impl
    return _impl.snapshot()


def obs_loop_beat(name: str) -> None:
    """跨域契约口：标记某个后台循环本轮正常（mgmt 触发 runtime 对账等）。"""
    from src.domains.insight.observability import loops as _impl
    _impl.beat(str(name))


def obs_loop_fail(name: str, err: Any = "") -> None:
    """跨域契约口：标记某个后台循环本轮失败。"""
    from src.domains.insight.observability import loops as _impl
    _impl.fail(str(name), err)


def obs_silent_targets(include_retired: bool = True) -> dict:
    """静默目标名单（应报数却没报的设备/仓库）。"""
    from src.domains.insight.observability import gap as _impl
    return _impl.silent_targets(include_retired=bool(include_retired))


def unified_events(user: dict, sources=None, state: str = "", repo: str = "", limit: int = 100,
                   allow_audit: bool = False, global_scope: bool = False, q=None,
                   before=None) -> dict:
    """统一事件视图（用户面/管理台同一聚合口径）。"""
    from src.domains.insight.observability import events_view as _impl
    return _impl.unified_events(dict(user or {}), sources=sources, state=state, repo=repo,
                                limit=int(limit), allow_audit=bool(allow_audit),
                                global_scope=bool(global_scope), q=q, before=before)


def metric_series(metrics, dim_keys, start, end, resolution: str = "minute") -> dict:
    """业务指标时间序列（按桶聚合）。"""
    from src.domains.insight.observability import metric_rollup as _impl
    return _impl.series(list(metrics or []), list(dim_keys or []), start, end, resolution)


def metric_rollup_status() -> dict:
    """rollup 读侧状态（available + 末端桶滞后分钟），供路由显式下发（Issue #4336）。"""
    from src.domains.insight.observability import metric_rollup as _impl
    return _impl.rollup_status()


def metric_resolutions() -> list:
    """序列分辨率取值（minute/hour）。"""
    from src.domains.insight.observability import metric_rollup as _impl
    return [_impl.RES_MINUTE, _impl.RES_HOUR]


def all_metrics() -> list:
    """可查指标名全集。"""
    from src.domains.insight.observability import metric_rollup as _impl
    return list(_impl.ALL_METRICS)


def metric_global_dim() -> str:
    """平台汇总维度的 dim_key。"""
    from src.domains.insight.observability import metric_rollup as _impl
    return _impl.DIM_GLOBAL


def list_slo_summaries(global_scope: bool = False, repo: str = "", user=None, now=None) -> list:
    """SLO 列表（不含燃尽序列）。"""
    from src.domains.insight.observability import slo as _impl
    return _impl.list_summaries(user=user, global_scope=bool(global_scope), now=now, repo=repo)


def slo_detail(slo_id: int, global_scope: bool = False, repo: str = "", user=None,
               now=None):
    """单条 SLO 详情（含燃尽序列）；不存在/不可见 → None。"""
    from src.domains.insight.observability import slo as _impl
    return _impl.detail(int(slo_id), user=user, global_scope=bool(global_scope), now=now,
                        repo=repo)


def create_slo(name: str, sli_type: str, scope_type: str = "global", scope_key: str = "",
               target: float = 0.99, window_days: int = 30, threshold_json: str = "{}",
               created_by: str = "") -> int:
    """建 SLO，返回 id。"""
    from src.domains.insight.observability import slo as _impl
    return _impl.create_slo(name, sli_type, scope_type=scope_type, scope_key=scope_key,
                            target=target, window_days=window_days,
                            threshold_json=threshold_json, created_by=created_by)


def update_slo(slo_id: int, target=None, window_days=None, threshold_json=None,
               enabled=None) -> bool:
    """改 SLO 目标/窗口/开关；不存在 → False。"""
    from src.domains.insight.observability import slo as _impl
    return _impl.update_slo(int(slo_id), target=target, window_days=window_days,
                            threshold_json=threshold_json, enabled=enabled)


def get_slo(slo_id: int):
    """取单条 SLO 原始行；不存在 → None。"""
    from src.domains.insight.observability import slo as _impl
    return _impl.get_slo(int(slo_id))


def ingest_logs(records: list, default_source: str = "master") -> int:
    """批量落 obs 日志（返回写入行数）。"""
    from src.domains.insight.observability import logs as _impl
    return _impl.ingest(list(records or []), default_source=default_source)


def prometheus_registry():
    """insight 的 Prometheus 收集器注册表对象（跨域 Counter/Gauge 需挂同一个 registry）。"""
    from src.domains.insight.observability import registry as _reg
    return _reg


def emit_event(event_type: str, task_id: str = "", payload=None) -> None:
    """向观测事件总线发一条事件（进程内总线；跨进程请走 GSB）。"""
    from src.domains.insight.observability.events import Event as _Event
    from src.domains.insight.observability.events import bus as _bus
    _bus.publish(_Event(type=event_type, task_id=task_id, payload=payload))


def resolve_error_messages(errors: list, lang: str = "zh") -> list:
    """R16.2.2: errors 数组按 error_code 补 localized_message（保留原文，JSON 友好）。"""
    from src.domains.insight.routes.dashboard import _resolve_error_messages as _impl
    return _impl(errors, lang)


def token_fingerprint(value: Any) -> str:
    """webhook 验签 token 指纹（`sha256:<12>`；空值 → `absent`）——#3897/#3750 唯一实现。"""
    from src.domains.insight.observability.webhook_rejects import token_fingerprint as _impl
    return _impl(value)


def reject_reason(token: Any) -> str:
    """webhook 验签拒绝原因（`absent`=没带 token / `mismatch`=带了但不匹配）——日志与落库共用。"""
    from src.domains.insight.observability.webhook_rejects import reject_reason as _impl
    return _impl(token)


def record_webhook_reject(repo_key: str, provider: str = "", event: str = "", ip: str = "",
                          token: str = "", expected: str = "") -> bool:
    """记录一次 webhook 验签拒绝（#3750）：有界队列落 `grape_t_obs_webhook_rejects` + 计数器自增。

    幂等键由调用方流量天然保证（每次 403 一条事实）；任何异常都不上抛，绝不改变 403 返回。
    """
    from src.domains.insight.observability.webhook_rejects import record_reject as _impl
    return _impl(repo_key=repo_key, provider=provider, event=event, ip=ip,
                 token=token, expected=expected)


def webhook_reject_aggregates(since_iso: str, reasons) -> list:
    """按仓聚合窗口内密钥类 webhook 拒绝（Issue #5374 复审：跨域读走内部接口）。

    失败（表缺失/域连接不可用）会抛出，调用方必须计入错误而不是当成「没有拒绝」。
    """
    from src.domains.insight.observability.webhook_rejects import aggregate_recent as _impl
    return _impl(since_iso, reasons)


def audit_track_event(event_type: str, detail: dict | None = None) -> None:
    """写一条 insight 域审计留痕（C3）：跨域写操作经内部接口，不直连域表。"""
    from src.domains.insight.track.store import audit as _impl
    return _impl(event_type, detail=detail)


def record_runtime_credential_reject(token: str = "", ip: str = "", method: str = "",
                                     path: str = "", reason: str = "not_found",
                                     credential_id: int = 0, credential_status: str = "") -> bool:
    """记录一次 runtime 凭据拒绝（#3751）：有界队列落 `grape_t_obs_runtime_credential_rejects` + 计数器。

    指纹由 insight 侧统一计算（`sha256:<12>`），调用方只传原始 token——避免日志口径与
    落库口径各算一套。任何异常都不上抛，绝不改变 401 返回。
    """
    from src.domains.insight.observability.runtime_credential_rejects import record_reject as _impl
    return _impl(token=token, ip=ip, method=method, path=path, reason=reason,
                 credential_id=credential_id, credential_status=credential_status)


def accept_runtime_credential_log_sample(token_fp: str, ip: str = "") -> bool:
    """#3751：同一 (指纹, IP) 维度的 WARNING 是否需要输出（每窗口最多 1 条，防日志放大）。"""
    from src.domains.insight.observability.runtime_credential_rejects import accept_log_sample as _impl
    return _impl(token_fp=token_fp, ip=ip)


def clean_runtime_credential_ip(ip: str = "") -> str:
    """#3751：来源 IP 归一（截断到 `MAX_IP_LEN`）——日志、采样键、台账三处共用同一口径。"""
    from src.domains.insight.observability.runtime_credential_rejects import clean_ip as _impl
    return _impl(ip)


def clean_runtime_credential_path(path: str = "") -> str:
    """#3751：被拒路径归一（剥 query/片段并截断），日志与台账共用。"""
    from src.domains.insight.observability.runtime_credential_rejects import clean_path as _impl
    return _impl(path)


__all__ += ["list_alert_rules", "set_alert_rule_policy", "alert_severities",
            "alert_aggregate_modes", "obs_loop_snapshot", "obs_silent_targets",
            "unified_events", "metric_series", "metric_resolutions", "all_metrics",
            "metric_rollup_status",
            "metric_global_dim", "list_slo_summaries", "slo_detail", "create_slo",
            "update_slo", "get_slo", "ingest_logs", "prometheus_registry", "emit_event",
            "resolve_error_messages", "token_fingerprint", "reject_reason",
            "record_webhook_reject", "webhook_reject_aggregates",
            "audit_track_event", "record_runtime_credential_reject",
            "accept_runtime_credential_log_sample", "clean_runtime_credential_ip",
            "clean_runtime_credential_path"]
