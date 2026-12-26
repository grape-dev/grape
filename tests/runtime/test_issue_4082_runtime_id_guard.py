
import asyncio
import hashlib
import json
import os

from unittest.mock import AsyncMock

import pytest

from src.domains.runtime.engine import runtime_id_guard as guard


@pytest.fixture(autouse=True)
def _isolate_worker_uid_store(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPE_WORKER_UID_FILE", str(tmp_path / "worker-engine-uids.json"))



def test_parse_runtime_id_accepts_only_positive_int():
    assert guard.parse_runtime_id(12) == 12
    assert guard.parse_runtime_id("12") == 12
    assert guard.parse_runtime_id(" 12 ") == 12
    for bad in (0, -3, "-3", "0", "abc", "", None, True, False, 1.5, "1.5"):
        assert guard.parse_runtime_id(bad) is None, f"{bad!r} 应判非法"
    assert guard.is_valid_runtime_id("7") is True
    assert guard.is_valid_runtime_id(0) is False


def test_missing_runtime_id_error_is_structured():
    err = guard.missing_runtime_id_error(0, host="h-1", context="claim")
    assert err.code == "RUNTIME_ID_MISSING"
    detail = err.to_dict()
    assert detail["code"] == "RUNTIME_ID_MISSING"
    assert detail["host"] == "h-1"
    assert detail["runtime_id"] == "0"
    assert detail["context"] == "claim"
    assert "positive integer" in detail["message"]



def _client():
    from fastapi.testclient import TestClient
    from src.api.main import app
    return TestClient(app)


@pytest.mark.parametrize("bad", ["0", "abc", "-1", "1.5", "00"])
def test_invalid_runtime_id_returns_400(bad):
    r = _client().get(f"/api/runtime/runtimes/{bad}/tags")
    assert r.status_code == 400, f"{bad}: {r.status_code} {r.text}"
    body = r.json()
    assert body["code"] == 400
    assert body["error"] == "invalid runtime_id"
    assert bad in str(body.get("runtime_id", ""))


def test_valid_runtime_id_still_hits_credential_auth():
    r = _client().get("/api/runtime/runtimes/12345/tags")
    assert r.status_code == 401, r.text


def test_invalid_runtime_id_guard_covers_view_router():
    r = _client().get("/api/runtime/runtimes/abc/role-tags")
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "invalid runtime_id"



def _mk_client(monkeypatch=None):
    from src.domains.runtime.engine.client import RuntimeClient
    return RuntimeClient(server="http://unit.invalid", token="rta_unit_test")


def test_probe_tags_id_missing_sends_no_http(monkeypatch):
    c = _mk_client()

    async def _boom(*a, **kw):
        raise AssertionError("非法 runtime_id 不得发出任何 HTTP 请求")

    monkeypatch.setattr(c, "_request_raw", _boom)
    for bad in (0, "abc", None):
        tags, reason = asyncio.run(c.probe_tags(bad))
        assert tags == []
        assert reason == "id_missing"


def test_probe_tags_reasons(monkeypatch):
    c = _mk_client()
    calls = []

    async def _fake(method, path, body=None, retries=1, **kw):
        calls.append(path)
        return fake_status.pop(0)

    fake_status = [
        (200, {"tags": ["coding"]}, "{}"),
        (200, {"tags": []}, "{}"),
        (401, {"detail": "revoked"}, "revoked"),
        (404, {"detail": "runtime gone"}, "gone"),
    ]
    monkeypatch.setattr(c, "_request_raw", _fake)

    assert asyncio.run(c.probe_tags(9)) == (["coding"], "")
    assert asyncio.run(c.probe_tags(9)) == ([], "no_tags")
    assert asyncio.run(c.probe_tags(9)) == ([], "unauthorized")
    assert asyncio.run(c.probe_tags(9)) == ([], "not_found")
    assert calls and all("runtimes/9/tags" in p for p in calls)


def test_probe_tags_401_does_not_kill_worker(monkeypatch):
    c = _mk_client()

    async def _fake(method, path, body=None, retries=1, **kw):
        return 401, {"detail": "x"}, "x"

    monkeypatch.setattr(c, "_request_raw", _fake)
    tags, reason = asyncio.run(c.probe_tags(9))
    assert tags == [] and reason == "unauthorized"


def test_register_drops_invalid_ids_and_treats_as_failure(monkeypatch, caplog):
    c = _mk_client()

    async def _fake_request(method, path, body=None, retries=4, **kw):
        return {"runtimes": [{"id": 0, "name": "coding"},
                             {"id": None, "name": "qa"},
                             {"id": "abc", "name": "vod"}],
                "probe_url": "http://p"}

    monkeypatch.setattr(c, "_request", _fake_request)
    with caplog.at_level("WARNING"):
        ids, probe = asyncio.run(c.register([{"name": "coding", "installed": True}]))
    assert ids == []
    assert probe == "http://p"
    assert "RUNTIME_ID_MISSING" in caplog.text


def test_register_keeps_valid_ids(monkeypatch):
    c = _mk_client()

    async def _fake_request(method, path, body=None, retries=4, **kw):
        return {"runtimes": [{"id": 7, "name": "coding"}], "probe_url": ""}

    monkeypatch.setattr(c, "_request", _fake_request)
    ids, _probe = asyncio.run(c.register([{"name": "coding", "installed": True}]))
    assert ids == [7]


def test_heartbeat_filters_invalid_ids(monkeypatch):
    c = _mk_client()
    sent = []

    async def _fake_raw(method, path, body=None, retries=1, **kw):
        sent.append((path, body))
        return 200, {"status": "ok"}, "{}"

    async def _fake_req(method, path, body=None, retries=4, **kw):
        sent.append((path, body))
        return {"status": "ok"}

    async def _hb_session():
        return object()

    monkeypatch.setattr(c, "_request_raw", _fake_raw)
    monkeypatch.setattr(c, "_request", _fake_req)
    monkeypatch.setattr(c, "_heartbeat_session", _hb_session)

    asyncio.run(c.heartbeat([0, 5, "abc", -1]))
    assert sent, "应发送一次心跳"
    assert sent[0][1]["runtime_ids"] == [5]

    sent.clear()
    assert asyncio.run(c.heartbeat([0, None])) is None
    assert sent == [], "全部非法 id 时不得发心跳"


def test_claim_guard_blocks_invalid_id(monkeypatch):
    c = _mk_client()

    async def _boom(*a, **kw):
        raise AssertionError("非法 runtime_id 不得发出 claim 请求")

    monkeypatch.setattr(c, "_request", _boom)
    monkeypatch.setattr(c, "_request_raw", _boom)

    with pytest.raises(guard.RuntimeIdMissingError):
        asyncio.run(c.claim(0))
    with pytest.raises(guard.RuntimeIdMissingError):
        asyncio.run(c.claim_by_tag("abc", "coding"))



def test_probe_failure_reporter_emits_after_threshold():
    emitted = []
    rep = guard.ProbeFailureReporter(threshold=3, emit_every=3,
                                     sink=lambda payload: emitted.append(payload) or True,
                                     host="h-1", scene="s-1")
    assert [rep.observe("no_tags") for _ in range(3)] == [False, False, True]
    assert rep.observe("no_tags") is False
    assert rep.observe("no_tags") is False
    assert rep.observe("no_tags") is True
    assert rep.observe("") is False
    assert [rep.observe("id_missing") for _ in range(3)] == [False, False, True]
    assert emitted[0]["reason"] == "no_tags"
    assert emitted[-1]["reason"] == "id_missing"
    assert emitted[-1]["host"] == "h-1"
    assert emitted[-1]["scene"] == "s-1"


def test_probe_failure_logging_is_throttled(caplog):
    from src.domains.runtime.engine import agent as agent_mod

    rep = guard.ProbeFailureReporter(threshold=3, emit_every=3, sink=lambda p: True, host="h-2")
    with caplog.at_level("INFO"):
        assert agent_mod._handle_tags_probe_result(rep, 9, "unauthorized") is False
        first = caplog.text.count("unauthorized")
        assert first >= 1
        caplog.clear()
        assert agent_mod._handle_tags_probe_result(rep, 9, "unauthorized") is False
        assert caplog.text == ""
        assert agent_mod._handle_tags_probe_result(rep, 9, "unauthorized") is False
        assert "3 times in a row" in caplog.text
        caplog.clear()
        assert agent_mod._handle_tags_probe_result(rep, 9, "unauthorized") is False
        assert caplog.text == ""
        assert agent_mod._handle_tags_probe_result(rep, 9, "") is False
        assert "recovered" in caplog.text


def test_handle_tags_probe_result_flags_id_missing():
    from src.domains.runtime.engine import agent as agent_mod

    rep = guard.ProbeFailureReporter(threshold=99, sink=lambda p: True, host="h-3")
    assert agent_mod._handle_tags_probe_result(rep, 1, "no_tags") is False
    assert agent_mod._handle_tags_probe_result(rep, 1, "not_found") is False
    assert agent_mod._handle_tags_probe_result(rep, 0, "id_missing") is True


def test_signal_sink_posts_to_master(monkeypatch, tmp_path):
    posted = []

    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _urlopen(req, timeout=None):
        posted.append((req.full_url, req.headers.get("Authorization"), req.data))
        return _Resp()

    monkeypatch.setattr(guard.urllib.request, "urlopen", _urlopen)
    sink = guard.tag_probe_signal_sink(base_url="http://master", token="rta_x",
                                       config_dir=tmp_path, timeout=1)
    assert sink({"reason": "id_missing", "host": "h-1"}) is True
    assert posted and posted[0][0] == "http://master" + guard.SIGNAL_PATH
    assert posted[0][1] == "Bearer rta_x"

    def _dead(req, timeout=None):
        raise OSError("connection refused")

    monkeypatch.setattr(guard.urllib.request, "urlopen", _dead)
    assert sink({"reason": "unauthorized", "host": "h-2"}) is False
    assert (tmp_path / guard.FALLBACK_FILE).exists()



_RTA_TOKEN = "rta_test_4082_probe_signal"


def _seed_credential():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE name='probe-signal-test-4082'")
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status)"
            " VALUES (?,?,?, 'global', 'tester', 'active')",
            (hashlib.sha256(_RTA_TOKEN.encode()).hexdigest(),
             "probe-signal-test-4082", "probe-signal-dev"))
        db.commit()


