"""worker_core：唯一 Worker 队列 + 唯一事件表 + Provider/Worker 绑定（202612230004）。

收敛口径（docs/design/global-workers.md §10.22）：

- 唯一队列 ``grape_t_sandbox_worker_jobs``：probe / scan / cleanup / validate_cred /
  check_template / kill_sandbox / observe / health 全类型共用
  ``job_type``；scan 台账的计数列（``scan_total``…``scan_updated``）与租约列
  ``locked_until`` 并入；``source_table``/``legacy_id`` 记录历史行来源，
  唯一索引 ``uq_worker_jobs_legacy`` 保证回填幂等（重跑不重行）。
- 唯一事件表 ``grape_t_sandbox_worker_job_events``（由 ``probe_job_events`` 迁名）。
- ``grape_t_sandbox_provider_workers`` 保留绑定事实，并落 Worker 能力声明三列
  （``worker_version`` / ``supported_job_types`` / ``capabilities_updated_at``）。
- 限速不建表：``probe_claim_rate`` 的语义由 worker_jobs 上
  ``(claim_credential_id, claimed_at)`` 纯派生（见索引 idx_worker_jobs_claimed_at）。

本迁移 kind=backfill：建表/补列/建索引 + 旧表数据幂等回填 + 后置一致性校验。
旧表只在数据校验一致后由 202612230008 备份并 DROP；本迁移对旧表只读。
"""
from __future__ import annotations

import logging

from src.kernel.env_values import env_int

log = logging.getLogger(__name__)

WORKER_JOBS = "grape_t_sandbox_worker_jobs"
WORKER_EVENTS = "grape_t_sandbox_worker_job_events"
PROVIDER_WORKERS = "grape_t_sandbox_provider_workers"
PROVIDER_CONFIG = "grape_t_sandbox_provider_config"

LEGACY_SCAN_JOBS = "grape_t_sandbox_scan_jobs"
LEGACY_PROBE_JOBS = "grape_t_sandbox_probe_jobs"
LEGACY_PROBE_EVENTS = "grape_t_sandbox_probe_job_events"
LEGACY_CLAIM_RATE = "grape_t_sandbox_probe_claim_rate"

LEGACY_JOB_TABLES = (LEGACY_SCAN_JOBS, LEGACY_PROBE_JOBS)

_PROVIDER_WORKERS_DDL = f"""
CREATE TABLE IF NOT EXISTS {PROVIDER_WORKERS} (
    provider_id VARCHAR(191) NOT NULL,
    credential_id INTEGER NOT NULL,
    role VARCHAR(16) NOT NULL DEFAULT 'member',
    worker_version VARCHAR(64) DEFAULT '',
    supported_job_types TEXT DEFAULT '[]',
    capabilities_updated_at VARCHAR(64) DEFAULT '',
    created_by VARCHAR(64) DEFAULT '',
    created_at VARCHAR(64) NOT NULL,
    PRIMARY KEY (provider_id, credential_id),
    UNIQUE (credential_id)
)
"""

# 能力声明三列：与 db_setup 的 provider_workers DDL 逐列一致（cappersist2 同步落地，
# 合并时以 db_setup 为准核对；此处负责存量库补列，避免两处 DDL 漂移）。
PROVIDER_WORKER_CAPABILITY_COLUMNS = (
    ("worker_version", "VARCHAR(64) DEFAULT ''"),
    ("supported_job_types", "TEXT DEFAULT '[]'"),
    ("capabilities_updated_at", "VARCHAR(64) DEFAULT ''"),
)

