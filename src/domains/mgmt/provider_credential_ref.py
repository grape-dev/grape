from __future__ import annotations

from src.kernel.config import log


def _as_cred_id(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def resolve_provider_credential_ids(provider_ids, cursor=None) -> dict:
    _pids = []
    for _raw in (provider_ids or []):
        _pid = str(_raw or "").strip()
        if _pid and _pid not in _pids:
            _pids.append(_pid)
    if not _pids:
        return {}

    def _one(c, pid: str) -> int:
        c.execute("SELECT provider_id, credential_id FROM grape_t_sandbox_provider_workers "
                  "WHERE provider_id=? AND credential_id>0 AND role='primary' "
                  "ORDER BY credential_id LIMIT 1", (pid,))
        _row = c.fetchone()
        if _row and str(_row[0]) == pid and _as_cred_id(_row[1]) > 0:
            return _as_cred_id(_row[1])
        c.execute("SELECT id, runtime_credential_id FROM grape_t_sandbox_provider_config "
                  "WHERE id=?", (pid,))
        _row = c.fetchone()
        return _as_cred_id(_row[-1]) if _row else 0

    def _read(c) -> dict:
        if not hasattr(c, "fetchall"):
            return {pid: _one(c, pid) for pid in _pids}
        _out: dict = {}
        _ph = ",".join("?" * len(_pids))
        c.execute("SELECT provider_id, credential_id FROM grape_t_sandbox_provider_workers "
                  "WHERE credential_id>0 AND role='primary' AND provider_id IN (" + _ph + ") "
                  "ORDER BY credential_id", tuple(_pids))
        for _pid, _cid in (c.fetchall() or []):
            _pid = str(_pid)
            if _pid not in _out and _as_cred_id(_cid) > 0:
                _out[_pid] = _as_cred_id(_cid)
        _rest = [pid for pid in _pids if pid not in _out]
        if _rest:
            _ph2 = ",".join("?" * len(_rest))
            c.execute("SELECT id, runtime_credential_id FROM grape_t_sandbox_provider_config "
                      "WHERE id IN (" + _ph2 + ")", tuple(_rest))
            for _pid, _cid in (c.fetchall() or []):
                _out[str(_pid)] = _as_cred_id(_cid)
        for pid in _pids:
            _out.setdefault(pid, 0)
        return _out

    try:
        if cursor is not None:
            return _read(cursor)
        from src.kernel.db_registry import cursor_for
        with cursor_for("mgmt") as c:
            return _read(c)
    except Exception as _e:
        log.warning(f"provider credential ref resolution failed ids={_pids[:20]}: {_e}")
        return {pid: 0 for pid in _pids}


def resolve_provider_credential_id(provider_id: str, cursor=None) -> int:
    _pid = str(provider_id or "").strip()
    if not _pid:
        return 0
    return int(resolve_provider_credential_ids([_pid], cursor=cursor).get(_pid, 0) or 0)



_PROVIDER_CONFIG_COLUMNS = frozenset({
    "id", "name", "platform", "endpoint", "api_key_enc", "extra_config", "enabled",
    "max_sandboxes", "runtime_credential_id", "created_at", "updated_at", "updated_by",
    "provider_uid", "template_governance", "validation_status", "validation_error",
    "validated_at",
})

_PROVIDER_WORKER_COLUMNS = frozenset({
    "provider_id", "credential_id", "role", "created_by", "created_at",
})

_PROVIDER_INVENTORY_COLUMNS = (
    "id", "platform", "endpoint", "enabled", "max_sandboxes", "template_governance",
    "runtime_credential_id", "name", "extra_config", "validation_status",
    "validation_error", "validated_at", "api_key_enc",
)

_PROVIDER_LIST_COLUMNS = (
    "id", "platform", "endpoint", "api_key_enc", "extra_config", "enabled",
    "max_sandboxes", "updated_at", "runtime_credential_id", "name",
)

_PROVIDER_BRIEF_COLUMNS = ("id", "platform", "runtime_credential_id", "provider_uid")

_PROVIDER_CONNECTION_COLUMNS = (
    "runtime_credential_id", "platform", "endpoint", "api_key_enc", "extra_config",
    "max_sandboxes",
)


def _select_columns(columns, allowed) -> str:
    _cols = [str(_c).strip() for _c in (columns or ("id",))]
    for _c in _cols:
        if _c not in allowed:
            raise ValueError(f"unknown provider column: {_c!r}")
    return ", ".join(_cols)


def provider_row(cursor, provider_id, columns=("id",)):
    cursor.execute(
        "SELECT " + _select_columns(columns, _PROVIDER_CONFIG_COLUMNS)
        + " FROM grape_t_sandbox_provider_config WHERE id=?",
        (str(provider_id),))
    return cursor.fetchone()


def provider_row_by_platform(cursor, platform, columns=("id",)):
    cursor.execute(
        "SELECT " + _select_columns(columns, _PROVIDER_CONFIG_COLUMNS)
        + " FROM grape_t_sandbox_provider_config WHERE platform=?",
        (str(platform),))
    return cursor.fetchone()


def provider_rows_by_ids(cursor, provider_ids, columns=_PROVIDER_BRIEF_COLUMNS) -> list:
    _ids = [str(_p) for _p in (provider_ids or []) if str(_p or "").strip()]
    if not _ids:
        return []
    _ph = ",".join("?" * len(_ids))
    cursor.execute(
        "SELECT " + _select_columns(columns, _PROVIDER_CONFIG_COLUMNS)
        + f" FROM grape_t_sandbox_provider_config WHERE id IN ({_ph})",
        tuple(_ids))
    return list(cursor.fetchall() or [])


def provider_ids(cursor) -> list:
    cursor.execute("SELECT id FROM grape_t_sandbox_provider_config")
    return [str(r[0]) for r in (cursor.fetchall() or []) if r and r[0]]


def provider_id_platform_rows(cursor) -> list:
    cursor.execute("SELECT id, platform FROM grape_t_sandbox_provider_config")
    return list(cursor.fetchall() or [])


def provider_inventory_rows(cursor, keyword=None) -> list:
    _cols = _select_columns(_PROVIDER_INVENTORY_COLUMNS, _PROVIDER_CONFIG_COLUMNS)
    _kw = str(keyword or "").strip()
    if _kw:
        _like = f"%{_kw}%"
        cursor.execute(
            f"SELECT {_cols} FROM grape_t_sandbox_provider_config "
            "WHERE id LIKE ? OR name LIKE ? OR platform LIKE ? OR endpoint LIKE ? "
            "ORDER BY platform, id",
            (_like, _like, _like, _like))
    else:
        cursor.execute(
            f"SELECT {_cols} FROM grape_t_sandbox_provider_config ORDER BY platform, id")
    return list(cursor.fetchall() or [])


def provider_list_rows(cursor) -> list:
    _cols = _select_columns(_PROVIDER_LIST_COLUMNS, _PROVIDER_CONFIG_COLUMNS)
    cursor.execute(f"SELECT {_cols} FROM grape_t_sandbox_provider_config ORDER BY id")
    return list(cursor.fetchall() or [])


def provider_config_rows(cursor) -> list:
    from src.kernel.ddl_safety import table_columns

    _base = ("id", "platform", "endpoint", "api_key_enc", "extra_config", "enabled",
             "updated_at", "runtime_credential_id")
    _cols = set(table_columns(cursor, "grape_t_sandbox_provider_config"))
    _uid_expr = "provider_uid" if "provider_uid" in _cols else "'' AS provider_uid"
    cursor.execute(
        "SELECT " + _select_columns(_base, _PROVIDER_CONFIG_COLUMNS) + ", " + _uid_expr
        + " FROM grape_t_sandbox_provider_config ORDER BY id")
    _names = [d[0] for d in cursor.description]
    return [dict(zip(_names, r)) for r in (cursor.fetchall() or [])]


def provider_rows_with_legacy_credential(cursor) -> list:
    cursor.execute(
        "SELECT id, enabled, runtime_credential_id FROM grape_t_sandbox_provider_config "
        "WHERE runtime_credential_id > 0")
    return list(cursor.fetchall() or [])


def provider_ids_by_runtime_credential(cursor, credential_id) -> list:
    cursor.execute(
        "SELECT id FROM grape_t_sandbox_provider_config "
        "WHERE runtime_credential_id=? AND runtime_credential_id>0",
        (credential_id,))
    return [str(r[0]) for r in (cursor.fetchall() or []) if r and r[0]]


def provider_worker_rows(cursor, provider_id) -> list:
    cursor.execute(
        "SELECT credential_id, role FROM grape_t_sandbox_provider_workers "
        "WHERE provider_id=? AND credential_id>0 ORDER BY role, credential_id",
        (str(provider_id),))
    return list(cursor.fetchall() or [])


def provider_worker_rows_bulk(cursor, provider_ids) -> dict:
    _ids = [str(_p) for _p in (provider_ids or []) if str(_p or "").strip()]
    if not _ids:
        return {}
    _ph = ",".join("?" * len(_ids))
    cursor.execute(
        "SELECT provider_id, credential_id, role FROM grape_t_sandbox_provider_workers "
        f"WHERE provider_id IN ({_ph}) AND credential_id>0 "
        "ORDER BY role, credential_id", tuple(_ids))
    _out: dict = {_pid: [] for _pid in _ids}
    for _pid, _cid, _role in (cursor.fetchall() or []):
        _out.setdefault(str(_pid), []).append((_cid, _role or "member"))
    return _out


def provider_worker_count(cursor, provider_id) -> int:
    cursor.execute(
        "SELECT COUNT(*) FROM grape_t_sandbox_provider_workers WHERE provider_id=?",
        (str(provider_id),))
    _row = cursor.fetchone()
    return int((_row or [0])[0] or 0)


def provider_worker_platform_links(cursor) -> list:
    cursor.execute(
        "SELECT w.credential_id, w.provider_id, p.enabled "
        "FROM grape_t_sandbox_provider_workers w "
        "JOIN grape_t_sandbox_provider_config p ON p.id = w.provider_id "
        "ORDER BY CASE WHEN w.role='primary' THEN 0 ELSE 1 END, w.credential_id")
    return list(cursor.fetchall() or [])


def provider_ids_by_credential(cursor, credential_id) -> list:
    cursor.execute(
        "SELECT provider_id FROM grape_t_sandbox_provider_workers WHERE credential_id=?",
        (credential_id,))
    return [str(r[0]) for r in (cursor.fetchall() or []) if r and r[0]]


def provider_binding_for_credential(cursor, credential_id) -> tuple:
    cid = _as_cred_id(credential_id)
    if cid <= 0:
        return "", ""
    cursor.execute(
        "SELECT provider_id, role FROM grape_t_sandbox_provider_workers "
        "WHERE credential_id=? AND credential_id>0 "
        "ORDER BY CASE WHEN role='primary' THEN 0 ELSE 1 END LIMIT 1", (cid,))
    row = cursor.fetchone()
    if row and str(row[0] or ""):
        return str(row[0]), (str(row[1] or "member") if len(row) > 1 else "member")
    legacy = provider_ids_by_runtime_credential(cursor, cid)
    return (legacy[0], "legacy") if legacy else ("", "")


def provider_binding_rows_for_credential(cursor, credential_id) -> list:
    cid = _as_cred_id(credential_id)
    if cid <= 0:
        return []
    out: list = []
    cursor.execute(
        "SELECT provider_id, role FROM grape_t_sandbox_provider_workers "
        "WHERE credential_id=?", (cid,))
    for pid, role in (cursor.fetchall() or []):
        if str(pid or ""):
            out.append((str(pid), str(role or "member")))
    seen = {pid for pid, _ in out}
    for pid in provider_ids_by_runtime_credential(cursor, cid):
        if pid not in seen:
            out.append((pid, "legacy"))
    return out


def insert_provider_config(cursor, *, provider_id: str, name: str, platform: str,
                           endpoint: str, api_key_enc: str, extra_config: str,
                           enabled, max_sandboxes, runtime_credential_id,
                           provider_uid, template_governance: str,
                           created_at: str, updated_at: str, updated_by: str) -> None:
    cursor.execute(
        "INSERT INTO grape_t_sandbox_provider_config "
        "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, max_sandboxes, "
        "runtime_credential_id, provider_uid, template_governance, created_at, updated_at, updated_by) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (provider_id, name, platform, endpoint, api_key_enc, extra_config, enabled,
         max_sandboxes, runtime_credential_id, provider_uid, template_governance,
         created_at, updated_at, updated_by))