def test_probe_failure_signal_endpoint_records_metric():
    from src.domains.insight.observability import (RUNTIME_TAGS_PROBE_FAILURES,
                                                   RUNTIME_TAGS_PROBE_FAILURES_METRIC,
                                                   registry)
    from prometheus_client import generate_latest
    _seed_credential()
    client = _client()
    headers = {"Authorization": f"Bearer {_RTA_TOKEN}"}

    before = RUNTIME_TAGS_PROBE_FAILURES.labels(host="dev-1", reason="id_missing")._value.get()
    r = client.post(guard.SIGNAL_PATH,
                    json={"host": "dev-1", "reason": "id_missing", "runtime_id": "0",
                          "detail": "RUNTIME_ID_MISSING"},
                    headers=headers)
    assert r.status_code == 200, r.text
    after = RUNTIME_TAGS_PROBE_FAILURES.labels(host="dev-1", reason="id_missing")._value.get()
    assert after == before + 1

    text = generate_latest(registry).decode("utf-8")
    assert f'{RUNTIME_TAGS_PROBE_FAILURES_METRIC}{{host="dev-1",reason="id_missing"}}' in text

    _unknown_before = RUNTIME_TAGS_PROBE_FAILURES.labels(host="dev-1", reason="unknown")._value.get()
    r_unknown = client.post(guard.SIGNAL_PATH, json={"host": "dev-1", "reason": "bogus"},
                            headers=headers)
    assert r_unknown.status_code == 200, r_unknown.text
    assert RUNTIME_TAGS_PROBE_FAILURES.labels(host="dev-1", reason="unknown")._value.get() \
        == _unknown_before + 1
    r_noauth = client.post(guard.SIGNAL_PATH, json={"host": "dev-1", "reason": "no_tags"})
    assert r_noauth.status_code == 401


