import os
import shutil
import sqlite3
import subprocess
import sys
import threading

import pytest

from src.domains.runtime import lock_store
from src.domains.runtime.engine import dependency_check as dc

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import install_worker_harness as harness


def _readonly_probe():
    return {
        "code": "lock_store_readonly",
        "writable": False,
        "readonly": True,
        "lock_store_path": "/var/lib/grape/data/sessions.db",
        "backend": "sqlite",
        "readonly_reason": "path_not_writable",
        "exception_type": "OperationalError",
        "repair_action": "chmod u+rw /var/lib/grape/data/sessions.db",
        "degraded": True,
        "fallback_path": "/tmp/grape-branch-guard/locks-0.db",
    }


def _writable_probe():
    return {
        "code": "",
        "writable": True,
        "readonly": False,
        "lock_store_path": "/var/lib/grape/data/sessions.db",
        "backend": "sqlite",
        "readonly_reason": "",
        "exception_type": "",
        "repair_action": "",
        "degraded": False,
        "fallback_path": "",
    }


def test_probe_lock_store_health_returns_structured_readonly_diagnostic():
    res = dc.probe_lock_store_health(probe_fn=_readonly_probe)

    assert res["ok"] is False
    assert res["status"] == "readonly"
    diag = res["diagnostic"]
    assert diag["code"] == "lock_store_readonly"
    assert diag["lock_store_path"] == "/var/lib/grape/data/sessions.db"
    assert diag["readonly_reason"] == "path_not_writable"
    assert diag["repair_action"] == "chmod u+rw /var/lib/grape/data/sessions.db"
    msg = dc.format_lock_store_diagnostic(diag)
    assert "lock_store_path=" in msg
    assert "readonly_reason=path_not_writable" in msg
    assert "repair=chmod u+rw" in msg


def test_probe_lock_store_health_writable_ok():
    res = dc.probe_lock_store_health(probe_fn=_writable_probe)
    assert res["ok"] is True
    assert res["status"] == "writable"
    assert res["diagnostic"] is None


def test_validate_task_dependencies_blocks_readonly_lock_store_with_diagnostics(
        monkeypatch):
    real_probe = dc.probe_lock_store_health
    monkeypatch.setattr(dc, "probe_lock_store_health",
                        lambda *a, **k: real_probe(probe_fn=_readonly_probe))
    monkeypatch.setattr(
        "src.kernel.token_service.resolve_repo_config_level",
        lambda rk: type("L", (), {"level": "repo"})())
    task = {
        "id": "t_8129",
        "agent_type": "coding",
        "prompt": "do work",
        "skill": "coding-cli-1",
        "repo_key": "gitcode:org/test",
        "issue_id": "#8129",
        "issue_session_id": "s1",
        "cwd": "/ws/gitcode/org/test/issues/8129/coding",
    }
    with pytest.raises(dc.DependencyError) as ei:
        dc.validate_task_dependencies(task, "opencode-test")
    text = str(ei.value)
    assert "lock_store_readonly" in text
    assert "lock_store_path=/var/lib/grape/data/sessions.db" in text
    assert "readonly_reason=path_not_writable" in text
    assert "repair=chmod u+rw" in text


def test_ensure_lock_store_health_reports_repair_readonly_and_logs(monkeypatch):
    diag = lock_store.diagnostics(
        reason="attempt to write a readonly database",
        exception_type="OperationalError",
        path="/var/lib/grape/data/sessions.db")
    diag["ok"] = False
    diag["skipped"] = False
    monkeypatch.setattr(lock_store, "ensure_main_tables", lambda: diag)
    logs = []

    res = dc.ensure_lock_store_health(
        log_sink=logs.append, attempt_repair=True, probe_fn=_writable_probe)

    assert res["ok"] is False
    assert res["status"] == "readonly"
    assert logs and "lock_store_readonly" in logs[0]
    assert "lock_store_path=/var/lib/grape/data/sessions.db" in logs[0]
    assert diag["repair_action"] in logs[0]


