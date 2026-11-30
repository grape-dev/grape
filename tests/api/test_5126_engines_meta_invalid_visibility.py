# -*- coding: utf-8 -*-
"""Issue #5126 补充用例：坏 descriptor 的平台侧可见性。

QA Required 验收 (b)：单份 descriptor 校验失败被隔离后，除了 log.error，
平台侧要能查到「引擎名 → invalid 原因」：
  - /api/engines/meta 返回体新增 invalid 段（mgmt 进程内同树 descriptor 自守）；
  - _load 完成后有 WARN 汇总（坏引擎不止一行易淹没的 error）。
范围声明：worker 侧把 invalid 随 register/心跳上报（跨进程可见）不在
本 PR——避免一次性改动面过大，缺口记录于 docs/issue-5126/plan.md。
"""
import json

from fastapi.testclient import TestClient

from src.api.main import app
from src.domains.runtime.engine.descriptor import EngineDescriptorRegistry


def _descriptor(impl: str) -> dict:
    """以真实 codearts-acp descriptor 为基底（schema 必备字段齐全），仅改名与 impl。"""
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
    """只读路由测试：绕开会话鉴权（与仓内既有只读路由测试同法）。"""
    from src.api.deps import require_org_member
    monkeypatch.setattr("src.domains.mgmt.routes.engines.require_org_member",
                        lambda: require_org_member)
    client = TestClient(app)
    client.app.dependency_overrides[require_org_member] = lambda: {"uid": "qa"}
    return client


def test_invalid_section_in_engines_meta(monkeypatch, tmp_path):
    """注入一份未注册 impl 的 descriptor → engines_meta().invalid 可查该引擎与原因。"""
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
    """干净目录 → invalid 段存在且为空（契约稳定，前端可无分支消费）。"""
    reg = EngineDescriptorRegistry(str(tmp_path))

    def fake_get_registry():
        return reg

    monkeypatch.setattr(
        "src.domains.mgmt.routes.engines.get_registry", fake_get_registry)
    client = _client(monkeypatch)
    body = client.get("/api/engines/meta").json()
    assert body["invalid"] == []


def test_load_warn_summary_for_invalid(caplog, tmp_path):
    """_load 完成后对 invalid 出一条 WARN 汇总（坏引擎不止一行 error 可见）。"""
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
