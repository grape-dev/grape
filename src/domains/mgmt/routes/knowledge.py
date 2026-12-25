from src.kernel.audit.decorators import audited
import os, time, uuid, hashlib, json
from src.kernel.repo_key import knowledge_obs_prefix
from fastapi import APIRouter, HTTPException, Depends, Query
from pydantic import BaseModel
from src.api.deps import (get_current_user_or_api_key, require_knowledge_entry_writer,
                          require_no_session_token)
from src.domains.mgmt.knowledge import read_entry_content
from src.domains.mgmt.auth.audit import log_audit
from src.kernel.agent_roles import ROLES, role_to_legacy
from src.kernel.config import log, WORKSPACE_DIR
from src.kernel.localfs import write_text as _atomic_write
from src.kernel.time_utils import normalize_event_time
from src.api.auth_caps import (capability_required_detail, is_worker_session,
                                session_can_write_repo)

router = APIRouter(prefix="/api/knowledge", tags=["knowledge"])


def _repo_base(repo_key: str) -> str:
    from src.kernel.repo_key import workspace_repo_dir
    return workspace_repo_dir(repo_key)


def _resolve_repo_key(repo: str) -> str:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo)
    if ":" in repo:
        return repo_key
    from src.kernel.repo_key import repo_key_candidates
    candidates = repo_key_candidates(repo)
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            placeholders = ",".join("?" * len(candidates))
            row = c.execute(f"SELECT repo_key FROM managed_repos WHERE repo_key IN ({placeholders}) LIMIT 1", candidates).fetchone()
            if row:
                return row[0]
            rows = c.execute(f"SELECT repo_key FROM user_repos WHERE repo_key IN ({placeholders})", candidates).fetchall()
            if rows:
                found = {r[0] for r in rows}
                for cand in candidates:
                    if ":" in cand and cand in found:
                        return cand
    except Exception:
        pass
    return repo_key


def _check_repo_member(user: dict, repo_key: str):
    if is_worker_session(user):
        from src.kernel.repo_key import parse_repo_key
        _tok_prov, _tok_owner, _tok_repo = parse_repo_key(user.get("repo_key") or "")
        _req_prov, _req_owner, _req_repo = parse_repo_key(repo_key)
        if _tok_owner and (_tok_prov, _tok_owner, _tok_repo) == (_req_prov, _req_owner, _req_repo):
            return
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权访问此仓库的知识库（仓库作用域不匹配）"})
    from src.domains.mgmt.user.db import get_user_repos
    user_id = user.get("id")
    if not user_id:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无法识别用户身份"})
    try:
        repos = get_user_repos(user_id) or []
        is_member = any(r.get("repo_key") == repo_key for r in repos)
        if not is_member:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权访问此仓库的知识库"})
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "权限校验失败"})


def _check_agent_entry_repo(user: dict, repo_key: str):
    if session_can_write_repo(user, repo_key):
        return
    raise HTTPException(status_code=403, detail=capability_required_detail(
        "repo_scope", user, "任务会话只能写入其绑定仓库的知识库"))


def _agent_issue_num(task_id: str) -> int:
    if not task_id:
        return 0
    try:
        from src.domains.runtime import public as runtime_public
        row = runtime_public.task_issue_repo(task_id)
        issue_id = str(row[0] or "") if row else ""
    except Exception as e:
        log.debug(f"[knowledge] task issue lookup failed for {task_id}: {e}")
        return 0
    from src.kernel.issue_ident import is_actionable_issue_number, normalize_issue_ident
    ident = normalize_issue_ident(issue_id)
    if not ident or not is_actionable_issue_number(ident) or not ident.isdigit():
        return 0
    return int(ident)


_ORG_SCOPE = "org"


def _reject_org_scope(row: dict):
    if (row or {}).get("scope") == _ORG_SCOPE:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "知识不存在"})


