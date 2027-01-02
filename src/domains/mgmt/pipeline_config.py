import json
import os
import time
import threading
from contextlib import contextmanager
from typing import Optional

from src.kernel.config import CONFIG_DIR, log
from src.kernel.scene_cache_defaults import SCENE_CACHE_TTL_SECONDS

_PIPELINES_PATH = os.path.join(CONFIG_DIR, "pipelines.json")
_LEGACY_PATH = os.path.join(CONFIG_DIR, "agent-skill-mapping.json")

NODE_COLORS = {
    "vod": "var(--pk)",
    "issue": "var(--r)",
    "coding": "var(--a)",
    "qa": "var(--pu)",
    "sre": "var(--or)",
    "chat": "var(--sk)",
}


_SCENE_CACHE_TTL = SCENE_CACHE_TTL_SECONDS
_SCENE_CACHE: dict[tuple, tuple] = {}
_SCENE_CACHE_LOCK = threading.Lock()

_SCENE_COLUMNS_CACHE: set[str] | None = None
_SCENE_COLUMNS_CACHE_KEY = None
_SCENE_COLUMNS_LOCK = threading.Lock()


def _columns_cache_key(db):
    ident = getattr(db, "connection_identity", None)
    if callable(ident):
        try:
            return ident()
        except Exception:
            pass
    return ("id", id(db))


def _get_scene_columns() -> set[str]:
    global _SCENE_COLUMNS_CACHE, _SCENE_COLUMNS_CACHE_KEY
    db, lock = _db()
    key = _columns_cache_key(db)
    if _SCENE_COLUMNS_CACHE is not None and _SCENE_COLUMNS_CACHE_KEY == key:
        return _SCENE_COLUMNS_CACHE

    cols: set[str] = set()
    probed = False
    acquired = lock.acquire(timeout=30)
    try:
        if acquired:
            c = db.cursor()
            try:
                c.execute("SHOW COLUMNS FROM devops_pipeline_scene")
                cols = {r[0] for r in c.fetchall()}
                probed = True
            except Exception:
                try:
                    cols = {r[1] for r in c.execute(
                        "PRAGMA table_info(devops_pipeline_scene)").fetchall()}
                    probed = True
                except Exception:
                    probed = False
        else:
            log.warning("_get_scene_columns: db_lock acquire timed out (30s), returning empty column set")
    finally:
        if acquired:
            lock.release()

    if not probed or not cols:
        return cols

    with _SCENE_COLUMNS_LOCK:
        _SCENE_COLUMNS_CACHE = cols
        _SCENE_COLUMNS_CACHE_KEY = key
        return cols


def _cache_get(scene_id: str, repo_key: str):
    key = (scene_id, repo_key)
    now = time.time()
    with _SCENE_CACHE_LOCK:
        entry = _SCENE_CACHE.get(key)
        if entry is not None and entry[1] > now:
            return entry[0], True
        if entry is not None:
            del _SCENE_CACHE[key]
    return None, False


def _cache_put(scene_id: str, repo_key: str, result):
    key = (scene_id, repo_key)
    expiry = time.time() + _SCENE_CACHE_TTL
    with _SCENE_CACHE_LOCK:
        _SCENE_CACHE[key] = (result, expiry)


def invalidate_scene_cache(scene_id: str = "", repo_key: str = ""):
    with _SCENE_CACHE_LOCK:
        if not scene_id and not repo_key:
            _SCENE_CACHE.clear()
        else:
            keys_to_del = []
            for key in _SCENE_CACHE:
                if scene_id and repo_key:
                    if key == (scene_id, repo_key):
                        keys_to_del.append(key)
                elif repo_key:
                    if key[1] == repo_key:
                        keys_to_del.append(key)
                elif scene_id:
                    if key[0] == scene_id:
                        keys_to_del.append(key)
            for key in keys_to_del:
                del _SCENE_CACHE[key]
    try:
        from src.domains.runtime.public import invalidate_scene_cache as _invalidate_runtime_scene_cache
        _invalidate_runtime_scene_cache(scene_id, repo_key)
    except Exception as exc:
        log.warning("invalidate runtime scene_cache failed: %s", exc)
    try:
        from src.domains.mgmt.plugins.read_cache import invalidate_plugin_usage_cache
        invalidate_plugin_usage_cache()
    except Exception as exc:
        log.warning(
            "invalidate plugin usage cache failed: %s",
            exc,
            extra={
                "event": "ttl_cache_invalidate_failed",
                "cache": "plugin-usage",
                "error_type": type(exc).__name__,
                "error": str(exc)[:200],
            },
        )
    try:
        from src.domains.mgmt.user.db import invalidate_skill_scene_caches
        invalidate_skill_scene_caches()
    except Exception as exc:
        log.warning(
            "invalidate skill scene stats cache failed: %s",
            exc,
            extra={
                "event": "ttl_cache_invalidate_failed",
                "cache": "skill-scene-stats",
                "error_type": type(exc).__name__,
                "error": str(exc)[:200],
            },
        )
    try:
        from src.domains.mgmt.routes.skills import invalidate_skill_read_caches
        invalidate_skill_read_caches()
    except Exception as exc:
        log.warning(
            "invalidate skill read caches failed: %s",
            exc,
            extra={
                "event": "ttl_cache_invalidate_failed",
                "cache": "skills-featured,skill-agent-stats",
                "error_type": type(exc).__name__,
                "error": str(exc)[:200],
            },
        )


def _db():
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("mgmt")
    return db, db_lock


@contextmanager
def _read_cursor():
    from src.kernel.db_registry import cursor_for
    with cursor_for("mgmt", hold_process_lock=False) as c:
        yield c


