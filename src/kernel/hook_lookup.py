
from __future__ import annotations

from typing import Callable

URL_FIELD = "url"

CONFIG_URL_FIELD = "config.url"


class HookLookupUncertain(RuntimeError):
    pass


def hook_url(hook: dict, field: str = URL_FIELD) -> str:
    if not isinstance(hook, dict):
        return ""
    if field == CONFIG_URL_FIELD:
        cfg = hook.get("config")
        return str((cfg or {}).get("url") or "") if isinstance(cfg, dict) else ""
    return str(hook.get(field) or "")


def pick_hook_id(payload, matches: Callable[[dict], bool], *,
                 label: str, owner: str = "", repo: str = "") -> "int | None":
    where = f"{owner}/{repo}" if (owner or repo) else ""
    if not isinstance(payload, list):
        raise HookLookupUncertain(f"{label}: unexpected hooks payload for {where}")
    if not payload:
        return None
    for hook in payload:
        if not isinstance(hook, dict):
            raise HookLookupUncertain(f"{label}: non-dict hook entry for {where}")
        if not matches(hook):
            continue
        hook_id = hook.get("id")
        if not hook_id:
            raise HookLookupUncertain(
                f"{label}: matched hook without id for {where}")
        return hook_id
    return None
