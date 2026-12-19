"""Issue #7535：GSB 客户端候选治理 / 超时预算 / 服务级熔断.

覆盖：
- 有其它候选时本地回退地址不进轮转；
- 连接期失败的候选被摘除且后续调用不再请求它（TTL 到期先探测再放回）；
- 全部候选读超时后单次调用总耗时 ≤ 总预算，单候选 ≤ 单候选上限；
- 服务级熔断 open / 半开 / 闭合，打开期间保留原异常类型；
- 候选全失败只输出一条事件级日志；候选全在摘除期内同样落一条，并抛末次传输失败的类型。
"""

from __future__ import annotations

import logging
import time

import httpx
import pytest

from src.kernel import session_manager
from src.kernel.gsb import client as client_mod
from src.kernel.gsb import registry
from src.kernel.gsb.client import GsbClient


class _FakeResponse:
    status_code = 200

    def raise_for_status(self):
        return None

    def json(self):
        return {"ok": True}


def _reset_registry() -> None:
    registry._ensure_table()
    with session_manager.db_lock:
        c = session_manager.db.cursor()
        c.execute("DELETE FROM gsb_service_registry")
        session_manager.db.commit()


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    for _k in (
        "GRAPE_MODE",
        "GRAPE_GSB_BASE_URL",
        "GRAPE_PROVIDER_MODE",
        "GRAPE_GSB_NAMESPACE",
        "GRAPE_MGMT_URL",
        "GRAPE_RUNTIME_URL",
        "GRAPE_INSIGHT_URL",
        "GRAPE_EVENT_URL",
    ):
        monkeypatch.delenv(_k, raising=False)
    _reset_registry()
    client_mod.reset_instance_cache()
    client_mod.reset_candidate_state()
    yield
    _reset_registry()
    client_mod.reset_instance_cache()
    client_mod.reset_candidate_state()


class _RecordingHTTP:
    """按 URL 前缀决定抛错；记录每次请求的 URL 与 timeout。"""

    def __init__(self, errors: dict[str, Exception] | None = None):
        self.errors = errors or {}
        self.calls: list[str] = []
        self.timeouts: list[float] = []

    def request(self, method, url, headers=None, **kwargs):
        self.calls.append(url)
        self.timeouts.append(kwargs.get("timeout"))
        for marker, exc in self.errors.items():
            if marker in url:
                raise exc
        return _FakeResponse()


# ---------- 候选治理 ----------


def test_local_fallback_excluded_when_other_candidate_is_configured(monkeypatch):
    """四进程部署下本机没监听 insight 时，回退地址不得进入轮转。"""
    monkeypatch.setenv("GRAPE_INSIGHT_URL", "http://static:38084")
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: False)

    assert GsbClient("insight", caller_name="mgmt")._candidates() == ["http://static:38084"]


def test_local_fallback_kept_when_it_is_the_only_candidate(monkeypatch):
    """单进程 legacy：没有任何 env/注册表候选时回退地址照常可用，不做探测。"""
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: False)

    assert GsbClient("insight", caller_name="mgmt")._candidates() == ["http://127.0.0.1:38084"]


def test_local_fallback_kept_when_probe_says_reachable(monkeypatch):
    monkeypatch.setenv("GRAPE_INSIGHT_URL", "http://static:38084")
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: True)

    assert GsbClient("insight", caller_name="mgmt")._candidates() == [
        "http://static:38084",
        "http://127.0.0.1:38084",
    ]


def test_connect_error_candidate_dropped_for_later_calls(monkeypatch):
    """连接期失败 = 请求没到服务端，地址直接摘除，后续调用不再打它。"""
    monkeypatch.setenv("GRAPE_INSIGHT_URL", "http://dead-host:38084")
    monkeypatch.setattr(client_mod, "list_instances", lambda name: [
        {"base_url": "http://alive-host:38084", "alive": True, "instance": ""}
    ])
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: False)
    http = _RecordingHTTP({"dead-host": httpx.ConnectError("connection refused")})

    first = GsbClient("insight", caller_name="mgmt")
    first._http = http
    assert first.get("/internal/dashboard/overview") == {"ok": True}
    assert http.calls == [
        "http://dead-host:38084/internal/dashboard/overview",
        "http://alive-host:38084/internal/dashboard/overview",
    ]

    second = GsbClient("insight", caller_name="mgmt")   # 新实例仍记得这个地址是死的
    second._http = http
    assert second.get("/internal/dashboard/overview") == {"ok": True}
    assert http.calls[2:] == ["http://alive-host:38084/internal/dashboard/overview"]


