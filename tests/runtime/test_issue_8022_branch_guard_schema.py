"""Issue #8022：分支守卫运行库缺表 fail-open → 统一 ensure/verify 与结构化阻断。"""
import io
import logging
import os
import sqlite3
import sys
import threading

import pytest

from src.domains.runtime import distributed_locks_schema as dls
from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "gitcode:owner/repo"
BRANCH = "feat/issue-8022"
TABLES = ("distributed_locks", "branch_guard_state")


def _db():
    return sqlite3.connect(":memory:")


def _table_present(conn, table):
    return bool(conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table,)).fetchone())


def _ref_line():
    return f"refs/heads/{BRANCH} local-sha refs/heads/{BRANCH} old-sha\n"


def _audits(monkeypatch):
    from src.domains.mgmt import public as mgmt_public
    out = []
    monkeypatch.setattr(mgmt_public, "log_audit",
                        lambda event_type, **kw: out.append((event_type, kw.get("detail"))))
    return out


def _use_process_db(monkeypatch, conn):
    from src.kernel import session_manager as sm
    monkeypatch.setattr(sm, "db", conn, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=False)


class _MissingTableDB:
    def __init__(self, missing):
        self._missing = missing
        self._inner = _db()
        self._inner.execute(
            "CREATE TABLE IF NOT EXISTS distributed_locks ("
            "lock_key VARCHAR(128) NOT NULL, holder VARCHAR(128) NOT NULL, "
            "locked_at BIGINT NOT NULL DEFAULT 0, expires_at BIGINT NOT NULL DEFAULT 0, "
            "update_at BIGINT NOT NULL DEFAULT 0, created_at BIGINT NOT NULL DEFAULT 0, "
            "PRIMARY KEY (lock_key))")
        self._inner.execute(
            "CREATE TABLE IF NOT EXISTS branch_guard_state ("
            "repo_key VARCHAR(255) NOT NULL DEFAULT '', head_branch VARCHAR(255) NOT NULL DEFAULT '', "
            "expected_remote_sha VARCHAR(64) NOT NULL DEFAULT '', pr_number INTEGER NOT NULL DEFAULT 0, "
            "base_branch VARCHAR(255) NOT NULL DEFAULT '', updated_at VARCHAR(40) NOT NULL DEFAULT '', "
            "pending_expected_sha VARCHAR(64) NOT NULL DEFAULT '', pending_prev_sha VARCHAR(64) NOT NULL DEFAULT '', "
            "PRIMARY KEY (repo_key, head_branch))")
        self._inner.commit()

    def _maybe_raise(self, sql):
        low = str(sql).lower()
        if "select" not in low and "insert" not in low and "update" not in low:
            return
        for name in self._missing:
            if name.lower() in low:
                raise sqlite3.OperationalError(f"no such table: {name}")

    def cursor(self):
        return _MissingCursor(self)

    def execute(self, sql, params=()):
        self._maybe_raise(sql)
        return self._inner.execute(sql, params)

    def commit(self):
        self._inner.commit()


class _MissingCursor:
    def __init__(self, owner):
        self._owner = owner

    def execute(self, sql, params=()):
        self._owner._maybe_raise(sql)
        return self._owner._inner.cursor().execute(sql, params)

    def fetchone(self):
        return None


class _FreeLock:
    _holder = "free-holder"

    def acquire_lock(self, *a, **k):
        return True

    def renew_lock(self, *a, **k):
        return False

    def release_lock(self, *a, **k):
        return None


def _missing_lock(missing):
    class _Lock:
        _holder = "missing-holder"

        def acquire_lock(self, *a, **k):
            raise sqlite3.OperationalError(f"no such table: {missing}")

        def renew_lock(self, *a, **k):
            return False

        def release_lock(self, *a, **k):
            return None

    return _Lock()


def test_ensure_creates_both_tables_with_columns():
    conn = _db()
    assert dls.ensure_distributed_locks(conn) == dls.CREATED
    for table in TABLES:
        assert _table_present(conn, table)
    assert set(dls.verify_distributed_locks(conn)) == set(dls.COLUMNS)
    assert dls.verify_branch_guard_tables(conn)[
        "branch_guard_state"] == list(dls.BRANCH_GUARD_COLUMNS)
    assert dls.ensure_distributed_locks(conn) == dls.PRESENT


def test_ensure_rejects_old_table_shape_for_branch_guard_state():
    conn = _db()
    conn.execute("CREATE TABLE branch_guard_state (repo_key VARCHAR(255))")
    conn.commit()
    with pytest.raises(RuntimeError, match="branch_guard_state"):
        dls.ensure_distributed_locks(conn)
    with pytest.raises(RuntimeError, match="post_check 未收敛"):
        dls.verify_branch_guard_tables(conn)


