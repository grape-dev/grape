from src.kernel.audit.decorators import audited
from fastapi import APIRouter, Depends, Query, UploadFile, File, HTTPException
from pydantic import BaseModel
from datetime import datetime, timezone
import os, uuid
from src.api.deps import (
    get_current_user_or_api_key,
    require_no_session_token,
    require_admin,
)
from src.kernel.config import log
from src.kernel.session_manager import db, db_lock
from src.domains.runtime import public as _rt_public
from src.api.auth_caps import is_worker_session
from src.domains.mgmt.public import FEEDBACK_APP_IDS, FEEDBACK_VOICE_ORIGINS
from src.api.feedback_status import (
    FEEDBACK_STATUS_RESOLVED,
    feedback_needs_verification,
    issue_is_terminal,
    load_issue_state,
    internal_issue_state_by_number,
)

FEEDBACK_MAX_PER_AGENT_TASK = 2

router = APIRouter(prefix='/api', tags=['feedback'])


class FeedbackBody(BaseModel):
    category: str
    title: str
    description: str
    page_url: str = ''
    repo_key: str = ''
    attachment_url: str = ''
    attachment_name: str = ''
    event_seq: int = 0
    feedback_kind: str = ''
    client_channel: str = ''
    plugin_version: str = ''
    client_os: str = ''
    client_version: str = ''
    app_id: str = ''
    origin: str = ''
    kind: str = ''


FEEDBACK_VOICE_KINDS = {
    "complaint": "other",
    "wish": "suggestion",
    "error_report": "bug",
}

CLIENT_CHANNELS = frozenset({"dsh", "aishell"})
CLIENT_OS_VALUES = frozenset({"windows", "macos", "linux"})
CLIENT_OS_ALIASES = {"win32": "windows", "darwin": "macos", "linux": "linux"}
PLUGIN_VERSION_MAX_LEN = 64
UNKNOWN_BUCKET = "unknown"
FEEDBACK_PAGE_SIZE_DEFAULT = 20
# Issue #4588: Top-N 桶数上限（与分页默认值解耦）
STATS_VERSION_TOP_N = 20
STATS_OTHER_BUCKET = "other"


def _norm_client_channel(raw: str) -> str:
    v = str(raw or "").strip().lower()
    if not v:
        return ""
    if v in CLIENT_CHANNELS:
        return v
    log.warning(f"feedback: 非法 client_channel={raw!r} 已置空")
    return ""


def _norm_client_os(raw: str) -> str:
    v = str(raw or "").strip().lower()
    if not v:
        return ""
    v = CLIENT_OS_ALIASES.get(v, v)
    if v in CLIENT_OS_VALUES:
        return v
    log.warning(f"feedback: 非法 client_os={raw!r} 已置空")
    return ""


def _norm_plugin_version(plugin_version: str, client_version: str) -> str:
    v = str(plugin_version or "").strip() or str(client_version or "").strip()
    if v.lower() in (UNKNOWN_BUCKET, STATS_OTHER_BUCKET):
        return ""
    v = v.replace("\r", " ").replace("\n", " ")
    return v[:PLUGIN_VERSION_MAX_LEN]


def _filter_channel(raw: str) -> str:
    v = str(raw or "").strip().lower()
    return "" if v == UNKNOWN_BUCKET else v


def _filter_os(raw: str) -> str:
    v = str(raw or "").strip().lower()
    if not v or v == UNKNOWN_BUCKET:
        return ""
    return CLIENT_OS_ALIASES.get(v, v)


def _filter_version(raw: str) -> str:
    v = str(raw or "").strip()
    return "" if v.lower() == UNKNOWN_BUCKET else v


_CLIENT_CTX_READY = None
_CLIENT_CTX_COLUMNS = ("client_channel", "plugin_version", "client_os")


def _client_ctx_columns_ready() -> bool:
    global _CLIENT_CTX_READY
    if _CLIENT_CTX_READY is not None:
        return _CLIENT_CTX_READY

    ready = False
    try:
        from src.kernel.ddl_safety import table_columns
        from src.kernel.session_manager import db as _db, db_lock

        with db_lock:
            cols = set(table_columns(_db.cursor(), "user_feedback"))
        ready = set(_CLIENT_CTX_COLUMNS) <= cols
        if not ready:
            try:
                from src.domains.mgmt.migrations.feedback_client_context_columns import (
                    add_feedback_client_context_columns,
                )
                add_feedback_client_context_columns()
                with db_lock:
                    cols = set(table_columns(_db.cursor(), "user_feedback"))
                ready = set(_CLIENT_CTX_COLUMNS) <= cols
            except Exception as _he:
                log.warning(f"feedback: 客户端上下文三列补列失败，降级老字段读写: {_he}")
    except Exception as _e:
        log.warning(f"feedback: 探测客户端上下文三列失败，降级老字段读写: {_e}")

    _CLIENT_CTX_READY = ready
    if not ready:
        log.warning(
            "feedback: user_feedback 缺客户端上下文三列（迁移 202611270007 未生效？）；"
            "本进程降级为不含三列的老 SQL，渠道/版本/系统暂为空。修复迁移后重启即恢复。")
    return ready


_VOICE_COLUMNS_READY = None
_VOICE_COLUMNS = ("app_id", "origin")
_KIND_COLUMN_READY = None


def _feedback_voice_columns_ready() -> bool:
    global _VOICE_COLUMNS_READY
    if _VOICE_COLUMNS_READY is not None:
        return _VOICE_COLUMNS_READY
    ready = False
    try:
        from src.kernel.ddl_safety import table_columns
        from src.kernel.session_manager import db as _db, db_lock

        with db_lock:
            cols = set(table_columns(_db.cursor(), "user_feedback"))
        ready = set(_VOICE_COLUMNS) <= cols
        if not ready:
            try:
                from src.domains.mgmt.migrations.feedback_voice_columns import (
                    add_feedback_voice_columns,
                )
                add_feedback_voice_columns()
                with db_lock:
                    cols = set(table_columns(_db.cursor(), "user_feedback"))
                ready = set(_VOICE_COLUMNS) <= cols
            except Exception as _he:
                log.warning(f"feedback: 声音来源两列补列失败，降级老字段读写: {_he}")
    except Exception as _e:
        log.warning(f"feedback: 探测声音来源两列失败，降级老字段读写: {_e}")
    _VOICE_COLUMNS_READY = True if ready else None
    if not ready:
        log.warning("feedback: user_feedback 缺声音来源两列（迁移 202612280001 未生效？）")
    return ready


