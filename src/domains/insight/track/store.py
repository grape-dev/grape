"""落库：复用 observability 的 BoundedRowWriter（有界队列 + 后台消费线程 + 批量写入）。

- 幂等：`INSERT OR IGNORE` + `UNIQUE(event_id)`（mysql_compat 自动转 MySQL 的 INSERT IGNORE）
- 背压：队满丢弃并计数（dropped），绝不阻塞请求线程
- 维度：repo_key → repo_dim_id、raw_node → node_kind，走换码表 + 进程内缓存
"""
import json
import threading
import time
from datetime import datetime, timezone, timedelta

from src.domains.insight.observability.bounded_writer import BoundedRowWriter
from src.kernel.config import log
from src.kernel.db_registry import cursor_for
from src.kernel.session_manager import db, db_lock

CST = timezone(timedelta(hours=8))

#: 客户端时钟允许的偏差；超出即视为时钟错乱/伪造，整条事件按服务器时间落库
CLOCK_SKEW_MS = 7 * 24 * 3600 * 1000

_INSERT_SQL = (
    "INSERT OR IGNORE INTO obs_track_event "
    "(event_id, day, name, type, app_id, app_version, channel, user_id, org_id, "
    " device_id, session_id, page_id, repo_dim_id, node_kind, anon, props_json, sample_rate, "
    " client_ts, ip_hash, source) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)

#: 队列 5000 事件、每批 200 条（与方案 §6.2 一致）
writer = BoundedRowWriter(
    label="obs-track",
    insert_sql=_INSERT_SQL,
    batch_size=200,
    db_domain="insight",
    maxsize=5000,
    thread_name="obs-track-writer",
)

_repo_cache: dict[str, int] = {}
_node_cache: dict[tuple[str, str], str] = {}
_cache_lock = threading.Lock()

#: 场景节点原始标识 → 标准枚举；未命中归 other
_NODE_KIND_ALIASES = {
    "vod": "vod", "sync": "vod",
    "issue": "issue", "plan": "issue",
    "coding": "coding", "code": "coding",
    "qa": "qa", "test": "qa", "qa_gate": "qa",
    "sre": "sre", "deploy": "sre", "release": "sre",
}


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


def repo_dim_id(repo_key: str) -> int:
    """repo_key → 内部数字 id；事件表只存数字，仓库名只在这里出现。"""
    if not repo_key:
        return 0
    with _cache_lock:
        hit = _repo_cache.get(repo_key)
    if hit is not None:
        return hit
    dim = 0
    try:
        with db_lock:
            db.execute("INSERT OR IGNORE INTO obs_track_dim_repo (repo_key) VALUES (?)", (repo_key,))
            row = db.execute(
                "SELECT repo_dim_id FROM obs_track_dim_repo WHERE repo_key=?", (repo_key,)
            ).fetchone()
            if row:
                dim = int(row[0])
            db.commit()
    except Exception as e:  # noqa: BLE001 - 换码失败不该阻断埋点落库
        log.warning(f"obs-track: repo_dim 换码失败: {e}")
        return 0
    with _cache_lock:
        _repo_cache[repo_key] = dim
    return dim


def node_kind(app_id: str, raw_node: str) -> str:
    """原始节点标识 → 标准枚举（同时保留原值在 events.props 里）。"""
    if not raw_node:
        return "other"
    key = (app_id, raw_node)
    with _cache_lock:
        hit = _node_cache.get(key)
    if hit:
        return hit
    kind = _NODE_KIND_ALIASES.get(raw_node.strip().lower(), "other")
    try:
        with db_lock:
            db.execute(
                "INSERT OR IGNORE INTO obs_track_dim_node (app_id, raw_node, node_kind) "
                "VALUES (?, ?, ?)",
                (app_id, raw_node[:64], kind),
            )
            db.commit()
    except Exception:  # noqa: BLE001
        pass
    with _cache_lock:
        _node_cache[key] = kind
    return kind


def build_row(evt: dict, meta: dict, *, user_id: str = "", org_id: str = "",
              anon: bool = False, ip_hash: str = "", source: str = "client") -> tuple:
    """组装一行 obs_track_event（列序必须与 _INSERT_SQL 一致）。

    - `node_kind`：事件携带 `props.node`（或 `repo_ref` 之外的原始节点标识）时归一到标准枚举；
      原始值仍留在 `props_json`（只进不查）。
    - `client_ts`：偏差超过 7 天按服务器时间落库，并记一次 `clock_skew` 拒收计数。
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
        user_id,
        org_id,
        meta.get("device_id", ""),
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

    计数必须**累加**：`obs_track_ingest_reject` 是「未注册事件/枚举错误/时钟错乱」的唯一观测点，
    只 INSERT 不 UPDATE 会让 cnt 永远停在首次数值，这一层等于没有。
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
                    "UPDATE obs_track_ingest_reject SET cnt = cnt + ? "
                    "WHERE day = ? AND reason = ? AND event_name = ?",
                    (cnt, day, reason, name),
                )
                if cur.rowcount:
                    continue
                # 首见：先落 0 行（并发下可能被别人先插，IGNORE 掉），再统一累加
                c.execute(
                    "INSERT OR IGNORE INTO obs_track_ingest_reject (day, reason, event_name, cnt) "
                    "VALUES (?, ?, ?, 0)",
                    (day, reason, name),
                )
                c.execute(
                    "UPDATE obs_track_ingest_reject SET cnt = cnt + ? "
                    "WHERE day = ? AND reason = ? AND event_name = ?",
                    (cnt, day, reason, name),
                )
            # 自有 DSN 分支是 autocommit，无需 commit；单库回落分支由 cursor_for 提交。
            # 漏提交的表现是「无异常、无日志、行始终不存在」——本缺陷最初就是这样漏掉一轮的。
    except Exception as e:  # noqa: BLE001 - 拒收台账失败不能影响主流程
        log.warning(f"obs-track: 拒收台账写入失败: {e}")


def stats() -> dict:
    return writer.stats()