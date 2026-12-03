"""落库：复用 observability 的 BoundedRowWriter（有界队列 + 后台消费线程 + 批量写入）。

- 幂等：`INSERT OR IGNORE` + `UNIQUE(event_id)`（mysql_compat 自动转 MySQL 的 INSERT IGNORE）
- 背压：队满丢弃并计数（dropped），绝不阻塞请求线程
- 维度：repo_key → repo_dim_id(UUID)、raw_node → node_kind，走换码表 + 进程内 LRU 缓存
- 主键：A12 口径，字符串 UUID 由 `BoundedRowWriter(uuid_id=True)` 在落库前生成
- 库连接：**全部**走 `cursor_for("insight", write=True)`（A11：域表只许域连接取数，
  不碰进程级 `db` / `db_lock`——历史上批扫描占全局锁导致请求 504）
"""
import json
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone, timedelta

from src.domains.insight.observability.bounded_writer import BoundedRowWriter
from src.domains.insight.track import ddl, privacy
from src.kernel.config import log
from src.kernel.db_registry import cursor_for

CST = timezone(timedelta(hours=8))

#: 客户端时钟允许的偏差；超出即视为时钟错乱/伪造，整条事件按服务器时间落库。
#: 数值出处：docs/track-ingest-budget.md「client_ts 偏差窗口」（五源：伪造时间戳可把事件
#: 塞进任意 day 分区，窗口越宽历史分区被污染的时间越长；7 天与 SDK 本地队列上限对齐）。
CLOCK_SKEW_MS = 7 * 24 * 3600 * 1000

#: 事件表保留期（天）。rationale 见 docs/track-ingest-budget.md「保留期」，90 天覆盖季度看板，
#: 长周期由 grape_t_obs_track_rollup 承担。
RETENTION_DAYS = 90

