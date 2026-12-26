
from __future__ import annotations

import json
import threading

import pytest

from src.domains.runtime import llm_broker_settings as s
from src.domains.runtime.routes.llm_proxy import (
    _llm_api_endpoint_allowed as allowed,
    _TASK_ENDPOINTS,
    _release_task_endpoints,
    _task_endpoint_extra,
)



def test_validate_none_keeps_current():
    assert s.validate_allowed_endpoints(None) is None


def test_validate_empty_clears_to_code_floor():
    assert s.validate_allowed_endpoints("") == ""
    assert s.validate_allowed_endpoints([]) == ""


def test_validate_accepts_readonly_endpoints():
    out = s.validate_allowed_endpoints(json.dumps(
        ["GET models/config", "POST chat/completions"]))
    items = json.loads(out)
    assert "GET models/config" in items and "POST chat/completions" in items


def test_validate_rejects_management_surfaces():
    for ep in ["GET files", "POST uploads", "GET organization/members",
               "POST fine_tuning/jobs", "GET billing/usage", "GET admin/api_keys",
               "DELETE files/x", "PUT models/x",
               "POST threads", "POST assistants", "POST evals",
               "GET threads/thread_1", "POST assistants/a1/runs"]:
        with pytest.raises(ValueError):
            s.validate_allowed_endpoints(json.dumps([ep])), ep


def test_proxy_extra_rejects_unallowlisted_families():
    for ep in ["threads", "assistants", "evals", "files"]:
        assert allowed(ep, "POST", extra=[("POST", ep)]) is False, ep
        assert allowed(ep, "GET", extra=[("GET", ep)]) is False, ep
    assert allowed("models/config", "GET", extra=[("GET", "models/config")]) is True
    assert allowed("chat/completions", "POST",
                   extra=[("POST", "chat/completions")]) is True


def test_validate_rejects_malformed():
    with pytest.raises(ValueError):
        s.validate_allowed_endpoints("not json")
    with pytest.raises(ValueError):
        s.validate_allowed_endpoints(json.dumps(["GETMODEL"]))
    for ep in ("GET models/../files", "GET models/%2e%2e/files", "GET models//files"):
        with pytest.raises(ValueError):
            s.validate_allowed_endpoints(json.dumps([ep]))



def test_extra_appends_but_floor_unchanged():
    extra = [("GET", "models/config"), ("POST", "moderations")]
    assert allowed("chat/completions", "POST") is True
    assert allowed("models", "GET") is True
    assert allowed("models/config", "GET", extra=extra) is True
    assert allowed("v1/models/config", "GET", extra=extra) is True
    assert allowed("models/config/deep/x", "GET", extra=extra) is True
    assert allowed("models/config", "POST", extra=extra) is False
    assert allowed("files", "GET", extra=extra) is False



async def test_task_snapshot_fetched_once(monkeypatch):
    calls = []
    def _fake_settings():
        calls.append(1)
        return {"allowed_endpoints": json.dumps(["GET models/config"])}
    import src.domains.runtime.llm_broker_settings as _s
    monkeypatch.setattr(_s, "get_settings", _fake_settings)
    import src.domains.runtime.routes.llm_proxy as lp
    monkeypatch.setattr(lp, "_TASK_ENDPOINTS", {})
    monkeypatch.setattr(lp, "_TASK_ENDPOINTS_EXP", {})
    monkeypatch.setattr(lp, "_dataplane_is_external", lambda: False)
    from src.domains.runtime.routes.llm_proxy import _task_endpoint_extra, _release_task_endpoints

    e1 = await _task_endpoint_extra("t-snap")
    e2 = await _task_endpoint_extra("t-snap")
    assert e1 == e2 == [("GET", "models/config")], (e1, calls)
    assert len(calls) == 1, "任务期内只取一次（快照语义）"
    lp._TASK_STREAMS.clear()
    e3 = await _task_endpoint_extra("t-snap")
    assert e3 == e1 and len(calls) == 1
    _release_task_endpoints("t-snap")
    assert "t-snap" not in lp._TASK_ENDPOINTS
    await _task_endpoint_extra("t-snap")
    assert len(calls) == 2