def test_unknown_reason_counts_as_unknown_not_dropped():
    from src.domains.insight.observability import (RUNTIME_TAGS_PROBE_FAILURES,
                                                   record_runtime_tags_probe_failure)
    before = RUNTIME_TAGS_PROBE_FAILURES.labels(host="h-x", reason="unknown")._value.get()
    record_runtime_tags_probe_failure("h-x", "not_a_reason")
    assert RUNTIME_TAGS_PROBE_FAILURES.labels(host="h-x", reason="unknown")._value.get() == before + 1


def _alerts_rules():
    import yaml
    path = os.path.join(os.path.dirname(__file__), "..", "..", "deploy", "alerts.yml")
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)["groups"][0]["rules"]


def test_alerts_yml_has_runtime_tags_probe_rule():
    from src.domains.insight.observability import RUNTIME_TAGS_PROBE_FAILURES_METRIC
    rule = next((r for r in _alerts_rules()
                 if r.get("alert") == "GrapeRuntimeTagsProbeFailing"), None)
    assert rule is not None, "deploy/alerts.yml 缺少 GrapeRuntimeTagsProbeFailing 规则"
    assert RUNTIME_TAGS_PROBE_FAILURES_METRIC in rule["expr"]
    assert "host" in rule["expr"] and "reason" in rule["expr"]
    assert "increase(" in rule["expr"]
    assert rule["labels"]["severity"] in ("warning", "critical")
    annotations = " ".join(str(v) for v in (rule.get("annotations") or {}).values())
    assert "id_missing" in annotations and "no_tags" in annotations