def test_dropped_candidate_returns_after_ttl_probe(monkeypatch):
    """摘除是 TTL 的：到期后探测可达就放回轮转。"""
    monkeypatch.setenv("GRAPE_INSIGHT_URL", "http://dead-host:38084")
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: False)
    monkeypatch.setattr(client_mod, "_CANDIDATE_TTL", 0.01)
    client_mod._mark_candidate_down("http://dead-host:38084")
    assert client_mod._candidate_usable("http://dead-host:38084") is False

    time.sleep(0.02)                                           # 摘除到期
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: True)
    assert client_mod._candidate_usable("http://dead-host:38084") is True


# ---------- 超时预算 ----------


def test_total_budget_bounds_call_across_all_read_timeouts(monkeypatch):
    """N 个候选全读超时：总耗时 ≤ 预算，单候选 ≤ 单候选上限。"""
    monkeypatch.setenv("GRAPE_INSIGHT_URL", "http://a:38084")
    monkeypatch.setattr(GsbClient, "_registry_urls",
                        lambda self: ["http://b:38084", "http://c:38084", "http://d:38084"])
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: False)
    monkeypatch.setattr(client_mod, "_TOTAL_BUDGET", 0.4)
    monkeypatch.setattr(client_mod, "_CANDIDATE_TIMEOUT", 0.15)

    class _SlowHTTP:
        calls: list[str] = []
        timeouts: list[float] = []

        def request(self, method, url, headers=None, **kwargs):
            self.calls.append(url)
            self.timeouts.append(kwargs["timeout"])
            time.sleep(kwargs["timeout"])
            raise httpx.ReadTimeout("read timed out")

    http = _SlowHTTP()
    client = GsbClient("insight", caller_name="mgmt")
    client._http = http

    started = time.monotonic()
    with pytest.raises(httpx.ReadTimeout):
        client.get("/internal/dashboard/overview")
    elapsed = time.monotonic() - started

    assert elapsed <= 0.4 + 0.1          # 总预算 + 调度容差
    assert len(http.calls) < 4           # 预算耗尽后不再切候选
    assert all(t <= 0.15 + 1e-6 for t in http.timeouts)


def test_per_method_timeout_still_caps_the_budget(monkeypatch):
    monkeypatch.setenv("GRAPE_INSIGHT_URL", "http://a:38084")
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: False)
    http = _RecordingHTTP()
    client = GsbClient("insight", caller_name="mgmt")
    client._http = http

    with client.with_timeout(0.2):
        assert client.get("/internal/dashboard/overview") == {"ok": True}
    # 单候选上限被 per-method 预算进一步收窄：尝试的 timeout 不超过 0.2s
    assert len(http.timeouts) == 1
    assert http.timeouts[0] <= 0.2


# ---------- 熔断 ----------


def _connect_error_client(monkeypatch, http):
    monkeypatch.setenv("GRAPE_RUNTIME_URL", "http://dead:38083")
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: False)
    client = GsbClient("runtime", caller_name="mgmt")
    client._http = http
    return client


def test_breaker_opens_and_fast_fails_with_same_exception_type(monkeypatch):
    monkeypatch.setattr(client_mod, "_BREAKER_THRESHOLD", 2)
    monkeypatch.setattr(client_mod, "_BREAKER_COOLDOWN", 30.0)

    class _DeadHTTP:
        calls: list[str] = []

        def request(self, method, url, headers=None, **kwargs):
            self.calls.append(url)
            raise httpx.ConnectError("connection refused")

    http = _DeadHTTP()
    client = _connect_error_client(monkeypatch, http)

    for _ in range(2):
        with pytest.raises(httpx.ConnectError):
            client.get("/internal/runtimes")
    attempted = len(http.calls)

    with pytest.raises(httpx.ConnectError):        # 打开期间：同类型异常、无网络请求
        client.get("/internal/runtimes")
    assert len(http.calls) == attempted


