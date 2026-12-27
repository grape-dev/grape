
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




def test_local_fallback_excluded_when_other_candidate_is_configured(monkeypatch):
    monkeypatch.setenv("GRAPE_INSIGHT_URL", "http://static:38084")
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: False)

    assert GsbClient("insight", caller_name="mgmt")._candidates() == ["http://static:38084"]


def test_local_fallback_kept_when_it_is_the_only_candidate(monkeypatch):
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

    second = GsbClient("insight", caller_name="mgmt")
    second._http = http
    assert second.get("/internal/dashboard/overview") == {"ok": True}
    assert http.calls[2:] == ["http://alive-host:38084/internal/dashboard/overview"]


def test_dropped_candidate_returns_after_ttl_probe(monkeypatch):
    monkeypatch.setenv("GRAPE_INSIGHT_URL", "http://dead-host:38084")
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: False)
    monkeypatch.setattr(client_mod, "_CANDIDATE_TTL", 0.01)
    client_mod._mark_candidate_down("http://dead-host:38084")
    assert client_mod._candidate_usable("http://dead-host:38084") is False

    time.sleep(0.02)
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: True)
    assert client_mod._candidate_usable("http://dead-host:38084") is True




def test_total_budget_bounds_call_across_all_read_timeouts(monkeypatch):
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

    assert elapsed <= 0.4 + 0.1
    assert len(http.calls) < 4
    assert all(t <= 0.15 + 1e-6 for t in http.timeouts)


def test_per_method_timeout_still_caps_the_budget(monkeypatch):
    monkeypatch.setenv("GRAPE_INSIGHT_URL", "http://a:38084")
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: False)
    http = _RecordingHTTP()
    client = GsbClient("insight", caller_name="mgmt")
    client._http = http

    with client.with_timeout(0.2):
        assert client.get("/internal/dashboard/overview") == {"ok": True}
    assert len(http.timeouts) == 1
    assert http.timeouts[0] <= 0.2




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

    with pytest.raises(httpx.ConnectError):
        client.get("/internal/runtimes")
    assert len(http.calls) == attempted


def test_breaker_half_open_allows_one_probe_and_closes(monkeypatch):
    monkeypatch.setattr(client_mod, "_BREAKER_THRESHOLD", 1)
    monkeypatch.setattr(client_mod, "_BREAKER_COOLDOWN", 0.01)
    monkeypatch.setattr(client_mod, "_CANDIDATE_TTL", 0)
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
    time.sleep(0.02)

    state["fail"] = False
    assert client.get("/internal/runtimes") == {"ok": True}
    assert client_mod._breaker_check("runtime") == (True, None, False)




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
    monkeypatch.setenv("GRAPE_INSIGHT_URL", "http://127.0.0.1:38084")
    monkeypatch.setattr(client_mod, "_probe_reachable", lambda *a, **k: False)
    http = _RecordingHTTP({"127.0.0.1:38084": httpx.ConnectError("refused")})

    first = GsbClient("insight", caller_name="mgmt")
    first._http = http
    with pytest.raises(httpx.ConnectError):
        first.get("/internal/dashboard/overview")

    second = GsbClient("insight", caller_name="mgmt")
    second._http = http
    with caplog.at_level(logging.ERROR, logger="devops-bot"):
        with pytest.raises(httpx.ConnectError):
            second.get("/internal/dashboard/overview")

    assert len(http.calls) == 1
    events = [r.getMessage() for r in caplog.records if "GSB candidates suppressed" in r.getMessage()]
    assert len(events) == 1
    assert "http://127.0.0.1:38084:ConnectError" in events[0]


def test_unreachable_fallback_stays_suppressed_after_configured_candidate_dropped(monkeypatch, caplog):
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
        client.get("/internal/runtimes")
    time.sleep(0.02)

    with caplog.at_level(logging.ERROR, logger="devops-bot"):
        with pytest.raises(httpx.ConnectError):
            client.get("/internal/runtimes")
    assert len(http.calls) == 1
    assert client_mod._BREAKER["runtime"]["probe"] is False

    time.sleep(0.02)
    assert client_mod._breaker_check("runtime")[0] is True


def test_half_open_probe_released_on_non_transport_error(monkeypatch):
    monkeypatch.setattr(client_mod, "_BREAKER_THRESHOLD", 1)
    monkeypatch.setattr(client_mod, "_BREAKER_COOLDOWN", 0.01)
    monkeypatch.setattr(client_mod, "_CANDIDATE_TTL", 0)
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
    time.sleep(0.02)

    http.fail = False
    with pytest.raises(ValueError):
        client.get("/internal/runtimes")
    assert client_mod._BREAKER["runtime"]["probe"] is False
