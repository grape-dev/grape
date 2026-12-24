"""Provider 凭据唯一解析口径 + Provider/Worker 唯一数据访问口（单一事实源）。

凭据来源两处：``grape_t_sandbox_provider_workers``（``role='primary'`` 权威绑定）与
``provider_config.runtime_credential_id``（旧列，兼容回退）。任何权限/状态/可见性/
模板入口都必须经本模块解析，禁止直读旧列，否则 mapping-only Provider 在不同入口
会得到不同结论。

本模块同时是两张 mgmt 自有表的唯一数据访问口：``admin/sandbox_providers.py`` 与
``routes/settings.py`` 不再直拼 SQL（静态闸
``tests/mgmt/test_provider_sql_convergence_gate.py``）；SQL 只允许出现在本模块，
具名函数与既有语义逐条对齐，不复制第二份语义。

所有函数接收调用方游标 ``cursor``：锁与读通道由调用方决定（db_lock / bulk_read /
cursor_for），本模块不取锁、不提交，避免改变锁粒度与提交边界。只依赖 kernel 游标与 mgmt 自有表，不 import admin/devbox/routes；批量与单条共用同一实现。
"""
from __future__ import annotations

from src.kernel.config import log


def _as_cred_id(value) -> int:
    """DB 值 → 正整数；非法/缺失一律 0（单条脏行不得让鉴权 500）。"""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def resolve_provider_credential_ids(provider_ids, cursor=None) -> dict:
    """批量解析 ``{provider_id: credential_id}``（唯一实现）。

    解析顺序：
      1. ``provider_workers`` 中 ``role='primary'`` 的映射；
      2. 回退 ``provider_config.runtime_credential_id``（旧列兼容）。
    返回 0 表示无凭据（admin 直建 / 最后一个 Worker 已吊销）。

    ``cursor`` 用于已持 ``db_lock`` 的调用方注入现有游标，避免锁内重复取锁；
    不传时经 ``cursor_for("mgmt")`` 取（provider_workers 是 mgmt 自有事实）。
    """
    _pids = []
    for _raw in (provider_ids or []):
        _pid = str(_raw or "").strip()
        if _pid and _pid not in _pids:
            _pids.append(_pid)
    if not _pids:
        return {}

    def _one(c, pid: str) -> int:
        # 两列 SELECT 让「provider_id 必须匹配」自证，异常替身游标也不会误命中。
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
        # 兼容只实现 execute/fetchone 的测试替身游标（无 fetchall 时逐条解析，
        # 与批量 SQL 共用 _one 的同一顺序）。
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
    except Exception as _e:  # noqa: BLE001 - 解析失败 fail-closed → 0（不猜）
        log.warning(f"provider credential ref resolution failed ids={_pids[:20]}: {_e}")
        return {pid: 0 for pid in _pids}


def resolve_provider_credential_id(provider_id: str, cursor=None) -> int:
    """单 Provider 解析（复用批量实现，不另写 SQL/回退）。"""
    _pid = str(provider_id or "").strip()
    if not _pid:
        return 0
    return int(resolve_provider_credential_ids([_pid], cursor=cursor).get(_pid, 0) or 0)


# ---------------------------------------------------------------------------
# Provider / Provider-Worker 数据访问口
#
# SQL 与原调用点逐字对齐（列、别名、ORDER BY、IGNORE 变体、WHERE 条件），迁移只
# 换落点不改语义。列名只从白名单常量取，调用方给列名而非 SQL 片段，避免把拼接
# 能力漏出去。
# ---------------------------------------------------------------------------

# ``grape_t_sandbox_provider_config`` 可投影/可更新的列（DDL 见 src/api/db_setup.py）。
_PROVIDER_CONFIG_COLUMNS = frozenset({
    "id", "name", "platform", "endpoint", "api_key_enc", "extra_config", "enabled",
    "max_sandboxes", "runtime_credential_id", "created_at", "updated_at", "updated_by",
    "provider_uid", "template_governance", "validation_status", "validation_error",
    "validated_at",
})