def register_provider_config(cursor, *, provider_id: str, platform: str, endpoint: str,
                             api_key_enc: str, extra_config: str, enabled, max_sandboxes,
                             updated_by: str, runtime_credential_id, provider_uid,
                             template_governance: str) -> None:
    cursor.execute(
        "INSERT INTO grape_t_sandbox_provider_config "
        "(id, platform, endpoint, api_key_enc, extra_config, enabled, max_sandboxes, "
        "updated_by, runtime_credential_id, provider_uid, template_governance) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (provider_id, platform, endpoint, api_key_enc, extra_config, enabled,
         max_sandboxes, updated_by, runtime_credential_id, provider_uid,
         template_governance))


def update_provider_config(cursor, provider_id, **fields) -> int:
    if not fields:
        return 0
    _allowed = _PROVIDER_CONFIG_COLUMNS - {"id", "created_at"}
    for _name in fields:
        if _name not in _allowed:
            raise ValueError(f"unknown provider column: {_name!r}")
    _sets = ", ".join(f"{_name}=?" for _name in fields)
    cursor.execute(
        f"UPDATE grape_t_sandbox_provider_config SET {_sets} WHERE id=?",
        (*fields.values(), str(provider_id)))
    return int(getattr(cursor, "rowcount", 0) or 0)