_WORKER_JOBS_DDL = f"""
CREATE TABLE IF NOT EXISTS {WORKER_JOBS} (
    id TEXT PRIMARY KEY,
    provider_id VARCHAR(191) NOT NULL,
    template_db_id VARCHAR(191) NOT NULL DEFAULT '',
    template_ref VARCHAR(255) DEFAULT '',
    status VARCHAR(16) NOT NULL DEFAULT 'queued',
    result_json TEXT DEFAULT '',
    error VARCHAR(512) DEFAULT '',
    created_by VARCHAR(64) DEFAULT '',
    created_at VARCHAR(64) NOT NULL,
    started_at VARCHAR(64) DEFAULT '',
    finished_at VARCHAR(64) DEFAULT '',
    updated_at VARCHAR(64) NOT NULL,
    executor VARCHAR(16) NOT NULL DEFAULT 'auto',
    claimed_by VARCHAR(191) DEFAULT '',
    claimed_at VARCHAR(64) DEFAULT '',
    lease_until VARCHAR(64) DEFAULT '',
    attempt INT NOT NULL DEFAULT 0,
    worker_version VARCHAR(64) DEFAULT '',
    job_type VARCHAR(16) NOT NULL DEFAULT 'probe',
    payload_json TEXT DEFAULT '',
    claim_credential_id INTEGER NOT NULL DEFAULT 0,
    claim_legacy INTEGER NOT NULL DEFAULT 0,
    next_attempt_at VARCHAR(64) DEFAULT '',
    dead_letter_at VARCHAR(64) DEFAULT '',
    max_attempts INT NOT NULL DEFAULT 5,
    scan_total INTEGER NOT NULL DEFAULT 0,
    scan_done INTEGER NOT NULL DEFAULT 0,
    scan_failed INTEGER NOT NULL DEFAULT 0,
    scan_added INTEGER NOT NULL DEFAULT 0,
    scan_disabled INTEGER NOT NULL DEFAULT 0,
    scan_updated INTEGER NOT NULL DEFAULT 0,
    locked_until VARCHAR(64) DEFAULT '',
    source_table VARCHAR(64) DEFAULT NULL,
    legacy_id VARCHAR(191) DEFAULT NULL
)
"""

WORKER_JOB_COLUMNS = (
    ("executor", "VARCHAR(16) NOT NULL DEFAULT 'auto'"),
    ("claimed_by", "VARCHAR(191) DEFAULT ''"),
    ("claimed_at", "VARCHAR(64) DEFAULT ''"),
    ("lease_until", "VARCHAR(64) DEFAULT ''"),
    ("attempt", "INT NOT NULL DEFAULT 0"),
    ("worker_version", "VARCHAR(64) DEFAULT ''"),
    ("job_type", "VARCHAR(16) NOT NULL DEFAULT 'probe'"),
    ("payload_json", "TEXT DEFAULT ''"),
    ("claim_credential_id", "INTEGER NOT NULL DEFAULT 0"),
    ("claim_legacy", "INTEGER NOT NULL DEFAULT 0"),
    ("next_attempt_at", "VARCHAR(64) DEFAULT ''"),
    ("dead_letter_at", "VARCHAR(64) DEFAULT ''"),
    ("max_attempts", "INT NOT NULL DEFAULT 5"),
    ("scan_total", "INTEGER NOT NULL DEFAULT 0"),
    ("scan_done", "INTEGER NOT NULL DEFAULT 0"),
    ("scan_failed", "INTEGER NOT NULL DEFAULT 0"),
    ("scan_added", "INTEGER NOT NULL DEFAULT 0"),
    ("scan_disabled", "INTEGER NOT NULL DEFAULT 0"),
    ("scan_updated", "INTEGER NOT NULL DEFAULT 0"),
    ("locked_until", "VARCHAR(64) DEFAULT ''"),
    ("source_table", "VARCHAR(64) DEFAULT NULL"),
    ("legacy_id", "VARCHAR(191) DEFAULT NULL"),
)

SCAN_COUNT_COLUMNS = tuple(
    (name, ddl) for name, ddl in WORKER_JOB_COLUMNS if name.startswith("scan_"))

# binding_repair 也 ensure 一次（spec B4「scan 租约」），常量只在这里定义，避免两处漂移。
LEASE_COLUMNS = (("locked_until", "VARCHAR(64) DEFAULT ''"),)

_WORKER_EVENTS_DDL = f"""
CREATE TABLE IF NOT EXISTS {WORKER_EVENTS} (
    id VARCHAR(191) PRIMARY KEY,
    job_id VARCHAR(191) NOT NULL,
    provider_id VARCHAR(191) NOT NULL,
    action VARCHAR(32) NOT NULL,
    worker VARCHAR(191) DEFAULT '',
    detail_json TEXT DEFAULT '',
    created_at VARCHAR(64) NOT NULL
)
"""

