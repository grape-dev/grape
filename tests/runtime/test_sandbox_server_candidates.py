"""沙箱回连地址候选（A+B，2026-12-07）：候选顺序、探针判定、学习缓存。

实案：event #251 因把 worker 内网地址注入公有云 DevBox 沙箱而 egress_blocked。
不能按 provider 名字判网络位置（DevBox 将来也有自部署版），故改「候选 + 试连 + 记住」。
"""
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
         RUNTIME_SERVER_URL="http://internal.test:8080/")   # 尾斜杠 → 归一后与上一条重复
    monkeypatch.setattr(cloud_worker, "_provider_configs",
                        {7: {"extra_config": {"sandbox_server_url": "http://declared.test"}}},
                        raising=False)
    cloud_worker._write_sandbox_server_cache(7, "http://learned.test")
    cands = cloud_worker._sandbox_server_candidates(7, {"sandbox_server_url": "http://hint.test:8080"})
    assert cands == ["http://override.test:8080", "http://declared.test",
                     "http://learned.test", "http://hint.test:8080",
                     "http://internal.test:8080"]


def test_no_config_still_yields_server_hint(monkeypatch):
    """零配置：服务端提示（server_base_url=域名/EIP）排在 worker 自己的内网地址之前。"""
    _env(monkeypatch, CLOUD_WORKER_SANDBOX_SERVER_URL=None,
         CLOUD_WORKER_SERVER_URL="http://192.0.2.85:8080", RUNTIME_SERVER_URL=None)
    cands = cloud_worker._sandbox_server_candidates(3, {"sandbox_server_url": "http://1.2.3.4:8080"})
    assert cands == ["http://1.2.3.4:8080", "http://192.0.2.85:8080"]


def test_cache_roundtrip_and_0600(tmp_path):
    cloud_worker._write_sandbox_server_cache(9, "http://learned.test")
    assert cloud_worker._read_sandbox_server_cache() == {"9": "http://learned.test"}
    p = cloud_worker._sandbox_server_cache_path()
    assert (oct(__import__("os").stat(p).st_mode & 0o777)) == "0o600"
    # 同值不重复写（保持文件 mtime 稳定，便于排查）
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


def test_probe_accepts_2xx_and_rejects_000():
    sb = _Sandbox("200")
    ok, msg, url = asyncio.run(cloud_worker._probe_sandbox_egress(
        sb, {"GRAPE_SERVER_URL": "http://x:8080/"}))
    assert ok and url == "http://x:8080/api/health" and "200" in msg

    ok2, msg2, _ = asyncio.run(cloud_worker._probe_sandbox_egress(
        _Sandbox("000"), {"GRAPE_SERVER_URL": "http://x:8080"}))
    assert not ok2 and "不可达" in msg2


def test_probe_timeout_is_60s_by_default_and_env_tunable(monkeypatch):
    """用户裁定：3s/8s 太短，默认 20s；后二次裁定 20s→60s；env 可调，且 curl 的 -m 与 run_command 超时同源。"""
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
    assert "-m 60 " in (sb3.calls[-1])      # 脏值回落默认，不炸


def test_probe_failure_is_reported_not_raised():
    ok, msg, url = asyncio.run(cloud_worker._probe_sandbox_egress(
        _Sandbox(boom="connection reset"), {"GRAPE_SERVER_URL": "http://x:8080"}))
    assert not ok and "connection reset" in msg and url.endswith("/api/health")

    ok2, msg2, _ = asyncio.run(cloud_worker._probe_sandbox_egress(_Sandbox(), {}))
    assert not ok2 and "unavailable" in msg2


def test_create_loop_tries_candidates_and_caches_winner():
    """接线断言：建箱循环必须真的「按候选试 + 探针 + 缓存胜者」（只测纯函数会漏接线）。"""
    src = open(cloud_worker.__file__, encoding="utf-8").read()
    assert "_sandbox_server_candidates(_ctx.provider_id, task)" in src
    assert "_probe_sandbox_egress(_sandbox, _env_try)" in src
    assert "_write_sandbox_server_cache(_ctx.provider_id, _winner)" in src
    assert "CLOUD_WORKER_SANDBOX_SERVER_TRY" in src


def test_env_int_dirty_value_falls_back(monkeypatch):
    """F2: a dirty CLOUD_WORKER_SANDBOX_SERVER_TRY must not crash task building
    (there is no candidate fallback out of a ValueError)."""
    _env(monkeypatch, CLOUD_WORKER_SANDBOX_SERVER_TRY="auto")
    assert cloud_worker._env_int("CLOUD_WORKER_SANDBOX_SERVER_TRY", 2) == 2
    _env(monkeypatch, CLOUD_WORKER_SANDBOX_SERVER_TRY="")
    assert cloud_worker._env_int("CLOUD_WORKER_SANDBOX_SERVER_TRY", 2) == 2
    _env(monkeypatch, CLOUD_WORKER_SANDBOX_SERVER_TRY="3")
    assert cloud_worker._env_int("CLOUD_WORKER_SANDBOX_SERVER_TRY", 2) == 3


def test_server_enqueue_carries_sandbox_server_url_hint():
    """服务端提示必须随任务落库（列在 _TASK_COLUMNS 里，claim 侧才带得出去）。"""
    from src.domains.runtime.engine import service
    assert "sandbox_server_url" in service._TASK_COLUMNS
    src = open(service.__file__, encoding="utf-8").read()
    assert '"sandbox_server_url": _sandbox_server_hint' in src
    assert "get_server_base_url as _gsbu" in src

# ---- [三面基址归一 2026-12-07 第一刀] 胜者回流 ----