def test_breaker_half_open_allows_one_probe_and_closes(monkeypatch):
    monkeypatch.setattr(client_mod, "_BREAKER_THRESHOLD", 1)
    monkeypatch.setattr(client_mod, "_BREAKER_COOLDOWN", 0.01)
    monkeypatch.setattr(client_mod, "_CANDIDATE_TTL", 0)    # 隔离候选摘除：只看熔断三态
    state = {"fail": True}

    class _FlakyHTTP:
        calls: list[str] = []

        def request(self, method, url, headers=None, **kwargs):
            self.calls.append(url)
            if state["fail"]:
                raise httpx.ConnectError("connection refused")
            return _FakeResponse()

    http = _FlakyHTTP()
    client = _connect_error_client(monkeypatch, http)

    with pytest.raises(httpx.ConnectError):
        client.get("/internal/runtimes")
    time.sleep(0.02)                                # 冷却结束 → 半开

    state["fail"] = False
    assert client.get("/internal/runtimes") == {"ok": True}
    assert client_mod._breaker_check("runtime") == (True, None, False)    # 已闭合


# ---------- 事件级日志 ----------


def test_candidates_exhausted_emits_single_event_log(monkeypatch, caplog):
    monkeypatch.setenv("GRAPE_INSIGHT_URL", "http://a:38084")
    monkeypatch.setattr(GsbClient, "_registry_urls", lambda self: ["http://b:38084"])
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: False)
    http = _RecordingHTTP({
        "a:38084": httpx.ReadTimeout("read timed out"),
        "b:38084": httpx.ConnectError("refused"),
    })
    client = GsbClient("insight", caller_name="mgmt")
    client._http = http

    with caplog.at_level(logging.ERROR, logger="devops-bot"):
        with pytest.raises(httpx.ConnectError):
            client.get("/internal/dashboard/overview")

    events = [r.getMessage() for r in caplog.records if "GSB candidates exhausted" in r.getMessage()]
    assert len(events) == 1
    assert "http://a:38084:ReadTimeout" in events[0]
    assert "http://b:38084:ConnectError" in events[0]


def test_all_candidates_suppressed_raises_last_transport_error(monkeypatch, caplog):
    """全部候选都在摘除期内：一次尝试都没有，仍要落事件级日志且不换成泛化异常。"""
    # 环境候选与回退地址同为一台：摘除后它不能再以回退身份被追加回来。
    monkeypatch.setenv("GRAPE_INSIGHT_URL", "http://127.0.0.1:38084")
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: False)
    http = _RecordingHTTP({"127.0.0.1:38084": httpx.ConnectError("refused")})

    first = GsbClient("insight", caller_name="mgmt")
    first._http = http
    with pytest.raises(httpx.ConnectError):
        first.get("/internal/dashboard/overview")

    second = GsbClient("insight", caller_name="mgmt")   # 新实例，摘除表仍生效
    second._http = http
    with caplog.at_level(logging.ERROR, logger="devops-bot"):
        with pytest.raises(httpx.ConnectError):
            second.get("/internal/dashboard/overview")

    assert len(http.calls) == 1           # 第二次一次都没打
    events = [r.getMessage() for r in caplog.records if "GSB candidates suppressed" in r.getMessage()]
    assert len(events) == 1
    assert "http://127.0.0.1:38084:ConnectError" in events[0]


def test_unreachable_fallback_stays_suppressed_after_configured_candidate_dropped(monkeypatch, caplog):
    """已配置候选全被摘除后，不可达的本机回退不得重新进入轮转，且仍出现在事件级日志里。"""
    monkeypatch.setenv("GRAPE_INSIGHT_URL", "http://dead-host:38084")
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: False)
    http = _RecordingHTTP({"dead-host": httpx.ConnectError("refused")})

    first = GsbClient("insight", caller_name="mgmt")
    first._http = http
    with pytest.raises(httpx.ConnectError):
        first.get("/internal/dashboard/overview")
    assert http.calls == ["http://dead-host:38084/internal/dashboard/overview"]

    second = GsbClient("insight", caller_name="mgmt")
    second._http = http
    with caplog.at_level(logging.ERROR, logger="devops-bot"):
        with pytest.raises(httpx.ConnectError):
            second.get("/internal/dashboard/overview")

    assert len(http.calls) == 1
    events = [r.getMessage() for r in caplog.records if "GSB candidates suppressed" in r.getMessage()]
    assert len(events) == 1
    assert "http://dead-host:38084:ConnectError" in events[0]
    assert "http://127.0.0.1:38084:probe_failed" in events[0]