def test_install_worker_lock_store_check_logs_diagnostic_and_guidance(tmp_path):
    install_dir = tmp_path / "grape"
    venv = install_dir / ".venv"
    (venv / "bin").mkdir(parents=True)
    fake_python = venv / "bin" / "python"
    fake_python.write_text(
        "#!/bin/sh\ncat >/dev/null\nprintf '%s\\n' \"$FAKE_LS_OUT\"\n",
        encoding="utf-8")
    fake_python.chmod(0o755)
    fn = harness.extract_function("_lock_store_check")
    body = f"""
log() {{ echo "$*"; }}
read_env_flag() {{ echo ""; }}
INSTALL_DIR={str(install_dir)!r}
VENV={str(venv)!r}
ENV_FILE={str(tmp_path / 'runtime.env')!r}
{fn}
_lock_store_check
"""
    env = dict(os.environ)
    env["FAKE_LS_OUT"] = (
        "health=warn status=readonly lock_store_readonly: "
        "lock_store_path=/var/lib/grape/data/sessions.db "
        "backend=sqlite readonly_reason=path_not_writable "
        "exception_type=OperationalError repair=chmod u+rw")
    r = subprocess.run(["bash", "-c", body], capture_output=True, text=True,
                       env=env, timeout=30)
    assert r.returncode == 0, r.stderr
    assert "lock_store_readonly" in r.stdout
    assert "lock_store_path=/var/lib/grape/data/sessions.db" in r.stdout
    assert "readonly_reason=path_not_writable" in r.stdout
    assert "re-run install-worker.sh" in r.stdout

    env["FAKE_LS_OUT"] = (
        "health=warn status=unknown lock_store_probe_failed: "
        "lock_store_path=- backend=- readonly_reason=- "
        "exception_type=OperationalError repair=reinstall")
    r_unknown = subprocess.run(["bash", "-c", body], capture_output=True, text=True,
                               env=env, timeout=30)
    assert r_unknown.returncode == 0, r_unknown.stderr
    assert "status=unknown" in r_unknown.stdout
    assert "Warning: lock store health check did not report writable" in r_unknown.stdout
    assert "re-run install-worker.sh" in r_unknown.stdout

    env["FAKE_LS_OUT"] = "health=ok status=writable path=/var/lib/grape/data/sessions.db backend=sqlite"
    r2 = subprocess.run(["bash", "-c", body], capture_output=True, text=True,
                        env=env, timeout=30)
    assert r2.returncode == 0, r2.stderr
    assert "Lock store health: status=writable" in r2.stdout


def test_probe_writable_uses_configured_ttl_and_no_hardcoded_literal(monkeypatch):
    from src.kernel import lock as lock_mod

    monkeypatch.setattr(lock_store, "_bind_probe_ports", lambda: None)
    acquires = []
    releases = []
    monkeypatch.setattr(
        lock_mod, "acquire_lock",
        lambda key, **kw: acquires.append((key, kw)) or True)
    monkeypatch.setattr(
        lock_mod, "release_lock",
        lambda key, **kw: releases.append((key, kw)) or None)
    monkeypatch.setenv("GRAPE_LOCK_PROBE_TTL_SECONDS", "7")

    result = lock_store.probe_writable()

    assert result["writable"] is True and result["readonly"] is False
    assert acquires[0][1].get("ttl") == 7
    assert releases[0][1].get("holder")

    monkeypatch.delenv("GRAPE_LOCK_PROBE_TTL_SECONDS", raising=False)
    acquires.clear()
    result2 = lock_store.probe_writable()
    assert result2["writable"] is True
    assert "ttl" not in acquires[0][1]

    for invalid in ("0", "-5", "not-a-number"):
        monkeypatch.setenv("GRAPE_LOCK_PROBE_TTL_SECONDS", invalid)
        acquires.clear()
        result3 = lock_store.probe_writable()
        assert result3["writable"] is True
        assert "ttl" not in acquires[0][1]


def test_probe_writable_port_binding_failure_returns_structured_dependency_diag(
        monkeypatch):
    from src.kernel.ports._base import PortNotBound

    monkeypatch.setattr(
        lock_store, "_bind_probe_ports",
        lambda: PortNotBound("pipeline"))
    probe = lock_store.probe_writable()

    assert probe["writable"] is False
    assert probe["readonly"] is False
    assert probe["code"] == lock_store.LOCK_STORE_DEPENDENCY_CODE
    assert probe["exception_type"] == "PortNotBound"
    assert probe["repair_action"]

    health = dc.probe_lock_store_health()
    assert health["ok"] is False
    assert health["status"] == "unknown"
    diag = health["diagnostic"]
    assert diag["code"] == lock_store.LOCK_STORE_DEPENDENCY_CODE
    assert "PortNotBound" in diag["exception_type"]
    assert diag["repair_action"]