def _feedback_kind_column_ready() -> bool:
    global _KIND_COLUMN_READY
    if _KIND_COLUMN_READY is not None:
        return _KIND_COLUMN_READY
    ready = False
    try:
        from src.kernel.ddl_safety import table_columns
        from src.kernel.session_manager import db as _db, db_lock

        with db_lock:
            cols = set(table_columns(_db.cursor(), "user_feedback"))
        ready = "kind" in cols
        if not ready:
            try:
                from src.domains.mgmt.migrations.feedback_origin_kind_column import (
                    add_feedback_kind_column,
                )
                add_feedback_kind_column()
                with db_lock:
                    cols = set(table_columns(_db.cursor(), "user_feedback"))
                ready = "kind" in cols
            except Exception as _he:
                log.warning(f"feedback: 原始 kind 列补列失败，降级为空字段: {_he}")
    except Exception as _e:
        log.warning(f"feedback: 探测原始 kind 列失败，降级为空字段: {_e}")
    _KIND_COLUMN_READY = True if ready else None
    if not ready:
        log.warning("feedback: user_feedback 缺原始 kind 列（迁移 202612300005 未生效？）")
    return ready


def _feedback_issue_url(repo_key, issue_number) -> str:
    if not (repo_key and issue_number):
        return ''
    from src.domains.mgmt.public import repo_issue_url

    return repo_issue_url(repo_key, issue_number) or ''


def _backfill_issue_urls(items: list) -> list:
    from src.domains.mgmt.public import feedback_routes_to_official
    for it in items:
        if it.get("issue_url"):
            continue
        if feedback_routes_to_official(
                it.get("source"), it.get("skill_scope"), it.get("feedback_kind"),
                it.get("origin")):
            continue
        it["issue_url"] = _feedback_issue_url(
            it.get("repo_key"), it.get("issue_number"))
    return items


def _annotate_issue_states(items: list) -> list:
    ids = [it.get("issue_id") for it in items if it.get("issue_id")]
    state_map = {}
    if ids:
        try:
            for r in _rt_public.issue_stage_status_rows(ids):
                state_map[str(r[0])] = (r[1] or "", r[2] or "", True)
        except Exception as e:
            log.warning(f"feedback issue state lookup failed: {e}")
    node_map = {}
    node_keys = [_node_key(it) for it in items]
    wanted = [(repo_key, num) for repo_key, num in node_keys if repo_key and num]
    if wanted:
        try:
            node_map = _rt_public.issue_latest_agent_nodes_batch(wanted)
        except Exception as e:
            log.warning(f"feedback issue node lookup failed: {e}")
    for it in items:
        iid = it.get("issue_id")
        stage, status, known = ("", "", False)
        if iid and str(iid) in state_map:
            stage, status, known = state_map[str(iid)]
        elif it.get("issue_url") and it.get("status") == FEEDBACK_STATUS_RESOLVED:
            try:
                stage, status, known = load_issue_state(
                    None, it.get("repo_key", ""), it.get("issue_number", ""),
                    it.get("issue_url", ""))
            except Exception as e:
                log.debug(f"feedback external issue state lookup failed: {e}")
        it["issue_stage"] = stage
        it["issue_node"] = node_map.get(_node_key(it), "")
        it["issue_status"] = status
        it["issue_terminal"] = issue_is_terminal(stage, status) if known else None
        it["needs_verification"] = (
            feedback_needs_verification(it.get("status", ""), stage, status)
            if known else False)
    return items


def _node_key(it: dict) -> tuple:
    repo_key = str(it.get("repo_key") or "").strip()
    num = str(it.get("issue_number") or "").strip().lstrip("#")
    return (repo_key, num)


def _check_context_access(user: dict, repo_key: str) -> None:
    if is_worker_session(user):
        return
    from src.api.deps import check_repo_access
    check_repo_access({**user, "auth_type": "jwt"}, repo_key)


def _ensure_voice_repo_access(user: dict, repo_key: str, token_repo_key: str = "") -> None:
    if is_worker_session(user):
        from src.kernel.repo_key import same_repo_key
        if not token_repo_key or not same_repo_key(token_repo_key, repo_key):
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "repo_forbidden",
                "message": "voice 反馈 repo_key 必须与会话 token 绑定仓库一致"})
        return
    from src.api.deps import check_repo_access
    check_repo_access(user, repo_key)


def _voice_filter_clause(has_voice: bool, app_id: str, origin: str,
                         conditions: list, params: list) -> tuple[str, str]:
    f_app = str(app_id or "").strip().lower()
    f_origin = str(origin or "").strip().lower()
    if f_app:
        conditions.append("COALESCE(app_id,'')=?" if has_voice else "1=0")
        if has_voice:
            params.append(f_app)
    if f_origin:
        conditions.append("COALESCE(origin,'')=?" if has_voice else "1=0")
        if has_voice:
            params.append(f_origin)
    return f_app, f_origin


def _resolve_skill(skill_name: str):
    if not skill_name:
        return None, '', ''
    try:
        r = _rt_public.read_one_any("skill_resolve_preferred", (skill_name,))
        if r:
            return r[0], r[1] or '', r[2] or ''
        return None, skill_name, ''
    except Exception as exc:
        log.debug(f"feedback skill resolve failed: {exc}")
        return None, skill_name, ''


def _collect_feedback_context(event_seq: int, user: dict):
    import re as _re
    try:
        row = _rt_public.read_one_any("event_feedback_row", (event_seq,))
        if not row:
            return None
        repo_key = row[1] or ''
        try:
            _check_context_access(user, repo_key)
        except Exception:
            return None
        raw_issue = str(row[2] or '')
        issue_number = ''
        m = _re.search(r"(\d+)", raw_issue)
        if m:
            issue_number = m.group(1)
        issue_id_int = None
        try:
            ir = _rt_public.read_one_any("issue_id_by_repo_number", (repo_key, issue_number))
            if ir:
                issue_id_int = ir[0]
        except Exception as exc:
            log.debug(f"feedback issue id lookup failed: {exc}")
        task = None
        engine = None
        task_result_text = ''
        skill_id = None
        skill_name = ''
        skill_scope = ''
        try:
            tr = _rt_public.read_one_any("task_latest_by_event", (event_seq,))
            if tr:
                task = {
                    "task_id": tr[0], "task_status": tr[1] or '', "runtime_id": tr[2] or 0,
                    "exit_code": tr[3], "started_at": tr[4] or '', "completed_at": tr[5] or '',
                }
                task_result_text = str(tr[6] or '')
                skill_id, skill_name, skill_scope = _resolve_skill(tr[7] or '')
        except Exception:
            task = None
        runtime_id = (task or {}).get("runtime_id") or 0
        if not runtime_id:
            try:
                sr = _rt_public.read_one_any(
                    "devops_session_runtime_id_by_repo_agent", (repo_key, row[3] or ''))
                if sr:
                    runtime_id = sr[0]
            except Exception as exc:
                log.debug(f"feedback engine session lookup failed: {exc}")
        if runtime_id:
            try:
                ar = _rt_public.read_one_any("runtime_engine_attribution", (runtime_id,))
                if ar:
                    from src.domains.runtime.public import instance_name
                    engine = {
                        "runtime": row[5] or ar[4] or '',
                        "engine_instance": instance_name(ar[0] or "engine", ar[2] or "", ar[1] or 0),
                        "engine_device": ar[2] or '',
                        "engine_ip": ar[3] or '',
                        "runtime_id": runtime_id,
                    }
            except Exception:
                engine = None
        if engine and runtime_id:
            try:
                from src.domains.runtime.public import get_health_score
                hd = get_health_score(runtime_id)
                engine["health_score"] = hd.get("health_score")
            except Exception:
                pass
        summary_src = task_result_text
        if not summary_src:
            summary_src = str(row[6] or '')
        fail_summary = (summary_src or '')[:500]
        return {
            "event_seq": event_seq,
            "repo_key": repo_key,
            "issue_id": issue_id_int,
            "issue_number": issue_number,
            "agent_type": row[3] or '',
            "event_status": row[4] or '',
            "task": task,
            "engine": engine,
            "skill": {"skill_id": skill_id, "skill_name": skill_name, "skill_scope": skill_scope},
            "fail_summary": fail_summary,
        }
    except Exception as e:
        log.warning(f"feedback context collect failed: {e}")
        return None


