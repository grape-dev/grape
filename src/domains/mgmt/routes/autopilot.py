
from __future__ import annotations
from src.kernel.audit.decorators import audited

import json

from datetime import datetime, timezone

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from src.api.exception_handlers import INTERNAL_ERROR_MESSAGE

from pydantic import BaseModel, field_validator

from src.api.deps import get_current_user_or_api_key, check_repo_access, check_repo_write_access

from src.kernel.config import log

from src.kernel.session_manager import db, db_lock
from src.domains.runtime import public as _rt_ap
from src.domains.mgmt.autopilot_state import (
    AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION,
    AUTOPILOT_STATE_BLOCKED_PAYLOAD,
    AUTOPILOT_STATE_BLOCKED_PAYLOAD_REPEAT,
    AUTOPILOT_STATE_OK,
    dispatch_reason,
    reason_for_state,
)



router = APIRouter(prefix="/api/autopilot", tags=["autopilot"])

_FIXED_AGENT_TYPE = "issue"

def _validate_cron(cron_expr: str) -> bool:
    try:
        from croniter import croniter
        croniter(cron_expr, datetime.now(timezone.utc))
        return True
    except Exception:
        return False

def _compute_next_run(cron_expr: str) -> str:
    try:
        from croniter import croniter
        now_local = datetime.now().astimezone()
        cron = croniter(cron_expr, now_local)
        nxt = cron.get_next(datetime)
        if nxt.tzinfo is None:
            nxt = nxt.astimezone()
        return nxt.isoformat()
    except Exception:
        return ""

def _reject_missing_task_repo_key(user: dict, task_id: int) -> None:
    log.warning(
        f"Autopilot: task {task_id} has empty repo_key, access denied "
        f"user={user.get('username', '')} id={user.get('id', '')}")
    raise HTTPException(status_code=409, detail={
        "code": 409,
        "error_code": "TASK_REPO_KEY_MISSING",
        "message": "任务缺少仓库归属，禁止操作",
    })

def _reject_blank_repo_key() -> None:
    raise HTTPException(status_code=400, detail={
        "code": 400,
        "error_code": "REPO_KEY_REQUIRED",
        "message": "repo_key 不能为空",
    })

def _check_task_access(user: dict, task_id: int, write_capability: str = "") -> dict:
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT id, repo_key FROM autopilot_tasks WHERE id=?", (task_id,)
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "task not found"})
    task_repo_key = (row[1] or "").strip()
    if not task_repo_key:
        _reject_missing_task_repo_key(user, task_id)
    check_repo_access(user, task_repo_key)
    if write_capability:
        check_repo_write_access(user, task_repo_key, write_capability)
    return {"id": row[0], "repo_key": task_repo_key}

def _check_exec_access(user: dict, exec_id: int, write_capability: str = "") -> dict:
    _ex = _rt_ap.read_one_any("autopilot_execution_brief", (exec_id,))
    if not _ex:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "execution not found"})
    with db_lock:
        c = db.cursor()
        _t = c.execute("SELECT repo_key FROM autopilot_tasks WHERE id=?",
                       (int(_ex[1]),)).fetchone()
    if not _t:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "task not found"})
    row = (int(_ex[0]), int(_ex[1]), _t[0])
    repo_key = (row[2] or "").strip()
    if not repo_key:
        _reject_missing_task_repo_key(user, row[1])
    check_repo_access(user, repo_key)
    if write_capability:
        check_repo_write_access(user, repo_key, write_capability)
    return {"id": row[0], "task_id": row[1], "repo_key": repo_key}

def _validate_engine_runtime_ids(user: dict, repo_key: str, engine_ids: list) -> None:
    if not engine_ids:
        return
    from src.kernel.repo_key import from_repo_key
    from src.domains.mgmt.user import db as user_db
    from src.domains.mgmt.routes.settings import _build_cred_map, _make_visible_credential_fn
    uid = str(user.get("id") or "")
    uname = user.get("username") or ""
    user_repos = {r["full_name"] for r in (user_db.get_user_repos(uid) if uid else [])}
    repo_base = from_repo_key(repo_key or "")
    cred_map = _build_cred_map(db, db_lock)
    _visible = _make_visible_credential_fn(uname, user_repos, repo_filter=repo_base)
    try:
        ids = [int(x) for x in engine_ids]
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "invalid engine_runtime_ids"})
    rt_cred = _rt_ap.runtimes_credential_ids_any(ids)
    invalid = []
    for eid in ids:
        if eid not in rt_cred:
            invalid.append(str(eid))
            continue
        cid = rt_cred[eid]
        cred = cred_map.get(cid) or {"scope": "global", "owner_name": "", "owner_id": "", "repo_key": ""}
        if cred.get("status") == "revoked":
            invalid.append(str(eid))
            continue
        if not _visible(cid, cred.get("scope", "global"), cred.get("owner_name", ""),
                        cred.get("owner_id", ""), from_repo_key(cred.get("repo_key", "")),
                        cred.get("repo_keys") or ()):
            invalid.append(str(eid))
    if invalid:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": f"engine runtime ids not available for this repo/user: {', '.join(invalid)}"})