@router.get("", operation_id="knowledge_list", summary="List knowledge (paged)", description="Unified knowledge list: paged rows from DB only (stats live in a separate endpoint).")
def list_knowledge(user: dict = Depends(get_current_user_or_api_key),
                         repo: str = Query("", description="repo_key"),
                         source: str = Query("", description="按来源筛选：system/agent/manual"),
                         page: int = Query(1, ge=1, description="页码，从1开始"),
                         page_size: int = Query(50, ge=1, le=200, description="每页条数，默认50，1-200"),
                         sort: str = Query("", description="排序：latest=按更新时间倒序"),
                         q: str = Query("", description="搜索关键词（匹配 name/description）")):
    if not repo:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "必须指定 repo"})
    repo_key = _resolve_repo_key(repo)
    _check_repo_member(user, repo_key)

    from src.kernel.session_manager import db, db_lock

    where = "WHERE repo_key=? AND (scope IS NULL OR scope<>?)"
    params = [repo_key, _ORG_SCOPE]
    if source:
        where += " AND source=?"
        params.append(source)
    if q:
        where += " AND (name LIKE ? OR description LIKE ?)"
        params.extend([f"%{q}%", f"%{q}%"])

    with db_lock:
        c = db.cursor()
        total = c.execute(f"SELECT COUNT(*) FROM agent_shared_knowledge {where}", params).fetchone()[0]

        offset = (page - 1) * page_size
        rows = c.execute(
            f"SELECT id, scope, repo_key, agent_type, issue_num, file_path, status, "
            f"source_seq, created_by, created_at, obs_key, content_hash, updated_at, source, archived, description, name "
            f"FROM agent_shared_knowledge {where} "
            f"ORDER BY {'updated_at DESC,' if sort == 'latest' else ''} id DESC LIMIT ? OFFSET ?",
            params + [page_size, offset]
        ).fetchall()

    all_knowledge = []
    for r in rows:
        all_knowledge.append({
            "id": r[0],
            "scope": r[1],
            "repo_key": r[2],
            "agent_type": r[3] or "",
            "issue_num": r[4] or 0,
            "file_path": r[5] or "",
            "status": r[6] or "accepted",
            "source_seq": r[7] or 0,
            "created_by": r[8] or "",
            "created_at": normalize_event_time(r[9] or ""),
            "obs_key": r[10] or "",
            "source": r[13] or "",
            "description": r[15] or "",
            "name": r[16] or "",
            "issue_tag": f"Issue #{r[4]}" if r[4] and r[1] in ("issue", "issue_agent") else "",
        })

    kid_list = [k["id"] for k in all_knowledge if k["id"]]
    if kid_list:
        placeholders = ",".join("?" * len(kid_list))
        try:
            from src.kernel.db_registry import cursor_for

            with cursor_for("mgmt") as _ref_cur:
                _ref_cur.execute(
                    f"SELECT r.knowledge_id, r.scene_id, r.agent_type, r.enabled, s.name "
                    f"FROM scene_knowledge_ref r "
                    f"LEFT JOIN devops_pipeline_scene s ON r.scene_id = s.scene_id AND s.repo_key = ? AND s.is_active=1 "
                    f"WHERE r.knowledge_id IN ({placeholders})",
                    [repo_key] + kid_list
                )
                ref_rows = _ref_cur.fetchall()
            ref_map = {}
            for kid, sid, at, en, sname in ref_rows:
                ref_map.setdefault(kid, []).append(
                    {"scene_id": sid, "agent_type": at, "enabled": en, "scene_name": sname or ""})
            for k in all_knowledge:
                refs = ref_map.get(k["id"], [])
                k["refs"] = refs
                k["ref_summary"] = _build_ref_summary(refs)
        except Exception:
            for k in all_knowledge:
                k["refs"] = []
                k["ref_summary"] = "未关联"
    else:
        for k in all_knowledge:
            k["refs"] = []
            k["ref_summary"] = "未关联"

    return {
        "repo_key": repo_key,
        "knowledge": all_knowledge,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/stats", operation_id="knowledge_stats", summary="Knowledge stats", description="Knowledge counts grouped by system/agent/manual/unlinked.")
def knowledge_stats(user: dict = Depends(get_current_user_or_api_key),
                     repo: str = Query("")):
    if not repo:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "必须指定 repo"})
    repo_key = _resolve_repo_key(repo)
    _check_repo_member(user, repo_key)

    from src.kernel.session_manager import db, db_lock
    with db_lock:
        stats_row = db.cursor().execute(
            "SELECT "
            "SUM(CASE WHEN source='system' THEN 1 ELSE 0 END),"
            "SUM(CASE WHEN source='agent' THEN 1 ELSE 0 END),"
            "SUM(CASE WHEN source='manual' THEN 1 ELSE 0 END),"
            "SUM(CASE WHEN id NOT IN (SELECT DISTINCT knowledge_id FROM scene_knowledge_ref WHERE enabled=1) THEN 1 ELSE 0 END) "
            "FROM agent_shared_knowledge WHERE repo_key=? AND (scope IS NULL OR scope<>?)",
            (repo_key, _ORG_SCOPE)
        ).fetchone()
    return {
        "system": stats_row[0] or 0,
        "agent": stats_row[1] or 0,
        "manual": stats_row[2] or 0,
        "unlinked": stats_row[3] or 0,
        "content_limit_bytes": MAX_CONTENT_BYTES,
        "content_limit_display": _format_content_limit(MAX_CONTENT_BYTES),
    }