def test_probe_reporters_are_isolated_per_rid():
    from src.domains.runtime.engine import agent as agent_mod

    emitted = []
    reporters = {}

    def _make():
        return guard.ProbeFailureReporter(
            threshold=3, emit_every=3, host="h-multi",
            sink=lambda p: emitted.append(p) or True)

    for _ in range(3):
        agent_mod._handle_tags_probe_result(
            agent_mod.tags_probe_reporter_for(reporters, 11, make=_make), 11, "no_tags")
        agent_mod._handle_tags_probe_result(
            agent_mod.tags_probe_reporter_for(reporters, 22, make=_make), 22, "")

    assert [p["reason"] for p in emitted] == ["no_tags"], \
        "多引擎交替时失败引擎必须仍能达到阈值并上报"
    assert reporters[11].consecutive == 3
    assert reporters[22].consecutive == 0 and reporters[22].emitted == 0
    assert emitted[0]["runtime_id"] == "11"


def test_two_engines_with_different_reasons_both_alert():
    from src.domains.runtime.engine import agent as agent_mod

    emitted = []
    reporters = {}

    def _make():
        return guard.ProbeFailureReporter(threshold=2, emit_every=2, host="h-multi2",
                                          sink=lambda p: emitted.append(p) or True)

    for _ in range(2):
        for rid, reason in ((11, "no_tags"), (22, "unauthorized"), (33, "")):
            agent_mod._handle_tags_probe_result(
                agent_mod.tags_probe_reporter_for(reporters, rid, make=_make), rid, reason)

    assert sorted((p["reason"], p["runtime_id"]) for p in emitted) == \
        [("no_tags", "11"), ("unauthorized", "22")]


def test_prune_reporters_drops_stale_rids_and_keeps_live_counts():
    from src.domains.runtime.engine import agent as agent_mod

    reporters = {}

    def _make():
        return guard.ProbeFailureReporter(threshold=9, sink=lambda p: True, host="h-prune")

    rep11 = agent_mod.tags_probe_reporter_for(reporters, 11, make=_make)
    rep11.observe("no_tags")
    rep11.observe("no_tags")
    agent_mod.tags_probe_reporter_for(reporters, 22, make=_make)

    assert agent_mod.prune_tags_probe_reporters(reporters, [11, 44]) == [22]
    assert set(reporters) == {11}
    assert reporters[11].consecutive == 2



def test_non_contract_reason_counted_as_other_and_logged_once(caplog):
    emitted = []
    rep = guard.ProbeFailureReporter(threshold=2, emit_every=2, host="h-other",
                                     sink=lambda p: emitted.append(p) or True)
    with caplog.at_level("WARNING"):
        assert rep.observe("http_403") is False
        assert "http_403" in caplog.text
        caplog.clear()
        assert rep.observe("http_403") is True
        assert caplog.text == ""
    assert guard.OTHER_REASON == "other"
    assert emitted[0]["reason"] == "other"
    assert emitted[0]["raw_reason"] == "http_403"


def test_network_reason_logged_but_not_counted(caplog):
    rep = guard.ProbeFailureReporter(threshold=2, sink=lambda p: True, host="h-net")
    with caplog.at_level("INFO"):
        assert rep.observe("network") is False
        assert "network" in caplog.text
        caplog.clear()
        assert rep.observe("network") is False
        assert caplog.text == ""
    assert rep.consecutive == 0



def test_register_keeps_valid_ids_when_some_are_invalid(monkeypatch, caplog):
    c = _mk_client()

    async def _fake_request(method, path, body=None, retries=4, **kw):
        return {"runtimes": [{"id": 7, "name": "coding"},
                             {"id": 0, "name": "qa"},
                             {"id": "abc", "name": "vod"}],
                "probe_url": "http://p"}

    monkeypatch.setattr(c, "_request", _fake_request)
    with caplog.at_level("WARNING"):
        ids, probe = asyncio.run(c.register([{"name": "coding", "installed": True}]))
    assert ids == [7]
    assert probe == "http://p"
    assert "RUNTIME_ID_MISSING" in caplog.text
    assert c.last_register_invalid_ids == ["0", "abc"]


