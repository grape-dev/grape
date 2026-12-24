"""唯一 job 队列/事件表迁移：旧表数据 → worker_jobs / worker_job_events → DROP。

并入 worker_job_perf_ops（索引迁移 / 保留期 purge 挂点 / 模板 job LIMIT）与
admin_global_workers_sql_budget（列表批量查询一致 + SQL 条数预算）。"""
from __future__ import annotations

import json
import pathlib
import sqlite3

import pytest

# 合并导入（来自并入的同族测试文件）
import inspect

import uuid

from collections import Counter

from datetime import datetime, timedelta, timezone

import contextlib

from datetime import datetime, timezone


SCAN_DDL = """
CREATE TABLE grape_t_sandbox_scan_jobs (
    id TEXT PRIMARY KEY,
    provider_id TEXT NOT NULL,
    credential_id INTEGER DEFAULT 0,
    status VARCHAR(16) NOT NULL DEFAULT 'queued',
    total INTEGER NOT NULL DEFAULT 0,
    done INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    added INTEGER NOT NULL DEFAULT 0,
    disabled INTEGER NOT NULL DEFAULT 0,
    updated INTEGER NOT NULL DEFAULT 0,
    error VARCHAR(512) DEFAULT '',
    created_by VARCHAR(64) DEFAULT '',
    created_at VARCHAR(64) NOT NULL,
    updated_at VARCHAR(64) NOT NULL,
    locked_until VARCHAR(64) DEFAULT ''
)
"""

PROBE_DDL = """
CREATE TABLE grape_t_sandbox_probe_jobs (
    id TEXT PRIMARY KEY,
    provider_id TEXT NOT NULL,
    template_db_id TEXT NOT NULL,
    template_ref VARCHAR(255) DEFAULT '',
    status VARCHAR(16) NOT NULL DEFAULT 'queued',
    result_json TEXT DEFAULT '',
    error VARCHAR(512) DEFAULT '',
    created_by VARCHAR(64) DEFAULT '',
    created_at VARCHAR(64) NOT NULL,
    updated_at VARCHAR(64) NOT NULL
)
"""

EVENTS_DDL = """
CREATE TABLE grape_t_sandbox_probe_job_events (
    id VARCHAR(64) PRIMARY KEY,
    job_id VARCHAR(64) NOT NULL,
    provider_id VARCHAR(191) NOT NULL,
    action VARCHAR(32) NOT NULL,
    worker VARCHAR(191) DEFAULT '',
    detail_json TEXT DEFAULT '',
    created_at VARCHAR(64) NOT NULL
)
"""

RATE_DDL = """
CREATE TABLE grape_t_sandbox_probe_claim_rate (
    credential_id INT PRIMARY KEY,
    last_claim_at VARCHAR(64) NOT NULL
)
"""

# 旧 provider_workers 没有能力三列，worker_core 必须补列。
PROVIDER_WORKERS_DDL = """
CREATE TABLE grape_t_sandbox_provider_workers (
    provider_id TEXT NOT NULL,
    credential_id INTEGER NOT NULL,
    role VARCHAR(16) NOT NULL DEFAULT 'member',
    created_by VARCHAR(64) DEFAULT '',
    created_at VARCHAR(64) NOT NULL,
    PRIMARY KEY (provider_id, credential_id),
    UNIQUE (credential_id)
)
"""

PID = "converge-prov"
NOW = "2026-12-23T00:00:00+00:00"


