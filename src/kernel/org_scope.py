from __future__ import annotations


def normalize_org_id(value) -> str:
    if isinstance(value, dict):
        value = value.get("org_id")
    if not value:
        return ""
    key = str(value).strip()
    return "" if key in ("0", "None") else key


def engine_visible_for_org(engine, filter_org_id, viewer: str = "") -> bool:
    scope = str((engine or {}).get("scope") or "").strip().lower()
    if scope == "user":
        owner = str((engine or {}).get("owner_name") or "").strip()
        return bool(owner) and owner == str(viewer or "").strip()
    filter_key = normalize_org_id(filter_org_id)
    if not filter_key:
        return True
    return normalize_org_id(engine) in ("", filter_key)


def filter_engines_by_org(engines, filter_org_id, viewer: str = "") -> list:
    return [e for e in (engines or []) if engine_visible_for_org(e, filter_org_id, viewer)]
