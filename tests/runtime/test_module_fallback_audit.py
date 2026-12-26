import json

import pytest

import src.domains.runtime.vcs.providers as vps
from src.domains.runtime.vcs.providers import module_for


@pytest.fixture(autouse=True)
def _reset_dedup_and_capture(monkeypatch):
    vps._fallback_reported.clear()
    captured = []
    monkeypatch.setattr(
        "src.kernel.persistence.credential_usage_log.log_usage",
        lambda credential_id, user_id, **kw: captured.append(kw) or "uuid",
    )
    yield captured


def test_a_module_fallback_logged_once_per_provider(_reset_dedup_and_capture):
    m = module_for("gitcode")
    assert m is vps._MODULES["gitcode"], "返回值语义变更（零行为变更被破坏）"
    calls = [kw for kw in _reset_dedup_and_capture if kw["operation"] == "module_fallback_gitcode"]
    assert len(calls) == 1, f"应恰好一条（去重后），实际 {len(calls)}"
    assert calls[0]["credential_kind"] == "integration_path"
    assert calls[0]["repo_key"] == "gitcode:"
    assert calls[0]["executor_context"], "executor_context 缺失——调用点不可追"
    module_for("gitcode")
    module_for("gitcode")
    calls2 = [kw for kw in _reset_dedup_and_capture if kw["operation"] == "module_fallback_gitcode"]
    assert len(calls2) == 1, "去重失效：二次触发重复落审计"


def test_b_pure_card_platform_no_fallback_audit(_reset_dedup_and_capture, monkeypatch):
    fake_card = type("C", (), {"resources": {"issues.create": {}}, "provider": "zzpure"})()
    sentinel = object()
    monkeypatch.setattr(vps, "_card", lambda p: fake_card)
    monkeypatch.setattr("src.domains.runtime.vcs.providers.card_module.card_module_for",
                        lambda card: sentinel)
    m = module_for("zzpure")
    assert m is sentinel, "纯配卡平台应走垫片"
    assert not [kw for kw in _reset_dedup_and_capture
                if kw["operation"].startswith("module_fallback_")], \
        "纯配卡平台不应落回退审计"


def test_c_unknown_provider_returns_none_no_audit(_reset_dedup_and_capture):
    assert module_for("zzunknown") is None
    assert not [kw for kw in _reset_dedup_and_capture
                if kw["operation"].startswith("module_fallback_")]