def _validate_engine_runtime_uids(user: dict, repo_key: str, engine_uids: list) -> None:
    if not engine_uids:
        return
    from src.kernel.repo_key import from_repo_key
    from src.domains.mgmt.user import db as user_db
    from src.domains.mgmt.routes.settings import _build_cred_map, _make_visible_credential_fn
    from src.kernel.engine_uid import is_uid_str
    uid = user.get("id") or 0
    uname = user.get("username") or ""
    user_repos = {r["full_name"] for r in (user_db.get_user_repos(uid) if uid else [])}
    repo_base = from_repo_key(repo_key or "")
    cred_map = _build_cred_map(db, db_lock)
    _visible = _make_visible_credential_fn(uname, user_repos, repo_filter=repo_base)
    invalid = []
    norm = []
    for u in engine_uids:
        v = str(u or "").strip().lower()
        if not is_uid_str(v):
            raise HTTPException(status_code=400, detail={"code": 400, "message": "invalid engine_runtime_uids"})
        norm.append(v)
    from src.domains.runtime import public as runtime_public
    try:
        rows = runtime_public.runtime_cred_rows_by_engine_uids(norm)
    except Exception as e:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": f"engine_runtime_uids validation failed: {e}"})
    by_uid = {(r[0] or "").strip().lower(): ((r[1] or 0), (r[2] or 0)) for r in rows}
    for v in norm:
        hit = by_uid.get(v)
        if not hit:
            invalid.append(v)
            continue
        rid, cid = hit
        cred = cred_map.get(cid) or {"scope": "global", "owner_name": "", "owner_id": "", "repo_key": ""}
        if cred.get("status") == "revoked":
            invalid.append(v)
            continue
        if not _visible(cid, cred.get("scope", "global"), cred.get("owner_name", ""),
                        cred.get("owner_id", ""), from_repo_key(cred.get("repo_key", "")),
                        cred.get("repo_keys") or ()):
            invalid.append(v)
    if invalid:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": f"engine runtime uids not available for this repo/user: {', '.join(invalid)}"})


def _reject_dual_engine_fields(uids: list, ids: list) -> None:
    if uids and ids:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "engine_runtime_uids and engine_runtime_ids must not both be non-empty"
                       " (uid mode is authoritative; legacy ids field is read-only)"})


def _autopilot_exec_cols() -> list:
    from src.kernel.bulk_read import reader
    with reader() as c:
        c.execute("PRAGMA table_info(autopilot_executions)")
        return [r[1] for r in c.fetchall()]

def _validate_custom_fields(fields) -> None:
    from src.kernel.scene_custom_env import custom_env_error

    errors: list[tuple[str, str]] = []
    for f in (fields or []):
        if not isinstance(f, dict):
            continue
        _name = str(f.get("name") or "").strip()
        _err = custom_env_error(_name)
        if _err:
            errors.append((_name or "<空>", _err))
    if errors:
        _names = [n for n, _ in errors if n != "<空>"]
        _shown = ", ".join(n for n, _ in errors)
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": f"custom_fields 校验失败，冲突/非法变量名: {_shown}；"
                       + "；".join(e for _, e in errors),
            "invalid_names": _names,
        })


def _load_old_custom_fields(task_id: int) -> list:
    try:
        from src.domains.mgmt import public as _mgmt_public
        raw = _mgmt_public.autopilot_task_custom_fields_any(task_id)
        if raw:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
            return parsed if isinstance(parsed, list) else []
    except Exception as e:
        log.warning(f"Autopilot: load old custom_fields failed for task {task_id}: {e}")
    return []


_MGMT_STATE_BLOCKED_PAYLOAD = AUTOPILOT_STATE_BLOCKED_PAYLOAD
_MGMT_STATE_BLOCKED_PAYLOAD_REPEAT = AUTOPILOT_STATE_BLOCKED_PAYLOAD_REPEAT


def _payload_rejection(instruction: str, action: str, task_id: int = 0,
                       username: str = "") -> dict | None:
    from src.domains.runtime.engine import payload_guard as _pg

    _kinds = _pg.blocked_kinds(instruction)
    if not _kinds:
        return None
    log.error(
        f"[autopilot-payload-blocked] action={action} task={task_id} "
        f"user={username or ''} kinds={','.join(_kinds)} "
        f"payload_hash={_pg.payload_hash_prefix(instruction)}")
    return {
        "code": 400,
        "message": "指令命中安全载荷审查，已拒绝入库",
        "reason_code": "payload_rejected",
        "findings": _kinds,
    }


def _row_to_task(row) -> dict:
    import json as _json
    engine_ids = []
    if len(row) > 14 and row[14]:
        try:
            engine_ids = _json.loads(row[14])
        except Exception:
            engine_ids = []
    custom_fields = []
    if len(row) > 15 and row[15]:
        try:
            custom_fields = _json.loads(row[15])
        except Exception:
            custom_fields = []
    try:
        from src.kernel.scene_custom_env import is_reserved_name

        custom_fields = [
            f for f in custom_fields
            if not (isinstance(f, dict)
                    and is_reserved_name(str(f.get("name") or "").strip()))
        ]
    except Exception as _cf_err:
        log.debug(f"autopilot: reserved custom_fields filter skipped: {_cf_err}")
    work_branch = row[16] if len(row) > 16 else ""
    engine_uids = []
    if len(row) > 17 and row[17]:
        try:
            engine_uids = _json.loads(row[17])
        except Exception:
            engine_uids = []
    dispatch_state = (row[18] if len(row) > 18 else "") or ""
    dispatch_state_reason = (row[19] if len(row) > 19 else "") or ""
    dispatch_state_at = (row[20] if len(row) > 20 else "") or ""
    _instr = row[4] or ""
    _payload_blocked = dispatch_state in (
        _MGMT_STATE_BLOCKED_PAYLOAD, _MGMT_STATE_BLOCKED_PAYLOAD_REPEAT)
    _dispatchable = bool(_instr.strip()) and not _payload_blocked
    if _dispatchable:
        dispatch_state = dispatch_state_reason = dispatch_state_at = ""
    elif _payload_blocked:
        dispatch_state_reason = dispatch_state_reason or reason_for_state(dispatch_state)
    _dispatch_reason = dispatch_reason(_instr, dispatch_state) or dispatch_state_reason
    return {
        "id": row[0],
        "name": row[1],
        "repo_key": row[2],
        "agent_type": row[3],
        "instruction": row[4],
        "skill_name": row[5],
        "cron": row[6],
        "max_retry": row[7],
        "enabled": bool(row[8]),
        "last_run_at": row[9] or "",
        "next_run_at": row[10] or "",
        "created_at": row[11] or "",
        "updated_at": row[12] or "",
        "created_by": row[13] if len(row) > 13 else 0,
        "engine_runtime_ids": engine_ids,
        "engine_runtime_uids": engine_uids,
        "custom_fields": custom_fields,
        "work_branch": work_branch or "",
        "dispatchable": _dispatchable,
        "dispatch_state": dispatch_state,
        "dispatch_state_reason": _dispatch_reason,
        "dispatch_state_at": dispatch_state_at,
    }

