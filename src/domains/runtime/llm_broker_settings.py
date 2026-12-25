"""LLM broker 形态配置（单一权威：DB 单行表，阶段 1 P4）。

为什么需要这张表：形态（embedded / external）与数据面入口 URL 此前只是两个
进程环境变量（`GRAPE_LLM_BROKER_MODE` / `GRAPE_LLM_BROKER_URL`），运维无法在
管理台切换、也无法在切错时一步回滚；而且四进程共用 env 会让「切形态」变成
一次发版（spec §5.1）。

设计边界（重要）：
- **只有签票链读这张表**（任务下发时决定票面指向哪）。
- **数据面进程绝不读**，它只认自己的 env——否则「proxy 免 DB」这条需求作废
  （`broker_mode()` 保持纯 env，两个函数不共用）。
- 5s 进程内缓存：切换在 5s 内生效，同时把「每签一张票查一次库」降到可忽略。
- 表在而行为空 = 拒签（fail-closed），不默认 embedded——默认错形态会把票
  指向一个不存在的后端，比拒签更难排查。表本身缺失（存量库迁移未跑）才回退
  env 并告警，避免升级瞬间全站建不了任务。
"""
from __future__ import annotations

import time

from src.kernel.config import log

TABLE = "grape_t_llm_broker_settings"
ROW_ID = "broker-settings"
_CACHE_TTL = 5.0  # 来源 <undecided: 需形态行变更频率实测>（5s=管理台改形态后签票链感知上界）
_cache: "tuple[float, dict | None]" = (0.0, None)
_seed_attempted = False

MODES = ("off", "embedded", "external")

DDL = """
CREATE TABLE IF NOT EXISTS grape_t_llm_broker_settings (
    id          TEXT PRIMARY KEY,
    mode        TEXT NOT NULL DEFAULT 'off',
    broker_url  TEXT NOT NULL DEFAULT '',
    dataplane_path TEXT NOT NULL DEFAULT '',
    allowed_endpoints TEXT NOT NULL DEFAULT '',
    updated_by  TEXT NOT NULL DEFAULT '',
    updated_at  TEXT NOT NULL DEFAULT '',
    version     INTEGER NOT NULL DEFAULT 1
)
"""

SEED_SQL = (
    "INSERT OR IGNORE INTO " + TABLE +
    " (id, mode, broker_url, dataplane_path, updated_by, updated_at, version) "
    "VALUES (?, 'off', '', '', 'migration-202612170005', datetime('now'), 1)"
)

# 前缀合法形态：以 / 开头、段内仅 [A-Za-z0-9-]，长度 ≥2（如 /llm-gw、/llm-gw-r）。
# 空 = 未配置（回落默认 /llm-gw——存量实例不炸）；非法值 fail-closed 拒签，不猜。
DEFAULT_PATH = "/llm-gw"
PATH_PATTERN = r"^/[A-Za-z0-9-]{1,32}$"


def validate_dataplane_path(path: "str | None") -> "str | None":
    """前缀校验：None=不动；空串=回落默认；非法形态抛 ValueError。返回规整值。"""
    if path is None:
        return None
    import re as _re
    path = (path or "").strip()
    if not path:
        return ""          # 显式清空 → 回落默认
    if not _re.match(PATH_PATTERN, path):
        raise ValueError("dataplane_path must look like /llm-gw (letters, digits, hyphens)")
    return path


def resolve_dataplane_path(s_: dict) -> str:
    """签票链用：行内前缀 → 默认 /llm-gw。"""
    p = (s_.get("dataplane_path") or "").strip()
    import re as _re
    return p if p and _re.match(PATH_PATTERN, p) else DEFAULT_PATH


def ensure_path_column(conn=None) -> bool:
    """给存量表补 dataplane_path 列（幂等；迁移 202612170006 用）。"""
    from src.api import db_setup as ds

    if conn is None:
        conn, lock = _conn()
        with lock:
            c = conn.cursor()
            return ds._ensure_column(c, TABLE, "dataplane_path",
                                     "TEXT NOT NULL DEFAULT ''", strict=True)
    c = conn.cursor()
    return ds._ensure_column(c, TABLE, "dataplane_path",
                             "TEXT NOT NULL DEFAULT ''", strict=True)


