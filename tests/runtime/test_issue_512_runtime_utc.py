from datetime import datetime, timezone, timedelta
from unittest.mock import patch

import pytest

from src.domains.mgmt.user import db as udb


def _align_user_db():
    import importlib
    from src.kernel.session_manager import db as _sm_db, db_lock as _sm_lock
    mod = importlib.import_module("src.domains.mgmt.user.db")
    mod.db = _sm_db
    mod.db_lock = _sm_lock


@pytest.fixture(autouse=True)
def _db_aligned():
    _align_user_db()
    from src.kernel.session_manager import db, db_lock
    from src.api.db_setup import _ensure_column
    with db_lock:
        c = db.cursor()
        _ensure_column(c, "agent_runtimes", "org_id", "INTEGER DEFAULT 0")
        _ensure_column(c, "runtime_credentials", "org_id", "INTEGER DEFAULT 0")
        db.commit()
    udb.init_user_repos_table()
    yield


def _clean():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 't512_%'")
        db.commit()


def _naive_cst_now():
    return (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")


def _is_utc_iso(v):
    if not v:
        return False
    try:
        dt = datetime.fromisoformat(v)
        return dt.tzinfo is not None and dt.utcoffset() is not None and dt.utcoffset().total_seconds() == 0
    except Exception:
        return False


@pytest.mark.atomic
class TestSaveAgentRuntimesUtcCaliber:

    def test_insert_path_writes_utc_iso(self):
        from src.kernel.session_manager import db, db_lock
        import src.domains.mgmt.user.db as _u
        assert _u.db is db, "src.domains.mgmt.user.db.db 应与 src.kernel.session_manager.db 为同一连接"
        try:
            _cols = [r[1] for r in db.execute("PRAGMA table_info(agent_runtimes)").fetchall()]
        except Exception:
            _cols = []
        assert "org_id" in _cols, f"agent_runtimes 应含 org_id 列: {_cols}"
        _clean()
        try:
            udb.save_agent_runtimes([
                {"name": "t512_utc_ins", "display_name": "T512 Ins", "installed": True,
                 "cli_path": "/usr/bin/opencode", "version": "1.0", "healthy": True},
            ])
            with db_lock:
                row = db.cursor().execute(
                    "SELECT last_seen_at, updated_at FROM agent_runtimes WHERE name='t512_utc_ins'"
                ).fetchone()
            assert row, "INSERT 应创建本机直连行"
            for v in row:
                assert _is_utc_iso(v), f"INSERT 路径时间应为 UTC ISO 带 +00:00: {v!r}"
        finally:
            _clean()

    def test_update_path_writes_utc_iso(self):
        from src.kernel.session_manager import db, db_lock
        _clean()
        try:
            udb.save_agent_runtimes([
                {"name": "t512_utc_upd", "installed": True, "version": "v1", "healthy": True},
            ])
            udb.save_agent_runtimes([
                {"name": "t512_utc_upd", "installed": True, "version": "v2", "healthy": True},
            ])
            with db_lock:
                row = db.cursor().execute(
                    "SELECT last_seen_at, updated_at FROM agent_runtimes WHERE name='t512_utc_upd'"
                ).fetchone()
            assert row, "UPDATE 应命中已有行"
            for v in row:
                assert _is_utc_iso(v), f"UPDATE 路径时间应为 UTC ISO 带 +00:00: {v!r}"
        finally:
            _clean()


@pytest.mark.atomic
class TestMigrateAgentRuntimesUtcCaliber:

    def _seed(self):
        from src.kernel.session_manager import db, db_lock
        _clean()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO agent_runtimes (name, display_name, credential_id, status, healthy, installed, "
                "scope, owner_id, last_seen_at, updated_at) VALUES (?,?,0,'online',1,1,'global','',?,?)",
                ("t512_future", "T512 Future", _naive_cst_now(), _naive_cst_now()))
            c.execute(
                "INSERT INTO agent_runtimes (name, display_name, credential_id, status, healthy, installed, "
                "scope, owner_id, last_seen_at, updated_at) VALUES (?,?,0,'offline',0,0,'global','','2026-01-01 10:00:00','2026-01-01 10:00:00')",
                ("t512_old", "T512 Old"))
            c.execute(
                "INSERT INTO agent_runtimes (name, display_name, credential_id, status, healthy, installed, "
                "scope, owner_id, last_seen_at, updated_at) VALUES (?,?,0,'online',1,1,'global','','2026-10-28T07:00:00+00:00','2026-10-28T07:00:00+00:00')",
                ("t512_ok", "T512 OK"))
            db.commit()

    def test_online_runtime_last_seen_not_in_future(self):
        from src.kernel.session_manager import db, db_lock
        self._seed()
        try:
            with patch("src.kernel.time_utils._db_backend", return_value="mysql"):
                udb.migrate_agent_runtimes_utc_caliber(throttle_seconds=0)
                with db_lock:
                    rows = db.cursor().execute(
                        "SELECT last_seen_at, updated_at FROM agent_runtimes WHERE name='t512_future'"
                    ).fetchone()
            assert rows, "迁移后超前行应仍存在"
            now = datetime.now(timezone.utc)
            for v in rows:
                assert _is_utc_iso(v), f"迁移后应为 UTC ISO 带 +00:00: {v!r}"
                parsed = datetime.fromisoformat(v)
                assert parsed <= now + timedelta(seconds=60), \
                    f"last_seen_at 超前当前 UTC: {v} > {now.isoformat()}"
        finally:
            _clean()

    def test_migration_only_fixes_future_rows_and_idempotent(self):
        from src.kernel.session_manager import db, db_lock
        self._seed()
        try:
            with patch("src.kernel.time_utils._db_backend", return_value="mysql"):
                n1 = udb.migrate_agent_runtimes_utc_caliber(throttle_seconds=0)
                assert n1 == 1, f"仅超前行应被迁移，实际 {n1}"
                with db_lock:
                    c = db.cursor()
                    fut = c.execute("SELECT last_seen_at, updated_at FROM agent_runtimes WHERE name='t512_future'").fetchone()
                    old = c.execute("SELECT last_seen_at, updated_at FROM agent_runtimes WHERE name='t512_old'").fetchone()
                    ok = c.execute("SELECT last_seen_at, updated_at FROM agent_runtimes WHERE name='t512_ok'").fetchone()
                assert old == ("2026-01-01 10:00:00", "2026-01-01 10:00:00"), old
                assert ok == ("2026-10-28T07:00:00+00:00", "2026-10-28T07:00:00+00:00"), ok
                n2 = udb.migrate_agent_runtimes_utc_caliber(throttle_seconds=0)
                with db_lock:
                    fut2 = db.cursor().execute(
                        "SELECT last_seen_at, updated_at FROM agent_runtimes WHERE name='t512_future'").fetchone()
                assert n2 == 0, f"重复执行应无改动，实际 {n2}"
                assert fut2 == fut, f"幂等被破坏: {fut} -> {fut2}"
        finally:
            _clean()

    def test_sqlite_backend_noop(self):
        self._seed()
        n = udb.migrate_agent_runtimes_utc_caliber(throttle_seconds=0)
        assert n == 0, f"SQLite 后端不应迁移任何行，实际 {n}"
        _clean()

    def test_in_process_throttle_skips_rescan(self):
        from src.kernel.session_manager import db, db_lock
        self._seed()
        with patch("src.kernel.time_utils._db_backend", return_value="mysql"):
            udb._agent_runtimes_migrate_last_mono = 0.0
            try:
                n1 = udb.migrate_agent_runtimes_utc_caliber()
                assert n1 == 1, f"首次应执行扫描，实际 {n1}"
                with db_lock:
                    db.cursor().execute(
                        "UPDATE agent_runtimes SET last_seen_at=?, updated_at=? WHERE name='t512_future'",
                        (_naive_cst_now(), _naive_cst_now()))
                    db.commit()
                n2 = udb.migrate_agent_runtimes_utc_caliber()
                assert n2 == 0, "节流窗口内应直接跳过"
                with db_lock:
                    row = db.cursor().execute(
                        "SELECT last_seen_at FROM agent_runtimes WHERE name='t512_future'").fetchone()
                assert row and not _is_utc_iso(row[0]), "节流跳过时不应发生迁移改写"
            finally:
                udb._agent_runtimes_migrate_last_mono = 0.0
                _clean()


@pytest.mark.atomic
class TestAgentRuntimesReadOutletNormalized:

    def test_outlet_normalizes_mysql_naive_value(self):
        from src.kernel.session_manager import db, db_lock
        _clean()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO agent_runtimes (name, display_name, credential_id, status, healthy, installed, "
                "scope, owner_id, last_seen_at, updated_at) VALUES (?,?,0,'online',1,1,'global','',?,?)",
                ("t512_read", "T512 Read", _naive_cst_now(), _naive_cst_now()))
            db.commit()
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        now = datetime.now(timezone.utc)
        try:
            with patch("src.kernel.time_utils._db_backend", return_value="mysql"):
                d = get_agent_runtimes(user={"id": 1, "username": "u512", "auth_type": "jwt", "org_id": 0})
            rt = next((r for r in d["runtimes"] if r["name"] == "t512_read"), None)
            assert rt, f"本机引擎应可见: {[r['name'] for r in d['runtimes']]}"
            for key in ("last_seen_at", "updated_at"):
                v = rt.get(key)
                assert v is not None and v != "", f"{key} 不应为空"
                assert _is_utc_iso(v), f"{key} 应归一为 UTC ISO 带 +00:00: {v!r}"
                parsed = datetime.fromisoformat(v)
                assert parsed <= now + timedelta(seconds=60), f"{key} 超前当前 UTC: {v}"
        finally:
            _clean()
