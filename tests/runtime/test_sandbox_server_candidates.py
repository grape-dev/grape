import asyncio

import pytest

from src.domains.runtime.engine import cloud_worker


@pytest.fixture(autouse=True)
def _isolate_state(tmp_path, monkeypatch):
    monkeypatch.setattr(cloud_worker, "_cred_state_dir", lambda: str(tmp_path))
    monkeypatch.setattr(cloud_worker, "_provider_configs", {}, raising=False)
    yield


def _env(monkeypatch, **kw):
    for k, v in kw.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)


def test_candidate_order_and_dedupe(monkeypatch):
    _env(monkeypatch,
         CLOUD_WORKER_SANDBOX_SERVER_URL="http://override.test:8080",
         CLOUD_WORKER_SERVER_URL="http://internal.test:8080",
         RUNTIME_SERVER_URL="http://internal.test:8080/")
    monkeypatch.setattr(cloud_worker, "_provider_configs",
                        {7: {"extra_config": {"sandbox_server_url": "http://declared.test"}}},
                        raising=False)
    cloud_worker._write_sandbox_server_cache(7, "http://learned.test")
    cands = cloud_worker._sandbox_server_candidates(7, {"sandbox_server_url": "http://hint.test:8080"})
    assert cands == ["http://override.test:8080", "http://declared.test",
                     "http://learned.test", "http://hint.test:8080",
                     "http://internal.test:8080"]


def test_no_config_still_yields_server_hint(monkeypatch):
    _env(monkeypatch, CLOUD_WORKER_SANDBOX_SERVER_URL=None,
         CLOUD_WORKER_SERVER_URL="http://192.0.2.85:8080", RUNTIME_SERVER_URL=None)
    cands = cloud_worker._sandbox_server_candidates(3, {"sandbox_server_url": "http://1.2.3.4:8080"})
    assert cands == ["http://1.2.3.4:8080", "http://192.0.2.85:8080"]


def test_cache_roundtrip_and_0600(tmp_path):
    cloud_worker._write_sandbox_server_cache(9, "http://learned.test")
    assert cloud_worker._read_sandbox_server_cache() == {"9": "http://learned.test"}
    p = cloud_worker._sandbox_server_cache_path()
    assert (oct(__import__("os").stat(p).st_mode & 0o777)) == "0o600"
    m1 = __import__("os").stat(p).st_mtime_ns
    cloud_worker._write_sandbox_server_cache(9, "http://learned.test")
    assert __import__("os").stat(p).st_mtime_ns == m1


class _Res:
    def __init__(self, stdout):
        self.stdout = stdout


class _Handle:
    def __init__(self, stdout):
        self._s = stdout

    def wait(self):
        return _Res(self._s)


class _Sandbox:
    def __init__(self, code="200", boom=None):
        self._code = code
        self._boom = boom
        self.calls = []

    def run_command(self, cmd, timeout=None):
        self.calls.append(cmd)
        if self._boom:
            raise RuntimeError(self._boom)
        return _Handle(self._code)


class _SeqSandbox:
    def __init__(self, codes):
        self._codes = list(codes)
        self.calls = []

    def run_command(self, cmd, timeout=None):
        self.calls.append(cmd)
        code = self._codes[min(len(self.calls) - 1, len(self._codes) - 1)]
        return _Handle(f"{code} curl_exit=0")


def test_probe_accepts_2xx_and_rejects_000():
    sb = _Sandbox("200")
    ok, msg, url, kind = asyncio.run(cloud_worker._probe_sandbox_egress(
        sb, {"GRAPE_SERVER_URL": "http://x:8080/"}))
    assert ok and kind == "ok" and url == "http://x:8080/api/health" and "200" in msg

    ok2, msg2, _, kind2 = asyncio.run(cloud_worker._probe_sandbox_egress(
        _Sandbox("000"), {"GRAPE_SERVER_URL": "http://x:8080"}))
    assert not ok2 and kind2 == "transient" and "不可达" in msg2


