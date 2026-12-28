import hashlib, json, os, re, time, uuid, threading
from concurrent.futures import ThreadPoolExecutor, Future
from datetime import datetime, timedelta, timezone
from src.domains.runtime.slotted_state import build_annotations, init_slotted
from src.kernel.config import log, WORKSPACE_DIR, env_int
from src.kernel.agent_roles import (
    CONTEXT_CONSUMERS, ENTRY_ROLE, RELEASE_EVIDENCE, REVIEW_OWNERS,
    ROLE_ALIGNER, ROLE_GENERATOR, ROLE_PLANNER, ROLE_VALIDATOR,
    resolve_agent_meta, role_to_legacy, to_role,
)
from src.kernel.runtime_swallow_metrics import record_swallowed as _record_swallowed
from src.kernel.log_dedupe import alert_once, alert_state
try:
    from src.kernel import prompt_builder as _pb
except ImportError:
    _pb = None
from src.kernel.url_boundary import separate_bare_url_description
from src.domains.runtime.pipeline import scene_cache as _scene_cache
from src.domains.runtime.developer_commands import (
    command_action, is_report_comment, parse_developer_command)
from src.domains.runtime.engine.cli_env_guard import (
    GIT_IDENTITY_FALLBACK_EMAIL as _BOT_FALLBACK_EMAIL,
    GIT_IDENTITY_FALLBACK_NAME as _BOT_FALLBACK_USERNAME,
)
from src.domains.runtime.engine.a2a_sha_authority import (
    DELIVERY_SHA_SOURCE_API,
    DELIVERY_SHA_SOURCE_ANCHOR,
)
from src.domains.runtime.engine.qa_review_dispatch_guard import ancestor_memo_scope


def _apply_skill_dispatch_payload(evt: dict, res: dict) -> None:
    if not isinstance(evt.get("payload"), dict):
        return
    payload = evt["payload"]
    payload["skill_source"] = (res or {}).get("skill_source") or ""
    payload["skill_degrade_reason"] = (res or {}).get("degrade_reason") or ""


class _OwnedCursor:

    def __init__(self, conn, cursor):
        self._conn = conn
        self._cur = cursor

    def __getattr__(self, item):
        return getattr(self._cur, item)

    def close(self):
        try:
            self._cur.close()
        finally:
            try:
                self._conn.close()
            except Exception as _e:
                log.debug(f"cursor close failed: {_e}")


class _DomainDbProxy:

    def cursor(self, *a, **kw):
        from src.kernel import db_registry
        if db_registry.current_domain() == "runtime":
            from src.kernel.session_manager import db as _main
            return _main.cursor(*a, **kw)
        if db_registry.uses_own_dsn("runtime"):
            _conn = db_registry.new_connection("runtime")
            return _OwnedCursor(_conn, _conn.cursor(*a, **kw))
        from src.kernel.session_manager import db as _main
        return _main.cursor(*a, **kw)

    def commit(self):
        from src.kernel import db_registry
        if db_registry.current_domain() == "runtime":
            from src.kernel.session_manager import db as _main
            return _main.commit()
        if db_registry.uses_own_dsn("runtime"):
            return None
        from src.kernel.session_manager import db as _main
        return _main.commit()

    def rollback(self):
        from src.kernel import db_registry
        if db_registry.uses_own_dsn("runtime"):
            try:
                db_registry.domain_db("runtime").rollback()
            except Exception as _e:
                log.debug(f"domain rollback failed: {_e}")
            return None
        from src.kernel.session_manager import db as _main
        return _main.rollback()

    def __getattr__(self, item):
        from src.kernel.session_manager import db as _main
        return getattr(_main, item)


_rt_db = _DomainDbProxy()

from src.domains.runtime.vcs.adapter import normalize_event, get_event_header
from src.domains.runtime.vcs.event_types import pr_update_triggers_subscription as _pr_update_triggers_subscription
from src.api.routing import NON_ISSUE_EVENT_ROUTE, PR_DEFAULT_AGENT, ISSUE_EVENT_TYPES, PR_EVENT_TYPES, ISSUE_CLOSED
from src.api.event_rule import detect_agent_self_comment, extract_comment_author
from src.domains.runtime.event_store import get_issue_summary
from src.kernel.session_manager import db, db_lock
from src.kernel.token_service import is_auth_401_error
from src.domains.runtime.vcs.api_client import _native_issue_number
from src.kernel.issue_ident import (
    is_native_issue_ident, is_actionable_issue_number, native_issue_number,
    normalize_issue_ident,
    deliverable_comment_ident,
    is_autopilot_event_seq, is_autopilot_issue_ref,
)
from src.kernel import comment_metrics as _comment_metrics
from src.kernel import create_task_metrics as _create_task_metrics
from src.kernel.self_loop_guard import SELF_LOOP_EVENT_TYPES

from src.domains.runtime.engine.direct_executor import (
    _DIRECT_FUTURES, _DIRECT_FUTURES_LOCK,
)
from src.domains.runtime.pipeline.account_env import (
    normalize_account as _normalize_account,
    log_account_alert as _log_account_alert,
)


def __getattr__(name: str):
    if (name.startswith("_execute_agent") or name.startswith("start_direct")
            or name.startswith("_DIRECT_")):
        from src.domains.runtime.engine import direct_executor as _de
        _val = getattr(_de, name)
        globals()[name] = _val
        return _val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

from src.kernel.event_scope import (
    COMMENT_EVENT_TYPES as _COMMENT_EVENT_TYPES,
    GENERIC_DEDUP_EXEMPT_EVENT_TYPES as _GENERIC_DEDUP_EXEMPT_EVENT_TYPES,
)
_EVENT_DEDUP_WINDOW_SECONDS = 60


CREATE_TASK_FAILED_CODE = "CREATE_TASK_FAILED"


def _exc_summary(exc) -> dict:
    _type = type(exc).__name__
    _module = getattr(type(exc), "__module__", "") or ""
    _frame = ""
    try:
        import traceback
        _tb = traceback.extract_tb(exc.__traceback__)
        if _tb:
            _last = _tb[-1]
            _frame = f"{_last.filename.rsplit('/', 1)[-1]}:{_last.lineno}:{_last.name}"
            if not _module:
                _module = str(getattr(_last, "module", "") or "")
    except Exception as e:
        log.debug(f"pipeline: error attribution failed {_type}: {e}")
    return {
        "error_type": _type,
        "module": _module,
        "first_frame": _frame,
        "message": _create_task_metrics.redact_summary(exc, limit=200),
    }


def _observe_create_task_failure(reason: str, repo_key: str, seq, detail,
                                 phase: str = "dispatch") -> None:
    try:
        _obs = _create_task_metrics.observe_failure(reason, repo_key or "")
        if _obs.get("alert"):
            log.error(f"CREATE_TASK_FAILED_ALERT consecutive={_obs['consecutive']} "
                      f"threshold={_obs['threshold']} reason={_obs['reason']} "
                      f"repo={repo_key or '-'} seq={seq or '-'} phase={phase} "
                      f"detail={_create_task_metrics.redact_summary(detail, limit=300)}")
    except Exception as _oe:
        log.warning(f"Pipeline: create_task failure metric failed seq={seq}: {_oe}")


def record_create_task_failure(reason: str, repo_key: str, seq, detail,
                               phase: str = "dispatch") -> None:
    _observe_create_task_failure(reason, repo_key, seq, detail, phase=phase)


def fail_event(seq: int, reason: str, exit_code: int = 1, diag: dict = None):
    _fail_event(seq, reason, exit_code=exit_code, diag=diag)


def block_task_env_inject_failure(seq, repo_key: str, env_extra: dict,
                                  *, where: str = "dispatch",
                                  fail_event: bool = True) -> bool:
    from src.kernel.prompt_builder import (
        is_task_business_base_degraded as _is_degraded,
        SERVER_URL_MISSING_CODE as _missing_code,
    )
    env = env_extra or {}
    if str(env.get("GRAPE_SERVER_URL") or "").strip():
        return False
    if _is_degraded(env):
        return False
    message = (
        f"[{_missing_code}] 派发前注入校验失败：任务 env 未得到可用 GRAPE_SERVER_URL（{where}），"
        "已阻断建 task 而非派发后空转失败。"
        "处置：确认派发链路调用 resolve_task_server_env 注入 GRAPE_SERVER_URL，"
        "并修复 task_business_api_url / 网关路由使其可业务 API 可达；或重派任务重新注入。")
    _observe_create_task_failure("task_env_inject_failed", repo_key, seq,
                                 message, phase="dispatch")
    if fail_event and seq:
        _fail_event(seq, message, diag={
            "code": _missing_code, "phase": "dispatch",
            "module": "event_pipeline.block_task_env_inject_failure",
            "first_frame": "block_task_env_inject_failure:inject_gate"})
    return True


def _self_loop_clear_bypass_allows(evt: dict, repo_key: str, event_type: str) -> bool:
    _bp = evt.get("_self_loop_clear_bypass") or {}
    if not _bp:
        return False
    if _bp.get("repo_key") and _bp.get("repo_key") != (repo_key or ""):
        return False
    if _bp.get("event_type") and _bp.get("event_type") != (event_type or ""):
        return False
    return True


def _comment_note_text(payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    _oa = payload.get("object_attributes", {}) or {}
    return str(_oa.get("note") or (payload.get("comment") or {}).get("body")
               or payload.get("body") or "")


def _note_self_dispatch_reason(repo_key: str, event_type: str, payload: dict,
                               bot_usernames) -> str:
    if event_type != "note_hook_pr" or not isinstance(payload, dict):
        return ""
    if "<!-- grape-auto-comment -->" in _comment_note_text(payload):
        return "system_auto_comment"
    try:
        _author = extract_comment_author(payload)
        if _author:
            _bots = {str(u) for u in (bot_usernames or []) if u}
            if not _bots:
                from src.domains.mgmt.public import get_all_bot_usernames
                _bots = {str(u) for u in (get_all_bot_usernames() or []) if u}
            if _author in _bots:
                return f"bot_self_comment:{_author}"
        _role = detect_agent_self_comment(payload)
        if _role:
            return f"agent_self_comment_prefix:{_role}"
    except Exception as e:
        log.warning(f"Pipeline: note self-dispatch author check failed (allow): {e}")
    try:
        from src.kernel.repo_key import parse_repo_key
        from src.kernel.outbound_ledger import extract_event_content_id, is_our_outbound
        _provider = parse_repo_key(repo_key)[0] if repo_key else ""
        _cid = extract_event_content_id(_provider, payload)
        if _cid and is_our_outbound(_provider, repo_key, "issue_comment", _cid):
            return "outbound_ledger_hit"
    except Exception as e:
        log.warning(f"Pipeline: note self-dispatch ledger check failed (allow): {e}")
    return ""


def _get_issue_creator(repo_key: str, issue_number: str) -> str:
    num = str(issue_number or "").strip().lstrip("#")
    if not repo_key or not is_native_issue_ident(num):
        return ""
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT created_by FROM issue WHERE repo_key=? AND issue_number=? "
                "ORDER BY id LIMIT 1", (repo_key, num))
            row = c.fetchone()
        return (row[0] or "").strip() if row else ""
    except Exception as e:
        log.warning(f"resolve issue creator failed repo={repo_key} issue=#{num}: {e}")
        return ""


def get_issue_owner_id(repo_key: str, issue_number: str) -> str:
    return _get_issue_owner_id(repo_key, issue_number)


def _get_issue_owner_id(repo_key: str, issue_number: str) -> str:
    num = str(issue_number or "").strip().lstrip("#")
    if not repo_key or not is_native_issue_ident(num):
        return ""
    try:
        from src.domains.runtime.public import read_one_any

        row = read_one_any("issue_owner_context_row", (repo_key, num))
        uid = str((row[0] if row else "") or "").strip()
        org_id = str((row[1] if row and len(row) > 1 else "") or "").strip()
        if not uid or uid.lower() in ("0", "none", "null") or not org_id:
            return ""
        from src.domains.mgmt.public import get_org_is_personal

        if get_org_is_personal(org_id):
            return ""
        return uid
    except Exception as e:
        log.warning(f"resolve issue owner id failed repo={repo_key} issue=#{num}: {e}")
        return ""


def _scene_user_id(repo_key: str, issue_id: str, actor: str = "", scene_id: str = ""):
    _owner_uid = _get_issue_owner_id(repo_key, issue_id)
    if _owner_uid:
        return _owner_uid
    _uid = 0
    try:
        from src.domains.runtime.engine.engine_select import _repo_user_id

        _uid = _repo_user_id(repo_key, issue_creator=actor) or 0
    except Exception:
        _uid = 0
    try:
        from src.kernel.user_ids import has_user_id
        if has_user_id(_uid):
            return _uid
    except Exception:
        if _uid:
            return _uid
    try:
        from src.domains.runtime.scene_owner_uid import resolve_scene_owner_uid

        _scene_uid = resolve_scene_owner_uid(repo_key, scene_id, candidates=(actor,))
        if _scene_uid:
            log.info(f"Pipeline: scene owner fallback hit -> uid={_scene_uid} "
                     f"scene={scene_id or '-'} issue={issue_id or '-'} (Issue #4486)")
            return _scene_uid
    except Exception as e:
        log.debug(f"pipeline: scene owner fallback failed repo={repo_key} scene={scene_id}: {e}")
    return 0


def _resolve_account_chain(candidates: list, repo_key: str, issue_number: str,
                           event_type: str = "", repository: str = "",
                           fallback: str = "", extra: dict = None,
                           allow_owner_fallback: bool = False,
                           alert: bool = True) -> str:
    from src.domains.runtime.pipeline.account_env import owner_account_for_repo

    rejected = []
    account = ""
    for name, raw in candidates:
        value = _normalize_account(raw)
        if value:
            account = value
            break
        if str(raw or "").strip():
            rejected.append(name)

    if not account:
        account = _normalize_account(_get_issue_creator(repo_key, issue_number))

    owner_fallback_used = False
    if not account and allow_owner_fallback:
        account = owner_account_for_repo(repo_key)
        owner_fallback_used = bool(account)

    _extra = extra or {}
    if not alert:
        return account
    if rejected:
        _log_account_alert(
            "ACCOUNT_INVALID",
            event_type=event_type or "unknown",
            issue_number=issue_number,
            repository=repository,
            repo_key=repo_key,
            rejected=rejected,
            resolved=bool(account),
            **_extra,
        )
    if owner_fallback_used:
        _log_account_alert(
            "ACCOUNT_OWNER_FALLBACK",
            level="info",
            event_type=event_type or "unknown",
            issue_number=issue_number,
            repository=repository,
            repo_key=repo_key,
            account_source="repo_owner",
            **_extra,
        )
    if not account:
        _log_account_alert(
            "ACCOUNT_MISSING",
            event_type=event_type or "unknown",
            issue_number=issue_number,
            repository=repository,
            repo_key=repo_key,
            fallback=(fallback + "->repo_owner") if allow_owner_fallback else fallback,
            owner_fallback=allow_owner_fallback,
            **_extra,
        )
    return account


def resolve_actor_account(evt: dict, repo_key: str = "",
                          allow_owner_fallback: bool | None = None) -> str:
    if not isinstance(evt, dict):
        evt = {}
    payload = evt.get("payload") if isinstance(evt.get("payload"), dict) else {}
    event_type = str(evt.get("type") or evt.get("event_type") or "")
    if allow_owner_fallback is None:
        allow_owner_fallback = event_type.strip().lower().startswith("autopilot")
    issue_number = str(
        payload.get("issue_number")
        or evt.get("issue_id")
        or evt.get("issue_number")
        or ""
    ).strip().lstrip("#")
    if event_type == "a2a_event":
        candidates = [("payload.account", payload.get("account")),
                      ("actor", evt.get("actor"))]
        fallback = "payload.account->actor->issue_creator"
    else:
        candidates = [("actor", evt.get("actor")),
                      ("payload.account", payload.get("account"))]
        fallback = "actor->payload.account->issue_creator"

    return _resolve_account_chain(
        candidates, repo_key, issue_number,
        event_type=event_type, repository=evt.get("repository", ""),
        fallback=fallback, allow_owner_fallback=allow_owner_fallback,
    )


def event_type_from_evt(evt: dict) -> str:
    if not isinstance(evt, dict):
        return ""
    return str(evt.get("type") or evt.get("event_type") or "").strip()


def resolve_dispatch_event_type(evt: dict, seq=None, agent_type: str = "") -> str:
    """派发侧真实事件类型（Issue #6851）：evt → events 行 → 内在来源兜底。

    direct 与 worker（入队/重派）共用的唯一取值口径。evt 缺 ``type``/``event_type``
    时按 ``seq`` 回查 events 行；chat 任务无事件行，按其内在来源回填 ``chat``，避免
    DEVOPS_EVENT_TYPE 落空让运行侧反推入口、误判身份。解析不到返回空串，交由
    executor 契约告警暴露，绝不臆造其它事件类型。

    与运行侧 ``executor._resolve_event_type`` 的分叉：派发侧在**建任务之前**能确认
    chat 任务的确无事件行，故可按其内在来源回填 ``chat``；运行侧只面对已建任务，
    无法区分「chat 且快照丢了 chat」与「非 chat 任务丢了值」，故不做该兜底。
    """
    _et = event_type_from_evt(evt)
    if _et:
        return _et
    if seq:
        try:
            from src.domains.runtime.event_store import event_type_for_seq
            _et = str(event_type_for_seq(seq) or "").strip()
        except Exception as e:  # noqa: BLE001 - 查询失败只降级，不阻断派发
            log.warning(f"resolve_dispatch_event_type: events lookup failed seq={seq}: {e}")
        if _et:
            return _et
    if str(agent_type or "").strip().lower() == "chat":
        return "chat"
    return ""


def _a2a_actor_for(evt: dict, issue_id: str, repo_key: str) -> str:
    payload = evt.get("payload") if isinstance(evt.get("payload"), dict) else {}
    return resolve_actor_account(
        {"type": "a2a_event", "actor": evt.get("actor", ""),
         "issue_id": issue_id, "payload": payload},
        repo_key,
    )


def _payload_with_account(payload, account: str) -> dict:
    out = dict(payload) if isinstance(payload, dict) else {}
    out["account"] = account
    return out


def _get_task_repo_token(repo_key: str) -> str:
    if not repo_key:
        return ""
    try:
        from src.kernel.token_resolver import TokenResolver
        from src.domains.mgmt.public import create_provider_from_repo_key
        provider = create_provider_from_repo_key(repo_key)
        result = TokenResolver(provider).resolve(repo_key)
        if result.token and result.level != "user":
            return result.token
        return ""
    except Exception as e:
        log.warning(f"_get_task_repo_token: resolve failed: {e}")
        return ""


def check_running_task(repo_key: str, issue_id: str) -> bool:
    if not repo_key or not issue_id:
        if not repo_key:
            return False
        return _check_session_active(repo_key)
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT 1 FROM agent_tasks WHERE repo_key=? AND issue_id=? "
                "AND status IN ('running','dispatched','queued') LIMIT 1",
                (repo_key, issue_id)
            )
            if c.fetchone():
                return True
        return _check_session_active(repo_key)
    except Exception as e:
        log.warning(f"check_running_task: query failed: {e}")
        return False


def _check_session_active(repo_key: str) -> bool:
    import time as _time
    _cutoff = _time.strftime("%Y-%m-%d %H:%M:%S", _time.gmtime(_time.time() - 60))
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT 1 FROM devops_agent_session WHERE repo_key=? "
                "AND status='active' AND last_active_at > ? LIMIT 1",
                (repo_key, _cutoff)
            )
            return c.fetchone() is not None
    except Exception:
        return False


def check_developer_command(note_content: str) -> bool:
    return bool(parse_developer_command(note_content))


_DEVELOPER_COMMAND_TRACES = {
    "confirm_done": "已识别为 /done 指令并执行：本 Issue 进入完成态。"
                    "如为误判，请在本 Issue 评论说明，我们会重新打开。",
    "cancel_task": "已识别为 /cancel 指令并执行：本 Issue 的任务已取消。",
    "cancel_task_noop": "已识别为 /cancel 指令：本 Issue 当前无需取消。",
    "resume_task": "已识别为 /resume 指令并执行：本 Issue 的任务已恢复。",
    "resume_task_noop": "已识别为 /resume 指令：本 Issue 当前不处于可恢复状态。",
    "resume_task_dispatch_failed": "已识别为 /resume 指令：本 Issue 已恢复，但续派失败，请检查流水线。",
}


def _trace_developer_command(repo_key: str, issue_number, trace_key: str) -> bool:
    body = _DEVELOPER_COMMAND_TRACES.get(trace_key)
    if not body:
        return False
    try:
        from src.kernel.repo_key import from_repo_key
        _post_issue_comment_ledgered(
            from_repo_key(repo_key), issue_number, body, "", repo_key=repo_key)
        return True
    except Exception as e:
        log.warning(f"Pipeline: developer command trace comment failed: {e}")
        return False


def _handle_issue_comment_developer_command(state) -> bool:
    if not is_native_issue_ident(state._issue_num):
        return False
    bot_usernames = set(state._bot_usernames_early or ())
    if not bot_usernames:
        _resolved_bot = _resolve_bot_username(state.repo_key)
        if _resolved_bot:
            bot_usernames.add(_resolved_bot)
    command = parse_developer_command(state._note, bot_usernames=bot_usernames)
    if not command:
        return False
    try:
        from src.domains.runtime.issues_center import _get_issue_title
        issue_title = _get_issue_title(
            state.repo_key, native_issue_number(state._issue_num)) or ""
    except Exception as e:
        log.warning(f"Pipeline: issue title resolve failed for command check: {e}")
        issue_title = ""
    if is_report_comment(state._note, issue_title):
        command = parse_developer_command(
            state._note, bot_usernames=bot_usernames, require_mention=True)
        if not command:
            log.info(f"Pipeline: issue #{state._issue_num} report comment exempt from "
                     f"developer command parsing")
            return False
    action = command_action(command)
    state._dev_cmd = command
    state._dev_action = action
    if not action:
        return False
    issue_number = native_issue_number(state._issue_num)
    state._issue_num_int = issue_number
    from src.domains.runtime.event_store import append_skipped_event
    if action == "confirm_done":
        from src.domains.runtime.issues_center import CONFIRMABLE_ISSUE_STATUSES, confirm_issue_done
        _trace_developer_command(state.repo_key, issue_number, "confirm_done")
        confirm_issue_done(state.repo_key, issue_number, confirmed_by="issue_comment",
                           extra_statuses=CONFIRMABLE_ISSUE_STATUSES,
                           skip_stage_if_no_change=True)
        log.info(f"Issue #{state._issue_num} confirmed done via issue comment")
        append_skipped_event(state.repo_key, state.event_type, "user_confirm_done",
                             issue_id=f"#{issue_number}")
        return True
    if action == "cancel_task":
        from src.domains.runtime.issues_center import cancel_issue_task
        affected = cancel_issue_task(state.repo_key, issue_number)
        _trace_developer_command(state.repo_key, issue_number,
                                 "cancel_task" if affected else "cancel_task_noop")
        log.info(f"Issue #{state._issue_num} cancelled via issue comment: affected={affected}")
        append_skipped_event(state.repo_key, state.event_type, "user_cancel",
                             issue_id=f"#{issue_number}")
        return True
    if action == "resume_task":
        from src.domains.runtime.issue_resume import issue_resume_core
        resumed = issue_resume_core(state.repo_key, issue_number)
        log.info(f"Issue #{state._issue_num} resume via issue comment: "
                 f"affected={resumed.get('affected')} "
                 f"stage={resumed.get('resume_stage') or '-'} "
                 f"dispatch={resumed.get('dispatch')} replayed={resumed.get('replayed')}")
        if resumed.get("affected"):
            if resumed.get("dispatch") == "failed":
                trace_key = "resume_task_dispatch_failed"
                reason = "user_resume_dispatch_failed"
            else:
                trace_key = "resume_task"
                reason = "user_resume"
        else:
            trace_key = "resume_task_noop"
            reason = "user_resume_noop"
        _trace_developer_command(state.repo_key, issue_number, trace_key)
        append_skipped_event(state.repo_key, state.event_type, reason,
                             issue_id=f"#{issue_number}")
        return True
    return False


def _is_path_b_self_loop(repo_key: str, actor: str, event_type: str, issue_id: str) -> bool:
    if not actor or not repo_key:
        return False
    if event_type not in SELF_LOOP_EVENT_TYPES:
        return False
    try:
        from src.kernel.token_resolver import TokenResolver
        from src.domains.mgmt.public import create_provider_from_repo_key
        _provider = create_provider_from_repo_key(repo_key)
        _config_result = TokenResolver(_provider).resolve_config_level(repo_key)
        if _config_result.level != "user":
            return False
    except Exception:
        return False
    from src.domains.mgmt.public import get_host_vcs_username
    host_vcs_username = get_host_vcs_username(repo_key)
    if not host_vcs_username:
        return False
    if actor != host_vcs_username:
        return False
    return check_running_task(repo_key, issue_id)


_BOT_OPEN_RECOMMEND_LIMIT = 5
_BOT_OPEN_RECOMMEND_WINDOW_SECONDS = 60.0
_BOT_OPEN_RECOMMEND_WINDOWS: dict = {}


class BotOpenRateLimited(Exception):

    def __init__(self, repo_key: str, retry_after: float, issue_id: str = ""):
        self.repo_key = repo_key
        self.retry_after = float(retry_after)
        self.issue_id = issue_id or ""
        super().__init__(
            f"bot open recommend rate limited (repo={repo_key}, "
            f"retry_after={self.retry_after:.1f}s)")


def _bot_open_recommend_rate_limited(repo_key: str) -> bool:
    import time as _time
    _now = _time.monotonic()
    _window = [t for t in (_BOT_OPEN_RECOMMEND_WINDOWS.get(repo_key) or [])
               if _now - t < _BOT_OPEN_RECOMMEND_WINDOW_SECONDS]
    if len(_window) >= _BOT_OPEN_RECOMMEND_LIMIT:
        _BOT_OPEN_RECOMMEND_WINDOWS[repo_key] = _window
        return True
    _window.append(_now)
    _BOT_OPEN_RECOMMEND_WINDOWS[repo_key] = _window
    return False


def _bot_open_recommend_retry_after(repo_key: str) -> float:
    _now = time.monotonic()
    _window = sorted(t for t in (_BOT_OPEN_RECOMMEND_WINDOWS.get(repo_key) or [])
                     if _now - t < _BOT_OPEN_RECOMMEND_WINDOW_SECONDS)
    if len(_window) < _BOT_OPEN_RECOMMEND_LIMIT:
        return 0.0
    _idx = len(_window) - _BOT_OPEN_RECOMMEND_LIMIT
    _wait = _BOT_OPEN_RECOMMEND_WINDOW_SECONDS - (_now - _window[_idx])
    return max(0.0, _wait) + 0.5


def _fail_scene_all_offline(seq: int, scene_id: str, agent_type: str, context: str = "",
                            repo_key: str = ""):
    _ctx = context or "Pipeline"
    log.warning(f"{_ctx}: scene={scene_id} {agent_type} engines all offline, skip (Issue #259)")
    _reason = ""
    try:
        from src.domains.runtime.engine.dispatch_decision import (
            scene_dispatch_failure_detail, format_dispatch_failure_reason)
        _detail = scene_dispatch_failure_detail(
            scene_id, agent_type, repo_key=repo_key or "")
        _reason = format_dispatch_failure_reason(_detail)
    except Exception as _e:
        log.warning(f"_fail_scene_all_offline: dispatch detail failed: {_e}")
    if not _reason:
        _engine_names = []
        try:
            from src.domains.mgmt.pipeline_config import get_scene_engine_ids
            _eids = get_scene_engine_ids(scene_id, agent_type, repo_key=repo_key) or []
            if _eids:
                from src.domains.runtime.engine.engine_select import engine_name as _en
                _seen = set()
                for _eid in _eids:
                    _nm = _en(int(_eid))
                    if _nm and _nm not in _seen:
                        _seen.add(_nm)
                        _engine_names.append(_nm)
        except Exception as _e:
            log.warning(f"_fail_scene_all_offline: engine name lookup failed: {_e}")
        if _engine_names:
            _reason = (f"绑定的 {len(_engine_names)} 台引擎（{', '.join(_engine_names)}）全部离线，"
                       f"任务无法派发（scene={scene_id}, agent={agent_type}）")
        else:
            _reason = f"场景绑定的引擎全部离线，任务无法派发（scene={scene_id}, agent={agent_type}）"
    _fail_event(seq, _reason)

def _scene_node_by_tag(nodes: list, tag: str):
    return next((n for n in nodes if n.get("tag") == tag and n.get("enabled", True)), None)


def _scene_qa_skill(repo_key: str, scene_id: str, matches: list) -> str:
    for m in matches:
        if m[0] == scene_id and m[1]:
            return m[1]
    try:
        import json as _json
        _nodes_json = _scene_cache.scene_nodes_any(repo_key, scene_id)
        if _nodes_json is not None:
            nodes = _json.loads(_nodes_json or "[]")
            qa_node = _scene_node_by_tag(nodes, "qa")
            if qa_node:
                return qa_node.get("skill", "") or _node_soul_key(qa_node)
    except Exception as e:
        log.debug(f"pipeline: scene qa node lookup failed repo={repo_key} scene={scene_id}: {e}")
    return ""


def _filter_pr_sub_matches(matches: list, issue_scene_id: str, bound_issue: bool = False,
                           issue_qa_skill: str = "") -> list:
    if bound_issue and issue_scene_id:
        matches = [m for m in matches if m[0] != issue_scene_id]
    if bound_issue and issue_qa_skill:
        matches = [m for m in matches if m[1] != issue_qa_skill]
    seen_skills = set()
    deduped = []
    for m in matches:
        if m[1] not in seen_skills:
            seen_skills.add(m[1])
            deduped.append(m)
    return deduped


TARGET_SCENE_UNRESOLVED_REASON = "target_scene_unresolved"
_TARGET_SCENE_REQUIRED_SKILL_MARKERS = ("scene-regression",)


def _pr_changed_paths_from_evt(evt: dict) -> list:
    if not isinstance(evt, dict):
        return []
    cached = evt.get("_pr_diff_files")
    if isinstance(cached, list) and cached:
        return [str(p) for p in cached if p]
    payload = evt.get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            payload = {}
    if not isinstance(payload, dict):
        return []
    try:
        from src.domains.runtime.vcs.event_types import normalize_files
        files = normalize_files(payload)
    except Exception as e:
        log.warning(f"Pipeline #5984: normalize PR files failed: {e}")
        return []
    paths = []
    for bucket in ("added", "modified", "deleted"):
        for item in files.get(bucket) or []:
            p = item.get("path") if isinstance(item, dict) else item
            if p and p not in paths:
                paths.append(str(p))
    return paths


def _fetch_pr_changed_paths(repo_key: str, evt: dict) -> list:
    cached = evt.get("_pr_diff_files")
    if isinstance(cached, list) and cached:
        return [str(p) for p in cached if p]
    try:
        payload = evt.get("payload") or {}
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            return []
        pr_num = _pr_num_for_evt(evt)
        if not pr_num:
            return []
        from src.domains.runtime.vcs.event_types import normalize_files, has_file_changes
        from src.domains.runtime.vcs.files_enrich import fetch_files_via_api
        token = _get_repo_api_token(repo_key)
        raw = fetch_files_via_api(evt.get("source") or "", payload, repo_key, token,
                                  pr_number=pr_num)
        files = normalize_files(raw)
        if not has_file_changes(files):
            return []
        paths = []
        for bucket in ("added", "modified", "deleted"):
            for item in files.get(bucket) or []:
                p = item.get("path") if isinstance(item, dict) else item
                if p and p not in paths:
                    paths.append(str(p))
        evt["_pr_diff_files"] = paths
        return paths
    except Exception as e:
        log.warning(f"Pipeline #5984: fetch PR files failed repo={repo_key}: {e}")
        return []


def _scene_bound_skills(scene: dict) -> set:
    skills = set()
    for node in (scene or {}).get("nodes") or []:
        if not isinstance(node, dict):
            continue
        skill = str(node.get("skill") or "").strip()
        if skill:
            skills.add(skill)
    return skills


def _skills_from_changed_paths(paths: list, known_skills: set) -> set:
    matched = set()
    known = {s for s in (known_skills or set()) if s}
    for raw in paths or []:
        p = str(raw or "").replace("\\", "/").strip("/")
        if not p:
            continue
        segs = [s for s in p.split("/") if s]
        if "skills" in segs:
            segs = segs[segs.index("skills") + 1:]
        for skill in known:
            if skill in segs:
                matched.add(skill)
    return matched


def _target_scene_required(repo_key: str, sub_scene_id: str, qa_skill: str = "",
                           opts: dict = None) -> bool:
    if any(m in str(qa_skill or "").lower() for m in _TARGET_SCENE_REQUIRED_SKILL_MARKERS):
        return True
    if opts is None:
        try:
            from src.api.session_store import get_scene_advanced_options
            opts = get_scene_advanced_options(repo_key, sub_scene_id) or {}
        except Exception:
            opts = {}
    if str(opts.get("require_target_scene", "") or "").lower() in ("1", "true", "yes"):
        return True
    return False


def _record_target_scene_unresolved(repo_key: str, evt: dict, sub_scene_id: str,
                                    detail: str) -> None:
    try:
        from src.domains.runtime.event_store import append_skipped_event
        event_type = str((evt or {}).get("type") or (evt or {}).get("event_type") or "a2a_event")
        issue_id = str((evt or {}).get("issue_id") or "")
        append_skipped_event(
            repo_key, event_type, TARGET_SCENE_UNRESOLVED_REASON,
            detail=f"missing variable TARGET_SCENE_ID; subscription scene={sub_scene_id}; "
                   f"required: advanced_options.target_scene_id or a PR whose changed skill "
                   f"is bound by exactly one repo scene; {detail}",
            issue_id=issue_id,
        )
    except Exception as e:
        log.warning(f"Pipeline #5984: record target_scene_unresolved failed: {e}")
    log.warning(f"Pipeline #5984: target scene unresolved repo={repo_key} "
                f"scene={sub_scene_id}: {detail}")


def _resolve_pr_target_scene(repo_key: str, evt: dict, sub_scene_id: str,
                             qa_skill: str = "") -> tuple:
    if not repo_key or not sub_scene_id:
        return "", ""
    try:
        from src.api.session_store import get_scene_advanced_options
        opts = get_scene_advanced_options(repo_key, sub_scene_id) or {}
    except Exception as e:
        log.warning(f"Pipeline #5984: read scene advanced_options failed: {e}")
        opts = {}

    explicit_id = str(opts.get("target_scene_id", "") or "").strip()
    required = _target_scene_required(repo_key, sub_scene_id, qa_skill, opts=opts)
    if not required and not explicit_id:
        return "", ""
    if explicit_id:
        try:
            from src.domains.mgmt import public as _mgmt
            active = _mgmt.scene_id_exists_any(explicit_id, repo_key)
        except Exception as e:
            log.warning(f"Pipeline #5984: validate target_scene_id failed: {e}")
            active = ""
        if not active:
            _record_target_scene_unresolved(
                repo_key, evt, sub_scene_id,
                f"explicit target_scene_id={explicit_id} not found or not active in repo")
            return "", ""
        name = str(opts.get("target_scene", "") or "").strip()
        if not name:
            try:
                from src.domains.mgmt import public as _mgmt
                scene = _mgmt.scene_by_id(explicit_id, repo_key=repo_key) or {}
                name = scene.get("display_name") or scene.get("name") or explicit_id
            except Exception:
                name = explicit_id
        return explicit_id, name

    paths = _pr_changed_paths_from_evt(evt)
    if not paths and required:
        paths = _fetch_pr_changed_paths(repo_key, evt)
    if not paths:
        if required:
            _record_target_scene_unresolved(
                repo_key, evt, sub_scene_id,
                "PR changed file list unavailable; cannot reverse-lookup bound scenes")
        return "", ""

    try:
        from src.domains.mgmt import public as _mgmt
        scenes = _mgmt.scene_list(repo_key=repo_key) or []
    except Exception as e:
        log.warning(f"Pipeline #5984: list repo scenes failed: {e}")
        scenes = []

    known_skills = set()
    for scene in scenes:
        known_skills.update(_scene_bound_skills(scene))
    changed_skills = _skills_from_changed_paths(paths, known_skills)
    if not changed_skills:
        _record_target_scene_unresolved(
            repo_key, evt, sub_scene_id,
            f"changed files map to no scene-bound skill; changed_paths={paths[:20]}")
        return "", ""

    candidates = []
    for scene in scenes:
        if _scene_bound_skills(scene) & changed_skills:
            sid = str(scene.get("id") or scene.get("scene_id") or "").strip()
            if sid:
                candidates.append((sid, scene.get("display_name") or scene.get("name") or sid))
    unique = {}
    for sid, name in candidates:
        unique[sid] = name
    if len(unique) != 1:
        _record_target_scene_unresolved(
            repo_key, evt, sub_scene_id,
            f"changed_skills={sorted(changed_skills)} candidates={sorted(unique)}; "
            f"unique target scene required")
        return "", ""
    sid, name = next(iter(unique.items()))
    return sid, name


def _match_pr_subscription(repo_key: str, evt: dict, event_type: str, pr_branch: str) -> list:
    if not pr_branch:
        return []
    try:
        rows = _scene_cache.list_pr_subscription_scenes_any(repo_key)
        matches = []
        for scene_id, nodes_json, adv_opts_json in rows:
            import json as _json
            try:
                adv_opts = _json.loads(adv_opts_json or "{}")
            except Exception:
                adv_opts = {}
            work_branch = adv_opts.get("work_branch", "main") or "main"
            if work_branch != pr_branch:
                continue
            nodes = json.loads(nodes_json or "[]")
            qa_node = _scene_node_by_tag(nodes, "qa")
            _qa_skill = (str(qa_node.get("skill") or "").strip()
                         if qa_node else "")
            if not _qa_skill:
                _qa_skill = _node_soul_key(qa_node) if qa_node else ""
            if not qa_node or not _qa_skill:
                continue
            sre_node = _scene_node_by_tag(nodes, "sre")
            sre_skill = sre_node.get("skill", "") if sre_node else ""
            sre_engine_ids = sre_node.get("engine_runtime_ids", []) if sre_node else []
            matches.append((
                scene_id, _qa_skill, qa_node.get("engine_runtime_ids", []),
                sre_skill, sre_engine_ids
            ))
        return matches
    except Exception as e:
        log.warning(f"Pipeline: PR subscription match failed: {e}")
        return []


PR_REVIEW_DEDUPE_KEY_FIELD = "_pr_review_dedupe_keys"
PR_REVIEW_CLAIM_TOKEN_FIELD = "_pr_review_dedupe_claim_token"
PR_REVIEW_SKIP_REASON = "duplicate_pr_head"
PR_REVIEW_REUSE_REASON = "reuse_pr_report"
_PR_REVIEW_DEDUPE_QUERY_LIMIT = 200
_PR_REVIEW_DEDUPE_HIT_STATUS = ("pending", "queued", "dispatched", "running", "completed")


def _pr_review_dedupe_window_seconds() -> int:
    raw = (os.environ.get("PR_REVIEW_DEDUPE_WINDOW_SECONDS") or "").strip()
    val = 600
    if raw:
        try:
            val = int(raw)
        except ValueError:
            log.warning(f"invalid PR_REVIEW_DEDUPE_WINDOW_SECONDS {raw!r}, fallback to 600")
            val = 600
    if val < 300:
        log.warning(f"PR_REVIEW_DEDUPE_WINDOW_SECONDS {val} below floor, clamped to 300")
        return 300
    if val > 600:
        log.warning(f"PR_REVIEW_DEDUPE_WINDOW_SECONDS {val} above ceiling, clamped to 600")
        return 600
    return val


def _head_sha_slots(payload: dict):
    for container_name in ("pull_request", "merge_request"):
        pr_obj = payload.get(container_name)
        if not isinstance(pr_obj, dict):
            continue
        head = pr_obj.get("head")
        if isinstance(head, dict):
            yield head, ("sha",), (head, "ref")
        ref_target = ((pr_obj, "source_branch")
                      if container_name == "merge_request" else None)
        yield pr_obj, ("sha",), ref_target
    obj = payload.get("object_attributes")
    if isinstance(obj, dict):
        last = obj.get("last_commit")
        if isinstance(last, dict):
            yield last, ("id", "sha"), (obj, "source_branch")
        yield obj, ("sha",), (obj, "source_branch")
    commits = payload.get("commits")
    if isinstance(commits, list) and commits:
        last = commits[-1]
        if isinstance(last, dict):
            yield last, ("id", "sha"), None


def resolve_pr_head_sha(evt: dict) -> str:
    cached = str(evt.get("_pr_sub_head_sha", "") or "").strip()
    if cached:
        return cached
    payload = evt.get("payload", {}) or {}
    if not isinstance(payload, dict):
        return ""
    sha = ""
    for container, keys, _ref in _head_sha_slots(payload):
        for key in keys:
            value = str(container.get(key) or "").strip()
            if value:
                sha = value
                break
        if sha:
            break
    if sha:
        evt["_pr_sub_head_sha"] = sha
    return sha


def resolve_pr_head_ref(evt: dict) -> str:
    payload = evt.get("payload", {}) or {}
    from src.kernel.pr_scope import source_branch_from_payload
    return source_branch_from_payload(payload)


def _overwrite_event_head_sha(payload: dict, sha: str, ref: str = "") -> None:
    for container, keys, ref_target in _head_sha_slots(payload):
        for key in keys:
            if not str(container.get(key) or "").strip():
                continue
            container[key] = sha
            if ref and ref_target:
                ref_obj, ref_key = ref_target
                ref_obj[ref_key] = ref


def _reconcile_pr_subscription_head(repo_key: str, evt: dict, event_type: str,
                                    force: bool = False) -> None:
    try:
        payload = evt.get("payload")
        if not isinstance(payload, dict):
            return
        is_pr_event = event_type in PR_EVENT_TYPES or (
            force and _is_pr_entity_event(event_type, payload))
        if not is_pr_event or event_type == "pull_request_merged":
            return
        cached_sha = str(evt.get("_pr_sub_head_sha") or "").strip()
        if cached_sha and str(evt.get("_pr_sub_head_sha_source") or "").strip() \
                == DELIVERY_SHA_SOURCE_API:
            return
        pr_number, _ = _extract_pr_number(evt, payload, event_type)
        if not pr_number:
            return
        recorded = resolve_pr_head_sha(evt)
        head_ref = resolve_pr_head_ref(evt)
        from src.domains.runtime.vcs.pr_resync import resolve_pr_subscription_head
        result = resolve_pr_subscription_head(repo_key, pr_number, recorded, head_ref)
        sha = str(result.get("sha") or "").strip()
        source = str(result.get("source") or "").strip()
        if not sha and not recorded:
            return
        payload["head_sha_source"] = source
        if result.get("live"):
            evt["_pr_sub_head_sha"] = sha
            evt["_pr_sub_head_sha_source"] = source
            if result.get("ref"):
                evt["_pr_sub_head_ref"] = result["ref"]
            _overwrite_event_head_sha(payload, sha, str(result.get("ref") or ""))
            payload["_review_head_sha"] = sha
            stale = result.get("stale") or {}
            if stale:
                payload["head_stale"] = True
                payload["head_stale_reason"] = stale.get("head_stale_reason") or ""
                payload["recorded_head_sha"] = stale.get("recorded_head_sha") or ""
                payload["remote_head_sha"] = stale.get("remote_head_sha") or ""
                log.info(f"Pipeline: PR #{pr_number} subscription head drift corrected "
                         f"payload={recorded[:12] or '-'} live={sha[:12]} "
                         f"reason={payload['head_stale_reason']} repo={repo_key}")
        else:
            evt["_pr_sub_head_sha_source"] = source
            log.warning(f"Pipeline: PR #{pr_number} subscription live head unresolved "
                        f"({source}); keep payload head {recorded[:12] or '-'} as narrative")
    except Exception as _e:
        log.warning(f"Pipeline: PR subscription head reconcile failed "
                    f"(repo={repo_key}, type={event_type}): {_e}")


def _pr_review_dedupe_key(repo_key: str, pr_number, head_sha: str, qa_skill: str,
                          target_branch: str = "") -> str:
    return f"prrev:{repo_key}|{pr_number}|{head_sha}|{target_branch}|{qa_skill}"


def _query_pr_review_dedupe_rows(repo_key: str, dedupe_key: str,
                                 window_seconds: int) -> list:
    if not dedupe_key or window_seconds <= 0:
        return []
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    from src.domains.runtime.event_store import _pr_review_dedupe_hash
    cutoff = (_dt.now(_tz.utc) - _td(seconds=window_seconds)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT k.event_seq, e.status, k.created_at, k.claim_token "
                "FROM grape_t_pr_review_dedupe_keys k "
                "LEFT JOIN events e ON e.seq = k.event_seq "
                "WHERE k.repo_key=? AND k.dedupe_hash=? AND k.created_at >= ? "
                "ORDER BY k.event_seq DESC LIMIT ?",
                (repo_key, _pr_review_dedupe_hash(dedupe_key), cutoff,
                 _PR_REVIEW_DEDUPE_QUERY_LIMIT))
            rows = c.fetchall()
    except Exception as _e:
        log.warning(f"Pipeline: PR review dedupe query failed (allow-through): {_e}")
        return []
    return [{"seq": seq, "status": str(status or "").strip(),
             "created_at": created_at, "claim_token": str(token or "")}
            for seq, status, created_at, token in rows or []]


def _record_pr_review_skip(repo_key: str, event_type: str, pr_number, dedupe_key: str, hit: dict):
    _seq = int((hit or {}).get("seq") or 0)
    _status = str((hit or {}).get("status") or "") or "in_flight"
    reason = PR_REVIEW_REUSE_REASON if _status == "completed" else PR_REVIEW_SKIP_REASON
    report_id = str(_seq) if _seq > 0 else "unknown"
    if _seq > 0:
        try:
            with db_lock:
                c = _rt_db.cursor()
                c.execute("SELECT id FROM agent_tasks WHERE repo_key=? AND event_seq=? "
                          "ORDER BY id DESC LIMIT 1", (repo_key, _seq))
                _row = c.fetchone()
                if _row and _row[0]:
                    report_id = _row[0]
        except Exception as e:
            log.debug(f"pipeline: dedupe report id lookup failed repo={repo_key} seq={_seq}: {e}")
    detail = (f"key={dedupe_key} reason={reason} existing_task_seq={_seq} "
              f"report_id={report_id} status={_status}")
    try:
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(repo_key, event_type, reason, detail,
                             issue_id=f"#pr_{pr_number}" if pr_number else "")
    except Exception as _e:
        log.warning(f"Pipeline: PR review dedupe skip record failed: {_e}")
    log.info(f"Pipeline: PR review dedupe skip — {detail}")


def _gate_pr_review_matches(repo_key: str, evt: dict, event_type: str, matches: list) -> list:
    if not matches:
        return matches
    try:
        _reconcile_pr_subscription_head(repo_key, evt, event_type)
        head_sha = resolve_pr_head_sha(evt)
        if not head_sha:
            return matches
        payload = evt.get("payload")
        if not isinstance(payload, dict):
            return matches
        pr_obj = payload.get("pull_request", {}) or payload.get("merge_request", {}) or {}
        obj_attrs = payload.get("object_attributes", {}) or {}
        pr_number = pr_obj.get("number", pr_obj.get("iid", "")) or obj_attrs.get("iid", "")
        if not pr_number:
            return matches
        target_branch = resolve_pr_target_branch(evt)
        window = _pr_review_dedupe_window_seconds()
        if window <= 0:
            return matches
        from src.domains.runtime.event_store import claim_pr_review_dedupe_guard
        claim_token = str(evt.get("_pr_review_dedupe_claim_token") or "")
        if not claim_token:
            claim_token = uuid.uuid4().hex
            evt["_pr_review_dedupe_claim_token"] = claim_token
        _skipped_once = evt.get("_pr_review_dedupe_skipped")
        if not isinstance(_skipped_once, list):
            _skipped_once = []
            evt["_pr_review_dedupe_skipped"] = _skipped_once
        allowed = []
        for m in matches:
            qa_skill = str(m[1] or "").strip()
            if not qa_skill:
                allowed.append(m)
                continue
            key = _pr_review_dedupe_key(repo_key, pr_number, head_sha, qa_skill, target_branch)
            rows = _query_pr_review_dedupe_rows(repo_key, key, window)
            hit = next((r for r in rows if r["status"] in _PR_REVIEW_DEDUPE_HIT_STATUS), None)
            if hit:
                if key not in _skipped_once:
                    _skipped_once.append(key)
                    _record_pr_review_skip(repo_key, event_type, pr_number, key, hit)
                continue
            expected_token = rows[0].get("claim_token") or "" if rows else ""
            claim = claim_pr_review_dedupe_guard(
                repo_key, key, window, claim_token,
                expected_claim_token=expected_token)
            if not claim.get("claimed"):
                if key not in _skipped_once:
                    _skipped_once.append(key)
                    _record_pr_review_skip(repo_key, event_type, pr_number, key, {
                        "seq": 0, "status": "in_flight",
                        "created_at": claim.get("hit_created_at") or ""})
                continue
            allowed.append(m)
            keys = payload.setdefault(PR_REVIEW_DEDUPE_KEY_FIELD, {})
            if isinstance(keys, dict):
                keys[qa_skill] = key
            payload[PR_REVIEW_CLAIM_TOKEN_FIELD] = claim_token
        return allowed
    except Exception as _e:
        log.warning(f"Pipeline: PR review dedupe gate failed (allow-through): {_e}")
        return matches


PR_REVIEW_ANCHOR_SUPERSEDED = "head_anchor_superseded"
PR_REVIEW_ANCHOR_SUPERSEDED_REASON = "pr_review_head_anchor_superseded"
PR_REVIEW_ANCHOR_SHA_FIELD = "_pr_review_anchor_sha"


def revalidate_pr_review_anchor(repo_key: str, evt: dict,
                                qa_skill: str = "", live_sha: str = "",
                                seq: int = 0) -> dict:
    try:
        anchor = resolve_pr_head_sha(evt)
        if not anchor:
            return {"status": "anchor_unresolved", "reason": "no_anchor_sha"}
        payload = evt.get("payload")
        if not isinstance(payload, dict):
            return {"status": "skipped"}
        pr_obj = payload.get("pull_request", {}) or payload.get("merge_request", {}) or {}
        obj_attrs = payload.get("object_attributes", {}) or {}
        pr_number = (pr_obj.get("number", pr_obj.get("iid", ""))
                     or obj_attrs.get("iid", ""))
        skill = str(qa_skill or "").strip()
        if not pr_number or not skill:
            return {"status": "skipped"}
        live = str(live_sha or "").strip()
        if not live:
            try:
                from src.domains.runtime.vcs.git_repo_support import resolve_live_pr_head_tip
                live = str((resolve_live_pr_head_tip(repo_key, pr_number) or {}).get("sha")
                           or "").strip()
            except Exception as _le:
                log.warning(f"Pipeline: PR review live head resolve failed "
                            f"repo={repo_key} pr=#{pr_number}: {_le}")
                live = ""
        if not live:
            return {"status": "anchor_unresolved", "reason": "live_head_unresolved"}
        from src.kernel.sha_snapshot import same_commit
        if same_commit(anchor, live):
            return {"status": "aligned"}
        target_branch = resolve_pr_target_branch(evt)
        key = _pr_review_dedupe_key(repo_key, pr_number, live, skill, target_branch)
        window = _pr_review_dedupe_window_seconds()
        try:
            rows = _query_pr_review_dedupe_rows(repo_key, key, window) if window > 0 else []
        except Exception as _query_e:
            log.warning(f"Pipeline: PR review dedupe query failed "
                        f"repo={repo_key} seq={seq}: {_query_e}")
            return {"status": "error", "reason": "dedupe_query_failed",
                    "failure_info": str(_query_e)[:200]}
        hit = next((r for r in rows
                    if r["status"] in _PR_REVIEW_DEDUPE_HIT_STATUS
                    and int(r["seq"] or 0) != int(seq or 0)), None)
        if hit:
            return {"status": "superseded", "key": key, "hit": hit,
                    "from": anchor, "to": live, "pr_number": pr_number, "skill": skill}
        claim_token = str(evt.get(PR_REVIEW_CLAIM_TOKEN_FIELD) or "").strip()
        if not claim_token and isinstance(payload, dict):
            claim_token = str(payload.get(PR_REVIEW_CLAIM_TOKEN_FIELD) or "").strip()
        if not claim_token:
            claim_token = uuid.uuid4().hex
        evt[PR_REVIEW_CLAIM_TOKEN_FIELD] = claim_token
        if isinstance(payload, dict):
            payload[PR_REVIEW_CLAIM_TOKEN_FIELD] = claim_token
        from src.domains.runtime.event_store import claim_pr_review_dedupe_guard
        expected_token = (rows[0].get("claim_token") or "") if rows else ""
        try:
            claim = claim_pr_review_dedupe_guard(
                repo_key, key, window, claim_token,
                expected_claim_token=expected_token)
        except Exception as _claim_e:
            log.warning(f"Pipeline: PR review dedupe claim failed "
                        f"repo={repo_key} seq={seq}: {_claim_e}")
            return {"status": "error", "reason": "dedupe_claim_failed",
                    "failure_info": str(_claim_e)[:200]}
        if not claim.get("claimed"):
            return {"status": "superseded", "key": key,
                    "hit": {"seq": 0, "status": "in_flight",
                            "created_at": claim.get("hit_created_at") or ""},
                    "from": anchor, "to": live, "pr_number": pr_number, "skill": skill}
        evt["_pr_sub_head_sha"] = live
        evt[PR_REVIEW_ANCHOR_SHA_FIELD] = live
        if isinstance(payload, dict):
            keys = payload.setdefault(PR_REVIEW_DEDUPE_KEY_FIELD, {})
            if isinstance(keys, dict):
                keys[skill] = key
        if seq and window > 0:
            try:
                from src.domains.runtime.event_store import register_pr_review_dedupe_keys
                _ok = register_pr_review_dedupe_keys(
                    repo_key,
                    {PR_REVIEW_DEDUPE_KEY_FIELD: {skill: key},
                     PR_REVIEW_CLAIM_TOKEN_FIELD: claim_token},
                    int(seq))
                if not _ok:
                    log.warning(f"Pipeline: PR review anchor key register failed "
                                f"repo={repo_key} seq={seq}")
            except Exception as _re:
                log.warning(f"Pipeline: PR review anchor key register failed "
                            f"repo={repo_key} seq={seq}: {_re}")
        log.info(f"Pipeline: PR review anchor refreshed repo={repo_key} "
                 f"pr=#{pr_number} seq={seq} from={(anchor or '-')[:12]} "
                 f"to={live[:12]} skill={skill}")
        return {"status": "refreshed", "key": key, "from": anchor, "to": live,
                "pr_number": pr_number, "skill": skill}
    except Exception as _e:
        log.warning(f"Pipeline: PR review anchor revalidate failed (allow-through): {_e}")
        return {"status": "error", "reason": str(_e)[:200],
                "failure_info": str(_e)[:200]}


def _revalidate_queued_pr_review_anchor(repo_key: str, qseq: int, agent_type: str,
                                        evt: dict, qinfo: dict) -> dict:
    if str(agent_type or "").strip() != "qa":
        return {}
    if not isinstance(evt, dict):
        return {}
    dispatch_info = qinfo.get("dispatch") or {}
    if not isinstance(dispatch_info, dict):
        return {}
    skill = str(dispatch_info.get("skill_name") or "").strip()
    if not skill:
        return {}
    return revalidate_pr_review_anchor(repo_key, evt, qa_skill=skill, seq=qseq)


def is_plugin_mode() -> bool:
    try:
        from src.domains.mgmt.public import get_meta_value
        _mode = (get_meta_value("pipeline_mode") or "").strip().lower()
        if _mode:
            return _mode == "plugin"
    except Exception as e:
        log.debug(f"pipeline: pipeline_mode meta read failed, fallback to env: {e}")
    return os.environ.get("GRAPE_PIPELINE_MODE", "plugin").lower() == "plugin"


def resolve_skill_from_pipeline(repo_key: str, agent_type: str, scene_id: str = "", user_id: int = 0) -> str:
    try:
        from src.domains.mgmt.pipeline_config import get_node_by_tag
        if not scene_id:
            return ""
        node = get_node_by_tag(scene_id, agent_type, repo_key=repo_key, user_id=user_id)
        if node:
            return node.get("skill", "")
    except Exception as e:
        log.warning(f"resolve_skill_from_pipeline failed: {e}")
    return ""


def resolve_soul_name_from_pipeline(repo_key: str, agent_type: str, scene_id: str = "",
                                    user_id: int = 0) -> str:
    try:
        from src.domains.mgmt.pipeline_config import get_node_by_tag
        if not scene_id:
            return ""
        node = get_node_by_tag(scene_id, agent_type, repo_key=repo_key, user_id=user_id)
        if isinstance(node, dict):
            raw = node.get("soul_name")
            name = str(raw).strip() if isinstance(raw, str) else ""
            return name or str(node.get("tag") or node.get("id") or "").strip()
    except Exception as e:
        log.warning(f"resolve_soul_name_from_pipeline failed: {e}")
    return ""


def resolve_soul_from_pipeline_pair(repo_key: str, agent_type: str, scene_id: str = "",
                                    user_id: int = 0) -> tuple:
    try:
        from src.domains.mgmt.pipeline_config import get_node_by_tag
        if not scene_id:
            return "", ""
        node = get_node_by_tag(scene_id, agent_type, repo_key=repo_key, user_id=user_id)
        if not isinstance(node, dict):
            return "", ""
        raw = node.get("soul")
        soul = str(raw).strip() if isinstance(raw, str) else ""
        if not soul:
            return "", ""
        raw_name = node.get("soul_name")
        name = str(raw_name).strip() if isinstance(raw_name, str) else ""
        return soul, name or str(node.get("tag") or node.get("id") or "").strip()
    except Exception as e:
        log.warning(f"resolve_soul_from_pipeline_pair failed: {e}")
        return "", ""


def soul_pseudo_key(soul: str) -> str:
    body = str(soul or "").strip()
    if not body:
        return ""
    return "soul:" + hashlib.sha1(body.encode("utf-8")).hexdigest()[:8]


def _node_soul_key(node) -> str:
    if not isinstance(node, dict):
        return ""
    raw = node.get("soul")
    return soul_pseudo_key(raw if isinstance(raw, str) else "")


def resolve_scene_node_skill_id(repo_key: str, agent_type: str,
                                scene_id: str = "", user_id: int = 0) -> int:
    try:
        from src.domains.mgmt.pipeline_config import get_node_by_tag
        if not scene_id:
            return 0
        node = get_node_by_tag(scene_id, agent_type, repo_key=repo_key, user_id=user_id)
        if node:
            return int(node.get("skill_id") or 0)
    except Exception as e:
        log.warning(f"resolve_scene_node_skill_id failed: {e}")
    return 0


_TASK_INSERT_NULLABLE_DEFAULTS = {
    "attachments": "[]",
}


def _task_insert_row(_cols, **kw):
    missing = [c for c in _cols
               if c not in kw and c not in _TASK_INSERT_NULLABLE_DEFAULTS]
    if missing:
        raise ValueError(f"agent_tasks INSERT 缺少列值: {missing}")
    return tuple(kw[c] if c in kw else _TASK_INSERT_NULLABLE_DEFAULTS[c]
                 for c in _cols)


def _dispatch_ident(evt, repo_key: str) -> "tuple[str, str, str]":
    if not isinstance(evt, dict):
        return "", "", ""
    try:
        from src.domains.runtime.pipeline.dispatch_identity import identity_for_actor

        _payload = evt.get("payload") if isinstance(evt.get("payload"), dict) else {}
        _issue_number = str(
            evt.get("issue_id") or _payload.get("issue_number")
            or evt.get("issue_number") or "").strip()
        _owner_uid = _get_issue_owner_id(repo_key, _issue_number)
        account = resolve_actor_account(evt, repo_key) or ""
        uid, source = identity_for_actor(
            account, str(evt.get("actor") or ""), task_user_id=_owner_uid)
        return uid, source, account
    except Exception as e:
        log.debug(f"dispatch identity skipped: {e}")
        return "", "", ""


def _takeover_issue_id(issue_id) -> str:
    value = str(issue_id or "").strip()
    if not value:
        return ""
    if not value.startswith("#"):
        value = f"#{value}"
    if value in ("#0",) or value.startswith("#pr_"):
        return ""
    return value


def _skip_dispatch_for_takeover(repo_key, seq, issue_id, agent_type) -> dict | None:
    issue_id = _takeover_issue_id(issue_id)
    if not repo_key or not issue_id:
        return None
    try:
        from src.domains.runtime.engine.takeover import active_takeover_for
        sess = active_takeover_for(repo_key, issue_id)
    except Exception as e:
        log.warning(f"Pipeline: takeover guard check failed, allow dispatch: {e}")
        return None
    if not sess:
        return None
    if seq:
        try:
            from src.domains.runtime.event_store import update_event_status, _release_guard_by_seq
            update_event_status(
                int(seq), "skipped_takeover",
                result=(f"接管期间忽略自动派发（takeover={sess.get('id') or ''}，"
                        f"user={sess.get('username') or ''}）"),
            )
            _release_guard_by_seq(int(seq))
        except Exception as e:
            log.warning(f"Pipeline: mark seq={seq} skipped_takeover failed: {e}")
        try:
            from src.domains.runtime.event_store import release_comment_dispatch_guard_by_seq
            release_comment_dispatch_guard_by_seq(int(seq))
        except Exception as e:
            log.warning(f"Pipeline: release comment dispatch guard seq={seq} failed: {e}")
    log.info(f"Pipeline: takeover={sess.get('id')} active for {repo_key}{issue_id}, "
             f"skip dispatch seq={seq} agent={agent_type}")
    return sess


def _normalize_task_event_seq_for_write(repo_key, seq, evt, runtime_id,
                                        pool_engine_ids="") -> tuple:
    if seq in (None, ""):
        return seq, None, ""
    _event_type = str((evt or {}).get("type", "") or (evt or {}).get("event_type", "") or "")
    if _event_type == "autopilot_event":
        return seq, None, ""
    try:
        from src.domains.runtime.engine.service import _enqueue_target_is_sandbox
        if not _enqueue_target_is_sandbox(runtime_id, pool_engine_ids):
            return seq, None, ""
        from src.domains.runtime.event_store import normalize_task_event_seq
        stored, original, reason = normalize_task_event_seq(repo_key, seq)
        if reason:
            log.warning(f"task write: non-live event_seq rejected task_seq={original} "
                        f"repo={repo_key or '-'} reason={reason}")
        return stored, original, reason
    except Exception as e:
        log.warning(f"task write: event_seq domain check failed repo={repo_key}: {e}")
        return seq, None, ""

def _select_online_engine_for_org(rows, repo_org_id, is_personal_org, org_of=None):
    from src.kernel.org_scope import normalize_org_id as _org_key
    self_key = _org_key(repo_org_id)
    strict = bool(repo_org_id) and not is_personal_org
    for row in rows or []:
        raw_org = org_of(row) if org_of else (row[2] if len(row) > 2 else None)
        row_key = _org_key(raw_org)
        if strict:
            if row_key == self_key:
                return row
        elif row_key in ("", self_key):
            return row
    return None


def _capacity_row_org_id(row):
    return getattr(row, "org_id", None)


def _capacity_runtime_rows(c, where_sql: str, params: tuple, order_sql: str | None = None):
    from src.domains.runtime.public import capacity_candidate_rows

    return capacity_candidate_rows(c, where_sql, params, order_sql=order_sql)


def pick_online_runtime_with_capacity(c, where_sql: str, params: tuple):
    rows = _capacity_runtime_rows(c, where_sql, params)
    ok_rows = _filter_capacity_rows(rows)
    if not ok_rows:
        return None
    return (ok_rows[0].runtime_id, ok_rows[0].name)


def _filter_capacity_rows(rows):
    from src.domains.runtime.public import (
        capacity_device_key, device_capacity_snapshot, device_capacity_verdicts_from_rows,
        log_device_capacity_skip, runtime_capacity_ok)
    row_list = list(rows or [])
    try:
        snapshot = device_capacity_snapshot()
    except Exception:
        snapshot = {}
    fallback_snapshot = None
    ok_rows = []
    skipped = set()
    for cand in row_list:
        key = capacity_device_key(getattr(cand, "device_name", ""),
                                  getattr(cand, "credential_id", 0))
        info = snapshot.get(key)
        if info is None:
            if fallback_snapshot is None:
                fallback_snapshot = device_capacity_verdicts_from_rows(row_list)
            info = fallback_snapshot.get(key)
        if info is not None:
            ok = bool(info.get("capacity_ok", True))
            reason = str(info.get("capacity_reason") or "")
        else:
            ok, reason = runtime_capacity_ok(cand)
        if ok:
            ok_rows.append(cand)
        else:
            if key not in skipped:
                skipped.add(key)
                log_device_capacity_skip(key, info or {"capacity_reason": reason},
                                         "event_pipeline")
            log.info(f"Pipeline: engine {getattr(cand, 'runtime_id', None)}"
                     f"({getattr(cand, 'name', None)}) skipped"
                     f" by device capacity guard (device={key} reason={reason})")
    return ok_rows


def _engine_capacity_ok(engine_id: int) -> bool:
    try:
        from src.domains.runtime.public import runtime_device_verdict
        ok, reason = runtime_device_verdict(int(engine_id))
        if not ok:
            log.info(f"Pipeline: engine {engine_id} skipped by device capacity guard "
                     f"(reason={reason})")
        return bool(ok)
    except Exception as _e:
        log.warning(f"Pipeline: capacity check failed engine={engine_id}: {_e}")
        return True


def _capacity_dispatch_params(state):
    return {
        "repo_key": state.repo_key or "",
        "seq": int(state.seq or 0),
        "agent_type": state.agent_type or "",
        "backend": state.backend or "",
        "skill_name": state.skill_name or "",
        "skill_id": int(state.skill_id or 0),
        "skill_path": state.skill_path or "",
        "evt": state.evt if isinstance(state.evt, dict) else {},
        "issue_id": state.issue_id or "",
        "runtime_id": int(state.runtime_id or 0),
        "pool_engine_ids": state._pool_engine_ids,
        "user_id": int(state._issue_scene_uid or 0),
        "is_scene_recommend": bool(state._is_scene_recommend),
        "pool_engine_source": state._pool_source or "",
        "pool_selector": getattr(state, "_pool_selector", "") or "",
        "scene_id": state._issue_scene or "",
        "pool_explicit": state._pool_explicit,
    }


def _defer_capacity_busy(state, reason: str = "engine_capacity_busy"):
    log.info(f"Pipeline: all online engines capacity busy, skip dispatch round, "
             f"seq={state.seq}, reason={reason}")
    state.result["skipped"] = "engine_capacity_busy"
    if state.seq and state.event_type == "a2a_event":
        try:
            from src.domains.runtime.event_store import requeue_a2a_event_engine_unreachable
            info = requeue_a2a_event_engine_unreachable(
                int(state.seq), reason=reason, queue_kind="engine_unreachable",
                dispatch_evt=state.evt if isinstance(state.evt, dict) else None,
                runtime_id=state.runtime_id or 0, backend=state.backend or "",
                skill_name=state.skill_name or "", skill_id=state.skill_id or 0,
                skill_path=state.skill_path or "", defer_seconds=30)
            if info:
                log.info(f"Pipeline: capacity busy event queued seq={state.seq}")
        except Exception as _qe:
            log.warning(f"Pipeline: capacity busy requeue failed seq={state.seq}: {_qe}")
    elif state.seq:
        try:
            from src.domains.runtime.event_store import defer_event_capacity_busy
            info = defer_event_capacity_busy(
                int(state.seq), dispatch=_capacity_dispatch_params(state),
                reason=reason, defer_seconds=30)
            if info:
                log.info(f"Pipeline: capacity busy event deferred seq={state.seq}")
        except Exception as _qe:
            log.warning(f"Pipeline: capacity busy defer failed seq={state.seq}: {_qe}")
    return _PIPELINE_STOP, state


def _create_direct_task(repo_key, seq, agent_type, backend, skill_name,
                        skill_path, engine_id, evt, issue_id="", skill_id=0,
                        skip_event_config=False, pool_engine_source="",
                        pool_engine_ids=""):
    from src.domains.runtime.engine.service import _TASK_COLUMNS_LIST
    from src.api.session_store import get_or_create_agent_session
    from src.domains.runtime.engine.instances import runtime_instance_name
    from datetime import datetime, timezone

    if not issue_id:
        issue_id = evt.get("issue_id", "") or evt.get("payload", {}).get("issue_number", "") or ""

    _event_seq, _seq_original, _seq_mismatch = _normalize_task_event_seq_for_write(
        repo_key, seq, evt, engine_id, pool_engine_ids)

    if _skip_dispatch_for_takeover(repo_key, seq, issue_id, agent_type):
        return ""

    inst_name = runtime_instance_name(engine_id) or backend or ""
    now = datetime.now(timezone.utc).isoformat()

    _dispatch_uid, _dispatch_src, _dispatch_acct = _dispatch_ident(evt, repo_key)

    if not skip_event_config:
        from src.domains.runtime.event_store import update_event_config
        update_event_config(seq, inst_name, skill_name, now)

    session = get_or_create_agent_session(repo_key, agent_type, backend or "")
    agent_session_id = session.get("id", "")
    if not agent_session_id:
        log.error(f"create_direct_task: no agent_session_id for {repo_key}/{agent_type}")
        _observe_create_task_failure(
            "insert_failed", repo_key, seq, "no agent_session_id")
        if seq and not skip_event_config:
            _fail_event(seq, "任务行创建失败：无 agent_session_id", diag={
                "code": CREATE_TASK_FAILED_CODE, "phase": "dispatch",
                "module": "event_pipeline._create_direct_task",
                "first_frame": "_create_direct_task:no_session"})
        return ""

    if engine_id:
        try:
            with db_lock:
                c2 = _rt_db.cursor()
                c2.execute("UPDATE devops_agent_session SET runtime_id=? WHERE id=?", (engine_id, agent_session_id))
                _rt_db.commit()
        except Exception as _swallow_e:
            log.warning(f"_create_direct_task: swallowed exception: {_swallow_e}")
            _record_swallowed("event_pipeline._create_direct_task")

    from src.domains.runtime.engine.run_identity import new_unique_task_id
    task_id = new_unique_task_id()
    from src.kernel.repo_key import from_repo_key


    dispatch_lease_key = ""
    dispatch_lease = False
    if repo_key:
        from src.domains.runtime.engine.service import acquire_repo_dispatch_lease
        dispatch_lease_key, _ = acquire_repo_dispatch_lease(repo_key)
        dispatch_lease = True

    try:
        from src.domains.mgmt.public import engine_ref_snapshot
        _snap = engine_ref_snapshot(engine_id, "")
    except Exception:
        _snap = (None, "", "")
    # Issue #3770 审查 R2：写入侧收口——direct 快照行不再落明文 "{}"（命中验收口径
    # 「非空且非 enc:v1:」）；空对象也落 enc:v1 信封，加密失败降级空串 + 计数
    # write_refused，绝不回落明文。
    #
    # Issue #3905：快照内容不再为空——direct 快照是重派 / 接管 / 超时收口等读侧的唯一
    # env 来源（worker 侧 decrypt_env_extra(task.env_extra) 直接吃这份快照），写空对象
    # 等于让整条 issue 任务链在消费端「degraded env」（ACCOUNT / GRAPE_ISSUE_ID /
    # GRAPE_WORK_BRANCH 全缺）。改为与 build_task_env 同源组装，再补事件级扩展与
    # Issue/PR 编号（含内部卡片 id），杜绝第二套实现漂移。
    # Issue #6190 / #6851：事件类型解析（type/event_type → events 行按 seq → chat 内在
    # 来源），同时用于 env 快照与任务行，避免 DEVOPS_EVENT_TYPE 随复派发丢失。
    _direct_event_type = resolve_dispatch_event_type(evt, seq, agent_type)
    _snapshot_env = {}
    try:
        from src.domains.runtime.engine.repogit import workspace_strict_from_payload as _ws_from_evt
        _snapshot_env = build_task_env(
            repo_key, agent_type, issue_id, runtime_id=engine_id or 0,
            account=_dispatch_acct, suppress_account_alerts=True,
            workspace_strict=_ws_from_evt(evt) or "",
            event_type=_direct_event_type, evt=evt,
        )
        _ext_env = evt.get("_env_extra") or {}
        if isinstance(_ext_env, dict):
            _snapshot_env.update(_ext_env)
        if repo_key:
            _snapshot_env.setdefault("REPO_KEY", repo_key)
        _inject_issue_pr_env(_snapshot_env, evt, repo_key, agent_type)
        _persist_event_a2a_baseline_payload(_snapshot_env, evt, seq, repo_key)
        _inject_qa_action_env(_snapshot_env, agent_type, _direct_event_type, evt)
        if str(evt.get("_soul") or "").strip() and not str(skill_name or "").strip():
            _snapshot_env["GRAPE_SOUL_NODE"] = "1"
            _snapshot_env["GRAPE_SOUL_HASH"] = soul_pseudo_key(evt.get("_soul") or "")
        _snapshot_env["GRAPE_TASK_ID"] = task_id
    except Exception as _env_e:
        log.warning(f"create_direct_task: env snapshot assemble failed task={task_id}: {_env_e}")
        _snapshot_env = {}
    try:
        from src.domains.runtime.engine.service import _encrypt_env_extra_for_write
        _env_sealed = _encrypt_env_extra_for_write(_snapshot_env)
    except Exception as _enc_e:
        _env_sealed = ""
        try:
            from src.domains.runtime.engine.env_extra_security import (
                record_env_extra_write_refused)
            record_env_extra_write_refused()
        except Exception as _cnt_e:
            log.debug(f"create_direct_task: 计数 write_refused 失败 task={task_id}: {_cnt_e}")
        log.error(f"create_direct_task: env_extra 加密失败，回退空串 task={task_id}: {_enc_e}")
    try:
        if block_task_env_inject_failure(
                seq, repo_key, _snapshot_env, where="direct",
                fail_event=not skip_event_config):
            return ""
        row = _task_insert_row(_TASK_COLUMNS_LIST,
            id=task_id, agent_session_id=agent_session_id, runtime_id=engine_id,
            event_seq=_event_seq, issue_id=issue_id, repo_key=repo_key or "",
            sandbox_local_seq=_seq_original, seq_domain_mismatch=_seq_mismatch,
            event_seq_unmapped=0,
            agent_type=agent_type or "", skill=skill_name or "", skill_id=skill_id or 0,
            skill_allow_user=0,
            prompt="", cwd="", runtime_session_id="", event_type=_direct_event_type,
            user_id=(_dispatch_uid or 0),
            account=(_dispatch_acct if _dispatch_uid else ""),
            repo_gitcode_token="",
            env_extra=_env_sealed, skill_files="{}", server_url="", sandbox_server_url="", issue_session_id="",
            project_info_files="{}", project_info_meta="{}", knowledge_files="{}",
            project_info_file_urls="{}", knowledge_file_urls="{}", attachments="[]", attempts=0,
            pool_agent_type="", affinity_runtime_id=0, pool_tag="", pool_engine_ids="",
            pool_engine_uids=_snap[2], engine_uid=_snap[0], engine_name_snapshot=_snap[1],
            pool_selector="",
            pool_engine_source=pool_engine_source or "", engine_priorities="",
            pool_explicit=0,
            status="queued", stream_ended=0, self_reported=0,
            exit_code=None, result_text="", errors="", stderr="",
            usage_json="{}", started_at=now, completed_at=None, created_at=now,
            pending_since=None,
            user_gitcode_token="",
            trace_context="")
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                f"INSERT INTO agent_tasks ({','.join(_TASK_COLUMNS_LIST)}) VALUES "
                f"({','.join(['?'] * len(_TASK_COLUMNS_LIST))})", row)
            _rt_db.commit()
        log.info(f"Direct task created: {task_id} seq={seq} engine={engine_id}({inst_name}) "
                 f"skill={skill_name} event_type={_direct_event_type or '-'}")
        if seq and not skip_event_config:
            try:
                from src.domains.runtime.event_store import record_dispatch_receipt
                from src.domains.runtime.pipeline.dispatch_closure import (
                    RECEIPT_DISPATCHED)
                record_dispatch_receipt(seq, RECEIPT_DISPATCHED)
            except Exception as _re:
                log.warning(f"create_direct_task: dispatch receipt failed seq={seq}: {_re}")
    except Exception as e:
        _sum = _exc_summary(e)
        log.error(f"create_direct_task failed for seq={seq} type={_sum['error_type']} "
                  f"module={_sum['module']} frame={_sum['first_frame']} "
                  f"（任务行未落库，已走 fail-closed 收口）: {_sum['message']}",
                  exc_info=True)
        _observe_create_task_failure("insert_failed", repo_key, seq, e)
        if seq and not skip_event_config:
            _fail_event(seq, f"任务行创建失败 {_sum['message'][:150]}", diag={
                "code": CREATE_TASK_FAILED_CODE, "phase": "dispatch",
                "module": _sum["module"], "first_frame": _sum["first_frame"]})
        return ""
    finally:
        if dispatch_lease:
            from src.kernel.lock import release_lock
            release_lock(dispatch_lease_key)
    if seq and not skip_event_config:
        try:
            from src.domains.runtime.event_store import update_event_status
            update_event_status(seq, "running")
        except Exception as _ee:
            log.warning(f"create_direct_task: set event {seq} running failed: {_ee}")
    try:
        _create_task_metrics.observe_success(repo_key)
    except Exception:
        log.debug("suppressed exception")
    return task_id


def _canonical_repo_identity(repo_key, repository, where=""):
    from src.kernel.repo_key import (
        canonicalize_repo_full_name as _canon_fn,
        canonicalize_repo_key as _canon_rk,
        parse_repo_key as _parse_rk,
    )
    try:
        repository = _canon_fn(repository, _parse_rk(repo_key)[0] or "gitcode") or repository
        repo_key = _canon_rk(repo_key) or repo_key
    except Exception as e:
        log.warning(f"canonicalize repo identity{where} failed (repo_key={repo_key!r}): {e}")
    return repo_key, repository


def _repo_identity_env(repo_key, repository, where=""):
    from src.kernel.repo_key import derive_repo_identity as _derive_ident
    from src.kernel.repo_key import sanitize_injected_repo_full_name as _sanitize_ident
    repository = _sanitize_ident(repository, repo_key, source="event_pipeline")
    _env_repo_key, _env_repository = _canonical_repo_identity(
        repo_key, repository, where=where)
    _full_name, _owner, _repo_name = _derive_ident(_env_repository, _env_repo_key)
    return _env_repo_key, {
        "REPO_FULL_NAME": _full_name,
        "REPO_OWNER": _owner,
        "REPO_NAME": _repo_name,
    }


def _build_failed_snapshot_errors(repo_key, scene_id, agent_type,
                                  failure_detail=None):
    try:
        from src.domains.runtime.engine.dispatch_decision import (
            build_engine_unavailable_errors, scene_dispatch_failure_detail)
        detail = failure_detail
        if detail is None and scene_id:
            detail = scene_dispatch_failure_detail(
                scene_id, agent_type, repo_key=repo_key or "")
        return build_engine_unavailable_errors(detail)
    except Exception as e:
        log.warning(f"create_failed_task: build dispatch detail failed: {e}")
        import json as _json
        return _json.dumps(
            ["无可用引擎（engine_unavailable），请配置仓库/全局/本机引擎"][:500])


def _create_failed_task(repo_key, seq, agent_type, backend, skill_name,
                        skill_path, skill_id, evt, issue_id="", runtime_id=0,
                        pool_engine_source="", scene_id="", failure_detail=None,
                        pool_engine_ids=""):
    from src.domains.runtime.engine.service import _TASK_COLUMNS_LIST
    from src.api.session_store import get_or_create_agent_session
    from datetime import datetime, timezone
    import os

    session = get_or_create_agent_session(repo_key, agent_type, backend or "")
    agent_session_id = session.get("id", "")
    if not agent_session_id:
        log.warning(f"create_failed_task: no agent_session_id for {repo_key}/{agent_type}")
        return

    from src.domains.runtime.engine.run_identity import new_unique_task_id
    task_id = new_unique_task_id()
    if not issue_id:
        issue_id = evt.get("issue_id", "") or evt.get("payload", {}).get("issue_number", "") or ""

    _event_seq, _seq_original, _seq_mismatch = _normalize_task_event_seq_for_write(
        repo_key, seq, evt, runtime_id, pool_engine_ids)

    prompt = ""
    try:
        from src.kernel.prompt_builder import build_devops_agent_prompt
        if skill_name and str(skill_name).startswith("soul:"):
            skill_name = ""
        _soul_text = str(evt.get("_soul") or "").strip()
        _soul_name = str(evt.get("_soul_name") or "").strip()
        _soul_scene = (evt.get("_pr_sub_scene_id") or evt.get("scene_id")
                       or evt.get("_scene_id") or "")
        if _soul_scene and not _soul_text:
            _soul_text, _pair_name = resolve_soul_from_pipeline_pair(
                repo_key, agent_type, scene_id=_soul_scene)
            if _soul_text:
                _soul_name = _pair_name
        evt["repo_key"] = repo_key
        evt["issue_id"] = issue_id
        evt["_skill_path"] = skill_path
        evt["_skill_id"] = skill_id
        _skills_arg = ([skill_name] if skill_name
                       else ([] if _soul_text else [agent_type]))
        prompt = build_devops_agent_prompt(
            evt, [], "", _skills_arg,
            skill_path=skill_path, runtime_id=runtime_id, agent_type=agent_type,
            soul=_soul_text, soul_name=_soul_name)
    except Exception as e:
        log.warning(f"create_failed_task: prompt build failed: {e}")

    try:
        cwd = get_agent_workdir(repo_key, agent_type, issue_id, _pr_num_for_evt(evt))
        os.makedirs(cwd, exist_ok=True)
    except Exception:
        cwd = ""

    _resolved_account = resolve_actor_account(evt, repo_key)
    env_extra = {}
    try:
        from src.domains.runtime.engine.repogit import workspace_strict_from_payload as _ws_from_evt
        env_extra = build_task_env(repo_key, agent_type, issue_id,
                                   runtime_id=runtime_id or 0,
                                   account=_resolved_account,
                                   suppress_account_alerts=True,
                                   workspace_strict=_ws_from_evt(evt) or "",
                                   event_type=event_type_from_evt(evt),
                                   evt=evt)
        if repo_key:
            env_extra.setdefault("REPO_KEY", repo_key)
        _inject_issue_pr_env(env_extra, evt, repo_key, agent_type)
        _inject_task_python_env(env_extra, agent_type)
        _repository = evt.get("repository", "") or ""
        if _repository:
            from src.kernel.repo_key import repo_identity_source as _ident_src
            env_extra["REPO_IDENTITY_SOURCE"] = _ident_src(_repository, repo_key)
    except Exception as _env_e:
        log.warning(f"create_failed_task: env snapshot assemble failed seq={seq}: {_env_e}")
        env_extra = {}
        try:
            from src.kernel.repo_key import derive_repo_identity
            from src.kernel.repo_key import repo_identity_source as _ident_src
            _full_name, _repo_owner, _repo_name = derive_repo_identity(repo_key, repo_key)
            env_extra = {"REPO_FULL_NAME": _full_name or repo_key,
                         "REPO_OWNER": _repo_owner, "REPO_NAME": _repo_name,
                         "REPO_IDENTITY_SOURCE": _ident_src(evt.get("repository", "") or "",
                                                            repo_key)}
            if repo_key:
                env_extra["REPO_KEY"] = repo_key
            if _resolved_account:
                env_extra["ACCOUNT"] = _resolved_account
            _inject_issue_pr_env(env_extra, evt, repo_key, agent_type)
            _inject_task_python_env(env_extra, agent_type)
        except Exception as _min_e:
            log.warning(f"create_failed_task: degraded env snapshot failed seq={seq}: {_min_e}")
    env_extra["GRAPE_TASK_ID"] = task_id


    now = datetime.now(timezone.utc).isoformat()
    _reason = _build_failed_snapshot_errors(
        repo_key, scene_id, agent_type, failure_detail=failure_detail)
    _pool_tag = agent_type or "" if is_plugin_mode() else ""
    try:
        from src.domains.runtime.engine.service import _encrypt_env_extra_for_write
        _env_sealed = _encrypt_env_extra_for_write(env_extra)
    except Exception as _enc_e:
        _env_sealed = ""
        try:
            from src.domains.runtime.engine.env_extra_security import (
                record_env_extra_write_refused)
            record_env_extra_write_refused()
        except Exception as _cnt_e:
            log.debug(f"create_failed_task: 计数 write_refused 失败 task={task_id}: {_cnt_e}")
        log.error(f"create_failed_task: env_extra 加密失败，回退空串（快照 env 丢失，"
                  f"重派将重建 env） task={task_id}: {_enc_e}")
    try:
        _failed_event_type = str(evt.get("type") or evt.get("event_type") or "").strip()
        if not _failed_event_type and seq:
            from src.domains.runtime.event_store import event_type_for_seq
            _failed_event_type = event_type_for_seq(seq)
        row = _task_insert_row(_TASK_COLUMNS_LIST,
            id=task_id, agent_session_id=agent_session_id, runtime_id=runtime_id,
            event_seq=_event_seq, issue_id=issue_id, repo_key=repo_key or "",
            sandbox_local_seq=_seq_original, seq_domain_mismatch=_seq_mismatch,
            event_seq_unmapped=0,
            agent_type=agent_type or "", skill=skill_name or "", skill_id=skill_id or 0,
            skill_allow_user=0,
            prompt=prompt, cwd=cwd, runtime_session_id="",
            event_type=_failed_event_type,
            account=_resolved_account, user_id=0,
            repo_gitcode_token="",
            env_extra=_env_sealed, skill_files="{}", server_url="", sandbox_server_url="", issue_session_id="",
            project_info_files="{}", project_info_meta="{}", knowledge_files="{}",
            project_info_file_urls="{}", knowledge_file_urls="{}", attachments="[]", attempts=0,
            pool_agent_type=_pool_tag, affinity_runtime_id=0, pool_tag=_pool_tag, pool_engine_ids="",
            pool_engine_uids="", engine_uid=None, engine_name_snapshot="",
            pool_selector="",
            pool_engine_source=pool_engine_source or "", engine_priorities="",
            pool_explicit=0,
            status="failed", stream_ended=1, self_reported=0,
            exit_code=1, result_text="", errors=_reason, stderr="",
            usage_json="{}", started_at=now, completed_at=now, created_at=now,
            pending_since=None,
            user_gitcode_token="",
            trace_context="")
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                f"INSERT INTO agent_tasks ({','.join(_TASK_COLUMNS_LIST)}) VALUES "
                f"({','.join(['?'] * len(_TASK_COLUMNS_LIST))})", row)
            _rt_db.commit()
        log.info(f"Failed task snapshot created: {task_id} seq={seq} agent={agent_type} (engine_unavailable)")
    except Exception as e:
        log.error(f"create_failed_task failed for seq={seq}（失败快照未落库，重派与排障受影响）: {e}",
                  exc_info=True)


def _update_direct_task(seq, status, exit_code=0, result_text="", errors=None,
                        failure_category=None):
    try:
        from datetime import datetime, timezone
        with db_lock:
            c = _rt_db.cursor()
            _cat_sql = ", failure_category=?" if failure_category is not None else ""
            _cat_vals = (failure_category,) if failure_category is not None else ()
            if errors is not None:
                c.execute(
                    "SELECT errors FROM agent_tasks WHERE event_seq=? "
                    "AND status IN ('queued','running','dispatched')",
                    (seq,))
                _row = c.fetchone()
                _merged = []
                if _row and _row[0]:
                    try:
                        _parsed = json.loads(_row[0])
                        _merged = ([e for e in _parsed if (isinstance(e, dict) or str(e).strip())]
                                   if isinstance(_parsed, list) else [_parsed])
                    except (json.JSONDecodeError, TypeError):
                        _merged = [_row[0]]
                try:
                    _new = []
                    for e in (json.loads(errors) if errors else []):
                        if isinstance(e, dict):
                            _new.append(e)
                        else:
                            _s = str(e).strip()[:500]
                            if _s:
                                _new.append(_s)
                except (json.JSONDecodeError, TypeError):
                    _new = []
                for _e in _new:
                    if _e not in _merged:
                        _merged.append(_e)
                c.execute(
                    "UPDATE agent_tasks SET status=?, exit_code=?, result_text=?, "
                    "completed_at=?, errors=?" + _cat_sql +
                    " WHERE event_seq=? AND status IN ('queued','running','dispatched')",
                    (status, exit_code, result_text or "",
                     datetime.now(timezone.utc).isoformat(),
                     json.dumps(_merged) if _merged else errors, *_cat_vals, seq)
                )
            else:
                c.execute(
                    "UPDATE agent_tasks SET status=?, exit_code=?, result_text=?, completed_at=?"
                    + _cat_sql +
                    " WHERE event_seq=? AND status IN ('queued','running','dispatched')",
                    (status, exit_code, result_text or "",
                     datetime.now(timezone.utc).isoformat(), *_cat_vals, seq)
                )
            _rt_db.commit()
    except Exception as e:
        log.warning(f"update_direct_task failed for seq={seq}: {e}")


def cancel_direct_task(seq: int) -> bool:
    cancelled = False
    with _DIRECT_FUTURES_LOCK:
        future = _DIRECT_FUTURES.pop(seq, None)
    if future is not None:
        if not future.done():
            cancelled = future.cancel()
            if cancelled:
                log.info(f"cancel_direct_task: seq={seq} removed from thread pool queue")
            else:
                log.info(f"cancel_direct_task: seq={seq} running, killing engine subprocess")
                try:
                    from src.kernel.session_manager import db, db_lock
                    with db_lock:
                        c = _rt_db.cursor()
                        c.execute("SELECT id, runtime_id, cwd, agent_type FROM agent_tasks WHERE event_seq=? ORDER BY created_at DESC LIMIT 1", (seq,))
                        tr = c.fetchone()
                    if tr:
                        _task = {"id": tr[0], "runtime_id": tr[1], "cwd": tr[2], "agent_type": tr[3]}
                        from src.domains.runtime.engine.agent import _backend_for_engine, _kill_stale_engine
                        _backend = "opencode"
                        try:
                            with db_lock:
                                c2 = _rt_db.cursor()
                                c2.execute("SELECT name FROM agent_runtimes WHERE id=?", (tr[1],))
                                rn = c2.fetchone()
                            if rn:
                                _backend = _backend_for_engine(rn[0] or "")
                        except Exception as _swallow_e:
                            log.warning(f"cancel_direct_task: swallowed exception: {_swallow_e}")
                            _record_swallowed("event_pipeline.cancel_direct_task")
                        _kill_stale_engine(_task, _backend)
                        cancelled = True
                except Exception as e:
                    log.warning(f"cancel_direct_task: kill process failed for seq={seq}: {e}")
        else:
            cancelled = True
    return cancelled


def get_agent_display_name(agent_type: str) -> str:
    # CS1-14（Issue #8141）：复用 kernel 唯一加载入口（mtime 缓存），不再独立读盘
    try:
        from src.kernel.agent_roles import load_agent_description
        _meta = resolve_agent_meta(load_agent_description(), agent_type)
        if _meta:
            return _meta.get("name", "") or agent_type
    except Exception as e:
        log.warning(f"get_agent_display_name failed for {agent_type}: {e}")
    return agent_type


def _is_pr_payload(payload: dict) -> bool:
    if bool(payload.get("pull_request")) or bool(payload.get("merge_request")):
        return True
    obj = payload.get("object_attributes", {})
    if isinstance(obj, dict):
        if obj.get("source_branch") or obj.get("target_branch"):
            return True
        if obj.get("noteable_type") == "Issue":
            return False
    return False


def resolve_issue_card_id(repo_key: str, issue_number, *, strict: bool = False,
                          status: dict | None = None) -> str:
    try:
        _n = str(issue_number or "").lstrip("#")
        if not _n:
            return ""
        from src.domains.runtime.issues_center import resolve_issue_card_ids
        _info = resolve_issue_card_ids(repo_key, _native_issue_number(_n),
                                       propagate_errors=True)
        _cid = _info.get("issue_id")
        return str(_cid) if _cid is not None else ""
    except Exception as e:
        from src.kernel import issue_id_resolve_metrics as _issue_id_metrics
        _msg = (f"Pipeline env: GRAPE_ISSUE_ID resolve failed "
                f"(repo={repo_key or '-'} issue_number={issue_number}): {e}")
        _issue_id_metrics.report_exception(log, e, _msg)
        if status is not None:
            status["failed"] = True
        if strict:
            raise
        return ""


ISSUE_ID_SOURCE_DB_NUMBER = "db:number"
ISSUE_ID_SOURCE_DB_CARD = "db:card"
ISSUE_ID_SOURCE_DB_BACKFILL = "db:backfill"
ISSUE_ID_SOURCE_RESOLVE_FAILED = "resolve_failed"


def resolve_issue_card_id_traced(repo_key: str, issue_number,
                                 *, strict: bool = False) -> tuple[str, str]:
    _status: dict = {}
    _card_id = resolve_issue_card_id(repo_key, issue_number, strict=strict,
                                     status=_status)
    if _card_id:
        return (_card_id, ISSUE_ID_SOURCE_DB_NUMBER)
    if _status.get("failed"):
        return ("", ISSUE_ID_SOURCE_RESOLVE_FAILED)
    return ("", "")


def read_issue_number_by_card_id(repo_key: str, card_id) -> str:
    try:
        from src.kernel.session_manager import db_lock as _dl
        _cid = str(card_id or "").strip().lstrip("#")
        if not repo_key or not _cid:
            return ""
        _key = int(_cid) if _cid.isdigit() else _cid
        with _dl:
            _r = _rt_db.cursor().execute(
                "SELECT issue_number FROM issue WHERE repo_key=? AND id=? LIMIT 1",
                (repo_key, _key)).fetchone()
        if not _r or _r[0] in (None, ""):
            return ""
        return str(_r[0])
    except Exception:
        return ""


def issue_card_mapping_matches(repo_key: str, issue_number, card_id,
                              source: str = "") -> bool:
    _expected = str(_native_issue_number(str(issue_number or "").lstrip("#")) or "")
    if not _expected or not card_id:
        return True
    _actual = read_issue_number_by_card_id(repo_key, card_id)
    if not _actual:
        return True
    if str(_native_issue_number(_actual) or "") == _expected:
        return True
    log.warning(f"Pipeline env: GRAPE_ISSUE_ID mapping mismatch "
                f"issue_number={_expected} card_id={card_id} "
                f"card_issue_number={_actual} source={source or '-'}")
    return False


def resolve_dispatch_issue_id(repo_key: str, issue_number: str = "",
                              issue_id: str = "", *,
                              strict: bool = False) -> tuple[str, str, str, bool]:
    _num = str(issue_number or "").strip().lstrip("#")
    _raw = str(issue_id or "").strip()
    _ref = _raw.lstrip("#")
    _num_ok = is_native_issue_ident(_num)
    _supplied_mismatch = False
    if _num_ok and _ref and _ref != _num and not _raw.startswith("#") \
            and is_native_issue_ident(_ref):
        _back = read_issue_number_by_card_id(repo_key, _ref)
        if is_native_issue_ident(_back):
            if str(_native_issue_number(_back)) == str(_native_issue_number(_num)):
                return _ref, ISSUE_ID_SOURCE_DB_CARD, _num, False
            _supplied_mismatch = True
            log.warning(f"Pipeline env: issue_id/issue_number mapping mismatch "
                        f"issue_number={_num} issue_id={_ref} "
                        f"issue_id_number={_back}")
    if _num_ok:
        _card, _src = resolve_issue_card_id_traced(repo_key, _num, strict=strict)
        return _card, _src, _num, _supplied_mismatch
    if not is_native_issue_ident(_ref):
        return "", "", "", False
    if not _raw.startswith("#"):
        _back = read_issue_number_by_card_id(repo_key, _ref)
        if is_native_issue_ident(_back):
            return (_ref, ISSUE_ID_SOURCE_DB_CARD,
                    str(_native_issue_number(_back)), False)
    _card, _src = resolve_issue_card_id_traced(repo_key, _ref, strict=strict)
    return _card, _src, _ref, False


def emit_issue_id_env(env: dict, repo_key: str, card_id: str, source: str,
                      issue_number: str = "", *, where: str = "",
                      mismatch: bool = False) -> bool:
    if card_id:
        env["GRAPE_ISSUE_ID"] = card_id
        env["GRAPE_ISSUE_ID_SOURCE"] = source
        env.pop("GRAPE_ISSUE_ID_RESOLVE_FAILED", None)
        if mismatch or (issue_number and not issue_card_mapping_matches(
                repo_key, issue_number, card_id, source=source)):
            env["GRAPE_ISSUE_ID_MISMATCH"] = "1"
        return True
    if issue_number:
        env.pop("GRAPE_ISSUE_ID", None)
        env["GRAPE_ISSUE_ID_RESOLVE_FAILED"] = "1"
        if source != ISSUE_ID_SOURCE_RESOLVE_FAILED:
            log.warning(f"{where or 'Issue id'}: GRAPE_ISSUE_ID resolve failed "
                        f"(repo={repo_key or '-'} issue_number={issue_number})")
    return False


def fill_issue_id_env(env: dict, repo_key: str, issue_number: str = "",
                      issue_id: str = "", *, where: str = "",
                      strict: bool = False) -> bool:
    _card, _src, _num, _mismatch = resolve_dispatch_issue_id(
        repo_key, issue_number, issue_id, strict=strict)
    return emit_issue_id_env(env, repo_key, _card, _src, _num,
                             where=where, mismatch=_mismatch)


_BOT_USERNAME_SOURCE_MANAGED = "managed_repo"
_BOT_USERNAME_SOURCE_GLOBAL = "global"
_BOT_USERNAME_SOURCE_NONE = "none"
_BOT_USERNAME_SOURCE_EXPLICIT = "explicit"
_BOT_USERNAME_SOURCE_FALLBACK = "fallback"

_BOT_USERNAME_REASON_OK = "ok"
_BOT_USERNAME_REASON_EMPTY = "empty"
_BOT_USERNAME_REASON_NOT_FOUND = "user_not_found"
_BOT_USERNAME_REASON_ORGANIZATION = "organization"
_BOT_USERNAME_REASON_NOT_ASSIGNABLE = "not_assignable"
_BOT_USERNAME_FAIL_OPEN_PREFIX = "fail_open:"
_BOT_USERNAME_ORG_TYPES = frozenset({"organization", "org", "group"})
_BOT_USERNAME_BLOCKED_STATES = frozenset({"blocked", "disabled", "deactivated", "banned"})
_BOT_USERNAME_FALSE_FLAGS = frozenset({"false", "0", "no"})
_BOT_USERNAME_FIELDS_TYPE = ("type", "user_type", "account_type")
_BOT_USERNAME_FIELDS_LOGIN = ("login", "username", "name")
_BOT_USERNAME_ASSIGNABLE_FLAGS = ("assignable", "can_assign")
_BOT_USERNAME_HTTP_NOT_FOUND = 404
_BOT_USERNAME_ENV_SOURCE = "BOT_USERNAME_SOURCE"

_BOT_EMAIL_ENV_SOURCE = "BOT_EMAIL_SOURCE"
_BOT_EMAIL_SOURCE_EXPLICIT = "explicit"
_BOT_EMAIL_SOURCE_MANAGED = "managed_repo"
_BOT_EMAIL_SOURCE_GLOBAL = "global"
_BOT_EMAIL_SOURCE_FALLBACK = "fallback"
_BOT_EMAIL_SOURCE_NONE = "none"
_BOT_EMAIL_DOMAIN = _BOT_FALLBACK_EMAIL.split("@", 1)[1]

_GIT_IDENTITY_SOURCE = "GIT_COMMIT_USERNAME_SOURCE"
_GIT_IDENTITY_EMAIL_SOURCE = "GIT_COMMIT_EMAIL_SOURCE"

def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        log.warning(f"invalid {name} {raw!r}, fallback to {default}")
        return default


_BOT_USERNAME_VALIDATE_TTL = _env_float("GRAPE_BOT_USERNAME_VALIDATE_TTL", 60.0)
_BOT_USERNAME_VALIDATE_TIMEOUT = _env_float("GRAPE_BOT_USERNAME_VALIDATE_TIMEOUT", 5)
_bot_username_validation_cache = {}
_bot_username_validation_lock = threading.Lock()


def _flag_is_true(value) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    _text = str(value).strip().lower()
    return bool(_text) and _text not in _BOT_USERNAME_FALSE_FLAGS


def _resolve_bot_username_info(repo_key: str) -> tuple[str, str]:
    try:
        from src.kernel.repo_key import to_repo_key
        _rk = to_repo_key(repo_key)
        from src.domains.mgmt import public as _mgmt_public_bot
        _bot_name = _mgmt_public_bot.repo_bot_username_any(_rk)
        if _bot_name:
            return _bot_name, _BOT_USERNAME_SOURCE_MANAGED
        from src.kernel.repo_key import parse_repo_key
        _prov, _o, _r = parse_repo_key(_rk)
        from src.domains.mgmt.public import get_global_bot_usernames_for

        _us = get_global_bot_usernames_for(_prov)
        _bot_name = _us[0] if _us else ""
        if _bot_name:
            return _bot_name, _BOT_USERNAME_SOURCE_GLOBAL
        return "", _BOT_USERNAME_SOURCE_NONE
    except Exception as _re:
        log.warning(f"BOT_USERNAME resolve failed: repo={repo_key} err={_re}")
        return "", _BOT_USERNAME_SOURCE_NONE


def _resolve_bot_username(repo_key: str) -> str:
    return _resolve_bot_username_info(repo_key)[0]


def _probe_bot_username_on_platform(repo_key: str, username: str) -> tuple[bool, str]:
    try:
        from src.kernel.token_service import get_bot_identity_token
        _token = get_bot_identity_token(repo_key) or ""
    except Exception as _te:
        log.warning(f"BOT_USERNAME validate skipped (token lookup failed): repo={repo_key} err={_te}")
        return True, f"{_BOT_USERNAME_FAIL_OPEN_PREFIX}token_lookup_error"
    if not _token:
        log.warning(f"BOT_USERNAME validate skipped (no bot token): repo={repo_key} candidate={username}")
        return True, f"{_BOT_USERNAME_FAIL_OPEN_PREFIX}no_token"
    try:
        from src.kernel.repo_key import to_repo_key
        from src.domains.runtime.vcs.api_client import create_client
        _client = create_client(to_repo_key(repo_key), _token)
        _data = _client.get_user(username, timeout=_BOT_USERNAME_VALIDATE_TIMEOUT)
    except Exception as _ne:
        log.warning(f"BOT_USERNAME validate fail-open (network error): repo={repo_key} candidate={username} err={_ne}")
        return True, f"{_BOT_USERNAME_FAIL_OPEN_PREFIX}network_error"
    if not isinstance(_data, dict):
        return True, f"{_BOT_USERNAME_FAIL_OPEN_PREFIX}unexpected_response"
    _err = str(_data.get("error") or "")
    if _err:
        _status = _data.get("status_code")
        if _status == _BOT_USERNAME_HTTP_NOT_FOUND or str(_BOT_USERNAME_HTTP_NOT_FOUND) in _err:
            return False, _BOT_USERNAME_REASON_NOT_FOUND
        log.warning(f"BOT_USERNAME validate fail-open (api error): repo={repo_key} candidate={username} err={_err}")
        return True, f"{_BOT_USERNAME_FAIL_OPEN_PREFIX}api_error:{_err}"
    _type = ""
    for _field in _BOT_USERNAME_FIELDS_TYPE:
        _type = str(_data.get(_field) or "").strip().lower()
        if _type:
            break
    if _type in _BOT_USERNAME_ORG_TYPES:
        return False, _BOT_USERNAME_REASON_ORGANIZATION
    _login = ""
    for _field in _BOT_USERNAME_FIELDS_LOGIN:
        _login = str(_data.get(_field) or "").strip()
        if _login:
            break
    if not _login:
        return False, _BOT_USERNAME_REASON_NOT_FOUND
    for _flag in _BOT_USERNAME_ASSIGNABLE_FLAGS:
        if _flag in _data:
            if not _flag_is_true(_data.get(_flag)):
                return False, _BOT_USERNAME_REASON_NOT_ASSIGNABLE
            break
    _state = str(_data.get("state") or "").strip().lower()
    if _flag_is_true(_data.get("blocked")) or _state in _BOT_USERNAME_BLOCKED_STATES:
        return False, _BOT_USERNAME_REASON_NOT_ASSIGNABLE
    return True, _BOT_USERNAME_REASON_OK


def _validate_bot_username(repo_key: str, username: str) -> tuple[bool, str]:
    _name = str(username or "").strip()
    if not _name:
        return False, _BOT_USERNAME_REASON_EMPTY
    _key = (str(repo_key or ""), _name)
    _now = time.time()
    with _bot_username_validation_lock:
        _hit = _bot_username_validation_cache.get(_key)
        if _hit and _hit[0] > _now:
            return _hit[1], _hit[2]
        _expired = [k for k, v in _bot_username_validation_cache.items() if v[0] <= _now]
        for _k in _expired:
            _bot_username_validation_cache.pop(_k, None)
    _valid, _reason = _probe_bot_username_on_platform(repo_key, _name)
    if not str(_reason).startswith(_BOT_USERNAME_FAIL_OPEN_PREFIX):
        _expiry = time.time() + _BOT_USERNAME_VALIDATE_TTL
        with _bot_username_validation_lock:
            _bot_username_validation_cache[_key] = (_expiry, _valid, _reason)
    return _valid, _reason


def _configured_bot_email_info(repo_key: str, bot_username: str, bot_source: str) -> tuple[str, str]:
    _name = str(bot_username or "").strip()
    if not _name:
        return "", _BOT_EMAIL_SOURCE_NONE
    _src_map = {
        _BOT_USERNAME_SOURCE_MANAGED: _BOT_EMAIL_SOURCE_MANAGED,
        _BOT_USERNAME_SOURCE_GLOBAL: _BOT_EMAIL_SOURCE_GLOBAL,
        _BOT_USERNAME_SOURCE_EXPLICIT: _BOT_EMAIL_SOURCE_EXPLICIT,
    }
    return f"{_name}@{_BOT_EMAIL_DOMAIN}", _src_map.get(bot_source, _BOT_EMAIL_SOURCE_NONE)


def _resolve_bot_email_info(repo_key: str, bot_username: str, bot_source: str) -> tuple[str, str]:
    _email, _source = _configured_bot_email_info(repo_key, bot_username, bot_source)
    if _email:
        return _email, _source
    return _BOT_FALLBACK_EMAIL, _BOT_EMAIL_SOURCE_FALLBACK


def _resolve_git_commit_identity(bot_name: str, bot_source: str,
                                 bot_email: str, bot_email_source: str) -> tuple:
    if bot_name:
        _name, _name_src = bot_name, bot_source
    else:
        _name, _name_src = _BOT_FALLBACK_USERNAME, _BOT_USERNAME_SOURCE_FALLBACK
    if bot_email:
        _email, _email_src = bot_email, bot_email_source
    else:
        _email, _email_src = _BOT_FALLBACK_EMAIL, _BOT_EMAIL_SOURCE_FALLBACK
    return _name, _email, _name_src, _email_src


def _inject_bot_agent_env(env_extra: dict, repo_key: str, agent_type: str,
                          agent_logs: "list | None" = None) -> str:
    _bot_source = _BOT_USERNAME_SOURCE_NONE
    _bot_name = ""
    try:
        if "BOT_USERNAME" in env_extra:
            _existing_bot = str(env_extra.get("BOT_USERNAME") or "").strip()
            _bot_name = _existing_bot
            _bot_source = (_BOT_USERNAME_SOURCE_EXPLICIT if _existing_bot
                           else _BOT_USERNAME_SOURCE_NONE)
        else:
            _resolved, _bot_source = _resolve_bot_username_info(repo_key)
            if _resolved:
                _valid, _reason = _validate_bot_username(repo_key, _resolved)
                if _valid:
                    _bot_name = _resolved
                else:
                    log.warning(
                        "BOT_USERNAME invalid, keep empty (degrade): repo_key=%s "
                        "source=%s candidate=%s reason=%s",
                        repo_key, _bot_source, _resolved, _reason)
    except Exception as _be:
        log.warning(f"BOT_USERNAME inject skipped: repo={repo_key} err={_be}")
        _bot_name, _bot_source = "", _BOT_USERNAME_SOURCE_NONE
    _bot_name = str(_bot_name or "").strip()
    if not _bot_name:
        log.warning(
            "BOT_USERNAME empty, non-git consumers degrade: repo_key=%s agent_type=%s",
            repo_key, agent_type)
    env_extra["BOT_USERNAME"] = _bot_name
    try:
        env_extra.setdefault("AGENT_NAME", get_agent_display_name(agent_type))
    except Exception:
        pass

    _bot_email = ""
    _bot_email_source = _BOT_EMAIL_SOURCE_NONE
    try:
        _existing_email = str(env_extra.get("BOT_EMAIL") or "").strip()
        if _existing_email:
            _bot_email = _existing_email
            _bot_email_source = _BOT_EMAIL_SOURCE_EXPLICIT
        else:
            _bot_email, _bot_email_source = _resolve_bot_email_info(
                repo_key, _bot_name, _bot_source)
    except Exception as _ee:
        log.warning(f"BOT_EMAIL inject skipped: repo={repo_key} err={_ee}")
        _bot_email, _bot_email_source = _BOT_FALLBACK_EMAIL, _BOT_EMAIL_SOURCE_FALLBACK
    if not _bot_email:
        _bot_email, _bot_email_source = _BOT_FALLBACK_EMAIL, _BOT_EMAIL_SOURCE_FALLBACK
    env_extra["BOT_EMAIL"] = _bot_email

    _git_name_src = _BOT_USERNAME_SOURCE_NONE
    _git_email_src = _BOT_EMAIL_SOURCE_NONE
    try:
        from src.domains.runtime.engine.repogit import is_git_agent as _is_git_agent
        _is_git = bool(_is_git_agent(agent_type))
    except Exception:
        _is_git = False
    if _is_git:
        _commit_name, _commit_email, _git_name_src, _git_email_src = (
            _resolve_git_commit_identity(_bot_name, _bot_source, _bot_email, _bot_email_source))
        env_extra["GIT_COMMIT_USERNAME"] = _commit_name
        env_extra["GIT_COMMIT_EMAIL"] = _commit_email
        env_extra["GIT_AUTHOR_NAME"] = _commit_name
        env_extra["GIT_AUTHOR_EMAIL"] = _commit_email
        env_extra["GIT_COMMITTER_NAME"] = _commit_name
        env_extra["GIT_COMMITTER_EMAIL"] = _commit_email
        env_extra[_GIT_IDENTITY_SOURCE] = _git_name_src
        env_extra[_GIT_IDENTITY_EMAIL_SOURCE] = _git_email_src

    env_extra[_BOT_USERNAME_ENV_SOURCE] = _bot_source
    env_extra[_BOT_EMAIL_ENV_SOURCE] = _bot_email_source
    log.info(
        "BOT_USERNAME_SOURCE=%s BOT_EMAIL_SOURCE=%s GIT_IDENTITY_SOURCE=%s "
        "GIT_IDENTITY_EMAIL_SOURCE=%s repo_key=%s agent_type=%s",
        _bot_source, _bot_email_source, _git_name_src, _git_email_src,
        repo_key, agent_type)
    if agent_logs is not None:
        try:
            for _type, _msg in (
                ("bot_username", f"BOT_USERNAME_SOURCE={_bot_source}"),
                ("bot_email", f"BOT_EMAIL_SOURCE={_bot_email_source}"),
                ("git_identity", f"GIT_IDENTITY_SOURCE={_git_name_src}"),
                ("git_identity_email", f"GIT_IDENTITY_EMAIL_SOURCE={_git_email_src}"),
            ):
                agent_logs.append({
                    "time": datetime.utcnow().isoformat(),
                    "type": _type,
                    "msg": _msg,
                })
        except Exception:
            pass
    return _bot_source


_PR_URL_NUMBER_RE = re.compile(r"/(?:merge_requests|pulls|pull)/(\d+)(?:[#/?]|$)")


def _numeric_value(value) -> str:
    from src.kernel.pr_scope import normalize_pr_number
    return normalize_pr_number(value)


def _pr_number_from_url(*values) -> str:
    for value in values:
        match = _PR_URL_NUMBER_RE.search(str(value or ""))
        if match and match.group(1) != "0":
            return match.group(1)
    return ""


_PR_NOTEABLE_TYPES = {"mergerequest", "merge_request", "pullrequest", "pull_request"}


def _is_note_on_merge_request(payload: dict) -> bool:
    return _noteable_type(payload) in _PR_NOTEABLE_TYPES


def _extract_pr_number(evt: dict, payload: dict, event_type: str) -> tuple[str, str]:
    payload = _as_payload_dict(payload)
    merge_req = payload.get("merge_request")
    pull_req = payload.get("pull_request")
    obj_attrs = payload.get("object_attributes")
    merge_req = merge_req if isinstance(merge_req, dict) else {}
    pull_req = pull_req if isinstance(pull_req, dict) else {}
    obj_attrs = obj_attrs if isinstance(obj_attrs, dict) else {}

    candidates = [
        payload.get("pr_number"),
        evt.get("_pr_sub_pr_number"),
    ]
    is_pr_entity = _is_pr_entity_event(event_type, payload)
    _note_hook_event = str(event_type or "").strip().lower() in _NOTE_HOOK_EVENT_TYPES
    note_ctx = _note_hook_event or _is_note_on_merge_request(payload)
    if is_pr_entity:
        issue_obj = payload.get("issue")
        _issue_pr = (issue_obj.get("number", issue_obj.get("iid"))
                     if isinstance(issue_obj, dict) and issue_obj.get("pull_request")
                     else None)
        if note_ctx and not _note_hook_event:
            candidates = []
            if _noteable_type(payload) != "issue":
                candidates.append(obj_attrs.get("noteable_iid"))
            candidates.extend([
                merge_req.get("iid"),
                merge_req.get("number"),
                pull_req.get("iid"),
                pull_req.get("number"),
            ])
            candidates.extend([
                evt.get("_pr_sub_pr_number"),
                payload.get("pr_number"),
            ])
            if _issue_pr is not None:
                candidates.append(_issue_pr)
        elif note_ctx:
            if _issue_pr is not None:
                candidates.append(_issue_pr)
            candidates.extend([
                merge_req.get("iid"),
                merge_req.get("number"),
                pull_req.get("iid"),
                pull_req.get("number"),
            ])
            if _noteable_type(payload) != "issue":
                candidates.append(obj_attrs.get("noteable_iid"))
        else:
            if _issue_pr is not None:
                candidates.append(_issue_pr)
            candidates.extend([
                pull_req.get("number"),
                pull_req.get("iid"),
                merge_req.get("number"),
                merge_req.get("iid"),
                obj_attrs.get("iid"),
            ])
    for value in candidates:
        num = _numeric_value(value)
        if num:
            return num, "payload"

    if is_pr_entity:
        url_num = _pr_number_from_url(
            obj_attrs.get("url"),
            merge_req.get("web_url"),
            merge_req.get("url"),
            pull_req.get("web_url"),
            pull_req.get("url"),
        )
        if url_num:
            return url_num, "url"
    return "", ""


_REVIEW_REF_PR_RE = re.compile(r"PR\s*#\s*(\d+)", re.IGNORECASE)


def _pr_number_from_review_references(references) -> str:
    for _match in _REVIEW_REF_PR_RE.finditer(str(references or "")):
        _num = _numeric_value(_match.group(1))
        if _num:
            return _num
    return ""


def _read_review_point_references(repo_key: str, issue_number) -> str:
    _n = _native_issue_number(issue_number)
    if not repo_key or not _n:
        return ""
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT status, review_refs FROM issue "
                "WHERE repo_key=? AND issue_number=?",
                (repo_key, _n))
            row = c.fetchone()
        if not row:
            return ""
        if str(row[0] or "").strip() != "pending_review":
            return ""
        return str(row[1] or "").strip()
    except Exception as e:
        log.warning(f"Pipeline env: read review_point.references failed "
                    f"(repo={repo_key}, issue=#{issue_number}): {e}")
        return ""


_PR_SUB_ISSUE_ID_NUM_RE = re.compile(r"^pr_(\d+)(?:_|$)")


def _pr_number_from_pr_sub_issue_id(value) -> str:
    match = _PR_SUB_ISSUE_ID_NUM_RE.match(str(value or "").strip().lstrip("#"))
    if not match or match.group(1) == "0":
        return ""
    return match.group(1)


def _pr_sub_env_context(evt: dict, payload: dict, issue_num: str) -> bool:
    if (evt.get("_pr_sub_scene_id") or evt.get("_pr_sub_pr_number")
            or evt.get("_pr_sub_linked_issue")):
        return True
    if isinstance(payload, dict) and payload.get("_pr_sub_linked_issue") not in (None, ""):
        return True
    return str(issue_num or "").startswith("pr_")


def _pr_sub_linked_issue_num(evt: dict, payload: dict) -> str:
    for candidate in (
        evt.get("_pr_sub_linked_issue"),
        (payload or {}).get("_pr_sub_linked_issue") if isinstance(payload, dict) else "",
    ):
        value = str(candidate or "").strip().lstrip("#")
        if _is_native_issue_ident(value):
            return value
    return ""


def _repo_token_for_linked_issue(repo_key: str) -> str:
    try:
        from src.domains.mgmt.public import get_repo_token_with_refresh
        return get_repo_token_with_refresh(repo_key) or ""
    except Exception:
        return ""


def _resolve_pre_issue_id(event_type: str, payload: dict, repo_key: str,
                          evt_issue_id: str = "", api_token: str = "",
                          reason_out: dict | None = None) -> str:
    if not isinstance(payload, dict):
        payload = {}
    if event_type == "pull_request_merged":
        try:
            return str(resolve_merged_issue_id(payload, repo_key, api_token) or "").strip()
        except Exception:
            return ""
    if event_type in PR_EVENT_TYPES or _is_pr_entity_event(event_type, payload):
        try:
            return str(resolve_pr_issue_id(payload, api_token, repo_key=repo_key,
                                           reason_out=reason_out) or "").strip()
        except Exception:
            return ""
    return str(resolve_issue_id(payload) or evt_issue_id or "").strip()
_PR_TICKET_ENV_RE = re.compile(r"pr_\d+(?:_[A-Za-z0-9._-]+)?")


def _mark_pr_issue_unlinked(env_extra: dict, reason: str = "") -> None:
    env_extra["ISSUE_NUMBER"] = ""
    env_extra["ISSUE_NUMBER_MISSING"] = "1"
    env_extra["ISSUE_LINKED"] = "0"
    env_extra["ISSUE_LINK_MISSING_REASON"] = reason or "missing_related_issue"
    env_extra.pop("GRAPE_ISSUE_ID", None)


def _inject_issue_pr_env(env_extra: dict, evt: dict, repo_key: str,
                         agent_type: str = "") -> None:
    _payload = _as_payload_dict(evt.get("payload", {}))
    _event_type = str(evt.get("type", "") or evt.get("event_type", "") or "")
    _issue_num = str(evt.get("issue_id", "") or (_payload.get("issue_number", "") if isinstance(_payload, dict) else "") or "").lstrip("#")
    _pr_sub_ctx = _pr_sub_env_context(evt, _payload, _issue_num)
    _is_pr_event = _pr_sub_ctx or _is_pr_entity_event(_event_type, _payload)
    _effective_issue_num = (
        _issue_num if _is_native_issue_ident(_issue_num)
        else (_pr_sub_linked_issue_num(evt, _payload) if _pr_sub_ctx else ""))
    _unlinked_reason = str(evt.get("_issue_link_missing_reason") or "").strip()
    if _effective_issue_num:
        env_extra["ISSUE_NUMBER"] = _effective_issue_num
        _card_id, _card_source = resolve_issue_card_id_traced(
            repo_key, _effective_issue_num)
        if not _card_id:
            try:
                from src.domains.runtime.issues_center import ensure_issue_task
                _oa = (evt.get("payload", {}) or {}).get("object_attributes", {})
                _t = str(evt.get("title", "") or (isinstance(_oa, dict) and _oa.get("title", "") or "") or "")
                ensure_issue_task(repo_key, _native_issue_number(_effective_issue_num), title=_t, event_type=evt.get("event_type", ""))
                _card_id, _card_source = resolve_issue_card_id_traced(
                    repo_key, _effective_issue_num)
                if _card_id:
                    _card_source = ISSUE_ID_SOURCE_DB_BACKFILL
                    log.info(f"Pipeline env: issue #{_effective_issue_num} card row missing, backfilled id={_card_id} (Issue #667)")
            except Exception as _e:
                log.warning(f"Pipeline env: backfill issue card #{_effective_issue_num} failed: {_e}")
        emit_issue_id_env(env_extra, repo_key, _card_id, _card_source,
                          _effective_issue_num, where="Pipeline env")
    elif _PR_TICKET_ENV_RE.fullmatch(_issue_num):
        env_extra["GRAPE_PR_TICKET_ID"] = _issue_num
        if _is_pr_event:
            _mark_pr_issue_unlinked(env_extra, _unlinked_reason)
        log.info(f"Pipeline env: PR subscription ticket '{_issue_num}', inject GRAPE_PR_TICKET_ID "
                 f"(ISSUE_NUMBER explicitly empty, Issue #6944)")
    elif _is_pr_event:
        _mark_pr_issue_unlinked(env_extra, _unlinked_reason)
        log.info(f"Pipeline env: PR has no linked Issue "
                 f"(issue_id='{_issue_num or '-'}', repo={repo_key}, pr_sub={_pr_sub_ctx}); "
                 f"ISSUE_NUMBER explicitly empty (Issue #5468/#6944)")
    elif _issue_num:
        log.info(f"Pipeline env: non-numeric issue_id '{_issue_num}', skip ISSUE_NUMBER/GRAPE_ISSUE_ID injection (Issue #528)")
    _pr_num, _pr_source = _extract_pr_number(evt, _payload, _event_type)
    if not _pr_num and _pr_sub_ctx:
        _pseudo_pr = _pr_number_from_pr_sub_issue_id(_issue_num)
        if _pseudo_pr:
            _pr_num, _pr_source = _pseudo_pr, "pr_sub_issue_id"
    if _pr_num and _pr_source == "url" and not _pr_number_exists(repo_key, _pr_num):
        log.warning(f"Pipeline env: PR #{_pr_num} resolved from event URL does not exist "
                    f"(issue=#{_issue_num or '-'} repo={repo_key}); skip PR_NUMBER injection")
        _pr_num, _pr_source = "", ""
    if not _pr_num and str(_event_type or "").strip().lower() == "issue_comment":
        _refs = _read_review_point_references(repo_key, _issue_num)
        _ref_pr = _pr_number_from_review_references(_refs)
        if _ref_pr:
            _pr_num, _pr_source = _ref_pr, "review_references"
        elif _refs:
            log.info(f"Pipeline env: issue_comment review_point.references has no usable "
                     f"PR number (issue=#{_issue_num or '-'}, repo={repo_key}); "
                     f"PR_NUMBER stays empty")
        else:
            log.info(f"Pipeline env: issue_comment has no in-place review_point.references "
                     f"(issue=#{_issue_num or '-'}, repo={repo_key}); PR_NUMBER stays empty")
    if _pr_num:
        env_extra["PR_NUMBER"] = _pr_num
        if _pr_source == "url":
            log.info(f"Pipeline env: PR #{_pr_num} resolved from event URL (Issue #1579)")
        elif _pr_source == "review_references":
            log.info(f"Pipeline env: PR #{_pr_num} resolved from issue_comment "
                     f"review_point.references (issue=#{_issue_num or '-'}, repo={repo_key})")
        elif _pr_source == "pr_sub_issue_id":
            log.info(f"Pipeline env: PR #{_pr_num} resolved from PR subscription "
                     f"pseudo issue_id (issue_id='{_issue_num}', repo={repo_key}; Issue #5468)")
        _head_sha = resolve_pr_head_sha(evt)
        _head_ref = resolve_pr_head_ref(evt)
        try:
            from src.domains.runtime.engine.a2a_sha_authority import (
                DELIVERY_SHA_SOURCE_API, DELIVERY_SHA_SOURCE_ANCHOR,
            )
        except Exception:
            DELIVERY_SHA_SOURCE_API = "pulls.get:head.sha"
            DELIVERY_SHA_SOURCE_ANCHOR = "pr_review.anchor:revalidated"
        _existing_sha = str(env_extra.get("GRAPE_REVIEW_HEAD_SHA") or "").strip()
        _existing_source = str(env_extra.get("GRAPE_REVIEW_HEAD_SHA_SOURCE") or "").strip()
        if _existing_sha and _existing_source in (
                DELIVERY_SHA_SOURCE_API, DELIVERY_SHA_SOURCE_ANCHOR):
            if _head_ref and not str(env_extra.get("GRAPE_REVIEW_HEAD_REF") or "").strip():
                env_extra["GRAPE_REVIEW_HEAD_REF"] = _head_ref
        else:
            _inspector = False
            try:
                from src.domains.runtime.engine.repogit import is_inspector_agent
                _inspector = bool(is_inspector_agent(agent_type))
            except Exception:
                _inspector = False
            _cached_source = str(evt.get("_pr_sub_head_sha_source") or "").strip()
            _cached_ref = str(evt.get("_pr_sub_head_ref") or "").strip()
            _live_sha = ""
            _live_ref = _cached_ref
            _head_source = _cached_source or "payload"
            if _inspector and not _cached_source:
                try:
                    from src.domains.runtime.engine.repogit import resolve_pr_head_from_api
                    _live = resolve_pr_head_from_api(repo_key, _pr_num) or {}
                    _live_sha = str(_live.get("sha") or "").strip()
                    _live_ref = str(_live.get("ref") or "").strip()
                    if _live_sha:
                        _head_source = DELIVERY_SHA_SOURCE_API
                    else:
                        _reason = str(_live.get("reason") or "no_head_sha")
                        if (_reason.startswith("pr_query_rejected")
                                or _reason.startswith("invalid_pr_number")):
                            log.error(
                                f"Pipeline env: PR #{_pr_num} live head rejected "
                                f"(issue=#{_issue_num or '-'} repo={repo_key}): {_reason}; "
                                f"keep payload head {(_head_sha or '-')[:12]} as degraded")
                        else:
                            log.warning(
                                f"Pipeline env: PR #{_pr_num} live head unresolved "
                                f"(issue=#{_issue_num or '-'} repo={repo_key}): {_reason}; "
                                f"keep payload head {(_head_sha or '-')[:12]}")
                        if _existing_sha:
                            _head_source = "payload:degraded:unverified_source"
                        else:
                            _head_source = f"payload:degraded:{_reason}"
                except Exception as _he:
                    if _existing_sha:
                        _head_source = "payload:degraded:unverified_source"
                    else:
                        _head_source = f"payload:degraded:pr_query_failed: {_he}"
                    log.warning(
                        f"Pipeline env: PR #{_pr_num} live head query failed "
                        f"(issue=#{_issue_num or '-'} repo={repo_key}): {_he}; "
                        f"keep payload head {(_head_sha or '-')[:12]}")
            _final_sha = _live_sha or _head_sha
            _final_ref = _live_ref or _head_ref
            if not _final_sha and _existing_sha:
                _final_sha = _existing_sha
                _final_ref = _final_ref or str(env_extra.get("GRAPE_REVIEW_HEAD_REF") or "").strip()
                _head_source = "payload:degraded:unverified_source"
            if _final_sha:
                env_extra["GRAPE_REVIEW_HEAD_SHA"] = _final_sha
                env_extra["GRAPE_REVIEW_HEAD_SHA_SOURCE"] = _head_source
                env_extra["GRAPE_REVIEW_HEAD_SHA_RESOLVED_AT"] = (
                    datetime.now(timezone.utc).isoformat())
            if _final_ref:
                env_extra["GRAPE_REVIEW_HEAD_REF"] = _final_ref
        try:
            from src.kernel.sha_snapshot import (
                TARGET_BASE_REF_ENV, inject_article_target_branch_env,
                non_ff_basis, target_base_ref_from_payload,
            )
            _base_sha = (non_ff_basis(_payload)
                         or non_ff_basis(evt.get("_env_extra") or {}))
            _base_ref = (target_base_ref_from_payload(_payload)
                         or target_base_ref_from_payload(evt.get("_env_extra") or {}))
            if _base_sha:
                env_extra.setdefault("GRAPE_TARGET_BASE_SHA", _base_sha)
            if _base_ref:
                env_extra.setdefault(TARGET_BASE_REF_ENV, _base_ref)
            inject_article_target_branch_env(
                env_extra,
                _base_ref or str(env_extra.get(TARGET_BASE_REF_ENV) or ""),
            )
        except Exception as _base_e:  # noqa: BLE001 - 快照缺失不阻断 env 组装
            log.debug(f"Pipeline env: target base sha resolve failed: {_base_e}")
    elif _pr_sub_ctx:
        # #7498(45759)：PR 订阅上下文仍取不到 PR 号（伪 id 也无法反解）→ 显式标注，
        # 消费方据 PR_NUMBER_MISSING 判定缺号，而不是把「缺失」读成「无 PR」。
        env_extra["PR_NUMBER_MISSING"] = "1"
        env_extra["PR_NUMBER_MISSING_REASON"] = "pr_sub_unresolved"
        log.warning(f"Pipeline env: PR subscription PR number unresolved "
                    f"(issue_id='{_issue_num or '-'}', repo={repo_key})")
    elif _is_pr_entity_event(_event_type, _payload):
        log.warning(f"Pipeline env: {_event_type or 'pr'} PR number parse failed "
                    f"(issue=#{_issue_num or '-'}, title={evt.get('title', '') or '-'})")
        env_extra["PR_NUMBER_PARSE_FAILED"] = "1"


def _validate_dispatch_env_contract(env_extra: dict, evt: dict, repo_key: str,
                                    seq="", agent_type: str = "") -> dict:
    missing: list = []
    corrected: list = []
    try:
        from src.kernel.repo_key import enforce_repo_identity_env
        corrected = enforce_repo_identity_env(env_extra, repo_key) or []
    except Exception as e:
        log.warning(f"Pipeline env contract: repo identity enforce skipped "
                    f"(repo={repo_key or '-'}, seq={seq or '-'}): {e}")
    _issue_ref = str((evt or {}).get("issue_id") or "").lstrip("#").strip()
    if _is_native_issue_ident(_issue_ref) \
            and not str(env_extra.get("ISSUE_NUMBER") or "").strip():
        missing.append("ISSUE_NUMBER")
    if corrected:
        env_extra["REPO_IDENTITY_CORRECTED"] = "1"
    if missing:
        env_extra["GRAPE_DISPATCH_ENV_MISSING"] = ",".join(missing)
    if missing or corrected:
        _alert_name = ("DISPATCH_ENV_CONTRACT_MISSING" if missing
                       else "DISPATCH_ENV_CONTRACT_CORRECTED")
        log.warning(
            "%s missing=%s corrected=%s repo=%s issue=%s "
            "seq=%s agent_type=%s", _alert_name, ",".join(missing) or "-",
            ",".join(corrected) or "-", repo_key or "-", _issue_ref or "-",
            seq or "-", agent_type or "-")
    return {"missing": missing, "corrected": corrected}


def _set_work_branch_env(env_extra: dict, work_branch: str) -> None:
    env_extra["GRAPE_WORK_BRANCH"] = work_branch
    env_extra.pop("GRAPE_WORK_BRANCH_MISSING", None)
    env_extra.pop("GRAPE_WORK_BRANCH_RESOLVE_FAILED", None)


def _resolve_dispatch_scene_id(repo_key: str, issue_id: str = "",
                               explicit: str = "", evt: dict | None = None) -> tuple:
    _cand = str(explicit or "").strip()
    if not _cand and isinstance(evt, dict):
        for _k in ("_pr_sub_scene_id", "scene_id", "_scene_id"):
            _cand = str(evt.get(_k) or "").strip()
            if _cand:
                break
    if _cand:
        try:
            from src.kernel.provider import get_mgmt_service as _get_mgmt_service
            _resolved = _get_mgmt_service().resolve_registered_scene_id(_cand, repo_key)
        except Exception:
            _resolved = ""
        if _resolved:
            return _resolved, "scene_override"
    if repo_key:
        _bound = ""
        if issue_id:
            try:
                _bound = _issue_authoritative_scene(repo_key, issue_id) or ""
            except Exception:
                _bound = ""
        try:
            from src.api.session_store import resolve_scene_id as _resolve_scene
            _resolved = _resolve_scene(repo_key, issue_id) or ""
        except Exception:
            _resolved = ""
        if _resolved:
            return _resolved, ("issue_scene" if _bound else "scene_declared")
        if _cand:
            try:
                from src.api.session_store import get_scene_work_branch
                if str(get_scene_work_branch(repo_key, scene_id=_cand) or "").strip():
                    return _cand, "scene_override"
            except Exception:
                pass
        try:
            from src.kernel.provider import get_mgmt_service as _get_mgmt_service
            _mgmt_contract = _get_mgmt_service()
            _dev = _mgmt_contract.get_repo_scene(repo_key) or ""
            if not _dev:
                _dev = _mgmt_contract.get_default_fallback_scene(repo_key) or ""
        except Exception:
            _dev = ""
        if _dev:
            return _dev, "scene_declared"
    return "", ""


def _event_a2a_payload(evt: dict | None) -> dict:
    if not isinstance(evt, dict):
        return {}
    _event_type = str(evt.get("type") or evt.get("event_type") or "").strip().lower()
    if _event_type not in ("a2a_event", "cross_scene_handoff"):
        return {}
    _payload = evt.get("payload")
    return _payload if isinstance(_payload, dict) else {}


def _event_payload_work_branch(evt: dict | None) -> str:
    _payload = _event_a2a_payload(evt)
    if not _payload:
        return ""
    _wb = str(_payload.get("work_branch") or "").strip()
    if _wb:
        return _wb
    _cc = _payload.get("carried_context")
    if isinstance(_cc, dict):
        return str(_cc.get("work_branch") or "").strip()
    return ""


def _event_payload_source_scene(evt: dict | None) -> str:
    _payload = _event_a2a_payload(evt)
    if not _payload:
        return ""
    _sid = str(_payload.get("source_scene_id") or "").strip()
    if _sid:
        return _sid
    _cc = _payload.get("carried_context")
    if isinstance(_cc, dict):
        return str(_cc.get("source_scene_id") or "").strip()
    return ""


def _persist_event_a2a_baseline_payload(env_extra: dict, evt: dict | None,
                                     seq, repo_key: str = "") -> None:
    if not seq:
        return
    _payload = _event_a2a_payload(evt)
    if not _payload:
        return
    _updates = {}
    _sid = str(_payload.get("source_scene_id") or "").strip() or str(
        (env_extra or {}).get("GRAPE_WORK_BRANCH_SOURCE_SCENE_ID") or "").strip() or str(
        (env_extra or {}).get("GRAPE_SCENE_ID") or "").strip()
    _wb = str(_payload.get("work_branch") or "").strip() or str(
        (env_extra or {}).get("GRAPE_WORK_BRANCH") or "").strip()
    if _sid and not str(_payload.get("source_scene_id") or "").strip():
        _payload["source_scene_id"] = _sid
        _updates["source_scene_id"] = _sid
    if _wb and not str(_payload.get("work_branch") or "").strip():
        _payload["work_branch"] = _wb
        _updates["work_branch"] = _wb
    if _updates:
        try:
            from src.domains.runtime.event_store import merge_event_payload
            merge_event_payload(int(seq), _updates)
        except Exception as _pe:
            log.warning(f"Pipeline: a2a baseline payload sync failed seq={seq} "
                        f"repo={repo_key or '-'}: {_pe}")


def _inject_work_branch_env(env_extra: dict, repo_key: str, issue_id: str = "",
                            where: str = "", scene_id: str = "",
                            scene_id_override: str = "",
                            evt: dict | None = None) -> None:
    _where = f" ({where})" if where else ""
    _payload_wb = _event_payload_work_branch(evt)
    _payload_scene = _event_payload_source_scene(evt)
    if _payload_wb:
        env_extra["GRAPE_WORK_BRANCH_PAYLOAD"] = _payload_wb
    if _payload_scene:
        env_extra["GRAPE_WORK_BRANCH_SOURCE_SCENE_ID"] = _payload_scene
    _declared_wb = ""
    _declared_source = ""
    try:
        if repo_key:
            _sid, _src = _resolve_dispatch_scene_id(
                repo_key, issue_id,
                explicit=(scene_id or scene_id_override or _payload_scene), evt=evt)
            if _sid:
                try:
                    from src.api.session_store import get_scene_work_branch
                    _declared_wb = str(get_scene_work_branch(repo_key, scene_id=_sid) or "").strip()
                except Exception:
                    _declared_wb = ""
                if _declared_wb:
                    _declared_source = _src or "scene_declared"
        if not _declared_wb:
            from src.domains.runtime.engine.repogit import _read_scene_work_branch
            _declared_wb = str(_read_scene_work_branch(repo_key, issue_id) or "").strip()
            if _declared_wb:
                _declared_source = _declared_source or "issue_scene"
    except Exception as _wb_e:
        if _payload_wb:
            _set_work_branch_env(env_extra, _payload_wb)
            env_extra["GRAPE_WORK_BRANCH_SOURCE"] = "payload"
            env_extra.pop("GRAPE_WORK_BRANCH_MISSING", None)
            env_extra.pop("GRAPE_WORK_BRANCH_RESOLVE_FAILED", None)
            log.warning(f"Pipeline env{_where}: GRAPE_WORK_BRANCH declared resolve failed "
                        f"(repo={repo_key or '-'}, issue={issue_id or '-'}): {_wb_e}; "
                        f"using payload baseline '{_payload_wb}'")
            return
        env_extra["GRAPE_WORK_BRANCH_RESOLVE_FAILED"] = "1"
        env_extra.pop("GRAPE_WORK_BRANCH_MISSING", None)
        log.warning(f"Pipeline env{_where}: GRAPE_WORK_BRANCH resolve failed "
                    f"(repo={repo_key or '-'}, issue={issue_id or '-'}): {_wb_e}")
        return
    if _declared_wb:
        if _payload_wb and _payload_wb != _declared_wb:
            log.warning(f"Pipeline env{_where}: GRAPE_WORK_BRANCH inconsistent "
                        f"(payload='{_payload_wb}', declared='{_declared_wb}'); "
                        f"using declared scene baseline")
        _set_work_branch_env(env_extra, _declared_wb)
        env_extra["GRAPE_WORK_BRANCH_SOURCE"] = _declared_source or "scene_declared"
    elif _payload_wb:
        _set_work_branch_env(env_extra, _payload_wb)
        env_extra["GRAPE_WORK_BRANCH_SOURCE"] = "payload"
    else:
        env_extra["GRAPE_WORK_BRANCH_MISSING"] = "1"
        env_extra.pop("GRAPE_WORK_BRANCH_RESOLVE_FAILED", None)
        env_extra.pop("GRAPE_WORK_BRANCH_SOURCE", None)


def _inject_baseline_resolution_env(env_extra: dict, evt: dict, repo_key: str,
                                    issue_id: str = "", agent_type: str = "",
                                    where: str = "") -> None:
    if str(agent_type or "").strip().lower() != "coding":
        return
    from src.kernel.baseline_resolution import (
        ANNOTATION_CONFLICT_FIELD, ANNOTATION_PRIORITY_FIELD, ANNOTATION_REASON_FIELD,
        ANNOTATION_SOURCE_FIELD, ANNOTATION_VALUES_FIELD, REASON_ALIGNED,
        resolve_dispatch_baseline,
    )
    _scene_wb = ""
    if repo_key:
        try:
            from src.domains.runtime.engine.repogit import _read_scene_work_branch
            _scene_wb = (_read_scene_work_branch(
                repo_key, issue_id,
                scene_id=str(env_extra.get("GRAPE_SCENE_ID") or "")) or "").strip()
        except Exception as _b_e:
            log.debug(f"Pipeline env ({where or '-'}): scene work branch lookup "
                      f"failed repo={repo_key}: {_b_e}")
    _payload = evt.get("payload") if isinstance(evt, dict) else {}
    if not isinstance(_payload, dict):
        _payload = {}
    try:
        from src.kernel.sha_snapshot import target_base_ref_from_payload
        _target_ref = (str(env_extra.get("GRAPE_TARGET_BASE_REF") or "").strip()
                       or target_base_ref_from_payload(_payload))
    except Exception:
        _target_ref = str(env_extra.get("GRAPE_TARGET_BASE_REF") or "").strip()
    try:
        _resolution = resolve_dispatch_baseline(
            delivery_ref=_scene_wb,
            work_branch=str(env_extra.get("GRAPE_WORK_BRANCH") or ""),
            target_base_ref=_target_ref,
            resolved_sha=str(env_extra.get("GRAPE_TARGET_BASE_SHA") or ""),
            sha_source=str(env_extra.get("GRAPE_TARGET_BASE_SHA_SOURCE") or ""),
            sha_error=str(env_extra.get("GRAPE_TARGET_BASE_SHA_ERROR") or ""))
    except Exception as _r_e:
        log.warning(f"Pipeline env ({where or '-'}): baseline resolve failed "
                    f"repo={repo_key or '-'}: {_r_e}")
        return
    env_extra["GRAPE_BASELINE_REASON"] = _resolution.get(ANNOTATION_REASON_FIELD, "")
    env_extra["GRAPE_BASELINE_SOURCE"] = _resolution.get(ANNOTATION_SOURCE_FIELD, "")
    env_extra["GRAPE_BASELINE_PRIORITY"] = _resolution.get(ANNOTATION_PRIORITY_FIELD, "")
    env_extra["GRAPE_BASELINE_RESOLVED_REF"] = str(
        _resolution.get("target_base_ref") or "")
    env_extra["GRAPE_BASELINE_CONFLICT"] = (
        "1" if _resolution.get(ANNOTATION_CONFLICT_FIELD) else "")
    try:
        env_extra["GRAPE_BASELINE_VALUES"] = json.dumps(
            _resolution.get(ANNOTATION_VALUES_FIELD) or {}, ensure_ascii=False)
    except Exception:
        pass
    _resolved_ref = env_extra["GRAPE_BASELINE_RESOLVED_REF"]
    _injected = str(env_extra.get("GRAPE_WORK_BRANCH") or "").strip()
    if _resolved_ref:
        _set_work_branch_env(env_extra, _resolved_ref)
    if _resolved_ref and not _target_ref:
        env_extra["GRAPE_TARGET_BASE_REF"] = _resolved_ref
    _reason = _resolution.get(ANNOTATION_REASON_FIELD)
    if _reason in ("baseline_conflict", "baseline_undeclared"):
        log.warning(
            "DISPATCH_BASELINE_%s repo=%s seq=%s agent=%s resolved=%s "
            "delivery=%s work=%s target_base_ref=%s sha=%s error=%s",
            str(_reason or "-").upper(),
            repo_key or "-", (evt or {}).get("seq", "-") or "-",
            agent_type or "-", _resolved_ref or "-",
            _scene_wb or "-", _injected or "-", _target_ref or "-",
            str(env_extra.get("GRAPE_TARGET_BASE_SHA") or "-")[:12],
            _resolution.get("target_base_sha_error") or "-")
    elif _reason != REASON_ALIGNED:
        log.debug(
            "DISPATCH_BASELINE_%s repo=%s resolved=%s error=%s",
            str(_reason or "-").upper(), repo_key or "-", _resolved_ref or "-",
            _resolution.get("target_base_sha_error") or "-")


DEFAULT_TASK_PYTHON = "/opt/grape/.venv/bin/python"


def _resolve_task_python() -> str:
    for _key in ("GRAPE_TASK_PYTHON", "GRAPE_PYTHON"):
        _val = (os.environ.get(_key) or "").strip()
        if _val:
            return _val
    try:
        from src.domains.runtime.engine.os_adapter import install_dir, venv_python
        _cand = venv_python(install_dir())
        if _cand and os.path.isfile(_cand):
            return _cand
    except Exception:
        pass
    return DEFAULT_TASK_PYTHON


def _inject_task_python_env(env_extra: dict, agent_type: str = "") -> None:
    """向 qa 任务 env 注入 GRAPE_PYTHON（Issue #5317，不覆盖显式值）。

    仅 qa 任务需要解释器口径（静态取证脚本 / CI 复算用），避免影响其它 agent 的 env 契约。
    Issue #6890：派发侧只注入候选路径，存在性/可执行性由执行侧 ``validate_task_interpreter``
    在真正运行任务的主机上校验——派发主机与 worker/沙箱不一定是同一台，按派发主机判定会
    误回退到沙箱里不存在的路径。
    """
    if str(agent_type or "").strip().lower() != "qa":
        return
    from src.domains.runtime.pipeline.dispatch_env_declaration import (
        append_dispatch_env_audit,
        runtime_interpreter_record,
    )
    _py = (env_extra.get("GRAPE_PYTHON") or "").strip() or _resolve_task_python()
    if not _py:
        return
    env_extra.setdefault("GRAPE_PYTHON", _py)
    append_dispatch_env_audit(env_extra, runtime_interpreter_record(interpreter=_py))


def _pr_num_for_evt(evt: dict) -> str:
    evt = evt or {}
    payload = _as_payload_dict(evt.get("payload") or {})
    event_type = str(evt.get("type") or evt.get("event_type") or "")
    return _extract_pr_number(evt, payload, event_type)[0]


def _prefetch_pr_scope(evt: dict, repo_key: str) -> None:
    if str(evt.get("type") or "") != "note_hook_pr":
        return
    payload = _as_payload_dict(evt.get("payload") or {})
    pr_num = _pr_num_for_evt(evt)
    if pr_num:
        evt["_pr_number"] = pr_num
        if not resolve_pr_head_sha(evt):
            try:
                from src.domains.runtime.vcs.api_client import create_client
                _tok = _get_repo_api_token(repo_key)
                if _tok:
                    _pr_detail = create_client(repo_key, _tok).get_pr(int(pr_num))
                    if isinstance(_pr_detail, dict) and "error" not in _pr_detail:
                        _head_sha = str((_pr_detail.get("head") or {}).get("sha")
                                        or _pr_detail.get("sha") or "").strip()
                        if _head_sha:
                            evt["_pr_sub_head_sha"] = _head_sha
                        from src.domains.runtime.vcs.pr_resync import remember_pull_context
                        remember_pull_context(repo_key, pr_num, _pr_detail)
            except Exception as _hs_e:
                log.warning(f"Pipeline: note_hook_pr head sha prefetch failed "
                            f"(repo={repo_key}, pr=#{pr_num}): {_hs_e}")
    files: dict = {}
    try:
        from src.domains.runtime.vcs.event_types import normalize_files, has_file_changes
        from src.domains.runtime.vcs.files_enrich import fetch_files_via_api
        files = normalize_files(payload)
        if not has_file_changes(files) and pr_num:
            token = _get_repo_api_token(repo_key)
            raw = fetch_files_via_api(evt.get("source") or "", payload, repo_key, token,
                                     pr_number=pr_num)
            files = normalize_files(raw)
        paths: list = []
        for bucket in ("added", "modified", "deleted"):
            for item in files.get(bucket) or []:
                _p = item.get("path") if isinstance(item, dict) else item
                if _p and _p not in paths:
                    paths.append(_p)
        evt["_pr_diff_files"] = paths
        evt["_pr_diff_truncated"] = bool(files.get("truncated"))
        if paths:
            log.info(f"Pipeline: note_hook_pr PR #{pr_num or '-'} diff files prefetched: {len(paths)}")
        else:
            log.warning(f"Pipeline: note_hook_pr PR #{pr_num or '-'} diff files unavailable "
                        f"(repo={repo_key}); scope declared without file list")
    except Exception as e:
        evt.setdefault("_pr_diff_files", [])
        log.warning(f"Pipeline: note_hook_pr diff prefetch failed (repo={repo_key}): {e}")


def _issue_description_text(payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    canonical_body = payload.get("_canonical_body")
    if canonical_body:
        return str(canonical_body)
    oa = payload.get("object_attributes")
    if isinstance(oa, dict):
        desc = oa.get("description")
        if desc:
            return str(desc)
    issue = payload.get("issue")
    if isinstance(issue, dict):
        body = issue.get("body")
        if body:
            return str(body)
    changes = payload.get("changes")
    if isinstance(changes, dict):
        body_change = changes.get("body")
        if isinstance(body_change, dict):
            for key in ("from", "to"):
                value = body_change.get(key)
                if value:
                    return str(value)
    return ""


def resolve_issue_id(payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    num = payload.get("issue_number", "")
    if num:
        return _norm_issue_id(num)
    _family = payload.get("_canonical_object_family")
    obj = payload.get("issue", {})
    if isinstance(obj, dict):
        if _family != "pr" and not obj.get("pull_request"):
            num = obj.get("number") or obj.get("iid") or ""
            if num:
                return _norm_issue_id(num)
    _is_pr = _is_pr_payload(payload)
    if not _is_pr:
        obj = payload.get("object_attributes", {})
        if isinstance(obj, dict):
            num = obj.get("number") or obj.get("iid") or obj.get("noteable_iid") or ""
            if num:
                return _norm_issue_id(num)
    return ""


def _comment_issue_ident(payload: dict) -> str:
    try:
        return str(resolve_issue_id(payload) or "").lstrip("#")
    except Exception:
        return ""


def _pr_body_commit_texts(obj: dict, pr_obj: dict, payload: dict) -> list:
    texts = []
    for source in (obj, pr_obj):
        if not isinstance(source, dict):
            continue
        for key in ("description", "body"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                texts.append(value)
    if isinstance(obj, dict) and isinstance(obj.get("last_commit"), dict):
        last = obj["last_commit"]
        for key in ("message", "title"):
            value = last.get(key)
            if isinstance(value, str) and value.strip():
                texts.append(value)
    commits = payload.get("commits") if isinstance(payload, dict) else None
    if isinstance(commits, list):
        for commit in commits:
            if not isinstance(commit, dict):
                continue
            for key in ("message", "title"):
                value = commit.get(key)
                if isinstance(value, str) and value.strip():
                    texts.append(value)
    return texts


def _declarative_issue_refs(texts, exclude_num: str = "") -> list:
    from src.domains.runtime.vcs.issue_ref_filter import extract_declarative_issue_nums

    _excl = str(exclude_num or "").strip().lstrip("#")
    _exclude_n = int(_excl) if _excl.isdigit() else None
    refs = []
    for text in texts or ():
        for number in extract_declarative_issue_nums(str(text or "")):
            if _exclude_n is not None and number == _exclude_n:
                continue
            norm = _norm_issue_id(number)
            if norm and norm not in refs:
                refs.append(norm)
    return refs


def _pr_title_issue_candidates(title: str, pr_self_num: str) -> list[str]:
    import re
    from src.domains.runtime.vcs.issue_ref_filter import extract_explicit_issue_nums

    out: list[str] = []
    for n in extract_explicit_issue_nums(title):
        if str(n) == pr_self_num and not re.search(rf"/issues/{n}(?!\d)", title):
            continue
        out.append(f"#{n}")
    return out


def _structured_pr_issue_refs(payload: dict) -> list[str]:
    out: list[str] = []
    if not isinstance(payload, dict):
        return out

    def _add(value):
        norm = _norm_issue_id(value)
        if norm and norm not in out:
            out.append(norm)

    def _add_container(value):
        if isinstance(value, list):
            for item in value:
                _add(item.get("number", item.get("iid")) if isinstance(item, dict) else item)
        elif isinstance(value, dict):
            _add(value.get("number", value.get("iid")))
        elif isinstance(value, str) and "#" in value:
            for match in re.finditer(r"#(\d+)", value):
                _add(match.group(1))

    holders = [payload, payload.get("object_attributes"),
               payload.get("pull_request"), payload.get("merge_request")]
    for holder in holders:
        if not isinstance(holder, dict):
            continue
        inner = holder.get("inner_issue_nums")
        from src.domains.runtime.vcs.issue_ref_filter import parse_inner_issue_nums
        for _num in parse_inner_issue_nums(inner):
            _add(str(_num))
        _add_container(holder.get("close_related_issue"))
        for key in ("closing_issues", "closes_issues", "linked_issues"):
            _add_container(holder.get(key))
        branch = holder.get("source_branch") or ""
        if not branch and isinstance(holder.get("head"), dict):
            branch = (holder.get("head") or {}).get("ref") or ""
        for match in re.finditer(r"issue[-_](\d+)", str(branch), re.IGNORECASE):
            _add(match.group(1))
    return out


def _merge_issue_candidates(*sources) -> list[str]:
    out: list[str] = []
    for source in sources:
        for num in source:
            if num not in out:
                out.append(num)
    return out


def _title_issue_candidate(title: str, issues, pr_self_num: str, *,
                           source: str, repo_key: str = "",
                           pr_number: str = "") -> str | None:
    title_candidates = _pr_title_issue_candidates(title, pr_self_num)
    if not title_candidates:
        return None
    combined = _merge_issue_candidates(
        title_candidates,
        _linked_issue_candidates(issues, exclude_num=pr_self_num))
    if len(combined) == 1:
        normed = _norm_issue_id(combined[0])
        log.info(f"Pipeline: {source} linked Issue from title/issues "
                 f"repo={repo_key or '-'} pr_number={pr_number or '-'} issue={normed}")
        return normed
    log.warning(f"Pipeline: {source} title/issues conflict, not adopted "
                f"(repo={repo_key or '-'} pr_number={pr_number or '-'} "
                f"candidates={','.join(combined)} reason=multiple_candidates)")
    return ""


def _sole_structured_pr_issue(payload: dict, *, source: str, repo_key: str = "",
                              pr_number: str = "",
                              reason_out: dict | None = None) -> str | None:
    refs = _structured_pr_issue_refs(payload)
    if len(refs) == 1:
        log.info(f"Pipeline: PR linked Issue from {source} structured link "
                 f"repo={repo_key or '-'} pr_number={pr_number or '-'} issue={refs[0]}")
        return refs[0]
    if len(refs) > 1:
        if reason_out is not None:
            reason_out["reason"] = "multiple_candidates"
        log.warning(f"Pipeline: PR {source} has multiple structured Issue links, "
                    f"not adopted (repo={repo_key or '-'} pr_number={pr_number or '-'} "
                    f"candidates={','.join(refs)} reason=multiple_candidates)")
        return ""
    return None


def resolve_pr_issue_id(payload: dict, api_token: str = "", repo_key: str = "",
                        reason_out: dict | None = None) -> str:
    import re

    if not isinstance(payload, dict):
        return ""

    _obj = payload.get("object_attributes", {})
    obj = _obj if isinstance(_obj, dict) else {}
    _pr = payload.get("pull_request", {}) or payload.get("merge_request", {})
    pr_obj = _pr if isinstance(_pr, dict) else {}
    _pr_self_num = str(obj.get("iid", obj.get("number", "")) or pr_obj.get("number", "") or pr_obj.get("iid", "")).lstrip("#")
    _is_note_hook = _noteable_type(payload) in ("mergerequest", "merge_request")
    if _is_note_hook:
        _note_pr = str(obj.get("noteable_iid", "") or pr_obj.get("iid", "") or "").lstrip("#")
        if _note_pr:
            _pr_self_num = _note_pr

    _structured = _sole_structured_pr_issue(
        payload, source="payload", repo_key=repo_key, pr_number=_pr_self_num,
        reason_out=reason_out)
    if _structured is not None:
        return _structured

    branch = obj.get("source_branch", "") or obj.get("ref", "")
    if not branch and isinstance(pr_obj.get("head"), dict):
        branch = (pr_obj.get("head") or {}).get("ref", "")
    if not branch:
        branch = pr_obj.get("source_branch", "")
    m = re.search(r'issue[-_](\d+)', str(branch))
    if m and m.group(1) != "0":
        branch_id = f"#{m.group(1)}"
        _branch_others = _merge_issue_candidates(
            _pr_title_issue_candidates(
                str(obj.get("title", "") or pr_obj.get("title", "") or ""), _pr_self_num),
            _linked_issue_candidates(payload.get("issues"), exclude_num=_pr_self_num))
        if any(num != branch_id for num in _branch_others):
            log.warning(f"pr issue ref conflict, branch wins: "
                        f"pr={_pr_self_num or '?'} branch={branch_id} others={_branch_others}")
        return branch_id

    title = obj.get("title", "") or pr_obj.get("title", "")
    _title_issue = _title_issue_candidate(
        title, payload.get("issues"), _pr_self_num, source="PR",
        repo_key=repo_key or "", pr_number=_pr_self_num or "")
    if _title_issue is not None:
        return _title_issue

    refs = _declarative_issue_refs(
        _pr_body_commit_texts(obj, pr_obj, payload), exclude_num=_pr_self_num)
    if len(refs) == 1:
        log.info(f"Pipeline: PR linked Issue from body/commit reference "
                 f"repo={repo_key or '-'} pr_number={_pr_self_num or '-'} issue={refs[0]}")
        return refs[0]
    if len(refs) > 1:
        if reason_out is not None:
            reason_out["reason"] = "multiple_candidates"
        log.warning(f"Pipeline: PR body/commit has multiple Issue references, not adopted "
                    f"(repo={repo_key or '-'} pr_number={_pr_self_num or '-'} "
                    f"candidates={','.join(refs)} reason=multiple_candidates)")

    _payload_candidates = _linked_issue_candidates(
        payload.get("issues"), exclude_num=_pr_self_num)
    if _payload_candidates:
        log.warning(f"Pipeline: PR payload issues are background references, not adopted "
                    f"(repo={repo_key or '-'} pr_number={_pr_self_num or '-'} "
                    f"candidates={','.join(_payload_candidates)} reason=background_reference)")

    pr_number = obj.get("iid", obj.get("number", "")) or pr_obj.get("number", "") or pr_obj.get("iid", "")
    if _is_note_hook:
        pr_number = obj.get("noteable_iid", "") or pr_number
    if pr_number and api_token:
        repo = payload.get("repository", {})
        repo_path = repo.get("full_name", "") if isinstance(repo, dict) else ""
        if not repo_path:
            repo_path = payload.get("project", {}).get("path_with_namespace", "") if isinstance(payload.get("project"), dict) else ""
        if repo_path and "/" in repo_path:
            try:
                from src.domains.runtime.vcs.api_client import create_client
                _c = create_client(repo_key or repo_path, api_token)
                try:
                    data = _c.get_pr(pr_number)
                except Exception as _detail_e:
                    log.warning(f"Pipeline: PR detail fetch failed, fallback to linked endpoint "
                                f"(repo={repo_key or repo_path} pr_number={_pr_self_num or pr_number} "
                                f"error={_detail_e})")
                    data = {}
                if not isinstance(data, dict) or "error" in data:
                    data = {}
                _structured = _sole_structured_pr_issue(
                    data, source="PR detail", repo_key=repo_key or repo_path,
                    pr_number=_pr_self_num or pr_number, reason_out=reason_out)
                if _structured is not None:
                    return _structured
                head = data.get("head", {}) or {}
                m = re.search(r'issue[-_](\d+)', str(head.get("ref", "")))
                _api_branch = f"#{m.group(1)}" if m and m.group(1) != "0" else ""
                _api_title = str(data.get("title", ""))
                _api_title_nums = _pr_title_issue_candidates(_api_title, _pr_self_num)
                _api_issues = _linked_issue_candidates(
                    data.get("issues"), exclude_num=_pr_self_num)
                if _api_branch:
                    _api_others = _merge_issue_candidates(_api_title_nums, _api_issues)
                    if any(num != _api_branch for num in _api_others):
                        log.warning(f"pr issue ref conflict, branch wins: "
                                    f"pr={_pr_self_num or pr_number} "
                                    f"branch={_api_branch} others={_api_others}")
                    return _api_branch
                _api_title_issue = _title_issue_candidate(
                    _api_title, data.get("issues"), _pr_self_num, source="PR detail",
                    repo_key=repo_key or repo_path,
                    pr_number=_pr_self_num or pr_number)
                if _api_title_issue is not None:
                    return _api_title_issue
                _detail_refs = _declarative_issue_refs(
                    _pr_body_commit_texts(data, data, data),
                    exclude_num=_pr_self_num)
                if len(_detail_refs) == 1:
                    return _detail_refs[0]
                if len(_detail_refs) > 1:
                    if reason_out is not None:
                        reason_out["reason"] = "multiple_candidates"
                    log.warning(f"Pipeline: PR detail body has multiple Issue references, "
                                f"not adopted (repo={repo_key or repo_path} "
                                f"pr_number={_pr_self_num or pr_number} "
                                f"candidates={','.join(_detail_refs)} "
                                f"reason=multiple_candidates)")
                _detail_candidates = _linked_issue_candidates(
                    data.get("issues"), exclude_num=_pr_self_num)
                if _detail_candidates:
                    log.warning(f"Pipeline: PR detail issues are background references, "
                                f"not adopted (repo={repo_key or repo_path} "
                                f"pr_number={_pr_self_num or pr_number} "
                                f"candidates={','.join(_detail_candidates)} "
                                f"reason=background_reference)")
                _linked_items = _c.pr_linked_issues(pr_number)
                _linked = _linked_issue_candidates(
                    _linked_items, exclude_num=_pr_self_num)
                if len(_linked) == 1:
                    return _linked[0]
                if len(_linked) > 1:
                    if reason_out is not None:
                        reason_out["reason"] = "multiple_candidates"
                    log.warning(f"Pipeline: PR linked-issue endpoint returns multiple "
                                f"candidates, not adopted (repo={repo_key or repo_path} "
                                f"pr_number={_pr_self_num or pr_number} "
                                f"candidates={','.join(_linked)} "
                                f"reason=multiple_candidates)")
            except Exception:
                return ""
    return ""


def _explicit_closing_issue_numbers(payload: dict) -> list[str]:
    out: list[str] = []
    if not isinstance(payload, dict):
        return out
    holders = [payload, payload.get("object_attributes"),
               payload.get("pull_request"), payload.get("merge_request")]
    for holder in holders:
        if not isinstance(holder, dict):
            continue
        for key in ("closing_issues", "closes_issues", "linked_issues"):
            items = holder.get(key)
            if not isinstance(items, list):
                continue
            for it in items:
                num = it.get("number", it.get("iid")) if isinstance(it, dict) else it
                norm = _norm_issue_id(num)
                if norm and norm not in out:
                    out.append(norm)
    return out


def _merged_issue_exists(repo_key: str, issue_number, client=None) -> bool:
    ident = str(issue_number or "").strip().lstrip("#")
    if not is_native_issue_ident(ident):
        return False
    if client is not None:
        try:
            numeric = int(ident)
        except (TypeError, ValueError):
            numeric = 0
        if numeric > 0:
            try:
                resp = client.get_issue(numeric)
                if isinstance(resp, dict) and "error" not in resp:
                    return True
            except Exception as e:
                log.warning(f"Pipeline: merged issue existence API check failed "
                            f"issue=#{ident}: {e}")
    try:
        from src.domains.runtime.pr_issue_auto_close import _issue_exists
        if _issue_exists(repo_key, ident):
            return True
    except Exception:
        pass
    try:
        from src.kernel.owner_db import db_pair
        _db, _lock = db_pair("runtime")
        with _lock:
            _c = _db.cursor()
            _c.execute(
                "SELECT 1 FROM issue_state WHERE repo_key=? AND issue_id IN (?, ?) LIMIT 1",
                (repo_key, f"#{ident}", ident))
            if _c.fetchone():
                return True
    except Exception:
        pass
    return False


def resolve_merged_issue_id(payload: dict, repo_key: str = "",
                            api_token: str = "") -> str:
    if not isinstance(payload, dict):
        return ""
    obj = payload.get("object_attributes", {}) or {}
    pr_obj = payload.get("pull_request") or payload.get("merge_request") or {}
    _self = str(obj.get("iid") or obj.get("number")
                or pr_obj.get("number") or "").strip().lstrip("#")

    cands: list[str] = []

    def _add(value):
        norm = _norm_issue_id(value)
        if norm and norm not in cands:
            cands.append(norm)

    for num in _explicit_closing_issue_numbers(payload):
        _add(num)

    pr_number = str(obj.get("iid") or obj.get("number")
                    or pr_obj.get("number") or "").strip().lstrip("#")
    if pr_number and repo_key:
        try:
            from src.domains.runtime.pr_issue_auto_close import registered_issue_numbers
            for num in registered_issue_numbers(repo_key, pr_number):
                _add(num)
        except Exception as e:
            log.warning(f"Pipeline: merged registered-issue read failed "
                        f"repo={repo_key} pr=#{pr_number}: {e}")

    client = None
    if pr_number and api_token:
        try:
            from src.domains.runtime.vcs.api_client import create_client
            client = create_client(repo_key, api_token)
            for it in client.pr_linked_issues(int(pr_number)) or []:
                _add(it.get("number", it.get("iid")) if isinstance(it, dict) else it)
        except Exception as e:
            log.info(f"Pipeline: merged linked-issue API unavailable "
                     f"repo={repo_key} pr=#{pr_number}: {e}")
            client = None

    valid: list[str] = []
    for num in cands:
        if _merged_issue_exists(repo_key, num, client):
            valid.append(num)
        else:
            log.info(f"Pipeline: merged association rejected — issue {num} not found "
                     f"(repo={repo_key} pr=#{pr_number or '-'})")
    if valid:
        return max(valid, key=lambda n: int(n.lstrip("#")) if n.lstrip("#").isdigit() else 0)

    import re as _re
    _branch = str(obj.get("source_branch", "") or "")
    if not _branch and isinstance(pr_obj.get("head"), dict):
        _branch = str((pr_obj.get("head") or {}).get("ref", "") or "")
    _title = str(obj.get("title", "") or pr_obj.get("title", "") or "")
    _structured: list[str] = []
    _m = _re.search(r"issue[-_](\d+)", _branch)
    if _m and _m.group(1) != "0":
        _structured.append(f"#{_m.group(1)}")
    if _title:
        from src.domains.runtime.event_store import (
            _extract_issue_id_from_link as _mrg_issue_link,
            _extract_entity_type_from_text as _mrg_entity_text)
        _title_issue = _mrg_issue_link(_title)
        if not _title_issue:
            _bare = _re.search(r"#(\d+)", _title)
            if _bare and _bare.group(1) != "0":
                _title_issue = f"#{_bare.group(1)}"
        if _title_issue:
            _num = _title_issue.lstrip("#")
            _is_self_ref = (_mrg_entity_text(_title) == "pull_request"
                            and _self and _num == _self)
            if not _is_self_ref:
                _structured.append(f"#{_num}")
    for num in _structured:
        norm = _norm_issue_id(num)
        if not norm or norm in cands:
            continue
        if _merged_issue_exists(repo_key, norm, client):
            return norm
        log.info(f"Pipeline: merged structured association rejected — issue {norm} "
                 f"not found (repo={repo_key} pr=#{pr_number or '-'})")
    return ""


_STAGE_EVENT_AGENT_MAP = {
    "issue_opened": {
        "vod": ROLE_ALIGNER, "issue": ROLE_PLANNER, "coding": ROLE_PLANNER,
        "qa": ROLE_PLANNER, "sre": ROLE_PLANNER, "pending_review": "", "done": "",
    },
    "issue_comment": {
        "vod": ROLE_ALIGNER, "issue": ROLE_PLANNER, "coding": ROLE_GENERATOR,
        "qa": ROLE_VALIDATOR, "sre": RELEASE_EVIDENCE,
        "pending_review": ROLE_PLANNER, "done": "",
    },
    "issue_updated": {
        "vod": ROLE_ALIGNER, "issue": ROLE_PLANNER, "coding": ROLE_PLANNER,
        "qa": ROLE_PLANNER, "sre": ROLE_PLANNER, "pending_review": "", "done": "",
    },
    "issue_labeled": {
        "vod": ROLE_ALIGNER, "issue": ROLE_PLANNER, "coding": ROLE_PLANNER,
        "qa": ROLE_PLANNER, "sre": ROLE_PLANNER, "pending_review": "", "done": "",
    },
    "pull_request_opened": {
        "vod": ROLE_PLANNER, "issue": ROLE_PLANNER, "coding": ROLE_GENERATOR,
        "qa": ROLE_VALIDATOR, "sre": RELEASE_EVIDENCE, "pending_review": "", "done": "",
    },
    "pull_request_updated": {
        "vod": ROLE_PLANNER, "issue": ROLE_PLANNER, "coding": ROLE_VALIDATOR,
        "qa": ROLE_VALIDATOR, "sre": RELEASE_EVIDENCE, "pending_review": "", "done": "",
    },
    "pull_request_merged": {
        "vod": ROLE_PLANNER, "issue": ROLE_PLANNER, "coding": ROLE_GENERATOR,
        "qa": RELEASE_EVIDENCE, "sre": RELEASE_EVIDENCE, "pending_review": "", "done": "",
    },
    "note_hook_pr": {
        "vod": ROLE_PLANNER, "issue": ROLE_PLANNER, "coding": ROLE_GENERATOR,
        "qa": ROLE_VALIDATOR, "sre": RELEASE_EVIDENCE, "pending_review": "", "done": "",
    },
    "pull_request_review": {
        "vod": ROLE_PLANNER, "issue": ROLE_PLANNER, "coding": ROLE_GENERATOR,
        "qa": ROLE_VALIDATOR, "sre": RELEASE_EVIDENCE, "pending_review": "", "done": "",
    },
}


def _resolve_issue_stage_agent(repo_key: str, event_type: str, payload: dict,
                               default_agent: str, pre_issue_id: str = "") -> str:
    from src.api.session_store import get_issue_stage_read

    if event_type == "issue_opened":
        return role_to_legacy(ENTRY_ROLE)

    if event_type not in ISSUE_EVENT_TYPES and event_type not in PR_EVENT_TYPES:
        return default_agent

    if event_type in PR_EVENT_TYPES:
        issue_id = pre_issue_id or resolve_pr_issue_id(payload, repo_key=repo_key) or ""
    else:
        issue_id = resolve_issue_id(payload) or ""
    if not issue_id:
        return default_agent

    st, _stage_read_failed = get_issue_stage_read(repo_key, issue_id)
    if not st:
        if event_type in _COMMENT_EVENT_TYPES and not _stage_read_failed:
            return ""
        return role_to_legacy(ENTRY_ROLE) if event_type in ISSUE_EVENT_TYPES else default_agent
    stage = st["stage"]

    from src.kernel.session_manager import db as _ck_db, db_lock as _ck_lock
    try:
        _ck_issue_num = str(issue_id).lstrip("#")
        if is_native_issue_ident(_ck_issue_num):
            with _ck_lock:
                _ck_c = _rt_db.cursor()
                _ck_c.execute("SELECT status FROM issue WHERE repo_key=? AND issue_number=? AND status='cancelled' LIMIT 1",
                              (repo_key, native_issue_number(_ck_issue_num)))
                if _ck_c.fetchone():
                    return ""
    except Exception as _ck_err:
        log.warning(f"Pipeline: cancelled-task check failed for {repo_key}/{issue_id}: {_ck_err} — defaulting to no-dispatch (safe fail)")
        return ""

    _row = _STAGE_EVENT_AGENT_MAP.get(event_type)
    _agent = (_row or {}).get(stage, "") if _row else ""

    if stage == "pending_review":
        _owner = (st.get("owner_agent") or "")
        _owner_role = to_role(_owner)
        if event_type == "note_hook_pr":
            if _owner_role in REVIEW_OWNERS:
                _agent = _owner
            elif not _owner:
                _agent = ROLE_VALIDATOR
            else:
                _agent = ""
        elif _agent and _owner_role in REVIEW_OWNERS:
            _agent = _owner
        elif event_type in _COMMENT_EVENT_TYPES and _owner and _owner_role not in REVIEW_OWNERS:
            _agent = ""

    if event_type == "pull_request_merged" and _merged_release_pending(repo_key, issue_id, st):
        if stage == "coding" and to_role(_agent) == ROLE_GENERATOR:
            _agent = RELEASE_EVIDENCE
            log.info(f"Pipeline: PR merged at coding stage + release pending "
                     f"→ route sre (issue={issue_id})")
        elif not _agent and stage == "pending_review":
            _agent = RELEASE_EVIDENCE
            log.info(f"Pipeline: PR merged + auto-closed issue still pending release "
                     f"→ route sre (issue={issue_id})")

    if event_type in _COMMENT_EVENT_TYPES and stage not in ("done", "pending_review"):
        try:
            from src.domains.runtime.pipeline.comment_semantic_routing import (
                classify_comment,
            )
            _sem = classify_comment(_comment_note_text(payload))
            if _sem.get("category"):
                log.info(f"Pipeline: comment semantic route issue={issue_id} "
                         f"stage={stage} -> {_sem['category']} "
                         f"({_sem.get('reason') or '-'})")
                _agent = _sem["category"]
        except Exception as _sem_e:
            log.warning(f"Pipeline: comment semantic route failed issue={issue_id}: {_sem_e}")

    return role_to_legacy(to_role(_agent))


def _merged_release_pending(repo_key: str, issue_id: str, stage_info: dict | None) -> bool:
    _stage = str((stage_info or {}).get("stage") or "").strip().lower()
    _owner = str((stage_info or {}).get("owner_agent") or "").strip().lower()
    if _stage in ("sre", "done"):
        return False
    if _stage == "pending_review":
        if _owner != "issue_closed":
            return False
    elif _stage not in ("qa", "coding"):
        return False
    try:
        from src.domains.runtime.issues_center import issue_pending_release
        return issue_pending_release(repo_key, issue_id)
    except Exception as _e:
        log.warning(f"Pipeline: merged release gate failed for {repo_key}/{issue_id}: {_e}")
        return False


def resolve_actor(payload: dict, evt: dict) -> str:
    actor = evt.get("actor", "")
    if actor:
        return actor
    for key in ("user", "sender"):
        obj = payload.get(key, {})
        if isinstance(obj, dict):
            _login = obj.get("username", obj.get("login", ""))
            if _login:
                return _login
    _comment = payload.get("comment", {})
    if isinstance(_comment, dict):
        _c_user = _comment.get("user", {})
        if isinstance(_c_user, dict):
            _login = _c_user.get("username", _c_user.get("login", ""))
            if _login:
                return _login
    _issue = payload.get("issue", {})
    if isinstance(_issue, dict):
        _i_user = _issue.get("user", {})
        if isinstance(_i_user, dict):
            _login = _i_user.get("username", _i_user.get("login", ""))
            if _login:
                return _login
    _pusher = payload.get("pusher", "")
    if _pusher and isinstance(_pusher, str):
        return _pusher
    return "unknown"


def resolve_pr_target_branch(evt: dict) -> str:
    branch = evt.get("branch") or ""
    if branch:
        return branch
    payload = evt.get("payload", {}) or {}
    obj = payload.get("object_attributes", {}) or {}
    pr_obj = payload.get("pull_request", {}) or payload.get("merge_request", {}) or {}
    _base = pr_obj.get("base", {}) or {}
    _b = obj.get("target_branch", "") or _base.get("ref", "") or pr_obj.get("target_branch", "")
    return str(_b or "").strip()


def _match_repo_subscription(repo_key: str, event_type: str, branch: str) -> str:
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT agent_type, subscribe_events FROM devops_agent_session WHERE repo_key=? AND subscribe_events IS NOT NULL AND subscribe_events!='' AND subscribe_events!='[]'",
                (repo_key,)
            )
            for row in c.fetchall():
                _agent, _raw = row[0], row[1]
                try:
                    subs = json.loads(_raw or "[]")
                except Exception:
                    continue
                if not isinstance(subs, list):
                    continue
                for s in subs:
                    if not isinstance(s, dict):
                        continue
                    if s.get("event_type") != event_type:
                        continue
                    _sb = str(s.get("branch", "") or "").replace("，", ",").strip()
                    _subs = [b.strip() for b in _sb.split(",") if b.strip()] if _sb else []
                    if _subs and branch not in _subs:
                        continue
                    return _agent
    except Exception as e:
        log.warning(f"Pipeline: repo subscription match failed: {e}")
    return ""


def _dispatch_pr_subscription_extra(repo_key: str, evt: dict, event_type: str, match: tuple):
    try:
        scene_id, qa_skill, qa_engine_ids, _, _ = match
        _extra_evt = dict(evt)
        _extra_evt["_pr_sub_scene_id"] = scene_id
        _extra_evt["_pr_sub_skill"] = qa_skill
        _extra_evt["_pr_sub_engine_ids"] = qa_engine_ids
        _payload = evt.get("payload", {}) or {}
        _pr_obj = _payload.get("pull_request", {}) or _payload.get("merge_request", {}) or {}
        _obj_attrs = _payload.get("object_attributes", {}) or {}
        _pr_num, _ = _extract_pr_number(evt, _payload, event_type)
        if not _pr_num:
            _pr_num = _pr_obj.get("number", _pr_obj.get("iid", "")) or _obj_attrs.get("iid", "")
        if _pr_num:
            _extra_evt["_pr_sub_pr_number"] = _pr_num
        _linked_issue = str(evt.get("_pr_sub_linked_issue") or "").strip().lstrip("#")
        if not _linked_issue:
            _linked_issue = _pr_sub_linked_issue_num(evt, _payload)
        if not _linked_issue:
            _linked_issue = str(_resolve_pre_issue_id(
                event_type, _payload, repo_key,
                api_token=_repo_token_for_linked_issue(repo_key)) or "").strip().lstrip("#")
        if _linked_issue and _is_native_issue_ident(_linked_issue):
            _extra_evt["_pr_sub_linked_issue"] = _linked_issue
        else:
            _linked_issue = ""
        _pseudo_id = f"#pr_{_pr_num}_{scene_id}" if _pr_num else ""
        from src.domains.runtime.event_store import append_event
        _title = f"PR 订阅 QA: {scene_id}"
        _a2a_actor = _a2a_actor_for(evt, _pseudo_id, repo_key)
        from src.domains.runtime.engine.qa_verdict_dispatch_guard import ensure_pr_review_meta
        _qa_payload = ensure_pr_review_meta(
            _payload_with_account(evt.get("payload"), _a2a_actor))
        if _linked_issue:
            _qa_payload["_pr_sub_linked_issue"] = _linked_issue
        _sub_wb = ""
        try:
            from src.api.session_store import get_scene_work_branch
            _sub_wb = str(get_scene_work_branch(repo_key, scene_id=scene_id) or "").strip()
        except Exception:
            _sub_wb = ""
        _qa_payload.setdefault("source_scene_id", scene_id)
        if _sub_wb:
            _qa_payload.setdefault("work_branch", _sub_wb)
        seq = append_event(
            repo_key=repo_key, event_type="a2a_event",
            title=_title, issue_id=_pseudo_id, source="a2a",
            agent_type="qa", actor=_a2a_actor,
            summary=f"PR 订阅并行: scene={scene_id} → qa",
            payload=_qa_payload, status="pending",
            scene_id=scene_id,
            entity_type="pull_request",
            skill=str(qa_skill or ""),
        )
        log.info(f"Pipeline: PR subscription extra dispatch seq={seq} scene={scene_id}")
        from src.domains.runtime.engine.engine_select import (pick_engine, engine_name,
                                                              get_scene_pool_engine_ids,
                                                              _repo_user_id)
        _engine_id = pick_engine(repo_key, "qa", fallback_runtime_id=0, scene_id=scene_id)
        if _engine_id is None:
            log.info(f"Pipeline: PR subscription extra: no engine for scene={scene_id}, mark failed")
            _fail_event(seq, f"PR 订阅派发失败：无可用引擎（scene={scene_id}, agent=qa），请检查引擎在线状态")
            return
        _be = engine_name(_engine_id) or ""
        _sub_uid = _repo_user_id(repo_key, issue_creator=evt.get("actor", ""))
        _gm, _gp, _gf = _scene_pool_gate(scene_id, "qa", repo_key=repo_key, user_id=_sub_uid)
        if _gf:
            _fail_event(seq, _gf)
            return
        _pool_ids = _gp["pool_engine_ids"]
        if _gm != "selector" and _pool_ids is None:
            _fail_scene_all_offline(seq, scene_id, "qa", "PR 订阅派发", repo_key=repo_key)
            return
        _pool_sel = _gp["pool_selector"] if _gm == "selector" else ""
        from src.domains.runtime.engine.engine_select import POOL_SOURCE_SCENE_MISSING as _PSM
        _pool_src = _gp.get("pool_engine_source", "")
        if _pool_src == _PSM:
            _land_scene_missing_payload(seq, repo_key, scene_id, "qa")
        _qa_sid = resolve_scene_node_skill_id(repo_key, "qa", scene_id=scene_id,
                                              user_id=_sub_uid)
        _qa_skill_path = ""
        if _qa_sid:
            try:
                from src.domains.mgmt.public import get_skill_path as _gsp_sub
                _qa_skill_path = _gsp_sub(_qa_sid) or ""
            except Exception as _ape:
                log.warning(f"Pipeline: PR subscription extra skill path resolve "
                            f"failed for sid={_qa_sid}: {_ape}")
        _enqueue_pipeline_task(repo_key, seq, "qa", _be, qa_skill, _extra_evt,
                               _qa_sid, _qa_skill_path, _engine_id, _pseudo_id,
                               pool_engine_ids=_pool_ids or "", user_id=_sub_uid,
                               pool_selector=_pool_sel, pool_engine_source=_pool_src,
                               pool_explicit=_gp.get("pool_explicit", 0))
    except Exception as e:
        log.warning(f"Pipeline: PR subscription extra dispatch failed: {e}")


def _dispatch_pr_subscription_redispatch(evt: dict, seq: int, scene_id: str) -> bool:
    try:
        import json as _json

        repo_key = evt.get("repo_key", "") or ""

        row = _scene_cache.scene_active_nodes_any(repo_key, scene_id)
        if not row:
            log.warning(f"Pipeline: PR subscription redispatch: scene={scene_id} not found")
            return False

        nodes = json.loads(row[1] or "[]")
        qa_node = _scene_node_by_tag(nodes, "qa")
        qa_skill = (str(qa_node.get("skill") or "").strip() if qa_node else "")
        if not qa_skill:
            qa_skill = _node_soul_key(qa_node) if qa_node else ""
        if not qa_node or not qa_skill:
            log.warning(f"Pipeline: PR subscription redispatch: no configured QA node in scene={scene_id}")
            return False

        qa_engine_ids = qa_node.get("engine_runtime_ids", [])

        _payload = evt.get("payload", {}) or {}
        if isinstance(_payload, str):
            _payload = _json.loads(_payload)
        _pr_obj = _payload.get("pull_request", {}) or _payload.get("merge_request", {}) or {}
        _obj_attrs = _payload.get("object_attributes", {}) or {}
        _pr_num, _ = _extract_pr_number(
            evt, _payload, str(evt.get("type", "") or evt.get("event_type", "") or ""))
        if not _pr_num:
            _pr_num = _pr_obj.get("number", _pr_obj.get("iid", "")) or _obj_attrs.get("iid", "")
        _linked_issue = str(evt.get("_pr_sub_linked_issue")
                            or (_payload.get("_pr_sub_linked_issue") if isinstance(_payload, dict) else "")
                            or "").strip().lstrip("#")
        if not _linked_issue:
            _linked_issue = str(_resolve_pre_issue_id(
                str(evt.get("type", "") or evt.get("event_type", "") or ""), _payload, repo_key,
                api_token=_repo_token_for_linked_issue(repo_key)) or "").strip().lstrip("#")
        if not _is_native_issue_ident(_linked_issue):
            _linked_issue = ""

        _pseudo_id = f"#pr_{_pr_num}_{scene_id}" if _pr_num else ""

        from src.domains.runtime.engine.engine_select import pick_engine, engine_name, get_scene_pool_engine_ids
        _engine_id = pick_engine(repo_key, "qa", fallback_runtime_id=0, scene_id=scene_id)
        if _engine_id is None:
            log.info(f"Pipeline: PR subscription redispatch: no engine for scene={scene_id}")
            return False

        _be = engine_name(_engine_id) or ""
        _extra_evt = dict(evt)
        _extra_evt["payload"] = _payload
        from src.kernel.repo_key import from_repo_key
        _extra_evt["repository"] = _extra_evt.get("repository") or from_repo_key(repo_key)
        from src.kernel.repo_key import parse_repo_key as _parse_rk_src
        _extra_evt["source"] = _extra_evt.get("source") or _parse_rk_src(repo_key)[0]
        _extra_evt["repo_key"] = repo_key
        _extra_evt["_pr_sub_scene_id"] = scene_id
        _extra_evt["_pr_sub_skill"] = qa_skill
        _extra_evt["_pr_sub_engine_ids"] = qa_engine_ids
        if _pr_num:
            _extra_evt["_pr_sub_pr_number"] = _pr_num
        if _linked_issue:
            _extra_evt["_pr_sub_linked_issue"] = _linked_issue

        _reconcile_pr_subscription_head(
            repo_key, _extra_evt,
            str(evt.get("type") or evt.get("event_type") or ""), force=True)

        from src.domains.runtime.engine.engine_select import _repo_user_id as _rsub_uid_fn
        _sub_uid = _rsub_uid_fn(repo_key, issue_creator=evt.get("actor", ""))
        _gm, _gp, _gf = _scene_pool_gate(scene_id, "qa", repo_key=repo_key, user_id=_sub_uid)
        if _gf:
            _fail_event(seq, _gf)
            return
        _pool_ids = _gp["pool_engine_ids"]
        if _gm != "selector" and _pool_ids is None:
            _fail_scene_all_offline(seq, scene_id, "qa", "PR 订阅派发", repo_key=repo_key)
            return
        _pool_sel = _gp["pool_selector"] if _gm == "selector" else ""
        from src.domains.runtime.engine.engine_select import POOL_SOURCE_SCENE_MISSING as _PSM
        _pool_src = _gp.get("pool_engine_source", "")
        if _pool_src == _PSM:
            _land_scene_missing_payload(seq, repo_key, scene_id, "qa")
        _qa_sid = resolve_scene_node_skill_id(repo_key, "qa", scene_id=scene_id,
                                              user_id=_sub_uid)
        _qa_skill_path = ""
        if _qa_sid:
            try:
                from src.domains.mgmt.public import get_skill_path as _gsp_rsp
                _qa_skill_path = _gsp_rsp(_qa_sid) or ""
            except Exception as _ape:
                log.warning(f"Pipeline: PR subscription redispatch skill path resolve "
                            f"failed for sid={_qa_sid}: {_ape}")
        _enqueue_pipeline_task(repo_key, seq, "qa", _be, qa_skill, _extra_evt,
                               _qa_sid, _qa_skill_path, _engine_id, _pseudo_id,
                               pool_engine_ids=_pool_ids or "", user_id=_sub_uid,
                               pool_selector=_pool_sel, pool_engine_source=_pool_src,
                               pool_explicit=_gp.get("pool_explicit", 0),
                               card_retry_bypass=True)

        from src.domains.runtime.event_store import update_event_status
        update_event_status(seq, "running")
        log.info(f"Pipeline: PR subscription redispatch ok, seq={seq} scene={scene_id} engine={_engine_id}")
        return True
    except Exception as e:
        log.warning(f"Pipeline: PR subscription redispatch failed: {e}")
        return False


def _dispatch_subscription_agent(repo_key: str, evt: dict, event_type: str,
                                 agent_type: str, main_agent: str):
    try:
        from src.kernel.session_manager import db, db_lock
        backend = "opencode"
        runtime_id = 0
        skill_name = ""
        skill_id = 0
        skill_path = ""
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT runtime_id, skill, skill_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?",
                      (repo_key, agent_type))
            row = c.fetchone()
            if row:
                runtime_id = row[0] or 0
                if row[2]:
                    skill_id = row[2]
                    from src.domains.mgmt.public import get_skill_by_id
                    _sk = get_skill_by_id(row[2])
                    if _sk:
                        skill_name = _sk.get("skill_name") or skill_name
                        skill_path = _sk.get("skill_path") or skill_name
                skill_name = skill_name or row[1] or ""
                if row[0]:
                    c.execute("SELECT name FROM agent_runtimes WHERE id=?", (row[0],))
                    _br = c.fetchone()
                    if _br and _br[0]:
                        backend = _br[0]
        if not skill_name:
            if is_plugin_mode():
                _pipe_skill = resolve_skill_from_pipeline(repo_key, agent_type)
                if _pipe_skill:
                    skill_name = _pipe_skill
                    log.info(f"Pipeline subscription (plugin): skill for {agent_type}={_pipe_skill}")
            if not skill_name:
                import json as _json
                _mapping_path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "configs", "agent-skill-mapping.json")
            if os.path.exists(_mapping_path):
                with open(_mapping_path, "r", encoding="utf-8") as _f:
                    _defaults = _json.load(_f)
                _scene = _defaults.get("scenes", {}).get("default", {})
                try:
                    from src.domains.mgmt.public import get_repo_scene
                    _scene_id = get_repo_scene(repo_key) or "default"
                    _scene = _defaults.get("scenes", {}).get(_scene_id, _defaults.get("scenes", {}).get("default", {}))
                except Exception:
                    pass
                _mapping = _scene.get("mapping", {}) if isinstance(_scene, dict) else {}
                skill_name = _mapping.get(agent_type, "")
            if not skill_name:
                log.warning(f"Pipeline subscription: no skill for agent={agent_type}, skip extra dispatch")
                from src.domains.runtime.event_store import append_skipped_event
                _sub_skip_iid = resolve_issue_id(evt.get("payload", {})) or evt.get("issue_id", "")
                append_skipped_event(repo_key, evt.get("type", ""), "subscription_no_skill", agent_type,
                                     issue_id=_sub_skip_iid)
                return
        from src.api.session_store import is_agent_enabled
        if not is_agent_enabled(repo_key, agent_type):
            log.info(f"Pipeline subscription: agent={agent_type} disabled, skip extra dispatch")
            from src.domains.runtime.event_store import append_skipped_event
            _sub_skip_iid2 = resolve_issue_id(evt.get("payload", {})) or evt.get("issue_id", "")
            append_skipped_event(repo_key, evt.get("type", ""), "subscription_agent_disabled", agent_type,
                                 issue_id=_sub_skip_iid2)
            return
        from src.domains.runtime.event_store import append_event
        issue_id = resolve_issue_id(evt.get("payload", {})) or evt.get("issue_id", "") or "#0"
        _sub_title = ""
        _sub_iss_num = str(issue_id).lstrip("#")
        if is_native_issue_ident(_sub_iss_num):
            try:
                from src.domains.runtime.issues_center import _get_issue_title
                _sub_title = _get_issue_title(repo_key, native_issue_number(_sub_iss_num)) or ""
            except Exception:
                pass
        if not _sub_title:
            _sub_title = f"A2A (订阅): {agent_type}"
        _sub_entity_type = "pull_request" if event_type in PR_EVENT_TYPES else ("issue" if event_type in ISSUE_EVENT_TYPES else "")
        _a2a_actor = _a2a_actor_for(evt, issue_id, repo_key)
        _sub_payload = _payload_with_account(evt.get("payload"), _a2a_actor)
        if agent_type == "qa":
            from src.domains.runtime.engine.qa_verdict_dispatch_guard import ensure_pr_review_meta
            _sub_payload = ensure_pr_review_meta(_sub_payload)
        _sub_scene_id, _ = _resolve_dispatch_scene_id(repo_key, issue_id)
        _sub_wb = ""
        if _sub_scene_id:
            try:
                from src.api.session_store import get_scene_work_branch
                _sub_wb = str(get_scene_work_branch(
                    repo_key, scene_id=_sub_scene_id) or "").strip()
            except Exception:
                _sub_wb = ""
        if _sub_scene_id:
            _sub_payload.setdefault("source_scene_id", _sub_scene_id)
        if _sub_wb:
            _sub_payload.setdefault("work_branch", _sub_wb)
        seq = append_event(
            repo_key=repo_key, event_type="a2a_event",
            title=_sub_title, issue_id=issue_id, source="a2a",
            agent_type=agent_type, actor=_a2a_actor,
            summary=f"订阅触发: {event_type} → {agent_type}（主路由: {main_agent}）",
            payload=_sub_payload, status="pending",
            entity_type=_sub_entity_type,
            skill=str(skill_name or ""),
        )
        log.info(f"Pipeline subscription: event created seq={seq} agent={agent_type}")
        from src.domains.runtime.engine.engine_select import pick_engine, engine_name, _repo_user_id
        engine_id = pick_engine(repo_key, agent_type, fallback_runtime_id=runtime_id or 0)
        if not engine_id:
            log.info(f"Pipeline subscription: no engine for agent={agent_type}, mark failed")
            _fail_event(seq, f"订阅派发失败：无可用引擎（agent={agent_type}），请检查引擎在线状态")
            return
        _be = engine_name(engine_id) or backend
        _sub_uid = _repo_user_id(repo_key, issue_creator=evt.get("actor", ""))
        _enqueue_pipeline_task(repo_key, seq, agent_type, _be, skill_name, evt,
                               skill_id, skill_path, engine_id, issue_id, user_id=_sub_uid)
        log.info(f"Pipeline subscription: dispatched seq={seq} agent={agent_type} engine={engine_id}")
    except Exception as e:
        log.warning(f"Pipeline subscription dispatch failed: {e}")


def _scene_entry_role_node(repo_key: str, evt: dict, scene_id: str = "") -> "tuple[str, dict]":
    try:
        from src.domains.mgmt.pipeline_config import get_pipeline_config
        from src.api.scene_targets import dispatchable_roles
        from src.api.session_store import get_issue_scene

        _scene_id = (scene_id or "").strip()
        if not _scene_id:
            _rid = resolve_issue_id(evt.get("payload", {}) or {}) or evt.get("issue_id", "")
            if not _rid:
                return "", {}
            _scene_id, _ = get_issue_scene(repo_key, _rid)
        if not _scene_id:
            return "", {}
        _cfg = get_pipeline_config(_scene_id, repo_key=repo_key) or {}
        for _node in (_cfg.get("nodes") or []):
            if not isinstance(_node, dict):
                continue
            if _node.get("enabled", True) is False:
                continue
            _roles = dispatchable_roles(_node)
            if _roles:
                return _roles[0], _node
        log.info(f"scene entry role unresolved: repo={repo_key} scene={_scene_id} (fallback vod)")
        return "", {}
    except Exception as e:
        log.warning(f"scene entry role resolve failed: {e}")
        return "", {}


def _scene_entry_role(repo_key: str, evt: dict, scene_id: str = "") -> str:
    return _scene_entry_role_node(repo_key, evt, scene_id=scene_id)[0]


def _resolve_issue_opened_agent(repo_key: str, evt: dict, attempts: int = 3,
                                interval: float = 0.5) -> tuple[str, str, bool]:
    _rid = resolve_issue_id(evt.get("payload", {})) or evt.get("issue_id", "")
    _is_recommend = True
    _existing_scene = ""
    if _rid:
        import time as _time
        _has_bound_scene = False
        for _attempt in range(max(1, int(attempts))):
            try:
                from src.api.session_store import get_issue_bound_scene
                _existing_scene, _ = get_issue_bound_scene(repo_key, _rid)
                if _existing_scene:
                    _has_bound_scene = True
                    _is_recommend = False
                    log.info(f"Pipeline: issue_opened 已有场景 {_existing_scene}"
                             f"（attempt={_attempt + 1}），跳过推荐")
                    break
                if _attempt < int(attempts) - 1:
                    _time.sleep(interval)
            except Exception as _re:
                log.warning(f"Pipeline: issue_opened scene check failed: {_re}")
                break
        _scene_error = ""
        _scene_error_code = ""
        if not _has_bound_scene:
            try:
                from src.domains.mgmt.public import get_scene_recommend_config
                _rcfg = get_scene_recommend_config(repo_key) or {}
                _switch_on = bool(_rcfg.get("use_fallback_as_default"))
            except Exception as _ce:
                log.warning(f"Pipeline: issue_opened scene switch read failed: {_ce}")
                _switch_on = None
                _scene_error = f"读取仓库默认场景开关配置失败，已阻止派发：{_ce}"
                _scene_error_code = "scene_config_unavailable"
            if not _scene_error and _switch_on:
                try:
                    from src.domains.mgmt.public import get_default_fallback_scene
                    from src.api.session_store import set_issue_scene
                    _fallback = get_default_fallback_scene(repo_key)
                    if _fallback:
                        set_issue_scene(repo_key, _rid, _fallback)
                        _existing_scene = _fallback
                        _is_recommend = False
                        log.info(f"Pipeline: issue_opened default fallback scene "
                                 f"{_fallback} bound for {_rid}, skip recommend")
                    else:
                        _scene_error = ("仓库已开启默认场景开关，但兜底场景为空或已失效；"
                                        "已阻止派发（不再回退 dev_scene 或智能推荐）")
                        _scene_error_code = "fallback_scene_unavailable"
                except Exception as _fb_err:
                    log.warning(f"Pipeline: issue_opened default fallback failed: {_fb_err}")
                    _scene_error = f"兜底场景绑定失败，已阻止派发：{_fb_err}"
                    _scene_error_code = "scene_config_unavailable"
            elif not _scene_error:
                try:
                    from src.domains.mgmt.pipeline_config import get_scenes
                    _scenes = get_scenes(repo_key=repo_key)
                except Exception as _se:
                    log.warning(f"Pipeline: issue_opened scenes check failed: {_se}")
                    _scenes = []
                    _scene_error = f"读取仓库场景列表失败，已阻止派发：{_se}"
                    _scene_error_code = "scene_config_unavailable"
                if not _scene_error and not _scenes:
                    _scene_error = ("仓库没有任何可用场景；已阻止派发"
                                    "（不再执行空转的智能推荐）")
                    _scene_error_code = "no_available_scene"
        if _scene_error:
            _is_recommend = True
            _existing_scene = ""
            evt["_scene_required_error"] = _scene_error
            evt["_scene_required_code"] = _scene_error_code or "scene_required"
            log.warning(f"Pipeline: issue_opened 无可用场景，将阻断派发: {_scene_error}")
    if evt.get("_scene_required_error"):
        return ("vod", "", True)
    if _is_recommend:
        return ("vod", "", True)
    _entry = _scene_entry_role(repo_key, evt, scene_id=_existing_scene)
    return (_entry or "vod", _existing_scene, _is_recommend)


_STATUS_CHANGED_NEW_ISSUE_WINDOW_SEC = 600


def _should_skip_self_loop(event_type: str, is_bot_actor: bool) -> bool:
    return bool(is_bot_actor) and event_type in SELF_LOOP_EVENT_TYPES


def _record_self_loop_skip(repo_key: str, event_type: str, actor: str, issue_id: str = "") -> None:
    log.info(f"Pipeline skip: self-loop detected (actor={actor} in bot_usernames, "
             f"level-independent, repo={repo_key}, event_type={event_type})")
    from src.domains.runtime.event_store import append_skipped_event
    append_skipped_event(repo_key, event_type, "self_loop", actor, issue_id=issue_id)


def _promote_status_changed_new_issue(evt: dict, repo_key: str) -> bool:
    from src.kernel import issue_entry_metrics as _entry_metrics

    payload = evt.get("payload") or {}
    if str(payload.get("action") or "").strip().lower() != "status_changed":
        return False
    issue = payload.get("issue") or {}
    if str(issue.get("state") or "").strip().lower() != "open":
        return False
    _num = issue.get("number")
    if _num in (None, ""):
        return False
    _num_s = str(_num).strip()
    _created = str(issue.get("created_at") or "").strip()
    if not _created:
        return False
    try:
        _c = datetime.fromisoformat(_created.replace("Z", "+00:00"))
        if _c.tzinfo is None:
            _c = _c.replace(tzinfo=timezone.utc)
        _age = (datetime.now(timezone.utc) - _c).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return False
    if _age > _STATUS_CHANGED_NEW_ISSUE_WINDOW_SEC or _age < 0:
        return False
    try:
        from src.domains.runtime.public import read_one_any
        if read_one_any("issue_card_exists", (repo_key, _num_s)):
            return False
    except Exception as _ce:
        log.warning(f"Pipeline: issue_card_exists probe failed ({repo_key}#{_num_s}): {_ce}")
        _entry_metrics.record(_entry_metrics.OUTCOME_PROBE_FAILED)
        return False
    evt["type"] = "issue_opened"
    evt["_promoted_from_status_changed"] = True
    _entry_metrics.record(_entry_metrics.OUTCOME_PROMOTED)
    log.info(f"Pipeline: status_changed promoted to issue_opened "
             f"(new issue #{_num_s}, repo={repo_key})")
    return True


def _local_engine_hidden_5294() -> bool:
    from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
    return disable_recognize_local_engine()


def _auto_pick_excl_local_sql_5294(hidden: bool | None = None,
                                   column_prefix: str = "") -> str:
    if hidden is None:
        hidden = _local_engine_hidden_5294()
    return f" AND {column_prefix}credential_id<>0" if hidden else ""


def _engine_unavailable_reason_5294(hidden: bool | None = None) -> str:
    if hidden is None:
        hidden = _local_engine_hidden_5294()
    msg = "无可用引擎（engine_unavailable），请配置仓库/全局/本机引擎"
    if hidden:
        msg += ("；本机引擎识别已关闭（disable_recognize_local_engine），本机直连引擎"
                "不参与派发，若需该机算力请以 worker 方式注册接入")
    return msg


def _no_remote_online_engine_5294() -> bool:
    if not _local_engine_hidden_5294():
        return False
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT COUNT(*) FROM agent_runtimes "
                      "WHERE status='online' AND credential_id<>0")
            return int((c.fetchone() or [0])[0] or 0) == 0
    except Exception as _e:
        log.warning(f"Pipeline: remote online engine count failed (assume none): {_e}")
        return False


def _maybe_autoclose_issue_closed(repo_key: str, event_type: str, evt: dict,
                                  issue_id: str) -> dict:
    _out = {"enabled": False, "applied": False, "skip_existing_close": False,
            "handled": False, "reason": ""}
    if event_type != ISSUE_CLOSED:
        _out["reason"] = "not_issue_closed"
        return _out
    _num = str(issue_id or "").lstrip("#")
    if not is_actionable_issue_number(_num):
        _out["reason"] = "invalid_issue"
        return _out
    try:
        from src.domains.runtime.issue_closed_autoclose import (
            handle_issue_closed_event)
        result = handle_issue_closed_event(repo_key, native_issue_number(_num), evt)
    except Exception as e:
        log.warning(f"Pipeline: issue_closed autoclose failed "
                    f"{repo_key}/#{_num}: {e}")
        _out["reason"] = "error"
        return _out
    _out.update(result or {})
    _out["handled"] = bool(_out.get("skip_existing_close"))
    return _out


_WAITING_SELECTION_MARKERS = {
    "①": "1", "②": "2", "③": "3",
    "选项一": "1", "选项二": "2", "选项三": "3",
    "选项1": "1", "选项2": "2", "选项3": "3",
    "方案一": "1", "方案二": "2", "方案三": "3",
    "方案1": "1", "方案2": "2", "方案3": "3",
}


def _waiting_selection_from_reply(text: str) -> str:
    _t = str(text or "").strip()
    if not _t:
        return ""
    for _marker, _value in _WAITING_SELECTION_MARKERS.items():
        if _marker in _t:
            return _value
    _m = re.match(r"^\s*([123])[\.、\)]?\s*(?:\S|$)", _t)
    if _m:
        return _m.group(1)
    return ""


def _resume_issue_from_waiting_reply(repo_key: str, issue_number: int,
                                     reply_text: str) -> tuple[bool, str]:
    if not is_actionable_issue_number(issue_number):
        return False, ""
    selection = _waiting_selection_from_reply(reply_text)
    try:
        from src.domains.runtime.issues_center import _resume_issue_waiting
        resumed = _resume_issue_waiting(
            repo_key, native_issue_number(issue_number), preserve_review=True)
    except Exception as _e:
        log.warning(f"Pipeline: issue_comment resume failed: {_e}")
        return False, ""
    return bool(resumed), (selection if resumed else "")


def _resolve_transient_dispatch_retry_5098(engine_id, pool_engine_ids, scene_id,
                                           agent_type, repo_key, user_id,
                                           scene_missing):
    from src.domains.runtime.engine.engine_select import (
        resolve_transient_dispatch_retry_5098 as _resolve)
    return _resolve(
        engine_id, pool_engine_ids, scene_id, agent_type,
        repo_key=repo_key, user_id=user_id, scene_missing=scene_missing,
        log_prefix="Pipeline:")


def run_pipeline(raw_body: bytes, headers: dict, account: str = "",
                 repo_key_override: str = "", replay: bool = False,
                 self_loop_clear_bypass: dict = None,
                 defer_rate_limited: bool = False) -> dict:
    result = {"seq": 0, "event_type": "", "skill": "", "repo_key": "", "ok": False}
    state = PipelineState(account=account, defer_rate_limited=defer_rate_limited, headers=headers, raw_body=raw_body, replay=replay, repo_key_override=repo_key_override, result=result, self_loop_clear_bypass=self_loop_clear_bypass)
    for _stage in (_stage_normalize, _stage_admit, _stage_route,
               _stage_guard, _stage_dispatch):
        tag, state = _stage(state)
        if tag is _PIPELINE_STOP:
            return state.result
    return state.result


_PIPELINE_STOP = object()
_PIPELINE_GO = object()

_PIPELINE_STATE_ANNOTATIONS = dict(
    account=str,
    actor=str,
    agent_type=str,
    branch=str,
    defer_rate_limited=bool,
    event_header=str,
    event_type=str,
    evt=dict,
    headers=dict,
    issue_id=str,
    payload=dict,
    raw_body=bytes,
    replay=bool,
    repo_key=str,
    repo_key_override=str,
    repo_name=str,
    result=dict,
    runtime_id=str,
    self_loop_clear_bypass=dict,
    seq=int,
    skill_name=str,
    skill_path=str,
    source=str,
    summary=str,
    title=str,
)


class PipelineState:
    __slots__ = (
        "_ac",
        "_ac_payload",
        "_ac_pr_num",
        "_ac_pr_text",
        "_ac_res",
        "_act3",
        "_al3",
        "_allow_through",
        "_asg",
        "_asg3",
        "_be",
        "_bind_names_253",
        "_body",
        "_body_io",
        "_body_sha_5480",
        "_bot_usernames_early",
        "_c",
        "_ce_id",
        "_ce_n",
        "_ce_num",
        "_cfp_5480",
        "_changes",
        "_cid",
        "_cinfo_5480",
        "_ckind_5480",
        "_closed",
        "_cmt_read_failed",
        "_cmt_stage",
        "_comment_cid",
        "_comment_hash",
        "_config_result",
        "_content_keys",
        "_ct",
        "_d",
        "_d5208",
        "_dc",
        "_dc2",
        "_dedup_hit",
        "_dedup_ready",
        "_dedup_ts",
        "_dedup_window",
        "_default",
        "_default_skill",
        "_defaults",
        "_defaults_path",
        "_desc",
        "_desc_ed",
        "_dev_action",
        "_dev_cmd",
        "_early_dispatched",
        "_early_issue_id",
        "_edit_key",
        "_entity_type",
        "_event_payload",
        "_excl_local_5294",
        "_exempt_stage",
        "_fdd5208",
        "_first",
        "_fold_res",
        "_gate_fail",
        "_gate_mode",
        "_gate_payload",
        "_guard_row",
        "_handler",
        "_hit_4088",
        "_hit_seq",
        "_hit_seq_4088",
        "_hit_seq_5480",
        "_hit_txt_4088",
        "_hit_txt_5480",
        "_hit_unknown_4088",
        "_idem_key",
        "_iid3",
        "_inc",
        "_inc_fp",
        "_is_bot_actor",
        "_is_personal",
        "_is_pr_sub",
        "_is_scene_recommend",
        "_is_self_loop",
        "_issue_key",
        "_issue_num",
        "_issue_num_int",
        "_issue_qa_skill_early",
        "_issue_scene",
        "_issue_scene_id",
        "_issue_scene_id_early",
        "_issue_scene_uid",
        "_label_changed",
        "_local_off_5294",
        "_loop_meta",
        "_loop_payload",
        "_loop_type",
        "_mapping",
        "_mr",
        "_mr_org",
        "_mr_org_id",
        "_n3",
        "_nd_head",
        "_nd_hit",
        "_nd_info",
        "_nd_kind",
        "_nd_note",
        "_nd_pr",
        "_nd_reason",
        "_no_engine_msg_5294",
        "_node_sid",
        "_node_soul_raw",
        "_note",
        "_note_5480",
        "_note_cid",
        "_note_self_reason",
        "_num3",
        "_num_cl",
        "_num_sre",
        "_o3",
        "_oa",
        "_oa_cl",
        "_oa_ed",
        "_oa_io",
        "_obj",
        "_oc_ids",
        "_p3",
        "_pair_name",
        "_parent",
        "_payload",
        "_payload_bytes",
        "_payload_json",
        "_pes",
        "_ph253",
        "_pi_token",
        "_picked_253",
        "_pipe_skill",
        "_pool_engine_ids",
        "_pool_explicit",
        "_pool_ids_253",
        "_pool_selector",
        "_pool_source",
        "_pr_branch",
        "_pr_branch_early",
        "_pr_issue",
        "_pr_opened_exempt",
        "_pr_sub_action",
        "_pr_sub_before_filter_early",
        "_pr_sub_matches",
        "_pr_sub_matches_before_filter",
        "_pr_sub_matches_early",
        "_pr_sub_payload",
        "_pr_update_triggers",
        "_pre_issue_id",
        "_pre_linked",
        "_pre_payload",
        "_pre_pr_token",
        "_provider",
        "_provider_name",
        "_reason",
        "_reason_4088",
        "_reason_5480",
        "_reason_offline",
        "_rec_no_claimant_5294",
        "_recent_row",
        "_rel_rid",
        "_replay_reason",
        "_res",
        "_resolver",
        "_resume_applied",
        "_resumed",
        "_retry_scheduled",
        "_rid",
        "_rid2",
        "_rid_sre",
        "_rl_body",
        "_rl_payload",
        "_rl_subtask",
        "_row",
        "_same_id",
        "_scene",
        "_scene_ck",
        "_scene_id_for_event",
        "_scene_missing",
        "_scene_route_agent",
        "_selection",
        "_sender3",
        "_seq",
        "_sk",
        "_skill_cleared",
        "_skip_decision",
        "_skip_detail",
        "_snd",
        "_soul_name",
        "_soul_text",
        "_sre_api_token",
        "_sre_exempt_reason",
        "_sre_merge_exempt",
        "_st_sre",
        "_sub_agent",
        "_sub_scene",
        "_sub_sid",
        "_sub_skill",
        "_t3",
        "_tc_cid",
        "_tc_payload",
        "_tc_seq",
        "_tc_status",
        "_td_status",
        "_ts_cid",
        "_ts_payload",
        "_ts_seq",
        "_vcs_source",
        "_wait",
        "_wb",
        "_wb_pr",
        "_window_floor",
        "account",
        "actor",
        "agent_type",
        "backend",
        "bot_usernames",
        "branch",
        "brow",
        "c",
        "defer_rate_limited",
        "engine_id",
        "event_header",
        "event_type",
        "evt",
        "headers",
        "issue_id",
        "obj_attrs",
        "payload",
        "pr_num",
        "pr_obj",
        "raw_body",
        "replay",
        "repo_key",
        "repo_key_override",
        "repo_name",
        "result",
        "row",
        "runtime_id",
        "self_loop_clear_bypass",
        "seq",
        "skill_id",
        "skill_name",
        "skill_path",
        "source",
        "summary",
        "title",
    )
    __annotations__ = build_annotations(__slots__, _PIPELINE_STATE_ANNOTATIONS)
    __required__ = frozenset({"raw_body", "headers"})

    def __init__(self, **fields):
        init_slotted(self, fields, type(self).__required__)


def _stage_normalize(state):
    state.event_header, state.source = get_event_header(state.headers)
    state.evt = normalize_event(state.raw_body, state.event_header, state.source)
    state.evt["account"] = state.account
    if state.self_loop_clear_bypass:
        state.evt["_self_loop_clear_bypass"] = state.self_loop_clear_bypass

    state.repo_key = state.repo_key_override or f"{state.source}:{state.evt['repository']}"
    from src.kernel.repo_key import to_repo_key, split_owner_repo, canonicalize_repo_key, from_repo_key
    state.repo_key = to_repo_key(state.repo_key)
    try:
        state.repo_key = canonicalize_repo_key(state.repo_key) or state.repo_key
        if state.evt.get("repository") and "/" in from_repo_key(state.repo_key):
            state.evt["repository"] = from_repo_key(state.repo_key)
    except Exception as e:
        log.warning(f"run_pipeline canonicalize repo_key failed (repo_key={state.repo_key!r}): {e}")
    if state.replay and state.repo_key_override and not state.evt.get("repository"):
        try:
            _bare = from_repo_key(state.repo_key)
            if _bare and "/" in _bare:
                state.evt["repository"] = _bare
        except Exception as _rbe:
            log.warning(f"run_pipeline replay repository fill failed: {_rbe}")
    if not _normalize_account(state.account):
        state.evt["account"] = resolve_actor_account(state.evt, state.repo_key)
    state.event_type = state.evt.get("type", "unknown")

    if state.event_type == "issue_updated":
        try:
            if _promote_status_changed_new_issue(state.evt, state.repo_key):
                state.event_type = state.evt["type"]
        except Exception as _promo_e:
            log.warning(f"Pipeline: status_changed promote check failed: {_promo_e}")
    if state.event_type == "push":
        try:
            from src.domains.runtime.vcs.pr_resync import note_push_event
            note_push_event(state.repo_key, state.evt.get("payload") or {})
        except Exception as _push_e:
            log.warning(f"Pipeline: record push tip failed repo={state.repo_key}: {_push_e}")

    if state.event_type == "note_hook_pr":
        try:
            _prefetch_pr_scope(state.evt, state.repo_key)
        except Exception as _ps_e:
            log.warning(f"Pipeline: note_hook_pr scope prefetch failed: {_ps_e}")

    try:
        from src.kernel.config import repo_var
        if state.repo_key:
            repo_var.set(state.repo_key)
    except Exception:
        pass
    log.info(f"Pipeline: start, raw_type={state.event_header}, source={state.source}, repo={state.evt['repository']}")

    if state.event_type == "pull_request_merged":
        try:
            state._ac_payload = state.evt.get("payload", {}) or {}
            state._ac_pr_num, _ = _extract_pr_number(state.evt, state._ac_payload, state.event_type)
            if state._ac_pr_num:
                from src.domains.runtime.pr_issue_auto_close import (
                    close_pending_on_merge, finalize_folded_on_merge)
                state._ac_pr_text = ""
                for _obj_key in ("pull_request", "merge_request", "object_attributes"):
                    state._obj = state._ac_payload.get(_obj_key)
                    if not isinstance(state._obj, dict):
                        continue
                    for _body_key in ("body", "description", "content"):
                        state._body = state._obj.get(_body_key)
                        if isinstance(state._body, str) and state._body.strip():
                            state._ac_pr_text = state._body
                            break
                    if state._ac_pr_text:
                        break
                state._fold_res = finalize_folded_on_merge(state.repo_key, state._ac_pr_num,
                                                     pr_text=state._ac_pr_text)
                if state._fold_res.get("finalized"):
                    log.info(f"Pipeline: folded terminal on merge repo={state.repo_key} "
                             f"pr=#{state._ac_pr_num} result={state._fold_res}")
                state._ac_res = close_pending_on_merge(state.repo_key, state._ac_pr_num)
                if state._ac_res.get("closed") or state._ac_res.get("failed") or state._ac_res.get("skipped"):
                    log.info(f"Pipeline: pr auto-close on merge repo={state.repo_key} "
                             f"pr=#{state._ac_pr_num} result={state._ac_res}")
            else:
                log.info(f"Pipeline: pr auto-close skip — merge payload has no PR number "
                         f"repo={state.repo_key}")
        except Exception as _ac_e:
            log.warning(f"Pipeline: pr auto-close on merge failed (allow-through) "
                        f"repo={state.repo_key}: {_ac_e}")

    return _PIPELINE_GO, state

def _stage_admit(state):
    state._pre_payload = state.evt.get("payload", {}) or {}
    state._pre_pr_token = _repo_token_for_linked_issue(state.repo_key) if state.event_type in PR_EVENT_TYPES else ""
    _pre_reason: dict = {}
    state._pre_issue_id = _resolve_pre_issue_id(
        state.event_type, state._pre_payload, state.repo_key, state.evt.get("issue_id", ""), state._pre_pr_token,
        reason_out=_pre_reason)
    if _pre_reason.get("reason"):
        state.evt["_issue_link_missing_reason"] = _pre_reason["reason"]
    try:
        from src.kernel.config import issue_var
        if state._pre_issue_id:
            issue_var.set(state._pre_issue_id)
    except Exception:
        pass
    if state.event_type == "pull_request_merged" and not state._pre_issue_id \
            and not state.replay and not state.evt.get("issue_id"):
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(
            state.repo_key, state.event_type, "merged_no_explicit_issue_link",
            detail="phase=precheck reason=no_closing_or_linked_issue body_text_not_used",
            issue_id="")
        state.result["skipped"] = "merged_no_explicit_issue_link"
        log.info(f"Pipeline: pull_request_merged skipped — no explicit closing/linked issue "
                 f"(repo={state.repo_key}); body text is not used for attribution")
        return _PIPELINE_STOP, state
    if state.event_type == "pull_request_opened" and not state._pre_issue_id \
            and not state.evt.get("issue_id"):
        _opened_pr_num, _ = _extract_pr_number(state.evt, state._pre_payload, state.event_type)
        _opened_reason = _pre_reason.get("reason") or "missing_related_issue"
        log.warning(f"Pipeline: pull_request_opened has no structured related Issue "
                    f"(repo={state.repo_key} pr={_opened_pr_num or '-'} "
                    f"reason={_opened_reason}); body #N is hint only, "
                    f"issue scenario and issue workspace skipped")
    if state.event_type == "issue_opened" and state._pre_issue_id:
        try:
            from src.domains.runtime.issues_center import is_issue_dispatch_suppressed
            if is_issue_dispatch_suppressed(state.repo_key, state._pre_issue_id):
                from src.domains.runtime.event_store import append_skipped_event
                append_skipped_event(
                    state.repo_key, state.event_type, "trigger_pipeline_false",
                    detail=(f"phase=dispatch reason=trigger_pipeline_false "
                            f"source={state.source} issue={state._pre_issue_id}"),
                    issue_id=state._pre_issue_id)
                state.result["skipped"] = "trigger_pipeline_false"
                log.info(f"Pipeline: issue_opened ({state._pre_issue_id}) skipped — "
                         f"trigger_pipeline=false no-dispatch marker, repo={state.repo_key}")
                return _PIPELINE_STOP, state
        except Exception as _nd_e:
            log.warning(f"Pipeline: no-dispatch marker check failed (allow-through): {_nd_e}")

    if state.event_type in PR_EVENT_TYPES and state._pre_issue_id:
        state._pre_linked = str(state._pre_issue_id).lstrip("#")
        if _is_native_issue_ident(state._pre_linked):
            state.evt["_pr_sub_linked_issue"] = state._pre_linked

    state._sre_merge_exempt = False
    if state.event_type == "pull_request_merged" and state._pre_issue_id:
        try:
            from src.domains.runtime.sre_merge_exempt import allow_sre_after_close
            state._sre_merge_exempt, state._sre_exempt_reason = allow_sre_after_close(
                state.repo_key, state._pre_issue_id, require_merge=False)
            state.evt["_sre_exempt_reason"] = state._sre_exempt_reason
            if state._sre_merge_exempt:
                state.evt["_sre_merge_exempt"] = True
                log.info(f"Pipeline: sre exempt-after-close applied for {state._pre_issue_id} "
                         f"repo={state.repo_key} — merge event routes to sre despite closed issue")
            else:
                log.info(f"Pipeline: sre exempt-after-close not applied for {state._pre_issue_id} "
                         f"repo={state.repo_key} reason={state._sre_exempt_reason}")
        except Exception as _se_e:
            log.warning(f"Pipeline: sre exempt-after-close precheck failed: {_se_e}")

    if not state.evt["repository"] or state.event_type == "unknown":
        log.info(f"Pipeline skipped: repository='{state.evt['repository']}' or event_type='{state.event_type}' not recognized")
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(state.repo_key, state.event_type, "unrecognized_event", issue_id=state._pre_issue_id)
        return _PIPELINE_STOP, state
    state.actor = resolve_actor(state.evt.get("payload", {}), state.evt)
    log.info(f"Pipeline: actor={state.actor}, event_type={state.event_type}")
    state._bot_usernames_early = []
    if state.actor:
        from src.domains.mgmt.public import get_all_bot_usernames
        state._bot_usernames_early = get_all_bot_usernames()
    state._is_bot_actor = state.actor in state._bot_usernames_early if state.actor else False

    if state.event_type == "issue_comment":
        try:
            from src.domains.runtime.comment_dispatch_ledger import (
                canonical_issue_id, comment_created_ts, extract_source_comment_id,
                is_chain_terminal_comment, observe_comment)
            _ob_payload = state.evt.get("payload", {}) or {}
            _ob_cid = ""
            try:
                from src.kernel.repo_key import parse_repo_key as _ob_parse_repo
                from src.kernel.outbound_ledger import (
                    extract_event_content_id as _ob_extract_cid)
                _ob_cid = _ob_extract_cid(_ob_parse_repo(state.repo_key)[0], _ob_payload)
            except Exception as _ob_ce:
                log.warning(f"Pipeline: comment ledger id resolve failed: {_ob_ce}")
            if _ob_cid:
                observe_comment(
                    state.repo_key, canonical_issue_id(state._pre_issue_id), _ob_cid,
                    source_comment_id=extract_source_comment_id(_ob_payload),
                    comment_ts=comment_created_ts(_ob_payload),
                    author=extract_comment_author(_ob_payload),
                    chain_terminal=is_chain_terminal_comment(
                        _comment_note_text(_ob_payload)))
        except Exception as _ob_e:
            log.warning(f"Pipeline: comment ledger observe failed (allow): {_ob_e}")

    if state.event_type == "pull_request_merged" and state._pre_issue_id \
            and is_actionable_issue_number(str(state._pre_issue_id).lstrip("#")):
        try:
            state._wb_pr = _extract_pr_number(state.evt, state.evt.get("payload", {}) or {}, state.event_type)[0]
            from src.domains.runtime.issues_center import writeback_issue_on_pr_merged
            state._wb = writeback_issue_on_pr_merged(
                state.repo_key, state._pre_issue_id, state._wb_pr,
                source="pull_request_merged")
            log.info(f"Pipeline: PR merged writeback repo={state.repo_key} "
                     f"issue={state._pre_issue_id} pr={state._wb_pr or '?'} -> {state._wb}")
        except Exception as _wb_e:
            log.warning(f"Pipeline: PR merged writeback failed "
                        f"repo={state.repo_key} issue={state._pre_issue_id}: {_wb_e}")

    if state.event_type == "issue_comment" and state._pre_issue_id \
            and is_actionable_issue_number(state._pre_issue_id.lstrip("#")):
        try:
            from src.domains.runtime.issues_center import is_issue_delivery_terminal
            if is_issue_delivery_terminal(state.repo_key, state._pre_issue_id):
                state._td_status = ""
                try:
                    from src.api.session_store import get_issue_status
                    state._td_status = str(get_issue_status(state.repo_key, state._pre_issue_id) or "")
                except Exception:
                    state._td_status = ""
                if state._td_status in ("cancelled", "failed"):
                    log.info(f"Pipeline: #4170 terminal guard skips {state._td_status} "
                             f"issue={state._pre_issue_id} (fall through to pending replay)")
                else:
                    state._ts_payload = state.evt.get("payload", {}) or {}
                    state._ts_cid = ""
                    try:
                        from src.kernel.repo_key import parse_repo_key
                        from src.kernel.outbound_ledger import extract_event_content_id
                        state._ts_cid = extract_event_content_id(parse_repo_key(state.repo_key)[0], state._ts_payload)
                    except Exception as _ts_ce:
                        log.warning(f"Pipeline: terminal guard comment id resolve failed: {_ts_ce}")
                    from src.domains.runtime.event_store import append_terminal_suppressed_event
                    state._ts_seq = append_terminal_suppressed_event(
                        state.repo_key, event_type=state.event_type,
                        title=state.evt.get("title", "") or state.event_type,
                        issue_id=state._pre_issue_id, source=state.source, actor=state.actor,
                        summary=f"@{state.actor} 评论了 Issue {state._pre_issue_id}（交付终态，仅记录不派发）",
                        payload=state._ts_payload, entity_type="issue", comment_id=state._ts_cid)
                    state.result["seq"] = state._ts_seq if state._ts_seq > 0 else 0
                    state.result["skipped"] = "terminal_delivery_suppressed"
                    log.info(f"Pipeline: issue_comment terminal suppressed — repo={state.repo_key}, "
                             f"issue={state._pre_issue_id}, comment={state._ts_cid or '?'}, seq={state.result['seq']} "
                             f"(recorded only, no dispatch / no stage reset)")
                    return _PIPELINE_STOP, state
        except Exception as _ts_e:
            log.warning(f"Pipeline: terminal delivery guard failed (allow-through): {_ts_e}")

    if state.event_type == "note_hook_pr" and not state.replay:
        state._note_self_reason = _note_self_dispatch_reason(
            state.repo_key, state.event_type, state.evt.get("payload", {}) or {}, state._bot_usernames_early)
        if state._note_self_reason:
            from src.domains.runtime.event_store import append_skipped_event
            append_skipped_event(
                state.repo_key, state.event_type, state._note_self_reason,
                detail="phase=precheck self_generated=true reason=self_dispatch_note",
                issue_id=state._pre_issue_id)
            state.result["skipped"] = state._note_self_reason
            state._note_cid = str(((state.evt.get("payload") or {}).get("object_attributes") or {})
                            .get("id") or "")
            log.info(f"Pipeline: PR note self-dispatch suppressed ({state._note_self_reason}) "
                     f"repo={state.repo_key} issue={state._pre_issue_id or '-'} comment={state._note_cid or '?'}")
            return _PIPELINE_STOP, state
    state._pr_branch_early = resolve_pr_target_branch(state.evt)
    if state._pr_branch_early and not state.evt.get("branch"):
        state.evt["branch"] = state._pr_branch_early
    if state.event_type in PR_EVENT_TYPES:
        state._pr_sub_payload = state.evt.get("payload", {}) or {}
        state._pr_sub_action = str(state._pr_sub_payload.get("_raw_action", "") or
                             (state._pr_sub_payload.get("object_attributes", {}) or {}).get("action", "")).lower()
        if state.event_type == "pull_request_merged" or state._pr_sub_action == "merge":
            log.info(f"Pipeline: PR subscription skip: merged (no need to review)")
            state._pr_sub_matches_early = []
        elif state._pr_sub_action == "update" and state.event_type == "pull_request_updated":
            if not _pr_update_triggers_subscription(state._pr_sub_payload):
                log.info(f"Pipeline: PR subscription skip: no_commit_on_pr_update "
                         f"(action=update, no new commit, target branch unchanged)")
                state._pr_sub_matches_early = []
            else:
                state._pr_sub_matches_early = _match_pr_subscription(state.repo_key, state.evt, state.event_type, state._pr_branch_early)
        else:
            state._pr_sub_matches_early = _match_pr_subscription(state.repo_key, state.evt, state.event_type, state._pr_branch_early)
        if state._pr_sub_matches_early:
            state._issue_scene_id_early = ""
            if state._pre_issue_id:
                try:
                    from src.api.session_store import get_issue_scene
                    state._issue_scene_id_early, _ = get_issue_scene(state.repo_key, state._pre_issue_id)
                except Exception:
                    pass
            state._issue_qa_skill_early = ""
            if state._issue_scene_id_early:
                state._issue_qa_skill_early = _scene_qa_skill(state.repo_key, state._issue_scene_id_early, state._pr_sub_matches_early)
            state._pr_sub_before_filter_early = state._pr_sub_matches_early
            state._pr_sub_matches_early = _filter_pr_sub_matches(state._pr_sub_matches_early, state._issue_scene_id_early, bool(state._issue_scene_id_early), state._issue_qa_skill_early)
            if not state._pr_sub_matches_early and state._pr_sub_before_filter_early:
                from src.domains.runtime.event_store import append_skipped_event
                append_skipped_event(state.repo_key, state.event_type, "pr_sub_filtered_bound_issue",
                                     issue_id=state._pre_issue_id)
            state._pr_sub_matches_early = _gate_pr_review_matches(
                state.repo_key, state.evt, state.event_type, state._pr_sub_matches_early)
            if state._pr_sub_matches_early:
                if state._is_bot_actor:
                    state._early_dispatched = set()
                    for _extra in state._pr_sub_matches_early:
                        _dispatch_pr_subscription_extra(state.repo_key, state.evt, state.event_type, _extra)
                        state._early_dispatched.add(_extra[0])
                    state.evt["_pr_sub_early_dispatched"] = state._early_dispatched
                    log.info(f"Pipeline: PR subscription pre-match -> scenes={[m[0] for m in state._pr_sub_matches_early]} (bot actor, before self-loop check)")
                else:
                    log.info(f"Pipeline: PR subscription pre-match skipped (actor={state.actor} not bot, deferred to main route)")

    state._resume_applied = False
    if state.event_type in _COMMENT_EVENT_TYPES and not state._is_bot_actor:
        try:
            state._payload = state.evt.get("payload", {}) or {}
            state._oa = state._payload.get("object_attributes", {}) or {}
            state._note = str(state._oa.get("note") or (state._payload.get("comment") or {}).get("body") or state._payload.get("body") or "")

            state._issue_num = ""
            try:
                state._issue_num = _comment_issue_ident(state._payload)
            except Exception as _swallow_e:
                log.warning(f"_stage_admit: swallowed exception: {_swallow_e}")
                _record_swallowed("event_pipeline._stage_admit")
            state._dev_cmd = ""
            state._dev_action = ""
            if _handle_issue_comment_developer_command(state):
                return _PIPELINE_STOP, state
            if state.event_type == "issue_comment" and is_actionable_issue_number(state._issue_num):
                state._resumed, state._selection = _resume_issue_from_waiting_reply(
                    state.repo_key, state._issue_num, state._note)
                if state._resumed:
                    state._resume_applied = True
                    if state._selection:
                        state.evt["_awaiting_selection"] = state._selection
                    log.info(f"Pipeline: issue #{state._issue_num} awaiting_input → processing "
                             f"(issue_comment reply, pending_review preserved, "
                             f"selection={state._selection or '-'})")
        except Exception as e:
            log.warning(f"Pipeline: developer command / resume check failed: {e}")

    return _stage_admit_2(state)

def _stage_admit_2(state):
    if state.event_type == "issue_comment" and state._pre_issue_id and not state._is_bot_actor \
            and is_actionable_issue_number(str(state._pre_issue_id).lstrip("#")):
        try:
            from src.api.session_store import get_issue_status
            state._tc_status = str(get_issue_status(state.repo_key, state._pre_issue_id) or "")
            if state._tc_status in ("cancelled", "failed"):
                state._tc_payload = state.evt.get("payload", {}) or {}
                state._tc_cid = ""
                try:
                    from src.kernel.repo_key import parse_repo_key
                    from src.kernel.outbound_ledger import extract_event_content_id
                    state._tc_cid = extract_event_content_id(parse_repo_key(state.repo_key)[0], state._tc_payload)
                except Exception as _tc_ce:
                    log.warning(f"Pipeline: terminal pending comment id resolve failed: {_tc_ce}")
                from src.domains.runtime.event_store import append_terminal_suppressed_event
                state._tc_seq = append_terminal_suppressed_event(
                    state.repo_key, event_type=state.event_type,
                    title=state.evt.get("title", "") or state.event_type,
                    issue_id=state._pre_issue_id, source=state.source, actor=state.actor,
                    summary=f"@{state.actor} 评论了终态 Issue {state._pre_issue_id}（待 resume 补投）",
                    payload=state._tc_payload, entity_type="issue", comment_id=state._tc_cid,
                    reason="issue_terminal_pending")
                if state._tc_seq == 0:
                    log.warning(f"Pipeline: issue_comment pending replay INSERT failed "
                                f"repo={state.repo_key} issue={state._pre_issue_id} status={state._tc_status} "
                                f"comment={state._tc_cid or '?'} (event_skipped audit only, "
                                f"allow-through)")
                else:
                    state.result["seq"] = state._tc_seq if state._tc_seq > 0 else abs(state._tc_seq)
                    state.result["skipped"] = "issue_terminal_pending"
                    log.info(f"Pipeline: issue_comment pending replay recorded repo={state.repo_key} "
                             f"issue={state._pre_issue_id} status={state._tc_status} seq={state.result['seq']}")
                    if state._tc_status == "failed":
                        try:
                            from src.domains.runtime.engine.terminal_failed_recovery import (
                                recover_failed_issue_from_comment,
                            )
                            _tfr = recover_failed_issue_from_comment(
                                state.repo_key, state._pre_issue_id)
                            log.info(f"Pipeline: failed terminal comment triage repo={state.repo_key} "
                                     f"issue={state._pre_issue_id} action={_tfr.get('action')} "
                                     f"retryable={(_tfr.get('triage') or {}).get('retryable')}")
                        except Exception as _tfr_e:
                            log.warning(f"Pipeline: failed terminal comment recovery failed "
                                        f"repo={state.repo_key} issue={state._pre_issue_id} "
                                        f"(pending only): {_tfr_e}")
                    return _PIPELINE_STOP, state
        except Exception as _tc_e:
            log.warning(f"Pipeline: issue terminal pending guard failed (allow-through): {_tc_e}")

    if state.actor and state.repo_key:
        if state.event_type in _COMMENT_EVENT_TYPES and state._is_bot_actor:
            if isinstance(state.evt.get("payload"), dict):
                state.evt["payload"]["self_generated"] = True
                state.evt["payload"]["self_generated_role"] = str(state.actor or "")
        if _should_skip_self_loop(state.event_type, state._is_bot_actor):
            if state.event_type in _COMMENT_EVENT_TYPES and _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                log.info(f"Pipeline: self-loop guard bypassed for authorized clear redispatch "
                         f"(actor={state.actor}, repo={state.repo_key})")
            else:
                _record_self_loop_skip(state.repo_key, state.event_type, state.actor, state._pre_issue_id or "")
                return _PIPELINE_STOP, state
        try:
            from src.kernel.token_resolver import TokenResolver, create_action_handler
            from src.domains.mgmt.public import create_provider_from_repo_key
            state._provider = create_provider_from_repo_key(state.repo_key)
            state._resolver = TokenResolver(state._provider)
            state._config_result = state._resolver.resolve_config_level(state.repo_key)
            state._config_result.issue_id = state._pre_issue_id or ""
            if state._config_result.level:
                state._handler = create_action_handler(state._config_result)
                if state._handler:
                    state._allow_through = False
                    if state.event_type == "pull_request_merged" and state.evt.get("_sre_merge_exempt"):
                        state._allow_through = True
                    elif state.event_type == "issue_opened" and state._is_bot_actor:
                        state._allow_through = True
                        state.evt["_bot_opened"] = True
                    elif state.event_type == "issue_opened" and state._config_result.level != "user":
                        try:
                            state._payload = state.evt.get("payload", {}) or {}
                            state._oa = state._payload.get("object_attributes", {}) or {}
                            state._body = state._oa.get("description", "") or ""
                            if "## 父任务" in state._body:
                                state._allow_through = True
                        except Exception:
                            pass
                    if state._allow_through:
                        if state.evt.get("_sre_merge_exempt"):
                            log.info(f"Pipeline: self-loop guard bypassed for sre exempt-after-close "
                                     f"(actor={state.actor}, repo={state.repo_key}, merge→sre)")
                        elif state.evt.get("_bot_opened"):
                            log.info(f"Pipeline: bot={state.actor} opened issue, allow through for scene recommend (Issue #565)")
                        else:
                            log.info(f"Pipeline: bot={state.actor} created subtask issue, allow through")
                    else:
                        state._is_self_loop = state._handler.is_self_loop_actor(state.actor, state.event_type, state._config_result)
                        if state._is_self_loop:
                            state._loop_type = "self_loop_path_b" if state._config_result.level == "user" else "self_loop"
                            if _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                                log.info(f"Pipeline: self-loop guard bypassed for authorized clear redispatch "
                                         f"(actor={state.actor}, level={state._config_result.level}, repo={state.repo_key})")
                            else:
                                log.info(f"Pipeline skip: self-loop detected (actor={state.actor}, level={state._config_result.level}, repo={state.repo_key})")
                                from src.domains.runtime.event_store import append_skipped_event
                                append_skipped_event(state.repo_key, state.event_type, state._loop_type, state.actor, issue_id=state._pre_issue_id)
                                return _PIPELINE_STOP, state
        except Exception as _e:
            log.warning(f"Pipeline: handler.is_self_loop_actor failed, fallback to legacy check: {_e}")
            state.bot_usernames = state._bot_usernames_early
            if state.actor in state.bot_usernames:
                state._allow_through = False
                if state.event_type == "pull_request_merged" and state.evt.get("_sre_merge_exempt"):
                    state._allow_through = True
                elif state.event_type == "issue_opened":
                    state._allow_through = True
                    state.evt["_bot_opened"] = True
                if state._allow_through:
                    if state.evt.get("_sre_merge_exempt"):
                        log.info(f"Pipeline: self-loop guard bypassed for sre exempt-after-close "
                                 f"(fallback, actor={state.actor}, repo={state.repo_key})")
                    else:
                        log.info(f"Pipeline: bot={state.actor} opened issue, allow through for scene recommend (fallback, Issue #565)")
                elif _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                    log.info(f"Pipeline: self-loop guard bypassed for authorized clear redispatch "
                             f"(fallback, actor={state.actor}, repo={state.repo_key})")
                else:
                    log.info(f"Pipeline skip: bot={state.actor} self-action (fallback)")
                    from src.domains.runtime.event_store import append_skipped_event
                    append_skipped_event(state.repo_key, state.event_type, "self_loop", state.actor, issue_id=state._pre_issue_id)
                    return _PIPELINE_STOP, state
            if _is_path_b_self_loop(state.repo_key, state.actor, state.event_type, state._pre_issue_id or ""):
                if _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                    log.info(f"Pipeline: path B self-loop guard bypassed for authorized clear redispatch "
                             f"(fallback, actor={state.actor}, repo={state.repo_key})")
                else:
                    log.info(f"Pipeline skip: path B self-loop detected (fallback, actor={state.actor}, repo={state.repo_key})")
                    from src.domains.runtime.event_store import append_skipped_event
                    append_skipped_event(state.repo_key, state.event_type, "self_loop_path_b", state.actor, issue_id=state._pre_issue_id)
                    return _PIPELINE_STOP, state
    if state.event_type == "issue_opened":
        try:
            state._payload = state.evt.get("payload", {}) or {}
            if not state._payload.get("_grape_internal_trigger"):
                state._oa_io = state._payload.get("object_attributes", {}) or {}
                state._body_io = str(state._oa_io.get("description") or state._payload.get("issue", {}).get("body") or "")
                if "## 父任务" not in state._body_io:
                    from src.kernel.repo_key import parse_repo_key
                    state._provider_name = parse_repo_key(state.repo_key)[0] if state.repo_key else ""
                    from src.kernel.outbound_ledger import is_our_outbound
                    state._issue_key = str(state._oa_io.get("iid") or state._oa_io.get("number")
                                     or (state._payload.get("issue", {}) or {}).get("number") or "")
                    if state._issue_key and is_our_outbound(state._provider_name, state.repo_key, "issue", state._issue_key):
                        if _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                            log.info(f"Pipeline: outbound ledger guard bypassed for authorized clear "
                                     f"redispatch (issue_opened, issue={state._issue_key}, repo={state.repo_key})")
                        else:
                            log.info(f"Pipeline skip: outbound ledger hit (issue_opened, issue={state._issue_key}, repo={state.repo_key})")
                            from src.domains.runtime.event_store import append_skipped_event
                            append_skipped_event(state.repo_key, state.event_type, "outbound_ledger_hit", issue_id=state._pre_issue_id or state._issue_key)
                            return _PIPELINE_STOP, state
        except Exception as e:
            log.warning(f"Pipeline: outbound ledger issue_opened check failed (allow-through): {e}")
    if state.event_type == "issue_opened" and state._is_bot_actor:
        state._rl_subtask = False
        try:
            state._rl_payload = state.evt.get("payload", {}) or {}
            state._rl_body = str((state._rl_payload.get("object_attributes", {}) or {}).get("description", "")
                           or (state._rl_payload.get("issue", {}) or {}).get("body") or "")
            if "## 父任务" in state._rl_body:
                state._rl_subtask = True
        except Exception:
            pass
        if not state._rl_subtask and _bot_open_recommend_rate_limited(state.repo_key):
            if state.defer_rate_limited:
                state._wait = _bot_open_recommend_retry_after(state.repo_key)
                log.info(f"Pipeline defer: bot open recommend rate limited "
                         f"(repo={state.repo_key}, actor={state.actor}, issue={state._pre_issue_id}, "
                         f"retry_after={state._wait:.1f}s)")
                raise BotOpenRateLimited(state.repo_key, state._wait, issue_id=state._pre_issue_id)
            log.info(f"Pipeline skip: bot open recommend rate limited (repo={state.repo_key}, actor={state.actor}, issue={state._pre_issue_id})")
            from src.domains.runtime.event_store import append_skipped_event
            append_skipped_event(state.repo_key, state.event_type, "bot_open_recommend_rate_limited", state.actor, issue_id=state._pre_issue_id)
            return _PIPELINE_STOP, state
    if state.event_type in ("issue_closed", "pull_request_opened", "pull_request_updated", "pull_request_merged",
                      "issue_reopened", "issue_assigned", "issue_labeled"):
        try:
            state._payload = state.evt.get("payload", {}) or {}
            state._pr_opened_exempt = (state.event_type == "pull_request_opened")
            state._pr_update_triggers = (state.event_type == "pull_request_updated"
                                   and _pr_update_triggers_subscription(state._payload))
            if state.evt.get("_sre_merge_exempt"):
                log.info(f"Pipeline: outbound ledger guard bypassed for sre exempt-after-close "
                         f"(event={state.event_type}, repo={state.repo_key})")
            if not state._pr_opened_exempt and not state._pr_update_triggers \
                    and not state.evt.get("_sre_merge_exempt"):
                from src.kernel.repo_key import parse_repo_key
                state._provider_name = parse_repo_key(state.repo_key)[0] if state.repo_key else ""
                from src.kernel.outbound_ledger import is_our_outbound
                state._oa_cl = state._payload.get("object_attributes", {}) or {}
                state._num_cl = str(state._oa_cl.get("iid") or state._oa_cl.get("number")
                              or (state._payload.get("issue", {}) or {}).get("number") or "")
                if state._num_cl:
                    if state.event_type == "issue_closed":
                        state._ct = "issue_close"
                    elif "merge" in state.event_type:
                        state._ct = "pr_merge"
                    elif state.event_type.startswith("pr") or state.event_type.startswith("pull_request"):
                        state._ct = "pr"
                    else:
                        state._ct = "issue_meta"
                    if is_our_outbound(state._provider_name, state.repo_key, state._ct, state._num_cl):
                        if _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                            log.info(f"Pipeline: outbound ledger guard bypassed for authorized clear "
                                     f"redispatch ({state._ct}, num={state._num_cl}, repo={state.repo_key})")
                        else:
                            log.info(f"Pipeline skip: outbound ledger hit ({state._ct}, num={state._num_cl}, repo={state.repo_key})")
                            from src.domains.runtime.event_store import append_skipped_event
                            append_skipped_event(state.repo_key, state.event_type, "outbound_ledger_hit", issue_id=state._pre_issue_id or state._num_cl)
                            return _PIPELINE_STOP, state
        except Exception as e:
            log.warning(f"Pipeline: outbound ledger close/pr check failed (allow-through): {e}")
    if state.event_type in _COMMENT_EVENT_TYPES:
        try:
            state._payload = state.evt.get("payload", {}) or {}
            from src.kernel.repo_key import parse_repo_key
            state._provider_name = parse_repo_key(state.repo_key)[0] if state.repo_key else ""
            from src.kernel.outbound_ledger import is_our_outbound, extract_event_content_id, content_hash_md5
            state._cid = extract_event_content_id(state._provider_name, state._payload)
            state._note = str((state._payload.get("object_attributes") or {}).get("note")
                        or (state._payload.get("comment") or {}).get("body") or state._payload.get("body") or "")
            if state._cid and is_our_outbound(state._provider_name, state.repo_key, "issue_comment", state._cid,
                                        content_hash=content_hash_md5(state._note)):
                if _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                    log.info(f"Pipeline: outbound ledger guard bypassed for authorized clear "
                             f"redispatch (issue_comment id={state._cid}, repo={state.repo_key})")
                elif state.event_type == "issue_comment" and state._resume_applied:
                    log.info(f"Pipeline: outbound ledger hit but resume supersedes "
                             f"(user clarification reply consumed for issue={state._pre_issue_id}), allow through")
                else:
                    log.info(f"Pipeline skip: outbound ledger hit (id={state._cid}, repo={state.repo_key}, event={state.event_type})")
                    from src.domains.runtime.event_store import append_skipped_event
                    append_skipped_event(state.repo_key, state.event_type, "outbound_ledger_hit", issue_id=state._pre_issue_id)
                    return _PIPELINE_STOP, state
        except Exception as e:
            log.warning(f"Pipeline: outbound ledger check failed (allow-through): {e}")
        try:
            state._payload = state.evt.get("payload", {}) or {}
            state._oa = state._payload.get("object_attributes", {}) or {}
            state._note = str(state._oa.get("note") or (state._payload.get("comment") or {}).get("body") or state._payload.get("body") or "")
            if "<!-- grape-auto-comment -->" in state._note:
                if _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                    log.info(f"Pipeline: auto-comment marker guard bypassed for authorized clear "
                             f"redispatch, event={state.event_type}")
                else:
                    log.info(f"Pipeline skip: system auto-comment marker detected, event={state.event_type}")
                    from src.domains.runtime.event_store import append_skipped_event
                    append_skipped_event(state.repo_key, state.event_type, "system_auto_comment", issue_id=state._pre_issue_id)
                    return _PIPELINE_STOP, state
        except Exception as e:
            log.warning(f"Pipeline: auto-comment marker check failed: {e}")

    return _stage_admit_3(state)

def _stage_admit_3(state):
    if state.event_type == "issue_updated":
        try:
            state._payload = state.evt.get("payload", {}) or {}
            from src.kernel.repo_key import parse_repo_key
            state._provider_name = parse_repo_key(state.repo_key)[0] if state.repo_key else ""
            from src.kernel.outbound_ledger import is_our_outbound, content_hash_md5
            state._oa_ed = state._payload.get("object_attributes", {}) or {}
            state._desc_ed = _issue_description_text(state._payload)
            state._edit_key = str(state._oa_ed.get("iid") or state._oa_ed.get("number")
                            or (state._payload.get("issue", {}) or {}).get("number") or "")
            if state._desc_ed and state._edit_key:
                if is_our_outbound(state._provider_name, state.repo_key, "issue_edit", state._edit_key,
                                   content_hash=content_hash_md5(state._desc_ed)):
                    if _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                        log.info(f"Pipeline: outbound ledger guard bypassed for authorized clear "
                                 f"redispatch (issue_edit, issue={state._edit_key}, repo={state.repo_key})")
                    else:
                        log.info(f"Pipeline skip: outbound ledger hit (issue_edit, issue={state._edit_key}, repo={state.repo_key})")
                        from src.domains.runtime.event_store import append_skipped_event
                        append_skipped_event(state.repo_key, state.event_type, "outbound_ledger_hit", issue_id=state._pre_issue_id)
                        return _PIPELINE_STOP, state
        except Exception as e:
            log.warning(f"Pipeline: outbound ledger issue_edit check failed (allow-through): {e}")
        try:
            state._payload = state.evt.get("payload", {}) or {}
            state._desc = _issue_description_text(state._payload)
            if "<!-- grape-auto-comment -->" in state._desc:
                if _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                    log.info(f"Pipeline: auto-comment marker guard bypassed for authorized clear "
                             f"redispatch (issue_updated), event={state.event_type}")
                else:
                    log.info(f"Pipeline skip: auto-comment marker in issue_updated description, event={state.event_type}")
                    from src.domains.runtime.event_store import append_skipped_event
                    append_skipped_event(state.repo_key, state.event_type, "system_auto_comment", issue_id=state._pre_issue_id)
                    return _PIPELINE_STOP, state
        except Exception as e:
            log.warning(f"Pipeline: issue_updated marker check failed: {e}")

    if state.event_type == "issue_updated":
        try:
            state._payload = state.evt.get("payload", {}) or {}
            state._changes = state._payload.get("changes", {}) or {}
            state._content_keys = [k for k in ("title", "description") if k in state._changes]
            state._label_changed = "labels" in state._changes
            if state._label_changed and not state._content_keys:
                log.info(f"Pipeline skip: issue_updated with only label change (likely bot label echo)")
                from src.domains.runtime.event_store import append_skipped_event
                append_skipped_event(state.repo_key, state.event_type, "label_only_change", issue_id=state._pre_issue_id)
                return _PIPELINE_STOP, state
        except Exception as e:
            log.warning(f"Pipeline: issue_updated label-only check failed: {e}")

    if state.event_type in _COMMENT_EVENT_TYPES:
        try:
            from src.kernel.event_scope import (
                comment_loop_metadata, is_comment_loop_exceeded)
            state._loop_payload = state.evt.get("payload", {}) or {}
            state._loop_meta = comment_loop_metadata(state._loop_payload)
            if state._loop_meta:
                state._loop_payload.setdefault("_loop", {}).update(state._loop_meta)
                state.evt["payload"] = state._loop_payload
                if is_comment_loop_exceeded(state._loop_meta.get("loop_depth", 0)):
                    from src.domains.runtime.event_store import append_skipped_event
                    append_skipped_event(
                        state.repo_key, state.event_type, "comment_loop_exceeded",
                        detail=(f"parent_comment_id="
                                f"{state._loop_meta.get('parent_comment_id', '')} "
                                f"loop_depth={state._loop_meta.get('loop_depth', 0)}"),
                        issue_id=state._pre_issue_id)
                    state.result["skipped"] = "comment_loop_exceeded"
                    log.info(f"Pipeline skip: comment loop depth exceeded "
                             f"(event={state.event_type}, issue={state._pre_issue_id}, "
                             f"loop_depth={state._loop_meta.get('loop_depth', 0)}, repo={state.repo_key})")
                    return _PIPELINE_STOP, state
        except Exception as _loop_e:
            log.warning(f"Pipeline: comment loop metadata check failed (allow-through): {_loop_e}")

    if state.event_type == ISSUE_CLOSED and not state.replay:
        state._ac = _maybe_autoclose_issue_closed(state.repo_key, state.event_type, state.evt, state._pre_issue_id)
        if state._ac.get("handled"):
            log.info(f"Pipeline: issue_closed autoclose "
                     f"{state.repo_key}/#{state._pre_issue_id} reason={state._ac.get('reason')} "
                     f"(skip remaining pipeline)")
            from src.domains.runtime.event_store import append_skipped_event
            append_skipped_event(state.repo_key, state.event_type,
                                 f"issue_closed_autoclose:{state._ac.get('reason')}",
                                 issue_id=state._pre_issue_id)
            state.result["skipped"] = f"issue_closed_autoclose:{state._ac.get('reason')}"
            return _PIPELINE_STOP, state
    if not state.replay:
        try:
            from src.api.event_rule import evaluate_event_action
            state._vcs_source = state.evt.get("source", "") or ""
            state._d = evaluate_event_action(
                state.event_type, state.evt.get("payload", {}) or {},
                vcs_source=state._vcs_source,
                bot_usernames=set(state._bot_usernames_early) if state.actor else None)
            if state._d["decision"] == "skip":
                log.info(f"Pipeline skip: {state._d['reason']} (event_action_filter, actor={state._d['actor_type']})")
                from src.domains.runtime.event_store import append_skipped_event
                from src.domains.runtime.pipeline.dispatch_closure import (
                    PHASE_PRECHECK, decision_skip)
                state._skip_decision = decision_skip(state._d["reason"], PHASE_PRECHECK)
                state._skip_detail = ""
                if state._d.get("self_generated"):
                    state._skip_detail = (f"self_generated=true "
                                    f"role={state._d.get('self_generated_role', '')}")
                append_skipped_event(
                    state.repo_key, state.event_type, state._d["reason"],
                    detail=(f"phase={state._skip_decision['phase']} "
                            f"reason={state._skip_decision['reason']} {state._skip_detail}").strip(),
                    issue_id=state._pre_issue_id)
                return _PIPELINE_STOP, state
            if state._d["decision"] == "side_effect":
                if state._d.get("side_effect") == "close_issue_tasks":
                    try:
                        from src.domains.runtime.issues_center import close_issue_tasks
                        state._ce_id = (state.evt.get("payload", {}) or {}).get("object_attributes", {}) or {}
                        state._ce_num = str(state._ce_id.get("iid") or state._ce_id.get("number") or "").lstrip("#")
                        if is_actionable_issue_number(state._ce_num):
                            state._ce_n = close_issue_tasks(state.repo_key, native_issue_number(state._ce_num))
                            log.info(f"Pipeline (L1 side_effect): closed tasks for issue #{state._ce_num} ({state._ce_n} rows)")
                    except Exception as _ce:
                        log.warning(f"Pipeline L1 side_effect close_issue_tasks failed: {_ce}")
                else:
                    log.info(f"Pipeline side_effect: {state._d['side_effect'] or 'n/a'} (event_action_filter)")
                from src.domains.runtime.event_store import append_skipped_event
                append_skipped_event(state.repo_key, state.event_type, f"side_effect:{state._d.get('side_effect', '')}",
                                     issue_id=state._pre_issue_id)
                return _PIPELINE_STOP, state
        except Exception as e:
            log.warning(f"Pipeline: event_action_filter check failed: {e}")

    return _PIPELINE_GO, state

def _stage_route(state):
    state._is_scene_recommend = False
    if state.event_type == "issue_opened":
        state._rel_rid = resolve_issue_id(state.evt.get("payload", {}) or {}) or state.evt.get("issue_id", "")
        if state._rel_rid:
            try:
                from src.domains.runtime.issues_center import is_release_subissue
                if is_release_subissue(state.repo_key, state._rel_rid):
                    log.info(f"Pipeline: release sub-issue {state._rel_rid} skip vod "
                             f"(direct sre dispatch, Issue #627 Plan C)")
                    from src.domains.runtime.event_store import append_skipped_event
                    append_skipped_event(state.repo_key, state.event_type, "release_subissue",
                                         issue_id=state._rel_rid)
                    return _PIPELINE_STOP, state
            except Exception as _rel_e:
                log.warning(f"Pipeline: release sub-issue check failed, fallback to vod: {_rel_e}")
        state.agent_type, _existing_scene, state._is_scene_recommend = \
            _resolve_issue_opened_agent(state.repo_key, state.evt)
        if state.agent_type != "vod":
            log.info(f"Pipeline: issue_opened scene first node -> {state.agent_type} (scene entry role)")
        else:
            log.info("Pipeline: issue_opened -> VOD (stage init)")
        try:
            from src.domains.runtime.project_info.builder import maybe_refresh_project_info
            from src.kernel.repo import Repo
            state._pi_token = Repo(state.repo_key).bot_token
            threading.Thread(target=maybe_refresh_project_info, args=(state.repo_key, state._pi_token), daemon=True).start()
        except Exception as e:
            log.warning(f"Pipeline: project-info refresh trigger failed: {e}")
    else:
        if state.event_type in PR_EVENT_TYPES:
            state._default = PR_DEFAULT_AGENT
        elif state.event_type in ISSUE_EVENT_TYPES:
            state._default = "issue"
        else:
            state._default = NON_ISSUE_EVENT_ROUTE.get(state.event_type, "")
        state.agent_type = _resolve_issue_stage_agent(state.repo_key, state.event_type, state.evt.get("payload", {}) or {}, state._default,
                                                pre_issue_id=state._pre_issue_id)
        if state.evt.get("_sre_merge_exempt"):
            state._scene_route_agent = state.agent_type
            state.agent_type = role_to_legacy(RELEASE_EVIDENCE)
            log.info(f"Pipeline: sre exempt-after-close routing override "
                     f"'{state._scene_route_agent}' -> 'sre' (repo={state.repo_key})")
        log.info(f"Pipeline: routing result -> agent_type='{state.agent_type}'")
    if (state.event_type == "pull_request_merged" and to_role(state.agent_type) == RELEASE_EVIDENCE
            and state.evt.get("_sre_exempt_reason") in ("sre_already_ran", "release_done")):
        log.info(f"Pipeline: merge replay for {state._pre_issue_id or ''} -> skip sre dispatch "
                 f"(reason={state.evt.get('_sre_exempt_reason')})")
        from src.domains.runtime.event_store import append_skipped_event
        state._replay_reason = str(state.evt.get("_sre_exempt_reason") or "sre_already_ran")
        append_skipped_event(state.repo_key, state.event_type, state._replay_reason, issue_id=state._pre_issue_id)
        return _PIPELINE_STOP, state
    state._pr_branch = resolve_pr_target_branch(state.evt)
    if state._pr_branch and not state.evt.get("branch"):
        state.evt["branch"] = state._pr_branch
    if state.event_type in PR_EVENT_TYPES:
        state._pr_sub_payload = state.evt.get("payload", {}) or {}
        state._pr_sub_action = str(state._pr_sub_payload.get("_raw_action", "") or
                             (state._pr_sub_payload.get("object_attributes", {}) or {}).get("action", "")).lower()
        if state.event_type == "pull_request_merged" or state._pr_sub_action == "merge":
            state._pr_sub_matches = []
        elif state._pr_sub_action == "update" and state.event_type == "pull_request_updated":
            state._pr_sub_matches = (_match_pr_subscription(state.repo_key, state.evt, state.event_type, state._pr_branch)
                               if _pr_update_triggers_subscription(state._pr_sub_payload) else [])
        else:
            state._pr_sub_matches = _match_pr_subscription(state.repo_key, state.evt, state.event_type, state._pr_branch)
        if state._pr_sub_matches:
            state._issue_scene_id = ""
            if state._pre_issue_id:
                try:
                    from src.api.session_store import get_issue_scene
                    state._issue_scene_id, _ = get_issue_scene(state.repo_key, state._pre_issue_id)
                except Exception:
                    pass
            state._pr_sub_matches_before_filter = state._pr_sub_matches
            state._pr_sub_matches = _filter_pr_sub_matches(
                state._pr_sub_matches, state._issue_scene_id, bool(state._issue_scene_id),
                (_scene_qa_skill(state.repo_key, state._issue_scene_id, state._pr_sub_matches)
                 if state._issue_scene_id else ""))
            if not state._pr_sub_matches and state._pr_sub_matches_before_filter:
                from src.domains.runtime.event_store import append_skipped_event
                append_skipped_event(state.repo_key, state.event_type, "pr_sub_filtered_bound_issue",
                                     issue_id=state._pre_issue_id)
            state._early_dispatched = state.evt.get("_pr_sub_early_dispatched")
            if state._early_dispatched:
                state._pr_sub_matches = [m for m in state._pr_sub_matches if m[0] not in state._early_dispatched]
            state._pr_sub_matches = _gate_pr_review_matches(
                state.repo_key, state.evt, state.event_type, state._pr_sub_matches)
            if state._pr_sub_matches:
                if not state.agent_type:
                    state._first = state._pr_sub_matches[0]
                    state.evt["_pr_sub_scene_id"] = state._first[0]
                    state.evt["_pr_sub_skill"] = state._first[1]
                    state.evt["_pr_sub_engine_ids"] = state._first[2]
                    if state._first[3]:
                        state.evt["_pr_sub_sre_skill"] = state._first[3]
                        state.evt["_pr_sub_sre_engine_ids"] = state._first[4]
                    for _extra in state._pr_sub_matches[1:]:
                        _dispatch_pr_subscription_extra(state.repo_key, state.evt, state.event_type, _extra)
                    state.agent_type = "qa"
                    log.info(f"Pipeline: PR subscription triggered -> scene={state._first[0]} agent=qa branch={state._pr_branch}")
                else:
                    for _extra in state._pr_sub_matches:
                        _dispatch_pr_subscription_extra(state.repo_key, state.evt, state.event_type, _extra)
                    log.info(f"Pipeline: PR subscription parallel dispatch -> scenes={[m[0] for m in state._pr_sub_matches]} (main='{state.agent_type}')")
    state._sub_agent = _match_repo_subscription(state.repo_key, state.event_type, state._pr_branch)
    if not state.agent_type:
        if state._sub_agent:
            state.agent_type = state._sub_agent
            log.info(f"Pipeline: repo subscription matched (fallback) -> agent_type='{state._sub_agent}'")
    elif state._sub_agent and state._sub_agent != state.agent_type:
        _dispatch_subscription_agent(state.repo_key, state.evt, state.event_type, state._sub_agent, state.agent_type)
        log.info(f"Pipeline: subscription double-path -> extra event for '{state._sub_agent}' (main='{state.agent_type}')")
    if not state.agent_type:
        state._reason = "issue_done" if (state.event_type in ISSUE_EVENT_TYPES or state.event_type in PR_EVENT_TYPES) else "no_route"
        if state.event_type in _COMMENT_EVENT_TYPES and state._pre_issue_id:
            try:
                from src.api.session_store import get_issue_stage_read as _gis_cmt
                state._cmt_stage, state._cmt_read_failed = _gis_cmt(state.repo_key, state._pre_issue_id)
                if not state._cmt_stage and not state._cmt_read_failed:
                    state._reason = "no_active_stage"
            except Exception as _nas_e:
                log.warning(f"Pipeline: no-active-stage reason check failed: {_nas_e}")
        log.info(f"Pipeline: no route for type={state.event_type} ({state._reason}), skip")
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(state.repo_key, state.event_type, state._reason, issue_id=state._pre_issue_id)
        return _PIPELINE_STOP, state
    if state.event_type in _COMMENT_EVENT_TYPES and state._pre_issue_id and state.agent_type and not state.replay:
        try:
            from src.domains.runtime.pipeline.comment_increment import (
                evaluate_comment_increment)
            state._inc = evaluate_comment_increment(
                state.repo_key, state._pre_issue_id, state.event_type, state.agent_type,
                state.evt.get("payload", {}) or {}, actor=state.actor)
            state._inc_fp = state._inc.get("fingerprint") or {}
            if state._inc_fp and isinstance(state.evt.get("payload"), dict):
                state.evt["payload"]["_comment_increment"] = state._inc_fp
            if state._inc.get("skip"):
                from src.domains.runtime.event_store import append_skipped_event
                append_skipped_event(state.repo_key, state.event_type, state._inc["reason"],
                                     detail=state._inc.get("detail", ""),
                                     issue_id=state._pre_issue_id)
                state.result["skipped"] = state._inc["reason"]
                log.info(f"Pipeline skip: {state._inc['reason']} (issue={state._pre_issue_id}, "
                         f"agent={state.agent_type}, {state._inc.get('detail', '')}, repo={state.repo_key})")
                return _PIPELINE_STOP, state
        except Exception as _inc_e:
            log.warning(f"Pipeline: comment increment check failed (allow-through): {_inc_e}")

    from src.api.session_store import set_issue_stage
    if state.event_type == "issue_opened":
        state._rid = resolve_issue_id(state.evt.get("payload", {})) or state.evt.get("issue_id", "")
        if state._rid:
            state._asg = _fetch_issue_assignee(state.repo_key, state._rid)
            if not state._asg:
                state._asg = state.actor or ""
                if state._asg:
                    log.info(f"Pipeline: issue_assignee API empty, fallback to actor={state._asg} for {state._rid}")
            set_issue_stage(state.repo_key, state._rid, state.agent_type or "vod", state.agent_type or "vod", assignee=state._asg)
            log.info(f"Pipeline: issue_state init {state.agent_type or 'vod'} for {state._rid} assignee={state._asg or 'none'}")
            state._parent = _parse_parent_issue_from_payload(state.evt.get("payload", {}) or {})
            if state._parent:
                try:
                    from src.api.session_store import set_parent_issue
                    set_parent_issue(state.repo_key, state._rid, state._parent)
                    log.info(f"Pipeline: subtask detected, issue={state._rid} parent={state._parent}")
                except Exception as _swallow_e:
                    log.warning(f"_stage_route: swallowed exception: {_swallow_e}")
                    _record_swallowed("event_pipeline._stage_route")
    elif state.agent_type == "vod":
        from src.api.session_store import get_issue_stage
        state._rid2 = resolve_issue_id(state.evt.get("payload", {}) or {}) or state.evt.get("issue_id", "")
        if state._rid2 and not get_issue_stage(state.repo_key, state._rid2):
            set_issue_stage(state.repo_key, state._rid2, "vod", "vod")
            log.info(f"Pipeline: issue_state init vod for {state._rid2}")
    if state.event_type == "pull_request_merged" and to_role(state.agent_type) == RELEASE_EVIDENCE:
        try:
            from src.domains.mgmt.public import get_repo_token_with_refresh
            state._sre_api_token = get_repo_token_with_refresh(state.repo_key) or ""
            state._rid_sre = resolve_pr_issue_id(state.evt.get("payload", {}) or {}, state._sre_api_token, repo_key=state.repo_key) \
                or resolve_issue_id(state.evt.get("payload", {}) or {}) \
                or state.evt.get("issue_id", "")
        except Exception:
            state._rid_sre = resolve_issue_id(state.evt.get("payload", {}) or {}) or state.evt.get("issue_id", "")
        if state._rid_sre:
            from src.api.session_store import get_issue_stage as _gis
            state._st_sre = _gis(state.repo_key, state._rid_sre)
            state._exempt_stage = False
            if state.evt.get("_sre_merge_exempt"):
                try:
                    from src.domains.runtime.sre_merge_exempt import (
                        allow_sre_after_close as _allow_sre)
                    state._exempt_stage = bool(_allow_sre(state.repo_key, state._rid_sre,
                                                    require_merge=False)[0])
                except Exception as _exempt_e:
                    log.warning(f"Pipeline: sre exempt recheck failed for {state._rid_sre}: "
                                f"{_exempt_e}")
            if (state._st_sre and _merged_release_pending(state.repo_key, state._rid_sre, state._st_sre)) or state._exempt_stage:
                if state._exempt_stage:
                    try:
                        from src.domains.runtime.sre_merge_exempt import resume_card_for_sre
                        resume_card_for_sre(state.repo_key, state._rid_sre)
                    except Exception as _sre_resume_e:
                        log.warning(f"Pipeline: sre exempt resume failed for {state._rid_sre}: "
                                    f"{_sre_resume_e}")
                else:
                    try:
                        from src.api.session_store import get_issue_status as _gist
                        if _gist(state.repo_key, state._rid_sre) == "pending_review":
                            state._num_sre = str(state._rid_sre).lstrip("#")
                            if is_native_issue_ident(state._num_sre):
                                from src.domains.runtime.issues_center import _resume_issue_waiting
                                if _resume_issue_waiting(state.repo_key, native_issue_number(state._num_sre)):
                                    log.info(f"Pipeline: PR merged treated as review pass, "
                                             f"pending_review→processing for {state._rid_sre}")
                    except Exception as _resume_e:
                        log.warning(f"Pipeline: PR merged resume pending_review failed "
                                    f"for {state._rid_sre}: {_resume_e}")
                set_issue_stage(state.repo_key, state._rid_sre, "sre", "sre")
                log.info(f"Pipeline: PR merged, advance stage {(state._st_sre or {}).get('stage')}→sre "
                         f"for {state._rid_sre} (release pending, exempt_after_close={state._exempt_stage})")

    try:
        from src.domains.runtime.issues_center import ensure_issue_task, close_issue_tasks
        state._iid3 = resolve_issue_id(state.evt.get("payload", {}) or {}) or state.evt.get("issue_id", "") or ""
        if state._iid3:
            state._num3 = str(state._iid3).lstrip("#")
            if is_actionable_issue_number(state._num3):
                state._p3 = state.evt.get("payload", {}) or {}
                state._o3 = state._p3.get("object_attributes", {}) or {}
                state._act3 = str(state._o3.get("action", "") or "").lower()
                state._closed = state._act3 in ("close", "closed") or str(state._o3.get("state", "") or "").lower() == "closed"
                if state._closed:
                    state._n3 = close_issue_tasks(state.repo_key, native_issue_number(state._num3))
                    log.info(f"Pipeline: issue closed -> complete tasks #{state._num3} ({state._n3} rows)")
                elif state.event_type in ISSUE_EVENT_TYPES:
                    state._asg3 = ""
                    try:
                        state._al3 = state._p3.get("assignees") or []
                        if isinstance(state._al3, list) and state._al3 and isinstance(state._al3[0], dict):
                            state._asg3 = state._al3[0].get("username") or state._al3[0].get("login") or ""
                    except Exception:
                        pass
                    if not state._asg3:
                        try:
                            state._asg3 = _fetch_issue_assignee(state.repo_key, state._iid3) or ""
                        except Exception:
                            pass
                    state._sender3 = ""
                    try:
                        state._snd = state._p3.get("sender") or state._p3.get("user") or {}
                        if isinstance(state._snd, dict):
                            state._sender3 = state._snd.get("username") or state._snd.get("login") or ""
                    except Exception:
                        pass
                    state._t3 = str(state._o3.get("title", "") or "") if isinstance(state._o3, dict) else ""
                    if not state._t3:
                        state._t3 = state.evt.get("title", "") or ""
                    ensure_issue_task(state.repo_key, native_issue_number(state._num3), title=state._t3, assignee=state._asg3,
                                      event_type=state.event_type, sender=state._sender3)
                    log.info(f"Pipeline: ensure task #{state._num3} assignee={state._asg3 or state._sender3 or '(owner)'}")
                    if state._asg3:
                        try:
                            from src.api.session_store import sync_issue_assignee
                            if sync_issue_assignee(state.repo_key, state._iid3, state._asg3):
                                log.info(f"Pipeline: issue assignee backfilled #{state._num3} assignee={state._asg3}")
                        except Exception as _asg_e:
                            log.warning(f"Pipeline: issue assignee backfill skipped #{state._num3}: {_asg_e}")
    except Exception as _e:
        log.warning(f"Pipeline: task-center sync failed: {_e}")

    return _PIPELINE_GO, state

def _stage_guard(state):
    if isinstance(getattr(state, "evt", None), dict) and state.evt.get("_scene_required_error"):
        return _PIPELINE_GO, state
    from src.api.session_store import is_agent_enabled
    if not is_agent_enabled(state.repo_key, state.agent_type):
        log.info(f"Pipeline: agent '{state.agent_type}' disabled for repo={state.repo_key}, skip")
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(state.repo_key, state.event_type, "agent_disabled", state.agent_type, issue_id=state._pre_issue_id)
        return _PIPELINE_STOP, state
    if (not getattr(state, "_is_scene_recommend", False)
            and state._pre_issue_id and state.agent_type
            and state.event_type not in ("a2a_event", "cross_scene_handoff")):
        try:
            from src.domains.runtime.routes.webhook import _scene_node_check
            state._scene_ck = _scene_node_check(state.repo_key, state._pre_issue_id.lstrip("#"), state.agent_type)
            if not state._scene_ck.get("in_scene"):
                log.info(f"Pipeline: agent '{state.agent_type}' not in scene '{state._scene_ck.get('scene_id')}' for issue=#{state._pre_issue_id}, skip (event_type={state.event_type}, nodes={[n.get('id') for n in state._scene_ck.get('nodes') or []]})")
                from src.domains.runtime.event_store import append_skipped_event
                append_skipped_event(state.repo_key, state.event_type, "not_in_scene", state.agent_type, issue_id=state._pre_issue_id)
                return _PIPELINE_STOP, state
        except Exception as _scene_e:
            log.warning(f"Pipeline: scene node check failed: {_scene_e}")

    return _PIPELINE_GO, state

def _stage_dispatch(state):
    state.backend = None
    state.runtime_id = 0
    state.skill_name = ""
    state.skill_id = 0
    state.skill_path = ""
    state.repo_name = state.repo_key
    try:
        with db_lock:
            state.c = _rt_db.cursor()
            state.c.execute("SELECT runtime_id, skill, skill_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?", (state.repo_name, state.agent_type))
            state.row = state.c.fetchone()
            if state.row:
                state.runtime_id = state.row[0] or 0
                state.backend = ""
                if state.row[0]:
                    state.c.execute("SELECT name FROM agent_runtimes WHERE id=?", (state.row[0],))
                    state.brow = state.c.fetchone()
                    if state.brow and state.brow[0]:
                        state.backend = state.brow[0]
                state.skill_id = state.row[2] or 0
                state.skill_name = state.row[1] or ""
                if state.skill_id:
                    from src.domains.mgmt.public import get_skill_by_id
                    state._sk = get_skill_by_id(state.skill_id)
                    if state._sk:
                        state.skill_name = state._sk.get("skill_name") or state.skill_name
                        state.skill_path = state._sk.get("skill_path") or state.skill_name
                log.info(f"Pipeline: agent session found, backend={state.backend}, skill={state.skill_name or '(default)'}, skill_id={state.skill_id}")
    except Exception as e:
        log.warning(f"Pipeline: agent session lookup failed: {e}")

    state._issue_scene = "default"
    state._issue_scene_uid = 0
    state._early_issue_id = _resolve_pre_issue_id(
        state.event_type, state.evt.get("payload", {}) or {}, state.repo_key, state.evt.get("issue_id", ""), state._pre_pr_token)
    if state._early_issue_id:
        try:
            from src.api.session_store import get_issue_scene
            state._issue_scene, state._issue_scene_uid = get_issue_scene(state.repo_key, state._early_issue_id)
            state._issue_scene = state._issue_scene or ""
        except Exception:
            pass
    if not state._issue_scene_uid:
        state._issue_scene_uid = _scene_user_id(state.repo_key, state._early_issue_id, state.actor,
                                          scene_id=state._issue_scene)
    log.info(f"Pipeline: scene resolved -> scene_id={state._issue_scene} uid={state._issue_scene_uid} issue={state._early_issue_id or '(none)'}")
    state._soul_text = ""
    state._soul_name = ""
    state._is_pr_sub = bool(state.evt.get("_pr_sub_scene_id"))
    if state._is_pr_sub:
        state._sub_skill = str(state.evt.get("_pr_sub_skill") or "")
        state._issue_scene = state.evt["_pr_sub_scene_id"]
        state.skill_id = 0
        if state._sub_skill.startswith("soul:"):
            state.skill_name = ""
            state.skill_path = ""
            state._soul_text, state._soul_name = resolve_soul_from_pipeline_pair(
                state.repo_key, "qa", scene_id=state._issue_scene, user_id=state._issue_scene_uid)
        else:
            state.skill_name = state._sub_skill
            state.skill_path = state.skill_name
            state._sub_sid = resolve_scene_node_skill_id(state.repo_key, "qa", scene_id=state._issue_scene,
                                                   user_id=state._issue_scene_uid)
            try:
                from src.domains.mgmt.public import resolve_skill_dispatch
                state._res = resolve_skill_dispatch(state.skill_name, state._sub_sid, repo_key=state.repo_key,
                                              user_id=state._issue_scene_uid,
                                              scene_id=state._issue_scene, node_tag="qa",
                                              agent_type="qa", allow_user=False)
                state.skill_id = state._res["skill_id"]
                if state._res.get("skill_name"):
                    state.skill_name = state._res["skill_name"]
                if state._res.get("skill_path"):
                    state.skill_path = state._res["skill_path"]
                _apply_skill_dispatch_payload(state.evt, state._res)
            except Exception as _se979:
                log.warning(f"Pipeline (PR-sub): skill dispatch resolve failed: {_se979}")
            if state.skill_name:
                state._soul_text, state._pair_name = resolve_soul_from_pipeline_pair(
                    state.repo_key, "qa", scene_id=state._issue_scene, user_id=state._issue_scene_uid)
                if state._soul_text:
                    state._soul_name = state._pair_name
                    log.warning(f"scene_node_dual_binding agent=qa scene={state._issue_scene} "
                                f"skill={state.skill_name}: skill is primary, soul appended")
        state.backend = ""
        log.info(f"Pipeline (PR-sub): skill from scene nodes: {state.skill_name} sid={state.skill_id} "
                 f"soul={'yes' if state._soul_text else 'no'} (scene={state._issue_scene})")
    if state._is_scene_recommend:
        state.skill_name = ""
        state.skill_id = 0
        state.skill_path = ""
        log.info("Pipeline (plugin): 智能推荐模式, skip skill resolution")
    elif is_plugin_mode() and state._issue_scene and not state._is_pr_sub:
        state._pipe_skill = resolve_skill_from_pipeline(state.repo_key, state.agent_type, scene_id=state._issue_scene, user_id=state._issue_scene_uid)
        state._skill_cleared = False
        if not state._pipe_skill:
            state._node_soul_raw = resolve_soul_from_pipeline_pair(
                state.repo_key, state.agent_type, scene_id=state._issue_scene, user_id=state._issue_scene_uid)[0]
            if state._node_soul_raw:
                state.skill_name = ""
                state.skill_id = 0
                state.skill_path = ""
                state._skill_cleared = True
                log.info(f"Pipeline (plugin): soul-only node, clear session skill "
                         f"(agent={state.agent_type} scene={state._issue_scene})")
        if not state._skill_cleared:
            from src.domains.mgmt.public import resolve_skill_dispatch
            state._node_sid = resolve_scene_node_skill_id(state.repo_key, state.agent_type, scene_id=state._issue_scene,
                                                    user_id=state._issue_scene_uid)
            state._res = resolve_skill_dispatch(state._pipe_skill, state._node_sid, repo_key=state.repo_key,
                                          user_id=state._issue_scene_uid,
                                          scene_id=state._issue_scene, node_tag=state.agent_type,
                                          agent_type=state.agent_type, allow_user=False)
            _apply_skill_dispatch_payload(state.evt, state._res)
            state.skill_name = state._res.get("skill_name") or state.skill_name
            state.skill_path = state._res.get("skill_path") or state.skill_path or state._pipe_skill
            state.skill_id = int(state._res.get("skill_id") or 0)
            log.info(f"Pipeline (plugin): issue scene skill override: {state.agent_type}={state._pipe_skill} sid={state.skill_id} (scene={state._issue_scene})")
    if state._issue_scene and not state._is_scene_recommend and not state._soul_text:
        state._soul_text, state._pair_name = resolve_soul_from_pipeline_pair(
            state.repo_key, state.agent_type, scene_id=state._issue_scene, user_id=state._issue_scene_uid)
        if state._soul_text:
            state._soul_name = state._pair_name
            if state.skill_name:
                log.warning(f"scene_node_dual_binding agent={state.agent_type} scene={state._issue_scene} "
                            f"skill={state.skill_name}: skill is primary, soul appended")
    if state._soul_text:
        state.evt["_soul"] = state._soul_text
        state.evt["_soul_name"] = state._soul_name
    if not state.backend or not state.skill_name:
        if state._is_pr_sub:
            pass
        elif state._soul_text:
            state.backend = ""
            log.info(f"Pipeline (plugin): soul-only node, skip skill fallback "
                     f"(agent={state.agent_type} scene={state._issue_scene})")
        elif state._is_scene_recommend:
            state.skill_name = ""
            state.backend = ""
            log.info("Pipeline (plugin): 智能推荐模式, using recommender prompt (no skill)")
        elif is_plugin_mode():
            state._pipe_skill = resolve_skill_from_pipeline(state.repo_key, state.agent_type, scene_id=state._issue_scene, user_id=state._issue_scene_uid)
            if state._pipe_skill:
                state.skill_name = state._pipe_skill
                state.backend = state.backend or ""
                from src.domains.mgmt.public import resolve_skill_dispatch
                state._node_sid = resolve_scene_node_skill_id(state.repo_key, state.agent_type,
                                                        scene_id=state._issue_scene,
                                                        user_id=state._issue_scene_uid)
                state._res = resolve_skill_dispatch(state._pipe_skill, state._node_sid, repo_key=state.repo_key,
                                              user_id=state._issue_scene_uid,
                                              scene_id=state._issue_scene, node_tag=state.agent_type,
                                              agent_type=state.agent_type, allow_user=False)
                if state._res.get("skill_name"):
                    state.skill_name = state._res["skill_name"]
                state.skill_id = int(state._res.get("skill_id") or 0)
                state.skill_path = state._res.get("skill_path") or state._pipe_skill
                _apply_skill_dispatch_payload(state.evt, state._res)
                log.info(f"Pipeline (plugin): skill for {state.agent_type}={state._pipe_skill} sid={state.skill_id} (scene={state._issue_scene})")
        if not state.skill_name and not state._is_scene_recommend:
            try:
                state._defaults_path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "configs", "agent-skill-mapping.json")
                if os.path.exists(state._defaults_path):
                    with open(state._defaults_path, "r", encoding="utf-8") as _f:
                        state._defaults = json.load(_f)
                    state._scene = state._defaults.get("scenes", {}).get(state._issue_scene, state._defaults.get("scenes", {}).get("default", {}))
                    state._mapping = state._scene.get("mapping", {}) if isinstance(state._scene, dict) else {}
                    state._default_skill = state._mapping.get(state.agent_type, "")
                    if state._default_skill:
                        state.backend = ""
                        state.skill_name = state._default_skill
                        log.info(f"Pipeline: using default skill for {state.agent_type}={state._default_skill} (scene={state._issue_scene})")
                    else:
                        log.info(f"Pipeline: no agent session and no default skill for {state.agent_type}, skip")
                        from src.domains.runtime.event_store import append_skipped_event
                        append_skipped_event(state.repo_key, state.event_type, "no_skill_config", state.agent_type, issue_id=state._pre_issue_id)
                        return _PIPELINE_STOP, state
                else:
                    log.info(f"Pipeline: no agent session for repo={state.repo_name}, agent={state.agent_type}, skip")
                    from src.domains.runtime.event_store import append_skipped_event
                    append_skipped_event(state.repo_key, state.event_type, "no_agent_session", state.agent_type, issue_id=state._pre_issue_id)
                    return _PIPELINE_STOP, state
            except Exception as e:
                log.warning(f"Pipeline: failed to load default skill config: {e}")
                from src.domains.runtime.event_store import append_skipped_event
                append_skipped_event(state.repo_key, state.event_type, "skill_config_error", str(e)[:200], issue_id=state._pre_issue_id)
                return _PIPELINE_STOP, state
    state.payload = state.evt.get("payload", {})
    if state.event_type == "pull_request_merged" and isinstance(state.payload, dict):
        try:
            from src.kernel.landed_sha import event_landed_fields
            from src.kernel.landed_sha_metrics import observe_landed_status

            _landed_fields = event_landed_fields(state.payload)
            state.payload.update(_landed_fields)
            _ev_status = _landed_fields.get("landed_sha_status") or ""
            _ev_decision = ("alarmed" if _landed_fields.get("landed_sha_mismatch")
                            else _ev_status if _ev_status in ("unverified", "unknown")
                            else "passed")
            observe_landed_status(_ev_status, _ev_decision)
            if _landed_fields.get("landed_sha_mismatch"):
                log.warning(f"Issue #7171 pull_request_merged landed_sha mismatch "
                            f"repo={state.repo_key} "
                            f"landed={(_landed_fields.get('landed_sha') or '-')[:12]} "
                            f"head={(_landed_fields.get('head_sha_at_merge') or '-')[:12]}")
        except Exception as _landed_e:
            log.warning(f"Issue #7171 landed_sha enrich failed: {_landed_e}")
    if state.event_type in PR_EVENT_TYPES:
        try:
            if state.event_type == "pull_request_merged":
                state._pr_issue = resolve_merged_issue_id(state.payload, state.repo_key, state._pre_pr_token)
            else:
                state._pr_issue = resolve_pr_issue_id(state.payload, state._pre_pr_token, repo_key=state.repo_key)
            if state._pr_issue:
                state.issue_id = state._pr_issue
                log.info(f"Pipeline: PR 关联 Issue -> {state.issue_id}")
            else:
                state.issue_id = state.evt.get("issue_id", "")
                log.info(f"Pipeline: PR 无关联 Issue，issue_id={state.issue_id or '(none)'}")
        except Exception as e:
            log.warning(f"Pipeline: resolve PR issue failed: {e}")
            state.issue_id = state.evt.get("issue_id", "")
    else:
        state.issue_id = resolve_issue_id(state.payload) or state.evt.get("issue_id", "")
    if not state.issue_id and state.evt.get("_pr_sub_scene_id"):
        state.pr_obj = state.payload.get("pull_request", {}) or state.payload.get("merge_request", {}) or {}
        state.obj_attrs = state.payload.get("object_attributes", {}) or {}
        state.pr_num, _ = _extract_pr_number(state.evt, state.payload, state.event_type)
        if not state.pr_num:
            state.pr_num = state.pr_obj.get("number", state.pr_obj.get("iid", "")) or state.obj_attrs.get("iid", "")
        if state.pr_num:
            state._sub_scene = state.evt["_pr_sub_scene_id"]
            state.issue_id = f"#pr_{state.pr_num}_{state._sub_scene}"
            state.evt["_pr_sub_pr_number"] = state.pr_num
            log.info(f"Pipeline: PR subscription pseudo issue_id={state.issue_id}")
    state.title = state.evt.get("title", "") or state.event_type
    log.info(f"Pipeline: issue_id={state.issue_id or '(none)'}, title={state.title}")

    state.actor = state.evt.get("actor", "")
    state.branch = state.evt.get("branch", "")
    if state.event_type == "issue_opened":
        state.summary = f"新 Issue {state.issue_id}: {state.title}" if state.issue_id else f"新 Issue: {state.title}"
    elif state.event_type == "issue_updated":
        state.summary = f"Issue {state.issue_id} 已更新" if state.issue_id else "Issue 已更新"
    elif state.event_type == "issue_comment":
        state.summary = f"@{state.actor} 评论了 Issue {state.issue_id}" if state.issue_id else f"@{state.actor} 发表了评论"
    elif state.event_type == "note_hook_pr":
        state.summary = f"@{state.actor} 评论了 PR {state.issue_id}" if state.issue_id else f"@{state.actor} 评论了 PR"
    elif state.event_type == "pull_request_opened":
        state.summary = f"新 PR {state.issue_id}: {state.title}" if state.issue_id else f"新 PR: {state.title}"
    elif state.event_type == "pull_request_updated":
        state.summary = f"PR {state.issue_id} 已更新" if state.issue_id else "PR 已更新"
    elif state.event_type == "pull_request_merged":
        state.summary = f"PR {state.issue_id} 已合并: {state.title}" if state.issue_id else f"PR 已合并: {state.title}"
    elif state.event_type == "push":
        state.summary = f"@{state.actor} 推送到 {state.branch}" if state.branch else f"@{state.actor} 推送了代码"
    elif state.event_type == "tag_created":
        state.summary = f"创建标签: {state.title}" if state.title else "创建新标签"
    elif state.event_type == "release_created":
        state.summary = f"发布 Release: {state.title}" if state.title else "发布新 Release"
    elif state.event_type == "build_start":
        state.summary = "构建开始"
    elif state.event_type == "build_failure":
        state.summary = f"构建失败: {state.title}" if state.title else "构建失败"
    elif state.event_type == "deploy_start":
        state.summary = "部署开始"
    elif state.event_type == "deploy_failure":
        state.summary = "部署失败"
    elif state.event_type == "issue_labeled":
        state.summary = f"Issue {state.issue_id} 已打标签" if state.issue_id else "Issue 已打标签"
    elif state.event_type == "vod_signal":
        state.summary = f"VOD 信号: {state.title}" if state.title else "VOD 信号"
    elif state.event_type == "a2a_event":
        state.summary = f"A2A: {state.actor} → {state.agent_type}"
    else:
        state.summary = state.title or state.event_type
    log.info(f"Pipeline: summary={state.summary}")

    state._entity_type = "pull_request" if state.event_type in PR_EVENT_TYPES else ("issue" if state.event_type in ISSUE_EVENT_TYPES else "")

    state._scene_id_for_event = state.evt.get("_pr_sub_scene_id", "") or state._issue_scene
    state._seq = 0
    return _stage_dispatch_2(state)

def _stage_dispatch_2(state):
    if state.issue_id and state.agent_type and state.event_type not in _COMMENT_EVENT_TYPES:
        from src.domains.runtime.event_store import (
            append_skipped_event, _utc_now_str, payload_size_guard,
            _register_pr_review_dedupe_keys,
        )
        try:
            with db_lock:
                state._dc = _rt_db.cursor()
                state._dc.execute(
                    "INSERT OR IGNORE INTO event_active_guard "
                    "(repo_key, issue_id, agent_type, seq, created_at) VALUES (?,?,?,0,?)",
                    (state.repo_key, state.issue_id or "#0", state.agent_type, _utc_now_str()))
                if state._dc.rowcount == 0:
                    log.info(f"Pipeline: dedup skip — (issue,agent)=({state.issue_id},{state.agent_type}) "
                             f"guard already held (active/recent)")
                    append_skipped_event(state.repo_key, state.event_type,
                                         f"dedup:active_{state.agent_type}_for_{state.issue_id}",
                                         issue_id=state.issue_id)
                    state._dc.execute(
                        "SELECT seq FROM event_active_guard WHERE repo_key=? AND issue_id=? "
                        "AND agent_type=? LIMIT 1",
                        (state.repo_key, state.issue_id or "#0", state.agent_type))
                    state._guard_row = state._dc.fetchone()
                    state.result["existing_seq"] = int(state._guard_row[0] or 0) if state._guard_row else 0
                    state.result["pending_claim"] = state.result["existing_seq"] <= 0
                    state.result["skipped"] = "duplicate_active_task"
                    return _PIPELINE_STOP, state
                if state.event_type not in _GENERIC_DEDUP_EXEMPT_EVENT_TYPES:
                    from src.kernel.time_utils import db_now_str
                    state._window_floor = db_now_str(-_EVENT_DEDUP_WINDOW_SECONDS)
                    _dedup_exempt = tuple(sorted(_GENERIC_DEDUP_EXEMPT_EVENT_TYPES))
                    state._dc.execute(
                        "SELECT seq FROM events WHERE repo_key=? AND issue_id=? AND agent_type=? "
                        f"AND event_type NOT IN ({','.join('?' for _ in _dedup_exempt)}) "
                        "AND created_at >= ? ORDER BY seq DESC LIMIT 1",
                        (state.repo_key, state.issue_id or "#0", state.agent_type,
                         *_dedup_exempt, state._window_floor))
                    state._recent_row = state._dc.fetchone()
                    if state._recent_row:
                        log.info(f"Pipeline: dedup skip — recent event within "
                                 f"{_EVENT_DEDUP_WINDOW_SECONDS}s for "
                                 f"(issue,agent)=({state.issue_id},{state.agent_type}) "
                                 f"(type={state.event_type})")
                        append_skipped_event(state.repo_key, state.event_type,
                                             f"dedup:recent_{state.event_type}_{_EVENT_DEDUP_WINDOW_SECONDS}s_for_{state.agent_type}",
                                             issue_id=state.issue_id)
                        state._dc.execute(
                            "DELETE FROM event_active_guard WHERE repo_key=? AND issue_id=? AND agent_type=?",
                            (state.repo_key, state.issue_id or "#0", state.agent_type))
                        _rt_db.commit()
                        state.result["existing_seq"] = int(state._recent_row[0] or 0)
                        state.result["skipped"] = "duplicate_recent_window"
                        return _PIPELINE_STOP, state
                state._payload_json = json.dumps(state.payload or {})
                state._payload_bytes = len(state._payload_json.encode("utf-8"))
                if not payload_size_guard(state._payload_bytes, state.event_type, state.repo_key,
                                          state.issue_id or "#0"):
                    state._dc.execute(
                        "DELETE FROM event_active_guard WHERE repo_key=? AND issue_id=? "
                        "AND agent_type=? AND seq=0",
                        (state.repo_key, state.issue_id or "#0", state.agent_type))
                    _rt_db.commit()
                    append_skipped_event(
                        state.repo_key, state.event_type, "event_payload_rejected",
                        detail=f"bytes={state._payload_bytes}", issue_id=state.issue_id or "#0")
                    state.result["skipped"] = "event_payload_rejected"
                    return _PIPELINE_STOP, state
                from src.domains.runtime.event_store import _events_column_exists
                from src.domains.runtime.migrations.events_pr_number_column import (
                    event_pr_number_from_payload,
                )
                _ev_cols = ("repo_key, issue_id, event_type, source, agent_type, title, "
                            "actor, summary, payload, status, result, scene_id, entity_type")
                _ev_vals = [state.repo_key, state.issue_id or "#0", state.event_type,
                            state.source, state.agent_type, state.title, state.actor,
                            state.summary, state._payload_json, "pending", "",
                            state._scene_id_for_event, state._entity_type]
                if _events_column_exists(state._dc, "pr_number"):
                    _ev_cols += ", pr_number"
                    _ev_vals.append(event_pr_number_from_payload(state.payload))
                state._dc.execute(
                    f"INSERT INTO events ({_ev_cols}) "
                    f"VALUES ({','.join('?' * len(_ev_vals))})",
                    tuple(_ev_vals)
                )
                state._seq = state._dc.lastrowid or 0
                state._dc.execute("SELECT seq FROM events WHERE seq=?", (state._seq,))
                if not state._dc.fetchone():
                    _rt_db.rollback()
                    log.warning(f"Pipeline: INSERT returned lastrowid={state._seq} but row not found (WAL conflict?), repo={state.repo_key}, type={state.event_type}")
                else:
                    _register_pr_review_dedupe_keys(state._dc, state.repo_key, state.payload, state._seq)
                    if str(state.issue_id or "").startswith("#pr_"):
                        from src.domains.runtime.pr_subscription_summary import mark_pr_subscription_dirty
                        mark_pr_subscription_dirty(state._dc, state.repo_key, state.issue_id)
                    _rt_db.commit()
                    state._dc.execute(
                        "UPDATE event_active_guard SET seq=? WHERE repo_key=? AND issue_id=? AND agent_type=? AND seq=0",
                        (state._seq, state.repo_key, state.issue_id or "#0", state.agent_type))
                    _rt_db.commit()
        except Exception as _de:
            log.warning(f"Pipeline: dedup+insert failed: {_de}")
            try:
                with db_lock:
                    state._dc2 = _rt_db.cursor()
                    state._dc2.execute(
                        "DELETE FROM event_active_guard WHERE repo_key=? AND issue_id=? AND agent_type=? AND seq IN (0,?)",
                        (state.repo_key, state.issue_id or "#0", state.agent_type, state._seq or 0))
                    _rt_db.commit()
            except Exception as _swallow_e:
                log.warning(f"_stage_dispatch_2: swallowed exception: {_swallow_e}")
                _record_swallowed("event_pipeline._stage_dispatch_2")
    else:
        from src.domains.runtime.event_store import append_event
        state._comment_cid = ""
        state._idem_key = ""
        state._event_payload = state.payload
        state._comment_hash = ""
        if state.event_type in _COMMENT_EVENT_TYPES:
            try:
                from src.kernel.repo_key import parse_repo_key
                from src.kernel.outbound_ledger import extract_event_content_id
                state._provider = parse_repo_key(state.repo_key)[0] if state.repo_key else ""
                state._comment_cid = extract_event_content_id(state._provider, state.payload)
                if state._comment_cid:
                    state._idem_key = f"comment:{state._comment_cid}"
            except Exception as _ike:
                log.warning(f"Pipeline: comment idempotency key build failed: {_ike}")
            try:
                from src.domains.runtime.event_store import comment_content_fingerprint
                state._comment_hash = comment_content_fingerprint(_comment_note_text(state.payload))
            except Exception as _hke:
                log.warning(f"Pipeline: comment content fingerprint failed: {_hke}")
        state._dedup_hit = {}
        state._dedup_ready = False
        state._dedup_window = 0.0
        state._dedup_ts = 0.0
        if state.event_type in _COMMENT_EVENT_TYPES and state._comment_hash and state.issue_id and state.agent_type:
            try:
                from src.domains.runtime.event_store import (
                    DUPLICATE_COMMENT_CONTENT_REASON,
                    append_comment_dedup_event,
                    comment_dedup_now,
                    comment_dedup_window_seconds,
                    find_recent_duplicate_comment,
                )
                state._dedup_window = comment_dedup_window_seconds()
                state._dedup_ts = comment_dedup_now()
                state._event_payload = dict(state.payload or {})
                state._event_payload["_dedup"] = {
                    "content_hash": state._comment_hash,
                    "comment_id": state._comment_cid,
                    "ts": state._dedup_ts,
                }
                state._dedup_ready = True
            except Exception as _ce:
                log.warning(f"Pipeline: comment content dedup setup failed (allow-through): {_ce}")
        if state._dedup_ready:
            with db_lock:
                state._dedup_hit = find_recent_duplicate_comment(
                    state.repo_key, state.issue_id, state.event_type, state._comment_hash, state._dedup_window,
                    comment_id=state._comment_cid)
                state._same_id = bool(state._comment_cid) and (
                    state._dedup_hit.get("same_id") is True
                    or str(state._dedup_hit.get("comment_id") or "") == str(state._comment_cid))
                if state._dedup_hit and not state._same_id:
                    state._seq = append_comment_dedup_event(
                        state.repo_key, event_type=state.event_type, title=state.title, issue_id=state.issue_id,
                        source=state.source, agent_type=state.agent_type, actor=state.actor,
                        scene_id=state._scene_id_for_event, entity_type=state._entity_type,
                        dedup={
                            "dedup_of_seq": state._dedup_hit.get("seq", 0),
                            "source_comment_id": state._dedup_hit.get("comment_id", ""),
                            "comment_id": state._comment_cid,
                            "content_hash": state._comment_hash,
                            "window_seconds": state._dedup_window,
                            "ts": state._dedup_ts,
                        })
                    if state._seq > 0:
                        state.result["skipped"] = DUPLICATE_COMMENT_CONTENT_REASON
                        state.result["dedup_of_seq"] = state._dedup_hit.get("seq", 0)
                        log.info(f"Pipeline: comment content dedup skip — issue={state.issue_id}, "
                                 f"comment={state._comment_cid or '?'} matches seq={state._dedup_hit.get('seq')} "
                                 f"(source_comment={state._dedup_hit.get('comment_id') or '?'})")
                        return _PIPELINE_STOP, state
                    log.warning(
                        "Pipeline: dedup evidence insert failed, fallback to normal "
                        f"append (seq={state._seq}) — issue={state.issue_id}, comment={state._comment_cid or '?'}")
                state._seq = append_event(
                    repo_key=state.repo_key, event_type=state.event_type, title=state.title,
                    issue_id=state.issue_id or "#0", source=state.source, agent_type=state.agent_type,
                    actor=state.actor, summary=state.summary, payload=state._event_payload,
                    status="pending", scene_id=state._scene_id_for_event,
                    entity_type=state._entity_type, idempotency_key=state._idem_key)
        else:
            state._seq = append_event(
                repo_key=state.repo_key,
                event_type=state.event_type,
                title=state.title,
                issue_id=state.issue_id or "#0",
                source=state.source,
                agent_type=state.agent_type,
                actor=state.actor,
                summary=state.summary,
                payload=state._event_payload,
                status="pending",
                scene_id=state._scene_id_for_event,
                entity_type=state._entity_type,
                idempotency_key=state._idem_key,
            )
        if state._seq < 0:
            from src.domains.runtime.event_store import append_skipped_event
            state._hit_seq = -int(state._seq)
            append_skipped_event(state.repo_key, state.event_type, "duplicate_comment_delivery",
                                 detail=f"comment_id={state._comment_cid} idempotent_hit_seq={state._hit_seq}",
                                 issue_id=state.issue_id or "#0")
            state.result["skipped"] = "duplicate_comment_delivery"
            state.result["idempotent"] = True
            state.result["idempotent_hit_seq"] = state._hit_seq
            return _PIPELINE_STOP, state
    state.seq = state._seq
    if not state.seq:
        from src.domains.runtime.event_store import append_skipped_event as _append_skipped
        from src.domains.runtime.event_store import payload_size_exceeded as _payload_size_exceeded
        state._payload_bytes = len(json.dumps(state.payload or {}).encode("utf-8"))
        state._reason = ("event_payload_rejected" if _payload_size_exceeded(state._payload_bytes)
                   else "event_insert_failed")
        _append_skipped(state.repo_key, state.event_type, state._reason,
                        detail=f"bytes={state._payload_bytes}", issue_id=state.issue_id or "#0")
        from src.kernel.repo_key import from_repo_key as _from_repo_key
        state.result.update({"seq": 0, "event_type": state.event_type, "skill": state.agent_type,
                       "backend": state.backend, "skill_name": state.skill_name,
                       "repo_key": _from_repo_key(state.repo_key), "ok": False,
                       "issue_id": state.issue_id, "repository": state.evt["repository"],
                       "skipped": state._reason})
        log.error(f"Pipeline: event not stored (seq=0, {state._reason}), dispatch aborted: "
                  f"repo={state.repo_key}, type={state.event_type}, agent={state.agent_type}, "
                  f"issue={state.issue_id or '#0'}, payload_bytes={state._payload_bytes}")
        return _PIPELINE_STOP, state
    if state.seq and state.issue_id and state.agent_type and state.event_type != "a2a_event":
        try:
            db.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except Exception:
            pass
    log.info(f"Pipeline: event created, seq={state.seq}, repo_key={state.repo_key}, agent={state.agent_type}, issue_id={state.issue_id or '#0'}")

    from src.kernel.repo_key import from_repo_key
    state.result.update({"seq": state.seq, "event_type": state.event_type, "skill": state.agent_type,
                   "backend": state.backend, "skill_name": state.skill_name,
                   "repo_key": from_repo_key(state.repo_key), "ok": True, "issue_id": state.issue_id,
                   "repository": state.evt["repository"]})

    _scene_required_err = str((getattr(state, "evt", None) or {}).get("_scene_required_error") or "")
    if _scene_required_err:
        _scene_required_code = str((getattr(state, "evt", None) or {}).get("_scene_required_code") or "scene_required")
        _fail_event(state.seq, _scene_required_err, diag={
            "code": _scene_required_code, "phase": "dispatch"})
        state.result.update({"ok": False, "skipped": _scene_required_code,
                             "error": _scene_required_err})
        return _PIPELINE_STOP, state

    if _skip_dispatch_for_takeover(state.repo_key, state.seq, state.issue_id, state.agent_type):
        state.result["skipped"] = "already_taken_over"
        return _PIPELINE_STOP, state
    if state.event_type == "issue_comment" and state._comment_cid and state.seq > 0 and state.agent_type:
        try:
            from src.domains.runtime.comment_dispatch_ledger import (
                DUPLICATE_REASON as _LD_DUPLICATE_REASON,
                STALE_REASON,
                canonical_issue_id as _ld_canonical_issue,
                claim_comment_dispatch as _ld_claim,
                comment_created_ts as _ld_created_ts,
                extract_source_comment_id as _ld_source_cid,
                is_chain_terminal_comment as _ld_terminal)
            _ld_payload = state.evt.get("payload", {}) or {}
            _ld_issue = _ld_canonical_issue(state.issue_id)
            _ld_kind, _ld_info = _ld_claim(
                state.repo_key, _ld_issue, state.agent_type, state._comment_cid, state.seq,
                source_comment_id=_ld_source_cid(_ld_payload),
                comment_ts=_ld_created_ts(_ld_payload),
                author=extract_comment_author(_ld_payload),
                chain_terminal=_ld_terminal(_comment_note_text(_ld_payload)))
            if _ld_kind in ("duplicate", "stale"):
                from src.domains.runtime.event_store import (
                    append_skipped_event as _ld_append_skip,
                    mark_comment_dispatch_skipped as _ld_mark_skip)
                _ld_reason = (STALE_REASON if _ld_kind == "stale"
                              else _LD_DUPLICATE_REASON)
                _ld_hit_seq = int((_ld_info or {}).get("event_seq") or 0)
                _ld_hit_txt = str(_ld_hit_seq) if _ld_hit_seq > 0 else "unknown"
                if _ld_kind == "stale":
                    _ld_note = (f"{STALE_REASON}（comment_id={state._comment_cid} 为旧件，"
                                f"同链已有更晚评论 comment_id="
                                f"{(_ld_info or {}).get('comment_id') or '?'}，"
                                f"本事件 seq={state.seq} 不再派发）")
                    _ld_detail = (f"comment_id={state._comment_cid} decision=stale "
                                  f"newer_comment_id="
                                  f"{(_ld_info or {}).get('comment_id') or '?'} "
                                  f"idempotent_hit_seq={_ld_hit_txt} "
                                  f"event_seq={state.seq}")
                else:
                    _ld_note = (f"{_LD_DUPLICATE_REASON}（comment_id="
                                f"{state._comment_cid} 已派发，命中事件 seq={_ld_hit_txt}，"
                                f"本事件 seq={state.seq} 不再新建任务段）")
                    _ld_detail = (f"comment_id={state._comment_cid} decision=duplicate "
                                  f"idempotent_hit_seq={_ld_hit_txt} event_seq={state.seq}")
                _ld_mark_skip(state.seq, _ld_note)
                _ld_append_skip(state.repo_key, state.event_type, _ld_reason, detail=_ld_detail,
                                issue_id=_ld_issue)
                state.result["skipped"] = _ld_reason
                state.result["idempotent"] = True
                if _ld_hit_seq > 0:
                    state.result["idempotent_hit_seq"] = _ld_hit_seq
                log.info(f"Pipeline: comment dispatch ledger skip — issue={state.issue_id} "
                         f"comment={state._comment_cid} decision={_ld_kind} "
                         f"hit_seq={_ld_hit_txt} event_seq={state.seq}")
                return _PIPELINE_STOP, state
        except Exception as _ld_e:
            log.warning(f"Pipeline: comment dispatch ledger check failed (allow): {_ld_e}")

    if state.event_type in _COMMENT_EVENT_TYPES and state.seq > 0 and state.agent_type:
        try:
            import hashlib as _hashlib5480
            from src.api.a2a_dispatch_idempotency import (
                COMMENT_DISPATCH_DUPLICATE_REASON,
                bind_comment_dispatch_fingerprint,
                claim_comment_dispatch_fingerprint,
                compute_comment_dispatch_fingerprint,
                record_comment_dispatch_skip,
            )
            state._note_5480 = _comment_note_text(state.evt.get("payload", {}) or {})
            state._body_sha_5480 = _hashlib5480.sha256(
                str(state._note_5480 or "").encode("utf-8")).hexdigest()
            state._cfp_5480 = compute_comment_dispatch_fingerprint(
                state.repo_key, state.issue_id, state._comment_cid, state.agent_type, state._note_5480)
            state._ckind_5480, state._cinfo_5480 = claim_comment_dispatch_fingerprint(
                state.repo_key, state.issue_id, state.agent_type, state._cfp_5480)
            if state._ckind_5480 == "duplicate":
                from src.domains.runtime.event_store import mark_comment_dispatch_skipped
                state._hit_seq_5480 = int((state._cinfo_5480 or {}).get("seq") or 0)
                state._hit_txt_5480 = str(state._hit_seq_5480) if state._hit_seq_5480 > 0 else "unknown"
                state._reason_5480 = (f"{COMMENT_DISPATCH_DUPLICATE_REASON}（comment="
                                f"{state._comment_cid or 'sha256'} 已派发，命中事件 seq="
                                f"{state._hit_txt_5480}，本事件 seq={state.seq} 不再新建任务段）")
                mark_comment_dispatch_skipped(state.seq, state._reason_5480)
                record_comment_dispatch_skip(
                    state.repo_key, state.issue_id, state.agent_type, state._cfp_5480, state._cinfo_5480 or {},
                    comment_id=state._comment_cid, body_sha256=state._body_sha_5480,
                    event_type=state.event_type)
                log.info(f"Pipeline: comment semantic dedup skip — issue={state.issue_id} "
                         f"comment={state._comment_cid or 'sha256'} hit_seq={state._hit_txt_5480} "
                         f"event_seq={state.seq}")
                state.result["skipped"] = COMMENT_DISPATCH_DUPLICATE_REASON
                state.result["idempotent"] = True
                if state._hit_seq_5480 > 0:
                    state.result["idempotent_hit_seq"] = state._hit_seq_5480
                else:
                    state.result["idempotent_hit_seq_unknown"] = True
                return _PIPELINE_STOP, state
            if state._ckind_5480 == "claimed":
                bind_comment_dispatch_fingerprint(state.repo_key, state._cfp_5480, state.seq,
                                                  status="running")
        except Exception as _g5480:
            log.warning(f"Pipeline: comment semantic dedup check failed (allow): {_g5480}")

    return _stage_dispatch_3(state)

def _stage_dispatch_3(state):
    if state.event_type in _COMMENT_EVENT_TYPES and state._comment_cid and state.seq > 0 and state.agent_type:
        try:
            from src.domains.runtime.event_store import (
                COMMENT_DISPATCH_IDEMPOTENT_REASON,
                append_skipped_event as _append_skip_4088,
                claim_comment_dispatch_guard,
                find_comment_dispatch_guard_hit,
                mark_comment_dispatch_skipped,
            )
            if not claim_comment_dispatch_guard(state.repo_key, state.agent_type, state._comment_cid,
                                                event_seq=state.seq):
                state._hit_4088 = find_comment_dispatch_guard_hit(state.repo_key, state.agent_type, state._comment_cid)
                state._hit_seq_4088 = int(state._hit_4088.get("event_seq") or 0) if state._hit_4088 else 0
                state._hit_unknown_4088 = state._hit_seq_4088 <= 0
                state._hit_txt_4088 = "unknown" if state._hit_unknown_4088 else str(state._hit_seq_4088)
                state._reason_4088 = (f"{COMMENT_DISPATCH_IDEMPOTENT_REASON}（comment_id="
                                f"{state._comment_cid} 已派发，命中事件 seq="
                                f"{state._hit_txt_4088}，本事件 seq={state.seq} 不再新建任务段）")
                mark_comment_dispatch_skipped(state.seq, state._reason_4088)
                _append_skip_4088(
                    state.repo_key, state.event_type, COMMENT_DISPATCH_IDEMPOTENT_REASON,
                    detail=f"comment_id={state._comment_cid} idempotent_hit_seq={state._hit_txt_4088} "
                           f"event_seq={state.seq}",
                    issue_id=state.issue_id or "#0")
                log.info(f"Pipeline: comment dispatch idempotent skip — issue={state.issue_id} "
                         f"comment={state._comment_cid} idempotent_hit_seq={state._hit_txt_4088} "
                         f"event_seq={state.seq}")
                state.result["skipped"] = COMMENT_DISPATCH_IDEMPOTENT_REASON
                state.result["idempotent"] = True
                if state._hit_unknown_4088:
                    state.result["idempotent_hit_seq_unknown"] = True
                else:
                    state.result["idempotent_hit_seq"] = state._hit_seq_4088
                return _PIPELINE_STOP, state
        except Exception as _g4088:
            log.warning(f"Pipeline: comment dispatch guard check failed (allow): {_g4088}")

    if state.event_type in ("pull_request_updated", "note_hook_pr") and state.seq > 0 and state.agent_type:
        try:
            state._nd_pr, _ = _extract_pr_number(state.evt, state.payload, state.event_type)
            state._nd_head = resolve_pr_head_sha(state.evt)
            state._nd_note = ""
            if state.event_type in _COMMENT_EVENT_TYPES:
                from src.kernel.repo_key import parse_repo_key as _nd_parse_repo
                from src.kernel.outbound_ledger import (
                    extract_event_content_id as _nd_extract_cid)
                state._nd_note = _nd_extract_cid(_nd_parse_repo(state.repo_key)[0], state.payload)
            else:
                state._nd_note = str(state.payload.get("note_id")
                               or state.payload.get("comment_id") or "").strip()
            from src.domains.runtime.pr_note_dispatch_dedupe import (
                claim_pr_note_dispatch, purge_stale_pr_note_dispatch)
            state._nd_kind, state._nd_info = claim_pr_note_dispatch(
                state.repo_key, state._nd_pr, state._nd_head, state._nd_note, state.agent_type, state.seq,
                window_seconds=_pr_review_dedupe_window_seconds())
            if state._nd_kind == "duplicate":
                from src.domains.runtime.event_store import (
                    append_skipped_event as _nd_append_skip,
                    mark_comment_dispatch_skipped)
                state._nd_hit = int((state._nd_info or {}).get("seq") or 0)
                state._nd_reason = (f"duplicate_pr_note_dispatch（pr=#{state._nd_pr} "
                              f"head={state._nd_head[:12]} note={state._nd_note or '-'} 已派发，"
                              f"命中事件 seq={state._nd_hit or 'unknown'}）")
                mark_comment_dispatch_skipped(state.seq, state._nd_reason)
                _nd_append_skip(
                    state.repo_key, state.event_type, "duplicate_pr_note_dispatch",
                    detail=(f"pr={state._nd_pr} head={state._nd_head} note={state._nd_note or '-'} "
                            f"agent={state.agent_type} idempotent_hit_seq={state._nd_hit or 'unknown'}"),
                    issue_id=state.issue_id or "#0")
                state.result["skipped"] = "duplicate_pr_note_dispatch"
                state.result["idempotent"] = True
                if state._nd_hit > 0:
                    state.result["idempotent_hit_seq"] = state._nd_hit
                log.info(f"Pipeline: PR note dispatch dedupe skip — repo={state.repo_key} "
                         f"pr=#{state._nd_pr} head={state._nd_head or '-'} note={state._nd_note or '-'} "
                         f"agent={state.agent_type} hit_seq={state._nd_hit or '?'}")
                return _PIPELINE_STOP, state
            purge_stale_pr_note_dispatch(_pr_review_dedupe_window_seconds())
        except Exception as _nd_e:
            log.warning(f"Pipeline: PR note dispatch dedupe check failed (allow): {_nd_e}")

    if state.event_type == "a2a_event" and state.seq > 0 and state.agent_type:
        try:
            from src.domains.runtime.a2a_event_dispatch_dedupe import (
                DISPATCH_KEY_PAYLOAD_FIELD,
                DUPLICATE_A2A_EVENT_DISPATCH_REASON,
                a2a_dispatch_identity,
                bind_a2a_event_dispatch,
                claim_a2a_event_dispatch,
                compute_dispatch_key_for_payload,
                purge_stale_a2a_event_dispatch,
            )
            from src.api.a2a_dispatch_idempotency import (
                detect_comment_only_rectification,
            )
            _ad_payload = state.payload if isinstance(state.payload, dict) else {}
            _ad_idem = str(_ad_payload.get("idempotency_key") or "").strip()
            _ad_exempt = (
                "-fr-" in _ad_idem
                or bool(_ad_payload.get("force") or _ad_payload.get("_reissue"))
                or bool(_ad_payload.get("compensated_by"))
                or bool(detect_comment_only_rectification(_ad_payload))
            )
            if not _ad_exempt:
                _ad_ident = a2a_dispatch_identity(_ad_payload)
                _ad_key = compute_dispatch_key_for_payload(
                    state.repo_key, _ad_payload, state.agent_type, event_seq=state.seq)
                if _ad_key:
                    if not str(_ad_payload.get(DISPATCH_KEY_PAYLOAD_FIELD) or "").strip():
                        from src.domains.runtime.event_store import merge_event_payload
                        merge_event_payload(state.seq, {DISPATCH_KEY_PAYLOAD_FIELD: _ad_key})
                    _ad_kind, _ad_info = claim_a2a_event_dispatch(
                        state.repo_key, _ad_key,
                        pr_number=_ad_ident["pr_number"],
                        head_sha=_ad_ident["head_sha"],
                        agent=state.agent_type, event_seq=state.seq)
                    if _ad_kind == "duplicate":
                        from src.domains.runtime.event_store import (
                            append_skipped_event as _ad_append_skip,
                            mark_comment_dispatch_skipped as _ad_mark_skipped,
                        )
                        _ad_hit = int((_ad_info or {}).get("state.seq") or 0)
                        _ad_hit_txt = str(_ad_hit) if _ad_hit > 0 else "unknown"
                        _ad_reason = (
                            f"{DUPLICATE_A2A_EVENT_DISPATCH_REASON}"
                            f"（pr=#{_ad_ident['pr_number']} "
                            f"head={(_ad_ident['head_sha'] or '-')[:12]} 已派发，"
                            f"命中事件 seq={_ad_hit_txt}，本事件 seq={state.seq} "
                            f"不再新建任务）")
                        _ad_mark_skipped(state.seq, _ad_reason)
                        _ad_append_skip(
                            state.repo_key, "a2a_event",
                            DUPLICATE_A2A_EVENT_DISPATCH_REASON,
                            detail=(f"dispatch_key={_ad_key} "
                                    f"pr={_ad_ident['pr_number']} "
                                    f"head={_ad_ident['head_sha'] or '-'} "
                                    f"agent={state.agent_type} "
                                    f"idempotent_hit_seq={_ad_hit_txt}"),
                            issue_id=state.issue_id or "#0")
                        state.result["skipped"] = DUPLICATE_A2A_EVENT_DISPATCH_REASON
                        state.result["idempotent"] = True
                        if _ad_hit > 0:
                            state.result["idempotent_hit_seq"] = _ad_hit
                        log.info(f"Pipeline: a2a event dispatch idempotent skip — "
                                 f"repo={state.repo_key} pr=#{_ad_ident['pr_number']} "
                                 f"head={_ad_ident['head_sha'] or '-'} agent={state.agent_type} "
                                 f"event_seq={state.seq} hit_seq={_ad_hit_txt}")
                        return state.result
                    if _ad_kind == "claimed":
                        bind_a2a_event_dispatch(state.repo_key, _ad_key, state.seq,
                                                status="dispatched")
                purge_stale_a2a_event_dispatch()
        except Exception as _ad_e:
            log.warning(f"Pipeline: a2a event dispatch dedupe check failed (allow): {_ad_e}")

    from src.domains.runtime.engine.engine_select import (
        pick_engine, engine_name, get_scene_pool_engine_ids, POOL_SOURCE_SCENE_MISSING,
        scene_binding_is_bound, scene_dispatch_failure_reason)
    from src.domains.runtime.engine.service import get_execution_mode, EXEC_MODE_DIRECT
    state._gate_mode, state._gate_payload, state._gate_fail = _scene_pool_gate(
        state._issue_scene, state.agent_type, repo_key=state.repo_key, user_id=state._issue_scene_uid)
    state._pool_source = ""
    if state._gate_mode == "selector":
        state._pool_engine_ids = state._gate_payload["pool_engine_ids"]
        state._pool_selector = state._gate_payload["pool_selector"]
        state._pool_source = state._gate_payload.get("pool_engine_source", "")
    elif state._gate_fail:
        log.warning(f"Pipeline: scene={state._issue_scene} agent={state.agent_type} selector zero-hit, "
                    f"skip enqueue (Issue #1208): {state._gate_fail}")
        _create_failed_task(state.repo_key, state.seq, state.agent_type, state.backend or "", state.skill_name,
                            state.skill_path, state.skill_id, state.evt, state.issue_id, state.runtime_id or 0,
                            pool_engine_source=state._pool_source, scene_id=state._issue_scene or "",
                            pool_engine_ids=state._pool_engine_ids or "")
        _fail_event(state.seq, state._gate_fail)
        return _PIPELINE_STOP, state
    else:
        state._pool_engine_ids = state._gate_payload["pool_engine_ids"]
        state._pool_selector = ""
        state._pool_source = state._gate_payload.get("pool_engine_source", "")
    state._pool_explicit = (state._gate_payload or {}).get("pool_explicit", 0) if state._gate_mode in ("selector", "pool") else 0
    state._scene_missing = state._pool_source == POOL_SOURCE_SCENE_MISSING
    if state._scene_missing:
        _land_scene_missing_payload(state.seq, state.repo_key, state._issue_scene, state.agent_type)
    _pick_capacity_out: dict = {}
    try:
        state.engine_id = pick_engine(state.repo_key, state.agent_type, fallback_runtime_id=state.runtime_id or 0,
                                scene_id=state._issue_scene, user_id=state._issue_scene_uid,
                                decision_out=_pick_capacity_out)
        log.info(f"Pipeline: pick_engine returned engine_id={state.engine_id} for repo={state.repo_key} agent={state.agent_type} seq={state.seq}")
    except Exception as _pe:
        log.warning(f"Pipeline: pick_engine exception: {_pe}")
        state.engine_id = None
    state.engine_id, state._pool_engine_ids = _resolve_transient_dispatch_retry_5098(
        state.engine_id, state._pool_engine_ids, state._issue_scene or "", state.agent_type, state.repo_key,
        state._issue_scene_uid, state._scene_missing)
    if state.engine_id is None:
        if _pick_capacity_out.get("capacity_blocked"):
            return _defer_capacity_busy(state, reason="device_capacity_busy")
        log.info(f"Pipeline: no available engine for repo={state.repo_key} agent={state.agent_type}, seq={state.seq}, skip")
        _create_failed_task(state.repo_key, state.seq, state.agent_type, state.backend or "", state.skill_name,
                            state.skill_path, state.skill_id, state.evt, state.issue_id, state.runtime_id or 0,
                            pool_engine_source=state._pool_source, scene_id=state._issue_scene or "",
                            pool_engine_ids=state._pool_engine_ids or "")
        if state._scene_missing:
            _fail_event(state.seq, _scene_missing_failure_reason(state._issue_scene, state.agent_type, state.repo_key))
        elif state._issue_scene and scene_binding_is_bound(
                state._issue_scene, state.agent_type, repo_key=state.repo_key, user_id=state._issue_scene_uid):
            _fail_event(state.seq, scene_dispatch_failure_reason(
                state._issue_scene, state.agent_type, repo_key=state.repo_key, user_id=state._issue_scene_uid))
        else:
            _fail_event(state.seq, _engine_unavailable_reason_5294())
        return _PIPELINE_STOP, state
    if state._pool_engine_ids is None:
        log.warning(f"Pipeline: scene={state._issue_scene} agent={state.agent_type} engines all offline, skip (Issue #259)")
        _create_failed_task(state.repo_key, state.seq, state.agent_type, state.backend or "", state.skill_name,
                            state.skill_path, state.skill_id, state.evt, state.issue_id, state.runtime_id or 0,
                            pool_engine_source=state._pool_source, scene_id=state._issue_scene or "",
                            pool_engine_ids=state._pool_engine_ids or "")
        try:
            state._reason_offline = scene_dispatch_failure_reason(
                state._issue_scene, state.agent_type, repo_key=state.repo_key, user_id=state._issue_scene_uid)
        except Exception as _e5938:
            log.warning(f"Pipeline: scene stage reason resolve failed: {_e5938}")
            state._reason_offline = ""
        if not state._reason_offline:
            state._reason_offline = (f"场景绑定的引擎全部离线（scene={state._issue_scene}, "
                               f"agent={state.agent_type}），请检查引擎在线状态")
        if _no_remote_online_engine_5294():
            state._reason_offline += ("；本机引擎识别已关闭（disable_recognize_local_engine），"
                                "本机直连引擎不参与派发，请配置 worker 引擎后重派")
        try:
            from src.domains.runtime.engine.dispatch_decision import (
                scene_dispatch_failure_detail, format_dispatch_failure_reason)
            state._d5208 = scene_dispatch_failure_detail(
                state._issue_scene or "", state.agent_type, repo_key=state.repo_key or "")
            state._fdd5208 = format_dispatch_failure_reason(state._d5208, "")
            if state._fdd5208 and state._fdd5208 not in state._reason_offline:
                state._reason_offline = f"{state._reason_offline}；{state._fdd5208}"
        except Exception as _e5208:
            log.warning(f"Pipeline: dispatch detail build failed (Issue #5208): {_e5208}")
        if state._scene_missing:
            state._reason_offline = _scene_missing_failure_reason(state._issue_scene, state.agent_type, state.repo_key)
        if state.event_type == "pull_request_merged" and to_role(state.agent_type) == RELEASE_EVIDENCE:
            state._retry_scheduled = False
            try:
                from src.domains.runtime.pr_merged_sre_retry import schedule_pr_merged_sre_retry
                state._retry_scheduled = schedule_pr_merged_sre_retry(
                        state.repo_key, state.seq, state.agent_type, state.backend or "", state.skill_name or "",
                        state.skill_id or 0, state.skill_path or "", state.evt, issue_id=state.issue_id or "",
                        runtime_id=state.runtime_id or 0, scene_id=state._issue_scene or "",
                        scene_uid=state._issue_scene_uid or 0)
                if state._retry_scheduled:
                    state._reason_offline += "；已安排自动重试（引擎恢复后自动重派，Issue #496）"
            except Exception as _e496:
                log.warning(f"Pipeline: schedule #496 sre merge retry failed: {_e496}")
            if not state._retry_scheduled:
                try:
                    from src.domains.runtime.pr_merged_sre_retry import _notify_issue_broken_chain
                    _notify_issue_broken_chain(state.repo_key, state.issue_id or "", state._reason_offline)
                except Exception as _ne544:
                    log.warning(f"Pipeline: #544 broken-chain notify failed: {_ne544}")
        _fail_event(state.seq, state._reason_offline)
        return _PIPELINE_STOP, state
    if state.engine_id == 0 and is_plugin_mode() and get_execution_mode() != EXEC_MODE_DIRECT:
        state._be = state.backend or "opencode"
        state._rec_no_claimant_5294 = False
        if state._is_scene_recommend:
            try:
                import json as _json
                state._local_off_5294 = _local_engine_hidden_5294()
                state._excl_local_5294 = _auto_pick_excl_local_sql_5294(state._local_off_5294)
                with db_lock:
                    state.c = _rt_db.cursor()
                    state.c.execute("SELECT id FROM agent_runtimes "
                              "WHERE (name='opencode' OR name LIKE 'opencode:%') "
                              f"AND status='online'{state._excl_local_5294}")
                    state._oc_ids = [r[0] for r in state.c.fetchall()]
                if state._oc_ids:
                    state._pool_engine_ids = _json.dumps(state._oc_ids)
                    log.info(f"Pipeline (plugin broadcast): 智能推荐限定 opencode engines={state._oc_ids}")
                elif state._local_off_5294 and _no_remote_online_engine_5294():
                    state._rec_no_claimant_5294 = True
                    log.warning("Pipeline (plugin broadcast): 智能推荐无远端可认领引擎 "
                                "(disable_recognize_local_engine=on), seq=%s", state.seq)
                else:
                    log.info("Pipeline (plugin broadcast): 智能推荐无 online opencode，不限定（兜底放行）")
            except Exception as _oe:
                log.warning(f"Pipeline: 智能推荐 opencode 过滤失败: {_oe}")
        if state._rec_no_claimant_5294:
            _create_failed_task(state.repo_key, state.seq, state.agent_type, state.backend or "", state.skill_name,
                                state.skill_path, state.skill_id, state.evt, state.issue_id, state.runtime_id or 0,
                                pool_engine_source=state._pool_source,
                                pool_engine_ids=state._pool_engine_ids or "")
            _fail_event(state.seq, "无可用引擎（engine_unavailable）：智能推荐任务无远端引擎可认领"
                             "（本机引擎识别已关闭 disable_recognize_local_engine，"
                             "本机直连引擎不参与派发），请配置 worker 引擎后重派")
            return _PIPELINE_STOP, state
        log.info(f"Pipeline (plugin broadcast): engine_id=0 pool_tag={state.agent_type} pool_engine_ids={state._pool_engine_ids} seq={state.seq}")
        if state._be and state.seq > 0 and (state.skill_name or state._is_scene_recommend):
            state._pes = state._pool_source or ("auto" if state._is_scene_recommend else "scene")
            _rec_6913 = _reconcile_scene_plugin_declarations(
                state.seq, state._issue_scene, state.agent_type, state.repo_key, state.engine_id, state._pool_engine_ids,
                user_id=state._issue_scene_uid)
            if _rec_6913.get("declared_not_loaded"):
                state.result["plugin_declared_not_loaded"] = _rec_6913["declared_not_loaded"]
            _enqueue_pipeline_task(state.repo_key, state.seq, state.agent_type, state._be, state.skill_name, state.evt,
                                   state.skill_id, state.skill_path, state.engine_id, state.issue_id,
                                   pool_engine_ids=state._pool_engine_ids, user_id=state._issue_scene_uid,
                                   is_scene_recommend=state._is_scene_recommend,
                                   pool_engine_source=state._pes,
                                   pool_selector=state._pool_selector,
                                   pool_explicit=state._pool_explicit)
        return _PIPELINE_STOP, state
    state._be = engine_name(state.engine_id) or state.backend
    if not state._be and state._is_scene_recommend:
        state._be = "opencode"
    if not state._be or state.seq <= 0:
        return _PIPELINE_STOP, state
    if not state.skill_name and not state._is_scene_recommend:
        return _PIPELINE_STOP, state
    return _stage_dispatch_4(state)
def _stage_dispatch_4(state):
    if not state.engine_id:
        state._local_off_5294 = _local_engine_hidden_5294()
        state._excl_local_5294 = _auto_pick_excl_local_sql_5294(state._local_off_5294)
        state._no_engine_msg_5294 = _engine_unavailable_reason_5294(state._local_off_5294)
        state._pool_ids_253 = []
        if state._pool_engine_ids:
            try:
                import json as _json253
                state._pool_ids_253 = [int(x) for x in _json253.loads(state._pool_engine_ids) if x]
            except Exception:
                state._pool_ids_253 = []
        if state._pool_ids_253:
            state._bind_names_253 = []
            try:
                from src.domains.runtime.engine.engine_select import engine_name as _en253
                state._bind_names_253 = [_en253(int(x)) or str(x) for x in state._pool_ids_253]
            except Exception:
                state._bind_names_253 = [str(x) for x in state._pool_ids_253]
            state._picked_253 = 0
            _cap_busy_253 = False
            try:
                from src.kernel.session_manager import db as _db, db_lock as _dbl
                with _dbl:
                    state._c = _rt_db.cursor()
                    state._ph253 = ",".join("?" * len(state._pool_ids_253))
                    _excl253 = _auto_pick_excl_local_sql_5294(
                        state._local_off_5294, column_prefix="ar.")
                    _rows_253 = _capacity_runtime_rows(
                        state._c,
                        f"ar.status='online' AND ar.healthy=1 AND ar.id IN ({state._ph253}){_excl253}",
                        tuple(state._pool_ids_253))
                    _ok_253 = _filter_capacity_rows(_rows_253)
                    _cap_busy_253 = bool(_rows_253) and not _ok_253
                    state._row = _ok_253[0] if _ok_253 else None
                if state._row:
                    state._picked_253 = state._row.runtime_id
                    state.engine_id = state._row.runtime_id
                    state._be = state._row.name or state._be
                    log.info(f"Pipeline: direct auto-select within scene binding {list(set(state._bind_names_253))} "
                             f"-> id={state.engine_id} name={state._be}, seq={state.seq} (grape#253)")
            except Exception as _e:
                log.warning(f"Pipeline: binding-constrained engine query failed: {_e}, seq={state.seq}")
            if _cap_busy_253:
                return _defer_capacity_busy(state)
            if not state._picked_253:
                log.info(f"Pipeline: scene binding {list(set(state._bind_names_253))} all offline for direct "
                         f"auto-select, seq={state.seq}, skip (grape#253)")
                _create_failed_task(state.repo_key, state.seq, state.agent_type, state.backend or "", state.skill_name,
                                    state.skill_path, state.skill_id, state.evt, state.issue_id, state.runtime_id or 0,
                                    pool_engine_source=state._pool_source,
                                    scene_id=state._issue_scene or "",
                                    pool_engine_ids=state._pool_engine_ids or "")
                _fail_event(state.seq, f"场景绑定的引擎（{', '.join(sorted(set(state._bind_names_253)))}）"
                                 f"全部不可用，direct 模式无法选机（grape#253）"
                                 + ("；本机引擎识别已关闭（disable_recognize_local_engine），"
                                    "本机直连引擎不参与派发" if state._local_off_5294 else ""))
                return _PIPELINE_STOP, state
        else:
            log.info(f"Pipeline: engine_id=0, auto-selecting local engine for seq={state.seq}")
            from src.domains.mgmt.public import get_meta_value as _gmv
            try:
                from src.kernel.session_manager import db as _db, db_lock as _dbl
                from src.kernel.provider import get_mgmt_service as _get_mgmt_service_5294
                log.info(f"Pipeline: acquiring db_lock for engine query, seq={state.seq}")
                _cap_busy_org = False
                _mgmt_contract_5294 = _get_mgmt_service_5294()
                _mr_org_5294 = str(_mgmt_contract_5294.repo_org_id(state.repo_key) or "")
                _mr_org_id_5294 = int(_mr_org_5294) if _mr_org_5294 and _mr_org_5294.isdigit() else 0
                _is_personal_5294 = (bool(_mgmt_contract_5294.is_org_personal(_mr_org_id_5294))
                                     if _mr_org_id_5294 else True)
                with _dbl:
                    state._c = _rt_db.cursor()
                    state._mr_org = _mr_org_5294
                    state._mr = (state._mr_org,) if state._mr_org else None
                    state._mr_org_id = _mr_org_id_5294
                    state._is_personal = _is_personal_5294
                    _excl_org = _auto_pick_excl_local_sql_5294(
                        state._local_off_5294, column_prefix="ar.")
                    _rows_org = _capacity_runtime_rows(
                        state._c,
                        f"ar.status='online' AND ar.healthy=1{_excl_org}", ())
                    _rows_org_ok = _filter_capacity_rows(_rows_org)
                    state._row = _select_online_engine_for_org(
                        _rows_org_ok, state._mr_org_id, state._is_personal,
                        org_of=_capacity_row_org_id)
                    _scope_org_row = _select_online_engine_for_org(
                        _rows_org, state._mr_org_id, state._is_personal,
                        org_of=_capacity_row_org_id)
                    _cap_busy_org = _scope_org_row is not None and state._row is None
                log.info(f"Pipeline: engine query done, row={state._row}, seq={state.seq}")
                if _cap_busy_org:
                    return _defer_capacity_busy(state)
                if state._row:
                    state.engine_id = state._row.runtime_id
                    state._be = state._row.name or state._be
                    log.info(f"Pipeline: auto-selected local engine id={state.engine_id} name={state._be}, seq={state.seq}")
                else:
                    log.info(f"Pipeline: engine_id=0 no online engine, seq={state.seq}, skip")
                    _create_failed_task(state.repo_key, state.seq, state.agent_type, state.backend or "", state.skill_name,
                                        state.skill_path, state.skill_id, state.evt, state.issue_id, state.runtime_id or 0,
                                        pool_engine_source=state._pool_source,
                                        scene_id=state._issue_scene or "",
                                        pool_engine_ids=state._pool_engine_ids or "")
                    _fail_event(state.seq, state._no_engine_msg_5294)
                    return _PIPELINE_STOP, state
            except Exception as _e:
                log.warning(f"Pipeline: auto-select engine failed: {_e}")
                _create_failed_task(state.repo_key, state.seq, state.agent_type, state.backend or "", state.skill_name,
                                    state.skill_path, state.skill_id, state.evt, state.issue_id, state.runtime_id or 0,
                                    pool_engine_source=state._pool_source,
                                    scene_id=state._issue_scene or "",
                                    pool_engine_ids=state._pool_engine_ids or "")
                _fail_event(state.seq, state._no_engine_msg_5294)
                return _PIPELINE_STOP, state
    if state.engine_id and not _engine_capacity_ok(int(state.engine_id)):
        return _defer_capacity_busy(state)
    try:
        if state._be and state.seq > 0 and (state.skill_name or state._is_scene_recommend):
            _rec_6913 = _reconcile_scene_plugin_declarations(
                state.seq, state._issue_scene, state.agent_type, state.repo_key, state.engine_id, state._pool_engine_ids,
                user_id=state._issue_scene_uid)
            if _rec_6913.get("declared_not_loaded"):
                state.result["plugin_declared_not_loaded"] = _rec_6913["declared_not_loaded"]
            _enqueue_pipeline_task(state.repo_key, state.seq, state.agent_type, state._be, state.skill_name, state.evt,
                                   state.skill_id, state.skill_path, state.engine_id, state.issue_id,
                                   pool_engine_ids=state._pool_engine_ids, user_id=state._issue_scene_uid,
                                   is_scene_recommend=state._is_scene_recommend,
                                   pool_engine_source=state._pool_source,
                                   pool_explicit=state._pool_explicit)
            log.info(f"Pipeline: enqueued agent execution, seq={state.seq}, repo={state.repo_key}, agent={state.agent_type}, engine={state.engine_id}")
    except Exception as _de:
        log.warning(f"Pipeline: dispatch exception for seq={state.seq}: {_de}")
        _fail_event(state.seq, f"pipeline dispatch exception: {_de}")

    return _PIPELINE_STOP, state


PIPELINE_STAGE_FUNCS = (_stage_normalize, _stage_admit, _stage_admit_2,
                        _stage_admit_3, _stage_route, _stage_guard,
                        _stage_dispatch, _stage_dispatch_2, _stage_dispatch_3,
                        _stage_dispatch_4)

def _is_github_repo(repo_key: str) -> bool:
    return bool(repo_key) and repo_key.startswith("github:")


def _get_repo_api_token(repo_key: str) -> str:
    if _is_github_repo(repo_key):
        try:
            from src.domains.mgmt.public import get_github_token
            return get_github_token(repo_key=repo_key) or ""
        except Exception:
            return ""
    try:
        from src.domains.mgmt.public import get_repo_token_with_refresh
        return get_repo_token_with_refresh(repo_key) or ""
    except Exception:
        return ""


def _github_fetch_issue(owner: str, repo: str, issue_num: str, token: str) -> dict:
    from src.domains.mgmt.public import _github_req
    return _github_req("GET", f"https://api.github.com/repos/{owner}/{repo}/issues/{issue_num}", token=token)


def _github_list_issue_comments(owner: str, repo: str, issue_num: str, token: str) -> list:
    from src.domains.mgmt.public import _github_req
    result = _github_req("GET", f"https://api.github.com/repos/{owner}/{repo}/issues/{issue_num}/comments?per_page=100", token=token)
    return result if isinstance(result, list) else []


def _github_post_issue_comment(owner: str, repo: str, issue_num: str, body: str, token: str) -> dict:
    from src.domains.mgmt.public import _github_req
    return _github_req("POST", f"https://api.github.com/repos/{owner}/{repo}/issues/{issue_num}/comments", token=token, body={"body": body})


def _ledger_record_comment(provider: str, repo_key: str, repository: str, issue_num, body: str, resp,
                           content_type: str = "issue_comment", origin_task: str = "") -> None:
    try:
        from src.kernel.outbound_ledger import record_outbound, extract_content_id, content_hash_md5
        _rk = repo_key or ""
        if not _rk and repository:
            from src.kernel.repo_key import to_repo_key
            _rk = to_repo_key(repository, provider)
        _cid = extract_content_id(resp, content_type) if isinstance(resp, dict) else ""
        if not _cid:
            from src.kernel.config import log as _log
            _log.warning(f"outbound_ledger: comment response carries no content ID "
                         f"(provider={provider}, repo={repo_key}, issue={issue_num}) — silent-miss risk, "
                         f"check provider response field mapping")
        record_outbound(provider, _rk, content_type, _cid, issue_number=str(issue_num or ""),
                        origin_channel="webhook", origin_task=origin_task,
                        content_hash=content_hash_md5(body))
    except Exception as e:
        log.warning(f"outbound_ledger record comment failed (non-blocking): {e}")


def _fetch_issue_assignee(repo_key: str, issue_id: str) -> str:
    num = _issue_num_from(issue_id)
    if not num:
        return ""
    _state, _d = _vcs_get_issue(repo_key, num)
    if _state == "unknown":
        log.warning(f"_fetch_issue_assignee: no resolvable token or VCS API error for "
                    f"{repo_key}#{num}, assignee resolution degraded")
        return ""
    if not isinstance(_d, dict):
        return ""
    asg = _d.get("assignee") or {}
    login = asg.get("login", "") if isinstance(asg, dict) else ""
    return login or ""


def _issue_num_from(issue_id: str) -> str:
    s = (issue_id or "").strip().lstrip("#")
    return s if s and s != "0" else ""


def _env_number(name: str, default, lo, hi, cast=float):
    try:
        raw = os.environ.get(name)
        if raw is None or str(raw).strip() == "":
            return default
        v = cast(str(raw).strip())
        return max(lo, min(hi, v))
    except Exception:
        return default


def _title_fetch_concurrency() -> int:
    return _env_number("GRAPE_PIPELINE_TITLE_FETCH_CONCURRENCY", 8, 1, 16, int)


def _title_fetch_deadline() -> float:
    return _env_number("GRAPE_PIPELINE_TITLE_FETCH_DEADLINE", 4.0, 0.5, 30.0)


def _title_fetch_timeout() -> float:
    return _env_number("GRAPE_PIPELINE_TITLE_FETCH_TIMEOUT", 3.5, 0.5, 30.0)


def _resolve_issue_read_token(repo_key: str) -> str:
    if _is_github_repo(repo_key):
        from src.domains.mgmt.public import get_github_token
        return get_github_token(repo_key=repo_key) or ""
    from src.domains.mgmt.public import get_repo_token_with_refresh
    return get_repo_token_with_refresh(repo_key) or ""


def _build_issue_read_client(repo_key: str, token: str):
    from src.domains.runtime.vcs.api_client import VcsApiClient
    from src.kernel.repo_key import to_repo_key, split_owner_repo, parse_repo_key
    _rk = to_repo_key(repo_key)
    owner, rname = split_owner_repo(_rk)
    _prov, _o, _r = parse_repo_key(_rk)
    return VcsApiClient(_prov, token, owner, rname)


def _fetch_issue_title_via_api(repo_key: str, issue_id: str) -> str:
    num = _issue_num_from(issue_id)
    if not num:
        return ""
    _state, _d = _vcs_get_issue(repo_key, num)
    if _state != "exists" or not isinstance(_d, dict):
        return ""
    return _d.get("title", "") or ""


def fetch_issue_titles_batch(repo_key: str, issue_ids, max_workers: int = None,
                             deadline_seconds: float = None,
                             timeout: float = None, stats: dict = None) -> dict:
    from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
    _deadline = max(0.1, float(deadline_seconds or _title_fetch_deadline()))
    _expire_at = time.monotonic() + _deadline
    _started_ids: set = set()
    _submitted = 0
    if stats is not None:
        stats["attempted"] = 0
        stats["attempted_ids"] = _started_ids
        stats["submitted"] = 0
    _num_by_id: dict = {}
    for _iid in (issue_ids or []):
        _iid = str(_iid)
        _num = _issue_num_from(_iid)
        if _num and _num.isdigit():
            _num_by_id[_iid] = _num
    if not _num_by_id:
        return {}
    token = _resolve_issue_read_token(repo_key)
    if not token:
        log.warning(f"[pipeline] title backfill skipped: no VCS token for {repo_key} "
                    f"(candidates={len(_num_by_id)})")
        return {}
    _remain = _expire_at - time.monotonic()
    if _remain <= 0:
        log.warning(f"[pipeline] title backfill skipped: deadline exhausted during "
                    f"token resolution for {repo_key} "
                    f"(candidates={len(_num_by_id)})")
        return {}
    try:
        client = _build_issue_read_client(repo_key, token)
    except Exception as e:
        log.warning(f"[pipeline] title backfill skipped: client init failed for "
                    f"{repo_key}: {e}")
        return {}
    _remain = _expire_at - time.monotonic()
    if _remain <= 0:
        log.warning(f"[pipeline] title backfill skipped: deadline exhausted during "
                    f"client init for {repo_key} "
                    f"(candidates={len(_num_by_id)})")
        return {}
    _conc = max(1, int(max_workers or _title_fetch_concurrency()))
    _timeout = max(0.1, min(float(timeout or _title_fetch_timeout()), _remain))
    _out: dict = {}
    try:
        _ex = ThreadPoolExecutor(max_workers=min(_conc, len(_num_by_id)),
                                 thread_name_prefix="pipeline-title")
        try:
            def _run_one(_iid, _num):
                _started_ids.add(_iid)
                return _vcs_get_issue(repo_key, _num, client, _timeout)

            _futs = {}
            try:
                for iid, num in _num_by_id.items():
                    _futs[_ex.submit(_run_one, iid, num)] = iid
                    _submitted += 1
            except Exception as e:
                log.warning(f"[pipeline] title backfill submit failed for {repo_key} "
                            f"(submitted={_submitted}/{len(_num_by_id)}): {e}")
            _pending = set(_futs)
            while _pending:
                _remain = _expire_at - time.monotonic()
                if _remain <= 0:
                    break
                _done, _pending = wait(_pending, timeout=_remain,
                                       return_when=FIRST_COMPLETED)
                if not _done:
                    break
                for _f in _done:
                    _iid = _futs[_f]
                    try:
                        _state, _d = _f.result()
                    except Exception:
                        continue
                    if _state != "exists" or not isinstance(_d, dict):
                        continue
                    _title = _d.get("title", "") or ""
                    if _title:
                        _out[_iid] = _title
        finally:
            _ex.shutdown(wait=False, cancel_futures=True)
    except Exception as e:
        log.warning(f"[pipeline] title backfill batch failed for {repo_key}: {e}")
    finally:
        if stats is not None:
            stats["attempted"] = len(_started_ids)
            stats["submitted"] = _submitted
    return _out


def fetch_issue_via_vcs(repo_key: str, issue_number) -> tuple:
    return _vcs_get_issue(repo_key, _issue_num_from(str(issue_number or "")))


def _parse_parent_issue_from_payload(payload: dict) -> str:
    import re
    body = ""
    obj = payload.get("object_attributes") or payload.get("issue") or {}
    if isinstance(obj, dict):
        body = obj.get("description") or obj.get("body") or ""
    if not body and isinstance(payload, dict):
        body = payload.get("description") or payload.get("body") or ""
    if not body:
        return ""
    m = re.search(r'父任务.{0,30}?#?(\d+)', body, re.I | re.S)
    if m:
        return f"#{m.group(1)}"
    m2 = re.search(r'parent.?issue.{0,30}?#?(\d+)', body, re.I | re.S)
    if m2:
        return f"#{m2.group(1)}"
    return ""


def get_agent_workdir(repo_key: str, agent_type: str, issue_id: str = "",
                      pr_number: str = "") -> str:
    from src.kernel.repo_key import workspace_repo_dir
    _base = workspace_repo_dir(repo_key)
    num = _issue_num_from(issue_id)
    pr = _numeric_value(pr_number)
    if num:
        if pr:
            return os.path.join(_base, "issues", num, f"pr-{pr}", agent_type)
        return os.path.join(_base, "issues", num, agent_type)
    if pr:
        return os.path.join(_base, "prs", pr, agent_type)
    return os.path.join(_base, f"{agent_type}-agent")


def _rollback_auto_advance_stage(seq: int) -> None:
    if not seq:
        return
    try:
        _seq = int(seq)
    except (TypeError, ValueError):
        return
    _issue_hint = ""
    _guard_hint = ""
    try:
        from src.domains.runtime import public as _rt_public
        evt = _rt_public.event_routing_payload(_seq)
        if not evt:
            return
        repo_key, issue_id = evt.get("repo_key") or "", evt.get("issue_id") or ""
        _issue_hint = str(issue_id)
        payload = evt.get("payload")
        if not isinstance(payload, dict):
            return
        guard = payload.get("stage_guard")
        if not isinstance(guard, dict):
            return
        from_stage = str(guard.get("from") or "").strip()
        to_stage = str(guard.get("to") or "").strip()
        _guard_hint = f"{from_stage}->{to_stage}" if (from_stage or to_stage) else ""
        if (not from_stage or not to_stage or from_stage == to_stage
                or not repo_key or not issue_id):
            return
        from src.api.session_store import get_issue_stage, set_issue_stage
        cur = (get_issue_stage(repo_key, issue_id) or {}).get("stage") or ""
        if cur != to_stage:
            return
        set_issue_stage(repo_key, issue_id, from_stage, from_stage)
        log.info(f"Pipeline: auto-advance rollback seq={seq} "
                 f"stage {to_stage}->{from_stage} issue={issue_id}")
    except Exception as e:
        from src.kernel import db_registry
        log.error(
            f"Pipeline: auto-advance stage rollback failed seq={seq} "
            f"issue={_issue_hint or '-'} stage_guard={_guard_hint or '-'} "
            f"{db_registry.conn_facts('runtime')}: {e}"
        )


def _fail_event(seq: int, reason: str, exit_code: int = 1, diag: dict = None):
    if not seq:
        return
    try:
        from datetime import datetime, timezone
        from src.domains.runtime.event_store import update_event_complete
        from src.domains.runtime.agents.failure_info import build_failure_info
        if not str(reason or "").strip():
            reason = "任务异常中断，未捕获到原始报错"
        diag = dict(diag or {})
        _has_diag = bool(diag)
        _phase = str(diag.get("phase") or "dispatch")
        _code = str(diag.get("code") or "").strip()
        if _has_diag:
            diag["phase"] = _phase
            if _code:
                diag["code"] = _code
            diag.setdefault("target_node", str(diag.get("target_stage") or ""))
            if not diag.get("suggested_action"):
                diag["suggested_action"] = (
                    "确认目标节点/引擎可用后使用同一 payload 重试；"
                    "持续失败请按 suggested_command 人工重派")
        _result = reason
        if _code:
            _result = f"[{_code}] {reason}"
        _manual_redispatch = bool((diag or {}).get("manual_redispatch_required"))
        _comp_attempted = bool((diag or {}).get("compensation_attempted"))
        _comp_exhausted = bool((diag or {}).get("compensation_exhausted"))
        _suggested_command = str((diag or {}).get("suggested_command") or "")
        if _manual_redispatch and not _suggested_command:
            try:
                from src.domains.runtime.engine.a2a_dispatch_compensate import (
                    manual_redispatch_hint)
                _suggested_command = manual_redispatch_hint(seq)
                diag["suggested_command"] = _suggested_command
            except Exception:
                _suggested_command = ""
        if _manual_redispatch:
            if _comp_exhausted:
                _suffix = "；需人工重派（自动补偿已用尽）"
            elif _comp_attempted:
                _suffix = "；需人工重派（自动补偿未成功）"
            else:
                _suffix = "；需人工重派（未尝试自动补偿）"
            if _suggested_command:
                _suffix += f"，建议命令: {_suggested_command}"
            _result = f"{_result}{_suffix}"
        _error_type = _code or {
            "prompt": "PromptBuildError",
            "dispatch": "DispatchError",
            "exception": "DispatchException",
        }.get(_phase, "DispatchError")
        _fi = build_failure_info(
            error_type=_error_type, phase=_phase, message=_result, exit_code=exit_code,
            module=str((diag or {}).get("module") or ""),
            port=str((diag or {}).get("port") or ""),
            first_frame=str((diag or {}).get("first_frame") or ""),
            retryable=diag.get("retryable"),
            suggested_action=str(diag.get("suggested_action") or ""),
            error_code=_code,
            manual_redispatch_required=_manual_redispatch,
            compensation_attempted=_comp_attempted,
            compensation_exhausted=_comp_exhausted,
            suggested_command=_suggested_command,
            failure_category=str((diag or {}).get("root_cause") or ""),
            work_branch_source=diag.get("work_branch_source"),
            work_branch_declared=diag.get("work_branch_declared"),
            work_branch_injected=diag.get("work_branch_injected"),
            event_type=diag.get("event_type"),
            backend=diag.get("backend"))
        if _has_diag and diag.get("retryable") is None and "retryable" in _fi:
            diag["retryable"] = _fi["retryable"]
        _now = datetime.now(timezone.utc).isoformat()
        _write_err = None
        for _attempt in range(3):
            try:
                update_event_complete(seq, "failed", exit_code=exit_code,
                                      completed_at=_now, result=_result,
                                      failure_info=_fi, raise_on_error=True)
                _write_err = None
                break
            except Exception as _we:
                _write_err = _we
                if _attempt < 2:
                    try:
                        import time as _time
                        _time.sleep(0.05 * (_attempt + 1))
                    except Exception:
                        pass
        if _write_err is not None:
            from src.domains.runtime.event_store import db as _es_db, db_lock as _es_lock
            _repo_key = ""
            try:
                with _es_lock:
                    _rc = _es_db.cursor()
                    _rc.execute("SELECT repo_key FROM events WHERE seq=?", (seq,))
                    _rr = _rc.fetchone()
                    _repo_key = (_rr[0] or "") if _rr else ""
            except Exception:
                pass
            _obs = _create_task_metrics.observe_failure(
                "fail_event_write_failed", _repo_key)
            log.error(f"CREATE_TASK_FAILED_ALERT consecutive={_obs['consecutive']} "
                      f"threshold={_obs['threshold']} reason=fail_event_write_failed "
                      f"repo={_repo_key or '-'} seq={seq} "
                      f"detail={_create_task_metrics.redact_summary(_write_err, limit=300)}")
            try:
                with _es_lock:
                    _cc = _es_db.cursor()
                    _cc.execute(
                        "UPDATE events SET status='failed', exit_code=?, completed_at=?, "
                        "result=? WHERE seq=? AND status IN ('pending','running','dispatched')",
                        (exit_code, _now, _result, seq))
                    _es_db.commit()
                    if _cc.rowcount > 0:
                        log.error(f"Pipeline: _fail_event compensated seq={seq} -> failed "
                                  f"after write retries exhausted")
            except Exception as _ce:
                log.error(f"Pipeline: _fail_event compensation failed seq={seq}: {_ce}")
        if diag:
            try:
                from src.domains.runtime.event_store import db as _es_db, db_lock as _es_lock
                with _es_lock:
                    c = _es_db.cursor()
                    c.execute("SELECT status, payload FROM events WHERE seq=?", (seq,))
                    _cur = c.fetchone()
                    if _cur and _cur[0] == "failed":
                        _payload = {}
                        try:
                            _payload = json.loads(_cur[1] or "{}") if _cur[1] else {}
                            if not isinstance(_payload, dict):
                                _payload = {}
                        except Exception:
                            _payload = {}
                        if "_fail_diag" not in _payload:
                            _payload["_fail_diag"] = dict(diag)
                            c.execute("UPDATE events SET payload=? WHERE seq=?",
                                      (json.dumps(_payload, ensure_ascii=False), seq))
                            _es_db.commit()
            except Exception as _de:
                log.warning(f"Pipeline: _fail_event diag write failed seq={seq}: {_de}")
        from src.domains.runtime.event_store import db as _es_db, db_lock as _es_lock
        with _es_lock:
            c = _es_db.cursor()
            c.execute(
                "UPDATE agent_tasks SET status='failed', completed_at=?, "
                "exit_code=COALESCE(exit_code, ?), "
                "errors=COALESCE(errors, ?) "
                "WHERE event_seq=? AND status IN ('running','queued','dispatched')",
                (_now, exit_code,
                 json.dumps([_result][:500]) if _result else None, seq)
            )
            _es_db.commit()
            if c.rowcount > 0:
                log.info(f"Pipeline: synced agent_tasks event_seq={seq} -> failed")
        try:
            from src.domains.runtime.event_store import (
                db as _es_db, db_lock as _es_lock, mark_issue_failed_after_event,
            )
            with _es_lock:
                _fk = _es_db.cursor()
                _fk.execute("SELECT repo_key, issue_id, agent_type FROM events WHERE seq=?", (seq,))
                _fr = _fk.fetchone()
            if _fr:
                mark_issue_failed_after_event(
                    _fr[0] or "", _fr[1] or "", int(seq), (_fr[2] or "") if _fr else "")
                from src.domains.runtime.engine.skill_mismatch_converge import (
                    converge_skill_mismatch_failure, is_skill_mismatch_reason)
                if is_skill_mismatch_reason(_result, diag):
                    converge_skill_mismatch_failure(
                        _fr[0] or "", _fr[1] or "", int(seq), _result,
                        diag=dict(diag or {}, agent_type=str((diag or {}).get("agent_type") or "")),
                        agent_type=str((diag or {}).get("agent_type") or ""))
        except Exception as _ife:
            log.warning(f"Pipeline: _fail_event issue writeback failed seq={seq}: {_ife}")
        _rollback_auto_advance_stage(seq)
        log.info(f"Pipeline: event {seq} -> failed ({_result[:80]})")
    except Exception as e:
        log.error(f"Pipeline: _fail_event failed for seq={seq}: {e}")


_A2A_DRAIN_LOCK = threading.Lock()
_drain_reentry = threading.local()
_A2A_PRIOR_ACTIVE = ("running", "dispatched", "queued")


def _in_a2a_drain() -> bool:
    return bool(getattr(_drain_reentry, "active", False))


def _rt_claim_stage_guard(c, repo_key: str, issue_id: str, agent_type: str,
                          allow_seq: int = 0):
    from src.domains.runtime.event_store import claim_stage_guard_on_cursor
    _ok, _holder = claim_stage_guard_on_cursor(
        c, repo_key, issue_id, agent_type, allow_seq=allow_seq,
        now=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
    if _ok:
        return True, 0
    return False, int((_holder or {}).get("seq") or 0)


def _aggregate_recheck_max_attempts() -> int:
    try:
        return max(1, int(os.environ.get("GRAPE_ORG_AGGREGATE_MAX_ATTEMPTS", "3")))
    except Exception:
        return 3


def _not_before_ready(payload: dict) -> bool:
    if not isinstance(payload, dict):
        return True
    _raw = payload.get("_not_before")
    if not _raw:
        return True
    try:
        due = datetime.fromisoformat(str(_raw).replace("Z", "+00:00"))
    except Exception:
        return True
    if due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) >= due


def _delayed_recheck_due(payload: dict) -> bool:
    if not isinstance(payload, dict) or not payload.get("_not_before"):
        return False
    return _not_before_ready(payload)


def _delayed_recheck_should_skip(repo_key: str, issue_id: str, agent_type: str,
                                 payload: dict) -> bool:
    if not isinstance(payload, dict) or not payload.get("aggregate_recheck"):
        return False
    if payload.get("org_id") and payload.get("dispatch_id"):
        return False
    try:
        from src.api.session_store import get_issue_stage
        cur = (get_issue_stage(repo_key, issue_id) or {}).get("stage") or ""
        if agent_type and cur and cur != agent_type:
            log.info(f"a2a queue reconcile: delayed recheck skip issue={issue_id} "
                     f"(stage='{cur}' != '{agent_type}')")
            return True
    except Exception as _swallow_e:
        log.warning(f"_delayed_recheck_should_skip: swallowed exception: {_swallow_e}")
        _record_swallowed("event_pipeline._delayed_recheck_should_skip")
    try:
        from src.api.patrol import issue_terminal
        if issue_terminal(repo_key, issue_id or ""):
            log.info(f"a2a queue reconcile: delayed recheck skip issue={issue_id} (terminal)")
            return True
    except Exception as _swallow_e:
        log.warning(f"_delayed_recheck_should_skip: swallowed exception: {_swallow_e}")
        _record_swallowed("event_pipeline._delayed_recheck_should_skip")
    return False


def _requeue_or_degrade_aggregate_recheck(qseq: int, repo_key: str, agent_type: str,
                                          issue_id: str, payload: dict, reason: str,
                                          code: str) -> None:
    try:
        attempts = int((payload or {}).get("aggregate_attempt") or 0) + 1
    except Exception:
        attempts = 1
    max_attempts = _aggregate_recheck_max_attempts()
    if attempts <= max_attempts:
        backoff = min(300, 30 * attempts)
        next_at = (datetime.now(timezone.utc) + timedelta(seconds=backoff)).isoformat()
        new_payload = dict(payload or {})
        new_payload["aggregate_attempt"] = attempts
        new_payload["_not_before"] = next_at
        try:
            with db_lock:
                c = db.cursor()
                c.execute("UPDATE events SET status='queued', payload=? WHERE seq=?",
                          (json.dumps(new_payload, ensure_ascii=False), int(qseq)))
                db.commit()
            log.warning(f"a2a queue drain: aggregate recheck requeued seq={qseq} "
                        f"attempt={attempts}/{max_attempts} backoff={backoff}s reason={reason[:120]}")
        except Exception as _re:
            log.warning(f"a2a queue drain: aggregate recheck requeue failed seq={qseq}: {_re}")
            _fail_event(qseq, f"组织聚合重排失败（requeue 失败）：{str(reason)[:150]}",
                        diag={"code": code, "phase": "aggregate_requeue"})
        return
    try:
        from src.api.session_store import set_issue_stage
        if repo_key and issue_id:
            set_issue_stage(repo_key, issue_id, "pending_review", agent_type or "qa")
    except Exception as _se:
        log.warning(f"a2a queue drain: aggregate recheck pending_review failed seq={qseq}: {_se}")
    _fail_event(qseq, f"组织聚合重排多次失败，已转人工审核：{str(reason)[:150]}",
                diag={"code": code, "phase": "aggregate_exhausted",
                      "attempts": attempts, "max_attempts": max_attempts})


def _is_engine_unreachable_queue(payload: dict, qinfo: dict) -> bool:
    if not isinstance(qinfo, dict):
        return False
    if str(qinfo.get("queue_kind") or "") == "engine_unreachable":
        return True
    return str(qinfo.get("reason") or "") == "engine_unreachable"


def _is_rate_limited_queue(payload: dict, qinfo: dict) -> bool:
    if not isinstance(qinfo, dict):
        return False
    return str(qinfo.get("queue_kind") or "") == "rate_limited"


def _expire_engine_unreachable_queue(qseq: int, payload: dict, qinfo: dict,
                                     reason: str = "") -> None:
    from src.domains.runtime.event_store import mark_a2a_queue_expired
    _kind = str((qinfo or {}).get("queue_kind") or "engine_unreachable")
    _ttl_reason = (f"A2A 队列事件超过 TTL 仍未投递（{_kind}，"
                   f"attempts={int((qinfo or {}).get('attempts') or 0)}）："
                   f"{str(reason or (qinfo or {}).get('last_error') or '')[:160]}")
    mark_a2a_queue_expired(qseq, _ttl_reason)
    _fail_event(qseq, _ttl_reason, diag={
        "code": "a2a_queue_ttl_expired",
        "phase": "queue_expired",
        "reason": _kind,
        "attempts": int((qinfo or {}).get("attempts") or 0),
        "expires_at": (qinfo or {}).get("expires_at") or "",
    })


def _retry_engine_unreachable_queue(qseq: int, payload: dict, qinfo: dict,
                                    reason: str) -> None:
    from src.domains.runtime.event_store import mark_a2a_queue_retry
    _updated = mark_a2a_queue_retry(qseq, reason=reason)
    if not _updated:
        return
    if _updated.get("expired"):
        _expire_engine_unreachable_queue(qseq, payload, _updated, reason)


def _requeue_queued_event(qseq: int, reason: str, backoff_seconds: int = 30) -> bool:
    if not qseq:
        return False
    try:
        _now = datetime.now(timezone.utc)
        _next_at = (_now + timedelta(seconds=max(1, int(backoff_seconds)))).isoformat()
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT payload, repo_key, agent_type FROM events "
                "WHERE seq=? AND status='running'", (int(qseq),))
            _row = c.fetchone()
            if not _row:
                return False
            _repo_key = _row[1] or ""
            c.execute(
                "SELECT 1 FROM agent_tasks WHERE repo_key=? AND event_seq=? LIMIT 1",
                (_repo_key, int(qseq)))
            if c.fetchone():
                log.warning(f"a2a queue drain: seq={qseq} dispatch already materialized "
                            f"(agent_tasks exists), keep running instead of requeue "
                            f"reason={str(reason)[:120]}")
                return False
            try:
                _payload = json.loads(_row[0] or "{}")
            except Exception:
                _payload = {}
            if not isinstance(_payload, dict):
                _payload = {}
            _payload["_not_before"] = _next_at
            _payload["_requeue_reason"] = str(reason)[:200]
            c.execute(
                "UPDATE events SET status='queued', payload=? WHERE seq=? AND status='running'",
                (json.dumps(_payload, ensure_ascii=False), int(qseq)))
            _ok = c.rowcount == 1
            _rt_db.commit()
        if _ok:
            log.warning(f"a2a queue drain: requeued seq={qseq} backoff={backoff_seconds}s "
                        f"reason={str(reason)[:120]}")
        return _ok
    except Exception as _re:
        log.warning(f"a2a queue drain: requeue seq={qseq} failed: {_re}")
        return False


def _claim_and_dispatch_queued(qseq: int, repo_key: str, agent_type: str, issue_id: str,
                               payload: dict, qinfo: dict, prior_seq: int) -> bool:
    from src.domains.runtime.engine.a2a_dispatch_compensate import (
        is_dispatch_cancelled, record_dispatch_cancelled)
    if not _not_before_ready(payload):
        log.info(f"a2a queue claim: seq={qseq} not due yet (_not_before="
                 f"{(payload or {}).get('_not_before')}), keep queued")
        return False
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        with db_lock:
            c = _rt_db.cursor()
            _guard_ok, _holder_seq = _rt_claim_stage_guard(
                c, repo_key, issue_id, agent_type, allow_seq=qseq)
            _rt_db.commit()
            if not _guard_ok:
                log.info(
                    f"a2a queue drain: stage guard held by seq={_holder_seq} "
                    f"(issue={issue_id} agent={agent_type}); keep queue_seq={qseq} queued")
                return False
            c.execute(
                "UPDATE events SET status='running', started_at=? "
                "WHERE seq=? AND status='queued'", (now_iso, qseq))
            claimed = c.rowcount == 1
            if claimed:
                qinfo["dispatched_at"] = now_iso
                payload["_a2a_queue"] = qinfo
                c.execute("UPDATE events SET payload=? WHERE seq=?",
                          (json.dumps(payload, ensure_ascii=False), qseq))
                c.execute(
                    "UPDATE event_active_guard SET seq=? WHERE repo_key=? AND issue_id=? "
                    "AND agent_type=? AND seq=0",
                    (qseq, repo_key, issue_id or "#0", agent_type))
            else:
                c.execute(
                    "DELETE FROM event_active_guard WHERE repo_key=? AND issue_id=? "
                    "AND agent_type=? AND seq=0",
                    (repo_key, issue_id or "#0", agent_type))
            _rt_db.commit()
    except Exception as _ce:
        log.warning(f"a2a queue drain: claim failed queue_seq={qseq}: {_ce}")
        return False
    if not claimed:
        return False
    dispatch_info = qinfo.get("dispatch") or {}
    if not isinstance(dispatch_info, dict):
        dispatch_info = {}
    skill_id = dispatch_info.get("skill_id") or 0
    try:
        skill_id = int(skill_id)
    except Exception:
        skill_id = 0
    runtime_id = dispatch_info.get("runtime_id") or 0
    try:
        runtime_id = int(runtime_id)
    except Exception:
        runtime_id = 0
    _issue_number = str(payload.get("issue_number") or (issue_id or "")).lstrip("#")
    evt = dispatch_info.get("evt") or {}
    if not isinstance(evt, dict):
        evt = {}
    if isinstance(payload, dict):
        _evt_payload = evt.get("payload")
        _evt_payload = dict(_evt_payload) if isinstance(_evt_payload, dict) else {}
        _merged = False
        for _hint_key in ("pr_number", "carrier_pr"):
            if not _evt_payload.get(_hint_key) and payload.get(_hint_key):
                _evt_payload[_hint_key] = payload.get(_hint_key)
                _merged = True
        for _hint_key in ("idempotency_key", "dispatch_fingerprint", "fingerprint"):
            if not _evt_payload.get(_hint_key) and payload.get(_hint_key):
                _evt_payload[_hint_key] = payload.get(_hint_key)
                _merged = True
        if _merged:
            evt = dict(evt, payload=_evt_payload)
    _anchor_eval = _revalidate_queued_pr_review_anchor(repo_key, qseq, agent_type,
                                                       evt, qinfo)
    if _anchor_eval.get("status") == "superseded":
        _hit = _anchor_eval.get("hit") or {}
        _detail = (f"key={_anchor_eval.get('key')} from={_anchor_eval.get('from')} "
                   f"to={_anchor_eval.get('to')} existing_task_seq={_hit.get('seq')} "
                   f"status={_hit.get('status')}")
        try:
            from src.domains.runtime.event_store import append_skipped_event
            append_skipped_event(repo_key, "a2a_event",
                                 PR_REVIEW_ANCHOR_SUPERSEDED_REASON, detail=_detail,
                                 issue_id=f"#pr_{_anchor_eval.get('pr_number')}")
        except Exception as _se:
            log.warning(f"a2a queue drain: anchor superseded skip record failed: {_se}")
        try:
            from src.domains.runtime.event_store import update_event_status
            update_event_status(qseq, "superseded",
                                result=(f"{PR_REVIEW_ANCHOR_SUPERSEDED}: head 锚点已过期，"
                                        f"改由审同一 head 的事件覆盖"))
        except Exception as _ce:
            log.warning(f"a2a queue drain: anchor superseded cancel failed seq={qseq}: {_ce}")
        log.info(f"a2a queue drain: queue_seq={qseq} superseded by live-head review "
                 f"({_detail})")
        return False
    try:
        from src.domains.runtime.a2a_dispatch import run_a2a_dispatch, A2ADispatchTimeout
        _admit_dispatch = _is_rate_limited_queue(payload, qinfo)
        result = run_a2a_dispatch(
            repo_key, qseq, agent_type or "", evt,
            skill_name=dispatch_info.get("skill_name") or (agent_type or ""),
            skill_id=skill_id,
            skill_path=dispatch_info.get("skill_path") or "",
            runtime_id=runtime_id,
            backend=dispatch_info.get("backend") or "",
            issue_number=_issue_number,
            repository=payload.get("repository") or "",
            ref_seq=int(payload.get("ref_seq") or 0),
            allow_queue=False,
            from_queue_drain=True,
            admit=_admit_dispatch,
        )
        if isinstance(result, dict) and result.get("status") == "queued":
            log.info(f"a2a queue drain: queue_seq={qseq} rate limited, re-queued")
            return False
        if isinstance(result, dict) and result.get("status") == "skipped":
            log.info(f"a2a queue drain: queue_seq={qseq} skipped "
                     f"({result.get('skipped') or 'guard skip'})")
            return True
        if not isinstance(result, dict) or result.get("status") == "failed" or not result.get("seq"):
            _reason = (result or {}).get("error") if isinstance(result, dict) else ""
            if isinstance(payload, dict) and payload.get("aggregate_recheck"):
                _requeue_or_degrade_aggregate_recheck(
                    qseq, repo_key, agent_type, issue_id, payload,
                    str(_reason or "dispatch returned no task"),
                    "a2a_queue_dispatch_failed")
                return False
            if _is_engine_unreachable_queue(payload, qinfo):
                _retry_engine_unreachable_queue(
                    qseq, payload, qinfo,
                    str(_reason or "dispatch returned no task"))
                return False
            if is_dispatch_cancelled(_reason):
                record_dispatch_cancelled(
                    qseq, f"A2A 排队补派被下游取消（queue_seq={qseq}）："
                          f"{str(_reason or '')[:200]}",
                    target_agent=agent_type or "")
                return False
            _fail_event(qseq, f"A2A 排队派发失败（queue_seq={qseq}，前序 seq={prior_seq}）: "
                              f"{str(_reason or 'dispatch returned no task')[:200]}",
                        diag={"code": "a2a_queue_dispatch_failed",
                              "phase": "queue_drain", "ref_seq": prior_seq})
            return False
        if _is_engine_unreachable_queue(payload, qinfo):
            from src.domains.runtime.event_store import mark_a2a_queue_delivered
            mark_a2a_queue_delivered(qseq)
        log.info(f"a2a queue drain: dispatched queue_seq={qseq} "
                 f"agent={agent_type} prior_seq={prior_seq}")
        return True
    except A2ADispatchTimeout as _dto:
        _requeue_queued_event(qseq, f"A2A 排队派发超时: {str(_dto)[:150]}")
        return False
    except Exception as _de:
        log.warning(f"a2a queue drain: dispatch exception queue_seq={qseq}: {_de}")
        if isinstance(payload, dict) and payload.get("aggregate_recheck"):
            _requeue_or_degrade_aggregate_recheck(
                qseq, repo_key, agent_type, issue_id, payload,
                str(_de)[:150], "a2a_queue_dispatch_exception")
            return False
        if _is_engine_unreachable_queue(payload, qinfo):
            _retry_engine_unreachable_queue(qseq, payload, qinfo, str(_de)[:200])
            return False
        if is_dispatch_cancelled(str(_de)):
            record_dispatch_cancelled(
                qseq, f"A2A 排队补派异常（下游取消，queue_seq={qseq}）：{str(_de)[:200]}",
                target_agent=agent_type or "")
            return False
        try:
            _fail_event(qseq, f"A2A 排队派发异常（queue_seq={qseq}，前序 seq={prior_seq}）: "
                              f"{str(_de)[:150]}",
                        diag={"code": "a2a_queue_dispatch_exception",
                              "phase": "queue_drain", "ref_seq": prior_seq})
        except Exception as _swallow_e:
            log.warning(f"_claim_and_dispatch_queued: swallowed exception: {_swallow_e}")
            _record_swallowed("event_pipeline._claim_and_dispatch_queued")
        return False


def _parse_queued_row(row):
    qseq, repo_key, agent_type, issue_id, payload_raw = row
    if not qseq or not repo_key:
        return None
    try:
        payload = json.loads(payload_raw or "{}")
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    qinfo = payload.get("_a2a_queue") or {}
    if not isinstance(qinfo, dict):
        qinfo = {}
    _linked_seqs = []
    _raw_seqs = qinfo.get("blocking_seqs")
    if isinstance(_raw_seqs, (list, tuple)):
        for _s in _raw_seqs:
            try:
                _v = int(_s or 0)
            except Exception:
                _v = 0
            if _v > 0 and _v not in _linked_seqs:
                _linked_seqs.append(_v)
    if not _linked_seqs:
        try:
            _linked_seq = int(qinfo.get("existing_seq") or 0)
        except Exception:
            _linked_seq = 0
        if _linked_seq > 0:
            _linked_seqs = [_linked_seq]
    _linked_seqs.sort()
    return qseq, repo_key, agent_type, issue_id or "", payload, qinfo, _linked_seqs


def _active_prior_seqs(seqs) -> set:
    _seqs = sorted({int(s) for s in (seqs or []) if s})
    if not _seqs:
        return set()
    _ph = ",".join("?" * len(_seqs))
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(f"SELECT seq, status FROM events WHERE seq IN ({_ph})",
                      tuple(_seqs))
            rows = c.fetchall() or []
    except Exception as _e:
        log.warning(f"a2a queue drain: prior status query failed seqs={_seqs}: {_e}")
        return set(_seqs)
    _active = set()
    for _s, _st in rows:
        if str(_st or "").strip() in _A2A_PRIOR_ACTIVE:
            _active.add(int(_s))
    return _active


def dispatch_delayed_recheck(seq: int) -> bool:
    if not seq:
        return False
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, repo_key, agent_type, issue_id, payload FROM events "
                "WHERE seq=? AND event_type='a2a_event' AND status='queued' LIMIT 1",
                (int(seq),))
            row = c.fetchone()
        if not row:
            return False
        parsed = _parse_queued_row(row)
        if not parsed:
            return False
        qseq, repo_key, agent_type, issue_id, payload, qinfo, _linked = parsed
        return _claim_and_dispatch_queued(qseq, repo_key, agent_type, issue_id,
                                          payload, qinfo, 0)
    except Exception as _e:
        log.warning(f"a2a delayed recheck dispatch failed seq={seq}: {_e}")
        return False


@ancestor_memo_scope
def drain_queued_a2a(prior_seq: int) -> list:
    if not prior_seq:
        return []
    if _in_a2a_drain():
        log.info(f"a2a queue drain: re-entrant call skipped prior_seq={prior_seq}")
        return []
    if not _A2A_DRAIN_LOCK.acquire(blocking=False):
        log.info(f"a2a queue drain: another drain in progress, skip prior_seq={prior_seq}")
        return []
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT repo_key, issue_id, agent_type FROM events WHERE seq=? LIMIT 1",
                      (prior_seq,))
            _prior = c.fetchone()
        if not _prior:
            return []
        _prior_repo, _prior_issue = _prior[0] or "", _prior[1] or ""
        if not _prior_repo:
            return []
        _clauses = ["repo_key=?", "event_type='a2a_event'", "status='queued'"]
        _params = [_prior_repo]
        if _prior_issue:
            _clauses.append("issue_id=?")
            _params.append(_prior_issue)
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT seq, repo_key, agent_type, issue_id, payload FROM events WHERE "
                + " AND ".join(_clauses) + " ORDER BY seq ASC", tuple(_params))
            rows = c.fetchall() or []
    except Exception as _e:
        log.warning(f"a2a queue drain: query failed prior_seq={prior_seq}: {_e}")
        return []
    finally:
        _A2A_DRAIN_LOCK.release()
    dispatched = []
    _prev_reentry = getattr(_drain_reentry, "active", False)
    _drain_reentry.active = True
    try:
        for row in rows:
            parsed = _parse_queued_row(row)
            if not parsed:
                continue
            qseq, repo_key, agent_type, issue_id, payload, qinfo, _linked_seqs = parsed
            if int(prior_seq) not in _linked_seqs:
                continue
            _others = [s for s in _linked_seqs if s != int(prior_seq)]
            if _active_prior_seqs(_others):
                continue
            if _claim_and_dispatch_queued(qseq, repo_key, agent_type, issue_id,
                                          payload, qinfo, prior_seq):
                dispatched.append(qseq)
        return dispatched
    except Exception as _e:
        log.warning(f"a2a queue drain: query/dispatch failed prior_seq={prior_seq}: {_e}")
        return dispatched
    finally:
        _drain_reentry.active = _prev_reentry


def _capacity_busy_expired(qinfo) -> bool:
    raw = str((qinfo or {}).get("expires_at") or "").strip()
    if not raw:
        return False
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception as _e:
        log.debug(f"capacity retry: invalid expires_at {raw!r}: {_e}")
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt <= datetime.now(timezone.utc)


def _capacity_busy_retry_due(qinfo) -> bool:
    raw = str((qinfo or {}).get("next_attempt_at") or "").strip()
    if not raw:
        return True
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception as _e:
        log.debug(f"capacity retry: invalid next_attempt_at {raw!r}: {_e}")
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) >= dt


def _pick_capacity_busy_engine(params):
    repo_key = str((params or {}).get("repo_key") or "")
    raw_pool = (params or {}).get("pool_engine_ids")
    pool_ids = []
    if isinstance(raw_pool, str) and raw_pool.strip():
        try:
            pool_ids = [int(x) for x in json.loads(raw_pool) if x]
        except Exception:
            pool_ids = []
    elif isinstance(raw_pool, (list, tuple)):
        for x in raw_pool:
            try:
                pool_ids.append(int(x))
            except Exception as _xe:
                log.debug(f"capacity retry: invalid pool runtime id {x!r}: {_xe}")
    excl = _auto_pick_excl_local_sql_5294(
        _local_engine_hidden_5294(), column_prefix="ar.")
    runtime_id = 0
    _runtime_raw = (params or {}).get("runtime_id")
    try:
        runtime_id = int(_runtime_raw or 0)
    except (TypeError, ValueError) as _re:
        log.debug(f"capacity retry: invalid runtime id {_runtime_raw!r}: {_re}")
        runtime_id = 0
    org = ""
    org_id = 0
    is_personal = True
    try:
        from src.kernel.provider import get_mgmt_service as _get_mgmt_service
        _mgmt_contract = _get_mgmt_service()
        org = str(_mgmt_contract.repo_org_id(repo_key) or "")
        org_id = int(org) if org and org.isdigit() else 0
        is_personal = bool(_mgmt_contract.is_org_personal(org_id)) if org_id else True
    except Exception as _oe:
        log.debug(f"capacity retry: org ownership lookup failed repo={repo_key}: {_oe}")
        org, org_id, is_personal = "", 0, True
    with db_lock:
        c = _rt_db.cursor()
        try:
            if runtime_id > 0:
                rows = _capacity_runtime_rows(
                    c, f"ar.status='online' AND ar.healthy=1 AND ar.id=?{excl}",
                    (runtime_id,))
                ok_rows = _filter_capacity_rows(rows)
                row = ok_rows[0] if ok_rows else None
                return row, row is None
            if pool_ids:
                ph = ",".join("?" * len(pool_ids))
                rows = _capacity_runtime_rows(
                    c, f"ar.status='online' AND ar.healthy=1 AND ar.id IN ({ph}){excl}",
                    tuple(pool_ids))
                ok_rows = _filter_capacity_rows(rows)
                row = ok_rows[0] if ok_rows else None
                return row, row is None
            rows = _capacity_runtime_rows(
                c, f"ar.status='online' AND ar.healthy=1{excl}", ())
            ok_rows = _filter_capacity_rows(rows)
            row = _select_online_engine_for_org(
                ok_rows, org_id, is_personal, org_of=_capacity_row_org_id)
            scope_row = _select_online_engine_for_org(
                rows, org_id, is_personal, org_of=_capacity_row_org_id)
            return row, row is None and scope_row is not None
        finally:
            try:
                c.close()
            except Exception:
                pass


def _dispatch_capacity_busy_queued(qseq, repo_key, agent_type, issue_id, payload, qinfo):
    from src.domains.runtime.event_store import defer_event_capacity_busy

    if _capacity_busy_expired(qinfo):
        reason = str((qinfo or {}).get("reason") or "engine_capacity_busy")
        _fail_event(qseq, f"容量满载等待超时，未派发（{reason}）", diag={
            "code": "capacity_busy_ttl_expired", "phase": "queue_expired",
            "attempts": int((qinfo or {}).get("attempts") or 0),
            "expires_at": (qinfo or {}).get("expires_at") or ""})
        return False
    params = (qinfo or {}).get("dispatch")
    if not isinstance(params, dict) or not params:
        params = {"repo_key": repo_key}
    if not params.get("repo_key"):
        params = dict(params, repo_key=repo_key)
    row, _busy = _pick_capacity_busy_engine(params)
    if row is None:
        attempts = int((qinfo or {}).get("attempts") or 0) + 1
        delay = min(30 * attempts, 300)
        updated = defer_event_capacity_busy(
            int(qseq), dispatch=params,
            reason=str((qinfo or {}).get("reason") or "engine_capacity_busy"),
            defer_seconds=delay, bump_attempts=True)
        if updated:
            log.info(f"Pipeline: capacity busy still waiting seq={qseq} "
                     f"next_delay={delay}s attempts={updated.get('attempts')}")
        return False
    engine_id = int(row.runtime_id or 0)
    backend = row.name or params.get("backend") or ""
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        with db_lock:
            c = _rt_db.cursor()
            try:
                c.execute(
                    "UPDATE events SET status='running', started_at=? "
                    "WHERE seq=? AND status='queued'", (now_iso, int(qseq)))
                claimed = c.rowcount == 1
                _rt_db.commit()
            finally:
                try:
                    c.close()
                except Exception:
                    pass
    except Exception as _ce:
        log.warning(f"Pipeline: capacity busy claim failed seq={qseq}: {_ce}")
        return False
    if not claimed:
        return False
    try:
        evt = params.get("evt") if isinstance(params.get("evt"), dict) else {}
        task_id = _enqueue_pipeline_task(
            repo_key, int(qseq), agent_type or "", backend,
            params.get("skill_name") or "", evt,
            params.get("skill_id") or 0, params.get("skill_path") or "",
            engine_id, params.get("issue_id") or issue_id or "",
            pool_engine_ids=params.get("pool_engine_ids") if params.get("pool_engine_ids") is not None else "",
            user_id=params.get("user_id") or 0,
            is_scene_recommend=bool(params.get("is_scene_recommend")),
            pool_engine_source=params.get("pool_engine_source") or "",
            pool_selector=params.get("pool_selector") or "",
            scene_id=params.get("scene_id") or "",
            pool_explicit=params.get("pool_explicit"))
    except Exception as _de:
        log.warning(f"Pipeline: capacity busy dispatch failed seq={qseq}: {_de}")
        defer_event_capacity_busy(
            int(qseq), dispatch=params,
            reason=str((qinfo or {}).get("reason") or "engine_capacity_busy"),
            defer_seconds=30, bump_attempts=True)
        return False
    if not task_id:
        log.warning(f"Pipeline: capacity busy enqueue returned empty seq={qseq}")
        defer_event_capacity_busy(
            int(qseq), dispatch=params,
            reason=str((qinfo or {}).get("reason") or "engine_capacity_busy"),
            defer_seconds=30, bump_attempts=True)
        return False
    try:
        from src.kernel.lock_instrument import event_lock as _capacity_event_lock
        with db_lock, _capacity_event_lock(int(qseq)):
            c = _rt_db.cursor()
            try:
                c.execute("SELECT payload FROM events WHERE seq=? AND status='running'",
                          (int(qseq),))
                _cur_payload_row = c.fetchone()
                if _cur_payload_row is not None:
                    try:
                        _cleaned = json.loads(_cur_payload_row[0] or "{}")
                    except Exception as _ce:
                        log.debug(f"capacity busy payload parse failed seq={qseq}: {_ce}")
                        _cleaned = dict(payload) if isinstance(payload, dict) else {}
                    if not isinstance(_cleaned, dict):
                        _cleaned = dict(payload) if isinstance(payload, dict) else {}
                    _cleaned.pop("_capacity_busy", None)
                    _cleaned.pop("_not_before", None)
                    c.execute("UPDATE events SET payload=? WHERE seq=? AND status='running'",
                              (json.dumps(_cleaned, ensure_ascii=False), int(qseq)))
                    _rt_db.commit()
            finally:
                try:
                    c.close()
                except Exception:
                    pass
    except Exception as _pe:
        log.warning(f"Pipeline: capacity busy payload cleanup failed seq={qseq}: {_pe}")
    log.info(f"Pipeline: capacity busy event dispatched seq={qseq} engine={engine_id}")
    return True


@ancestor_memo_scope
def reconcile_queued_a2a(repo_key: str = "") -> list:
    if _in_a2a_drain():
        log.info(f"a2a queue reconcile: re-entrant call skipped repo={repo_key or '*'}")
        return []
    if not _A2A_DRAIN_LOCK.acquire(blocking=False):
        log.info("a2a queue reconcile: another drain/reconcile in progress, skip")
        return []
    capacity_rows = []
    try:
        with db_lock:
            c = _rt_db.cursor()
            if repo_key:
                c.execute(
                    "SELECT seq, repo_key, agent_type, issue_id, payload FROM events "
                    "WHERE repo_key=? AND event_type='a2a_event' AND status='queued' "
                    "ORDER BY seq ASC", (repo_key,))
            else:
                c.execute(
                    "SELECT seq, repo_key, agent_type, issue_id, payload FROM events "
                    "WHERE event_type='a2a_event' AND status='queued' ORDER BY seq ASC")
            rows = c.fetchall() or []
            if repo_key:
                c.execute(
                    "SELECT seq, repo_key, agent_type, issue_id, payload FROM events "
                    "WHERE repo_key=? AND event_type<>'a2a_event' AND status='queued' "
                    "AND payload LIKE '%\"_capacity_busy\"%' ORDER BY seq ASC", (repo_key,))
            else:
                c.execute(
                    "SELECT seq, repo_key, agent_type, issue_id, payload FROM events "
                    "WHERE event_type<>'a2a_event' AND status='queued' "
                    "AND payload LIKE '%\"_capacity_busy\"%' ORDER BY seq ASC")
            capacity_rows = c.fetchall() or []
    except Exception as _e:
        log.warning(f"a2a queue reconcile: query failed repo={repo_key or '*'}: {_e}")
        return []
    finally:
        _A2A_DRAIN_LOCK.release()
    _prev_reentry = getattr(_drain_reentry, "active", False)
    try:
        parsed_rows = [p for p in (_parse_queued_row(r) for r in rows) if p]
        if not parsed_rows and not capacity_rows:
            return []
        _drain_reentry.active = True
        _prior_seqs = sorted({s for p in parsed_rows for s in p[6]})
        _prior_active = _active_prior_seqs(_prior_seqs)
        dispatched = []
        for qseq, _repo, agent_type, issue_id, payload, qinfo, _linked_seqs in parsed_rows:
            if not _linked_seqs:
                if _is_rate_limited_queue(payload, qinfo) or \
                        _is_engine_unreachable_queue(payload, qinfo):
                    from src.domains.runtime.event_store import (
                        a2a_queue_is_expired, a2a_queue_retry_due)
                    if a2a_queue_is_expired(qinfo):
                        _expire_engine_unreachable_queue(qseq, payload, qinfo)
                        continue
                    if not a2a_queue_retry_due(qinfo):
                        continue
                    if _claim_and_dispatch_queued(qseq, _repo, agent_type, issue_id,
                                                  payload, qinfo, 0):
                        dispatched.append(qseq)
                    continue
                if _delayed_recheck_due(payload):
                    if _delayed_recheck_should_skip(_repo, issue_id, agent_type, payload):
                        continue
                    if _claim_and_dispatch_queued(qseq, _repo, agent_type, issue_id,
                                                  payload, qinfo, 0):
                        dispatched.append(qseq)
                continue
            if any(s in _prior_active for s in _linked_seqs):
                continue
            _prior = _linked_seqs[0]
            if _claim_and_dispatch_queued(qseq, _repo, agent_type, issue_id,
                                          payload, qinfo, _prior):
                dispatched.append(qseq)
        for row in capacity_rows:
            qseq, _repo, agent_type, issue_id, payload_raw = row
            try:
                payload = json.loads(payload_raw or "{}")
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            qinfo = payload.get("_capacity_busy")
            if not isinstance(qinfo, dict) or not qseq or not _repo:
                continue
            if not _capacity_busy_retry_due(qinfo):
                continue
            if _dispatch_capacity_busy_queued(
                    qseq, _repo, agent_type or "", issue_id or "", payload, qinfo):
                dispatched.append(qseq)
        if dispatched:
            log.info(f"a2a queue reconcile: dispatched {len(dispatched)} stranded queued "
                     f"event(s) repo={repo_key or '*'}")
        return dispatched
    except Exception as _e:
        log.warning(f"a2a queue reconcile failed repo={repo_key or '*'}: {_e}")
        return []
    finally:
        _drain_reentry.active = _prev_reentry


def _scene_pool_gate(scene_id: str, agent_type: str, repo_key: str = "",
                     user_id: int = 0, issue_creator: str = "") -> tuple:
    import json as _sj
    from src.domains.runtime.engine.engine_select import (get_scene_engine_selector,
                                           selector_enqueue_failure_reason,
                                           get_scene_pool_engine_ids)
    try:
        sel = get_scene_engine_selector(scene_id, agent_type, repo_key=repo_key, user_id=user_id)
    except Exception as _se:
        log.warning(f"_scene_pool_gate: selector lookup failed: {_se}")
        sel = None
    if sel and (sel.get("tags") or []):
        reason = selector_enqueue_failure_reason(sel, agent_type, repo_key=repo_key, user_id=user_id)
        if reason:
            return None, None, reason
        return ("selector",
                {"pool_selector": _sj.dumps(sel, ensure_ascii=False), "pool_engine_ids": "",
                 "pool_engine_source": "", "pool_explicit": 0},
                None)
    _src: dict = {}
    pool = get_scene_pool_engine_ids(scene_id, agent_type, repo_key=repo_key, user_id=user_id,
                                     issue_creator=issue_creator or "", source_out=_src)
    return "pool", {"pool_engine_ids": pool,
                    "pool_engine_source": _src.get("pool_engine_source", ""),
                    "pool_explicit": 1 if (isinstance(pool, str) and pool.strip()) else 0}, None


def _mark_scene_recommend_event(seq) -> bool:
    try:
        _seq = int(seq or 0)
    except (TypeError, ValueError):
        return False
    if _seq <= 0:
        return False
    try:
        from src.domains.runtime.event_store import merge_event_payload

        ok = merge_event_payload(_seq, {"scene_recommend": True})
        if not ok:
            log.warning(f"Pipeline: land scene_recommend payload skipped seq={_seq}")
        return bool(ok)
    except Exception as _e:
        log.warning(f"Pipeline: land scene_recommend payload failed seq={_seq}: {_e}")
        return False


def _land_scene_missing_payload(seq, repo_key: str, scene_id: str, agent_type: str) -> bool:
    from src.domains.runtime.engine.engine_select import POOL_SOURCE_SCENE_MISSING
    try:
        from src.domains.runtime.event_store import merge_event_payload
        ok = merge_event_payload(seq, {
            "pool_engine_source": POOL_SOURCE_SCENE_MISSING,
            "scene_id": scene_id or "",
            "repo_key": repo_key or "",
            "agent_type": agent_type or "",
        })
        if not ok:
            log.warning(f"Pipeline: land scene_missing payload skipped seq={seq}")
        return bool(ok)
    except Exception as _e:
        log.warning(f"Pipeline: land scene_missing payload failed seq={seq}: {_e}")
        return False


def _scene_missing_failure_reason(scene_id: str, agent_type: str, repo_key: str) -> str:
    from src.domains.runtime.engine.engine_select import (POOL_SOURCE_SCENE_MISSING,
                                                          scene_dispatch_failure_reason)
    _reason = ""
    try:
        _reason = scene_dispatch_failure_reason(scene_id, agent_type, repo_key=repo_key) or ""
    except Exception as _e:
        log.warning(f"Pipeline: scene_missing failure reason resolve failed: {_e}")
    if not _reason:
        _reason = (f"场景 {scene_id} 未在仓库 {repo_key} 的 scene pool 登记，"
                   f"派发已跳过全局模板回退（Issue #541）")
    return f"{_reason}（原因码：{POOL_SOURCE_SCENE_MISSING}）"


def _resolve_pool_engine_source(pool_engine_ids, pool_engine_source: str, evt: dict) -> str:
    from src.domains.runtime.engine.engine_select import POOL_SOURCE_AUTO, POOL_SOURCE_SCENE
    if pool_engine_source:
        return pool_engine_source
    if not pool_engine_ids:
        return ""
    _scene_ctx = (evt or {}).get("scene_id") or (evt or {}).get("_scene_id") or ""
    return POOL_SOURCE_SCENE if _scene_ctx else POOL_SOURCE_AUTO


def _coding_target_repo_gate(repo_key, issue_id, scene_id=""):
    from src.domains.runtime.engine.target_repo_dispatch import (
        evaluate_coding_target_dispatch, fetch_latest_spec_text,
        resolve_dispatch_context,
    )
    ctx = resolve_dispatch_context(repo_key, issue_id, scene_id or "")
    target = (ctx or {}).get("target") or {}
    repo = str(target.get("repo_key") or "")
    if not repo or repo == str(repo_key or "").strip():
        return None
    spec = fetch_latest_spec_text(repo_key, issue_id)
    return evaluate_coding_target_dispatch(
        repo_key, issue_id, (ctx or {}).get("scene_id") or "", spec, None, ctx)

def _ensure_qa_review_diff_files(evt, repo_key) -> bool:
    if not isinstance(evt, dict):
        return False
    if any(p for p in (evt.get("_pr_diff_files") or [])):
        return True
    pr_num = _pr_num_for_evt(evt)
    if not pr_num:
        return False
    try:
        from src.domains.runtime.vcs.event_types import normalize_files
        from src.domains.runtime.vcs.files_enrich import fetch_files_via_api
        token = _get_repo_api_token(repo_key)
        if not token:
            return False
        payload = _as_payload_dict(evt.get("payload") or {})
        raw = fetch_files_via_api(evt.get("source") or "", payload, repo_key, token,
                                  pr_number=pr_num)
        files = normalize_files(raw)
        paths: list = []
        for bucket in ("added", "modified", "deleted"):
            for item in files.get(bucket) or []:
                _p = item.get("path") if isinstance(item, dict) else item
                if _p and _p not in paths:
                    paths.append(_p)
        if paths:
            evt["_pr_diff_files"] = paths
            log.info(f"Pipeline: qa review diff files backfilled PR #{pr_num} "
                     f"({len(paths)} files, repo={repo_key})")
            return True
    except Exception as e:
        log.warning(f"Pipeline: qa review diff files backfill failed "
                    f"(repo={repo_key}): {e}")
    return False


def _apply_qa_review_skill_routing(repo_key, seq, agent_type, skill_name,
                                   skill_id, skill_path, evt):
    if str(agent_type or "").strip().lower() != "qa":
        return skill_name, skill_id, skill_path
    try:
        from src.domains.runtime.engine.qa_review_skill_routing import (
            TARGET_UNKNOWN, extract_review_signals, route_qa_review_skill,
        )
        signals = extract_review_signals(evt)
        if signals.get("platform_skill") is None and not signals.get("changed_files"):
            if _ensure_qa_review_diff_files(evt, repo_key):
                signals = extract_review_signals(evt)
        decision = route_qa_review_skill(
            skill_name,
            platform_skill=signals.get("platform_skill"),
            changed_files=signals.get("changed_files"),
        )
        _route_record = {
            "target": decision.get("target") or "",
            "reason": decision.get("reason") or "",
            "configured_skill": decision.get("configured_skill") or "",
            "bound_skill": decision.get("skill_name") or "",
            "routed": bool(decision.get("routed")),
        }
        if isinstance(evt, dict):
            _payload = evt.get("payload")
            if isinstance(_payload, dict):
                _payload["qa_skill_route"] = _route_record
        if seq and (decision.get("routed")
                    or (decision.get("target") or "") != TARGET_UNKNOWN):
            try:
                from src.domains.runtime.event_store import merge_event_payload
                merge_event_payload(seq, {"qa_skill_route": _route_record})
            except Exception as _mp_e:
                log.warning(f"Pipeline: qa skill route audit skipped seq={seq}: {_mp_e}")
        if decision.get("routed"):
            log.info(f"Pipeline: qa review skill routed to generic target="
                     f"{decision.get('target')} reason={decision.get('reason')} "
                     f"from={decision.get('configured_skill')} "
                     f"to={decision.get('skill_name')} seq={seq} repo={repo_key}")
            return decision["skill_name"], 0, decision["skill_name"]
    except Exception as e:
        log.warning(f"Pipeline: qa review skill routing failed seq={seq} "
                    f"repo={repo_key}: {e}")
    return skill_name, skill_id, skill_path

def _prompt_build_failure_fields(repo_key, seq, issue_id, agent_type, evt, e):
    miss_key = str(e.args[0]) if isinstance(e, KeyError) and e.args else ""
    return {
        "repo_key": repo_key,
        "issue_id": issue_id,
        "seq": seq,
        "event_type": evt.get("type") or evt.get("event_type") or "-",
        "agent_type": agent_type or "-",
        "error": type(e).__name__,
        "missing_key": miss_key or "-",
    }


def _is_pr_sub_card_node(issue_id, evt) -> bool:
    _iid = str(issue_id or (evt or {}).get("issue_id") or "").strip()
    if _iid.startswith("#pr_"):
        return True
    return bool(str((evt or {}).get("_pr_sub_scene_id") or "").strip())


_CARD_NODE_TERMINAL_STATUSES = ("failed", "timeout", "completed", "cancelled", "superseded")


def _card_node_failure_rows(repo_key, card_id, agent_type, before_seq, window=None):
    if not repo_key or not card_id or not agent_type:
        return []
    from src.domains.runtime.pipeline import card_node_retry as _cnr
    _window = int(window or _cnr.scan_window(_cnr.retry_limit()))
    _node_filter, _node_params = _cnr.node_rows_filter()
    try:
        _ph = ",".join("?" for _ in _CARD_NODE_TERMINAL_STATUSES)
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT seq, status, failure_info, completed_at, event_type FROM events "
                "WHERE repo_key=? AND issue_id=? AND agent_type=? AND seq<? "
                f"AND status IN ({_ph}) AND {_node_filter} "
                "ORDER BY seq DESC LIMIT ?",
                (repo_key, card_id, agent_type, int(before_seq or 0))
                + tuple(_CARD_NODE_TERMINAL_STATUSES)
                + _node_params
                + (_window,))
            return [{"seq": r[0], "status": r[1] or "", "failure_info": r[2] or "",
                     "completed_at": r[3] or "", "event_type": r[4] or ""}
                    for r in c.fetchall()]
    except Exception as e:
        log.warning(f"Pipeline: card node retry account read failed seq={before_seq} "
                    f"card={card_id} node={agent_type}: {e}")
        return []


def _declare_circuit_awaiting_input(repo_key, card_id, text) -> None:
    _cid = str(card_id or "")
    if not _cid or _cid.startswith("#pr_"):
        return
    try:
        _num = int(_cid.lstrip("#") or 0)
    except ValueError:
        _num = 0
    if _num <= 0:
        return
    try:
        from src.domains.runtime.issues_center import (
            declare_issue_awaiting_input, resume_issue_from_failed)
        resume_issue_from_failed(repo_key, _num)
        _res = declare_issue_awaiting_input(repo_key, _num, questions=text)
        if not _res.get("changed") and _res.get("reason") not in ("", "already_awaiting_input"):
            log.warning(f"Pipeline: card node circuit awaiting_input skipped card={card_id} "
                        f"reason={_res.get('reason')}")
    except Exception as e:
        log.warning(f"Pipeline: card node circuit awaiting_input failed card={card_id}: {e}")


def _land_card_node_retry_rejection(repo_key, seq, card_id, agent_type, decision):
    from src.domains.runtime.pipeline import card_node_retry as _cnr
    _circuit = bool(decision.get("circuit"))
    _code = (_cnr.GATE_ERROR_CODE_CIRCUIT if _circuit
             else _cnr.GATE_ERROR_CODE_BACKOFF)
    _text = _cnr.rejection_text(card_id, agent_type, decision)
    _info = {
        "error_code": _code,
        "phase": "dispatch_gate",
        "recovery": (f"consecutive_failures={int(decision.get('consecutive') or 0)} "
                     f"limit={int(decision.get('limit') or 0)} "
                     f"retry_after_seconds={int(decision.get('retry_after_seconds') or 0)} "
                     f"backoff_until={str(decision.get('backoff_until') or '') or '-'} "
                     f"last_error_code={str(decision.get('last_error_code') or '') or '-'}"),
    }
    if _circuit:
        _declare_circuit_awaiting_input(repo_key, card_id, _text)
    try:
        from src.domains.runtime.event_store import update_event_status
        update_event_status(seq, "failed", result=_text, failure_info=_info,
                            repo_key=repo_key, issue_id=card_id)
    except Exception as e:
        log.warning(f"Pipeline: card node retry gate close event failed seq={seq}: {e}")
    try:
        from src.domains.runtime.pipeline_failure_notify import record_terminal_receipt
        record_terminal_receipt(repo_key, card_id, agent_type, seq, kind="failed", reason=_text)
    except Exception as e:
        log.warning(f"Pipeline: card node retry gate receipt failed seq={seq}: {e}")
    log.error(
        f"Pipeline: card node retry gate blocked seq={seq} card={card_id} "
        f"node={agent_type} reason={decision.get('reason')} "
        f"consecutive_failures={decision.get('consecutive')} "
        f"limit={decision.get('limit')} "
        f"retry_after_seconds={decision.get('retry_after_seconds')} "
        f"last_error_code={decision.get('last_error_code') or '-'}")


def _card_node_retry_decision(repo_key, seq, agent_type, issue_id, evt):
    try:
        from src.domains.runtime.pipeline import card_node_retry as _cnr
        card_id = str(issue_id or (evt or {}).get("issue_id") or "").strip()
        if not card_id or not _is_pr_sub_card_node(card_id, evt):
            return None
        _limit = _cnr.retry_limit()
        if _limit <= 0:
            return None
        account = _cnr.account_from_rows(_card_node_failure_rows(
            repo_key, card_id, agent_type, seq, window=_cnr.scan_window(_limit)))
        decision = _cnr.evaluate(account, limit=_limit)
        if decision.get("allow"):
            if int(account.get("consecutive") or 0) > 0:
                log.info(f"Pipeline: card node retry gate allow seq={seq} card={card_id} "
                         f"node={agent_type} consecutive_failures={account['consecutive']} "
                         f"limit={_limit}")
            return None
        return decision
    except Exception as e:
        log.warning(f"Pipeline: card node retry gate skipped (degraded) seq={seq}: {e}")
        return None


_card_node_retry_pending: set = set()
_card_node_retry_pending_lock = threading.Lock()


def _card_node_retry_key(params: dict) -> tuple:
    return (str((params or {}).get("repo_key") or ""),
            str((params or {}).get("issue_id") or ""),
            str((params or {}).get("agent_type") or ""))


def _card_node_event_superseded(repo_key, card_id, agent_type, seq) -> bool:
    from src.domains.runtime.pipeline import card_node_retry as _cnr
    _node_filter, _node_params = _cnr.node_rows_filter()
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT 1 FROM events WHERE repo_key=? AND issue_id=? AND agent_type=? "
                f"AND seq>? AND {_node_filter} LIMIT 1",
                (repo_key, card_id, agent_type, int(seq or 0)) + _node_params)
            return bool(c.fetchone())
    except Exception as e:
        log.warning(f"Pipeline: card node retry supersede check failed seq={seq}: {e}")
        return True


def _schedule_card_node_backoff_retry(params: dict, delay_seconds) -> bool:
    _delay = int(delay_seconds or 0)
    if _delay <= 0 or not (params or {}).get("seq"):
        return False
    _key = _card_node_retry_key(params)
    with _card_node_retry_pending_lock:
        if _key in _card_node_retry_pending:
            return False
        _card_node_retry_pending.add(_key)
    _t = threading.Timer(_delay + 1, _run_card_node_backoff_retry, args=(dict(params),))
    _t.daemon = True
    _t.start()
    log.info(f"Pipeline: card node backoff retry scheduled seq={params.get('seq')} "
             f"card={params.get('issue_id')} node={params.get('agent_type')} "
             f"delay={_delay + 1}s")
    return True


def _run_card_node_backoff_retry(params: dict) -> bool:
    with _card_node_retry_pending_lock:
        _card_node_retry_pending.discard(_card_node_retry_key(params))
    repo_key = str(params.get("repo_key") or "")
    issue_id = str(params.get("issue_id") or "")
    agent_type = str(params.get("agent_type") or "")
    try:
        seq = int(params.get("seq") or 0)
    except (TypeError, ValueError):
        seq = 0
    if not seq:
        return False
    if _card_node_event_superseded(repo_key, issue_id, agent_type, seq):
        log.info(f"Pipeline: card node backoff retry skip seq={seq} card={issue_id} "
                 f"node={agent_type} (superseded)")
        return False
    try:
        from src.domains.runtime.pr_merged_sre_retry import claim_for_redispatch
        _claimed = claim_for_redispatch(seq)
    except Exception as e:
        log.warning(f"Pipeline: card node backoff retry claim failed seq={seq}: {e}")
        return False
    if not _claimed:
        log.info(f"Pipeline: card node backoff retry skip seq={seq} (not failed-idle)")
        return False
    try:
        _enqueue_pipeline_task(**params)
    except Exception as e:
        log.warning(f"Pipeline: card node backoff retry dispatch failed seq={seq}: {e}")
        return False
    return True

def _reconcile_scene_plugin_declarations(seq, scene_id, agent_type, repo_key,
                                         engine_id, pool_engine_ids, user_id=0):
    """把场景节点声明的插件合并进本次派发目标 runtime 的期望插件列（Issue #6913）。

    必须在引擎/池最终确定之后调用：智能推荐路径的池在推荐分支才派生，提前调用会
    漏掉推荐派发的目标。合并幂等且走 CAS，失败不阻断派发主链。目标集为空（默认
    未绑定场景）时由 reconcile 按角色广播候选解析。返回显式信号
    ``{"reconciled", "declared_not_loaded"}``，供派发结果留痕。
    """
    out = {"reconciled": 0, "declared_not_loaded": []}
    if not scene_id:
        return out
    ids = []
    try:
        from src.domains.runtime.engine.plugin_state import (
            parse_runtime_ids, reconcile_declared_plugins)
        # parse_runtime_ids 自身接受 JSON 串/列表且丢弃脏条目，不抛异常；
        # 非法的 engine_id 解析为空后回落 pool_engine_ids，不静默丢掉池目标。
        if engine_id:
            ids = parse_runtime_ids([engine_id])
        if not ids and pool_engine_ids:
            ids = parse_runtime_ids(pool_engine_ids)
        rec = reconcile_declared_plugins(
            ids, scene_id, repo_key=repo_key, agent_type=agent_type, user_id=user_id)
        out["reconciled"] = rec.get("reconciled") or 0
        out["declared_not_loaded"] = rec.get("declared_not_loaded") or []
        if out["reconciled"]:
            log.info(f"Pipeline: scene plugins reconciled seq={seq} scene={scene_id} "
                     f"agent={agent_type} runtimes={ids} added={out['reconciled']}")
        if out["declared_not_loaded"]:
            log.warning(f"Pipeline: scene plugins declared-not-loaded seq={seq} "
                        f"scene={scene_id} agent={agent_type} "
                        f"plugins={out['declared_not_loaded']}")
    except Exception as _rec_e:
        log.warning(f"Pipeline: scene plugin reconcile failed (allow) seq={seq}: {_rec_e}")
    return out

def _qa_review_pipeline_dedupe(repo_key: str, seq: int, evt: dict,
                               env_extra: dict) -> dict:
    if str(evt.get("type") or evt.get("event_type") or "") != "pull_request_updated":
        return {}
    payload = evt.get("payload")
    if not isinstance(payload, dict):
        return {}
    from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
        event_round, pr_review_meta_from_payload,
    )
    _pr, _payload_head = pr_review_meta_from_payload(payload)
    if not _pr:
        _pr, _ = _extract_pr_number(evt, payload, "pull_request_updated")
    if not _pr:
        return {}
    _anchor = str((env_extra or {}).get("GRAPE_REVIEW_HEAD_SHA") or "").strip()
    if not _anchor:
        _anchor = str(_payload_head or "").strip()
    if not _anchor:
        return {}
    from src.api.a2a_dispatch_idempotency import detect_comment_only_rectification
    if detect_comment_only_rectification(payload):
        return {}
    from src.domains.runtime.engine.qa_review_dispatch_guard import (
        evaluate_reviewed_head_dedupe,
    )
    _round = event_round(payload, str(evt.get("idempotency_key") or ""))
    try:
        from src.domains.runtime.engine.repogit import repo_base_dir
        _repo_dir = repo_base_dir(repo_key) or ""
    except Exception:
        _repo_dir = ""
    try:
        _out = evaluate_reviewed_head_dedupe(
            repo_key, _pr, _anchor, exclude_seq=int(seq or 0),
            repo_dir=_repo_dir, round_number=_round)
    except Exception as e:
        log.warning(f"Pipeline enqueue: qa review dedupe failed (fail-open) "
                    f"seq={seq} pr=#{_pr}: {e}")
        return {}
    return _out if isinstance(_out, dict) and _out.get("fold") else {}



def _enqueue_pipeline_task(repo_key, seq, agent_type, backend, skill_name, evt,
                           skill_id, skill_path, runtime_id, issue_id="", pool_engine_ids="", user_id=0,
                           is_scene_recommend=False, pool_engine_source="", pool_selector="",
                           scene_id="", pool_explicit=None,
                           takeover_placeholder=False, placeholder_engine_ids="",
                           card_retry_bypass=False):
    if seq and not card_retry_bypass:
        _retry_decision = _card_node_retry_decision(repo_key, seq, agent_type, issue_id, evt)
        if _retry_decision:
            _land_card_node_retry_rejection(
                repo_key, seq, str(issue_id or (evt or {}).get("issue_id") or "").strip(),
                agent_type, _retry_decision)
            if _retry_decision.get("reason") == "backoff":
                _schedule_card_node_backoff_retry({
                    "repo_key": repo_key, "seq": seq, "agent_type": agent_type,
                    "backend": backend, "skill_name": skill_name, "evt": evt,
                    "skill_id": skill_id, "skill_path": skill_path,
                    "runtime_id": runtime_id, "issue_id": issue_id,
                    "pool_engine_ids": pool_engine_ids, "user_id": user_id,
                    "is_scene_recommend": is_scene_recommend,
                    "pool_engine_source": pool_engine_source,
                    "pool_selector": pool_selector, "scene_id": scene_id,
                    "pool_explicit": pool_explicit,
                    "takeover_placeholder": takeover_placeholder,
                    "placeholder_engine_ids": placeholder_engine_ids,
                }, _retry_decision.get("retry_after_seconds"))
            return ""
    _soul_text = str(evt.get("_soul") or "").strip()
    _soul_name = str(evt.get("_soul_name") or "").strip()
    if skill_name and str(skill_name).startswith("soul:"):
        skill_name = ""
    _soul_scene = (evt.get("_pr_sub_scene_id") or scene_id
                   or evt.get("scene_id") or evt.get("_scene_id") or "")
    if _soul_scene and not _soul_text:
        _soul_text, _pair_name = resolve_soul_from_pipeline_pair(
            repo_key, agent_type, scene_id=_soul_scene, user_id=user_id)
        if not _soul_name:
            _soul_name = _pair_name
    elif _soul_scene and _soul_text and not _soul_name:
        _soul_name = resolve_soul_name_from_pipeline(
            repo_key, agent_type, scene_id=_soul_scene, user_id=user_id)
    if _soul_text:
        evt["_soul"] = _soul_text
        evt["_soul_name"] = _soul_name
        if skill_name:
            log.warning(f"scene_node_dual_binding agent={agent_type} scene={_soul_scene} "
                        f"skill={skill_name}: skill is primary, soul appended")

    if is_scene_recommend:
        _mark_scene_recommend_event(seq)
    _explicit_skill_origin = str((evt or {}).get("_skill_origin") or "").strip()
    if not _explicit_skill_origin:
        _evt_pl_6233 = (evt or {}).get("payload")
        if isinstance(_evt_pl_6233, dict):
            _explicit_skill_origin = str(_evt_pl_6233.get("skill_origin") or "").strip()
    if _explicit_skill_origin not in ("context_named", "explicit"):
        skill_name, skill_id, skill_path = _apply_qa_review_skill_routing(
            repo_key, seq, agent_type, skill_name, skill_id, skill_path, evt)
    _scope_degraded_allow_user = False
    if skill_name:
        try:
            _gate_scene, _gate_scope = _gate_scene_context(
                repo_key, evt, issue_id or "")
            _ev_gate = _evaluate_skill_scope(
                skill_name, repo_key, skill_id=int(skill_id or 0),
                node_tag=agent_type or "", scene_id=_gate_scene or "",
                scene_scope=_gate_scope, operator_id=user_id or "")
            if _ev_gate.get("source") == "no_scene":
                log.info(
                    f"Pipeline: skill scope gate decision=no_scene, "
                    f"skill={skill_name} actual_scope="
                    f"{_ev_gate.get('actual_scope') or '-'} scene_id='' "
                    f"agent={agent_type or '-'} seq={seq} (Issue #3788)")
            if not _ev_gate["ok"]:
                from src.api.scene_skill_scope import should_degrade_skill_scope_mismatch
                if should_degrade_skill_scope_mismatch(_ev_gate):
                    _scope_degraded_allow_user = True
                    _alert_skill_scope_mismatch_once(
                        repo_key, skill_name, _gate_scene, agent_type or "", _ev_gate)
                else:
                    return _fail_skill_resolve_event(
                        repo_key, skill_name, _gate_scene, agent_type or "",
                        _ev_gate["reason"], issue_id=issue_id or "", seq=seq or 0,
                        scope_info=_ev_gate)
        except Exception as _gate_e:
            log.warning(f"Pipeline: skill scope gate check failed: {_gate_e}")

    _tg_issue = issue_id or evt.get("issue_id") or ""
    if agent_type == "coding" and _tg_issue and not evt.get("_target_repo_gated"):
        try:
            _tg_gate = _coding_target_repo_gate(repo_key, _tg_issue, scene_id or "")
            if _tg_gate and _tg_gate.get("action") in ("block", "fallback_issue"):
                _tg_repo = str(_tg_gate.get("target_repo") or "")
                _tg_reason = str(_tg_gate.get("reason")
                                 or "target_repo_capability_mismatch")
                try:
                    from src.api.a2a_dispatch_guard import record_skip
                    record_skip(repo_key, _tg_issue, agent_type, _tg_reason,
                                detail=(f"target_repo={_tg_repo} "
                                        f"missing_languages="
                                        f"{','.join(_tg_gate.get('missing_languages') or []) or '-'} "
                                        f"missing_modules="
                                        f"{','.join(_tg_gate.get('missing_modules') or []) or '-'}"))
                except Exception as _skip_e:
                    log.warning(f"Pipeline: target repo skip record failed: {_skip_e}")
                _fail_event(
                    seq,
                    ("目标实现仓不满足 Spec 声明能力，未派发 coding；请检查场景高级选项 "
                     "target_repo / required_languages / required_modules，或回退 issue "
                     "补充配置后重试。"),
                    diag={"code": _tg_reason, "phase": "dispatch",
                          "target_repo": _tg_repo,
                          "missing_languages": _tg_gate.get("missing_languages") or [],
                          "missing_modules": _tg_gate.get("missing_modules") or [],
                          "unverified_modules": _tg_gate.get("unverified_modules") or []})
                log.warning(f"Pipeline: coding target-repo gate blocked "
                            f"repo={repo_key} issue={_tg_issue} seq={seq} "
                            f"reason={_tg_reason}")
                return ""
        except Exception as _tg_e:
            log.warning(f"Pipeline: target-repo gate skipped (degraded) "
                        f"repo={repo_key} issue={_tg_issue}: {_tg_e}")

    from src.api.event_archive import init_event_json
    from src.domains.runtime.engine.service import (
        TaskEnvInjectBlocked, enqueue_task, get_execution_mode,
    )
    from src.domains.runtime.engine.instances import runtime_instance_name
    from src.kernel.repo_key import from_repo_key
    import os as _os

    from src.domains.runtime.engine.engine_select import (
        POOL_SOURCE_DIRECTED, POOL_SOURCE_SCENE_MISSING,
        directed_pool_engine_ids, log_directed_fallback, resolve_directive_engine,
    )
    _directive = None
    if pool_engine_source != POOL_SOURCE_DIRECTED:
        try:
            _directive = resolve_directive_engine(
                (evt.get("payload") or {}).get("engine_config"), repo_key, agent_type)
        except Exception as _dir_err:
            log.warning(f"Pipeline enqueue: resolve engine_config directive failed: {_dir_err}")
            _directive = None
    if _directive and _directive.get("hit"):
        runtime_id = _directive["runtime_id"]
        pool_engine_ids = directed_pool_engine_ids(runtime_id)
        pool_engine_source = POOL_SOURCE_DIRECTED
        log.info(f"Pipeline enqueue (directed): engine_config.runtime_id={runtime_id} "
                 f"({_directive.get('engine_name') or '-'}) locked, pool selection skipped, seq={seq}")
    elif _directive and _directive.get("requested") and not evt.get("_directed_warned"):
        try:
            log_directed_fallback(_directive, runtime_id, pool_engine_ids,
                                  repo_key, agent_type, seq)
            evt["_directed_warned"] = True
        except Exception as _warn_err:
            log.warning(f"dispatch_directed: warn log failed: {_warn_err}")

    pool_engine_source = _resolve_pool_engine_source(pool_engine_ids, pool_engine_source, evt)
    try:
        from src.domains.runtime.engine.engine_select import resolve_pool_explicit as _rpe_5978
        pool_explicit = _rpe_5978(pool_engine_ids, pool_engine_source,
                                  scene_id=scene_id, hint=pool_explicit)
    except Exception as _rpe_e:
        log.warning(f"Pipeline enqueue: resolve pool_explicit failed seq={seq}, default 0: {_rpe_e}")
        pool_explicit = 0

    if pool_engine_source == POOL_SOURCE_SCENE_MISSING:
        _land_scene_missing_payload(
            seq, repo_key,
            scene_id or evt.get("scene_id") or evt.get("_scene_id") or "",
            agent_type or "")

    issue_id = issue_id or evt.get("issue_id", "") or "#0"
    if _skip_dispatch_for_takeover(repo_key, seq, issue_id, agent_type):
        return ""
    _pool_agent_type = ""
    if not runtime_id:
        if is_plugin_mode():
            _pool_agent_type = agent_type
            log.info(f"Pipeline enqueue (broadcast): runtime_id=0 pool_agent_type={agent_type} seq={seq}")
        else:
            _local_ids = []
            try:
                from src.domains.runtime.engine.local_claimer import _local_direct_engine_ids
                _local_ids = _local_direct_engine_ids()
            except Exception:
                _local_ids = []
            if _local_ids:
                runtime_id = _local_ids[0]
                log.info(f"Pipeline enqueue: legacy runtime_id=0 -> local direct engine {runtime_id} seq={seq}")
            else:
                _observe_create_task_failure(
                    "enqueue_failed", repo_key, seq, "no available engine (runtime_id=0)")
                _fail_event(seq, "入队失败：无可用引擎（runtime_id 为空）", diag={
                    "code": CREATE_TASK_FAILED_CODE, "phase": "dispatch",
                    "module": "event_pipeline._enqueue_pipeline_task",
                    "first_frame": "_enqueue_pipeline_task:no_engine"})
                return ""
    if skill_name:
        from src.domains.runtime.engine.service import verify_skill_materializable
        _gate_ok, _gate_reason, _gate_sid = verify_skill_materializable(
            skill_name, skill_id=skill_id or 0, repo_key=repo_key, user_id=user_id,
            allow_user=_scope_degraded_allow_user)
        if not _gate_ok:
            log.warning(f"Pipeline skill gate BLOCKED seq={seq} agent={agent_type} "
                        f"skill={skill_name} sid={_gate_sid}: {_gate_reason}")
            _fail_event(seq, f"技能物化校验未通过，已阻断派发（skill={skill_name}）: "
                             f"{_gate_reason[:200]}",
                        diag={"code": "skill_gate",
                              "skill": skill_name,
                              "skill_id": _gate_sid,
                              "actual": "",
                              "agent_type": agent_type,
                              "reason": str(_gate_reason or "")[:300],
                              "missing_files": [f"{skill_name}/SKILL.md（技能内容源缺失）"],
                              "recoverable": True})
            return ""
    inst_name = runtime_instance_name(runtime_id) or backend or ""
    _evt_copy = dict(evt)
    _evt_copy["issue_id"] = issue_id
    init_event_json(repo_key, seq, _evt_copy, agent_type, runtime=inst_name, skill=skill_name)

    repository = evt.get("repository", from_repo_key(repo_key))
    ws = get_agent_workdir(repo_key, agent_type, issue_id, _pr_num_for_evt(evt))
    _os.makedirs(ws, exist_ok=True)

    from src.api.session_store import get_or_create_agent_session, get_or_create_issue_session, guard_issue_session_pointer
    from src.domains.runtime.event_store import update_event_config
    update_event_config(seq, inst_name, skill_name, datetime.now(timezone.utc).isoformat())
    session = get_or_create_agent_session(repo_key, agent_type, backend or "")
    if runtime_id:
        try:
            with db_lock:
                _c = _rt_db.cursor()
                _c.execute("UPDATE devops_agent_session SET runtime_id=? WHERE id=?", (runtime_id, session.get("id","")))
                _rt_db.commit()
        except Exception as _swallow_e:
            log.warning(f"_enqueue_pipeline_task: swallowed exception: {_swallow_e}")
            _record_swallowed("event_pipeline._enqueue_pipeline_task")
    oc_session_id = ""
    issue_session_id = ""
    if _issue_num_from(issue_id):
        _isess = get_or_create_issue_session(repo_key, agent_type, issue_id,
                                             _pr_num_for_evt(evt))
        issue_session_id = _isess.get("id") or ""
        _cur_engine = ""
        if runtime_id:
            from src.domains.runtime.engine.instances import engine_type_of_runtime
            _cur_engine = engine_type_of_runtime(runtime_id)
        oc_session_id = guard_issue_session_pointer(_isess, _cur_engine)


    try:
        evt["repo_key"] = repo_key
        evt["issue_id"] = issue_id
        evt["_skill_path"] = skill_path
        if is_scene_recommend:
            from src.kernel.prompt_builder import build_scene_recommender_prompt
            prompt = build_scene_recommender_prompt(evt, repo_key)
        else:
            from src.kernel.prompt_builder import build_devops_agent_prompt
            _skills_arg = ([skill_name] if skill_name
                           else ([] if _soul_text else [agent_type]))
            prompt = build_devops_agent_prompt(
                evt, [], "", _skills_arg,
                skill_path=skill_path, runtime_id=runtime_id, agent_type=agent_type,
                soul=_soul_text, soul_name=_soul_name)
    except Exception as e:
        _fail_fields = _prompt_build_failure_fields(repo_key, seq, issue_id, agent_type, evt, e)
        log.warning(
            "Pipeline enqueue: prompt build failed: repo_key=%s issue_id=%s seq=%s "
            "event_type=%s agent_type=%s error=%s missing_key=%s detail=%s",
            _fail_fields["repo_key"], _fail_fields["issue_id"], _fail_fields["seq"],
            _fail_fields["event_type"], _fail_fields["agent_type"],
            _fail_fields["error"], _fail_fields["missing_key"], e)
        _observe_create_task_failure("prompt_failed", repo_key, seq, e, phase="prompt")
        _miss_key = _fail_fields["missing_key"]
        _fail_event(seq, f"入队失败：prompt 构建异常 {_fail_fields['error']}: {str(e)[:130]}"
                         + (f" missing_key={_miss_key}" if _miss_key != "-" else ""))
        return ""

    from src.kernel.prompt_builder import resolve_task_server_env
    _, _ident_env2 = _repo_identity_env(
        repo_key, repository, where=" (enqueue)")
    _resolved_account = resolve_actor_account(evt, repo_key)
    from src.kernel.repo_key import repo_identity_source as _ident_src2
    env_extra = {
        **_ident_env2,
        "REPO_IDENTITY_SOURCE": _ident_src2(repository, repo_key),
        "ACCOUNT": _resolved_account,
        **resolve_task_server_env(runtime_id),
    }
    _pr_sub_scene_id = str(evt.get("_pr_sub_scene_id", "") or "")
    _pr_target_scene_id = ""
    _pr_target_scene_name = ""
    if _pr_sub_scene_id:
        _pr_target_scene_id = str(evt.get("_pr_target_scene_id", "") or "")
        _pr_target_scene_name = str(evt.get("_pr_target_scene_name", "") or "")
        if not evt.get("_pr_target_scene_resolved"):
            _pr_target_scene_id, _pr_target_scene_name = _resolve_pr_target_scene(
                repo_key, evt, _pr_sub_scene_id, qa_skill=skill_name)
            evt["_pr_target_scene_id"] = _pr_target_scene_id
            evt["_pr_target_scene_name"] = _pr_target_scene_name
            evt["_pr_target_scene_resolved"] = True
    _inject_work_branch_env(env_extra, repo_key, issue_id, where="enqueue",
                            scene_id=scene_id,
                            scene_id_override=_pr_sub_scene_id or scene_id,
                            evt=evt)
    _inject_scene_env(env_extra, repo_key, issue_id, agent_type,
                      scene_id_override=(_pr_sub_scene_id or scene_id),
                      target_scene_id=_pr_target_scene_id,
                      target_scene_name=_pr_target_scene_name)
    _persist_event_a2a_baseline_payload(env_extra, evt, seq, repo_key)
    try:
        _payload_in = evt.get("payload") if isinstance(evt.get("payload"), dict) else evt
        _disp_id = (evt.get("dispatch_id") or (_payload_in.get("dispatch_id") if isinstance(_payload_in, dict) else 0))
        if _disp_id:
            env_extra["DISPATCH_ID"] = str(_disp_id)
        _issue_num_in = (evt.get("issue_number") or (_payload_in.get("issue_number") if isinstance(_payload_in, dict) else ""))
        if _issue_num_in:
            env_extra["ORG_ISSUE_NUMBER"] = str(_issue_num_in).lstrip("#")
    except Exception:
        pass
    try:
        _linked_repos = _task_linked_repos(repo_key, issue_id, evt)
        if _linked_repos:
            env_extra["GRAPE_LINKED_REPOS"] = json.dumps(_linked_repos, ensure_ascii=False)
            _inject_linked_repo_tokens(env_extra, env_extra["GRAPE_LINKED_REPOS"])
    except Exception:
        pass
    _evt_ext = evt.get("_env_extra") or {}
    if isinstance(_evt_ext, dict):
        env_extra.update(_evt_ext)
    _skill_origin = str(evt.get("_skill_origin") or "").strip()
    if _skill_origin and not str(env_extra.get("GRAPE_SKILL_ORIGIN") or "").strip():
        env_extra["GRAPE_SKILL_ORIGIN"] = _skill_origin
    try:
        from src.domains.runtime.engine.repogit import workspace_strict_from_payload as _ws_from_evt
        _ws_strict = _ws_from_evt(evt)
        if _ws_strict is not None:
            env_extra["GRAPE_WORKSPACE_STRICT"] = _ws_strict
    except Exception as _ws_e:
        log.debug(f"Pipeline enqueue: workspace_strict resolve failed: {_ws_e}")
    _inject_bot_agent_env(env_extra, repo_key, agent_type)
    _inject_issue_pr_env(env_extra, evt, repo_key, agent_type)
    _validate_dispatch_env_contract(env_extra, evt, repo_key, seq=seq,
                                    agent_type=agent_type)
    _inject_baseline_resolution_env(env_extra, evt, repo_key, issue_id, agent_type,
                                    where="enqueue")

    if (seq > 0 and str(agent_type or "").strip().lower() == "qa"):
        _qa_fold = _qa_review_pipeline_dedupe(repo_key, seq, evt, env_extra)
        if _qa_fold:
            _fold_head = str(_qa_fold.get("reviewed_head_sha") or "")
            _fold_anchor = str(_qa_fold.get("anchor_sha") or "")
            _fold_covered = int(_qa_fold.get("covered_by_seq") or 0)
            _fold_reason = str(_qa_fold.get("reason") or "qa_review_same_head_duplicate")
            try:
                from src.domains.runtime.event_store import update_event_complete
                update_event_complete(
                    int(seq), "cancelled", exit_code=0,
                    result=(f"{_fold_reason}: anchor={_fold_anchor[:12]} "
                            f"covered_by_seq={_fold_covered} "
                            f"reviewed_head={_fold_head[:12]}"))
            except Exception as _fold_e:
                log.warning(f"Pipeline enqueue: mark qa dedupe skipped failed "
                            f"seq={seq}: {_fold_e}")
            log.info(f"Pipeline enqueue: qa review dedupe folded seq={seq} "
                     f"anchor={_fold_anchor[:12]} covered_by_seq={_fold_covered} "
                     f"reviewed_head={_fold_head[:12] or '-'}")
            return ""
    _inject_task_python_env(env_extra, agent_type)
    if _soul_text and not skill_name:
        env_extra["GRAPE_SOUL_NODE"] = "1"
        env_extra["GRAPE_SOUL_HASH"] = soul_pseudo_key(_soul_text)

    try:
        _num = _issue_num_from(issue_id)
        if _num and oc_session_id:
            from src.kernel.repo_key import workspace_repo_dir
            _expected_ws = os.path.join(workspace_repo_dir(repo_key), "issues", _num, agent_type)
            if ws != _expected_ws:
                log.warning(f"Pipeline enqueue: cwd/session mismatch, issue={issue_id} ws={ws} expected={_expected_ws}")
    except Exception:
        pass

    try:
        _pool_tag = agent_type if is_plugin_mode() else ""
        # Issue #5030 / #6190：取键口径统一 type / event_type——从 events 表重建的 evt
        # 只有 event_type 键，单读 type 会让直派/重派的任务行 event_type 落空，进而使
        # DEVOPS_EVENT_TYPE 为空（enqueue_task 内部另有按 event_seq 兜底，两者互补）。
        # Issue #6851：改用统一解析（evt → events 行 → chat 内在来源），把真值同时写进
        # 任务行与 env 快照，使 direct 与 worker 同源——快照带值后即使任务行/回查都落空，
        # 运行侧仍能拿到事件类型，不再反推入口。
        _task_event_type = resolve_dispatch_event_type(evt, seq, agent_type)
        if takeover_placeholder:
            from src.domains.runtime.engine.takeover_window import (
                PLACEHOLDER_EVENT_TYPE, TAKEOVER_PLACEHOLDER_POOL_SOURCE,
            )
            runtime_id = 0
            _pool_agent_type = agent_type
            _pool_tag = agent_type
            pool_engine_ids = placeholder_engine_ids or ""
            pool_engine_source = TAKEOVER_PLACEHOLDER_POOL_SOURCE
            pool_explicit = 1
            _task_event_type = PLACEHOLDER_EVENT_TYPE
        try:
            from src.domains.runtime.engine.service import (
                runtime_execution_kind as _rek,
                get_execution_mode as _gem,
                EXEC_MODE_DIRECT as _EMD,
            )
            if runtime_id and is_plugin_mode() and _gem() == _EMD and _rek(runtime_id) == _EMD:
                log.info(f"Pipeline: direct engine {runtime_id} -> enqueue as broadcast "
                         f"(pool_tag={agent_type}) seq={seq}，交给 local_claimer 认领")
                _pool_agent_type = _pool_agent_type or agent_type
                _pool_tag = _pool_tag or agent_type
                runtime_id = 0
        except Exception as _re:
            log.warning(f"Pipeline: direct-engine broadcast rewrite failed seq={seq}: {_re}")
        if _task_event_type and not takeover_placeholder:
            env_extra["DEVOPS_EVENT_TYPE"] = _task_event_type
        _inject_qa_action_env(env_extra, agent_type, _task_event_type, evt)
        # Issue #6851：任务行与 env 快照同源写入真实事件类型（空值不写空串，交由
        # executor 契约告警），worker/direct 直接从快照读取，无需再反查。接管占位
        # 任务用的是占位事件类型而非真实来源，不写入快照。
        if _task_event_type and not takeover_placeholder:
            env_extra["DEVOPS_EVENT_TYPE"] = _task_event_type
        tid = enqueue_task(
            agent_session_id=session.get("id") or "",
            runtime_id=runtime_id,
            event_seq=seq, issue_id=issue_id,
            repo_key=repo_key, agent_type=agent_type, skill=skill_name,
            prompt=prompt, cwd=ws,
            runtime_session_id=oc_session_id,
            issue_session_id=issue_session_id,
            event_type=_task_event_type,
            account=_resolved_account,
            user_id=user_id,
            repo_gitcode_token="",
            env_extra=env_extra,
            skill_path=skill_path,
            skill_id=skill_id,
            pool_tag=_pool_tag,
            pool_agent_type=_pool_agent_type,
            pool_engine_ids=pool_engine_ids,
            pool_selector=pool_selector,
            pool_engine_source=pool_engine_source or "",
            pool_explicit=pool_explicit,
            allow_user=_scope_degraded_allow_user,
        )
    except TaskEnvInjectBlocked:
        return ""
    except Exception as e:
        _sum = _exc_summary(e)
        log.error(f"Pipeline enqueue: enqueue_task failed for seq={seq} "
                  f"type={_sum['error_type']} module={_sum['module']} "
                  f"frame={_sum['first_frame']}: {_sum['message']}")
        _observe_create_task_failure("enqueue_failed", repo_key, seq, e)
        _fail_event(seq, f"enqueue_task error {_sum['error_type']}: {_sum['message'][:150]}", diag={
            "code": CREATE_TASK_FAILED_CODE, "phase": "dispatch",
            "module": _sum["module"], "first_frame": _sum["first_frame"]})
        return ""
    _mode_tag = "plugin" if is_plugin_mode() else "legacy"
    try:
        _create_task_metrics.observe_success(repo_key)
    except Exception:
        pass
    log.info(f"Pipeline: enqueued task={tid} seq={seq} repo={repo_key} agent={agent_type} engine={runtime_id} issue_session={issue_session_id or '-'} mode={get_execution_mode()} dispatch={_mode_tag} pool_tag={_pool_tag or '-'}")
    if seq:
        try:
            from src.domains.runtime.event_store import record_dispatch_receipt
            from src.domains.runtime.pipeline.dispatch_closure import RECEIPT_DISPATCHED
            record_dispatch_receipt(seq, RECEIPT_DISPATCHED)
        except Exception as _re:
            log.warning(f"Pipeline enqueue: dispatch receipt failed seq={seq}: {_re}")

    return tid or ""


def _resolve_scene_id(repo_key: str, issue_id: str = "") -> str:
    from src.api.session_store import resolve_scene_id
    return resolve_scene_id(repo_key, issue_id)


def _apply_dispatch_declaration_tail(env_extra: dict, *, repo_key: str, issue_id: str,
                                     agent_type: str, scene_id: str, fields) -> None:
    """Issue #6890：在场景注入之后统一执行「声明→注入→校验→审计」。

    部署/模型声明来自场景 custom_fields；组织成对注入按场景归属判定。
    审计记录（仅变量名/状态）并入同一份快照，任务详情无需回查场景即可展示。
    """
    from src.domains.runtime.pipeline.dispatch_env_declaration import (
        append_dispatch_env_audit,
        apply_dispatch_env_declarations,
        apply_org_env,
    )
    try:
        records = apply_dispatch_env_declarations(
            env_extra, repo_key=repo_key, agent_type=agent_type,
            custom_fields=fields)
    except Exception as _de:
        log.warning(f"dispatch env declaration apply failed repo={repo_key or '-'}: {_de}")
        records = []
    org_scoped = False
    org_id = ""
    if scene_id:
        try:
            from src.domains.mgmt.pipeline_config import scene_is_org_scoped
            org_scoped = bool(scene_is_org_scoped(scene_id))
            if org_scoped:
                from src.domains.mgmt.public import get_org_id_by_repo_key
                org_id = get_org_id_by_repo_key(repo_key) or ""
        except Exception as _oe:
            log.warning(f"dispatch env org resolve failed scene={scene_id}: {_oe}")
    try:
        records = list(records) + apply_org_env(
            env_extra, org_scoped=org_scoped, org_id=org_id, issue_number=issue_id)
    except Exception as _oae:
        log.warning(f"dispatch env org apply failed scene={scene_id}: {_oae}")
    append_dispatch_env_audit(env_extra, records)
    # 组装出的 AI_MODELS 携带密钥组件，名字不带敏感后缀，hermes ACP 白名单不会按
    # GRAPE_/REPO_ 前缀放行；登记到注入侧 allow 清单才能到达执行侧。
    if env_extra.get("AI_MODELS"):
        try:
            import json as _allow_json
            from src.kernel.scene_custom_env import CUSTOM_ENV_ALLOW_KEY
            raw = env_extra.get(CUSTOM_ENV_ALLOW_KEY)
            allow = _allow_json.loads(raw) if raw else {}
            if not isinstance(allow, dict):
                allow = {}
            allow["AI_MODELS"] = env_extra["AI_MODELS"]
            env_extra[CUSTOM_ENV_ALLOW_KEY] = _allow_json.dumps(
                allow, ensure_ascii=False)
        except Exception as _ae:
            log.warning(f"dispatch env AI_MODELS allow-list failed scene={scene_id}: {_ae}")


def _inject_qa_action_env(env_extra: dict, agent_type: str = "",
                          event_type: str = "", evt: dict | None = None) -> None:
    if str(agent_type or "").strip().lower() != "qa":
        return
    if str(env_extra.get("RUNTIME_QA_NODE_ACTION") or "").strip():
        return
    from src.domains.runtime.engine.timeout_policy import classify_qa_action
    payload = evt.get("payload") if evt is not None else None
    act = classify_qa_action(event_type, payload if isinstance(payload, dict) else evt)
    if act:
        env_extra["RUNTIME_QA_NODE_ACTION"] = act



def _inject_scene_env(env_extra: dict, repo_key: str, issue_id: str = "",
                      agent_type: str = "", scene_id_override: str = "",
                      target_scene_id: str = "", target_scene_name: str = "") -> None:
    """注入场景相关环境变量：GRAPE_SCENE_ID + 高级选项 custom_fields（Issue #236 直接注入）。

    值不暴露在 prompt 文本里，agent 通过 printenv / os.environ 直接读取。
    - GRAPE_SCENE_ID：当前 Issue 绑定的场景标识；未选定注入空串（不回落 default，agent 判「未判定」）。
    - TARGET_SCENE_ID / TARGET_SCENE（Issue #5984）：PR 订阅派发解析出的「本次回归要验证
      的目标场景」，仅非空时注入；普通 Issue 派发不传这两个参数 → 不注入，语义不变。
    - custom_fields：以自定义变量名（name）直接作为环境变量名注入（如 MY_API_KEY=xxx）。
      注入前做二次冲突/大写校验（兜底存量或旁路数据），冲突项跳过并告警。
      scope 过滤：字段 scope 含 "all" 或含当前 agent_type 才注入；scope 为空/未传
      agent_type 时全量注入（保持现状行为）。
    - scene_id_override（Issue #427）：PR 订阅派发任务的订阅场景。PR 有关联 Issue 时
      issue_id 会解析为真实 Issue 编号，场景被误判为 Issue 场景，订阅场景 custom_fields
      （口令/IP 等）全部丢失；显式传入订阅场景（evt._pr_sub_scene_id）短路 issue_id
      解析。空串/未传 → 回退现有 _resolve_scene_id 逻辑，普通任务零破坏。
    Issue #6007：订阅场景被重建/删除后，override 旧 id 同样会 404。此处先经注册表
    统一入口复核并接续同名替代；无法接续时回退普通 Issue 场景解析，绝不注入旧 id。
    （`reconcile_task_scene_env` 仍跳过 PR 订阅任务：订阅场景语义由订阅配置决定，
    不按 Issue 归属改写，属本 Issue 范围外的显式豁免，见同名回归用例。）
    """
    scene_id = ""
    fields: list = []
    try:
        if scene_id_override:
            try:
                from src.domains.mgmt.pipeline_config import resolve_registered_scene_id
                scene_id = resolve_registered_scene_id(scene_id_override, repo_key) \
                    or _resolve_scene_id(repo_key, issue_id)
            except Exception:
                scene_id = scene_id_override
        else:
            scene_id = _resolve_scene_id(repo_key, issue_id)
        env_extra["GRAPE_SCENE_ID"] = scene_id
        if target_scene_id:
            env_extra["TARGET_SCENE_ID"] = str(target_scene_id)
            if target_scene_name:
                env_extra["TARGET_SCENE"] = str(target_scene_name)
        if not scene_id:
            _apply_dispatch_declaration_tail(
                env_extra, repo_key=repo_key, issue_id=issue_id,
                agent_type=agent_type, scene_id="", fields=[])
            return
        # Issue #2266：组织流水线技能需要 org 上下文（org-intake/org-dispatch 读 ORG_ID）。
        # 成对注入统一在 _apply_dispatch_declaration_tail 的 apply_org_env 单点完成，此处不再
        # 重复解析，否则同一份 ORG_ID/GRAPE_ORG_ID 会被写两次、口径分散。
        from src.kernel.scene_custom_env import (
            audit_custom_field_injection,
            is_upper_name,
            is_reserved_name,
            log_injection_audit,
            normalize_scope,
            normalize_bind_repo,
            companion_repo_name,
            CUSTOM_ENV_ALLOW_KEY,
        )
        from src.api.session_store import get_scene_advanced_options, get_scene_work_branch
        import json as _json
        _declared_wb = get_scene_work_branch(repo_key, scene_id=scene_id)
        if _declared_wb:
            env_extra["GRAPE_WORK_BRANCH"] = _declared_wb
            env_extra.pop("GRAPE_WORK_BRANCH_MISSING", None)
            env_extra.pop("GRAPE_WORK_BRANCH_RESOLVE_FAILED", None)
            if not str(env_extra.get("GRAPE_WORK_BRANCH_SOURCE") or "").strip() or \
                    env_extra.get("GRAPE_WORK_BRANCH_SOURCE") == "payload":
                env_extra["GRAPE_WORK_BRANCH_SOURCE"] = (
                    "scene_override" if scene_id_override else "scene_declared")
            env_extra.pop("GRAPE_WORK_BRANCH_PAYLOAD", None)
        opts = get_scene_advanced_options(repo_key, scene_id)
        if not opts:
            _apply_dispatch_declaration_tail(
                env_extra, repo_key=repo_key, issue_id=issue_id,
                agent_type=agent_type, scene_id=scene_id, fields=[])
            return
        fields = [f for f in (opts.get("custom_fields", []) or []) if f.get("name")]
        _audited_fields = []
        _injected_custom = []
        bound_repos = {}
        for f in fields:
            name = (f.get("name") or "").strip()
            if not name:
                continue
            if not is_upper_name(name) or is_reserved_name(name):
                log.warning(f"scene custom env '{name}' rejected: reserved or not uppercase")
                continue
            scope = normalize_scope(f.get("scope"))
            if agent_type and "all" not in scope and agent_type not in scope:
                continue
            _audited_fields.append(f)
            if name in env_extra:
                continue
            env_extra[name] = str(f.get("value", ""))
            _injected_custom.append(name)
            bind = normalize_bind_repo(f.get("bind_repo") if isinstance(f, dict) else None)
            if bind:
                bound_repos[name] = {"repo": bind, "branch": str(f.get("value", ""))}
                comp = companion_repo_name(name)
                if comp not in env_extra and is_upper_name(comp) and not is_reserved_name(comp):
                    env_extra[comp] = bind
        _audit = audit_custom_field_injection(None, _audited_fields, env_extra)
        log_injection_audit(
            log,
            f"scene custom env injection scene={scene_id} agent={agent_type or '-'}",
            _audit)
        if _injected_custom:
            import json as _allow_json
            try:
                _prev_raw = _allow_json.loads(env_extra.get(CUSTOM_ENV_ALLOW_KEY) or "{}")
            except Exception:
                _prev_raw = {}
            if isinstance(_prev_raw, list):
                _prev_allow = {str(n): env_extra.get(str(n), "")
                               for n in _prev_raw if n}
            elif isinstance(_prev_raw, dict):
                _prev_allow = {str(k): v for k, v in _prev_raw.items() if k}
            else:
                _prev_allow = {}
            _prev_allow.update({str(n): env_extra.get(str(n), "")
                                for n in _injected_custom if n})
            env_extra[CUSTOM_ENV_ALLOW_KEY] = _allow_json.dumps(
                _prev_allow, ensure_ascii=False)
        if bound_repos:
            env_extra["GRAPE_SCENE_REPO_BINDINGS"] = _json.dumps(bound_repos, ensure_ascii=False)
            from src.kernel.repo_key import from_repo_key, to_repo_key as _to_rk
            from src.domains.runtime.engine.repogit import _scene_binding_origin
            _origin = (from_repo_key(_scene_binding_origin(repo_key, "")) or "")
            if _origin:
                _mismatch = [n for n, info in bound_repos.items()
                             if info["repo"].lower() != _origin.lower()]
                if _mismatch:
                    env_extra["GRAPE_SCENE_REPO_BINDING_MISMATCH"] = "1"
                    log.warning(f"scene custom env repo binding mismatch: "
                                f"bound={[bound_repos[n]['repo'] for n in _mismatch]} origin={_origin}")
            tokens = {}
            for n, info in bound_repos.items():
                rk = _to_rk(info["repo"])
                try:
                    from src.kernel.token_service import get_repo_bot_token
                    tok = get_repo_bot_token(rk)
                except Exception as _tok_e:
                    tok = ""
                    log.debug(f"scene custom env token read failed: {_tok_e}")
                if tok:
                    tokens[rk] = tok
            _merge_linked_repo_tokens(env_extra, tokens)
    except Exception as _e:
        log.warning(f"inject scene env failed: {_e}")
        fields = []
    _apply_dispatch_declaration_tail(
        env_extra, repo_key=repo_key, issue_id=issue_id, agent_type=agent_type,
        scene_id=scene_id, fields=fields)


def _merge_linked_repo_tokens(env: dict, tokens: dict) -> None:
    if not tokens:
        return
    import json as _json
    existing = {}
    raw = env.get("GRAPE_LINKED_REPO_TOKENS")
    if raw:
        try:
            existing = _json.loads(raw)
        except Exception:
            existing = {}
    if isinstance(existing, dict):
        existing.update(tokens)
        env["GRAPE_LINKED_REPO_TOKENS"] = _json.dumps(existing, ensure_ascii=False)
    else:
        env["GRAPE_LINKED_REPO_TOKENS"] = _json.dumps(tokens, ensure_ascii=False)


def _inject_linked_repo_tokens(env: dict, linked_repos_json: str) -> None:
    if not linked_repos_json:
        return
    import json as _json
    try:
        linked = _json.loads(linked_repos_json)
    except Exception:
        return
    if not isinstance(linked, list):
        return
    tokens = {}
    for lr in linked:
        rk = (lr or {}).get("repo_key") or "" if isinstance(lr, dict) else ""
        if not rk:
            continue
        try:
            from src.kernel.token_service import get_repo_bot_token
            tok = get_repo_bot_token(rk)
        except Exception as _tok_e:
            tok = ""
            log.debug(f"inject linked repo token read failed {rk}: {_tok_e}")
        if tok:
            tokens[rk] = tok
    _merge_linked_repo_tokens(env, tokens)


def _read_scene_linked_repos(repo_key: str, issue_id: str = "") -> list:
    try:
        scene_id = _resolve_scene_id(repo_key, issue_id)
        if not scene_id:
            return []
        import json as _json
        from src.domains.mgmt import public as _mgmt_public_lr
        row = _mgmt_public_lr.scene_linked_repos_any(scene_id, repo_key)
        if not row:
            return []
        if row[0]:
            try:
                return _json.loads(row[0]) or []
            except Exception:
                pass
        if row[1]:
            try:
                opts = _json.loads(row[1])
                return opts.get("linked_repos", []) or []
            except Exception:
                pass
        return []
    except Exception:
        return []


def _issue_implementation_repo(repo_key: str, issue_id: str) -> dict:
    if not repo_key or not issue_id:
        return {}
    try:
        from src.domains.runtime import public as _rt_public_impl
        card = _rt_public_impl.read_one_any(
            "issue_carried_context_row", (repo_key, issue_id.lstrip("#")))
        if not card or not card[0]:
            return {}
        from src.kernel.carried_repo import parse_implementation_repo
        return parse_implementation_repo(card[0])
    except Exception:
        return {}


def _task_linked_repos(repo_key: str, issue_id: str, evt: dict,
                       context: dict | None = None) -> list:
    linked = list(_read_scene_linked_repos(repo_key, issue_id) or [])
    implementation = _issue_implementation_repo(repo_key, issue_id)
    if implementation:
        linked.append(implementation)
    carried_implementation = _issue_implementation_repo_from_evt(evt)
    if carried_implementation:
        linked = [item for item in linked
                  if item.get("repo_key") != carried_implementation.get("repo_key")]
        linked.append(carried_implementation)
    try:
        from src.domains.runtime.engine.target_repo_dispatch import (
            augment_linked_repos_with_target,
            resolve_dispatch_context,
        )
        _ctx = context if context is not None else resolve_dispatch_context(
            repo_key, issue_id, "",
            carried=carried_implementation or implementation)
        linked = augment_linked_repos_with_target(
            linked, (_ctx or {}).get("target") or {}, repo_key)
    except Exception as _te:
        log.warning(f"target repo augment skipped repo={repo_key} "
                    f"issue={issue_id}: {_te}")
    return linked


def _issue_implementation_repo_from_evt(evt: dict) -> dict:
    from src.kernel.carried_repo import implementation_repo_from_event
    return implementation_repo_from_event(evt)


def build_task_env(repo_key: str, agent_type: str, issue_id: str, runtime_id: int = 0,
                   account: str = "", issue_number: str = "", pr_number: str = "",
                   scene_id_override: str = "", suppress_account_alerts: bool = False,
                   workspace_strict: str = "", event_type: str = "",
                   evt: dict | None = None) -> dict:
    import json as _json
    env = {}
    from src.kernel.repo_key import derive_repo_identity as _derive_env
    from src.kernel.repo_key import from_repo_key as _from_rk_env
    from src.kernel.repo_key import canonicalize_repo_key as _canon_env_rk
    from src.kernel.repo_key import repo_identity_source as _ident_src_env
    try:
        _canon_env_key = _canon_env_rk(repo_key) or repo_key
    except Exception as e:
        log.warning(f"canonicalize repo_key (build_task_env) failed (repo_key={repo_key!r}): {e}")
        _canon_env_key = repo_key
    _full_name, _owner, _repo_name = _derive_env(_from_rk_env(_canon_env_key), _canon_env_key)
    env["REPO_FULL_NAME"] = _full_name or _canon_env_key

    env["REPO_OWNER"] = _owner
    env["REPO_NAME"] = _repo_name
    env["REPO_IDENTITY_SOURCE"] = _ident_src_env("", repo_key)
    env["ACCOUNT"] = _resolve_account_chain(
        [("account", account)], repo_key, issue_number or issue_id,
        event_type="build_task_env", fallback="account->issue_creator",
        extra={"issue_id": issue_id},
        alert=not suppress_account_alerts,
    )
    from src.kernel.prompt_builder import resolve_task_server_env
    env.update(resolve_task_server_env(runtime_id))

    _scene_override = str(scene_id_override or "").strip()
    if not _scene_override and isinstance(evt, dict):
        _scene_override = str(evt.get("_pr_sub_scene_id") or evt.get("scene_id")
                              or evt.get("_scene_id") or "").strip()
    _inject_work_branch_env(env, repo_key, issue_id, where="build_task_env",
                            scene_id_override=_scene_override, evt=evt)
    _inject_scene_env(env, repo_key, issue_id, agent_type,
                      scene_id_override=_scene_override)
    _inject_baseline_resolution_env(env, {}, repo_key, issue_id, agent_type,
                                    where="build_task_env")
    try:
        from src.domains.runtime.engine.target_repo_dispatch import (
            augment_and_inject_target,
            resolve_dispatch_context,
        )
        # Issue #6853：Issue 级实现仓声明（carried_context）也要成为目标落点。
        _tctx = resolve_dispatch_context(
            repo_key, issue_id, "", carried=_issue_implementation_repo(repo_key, issue_id))
        _linked = _task_linked_repos(repo_key, issue_id, {}, _tctx)
        _tres = augment_and_inject_target(
            repo_key, issue_id, agent_type, env, _linked, "", _tctx)
        _linked = _tres.get("linked_repos") or _linked
        if _linked:
            env["GRAPE_LINKED_REPOS"] = _json.dumps(_linked, ensure_ascii=False)
            _inject_linked_repo_tokens(env, env["GRAPE_LINKED_REPOS"])
    except Exception:
        pass
    try:
        from src.domains.runtime.engine.repogit import normalize_workspace_strict
        _ws_strict = normalize_workspace_strict(workspace_strict)
        if _ws_strict is not None:
            env["GRAPE_WORKSPACE_STRICT"] = _ws_strict
    except Exception as _ws_e:
        log.debug(f"build_task_env: workspace_strict normalize failed: {_ws_e}")
    _inject_bot_agent_env(env, repo_key, agent_type)
    if str(event_type or "").strip().lower() not in ("a2a_event", "cross_scene_handoff"):
        _inject_qa_action_env(env, agent_type, event_type)
    _in = str(issue_number or "").lstrip("#")
    if is_native_issue_ident(_in):
        env["ISSUE_NUMBER"] = _in
    fill_issue_id_env(env, repo_key, _in, issue_id, where="build_task_env")
    _pn = str(pr_number or "").lstrip("#")
    if _pn.isdigit():
        env["PR_NUMBER"] = _pn
    _et = str(event_type or "").strip()
    if _et:
        env["DEVOPS_EVENT_TYPE"] = _et
    _inject_task_python_env(env, agent_type)
    return env


def get_prompt_context(repo_key: str) -> str:
    summary = get_issue_summary(repo_key)
    if not summary:
        return ""
    return f"\n\n[Event History]\n{summary}\n"


def _direct_repull_skill(skill_dir: str, skill_name: str, *,
                         evidence: dict, materialize_result: dict) -> dict:
    from src.domains.runtime.engine.skill_materialize import (
        build_repull_fetch, repull_registered_skill)
    from src.domains.runtime.storage import get_skill_zip_bytes
    evidence = evidence or {}
    _out = repull_registered_skill(
        skill_dir, skill_name,
        skill_id=int(evidence.get("skill_id") or 0),
        scope=str(evidence.get("scope") or ""),
        fetch_zip=build_repull_fetch(obs_key=str(evidence.get("obs_key") or ""),
                                     fetch_key=get_skill_zip_bytes),
        source_dir=str(evidence.get("source_dir") or ""),
        meta=materialize_result if isinstance(materialize_result, dict) else {},
        stage="direct")
    log.warning(f"direct skill re-pull {skill_name}: status={_out.get('status')} "
                f"source={_out.get('source') or '-'} attempts={_out.get('attempts')} "
                f"cause={_out.get('cause') or '-'} "
                f"detail={(_out.get('detail') or '-')[:200]}")
    return _out


def _materialize_direct_workdir(ws: str, repo_key: str, agent_type: str, skill_name: str,
                                evt: dict, issue_id: str, prompt: str,
                                engine_name: str = "") -> str:
    _issue = issue_id or evt.get("issue_id", "") or (evt.get("payload") or {}).get("issue_number", "") or ""

    proj_dir = os.path.join(ws, ".project-info")
    know_dir = os.path.join(ws, ".knowledge")
    org_dir = os.path.join(ws, ".org-context")
    try:
        from src.domains.runtime.engine.service import collect_knowledge_files
        _collected = collect_knowledge_files(repo_key, agent_type=agent_type, issue_id=_issue)
        for rel, meta in (_collected.get("project_info") or {}).items():
            if rel == ".metadata.json":
                continue
            _dest = os.path.join(proj_dir, rel)
            try:
                os.makedirs(os.path.dirname(_dest), exist_ok=True)
                _content = meta.get("content", "") if isinstance(meta, dict) else str(meta)
                with open(_dest, "w", encoding="utf-8") as f:
                    f.write(_content)
            except Exception:
                pass
        prompt = prompt.replace("{{PROJECT_INFO_DIR}}", proj_dir)
        for rel, meta in (_collected.get("knowledge") or {}).items():
            _is_org = str(rel).startswith("org-context/")
            _dest = os.path.join(org_dir, str(rel)[len("org-context/"):]) if _is_org \
                else os.path.join(know_dir, rel)
            try:
                os.makedirs(os.path.dirname(_dest), exist_ok=True)
                _content = meta.get("content", "") if isinstance(meta, dict) else str(meta)
                with open(_dest, "w", encoding="utf-8") as f:
                    f.write(_content)
            except Exception:
                pass
        prompt = prompt.replace("{{KNOWLEDGE_DIR}}", know_dir)
        prompt = prompt.replace("{{ORG_CONTEXT_DIR}}", org_dir)
    except Exception as e:
        log.warning(f"direct knowledge materialize failed for {repo_key}: {e}")

    att_dir = os.path.join(ws, "attachments")
    try:
        from src.domains.runtime.engine.attachment_materialize import (
            apply_attachment_prompt, materialize_attachments, parse_attachments,
        )
        _atts = parse_attachments(evt.get("attachments"))
        if to_role(agent_type) not in CONTEXT_CONSUMERS:
            _atts = []
        if not _atts:
            from src.domains.runtime.issues_center import collect_task_attachments
            _atts = collect_task_attachments(repo_key, _issue, agent_type)
        if _atts:
            _att_res = materialize_attachments(_atts, att_dir)
            if _att_res.get("degraded"):
                log.warning(f"direct attachments degraded: "
                            f"{[d.get('filename') for d in _att_res['degraded']]}")
        prompt, _att_missing = apply_attachment_prompt(
            prompt, att_dir, _atts,
            log_prefix="direct attachment prompt self-check")
        if _att_missing:
            log.warning(f"direct attachment path self-check missing: {_att_missing}")
    except Exception as e:
        log.warning(f"direct attachment materialize failed for {repo_key}: {e}")

    skill_dir = os.path.join(ws, ".skills")
    # Issue #7035：与 worker/云沙箱共用同一落盘裁决——工位若本身是 git 工作树且该
    # 目录会被跟踪，则改道运行时旁路目录，后续所有写入与 {{SKILL_DIR}} 都用它。
    # 裁决失败已在 resolve_skill_dir 内降级为原目标并记 WARNING。
    from src.domains.runtime.agents.materializer.skill_dir_guard import resolve_skill_dir
    skill_dir = resolve_skill_dir(skill_dir, repo_dir=ws, log_tag="direct")
    from src.domains.runtime.engine.skill_materialize import (
        SKILL_CONSISTENCY_KEY,
        emit_cli_card_pointer,
        is_soul_only_task,
        verify_skill_execution_consistency,
    )
    if is_soul_only_task(skill_name, evt=evt):
        try:
            prompt = emit_cli_card_pointer(prompt, skill_dir, agent_type)
            prompt = prompt.replace("{{SKILL_DIR}}", skill_dir)
            evt[SKILL_CONSISTENCY_KEY] = verify_skill_execution_consistency(
                "", skill_dir)
        except Exception as e:
            log.warning(f"soul-only cli reference materialize failed: {e}")
        return prompt
    try:
        _primary_meta = {}

        def _skill_primary():
            _skill_local = ""
            from src.domains.mgmt.public import get_skill_by_id, get_skill_path
            _skill_id = evt.get("_skill_id") or 0
            if _skill_id:
                _sk = get_skill_by_id(_skill_id)
                if _sk:
                    _primary_meta["skill_id"] = int(_skill_id)
                    _primary_meta["scope"] = _sk.get("scope") or ""
                    _okey = _sk.get("file_path") or ""
                    if _okey:
                        _primary_meta["obs_key"] = str(_okey)
                        from src.domains.runtime.storage import get_skill_zip_bytes
                        _zip = get_skill_zip_bytes(_okey)
                        if _zip:
                            return ("zip", _zip)
                        return ("none", f"skill zip unavailable: {_okey}")
                    _full = get_skill_path(_skill_id)
                    if _full and os.path.exists(_full):
                        _skill_local = os.path.dirname(_full)
                        _primary_meta["source_dir"] = _skill_local
            else:
                _okey_bridge = evt.get("_skill_obs_key") or ""
                if _okey_bridge:
                    _primary_meta["obs_key"] = str(_okey_bridge)
                    from src.domains.runtime.storage import get_skill_zip_bytes
                    _zip = get_skill_zip_bytes(_okey_bridge)
                    if _zip:
                        return ("zip", _zip)
                    return ("none", f"skill zip unavailable: {_okey_bridge}")
                from src.kernel.config import resolve_official_skill_path as _resolve_skill_path
                _real_skill_md = _resolve_skill_path(skill_name or "")
                if _real_skill_md:
                    _primary_meta["scope"] = "official"
                if not _real_skill_md:
                    _sp = evt.get("_skill_path", "") or ""
                    if _sp and os.path.isfile(_sp):
                        _real_skill_md = _sp
                    elif _sp and os.path.isfile(os.path.join(_sp, "SKILL.md")):
                        _real_skill_md = os.path.join(_sp, "SKILL.md")
                if _real_skill_md:
                    _skill_local = os.path.dirname(_real_skill_md)
            if _skill_local and skill_name and os.path.isdir(_skill_local):
                return ("dir", _skill_local)
            return ("none", f"skill source not found for {skill_name}")

        if skill_name:
            from src.domains.runtime.engine.skill_materialize import (
                materialize_skill_with_fallback, write_skill_fallback)

            def _agent_type_checker_resolver(at):
                try:
                    from src.domains.mgmt.public import (
                        resolve_official_checker_skill, get_skill_path)
                    _fb = resolve_official_checker_skill(at)
                    if not _fb:
                        return None
                    _p = get_skill_path(_fb.get("id")) or _fb.get("skill_path") or ""
                    _d = os.path.dirname(_p) if _p and os.path.isfile(_p) else ""
                    if not _d:
                        return None
                    return {"skill_name": _fb.get("skill_name"),
                            "skill_id": _fb.get("id") or 0, "skill_dir": _d}
                except Exception:
                    return None

            _mat = materialize_skill_with_fallback(
                skill_dir, skill_name, _skill_primary,
                agent_type=agent_type, agent_type_fallback=_agent_type_checker_resolver,
                scope=lambda: _primary_meta.get("scope") or "",
                skill_type=agent_type, skill_id=lambda: _primary_meta.get("skill_id") or 0)
            evt["_skill_materialize"] = _mat
            if _mat.get("status") == "degraded":
                _rp = _direct_repull_skill(skill_dir=skill_dir, skill_name=skill_name,
                                           evidence=_primary_meta,
                                           materialize_result=_mat)
                evt["_skill_repull"] = _rp
                if _rp.get("status") == "ok":
                    _mat = dict(_mat)
                    _mat.update({"status": "recovered",
                                 "detail": f"re-pulled from registry ({_rp.get('source')})",
                                 "repull": {k: _rp.get(k) for k in
                                            ("source", "attempts", "cause")}})
                    evt["_skill_materialize"] = _mat
            if _mat.get("status") in ("fallback", "degraded"):
                _id_hint = ""
                if _mat.get("skill_id"):
                    _id_hint = (f" (fallback checker: "
                                f"`grape skills detail --skill_id {_mat.get('skill_id')}`)")
                from src.domains.runtime.engine.skill_materialize import skill_recovery_hint_text
                _note = (f"\n\n[Skill Materialization Notice] DEVOPS_SKILLS_DIR={skill_dir} "
                         f"({_mat.get('status')}): {_mat.get('detail')}.{_id_hint} "
                         f"If skill files under this path are missing, recover the full "
                         f"skill package using the steps below. "
                         f"{skill_recovery_hint_text(skill_name, skill_dir)}")
                prompt += _note
                log.warning(f"direct skill materialize {skill_name}: {_mat.get('status')} "
                            f"({_mat.get('detail')})")
                if _mat.get("status") == "degraded":
                    write_skill_fallback(skill_dir, skill_name,
                                         _mat.get("detail", ""), stage="direct")
            else:
                log.info(f"direct skill materialize {skill_name}: ok")
            if _mat.get("status") in ("ok", "fallback"):
                prompt = emit_cli_card_pointer(
                    prompt, skill_dir, agent_type,
                    skill_name=_mat.get("skill_name") or skill_name)
        elif str(evt.get("_soul") or "").strip():
            log.info(f"soul_node_skip_materialize agent={agent_type} "
                     f"scene={evt.get('_pr_sub_scene_id') or evt.get('scene_id') or '-'} "
                     f"reason=node has soul but no skill")
        prompt = prompt.replace("{{SKILL_DIR}}", skill_dir)
        _extra_dirs: list[str] = []
        try:
            from src.domains.runtime.engine.agent import _backend_for_engine
            from src.domains.runtime.engine.os_adapter import engine_skill_dirs as _esd
            _extra_dirs = _esd(_backend_for_engine(engine_name))
        except Exception as _ede:
            log.warning(f"direct skill consistency: engine skill dirs resolve "
                        f"failed for engine '{engine_name}': {_ede}")
        try:
            from src.domains.runtime.engine.skill_materialize import (
                verify_skill_execution_consistency, SKILL_CONSISTENCY_KEY,
                apply_repull_verdict)
            _mat = evt.get("_skill_materialize") or {}
            _mat_fb = None
            if (isinstance(_mat, dict) and _mat.get("status") == "fallback"
                    and _mat.get("skill_name")):
                _mat_fb = {"skill_name": _mat["skill_name"],
                           "skill_id": _mat.get("skill_id") or 0}
            _sv = verify_skill_execution_consistency(
                skill_name or "", skill_dir, skill_fallback=_mat_fb,
                extra_scan_dirs=_extra_dirs,
                skill_origin=str(evt.get("_skill_origin") or ""))
            _sv = apply_repull_verdict(_sv, evt.get("_skill_repull"))
            evt[SKILL_CONSISTENCY_KEY] = _sv
            from src.domains.runtime.engine.task_log_stream import (
                build_skill_source_message)
            log.info(f"direct skill consistency [Agent:{agent_type}|repo:{repo_key}]: "
                     + str((build_skill_source_message(
                         _sv.get("bound", ""), _sv.get("actual", ""),
                         _sv.get("source", ""), ok=_sv.get("ok", True),
                         reason=_sv.get("reason", ""),
                         source_info=(_mat or {}).get("source") or None,
                         drift=(_mat or {}).get("drift") or None).get("data") or {}
                     ).get("text") or ""))
        except Exception as _sc_e:
            log.warning(f"direct skill consistency verify failed: {_sc_e}")
    except Exception as e:
        log.warning(f"direct skill materialize failed for {skill_name}: {e}")
        evt["_skill_materialize"] = {"status": "degraded", "detail": str(e), "skill_dir": ""}

    return prompt


def _submit_direct_linked_prs(env_extra: dict, repo_key: str, issue_id: str,
                              repo_gitcode_token: str = "", task_id: str = ""):
    import json as _json
    import os as _os
    import subprocess as _sp
    from src.domains.runtime.engine import repogit
    from src.kernel.config import log as _log

    repogit.clear_baseline_push_cache()
    _linked_wt_json = env_extra.get("GRAPE_LINKED_WORKTREES", "")
    if not _linked_wt_json:
        return
    try:
        _wts = _json.loads(_linked_wt_json)
    except Exception:
        return
    if not _wts or not isinstance(_wts, list):
        return

    _issue_num = repogit.issue_num_from(issue_id)
    if not _issue_num:
        _log.warning("direct linked PR: cannot determine issue_num, skip")
        return

    _wt_branch = f"feat/issue-{_issue_num}"
    _bot_name = env_extra.get("BOT_USERNAME") or "grape_bot"
    _results = []

    for wt in _wts:
        if not isinstance(wt, dict):
            continue
        _rk = wt.get("repo_key") or ""
        _wt_dir = wt.get("dir") or ""
        _base_branch = wt.get("branch") or "main"
        if not _rk or not _wt_dir or not _os.path.isdir(_wt_dir):
            _log.warning(f"direct linked PR: skip invalid worktree: rk={_rk} dir={_wt_dir}")
            continue

        from src.domains.runtime.engine.repogit import ensure_feature_branch
        ensure_feature_branch(_wt_dir, _wt_branch, _base_branch, logger=_log)

        try:
            _sp.run(["git", "-C", _wt_dir, "config", "user.name", _bot_name],
                    capture_output=True, text=True, timeout=10)
            _sp.run(["git", "-C", _wt_dir, "config", "user.email",
                     f"{_bot_name}@noreply.git.com"],
                    capture_output=True, text=True, timeout=10)

            _stage = repogit.stage_linked_worktree_changes(
                _wt_dir, session_token=env_extra.get("GRAPE_SESSION_TOKEN", ""))
            if not _stage.get("ok"):
                _why = _stage.get("reason") or "stage_failed"
                _log.warning(f"direct linked PR: staging blocked for {_rk}: {_why} "
                             f"hits={_stage.get('hits') or []} "
                             f"error={_stage.get('error') or ''}")
                _results.append({"repo_key": _rk, "status": "failed",
                                 "reason": f"credential/staging guard: {_why}"})
                continue
            _has_staged = _stage["has_staged"]

            _r_ahead = _sp.run(
                ["git", "-C", _wt_dir, "rev-list", "--count",
                 f"origin/{_base_branch}..HEAD"],
                capture_output=True, text=True, timeout=15)
            _ahead = 0
            if _r_ahead.returncode == 0:
                try:
                    _ahead = int((_r_ahead.stdout or "0").strip() or "0")
                except ValueError:
                    _ahead = 0
            else:
                _ahead = 1

            if not _has_staged and _ahead == 0:
                _detail = ("staged only platform assets: "
                           + ", ".join(_stage["assets"][:5])) if _stage["assets"] else "no changes"
                _log.info(f"direct linked PR: no-change skip in {_rk} ({_detail})")
                _results.append({"repo_key": _rk, "status": "skipped", "reason": "no changes"})
                continue

            if _has_staged:
                _msg = f"feat: #{_issue_num} linked repo changes"
                _r_commit = _sp.run(["git", "-C", _wt_dir, "commit", "-m", _msg],
                                    capture_output=True, text=True, timeout=60)
                if _r_commit.returncode != 0:
                    _log.warning(f"direct linked PR: commit failed {_rk}: {(_r_commit.stderr or '')[:200]}")
                    _results.append({"repo_key": _rk, "status": "failed", "reason": "commit failed"})
                    continue

            from src.kernel.repo import Repo
            _linked_token = Repo(_rk).bot_token
            if not _linked_token:
                _log.warning(f"direct linked PR: no token for {_rk}, skip push")
                _results.append({"repo_key": _rk, "status": "failed", "reason": "no token (expired or not configured)"})
                continue
            from src.domains.runtime.engine import branch_guard
            with branch_guard.branch_lease(_rk, _wt_branch) as _lease:
                if not _lease.get("ok"):
                    _why = _lease.get("reason") or "branch_locked"
                    _log.warning(f"direct linked PR: branch lease rejected "
                                 f"{_rk}:{_wt_branch}: {_why}")
                    _results.append({"repo_key": _rk, "status": "failed",
                                     "reason": f"branch lease: {_why}"})
                    continue
                _r_push = branch_guard.guarded_push(
                    _rk, _wt_branch, _wt_dir, token=_linked_token,
                    requested_branch=_base_branch)
            if not _r_push.get("ok"):
                _err = _r_push.get("message") or "git push failed"
                _log.warning(f"direct linked PR: push failed {_rk}: {_err}")
                from src.domains.runtime.engine.repo_archive_watch import (
                    build_push_failure_entry)
                _entry = build_push_failure_entry(
                    _rk, _r_push, _err, evidence=f"linked-pr push {_wt_branch}",
                    warn=_log.warning)
                _results.append(_entry)
                continue

            from src.domains.runtime.vcs.api_client import create_pr_for_repo
            _pr_title = f"feat: #{_issue_num} linked repo ({_rk})"
            _pr_body = (f"跨仓库需求开发 PR（Issue #{_issue_num}）\n\n"
                        f"由 coding agent 自动提交，关联主仓库 {repo_key}。\n\n"
                        f"Closes #{_issue_num}")
            _pr_result = create_pr_for_repo(
                repo_key=_rk, token=_linked_token,
                title=_pr_title, head=_wt_branch, base=_base_branch,
                body=_pr_body, origin_task=task_id)
            if isinstance(_pr_result, dict) and "error" not in _pr_result:
                _pr_num = _pr_result.get("number") or ""
                _pr_url = _pr_result.get("html_url") or ""
                _log.info(f"direct linked PR: created #{_pr_num} for {_rk}: {_pr_url}")
                _results.append({"repo_key": _rk, "status": "created",
                                 "pr_number": _pr_num, "pr_url": _pr_url})
            else:
                _err = _pr_result.get("error", "unknown") if isinstance(_pr_result, dict) else "unknown"
                _log.warning(f"direct linked PR: create_pr failed {_rk}: {_err}")
                _results.append({"repo_key": _rk, "status": "failed", "reason": f"PR create: {_err}"})
        except Exception as e:
            _log.warning(f"direct linked PR: error for {_rk}: {e}")
            _results.append({"repo_key": _rk, "status": "error", "reason": str(e)[:200]})

    _created = [r for r in _results if r.get("status") == "created"]
    _skipped = [r for r in _results if r.get("status") == "skipped"]
    _failed = [r for r in _results if r.get("status") in ("failed", "error")]
    _log.info(f"direct linked PR summary: {len(_created)} created, {len(_skipped)} skipped, {len(_failed)} failed")


def _cleanup_direct_workdir(repo_key: str, agent_type: str, issue_id: str = "",
                            task_id: str = "", pr_number: str = ""):
    try:
        ws = get_agent_workdir(repo_key, agent_type, issue_id or "", pr_number)
        import shutil as _shutil
        # 运行中任务仍引用该工位（含共享 cwd/后继会话）→ 保留 .skills 等物化目录。
        from src.domains.runtime.engine.cleanup import drop_task_materialized_dirs
        _mat_kept = drop_task_materialized_dirs(ws, exclude_task_id=task_id or "")
        if _mat_kept:
            return
        from src.domains.runtime.engine import repogit
        _num = repogit.issue_num_from(issue_id or "")
        _pr = _numeric_value(pr_number)
        if _num:
            _token = ""
            try:
                from src.kernel.repo import Repo
                _token = Repo(repo_key).bot_token
            except Exception:
                pass
            repogit.remove_issue_worktree_if_pushed(repo_key, agent_type, _num,
                                                    token=_token, task_id=task_id,
                                                    pr_number=_pr)
            if agent_type == "coding":
                try:
                    _linked_repos = _read_scene_linked_repos(repo_key, issue_id)
                    for lr in (_linked_repos or []):
                        if not isinstance(lr, dict):
                            continue
                        _lrk = lr.get("repo_key") or ""
                        if _lrk:
                            repogit.remove_issue_worktree_if_pushed(
                                _lrk, "coding", _num, token=_token, task_id=task_id,
                                pr_number=_pr)
                except Exception as _le:
                    log.warning(f"direct linked worktree cleanup failed: {_le}")
        elif _pr:
            _token = ""
            try:
                from src.kernel.repo import Repo
                _token = Repo(repo_key).bot_token
            except Exception:
                pass
            repogit.cleanup_pr_worktree(repo_key, agent_type, _pr,
                                        token=_token, task_id=task_id,
                                        reason="direct_terminal")
        if os.path.isdir(ws) and not os.listdir(ws):
            _shutil.rmtree(ws, ignore_errors=True)
    except Exception as e:
        log.warning(f"direct workdir cleanup failed for {repo_key}/{agent_type}: {e}")


def _extract_deploy_url(result_text: str) -> str:
    text = (result_text or "").strip()
    if not text:
        return ""
    url = ""
    try:
        _parsed = json.loads(text)
        if isinstance(_parsed, dict):
            for _key in ("artifacts", "issue_summary"):
                _val = _parsed.get(_key)
                _candidates = [str(x) for x in _val] if isinstance(_val, list) else ([_val] if isinstance(_val, str) else [])
                for _cand in _candidates:
                    _m = re.search(r"deploy_url:\s*(https?://\S+)", _cand)
                    if _m:
                        url = _m.group(1)
                        break
                if url:
                    break
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    if not url:
        _urls = re.findall(r'https?://[^\s"\'\)\]，。]+', text)
        if _urls:
            url = _urls[0]
    url = (url or "").strip().rstrip('.,;')
    if not url or not url.lower().startswith(("http://", "https://")) or len(url) > 512:
        return ""
    return url


def register_sre_deploy_url(repo_key: str, result_text: str) -> str:
    url = _extract_deploy_url(result_text)
    if not url:
        return ""
    from src.kernel.domain_read import mgmt_lib as _mgmt_lib_sru
    _mg_sru = _mgmt_lib_sru(foreign_only=True)
    if _mg_sru is not None:
        try:
            import hashlib as _hl_sru
            from src.kernel import cross_write as _xw_sru
            _out_sru: dict = {}

            def _apply_sru() -> None:
                _out_sru["changed"] = _mg_sru.set_repo_fields(repo_key, {"deploy_url": url})

            _key_sru = _xw_sru.unique_key(
                f"repo-deploy-url:{repo_key}:"
                f"{_hl_sru.sha1(url.encode('utf-8')).hexdigest()[:12]}")
            _res_sru = _xw_sru.submit(
                "mgmt", "repo_field_update", _key_sru,
                {"repo_key": repo_key, "fields": {"deploy_url": url}}, _apply_sru)
            if _res_sru.get("status") == "failed":
                log.warning(f"SRE deploy_url register queued for retry: {_res_sru.get('error')}")
                return ""
            if int(_out_sru.get("changed") or 0) > 0:
                log.info(f"SRE deploy_url auto-registered: {url} for {repo_key}")
                return url
            return ""
        except Exception as _e:
            log.warning(f"SRE deploy_url register via lib failed, fallback to owner primitive: {_e}")
    try:
        from src.domains.mgmt import public as _mgmt_public_sru
        if _mgmt_public_sru.set_repo_deploy_url_any(url, repo_key) > 0:
            log.info(f"SRE deploy_url auto-registered: {url} for {repo_key}")
            return url
    except Exception as _e:
        log.warning(f"SRE deploy_url extraction failed: {_e}")
    return ""


def register_scene_deploy_url(repo_key: str, issue_id: str, result_text: str) -> str:
    scene_id = ""
    try:
        from src.api.session_store import get_issue_scene
        scene_id, _ = get_issue_scene(repo_key, issue_id)
    except Exception as _e:
        log.warning(f"scene deploy_url register: resolve issue scene failed: {_e}")
        return ""
    if not scene_id:
        return ""
    url = _extract_deploy_url(result_text)
    if not url:
        return ""
    from src.kernel.domain_read import mgmt_lib as _mgmt_lib_sdu
    _mg_sdu = _mgmt_lib_sdu(foreign_only=True)
    if _mg_sdu is not None:
        try:
            import hashlib as _hl_sdu
            from src.kernel import cross_write as _xw_sdu
            _out_sdu: dict = {}

            def _apply_sdu() -> None:
                _out_sdu["changed"] = _mg_sdu.set_scene_deploy_url(
                    url, scene_id=scene_id, repo_key=repo_key, require_active=True)

            _key_sdu = _xw_sdu.unique_key(
                f"scene-deploy-url:{scene_id}:{repo_key}:"
                f"{_hl_sdu.sha1(url.encode('utf-8')).hexdigest()[:12]}")
            _res_sdu = _xw_sdu.submit(
                "mgmt", "scene_deploy_url", _key_sdu,
                {"url": url, "scene_id": scene_id, "repo_key": repo_key}, _apply_sdu)
            if _res_sdu.get("status") == "failed":
                log.warning(f"scene deploy_url register queued for retry: {_res_sdu.get('error')}")
                return ""
            if int(_out_sdu.get("changed") or 0) > 0:
                log.info(f"scene deploy_url auto-registered: {url} for scene {scene_id} ({repo_key})")
                return url
            return ""
        except Exception as _e:
            log.warning(f"scene deploy_url register via lib failed, fallback to owner primitive: {_e}")
    try:
        from src.domains.mgmt import public as _mgmt_public_sdu
        if _mgmt_public_sdu.set_scene_deploy_url_any(url, scene_id, repo_key) > 0:
            log.info(f"scene deploy_url auto-registered: {url} for scene {scene_id} ({repo_key})")
            return url
    except Exception as _e:
        log.warning(f"scene deploy_url register failed: {_e}")
    return ""


_ERROR_TEXT_PATTERNS = (
    "model not found", "model_not_found", "traceback (most recent call last)",
    "econnrefused", "etimedout", "rate limit", "quota exceeded",
    "sockettimeout", "upstream", "bad gateway", "service unavailable",
)
_RESULT_POST_POLICY_WARNED = False


def _looks_like_error_text(text: str) -> bool:
    t = text or ""
    lower = t.lower()
    if re.search(r"http\s*[45]\d\d", t, re.IGNORECASE):
        return True
    if any(p in lower for p in _ERROR_TEXT_PATTERNS):
        return True
    if t.lstrip().startswith("\u274c"):
        return True
    if "exit_code=" in lower:
        return True
    if "http 401" in lower or "http 403" in lower:
        return True
    return False


def _result_post_policy() -> str:
    global _RESULT_POST_POLICY_WARNED
    raw = (os.environ.get("GRAPE_RESULT_POST_POLICY") or "").strip().lower()
    if raw in ("strict", "clean", "off"):
        return raw
    if raw and not _RESULT_POST_POLICY_WARNED:
        log.warning(f"invalid GRAPE_RESULT_POST_POLICY={raw!r}, fallback to strict")
        _RESULT_POST_POLICY_WARNED = True
    return "strict"


def _parse_task_errors(raw):
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return [str(raw)]
    if isinstance(parsed, list):
        return parsed
    return [parsed]


def _locate_task_errors_row(c, task_id, seq, repo_key, issue_ident):
    if task_id:
        c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
        row = c.fetchone()
        if row:
            return ("id", task_id, _parse_task_errors(row[0]))
    elif seq is not None:
        c.execute(
            "SELECT errors FROM agent_tasks WHERE event_seq=? "
            "ORDER BY created_at DESC LIMIT 1", (seq,))
        row = c.fetchone()
        if row:
            return ("event_seq", seq, _parse_task_errors(row[0]))
    else:
        _issue_num = str(issue_ident or "").lstrip("#")
        c.execute(
            "SELECT id, errors FROM agent_tasks WHERE repo_key=? AND "
            "(issue_id=? OR issue_id=? OR issue_id LIKE ?) "
            "ORDER BY created_at DESC LIMIT 1",
            (repo_key or "", str(issue_ident or ""), _issue_num, f"%{_issue_num}%"))
        row = c.fetchone()
        if row:
            return ("id", row[0], _parse_task_errors(row[1]))
    return ("", None, None)


def _record_post_suppressed(task_id, seq, repo_key, issue_number, agent_type, reason, raw_text):
    try:
        _rec = {
            "error_code": "RESULT_POST_SUPPRESSED",
            "policy": _result_post_policy(),
            "reason": reason,
            "agent_type": agent_type or "",
            "issue_number": str(issue_number or ""),
            "raw_text": (raw_text or "")[:500],
            "at": datetime.now(timezone.utc).isoformat(),
        }
        _idem_key = (raw_text or "")[:200]
        _where_col = ""
        _where_val = None
        _existing = None
        with db_lock:
            c = _rt_db.cursor()
            _where_col, _where_val, _existing = _locate_task_errors_row(
                c, task_id, seq, repo_key, issue_number)
            if _where_col and _existing is not None:
                for e in _existing:
                    if (isinstance(e, dict) and e.get("error_code") == "RESULT_POST_SUPPRESSED"
                            and (e.get("raw_text") or "")[:200] == _idem_key
                            and str(e.get("issue_number") or "") == _rec["issue_number"]):
                        return
                _existing = [e for e in _existing if str(e).strip()]
                _existing.append(_rec)
                if len(_existing) > 5:
                    _existing = _existing[:1] + _existing[1:][-4:]
                c.execute(f"UPDATE agent_tasks SET errors=? WHERE {_where_col}=?",
                          (json.dumps(_existing, ensure_ascii=False), _where_val))
                _rt_db.commit()
                return
        log.warning(f"record_post_suppressed: no task row for {repo_key}#{issue_number}")
    except Exception as e:
        log.warning(f"record_post_suppressed failed: {e}")


def _append_task_error_record(record, task_id, seq, repo_key, issue_ident, idem_key) -> bool:
    if not task_id and seq is None:
        return False
    try:
        with db_lock:
            c = _rt_db.cursor()
            _col, _val, _existing = _locate_task_errors_row(c, task_id, seq, repo_key, issue_ident)
            if not _col or _existing is None:
                log.warning(f"task_error_record: no task row for {repo_key}#{issue_ident} "
                            f"({record.get('error_code')})")
                return False
            for e in _existing:
                if (isinstance(e, dict) and e.get("error_code") == record["error_code"]
                        and str(e.get("idem_key") or "") == str(idem_key or "")):
                    return False
            _rec = dict(record)
            _rec["idem_key"] = str(idem_key or "")
            _existing = [e for e in _existing if str(e).strip()]
            _existing.append(_rec)
            if len(_existing) > 5:
                _existing = _existing[:1] + _existing[1:][-4:]
            c.execute(f"UPDATE agent_tasks SET errors=? WHERE {_col}=?",
                      (json.dumps(_existing, ensure_ascii=False), _val))
            _rt_db.commit()
            return True
    except Exception as e:
        log.warning(f"task_error_record failed ({record.get('error_code')}): {e}")
        return False


def _record_result_comment_skipped(reason, repo_key, issue_ident, agent_type, task_id, seq):
    _rk = repo_key or ""
    _ident = str(issue_ident or "")
    _reason = _comment_metrics.observe_skipped(reason, _rk)
    log.warning(f"RESULT_COMMENT_SKIPPED reason={_reason} ident={_ident} repo={_rk} "
                f"task_id={task_id or '-'} seq={seq if seq is not None else '-'} "
                f"agent={agent_type or '-'}")
    _append_task_error_record(
        {"error_code": "RESULT_COMMENT_SKIPPED", "reason": _reason,
         "issue_ident": _ident, "repo_key": _rk, "agent_type": agent_type or "",
         "at": datetime.now(timezone.utc).isoformat()},
        task_id, seq, _rk, _ident, idem_key=f"skip:{_reason}:{_ident}")


def _record_result_card_fallback(conclusion, repo_key, issue_ident, agent_type, task_id, seq,
                                 reason="no_deliverable_issue_number", detail="",
                                 event_seq=None):
    _rk = repo_key or ""
    _ident = str(issue_ident or "")
    _event_seq = event_seq if event_seq not in (None, "") else seq
    log.warning(f"RESULT_CARD_FALLBACK ident={_ident} repo={_rk} task_id={task_id or '-'} "
                f"reason={reason} agent={agent_type or '-'}")
    _rec = {"error_code": "RESULT_CARD_FALLBACK", "reason": reason,
            "issue_ident": _ident, "repo_key": _rk, "agent_type": agent_type or "",
            "conclusion": (conclusion or "")[:500],
            "at": datetime.now(timezone.utc).isoformat()}
    if detail:
        _rec["detail"] = str(detail)[:500]
    if _event_seq not in (None, ""):
        _rec["event_seq"] = _event_seq
        try:
            from src.domains.runtime.handoff_guard import event_detail_url
            _url = event_detail_url({"event_seq": _event_seq, "repo_key": _rk})
            if _url:
                _rec["event_url"] = _url
        except Exception as _ue:
            log.debug(f"RESULT_CARD_FALLBACK event_url skipped: {_ue}")
    _append_task_error_record(
        _rec, task_id, seq, _rk, _ident,
        idem_key=f"fallback:{reason}:{_ident}:{_event_seq or ''}")


def _task_real_issue_number(task_id, seq, repo_key) -> str:
    _evt_seq = 0
    _row = None
    try:
        with db_lock:
            c = _rt_db.cursor()
            if task_id:
                c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
                _trow = c.fetchone()
                if _trow and _trow[0]:
                    _evt_seq = int(_trow[0])
            elif seq is not None:
                c.execute("SELECT event_seq FROM agent_tasks WHERE event_seq=? "
                          "ORDER BY created_at DESC LIMIT 1", (seq,))
                _trow = c.fetchone()
                if _trow and _trow[0]:
                    _evt_seq = int(_trow[0])
            if not _evt_seq and seq is not None:
                _evt_seq = int(seq)
            if not _evt_seq:
                return ""
            c = db.cursor()
            c.execute("SELECT issue_id, payload FROM events WHERE seq=?", (_evt_seq,))
            _row = c.fetchone()
    except Exception as e:
        log.warning(f"resolve real issue number failed (task={task_id} seq={seq}): {e}")
        return ""
    if not _row:
        return ""
    _cands = [_row[0]]
    try:
        _pl = json.loads(_row[1] or "{}")
    except (json.JSONDecodeError, TypeError):
        _pl = {}
    if isinstance(_pl, dict):
        _cands.append(_pl.get("issue_number"))
        _issue = _pl.get("issue")
        if isinstance(_issue, dict):
            _cands.append(_issue.get("number"))
        _cands.append(_pl.get("number"))
    _provider = _provider_of_repo_key(repo_key)
    for _cand in _cands:
        _ident = deliverable_comment_ident(_cand, _provider)
        if _ident:
            return _ident
    return ""


def _attach_test_evidence_section(text: str, parsed, agent_type: str) -> str:
    if not isinstance(parsed, dict) or not parsed.get("test_evidence"):
        return text
    try:
        from src.domains.runtime.engine.test_evidence import (
            merge_report_section, render_report_section,
        )
    except Exception as _e:
        log.debug(f"test evidence section unavailable: {_e}")
        return text
    audience = "qa" if str(agent_type or "").lower().startswith("qa") else "pr"
    section = render_report_section(
        parsed.get("test_evidence"),
        audience=audience,
        counterpart=parsed.get("counterpart_test_evidence"),
    )
    return merge_report_section(text, section)


def _apply_agent_result_policy(result_text: str, structured_conclusion: str, plain_text: str,
                               task_id, seq, repo_key, issue_number, agent_type):
    _policy = _result_post_policy()
    if _policy == "off":
        return structured_conclusion or (plain_text or "")[:3000]
    if _policy == "strict" and not structured_conclusion:
        _record_post_suppressed(task_id, seq, repo_key, issue_number, agent_type,
                                "strict_no_conclusion", result_text)
        log.info(f"Exec agent: suppress result comment by policy=strict (no structured conclusion) "
                 f"({repo_key}#{issue_number})")
        return ""
    if _policy == "clean" and not structured_conclusion and _looks_like_error_text(plain_text):
        _record_post_suppressed(task_id, seq, repo_key, issue_number, agent_type,
                                "clean_error_text", result_text)
        log.info(f"Exec agent: suppress result comment by policy=clean (error text) "
                 f"({repo_key}#{issue_number})")
        return ""
    return structured_conclusion or (plain_text or "")[:3000]


_AGENT_SYNC_ACK_MARKER = "<!-- grape-sync:ack:"


def _iso_ts(raw) -> "float | None":
    if not raw:
        return None
    try:
        _dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if _dt.tzinfo is None:
            _dt = _dt.replace(tzinfo=timezone.utc)
        return _dt.timestamp()
    except Exception:
        return None


def _task_started_ts(task_id) -> "float | None":
    if not task_id:
        return None
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT started_at FROM agent_tasks WHERE id=?", (task_id,))
            _row = c.fetchone()
        return _iso_ts(_row[0]) if _row else None
    except Exception:
        return None


def _agent_already_posted_comment(comment, agent_type: str, task_start_ts=None) -> bool:
    _body = ((comment.get("body") if isinstance(comment, dict) else comment) or "").lower()
    if not _body:
        return False
    if agent_type and agent_type.lower() in _body and "agent]" in _body:
        return True
    if _AGENT_SYNC_ACK_MARKER in _body:
        _ts = _iso_ts(comment.get("created_at") or comment.get("createdAt")) \
            if isinstance(comment, dict) else None
        return _ts is not None and task_start_ts is not None and _ts >= task_start_ts
    return False


def _report_slot_key_for_event(repo_key: str, seq) -> str:
    try:
        _seq = int(seq or 0)
    except (TypeError, ValueError):
        _seq = 0
    if not (repo_key and _seq):
        return ""
    try:
        from src.domains.runtime.event_store import find_event_by_seq
        ev = find_event_by_seq(repo_key, _seq) or {}
        raw = ev.get("payload")
        if isinstance(raw, str):
            payload = json.loads(raw or "{}")
        else:
            payload = raw or {}
        if not isinstance(payload, dict):
            return ""
        from src.domains.runtime.a2a_event_dispatch_dedupe import (
            DISPATCH_KEY_PAYLOAD_FIELD)
        return str(payload.get(DISPATCH_KEY_PAYLOAD_FIELD) or "").strip()
    except Exception as _e:
        log.debug(f"report slot key resolve failed seq={seq}: {_e}")
        return ""


def _begin_report_slot(comment: str, repo_key: str, seq, scope: str, number) -> tuple:
    _key = _report_slot_key_for_event(repo_key, seq)
    if not _key:
        return comment, {}
    try:
        from src.domains.runtime.report_slot_merge import (
            attach_report_marker, claim_report_slot,
        )
        _kind, _info = claim_report_slot(
            repo_key, _key, comment_scope=scope, target_number=number)
        if _kind == "published":
            return comment, {"key": _key, "skip": True, "info": _info or {}}
        if _kind == "in_progress":
            return comment, {"key": _key, "busy": True, "info": _info or {}}
        if _kind != "claimed":
            return comment, {}
        return attach_report_marker(comment, _key), {"key": _key, "claimed": True}
    except Exception as _e:
        log.warning(f"report slot precheck failed seq={seq}: {_e}")
        return comment, {}


def _bind_report_slot_from_resp(repo_key: str, slot: dict, resp, scope: str, number) -> None:
    if not isinstance(slot, dict) or not slot.get("claimed"):
        return
    try:
        from src.kernel.outbound_ledger import extract_content_id
        from src.domains.runtime.report_slot_merge import bind_report_slot
        _cid = extract_content_id(resp, "issue_comment") if isinstance(resp, dict) else ""
        if _cid:
            bind_report_slot(repo_key, slot.get("key", ""), _cid,
                             comment_scope=scope, target_number=number)
    except Exception as _e:
        log.warning(f"report slot bind failed key={slot.get('key')}: {_e}")


def _release_report_slot_for(repo_key: str, slot: dict) -> None:
    if not isinstance(slot, dict) or not slot.get("claimed"):
        return
    try:
        from src.domains.runtime.report_slot_merge import release_report_slot
        release_report_slot(repo_key, slot.get("key", ""))
    except Exception as _e:
        log.debug(f"report slot release failed key={slot.get('key')}: {_e}")


def _post_result_to_issue(repository: str, issue_number, result_text: str, bot_token: str, agent_type: str,
                          repo_key: str = "", *, agent_result: bool = False, task_id: str = "", seq=None):
    if not repository or not issue_number or not bot_token:
        return
    try:
        import json as _json
        _parsed = _json.loads(result_text)
        if isinstance(_parsed, dict) and _parsed.get("scene_id") and _parsed.get("reason") and not _parsed.get("conclusion"):
            log.info(f"Skip posting scene recommendation result to issue {issue_number}")
            return
    except Exception:
        pass
    _conclusion = ""
    _parsed_out = None
    try:
        from src.domains.runtime.event_store import parse_agent_output_json
        _parsed_out = parse_agent_output_json(result_text)
        _parsed = _parsed_out
        if _parsed and _parsed.get("conclusion"):
            _conclusion = _parsed["conclusion"]
    except Exception:
        pass
    _structured_conclusion = _conclusion
    _plain_text = ""
    if not _conclusion:
        _stripped = (result_text or "").replace("<!-- grape-auto-comment -->", "").strip()
        if _stripped and not _stripped.startswith("{") and not _stripped.startswith("["):
            _plain_text = _stripped
            _conclusion = _stripped[:3000]
        else:
            if agent_result and (result_text or "").strip():
                _record_post_suppressed(task_id, seq, repo_key, issue_number, agent_type,
                                        "no_conclusion", result_text)
            log.info(f"Exec agent: skip system comment, no conclusion or valid text to post to {repository}/issues/{issue_number}")
            return
    _rk = repo_key or repository
    _deliver_ident = deliverable_comment_ident(issue_number, _provider_of_repo_key(_rk))
    if not _deliver_ident:
        _real_num = _task_real_issue_number(task_id, seq, _rk)
        if _real_num:
            log.info(f"Exec agent: resolved real issue number {_real_num} for ident "
                     f"'{issue_number}' ({_rk}); posting to the real issue")
            _deliver_ident = _real_num
    if not _deliver_ident:
        _record_result_comment_skipped("non_numeric_ident", _rk, issue_number, agent_type,
                                       task_id, seq)
        _record_result_card_fallback(_conclusion, _rk, issue_number, agent_type, task_id, seq)
        return False
    if agent_result:
        _conclusion = _apply_agent_result_policy(
            result_text, _structured_conclusion, _plain_text,
            task_id, seq, repo_key, issue_number, agent_type)
        if not _conclusion:
            return False

    _report_slot = {}
    try:
        _existing = _list_issue_comments_card(repo_key, repository, _deliver_ident, bot_token)
        _task_start_ts = _task_started_ts(task_id)
        for _c in _existing:
            if _agent_already_posted_comment(_c, agent_type, _task_start_ts):
                log.info(f"Exec agent: skip system comment, agent already posted to {repository}/issues/{_deliver_ident}")
                _comment_metrics.observe_delivered(_rk)
                return True
        _comment = f"[{agent_type.upper()} Agent] {_conclusion}"
        _comment = _attach_test_evidence_section(_comment, _parsed_out, agent_type)
        _comment += "\n<!-- grape-auto-comment -->"
        _comment, _report_slot = _begin_report_slot(
            _comment, _rk, seq, "issues", _deliver_ident)
        if _report_slot.get("skip"):
            log.info(f"Exec agent: report slot already published, skip duplicate "
                     f"comment to {repository}/issues/{_deliver_ident}")
            _comment_metrics.observe_delivered(_rk)
            return True
        if _report_slot.get("busy"):
            log.info(f"Exec agent: report slot publishing in progress, skip duplicate "
                     f"comment to {repository}/issues/{_deliver_ident}")
            return False
        _posted = _post_issue_comment_ledgered(
            repository, _deliver_ident, _comment, bot_token, repo_key=repo_key,
            on_posted=(lambda _r: _bind_report_slot_from_resp(
                _rk, _report_slot, _r, "issues", _deliver_ident))
            if _report_slot.get("claimed") else None)
        if not _posted:
            _release_report_slot_for(_rk, _report_slot)
            _record_result_card_fallback(_conclusion, _rk, issue_number, agent_type, task_id, seq)
            return False
        _comment_metrics.observe_delivered(_rk)
        log.info(f"Exec agent: posted system comment (agent did not post) to {repository}/issues/{_deliver_ident}")
        return True
    except Exception as e:
        log.warning(f"Exec agent: failed to post result comment: {e}")
        try:
            _release_report_slot_for(_rk, _report_slot or {})
        except Exception:
            pass
        _fail = _comment_metrics.observe_failure(
            _comment_metrics.classify_failure(e), _rk)
        if _fail["alert"]:
            log.error(f"RESULT_COMMENT_ALERT consecutive={_fail['consecutive']} "
                      f"threshold={_fail['threshold']} reason={_fail['reason']} repo={_rk} "
                      f"ident={issue_number} task_id={task_id or '-'} detail={e}")
        _fb_reason = "post_failed"
        try:
            from src.kernel.account_security import is_account_security_blocked
            if is_account_security_blocked(None, str(e)):
                _fb_reason = "account_security_blocked"
        except Exception:
            pass
        _record_result_card_fallback(
            _conclusion, _rk, issue_number, agent_type, task_id, seq,
            reason=_fb_reason, detail=str(e)[:500], event_seq=seq)
        return False


def _post_subtask_completion_to_parent(repository: str, sub_issue_num: str, parent_issue_num: str,
                                        result_text: str, bot_token: str, repo_key: str = ""):
    try:
        from src.domains.runtime.event_store import parse_agent_output_json
        _out = parse_agent_output_json(result_text)
        _summary = (_out.get("conclusion", "") if _out else "") or result_text[:200]
        _comment = f"### \u5b50\u4efb\u52a1 #{sub_issue_num} \u5df2\u5b8c\u6210\n\n{_summary}\n\n---\n\u5b50\u4efb\u52a1\u6d41\u6c34\u7ebf\u5df2\u5168\u90e8\u5b8c\u6210\u3002"
        _comment += "\n<!-- grape-auto-comment -->"
        _post_issue_comment_ledgered(repository, parent_issue_num, _comment, bot_token,
                                      repo_key=repo_key)
        log.info(f"Subtask #{sub_issue_num} completion posted to parent #{parent_issue_num}")
    except Exception as e:
        log.warning(f"Post subtask completion failed: {e}")


def _post_all_subtasks_done(repository: str, parent_issue_num: str, subtasks: list, bot_token: str,
                            repo_key: str = ""):
    try:
        _lines = [f"### \u5168\u90e8\u5b50\u4efb\u52a1\u5df2\u5b8c\u6210\n"]
        for s in subtasks:
            _sid = s.get("issue_id", "?")
            _stage = s.get("stage", "?")
            _status = "\u2705" if _stage == "done" else "\u274c"
            _lines.append(f"- {_status} {_sid} ({_stage})")
        _lines.append(f"\n\u7236\u4efb\u52a1 #{parent_issue_num} \u7684\u6240\u6709\u5b50\u4efb\u52a1\u5df2\u5b8c\u6210\u3002")
        _comment = "\n".join(_lines)
        _comment += "\n<!-- grape-auto-comment -->"
        _post_issue_comment_ledgered(repository, parent_issue_num, _comment, bot_token,
                                      repo_key=repo_key)
        log.info(f"All subtasks done summary posted to parent #{parent_issue_num}")
    except Exception as e:
        log.warning(f"Post all subtasks done failed: {e}")


def _post_result_to_issue_from_exec_done(repository, issue_id, result_text, repo_gitcode_token,
                                         agent_type, repo_key, task_id, seq, evt):
    _issue_num = _issue_num_from(issue_id)
    if not (_issue_num and repo_gitcode_token):
        return
    try:
        _post_result_to_issue(repository, _issue_num, result_text, repo_gitcode_token, agent_type, repo_key,
                              agent_result=False, task_id=task_id, seq=seq)
    except Exception as _pe:
        log.warning(f"Exec agent: post result to issue failed: {_pe}")
        if task_id:
            try:
                with db_lock:
                    c = _rt_db.cursor()
                    c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
                    _row = c.fetchone()
                    _errs = []
                    if _row and _row[0]:
                        try:
                            _errs = json.loads(_row[0])
                            if not isinstance(_errs, list):
                                _errs = [str(_row[0])]
                        except (json.JSONDecodeError, TypeError):
                            _errs = [str(_row[0])]
                    _has_rpf = any(isinstance(e, dict) and e.get("error_code") == "RESULT_POST_FAILED" for e in _errs)
                    if not _has_rpf:
                        _errs.append({"error_code": "RESULT_POST_FAILED", "message": "result posted but issue comment failed"})
                        _errs = _errs[:1] + _errs[1:][-4:] if len(_errs) > 5 else _errs
                        c.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (json.dumps(_errs), task_id))
                        _rt_db.commit()
            except Exception as _swallow_e:
                log.warning(f"_post_result_to_issue_from_exec_done: swallowed exception: {_swallow_e}")
                _record_swallowed("event_pipeline._post_result_to_issue_from_exec_done")


def _post_result_to_pr(repository: str, pr_number: str, result_text: str, bot_token: str,
                        agent_type: str, repo_key: str = "", *, agent_result: bool = False,
                        task_id: str = "", seq=None):
    if not repository or not pr_number:
        return
    _rk = repo_key or repository
    try:
        from src.kernel.token_service import get_bot_identity_token
        _bot_tok_pr = get_bot_identity_token(_rk) or ""
        if _bot_tok_pr:
            bot_token = _bot_tok_pr
    except Exception as _e:
        log.debug(f"PR 回帖 bot 身份解析失败 ({_rk}): {_e}")
    if not bot_token:
        return
    _conclusion = ""
    _parsed_out = None
    try:
        from src.domains.runtime.event_store import parse_agent_output_json
        _parsed_out = parse_agent_output_json(result_text)
        _parsed = _parsed_out
        if _parsed and _parsed.get("conclusion"):
            _conclusion = _parsed["conclusion"]
    except Exception:
        pass
    _structured_conclusion = _conclusion
    _plain_text = ""
    if not _conclusion:
        _stripped = (result_text or "").replace("<!-- grape-auto-comment -->", "").strip()
        if _stripped and not _stripped.startswith("{") and not _stripped.startswith("["):
            _plain_text = _stripped
            _conclusion = _stripped[:3000]
        else:
            if agent_result and (result_text or "").strip():
                _record_post_suppressed(task_id, seq, repo_key, pr_number, agent_type,
                                        "no_conclusion", result_text)
            log.info(f"Exec agent: skip PR comment, no conclusion to post to {repository}/pulls/{pr_number}")
            return
    if agent_result:
        _conclusion = _apply_agent_result_policy(
            result_text, _structured_conclusion, _plain_text,
            task_id, seq, repo_key, pr_number, agent_type)
        if not _conclusion:
            return
    _comment = f"[{agent_type.upper()} Agent] {_conclusion}"
    _comment = _attach_test_evidence_section(_comment, _parsed_out, agent_type)
    _comment += "\n<!-- grape-auto-comment -->"
    _comment = separate_bare_url_description(_comment)
    _comment, _report_slot = _begin_report_slot(
        _comment, _rk, seq, "pulls", pr_number)
    if _report_slot.get("skip"):
        log.info(f"Exec agent: report slot already published, skip duplicate "
                 f"comment to {repository}/pulls/{pr_number}")
        return True
    if _report_slot.get("busy"):
        log.info(f"Exec agent: report slot publishing in progress, skip duplicate "
                 f"comment to {repository}/pulls/{pr_number}")
        return False
    try:
        from src.domains.runtime.vcs.api_client import create_client
        _c = create_client(_rk, bot_token)
        _card = _c._platform_card()
        if _card is not None and _card.api_auth == "query_token":
            _path = f"/repos/{_c.owner}/{_c.repo}/pulls/{pr_number}/comments"
        elif _card is not None and _card.dialect == "gitlab":
            _path = (f"/projects/{_c._project_path}/merge_requests/{pr_number}/notes")
        else:
            _path = f"/repos/{_c.owner}/{_c.repo}/issues/{pr_number}/comments"
        _resp = _c._request("POST", _path, {"body": _comment})
        try:
            _ledger_record_comment(_provider_of_repo_key(_rk),
                                   repo_key, repository, pr_number, _comment,
                                   _resp if isinstance(_resp, dict) else {})
        except Exception as _le:
            log.warning(f"outbound_ledger record (_post_result_to_pr) failed: {_le}")
        _bind_report_slot_from_resp(_rk, _report_slot,
                                    _resp if isinstance(_resp, dict) else {},
                                    "pulls", pr_number)
        log.info(f"PR-sub: posted result comment to {repository}/pulls/{pr_number}")
    except Exception as e:
        _code754 = getattr(e, "code", None)
        _eurl754 = getattr(e, "url", "") or str(e)
        if _code754 == 405 and "/pulls/" in _eurl754 and "gitcode.com" in _eurl754:
            try:
                from src.domains.runtime.vcs.api_client import create_client as _cc754
                from src.domains.runtime.vcs.issue_ref_filter import (
                    unique_linked_issue,
                )
                _c754 = _cc754(repo_key or repository, bot_token)
                _detail754 = _c754.get_pr(int(pr_number))
                _linked754 = unique_linked_issue(
                    _detail754 if isinstance(_detail754, dict) else {})
                if _linked754 is None:
                    log.warning(f"PR-sub: 405 fallback aborted — PR #{pr_number} has no "
                                f"unambiguous linked Issue; refusing to write to "
                                f"the same-number Issue")
                    _release_report_slot_for(_rk, _report_slot)
                    return
                _resp = _c754._request("POST",
                    f"/repos/{_c754.owner}/{_c754.repo}/issues/{_linked754}/comments",
                    {"body": _comment})
                try:
                    _ledger_record_comment(_provider_of_repo_key(repo_key or repository),
                                           repo_key, repository, _linked754, _comment,
                                           _resp if isinstance(_resp, dict) else {})
                except Exception as _le:
                    log.warning(f"outbound_ledger record (_post_result_to_pr 405-fallback) failed: {_le}")
                _bind_report_slot_from_resp(_rk, _report_slot,
                                            _resp if isinstance(_resp, dict) else {},
                                            "issues", _linked754)
                log.info(f"PR-sub: posted result comment via issue-channel fallback to "
                         f"{repository}/issues/{_linked754} (pr={pr_number}, Issue #6615)")
                return
            except Exception as e2:
                log.warning(f"PR-sub: post result comment failed (405 fallback also failed): {e2}")
                _release_report_slot_for(_rk, _report_slot)
                return
        _release_report_slot_for(_rk, _report_slot)
        log.warning(f"PR-sub: post result comment failed: {e}")


def _sync_issue_comments_to_conversation(repo_key: str, issue_number, bot_token: str,
                                         agent_type: str = "", repository: str = ""):
    import re
    try:
        from src.kernel.repo_key import to_repo_key
        from src.kernel.session_manager import db as _db, db_lock as _dl, add_message as _am, get_messages as _get_msgs
    except Exception:
        return

    rk = to_repo_key(repo_key)

    try:
        with _dl:
            c = _rt_db.cursor()
            c.execute("SELECT conversation_id FROM issue WHERE repo_key=? AND issue_number=? AND conversation_id!='' LIMIT 1",
                      (rk, issue_number))
            row = c.fetchone()
        if not row or not row[0]:
            return
        conv_id = row[0]
    except Exception as e:
        log.warning(f"Sync issue comments: find conversation failed: {e}")
        return

    comments = []
    try:
        if not repository:
            from src.kernel.repo_key import from_repo_key
            repository = from_repo_key(rk)
        comments = _list_issue_comments_card(rk, repository, str(issue_number), bot_token)
    except Exception as e:
        log.warning(f"Sync issue comments: fetch from VCS failed: {e}")
        return

    if not comments:
        return

    try:
        existing_msgs = _get_msgs(conv_id, limit=100)
    except Exception:
        existing_msgs = []
    existing_sigs = set()
    _agent_tag_re = re.compile(r'\[([A-Za-z_]+)\s+Agent\]', re.IGNORECASE)
    _auto_comment_marker = "<!-- grape-auto-comment -->"
    for m in existing_msgs:
        content = m.get("content", "")
        content = content.replace(_auto_comment_marker, "").rstrip()
        sig = _agent_tag_re.sub("", content).strip()[:80].lower()
        existing_sigs.add(sig)

    synced = 0
    for cm in comments:
        body = cm.get("body", "")
        if not body:
            continue
        body = body.replace(_auto_comment_marker, "").rstrip()
        tag_match = _agent_tag_re.search(body)
        if not tag_match:
            continue
        if agent_type:
            if tag_match.group(1).upper() != agent_type.upper():
                continue
        sig = _agent_tag_re.sub("", body).strip()[:80].lower()
        if sig in existing_sigs:
            continue
        try:
            _am(conv_id, "agent", body[:4000])
            synced += 1
        except Exception:
            pass

    if synced > 0:
        log.info(f"Sync issue comments: synced {synced} comments to conversation {conv_id} (issue #{issue_number})")


def _redispatch_vod_after_recommend(repo_key: str, issue_id: str, vod_skill: str,
                                     evt: dict, runtime_id: int) -> "str | None":
    from src.kernel.config import GRAPE_BOT_OPENED_FULL_PIPELINE as _bot_full_pipeline
    if evt.get("_bot_opened") and not _bot_full_pipeline:
        log.info(f"智能推荐完成: bot-opened issue {issue_id}, scene-only, skip redispatch (Issue #565, "
                 f"GRAPE_BOT_OPENED_FULL_PIPELINE=0)")
        return None
    if evt.get("_bot_opened"):
        log.info(f"智能推荐完成: bot-opened issue {issue_id}, full pipeline enabled "
                 f"(GRAPE_BOT_OPENED_FULL_PIPELINE=1), redispatch entry role")
    from src.domains.runtime.event_store import append_event
    from src.domains.runtime.engine.engine_select import pick_engine, engine_name
    from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode

    from src.api.session_store import get_issue_scene
    _scene_id, _scene_uid = get_issue_scene(repo_key, issue_id)
    _scene_id = _scene_id or "default"
    if not _scene_uid:
        from src.domains.runtime.engine.engine_select import _repo_user_id
        _scene_uid = _repo_user_id(repo_key, issue_creator=evt.get("actor", ""))
    _entry_role, _entry_node = _scene_entry_role_node(repo_key, evt, scene_id=_scene_id)
    _role = _entry_role or "vod"
    _entry_skill = str((_entry_node or {}).get("skill") or "").strip() or vod_skill

    _title = ""
    _issue_num = str(issue_id).lstrip("#")
    try:
        from src.domains.runtime.issues_center import _get_issue_title
        _title = _get_issue_title(repo_key, native_issue_number(_issue_num)) or ""
    except Exception:
        pass
    if not _title:
        _title = f"{_role} redispatch: {_entry_skill}"

    _a2a_actor = _a2a_actor_for(evt, issue_id, repo_key)
    _redispatch_wb = ""
    try:
        from src.api.session_store import get_scene_work_branch as _gswb_red
        _redispatch_wb = str(_gswb_red(repo_key, scene_id=_scene_id) or "").strip()
    except Exception:
        _redispatch_wb = ""
    _redispatch_payload = {"repository": evt.get("repository", ""), "issue_number": _issue_num,
                           "account": _a2a_actor,
                           "source_scene_id": _scene_id,
                           "context": "智能推荐完成，重派执行完整工作流"}
    if _redispatch_wb:
        _redispatch_payload["work_branch"] = _redispatch_wb
    seq = append_event(
        repo_key=repo_key,
        event_type="a2a_event",
        title=_title,
        issue_id=issue_id,
        source="a2a",
        agent_type=_role,
        actor=_a2a_actor,
        summary=f"智能推荐完成 → {_role.upper()} ({_entry_skill})",
        payload=_redispatch_payload,
        status="pending",
        entity_type="issue",
        skill=_entry_skill,
    )
    log.info(f"智能推荐重派: event created, seq={seq}, role={_role}")

    from src.domains.mgmt.public import resolve_skill_dispatch
    from src.domains.mgmt.user.db import SkillDispatchBindingError
    _node_sid = int((_entry_node or {}).get("skill_id") or 0) or resolve_scene_node_skill_id(
        repo_key, _role, scene_id=_scene_id, user_id=_scene_uid)
    try:
        _res = resolve_skill_dispatch(_entry_skill, _node_sid, repo_key=repo_key,
                                      user_id=_scene_uid, scene_id=_scene_id,
                                      node_tag=_role, agent_type=_role,
                                      allow_user=False)
    except SkillDispatchBindingError as _be:
        _fail_event(seq, str(_be), diag={"code": _be.error_code,
                                        "phase": "dispatch",
                                        "target_stage": _role})
        return None
    skill_id = int(_res.get("skill_id") or 0)
    skill_path = _res.get("skill_path") or _entry_skill

    try:
        from src.domains.runtime.event_store import merge_event_payload
        merge_event_payload(seq, {
            "skill_source": _res.get("skill_source") or "",
            "skill_degrade_reason": _res.get("degrade_reason") or "",
        })
    except Exception as _e:
        log.warning(f"智能推荐重派: land skill dispatch payload failed seq={seq}: {_e}")

    evt_copy = dict(evt)
    evt_copy["repo_key"] = repo_key
    evt_copy["_skill_path"] = skill_path
    evt_copy["issue_id"] = issue_id

    engine_id = pick_engine(repo_key, _role, fallback_runtime_id=runtime_id or 0,
                            scene_id=_scene_id, user_id=_scene_uid)
    if engine_id is None:
        log.warning(f"智能推荐重派: no engine available, skip")
        _fail_event(seq, "无可用引擎（engine_unavailable）")
        return None

    _be = engine_name(engine_id) or "opencode"

    _pool_eids = ""
    _pool_sel_role = ""
    _pool_src_role = ""
    _pool_exp_role = None
    if is_plugin_mode():
        _gm3, _gp3, _gf3 = _scene_pool_gate(_scene_id, _role, repo_key=repo_key, user_id=_scene_uid)
        if _gf3:
            _fail_event(seq, _gf3)
            return None
        _pool_eids = _gp3["pool_engine_ids"]
        _pool_sel_role = _gp3["pool_selector"] if _gm3 == "selector" else ""
        from src.domains.runtime.engine.engine_select import POOL_SOURCE_SCENE_MISSING as _PSM_ROLE
        _pool_src_role = _gp3.get("pool_engine_source", "")
        if _pool_src_role == _PSM_ROLE:
            _land_scene_missing_payload(seq, repo_key, _scene_id, _role)
        if _pool_eids is None:
            _fail_scene_all_offline(seq, _scene_id, _role, "智能推荐重派", repo_key=repo_key)
            return None
        if _gm3 == "pool":
            _pool_exp_role = _gp3.get("pool_explicit", 0)
    _enqueue_pipeline_task(repo_key, seq, _role, _be, _entry_skill, evt_copy,
                           skill_id, skill_path, engine_id, issue_id,
                           pool_engine_ids=_pool_eids, user_id=_scene_uid,
                           is_scene_recommend=False, pool_selector=_pool_sel_role,
                           pool_engine_source=_pool_src_role,
                           scene_id=_scene_id, pool_explicit=_pool_exp_role)
    log.info(f"智能推荐重派: enqueued {_role} task, seq={seq}, skill={_entry_skill}")
    return _role


def _notify_scene_precheck_failure(repo_key: str, issue_id: str, problems: list,
                                   trace_id: str = "") -> None:
    num = _issue_num_from(issue_id)
    if not num:
        return
    lines = ["场景可用性预校验未通过，已跳过流水线启动（Issue 已正常创建，无需重复建单）。", ""]
    for p in (problems or [])[:8]:
        node = p.get("node_tag") or "-"
        code = p.get("reason_code") or ""
        msg = p.get("message") or ""
        suggestion = p.get("suggestion") or ""
        lines.append(f"- 节点 `{node}`：{msg}（reason_code: {code}）")
        if suggestion:
            lines.append(f"  - 建议：{suggestion}")
    if trace_id:
        lines.append("")
        lines.append(f"trace_id: {trace_id}")
    lines.append("")
    lines.append("修复场景配置或启动引擎后重新触发即可。")
    body = "\n".join(lines)
    try:
        from src.kernel.repo_key import split_owner_repo
        from src.kernel.token_service import get_repo_bot_token
        owner, rname = split_owner_repo(repo_key)
        token = get_repo_bot_token(repo_key) or ""
        if not token:
            log.warning(f"scene_precheck notify: no bot token for {repo_key}, skip comment")
            return
        _post_issue_comment_ledgered(f"{owner}/{rname}", num, body, token,
                                     repo_key=repo_key)
        log.info(f"scene_precheck notify: posted reason comment to {repo_key}#{num}")
    except Exception as e:
        log.warning(f"scene_precheck notify: comment failed for {repo_key}#{num}: {e}")

_PR_EXISTS_TTL = 60.0

_PR_EXISTS_CACHE: dict = {}
_PR_EXISTS_MAX = 128

def _pr_number_exists(repo_key: str, pr_num: str) -> bool:
    if not repo_key or not str(pr_num or "").isdigit():
        return True
    key = (repo_key, str(pr_num))
    now = time.time()
    cached = _PR_EXISTS_CACHE.get(key)
    if cached and now - cached[0] < _PR_EXISTS_TTL:
        return cached[1]
    exists = True
    try:
        from src.domains.mgmt.public import get_gitcode_token
        from src.domains.runtime.vcs.api_client import create_client
        token = get_gitcode_token(repo_key=repo_key) or ""
        if token:
            resp = create_client(repo_key, token).get_pr(int(pr_num))
            if not isinstance(resp, dict) or not resp:
                exists = False
            elif "error" in resp:
                err = str(resp.get("error") or "").lower()
                exists = not any(m in err for m in ("404", "not found", "不存在"))
    except Exception as e:
        log.info(f"Pipeline env: PR #{pr_num} existence check skipped ({e})")
        exists = True
    if len(_PR_EXISTS_CACHE) >= _PR_EXISTS_MAX:
        for _k in list(_PR_EXISTS_CACHE.keys())[:_PR_EXISTS_MAX // 2]:
            _PR_EXISTS_CACHE.pop(_k, None)
    _PR_EXISTS_CACHE[key] = (now, exists)
    return exists

_PR_ENTITY_EVENT_TYPES = set(PR_EVENT_TYPES)

_PR_OBJECT_ATTR_KEYS = ("source_branch", "target_branch", "merge_status")

_NOTE_HOOK_EVENT_TYPES = {"note_hook_pr", "pr_comment"}

def _noteable_type(payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    obj_attrs = payload.get("object_attributes")
    if not isinstance(obj_attrs, dict):
        return ""
    return str(obj_attrs.get("noteable_type") or "").strip().lower()

def _is_pr_entity_event(event_type: str, payload: dict) -> bool:
    noteable = _noteable_type(payload)
    if noteable == "issue":
        return False
    et = str(event_type or "").strip().lower()
    if et in _PR_ENTITY_EVENT_TYPES:
        return True
    if et.startswith(("pull_request", "merge_request", "pr_")):
        return True
    if not isinstance(payload, dict):
        return False
    if isinstance(payload.get("pull_request"), dict) or isinstance(payload.get("merge_request"), dict):
        return True
    if noteable in ("mergerequest", "pullrequest"):
        return True
    if et in ISSUE_EVENT_TYPES:
        return False
    obj_attrs = payload.get("object_attributes")
    if isinstance(obj_attrs, dict) and any(k in obj_attrs for k in _PR_OBJECT_ATTR_KEYS):
        return True
    return False

def _as_payload_dict(value) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}

def _norm_issue_id(s) -> str:
    if s is None:
        return ""
    t = normalize_issue_ident(s)
    if not t or t == "0":
        return ""
    return f"#{t}"

def _is_native_issue_ident(value) -> bool:
    return is_native_issue_ident(value)

def _linked_issue_candidates(issues, exclude_num: str = "") -> list:
    _excl = str(exclude_num or "").strip().lstrip("#")
    _exclude_n = int(_excl) if _excl.isdigit() else None
    out = []
    if isinstance(issues, list):
        for it in issues:
            if not isinstance(it, dict):
                continue
            norm = _norm_issue_id(it.get("number") or it.get("iid", ""))
            if not norm or norm in out:
                continue
            if _exclude_n is not None and int(norm.lstrip("#")) == _exclude_n:
                continue
            out.append(norm)
    return out


def _sole_linked_issue(issues, exclude_num: str = "") -> str:
    candidates = _linked_issue_candidates(issues, exclude_num=exclude_num)
    return candidates[0] if len(candidates) == 1 else ""

def _resolve_event_issue_id(evt: dict, repo_key: str, api_token: str = "") -> str:
    if not isinstance(evt, dict):
        return ""
    cached = evt.get("_resolved_issue_id")
    if cached:
        return cached
    if evt.get("_resolved_issue_id_token_tried"):
        return ""
    event_type = evt.get("type", "") or ""
    payload = evt.get("payload", {}) or {}
    issue_id = ""
    if event_type in PR_EVENT_TYPES:
        issue_id = resolve_pr_issue_id(payload, api_token, repo_key=repo_key) or resolve_issue_id(payload) or ""
    else:
        issue_id = resolve_issue_id(payload) or ""
    if not issue_id:
        issue_id = _norm_issue_id(evt.get("issue_id", ""))
    if api_token:
        evt["_resolved_issue_id_token_tried"] = True
    evt["_resolved_issue_id"] = issue_id or ""
    return evt["_resolved_issue_id"]

def _gate_scene_context(repo_key: str, evt: dict,
                        issue_id: str = "") -> tuple:
    from src.api.scene_skill_scope import SCENE_SCOPE_REPO
    _evt = evt if isinstance(evt, dict) else {}
    _scene = _evt.get("scene_id") or _evt.get("_scene_id") or ""
    if _scene:
        return _scene, SCENE_SCOPE_REPO
    _bound = _issue_authoritative_scene(repo_key, issue_id or "")
    if _bound is None:
        log.info(f"Pipeline: gate scene undetermined (issue binding lookup failed), "
                 f"keep repo policy: repo={repo_key} issue={issue_id or '-'}")
        return "", SCENE_SCOPE_REPO
    if _bound:
        return _bound, SCENE_SCOPE_REPO
    _dev = _repo_dev_scene(repo_key)
    if _dev is None:
        log.info(f"Pipeline: gate scene undetermined (dev_scene lookup failed), "
                 f"keep repo policy: repo={repo_key} issue={issue_id or '-'}")
        return "", SCENE_SCOPE_REPO
    if _dev:
        return _dev, SCENE_SCOPE_REPO
    return "", None


_SKILL_SCOPE_MISMATCH_ALERTED: dict[str, float] = alert_state("skill_scope_mismatch")
_SKILL_SCOPE_MISMATCH_ALERT_TTL = env_int(
    "GRAPE_SKILL_SCOPE_MISMATCH_ALERT_TTL", 0, minimum=0,
    why="skill_scope_mismatch 告警去重窗口，0=每次都告警")
_SKILL_SCOPE_MISMATCH_ALERT_MAX_KEYS = 512


def _alert_skill_scope_mismatch_once(repo_key: str, skill_name: str,
                                     scene_id: str, agent_type: str,
                                     result: dict) -> bool:
    key = "|".join((repo_key or "", skill_name or "",
                    scene_id or "", agent_type or ""))
    if not alert_once("skill_scope_mismatch", key,
                      _SKILL_SCOPE_MISMATCH_ALERT_TTL,
                      _SKILL_SCOPE_MISMATCH_ALERT_MAX_KEYS):
        return False
    log.warning(
        f"Pipeline: skill scope mismatch degraded to warn (Issue #6499), "
        f"skill={skill_name}, repo={repo_key}, scene={scene_id or '-'}, "
        f"agent={agent_type or '-'}, actual={result.get('actual_scope') or '-'}, "
        f"reason={str(result.get('reason') or '')[:200]}")
    return True


def _evaluate_skill_scope(skill_name: str, repo_key: str, skill_id: int = 0,
                          node_tag: str = "", scene_id: str = "",
                          scene_scope: str | None = "repo",
                          operator_id: str | int = "") -> dict:
    from src.api.scene_skill_scope import evaluate
    return evaluate({"skill": skill_name, "skill_id": skill_id,
                     "tag": node_tag or "", "id": node_tag or ""},
                    repo_key, scene_scope, scene_id=scene_id,
                    operator_id=operator_id)

def _fail_skill_resolve_event(repo_key: str, skill_name: str, scene_id: str,
                              agent_type: str, reason: str,
                              issue_id: str = "", seq: int = 0,
                              scope_info: dict | None = None) -> dict:
    _scope = scope_info or {}
    _skill_scope = _scope.get("actual_scope") or ""
    _scene_scope = _scope.get("expected_scope") or "repo"
    _rebind = list(_scope.get("rebind_candidates") or [])
    _root_cause = ""
    _repair = []
    if _scope:
        try:
            from src.api.scene_skill_scope import failure_root_cause, repair_paths
            _root_cause = failure_root_cause(_scope)
            _repair = repair_paths(_scope)
        except Exception as _rp_e:
            log.warning(f"Pipeline: repair path build failed: {_rp_e}")
    _repair_hint = ("；修复路径：" + "；".join(_repair)) if _repair else ""
    _result = {"seq": seq, "event_type": "skill_resolve_failed", "skill": skill_name,
               "repo_key": repo_key, "ok": False, "status": "failed",
               "skill_resolve_failed": True,
               "skill_scope": _skill_scope, "scene_scope": _scene_scope,
               "root_cause": _root_cause, "repair_paths": _repair,
               "rebind_candidates": _rebind}
    _msg = f"[skill_resolve_failed] {reason}{_repair_hint}"
    try:
        if seq:
            _fail_event(seq, _msg, diag={
                "code": "skill_resolve_failed", "skill": skill_name,
                "scene_id": scene_id, "agent_type": agent_type,
                "skill_scope": _skill_scope, "scene_scope": _scene_scope,
                "root_cause": _root_cause, "repair_paths": _repair,
                "rebind_candidates": _rebind,
                "reason": reason[:300]})
        if True:
            from src.domains.runtime.event_store import append_event
            from src.domains.runtime.vcs.event_types import SKILL_RESOLVE_FAILED
            _seq = append_event(
                repo_key=repo_key, event_type=SKILL_RESOLVE_FAILED,
                title=f"技能解析失败: {skill_name}",
                issue_id=issue_id, agent_type=agent_type, source="pipeline",
                summary=reason[:200],
                payload={"skill": skill_name, "scene_id": scene_id,
                         "agent_type": agent_type, "reason": reason[:500],
                         "skill_scope": _skill_scope, "scene_scope": _scene_scope,
                         "root_cause": _root_cause, "repair_paths": _repair,
                         "rebind_candidates": _rebind},
                status="failed", result=_msg, scene_id=scene_id)
            _result["seq"] = _seq or 0
            if _seq and _seq > 0:
                try:
                    from src.domains.runtime.event_store import (
                        _events_column_exists, failure_info_json)
                    from src.domains.runtime.agents.failure_info import build_failure_info
                    with db_lock:
                        _fc = _rt_db.cursor()
                        if _events_column_exists(_fc, "failure_info"):
                            _fi = build_failure_info(
                                error_type="SkillResolveError", phase="dispatch",
                                message=_msg, exit_code=1,
                                failure_category=_root_cause)
                            _fc.execute(
                                "UPDATE events SET failure_info=? WHERE seq=?",
                                (failure_info_json(_fi), _seq))
                            _rt_db.commit()
                except Exception as _fe:
                    log.warning(f"Pipeline: _fail_skill_resolve_event failure_info "
                                f"backfill failed for seq={_seq}: {_fe}")
    except Exception as e:
        log.warning(f"Pipeline: _fail_skill_resolve_event failed: {e}")
    log.warning(f"Pipeline: skill resolve failed (fail-fast), skill={skill_name}, "
                f"scene={scene_id}, agent={agent_type}: {reason[:200]}")
    return _result

def _issue_authoritative_scene(repo_key: str, issue_id: str = ""):
    _iid = str(issue_id or "")
    if not _iid:
        return None
    try:
        from src.api.session_store import get_issue_bound_scene
        _sid, _ = get_issue_bound_scene(repo_key, _iid)
    except Exception:
        log.warning(f"[scene-env] authoritative scene lookup failed: "
                    f"issue={_iid} repo={repo_key}")
        return None
    if not _sid:
        return ""
    if not _scene_binding_valid(repo_key, _sid):
        try:
            from src.domains.mgmt.pipeline_config import resolve_registered_scene_id
            _replacement = resolve_registered_scene_id(_sid, repo_key)
        except Exception:
            _replacement = ""
        if _replacement:
            log.info(f"[scene-env] issue binding scene rebuilt "
                     f"(old={_sid} new={_replacement} issue={_iid} repo={repo_key}); "
                     f"use replacement")
            return _replacement
        log.warning(f"[scene-env] issue binding points to a deleted scene "
                    f"(scene={_sid} issue={_iid} repo={repo_key}); treat as unbound")
        return ""
    return _sid

def _scene_binding_valid(repo_key: str, scene_id: str) -> bool:
    if not scene_id:
        return False
    try:
        from src.domains.mgmt.pipeline_config import (
            scene_registration_status, scene_registration_is_active)
        _status = scene_registration_status(scene_id, repo_key)
    except Exception as e:
        log.warning(f"[scene-env] scene registration check failed (treat as valid): "
                    f"scene={scene_id} repo={repo_key}: {e}")
        return True
    return scene_registration_is_active(_status)

def _repo_dev_scene(repo_key: str):
    if not repo_key:
        return None
    try:
        from src.domains.mgmt import public as _mgmt_public_ds
        return _mgmt_public_ds.repo_dev_scene(repo_key)
    except Exception as e:
        log.warning(f"[scene-env] dev_scene lookup failed for {repo_key}: {e}")
        return None

def scene_env_mismatch_diagnostic(injected: str, authoritative: str) -> str:
    return (
        "场景环境诊断：GRAPE_SCENE_ID 与 Issue 真实归属场景不一致，"
        f"注入值={injected or '(空)'}，真实值={authoritative or '(空)'}。"
        "请以 `grape issues detail` 返回的 scene_id 为准执行 "
        "`grape scenes detail --scene_id <真实值>` 重取节点后重试；"
        "仅当真实场景确实不含目标节点时才进入待确认。"
    )

_PR_SUB_ISSUE_ID_RE = re.compile(r"^#?pr_\d+_")

_PR_SUB_PROMPT_MARKERS = (
    "本任务来自 PR 订阅场景", "## PR 审查任务",
    *((_pb.PR_REVIEW_TASK_TITLE, _pb.PR_SUB_PROMPT_CONTRIBUTION) if _pb is not None else ()),
)

def _is_autopilot_task(issue_id: str = "", event_seq: int = 0) -> bool:
    _issue = str(issue_id or "")
    if is_autopilot_issue_ref(_issue):
        return True
    if is_native_issue_ident(_issue):
        return False
    return is_autopilot_event_seq(event_seq)

def _pr_subscription_state(issue_id: str = "", event_seq: int = 0,
                           event_type: str = "", title: str = "",
                           prompt: str = "", task_id: str = "",
                           repo_key: str = ""):
    if _PR_SUB_ISSUE_ID_RE.match(str(issue_id or "")):
        return True
    try:
        from src.api.routing import PR_EVENT_TYPES
    except Exception:
        return None
    if (event_type or "") in PR_EVENT_TYPES:
        return True
    if str(title or "").startswith("PR 订阅"):
        return True
    if any(_m in str(prompt or "") for _m in _PR_SUB_PROMPT_MARKERS):
        return True
    if is_autopilot_event_seq(event_seq):
        return False
    if event_seq:
        try:
            from src.kernel.session_manager import db, db_lock
            with db_lock:
                _row = _rt_db.cursor().execute(
                    "SELECT event_type, title FROM events WHERE seq=?",
                    (event_seq,)).fetchone()
        except Exception:
            log.warning(f"[scene-env] events lookup failed for seq={event_seq} "
                        f"task_id={task_id or '-'} event_seq={event_seq} "
                        f"repo_key={repo_key or '-'}, "
                        f"skip scene reconcile conservatively")
            return None
        if not _row:
            log.warning(f"[scene-env] events row missing for seq={event_seq} "
                        f"task_id={task_id or '-'} event_seq={event_seq} "
                        f"repo_key={repo_key or '-'}, "
                        f"skip scene reconcile conservatively")
            return None
        if (_row[0] or "") in PR_EVENT_TYPES:
            return True
        if str(_row[1] or "").startswith("PR 订阅"):
            return True
        return False
    return False

def _is_pr_subscription_task(issue_id: str = "", event_seq: int = 0,
                             event_type: str = "", title: str = "",
                             prompt: str = "", task_id: str = "",
                             repo_key: str = "") -> bool:
    return _pr_subscription_state(
        issue_id, event_seq, event_type, title, prompt,
        task_id, repo_key) is not False

def reconcile_task_scene_env(task_id: str, env: dict) -> str:
    if not isinstance(env, dict):
        return ""
    _snapshot = str(env.get("GRAPE_SCENE_ID") or "")
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            _row = _rt_db.cursor().execute(
                "SELECT repo_key, issue_id, event_seq, event_type, prompt "
                "FROM agent_tasks WHERE id=?",
                (task_id,)).fetchone()
    except Exception:
        return _snapshot
    if not _row:
        return _snapshot
    _repo_key = _row[0] or ""
    _issue_id = _row[1] or ""
    _event_seq = _row[2] or 0
    _event_type = _row[3] or ""
    _prompt = _row[4] or ""
    if is_autopilot_issue_ref(_issue_id):
        log.debug(f"[scene-env] skip scene reconcile: autopilot task={task_id} "
                  f"issue={_issue_id or '-'} event_seq={_event_seq} "
                  f"scene_reconciled=false reason=autopilot_source "
                  f"snapshot_scene={_snapshot or '-'}")
        return _snapshot
    if not _repo_key or not _issue_id:
        if is_autopilot_event_seq(_event_seq):
            log.debug(f"[scene-env] skip scene reconcile: autopilot task={task_id} "
                      f"issue={_issue_id or '-'} event_seq={_event_seq} "
                      f"scene_reconciled=false reason=autopilot_event_seq "
                      f"snapshot_scene={_snapshot or '-'}")
        return _snapshot
    if _pr_subscription_state(_issue_id, _event_seq, _event_type,
                              prompt=_prompt, task_id=task_id,
                              repo_key=_repo_key) is not False:
        return _snapshot
    _authoritative = _issue_authoritative_scene(_repo_key, _issue_id)
    if _authoritative is None:
        return _snapshot
    if not _authoritative:
        _dev = _repo_dev_scene(_repo_key)
        if _dev is None:
            return _snapshot
        _authoritative = _dev
    if _authoritative != _snapshot:
        env["GRAPE_SCENE_ID"] = _authoritative
        log.info(scene_env_mismatch_diagnostic(_snapshot, _authoritative) +
                 f" [scene-env reconcile] task={task_id} issue={_issue_id} repo={_repo_key}")
        return _authoritative
    return _snapshot


_PI_REFRESH_GATE = threading.Lock()

_PI_REFRESH_INFLIGHT: set = set()

_PI_REFRESH_MAX_CONCURRENT = 4

def _spawn_project_info_refresh(repo_key: str, token: str) -> None:
    with _PI_REFRESH_GATE:
        if repo_key in _PI_REFRESH_INFLIGHT:
            return
        if len(_PI_REFRESH_INFLIGHT) >= _PI_REFRESH_MAX_CONCURRENT:
            return
        _PI_REFRESH_INFLIGHT.add(repo_key)

    def _run():
        try:
            from src.domains.runtime.project_info.builder import maybe_refresh_project_info
            maybe_refresh_project_info(repo_key, token)
        except Exception as e:
            log.warning(f"Pipeline: project-info refresh failed {repo_key}: {e}")
        finally:
            with _PI_REFRESH_GATE:
                _PI_REFRESH_INFLIGHT.discard(repo_key)

    threading.Thread(target=_run, daemon=True, name="pi-refresh").start()

def wait_pi_refresh_drain(timeout: float = 30.0) -> bool:
    import time as _time
    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        with _PI_REFRESH_GATE:
            if not _PI_REFRESH_INFLIGHT:
                return True
        _time.sleep(0.05)
    with _PI_REFRESH_GATE:
        remaining = len(_PI_REFRESH_INFLIGHT)
    return remaining == 0

def _provider_of_repo_key(repo_key: str) -> str:
    from src.kernel.repo_key import parse_repo_key
    return parse_repo_key(repo_key or "")[0]

def _post_issue_comment_ledgered(repository: str, issue_num, comment: str, bot_token: str,
                                  repo_key: str = "", origin_task: str = "",
                                  on_posted=None) -> bool:
    from src.domains.runtime.vcs.api_client import create_client
    comment = separate_bare_url_description(comment)
    _rk = repo_key or repository
    _ident = deliverable_comment_ident(issue_num, _provider_of_repo_key(_rk))
    if not _ident:
        _record_result_comment_skipped("non_numeric_ident", _rk, issue_num, "", "", None)
        return False
    try:
        from src.kernel.token_service import get_bot_identity_token
        _bot_tok = get_bot_identity_token(_rk) or ""
    except Exception as _e:
        _bot_tok = ""
        log.debug(f"bot identity token resolve failed for {_rk}: {_e}")
    _caller_token = bot_token or ""
    if _bot_tok:
        bot_token = _bot_tok
    elif bot_token:
        log.warning(
            f"回帖未用 bot 身份（{_rk}）：未取到 bot token，回退调用方 token，"
            f"该评论会以该 token 所属账号发出——请配置仓库 bot 凭据或 "
            f"global_bot_<provider>_token")
    _candidates = []
    if _bot_tok:
        _candidates.append(("bot", _bot_tok))
    if _caller_token and _caller_token != _bot_tok:
        _candidates.append(("caller", _caller_token))
    if not _candidates:
        _candidates.append(("auto", ""))
    _last_resp = None
    for _src, _tok in _candidates:
        _c = create_client(_rk, _tok)
        _resp = _c._request("POST", _c._generic_path(
            f"/repos/{_c.owner}/{_c.repo}/issues/{_ident}/comments",
            f"/issues/{_ident}/notes"), {"body": comment})
        if isinstance(_resp, dict) and "error" not in _resp:
            _ledger_record_comment(_provider_of_repo_key(repo_key or repository),
                                   _rk, repository, _ident, comment, _resp,
                                   origin_task=origin_task)
            if on_posted is not None:
                try:
                    on_posted(_resp)
                except Exception as _op_e:
                    log.warning(f"post comment on_posted callback failed: {_op_e}")
            return True
        _last_resp = _resp
        _is_security = False
        try:
            from src.kernel.account_security import is_account_security_blocked
            _is_security = is_account_security_blocked(
                (_resp or {}).get("status_code"), str((_resp or {}).get("detail") or _resp))
        except Exception:
            _is_security = False
        if _is_security and (_src != _candidates[-1][0]):
            log.warning(f"结果回帖被账号安全策略拦截（{_rk}，身份={_src}），"
                        f"尝试降级身份继续发布")
            continue
        raise RuntimeError(f"post issue comment failed: {_resp}")
    raise RuntimeError(f"post issue comment failed: {_last_resp}")


def post_issue_comment_ledgered(repository: str, issue_num, comment: str, bot_token: str,
                                repo_key: str = "", origin_task: str = "") -> bool:
    return _post_issue_comment_ledgered(
        repository, issue_num, comment, bot_token,
        repo_key=repo_key, origin_task=origin_task)


def _list_issue_comments_card(repo_key: str, repository: str, issue_num, bot_token: str) -> list:
    from src.domains.runtime.vcs.api_client import create_client
    _rk = repo_key or repository
    _ident = deliverable_comment_ident(issue_num, _provider_of_repo_key(_rk))
    if not _ident:
        _comment_metrics.observe_skipped("non_numeric_ident", _rk)
        log.warning(f"RESULT_COMMENT_SKIPPED reason=non_numeric_ident ident={issue_num} "
                    f"repo={_rk} stage=precheck")
        return []
    _c = create_client(_rk, bot_token or "")
    _resp = _c._request("GET", _c._generic_path(
        f"/repos/{_c.owner}/{_c.repo}/issues/{_ident}/comments?per_page=100",
        f"/issues/{_ident}/notes?per_page=100&sort=created&direction=asc"))
    return _resp if isinstance(_resp, list) else []

def _vcs_get_issue(repo_key: str, num: str, client=None, timeout: float = 30.0) -> "tuple[str, dict]":
    from src.kernel.repo_key import to_repo_key, split_owner_repo
    _rk = to_repo_key(repo_key)
    owner, rname = split_owner_repo(_rk)
    if not owner or not rname or not num:
        return ("unknown", {})
    from src.domains.runtime.vcs.api_client import get_cached_ref_404
    if get_cached_ref_404(_rk, _native_issue_number(num)) is not None:
        return ("missing", {})
    if client is None:
        try:
            tok = _resolve_issue_read_token(_rk)
            if not tok:
                return ("unknown", {})
            client = _build_issue_read_client(_rk, tok)
        except Exception as e:
            log.warning(f"_vcs_get_issue: credential resolution failed for {_rk}#{num}: "
                        f"{type(e).__name__}: {e} — degraded to unknown (fail-open)")
            return ("unknown", {})
    from src.domains.runtime.vcs import issue_poll_breaker as _breaker
    try:
        _allowed, _st = _breaker.allow_read(_rk)
    except Exception:
        _allowed, _st = True, {}
    if not _allowed:
        log.debug(f"_vcs_get_issue: {_rk}#{num} short-circuited "
                  f"(vcs_missing since {_st.get('vcs_missing_since') or '?'})")
        return ("missing", {})
    try:
        if not _breaker.allow_caller_read(_rk, operation="issue_read"):
            log.debug(f"_vcs_get_issue: {_rk}#{num} short-circuited "
                      f"(caller permanent failure backoff)")
            return ("unknown", {})
    except Exception:
        pass
    try:
        d = client.get_issue(_native_issue_number(num), timeout=timeout)
        if isinstance(d, dict) and "error" not in d:
            try:
                _breaker.note_recovery(_rk, operation="issue_read")
                _breaker.note_caller_recovery(_rk, operation="issue_read")
            except Exception:
                pass
            return ("exists", d)
        if isinstance(d, dict) and str(d.get("status_code", "")) == "404":
            try:
                _breaker.note_permanent_failure(_rk, 404, operation="issue_read")
            except Exception:
                pass
            return ("missing", {})
        _code = d.get("status_code") if isinstance(d, dict) else None
        _text = ""
        if isinstance(d, dict):
            _text = str(d.get("error") or d.get("message") or d.get("detail") or "")
        try:
            from src.kernel import repo_archive as _archive
            _archive_reason = _archive.classify(_code, _text) if _text else ""
        except Exception:
            _archive_reason = ""
        try:
            if _breaker.is_permanent_status(_code):
                _breaker.note_permanent_failure(_rk, _code, operation="issue_read")
        except Exception:
            pass
        return ("unknown", {})
    except Exception:
        return ("unknown", {})