def test_probe_exception_never_reports_ok_true():
    def _boom():
        raise RuntimeError("port pipeline is not bound")

    health = dc.probe_lock_store_health(probe_fn=_boom)
    assert health["ok"] is False
    assert health["status"] == "unknown"
    assert health["diagnostic"]["code"] == dc.LOCK_STORE_PROBE_FAILED_CODE

    health2 = dc.probe_lock_store_health(probe_fn=lambda: {
        "writable": False, "readonly": False, "error": "boom",
        "lock_store_path": "/x/sessions.db", "backend": "sqlite"})
    assert health2["ok"] is False
    assert health2["status"] == "unknown"
    assert health2["lock_store_path"] == "/x/sessions.db"
    assert health2["diagnostic"]["code"] == dc.LOCK_STORE_PROBE_FAILED_CODE


def test_distributed_locks_store_readonly_consumes_single_probe(monkeypatch):
    from src.domains.runtime.engine import branch_guard_deps as deps

    calls = []

    def _probe(debug=None):
        calls.append(debug)
        return {"readonly": True}

    monkeypatch.setattr(lock_store, "probe_writable", _probe)
    assert deps.distributed_locks_store_readonly(
        lambda e: False, lambda: False, debug=print) is True
    assert calls == [print]

    monkeypatch.setattr(lock_store, "probe_writable",
                        lambda debug=None: {"readonly": False})
    assert deps.distributed_locks_store_readonly(
        lambda e: False, lambda: False) is False


def _make_e2e_db(store_dir):
    from src.domains.runtime.schema_ddl import (
        BRANCH_GUARD_STATE_DDL, DISTRIBUTED_LOCKS_DDL)
    store_dir.mkdir(parents=True, exist_ok=True)
    db_path = store_dir / "sessions.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(DISTRIBUTED_LOCKS_DDL)
    conn.execute(BRANCH_GUARD_STATE_DDL)
    conn.commit()
    conn.close()
    env_file = store_dir / "runtime.env"
    env_file.write_text(f"DEVOPS_DB_PATH={db_path}\n", encoding="utf-8")
    return db_path, env_file


def _e2e_env(tmp_path, db_path):
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    for key in ("DEVOPS_DB_BACKEND", "GRAPE_SKIP_DB_INIT",
                "GRAPE_LOCK_PROBE_TTL_SECONDS"):
        env.pop(key, None)
    tmpdir = tmp_path / "e2e-tmp"
    tmpdir.mkdir(exist_ok=True)
    env["TMPDIR"] = str(tmpdir)
    env["DEVOPS_DB_PATH"] = str(db_path)
    env["GRAPE_BRANCH_GUARD_LOCK_DB"] = str(tmp_path / "fallback-locks.db")
    return env


def _chmod_tree(path, readonly):
    for root, dirs, files in os.walk(path):
        os.chmod(root, 0o555 if readonly else 0o755)
        for name in dirs:
            os.chmod(os.path.join(root, name), 0o555 if readonly else 0o755)
        for name in files:
            os.chmod(os.path.join(root, name), 0o444 if readonly else 0o644)
    os.chmod(path, 0o555 if readonly else 0o755)


def _unshare_ro_available(ro_dir):
    if os.geteuid() != 0:
        return False
    if not shutil.which("unshare"):
        return False
    probe = subprocess.run(
        ["unshare", "-m", "sh", "-c",
         'mount --bind "$0" "$0" && mount -o remount,bind,ro "$0"',
         str(ro_dir)],
        capture_output=True, text=True, timeout=30)
    return probe.returncode == 0


def _run_with_readonly_store(argv, *, cwd, env, ro_dir):
    if _unshare_ro_available(ro_dir):
        wrapped = ["unshare", "-m", "sh", "-c",
                   'mount --bind "$0" "$0" && mount -o remount,bind,ro "$0" && exec "$@"',
                   str(ro_dir), *argv]
        return subprocess.run(wrapped, cwd=cwd, env=env, capture_output=True,
                              text=True, timeout=240)
    if os.geteuid() == 0:
        pytest.skip("read-only store isolation requires CAP_SYS_ADMIN or non-root user")
    _chmod_tree(ro_dir, True)
    try:
        return subprocess.run(argv, cwd=cwd, env=env, capture_output=True,
                              text=True, timeout=240)
    finally:
        _chmod_tree(ro_dir, False)


