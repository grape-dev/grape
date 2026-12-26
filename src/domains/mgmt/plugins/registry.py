from datetime import datetime, timezone
import json
import re

from src.kernel.config import log
from src.kernel.id_gen import uuid7_str
from src.kernel.ttl_cache import TTLCache, env_ttl_seconds
from src.kernel.plugin_scope import (INSTALL_SCOPE_BY_MARKET, normalize_scope_owner,
                                     visibility_sql as _visibility_sql)

try:
    from src.kernel.session_manager import db, db_lock
except Exception:
    db = None
    db_lock = None

_PLUGIN_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def _credential_identity(item: dict) -> str:
    return str(item.get("key") or item.get("name") or "").strip()


def _credential_label(item: dict, key: str) -> str:
    for field in ("label", "display_name", "description"):
        value = str(item.get(field) or "").strip()
        if value:
            return value
    return key


def _normalize_credentials_input(raw_creds) -> list:
    if isinstance(raw_creds, dict):
        expanded = []
        for name, spec in raw_creds.items():
            if isinstance(spec, dict):
                expanded.append({**spec, "name": str(name)})
            else:
                expanded.append({"name": str(name), "required": bool(spec)})
        return expanded
    return raw_creds


def _bundled_skill_identity(item: dict) -> str:
    return str(item.get("skill_name") or item.get("name") or "").strip()


def parse_plugin_manifest(manifest: dict) -> tuple[dict, list[str]]:
    errors: list[str] = []
    if not isinstance(manifest, dict):
        return {}, ["plugin.json 必须是 JSON 对象"]
    name = str(manifest.get("name", "")).strip()
    if not name:
        errors.append("name 字段不能为空")
    elif not _PLUGIN_NAME_RE.match(name):
        errors.append("name 仅允许小写字母、数字、连字符，且以字母/数字开头")
    version = str(manifest.get("version", "") or "1.0.0").strip()

    credentials = []
    raw_creds = _normalize_credentials_input(manifest.get("credentials") or [])
    if not isinstance(raw_creds, list):
        errors.append("credentials 必须是数组或 A1 对象表")
    else:
        seen_keys: set[str] = set()
        for item in raw_creds:
            if not isinstance(item, dict):
                errors.append("credentials 条目缺少 key 或 name")
                continue
            key = _credential_identity(item)
            if not key:
                errors.append("credentials 条目缺少 key 或 name")
                continue
            if key in seen_keys:
                errors.append(f"credentials key 重复: {key}")
                continue
            seen_keys.add(key)
            credentials.append({
                "key": key,
                "label": _credential_label(item, key),
                "required": bool(item.get("required", False)),
            })

    bundled = []
    raw_bundled = manifest.get("bundled_skills") or []
    if not isinstance(raw_bundled, list):
        errors.append("bundled_skills 必须是数组")
    else:
        seen_skills: set[str] = set()
        for item in raw_bundled:
            if not isinstance(item, dict):
                errors.append("bundled_skills 条目缺少 skill_name 或 name")
                continue
            sn = _bundled_skill_identity(item)
            if not sn:
                errors.append("bundled_skills 条目缺少 skill_name 或 name")
                continue
            if sn in seen_skills:
                errors.append(f"bundled_skills skill_name 重复: {sn}")
                continue
            seen_skills.add(sn)
            bundled.append({
                "skill_name": sn,
                "display_name": str(item.get("display_name", "") or sn),
                "description": str(item.get("description", "") or ""),
                "agent_type": str(item.get("agent_type", "") or ""),
            })

    normalized = {
        "name": name,
        "version": version,
        "display_name": str(manifest.get("display_name", "") or name),
        "description": str(manifest.get("description", "") or ""),
        "author": str(manifest.get("author", "") or ""),
        "credentials": credentials,
        "bundled_skills": bundled,
    }
    return normalized, errors


def _invalidate_capability_cache() -> None:
    try:
        _PLUGIN_SOURCE_CACHE.invalidate()
    except Exception as exc:
        log.warning(
            "plugin_skill_source_cache_invalidate_failed",
            extra={
                "event": "plugin_skill_source_cache_invalidate_failed",
                "cache": _PLUGIN_SOURCE_CACHE.name,
                "error_type": type(exc).__name__,
                "error": str(exc)[:200],
            },
        )
    try:
        from src.domains.runtime.engine.plugin_state import invalidate_plugin_cache
        invalidate_plugin_cache()
    except ImportError:
        log.warning("plugin capability cache unavailable in worker process")


