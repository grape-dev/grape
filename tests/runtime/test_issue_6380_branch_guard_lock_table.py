import contextlib
import sqlite3


class _LogRecorder:
    def __init__(self):
        self.errors = []
        self.warnings = []
        self.infos = []

    def error(self, msg, *a, **k):
        self.errors.append(msg % a if a else msg)

    def warning(self, msg, *a, **k):
        self.warnings.append(msg % a if a else msg)

    def info(self, msg, *a, **k):
        self.infos.append(msg % a if a else msg)

    def debug(self, *a, **k):
        pass


def _db_pair_sqlite(path):
    @contextlib.contextmanager
    def _lock():
        yield

    conn = sqlite3.connect(str(path))

    class _DB:
        def cursor(self):
            return conn.cursor()

        def commit(self):
            conn.commit()

    return lambda domain: (_DB(), _lock()), conn


def test_migration_creates_table_idempotently(tmp_path, monkeypatch):
    from src.domains.runtime import schema_probe
    from src.domains.runtime.migrations import ensure_distributed_locks_table as mig

    pair, conn = _db_pair_sqlite(tmp_path / "runtime.sqlite")
    monkeypatch.setattr("src.kernel.owner_db.db_pair", pair)

    mig._ensure_distributed_locks_table()
    assert schema_probe.relation_kind(conn.cursor(), "distributed_locks") == "table"

    mig._ensure_distributed_locks_table()
    mig._verify_distributed_locks_table()
    assert schema_probe.relation_kind(conn.cursor(), "distributed_locks") == "table"



def test_startup_selfcheck_logs_error_and_reports_missing(monkeypatch):
    import src.api.db_setup as ds

    rec = _LogRecorder()
    monkeypatch.setattr(ds, "log", rec, raising=False)

    missing = ds._check_distributed_locks(present=lambda: False)
    assert missing == ["distributed_locks"]
    assert rec.errors, "缺表必须在启动日志产生 ERROR"
    assert "init_database" in rec.errors[0]

    assert ds._check_distributed_locks(present=lambda: True) == []
    assert ds._check_distributed_locks(present=lambda: None) == [], (
        "探测不可用按未知处理，不误报缺失")



def test_distributed_locks_present_tri_state(tmp_path, monkeypatch):
    from src.domains.runtime import schema_probe

    pair, conn = _db_pair_sqlite(tmp_path / "runtime.sqlite")
    monkeypatch.setattr("src.kernel.owner_db.db_pair", pair)
    assert schema_probe.distributed_locks_present() is False

    conn.execute("CREATE TABLE distributed_locks (key TEXT PRIMARY KEY)")
    conn.commit()
    assert schema_probe.distributed_locks_present() is True

    def _boom(domain):
        raise RuntimeError("runtime domain not routable")

    monkeypatch.setattr("src.kernel.owner_db.db_pair", _boom)
    assert schema_probe.distributed_locks_present() is None, (
        "探测不可用返回 None（未知），不得误报缺失")



_LOOPBACK = {"X-Forwarded-For": "127.0.0.1"}


def _readiness_client(monkeypatch, probe):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.api import server_common as sc
    from src.domains.runtime import schema_probe

    monkeypatch.setattr(schema_probe, "distributed_locks_present", probe)
    monkeypatch.setattr("src.domains.runtime.public.health_task_rows_total",
                        lambda: 0)
    monkeypatch.setattr(sc, "_observability_readiness_fields",
                        lambda app, checks, status: (status, {}))
    monkeypatch.setattr(sc, "_gsb_selftest_strict_ready", lambda: False)
    monkeypatch.setattr(sc, "_gsb_selftest_failing", lambda: [])

    class _Lock:
        def __enter__(self):
            return None

        def __exit__(self, *a):
            return False

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    monkeypatch.setattr("src.kernel.session_manager.db", conn)
    monkeypatch.setattr("src.kernel.session_manager.db_lock", _Lock())

    app = FastAPI()
    sc.attach_health(app, service_name="test", readiness=True)
    return TestClient(app)


def test_readiness_reports_ok_when_probe_true(monkeypatch):
    client = _readiness_client(monkeypatch, lambda: True)
    body = client.get("/readyz", headers=_LOOPBACK).json()
    assert body["checks"]["distributed_locks"] == "ok"


def test_readiness_reports_missing_and_degrades_when_probe_false(monkeypatch):
    client = _readiness_client(monkeypatch, lambda: False)
    resp = client.get("/readyz", headers=_LOOPBACK)
    body = resp.json()
    assert body["checks"]["distributed_locks"] == "missing: distributed_locks"
    assert body["status"] == "degraded", "缺表不得 503，只降级暴露漂移"
    assert resp.status_code == 200


def test_readiness_reports_unknown_when_probe_none_or_raises(monkeypatch):
    client = _readiness_client(monkeypatch, lambda: None)
    assert client.get("/readyz", headers=_LOOPBACK).json()[
        "checks"]["distributed_locks"] == "unknown"

    def _boom():
        raise RuntimeError("probe blew up")

    client = _readiness_client(monkeypatch, _boom)
    body = client.get("/readyz", headers=_LOOPBACK).json()
    assert body["checks"]["distributed_locks"].startswith("unknown: ")