def _venv_root():
    return os.path.dirname(os.path.dirname(sys.executable))


def _install_check_body(install_dir, venv, env_file):
    read_fn = harness.extract_function("read_env_flag")
    lock_fn = harness.extract_function("_lock_store_check")
    return f"""
log() {{ echo "$*"; }}
{read_fn}
INSTALL_DIR={str(install_dir)!r}
VENV={str(venv)!r}
ENV_FILE={str(env_file)!r}
{lock_fn}
_lock_store_check
"""


def test_e2e_install_worker_check_readonly_lock_store_warns_and_guides(
        tmp_path):
    ro_dir = tmp_path / "ro-store"
    db_path, env_file = _make_e2e_db(ro_dir)
    env = _e2e_env(tmp_path, db_path)
    body = _install_check_body(ROOT, _venv_root(), env_file)

    r = _run_with_readonly_store(
        ["bash", "-c", body], cwd=ROOT, env=env, ro_dir=ro_dir)

    assert r.returncode == 0, r.stderr
    assert "health=" in r.stdout or "Warning:" in r.stdout
    assert "did not report writable" in r.stdout
    assert "lock_store_readonly" in r.stdout
    assert f"lock_store_path={db_path}" in r.stdout
    assert "readonly_reason=" in r.stdout
    assert "repair=" in r.stdout
    assert "re-run install-worker.sh" in r.stdout


def test_e2e_self_check_warns_on_readonly_lock_store(tmp_path):
    ro_dir = tmp_path / "ro-store"
    db_path, _env_file = _make_e2e_db(ro_dir)
    env = _e2e_env(tmp_path, db_path)

    r = _run_with_readonly_store(
        [sys.executable, "-m", "src.domains.runtime.engine.agent", "--self-check"],
        cwd=ROOT, env=env, ro_dir=ro_dir)

    assert r.returncode == 0, r.stderr
    assert "self-check WARNING lock-store status=readonly" in r.stderr
    assert "self-check WARNING lock-store recovery:" in r.stderr
    assert "lock_store_readonly" in r.stderr
    assert f"lock_store_path={db_path}" in r.stderr
    assert "lock_store=readonly" in r.stdout
    assert "self-check ok" not in r.stdout