# ``grape_t_sandbox_provider_workers`` 可投影的列。
_PROVIDER_WORKER_COLUMNS = frozenset({
    "provider_id", "credential_id", "role", "created_by", "created_at",
})

# admin 库存列表的投影（顺序即行下标契约，调用方按下标取值）。
_PROVIDER_INVENTORY_COLUMNS = (
    "id", "platform", "endpoint", "enabled", "max_sandboxes", "template_governance",
    "runtime_credential_id", "name", "extra_config", "validation_status",
    "validation_error", "validated_at", "api_key_enc",
)

# settings Provider 列表的投影（顺序即行下标契约）。
_PROVIDER_LIST_COLUMNS = (
    "id", "platform", "endpoint", "api_key_enc", "extra_config", "enabled",
    "max_sandboxes", "updated_at", "runtime_credential_id", "name",
)

# 模板展示补数用的投影（id 在第一位，便于按 id 建 map）。
_PROVIDER_BRIEF_COLUMNS = ("id", "platform", "runtime_credential_id", "provider_uid")

# 健康检查 / provider_config_from_db 共用的 6 列投影。
_PROVIDER_CONNECTION_COLUMNS = (
    "runtime_credential_id", "platform", "endpoint", "api_key_enc", "extra_config",
    "max_sandboxes",
)


def _select_columns(columns, allowed) -> str:
    """把列名元组编译为投影片段；任何非白名单列直接拒绝（防注入）。"""
    _cols = [str(_c).strip() for _c in (columns or ("id",))]
    for _c in _cols:
        if _c not in allowed:
            raise ValueError(f"unknown provider column: {_c!r}")
    return ", ".join(_cols)


def provider_row(cursor, provider_id, columns=("id",)):
    """按 id 取 Provider 行（投影由调用方按白名单选择；无行返回 None）。"""
    cursor.execute(
        "SELECT " + _select_columns(columns, _PROVIDER_CONFIG_COLUMNS)
        + " FROM grape_t_sandbox_provider_config WHERE id=?",
        (str(provider_id),))
    return cursor.fetchone()


def provider_row_by_platform(cursor, platform, columns=("id",)):
    """按 platform 取 Provider 行（该表无 provider 列，platform 是唯一键口径）。"""
    cursor.execute(
        "SELECT " + _select_columns(columns, _PROVIDER_CONFIG_COLUMNS)
        + " FROM grape_t_sandbox_provider_config WHERE platform=?",
        (str(platform),))
    return cursor.fetchone()


def provider_rows_by_ids(cursor, provider_ids, columns=_PROVIDER_BRIEF_COLUMNS) -> list:
    """按 id 集合批量取 Provider 行（IN 查询；空集合返回空列表，不发 SQL）。"""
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
    """全部 Provider id（保持旧口径：跳过 NULL/空 id）。"""
    cursor.execute("SELECT id FROM grape_t_sandbox_provider_config")
    return [str(r[0]) for r in (cursor.fetchall() or []) if r and r[0]]


def provider_id_platform_rows(cursor) -> list:
    """(id, platform) 全量行——provider 名解析（凭据名 / platform 字符串）用。"""
    cursor.execute("SELECT id, platform FROM grape_t_sandbox_provider_config")
    return list(cursor.fetchall() or [])


def provider_inventory_rows(cursor, keyword=None) -> list:
    """admin 库存列表行（``ORDER BY platform, id``）；keyword 非空时四列模糊匹配。"""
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
    """settings Provider 列表行（``ORDER BY id``，顺序即行下标契约）。"""
    _cols = _select_columns(_PROVIDER_LIST_COLUMNS, _PROVIDER_CONFIG_COLUMNS)
    cursor.execute(f"SELECT {_cols} FROM grape_t_sandbox_provider_config ORDER BY id")
    return list(cursor.fetchall() or [])