@pytest.fixture()
def legacy_db(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "legacy.db"))
    for ddl in (SCAN_DDL, PROBE_DDL, EVENTS_DDL, RATE_DDL, PROVIDER_WORKERS_DDL):
        conn.execute(ddl)
    conn.execute("INSERT INTO grape_t_sandbox_provider_workers "
                 "(provider_id, credential_id, role, created_by, created_at) "
                 "VALUES (?,?,?,?,?)", (PID, 7, "primary", "test", NOW))
    conn.executemany(
        "INSERT INTO grape_t_sandbox_scan_jobs "
        "(id, provider_id, status, total, done, failed, added, disabled, updated, "
        "error, created_by, created_at, updated_at, locked_until) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            ("scan-ok", PID, "succeeded", 7, 5, 0, 2, 1, 4, "", "admin", NOW, NOW, ""),
            ("scan-failed", PID, "failed", 3, 1, 2, 1, 0, 0, "boom", "admin", NOW, NOW, ""),
            ("scan-queued", PID, "queued", 0, 0, 0, 0, 0, 0, "", "admin", NOW, NOW, "lock"),
        ])
    conn.executemany(
        "INSERT INTO grape_t_sandbox_probe_jobs "
        "(id, provider_id, template_db_id, template_ref, status, result_json, error, "
        "created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            ("probe-ok", PID, "tpl-1", "ref-1", "succeeded",
             json.dumps({"engines": ["hermes"], "probe_status": "ok"}), "", "admin", NOW, NOW),
            ("probe-failed", PID, "tpl-2", "ref-2", "failed", "", "ledger missing",
             "admin", NOW, NOW),
        ])
    conn.executemany(
        "INSERT INTO grape_t_sandbox_probe_job_events "
        "(id, job_id, provider_id, action, worker, detail_json, created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        [
            ("ev-1", "probe-ok", PID, "claimed", "w1", json.dumps({"attempt": 1}), NOW),
            ("ev-2", "probe-ok", PID, "reported", "w1", json.dumps({"status": "succeeded"}), NOW),
            ("ev-3", "probe-failed", PID, "failed", "w1", "{}", NOW),
        ])
    conn.execute("INSERT INTO grape_t_sandbox_probe_claim_rate "
                 "(credential_id, last_claim_at) VALUES (?,?)", (7, NOW))
    conn.commit()
    try:
        yield conn
    finally:
        conn.close()


def _rows(conn, sql, params=()):
    return conn.execute(sql, params).fetchall()


def test_schema_adds_capability_columns_without_rate_state(legacy_db):
    from src.domains.mgmt.migrations.worker_core import ensure_worker_core_schema

    ensure_worker_core_schema(legacy_db)
    cols = {r[1] for r in _rows(legacy_db, "PRAGMA table_info(grape_t_sandbox_provider_workers)")}
    assert {"worker_version", "supported_job_types",
            "capabilities_updated_at"}.issubset(cols)
    assert not ({"last_claim_at", "claim_count"} & cols), \
        "限速必须是纯派生：不得在 provider_workers 写状态列"


def test_backfill_preserves_ids_status_counts_and_results(legacy_db):
    from src.domains.mgmt.migrations.worker_core import converge_worker_core

    report = converge_worker_core(legacy_db)
    assert report["jobs"][0]["copied"] == 3 and report["jobs"][1]["copied"] == 2
    assert report["events"]["copied"] == 3

    scan = _rows(legacy_db, "SELECT id, status, scan_total, scan_done, scan_failed, "
                            "scan_added, scan_disabled, scan_updated, locked_until, "
                            "source_table, legacy_id "
                            "FROM grape_t_sandbox_worker_jobs WHERE job_type='scan' "
                            "ORDER BY id")
    assert scan == [
        ("scan-failed", "failed", 3, 1, 2, 1, 0, 0, "",
         "grape_t_sandbox_scan_jobs", "scan-failed"),
        ("scan-ok", "succeeded", 7, 5, 0, 2, 1, 4, "",
         "grape_t_sandbox_scan_jobs", "scan-ok"),
        ("scan-queued", "queued", 0, 0, 0, 0, 0, 0, "lock",
         "grape_t_sandbox_scan_jobs", "scan-queued"),
    ]

    probe = _rows(legacy_db, "SELECT id, job_type, result_json, source_table "
                             "FROM grape_t_sandbox_worker_jobs "
                             "WHERE source_table='grape_t_sandbox_probe_jobs' ORDER BY id")
    assert [r[0] for r in probe] == ["probe-failed", "probe-ok"]
    assert json.loads(probe[1][2])["engines"] == ["hermes"]
    assert {r[1] for r in probe} == {"probe"}

    jobs = _rows(legacy_db, "SELECT id FROM grape_t_sandbox_worker_job_events ORDER BY id")
    assert jobs == [("ev-1",), ("ev-2",), ("ev-3",)]

    # 旧限速表数据不迁移（窗口极短），且不产生 provider_workers 限速列。
    assert _rows(legacy_db, "SELECT COUNT(*) FROM grape_t_sandbox_probe_claim_rate") == [(1,)]


