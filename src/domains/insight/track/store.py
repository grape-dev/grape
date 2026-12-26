import json
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone, timedelta

from src.domains.insight.observability.bounded_writer import BoundedRowWriter
from src.domains.insight.track import ddl, privacy
from src.kernel.agent_roles import _ROLE_ALIASES, role_to_legacy
from src.kernel.config import log
from src.kernel.db_registry import cursor_for

CST = timezone(timedelta(hours=8))

CLOCK_SKEW_MS = 7 * 24 * 3600 * 1000

RETENTION_DAYS = 90
VOICE_RETENTION_DAYS = 30

_INSERT_SQL = (
    f"INSERT OR IGNORE INTO {ddl.TABLE_EVENT} "
    "(id, event_id, day, name, type, app_id, app_version, channel, user_id, org_id, "
    " device_id, session_id, page_id, repo_dim_id, node_kind, anon, props_json, sample_rate, "
    " client_ts, ip_hash, source) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)

writer = BoundedRowWriter(
    label="obs-track",
    insert_sql=_INSERT_SQL,
    batch_size=200,
    db_domain="insight",
    maxsize=5000,
    thread_name="obs-track-writer",
    uuid_id=True,
)

_VOICE_INSERT_SQL = (
    f"INSERT OR IGNORE INTO {ddl.TABLE_VOICE} "
    "(id, app_id, kind, text, install_id, repo_ref, folded, client_ts, received_at) "
    "VALUES (?,?,?,?,?,?,?,?,?)"
)

voice_writer = BoundedRowWriter(
    label="obs-track-voice",
    insert_sql=_VOICE_INSERT_SQL,
    batch_size=100,
    db_domain="insight",
    maxsize=1000,
    thread_name="obs-track-voice-writer",
    uuid_id=True,
)

_DIM_CACHE_MAX = 4096
_repo_cache: "OrderedDict[str, str]" = OrderedDict()
_node_cache: "OrderedDict[tuple[str, str], str]" = OrderedDict()
_cache_lock = threading.Lock()

_NODE_KIND_ALIASES = {
    alias: role_to_legacy(role) for alias, role in _ROLE_ALIASES.items()
}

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
    writer.start()
    voice_writer.start()


def local_day(ts_ms: int) -> str:
    if not ts_ms:
        return datetime.now(CST).strftime("%Y-%m-%d")
    return datetime.fromtimestamp(ts_ms / 1000, CST).strftime("%Y-%m-%d")


def clamp_ts(ts_ms: int) -> tuple[int, bool]:
    now_ms = int(time.time() * 1000)
    if not ts_ms:
        return now_ms, False
    if abs(ts_ms - now_ms) > CLOCK_SKEW_MS:
        return now_ms, True
    return ts_ms, False


def repo_dim_id(repo_key: str) -> str:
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
    except Exception as e:
        _dim_errors["repo"] += 1
        log.warning(f"obs-track: repo_dim 换码失败: {e}")
        return ""
    _cache_put(_repo_cache, repo_key, dim)
    return dim


def node_kind(app_id: str, raw_node: str) -> str:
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
    except Exception as e:
        _dim_errors["node"] += 1
        log.warning(f"obs-track: node 换码失败: {e}")
        return kind
    _cache_put(_node_cache, key, kind)
    return kind


def build_row(evt: dict, meta: dict, *, user_id: str = "", org_id: str = "",
              anon: bool = False, ip_hash: str = "", source: str = "client") -> tuple:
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


def build_voice_row(item: dict, *, now_ms: int, folded: bool) -> tuple:
    return (
        item["app_id"],
        item["kind"],
        item["text"],
        privacy.device_ref(item.get("install_id", "")),
        item.get("repo_ref", "")[:256],
        1 if folded else 0,
        int(now_ms),
        int(now_ms),
    )


def record_rejects(day: str, pairs: list[tuple[str, str]]) -> None:
    if not pairs:
        return
    counts: dict[tuple[str, str], int] = {}
    for reason, name in pairs:
        counts[(reason, (name or "")[:64])] = counts.get((reason, (name or "")[:64]), 0) + 1
    try:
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
    except Exception as e:
        log.warning(f"obs-track: 拒收台账写入失败: {e}")


def audit(event_type: str, *, actor_user_id: str = "", app_id: str = "",
          device_id: str = "", ip: str = "", detail: dict | None = None) -> None:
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
    except Exception as e:
        log.warning(f"obs-track: 审计写入失败 event={event_type}: {e}")


# ── B2 C5-1: cleanup retention/batch — <undecided> placeholder ──
# <undecided: 需真实清理批量性能/保留窗口测量，env 可覆盖>
def cleanup_voice(days: int = VOICE_RETENTION_DAYS, batch: int = 5000) -> int:
    _now = datetime.now(CST)
    cutoff_ms = int((_now - timedelta(days=int(days))).timestamp() * 1000)
    removed = 0
    try:
        with cursor_for("insight", write=True) as c:
            while True:
                cur = c.execute(
                    f"DELETE FROM {ddl.TABLE_VOICE} WHERE received_at < ? "
                    f"LIMIT {int(batch)}" if _mysql() else
                    f"DELETE FROM {ddl.TABLE_VOICE} WHERE rowid IN "
                    f"(SELECT rowid FROM {ddl.TABLE_VOICE} WHERE received_at < ? "
                    f"LIMIT {int(batch)})",
                    (cutoff_ms,),
                )
                n = int(getattr(cur, "rowcount", 0) or 0)
                removed += n
                if n < int(batch):
                    break
    except Exception as e:
        log.warning(f"obs-track: 声音表过期清理失败: {e}")
        return removed
    if removed:
        log.info(f"obs-track: 清理声音表保留 {days} 天的过期数据 {removed} 行")
    return removed


def cleanup(days: int = RETENTION_DAYS, batch: int = 5000) -> int:
    _now = datetime.now(CST)
    cutoff = (_now - timedelta(days=int(days))).strftime("%Y-%m-%d")
    voice_days = min(int(days), VOICE_RETENTION_DAYS)
    cutoff_ms = int((_now - timedelta(days=voice_days)).timestamp() * 1000)
    removed = 0
    try:
        with cursor_for("insight", write=True) as c:
            for table, col, cut in (
                (ddl.TABLE_EVENT, "day", cutoff),
                (ddl.TABLE_REJECT, "day", cutoff),
                (ddl.TABLE_AUDIT, "created_at", cutoff),
                (ddl.TABLE_VOICE, "received_at", cutoff_ms),
            ):
                while True:
                    cur = c.execute(
                        f"DELETE FROM {table} WHERE {col} < ? "
                        f"ORDER BY {col} LIMIT {int(batch)}" if _mysql() else
                        f"DELETE FROM {table} WHERE rowid IN "
                        f"(SELECT rowid FROM {table} WHERE {col} < ? LIMIT {int(batch)})",
                        (cut,),
                    )
                    n = int(getattr(cur, "rowcount", 0) or 0)
                    removed += n
                    if n < int(batch):
                        break
    except Exception as e:
        log.warning(f"obs-track: 过期清理失败: {e}")
        return removed
    if removed:
        log.info(f"obs-track: 清理 {cutoff} 之前的数据 {removed} 行（保留 {days} 天；声音表保留 {voice_days} 天）")
    return removed


def _mysql() -> bool:
    from src.kernel.mysql_compat import get_db_backend

    try:
        return get_db_backend() == "mysql"
    except Exception:
        return False


_last_cleanup = {"ts": 0.0}
CLEANUP_INTERVAL_SEC = 24 * 3600


def maybe_cleanup(interval: int = CLEANUP_INTERVAL_SEC, days: int = RETENTION_DAYS) -> int:
    now = time.time()
    if now - _last_cleanup["ts"] < interval:
        return 0
    _last_cleanup["ts"] = now
    return cleanup(days)


def stats() -> dict:
    return {**writer.stats(), "voice": voice_writer.stats(),
            "dim_errors": dict(_dim_errors),
            "dim_cache": {"repo": len(_repo_cache), "node": len(_node_cache)}}