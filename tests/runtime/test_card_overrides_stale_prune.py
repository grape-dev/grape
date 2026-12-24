from __future__ import annotations

from dataclasses import dataclass

from src.domains.runtime.vcs.card_overrides import CardOverrides
from src.domains.runtime.public import compute_card_overrides


@dataclass(frozen=True)
class _Card:

    dialect: str = "gitlab"
    host: str = "gitlab.example.com"
    webhook_path: str = "/webhook/gitlab"
    brand_color: str = "#fc6d26"


def _base(provider):
    defaults = {
        "gitlab": _Card(),
        "gitee": _Card(dialect="github", host="gitee.com",
                       webhook_path="/webhook/gitee", brand_color="#c71d23"),
    }
    return defaults.get(provider)


def test_prune_stale_drops_entries_equal_to_baseline():
    ov = CardOverrides({"gitlab": {"host": "gitlab.example.com"},
                        "gitee": {"host": "gitee.internal.example.com"}})
    pruned = ov.prune_stale(_base)
    assert pruned.by_provider == {"gitee": {"host": "gitee.internal.example.com"}}


def test_prune_stale_keeps_unknown_provider_for_manual_handling():
    ov = CardOverrides({"private-x": {"host": "x.example.com"}})
    assert ov.prune_stale(_base).by_provider == {"private-x": {"host": "x.example.com"}}


def test_prune_stale_handles_lookup_failure():
    def _boom(provider):
        raise RuntimeError("card lookup failed")

    ov = CardOverrides({"gitlab": {"host": "h.example.com"}})
    assert ov.prune_stale(_boom).by_provider == {"gitlab": {"host": "h.example.com"}}


def test_stale_providers_lists_only_equivalent_entries():
    ov = CardOverrides({"gitlab": {"host": "gitlab.example.com"},
                        "gitee": {"host": "gitee.internal.example.com"}})
    assert ov.stale_providers(_base) == ["gitlab"]


def test_admin_save_prunes_older_stale_entries(monkeypatch):
    import src.domains.runtime.vcs.platform_card as pc

    monkeypatch.setattr(pc, "base_platform_card", _base, raising=True)
    current = '{"gitlab": {"host": "gitlab.example.com"}, "gitee": {"host": "old.example.com"}}'
    out = compute_card_overrides({"gitee": {"host": "gitee.com"}}, current)
    assert out == {}