INDEXES = (
    ("idx_worker_jobs_provider", WORKER_JOBS,
     f"CREATE INDEX IF NOT EXISTS idx_worker_jobs_provider "
     f"ON {WORKER_JOBS}(provider_id, status, created_at)"),
    ("idx_worker_jobs_retry", WORKER_JOBS,
     f"CREATE INDEX IF NOT EXISTS idx_worker_jobs_retry "
     f"ON {WORKER_JOBS}(status, next_attempt_at)"),
    ("idx_worker_jobs_claim_cred", WORKER_JOBS,
     f"CREATE INDEX IF NOT EXISTS idx_worker_jobs_claim_cred "
     f"ON {WORKER_JOBS}(claim_credential_id, status, created_at)"),
    ("idx_worker_jobs_type_status", WORKER_JOBS,
     f"CREATE INDEX IF NOT EXISTS idx_worker_jobs_type_status "
     f"ON {WORKER_JOBS}(job_type, status, created_at)"),
    # 纯派生限速：COUNT(*) WHERE claim_credential_id=? AND claimed_at>cutoff
    ("idx_worker_jobs_claimed_at", WORKER_JOBS,
     f"CREATE INDEX IF NOT EXISTS idx_worker_jobs_claimed_at "
     f"ON {WORKER_JOBS}(claim_credential_id, claimed_at)"),
    ("uq_worker_jobs_legacy", WORKER_JOBS,
     f"CREATE UNIQUE INDEX IF NOT EXISTS uq_worker_jobs_legacy "
     f"ON {WORKER_JOBS}(source_table, legacy_id)"),
    ("idx_worker_job_events_job", WORKER_EVENTS,
     f"CREATE INDEX IF NOT EXISTS idx_worker_job_events_job "
     f"ON {WORKER_EVENTS}(job_id, created_at)"),
    ("idx_worker_job_events_created", WORKER_EVENTS,
     f"CREATE INDEX IF NOT EXISTS idx_worker_job_events_created "
     f"ON {WORKER_EVENTS}(created_at)"),
)

REQUIRED_JOB_COLUMNS = {"id", "provider_id", "template_db_id", "status", "created_at",
                        "updated_at", "job_type", "payload_json",
                        "claim_credential_id", "claim_legacy", "max_attempts",
                        "next_attempt_at", "dead_letter_at", "claimed_at",
                        "scan_total", "scan_done", "scan_failed", "scan_added",
                        "scan_disabled", "scan_updated", "locked_until",
                        "source_table", "legacy_id"}
REQUIRED_EVENT_COLUMNS = {"id", "job_id", "provider_id", "action", "worker",
                          "detail_json", "created_at"}
REQUIRED_PROVIDER_WORKER_COLUMNS = {"provider_id", "credential_id", "role",
                                    "worker_version", "supported_job_types",
                                    "capabilities_updated_at"}

_JOB_INSERT_COLUMNS = (
    "provider_id, template_db_id, template_ref, status, result_json, error, "
    "created_by, created_at, started_at, finished_at, updated_at, job_type, "
    "payload_json, scan_total, scan_done, scan_failed, scan_added, scan_disabled, "
    "scan_updated, locked_until, source_table, legacy_id")


def _cols(c, table: str) -> set:
    from src.kernel.ddl_safety import table_columns

    return set(table_columns(c, table))


def _table_exists(c, table: str) -> bool:
    from src.kernel.ddl_safety import table_exists

    return table_exists(c, table)


def ensure_worker_core_schema(conn=None) -> None:
    """幂等建表/补列/建索引（worker_jobs / worker_job_events / provider_workers）。"""
    from src.kernel.ddl_safety import ensure_column
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        c.execute(_PROVIDER_WORKERS_DDL)
        for col, ddl in PROVIDER_WORKER_CAPABILITY_COLUMNS:
            ensure_column(c, PROVIDER_WORKERS, col, ddl, allow_copy=True, strict=True)
        c.execute(_WORKER_JOBS_DDL)
        for col, ddl in WORKER_JOB_COLUMNS:
            # TEXT 列带 DEFAULT 在 MySQL 只能走表达式/剥默认，allow_copy 放行 COPY 兜底
            ensure_column(c, WORKER_JOBS, col, ddl,
                          allow_copy=col in ("payload_json", "source_table", "legacy_id"))
        c.execute(_WORKER_EVENTS_DDL)
        for _name, _table, ddl in INDEXES:
            c.execute(ddl)
        _backfill_provider_worker_bindings(c, conn)
        conn.commit()