def test_skip_db_init_and_ownership_skip_both_tables(monkeypatch):
    monkeypatch.setenv("GRAPE_SKIP_DB_INIT", "1")
    conn = _db()
    assert dls.ensure_distributed_locks(conn) == dls.SKIPPED
    assert all(not _table_present(conn, t) for t in TABLES)

    monkeypatch.delenv("GRAPE_SKIP_DB_INIT", raising=False)
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "mysql")
    monkeypatch.setenv("DEVOPS_DB_NAME", "grape_stage_mgmt")
    conn2 = _db()
    assert dls.ensure_distributed_locks(conn2) == dls.SKIPPED
    assert all(not _table_present(conn2, t) for t in TABLES)
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "sqlite")


def test_startup_selfcheck_creates_both_and_skips_cleanly(monkeypatch, caplog):
    conn = _db()
    with caplog.at_level(logging.INFO):
        assert dls.startup_selfcheck(conn) == dls.CREATED
    assert all(_table_present(conn, t) for t in TABLES)
    assert any("distributed_locks / branch_guard_state created" in r.message
               for r in caplog.records)

    monkeypatch.setenv("GRAPE_SKIP_DB_INIT", "1")
    skipped = _db()
    assert dls.startup_selfcheck(skipped) == dls.SKIPPED
    assert all(not _table_present(skipped, t) for t in TABLES)


def test_startup_selfcheck_failure_raises_with_recovery_hint(monkeypatch):
    def _boom(conn=None):
        raise sqlite3.OperationalError("no such table: branch_guard_state")

    monkeypatch.setattr(dls, "ensure_distributed_locks", _boom)
    with pytest.raises(RuntimeError) as ei:
        dls.startup_selfcheck(_db())
    msg = str(ei.value)
    assert "schema-missing" in msg
    assert "branch_guard_state" in msg
    assert "distributed_locks_schema --ensure" in msg
    assert "202612190004" in msg or "202612240004" in msg


def test_cli_ensure_and_verify_paths(monkeypatch, capsys):
    conn = _db()
    monkeypatch.setattr(dls, "_skip_db_init", lambda: False)
    assert dls.main(["--ensure"], conn=conn) == 0
    out = capsys.readouterr().out
    assert "schema-ok" in out and "branch_guard_state" in out
    assert all(_table_present(conn, t) for t in TABLES)

    empty = _db()
    assert dls.main(["--verify"], conn=empty) == 1
    err = capsys.readouterr().err
    assert "schema-missing" in err and "distributed_locks_schema --ensure" in err

    monkeypatch.setenv("GRAPE_SKIP_DB_INIT", "1")
    monkeypatch.setattr(dls, "_skip_db_init", lambda: True)
    assert dls.main(["--ensure"], conn=empty) == 0
    assert "schema-skipped" in capsys.readouterr().out
    assert all(not _table_present(empty, t) for t in TABLES)


def test_unified_ensure_supports_branch_guard_lease_and_state(monkeypatch):
    from src.api import contracts_wiring
    from src.kernel import session_manager as sm
    contracts_wiring.ensure_bound()
    conn = _db()
    _use_process_db(monkeypatch, conn)
    monkeypatch.setattr(sm, "_schema_bootstrapped", False)
    assert dls.ensure_distributed_locks(conn) == dls.CREATED

    first = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="t-y")
    assert first["ok"] is True
    second = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="t-n")
    assert second["ok"] is False and second["reason"] == "branch_locked"
    bg.release_branch_lease(REPO_KEY, BRANCH, task_id="t-y")


@pytest.mark.parametrize("missing", ["distributed_locks", "branch_guard_state"])
def test_hook_missing_table_reports_structured_marker_and_hint(
        monkeypatch, capsys, caplog, missing, tmp_path):
    from src.domains.runtime import lock_store
    monkeypatch.setenv(lock_store.LOCK_STORE_PATH_ENV, str(tmp_path / "fb.db"))
    lock_store.reset_degraded_state()
    _use_process_db(monkeypatch, _MissingTableDB([missing]))
    lock = (_missing_lock(missing) if missing == "distributed_locks"
            else _FreeLock())
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: lock)
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape", lambda *a, **k: {"state": ""})
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))
    audits = _audits(monkeypatch)

    with caplog.at_level(logging.WARNING):
        assert bg.hook_main([REPO_KEY]) == 1

    err = capsys.readouterr().err
    assert "BLOCKED" in err
    assert "reason_code=schema-missing" in err
    assert f"tables={missing}" in err
    assert "exception_type=" in err
    assert "OperationalError" in err or "BranchGuardStateError" in err
    assert "distributed_locks_schema --ensure" in err
    assert "202612190004" in err and "202612240004" in err
    assert "fail-open" not in err
    logged = " ".join(r.message for r in caplog.records)
    assert '"reason_code": "schema-missing"' in logged
    assert f'"{missing}"' in logged
    event, detail = audits[-1]
    assert event == bg.BRANCH_GUARD_FAIL_OPEN_AUDIT_EVENT
    assert detail["fail_open"] is False
    assert detail["allow_result"] == "blocked"
    assert detail["missing_tables"] == [missing]
    lock_store.reset_degraded_state()