class CreateTaskBody(BaseModel):
    name: str
    repo_key: str
    instruction: str = ""
    skill_name: str = ""
    cron: str = "0 9 * * *"
    max_retry: int = 3
    enabled: bool = True
    engine_runtime_ids: list = []
    engine_runtime_uids: list = []
    custom_fields: list = []
    work_branch: str = ""

    @field_validator("name")
    @classmethod
    def name_not_empty(cls, v):
        if not v or not v.strip():
            raise ValueError("name 不能为空")
        return v.strip()

    @field_validator("instruction")
    @classmethod
    def instruction_not_empty(cls, v):
        if not v or not v.strip():
            raise ValueError("巡检指令不能为空")
        return v.strip()

    @field_validator("max_retry")
    @classmethod
    def max_retry_range(cls, v):
        if v < 0 or v > 10:
            raise ValueError("max_retry 必须在 0-10 之间")
        return v

    @field_validator("cron")
    @classmethod
    def cron_valid(cls, v):
        if not _validate_cron(v):
            raise ValueError(f"无效的 cron 表达式: {v}")
        return v

class UpdateTaskBody(BaseModel):
    name: Optional[str] = None
    repo_key: Optional[str] = None
    instruction: Optional[str] = None
    skill_name: Optional[str] = None
    cron: Optional[str] = None
    max_retry: Optional[int] = None
    engine_runtime_ids: Optional[list] = None
    engine_runtime_uids: Optional[list] = None
    enabled: Optional[bool] = None
    custom_fields: Optional[list] = None
    work_branch: Optional[str] = None

    @field_validator("max_retry")
    @classmethod
    def max_retry_range(cls, v):
        if v is not None and (v < 0 or v > 10):
            raise ValueError("max_retry 必须在 0-10 之间")
        return v

    @field_validator("cron")
    @classmethod
    def cron_valid(cls, v):
        if v is not None and not _validate_cron(v):
            raise ValueError(f"无效的 cron 表达式: {v}")
        return v

@router.get("/tasks")
def list_tasks(
    user: dict = Depends(get_current_user_or_api_key),
    repo_key: str = Query("", description="按仓库筛选"),
    enabled: Optional[int] = Query(None, description="按启用状态筛选 (0/1)"),
):
    if repo_key:
        check_repo_access(user, repo_key)
    sql = ("SELECT id, name, repo_key, agent_type, instruction, skill_name, "
           "cron, max_retry, enabled, last_run_at, next_run_at, created_at, updated_at, created_by, engine_runtime_ids, custom_fields, work_branch, engine_runtime_uids, dispatch_state, dispatch_state_reason, dispatch_state_at "
           "FROM autopilot_tasks")
    conditions = []
    params = []
    if repo_key:
        from src.kernel.repo_key import repo_key_candidates
        _cands = [repo_key] if ":" in repo_key else repo_key_candidates(repo_key)
        conditions.append("(" + " OR ".join(["repo_key=?"] * len(_cands)) + ")")
        params.extend(_cands)
    if enabled is not None:
        conditions.append("enabled=?")
        params.append(enabled)
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY id DESC"
    with db_lock:
        c = db.cursor()
        rows = c.execute(sql, params).fetchall()
    from src.domains.mgmt.user.db import get_managed_repos
    user_repos = {r["repo_key"] for r in get_managed_repos(str(user.get("id") or ""))}
    _cross_platform_ok = not (repo_key and ":" in repo_key)
    _repo_base = set()
    for rk in user_repos:
        base = rk.split(":", 1)[1] if ":" in rk else rk
        _repo_base.add(base)
    tasks = [_row_to_task(r) for r in rows if not r[2] or
             r[2] in user_repos or
             (_cross_platform_ok and
              (r[2].split(":", 1)[1] if ":" in r[2] else r[2]) in _repo_base)]
    try:
        from src.domains.runtime.public import get_detached_engine_hints
        import json as _json_hint
        _all_eids = set()
        for t in tasks:
            for _eid in (t.get("engine_runtime_ids") or []):
                _all_eids.add(int(_eid))
        _all_uids = set()
        for t in tasks:
            for _u in (t.get("engine_runtime_uids") or []):
                _all_uids.add(str(_u or "").strip().lower())
        if _all_uids:
            try:
                from src.domains.runtime import public as runtime_public
                for _rid in runtime_public.runtime_ids_by_engine_uids(_all_uids):
                    _all_eids.add(_rid or 0)
            except Exception as _ue:
                log.warning(f"list_tasks: uid->id hints resolve failed: {_ue}")
        if _all_eids:
            _hints_by_repo = {}
            _degraded_repos = set()
            _repos = {t.get("repo_key") or "" for t in tasks}
            for _rk in _repos:
                _res = get_detached_engine_hints(runtime_ids=list(_all_eids), repo_key=_rk)
                _hints_by_repo[_rk] = {h["runtime_id"]: h for h in (_res.get("hints") or [])}
                if _res.get("degraded"):
                    _degraded_repos.add(_rk)
            for t in tasks:
                _rk_t = t.get("repo_key") or ""
                _hint_map = _hints_by_repo.get(_rk_t, {})
                _hints = [ _hint_map[int(_eid)] for _eid in (t.get("engine_runtime_ids") or [])
                           if int(_eid) in _hint_map ]
                if _hints:
                    t["engine_detached"] = {
                        "engines": [f"{h['runtime_name']}#{h['runtime_id']}" for h in _hints],
                        "detached_at": _hints[0]["detached_at"],
                    }
                if _rk_t in _degraded_repos:
                    t["engine_detached_degraded"] = True
    except Exception as _he:
        log.warning(f"list_tasks: engine_detached hints failed: {_he}")
        for _t in tasks:
            _t["engine_detached_degraded"] = True
    return {"tasks": tasks}

