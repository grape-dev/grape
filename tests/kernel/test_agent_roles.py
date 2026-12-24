import pytest

from src.kernel.agent_roles import (
    NON_ROLE_AGENTS,
    ROLES,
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