def test_acquire_schema_missing_returns_tables_and_recovery_hint(monkeypatch, tmp_path):
    from src.domains.runtime import lock_store
    monkeypatch.setenv(lock_store.LOCK_STORE_PATH_ENV, str(tmp_path / "fb.db"))
    lock_store.reset_degraded_state()
    _use_process_db(monkeypatch, _MissingTableDB(["branch_guard_state"]))
    audits = _audits(monkeypatch)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH, task_id="t1")

    assert lease["ok"] is False
    assert lease["reason_code"] == "schema-missing"
    assert lease["missing_tables"] == ["branch_guard_state"]
    assert "distributed_locks_schema --ensure" in lease["message"]
    event, detail = audits[-1]
    assert detail["reason_code"] == "schema-missing"
    assert detail["missing_tables"] == ["branch_guard_state"]
    lock_store.reset_degraded_state()


def test_preflight_state_unavailable_includes_table_and_hint(monkeypatch):
    monkeypatch.setattr(bg, "resolve_remote_head", lambda *a, **k: "remote-sha")
    monkeypatch.setattr(bg, "fetch_pr_state", lambda *a, **k: {"state": ""})

    def _boom(*a, **k):
        raise bg.BranchGuardStateError(
            "schema-missing", "no such table: branch_guard_state", "OperationalError")

    monkeypatch.setattr(bg, "load_lease_state", _boom)
    pre = bg.preflight_push(REPO_KEY, BRANCH, token="t")
    assert pre["allowed"] is False
    assert pre["reason_code"] == "schema-missing"
    assert pre["missing_tables"] == ["branch_guard_state"]
    assert pre["exception_type"] == "OperationalError"
    assert "distributed_locks_schema --ensure" in pre["message"]


def test_hook_template_version_bumped_for_schema_hint():
    assert bg.HOOK_TEMPLATE_VERSION == "2028-16"
    assert "distributed_locks_schema --ensure" in bg.HOOK_REPAIR_HINT


def test_install_worker_db_schema_check_blocks_and_skips(tmp_path):
    root = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
    sys.path.insert(0, os.path.join(root, "tests"))
    import install_worker_harness as harness

    install_dir = tmp_path / "inst"
    venv_bin = install_dir / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    fake_py = venv_bin / "python"
    calls = tmp_path / "py-calls.log"
    log_calls = tmp_path / "log.log"
    fake_py.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "called:$*" >> "{calls}"\n'
        'if [ "${FAKE_DB_RC:-0}" != "0" ]; then echo "no such table: distributed_locks"; exit "${FAKE_DB_RC}"; fi\n'
        'echo "schema-ok tables=distributed_locks,branch_guard_state state=created"\n',
        encoding="utf-8")
    fake_py.chmod(0o755)
    env_file = tmp_path / "runtime.env"
    env_file.write_text("RUNTIME_TOKEN=x\n", encoding="utf-8")

    def _run(body, extra_env=None):
        text = harness.build_harness(
            body, install_dir=str(install_dir),
            venv=str(install_dir / ".venv"),
            extra_functions=("_schema_flag_truthy", "_db_schema_check"))
        env = {}
        env.update(extra_env or {})
        return harness.run(text, env=env)

    def _body():
        return (f'ENV_FILE={str(env_file)!r}; CALLS={str(log_calls)!r}\n'
                'rc=0; _db_schema_check || rc=$?; echo "RC=$rc"\n')

    ok = _run(_body())
    assert ok.returncode == 0, ok.stderr
    assert "RC=0" in ok.stdout
    assert "called:-m src.domains.runtime.distributed_locks_schema --ensure" in calls.read_text()
    assert "Database schema self-check passed" in log_calls.read_text()

    calls.unlink()
    log_calls.unlink()
    bad = _run(_body(), extra_env={"FAKE_DB_RC": "1"})
    assert bad.returncode == 0, bad.stderr
    assert "RC=1" in bad.stdout
    bad_log = log_calls.read_text()
    assert "Database schema self-check failed" in bad_log
    assert "distributed_locks_schema --ensure" in bad_log

    calls.unlink()
    log_calls.unlink()
    skipped_env = _run(_body(), extra_env={"GRAPE_SKIP_DB_INIT": "1"})
    assert "RC=0" in skipped_env.stdout
    assert not calls.exists()
    assert "skipped" in log_calls.read_text()

    env_file.write_text("GRAPE_SKIP_DB_INIT=1\n", encoding="utf-8")
    log_calls.unlink()
    skipped_file = _run(_body())
    assert "RC=0" in skipped_file.stdout
    assert "skipped" in log_calls.read_text()
    assert not calls.exists()

    text = harness.script_text()
    check_call = text.index("_db_schema_check || fail")
    registry_guard_call = text.index("\nregistry_guard\n")
    assert check_call < registry_guard_call