_INSERT_SQL = (
    f"INSERT OR IGNORE INTO {ddl.TABLE_EVENT} "
    "(id, event_id, day, name, type, app_id, app_version, channel, user_id, org_id, "
    " device_id, session_id, page_id, repo_dim_id, node_kind, anon, props_json, sample_rate, "
    " client_ts, ip_hash, source) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)

#: 队列 5000 事件、每批 200 条（rationale：docs/track-ingest-budget.md「队列与批量」）
writer = BoundedRowWriter(
    label="obs-track",
    insert_sql=_INSERT_SQL,
    batch_size=200,        # rationale: docs/track-ingest-budget.md「队列与批量」
    db_domain="insight",
    maxsize=5000,          # rationale: 同上（50 QPS × 100s 缓冲）
    thread_name="obs-track-writer",
    uuid_id=True,
)

#: 换码缓存上限：键来自客户端（repo_ref / props.node），无上限就是内存放大器（双轨 CS4）。
_DIM_CACHE_MAX = 4096
_repo_cache: "OrderedDict[str, str]" = OrderedDict()
_node_cache: "OrderedDict[tuple[str, str], str]" = OrderedDict()
_cache_lock = threading.Lock()

#: 场景节点原始标识 → 标准枚举；未命中归 other
_NODE_KIND_ALIASES = {
    "vod": "vod", "sync": "vod",
    "issue": "issue", "plan": "issue",
    "coding": "coding", "code": "coding",
    "qa": "qa", "test": "qa", "qa_gate": "qa",
    "sre": "sre", "deploy": "sre", "release": "sre",
}

#: 换码失败计数（health 暴露；写失败不能只吞在日志里）
_dim_errors = {"repo": 0, "node": 0}


def _cache_get(cache, key):
    with _cache_lock:
        hit = cache.get(key)
        if hit is not None:
            cache.move_to_end(key)
        return hit


def _cache_put(cache, key, value) -> None:
    with _cache_lock:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > _DIM_CACHE_MAX:
            cache.popitem(last=False)


def start_writer() -> None:
    """幂等启动后台线程（insight 进程 lifespan 里调用一次）。"""
    writer.start()


def local_day(ts_ms: int) -> str:
    """UTC+8 本地日（库里存 UTC，day 冗余成本地日，便于按天聚合）。"""
    if not ts_ms:
        return datetime.now(CST).strftime("%Y-%m-%d")
    return datetime.fromtimestamp(ts_ms / 1000, CST).strftime("%Y-%m-%d")


def clamp_ts(ts_ms: int) -> tuple[int, bool]:
    """钳制客户端时间戳：偏差超过 7 天即认为时钟错乱或伪造，改用服务器时间。

    返回 `(生效时间戳, 是否被钳制)`。缺少时间戳（0）按服务器时间落库、不算偏差——
    客户端本来就可能不带 ts，这不属于"时间造假"。
    """
    now_ms = int(time.time() * 1000)
    if not ts_ms:
        return now_ms, False
    if abs(ts_ms - now_ms) > CLOCK_SKEW_MS:
        return now_ms, True
    return ts_ms, False


def repo_dim_id(repo_key: str) -> str:
    """repo_key → 仓库维度 UUID；事件表只存 UUID，仓库名只在这一张维度表里出现。"""
    if not repo_key:
        return ""
    hit = _cache_get(_repo_cache, repo_key)
    if hit is not None:
        return hit
    dim = ""
    try:
        with cursor_for("insight", write=True) as c:
            c.execute(
                f"INSERT OR IGNORE INTO {ddl.TABLE_DIM_REPO} (repo_dim_id, repo_key) VALUES (?, ?)",
                (uuid.uuid4().hex, repo_key),
            )
            row = c.execute(
                f"SELECT repo_dim_id FROM {ddl.TABLE_DIM_REPO} WHERE repo_key=?", (repo_key,)
            ).fetchone()
            if row:
                dim = str(row[0])
    except Exception as e:  # noqa: BLE001 - 换码失败不该阻断埋点落库
        _dim_errors["repo"] += 1
        log.warning(f"obs-track: repo_dim 换码失败: {e}")
        return ""
    _cache_put(_repo_cache, repo_key, dim)
    return dim


def node_kind(app_id: str, raw_node: str) -> str:
    """原始节点标识 → 标准枚举（同时保留原值在 events.props 里）。"""
    if not raw_node:
        return "other"
    key = (app_id, raw_node)
    hit = _cache_get(_node_cache, key)
    if hit:
        return hit
    kind = _NODE_KIND_ALIASES.get(raw_node.strip().lower(), "other")
    try:
        with cursor_for("insight", write=True) as c:
            c.execute(
                f"INSERT OR IGNORE INTO {ddl.TABLE_DIM_NODE} (id, app_id, raw_node, node_kind) "
                "VALUES (?, ?, ?, ?)",
                (uuid.uuid4().hex, app_id, raw_node[:64], kind),
            )
    except Exception as e:  # noqa: BLE001
        _dim_errors["node"] += 1
        log.warning(f"obs-track: node 换码失败: {e}")
        return kind
    _cache_put(_node_cache, key, kind)
    return kind


def build_row(evt: dict, meta: dict, *, user_id: str = "", org_id: str = "",
              anon: bool = False, ip_hash: str = "", source: str = "client") -> tuple:
    """组装一行埋点事件（列序必须与 _INSERT_SQL 一致；id 由 writer 补在最前）。

    - `node_kind`：事件携带 `props.node`（或 `repo_ref` 之外的原始节点标识）时归一到标准枚举；
      原始值仍留在 `props_json`（只进不查）。
    - `client_ts`：偏差超过 7 天按服务器时间落库，并记一次 `clock_skew` 拒收计数。
    - 隐私（C1）：`user_id / org_id / device_id` 入库前统一走 `privacy.*_ref`
      做 PBKDF2 伪名化，库内不落明文标识；同一标识摘要确定，去重与聚合口径不变。
    """
    app_id = meta.get("app_id", "")
    dim = repo_dim_id(evt.get("repo_ref", ""))
    raw_node = str((evt.get("props") or {}).get("node") or "")
    kind = node_kind(app_id, raw_node) if raw_node else ""
    ts, skewed = clamp_ts(int(evt.get("client_ts") or 0))
    day = local_day(ts)
    if skewed:
        record_rejects(local_day(0), [("clock_skew", evt.get("name", ""))])
    return (
        evt["event_id"],
        day,
        evt["name"],
        evt["type"],
        app_id,
        meta.get("app_version", ""),
        meta.get("channel", ""),
        privacy.user_ref(user_id),
        privacy.org_ref(org_id),
        privacy.device_ref(meta.get("device_id", "")),
        meta.get("session_id", ""),
        evt.get("page_id", ""),
        dim,
        kind,
        1 if anon else 0,
        json.dumps(evt.get("props") or {}, ensure_ascii=False, sort_keys=True),
        float(evt.get("sample", 1)),
        ts,
        ip_hash,
        source,
    )


def record_rejects(day: str, pairs: list[tuple[str, str]]) -> None:
    """把拒收原因聚合成计数（不存原始 payload）。

    计数必须**累加**：`grape_t_obs_track_ingest_reject` 是「未注册事件/枚举错误/时钟错乱」
    的唯一观测点，只 INSERT 不 UPDATE 会让 cnt 永远停在首次数值，这一层等于没有。
    写法用「先 UPDATE，未命中再 INSERT，再 UPDATE」——SQLite 与 MySQL 通用，
    不依赖 `ON CONFLICT` / `ON DUPLICATE KEY` 这类方言语法。
    """
    if not pairs:
        return
    counts: dict[tuple[str, str], int] = {}
    for reason, name in pairs:
        counts[(reason, (name or "")[:64])] = counts.get((reason, (name or "")[:64]), 0) + 1
    try:
        # 走 cursor_for("insight")：本域有自有 DSN 时用域连接（autocommit），
        # **不拿进程级 db_lock**；单库/测试拓扑才回落主库 + 锁（由 cursor_for 负责提交）。
        # 拒收台账是高频热路径（拒收风暴时每条被拒事件都会进来），
        # 挂全局锁会与写路径串行（历史上有批扫描占锁导致 504 的事故）。
        with cursor_for("insight", write=True) as c:
            for (reason, name), cnt in counts.items():
                reason = reason[:32]
                cur = c.execute(
                    f"UPDATE {ddl.TABLE_REJECT} SET cnt = cnt + ? "
                    "WHERE day = ? AND reason = ? AND event_name = ?",
                    (cnt, day, reason, name),
                )
                if cur.rowcount:
                    continue
                # 首见：先落 0 行（并发下可能被别人先插，IGNORE 掉），再统一累加
                c.execute(
                    f"INSERT OR IGNORE INTO {ddl.TABLE_REJECT} (id, day, reason, event_name, cnt) "
                    "VALUES (?, ?, ?, ?, 0)",
                    (uuid.uuid4().hex, day, reason, name),
                )
                c.execute(
                    f"UPDATE {ddl.TABLE_REJECT} SET cnt = cnt + ? "
                    "WHERE day = ? AND reason = ? AND event_name = ?",
                    (cnt, day, reason, name),
                )
            # 自有 DSN 分支是 autocommit，无需 commit；单库回落分支由 cursor_for 提交。
            # 漏提交的表现是「无异常、无日志、行始终不存在」——本缺陷最初就是这样漏掉一轮的。
    except Exception as e:  # noqa: BLE001 - 拒收台账失败不能影响主流程
        log.warning(f"obs-track: 拒收台账写入失败: {e}")


def audit(event_type: str, *, actor_user_id: str = "", app_id: str = "",
          device_id: str = "", ip: str = "", detail: dict | None = None) -> None:
    """埋点域自有的审计留痕（C3）：非查询类写操作必须落一行。

    为什么不写 `audit_logs`（mgmt 归属）：A11 规定域表只许域连接取数，跨域写要经内部接口；
    这里改用本域自有的 `grape_t_obs_track_audit`，归属 insight，走 `cursor_for("insight")`。
    失败只打日志不抛错——审计写失败不能反过来阻断签发/上报。
    """
    try:
        with cursor_for("insight", write=True) as c:
            c.execute(
                f"INSERT OR IGNORE INTO {ddl.TABLE_AUDIT} "
                "(id, event_type, actor_user_id, app_id, device_id, ip, detail_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (uuid.uuid4().hex, event_type[:48], privacy.user_ref(actor_user_id)[:32],
                 app_id[:32], privacy.device_ref(device_id)[:40], ip[:64],
                 json.dumps(detail or {}, ensure_ascii=False, sort_keys=True)),
            )
    except Exception as e:  # noqa: BLE001
        log.warning(f"obs-track: 审计写入失败 event={event_type}: {e}")


