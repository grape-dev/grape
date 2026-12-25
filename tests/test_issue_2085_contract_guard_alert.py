import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.domains.runtime.engine import contract_guard as guard


def _full_schema(version: str = "2.2.0") -> dict:
    paths = {}
    for g in guard.REQUIRED_PATH_PREFIXES:
        paths[f"{g}ping"] = {"get": {}}
    for i in range(max(0, guard.DEFAULT_MIN_ENDPOINTS - len(paths))):
        paths[f"/api/x{i}"] = {"get": {}}
    return {"info": {"title": "Agentic DevOps API", "version": version}, "paths": paths}


def _runtime_only_schema() -> dict:
    return {
        "info": {"title": "Agentic DevOps API", "version": "2.2.0"},
        "paths": {f"/api/runtime/ep{i}": {"post": {}} for i in range(54)},
    }



def test_guard_emits_degraded_signal_to_injected_sink(tmp_path):
    d = tmp_path / "grape"
    d.mkdir()
    (d / "openapi-2.2.0.json").write_text(json.dumps(_runtime_only_schema()), encoding="utf-8")
    signals = []
    out = guard.run_startup_check(config_dir=d, base_url="http://s",
                                  fetch=lambda url: _full_schema(), log=lambda m: None,
                                  alert_sink=signals.append)
    assert out["status"] == "rebuilt"
    assert [s["outcome"] for s in signals] == ["degraded"]
    assert "runtime-only" in signals[0]["detail"]


def test_guard_emits_rebuild_failed_signal_separately(tmp_path):
    d = tmp_path / "grape"
    d.mkdir()
    (d / "openapi-2.2.0.json").write_text(json.dumps(_runtime_only_schema()), encoding="utf-8")
    signals = []

    def _boom(url):
        raise OSError("connection refused")

    out = guard.run_startup_check(config_dir=d, base_url="http://s", fetch=_boom,
                                  log=lambda m: None, alert_sink=signals.append)
    assert out["status"] == "failed"
    assert [s["outcome"] for s in signals] == ["degraded", "rebuild_failed"]
    assert "connection refused" in signals[1]["detail"]


def test_guard_no_signal_when_cache_healthy(tmp_path):
    d = tmp_path / "grape"
    d.mkdir()
    (d / "openapi-2.2.0.json").write_text(json.dumps(_full_schema()), encoding="utf-8")
    signals = []
    out = guard.run_startup_check(config_dir=d, fetch=lambda url: _full_schema(),
                                  log=lambda m: None, alert_sink=signals.append)
    assert out["status"] == "ok"
    assert signals == []


def test_guard_default_no_sink_keeps_behavior(tmp_path):
    d = tmp_path / "grape"
    d.mkdir()
    (d / "openapi-2.2.0.json").write_text(json.dumps(_runtime_only_schema()), encoding="utf-8")
    out = guard.run_startup_check(config_dir=d, base_url="http://s",
                                  fetch=lambda url: _full_schema(), log=lambda m: None)
    assert out["status"] == "rebuilt"
    assert out["action"] == "rebuild"


def test_sink_error_never_breaks_startup(tmp_path):
    d = tmp_path / "grape"
    d.mkdir()
    (d / "openapi-2.2.0.json").write_text(json.dumps(_runtime_only_schema()), encoding="utf-8")

    def _bad_sink(signal):
        raise RuntimeError("alert sink exploded")

    warnings = []
    out = guard.run_startup_check(config_dir=d, base_url="http://s",
                                  fetch=lambda url: _full_schema(),
                                  log=warnings.append, alert_sink=_bad_sink)
    assert out["status"] == "rebuilt"
    assert any("alert" in w for w in warnings)


def test_guard_alert_outcomes_cover_both_failure_kinds():
    assert guard.ALERT_OUTCOMES == ("degraded", "rebuild_failed")



def test_record_contract_guard_failure_exposes_prometheus_metric():
    from prometheus_client import generate_latest
    from src.domains.insight.observability import (CONTRACT_GUARD_FAILURES_METRIC,
                                   CONTRACT_GUARD_OUTCOMES, record_contract_guard_failure,
                                   registry)
    assert CONTRACT_GUARD_FAILURES_METRIC == "grape_contract_guard_failures_total"
    record_contract_guard_failure("degraded", "endpoint count 54 < full baseline 261")
    record_contract_guard_failure("rebuild_failed", "fetch failed: connection refused")
    text = generate_latest(registry).decode("utf-8")
    assert f"{CONTRACT_GUARD_FAILURES_METRIC}{{outcome=\"degraded\"}}" in text
    assert f"{CONTRACT_GUARD_FAILURES_METRIC}{{outcome=\"rebuild_failed\"}}" in text