def test_backfill_is_idempotent_and_legacy_unique_index_enforced(legacy_db):
    from src.domains.mgmt.migrations.worker_core import (
        converge_legacy_job_data, ensure_worker_core_schema,
    )

    ensure_worker_core_schema(legacy_db)
    converge_legacy_job_data(legacy_db)
    before = _rows(legacy_db, "SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs")[0][0]
    converge_legacy_job_data(legacy_db)
    assert _rows(legacy_db, "SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs")[0][0] == before
    assert _rows(legacy_db, "SELECT COUNT(*) FROM grape_t_sandbox_worker_job_events")[0][0] == 3

    with pytest.raises(sqlite3.IntegrityError):
        legacy_db.execute(
            "INSERT INTO grape_t_sandbox_worker_jobs "
            "(id, provider_id, status, created_at, updated_at, job_type, "
            "source_table, legacy_id) VALUES (?,?,?,?,?,?,?,?)",
            ("dupe", PID, "queued", NOW, NOW, "scan",
             "grape_t_sandbox_scan_jobs", "scan-ok"))


def test_drop_backs_up_and_writes_rollback_sql(legacy_db, tmp_path):
    from src.domains.mgmt.migrations import legacy_job_retirement as ret
    from src.domains.mgmt.migrations.worker_core import converge_worker_core

    converge_worker_core(legacy_db)
    backup_dir = tmp_path / "backup"
    report = ret.drop_legacy_job_tables(legacy_db, backup_dir=str(backup_dir))
    assert sorted(report["dropped"]) == sorted(ret.LEGACY_TABLES)
    assert report["tables"]["grape_t_sandbox_scan_jobs"] == 3
    for table in ret.LEGACY_TABLES:
        assert table in report["backups"]
        sql = pathlib.Path(report["backups"][table]["rollback_sql"]).read_text(encoding="utf-8")
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
        assert f"INSERT INTO {table}" in sql
        json_path = pathlib.Path(report["backups"][table]["json"])
        assert json.loads(json_path.read_text(encoding="utf-8"))["table"] == table

    names = {r[0] for r in _rows(
        legacy_db, "SELECT name FROM sqlite_master WHERE type='table'")}
    assert not (set(ret.LEGACY_TABLES) & names)
    assert "grape_t_sandbox_worker_jobs" in names
    assert "grape_t_sandbox_worker_job_events" in names
    ret.verify_legacy_job_tables_dropped(legacy_db)


def test_parity_mismatch_refuses_drop(legacy_db, tmp_path):
    from src.domains.mgmt.migrations import legacy_job_retirement as ret
    from src.domains.mgmt.migrations.worker_core import converge_worker_core

    converge_worker_core(legacy_db)
    legacy_db.execute("DELETE FROM grape_t_sandbox_worker_jobs "
                      "WHERE id='scan-ok' AND job_type='scan'")
    legacy_db.commit()
    with pytest.raises(RuntimeError):
        ret.drop_legacy_job_tables(legacy_db, backup_dir=str(tmp_path / "refused"))
    names = {r[0] for r in _rows(
        legacy_db, "SELECT name FROM sqlite_master WHERE type='table'")}
    assert set(ret.LEGACY_TABLES).issubset(names)