def ensure_endpoints_column(conn=None) -> bool:
    """给存量表补 allowed_endpoints 列（幂等；迁移 202612240005 用）。

    白名单 DB 面（random-token spec §C4.5 演进项）：JSON 数组文本，空=只用
    代码底座。**只能追加只读查询类端点，不能放行管理面**——校验在写入口。
    """
    from src.api import db_setup as ds

    if conn is None:
        conn, lock = _conn()
        with lock:
            c = conn.cursor()
            return ds._ensure_column(c, TABLE, "allowed_endpoints",
                                     "TEXT NOT NULL DEFAULT ''", strict=True)
    c = conn.cursor()
    return ds._ensure_column(c, TABLE, "allowed_endpoints",
                             "TEXT NOT NULL DEFAULT ''", strict=True)


def safe_path_segments(path: str) -> "list[str] | None":
    """切段并拒绝点段/空段/反斜杠/NUL/控制字符（含重复 URL 解码的穿越形态）。

    写入口（validate_allowed_endpoints）与转发判定（llm_proxy）共用——
    两份实现已经漂移过一次（settings 漏拒 \x00、黑名单用未解码串），单一
    来源杜绝再漂移（CS1-14）。
    """
    from urllib.parse import unquote as _unquote
    dec = path or ""
    for _ in range(3):
        nxt = _unquote(dec)
        if nxt == dec:
            break
        dec = nxt
    if "\\" in dec or "\x00" in dec or any(ord(ch) < 0x20 for ch in dec):
        return None
    trimmed = dec.strip("/")
    if not trimmed:
        return None
    segs = trimmed.split("/")
    if any(seg in ("", ".", "..") for seg in segs):
        return None
    return segs


_EXTRA_ALLOWED_FIRST = {
    "GET": frozenset({"models", "responses"}),
    "POST": frozenset({"chat", "responses", "completions", "embeddings",
                       "messages", "complete"}),
}


def extra_endpoint_allowed(method: str, endpoint: str) -> bool:
    """DB extra / 转发判定共用：首段显式允许集（只读查询族 + 推理族）。"""
    allowed = _EXTRA_ALLOWED_FIRST.get((method or "").strip().upper())
    if not allowed:
        return False
    segs = safe_path_segments(endpoint)
    if segs is None:
        return False
    return segs[0] in allowed


def validate_allowed_endpoints(raw) -> "str | None":
    """白名单写入口校验（管理台唯一入口）。

    raw：None=未提交（保留现值）；""=清空（回落代码底座）；否则 JSON 数组，
    每项形如 "GET models"、"POST chat/completions"（METHOD 空格 endpoint，
    endpoint 可含 `/` 与 `{}` 段）。**仅接受显式首段允许集**（GET 只读族
    models/responses；POST 推理族 chat/responses/completions/embeddings/
    messages/complete），未登记首段与管理面一律 400。
    """
    import json as _json
    if raw is None:
        return None
    if raw == "" or raw == []:
        return ""
    try:
        items = _json.loads(raw) if isinstance(raw, str) else list(raw)
    except Exception:
        raise ValueError("allowed_endpoints must be a JSON array")
    if not isinstance(items, list):
        raise ValueError("allowed_endpoints must be a JSON array")
    out = []
    for it in items:
        if not isinstance(it, str) or " " not in it:
            raise ValueError(f"allowed_endpoints item must be 'METHOD endpoint': {it!r}")
        method, endpoint = (it.strip().split(" ", 1) + [""])[:2]
        method = method.strip().upper()
        endpoint = endpoint.strip().strip("/")
        if method not in ("GET", "POST"):
            raise ValueError(f"only GET/POST may be allowlisted: {method} {endpoint}")
        if not endpoint:
            raise ValueError("endpoint must not be empty")
        segs = safe_path_segments(endpoint)
        if segs is None:
            raise ValueError(f"endpoint contains unsafe path segments: {endpoint}")
        if not extra_endpoint_allowed(method, endpoint):
            raise ValueError(f"endpoint is not in the allowlisted LLM inference/"
                             f"read-only families: {method} {endpoint}")
        out.append(f"{method} {endpoint}")
    return _json.dumps(sorted(set(out)))


def allowed_endpoints_list(s_: dict) -> list:
    """读取侧：settings dict → [(method, endpoint), ...]；空=代码底座 only。"""
    import json as _json
    raw = (s_.get("allowed_endpoints") or "").strip()
    if not raw:
        return []
    try:
        items = _json.loads(raw)
        out = []
        for it in items if isinstance(items, list) else []:
            if isinstance(it, str) and " " in it:
                m, e = it.split(" ", 1)
                out.append((m.strip().upper(), e.strip("/")))
        return out
    except Exception:
        log.warning("llm-broker settings: allowed_endpoints unreadable — code floor only")
        return []


