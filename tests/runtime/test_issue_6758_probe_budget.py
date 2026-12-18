"""Issue #6758：cli_run 深探超时预算按引擎可配置、带上下界，报告预算/耗时并分类失败。

回归背景：`_PROBE_TIMEOUT=30` 写死，Codex 真实探活 115.9s 返回 ok 被提前截断误判
fail。本文件覆盖预算解析、边界 clamp、误判场景回归与失败原因分类。
"""
import os
import subprocess
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("GITCODE_API_TOKEN", "test_token")

import src.domains.runtime.engine.probe_dispatch as pd  # noqa: E402


class TestProbeTimeoutBudget:
    def test_codex_default_180(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_PROBE_TIMEOUT_CODEX", raising=False)
        assert pd.probe_timeout_budget("codex") == 180.0

    def test_other_engine_default_30(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_PROBE_TIMEOUT_CURSOR", raising=False)
        assert pd.probe_timeout_budget("cursor") == pd._PROBE_TIMEOUT

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_PROBE_TIMEOUT_CODEX", "240")
        assert pd.probe_timeout_budget("codex") == 240.0

    def test_env_hyphen_engine_name(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_PROBE_TIMEOUT_AISHELL_DSH", "45")
        assert pd.probe_timeout_budget("aishell-dsh") == 45.0

    def test_clamp_lower_and_upper(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_PROBE_TIMEOUT_CODEX", "1")
        assert pd.probe_timeout_budget("codex") == pd._PROBE_TIMEOUT_MIN
        monkeypatch.setenv("RUNTIME_PROBE_TIMEOUT_CODEX", "9999")
        assert pd.probe_timeout_budget("codex") == pd._PROBE_TIMEOUT_MAX

    def test_invalid_env_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_PROBE_TIMEOUT_CODEX", "not-a-number")
        assert pd.probe_timeout_budget("codex") == pd._PROBE_TIMEOUT
        monkeypatch.setenv("RUNTIME_PROBE_TIMEOUT_CODEX", "nan")
        assert pd.probe_timeout_budget("codex") == pd._PROBE_TIMEOUT


class TestCliRunBudgetReported:
    def _run_ok(self, monkeypatch, seen):
        class _Res:
            returncode = 0
            stdout = "OK"
            stderr = ""

        def _fake_run(cmd, **kw):
            seen["timeout"] = kw["timeout"]
            return _Res()

        monkeypatch.setattr(pd.subprocess, "run", _fake_run)

    def test_codex_ok_reports_budget(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_PROBE_TIMEOUT_CODEX", raising=False)
        seen = {}
        self._run_ok(monkeypatch, seen)
        r = pd.probe_deep("codex", cli_path="codex")
        assert r["status"] == "ok"
        assert r["budget"] == 180.0
        assert seen["timeout"] == 180.0

    def test_deadline_caps_budget(self, monkeypatch):
        import time
        monkeypatch.delenv("RUNTIME_PROBE_TIMEOUT_CODEX", raising=False)
        seen = {}
        self._run_ok(monkeypatch, seen)
        deadline = time.monotonic() + 5.0
        r = pd.probe_deep("codex", cli_path="codex", deadline=deadline)
        assert r["budget"] <= 5.0
        assert r["configured_budget"] == 180.0
        assert seen["timeout"] == r["budget"]


class TestSlowModelNotMisjudged:
    """原误判场景：响应 115.9s 的可用模型在 Codex 180s 预算下应返回 ok。"""

    def _run_takes_115s(self, monkeypatch):
        class _Res:
            returncode = 0
            stdout = "OK"
            stderr = ""

        def _fake_run(cmd, **kw):
            if kw["timeout"] < 116:
                raise subprocess.TimeoutExpired(cmd, kw["timeout"])
            return _Res()

        monkeypatch.setattr(pd.subprocess, "run", _fake_run)

    def test_codex_180_returns_ok(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_PROBE_TIMEOUT_CODEX", raising=False)
        self._run_takes_115s(monkeypatch)
        r = pd.probe_deep("codex", cli_path="codex")
        assert r["status"] == "ok", r

    def test_default_30_still_times_out(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_PROBE_TIMEOUT_CURSOR", raising=False)
        self._run_takes_115s(monkeypatch)
        r = pd.probe_deep("cursor", cli_path="cursor")
        assert r["status"] == "fail", r
        assert r["reason"] == pd._PROBE_FAIL_MODEL_TIMEOUT


class TestTimeoutReport:
    def test_timeout_reports_budget_elapsed_and_reason(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_PROBE_TIMEOUT_CODEX", raising=False)

        def _raise(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])

        monkeypatch.setattr(pd.subprocess, "run", _raise)
        r = pd.probe_deep("codex", cli_path="codex")
        assert r["status"] == "fail"
        assert r["reason"] == pd._PROBE_FAIL_MODEL_TIMEOUT
        assert r["budget"] == 180.0
        assert "budget=180.0s" in r["error"], "文案须与结果字段 budget 同口径（一位小数）"
        assert "elapsed=" in r["error"]


class TestFailureClassification:
    def _fail_with(self, monkeypatch, stderr="", stdout=""):
        class _Res:
            returncode = 1

        res = _Res()
        res.stderr, res.stdout = stderr, stdout
        monkeypatch.setattr(pd.subprocess, "run", lambda cmd, **kw: res)
        return pd.probe_deep("codex", cli_path="codex")

    def test_auth_failure(self, monkeypatch):
        r = self._fail_with(
            monkeypatch, stderr="[error] Missing environment variable: OPENAI_API_KEY")
        assert r["reason"] == pd._PROBE_FAIL_AUTH
        assert r["status"] == "fail"

    def test_network_failure(self, monkeypatch):
        r = self._fail_with(monkeypatch, stderr="connection refused by api host")
        assert r["reason"] == pd._PROBE_FAIL_NETWORK

    def test_startup_failure_file_not_found(self, monkeypatch):
        def _raise(cmd, **kw):
            raise FileNotFoundError("codex")

        monkeypatch.setattr(pd.subprocess, "run", _raise)
        r = pd.probe_deep("codex", cli_path="codex")
        assert r["reason"] == pd._PROBE_FAIL_STARTUP
        assert r["status"] == "fail"

    def test_unknown_exit_stays_cli_error(self, monkeypatch):
        r = self._fail_with(monkeypatch, stderr="weird internal failure")
        assert r["reason"] == pd._PROBE_FAIL_CLI

    def test_auth_codes_use_returncode(self, monkeypatch):
        """退出码 401/403 是鉴权确证，与文本无关。"""
        class _Res:
            returncode = 401
            stdout = ""
            stderr = "unexpected response body"

        monkeypatch.setattr(pd.subprocess, "run", lambda cmd, **kw: _Res())
        assert pd.probe_deep("codex", cli_path="codex")["reason"] == pd._PROBE_FAIL_AUTH

    def test_numeric_code_in_text_needs_boundary(self, monkeypatch):
        """文本里的裸数字不算鉴权证据：exit=4013 只是这个数出现过。"""
        r = self._fail_with(monkeypatch, stderr="probe exited with exit=4013")
        assert r["reason"] == pd._PROBE_FAIL_CLI

    def test_cli_reported_timeout_is_model_timeout(self, monkeypatch):
        """CLI 自报超时是模型响应慢，指向网络/鉴权会把排查引向死路。"""
        r = self._fail_with(monkeypatch, stderr="request timed out after 900s")
        assert r["reason"] == pd._PROBE_FAIL_MODEL_TIMEOUT

    def test_connection_timeout_stays_network(self, monkeypatch):
        r = self._fail_with(monkeypatch, stderr="connection timed out to api host")
        assert r["reason"] == pd._PROBE_FAIL_NETWORK

    def test_oserror_errno_is_startup(self, monkeypatch):
        """OSError 的 errno 是启动失败的结构化判据，不靠文本。"""
        import errno as _errno

        def _raise(cmd, **kw):
            raise OSError(_errno.EACCES, "Permission denied")

        monkeypatch.setattr(pd.subprocess, "run", _raise)
        r = pd.probe_deep("codex", cli_path="codex")
        assert r["reason"] == pd._PROBE_FAIL_STARTUP


class TestBudgetExhaustedExit:
    """总预算在引擎前已耗尽：不探、不 spawn，仍要报出原因与两个预算。"""

    def test_cli_run_deadline_exhausted(self, monkeypatch):
        import time
        monkeypatch.delenv("RUNTIME_PROBE_TIMEOUT_CODEX", raising=False)
        spawned = []
        monkeypatch.setattr(pd.subprocess, "run", lambda *a, **kw: spawned.append(1))
        r = pd.probe_deep("codex", cli_path="codex", deadline=time.monotonic() - 1)
        assert r["status"] == "fail"
        assert r["budget"] == 0.0
        assert r["configured_budget"] == 180.0
        assert r["reason"] == pd._PROBE_FAIL_BUDGET
        assert spawned == []

    def test_acp_handshake_deadline_exhausted(self):
        import time
        r = pd.probe_deep("hermes", cli_path="hermes", deadline=time.monotonic() - 1)
        assert r["status"] == "fail"
        assert r["budget"] == 0.0
        assert r["reason"] == pd._PROBE_FAIL_BUDGET

    def test_worker_budget_exhausted_reports_reason(self, monkeypatch):
        """worker 级预算耗尽（跨引擎总预算）同样是「失败但有原因」的出口。"""
        import time
        import src.domains.runtime.engine.agent as ag

        monkeypatch.delenv("RUNTIME_PROBE_TIMEOUT_CODEX", raising=False)
        monkeypatch.setattr(ag, "_discover_local_runtimes",
                            lambda: [{"name": "codex", "installed": True, "cli_path": ""}])
        try:
            ag._worker_probe_once(deadline=time.monotonic() - 1)
            r = ag._worker_probe_results["codex"]
            assert r["status"] == "fail"
            assert r["budget"] == 0.0
            assert r["configured_budget"] == 180.0
            assert r["reason"] == pd._PROBE_FAIL_BUDGET
        finally:
            ag._worker_probe_results.pop("codex", None)


class TestDispatchExitReason:
    """预检/钩子/ACP 出口也要带 reason：空串落库与「本机未上报」不可区分。"""

    def _engine(self, monkeypatch, probe, name="fake-engine"):
        import src.domains.runtime.engine.descriptor as desc

        class _Reg:
            def get(self, _name):
                return {"canonical": name, "probe": probe} if _name == name else None

        monkeypatch.setattr(desc, "get_registry", lambda: _Reg())
        return name

    def test_opencode_model_precheck(self, monkeypatch):
        monkeypatch.setattr(pd, "_opencode_model_probe_error",
                            lambda: "400 model not in allowlist")
        name = self._engine(monkeypatch, {"mode": "cli_run", "command": ["opencode", "run"]},
                            name="opencode-fake")
        r = pd.probe_deep(name, cli_path="opencode")
        assert r["status"] == "fail"
        assert r["reason"] == pd._PROBE_FAIL_CLI
        assert r["budget"] == 0.0
        assert r["configured_budget"] == pd._PROBE_TIMEOUT

    def test_args_hook_unregistered(self, monkeypatch):
        name = self._engine(monkeypatch, {"mode": "cli_run",
                                          "command": ["x", "--version"],
                                          "args_hook": "hook_that_is_not_registered"})
        r = pd.probe_deep(name, cli_path="x")
        assert r["status"] == "fail"
        assert r["reason"] == pd._PROBE_FAIL_CLI
        assert r["configured_budget"] == pd._PROBE_TIMEOUT

    def test_env_hook_unregistered(self, monkeypatch):
        name = self._engine(monkeypatch, {"mode": "cli_run",
                                          "command": ["x", "--version"],
                                          "env_hook": "hook_that_is_not_registered"})
        r = pd.probe_deep(name, cli_path="x")
        assert r["status"] == "fail"
        assert r["reason"] == pd._PROBE_FAIL_CLI
        assert r["configured_budget"] == pd._PROBE_TIMEOUT

    def test_acp_impl_failure_gets_reason(self, monkeypatch):
        import src.domains.runtime.engine.agent as ag

        monkeypatch.setattr(ag, "_probe_hermes_acp",
                            lambda cli_path, deadline=None: {
                                "status": "fail", "latency": 0.2,
                                "error": "ACP prompt no response", "retryable": False})
        name = self._engine(monkeypatch, {"mode": "acp_handshake", "impl": "hermes_acp"},
                            name="hermes-fake")
        r = pd.probe_deep(name, cli_path="hermes")
        assert r["status"] == "fail"
        assert r["reason"] == pd._PROBE_FAIL_ACP


class TestProbeReasonPersisted:
    """失败分类落库：心跳上报的 reason 必须能从 agent_runtimes 读回。

    只到 worker 内存层等于对运维不可见（reason 是本单核心交付），故断言走公开
    心跳端点（与线上 ingest 同一路径）后的库值。
    """

    def test_heartbeat_persists_reason(self):
        sys.path.insert(0, os.path.dirname(__file__) + "/..")
        import probe_state_support as ps

        cid = ps.insert_credential("cred6758")
        try:
            rid = ps.insert_runtime(cid, "codex")
            ps.heartbeat(
                {"codex": {"status": "fail", "latency": 0.4,
                           "last_probe": "2026-12-14T00:00:01+00:00",
                           "error": "400 invalid api key", "reason": "auth"}},
                [rid], cid)
            assert ps.state("codex", cid, columns=("probe_status", "probe_reason")) \
                == ("fail", "auth")
        finally:
            ps.cleanup(cid)

    def test_heartbeat_persists_budget_exhausted(self):
        """预算耗尽出口的 reason 走同一心跳路径可读回（不是只活在 worker 内存）。"""
        import time

        sys.path.insert(0, os.path.dirname(__file__) + "/..")
        import probe_state_support as ps

        cid = ps.insert_credential("cred6758b")
        try:
            rid = ps.insert_runtime(cid, "codex")
            res = pd.probe_deep("codex", cli_path="codex", deadline=time.monotonic() - 1)
            res["last_probe"] = "2026-12-14T00:00:02+00:00"
            ps.heartbeat({"codex": res}, [rid], cid)
            assert ps.state("codex", cid, columns=("probe_status", "probe_reason")) \
                == ("fail", pd._PROBE_FAIL_BUDGET)
        finally:
            ps.cleanup(cid)


def test_probe_reason_migration_version_is_single_source():
    """注册面（db_setup）与模块（MIGRATION）必须同号，且模块内不得残留旧号。

    同名异号会让台账把该版本判成「已执行」而永久跳过补列 DDL；后者会让心跳
    5 个 UPDATE 分支全失败且排障指向无关 issue（合规复审 R4）。
    """
    from pathlib import Path
    from src.domains.runtime.migrations import probe_reason_column as m
    assert m.MIGRATION["version"] == "202612170001"
    src = (Path(__file__).resolve().parents[2]
           / "src" / "domains" / "runtime" / "migrations"
           / "probe_reason_column.py").read_text(encoding="utf-8")
    assert "202612140002" not in src, "模块内仍残留旧版本号（与 #6670 撞号）"