def _load_pipelines_file() -> dict:
    try:
        with open(_PIPELINES_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log.warning(f"pipelines.json load failed ({e})")
        return {"scenes": {}}


def _load_legacy() -> dict:
    try:
        with open(_LEGACY_PATH, "r", encoding="utf-8") as f:
            legacy = json.load(f)
        scenes = {}
        for scene_id, scene in legacy.get("scenes", {}).items():
            mapping = scene.get("mapping", {})
            node_ids = list(mapping.keys())
            nodes = []
            for i, nid in enumerate(node_ids):
                next_id = node_ids[i + 1] if i + 1 < len(node_ids) else "done"
                nodes.append({
                    "id": nid, "tag": nid, "skill": mapping[nid],
                    "mode": "emit", "next": next_id,
                    "handoff": "a2a" if next_id != "done" else "complete",
                })
            scenes[scene_id] = {"name": scene.get("name", scene_id), "nodes": nodes,
                                "onboarding": scene.get("onboarding", "repo-onboarding")}
        return {"scenes": scenes}
    except Exception as e:
        log.warning(f"legacy mapping load failed: {e}")
        return {"scenes": {}}


def _load_official_scene_from_market(scene_id: str) -> Optional[dict]:
    db, lock = _db()
    with lock:
        c = db.cursor()
        try:
            c.execute(
                "SELECT name, display_name, description, nodes_json, onboarding, scope FROM scene_market "
                "WHERE name=? AND source='official' AND is_active=1 LIMIT 1", (scene_id,))
            row = c.fetchone()
            if row:
                scope = (row[5] or "official").lower()
                if scope == "org":
                    return None
                nodes = json.loads(row[3] or "[]") if row[3] else []
                return {
                    "scene_id": scene_id, "name": row[0],
                    "display_name": row[1] or row[0], "description": row[2] or "",
                    "nodes": nodes, "onboarding": row[4] or "repo-onboarding",
                    "scene_type": "standard",
                }
        except Exception as e:
            log.warning(f"_load_official_scene_from_market failed: {e}")
    return None


def _repo_is_org_repo(repo_key: str) -> bool:
    if not repo_key:
        return False
    try:
        from src.domains.mgmt.user.org_db import get_managed_repo_binding
        return bool((get_managed_repo_binding(repo_key) or {}).get("is_org_repo"))
    except Exception as e:
        log.warning(f"_repo_is_org_repo lookup failed (treat as non-org): repo={repo_key} err={e}")
        return False


def scene_is_org_scoped(scene_id: str) -> bool:
    sid = (scene_id or "").strip()
    if not sid:
        return False
    db, lock = _db()
    try:
        with lock:
            c = db.cursor()
            c.execute(
                "SELECT 1 FROM devops_pipeline_scene "
                "WHERE scene_id=? AND is_active=1 AND scene_type='org' LIMIT 1",
                (sid,))
            if c.fetchone():
                return True
    except Exception as e:
        log.warning(f"scene_is_org_scoped: repo scene lookup failed scene={sid}: {e}")
    try:
        with lock:
            c = db.cursor()
            c.execute(
                "SELECT scope FROM scene_market "
                "WHERE name=? AND source='official' AND is_active=1 LIMIT 1",
                (sid,))
            row = c.fetchone()
        if row and str(row[0] or "").strip().lower() == "org":
            return True
    except Exception as e:
        log.warning(f"scene_is_org_scoped: market lookup failed scene={sid}: {e}")
    try:
        scene = (_load_pipelines_file().get("scenes") or {}).get(sid)
        if isinstance(scene, dict) and str(scene.get("scene_type") or "").strip().lower() == "org":
            return True
    except Exception as e:
        log.warning(f"scene_is_org_scoped: file lookup failed scene={sid}: {e}")
    return False


def _scene_search_where(q: str, cols: set[str], created_by: str = "") -> tuple[str, list]:
    parts = []
    params: list = []
    if q:
        like = f"%{q}%"
        fields = ["name", "description"]
        if "display_name" in cols:
            fields.append("display_name")
        parts.append("(" + " OR ".join(f"{f} LIKE ?" for f in fields) + ")")
        params.extend([like] * len(fields))
    if created_by and "created_by" in cols:
        parts.append("created_by = ?")
        params.append(created_by)
    if not parts:
        return "", []
    return " AND " + " AND ".join(parts), params


def _parse_scene_naming(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


def _parse_scene_nodes(nodes_json):
    """解析 nodes_json，返回 ``(nodes, node_count)``；非法/非列表按零节点处理。"""
    if not nodes_json:
        return None, 0
    try:
        parsed = json.loads(nodes_json)
    except Exception:
        return None, 0
    if not isinstance(parsed, list):
        return None, 0
    return parsed, len(parsed)


def _query_scenes_from_db(repo_key: str = "", limit: int = None, offset: int = 0,
                          q: str = "", sort: str = "id", minimal: bool = False,
                          created_by: str = "") -> list[dict]:
    """Query repo-scoped scenes from DB (scenes only bound to repo_key).

    Official scenes are templates in scene_market, not shown as repo scenes.
    Issue #501 分页：limit 非 None 时 SQL LIMIT/OFFSET（ORDER BY id 稳定排序，
    UNIQUE(scene_id, repo_key) 保证无重复行，页边界不漂移）；不带 limit 全量
    （其余 9 个共享调用点零改动）。LIMIT/OFFSET 为 SQLite/MySQL 通用语法。
    Issue #501 增量（场景检索）：q 非空时 name/display_name/description 三字段
    LIKE 过滤（与 _count_scenes_from_db 同一 WHERE 片段，两处必须同步）；
    sort: id（默认，稳定序）/ latest（created_at DESC, id DESC 兜底并列）。
    q 与 sort 仅由路由层传入，其余调用点默认值零改动。
    Issue #501 增量（C 方案）：minimal=True 时 nodes 字段固定返回空列表，
    nodes_json 仍轻量解析用于计算 node_count（不把节点列表放进响应）。
    """
    rows = []
    _has_dn = False
    _has_ao = False
    _has_cb = False
    _has_icon = False
    _has_st = False
    _has_pr_sub = False
    _has_linked_repos = False
    _has_naming = False
    _has_ca = False
    _has_pin = False
    _has_pinat = False
    _cols = _get_scene_columns() if repo_key else set()
    with _read_cursor() as c:
        try:
            if repo_key:
                _has_dn = "display_name" in _cols
                _has_ao = "advanced_options" in _cols
                _has_cb = "created_by" in _cols
                _has_icon = "icon" in _cols
                _has_st = "scene_type" in _cols
                _has_pr_sub = "pr_subscription_enabled" in _cols
                _has_linked_repos = "linked_repos" in _cols
                _has_naming = "naming" in _cols
                _has_ca = "created_at" in _cols
                _has_pin = "is_pinned" in _cols
                _has_pinat = "pinned_at" in _cols
                _extra = ""
                if _has_dn: _extra += ", display_name"
                if _has_ao: _extra += ", advanced_options"
                if _has_cb: _extra += ", created_by"
                if _has_icon: _extra += ", icon"
                if _has_st: _extra += ", scene_type"
                if _has_pr_sub: _extra += ", pr_subscription_enabled"
                if _has_linked_repos: _extra += ", linked_repos"
                if _has_naming: _extra += ", naming"
                if _has_pin: _extra += ", is_pinned"
                if _has_pinat: _extra += ", pinned_at"
                if _has_ca and sort == "latest": _extra += ", created_at"
                _where_extra, _q_params = _scene_search_where(q, _cols, created_by)
                _params = [repo_key] + _q_params
                if _has_pin:
                    if _has_pinat:
                        _order = ("ORDER BY is_pinned DESC, pinned_at DESC, created_at DESC, id DESC"
                                  if sort == "latest" else "ORDER BY is_pinned DESC, pinned_at DESC, id")
                    else:
                        _order = ("ORDER BY is_pinned DESC, created_at DESC, id DESC"
                                  if sort == "latest" else "ORDER BY is_pinned DESC, id")
                else:
                    _order = "ORDER BY id" if sort != "latest" else "ORDER BY created_at DESC, id DESC"
                _limit_sql = " LIMIT ? OFFSET ?" if limit is not None else ""
                if limit is not None:
                    _params = _params + [int(limit), int(offset)]
                c.execute(
                    f"SELECT scene_id, name, description, nodes_json, onboarding{_extra} FROM devops_pipeline_scene "
                    f"WHERE is_active=1 AND repo_key=?{_where_extra} {_order}{_limit_sql}",
                    tuple(_params))
                rows.extend(c.fetchall())
        except Exception as e:
            log.warning(f"_query_scenes_from_db failed: {e}")
    result = []
    seen_ids = set()
    for r in rows:
        scene_id = r[0]
        if scene_id in seen_ids:
            continue
        seen_ids.add(scene_id)
        parsed_nodes, node_count = _parse_scene_nodes(r[3])
        nodes = [] if minimal else (parsed_nodes or [])
        # Parse advanced_options for work_branch
        work_branch = "main"
        col_offset = 5
        if _has_dn and len(r) > col_offset:
            col_offset += 1
        if _has_ao and len(r) > col_offset:
            try:
                opts = json.loads(r[col_offset] or "{}")
                work_branch = opts.get("work_branch", "main") or "main"
            except Exception:
                pass
            col_offset += 1
        created_by = ""
        if _has_cb and len(r) > col_offset:
            created_by = r[col_offset] or ""
            col_offset += 1
        icon = ""
        if _has_icon and len(r) > col_offset:
            icon = r[col_offset] or ""
            col_offset += 1
        scene_type = "standard"
        if _has_st and len(r) > col_offset:
            scene_type = r[col_offset] or "standard"
            col_offset += 1
        pr_subscription_enabled = 0
        if _has_pr_sub and len(r) > col_offset:
            pr_subscription_enabled = int(r[col_offset] or 0)
            col_offset += 1
        linked_repos = []
        if _has_linked_repos and len(r) > col_offset:
            try:
                linked_repos = json.loads(r[col_offset] or "[]") if r[col_offset] else []
            except Exception:
                linked_repos = []
            col_offset += 1
        naming = {}
        if _has_naming and len(r) > col_offset:
            naming = _parse_scene_naming(r[col_offset])
            col_offset += 1
        is_pinned = 0
        if _has_pin and len(r) > col_offset:
            is_pinned = int(r[col_offset] or 0)
            col_offset += 1
        pinned_at = ""
        if _has_pinat and len(r) > col_offset:
            pinned_at = r[col_offset] or ""
            col_offset += 1
        result.append({
            "scene_id": scene_id, "name": r[1], "description": r[2],
            "display_name": (r[5] if _has_dn and len(r) > 5 else "") or r[1],
            "nodes": nodes, "node_count": node_count, "onboarding": r[4] or "repo-onboarding",
            "work_branch": work_branch, "created_by": created_by,
            "icon": icon, "scene_type": scene_type,
            "pr_subscription_enabled": pr_subscription_enabled,
            "linked_repos": linked_repos,
            "naming": naming,
            "is_pinned": is_pinned,
            "pinned_at": pinned_at,
        })
    return result


def _query_scene_by_id(scene_id: str, repo_key: str = "") -> Optional[dict]:
    _cols = _get_scene_columns()
    _has_dn = "display_name" in _cols
    _has_st = "scene_type" in _cols
    _has_pr_sub = "pr_subscription_enabled" in _cols
    _has_linked_repos = "linked_repos" in _cols
    _has_ao = "advanced_options" in _cols
    _has_naming = "naming" in _cols
    _extra = ", display_name" if _has_dn else ""
    if _has_st:
        _extra += ", scene_type"
    if _has_pr_sub:
        _extra += ", pr_subscription_enabled"
    if _has_linked_repos:
        _extra += ", linked_repos"
    if _has_ao:
        _extra += ", advanced_options"
    if _has_naming:
        _extra += ", naming"
    db, lock = _db()
    with lock:
        c = db.cursor()
        try:
            c.execute(
                f"SELECT scene_id, name, description, nodes_json, onboarding{_extra} FROM devops_pipeline_scene "
                "WHERE is_active=1 AND scene_id=? AND repo_key=? "
                "ORDER BY updated_at DESC, id DESC LIMIT 1",
                (scene_id, repo_key))
            row = c.fetchone()
            if row:
                nodes = json.loads(row[3] or "[]") if row[3] else []
                _scene_type = "standard"
                _pr_sub = 0
                _linked_repos = []
                _advanced_options: dict = {}
                _col_idx = 5  # after onboarding (index 4)
                if _has_dn:
                    _col_idx += 1
                if _has_st and len(row) > _col_idx:
                    _scene_type = row[_col_idx] or "standard"
                    _col_idx += 1
                if _has_pr_sub and len(row) > _col_idx:
                    _pr_sub = int(row[_col_idx] or 0)
                    _col_idx += 1
                if _has_linked_repos and len(row) > _col_idx:
                    try:
                        _linked_repos = json.loads(row[_col_idx] or "[]") if row[_col_idx] else []
                    except Exception:
                        _linked_repos = []
                    _col_idx += 1
                if _has_ao and len(row) > _col_idx:
                    try:
                        _ao = json.loads(row[_col_idx] or "{}") if row[_col_idx] else {}
                        _advanced_options = _ao if isinstance(_ao, dict) else {}
                    except Exception:
                        _advanced_options = {}
                    _col_idx += 1
                _naming = {}
                if _has_naming and len(row) > _col_idx:
                    _naming = _parse_scene_naming(row[_col_idx])
                return {
                    "scene_id": row[0], "name": row[1], "description": row[2],
                    "display_name": (row[5] if _has_dn and len(row) > 5 else "") or row[1],
                    "nodes": nodes, "onboarding": row[4] or "repo-onboarding",
                    "scene_type": _scene_type,
                    "pr_subscription_enabled": _pr_sub,
                    "linked_repos": _linked_repos,
                    "advanced_options": _advanced_options,
                    "naming": _naming,
                }
        except Exception as e:
            log.warning(f"_query_scene_by_id failed: {e}")
    return None


def _count_scenes_from_db(repo_key: str = "", q: str = "", created_by: str = "") -> int:
    if not repo_key:
        return 0
    db, lock = _db()
    with lock:
        c = db.cursor()
        try:
            _where_extra, _q_params = _scene_search_where(q, _get_scene_columns(), created_by)
            c.execute(
                "SELECT COUNT(*) FROM devops_pipeline_scene "
                f"WHERE is_active=1 AND repo_key=?{_where_extra}",
                tuple([repo_key] + _q_params))
            row = c.fetchone()
            return int(row[0]) if row else 0
        except Exception as e:
            log.warning(f"_count_scenes_from_db failed: {e}")
            return 0


def count_scene_scopes(repo_key: str = "", q: str = "", created_by: str = "",
                       mine: str = "") -> dict:
    if not repo_key:
        return {"total": 0}
    cols = _get_scene_columns()
    q_where, q_params = _scene_search_where(q, cols, "")
    has_cb = "created_by" in cols
    scope_user = created_by or mine
    with _read_cursor() as c:
        try:
            if has_cb and scope_user:
                c.execute(
                    "SELECT COUNT(*), COALESCE(SUM(CASE WHEN created_by=? THEN 1 ELSE 0 END), 0) "
                    "FROM devops_pipeline_scene "
                    f"WHERE is_active=1 AND repo_key=?{q_where}",
                    tuple([scope_user, repo_key] + q_params))
                row = c.fetchone()
                base = int(row[0] or 0) if row else 0
                scoped = int(row[1] or 0) if row else 0
            else:
                c.execute(
                    "SELECT COUNT(*) FROM devops_pipeline_scene "
                    f"WHERE is_active=1 AND repo_key=?{q_where}",
                    tuple([repo_key] + q_params))
                row = c.fetchone()
                base = int(row[0] or 0) if row else 0
                scoped = base
        except Exception as e:
            log.warning(f"count_scene_scopes failed: {e}")
            if created_by:
                return {"total": 0, "all_total": 0}
            if mine:
                return {"total": 0, "mine_total": 0}
            return {"total": 0}
    if created_by:
        return {"total": scoped, "all_total": base}
    if mine:
        return {"total": base, "mine_total": scoped}
    return {"total": base}


def get_scenes(repo_key: str = "", limit: int = None, offset: int = 0,
               q: str = "", sort: str = "id", minimal: bool = False,
               created_by: str = "") -> list[dict]:
    db_scenes = _query_scenes_from_db(repo_key=repo_key, limit=limit, offset=offset, q=q, sort=sort, minimal=minimal, created_by=created_by)
    return [{"id": s["scene_id"], "name": s["name"],
             "display_name": s.get("display_name") or s["name"],
             "scope": "repo",
             "description": s.get("description") or "",
             "work_branch": s.get("work_branch") or "main",
             "created_by": s.get("created_by") or "",
             "icon": s.get("icon") or "",
             "nodes": s.get("nodes") or [],
             "node_count": int(s.get("node_count") if s.get("node_count") is not None else len(s.get("nodes") or [])),
             "onboarding": s.get("onboarding") or "repo-onboarding",
             "scene_type": s.get("scene_type") or "standard",
             "pr_subscription_enabled": s.get("pr_subscription_enabled", 0),
             "linked_repos": s.get("linked_repos") or [],
             "naming": s.get("naming") or {},
             "is_pinned": int(s.get("is_pinned") or 0),
             "pinned_at": s.get("pinned_at") or ""} for s in db_scenes]


def get_scenes_for_repos(repo_keys: list[str], *, minimal: bool = False) -> dict[str, list[dict]]:
    keys = sorted({str(k or "").strip() for k in (repo_keys or []) if str(k or "").strip()})
    if not keys:
        return {}
    cols = _get_scene_columns()
    extra = [name for name in (
        "display_name", "advanced_options", "created_by", "icon", "scene_type",
        "pr_subscription_enabled", "linked_repos", "naming", "is_pinned", "pinned_at",
    ) if name in cols]
    select = ["scene_id", "repo_key", "name", "description", "nodes_json",
              "onboarding", *extra]
    rows = []
    with _read_cursor() as c:
        placeholders = ",".join("?" * len(keys))
        try:
            c.execute(
                f"SELECT {', '.join(select)} FROM devops_pipeline_scene "
                f"WHERE is_active=1 AND repo_key IN ({placeholders}) "
                "ORDER BY repo_key, scene_id",
                tuple(keys),
            )
            rows = c.fetchall()
        except Exception as exc:
            log.warning(f"get_scenes_for_repos failed repos={len(keys)}: {exc}")
            return {}
    out: dict[str, list[dict]] = {key: [] for key in keys}
    for row in rows:
        data = dict(zip(select, row))
        repo_key = str(data.pop("repo_key") or "")
        if not repo_key:
            continue
        parsed_nodes, node_count = _parse_scene_nodes(data.get("nodes_json"))
        nodes = [] if minimal else (parsed_nodes or [])
        work_branch = "main"
        try:
            options = json.loads(data.get("advanced_options") or "{}") if "advanced_options" in data else {}
            work_branch = str(options.get("work_branch") or "main")
        except Exception:
            pass
        try:
            linked_repos = (json.loads(data.get("linked_repos") or "[]") or []) if "linked_repos" in data else []
        except Exception:
            linked_repos = []
        naming = {} if minimal else _parse_scene_naming(data.get("naming"))
        out.setdefault(repo_key, []).append({
            "id": data.get("scene_id"), "name": data.get("name"),
            "display_name": data.get("display_name") or data.get("name"),
            "scope": "repo",
            "description": data.get("description") or "",
            "work_branch": work_branch or "main",
            "created_by": data.get("created_by") or "",
            "icon": data.get("icon") or "",
            "nodes": nodes, "node_count": node_count,
            "onboarding": data.get("onboarding") or "repo-onboarding",
            "scene_type": data.get("scene_type") or "standard",
            "pr_subscription_enabled": int(data.get("pr_subscription_enabled") or 0),
            "linked_repos": linked_repos,
            "naming": naming,
            "is_pinned": int(data.get("is_pinned") or 0),
            "pinned_at": data.get("pinned_at") or "",
        })
    return out


def get_scene_options_for_repos(repo_keys: list[str], q: str = "") -> list[dict]:
    """仓库关联场景的全量去重选项（issue 列表场景筛选取值域）。

    取值域必须与 issue 行分页解耦：按仓库键候选集（含跨平台/别名副本）批量取场景，
    同一 ``scene_id`` 只保留首份副本，否则分页窗口决定了下拉能看见哪些场景。
    ``q`` 按展示名/名称/描述做不区分大小写的子串过滤；不分页、不截断。
    """
    ordered = [str(k or "").strip() for k in (repo_keys or []) if str(k or "").strip()]
    if not ordered:
        return []
    groups = get_scenes_for_repos(ordered, minimal=True)
    needle = (q or "").strip().lower()
    seen: dict[str, dict] = {}
    for repo_key in ordered:
        for s in groups.get(repo_key) or []:
            scene_id = str(s.get("id") or "")
            if not scene_id or scene_id in seen:
                continue
            display_name = s.get("display_name") or s.get("name") or scene_id
            if needle:
                haystack = " ".join((
                    str(display_name), str(s.get("name") or ""),
                    str(s.get("description") or ""),
                )).lower()
                if needle not in haystack:
                    continue
            seen[scene_id] = {
                "id": scene_id,
                "name": display_name,
                "scene_name": s.get("name") or scene_id,
            }
    return sorted(seen.values(), key=lambda o: (o["name"].lower(), o["id"]))


def get_pipeline_config(scene_id: str = "default", repo_key: str = "",
                        use_cache: bool = True) -> Optional[dict]:
    if use_cache:
        cached, hit = _cache_get(scene_id, repo_key)
        if hit:
            return cached

    scene = None
    fallback = False
    fallback_source = {}
    if repo_key:
        scene = _query_scene_by_id(scene_id, repo_key=repo_key)
    if not scene:
        scene = _query_scene_by_id(scene_id, repo_key="")
    if not scene:
        scene = _load_official_scene_from_market(scene_id)
    if not scene:
        data = _load_pipelines_file()
        file_scene = data.get("scenes", {}).get(scene_id)
        if not file_scene:
            file_scene = data.get("scenes", {}).get("default")
            if file_scene:
                fallback = True
                fallback_source = {"scene_id": "default", "name": file_scene.get("name", "default")}
        if file_scene:
            _name = file_scene.get("name", scene_id)
            _file_nodes = file_scene.get("nodes", []) or []
            result = {
                "name": _name,
                "display_name": _name,
                "nodes": _file_nodes,
                "node_count": len(_file_nodes),
                "onboarding": file_scene.get("onboarding", "repo-onboarding"),
                "scene_type": file_scene.get("scene_type", "standard"),
                "advanced_options": file_scene.get("advanced_options") or {},
                "naming": file_scene.get("naming") or {},
                "scene_id": fallback_source.get("scene_id") or scene_id,
                "fallback": fallback,
                "fallback_source": fallback_source,
            }
            if result.get("scene_type") == "org" and repo_key and not _repo_is_org_repo(repo_key):
                log.info(f"get_pipeline_config: org scene '{scene_id}' rejected for non-org repo={repo_key}")
                _cache_put(scene_id, repo_key, None)
                return None
            _cache_put(scene_id, repo_key, result)
            return result
        _cache_put(scene_id, repo_key, None)
        return None
    _scene_nodes = scene.get("nodes") or []
    result = {
        "name": scene.get("name", scene_id) or scene_id,
        "display_name": scene.get("display_name") or scene.get("name", scene_id) or scene_id,
        "nodes": _scene_nodes,
        "node_count": len(_scene_nodes),
        "onboarding": scene.get("onboarding", "repo-onboarding"),
        "scene_type": scene.get("scene_type", "standard"),
        "advanced_options": scene.get("advanced_options") or {},
        "naming": scene.get("naming") or {},
        "scene_id": scene.get("scene_id") or scene_id,
        "fallback": fallback,
        "fallback_source": fallback_source,
    }
    _cache_put(scene_id, repo_key, result)
    return result


SCENE_REG_ACTIVE = "active"
SCENE_REG_INACTIVE = "inactive"
SCENE_REG_MISSING = "missing"
SCENE_REG_UNKNOWN = "unknown"
_SCENE_REG_ACTIVE = SCENE_REG_ACTIVE
_SCENE_REG_INACTIVE = SCENE_REG_INACTIVE
_SCENE_REG_MISSING = SCENE_REG_MISSING
_SCENE_REG_UNKNOWN = SCENE_REG_UNKNOWN


def scene_registration_is_active(status: str) -> bool:
    return status not in (SCENE_REG_MISSING, SCENE_REG_INACTIVE)


def _scene_market_scope_visible(scope: str, repo_key: str) -> bool:
    if str(scope or "official").strip().lower() != "org":
        return True
    return bool(repo_key) and _repo_is_org_repo(repo_key)


def scene_registration_status(scene_id: str, repo_key: str = "") -> str:
    sid = str(scene_id or "").strip()
    if not sid:
        return _SCENE_REG_MISSING
    try:
        db, lock = _db()
        with lock:
            c = db.cursor()
            c.execute(
                "SELECT is_active FROM devops_pipeline_scene "
                "WHERE scene_id=? AND (repo_key=? OR repo_key='')",
                (sid, repo_key or ""))
            flags = [r[0] for r in c.fetchall()]
    except Exception as e:
        log.warning(f"scene_registration_status: DB lookup failed scene={sid}: {e}")
        return _SCENE_REG_UNKNOWN
    if flags:
        return _SCENE_REG_ACTIVE if any(flags) else _SCENE_REG_INACTIVE
    try:
        db, lock = _db()
        with lock:
            c = db.cursor()
            c.execute(
                "SELECT scope FROM scene_market "
                "WHERE name=? AND source='official' AND is_active=1 LIMIT 1",
                (sid,))
            row = c.fetchone()
    except Exception as e:
        log.warning(f"scene_registration_status: market lookup failed scene={sid}: {e}")
        return _SCENE_REG_UNKNOWN
    if row:
        if str(row[0] or "official").strip().lower() == "org" and repo_key \
                and not _repo_is_org_repo(repo_key):
            return _SCENE_REG_MISSING
        return _SCENE_REG_ACTIVE
    try:
        file_scene = (_load_pipelines_file().get("scenes") or {}).get(sid)
    except Exception as e:
        log.warning(f"scene_registration_status: file lookup failed scene={sid}: {e}")
        return _SCENE_REG_UNKNOWN
    if isinstance(file_scene, dict):
        if str(file_scene.get("scene_type") or "").strip().lower() == "org" \
                and repo_key and not _repo_is_org_repo(repo_key):
            return _SCENE_REG_MISSING
        return _SCENE_REG_ACTIVE
    if not repo_key:
        return _SCENE_REG_MISSING
    try:
        db, lock = _db()
        with lock:
            c = db.cursor()
            c.execute(
                "SELECT COUNT(*) FROM devops_pipeline_scene "
                "WHERE repo_key=? AND is_active=1", (repo_key,))
            row = c.fetchone()
        _others = int(row[0] or 0) if row else 0
    except Exception as e:
        log.warning(f"scene_registration_status: repo scene count failed repo={repo_key}: {e}")
        return _SCENE_REG_UNKNOWN
    return _SCENE_REG_MISSING if _others > 0 else _SCENE_REG_UNKNOWN


def _scene_name_for_id(scene_id: str, repo_key: str = "") -> str:
    sid = str(scene_id or "").strip()
    if not sid:
        return ""
    try:
        db, lock = _db()
        with lock:
            c = db.cursor()
            c.execute(
                "SELECT name FROM devops_pipeline_scene "
                "WHERE scene_id=? AND (repo_key=? OR repo_key='') "
                "ORDER BY CASE WHEN repo_key=? THEN 0 ELSE 1 END LIMIT 1",
                (sid, repo_key or "", repo_key or ""))
            row = c.fetchone()
        if row and row[0]:
            return str(row[0])
    except Exception as e:
        log.warning(f"_scene_name_for_id: DB lookup failed scene={sid}: {e}")
    try:
        db, lock = _db()
        with lock:
            c = db.cursor()
            c.execute(
                "SELECT name, scope FROM scene_market "
                "WHERE name=? AND source='official' LIMIT 1",
                (sid,))
            row = c.fetchone()
        if row and row[0] and _scene_market_scope_visible(row[1], repo_key):
            return str(row[0])
    except Exception as e:
        log.warning(f"_scene_name_for_id: market lookup failed scene={sid}: {e}")
    try:
        file_scene = (_load_pipelines_file().get("scenes") or {}).get(sid) or {}
        if isinstance(file_scene, dict) and file_scene.get("name"):
            return str(file_scene["name"])
    except Exception as e:
        log.warning(f"_scene_name_for_id: file lookup failed scene={sid}: {e}")
    return ""


def _active_scene_rows_by_name(repo_key: str, scene_name: str, exclude_id: str = "",
                               limit: int = 10) -> list[dict]:
    if not scene_name:
        return []
    try:
        db, lock = _db()
        with lock:
            c = db.cursor()
            c.execute(
                "SELECT scene_id, name, repo_key FROM devops_pipeline_scene "
                "WHERE name=? AND is_active=1 AND (repo_key=? OR repo_key='') "
                "AND scene_id<>? "
                "ORDER BY CASE WHEN repo_key=? THEN 0 ELSE 1 END, scene_id LIMIT ?",
                (scene_name, repo_key or "", exclude_id or "", repo_key or "",
                 max(1, int(limit))))
            rows = c.fetchall()
    except Exception as e:
        log.warning(f"_active_scene_rows_by_name failed name={scene_name}: {e}")
        return []
    out = []
    for row in rows:
        out.append({"id": row[0], "name": row[1] or scene_name,
                    "display_name": row[1] or scene_name,
                    "scope": "repo" if row[2] else "global",
                    "source": "repo_scene"})
    return out


def resolve_scene_replacement(scene_id: str, repo_key: str = "") -> str:
    sid = str(scene_id or "").strip()
    if not sid:
        return ""
    name = _scene_name_for_id(sid, repo_key)
    if not name:
        return ""
    rows = _active_scene_rows_by_name(repo_key, name, exclude_id=sid, limit=1)
    if rows:
        return rows[0]["id"]
    try:
        db, lock = _db()
        with lock:
            c = db.cursor()
            c.execute(
                "SELECT name, scope FROM scene_market "
                "WHERE name=? AND source='official' AND is_active=1 "
                "AND name<>?",
                (name, sid))
            rows = c.fetchall()
        for row in rows:
            if row and row[0] and str(row[0]) != sid \
                    and _scene_market_scope_visible(row[1], repo_key):
                return str(row[0])
    except Exception as e:
        log.warning(f"resolve_scene_replacement: market lookup failed name={name}: {e}")
    try:
        for _id, _scene in (_load_pipelines_file().get("scenes") or {}).items():
            if _id == sid or not isinstance(_scene, dict):
                continue
            if str(_scene.get("scene_type") or "").strip().lower() == "org" \
                    and not _scene_market_scope_visible("org", repo_key):
                continue
            if str(_scene.get("name") or "") == name:
                return str(_id)
    except Exception as e:
        log.warning(f"resolve_scene_replacement: file lookup failed name={name}: {e}")
    return ""


def resolve_registered_scene_id(scene_id: str, repo_key: str = "") -> str:
    sid = str(scene_id or "").strip()
    if not sid:
        return ""
    if scene_registration_is_active(scene_registration_status(sid, repo_key)):
        return sid
    replacement = resolve_scene_replacement(sid, repo_key) \
        or resolve_unique_scene_candidate(sid, repo_key)
    if not replacement:
        return ""
    if not scene_registration_is_active(scene_registration_status(replacement, repo_key)):
        log.warning(f"resolve_registered_scene_id: replacement not resolvable "
                    f"old={sid} candidate={replacement} repo={repo_key}")
        return ""
    return replacement


def resolve_unique_scene_candidate(scene_id: str, repo_key: str = "") -> str:
    if not scene_id or not repo_key:
        return ""
    try:
        rows = get_scenes(repo_key=repo_key, limit=2, minimal=True)
    except Exception as e:
        log.warning(f"resolve_unique_scene_candidate: list failed repo={repo_key}: {e}")
        return ""
    ids = [s.get("id") for s in rows if s.get("id") and s.get("id") != scene_id]
    return ids[0] if len(ids) == 1 else ""


def scene_candidates(scene_id: str, repo_key: str = "", limit: int = 10) -> list[dict]:
    sid = str(scene_id or "").strip()
    limit = max(1, int(limit))
    out: list[dict] = []
    seen = {sid}
    name = _scene_name_for_id(sid, repo_key)
    if name:
        for item in _active_scene_rows_by_name(repo_key, name, exclude_id=sid, limit=limit):
            if item["id"] not in seen:
                seen.add(item["id"])
                out.append(item)
        if len(out) < limit:
            try:
                db, lock = _db()
                with lock:
                    c = db.cursor()
                    c.execute(
                        "SELECT name, scope FROM scene_market "
                        "WHERE name=? AND source='official' AND is_active=1 "
                        "AND name<>? LIMIT ?",
                        (name, sid, limit - len(out)))
                    for row in c.fetchall():
                        if row[0] and row[0] not in seen \
                                and _scene_market_scope_visible(row[1], repo_key):
                            seen.add(row[0])
                            out.append({"id": row[0], "name": row[0],
                                        "display_name": row[0],
                                        "scope": "official",
                                        "source": "scene_market"})
            except Exception as e:
                log.warning(f"scene_candidates: market lookup failed name={name}: {e}")
    if len(out) < limit and repo_key:
        try:
            for s in get_scenes(repo_key=repo_key, limit=limit - len(out), minimal=True):
                _sid = s.get("id")
                if _sid and _sid not in seen:
                    seen.add(_sid)
                    out.append({"id": _sid,
                                "name": s.get("name") or _sid,
                                "display_name": s.get("display_name") or s.get("name") or _sid,
                                "scope": "repo", "source": "repo_scene"})
        except Exception as e:
            log.warning(f"scene_candidates: repo list failed repo={repo_key}: {e}")
    return out[:limit]


def _query_user_market_scene_nodes(scene_id: str, user_id: int) -> Optional[list]:
    if not scene_id or not user_id:
        return None
    db, lock = _db()
    with lock:
        c = db.cursor()
        try:
            c.execute(
                "SELECT nodes_json FROM scene_market "
                "WHERE name=? AND scope='user' AND source='user' "
                "AND source_user_id=? AND is_active=1 LIMIT 1",
                (scene_id, user_id))
            row = c.fetchone()
            if row and row[0]:
                return json.loads(row[0])
        except Exception as e:
            log.warning(f"_query_user_market_scene_nodes failed: {e}")
    return None


def get_node_by_tag(scene_id: str, tag: str, repo_key: str = "", user_id: int = 0) -> Optional[dict]:
    from src.domains.runtime.public import node_matches_agent_role
    cfg = get_pipeline_config(scene_id, repo_key=repo_key)
    node = None
    if cfg:
        for _n in cfg.get("nodes", []):
            if node_matches_agent_role(_n, tag):
                node = _n
                break
    if node and cfg and not (cfg.get("fallback") or cfg.get("fallback_source")):
        return node
    if user_id and scene_id:
        nodes = _query_user_market_scene_nodes(scene_id, user_id)
        if nodes is not None:
            for _n in nodes:
                if isinstance(_n, dict) and node_matches_agent_role(_n, tag):
                    return _n
    return node


def get_first_node(scene_id: str = "default", repo_key: str = "") -> Optional[dict]:
    cfg = get_pipeline_config(scene_id, repo_key=repo_key)
    if not cfg or not cfg.get("nodes"):
        return None
    return cfg["nodes"][0]


def get_next_node(scene_id: str, current_node_id: str, repo_key: str = "") -> Optional[dict]:
    cfg = get_pipeline_config(scene_id, repo_key=repo_key)
    if not cfg:
        return None
    nodes = cfg.get("nodes", [])
    found = False
    for node in nodes:
        if found:
            return node
        if node.get("id") == current_node_id:
            found = True
            next_id = node.get("next", "done")
            if next_id == "done":
                return None
    for node in nodes:
        if node.get("id") == current_node_id:
            next_id = node.get("next", "done")
            if next_id == "done":
                return None
            for n2 in nodes:
                if n2.get("id") == next_id:
                    return n2
    return None


def is_node_skipped(scene_id: str, node_id: str, repo_key: str = "") -> bool:
    cfg = get_pipeline_config(scene_id, repo_key=repo_key)
    if not cfg:
        return False
    for node in cfg.get("nodes", []):
        skip = node.get("skip", [])
        if node_id in skip:
            return True
    return False


def node_role(node: dict) -> str:
    if not isinstance(node, dict):
        return ""
    return str(node.get("tag") or node.get("id") or "").strip()


def node_waits_for_dispatch(node: dict, next_node: dict) -> bool:
    cur = node if isinstance(node, dict) else {}
    nxt = next_node if isinstance(next_node, dict) else {}
    if cur.get("wait_for_dispatch") or nxt.get("wait_for_dispatch"):
        return True
    return (str(cur.get("id") or "") == "org_dispatch"
            or str(cur.get("skill") or "") == "org-dispatch-cli"
            or str(nxt.get("skill") or "") == "org-aggregate-cli")


def get_pipeline_transition(scene_id: str, agent_role: str,
                            repo_key: str = "") -> Optional[dict]:
    from src.domains.runtime.public import node_matches_agent_role

    cfg = get_pipeline_config(scene_id, repo_key=repo_key)
    if not cfg:
        return None
    nodes = [n for n in (cfg.get("nodes") or []) if isinstance(n, dict)]
    node = next((n for n in nodes if node_matches_agent_role(n, agent_role)), None)
    if not node:
        return None
    next_id = str(node.get("next") or "").strip()
    terminal = (not next_id) or next_id.lower() in ("done", "complete", "end")
    next_node = None
    if not terminal:
        next_node = next((n for n in nodes if str(n.get("id") or "") == next_id), None)
    return {
        "node": node,
        "next_node": next_node,
        "next_id": next_id,
        "next_role": node_role(next_node) if next_node else next_id,
        "terminal": terminal,
        "handoff": str(node.get("handoff") or "").strip().lower(),
    }



ORG_SCENE_DESCRIPTION = "组织需求分析、接收、任务下派与结果聚合"

ORG_SCENE_NODES = [
    {
        "id": "org_vod",
        "tag": "vod",
        "skill": "vod-cli",
        "name": "vod",
        "mode": "emit",
        "next": "org_intake",
        "handoff": "a2a",
        "skip": [],
        "enabled": True,
        "auto_advance": True,
        "engine_runtime_ids": [],
    },
    {
        "id": "org_intake",
        "tag": "issue",
        "skill": "org-intake-cli",
        "name": "issue",
        "mode": "emit",
        "next": "org_dispatch",
        "handoff": "a2a",
        "skip": [],
        "enabled": True,
        "auto_advance": True,
        "engine_runtime_ids": [],
    },
    {
        "id": "org_dispatch",
        "tag": "coding",
        "skill": "org-dispatch-cli",
        "name": "coding",
        "mode": "emit",
        "next": "org_aggregate",
        "handoff": "a2a",
        "wait_for_dispatch": True,
        "skip": [],
        "enabled": True,
        "auto_advance": True,
        "engine_runtime_ids": [],
    },
    {
        "id": "org_aggregate",
        "tag": "qa",
        "skill": "org-aggregate-cli",
        "name": "qa",
        "mode": "emit",
        "next": "done",
        "handoff": "complete",
        "skip": [],
        "enabled": True,
        "auto_advance": True,
        "engine_runtime_ids": [],
    },
]


def _fill_explicit_user_skill_id(name: str, repo_key: str, user_id: int,
                                 resolver) -> int:
    try:
        from src.api.scene_skill_scope import owner_available, repo_owner_uid
        _op = str(user_id or "") or repo_owner_uid(repo_key)
        if not _op:
            return 0
        _sid = int(resolver(name, repo_key=repo_key or "",
                            user_id=_op, allow_user=True) or 0)
        if not _sid:
            return 0
        from src.domains.mgmt.user.db import get_skill_by_id
        _row = get_skill_by_id(_sid) or {}
        if str(_row.get("scope") or "") != "user":
            return 0
        if not owner_available(_row.get("owner_id"), repo_key,
                               operator_id=_op):
            return 0
        return _sid
    except Exception as e:
        log.warning(f"scene node explicit user skill resolve failed "
                    f"(skill={name}): {e}")
        return 0


def fill_scene_nodes_skill_id(nodes: list, repo_key: str = "", user_id: int = 0,
                              resolver=None, *, scene_id: str = "") -> list:
    _resolve = resolver
    if _resolve is None:
        from src.domains.mgmt.user.db import resolve_skill_id as _resolve
    out: list = []
    for n in nodes or []:
        if not isinstance(n, dict):
            out.append(n)
            continue
        _name = str(n.get("skill") or "").strip()
        if not _name or n.get("skill_id"):
            out.append(n)
            continue
        try:
            _sid = int(_resolve(_name, repo_key=repo_key or "",
                                user_id=user_id or 0, allow_user=False) or 0)
            if not _sid:
                _sid = _fill_explicit_user_skill_id(
                    _name, repo_key or "", user_id or 0, _resolve)
        except Exception as e:
            log.warning(f"scene node skill resolve failed (skill={_name}): {e}")
            _sid = 0
        if _sid:
            n = dict(n)
            n["skill_id"] = _sid
        out.append(n)
    return out


def _warn_scene_work_branch_missing(scene_id: str, repo_key: str, nodes: list) -> None:
    try:
        roles = {node_role(n) for n in nodes if isinstance(n, dict)}
        if not roles & {"coding", "qa"}:
            return
        db, lock = _db()
        with lock:
            row = db.execute(
                "SELECT advanced_options FROM devops_pipeline_scene "
                "WHERE scene_id=? AND repo_key=? LIMIT 1",
                (scene_id, repo_key),
            ).fetchone()
        opts = {}
        try:
            opts = json.loads((row[0] if row else "") or "{}")
        except Exception:
            opts = {}
        if not str((opts or {}).get("work_branch") or "").strip():
            log.warning(
                f"scene registration: scene '{scene_id}' has coding/qa nodes but no "
                f"work_branch in advanced_options (repo={repo_key}); Issue-domain "
                f"tasks will record work_branch_source=repo_default — configure a "
                f"baseline to keep #6419 invariant")
    except Exception as exc:
        log.debug(f"scene registration work_branch check skipped: {exc}")


def create_custom_scene(scene_id: str, name: str, description: str,
                        repo_key: str, nodes: list, onboarding: str = "repo-onboarding",
                        display_name: str = "", created_by: str = "", icon: str = "",
                        scene_type: str = "standard", pr_subscription_enabled: int = 0,
                        linked_repos: list = None, user_id: int = 0,
                        naming: dict | None = None) -> int:
    db, lock = _db()
    nodes_json = json.dumps(
        fill_scene_nodes_skill_id(nodes, repo_key, user_id, scene_id=scene_id),
        ensure_ascii=False)
    linked_repos_json = json.dumps(linked_repos or [], ensure_ascii=False)
    naming_json = json.dumps(naming, ensure_ascii=False) if naming is not None else ""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    with lock:
        c = db.cursor()
        c.execute(
            "SELECT id FROM devops_pipeline_scene WHERE scene_id=? AND repo_key=? LIMIT 1",
            (scene_id, repo_key))
        existing = c.fetchone()
        if existing:
            c.execute(
                "UPDATE devops_pipeline_scene SET name=?, description=?, nodes_json=?, onboarding=?, is_active=1, updated_at=? WHERE id=?",
                (name, description, nodes_json, onboarding, now, existing[0]))
            _try_set_display_name(c, existing[0], display_name or name)
            _try_set_created_by(c, existing[0], created_by)
            _try_set_icon(c, existing[0], icon)
            _try_set_scene_type(c, existing[0], scene_type)
            _try_set_pr_sub_enabled(c, existing[0], pr_subscription_enabled)
            _try_set_linked_repos(c, existing[0], linked_repos_json)
            if naming is not None:
                _try_set_naming(c, existing[0], naming_json)
            db.commit()
            invalidate_scene_cache(scene_id, repo_key)
            _warn_scene_work_branch_missing(scene_id, repo_key, nodes)
            return existing[0]
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, description, repo_key, nodes_json, onboarding, is_active, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,1,?,?)",
            (scene_id, name, description, repo_key, nodes_json, onboarding, now, now))
        new_id = c.lastrowid
        _try_set_display_name(c, new_id, display_name or name)
        _try_set_created_by(c, new_id, created_by)
        _try_set_icon(c, new_id, icon)
        _try_set_scene_type(c, new_id, scene_type)
        _try_set_pr_sub_enabled(c, new_id, pr_subscription_enabled)
        _try_set_linked_repos(c, new_id, linked_repos_json)
        if naming is not None:
            _try_set_naming(c, new_id, naming_json)
        db.commit()
        invalidate_scene_cache(scene_id, repo_key)
        _warn_scene_work_branch_missing(scene_id, repo_key, nodes)
        return new_id