def install_plugin(manifest: dict, source: str = "market",
                   create_skill_rows: bool = True,
                   scope: str = "org", owner_id: str = "") -> dict:
    normalized, errors = parse_plugin_manifest(manifest)
    if errors:
        return {"ok": False, "errors": errors}
    scope, owner_id = normalize_scope_owner(scope, owner_id)
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_plugin_registry (id, name, scope, owner_id, version, display_name, description, author, "
            "credentials_json, bundled_skills_json, status, source, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(name, scope, owner_id) DO UPDATE SET version=excluded.version, "
            "display_name=excluded.display_name, description=excluded.description, "
            "author=excluded.author, credentials_json=excluded.credentials_json, "
            "bundled_skills_json=excluded.bundled_skills_json, status='installed', "
            "updated_at=excluded.updated_at",
            (uuid7_str(), normalized["name"], scope, owner_id,
             normalized["version"], normalized["display_name"],
             normalized["description"], normalized["author"],
             json.dumps(normalized["credentials"], ensure_ascii=False),
             json.dumps(normalized["bundled_skills"], ensure_ascii=False),
             "installed", source, now, now))
        c.execute("SELECT id FROM grape_t_plugin_registry WHERE name=? AND scope=? AND owner_id=?",
                  (normalized["name"], scope, owner_id))
        plugin_id = c.fetchone()[0]
        c.execute("DELETE FROM grape_t_plugin_skill WHERE plugin_id=?", (plugin_id,))
        for bs in normalized["bundled_skills"]:
            sn = bs["skill_name"]
            row = c.execute(
                "SELECT id FROM skill WHERE skill_name=? AND is_active=1 LIMIT 1",
                (sn,)).fetchone()
            created = 0
            if create_skill_rows and not row:
                c.execute(
                    "INSERT INTO skill (skill_name, display_name, description, agent_type, "
                    "scope, owner_id, is_active, like_count) VALUES (?,?,?,?,?,?,1,0)",
                    (sn, bs["display_name"],
                     bs["description"] or f"插件 {normalized['display_name']} 捆绑技能",
                     bs["agent_type"] or "auto", "official", ""))
                created = 1
            c.execute(
                "INSERT OR IGNORE INTO grape_t_plugin_skill (plugin_id, skill_name, created_by_plugin) "
                "VALUES (?,?,?)", (plugin_id, sn, created))
        db.commit()
    log.info(f"plugin installed: {normalized['name']} v{normalized['version']} "
             f"scope={scope} owner={owner_id or '-'}")
    _invalidate_capability_cache()
    _repo_key = owner_id if scope == "repo" else ""
    _user_id = owner_id if scope == "user" else ""
    return {"ok": True, "plugin": get_plugin(normalized["name"], _repo_key, _user_id)}


def _scene_referenced_skills(skill_names: list[str]) -> set[str]:
    if not skill_names:
        return set()
    wanted = set(skill_names)
    referenced: set[str] = set()
    try:
        with db_lock:
            rows = db.cursor().execute(
                "SELECT nodes_json FROM devops_pipeline_scene WHERE is_active=1").fetchall()
        for (nodes_json,) in rows:
            try:
                nodes = json.loads(nodes_json or "[]")
            except Exception:
                continue
            if not isinstance(nodes, list):
                continue
            for n in nodes:
                if isinstance(n, dict) and (n.get("skill") or "") in wanted:
                    referenced.add(n["skill"])
    except Exception as e:
        log.warning(f"_scene_referenced_skills failed: {e}")
    return referenced


def uninstall_plugin(name: str, scope: str = "", owner_id: str = "") -> dict:
    _scope = str(scope or "").strip()
    _owner = str(owner_id or "").strip()
    with db_lock:
        c = db.cursor()
        if _scope:
            rows = list(c.execute(
                "SELECT id FROM grape_t_plugin_registry WHERE name=? AND scope=? AND owner_id=?",
                (name, _scope, _owner)))
        else:
            rows = list(c.execute(
                "SELECT id FROM grape_t_plugin_registry WHERE name=?", (name,)))
        if not rows:
            return {"ok": False, "errors": [f"插件不存在: {name}"]}
        plugin_ids = [r[0] for r in rows]
        id_placeholders = ",".join("?" for _ in plugin_ids)
        c.execute(
            "SELECT DISTINCT ps.skill_name FROM grape_t_plugin_skill ps "
            f"WHERE ps.plugin_id IN ({id_placeholders}) AND ps.created_by_plugin=1 "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM grape_t_plugin_skill ps2 "
            "  WHERE ps2.skill_name=ps.skill_name AND ps2.plugin_id NOT IN ("
            f"    {id_placeholders}))",
            (*plugin_ids, *plugin_ids))
        created_skills = [r[0] for r in c]
    protected = _scene_referenced_skills(created_skills)
    removable = [sn for sn in created_skills if sn not in protected]
    with db_lock:
        c = db.cursor()
        id_placeholders = ",".join("?" for _ in plugin_ids)
        for sn in removable:
            c.execute("DELETE FROM skill WHERE skill_name=? AND scope='official'", (sn,))
        c.execute(f"DELETE FROM grape_t_plugin_skill WHERE plugin_id IN ({id_placeholders})",
                  tuple(plugin_ids))
        c.execute(f"DELETE FROM grape_t_plugin_registry WHERE id IN ({id_placeholders})",
                  tuple(plugin_ids))
        db.commit()
    _invalidate_capability_cache()
    log.info(f"plugin uninstalled: {name} (rows={len(plugin_ids)}, "
             f"bundled skill rows removed: {len(removable)}, "
             f"kept for scene references: {sorted(protected)})")
    return {"ok": True, "removed_skill_names": removable,
            "kept_skill_names": sorted(protected)}


