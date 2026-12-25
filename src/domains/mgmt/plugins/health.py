import json


def _parse_names(raw, key: str = "name") -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return []
    if not isinstance(raw, list):
        return []
    names = []
    for item in raw:
        if isinstance(item, dict):
            v = item.get(key)
        else:
            v = item
        if isinstance(v, str) and v.strip():
            names.append(v.strip())
    return sorted(set(names))


def derive_plugin_health(installed_raw, desired_raw) -> dict:
    installed = _parse_names(installed_raw)
    desired = _parse_names(desired_raw)
    installed_set = set(installed)
    missing = [d for d in desired if d not in installed_set]
    desired_set = set(desired)
    extra = [i for i in installed if i not in desired_set]
    return {
        "installed": installed,
        "desired": desired,
        "missing": missing,
        "extra": extra,
        "healthy": not missing,
    }