# ----------------------------------------------------------------------------
# 合并自 tests/mgmt/test_worker_job_perf_ops.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

ADMIN = {"id": 9, "username": "perf-admin", "token_type": "admin"}


KNOWN_BASELINE_COLLISIONS = {
    "202612210003": (
        "dev 基线存量：issue7401-fill-org-scene-template-nodes 与 "
        "issue7074-review-pass-record-column 各注册一次（2026-12-21 合并遗留）"
    ),
    "202612210004": (
        "dev 基线存量：issue7146-session-tmpdir-metrics-columns 与 "
        "issue6734-runtime-credential-max-concurrent 各注册一次（2026-12-21 合并遗留）"
    ),
}


BRANCH_MIGRATION_VERSIONS = [f"20261223000{i}" for i in range(4, 9)]


def _now(days_ago=0):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


def _mk_job(pid, status="succeeded", finished_days_ago=0, job_type="probe",
            tid="tpl-x"):
    from src.kernel.session_manager import db, db_lock
    jid = f"job-{uuid.uuid4().hex[:12]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_worker_jobs "
            "(id, provider_id, template_db_id, template_ref, status, created_by, "
            "created_at, updated_at, finished_at, job_type, payload_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (jid, pid, tid, "", status, "tester",
             _now(finished_days_ago + 1), _now(finished_days_ago),
             _now(finished_days_ago) if status != "queued" else "",
             job_type, json.dumps({})))
        db.commit()
    return jid


def _mk_cred(scope="global", platform="cubesandbox"):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials "
            "(token_hash, name, cred_type, platform, status, scope, owner_name, "
            "credential_uid, last_seen_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (f"sha-{uuid.uuid4().hex}", f"perf-{uuid.uuid4().hex[:8]}", "sandbox",
             platform, "active", scope, "owner-x", str(uuid.uuid4()), _now()))
        cid = int(c.lastrowid)
        db.commit()
    return cid


def _mk_provider(cid):
    from src.kernel.session_manager import db, db_lock
    pid = f"prv-{uuid.uuid4().hex[:12]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
            "max_sandboxes, runtime_credential_id, provider_uid, template_governance, "
            "created_at, updated_at, updated_by, validation_status, validation_error, "
            "validated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, "perf-provider", "cubesandbox", "https://cube.test", "enc:key",
             "{}", 1, 10, int(cid), str(uuid.uuid4()), "review",
             _now(), _now(), "tester", "", "", ""))
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_workers "
            "(provider_id, credential_id, role, created_by, created_at) VALUES (?,?,?,?,?)",
            (pid, int(cid), "primary", "tester", _now()))
        db.commit()
    return pid


def test_migration_registered_and_indexes_present():
    from src.api import db_setup
    from src.kernel.session_manager import db

    versions = [m.version for m in db_setup._MIGRATIONS]
    counts = Counter(versions)
    assert counts["202612230004"] == 1, "本分支迁移号必须唯一"

    # 「相对 dev 不新增撞号」口径：只豁免两组已知存量撞号，且每组不得超过 2 条。
    # 存量组再增一条 = 本分支又往老号段塞了迁移（新增撞号），必须红；后续把撞号
    # renumber 掉（降到 0/1 条）是合法收敛，不在这里拦。
    for version, reason in KNOWN_BASELINE_COLLISIONS.items():
        assert counts[version] <= 2, (
            f"{version} 撞号条数超过 dev 基线（{counts[version]} 条）：{reason}\n"
            "→ baseline 只豁免存量 2 条；新增的同号迁移必须改号。")
    unexpected = {v: c for v, c in counts.items()
                  if c > 1 and v not in KNOWN_BASELINE_COLLISIONS}
    assert not unexpected, f"新增迁移号撞号（不在 baseline 豁免内）：{unexpected}"

    # 本分支新增 5 条迁移号唯一，且不与 runtime 迁移 202612230003 冲突。
    for version in BRANCH_MIGRATION_VERSIONS:
        assert counts[version] == 1, f"本分支迁移号 {version} 必须唯一"
    assert counts["202612230003"] == 1, "runtime 迁移号 202612230003 不得被本分支占用"

    from src.domains.mgmt.migrations.worker_core import (
        INDEXES, MIGRATION, ensure_worker_core_schema, verify_worker_core_schema,
    )
    assert MIGRATION["version"] == "202612230004"
    ensure_worker_core_schema()
    ensure_worker_core_schema()  # 幂等重跑
    verify_worker_core_schema()
    for name, table, _ddl in INDEXES:
        rows = db.cursor().execute(f"PRAGMA index_list({table})").fetchall() or []
        assert name in {str(r[1]) for r in rows}, (name, table)