class KnowledgeEntryBody(BaseModel):
    repo: str = ""
    content: str = ""
    agent_type: str = ""
    description: str = ""
    name: str = ""
    scene_ids: list[str] = []
    agent_types: list[str] = []

class KnowledgeUpdateBody(BaseModel):
    content: str = ""
    description: str = ""
    name: str = ""

MAX_NAME_LEN = 50
MAX_DESC_LEN = 200
_DEFAULT_MAX_CONTENT_BYTES = 5 * 1024 * 1024
_MIN_CONTENT_BYTES = 1024
_CONTENT_LIMIT_CONFIG_HINT = "，可通过环境变量 KNOWLEDGE_MAX_CONTENT_BYTES 调整"


def _resolve_max_content_bytes() -> int:
    raw = os.environ.get("KNOWLEDGE_MAX_CONTENT_BYTES")
    if raw is None or raw == "":
        return _DEFAULT_MAX_CONTENT_BYTES
    try:
        value = int(raw)
    except ValueError:
        log.warning(
            f"[knowledge] KNOWLEDGE_MAX_CONTENT_BYTES={raw!r} 不是合法整数，"
            f"回退默认值 {_DEFAULT_MAX_CONTENT_BYTES}"
        )
        return _DEFAULT_MAX_CONTENT_BYTES
    if value < _MIN_CONTENT_BYTES:
        log.warning(
            f"[knowledge] KNOWLEDGE_MAX_CONTENT_BYTES={value} 低于下限 {_MIN_CONTENT_BYTES}，"
            f"已钳制为 {_MIN_CONTENT_BYTES}"
        )
        return _MIN_CONTENT_BYTES
    return value


MAX_CONTENT_BYTES = _resolve_max_content_bytes()


def _format_content_limit(limit_bytes: int) -> str:
    if limit_bytes >= 1024 * 1024 and limit_bytes % (1024 * 1024) == 0:
        return f"{limit_bytes // (1024 * 1024)}MB"
    return f"{max(1, limit_bytes // 1024)}KB"


VALID_AGENT_TYPES = set(role_to_legacy(r) for r in ROLES) | {"chat"}


class KnowledgeRefBody(BaseModel):
    scene_id: str = ""
    agent_type: str = ""

class KnowledgeRefBatchBody(BaseModel):
    scene_ids: list[str] = []
    agent_types: list[str] = []

class KnowledgeRefUpdateBody(BaseModel):
    enabled: bool = True



def _build_ref_summary(refs: list) -> str:
    if not refs:
        return "未关联"
    enabled_refs = [r for r in refs if r.get("enabled")]
    if not enabled_refs:
        return "未关联"
    scene_count = sum(1 for r in enabled_refs if r.get("scene_id"))
    agent_types = [r.get("agent_type") for r in enabled_refs if r.get("agent_type")]
    parts = []
    if scene_count:
        parts.append(f"已关联 {scene_count} 个场景")
    if agent_types:
        parts.append(f"已关联 {', '.join(set(agent_types))}")
    return " · ".join(parts) if parts else "已关联"


def _get_knowledge_by_id(knowledge_id: int):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        row = db.cursor().execute(
            "SELECT id, scope, repo_key, agent_type, issue_num, file_path, "
            "status, source_seq, created_by, created_at, obs_key, content_hash, "
            "updated_at, source, archived, description, name "
            "FROM agent_shared_knowledge WHERE id = ?",
            (knowledge_id,)
        ).fetchone()
    if not row:
        return None
    return {
        "id": row[0], "scope": row[1], "repo_key": row[2],
        "agent_type": row[3] or "", "issue_num": row[4] or 0,
        "file_path": row[5], "status": row[6] or "accepted",
        "source_seq": row[7] or 0, "created_by": row[8] or "",
        "created_at": row[9] or "", "obs_key": row[10] or "",
        "content_hash": row[11] or "", "updated_at": row[12] or "",
        "source": row[13] or "", "archived": row[14] or 0,
        "description": row[15] or "",
        "name": row[16] or "",
    }