def _insert_ignore_prefix(conn) -> str:
    """按实际连接/后端选 INSERT OR IGNORE（SQLite）或 INSERT IGNORE（MySQL）。

    先按连接类型判定 SQLite，避免测试或脚本传入 SQLite 连接时被环境变量
    ``DEVOPS_DB_BACKEND=mysql`` 误判成 MySQL 语法。
    """
    import sqlite3

    if isinstance(conn, sqlite3.Connection):
        return "INSERT OR IGNORE"
    from src.kernel.mysql_compat import get_db_backend

    return "INSERT IGNORE" if get_db_backend() == "mysql" else "INSERT OR IGNORE"


def provider_workers_backfill_sql(prefix: str = "INSERT OR IGNORE") -> str:
    """存量 Provider 回填 SQL（供迁移与单测共同断言双方言语句）。"""
    return (
        f"{prefix} INTO {PROVIDER_WORKERS} "
        "(provider_id, credential_id, role, created_by, created_at) "
        "SELECT id, runtime_credential_id, 'primary', 'legacy-backfill', ? "
        f"FROM {PROVIDER_CONFIG} "
        "WHERE COALESCE(runtime_credential_id, 0) > 0"
    )


def provider_binding_promote_chunk() -> int:
    """每批提升 primary 的绑定对数：env ``PROVIDER_BINDING_PROMOTE_CHUNK``（下限 1）。"""
    return env_int("PROVIDER_BINDING_PROMOTE_CHUNK", 200, minimum=1)


def provider_shared_credential_groups(c) -> dict[int, list[str]]:
    """存量脏数据：同一 runtime_credential_id 被多个 Provider 共用（唯一约束冲突源）。

    公共入口（迁移模块可引用）：返回 ``credential_id -> [provider_id, ...]``。
    """
    rows = c.execute(
        f"SELECT id, COALESCE(runtime_credential_id, 0) FROM {PROVIDER_CONFIG} "
        "WHERE COALESCE(runtime_credential_id, 0) > 0").fetchall() or []
    groups: dict[int, list[str]] = {}
    for r in rows:
        groups.setdefault(int(r[1] or 0), []).append(str(r[0]))
    return {cid: pids for cid, pids in groups.items() if len(pids) > 1}


def provider_shared_credential_ids(c) -> set[int]:
    """共享 runtime_credential_id 集合（公共入口）。"""
    return set(provider_shared_credential_groups(c))


def provider_shared_credential_unbound_groups(c) -> dict[int, list[str]]:
    """共享凭据组里“组内没有任何归属绑定行”的组（单独校验，避免整组被静默跳过）。

    正常共享冲突回填会插入/保留组内一条绑定；若组内一条都没有，说明唯一绑定位
    已被组外 Provider 占用或插入失败，属真实不一致，不能按共享冲突放过。
    """
    unbound: dict[int, list[str]] = {}
    for cid, pids in provider_shared_credential_groups(c).items():
        marks = ",".join("?" * len(pids))
        row = c.execute(
            f"SELECT COUNT(*) FROM {PROVIDER_WORKERS} "
            f"WHERE credential_id = ? AND provider_id IN ({marks})",
            (cid, *pids)).fetchone()
        if int((row or [0])[0] or 0) == 0:
            unbound[cid] = pids
    return unbound


