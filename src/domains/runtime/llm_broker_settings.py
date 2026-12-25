from __future__ import annotations

import time

from src.kernel.config import log

TABLE = "grape_t_llm_broker_settings"
ROW_ID = "broker-settings"
_CACHE_TTL = 5.0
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

DEFAULT_PATH = "/llm-gw"
PATH_PATTERN = r"^/[A-Za-z0-9-]{1,32}$"


def validate_dataplane_path(path: "str | None") -> "str | None":
    if path is None:
        return None
    import re as _re
    path = (path or "").strip()
    if not path:
        return ""
    if not _re.match(PATH_PATTERN, path):
        raise ValueError("dataplane_path must look like /llm-gw (letters, digits, hyphens)")
    return path


def resolve_dataplane_path(s_: dict) -> str:
    p = (s_.get("dataplane_path") or "").strip()
    import re as _re
    return p if p and _re.match(PATH_PATTERN, p) else DEFAULT_PATH


def ensure_path_column(conn=None) -> bool:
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
    allowed = _EXTRA_ALLOWED_FIRST.get((method or "").strip().upper())
    if not allowed:
        return False
    segs = safe_path_segments(endpoint)
    if segs is None:
        return False
    return segs[0] in allowed


def validate_allowed_endpoints(raw) -> "str | None":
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
    from src.kernel.owner_db import db_pair

    return db_pair("runtime")


def ensure_table(conn=None) -> bool:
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
    from urllib.parse import urlparse

    u = (url or "").strip()
    if not u:
        return ""
    p = urlparse(u)
    if not p.scheme or not p.netloc:
        return u
    return f"{p.scheme}://{p.netloc}"


def update_settings(mode: str, broker_url: str, actor: str,
                    dataplane_path: "str | None" = None,
                    allowed_endpoints=None) -> dict:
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
        broker_url = _strip_trailing_gateway(broker_url) if broker_url else ""
    dataplane_path = validate_dataplane_path(dataplane_path)
    ae = validate_allowed_endpoints(allowed_endpoints)
    ensure_table()
    conn, lock = _conn()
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
    s = get_settings()
    if s.get("missing_table"):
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
        base = (server_url or "").strip().rstrip("/")
        if base.startswith(("http://", "https://")):
            target = base + resolve_dataplane_path(s)
            reason = ""
        else:
            origin = _strip_trailing_gateway(s["broker_url"])
            target = origin + resolve_dataplane_path(s)
            reason = "" if origin else "external_no_url"
        if reason:
            return mode, target, reason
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