def _require_repo_admin(user: dict, repo_key: str, message: str):
    from src.domains.mgmt.user.db import get_user_repos
    user_id = user.get("id")
    try:
        repos = get_user_repos(user_id) or []
        is_admin = any(r.get("repo_key") == repo_key and r.get("is_admin") for r in repos)
        if not is_admin:
            raise HTTPException(status_code=403, detail={"code": 403, "message": message})
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "权限校验失败"})


def _check_ref_permission(knowledge_id: int, user: dict):
    row = _get_knowledge_by_id(knowledge_id)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "知识不存在"})
    _reject_org_scope(row)
    if row["source"] == "manual":
        if row["created_by"] != user.get("username"):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "仅创建者可管理关联"})
    else:
        _require_repo_admin(user, row.get("repo_key", ""), "仅仓库托管者可管理系统知识的关联")
    return row


def _update_knowledge_content(knowledge_id: int, row: dict, new_content: str):
    repo_key = row["repo_key"]
    file_path = row["file_path"]
    from src.kernel.repo_key import workspace_repo_dir
    from src.kernel.localfs import safe_workspace_path
    try:
        full = safe_workspace_path(file_path)
    except ValueError:
        full = os.path.normpath(os.path.join(workspace_repo_dir(repo_key), file_path))
    _atomic_write(full, new_content)

    obs_key = row.get("obs_key", "")
    content_hash = ""
    try:
        from src.domains.runtime.public import get_storage
        storage = get_storage()
        if storage is not None and obs_key:
            with open(full, "rb") as f:
                file_bytes = f.read()
            storage.save_bytes(obs_key, file_bytes)
            content_hash = hashlib.sha256(file_bytes).hexdigest()
    except Exception as e:
        log.warning(f"[knowledge] OBS update failed for {obs_key}: {e}")

    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.cursor().execute(
            "UPDATE agent_shared_knowledge "
            "SET content_hash = ?, updated_at = datetime('now') WHERE id = ?",
            (content_hash, knowledge_id)
        )
        db.commit()


def _delete_knowledge_full(knowledge_id: int, row: dict):
    from src.kernel.session_manager import db, db_lock

    obs_key = row.get("obs_key", "")
    if obs_key:
        try:
            from src.domains.runtime.public import get_storage
            storage = get_storage()
            if storage is not None:
                storage.delete_object(obs_key)
        except Exception as e:
            log.warning(f"[knowledge] OBS delete failed for {obs_key}: {e}")

    file_path = row.get("file_path", "")
    if file_path:
        from src.kernel.repo_key import workspace_repo_dir
        from src.kernel.localfs import safe_workspace_path
        try:
            full = safe_workspace_path(file_path)
        except ValueError:
            full = os.path.normpath(os.path.join(workspace_repo_dir(row.get("repo_key", "")), file_path))
        if os.path.isfile(full):
            try:
                os.remove(full)
            except Exception:
                pass

    with db_lock:
        db.cursor().execute("DELETE FROM scene_knowledge_ref WHERE knowledge_id = ?", (knowledge_id,))
        db.cursor().execute("DELETE FROM agent_shared_knowledge WHERE id = ?", (knowledge_id,))
        db.commit()



@router.post("/entry", operation_id="knowledge_entry_create", summary="Create knowledge entry", description=(
    "Creates a knowledge entry from plain text. Credentials: user JWT / grape_ API Key / internal "
    "(user_scope, source=manual, repo membership checked), or a task session (tk_) holding the "
    "knowledge:write scope (source=agent, limited to the session's bound repo; out-of-scope "
    "repo/scene returns 403 with capability=repo_scope/scene_scope, missing scope returns 403 "
    "capability=knowledge:write)."))
