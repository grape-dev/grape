"""Issue #5461: single authoritative judge for scene-node plugin scope.

Mirrors ``scene_skill_scope`` for the plugin resource introduced by the scene
card plugin configuration work.

Fixed rule:
    A repo-scoped scene MUST NOT reference a ``user``-scope plugin by name
    (no implicit drift).  An explicit per-node confirmation marker (the
    frontend's "personal asset shared with the whole repo" dialog) is the only
    channel that lets a user-scope plugin run in a repo scene.

Existence policy:
    A plugin that cannot be found in the market/registry is NOT a save blocker;
    it degrades to ``plugin_pending`` on the node (same spirit as the
    ``skill_pending`` degradation from Issue #1844) so dispatch can negotiate
    install later.
"""
from src.kernel.config import log

SCENE_SCOPE_REPO = "repo"
COMPATIBLE_SCOPES = ("repo", "official", "installed")
DEFAULT_ERROR_POLICY = "deny"


def plugin_name(entry) -> str:
    """Normalize a node plugin entry (str or legacy dict) to its name."""
    if isinstance(entry, dict):
        return str(entry.get("name") or entry.get("plugin_name") or "").strip()
    return str(entry or "").strip()


def _canonical_name(entry) -> str:
    return plugin_name(entry)


def _entry_confirmed(node: dict, entry) -> bool:
    name = plugin_name(entry)
    if not name:
        return False
    if isinstance(entry, dict) and entry.get("confirmed"):
        return True
    confirmed = node.get("plugin_user_confirmed") or []
    return name in {str(x).strip() for x in confirmed if str(x).strip()}


def _pick_row(rows, repo_key: str, user_id: str):
    """Pick the most specific visible plugin row for this repo/user context."""
    if not rows:
        return None
    for scope in ("official", "installed"):
        for row in rows:
            if (row[2] or "") == scope:
                return row
    if repo_key:
        for row in rows:
            if (row[2] or "") == "repo" and (row[3] or "") == repo_key:
                return row
    if user_id:
        for row in rows:
            if (row[2] or "") == "user" and str(row[3] or "") == str(user_id):
                return row
    # Not owned by this context: return something so the caller can report the
    # actual scope mismatch instead of silently degrading to pending.
    for row in rows:
        if (row[2] or "") == "repo":
            return row
    return rows[0]


def get_plugin_scope_info(name: str, repo_key: str = "", user_id: str = "") -> dict:
    """Resolve a plugin's scope/owner. Returns ``{found, name, scope, owner_id, ...}``."""
    name = (name or "").strip()
    if not name:
        return {"found": False, "name": "", "scope": "", "owner_id": "", "source": "empty"}
    from src.kernel.session_manager import db, db_lock
    _sql = (
        "SELECT name, display_name, scope, owner_id FROM grape_t_plugin "
        "WHERE name=? AND status='active' ORDER BY CASE "
        "WHEN scope='official' THEN 0 "
        "WHEN scope='repo' AND owner_id=? THEN 1 "
        "WHEN scope='user' AND owner_id=? THEN 2 "
        "WHEN scope='repo' THEN 3 ELSE 4 END LIMIT 1")
    try:
        with db_lock:
            row = db.execute(_sql, (name, repo_key, str(user_id or ""))).fetchone()
            if not row:
                row = db.execute(
                    "SELECT name, display_name, scope, owner_id FROM grape_t_plugin "
                    "WHERE name=? AND status='active' LIMIT 1", (name,)).fetchone()
    except Exception as e:  # noqa: BLE001 - caller decides fail-closed/allow
        log.warning(f"scene_plugin_scope: market lookup failed (plugin={name}): {e}")
        return {"found": False, "name": name, "scope": "", "owner_id": "",
                "source": "db_error", "error": str(e)}
    if row:
        return {"found": True, "name": row[0] or name,
                "display_name": row[1] or row[0] or name,
                "scope": row[2] or "", "owner_id": row[3] or "",
                "source": "market"}
    # Registry (C1 installed) rows have no scope: treat as server-installed and
    # therefore repo-compatible.
    try:
        from src.domains.mgmt.plugins.registry import get_plugin
        installed = get_plugin(name)
    except Exception as e:  # noqa: BLE001
        log.warning(f"scene_plugin_scope: registry lookup failed (plugin={name}): {e}")
        installed = None
    if installed:
        return {"found": True, "name": installed.get("name") or name,
                "display_name": installed.get("display_name") or name,
                "scope": "installed", "owner_id": "",
                "source": "registry"}
    return {"found": False, "name": name, "scope": "", "owner_id": "",
            "source": "unresolved"}