def create_org_scene(scene_id: str, org_name: str, repo_key: str,
                     created_by: str = "", org_id: str = "",
                     work_branch: str = "main") -> int:
    db_id = create_custom_scene(
        scene_id=scene_id,
        name="组织需求下派",
        description=ORG_SCENE_DESCRIPTION,
        repo_key=repo_key,
        nodes=ORG_SCENE_NODES,
        onboarding="repo-onboarding",
        created_by=created_by,
        scene_type="org",
    )
    db, lock = _db()
    with lock:
        c = db.cursor()
        try:
            row = c.execute(
                "SELECT advanced_options FROM devops_pipeline_scene "
                "WHERE scene_id=? AND repo_key=? LIMIT 1",
                (scene_id, repo_key),
            ).fetchone()
            try:
                opts = json.loads((row[0] if row else "") or "{}")
            except Exception:
                opts = {}
            if not isinstance(opts, dict):
                opts = {}
            opts["work_branch"] = str(work_branch or "main").strip() or "main"
            c.execute(
                "UPDATE devops_pipeline_scene SET advanced_options=?, updated_at=datetime('now') "
                "WHERE scene_id=? AND repo_key=?",
                (json.dumps(opts, ensure_ascii=False), scene_id, repo_key),
            )
            if org_id:
                c.execute(
                    "UPDATE devops_pipeline_scene SET org_id=? "
                    "WHERE scene_id=? AND repo_key=?",
                    (str(org_id), scene_id, repo_key),
                )
            db.commit()
        except Exception as exc:
            db.rollback()
            raise RuntimeError(f"create_org_scene advanced_options failed: {exc}") from exc
    invalidate_scene_cache(scene_id, repo_key)
    return db_id


