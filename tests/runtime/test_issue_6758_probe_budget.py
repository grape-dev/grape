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
        assert "budget=180s" in r["error"]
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
