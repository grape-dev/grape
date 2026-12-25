"""流水线角色注册表：全系统角色唯一权威。"""

import logging
import threading

from src.kernel.agent_role_metrics import alias_hit_inc

log = logging.getLogger(__name__)

ROLE_ALIGNER, ROLE_PLANNER, ROLE_GENERATOR, ROLE_VALIDATOR, ROLE_RELEASER = (
    "aligner", "planner", "generator", "validator", "releaser",
)

ROLES = (ROLE_ALIGNER, ROLE_PLANNER, ROLE_GENERATOR, ROLE_VALIDATOR, ROLE_RELEASER)

_ROLE_ALIASES = {
    "aligner": "aligner", "vod": "aligner", "sync": "aligner",
    "planner": "planner", "issue": "planner", "plan": "planner",
    "generator": "generator", "coding": "generator", "code": "generator",
    "validator": "validator", "qa": "validator", "test": "validator", "qa_gate": "validator",
    "releaser": "releaser", "sre": "releaser", "deploy": "releaser", "release": "releaser",
}

_LEGACY_ROLES = {
    ROLE_ALIGNER: "vod",
    ROLE_PLANNER: "issue",
    ROLE_GENERATOR: "coding",
    ROLE_VALIDATOR: "qa",
    ROLE_RELEASER: "sre",
}

DEPLOY_TARGET = frozenset({ROLE_RELEASER})
REPO_WRITERS = frozenset({ROLE_GENERATOR, ROLE_RELEASER})
CONTEXT_CONSUMERS = frozenset({ROLE_ALIGNER, ROLE_PLANNER, ROLE_GENERATOR})
REVIEW_OWNERS = frozenset(ROLES)
ENTRY_ROLE = ROLE_ALIGNER
RELEASE_EVIDENCE = ROLE_RELEASER
NON_ROLE_AGENTS = ("chat", "auto", "org")

_alias_hit_counts: dict[str, int] = {}
_alias_hits_lock = threading.Lock()


def alias_hit_snapshot() -> dict[str, int]:
    with _alias_hits_lock:
        return dict(_alias_hit_counts)


def alias_hit_total() -> int:
    with _alias_hits_lock:
        return sum(_alias_hit_counts.values())


def reset_alias_hits_for_tests() -> None:
    """测试用（生产不调用）；仅清内存快照，不回退 Prometheus Counter 累计值。"""
    with _alias_hits_lock:
        _alias_hit_counts.clear()


def _record_alias_hit(value: str, role: str) -> None:
    with _alias_hits_lock:
        count = _alias_hit_counts.get(value, 0) + 1
        _alias_hit_counts[value] = count
    alias_hit_inc(value, role)
    first = count == 1
    if not first and not log.isEnabledFor(logging.DEBUG):
        return
    extra = {"alias": value, "role": role, "hit_count": count}
    if first:
        log.info("agent_roles alias hit: %s -> %s", value, role, extra=extra)
    else:
        log.debug("agent_roles alias hit: %s -> %s", value, role, extra=extra)


def to_role(value):
    """已知别名归一到角色；未知值原样透传。"""
    if not isinstance(value, str):
        return value
    role = _ROLE_ALIASES.get(value)
    if role is None:
        return value
    if role != value:
        _record_alias_hit(value, role)
    return role


def role_to_legacy(role):
    """角色反查开发域旧名；未知值原样透传。"""
    if not isinstance(role, str):
        return role
    canonical = _ROLE_ALIASES.get(role, role)
    return _LEGACY_ROLES.get(canonical, canonical)