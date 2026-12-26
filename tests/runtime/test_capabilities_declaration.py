import pytest

from src.domains.runtime.vcs.platform_card import (
    PlatformCardError,
    build_platform_card,
    card_capabilities,
    require_capability,
)


def _card(provider, raw_extra):
    raw = {"host": f"{provider}.example.com"}
    raw.update(raw_extra)
    return build_platform_card(provider, raw)


def test_capabilities_declared_and_queryable():
    card = _card("zzcap", {"capabilities": ["issues.create"],
                           "resources": {"rules": {"issues.create": {"title": "title"}}}})
    assert sorted(card_capabilities("zzcap", card=card)) == ["issues.create"]
    assert set(card.capabilities) == {"issues.create"}


def test_capabilities_unknown_value_fail_closed():
    with pytest.raises(PlatformCardError) as ei:
        _card("zzcap", {"capabilities": ["issues.destory"]})
    assert "issues.destory" in str(ei.value) and "允许枚举" in str(ei.value)


def test_capability_without_coverage_build_red():
    with pytest.raises(PlatformCardError) as ei:
        _card("zzcap2", {"capabilities": ["issues.create"]})
    assert "无承载" in str(ei.value)


def test_capability_covered_by_rules_build_ok():
    card = _card("zzcap3", {"capabilities": ["issues.create"],
                            "resources": {"rules": {"issues.create": {"title": "title"}}}})
    assert card.capabilities == ("issues.create",)


def test_capability_covered_by_module_build_ok():
    card = _card("gitcode", {"capabilities": ["issues.create", "issues.update",
                                              "pulls.create", "webhook.verify"]})
    assert "issues.create" in card.capabilities


def test_undeclared_card_unrestricted():
    assert card_capabilities("gitcode") is None
    require_capability("gitcode", "issues.create")


def test_require_capability_fail_closed_for_declared_card():
    card4 = _card("zzcap4", {"capabilities": ["issues.query"],
                             "resources": {"rules": {"issues.query": {"state": "state"}}}})
    require_capability("zzcap4", "issues.query", card=card4)
    with pytest.raises(PlatformCardError) as ei:
        require_capability("zzcap4", "pulls.create", card=card4)
    msg = str(ei.value)
    assert "pulls.create" in msg and "zzcap4" in msg and "显式拒绝" in msg


def test_capability_coverage_missing_for_module_less_platform():
    with pytest.raises(PlatformCardError) as ei:
        _card("zzcap5", {"capabilities": ["webhook.verify"]})
    assert "无承载" in str(ei.value)