@audited
def create_knowledge_entry(body: KnowledgeEntryBody,
                           user: dict = Depends(require_knowledge_entry_writer)):
    if not (body.name or "").strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "name 必填"})
    if len(body.name.strip()) > MAX_NAME_LEN:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"name 不能超过 {MAX_NAME_LEN} 字符"})
    if not (body.content or "").strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "content 必填"})
    if len(body.content.encode("utf-8")) > MAX_CONTENT_BYTES:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"content 不能超过 {_format_content_limit(MAX_CONTENT_BYTES)}{_CONTENT_LIMIT_CONFIG_HINT}"})
    if body.description and len(body.description) > MAX_DESC_LEN:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"description 不能超过 {MAX_DESC_LEN} 字符"})
    if not body.repo:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "必须指定 repo"})

    scene_ids = body.scene_ids or []
    agent_types = body.agent_types or []

    if agent_types:
        invalid = [at for at in agent_types if at not in VALID_AGENT_TYPES]
        if invalid:
            raise HTTPException(status_code=400,
                detail={"code": 400, "message": f"不支持的 Agent 类型: {invalid}"})

    repo_key = _resolve_repo_key(body.repo)
    is_agent = is_worker_session(user)
    if is_agent:
        _check_agent_entry_repo(user, repo_key)
    else:
        _check_repo_member(user, repo_key)

    if scene_ids:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            placeholders = ",".join("?" * len(scene_ids))
            valid_rows = db.cursor().execute(
                f"SELECT scene_id FROM devops_pipeline_scene "
                f"WHERE is_active=1 AND repo_key=? AND scene_id IN ({placeholders})",
                [repo_key] + scene_ids
            ).fetchall()
        valid_ids = {r[0] for r in valid_rows}
        invalid = [sid for sid in scene_ids if sid not in valid_ids]
        if invalid:
            if is_agent:
                raise HTTPException(status_code=403, detail=capability_required_detail(
                    "scene_scope", user, f"任务会话不能绑定本仓库之外的场景: {invalid}"))
            raise HTTPException(status_code=400,
                detail={"code": 400, "message": f"场景不存在: {invalid}"})

    base = _repo_base(repo_key)
    if is_agent:
        task_id = str(user.get("session_key") or "")
        agent_type = str(user.get("agent_type") or "")
        issue_num = _agent_issue_num(task_id)
        created_by = f"agent:{task_id}" if task_id else "agent"
        source = "agent"
        owner_dir = os.path.join("agent", agent_type or "agent")
        obs_owner = f"agent/{agent_type or 'agent'}"
    else:
        username = str(user.get("username") or user.get("id") or "user")
        issue_num = 0
        created_by = username
        source = "manual"
        owner_dir = os.path.join("member", username)
        obs_owner = f"member/{username}"
    filename = f"entry_{int(time.time())}_{uuid.uuid4().hex[:6]}.md"
    entry_dir = os.path.join(base, "project-info", owner_dir)
    file_path = os.path.join(entry_dir, filename)
    _atomic_write(file_path, body.content.strip())

    rel = os.path.relpath(file_path, WORKSPACE_DIR)
    content_hash = hashlib.sha256(body.content.encode("utf-8")).hexdigest()

    obs_key = ""
    try:
        from src.domains.runtime.public import get_storage
        storage = get_storage()
        if storage is not None:
            obs_key = f"{knowledge_obs_prefix(repo_key)}/{obs_owner}/{filename}"
            with open(file_path, "rb") as f:
                storage.save_bytes(obs_key, f.read())
    except Exception as e:
        log.warning(f"[knowledge] entry OBS save failed: {e}")

    items = [(sid, "") for sid in scene_ids] + [("", at) for at in agent_types]

    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO agent_shared_knowledge "
                "(scope, repo_key, agent_type, issue_num, file_path, obs_key, content_hash, status, source_seq, created_by, source, description, name) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("member", repo_key, body.agent_type or "", issue_num, rel, obs_key, content_hash, "accepted", 0, created_by, source, body.description or "", body.name.strip())
            )
            kid = c.lastrowid

            ref_enabled = 0 if is_agent else 1
            for scene_id, agent_type in items:
                if not scene_id and not agent_type:
                    continue
                existing = c.execute(
                    "SELECT id FROM scene_knowledge_ref "
                    "WHERE knowledge_id=? AND scene_id=? AND agent_type=?",
                    (kid, scene_id, agent_type)
                ).fetchone()
                if not existing:
                    c.execute(
                        "INSERT INTO scene_knowledge_ref "
                        "(knowledge_id, scene_id, agent_type, enabled, created_by) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (kid, scene_id, agent_type, ref_enabled, created_by)
                    )

            db.commit()
    except Exception as e:
        try:
            db.rollback()
        except Exception:
            pass
        try:
            if os.path.isfile(file_path):
                os.remove(file_path)
        except Exception:
            pass
        if obs_key:
            try:
                from src.domains.runtime.public import get_storage
                storage = get_storage()
                if storage is not None:
                    storage.delete_object(obs_key)
            except Exception:
                pass
        log.warning(f"[knowledge] entry create failed, cleaned up {file_path}: {e}")
        raise

    log_audit("knowledge_entry_create",
              user_id=str(user.get("id") or ""),
              operator_id=str(user.get("id") or ""),
              detail={"knowledge_id": kid, "repo_key": repo_key,
                      "source": source, "created_by": created_by,
                      "session_key": str(user.get("session_key") or "")})

    return {"ok": True, "message": "知识已创建", "file_path": rel, "id": kid}