def provider_config_rows(cursor) -> list:
    """``/sandbox-provider-configs`` 行（dict 化；旧库缺 provider_uid 时降级 ''）。

    Issue #5011：provider_uid 是后加列——旧库（迁移前启动）缺列时 SQL 直接引用会
    1146/no such column，故先探列再决定 SELECT 表达式；按 cursor.description 映射
    列名，后续补列不再漂移（原硬编码下标曾越界 500）。
    """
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
    """``runtime_credential_id > 0`` 的 (id, enabled, runtime_credential_id) 行。

    旧列兼容回退口径：只在 primary 映射缺失时补平台归属（新模型以映射为准）。
    """
    cursor.execute(
        "SELECT id, enabled, runtime_credential_id FROM grape_t_sandbox_provider_config "
        "WHERE runtime_credential_id > 0")
    return list(cursor.fetchall() or [])


def provider_ids_by_runtime_credential(cursor, credential_id) -> list:
    """旧列反查：``runtime_credential_id`` 指向该凭据的 Provider id 列表。"""
    cursor.execute(
        "SELECT id FROM grape_t_sandbox_provider_config "
        "WHERE runtime_credential_id=? AND runtime_credential_id>0",
        (credential_id,))
    return [str(r[0]) for r in (cursor.fetchall() or []) if r and r[0]]


def provider_worker_rows(cursor, provider_id) -> list:
    """(credential_id, role) 行（``ORDER BY role, credential_id``——列表展示顺序）。

    门禁口径与 ``resolve_provider_credential_ids`` 一致：``credential_id<=0`` 的绑定
    行不是有效凭据（旧库残留/解绑未清理），解析侧一律按「无凭据」处理，展示侧不得
    把它当成一个 Worker（否则管理台会出现 credential_id=0 的假 Worker，而凭据解析
    又说没有凭据 —— 同一事实两个结论）。
    """
    cursor.execute(
        "SELECT credential_id, role FROM grape_t_sandbox_provider_workers "
        "WHERE provider_id=? AND credential_id>0 ORDER BY role, credential_id",
        (str(provider_id),))
    return list(cursor.fetchall() or [])


def provider_worker_rows_bulk(cursor, provider_ids) -> dict:
    """批量版 ``provider_worker_rows``：``{provider_id: [(credential_id, role)]}``。

    管理台库存列表逐 Provider 查绑定是 N+1（15s 刷新）；这里一条 IN 查询取全，
    行序与单条版本一致（``ORDER BY role, credential_id``），调用方按首次命中取
    primary 的语义不变。空集合不发 SQL（与 ``provider_rows_by_ids`` 同口径）。
    """
    _ids = [str(_p) for _p in (provider_ids or []) if str(_p or "").strip()]
    if not _ids:
        return {}
    _ph = ",".join("?" * len(_ids))
    cursor.execute(
        "SELECT provider_id, credential_id, role FROM grape_t_sandbox_provider_workers "
        f"WHERE provider_id IN ({_ph}) AND credential_id>0 "
        "ORDER BY role, credential_id", tuple(_ids))
    # 键集与单条版本严格等价（含「该 Provider 无绑定」→ 空列表）：缺键会让调用方
    # 用 .get(pid) or [] 把「查不到」和「没有绑定」混为一谈，也让批量/单条对拍失真。
    _out: dict = {_pid: [] for _pid in _ids}
    for _pid, _cid, _role in (cursor.fetchall() or []):
        _out.setdefault(str(_pid), []).append((_cid, _role or "member"))
    return _out


def provider_worker_count(cursor, provider_id) -> int:
    """绑定 Worker 数（删除前「有 Worker 则 409」口径）。"""
    cursor.execute(
        "SELECT COUNT(*) FROM grape_t_sandbox_provider_workers WHERE provider_id=?",
        (str(provider_id),))
    _row = cursor.fetchone()
    return int((_row or [0])[0] or 0)


def provider_worker_platform_links(cursor) -> list:
    """(credential_id, provider_id, enabled) 全量绑定行——设备卡片平台徽标用。

    ``ORDER BY CASE WHEN role='primary' THEN 0 ELSE 1 END, credential_id``：primary
    先出现，调用方按首次命中取值，保证同一凭据在多 Provider 时以 primary 为准。
    """
    cursor.execute(
        "SELECT w.credential_id, w.provider_id, p.enabled "
        "FROM grape_t_sandbox_provider_workers w "
        "JOIN grape_t_sandbox_provider_config p ON p.id = w.provider_id "
        "ORDER BY CASE WHEN w.role='primary' THEN 0 ELSE 1 END, w.credential_id")
    return list(cursor.fetchall() or [])