def cleanup(days: int = RETENTION_DAYS, batch: int = 5000) -> int:
    """按天删过期事件与过期拒收计数（A7 保留期任务）；返回删除行数。

    分批删：单次 DELETE 过大在 MySQL 上会长时间持锁（双轨 CS4 同口径）。
    """
    cutoff = (datetime.now(CST) - timedelta(days=int(days))).strftime("%Y-%m-%d")
    removed = 0
    try:
        with cursor_for("insight", write=True) as c:
            for table, col in ((ddl.TABLE_EVENT, "day"), (ddl.TABLE_REJECT, "day"),
                               (ddl.TABLE_AUDIT, "created_at")):
                while True:
                    cur = c.execute(
                        f"DELETE FROM {table} WHERE {col} < ? "
                        f"ORDER BY {col} LIMIT {int(batch)}" if _mysql() else
                        f"DELETE FROM {table} WHERE rowid IN "
                        f"(SELECT rowid FROM {table} WHERE {col} < ? LIMIT {int(batch)})",
                        (cutoff,),
                    )
                    n = int(getattr(cur, "rowcount", 0) or 0)
                    removed += n
                    if n < int(batch):
                        break
    except Exception as e:  # noqa: BLE001 - 清理失败不影响收数
        log.warning(f"obs-track: 过期清理失败: {e}")
        return removed
    if removed:
        log.info(f"obs-track: 清理 {cutoff} 之前的数据 {removed} 行（保留 {days} 天）")
    return removed


def _mysql() -> bool:
    from src.kernel.mysql_compat import get_db_backend

    try:
        return get_db_backend() == "mysql"
    except Exception:  # noqa: BLE001
        return False


_last_cleanup = {"ts": 0.0}
#: 清理节流：一天一次足够（A7），不另起线程，由周期任务调用。
CLEANUP_INTERVAL_SEC = 24 * 3600


def maybe_cleanup(interval: int = CLEANUP_INTERVAL_SEC, days: int = RETENTION_DAYS) -> int:
    now = time.time()
    if now - _last_cleanup["ts"] < interval:
        return 0
    _last_cleanup["ts"] = now
    return cleanup(days)


def stats() -> dict:
    return {**writer.stats(), "dim_errors": dict(_dim_errors),
            "dim_cache": {"repo": len(_repo_cache), "node": len(_node_cache)}}