@router.get("/{knowledge_id}", operation_id="knowledge_detail", summary="Knowledge detail", description="Returns a single knowledge full text by id.")
def get_knowledge_detail(knowledge_id: int, user: dict = Depends(get_current_user_or_api_key)):
    row = _get_knowledge_by_id(knowledge_id)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "知识不存在"})
    _reject_org_scope(row)

    content = read_entry_content(row["repo_key"], row.get("obs_key", ""), row.get("file_path", ""), row.get("content_hash", ""))

    from src.kernel.session_manager import db, db_lock
    with db_lock:
        refs = db.cursor().execute(
            "SELECT r.id, r.scene_id, r.agent_type, r.enabled, r.created_by, r.created_at, "
            "s.name, s.description, s.display_name, s.scene_id, s.nodes_json "
            "FROM scene_knowledge_ref r "
            "LEFT JOIN devops_pipeline_scene s ON r.scene_id = s.scene_id AND s.repo_key = ? AND s.is_active=1 "
            "WHERE r.knowledge_id = ? ORDER BY r.id",
            (row["repo_key"], knowledge_id)
        ).fetchall()

    ref_list = []
    for r in refs:
        scene_name = r[6] or ""
        scene_description = r[7] or ""
        scene_display_name = r[8] or scene_name
        pipeline_chain = ""
        if r[10]:
            try:
                nodes = json.loads(r[10])
                pipeline_chain = " → ".join(n.get("tag", n.get("id", "")) for n in nodes if n.get("enabled", True))
            except Exception:
                pass
        ref_list.append({
            "id": r[0], "scene_id": r[1], "agent_type": r[2], "enabled": r[3],
            "created_by": r[4], "created_at": r[5],
            "scene_name": scene_name, "scene_display_name": scene_display_name,
            "scene_description": scene_description,
            "scene_pipeline": pipeline_chain,
        })

    return {
        "id": knowledge_id,
        "source": row["source"], "scope": row["scope"],
        "repo_key": row["repo_key"], "agent_type": row["agent_type"],
        "issue_num": row["issue_num"], "file_path": row["file_path"],
        "obs_key": row["obs_key"], "content": content,
        "archived": row["archived"], "created_by": row["created_by"],
        "created_at": row["created_at"], "description": row.get("description", ""),
        "name": row.get("name", ""),
        "refs": ref_list,
    }


@router.put("/{knowledge_id}", operation_id="knowledge_update", summary="Update knowledge", description="Edits knowledge content (only source=manual).")
@audited
def update_knowledge(knowledge_id: int, body: KnowledgeUpdateBody,
                     user: dict = Depends(require_no_session_token)):
    row = _get_knowledge_by_id(knowledge_id)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "知识不存在"})
    _reject_org_scope(row)
    if row["source"] != "manual":
        raise HTTPException(status_code=403, detail={"code": 403, "message": "系统生成的知识不可编辑"})
    if row["created_by"] != user.get("username"):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "仅创建者可编辑"})

    if not (body.name or "").strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "name 必填"})
    if len(body.name.strip()) > MAX_NAME_LEN:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"name 不能超过 {MAX_NAME_LEN} 字符"})
    if not (body.content or "").strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "content 必填"})
    if len(body.content.encode("utf-8")) > MAX_CONTENT_BYTES:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"content 不能超过 {_format_content_limit(MAX_CONTENT_BYTES)}{_CONTENT_LIMIT_CONFIG_HINT}"})
    if body.description and len(body.description) > MAX_DESC_LEN:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"description 不能超过 {MAX_DESC_LEN} 字符"})

    _update_knowledge_content(knowledge_id, row, body.content)

    if body.description is not None or body.name is not None:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            sets = []
            vals = []
            if body.description is not None:
                sets.append("description=?")
                vals.append(body.description)
            if body.name is not None and body.name.strip():
                sets.append("name=?")
                vals.append(body.name.strip())
            if sets:
                vals.append(knowledge_id)
                db.cursor().execute(
                    f"UPDATE agent_shared_knowledge SET {', '.join(sets)} WHERE id=?",
                    vals
                )
                db.commit()

    return {"ok": True, "message": "知识已更新"}