@router.get("/skill-candidates")
def list_skill_candidates(
    user: dict = Depends(get_current_user_or_api_key),
    repo_key: str = Query("", description="当前仓库 repo_key（owner/repo 或 provider:owner/repo）"),
    q: str = Query("", description="搜索词（skill_name/display_name/description）"),
    scope: str = Query("", description="按作用域过滤：repo / official / user；空 = 不过滤"),
):
    _rk = (repo_key or "").strip()
    if not _rk:
        return {"skills": [], "total": 0}
    check_repo_access(user, _rk)
    from src.kernel.repo_key import to_repo_key
    _rk = to_repo_key(_rk)
    skills = _rt_ap.autopilot_skill_candidates(
        str(user.get("id") or ""), _rk, q=q, scope=scope)
    return {"skills": skills, "total": len(skills)}


@router.get("/tasks/{task_id}")
def get_task(task_id: int, user: dict = Depends(get_current_user_or_api_key)):
    _check_task_access(user, task_id)
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT id, name, repo_key, agent_type, instruction, skill_name, "
            "cron, max_retry, enabled, last_run_at, next_run_at, created_at, updated_at, created_by, engine_runtime_ids, custom_fields, work_branch, engine_runtime_uids, dispatch_state, dispatch_state_reason, dispatch_state_at "
            "FROM autopilot_tasks WHERE id=?", (task_id,)
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "task not found"})
    task = _row_to_task(row)
    task["display_name"] = _skill_display_name(task.get("skill_name") or "")
    try:
        from src.domains.runtime.public import get_detached_engine_hints
        _uids = [str(u).strip().lower() for u in (task.get("engine_runtime_uids") or [])]
        if _uids:
            try:
                from src.domains.runtime import public as _rt_ap
                for _rid in _rt_ap.runtime_ids_by_engine_uids(_uids):
                    _rid = _rid or 0
                    task.setdefault("engine_runtime_ids", [])
                    if _rid not in (task.get("engine_runtime_ids") or []):
                        task["engine_runtime_ids"] = list(task.get("engine_runtime_ids") or []) + [_rid]
            except Exception:
                pass
        _eids = [int(x) for x in (task.get("engine_runtime_ids") or [])]
        if _eids:
            _res = get_detached_engine_hints(runtime_ids=_eids, repo_key=task.get("repo_key") or "")
            _hints = _res.get("hints") or []
            if _res.get("degraded"):
                task["engine_detached_degraded"] = True
            if _hints:
                task["engine_detached"] = {
                    "engines": [f"{h['runtime_name']}#{h['runtime_id']}" for h in _hints],
                    "detached_at": _hints[0]["detached_at"],
                }
    except Exception as _he:
        log.warning(f"get_task: engine_detached hints failed: {_he}")
        task["engine_detached_degraded"] = True
    return task

@router.post("/tasks")
@audited
def create_task(body: CreateTaskBody, user: dict = Depends(get_current_user_or_api_key)):
    from src.kernel.repo_key import to_repo_key, from_repo_key
    from src.domains.mgmt.repo_key_resolve import pick_requested_repo_key
    if not body.repo_key.strip():
        _reject_blank_repo_key()
    from src.domains.mgmt.user.db import get_managed_repos
    _user_repos = [r["repo_key"] for r in get_managed_repos(str(user.get("id") or ""))]
    _rk_fixed, _cands = pick_requested_repo_key(body.repo_key, _user_repos)
    if not _rk_fixed and _cands:
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "error_code": "REPO_PLATFORM_AMBIGUOUS",
            "message": "同名仓库在多个平台都有托管，请先选择具体平台再建任务",
            "candidates": _cands,
        })
    body.repo_key = _rk_fixed
    check_repo_access(user, body.repo_key)
    check_repo_write_access(user, body.repo_key, "repo.autopilot.create")
    _reject_dual_engine_fields(body.engine_runtime_uids or [], body.engine_runtime_ids or [])
    _validate_engine_runtime_ids(user, body.repo_key or "", body.engine_runtime_ids or [])
    _validate_engine_runtime_uids(user, body.repo_key or "", body.engine_runtime_uids or [])
    _validate_custom_fields(body.custom_fields)
    _payload_detail = _payload_rejection(
        body.instruction, "create", 0, str(user.get("username") or ""))
    if _payload_detail:
        raise HTTPException(status_code=400, detail=_payload_detail)
    next_run = _compute_next_run(body.cron)
    now_str = datetime.now(timezone.utc).isoformat()
    engine_ids_json = ""
    engine_uids_json = ""
    if body.engine_runtime_uids:
        engine_uids_json = json.dumps(body.engine_runtime_uids)
    elif body.engine_runtime_ids:
        engine_ids_json = json.dumps(body.engine_runtime_ids)
    custom_fields_json = json.dumps(body.custom_fields, ensure_ascii=False) if body.custom_fields else ""
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO autopilot_tasks "
            "(name, repo_key, agent_type, instruction, skill_name, cron, max_retry, enabled, next_run_at, created_at, updated_at, created_by, engine_runtime_ids, custom_fields, work_branch, engine_runtime_uids, dispatch_state, dispatch_state_reason, dispatch_state_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', '')",
            (body.name, body.repo_key, _FIXED_AGENT_TYPE, body.instruction, body.skill_name,
             body.cron, body.max_retry, 1 if body.enabled else 0, next_run, now_str, now_str, user.get("id", 0) or 0,
             engine_ids_json, custom_fields_json, body.work_branch or "", engine_uids_json)
        )
        db.commit()
        task_id = c.lastrowid
    log.info(f"Autopilot: task created id={task_id} name='{body.name}' by user={user.get('username', '')}")
    return {"id": task_id, "message": "task created", "next_run_at": next_run}