def _resolve_token_task_context(user: dict) -> dict:
    repo_key = user.get("repo_key") or ''
    task_id = user.get("session_key") or ''
    agent_type = user.get("agent_type") or ''
    skill_name = ''
    event_seq = None
    runtime_id = 0
    if task_id:
        try:
            r = _rt_public.read_one_any("task_brief_row", (task_id,))
            if r:
                event_seq = r[0]
                agent_type = agent_type or (r[1] or '')
                skill_name = r[2] or ''
                runtime_id = r[3] or 0
                repo_key = repo_key or (r[4] or '')
        except Exception as exc:
            log.debug(f"feedback token task context failed: {exc}")
    skill_id, skill_name, skill_scope = _resolve_skill(skill_name)
    return {
        "repo_key": repo_key,
        "task_id": task_id,
        "agent_type": agent_type,
        "skill_id": skill_id,
        "skill_name": skill_name,
        "skill_scope": skill_scope,
        "event_seq": event_seq,
        "runtime_id": runtime_id,
    }


def _agent_task_feedback_count(task_id: str) -> int:
    try:
        origins = tuple(FEEDBACK_VOICE_ORIGINS)
        voice_clause = ""
        params: list = [task_id]
        if _feedback_voice_columns_ready():
            marks = ",".join("?" for _ in origins)
            voice_clause = f" AND LOWER(COALESCE(origin,'')) NOT IN ({marks})"
            params.extend(origins)
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT COUNT(*) FROM user_feedback WHERE source='agent' AND task_id=? "
                "AND is_deleted=0" + voice_clause,
                tuple(params))
            return c.fetchone()[0]
    except Exception:
        return 0


@router.get('/feedback/context/{event_seq}', operation_id="feedback_context",
            summary="Get feedback context", description="Task-failure feedback context (server-collected, repo access checked), user-only (tk_ -> 403).",
            tags=["feedback"])
def get_feedback_context(event_seq: int, user: dict = Depends(require_no_session_token)):
    ctx = _collect_feedback_context(event_seq, user)
    if ctx is None:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "事件未找到或无权限"})
    return ctx


@router.post('/feedback', operation_id="feedback_submit",
             summary="Submit feedback", description="Submits user feedback (FeedbackBody). Agent session token (tk_) auto-resolves task/agent/skill from the token; JWT/API Key fall back to event_seq server lookup or body repo_key. Voice feedback (origin=manual_form/conversation/client_telemetry) requires an explicit non-empty repo_key; tk_ sessions must match their bound repo and user requests must pass repo access checks. Voice feedback is converted to an issue by feedback_issue_converter.",
             tags=["feedback"])