def set_org_scene_work_branch(scene_id: str, repo_key: str, work_branch: str) -> bool:
    scene_id = str(scene_id or "").strip()
    repo_key = str(repo_key or "").strip()
    branch = str(work_branch or "").strip()
    if not (scene_id and repo_key and branch):
        return False
    db, lock = _db()
    with lock:
        c = db.cursor()
        try:
            row = c.execute(
                "SELECT advanced_options FROM devops_pipeline_scene "
                "WHERE scene_id=? AND repo_key=? LIMIT 1",
                (scene_id, repo_key),
            ).fetchone()
            if not row:
                return False
            try:
                opts = json.loads((row[0] if row else "") or "{}")
            except Exception:
                opts = {}
            if not isinstance(opts, dict):
                opts = {}
            if str(opts.get("work_branch") or "") == branch:
                return True
            opts["work_branch"] = branch
            c.execute(
                "UPDATE devops_pipeline_scene SET advanced_options=?, updated_at=datetime('now') "
                "WHERE scene_id=? AND repo_key=?",
                (json.dumps(opts, ensure_ascii=False), scene_id, repo_key),
            )
            db.commit()
        except Exception as exc:
            db.rollback()
            log.warning(f"set_org_scene_work_branch failed scene={scene_id} repo={repo_key}: {exc}")
            return False
    invalidate_scene_cache(scene_id, repo_key)
    return True