def test_sandbox_base_is_private_shapes():
    """回环/RFC1918 判定：私有网形态 True；域名/公网 IP/脏值 False。"""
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
    """回环/RFC1918 三面基址归一为胜者；公网域名/显式合法值不动；溯源可读。"""
    env = {
        "GRAPE_VCS_BASE_URL": "http://127.0.0.1:8080",
        "GRAPE_ISSUE_BASE_URL": "http://192.0.2.85:8080",
        "GRAPE_A2A_BASE_URL": "https://a2a.grapedev.cn",   # 显式合法：不动
        "GRAPE_BASE_URL_SOURCES": "{}",
    }
    cloud_worker._normalize_service_base_env_to_winner(env, "http://93.184.216.34:8080")
    assert env["GRAPE_VCS_BASE_URL"] == "http://93.184.216.34:8080"
    assert env["GRAPE_ISSUE_BASE_URL"] == "http://93.184.216.34:8080"
    assert env["GRAPE_A2A_BASE_URL"] == "https://a2a.grapedev.cn"  # 不动
    import json as _j
    sources = _j.loads(env["GRAPE_BASE_URL_SOURCES"])
    assert sources["GRAPE_VCS_BASE_URL"].startswith("sandbox_winner_normalized")
    assert sources["GRAPE_ISSUE_BASE_URL"].startswith("sandbox_winner_normalized")
    assert "GRAPE_A2A_BASE_URL" not in sources


def test_normalize_grape_server_url_to_winner_event275():
    """[event #275 根治] GRAPE_SERVER_URL/RUNTIME_SERVER_URL 的内网值必须同刀归一。

    实案：三面基址已归一为 EIP 而 GRAPE_SERVER_URL 仍是 worker 内网
    CLOUD_WORKER_SERVER_URL（私有网形态）——CLI 主基址打内网地址，沙箱内
    每次调用整段超时，STALL 600s 重派循环。公网值不动。
    """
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

    # 公网/显式合法值：零改动
    env2 = {"GRAPE_SERVER_URL": "http://93.184.216.34:8080"}
    cloud_worker._normalize_service_base_env_to_winner(env2, "http://198.51.100.7:8080")
    assert env2["GRAPE_SERVER_URL"] == "http://93.184.216.34:8080"


def test_normalize_service_base_env_to_winner_noop_without_winner():
    """无胜者（探针失败路径）零改动。"""
    env = {"GRAPE_VCS_BASE_URL": "http://127.0.0.1:8080"}
    out = cloud_worker._normalize_service_base_env_to_winner(env, "")
    assert out["GRAPE_VCS_BASE_URL"] == "http://127.0.0.1:8080"


def test_create_loop_normalizes_service_base_env_after_winner():
    """接线断言：建箱循环胜出后必须调用归一（只测纯函数会漏接线）。"""
    src = open(cloud_worker.__file__, encoding="utf-8").read()
    assert "_normalize_service_base_env_to_winner(env, _winner)" in src


# ---- [devbox e2e 2026-12-24] provider 声明的回连地址被丢弃/读错层 ----

def test_candidate_reads_normalized_top_level_provider_hint(monkeypatch):
    """normalize_db_config 拍平后的 provider 行（顶层 sandbox_server_url）必须进候选。

    实案：DB/provider 配了可达隧道，worker 只读 nested extra_config → 候选里只剩
    环境变量(stale/不可达)与旧 cache，任务稳定 egress_blocked。
    """
    _env(monkeypatch, CLOUD_WORKER_SANDBOX_SERVER_URL=None,
         CLOUD_WORKER_SERVER_URL="http://internal.test:8080", RUNTIME_SERVER_URL=None)
    monkeypatch.setattr(cloud_worker, "_provider_configs",
                        {7: {"platform": "devbox",
                             "sandbox_server_url": "http://declared.test/grape"}},
                        raising=False)
    cands = cloud_worker._sandbox_server_candidates(7)
    assert "http://declared.test/grape" in cands
    # provider 级声明优先于 worker 内部地址（与 nested 形态同一序位）
    assert cands.index("http://declared.test/grape") < cands.index("http://internal.test:8080")


def test_provider_adapters_keep_sandbox_server_url_hint():
    """devbox / cubesandbox 的字段白名单必须保留 provider 级 sandbox_server_url。

    实案日志：[devbox] unknown field 'sandbox_server_url' in db config, discarding
    ——配置层丢字段后，worker 连「有这个候选」都不知道。
    """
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
    """探测语义是可达性：-k 防自签误判；--connect-timeout 快速落到下一候选；
    失败时保留 curl rc/错误文本（SDK 抛异常只剩 status 28 的教训）。
    """
    sb = _Sandbox("http_code=000\ncurl: (28) Connection timed out\n rc=28", )
    ok, msg, url = asyncio.run(cloud_worker._probe_sandbox_egress(
        sb, {"GRAPE_SERVER_URL": "https://203.0.113.10:8443"}))
    assert not ok and "rc=28" in msg and url.endswith("/api/health")
    cmd = sb.calls[-1]
    assert "-skS" in cmd  # -k: 自签/私网证书不误判为不可达；-S 保留错误文本
    assert "--connect-timeout 8" in cmd
    assert "http_code=" in cmd

    # 自签但网络可达：-k 之下 200 必须判通过
    sb2 = _Sandbox("http_code=200\n rc=0")
    ok2, msg2, _ = asyncio.run(cloud_worker._probe_sandbox_egress(
        sb2, {"GRAPE_SERVER_URL": "https://203.0.113.10:8443"}))
    assert ok2 and "200" in msg2