def drop_probe_column(conn=None) -> bool:
    """删除 dataplane_probe 列（幂等；迁移 202612170007 用）。

    列随 /_internal/info 探测链下线而成死数据（代码已零读写）；
    存量库删列，新库 DDL 不含。SQLite 无 DROP COLUMN 的老版本走
    重建路径——此处只发标准 ALTER，方言失败由 db_setup 迁移层重试。

    无 conn 时必须在 `_conn()` 返回的域锁内执行（owner 连接是进程内
    单例，无锁并发 commit 会把他线程未提交事务一并提交）。
    """
    if conn is None:
        conn, lock = _conn()
        with lock:
            return _drop_probe_column_locked(conn)
    return _drop_probe_column_locked(conn)


def _drop_probe_column_locked(conn) -> bool:
    c = conn.cursor()
    try:
        c.execute(f"ALTER TABLE {TABLE} DROP COLUMN dataplane_probe")
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        # 幂等：列已不存在（或方言不支持——post_check 会钉住缺列不盖章）
        return False


def verify_probe_column_dropped(conn=None) -> None:
    from src.kernel.ddl_safety import table_columns

    if conn is None:
        conn, lock = _conn()
        with lock:
            _check_probe_dropped(conn.cursor(), table_columns)
        return
    _check_probe_dropped(conn.cursor(), table_columns)


def _check_probe_dropped(c, table_columns) -> None:
    cols = table_columns(c, TABLE)
    if "dataplane_probe" in cols:
        raise RuntimeError("202612170007 post_check 未收敛："
                            f"{TABLE} 仍含 dataplane_probe 列（不盖章，下次启动重试）")


def verify_path_column(conn=None) -> None:
    from src.kernel.ddl_safety import table_columns

    if conn is None:
        conn, lock = _conn()
        with lock:
            _check_path_column(conn.cursor(), table_columns)
        return
    _check_path_column(conn.cursor(), table_columns)


def _check_path_column(c, table_columns) -> None:
    if "dataplane_path" not in table_columns(c, TABLE):
        raise RuntimeError("202612170006 post_check 未收敛："
                            f"{TABLE} 缺 dataplane_path 列（不盖章，下次启动重试）")


def _conn():
    """跨域连接：表归 runtime 域。

    ⚠️ 不能用 `session_manager.db`——三库部署下它是**进程本域**连接：
    管理 API 跑在 mgmt 进程（mgmt 域库），会得到 missing_table 而拒绝签票；
    而签票链跑在 worker/event 进程（runtime 域库）。`db_pair` 在单库拓扑下
    自动回落进程库，所以两种拓扑同一份代码。
    """
    from src.kernel.owner_db import db_pair

    return db_pair("runtime")


def ensure_table(conn=None) -> bool:
    """建表 + 种入默认行（幂等）。返回 True=本次新建。

    无 conn 时整段（判存 + DDL + 种入 + commit）必须在 `_conn()` 的
    域锁内——owner 连接是进程内单例，无锁并发 commit 会把他线程
    未提交事务一并提交（update_settings 先 ensure_table 再取锁，
    正是无锁路径的热点入口）。
    """
    from src.api import db_setup as ds

    def _do(c, conn) -> bool:
        created = False
        if not ds._table_present(c, TABLE):
            c.execute(DDL)
            created = True
        c.execute(SEED_SQL, (ROW_ID,))
        conn.commit()
        return created

    if conn is None:
        conn, lock = _conn()
        with lock:
            return _do(conn.cursor(), conn)
    return _do(conn.cursor(), conn)


def verify_table(conn=None) -> None:
    from src.api import db_setup as ds

    if conn is None:
        conn, lock = _conn()
        with lock:
            _check_table_present(conn.cursor(), ds)
        return
    _check_table_present(conn.cursor(), ds)


def _check_table_present(c, ds) -> None:
    if not ds._table_present(c, TABLE):
        raise RuntimeError(f"202612170005 post_check 未收敛：{TABLE} 缺失（不盖章，下次启动重试）")
    c.execute(f"SELECT COUNT(*) FROM {TABLE} WHERE id=?", (ROW_ID,))
    if c.fetchone()[0] == 0:
        raise RuntimeError(f"202612170005 post_check 未收敛：{TABLE} 缺默认行（不盖章）")
    log.info(f"202612170005 post_check 通过：{TABLE} 在位")