def test_purge_terminal_jobs_keeps_active_and_recent():
    from src.domains.mgmt.public import purge_terminal_sandbox_worker_jobs

    pid = "prv-perf-purge"
    old_ok = _mk_job(pid, "succeeded", 120)
    old_failed = _mk_job(pid, "failed", 150)
    old_queued = _mk_job(pid, "queued", 200)
    recent_ok = _mk_job(pid, "succeeded", 1)
    try:
        dry = purge_terminal_sandbox_worker_jobs(90, dry_run=True)
        assert dry["dry_run"] is True
        assert dry["would_delete"] == 2, dry
        assert dry["deleted"] == 0
        res = purge_terminal_sandbox_worker_jobs(90, dry_run=False)
        assert res["deleted"] == 2, res
        from src.kernel.session_manager import db
        left = {str(r[0]) for r in (db.cursor().execute(
            "SELECT id FROM grape_t_sandbox_worker_jobs WHERE provider_id=?",
            (pid,)).fetchall() or [])}
        assert old_queued in left and recent_ok in left
        assert old_ok not in left and old_failed not in left
    finally:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
            db.commit()


def test_purge_hooked_into_periodic_probe_cleanup_loop():
    from src.api import server_tasks
    src = inspect.getsource(server_tasks)
    assert "purge_terminal_sandbox_worker_jobs" in src
    assert "WORKER_JOB_RETENTION_DAYS" in src


def test_template_list_jobs_query_has_limit(monkeypatch):
    import contextlib
    from src.kernel import db_registry
    from src.domains.mgmt.admin.global_workers_routes import admin_list_templates

    sink = []
    real = db_registry.cursor_for

    class _C:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, params=None):
            sink.append(" ".join(str(sql).split()))
            return self._inner.execute(sql) if params is None else self._inner.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    @contextlib.contextmanager
    def counting(domain, write=False):
        with real(domain, write=write) as c:
            yield _C(c)

    monkeypatch.setattr(db_registry, "cursor_for", counting)

    # admin_list_templates 的 worker_jobs 附加信息走 session_manager.db（历史直连），
    # 不在 db_registry 上；同样包一层计数游标，否则断言看不到这条 SQL。
    from src.kernel import session_manager as sm

    class _Db:
        def __init__(self, inner):
            self._inner = inner

        def cursor(self):
            return _C(self._inner.cursor())

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(sm, "db", _Db(sm.db))
    cid = _mk_cred()
    pid = _mk_provider(cid)
    tid = f"tpl-{uuid.uuid4().hex[:10]}"
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_templates "
            "(id, provider_id, name, template_id, engines, probe_status, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (tid, pid, "perf-tpl", f"plat-{uuid.uuid4().hex[:6]}",
             json.dumps([{"engine": "claude"}]), "ok", _now(), _now()))
        for _ in range(3):
            _mk_job(pid, "succeeded", 0, tid=tid)
        db.commit()
    try:
        out = admin_list_templates(pid, admin=ADMIN)
        assert out["templates"], "模板列表不应为空"
        _job_sql = [s for s in sink
                   if "grape_t_sandbox_worker_jobs" in s
                   and s.upper().lstrip().startswith("SELECT")]
        assert _job_sql, "应当查询 worker_jobs"
        assert all("LIMIT" in s.upper() for s in _job_sql), _job_sql
        tpl = next(t for t in out["templates"] if t["id"] == tid)
        assert tpl.get("probe_job_status") == "succeeded"
    finally:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
            db.commit()

