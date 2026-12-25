import json
import re
import time as _time

from src.kernel.config import log
from src.kernel.event_scope import COMMENT_EVENT_TYPES as _COMMENT_EVENT_TYPES
from src.domains.runtime.vcs.event_types import pr_update_triggers_subscription

AGENT_SELF_COMMENT_PREFIX_RE = re.compile(r"^\s*\[([^\]\n]{1,80}?)\s+Agent\]", re.IGNORECASE)

_RULES = None
_RULES_TS = 0.0
_RULES_TTL = 30.0


def _load_from_db():
    from src.domains.mgmt import public as _mgmt_public

    rules = {}
    try:
        rows = _mgmt_public.event_action_filter_enabled_rows()
        for r in rows:
            evt, act, allow = r[0], r[1], r[2]
            actor = r[3] or "any"
            req = r[4] or ""
            block = r[5] or ""
            se = r[6] or ""
            vcs = (r[7] or "") if len(r) > 7 else ""

            def _parse(s):
                if not s:
                    return []
                try:
                    v = json.loads(s)
                    return v if isinstance(v, list) else [s]
                except Exception:
                    return [s]

            key = (vcs, evt)
            rules.setdefault(key, {})[act] = {
                "allow": allow,
                "actor": actor,
                "require_changes": _parse(req),
                "block_changes": _parse(block),
                "handle_side_effect": se,
            }
    except Exception as e:
        log.warning(f"event_action_filter load failed: {e}")
    return rules


def load_event_action_rule(force=False) -> dict:
    global _RULES, _RULES_TS
    now = _time.time()
    if force or _RULES is None or (now - _RULES_TS) > _RULES_TTL:
        _RULES = _load_from_db()
        _RULES_TS = now
    return _RULES or {}


def _get_actor(payload: dict, bot_usernames=None) -> str:
    actor_name = ""
    for key in ("user_name", "actor"):
        if isinstance(payload, dict) and payload.get(key):
            actor_name = str(payload[key])
            break
    if not actor_name and isinstance(payload, dict):
        u = payload.get("user") or {}
        if isinstance(u, dict):
            actor_name = str(u.get("username") or u.get("login") or "")
    if not actor_name and isinstance(payload, dict):
        s = payload.get("sender") or {}
        if isinstance(s, dict):
            actor_name = str(s.get("username") or s.get("login") or "")
    if not actor_name:
        return "unknown"
    if bot_usernames is None:
        from src.domains.mgmt.user.db import get_all_bot_usernames
        bots = set(get_all_bot_usernames())
    else:
        bots = {str(u) for u in bot_usernames if u}
    return "bot" if actor_name in bots else "user"