def test_probe_timeout_is_60s_by_default_and_env_tunable(monkeypatch):
    sb = _Sandbox("200")
    monkeypatch.delenv("CLOUD_WORKER_SANDBOX_PROBE_TIMEOUT", raising=False)
    asyncio.run(cloud_worker._probe_sandbox_egress(sb, {"GRAPE_SERVER_URL": "http://x:8080"}))
    assert "-m 60 " in sb.calls[-1]

    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_TIMEOUT", "45")
    sb2 = _Sandbox("200")
    asyncio.run(cloud_worker._probe_sandbox_egress(sb2, {"GRAPE_SERVER_URL": "http://x:8080"}))
    assert "-m 45 " in sb2.calls[-1]

    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_TIMEOUT", "dirty")
    sb3 = _Sandbox("200")
    asyncio.run(cloud_worker._probe_sandbox_egress(sb3, {"GRAPE_SERVER_URL": "http://x:8080"}))
    assert "-m 60 " in (sb3.calls[-1])


def test_probe_failure_is_reported_not_raised():
    ok, msg, url, kind = asyncio.run(cloud_worker._probe_sandbox_egress(
        _Sandbox(boom="connection reset"), {"GRAPE_SERVER_URL": "http://x:8080"}))
    assert not ok and kind == "transient" and "connection reset" in msg \
        and url.endswith("/api/health")

    ok2, msg2, _, kind2 = asyncio.run(cloud_worker._probe_sandbox_egress(_Sandbox(), {}))
    assert not ok2 and kind2 == "unavailable" and "unavailable" in msg2


def test_probe_unconfigured_disables_retry_and_backoff(monkeypatch):
    """B2 pending value: unset env means single attempt, no backoff."""
    monkeypatch.delenv("CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS", raising=False)
    monkeypatch.delenv("CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS", raising=False)
    sb = _SeqSandbox(["502", "200"])
    ok, msg, _, kind = asyncio.run(cloud_worker._probe_sandbox_egress(
        sb, {"GRAPE_SERVER_URL": "http://x:8080"}))
    assert not ok and kind == "transient" and len(sb.calls) == 1
    assert "attempts=1" in msg and "backoff_total_ms=0" in msg

    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS", "dirty")
    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS", "-5")
    sb2 = _SeqSandbox(["502", "200"])
    ok2, msg2, _, kind2 = asyncio.run(cloud_worker._probe_sandbox_egress(
        sb2, {"GRAPE_SERVER_URL": "http://x:8080"}))
    assert not ok2 and kind2 == "transient" and len(sb2.calls) == 1
    assert "attempts=1" in msg2 and "backoff_total_ms=0" in msg2


def test_probe_retries_transient_502_then_succeeds(monkeypatch):
    """瞬态 5xx 是业务 API 抖动：配置重试后同候选内重试，恢复 200 即视为可达。"""
    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS", "3")
    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS", "500")
    sb = _SeqSandbox(["502", "502", "200"])
    ok, msg, _, kind = asyncio.run(cloud_worker._probe_sandbox_egress(
        sb, {"GRAPE_SERVER_URL": "http://x:8080"}))
    assert ok and kind == "ok" and len(sb.calls) == 3
    assert "attempts=3" in msg and "backoff_total_ms=1500" in msg


def test_probe_persistent_5xx_exhausts_bounded_retries(monkeypatch):
    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS", "3")
    monkeypatch.setenv("CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS", "500")
    sb = _SeqSandbox(["502"])
    ok, msg, _, kind = asyncio.run(cloud_worker._probe_sandbox_egress(
        sb, {"GRAPE_SERVER_URL": "http://x:8080"}))
    assert not ok and kind == "transient" and len(sb.calls) == 3
    assert "attempts=3" in msg and "HTTP 502" in msg


