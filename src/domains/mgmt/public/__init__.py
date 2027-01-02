from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.issue_ident import native_issue_number  


from src.domains.mgmt.autopilot_state import (  
    AUTOPILOT_EMPTY_INSTRUCTION_REASON,
    AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION,
    AUTOPILOT_STATE_OK,
    dispatch_reason,
    reason_for_state,
)

from typing import Any

from src.kernel import db_registry
from src.kernel.ddl_safety import table_columns_probe as _table_columns_probe

from src.domains.mgmt.sandbox_templates import (  # noqa: E402
    bind_manual_sandbox_template_binding,
    clear_sandbox_binding_suppression,
    clear_sandbox_template_tombstone,
    enqueue_sandbox_template_probe_job,
    reconcile_sandbox_scan_result,
    record_sandbox_binding_suppression,
    record_sandbox_template_tombstone,
    sandbox_binding_suppressed,
    sandbox_provider_scope,
    sandbox_template_tombstone_ids,
    sandbox_template_tombstoned,
    sandbox_template_visibility_for_scope,
    schedule_sandbox_template_probe_jobs,
    unbind_sandbox_template_binding,
    upsert_sandbox_template_binding,
)




def is_write_repo_agent(agent_name: str) -> bool:
    from src.domains.mgmt.user.repo_credential_guard import is_write_repo_agent as _impl

    return _impl(agent_name)


def repo_credential_incomplete(repo_key: str) -> dict | None:
    from src.domains.mgmt.user.repo_credential_guard import (
        repo_credential_incomplete as _impl,
    )

    return _impl(repo_key)


def repo_credential_guard_code() -> str:
    from src.domains.mgmt.user.repo_credential_guard import REPO_CREDENTIAL_INCOMPLETE

    return REPO_CREDENTIAL_INCOMPLETE


def require_repo_credentials_complete(
        repo_key: str, action_label: str = "", user=None,
        allow_incomplete_credentials: bool = False) -> None:
    from src.domains.mgmt.user.repo_credential_guard import (
        require_repo_credentials_complete as _impl,
    )

    _impl(repo_key, action_label, user, allow_incomplete_credentials)


@contextmanager
def _mgmt_cursor(write: bool = False):
    conn = None
    fallback = False
    try:
        conn = db_registry.domain_db("mgmt")
    except Exception:
        conn = None
    if conn is None:
        from src.kernel import session_manager

        conn = session_manager.db
        fallback = True
    c = conn.cursor()
    try:
        yield c
        if write and fallback:
            conn.commit()
    except Exception:
        if write and fallback:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        try:
            c.close()
        except Exception:
            pass


_TABLES: dict[str, set[str]] = {
    "managed_repos": {
        "repo_key", "repo_owner", "repo_name", "full_name", "webhook_id", "dev_scene",
        "bot_username", "created_at", "is_admin", "gitcode_publish_repo", "deploy_url",
        "host_status", "scene_recommend_config", "org_id", "host_user_id", "webhook_secret",
        "bot_token_status", "host_vcs_username", "host_step", "host_error", "host_updated_at",
        "bot_gitcode_token", "gitcode_webhook_token", "bot_github_token", "github_webhook_token",
        
        "vcs_status", "vcs_missing_since", "vcs_last_error_code", "vcs_last_error_at",
        "vcs_probe_result", "vcs_probe_at", "vcs_next_probe_at", "vcs_fail_count",
    },
    "organization": {"id", "is_personal", "org_scene_id"},
    "devops_pipeline_scene": {
        "id", "scene_id", "repo_key", "scene_type", "org_id", "is_active",
        "name", "display_name", "nodes_json",
    },
    "grape_t_org_dispatch_aggregate": {"dispatch_id", "terminal_status", "status", "comment_posted"},
    "grape_t_org_dispatch_closure": {
        "dispatch_id", "revision", "terminal_status", "status", "seq",
        "comment_posted", "issue_status", "error", "created_at", "updated_at",
    },
    "grape_t_org_dispatch_comment_outbox": {
        "dispatch_id", "target_id", "kind", "revision", "target_status",
        "org_repo_key", "org_issue_number", "repo_key", "child_issue_number",
        "pr_number", "error", "status", "attempts", "next_at",
        "external_comment_id", "last_error", "created_at", "updated_at",
    },
    "agent_shared_knowledge": {
        "id", "scope", "repo_key", "agent_type", "issue_num", "file_path", "status",
        "source_seq", "created_by", "created_at", "obs_key", "content_hash", "updated_at",
        "source", "archived", "description", "name", "org_id",
    },
    "scene_market": {
        "id", "name", "display_name", "version", "description", "market_description", "icon",
        "category_id", "is_featured", "like_count", "source", "source_user_id",
        "recommended_template", "nodes_json", "onboarding", "tags", "author", "content_hash",
        "obs_icon_key", "is_active", "created_by", "updated_by", "created_at", "updated_at",
        "scope", "repo_key", "preset_custom_fields", "org_id",
    },
    "autopilot_tasks": {
        "id", "name", "repo_key", "scene_id", "description", "cron", "agent_chain",
        "issue_number", "max_retry", "enabled", "last_run_at", "next_run_at", "created_at",
        "updated_at", "created_by", "agent_type", "instruction", "skill_name",
        "engine_runtime_ids", "custom_fields", "work_branch",
        
        "dispatch_state", "dispatch_state_reason", "dispatch_state_at",
    },
    "grape_accounts": {
        "id", "username", "email", "email_source", "password_hash", "nickname",
        "avatar_url", "status", "token_version", "email_verified", "email_is_placeholder",
        "created_by_oauth", "last_active_at", "last_login_at", "created_at", "updated_at",
        "username_lower",
    },
    "unified_user_mapping": {
        "user_id", "gitcode_user", "gitcode_nickname", "feishu_open_id", "feishu_name",
        "github_login", "dingtalk_user_id", "updated_at", "app_id", "gitcode_id",
    },
}


def available() -> bool:
    from src.kernel import db_registry
    return db_registry.uses_own_dsn("mgmt")


def _check(table: str, columns: list[str]) -> None:
    if table not in _TABLES:
        raise ValueError(f"table '{table}' 未在 mgmt lib 允许列表内")
    unknown = [c for c in columns if c not in _TABLES[table]]
    if unknown:
        raise ValueError(f"column(s) {unknown} 未在 '{table}' 允许列表内")


def fetch_rows(table: str, columns: list[str], where: str = "", params: tuple = (),
               order_by: str = "", limit: int = 0) -> list[tuple]:
    _check(table, columns)
    sql = f"SELECT {', '.join(columns)} FROM {table}"
    if where:
        sql += f" WHERE {where}"
    if order_by:
        sql += f" ORDER BY {order_by}"
    if limit:
        sql += f" LIMIT {int(limit)}"
    if db_registry.uses_own_dsn("mgmt"):
        with db_registry.cursor("mgmt") as c:
            c.execute(sql, params)
            return [tuple(r) for r in c.fetchall()]
    
    
    from src.kernel import session_manager
    from src.kernel.session_manager import _is_mysql_backend

    c = session_manager.db.cursor()
    try:
        c.execute(sql if _is_mysql_backend() else sql.replace("%s", "?"), params)
        return [tuple(r) for r in c.fetchall()]
    finally:
        try:
            c.close()
        except Exception:
            pass


def fetch_one(table: str, columns: list[str], where: str = "", params: tuple = (),
              order_by: str = "") -> tuple | None:
    rows = fetch_rows(table, columns, where, params, order_by, limit=1)
    return rows[0] if rows else None




def get_repo_field(repo_key: str, field: str) -> Any:
    row = fetch_one("managed_repos", [field], "repo_key=%s", (repo_key,))
    return row[0] if row else None






_REPO_WRITABLE = {"deploy_url", "bot_token_status"}


def set_repo_fields(repo_key: str, fields: dict[str, Any]) -> int:
    unknown = [k for k in fields if k not in _REPO_WRITABLE]
    if unknown:
        raise ValueError(f"column(s) {unknown} not writable through mgmt lib")
    cols = [k for k in fields if k in _REPO_WRITABLE]
    if not cols:
        return 0
    sets = ", ".join(f"{c}=%s" for c in cols)
    with db_registry.cursor("mgmt") as c:
        c.execute(f"UPDATE managed_repos SET {sets} WHERE repo_key=%s",
                  tuple(fields[c] for c in cols) + (repo_key,))
        return int(c.rowcount or 0)








_VCS_HEALTH_COLUMNS: tuple[str, ...] = (
    "vcs_status",          
    "vcs_missing_since",   
    "vcs_last_error_code", 
    "vcs_last_error_at",   
    "vcs_probe_result",    
    "vcs_probe_at",        
    "vcs_next_probe_at",   
    "vcs_fail_count",      
)
_VCS_HEALTH_INT_COLUMNS = {"vcs_fail_count"}


def get_repo_vcs_health(repo_key: str) -> dict:
    row = fetch_one("managed_repos", list(_VCS_HEALTH_COLUMNS), "repo_key=%s", (repo_key,))
    if not row:
        return {}
    return dict(zip(_VCS_HEALTH_COLUMNS, row))


def set_repo_vcs_health(repo_key: str, fields: dict[str, Any]) -> int:
    unknown = [k for k in fields if k not in _VCS_HEALTH_COLUMNS]
    if unknown:
        raise ValueError(f"column(s) {unknown} not writable through mgmt lib")
    cols = [k for k in fields if k in _VCS_HEALTH_COLUMNS]
    if not cols:
        return 0
    sets = ", ".join(f"{c}=%s" for c in cols)
    sql = f"UPDATE managed_repos SET {sets} WHERE repo_key=%s"
    params = tuple(fields[c] for c in cols) + (repo_key,)
    if db_registry.uses_own_dsn("mgmt"):
        with db_registry.cursor("mgmt") as c:
            c.execute(sql, params)
            return int(c.rowcount or 0)
    from src.kernel import session_manager
    from src.kernel.session_manager import _is_mysql_backend, db_lock

    with db_lock:
        c = session_manager.db.cursor()
        try:
            c.execute(sql if _is_mysql_backend() else sql.replace("%s", "?"), params)
            changed = int(c.rowcount or 0)
            session_manager.db.commit()
            return changed
        finally:
            try:
                c.close()
            except Exception as _e:  
                logging.getLogger(__name__).debug("close cursor failed: %s", _e)


def ensure_repo_row(repo_key: str, repo_owner: str, repo_name: str, full_name: str = "") -> int:
    with db_registry.cursor("mgmt") as c:
        c.execute(
            "INSERT IGNORE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (%s, %s, %s, %s)",
            (repo_key, repo_owner, repo_name, full_name or f"{repo_owner}/{repo_name}"))
        return int(c.rowcount or 0)


def org_member_role(user_id: Any, org_id: str) -> str:
    from src.domains.mgmt.user.org_db import get_member_role as _impl

    return _impl(user_id, org_id) or ""


def get_repo_org_id(repo_key: str) -> Any:
    row = fetch_one("managed_repos", ["org_id"], "repo_key=%s", (repo_key,), "repo_key")
    return row[0] if row else None


def get_org_is_personal(org_id: str) -> bool:
    if not org_id:
        return False
    row = fetch_one("organization", ["is_personal"], "id=%s", (org_id,))
    return bool(row[0]) if row else False


def get_scene_org_metadata(scene_id: str, repo_key: str = "") -> dict[str, str]:
    where = "scene_id=%s"
    params: list = [scene_id]
    if repo_key:
        where += " AND repo_key=%s"
        params.append(repo_key)
    where += " AND is_active=1"
    row = fetch_one("devops_pipeline_scene", ["scene_type", "org_id"], where, tuple(params))
    return {
        "scene_type": str(row[0] or "") if row else "",
        "org_id": str(row[1] or "") if row else "",
    }


def migrate_org_scene_type() -> None:
    with _mgmt_cursor(write=True) as c:
        org_scene_ids = [
            r[0] for r in c.execute(
                "SELECT org_scene_id FROM organization "
                "WHERE org_scene_id IS NOT NULL AND org_scene_id<>''").fetchall()
        ]
        legacy = "(scene_type IS NULL OR scene_type='' OR scene_type='standard')"
        prefix = "scene_id LIKE 'custom-org-%'"
        if org_scene_ids:
            marks = ",".join("?" * len(org_scene_ids))
            c.execute(
                f"UPDATE devops_pipeline_scene SET scene_type='org' "
                f"WHERE {legacy} AND ({prefix} OR scene_id IN ({marks}))",
                tuple(org_scene_ids),
            )
        else:
            c.execute(
                f"UPDATE devops_pipeline_scene SET scene_type='org' "
                f"WHERE {legacy} AND {prefix}")


_LEGACY_ORG_SCENE_NODE_IDS = ("org_intake", "org_dispatch", "org_aggregate")
_LEGACY_ORG_SCENE_SKILLS = ("org-intake-cli", "org-dispatch-cli", "org-aggregate-cli")


def _is_legacy_org_scene_nodes(nodes) -> bool:
    if not isinstance(nodes, list) or len(nodes) != 3:
        return False
    try:
        return (
            tuple(str(n.get("id") or "") for n in nodes) == _LEGACY_ORG_SCENE_NODE_IDS
            and tuple(str(n.get("skill") or "") for n in nodes) == _LEGACY_ORG_SCENE_SKILLS
        )
    except Exception:
        return False


def migrate_org_scene_vod_node() -> list[dict]:
    import json as _json  

    from src.domains.mgmt.pipeline_config import (  
        ORG_SCENE_DESCRIPTION,
        ORG_SCENE_NODES,
        _get_scene_columns,
        fill_scene_nodes_skill_id,
    )

    cols = _get_scene_columns() or set()
    has_display = "display_name" in cols
    has_desc = "description" in cols
    select_fields = ["id", "scene_id", "repo_key", "name", "nodes_json"]
    if has_display:
        select_fields.append("display_name")
    if has_desc:
        select_fields.append("description")
    pos = {name: i for i, name in enumerate(select_fields)}

    vod_node = dict(ORG_SCENE_NODES[0])
    changes: list[dict] = []
    touched: list[tuple[str, str]] = []
    with _mgmt_cursor(write=True) as c:
        rows = c.execute(
            "SELECT " + ", ".join(select_fields) +
            " FROM devops_pipeline_scene WHERE scene_type='org'").fetchall()
        for row in rows:
            scene_id = row[pos["scene_id"]]
            repo_key = row[pos["repo_key"]]
            name = row[pos["name"]]
            try:
                nodes = _json.loads(row[pos["nodes_json"]] or "[]")
            except Exception:
                continue
            if not isinstance(nodes, list) or not _is_legacy_org_scene_nodes(nodes):
                continue
            old_name = str(name or "")
            old_len = len(nodes)
            nodes = fill_scene_nodes_skill_id(
                [dict(vod_node)] + nodes, repo_key=str(repo_key or ""))
            new_name = ("组织需求下派" if old_name.startswith("组织任务下派")
                        else old_name)
            old_display = (str(row[pos["display_name"]] or "") if has_display
                           else old_name) or old_name
            new_display = ("组织需求下派" if old_display.startswith("组织任务下派")
                           else old_display)
            old_desc = (str(row[pos["description"]] or "") if has_desc else "")
            new_desc = (ORG_SCENE_DESCRIPTION
                        if old_desc in ("", "组织需求接收、任务下派与结果聚合")
                        else old_desc)
            set_parts = ["name=?", "nodes_json=?", "updated_at=datetime('now')"]
            values: list = [new_name, _json.dumps(nodes, ensure_ascii=False)]
            if has_display:
                set_parts.append("display_name=?")
                values.append(new_display)
            if has_desc:
                set_parts.append("description=?")
                values.append(new_desc)
            c.execute(
                "UPDATE devops_pipeline_scene SET " + ", ".join(set_parts) +
                " WHERE id=?", tuple(values + [row[pos["id"]]]),
            )
            changes.append({
                "scene_id": str(scene_id or ""),
                "repo_key": str(repo_key or ""),
                "old_name": old_name,
                "new_name": new_name,
                "old_display_name": old_display,
                "new_display_name": new_display,
                "nodes_before": old_len,
                "nodes_after": len(nodes),
            })
            touched.append((str(scene_id or ""), str(repo_key or "")))
    if touched:
        try:
            from src.domains.mgmt.pipeline_config import invalidate_scene_cache  
            for scene_id, repo_key in touched:
                invalidate_scene_cache(scene_id, repo_key)
        except Exception:
            pass
    return changes


def normalize_org_scene_node_names() -> int:
    import json as _json  

    name_by_id = {
        "org_vod": "vod",
        "org_intake": "issue",
        "org_dispatch": "coding",
        "org_aggregate": "qa",
    }
    changed = 0
    with _mgmt_cursor(write=True) as c:
        rows = c.execute(
            "SELECT id, nodes_json FROM devops_pipeline_scene WHERE scene_type='org'"
        ).fetchall()
        for row in rows:
            try:
                nodes = _json.loads(row[1] or "[]")
            except Exception:
                continue
            if not isinstance(nodes, list):
                continue
            touched = False
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                tag = name_by_id.get(str(node.get("id") or ""))
                if tag and str(node.get("name") or "") != tag:
                    node["name"] = tag
                    touched = True
            if not touched:
                continue
            c.execute(
                "UPDATE devops_pipeline_scene SET nodes_json=?, "
                "updated_at=datetime('now') WHERE id=?",
                (_json.dumps(nodes, ensure_ascii=False), row[0]),
            )
            changed += 1
        
        market_rows = c.execute(
            "SELECT id, nodes_json FROM scene_market "
            "WHERE name='org' AND source='official'"
        ).fetchall()
        for row in market_rows:
            try:
                nodes = _json.loads(row[1] or "[]")
            except Exception:
                continue
            if not isinstance(nodes, list):
                continue
            touched = False
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                tag = name_by_id.get(str(node.get("id") or ""))
                if tag and str(node.get("name") or "") != tag:
                    node["name"] = tag
                    touched = True
            if not touched:
                continue
            c.execute(
                "UPDATE scene_market SET nodes_json=?, updated_at=datetime('now') "
                "WHERE id=?", (_json.dumps(nodes, ensure_ascii=False), row[0]),
            )
            changed += 1
    return changed


def fill_org_scene_template_nodes() -> list[dict]:
    import json as _json  

    from src.domains.mgmt.pipeline_config import (  
        ORG_SCENE_NODES,
        fill_scene_nodes_skill_id,
    )

    canonical = {str(n["id"]): n for n in ORG_SCENE_NODES}
    order = {str(n["id"]): i for i, n in enumerate(ORG_SCENE_NODES)}
    changes: list[dict] = []
    touched: list[tuple[str, str]] = []
    with _mgmt_cursor(write=True) as c:
        rows = c.execute(
            "SELECT id, scene_id, repo_key, nodes_json "
            "FROM devops_pipeline_scene WHERE scene_type='org'"
        ).fetchall()
        for row in rows:
            try:
                nodes = _json.loads(row[3] or "[]")
            except Exception as _e:  
                log.debug(f"fill_org_scene_template_nodes: skip scene {row[1]!r}: {_e}")
                continue
            if not isinstance(nodes, list) or len(nodes) != len(canonical) - 1:
                continue
            ids = [str(n.get("id") or "") for n in nodes if isinstance(n, dict)]
            if len(ids) != len(nodes) or set(ids) - set(canonical) or len(set(ids)) != len(ids):
                continue
            if any(n.get("skip") for n in nodes if isinstance(n, dict)):
                continue
            missing = [nid for nid in canonical if nid not in ids]
            if not missing:
                continue
            by_id = {str(n.get("id")): dict(n) for n in nodes if isinstance(n, dict)}
            for nid in missing:
                by_id[nid] = dict(canonical[nid])
            merged = fill_scene_nodes_skill_id(
                [by_id[nid] for nid in sorted(by_id, key=lambda x: order[x])],
                repo_key=str(row[2] or ""))
            c.execute(
                "UPDATE devops_pipeline_scene SET nodes_json=?, "
                "updated_at=datetime('now') WHERE id=?",
                (_json.dumps(merged, ensure_ascii=False), row[0]),
            )
            changes.append({"scene_id": str(row[1] or ""),
                            "repo_key": str(row[2] or ""),
                            "added": missing})
            touched.append((str(row[1] or ""), str(row[2] or "")))
    if touched:
        try:
            from src.domains.mgmt.pipeline_config import invalidate_scene_cache  
            for scene_id, repo_key in touched:
                invalidate_scene_cache(scene_id, repo_key)
        except Exception as _e:  
            log.debug(f"fill_org_scene_template_nodes: cache invalidation failed: {_e}")
    return changes


def refresh_official_org_scene_template(pipelines_path: str) -> int:
    import json as _json  
    import os as _os  

    if not _os.path.exists(pipelines_path):
        return 0
    with open(pipelines_path, "r", encoding="utf-8") as fh:
        data = _json.load(fh)
    scene = (data.get("scenes") or {}).get("org") or {}
    if not scene:
        return 0
    nodes = _json.dumps(scene.get("nodes", []), ensure_ascii=False)
    display = scene.get("name", "org")
    desc = scene.get("description", "")
    onb = scene.get("onboarding", "repo-onboarding")
    with _mgmt_cursor(write=True) as c:
        row = c.execute(
            "SELECT id, display_name, description, nodes_json, onboarding, scope "
            "FROM scene_market WHERE name='org' AND source='official' "
            "AND COALESCE(repo_key,'')='' AND COALESCE(source_user_id,'0')='0' "
            "ORDER BY CASE WHEN scope='org' THEN 0 ELSE 1 END, id LIMIT 1"
        ).fetchone()
        if row:
            cur = (str(row[1] or ""), str(row[2] or ""), str(row[3] or ""),
                   str(row[4] or ""), str(row[5] or ""))
            if cur == (display, desc, nodes, onb, "org"):
                return 0
            c.execute(
                "UPDATE scene_market SET scope='org', display_name=?, description=?, "
                "nodes_json=?, onboarding=?, updated_at=datetime('now') WHERE id=?",
                (display, desc, nodes, onb, row[0]),
            )
            return 1
        c.execute(
            "INSERT OR IGNORE INTO scene_market "
            "(name, display_name, version, description, market_description, "
            "category_id, is_featured, like_count, source, source_user_id, "
            "recommended_template, nodes_json, onboarding, is_active, scope) "
            "VALUES ('org', ?, '1.0.0', '', ?, 1, 0, 0, 'official', 0, '', ?, ?, 1, 'org')",
            (display, display, nodes, onb),
        )
        return 1


def seed_official_scene_market(pipelines_path: str) -> int:
    import json as _json
    import os as _os

    if not _os.path.exists(pipelines_path):
        return 0
    with open(pipelines_path, "r", encoding="utf-8") as fh:
        data = _json.load(fh)
    imported = 0
    with _mgmt_cursor(write=True) as c:
        for sid, scene in (data.get("scenes") or {}).items():
            nodes = _json.dumps(scene.get("nodes", []), ensure_ascii=False)
            scope = "org" if sid == "org" else "official"
            if sid == "org":
                c.execute(
                    "UPDATE scene_market SET scope='org', display_name=?, "
                    "description=?, nodes_json=?, onboarding=?, updated_at=datetime('now') "
                    "WHERE name=? AND source='official' AND scope='official'",
                    (scene.get("name", sid), scene.get("description", ""), nodes,
                     scene.get("onboarding", "repo-onboarding"), sid),
                )
            c.execute(
                "INSERT OR IGNORE INTO scene_market "
                "(name, display_name, version, description, market_description, "
                "category_id, is_featured, like_count, source, source_user_id, "
                "recommended_template, nodes_json, onboarding, is_active, scope) "
                "VALUES (?,?, '1.0.0', '', ?, 1, 0, 0, 'official', 0, '', ?, ?, 1, ?)",
                (sid, scene.get("name", sid), scene.get("name", sid), nodes,
                 scene.get("onboarding", "repo-onboarding"), scope),
            )
            if int(getattr(c, "rowcount", 0) or 0) > 0:
                imported += 1
    return imported


def repo_pr_url(repo_key: str, pr_number) -> str:
    from src.domains.mgmt.repo_web_urls import pr_url as _impl

    return _impl(repo_key, pr_number)


def repo_url(repo_key: str) -> str:
    from src.domains.mgmt.repo_web_urls import repo_url as _impl

    return _impl(repo_key)


def repo_issue_url(repo_key: str, issue_number) -> str:
    from src.domains.mgmt.repo_web_urls import issue_url as _impl

    return _impl(repo_key, issue_number)





_OFFICIAL_FEEDBACK_SCOPES = ("official",)
_OFFICIAL_FEEDBACK_KINDS = ("cli", "platform")
FEEDBACK_APP_IDS = ("grape-dsh", "grape-kit", "grape-cli")
FEEDBACK_VOICE_ORIGINS = ("manual_form", "conversation", "client_telemetry")
_FEEDBACK_VOICE_ORIGIN_SQL = "(" + ",".join(
    f"'{origin}'" for origin in FEEDBACK_VOICE_ORIGINS) + ")"


def feedback_is_voice(origin) -> bool:
    return str(origin or "").strip().lower() in FEEDBACK_VOICE_ORIGINS


def feedback_routes_to_official(source, skill_scope, feedback_kind, origin="") -> bool:
    if feedback_is_voice(origin):
        return False
    is_user = (source or "agent") == "user"
    scope = (skill_scope or "").lower()
    kind = (feedback_kind or "").lower()
    return (not is_user) and (scope in _OFFICIAL_FEEDBACK_SCOPES
                              or kind in _OFFICIAL_FEEDBACK_KINDS)


def get_dispatch_aggregate_comment(dispatch_id: str, terminal_status: str,
                                   revision: int = 0) -> int:
    where = "dispatch_id=%s"
    params: tuple = (str(dispatch_id),)
    if revision:
        where += " AND revision=%s"
        params += (int(revision),)
    row = fetch_one(
        "grape_t_org_dispatch_closure", ["comment_posted"],
        where, params, order_by="revision DESC",
    )
    return int(row[0] or 0) if row else 0


def mark_dispatch_aggregate_comment(dispatch_id: str, terminal_status: str,
                                    revision: int = 0) -> None:
    with _mgmt_cursor(write=True) as c:
        if revision:
            c.execute(
                "UPDATE grape_t_org_dispatch_closure SET comment_posted=1, "
                "updated_at=datetime('now') WHERE dispatch_id=? AND revision=?",
                (str(dispatch_id), int(revision)),
            )
        else:
            c.execute(
                "UPDATE grape_t_org_dispatch_closure SET comment_posted=1, "
                "updated_at=datetime('now') WHERE dispatch_id=?",
                (str(dispatch_id),),
            )


def list_user_ids_by_open_id(open_id: str) -> list[str]:
    rows = fetch_rows("unified_user_mapping", ["user_id"], "feishu_open_id=%s", (open_id,))
    return [r[0] for r in rows]


def get_feishu_open_id(user_id: str) -> str:
    row = fetch_one("unified_user_mapping", ["feishu_open_id"], "user_id=%s", (user_id,))
    return (row[0] or "") if row else ""


def list_all_user_ids() -> list[str]:
    rows = fetch_rows("unified_user_mapping", ["user_id"])
    return sorted({r[0] for r in rows if r[0]})


def list_baseline_knowledge_files(repo_key: str) -> list[tuple]:
    return fetch_rows(
        "agent_shared_knowledge", ["file_path", "obs_key"],
        "repo_key=%s AND scope='baseline' AND obs_key<>'' AND obs_key IS NOT NULL AND archived=0",
        (repo_key,), "id DESC",
    )


def list_knowledge_obs_keys(repo_key: str, scope: str, agent_type: str, issue_num: int) -> list[str]:
    rows = fetch_rows(
        "agent_shared_knowledge", ["obs_key"],
        "repo_key=%s AND scope=%s AND agent_type=%s AND issue_num=%s "
        "AND obs_key<>'' AND obs_key IS NOT NULL",
        (repo_key, scope, agent_type, issue_num), "id DESC",
    )
    return [r[0] for r in rows if r[0]]


def get_autopilot_task_brief(task_id: int) -> tuple | None:
    row = fetch_one("autopilot_tasks", ["repo_key", "name"], "id=%s", (int(task_id),))
    return tuple(row) if row else None


def mark_default_featured(names: list[str]) -> int:
    names = [n for n in (names or []) if n]
    if not names:
        return 0
    ph = ", ".join(["%s"] * len(names))
    sql = (f"UPDATE scene_market SET is_featured=1, updated_at=NOW() "
           f"WHERE name IN ({ph}) AND source='official' AND is_active=1")
    with db_registry.cursor("mgmt") as c:
        c.execute(sql, tuple(names))
        return int(c.rowcount or 0)


_SCENE_CONTENT_COLS = (
    "display_name", "version", "description", "market_description", "icon", "category_id",
    "cat_l1_id", "cat_l2_id",
    "recommended_template", "nodes_json", "onboarding", "tags", "author", "content_hash",
    "obs_icon_key", "preset_custom_fields",
)


_SCENE_FIELD_ALIASES: dict[str, str] = {
    "market_desc": "market_description",
    "tags_str": "tags",
}
_SCENE_REQUIRED = ("name", "source", "scope")


_SCENE_CATEGORY_COLS = ("cat_l1_id", "cat_l2_id", "category_id")


def _scene_category_backfill_cols(payload: dict[str, Any], old_category_id: int,
                                  old_l1: int, old_l2: int) -> list[str]:
    changed: list[str] = []
    if "cat_l1_id" in payload:
        from src.kernel.category import sync_category_target  
        l1, l2 = sync_category_target(payload.get("cat_l1_id"), payload.get("cat_l2_id"),
                                      old_l1, old_l2)
        payload["cat_l1_id"], payload["cat_l2_id"] = l1, l2
        if int(l1 or 0) != int(old_l1 or 0):
            changed.append("cat_l1_id")
        if int(l2 or 0) != int(old_l2 or 0):
            changed.append("cat_l2_id")
    new_category_id = int(payload.get("category_id") or 0)
    if new_category_id and new_category_id != int(old_category_id or 0):
        changed.append("category_id")
    
    return [col for col in _SCENE_CATEGORY_COLS if col in changed]


def _scene_where(scene_id: str | None, row_id: int | None, repo_key: str | None):
    parts, params = [], []
    if row_id is not None:
        parts.append("id=%s"); params.append(int(row_id))
    if scene_id:
        parts.append("scene_id=%s"); params.append(scene_id)
    if repo_key:
        parts.append("repo_key=%s"); params.append(repo_key)
    if not parts:
        raise ValueError("必须给 scene_id / id / repo_key 之一")
    return " AND ".join(parts), tuple(params)


def set_scene_deploy_url(deploy_url: str, scene_id: str | None = None, row_id: int | None = None,
                         repo_key: str | None = None, require_active: bool = False) -> int:
    where, params = _scene_where(scene_id, row_id, repo_key)
    if require_active:
        where += " AND is_active=1"
    with db_registry.cursor("mgmt") as c:
        c.execute(f"UPDATE devops_pipeline_scene SET deploy_url=%s WHERE {where}",
                  (deploy_url,) + params)
        return int(c.rowcount or 0)


def set_scene_nodes(nodes_json: str, scene_id: str | None = None, row_id: int | None = None,
                    repo_key: str | None = None, expected_hash: str | None = None) -> dict[str, Any]:
    import hashlib

    new_hash = hashlib.sha1(nodes_json.encode("utf-8")).hexdigest()[:12]
    where, params = _scene_where(scene_id, row_id, repo_key)
    with db_registry.cursor("mgmt") as c:
        c.execute(f"SELECT nodes_json FROM devops_pipeline_scene WHERE {where} LIMIT 1", params)
        row = c.fetchone()
        if row is None:
            return {"action": "mismatch", "changed": 0, "hash": new_hash}
        old_raw = row[0] or ""
        old_hash = hashlib.sha1(old_raw.encode("utf-8")).hexdigest()[:12] if old_raw else ""
        if old_hash == new_hash:
            return {"action": "skipped", "changed": 0, "hash": new_hash}
        if expected_hash and old_hash != expected_hash:
            return {"action": "mismatch", "changed": 0, "hash": new_hash}
        c.execute(f"UPDATE devops_pipeline_scene SET nodes_json=%s, updated_at=NOW() WHERE {where}",
                  (nodes_json,) + params)
        
        
        
        try:
            from src.domains.mgmt.pipeline_config import invalidate_scene_cache
            invalidate_scene_cache(scene_id or "", repo_key or "")
        except Exception as exc:  
            log.warning("scene_nodes_write invalidate_scene_cache failed: %s", exc)
        return {"action": "updated", "changed": int(c.rowcount or 0), "hash": new_hash}




def upsert_user_mapping_feishu(user_id: str, open_id: str, feishu_name: str, app_id: str) -> dict[str, Any]:
    with db_registry.cursor("mgmt") as c:
        c.execute("INSERT IGNORE INTO unified_user_mapping (user_id) VALUES (%s)", (str(user_id),))
        created = int(c.rowcount or 0)
        c.execute("UPDATE unified_user_mapping SET feishu_open_id=%s, feishu_name=%s, app_id=%s, "
                  "updated_at=NOW() WHERE user_id=%s",
                  (open_id, feishu_name, app_id, str(user_id)))
        return {"action": "updated", "created": created, "changed": int(c.rowcount or 0)}


def clear_user_mapping_feishu(user_id: str = "", app_id: str = "") -> int:
    if not user_id and not app_id:
        raise ValueError("user_id / app_id 至少给一个")
    sets = "feishu_open_id='', feishu_name='', app_id='', updated_at=NOW()"
    if app_id and not user_id:
        
        sql = f"UPDATE unified_user_mapping SET {sets} WHERE app_id=%s"
        params: tuple = (app_id,)
    else:
        sql = f"UPDATE unified_user_mapping SET {sets} WHERE user_id=%s"
        params = (str(user_id),)
    with db_registry.cursor("mgmt") as c:
        c.execute(sql, params)
        return int(c.rowcount or 0)


def set_user_mapping_nickname(user_id: str, nickname: str) -> dict[str, Any]:
    with db_registry.cursor("mgmt") as c:
        c.execute("INSERT IGNORE INTO unified_user_mapping (user_id) VALUES (%s)", (str(user_id),))
        created = int(c.rowcount or 0)
        c.execute("UPDATE unified_user_mapping SET gitcode_nickname=%s, updated_at=NOW() "
                  "WHERE user_id=%s", (nickname or "", str(user_id)))
        return {"action": "updated", "created": created, "changed": int(c.rowcount or 0)}


def delete_feishu_onboard_task(app_id: str) -> int:
    if not app_id:
        return 0
    with db_registry.cursor("mgmt") as c:
        c.execute("DELETE FROM feishu_onboard_task WHERE app_id=%s", (app_id,))
        return int(c.rowcount or 0)


def mark_external_identity_expired(grape_user_id: str, provider: str) -> int:
    with db_registry.cursor("mgmt") as c:
        c.execute("UPDATE external_identities SET status=4 "
                  "WHERE grape_user_id=%s AND provider=%s AND status=1",
                  (str(grape_user_id), provider))
        return int(c.rowcount or 0)




def set_autopilot_run_info(task_id: int, last_run_at: str, next_run_at: str) -> int:
    with db_registry.cursor("mgmt") as c:
        c.execute("UPDATE autopilot_tasks SET last_run_at=%s, next_run_at=%s, updated_at=%s "
                  "WHERE id=%s", (last_run_at, next_run_at, last_run_at, int(task_id)))
        return int(c.rowcount or 0)


def set_autopilot_engine_ids(task_id: int, engine_runtime_ids_json: str) -> int:
    with db_registry.cursor("mgmt") as c:
        c.execute("UPDATE autopilot_tasks SET engine_runtime_ids=%s WHERE id=%s",
                  (engine_runtime_ids_json, int(task_id)))
        return int(c.rowcount or 0)


def set_autopilot_failure_state(task_id: int, consecutive_failures: int, last_error_code: str,
                                offline_since: str, backoff_until: str, circuit_paused: int,
                                updated_at: str) -> int:
    with db_registry.cursor("mgmt") as c:
        c.execute("UPDATE autopilot_tasks SET last_run_at=%s, next_run_at=%s, "
                  "consecutive_failures=%s, last_error_code=%s, offline_since=%s, "
                  "backoff_until=%s, circuit_paused=%s, updated_at=%s WHERE id=%s",
                  (updated_at, backoff_until or "", int(consecutive_failures or 0),
                   last_error_code or "", offline_since or "", backoff_until or "",
                   1 if circuit_paused else 0, updated_at, int(task_id)))
        return int(c.rowcount or 0)


def clear_autopilot_failure_state(task_id: int, next_run_at: str, updated_at: str) -> int:
    with db_registry.cursor("mgmt") as c:
        c.execute("UPDATE autopilot_tasks SET next_run_at=%s, consecutive_failures=0, "
                  "last_error_code='', offline_since='', backoff_until='', circuit_paused=0, "
                  "updated_at=%s WHERE id=%s",
                  (next_run_at or "", updated_at, int(task_id)))
        return int(c.rowcount or 0)




def upsert_baseline_knowledge(repo_key: str, display_name: str, description: str,
                              file_path: str, obs_key: str, content_hash: str) -> dict[str, Any]:
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT id FROM agent_shared_knowledge "
                  "WHERE repo_key=%s AND scope='baseline' AND name=%s AND archived=0 LIMIT 1",
                  (repo_key, display_name))
        row = c.fetchone()
        if row:
            kid = int(row[0])
            c.execute("UPDATE agent_shared_knowledge SET status='accepted', obs_key=%s, "
                      "content_hash=%s, created_by='system', source='system', name=%s, "
                      "description=%s WHERE id=%s",
                      (obs_key, content_hash, display_name, description, kid))
            return {"action": "updated", "id": kid, "changed": int(c.rowcount or 0)}
        c.execute("INSERT INTO agent_shared_knowledge "
                  "(scope, repo_key, agent_type, issue_num, file_path, status, obs_key, "
                  "content_hash, created_by, source, name, description) "
                  "VALUES ('baseline', %s, '', 0, %s, 'accepted', %s, %s, 'system', 'system', %s, %s)",
                  (repo_key, file_path, obs_key, content_hash, display_name, description))
        return {"action": "inserted", "id": int(c.lastrowid or 0), "changed": 1}


def ensure_scene_knowledge_ref(knowledge_id: int, scene_id: str = "", agent_type: str = "",
                               issue_num: int = 0, created_by: str = "system") -> int:
    with db_registry.cursor("mgmt") as c:
        c.execute("INSERT IGNORE INTO scene_knowledge_ref "
                  "(knowledge_id, scene_id, agent_type, issue_num, enabled, created_by) "
                  "VALUES (%s, %s, %s, %s, 1, %s)",
                  (int(knowledge_id), scene_id, agent_type, native_issue_number(issue_num), created_by))
        return int(c.rowcount or 0)


def delete_event_knowledge(repo_key: str, scope: str, agent_type: str, issue_num: int) -> dict[str, int]:
    with db_registry.cursor("mgmt") as c:
        params = (repo_key, scope, agent_type, native_issue_number(issue_num))
        c.execute("SELECT id FROM agent_shared_knowledge WHERE repo_key=%s AND scope=%s "
                  "AND agent_type=%s AND issue_num=%s", params)
        kids = [int(r[0]) for r in c.fetchall()]
        refs_deleted = 0
        if kids:
            ph = ",".join(["%s"] * len(kids))
            c.execute(f"DELETE FROM scene_knowledge_ref WHERE knowledge_id IN ({ph})", tuple(kids))
            refs_deleted = int(c.rowcount or 0)
        c.execute("DELETE FROM agent_shared_knowledge WHERE repo_key=%s AND scope=%s "
                  "AND agent_type=%s AND issue_num=%s", params)
        return {"knowledge": len(kids), "refs_deleted": refs_deleted,
                "rows_deleted": int(c.rowcount or 0)}


def replace_scene_skill_ref(scene_id: int, refs: list[dict[str, Any]]) -> dict[str, int]:
    with db_registry.cursor("mgmt") as c:
        c.execute("DELETE FROM scene_skill_ref WHERE scene_id=%s", (int(scene_id),))
        deleted = int(c.rowcount or 0)
        inserted = 0
        for r in refs or []:
            c.execute("INSERT IGNORE INTO scene_skill_ref (scene_id, skill_id, skill_name) "
                      "VALUES (%s, %s, %s)",
                      (int(scene_id), int(r.get("skill_id") or 0), str(r.get("skill_name") or "")))
            inserted += int(c.rowcount or 0)
        return {"deleted": deleted, "inserted": inserted}


def upsert_scene_content(name: str, payload: dict[str, Any], source: str = "official",
                         scope: str = "official", repo_key: str = "", source_user_id: str = "") -> dict[str, Any]:
    
    payload = {_SCENE_FIELD_ALIASES.get(k, k): v for k, v in (payload or {}).items()}
    cols = [c for c in _SCENE_CONTENT_COLS if c in payload]
    with db_registry.cursor("mgmt") as cur:
        cur.execute("SELECT id, content_hash, tags, cat_l1_id, cat_l2_id, category_id "
                    "FROM scene_market WHERE name=%s AND source=%s LIMIT 1", (name, source))
        row = cur.fetchone()
        if row:
            sid, old_hash, old_tags = row[0], (row[1] or ""), (row[2] or "")
            old_l1, old_l2 = (row[3] if len(row) > 3 else 0), (row[4] if len(row) > 4 else 0)
            old_cat = row[5] if len(row) > 5 else 0
            if payload.get("content_hash") and payload.get("content_hash") == old_hash:
                
                backfill = _scene_category_backfill_cols(payload, old_cat, old_l1, old_l2)
                if not backfill:
                    return {"action": "skipped", "id": sid, "changed": 0}
                sets = ", ".join(f"{col}=%s" for col in backfill)
                cur.execute(f"UPDATE scene_market SET {sets}, updated_at=NOW() WHERE id=%s",
                            tuple(payload[col] for col in backfill) + (sid,))
                return {"action": "backfilled", "id": sid, "changed": int(cur.rowcount or 0),
                        "backfilled": backfill}
            if not cols:
                return {"action": "skipped", "id": sid, "changed": 0}
            if "tags" in payload:
                
                from src.kernel.tags import encode_tags, merge_tags  
                payload["tags"] = encode_tags(merge_tags(old_tags, payload["tags"]))
            if "cat_l1_id" in payload:
                
                from src.kernel.category import sync_category_target  
                payload["cat_l1_id"], payload["cat_l2_id"] = sync_category_target(
                    payload.get("cat_l1_id"), payload.get("cat_l2_id"), old_l1, old_l2)
                if "cat_l2_id" not in cols:
                    cols.append("cat_l2_id")
            sets = ", ".join(f"{c}=%s" for c in cols)
            cur.execute(f"UPDATE scene_market SET {sets}, updated_at=NOW() WHERE id=%s",
                        tuple(payload[c] for c in cols) + (sid,))
            return {"action": "updated", "id": sid, "changed": int(cur.rowcount or 0)}
        
        insert_cols = ["name", "source", "scope"] + cols + ["repo_key", "source_user_id"]
        values = [name, source, scope] + [payload[c] for c in cols] + [repo_key or None, source_user_id or None]
        ph = ", ".join(["%s"] * len(insert_cols))
        cur.execute(f"INSERT INTO scene_market ({', '.join(insert_cols)}) VALUES ({ph})", tuple(values))
        return {"action": "inserted", "id": int(cur.lastrowid or 0), "changed": 1}


def set_scene_icon(name: str, obs_icon_key: str, source: str = "official") -> int:
    with db_registry.cursor("mgmt") as cur:
        cur.execute("UPDATE scene_market SET obs_icon_key=%s, updated_at=NOW() "
                    "WHERE name=%s AND source=%s", (obs_icon_key, name, source))
        return int(cur.rowcount or 0)


def get_official_scene_id(scene_name: str) -> Any:
    row = fetch_one("scene_market", ["id"], "name=%s AND source='official'", (scene_name,))
    return row[0] if row else None


def category_dict_rows(scope: str = "") -> list[dict[str, Any]]:
    scope = (scope or "").strip().lower()
    sql = ("SELECT id, parent_id, level, name, slug, applies_to FROM grape_t_category_dict "
           "WHERE is_active=1")
    params: list[Any] = []
    if scope in ("scene", "skill"):
        sql += " AND applies_to IN ('both', ?)"
        params.append(scope)
    sql += " ORDER BY level, parent_id, id"
    with _any_cursor() as c:
        c.execute(sql, tuple(params))
        return [{"id": int(r[0]), "parent_id": int(r[1] or 0), "level": int(r[2] or 1),
                 "name": r[3], "slug": r[4] or "", "applies_to": r[5] or "both"}
                for r in (c.fetchall() or [])]


def category_dict_active_map(scope: str = "") -> dict[str, dict[str, Any]]:
    return {r["slug"]: {"id": r["id"], "level": r["level"], "parent_id": r["parent_id"]}
            for r in category_dict_rows(scope) if r.get("slug")}


def count_rows(table: str, where: str = "", params: tuple = ()) -> int:
    if table not in _TABLES:
        raise ValueError(f"table '{table}' 未在 mgmt lib 允许列表内")
    sql = f"SELECT COUNT(*) FROM {table}" + (f" WHERE {where}" if where else "")
    with db_registry.cursor("mgmt") as c:
        c.execute(sql, params)
        row = c.fetchone()
        return int(row[0]) if row else 0


def count_official_scenes(featured_only: bool = False) -> int:
    where = "source='official' AND is_active=1"
    if featured_only:
        where += " AND is_featured=1"
    return count_rows("scene_market", where)


def list_enabled_autopilot_tasks() -> list[tuple]:
    return fetch_rows(
        "autopilot_tasks",
        ["id", "name", "repo_key", "agent_type", "instruction", "skill_name",
         "cron", "max_retry", "created_by", "engine_runtime_ids", "custom_fields", "work_branch"],
        "enabled=1", (),
    )


def get_account_id_by_username(username: str) -> str | None:
    if not username:
        return None
    row = fetch_one("grape_accounts", ["id"], "username_lower=LOWER(%s)", (username,))
    if row is None:
        row = fetch_one("grape_accounts", ["id"], "LOWER(username)=LOWER(%s)", (username,))
    return str(row[0]) if row and row[0] not in (None, "") else None


def account_auth_row(username: str, conn: Any = None) -> tuple | None:
    if not username:
        return None
    sql = ("SELECT id, nickname FROM grape_accounts "
           "WHERE LOWER(username)=LOWER(?) AND status=1 LIMIT 1")
    if conn is not None:
        return conn.execute(sql, (username,)).fetchone()
    with db_registry.cursor("mgmt") as c:
        c.execute(sql.replace("?", "%s"), (username,))
        return c.fetchone()


def get_account_username_by_id(account_id: str) -> str:
    if not account_id:
        return ""
    row = fetch_one("grape_accounts", ["username"], "id=%s", (str(account_id),))
    return (row[0] or "") if row else ""


def find_repo_key_in(candidates: list[str]) -> str | None:
    cands = [c for c in (candidates or []) if c]
    if not cands:
        return None
    ph = ", ".join(["%s"] * len(cands))
    rows = fetch_rows("managed_repos", ["repo_key"], f"repo_key IN ({ph})", tuple(cands), "", 1)
    return rows[0][0] if rows else None


def get_user_id_by_mapping_column(column: str, value: str) -> str | None:
    row = fetch_one(
        "unified_user_mapping", ["user_id"],
        f"{column}=%s AND {column}<>'' AND user_id<>'' AND user_id<>'0'",
        (value,),
    )
    return str(row[0]) if row and row[0] else None





_REPO_PUBLIC_COLS = ("repo_key", "repo_owner", "repo_name", "full_name", "webhook_id",
                     "dev_scene", "host_status", "bot_username", "org_id", "deploy_url",
                     "bot_token_status", "host_vcs_username", "created_at", "is_admin")


def repo_bundle(repo_key: str) -> dict[str, Any]:
    row = fetch_one("managed_repos", list(_REPO_PUBLIC_COLS), "repo_key=%s", (repo_key,))
    if not row:
        return {}
    out: dict[str, Any] = dict(zip(_REPO_PUBLIC_COLS, row))
    secret_cols = ("gitcode_webhook_token", "webhook_secret", "bot_gitcode_token",
                   "bot_github_token", "github_webhook_token")
    flags = fetch_one("managed_repos", list(secret_cols), "repo_key=%s", (repo_key,))
    if flags:
        out["credentials"] = {c: bool(flags[i]) for i, c in enumerate(secret_cols)}
        out["credentials"] = {k.replace("_token", "").replace("has_", ""): v
                              for k, v in out["credentials"].items()}
    else:
        out["credentials"] = {}
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT scene_id, name, is_active FROM devops_pipeline_scene "
                  "WHERE repo_key=%s AND is_active=1 ORDER BY name", (repo_key,))
        out["scenes"] = [{"scene_id": r[0], "name": r[1] or r[0], "is_active": r[2]}
                         for r in c.fetchall()]
    return out


_ACCOUNT_PUBLIC_COLS = ("id", "username", "nickname", "status")


def get_account_public(account_id: str) -> dict[str, Any] | None:
    row = fetch_one("grape_accounts", list(_ACCOUNT_PUBLIC_COLS), "id=%s", (account_id,))
    if not row:
        return None
    out = {"id": row[0], "username": row[1], "display_name": row[2] or row[1],
           "status": row[3], "org_id": None}
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT org_id FROM org_member WHERE user_id=%s ORDER BY org_id LIMIT 1",
                  (account_id,))
        org = c.fetchone()
        out["org_id"] = org[0] if org else None
    return out


_KNOWLEDGE_PUBLIC_COLS = ("id", "name", "description", "scope", "repo_key", "agent_type",
                          "issue_num", "status", "updated_at", "content_hash", "obs_key",
                          "file_path")


def get_knowledge_entry(knowledge_id: int) -> dict[str, Any] | None:
    row = fetch_one("agent_shared_knowledge", list(_KNOWLEDGE_PUBLIC_COLS),
                    "id=%s", (int(knowledge_id),))
    if not row:
        return None
    out: dict[str, Any] = dict(zip(_KNOWLEDGE_PUBLIC_COLS, row))
    out["display_name"] = out.get("name") or ""
    out["has_content"] = bool(out.pop("obs_key", "") or out.get("file_path"))
    return out



_MAPPING_COLUMNS = {
    "feishu": "feishu_open_id",
    "gitcode": "gitcode_user",
    "github": "github_login",
    "dingtalk": "dingtalk_user_id",
}


def user_mapping_batch(keys: list[dict[str, Any]], limit: int = 200) -> list[dict[str, Any]]:
    keys = list(keys or [])[: max(1, min(int(limit), 200))]
    out: list[dict[str, Any]] = []
    by_platform: dict[str, list[str]] = {}
    for k in keys:
        platform = str((k or {}).get("platform") or "").strip().lower()
        external = str((k or {}).get("external_id") or "").strip()
        by_platform.setdefault(platform, []).append(external)
    found: dict[tuple[str, str], str] = {}
    for platform, values in by_platform.items():
        column = _MAPPING_COLUMNS.get(platform)
        if not column:
            continue
        values = [v for v in dict.fromkeys(values) if v]
        if not values:
            continue
        marks = ",".join(["%s"] * len(values))
        sql = (f"SELECT {column}, user_id FROM unified_user_mapping "
               f"WHERE {column} IN ({marks}) AND user_id IS NOT NULL AND user_id NOT IN ('', '0')")
        with db_registry.cursor("mgmt") as c:
            c.execute(sql, tuple(values))
            for ext, uid in c.fetchall():
                found.setdefault((platform, ext), uid)
    for k in keys:
        platform = str((k or {}).get("platform") or "").strip().lower()
        external = str((k or {}).get("external_id") or "").strip()
        uid = found.get((platform, external))
        out.append({"platform": platform, "external_id": external,
                    "user_id": uid, "matched": bool(uid)})
    return out


def health() -> dict[str, Any]:
    try:
        with db_registry.cursor("mgmt") as c:
            c.execute("SELECT COUNT(*) FROM managed_repos")
            n = c.fetchone()[0]
        return {"ok": True, "managed_repos": n, "dsn_configured": bool(db_registry.dsn_of("mgmt"))}
    except Exception as exc:  
        return {"ok": False, "error": str(exc)[:160], "dsn_configured": bool(db_registry.dsn_of("mgmt"))}


def issue_git_credential(*args, **kwargs):
    """Cross-domain public entrypoint for runtime domains issuing git credentials."""
    from src.domains.mgmt.git_credential_grant import issue_git_credential as _impl
    return _impl(*args, **kwargs)


__all__ = ['get_node_by_tag', 'installation_active_row', 'installation_config_by_app', 'installation_activate', 'installation_revoke', 'installation_active_configs', 'installation_set_config', 'installation_active_installs', "unified_user_mapping_ddl", "available", "fetch_rows", "fetch_one", "get_repo_field", "get_repo_org_id",
           "list_user_ids_by_open_id", "get_feishu_open_id", "list_all_user_ids",
           "find_repo_key_in", "get_user_id_by_mapping_column",
           "get_account_id_by_username", "get_account_username_by_id",
           "nicknames_by_usernames",
           
           "mapping_user_id_preferring_account", "platform_login_by_user_id_any",
           "repo_key_exists_any", "repo_keys_existing_any",
           
           "resolve_feishu_open_id", "list_user_mappings", "list_feishu_name_open_id_pairs",
           "bind_feishu_mapping_row", "sync_user_mapping", "ensure_user_mapping_schema",
           
           "write_back_feishu_identity", "feishu_open_id_by_user",
           "user_mapping_row_by_open_id", "feishu_open_id_by_platform_column",
           "clear_feishu_by_app", "clear_feishu_by_user", "set_gitcode_nickname_any",
           "upsert_scene_content", "set_scene_icon", "set_scene_deploy_url", "set_scene_nodes", "mark_default_featured", "list_baseline_knowledge_files", "list_knowledge_obs_keys",
           "category_dict_rows", "category_dict_active_map",
           "get_official_scene_id", "count_rows", "count_official_scenes", "list_enabled_autopilot_tasks", "get_autopilot_task_brief",
           
           "repo_bundle", "get_account_public", "get_knowledge_entry", "user_mapping_batch",
           
           "acquire_channel_lease", "renew_channel_lease", "release_channel_lease",
           
           "lease_owner_by_key", "lease_owned_installations_by_owner", "live_channel_lease_owners",
           "release_all_leases", "claim_inbound_dedup", "upsert_channel_installation",
           "upsert_chat_session_binding", "upsert_sender_identity",
           "add_event_action_filter", "update_event_action_filter",
           "delete_event_action_filter",
           
           "add_user_feedback", "save_inbound_message", "upsert_outbound_card",
           
           "read_one_any", "read_all_any", "exec_any",

           "audit_recent_rows", "issue_git_credential",
           "mapping_user_id_by_column", "account_id_by_platform_login",
           "repo_user_id_by_platform_login", "first_join_user_id_by_repo",
           "user_repo_keys_by_username",
           "list_active_scene_nodes", "list_active_scene_bindings",
           "list_enabled_autopilot_engine_ids", "list_autopilot_engine_ids_nonempty",
           "set_autopilot_engine_ids_any",
           
           "knowledge_obs_keys_scoped", "knowledge_ids_scoped",
           "delete_event_knowledge_any", "account_username_by_id_any",
           
           "user_account_username_by_id_any",
           
           "installation_other_refs_any", "installation_holders_any",
           "installation_user_channel_rows_any", "clear_user_mapping_feishu_any",
           "installation_repo_app_ids_any", "installation_repo_keys_by_app_any",
           
           "installation_user_active_rows_any", "installation_p2p_chat_ids_any",
           
           "installation_id_by_user_app_any", "sender_identities_by_installation",
           
           "outbound_card_put_any", "outbound_card_chat_row_any",
           "delete_feishu_onboard_task_any",
           
           "sender_identity_user_by_app_any", "installation_owner_by_app_any",
           
           "installation_provider_rows_any",
           
           "scene_nodes_write_by_id", "scene_nodes_row_by_id_any",
           "autopilot_task_brief_any", "scene_names_by_repo_any",
           "autopilot_task_custom_fields_any",
           
           "account_name_rows_by_ids", "scene_display_name_rows",
           
           "autopilot_subscribers_any", "list_enabled_autopilot_tasks_any",
           "autopilot_task_row_any", "autopilot_task_last_run_any",
           "set_autopilot_run_info_any", "set_autopilot_dispatch_state_any",
           
           "AUTOPILOT_STATE_OK", "AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION",
           "AUTOPILOT_STATE_BLOCKED_PAYLOAD", "AUTOPILOT_STATE_BLOCKED_PAYLOAD_REPEAT",
           "AUTOPILOT_EMPTY_INSTRUCTION_REASON", "reason_for_state", "dispatch_reason",
           
           "feedback_external_sync_page", "feedback_mark_status_if_live",
           "feedback_internal_sync_page", "feedback_apply_statuses",
           
           "feedback_pending_conversions", "feedback_mark_converted",
           "feedback_claim_row", "feedback_release_claim", "feedback_list_claims",
           "feedback_mark_converted_from_claim", "feedback_bump_convert_fail",
           
           "feedback_purge_voice_rows",
           "feedback_is_voice", "FEEDBACK_APP_IDS", "FEEDBACK_VOICE_ORIGINS", "feedback_routes_to_official",

           "count_active_scenes_any",
           
           "login_whitelist_count", "login_whitelist_row_match",
           "login_whitelist_legacy_column", "login_whitelist_legacy_column_match",
           
           "upsert_baseline_knowledge_any", "ensure_baseline_knowledge_ref_any",
           
           "baseline_knowledge_files_any",
           "account_id_by_username_valid_any", "account_id_by_username_ci_any",
           "account_id_by_username_first_any",
           "sandbox_provider_worker_credential_ids", "runtime_credential_external_references",
           "oauth_token_status_any", "token_expires_at_any", "stored_access_token_any",
           "mark_external_identity_expired_any",
           
           "get_credential_health_any", "set_credential_health_any",
           "repo_credential_target_any", "record_repo_credential_failure_any",
           "record_repo_credential_success_any", "push_credential_health_any",
           
           "event_action_filter_enabled_rows",
           
           "feishu_name_by_platform_column", "repo_bot_usernames_any",
           
           "repo_org_id_any",
           "health",
           
           "load_org_snapshot_files", "get_org_dispatch_snapshot",
           "org_dispatch_terminal_statuses", "pipeline_transition", "node_role",
           
           "has_user_repo_row"]



_READ_QUERIES: dict[str, str] = {
    "grape_user_id_by_external_id": (
        "SELECT ei.grape_user_id FROM external_identities ei "
        "WHERE ei.provider=%s AND ei.status=1 AND ei.external_id=%s LIMIT 1"),
    "grape_user_id_by_external_login": (
        "SELECT ei.grape_user_id FROM external_identities ei "
        "WHERE ei.provider=%s AND ei.external_login=%s AND ei.status=1 LIMIT 1"),
    "knowledge_id_baseline": (
        "SELECT id FROM agent_shared_knowledge "
        "WHERE repo_key=%s AND scope='baseline' AND name=%s AND archived=0 LIMIT 1"),
    "managed_repos_3564e6": "SELECT bot_username FROM managed_repos WHERE repo_key=%s AND bot_username!='' LIMIT 1",
    "managed_repos_e9a379": "SELECT org_id FROM managed_repos WHERE repo_key=%s ORDER BY org_id DESC LIMIT 1",
    "managed_repos_6f73d4": "SELECT repo_key FROM managed_repos WHERE repo_key=%s LIMIT 1",
    "managed_repos_b939bc": "SELECT repo_owner, repo_name FROM managed_repos WHERE repo_key=%s",
    "devops_pipeline_scene_9bcf48": "SELECT id, repo_key, scene_id, nodes_json FROM devops_pipeline_scene WHERE is_active=1",
    "devops_pipeline_scene_b5f6ee": "SELECT scene_id, name FROM devops_pipeline_scene WHERE repo_key=%s AND is_active=1 ORDER BY name",
    "devops_pipeline_scene_ab0110": "SELECT linked_repos, advanced_options FROM devops_pipeline_scene WHERE scene_id=%s AND repo_key=%s AND is_active=1 LIMIT 1",
    "devops_pipeline_scene_b1eaa2": "SELECT scene_id, nodes_json FROM devops_pipeline_scene WHERE repo_key=%s AND scene_id=%s AND is_active=1",
    "devops_pipeline_scene_7a48a2": "SELECT scene_id, nodes_json, advanced_options FROM devops_pipeline_scene WHERE repo_key=%s AND pr_subscription_enabled=1 AND is_active=1",
    "devops_pipeline_scene_8b6d22": "SELECT nodes_json FROM devops_pipeline_scene WHERE repo_key=%s AND scene_id=%s",
    "devops_pipeline_scene_8c7c25": "SELECT scene_id FROM devops_pipeline_scene WHERE scene_id=%s AND repo_key=%s AND is_active=1 LIMIT 1",
    "grape_accounts_3dd020": "SELECT ga.id FROM grape_accounts ga WHERE ga.id IS NOT NULL AND ga.id NOT IN ('', '0') AND ga.status=1 AND EXISTS (SELECT 1 FROM external_identities ei WHERE ei.grape_user_id=ga.id AND ei.provider=%s AND ei.status=1 AND LOWER(ei.external_login)=LOWER(%s) AND ei.external_login!='') LIMIT 1",
    "grape_accounts_d0ac07": "SELECT id FROM grape_accounts WHERE LOWER(username)=LOWER(%s)",
    "grape_accounts_0b3fdc": "SELECT id FROM grape_accounts WHERE username=%s AND id IS NOT NULL AND id NOT IN ('', '0') LIMIT 1",
    "grape_accounts_e047af": "SELECT id FROM grape_accounts WHERE LOWER(username)=LOWER(%s) LIMIT 1",
    
    
    "scene_market_c969bb": "SELECT id, name FROM scene_market WHERE source='official'",
    "scene_market_0d2dd0": "SELECT id FROM scene_market WHERE name=%s AND source='official' LIMIT 1",
    
    "um_feishu_open_ids_all": (
        "SELECT DISTINCT user_id FROM unified_user_mapping WHERE feishu_open_id!='' "
        "AND user_id IS NOT NULL AND user_id NOT IN ('', '0')"),
    "um_feishu_open_id_by_user": (
        "SELECT feishu_open_id FROM unified_user_mapping WHERE user_id=%s AND feishu_open_id!='' LIMIT 1"),
    "um_row_by_feishu_open_id": (
        "SELECT user_id, gitcode_user, feishu_name, gitcode_nickname "
        "FROM unified_user_mapping WHERE feishu_open_id=%s LIMIT 1"),
    
    "user_ids_by_repo": "SELECT DISTINCT user_id FROM user_repos WHERE repo_key=%s",
    "first_join_user_by_repo": (
        "SELECT user_id FROM user_repos WHERE (repo_key=%s OR repo_key=%s) AND is_join=1 "
        "ORDER BY user_id LIMIT 1"),
    
    "autopilot_tasks_enabled_brief": (
        "SELECT id, name, engine_runtime_ids FROM autopilot_tasks WHERE enabled=1"),
    
    
    "scene_market_official_by_name": (
        "SELECT id, version, content_hash, is_active FROM scene_market "
        "WHERE name=%s AND source='official' LIMIT 1"),
    "scene_market_featured_count": (
        "SELECT COUNT(*) FROM scene_market WHERE source='official' AND is_featured=1 AND is_active=1"),
    "knowledge_ids_scoped": (
        "SELECT id FROM agent_shared_knowledge "
        "WHERE repo_key=%s AND scope=%s AND agent_type=%s AND issue_num=%s"),
}


def read_one(query: str, params: tuple = ()) -> Any | None:
    sql = _READ_QUERIES.get(query)
    if sql is None:
        raise KeyError(f"unknown mgmt read query: {query}")
    with db_registry.cursor("mgmt") as c:
        c.execute(sql, params)
        return c.fetchone()


def read_all(query: str, params: tuple = ()) -> list[Any]:
    sql = _READ_QUERIES.get(query)
    if sql is None:
        raise KeyError(f"unknown mgmt read query: {query}")
    with db_registry.cursor("mgmt") as c:
        c.execute(sql, params)
        return list(c.fetchall() or [])







def release_all_leases(pairs: list[tuple[str, str]]) -> int:
    released = 0
    for lease_key, token in pairs or []:
        if release_channel_lease(lease_key, token):
            released += 1
    return released


def claim_inbound_dedup(installation_id: str, message_id: str, state: str = "claimed",
                        claim_token: str = "") -> bool:
    with db_registry.cursor("mgmt") as c:
        c.execute("INSERT IGNORE INTO grape_t_channel_inbound_dedup "
                  "(installation_id, message_id, state, claim_token, created_at) "
                  "VALUES (%s, %s, %s, %s, NOW())",
                  (installation_id, message_id, state, claim_token))
        return int(c.rowcount or 0) > 0


def upsert_channel_installation(installation_id: str, channel_type: str, scope: str,
                                owner_user_id: str = "", repo_key: str = "",
                                config: str = "", status: str = "active",
                                legacy_app_id: str = "") -> dict[str, Any]:
    with db_registry.cursor("mgmt") as c:
        c.execute("UPDATE grape_t_channel_installation SET channel_type=%s, scope=%s, "
                  "owner_user_id=%s, repo_key=%s, config=%s, status=%s, legacy_app_id=%s, "
                  "updated_at=NOW() WHERE id=%s",
                  (channel_type, scope, owner_user_id, repo_key, config, status,
                   legacy_app_id, installation_id))
        if int(c.rowcount or 0) > 0:
            return {"action": "updated", "id": installation_id}
        if legacy_app_id:
            c.execute("UPDATE grape_t_channel_installation SET channel_type=%s, scope=%s, "
                      "owner_user_id=%s, repo_key=%s, config=%s, status=%s, updated_at=NOW() "
                      "WHERE legacy_app_id=%s AND scope=%s",
                      (channel_type, scope, owner_user_id, repo_key, config, status,
                       legacy_app_id, scope))
            if int(c.rowcount or 0) > 0:
                return {"action": "updated_by_legacy_app", "id": installation_id}
        try:
            c.execute("INSERT INTO grape_t_channel_installation "
                      "(id, channel_type, scope, owner_user_id, repo_key, config, status, "
                      "legacy_app_id, created_at, updated_at) "
                      "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())",
                      (installation_id, channel_type, scope, owner_user_id, repo_key, config,
                       status, legacy_app_id))
            return {"action": "inserted", "id": installation_id}
        except Exception as exc:  
            log.info(f"installation upsert raced ({installation_id}): {exc}")
            c.execute("UPDATE grape_t_channel_installation SET channel_type=%s, scope=%s, "
                      "owner_user_id=%s, repo_key=%s, config=%s, status=%s, updated_at=NOW() "
                      "WHERE id=%s",
                      (channel_type, scope, owner_user_id, repo_key, config, status,
                       installation_id))
            return {"action": "updated_after_conflict", "id": installation_id}


def upsert_chat_session_binding(installation_id: str, channel_chat_id: str,
                                channel_type: str = "", chat_type: str = "", scope: str = "",
                                repo_key: str = "", agent_type: str = "",
                                runtime_session_id: str = "", config: str = "") -> dict[str, Any]:
    with db_registry.cursor("mgmt") as c:
        c.execute("UPDATE grape_t_channel_chat_session_binding SET channel_type=%s, scope=%s, "
                  "repo_key=%s, agent_type=%s, runtime_session_id=%s, config=%s, "
                  "last_active_at=NOW(), updated_at=NOW() "
                  "WHERE installation_id=%s AND channel_chat_id=%s AND chat_type=%s",
                  (channel_type, scope, repo_key, agent_type, runtime_session_id, config,
                   installation_id, channel_chat_id, chat_type))
        if int(c.rowcount or 0) > 0:
            return {"action": "updated"}
        c.execute("INSERT INTO grape_t_channel_chat_session_binding "
                  "(installation_id, channel_type, channel_chat_id, chat_type, scope, repo_key, "
                  "agent_type, runtime_session_id, config, last_active_at, created_at, updated_at) "
                  "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW(), NOW())",
                  (installation_id, channel_type, channel_chat_id, chat_type, scope, repo_key,
                   agent_type, runtime_session_id, config))
        return {"action": "inserted"}


def upsert_sender_identity(installation_id: str, platform_user_id: str,
                           user_id: str, platform_stable_user_id: str = "") -> dict[str, Any]:
    with db_registry.cursor("mgmt") as c:
        c.execute("UPDATE grape_t_channel_sender_identity SET user_id=%s, "
                  "platform_stable_user_id=%s "
                  "WHERE installation_id=%s AND platform_user_id=%s",
                  (user_id, platform_stable_user_id, installation_id, platform_user_id))
        if int(c.rowcount or 0) > 0:
            return {"action": "updated"}
        c.execute("INSERT INTO grape_t_channel_sender_identity "
                  "(installation_id, platform_user_id, platform_stable_user_id, user_id) "
                  "VALUES (%s, %s, %s, %s)",
                  (installation_id, platform_user_id, platform_stable_user_id, user_id))
        return {"action": "inserted"}




_EVENT_FILTER_WRITABLE = ("event_type", "action", "allow", "actor", "require_changes",
                          "block_changes", "handle_side_effect", "priority", "enabled",
                          "vcs_source")


def add_event_action_filter(fields: dict[str, Any], created_at: str) -> int:
    cols = [c for c in _EVENT_FILTER_WRITABLE if c in fields]
    cols += ["created_at", "updated_at"]
    vals = [fields[c] for c in cols[:-2]] + [created_at, created_at]
    with db_registry.cursor("mgmt") as c:
        c.execute(f"INSERT INTO event_action_filter ({', '.join(cols)}) "
                  f"VALUES ({', '.join(['%s'] * len(cols))})", tuple(vals))
        return int(getattr(c, "lastrowid", 0) or 0)


def update_event_action_filter(rule_id: int, fields: dict[str, Any], updated_at: str) -> int:
    unknown = [k for k in fields if k not in _EVENT_FILTER_WRITABLE]
    if unknown:
        raise ValueError(f"column(s) {unknown} not writable through mgmt lib")
    cols = [k for k in fields if k in _EVENT_FILTER_WRITABLE]
    if not cols:
        return 0
    sets = ", ".join(f"{c}=%s" for c in cols) + ", updated_at=%s"
    with db_registry.cursor("mgmt") as c:
        c.execute(f"UPDATE event_action_filter SET {sets} WHERE id=%s",
                  tuple(fields[c] for c in cols) + (updated_at, int(rule_id)))
        return int(c.rowcount or 0)


def delete_event_action_filter(rule_id: int) -> int:
    with db_registry.cursor("mgmt") as c:
        c.execute("DELETE FROM event_action_filter WHERE id=%s", (int(rule_id),))
        return int(c.rowcount or 0)




def add_user_feedback(fields: dict[str, Any], created_at: str) -> int:
    cols = [c for c in ("user_id", "username", "category", "title", "description", "page_url",
                        "repo_key", "user_agent", "attachment_url", "attachment_name",
                        "event_seq", "task_id", "issue_id", "issue_number", "agent_type",
                        "engine_info", "fail_summary", "source", "skill_id", "skill_name",
                        "skill_scope", "issue_url", "feedback_kind", "app_id", "origin")
            if c in fields]
    cols += ["created_at", "updated_at"]
    vals = [fields[c] for c in cols[:-2]] + [created_at, created_at]
    with db_registry.cursor("mgmt") as c:
        c.execute(f"INSERT INTO user_feedback ({', '.join(cols)}) "
                  f"VALUES ({', '.join(['%s'] * len(cols))})", tuple(vals))
        return int(getattr(c, "lastrowid", 0) or 0)


def save_inbound_message(installation_id: str, message_id: str, chat_id: str = "",
                         sender_id: str = "", text: str = "", created_at: str = "") -> bool:
    with db_registry.cursor("mgmt") as c:
        c.execute("INSERT IGNORE INTO grape_t_channel_inbound_message "
                  "(installation_id, message_id, chat_id, sender_id, text, created_at) "
                  "VALUES (%s, %s, %s, %s, %s, COALESCE(NULLIF(%s, ''), NOW()))",
                  (installation_id, message_id, chat_id, sender_id, text, created_at or ""))
        return int(c.rowcount or 0) > 0


def upsert_outbound_card(out_track_id: str, installation_id: str = "", channel_type: str = "",
                         channel_chat_id: str = "", chat_type: str = "", payload: str = "",
                         status: str = "pending", last_error: str = "") -> int:
    with db_registry.cursor("mgmt") as c:
        c.execute("INSERT INTO grape_t_channel_outbound_card "
                  "(out_track_id, installation_id, channel_type, channel_chat_id, chat_type, "
                  "payload, status, last_error, created_at, updated_at) "
                  "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW()) "
                  "ON DUPLICATE KEY UPDATE status=VALUES(status), last_error=VALUES(last_error), "
                  "payload=IF(VALUES(payload)='', payload, VALUES(payload)), updated_at=NOW()",
                  (out_track_id, installation_id, channel_type, channel_chat_id, chat_type,
                   payload, status, last_error))
        return int(c.rowcount or 0)









_UM_NATIVE_SUBS = (("INSERT OR IGNORE", "INSERT IGNORE"),
                   ("datetime('now')", "CAST(NOW() AS CHAR)"))


def _um_sql(sql: str, native: bool) -> str:
    if not native:
        return sql
    for src, dst in _UM_NATIVE_SUBS:
        sql = sql.replace(src, dst)
    return sql.replace("?", "%s")


@contextmanager
def _um_cursor(conn: Any = None):
    if conn is None:
        with db_registry.cursor("mgmt") as c:
            yield c, True
    else:
        yield conn.cursor(), False


def _um_one(c, native: bool, sql: str, params: tuple = ()):
    c.execute(_um_sql(sql, native), params)
    return c.fetchone()


def resolve_feishu_open_id(login: str, app_id: str = "", conn: Any = None) -> str | None:
    if not login:
        return None
    with _um_cursor(conn) as (c, native):
        if app_id:
            row = _um_one(c, native,
                          "SELECT feishu_open_id FROM unified_user_mapping "
                          "WHERE gitcode_user=? AND app_id=?", (login, app_id))
            if not row or not row[0]:
                row = _um_one(c, native,
                              "SELECT feishu_open_id FROM unified_user_mapping "
                              "WHERE github_login=? AND app_id=?", (login, app_id))
        else:
            row = _um_one(c, native,
                          "SELECT feishu_open_id FROM unified_user_mapping "
                          "WHERE gitcode_user=?", (login,))
            if not row or not row[0]:
                row = _um_one(c, native,
                              "SELECT feishu_open_id FROM unified_user_mapping "
                              "WHERE github_login=?", (login,))
        if row and row[0]:
            return row[0]
        try:
            ga = _um_one(c, native,
                         "SELECT id FROM grape_accounts WHERE LOWER(username)=LOWER(?) "
                         "AND status=1 LIMIT 1", (login,))
            if ga:
                if app_id:
                    row = _um_one(c, native,
                                  "SELECT feishu_open_id FROM unified_user_mapping "
                                  "WHERE user_id=? AND app_id=?", (ga[0], app_id))
                else:
                    row = _um_one(c, native,
                                  "SELECT feishu_open_id FROM unified_user_mapping "
                                  "WHERE user_id=?", (ga[0],))
                return row[0] if row else None
        except Exception as exc:  
            log.debug(f"resolve_feishu_open_id: grape_accounts fallback skipped: {exc}")
        return None


def list_user_mappings(conn: Any = None) -> list[tuple]:
    with _um_cursor(conn) as (c, native):
        c.execute(_um_sql(
            "SELECT gitcode_user, github_login, feishu_open_id, feishu_name, gitcode_nickname "
            "FROM unified_user_mapping WHERE gitcode_user!='' OR github_login!=''", native))
        return [tuple(r) for r in (c.fetchall() or [])]


def list_feishu_name_open_id_pairs(conn: Any = None) -> list[tuple]:
    with _um_cursor(conn) as (c, native):
        c.execute(_um_sql(
            "SELECT feishu_name, feishu_open_id FROM unified_user_mapping "
            "WHERE feishu_name!=''", native))
        return [tuple(r) for r in (c.fetchall() or [])]


def bind_feishu_mapping_row(user_id: Any, open_id: str, feishu_name: str, app_id: str,
                            updated_at: str, conn: Any = None) -> dict[str, Any]:
    with _um_cursor(conn) as (c, native):
        c.execute(_um_sql("INSERT OR IGNORE INTO unified_user_mapping (user_id) VALUES (?)", native),
                  (user_id,))
        created = int(c.rowcount or 0)
        c.execute(_um_sql(
            "UPDATE unified_user_mapping SET feishu_open_id=?, feishu_name=?, app_id=?, "
            "updated_at=? WHERE user_id=?", native),
            (open_id, feishu_name, app_id, updated_at, user_id))
        return {"created": created, "changed": int(c.rowcount or 0)}


def sync_user_mapping(gitcode_user: str, open_id: str = "", feishu_name: str = "",
                      gitcode_nickname: str = "", app_id: str = "", user_id: Any = 0,
                      updated_at: str = "", conn: Any = None) -> dict[str, Any]:
    with _um_cursor(conn) as (c, native):
        stored = _um_one(c, native,
                         "SELECT user_id, feishu_open_id, feishu_name, app_id "
                         "FROM unified_user_mapping WHERE gitcode_user=?", (gitcode_user,))
        stored_open = (stored[1] or "") if stored else ""
        stored_name = (stored[2] or "") if stored else ""
        stored_app = (stored[3] or "") if stored else ""
        app_changed = bool(app_id) and app_id != stored_app
        if open_id:
            final_app = app_id or stored_app
        elif app_changed:
            open_id = ""
            feishu_name = ""
            final_app = app_id
        else:
            open_id = stored_open
            if not feishu_name:
                feishu_name = stored_name
            final_app = stored_app
        created = 0
        if user_id:
            c.execute(_um_sql(
                "INSERT OR IGNORE INTO unified_user_mapping (user_id, updated_at) "
                "VALUES (?, datetime('now'))", native), (user_id,))
            created = int(c.rowcount or 0)
            c.execute(_um_sql(
                "UPDATE unified_user_mapping SET gitcode_user=CASE WHEN ?='' THEN gitcode_user "
                "ELSE ? END, gitcode_nickname=?, feishu_open_id=?, feishu_name=?, app_id=?, "
                "updated_at=? WHERE user_id=?", native),
                (gitcode_user, gitcode_user, gitcode_nickname, open_id, feishu_name,
                 final_app, updated_at, user_id))
        elif stored:
            c.execute(_um_sql(
                "UPDATE unified_user_mapping SET gitcode_nickname=?, feishu_open_id=?, "
                "feishu_name=?, app_id=?, updated_at=? WHERE user_id=?", native),
                (gitcode_nickname, open_id, feishu_name, final_app, updated_at, stored[0]))
        else:
            
            return {"action": "skipped", "user_id": 0, "created": 0, "changed": 0}
        return {"action": "updated", "user_id": user_id or stored[0], "created": created,
                "changed": int(c.rowcount or 0)}





UNIFIED_USER_MAPPING_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS unified_user_mapping (
    user_id INTEGER PRIMARY KEY,
    gitcode_user TEXT DEFAULT '',
    gitcode_nickname TEXT DEFAULT '',
    feishu_open_id TEXT DEFAULT '',
    feishu_name TEXT DEFAULT '',
    app_id TEXT DEFAULT '',               -- ★ 产生 feishu_open_id 的飞书 App（open_id 为 app 级，见 feishu-app-scoped-openid-fix.md）
    github_login TEXT DEFAULT '',
    dingtalk_user_id TEXT DEFAULT '',
    updated_at TEXT DEFAULT (datetime('now'))
)
"""



def unified_user_mapping_ddl() -> str:
    return UNIFIED_USER_MAPPING_TABLE_SQL

def ensure_user_mapping_schema(conn: Any) -> None:
    if conn is None:
        raise ValueError("ensure_user_mapping_schema 需要调用方连接（本地库引导）")
    
    try:
        _um_cols = [r[1] for r in conn.execute("PRAGMA table_info(unified_user_mapping)").fetchall()]
        if _um_cols and not {"gitcode_nickname", "github_login", "dingtalk_user_id"}.issubset(set(_um_cols)):
            conn.execute("DROP TABLE unified_user_mapping")
            conn.commit()
            log.info("Rebuilt unified_user_mapping (structure mismatch -> dropped & recreated)")
    except Exception as e:  
        log.warning(f"Rebuild unified_user_mapping check failed: {e}")
    
    conn.execute(UNIFIED_USER_MAPPING_TABLE_SQL)
    
    try:
        _um_cols_gid = [r[1] for r in conn.execute("PRAGMA table_info(unified_user_mapping)").fetchall()]
        if "gitcode_id" not in _um_cols_gid:
            conn.execute("ALTER TABLE unified_user_mapping ADD COLUMN gitcode_id TEXT DEFAULT ''")
            conn.commit()
            log.info("Added unified_user_mapping.gitcode_id column")
    except Exception as e:  
        log.warning(f"Add unified_user_mapping.gitcode_id failed: {e}")
    
    
    try:
        try:
            _has_ga = conn.execute("SELECT 1 FROM grape_accounts LIMIT 1").fetchone()
        except Exception:
            _has_ga = None  
        if _has_ga:
            
            conn.execute(
                "INSERT OR IGNORE INTO unified_user_mapping (user_id) "
                "SELECT id FROM grape_accounts WHERE id IS NOT NULL AND id NOT IN ('', '0')")
            
            try:
                conn.execute(
                    "UPDATE unified_user_mapping SET gitcode_user="
                    "(SELECT ei.external_login FROM external_identities ei "
                    "WHERE ei.grape_user_id=unified_user_mapping.user_id "
                    "AND ei.provider='gitcode' AND ei.status=1 AND ei.external_login!='' LIMIT 1) "
                    "WHERE (gitcode_user IS NULL OR gitcode_user='')")
                conn.execute(
                    "UPDATE unified_user_mapping SET github_login="
                    "(SELECT ei.external_login FROM external_identities ei "
                    "WHERE ei.grape_user_id=unified_user_mapping.user_id "
                    "AND ei.provider='github' AND ei.status=1 AND ei.external_login!='' LIMIT 1) "
                    "WHERE (github_login IS NULL OR github_login='')")
            except Exception as exc:  
                log.warning(f"backfill github_login failed: {exc}")
            
            try:
                conn.execute(
                    "UPDATE unified_user_mapping SET gitcode_id = "
                    "(SELECT ei.external_id FROM external_identities ei "
                    "WHERE ei.grape_user_id = unified_user_mapping.user_id AND ei.provider='gitcode') "
                    "WHERE gitcode_id='' AND user_id IN "
                    "(SELECT grape_user_id FROM external_identities WHERE provider='gitcode')")
            except Exception as exc:  
                log.warning(f"backfill gitcode_id failed: {exc}")
            conn.commit()
        else:
            log.info("grape_accounts table not yet created, skipping backfill")
    except Exception as e:  
        log.warning(f"Backfill unified_user_mapping failed: {e}")
    
    try:
        _um_cols2 = [r[1] for r in conn.execute("PRAGMA table_info(unified_user_mapping)").fetchall()]
        if "app_id" not in _um_cols2:
            conn.execute("ALTER TABLE unified_user_mapping ADD COLUMN app_id TEXT DEFAULT ''")
            conn.commit()
            log.info("Added unified_user_mapping.app_id column")
    except Exception as e:  
        log.warning(f"Add unified_user_mapping.app_id failed: {e}")





def installation_active_row(conn, scope: str, key: str, channel_type: str = "") -> tuple | None:
    sql = ("SELECT id, channel_type, scope, owner_user_id, repo_key, config "
           "FROM grape_t_channel_installation WHERE status='active' AND scope=? "
           "AND COALESCE(NULLIF(repo_key,''), owner_user_id)=COALESCE(?,?)")
    params: list = [scope, key, key]
    if channel_type:
        sql += " AND channel_type=?"
        params.append(channel_type)
    return conn.execute(sql + " ORDER BY updated_at DESC LIMIT 1", tuple(params)).fetchone()


def installation_config_by_app(conn, app_id: str, scope: str, key: str) -> str | None:
    row = conn.execute(
        "SELECT config FROM grape_t_channel_installation WHERE legacy_app_id=? AND scope=? "
        "AND COALESCE(NULLIF(repo_key,''), owner_user_id)=COALESCE(?,?)",
        (app_id, scope, key, key)).fetchone()
    return row[0] if row else None


def installation_activate(conn, app_id: str, scope: str, key: str) -> None:
    conn.execute(
        "UPDATE grape_t_channel_installation SET status='active', updated_at=datetime('now') "
        "WHERE legacy_app_id=? AND scope=? "
        "AND COALESCE(NULLIF(repo_key,''), owner_user_id)=COALESCE(?,?)",
        (app_id, scope, key, key))


def installation_revoke(conn, channel_type: str, scope: str, app_id: str, key: str) -> int:
    cur = conn.execute(
        "UPDATE grape_t_channel_installation SET status='revoked', updated_at=datetime('now') "
        "WHERE status<>'revoked' AND channel_type=? AND scope=? AND legacy_app_id=? "
        "AND COALESCE(NULLIF(repo_key,''), owner_user_id)=COALESCE(?,?)",
        (channel_type, scope, app_id, key, key))
    return int(getattr(cur, "rowcount", 0) or 0)









def installation_active_row_any(scope: str, key: str, channel_type: str = "") -> tuple | None:
    with _any_cursor() as c:
        return installation_active_row(c, scope, key, channel_type)


def installation_config_by_app_any(app_id: str, scope: str, key: str) -> str | None:
    with _any_cursor() as c:
        return installation_config_by_app(c, app_id, scope, key)


def installation_upsert_any(channel_type: str, scope: str, owner_user_id: str,
                            repo_key: str, config: dict, app_id: str) -> None:
    from src.kernel.migration_loader import load_migration_module
    _m = load_migration_module("001_channel_tables")
    class _CurAsConn:

        def __init__(self, cur):
            self._cur = cur

        def cursor(self):
            return self._cur

        def execute(self, sql, params=None):
            return self._cur.execute(sql) if params is None else self._cur.execute(
                sql, tuple(params))

    with _any_cursor(write=True) as c:
        _m.upsert_installation(_CurAsConn(c), channel_type, scope, owner_user_id,
                               repo_key, config, app_id)


def installation_activate_any(app_id: str, scope: str, key: str) -> None:
    with _any_cursor(write=True) as c:
        installation_activate(c, app_id, scope, key)


def installation_non_revoked_row_any(scope: str, key: str, channel_type: str = "") -> tuple | None:
    sql = ("SELECT id, channel_type, scope, owner_user_id, repo_key, config "
           "FROM grape_t_channel_installation WHERE status<>'revoked' AND scope=? "
           "AND COALESCE(NULLIF(repo_key,''), owner_user_id)=COALESCE(?,?)")
    params: list = [scope, key, key]
    if channel_type:
        sql += " AND channel_type=?"
        params.append(channel_type)
    with _any_cursor() as c:
        return c.execute(sql + " ORDER BY updated_at DESC LIMIT 1", tuple(params)).fetchone()


def installation_revoke_any(channel_type: str, scope: str, app_id: str, key: str) -> int:
    with _any_cursor(write=True) as c:
        return installation_revoke(c, channel_type, scope, app_id, key)


def installation_active_configs(conn) -> list[tuple]:
    return conn.execute(
        "SELECT id, config FROM grape_t_channel_installation WHERE status='active'").fetchall()


def installation_set_config(conn, cfg_json: str, row_id) -> None:
    conn.execute("UPDATE grape_t_channel_installation SET config=? WHERE id=?", (cfg_json, row_id))


def installation_active_installs(conn) -> list[tuple]:
    return conn.execute(
        "SELECT id, scope, owner_user_id, repo_key, config, status "
        "FROM grape_t_channel_installation WHERE status='active'").fetchall()










@contextmanager
def _any_cursor(write: bool = False):
    if db_registry.uses_own_dsn("mgmt"):
        with db_registry.cursor("mgmt") as c:
            yield c
        return
    from src.kernel.session_manager import db as _pdb, db_lock as _plock

    with _plock:
        c = _pdb.cursor()
        yield c
        if write:
            _pdb.commit()


@contextmanager
def _owner_cursor(cursor: Any = None):
    if cursor is not None and not db_registry.uses_own_dsn("mgmt"):
        yield cursor
        return
    with _any_cursor() as c:
        yield c


@contextmanager
def _owner_write_cursor(cursor: Any = None):
    if cursor is not None and not db_registry.uses_own_dsn("mgmt"):
        yield cursor
        return
    with _any_cursor(write=True) as c:
        yield c


@contextmanager
def _same_domain_write_cursor(cursor: Any = None):
    if cursor is not None and (not db_registry.uses_own_dsn("mgmt")
                               or db_registry.current_domain() == "mgmt"):
        yield cursor
        return
    with _any_cursor(write=True) as c:
        yield c


@contextmanager
def _same_domain_read_cursor(cursor: Any = None):
    if cursor is not None and (not db_registry.uses_own_dsn("mgmt")
                               or db_registry.current_domain() == "mgmt"):
        yield cursor
        return
    with _any_cursor() as c:
        yield c


@contextmanager
def _any_tx():
    if db_registry.uses_own_dsn("mgmt"):
        with db_registry.transaction("mgmt") as c:
            yield c
        return
    from src.kernel.session_manager import db as _pdb, db_lock as _plock

    with _plock:
        c = _pdb.cursor()
        try:
            yield c
            _pdb.commit()
        except Exception:
            try:
                _pdb.rollback()
            except Exception as exc:  
                log.debug(f"mgmt public rollback skipped: {exc}")
            raise











_official_scope_clause = " OR ".join(
    f"LOWER(COALESCE(skill_scope,''))='{_s}'" for _s in _OFFICIAL_FEEDBACK_SCOPES)
_official_kind_list = ",".join(f"'{_k}'" for _k in _OFFICIAL_FEEDBACK_KINDS)

_ANY_QUERIES: dict[str, str] = {
    
    
    
    "repo_platform_cards": (
        "SELECT provider, name, dialect, host, scheme, pr_web_path, api_base, api_auth, webhook_path, event_header, "
        "webhook_verify, webhook_dialect, webhook_secret_mode, webhook_path_b, pr_head_filter, clone_auth, issue_write_form, "
        "branch_create_form, create_repo_options, issue_search, git_tree_family, "
        "pr_comment_endpoint, "
        "pr_labels_via_issues, workflows_write, legacy_token_symbol, pat_create_url, "
        "token_storage_field, webhook_token_field, bot_username, bot_token_status, "
        "bot_checked_at, owner_fallback, download_base, user_images_base, brand_color, ca_bundle, "
        "webhook_action_map, webhook_body_paths, webhook_content_key_paths, "
        "webhook_redact_keys, webhook_object_family_paths, "
        "webhook_sig_header, webhook_sig_prefix, webhook_create_form, "
        "owner_is_namespace, clone_url_template "
        "FROM grape_t_repo_platforms WHERE enabled=1 ORDER BY provider"),
    "repo_platform_cards_all": (
        "SELECT provider, name, dialect, host, scheme, pr_web_path, api_base, api_auth, webhook_path, event_header, "
        "webhook_verify, webhook_dialect, webhook_secret_mode, webhook_path_b, pr_head_filter, clone_auth, issue_write_form, "
        "branch_create_form, create_repo_options, issue_search, git_tree_family, "
        "pr_comment_endpoint, "
        "pr_labels_via_issues, workflows_write, legacy_token_symbol, pat_create_url, "
        "token_storage_field, webhook_token_field, bot_username, bot_token_status, "
        "bot_checked_at, owner_fallback, download_base, user_images_base, brand_color, ca_bundle, "
        "webhook_action_map, webhook_body_paths, webhook_content_key_paths, "
        "webhook_redact_keys, webhook_object_family_paths, "
        "webhook_sig_header, webhook_sig_prefix, webhook_create_form, "
        "owner_is_namespace, clone_url_template "
        "FROM grape_t_repo_platforms ORDER BY provider"),
    "repo_platform_bot_status_set": (
        "UPDATE grape_t_repo_platforms SET bot_token_status=?, bot_checked_at=?, updated_at=? "
        "WHERE provider=?"),
    
    
    
    
    
    "external_user_id_by_external_login": (
        "SELECT ei.grape_user_id FROM external_identities ei "
        "WHERE ei.provider=? AND ei.external_login=? AND ei.status=1 LIMIT 1"),
    
    "um_user_id_by_gitcode_user": (
        "SELECT user_id FROM unified_user_mapping "
        "WHERE gitcode_user=? AND gitcode_user!='' AND user_id!='' AND user_id!='0' LIMIT 1"),
    "um_user_id_by_github_login": (
        "SELECT user_id FROM unified_user_mapping "
        "WHERE github_login=? AND github_login!='' AND user_id!='' AND user_id!='0' LIMIT 1"),
    
    
    "um_account_user_id_by_gitcode_user": (
        "SELECT um.user_id FROM unified_user_mapping um "
        "WHERE um.gitcode_user=? "
        "AND (um.user_id IS NOT NULL AND um.user_id != '' AND um.user_id != '0') "
        "AND EXISTS (SELECT 1 FROM grape_accounts ga WHERE ga.id=um.user_id AND ga.status=1) "
        "ORDER BY um.user_id LIMIT 1"),
    "um_account_user_id_by_github_login": (
        "SELECT um.user_id FROM unified_user_mapping um "
        "WHERE um.github_login=? "
        "AND (um.user_id IS NOT NULL AND um.user_id != '' AND um.user_id != '0') "
        "AND EXISTS (SELECT 1 FROM grape_accounts ga WHERE ga.id=um.user_id AND ga.status=1) "
        "ORDER BY um.user_id LIMIT 1"),
    
    "um_platform_login_by_user": (
        "SELECT COALESCE(NULLIF(gitcode_user,''), NULLIF(github_login,'')) "
        "FROM unified_user_mapping WHERE user_id=? AND user_id!='' AND user_id!='0' LIMIT 1"),
    
    
    
    "um_insert_ignore_user": "INSERT OR IGNORE INTO unified_user_mapping (user_id) VALUES (?)",
    "um_set_feishu_by_user": (
        "UPDATE unified_user_mapping SET feishu_open_id=?, feishu_name=?, app_id=?, "
        "updated_at=datetime('now') WHERE user_id=? "
        "AND (user_id IS NOT NULL AND user_id != '' AND user_id != '0')"),
    "um_feishu_open_id_by_user": (
        "SELECT feishu_open_id FROM unified_user_mapping "
        "WHERE user_id=? AND feishu_open_id!='' LIMIT 1"),
    "um_row_by_feishu_open_id": (
        "SELECT user_id, gitcode_user, feishu_name, gitcode_nickname "
        "FROM unified_user_mapping WHERE feishu_open_id=? LIMIT 1"),
    "um_clear_feishu_by_app": (
        "UPDATE unified_user_mapping SET feishu_open_id='', feishu_name='', app_id='', "
        "updated_at=? WHERE app_id=?"),
    "um_clear_feishu_by_user": (
        "UPDATE unified_user_mapping SET feishu_open_id='', feishu_name='', app_id='', "
        "updated_at=? WHERE user_id=?"),
    "um_set_nickname_by_user": (
        "UPDATE unified_user_mapping SET gitcode_nickname=?, updated_at=datetime('now') "
        "WHERE user_id=?"),
    
    
    
    
    "um_feishu_name_by_gitcode_user": (
        "SELECT feishu_name FROM unified_user_mapping "
        "WHERE gitcode_user=? AND feishu_name!='' LIMIT 1"),
    "um_feishu_name_by_github_login": (
        "SELECT feishu_name FROM unified_user_mapping "
        "WHERE github_login=? AND feishu_name!='' LIMIT 1"),
    "um_feishu_open_id_by_gitcode_user": (
        "SELECT feishu_open_id FROM unified_user_mapping "
        "WHERE gitcode_user=? AND feishu_open_id!='' LIMIT 1"),
    "um_feishu_open_id_by_github_login": (
        "SELECT feishu_open_id FROM unified_user_mapping "
        "WHERE github_login=? AND feishu_open_id!='' LIMIT 1"),
    
    "account_id_by_platform_login": (
        "SELECT ga.id FROM grape_accounts ga "
        "WHERE ga.id IS NOT NULL AND ga.id NOT IN ('', '0') AND ga.status=1 "
        "AND EXISTS (SELECT 1 FROM external_identities ei "
        "WHERE ei.grape_user_id=ga.id AND ei.provider=? AND ei.status=1 "
        "AND LOWER(ei.external_login)=LOWER(?) AND ei.external_login!='') LIMIT 1"),
    
    "repo_user_id_by_platform_login": (
        "SELECT ur.user_id FROM user_repos ur "
        "JOIN grape_accounts ga ON ga.id = ur.user_id "
        "WHERE ga.status=1 "
        "AND EXISTS (SELECT 1 FROM external_identities ei "
        "WHERE ei.grape_user_id=ga.id AND ei.provider=? AND ei.status=1 "
        "AND LOWER(ei.external_login)=LOWER(?) AND ei.external_login!='') "
        "AND (ur.repo_key=? OR ur.repo_key=?) AND ur.is_join=1 LIMIT 1"),
    "first_join_user_id_by_repo": (
        "SELECT user_id FROM user_repos WHERE (repo_key=? OR repo_key=?) AND is_join=1 "
        "ORDER BY user_id LIMIT 1"),
    "user_repo_keys_by_username": (
        "SELECT ur.repo_key FROM user_repos ur JOIN grape_accounts ua ON ua.id = ur.user_id "
        "WHERE LOWER(ua.username)=LOWER(?) AND ur.is_join = 1"),
    
    "vcs_sync_snapshot_row": (
        "SELECT vcs_role, vcs_role_state, vcs_role_at FROM user_repos"
        " WHERE user_id=? AND repo_key=?"),
    "vcs_sync_snapshot_update": (
        "UPDATE user_repos SET vcs_role=?, vcs_role_state=?, vcs_role_at=?"
        " WHERE user_id=? AND repo_key=?"),
    "vcs_sync_backfill_pairs_user": (
        "SELECT DISTINCT repo_key, user_id FROM user_repos"),
    "vcs_sync_backfill_pairs_host": (
        "SELECT repo_key, COALESCE(host_user_id,'') FROM managed_repos"),
    "vcs_sync_repo_member_ids": (
        "SELECT DISTINCT user_id FROM user_repos WHERE LOWER(repo_key)=LOWER(?)"),
    "vcs_sync_repo_host_user": (
        "SELECT DISTINCT COALESCE(host_user_id,'') FROM managed_repos"
        " WHERE LOWER(repo_key)=LOWER(?)"),
    "vcs_sync_user_repo_keys": "SELECT repo_key FROM user_repos WHERE user_id=?",
    "vcs_sync_user_host_repo_keys": (
        "SELECT repo_key FROM managed_repos WHERE host_user_id=?"),
    "vcs_sync_user_repo_states": (
        "SELECT user_id, repo_key, COALESCE(vcs_role_state,'') FROM user_repos"),
    
    "active_scene_nodes": "SELECT id, nodes_json FROM devops_pipeline_scene WHERE is_active=1",
    
    
    
    
    "scene_nodes_write_by_id": (
        "UPDATE devops_pipeline_scene SET nodes_json=?, updated_at=? WHERE id=?"),
    "active_scene_bindings": (
        "SELECT id, repo_key, scene_id, nodes_json FROM devops_pipeline_scene WHERE is_active=1"),
    "enabled_autopilot_engine_ids": (
        "SELECT id, name, engine_runtime_ids, engine_runtime_uids "
        "FROM autopilot_tasks WHERE enabled=1"),
    "autopilot_engine_ids_nonempty": (
        "SELECT id, engine_runtime_ids FROM autopilot_tasks WHERE engine_runtime_ids != ''"),
    "autopilot_engine_ids_set": "UPDATE autopilot_tasks SET engine_runtime_ids=? WHERE id=?",
    
    
    
    "knowledge_ref_manual_exists": (
        "SELECT COUNT(*) FROM scene_knowledge_ref r "
        "JOIN agent_shared_knowledge k ON r.knowledge_id = k.id "
        "WHERE r.enabled = 1 AND (r.scene_id = ? OR r.scene_id = '') "
        "AND (r.agent_type = ? OR r.agent_type = '') "
        "AND (r.issue_num = ? OR r.issue_num = 0) "
        "AND k.repo_key = ? AND k.source = 'manual' "
        "AND k.status = 'accepted' AND k.archived = 0"),
    "knowledge_ref_agent_rows": (
        "SELECT DISTINCT k.id, k.scope, k.source, k.obs_key, k.file_path, k.content_hash "
        "FROM scene_knowledge_ref r "
        "JOIN agent_shared_knowledge k ON r.knowledge_id = k.id "
        "WHERE r.enabled = 1 AND (r.scene_id = ? OR r.scene_id = '') "
        "AND (r.agent_type = ? OR r.agent_type = '') "
        "AND (r.issue_num = ? OR r.issue_num = 0) "
        "AND k.repo_key = ? AND k.source = 'agent' "
        "AND k.status = 'accepted' AND k.archived = 0"),
    # 仓库键存在性（issues_center 的镜像仓查找：单键取回原值 / 多键取交集）
    "repo_key_row": "SELECT repo_key FROM managed_repos WHERE repo_key=? LIMIT 1",
    
    "repo_owner_name": "SELECT repo_owner, repo_name FROM managed_repos WHERE repo_key=?",
    
    
    "repo_registered_flag": "SELECT 1 FROM managed_repos WHERE repo_key=? LIMIT 1",
    
    
    "repo_insert_ignore": (
        "INSERT OR IGNORE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
        "VALUES (?,?,?,?)"),
    
    "scene_official_id_by_name": (
        "SELECT id FROM scene_market WHERE name=? AND source='official' LIMIT 1"),
    "scene_official_row_by_name": (
        "SELECT id, version, content_hash, is_active FROM scene_market "
        "WHERE name=? AND source='official' LIMIT 1"),
    "scene_official_id_names": "SELECT id, name FROM scene_market WHERE source='official'",
    "scene_featured_official_count": (
        "SELECT COUNT(*) FROM scene_market WHERE source='official' AND is_featured=1 AND is_active=1"),
    "scene_set_icon_by_id": "UPDATE scene_market SET icon=?, obs_icon_key=? WHERE id=?",
    
    
    
    "scene_nodes_by_id": (
        "SELECT nodes_json FROM devops_pipeline_scene WHERE id=?"),
    "scene_nodes_by_repo_scene": (
        "SELECT nodes_json FROM devops_pipeline_scene WHERE repo_key=? AND scene_id=?"),
    "pr_subscription_scenes": (
        "SELECT scene_id, nodes_json, advanced_options FROM devops_pipeline_scene "
        "WHERE repo_key=? AND pr_subscription_enabled=1 AND is_active=1"),
    "scene_active_nodes_by_repo_scene": (
        "SELECT scene_id, nodes_json FROM devops_pipeline_scene "
        "WHERE repo_key=? AND scene_id=? AND is_active=1"),
    "scene_linked_repos": (
        "SELECT linked_repos, advanced_options FROM devops_pipeline_scene "
        "WHERE scene_id=? AND repo_key=? AND is_active=1 LIMIT 1"),
    "scene_active_flags": (
        "SELECT is_active FROM devops_pipeline_scene "
        "WHERE scene_id=? AND (repo_key=? OR repo_key='')"),
    
    
    
    
    "scene_active_count_by_repo": (
        "SELECT COUNT(*) FROM devops_pipeline_scene WHERE repo_key=? AND is_active=1"),
    
    
    "scene_linked_repos_by_repo": (
        "SELECT linked_repos, advanced_options FROM devops_pipeline_scene "
        "WHERE repo_key=? AND is_active=1"),
    
    "scene_id_active_by_repo_scene": (
        "SELECT scene_id FROM devops_pipeline_scene "
        "WHERE scene_id=? AND repo_key=? AND is_active=1 LIMIT 1"),
    
    "scene_created_by_by_repo": (
        "SELECT created_by FROM devops_pipeline_scene "
        "WHERE scene_id=? AND repo_key=? AND is_active=1 LIMIT 1"),
    "scene_created_by_generic": (
        "SELECT created_by FROM devops_pipeline_scene "
        "WHERE scene_id=? AND is_active=1 LIMIT 1"),
    
    
    
    "scene_owner_uid_by_repo": (
        "SELECT user_id FROM devops_pipeline_scene "
        "WHERE scene_id=? AND repo_key=? AND is_active=1 LIMIT 1"),
    "scene_owner_uid_generic": (
        "SELECT user_id FROM devops_pipeline_scene "
        "WHERE scene_id=? AND is_active=1 LIMIT 1"),
    "scene_deploy_url_set": (
        "UPDATE devops_pipeline_scene SET deploy_url=? "
        "WHERE scene_id=? AND repo_key=? AND is_active=1"),
    "repo_bot_username": (
        "SELECT bot_username FROM managed_repos WHERE repo_key=? AND bot_username!='' LIMIT 1"),
    
    
    "repo_bot_usernames_in": (
        "SELECT bot_username FROM managed_repos "
        "WHERE repo_key IN ({ph}) AND bot_username!=''"),
    "repo_org_id": (
        "SELECT org_id FROM managed_repos WHERE repo_key=? ORDER BY org_id DESC LIMIT 1"),
    "repo_deploy_url_set": "UPDATE managed_repos SET deploy_url=? WHERE repo_key=?",
    
    
    
    
    "scene_active_official_id_by_name": (
        "SELECT id FROM scene_market "
        "WHERE name=? AND source='official' AND is_active=1 LIMIT 1"),
    "scene_copy_by_market_id": (
        "SELECT scene_id FROM devops_pipeline_scene "
        "WHERE market_scene_id=? AND repo_key=? AND is_active=1 "
        "ORDER BY updated_at DESC, id DESC LIMIT 1"),
    "repo_bound_scene_rows": (
        "SELECT repo_key, dev_scene FROM managed_repos WHERE dev_scene != ''"),
    "repo_dev_scene_set_cas": (
        "UPDATE managed_repos SET dev_scene=? WHERE repo_key=? AND dev_scene=?"),
    
    
    
    "patrol_finding_row": (
        "SELECT id, kind, task_id, repo_key, issue_id, status "
        "FROM grape_t_patrol_findings WHERE id=?"),
    "patrol_finding_meta": "SELECT action_meta FROM grape_t_patrol_findings WHERE id=?",
    "patrol_finding_set": (
        "UPDATE grape_t_patrol_findings SET status=?, action_meta=?, updated_at=? WHERE id=?"),
    "patrol_finding_claim": (
        "UPDATE grape_t_patrol_findings SET status='claiming', updated_at=? "
        "WHERE id=? AND status='open'"),
    "patrol_findings_stale_claiming": (
        "SELECT id, action_meta FROM grape_t_patrol_findings "
        "WHERE kind='broken_chain' AND status='claiming' "
        "AND (updated_at='' OR updated_at < ?)"),
    "patrol_finding_reopen": (
        "UPDATE grape_t_patrol_findings SET status='open', action_meta=? WHERE id=?"),
    "patrol_findings_open_ids": (
        "SELECT id FROM grape_t_patrol_findings WHERE kind='broken_chain' AND status='open' "
        "AND (action_meta='' OR updated_at < ?) ORDER BY created_at LIMIT ?"),
    
    
    
    "gsb_service_upsert": (
        "INSERT OR REPLACE INTO gsb_service_registry "
        "(service_name, base_url, health_url, version, status, last_heartbeat, metadata) "
        "VALUES (?, ?, ?, ?, 'online', ?, ?)"),
    "gsb_service_heartbeat": (
        "UPDATE gsb_service_registry SET last_heartbeat=?, status='online' "
        "WHERE service_name=?"),
    "gsb_service_online_row": (
        "SELECT * FROM gsb_service_registry WHERE service_name=? AND status='online'"),
    "gsb_services_online": (
        "SELECT * FROM gsb_service_registry "
        "WHERE status='online' AND last_heartbeat > ? ORDER BY service_name"),
    
    "gsb_instances": (
        "SELECT * FROM gsb_service_registry "
        "WHERE (service_name = ? OR service_name LIKE ?) ORDER BY service_name"),
    "gsb_instances_online": (
        "SELECT * FROM gsb_service_registry "
        "WHERE (service_name = ? OR service_name LIKE ?) "
        "AND status='online' AND last_heartbeat > ? ORDER BY service_name"),
    "gsb_services_all": "SELECT * FROM gsb_service_registry ORDER BY service_name",
    "gsb_services_online_only": (
        "SELECT * FROM gsb_service_registry WHERE status='online' ORDER BY service_name"),
    "gsb_service_mark_offline": (
        "UPDATE gsb_service_registry SET status='offline' WHERE service_name=?"),
    "gsb_service_purge_stale": (
        "UPDATE gsb_service_registry SET status='offline' "
        "WHERE status='online' AND last_heartbeat < ?"),
    
    
    
    "installation_status_counts": (
        "SELECT status, COUNT(*) FROM grape_t_channel_installation GROUP BY status"),
    "installation_list_all": (
        "SELECT id, channel_type, scope, owner_user_id, repo_key, config, status, updated_at "
        "FROM grape_t_channel_installation ORDER BY updated_at DESC"),
    
    
    
    
    "installation_provider_active_rows": (
        "SELECT id, channel_type, scope, owner_user_id, repo_key, config, "
        "config_fingerprint, status FROM grape_t_channel_installation "
        "WHERE status='active'"),
    "installation_owner_by_id": (
        "SELECT scope, owner_user_id, repo_key FROM grape_t_channel_installation WHERE id=?"),
    "installation_detail_by_id": (
        "SELECT channel_type, scope, owner_user_id, repo_key, config "
        "FROM grape_t_channel_installation WHERE id=?"),
    "installation_update_status": (
        "UPDATE grape_t_channel_installation SET status=?, updated_at=datetime('now') "
        "WHERE id=?"),
    "installation_update_config_fp": (
        "UPDATE grape_t_channel_installation SET config=?, config_fingerprint=?, "
        "updated_at=datetime('now') WHERE id=?"),
    "installation_active_configs_by_type": (
        "SELECT config FROM grape_t_channel_installation "
        "WHERE channel_type=? AND status='active'"),
    
    
    
    
    "installation_other_refs_count": (
        "SELECT COUNT(*) FROM grape_t_channel_installation "
        "WHERE legacy_app_id=? AND status='active' "
        "AND NOT (scope='user' AND owner_user_id=?)"),
    "installation_holders_by_app": (
        "SELECT scope, owner_user_id FROM grape_t_channel_installation "
        "WHERE legacy_app_id=? AND status='active'"),
    "installation_user_channels": (
        "SELECT channel_type, status, config FROM grape_t_channel_installation "
        "WHERE scope='user' AND owner_user_id=? AND status IN ('active','disabled') "
        "ORDER BY updated_at DESC"),
    
    
    
    
    
    "installation_repo_app_ids": (
        "SELECT legacy_app_id FROM grape_t_channel_installation "
        "WHERE scope='repo' AND repo_key=? AND status='active' "
        "AND COALESCE(legacy_app_id,'')<>''"),
    "installation_repo_keys_by_app": (
        "SELECT DISTINCT repo_key FROM grape_t_channel_installation "
        "WHERE scope='repo' AND status='active' AND legacy_app_id=? "
        "AND COALESCE(repo_key,'')<>''"),
    
    
    
    
    
    "installation_user_active_rows": (
        "SELECT id, channel_type, config FROM grape_t_channel_installation "
        "WHERE scope='user' AND owner_user_id=? AND status='active' "
        "ORDER BY updated_at DESC"),
    
    
    "notify_pref_rows_both": (
        "SELECT user_id, repo_key, master, kind_task, kind_awaiting, "
        "kind_pending_review, kind_done, kind_error, kind_handoff_alert, "
        "kind_pipeline_failed FROM grape_t_notify_pref "
        "WHERE user_id=? AND repo_key IN ('', ?)"),
    "notify_pref_list_by_user": (
        "SELECT user_id, repo_key, master, kind_task, kind_awaiting, "
        "kind_pending_review, kind_done, kind_error, kind_handoff_alert, "
        "kind_pipeline_failed FROM grape_t_notify_pref "
        "WHERE user_id=? ORDER BY repo_key"),
    "notify_pref_delete_repo": (
        "DELETE FROM grape_t_notify_pref "
        "WHERE user_id=? AND repo_key=? AND repo_key<>''"),
    
    "installation_user_id_by_app": (
        "SELECT id FROM grape_t_channel_installation "
        "WHERE legacy_app_id=? AND scope='user' AND owner_user_id=? AND status='active' "
        "ORDER BY updated_at DESC LIMIT 1"),
    "installation_sender_identities": (
        "SELECT platform_user_id, platform_stable_user_id, user_id "
        "FROM grape_t_channel_sender_identity WHERE installation_id=?"),
    "chat_binding_p2p_channels": (
        "SELECT channel_chat_id FROM grape_t_channel_chat_session_binding "
        "WHERE installation_id=? AND chat_type='p2p' AND channel_chat_id<>'' "
        "ORDER BY updated_at DESC"),
    
    "onboard_task_delete_by_app": "DELETE FROM feishu_onboard_task WHERE app_id=?",
    
    
    
    
    
    
    "sender_identity_user_by_app": (
        "SELECT i.user_id FROM grape_t_channel_sender_identity i "
        "JOIN grape_t_channel_installation ci ON ci.id=i.installation_id "
        "WHERE ci.legacy_app_id=? AND i.platform_user_id=? "
        "AND i.user_id IS NOT NULL AND i.user_id != '' AND i.user_id != '0' LIMIT 1"),
    "installation_owner_by_app_user_scope": (
        "SELECT owner_user_id FROM grape_t_channel_installation "
        "WHERE legacy_app_id=? AND scope='user' "
        "AND owner_user_id IS NOT NULL AND owner_user_id<>'' LIMIT 1"),
    "autopilot_task_brief_row": (
        "SELECT repo_key, name FROM autopilot_tasks WHERE id=? LIMIT 1"),
    
    
    "autopilot_task_custom_fields_row": (
        "SELECT custom_fields FROM autopilot_tasks WHERE id=? LIMIT 1"),
    "scene_names_by_repo": (
        "SELECT scene_id, name FROM devops_pipeline_scene "
        "WHERE repo_key=? AND is_active=1 ORDER BY name"),
    
    
    
    "autopilot_subscribers_by_task": (
        "SELECT s.user_id, t.name, t.repo_key FROM autopilot_subscriptions s "
        "JOIN autopilot_tasks t ON s.task_id=t.id WHERE s.task_id=?"),
    "autopilot_tasks_enabled_full": (
        "SELECT id, name, repo_key, agent_type, instruction, skill_name, "
        "cron, max_retry, created_by, engine_runtime_ids, custom_fields, work_branch, engine_runtime_uids, "
        "consecutive_failures, last_error_code, offline_since, backoff_until, circuit_paused, "
        
        "dispatch_state, dispatch_state_reason, dispatch_state_at "
        "FROM autopilot_tasks WHERE enabled=1"),
    "autopilot_task_full_row": (
        "SELECT id, name, repo_key, agent_type, instruction, skill_name, "
        "cron, max_retry, created_by, engine_runtime_ids, custom_fields, work_branch, engine_runtime_uids, "
        "consecutive_failures, last_error_code, offline_since, backoff_until, circuit_paused, "
        "dispatch_state, dispatch_state_reason, dispatch_state_at "
        "FROM autopilot_tasks WHERE id=?"),
    
    
    
    "autopilot_dispatch_state_set": (
        "UPDATE autopilot_tasks SET dispatch_state=?, dispatch_state_reason=?, "
        "dispatch_state_at=?, updated_at=? WHERE id=? AND dispatch_state<>?"),
    "autopilot_task_last_run": "SELECT last_run_at FROM autopilot_tasks WHERE id=?",
    "autopilot_run_info_set": (
        "UPDATE autopilot_tasks SET last_run_at=?, next_run_at=?, updated_at=? WHERE id=?"),
    
    
    
    "autopilot_failure_state_set": (
        "UPDATE autopilot_tasks SET last_run_at=?, next_run_at=?, consecutive_failures=?, "
        "last_error_code=?, offline_since=?, backoff_until=?, circuit_paused=?, updated_at=? "
        "WHERE id=?"),
    "autopilot_failure_state_clear": (
        "UPDATE autopilot_tasks SET next_run_at=?, consecutive_failures=0, last_error_code='', "
        "offline_since='', backoff_until='', circuit_paused=0, updated_at=? WHERE id=?"),
    
    
    "knowledge_obs_keys_scoped": (
        "SELECT obs_key FROM agent_shared_knowledge "
        "WHERE repo_key=? AND scope=? AND agent_type=? AND issue_num=? "
        "AND obs_key!='' AND obs_key IS NOT NULL"),
    "knowledge_ids_scoped_portable": (
        "SELECT id FROM agent_shared_knowledge "
        "WHERE repo_key=? AND scope=? AND agent_type=? AND issue_num=?"),
    "knowledge_delete_scoped": (
        "DELETE FROM agent_shared_knowledge "
        "WHERE repo_key=? AND scope=? AND agent_type=? AND issue_num=?"),
    
    
    
    
    
    
    "knowledge_baseline_id_any": (
        "SELECT id FROM agent_shared_knowledge "
        "WHERE repo_key=? AND scope='baseline' AND name=? AND archived=0"),
    "knowledge_baseline_refresh": (
        "UPDATE agent_shared_knowledge SET status='accepted', obs_key=?, content_hash=?, "
        "created_by='system', source='system', name=?, description=? WHERE id=?"),
    "knowledge_baseline_insert_any": (
        "INSERT INTO agent_shared_knowledge "
        "(scope, repo_key, agent_type, issue_num, file_path, status, obs_key, content_hash, "
        "created_by, source, name, description) "
        "VALUES ('baseline', ?, '', 0, ?, 'accepted', ?, ?, 'system', 'system', ?, ?)"),
    
    
    "knowledge_baseline_ref_ensure": (
        "INSERT OR IGNORE INTO scene_knowledge_ref "
        "(knowledge_id, scene_id, agent_type, issue_num, enabled, created_by) "
        "VALUES (?, '', '', 0, 1, 'system')"),
    "account_username_by_id": "SELECT username FROM grape_accounts WHERE id=? LIMIT 1",
    
    
    
    
    
    
    
    
    "user_account_username_by_id": "SELECT username FROM grape_accounts WHERE id=?",
    
    
    
    
    
    
    
    
    "account_id_by_username_valid": (
        "SELECT id FROM grape_accounts WHERE LOWER(username)=LOWER(?) "
        "AND id IS NOT NULL AND id NOT IN ('', '0') LIMIT 1"),
    
    
    "account_id_by_username_ci": "SELECT id FROM grape_accounts WHERE LOWER(username)=LOWER(?)",
    
    
    
    
    "account_id_by_username_ci_limit1": (
        "SELECT id FROM grape_accounts WHERE LOWER(username)=LOWER(?) LIMIT 1"),
    
    
    
    "knowledge_baseline_files": (
        "SELECT file_path, obs_key FROM agent_shared_knowledge "
        "WHERE repo_key=? AND scope='baseline' AND obs_key!='' AND obs_key IS NOT NULL "
        "AND archived=0 ORDER BY id DESC"),
    
    
    
    
    
    "repo_bot_token_legacy_gitcode": (
        "SELECT bot_gitcode_token FROM managed_repos "
        "WHERE repo_key=? AND bot_gitcode_token IS NOT NULL AND bot_gitcode_token!='' LIMIT 1"),
    "repo_bot_token_legacy_github": (
        "SELECT bot_github_token FROM managed_repos "
        "WHERE repo_key=? AND bot_github_token IS NOT NULL AND bot_github_token!='' LIMIT 1"),
    "repo_bot_token_status": "SELECT bot_token_status FROM managed_repos WHERE repo_key=? LIMIT 1",
    "repo_bot_token_status_set": "UPDATE managed_repos SET bot_token_status=? WHERE repo_key=?",
    
    
    "user_credential_health_get": (
        "SELECT health, health_reason, checked_at FROM user_credentials "
        "WHERE user_id=? AND provider=? AND COALESCE(kind,'')=? LIMIT 1"),
    "user_credential_health_set": (
        "UPDATE user_credentials SET health=?, health_reason=?, checked_at=? "
        "WHERE user_id=? AND provider=? AND COALESCE(kind,'')=?"),
    
    "managed_repo_credential_target": (
        "SELECT COALESCE(host_user_id,''), COALESCE(bot_token_status,'') "
        "FROM managed_repos WHERE repo_key=? LIMIT 1"),
    
    
    "ei_stored_access_token": (
        "SELECT access_token FROM external_identities "
        "WHERE grape_user_id=? AND provider=? AND status IN (1, 4) LIMIT 1"),
    
    
    
    "ei_oauth_token_status": (
        "SELECT access_token, status FROM external_identities "
        "WHERE grape_user_id=? AND provider=? AND status IN (1, 4)"),
    "ei_token_expires_at": (
        "SELECT token_expires_at FROM external_identities "
        "WHERE grape_user_id=? AND provider=? AND status IN (1, 4)"),
    
    
    
    
    
    "ei_expire_mark": (
        "UPDATE external_identities SET status=4 "
        "WHERE grape_user_id=? AND provider=? AND status=1"),
    
    
    
    
    
    
    "outbound_ledger_insert": (
        "INSERT OR IGNORE INTO outbound_content_ledger "
        "(provider, repo_key, content_type, content_id, issue_number, actor_identity, "
        " origin_channel, origin_task, content_hash, created_at, pr_kind) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)"),
    "outbound_ledger_insert_legacy": (
        "INSERT OR IGNORE INTO outbound_content_ledger "
        "(provider, repo_key, content_type, content_id, issue_number, actor_identity, "
        " origin_channel, origin_task, content_hash, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)"),
    "outbound_ledger_purge_before": (
        "DELETE FROM outbound_content_ledger WHERE created_at < ?"),
    
    "outbound_ledger_delete_by_cid": (
        "DELETE FROM outbound_content_ledger WHERE provider=? AND repo_key=? "
        "AND content_type=? AND content_id=?"),
    "outbound_ledger_exists_edit": (
        "SELECT 1 FROM outbound_content_ledger WHERE provider=? AND repo_key=? "
        "AND content_type=? AND content_id=? AND content_hash=? LIMIT 1"),
    "outbound_ledger_exists_within": (
        "SELECT 1 FROM outbound_content_ledger WHERE provider=? AND repo_key=? "
        "AND content_type=? AND content_id=? AND created_at>=? LIMIT 1"),
    "outbound_ledger_exists_id": (
        "SELECT 1 FROM outbound_content_ledger WHERE provider=? AND repo_key=? "
        "AND content_type=? AND content_id=? LIMIT 1"),
    "outbound_ledger_row_by_hash": (
        "SELECT content_id FROM outbound_content_ledger WHERE provider=? "
        "AND content_hash=? AND repo_key=? LIMIT 1"),
    
    
    
    "outbound_ledger_origin_task": (
        "SELECT origin_task FROM outbound_content_ledger WHERE provider=? AND repo_key=? "
        "AND content_type=? AND content_id=? LIMIT 1"),
    "outbound_ledger_pr_kind": (
        "SELECT pr_kind FROM outbound_content_ledger WHERE provider=? AND repo_key=? "
        "AND content_type=? AND content_id=? LIMIT 1"),
    "outbound_ledger_merge_gate_source": (
        "SELECT 1 FROM outbound_content_ledger WHERE provider=? AND repo_key=? "
        "AND content_type='pr_merge' AND origin_task=? AND content_hash=? "
        "AND pr_kind='merge_gate_source' LIMIT 1"),
    
    
    
    
    "outbound_ledger_session_touched_pr": (
        "SELECT 1 FROM outbound_content_ledger WHERE provider=? AND repo_key=? "
        "AND origin_task=? AND ((content_type='pr' AND content_id=?) "
        "OR (content_type='pr_write' AND issue_number=?)) LIMIT 1"),
    
    
    
    
    
    
    
    "feedback_external_sync_rows": (
        "SELECT f.id, f.status, f.repo_key, f.issue_number, f.issue_url, f.handler_name "
        "FROM user_feedback f "
        f"WHERE (f.source='user' OR LOWER(COALESCE(f.origin,'')) IN {_FEEDBACK_VOICE_ORIGIN_SQL}) "
        "AND f.issue_url!='' "
        "AND (f.issue_id IS NULL OR f.issue_id=0) AND f.is_deleted=0 "
        "AND f.status NOT IN ('closed') "
        "AND f.id > ? ORDER BY f.id LIMIT ?"),
    
    
    "feedback_external_mark_status": (
        "UPDATE user_feedback SET status=? WHERE id=? AND is_deleted=0"),
    "feedback_internal_sync_page": (
        
        "SELECT f.id, f.status, f.issue_id, f.handler_name FROM user_feedback f "
        "WHERE f.issue_id IS NOT NULL AND f.is_deleted=0 "
        "AND f.id > ? ORDER BY f.id LIMIT ?"),
    
    "feedback_internal_set_status": "UPDATE user_feedback SET status=? WHERE id=?",
    
    
    
    
    
    
    
    
    
    
    
    
    
    "feedback_pending_rows": (
        "SELECT id, repo_key, task_id, agent_type, skill_name, skill_scope, "
        "title, description, fail_summary, event_seq, issue_id, issue_number, feedback_kind, "
        "source, username, convert_fail_count, app_id, origin "
        "FROM user_feedback WHERE issue_url='' AND is_deleted=0 "
        "AND COALESCE(conversion_state,'')='' "
        "AND ((issue_id IS NULL OR issue_id=0) "
        f"     OR (source='agent' AND ({_official_scope_clause} "
        f"         OR LOWER(COALESCE(feedback_kind,'')) IN ({_official_kind_list}))) "
        f"     OR LOWER(COALESCE(origin,'')) IN {_FEEDBACK_VOICE_ORIGIN_SQL}) "
        "AND (source='agent' OR (source='user' AND COALESCE(repo_key,'')!='') "
        f"     OR LOWER(COALESCE(origin,'')) IN {_FEEDBACK_VOICE_ORIGIN_SQL}) "
        "AND COALESCE(feedback_kind,'') NOT IN ('scenario_block') "
        "ORDER BY id LIMIT ?"),
    
    
    "feedback_voice_purge": (
        "DELETE FROM user_feedback WHERE origin IN "
        f"{_FEEDBACK_VOICE_ORIGIN_SQL} AND created_at < ?"),
    "feedback_mark_converted": (
        "UPDATE user_feedback SET issue_url=?, issue_number=?, converted_at=?, "
        "convert_fail_count=0 "
        "WHERE id=? AND issue_url=''"),
    
    
    "feedback_claim_row": (
        "UPDATE user_feedback SET issue_url=? "
        "WHERE id=? AND COALESCE(issue_url,'')='' AND is_deleted=0"),
    "feedback_release_claim": (
        "UPDATE user_feedback SET issue_url='' WHERE id=? AND issue_url LIKE ?"),
    
    "feedback_list_claims": (
        "SELECT id, issue_url FROM user_feedback WHERE issue_url LIKE ?"),
    
    
    "feedback_mark_converted_from_claim": (
        "UPDATE user_feedback SET issue_url=?, issue_number=?, converted_at=?, "
        "convert_fail_count=0 "
        "WHERE id=? AND (issue_url='' OR issue_url LIKE ?)"),
    
    
    "feedback_bump_convert_fail": (
        "UPDATE user_feedback SET convert_fail_count=COALESCE(convert_fail_count,0)+1 "
        "WHERE id=?"),
    "feedback_convert_fail_count": (
        "SELECT convert_fail_count FROM user_feedback WHERE id=?"),
    
    
    
    "feedback_issue_quota_get": (
        "SELECT cnt FROM grape_t_feedback_issue_quota "
        "WHERE quota_key=? AND window_start=?"),
    
    "feedback_issue_quota_bump": (
        "UPDATE grape_t_feedback_issue_quota SET cnt=cnt+1, updated_at=? "
        "WHERE quota_key=? AND window_start=? AND cnt<?"),
    
    
    
    
    "feedback_issue_quota_insert": (
        "INSERT OR IGNORE INTO grape_t_feedback_issue_quota "
        "(quota_key, window_start, cnt, updated_at) VALUES (?, ?, 0, ?)"),
    
    "feedback_issue_quota_release": (
        "UPDATE grape_t_feedback_issue_quota SET cnt=cnt-1, updated_at=? "
        "WHERE quota_key=? AND window_start=? AND cnt>0"),
    "feedback_issue_quota_purge": (
        "DELETE FROM grape_t_feedback_issue_quota WHERE window_start<?"),
    
    "feedback_quota_probe_table": (
        "SELECT cnt FROM grape_t_feedback_issue_quota LIMIT 1"),
    "feedback_quota_probe_column": (
        "SELECT conversion_state FROM user_feedback LIMIT 1"),
    
    
    
    "feedback_mark_throttled": (
        "UPDATE user_feedback SET issue_url='', conversion_state='throttled', "
        "handler_name=?, handler_remark=?, handled_at=? "
        "WHERE id=? AND (issue_url='' OR issue_url LIKE ?)"),
    # Issue #7518：单已落地上游但回读内容被字符集降级（CJK → '?'）。写回单号阻止下轮
    # 重复建单，标 conversion_state='integrity_failed' 使该行退出待转换队列并留库可查，
    # handler_remark 记录回读证据。
    "feedback_mark_integrity_failed": (
        "UPDATE user_feedback SET issue_url=?, issue_number=?, converted_at=?, "
        "conversion_state='integrity_failed', handler_name=?, handler_remark=?, handled_at=? "
        "WHERE id=? AND (issue_url='' OR issue_url LIKE ?)"),
    # 指纹落库（排障/统计用；不影响入选口径）。
    "feedback_set_defect_fp": (
        "UPDATE user_feedback SET defect_fp=? WHERE id=?"),
    # ── Issue #7527：历史/批量反馈 issue_url 回填 ─────────────────────────
    # 只挑「有单号、无链接」的历史行；读取清单供回填脚本生成审计计划。
    "feedback_issue_url_backfill_rows": (
        "SELECT id, repo_key, issue_number, issue_url FROM user_feedback "
        "WHERE is_deleted=0 AND COALESCE(issue_url,'')='' "
        "AND COALESCE(issue_number,'')!='' ORDER BY id"),
    # 按 fid 取行：`--feedback-link` 可按 id 回填无单号的历史行（Issue #7527 P1）。
    "feedback_issue_url_backfill_row_by_id": (
        "SELECT id, repo_key, issue_number, issue_url FROM user_feedback "
        "WHERE id=? AND is_deleted=0"),
    # 回填写入口：守卫 `issue_url=''`，已填写的行不被覆盖（幂等/可重跑）。
    "feedback_set_issue_url_locked": (
        "UPDATE user_feedback SET issue_url=?, issue_number=? "
        "WHERE id=? AND is_deleted=0 AND COALESCE(issue_url,'')=''"),
    # 回滚取旧值 / 回滚写入（审计脚本用）。
    "feedback_issue_link_pair_row": (
        "SELECT issue_url, issue_number FROM user_feedback WHERE id=?"),
    "feedback_restore_issue_link": (
        "UPDATE user_feedback SET issue_url=?, issue_number=? WHERE id=?"),
    # ── 登录白名单（kernel/config.py 的登录判定；login_whitelist 归 mgmt）────────
    # 原实现在 kernel 里用进程主库游标直发：三库拓扑下进程库没有 login_whitelist
    # （无视图 → 1146），被 `_is_login_whitelist_enabled` / `is_user_allowed` 的
    # except 吞成「默认关闭」/「降级文件」，白名单开关在独立部署下整体失效。
    # 列序（COUNT(*) / 常量 1）、谓词、LOWER() 大小写口径逐字照抄。
    "login_whitelist_count": "SELECT COUNT(*) FROM login_whitelist",
    "login_whitelist_row_match": (
        "SELECT 1 FROM login_whitelist WHERE provider=? AND LOWER(username)=LOWER(?)"),
    
    
    
    
    "event_action_filter_columns": "SELECT * FROM event_action_filter LIMIT 0",
    "event_action_filter_enabled": (
        "SELECT event_type, action, allow, actor, require_changes, block_changes, "
        "handle_side_effect, vcs_source FROM event_action_filter "
        "WHERE enabled=1 ORDER BY priority, id"),
    "event_action_filter_enabled_no_vcs": (
        "SELECT event_type, action, allow, actor, require_changes, block_changes, "
        "handle_side_effect, '' FROM event_action_filter "
        "WHERE enabled=1 ORDER BY priority, id"),
    "event_action_filter_enabled_legacy": (
        "SELECT event_type, action, allow, actor, require_changes, '', "
        "handle_side_effect, '' FROM event_action_filter "
        "WHERE enabled=1 ORDER BY priority, id"),
    
    
    
    
    "lease_owner_by_key": (
        "SELECT COALESCE(lease_owner,'') FROM grape_t_channel_lease WHERE lease_key=?"),
    "lease_owned_installations_by_owner": (
        "SELECT installation_id, channel_type FROM grape_t_channel_lease "
        "WHERE lease_owner=? AND installation_id<>'' "
        "ORDER BY updated_at DESC LIMIT 200"),
    
    
    
    
    
    
    
    "live_channel_lease_owners": (
        "SELECT lease_key, COALESCE(installation_id,''), COALESCE(lease_owner,''), "
        "COALESCE(lease_expires_at,'') "
        "FROM grape_t_channel_lease WHERE COALESCE(lease_owner,'')<>''"),
    
    
    
    
    
    
    "outbound_card_put": (
        "INSERT OR REPLACE INTO grape_t_channel_outbound_card "
        "(out_track_id, installation_id, channel_type, channel_chat_id, chat_type, "
        " sender_staff_id, card_template_id) VALUES (?,?,?,?,?,?,?)"),
    "outbound_card_chat_row": (
        "SELECT channel_chat_id, chat_type, sender_staff_id, installation_id, "
        "card_template_id FROM grape_t_channel_outbound_card WHERE out_track_id=?"),
    
    
    
    
    
    
    "audit_recent_rows": (
        "SELECT id, event_type, user_id, operator_id, ip, created_at, detail "
        "FROM audit_logs ORDER BY seq DESC LIMIT ?"),
    "audit_recent_rows_q": (
        "SELECT id, event_type, user_id, operator_id, ip, created_at, detail "
        "FROM audit_logs WHERE (event_type LIKE ? OR detail LIKE ?) "
        "ORDER BY seq DESC LIMIT ?"),
    
    
    
    
    
    "skill_category_active_ids": (
        "SELECT slug, id FROM skill_category WHERE is_active=1"),
    
    
    
    
    
    "attribution_pending_upsert": (
        "INSERT INTO grape_t_user_attribution_pending "
        "(provider, platform_login, repo_key, miss_count, first_seen_at, last_seen_at, updated_at) "
        "VALUES (?,?,?,1,datetime('now'),datetime('now'),datetime('now')) "
        "ON CONFLICT(provider, platform_login, repo_key) DO UPDATE SET "
        "miss_count=miss_count+1, last_seen_at=excluded.last_seen_at, "
        "updated_at=excluded.updated_at, "
        "claimed_user_id='', claimed_at=''"),
    
    "attribution_pending_rows_by_login": (
        "SELECT provider, platform_login, repo_key, miss_count, first_seen_at, last_seen_at, "
        "claimed_user_id, backfilled_count FROM grape_t_user_attribution_pending "
        "WHERE provider=? AND platform_login=? AND claimed_user_id='' "
        "ORDER BY repo_key LIMIT ?"),
    
    
    "attribution_pending_exists": (
        "SELECT 1 FROM grape_t_user_attribution_pending "
        "WHERE provider=? AND platform_login=? AND claimed_user_id='' LIMIT 1"),
    "attribution_pending_claim": (
        "UPDATE grape_t_user_attribution_pending "
        "SET claimed_user_id=?, claimed_at=datetime('now'), updated_at=datetime('now') "
        "WHERE provider=? AND platform_login=? AND claimed_user_id=''"),
    "attribution_pending_mark_backfilled": (
        "UPDATE grape_t_user_attribution_pending "
        "SET backfilled_count=backfilled_count+?, claimed_user_id=?, "
        "claimed_at=datetime('now'), updated_at=datetime('now') "
        "WHERE provider=? AND platform_login=? AND repo_key=?"),
    
    
    
    "attribution_pending_list": (
        "SELECT provider, platform_login, repo_key, miss_count, first_seen_at, last_seen_at, "
        "claimed_user_id, claimed_at, backfilled_count "
        "FROM grape_t_user_attribution_pending "
        "WHERE provider=? ORDER BY last_seen_at DESC, provider, platform_login LIMIT ?"),
    "attribution_pending_list_all": (
        "SELECT provider, platform_login, repo_key, miss_count, first_seen_at, last_seen_at, "
        "claimed_user_id, claimed_at, backfilled_count "
        "FROM grape_t_user_attribution_pending "
        "ORDER BY last_seen_at DESC, provider, platform_login LIMIT ?"),
}



_UM_COLUMN_QUERIES: dict[str, str] = {
    "gitcode_user": "um_user_id_by_gitcode_user",
    "github_login": "um_user_id_by_github_login",
}



_UM_OPENID_COLUMN_QUERIES: dict[str, str] = {
    "gitcode_user": "um_feishu_open_id_by_gitcode_user",
    "github_login": "um_feishu_open_id_by_github_login",
}



_UM_FEISHU_NAME_COLUMN_QUERIES: dict[str, str] = {
    "gitcode_user": "um_feishu_name_by_gitcode_user",
    "github_login": "um_feishu_name_by_github_login",
}





_UM_ACCOUNT_COLUMN_QUERIES: dict[str, str] = {
    "gitcode_user": "um_account_user_id_by_gitcode_user",
    "github_login": "um_account_user_id_by_github_login",
}





_REPO_TOKEN_COLUMN_QUERIES: dict[str, str] = {
    "bot_gitcode_token": "repo_bot_token_legacy_gitcode",
    "bot_github_token": "repo_bot_token_legacy_github",
}





_LOGIN_WL_LEGACY_COLUMN_SQL = "SELECT 1 FROM login_whitelist WHERE LOWER({col})=LOWER(?)"
_LOGIN_WL_PROVIDER_RE = re.compile(r"[a-z0-9_]{1,32}")


def _any_sql(name: str) -> str:
    sql = _ANY_QUERIES.get(name)
    if sql is None:
        raise KeyError(f"unknown portable mgmt query: {name}")
    return sql


def read_one_any(name: str, params: tuple = ()) -> Any | None:
    with _any_cursor() as c:
        c.execute(_any_sql(name), params)
        return c.fetchone()


def read_all_any(name: str, params: tuple = ()) -> list[Any]:
    with _any_cursor() as c:
        c.execute(_any_sql(name), params)
        return list(c.fetchall() or [])


def read_one_any_read(name: str, params: tuple = ()) -> Any | None:
    from src.kernel.bulk_read import reader as _reader
    with _reader("mgmt") as c:
        c.execute(_any_sql(name), params)
        return c.fetchone()


def exec_any(name: str, params: tuple = (), commit: bool = True) -> int:
    with _any_cursor(write=commit) as c:
        cur = c.execute(_any_sql(name), params)
        return int(getattr(cur, "rowcount", 0) or 0)


_PLATFORM_CARD_COLUMNS = (
    "provider", "name", "dialect", "host", "scheme", "pr_web_path", "api_base", "api_auth", "webhook_path",
    "event_header", "webhook_verify", "webhook_dialect",
    "webhook_secret_mode", "webhook_path_b",
    "pr_head_filter", "clone_auth",
    "issue_write_form", "branch_create_form", "create_repo_options", "issue_search",
    "git_tree_family",
    "pr_comment_endpoint", "pr_labels_via_issues", "workflows_write", "legacy_token_symbol",
    "pat_create_url", "token_storage_field", "webhook_token_field", "bot_username",
    "bot_token_status", "bot_checked_at", "owner_fallback", "download_base",
    "user_images_base", "brand_color", "ca_bundle",
    "webhook_action_map", "webhook_body_paths", "webhook_content_key_paths",
    "webhook_redact_keys", "webhook_object_family_paths",
    "webhook_sig_header", "webhook_sig_prefix", "webhook_create_form",
    "owner_is_namespace", "clone_url_template",
)


def repo_platform_cards(enabled_only: bool = True) -> list[dict]:
    rows = read_all_any("repo_platform_cards" if enabled_only else "repo_platform_cards_all")
    return [dict(zip(_PLATFORM_CARD_COLUMNS, tuple(r))) for r in rows]


def mark_repo_platform_bot_status(provider: str, token_status: str,
                                  checked_at: str = "") -> int:
    from datetime import datetime, timezone
    now = (checked_at or "").strip() or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return int(exec_any("repo_platform_bot_status_set",
                        (str(token_status or ""), now, now, str(provider or ""))) or 0)


def audit_recent_rows(limit: int, like: str = "") -> list[Any]:
    n = int(limit)
    rows = read_all_any("audit_recent_rows_q", (like, like, n)) if like \
        else read_all_any("audit_recent_rows", (n,))
    cols = ("id", "event_type", "user_id", "operator_id", "ip", "created_at", "detail")
    out: list[Any] = []
    from src.kernel.audit.privacy import unprotect_row
    for row in rows:
        rec = unprotect_row(dict(zip(cols, row)))
        out.append(tuple(rec.get(c) for c in cols))
    return out


def login_whitelist_count() -> int:
    row = read_one_any("login_whitelist_count")
    return int(row[0] or 0) if row else 0


def login_whitelist_row_match(provider: str, login: str) -> bool:
    return read_one_any("login_whitelist_row_match", (provider, login)) is not None


def login_whitelist_legacy_column(provider: str) -> str | None:
    key = provider or ""
    return f"{key}_username" if _LOGIN_WL_PROVIDER_RE.fullmatch(key) else None


def login_whitelist_legacy_column_match(provider: str, login: str) -> bool:
    col = login_whitelist_legacy_column(provider)
    if not col:
        return False
    try:
        with _any_cursor() as c:
            c.execute(_LOGIN_WL_LEGACY_COLUMN_SQL.format(col=col), (login,))
            return c.fetchone() is not None
    except Exception as exc:  
        msg = str(exc).lower()
        if "no such column" in msg or "unknown column" in msg:
            return False
        raise








def upsert_baseline_knowledge_any(repo_key: str, display_name: str, description: str,
                                  file_path: str, obs_key: str, content_hash: str) -> dict[str, Any]:
    with _any_tx() as c:
        c.execute(_any_sql("knowledge_baseline_id_any"), (repo_key, display_name))
        row = c.fetchone()
        if row:
            kid = int(row[0])
            c.execute(_any_sql("knowledge_baseline_refresh"),
                      (obs_key, content_hash, display_name, description, kid))
            return {"action": "updated", "id": kid,
                    "changed": int(getattr(c, "rowcount", 0) or 0)}
        c.execute(_any_sql("knowledge_baseline_insert_any"),
                  (repo_key, file_path, obs_key, content_hash, display_name, description))
        return {"action": "inserted", "id": int(getattr(c, "lastrowid", 0) or 0),
                "changed": 1}


def ensure_baseline_knowledge_ref_any(knowledge_id: int) -> int:
    kid = int(knowledge_id or 0)
    if kid <= 0:
        return 0
    with _any_tx() as c:
        c.execute(_any_sql("knowledge_baseline_ref_ensure"), (kid,))
        return int(getattr(c, "rowcount", 0) or 0)


def baseline_knowledge_files_any(repo_key: str) -> list[tuple]:
    if not repo_key:
        return []
    return [tuple(r) for r in read_all_any("knowledge_baseline_files", (repo_key,))]


def has_manual_knowledge_ref(repo_key: str, agent_type: str = "", issue_num: int = 0,
                             scene_id: str = "") -> bool:
    row = read_one_any("knowledge_ref_manual_exists",
                       (scene_id, agent_type, issue_num, repo_key))
    return bool(row and row[0])


def list_agent_knowledge_refs(repo_key: str, agent_type: str = "", issue_num: int = 0,
                              scene_id: str = "") -> list[tuple]:
    return [tuple(r) for r in read_all_any(
        "knowledge_ref_agent_rows", (scene_id, agent_type, issue_num, repo_key))]


# ---------- 渠道安装表的解绑/回显原语（runtime/routes/chat.py；任意拓扑） ----------
#
# 原实现在 chat.py 里用 `engine_wiring._connect(default_db_path())` 拿 runtime 库句柄直发
# 这三条 SQL：单库拓扑能跑，三库拆分后 runtime 库没有 grape_t_channel_installation（视图 0）
# → 1703 的持有者校验直接 1146（保存 IM 配置 500），另两条被 except 吞成「无引用 / 无安装」
# （app 释放误清他人映射、前端多渠表单恒「未接入」）。SQL 上移到本域后两条拓扑同源。

def installation_other_refs_any(app_id: str, owner_user_id: str) -> int:
    if not app_id:
        return 0
    row = read_one_any("installation_other_refs_count", (app_id, str(owner_user_id)))
    return int(row[0] or 0) if row else 0


def installation_holders_any(app_id: str) -> list[tuple]:
    if not app_id:
        return []
    return [tuple(r) for r in read_all_any("installation_holders_by_app", (app_id,))]


def installation_user_channel_rows_any(owner_user_id: str) -> list[tuple]:
    return [tuple(r) for r in read_all_any("installation_user_channels", (str(owner_user_id),))]


def clear_user_mapping_feishu_any(app_id: str = "", user_id: str = "", updated_at: str = "") -> int:
    if app_id:
        return exec_any("um_clear_feishu_by_app", (updated_at, app_id))
    if not user_id:
        raise ValueError("app_id / user_id 至少给一个")
    return exec_any("um_clear_feishu_by_user", (updated_at, str(user_id)))


def delete_feishu_onboard_task_any(app_id: str) -> int:
    if not app_id:
        return 0
    return exec_any("onboard_task_delete_by_app", (app_id,))










def sender_identity_user_by_app_any(app_id: str, sender_id: str) -> str:
    if not app_id or not sender_id:
        return ""
    row = read_one_any("sender_identity_user_by_app", (app_id, str(sender_id)))
    return str(row[0]) if row else ""


def installation_owner_by_app_any(app_id: str) -> str:
    if not app_id:
        return ""
    row = read_one_any("installation_owner_by_app_user_scope", (app_id,))
    return str(row[0]) if row else ""


def autopilot_task_brief_any(task_id) -> tuple | None:
    row = read_one_any("autopilot_task_brief_row", (int(task_id),))
    return tuple(row) if row else None


def autopilot_task_custom_fields_any(task_id) -> str | None:
    row = read_one_any("autopilot_task_custom_fields_row", (int(task_id),))
    return row[0] if row else None


def scene_names_by_repo_any(repo_key: str) -> list[tuple]:
    return [tuple(r) for r in read_all_any("scene_names_by_repo", (repo_key or "",))]











def autopilot_subscribers_any(task_id) -> list[tuple]:
    return [tuple(r) for r in read_all_any("autopilot_subscribers_by_task", (int(task_id),))]


def list_enabled_autopilot_tasks_any() -> list[tuple]:
    return [tuple(r) for r in read_all_any("autopilot_tasks_enabled_full", ())]


def autopilot_task_row_any(task_id) -> tuple | None:
    row = read_one_any("autopilot_task_full_row", (int(task_id),))
    return tuple(row) if row else None


def autopilot_task_last_run_any(task_id) -> tuple | None:
    return read_one_any("autopilot_task_last_run", (int(task_id),))


def set_autopilot_run_info_any(task_id, last_run_at: str, next_run_at: str) -> int:
    return exec_any("autopilot_run_info_set",
                    (last_run_at, next_run_at, last_run_at, int(task_id)))


def set_autopilot_dispatch_state_any(task_id, state: str, reason: str = "") -> int:
    _now = datetime.now(timezone.utc).isoformat()
    return exec_any("autopilot_dispatch_state_set",
                    (state or "", reason or "", _now, _now, int(task_id), state or ""))


def set_autopilot_failure_state_any(task_id, consecutive_failures, last_error_code,
                                    offline_since, backoff_until, circuit_paused,
                                    updated_at) -> int:
    return exec_any("autopilot_failure_state_set",
                    (updated_at, backoff_until or "", int(consecutive_failures or 0),
                     last_error_code or "", offline_since or "", backoff_until or "",
                     1 if circuit_paused else 0, updated_at, int(task_id)))


def clear_autopilot_failure_state_any(task_id, next_run_at, updated_at) -> int:
    return exec_any("autopilot_failure_state_clear",
                    (next_run_at or "", updated_at, int(task_id)))




_legacy_column_state: dict = {}
_legacy_column_warned: set = set()


def reset_legacy_column_probe() -> None:
    """清空 legacy 列探测缓存与告警去重状态（测试/运维复检用；无外部副作用）。"""
    _legacy_column_state.clear()
    _legacy_column_warned.clear()


def _legacy_column_present(column: str) -> bool:
    """managed_repos 是否有该物理列（每进程每列探测一次；探测失败 fail-open）。

    漂移库上视图快照过期/新装库无列时，legacy 回落 SQL 是必然报错/必然空的噪声
    （rc miss 后逐请求刷 ``historical column fallback hit``）——列不在位即不发 SQL。
    探列自身失败返回 True（不拦截，保持既有行为）。
    """
    if column in _legacy_column_state:
        return _legacy_column_state[column]
    present = True
    try:
        with _any_cursor() as c:
            cols, probe_error = _table_columns_probe(c, "managed_repos")
            present = True if probe_error else column in cols
    except Exception:
        present = True
    _legacy_column_state[column] = present
    return present


def repo_bot_token_from_legacy_column_any(repo_key: str, column: str) -> str:
    name = _REPO_TOKEN_COLUMN_QUERIES.get(column)
    if name is None:
        raise KeyError(f"unsupported managed_repos token column: {column}")
    if not _legacy_column_present(column):
        if column not in _legacy_column_warned:
            _legacy_column_warned.add(column)
            log.warning(
                "mgmt: managed_repos 缺物理列 %s——legacy bot token 回落分支跳过"
                "（不发 SQL，返回空）；修复：确认 owner 库列在位后执行 "
                "python3 scripts/domain_view_freshness.py --repair 重建跨域视图并重启进程",
                column)
        return ""
    row = read_one_any(name, (repo_key,))
    return str(row[0]) if row and row[0] else ""


def repo_bot_token_status_any(repo_key: str) -> str:
    row = read_one_any("repo_bot_token_status", (repo_key,))
    return str(row[0] or "") if row else ""


def set_repo_bot_token_status_any(repo_key: str, status: str) -> int:
    return exec_any("repo_bot_token_status_set", (status or "", repo_key))








def get_credential_health_any(user_id: Any, provider: str, kind: str = "pat") -> Any | None:
    uid = "" if user_id is None else str(user_id)
    return read_one_any_read("user_credential_health_get", (uid, provider or "", kind or "pat"))


def set_credential_health_any(user_id: Any, provider: str, kind: str,
                              health: str, reason: str = "",
                              checked_at: str = "") -> int:
    uid = "" if user_id is None else str(user_id)
    return exec_any("user_credential_health_set",
                    (health or "", reason or "", checked_at or "",
                     uid, provider or "", kind or "pat"))


def repo_credential_target_any(repo_key: str) -> Any | None:
    return read_one_any_read("managed_repo_credential_target", (repo_key or "",))


def repo_credential_targets_map(repo_keys) -> dict:
    keys = list(dict.fromkeys(str(k) for k in (repo_keys or []) if k))
    if not keys:
        return {}
    out: dict = {}
    for start in range(0, len(keys), _REPO_KEY_QUERY_CHUNK):
        chunk = keys[start:start + _REPO_KEY_QUERY_CHUNK]
        ph = ",".join(["?"] * len(chunk))
        with _any_cursor() as c:
            rows = c.execute(
                "SELECT repo_key, COALESCE(host_user_id,''), COALESCE(bot_token_status,'') "
                f"FROM managed_repos WHERE repo_key IN ({ph})", tuple(chunk),
            ).fetchall() or []
        for r in rows:
            out[str(r[0])] = (str(r[1] or ""), str(r[2] or ""))
    return out


def repo_keys_by_org_scopes(pairs) -> dict:
    remaining = list(dict.fromkeys(
        (str(org_id), str(repo_name))
        for org_id, repo_name in (pairs or ()) if org_id and repo_name))
    out: dict = {}
    if not remaining:
        return out
    with _any_cursor() as c:
        for personal in (False, True):
            if not remaining:
                break
            matched: dict = {}
            for start in range(0, len(remaining), 100):
                chunk = remaining[start:start + 100]
                if personal:
                    clauses = " OR ".join("(m.repo_name=? AND o.id=?)" for _ in chunk)
                    sql = ("SELECT m.repo_key, m.repo_name, o.id FROM managed_repos m"
                           " JOIN organization o ON o.owner_id=m.host_user_id AND o.is_personal=1"
                           f" WHERE {clauses}")
                else:
                    clauses = " OR ".join(
                        "(repo_name=? AND COALESCE(org_id,'')=?)" for _ in chunk)
                    sql = ("SELECT repo_key, repo_name, COALESCE(org_id,'') FROM managed_repos"
                           f" WHERE {clauses}")
                params = tuple(x for org_id, repo_name in chunk for x in (repo_name, org_id))
                for r in c.execute(sql, params).fetchall() or []:
                    if r and r[0] and len(r) >= 3:
                        matched.setdefault((str(r[2] or ""), str(r[1] or "")), str(r[0]))
            still = []
            for org_id, repo_name in remaining:
                rk = matched.get((org_id, repo_name))
                if rk:
                    out[(org_id, repo_name)] = rk
                else:
                    still.append((org_id, repo_name))
            remaining = still
    return out


def record_repo_credential_failure_any(repo_key: str, http_status, reason: str = "") -> Any | None:
    from src.domains.mgmt.user.credential_health import record_repo_use_failure
    return record_repo_use_failure(repo_key, http_status, reason)


def record_repo_credential_success_any(repo_key: str) -> Any | None:
    from src.domains.mgmt.user.credential_health import record_repo_use_success
    return record_repo_use_success(repo_key)


def push_credential_health_any(repo_key: str) -> dict:
    from src.domains.mgmt.user.credential_health import push_credential_health_for_repo
    return push_credential_health_for_repo(repo_key)


def stored_access_token_any(grape_user_id: Any, provider: str) -> str:
    row = read_one_any("ei_stored_access_token", (str(grape_user_id), provider or ""))
    return str(row[0]) if row and row[0] else ""


def oauth_token_status_any(grape_user_id: Any, provider: str) -> tuple | None:
    return read_one_any("ei_oauth_token_status", (str(grape_user_id), provider or ""))


def token_expires_at_any(grape_user_id: Any, provider: str) -> Any | None:
    row = read_one_any("ei_token_expires_at", (str(grape_user_id), provider or ""))
    return row[0] if row else None


def mark_external_identity_expired_any(grape_user_id: Any, provider: str) -> int:
    uid = "" if grape_user_id is None else str(grape_user_id)
    return exec_any("ei_expire_mark", (uid, provider or ""))











_KNOWLEDGE_REF_DELETE_CHUNK = 400


def knowledge_obs_keys_scoped(repo_key: str, scope: str, agent_type: str,
                              issue_num: Any) -> list[str]:
    rows = read_all_any("knowledge_obs_keys_scoped", (repo_key, scope, agent_type, issue_num))
    return [str(r[0]) for r in rows if r and r[0]]


def knowledge_ids_scoped(repo_key: str, scope: str, agent_type: str,
                         issue_num: Any) -> list[int]:
    rows = read_all_any("knowledge_ids_scoped_portable", (repo_key, scope, agent_type, issue_num))
    return [int(r[0]) for r in rows if r and r[0] is not None]


def delete_event_knowledge_any(repo_key: str, scope: str, agent_type: str,
                               issue_num: Any) -> dict[str, int]:
    params = (repo_key, scope, agent_type, issue_num)
    refs_deleted = 0
    with _any_tx() as c:
        c.execute(_any_sql("knowledge_ids_scoped_portable"), params)
        kids = [int(r[0]) for r in (c.fetchall() or []) if r and r[0] is not None]
        for start in range(0, len(kids), _KNOWLEDGE_REF_DELETE_CHUNK):
            chunk = kids[start:start + _KNOWLEDGE_REF_DELETE_CHUNK]
            ph = ",".join(["?"] * len(chunk))
            cur = c.execute(
                f"DELETE FROM scene_knowledge_ref WHERE knowledge_id IN ({ph})",
                tuple(chunk))
            refs_deleted += int(getattr(cur, "rowcount", 0) or 0)
        cur = c.execute(_any_sql("knowledge_delete_scoped"), params)
        rows_deleted = int(getattr(cur, "rowcount", 0) or 0)
    return {"knowledge": len(kids), "refs_deleted": refs_deleted,
            "rows_deleted": rows_deleted}


def account_username_by_id_any(account_id: Any) -> str:
    if not account_id:
        return ""
    row = read_one_any("account_username_by_id", (str(account_id),))
    return str(row[0] or "") if row else ""


def user_account_username_by_id_any(user_id: Any) -> str:
    try:
        uid = int(user_id or 0)
    except (TypeError, ValueError):
        return ""
    if not uid:
        return ""
    row = read_one_any("user_account_username_by_id", (uid,))
    return str(row[0] or "") if row else ""


def account_id_by_username_valid_any(username: str, cursor: Any = None) -> Any | None:
    if not username:
        return None
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("account_id_by_username_valid"), (username,))
        row = c.fetchone()
    return row[0] if row else None


def account_id_by_username_ci_any(username: str, cursor: Any = None) -> Any | None:
    if not username:
        return None
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("account_id_by_username_ci"), (username,))
        row = c.fetchone()
    return row[0] if row else None


def account_id_by_username_first_any(username: str, cursor: Any = None) -> str | None:
    if not username:
        return None
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("account_id_by_username_ci_limit1"), (username,))
        row = c.fetchone()
    if not row or row[0] in (None, ""):
        return None
    return str(row[0])














OUTBOUND_LEDGER_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS outbound_content_ledger (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        provider TEXT DEFAULT '',
        repo_key TEXT DEFAULT '',
        content_type TEXT DEFAULT '',
        content_id TEXT DEFAULT '',
        issue_number TEXT DEFAULT '',
        actor_identity TEXT DEFAULT '',
        origin_channel TEXT DEFAULT 'webhook',
        origin_task TEXT DEFAULT '',
        content_hash TEXT DEFAULT '',
        created_at TEXT DEFAULT '',
        pr_kind TEXT DEFAULT ''
    )
"""


def outbound_ledger_ddl() -> str:
    return OUTBOUND_LEDGER_TABLE_SQL


_outbound_pr_kind_cache: bool | None = None


def _is_outbound_pr_kind_schema_error(exc: Exception) -> bool:
    _msg = str(exc).lower()
    return any(p in _msg for p in (
        "no such column", "has no column named",
        "unknown column", "undefined column",
        "unrecognized token", "syntax error",
    ))


def _outbound_ledger_insert_with_pr_kind(c, values) -> bool:
    global _outbound_pr_kind_cache
    try:
        c.execute(_any_sql("outbound_ledger_insert"), values)
        return True
    except Exception as exc:
        if _is_outbound_pr_kind_schema_error(exc):
            _outbound_pr_kind_cache = False
            log.warning(f"outbound ledger pr_kind column not supported; "
                        f"falling back to legacy: {exc}")
        else:
            _outbound_pr_kind_cache = None
            log.warning(f"outbound ledger insert with pr_kind failed "
                        f"(transient); will re-probe next write: {exc}")
        c.execute(_any_sql("outbound_ledger_insert_legacy"), values[:-1])
        return False


def ensure_outbound_ledger_table() -> None:
    from src.kernel.ddl_safety import ensure_column, table_columns_probe
    with _any_cursor(write=True) as c:
        c.execute(OUTBOUND_LEDGER_TABLE_SQL)
        _cols, _probe_err = table_columns_probe(c, "outbound_content_ledger")
        if _probe_err:
            log.warning(f"outbound ledger column probe failed: {_probe_err}")
        if "pr_kind" not in _cols:
            try:
                ensure_column(c, "outbound_content_ledger", "pr_kind", "TEXT DEFAULT ''")
            except Exception as exc:
                log.warning(f"outbound ledger pr_kind column migration failed: {exc}")
        _cols_after, _ = table_columns_probe(c, "outbound_content_ledger")
        if "pr_kind" not in _cols_after:
            log.warning("outbound ledger pr_kind column still missing after migration; "
                        "legacy-column inserts preserve origin_task")
        try:
            c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_outbound_ledger_cid "
                      "ON outbound_content_ledger (provider, repo_key, content_type, content_id)")
        except Exception as exc:  
            log.debug(f"outbound ledger unique index skipped: {exc}")
        try:
            c.execute("SELECT COUNT(DISTINCT COLUMN_NAME) FROM information_schema.statistics "
                      "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='outbound_content_ledger' "
                      "AND INDEX_NAME='idx_outbound_ledger_cid'")
            _row = c.fetchone()
            _ncols = int(_row[0]) if _row and _row[0] is not None else 0
            if _ncols and _ncols < 4:
                c.execute("DROP INDEX idx_outbound_ledger_cid ON outbound_content_ledger")
                c.execute("CREATE UNIQUE INDEX idx_outbound_ledger_cid "
                          "ON outbound_content_ledger "
                          "(provider, repo_key, content_type, content_id)")
        except Exception as exc:  
            log.debug(f"outbound ledger index migration skipped: {exc}")
        try:
            c.execute("CREATE INDEX IF NOT EXISTS idx_outbound_ledger_hash "
                      "ON outbound_content_ledger (provider, content_hash)")
        except Exception as exc:  
            log.debug(f"outbound ledger hash index skipped: {exc}")
    global _outbound_pr_kind_cache
    _outbound_pr_kind_cache = None


def record_outbound_ledger(provider: str, repo_key: str, content_type: str, content_id: str,
                           issue_number: str = "", actor_identity: str = "",
                           origin_channel: str = "webhook", origin_task: str = "",
                           content_hash: str = "", created_at: str = "",
                           pr_kind: str = "") -> None:
    global _outbound_pr_kind_cache
    _values = (provider, repo_key, content_type, content_id, issue_number, actor_identity,
               origin_channel, origin_task, content_hash, created_at, pr_kind)
    with _any_cursor(write=True) as c:
        if _outbound_pr_kind_cache is True:
            _outbound_ledger_insert_with_pr_kind(c, _values)
            return
        if _outbound_pr_kind_cache is False:
            c.execute(_any_sql("outbound_ledger_insert_legacy"), _values[:-1])
            return
        from src.kernel.ddl_safety import table_columns_probe
        _cols, _err = table_columns_probe(c, "outbound_content_ledger")
        if not _err and "pr_kind" in _cols:
            _outbound_pr_kind_cache = True
            _outbound_ledger_insert_with_pr_kind(c, _values)
            return
        _outbound_pr_kind_cache = False
        if _err:
            log.warning(f"outbound ledger column probe failed; falling back to "
                        f"legacy insert to preserve origin_task: {_err}")
        else:
            log.warning("outbound ledger pr_kind column missing; "
                        "falling back to legacy insert to preserve origin_task")
        c.execute(_any_sql("outbound_ledger_insert_legacy"), _values[:-1])



def plugin_registry_readable() -> bool:
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT 1 FROM grape_t_plugin_registry LIMIT 1")
        c.fetchone()
    return True


def plugin_call_logs_insert(rows: list) -> int:
    from src.domains.mgmt.plugins import audit as _impl

    return _impl.insert_call_logs(rows)


def plugin_call_logs_page(where_sql: str, params: list, limit: int, offset: int) -> tuple:
    from src.domains.mgmt.plugins import audit as _impl

    return _impl.page_call_logs(where_sql, params, limit, offset)


def plugin_call_log_facets(where_sql: str, params: list) -> dict:
    from src.domains.mgmt.plugins import audit as _impl

    return _impl.call_log_facets(where_sql, params)


def plugin_call_logs_aggregate(where_sql: str, params: list, want_last_called: bool) -> list:
    from src.domains.mgmt.plugins import audit as _impl

    return _impl.aggregate_call_logs(where_sql, params, want_last_called)


def plugin_call_log_series(where_sql: str, params: list) -> list:
    from src.domains.mgmt.plugins import audit as _impl

    return _impl.call_log_series_rows(where_sql, params)


def plugin_call_runtime_counts(runtime_id: int, start: str) -> tuple:
    from src.domains.mgmt.plugins import audit as _impl

    return _impl.runtime_call_counts(runtime_id, start)


def plugin_call_logs_cleanup(cutoff: str) -> int:
    from src.domains.mgmt.plugins import audit as _impl

    return _impl.cleanup_call_logs(cutoff)


def plugin_registry_rows() -> list:
    from src.domains.mgmt.plugins import audit as _impl

    return _impl.plugin_registry_rows()


def sandbox_provider_by_id(provider_id: str) -> dict:
    pid = str(provider_id or "").strip()
    if not pid:
        return {}
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT id, platform, endpoint, api_key_enc, runtime_credential_id, "
                  "validation_status, enabled FROM grape_t_sandbox_provider_config "
                  "WHERE id=?", (pid,))
        row = c.fetchone()
    if not row:
        return {}
    return {"provider_id": str(row[0]), "platform": str(row[1] or ""),
            "endpoint": str(row[2] or ""),
            "api_key_present": bool(str(row[3] or "").strip()),
            "runtime_credential_id": int(row[4] or 0),
            "validation_status": str(row[5] or ""),
            "enabled": int(row[6] or 0)}


def sandbox_provider_by_credential(credential_id: int) -> tuple:
    """按 runtime_credential_id 取 (id, api_key_enc, extra_config)；无行返回 ()。"""
    with _any_cursor() as c:
        c.execute("SELECT id, api_key_enc, extra_config FROM grape_t_sandbox_provider_config "
                  "WHERE runtime_credential_id=?", (credential_id,))
        row = c.fetchone()
        return tuple(row) if row else ()


def sandbox_provider_ids_by_credential(credential_id: int) -> list[str]:
    """该凭据关联的 provider id 列表（吊销前的在制动静检查用）。"""
    ids: list[str] = []
    with _any_cursor() as c:
        c.execute("SELECT id FROM grape_t_sandbox_provider_config WHERE runtime_credential_id=?",
                  (credential_id,))
        for r in c.fetchall():
            if str(r[0]) not in ids:
                ids.append(str(r[0]))
        return ids


def sandbox_provider_ids_all() -> list[str]:
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT id FROM grape_t_sandbox_provider_config")
        return [str(r[0]) for r in (c.fetchall() or []) if r[0]]


def sandbox_provider_owner_context(provider_id: str) -> dict:
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT runtime_credential_id, updated_by FROM "
                  "grape_t_sandbox_provider_config WHERE id=?", (str(provider_id),))
        row = c.fetchone()
    if not row:
        return {}
    try:
        _rid = int(row[0] or 0)
    except (TypeError, ValueError):
        _rid = 0
    return {"runtime_credential_id": _rid, "updated_by": str(row[1] or "")}


def sandbox_provider_owner_contexts(provider_ids) -> dict:
    _ids = [str(x) for x in (provider_ids or []) if x]
    if not _ids:
        return {}
    _ph = ",".join("?" * len(_ids))
    with db_registry.cursor_for("mgmt") as c:
        c.execute(f"SELECT id, runtime_credential_id, updated_by FROM "
                  f"grape_t_sandbox_provider_config WHERE id IN ({_ph})", tuple(_ids))
        rows = c.fetchall()
    out: dict = {}
    for row in rows:
        try:
            _rid = int(row[1] or 0)
        except (TypeError, ValueError):
            _rid = 0
        out[str(row[0])] = {"runtime_credential_id": _rid,
                            "updated_by": str(row[2] or "")}
    return out


def sandbox_providers_by_credential(credential_id: int) -> list[tuple]:
    with db_registry.cursor_for("mgmt") as c:
        try:
            c.execute(
                "SELECT id, platform, endpoint, api_key_enc, extra_config, max_sandboxes "
                "FROM grape_t_sandbox_provider_config "
                "WHERE (enabled=1 OR COALESCE(validation_status,'')='pending') "
                "AND (runtime_credential_id=? OR id IN "
                "(SELECT provider_id FROM grape_t_sandbox_provider_workers WHERE credential_id=?))",
                (credential_id, credential_id))
        except Exception:
            c.execute("SELECT id, platform, endpoint, api_key_enc, extra_config, max_sandboxes "
                      "FROM grape_t_sandbox_provider_config "
                      "WHERE (enabled=1 OR COALESCE(validation_status,'')='pending') "
                      "AND runtime_credential_id=?", (credential_id,))
        return [tuple(r) for r in c.fetchall()]


def sandbox_provider_credential_config(credential_id) -> list[tuple]:
    """查启用中的沙箱 provider 配置行（凭据侧列由调用方本域再查）。

    原 SQL 把它和 runtime_credentials LEFT JOIN 在一起（跨库）；凭据侧列由调用方本域再查。
    """
    with _any_cursor() as c:
        c.execute("SELECT id, platform, endpoint, api_key_enc, extra_config, max_sandboxes "
                  "FROM grape_t_sandbox_provider_config "
                  "WHERE enabled=1 AND runtime_credential_id=?", (credential_id,))
        return [tuple(r) for r in c.fetchall()]


def usernames_by_ids(user_ids) -> dict:
    keys = [str(x) for x in (user_ids or []) if str(x or "").strip()]
    if not keys:
        return {}
    ph = ",".join(["?"] * len(keys))
    with db_registry.cursor_for("mgmt") as c:
        c.execute(f"SELECT id, username FROM grape_accounts WHERE id IN ({ph})", tuple(keys))
        return {str(r[0]): (r[1] or "") for r in c.fetchall()}


def nicknames_by_usernames(usernames) -> dict:
    keys = sorted({str(u).strip().lower() for u in (usernames or []) if str(u).strip()})
    if not keys:
        return {}
    
    
    
    from src.kernel import db_registry
    from src.kernel.session_manager import _is_mysql_backend
    _use_lower_col = db_registry.uses_own_dsn("mgmt") or _is_mysql_backend()
    out: dict = {}
    from src.kernel.bulk_read import reader as _reader
    with _reader("mgmt") as c:
        if _use_lower_col:
            ph = ",".join(["?"] * len(keys))
            c.execute(f"SELECT username_lower, nickname FROM grape_accounts "
                      f"WHERE username_lower IN ({ph})", tuple(keys))
            for r in (c.fetchall() or []):
                out[r[0]] = r[1] or ""
            missing = [k for k in keys if k not in out]
        else:
            missing = list(keys)
        if missing:
            ph2 = ",".join(["?"] * len(missing))
            c.execute(f"SELECT LOWER(username), nickname FROM grape_accounts "
                      f"WHERE LOWER(username) IN ({ph2})", tuple(missing))
            for r in (c.fetchall() or []):
                out.setdefault(r[0], r[1] or "")
    return out


def sandbox_provider_credential_ids(provider_ids) -> dict:
    keys = [str(x) for x in (provider_ids or []) if x]
    if not keys:
        return {}
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(f"SELECT id, runtime_credential_id FROM grape_t_sandbox_provider_config "
                  f"WHERE id IN ({ph})", tuple(keys))
        return {r[0]: (r[1] or 0) for r in c.fetchall()}


def sandbox_provider_worker_credential_ids(provider_ids) -> list[int]:
    keys = [str(x) for x in (provider_ids or []) if x]
    if not keys:
        return []
    ph = ",".join(["?"] * len(keys))
    with db_registry.cursor_for("mgmt") as c:
        c.execute(f"SELECT DISTINCT credential_id FROM grape_t_sandbox_provider_workers "
                  f"WHERE provider_id IN ({ph}) AND credential_id>0", tuple(keys))
        return [int(r[0]) for r in (c.fetchall() or []) if r and r[0]]


def runtime_credential_external_references(credential_ids) -> dict:
    ids = sorted({int(x) for x in (credential_ids or []) if str(x or "").strip().isdigit()})
    if not ids:
        return {"install_hosts": [], "install_records": []}
    ph = ",".join(["?"] * len(ids))
    with db_registry.cursor_for("mgmt") as c:
        c.execute(f"SELECT DISTINCT credential_id FROM grape_t_install_hosts "
                  f"WHERE credential_id IN ({ph})", tuple(ids))
        hosts = [int(r[0]) for r in (c.fetchall() or []) if r and r[0]]
        c.execute(f"SELECT DISTINCT credential_id FROM grape_t_install_records "
                  f"WHERE credential_id IN ({ph})", tuple(ids))
        records = [int(r[0]) for r in (c.fetchall() or []) if r and r[0]]
    return {"install_hosts": hosts, "install_records": records}


def sandbox_providers_all() -> list[tuple]:
    """(id, platform, max_sandboxes) —— 全部启用 Provider（看板展示 active/max）。"""
    with _any_cursor() as c:
        c.execute("SELECT id, platform, max_sandboxes FROM grape_t_sandbox_provider_config "
                  "WHERE enabled=1")
        return [tuple(r) for r in c.fetchall()]


def sandbox_provider_id_by_platform(platform: str) -> str:
    name = str(platform or "").strip()
    if not name:
        return ""
    matched = [row for row in sandbox_providers_all()
               if str(row[1] or "").strip() == name]
    return str(matched[0][0]) if len(matched) == 1 else ""


def sandbox_provider_platform(provider_id: str) -> str:
    """provider 的 platform 键（沙箱杀灭时用来查后端工厂）。"""
    with _any_cursor() as c:
        c.execute("SELECT platform FROM grape_t_sandbox_provider_config WHERE id=?", (provider_id,))
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def sandbox_provider_uid(provider_id: str) -> str:
    """provider 的终身稳定键 provider_uid（Issue #5432 生命周期事件跨库对账用）。

    入参是行内 provider_id（A12 主键），只作本行锚定；返回 provider_uid
    （UUIDv4 创建时一次性生成、终身不变）。旧库缺 provider_uid 列时回退空串——
    调用侧按空 uid 落库，不阻断事件采集。
    """
    with _any_cursor() as c:
        try:
            c.execute("SELECT provider_uid FROM grape_t_sandbox_provider_config "
                      "WHERE id=?", (provider_id,))
        except Exception as e:  # noqa: BLE001 - 迁移前旧库缺列，回退空 uid
            _msg = str(e).lower()
            if "unknown column" in _msg or "no such column" in _msg:
                return ""
            log.warning(f"sandbox_provider_uid lookup failed for provider_id={provider_id}: {e}")
            return ""
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def sandbox_provider_credential_id(provider_id: str) -> int:
    """provider 关联的 runtime_credential_id（0 = 未关联）。

    LLM 凭据路由要按 provider 的凭据 scope 决定走仓库级还是用户级凭据。
    """
    with _any_cursor() as c:
        c.execute("SELECT runtime_credential_id FROM grape_t_sandbox_provider_config WHERE id=?",
                  (provider_id,))
        row = c.fetchone()
        return int((row or [0])[0] or 0)


def sandbox_provider_endpoint(provider_id: str) -> str:
    """provider 当前 endpoint（空值不覆盖语义要用它）。"""
    with _any_cursor() as c:
        c.execute("SELECT endpoint FROM grape_t_sandbox_provider_config WHERE id=?", (provider_id,))
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def sandbox_provider_kill_config(provider_id: str) -> dict:
    import json as _json

    with _any_cursor() as c:
        c.execute("SELECT platform, endpoint, api_key_enc, extra_config, id, max_sandboxes "
                  "FROM grape_t_sandbox_provider_config WHERE id=?", (provider_id,))
        row = c.fetchone()
    if not row:
        return {}
    platform, endpoint, api_key_enc, extra_json, pid, max_sandboxes = row
    config_errors: list[str] = []
    api_key = ""
    if api_key_enc:
        try:
            from src.kernel.crypto import decrypt
            api_key = decrypt(api_key_enc)
        except Exception as _de:  
            api_key = ""
            config_errors.append("api_key_decrypt_failed")
            log.warning(f"sandbox_provider_kill_config: decrypt api_key failed for "
                        f"provider_id={provider_id}: {type(_de).__name__}")
    try:
        extra = _json.loads(extra_json) if extra_json else {}
    except Exception as _je:  
        extra = {}
        config_errors.append("extra_config_parse_failed")
        log.warning(f"sandbox_provider_kill_config: parse extra_config failed for "
                    f"provider_id={provider_id}: {type(_je).__name__}")
    return {"platform": str(platform or ""), "endpoint": str(endpoint or ""),
            "api_key": api_key, "extra_config": extra if isinstance(extra, dict) else {},
            "provider_id": str(pid or provider_id),
            "max_sandboxes": max_sandboxes,
            "config_errors": config_errors}


def update_sandbox_provider(provider_id: str, endpoint: str, api_key_enc: str,
                            extra_config: str, updated_by: str) -> int:
    _revalidate = False
    _cred_id = 0
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("SELECT platform, endpoint, api_key_enc, runtime_credential_id "
                  "FROM grape_t_sandbox_provider_config WHERE id=?", (provider_id,))
        _old = c.fetchone()
        c.execute("UPDATE grape_t_sandbox_provider_config SET endpoint=?, api_key_enc=?, "
                  "extra_config=?, updated_by=? WHERE id=?",
                  (endpoint, api_key_enc, extra_config, updated_by, provider_id))
        _changed = int(c.rowcount or 0)
    if _old is not None and _changed:
        _platform = str(_old[0] or "").strip().lower()
        _conn_changed = (str(endpoint or "") != str(_old[1] or "")
                         or str(api_key_enc or "") != str(_old[2] or ""))
        _revalidate = bool(_platform == "devbox" and _conn_changed)
        try:
            _cred_id = int(_old[3] or 0)
        except (TypeError, ValueError):
            _cred_id = 0
    if _revalidate:
        requeue_provider_validation(provider_id, _cred_id, updated_by)
    return _changed


def requeue_provider_validation(provider_id: str, credential_id: int = 0,
                                created_by: str = "") -> dict:
    pid = str(provider_id or "").strip()
    info = {"provider_id": pid, "status": "", "job_id": "", "queued": False,
            "reason": "", "deduplicated": False}
    if not pid:
        info["reason"] = "provider_id_required"
        return info
    from src.domains.mgmt.provider_validation import reset_pending
    try:
        reset_pending(pid)
    except Exception as e:  
        log.error(f"provider revalidate: pending write failed provider={pid}: {e}")
        info["reason"] = "validation_state_write_failed"
        info["error"] = str(e)[:300]
        return info
    from src.domains.mgmt.provider_validation import (
        invalidate_stale_jobs,
        reusable_validation_job,
        validate_cred_payload,
    )
    _payload = validate_cred_payload(pid, int(credential_id or 0))
    _fp = str(_payload.get("config_fingerprint") or "")
    info["status"] = "pending"
    
    
    try:
        invalidate_stale_jobs(pid, _fp)
    except Exception as e:  
        log.warning(f"provider revalidate: stale job invalidation failed provider={pid}: {e}")
    _job_id = ""
    try:
        _job_id = reusable_validation_job(pid, _fp)
    except Exception as e:  
        log.warning(f"provider revalidate: dedupe read failed provider={pid}: {e}")
        _job_id = ""
    if _job_id:
        info.update({"queued": True, "job_id": _job_id,
                     "reason": "already_queued", "deduplicated": True})
        return info
    try:
        info["job_id"] = enqueue_sandbox_worker_job(
            pid, "validate_cred", created_by=str(created_by or "")[:64],
            payload=_payload)
        info["queued"] = True
        info["reason"] = "queued"
    except Exception as e:  
        
        
        log.error(f"provider revalidate: validate_cred enqueue failed provider={pid}: {e}")
        info["reason"] = "enqueue_failed"
        info["error"] = str(e)[:300]
    return info


def insert_sandbox_provider(provider_id: str, platform: str, endpoint: str, api_key_enc: str,
                            extra_config: str, enabled: int, max_sandboxes: int,
                            updated_by: str, runtime_credential_id: int) -> int:
    with _any_cursor(write=True) as c:
        c.execute("INSERT INTO grape_t_sandbox_provider_config (id, platform, endpoint, api_key_enc, "
                  "extra_config, enabled, max_sandboxes, updated_by, runtime_credential_id) "
                  "VALUES (?,?,?,?,?,?,?,?,?)",
                  (provider_id, platform, endpoint, api_key_enc, extra_config, enabled,
                   max_sandboxes, updated_by, runtime_credential_id))
        return int(c.rowcount or 0)


def sandbox_template_id(provider_id: str, template_id: str) -> str:
    """(provider, template_id) 对应的行 id；不存在返回空串。"""
    with _any_cursor() as c:
        c.execute("SELECT id FROM grape_t_sandbox_templates WHERE provider_id=? AND template_id=?",
                  (provider_id, template_id))
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def insert_sandbox_template(row_id: str, name: str, provider_id: str, template_id: str,
                            alias: str, description: str, enabled: int,
                            created_by: str, now_iso: str,
                            review_status: str = "published",
                            source_status: str = "unknown",
                            source: str = "manual",
                            visibility: str = "global",
                            template_uid: str = "") -> int:
    with _any_cursor(write=True) as c:
        c.execute("INSERT INTO grape_t_sandbox_templates (id, name, provider_id, template_id, alias, "
                  "description, enabled, source, review_status, visibility, source_status, "
                  "template_uid, created_by, created_at, updated_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (row_id, name, provider_id, template_id, alias, description, enabled,
                   source, review_status, visibility, source_status, template_uid or None,
                   created_by, now_iso, now_iso))
        return int(c.rowcount or 0)


def update_sandbox_template_scan(provider_id: str, template_id: str, *, name: str = "",
                                 description: str = "", now: str = "",
                                 probe_done: bool = False, probe_ok: bool = False,
                                 probe_status: str = "", engines=None,
                                 probe_error: str = "",
                                 source_error: str = "",
                                 source: str = "", visibility: str = "") -> str:
    import json
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("SELECT id FROM grape_t_sandbox_templates WHERE provider_id=? AND template_id=?",
                  (provider_id, template_id))
        row = c.fetchone()
        if not row:
            return ""
        rid = row[0]
        c.execute(
            "UPDATE grape_t_sandbox_templates SET "
            "name=CASE WHEN name='' THEN ? ELSE name END, "
            "alias=CASE WHEN alias='' THEN ? ELSE alias END, "
            "description=CASE WHEN ?!='' THEN ? ELSE description END, "
            "source=CASE WHEN ?!='' THEN ? ELSE source END, "
            "visibility=CASE WHEN ?!='' THEN ? ELSE visibility END, "
            "source_status='ready', last_seen_at=?, source_checked_at=?, missing_since='', "
            "last_check_at=?, last_check_status=?, last_check_error=?, updated_at=? "
            "WHERE id=?",
            (name or template_id, name or "", description, description,
             source, source, visibility, visibility,
             now, now, now,
             "failed" if source_error else "ok", (source_error or "")[:500], now, rid))
        if probe_done:
            _probe_status = (probe_status or "").strip().lower() or (
                "ok" if probe_ok else "failed")
            c.execute(
                "UPDATE grape_t_sandbox_templates SET probe_status=?, probe_error=?, "
                "engines=?, last_probe_at=?, last_check_at=?, updated_at=? WHERE id=?",
                (_probe_status, (probe_error or "")[:500],
                 json.dumps(list(engines or []), ensure_ascii=False),
                 now, now, now, rid))
        return str(rid)


def sandbox_template_row(provider_id: str, template_id: str) -> tuple:
    """(id, enabled) —— 探测上报要按启用态决定 binding 走向。"""
    with _any_cursor() as c:
        c.execute("SELECT id, enabled FROM grape_t_sandbox_templates "
                  "WHERE provider_id=? AND template_id=?", (provider_id, template_id))
        row = c.fetchone()
        return tuple(row) if row else ()


def sandbox_templates_for_backfill() -> list[tuple]:
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT provider_id, template_id, name FROM grape_t_sandbox_templates")
        return [tuple(r) for r in (c.fetchall() or [])]


def sandbox_template_ready(provider_id: str, engine_type: str = "",
                           template_id: str = "") -> tuple:
    _pid = str(provider_id or "").strip()
    _tid = str(template_id or "").strip()
    _engine = str(engine_type or "").strip()
    if not _pid or not _tid:
        return (True, "no_template_scope")
    try:
        with db_registry.cursor_for("mgmt") as c:
            try:
                c.execute("SELECT id, enabled, COALESCE(last_check_status,''), "
                          "COALESCE(missing_since,'') FROM grape_t_sandbox_templates "
                          "WHERE provider_id=? AND template_id=?", (_pid, _tid))
                row = c.fetchone()
            except Exception:
                c.execute("SELECT id, enabled, COALESCE(last_check_status,'') "
                          "FROM grape_t_sandbox_templates "
                          "WHERE provider_id=? AND template_id=?", (_pid, _tid))
                _r = c.fetchone()
                row = (_r[0], _r[1], _r[2], "") if _r else None
            if not row:
                return (False, "template_not_registered")
            _row_id, _enabled, _status, _missing = (
                str(row[0] or ""), row[1], str(row[2] or "").lower(), str(row[3] or ""))
            if not int(_enabled or 0):
                return (False, "template_disabled")
            if _status not in ("", "ok", "ready"):
                return (False, f"template_{_status or 'unverified'}")
            if _missing:
                return (False, "template_missing")
            try:
                c.execute("SELECT template_id, status FROM grape_t_engine_template_binding "
                          "WHERE provider_id=? AND engine_type=?", (_pid, _engine))
                _bindings = c.fetchall() or []
            except Exception as _be:
                _bindings = []
                log.warning(f"sandbox_template_ready: binding probe failed "
                            f"(provider={_pid} engine={_engine or '-'}): {_be}")
            if _bindings:
                _active = [b for b in _bindings
                           if str(b[1] or "").strip().lower() in (
                               "active", "enabled", "1", "detected", "manual")]
                if not any(str(b[0] or "") == _row_id for b in _active):
                    return (False, "binding_disabled")
            return (True, "ready")
    except Exception as e:
        log.warning(f"sandbox_template_ready probe failed "
                    f"(provider={_pid} template={_tid}): {e}")
        return (True, "probe_failed")


def sandbox_template_unavailable(provider_id: str, template_id: str, error: str = "") -> int:
    from datetime import datetime, timezone
    _pid = str(provider_id or "").strip()
    _tid = str(template_id or "").strip()
    if not _pid or not _tid:
        return 0
    _now = datetime.now(timezone.utc).isoformat()
    _n = 0
    try:
        with db_registry.cursor_for("mgmt", write=True) as c:
            _row = None
            try:
                c.execute("SELECT id FROM grape_t_sandbox_templates "
                          "WHERE provider_id=%s AND template_id=%s", (_pid, _tid))
                _row = c.fetchone()
            except Exception:
                _row = None
            try:
                c.execute(
                    "UPDATE grape_t_sandbox_templates SET enabled=0, "
                    "last_check_status='not_found', last_check_error=%s, "
                    "last_check_at=%s, missing_since=%s, updated_at=%s "
                    "WHERE provider_id=%s AND template_id=%s",
                    (str(error or "template not found on platform")[:500], _now, _now,
                     _now, _pid, _tid))
            except Exception:
                c.execute(
                    "UPDATE grape_t_sandbox_templates SET enabled=0, "
                    "last_check_status='not_found', last_check_error=%s, "
                    "last_check_at=%s, updated_at=%s "
                    "WHERE provider_id=%s AND template_id=%s",
                    (str(error or "template not found on platform")[:500], _now, _now,
                     _pid, _tid))
            _n += int(c.rowcount or 0)
            if _row and _row[0]:
                c.execute(
                    "UPDATE grape_t_engine_template_binding SET status='disabled', "
                    "updated_at=%s WHERE provider_id=%s AND template_id=%s "
                    "AND status<>'disabled'", (_now, _pid, str(_row[0])))
                _n += int(c.rowcount or 0)
    except Exception as e:
        log.warning(f"sandbox_template_unavailable converge failed "
                    f"(provider={_pid} template={_tid}): {e}")
        return 0
    log.warning(f"sandbox_template_unavailable: provider={_pid} template={_tid} "
                f"rows={_n} error={(str(error or ''))[:200]}")
    return _n


def engine_provider_template(runtime_id) -> tuple:
    from src.domains.contracts.sandbox_jobs_contract import engine_provider_template as _impl

    return tuple(_impl(runtime_id) or ("", "", ""))


def sandbox_template_candidates(engine_like: str) -> list[tuple]:
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT template_id, provider_id, engines, updated_at FROM grape_t_sandbox_templates "
                  "WHERE engines LIKE %s AND enabled=1 AND last_check_status='ok'",
                  (engine_like,))
        return [tuple(r) for r in c.fetchall()]


def channel_access_token(grape_user_id: str, provider: str) -> str:
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT access_token FROM external_identities "
                  "WHERE grape_user_id=%s AND provider=%s AND status IN (1,4) LIMIT 1",
                  (str(grape_user_id), provider))
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def egress_policy_for_skill(skill_name: str) -> str:
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT policy FROM grape_t_egress_admin_policy WHERE skill_name=%s "
                  "ORDER BY skill_scope DESC LIMIT 1", (skill_name,))
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def egress_admin_exceptions() -> list[tuple]:
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT host, host_type, ports, methods, scope, scope_target, skill_digest "
                  "FROM grape_t_egress_admin_exception "
                  "WHERE is_active=1 AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP)")
        return [tuple(r) for r in c.fetchall()]


def egress_policy_global() -> str:
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT policy FROM grape_t_egress_admin_policy WHERE skill_name='*' LIMIT 1")
        row = c.fetchone()
        return str(row[0] or "") if row else ""



def upsert_task_proxy_token(row_id: str, task_id: str, token_hash: str, backend_name: str,
                            expires_at: str) -> int:
    with db_registry.cursor("mgmt") as c:
        c.execute("REPLACE INTO grape_t_task_proxy_tokens "
                  "(id, task_id, token_hash, backend_name, expires_at) VALUES (%s,%s,%s,%s,%s)",
                  (row_id, task_id, token_hash, backend_name, expires_at))
        return int(c.rowcount or 0)


def task_proxy_token_row(token_hash: str) -> tuple:
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT task_id, backend_name, expires_at FROM grape_t_task_proxy_tokens "
                  "WHERE token_hash=%s", (token_hash,))
        row = c.fetchone()
        return tuple(row) if row else ()


def _exec_llm_cred_row(sql: str, args: tuple) -> tuple:
    if db_registry.uses_own_dsn("mgmt"):
        with db_registry.cursor("mgmt") as c:
            c.execute(sql, args)
            row = c.fetchone()
            return tuple(row) if row else ()
    from src.kernel.session_manager import _is_mysql_backend

    if not _is_mysql_backend():
        
        
        
        if any(sql[i + 1 : i + 2] != "s" for i, ch in enumerate(sql) if ch == "%"):
            raise ValueError(
                "_exec_llm_cred_row: SQL contains a literal '%' outside '%s' "
                "placeholders; naive dialect translation is unsafe for this query")

    with db_registry.cursor_for("mgmt") as c:
        c.execute(sql if _is_mysql_backend() else sql.replace("%s", "?"), args)
        row = c.fetchone()
        return tuple(row) if row else ()


def repo_llm_credential_row(repo_key: str, engine_type: str) -> tuple:
    return _exec_llm_cred_row(
        "SELECT provider, api_key_enc, base_url, model FROM grape_t_repo_llm_credentials "
        "WHERE repo_key=%s AND engine_type=%s AND enabled=1 LIMIT 1",
        (repo_key, engine_type))


def user_llm_credential_row(user_id, engine_type: str = "common", any_user: bool = False) -> tuple:
    if any_user:
        sql = ("SELECT provider, api_key_enc, base_url, model FROM grape_t_user_llm_credentials "
               "WHERE engine_type=%s AND enabled=1 LIMIT 1")
        args = (engine_type,)
    else:
        sql = ("SELECT provider, api_key_enc, base_url, model FROM grape_t_user_llm_credentials "
               "WHERE user_id=%s AND engine_type=%s AND enabled=1 LIMIT 1")
        args = (user_id, engine_type)
    return _exec_llm_cred_row(sql, args)


def system_llm_credential_row(engine_type: str = "common") -> tuple:
    return _exec_llm_cred_row(
        "SELECT provider, api_key_enc, base_url, model FROM grape_t_system_llm_credentials "
        "WHERE engine_type=%s AND enabled=1 LIMIT 1",
        (engine_type,))


def system_llm_configured_engine_types() -> set:
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT DISTINCT engine_type FROM grape_t_system_llm_credentials "
                  "WHERE enabled=1")
        return {str(r[0] or "").strip() for r in (c.fetchall() or []) if r}


def list_system_llm_credentials() -> list[dict]:
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT id, engine_type, provider, api_key_enc, base_url, model, enabled, "
                  "created_by, updated_by, created_at, updated_at "
                  "FROM grape_t_system_llm_credentials ORDER BY engine_type")
        rows = c.fetchall()
    return [
        {"id": r[0], "engine_type": r[1], "provider": r[2], "has_key": bool(r[3]),
         "base_url": r[4], "model": r[5], "enabled": bool(r[6]),
         "created_by": r[7], "updated_by": r[8], "created_at": r[9], "updated_at": r[10]}
        for r in rows
    ]


def engine_sandbox_whitelist_rows(backend_name: str) -> list[tuple]:
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT id, backend_name, domain, method, path_prefix, scheme, port "
                  "FROM grape_t_engine_sandbox_whitelist WHERE backend_name=%s", (backend_name,))
        return [tuple(r) for r in c.fetchall()]


def purge_task_proxy_tokens(task_id: str) -> int:
    with db_registry.cursor("mgmt") as c:
        c.execute("DELETE FROM grape_t_task_proxy_tokens WHERE task_id=%s", (task_id,))
        return int(c.rowcount or 0)



def active_account_id_by_username(username: str) -> str:
    """status=1 的账号 id（D105 后 id 域为 UUID 字符串，按字符串返回）；无行返回空串。

    [D105 修复 2026-12-02] 原实现 `int((row or [0])[0] or 0)` 在 uuid 主键下抛
    ValueError("invalid literal for int()")——whoami（routes/runtime.py:755）的
    owner 解析每次都走 except，控制台日志被 "owner id resolution failed" 刷屏。
    调用方（runtime.py:752）只做 `or None` 真值判定 + `str()` 落 owner_id，空串
    语义与原 0 哨兵等价。
    """
    with _any_cursor() as c:
        c.execute("SELECT id FROM grape_accounts WHERE username=? AND status=1 LIMIT 1", (username,))
        row = c.fetchone()
        _id = (row or [None])[0]
        return str(_id) if _id not in (None, "") else ""


def sandbox_provider_owned_by(provider_id: str, credential_id: int) -> bool:
    """provider 是否属于该凭据（worker 上报越权校验）。"""
    with _any_cursor() as c:
        c.execute("SELECT 1 FROM grape_t_sandbox_provider_config "
                  "WHERE id=? AND runtime_credential_id=?", (provider_id, credential_id))
        return c.fetchone() is not None


def sandbox_provider_capacity_config(provider_id: str) -> dict:
    pid = str(provider_id or "").strip()
    if not pid:
        return {"max": 0, "enabled": False, "configured": False}
    with _any_cursor() as c:
        c.execute("SELECT max_sandboxes, enabled FROM grape_t_sandbox_provider_config "
                  "WHERE id=?", (pid,))
        row = c.fetchone()
    if not row:
        return {"max": 0, "enabled": False, "configured": False}
    return {"max": int((row[0] if row[0] is not None else 0) or 0),
            "enabled": bool(row[1] if row[1] is not None else 1),
            "configured": True}


def sandbox_provider_max_sandboxes(provider_id: str) -> int:
    cfg = sandbox_provider_capacity_config(provider_id)
    return int(cfg["max"]) if cfg["enabled"] else 0


def sandbox_provider_capacity_rows(provider_ids=None) -> list[tuple]:
    keys = [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    with _any_cursor() as c:
        if keys:
            ph = ",".join(["?"] * len(keys))
            c.execute("SELECT id, platform, max_sandboxes FROM grape_t_sandbox_provider_config "
                      f"WHERE enabled=1 AND id IN ({ph})", tuple(keys))
        else:
            c.execute("SELECT id, platform, max_sandboxes FROM grape_t_sandbox_provider_config "
                      "WHERE enabled=1 ORDER BY platform, id")
        return [(r[0], r[1] or "", int(r[2] or 0)) for r in (c.fetchall() or [])]


def sandbox_provider_validation_states(provider_ids) -> dict:
    from src.domains.mgmt.provider_validation import read_states
    return read_states(provider_ids)


def sandbox_templates_for_engine(engine_like: str) -> list[tuple]:
    """查引擎可用的沙箱模板（按优先级排序）。

    原 SQL 在库里用 ORDER BY CASE provider ... 做优先级排序（依赖调用方传入的
    platform 顺序）。跨库后排序挪到调用方 Python 侧做，这里只取候选集。
    平台名由调用方经 ``sandbox_provider_platform(provider_id)`` 解析。
    """
    with _any_cursor() as c:
        c.execute("SELECT template_id, provider_id, engines, updated_at FROM grape_t_sandbox_templates "
                  "WHERE engines LIKE ? AND enabled=1 AND last_check_status='ok'",
                  (engine_like,))
        return [tuple(r) for r in c.fetchall()]


def sandbox_template_provider_of(template_id: str) -> tuple:
    """template_id → (template_id, provider_id)，执行链解析模板归属用。"""
    with _any_cursor() as c:
        c.execute("SELECT template_id, provider_id FROM grape_t_sandbox_templates WHERE template_id=?",
                  (template_id,))
        row = c.fetchone()
        return tuple(row) if row else ()


def template_policy_for_scope(scope: str):
    from src.domains.mgmt.template_policy import policy_for_scope as _impl

    return _impl(scope)


def engine_sandbox_mode(runtime_id, engine_name: str) -> tuple:
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT sandbox_mode, degrade_policy FROM grape_t_engine_sandbox_config "
                  "WHERE runtime_id=%s AND engine_name=%s", (runtime_id, engine_name))
        row = c.fetchone()
        return tuple(row) if row else ()


def engine_sandbox_provider_of(runtime_id, engine_name: str, allowed_providers) -> str:
    keys = [str(x) for x in (allowed_providers or []) if x]
    if not keys:
        return ""
    ph = ",".join(["%s"] * len(keys))
    with db_registry.cursor("mgmt") as c:
        c.execute(f"SELECT pc.platform FROM grape_t_engine_template_binding b "
                  f"JOIN grape_t_sandbox_provider_config pc ON pc.id = b.provider_id "
                  f"WHERE b.engine_type=%s AND pc.enabled=1 AND pc.platform IN ({ph}) LIMIT 1",
                  (engine_name, *keys))
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def any_engine_sandbox_provider(allowed_providers) -> str:
    keys = [str(x) for x in (allowed_providers or []) if x]
    if not keys:
        return ""
    ph = ",".join(["%s"] * len(keys))
    with db_registry.cursor("mgmt") as c:
        c.execute(f"SELECT platform FROM grape_t_sandbox_provider_config "
                  f"WHERE enabled=1 AND platform IN ({ph}) LIMIT 2", tuple(keys))
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def engine_sandbox_paths_of(backend_name: str) -> list[tuple]:
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT path, access FROM grape_t_engine_sandbox_paths WHERE backend_name=%s",
                  (backend_name,))
        return [tuple(r) for r in c.fetchall()]


def engine_sandbox_toggles() -> list[tuple]:
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT engine_type, sandbox_on FROM grape_t_engine_sandbox_toggle")
        return [tuple(r) for r in c.fetchall()]


def engine_sandbox_whitelist_domains(backend_name: str) -> list[str]:
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT DISTINCT domain FROM grape_t_engine_sandbox_whitelist WHERE backend_name=%s",
                  (backend_name,))
        return [str(r[0]) for r in c.fetchall()]


def count_engine_sandbox_whitelist() -> int:
    with db_registry.cursor("mgmt") as c:
        c.execute("SELECT COUNT(*) FROM grape_t_engine_sandbox_whitelist")
        return int((c.fetchone() or [0])[0] or 0)


def disable_sandbox_template_bindings(provider_id: str, template_db_id, now_iso: str) -> int:
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("UPDATE grape_t_engine_template_binding SET status='disabled', updated_at=? "
                  "WHERE provider_id=? AND template_id=? AND status IN ('detected', '')",
                  (now_iso, provider_id, template_db_id))
        return int(c.rowcount or 0)






def count_manual_sandbox_bindings(provider_id: str, engine_type: str) -> int:
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT COUNT(*) FROM grape_t_engine_template_binding "
                  "WHERE provider_id=? AND engine_type=? "
                  "AND status NOT IN ('detected', '', 'disabled')",
                  (provider_id, engine_type))
        return int((c.fetchone() or [0])[0] or 0)






def reassign_runtime_binding(ids, keep_id: str) -> int:
    keys = [i for i in (ids or []) if i]
    if not keys:
        return 0
    ph = ",".join(["%s"] * len(keys))
    with db_registry.cursor("mgmt") as c:
        c.execute(f"UPDATE devops_agent_runtime_binding SET runtime_id=%s WHERE runtime_id IN ({ph})",
                  (keep_id, *keys))
        return int(c.rowcount or 0)


def purge_runtime_binding(ids) -> int:
    keys = [i for i in (ids or []) if i]
    if not keys:
        return 0
    ph = ",".join(["%s"] * len(keys))
    with db_registry.cursor("mgmt") as c:
        c.execute(f"DELETE FROM devops_agent_runtime_binding WHERE runtime_id IN ({ph})", tuple(keys))
        return int(c.rowcount or 0)


def purge_outbound_ledger_before(cutoff: str) -> int:
    return exec_any("outbound_ledger_purge_before", (cutoff,))


def delete_outbound_ledger_by_cid(provider: str, repo_key: str, content_type: str,
                                  content_id: str) -> int:
    return exec_any("outbound_ledger_delete_by_cid",
                    (provider, repo_key, content_type, content_id))


def outbound_ledger_has_edit(provider: str, repo_key: str, content_type: str,
                             content_id: str, content_hash: str) -> bool:
    row = read_one_any("outbound_ledger_exists_edit",
                       (provider, repo_key, content_type, content_id, content_hash))
    return bool(row)


def outbound_ledger_has_within(provider: str, repo_key: str, content_type: str,
                               content_id: str, cutoff: str) -> bool:
    row = read_one_any("outbound_ledger_exists_within",
                       (provider, repo_key, content_type, content_id, cutoff))
    return bool(row)


def outbound_ledger_has_id(provider: str, repo_key: str, content_type: str,
                           content_id: str) -> bool:
    row = read_one_any("outbound_ledger_exists_id",
                       (provider, repo_key, content_type, content_id))
    return bool(row)


def outbound_ledger_origin_task(provider: str, repo_key: str, content_type: str,
                                content_id: str) -> str:
    row = read_one_any("outbound_ledger_origin_task",
                       (provider, repo_key, content_type, content_id))
    if not row:
        return ""
    return str(row[0] or "")


def outbound_ledger_pr_kind(provider: str, repo_key: str, content_type: str,
                            content_id: str) -> str:
    row = read_one_any("outbound_ledger_pr_kind",
                       (provider, repo_key, content_type, content_id))
    if not row:
        return ""
    return str(row[0] or "")


def outbound_ledger_merge_gate_source(provider: str, repo_key: str,
                                      origin_task: str, base_ref: str) -> bool:
    row = read_one_any("outbound_ledger_merge_gate_source",
                       (provider, repo_key, origin_task, base_ref))
    return bool(row)


def outbound_ledger_session_touched_pr(provider: str, repo_key: str, origin_task: str,
                                       pr_number: str) -> bool:
    row = read_one_any("outbound_ledger_session_touched_pr",
                       (provider, repo_key, origin_task, pr_number, pr_number))
    return bool(row)


def outbound_ledger_row_by_hash(provider: str, content_hash: str, repo_key: str):
    return read_one_any("outbound_ledger_row_by_hash", (provider, content_hash, repo_key))











def write_back_feishu_identity(user_id: Any, open_id: str, feishu_name: str = "",
                               app_id: str = "") -> None:
    with _any_tx() as c:
        c.execute(_any_sql("um_insert_ignore_user"), (user_id,))
        c.execute(_any_sql("um_set_feishu_by_user"),
                  (open_id, feishu_name, app_id, user_id))


def feishu_open_id_by_user(user_id: Any) -> str:
    row = read_one_any("um_feishu_open_id_by_user", (user_id,))
    return str(row[0] or "") if row else ""


def user_mapping_row_by_open_id(open_id: str) -> tuple | None:
    row = read_one_any("um_row_by_feishu_open_id", (open_id,))
    return tuple(row) if row else None


def feishu_open_id_by_platform_column(column: str, login: str) -> str:
    name = _UM_OPENID_COLUMN_QUERIES.get(column or "")
    if name is None:
        log.debug(f"feishu_open_id_by_platform_column: column not registered ({column!r})")
        return ""
    try:
        row = read_one_any(name, (login,))
    except Exception as exc:  
        log.debug(f"feishu_open_id_by_platform_column: query failed ({name}): {exc}")
        return ""
    return str(row[0] or "") if row else ""


def feishu_name_by_platform_column(column: str, login: str) -> str:
    name = _UM_FEISHU_NAME_COLUMN_QUERIES.get(column or "")
    if name is None:
        log.debug(f"feishu_name_by_platform_column: column not registered ({column!r})")
        return ""
    try:
        row = read_one_any(name, (login,))
    except Exception as exc:  
        log.debug(f"feishu_name_by_platform_column: query failed ({name}): {exc}")
        return ""
    return str(row[0] or "") if row else ""


def clear_feishu_by_app(app_id: str, updated_at: str = "") -> int:
    if not app_id:
        return 0
    from datetime import datetime

    return exec_any("um_clear_feishu_by_app",
                    (updated_at or datetime.now().isoformat(), app_id))


def clear_feishu_by_user(user_id: Any, updated_at: str = "") -> int:
    if not user_id:
        return 0
    from datetime import datetime

    return exec_any("um_clear_feishu_by_user",
                    (updated_at or datetime.now().isoformat(), user_id))


def set_gitcode_nickname_any(user_id: Any, nickname: str = "") -> None:
    with _any_tx() as c:
        c.execute(_any_sql("um_insert_ignore_user"), (user_id,))
        c.execute(_any_sql("um_set_nickname_by_user"), (nickname or "", user_id))










def scene_nodes_any(repo_key: str, scene_id: str) -> Any | None:
    row = read_one_any("scene_nodes_by_repo_scene", (repo_key, scene_id))
    return row[0] if row else None


def scene_nodes_row_by_id_any(row_id: int, cursor: Any = None) -> Any | None:
    with _same_domain_read_cursor(cursor) as c:
        c.execute(_any_sql("scene_nodes_by_id"), (row_id,))
        return c.fetchone()


def scene_nodes_write_by_id(nodes_json: str, now_iso: str, row_id: int,
                            cursor: Any = None) -> int:
    with _same_domain_write_cursor(cursor) as c:
        cur = c.execute(_any_sql("scene_nodes_write_by_id"), (nodes_json, now_iso, row_id))
        changed = int(getattr(cur, "rowcount", 0) or 0)
        
        
        
        if changed:
            try:
                from src.domains.mgmt.pipeline_config import invalidate_scene_cache
                invalidate_scene_cache()
            except Exception as exc:  
                log.warning("scene_nodes_write_by_id invalidate_scene_cache failed: %s", exc)
        return changed


def list_pr_subscription_scenes_any(repo_key: str) -> list[tuple]:
    return [tuple(r) for r in read_all_any("pr_subscription_scenes", (repo_key,))]


def scene_active_nodes_any(repo_key: str, scene_id: str) -> Any | None:
    return read_one_any("scene_active_nodes_by_repo_scene", (repo_key, scene_id))


def scene_linked_repos_any(scene_id: str, repo_key: str) -> Any | None:
    return read_one_any("scene_linked_repos", (scene_id, repo_key))


def scene_linked_repos_rows_any(repo_key: str) -> list[Any]:
    return list(read_all_any("scene_linked_repos_by_repo", (repo_key,)))


def scene_id_exists_any(scene_id: str, repo_key: str) -> str:
    row = read_one_any("scene_id_active_by_repo_scene", (scene_id, repo_key))
    return str(row[0] or "") if row else ""


def scene_created_by_any(scene_id: str, repo_key: str = "") -> str:
    if not scene_id:
        return ""
    for _key, _params in (("scene_created_by_by_repo", (scene_id, repo_key or "")),
                          ("scene_created_by_generic", (scene_id,))):
        try:
            row = read_one_any(_key, _params)
        except Exception:
            row = None
        if row and row[0]:
            return str(row[0])
    return ""


def scene_owner_uid_any(scene_id: str, repo_key: str = "") -> str:
    if not scene_id:
        return ""
    for _key, _params in (("scene_owner_uid_by_repo", (scene_id, repo_key or "")),
                          ("scene_owner_uid_generic", (scene_id,))):
        try:
            row = read_one_any(_key, _params)
        except Exception:
            row = None
        if row and row[0]:
            from src.kernel.user_ids import has_user_id
            if has_user_id(row[0]):
                return str(row[0]).strip()
    return ""


def scene_active_flags_any(scene_id: str, repo_key: str) -> list[Any]:
    return list(read_all_any("scene_active_flags", (scene_id, repo_key or "")))


def count_active_scenes_any(repo_key: str) -> int:
    row = read_one_any("scene_active_count_by_repo", (repo_key,))
    return int(row[0] or 0) if row else 0


def set_scene_deploy_url_any(deploy_url: str, scene_id: str, repo_key: str) -> int:
    return exec_any("scene_deploy_url_set", (deploy_url, scene_id, repo_key))


def repo_bot_username_any(repo_key: str) -> str:
    row = read_one_any("repo_bot_username", (repo_key,))
    return str(row[0] or "") if row else ""


def repo_org_id_any(repo_key: str) -> Any:
    row = read_one_any("repo_org_id", (repo_key,))
    return row[0] if row else None


def set_repo_deploy_url_any(deploy_url: str, repo_key: str) -> int:
    return exec_any("repo_deploy_url_set", (deploy_url, repo_key))









def repo_bound_scene_rows_any() -> list[tuple]:
    return [tuple(r) for r in read_all_any("repo_bound_scene_rows", ())]


def scene_active_official_id_by_name_any(scene_name: str) -> str:
    row = read_one_any("scene_active_official_id_by_name", (scene_name,))
    return str(row[0] or "") if row else ""


def scene_copy_id_by_market_any(market_scene_id, repo_key: str) -> str:
    row = read_one_any("scene_copy_by_market_id", (market_scene_id, repo_key))
    return str(row[0] or "") if row else ""


def set_repo_dev_scene_cas_any(repo_key: str, old_scene: str, new_scene: str) -> int:
    return exec_any("repo_dev_scene_set_cas", (new_scene, repo_key, old_scene))









def official_scene_id_any(scene_name: str) -> Any | None:
    row = read_one_any("scene_official_id_by_name", (scene_name,))
    return row[0] if row else None


def official_scene_row_any(scene_name: str) -> Any | None:
    return read_one_any("scene_official_row_by_name", (scene_name,))


def list_official_scene_ids_names_any() -> list[Any]:
    return read_all_any("scene_official_id_names", ())


def count_featured_official_scenes_any() -> int:
    row = read_one_any("scene_featured_official_count", ())
    return int(row[0] or 0) if row else 0


def mark_default_featured_any(names: list[str]) -> int:
    clean = [str(n) for n in (names or []) if str(n or "").strip()]
    if not clean:
        return 0
    placeholders = ",".join("?" * len(clean))
    sql = (f"UPDATE scene_market SET is_featured=1, updated_at=datetime('now') "
           f"WHERE name IN ({placeholders}) AND source='official' AND is_active=1")
    with _any_tx() as c:
        c.execute(sql, tuple(clean))
        return int(getattr(c, "rowcount", 0) or 0)


def count_unresolved_scene_skill_ref(scene_id: int) -> int:
    with _any_cursor() as c:
        row = c.execute(
            "SELECT COUNT(*) FROM scene_skill_ref "
            "WHERE scene_id=? AND (skill_id IS NULL OR skill_id<=0)",
            (int(scene_id),)).fetchone()
    return int(row[0]) if row else 0


def replace_scene_skill_ref_any(scene_id: int, refs: list[dict[str, Any]]) -> dict[str, int]:
    with _any_tx() as c:
        c.execute("DELETE FROM scene_skill_ref WHERE scene_id=?", (int(scene_id),))
        deleted = int(getattr(c, "rowcount", 0) or 0)
        inserted = 0
        for r in refs or []:
            c.execute(
                "INSERT OR IGNORE INTO scene_skill_ref (scene_id, skill_id, skill_name) "
                "VALUES (?,?,?)",
                (int(scene_id), int(r.get("skill_id") or 0), str(r.get("skill_name") or "")))
            inserted += int(getattr(c, "rowcount", 0) or 0)
    return {"deleted": deleted, "inserted": inserted}


def upsert_scene_content_any(name: str, fields: dict[str, Any], source: str = "official") -> dict[str, Any]:
    payload = {_SCENE_FIELD_ALIASES.get(k, k): v for k, v in (fields or {}).items()}
    content_hash = payload.get("content_hash") or ""
    cols = [c for c in _SCENE_CONTENT_COLS if c in payload]
    with _any_tx() as c:
        c.execute("SELECT id, version, content_hash, is_active, tags, cat_l1_id, cat_l2_id, "
                  "category_id FROM scene_market WHERE name=? AND source=? LIMIT 1", (name, source))
        row = c.fetchone()
        if row:
            sid, old_version, old_hash, preserved_active, old_tags = (
                int(row[0]), row[1], (row[2] or ""), row[3], (row[4] or ""))
            old_l1, old_l2 = (row[5] if len(row) > 5 else 0), (row[6] if len(row) > 6 else 0)
            old_cat = row[7] if len(row) > 7 else 0
            if old_hash == content_hash:
                
                backfill = _scene_category_backfill_cols(payload, old_cat, old_l1, old_l2)
                if not backfill:
                    return {"action": "skipped", "id": sid, "old_version": old_version}
                sets = ", ".join(f"{col}=?" for col in backfill)
                c.execute(f"UPDATE scene_market SET {sets}, updated_at=datetime('now') "
                          f"WHERE id=?", tuple(payload[col] for col in backfill) + (sid,))
                return {"action": "backfilled", "id": sid, "old_version": old_version,
                        "backfilled": backfill,
                        "changed": int(getattr(c, "rowcount", 0) or 0)}
            if not cols:
                return {"action": "skipped", "id": sid, "old_version": old_version}
            if "tags" in payload:
                
                from src.kernel.tags import encode_tags, merge_tags  
                payload["tags"] = encode_tags(merge_tags(old_tags, payload["tags"]))
            if "cat_l1_id" in payload:
                
                from src.kernel.category import sync_category_target  
                payload["cat_l1_id"], payload["cat_l2_id"] = sync_category_target(
                    payload.get("cat_l1_id"), payload.get("cat_l2_id"), old_l1, old_l2)
                if "cat_l2_id" not in cols:
                    cols.append("cat_l2_id")
            sets = ", ".join(f"{col}=?" for col in cols)
            
            
            active = preserved_active if preserved_active is not None else 1
            c.execute(f"UPDATE scene_market SET {sets}, is_active=?, updated_at=datetime('now') "
                      f"WHERE id=?", tuple(payload[col] for col in cols) + (active, sid))
            return {"action": "updated", "id": sid, "old_version": old_version}

        c.execute(
            "INSERT INTO scene_market "
            "(name, display_name, version, description, market_description, icon, obs_icon_key, "
            "category_id, cat_l1_id, cat_l2_id, is_featured, like_count, source, source_user_id, "
            "recommended_template, nodes_json, onboarding, tags, author, "
            "content_hash, preset_custom_fields, is_active, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,0,0,'official',0,?,?,?,?,?,?,?,1,datetime('now'),datetime('now'))",
            (name, payload.get("display_name", ""), payload.get("version", ""),
             payload.get("description", ""), payload.get("market_description", ""),
             "", "", payload.get("category_id", 0),
             payload.get("cat_l1_id", 0), payload.get("cat_l2_id", 0),
             payload.get("recommended_template", ""), payload.get("nodes_json", ""),
             payload.get("onboarding", ""), payload.get("tags", ""), payload.get("author", ""),
             content_hash, payload.get("preset_custom_fields", "")))
        return {"action": "inserted", "id": int(getattr(c, "lastrowid", 0) or 0),
                "old_version": None}


def set_scene_icon_any(scene_id: int, icon: str, obs_icon_key: str) -> int:
    return exec_any("scene_set_icon_by_id", (icon or "", obs_icon_key or "", int(scene_id)))


def mapping_user_id_by_column(column: str, value: str) -> Any:
    row = read_one_any(_UM_COLUMN_QUERIES[column or ""], (value,))
    return row[0] if row else None


def account_id_by_platform_login(provider: str, login: str) -> Any:
    row = read_one_any("account_id_by_platform_login", (provider, login))
    return row[0] if row else None


def repo_user_id_by_platform_login(provider: str, login: str, repo_key: str,
                                   prefixed_repo_key: str) -> Any:
    row = read_one_any("repo_user_id_by_platform_login",
                       (provider, login, repo_key, prefixed_repo_key))
    return row[0] if row else None


def first_join_user_id_by_repo(repo_key: str, prefixed_repo_key: str) -> Any:
    row = read_one_any("first_join_user_id_by_repo", (repo_key, prefixed_repo_key))
    return row[0] if row else None


def user_repo_keys_by_username(username: str) -> list[str]:
    return [r[0] for r in read_all_any("user_repo_keys_by_username", (username,))]








def mapping_user_id_preferring_account(column: str, value: str) -> Any:
    row = read_one_any(_UM_ACCOUNT_COLUMN_QUERIES[column or ""], (value,))
    return row[0] if row else None


def platform_login_by_user_id_any(user_id: Any) -> str:
    uid = str(user_id or "")
    if uid in ("", "0"):
        return ""
    row = read_one_any("um_platform_login_by_user", (uid,))
    return str(row[0] or "") if row else ""


def platform_login_by_user_id_any_read(user_id: Any) -> str:
    uid = str(user_id or "")
    if uid in ("", "0"):
        return ""
    row = read_one_any_read("um_platform_login_by_user", (uid,))
    return str(row[0] or "") if row else ""


def repo_key_exists_any(repo_key: str) -> str:
    if not repo_key:
        return ""
    row = read_one_any("repo_key_row", (repo_key,))
    return str(row[0] or "") if row else ""










def upsert_attribution_pending(provider: str, platform_login: str, repo_key: str = "") -> None:
    from src.domains.mgmt.user.attribution_pending import (
        upsert_pending as _impl_upsert,
    )

    _impl_upsert(provider, platform_login, repo_key)


def claim_pending_by_login(provider: str, platform_login: str, user_id: Any) -> int:
    from src.domains.mgmt.user.attribution_pending import (
        claim_by_login as _impl_claim,
    )

    return _impl_claim(provider, platform_login, user_id)


def backfill_from_pending(user_id: Any, provider: str, platform_login: str,
                          limit: int = 100) -> int:
    from src.domains.mgmt.user.attribution_pending import (
        backfill_from_pending as _impl_backfill,
    )

    return _impl_backfill(user_id, provider, platform_login, limit)


def has_pending_attribution_any(provider: str, platform_login: str) -> bool:
    from src.domains.mgmt.user.attribution_pending import (
        has_pending as _impl_has_pending,
    )

    return bool(_impl_has_pending(provider, platform_login))


def list_attribution_pending(provider: str = "", limit: int = 100) -> list[dict]:
    from src.domains.mgmt.user.attribution_pending import (
        list_pending as _impl_list,
    )

    return _impl_list(provider, limit)


def repo_registered_any(repo_key: str) -> bool:
    return read_one_any("repo_registered_flag", (repo_key,)) is not None


def repo_owner_name_any(repo_key: str) -> Any | None:
    return read_one_any("repo_owner_name", (repo_key,))


def ensure_repo_row_any(repo_key: str, repo_owner: str, repo_name: str,
                        full_name: str = "") -> int:
    return exec_any("repo_insert_ignore",
                    (repo_key, repo_owner, repo_name,
                     full_name or f"{repo_owner}/{repo_name}"))



_REPO_KEY_QUERY_CHUNK = 400


def repo_keys_existing_any(repo_keys: "list[str]") -> list[str]:
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return []
    out: list[str] = []
    for start in range(0, len(keys), _REPO_KEY_QUERY_CHUNK):
        chunk = keys[start:start + _REPO_KEY_QUERY_CHUNK]
        ph = ",".join(["?"] * len(chunk))
        with _any_cursor() as c:
            c.execute(f"SELECT repo_key FROM managed_repos WHERE repo_key IN ({ph}) "
                      f"ORDER BY repo_key", tuple(chunk))
            out.extend(str(r[0]) for r in (c.fetchall() or []) if r and r[0])
    return out


def repo_bot_usernames_any(repo_keys: "list[str]") -> list[str]:
    keys = list(dict.fromkeys(str(k) for k in (repo_keys or []) if k))
    if not keys:
        return []
    out: list[str] = []
    for start in range(0, len(keys), _REPO_KEY_QUERY_CHUNK):
        chunk = keys[start:start + _REPO_KEY_QUERY_CHUNK]
        ph = ",".join(["?"] * len(chunk))
        with _any_cursor() as c:
            c.execute(_any_sql("repo_bot_usernames_in").format(ph=ph), tuple(chunk))
            out.extend(str(r[0]) for r in (c.fetchall() or []) if r and r[0])
    return list(dict.fromkeys(out))


def list_active_scene_nodes() -> list[Any]:
    return read_all_any("active_scene_nodes", ())


def list_active_scene_bindings() -> list[Any]:
    return read_all_any("active_scene_bindings", ())


def list_enabled_autopilot_engine_ids() -> list[Any]:
    return read_all_any("enabled_autopilot_engine_ids", ())


def list_autopilot_engine_ids_nonempty() -> list[Any]:
    return read_all_any("autopilot_engine_ids_nonempty", ())


def set_autopilot_engine_ids_any(task_id: int, engine_runtime_ids_json: str,
                                commit: bool = True) -> int:
    return exec_any("autopilot_engine_ids_set", (engine_runtime_ids_json, int(task_id)),
                    commit=commit)




def acquire_channel_lease(lease_key: str, token: str, owner: str = "",
                          ttl_seconds: int = 60) -> bool:
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    expires = (now + timedelta(seconds=int(ttl_seconds))).isoformat()
    stamp = now.isoformat()
    with _any_cursor(write=True) as c:
        
        
        ctype, _sep, inst_id = lease_key.partition(":")
        cur = c.execute(
            "UPDATE grape_t_channel_lease SET lease_token=?, lease_owner=?, "
            "lease_expires_at=?, lease_acquired_at=IFNULL(lease_acquired_at, ?), updated_at=?, "
            "installation_id=CASE WHEN installation_id IS NULL OR installation_id='' "
            "THEN ? ELSE installation_id END "
            "WHERE lease_key=? AND (lease_token IS NULL OR lease_token=? "
            "OR lease_expires_at IS NULL OR lease_expires_at < ?)",
            (token, owner, expires, stamp, stamp, inst_id, lease_key, token, stamp))
        if int(getattr(cur, "rowcount", 0) or 0) > 0:
            return True
        try:
            c.execute(
                "INSERT INTO grape_t_channel_lease "
                "(lease_key, channel_type, installation_id, lease_token, lease_owner, "
                "lease_expires_at, lease_acquired_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (lease_key, ctype, inst_id, token, owner, expires, stamp, stamp))
            return True
        except Exception:  
            return False


def release_channel_lease(lease_key: str, token: str) -> bool:
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE grape_t_channel_lease SET lease_token=NULL, lease_owner=NULL, "
            "lease_expires_at=NULL, updated_at=datetime('now') "
            "WHERE lease_key=? AND lease_token=?", (lease_key, token))
        return int(getattr(cur, "rowcount", 0) or 0) > 0


def renew_channel_lease(lease_key: str, token: str, owner: str = "", ttl_seconds: int = 60,
                        expected_token: str | None = None) -> bool:
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    expires = (now + timedelta(seconds=int(ttl_seconds))).isoformat()
    stamp = now.isoformat()
    with _any_cursor(write=True) as c:
        if expected_token:
            cur = c.execute(
                "UPDATE grape_t_channel_lease SET lease_token=?, lease_owner=?, "
                "lease_expires_at=?, lease_acquired_at=IFNULL(lease_acquired_at, ?), updated_at=? "
                "WHERE lease_key=? AND (lease_token IS NULL OR lease_token=?)",
                (token, owner, expires, stamp, stamp, lease_key, expected_token))
        else:
            cur = c.execute(
                "UPDATE grape_t_channel_lease SET lease_token=?, lease_owner=?, "
                "lease_expires_at=?, lease_acquired_at=IFNULL(lease_acquired_at, ?), updated_at=? "
                "WHERE lease_key=? AND lease_token IS NULL",
                (token, owner, expires, stamp, stamp, lease_key))
        return int(getattr(cur, "rowcount", 0) or 0) > 0




def add_event_action_filter_row(fields: dict, created_at: str) -> int:
    data = dict(fields or {})
    data["created_at"] = created_at
    cols = list(data.keys())
    ph = ", ".join(["?"] * len(cols))
    with _any_cursor(write=True) as c:
        cur = c.execute(f"INSERT INTO event_action_filter ({', '.join(cols)}) VALUES ({ph})",
                        tuple(data[k] for k in cols))
        return int(getattr(cur, "lastrowid", 0) or 0)


def update_event_action_filter_row(rule_id: int, fields: dict, updated_at: str) -> int:
    data = dict(fields or {})
    if not data:
        return 0
    data["updated_at"] = updated_at
    sets = ", ".join(f"{k}=?" for k in data)
    params = list(data.values()) + [int(rule_id)]
    with _any_cursor(write=True) as c:
        cur = c.execute(f"UPDATE event_action_filter SET {sets} WHERE id=?", params)
        return int(getattr(cur, "rowcount", 0) or 0)


def delete_event_action_filter_row(rule_id: int) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute("DELETE FROM event_action_filter WHERE id=?", (int(rule_id),))
        return int(getattr(cur, "rowcount", 0) or 0)



_EVENT_ACTION_FILTER_OPTIONAL_COLUMNS: tuple[str, str] = ("block_changes", "vcs_source")


def _event_action_filter_query_name(columns) -> str:
    present = {str(name).lower() for name in (columns or ())}
    has_block = _EVENT_ACTION_FILTER_OPTIONAL_COLUMNS[0] in present
    has_vcs = _EVENT_ACTION_FILTER_OPTIONAL_COLUMNS[1] in present
    if has_block and has_vcs:
        return "event_action_filter_enabled"
    if has_block:
        return "event_action_filter_enabled_no_vcs"
    return "event_action_filter_enabled_legacy"


def event_action_filter_enabled_rows() -> list[Any]:
    with _any_cursor() as c:
        c.execute(_ANY_QUERIES["event_action_filter_columns"])
        columns = [d[0] for d in (c.description or [])]
        c.execute(_ANY_QUERIES[_event_action_filter_query_name(columns)])
        return list(c.fetchall() or [])




def mapped_user_id(login: str, um_column: str = "gitcode_user") -> Any:
    if not login:
        return 0
    col = "github_login" if um_column == "github_login" else "gitcode_user"
    sql = (f"SELECT m.user_id FROM unified_user_mapping m WHERE m.{col}=? "
           "AND m.user_id IS NOT NULL AND m.user_id NOT IN ('', '0') "
           "AND EXISTS (SELECT 1 FROM grape_accounts ga WHERE ga.id=m.user_id AND ga.status=1) "
           "ORDER BY m.user_id LIMIT 1")
    with _any_cursor() as c:
        c.execute(sql, (login,))
        row = c.fetchone()
    return row[0] if row else 0


def external_user_id(provider: str, external_id: str) -> Any:
    if not provider or external_id in (None, ""):
        return None
    with _any_cursor() as c:
        c.execute("SELECT ei.grape_user_id FROM external_identities ei "
                  "WHERE ei.provider=? AND ei.status=1 AND ei.external_id=? LIMIT 1",
                  (provider, str(external_id)))
        row = c.fetchone()
    return row[0] if row else None


def external_user_id_by_login(provider: str, external_login: str) -> Any:
    if not provider or external_login in (None, ""):
        return 0
    row = read_one_any("external_user_id_by_external_login", (provider, str(external_login)))
    return row[0] if row else 0




def repo_org_map() -> dict[str, str]:
    with _any_cursor() as c:
        c.execute("SELECT repo_key, org_id FROM managed_repos WHERE org_id <> ''")
        return {r[0]: r[1] for r in (c.fetchall() or []) if r[0] and r[1]}


def skill_category_map() -> dict[str, int]:
    with _any_cursor() as c:
        c.execute("SELECT slug, id FROM skill_category WHERE slug IS NOT NULL AND slug != ''")
        return {r[0]: int(r[1]) for r in (c.fetchall() or []) if r[0]}


def skill_category_active_map() -> dict[str, int]:
    with _any_cursor() as c:
        c.execute(_ANY_QUERIES["skill_category_active_ids"])
        return {r[0]: int(r[1]) for r in (c.fetchall() or [])}



_ORG_BACKFILL_TABLES = ("devops_pipeline_scene", "agent_shared_knowledge")


def backfill_org_id_by_repo(mapping: dict) -> dict[str, int]:
    out: dict[str, int] = {}
    if not mapping:
        return out
    with _any_tx() as c:
        for tbl in _ORG_BACKFILL_TABLES:
            n = 0
            for rk, org in mapping.items():
                cur = c.execute(
                    f"UPDATE {tbl} SET org_id=? WHERE repo_key=? AND (org_id='' OR org_id IS NULL)",
                    (org, rk))
                n += int(getattr(cur, "rowcount", 0) or 0)
            out[tbl] = n
    return out




def managed_repo_host_user(repo_key: str) -> str:
    with _any_cursor() as c:
        c.execute("SELECT host_user_id FROM managed_repos WHERE repo_key=?", (repo_key,))
        row = c.fetchone()
    return str(row[0]) if row and row[0] else ""


def user_can_manage_repo(user_id: Any, repo_key: str) -> bool:
    uid = str(user_id or "").strip()
    if not uid or not repo_key:
        return False
    try:
        host = managed_repo_host_user(repo_key)
        if host and host == uid:
            return True
        with _any_cursor() as c:
            c.execute("SELECT 1 FROM user_repos WHERE repo_key=? AND user_id=? "
                      "AND is_admin=1 LIMIT 1", (repo_key, uid))
            return bool(c.fetchone())
    except Exception as e:  
        log.warning(f"user_can_manage_repo failed user={uid} repo={repo_key}: {e}")
        return False


def repo_admin_user_id(repo_key: str):
    with _any_cursor() as c:
        c.execute("SELECT user_id FROM user_repos WHERE repo_key=? AND is_admin=1 "
                  "ORDER BY created_at LIMIT 1", (repo_key,))
        row = c.fetchone()
    return row[0] if row and row[0] else 0


def patrol_findings_known() -> set:
    with _any_cursor() as c:
        c.execute("SELECT kind, task_id FROM grape_t_patrol_findings WHERE task_id != ''")
        return {(r[0], r[1]) for r in (c.fetchall() or [])}


def patrol_findings_known_episodes() -> dict:
    import json
    out: dict = {}
    try:
        with _any_cursor() as c:
            c.execute("SELECT kind, task_id, detail FROM grape_t_patrol_findings "
                      "WHERE kind='broken_chain' AND task_id != ''")
            rows = c.fetchall() or []
    except Exception as e:  
        import logging
        logging.getLogger(__name__).warning(
            "patrol_findings_known_episodes failed: %s", e)
        return out
    for kind, task_id, detail in rows:
        try:
            d = json.loads(detail or "{}")
        except Exception:  
            d = {}
        ep = str((d or {}).get("completed_at") or task_id or "")
        if not ep:
            continue
        out.setdefault((kind, task_id), set()).add(ep)
    return out


_PATROL_FINDING_INSERT_SQL = (
    "INSERT OR IGNORE INTO grape_t_patrol_findings "
    "(id, kind, task_id, event_seq, repo_key, issue_id, owner, detail, suggestion, "
    "status, action_meta, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)")


def patrol_findings_insert_many(rows: list, chunk: int = 500) -> int:
    inserted = 0
    if not rows:
        return 0
    with _any_cursor(write=True) as c:
        for i in range(0, len(rows), chunk):
            try:
                c.executemany(_PATROL_FINDING_INSERT_SQL, rows[i:i + chunk])
                inserted += int(getattr(c, "rowcount", 0) or 0)
            except Exception as exc:  
                log.warning(f"patrol findings batch insert failed (chunk {i // chunk}): {exc}")
    return inserted


def patrol_findings_insert_one(row: tuple) -> bool:
    with _any_cursor(write=True) as c:
        cur = c.execute(_PATROL_FINDING_INSERT_SQL, row)
        return int(getattr(cur, "rowcount", 0) or 0) == 1


def patrol_findings_delete_terminal(statuses, cutoff_iso: str) -> int:
    _statuses = tuple(statuses or ())
    if not _statuses:
        return 0
    _ph = ",".join(["?"] * len(_statuses))
    with _any_cursor(write=True) as c:
        cur = c.execute(
            f"DELETE FROM grape_t_patrol_findings WHERE status IN ({_ph}) "
            "AND updated_at != '' AND updated_at < ?", (*_statuses, cutoff_iso))
        return int(getattr(cur, "rowcount", 0) or 0)








def patrol_finding_row(fid: str):
    return read_one_any("patrol_finding_row", (fid,))


def patrol_finding_mark(fid: str, status: str, note: str, now_iso: str,
                        limit: int = 2000) -> None:
    with _any_tx() as c:
        c.execute(_any_sql("patrol_finding_meta"), (fid,))
        row = c.fetchone()
        merged = (row[0] or "") if row else ""
        merged = (merged + " | " + note) if merged else note
        c.execute(_any_sql("patrol_finding_set"), (status, merged[:limit], now_iso, fid))


def patrol_finding_claim(fid: str, now_iso: str) -> bool:
    return exec_any("patrol_finding_claim", (now_iso, fid)) == 1


def patrol_reclaim_stale_claimings(lease_iso: str, note: str = "claiming 租约超时回收",
                                  limit: int = 2000) -> int:
    recycled = 0
    with _any_tx() as c:
        c.execute(_any_sql("patrol_findings_stale_claiming"), (lease_iso,))
        for (fid, meta) in list(c.fetchall() or []):
            c.execute(_any_sql("patrol_finding_reopen"),
                      (((meta or "") + " | " + note)[:limit], fid))
            recycled += 1
    return recycled


def patrol_open_finding_ids(cutoff_iso: str, limit: int = 20) -> list:
    return [r[0] for r in read_all_any("patrol_findings_open_ids", (cutoff_iso, limit))]




def account_name_rows_by_ids(ids, cursor: Any = None) -> list[tuple]:
    todo = [str(u) for u in (ids or []) if u]
    out: list[tuple] = []
    for i in range(0, len(todo), 500):
        part = todo[i:i + 500]
        ph = ",".join(["?"] * len(part))
        with _owner_cursor(cursor) as c:
            c.execute(f"SELECT id, username FROM grape_accounts WHERE id IN ({ph})", tuple(part))
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


def account_names_by_ids(ids) -> dict:
    out: dict = {}
    for uid, name in account_name_rows_by_ids(ids):
        if name:
            out[uid] = name
    return out


def scene_display_name_rows(scene_ids, cursor: Any = None) -> list[tuple]:
    todo = sorted({str(s) for s in (scene_ids or []) if s})
    out: list[tuple] = []
    for i in range(0, len(todo), 500):
        part = todo[i:i + 500]
        ph = ",".join(["?"] * len(part))
        with _owner_cursor(cursor) as c:
            c.execute(
                "SELECT scene_id, COALESCE(NULLIF(display_name,''), NULLIF(name,''))"
                f" FROM devops_pipeline_scene WHERE scene_id IN ({ph})", tuple(part))
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


def repo_key_in_candidates(repo_keys) -> str:
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return ""
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(f"SELECT repo_key FROM managed_repos WHERE repo_key IN ({ph}) LIMIT 1", keys)
        row = c.fetchone()
    return (row[0] if row else "") or ""


def pipeline_scene_advanced_options(scene_id, repo_keys) -> str:
    keys = [str(k) for k in (repo_keys or []) if k]
    if not scene_id or not keys:
        return ""
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(
            "SELECT advanced_options FROM devops_pipeline_scene "
            f"WHERE scene_id=? AND repo_key IN ({ph}) AND is_active=1 LIMIT 1",
            [scene_id] + keys)
        row = c.fetchone()
    return (row[0] if row and row[0] else "") or ""







def _is_unique_conflict(exc: BaseException) -> bool:
    if type(exc).__name__ != "IntegrityError":
        return False
    text = str(exc).lower()
    return "unique" in text or "duplicate entry" in text or "1062" in text


def session_token_insert(session_key: str, repo_key: str, agent_type: str, user_id,
                         token_sha256: str, expires_at: int, kind: str | None = None) -> int:
    _cols = "session_key, repo_key, agent_type, user_id, token_sha256, expires_at"
    _vals = "?,?,?,?,?,?"
    _params = [session_key, repo_key, agent_type, user_id, token_sha256, int(expires_at)]
    
    
    _sets = ("repo_key=?, agent_type=?, user_id=?, token_sha256=?, expires_at=?, "
             "revoked_at=?")
    _set_params = [repo_key, agent_type, user_id, token_sha256, int(expires_at), 0]
    if kind:
        _cols += ", kind"
        _vals += ",?"
        _params.append(kind)
        _sets += ", kind=?"
        _set_params.append(kind)
    with _any_cursor(write=True) as c:
        try:
            c.execute(f"INSERT INTO session_api_tokens ({_cols}) VALUES ({_vals})", tuple(_params))
        except Exception as exc:  
            if not _is_unique_conflict(exc):
                raise
            c.execute(f"UPDATE session_api_tokens SET {_sets} WHERE session_key=?",
                      tuple(_set_params + [session_key]))
        row = c.execute(
            "SELECT id FROM session_api_tokens WHERE session_key=? AND token_sha256=? "
            "ORDER BY id DESC", (session_key, token_sha256)).fetchone()
        return int((row[0] if row else 0) or 0)



def session_token_by_sha(token_sha256: str, kind: str | None = None) -> tuple | None:
    with _any_cursor() as c:
        if kind:
            c.execute(
                "SELECT id, session_key, repo_key, agent_type, user_id, expires_at, revoked_at "
                "FROM session_api_tokens WHERE token_sha256=? AND kind=?", (token_sha256, kind))
        else:
            c.execute(
                "SELECT id, session_key, repo_key, agent_type, user_id, expires_at, revoked_at "
                "FROM session_api_tokens WHERE token_sha256=?", (token_sha256,))
        return c.fetchone()


def session_token_delete_by_sha(token_sha256: str) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute("DELETE FROM session_api_tokens WHERE token_sha256=?",
                        (str(token_sha256 or ""),))
        return int(getattr(cur, "rowcount", 0) or 0)


def session_token_audit_append(event: str, session_key: str, *,
                               token_sha_prefix: str = "",
                               actor: str = "",
                               detail: str = "") -> None:
    log_audit(
        f"session_token_{str(event or 'unknown')[:16]}",
        detail={
            "session_key": str(session_key or "")[:191],
            "token_sha_prefix": str(token_sha_prefix or "")[:24],
            "actor": str(actor or "")[:64],
            "note": str(detail or "")[:2000],
        },
    )


def session_token_repo_by_session(session_key: str, kind: str = "session") -> str:
    key = str(session_key or "").strip()
    if not key:
        return ""
    with _any_cursor() as c:
        c.execute(
            "SELECT repo_key FROM session_api_tokens "
            "WHERE session_key=? AND kind=? ORDER BY id DESC LIMIT 1",
            (key, kind))
        row = c.fetchone()
    return str((row[0] if row else "") or "")


def session_token_set_expiry(session_key: str, expires_at: int) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute("UPDATE session_api_tokens SET expires_at=? WHERE session_key=?",
                        (int(expires_at), session_key))
        return int(getattr(cur, "rowcount", 0) or 0)


def session_token_mark_revoked(session_key: str, revoked_at: int) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE session_api_tokens SET revoked_at=? WHERE session_key=?",
            (int(revoked_at), session_key))
        return int(getattr(cur, "rowcount", 0) or 0)


def session_token_extend_active(session_key: str, expires_at: int,
                                now: int | None = None) -> int:
    _now = int(now) if now is not None else int(time.time())
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE session_api_tokens SET expires_at=? "
            "WHERE session_key=? AND COALESCE(revoked_at, 0)=0 "
            "AND CAST(expires_at AS INTEGER) > ?",
            (int(expires_at), session_key, _now))
        return int(getattr(cur, "rowcount", 0) or 0)


def session_token_list_expiring_for_keys(keys, threshold: int,
                                         now: int | None = None) -> list[tuple]:
    _keys = [str(k) for k in (keys or []) if k]
    if not _keys:
        return []
    _ph = ",".join("?" * len(_keys))
    with _any_cursor() as c:
        cur = c.execute(
            "SELECT session_key, expires_at FROM session_api_tokens "
            "WHERE kind='session' AND session_key IN (" + _ph + ") "
            "AND CAST(expires_at AS INTEGER) <= ? AND CAST(expires_at AS INTEGER) > ? "
            "AND COALESCE(revoked_at, 0)=0 "
            "ORDER BY CAST(expires_at AS INTEGER) ASC",
            tuple(_keys) + (int(threshold), int(now) if now is not None else int(time.time())))
        return list(cur.fetchall() or [])


def session_token_list_expiring(threshold: int, limit: int = 2000) -> list[tuple]:
    with _any_cursor() as c:
        cur = c.execute(
            "SELECT session_key, expires_at FROM session_api_tokens "
            "WHERE kind='session' AND CAST(expires_at AS INTEGER) <= ? "
            "ORDER BY CAST(expires_at AS INTEGER) ASC LIMIT ?",
            (int(threshold), int(limit)))
        return list(cur.fetchall() or [])


def session_token_set_expiry_by_prefix(prefix: str, expires_at: int) -> int:
    pattern = (prefix.replace("!", "!!")
                     .replace("%", "!%")
                     .replace("_", "!_")) + "%"
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE session_api_tokens SET expires_at=? "
            "WHERE session_key LIKE ? ESCAPE '!'",
            (int(expires_at), pattern))
        return int(getattr(cur, "rowcount", 0) or 0)


def session_token_shrink_active(session_key: str, expires_at: int, now: int) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE session_api_tokens SET expires_at=? "
            "WHERE session_key=? AND CAST(expires_at AS INTEGER) > ?",
            (int(expires_at), session_key, int(now)))
        return int(getattr(cur, "rowcount", 0) or 0)


def session_token_delete_expired(now: int) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute("DELETE FROM session_api_tokens WHERE CAST(expires_at AS INTEGER) <= ?",
                        (int(now),))
        return int(getattr(cur, "rowcount", 0) or 0)


def session_token_delete_by_session(session_key: str, kind: str | None = None) -> int:
    with _any_cursor(write=True) as c:
        if kind:
            cur = c.execute("DELETE FROM session_api_tokens WHERE session_key=? AND kind=?",
                            (session_key, kind))
        else:
            cur = c.execute("DELETE FROM session_api_tokens WHERE session_key=?", (session_key,))
        _n = int(getattr(cur, "rowcount", 0) or 0)
    if _n:
        try:
            session_token_audit_append("revoke", session_key,
                                       detail=f"rows={_n} kind={kind or 'all'} source=delete_by_session")
        except Exception:
            pass  
    return _n


def session_token_renew(session_key: str, kind: str, expires_at: int) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE session_api_tokens SET expires_at=? "
            "WHERE session_key=? AND kind=? AND expires_at < ?",
            (int(expires_at), session_key, kind, int(expires_at)))
        return int(getattr(cur, "rowcount", 0) or 0)


def session_token_rotate(session_key: str, repo_key: str, agent_type: str, user_id,
                         token_sha256: str, expires_at: int, now: int) -> None:
    
    _sets = ("repo_key=?, agent_type=?, user_id=?, token_sha256=?, expires_at=?, "
             "revoked_at=?")
    _set_params = [repo_key, agent_type, user_id, token_sha256, int(expires_at), 0]
    with _any_tx() as c:
        
        
        c.execute(
            "UPDATE session_api_tokens SET expires_at=?, revoked_at=? "
            "WHERE session_key=? AND CAST(expires_at AS INTEGER) > ?",
            (int(now), int(now), session_key, int(now)))
        try:
            c.execute(
                "INSERT INTO session_api_tokens "
                "(session_key, repo_key, agent_type, user_id, token_sha256, expires_at) "
                "VALUES (?,?,?,?,?,?)",
                (session_key, repo_key, agent_type, user_id, token_sha256, int(expires_at)))
        except Exception as exc:  
            if not _is_unique_conflict(exc):
                raise
            c.execute(f"UPDATE session_api_tokens SET {_sets} WHERE session_key=?",
                      tuple(_set_params + [session_key]))



def api_token_insert(user_id, token_sha256: str, name: str, created_at: str,
                     valid_until: str | None = None) -> int:
    with _any_cursor(write=True) as c:
        
        cur = c.execute(
            "INSERT INTO api_tokens (user_id, token_sha256, name, scopes, created_at, valid_until) "
            "VALUES (?,?,?,?,?,?)",
            (user_id, token_sha256, name, '["public"]', created_at, valid_until or None))
        return int(getattr(cur, "lastrowid", 0) or 0)


def api_token_by_sha(token_sha256: str) -> tuple | None:
    with _any_cursor() as c:
        c.execute("SELECT id, user_id, name, scopes, revoked, valid_until FROM api_tokens "
                  "WHERE token_sha256=?", (token_sha256,))
        return c.fetchone()


def api_token_touch(token_id, last_used_at: str) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute("UPDATE api_tokens SET last_used_at=? WHERE id=?",
                        (str(last_used_at), token_id))
        return int(getattr(cur, "rowcount", 0) or 0)


def api_token_revoke(token_id, user_id) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute("UPDATE api_tokens SET revoked=1 WHERE id=? AND user_id=?",
                        (token_id, user_id))
        return int(getattr(cur, "rowcount", 0) or 0)


def api_token_list(user_id) -> list[tuple]:
    with _any_cursor() as c:
        c.execute("SELECT id, name, scopes, created_at, last_used_at, valid_until FROM api_tokens "
                  "WHERE user_id=? AND revoked=0 ORDER BY id DESC", (user_id,))
        return [tuple(r) for r in (c.fetchall() or [])]





REPO_KEY_TABLES = ("event_route_config", "agent_shared_knowledge",
                   "devops_pipeline_scene", "pipeline_instances",
                   
                   "grape_t_repo_host_failures")


def _mg_existing_tables(c) -> set:
    try:
        return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except Exception:
        try:
            return {list(r)[-1] for r in c.execute("SHOW TABLES")}
        except Exception:
            return set()


def _mg_has_repo_key(c, table: str) -> bool:
    try:
        return "repo_key" in [r[1] for r in c.execute(f"PRAGMA table_info({table})")]
    except Exception:
        return False


def _mg_unique_repo_key(c, table: str) -> bool:
    try:
        for ci in c.execute(f"PRAGMA table_info({table})"):
            if ci[5] == 1 and ci[1] == "repo_key":
                return True
        for idx in c.execute(f"PRAGMA index_list({table})"):
            if idx[2] == 1:
                cols = [x[2] for x in c.execute(f"PRAGMA index_info({idx[1]})")]
                if cols and cols[0] == "repo_key":
                    return True
    except Exception as exc:  
        log.debug(f"unique-repo-key probe skipped for {table}: {exc}")
    return False


def _mg_migrate_managed_repos(c, old: str, new: str, new_owner: str, new_repo: str) -> int:
    c.execute(
        "SELECT repo_owner, repo_name, full_name, webhook_id, dev_scene, host_status, "
        "bot_gitcode_token, gitcode_webhook_token, bot_username, github_webhook_token, "
        "bot_github_token, org_id, host_user_id, webhook_secret, created_at "
        "FROM managed_repos WHERE repo_key=?", (old,))
    row = c.fetchone()
    if not row:
        return 0
    (repo_owner, repo_name, full_name, webhook_id, dev_scene, host_status,
     bot_gc, wh_gc, bot_user, wh_gh, bot_gh, org_id, host_uid, wh_secret, created_at) = row
    new_full = f"{new_owner}/{new_repo}"
    c.execute("DELETE FROM managed_repos WHERE repo_key=?", (old,))
    try:
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, dev_scene, host_status, bot_gitcode_token, gitcode_webhook_token, "
            "bot_username, github_webhook_token, bot_github_token, org_id, host_user_id, "
            "webhook_secret, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (new, new_owner, new_repo, new_full, webhook_id, dev_scene or "", host_status or "",
             bot_gc or "", wh_gc or "", bot_user or "", wh_gh or "", bot_gh or "",
             org_id or "", host_uid or 0, wh_secret or "", created_at))
    except Exception:
        
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, dev_scene, bot_gitcode_token, gitcode_webhook_token, bot_username, "
            "org_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (new, new_owner, new_repo, new_full, webhook_id, dev_scene or "",
             bot_gc or "", wh_gc or "", bot_user or "", org_id or ""))
    return 1


def _mg_migrate_user_repos(c, old: str, new: str, new_owner: str, new_repo: str) -> int:
    c.execute("SELECT user_id, owner, name, description, role, is_admin, is_join, "
              "created_at, synced_at FROM user_repos WHERE repo_key=?", (old,))
    rows = c.fetchall() or []
    if not rows:
        return 0
    cnt = 0
    for (uid, owner, name, desc, role, is_admin, is_join, created_at, synced_at) in rows:
        c.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key=?", (uid, new))
        try:
            c.execute(
                "INSERT INTO user_repos (user_id, repo_key, owner, name, description, "
                "role, is_admin, is_join, created_at, synced_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (uid, new, new_owner, new_repo, desc or "", role or "",
                 is_admin or 0, is_join or 0, created_at or "", synced_at or ""))
        except Exception:
            c.execute(
                "INSERT INTO user_repos (user_id, repo_key, owner, name, role, is_admin) "
                "VALUES (?,?,?,?,?,?)",
                (uid, new, new_owner, new_repo, role or "", is_admin or 0))
        cnt += 1
    c.execute("DELETE FROM user_repos WHERE repo_key=?", (old,))
    return cnt


def migrate_repo_key_mgmt(repo_key: str, old_keys, new: str, new_owner: str,
                          new_repo: str) -> dict[str, int]:
    keys = [str(k) for k in (old_keys or []) if k]
    out: dict[str, int] = {}
    with _any_tx() as c:
        existing = _mg_existing_tables(c)
        n = _mg_migrate_managed_repos(c, repo_key, new, new_owner, new_repo)
        if n:
            out["managed_repos"] = n
        n = _mg_migrate_user_repos(c, repo_key, new, new_owner, new_repo)
        if n:
            out["user_repos"] = n
        if keys:
            ph = ",".join(["?"] * len(keys))
            for tbl in REPO_KEY_TABLES:
                if tbl not in existing or not _mg_has_repo_key(c, tbl):
                    continue
                m = 0
                if _mg_unique_repo_key(c, tbl):
                    c.execute(f"SELECT repo_key FROM {tbl} WHERE repo_key IN ({ph})", keys)
                    for (rk,) in (c.fetchall() or []):
                        if c.execute(f"SELECT 1 FROM {tbl} WHERE repo_key=? LIMIT 1",
                                     (new,)).fetchone():
                            cur = c.execute(f"DELETE FROM {tbl} WHERE repo_key=?", (rk,))
                        else:
                            cur = c.execute(f"UPDATE {tbl} SET repo_key=? WHERE repo_key=?",
                                            (new, rk))
                        m += int(getattr(cur, "rowcount", 0) or 0)
                else:
                    cur = c.execute(f"UPDATE {tbl} SET repo_key=? WHERE repo_key IN ({ph})",
                                    [new] + keys)
                    m = int(getattr(cur, "rowcount", 0) or 0)
                if m:
                    out[tbl] = m
    return out




def purge_repo_rows(keys, dry_run: bool = False) -> dict[str, int]:
    _keys = [str(k) for k in (keys or []) if k]
    stats: dict[str, int] = {}
    if not _keys:
        return stats
    ph = ",".join(["?"] * len(_keys))
    with _any_tx() as c:
        existing = _mg_existing_tables(c)
        if dry_run:
            for tbl in REPO_KEY_TABLES:
                if tbl in existing:
                    c.execute(f"SELECT COUNT(*) FROM {tbl} WHERE repo_key IN ({ph})", _keys)
                    stats[tbl] = int((c.fetchone() or [0])[0] or 0)
            return stats

        
        if "agent_shared_knowledge" in existing and "scene_knowledge_ref" in existing:
            c.execute(f"SELECT id FROM agent_shared_knowledge WHERE repo_key IN ({ph})", _keys)
            ids = [r[0] for r in (c.fetchall() or [])]
            if ids:
                _p = ",".join(["?"] * len(ids))
                cur = c.execute(f"DELETE FROM scene_knowledge_ref WHERE knowledge_id IN ({_p})", ids)
                stats["scene_knowledge_ref"] = int(getattr(cur, "rowcount", 0) or 0)
        
        for tbl in REPO_KEY_TABLES:
            if tbl not in existing:
                continue
            cur = c.execute(f"DELETE FROM {tbl} WHERE repo_key IN ({ph})", _keys)
            stats[tbl] = int(getattr(cur, "rowcount", 0) or 0)
    return stats


def _mgmt_purge_cred_types() -> tuple:
    from src.domains.mgmt import REPO_CRED_TYPES_ALL
    return tuple(REPO_CRED_TYPES_ALL)


def purge_repo_credentials(keys, dry_run: bool = False) -> dict[str, int]:
    _keys = [str(k) for k in (keys or []) if k]
    if not _keys:
        return {}
    try:
        from src.domains.insight import public as _insight_public
    except Exception as e:
        log.warning(f"purge_repo_credentials: insight public unavailable: {e}")
        return {}
    
    _cred_types = _mgmt_purge_cred_types()
    if not _cred_types:
        return {}
    count = 0
    for rk in _keys:
        if dry_run:
            for cred_type in _cred_types:
                try:
                    if _insight_public.repo_credential_value(rk, cred_type):
                        count += 1
                except Exception as e:
                    log.warning(f"purge_repo_credentials: {cred_type} failed repo={rk}: {e}")
            continue
        
        _bot_token = ""
        try:
            _bot_token = repo_credential_value(rk, "bot") or ""
        except Exception:
            _bot_token = ""
        try:
            from src.domains.mgmt.user.repo_manager import (
                purge_repo_credential_types as _purge_cred_types,
            )
            _res = _purge_cred_types(rk, _cred_types, token=_bot_token)
            count += sum(int(v or 0) for v in (_res.get("deleted") or {}).values())
        except Exception as e:
            log.warning(f"purge_repo_credentials: purge failed repo={rk}: {e}")
    return {"grape_t_repo_credentials": count} if (count or not dry_run) else {}




def lease_acquire_row(lease_key: str, channel_type: str, installation_id: str, token: str,
                     owner: str, expires_at: str, now: str) -> bool:
    with _any_tx() as c:
        c.execute(
            "INSERT OR IGNORE INTO grape_t_channel_lease "
            "(lease_key, channel_type, installation_id, updated_at) VALUES (?,?,?,?)",
            (lease_key, channel_type, installation_id, now))
        cur = c.execute(
            "UPDATE grape_t_channel_lease "
            "SET lease_token = ?, lease_expires_at = ?, lease_owner = ?, "
            "    lease_acquired_at = ?, updated_at = ? "
            "WHERE lease_key = ? "
            "  AND (lease_token IS NULL OR lease_expires_at IS NULL OR lease_expires_at < ?)",
            (token, expires_at, owner, now, now, lease_key, now))
        return int(getattr(cur, "rowcount", 0) or 0) > 0


def lease_renew_expiry(lease_key: str, token: str, expires_at: str, now: str) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE grape_t_channel_lease SET lease_expires_at = ?, updated_at = ? "
            "WHERE lease_key = ? AND lease_token = ?",
            (expires_at, now, lease_key, token))
        return int(getattr(cur, "rowcount", 0) or 0)


def lease_renew_all_by_owner(owner: str, expires_at: str, now: str) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE grape_t_channel_lease SET lease_expires_at = ?, updated_at = ? "
            "WHERE lease_owner = ? AND lease_token IS NOT NULL", (expires_at, now, owner))
        return int(getattr(cur, "rowcount", 0) or 0)


def lease_tokens_by_keys(keys) -> dict:
    _keys = [str(k) for k in (keys or []) if k]
    if not _keys:
        return {}
    ph = ",".join(["?"] * len(_keys))
    with _any_cursor() as c:
        c.execute(f"SELECT lease_key, lease_token FROM grape_t_channel_lease "
                  f"WHERE lease_key IN ({ph})", _keys)
        return {r[0]: r[1] for r in (c.fetchall() or [])}


def lease_keys_valid(now: str) -> set:
    with _any_cursor() as c:
        c.execute(
            "SELECT lease_key FROM grape_t_channel_lease "
            "WHERE lease_token IS NOT NULL AND lease_expires_at IS NOT NULL "
            "  AND lease_expires_at >= ?", (now,))
        return {r[0] for r in (c.fetchall() or [])}


def lease_owner_info(lease_key: str) -> tuple | None:
    with _any_cursor() as c:
        c.execute(
            "SELECT COALESCE(lease_owner,''), COALESCE(lease_token,''), lease_expires_at "
            "FROM grape_t_channel_lease WHERE lease_key=?", (lease_key,))
        return c.fetchone()


def lease_owner_by_key(lease_key: str, cursor: Any = None) -> str:
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("lease_owner_by_key"), (str(lease_key or ""),))
        row = c.fetchone()
    return str(row[0]) if row and row[0] else ""


def lease_owned_installations_by_owner(owner: str, cursor: Any = None) -> list[tuple]:
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("lease_owned_installations_by_owner"), (str(owner or ""),))
        return [tuple(r) for r in (c.fetchall() or [])]


_LEASE_EXPIRY_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f")


def _lease_expiry_alive(expires_at: Any, now: Any = None) -> bool:
    raw = str(expires_at or "").strip()
    if not raw:
        return False
    dt = None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        for fmt in _LEASE_EXPIRY_FORMATS:
            try:
                dt = datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return False
    if dt.tzinfo is None:          
        dt = dt.replace(tzinfo=timezone.utc)
    ref = now if now is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    return dt > ref


def live_channel_lease_owners(cursor: Any = None) -> dict:
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("live_channel_lease_owners"))
        rows = c.fetchall() or []
    now = datetime.now(timezone.utc)
    out: dict[str, str] = {}
    for row in rows:
        lease_key, inst_id, owner, expires = (str(row[0] or ""), str(row[1] or ""),
                                              str(row[2] or ""), str(row[3] or ""))
        
        rid = inst_id or (lease_key.split(":", 1)[1] if ":" in lease_key else "")
        if not rid or not owner or not _lease_expiry_alive(expires, now):
            continue
        out[rid] = owner
    return out


def installation_status(installation_id: str):
    with _any_cursor() as c:
        c.execute("SELECT status FROM grape_t_channel_installation WHERE id=?", (installation_id,))
        row = c.fetchone()
    return row[0] if row else None


def installation_active_rows(cursor: str = "", limit: int = 500) -> list[tuple]:
    with _any_cursor() as c:
        c.execute("SELECT id, channel_type FROM grape_t_channel_installation "
                  "WHERE status='active' AND id > ? ORDER BY id LIMIT ?", (cursor, int(limit)))
        return [tuple(r) for r in (c.fetchall() or [])]



def repo_member_user_ids(repo_keys) -> list:
    from src.kernel.user_ids import has_user_id, norm_uid
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return []
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(f"SELECT DISTINCT user_id FROM user_repos WHERE repo_key IN ({ph})", keys)
        out = []
        for r in c.fetchall() or []:
            uid = norm_uid(r[0]) if r else None
            if has_user_id(uid) and uid not in out:
                out.append(uid)
        return out


def platform_admin_user_ids() -> list:
    from src.kernel.user_ids import has_user_id, norm_uid
    with _any_cursor() as c:
        c.execute(
            "SELECT DISTINCT ga.id FROM admin_accounts a "
            "JOIN grape_accounts ga ON LOWER(a.username)=LOWER(ga.username) "
            "WHERE a.is_super=1 AND ga.status=1"
        )
        out = []
        for row in c.fetchall() or []:
            uid = norm_uid(row[0]) if row else None
            if has_user_id(uid):
                out.append(uid)
        return sorted(set(out), key=str)







def inbound_dedup_seen(installation_id: str, message_id: str) -> bool:
    with _any_cursor() as c:
        c.execute("SELECT 1 FROM grape_t_channel_inbound_dedup "
                  "WHERE installation_id=? AND message_id=?", (installation_id, message_id))
        return c.fetchone() is not None


def inbound_dedup_claim(installation_id: str, message_id: str, token: str,
                        now: str = "") -> bool:
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO grape_t_channel_inbound_dedup "
            "(installation_id, message_id, state, claim_token) VALUES (?,?, 'claimed', ?)",
            (installation_id, message_id, token))
        return int(getattr(cur, "rowcount", 0) or 0) > 0


def inbound_dedup_set_state(installation_id: str, message_id: str, state: str, now: str = "") -> bool:
    with _any_cursor(write=True) as c:
        cur = c.execute("UPDATE grape_t_channel_inbound_dedup SET state=? "
                        "WHERE installation_id=? AND message_id=?",
                        (state, installation_id, message_id))
        return int(getattr(cur, "rowcount", 0) or 0) > 0


def inbound_dedup_release(installation_id: str, message_id: str) -> None:
    with _any_cursor(write=True) as c:
        c.execute("DELETE FROM grape_t_channel_inbound_dedup "
                  "WHERE installation_id=? AND message_id=?", (installation_id, message_id))


def inbound_dedup_load(installation_id: str, limit: int = 2000) -> list[tuple]:
    with _any_cursor() as c:
        c.execute(
            "SELECT message_id, state, claim_token FROM grape_t_channel_inbound_dedup "
            "WHERE installation_id=? ORDER BY created_at DESC, message_id DESC LIMIT ?",
            (installation_id, int(limit)))
        return [tuple(r) for r in (c.fetchall() or [])]


def inbound_dedup_apply_batch(ops: list[tuple]) -> int:
    if not ops:
        return 0
    applied = 0
    with _any_tx() as c:
        for installation_id, message_id, state, token in ops:
            if state == "deleted":
                c.execute(
                    "DELETE FROM grape_t_channel_inbound_dedup "
                    "WHERE installation_id=? AND message_id=?",
                    (installation_id, message_id))
            elif state == "marked":
                c.execute(
                    "UPDATE grape_t_channel_inbound_dedup SET state='marked', claim_token='' "
                    "WHERE installation_id=? AND message_id=?",
                    (installation_id, message_id))
            else:
                c.execute(
                    "INSERT OR IGNORE INTO grape_t_channel_inbound_dedup "
                    "(installation_id, message_id, state, claim_token) "
                    "VALUES (?,?,?,?)",
                    (installation_id, message_id, state or "claimed", token or ""))
            applied += 1
    return applied


def inbound_message_save_and_mark(installation_id: str, message_id: str, chat_id: str,
                                  sender_id: str, text: str) -> None:
    with _any_tx() as c:
        c.execute(
            "INSERT OR IGNORE INTO grape_t_channel_inbound_message "
            "(installation_id, message_id, chat_id, sender_id, text) VALUES (?,?,?,?,?)",
            (installation_id, message_id, chat_id, sender_id, (text or "")[:8000]))
        
        c.execute("UPDATE grape_t_channel_inbound_dedup SET state='marked' "
                  "WHERE installation_id=? AND message_id=?", (installation_id, message_id))


def chat_binding_get(installation_id: str, channel_chat_id: str) -> tuple | None:
    with _any_cursor() as c:
        c.execute(
            "SELECT installation_id, channel_chat_id, chat_type, scope, repo_key, "
            "agent_type, runtime_session_id, config "
            "FROM grape_t_channel_chat_session_binding "
            "WHERE installation_id=? AND channel_chat_id=?", (installation_id, channel_chat_id))
        return c.fetchone()


def chat_binding_upsert(installation_id: str, channel_chat_id: str, binding_id: str,
                        channel_type: str, chat_type: str, scope: str, repo_key: str,
                        agent_type: str, runtime_session_id: str, config_json: str,
                        now: str) -> str:
    with _any_tx() as c:
        c.execute("SELECT id FROM grape_t_channel_chat_session_binding "
                  "WHERE installation_id=? AND channel_chat_id=?",
                  (installation_id, channel_chat_id))
        row = c.fetchone()
        row_id = (row[0] if row else binding_id)
        cur = c.execute(
            "UPDATE grape_t_channel_chat_session_binding SET channel_type=?, chat_type=?, "
            "scope=?, repo_key=?, agent_type=?, runtime_session_id=?, config=?, "
            "last_active_at=?, updated_at=? WHERE id=?",
            (channel_type, chat_type, scope, repo_key, agent_type, runtime_session_id,
             config_json, now, now, row_id))
        if int(getattr(cur, "rowcount", 0) or 0) <= 0:
            c.execute(
                "INSERT INTO grape_t_channel_chat_session_binding "
                "(id, installation_id, channel_type, channel_chat_id, chat_type, scope, "
                "repo_key, agent_type, runtime_session_id, config, last_active_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (row_id, installation_id, channel_type, channel_chat_id, chat_type, scope,
                 repo_key, agent_type, runtime_session_id, config_json, now))
        return row_id


def sender_identity_user(installation_id: str, platform_user_id: str) -> str:
    with _any_cursor() as c:
        c.execute("SELECT user_id FROM grape_t_channel_sender_identity "
                  "WHERE installation_id=? AND platform_user_id=?",
                  (installation_id, platform_user_id))
        row = c.fetchone()
    return str(row[0]) if row and row[0] else ""


def sender_identity_bind(installation_id: str, platform_user_id: str,
                         stable_id: str, user_id: str) -> None:
    with _any_tx() as c:
        cur = c.execute("UPDATE grape_t_channel_sender_identity SET user_id=?, "
                        "platform_stable_user_id=? WHERE installation_id=? AND platform_user_id=?",
                        (user_id, stable_id or "", installation_id, platform_user_id))
        if int(getattr(cur, "rowcount", 0) or 0) <= 0:
            c.execute("INSERT OR IGNORE INTO grape_t_channel_sender_identity "
                      "(installation_id, platform_user_id, platform_stable_user_id, user_id) "
                      "VALUES (?,?,?,?)",
                      (installation_id, platform_user_id, stable_id or "", user_id))


def mapped_user_by_channel(open_id: str, channel_type: str = "") -> str:
    if not open_id:
        return ""
    col = "dingtalk_user_id" if (channel_type or "") == "dingtalk" else "feishu_open_id"
    with _any_cursor() as c:
        c.execute(f"SELECT user_id FROM unified_user_mapping WHERE {col}=? LIMIT 1", (open_id,))
        row = c.fetchone()
    return str(row[0]) if row and row[0] else ""


def installation_active_configs_any() -> list[tuple]:
    with _any_cursor() as c:
        c.execute("SELECT id, config FROM grape_t_channel_installation WHERE status='active'")
        return [tuple(r) for r in (c.fetchall() or [])]


def installation_set_config_any(cfg_json: str, row_id) -> int:
    with _any_cursor(write=True) as c:
        cur = c.execute("UPDATE grape_t_channel_installation SET config=? WHERE id=?",
                        (cfg_json, row_id))
        return int(getattr(cur, "rowcount", 0) or 0)


def installation_active_installs_any() -> list[tuple]:
    with _any_cursor() as c:
        c.execute("SELECT id, scope, owner_user_id, repo_key, config, status "
                  "FROM grape_t_channel_installation WHERE status='active'")
        return [tuple(r) for r in (c.fetchall() or [])]


def installation_provider_rows_any(conn: Any = None) -> list[tuple]:
    caller_cursor = None
    if conn is not None and not db_registry.uses_own_dsn("mgmt"):
        caller_cursor = conn.cursor()
    with _owner_cursor(caller_cursor) as c:
        c.execute(_any_sql("installation_provider_active_rows"))
        return [tuple(r) for r in (c.fetchall() or [])]


def installation_status_counts_any() -> list[tuple]:
    return [tuple(r) for r in read_all_any("installation_status_counts")]


def installation_list_any() -> list[tuple]:
    return [tuple(r) for r in read_all_any("installation_list_all")]


def installation_owner_by_id_any(row_id) -> tuple | None:
    return read_one_any("installation_owner_by_id", (row_id,))


def installation_detail_by_id_any(row_id) -> tuple | None:
    return read_one_any("installation_detail_by_id", (row_id,))


def installation_set_status_any(status: str, row_id) -> int:
    return exec_any("installation_update_status", (status, row_id))


def installation_set_config_and_fingerprint_any(cfg_json: str, fingerprint: str, row_id) -> int:
    return exec_any("installation_update_config_fp", (cfg_json, fingerprint, row_id))


def installation_active_configs_by_type_any(channel_type: str) -> list[tuple]:
    return [tuple(r) for r in read_all_any("installation_active_configs_by_type",
                                           (channel_type,))]


def installation_repo_app_ids_any(repo_key: str) -> set[str]:
    return {str(r[0]) for r in read_all_any("installation_repo_app_ids", (repo_key,)) if r[0]}


def installation_repo_keys_by_app_any(app_id: str) -> list[str]:
    return [r[0] for r in read_all_any("installation_repo_keys_by_app", (app_id,)) if r[0]]


def installation_user_active_rows_any(owner_user_id: Any, cursor: Any = None) -> list[tuple]:
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("installation_user_active_rows"), (str(owner_user_id),))
        return [tuple(r) for r in (c.fetchall() or [])]


_NOTIFY_PREF_FIELDS = (
    "master", "kind_task", "kind_awaiting", "kind_pending_review",
    "kind_done", "kind_error", "kind_handoff_alert", "kind_pipeline_failed",
)


def _notify_pref_dicts(rows) -> list[dict]:
    keys = ("user_id", "repo_key") + _NOTIFY_PREF_FIELDS
    return [dict(zip(keys, tuple(r))) for r in (rows or [])]


def notify_pref_rows_any(user_id: Any, repo_key: str = "", cursor: Any = None) -> list[dict]:
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("notify_pref_rows_both"), (str(user_id), str(repo_key or "")))
        return _notify_pref_dicts(c.fetchall() or [])


def notify_pref_list_by_user_any(user_id: Any) -> list[dict]:
    return _notify_pref_dicts(read_all_any("notify_pref_list_by_user", (str(user_id),)))


def notify_pref_list_by_users_any(user_ids: list[Any]) -> list[dict]:
    uids = list(dict.fromkeys(str(u) for u in (user_ids or []) if str(u)))
    if not uids:
        return []
    marks = ", ".join("?" for _ in uids)
    with _any_cursor() as c:
        c.execute(
            "SELECT user_id, repo_key, master, kind_task, kind_awaiting, "
            "kind_pending_review, kind_done, kind_error, kind_handoff_alert, "
            "kind_pipeline_failed FROM grape_t_notify_pref "
            f"WHERE user_id IN ({marks})", tuple(uids))
        return _notify_pref_dicts(c.fetchall() or [])


def _notify_pref_bool(value: Any):
    if value is None:
        return None
    if isinstance(value, bool):
        return 1 if value else 0
    return 1 if bool(value) else 0


def notify_pref_save_any(user_id: Any, repo_key: str, fields: dict) -> None:
    updates = {k: _notify_pref_bool(v) for k, v in (fields or {}).items()
               if k in _NOTIFY_PREF_FIELDS}
    if not updates:
        return
    uid = str(user_id)
    rk = str(repo_key or "")
    cols = ["user_id", "repo_key"] + list(updates)
    marks = ", ".join("?" for _ in cols)
    set_sql = ", ".join(f"{col}=excluded.{col}" for col in updates)
    with _any_cursor(write=True) as c:
        c.execute(
            "INSERT INTO grape_t_notify_pref (" + ", ".join(cols) + ", updated_at) "
            "VALUES (" + marks + ", datetime('now')) "
            "ON CONFLICT(user_id, repo_key) DO UPDATE SET "
            + set_sql + ", updated_at=datetime('now')",
            (uid, rk) + tuple(updates.values()))


def notify_pref_delete_repo_any(user_id: Any, repo_key: str) -> int:
    if not str(repo_key or ""):
        return 0
    return int(exec_any("notify_pref_delete_repo", (str(user_id), str(repo_key))) or 0)


def installation_id_by_user_app_any(app_id: str, owner_user_id: str) -> str:
    if not app_id or not owner_user_id:
        return ""
    row = read_one_any("installation_user_id_by_app", (str(app_id), str(owner_user_id)))
    return str(row[0]) if row and row[0] else ""


def sender_identities_by_installation(installation_id: str) -> list[tuple]:
    if not installation_id:
        return []
    return [tuple(r) for r in read_all_any("installation_sender_identities",
                                           (str(installation_id),))]


def installation_p2p_chat_ids_any(installation_id: Any, cursor: Any = None) -> list[tuple]:
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("chat_binding_p2p_channels"), (str(installation_id),))
        return [tuple(r) for r in (c.fetchall() or [])]


def outbound_card_put_any(out_track_id: str, installation_id: str = "",
                          channel_type: str = "dingtalk", channel_chat_id: str = "",
                          chat_type: str = "p2p", sender_staff_id: str = "",
                          card_template_id: str = "",
                          cursor: Any = None) -> int:
    with _owner_write_cursor(cursor) as c:
        cur = c.execute(_any_sql("outbound_card_put"),
                        (out_track_id, installation_id, channel_type, channel_chat_id,
                         chat_type, sender_staff_id, card_template_id))
        return int(getattr(cur, "rowcount", 0) or 0)


def outbound_card_chat_row_any(out_track_id: str, cursor: Any = None) -> Any | None:
    with _owner_cursor(cursor) as c:
        c.execute(_any_sql("outbound_card_chat_row"), (out_track_id,))
        return c.fetchone()












def gsb_registry_ddl() -> str:
    return (
        "CREATE TABLE IF NOT EXISTS gsb_service_registry (\n"
        "    service_name   TEXT PRIMARY KEY,\n"
        "    base_url       TEXT NOT NULL,\n"
        "    health_url     TEXT,\n"
        "    version        TEXT DEFAULT '1',\n"
        "    status         TEXT DEFAULT 'online',\n"
        "    last_heartbeat REAL DEFAULT 0,\n"
        "    metadata       TEXT DEFAULT '{}'\n"
        ")"
    )


def ensure_gsb_registry_schema() -> None:
    with _any_cursor(write=True) as c:
        c.execute(gsb_registry_ddl())
        try:
            c.execute("ALTER TABLE gsb_service_registry "
                      "ADD COLUMN version TEXT DEFAULT '1'")
        except Exception as exc:  
            log.debug(f"gsb registry version column already present: {exc}")


def _any_dict_rows(name: str, params: tuple = ()) -> list[dict[str, Any]]:
    with _any_cursor() as c:
        c.execute(_any_sql(name), params)
        rows = list(c.fetchall() or [])
        cols = [d[0] for d in c.description] if c.description else []
    if not rows:
        return []
    if hasattr(rows[0], "keys"):
        return [dict(r) for r in rows]
    return [dict(zip(cols, r)) for r in rows]


def gsb_register(name: str, base_url: str, health_url: Any, version: str,
                 last_heartbeat: float, metadata_json: str) -> int:
    return exec_any("gsb_service_upsert",
                    (name, base_url, health_url, version, last_heartbeat, metadata_json))


def gsb_heartbeat(name: str, last_heartbeat: float) -> int:
    return exec_any("gsb_service_heartbeat", (last_heartbeat, name))


def gsb_discover_row(name: str) -> dict[str, Any]:
    rows = _any_dict_rows("gsb_service_online_row", (name,))
    return rows[0] if rows else {}


def gsb_online_services(cutoff: float) -> list[dict[str, Any]]:
    return _any_dict_rows("gsb_services_online", (cutoff,))


def gsb_instances(service: str, cutoff: float, include_offline: bool = False) -> list[dict[str, Any]]:
    pattern = f"{service}@%"
    if include_offline:
        return _any_dict_rows("gsb_instances", (service, pattern))
    return _any_dict_rows("gsb_instances_online", (service, pattern, cutoff))


def gsb_all_services(include_offline: bool = True) -> list[dict[str, Any]]:
    name = "gsb_services_all" if include_offline else "gsb_services_online_only"
    return _any_dict_rows(name)


def gsb_mark_offline(name: str) -> int:
    return exec_any("gsb_service_mark_offline", (name,))


def gsb_purge_stale(cutoff: float) -> int:
    return exec_any("gsb_service_purge_stale", (cutoff,))









def feedback_external_sync_page(after_id: Any, limit: int) -> list[tuple]:
    if limit is None or int(limit) <= 0:
        return []
    return [tuple(r) for r in read_all_any(
        "feedback_external_sync_rows", (after_id, int(limit)))]


def feedback_mark_status_if_live(fid: Any, status: str) -> int:
    return exec_any("feedback_external_mark_status", (status, fid))


def feedback_internal_sync_page(after_id: Any, limit: int) -> list[tuple]:
    if limit is None or int(limit) <= 0:
        return []
    return [tuple(r) for r in read_all_any(
        "feedback_internal_sync_page", (after_id, int(limit)))]


def feedback_apply_statuses(pairs: list[tuple]) -> int:
    todo = [(status, fid) for status, fid in (pairs or [])]
    if not todo:
        return 0
    done = 0
    with _any_tx() as c:
        for status, fid in todo:
            c.execute(_any_sql("feedback_internal_set_status"), (status, fid))
            done += 1
    return done










def feedback_pending_conversions(limit: int) -> list[tuple]:
    return [tuple(r) for r in read_all_any("feedback_pending_rows", (int(limit),))]


def feedback_purge_voice_rows(cutoff: str) -> int:
    tag = str(cutoff or "").strip()
    if not tag:
        return 0
    return int(exec_any("feedback_voice_purge", (tag,)) or 0)


def feedback_mark_converted(items: list[tuple]) -> int:
    todo = [tuple(it) for it in (items or [])]
    if not todo:
        return 0
    done = 0
    with _any_tx() as c:
        for url, number, converted_at, fid in todo:
            c.execute(_any_sql("feedback_mark_converted"), (url, number, converted_at, fid))
            
            done += int(getattr(c, "rowcount", 0) or 0)
    return done


def feedback_claim_row(claim_value: str, fid) -> bool:
    with _any_tx() as c:
        c.execute(_any_sql("feedback_claim_row"), (claim_value, fid))
        return int(getattr(c, "rowcount", 0) or 0) == 1


def feedback_release_claim(fid, prefix: str) -> int:
    with _any_tx() as c:
        c.execute(_any_sql("feedback_release_claim"), (fid, f"{prefix}%"))
        return int(getattr(c, "rowcount", 0) or 0)


def feedback_list_claims(prefix: str) -> list[tuple]:
    return [tuple(r) for r in read_all_any("feedback_list_claims", (f"{prefix}%",))]


def feedback_mark_converted_from_claim(items: list[tuple], prefix: str) -> int:
    todo = [tuple(it) for it in (items or [])]
    if not todo:
        return 0
    done = 0
    with _any_tx() as c:
        for url, number, converted_at, fid in todo:
            c.execute(_any_sql("feedback_mark_converted_from_claim"),
                      (url, number, converted_at, fid, f"{prefix}%"))
            done += int(getattr(c, "rowcount", 0) or 0)
    return done


def _now_utc_text() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def feedback_issue_quota_count(quota_key: str, window_start: str) -> int:
    row = read_one_any("feedback_issue_quota_get",
                       (str(quota_key or ""), str(window_start or "")))
    return int(row[0] or 0) if row else 0


_QUOTA_ERR_WARN_AT = [0.0]



_QUOTA_ERR_WARN_INTERVAL_S = 600


def feedback_issue_quota_acquire(quota_key: str, window_start: str, limit: int) -> str:
    limit = int(limit or 0)
    if limit <= 0:
        return "ok"
    key = str(quota_key or "")
    window = str(window_start or "")
    now = _now_utc_text()
    try:
        exec_any("feedback_issue_quota_insert", (key, window, now))
        return "ok" if exec_any("feedback_issue_quota_bump",
                                (now, key, window, limit)) > 0 else "throttled"
    except Exception as e:  
        import time as _time
        if _time.time() - _QUOTA_ERR_WARN_AT[0] >= _QUOTA_ERR_WARN_INTERVAL_S:
            _QUOTA_ERR_WARN_AT[0] = _time.time()
            log.warning(f"feedback_issue_quota_acquire failed (key={key}): {e}")
        return "error"


def feedback_issue_quota_release(quota_key: str, window_start: str) -> int:
    return int(exec_any("feedback_issue_quota_release",
                       (_now_utc_text(), str(quota_key or ""),
                        str(window_start or ""))) or 0)


def feedback_issue_quota_ready() -> bool:
    try:
        read_one_any("feedback_quota_probe_table", ())
        read_one_any("feedback_quota_probe_column", ())
        return True
    except Exception as e:  
        log.debug(f"feedback_issue_quota_ready: probe failed: {e}")
        return False


def feedback_issue_quota_purge(window_before: str) -> int:
    return int(exec_any("feedback_issue_quota_purge", (str(window_before or ""),)) or 0)


def feedback_mark_throttled(row_ids, claim_prefix: str, handler: str = "feedback-dedupe",
                            remark: str = "") -> int:
    todo = [rid for rid in (row_ids or [])]
    if not todo:
        return 0
    now = _now_utc_text()
    done = 0
    with _any_tx() as c:
        for rid in todo:
            c.execute(_any_sql("feedback_mark_throttled"),
                      (str(handler or ""), str(remark or ""), now, rid,
                       f"{claim_prefix}%"))
            done += int(getattr(c, "rowcount", 0) or 0)
    return done


def feedback_mark_integrity_failed(items, claim_prefix: str,
                                   handler: str = "utf8-integrity",
                                   remark: str = "") -> int:
    """单已落地但回读内容被降级：回写单号并标记 `conversion_state='integrity_failed'`。

    `items` 为 `[(issue_url, issue_number, converted_at, id)]`。写回单号是必需的——
    单已经建出来，只标失败不写回会让下一轮再建一条重复单；标记状态使其退出待转换
    队列，行留库可查（原文仍在 title/description，供人工恢复）。
    """
    todo = [tuple(it) for it in (items or [])]
    if not todo:
        return 0
    now = _now_utc_text()
    done = 0
    with _any_tx() as c:
        for url, number, converted_at, rid in todo:
            c.execute(_any_sql("feedback_mark_integrity_failed"),
                      (str(url or ""), str(number or ""), str(converted_at or ""),
                       str(handler or ""), str(remark or ""), now, rid,
                       f"{claim_prefix}%"))
            done += int(getattr(c, "rowcount", 0) or 0)
    return done


def feedback_set_defect_fingerprint(row_ids, fingerprint: str) -> int:
    fp = str(fingerprint or "")
    if not fp:
        return 0
    done = 0
    with _any_tx() as c:
        for rid in (row_ids or []):
            c.execute(_any_sql("feedback_set_defect_fp"), (fp, rid))
            done += int(getattr(c, "rowcount", 0) or 0)
    return done


def feedback_bump_convert_fail(fid) -> int:
    with _any_tx() as c:
        c.execute(_any_sql("feedback_bump_convert_fail"), (fid,))
        c.execute(_any_sql("feedback_convert_fail_count"), (fid,))
        row = c.fetchone()
    return int(row[0] or 0) if row else 0






from src.domains.mgmt.user.repo_manager import UpstreamAPIError  

__all_error_exports__ = ("UpstreamAPIError",)








def task_token(task: dict) -> str:
    from src.domains.mgmt.user.db import get_task_token as _impl

    return _impl(task)


def grape_account_by_username(username: str) -> dict | None:
    from src.domains.mgmt.auth.grape_account_db import (
        get_grape_account_by_username as _impl,
    )

    return _impl(username)

def managed_repos_for_user(user_id: int, org_id: int = 0,
                           personal_org: bool = False) -> list[dict]:
    from src.domains.mgmt.user.db import get_managed_repos as _impl

    return _impl(user_id, org_id, personal_org)










def meta_value(key: str) -> str:
    from src.domains.mgmt.user.db import get_meta_value as _impl

    return _impl(key)


def set_meta_value(key: str, value: str):
    from src.domains.mgmt.user.db import set_meta_value as _impl

    return _impl(key, value)


def repo_token_with_refresh(repo_key: str) -> str:
    from src.domains.mgmt.user.db import get_repo_token_with_refresh as _impl

    return _impl(repo_key)


def github_token(repo_key: str = "") -> str:
    from src.domains.mgmt.user.db import get_github_token as _impl

    return _impl(repo_key)


def skill_by_id(skill_id, *, raise_on_error: bool = False) -> dict | None:
    from src.domains.mgmt.user.db import get_skill_by_id as _impl

    return _impl(skill_id, raise_on_error=raise_on_error)


def trusted_proxies() -> list[str]:
    from src.domains.mgmt.auth.client_ip import trusted_proxies as _impl

    return _impl()


def repo_scene(repo_key: str) -> str:
    from src.domains.mgmt.user.db import get_repo_scene as _impl

    return _impl(repo_key)


def resolve_repo_default_scene(repo_key: str) -> dict:
    """统一仓库默认场景解析（复用 pipeline_config 单一 resolver）。"""
    from src.domains.mgmt.pipeline_config import resolve_repo_default_scene as _impl

    return _impl(repo_key)


def resolve_skill_id(skill_name: str, owner_id: str = "", repo_key: str = "",
                     user_id: str | int = "", allow_user: bool = True) -> int:
    from src.domains.mgmt.user.db import resolve_skill_id as _impl

    return _impl(skill_name, owner_id, repo_key, user_id, allow_user)


def all_bot_usernames() -> list[str]:
    from src.domains.mgmt.user.db import get_all_bot_usernames as _impl

    return _impl()


def skill_path(skill_id) -> str:
    from src.domains.mgmt.user.db import get_skill_path as _impl

    return _impl(skill_id)


def server_base_url() -> str:
    from src.domains.mgmt.user.db import get_server_base_url as _impl

    return _impl()



get_meta_value = meta_value
get_repo_token_with_refresh = repo_token_with_refresh
get_github_token = github_token
get_skill_by_id = skill_by_id
def default_fallback_scene(repo_key: str) -> str:
    from src.domains.mgmt.user.db import get_default_fallback_scene as _impl

    return _impl(repo_key)


def scene_recommend_config(repo_key: str) -> dict:
    """仓库智能推荐配置（fallback_scene + rules）。"""
    from src.domains.mgmt.user.db import get_scene_recommend_config as _impl

    return _impl(repo_key)


get_repo_scene = repo_scene
get_default_fallback_scene = default_fallback_scene
get_scene_recommend_config = scene_recommend_config
get_all_bot_usernames = all_bot_usernames
get_skill_path = skill_path
get_server_base_url = server_base_url


def get_configured_server_base_url() -> str:
    from src.domains.mgmt.user.db import get_configured_server_base_url as _impl

    return _impl()


def resolve_trusted_base_url(host: str, forwarded_host: str = "",
                             forwarded_proto: str = "") -> str:
    from src.domains.mgmt.user.db import resolve_trusted_base_url as _impl

    return _impl(host, forwarded_host, forwarded_proto)







def credential_list(user_id: "int | str", include_unreadable: bool = False,
                    read_only: bool = False) -> list[dict]:
    from src.domains.mgmt.user.db import get_credentials as _impl

    return _impl(user_id, include_unreadable, read_only)


def gitcode_token(repo_key: str = "", user_id: str = "") -> str:
    from src.domains.mgmt.user.db import get_gitcode_token as _impl

    return _impl(repo_key, user_id)


def repo_bot_token(repo_key: str = "") -> str:
    from src.domains.mgmt.user.db import get_repo_bot_token as _impl

    return _impl(repo_key)


def repo_bot_token_no_global(repo_key: str) -> str:
    from src.domains.mgmt.user.db import get_repo_bot_token_no_global as _impl

    return _impl(repo_key)


def repo_token_for(repo_key: str) -> str:
    from src.domains.mgmt.user.db import get_repo_token_for as _impl

    return _impl(repo_key)


def global_bot_token_for(provider: str) -> str:
    from src.domains.mgmt.user.db import get_global_bot_token_for as _impl

    return _impl(provider)


def global_bot_token_source(provider: str) -> str:
    from src.domains.mgmt.user.db import global_bot_token_source as _impl

    return _impl(provider)


def global_gitcode_bot_token() -> str:
    from src.domains.mgmt.user.db import _get_global_bot_token as _impl

    return _impl()


def global_github_bot_token() -> str:
    from src.domains.mgmt.user.db import get_global_github_bot_token as _impl

    return _impl()


def repo_credential_value(repo_key: str, cred_type: str) -> str:
    from src.domains.mgmt.user.db import get_repo_credential_value as _impl

    return _impl(repo_key, cred_type)


def repo_secret_decrypt(raw: str) -> str:
    from src.domains.mgmt.user.db import _decrypt_repo_secret as _impl

    return _impl(raw)


def repo_secret_encrypt(plain: str) -> str:
    from src.domains.mgmt.user.db import _encrypt_repo_secret as _impl

    return _impl(plain)



get_credentials = credential_list
get_gitcode_token = gitcode_token
get_repo_bot_token = repo_bot_token
get_repo_bot_token_no_global = repo_bot_token_no_global
get_repo_token_for = repo_token_for
get_global_bot_token_for = global_bot_token_for
_get_global_bot_token = global_gitcode_bot_token
get_global_github_bot_token = global_github_bot_token
get_repo_credential_value = repo_credential_value
_decrypt_repo_secret = repo_secret_decrypt
get_task_token = task_token










def is_org_personal(org_id) -> bool:
    from src.domains.mgmt.user.org_db import is_org_personal as _impl

    return _impl(org_id)


def is_org_personal_read(org_id) -> bool:
    from src.domains.mgmt.user.org_db import is_org_personal_read as _impl

    return _impl(org_id)


def get_org_id_by_repo_key(repo_key: str) -> str:
    from src.domains.mgmt.user.org_db import get_org_id_by_repo_key as _impl

    return _impl(repo_key)






def member_org_ids(user_id) -> set:
    from src.domains.mgmt.repo_visibility import member_org_ids as _impl

    return _impl(user_id)


def repo_org_ids(repo_key: str) -> list[str]:
    from src.domains.mgmt.user.org_db import repo_org_ids as _impl

    return _impl(repo_key)


def user_context_repo_keys(user_id) -> set:
    from src.domains.mgmt.repo_visibility import user_context_repo_keys as _impl

    return _impl(user_id)


def org_managed_repos(user_id, org_id: str = "") -> list[dict]:
    from src.domains.mgmt.repo_visibility import org_managed_repos as _impl

    return _impl(user_id, org_id)


def repo_readable_by_membership(user_id, repo_key: str) -> bool:
    from src.domains.mgmt.repo_visibility import repo_readable_by_membership as _impl

    return _impl(user_id, repo_key)


def has_user_repo_relation(user_id, repo_key: str) -> bool:
    from src.domains.mgmt.repo_visibility import has_user_repo_relation as _impl

    return _impl(user_id, repo_key)


def visible_repo_keys(user_id, org_id: str = "") -> list[str]:
    from src.domains.mgmt.repo_visibility import visible_repo_keys as _impl

    return _impl(user_id, org_id)


def readable_repo_key_subset(user_id, repo_keys) -> set[str]:
    from src.domains.mgmt.repo_visibility import readable_repo_key_subset as _impl

    return _impl(user_id, repo_keys)


def get_user_repos(user_id: int, org_id: int = 0) -> list[dict]:
    from src.domains.mgmt.user.db import get_user_repos as _impl

    return _impl(user_id, org_id)


def get_managed_repos(user_id: int, org_id: int = 0, personal_org: bool = False) -> list[dict]:
    from src.domains.mgmt.user.db import get_managed_repos as _impl

    return _impl(user_id, org_id, personal_org)


def list_owned_managed_repos(owner_names: list[str]) -> list[str]:
    from src.domains.mgmt.user.db import list_owned_managed_repos as _impl

    return _impl(owner_names)


def webhook_state(repo_key: str) -> str:
    from src.domains.mgmt.user.db import webhook_state as _impl

    return _impl(repo_key)


def dispatch_user_id_mode() -> str:
    from src.domains.mgmt.auth.dispatch_identity import current_mode

    return current_mode().value


def dispatch_identity(*, task_user_id="", account_name="", actor_name=""):
    from src.domains.mgmt.auth.dispatch_identity import dispatch_identity as _impl

    return _impl(task_user_id=task_user_id, account_name=account_name,
                 actor_name=actor_name)


def resolve_actor_user_id(*, task_user_id="", account_name="", actor_name=""):
    from src.domains.mgmt.auth.dispatch_identity import resolve_identity as _impl

    return _impl(task_user_id=task_user_id, account_name=account_name,
                 actor_name=actor_name)


def user_can_access_repo(user_id, repo_key: str) -> bool:
    uid = str(user_id or "").strip()
    rk = str(repo_key or "").strip()
    if not uid or not rk:
        return False
    try:
        return any((r.get("repo_key") or "") == rk
                   for r in (get_managed_repos(uid) or []))
    except Exception:  
        return False


def get_host_user_id(repo_key: str):
    from src.domains.mgmt.user.db import get_host_user_id as _impl

    return _impl(repo_key)


def credential_workflows_write(user_id: str, provider: str):
    from src.domains.mgmt.user.repo_manager import credential_workflows_write as _impl

    return _impl(user_id, provider)


def github_token_scopes(token: str):
    from src.domains.mgmt.user.repo_manager import get_github_token_scopes as _impl

    return _impl(token)


def workflow_token_scopes(provider: str, token: str):
    from src.domains.mgmt.user.repo_manager import (
        probe_workflow_token_scopes as _impl,
    )

    return _impl(provider, token)


def repo_requires_workflow_write(repo_key: str) -> bool:
    from src.domains.mgmt.user.repo_manager import (
        repo_requires_workflow_write as _impl,
    )

    return _impl(repo_key)


def workflow_probe_token(repo_key: str) -> str:
    from src.domains.mgmt.user.repo_manager import workflow_probe_token as _impl

    return _impl(repo_key)


def workflows_capability_for_credential(repo_key: str, provider: str,
                                        credential_source: str = "",
                                        user_id: str = "") -> dict:
    from src.domains.mgmt.user.repo_manager import (
        workflows_capability_for_credential as _impl,
    )

    return _impl(repo_key, provider, credential_source, user_id=user_id)


def get_node_by_tag(scene_id: str, tag: str, repo_key: str = "",
                    user_id: int = 0):
    from src.domains.mgmt.pipeline_config import get_node_by_tag as _impl
    return _impl(scene_id, tag, repo_key=repo_key, user_id=user_id)


def resolve_skill_dispatch(skill_name: str, skill_id: int = 0, repo_key: str = "",
                           user_id: "str | int" = "", scene_id: str = "",
                           node_tag: str = "", agent_type: str = "",
                           allow_user: bool = False) -> dict:
    from src.domains.mgmt.user.db import resolve_skill_dispatch as _impl

    return _impl(skill_name, skill_id, repo_key, user_id, scene_id, node_tag,
                 agent_type, allow_user)


def skill_dispatch_binding_error() -> type:
    from src.domains.mgmt.user.db import SkillDispatchBindingError as _impl

    return _impl


def get_browser_callback_url() -> str:
    from src.domains.mgmt.user.db import get_browser_callback_url as _impl

    return _impl()


def github_req(method: str, url: str, token: str = "", body: dict | None = None,
               timeout: "float | None" = None):
    from src.domains.mgmt.user.repo_manager import _github_req as _impl

    if timeout is None:
        return _impl(method, url, token, body)
    return _impl(method, url, token, body, timeout=timeout)



_github_req = github_req




def get_host_detail(repo_key: str) -> Any:
    from src.domains.mgmt.user.db import get_host_detail as _impl

    return _impl(repo_key)


def dashboard_host_health_any(repo_key: str) -> dict:
    out: dict = {"webhook_state": None, "host_detail": None, "push_health": None}
    try:
        out["webhook_state"] = webhook_state(repo_key)
    except Exception as _e:
        log.warning(f"dashboard: webhook state unavailable ({repo_key}): {_e}")
    try:
        out["host_detail"] = get_host_detail(repo_key)
    except Exception as _e:
        log.warning(f"dashboard: host detail unavailable ({repo_key}): {_e}")
    try:
        out["push_health"] = push_credential_health_any(repo_key)
    except Exception as _e:
        log.warning(f"dashboard: push credential health unavailable ({repo_key}): {_e}")
    return out


def get_host_failure(repo_key: str) -> Any:
    from src.domains.mgmt.user.db import get_host_failure as _impl

    return _impl(repo_key)


def upsert_host_failure(repo_key: str, status: str = "", step: str = "",
                        error: str = "", provider: str = "") -> bool:
    from src.domains.mgmt.user.db import upsert_host_failure as _impl

    return _impl(repo_key, status, step, error, provider)


def set_host_status(repo_key: str, status: str = '', step: str = '', error: str = '') -> Any:
    from src.domains.mgmt.user.db import set_host_status as _impl

    return _impl(repo_key, status, step, error)


def managed_webhook_id(repo_key: str) -> Any:
    from src.domains.mgmt.user.db import _get_managed_webhook_id as _impl

    return _impl(repo_key)


def is_server_base_url_configured() -> Any:
    from src.domains.mgmt.user.db import is_server_base_url_configured as _impl

    return _impl()


def get_server_base_url_warning() -> Any:
    from src.domains.mgmt.user.db import get_server_base_url_warning as _impl

    return _impl()


def get_worker_connect_url() -> Any:
    from src.domains.mgmt.user.db import get_worker_connect_url as _impl

    return _impl()


def get_business_api_url() -> Any:
    from src.domains.mgmt.user.db import get_business_api_url as _impl

    return _impl()


def get_url_split_warning() -> Any:
    from src.domains.mgmt.user.db import get_url_split_warning as _impl

    return _impl()


def invalidate_global_bot_cache() -> Any:
    from src.domains.mgmt.user.db import _invalidate_global_bot_cache as _impl

    return _impl()


def is_known_engine_name(name: str) -> Any:
    from src.domains.mgmt.user.db import is_known_engine_name as _impl

    return _impl(name)


def get_skill_object_key(skill_id) -> Any:
    from src.domains.mgmt.user.db import get_skill_object_key as _impl

    return _impl(skill_id)


def engine_ref_snapshot(runtime_id: int, pool_engine_ids: str = '') -> Any:
    from src.domains.mgmt.user.db import engine_ref_snapshot as _impl

    return _impl(runtime_id, pool_engine_ids)


def get_host_vcs_username(repo_key: str, provider: str = '') -> Any:
    from src.domains.mgmt.user.db import get_host_vcs_username as _impl

    return _impl(repo_key, provider)


def get_global_bot_usernames_for(provider: str) -> Any:
    from src.domains.mgmt.user.db import get_global_bot_usernames_for as _impl

    return _impl(provider)


def get_global_bot_account_identity(provider: str, username: str) -> Any:
    from src.domains.mgmt.user.db import get_global_bot_token_for as _token_for

    try:
        token = _token_for(provider) or ""
    except Exception as e:  
        log.debug(f"global bot identity: token lookup failed "
                  f"(provider={provider} username={username}): {type(e).__name__}: {e}")
        return None
    if not token:
        log.debug(f"global bot identity: no bot token configured "
                  f"(provider={provider} username={username})")
        return None
    try:
        from src.domains.mgmt.vcs.factory import create_provider

        info = create_provider(provider).verify_token(token) or {}
    except Exception as e:  
        log.debug(f"global bot identity: verify_token failed "
                  f"(provider={provider} username={username}): {type(e).__name__}: {e}")
        return None
    if not isinstance(info, dict):
        log.debug(f"global bot identity: unexpected verify_token payload "
                  f"(provider={provider} username={username} type={type(info).__name__})")
        return None
    login = str(info.get("login") or info.get("username") or "").strip()
    acc_id = str(info.get("id") or info.get("user_id") or "").strip()
    acc_type = str(info.get("type") or info.get("account_type") or "").strip().lower()
    if not login:
        log.debug(f"global bot identity: credential login missing "
                  f"(provider={provider} username={username})")
        return None
    if login.lower() == str(username or "").strip().lower():
        return {"username": username, "id": acc_id, "type": acc_type,
                "verified": True, "id_source": "credential"}
    log.debug(f"global bot identity: registered name differs from credential login "
              f"(provider={provider} username={username} login={login})")
    return {"username": username, "type": "user", "verified": False}


def get_owner_account_identity(provider: str, owner: str, repo: str = '') -> Any:
    from src.domains.mgmt.vcs.owner_identity import resolve_owner_account as _impl

    return _impl(provider, owner, repo)


def get_runtime_id_by_engine_uid(engine_uid: str) -> Any:
    from src.domains.mgmt.user.db import get_runtime_id_by_engine_uid as _impl

    return _impl(engine_uid)


def resolve_official_checker_skill(agent_type: str) -> Any:
    from src.domains.mgmt.user.db import resolve_official_checker_skill as _impl

    return _impl(agent_type)


def list_scene_market(q: str = '', category_id: int = 0, sort: str = 'latest', featured_only: int = 0, limit: int = 0, page: int = 1, page_size: int = 20, scope: str = '', repo_key: str = '', user_id: int = 0, cat_l1_id: int = 0, cat_l2_id: int = 0) -> Any:
    from src.domains.mgmt.user.db import list_scene_market as _impl

    return _impl(q, category_id, sort, featured_only, limit, page, page_size, scope, repo_key, user_id, cat_l1_id, cat_l2_id)


def get_all_managed_repos() -> Any:
    from src.domains.mgmt.user.db import get_all_managed_repos as _impl

    return _impl()


def remove_managed_repo(repo_key: str) -> Any:
    from src.domains.mgmt.user.db import remove_managed_repo as _impl

    return _impl(repo_key)


def get_credential(user_id: 'int | str', provider: str, kind: str = '', diagnostics: 'dict | None' = None) -> Any:
    from src.domains.mgmt.user.db import get_credential as _impl

    return _impl(user_id, provider, kind, diagnostics)


def get_skill_hash_by_key(skill_name: str, scope: str, owner_id: str = '') -> Any:
    from src.domains.mgmt.user.db import get_skill_hash_by_key as _impl

    return _impl(skill_name, scope, owner_id)


def get_skill_hashes_by_name_scope(skill_name: str, scope: str) -> Any:
    from src.domains.mgmt.user.db import get_skill_hashes_by_name_scope as _impl

    return _impl(skill_name, scope)


def get_skill_hash_by_id(skill_id: int) -> Any:
    from src.domains.mgmt.user.db import get_skill_hash_by_id as _impl

    return _impl(skill_id)


def get_skill_content_hash(skill_name: str, scope: str = 'official') -> Any:
    from src.domains.mgmt.user.db import get_skill_content_hash as _impl

    return _impl(skill_name, scope)


def update_skill_content_hash(skill_id: int, content_hash: str, file_path: str = '') -> Any:
    from src.domains.mgmt.user.db import update_skill_content_hash as _impl

    return _impl(skill_id, content_hash, file_path)


def list_temp_uploaded_files_before(hours: int = 24) -> Any:
    from src.domains.mgmt.user.db import list_temp_uploaded_files_before as _impl

    return _impl(hours)


def hard_delete_uploaded_file(file_id: int) -> Any:
    from src.domains.mgmt.user.db import hard_delete_uploaded_file as _impl

    return _impl(file_id)


def invalidate_user_repos(user_id: 'str | int') -> Any:
    from src.domains.mgmt.user.db import invalidate_user_repos as _impl

    return _impl(user_id)



_get_managed_webhook_id = managed_webhook_id
_invalidate_global_bot_cache = invalidate_global_bot_cache





def get_grape_account_by_id(user_id: 'str | int') -> Any:
    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id as _impl

    return _impl(user_id)


def get_grape_account_by_id_read(user_id: 'str | int') -> Any:
    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id_read as _impl

    return _impl(user_id)


def get_grape_account_by_username(username: str) -> Any:
    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_username as _impl

    return _impl(username)


def get_user_identities(grape_user_id: 'str | int', strict: bool = False) -> list:
    from src.domains.mgmt.auth.grape_account_db import get_user_identities as _impl

    return _impl(grape_user_id, strict)


def list_platform_links(grape_user_id: 'str | int', strict: bool = False,
                        read_only: bool = False) -> list:
    from src.domains.mgmt.auth.grape_account_db import list_platform_links as _impl

    return _impl(grape_user_id, strict, read_only)


def resolve_user_id_by_platform_login(provider: str, platform_login: str) -> Any:
    from src.domains.mgmt.auth.grape_account_db import resolve_user_id_by_platform_login as _impl

    return _impl(provider, platform_login)


def resolve_user_id_by_pat_login(provider: str, platform_login: str) -> Any:
    from src.domains.mgmt.auth.grape_account_db import resolve_user_id_by_pat_login as _impl

    return _impl(provider, platform_login)


def has_refresh_token(user_id: 'str | int', provider: str) -> bool:
    from src.domains.mgmt.auth.grape_account_db import _has_refresh_token as _impl

    return _impl(user_id, provider)


def get_repo_admin_identity(user: dict, repo_key: str) -> Any:
    from src.domains.mgmt.auth.repo_roles import get_repo_admin_identity as _impl

    return _impl(user, repo_key)


def log_audit(event_type: str, user_id: 'str | int' = 0, operator_id: 'str | int' = 0,
              ip: str = '', detail: 'dict | None' = None) -> None:
    from src.domains.mgmt.auth.audit import log_audit as _impl

    return _impl(event_type, user_id=user_id, operator_id=operator_id, ip=ip, detail=detail)


def count_recent_events(event_type: str, since_seconds: 'float | None' = None,
                        repo_key: str = "") -> int:
    from src.domains.mgmt.auth.audit import count_recent_events as _impl

    return _impl(event_type, since_seconds=since_seconds, repo_key=repo_key)


def encrypt(plaintext: str) -> str:
    from src.domains.mgmt.auth.credential_crypto import encrypt as _impl

    return _impl(plaintext)


def decrypt(encrypted: str) -> str:
    from src.domains.mgmt.auth.credential_crypto import decrypt as _impl

    return _impl(encrypted)


def list_providers() -> list[str]:
    from src.domains.mgmt.auth.providers import list_providers as _impl

    return _impl()


def invalidate_provider_cache() -> None:
    from src.domains.mgmt.auth.providers import invalidate_provider_cache as _impl

    return _impl()



_has_refresh_token = has_refresh_token











def filter_repos(user_id: int, repos: list[dict], org_id: int = 0) -> list[dict]:
    from src.domains.mgmt.routes.repos import _filter_repos as _impl

    return _impl(user_id, repos, org_id=org_id)


def check_repo_member(user: dict, repo_key: str) -> None:
    from src.domains.mgmt.routes.knowledge import _check_repo_member as _impl

    return _impl(user, repo_key)


def resolve_repo_key(repo: str) -> str:
    from src.domains.mgmt.routes.knowledge import _resolve_repo_key as _impl

    return _impl(repo)


async def dispatch_finding_core(exec_id: int, finding_id: str,
                                title: str = "", description: str = "",
                                scene_id: str = "", user: dict = None,
                                dedup_confirmed: bool = False,
                                dedup_confirmed_by: str = "") -> dict:
    from src.domains.mgmt.routes.autopilot import _dispatch_finding_core as _impl

    return await _impl(exec_id, finding_id, title=title, description=description,
                       scene_id=scene_id, user=user,
                       dedup_confirmed=dedup_confirmed,
                       dedup_confirmed_by=dedup_confirmed_by)


def sync_agent_tags(rid: int) -> None:
    from src.domains.mgmt.routes.settings import _sync_agent_tags as _impl

    return _impl(rid, None)


def max_content_bytes() -> int:
    from src.domains.mgmt.routes.knowledge import MAX_CONTENT_BYTES as _impl

    return int(_impl)


def format_content_limit(limit_bytes: int) -> str:
    from src.domains.mgmt.routes.knowledge import _format_content_limit as _impl

    return _impl(limit_bytes)


def content_limit_config_hint() -> str:
    from src.domains.mgmt.routes.knowledge import _CONTENT_LIMIT_CONFIG_HINT as _impl

    return _impl



_filter_repos = filter_repos
_check_repo_member = check_repo_member
_resolve_repo_key = resolve_repo_key
_dispatch_finding_core = dispatch_finding_core


def has_user_repo_row(user_id: "int | str", repo_key: str) -> bool:
    rk = str(repo_key or "").strip()
    if not rk:
        return False
    with _any_cursor() as c:
        c.execute("SELECT 1 FROM user_repos WHERE user_id=? AND repo_key=? LIMIT 1",
                  (user_id, rk))
        return bool(c.fetchone())




def pipeline_config(scene_id: str = "default", repo_key: str = "", use_cache: bool = True) -> dict:
    from src.domains.mgmt.pipeline_config import get_pipeline_config as _impl

    return _impl(scene_id, repo_key=repo_key, use_cache=use_cache) or {}


def scene_list(repo_key: str = "", limit: int = None, offset: int = 0, q: str = "",
               sort: str = "id", minimal: bool = False) -> list:
    from src.domains.mgmt.pipeline_config import get_scenes as _impl

    return _impl(repo_key=repo_key, limit=limit, offset=offset, q=q,
                 sort=sort, minimal=minimal) or []


def scene_options_for_repos(repo_keys: list, q: str = "") -> list:
    """仓库关联场景的全量去重选项（issue 列表场景筛选取值域）。

    跨域单点：调用方传入仓库键候选集（可含跨平台别名副本），按 scene_id 去重，
    q 过滤展示名/名称/描述，不分页。返回 [{id, name, scene_name}]。
    """
    from src.domains.mgmt.pipeline_config import get_scene_options_for_repos as _impl

    return _impl(repo_keys, q=q) or []


def scene_by_id(scene_id: str, repo_key: str = "") -> dict:
    from src.domains.mgmt.pipeline_config import _query_scene_by_id as _impl

    return _impl(scene_id, repo_key=repo_key) or {}


def pipeline_transition(scene_id: str, agent_role: str, repo_key: str = "") -> dict:
    from src.domains.mgmt.pipeline_config import get_pipeline_transition as _impl

    return _impl(scene_id, agent_role, repo_key=repo_key) or {}


def node_role(node: dict) -> str:
    from src.domains.mgmt.pipeline_config import node_role as _impl

    return _impl(node) or ""



get_pipeline_config = pipeline_config
get_scenes = scene_list
_query_scene_by_id = scene_by_id
get_pipeline_transition = pipeline_transition


def node_waits_for_dispatch(node: dict, next_node: dict) -> bool:
    from src.domains.mgmt.pipeline_config import (
        node_waits_for_dispatch as _impl,
    )
    return _impl(node or {}, next_node or {})










def gitcode_req(method: str, url: str, token: str = "", body: dict | None = None,
                timeout: "float | None" = None):
    from src.domains.mgmt.user.repo_manager import _req as _impl

    if timeout is None:
        return _impl(method, url, token, body)
    return _impl(method, url, token, body, timeout=timeout)


def gitcode_req_form(method: str, url: str, token: str, data):
    from src.domains.mgmt.user import repo_manager as _impl

    headers = {"Content-Type": "application/x-www-form-urlencoded",
               "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = _impl._requests.request(method, url, data=data, headers=headers, timeout=30)
    if resp.status_code >= 400:
        
        
        _retried = _impl.retry_pat_scope_403(
            method, url, token, resp,
            lambda _t: gitcode_req_form(method, url, _t, data))
        if _retried is not None:
            return _retried
        raise _impl.UpstreamAPIError(method, url, resp.status_code, resp.text,
                                    headers=getattr(resp, "headers", None))
    return resp.json() if resp.text.strip() else {}







def any_repo_credential_for_repos(repo_keys) -> bool:
    from src.domains.mgmt.user.db import any_repo_credential_for_repos as _impl

    return _impl(repo_keys)


def refresh_oauth_token(*args, **kwargs):
    from src.domains.mgmt.user.db import refresh_oauth_token as _impl

    return _impl(*args, **kwargs)


def refresh_gitcode_oauth_token(*args, **kwargs):
    from src.domains.mgmt.user.db import refresh_gitcode_oauth_token as _impl

    return _impl(*args, **kwargs)


def org_by_id(*args, **kwargs):
    from src.domains.mgmt.user.org_db import get_org as _impl

    return _impl(*args, **kwargs)


def org_by_slug(*args, **kwargs):
    from src.domains.mgmt.user.org_db import get_org_by_slug as _impl

    return _impl(*args, **kwargs)


def member_role(*args, **kwargs):
    from src.domains.mgmt.user.org_db import get_member_role as _impl

    return _impl(*args, **kwargs)


def personal_org_id(*args, **kwargs):
    from src.domains.mgmt.user.org_db import get_personal_org_id as _impl

    return _impl(*args, **kwargs)


def org_member(*args, **kwargs):
    from src.domains.mgmt.user.org_db import is_org_member as _impl

    return _impl(*args, **kwargs)



def load_org_snapshot_files(snapshot_id: str) -> tuple[dict[str, str], dict[str, dict]]:
    from src.domains.mgmt.org_context_snapshot import load_snapshot_files as _impl

    return _impl(snapshot_id)


def get_org_dispatch_snapshot(dispatch_id: str) -> dict[str, Any]:
    from src.domains.mgmt.org_dispatch import get_dispatch_snapshot as _impl

    return _impl(dispatch_id)


def org_dispatch_terminal_statuses() -> tuple[str, ...]:
    from src.domains.mgmt.org_dispatch import DISPATCH_TERMINAL as _impl

    return tuple(_impl)

def create_provider(provider: str) -> Any:
    from src.domains.mgmt.vcs import create_provider as _impl

    return _impl(provider)


def create_provider_from_repo_key(repo_key: str) -> Any:
    from src.domains.mgmt.vcs import create_provider_from_repo_key as _impl

    return _impl(repo_key)


def create_repo_kwargs(provider: str, auto_init: bool = False,
                       default_branch: str = "") -> dict:
    from src.domains.mgmt.vcs import create_repo_kwargs as _impl

    return _impl(provider, auto_init=auto_init, default_branch=default_branch)


def bot_token_status():
    from src.domains.mgmt import repo_bot_status as _impl
    return _impl


def sandbox_provider_governance_by_credential(credential_id: int) -> str:
    try:
        with db_registry.cursor("mgmt") as c:
            c.execute("SELECT provider_id FROM grape_t_sandbox_provider_workers "
                      "WHERE credential_id=? LIMIT 1", (credential_id,))
            row = c.fetchone()
            pid = str(row[0]) if row else ""
            if not pid:
                c.execute("SELECT id FROM grape_t_sandbox_provider_config "
                          "WHERE runtime_credential_id=?", (credential_id,))
                row = c.fetchone()
                pid = str(row[0]) if row else ""
            if pid:
                c.execute("SELECT template_governance FROM grape_t_sandbox_provider_config WHERE id=?",
                          (pid,))
                row = c.fetchone()
                return str(row[0] or "legacy") if row else "legacy"
    except Exception as _e:  
        log.debug(f"sandbox provider governance: mgmt DSN probe failed, fallback: {_e}")
    
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c2 = db.cursor()
            c2.execute("SELECT provider_id FROM grape_t_sandbox_provider_workers "
                       "WHERE credential_id=? LIMIT 1", (credential_id,))
            r2 = c2.fetchone()
            pid2 = str(r2[0]) if r2 else ""
            if not pid2:
                c2.execute("SELECT id FROM grape_t_sandbox_provider_config "
                           "WHERE runtime_credential_id=?", (credential_id,))
                r2 = c2.fetchone()
                pid2 = str(r2[0]) if r2 else ""
            if not pid2:
                return "legacy"
            c2.execute("SELECT template_governance FROM grape_t_sandbox_provider_config WHERE id=?",
                       (pid2,))
            r2 = c2.fetchone()
            return str(r2[0] or "legacy") if r2 else "legacy"
    except Exception:
        return "legacy"


def update_sandbox_worker_capabilities(credential_id: int, *, worker_version: str = "",
                                       job_types=None, updated_at: str = "") -> int:
    import json
    from datetime import datetime, timezone

    try:
        cid = int(credential_id or 0)
    except (TypeError, ValueError):
        return 0
    if cid <= 0:
        return 0
    declared: list[str] = []
    for item in (job_types or []):
        name = str(item or "").strip().lower()
        if name and name not in declared:
            declared.append(name)
    stamp = str(updated_at or "").strip() or datetime.now(timezone.utc).isoformat()
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("UPDATE grape_t_sandbox_provider_workers SET worker_version=?, "
                  "supported_job_types=?, capabilities_updated_at=? "
                  "WHERE credential_id=?",
                  (str(worker_version or "").strip()[:64], json.dumps(declared),
                   stamp[:64], cid))
        return int(c.rowcount or 0)



def _worker_job_contract():
    from src.kernel import worker_job_contract as _c
    return _c


def _backfill_legacy_devbox_validation(provider_ids) -> None:
    ids = [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    if not ids:
        return
    ph = ",".join("?" * len(ids))
    try:
        with db_registry.cursor_for("mgmt") as c:
            c.execute("SELECT id, runtime_credential_id FROM grape_t_sandbox_provider_config "
                      f"WHERE id IN ({ph}) AND COALESCE(platform,'')='devbox' "
                      "AND COALESCE(validation_status,'')=''", tuple(ids))
            rows = c.fetchall() or []
    except Exception as e:  
        log.warning(f"worker job claim: legacy devbox validation scan failed: {e}")
        return
    for pid, cid in rows:
        pid = str(pid or "")
        if not pid:
            continue
        try:
            
            info = requeue_provider_validation(pid, int(cid or 0), "legacy_backfill")
            if info.get("queued"):
                log.info(f"[worker-job] legacy devbox provider={pid} backfilled to "
                         f"pending + validate_cred queued "
                         f"(reason={info.get('reason')})")
        except Exception as e:  
            log.warning(f"worker job claim: legacy devbox backfill failed provider={pid}: {e}")


def claim_sandbox_probe_job(provider_ids, *, worker_name: str = "",
                            worker_version: str = "", lease_seconds=None,
                            platforms=None, max_attempts: int | None = None,
                            credential_id: int = 0, capabilities=None,
                            limit: int = 1) -> list:
    import json as _json
    import time as _time
    from src.kernel.otel import current_trace_id, feature_span, traceparent_header
    _t0 = _time.time()
    ids = [str(x) for x in (provider_ids or []) if x]
    if not ids:
        return []
    
    
    _backfill_legacy_devbox_validation(ids)
    _ct = _worker_job_contract()
    _allowed, _cap_reason = _ct.declared_job_types(capabilities, worker_version)
    if not _allowed:
        log.info(f"worker job claim filtered: credential={int(credential_id or 0)} "
                 f"reason={_cap_reason or 'NO_CAPABLE_JOB'}")
        return []
    ph = ",".join("?" * len(ids))
    from datetime import datetime, timedelta, timezone
    import os
    try:
        _default_max = _ct.max_attempts_value(
            max_attempts if max_attempts is not None
            else os.environ.get("PROBE_MAX_ATTEMPTS", ""))
    except Exception:
        _default_max = _ct.MAX_ATTEMPTS_DEFAULT
    _lease = _ct.worker_claim_lease_seconds(lease_seconds)
    _wanted = _ct.claim_limit(limit)
    _platforms = [str(x) for x in (platforms or []) if x]
    
    
    from src.domains.mgmt.claim_eligibility import claim_eligibility_sql
    _elig = claim_eligibility_sql(_allowed)
    _now = datetime.now(timezone.utc).isoformat()
    jobs: list = []
    with db_registry.cursor_for("mgmt", write=True) as c:
        
        
        
        
        
        _legacy_cutoff = (
            datetime.now(timezone.utc) - timedelta(seconds=int(_lease))
        ).isoformat()
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='queued', claimed_by='', "
            "claim_credential_id=0, lease_until='', started_at='', updated_at=? "
            "WHERE provider_id IN (" + ph + ") "
            "AND status='running' AND ("
            "(lease_until<>'' AND lease_until < ?) OR "
            "(lease_until='' AND COALESCE(NULLIF(claimed_at,''), NULLIF(started_at,''), "
            "NULLIF(updated_at,''), '') < ?))",
            (_now,) + tuple(ids) + (_now, _legacy_cutoff))
        
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='dead_letter', dead_letter_at=?, "
            "error=CASE WHEN error='' THEN 'job exceeded max attempts' ELSE error END, "
            "finished_at=?, updated_at=? "
            "WHERE provider_id IN (" + ph + ") AND status='queued' "
            "AND attempt >= COALESCE(NULLIF(max_attempts,0), ?)",
            (_now, _now, _now) + tuple(ids) + (_default_max,))
    for _slot in range(_wanted):
        _claimed = False
        for _ in range(5):
            with db_registry.cursor_for("mgmt", write=True) as c:
                _plat_sql, _plat_params = "", []
                if _platforms:
                    _plat_sql = " AND p.platform IN (" + ",".join("?" * len(_platforms)) + ")"
                    _plat_params = list(_platforms)
                c.execute(
                    "SELECT j.id, j.provider_id FROM grape_t_sandbox_worker_jobs j "
                    "JOIN grape_t_sandbox_provider_config p ON p.id=j.provider_id "
                    f"WHERE j.provider_id IN ({ph}) AND j.status='queued' "
                    f"AND {_elig['fragment']} "
                    "AND (j.next_attempt_at IS NULL OR j.next_attempt_at='' "
                    "     OR j.next_attempt_at<=?) "
                    "AND j.attempt < COALESCE(NULLIF(j.max_attempts,0), ?)" + _plat_sql +
                    
                    " AND (j.claim_credential_id=0 OR j.claim_credential_id=?)"
                    " AND NOT EXISTS (SELECT 1 FROM grape_t_sandbox_worker_jobs r "
                    "  WHERE r.provider_id=j.provider_id AND r.status='running' "
                    "  AND r.lease_until > ?)"
                    " ORDER BY j.created_at LIMIT 1",
                    tuple(ids) + tuple(_elig["params"]) + (_now, _default_max,
                                                          *_plat_params,
                                                          int(credential_id or 0), _now))
                row = c.fetchone()
                if not row:
                    break
                job_id = str(row[0])
                _prov = str(row[1] or "")
                
                
                try:
                    c.execute("SELECT id FROM grape_t_sandbox_provider_config "
                              "WHERE id=? FOR UPDATE", (_prov,))
                except Exception as _fe:
                    log.debug(f"worker job claim: FOR UPDATE unsupported, rely on write txn: {_fe}")
                c.execute("SELECT 1 FROM grape_t_sandbox_worker_jobs "
                          "WHERE provider_id=? AND status='running' AND lease_until > ? "
                          "AND id<>? LIMIT 1", (_prov, _now, job_id))
                if c.fetchone():
                    continue
                now = datetime.now(timezone.utc)
                lease = (now + timedelta(seconds=_lease)).isoformat()
                c.execute(
                    "UPDATE grape_t_sandbox_worker_jobs SET status='running', claimed_by=?, "
                    "claim_credential_id=?, claimed_at=?, lease_until=?, started_at=?, "
                    "attempt=attempt+1, worker_version=?, updated_at=? "
                    "WHERE id=? AND status='queued' "
                    "AND (claim_credential_id=0 OR claim_credential_id=?)",
                    (worker_name, int(credential_id or 0), now.isoformat(), lease,
                     now.isoformat(), worker_version or "", now.isoformat(), job_id,
                     int(credential_id or 0)))
                if int(c.rowcount or 0) != 1:
                    continue
                c.execute(
                    "SELECT id, provider_id, template_db_id, template_ref, status, "
                    "claimed_by, lease_until, attempt, job_type, claim_credential_id, "
                    "payload_json FROM grape_t_sandbox_worker_jobs WHERE id=?",
                    (job_id,))
                j = c.fetchone()
                if not j:
                    continue
                try:
                    _raw_payload = j[10] or ""
                    _payload = _json.loads(_raw_payload or "{}")
                except Exception:
                    _payload = {}
                if not isinstance(_payload, dict):
                    _payload = {}
                _trace_id = str(_payload.get("_trace_id") or "")
                _parent_tp = str(_payload.get("_traceparent") or "")
                
                
                
                with feature_span("worker_job.claim", {
                        "feature": "worker_job", "operation": "claim",
                        "provider_id": str(j[1] or ""), "job_type": j[8] or "probe",
                        "job_id": str(j[0]), "trace_id": _trace_id},
                        traceparent=_parent_tp) as _span:
                    _span_trace_id = current_trace_id(_span)
                    if _span_trace_id:
                        _trace_id = _span_trace_id
                    _claim_tp = traceparent_header(_span)
                    if _claim_tp:
                        _payload["_traceparent"] = _claim_tp
                        try:
                            c.execute(
                                "UPDATE grape_t_sandbox_worker_jobs SET payload_json=?, "
                                "updated_at=? WHERE id=?",
                                (_json.dumps(_payload, ensure_ascii=False),
                                 now.isoformat(), str(j[0])))
                        except Exception as _te:  
                            log.debug(f"worker job claim traceparent write skipped: {_te}")
                    try:
                        if _span is not None and _span.is_recording():
                            _span.set_attribute("trace_id", _trace_id)
                    except Exception as _e:  
                        logging.getLogger(__name__).debug("span trace_id attribute failed: %s", _e)
                    _bump_worker_job_metric(str(j[8] or "probe"), "claimed")
                    _probe_job_event(c, str(j[0]), str(j[1]), "claimed", worker_name,
                                     {"attempt": int(j[7] or 0), "lease_until": j[6],
                                      "worker_version": worker_version or "",
                                      "trace_id": _trace_id})
                    log.info(f"[worker-job] claimed job={j[0]} type={j[8] or 'probe'} "
                             f"provider={j[1]} worker={worker_name or '-'} "
                             f"trace_id={_trace_id or '-'}")
                    jobs.append({"job_id": j[0], "provider_id": j[1], "template_db_id": j[2],
                                 "template_ref": j[3] or "", "status": j[4],
                                 "payload": _payload,
                                 "claimed_by": j[5] or "", "lease_until": j[6] or "",
                                 "attempt": int(j[7] or 0), "job_type": j[8] or "probe",
                                 "claim_credential_id": int(j[9] or 0)})
                _claimed = True
                break
        if not _claimed:
            break
    _record_worker_job_claim(_time.time() - _t0)
    if jobs:
        refresh_worker_job_queue_gauge()
    return jobs

def _apply_credential_validation(provider_id: str, ok: bool, *,
                                 error: str = "", actor: str = "",
                                 fingerprint: str = "") -> dict:
    from src.domains.mgmt.provider_validation import apply_result
    return apply_result(str(provider_id), ok=ok, error=error,
                        source="worker", actor=actor, fingerprint=fingerprint)


def _mark_kill_sandbox_ledger(sandbox_id: str, state: str, provider_id: str,
                              reason: str, now: str) -> int:
    sid = str(sandbox_id or "").strip()
    if not sid:
        return 0
    from src.domains.contracts.sandbox_origin import get_sandbox_origin_port
    return int(get_sandbox_origin_port().mark_sandbox_terminal(
        sid, str(state), now, str(reason)[:500], str(provider_id or ""),
        terminal_reason=str(reason)) or 0)


def _advance_worker_job_business(c, provider_id, job_type, worker_name, res, *,
                                 payload, now, job_fingerprint, trace_id, job_id):
    _res = dict(res or {})
    if job_type == "validate_cred":
        
        _vres = _apply_credential_validation(
            str(provider_id),
            str(_res.get("status") or "").strip().lower() == "ok",
            error=str(_res.get("error") or ""),
            actor=worker_name, fingerprint=job_fingerprint)
        return {**_res, "validation": _vres}
    if job_type == "scan":
        
        
        _truncated = bool(_res.get("templates_truncated") or _res.get("truncated"))
        _scan_kw = {"actor": worker_name or "worker-scan"}
        if _truncated:
            
            
            _scan_kw["truncated"] = True
        _counts = reconcile_sandbox_scan_result(
            str(provider_id), _res.get("templates") or [], **_scan_kw) or {}
        
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET scan_total=?, scan_done=?, "
            "scan_failed=?, scan_added=?, scan_disabled=?, scan_updated=?, "
            "updated_at=? WHERE id=?",
            (int(_counts.get("scanned") or 0),
             int(_counts.get("valid") or 0), 0,
             int(_counts.get("added") or 0),
             int(_counts.get("disabled") or 0),
             int(_counts.get("updated") or 0), now, job_id))
        return {**_res, "scan": _counts, "templates_truncated": _truncated}
    if job_type == "cleanup":
        _killed = list(_res.get("killed") or [])
        _rejected = []
        if _killed:
            from src.domains.contracts.sandbox_origin import get_sandbox_origin_port
            _port = get_sandbox_origin_port()
            for _sid in _killed:
                
                _n = _port.mark_sandbox_terminal(
                    str(_sid), "killed", now,
                    "probe cleanup killed stale probe",
                    provider_id=str(provider_id),
                    terminal_reason="probe_cleanup")
                if int(_n or 0) <= 0:
                    _rejected.append(str(_sid))
        if _rejected:
            return {**_res, "killed_rejected": _rejected}
        return _res
    if job_type == "kill_sandbox":
        
        
        
        _sid = str(_res.get("sandbox_id")
                   or (payload or {}).get("sandbox_id") or "")
        _kst = str(_res.get("status") or "").strip().lower()
        _res["sandbox_id"] = _sid
        if _kst == "killed":
            _n = _mark_kill_sandbox_ledger(
                _sid, "killed", str(provider_id), "worker_kill_succeeded", now)
            _res["ledger_state"] = "killed" if int(_n or 0) > 0 else ""
            from src.domains.contracts.sandbox_provider_contract import (
                cloud_sandbox_kill_target,
                converge_admin_sandbox_kill,
            )
            _tgt = cloud_sandbox_kill_target(_sid) or {}
            _tpid = str(_tgt.get("provider_id") or "")
            if _tgt and (not _tpid or _tpid == str(provider_id or "")):
                _conv = converge_admin_sandbox_kill(
                    _sid, actor=str(worker_name or ""), reason="admin_killed") or {}
                if str(_conv.get("task_state") or ""):
                    _res["task_state"] = str(_conv.get("task_state") or "")
                if _conv.get("task_converged"):
                    _res["task_converged"] = True
            _res["sandbox_state"] = _res["ledger_state"]
        elif _kst in ("kill_failed", "failed"):
            _n = _mark_kill_sandbox_ledger(
                _sid, "kill_failed", str(provider_id), "worker_kill_failed", now)
            _res["ledger_state"] = "kill_failed" if int(_n or 0) > 0 else ""
        return _res
    return _res


def report_sandbox_probe_job(job_id: str, *, worker_name: str, status: str,
                             engines=None, error: str = "", result: dict | None = None,
                             credential_id: int = 0) -> dict:
    from fastapi import HTTPException
    from src.kernel.db_errors import DB_ERRORS
    from src.kernel.otel import current_trace_id, feature_span, otel_enabled
    _payload_tid = _payload_tp = ""
    if otel_enabled():
        
        _payload_tid, _payload_tp = _worker_job_trace_context(job_id)
    _result_tp = ""
    if isinstance(result, dict):
        _result_tp = str(result.get("_traceparent") or "")
    with feature_span("worker_job.report", {
            "feature": "worker_job", "operation": "report",
            "job_id": str(job_id or ""), "trace_id": _payload_tid},
            traceparent=(_result_tp or _payload_tp)) as _span:
        try:
            if _span is not None and _span.is_recording():
                _span.set_attribute("trace_id",
                                    current_trace_id(_span) or _payload_tid)
        except Exception as _e:  
            logging.getLogger(__name__).debug("span trace_id attribute failed: %s", _e)
        _out = _report_sandbox_probe_job_impl(
            job_id, worker_name=worker_name, status=status, engines=engines,
            error=error, result=result, credential_id=credential_id, _span=_span)
        try:
            if _span is not None and _span.is_recording() and isinstance(_out, dict):
                _span.set_attribute("status", str(_out.get("status") or ""))
                if _out.get("idempotent"):
                    _span.set_attribute("idempotent", True)
                if _out.get("ignored"):
                    _span.set_attribute("ignored", True)
        except Exception as _e:  
            logging.getLogger(__name__).debug("span finalize failed: %s", _e)
        try:
            if (isinstance(_out, dict) and _out.get("provider_id")
                    and str(_out.get("job_type") or "") in ("probe", "scan")
                    and str(_out.get("status") or "") in ("succeeded", "failed", "dead_letter")
                    and str(_out.get("probe_status") or "") != "partial"):
                schedule_sandbox_template_probe_jobs(str(_out.get("provider_id") or ""))
        except (HTTPException, *DB_ERRORS) as _sch:  # 自动排程失败不影响本次回报结果
            logging.getLogger(__name__).warning(
                f"probe job post-report schedule failed: {_sch}")
        return _out


def _report_sandbox_probe_job_impl(job_id: str, *, worker_name: str, status: str,
                                   engines=None, error: str = "", result: dict | None = None,
                                   credential_id: int = 0, _span=None) -> dict:
    import json
    from datetime import datetime, timezone
    wanted = str(status or "").strip().lower()
    if wanted not in ("succeeded", "failed"):
        raise ValueError("status must be succeeded or failed")
    _ct = _worker_job_contract()
    
    from src.domains.contracts.sandbox_jobs_contract import engine_types
    _engine_types = set(engine_types())
    names = []
    _inconclusive_names: list = []
    for e in (engines or []):
        name = e.get("engine") if isinstance(e, dict) else e
        name = (name or "").strip()
        if name and name in _engine_types and name not in names:
            names.append(name)
            if isinstance(e, dict) and e.get("inconclusive"):
                _inconclusive_names.append(name)
    now = datetime.now(timezone.utc).isoformat()
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("SELECT provider_id, template_db_id, template_ref, claimed_by, status, job_type, "
                  "worker_version, claim_credential_id, payload_json, attempt, max_attempts, "
                  "next_attempt_at "
                  "FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        row = c.fetchone()
        if not row:
            return {}
        provider_id, template_db_id, template_ref = row[0], row[1], str(row[2] or "")
        claimed_by, current, job_type = row[3] or "", row[4] or "", str(row[5] or "probe")
        
        try:
            if _span is not None and _span.is_recording():
                _span.set_attribute("provider_id", str(provider_id or ""))
                _span.set_attribute("job_type", job_type)
        except Exception as _e:  
            logging.getLogger(__name__).debug("span provider attribute failed: %s", _e)
        _worker_version = str(row[6] or "")
        _claim_cid = int(row[7] or 0)
        _attempt = int(row[9] or 0) if len(row) > 9 else 0
        _max_attempts = row[10] if len(row) > 10 else None
        
        _trace_id = ""
        _job_fp = ""
        _pj: dict = {}
        try:
            _raw_payload = row[8] if len(row) > 8 else ""
            _parsed = json.loads(_raw_payload or "{}")
            if isinstance(_parsed, dict):
                _pj = _parsed
                _trace_id = str(_pj.get("_trace_id") or "")
                
                _job_fp = str(_pj.get("config_fingerprint") or "")
        except Exception:
            _trace_id = ""
            _job_fp = ""
            _pj = {}
        
        if _claim_cid > 0:
            if int(credential_id or 0) != _claim_cid:
                raise PermissionError("probe job is claimed by another credential")
        elif claimed_by and worker_name and claimed_by != worker_name:
            raise PermissionError("probe job is claimed by another worker")
        if current in ("succeeded", "failed", "cancelled", "dead_letter"):
            
            return {"job_id": job_id, "status": current, "idempotent": True,
                    "attempts": _attempt}
        if current != "running":
            return {"job_id": job_id, "status": current, "ignored": True,
                    "attempts": _attempt}

        _res = result if isinstance(result, dict) else {}
        _ledger_missing = bool(_res.get("ledger_missing"))
        _create_failed = bool(_res.get("create_failed")) and job_type == "probe"
        _probe_non_retryable = (
            bool(_res.get("non_retryable") or _res.get("cleanup_failed") or _create_failed)
            and job_type == "probe")
        _non_retryable = _ledger_missing
        
        if job_type != "probe":
            if wanted == "succeeded":
                
                
                if job_type == "validate_cred":
                    _vr = str(_res.get("status") or "").strip().lower()
                    if _vr not in ("ok", "invalid"):
                        wanted = "failed"
                        _non_retryable = True
                        error = (f"validate_cred result status must be ok/invalid, "
                                 f"got {_vr or '(empty)'}")[:512]
            if wanted == "succeeded":
                
                
                try:
                    _res = _advance_worker_job_business(
                        c, provider_id, job_type, worker_name, _res,
                        payload=_pj, now=now, job_fingerprint=_job_fp,
                        trace_id=_trace_id, job_id=job_id)
                except Exception as _be:  
                    log.warning(f"[worker-job] business advance failed job={job_id} "
                                f"type={job_type}: {_be}")
                    error = (f"business advance failed: {_be}")[:512]
                    wanted = "failed"
                    _non_retryable = False
            if wanted == "succeeded":
                _row_res = {**_res, "_trace_id": _trace_id} if _trace_id else _res
                c.execute(
                    "UPDATE grape_t_sandbox_worker_jobs SET status='succeeded', result_json=?, "
                    "error='', finished_at=?, updated_at=? WHERE id=? AND status='running'",
                    (json.dumps(_row_res, ensure_ascii=False), now, now, job_id))
                c.execute("SELECT status FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
                _st_row = c.fetchone()
                if not _st_row or str(_st_row[0] or "") != "succeeded":
                    return {"job_id": job_id, "status": current, "ignored": True}
                _record_worker_job_duration(job_id, job_type, "succeeded")
                _bump_worker_job_metric(job_type, "succeeded")
                log.info(f"[worker-job] reported job={job_id} type={job_type} "
                         f"status=succeeded worker={worker_name or '-'} "
                         f"trace_id={_trace_id or '-'}")
                _probe_job_event(c, job_id, provider_id, "reported", worker_name,
                                 {"job_type": job_type, "status": "succeeded",
                                  "result": _res, "trace_id": _trace_id})
                if job_type == "validate_cred":
                    
                    
                    _vres = _apply_credential_validation(
                        str(provider_id),
                        str(_res.get("status") or "").strip().lower() == "ok",
                        error=str(_res.get("error") or ""),
                        actor=worker_name, fingerprint=_job_fp)
                    _res = {**(_res or {}), "validation": _vres}
                if job_type == "check_template":
                    
                    
                    
                    try:
                        _ct_res = _res if isinstance(_res, dict) else {}
                        _ct_ok = str(_ct_res.get("status") or "").strip().lower() in ("ok", "ready", "valid")
                        _ct_err = "" if _ct_ok else str(_ct_res.get("error") or "template check failed")[:500]
                        c.execute(
                            "SELECT template_db_id, template_ref FROM grape_t_sandbox_worker_jobs "
                            "WHERE id=?", (job_id,))
                        _ct_row = c.fetchone() or ("", "")
                        _ct_db, _ct_ref = str(_ct_row[0] or ""), str(_ct_row[1] or "")
                        _ct_where = "provider_id=? AND (id=? OR template_id=?)" if _ct_db                             else "provider_id=? AND template_id=?"
                        _ct_args = ((str(provider_id), _ct_db, _ct_ref) if _ct_db
                                    else (str(provider_id), _ct_ref))
                        c.execute(
                            "UPDATE grape_t_sandbox_templates SET last_check_status=?, "
                            "last_check_error=?, last_check_at=?, updated_at=? WHERE " + _ct_where,
                            ("ok" if _ct_ok else "failed", _ct_err, now, now) + _ct_args)
                    except Exception as _ce:  
                        log.warning(f"[worker-job] check_template writeback failed job={job_id}: {_ce}")
                
                
                
                
                
                if job_type == "cleanup":
                    _killed = list((_res or {}).get("killed") or [])
                    _rejected = []
                    if _killed:
                        try:
                            from src.domains.contracts.sandbox_origin import get_sandbox_origin_port
                            _port = get_sandbox_origin_port()
                            for _sid in _killed:
                                try:
                                    _n = _port.mark_sandbox_terminal(
                                        str(_sid), "killed", now,
                                        "probe cleanup killed stale probe",
                                        provider_id=str(provider_id))
                                except Exception as _one:
                                    log.warning(f"cleanup ledger mark failed sid={_sid}: {_one}")
                                    _n = 0
                                
                                
                                if int(_n or 0) <= 0:
                                    _rejected.append(str(_sid))
                        except Exception as _le:
                            log.warning(f"cleanup ledger mark failed: {_le}")
                    if _rejected:
                        _res = {**(_res or {}), "killed_rejected": _rejected}
                    return {"job_id": job_id, "provider_id": provider_id,
                            "job_type": job_type, "status": "succeeded", "result": _res}
                return {"job_id": job_id, "provider_id": provider_id,
                        "job_type": job_type, "status": "succeeded", "result": _res}
            
            if job_type == "kill_sandbox":
                
                
                _ksid = str(_res.get("sandbox_id")
                            or (_pj or {}).get("sandbox_id") or "")
                try:
                    _mark_kill_sandbox_ledger(
                        _ksid, "kill_failed", str(provider_id),
                        f"kill_sandbox job failed: {error}", now)
                except Exception as _ke:  
                    log.warning(f"[worker-job] kill_sandbox ledger writeback on failure "
                                f"missed job={job_id}: {_ke}")
            return _finish_worker_job_failure(
                c, job_id, provider_id, job_type, worker_name, error, _res,
                _attempt, _max_attempts, now, _trace_id,
                retryable=not _non_retryable, worker_version=_worker_version,
                template_db_id=template_db_id, job_fingerprint=_job_fp)
        
        probe_status = "ok" if wanted == "succeeded" else "failed"
        _probe_partial = bool(_inconclusive_names)
        if wanted == "succeeded" and _probe_partial:
            probe_status = "partial"
        if wanted == "succeeded":
            
            
            
            _bound = 0
            try:
                from src.domains.contracts.sandbox_origin import get_sandbox_origin_port
                _bound = int(get_sandbox_origin_port().bind_probe_sandbox(
                    job_id, str(provider_id), template_ref, names, now) or 0)
            except Exception as _be:
                log.warning(f"probe ledger bind failed for {job_id}: {_be}")
            if _bound <= 0:
                _ledger_missing = True
                wanted = "failed"
                probe_status = "failed"
                error = (f"probe ledger missing: no sandbox-status recorded for probe job "
                         f"{job_id}" + (f" ({error})" if error else ""))
                
                
                
                if _worker_version:
                    error = (f"WORKER_UPGRADE_REQUIRED: worker package {_worker_version} "
                             "predates the probe ledger contract; upgrade the Worker "
                             f"package and re-probe ({error})")[:512]
        if wanted == "failed":
            
            return _finish_worker_job_failure(
                c, job_id, provider_id, job_type, worker_name, error, _res,
                _attempt, _max_attempts, now, _trace_id,
                retryable=not (_ledger_missing or _probe_non_retryable),
                worker_version=_worker_version,
                template_db_id=template_db_id, job_fingerprint=_job_fp,
                probe_result={"engines": names, "probe_status": "failed",
                              "ledger_missing": _ledger_missing,
                              "non_retryable": _probe_non_retryable,
                              "create_failed": _create_failed,
                              "inconclusive_engines": _inconclusive_names,
                              "error_code": ("WORKER_UPGRADE_REQUIRED"
                                             if (_ledger_missing and _worker_version)
                                             else ("PROBE_CREATE_FAILED"
                                                   if _create_failed
                                                   else ("PROBE_CLEANUP_FAILED"
                                                         if _probe_non_retryable else ""))),
                              "worker_version": (_worker_version
                                                 if (_ledger_missing and _worker_version) else ""),
                              "_trace_id": _trace_id})
        
        
        probe_result = {"engines": names, "probe_status": probe_status,
                        "inconclusive_engines": _inconclusive_names,
                        "_trace_id": _trace_id}
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='succeeded', result_json=?, error='', "
            "finished_at=?, updated_at=? WHERE id=? AND status='running'",
            (json.dumps(probe_result, ensure_ascii=False), now, now, job_id))
        c.execute("SELECT status FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        _st_row = c.fetchone()
        if not _st_row or str(_st_row[0] or "") != "succeeded":
            return {"job_id": job_id, "status": current, "ignored": True}
        _record_worker_job_duration(job_id, job_type, "succeeded")
        _bump_worker_job_metric(job_type, "succeeded")
        log.info(f"[worker-job] reported job={job_id} type=probe "
                 f"status=succeeded worker={worker_name or '-'} "
                 f"trace_id={_trace_id or '-'}")
        _probe_job_event(c, job_id, provider_id, "reported", worker_name,
                         {"status": "succeeded", "probe_status": probe_status,
                          "engines": names, "trace_id": _trace_id})
        _probe_error = (
            f"probe partial: inconclusive engines {', '.join(_inconclusive_names)}"
            if _probe_partial else "")
        c.execute(
            "UPDATE grape_t_sandbox_templates SET engines=?, probe_status=?, "
            "probe_error=?, last_probe_at=?, updated_at=?, updated_by=? WHERE id=?",
            (json.dumps(names, ensure_ascii=False), probe_status, _probe_error,
             now, now, f"worker:{worker_name or '-'}", template_db_id))
        from src.domains.mgmt.sandbox_templates.bindings import _upsert_sandbox_binding_with
        _bound_names = []
        if names:
            c.execute("SELECT enabled FROM grape_t_sandbox_templates WHERE id=? AND provider_id=?",
                      (template_db_id, provider_id))
            _tpl = c.fetchone()
            if _tpl and int(_tpl[0] or 0):
                for _et in names:
                    _ups = _upsert_sandbox_binding_with(
                        c, str(provider_id), _et, template_db_id, now)
                    if _ups in ("inserted", "updated"):
                        _bound_names.append(_et)
        return {"job_id": job_id, "provider_id": provider_id, "job_type": "probe",
                "template_db_id": template_db_id, "status": "succeeded",
                "probe_status": probe_status, "engines": names,
                "engines_bound": _bound_names}


def _finish_worker_job_failure(c, job_id, provider_id, job_type, worker_name, error,
                               res, attempt, max_attempts, now, trace_id,
                               *, retryable: bool = True, worker_version: str = "",
                               template_db_id: str = "",
                               job_fingerprint: str = "",
                               probe_result: dict | None = None) -> dict:
    import json
    from datetime import datetime, timedelta, timezone
    _ct = _worker_job_contract()
    next_status, delay = _ct.retry_decision(attempt, max_attempts, retryable=retryable)
    if probe_result is not None:
        _payload = dict(probe_result)
    else:
        _payload = {**(res or {})}
    if trace_id:
        _payload["_trace_id"] = trace_id
    _payload["attempt"] = int(attempt or 0)
    _err = (error or "")[:512]
    if next_status == "queued":
        _next = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='queued', claimed_by='', "
            "claim_credential_id=0, lease_until='', started_at='', "
            "finished_at='', "
            "next_attempt_at=?, error=?, result_json=?, updated_at=? "
            "WHERE id=? AND status='running'",
            (_next, _err, json.dumps(_payload, ensure_ascii=False), now, job_id))
        c.execute("SELECT status FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        _st = c.fetchone()
        if not _st or str(_st[0] or "") != "queued":
            return {"job_id": job_id, "status": "running", "ignored": True}
        _bump_worker_job_metric(job_type, "retried")
        _bump_job_retry_metric(job_type)
        log.warning(f"[worker-job] retry scheduled job={job_id} type={job_type} "
                    f"attempt={attempt} delay={delay}s trace_id={trace_id or '-'}")
        _probe_job_event(c, job_id, provider_id, "retry_scheduled", worker_name,
                         {"job_type": job_type, "attempt": int(attempt or 0),
                          "delay_seconds": delay, "next_attempt_at": _next,
                          "error": _err[:200], "trace_id": trace_id})
        return {"job_id": job_id, "provider_id": provider_id, "job_type": job_type,
                "status": "queued", "retryable": True, "attempts": int(attempt or 0),
                "next_attempt_at": _next, "error": _err}
    
    final = "dead_letter" if retryable else "failed"
    if final == "dead_letter":
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='dead_letter', dead_letter_at=?, "
            "finished_at=?, error=?, result_json=?, updated_at=? "
            "WHERE id=? AND status='running'",
            (now, now, _err, json.dumps(_payload, ensure_ascii=False), now, job_id))
        _bump_job_dead_letter_metric(job_type)
    else:
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='failed', finished_at=?, error=?, "
            "result_json=?, updated_at=? WHERE id=? AND status='running'",
            (now, _err, json.dumps(_payload, ensure_ascii=False), now, job_id))
    c.execute("SELECT status FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
    _st = c.fetchone()
    if not _st or str(_st[0] or "") != final:
        return {"job_id": job_id, "status": "ignored", "ignored": True}
    _bump_worker_job_metric(job_type, final)
    _record_worker_job_duration(job_id, job_type, final)
    log.warning(f"[worker-job] {final} job={job_id} type={job_type} "
                f"attempt={attempt} worker={worker_name or '-'} "
                f"trace_id={trace_id or '-'} error={_err[:200]}")
    _probe_job_event(c, job_id, provider_id, final, worker_name,
                     {"job_type": job_type, "attempt": int(attempt or 0),
                      "error": _err[:200], "trace_id": trace_id})
    if job_type == "probe":
        _not_found = ("not found" in _err.lower() or "404" in _err.lower())
        # Probe failures only update probe metadata; governance state
        # (review_status/enabled) stays untouched so the owner can see and retry.
        c.execute(
            "UPDATE grape_t_sandbox_templates SET probe_status='failed', probe_error=?, "
            "source_status=CASE WHEN ? THEN 'missing' ELSE source_status END, "
            "last_probe_at=?, updated_at=?, updated_by=? WHERE id=?",
            (_err or "worker probe failed", 1 if _not_found else 0,
             now, now, f"worker:{worker_name or '-'}", template_db_id))
    if job_type == "validate_cred":
        
        
        try:
            from src.domains.mgmt.provider_validation import note_job_terminal_failure
            note_job_terminal_failure(c, str(provider_id), error=_err, now=now,
                                      attempts=int(attempt or 0),
                                      fingerprint=job_fingerprint)
        except Exception as _ve:  
            log.warning(f"[worker-job] validate_cred terminal state note failed "
                        f"provider={provider_id}: {_ve}")
    return {"job_id": job_id, "provider_id": provider_id, "job_type": job_type,
            "status": final, "retryable": False, "attempts": int(attempt or 0),
            "dead_letter_at": now if final == "dead_letter" else "", "error": _err}

def sandbox_probe_job_provider(job_id: str) -> dict:
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT provider_id, template_db_id, claimed_by, status, "
                  "claim_credential_id FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        row = c.fetchone()
        if not row:
            return {}
        return {"provider_id": row[0], "template_db_id": row[1],
                "claimed_by": row[2] or "", "status": row[3] or "",
                "claim_credential_id": int(row[4] or 0)}


def sandbox_probe_job_context(job_id: str) -> dict:
    with db_registry.cursor_for("mgmt") as c:
        c.execute(
            "SELECT j.provider_id, j.template_db_id, j.template_ref, j.status, "
            "COALESCE(t.name, ''), j.claimed_by, j.claim_credential_id "
            "FROM grape_t_sandbox_worker_jobs j "
            "LEFT JOIN grape_t_sandbox_templates t ON t.id = j.template_db_id "
            "WHERE j.id = ?", (str(job_id),))
        row = c.fetchone()
        if not row:
            return {}
    return {"provider_id": str(row[0] or ""), "template_db_id": str(row[1] or ""),
            "template_ref": str(row[2] or ""), "status": str(row[3] or ""),
            "template_name": str(row[4] or ""), "claimed_by": str(row[5] or ""),
            "claim_credential_id": int(row[6] or 0)}


def renew_sandbox_probe_job(job_id: str, *, worker_name: str,
                            lease_seconds: int = 600, credential_id: int = 0) -> dict:
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    lease = (now + timedelta(seconds=max(30, int(lease_seconds or 600)))).isoformat()
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("SELECT claimed_by, claim_credential_id, status "
                  "FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        _ident = c.fetchone()
        if not _ident:
            return {}
        _claimed_by, _claim_cid, _status = (str(_ident[0] or ""),
                                            int(_ident[1] or 0), str(_ident[2] or ""))
        if _status != "running":
            return {}
        if _claim_cid > 0:
            if int(credential_id or 0) != _claim_cid:
                raise PermissionError("probe job is claimed by another credential")
        elif _claimed_by and worker_name and _claimed_by != str(worker_name):
            raise PermissionError("probe job is claimed by another worker")
        c.execute("UPDATE grape_t_sandbox_worker_jobs SET lease_until=?, updated_at=? "
                  "WHERE id=? AND status='running' AND claimed_by=?",
                  (lease, now.isoformat(), job_id, worker_name))
        if int(c.rowcount or 0) != 1:
            return {}
        c.execute("SELECT provider_id FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        _row = c.fetchone()
        _probe_job_event(c, job_id, (_row[0] if _row else ""), "heartbeat", worker_name,
                         {"lease_until": lease})
        return {"job_id": job_id, "lease_until": lease}



def _probe_job_event(c, job_id: str, provider_id: str, action: str,
                     worker: str = "", detail: dict | None = None) -> None:
    try:
        import json
        from datetime import datetime, timezone
        from src.kernel.sandbox_uid import new_row_uid
        c.execute(
            "INSERT INTO grape_t_sandbox_worker_job_events "
            "(id, job_id, provider_id, action, worker, detail_json, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (new_row_uid(), job_id, str(provider_id or ""), action[:32],
             str(worker or "")[:191],
             json.dumps(detail or {}, ensure_ascii=False)[:4000],
             datetime.now(timezone.utc).isoformat()))
    except Exception as e:  
        log.warning(f"probe job event write failed: {e}")



def acquire_probe_claim_slot(credential_id: int, min_interval_sec: float = 2.0) -> dict:
    import os
    from datetime import datetime, timedelta, timezone
    try:
        interval = max(0.0, float(min_interval_sec or 0))
    except Exception:
        interval = 2.0
    try:
        limit = max(1, int(os.environ.get("PROBE_CLAIM_MAX_PER_WINDOW", "1") or "1"))
    except Exception:
        limit = 1
    if interval <= 0:
        return {"allowed": True, "retry_after": 0}
    now = datetime.now(timezone.utc)  
    cutoff_s = (now - timedelta(seconds=interval)).isoformat()
    _cid = int(credential_id)
    try:
        with db_registry.cursor_for("mgmt", write=True) as c:
            c.execute("SELECT COUNT(*), MIN(claimed_at) "
                      "FROM grape_t_sandbox_worker_jobs "
                      "WHERE claim_credential_id=? AND claimed_at<>'' AND claimed_at>?",
                      (_cid, cutoff_s))
            row = c.fetchone() or (0, None)
            used = int(row[0] or 0)
            if used < limit:
                return {"allowed": True, "retry_after": 0}
            retry = max(1, int(interval))
            try:
                oldest = datetime.fromisoformat(str(row[1] or ""))
                retry = max(1, int(interval - (now - oldest).total_seconds()) + 1)
            except (TypeError, ValueError) as _te:
                retry = max(1, int(interval))
                log.debug(f"probe claim rate retry_after parse skipped: {_te}")
            return {"allowed": False, "retry_after": retry}
    except Exception as e:  
        log.warning(f"probe claim rate DB check failed: {e}")
        return {"allowed": True, "retry_after": 0}


def purge_sandbox_worker_job_events(retention_days: int = 30) -> int:
    from datetime import datetime, timedelta, timezone
    try:
        days = max(1, int(retention_days or 30))
    except Exception:
        days = 30
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_job_events WHERE created_at < ?", (cutoff,))
        return int(c.rowcount or 0)


def purge_sandbox_scan_jobs(retention_days: int = 30) -> int:
    from datetime import datetime, timedelta, timezone
    try:
        days = max(1, int(retention_days or 30))
    except Exception:
        days = 30
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs "
                  "WHERE job_type='scan' AND status IN ('succeeded','failed') "
                  "AND created_at < ?", (cutoff,))
        return int(c.rowcount or 0)



def sandbox_probe_origin(job_id: str, provider_id: str = "") -> dict:
    import json
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT id, provider_id, template_ref, template_db_id, job_type, status, "
                  "result_json FROM grape_t_sandbox_worker_jobs WHERE id=?", (str(job_id),))
        row = c.fetchone()
    if not row:
        return {}
    if str(provider_id or "") not in ("", "0") and str(row[1] or "") != str(provider_id):
        return {}
    engines = []
    try:
        _res = json.loads(row[6] or "{}") if isinstance(row[6], (str, bytes)) else (row[6] or {})
        engines = list((_res or {}).get("engines") or [])
    except Exception as _pe:  
        log.debug(f"probe origin: result_json unparsable, engines=[]: {_pe}")
    return {"origin_kind": "probe", "origin_job_id": str(row[0]),
            "template_id": str(row[2] or ""), "template_db_id": str(row[3] or ""),
            "job_type": str(row[4] or ""), "status": str(row[5] or ""),
            "engine_type": str(engines[0].get("engine") if engines and isinstance(engines[0], dict) else (engines[0] if engines else "") or "")}


def list_active_sandbox_worker_jobs(provider_id: str, job_type: str = "") -> list:
    _sql = ("SELECT id, job_type FROM grape_t_sandbox_worker_jobs "
            "WHERE provider_id=? AND status IN ('queued','running')")
    _args = [provider_id]
    if job_type:
        _sql += " AND job_type=?"
        _args.append(str(job_type)[:16])
    with db_registry.cursor_for("mgmt") as c:
        c.execute(_sql, tuple(_args))
        return [(str(r[0]), str(r[1] or "")) for r in (c.fetchall() or [])]


def purge_terminal_sandbox_worker_jobs(retention_days: int = 90,
                                       dry_run: bool = True) -> dict:
    from datetime import datetime, timedelta, timezone
    _days = max(1, int(retention_days or 90))
    _cut = (datetime.now(timezone.utc) - timedelta(days=_days)).isoformat()
    _where = ("WHERE status IN ('succeeded','failed','cancelled') "
              "AND COALESCE(NULLIF(finished_at,''), updated_at) < ?")
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs " + _where, (_cut,))
        _would = int((c.fetchone() or [0])[0] or 0)
        _deleted = 0
        if not dry_run and _would:
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs " + _where, (_cut,))
            _deleted = int(c.rowcount or 0)
    return {"retention_days": _days, "cutoff": _cut, "dry_run": bool(dry_run),
            "would_delete": _would, "deleted": _deleted}













def _bump_worker_job_metric(job_type: str, status: str) -> None:
    try:
        from src.kernel import sandbox_worker_metrics as _swm

        _swm.record_job_event(job_type, status)
    except Exception as _e:  
        log.debug(f"worker job metric skipped ({job_type}/{status}): "
                  f"{type(_e).__name__}: {_e}")


_JOB_QUEUE_GAUGE = "grape_sandbox_worker_jobs_queued"
_JOB_CLAIM_HIST = "grape_sandbox_worker_job_claim_seconds"
_JOB_DURATION_HIST = "grape_sandbox_worker_job_duration_seconds"
_JOB_RETRY_COUNTER = "grape_sandbox_job_retries_total"
_JOB_DLQ_COUNTER = "grape_sandbox_job_dead_letter_total"
_worker_job_extra_metrics: dict = {}
_worker_job_extra_lock = threading.Lock()


def _worker_job_extra_metric(name, kind):
    with _worker_job_extra_lock:
        if name in _worker_job_extra_metrics:
            return _worker_job_extra_metrics[name]
        obj = None
        try:
            from prometheus_client import Counter as _Counter
            from prometheus_client import Gauge as _Gauge
            from prometheus_client import Histogram as _Histogram

            from src.domains.insight import public as _ins_pub
            _registry = _ins_pub.prometheus_registry()
            _anchor = getattr(_registry, "_grape_worker_job_extra", None)
            if _anchor is None:
                _anchor = {}
                setattr(_registry, "_grape_worker_job_extra", _anchor)
            obj = _anchor.get(name)
            if obj is None:
                
                
                
                obj = (getattr(_registry, "_names_to_collectors", None) or {}).get(name)
            if obj is None:
                if kind == "gauge":
                    obj = _Gauge(name, "Sandbox worker jobs queued by job_type (A13/§10.23).",
                                 ["job_type"], registry=_registry)
                elif kind == "histogram":
                    obj = _Histogram(name, "Sandbox worker job timing (A13/§10.23).",
                                     ["job_type", "status"], registry=_registry,
                                     buckets=(0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1800))
                else:
                    obj = _Counter(name, "Sandbox worker job retries/dead-letters (A13/§10.23).",
                                   ["job_type"], registry=_registry)
                _anchor[name] = obj
        except Exception as _e:  
            obj = None
            log.debug(f"worker job metric {name} unavailable: {type(_e).__name__}: {_e}")
        _worker_job_extra_metrics[name] = obj
        return obj


def refresh_worker_job_queue_gauge() -> None:
    try:
        g = _worker_job_extra_metric(_JOB_QUEUE_GAUGE, "gauge")
        if g is None:
            return
        with db_registry.cursor_for("mgmt") as c:
            c.execute("SELECT job_type, COUNT(*) FROM grape_t_sandbox_worker_jobs "
                      "WHERE status='queued' GROUP BY job_type")
            rows = c.fetchall() or []
        for job_type, count in rows:
            g.labels(job_type=str(job_type or "probe")[:16]).set(int(count or 0))
    except Exception as _e:  
        log.debug(f"worker job queue gauge skipped: {type(_e).__name__}: {_e}")


def sandbox_worker_job_snapshot() -> list:
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    with db_registry.cursor_for("mgmt") as c:
        c.execute(
            "SELECT job_type, "
            "SUM(CASE WHEN status='queued' THEN 1 ELSE 0 END) AS queued, "
            "SUM(CASE WHEN status='running' AND lease_until IS NOT NULL "
            "         AND lease_until <> '' AND lease_until < ? THEN 1 ELSE 0 END) "
            "AS lease_expired "
            "FROM grape_t_sandbox_worker_jobs GROUP BY job_type", (now,))
        rows = c.fetchall() or []
    return [{"job_type": str(r[0] or "unknown"), "queued": int(r[1] or 0),
             "lease_expired": int(r[2] or 0)} for r in rows]


def refresh_sandbox_worker_job_gauges() -> None:
    try:
        from src.kernel import sandbox_worker_metrics as _metrics
        for row in sandbox_worker_job_snapshot() or []:
            _metrics.set_queue_depth(row.get("job_type"), row.get("queued"))
            _metrics.set_lease_expired(row.get("job_type"), row.get("lease_expired"))
    except Exception as _e:  
        log.debug(f"worker job gauges refresh skipped: {type(_e).__name__}: {_e}")


def _record_worker_job_claim(seconds: float) -> None:
    try:
        from src.kernel import sandbox_worker_metrics as _swm

        _swm.observe_claim("claim", seconds)
    except Exception as _e:  
        log.debug(f"worker job claim histogram skipped: {_e}")


def _record_worker_job_duration(job_id: str, job_type: str, status: str) -> None:
    try:
        h = _worker_job_extra_metric(_JOB_DURATION_HIST, "histogram")
        if h is None:
            return
        from datetime import datetime, timezone
        with db_registry.cursor_for("mgmt") as c:
            c.execute("SELECT started_at FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
            row = c.fetchone()
        raw = str((row or [""])[0] or "")
        if not raw:
            return
        _started = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if _started.tzinfo is None:
            _started = _started.replace(tzinfo=timezone.utc)
        secs = (datetime.now(timezone.utc) - _started).total_seconds()
        h.labels(job_type=str(job_type or "probe")[:16],
                 status=str(status or "")[:16]).observe(max(0.0, secs))
    except Exception as _e:  
        log.debug(f"worker job duration histogram skipped: {_e}")


def _bump_job_retry_metric(job_type: str) -> None:
    try:
        cnt = _worker_job_extra_metric(_JOB_RETRY_COUNTER, "counter")
        if cnt is not None:
            cnt.labels(job_type=str(job_type or "probe")[:16]).inc()
    except Exception as _e:  
        log.debug(f"job retry metric skipped: {_e}")


def _bump_job_dead_letter_metric(job_type: str) -> None:
    try:
        cnt = _worker_job_extra_metric(_JOB_DLQ_COUNTER, "counter")
        if cnt is not None:
            cnt.labels(job_type=str(job_type or "probe")[:16]).inc()
    except Exception as _e:  
        log.debug(f"job dead-letter metric skipped: {_e}")


def new_worker_job_trace_id() -> str:
    return uuid.uuid4().hex[:16]


def _worker_job_trace_context(job_id: str) -> tuple[str, str]:
    try:
        import json as _json
        with db_registry.cursor_for("mgmt") as _c:
            _c.execute("SELECT payload_json FROM grape_t_sandbox_worker_jobs WHERE id=?",
                       (job_id,))
            _row = _c.fetchone()
        _payload = _json.loads((_row[0] if _row else "") or "{}")
        if not isinstance(_payload, dict):
            return "", ""
        return (str(_payload.get("_trace_id") or ""),
                str(_payload.get("_traceparent") or ""))
    except Exception:  
        return "", ""


def enqueue_sandbox_worker_job(provider_id: str, job_type: str, created_by: str = "",
                               template_ref: str = "", payload: dict | None = None,
                               claim_credential_id: int = 0,
                               dedupe_active: bool = False) -> str:
    import json
    from datetime import datetime, timezone
    from src.kernel.otel import current_trace_id, feature_span, traceparent_header
    from src.kernel.sandbox_uid import new_row_uid
    jid = new_row_uid()
    now = datetime.now(timezone.utc).isoformat()
    _job_type = str(job_type or "probe").strip().lower()[:16]
    from src.kernel.worker_job_contract import ALL_JOB_TYPES
    if _job_type not in ALL_JOB_TYPES:
        raise ValueError(f"unknown sandbox worker job_type: {_job_type!r}")
    _payload = dict(payload or {})
    _trace_id = new_worker_job_trace_id()
    with feature_span("worker_job.enqueue", {
            "feature": "worker_job", "operation": "enqueue",
            "provider_id": str(provider_id or ""), "job_type": _job_type,
            "job_id": jid}) as _span:
        _span_trace_id = current_trace_id(_span)
        if _span_trace_id:
            _trace_id = _span_trace_id
        _payload["_trace_id"] = _trace_id
        _traceparent = traceparent_header(_span)
        if _traceparent:
            _payload["_traceparent"] = _traceparent
        try:
            if _span is not None and _span.is_recording():
                _span.set_attribute("trace_id", _trace_id)
        except Exception as _e:  
            logging.getLogger(__name__).debug("span trace_id attribute failed: %s", _e)
        with db_registry.cursor_for("mgmt", write=True) as c:
            if dedupe_active:
                c.execute(
                    "INSERT INTO grape_t_sandbox_worker_jobs "
                    "(id, provider_id, template_db_id, template_ref, status, created_by, "
                    "created_at, updated_at, job_type, payload_json, claim_credential_id) "
                    "SELECT ?,?,?,?,?,?,?,?,?,?,? FROM (SELECT 1) AS _one WHERE NOT EXISTS ("
                    "SELECT 1 FROM grape_t_sandbox_worker_jobs WHERE provider_id=? "
                    "AND job_type=? AND status IN ('queued','running'))",
                    (jid, provider_id, "", str(template_ref or ""), "queued",
                     created_by or "admin", now, now, _job_type,
                     json.dumps(_payload, ensure_ascii=False),
                     int(claim_credential_id or 0), provider_id, _job_type))
                if int(c.rowcount or 0) != 1:
                    c.execute("SELECT id FROM grape_t_sandbox_worker_jobs "
                              "WHERE provider_id=? AND job_type=? "
                              "AND status IN ('queued','running') "
                              "ORDER BY created_at DESC LIMIT 1", (provider_id, _job_type))
                    _row = c.fetchone()
                    return str(_row[0]) if _row else ""
            else:
                c.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                          "(id, provider_id, template_db_id, template_ref, status, created_by, "
                          "created_at, updated_at, job_type, payload_json, claim_credential_id) "
                          "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                          (jid, provider_id, "", str(template_ref or ""), "queued",
                           created_by or "admin", now, now, _job_type,
                           json.dumps(_payload, ensure_ascii=False),
                           int(claim_credential_id or 0)))
    
    _bump_worker_job_metric(_job_type, "enqueued")
    refresh_worker_job_queue_gauge()
    log.info(f"[worker-job] enqueued job={jid} type={_job_type} "
             f"provider={provider_id} trace_id={_trace_id}")
    return jid


def get_sandbox_worker_job(job_id: str) -> dict:
    with db_registry.cursor_for("mgmt") as c:
        try:
            c.execute("SELECT id, provider_id, status, result_json, error, claimed_by, "
                      "job_type, created_at, updated_at, attempt, max_attempts, "
                      "next_attempt_at, dead_letter_at, lease_until, started_at, finished_at, "
                      "worker_version, payload_json, claim_credential_id "
                      "FROM grape_t_sandbox_worker_jobs WHERE id=?",
                      (job_id,))
            row = c.fetchone()
        except Exception:
            
            c.execute("SELECT id, provider_id, status, result_json, error, claimed_by, "
                      "job_type, created_at, updated_at, attempt, max_attempts, "
                      "next_attempt_at, dead_letter_at, lease_until, started_at, finished_at, "
                      "worker_version FROM grape_t_sandbox_worker_jobs WHERE id=?",
                      (job_id,))
            row = c.fetchone()
        if not row:
            return {}
        import json
        try:
            result = json.loads(row[3] or "{}")
        except Exception:
            result = {}
        try:
            payload = json.loads(row[17] or "{}") if len(row) > 17 else {}
        except Exception:
            payload = {}
        return {"job_id": row[0], "provider_id": row[1], "status": row[2] or "",
                "result": result, "error": row[4] or "", "claimed_by": row[5] or "",
                "job_type": row[6] or "probe", "created_at": row[7] or "",
                "updated_at": row[8] or "", "attempts": int(row[9] or 0),
                "max_attempts": int(row[10] or 0) if len(row) > 10 else 0,
                "next_attempt_at": (row[11] or "") if len(row) > 11 else "",
                "dead_letter": str(row[2] or "") == "dead_letter",
                "dead_letter_at": (row[12] or "") if len(row) > 12 else "",
                "lease_until": (row[13] or "") if len(row) > 13 else "",
                "started_at": (row[14] or "") if len(row) > 14 else "",
                "finished_at": (row[15] or "") if len(row) > 15 else "",
                "worker_version": (row[16] or "") if len(row) > 16 else "",
                "payload": payload if isinstance(payload, dict) else {},
                "claim_credential_id": (int(row[18] or 0) if len(row) > 18 else 0)}

def run_sandbox_worker_job(provider_id: str, job_type: str, created_by: str = "",
                           timeout_sec: int = 120, template_ref: str = "",
                           payload: dict | None = None, *,
                           reply_wait_sec: int | None = None,
                           pending_on_timeout: bool = False) -> dict:
    import time
    jid = enqueue_sandbox_worker_job(provider_id, job_type, created_by,
                                     template_ref=template_ref, payload=payload)
    _job_timeout = max(5, int(timeout_sec or 120))
    if reply_wait_sec is None:
        from src.kernel import worker_job_contract as _ct
        _reply_wait = _ct.sync_reply_wait_sec()
    else:
        _reply_wait = max(0, int(reply_wait_sec))
    _budget = min(_reply_wait, _job_timeout) if pending_on_timeout else _job_timeout
    if pending_on_timeout and _budget <= 0:
        
        return {"ok": True, "pending": True, "status": "queued", "job_id": jid,
                "reason": "WORKER_REPLY_PENDING", "result": {}}
    deadline = time.time() + _budget
    while time.time() < deadline:
        job = get_sandbox_worker_job(jid) or {}
        if job.get("status") == "succeeded":
            return {"ok": True, "job_id": jid, "result": job.get("result") or {}}
        if job.get("status") == "failed":
            return {"ok": False, "job_id": jid, "error": job.get("error") or "worker job failed"}
        time.sleep(0.5)
    if pending_on_timeout:
        
        return {"ok": True, "pending": True, "status": "queued", "job_id": jid,
                "reason": "WORKER_REPLY_PENDING", "result": {}}
    return {"ok": False, "job_id": jid, "error": "worker job timed out"}



def has_pending_sandbox_worker_jobs(provider_ids) -> bool:
    ids = [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    if not ids:
        return False
    ph = ",".join("?" * len(ids))
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT 1 FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id IN (" + ph + ") "
                  "AND status IN ('queued','running') LIMIT 1", tuple(ids))
        return bool(c.fetchone())


def queued_sandbox_worker_job_types(provider_ids) -> list:
    ids = [str(x) for x in (provider_ids or []) if x]
    if not ids:
        return []
    ph = ",".join("?" * len(ids))
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT DISTINCT job_type FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id IN (" + ph + ") AND status='queued'", tuple(ids))
        return [str(r[0] or "") for r in (c.fetchall() or []) if str(r[0] or "")]


def list_dead_letter_sandbox_worker_jobs(provider_id: str = "", limit: int = 100) -> list:
    _limit = max(1, min(500, int(limit or 100)))
    _sql = ("SELECT id, provider_id, job_type, attempt, max_attempts, error, "
            "dead_letter_at, created_at, updated_at FROM grape_t_sandbox_worker_jobs "
            "WHERE status='dead_letter'")
    _args = []
    if provider_id:
        _sql += " AND provider_id=?"
        _args.append(str(provider_id))
    _sql += " ORDER BY dead_letter_at DESC LIMIT ?"
    _args.append(_limit)
    with db_registry.cursor_for("mgmt") as c:
        c.execute(_sql, tuple(_args))
        rows = c.fetchall() or []
    return [{"job_id": r[0], "provider_id": r[1], "job_type": r[2] or "probe",
             "attempts": int(r[3] or 0), "max_attempts": int(r[4] or 0),
             "error": r[5] or "", "dead_letter_at": r[6] or "",
             "created_at": r[7] or "", "updated_at": r[8] or "",
             "dead_letter": True} for r in rows]


def redrive_sandbox_worker_job(job_id: str, *, operator: str = "") -> dict:
    import json
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("SELECT provider_id, job_type, status, attempt, error, payload_json "
                  "FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        row = c.fetchone()
        if not row:
            return {}
        _status = str(row[2] or "")
        if _status not in ("dead_letter", "failed"):
            return {"job_id": job_id, "status": _status, "redriven": False,
                    "error": f"job status={_status} is not redrivable"}
        c.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='queued', attempt=0, "
            "claimed_by='', claim_credential_id=0, claimed_at='', lease_until='', "
            "started_at='', finished_at='', next_attempt_at='', dead_letter_at='', "
            "error='', result_json='', updated_at=? WHERE id=? AND status=?",
            (now, job_id, _status))
        if int(c.rowcount or 0) != 1:
            return {"job_id": job_id, "status": _status, "redriven": False,
                    "error": "state changed concurrently"}
        if str(row[1] or "") == "validate_cred":
            
            
            
            _pid = str(row[0] or "")
            from src.domains.mgmt.provider_validation import config_fingerprint
            _fp = config_fingerprint(_pid, cursor=c)
            if _fp:
                
                
                
                try:
                    _pj = json.loads((row[5] if len(row) > 5 else "") or "{}")
                except Exception:
                    _pj = {}
                if not isinstance(_pj, dict):
                    _pj = {}
                if str(_pj.get("config_fingerprint") or "") != _fp:
                    _pj["config_fingerprint"] = _fp
                    c.execute("UPDATE grape_t_sandbox_worker_jobs SET payload_json=?, "
                              "updated_at=? WHERE id=?",
                              (json.dumps(_pj, ensure_ascii=False), now, job_id))
            c.execute(
                "UPDATE grape_t_sandbox_provider_config SET validation_status='pending', "
                "validation_error='', validated_at='', updated_at=? "
                "WHERE id=? AND COALESCE(validation_status,'')<>'pending'",
                (now, _pid))
        _probe_job_event(c, job_id, row[0], "redriven", operator,
                         {"from_status": _status, "previous_error": str(row[4] or "")[:200]})
    _bump_worker_job_metric(str(row[1] or "probe"), "redriven")
    log.info(f"[worker-job] redriven job={job_id} from={_status} by={operator or '-'}")
    return {"job_id": job_id, "provider_id": row[0], "job_type": row[1] or "probe",
            "status": "queued", "redriven": True, "attempts": 0}





def context_ingest_webhook(repo_key: str, provider: str, event_header: str,
                           payload: dict, delivery_id: str = "") -> str:
    from src.domains.contracts.local.mgmt_local import MgmtServiceLocal

    return MgmtServiceLocal().context_ingest_webhook(
        repo_key, provider, event_header, dict(payload or {}), delivery_id)


def context_queue_snapshot() -> dict[str, dict[str, dict[str, Any]]]:
    from datetime import datetime, timezone

    states = {
        "job": ("pending", "leased", "ready", "permanent_failure"),
        "delivery": ("pending", "processing", "permanent_failure"),
    }
    out: dict[str, dict[str, dict[str, Any]]] = {
        q: {st: {"count": 0, "oldest_updated_at": 0.0} for st in st_names}
        for q, st_names in states.items()
    }
    try:
        with db_registry.cursor_for("mgmt") as c:
            for queue, table, st_names in (
                ("job", "t_context_job", states["job"]),
                ("delivery", "t_context_delivery", states["delivery"]),
            ):
                marks = ",".join("?" for _ in st_names)
                c.execute(
                    f"SELECT state, COUNT(*), MIN(updated_at) FROM {table} "
                    f"WHERE state IN ({marks}) GROUP BY state",
                    tuple(st_names),
                )
                for row in c.fetchall() or []:
                    state = str(row[0] or "")
                    if state not in out[queue]:
                        continue
                    oldest = 0.0
                    raw = str(row[2] or "")
                    if raw:
                        try:
                            oldest = datetime.strptime(
                                raw, "%Y-%m-%dT%H:%M:%SZ").replace(
                                tzinfo=timezone.utc).timestamp()
                        except ValueError:
                            oldest = 0.0
                    out[queue][state] = {"count": int(row[1] or 0),
                                         "oldest_updated_at": oldest}
    except Exception:
        return out
    return out


def managed_repo_keys_lookup(keys) -> frozenset[str] | None:
    import logging as _logging
    normalized = tuple(sorted({
        str(k or "").strip().lower() for k in (keys or ()) if str(k or "").strip()
    }))
    if not normalized:
        return frozenset()
    try:
        from src.kernel.owner_db import owner_db as _owner_db, owner_lock as _owner_lock
        with _owner_lock("mgmt"):
            cursor = _owner_db("mgmt").cursor()
            placeholders = ",".join("?" * len(normalized))
            rows = cursor.execute(
                f"SELECT repo_key FROM managed_repos WHERE LOWER(repo_key) IN ({placeholders})",
                normalized,
            ).fetchall()
        return frozenset(
            str(row[0] or "").strip() for row in rows if str(row[0] or "").strip()
        )
    except Exception:
        _logging.getLogger(__name__).warning(
            "managed_repo_keys_lookup projection query failed", exc_info=True)
        return None


def is_platform_admin_user(user: dict) -> bool:
    from src.domains.mgmt.auth.platform_admin import is_platform_admin_user as _impl
    return _impl(user)


try:
    from src.kernel.subgroup_routing import install_managed_repo_keys_loader as _install_loader
    _install_loader(managed_repo_keys_lookup)
except (ImportError, AttributeError, RuntimeError, TypeError) as _exc:
    import logging as _logging
    _logging.getLogger(__name__).warning(
        "managed repo keys projection loader registration failed: %s", _exc)


def get_client_ip(request) -> str:
    from src.domains.mgmt.auth.client_ip import get_client_ip as _impl

    return _impl(request)


def read_grape_accounts_mirror_source(source_cursor_factory) -> dict:
    from src.domains.mgmt.auth.account_mirror import read_source_account_rows
    return read_source_account_rows(source_cursor_factory)


def prepare_grape_accounts_mirror_rows(source_columns, source_rows, *,
                                       domain: str, protect: bool = True) -> dict:
    from src.domains.mgmt.auth.account_mirror import prepare_account_mirror_rows
    return prepare_account_mirror_rows(
        source_columns, source_rows, domain=domain, protect=protect
    )


def repo_dev_scene(repo_key: str) -> str:
    row = read_one_any("repo_dev_scene", (repo_key,))
    return str(row[0] or "") if row else ""


def user_owns_identity(username, user_id, owner_name: str = "", owner_id: str = "") -> bool:
    from src.domains.mgmt.ownership import user_owns_identity as _impl

    return _impl(username, user_id, owner_name, owner_id)


def authz_mode() -> str:
    from src.domains.mgmt.access_control import authz_mode as _impl

    return _impl()


def check_repo_write_access(user: dict, repo_key: str, capability: str = "") -> None:
    from src.domains.mgmt.access_control import check_repo_write_access as _impl

    return _impl(user, repo_key, capability)


def check_runtime_owner_or_admin(runtime_id: int, user: dict) -> dict:
    from src.domains.mgmt.access_control import check_runtime_owner_or_admin as _impl

    return _impl(runtime_id, user)









__all__ += ["prepare_grape_accounts_mirror_rows", "read_grape_accounts_mirror_source"]
