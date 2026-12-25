import inspect
from pathlib import Path

from src.api.pipeline_constants import DISPATCHABLE_AGENTS
from src.domains.mgmt.routes.agents import AGENT_TYPES
from src.domains.mgmt.routes.knowledge import VALID_AGENT_TYPES as KNOWLEDGE_AGENT_TYPES
from src.domains.mgmt.routes.skills import VALID_SKILL_AGENT_TYPES, upload_skill
from src.domains.runtime.engine.cleanup import _GIT_AGENTS as CLEANUP_GIT_AGENTS
from src.domains.runtime.engine.engine_select import KNOWN_AGENT_ROLES
from src.domains.runtime.engine.repogit import _GIT_AGENTS as REPOGIT_GIT_AGENTS
from src.domains.runtime.migrations.issue_stage_backfill import STAGE_WHITELIST
from src.domains.runtime.routes.pipeline import AGENT_ORDER
from src.domains.runtime.storage.scene_sync import _VALID_TAGS
from src.kernel import config as kernel_config
from src.kernel.agent_roles import alias_hit_snapshot, reset_alias_hits_for_tests, to_role
from src.kernel.scene_custom_env import _SCOPE_AGENTS

BASE_FIVE = ("vod", "issue", "coding", "qa", "sre")

TOUCHED_FILES = (
    "src/api/pipeline_constants.py",
    "src/domains/runtime/engine/engine_select.py",
    "src/domains/mgmt/routes/agents.py",
    "src/domains/runtime/routes/pipeline.py",
    "src/domains/runtime/storage/scene_sync.py",
    "src/domains/mgmt/routes/skills.py",
    "src/domains/mgmt/routes/knowledge.py",
    "src/kernel/config.py",
    "src/kernel/scene_custom_env.py",
    "src/domains/runtime/migrations/issue_stage_backfill.py",
    "src/domains/runtime/engine/cleanup.py",
    "src/domains/runtime/engine/repogit.py",
)

ROOT = Path(__file__).resolve().parents[2]


def test_dispatchable_and_ordered_base_roles_preserve_value_set():
    assert DISPATCHABLE_AGENTS == BASE_FIVE
    assert isinstance(DISPATCHABLE_AGENTS, tuple)
    assert AGENT_TYPES == list(BASE_FIVE)
    assert isinstance(AGENT_TYPES, list)
    assert AGENT_ORDER == list(BASE_FIVE)
    assert isinstance(AGENT_ORDER, list)
    assert CLEANUP_GIT_AGENTS == BASE_FIVE
    assert isinstance(CLEANUP_GIT_AGENTS, tuple)


def test_chat_extended_role_sets_preserve_value_set():
    assert KNOWN_AGENT_ROLES == set(BASE_FIVE) | {"chat"}
    assert isinstance(KNOWN_AGENT_ROLES, set)
    assert _VALID_TAGS == set(BASE_FIVE) | {"chat"}
    assert isinstance(_VALID_TAGS, set)
    assert KNOWLEDGE_AGENT_TYPES == set(BASE_FIVE) | {"chat"}
    assert isinstance(KNOWLEDGE_AGENT_TYPES, set)


def test_chat_auto_and_official_role_sets_preserve_value_set():
    assert VALID_SKILL_AGENT_TYPES == set(BASE_FIVE) | {"chat", "auto"}
    assert isinstance(VALID_SKILL_AGENT_TYPES, set)
    assert kernel_config._OFFICIAL_AGENT_TYPES == BASE_FIVE + ("chat", "auto", "org")
    assert isinstance(kernel_config._OFFICIAL_AGENT_TYPES, tuple)


def test_scope_and_stage_whitelist_preserve_value_set_and_order():
    assert _SCOPE_AGENTS == ("all",) + BASE_FIVE
    assert isinstance(_SCOPE_AGENTS, tuple)
    assert STAGE_WHITELIST == BASE_FIVE + ("done",)
    assert isinstance(STAGE_WHITELIST, tuple)


def test_repogit_git_agents_stays_narrowed():
    assert REPOGIT_GIT_AGENTS == ("coding", "qa", "sre")
    assert isinstance(REPOGIT_GIT_AGENTS, tuple)


def test_upload_skill_uses_derived_agent_types():
    source = inspect.getsource(upload_skill)
    assert "role_to_legacy" in source
    assert '"vod", "issue", "coding", "qa", "sre", "chat", "auto"' not in source


def test_touched_modules_derive_from_kernel_agent_roles():
    for rel in TOUCHED_FILES:
        source = (ROOT / rel).read_text(encoding="utf-8")
        assert "src.kernel.agent_roles" in source, rel
        assert "role_to_legacy" in source, rel


def test_alias_hits_expected_on_first_role_normalization():
    reset_alias_hits_for_tests()
    assert alias_hit_snapshot() == {}
    assert to_role("vod") == "aligner"
    assert alias_hit_snapshot() == {"vod": 1}