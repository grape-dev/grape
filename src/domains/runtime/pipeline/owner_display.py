from __future__ import annotations

import re
from typing import Iterable, Sequence

INTERNAL_LOGIN_PREFIXES: tuple[str, ...] = ("gcw_",)

_BOT_SUFFIX_RE = re.compile(r"(?:^|[-_\s])bot$", re.IGNORECASE)

_AGENT_DISPLAY_RE = re.compile(r"(?:^|[\s_-])agent$", re.IGNORECASE)

_RUNTIME_ID_RE = re.compile(r"(?:^|[-_])worker(?:[-_]|$)", re.IGNORECASE)


def is_internal_agent_account(name: str, bot_usernames: Iterable[str] = ()) -> bool:
    n = str(name or "").strip()
    if not n:
        return False
    if any(n.startswith(p) for p in INTERNAL_LOGIN_PREFIXES):
        return True
    bots = {str(b).strip() for b in (bot_usernames or ()) if str(b).strip()}
    if n in bots:
        return True
    if _BOT_SUFFIX_RE.search(n):
        return True
    if _AGENT_DISPLAY_RE.search(n):
        return True
    return bool(_RUNTIME_ID_RE.search(n))


def resolve_human_owner(assignee_candidates: Sequence[str] = (),
                        actor_candidates: Sequence[str] = (),
                        bot_usernames: Iterable[str] = ()) -> str:
    _bots = tuple(bot_usernames or ())
    for raw in tuple(assignee_candidates or ()) + tuple(actor_candidates or ()):
        name = str(raw or "").strip()
        if name and not is_internal_agent_account(name, _bots):
            return name
    return ""


def resolve_current_owner(assignee_candidates: Sequence[str] = (),
                          actor_candidates: Sequence[str] = (),
                          bot_usernames: Iterable[str] = (),
                          fallback: str = "") -> str:
    return resolve_human_owner(assignee_candidates, actor_candidates, bot_usernames) or str(fallback or "")