@audited
def submit_feedback(body: FeedbackBody, user: dict = Depends(get_current_user_or_api_key)):
    auth_type = user.get("auth_type", "jwt")
    source = "agent" if is_worker_session(user) else "user"

    raw_app_id = str(getattr(body, "app_id", "") or "").strip().lower()
    if raw_app_id and raw_app_id not in FEEDBACK_APP_IDS:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": f"Invalid app_id: {raw_app_id!r}; allowed: {', '.join(sorted(FEEDBACK_APP_IDS))}"})
    app_id = raw_app_id if raw_app_id else ""
    raw_origin = str(getattr(body, "origin", "") or "").strip().lower()
    if raw_origin and raw_origin not in FEEDBACK_VOICE_ORIGINS:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": f"Invalid origin: {raw_origin!r}; allowed: {', '.join(sorted(FEEDBACK_VOICE_ORIGINS))}"})
    origin = raw_origin if raw_origin else ""
    is_voice = origin in FEEDBACK_VOICE_ORIGINS
    raw_kind = str(getattr(body, "kind", "") or "").strip().lower()
    if raw_kind and raw_kind not in FEEDBACK_VOICE_KINDS:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": f"Invalid kind: {raw_kind!r}; allowed: {', '.join(sorted(FEEDBACK_VOICE_KINDS))}"})
    explicit_repo_key = str(getattr(body, "repo_key", "") or "").strip()
    if is_voice and not explicit_repo_key:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "voice 反馈必须显式提供非空 repo_key"})

    if is_worker_session(user):
        token_ctx = _resolve_token_task_context(user)
        if is_voice:
            _ensure_voice_repo_access(user, explicit_repo_key, token_ctx["repo_key"])
        repo_key = explicit_repo_key if is_voice else token_ctx["repo_key"]
        task_id = token_ctx["task_id"] or ''
        if not is_voice and task_id and _agent_task_feedback_count(task_id) >= FEEDBACK_MAX_PER_AGENT_TASK:
            raise HTTPException(status_code=429, detail={
                "code": 429, "message": f"每个任务最多提交 {FEEDBACK_MAX_PER_AGENT_TASK} 条反馈"})
        event_seq = token_ctx.get("event_seq")
        ctx = None
        if event_seq:
            ctx = _collect_feedback_context(event_seq, user)
        if ctx is None:
            ctx = {
                "repo_key": repo_key,
                "event_seq": event_seq,
                "issue_id": None, "issue_number": '',
                "agent_type": token_ctx["agent_type"],
                "task": {"task_id": task_id} if task_id else None,
                "skill": {"skill_id": token_ctx["skill_id"],
                          "skill_name": token_ctx["skill_name"],
                          "skill_scope": token_ctx["skill_scope"]},
                "fail_summary": '',
            }
        issue_number = (ctx or {}).get("issue_number") or ''
        issue_id = (ctx or {}).get("issue_id")
        agent_type = token_ctx["agent_type"] or (ctx or {}).get("agent_type") or ''
        skill = (ctx or {}).get("skill") or {}
        fail_summary = (ctx or {}).get("fail_summary") or ''
    else:
        if is_voice:
            _ensure_voice_repo_access(user, explicit_repo_key)
        event_seq_in = getattr(body, "event_seq", 0)
        ctx = _collect_feedback_context(event_seq_in, user) if event_seq_in else None
        repo_key = explicit_repo_key if is_voice else ((ctx and ctx.get("repo_key")) or (explicit_repo_key or ''))
        task_id = (ctx and (ctx.get("task") or {}).get("task_id")) or ''
        issue_number = (ctx and ctx.get("issue_number")) or ''
        issue_id = (ctx and ctx.get("issue_id"))
        agent_type = (ctx and ctx.get("agent_type")) or ''
        fail_summary = (ctx and ctx.get("fail_summary")) or ''
        skill = (ctx and ctx.get("skill")) or {}
        event_seq = event_seq_in or None
    if is_voice:
        issue_number = ''
        issue_id = None
    category = FEEDBACK_VOICE_KINDS.get(raw_kind, getattr(body, "category", "")) if (is_voice and raw_kind) else getattr(body, "category", "")
    skill_id = skill.get("skill_id")
    skill_name = skill.get("skill_name") or ''
    skill_scope = skill.get("skill_scope") or ''
    feedback_kind = getattr(body, "feedback_kind", "") or ""
    from src.domains.mgmt.public import feedback_routes_to_official
    issue_url = ('' if is_voice or feedback_routes_to_official(
        source, skill_scope, feedback_kind, origin)
        else _feedback_issue_url(repo_key, issue_number))

    if source == "user":
        client_channel = _norm_client_channel(getattr(body, "client_channel", ""))
        client_os = _norm_client_os(getattr(body, "client_os", ""))
        plugin_version = _norm_plugin_version(
            getattr(body, "plugin_version", ""), getattr(body, "client_version", ""))
    else:
        client_channel = ''
        client_os = ''
        plugin_version = ''

    from src.domains.insight.public import redact_issue_text
    fail_summary = '' if is_voice else redact_issue_text(fail_summary, 500)
    safe_title = redact_issue_text(getattr(body, "title", ""), None)
    safe_description = redact_issue_text(getattr(body, "description", ""), None)

    engine_info = ''
    if ctx and ctx.get("engine"):
        import json as _json
        try:
            engine_info = _json.dumps(ctx["engine"], ensure_ascii=False)
        except Exception:
            engine_info = ''
    has_ctx = _client_ctx_columns_ready()
    has_voice = _feedback_voice_columns_ready()
    has_kind = _feedback_kind_column_ready()
    insert_cols = [
        "user_id", "username", "category", "title", "description", "page_url",
        "repo_key", "attachment_url", "attachment_name", "status", "event_seq",
        "task_id", "issue_id", "issue_number", "issue_url", "agent_type",
        "engine_info", "fail_summary", "source", "skill_id", "skill_name",
        "skill_scope", "feedback_kind",
    ]
    insert_vals = [
        user.get('id') or 0, user.get('username') or '',
        category, safe_title, safe_description,
        getattr(body, "page_url", "") or '', repo_key,
        getattr(body, "attachment_url", "") or '',
        getattr(body, "attachment_name", "") or '',
        'open', event_seq, task_id, issue_id, issue_number, issue_url, agent_type,
        engine_info, fail_summary, source, skill_id, skill_name, skill_scope,
        feedback_kind,
    ]
    if has_ctx:
        insert_cols += ["client_channel", "plugin_version", "client_os"]
        insert_vals += [client_channel, plugin_version, client_os]
    if has_voice:
        insert_cols += ["app_id", "origin"]
        insert_vals += [app_id, origin]
    if has_kind:
        insert_cols += ["kind"]
        insert_vals += [raw_kind]
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                f"INSERT INTO user_feedback ({', '.join(insert_cols)}) "
                f"VALUES ({', '.join(['?'] * len(insert_cols))})",
                tuple(insert_vals))
            db.commit()
            fid = c.lastrowid
        log.info(f"feedback: submitted id={fid} by={user.get('username') or auth_type} "
                 f"source={source} category={category} event_seq={event_seq or 0} "
                 f"app_id={app_id or '-'} origin={origin or '-'} "
                 f"channel={client_channel or '-'} os={client_os or '-'} "
                 f"plugin_version={plugin_version or '-'}")
        return {"id": fid, "status": "open", "message": "反馈已提交",
                "app_id": app_id, "origin": origin, "kind": raw_kind}
    except HTTPException:
        raise
    except Exception as e:
        log.warning(f"feedback submit failed: {e}")
        return {"error": "反馈提交失败，请稍后重试"}


@router.get('/feedback/list', operation_id="feedback_list", summary="List feedback (admin)",
            description="Admin feedback list with status/category/search/source/"
                        "app_id/origin/channel/os/plugin_version filters (admin-only). "
                        "Pagination is 0-based: page starts at 0, valid range "
                        "0..max(1,ceil(total/size))-1 (the last page is always addressable, "
                        "even when total=0). "
                        "This admin-only endpoint is not part of the public API contract.",
            tags=["feedback"])