def _backfill_provider_worker_bindings(c, conn=None, *, now: str = "") -> int:
    """把旧列 provider_config.runtime_credential_id 幂等补成 primary 绑定行。

    缺失绑定行用 INSERT ... IGNORE 补 primary；已有同凭据的非 primary 绑定行在
    provider 尚无其他 primary 时提升为 primary（旧列仍标记主凭据，不改其值）。
    回填后校验：任何 runtime_credential_id > 0 的 Provider 缺绑定行即抛错，不静默丢绑定。
    例外（存量脏数据不阻断启动）：同一 credential_id 被多个 Provider 共用时，
    provider_workers 对 credential_id 的唯一约束只能保留先入库的一条；其余 Provider
    记 ERROR 日志后跳过（不因此让整个迁移/启动失败）。
    provider_config.created_at 在生产 MySQL 是 DATETIME，禁止与空串比较；
    回填行显式写迁移时间参数到 VARCHAR 的 provider_workers.created_at。
    """
    legacy_cfg = PROVIDER_CONFIG
    if not _table_exists(c, legacy_cfg):
        return 0
    if "runtime_credential_id" not in _cols(c, legacy_cfg):
        return 0
    if not _table_exists(c, PROVIDER_WORKERS):
        return 0
    if not now:
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc).isoformat()
    _shared_creds = provider_shared_credential_ids(c)
    if _shared_creds:
        log.error(
            "provider_workers 回填：发现共享 runtime_credential_id=%s（多个 Provider 共用），"
            "唯一约束只保留先入库的一条绑定，其余 Provider 跳过且不阻断启动；"
            "请人工清理 provider_config.runtime_credential_id 后重新绑定（已盖章迁移不会自动重跑）",
            sorted(_shared_creds)[:20])
    c.execute(provider_workers_backfill_sql(_insert_ignore_prefix(conn)), (now,))
    changed = int(getattr(c, "rowcount", 0) or 0)
    c.execute(
        f"SELECT w.provider_id, w.credential_id FROM {PROVIDER_WORKERS} w "
        f"JOIN {legacy_cfg} p ON p.id = w.provider_id "
        "WHERE COALESCE(p.runtime_credential_id, 0) = w.credential_id "
        "AND w.role <> 'primary' AND NOT EXISTS ("
        f"SELECT 1 FROM {PROVIDER_WORKERS} w2 WHERE w2.provider_id = w.provider_id "
        "AND w2.role = 'primary')")
    to_promote = [(str(r[0]), r[1]) for r in (c.fetchall() or [])]
    chunk = provider_binding_promote_chunk()
    for _i in range(0, len(to_promote), chunk):
        _chunk = to_promote[_i:_i + chunk]
        _clause = " OR ".join("(provider_id=? AND credential_id=?)" for _ in _chunk)
        _params = []
        for _pid, _cid in _chunk:
            _params.extend((_pid, _cid))
        c.execute(
            f"UPDATE {PROVIDER_WORKERS} SET role='primary' "
            f"WHERE role <> 'primary' AND ({_clause})",
            tuple(_params))
        changed += int(getattr(c, "rowcount", 0) or 0)
    c.execute(
        f"SELECT p.id, COALESCE(p.runtime_credential_id, 0) FROM {legacy_cfg} p "
        "WHERE COALESCE(p.runtime_credential_id, 0) > 0 AND NOT EXISTS ("
        f"SELECT 1 FROM {PROVIDER_WORKERS} w WHERE w.provider_id = p.id "
        "AND w.credential_id = p.runtime_credential_id)")
    missing = [str(r[0]) for r in (c.fetchall() or [])
               if int(r[1] or 0) not in _shared_creds]
    if missing:
        raise RuntimeError(
            "provider_workers 回填未收敛：缺少绑定行的 Provider "
            + ", ".join(missing[:20]))
    unbound_shared = provider_shared_credential_unbound_groups(c)
    if unbound_shared:
        raise RuntimeError(
            "provider_workers 回填未收敛：共享凭据组内无任何归属绑定 "
            + ", ".join(
                f"{cid}=[{','.join(pids[:5])}]"
                for cid, pids in sorted(unbound_shared.items())[:10]))
    return changed


def ensure_provider_worker_bindings(conn=None) -> int:
    """公共入口：幂等回填 provider_workers primary 绑定行（返回新增/提升行数）。

    供 202612250001 版本化迁移调用，避免外部模块直接引用本文件的私有 helper。
    """
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        added = _backfill_provider_worker_bindings(c, conn)
        conn.commit()
    return added


def provider_config_columns(c) -> set:
    """公共入口：旧 Provider 配置表现有列（缺表返回空集合）。"""
    if not _table_exists(c, PROVIDER_CONFIG):
        return set()
    return _cols(c, PROVIDER_CONFIG)


def _index_names(cursor, table: str) -> set:
    rows = cursor.execute(f"PRAGMA index_list({table})").fetchall() or []
    return {str(r[1]) for r in rows}