@router.put("/tasks/{task_id}")
@audited
def update_task(task_id: int, body: UpdateTaskBody, user: dict = Depends(get_current_user_or_api_key)):
    if body.repo_key is not None and not body.repo_key.strip():
        _reject_blank_repo_key()
    task = _check_task_access(user, task_id, "repo.autopilot.update")
    if body.repo_key:
        check_repo_access(user, body.repo_key)
        check_repo_write_access(user, body.repo_key, "repo.autopilot.update")
    _reject_dual_engine_fields(body.engine_runtime_uids or [], body.engine_runtime_ids or [])
    if body.engine_runtime_ids is not None:
        _validate_engine_runtime_ids(user, body.repo_key or task.get("repo_key") or "", body.engine_runtime_ids)
    if body.engine_runtime_uids is not None:
        _validate_engine_runtime_uids(user, body.repo_key or task.get("repo_key") or "", body.engine_runtime_uids)
        if body.engine_runtime_uids:
            body.engine_runtime_ids = []
        elif body.engine_runtime_ids is None:
            body.engine_runtime_ids = []
    fields = []
    params = []
    if body.custom_fields is not None:
        _validate_custom_fields(body.custom_fields)
        from src.kernel.scene_custom_env import preserve_custom_field_values
        body.custom_fields = preserve_custom_field_values(
            body.custom_fields, _load_old_custom_fields(task_id))
    updates = body.model_dump(exclude_none=True)
    if (updates.get("instruction") or "").strip():
        _payload_detail = _payload_rejection(
            updates["instruction"], "update", task_id,
            str(user.get("username") or ""))
        if _payload_detail:
            raise HTTPException(status_code=400, detail=_payload_detail)
    for key, val in updates.items():
        if key == "enabled":
            fields.append("enabled=?")
            params.append(1 if val else 0)
        elif key == "cron":
            fields.append("cron=?")
            params.append(val)
            next_run = _compute_next_run(val)
            fields.append("next_run_at=?")
            params.append(next_run)
        elif key == "engine_runtime_ids":
            fields.append("engine_runtime_ids=?")
            params.append(json.dumps(val) if val else "")
        elif key == "engine_runtime_uids":
            fields.append("engine_runtime_uids=?")
            params.append(json.dumps(val) if val else "")
        elif key == "custom_fields":
            fields.append("custom_fields=?")
            params.append(json.dumps(val, ensure_ascii=False) if val else "")
        else:
            fields.append(f"{key}=?")
            params.append(val)
    if "instruction" in updates:
        _instr = updates.get("instruction") or ""
        if _instr.strip():
            _dstate, _dreason, _dat = AUTOPILOT_STATE_OK, "", ""
            log.info(f"Autopilot: task {task_id} instruction filled, dispatch state cleared")
        else:
            _dstate = AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION
            _dreason = dispatch_reason(_instr, _dstate)
            _dat = datetime.now(timezone.utc).isoformat()
            log.warning(f"Autopilot: task {task_id} saved with empty instruction, "
                        f"marked as not dispatchable")
        fields.extend(["dispatch_state=?", "dispatch_state_reason=?", "dispatch_state_at=?"])
        params.extend([_dstate, _dreason, _dat])
    if not fields:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "no fields to update"})
    fields.append("updated_at=?")
    params.append(datetime.now(timezone.utc).isoformat())
    params.append(task_id)
    with db_lock:
        c = db.cursor()
        c.execute(f"UPDATE autopilot_tasks SET {', '.join(fields)} WHERE id=?", params)
        db.commit()
    log.info(f"Autopilot: task {task_id} updated by user={user.get('username', '')}")
    return {"message": "task updated"}

@router.delete("/tasks/{task_id}")
@audited
def delete_task(task_id: int, user: dict = Depends(get_current_user_or_api_key)):
    _check_task_access(user, task_id, "repo.autopilot.delete")
    from src.kernel.domain_read import runtime_lib as _rt_lib_dt
    from src.kernel import cross_write as _xw_dt
    _dt_done = False
    _rt_dt = _rt_lib_dt(foreign_only=True)
    if _rt_dt is not None:
        _rt_dt_ok = _rt_dt
        _dt_done = _xw_dt.submit_if_lib(
            _rt_dt_ok, "runtime", "autopilot_executions_delete",
            f"autopilot-exec-del:{task_id}", {"task_id": int(task_id)},
            lambda: _rt_dt_ok.delete_autopilot_executions(int(task_id)), log)
    if not _dt_done:
        _rt_ap.delete_autopilot_executions_by_task_any(int(task_id))
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM autopilot_tasks WHERE id=?", (task_id,))
        db.commit()
    log.info(f"Autopilot: task {task_id} deleted by user={user.get('username', '')}")
    return {"message": "task deleted"}

