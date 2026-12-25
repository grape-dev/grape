from __future__ import annotations

import json
import os
import pathlib
import re
import threading

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
_MANIFEST = _REPO_ROOT / "configs" / "table_ownership.json"
_VALID_DOMAINS = ("mgmt", "runtime", "insight")

_cache_lock = threading.Lock()
_cache: dict | None = None
_cache_mtime: float = 0.0


def _load_manifest() -> dict:
    global _cache, _cache_mtime
    if not _MANIFEST.is_file():
        return {"tables": {}, "views": {}}
    try:
        mtime = _MANIFEST.stat().st_mtime
    except OSError:
        mtime = 0.0
    with _cache_lock:
        if _cache is not None and mtime == _cache_mtime:
            return _cache
        try:
            data = json.loads(_MANIFEST.read_text(encoding="utf-8"))
        except Exception:
            data = {"tables": {}, "views": {}}
        _cache = {"tables": data.get("tables") or {}, "views": data.get("views") or {},
                  "residency_sample_exclude": {
                      str(n).strip().lower()
                      for n in ((data.get("_residency_sample_exclude") or {}).get("tables") or [])
                      if str(n).strip()}}
        _cache_mtime = mtime
        return _cache


def owner_map() -> dict[str, str]:
    return dict((_load_manifest().get("tables") or {}))


def _domain_from(name: str) -> str | None:
    low = (name or "").strip().lower()
    if not low:
        return None
    if low.startswith("grape_") and low.endswith("_db"):
        low = low[len("grape_"):-len("_db")]
    for dom in _VALID_DOMAINS:
        if low == dom or low.endswith("_" + dom) or low.startswith(dom + "_"):
            return dom
    return None


def current_domain() -> str | None:
    for key in ("DEVOPS_DB_NAME", "GRAPE_PROCESS_ROLE"):
        dom = _domain_from(os.environ.get(key, ""))
        if dom:
            return dom
    return None


def db_name_domain() -> str | None:
    return _domain_from(os.environ.get("DEVOPS_DB_NAME", ""))


def guard_enabled() -> bool:
    backend = os.environ.get("DEVOPS_DB_BACKEND", "").strip().lower()
    if backend and backend != "mysql":
        return False
    return os.environ.get("GRAPE_DDL_OWNER_GUARD", "1").strip().lower() not in ("0", "false", "off")


def owner_of(table: str) -> str | None:
    return _load_manifest()["tables"].get((table or "").strip().lower())


def foreign_owner(table: str, domain: str | None = None) -> str | None:
    if not guard_enabled():
        return None
    dom = domain or current_domain()
    if not dom:
        return None
    owner = owner_of(table)
    if owner and owner != dom:
        return owner
    return None


def should_skip(table: str, domain: str | None = None) -> bool:
    return foreign_owner(table, domain) is not None


def residency_sample_excluded() -> set[str]:
    return set(_load_manifest().get("residency_sample_exclude") or set())


def reload_manifest() -> None:
    global _cache, _cache_mtime
    with _cache_lock:
        _cache = None
        _cache_mtime = 0.0


_SAFE_IDENT = re.compile(r"^[A-Za-z0-9_]{1,64}$")

_ROWS_UNKNOWN = -1


def audit_foreign_copies(conn, dbname: str, *, count_rows: bool = True,
                        strict: bool = False) -> list[dict]:
    dom = _domain_from(dbname)
    if not dom:
        return []
    tables = sorted(_load_manifest()["tables"].keys())
    if not tables:
        return []
    try:
        rows = conn.execute(
            "SELECT TABLE_NAME FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA=%s AND TABLE_TYPE='BASE TABLE'", (dbname,)).fetchall()
    except Exception as e:
        if strict:
            raise RuntimeError(f"{dbname}: information_schema 不可用，无法审计: {e}") from e
        return []
    present = {str(r[0] or "").strip().lower() for r in rows}
    out: list[dict] = []
    for table in tables:
        if table not in present:
            continue
        owner = owner_of(table)
        if not owner or owner == dom:
            continue
        n = _ROWS_UNKNOWN
        if count_rows and _SAFE_IDENT.match(table):
            try:
                n = int(conn.execute(f"SELECT COUNT(*) FROM `{table}`").fetchone()[0] or 0)
            except Exception:
                n = _ROWS_UNKNOWN
        kind = ("empty_copy" if n == 0
                else "unknown_rows" if n == _ROWS_UNKNOWN
                else "divergent_copy")
        out.append({"table": table, "owner": owner, "rows": n, "kind": kind})
    return out


def drop_empty_copy(conn, table: str, *, execute_ddl=None) -> bool:
    if not _SAFE_IDENT.match(table or ""):
        raise ValueError(f"unsafe table name: {table!r}")
    row = conn.execute(f"SELECT COUNT(*) FROM `{table}`").fetchone()
    if int((row or [0])[0] or 0) != 0:
        raise RuntimeError(f"refuse to drop non-empty copy `{table}`")
    _ddl = f"DROP TABLE `{table}`"
    if execute_ddl is None:
        conn.execute(_ddl)
    elif execute_ddl(_ddl) is False:
        raise RuntimeError(f"cleanup gate 拦截 DROP（未盖章，下次重试）: {_ddl}")
    return True