def verify_worker_core_schema(conn=None) -> None:
    """post_check：三表列齐 + 索引在位（缺一不盖章）。"""
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    c = conn.cursor()
    job_cols = _cols(c, WORKER_JOBS)
    if not job_cols or not REQUIRED_JOB_COLUMNS.issubset(job_cols):
        raise RuntimeError(
            f"202612230004 post_check 未收敛：{WORKER_JOBS} 缺列 "
            f"{sorted(REQUIRED_JOB_COLUMNS - job_cols)}")
    event_cols = _cols(c, WORKER_EVENTS)
    if not event_cols or not REQUIRED_EVENT_COLUMNS.issubset(event_cols):
        raise RuntimeError(
            f"202612230004 post_check 未收敛：{WORKER_EVENTS} 缺列 "
            f"{sorted(REQUIRED_EVENT_COLUMNS - event_cols)}")
    pw_cols = _cols(c, PROVIDER_WORKERS)
    if not pw_cols or not REQUIRED_PROVIDER_WORKER_COLUMNS.issubset(pw_cols):
        raise RuntimeError(
            f"202612230004 post_check 未收敛：{PROVIDER_WORKERS} 缺列 "
            f"{sorted(REQUIRED_PROVIDER_WORKER_COLUMNS - pw_cols)}")
    missing_idx = [(name, table) for name, table, _ddl in INDEXES
                   if name not in _index_names(c, table)]
    if missing_idx:
        raise RuntimeError(f"202612230004 post_check 未收敛：缺索引 {missing_idx}")


def _select(alias: str, name: str, cols: set, default: str) -> str:
    return f"COALESCE({alias}.{name},{default})" if name in cols else default


def _sum(cols: set, name: str, default: str = "0") -> str:
    return f"COALESCE(SUM({name}),{default})" if name in cols else default


def _count(c, sql: str, params: tuple = ()) -> int:
    c.execute(sql, params)
    return int((c.fetchone() or [0])[0] or 0)


def _copy_rows(c, legacy: str, columns: str, select_exprs: str) -> dict:
    """旧表行 → worker_jobs（按 source_table/legacy_id 幂等）；id 冲突时换新 uid。"""
    from src.kernel.sandbox_uid import new_row_uid

    c.execute(
        f"INSERT INTO {WORKER_JOBS} (id, {columns}) "
        f"SELECT l.id, {select_exprs} FROM {legacy} l "
        f"WHERE NOT EXISTS (SELECT 1 FROM {WORKER_JOBS} w "
        f"WHERE w.source_table=? AND w.legacy_id=l.id)",
        (legacy,))
    copied = int(c.rowcount or 0)
    c.execute(f"SELECT l.id FROM {legacy} l WHERE NOT EXISTS "
              f"(SELECT 1 FROM {WORKER_JOBS} w "
              f"WHERE w.source_table=? AND w.legacy_id=l.id)", (legacy,))
    leftovers = [str(r[0]) for r in (c.fetchall() or [])]
    for legacy_id in leftovers:
        c.execute(
            f"INSERT INTO {WORKER_JOBS} (id, {columns}) "
            f"SELECT ?, {select_exprs} FROM {legacy} l WHERE l.id=?",
            (new_row_uid(), legacy_id))
    return {"copied": copied, "collisions": len(leftovers)}


def _scan_select(cols: set) -> str:
    return ", ".join((
        "l.provider_id", "''", "''", "l.status", "''",
        _select("l", "error", cols, "''"),
        _select("l", "created_by", cols, "''"),
        "l.created_at", "''",
        "CASE WHEN l.status IN ('succeeded','failed') THEN l.updated_at ELSE '' END",
        "l.updated_at", "'scan'", "'{}'",
        _select("l", "total", cols, "0"),
        _select("l", "done", cols, "0"),
        _select("l", "failed", cols, "0"),
        _select("l", "added", cols, "0"),
        _select("l", "disabled", cols, "0"),
        _select("l", "updated", cols, "0"),
        _select("l", "locked_until", cols, "''"),
        f"'{LEGACY_SCAN_JOBS}'", "l.id",
    ))


def _backfill_scan_jobs(c) -> dict:
    cols = _cols(c, LEGACY_SCAN_JOBS)
    if not cols:
        return {"source": LEGACY_SCAN_JOBS, "copied": 0, "collisions": 0, "present": False}
    copied = _copy_rows(c, LEGACY_SCAN_JOBS, _JOB_INSERT_COLUMNS, _scan_select(cols))
    return {"source": LEGACY_SCAN_JOBS, "copied": copied["copied"],
            "collisions": copied["collisions"], "present": True}