@router.post("/tasks/{task_id}/trigger")
@audited
async def trigger_task(task_id: int, user: dict = Depends(get_current_user_or_api_key)):
    _check_task_access(user, task_id, "repo.autopilot.trigger")
    from src.domains.runtime.public import trigger_task_now
    result = await trigger_task_now(task_id)
    if not result["ok"]:
        raise HTTPException(status_code=409, detail={"code": 409, "message": result["message"]})
    log.info(f"Autopilot: task {task_id} manually triggered by user={user.get('username', '')}")
    return {"message": result["message"]}

@router.get("/executions")
def list_executions(
    user: dict = Depends(get_current_user_or_api_key),
    task_id: Optional[int] = Query(None, description="按任务 ID 筛选"),
    status: Optional[str] = Query(None, description="按状态筛选"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """查询执行日志（可按 task_id / status 筛选，分页）。

    Issue #258: 响应增加 agent_task_ids 字段（老流水线任务，通过 issue_number + repo_key 关联）。
    Issue #261: 响应增加 agent_task_id 字段（单 agent 定时任务，日志查看入口）。
    Issue #1546: 关联按 agent_task_id 直连优先，历史空值按 event_type + started_at 兜底，
    不再裸用 event_seq 反查。
    """
    # 如果指定了 task_id，校验归属。执行页按 task 过滤是只读列表：任务行缺失时
    # 仍按过滤器返回（200，通常为空集），但 409 空 repo_key 门禁与 403 越权继续抛出。
    if task_id is not None:
        try:
            _check_task_access(user, task_id)
        except HTTPException as _te:
            if _te.status_code != 404:
                raise
            log.info(f"Autopilot: executions filter task={task_id} missing row "
                     f"({_te.status_code}), return filtered result")
    # A9: repo 可见性过滤——未指定 task_id 时，仅返回用户托管仓库下的执行记录，
    # 防止跨仓越权读取。指定 task_id 时已由 _check_task_access 校验归属。
    _visible_task_ids: set[int] | None = None
    if task_id is None:
        from src.domains.mgmt.user.db import get_managed_repos
        _user_repos = {r["repo_key"] for r in get_managed_repos(str(user.get("id") or ""))}
        with db_lock:
            c = db.cursor()
            if _user_repos:
                _ph = ",".join("?" * len(_user_repos))
                _tid_rows = c.execute(
                    f"SELECT id FROM autopilot_tasks WHERE repo_key IN ({_ph})",
                    list(_user_repos),
                ).fetchall()
                _visible_task_ids = {int(r[0]) for r in _tid_rows}
            else:
                _visible_task_ids = set()
    # v3.0: autopilot_executions 不再有 issue_number 列（旧字段物理保留则兼容读取）
    # C2 口径：autopilot_executions 归运行域 —— 分页读整段走归属域原语（两条拓扑同一语句），
    # 连「迁移兼容列探测」也由归属域在本域连接上完成（原实现是在 mgmt 连接上探测运行域表，
    # 三库拓扑下恒探测为空）。repo_key_map 始终来自本域 autopilot_tasks。
    _page = _rt_ap.list_autopilot_executions(
        task_id, status or "", limit, offset, task_ids=_visible_task_ids)
    _cols = ("id", "task_id", "status", "retry_count", "result", "error", "started_at",
             "completed_at", "created_at", "agent_type", "findings_json",
             "issue_number", "agent_task_id")
    rows = [tuple(x[k] for k in _cols) for x in _page["executions"]]
    total = int(_page["total"])
    task_ids = set(r[1] for r in rows)
    repo_key_map = {}
    if task_ids:
        with db_lock:
            c = db.cursor()
            ph = ",".join("?" * len(task_ids))
            tk_rows = c.execute(
                f"SELECT id, repo_key FROM autopilot_tasks WHERE id IN ({ph})",
                list(task_ids)
            ).fetchall()
            repo_key_map = {t[0]: t[1] or "" for t in tk_rows}
    from src.domains.runtime.issues_center import _find_agent_task_ids
    executions = []
    for r in rows:
        exec_id = r[0]
        tid = r[1]
        issue_number = r[11] or ""
        agent_task_id = r[12] or ""
        if not agent_task_id:
            try:
                with db_lock:
                    at_row = _rt_ap.exec_agent_task(exec_id, "", r[6], r[8])
                    if at_row:
                        agent_task_id = at_row.get("id") or ""
            except Exception as e:
                log.warning(f"Autopilot: resolve agent_task_id failed for exec {exec_id}: {e}")
        agent_task_ids: list[str] = []
        if issue_number:
            rk = repo_key_map.get(tid, "")
            if rk:
                try:
                    from src.domains.runtime.public import _native_issue_number
                    agent_task_ids = _find_agent_task_ids(rk, _native_issue_number(issue_number))
                except Exception:
                    agent_task_ids = []
        executions.append({
            "id": exec_id,
            "task_id": tid,
            "status": r[2],
            "retry_count": r[3],
            "result": r[4] or "",
            "error": r[5] or "",
            "started_at": r[6] or "",
            "completed_at": r[7] or "",
            "created_at": r[8] or "",
            "agent_type": r[9] or "",
            "has_findings": bool(r[10]),
            "issue_number": issue_number,
            "agent_task_id": agent_task_id,
            "agent_task_ids": agent_task_ids,
        })
    return {"executions": executions, "total": total, "limit": limit, "offset": offset}

@router.get("/executions/{exec_id}/findings")
def get_findings(exec_id: int, user: dict = Depends(get_current_user_or_api_key)):
    _check_exec_access(user, exec_id)
    row = _rt_ap.autopilot_execution_findings_result_any(exec_id)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "execution not found"})
    findings_json = row[0] or ""
    if findings_json:
        try:
            data = json.loads(findings_json)
            return {"result": data.get("result", ""), "summary": data.get("summary", ""),
                    "findings": data.get("findings", []),
                    "parse_error": data.get("parse_error", "")}
        except json.JSONDecodeError:
            return {"result": "", "summary": "", "findings": [], "parse_error": "invalid json in findings_json"}
    return {"result": "", "summary": "", "findings": [], "parse_error": "no findings"}