def provider_ids_by_credential(cursor, credential_id) -> list:
    """by_credential：绑定该凭据的 Provider id 列表（cloud_worker 模板过滤用）。

    与旧 ``pc.id IN (SELECT provider_id FROM ...)`` 子查询等价（IN 语义对重复免疫）。
    """
    cursor.execute(
        "SELECT provider_id FROM grape_t_sandbox_provider_workers WHERE credential_id=?",
        (credential_id,))
    return [str(r[0]) for r in (cursor.fetchall() or []) if r and r[0]]


def provider_binding_for_credential(cursor, credential_id) -> tuple:
    """凭据 → 唯一绑定的 ``(provider_id, role)``；mapping 优先，旧列回退。

    ``provider_workers.credential_id`` 有 UNIQUE 约束，所以 mapping 至多一条。
    返回 ``("", "")`` = 该凭据没有 Provider（手动/已解绑）。role 为 ``legacy``
    表示历史单绑定（旧列 ``runtime_credential_id``），新代码不应再写该列。
    """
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
    """凭据的全部 Provider 归属：``[(provider_id, role), ...]``。

    mapping（新模型）优先；旧列指向的 Provider 若不在 mapping 里再补一条
    ``role='legacy'``（历史残留，换发/回收仍需兼容）。
    """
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
    """admin 直建 Provider（无 Worker）：14 列全量 INSERT（时间列显式写入）。"""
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
    """沙箱凭据登记 Provider（11 列 INSERT；created_at/updated_at 走 DDL 默认值）。"""
    cursor.execute(
        "INSERT INTO grape_t_sandbox_provider_config "
        "(id, platform, endpoint, api_key_enc, extra_config, enabled, max_sandboxes, "
        "updated_by, runtime_credential_id, provider_uid, template_governance) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (provider_id, platform, endpoint, api_key_enc, extra_config, enabled,
         max_sandboxes, updated_by, runtime_credential_id, provider_uid,
         template_governance))


def update_provider_config(cursor, provider_id, **fields) -> int:
    """按白名单列更新 Provider 行；未给出的列一律不动，返回受影响行数。

    调用方只传本次真正要写的列——与迁移前每条 UPDATE 的 SET 子句一一对应，
    既不会顺手刷新 updated_at，也不会把 None 写进旧值（保留语义在调用方）。
    """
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
    """Provider ↔ Worker 绑定（IGNORE 幂等：重复绑定不改既有 role）。"""
    from src.kernel.mysql_compat import get_db_backend

    _ignore = "INSERT IGNORE" if get_db_backend() == "mysql" else "INSERT OR IGNORE"
    cursor.execute(
        f"{_ignore} INTO grape_t_sandbox_provider_workers "
        "(provider_id, credential_id, role, created_by, created_at) VALUES (?,?,?,?,?)",
        (str(provider_id), int(credential_id), role, created_by, created_at))


def delete_provider_config(cursor, provider_id) -> int:
    """删单个 Provider 配置行（返回受影响行数）。"""
    cursor.execute(
        "DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (str(provider_id),))
    return int(getattr(cursor, "rowcount", 0) or 0)


def delete_provider_workers(cursor, provider_id) -> int:
    """删该 Provider 的全部 Worker 绑定（返回受影响行数）。"""
    cursor.execute(
        "DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?",
        (str(provider_id),))
    return int(getattr(cursor, "rowcount", 0) or 0)


def delete_orphan_provider_configs(cursor, alive_credential_ids) -> int:
    """清理旧列悬空的 Provider 行（``runtime_credential_id`` 不在存活集）。

    ``role='primary'`` 映射在 ``provider_workers``，这里只兜底旧列（历史残留）。
    无存活集时退化为「删所有旧列 > 0 的行」（与迁移前 else 分支一致）。
    """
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