@router.delete("/{knowledge_id}", operation_id="knowledge_delete", summary="Delete knowledge entry", description="Deletes a source=manual knowledge entry (creator only) or a source=agent entry (repository admin).")
@audited
def delete_knowledge_by_id(knowledge_id: int, user: dict = Depends(require_no_session_token)):
    row = _get_knowledge_by_id(knowledge_id)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "知识不存在"})
    _reject_org_scope(row)
    if row["source"] == "manual":
        if row["created_by"] != user.get("username"):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "仅创建者可删除"})
    elif row["source"] == "agent":
        _require_repo_admin(user, row.get("repo_key", ""), "仅仓库托管者可撤销任务会话登记的知识")
    else:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "系统生成的知识不可删除"})

    _delete_knowledge_full(knowledge_id, row)
    log_audit("knowledge_entry_delete",
              user_id=str(user.get("id") or ""),
              operator_id=str(user.get("id") or ""),
              detail={"knowledge_id": knowledge_id, "repo_key": row.get("repo_key", ""),
                      "source": row.get("source", ""), "name": row.get("name", "")})
    return {"ok": True, "message": "知识已删除"}





@router.get("/{knowledge_id}/refs", operation_id="knowledge_refs_list", summary="List knowledge refs", description="Lists all refs of a knowledge item.")
def get_knowledge_refs(knowledge_id: int, user: dict = Depends(require_no_session_token)):
    _check_ref_permission(knowledge_id, user)
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        rows = db.cursor().execute(
            "SELECT id, scene_id, agent_type, enabled, created_by, created_at, updated_at, updated_by "
            "FROM scene_knowledge_ref WHERE knowledge_id = ? ORDER BY id",
            (knowledge_id,)
        ).fetchall()
    return {"refs": [{"id": r[0], "scene_id": r[1], "agent_type": r[2], "enabled": r[3],
                        "created_by": r[4], "created_at": r[5], "updated_at": r[6], "updated_by": r[7]}
                       for r in rows]}


@router.post("/{knowledge_id}/refs", operation_id="knowledge_ref_create", summary="Add knowledge ref", description="Adds a scene/agent ref to a knowledge item.")
@audited
def add_knowledge_ref(knowledge_id: int, body: KnowledgeRefBody,
                      user: dict = Depends(require_no_session_token)):
    _check_ref_permission(knowledge_id, user)

    from src.kernel.session_manager import db, db_lock
    scene_id = body.scene_id or ""
    agent_type = body.agent_type or ""
    if not scene_id and not agent_type:
        raise HTTPException(status_code=400,
            detail={"code": 400, "message": "scene_id 和 agent_type 不能同时为空，必须绑定到场景或 Agent"})
    with db_lock:
        count = db.cursor().execute(
            "SELECT COUNT(*) FROM scene_knowledge_ref "
            "WHERE knowledge_id=? AND scene_id=? AND agent_type=? AND enabled=1",
            (knowledge_id, scene_id, agent_type)
        ).fetchone()[0]
    if count >= 20:
        raise HTTPException(status_code=400,
            detail={"code": 400, "message": "每个场景每个 Agent 节点最多关联 20 条知识"})

    username = str(user.get("username") or "")
    try:
        with db_lock:
            c = db.cursor()
            existing = c.execute(
                "SELECT id, enabled FROM scene_knowledge_ref "
                "WHERE knowledge_id=? AND scene_id=? AND agent_type=?",
                (knowledge_id, scene_id, agent_type)
            ).fetchone()
            if existing:
                if existing[1] == 0:
                    c.execute(
                        "UPDATE scene_knowledge_ref SET enabled=1, updated_by=? WHERE id=?",
                        (username, existing[0])
                    )
                    db.commit()
            else:
                c.execute(
                    "INSERT INTO scene_knowledge_ref "
                    "(knowledge_id, scene_id, agent_type, enabled, created_by) "
                    "VALUES (?, ?, ?, 1, ?)",
                    (knowledge_id, scene_id, agent_type, username)
                )
                db.commit()
    except Exception as e:
        err_msg = str(e).upper()
        if "UNIQUE" in err_msg or "DUPLICATE" in err_msg:
            raise HTTPException(status_code=409,
                detail={"code": 409, "message": "该知识已绑定此场景/Agent 类型"})
        raise
    return {"ok": True}


@router.post("/{knowledge_id}/refs/batch", operation_id="knowledge_add_refs_batch",
             summary="Add knowledge refs (batch)",
             description="Batch-adds scene/agent refs to a knowledge item (idempotent, skips existing).")