def _try_set_created_by(c, row_id: int, created_by: str):
    if not created_by:
        return
    try:
        c.execute("UPDATE devops_pipeline_scene SET created_by=? WHERE id=?", (created_by, row_id))
    except Exception:
        pass


def _try_set_icon(c, row_id: int, icon: str):
    try:
        c.execute("UPDATE devops_pipeline_scene SET icon=? WHERE id=?", (icon, row_id))
    except Exception:
        pass


def _try_set_scene_type(c, row_id: int, scene_type: str):
    try:
        c.execute("UPDATE devops_pipeline_scene SET scene_type=? WHERE id=?", (scene_type, row_id))
    except Exception:
        pass

def _try_set_pr_sub_enabled(c, row_id: int, enabled: int):
    try:
        c.execute("UPDATE devops_pipeline_scene SET pr_subscription_enabled=? WHERE id=?", (int(enabled), row_id))
    except Exception:
        pass


def _try_set_linked_repos(c, row_id: int, linked_repos_json: str):
    try:
        c.execute("UPDATE devops_pipeline_scene SET linked_repos=? WHERE id=?", (linked_repos_json, row_id))
    except Exception:
        pass


def _try_set_naming(c, row_id: int, naming_json: str):
    try:
        c.execute("UPDATE devops_pipeline_scene SET naming=? WHERE id=?", (naming_json, row_id))
    except Exception as exc:
        msg = str(exc).lower()
        if "no such column" in msg or "unknown column" in msg or "has no column" in msg:
            log.warning(f"_try_set_naming: naming column missing row_id={row_id}, skipped: {exc}")
            return
        raise