def insert_provider_worker(cursor, *, provider_id, credential_id, role: str,
                           created_by: str, created_at: str) -> None:
    from src.kernel.mysql_compat import get_db_backend

    _ignore = "INSERT IGNORE" if get_db_backend() == "mysql" else "INSERT OR IGNORE"
    cursor.execute(
        f"{_ignore} INTO grape_t_sandbox_provider_workers "
        "(provider_id, credential_id, role, created_by, created_at) VALUES (?,?,?,?,?)",
        (str(provider_id), int(credential_id), role, created_by, created_at))


def delete_provider_config(cursor, provider_id) -> int:
    cursor.execute(
        "DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (str(provider_id),))
    return int(getattr(cursor, "rowcount", 0) or 0)


def delete_provider_workers(cursor, provider_id) -> int:
    cursor.execute(
        "DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?",
        (str(provider_id),))
    return int(getattr(cursor, "rowcount", 0) or 0)


def delete_orphan_provider_configs(cursor, alive_credential_ids) -> int:
    _ids = [int(_c) for _c in (alive_credential_ids or [])]
    if _ids:
        _ph = ",".join("?" * len(_ids))
        cursor.execute(
            f"DELETE FROM grape_t_sandbox_provider_config WHERE runtime_credential_id>0 "
            f"AND runtime_credential_id NOT IN ({_ph})", tuple(_ids))
    else:
        cursor.execute(
            "DELETE FROM grape_t_sandbox_provider_config WHERE runtime_credential_id>0")
    return int(getattr(cursor, "rowcount", 0) or 0)
