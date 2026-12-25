import json
import logging

import pytest

from src.kernel.agent_roles import (
    NON_ROLE_AGENTS,
    ROLES,
    alias_hit_snapshot,
    alias_hit_total,
    reset_alias_hits_for_tests,
    to_role,
    role_to_legacy,
)

LEGACY_TO_ROLE = {
    "vod": "aligner",
    "issue": "planner",
    "coding": "generator",
    "qa": "validator",
    "sre": "releaser",
}


@pytest.fixture(autouse=True)
def _isolate_alias_hits():
    reset_alias_hits_for_tests()
    yield
    reset_alias_hits_for_tests()


def test_legacy_roles_map_one_to_one():
    assert len(ROLES) == 5
    assert len(set(ROLES)) == len(ROLES)
    assert len(set(LEGACY_TO_ROLE.values())) == len(LEGACY_TO_ROLE)
    assert set(LEGACY_TO_ROLE.values()) == set(ROLES)
    assert {to_role(legacy) for legacy in LEGACY_TO_ROLE} == set(ROLES)
    for legacy, role in LEGACY_TO_ROLE.items():
        assert to_role(legacy) == role
        assert to_role(role) == role
        assert to_role(to_role(legacy)) == role
        assert role_to_legacy(role) == legacy
        assert role_to_legacy(legacy) == legacy


@pytest.mark.parametrize("value", [*NON_ROLE_AGENTS, "iac-sre", "unknown", "", None])
def test_to_role_passes_unknown_values_through(value):
    assert to_role(value) == value
    assert to_role(to_role(value)) == value


def test_unknown_role_to_legacy_passthrough():
    assert role_to_legacy("chat") == "chat"
    assert role_to_legacy("unknown") == "unknown"


def test_org_scene_node_matches_like_before():
    from src.domains.runtime.engine.engine_select import (
        node_agent_role,
        node_matches_agent_role,
    )

    node = {"id": "org_dispatch", "tag": "coding"}
    assert node_agent_role(node) == "org_dispatch"
    assert node_matches_agent_role(node, "coding") is True
    assert node_matches_agent_role(node, "org_dispatch") is True
    assert to_role(node_agent_role(node)) == "org_dispatch"


def test_node_matches_normalizes_aliases_at_comparison():
    from src.domains.runtime.engine.engine_select import node_matches_agent_role

    assert node_matches_agent_role({"id": "vod"}, "aligner") is True
    assert node_matches_agent_role({"tag": "coding"}, "generator") is True


def test_alias_hit_snapshot_returns_copy():
    to_role("vod")
    snapshot = alias_hit_snapshot()
    assert snapshot == {"vod": 1}
    snapshot["vod"] = 99
    assert alias_hit_snapshot() == {"vod": 1}


def test_alias_hit_total_sums_all_counts():
    to_role("vod")
    to_role("sre")
    to_role("vod")
    assert alias_hit_snapshot() == {"vod": 2, "sre": 1}
    assert alias_hit_total() == 3


def test_reset_alias_hits_recounts_from_one():
    to_role("vod")
    to_role("vod")
    reset_alias_hits_for_tests()
    assert alias_hit_snapshot() == {}
    assert alias_hit_total() == 0
    to_role("vod")
    assert alias_hit_snapshot() == {"vod": 1}


def test_alias_hit_metrics_supports_multiple_registries():
    from prometheus_client import CollectorRegistry, generate_latest

    from src.kernel.agent_role_metrics import alias_hit_inc, install

    first, second = CollectorRegistry(), CollectorRegistry()
    install(first)
    install(second)
    install(first)
    alias_hit_inc("vod", "aligner")
    for registry in (first, second):
        body = generate_latest(registry).decode("utf-8", "replace")
        assert (
            'grape_agent_roles_alias_hits_total{alias="vod",role="aligner"} 1.0'
            in body
        )


def test_alias_hit_logs_structured_json_info_then_debug(caplog):
    from src.kernel.config import _JsonFormatter, _RequestIdFilter

    caplog.set_level(logging.DEBUG)
    to_role("vod")
    to_role("vod")
    records = [r for r in caplog.records if r.name == "src.kernel.agent_roles"]
    assert [r.levelname for r in records] == ["INFO", "DEBUG"]
    lines = []
    for record in records:
        _RequestIdFilter().filter(record)
        lines.append(json.loads(_JsonFormatter().format(record)))
    first, second = lines
    assert first["level"] == "INFO"
    assert first["component"] == "src.kernel.agent_roles"
    assert first["alias"] == "vod"
    assert first["role"] == "aligner"
    assert first["hit_count"] == 1
    assert first["ts"].endswith("Z")
    assert first["message"] == "agent_roles alias hit: vod -> aligner"
    assert second["level"] == "DEBUG"
    assert second["alias"] == "vod"
    assert second["role"] == "aligner"
    assert second["hit_count"] == 2


@pytest.mark.parametrize("value", [*NON_ROLE_AGENTS, "iac-sre", "unknown", "", None, 123, "aligner"])
def test_non_alias_values_do_not_count(value):
    to_role(value)
    assert alias_hit_snapshot() == {}
    assert alias_hit_total() == 0