def _try_set_display_name(c, row_id: int, display_name: str):
    try:
        c.execute("UPDATE devops_pipeline_scene SET display_name=? WHERE id=?", (display_name, row_id))
    except Exception:
        pass


def update_custom_scene(scene_id: str, repo_key: str,
                        nodes: list, name: str | None = None, description: str | None = None,
                        icon: str | None = None, pr_subscription_enabled: int | None = None,
                        linked_repos: list | None = None, user_id: int = 0,
                        naming: dict | None = None):
    db, lock = _db()
    nodes_json = json.dumps(
        fill_scene_nodes_skill_id(nodes, repo_key, user_id, scene_id=scene_id),
        ensure_ascii=False)
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    with lock:
        c = db.cursor()
        sets = ["nodes_json=?", "updated_at=?"]
        params = [nodes_json, now]
        if name:
            sets.append("name=?")
            params.append(name)
            sets.append("display_name=?")
            params.append(name)
        if description is not None:
            sets.append("description=?")
            params.append(description)
        if icon is not None:
            sets.append("icon=?")
            params.append(icon)
        if pr_subscription_enabled is not None:
            sets.append("pr_subscription_enabled=?")
            params.append(int(pr_subscription_enabled))
        if linked_repos is not None:
            sets.append("linked_repos=?")
            params.append(json.dumps(linked_repos, ensure_ascii=False))
        if naming is not None:
            sets.append("naming=?")
            params.append(json.dumps(naming, ensure_ascii=False))
        params.extend([scene_id, repo_key])
        c.execute(
            f"UPDATE devops_pipeline_scene SET {','.join(sets)} WHERE scene_id=? AND repo_key=? AND is_active=1",
            tuple(params))
        db.commit()
    invalidate_scene_cache(scene_id, repo_key)