def list_feedback(
    status: str = Query('', description='筛选状态'),
    category: str = Query('', description='筛选类型'),
    search: str = Query('', description='搜索标题/描述'),
    source: str = Query('', description='筛选来源 user/agent'),
    app_id: str = Query('', description='筛选应用 grape-dsh/grape-kit/grape-cli'),
    origin: str = Query('', description='筛选声音来源 manual_form/conversation/client_telemetry'),
    channel: str = Query('', description='筛选反馈渠道 dsh/aishell/unknown'),
    os_filter: str = Query('', alias='os',
                           description='筛选系统 windows/macos/linux/unknown（兼容 win32/darwin）'),
    plugin_version: str = Query('', description='筛选插件版本（精确匹配，unknown=空串桶）'),
    page: int = Query(0, ge=0, description='页码（0-based，合法范围 0..max(1,ceil(total/size))-1）'),
    size: int = Query(FEEDBACK_PAGE_SIZE_DEFAULT, ge=1, le=100),
    user: dict = Depends(require_admin),
):
    has_ctx = _client_ctx_columns_ready()
    has_voice = _feedback_voice_columns_ready()
    try:
        with db_lock:
            c = db.cursor()
            conditions = ["is_deleted=0"]
            params = []
            if status:
                conditions.append("status=?")
                params.append(status)
            if category:
                conditions.append("category=?")
                params.append(category)
            if search:
                conditions.append("(title LIKE ? OR description LIKE ?)")
                params.extend([f"%{search}%", f"%{search}%"])
            if source:
                conditions.append("source=?")
                params.append(source)
            f_app, f_origin = _voice_filter_clause(
                has_voice, app_id, origin, conditions, params)
            f_channel = _filter_channel(channel)
            f_os = _filter_os(os_filter)
            f_version = _filter_version(plugin_version)
            if channel and has_ctx:
                conditions.append("client_channel=?")
                params.append(f_channel)
            if os_filter and has_ctx:
                conditions.append("client_os=?")
                params.append(f_os)
            if plugin_version and has_ctx:
                conditions.append("plugin_version=?")
                params.append(f_version)
            where = " WHERE " + " AND ".join(conditions)

            c.execute(f"SELECT COUNT(*) FROM user_feedback{where}", tuple(params))
            total = c.fetchone()[0]

            select_cols = [
                "id", "user_id", "username", "category", "title", "description",
                "page_url", "repo_key", "attachment_url", "attachment_name", "status",
                "priority", "handler_name", "handler_remark", "handled_at", "created_at",
                "updated_at", "source", "skill_id", "skill_name", "skill_scope",
                "issue_url", "issue_number", "issue_id", "feedback_kind",
            ]
            if has_ctx:
                select_cols += ["client_channel", "plugin_version", "client_os"]
            if has_voice:
                select_cols += ["app_id", "origin"]
            if _feedback_kind_column_ready():
                select_cols += ["kind"]
            c.execute(
                f"SELECT {', '.join(select_cols)} FROM user_feedback{where} "
                f"ORDER BY created_at DESC LIMIT ? OFFSET ?",
                tuple(params + [size, page * size]))
            rows = c.fetchall()

        items = []
        for r in rows:
            d = dict(zip(select_cols, r))
            items.append({
                "id": d["id"], "user_id": d["user_id"], "username": d["username"],
                "category": d["category"], "title": d["title"], "description": d["description"],
                "page_url": d["page_url"] or '', "repo_key": d["repo_key"] or '',
                "attachment_url": d["attachment_url"] or '',
                "attachment_name": d["attachment_name"] or '',
                "status": d["status"], "priority": d["priority"],
                "handler_name": d["handler_name"] or '',
                "handler_remark": d["handler_remark"] or '',
                "handled_at": d["handled_at"] or '', "created_at": d["created_at"] or '',
                "updated_at": d["updated_at"] or '',
                "source": d["source"] or 'user', "skill_id": d["skill_id"],
                "skill_name": d["skill_name"] or '', "skill_scope": d["skill_scope"] or '',
                "issue_url": d["issue_url"] or '', "issue_number": d["issue_number"] or '',
                "issue_id": d["issue_id"], "feedback_kind": d["feedback_kind"] or '',
                "client_channel": (d.get("client_channel") or '') if has_ctx else '',
                "plugin_version": (d.get("plugin_version") or '') if has_ctx else '',
                "client_os": (d.get("client_os") or '') if has_ctx else '',
                "app_id": (d.get("app_id") or '') if has_voice else '',
                "origin": (d.get("origin") or '') if has_voice else '',
                "kind": d.get("kind") or '',
            })
        _annotate_issue_states(items)
        _backfill_issue_urls(items)

        stats = _get_stats(app_id=f_app, origin=f_origin)

        return {"items": items, "total": total, "page": page, "stats": stats}
    except Exception as e:
        log.warning(f"feedback list failed: {e}")
        return {"items": [], "total": 0, "error": str(e)}


_FEEDBACK_STATUS_SKILL_MARKERS = ("技能自身问题",)


def _issue_number_from_link(url: str) -> str:
    """复用状态同步的统一 Issue URL 解析口径，避免本处正则弱于既有解析。"""
    from src.api.feedback_status import _issue_number_from_issue_url
    return _issue_number_from_issue_url(url)


def _is_skill_feedback(row: dict, handler_remark: str = "") -> bool:
    """技能类反馈判定：带技能上下文，或 remark 明示技能自身问题。"""
    if row.get("skill_id") not in (None, 0, "0", "") or str(row.get("skill_name") or "").strip():
        return True
    remarks = f"{row.get('handler_remark') or ''} {handler_remark or ''}"
    return any(marker in remarks for marker in _FEEDBACK_STATUS_SKILL_MARKERS)


def _resolve_feedback_issue_link(row: dict, issue_number="", issue_url="",
                                 issue_repo_key="") -> tuple:
    """解析反馈关联 Issue，返回 `(issue_url, issue_number, error_code, message)`。

    显式传入的 `issue_url` 与 `issue_number` 必须同源一致；只给单号时按目标仓
    （`issue_repo_key` 优先，缺省反馈行 `repo_key`）派生链接。未显式传参时沿用
    行内已有链接；非官方支路的历史行可由 `repo_key`+`issue_number` 派生。
    """
    raw_num = str(issue_number or "").strip().lstrip("#")
    raw_url = str(issue_url or "").strip()
    if raw_url:
        tail = _issue_number_from_link(raw_url)
        if not tail:
            return "", "", "ISSUE_LINK_INVALID", "issue_url 不是有效的 Issue 链接"
        if raw_num and raw_num != tail:
            return "", "", "ISSUE_LINK_MISMATCH", "issue_number 与 issue_url 指向不一致"
        return raw_url, (raw_num or tail), "", ""
    if raw_num:
        if not raw_num.isdigit() or int(raw_num) <= 0:
            return "", "", "ISSUE_LINK_INVALID", "issue_number 必须为正整数"
        target_repo = str(issue_repo_key or row.get("repo_key") or "").strip()
        computed = _feedback_issue_url(target_repo, raw_num)
        if not computed:
            return "", "", "ISSUE_LINK_INVALID", \
                "无法由目标仓库与 issue_number 派生 issue_url，请显式提供 issue_url"
        return computed, raw_num, "", ""
    existing_url = str(row.get("issue_url") or "").strip()
    existing_num = str(row.get("issue_number") or "").strip()
    if existing_url:
        tail = _issue_number_from_link(existing_url)
        if not tail:
            return "", "", "ISSUE_LINK_INVALID", "已有 issue_url 不是有效的 Issue 链接"
        if existing_num and existing_num != tail:
            return "", "", "ISSUE_LINK_MISMATCH", "已有 issue_url 与 issue_number 指向不一致"
        return existing_url, (existing_num or tail), "", ""
    if existing_num:
        from src.domains.mgmt.public import feedback_routes_to_official
        if not feedback_routes_to_official(
                row.get("source"), row.get("skill_scope"), row.get("feedback_kind")):
            computed = _feedback_issue_url(row.get("repo_key") or "", existing_num)
            if computed:
                return computed, existing_num, "", ""
    return "", "", "", ""


def _fetch_feedback_link_row(fid: int):
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT issue_id, repo_key, issue_number, issue_url, skill_id, skill_name, "
            "source, skill_scope, feedback_kind, handler_remark "
            "FROM user_feedback WHERE id=? AND is_deleted=0", (fid,))
        r = c.fetchone()
    if not r:
        return None
    return {
        "issue_id": r[0], "repo_key": r[1] or "", "issue_number": r[2] or "",
        "issue_url": r[3] or "", "skill_id": r[4], "skill_name": r[5] or "",
        "source": r[6] or "", "skill_scope": r[7] or "", "feedback_kind": r[8] or "",
        "handler_remark": r[9] or "",
    }


def _body_link_fields(body: dict) -> tuple:
    return (
        str(body.get("issue_number") or body.get("issueNumber") or "").strip(),
        str(body.get("issue_url") or body.get("issueUrl") or "").strip(),
        str(body.get("issue_repo_key") or body.get("target_repo_key")
            or body.get("repo_key") or "").strip(),
    )