def test_guard_outcomes_match_observability_vocabulary():
    from src.domains.insight.observability import CONTRACT_GUARD_OUTCOMES
    assert guard.ALERT_OUTCOMES == CONTRACT_GUARD_OUTCOMES



class _Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _PostProbe:

    def __init__(self, fail=False):
        self.requests = []
        self.fail = fail

    def __call__(self, req, timeout=None):
        self.requests.append((req.full_url, req.headers, req.data, timeout))
        if self.fail:
            raise OSError("dead address: connection refused")
        return _Resp()


def test_sink_ships_signal_to_master(monkeypatch, tmp_path):
    probe = _PostProbe()
    monkeypatch.setattr(guard.urllib.request, "urlopen", probe)
    d = tmp_path / "grape"
    d.mkdir()
    (d / "openapi-2.2.0.json").write_text(json.dumps(_runtime_only_schema()), encoding="utf-8")
    out = guard.run_startup_check(config_dir=d, base_url="http://s",
                                  fetch=lambda url: _full_schema(), log=lambda m: None,
                                  alert_sink=guard.http_alert_sink(base_url="http://s",
                                                                   token="rta_probe", config_dir=d))
    assert out["status"] == "rebuilt"
    assert len(probe.requests) == 1
    url, headers, data, _timeout = probe.requests[0]
    assert url == f"http://s{guard.ALERT_SIGNAL_PATH}"
    assert headers.get("Authorization") == "Bearer rta_probe"
    payload = json.loads(data.decode("utf-8"))
    assert payload["outcome"] == "degraded"
    assert not (d / guard.ALERT_FALLBACK_FILE).exists()


def test_sink_falls_back_to_local_file_on_dead_address(monkeypatch, tmp_path):
    probe = _PostProbe(fail=True)
    monkeypatch.setattr(guard.urllib.request, "urlopen", probe)
    monkeypatch.setenv(guard.FETCH_TIMEOUT_ENV, "0.1")
    d = tmp_path / "grape"
    d.mkdir()
    (d / "openapi-2.2.0.json").write_text(json.dumps(_runtime_only_schema()), encoding="utf-8")

    def _boom(url):
        raise OSError("connection refused")

    warnings = []
    out = guard.run_startup_check(config_dir=d, base_url="http://s", fetch=_boom,
                                  log=warnings.append,
                                  alert_sink=guard.http_alert_sink(base_url="http://s",
                                                                   token="rta_probe", config_dir=d))
    assert out["status"] == "failed"
    lines = [json.loads(x) for x in
             (d / guard.ALERT_FALLBACK_FILE).read_text(encoding="utf-8").splitlines() if x]
    assert [s["outcome"] for s in lines] == ["degraded", "rebuild_failed"]
    assert all(s.get("fallback") == "alert-sink-unreachable" for s in lines)
    assert any("fell back" in w for w in warnings)


def test_sink_without_token_falls_back_without_network(monkeypatch, tmp_path):
    probe = _PostProbe()
    monkeypatch.setattr(guard.urllib.request, "urlopen", probe)
    monkeypatch.delenv("RUNTIME_TOKEN", raising=False)
    d = tmp_path / "grape"
    d.mkdir()
    (d / "openapi-2.2.0.json").write_text(json.dumps(_runtime_only_schema()), encoding="utf-8")
    out = guard.run_startup_check(config_dir=d, base_url="http://s",
                                  fetch=lambda url: _full_schema(), log=lambda m: None,
                                  alert_sink=guard.http_alert_sink(base_url="http://s",
                                                                   token="", config_dir=d))
    assert out["status"] == "rebuilt"
    assert probe.requests == []
    assert (d / guard.ALERT_FALLBACK_FILE).exists()



_GUARD_TOKEN = "rta_test_2085_guard_signal"


def _seed_guard_credential():
    import hashlib
    from src.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE name='guard-signal-test-2085'")
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status)"
            " VALUES (?,?,?, 'global', 'tester', 'active')",
            (hashlib.sha256(_GUARD_TOKEN.encode()).hexdigest(),
             "guard-signal-test-2085", "guard-signal-dev"))
        db.commit()


