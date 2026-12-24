from __future__ import annotations

CARD_FUNCTION_MAX = 6
NAME_MAX_CHARS = 80
DESCRIPTION_MAX_CHARS = 240
KEYWORDS_MAX = 12
TASK_EXAMPLES_MAX = 6
NOT_FOR_MAX = 5
OWNED_ENTITIES_MAX = 8
CHANGE_TYPES_MAX = 6
RESPONSIBILITY_ITEMS_MAX = 8
ROLE_MAX_CHARS = 300
OTHER_CAPABILITIES_MAX = 10
ROUTING_KEYWORDS_MAX = 20
ROUTING_TYPICAL_MAX = 10


def _text_list(value, limit: int = 0) -> list[str]:
    if isinstance(value, str):
        raw = [value]
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raw = []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, dict):
            text = str(item.get("name") or item.get("title")
                       or item.get("description") or "").strip()
        else:
            text = str(item or "").strip()
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
        if limit and len(out) >= limit:
            break
    return out


def _core_functions(result: dict) -> list[dict]:
    out: list[dict] = []

    def _append(item, name: str, desc: str) -> None:
        if not name:
            return
        out.append({
            "name": name[:NAME_MAX_CHARS],
            "description": desc[:DESCRIPTION_MAX_CHARS],
            "keywords": _text_list(item.get("keywords"), limit=KEYWORDS_MAX)
                        if isinstance(item, dict) else [],
            "task_examples": _text_list(
                item.get("task_examples") or item.get("examples"),
                limit=TASK_EXAMPLES_MAX)
                             if isinstance(item, dict) else [],
            "not_for": _text_list(
                item.get("not_for") or item.get("anti_examples"),
                limit=NOT_FOR_MAX)
                       if isinstance(item, dict) else [],
            "owned_entities": _text_list(
                item.get("owned_entities") or item.get("entities"),
                limit=OWNED_ENTITIES_MAX)
                              if isinstance(item, dict) else [],
            "change_types": _text_list(item.get("change_types"),
                                       limit=CHANGE_TYPES_MAX)
                            if isinstance(item, dict) else [],
        })

    raw = result.get("core_functions")
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                name = str(item.get("name") or item.get("title") or "").strip()
                desc = str(item.get("description") or item.get("summary") or "").strip()
            else:
                name, desc = str(item or "").strip(), ""
            _append(item, name, desc)
    if not out:
        for item in (result.get("capabilities") or []):
            if isinstance(item, dict):
                name = str(item.get("name") or item.get("title") or "").strip()
                desc = str(item.get("description") or item.get("summary") or "").strip()
                _append(item, name, desc)
    if not out:
        for name in _text_list(result.get("features"), limit=CARD_FUNCTION_MAX):
            _append({}, name, "")
    return out[:CARD_FUNCTION_MAX]


def _core_responsibilities(result: dict) -> dict:
    raw = result.get("core_responsibilities")
    role = ""
    owns: list[str] = []
    not_owns: list[str] = []
    if isinstance(raw, dict):
        role = str(raw.get("role") or raw.get("summary") or "").strip()
        owns = _text_list(raw.get("owns") or raw.get("responsible_for"),
                          limit=RESPONSIBILITY_ITEMS_MAX)
        not_owns = _text_list(raw.get("not_owns") or raw.get("does_not_own"),
                              limit=RESPONSIBILITY_ITEMS_MAX)
    if not not_owns:
        not_owns = _text_list(result.get("not_owns"),
                              limit=RESPONSIBILITY_ITEMS_MAX)
    return {"role": role[:ROLE_MAX_CHARS], "owns": owns, "not_owns": not_owns}


def _other_capabilities(result: dict, core: list[dict]) -> list[str]:
    out = _text_list(result.get("other_capabilities"),
                     limit=OTHER_CAPABILITIES_MAX)
    if out:
        return out
    core_names = {str(x.get("name") or "").strip().lower() for x in core}
    out = []
    seen = set(core_names)
    for item in (result.get("capabilities") or []):
        if isinstance(item, dict):
            name = str(item.get("name") or item.get("title") or "").strip()
        else:
            name = str(item or "").strip()
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append(name)
        if len(out) >= OTHER_CAPABILITIES_MAX:
            break
    if len(out) < OTHER_CAPABILITIES_MAX:
        for name in _text_list(result.get("features")):
            if name.lower() in seen:
                continue
            seen.add(name.lower())
            out.append(name)
            if len(out) >= OTHER_CAPABILITIES_MAX:
                break
    return out


def _routing_profile(result: dict) -> dict:
    raw = result.get("routing")
    if not isinstance(raw, dict):
        raw = {}
    return {
        "include_keywords": _text_list(
            raw.get("include_keywords") or result.get("include_keywords"),
            limit=ROUTING_KEYWORDS_MAX),
        "exclude_keywords": _text_list(
            raw.get("exclude_keywords") or result.get("exclude_keywords"),
            limit=ROUTING_KEYWORDS_MAX),
        "typical_requests": _text_list(
            raw.get("typical_requests") or raw.get("task_examples"),
            limit=ROUTING_TYPICAL_MAX),
    }


def _presentation_fields(result: dict) -> dict:
    if not isinstance(result, dict):
        return {}
    core = _core_functions(result)
    return {
        "core_functions": core,
        "core_responsibilities": _core_responsibilities(result),
        "other_capabilities": _other_capabilities(result, core),
        "routing": _routing_profile(result),
    }