@router.put('/feedback/{fid}/status', operation_id="feedback_status",
            summary="Update feedback status (admin)", description="Updates feedback status/priority/handler (admin-only).",
            tags=["feedback"])
@audited
def update_feedback_status(fid: int, body: dict, user: dict = Depends(require_admin)):
    """更新反馈状态（仅 admin 管理台调用）。

    handler_name 以 admin JWT 的 username 为权威值（不信任请求体任意值）。
    Issue #7527：技能类反馈置 resolved 前必须关联真实 Issue（`issue_url` 非空）；
    请求可带 `issue_number`/`issue_url`/`issue_repo_key` 挂接既有单并回填两列。
    """
    new_status = body.get("status", "")
    priority = body.get("priority")
    handler_name = user.get("username") or body.get("handler_name", "")
    handler_remark = body.get("handler_remark", "")
    if new_status not in ("open", "in_progress", "resolved", "closed"):
        return {"success": False, "code": "INVALID_STATUS",
                "error": "无效状态", "message": "无效状态"}
    row = _fetch_feedback_link_row(fid)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "反馈记录不存在"})
    raw_num, raw_url, raw_repo = _body_link_fields(body or {})
    explicit_link = bool(raw_num or raw_url)
    effective_url, effective_num, link_code, link_msg = _resolve_feedback_issue_link(
        row, raw_num, raw_url, raw_repo)
    if link_code and (explicit_link or new_status == FEEDBACK_STATUS_RESOLVED):
        return {"success": False, "code": link_code, "message": link_msg}
    if link_code:
        effective_url, effective_num = str(row.get("issue_url") or ""), str(
            row.get("issue_number") or "")
    if new_status == FEEDBACK_STATUS_RESOLVED:
        if _is_skill_feedback(row, handler_remark) and not effective_url:
            return {
                "success": False,
                "code": "ISSUE_LINK_REQUIRED",
                "message": "技能类反馈置已解决前必须新建或挂接真实 Issue 并回填 issue_url，"
                           "不能仅凭 handler_remark 直接 resolved",
            }
        # Issue #5216 / #5214：置 resolved 前校验关联 Issue 真实终态（无 issue_id 但带 repo_key+issue_number 的内部关联同样要守），非终态要求二次确认——
        # 内部 Issue 卡状态权威，非终态直接拒绝（success=False / ISSUE_NOT_TERMINAL）。
        from src.api.feedback_status import _repo_key_from_issue_url
        target_repo = (raw_repo or _repo_key_from_issue_url(effective_url)
                       or row.get("repo_key") or "")
        _internal = internal_issue_state_by_number(
            target_repo, effective_num or row.get("issue_number") or "")
        if _internal is not None and not issue_is_terminal(*_internal) \
                and not body.get("confirm"):
            return {
                "success": False,
                "code": "ISSUE_NOT_TERMINAL",
                "message": f"关联 Issue 未达终态（{_internal[0] or '-'}/{_internal[1] or '-'}），"
                           "拒绝标记已解决",
                "issue_stage": _internal[0],
                "issue_status": _internal[1],
            }
        stage, issue_status, known = load_issue_state(
            None if explicit_link else row.get("issue_id"), target_repo,
            effective_num or row.get("issue_number") or "",
            effective_url or row.get("issue_url") or "")
        if known and not issue_is_terminal(stage, issue_status) and not body.get("confirm"):
            raise HTTPException(status_code=409, detail={
                "code": 409,
                "message": f"关联 Issue 未达终态（{stage or '-'}/{issue_status or '-'}），"
                           "如确认仍要标记已解决，请携带 confirm=true 二次确认",
                "issue_stage": stage,
                "issue_status": issue_status,
                "needs_confirmation": True,
            })
    try:
        from src.domains.mgmt.public import feedback_routes_to_official
        with db_lock:
            c = db.cursor()
            sets = ["status=?", "handler_name=?", "handler_remark=?"]
            params = [new_status, handler_name, handler_remark]
            if priority is not None:
                sets.append("priority=?")
                params.append(int(priority))
            if new_status in ("resolved", "closed"):
                sets.append("handled_at=?")
                params.append(datetime.now(timezone.utc).isoformat())
            store_link = explicit_link or bool(
                effective_url and not str(row.get("issue_url") or "").strip()
                and not feedback_routes_to_official(
                    row.get("source"), row.get("skill_scope"), row.get("feedback_kind")))
            if explicit_link or store_link:
                sets.extend(["issue_url=?", "issue_number=?"])
                params.extend([effective_url, effective_num])
            params.append(fid)
            c.execute(
                f"UPDATE user_feedback SET {', '.join(sets)} WHERE id=? AND is_deleted=0",
                tuple(params))
            db.commit()
            if c.rowcount == 0:
                raise HTTPException(status_code=404, detail={"code": 404, "message": "反馈记录不存在"})
        log.info(f"feedback: updated id={fid} status={new_status} by={handler_name}")
        return {"success": True, "message": "状态已更新",
                "issue_url": effective_url, "issue_number": effective_num}
    except HTTPException:
        raise
    except Exception as e:
        log.warning(f"feedback update failed: {e}")
        return {"success": False, "code": "UPDATE_FAILED",
                "error": "更新失败", "message": "更新失败"}


@router.post('/feedback/link-issue', operation_id="feedback_batch_link_issue",
             summary="Link feedback rows to one issue (admin)",
             description="Admin batch-links feedback rows to the same Issue, "
                         "writing issue_url and issue_number from one source.",
             tags=["feedback"])