@audited
def add_knowledge_refs_batch(knowledge_id: int, body: KnowledgeRefBatchBody,
                              user: dict = Depends(require_no_session_token)):
    row = _check_ref_permission(knowledge_id, user)
    username = str(user.get("username") or "")
    from src.kernel.session_manager import db, db_lock

    scene_ids = body.scene_ids or []
    agent_types = body.agent_types or []

    if agent_types:
        invalid = [at for at in agent_types if at not in VALID_AGENT_TYPES]
        if invalid:
            raise HTTPException(status_code=400,
                detail={"code": 400, "message": f"不支持的 Agent 类型: {invalid}"})

    repo_key = row.get("repo_key", "")
    if scene_ids:
        with db_lock:
            placeholders = ",".join("?" * len(scene_ids))
            valid_rows = db.cursor().execute(
                f"SELECT scene_id FROM devops_pipeline_scene "
                f"WHERE is_active=1 AND repo_key=? AND scene_id IN ({placeholders})",
                [repo_key] + scene_ids
            ).fetchall()
        valid_ids = {r[0] for r in valid_rows}
        invalid = [sid for sid in scene_ids if sid not in valid_ids]
        if invalid:
            raise HTTPException(status_code=400,
                detail={"code": 400, "message": f"场景不存在: {invalid}"})

    added = 0
    items = []
    for sid in scene_ids:
        items.append((sid, ""))
    for at in agent_types:
        items.append(("", at))
    try:
        with db_lock:
            c = db.cursor()
            for scene_id, agent_type in items:
                if not scene_id and not agent_type:
                    continue
                existing = c.execute(
                    "SELECT id FROM scene_knowledge_ref "
                    "WHERE knowledge_id=? AND scene_id=? AND agent_type=?",
                    (knowledge_id, scene_id, agent_type)
                ).fetchone()
                if not existing:
                    c.execute(
                        "INSERT INTO scene_knowledge_ref "
                        "(knowledge_id, scene_id, agent_type, enabled, created_by) "
                        "VALUES (?, ?, ?, 1, ?)",
                        (knowledge_id, scene_id, agent_type, username)
                    )
                    added += 1
            db.commit()
    except Exception as e:
        try:
            db.rollback()
        except Exception:
            pass
        err_msg = str(e).upper()
        if "UNIQUE" in err_msg or "DUPLICATE" in err_msg:
            try:
                with db_lock:
                    count = db.cursor().execute(
                        "SELECT COUNT(*) FROM scene_knowledge_ref "
                        "WHERE knowledge_id=? AND enabled=1",
                        (knowledge_id,)
                    ).fetchone()[0]
                return {"ok": True, "added": 0, "message": "关联已存在（并发去重）", "total": count}
            except Exception:
                raise HTTPException(status_code=409,
                    detail={"code": 409, "message": "该知识已绑定此场景/Agent 类型"})
        raise
    return {"ok": True, "added": added}


@router.put("/ref/{ref_id}", operation_id="knowledge_ref_update", summary="Update knowledge ref", description="Toggles a ref's enabled switch.")
@audited
def update_knowledge_ref(ref_id: int, body: KnowledgeRefUpdateBody,
                         user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        row = db.cursor().execute(
            "SELECT k.repo_key FROM scene_knowledge_ref r "
            "JOIN agent_shared_knowledge k ON r.knowledge_id = k.id "
            "WHERE r.id = ?", (ref_id,)
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "关联记录不存在"})
    _check_repo_member(user, row["repo_key"] if isinstance(row, dict) else row[0])
    username = str(user.get("username") or "")
    with db_lock:
        db.cursor().execute(
            "UPDATE scene_knowledge_ref SET enabled = ?, updated_by = ? WHERE id = ?",
            (1 if body.enabled else 0, username, ref_id)
        )
        db.commit()
    return {"ok": True}


@router.delete("/ref/{ref_id}", operation_id="knowledge_ref_delete", summary="Delete knowledge ref", description="Deletes a ref of a knowledge item.")
@audited
def delete_knowledge_ref(ref_id: int, user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        row = db.cursor().execute(
            "SELECT k.repo_key FROM scene_knowledge_ref r "
            "JOIN agent_shared_knowledge k ON r.knowledge_id = k.id "
            "WHERE r.id = ?", (ref_id,)
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "关联记录不存在"})
    _check_repo_member(user, row["repo_key"] if isinstance(row, dict) else row[0])
    with db_lock:
        db.cursor().execute("DELETE FROM scene_knowledge_ref WHERE id = ?", (ref_id,))
        db.commit()
    return {"ok": True}