def test_contract_guard_signal_endpoint_records_metric():
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.domains.insight.observability import CONTRACT_GUARD_FAILURES
    _seed_guard_credential()
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {_GUARD_TOKEN}"}

    before = CONTRACT_GUARD_FAILURES.labels(outcome="degraded")._value.get()
    r = client.post(guard.ALERT_SIGNAL_PATH,
                    json={"outcome": "degraded", "detail": "endpoint count 54 < baseline",
                          "host": "dev-1", "pid": 42, "ts": 1.0},
                    headers=headers)
    assert r.status_code == 200, r.text
    assert r.json().get("status") == "ok"
    after = CONTRACT_GUARD_FAILURES.labels(outcome="degraded")._value.get()
    assert after == before + 1

    r_bad = client.post(guard.ALERT_SIGNAL_PATH, json={"outcome": "bogus"}, headers=headers)
    assert r_bad.status_code == 400
    r_noauth = client.post(guard.ALERT_SIGNAL_PATH, json={"outcome": "degraded"})
    assert r_noauth.status_code == 401


def test_preflight_wires_alert_sink(monkeypatch, tmp_path):
    sink_payloads = []

    def _fake_factory(**kw):
        def _sink(payload):
            sink_payloads.append(payload)
            return True
        return _sink

    monkeypatch.setattr(guard, "http_alert_sink", _fake_factory)
    monkeypatch.delenv(guard.GUARD_DISABLE_ENV, raising=False)
    monkeypatch.delenv("GRAPE_SERVER_URL", raising=False)
    monkeypatch.delenv("GRAPE_BASE_URL", raising=False)
    d = tmp_path / "grape"
    d.mkdir()
    (d / "openapi-2.2.0.json").write_text(json.dumps(_runtime_only_schema()), encoding="utf-8")
    monkeypatch.setenv("GRAPE_CONFIG_DIR", str(d))
    rc = guard.main([])
    assert rc == 3
    assert [p["outcome"] for p in sink_payloads] == ["degraded", "rebuild_failed"]


def test_escape_hatch_disables_check_and_signal(monkeypatch, tmp_path):
    factory_calls = []

    def _fake_factory(**kw):
        factory_calls.append(kw)

        def _sink(payload):
            return True
        return _sink

    monkeypatch.setattr(guard, "http_alert_sink", _fake_factory)
    monkeypatch.setenv(guard.GUARD_DISABLE_ENV, "true")
    monkeypatch.setenv("GRAPE_CONFIG_DIR", str(tmp_path))
    rc = guard.main([])
    assert rc == 0
    assert factory_calls == []


def test_agent_main_wires_alert_sink():
    body = open(os.path.join(os.path.dirname(__file__), "..", "src", "domains", "runtime", "engine", "agent.py"),
                encoding="utf-8").read()
    assert "http_alert_sink" in body, "agent.py 应将 http_alert_sink 注入 run_startup_check"
    assert "alert_sink=" in body



def _alerts_rules():
    import yaml
    path = os.path.join(os.path.dirname(__file__), "..", "deploy", "alerts.yml")
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)["groups"][0]["rules"]


def test_alerts_yml_has_grape_contract_guard_failed_rule():
    from src.domains.insight.observability import CONTRACT_GUARD_FAILURES_METRIC
    rule = next((r for r in _alerts_rules() if r.get("alert") == "GrapeContractGuardFailed"), None)
    assert rule is not None, "deploy/alerts.yml 缺少 GrapeContractGuardFailed 规则"
    assert CONTRACT_GUARD_FAILURES_METRIC in rule["expr"], \
        f"规则表达式未消费实际指标 {CONTRACT_GUARD_FAILURES_METRIC}: {rule['expr']}"
    assert "increase(" in rule["expr"]
    assert rule["labels"]["severity"] == "warning"
    assert rule.get("for") == "5m"
    annotations = " ".join(str(v) for v in (rule.get("annotations") or {}).values())
    assert "contract" in annotations.lower()
    assert "排查" in annotations or "Check" in annotations


def test_alerts_yml_rule_annotation_covers_both_outcomes_semantics():
    rule = next(r for r in _alerts_rules() if r.get("alert") == "GrapeContractGuardFailed")
    annotations = " ".join(str(v) for v in (rule.get("annotations") or {}).values())
    for kw in ("degraded", "rebuild_failed"):
        assert kw in annotations, f"注缺 {kw} 语义"