def test_probe_policy_denial_is_not_retried():
    """代理 403/407 是 egress 策略拒绝，重试无意义。"""
    sb = _SeqSandbox(["403"])
    ok, msg, _, kind = asyncio.run(cloud_worker._probe_sandbox_egress(
        sb, {"GRAPE_SERVER_URL": "http://x:8080"}))
    assert not ok and kind == "policy_denied" and len(sb.calls) == 1
    assert "策略拒绝" in msg


def test_create_loop_tries_candidates_and_caches_winner():
    src = open(cloud_worker.__file__, encoding="utf-8").read()
    assert "_sandbox_server_candidates(_ctx.provider_id, task)" in src
    assert "_probe_sandbox_egress(" in src and "_sandbox, _env_try)" in src
    assert "_write_sandbox_server_cache(_ctx.provider_id, _winner)" in src
    assert "CLOUD_WORKER_SANDBOX_SERVER_TRY" in src


def test_env_int_dirty_value_falls_back(monkeypatch):
    _env(monkeypatch, CLOUD_WORKER_SANDBOX_SERVER_TRY="auto")
    assert cloud_worker._env_int("CLOUD_WORKER_SANDBOX_SERVER_TRY", 2) == 2
    _env(monkeypatch, CLOUD_WORKER_SANDBOX_SERVER_TRY="")
    assert cloud_worker._env_int("CLOUD_WORKER_SANDBOX_SERVER_TRY", 2) == 2
    _env(monkeypatch, CLOUD_WORKER_SANDBOX_SERVER_TRY="3")
    assert cloud_worker._env_int("CLOUD_WORKER_SANDBOX_SERVER_TRY", 2) == 3


def test_server_enqueue_carries_sandbox_server_url_hint():
    from src.domains.runtime.engine import service
    assert "sandbox_server_url" in service._TASK_COLUMNS
    src = open(service.__file__, encoding="utf-8").read()
    assert '"sandbox_server_url": _sandbox_server_hint' in src
    assert "get_server_base_url as _gsbu" in src


def test_sandbox_base_is_private_shapes():
    f = cloud_worker._sandbox_base_is_private
    assert f("http://127.0.0.1:8080")
    assert f("http://localhost:3000")
    assert f("http://192.0.2.85:8080")
    assert f("http://10.0.0.1:8080")
    assert f("http://172.16.5.4")
    assert not f("https://www.grapedev.cn")
    assert not f("http://93.184.216.34:8080")
    assert not f("")
    assert not f("not-a-url")


def test_normalize_service_base_env_to_winner():
    env = {
        "GRAPE_VCS_BASE_URL": "http://127.0.0.1:8080",
        "GRAPE_ISSUE_BASE_URL": "http://192.0.2.85:8080",
        "GRAPE_A2A_BASE_URL": "https://a2a.grapedev.cn",
        "GRAPE_BASE_URL_SOURCES": "{}",
    }
    cloud_worker._normalize_service_base_env_to_winner(env, "http://93.184.216.34:8080")
    assert env["GRAPE_VCS_BASE_URL"] == "http://93.184.216.34:8080"
    assert env["GRAPE_ISSUE_BASE_URL"] == "http://93.184.216.34:8080"
    assert env["GRAPE_A2A_BASE_URL"] == "https://a2a.grapedev.cn"
    import json as _j
    sources = _j.loads(env["GRAPE_BASE_URL_SOURCES"])
    assert sources["GRAPE_VCS_BASE_URL"].startswith("sandbox_winner_normalized")
    assert sources["GRAPE_ISSUE_BASE_URL"].startswith("sandbox_winner_normalized")
    assert "GRAPE_A2A_BASE_URL" not in sources