def invalidate_cache() -> None:
    global _cache
    _cache = (0.0, None)


def get_settings(force: bool = False) -> dict:
    """当前形态配置。返回 dict；`missing_table=True` 表示存量库尚未迁移。

    异常一律向上抛——签票链宁可拒签，也不要拿一个猜出来的形态去签票。
    """
    global _cache
    now = time.time()
    if not force and _cache[1] is not None and now - _cache[0] < _CACHE_TTL:
        return _cache[1]
    from src.api import db_setup as ds

    conn, lock = _conn()
    try:
        if lock is not None:
            with lock:
                c = conn.cursor()
                if not ds._table_present(c, TABLE):
                    out = {"mode": "", "broker_url": "", "dataplane_path": "",
                           "missing_table": True,
                           "updated_by": "", "updated_at": "", "version": 0}
                    _cache = (now, out)
                    return out
                c.execute(f"SELECT mode, broker_url, dataplane_path, allowed_endpoints, "
                          f"updated_by, updated_at, version "
                          f"FROM {TABLE} WHERE id=?", (ROW_ID,))
                row = c.fetchone()
        else:
            c = conn.cursor()
            c.execute(f"SELECT mode, broker_url, dataplane_path, allowed_endpoints, "
                      f"updated_by, updated_at, version "
                      f"FROM {TABLE} WHERE id=?", (ROW_ID,))
            row = c.fetchone()
    except Exception:
        raise
    if not row:
        # 表在而行空（全新库的 _NEW_TABLES 只建表不种行 / 被误删）：补种一次再读。
        # 补种失败就让异常上抛——签票链按 missing_row 拒签。
        global _seed_attempted
        if not _seed_attempted:
            _seed_attempted = True
            try:
                ensure_table()
            except Exception as _e:
                log.error(f"llm-broker settings: seed failed: {_e}")
        c = conn.cursor()
        c.execute(f"SELECT mode, broker_url, dataplane_path, allowed_endpoints, "
                  f"updated_by, updated_at, version "
                  f"FROM {TABLE} WHERE id=?", (ROW_ID,))
        row = c.fetchone()
    if not row:
        out = {"mode": "", "broker_url": "", "dataplane_path": "",
               "allowed_endpoints": "",
               "missing_row": True,
               "updated_by": "", "updated_at": "", "version": 0}
    else:
        out = {"mode": (row[0] or "").strip().lower(), "broker_url": (row[1] or "").strip(),
               "dataplane_path": (row[2] or "").strip(),
               "allowed_endpoints": (row[3] or "").strip(),
               "updated_by": row[4] or "", "updated_at": row[5] or "",
               "version": int(row[6] or 1),
               "missing_table": False, "missing_row": False}
    _cache = (now, out)
    return out


def _strip_trailing_gateway(url: str) -> str:
    """剥掉兜底入口尾部的网关前缀段，只留 origin（host[:port]，无 path）。

    broker_url 的语义是 origin：前缀由 dataplane_path 单一来源拼。存量值
    （手填过 https://main/llm-gw 形态）在**读侧**剥——旧值不炸、自动跟随
    前缀切换；写侧 update_settings 同样规整，存进库的永远是 origin。
    只剥 path 段不剥 query/fragment 之外的任何东西；无 path 的值原样返回。
    """
    from urllib.parse import urlparse

    u = (url or "").strip()
    if not u:
        return ""
    p = urlparse(u)
    if not p.scheme or not p.netloc:
        return u  # 非法形态交给上层校验/拒签
    return f"{p.scheme}://{p.netloc}"