def _result(name: str, expected_scope: str, *, ok: bool, scope: str = "",
            owner_id: str = "", source: str = "", reason: str = "",
            pending: bool = False, display_name: str = "") -> dict:
    return {
        "ok": bool(ok),
        "plugin": name or "",
        "plugin_name": name or "",
        "display_name": display_name or name or "",
        "actual_scope": scope or "",
        "plugin_scope": scope or "",
        "expected_scope": SCENE_SCOPE_REPO if expected_scope is None else expected_scope,
        "owner_id": owner_id or "",
        "owner": owner_id or "",
        "source": source or "",
        "reason": reason or "",
        "pending": bool(pending),
    }


def evaluate(name, repo_key: str, scene_scope: str | None = SCENE_SCOPE_REPO,
             *, node: dict | None = None, user_id: str | int = "") -> dict:
    """Judge whether a scene node may reference ``name`` under scene scope."""
    _name = plugin_name(name)
    expected_scope = SCENE_SCOPE_REPO if scene_scope is None else (
        scene_scope or SCENE_SCOPE_REPO)
    _node = node if isinstance(node, dict) else {}
    if _node.get("enabled") is False:
        return _result(_name, expected_scope, ok=True, source="disabled",
                       reason="节点未启用，跳过插件 scope 校验")
    if not _name:
        return _result(_name, expected_scope, ok=True, source="empty")

    info = get_plugin_scope_info(_name, repo_key, str(user_id or ""))
    if info.get("source") == "db_error":
        return _result(_name, expected_scope, ok=False, source="db_error",
                       reason=f"插件 scope 查询异常，按 fail-closed 拒绝：{info.get('error')}")
    if not info.get("found"):
        return _result(_name, expected_scope, ok=True, source="pending",
                       pending=True,
                       reason=f"插件 '{_name}' 尚未安装/不在市场，降级 plugin_pending，不阻塞保存")

    scope = info.get("scope") or ""
    owner = info.get("owner_id") or ""
    display = info.get("display_name") or _name
    if scope in COMPATIBLE_SCOPES:
        if scope == "repo" and repo_key and owner and owner != repo_key:
            return _result(
                _name, expected_scope, ok=False, scope=scope, owner_id=owner,
                display_name=display, source=info.get("source"),
                reason=(f"插件 '{_name}' 归属仓库 '{owner}' 与场景仓库 '{repo_key}' "
                        f"不一致，保存/派发均会阻断"))
        return _result(_name, expected_scope, ok=True, scope=scope, owner_id=owner,
                       display_name=display, source=info.get("source"),
                       reason=f"插件 '{_name}' scope={scope or '-'} 与场景 scope 兼容")
    if scope == "user":
        if _entry_confirmed(_node, name):
            return _result(
                _name, expected_scope, ok=True, scope="user", owner_id=owner,
                display_name=display, source="confirmed",
                reason=(f"插件 '{_name}' 为个人档（owner={owner or '-'}），已显式确认"
                        f"全仓共享后放行"))
        return _result(
            _name, expected_scope, ok=False, scope="user", owner_id=owner,
            display_name=display, source=info.get("source"),
            reason=(f"插件 '{_name}' scope 不匹配（插件 scope=user，场景 scope="
                    f"{expected_scope or SCENE_SCOPE_REPO}）：repo 级场景不可按名引用"
                    f"user 档插件；如确需共享请显式确认个人插件风险"))
    return _result(_name, expected_scope, ok=False, scope=scope, owner_id=owner,
                   display_name=display, source=info.get("source"),
                   reason=f"插件 '{_name}' scope={scope or '-'} 与场景 scope "
                          f"{expected_scope or SCENE_SCOPE_REPO} 不兼容")


def sync_plugin_pending(node: dict, result: dict) -> None:
    """Persist the degradation marker on the node (``plugin_pending`` list)."""
    if not isinstance(node, dict):
        return
    name = (result or {}).get("plugin") or ""
    if not name:
        return
    pending = [str(x).strip() for x in (node.get("plugin_pending") or [])
               if str(x).strip()]
    if result.get("pending"):
        if name not in pending:
            pending.append(name)
    else:
        pending = [x for x in pending if x != name]
    if pending:
        node["plugin_pending"] = pending
    else:
        node.pop("plugin_pending", None)


def collect_pending(node: dict, repo_key: str, user_id: str | int = "") -> list:
    """Evaluate all node plugins, sync pending markers, return pending names."""
    out: list = []
    for entry in (node.get("plugins") or []) if isinstance(node, dict) else []:
        result = evaluate(entry, repo_key, SCENE_SCOPE_REPO, node=node, user_id=user_id)
        sync_plugin_pending(node, result)
        if result.get("pending"):
            out.append(result.get("plugin") or "")
    return [x for x in out if x]