class DispatchBody(BaseModel):
    finding_id: str
    title: Optional[str] = None
    description: Optional[str] = None
    scene_id: Optional[str] = None
    dedup_confirmed: bool = False
    dedup_confirmed_by: str = ""

try:
    from src.domains.runtime.public import (
        dedup_level_suspected,
        dedup_auto_merge_allowed,
        normalize_dedup_level,
        sanitize_dedup_note,
        sanitize_dedup_confirmed_by,
    )
except Exception:
    def dedup_level_suspected():
        return "suspected_duplicate"

    def normalize_dedup_level(raw):
        level = str(raw or "").strip().lower()
        if not level:
            return ""
        return level if level in ("exact_duplicate", "suspected_duplicate", "not_duplicate") \
            else "suspected_duplicate"

    def dedup_auto_merge_allowed(dedup_level, dedup_confirmed=False):
        level = normalize_dedup_level(dedup_level)
        return level in ("", "not_duplicate", "exact_duplicate") or bool(dedup_confirmed)

    def sanitize_dedup_note(raw):
        return " ".join(str(raw or "").split())[:200]

    def sanitize_dedup_confirmed_by(raw):
        return " ".join(str(raw or "").split())[:64]

def _dedup_dispatch_guard(finding: dict, dedup_confirmed: bool = False) -> None:
    if not dedup_auto_merge_allowed(finding.get("dedup_level"), dedup_confirmed
                                    or bool(finding.get("dedup_confirmed"))):
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "message": "疑似重复（suspected_duplicate）：根因比对不一致，"
                       "需跟踪单 owner agent 确认后方可派发并入；确认后携带 dedup_confirmed=true 重试",
            "dedup_level": dedup_level_suspected(),
            "dedup_note": sanitize_dedup_note(finding.get("dedup_note")),
        })

def _append_dedup_note(description: str, finding: dict) -> str:
    level = normalize_dedup_level(finding.get("dedup_level"))
    if not level:
        return description
    note = sanitize_dedup_note(finding.get("dedup_note"))
    lines = [description.rstrip(), "", f"[dedup] level={level}"]
    if note:
        lines.append(f"[dedup] 差异说明: {note}")
    if level == dedup_level_suspected():
        lines.append("[dedup] 疑似重复：待跟踪单 owner agent 确认后方可并入")
    return "\n".join(lines)

def _save_findings_json(exec_id: int, findings_data: dict) -> None:
    _fj = json.dumps(findings_data, ensure_ascii=False)
    from src.kernel.domain_read import runtime_lib as _rt_lib_fj
    from src.kernel import cross_write as _xw_fj
    _fj_done = False
    _rt_fj = _rt_lib_fj(foreign_only=True)
    if _rt_fj is not None:
        _rt_fj_ok = _rt_fj
        _fj_done = _xw_fj.submit_if_lib(
            _rt_fj_ok, "runtime", "autopilot_findings_set",
            f"autopilot-findings:{exec_id}", {"exec_id": int(exec_id), "findings_json": _fj},
            lambda: _rt_fj_ok.set_autopilot_findings(int(exec_id), _fj), log)
    if _fj_done:
        return
    _rt_ap.set_autopilot_findings_any(int(exec_id), _fj)

async def _dispatch_finding_core(exec_id: int, finding_id: str,
                                 title: str = "", description: str = "",
                                 scene_id: str = "", user: dict = None,
                                 dedup_confirmed: bool = False,
                                 dedup_confirmed_by: str = ""):
    _ex = _rt_ap.read_one_any("autopilot_execution_findings", (exec_id,))
    if not _ex or not _ex[1]:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "无 findings 可派发"})
    with db_lock:
        c = db.cursor()
        _t = c.execute("SELECT repo_key FROM autopilot_tasks WHERE id=?",
                       (int(_ex[0]),)).fetchone()
    row = ((_t[0] if _t else ""), _ex[1])
    repo_key = row[0]
    try:
        findings_data = json.loads(row[1])
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "findings_json 格式错误"})

    finding = None
    for f in findings_data.get("findings", []):
        if f.get("id") == finding_id:
            finding = f
            break
    if not finding:
        raise HTTPException(status_code=404, detail={"code": 404,
                                                     "message": f"finding {finding_id} not found"})

    if finding.get("dispatched_issue_number"):
        raise HTTPException(status_code=409, detail={"code": 409,
                                                     "message": f"已派发过 (Issue #{finding['dispatched_issue_number']})",
                                                     "issue_number": finding["dispatched_issue_number"]})

    _dedup_dispatch_guard(finding, dedup_confirmed)

    if dedup_confirmed and not finding.get("dedup_confirmed"):
        finding["dedup_confirmed"] = True
        _confirmed_by = sanitize_dedup_confirmed_by(dedup_confirmed_by)
        if _confirmed_by:
            finding["dedup_confirmed_by"] = _confirmed_by
        _save_findings_json(exec_id, findings_data)

    from src.kernel.repo_key import split_owner_repo
    owner, rname = split_owner_repo(repo_key)

    repo_token = ""
    try:
        from src.domains.mgmt.user.db import get_repo_token_with_refresh
        repo_token = get_repo_token_with_refresh(repo_key) or ""
    except Exception:
        pass

    from src.domains.runtime.issues_center import TaskCreateBody, create_task_via_issue
    log.info(f"[dispatch-debug] exec={exec_id} fid={finding_id} scene_id={scene_id!r} title={title!r}")
    issue_body = TaskCreateBody(
        repo_key=repo_key,
        title=title or finding["title"],
        description=_append_dedup_note(description or finding.get("description", ""), finding),
        scene_id=scene_id or "",
    )
    internal_user = {"id": (user or {}).get("id", 0),
                     "username": (user or {}).get("username", owner),
                     "token": repo_token, "auth_type": "internal"}
    result = await create_task_via_issue(issue_body, user=internal_user)
    issue_number = str(result.get("issue_number", ""))
    if issue_number and issue_number != "0":
        finding["dispatched_issue_number"] = issue_number
        _save_findings_json(exec_id, findings_data)
        log.info(f"Autopilot: finding {finding_id} dispatched as Issue #{issue_number} (exec={exec_id})")
        return {"ok": True, "issue_number": issue_number, "message": f"已创建 Issue #{issue_number}"}
    return {"ok": False, "message": f"创建 Issue 失败: {result}"}