_PLUGIN_STATUSES = ("installed", "disabled")


def set_plugin_status(name: str, status: str, scope: str = "",
                      owner_id: str = "") -> dict:
    if status not in _PLUGIN_STATUSES:
        return {"ok": False, "errors": [f"非法插件状态: {status}（允许 installed/disabled）"]}
    if db is None:
        return {"ok": False, "errors": ["插件注册表不可用"]}
    now = datetime.now(timezone.utc).isoformat()
    _scope = str(scope or "").strip()
    _owner = str(owner_id or "").strip()
    with db_lock:
        c = db.cursor()
        if _scope:
            rows = list(c.execute(
                "SELECT id, status FROM grape_t_plugin_registry "
                "WHERE name=? AND scope=? AND owner_id=?",
                (name, _scope, _owner)))
        else:
            rows = list(c.execute(
                "SELECT id, status FROM grape_t_plugin_registry WHERE name=?",
                (name,)))
        if not rows:
            return {"ok": False, "errors": [f"插件不存在: {name}"]}
        changed_ids = [r[0] for r in rows if (r[1] or "installed") != status]
        if changed_ids:
            placeholders = ",".join("?" for _ in changed_ids)
            c.execute(
                f"UPDATE grape_t_plugin_registry SET status=?, updated_at=? "
                f"WHERE id IN ({placeholders})",
                (status, now, *changed_ids))
            db.commit()
    changed = bool(changed_ids)
    if changed:
        _invalidate_capability_cache()
        log.info(f"plugin status changed: {name} -> {status}")
    return {"ok": True, "name": name, "status": status, "changed": changed}


def sync_installed_version(name: str, market_scope: str, owner_id: str,
                           version: str) -> int:
    reg_scope = INSTALL_SCOPE_BY_MARKET.get(str(market_scope or ""), "org")
    version = str(version or "").strip()
    if db is None or db_lock is None or not version:
        return 0
    _, owner = normalize_scope_owner(reg_scope, owner_id)
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        cur = db.cursor().execute(
            "UPDATE grape_t_plugin_registry SET version=?, updated_at=? "
            "WHERE name=? AND scope=? AND owner_id=?",
            (version, now, name, reg_scope, owner))
        db.commit()
        rowcount = cur.rowcount or 0
    if rowcount:
        _invalidate_capability_cache()
    return rowcount


def get_plugin(name: str, repo_key: str = "", user_id: str = "") -> dict | None:
    visible, params = _visibility_sql(repo_key, user_id)
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT id, name, version, display_name, description, author, "
            "credentials_json, bundled_skills_json, status, source, scope, owner_id "
            f"FROM grape_t_plugin_registry WHERE name=? AND {visible} "
            "ORDER BY CASE scope WHEN 'user' THEN 0 WHEN 'repo' THEN 1 ELSE 2 END, "
            "updated_at DESC, id DESC LIMIT 1",
            (name, *params)).fetchone()
    if not row:
        return None
    return _row_to_plugin(row)


def list_plugins(repo_key: str = "", user_id: str = "") -> list[dict]:
    visible, params = _visibility_sql(repo_key, user_id)
    with db_lock:
        c = db.cursor()
        rows = list(c.execute(
            "SELECT id, name, version, display_name, description, author, "
            "credentials_json, bundled_skills_json, status, source, scope, owner_id "
            f"FROM grape_t_plugin_registry WHERE {visible} "
            "ORDER BY created_at DESC, id DESC", tuple(params)))
    return [_row_to_plugin(r) for r in rows]


def _row_to_plugin(row) -> dict:
    try:
        credentials = json.loads(row[6]) if row[6] else []
    except Exception:
        credentials = []
    try:
        bundled = json.loads(row[7]) if row[7] else []
    except Exception:
        bundled = []
    return {
        "id": row[0], "name": row[1], "version": row[2], "display_name": row[3],
        "description": row[4] or "", "author": row[5] or "",
        "credentials": credentials, "bundled_skills": bundled,
        "status": row[8] or "installed", "source": row[9] or "market",
        "scope": row[10] or "org", "owner_id": row[11] or "",
    }


_PLUGIN_SOURCE_CACHE = TTLCache(
    "plugin-skill-source",
    ttl_provider=lambda: env_ttl_seconds("SKILL_PLUGIN_SOURCE_CACHE_TTL"),
)


def plugin_skill_source_map() -> dict[str, str]:
    return _PLUGIN_SOURCE_CACHE.get_or_compute("all", _load_plugin_skill_source_map)


def _load_plugin_skill_source_map() -> dict[str, str]:
    with db_lock:
        c = db.cursor()
        rows = c.execute(
            "SELECT ps.skill_name, p.display_name FROM grape_t_plugin_skill ps "
            "JOIN grape_t_plugin_registry p ON p.id=ps.plugin_id "
            "WHERE p.status='installed'").fetchall()
    return {r[0]: (r[1] or "") for r in rows}
