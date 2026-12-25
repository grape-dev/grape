import os
import sys
import time

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine.local_probe import probe_local_engines, LOCAL_PROBE_TIMEOUT


def test_probe_normal_cli_healthy():
    eng = {"name": "testcli", "cli_path": sys.executable, "installed": True}
    out = probe_local_engines([eng])[0]
    assert out["healthy"] is True
    assert out["version"]


def test_probe_missing_cli_unhealthy():
    out = probe_local_engines([{"name": "x", "cli_path": "", "installed": False}])[0]
    assert out["healthy"] is False


def test_probe_nonzero_exit_unhealthy():
    out = probe_local_engines([{"name": "x", "cli_path": sys.executable, "installed": True,
                                "probe_args": ["-c", "import sys; sys.exit(3)"]}])[0]
    assert out["healthy"] is False


def test_probe_hung_cli_timeout():
    eng = {"name": "hung", "cli_path": sys.executable, "installed": True,
           "probe_args": ["-c", "import time; time.sleep(60)"]}
    t0 = time.time()
    out = probe_local_engines([eng])[0]
    elapsed = time.time() - t0
    assert out["healthy"] is False
    assert elapsed < LOCAL_PROBE_TIMEOUT + 3


def test_probe_acp_shallow_uses_acp_timeout(tmp_path):
    from src.domains.runtime.engine.acp_bootstrap import ACP_CHECK_TIMEOUT
    import subprocess as _sp
    fake = tmp_path / "acp-fake"
    fake.write_text("#!/usr/bin/env bash\nsleep 120\n")
    fake.chmod(0o755)
    eng = {"name": "acp-hung", "cli_path": str(fake), "installed": True,
           "probe_args": ["acp", "--check"]}
    t0 = time.time()
    out = probe_local_engines([eng])[0]
    elapsed = time.time() - t0
    assert out["healthy"] is False
    assert out["probe_error"] == f"probe timeout ({ACP_CHECK_TIMEOUT}s)"
    assert elapsed >= 5.5
    assert elapsed < ACP_CHECK_TIMEOUT + 10


def test_probe_total_budget_follows_acp_scope(monkeypatch):
    from src.domains.runtime.engine.local_probe import (
        _local_probe_total_budget, _local_probe_acp_timeout, MODEL_CALL_TIMEOUT)
    from src.domains.runtime.engine import local_probe as _lp
    assert _local_probe_total_budget() == round(
        _local_probe_acp_timeout() * 2 + MODEL_CALL_TIMEOUT + 5, 1)
    assert _local_probe_total_budget() >= 45
    monkeypatch.setattr(_lp, "LOCAL_PROBE_MAX_TOTAL", 0.05)
    assert _local_probe_total_budget() == 0.05



def test_probe_multiple_completes():
    engs = [
        {"name": f"c{i}", "cli_path": sys.executable, "installed": True} for i in range(4)
    ]
    out = probe_local_engines(engs)
    assert len(out) == 4
    assert all(o["healthy"] for o in out)


def test_probe_save_writes_healthy_to_db():
    from src.domains.mgmt.user import db as user_db
    from src.kernel.session_manager import db, db_lock
    name = "probe-test-local"
    with db_lock:
        db.cursor().execute("DELETE FROM agent_runtimes WHERE name=?", (name,))
        db.commit()
    out = probe_local_engines([{"name": name, "cli_path": sys.executable, "installed": True,
                                "display_name": "ProbeTest"}])
    user_db.save_agent_runtimes(out)
    with db_lock:
        row = db.cursor().execute("SELECT healthy, version FROM agent_runtimes WHERE name=?", (name,)).fetchone()
    assert row and row[0] == 1 and row[1]
    with db_lock:
        db.cursor().execute("DELETE FROM agent_runtimes WHERE name=?", (name,))
        db.commit()
