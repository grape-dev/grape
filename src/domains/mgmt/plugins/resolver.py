
try:
    from src.kernel.session_manager import db, db_lock
except Exception:
    db = None
    db_lock = None

_SCOPE_ORDER = ["node", "agent", "repo", "personal"]


def _norm_names(names) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    if not names:
        return result
    if isinstance(names, str):
        names = [names]
    for n in names:
        if not isinstance(n, str):
            continue
        for part in n.split(","):
            s = part.strip()
            if not s or s in seen:
                continue
            seen.add(s)
            result.append(s)
    return result


def merge_plugin_scopes(personal=None, repo=None, agent=None, node=None) -> list[dict]:
    merged: dict[str, str] = {}
    for scope in reversed(_SCOPE_ORDER):
        names = {"personal": personal, "repo": repo, "agent": agent, "node": node}[scope]
        for name in _norm_names(names):
            merged[name] = scope
    out: list[dict] = []
    for scope in _SCOPE_ORDER:
        for name, s in merged.items():
            if s == scope:
                out.append({"name": name, "scope": scope})
    return out


def normalize_plugin_names(names) -> list[str]:
    return _norm_names(names)


def parse_plugin_names(raw) -> list[str]:
    if isinstance(raw, str):
        try:
            import json
            raw = json.loads(raw) if raw.strip() else []
        except (TypeError, ValueError):
            raw = [raw] if raw.strip() else []
    if not isinstance(raw, (list, tuple)):
        return []
    return normalize_plugin_names(
        [item.get("name") if isinstance(item, dict) else item for item in raw])


def _load_agent_description() -> dict:
    import json
    import os
    try:
        from src.kernel.config import CONFIG_DIR
        path = os.path.join(CONFIG_DIR, "agent-description.json")
        if not os.path.isfile(path):
            return {}
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _agent_description_meta(data: dict, agent_type: str) -> dict:
    if not isinstance(data, dict) or not isinstance(agent_type, str):
        return {}
    from src.kernel.agent_roles import role_to_legacy, to_role
    role = to_role(agent_type)
    for key in (agent_type, role, role_to_legacy(role)):
        meta = data.get(key)
        if isinstance(meta, dict):
            return meta
    return {}


def get_agent_plugins(agent_type: str) -> list[str]:
    meta = _agent_description_meta(_load_agent_description(), agent_type)
    if not isinstance(meta, dict):
        return []
    return _norm_names(meta.get("plugins"))


def desired_plugins_for_tags(tags) -> list[str]:
    norm: list[str] = []
    for t in tags or []:
        if not isinstance(t, str):
            continue
        s = t.strip().lower()
        if s:
            norm.append(s)
    if not norm or "all" in norm:
        return []
    out: set[str] = set()
    for t in norm:
        out.update(get_agent_plugins(t))
    return sorted(out)


def installed_plugin_names(runtime_id: int = 0) -> list[str]:
    if not runtime_id or runtime_id <= 0 or db is None:
        return []
    try:
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT installed_plugins FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
        if not row or not row[0]:
            return []
        import json as _json
        data = _json.loads(row[0])
        return _norm_names([
            (p.get("name") if isinstance(p, dict) else p) for p in data
        ])
    except Exception:
        return []


def resolve_plugin_credentials(plugin_name: str, personal=None, repo=None,
                               agent=None, node=None) -> dict:
    resolved: dict = {}
    for scope in reversed(_SCOPE_ORDER):
        cfg = {"personal": personal, "repo": repo, "agent": agent, "node": node}[scope]
        if not isinstance(cfg, dict):
            continue
        for k, v in cfg.items():
            if not k:
                continue
            if v is None or (isinstance(v, str) and not v.strip()):
                continue
            resolved[str(k)] = v
    return resolved