@audited
def batch_link_feedback_issue(body: dict, user: dict = Depends(require_admin)):
    """批量把反馈挂接到同一 Issue（Issue #7527）。

    每条反馈在同一 UPDATE 中写入同源的 `issue_url` 与 `issue_number`，避免批量
    汇总转单只写单号、不写链接；`issue_url` 尾号必须与 `issue_number` 一致。
    """
    raw_ids = body.get("feedback_ids")
    if raw_ids is None:
        raw_ids = body.get("fids")
    if raw_ids is None:
        raw_ids = body.get("ids")
    if isinstance(raw_ids, (int, str)):
        raw_ids = [raw_ids]
    ids = []
    for raw in raw_ids or []:
        try:
            fid = int(raw)
        except (TypeError, ValueError):
            return {"success": False, "code": "INVALID_FEEDBACK_IDS", "message": "feedback_ids 必须为整数数组"}
        if fid not in ids:
            ids.append(fid)
    if not ids:
        return {"success": False, "code": "INVALID_FEEDBACK_IDS", "message": "缺少 feedback_ids"}
    raw_num, raw_url, raw_repo = _body_link_fields(body or {})
    if not (raw_num or raw_url):
        return {"success": False, "code": "ISSUE_LINK_REQUIRED",
                "message": "批量挂接必须提供 issue_url，或 issue_number 与目标仓库 issue_repo_key"}
    plan, conflicts = [], []
    for fid in ids:
        row = _fetch_feedback_link_row(fid)
        if not row:
            raise HTTPException(status_code=404, detail={
                "code": 404, "message": f"反馈记录不存在: {fid}"})
        url, num, code, msg = _resolve_feedback_issue_link(row, raw_num, raw_url, raw_repo)
        if code:
            return {"success": False, "code": code, "message": msg}
        old_url = str(row.get("issue_url") or "").strip()
        old_num = str(row.get("issue_number") or "").strip()
        if (old_url and old_url != url) or (old_num and old_num != num):
            conflicts.append(fid)
        plan.append((url, num, fid))
    if conflicts:
        return {"success": False, "code": "ISSUE_LINK_CONFLICT",
                "message": "部分反馈已关联不同的 Issue，拒绝批量覆写",
                "conflicts": conflicts}
    try:
        updated = 0
        with db_lock:
            c = db.cursor()
            try:
                for url, num, fid in plan:
                    c.execute(
                        "UPDATE user_feedback SET issue_url=?, issue_number=? "
                        "WHERE id=? AND is_deleted=0", (url, num, fid))
                    updated += int(c.rowcount or 0)
                db.commit()
            except Exception:
                db.rollback()
                raise
        log.info(f"feedback: batch linked ids={ids} issue={plan[0][1]} -> {plan[0][0]} "
                 f"by={user.get('username')}")
        return {
            "success": True,
            "updated": updated,
            "issue_number": plan[0][1],
            "issue_url": plan[0][0],
            "items": [{"id": fid, "issue_number": num, "issue_url": url}
                      for url, num, fid in plan],
        }
    except HTTPException:
        raise
    except Exception as e:
        log.warning(f"feedback batch link failed: {e}")
        return {"success": False, "code": "LINK_FAILED",
                "error": "挂接失败", "message": "挂接失败"}


@router.delete('/feedback/{fid}', operation_id="feedback_delete",
               summary="Delete feedback (own)", description="Soft-deletes own feedback (user-only, ownership 403). Voice feedback withdrawal deletes platform-retained content, keeps any created issue untouched and returns its status.",
               tags=["feedback"])
@audited
def delete_feedback(fid: int, user: dict = Depends(require_no_session_token)):
    uid = user.get('id') or 0
    has_voice = _feedback_voice_columns_ready()
    try:
        with db_lock:
            c = db.cursor()
            if has_voice:
                c.execute(
                    "SELECT user_id, origin, issue_url, issue_number "
                    "FROM user_feedback WHERE id=? AND is_deleted=0",
                    (fid,))
            else:
                c.execute(
                    "SELECT user_id, '', '', '' "
                    "FROM user_feedback WHERE id=? AND is_deleted=0",
                    (fid,))
            row = c.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail={"code": 404, "message": "反馈记录不存在"})
            if str(row[0]) != str(uid):
                raise HTTPException(status_code=403, detail={"code": 403, "message": "无权删除他人反馈"})
            origin = str(row[1] or '').strip().lower()
            is_voice = has_voice and origin in FEEDBACK_VOICE_ORIGINS
            now = datetime.now(timezone.utc).isoformat()
            if is_voice:
                c.execute(
                    "UPDATE user_feedback SET is_deleted=1, title='', description='', "
                    "attachment_url='', attachment_name='', updated_at=? "
                    "WHERE id=? AND is_deleted=0",
                    (now, fid))
            else:
                c.execute(
                    "UPDATE user_feedback SET is_deleted=1, updated_at=? WHERE id=?",
                    (now, fid))
            db.commit()
        if is_voice:
            issue_url = row[2] or ''
            issue_number = row[3] or ''
            converted = bool(issue_number) or bool(issue_url and not str(issue_url).startswith('pending:'))
            log.info(f"feedback: voice withdrawn id={fid} by user={user.get('username')} "
                     f"(uid={uid}) converted={converted}")
            message = "反馈已撤回，已建 Issue 保留" if converted else "反馈已撤回"
            return {"success": True, "message": message, "status": "withdrawn",
                    "withdrawn": True, "deleted": True, "converted": converted,
                    "issue_created": converted, "issue_kept": converted,
                    "issue_retained": converted, "issue_closed": False,
                    "issue_url": issue_url, "issue_number": issue_number}
        log.info(f"feedback: deleted id={fid} by user={user.get('username')} (uid={uid})")
        return {"success": True, "message": "反馈已删除"}
    except HTTPException:
        raise
    except Exception as e:
        log.warning(f"feedback delete failed: {e}")
        return {"error": "删除失败，请稍后重试"}


@router.get('/feedback/stats', operation_id="feedback_stats", summary="Feedback stats (admin)",
            description="Feedback statistics by status/category/source/channel/os/plugin_version/app_id/origin (admin-only). Optional app_id/origin filters narrow every bucket.",
            tags=["feedback"])
def feedback_stats(
    app_id: str = Query('', description='筛选应用 grape-dsh/grape-kit/grape-cli'),
    origin: str = Query('', description='筛选声音来源 manual_form/conversation/client_telemetry'),
    user: dict = Depends(require_admin),
):
    return _get_stats(app_id=app_id, origin=origin)


@router.get('/feedback/mine', operation_id="feedback_mine", summary="My feedback list",
            description="Paged feedback submitted by the current user (user-only, tk_ -> 403). "
                        "Pagination is 1-based: page starts at 1; valid range 1..total_pages. "
                        "Page 0 is rejected (422) and page > total_pages returns an empty list. "
                        "Filters app_id/origin are pushed down so total matches the filtered set.",
            tags=["feedback"])