def test_reregister_cycle_schedules_retry_on_partial_ids():
    from src.domains.runtime.engine import agent as agent_mod

    class _C:
        last_register_detail = []
        last_register_invalid_ids = ["0"]

    async def _fake_rereg(client, installed, device_name, cli_version=""):
        return [7], {7: "coding"}, installed

    state = asyncio.run(agent_mod._reregister_cycle(
        _C(), [{"name": "coding", "installed": True}], "dev",
        now=1600.0, last_reregister=1000.0, last_fast_scan=1000.0,
        reregister_interval=300, fast_interval=15,
        reregister_fn=_fake_rereg, probe_fn=lambda *a, **k: None))

    assert state["runtime_ids"] == [7]
    assert state["partial_invalid_ids"] == ["0"]
    assert 0 < agent_mod._PARTIAL_ID_REREGISTER_BACKOFF < 300
    assert state["last_reregister"] == 1600.0 - 300 + agent_mod._PARTIAL_ID_REREGISTER_BACKOFF


def test_run_loop_wires_per_rid_tags_probe_reporters(monkeypatch):
    from src.domains.runtime.engine import agent as agent_mod

    calls = []
    dict_ids = []

    def _spy(reporters, rid, *, scene="", make=None):
        calls.append(rid)
        dict_ids.append(id(reporters))
        rep = reporters.get(rid)
        if rep is None:
            rep = guard.ProbeFailureReporter(threshold=10 ** 6, sink=lambda p: True,
                                             host="h-loop")
            reporters[rid] = rep
        return rep

    monkeypatch.setattr(agent_mod, "tags_probe_reporter_for", _spy)
    monkeypatch.setattr(agent_mod, "_start_worker_probe", lambda: None)

    async def _probe(rid):
        return ([], "no_tags") if rid == 11 else (["tag-a"], "")

    client = AsyncMock()
    client.probe_tags.side_effect = _probe
    client.claim_by_tag.return_value = None
    client.claim.return_value = None
    client.heartbeat.return_value = {"status": "ok", "cancelled_tasks": []}

    async def _drive():
        t = asyncio.ensure_future(agent_mod._run_loop(
            client, [11, 22], poll_interval=0.01, heartbeat_interval=0.05,
            max_concurrent=4, engine_by_rid={11: "coding-dev", 22: "qa-dev"}))
        await asyncio.sleep(0.2)
        t.cancel()
        try:
            await t
        except (asyncio.CancelledError, Exception):
            pass

    asyncio.run(_drive())
    assert 11 in calls and 22 in calls, "loop 必须对每个 rid 分别取专属 reporter"
    assert len(set(dict_ids)) == 1, "同一 loop 内应共用一份 reporters 字典（按 rid 隔离）"



def test_startup_engine_by_rid_pairs_by_name_when_ids_shorter():
    from src.domains.runtime.engine import agent as agent_mod

    class _C:
        last_register_detail = [{"id": 7, "name": "qa"}, {"id": 0, "name": "bad"},
                                {"id": 8, "name": "coding"}]

    installed = [{"name": "coding", "installed": True},
                 {"name": "qa", "installed": True}]
    engine_by_rid = agent_mod._engine_by_rid_from_register(_C(), [7, 8], installed, "dev")
    assert "qa" in engine_by_rid[7]
    assert "coding" in engine_by_rid[8]


def test_startup_engine_by_rid_falls_back_to_position_without_detail():
    from src.domains.runtime.engine import agent as agent_mod

    class _C:
        last_register_detail = None

    installed = [{"name": "coding"}, {"name": "qa"}]
    engine_by_rid = agent_mod._engine_by_rid_from_register(_C(), [7, 8], installed, "dev")
    assert "coding" in engine_by_rid[7]
    assert "qa" in engine_by_rid[8]



def test_cloud_worker_startup_pairs_by_name_and_logs_partial(caplog):
    from src.domains.runtime.engine import cloud_worker as cw

    class _C:
        last_register_detail = [{"id": 7, "name": "qa"}, {"id": 0, "name": "bad"},
                                {"id": 8, "name": "coding"}]
        last_register_invalid_ids = ["0"]

    runtimes = [{"name": "coding", "installed": True},
                {"name": "qa", "installed": True}]
    with caplog.at_level("WARNING"):
        engine_by_rid = cw._startup_engine_by_rid(_C(), [7, 8], runtimes, "dev")
    assert "qa" in engine_by_rid[7]
    assert "coding" in engine_by_rid[8]
    assert "invalid runtime id" in caplog.text