def test_exhausted_log_lists_candidates_that_were_never_attempted(monkeypatch, caplog):
    """混合路径：试过而失败的候选与被摘除的候选连同各自原因一并落进同一条日志。"""
    monkeypatch.setenv("GRAPE_INSIGHT_URL", "http://a:38084")
    monkeypatch.setattr(
        GsbClient, "_registry_urls",
        lambda self: ["http://b:38084", "http://c:38084"],
    )
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: False)
    client_mod._mark_candidate_down("http://b:38084", "ConnectError")
    http = _RecordingHTTP({
        "a:38084": httpx.ReadTimeout("read timed out"),
        "c:38084": httpx.ConnectError("refused"),
    })
    client = GsbClient("insight", caller_name="mgmt")
    client._http = http

    with caplog.at_level(logging.ERROR, logger="devops-bot"):
        with pytest.raises(httpx.ConnectError):
            client.get("/internal/dashboard/overview")

    events = [r.getMessage() for r in caplog.records if "GSB candidates exhausted" in r.getMessage()]
    assert len(events) == 1
    assert "http://a:38084:ReadTimeout" in events[0]
    assert "http://c:38084:ConnectError" in events[0]
    assert "http://b:38084:ConnectError" in events[0]


def test_half_open_probe_released_when_no_candidate_is_attempted(monkeypatch, caplog):
    """半开试探取得后一次尝试都没发生：试探权必须交还，否则熔断此后永久拒绝。"""
    monkeypatch.setattr(client_mod, "_BREAKER_THRESHOLD", 1)
    monkeypatch.setattr(client_mod, "_BREAKER_COOLDOWN", 0.01)
    monkeypatch.setenv("GRAPE_RUNTIME_URL", "http://dead:38083")
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: False)

    class _DeadHTTP:
        calls: list[str] = []

        def request(self, method, url, headers=None, **kwargs):
            self.calls.append(url)
            raise httpx.ConnectError("connection refused")

    http = _DeadHTTP()
    client = GsbClient("runtime", caller_name="mgmt")
    client._http = http
    with pytest.raises(httpx.ConnectError):
        client.get("/internal/runtimes")              # 打开熔断并摘除唯一候选
    time.sleep(0.02)                                  # 冷却结束 → 下一次调用取得半开试探

    with caplog.at_level(logging.ERROR, logger="devops-bot"):
        with pytest.raises(httpx.ConnectError):        # 零次尝试，仍抛末次传输失败的类型
            client.get("/internal/runtimes")
    assert len(http.calls) == 1
    assert client_mod._BREAKER["runtime"]["probe"] is False

    time.sleep(0.02)
    assert client_mod._breaker_check("runtime")[0] is True     # 冷却后仍可再试探，不再永久拒绝


def test_half_open_probe_released_on_non_transport_error(monkeypatch):
    """半开调用中途抛非传输异常：试探权同样交还，不留在 True。"""
    monkeypatch.setattr(client_mod, "_BREAKER_THRESHOLD", 1)
    monkeypatch.setattr(client_mod, "_BREAKER_COOLDOWN", 0.01)
    monkeypatch.setattr(client_mod, "_CANDIDATE_TTL", 0)    # 候选不被摘除，半开后仍会被尝试
    monkeypatch.setenv("GRAPE_RUNTIME_URL", "http://dead:38083")
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: False)

    class _BrokenHTTP:
        def __init__(self):
            self.fail = True

        def request(self, method, url, headers=None, **kwargs):
            if self.fail:
                raise httpx.ConnectError("connection refused")
            raise ValueError("bad request building")

    http = _BrokenHTTP()
    client = GsbClient("runtime", caller_name="mgmt")
    client._http = http
    with pytest.raises(httpx.ConnectError):
        client.get("/internal/runtimes")
    time.sleep(0.02)                                  # 冷却结束 → 半开

    http.fail = False
    with pytest.raises(ValueError):
        client.get("/internal/runtimes")
    assert client_mod._BREAKER["runtime"]["probe"] is False