def set_scene_pinned(scene_id: str, repo_key: str, pinned: bool) -> int:
    db, lock = _db()
    from datetime import datetime, timezone
    with lock:
        c = db.cursor()
        if pinned:
            now = datetime.now(timezone.utc).isoformat()
            c.execute(
                "UPDATE devops_pipeline_scene SET "
                "pinned_at=CASE WHEN is_pinned=1 THEN pinned_at ELSE ? END, "
                "is_pinned=1 WHERE scene_id=? AND repo_key=? AND is_active=1",
                (now, scene_id, repo_key))
        else:
            c.execute(
                "UPDATE devops_pipeline_scene SET is_pinned=0, pinned_at=NULL "
                "WHERE scene_id=? AND repo_key=? AND is_active=1",
                (scene_id, repo_key))
        rowcount = c.rowcount
        db.commit()
    return int(rowcount or 0)


def delete_custom_scene(scene_id: str, repo_key: str):
    db, lock = _db()
    with lock:
        c = db.cursor()
        c.execute(
            "DELETE FROM devops_pipeline_scene WHERE scene_id=? AND repo_key=?",
            (scene_id, repo_key))
        db.commit()
    invalidate_scene_cache(scene_id, repo_key)

    try:
        from src.domains.mgmt.user.db import set_repo_scene
        _dbr, _lockr = _db()
        _cur_dev = ""
        with _lockr:
            _cr = _dbr.cursor()
            _cr.execute("SELECT dev_scene FROM managed_repos WHERE repo_key=?", (repo_key,))
            _rowr = _cr.fetchone()
            _cur_dev = (_rowr[0] or "") if _rowr else ""
        if _cur_dev == scene_id:
            set_repo_scene(repo_key, "")
            log.info(f"RepoScene: cleared dangling dev_scene={scene_id} for {repo_key}")
    except Exception as _e:
        log.warning(f"RepoScene: clear dangling dev_scene failed ({repo_key}/{scene_id}): {_e}")

    try:
        from src.kernel.prompt_builder import _sanitize_recommend_config
        _sanitize_recommend_config(repo_key)
    except Exception:
        pass


def apply_market_scene_by_name(repo_key: str, scene_name: str, user_id: int = 0) -> Optional[str]:
    from src.kernel.repo_key import from_repo_key

    db, lock = _db()
    with lock:
        c = db.cursor()
        c.execute(
            "SELECT id FROM scene_market WHERE name=? AND source='official' AND is_active=1 LIMIT 1",
            (scene_name,),
        )
        row = c.fetchone()
    if not row:
        log.warning(f"apply_market_scene_by_name: market scene '{scene_name}' not found for {repo_key}")
        return None
    market_id = row[0]

    full_name = from_repo_key(repo_key)
    parts = full_name.split("/", 1)
    if len(parts) != 2:
        log.warning(f"apply_market_scene_by_name: invalid repo_key '{repo_key}'")
        return None
    owner, repo_name = parts

    from src.domains.mgmt.routes.scenes import apply_market_scene
    result = apply_market_scene(market_id, user={"id": user_id}, owner=owner, repo=repo_name, repo_key=repo_key)
    log.info(f"apply_market_scene_by_name: applied market scene {market_id} ({scene_name}) to {repo_key}: {result}")
    real_scene_id = ""
    if isinstance(result, dict):
        real_scene_id = str(result.get("scene_id") or "")
    if not real_scene_id:
        log.warning(f"apply_market_scene_by_name: no scene_id in apply result for {repo_key}: {result}")
        return None
    return real_scene_id