def test_normalize_grape_server_url_to_winner_event275():
    env = {
        "GRAPE_SERVER_URL": "http://192.0.2.85:8080",
        "RUNTIME_SERVER_URL": "http://127.0.0.1:8083",
        "GRAPE_A2A_BASE_URL": "http://93.184.216.34:8080",
        "GRAPE_BASE_URL_SOURCES": "{}",
    }
    cloud_worker._normalize_service_base_env_to_winner(env, "http://93.184.216.34:8080")
    assert env["GRAPE_SERVER_URL"] == "http://93.184.216.34:8080"
    assert env["RUNTIME_SERVER_URL"] == "http://93.184.216.34:8080"
    assert env["GRAPE_A2A_BASE_URL"] == "http://93.184.216.34:8080"
    import json as _j
    sources = _j.loads(env["GRAPE_BASE_URL_SOURCES"])
    assert sources["GRAPE_SERVER_URL"] == (
        "sandbox_winner_normalized(from http://192.0.2.85:8080)")
    assert sources["RUNTIME_SERVER_URL"].startswith("sandbox_winner_normalized")

    env2 = {"GRAPE_SERVER_URL": "http://93.184.216.34:8080"}
    cloud_worker._normalize_service_base_env_to_winner(env2, "http://198.51.100.7:8080")
    assert env2["GRAPE_SERVER_URL"] == "http://93.184.216.34:8080"


def test_normalize_service_base_env_to_winner_noop_without_winner():
    env = {"GRAPE_VCS_BASE_URL": "http://127.0.0.1:8080"}
    out = cloud_worker._normalize_service_base_env_to_winner(env, "")
    assert out["GRAPE_VCS_BASE_URL"] == "http://127.0.0.1:8080"


def test_create_loop_normalizes_service_base_env_after_winner():
    src = open(cloud_worker.__file__, encoding="utf-8").read()
    assert "_normalize_service_base_env_to_winner(env, _winner)" in src



def test_candidate_reads_normalized_top_level_provider_hint(monkeypatch):
    _env(monkeypatch, CLOUD_WORKER_SANDBOX_SERVER_URL=None,
         CLOUD_WORKER_SERVER_URL="http://internal.test:8080", RUNTIME_SERVER_URL=None)
    monkeypatch.setattr(cloud_worker, "_provider_configs",
                        {7: {"platform": "devbox",
                             "sandbox_server_url": "http://declared.test/grape"}},
                        raising=False)
    cands = cloud_worker._sandbox_server_candidates(7)
    assert "http://declared.test/grape" in cands
    assert cands.index("http://declared.test/grape") < cands.index("http://internal.test:8080")


def test_provider_adapters_keep_sandbox_server_url_hint():
    from src.domains.runtime.agents.sandbox.backends.devbox import DevBoxAdapter
    from src.domains.runtime.agents.sandbox.backends.cubesandbox import CubeSandboxAdapter
    for adapter in (DevBoxAdapter(), CubeSandboxAdapter()):
        cfg = adapter.normalize_db_config({
            "platform": "devbox", "name": "n", "endpoint": "http://p.test",
            "api_key": "k", "max_sandboxes": 10,
            "provider_id": "00000000-0000-4000-8000-000000000000",
            "extra_config": '{"sandbox_server_url": "https://tunnel.test/grape"}',
        })
        assert cfg.get("sandbox_server_url") == "https://tunnel.test/grape"
        assert adapter.validate_extra_config(
            {"sandbox_server_url": "https://tunnel.test/grape"}
        ).get("sandbox_server_url") == "https://tunnel.test/grape"


def test_probe_handles_self_signed_and_reports_curl_rc():
    sb = _Sandbox("http_code=000\ncurl: (28) Connection timed out\n rc=28", )
    ok, msg, url, kind = asyncio.run(cloud_worker._probe_sandbox_egress(
        sb, {"GRAPE_SERVER_URL": "https://203.0.113.10:8443"}))
    assert not ok and kind == "transient" and "rc=28" in msg \
        and url.endswith("/api/health")
    cmd = sb.calls[-1]
    assert "-skS" in cmd
    assert "--connect-timeout 8" in cmd
    assert "http_code=" in cmd

    sb2 = _Sandbox("http_code=200\n rc=0")
    ok2, msg2, _, kind2 = asyncio.run(cloud_worker._probe_sandbox_egress(
        sb2, {"GRAPE_SERVER_URL": "https://203.0.113.10:8443"}))
    assert ok2 and kind2 == "ok" and "200" in msg2