# ----------------------------------------------------------------------------
# 合并自 tests/mgmt/test_admin_global_workers_sql_budget.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

def _now_budget():
    return datetime.now(timezone.utc).isoformat()


def _mk_cred_budget(scope="global", platform="cubesandbox", status="active", owner="owner-x"):
    from src.kernel.session_manager import db, db_lock
    name = f"perf-{uuid.uuid4().hex[:10]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials "
            "(token_hash, name, cred_type, platform, status, scope, owner_name, "
            "credential_uid, last_seen_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (f"sha-{uuid.uuid4().hex}", name, "sandbox", platform, status, scope,
             owner, str(uuid.uuid4()), _now_budget()))
        cid = int(c.lastrowid)
        db.commit()
    return cid, name


def _mk_provider_budget(platform="cubesandbox", primary=0, name=""):
    from src.kernel.session_manager import db, db_lock
    pid = f"prv-{uuid.uuid4().hex[:12]}"
    now = _now_budget()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
            "max_sandboxes, runtime_credential_id, provider_uid, template_governance, "
            "created_at, updated_at, updated_by, validation_status, validation_error, "
            "validated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, name or f"perf-provider-{pid[-4:]}", platform,
             f"https://{platform}.test", "enc:key", "{}", 1, 10, int(primary or 0),
             str(uuid.uuid4()), "review", now, now, "tester", "", "", ""))
        db.commit()
    return pid


def _bind(pid, cid, role="member"):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_workers "
            "(provider_id, credential_id, role, created_by, created_at) VALUES (?,?,?,?,?)",
            (pid, int(cid), role, "tester", _now_budget()))
        db.commit()


def _mk_template(pid, engine="claude"):
    from src.kernel.session_manager import db, db_lock
    tid = f"tpl-{uuid.uuid4().hex[:12]}"
    now = _now_budget()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_templates "
            "(id, provider_id, name, template_id, engines, probe_status, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (tid, pid, f"tpl-{tid[-4:]}", f"plat-{uuid.uuid4().hex[:6]}",
             json.dumps([{"engine": engine}]), "ok", now, now))
        db.commit()
    return tid


def _mk_sandbox(pid, live=True, task_id=""):
    from src.kernel.session_manager import db, db_lock
    sid = f"sb-{uuid.uuid4().hex[:12]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_cloud_sandboxes "
            "(id, issue_id, repo_key, sandbox_id, provider, provider_id, state, "
            "last_refresh_at, task_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (sid, "", "", f"sbx-{sid[-6:]}", "cubesandbox", pid,
             "running" if live else "killed",
             _now_budget() if live else "2020-01-01T00:00:00+00:00", task_id, _now_budget()))
        db.commit()
    return sid


def _ensure_system_llm_table():
    """测试库可能没建系统 LLM 表：补齐并放一条 common 凭据。

    ``system_llm_configured_engine_types`` 是批量读；表不存在时列表会降级为
    逐 Provider 查询（那个失败路径不该混进 SQL 预算口径）。
    """
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "CREATE TABLE IF NOT EXISTS grape_t_system_llm_credentials ("
            "id TEXT PRIMARY KEY, engine_type VARCHAR(64) NOT NULL, provider TEXT DEFAULT '', "
            "api_key_enc TEXT DEFAULT '', base_url TEXT DEFAULT '', model TEXT DEFAULT '', "
            "enabled INTEGER DEFAULT 1, created_by TEXT DEFAULT '', updated_by TEXT DEFAULT '', "
            "created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '')")
        c.execute("INSERT OR IGNORE INTO grape_t_system_llm_credentials "
                  "(id, engine_type, enabled) VALUES ('perf-sys-common', 'common', 1)")
        db.commit()


