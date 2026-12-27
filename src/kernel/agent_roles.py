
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
REMEDIATION_ROLE = ROLE_GENERATOR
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
    if not isinstance(value, str):
        return value
    role = _ROLE_ALIASES.get(value)
    if role is None:
        return value
    if role != value:
        _record_alias_hit(value, role)
    return role


def role_to_legacy(role):
    if not isinstance(role, str):
        return role
    canonical = _ROLE_ALIASES.get(role, role)
    return _LEGACY_ROLES.get(canonical, canonical)


def resolve_agent_meta(data, agent_type):
    if not isinstance(data, dict) or not isinstance(agent_type, str):
        return {}
    role = to_role(agent_type)
    for key in (agent_type, role, role_to_legacy(role)):
        meta = data.get(key)
        if isinstance(meta, dict):
            return meta
    return {}


_NON_ROLE_AGENT_NAMES = {"chat": "Chat Agent"}


_AGENT_DESCRIPTION_CACHE: dict = {"mtime": None, "data": {}}


def load_agent_description():
    """agent-description.json 唯一加载入口（进程级 mtime 缓存）。

    CS1-14/CS3-02（Issue #8141 双轨审查 Required）：收敛此前散落在
    mgmt/plugins/resolver.py 与 runtime/pipeline/event_pipeline.py 的三套
    独立加载逻辑；异常只捕获 JSON/OS 两类（损坏/缺文件返回空表，其余冒泡）。
    resolver 与 event_pipeline 复用本入口，不再各自读盘。
    """
    import json
    import os
    from src.kernel.config import CONFIG_DIR

    path = os.path.join(CONFIG_DIR, "agent-description.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        _AGENT_DESCRIPTION_CACHE["mtime"] = None
        _AGENT_DESCRIPTION_CACHE["data"] = {}
        return {}
    if _AGENT_DESCRIPTION_CACHE["mtime"] == mtime:
        return _AGENT_DESCRIPTION_CACHE["data"]
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(data, dict):
        data = {}
    _AGENT_DESCRIPTION_CACHE["mtime"] = mtime
    _AGENT_DESCRIPTION_CACHE["data"] = data
    return data


def agent_meta_name(value, data=None):
    if data is None:
        data = load_agent_description()
    meta = resolve_agent_meta(data, to_role(value))
    name = meta.get("name") if isinstance(meta, dict) else ""
    return name.strip() if isinstance(name, str) else ""


def agent_meta_description(value, data=None):
    if data is None:
        data = load_agent_description()
    meta = resolve_agent_meta(data, to_role(value))
    desc = meta.get("description") if isinstance(meta, dict) else ""
    return desc.strip() if isinstance(desc, str) else ""


def agent_display_name(value, data=None):
    if data is None:
        data = load_agent_description()
    name = agent_meta_name(value, data)
    if name:
        return name
    role = to_role(value)
    if isinstance(role, str) and role in _NON_ROLE_AGENT_NAMES:
        return _NON_ROLE_AGENT_NAMES[role]
    return role


def is_deploy_target_node(node) -> bool:
    if not isinstance(node, dict):
        return False
    tokens = " ".join(str(node.get(k) or "").lower()
                      for k in ("id", "tag", "skill", "name"))
    if "sre" in tokens or "deploy" in tokens:
        return True
    return any(to_role(str(node.get(k) or "").strip().lower()) in DEPLOY_TARGET
               for k in ("id", "tag", "skill", "name"))