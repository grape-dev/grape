"""Issue #7984: branch guard dependency probe hardening regressions."""
import sqlite3
import subprocess
import threading

from src.domains.runtime.engine import branch_guard as bg
from src.domains.runtime.engine import branch_guard_deps as deps


def test_lock_probes_use_unique_key_and_holder(monkeypatch):
    from src.kernel import lock as lock_mod
    acquires = []
    releases = []

    def _acquire(key, holder="", **kwargs):
        acquires.append((key, holder, kwargs))
        return True

    def _release(key, holder=""):
        releases.append((key, holder))

    monkeypatch.setattr(lock_mod, "acquire_lock", _acquire)
    monkeypatch.setattr(lock_mod, "release_lock", _release)
    monkeypatch.delenv("GRAPE_LOCK_PROBE_TTL_SECONDS", raising=False)

    assert bg._distributed_locks_queryable() is True
    assert bg._distributed_locks_queryable() is True
    assert bg._distributed_locks_store_readonly() is False
    assert len({a[0] for a in acquires}) == 3
    assert len({a[1] for a in acquires}) == 3
    assert [(a[0], a[1]) for a in acquires] == releases
    assert all("ttl" not in a[2] for a in acquires)


def test_readonly_probe_preserves_release_failure_attribution(monkeypatch):
    from src.kernel import lock as lock_mod
    debug = []

    def _raise_release(key, holder=""):
        raise sqlite3.OperationalError("attempt to write a readonly database")

    monkeypatch.setattr(lock_mod, "acquire_lock", lambda key, holder="", **kw: True)
    monkeypatch.setattr(lock_mod, "release_lock", _raise_release)
    monkeypatch.setattr(bg, "_safe_debug", debug.append)

    assert bg._distributed_locks_store_readonly() is True
    assert any("release failed" in m and "OperationalError" in m for m in debug)


def test_table_missing_probe_distinguishes_query_failure(monkeypatch):
    from src.kernel import session_manager as sm
    debug = []

    class _Cursor:
        def __init__(self, exc):
            self._exc = exc

        def execute(self, *a, **k):
            raise self._exc

    class _DB:
        def __init__(self, exc):
            self._exc = exc

        def cursor(self):
            return _Cursor(self._exc)

    monkeypatch.setattr(bg, "_safe_debug", debug.append)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=False)

    monkeypatch.setattr(sm, "db", _DB(RuntimeError("connection timeout")), raising=False)
    assert bg._distributed_locks_table_missing() is False
    assert any("non-schema" in m and "RuntimeError" in m for m in debug)

    monkeypatch.setattr(
        sm, "db",
        _DB(sqlite3.OperationalError("no such table: distributed_locks")),
        raising=False)
    assert bg._distributed_locks_table_missing() is True


def test_interpreter_probe_duration_placeholder_and_failure_log(
        tmp_path, monkeypatch):
    debug = []
    py = tmp_path / "python3"
    py.write_text("#!/bin/sh\necho Python 3.12.0\n", encoding="utf-8")
    py.chmod(0o755)
    monkeypatch.delenv(deps.INTERPRETER_PROBE_TIMEOUT_ENV, raising=False)
    assert deps.interpreter_probe_timeout() is None
    monkeypatch.setenv(deps.INTERPRETER_PROBE_TIMEOUT_ENV, "2.5")
    assert deps.interpreter_probe_timeout() == 2.5
    monkeypatch.delenv(deps.INTERPRETER_PROBE_TIMEOUT_ENV, raising=False)

    def _boom(*a, **k):
        assert "timeout" not in k
        raise subprocess.TimeoutExpired(cmd=a[0], timeout=1)

    monkeypatch.setattr(deps.subprocess, "run", _boom)
    monkeypatch.setattr(bg, "_safe_debug", debug.append)
    assert bg._interpreter_usable(str(py)) is False
    assert any(str(py) in m and "TimeoutExpired" in m for m in debug)