def _cleanup(pids=(), cids=()):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        for pid in pids:
            c.execute("DELETE FROM grape_t_cloud_sandboxes WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        for cid in cids:
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE credential_id=?", (cid,))
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


class _CountingCursor:
    def __init__(self, inner, sink):
        self._inner = inner
        self._sink = sink

    def execute(self, sql, params=None):
        # 参数一并记录：可见性断言要能证明「不可见 Provider 没进任何 SQL 参数」。
        self._sink.append(" ".join(str(sql).split()) + " || " + repr(params))
        if params is None:
            return self._inner.execute(sql)
        return self._inner.execute(sql, params)

    def executemany(self, sql, seq):
        self._sink.append(" ".join(str(sql).split()))
        return self._inner.executemany(sql, seq)

    def __getattr__(self, name):
        return getattr(self._inner, name)


@contextlib.contextmanager
def _sql_counter(monkeypatch):
    """统计经过 db_registry 的 SQL 条数（单库/测试拓扑下所有域读都走它）。"""
    from src.kernel import db_registry

    sink: list[str] = []
    real_cursor_for = db_registry.cursor_for
    real_read_cursor_for = db_registry.read_cursor_for
    real_cursor = db_registry.cursor

    @contextlib.contextmanager
    def counting_cursor_for(domain, write=False):
        with real_cursor_for(domain, write=write) as c:
            yield _CountingCursor(c, sink)

    @contextlib.contextmanager
    def counting_read_cursor_for(domain):
        # 单库拓扑下 read_cursor_for 内部回落 cursor_for；不临时还原会重复计数
        # （同一条查询被内外两层包装各记一次）。
        patched = db_registry.cursor_for
        db_registry.cursor_for = real_cursor_for
        try:
            with real_read_cursor_for(domain) as c:
                yield _CountingCursor(c, sink)
        finally:
            db_registry.cursor_for = patched

    @contextlib.contextmanager
    def counting_cursor(domain, write=False):
        with real_cursor(domain, write=write) as c:
            yield _CountingCursor(c, sink)

    monkeypatch.setattr(db_registry, "cursor_for", counting_cursor_for)
    monkeypatch.setattr(db_registry, "read_cursor_for", counting_read_cursor_for)
    monkeypatch.setattr(db_registry, "cursor", counting_cursor)
    yield sink


def test_sql_budget_and_bulk_parity(monkeypatch):
    global_cids, user_cids, pids = [], [], []
    _ensure_system_llm_table()
    try:
        g1, _ = _mk_cred_budget(scope="global")
        g2, _ = _mk_cred_budget(scope="global")
        u1, _ = _mk_cred_budget(scope="user", owner="user-a")
        global_cids = [g1, g2, u1]
        p_global = _mk_provider_budget(primary=g1)
        p_global2 = _mk_provider_budget(primary=g2)
        p_user = _mk_provider_budget(primary=u1)
        pids = [p_global, p_global2, p_user]
        # credential_id 在 provider_workers 上唯一（一个凭据只绑一个 Provider）。
        g3, _ = _mk_cred_budget(scope="global")
        global_cids.append(g3)
        _bind(p_global, g1, "primary")
        _bind(p_global, g3, "member")
        _bind(p_global2, g2, "primary")
        _bind(p_user, u1, "primary")
        for pid in pids:
            _mk_template(pid)
        _mk_sandbox(p_global, live=True)
        _mk_sandbox(p_global2, live=True)
        _mk_sandbox(p_global2, live=False)

        # ── 批量原语 vs 旧逐项实现 ──────────────────────────────────────
        from src.kernel.db_registry import cursor_for
        from src.domains.mgmt import provider_credential_ref as repo
        from src.domains.contracts.runtime_credentials_contract import (
            credential_scope_owner, credential_scope_owners,
        )
        from src.domains.contracts.sandbox_provider_contract import (
            cloud_sandboxes_capacity_count, cloud_sandboxes_capacity_counts,
        )
        with cursor_for("mgmt") as c:
            bulk = repo.provider_worker_rows_bulk(c, pids)
            singles = {pid: repo.provider_worker_rows(c, pid) for pid in pids}
        assert bulk == singles, (bulk, singles)

        owners = credential_scope_owners(global_cids)
        for cid in global_cids:
            assert owners[cid] == credential_scope_owner(cid)

        caps = cloud_sandboxes_capacity_counts(pids)
        for pid in pids:
            assert caps[pid] == cloud_sandboxes_capacity_count([pid]), pid
        assert caps[p_global2] == 1  # killed 行不计活

        # ── SQL 条数 ≤ 15 ───────────────────────────────────────────────
        from src.domains.mgmt.admin.global_workers_routes import admin_list_sandbox_inventory
        with _sql_counter(monkeypatch) as sink:
            data = admin_list_sandbox_inventory(admin=ADMIN)
        print(f"SQL_COUNT={len(sink)}")
        assert len(sink) <= 15, f"SQL count={len(sink)}: {sink}"
        ids = {p["provider_id"] for p in data["providers"]}
        assert p_global in ids and p_global2 in ids
        # 可见性前置：user-scope Provider 不在管理面，也不该进入容量批量参数
        assert p_user not in ids
        # 可见性判定本身必须一次读全（scope/绑定），所以不可见 Provider 的 id 会
        # 出现在前置批量查询里；要保证的是它不触发任何**运行时**读（容量/模板/
        # 执行器/能力证据/系统 LLM）。
        _runtime_sql = [s for s in sink
                        if any(t in s for t in (
                            "grape_t_cloud_sandboxes", "agent_runtimes",
                            "grape_t_sandbox_templates", "grape_t_sandbox_worker_jobs",
                            "grape_t_system_llm_credentials"))]
        # 口径按本文档字符串：不可见 Provider 自己的 id / 凭据 id 不得出现在任何
        # 运行时读里（可见 Provider 的容量/模板/作业批量读本来就会命中这些表，故
        # 不能断言「一条运行时 SQL 都没有」——「零运行时读」的极端形态由
        # test_visibility_filter_runs_before_capacity 覆盖）。
        _leaks = [s for s in _runtime_sql
                  if p_user in s or (f"({u1}" in s) or (f", {u1}" in s)
                  or (f", {u1})" in s) or (f" {u1}," in s)]
        assert not _leaks, _leaks
        # 容量/凭据仍按 visible Provider 生效
        row = next(p for p in data["providers"] if p["provider_id"] == p_global2)
        assert row["active_sandboxes"] == 1
        assert {w["credential_id"] for w in row["workers"]} == {g2}
        assert all("active_sandboxes" in p for p in data["providers"])
        assert all(w["credential_id"] > 0 for w in data["workers"])
    finally:
        _cleanup(pids=pids, cids=global_cids)


def test_visibility_filter_runs_before_capacity(monkeypatch):
    """不可见 Provider 不产生容量/执行器读：只给它建 user-scope 凭据。"""
    pids, cids = [], []
    try:
        u1, _ = _mk_cred_budget(scope="user", owner="user-b")
        cids = [u1]
        p_user = _mk_provider_budget(primary=u1)
        pids = [p_user]
        _bind(p_user, u1, "primary")
        from src.domains.mgmt.admin.global_workers_routes import admin_list_sandbox_inventory
        with _sql_counter(monkeypatch) as sink:
            data = admin_list_sandbox_inventory(admin=ADMIN)
        assert p_user not in {p["provider_id"] for p in data["providers"]}
        # 过滤前置后：容量批量不再以该 Provider 为参数（没有可见 Provider 时更不该扫）
        assert not any("grape_t_cloud_sandboxes" in s for s in sink)
        assert not any("agent_runtimes" in s for s in sink)
    finally:
        _cleanup(pids=pids, cids=cids)