def update_settings(mode: str, broker_url: str, actor: str,
                    dataplane_path: "str | None" = None,
                    allowed_endpoints=None) -> dict:
    """管理台写入口。校验：mode 枚举合法；external 必须带 http(s) origin。

    dataplane_path：None=调用方未提交，保留现值；空串=清空回落默认 /llm-gw；
    非空必须形如 /llm-gw。
    broker_url 只存 origin（http(s)://host[:port]）——带尾前缀的值写侧即剥除，
    前缀永远由 dataplane_path 单一来源拼接，两字段不可能脱钩。
    """
    import re as _re

    mode = (mode or "").strip().lower()
    broker_url = (broker_url or "").strip()
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    if mode == "external":
        if not broker_url:
            raise ValueError("broker_url is required for external mode")
        if not (broker_url.startswith("http://") or broker_url.startswith("https://")):
            raise ValueError("broker_url must start with http:// or https://")
        broker_url = _strip_trailing_gateway(broker_url)
    else:
        # 非 external：URL 空串=显式清空（老语义）；带值=保留（external↔embedded
        # 往返切换不丢 origin——前端切档保存传现值，验票据形态时清空回 ''
        broker_url = _strip_trailing_gateway(broker_url) if broker_url else ""
    dataplane_path = validate_dataplane_path(dataplane_path)
    ae = validate_allowed_endpoints(allowed_endpoints)  # None=未提交保留现值
    ensure_table()
    conn, lock = _conn()
    # COALESCE：None → 保留现值（PUT 不带该字段时不被清空）
    sql = (f"UPDATE {TABLE} SET mode=?, broker_url=?, "
           f"dataplane_path=COALESCE(?, dataplane_path), "
           f"allowed_endpoints=COALESCE(?, allowed_endpoints), "
           f"updated_by=?, updated_at=datetime('now'), "
           f"version=version+1 WHERE id=?")
    args = (mode, broker_url, dataplane_path, ae, actor or "", ROW_ID)
    if lock is not None:
        with lock:
            c = conn.cursor()
            c.execute(sql, args)
            conn.commit()
    else:
        c = conn.cursor()
        c.execute(sql, args)
        conn.commit()
    invalidate_cache()
    return get_settings(force=True)


def resolve_target(server_url: str) -> "tuple[str, str, str]":
    """签票链用：返回 (mode, target_base, reason)。

    reason ∈ {"", "missing_row", "missing_table", "external_no_url", "external_node_unconfirmed", "off"}。
    非空 reason 表示**不得签票**（fail-closed）；调用方负责记日志并拒绝下发。
    """
    s = get_settings()
    if s.get("missing_table"):
        # 存量库还没跑迁移：回退 env（升级瞬间不阻断），但大声告警
        from src.domains.runtime.agents.sandbox.llm_broker import (
            broker_mode as _env_mode,
            broker_external_url as _env_url,
            broker_target_base as _env_target,
        )
        log.warning("llm-broker settings table missing — falling back to env "
                    "(run migration 202612170005)")
        mode = _env_mode()
        if mode not in ("embedded", "external"):
            mode = "embedded"
        target = broker_target_base_or_empty(_env_target(server_url))
        return mode, target, ("" if target else "external_no_url")
    if s.get("missing_row"):
        return "", "", "missing_row"
    mode = s["mode"]
    if mode == "off":
        return "off", "", "off"
    if mode == "external":
        # 优先按**任务自己的 server_url**派生入口：任务平时用哪个地址回主控
        # （公网 EIP / 私网 IP / 回环），就用同一个地址打数据面前缀。
        # 原因：一个全局地址不可能同时被「公网 cloud worker」「同 VPC worker」
        # 和「本机/容器内沙箱」三种位置都访问到——写死哪个都会在另外两种位置
        # 上请求打到沙箱自己的 loopback 而失败。全局 broker_url 仅作兜底。
        base = (server_url or "").strip().rstrip("/")
        if base.startswith(("http://", "https://")):
            target = base + resolve_dataplane_path(s)
            reason = ""
        else:
            # 兜底分支同样拼前缀：broker_url 只存 origin，前缀永远单一来源
            # （dataplane_path），两字段不可能脱钩。存量值若带旧尾前缀（如
            # https://main/llm-gw），剥掉再拼当前前缀——旧值自动跟随前缀切换。
            origin = _strip_trailing_gateway(s["broker_url"])
            target = origin + resolve_dataplane_path(s)
            reason = "" if origin else "external_no_url"
        if reason:
            return mode, target, reason
        # 签票前闸门（2026-12-22）：外置数据面必须至少有一个「就绪」节点
        # （启用 + 指纹已确认/免检）。否则沙箱会先拿到 URL、流量先飘到未确认
        # 机器才在控制面 403——这里直接拒签，根本不下发中转 URL。
        try:
            from src.domains.runtime import llm_broker_nodes as _nodes
            _ready = _nodes.has_ready_node()
        except Exception as _e:
            log.warning(f"llm-broker signing gate: node readiness check failed: {_e}")
            _ready = False
        if not _ready:
            return mode, "", "external_node_unconfirmed"
        return mode, target, ""
    return mode, server_url or "", ""


def broker_target_base_or_empty(target: str) -> str:
    return (target or "").strip()