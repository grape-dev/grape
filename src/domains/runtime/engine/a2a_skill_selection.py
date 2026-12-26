from __future__ import annotations

import os
import re

ORIGIN_EXPLICIT = "explicit"
ORIGIN_CONTEXT_NAMED = "context_named"
ORIGIN_BOUND = "bound"

CONTEXT_NAMED_ENV = "GRAPE_A2A_CONTEXT_NAMED_SKILL"
_TRUTHY = ("1", "true", "yes", "on", "y")


def context_named_enabled() -> bool:
    return str(os.environ.get(CONTEXT_NAMED_ENV, "") or "").strip().lower() in _TRUTHY

_SKILL_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{2,}")
_NAMED_MARKER_RE = re.compile(
    r"(?:目标技能|下游技能|使用技能|target_skill|skill_id|skill)"
    r"\s*[:：=]?\s*([A-Za-z][A-Za-z0-9_.-]{1,})",
    re.IGNORECASE)
_DIRECTIVE_WORDS = (
    "接办", "接手", "处理", "执行", "审查", "负责", "开发",
    "handle", "take", "review",
)
_STOPWORDS = frozenset({
    "issue", "pr", "the", "and", "for", "with", "from", "this", "that",
    "skill", "skills", "context", "agent", "coding", "review", "ready",
})


def _norm(value) -> str:
    return str(value or "").strip()


def _mismatch_policy_allows_user() -> bool:
    try:
        from src.api.scene_skill_scope import scope_mismatch_policy
        return scope_mismatch_policy() in ("warn", "allow")
    except Exception:
        return False


def _explicit_user_id(payload) -> str:
    payload = payload if isinstance(payload, dict) else {}
    for key in ("user_id", "target_user_id"):
        val = _norm(payload.get(key))
        if val:
            return val
    return ""


def parse_explicit_skill(payload) -> tuple[str, int]:
    payload = payload if isinstance(payload, dict) else {}
    skill_id = 0
    for key in ("skill_id", "target_skill_id"):
        try:
            _sid = int(payload.get(key) or 0)
        except (TypeError, ValueError):
            _sid = 0
        if _sid:
            skill_id = _sid
            break
    name = ""
    for key in ("skill", "skill_name", "target_skill"):
        _v = payload.get(key)
        if isinstance(_v, str) and _v.strip():
            name = _v.strip()
            break
    return name, skill_id


def _active_names(candidates: list[str], repo_key: str) -> set[str]:
    names = [n for n in candidates if n]
    if not names:
        return set()
    try:
        from src.domains.runtime.public import skill_names_active_scoped
        return set(skill_names_active_scoped(names, scopes=("repo", "official")))
    except Exception:
        return set()


def _first_sentence(context: str) -> str:
    text = _norm(context)
    if not text:
        return ""
    cut = len(text)
    for sep in ("\n", "。", "！", "？", "；", ";", ".", "!", "?"):
        idx = text.find(sep)
        if idx != -1:
            cut = min(cut, idx)
    return text[:cut][:300]


_TIER_ORDER = ("explicit", "directive")


def _candidate_tiers(context: str) -> dict[str, list[str]]:
    tiers: dict[str, list[str]] = {"explicit": [], "directive": []}

    def _add(tier: str, name: str) -> None:
        _n = _norm(name).strip(".-")
        if not _n or _n.lower() in _STOPWORDS or _n in tiers[tier]:
            return
        tiers[tier].append(_n)

    text = _norm(context)
    if not text:
        return tiers
    for m in _NAMED_MARKER_RE.finditer(text):
        _add("explicit", m.group(1))
    head = _first_sentence(text)
    lowered = head.lower()
    for m in _SKILL_TOKEN_RE.finditer(head):
        token = m.group(0)
        tail = lowered[m.end():m.end() + 12]
        if any(tail.lstrip().startswith(w) for w in _DIRECTIVE_WORDS):
            _add("directive", token)
    return tiers


def _tier_candidates(tiers: dict[str, list[str]]) -> list[str]:
    out: list[str] = []
    for tier in _TIER_ORDER:
        for name in tiers.get(tier, []):
            if name not in out:
                out.append(name)
    return out


def context_named_skill(context, repo_key: str) -> str:
    tiers = _candidate_tiers(context)
    candidates = _tier_candidates(tiers)
    if not candidates:
        return ""
    active = _active_names(candidates, repo_key)
    if not active:
        return ""
    for tier in _TIER_ORDER:
        hits = [c for c in tiers.get(tier, []) if c in active]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            return ""
    return ""


def select_target_skill(payload, context, repo_key: str) -> dict:
    empty = {"skill_name": "", "skill_id": 0, "skill_path": "",
             "origin": "", "reason": ""}
    name, skill_id = parse_explicit_skill(payload)
    if name or skill_id:
        _uid = _explicit_user_id(payload)
        _allow_user = bool(_uid) and _mismatch_policy_allows_user()
        try:
            from src.domains.mgmt.public import resolve_skill_dispatch
            res = resolve_skill_dispatch(
                name, skill_id, repo_key=repo_key, user_id=_uid,
                allow_user=_allow_user)
        except Exception as _re:
            from src.domains.mgmt.public import skill_dispatch_binding_error
            if isinstance(_re, skill_dispatch_binding_error()):
                raise
            res = {}
        out_name = _norm(res.get("skill_name")) or name
        out_id = int(res.get("skill_id") or skill_id or 0)
        if out_name or out_id:
            return {
                "skill_name": out_name,
                "skill_id": out_id,
                "skill_path": _norm(res.get("skill_path")) or out_name,
                "origin": ORIGIN_EXPLICIT,
                "reason": "explicit_skill_field",
            }
    if context_named_enabled():
        named = context_named_skill(context, repo_key)
    else:
        named = ""
        if _NAMED_MARKER_RE.search(_norm(context)):
            from src.kernel.config import log
            log.info(f"A2A: handoff context mentions a skill target but "
                     f"{CONTEXT_NAMED_ENV}=off; keeping node binding "
                     f"(payload.skill/skill_id still honoured)")
    if named:
        try:
            from src.domains.mgmt.public import resolve_skill_dispatch
            res = resolve_skill_dispatch(
                named, 0, repo_key=repo_key, allow_user=False)
        except Exception:
            res = {}
        if not int((res or {}).get("skill_id") or 0):
            return empty
        return {
            "skill_name": _norm(res.get("skill_name")) or named,
            "skill_id": int(res.get("skill_id") or 0),
            "skill_path": _norm(res.get("skill_path")) or named,
            "origin": ORIGIN_CONTEXT_NAMED,
            "reason": "context_named_skill",
        }
    return empty

def apply_target_skill(payload, context, repo_key: str, skill_name: str = "",
                       skill_id: int = 0, skill_path: str = "",
                       skill_origin: str = "") -> tuple[str, int, str, str]:
    try:
        result = select_target_skill(payload, context, repo_key)
    except Exception as _ae:
        from src.domains.mgmt.public import skill_dispatch_binding_error
        if isinstance(_ae, skill_dispatch_binding_error()):
            raise
        return skill_name, int(skill_id or 0), skill_path, skill_origin
    if result.get("skill_name") or result.get("skill_id"):
        _name = _norm(result.get("skill_name")) or ""
        return (_name, int(result.get("skill_id") or 0),
                _norm(result.get("skill_path")) or _name,
                _norm(result.get("origin")))
    return skill_name, int(skill_id or 0), skill_path, skill_origin
