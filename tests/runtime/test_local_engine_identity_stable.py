import uuid

from src.domains.runtime import public as rt_public
from src.kernel.host_identity import engine_host
from src.kernel.session_manager import db, db_lock

NAME = "pytest-engine-identity"


def _agents():
    return [{"name": NAME, "display_name": NAME, "binary": NAME, "installed": 1,
             "healthy": 1, "version": "9.9.9", "cli_path": "/usr/bin/" + NAME}]


def _cleanup():
    with db_lock:
        c = db.cursor()
        for stmt in (
            "DELETE FROM engine_capabilities WHERE runtime_id IN "
            "(SELECT id FROM agent_runtimes WHERE name=?)",
            "DELETE FROM runtime_health_scores WHERE runtime_id IN "
            "(SELECT id FROM agent_runtimes WHERE name=?)",
            "DELETE FROM agent_runtimes WHERE name=?",
        ):
            try:
                c.execute(stmt, (NAME,))
            except Exception:
                pass
        db.commit()


def _rows():
    with db_lock:
        return db.cursor().execute(
            "SELECT id, host_name FROM agent_runtimes WHERE name=? ORDER BY id",
            (NAME,)).fetchall()


def _register(host, ts):
    rt_public.upsert_local_runtimes(_agents(), "global", "", host, ts)


def test_engine_host_prefers_explicit_env(monkeypatch):
    monkeypatch.setenv("GRAPE_HOSTNAME", "inst-abc12345")
    assert engine_host() == "inst-abc12345"


def test_engine_host_falls_back_to_system_hostname(monkeypatch):
    monkeypatch.delenv("GRAPE_HOSTNAME", raising=False)
    monkeypatch.setattr("socket.gethostname", lambda: "volatile-container-id")
    assert engine_host() == "volatile-container-id"


def test_stable_identity_reuses_one_row(monkeypatch):
    _cleanup()
    try:
        monkeypatch.setenv("GRAPE_HOSTNAME", "inst-" + uuid.uuid4().hex[:8])
        host = engine_host()
        _register(host, "2026-11-24T00:00:00+00:00")
        _register(host, "2026-11-24T00:10:00+00:00")
        rows = _rows()
        assert len(rows) == 1, f"同一稳定身份两次注册应复用一行，实际 {len(rows)} 行：{rows}"
        assert rows[0][1] == host
    finally:
        _cleanup()


def test_volatile_hostname_creates_a_second_row():
    _cleanup()
    try:
        _register("4c9002afdeaf", "2026-11-24T00:00:00+00:00")
        _register("820a896692cb", "2026-11-24T00:10:00+00:00")
        rows = _rows()
        assert len(rows) == 2, f"两个不同 hostname 应产生两行，实际 {len(rows)} 行：{rows}"
    finally:
        _cleanup()