def test_e2e_self_check_warns_on_unknown_lock_store_status(tmp_path):
    blocker = tmp_path / "blocker-file"
    blocker.write_text("not a dir", encoding="utf-8")
    env = _e2e_env(tmp_path, blocker / "sessions.db")
    env["GRAPE_SKIP_DB_INIT"] = "1"

    r = subprocess.run(
        [sys.executable, "-m", "src.domains.runtime.engine.agent", "--self-check"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=240)

    assert r.returncode == 0, r.stderr
    assert "self-check WARNING lock-store status=unknown" in r.stderr
    assert "self-check WARNING lock-store recovery:" in r.stderr
    assert "lock_store=unknown" in r.stdout
    assert "self-check ok" not in r.stdout


def test_e2e_install_worker_check_unknown_status_is_warning(tmp_path):
    blocker = tmp_path / "blocker-file"
    blocker.write_text("not a dir", encoding="utf-8")
    env_file = tmp_path / "runtime.env"
    env_file.write_text(
        f"DEVOPS_DB_PATH={blocker / 'sessions.db'}\n", encoding="utf-8")
    env = _e2e_env(tmp_path, blocker / "sessions.db")
    body = _install_check_body(ROOT, _venv_root(), env_file)

    r = subprocess.run(["bash", "-c", body], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=240)

    assert r.returncode == 0, r.stderr
    assert "did not report writable" in r.stdout
    assert "status=unknown" in r.stdout
    assert ("dependency-unavailable" in r.stdout
            or "lock_store_probe_failed" in r.stdout)
    assert "re-run install-worker.sh" in r.stdout


def test_e2e_validate_task_dependencies_blocks_readonly_lock_store(tmp_path):
    ro_dir = tmp_path / "ro-store"
    db_path, _env_file = _make_e2e_db(ro_dir)
    env = _e2e_env(tmp_path, db_path)
    code = """
import sys
from src.domains.runtime.engine import dependency_check as dc
task = {
    "id": "t_e2e_8129",
    "agent_type": "coding",
    "prompt": "do work",
    "skill": "coding-cli-1",
    "repo_key": "gitcode:org/test",
    "issue_id": "#8129",
    "issue_session_id": "s1",
    "cwd": "/tmp/e2e-ws",
}
try:
    dc.validate_task_dependencies(task, "opencode-test")
    print("RESULT=NO_ERROR")
except dc.DependencyError as e:
    print("RESULT=BLOCKED " + " | ".join(e.missing))
"""
    r = _run_with_readonly_store(
        [sys.executable, "-c", code], cwd=ROOT, env=env, ro_dir=ro_dir)

    assert r.returncode == 0, r.stderr
    assert "RESULT=BLOCKED" in r.stdout
    out = r.stdout
    assert "lock_store_readonly" in out
    assert f"lock_store_path={db_path}" in out
    assert "readonly_reason=" in out
    assert "repair=" in out


def _run_overlapping_probes(monkeypatch, *, initial_reason):
    from src.kernel import lock as lock_mod

    real_state = lock_store.degraded_state
    real_reset = lock_store.reset_degraded_state
    real_mark = lock_store.mark_degraded
    real_reset()
    if initial_reason:
        real_mark(initial_reason, "SeedError")

    main_thread = threading.current_thread()
    b_thread = {}
    b_snapshot = threading.Event()
    release_b = threading.Event()
    b_prior = {}

    def _state():
        snap = real_state()
        if (threading.current_thread() is b_thread.get("t")
                and "state" not in b_prior):
            b_prior["state"] = snap
            b_snapshot.set()
        return snap

    def _reset():
        if threading.current_thread() is b_thread.get("t"):
            b_snapshot.wait(2)
            release_b.wait(0.3)
        real_reset()

    def _mark(reason="", exception_type=""):
        real_mark(reason, exception_type)
        current = threading.current_thread()
        if current is not main_thread and current is not b_thread.get("t"):
            release_b.set()

    def _acquire(key, **kw):
        if threading.current_thread() is b_thread.get("t"):
            raise RuntimeError("probe backend unavailable")
        raise sqlite3.OperationalError("attempt to write a readonly database")

    monkeypatch.setattr(lock_store, "_bind_probe_ports", lambda: None)
    monkeypatch.setattr(lock_store, "main_store_path",
                        lambda: "/var/lib/grape/data/sessions.db")
    monkeypatch.setattr(lock_store, "backend_name", lambda: "sqlite")
    monkeypatch.setattr(lock_store, "degraded_state", _state)
    monkeypatch.setattr(lock_store, "reset_degraded_state", _reset)
    monkeypatch.setattr(lock_store, "mark_degraded", _mark)
    monkeypatch.setattr(lock_mod, "acquire_lock", _acquire)
    monkeypatch.setattr(lock_mod, "release_lock", lambda key, **kw: None)

    results = {}

    def _run(name):
        try:
            results[name] = lock_store.probe_writable()
        except BaseException as exc:
            results[name] = {"error": repr(exc)}

    t_b = threading.Thread(target=_run, args=("b",), daemon=True)
    b_thread["t"] = t_b
    t_b.start()
    assert b_snapshot.wait(2)
    t_a = threading.Thread(target=_run, args=("a",), daemon=True)
    t_a.start()
    t_a.join(10)
    t_b.join(10)
    assert not t_a.is_alive() and not t_b.is_alive()
    final = real_state()
    real_reset()
    return results["a"], results["b"], dict(b_prior.get("state", {})), final


def test_probe_writable_concurrent_stale_prior_does_not_clear_readonly_fact(
        monkeypatch):
    a_res, b_res, b_prior, final = _run_overlapping_probes(
        monkeypatch, initial_reason="")

    assert b_prior.get("degraded") is False
    assert a_res["readonly"] is True and a_res["degraded"] is True
    assert b_res["writable"] is False and b_res["readonly"] is False
    assert final["degraded"] is True
    assert final["reason"] == "attempt to write a readonly database"


def test_probe_writable_concurrent_stale_prior_restore_preserves_newer_reason(
        monkeypatch):
    a_res, b_res, b_prior, final = _run_overlapping_probes(
        monkeypatch, initial_reason="old-reason")

    assert b_prior.get("degraded") is True
    assert b_prior.get("reason") == "old-reason"
    assert a_res["readonly"] is True
    assert final["degraded"] is True
    assert final["reason"] == "attempt to write a readonly database"