def scene_exists_in_repo(scene_id: str, repo_key: str, user_id: int = 0) -> bool:
    if not scene_id:
        return False
    if repo_key:
        from src.domains.mgmt import public as _public
        try:
            if _public.scene_id_exists_any(scene_id, repo_key):
                return True
        except Exception as e:
            log.warning(f"scene_exists_in_repo: query failed: {e}")
    if user_id:
        try:
            if _query_user_market_scene_nodes(scene_id, user_id) is not None:
                return True
        except Exception as e:
            log.warning(f"scene_exists_in_repo: user scene query failed: {e}")
    return False


def resolve_repo_default_scene(repo_key: str) -> dict:
    """统一仓库默认场景解析：唯一事实源为按 repo_key 落库的启用场景副本。

    返回 ``{"scene_id", "source", "configured", "valid", "error"}``：
    - 已配置且属本仓启用场景 → source=repo_default；
    - 未配置 → scene_id=""，source=unset；
    - 指向失效/非本仓/市场模板旧 id → 确定性回退为空串，source=invalid_default；
    - 读取或有效性查询异常 → scene_id=""，source=error，error 标明原因（未判定，fail-closed）。
    写路径失效缓存后再读，保证新建 Issue / dashboard 立即看到新值。
    """
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(str(repo_key or "").strip())
    try:
        from src.domains.mgmt.user.db import get_repo_scene_raw
        configured = str(get_repo_scene_raw(repo_key) or "").strip()
    except Exception as e:
        log.warning(f"resolve_repo_default_scene: raw read failed ({repo_key}): {e}")
        return {"scene_id": "", "source": "error", "configured": "",
                "valid": False, "error": "raw_read_failed"}
    base = {"scene_id": "", "source": "unset", "configured": configured,
            "valid": False, "error": ""}
    if not configured:
        return base
    try:
        valid = scene_exists_in_repo(configured, repo_key)
    except Exception as e:
        log.warning(f"resolve_repo_default_scene: existence check failed "
                    f"({repo_key}/{configured}): {e}")
        return {**base, "source": "error", "error": "existence_check_failed"}
    if valid:
        return {**base, "scene_id": configured, "source": "repo_default", "valid": True}
    log.warning(f"Repo dev_scene dangling: repo={repo_key} scene={configured}"
                f" -> treated as unset")
    return {**base, "source": "invalid_default"}


def scene_pool_binding_warning(scene_id: str, repo_key: str) -> str:
    if not scene_id or not repo_key:
        return ""
    try:
        if scene_exists_in_repo(scene_id, repo_key):
            return ""
    except Exception as e:
        log.warning(f"scene_pool_binding_warning: check failed ({scene_id}/{repo_key}): {e}")
        return ""
    return (f"场景 {scene_id} 未在仓库 {repo_key} 的 scene pool 登记（scene_missing）："
            f"派发将跳过全局模板回退并降级为无引擎派发，请先应用/创建仓内场景副本")


def _query_official_scene_ids() -> set[str]:
    db, lock = _db()
    with lock:
        c = db.cursor()
        try:
            c.execute(
                "SELECT DISTINCT name FROM scene_market "
                "WHERE source='official' AND is_active=1")
            return {r[0] for r in c.fetchall()}
        except Exception as e:
            log.warning(f"_query_official_scene_ids failed: {e}")
            return set()


ENGINE_PRIORITY_MIN = 1
ENGINE_PRIORITY_MAX = 9
ENGINE_PRIORITY_DEFAULT = 9


def normalize_engine_priorities(raw, allowed_ids=None, strict: bool = False) -> dict[str, int]:
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("engine_priorities 必须为对象（engine_id → 1..9）")
        return {}
    filter_keys = allowed_ids is not None
    allowed: set[str] = set()
    for _a in (allowed_ids or []):
        try:
            allowed.add(str(int(_a)))
        except (TypeError, ValueError):
            log.warning("normalize_engine_priorities: skip non-numeric allowed id %r", _a)
            continue
    out: dict[str, int] = {}
    for _k, _v in raw.items():
        try:
            _eid, _p = int(_k), int(_v)
        except (TypeError, ValueError):
            if strict:
                raise ValueError(f"engine_priorities 含非法键/值：{_k!r}={_v!r}")
            continue
        if filter_keys and str(_eid) not in allowed:
            if strict:
                raise ValueError(f"优先级引擎 {_eid} 不在已绑定引擎列表中")
            continue
        if not (ENGINE_PRIORITY_MIN <= _p <= ENGINE_PRIORITY_MAX):
            if strict:
                raise ValueError(f"引擎 {_eid} 优先级必须为 1..9（1 最高）")
            continue
        out[str(_eid)] = _p
    return out


def get_scene_engine_binding(scene_id: str, agent_type: str, repo_key: str = "",
                             user_id: int = 0, include_broadcast_marks: bool = False) -> dict:
    _empty = {"status": "no_scene", "engine_ids": [], "engine_uids": [],
              "engine_priorities": {}, "broadcast_disabled_members": []}
    cfg = None
    _query_error = ""
    _candidates = [repo_key or ""]
    try:
        from src.kernel.repo_key import from_repo_key as _from_repo_key
        _norm = (_from_repo_key(repo_key or "") or "").strip()
        if _norm and _norm != (repo_key or ""):
            _candidates.append(_norm)
    except Exception:
        pass
    for _rk in _candidates:
        try:
            cfg = get_pipeline_config(scene_id, repo_key=_rk)
        except Exception as e:
            log.warning(f"get_scene_engine_binding: scene query failed: {e}")
            _query_error = str(e)[:200]
            cfg = None
        if cfg and not cfg.get("fallback"):
            break
    _cfg_resolved = bool(cfg) and not cfg.get("fallback")
    node = None
    from src.domains.runtime.public import node_matches_agent_role
    if _cfg_resolved:
        for n in cfg.get("nodes") or []:
            if node_matches_agent_role(n, agent_type):
                node = n
                break
    if node is None and user_id:
        _user_nodes = _query_user_market_scene_nodes(scene_id, user_id)
        for n in (_user_nodes or []):
            if isinstance(n, dict) and node_matches_agent_role(n, agent_type):
                node = n
                break
    if node is None:
        if not _cfg_resolved:
            if _query_error:
                return {**_empty, "query_failed": True, "error": _query_error}
            return _empty
        return {"status": "no_node", "engine_ids": [], "engine_uids": [],
                "engine_priorities": {}, "broadcast_disabled_members": []}
    uids = [str(u or "").strip().lower() for u in (node.get("engine_runtime_uids") or [])
            if str(u or "").strip()]
    out_ids = []
    for _x in (node.get("engine_runtime_ids") or []):
        try:
            _xi = int(_x)
        except (TypeError, ValueError):
            log.warning("resolve_node_engines: skip non-numeric engine_runtime_ids entry %r", _x)
            continue
        if _xi:
            out_ids.append(_xi)
    if not uids and not out_ids:
        return {"status": "unbound", "engine_ids": [], "engine_uids": [],
                "engine_priorities": {}, "broadcast_disabled_members": []}
    _disabled_members = []
    if include_broadcast_marks:
        _marked_ids = list(out_ids)
        if uids:
            from src.domains.runtime.public import runtime_ids_by_engine_uids
            try:
                _marked_ids = [int(x) for x in (runtime_ids_by_engine_uids(uids) or [])
                               if str(x).strip() and int(x) > 0]
            except Exception as e:
                log.warning(f"get_scene_engine_binding: broadcast uid resolve failed: {e}")
                raise
        from src.domains.runtime.public import runtime_broadcast_member_marks
        try:
            _disabled_members = runtime_broadcast_member_marks(_marked_ids)
        except Exception as e:
            log.warning(f"get_scene_engine_binding: broadcast marks lookup failed: {e}")
            raise
    if uids:
        return {"status": "bound", "engine_ids": [], "engine_uids": uids,
                "engine_priorities": {},
                "broadcast_disabled_members": _disabled_members}
    priorities = normalize_engine_priorities(
        node.get("engine_priorities"), set(out_ids))
    return {"status": "bound", "engine_ids": out_ids, "engine_uids": [],
            "engine_priorities": priorities,
            "broadcast_disabled_members": _disabled_members}


def get_scene_engine_ids(scene_id: str, agent_type: str, repo_key: str = "", user_id: int = 0) -> list[int]:
    return get_scene_engine_binding(scene_id, agent_type, repo_key=repo_key, user_id=user_id)["engine_ids"]