async def test_external_cache_hit_pins_snapshot_without_db(monkeypatch):
    import hashlib
    import httpx as _hx
    import src.domains.runtime.routes.llm_proxy as lp

    monkeypatch.setattr(lp, "_TASK_ENDPOINTS", {})
    monkeypatch.setattr(lp, "_TASK_ENDPOINTS_EXP", {})
    monkeypatch.setattr(lp, "_CTRL_CACHE", lp.OrderedDict())
    monkeypatch.setattr(lp, "_dataplane_is_external", lambda: True)
    monkeypatch.setenv("GRAPE_LLM_BROKER_CONTROL_URL", "http://ctrl-x")
    calls = {"n": 0}

    class _Resp:
        status_code = 200
        def json(self):
            return {"ok": True, "task_id": "t-ext", "_LLM_API_KEY": "sk-x",
                    "_LLM_BASE_URL": "https://api.deepseek.com/v1",
                    "llm_cred_meta": {},
                    "allowed_endpoints": [["GET", "models/config"]]}

    class _Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, *a, **k):
            calls["n"] += 1
            return _Resp()

    monkeypatch.setattr(_hx, "AsyncClient", _Client)
    out1 = await lp._resolve_token_via_control_plane("tok-ext")
    assert out1["task_id"] == "t-ext" and calls["n"] == 1
    assert await lp._task_endpoint_extra("t-ext") == [("GET", "models/config")]
    lp._release_task_endpoints("t-ext")
    import src.domains.runtime.llm_broker_settings as _s

    def _db_must_not_be_called(*a, **k):
        raise AssertionError("external dataplane must not read settings DB")
    monkeypatch.setattr(_s, "get_settings", _db_must_not_be_called)
    out2 = await lp._resolve_token_via_control_plane("tok-ext")
    assert out2["_LLM_API_KEY"] == "sk-x" and calls["n"] == 1
    assert await lp._task_endpoint_extra("t-ext") == [("GET", "models/config")]


async def test_external_missing_snapshot_never_reads_settings_db(monkeypatch):
    import src.domains.runtime.routes.llm_proxy as lp
    import src.domains.runtime.llm_broker_settings as _s

    monkeypatch.setattr(lp, "_TASK_ENDPOINTS", {})
    monkeypatch.setattr(lp, "_TASK_ENDPOINTS_EXP", {})
    monkeypatch.setattr(lp, "_dataplane_is_external", lambda: True)

    def _db_must_not_be_called(*a, **k):
        raise AssertionError("external dataplane must not read settings DB")
    monkeypatch.setattr(_s, "get_settings", _db_must_not_be_called)
    assert await lp._task_endpoint_extra("t-missing") == []



def test_update_settings_roundtrip_endpoint(monkeypatch):
    import sqlite3
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    lock = threading.Lock()
    monkeypatch.setattr("src.kernel.owner_db.db_pair", lambda d: (conn, lock),
                        raising=False)
    monkeypatch.setattr(s, "_cache", (0, None))
    s.ensure_table()
    s.update_settings("off", "", "tester", allowed_endpoints='["GET models/config"]')
    got = s.get_settings(force=True)
    assert json.loads(got["allowed_endpoints"]) == ["GET models/config"]
    s.update_settings("off", "", "tester")
    assert s.get_settings(force=True)["allowed_endpoints"]
    s.update_settings("off", "", "tester", allowed_endpoints="")
    assert s.get_settings(force=True)["allowed_endpoints"] == ""



@pytest.mark.parametrize("ep", [
    "GET models\x00files",
    "GET %66iles",
    "GET files%2f",
    "GET models/\\x00",
    "GET %2e%2e/%2e%2e/admin",
])
def test_validate_rejects_encoded_or_nul_paths(ep):
    with pytest.raises(ValueError):
        s.validate_allowed_endpoints(json.dumps([ep]))


def test_proxy_and_settings_share_segment_normalization():
    from src.domains.runtime.llm_broker_settings import safe_path_segments
    for ep in ("models\x00files", "%2e%2e/files", "models//x", "models/./x"):
        with pytest.raises(ValueError):
            s.validate_allowed_endpoints(json.dumps([f"GET {ep}"]))
        assert safe_path_segments(ep) is None
    assert safe_path_segments("models/config") == ["models", "config"]
    s.validate_allowed_endpoints(json.dumps(["GET models/config"]))