_PROBE_SPEC = (
    ("provider_id", "''"), ("template_db_id", "''"), ("template_ref", "''"),
    ("status", "'queued'"), ("result_json", "''"), ("error", "''"), ("created_by", "''"),
    ("created_at", "''"), ("started_at", "''"), ("finished_at", "''"), ("updated_at", "''"),
    ("job_type", "'probe'"), ("payload_json", "'{}'"), ("claimed_by", "''"),
    ("claimed_at", "''"), ("lease_until", "''"), ("attempt", "0"),
    ("worker_version", "''"), ("claim_credential_id", "0"),
    ("next_attempt_at", "''"), ("dead_letter_at", "''"), ("max_attempts", "5"),
)


def _probe_columns() -> str:
    return ", ".join(name for name, _default in _PROBE_SPEC) + ", source_table, legacy_id"


def _probe_select(cols: set) -> str:
    exprs = [_select("l", name, cols, default) for name, default in _PROBE_SPEC]
    exprs += [f"'{LEGACY_PROBE_JOBS}'", "l.id"]
    return ", ".join(exprs)


def _backfill_probe_jobs(c) -> dict:
    cols = _cols(c, LEGACY_PROBE_JOBS)
    if not cols:
        return {"source": LEGACY_PROBE_JOBS, "copied": 0, "collisions": 0, "present": False}
    copied = _copy_rows(c, LEGACY_PROBE_JOBS, _probe_columns(), _probe_select(cols))
    return {"source": LEGACY_PROBE_JOBS, "copied": copied["copied"],
            "collisions": copied["collisions"], "present": True}


def _backfill_events(c) -> dict:
    cols = _cols(c, LEGACY_PROBE_EVENTS)
    if not cols:
        return {"source": LEGACY_PROBE_EVENTS, "copied": 0, "present": False}
    exprs = ", ".join((
        "l.id", "l.job_id", _select("l", "provider_id", cols, "''"),
        "l.action", _select("l", "worker", cols, "''"),
        _select("l", "detail_json", cols, "''"), "l.created_at",
    ))
    c.execute(
        f"INSERT INTO {WORKER_EVENTS} (id, job_id, provider_id, action, worker, "
        f"detail_json, created_at) SELECT {exprs} FROM {LEGACY_PROBE_EVENTS} l "
        f"WHERE NOT EXISTS (SELECT 1 FROM {WORKER_EVENTS} n WHERE n.id=l.id)")
    return {"source": LEGACY_PROBE_EVENTS, "copied": int(c.rowcount or 0), "present": True}


def converge_legacy_job_data(conn=None) -> dict:
    """幂等回填：scan/probe 旧队列 → worker_jobs，probe 事件 → worker_job_events。"""
    from src.kernel.session_manager import db, db_lock

    conn = conn if conn is not None else db
    with db_lock:
        c = conn.cursor()
        report = {
            "jobs": [_backfill_scan_jobs(c), _backfill_probe_jobs(c)],
            "events": _backfill_events(c),
        }
        conn.commit()
    return report


def _parity(c, legacy: str) -> list:
    problems = []
    legacy_total = _count(c, f"SELECT COUNT(*) FROM {legacy}")
    migrated = _count(c, f"SELECT COUNT(*) FROM {WORKER_JOBS} WHERE source_table=?", (legacy,))
    if legacy_total != migrated:
        problems.append(f"{legacy}: rows legacy={legacy_total} migrated={migrated}")
    if legacy_total:
        missing = _count(c,
                         f"SELECT COUNT(*) FROM {legacy} l WHERE NOT EXISTS (SELECT 1 FROM "
                         f"{WORKER_JOBS} w WHERE w.source_table=? AND w.legacy_id=l.id)",
                         (legacy,))
        if missing:
            problems.append(f"{legacy}: {missing} 行缺 legacy_id 映射")
        c.execute(f"SELECT status, COUNT(*) FROM {legacy} GROUP BY status")
        legacy_status = {str(r[0] or ""): int(r[1] or 0) for r in (c.fetchall() or [])}
        c.execute(f"SELECT status, COUNT(*) FROM {WORKER_JOBS} WHERE source_table=? "
                  f"GROUP BY status", (legacy,))
        migrated_status = {str(r[0] or ""): int(r[1] or 0) for r in (c.fetchall() or [])}
        if legacy_status != migrated_status:
            problems.append(f"{legacy}: status 分布 legacy={legacy_status} "
                            f"migrated={migrated_status}")
    return problems