@router.post("/executions/{exec_id}/dispatch")
@audited
async def dispatch_finding(exec_id: int, body: DispatchBody, user: dict = Depends(get_current_user_or_api_key)):
    exec_info = _check_exec_access(user, exec_id, "repo.issue.create")
    log.info(f"[dispatch-debug] body.scene_id={body.scene_id!r} body.title={body.title!r}")

    return await _dispatch_finding_core(exec_id, body.finding_id,
                                        body.title or "", body.description or "",
                                        body.scene_id or "", user=user,
                                        dedup_confirmed=bool(body.dedup_confirmed),
                                        dedup_confirmed_by=str((user or {}).get("username")
                                                               or body.dedup_confirmed_by or ""))

def _check_subscription_table() -> bool:
    try:
        with db_lock:
            c = db.cursor()
            cols = [r[1] for r in c.execute("PRAGMA table_info(autopilot_subscriptions)").fetchall()]
        return "task_id" in cols
    except Exception as e:
        log.warning(f"Autopilot subscription table check failed: {e}")
        return False

@router.post("/tasks/{task_id}/subscribe")
@audited
def subscribe_task(task_id: int, user: dict = Depends(get_current_user_or_api_key)):
    if not _check_subscription_table():
        raise HTTPException(status_code=500, detail={"code": 500, "message": "订阅表未初始化，请联系管理员"})
    _check_task_access(user, task_id)
    try:
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO autopilot_subscriptions (task_id, user_id) VALUES (?, ?)",
                      (task_id, user["id"]))
            db.commit()
    except Exception:
        db.rollback()
        log.info(f"Autopilot subscribe: task={task_id} user={user['id']} already subscribed or conflict")
    return {"ok": True, "subscribed": True}

@router.delete("/tasks/{task_id}/subscribe")
@audited
def unsubscribe_task(task_id: int, user: dict = Depends(get_current_user_or_api_key)):
    if not _check_subscription_table():
        raise HTTPException(status_code=500, detail={"code": 500, "message": "订阅表未初始化，请联系管理员"})
    _check_task_access(user, task_id)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM autopilot_subscriptions WHERE task_id=? AND user_id=?",
                  (task_id, user["id"]))
        db.commit()
    return {"ok": True, "subscribed": False}

@router.get("/tasks/{task_id}/subscription")
def get_subscription(task_id: int, user: dict = Depends(get_current_user_or_api_key)):
    if not _check_subscription_table():
        raise HTTPException(status_code=500, detail={"code": 500, "message": "订阅表未初始化，请联系管理员"})
    _check_task_access(user, task_id)
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT 1 FROM autopilot_subscriptions WHERE task_id=? AND user_id=?",
                        (task_id, user["id"])).fetchone()
    return {"subscribed": bool(row)}

class PolishBody(BaseModel):
    name: str = ""
    instruction: str = ""

@router.post("/polish")
@audited
async def polish_instruction(body: PolishBody, user: dict = Depends(get_current_user_or_api_key)):
    if not body.instruction or not body.instruction.strip():
        raise HTTPException(status_code=400, detail={"code": 400, "message": "巡检指令不能为空"})

    import asyncio
    import time

    from src.kernel.llm import DEFAULT_MODEL, LLMConfigError, LLMRequestError, chat_completion

    polish_prompt = f"""请优化以下自动化任务指令，使其更清晰、更结构化。

要求：
1. 理清执行步骤，用编号列表排列
2. 明确期望的输出或完成标准
3. 不要扩展用户意图之外的内容
4. 输出纯文本，不要 markdown 标题语法（不要用 #）

任务名称：{body.name}
初步指令：
{body.instruction}

请直接输出优化后的指令内容，不要加任何解释说明。"""

    def _call_llm():
        _t0 = time.time()
        try:
            content = chat_completion(polish_prompt, max_tokens=1000, temperature=0.3,
                                      timeout=30, force_model=DEFAULT_MODEL)
        except LLMConfigError as e:
            raise HTTPException(status_code=503, detail={"code": 503, "message": str(e)})
        except LLMRequestError as e:
            raise HTTPException(status_code=500, detail={"code": 500, "message": INTERNAL_ERROR_MESSAGE}) from e
        _t1 = time.time()
        log.info(f"Autopilot polish LLM: request={(_t1 - _t0) * 1000:.0f}ms chars={len(content)}")
        return content

    try:
        polished = await asyncio.to_thread(_call_llm)
        if not polished:
            raise HTTPException(status_code=500, detail={"code": 500, "message": "润色结果为空"})
        return {"instruction": polished}
    except HTTPException:
        raise
    except Exception as e:
        log.warning(f"Autopilot polish: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": INTERNAL_ERROR_MESSAGE}) from e


def _skill_display_name(skill_name: str) -> str:
    if not skill_name:
        return ""
    try:
        return _rt_ap.skill_display_name_official_any(skill_name)
    except Exception as e:
        log.debug(f"Autopilot: skill display_name lookup failed for {skill_name}: {e}")
        return ""
