import json

from fastapi.testclient import TestClient

from src.api.main import app
from src.domains.runtime.engine.descriptor import EngineDescriptorRegistry


def _descriptor(impl: str) -> dict:
    import copy
    import os
    base = json.load(open(os.path.join(
        "src/domains/runtime/engine/descriptors", "codearts-acp.json"),
        encoding="utf-8"))
    d = copy.deepcopy(base)
    d["canonical"] = "fake-acp"
    d["aliases"] = ["fakeacp"]
    d["display"]["name"] = "fake acp"
    d["discover"]["cli"] = "fakeacp"
    d["probe"]["impl"] = impl
    return d


def _client(monkeypatch) -> TestClient:
    from src.api.deps import require_org_member
    monkeypatch.setattr("src.domains.mgmt.routes.engines.require_org_member",
                        lambda: require_org_member)
    client = TestClient(app)
    client.app.dependency_overrides[require_org_member] = lambda: {"uid": "qa"}
    return client


def test_invalid_section_in_engines_meta(monkeypatch, tmp_path):
    d = _descriptor("not_registered_acp")
    (tmp_path / "fake-acp.json").write_text(json.dumps(d, ensure_ascii=False),
                                            encoding="utf-8")
    good = json.loads(json.dumps(d))
    good["canonical"] = "good-acp"
    good["probe"]["impl"] = "codearts_acp"
    (tmp_path / "good-acp.json").write_text(json.dumps(good, ensure_ascii=False),
                                            encoding="utf-8")
    reg = EngineDescriptorRegistry(str(tmp_path))

    def fake_get_registry():
        return reg

    monkeypatch.setattr(
        "src.domains.mgmt.routes.engines.get_registry", fake_get_registry)
    client = _client(monkeypatch)
    resp = client.get("/api/engines/meta")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert {e["canonical"] for e in body["engines"]} == {"good-acp"}
    assert [e["canonical"] for e in body["invalid"]] == ["fake-acp"]
    reason = body["invalid"][0]["reason"]
    assert "not_registered_acp" in reason, reason


def test_clean_registry_invalid_section_empty(monkeypatch, tmp_path):
    reg = EngineDescriptorRegistry(str(tmp_path))

    def fake_get_registry():
        return reg

    monkeypatch.setattr(
        "src.domains.mgmt.routes.engines.get_registry", fake_get_registry)
    client = _client(monkeypatch)
    body = client.get("/api/engines/meta").json()
    assert body["invalid"] == []


def test_load_warn_summary_for_invalid(caplog, tmp_path):
    import logging
    (tmp_path / "fake-acp.json").write_text(
        json.dumps(_descriptor("not_registered_acp"), ensure_ascii=False),
        encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="devops-bot"):
        reg = EngineDescriptorRegistry(str(tmp_path))
    assert reg.invalid
    warns = [r for r in caplog.records if r.levelno == logging.WARNING
             and "skipped as invalid" in r.getMessage()]
    assert warns, "expected WARN summary for invalid descriptors"
    assert "fake-acp" in warns[0].getMessage()