def my_feedback(
    user: dict = Depends(require_no_session_token),
    page: int = Query(1, ge=1, description='页码，从 1 开始（1-based），合法范围 1..total_pages'),
    size: int = Query(10, ge=1, le=100),
    app_id: str = Query('', description='按应用过滤 grape-dsh/grape-kit/grape-cli'),
    origin: str = Query('', description='按声音来源过滤 manual_form/conversation/client_telemetry'),
):
    uid = user.get('id') or 0
    has_ctx = _client_ctx_columns_ready()
    has_voice = _feedback_voice_columns_ready()
    try:
        conditions = ["user_id=?", "is_deleted=0"]
        params = [uid]
        _voice_filter_clause(has_voice, app_id, origin, conditions, params)
        where = " WHERE " + " AND ".join(conditions)

        select_cols = [
            "id", "category", "title", "description", "attachment_url", "attachment_name",
            "status", "priority", "handler_name", "handler_remark", "created_at", "updated_at",
            "source", "skill_name", "issue_url", "issue_number", "issue_id",
            "repo_key", "skill_scope", "feedback_kind",
        ]
        if has_ctx:
            select_cols += ["client_channel", "plugin_version", "client_os"]
        if has_voice:
            select_cols += ["app_id", "origin"]
        if _feedback_kind_column_ready():
            select_cols += ["kind"]

        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM user_feedback" + where, tuple(params))
            total = c.fetchone()[0]
            c.execute(
                f"SELECT {', '.join(select_cols)} FROM user_feedback{where} "
                f"ORDER BY created_at DESC LIMIT ? OFFSET ?",
                tuple(params + [size, (page - 1) * size]))
            rows = c.fetchall()
        items = []
        for r in rows:
            d = dict(zip(select_cols, r))
            items.append({
                "id": d["id"], "category": d["category"], "title": d["title"],
                "description": d["description"],
                "attachment_url": d["attachment_url"] or '',
                "attachment_name": d["attachment_name"] or '',
                "status": d["status"], "priority": d["priority"],
                "handler_name": d["handler_name"] or '',
                "handler_remark": d["handler_remark"] or '',
                "created_at": d["created_at"] or '', "updated_at": d["updated_at"] or '',
                "source": d["source"] or 'user', "skill_name": d["skill_name"] or '',
                "issue_url": d["issue_url"] or '', "issue_number": d["issue_number"] or '',
                "issue_id": d["issue_id"], "repo_key": d["repo_key"] or '',
                "skill_scope": d["skill_scope"] or '', "feedback_kind": d["feedback_kind"] or '',
                "client_channel": (d.get("client_channel") or '') if has_ctx else '',
                "plugin_version": (d.get("plugin_version") or '') if has_ctx else '',
                "client_os": (d.get("client_os") or '') if has_ctx else '',
                "app_id": (d.get("app_id") or '') if has_voice else '',
                "origin": (d.get("origin") or '') if has_voice else '',
                "kind": d.get("kind") or '',
            })
        _annotate_issue_states(items)
        _backfill_issue_urls(items)
        return {"items": items, "total": total, "page": page,
                "total_pages": max(1, (total + size - 1) // size)}
    except Exception as e:
        log.warning(f"feedback mine failed: {e}")
        return {"items": [], "total": 0, "page": page, "total_pages": 1, "error": str(e)}


def _group_plugin_version(c, where: str, params: list) -> dict:
    c.execute("SELECT plugin_version, COUNT(*) FROM user_feedback" + where +
              " GROUP BY plugin_version ORDER BY COUNT(*) DESC, plugin_version ASC LIMIT ?",
              tuple(params + [STATS_VERSION_TOP_N]))
    out = {}
    for name, cnt in c.fetchall():
        key = name or UNKNOWN_BUCKET
        out[key] = out.get(key, 0) + cnt
    c.execute("SELECT COUNT(*) FROM user_feedback" + where, tuple(params))
    total = c.fetchone()[0] or 0
    rest = total - sum(out.values())
    if rest > 0:
        out[STATS_OTHER_BUCKET] = out.get(STATS_OTHER_BUCKET, 0) + rest
    return out


def _get_stats(app_id: str = '', origin: str = ''):
    try:
        has_voice = _feedback_voice_columns_ready()
        conditions = ["is_deleted=0"]
        params = []
        _voice_filter_clause(has_voice, app_id, origin, conditions, params)
        where = " WHERE " + " AND ".join(conditions)
        with db_lock:
            c = db.cursor()
            result = {"byStatus": {}, "byCategory": {}}
            for st in ("open", "in_progress", "resolved", "closed"):
                c.execute("SELECT COUNT(*) FROM user_feedback" + where +
                          " AND status=?", tuple(params + [st]))
                result["byStatus"][st] = c.fetchone()[0]
            result["byStatus"]["total"] = sum(result["byStatus"].values())
            for cat in ("bug", "suggestion", "question", "other"):
                c.execute("SELECT COUNT(*) FROM user_feedback" + where +
                          " AND category=?", tuple(params + [cat]))
                result["byCategory"][cat] = c.fetchone()[0]
            result["byCategory"]["total"] = sum(result["byCategory"].values())
            try:
                c.execute("SELECT COUNT(*) FROM user_feedback" + where +
                          " AND source='agent'", tuple(params))
                result["bySource"] = {"agent": c.fetchone()[0], "user": 0}
                c.execute("SELECT COUNT(*) FROM user_feedback" + where +
                          " AND source='user'", tuple(params))
                result["bySource"]["user"] = c.fetchone()[0]
            except Exception:
                result["bySource"] = {}
            for key, col in (("byChannel", "client_channel"),
                             ("byOs", "client_os"),
                             ("byAppId", "app_id"),
                             ("byOrigin", "origin")):
                if col in ("app_id", "origin") and not has_voice:
                    result[key] = {}
                    continue
                try:
                    c.execute(f"SELECT {col}, COUNT(*) FROM user_feedback" + where +
                              f" GROUP BY {col}", tuple(params))
                    result[key] = {(r[0] or UNKNOWN_BUCKET): r[1] for r in c.fetchall()}
                except Exception:
                    result[key] = {}
            try:
                result["byPluginVersion"] = _group_plugin_version(c, where, params)
            except Exception:
                result["byPluginVersion"] = {}
            return result
    except Exception as e:
        log.warning(f"feedback stats failed: {e}")
        return {"byStatus": {}, "byCategory": {}, "byChannel": {},
                "byOs": {}, "byPluginVersion": {}, "byAppId": {}, "byOrigin": {}}


@router.post('/feedback/upload', operation_id="feedback_upload",
             summary="Upload feedback attachment", description="Uploads a feedback attachment (image or zip, <=5MB), user-only.",
             tags=["feedback"])
@audited
async def upload_feedback_attachment(file: UploadFile = File(...),
                                     user: dict = Depends(require_no_session_token)):
    allowed_types = {
        "image/jpeg", "image/png", "image/webp", "image/gif", "image/svg+xml",
        "application/zip", "application/x-zip-compressed", "application/octet-stream",
    }
    allowed_exts = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg", ".zip"}
    content_type = file.content_type or ""
    filename = file.filename or ""
    ext = os.path.splitext(filename)[1].lower()
    if content_type not in allowed_types and ext not in allowed_exts:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "仅支持 jpg/png/webp/gif/svg/zip 格式"})
    if not ext:
        ext = ".png"

    content = await file.read()
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "文件不能超过 5MB"})

    file_key = f"feedback/{uuid.uuid4().hex[:16]}{ext}"

    from src.domains.runtime.public import get_storage
    storage = get_storage()
    if storage:
        storage.save_bytes(file_key, content)
        url = storage.temporary_url(file_key, expires=3600 * 24 * 7)
        log.info(f"feedback upload: OBS key={file_key} size={len(content)} by={user.get('username')}")
    else:
        static_dir = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "api", "frontend", "shell", "uploads", "feedback")
        os.makedirs(static_dir, exist_ok=True)
        local_name = file_key.replace("feedback/", "")
        local_path = os.path.join(static_dir, local_name)
        with open(local_path, "wb") as f:
            f.write(content)
        url = f"/static/uploads/feedback/{local_name}"
        log.info(f"feedback upload: local path={url} size={len(content)} by={user.get('username')}")

    return {"url": url, "file_key": file_key, "is_zip": ext == ".zip", "original_name": filename}