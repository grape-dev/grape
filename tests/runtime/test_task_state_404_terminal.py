import asyncio
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine.client import (
    TASK_NOT_FOUND,
    RuntimeClient,
)

TASK_SCOPED_404 = '{"detail":"not found"}'
ROUTE_MISSING_404 = '{"detail":"Not Found"}'


@pytest.fixture(autouse=True)
def _isolated_uid_file(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_WORKER_UID_FILE", str(tmp_path / "uids.json"))


def _client():
    return RuntimeClient("http://server", "rta_tok")


def _stub_request(client, monkeypatch, *, returns=None, error=None):
    async def _fake(method, path, body=None, retries=4, error_sink=None, session=None):
        if error is not None:
            if error_sink is not None:
                error_sink.clear()
                error_sink.update(error)
            client.last_http_error = dict(error)
            return None
        return returns
    monkeypatch.setattr(client, "_request", _fake)


def test_task_scoped_404_maps_to_not_found(monkeypatch):
    c = _client()
    _stub_request(c, monkeypatch, error={"status": 404, "text": TASK_SCOPED_404})
    assert asyncio.run(c.get_task_state("t_abc")) == TASK_NOT_FOUND


def test_route_missing_404_stays_unknown(monkeypatch):
    c = _client()
    _stub_request(c, monkeypatch, error={"status": 404, "text": ROUTE_MISSING_404})
    assert asyncio.run(c.get_task_state("t_abc")) == ""


def test_blank_404_stays_unknown(monkeypatch):
    c = _client()
    _stub_request(c, monkeypatch, error={"status": 404, "text": ""})
    assert asyncio.run(c.get_task_state("t_abc")) == ""


def test_truncated_non_json_task_scoped_404_is_terminal(monkeypatch):
    c = _client()
    _stub_request(c, monkeypatch, error={"status": 404, "text": '{"detail": "not found"'})
    assert asyncio.run(c.get_task_state("t_abc")) == TASK_NOT_FOUND


def test_non_json_route_missing_404_stays_unknown(monkeypatch):
    c = _client()
    _stub_request(c, monkeypatch, error={"status": 404, "text": '{"detail": "Not Found"'})
    assert asyncio.run(c.get_task_state("t_abc")) == ""


def test_network_error_stays_unknown(monkeypatch):
    c = _client()
    _stub_request(c, monkeypatch, error={"status": 0, "text": "retries exhausted"})
    assert asyncio.run(c.get_task_state("t_abc")) == ""


def test_running_state_passthrough(monkeypatch):
    c = _client()
    _stub_request(c, monkeypatch, returns={"status": "running"})
    assert asyncio.run(c.get_task_state("t_abc")) == "running"


def test_report_messages_stops_on_task_scoped_404(monkeypatch):
    c = _client()
    _stub_request(c, monkeypatch, error={"status": 404, "text": TASK_SCOPED_404})
    assert asyncio.run(c.report_messages("t_abc", [{"type": "log", "data": "x"}])) is None


def test_report_messages_keeps_retry_on_network_error(monkeypatch):
    c = _client()
    _stub_request(c, monkeypatch, error={"status": 0, "text": "retries exhausted"})
    assert asyncio.run(c.report_messages("t_abc", [{"type": "log", "data": "x"}])) == {}


def test_report_messages_stops_when_state_says_terminal(monkeypatch):
    c = _client()
    calls = []

    async def _fake(method, path, body=None, retries=4, error_sink=None, session=None):
        calls.append(path)
        if path.endswith("/messages"):
            if error_sink is not None:
                error_sink.update({"status": 404, "text": ROUTE_MISSING_404})
            return None
        return {"status": "completed"}

    monkeypatch.setattr(c, "_request", _fake)
    assert asyncio.run(c.report_messages("t_abc", [{"type": "log", "data": "x"}])) is None
    assert any(p.endswith("/state") for p in calls)


def _in_tuple_members(src: str, key: str | None = None) -> set[str]:
    import ast

    members: set[str] = set()
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, ast.Compare):
            continue
        if key is not None and (
            not isinstance(node.left, ast.Name) or node.left.id != key
        ):
            continue
        for op, comp in zip(node.ops, node.comparators):
            if isinstance(op, ast.In) and isinstance(comp, ast.Tuple):
                for e in comp.elts:
                    if isinstance(e, ast.Constant) and isinstance(e.value, str):
                        members.add(e.value)
                    elif isinstance(e, ast.Name):
                        members.add(e.id)
    return members


def test_watchdogs_treat_not_found_as_terminal():
    from src.domains.runtime.engine import agent as agent_mod

    with open(agent_mod.__file__, encoding="utf-8") as fh:
        src = fh.read()
    assert "not_found" in _in_tuple_members(src, "_zstate")
    assert "not_found" in _in_tuple_members(src, "_state")


def test_cloud_worker_uses_task_not_found_constant():
    from src.domains.runtime.engine import cloud_worker as cw_mod

    with open(cw_mod.__file__, encoding="utf-8") as fh:
        src = fh.read()
    assert "TASK_NOT_FOUND" in _in_tuple_members(src), \
        "cloud_worker 心跳未消费 TASK_NOT_FOUND 常量"


def test_task_access_deny_body_matches_client_judgement():
    import json as _json

    from fastapi import HTTPException

    from src.domains.runtime import task_access

    with pytest.raises(HTTPException) as ei:
        task_access._deny("t_abc", 7, "cross_runtime")
    exc = ei.value
    assert exc.status_code == 404
    assert RuntimeClient._is_task_scoped_404(404, _json.dumps({"detail": exc.detail})) is True
    assert RuntimeClient._is_task_scoped_404(404, _json.dumps({"detail": "Not Found"})) is False
