import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest

from src.kernel.session_manager import db, db_lock


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _insert_credential(name: str = ""):
    name = name or f"cred-700-{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status, last_seen_at) "
            "VALUES (?, ?, ?, 'global', '', 'active', ?)",
            (f"hash_{name}", name, f"dev-{name}", _now_iso()))
        cid = c.lastrowid
        db.commit()
    return cid


def _insert_runtime(cid: int, name: str = "", healthy: int = 1,
                    probe_status: str = "ok", probe_fail_count: int = 0,
                    probe_last: str = ""):
    name = name or f"engine-700-{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, status, healthy, installed, scope, last_seen_at, "
            "probe_fail_count, probe_status, probe_last) "
            "VALUES (?, ?, 'online', ?, 1, 'global', ?, ?, ?, ?)",
            (cid, name, healthy, _now_iso(), probe_fail_count, probe_status, probe_last))
        rid = c.lastrowid
        db.commit()
    return rid, name


def _cleanup(cid: int):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (cid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def _runtime_state(name: str, cid: int):
    with db_lock:
        row = db.cursor().execute(
            "SELECT healthy, probe_status, probe_fail_count, probe_last "
            "FROM agent_runtimes WHERE name=? AND credential_id=?",
            (name, cid)).fetchone()
    return tuple(row) if row else None


class _FakeRequest:
    headers = {}
    client = None


def _do_register(runtimes: list, cid: int, device_name: str = "dev"):
    from src.domains.runtime.routes.runtime import runtime_register, RuntimeRegBody
    body = RuntimeRegBody(device_name=device_name, runtimes=runtimes)
    return runtime_register(body, _FakeRequest(), credential_id=cid)


def _do_heartbeat(probe_results: dict, runtime_ids: list, cid: int):
    import asyncio

    from src.domains.runtime.routes.runtime import runtime_heartbeat, HeartbeatBody
    body = HeartbeatBody(runtime_ids=runtime_ids, probe_results=probe_results)
    return asyncio.run(runtime_heartbeat(body, _FakeRequest(), credential_id=cid))


def _mk_engine(name: str, healthy: bool) -> dict:
    return {"name": name, "display_name": name, "version": "1.0",
            "healthy": healthy, "cli_path": "/bin/x", "installed": True}



class TestRegisterDegradationGuard:

    def test_fresh_ok_probe_not_degraded_by_reregister_false(self):
        cid = _insert_credential()
        fresh = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
        rid, name = _insert_runtime(cid, healthy=1, probe_status="ok",
                                    probe_fail_count=0, probe_last=fresh)
        try:
            _do_register([_mk_engine(name, healthy=False)], cid)
            state = _runtime_state(name, cid)
            assert state[0] == 1, (
                f"探活新鲜的 healthy 行不应被 re-register 打回 0, got healthy={state[0]}")
        finally:
            _cleanup(cid)

    def test_stale_probe_still_degraded_by_reregister_false(self):
        cid = _insert_credential()
        stale = (datetime.now(timezone.utc) - timedelta(seconds=3600)).isoformat()
        rid, name = _insert_runtime(cid, healthy=1, probe_status="ok",
                                    probe_fail_count=0, probe_last=stale)
        try:
            _do_register([_mk_engine(name, healthy=False)], cid)
            state = _runtime_state(name, cid)
            assert state[0] == 0, "探活过期的行应正常降级"
        finally:
            _cleanup(cid)

    def test_probe_fail_status_still_degraded(self):
        cid = _insert_credential()
        fresh = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
        rid, name = _insert_runtime(cid, healthy=1, probe_status="fail",
                                    probe_fail_count=1, probe_last=fresh)
        try:
            _do_register([_mk_engine(name, healthy=False)], cid)
            assert _runtime_state(name, cid)[0] == 0
        finally:
            _cleanup(cid)

    def test_reregister_true_still_upgrades(self):
        cid = _insert_credential()
        rid, name = _insert_runtime(cid, healthy=0, probe_status="fail",
                                    probe_fail_count=2, probe_last="")
        try:
            _do_register([_mk_engine(name, healthy=True)], cid)
            assert _runtime_state(name, cid)[0] == 1
        finally:
            _cleanup(cid)

    def test_heartbeat_consecutive_failures_still_degrade(self):
        cid = _insert_credential()
        rid, name = _insert_runtime(cid, healthy=1, probe_status="ok",
                                    probe_fail_count=0, probe_last="")
        try:
            _do_heartbeat({name: {"status": "fail", "latency": 5.0,
                                  "last_probe": "2026-11-02T09:00:00+00:00",
                                  "error": "t1"}}, [rid], cid)
            _do_heartbeat({name: {"status": "fail", "latency": 5.0,
                                  "last_probe": "2026-11-02T09:10:00+00:00",
                                  "error": "t2"}}, [rid], cid)
            state = _runtime_state(name, cid)
            assert state[0] == 0, f"连败 2 次应降 0, got healthy={state[0]}"
            assert state[2] == 2
        finally:
            _cleanup(cid)

    def test_new_engine_insert_unaffected(self):
        cid = _insert_credential()
        name = f"engine-700-new-{uuid.uuid4().hex[:8]}"
        try:
            _do_register([_mk_engine(name, healthy=False)], cid)
            state = _runtime_state(name, cid)
            assert state is not None
            assert state[0] == 0
        finally:
            _cleanup(cid)



class TestAcpCheckTimeoutOverride:

    def test_default_at_least_20s(self):
        import src.domains.runtime.engine.acp_bootstrap as ab
        assert ab.ACP_CHECK_TIMEOUT >= 20, (
            f"默认应 ≥20s（Windows 冷启动余量）, got {ab.ACP_CHECK_TIMEOUT}")

    def test_env_override(self, monkeypatch):
        import src.domains.runtime.engine.acp_bootstrap as ab
        monkeypatch.setenv("RUNTIME_ACP_CHECK_TIMEOUT", "30")
        assert ab._resolve_acp_check_timeout() == 30

    def test_env_override_float_rejected(self, monkeypatch):
        import src.domains.runtime.engine.acp_bootstrap as ab
        monkeypatch.setenv("RUNTIME_ACP_CHECK_TIMEOUT", "3.5")
        assert ab._resolve_acp_check_timeout() == ab.ACP_CHECK_TIMEOUT_DEFAULT

    def test_env_override_garbage_rejected(self, monkeypatch):
        import src.domains.runtime.engine.acp_bootstrap as ab
        monkeypatch.setenv("RUNTIME_ACP_CHECK_TIMEOUT", "abc")
        assert ab._resolve_acp_check_timeout() == ab.ACP_CHECK_TIMEOUT_DEFAULT

    def test_env_override_nonpositive_rejected(self, monkeypatch):
        import src.domains.runtime.engine.acp_bootstrap as ab
        monkeypatch.setenv("RUNTIME_ACP_CHECK_TIMEOUT", "0")
        assert ab._resolve_acp_check_timeout() == ab.ACP_CHECK_TIMEOUT_DEFAULT
        monkeypatch.setenv("RUNTIME_ACP_CHECK_TIMEOUT", "-5")
        assert ab._resolve_acp_check_timeout() == ab.ACP_CHECK_TIMEOUT_DEFAULT



class TestHermesVenvBinLinux:

    def test_env_shebang_launcher(self, tmp_path, monkeypatch):
        import src.domains.runtime.engine.acp_bootstrap as ab
        venv = tmp_path / "venv" / "bin"
        venv.mkdir(parents=True)
        py = venv / "python3"
        py.write_bytes(b"")
        launcher = tmp_path / "hermes"
        launcher.write_text("#!/usr/bin/env python3\nimport hermes\n", encoding="utf-8")
        launcher.chmod(0o755)
        monkeypatch.setattr(ab.shutil, "which", lambda name: str(py) if name == "python3" else None)
        out = ab._hermes_venv_bin(str(launcher))
        assert out, f"env-shebang launcher 应解析出 venv bin, got ''（launcher={launcher}）"
        assert os.path.isfile(os.path.join(out, "python3"))

    def test_env_shebang_launcher_system_python(self, tmp_path, monkeypatch):
        import src.domains.runtime.engine.acp_bootstrap as ab
        sysdir = tmp_path / "sys" / "bin"
        sysdir.mkdir(parents=True)
        py = sysdir / "python3"
        py.write_bytes(b"")
        launcher = tmp_path / "hermes"
        launcher.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        monkeypatch.setattr(ab.shutil, "which", lambda name: str(py) if name == "python3" else None)
        out = ab._hermes_venv_bin(str(launcher))
        assert out == str(sysdir)

    def test_bash_shim_exec_unquoted(self, tmp_path):
        import src.domains.runtime.engine.acp_bootstrap as ab
        venv = tmp_path / "venv" / "bin"
        venv.mkdir(parents=True)
        (venv / "hermes").write_bytes(b"")
        launcher = tmp_path / "shim"
        launcher.write_text(f'#!/usr/bin/env bash\nexec {venv}/hermes "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)
        out = ab._hermes_venv_bin(str(launcher))
        assert out, f"不带引号 exec shim 应解析出 venv bin, got ''"
        assert os.path.isfile(os.path.join(out, "hermes"))

    def test_bash_shim_python_dash_m(self, tmp_path):
        import src.domains.runtime.engine.acp_bootstrap as ab
        venv = tmp_path / "venv" / "bin"
        venv.mkdir(parents=True)
        py = venv / "python"
        py.write_bytes(b"")
        launcher = tmp_path / "shim"
        launcher.write_text(f'#!/usr/bin/env bash\nexec "{py}" -m hermes "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)
        out = ab._hermes_venv_bin(str(launcher))
        assert out, f"python -m shim 应解析出 venv bin, got ''"
        assert os.path.isfile(os.path.join(out, "python"))

class TestHermesVenvBinWindows:

    def test_cmd_absolute_python_quoted(self, tmp_path):
        import src.domains.runtime.engine.acp_bootstrap as ab
        venv = tmp_path / "venv" / "Scripts"
        venv.mkdir(parents=True)
        (venv / "python.exe").write_bytes(b"")
        py = str(venv / "python.exe")
        launcher = tmp_path / "hermes.cmd"
        launcher.write_text(f'@"{py}" "C:\\x\\hermes_script.py" %*\n', encoding="utf-8")
        out = ab._hermes_venv_bin(str(launcher))
        assert out, f"应解析出 venv bin, got ''（launcher={launcher}）"
        assert os.path.basename(os.path.normpath(out)).lower() == "scripts"
        assert os.path.isfile(os.path.join(out, "python.exe"))

    def test_cmd_absolute_python_unquoted(self, tmp_path):
        import src.domains.runtime.engine.acp_bootstrap as ab
        venv = tmp_path / "venv" / "Scripts"
        venv.mkdir(parents=True)
        (venv / "python.exe").write_bytes(b"")
        py = str(venv / "python.exe")
        launcher = tmp_path / "hermes.cmd"
        launcher.write_text(f"@{py} C:\\x\\hermes_script.py %*\n", encoding="utf-8")
        out = ab._hermes_venv_bin(str(launcher))
        assert out and os.path.isfile(os.path.join(out, "python.exe"))

    def test_cmd_py_launcher_form(self, tmp_path, monkeypatch):
        import src.domains.runtime.engine.acp_bootstrap as ab
        venv = tmp_path / "venv" / "Scripts"
        venv.mkdir(parents=True)
        (venv / "python.exe").write_bytes(b"")
        launcher = venv / "hermes.cmd"
        launcher.write_text("@py -3 C:\\x\\hermes_script.py %*\n", encoding="utf-8")
        class _FakeCP:
            returncode = 0
            stdout = str(venv / "python.exe")
            stderr = ""
        def _fake_run(cmd, **kw):
            return _FakeCP()
        monkeypatch.setattr(ab.subprocess, "run", _fake_run)
        out = ab._hermes_venv_bin(str(launcher))
        assert out and os.path.isfile(os.path.join(out, "python.exe"))

    def test_bat_absolute_python(self, tmp_path):
        import src.domains.runtime.engine.acp_bootstrap as ab
        venv = tmp_path / "venv" / "Scripts"
        venv.mkdir(parents=True)
        (venv / "python.exe").write_bytes(b"")
        py = str(venv / "python.exe")
        launcher = tmp_path / "hermes.bat"
        launcher.write_text(f'@"{py}" "C:\\x\\hermes_script.py" %*\n', encoding="utf-8")
        out = ab._hermes_venv_bin(str(launcher))
        assert out and os.path.isfile(os.path.join(out, "python.exe"))

    def test_exe_launcher(self, tmp_path):
        import src.domains.runtime.engine.acp_bootstrap as ab
        venv = tmp_path / "venv" / "Scripts"
        venv.mkdir(parents=True)
        (venv / "python.exe").write_bytes(b"")
        launcher = venv / "hermes.exe"
        launcher.write_bytes(b"MZ fake exe")
        out = ab._hermes_venv_bin(str(launcher))
        assert out and os.path.isfile(os.path.join(out, "python.exe"))

    def test_exe_without_python_returns_empty(self, tmp_path):
        import src.domains.runtime.engine.acp_bootstrap as ab
        d = tmp_path / "Scripts2"
        d.mkdir(parents=True)
        launcher = d / "hermes.exe"
        launcher.write_bytes(b"MZ fake exe")
        assert ab._hermes_venv_bin(str(launcher)) == ""

    def test_garbage_cmd_returns_empty(self, tmp_path):
        import src.domains.runtime.engine.acp_bootstrap as ab
        launcher = tmp_path / "hermes.cmd"
        launcher.write_text("@echo off\nrem nothing here\n", encoding="utf-8")
        assert ab._hermes_venv_bin(str(launcher)) == ""

    def test_linux_bash_shim_regression(self, tmp_path):
        import src.domains.runtime.engine.acp_bootstrap as ab
        venv_bin = tmp_path / "venv" / "bin"
        venv_bin.mkdir(parents=True)
        (venv_bin / "hermes").write_text("#!/bin/sh\n", encoding="utf-8")
        launcher = tmp_path / "hermes"
        launcher.write_text(
            "#!/usr/bin/env bash\n"
            f'exec "{venv_bin / "hermes"}" "$@"\n', encoding="utf-8")
        out = ab._hermes_venv_bin(str(launcher))
        assert out and os.path.basename(out) == "bin"



class _FakeRunResult:

    def __init__(self, stdout="", returncode=0, stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class TestResolvePyLauncherPython:

    def test_prefers_sys_executable_over_base(self, monkeypatch):
        import src.domains.runtime.engine.acp_bootstrap as ab
        captured = {}

        def _fake_run(cmd, **kw):
            captured["cmd"] = cmd
            return _FakeRunResult(stdout="C:/venv/Scripts/python.exe\n")

        monkeypatch.setattr(ab.subprocess, "run", _fake_run)
        out = ab._resolve_py_launcher_python()
        assert out == "C:/venv/Scripts/python.exe"
        code = captured["cmd"][-1]
        assert "sys.executable or getattr(sys, '_base_executable', '')" in code, (
            f"应优先 sys.executable, got code: {code}")
        assert "sys._base_executable or" not in code

    def test_returns_empty_on_failure(self, monkeypatch):
        import src.domains.runtime.engine.acp_bootstrap as ab

        def _fake_run(cmd, **kw):
            return _FakeRunResult(returncode=1, stderr="py: not found")
        monkeypatch.setattr(ab.subprocess, "run", _fake_run)
        assert ab._resolve_py_launcher_python() == ""

    def test_cli_dir_dead_param_removed(self):
        import inspect
        import src.domains.runtime.engine.acp_bootstrap as ab
        assert len(inspect.signature(ab._resolve_py_launcher_python).parameters) == 0



class TestCmdDp0Wrapper:

    def test_cmd_python_candidates_dp0_expansion(self, tmp_path):
        import src.domains.runtime.engine.acp_bootstrap as ab
        cands = ab._cmd_python_candidates(
            '"%~dp0\\python.exe" "%~dp0\\hermes-script.py" %*\n', str(tmp_path))
        expected = os.path.join(str(tmp_path), "python.exe").replace("\\", "/")
        assert cands == [expected]

    def test_hermes_venv_bin_dp0_form(self, tmp_path):
        import src.domains.runtime.engine.acp_bootstrap as ab
        script_dir = tmp_path / "venv" / "Scripts"
        script_dir.mkdir(parents=True)
        (script_dir / "python.exe").write_bytes(b"")
        (script_dir.parent / "pyvenv.cfg").write_text("home = C:\\Python313\n", encoding="utf-8")
        launcher = script_dir / "hermes.cmd"
        launcher.write_text(
            '"%~dp0\\python.exe" "%~dp0\\hermes-script.py" %*\n', encoding="utf-8")
        out = ab._hermes_venv_bin(str(launcher))
        assert out, "%~dp0 形态 .cmd 应解析出 venv bin, got ''"
        assert os.path.normpath(out) == os.path.normpath(str(script_dir))
        assert os.path.isfile(os.path.join(out, "python.exe"))

    def test_hermes_venv_bin_dp0_unquoted(self, tmp_path):
        import src.domains.runtime.engine.acp_bootstrap as ab
        script_dir = tmp_path / "venv" / "Scripts"
        script_dir.mkdir(parents=True)
        (script_dir / "python.exe").write_bytes(b"")
        launcher = script_dir / "hermes.cmd"
        launcher.write_text('@%~dp0\\python.exe "%~dp0\\hermes-script.py" %*\n', encoding="utf-8")
        out = ab._hermes_venv_bin(str(launcher))
        assert out and os.path.isfile(os.path.join(out, "python.exe"))

    def test_hermes_venv_bin_same_dir_fallback(self, tmp_path):
        import src.domains.runtime.engine.acp_bootstrap as ab
        script_dir = tmp_path / "venv" / "Scripts"
        script_dir.mkdir(parents=True)
        (script_dir / "python.exe").write_bytes(b"")
        launcher = script_dir / "hermes.cmd"
        launcher.write_text("@echo off\nrem no python line\n", encoding="utf-8")
        out = ab._hermes_venv_bin(str(launcher))
        assert out, "同目录 python.exe 兜底应生效, got ''"
        assert os.path.normpath(out) == os.path.normpath(str(script_dir))

    def test_hermes_venv_bin_py_form_remote_venv(self, tmp_path, monkeypatch):
        import src.domains.runtime.engine.acp_bootstrap as ab
        venv = tmp_path / "venv" / "Scripts"
        venv.mkdir(parents=True)
        (venv / "python.exe").write_bytes(b"")
        (venv.parent / "pyvenv.cfg").write_text("home = C:\\Python313\n", encoding="utf-8")
        launcher = tmp_path / "hermes.cmd"
        launcher.write_text("@py -3 C:\\x\\hermes_script.py %*\n", encoding="utf-8")

        class _FakeCP:
            returncode = 0
            stdout = str(venv / "python.exe")
            stderr = ""

        def _fake_run(cmd, **kw):
            return _FakeCP()
        monkeypatch.setattr(ab.subprocess, "run", _fake_run)
        out = ab._hermes_venv_bin(str(launcher))
        assert out and os.path.isfile(os.path.join(out, "python.exe"))



class TestPyvenvScriptsDirFix:
    def test_unix_venv_bin_dir(self, tmp_path):
        import src.domains.runtime.engine.acp_bootstrap as ab
        venv = tmp_path / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")
        (venv / "bin" / "python").write_text("#!/usr/bin/python3\n", encoding="utf-8")
        out = ab._pyvenv_scripts_dir(str(venv / "bin" / "python"))
        assert out and os.path.basename(out) == "bin"



class TestProbeFreshWindowValidation:

    def test_default_window(self, monkeypatch):
        import src.domains.runtime.routes.runtime as rt
        monkeypatch.delenv("RUNTIME_PROBE_INTERVAL", raising=False)
        monkeypatch.delenv("RUNTIME_PROBE_FRESH_WINDOW", raising=False)
        assert rt._resolve_probe_fresh_window() == 3600

    def test_interval_override(self, monkeypatch):
        import src.domains.runtime.routes.runtime as rt
        monkeypatch.setenv("RUNTIME_PROBE_INTERVAL", "300")
        monkeypatch.delenv("RUNTIME_PROBE_FRESH_WINDOW", raising=False)
        assert rt._resolve_probe_fresh_window() == 600

    def test_fresh_window_override(self, monkeypatch):
        import src.domains.runtime.routes.runtime as rt
        monkeypatch.delenv("RUNTIME_PROBE_INTERVAL", raising=False)
        monkeypatch.setenv("RUNTIME_PROBE_FRESH_WINDOW", "60")
        assert rt._resolve_probe_fresh_window() == 60

    def test_interval_garbage_falls_back(self, monkeypatch):
        import src.domains.runtime.routes.runtime as rt
        monkeypatch.setenv("RUNTIME_PROBE_INTERVAL", "abc")
        monkeypatch.delenv("RUNTIME_PROBE_FRESH_WINDOW", raising=False)
        assert rt._resolve_probe_fresh_window() == 3600

    def test_interval_zero_falls_back(self, monkeypatch):
        import src.domains.runtime.routes.runtime as rt
        monkeypatch.setenv("RUNTIME_PROBE_INTERVAL", "0")
        monkeypatch.delenv("RUNTIME_PROBE_FRESH_WINDOW", raising=False)
        assert rt._resolve_probe_fresh_window() == 3600

    def test_fresh_window_zero_clamped(self, monkeypatch):
        import src.domains.runtime.routes.runtime as rt
        monkeypatch.delenv("RUNTIME_PROBE_INTERVAL", raising=False)
        monkeypatch.setenv("RUNTIME_PROBE_FRESH_WINDOW", "0")
        assert rt._resolve_probe_fresh_window() == 3600
        monkeypatch.setenv("RUNTIME_PROBE_FRESH_WINDOW", "-5")
        assert rt._resolve_probe_fresh_window() == 3600

    def test_fresh_window_garbage_falls_back(self, monkeypatch):
        import src.domains.runtime.routes.runtime as rt
        monkeypatch.setenv("RUNTIME_PROBE_FRESH_WINDOW", "abc")
        assert rt._resolve_probe_fresh_window() == 3600

    def test_zero_fresh_window_guard_still_works(self, monkeypatch):
        import src.domains.runtime.routes.runtime as rt
        monkeypatch.setenv("RUNTIME_PROBE_FRESH_WINDOW", "0")
        cid = _insert_credential()
        fresh = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
        rid, name = _insert_runtime(cid, healthy=1, probe_status="ok",
                                    probe_fail_count=0, probe_last=fresh)
        try:
            _do_register([_mk_engine(name, healthy=False)], cid)
            assert _runtime_state(name, cid)[0] == 1, (
                "RUNTIME_PROBE_FRESH_WINDOW=0 不得静默禁用守卫")
        finally:
            _cleanup(cid)
