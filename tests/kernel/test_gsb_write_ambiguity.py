from __future__ import annotations

import time

import httpx
import pytest

from src.kernel.gsb.client import GsbClient, reset_candidate_state
from src.kernel.gsb import metrics as gm


@pytest.fixture(autouse=True)
def _isolated_client_state():
    reset_candidate_state()
    yield
    reset_candidate_state()


def _ok_response():
    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True}

    return FakeResponse()


class _RaisingHTTP:

    def __init__(self, raise_times: int = 999):
        self.raise_times = raise_times
        self.calls: list[str] = []
        self.headers: list[dict] = []

    def request(self, method, url, headers=None, **kwargs):
        self.calls.append(url)
        self.headers.append(dict(headers or {}))
        if len(self.calls) <= self.raise_times:
            raise httpx.ReadTimeout("read timed out")
        return _ok_response()


def _client(monkeypatch, http):
    client = GsbClient("runtime", caller_name="master")
    client._http = http
    monkeypatch.setattr(
        client, "_partition_candidates",
        lambda: (["http://a:38083", "http://b:38083"], []))
    return client


def test_idempotent_post_read_failovers_on_read_timeout(monkeypatch):
    http = _RaisingHTTP(raise_times=1)
    client = _client(monkeypatch, http)
    assert client.post("/internal/events/status-counts", json_data={}, idempotent=True) == {"ok": True}
    assert http.calls == ["http://a:38083/internal/events/status-counts",
                          "http://b:38083/internal/events/status-counts"]


def test_ambiguous_write_counts_and_raises_with_reconcile_clue(monkeypatch):
    http = _RaisingHTTP(raise_times=999)
    client = _client(monkeypatch, http)
    seen: list[dict] = []
    monkeypatch.setattr(
        "src.kernel.gsb.client._gsb_metrics.observe_write_ambiguous",
        lambda **kw: seen.append(kw))
    with pytest.raises(httpx.ReadTimeout) as ei:
        client.post("/internal/issues/x/state", json_data={})
    assert http.calls == ["http://a:38083/internal/issues/x/state"]
    assert seen and seen[0]["err"] == "ReadTimeout"
    assert seen[0]["path"] == "/internal/issues/x/state"
    exc = ei.value
    assert getattr(exc, "gsb_write_ambiguous", False) is True
    assert exc.gsb_path == "/internal/issues/x/state"
    assert exc.gsb_instance == "a:38083"
    assert exc.gsb_method == "POST"
    assert isinstance(exc.gsb_write_ambiguous_at, float)


def test_snapshot_counts_only_events_inside_window(monkeypatch):
    gm._WRITE_AMBIGUOUS_EVENTS.clear()
    now = time.time()
    gm._WRITE_AMBIGUOUS_EVENTS.append((now - 1200.0, "old"))
    gm._WRITE_AMBIGUOUS_EVENTS.append((now - 300.0, "a"))
    gm._WRITE_AMBIGUOUS_EVENTS.append((now - 200.0, "a"))
    gm._WRITE_AMBIGUOUS_EVENTS.append((now - 100.0, "b"))

    snap = gm.write_ambiguous_snapshot()
    assert snap["total"] == 3
    assert snap["instances"] == 2
    assert snap["by_instance"] == {"a": 2, "b": 1}

    narrow = gm.write_ambiguous_snapshot(window_seconds=150.0)
    assert narrow["total"] == 1 and narrow["by_instance"] == {"b": 1}


def test_snapshot_readable_without_prometheus_install(monkeypatch):
    gm._WRITE_AMBIGUOUS_EVENTS.clear()
    monkeypatch.setattr(gm, "_WRITE_AMBIGUOUS", None)
    gm.observe_write_ambiguous(service="event", path="/internal/events/search",
                               instance="i1", err="ReadTimeout", method="POST")
    snap = gm.write_ambiguous_snapshot()
    assert snap["total"] == 1 and snap["instances"] == 1


def test_write_ambiguous_metric_isolated_from_remote_timeout(monkeypatch):
    from prometheus_client import CollectorRegistry

    reg = CollectorRegistry()
    monkeypatch.setattr(gm, "_CLIENT_REQUESTS", None)
    monkeypatch.setattr(gm, "_CLIENT_DURATION", None)
    monkeypatch.setattr(gm, "_WRITE_AMBIGUOUS", None)
    gm._WRITE_AMBIGUOUS_EVENTS.clear()
    gm.install(reg)

    gm.observe(target="event", caller="master", method="POST",
               status="remote_timeout", seconds=0.1, instance="i1")
    gm.observe_write_ambiguous(service="event", path="/internal/events/search",
                               instance="i1", err="ReadTimeout", method="POST")

    assert reg.get_sample_value(
        "grape_gsb_client_requests_total",
        {"target": "event", "caller": "master", "method": "POST",
         "status": "remote_timeout", "instance": "i1"}) == 1
    assert reg.get_sample_value(
        "gsb_write_ambiguous_total",
        {"service": "event", "path": "/internal/events/search",
         "gsb_instance": "i1", "err": "ReadTimeout", "method": "POST"}) == 1
    assert reg.get_sample_value(
        "gsb_write_ambiguous_total",
        {"service": "event", "path": "/internal/events/search",
         "gsb_instance": "i1", "err": "remote_timeout", "method": "POST"}) is None