def extract_comment_body(payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    _oa = payload.get("object_attributes") or {}
    if not isinstance(_oa, dict):
        _oa = {}
    _cm = payload.get("comment") or {}
    if not isinstance(_cm, dict):
        _cm = {}
    return str(_oa.get("note") or _cm.get("body") or payload.get("body") or "")


def _username_of(obj) -> str:
    if not isinstance(obj, dict):
        return ""
    for key in ("username", "login", "name"):
        val = obj.get(key)
        if val:
            return str(val)
    return ""


def _username_of_str(val) -> str:
    if isinstance(val, str):
        return val.strip()
    return str(val).strip() if val else ""


def extract_comment_author(payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    name = _username_of_str(payload.get("user_name"))
    if name:
        return name
    _oa = payload.get("object_attributes")
    if isinstance(_oa, dict):
        name = _username_of(_oa.get("author"))
        if name:
            return name
    _cm = payload.get("comment")
    if isinstance(_cm, dict):
        name = _username_of(_cm.get("user"))
        if name:
            return name
    for key in ("user", "sender"):
        name = _username_of(payload.get(key))
        if name:
            return name
    return ""


def _bot_usernames() -> set:
    try:
        from src.domains.mgmt.user.db import get_all_bot_usernames

        return {str(u) for u in (get_all_bot_usernames() or []) if u}
    except Exception as e:
        log.warning(f"event_rule bot identity lookup failed: {e}")
        return set()


def is_bot_comment_author(payload: dict, bot_usernames=None) -> bool:
    author = extract_comment_author(payload)
    if not author:
        return False
    bots = (_bot_usernames() if bot_usernames is None
            else {str(u) for u in bot_usernames if u})
    return author in bots


def detect_agent_self_comment(payload: dict) -> str:
    m = AGENT_SELF_COMMENT_PREFIX_RE.match(extract_comment_body(payload))
    return m.group(1).strip() if m else ""


def _resolve_action(payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    action = payload.get("_canonical_action", "")
    if not action:
        action = payload.get("_raw_action", "")
    if not action:
        action_obj = payload.get("object_attributes") or {}
        action = str(action_obj.get("action") or "").lower() if isinstance(action_obj, dict) else ""
    if not action:
        action = str(payload.get("action") or "").lower()
    return str(action).lower()


def _resolve_changes(payload: dict) -> dict:
    changes = payload.get("_changes")
    if changes is not None and isinstance(changes, dict):
        return changes
    raw_changes = (payload.get("changes") or {}) if isinstance(payload, dict) else {}
    return raw_changes if isinstance(raw_changes, dict) else {}


def evaluate_event_action(event_type: str, payload: dict, vcs_source: str = "",
                          bot_usernames=None) -> dict:
    rules = load_event_action_rule()
    _bots = None if bot_usernames is None else {str(u) for u in bot_usernames if u}

    def _actor_type():
        if _bots is None:
            return _get_actor(payload)
        return _get_actor(payload, bot_usernames=_bots)

    if event_type in _COMMENT_EVENT_TYPES:
        _role = detect_agent_self_comment(payload)
        if _role:
            if isinstance(payload, dict):
                payload["self_generated"] = True
                payload["self_generated_role"] = _role
            return {"decision": "skip",
                    "reason": f"agent_self_comment_prefix:{_role}",
                    "actor_type": _actor_type(), "side_effect": "",
                    "self_generated": True, "self_generated_role": _role}

        if is_bot_comment_author(payload, bot_usernames=_bots):
            _author = extract_comment_author(payload)
            if isinstance(payload, dict):
                payload["self_generated"] = True
                payload["self_generated_role"] = "bot"
            return {"decision": "skip",
                    "reason": f"bot_self_comment:{_author}",
                    "actor_type": "bot", "side_effect": "",
                    "self_generated": True, "self_generated_role": "bot"}

    evt_rules = rules.get((vcs_source, event_type))
    if evt_rules is None:
        evt_rules = rules.get(("", event_type)) or {}

    action = _resolve_action(payload)
    if not action:
        return {"decision": "no_rule", "reason": "no_action", "actor_type": _actor_type(), "side_effect": ""}

    if action == "update" and event_type in ("pull_request_opened", "pull_request_updated"):
        _update_triggers = pr_update_triggers_subscription(payload)
        if not _update_triggers:
            return {"decision": "skip", "reason": "no_commit_on_pr_update",
                    "actor_type": _actor_type(), "side_effect": ""}

    rule = evt_rules.get(action)
    if rule is None:
        return {"decision": "no_rule", "reason": f"no_rule:{action}",
                "actor_type": _actor_type(), "side_effect": ""}

    actor_type = _actor_type()
    if rule["actor"] and rule["actor"] != "any" and actor_type != rule["actor"]:
        return {"decision": "skip", "reason": f"actor_mismatch:{actor_type}!={rule['actor']}",
                "actor_type": actor_type, "side_effect": rule["handle_side_effect"]}

    changes = _resolve_changes(payload)

    _req = rule.get("require_changes") or []
    _block = rule.get("block_changes") or []
    _meaningful = any(k in changes for k in _req) if _req else True
    _blocked = [k for k in _block if k in changes]
    if _blocked and not _meaningful:
        return {"decision": "skip", "reason": f"block_changes:{action}:{','.join(_blocked)}",
                "actor_type": actor_type, "side_effect": rule["handle_side_effect"]}
    if _req and not _meaningful and not _blocked:
        return {"decision": "skip", "reason": f"no_meaningful_change:{action}",
                "actor_type": actor_type, "side_effect": rule["handle_side_effect"]}

    if rule["allow"] == 2:
        return {"decision": "side_effect", "reason": f"side_effect:{action}",
                "actor_type": actor_type, "side_effect": rule["handle_side_effect"]}
    if rule["allow"] == 1:
        return {"decision": "allow", "reason": f"allow:{action}",
                "actor_type": actor_type, "side_effect": rule["handle_side_effect"]}
    return {"decision": "skip", "reason": f"action_disallowed:{action}",
            "actor_type": actor_type, "side_effect": rule["handle_side_effect"]}