def verify_legacy_job_data(conn=None) -> list:
    """数据一致性校验（计数/状态/计数列/事件 id）；返回问题清单，不 raise。"""
    from src.kernel.session_manager import db

    conn = conn if conn is not None else db
    c = conn.cursor()
    problems = []
    if _table_exists(c, LEGACY_SCAN_JOBS):
        cols = _cols(c, LEGACY_SCAN_JOBS)
        problems.extend(_parity(c, LEGACY_SCAN_JOBS))
        legacy_sum = _count(c, "SELECT " + "+".join((
            _sum(cols, "total"), _sum(cols, "done"), _sum(cols, "failed"),
            _sum(cols, "added"), _sum(cols, "disabled"), _sum(cols, "updated"))) +
            f" FROM {LEGACY_SCAN_JOBS}")
        migrated_sum = _count(c, "SELECT COALESCE(SUM(scan_total),0)+COALESCE(SUM(scan_done),0)+"
                                 "COALESCE(SUM(scan_failed),0)+COALESCE(SUM(scan_added),0)+"
                                 "COALESCE(SUM(scan_disabled),0)+COALESCE(SUM(scan_updated),0) "
                                 f"FROM {WORKER_JOBS} WHERE source_table=?", (LEGACY_SCAN_JOBS,))
        if legacy_sum != migrated_sum:
            problems.append(f"{LEGACY_SCAN_JOBS}: 计数字段 legacy={legacy_sum} "
                            f"migrated={migrated_sum}")
    if _table_exists(c, LEGACY_PROBE_JOBS):
        cols = _cols(c, LEGACY_PROBE_JOBS)
        problems.extend(_parity(c, LEGACY_PROBE_JOBS))
        if "result_json" in cols:
            legacy_jobs = _count(c, f"SELECT COUNT(*) FROM {LEGACY_PROBE_JOBS} l "
                                    f"WHERE COALESCE(l.result_json,'')<>''")
            migrated_jobs = _count(c, f"SELECT COUNT(*) FROM {WORKER_JOBS} "
                                      f"WHERE source_table=? AND COALESCE(result_json,'')<>''",
                                   (LEGACY_PROBE_JOBS,))
            if legacy_jobs != migrated_jobs:
                problems.append(f"{LEGACY_PROBE_JOBS}: result_json 非空 legacy={legacy_jobs} "
                                f"migrated={migrated_jobs}")
    if _table_exists(c, LEGACY_PROBE_EVENTS):
        legacy_total = _count(c, f"SELECT COUNT(*) FROM {LEGACY_PROBE_EVENTS}")
        missing = _count(c, f"SELECT COUNT(*) FROM {LEGACY_PROBE_EVENTS} l WHERE NOT EXISTS ("
                            f"SELECT 1 FROM {WORKER_EVENTS} e WHERE e.id=l.id)")
        migrated = _count(c, f"SELECT COUNT(*) FROM {WORKER_EVENTS} e WHERE EXISTS ("
                             f"SELECT 1 FROM {LEGACY_PROBE_EVENTS} l WHERE l.id=e.id)")
        if missing or migrated != legacy_total:
            problems.append(f"{LEGACY_PROBE_EVENTS}: legacy={legacy_total} "
                            f"migrated={migrated} missing={missing}")
    return problems


def converge_worker_core(conn=None) -> dict:
    """建表/补列/索引 → 幂等回填 → 后置校验（不一致即 raise，不盖章）。"""
    ensure_worker_core_schema(conn)
    report = converge_legacy_job_data(conn)
    verify_worker_core_schema(conn)
    problems = verify_legacy_job_data(conn)
    if problems:
        raise RuntimeError("202612230004 post_check 数据未收敛: " + "; ".join(problems))
    return report


def verify_worker_core(conn=None) -> None:
    verify_worker_core_schema(conn)
    problems = verify_legacy_job_data(conn)
    if problems:
        raise RuntimeError("202612230004 post_check 数据未收敛: " + "; ".join(problems))


MIGRATION = {
    "version": "202612230004",
    "name": "worker-core-unified-queue",
    "kind": "backfill",
    "fn": converge_worker_core,
    "domains": ("mgmt",),
    "post_check": verify_worker_core,
}