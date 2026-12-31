from src.kernel.audit.decorators import audited
import json, os, re, time
from typing import Optional
from fastapi import APIRouter, Request, HTTPException, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from src.kernel.config import log
from src.kernel.opt_truncate import opt_truncate
from src.kernel.runtime_swallow_metrics import record_swallowed as _record_swallowed
from src.domains.runtime.issue_intake import _DEDUP_LOOKUP_WINDOW
from src.domains.runtime.slotted_state import build_annotations, init_slotted
from src.domains.runtime.event_store import REPLAYABLE_EVENT_STATUSES
from src.kernel.issue_ident import (
    is_native_issue_ident, is_actionable_issue_number, native_issue_number,
)
from src.kernel.repo_key import (  
    A2A_AGENT_NOT_IN_SCENE,
    A2A_ALREADY_TAKEN_OVER,
    A2A_ISSUE_CLOSED,
    A2A_ISSUE_STATUS_DRIFT,
    A2A_ISSUE_SYNC_ALREADY_HANDED_OFF,
    A2A_MISSING_CROSS_PIPELINE_FIELDS,
    A2A_TASK_CANCELLED,
    A2A_TASK_FAILED,
    A2A_TARGET_INVALID_PROVIDER,
    A2A_TARGET_LOOKUP_FAILED,
    A2A_TARGET_NOT_MANAGED,
    A2A_TARGET_SCENE_MISSING_NODE,
    A2A_TARGET_SCENE_NOT_FOUND,
    A2A_TARGET_SCENE_NOT_IN_REPO,
    A2A_UPSTREAM_FORBIDDEN,
    A2A_UPSTREAM_NOT_FOUND,
    A2A_UPSTREAM_UNREACHABLE,
    a2a_gate_error_code,
)
from src.api.deps import get_user_or_none
from src.domains.runtime.a2a_repo_scope import (
    InvalidRepositoryError,
    normalize_a2a_repository,
)
from src.api.auth_caps import is_jwt_or_api_key
from src.domains.runtime.pipeline.event_pipeline import run_pipeline, resolve_actor_account
from src.domains.runtime.a2a_dispatch import A2ADispatchTimeout, run_a2a_dispatch
from src.kernel import webhook_metrics as _webhook_metrics
from src.api.pipeline_constants import (
    DISPATCHABLE_AGENTS,
    HANDOFF_FALLBACK_FIELD,
    HANDOFF_RESULT_FAILED,
    HANDOFF_RESULT_OK,
    HANDOFF_RESULT_PENDING_REVIEW,
    HANDOFF_RESULT_REJECTED,
    QA_INFRA_ERROR_RETRY_REASON,
    QA_POLICY_BLOCKED_REASON,
    QA_VERDICT_INFRA_ERROR,
    QA_VERDICT_PASS_WITH_MUSTFIX,
    QA_VERDICT_POLICY_BLOCKED,
)
from src.domains.runtime.engine.repogit import resolve_work_branch
from src.domains.runtime.engine.qa_review_dispatch_guard import qa_review_gate_markers
from src.api.scene_targets import REASON_NOT_IN_SCENE

router = APIRouter(tags=["webhook"])


def _runtime_db():
    from src.domains.runtime.issues_center import _rt_db as _proxy
    return _proxy


_REPO_DELETE_EVENT_HEADERS = {
    "repo.destroyed", "repository.destroyed", "repo.deleted", "repository.deleted",
    "repository destroyed", "repository deleted", "project.destroyed",
}
_REPO_DELETE_ACTION_EVENTS = {"delete", "deleted", "destroyed"}


def _webhook_config(repo: str, provider: str) -> dict:
    try:
        from src.kernel.gsb.provider import get_service
        cfg = get_service("mgmt").get_repo_webhook_config(f"{provider}:{repo}")
        return cfg if isinstance(cfg, dict) else {}
    except Exception as e:
        log.warning(f"webhook config lookup via GSB failed (repo={repo}): {e}")
        return {}


def _webhook_web_url(payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    project = payload.get("project")
    if isinstance(project, dict) and project.get("web_url"):
        return str(project.get("web_url") or "")
    repository = payload.get("repository")
    if isinstance(repository, dict):
        for key in ("html_url", "web_url", "url"):
            if repository.get(key):
                return str(repository.get(key) or "")
    for key in ("web_url", "html_url"):
        if payload.get(key):
            return str(payload.get(key) or "")
    return ""


def _webhook_instance_mismatch(provider: str, payload: dict) -> bool:
    import urllib.parse as _up
    from src.domains.runtime.vcs.platform_card import get_platform_card
    url = _webhook_web_url(payload)
    if not url:
        return False
    card = get_platform_card(provider)
    if card is None:
        return False
    try:
        got = (_up.urlsplit(url).netloc or "").lower()
    except Exception:
        return True
    return got != (card.host or "").lower()


def persist_webhook_event(repo_key: str, provider: str, event_header: str,
                          body: bytes, headers) -> dict:
    from src.domains.runtime.webhook_inbox import enqueue_webhook

    result = enqueue_webhook(repo_key=repo_key, provider=provider,
                             event_header=event_header, body=body, headers=headers)
    _context_on_webhook(repo_key, provider, event_header, body, result)
    return result


def _context_on_webhook(repo_key: str, provider: str, event_header: str, body: bytes, result: dict) -> None:
    import hashlib
    import json

    if not repo_key or not event_header:
        return
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        return
    delivery_id = str((result or {}).get("id") or "")
    if not delivery_id:
        delivery_id = str(payload.get("delivery_id") or payload.get("id") or "")
    if not delivery_id:
        return
    try:
        from src.kernel import cross_write
        from src.kernel import db_registry
        from src.domains.mgmt import public as _mgmt_public

        digest = hashlib.sha256(f"{repo_key}:{delivery_id}".encode("utf-8")).hexdigest()
        item = {"repo_key": repo_key, "provider": provider, "event_header": event_header,
                "payload": payload, "delivery_id": delivery_id}

        def _apply() -> None:
            if db_registry.domain_route("mgmt") == "unavailable":
                raise RuntimeError("mgmt domain unavailable for context webhook ingest")
            _mgmt_public.context_ingest_webhook(
                repo_key, provider, event_header, payload, delivery_id)

        result = cross_write.submit(
            "mgmt", "context_webhook_ingest", f"context-webhook:{digest}", item, _apply)
        if result.get("status") == "failed":
            import logging
            logging.getLogger(__name__).warning(
                f"context webhook ingress queued for retry repo={repo_key} delivery={delivery_id}: "
                f"{result.get('error')}")
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(
            f"context webhook ingress failed repo={repo_key} delivery={delivery_id}: {exc}")


def _issue_opened_number(payload: dict) -> str:
    payload = payload if isinstance(payload, dict) else {}
    _obj = payload.get("object_attributes")
    _obj = _obj if isinstance(_obj, dict) else {}
    _issue = payload.get("issue")
    _issue = _issue if isinstance(_issue, dict) else {}
    _num = _obj.get("iid") or _obj.get("number") or _issue.get("number") or _issue.get("iid")
    return str(_num or "").lstrip("#").strip()


def _skip_no_dispatch_issue_opened(repo_key: str, provider: str, event_header: str,
                                   body: bytes) -> bool:
    try:
        from src.domains.runtime.vcs.adapter import normalize_event
        evt = normalize_event(body, event_header, provider or "gitcode")
        if evt.get("type") != "issue_opened":
            return False
        _num = _issue_opened_number(evt.get("payload") or {})
        if not _num:
            return False
        from src.domains.runtime.issues_center import is_issue_dispatch_suppressed
        if not is_issue_dispatch_suppressed(repo_key, f"#{_num}"):
            return False
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(repo_key, "issue_opened", "trigger_pipeline_false",
                             detail=f"phase=ingress reason=trigger_pipeline_false issue=#{_num}",
                             issue_id=f"#{_num}")
        log.info(f"Webhook: issue_opened #{_num} suppressed — trigger_pipeline=false "
                 f"no-dispatch marker, repo={repo_key}")
        return True
    except Exception as _e:  
        log.warning(f"Webhook: no-dispatch ingress check failed (allow-through): {_e}")
        return False


def _no_dispatch_skip_response(event_header: str, repo_key: str) -> dict:
    return {"status": "ok", "seq": 0, "inbox_id": "", "duplicate": False,
            "event_type": event_header, "skipped": "trigger_pipeline_false",
            "repo_key": repo_key, "message": "issue_opened suppressed (trigger_pipeline=false)"}


def _token_fingerprint(value: str) -> str:
    from src.domains.insight.public import token_fingerprint
    return token_fingerprint(value)


def _reject_reason(token: str) -> str:
    from src.domains.insight.public import reject_reason
    return reject_reason(token)


def _record_webhook_reject(repo: str, provider: str, event: str, ip: str,
                           token: str, expected: str) -> None:
    try:
        from src.domains.insight.public import record_webhook_reject
        record_webhook_reject(repo_key=f"{provider}:{repo}", provider=provider,
                              event=event, ip=ip, token=token, expected=expected)
    except Exception as e:  
        log.debug(f"webhook reject ledger skipped repo={repo}: {e}")


_HOOK_ID_HEADERS = (
    "x-gitcode-hook-id", "x-gitcode-hook", "x-gitee-hook-id", "x-gitlab-webhook-id",
    "x-github-hook-id", "x-hub-hook-id", "x-hook-id", "x-webhook-id",
)


def _header_get(headers, name: str) -> str:
    if headers is None:
        return ""
    for key in (name, name.lower(), "-".join(p.capitalize() for p in name.split("-"))):
        try:
            v = headers.get(key)
        except Exception:
            v = None
        if v:
            return str(v)
    try:
        for k, v in headers.items():
            if str(k).lower() == name and v:
                return str(v)
    except Exception:  
        pass
    return ""


_HOOK_ID_UNSAFE = re.compile(r"[\x00-\x1f\x7f]")


def _clean_hook_id(value) -> str:
    return _HOOK_ID_UNSAFE.sub("", str(value or ""))[:64]


def _webhook_hook_id(headers, payload: dict | None = None) -> str:
    for name in _HOOK_ID_HEADERS:
        v = _header_get(headers, name).strip()
        if v:
            return f"header:{_clean_hook_id(v)}"
    if isinstance(payload, dict):
        for key in ("hook_id", "hookId"):
            v = payload.get(key)
            if v:
                return f"payload:{_clean_hook_id(v)}"
        hook = payload.get("hook")
        if isinstance(hook, dict):
            for key in ("id", "hook_id"):
                if hook.get(key):
                    return f"payload:{_clean_hook_id(hook.get(key))}"
    return "absent"


def _hook_id_label(cfg) -> str:
    try:
        hid = (cfg or {}).get("webhook_id")
        return str(int(hid)) if hid else "absent"
    except (TypeError, ValueError, AttributeError):
        return "absent"


_TOKEN_COMPARE_HEADERS = ("x-gitcode-token", "x-gitee-token", "x-gitee-signature",
                          "x-gitlab-token", "x-github-token")
_HMAC_SIGNATURE_HEADERS = ("x-hub-signature-256", "x-hub-signature")


def _verify_reject_reason(provider: str, reason: str, headers) -> str:
    if "missing" in str(reason):
        return "missing_credentials"
    verify = ""
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card
        verify = str(getattr(get_platform_card(provider), "webhook_verify", "") or "")
    except Exception:
        verify = ""
    if verify == "token_compare":
        if any(_header_get(headers, h) for h in _TOKEN_COMPARE_HEADERS):
            return "token_mismatch"
        if any(_header_get(headers, h) for h in _HMAC_SIGNATURE_HEADERS):
            return "signature_mismatch"
        return "token_mismatch"
    return "signature_mismatch"


def _is_repo_delete_event(event_header: str, payload: dict) -> bool:
    header = (event_header or "").strip().lower()
    if header in _REPO_DELETE_EVENT_HEADERS:
        return True
    if ("repo" in header or "project" in header) and (
            "delet" in header or "destroy" in header or "remove" in header):
        return True
    action = ""
    if isinstance(payload, dict):
        action = str(payload.get("action", "") or payload.get("event", "") or "").strip().lower()
    if header in ("repository", "repo", "project") and action in _REPO_DELETE_ACTION_EVENTS:
        return True
    return False


def _handle_repo_deleted(repo: str, provider: str, trigger_detail: str) -> dict:
    from src.kernel.repo_key import to_repo_key
    from src.kernel.repo_cleanup import cascade_cleanup_repo_data, RepoCleanupError
    from src.domains.mgmt import public as user_db

    repo_key = to_repo_key(repo, provider=provider)
    owner, _, repo_name = repo.partition("/")

    _owner, _repo_name = owner, repo_name
    try:
        from src.domains.mgmt import public as _mg_pub_b939bc
        row = _mg_pub_b939bc.repo_owner_name_any(repo_key)
        if row and row[0] and row[1]:
            _owner, _repo_name = row[0], row[1]
    except Exception:  
        pass

    try:
        stats = cascade_cleanup_repo_data(repo_key, _owner, _repo_name,
                                          trigger="webhook")
        log.info(f"Webhook repo-deleted: cascade cleanup {repo_key} done ({trigger_detail}): {stats}")
    except RepoCleanupError as e:
        log.warning(f"Webhook repo-deleted: cascade cleanup {repo_key} failed (rolled back, "
                    f"no automatic retry): {e}")
        return {"status": "cleanup_failed_retryable", "message": str(e)}

    try:
        user_db.remove_managed_repo(repo_key)
    except Exception as e:
        log.warning(f"Webhook repo-deleted: remove managed_repos {repo_key} failed: {e}")
    return {"status": "repo_deleted", "message": "repository deleted, cascade cleanup done"}


def _is_repo_rename_event(event_header: str, payload: dict) -> bool:
    from src.kernel.webhook_events import is_repo_rename_event

    return is_repo_rename_event(event_header, payload)


def _handle_repo_renamed(payload: dict, provider: str) -> dict:
    from src.kernel import repo_rename
    from src.kernel.repo_key import to_repo_key
    from src.kernel.webhook_events import parse_repo_rename_payload

    info = parse_repo_rename_payload(payload, provider)
    if info.get("status") != "repo_renamed":
        return {"status": info.get("status", "repo_renamed_skipped"),
                "message": info.get("message", "")}

    prov = info["provider"]
    old_full = info["old_full_name"]
    new_full = info["new_full_name"]
    repo_id = info["repo_id"]
    old_repo_key = info["old_repo_key"]
    new_owner, _, new_repo = new_full.partition("/")
    result = {"status": "repo_renamed", "repo_key": f"{prov}:{new_full}",
              "old_repo_key": old_repo_key, "new_full_name": new_full}
    try:
        from src.kernel.repo_migrate import migrate_repo_key

        stats = migrate_repo_key(to_repo_key(old_repo_key), new_owner, new_repo,
                                 operator_id=0)
        result["migrated"] = stats
    except Exception as e:  
        log.warning(f"Webhook repo-renamed: refresh managed repo {old_repo_key} -> "
                    f"{prov}:{new_full} failed: {e}")
        result.update({"status": "rename_refresh_failed", "message": str(e)[:200]})
        return result

    repo_rename.remember_rename(prov, repo_id, old_full, new_full, source="webhook")
    log.info(f"Webhook repo-renamed: {old_repo_key} -> {prov}:{new_full} refreshed "
             f"(id={repo_id or '-'}): {stats}")
    return result


from src.kernel.a2a_context import a2a_context_key as _a2a_context_key
from src.kernel.a2a_context import a2a_event_context_key as _a2a_event_context_key
from src.api.a2a_skip_nodes import (
    DEPLOY_TARGET_AGENTS as _DEPLOY_TARGET_AGENTS,
    REJECT_FORWARD_SKIP as _REJECT_FORWARD_SKIP,
    attach_skipped_nodes as _attach_skipped_nodes,
    build_skipped_nodes_notice as _build_skipped_nodes_notice,
    collect_node_terminal_states as _collect_node_terminal_states,
    compute_skipped_nodes as _compute_skipped_nodes,
    is_deploy_class as _is_deploy_class,
    is_legal_forward_skip as _is_legal_forward_skip,
)


def _has_active_a2a_event(repo_key: str, issue_id: str, agent_type: str,
                          scene_id: str | None = None, context_key: str = "",
                          degraded: dict | None = None) -> int:
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            if scene_id:
                _agent = str(agent_type or "").strip()
                _sql = (
                    "SELECT seq FROM events WHERE repo_key=? AND issue_id=? "
                    "AND event_type='a2a_event' AND status IN ('running','dispatched') "
                    "AND scene_id=?")
                _params = [repo_key, issue_id, scene_id]
                if _agent:
                    _sql += " AND agent_type=?"
                    _params.append(_agent)
                _sql += " ORDER BY seq DESC LIMIT 1"
                c.execute(_sql, tuple(_params))
                row = c.fetchone()
                return (row[0] if row else 0)
            c.execute(
                "SELECT seq, idempotency_key, payload FROM events "
                "WHERE repo_key=? AND issue_id=? AND agent_type=? "
                "AND event_type='a2a_event' AND status IN ('running','dispatched') "
                "ORDER BY seq DESC LIMIT 50",
                (repo_key, issue_id, agent_type))
            rows = c.fetchall() or []
        if not context_key:
            return (rows[0][0] if rows else 0)
        for _seq, _ik, _payload in rows:
            _row_key = _a2a_event_context_key(_ik or "", _payload or "")
            if not _row_key or _row_key == context_key:
                return _seq
        return 0
    except Exception as _de:
        _a2a_gate_degraded("dedup_unavailable", repo_key=repo_key, issue_id=issue_id,
                           agent=agent_type, exc=_de, sink=degraded)
        return 0


def _handoff_event_source_seq(payload) -> int:
    """Issue #7727：取事件 payload 中的源事件 seq（兼容历史字段名）。"""
    if not isinstance(payload, dict):
        return 0
    for _key in ("source_event_seq", "source_seq", "ref_seq"):
        try:
            _seq = int(payload.get(_key) or 0)
        except (TypeError, ValueError):
            _seq = 0
        if _seq > 0:
            return _seq
    return 0


def _handoff_event_idempotency_key(row_key, payload) -> str:
    """Issue #7727：事件幂等键列优先，缺失回退 payload.idempotency_key。"""
    _key = str(row_key or "").strip()
    if _key:
        return _key
    if isinstance(payload, dict):
        return str(payload.get("idempotency_key") or "").strip()
    return ""


def _a2a_existing_event_idempotency_key(repo_key: str, seq, fallback: str = "") -> str:
    _seq = int(seq or 0)
    _fallback = str(fallback or "").strip()
    if repo_key and _seq > 0:
        try:
            from src.kernel.db_registry import cursor_for
            with cursor_for("runtime") as c:
                c.execute(
                    "SELECT idempotency_key, payload FROM events "
                    "WHERE repo_key=? AND seq=? LIMIT 1", (repo_key, _seq))
                row = c.fetchone()
            if row:
                try:
                    _payload = json.loads(row[1] or "{}")
                except Exception:
                    _payload = {}
                _row_key = _handoff_event_idempotency_key(row[0], _payload)
                if _row_key:
                    return _row_key
        except Exception as _re:
            log.debug(f"A2A #8488: load existing event idempotency_key failed "
                      f"seq={_seq}: {_re}")
    return _fallback


def _a2a_dispatch_timeout_hint(seq) -> str:
    _seq = int(seq or 0)
    _shown = _seq if _seq > 0 else "<seq>"
    return ("派发已受理但等待派发结果超时，事件保持运行中（未标记失败）；"
            "--timeout 是全局选项，须置于 a2a 子命令之前："
            "grape --timeout <秒> a2a status --event <seq>"
            f"（本次事件 seq={_seq}，可直接执行 "
            f"grape --timeout <秒> a2a status --event {_shown}），"
            f"或通过 GET /api/a2a/status?event={_shown} 回查事件状态；"
            "使用同一 idempotency_key 重试会返回既有事件，不会重复派发。")


def _find_duplicate_handoff_event(repo_key: str, issue_id: str, target_agent: str,
                                  *, source_seq: int = 0, idempotency_key: str = "",
                                  target_scene_id: str = "", exclude_seq: int = 0,
                                  degraded: dict | None = None) -> dict:
    """Issue #7727：跨流水线 handoff 只按真实历史事件判重。

    身份维度是 issue + 目标 agent；source_event_seq / 显式 idempotency_key 把
    匹配扩展到已终态（completed）事件。payload.target_scene_id / target_node
    是路由输入，不单独构成重复证据；仅在「同源事件扇往不同目标场景」时保留
    #7406 的扇出放行语义（候选事件场景非空且不同于目标场景）。
    返回 ``{"seq", "agent", "status", "checked_dimensions"}``；无命中返回 ``{}``。
    查询失败 fail-open 并写 degraded，不因 DB 抖动误报重复。
    """
    _agent = str(target_agent or "").strip()
    _issue = str(issue_id or "").strip()
    if not (repo_key and _issue and _agent):
        return {}
    _checked = ["issue", "target_agent"]
    if int(source_seq or 0) > 0:
        _checked.append("source_event_seq")
    if str(idempotency_key or "").strip():
        _checked.append("idempotency_key")
    _exclude = int(exclude_seq or 0)
    _target_scene = str(target_scene_id or "").strip()
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            c.execute(
                "SELECT seq, agent_type, status, scene_id, idempotency_key, payload "
                "FROM events WHERE repo_key=? AND issue_id=? AND agent_type=? "
                "AND event_type='a2a_event' "
                "AND status IN ('running','dispatched','completed') "
                "ORDER BY seq DESC LIMIT ?",
                (repo_key, _issue, _agent, _DEDUP_LOOKUP_WINDOW))
            rows = c.fetchall() or []
    except Exception as _exc:  # noqa: BLE001 - 查询失败 fail-open + 降级留痕
        _a2a_gate_degraded("dedup_unavailable", repo_key=repo_key, issue_id=_issue,
                           agent=_agent, exc=_exc, sink=degraded)
        return {}
    for _seq, _row_agent, _status, _row_scene, _row_ik, _raw_payload in rows:
        _seq_i = int(_seq or 0)
        if _exclude and _seq_i == _exclude:
            continue
        try:
            _payload = json.loads(_raw_payload or "{}")
        except Exception:
            _payload = {}
        _row_status = str(_status or "").strip()
        _row_src = _handoff_event_source_seq(_payload)
        _row_idem = _handoff_event_idempotency_key(_row_ik, _payload)
        _src_match = bool(int(source_seq or 0) > 0
                          and _row_src == int(source_seq))
        _idem_match = bool(str(idempotency_key or "").strip()
                           and _row_idem == str(idempotency_key).strip())
        if _row_status == "completed" and not (_src_match or _idem_match):
            # 终态事件只在同一幂等维度下才构成重复，否则属合法新一轮交接（#587）。
            continue
        _scene = str(_row_scene or "").strip()
        if (_src_match and _target_scene and _scene and _scene != _target_scene):
            # Issue #7406：同一 source_seq 扇往不同目标场景各自成派，不互相判重。
            continue
        return {"seq": _seq_i,
                "agent": str(_row_agent or _agent),
                "status": _row_status,
                "idempotency_key": _row_idem,
                "checked_dimensions": list(_checked)}
    return {}


def _active_a2a_event_seqs(repo_key: str, issue_id: str, agent_type: str,
                           scene_id: str | None = None,
                           degraded: dict | None = None) -> list:
    _statuses = ("running", "dispatched", "queued")
    _scene = str(scene_id or "").strip()
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            _sql = (
                "SELECT seq FROM events WHERE repo_key=? AND issue_id=? "
                "AND event_type='a2a_event' AND agent_type=? "
                f"AND status IN ({','.join('?' for _ in _statuses)})")
            _params = [repo_key, issue_id, agent_type, *_statuses]
            if _scene:
                _sql += " AND (scene_id=? OR scene_id IS NULL OR scene_id='')"
                _params.append(_scene)
            _sql += " ORDER BY seq ASC"
            c.execute(_sql, tuple(_params))
            rows = c.fetchall() or []
        return sorted({int(r[0]) for r in rows if r and r[0]})
    except Exception as _ae:
        _a2a_gate_degraded("dedup_unavailable", repo_key=repo_key, issue_id=issue_id,
                           agent=agent_type, exc=_ae, sink=degraded)
        return []


def _queued_a2a_events(repo_key: str, issue_id: str, agent_type: str,
                       degraded: dict | None = None) -> list:
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            c.execute(
                "SELECT seq, payload FROM events WHERE repo_key=? AND issue_id=? "
                "AND agent_type=? AND event_type='a2a_event' AND status='queued' "
                "ORDER BY seq ASC",
                (repo_key, issue_id, agent_type))
            rows = c.fetchall() or []
    except Exception as _qe:
        _a2a_gate_degraded("dedup_unavailable", repo_key=repo_key, issue_id=issue_id,
                           agent=agent_type, exc=_qe, sink=degraded)
        return []
    out = []
    for _seq, _raw in rows:
        _p = {}
        try:
            _p = json.loads(_raw or "{}")
        except Exception:
            _p = {}
        if not isinstance(_p, dict):
            _p = {}
        out.append({"seq": _seq, "payload": _p, "queue": _p.get("_a2a_queue") or {}})
    return out


def _cancel_superseded_queued_a2a(repo_key: str, issue_id: str, agent_type: str,
                                  context_key: str, reason: str,
                                  degraded: dict | None = None) -> list:
    cancelled = []
    if not context_key:
        return cancelled
    for _item in _queued_a2a_events(repo_key, issue_id, agent_type, degraded=degraded):
        _p = _item["payload"]
        _row_key = _a2a_context_key(
            str(_p.get("idempotency_key") or ""), str(_p.get("context") or ""))
        if _row_key != context_key:
            continue
        try:
            from src.domains.runtime.event_store import update_event_complete
            update_event_complete(_item["seq"], "cancelled",
                                  result=f"superseded by {reason}", exit_code=None)
            cancelled.append(_item["seq"])
            log.info(f"A2A: queued event cancelled (superseded by {reason}) seq={_item['seq']}")
        except Exception as _ce:
            log.warning(f"A2A: cancel superseded queued event failed seq={_item['seq']}: {_ce}")
    return cancelled


def _duplicate_a2a_original_refs(repo_key: str, existing_seq: int) -> dict:
    from src.domains.runtime.pipeline_status import (
        _UNAVAILABLE_RESULT_REF,
        _UNAVAILABLE_TASK_REF,
        load_segment_task_refs,
    )
    evt = {"seq": existing_seq, "agent": "", "status": "",
           "issue_id": "", "created_at": "", "idempotency_key": ""}
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            c.execute(
                "SELECT agent_type, status, issue_id, created_at, "
                "idempotency_key, payload FROM events "
                "WHERE repo_key=? AND seq=? LIMIT 1",
                (repo_key, existing_seq))
            row = c.fetchone()
        if row:
            try:
                _payload = json.loads(row[5] or "{}")
            except Exception:
                _payload = {}
            evt = {"seq": existing_seq, "agent": row[0] or "",
                   "status": row[1] or "", "issue_id": row[2] or "",
                   "created_at": row[3] or "",
                   "idempotency_key": _handoff_event_idempotency_key(
                       row[4], _payload)}
    except Exception as _re:
        try:
            from src.kernel import db_registry as _dbreg
            _route = _dbreg.route_of("runtime")
        except Exception as _rr:  
            _route = f"unavailable:{type(_rr).__name__}"
        log.warning(
            f"A2A #729: load original event failed seq={existing_seq}: "
            f"runtime domain read failed (route={_route} target_db=runtime "
            f"pid={os.getpid()} host={_host_label()}): {_re}")
    pair = (load_segment_task_refs([repo_key], [existing_seq]) or {}).get(existing_seq)
    if pair:
        evt["task_ref"] = pair[0]
        evt["result_ref"] = pair[1]
    else:
        evt["task_ref"] = dict(_UNAVAILABLE_TASK_REF)
        evt["result_ref"] = dict(_UNAVAILABLE_RESULT_REF)
    return evt


def _a2a_event_observed_head(repo_key: str, seq: int) -> str:
    """既有在途事件实际读取的 PR head（Issue #7640）。

    handoff 409 的 ``existing_seq`` 指向 dispatch 在途执行时，调用方需要知道该执行
    是否已覆盖最新提交；head 从事件 payload 按 ``observed_head_sha`` 同源规则取值，
    读不到返回空串（响应只少一个可选字段，不阻断拦截本身）。
    """
    if not (repo_key and int(seq or 0) > 0):
        return ""
    try:
        from src.kernel.db_registry import cursor_for
        from src.kernel.sha_snapshot import observed_head_sha_from_payload

        with cursor_for("runtime") as c:
            c.execute("SELECT payload FROM events WHERE repo_key=? AND seq=? LIMIT 1",
                      (repo_key, int(seq)))
            row = c.fetchone()
        if not row or not row[0]:
            return ""
        return observed_head_sha_from_payload(row[0])
    except Exception as exc:  # noqa: BLE001 - head 为诊断增量字段，读取失败不阻断 409
        log.warning(f"A2A #7640: read observed head failed "
                    f"repo={repo_key} seq={seq}: {exc}")
        return ""


def _a2a_force_resend_hint() -> str:
    return ("Use force=true to dispatch immediately — set it at the top level "
            '("force": true) or inside payload (payload.force=true); both are '
            "equivalent. Changing idempotency_key will not bypass this guard: "
            "the idempotency window key is issue+scene+agent.")


def _advance_a2a_issue_stage(repo_key: str, issue_number, agent_name: str,
                               context: str = "") -> None:
    try:
        from src.api.session_store import get_issue_stage
        _stage_info = get_issue_stage(repo_key, f"#{issue_number}")
        _current_stage = _stage_info["stage"] if _stage_info else ""
        _pipeline_next = {}
        try:
            _pipeline_next = _scene_node_order(repo_key, issue_number)
        except Exception as _cfg_err:
            log.warning(f"A2A: pipeline next-node resolution failed: {_cfg_err}")
            _pipeline_next = {}
        _stage_order = list(_pipeline_next.keys())
    except Exception as _pe:
        log.warning(f"A2A: pipeline order check failed: {_pe}")
        return

    try:
        from src.api.session_store import set_issue_stage
        _expected_next = _pipeline_next.get(_current_stage, "") if _pipeline_next else ""
        if agent_name == "done" or (_expected_next == "done" and agent_name not in (_stage_order or [])):
            _stage = "pending_review"
            log.info(f"A2A: last node completed → pending_review issue=#{issue_number} (awaiting user review)")
        else:
            _stage = agent_name if agent_name in ("vod", "issue", "coding", "qa", "sre", "pending_review", "done") else "issue"
        from src.domains.runtime.issues_center import set_issue_stage_with_pending_review_notify
        set_issue_stage_with_pending_review_notify(
            repo_key, f"#{issue_number}", _stage, agent_name, a2a_seq=None,
            review_points=(context or "").strip() or "流水线末节点已完成，请审核确认交付结果")
        log.info(f"A2A: issue_state updated issue=#{issue_number} stage={_stage} owner={agent_name}")
    except Exception as _e:
        log.warning(f"A2A: issue_state update failed: {_e}")


def _a2a_dedup_suggested_actions(agent_name: str, existing_seq: int = 0) -> list:
    _agent = agent_name or "<agent>"
    _existing = int(existing_seq or 0)
    return [
        {
            "action": "queue",
            "description": ("retry with queue=true to enqueue this handoff behind the "
                            f"active {_agent} event (existing_seq={_existing}); the queued "
                            "event is dispatched automatically after the active event "
                            "reaches a terminal state"),
            "params": {"queue": True},
            "expected_result": "skipped=queued, queued=true, queue_seq>0",
        },
        {
            "action": "allow_queue",
            "description": ("when the target node uses a takeover/placeholder dispatch, "
                            "also set allow_queue=true so the queued placeholder can be "
                            "claimed after the active event finishes"),
            "params": {"queue": True, "allow_queue": True},
            "expected_result": "skipped=queued",
        },
        {
            "action": "idempotency_key",
            "description": ("derive a stable idempotency_key from the source task id and "
                            "target agent (1-128 chars of [A-Za-z0-9_:.-]) so timeout/retry "
                            "reuses the same handoff instead of creating a duplicate"),
            "params": {"idempotency_key": f"<source_task_id>:{_agent}"},
            "expected_result": "same event seq returned or skipped=queued (safe retry)",
        },
    ]


def _a2a_trigger_channel(event_type: str) -> str:
    """Existing event type → caller-facing trigger channel.

    ``a2a``, ``issue_comment`` and ``issue_updated`` are named; any other or
    unbound event type normalizes to ``unknown`` so the response stays a closed
    vocabulary.
    """
    _et = str(event_type or "").strip()
    if _et == "a2a_event":
        return "a2a"
    if _et in ("issue_comment", "issue_updated"):
        return _et
    return "unknown"


def _audit_duplicate_a2a_skip(agent_name: str, repo_key: str, existing_seq: int):
    _orig = _duplicate_a2a_original_refs(repo_key, existing_seq)
    _existing_status = str((_orig or {}).get("status") or "")
    _reuse_seq = int(existing_seq or 0)
    try:
        from src.domains.runtime.event_store import append_skipped_event

        append_skipped_event(
            repo_key, "a2a_event", f"duplicate_a2a:{_reuse_seq}",
            detail=(f"target={agent_name} existing_seq={_reuse_seq} "
                    f"status={_existing_status}"),
            issue_id=str((_orig or {}).get("issue_id") or ""))
    except Exception as _se:
        log.warning(f"A2A: duplicate_a2a skip audit failed "
                    f"repo={repo_key} seq={_reuse_seq}: {_se}")


def _duplicate_a2a_skip_response(agent_name: str, repo_key: str, existing_seq: int,
                                 reason: str = "active_a2a_event", source_seq: int = 0,
                                 idempotency_key: str = ""):
    _orig = _duplicate_a2a_original_refs(repo_key, existing_seq)
    _existing_status = str((_orig or {}).get("status") or "")
    _reuse_seq = int(existing_seq or 0)
    _idem = _a2a_existing_event_idempotency_key(
        repo_key, existing_seq,
        idempotency_key or str((_orig or {}).get("idempotency_key") or ""))
    return _a2a_skip_response(
        "duplicate_a2a", agent=agent_name, source_seq=source_seq,
        reason=reason,
        message=(f"same issue+agent stage already has a running a2a event "
                 f"(agent={agent_name}, existing_seq={int(existing_seq or 0)}); "
                 "this handoff was NOT dispatched. Retry with queue=true to queue it "
                 "behind the active event (returns skipped=queued). "
                 + _a2a_force_resend_hint()),
        detail={"existing_seq": int(existing_seq or 0),
                "existing_status": _existing_status,
                "idempotency_key": _idem},
        extra={
            "queued": False, "existing_seq": existing_seq,
            "existing_status": _existing_status,
            "idempotency_key": _idem,
            "original_event": _orig,
        },
        idempotency_key=_idem,
        suggested_actions=_a2a_dedup_suggested_actions(agent_name, existing_seq),
        dedup_reason_code="duplicate_active_event",
        mirror_message_to_detail=True)


def _a2a_idempotent_message(kind: str, agent_name: str, existing_seq: int,
                            existing_status: str) -> str:
    _seq = int(existing_seq or 0)
    _state = str(existing_status or "unknown")
    _new_round_hint = " Only if a real new round is needed: " + _a2a_force_resend_hint()
    if kind == "active_dispatch":
        return (f"same issue+scene+agent already has an active a2a event "
                f"(agent={agent_name}, existing_seq={_seq}, status={_state}); this "
                "retry was treated as already dispatched and created no task — do NOT "
                "retry." + _new_round_hint)
    if kind == "duplicate_fingerprint":
        return (f"same issue+agent+payload fingerprint was already dispatched "
                f"(existing_seq={_seq}, status={_state}); this retry was treated as "
                "already dispatched and created no task — do NOT retry." + _new_round_hint)
    if kind == "duplicate_dispatch_key":
        return (f"same (repo, pr, head_sha) a2a handoff was already dispatched or "
                f"in flight (existing_seq={_seq}, status={_state}); this retry was "
                "treated as already dispatched and created no second executable "
                "event — do NOT retry." + _new_round_hint)
    return (f"same issue+scene+agent handoff was already dispatched within the "
            f"idempotency window (agent={agent_name}, existing_seq={_seq}, "
            f"status={_state}); this retry was treated as already dispatched and "
            "created no task — do NOT retry." + _new_round_hint)


def _a2a_idempotent_dispatch_response(
        kind: str, *, repo_key: str, issue_number, agent_name: str,
        existing_seq: int, existing_status: str, detail: dict,
        extra: dict, message: str, idempotency_key: str = "") -> JSONResponse:
    _seq = int(existing_seq or 0)
    _status = str(existing_status or "")
    _detail = dict(detail or {})
    _extra = dict(extra or {})
    _idem = _a2a_existing_event_idempotency_key(
        repo_key, _seq, idempotency_key or str(
            _detail.get("idempotency_key") or _extra.get("idempotency_key") or ""))
    _detail["existing_seq"] = _seq
    _detail["existing_status"] = _status
    _detail["idempotency_key"] = _idem
    _details = {
        **_detail,
        "already_dispatched": True,
        "existing_seq": _seq,
        "existing_status": _status,
        "idempotency_key": _idem,
        "reason_code": "already_dispatched",
        "dedup_kind": kind,
    }
    _content = {
        "status": "ok",
        "seq": _seq,
        "agent": agent_name,
        "ok": True,
        "handoff_result": HANDOFF_RESULT_OK,
        "source_seq": 0,
        "accepted": True,
        "acceptance_status": "accepted",
        "dispatched": False,
        "idempotent": True,
        "duplicated": True,
        "already_dispatched": True,
        "existing_seq": _seq,
        "existing_status": _status,
        "idempotency_key": _idem,
        "reason_code": "already_dispatched",
        "reason": message,
        "message": message,
        "detail": _detail,
        "details": _details,
        "retryable": False,
        "queue": False,
        "repo_key": repo_key,
        "dedup_kind": kind,
    }
    if _seq > 0:
        _content["event_seq"] = _seq
    for _key in ("dedup_reason", "dup_of", "handoff_seq", "fingerprint",
                 "original_event", "active_event", "downstream_event",
                 "event_type", "stage_key", "pending_claim",
                 "reused", "superseded_old"):
        _val = _extra.get(_key)
        if _val not in (None, "", [], {}):
            _content[_key] = _val
            _details.setdefault(_key, _val)
    if _extra.get("reused") is True:
        _content["reused"] = True
        _content.setdefault("superseded_old", list(_extra.get("superseded_old") or []))
        _details.setdefault("reused", True)
        _details.setdefault("superseded_old", _content["superseded_old"])
    if _seq > 0:
        _content["event"] = _a2a_event_payload(
            _seq, _status, agent_name, f"#{issue_number}" if issue_number else "")
    else:
        _content["existing_seq"] = 0
        _content["existing_status"] = _status or "pending"
    return JSONResponse(status_code=200, content=_content)


def _a2a_guard_skip_response(repo_key: str, issue_number, agent_name: str,
                             scene_id: str, kind: str, info: dict,
                             idempotency_key: str = "") -> JSONResponse:
    from src.api.a2a_dispatch_guard import (
        ISSUE_NODE_INFLIGHT_REASON, record_skip, detect_dispatch_storm,
        window_key as _guard_window_key)
    _seq = int((info or {}).get("seq") or 0)
    _wkey = _guard_window_key(issue_number, scene_id, agent_name)
    _existing_status = str((info or {}).get("status") or "")
    _idem = _a2a_existing_event_idempotency_key(
        repo_key, _seq,
        idempotency_key or str((info or {}).get("idempotency_key") or ""))
    _extra = {"queued": False, "scene": scene_id, "window_key": _wkey,
              "existing_seq": _seq, "existing_status": _existing_status,
              "idempotency_key": _idem}
    _resp_detail = {"existing_seq": _seq, "existing_status": _existing_status,
                    "idempotency_key": _idem}
    _status = "ok"
    _mutex_reason = str((info or {}).get("mutex_reason") or "")
    if kind == "downstream_running":
        _reason = f"downstream_running:{_seq}"
        _detail = (f"target={agent_name} downstream={info.get('agent', '')} "
                   f"seq={_seq} status={info.get('status', '')}")
        _resp_detail.update({"downstream_agent": info.get("agent", ""),
                             "status": info.get("status", ""),
                             "existing_status": info.get("status", "")})
        
        
        
        _status = "not_queued"
        _extra.update(
            downstream_event=info, queueable=True, retry_with_queue=True,
            dedup_reason="active",
            action="retry_with_queue_true",
            message=f"same issue already has a running downstream event "
                    f"('{info.get('agent', '')}' seq={_seq}); this handoff was "
                    f"NOT queued and NOT dispatched. Retry with queue=true to "
                    f"queue it behind the blocking event. "
                    + _a2a_force_resend_hint())
    elif kind == "duplicate_fingerprint":
        _reason = f"duplicate_fingerprint:{_seq}"
        _detail = (f"target={agent_name} fingerprint={info.get('fingerprint', '')} "
                   f"existing_seq={_seq} dup_of={_seq} dedup_reason=fingerprint "
                   f"status={info.get('status', '')}")
        _resp_detail["status"] = info.get("status", "")
        _resp_detail["existing_status"] = info.get("status", "")
        _extra.update(
            existing_seq=_seq, fingerprint=info.get("fingerprint", ""),
            dup_of=int((info or {}).get("dup_of") or _seq or 0),
            handoff_seq=int((info or {}).get("handoff_seq") or _seq or 0),
            dedup_reason=str((info or {}).get("dedup_reason") or "fingerprint"),
            message="same issue+agent+payload fingerprint already dispatched within "
                    "the idempotency window; duplicate dispatch dropped (no second "
                    "task created). Use force=true to dispatch a new round. "
                    + _a2a_force_resend_hint(),
            original_event=_duplicate_a2a_original_refs(repo_key, _seq))
    elif kind == "active_dispatch":
        _reason = f"active_dispatch:{_seq}"
        _detail = (f"target={agent_name} scene={scene_id} active_seq={_seq} "
                   f"status={info.get('status', '')}")
        _resp_detail["status"] = info.get("status", "")
        _resp_detail["existing_status"] = info.get("status", "")
        _extra.update(
            existing_seq=_seq, active_event=info, dedup_reason="active",
            message=f"same issue+scene+agent already has an active a2a event "
                    f"(agent={agent_name}, existing_seq={_seq}); dispatch skipped to "
                    "avoid a duplicate idle run. Retry with queue=true to queue it "
                    "behind the active event (returns skipped=queued). "
                    + _a2a_force_resend_hint())
    elif kind == "cross_channel_active":
        # Issue #5119：同 Issue 同阶段已有 issue_updated/a2a 在跑（共用
        # event_active_guard 抢占），本路跳过并复用已有执行，不新建 runtime。
        # Issue #7613：Issue 级在途互斥（issue_node_inflight_mutex）下 queue=true
        # 也无法入队，响应按 mutex_reason 分型给出 queue_allowed=false。
        # Issue #7776：结构化回传持有者通道/agent/状态与建议动作，调用方可直接
        # 判断等待或跳过，无需解析文案。
        _reason = f"cross_channel_active:{_seq}"
        _existing_state = str(info.get("status") or "")
        _queue_allowed = _mutex_reason != ISSUE_NODE_INFLIGHT_REASON
        _trigger_channel = _a2a_trigger_channel((info or {}).get("event_type", ""))
        _agent_type = str((info or {}).get("agent") or agent_name or "")
        _existing_status = str((info or {}).get("status") or "")
        _mutex_reason = str((info or {}).get("mutex_reason") or "")
        _channel_fields = {
            "agent_type": _agent_type,
            "trigger_channel": _trigger_channel,
            "suggested_action": "wait_or_skip",
        }
        _detail = (f"target={agent_name} stage={info.get('stage_key', '')} "
                   f"existing_seq={_seq} existing_state={_existing_state} "
                   f"queue_allowed={'true' if _queue_allowed else 'false'} "
                   f"mutex_reason={_mutex_reason} "
                   f"event_type={info.get('event_type', '')} "
                   f"agent_type={_agent_type} trigger_channel={_trigger_channel} "
                   f"status={_existing_status}")
        _resp_detail.update({
            "existing_status": info.get("status", ""),
            "status": _existing_status,
            "existing_state": _existing_state,
            "queue_allowed": _queue_allowed,
            "mutex_reason": _mutex_reason,
            "event_type": info.get("event_type", ""),
            "stage_key": info.get("stage_key", ""),
            **_channel_fields,
        })
        if _seq <= 0:
            _resp_detail["pending_claim"] = True
        _extra.update(
            existing_seq=_seq, existing_status=_existing_status,
            active_event=info, stage_key=info.get("stage_key", ""),
            pending_claim=_seq <= 0, **_channel_fields,
            existing_state=info.get("status", ""),
            queue_allowed=_queue_allowed,
            mutex_reason=_mutex_reason)
        # Issue #6892 / #7120：issue 与 coding 节点在途互斥不可排队（入队会再落
        # 一条在途事件）；清除排队提示，避免与 suggested_action 自相矛盾。
        if _mutex_reason in ("coding_node_inflight_mutex",
                             "issue_node_inflight_mutex"):
            _extra.update(queueable=False, retry_with_queue=False)
            if _mutex_reason == "coding_node_inflight_mutex":
                _task = str(info.get("inflight_task_id") or "")
                _branch = str(info.get("inflight_branch") or "")
                _where = (f"task_id={_task or '未创建（排队中）'}"
                          + (f", branch={_branch}" if _branch else ""))
                _resp_detail.update({"inflight_task_id": _task,
                                     "inflight_branch": _branch,
                                     "mutex_reason": _mutex_reason})
                _extra.update(
                    inflight_task_id=_task, inflight_branch=_branch,
                    mutex_reason=_mutex_reason, dedup_reason="active",
                    message=(f"同一 Issue 已有在途编码会话（existing_seq={_seq}, "
                             f"{_where}）；本次派发未执行，避免两个编码会话重复交付。"
                             "请等待在途会话结束，勿并发重试。"))
            else:
                _resp_detail["mutex_reason"] = _mutex_reason
                _extra.update(
                    mutex_reason=_mutex_reason, dedup_reason="active",
                    message=(f"same issue already has an in-flight issue-stage event "
                             f"(existing_seq={_seq}, trigger_channel={_trigger_channel}, "
                             f"agent={_agent_type}); this handoff was NOT dispatched and "
                             "NOT queued. Wait for the existing event to reach a terminal "
                             "state (downstream advances with it) or skip this handoff; "
                             "do not retry with queue=true. "
                             + _a2a_force_resend_hint()))
        else:
            _extra.update(
                queueable=True, retry_with_queue=True,
                action="retry_with_queue_true",
                message=f"same issue+agent stage already has a running event from another "
                        f"trigger channel ({_trigger_channel}; agent={_agent_type}, "
                        f"existing_seq={_seq}); duplicate dispatch skipped and the existing "
                        "execution is reused. Wait for the existing event to reach a "
                        "terminal state (downstream advances with it) or skip this "
                        "handoff; retry with queue=true to queue it behind the blocking "
                        "execution (returns skipped=queued). "
                        + _a2a_force_resend_hint())
    else:
        _reason = f"duplicate_key:{_seq}"
        _dedup_reason = str((info or {}).get("dedup_reason") or "window")
        _extra.update({
            "dup_of": int((info or {}).get("dup_of") or _seq or 0),
            "handoff_seq": int((info or {}).get("handoff_seq") or _seq or 0),
            "dedup_reason": _dedup_reason,
        })
        if (info or {}).get("reused"):
            _extra["reused"] = True
            _extra["superseded_old"] = list(info.get("superseded_old") or [])
        elif (info or {}).get("superseded_old"):
            _extra["superseded_old"] = list(info.get("superseded_old") or [])
        _detail = (f"target={agent_name} scene={scene_id} existing_seq={_seq} "
                   f"dup_of={_seq} dedup_reason={_dedup_reason} "
                   f"fingerprint={info.get('fingerprint', '')} "
                   f"existing_status={info.get('status', '')} "
                   f"created_at={info.get('created_at', '')}")
        _resp_detail["status"] = info.get("status", "")
        _resp_detail["existing_status"] = info.get("status", "")
        if info.get("fingerprint"):
            _resp_detail["fingerprint"] = info.get("fingerprint")
        _extra.update(
            existing_seq=_seq,
            message="same issue+scene+agent already dispatched within the "
                    "idempotency time window; duplicate dispatch dropped. "
                    + _a2a_force_resend_hint(),
            original_event=_duplicate_a2a_original_refs(repo_key, _seq))
    # Issue #7640：409 冲突响应附既有执行的 head，调用方可判断是否覆盖最新提交。
    _observed_head = _a2a_event_observed_head(repo_key, _seq)
    if _observed_head:
        _resp_detail["observed_head_sha"] = _observed_head
        _extra["observed_head_sha"] = _observed_head
    _queueable = kind in _A2A_QUEUEABLE_SKIPS
    if str((info or {}).get("mutex_reason") or "") in (
            "coding_node_inflight_mutex", "issue_node_inflight_mutex"):
        # 编码/issue 节点在途互斥不可排队：入队会再落一条在途事件。
        _queueable = False
    if kind in ("downstream_running", "active_dispatch", "cross_channel_active"):
        _extra.setdefault("dedup_reason_code", "duplicate_active_event")
    _idempotent = kind in _A2A_IDEMPOTENT_DISPATCH_KINDS
    if _idempotent:
        _extra["message"] = _a2a_idempotent_message(
            kind, agent_name, _seq, str(_resp_detail.get("status", "") or ""))
    record_skip(repo_key, issue_number, agent_name, _reason, detail=_detail)
    detect_dispatch_storm(repo_key, issue_number, agent_name, upcoming=0)
    log.info(f"A2A #1770: dispatch skipped — issue=#{issue_number} agent={agent_name} "
             f"reason={_reason}")
    if _idempotent:
        return _a2a_idempotent_dispatch_response(
            kind, repo_key=repo_key, issue_number=issue_number, agent_name=agent_name,
            existing_seq=_seq, existing_status=str(_resp_detail.get("status", "") or ""),
            detail=_resp_detail, extra=_extra, message=_extra["message"],
            idempotency_key=_idem)
    return _a2a_skip_response(
        kind, agent=agent_name, reason=_reason, status=_status,
        message=str(_extra.get("message", "") or ""),
        detail=_resp_detail, extra=_extra,
        idempotency_key=_idem,
        suggested_actions=(
            _a2a_dedup_suggested_actions(agent_name, _seq) if _queueable else None),
        dedup_reason_code=str(_extra.get("dedup_reason_code", "") or ""),
        mirror_message_to_detail=_queueable,
        status_code=409 if kind in _A2A_CONFLICT_SKIPS else 200,
        error_code=a2a_gate_error_code(kind),
        repo_key=repo_key,
        reason_code=_A2A_SKIP_REASON_CODES.get(kind, kind), retryable=True,
        queue=_queueable)


def _qa_verdict_dispatch_markers(gate: dict) -> dict:
    if not isinstance(gate, dict):
        return {}
    from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
        REASON_BASELINE_EVIDENCE_CHANGED,
        REASON_VERDICT_MUSTFIX_UNRESOLVED,
        REASON_VERDICT_SUPERSEDED,
    )
    _reason = str(gate.get("reason") or "")
    # Issue #7686：基线证据冲突同步派发——写入 _qa_dispatch_baseline_* 键，
    # 供 find_coding_dispatch_for_baseline_evidence 读侧去重匹配。
    if _reason == REASON_BASELINE_EVIDENCE_CHANGED:
        return {
            "_qa_dispatch_baseline_head_sha": str(gate.get("live_head_sha") or ""),
            "_qa_dispatch_baseline_base_sha": str(gate.get("live_base_sha") or ""),
            "_qa_dispatch_baseline_mergeable": gate.get("mergeable"),
            "_qa_dispatch_baseline_conflict_passed": gate.get("conflict_passed"),
        }
    if _reason not in (
            "verdict_fail_dispatch", REASON_VERDICT_MUSTFIX_UNRESOLVED,
            REASON_VERDICT_SUPERSEDED):
        return {}
    if str(gate.get("verdict") or "") not in ("pass", QA_VERDICT_PASS_WITH_MUSTFIX, "fail"):
        return {}
    try:
        verdict_seq = int(gate.get("verdict_seq") or 0)
    except (TypeError, ValueError):
        verdict_seq = 0
    if verdict_seq <= 0:
        return {}
    return {"_qa_verdict_seq": verdict_seq,
            "_qa_verdict": str(gate.get("verdict") or ""),
            "_qa_verdict_head_sha": str(gate.get("verdict_head_sha") or ""),
            "_qa_verdict_live_head_sha": str(gate.get("live_head_sha") or "")}


def _qa_verdict_force_guidance() -> dict:
    return {
        "switch": "force=true",
        "placement": ("顶层 force（body 顶层）或 payload.force=true，二者等价，"
                      "任一处为 true 即越过本门禁立即派发"),
        "usage": ("仅在确认本次交办不改代码（纯 rebase/squash/基线同步/门禁维护）"
                  "或已人工核实无需重新修复时才使用；正常工序交办优先在 payload 标注 "
                  "task_kind=procedure 或 context 明示『未引入任何代码改动』，"
                  "守卫会自动放行"),
        "boundary": ("force 只越过派发去重门禁，不改变 QA 结论、不修复真实 head 不一致，"
                     "也不代表 QA Required 已处理；不得用于掩盖未完成的代码修复，"
                     "滥用会重复派发 coding 代码修复"),
        "audit": ("force=true 越过本门禁时写审计留痕：a2a_force_handoff + "
                  "a2a_qa_verdict_force_bypass（含 verdict_seq/verdict_head/live_head）"),
    }


def _qa_verdict_procedure_hint() -> str:
    return ("纯 rebase/squash 等不改代码工序：在 payload 传 task_kind=procedure，"
            "或在 context 同时写明 rebase/squash 等工序且『未引入任何代码改动』，"
            "守卫在 QA pass + head 一致时直接放行，无需 force")


def _qa_verdict_reanchor_guidance() -> dict:
    return {
        "switch": "payload.head_sha=<worktree HEAD>",
        "placement": "payload.head_sha（也接受 worktree_head_sha / delivery_sha）",
        "usage": ("当 verdict=pass 且 worktree HEAD 与远端 PR head.sha 指向同一提交时，"
                  "在 payload 传 head_sha；守卫据此重锚对齐并放行"),
        "boundary": ("重锚只改变对齐判定锚点，不改变 QA 结论；锚点无法证明与远端 head "
                     "一致时 fail-open 放行并留断言日志，绝不静默派发过期代码"),
    }


def _qa_verdict_suggestion_request_qa_review(pr_number) -> dict:
    return {
        "action": "request_qa_review",
        "params": {"agent": "qa",
                   "payload": {"pr_number": str(pr_number or ""),
                               "context": "同 head 复审：确认本轮是否出现新的 Required 发现"}},
        "description": ("同 head 已有 pass 结论；已发现新的 Required 时，先让 QA 在同一 "
                        "head 上产出一轮新结论"),
        "expected_result": ("QA 产出晚于旧 pass 的新 verdict；新结论含未解决 Required 时 "
                            "coding 交办放行（reason=qa_verdict_superseded_dispatch），"
                            "否则维持本拒绝"),
    }


def _qa_verdict_suggestion_reanchor() -> dict:
    return {
        "action": "reanchor_head",
        "params": {"payload": {"head_sha": "<worktree HEAD>"}},
        "description": ("worktree HEAD 与远端 PR head 指向同一提交时，用该提交显式"
                        "重锚对齐判定"),
        "expected_result": ("对齐即放行（reason=head_anchor_aligned_reanchor）；无法证明"
                            "一致时 fail-open 并留断言日志"),
    }


def _qa_verdict_suggestion_procedure() -> dict:
    return {
        "action": "procedure_dispatch",
        "params": {"payload": {"task_kind": "procedure"}},
        "description": "纯 rebase/squash/基线同步等不改代码的交办",
        "expected_result": ("放行（reason=qa_verdict_procedure_dispatch），不进入代码修复"
                            "去重阻断"),
    }


def _qa_verdict_suggestion_force() -> dict:
    return {
        "action": "force_dispatch",
        "params": {"force": True},
        "description": "人工确认本次交办无需重新代码修复时，越过本门禁立即派发",
        "expected_result": ("派发并写 a2a_force_handoff / a2a_qa_verdict_force_bypass 审计；"
                            "不改变 QA 结论、不代表 Required 已处理"),
    }


def _qa_verdict_suggestion_wait(existing_seq) -> dict:
    return {
        "action": "wait_existing",
        "params": {"existing_seq": int(existing_seq or 0)},
        "description": "同一轮 fail verdict 已派发过 coding",
        "expected_result": ("等待该 coding 事件到终态，由新一轮 QA 结论决定后续；同一轮不再"
                            "重复派发"),
    }


def _qa_verdict_suggestion_retry_qa() -> dict:
    return {
        "action": "retry_qa",
        "params": {"agent": "qa"},
        "description": "QA 会话被基础设施中断，不是审查结论",
        "expected_result": "重试 QA 会话（可重试，非审查失败）；coding 整改不派发",
    }


def _qa_verdict_suggestions(kind: str, gate_reason: str, pr_number,
                            existing_seq=0) -> list:
    from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
        REASON_POLICY_BLOCKED, REASON_VERDICT_INCONCLUSIVE,
    )

    if gate_reason == REASON_VERDICT_INCONCLUSIVE:
        return [_qa_verdict_suggestion_retry_qa(),
                _qa_verdict_suggestion_force()]
    if gate_reason == QA_INFRA_ERROR_RETRY_REASON:
        return [_qa_verdict_suggestion_retry_qa()]
    if gate_reason == REASON_POLICY_BLOCKED:
        return []
    if kind == "dedupe":
        return [_qa_verdict_suggestion_wait(existing_seq),
                _qa_verdict_suggestion_force()]
    return [_qa_verdict_suggestion_request_qa_review(pr_number),
            _qa_verdict_suggestion_reanchor(),
            _qa_verdict_suggestion_procedure(),
            _qa_verdict_suggestion_force()]


def _a2a_qa_verdict_skip_response(repo_key: str, issue_number, agent_name: str,
                                  gate: dict, pr_number,
                                  source_seq: int = 0) -> JSONResponse:
    from src.api.a2a_dispatch_guard import record_skip, detect_dispatch_storm
    from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
        REASON_POLICY_BLOCKED,
        REASON_VERDICT_INCONCLUSIVE,
        REASON_VERDICT_MUSTFIX_DUPLICATE,
    )

    kind = str((gate or {}).get("action") or "")
    gate_reason = str((gate or {}).get("reason") or "")
    verdict_seq = int((gate or {}).get("verdict_seq") or 0)
    verdict_head = str((gate or {}).get("verdict_head_sha") or "")
    live_head = str((gate or {}).get("live_head_sha") or "")
    verdict_issue = str((gate or {}).get("verdict_issue_number") or "")
    verdict_at = str((gate or {}).get("verdict_created_at") or "")
    _origin_extra = {"verdict_issue_number": verdict_issue,
                     "verdict_created_at": verdict_at}
    _force_guide = _qa_verdict_force_guidance()
    _procedure_hint = _qa_verdict_procedure_hint()
    response_detail = None
    criterion = ""
    skip_message = ""
    skip_reason_code = ""
    skip_retryable = None
    _reanchor = _qa_verdict_reanchor_guidance()
    _anchor_extra = {
        "compared_head_sha": str((gate or {}).get("compared_head_sha") or verdict_head),
        "compared_live_head_sha": str((gate or {}).get("compared_live_head_sha") or live_head),
        "head_anchor": str((gate or {}).get("head_anchor_sha") or ""),
        "head_anchor_source": str((gate or {}).get("head_anchor_source") or ""),
        "adopted_tip_sha": str((gate or {}).get("adopted_tip_sha") or ""),
        "pushed_commit_sha": str((gate or {}).get("pushed_commit_sha") or ""),
        "reanchor": _reanchor,
    }
    _suggestions = _qa_verdict_suggestions(
        kind, gate_reason, pr_number, int((gate or {}).get("existing_seq") or 0))
    if kind == "dedupe":
        _mustfix_dup = (gate_reason == REASON_VERDICT_MUSTFIX_DUPLICATE)
        reason = (f"{REASON_VERDICT_MUSTFIX_DUPLICATE}:{verdict_seq}"
                  if _mustfix_dup else f"qa_verdict_duplicate:{verdict_seq}")
        skipped = (REASON_VERDICT_MUSTFIX_DUPLICATE if _mustfix_dup
                   else "qa_verdict_duplicate")
        error_code = ("A2A_QA_VERDICT_MUSTFIX_DUPLICATE" if _mustfix_dup
                      else "A2A_QA_VERDICT_DUPLICATE")
        _existing = int((gate or {}).get("existing_seq") or 0)
        detail = (f"target={agent_name} pr=#{pr_number} verdict_seq={verdict_seq} "
                  f"verdict={gate.get('verdict') or ''} "
                  f"head={verdict_head[:12]} existing_seq={_existing} "
                  f"verdict_issue=#{verdict_issue or '-'} verdict_at={verdict_at or '-'}")
        criterion = (
            "同一轮含未闭环必修的 QA 结论（按 verdict_seq + head_sha）已派发过 "
            "coding 修复，同轮幂等去重；新一轮结论或 head 变化后可再次派发"
            if _mustfix_dup else
            "同一轮 QA fail verdict（按 verdict_seq + head_sha）已派发过 "
            "coding 代码修复，幂等键 repo+pr+head_sha+verdict 命中；"
            "重复派发会被丢弃")
        extra = {"existing_seq": _existing,
                 "pr_number": str(pr_number or ""),
                 "verdict_seq": verdict_seq,
                 "verdict": gate.get("verdict") or "",
                 "head_sha": verdict_head,
                 "verdict_head": verdict_head,
                 "pr_live_head": live_head,
                 "aligned": True,
                 "criterion": criterion,
                 "mustfix_unresolved": int(gate.get("mustfix_unresolved") or 0),
                 "mustfix_summary": str(gate.get("mustfix_summary") or ""),
                 "force": _force_guide,
                 "procedure_hint": _procedure_hint,
                 "conflict_reason": skipped,
                 "suggestion": _suggestions,
                 **_anchor_extra, **_origin_extra}
    elif gate_reason == QA_INFRA_ERROR_RETRY_REASON:
        reason = f"qa_verdict_infra_error_retry:{verdict_seq}"
        skipped = "qa_verdict_infra_error_retry"
        error_code = "A2A_QA_VERDICT_INFRA_ERROR"
        detail = (f"target={agent_name} pr=#{pr_number} verdict_seq={verdict_seq} "
                  f"verdict=infra_error "
                  f"cause={gate.get('infra_cause') or '-'} "
                  f"duration={gate.get('infra_duration') if gate.get('infra_duration') is not None else '-'} "
                  f"reason_code={gate.get('infra_reason_code') or '-'} "
                  f"verdict_issue=#{verdict_issue or '-'} verdict_at={verdict_at or '-'}")
        response_detail = {
            "verdict": QA_VERDICT_INFRA_ERROR,
            "reason_code": gate.get("infra_reason_code") or "",
            "cause": gate.get("infra_cause") or "",
            "signal": gate.get("infra_signal") or "",
            "duration": gate.get("infra_duration"),
            "retry_agent": "qa",
        }
        
        skip_message = ("QA session was interrupted by infrastructure "
                        "(SIGHUP/sandbox_evict/exit_code=-1), not a review "
                        "verdict; coding remediation was NOT dispatched, retry QA.")
        skip_reason_code = gate.get("infra_reason_code") or ""
        skip_retryable = True
        criterion = ("QA 会话被基础设施中断（SIGHUP/sandbox_evict/exit_code=-1），"
                     "并非审查结论；不派发 coding 整改，请重试 QA（retry_qa）")
        extra = {"existing_seq": 0,
                 "pr_number": str(pr_number or ""),
                 "verdict_seq": verdict_seq,
                 "verdict": QA_VERDICT_INFRA_ERROR,
                 "criterion": criterion,
                 "infra_cause": gate.get("infra_cause") or "",
                 "infra_signal": gate.get("infra_signal") or "",
                 "duration": gate.get("infra_duration"),
                 "next_step": "retry_qa",
                 "conflict_reason": skipped,
                 "suggestion": _suggestions,
                 **_origin_extra}
    elif gate_reason == REASON_POLICY_BLOCKED:
        reason = f"qa_policy_blocked:{verdict_seq}"
        skipped = "qa_policy_blocked"
        error_code = "A2A_QA_VERDICT_POLICY_BLOCKED"
        detail = (f"target={agent_name} pr=#{pr_number} verdict_seq={verdict_seq} "
                  f"verdict=policy_blocked "
                  f"verdict_issue=#{verdict_issue or '-'} verdict_at={verdict_at or '-'}")
        response_detail = {
            "verdict": QA_VERDICT_POLICY_BLOCKED,
            "reason_code": QA_POLICY_BLOCKED_REASON,
            "next_step": "inspect_policy_audit",
        }
        skip_message = ("QA session was blocked by the platform policy gate "
                        "(prompt injection / command guard), not a review "
                        "finding; coding remediation was NOT dispatched.")
        skip_reason_code = QA_POLICY_BLOCKED_REASON
        skip_retryable = False
        criterion = ("QA 会话被平台策略门禁确定性拦截，不是 QA 审查发现；"
                     "不派发 coding 整改，请先检查策略审计")
        extra = {"existing_seq": 0,
                 "pr_number": str(pr_number or ""),
                 "verdict_seq": verdict_seq,
                 "verdict": QA_VERDICT_POLICY_BLOCKED,
                 "criterion": criterion,
                 "next_step": "inspect_policy_audit",
                 "conflict_reason": skipped,
                 "suggestion": _suggestions,
                 **_origin_extra}
    elif gate_reason == REASON_VERDICT_INCONCLUSIVE:
        reason = f"qa_verdict_inconclusive:{verdict_seq}"
        skipped = "qa_verdict_inconclusive"
        error_code = "A2A_QA_VERDICT_INCONCLUSIVE"
        _evidence_status = str((gate or {}).get("evidence_status") or "")
        _evidence_basis = str((gate or {}).get("evidence_basis") or "")
        detail = (f"target={agent_name} pr=#{pr_number} verdict_seq={verdict_seq} "
                  f"evidence_status={_evidence_status or '-'} "
                  f"basis={_evidence_basis or '-'} "
                  f"verdict_issue=#{verdict_issue or '-'} verdict_at={verdict_at or '-'}")
        response_detail = {
            "verdict": "",
            "reason_code": "qa_verdict_inconclusive",
            "evidence_status": _evidence_status,
            "evidence_basis": _evidence_basis,
            "next_step": "retry_qa",
            "retry_agent": "qa",
        }
        skip_message = (
            "latest QA event is not a terminal structured verdict "
            f"(seq={verdict_seq} status={_evidence_status or '-'}): its text is "
            "worker progress/heartbeat, not a review conclusion; coding "
            "remediation was NOT dispatched. Retry QA or handle manually.")
        skip_reason_code = "qa_verdict_inconclusive"
        skip_retryable = True
        criterion = ("最新 QA 事件仍在运行，或是没有结构化结论的失败会话"
                     "（其文本是 worker 心跳/进度快照，不是审查结论）；"
                     "不派发 coding 整改，请重试 QA 或人工处理")
        extra = {"existing_seq": 0,
                 "pr_number": str(pr_number or ""),
                 "verdict_seq": verdict_seq,
                 "verdict": "",
                 "evidence_status": _evidence_status,
                 "evidence_basis": _evidence_basis,
                 "criterion": criterion,
                 "next_step": "retry_qa",
                 "conflict_reason": skipped,
                 "suggestion": _suggestions,
                 **_origin_extra}
    else:
        reason = f"qa_verdict_head_aligned:{verdict_seq}"
        skipped = "qa_verdict_head_aligned"
        error_code = "A2A_QA_VERDICT_ALIGNED"
        detail = (f"target={agent_name} pr=#{pr_number} verdict_seq={verdict_seq} "
                  f"verdict={gate.get('verdict') or ''} "
                  f"head={verdict_head[:12]} live_head={live_head[:12]} "
                  f"verdict_issue=#{verdict_issue or '-'} verdict_at={verdict_at or '-'}")
        criterion = ("最新 QA 结论为 pass，且 verdict 依据的 head "
                     "(verdict_head) 与 PR 当前 live head 一致 → 该 head "
                     "已审完，默认不再派发 coding 代码修复（aligned=true）；"
                     "仅拒绝「代码修复去重」，编辑工序不在此列")
        extra = {"existing_seq": 0,
                 "pr_number": str(pr_number or ""),
                 "verdict_seq": verdict_seq,
                 "verdict": gate.get("verdict") or "",
                 "head_sha": verdict_head,
                 "verdict_head": verdict_head,
                 "pr_live_head": live_head,
                 "aligned": True,
                 "criterion": criterion,
                 "force": _force_guide,
                 "procedure_hint": _procedure_hint,
                 "conflict_reason": skipped,
                 "suggestion": _suggestions,
                 **_anchor_extra, **_origin_extra}
    if gate_reason in (QA_INFRA_ERROR_RETRY_REASON, REASON_VERDICT_INCONCLUSIVE):
        message = skip_message
    else:
        message = (f"{reason} — {criterion}. "
                   f"工序放行：{_procedure_hint}. "
                   f"重锚自愈：{_reanchor.get('switch')}（{_reanchor.get('placement')}）。 "
                   f"确需重派：{_force_guide.get('switch')}（{_force_guide.get('placement')}），"
                   f"仅越过派发去重门禁，不改 QA 结论、不修复真实 head 不一致，越界写审计留痕。")
        extra["error"] = message
    record_skip(repo_key, issue_number, agent_name, reason, detail=detail)
    try:
        detect_dispatch_storm(repo_key, issue_number, agent_name, upcoming=0)
    except Exception as _se:
        log.warning(f"A2A #5034: storm detection failed: {_se}")
    log.info(f"A2A #5034: coding dispatch gated — issue=#{issue_number} "
             f"agent={agent_name} pr=#{pr_number} reason={reason} "
             f"verdict_issue=#{verdict_issue or '-'} verdict_at={verdict_at or '-'}")
    _qa_verdict_dup = skipped in ("qa_verdict_duplicate", "qa_verdict_head_aligned")
    _extra_qv = dict(extra or {})
    if _qa_verdict_dup:
        _extra_qv["duplicated"] = True
        _extra_qv["existing_seq"] = int((gate or {}).get("existing_seq") or 0)
    return _a2a_skip_response(
        skipped, agent=agent_name, reason=reason, extra=_extra_qv,
        detail=response_detail, message=message,
        error_message=message, mirror_message_to_detail=True,
        reason_code=skip_reason_code, retryable=skip_retryable,
        details={"conflict_reason": skipped, "suggestion": list(_suggestions)},
        error_code=error_code, repo_key=repo_key, source_seq=int(source_seq or 0))


def _a2a_target_repo_skip_response(repo_key: str, issue_number, agent_name: str,
                                   gate: dict, source_seq: int = 0) -> JSONResponse:
    from src.api.a2a_dispatch_guard import record_skip, detect_dispatch_storm

    reason = str((gate or {}).get("reason") or "target_repo_capability_mismatch")
    skipped = (reason if reason in ("target_repo_capability_mismatch",
                                    "target_repo_fallback_issue",
                                    "target_repo_requirements_unverified")
               else "target_repo_capability_mismatch")
    missing_langs = list((gate or {}).get("missing_languages") or [])
    missing_mods = list((gate or {}).get("missing_modules") or [])
    unverified_mods = list((gate or {}).get("unverified_modules") or [])
    target_repo = str((gate or {}).get("target_repo") or "")
    target_branch = str((gate or {}).get("target_branch") or "")
    if reason == "target_repo_requirements_unverified":
        hint = ("目标实现仓已声明，但 Spec 的 Affected Modules 为无法自动探测的描述性"
                "模块，无法证明目标仓具备所需能力。请在场景高级选项显式配置 "
                "required_languages / required_modules，或回到 issue 阶段补充目标实现仓"
                "配置后重试。")
    else:
        hint = ("目标实现仓缺少 Spec 声明的能力，未派发 coding。请检查场景高级选项 "
                "target_repo / required_languages / required_modules，或回到 issue 阶段"
                "补充目标实现仓配置后重试。")
    detail = (f"target={agent_name} target_repo={target_repo} "
              f"target_branch={target_branch} "
              f"missing_languages={','.join(missing_langs) or '-'} "
              f"missing_modules={','.join(missing_mods) or '-'} "
              f"unverified_modules={','.join(unverified_mods) or '-'}")
    message = ("coding dispatch blocked: target implementation repo does not "
               "satisfy the Spec-declared language stack / affected modules "
               "(fail-closed, not dispatched).")
    extra = {
        "target_repo": target_repo,
        "target_branch": target_branch,
        "missing_languages": missing_langs,
        "missing_modules": missing_mods,
        "unverified_modules": unverified_mods,
        "requirements": (gate or {}).get("requirements") or {},
    }
    record_skip(repo_key, issue_number, agent_name, reason, detail=detail)
    try:
        detect_dispatch_storm(repo_key, issue_number, agent_name, upcoming=0)
    except Exception as _se:
        log.warning(f"A2A #6101: storm detection failed: {_se}")
    log.info(f"A2A #6101: coding target-repo gate hit — issue=#{issue_number} "
             f"agent={agent_name} reason={reason} target={target_repo}")
    return _a2a_skip_response(
        skipped, agent=agent_name, reason=reason, extra=extra, hint=hint,
        message=message, mirror_message_to_detail=True,
        error_code="A2A_TARGET_REPO_CAPABILITY_MISMATCH",
        repo_key=repo_key, source_seq=int(source_seq or 0))


def _qa_review_retry_after_seconds() -> int:
    raw = os.environ.get("A2A_QA_REVIEW_RETRY_AFTER_SECONDS", "")
    try:
        val = int(raw) if raw not in (None, "") else 60
    except (TypeError, ValueError):
        val = 60
    return max(1, val)


def _qa_review_same_head_force_guide(ctx: dict) -> dict:
    """Issue #6540：``qa_review_same_head_duplicate`` 拒绝响应的可执行 ``force`` 指引。

    入参为单条结构化上下文（``repository`` / ``issue_number`` / ``pr_number`` /
    ``agent`` / ``dedupe_reason`` / ``last_qa_seq`` / ``head_sha`` / ``round`` /
    ``anchor_source``）；``anchor_source`` 在无 completed 事件（``last_qa_seq=0``）
    时把判重原因归到审查锚点，输出字段名、放置位置、可复制示例与命令、判重原因与
    合规边界，调用方一次即可正确重推，无需失败试错。force 只越过派发去重门禁，不改 QA 结论、不修复真实
    head 不一致。
    """
    repository = str(ctx.get("repository") or "").strip()
    issue_number = str(ctx.get("issue_number") or "").strip()
    pr_number = str(ctx.get("pr_number") or "").strip()
    agent = str(ctx.get("agent") or "qa").strip() or "qa"
    last_qa_seq = int(ctx.get("last_qa_seq") or 0)
    head_sha = str(ctx.get("head_sha") or "")
    round_number = int(ctx.get("round") or 0)
    reason = str(ctx.get("dedupe_reason") or "qa_review_same_head_duplicate")
    anchor_source = str(ctx.get("anchor_source") or "").strip()
    if last_qa_seq:
        criterion = ("同一 (repo, pr, head_sha, round) 已有完成的 QA 结论"
                     f"（last_qa_seq={last_qa_seq}）；")
    elif anchor_source:
        criterion = ("同一 (repo, pr, head_sha) 已由审查锚点记录为已审"
                     f"（anchor_source={anchor_source}）；")
    else:
        criterion = "同一 (repo, pr, head_sha, round) 已有完成的 QA 结论；"
    payload_body = {
        "repository": repository,
        "issue_number": issue_number,
        "pr_number": pr_number,
        "context": "仅评论/登记类整改，未改代码，请同 head 复审",
    }
    example_payload_force = {"agent": agent, "force": True, "payload": dict(payload_body)}
    example_body = {
        "agent": agent,
        "payload": {**payload_body, "force": True},
    }
    return {
        "field": "force",
        "switch": "force=true",
        "placement": ("顶层 force（body 顶层）或 payload.force=true，二者等价，"
                      "任一处为 true 即越过同 head 判重门禁立即派发"),
        "example": example_body,
        "example_payload_force": example_payload_force,
        "command": ("grape a2a handoff --json '%s'" % json.dumps(
            example_body, ensure_ascii=False, separators=(",", ":"))),
        "command_payload_force": ("grape a2a handoff --json '%s'" % json.dumps(
            example_payload_force, ensure_ascii=False, separators=(",", ":"))),
        "reason": reason,
        "criterion": (criterion
                      + "若本次确为仅评论/登记类整改、未改代码，可在 context 显式"
                      "声明「评论类整改/登记类整改」或「未改代码+复审」由守卫自动放行，"
                      "或显式 force=true 越过"),
        "boundary": ("force 只越过派发去重门禁，不改变 QA 结论、不修复真实 head 不一致；"
                     "不得用于掩盖未完成的代码修复，否则会重复产出审查报告"),
        "audit": ("force=true 越过派发门禁时写审计留痕：a2a_force_handoff"
                  "（含 repo/issue/pr/agent/reason）"),
        "head_sha": head_sha,
        "round": round_number,
    }


def _qa_same_head_force_message(lead: str, guide: dict) -> str:
    return (f"{lead} To force a re-dispatch, {guide.get('placement')}. "
            f"Copyable command: {guide.get('command')} | "
            f"payload.force: true -> {guide.get('command_payload_force')}. "
            + str(guide.get("boundary") or ""))


def _a2a_qa_review_skip_response(repo_key: str, issue_number, agent_name: str,
                                 gate: dict, pr_number,
                                 repository: str = "") -> JSONResponse:
    """Issue #5132 / #5202：QA 复审幂等/延迟门禁命中响应（先留痕，再返回）。

    - ``qa_review_same_head_duplicate``：同 ``(repo, pr, head_sha, round)`` 已
      完成复审，或（无已完成事件、``last_qa_seq=0``）同 head 已由审查锚点记为
      已审时，重复触发不再产出审查报告、不再重复 A2A；事件命中直接复用既有
      结论（``reuse_conclusion=true``），锚点单独命中不声称复用具体 QA 事件
      结论（``reuse_conclusion=false``、``dedupe_kind=platform_anchor``）；
    - ``qa_review_downstream_coding_active``：下游 coding 仍 running/queued，
      本次复审合并/延迟，待其终态或 head/轮次变更后再触发。

    Issue #5202：响应显式给出 ``duplicate / skip / downstream_running`` 标识与
    可执行指引（复用结论 / 新轮次键 / queue=true / retry_after），调用方无需
    靠字符串猜「是重复还是丢单」。

    Issue #6540：``qa_review_same_head_duplicate`` 响应附结构化 ``force`` 指引
    （字段名 / 放置位置 / 可复制示例 / 判重原因 / 合规边界），并在 hint 指明
    「仅评论/登记类整改、未改代码」的自动放行写法，调用方无需失败重试反推。
    """
    from src.api.a2a_dispatch_guard import record_skip, detect_dispatch_storm
    from src.domains.runtime.pr_review_anchor import SOURCE_PLATFORM

    kind = str((gate or {}).get("action") or "")
    head = str((gate or {}).get("head_sha") or "")
    last_seq = int((gate or {}).get("last_qa_seq") or 0)
    cur_round = int((gate or {}).get("round") or 0)
    last_round = int((gate or {}).get("last_qa_round") or 0)
    last_key = str((gate or {}).get("last_qa_idempotency_key") or "")
    key_hit = bool((gate or {}).get("idempotency_key_hit"))
    last_status = str((gate or {}).get("last_qa_status") or "")
    down_seq = int((gate or {}).get("downstream_seq") or 0)
    down_status = str((gate or {}).get("downstream_status") or "")
    anchor_source = str((gate or {}).get("anchor_source") or "").strip()
    next_round = (cur_round or last_round) + 1
    if kind == "dedupe":
        skipped = "qa_review_same_head_duplicate"
        reason = f"qa_review_same_head_duplicate:{last_seq}"
        error_code = "A2A_QA_REVIEW_SAME_HEAD_DUPLICATE"
        detail = (f"target={agent_name} pr=#{pr_number} head={head[:12]} "
                  f"round={cur_round or last_round} last_qa_seq={last_seq} "
                  f"idempotency_key_hit={key_hit}")
        _anchor_only = last_seq <= 0
        _anchor_label = anchor_source or SOURCE_PLATFORM
        _force_guide = _qa_review_same_head_force_guide({
            "repository": repository,
            "issue_number": issue_number,
            "pr_number": pr_number,
            "agent": agent_name,
            "dedupe_reason": reason,
            "last_qa_seq": last_seq,
            "head_sha": head,
            "round": cur_round or last_round,
            "anchor_source": _anchor_label if _anchor_only else "",
        })
        if _anchor_only:
            detail += f" anchor_source={_anchor_label}"
            message = _qa_same_head_force_message(
                "same PR head is already recorded in the review anchor "
                f"(source={_anchor_label}); duplicate review trigger dropped. "
                "No completed QA event conclusion is reused.",
                _force_guide)
            message = ("same PR head is already recorded in the review anchor "
                       f"(source={_anchor_label}); duplicate review trigger dropped. "
                       "No completed QA event conclusion is reused.")
            extra = {
                "decision": "duplicate",
                "duplicate": True,
                "skip": True,
                "skip_kind": "duplicate",
                "dedupe_kind": "platform_anchor",
                "downstream_running": False,
                "reuse_event_seq": 0,
                "reuse_conclusion": False,
                "anchor_source": _anchor_label,
                "action": "dedupe_by_platform_anchor",
            }
            _hint = (f"PR #{pr_number} head={head[:12]} 已由审查锚点记为已审"
                     f"（anchor_source={_anchor_label}），无需重复派发；该命中未复用具体 "
                     f"QA 事件结论。如需合法开启新一轮复测，请带新轮次键（如 "
                     f"...-qa-r{next_round}）重发。若本次确为仅评论/登记类整改且未改代码："
                     f"在 payload.context 显式声明「评论类整改/登记类整改」会自动放行；"
                     f"或按 force 字段显式重发：{_force_guide.get('command')}。")
        else:
            message = _qa_same_head_force_message(
                "same (repo, pr, head_sha, round) already reviewed by QA; "
                "duplicate review trigger dropped and existing conclusion reused.",
                _force_guide)
            message = ("same (repo, pr, head_sha, round) already reviewed by QA; "
                       "duplicate review trigger dropped and existing conclusion reused.")
            extra = {
                "decision": "duplicate",
                "duplicate": True,
                "skip": True,
                "skip_kind": "duplicate",
                "dedupe_kind": "same_head_same_round",
                "downstream_running": False,
                "reuse_event_seq": last_seq,
                "reuse_conclusion": True,
                "action": "reuse_existing_qa_conclusion",
            }
            _hint = (f"同一 (repo, pr, head_sha, round={cur_round or last_round}) 已有 QA "
                     f"结论（seq={last_seq}），直接复用即可、无需重复回帖；如需合法开启"
                     f"新一轮复测，请带新轮次键（如 ...-qa-r{next_round}）重发。若本次确为"
                     f"仅评论/登记类整改且未改代码：在 payload.context 显式声明「评论类整改/"
                     f"登记类整改」会自动放行；「未改代码」需与复审语义同现才放行。或按 "
                     f"force 字段显式重发：{_force_guide.get('command')}。")
        extra["force"] = _force_guide
        _retryable = False
        _queue = False
        _status = "ok"
    else:
        skipped = "qa_review_downstream_coding_active"
        reason = f"qa_review_downstream_coding_active:{down_seq}"
        error_code = "A2A_QA_REVIEW_DOWNSTREAM_ACTIVE"
        detail = (f"target={agent_name} pr=#{pr_number} head={head[:12]} "
                  f"round={cur_round or last_round} downstream_seq={down_seq} "
                  f"downstream_status={down_status}")
        message = ("downstream coding is still running/queued for this PR; "
                   "review trigger merged/deferred until it reaches a terminal "
                   "state or the PR head/round changes.")
        extra = {
            "decision": "defer",
            "duplicate": False,
            "skip": True,
            "skip_kind": "downstream_running",
            "dedupe_kind": "downstream_coding_active",
            "downstream_running": True,
            "reuse_event_seq": 0,
            "reuse_conclusion": False,
            "action": "retry_after_downstream_terminal",
        }
        _hint = ""
    extra.update({
        "pr_number": str(pr_number or ""),
        "head_sha": head,
        "round": cur_round,
        "last_qa_round": last_round,
        "last_qa_seq": last_seq,
        "last_qa_status": last_status,
        "last_qa_idempotency_key": last_key,
        "idempotency_key_hit": key_hit,
        "downstream_seq": down_seq,
        "downstream_status": down_status,
        "gate": qa_review_gate_markers(gate),
        "message": message,
    })
    if kind != "dedupe":
        _blocking = [int(s) for s in ((gate or {}).get("blocking_seqs") or [])
                     if int(s or 0) > 0]
        if down_seq and down_seq not in _blocking:
            _blocking.append(down_seq)
        _blocking = sorted(set(_blocking))
        extra.update({
            "queueable": True,
            "retry_with_queue": True,
            "retry_after": _qa_review_retry_after_seconds(),
            "blocking_seqs": _blocking,
            "blocking_event": {"seq": down_seq, "agent": "coding",
                               "status": down_status},
            "downstream_event": {"seq": down_seq, "agent": "coding",
                                 "status": down_status},
            "queued": False,
        })
        _retryable = True
        _queue = True
        _status = "not_queued"
        _hint = ("If the blocker is your own running event (source=self), pass "
                 "source_event_seq=<your event seq>; to wait programmatically use "
                 "queue=true (queued until the blocking coding event is terminal) "
                 "or retry after retry_after seconds/force=true for a legal re-review. "
                 "No duplicate comment is posted while waiting.")
    record_skip(repo_key, issue_number, agent_name, reason, detail=detail)
    try:
        detect_dispatch_storm(repo_key, issue_number, agent_name, upcoming=0)
    except Exception as _se:
        log.warning(f"A2A #5132: storm detection failed: {_se}")
    log.info(f"A2A #5132: qa review gated — issue=#{issue_number} "
             f"agent={agent_name} pr=#{pr_number} reason={reason}")
    return _a2a_skip_response(
        skipped, agent=agent_name, reason=reason, extra=extra,
        error_code=error_code, repo_key=repo_key, status=_status,
        retryable=_retryable, queue=_queue, hint=_hint, message=message,
        mirror_message_to_detail=(kind == "dedupe"),
        idempotency_key=str((gate or {}).get("idempotency_key") or ""))


_A2A_SKIP_REASON_STATIC = {
    "task_cancelled": ("Issue #{issue_number} 的当前任务已被终止（task_status=cancelled），"
                       "A2A 已拒绝且未创建任务；如需继续请重新触发该环节"
                       "（重新派发任务），或由人工恢复任务后重试。"),
    "task_failed": ("Issue #{issue_number} 的当前任务已失败（task_status=failed），"
                    "A2A 已拒绝且未创建任务；请先排查失败原因并重新触发该环节，"
                    "或人工恢复任务后重试。"),
    "issue_closed": ("Issue #{issue_number} 已关闭（平台与 VCS 均为关闭），"
                     "A2A 已拒绝且未创建任务；如需继续请先重新打开该 Issue（reopen），"
                     "或新建 Issue 后再交办。"),
    "issue_status_drift": ("Issue #{issue_number} 平台状态与 VCS 状态不一致"
                           "（platform_status={platform_status},vcs_state={vcs_state}），"
                           "A2A 已拒绝且未创建任务；可带 force=true 重发，"
                           "或先恢复平台任务后重试。"),
    "issue_closed_prematurely": ("Issue #{issue_number} 在关联 PR 合入前即被关闭"
                                 "（issue_closed_prematurely），疑为创建 PR 阶段误关；"
                                 "A2A 已拒绝且未创建任务。请先重新打开该 Issue（reopen）后重试。"),
    "repo_mismatch": ("payload.repository 与 Issue 归属不一致："
                      "该 Issue 属于 {expected_repository}，本次收到 {actual_repository}；"
                      "请改用实际归属仓库重试。"),
    "not_in_scene": ("目标 Agent 不在当前场景流水线节点中，A2A 被拦截；"
                     "请确认场景已配置 {agent} 节点后重试。"),
    "target_scene_not_found": "目标场景不存在，跨流水线交办被拦截；请确认目标场景配置后重试。",
    "target_scene_not_in_repo": "目标场景未在本仓库应用，跨流水线交办被拦截；请先在场景中心将该场景应用到本仓库，或改用本仓库已有场景。",
    "target_scene_missing_node": "目标场景未配置对应节点，跨流水线交办被拦截；请确认目标场景配置后重试。",
    "duplicate_handoff": "同一 Issue 的目标节点已有真实历史事件判定为重复；请等待前序交接完成，或带 force=true 重派。",
    "issue_sync_already_handed_off": "该 PR 关联 Issue 的生命周期交棒已在 TTL 内完成，本次交办被幂等锚判定为已交棒；确需重派请带 force=true。",
    "dispatch_failed": "跨流水线交办派发失败，事件未能启动；请稍后重试或检查运行节点状态。",
    "pr_subscription_a2a_disabled": "PR 订阅触发的 QA 仅做审查、不参与流水线流转，本次 A2A 已禁用；如需流转请从 Issue 流水线发起。",
    "sre_subscribed": "SRE 已订阅 PR 合并事件，该 A2A 交办视为重复；无需重复派发，已由订阅链路处理。",
}


_A2A_SKIP_REASON_CODES = {
    "not_in_scene": "agent_not_in_scene",
    "node_disabled": "node_disabled",
    "skill_unresolvable": "skill_unresolvable",
    "target_scene_not_found": "target_scene_unresolvable",
    "target_scene_missing_node": "target_scene_unresolvable",
    "downstream_running": "downstream_running",
    "active_dispatch": "active_dispatch",
    "duplicate_key": "duplicate_dispatch",
    "duplicate_a2a": "duplicate_dispatch",
    "cross_channel_active": "duplicate_dispatch",
    "duplicate_handoff": "duplicate_handoff",
    "issue_sync_already_handed_off": "issue_sync_already_handed_off",
    "already_taken_over": "already_taken_over",
    "agent_disabled": "agent_disabled",
    "forward_skip_rejected": "forward_skip_rejected",
    "processing_failed": "processing_failed",
    "event_store_failed": "event_store_failed",
    "repo_mismatch": "repo_mismatch",
    "task_cancelled": "task_cancelled",
    "task_failed": "task_failed",
    "issue_closed": "issue_closed",
    "issue_status_drift": "issue_status_drift",
    "issue_closed_prematurely": "issue_closed_prematurely",
    "pr_subscription_a2a_disabled": "pr_subscription_a2a_disabled",
    "sre_subscribed": "sre_subscribed",
    "dispatch_failed": "dispatch_failed",
}
"""跳过码 → 稳定 reason 枚举；未登记的码按原字面量透传（新增码不回退）。"""

_A2A_NON_RETRYABLE_SKIPS = {
    "not_in_scene", "node_disabled", "skill_unresolvable",
    "target_scene_not_found", "target_scene_missing_node",
    "task_cancelled", "task_failed", "issue_closed", "issue_status_drift",
    "issue_closed_prematurely", "repo_mismatch",
    "pr_subscription_a2a_disabled",
    "sre_subscribed", "forward_skip_rejected", "already_taken_over",
    "qa_verdict_duplicate", "qa_verdict_head_aligned",
    "issue_sync_already_handed_off",
}
"""这些跳过原因需修正目标/单号/权限后才能重试，直接重试无意义。"""

_A2A_QUEUEABLE_SKIPS = {"downstream_running", "active_dispatch", "duplicate_a2a",
                        "cross_channel_active"}
"""可排队场景：响应 `queue=true` 仅作提示，绝不隐式调度（显式 queue=true 才入队）。

Issue #5119 P2：`cross_channel_active` 也支持显式 queue=true 排队（落 queued 行，
等持守卫的前序终态后由 drain 补派），避免跨流水线同 agent 的合法 handoff 被 409
硬拒断链。
"""


_A2A_IDEMPOTENT_DISPATCH_KINDS = {
    "duplicate_key", "active_dispatch", "duplicate_fingerprint",
    "duplicate_dispatch_key",
}
"""Issue #6531：命中去重门禁时派发已达登记/进行中，按幂等成功返回而非失败。

这三类的语义是「同一个 handoff 已经在册」——completed 的窗口重复、同上下文的
活跃事件、同 payload 指纹。调用方据 `already_dispatched=true` + `retryable=false`
判定「已派发、勿重试」，不再从 `active_dispatch` / `duplicate_key` 的失败语义猜测。
不在此列的两类仍按失败/冲突处理：
- `downstream_running`：目标 handoff 尚未派发（被下游挡住），可排队等待；
- `cross_channel_active`：另一触发通道持有阶段守卫、复用其执行，本 handoff 并未派发，
  静默当作成功会丢掉合法交办，保留 #5119 的 409 + queue 语义。
"""

_A2A_CONFLICT_SKIPS = {
    "not_in_scene",
    "cross_channel_active",
}
"""Issue #4811 envelope fields stay; legacy skip codes keep HTTP 200 per platform A14 ruling."""


def _repo_key_to_repository(repo_key: str) -> str:
    _key = str(repo_key or "")
    return _key.split(":", 1)[1] if ":" in _key else _key


def _a2a_skip_reason(skipped: str, *, issue_number=None, agent: str = "",
                     expected_repository: str = "",
                     actual_repository: str = "",
                     platform_status: str = "",
                     vcs_state: str = "") -> str:
    _template = _A2A_SKIP_REASON_STATIC.get(skipped)
    if not _template:
        return f"A2A 交办被跳过（{skipped}）；请根据 detail 定位原因后重试。"
    try:
        return _template.format(
            issue_number="" if issue_number is None else issue_number,
            agent=agent, expected_repository=expected_repository or "-",
            actual_repository=actual_repository or "-",
            platform_status=platform_status or "unknown",
            vcs_state=vcs_state or "unknown")
    except (KeyError, IndexError, ValueError):
        return _template


_A2A_LIFECYCLE_HINTS = {
    "task_cancelled": ("平台任务已终止；若 VCS Issue 仍 open（状态漂移），可带 force=true "
                       "重发，或先 grape issues resume 恢复任务后重试；真实关闭不可越过。"),
    "task_failed": ("先排查任务失败原因并重新触发该环节；或人工恢复任务后重试。"),
    "issue_status_drift": ("平台已是终态但 VCS Issue 仍 open（状态漂移）；可带 force=true "
                           "重发，或先 grape issues reopen 恢复平台状态后重试。"),
    "issue_closed": ("平台与 VCS 均为关闭（真实关闭）；先重新打开 Issue（reopen）或新建 "
                     "Issue 后再交办；不要对已关闭 Issue 原样重试。"),
    "issue_closed_prematurely": ("该 Issue 在关联 PR 合入前被提前关闭（疑为建 PR 阶段误关）；"
                                 "重新打开 Issue（reopen）后再交办，合入链路会继续。"),
}


def _a2a_lifecycle_hint(code: str) -> str:
    return _A2A_LIFECYCLE_HINTS.get(str(code or ""), "")


_A2A_DEGRADED_ACTIONS = {
    "pr_subscription_a2a_disabled": [
        "把审查结论写回 PR 评论（PR 订阅任务的合法输出通道）："
        "grape git-repo pulls comments create --number <PR 号> "
        "--json '{\"body\":\"[QA Agent] ...\"}'；"
        "若返回 pr_comment_channel_closed，按 linked_issue 改投关联 Issue 评论。",
        "确需流转后续节点时，由该 PR 关联的真实 Issue 流水线（或在真实 Issue 任务会话中的"
        "Issue/QA Agent）发起交办；PR 订阅任务会话自身已被禁用，不能自行调用 "
        "grape a2a handoff（同一会话会再次被拒）。",
        "该 PR 无关联真实 Issue（PR-only 任务）时没有替代交办入口："
        "请用户在 Issue 侧明确指示后，由 Issue 流水线派发对应节点。",
    ],
}


_A2A_SKIP_RESERVED_KEYS = (
    "status", "seq", "agent", "ok", "skipped", "reason", "detail", "message",
    "handoff_result", "source_seq", "dispatched",
    "accepted", "acceptance_status",
    "error_code", "repo_key", "resolution_source", "idempotency_key",
    "error_message", "missing_fields", "hint", "example",
    "task_status", "issue_state", "state_source",
    "code", "reason_code", "retryable", "queue", "details",
    "dedup_reason_code", "suggested_actions",
)


from src.kernel.a2a_handoff_hint import (
    CROSS_PIPELINE_HANDOFF_EXAMPLE as _CROSS_PIPELINE_HANDOFF_EXAMPLE,
    PIPELINE_HANDOFF_PATH as _PIPELINE_HANDOFF_PATH,
    build_handoff_endpoint_hint as _build_handoff_endpoint_hint,
)

_CROSS_PIPELINE_SKIP_CONTRACT = {
    "target_scene_not_found": (A2A_TARGET_SCENE_NOT_FOUND, ["target_scene_id"]),
    "target_scene_not_in_repo": (A2A_TARGET_SCENE_NOT_IN_REPO, ["target_scene_id"]),
    "target_scene_missing_node": (A2A_TARGET_SCENE_MISSING_NODE, ["target_node"]),
    "issue_sync_already_handed_off": (A2A_ISSUE_SYNC_ALREADY_HANDED_OFF, []),
}


def _cross_pipeline_missing_fields_detail(missing: list[str]) -> dict:
    _names = "、".join(missing)
    return {
        "code": 400,
        "error_code": A2A_MISSING_CROSS_PIPELINE_FIELDS,
        "error_message": f"跨流水线交办缺少必填字段：{_names}",
        "message": (f"missing payload.{_names.replace('、', ', payload.')}: "
                    "cross-pipeline handoff must name the target scene and node "
                    "(use POST /api/a2a for in-scene dispatch)"),
        "missing_fields": list(missing),
        "hint": ("请在 payload 同时提供 target_scene_id 与 target_node；"
                 "target_scene_id 为目标流水线 ID，target_node 为目标场景内起始节点"),
        "example": _CROSS_PIPELINE_HANDOFF_EXAMPLE,
        # Issue #6986：可用端点提示由内核单点构造，mgmt 代理失败信封同字段。
        # reason 由 _a2a_http_error 的 reason_code（missing_target_scene）占用，
        # 这里剔除，否则 setdefault 前已存在的 reason 会覆盖顶层原因而漂移。
        **{k: v for k, v in _build_handoff_endpoint_hint(
            available_endpoint=_PIPELINE_HANDOFF_PATH).items() if k != "reason"},
    }


def _a2a_issue_has_merged_pr(repo_key: str, issue_number) -> bool:
    try:
        from src.domains.runtime.issues_center import _issue_has_merged_pr
        return bool(_issue_has_merged_pr(repo_key, issue_number))
    except Exception as exc:  
        log.debug(f"A2A #6386: merged-PR evidence probe failed "
                  f"repo={repo_key} issue=#{issue_number}: {exc}")
        return False


def _a2a_closed_issue_pending_review(
        block_code: str, issue_number, agent: str, pr_number,
        repository: str, task_status: str, issue_state: str,
        state_source: str, source_seq: int) -> JSONResponse:
    evidence = {
        "issue_number": int(issue_number) if str(issue_number).isdigit() else str(issue_number),
        "pr_number": str(pr_number or ""),
        "repository": repository,
        "agent": agent or "",
        "block_code": block_code,
        HANDOFF_FALLBACK_FIELD: HANDOFF_RESULT_PENDING_REVIEW,
    }
    pending_reason = (
        f"Issue #{issue_number} 已关闭且关联 PR #{pr_number} 已合入："
        "A2A 未创建新任务，已回落 pending-review 留证；无需重新打开 Issue，"
        "可直接在对应 PR 评论继续。")
    hint = (
        "目标 PR 已合入且 Issue 已关闭。A2A 未创建新任务，已回落 pending-review "
        "留证；请确认修复项是否已随 PR 合入，或直接在对应 PR 评论中继续。")
    return _a2a_skip_response(
        block_code, agent=agent, source_seq=source_seq,
        reason=pending_reason, message=pending_reason,
        error_message=pending_reason,
        status=HANDOFF_RESULT_PENDING_REVIEW, status_code=200,
        retryable=False, queue=False,
        error_code=A2A_ISSUE_CLOSED,
        hint=hint,
        handoff_result=HANDOFF_RESULT_PENDING_REVIEW,
        extra={HANDOFF_FALLBACK_FIELD: HANDOFF_RESULT_PENDING_REVIEW},
        detail={HANDOFF_RESULT_PENDING_REVIEW: evidence},
        task_status=task_status, issue_state=issue_state,
        state_source=state_source)


def _a2a_skip_response(skipped: str, *, reason: str = "", detail: dict | None = None,
                       agent: str = "", source_seq: int = 0,
                       status: str = "ok", status_code: int | None = None,
                       message: str = "",
                       original_event: dict | None = None,
                       extra: dict | None = None,
                       error_code: str = "", repo_key: str = "",
                       resolution_source: str = "",
                       idempotency_key: str = "",
                       error_message: str = "",
                       missing_fields: list | None = None,
                       hint: str = "",
                       example: dict | None = None,
                       reason_code: str = "",
                       retryable: bool | None = None,
                       queue: bool | None = None,
                       details: dict | None = None,
                       suggested_actions: list | None = None,
                       dedup_reason_code: str = "",
                       mirror_message_to_detail: bool = False,
                       task_status: str = "",
                       issue_state: str = "",
                       state_source: str = "",
                       handoff_result: str = HANDOFF_RESULT_REJECTED) -> JSONResponse:
    from src.kernel.a2a_skip_contract import (
        A2A_UNREGISTERED_SKIP_REASON, is_registered_skip_reason,
    )
    skipped = str(skipped or "").strip()
    _detail = dict(detail or {})
    _unregistered_skip = not is_registered_skip_reason(skipped)
    if _unregistered_skip:
        _skipped_raw = str(skipped or "").strip()[:64] or "<empty>"
        log.error(
            f"[a2a-skip] unregistered skipped reason={_skipped_raw!r} "
            f"repo={repo_key or '-'} agent={agent or '-'}: fail-closed as failure")
        skipped = A2A_UNREGISTERED_SKIP_REASON
        status = "failed"
        status_code = 500
        handoff_result = HANDOFF_RESULT_FAILED
        retryable = True
        queue = False
        reason = f"unregistered a2a skip reason: {_skipped_raw}"
        reason_code = A2A_UNREGISTERED_SKIP_REASON
        error_code = "A2A_UNREGISTERED_SKIP_REASON"
        _detail.setdefault("skipped_raw", _skipped_raw)
    if not reason:
        reason = _a2a_skip_reason(
            skipped,
            issue_number=_detail.get("issue_number"),
            agent=agent,
            expected_repository=_detail.get("expected_repository", ""),
            actual_repository=_detail.get("actual_repository", ""))
    _reason_code = reason_code or _A2A_SKIP_REASON_CODES.get(skipped, skipped)
    if status_code is None:
        status_code = 409 if skipped in _A2A_CONFLICT_SKIPS else 200
    if retryable is None:
        retryable = skipped not in _A2A_NON_RETRYABLE_SKIPS
    if queue is None:
        queue = skipped in _A2A_QUEUEABLE_SKIPS
    _details = dict(_detail)
    if details:
        _details.update(details)
    _acceptance = ("accepted" if handoff_result == HANDOFF_RESULT_OK
                   else ("failed" if handoff_result == HANDOFF_RESULT_FAILED
                         else "rejected"))
    content = {
        "status": status, "seq": 0, "agent": agent,
        "ok": False, "skipped": skipped,
        "accepted": _acceptance == "accepted",
        "acceptance_status": _acceptance,
        "dispatched": False,
        "reason": reason, "detail": _detail,
        "code": int(status_code),
        "reason_code": _reason_code,
        "retryable": bool(retryable),
        "queue": bool(queue),
        "details": _details,
        "message": message or reason,
        "handoff_result": handoff_result,
        "source_seq": int(source_seq or 0),
    }
    if dedup_reason_code:
        content["dedup_reason_code"] = dedup_reason_code
    if suggested_actions:
        content["suggested_actions"] = list(suggested_actions)
    if mirror_message_to_detail or int(status_code) == 409:
        _detail.setdefault("code", int(status_code))
        _detail.setdefault("message", content["message"])
        _detail.setdefault("reason_code", _reason_code)
        _detail.setdefault("retryable", bool(retryable))
        _detail.setdefault("queue", bool(queue))
        if suggested_actions:
            _detail.setdefault("suggested_actions", list(suggested_actions))
        _details.update(_detail)
    if task_status:
        content["task_status"] = str(task_status)
    if issue_state:
        content["issue_state"] = str(issue_state)
    if state_source:
        content["state_source"] = str(state_source)
    if original_event:
        content["original_event"] = original_event
    if error_code:
        content["error_code"] = error_code
    if repo_key:
        content["repo_key"] = repo_key
    if resolution_source:
        content["resolution_source"] = resolution_source
    if idempotency_key:
        content["idempotency_key"] = idempotency_key
    content["error_message"] = error_message or reason
    if missing_fields:
        content["missing_fields"] = list(missing_fields)
    if hint:
        content["hint"] = hint
    if example:
        content["example"] = example
    if extra:
        content.update(
            {k: v for k, v in extra.items() if k not in _A2A_SKIP_RESERVED_KEYS})
    for _ek in ("existing_seq", "existing_status", "idempotency_key"):
        if _ek in content:
            _detail.setdefault(_ek, content[_ek])
            _details.setdefault(_ek, content[_ek])
        elif _ek in _detail:
            content[_ek] = _detail[_ek]
        elif _ek in _details:
            content[_ek] = _details[_ek]
    
    _degraded_actions = _A2A_DEGRADED_ACTIONS.get(skipped)
    if _degraded_actions:
        content["degraded_actions"] = list(_degraded_actions)
    return JSONResponse(status_code=status_code, content=content)


def _a2a_skip_binding_mismatch(exc, *, agent: str = "",
                               source_seq: int = 0) -> JSONResponse:
    _error_code = getattr(exc, "error_code", "") or "SKILL_BINDING_MISMATCH"
    _retryable = bool(getattr(exc, "retryable", True))
    _details = {
        "binding_name": getattr(exc, "binding_name", ""),
        "skill_id": int(getattr(exc, "skill_id", 0) or 0),
        "row_skill_name": getattr(exc, "row_skill_name", ""),
        "package_root": getattr(exc, "package_root", ""),
        "obs_key": getattr(exc, "obs_key", ""),
    }
    return _a2a_skip_response(
        "skill_binding_mismatch", agent=agent, source_seq=source_seq,
        status="skipped", status_code=409,
        reason=str(exc)[:300],
        reason_code=_error_code, error_code=_error_code,
        retryable=_retryable, queue=False,
        details=_details, handoff_result=HANDOFF_RESULT_REJECTED,
        hint=("场景节点绑定的技能名与技能 id 指向不同技能（name/skill_id 错档）；"
              "请修正场景节点绑定，或让 payload.skill 与 payload.skill_id 一致后重试"))


def _a2a_event_store_failed_response(source_seq: int = 0, *, agent: str = "",
                                     detail: dict | None = None) -> JSONResponse:
    return _a2a_skip_response(
        "event_store_failed", agent=agent, source_seq=source_seq,
        status="failed", status_code=500,
        reason="event store failed, retry A2A",
        detail=detail or {},
        retryable=True, queue=False,
        handoff_result=HANDOFF_RESULT_FAILED,
        hint="retry with the same idempotency_key, or verify via "
             "GET /api/a2a/status")


def _a2a_http_error(status_code: int, *, reason_code: str, message: str,
                    detail: dict | None = None, retryable: bool = False,
                    queue: bool = False, agent: str = "", source_seq: int = 0,
                    handoff_result: str = HANDOFF_RESULT_FAILED,
                    error_code: str = "") -> HTTPException:
    _detail = dict(detail or {})
    _detail.setdefault("code", int(status_code))
    _detail.setdefault("reason", reason_code)
    _detail.setdefault("reason_code", reason_code)
    _detail.setdefault("message", message)
    _detail.setdefault("retryable", bool(retryable))
    _detail.setdefault("queue", bool(queue))
    _detail.setdefault("details", dict(detail or {}))
    _detail.setdefault("handoff_result", handoff_result)
    _detail.setdefault("source_seq", int(source_seq or 0))
    _detail.setdefault("dispatched", False)
    if agent:
        _detail.setdefault("agent", agent)
    if error_code:
        _detail.setdefault("error_code", error_code)
    _exc = HTTPException(status_code=int(status_code), detail=_detail)
    setattr(_exc, "_grape_flat_envelope", True)
    return _exc


from src.kernel.db_registry import host_label as _host_label


def _a2a_gate_degraded(flag: str, *, repo_key: str = "", issue_id: str = "",
                       agent: str = "", exc: BaseException | None = None,
                       sink: dict | None = None) -> dict:
    from src.kernel import db_registry as _dbreg

    try:
        _route = _dbreg.route_of("runtime")
    except Exception as _re:  
        _route = f"unavailable:{type(_re).__name__}"
    marks = {flag: True}
    log.warning(
        f"A2A: {flag} gate degraded — runtime domain read failed: "
        f"repo={repo_key} issue={issue_id} agent={agent} route={_route} "
        f"target_db=runtime pid={os.getpid()} host={_host_label()}: {exc}")
    if sink is not None:
        sink.update(marks)
    return marks


_ENTITY_HEADERS = ("content-length", "content-type")


def _a2a_stamp_degraded(resp, degraded: dict | None):
    if not degraded:
        return resp
    if isinstance(resp, JSONResponse):
        try:
            _raw = resp.body
            if isinstance(_raw, (bytes, bytearray, memoryview)):
                _raw = bytes(_raw).decode("utf-8")
            content = json.loads(_raw)
        except Exception as _e:  
            log.debug(f"A2A: cannot stamp degraded detail: {_e}")
            return resp
        if not isinstance(content, dict):
            return resp
        detail = content.get("detail")
        if not isinstance(detail, dict):
            detail = {}
            content["detail"] = detail
        detail.update(degraded)
        _kept = {}
        for _hk, _hv in resp.raw_headers:
            _hk = _hk.decode("latin-1", "replace")
            if _hk.lower() in _ENTITY_HEADERS:
                continue
            _kept.setdefault(_hk, _hv.decode("latin-1", "replace"))
        return JSONResponse(status_code=resp.status_code, content=content,
                            headers=_kept)
    if isinstance(resp, dict):
        detail = resp.get("detail")
        if not isinstance(detail, dict):
            detail = {}
            resp["detail"] = detail
        detail.update(degraded)
    return resp


def _issue_repo_mismatch(repo_key: str, issue_number) -> str:
    from src.domains.runtime.a2a_repo_scope import IssueRepoScope
    return IssueRepoScope(repo_key).other_repo_with_issue(issue_number)


def _a2a_event_payload(seq, status, agent, issue_id, created_at=None) -> dict:
    payload = {
        "seq": seq,
        "status": status,
        "agent": agent,
        "issue_id": issue_id,
    }
    if created_at is not None:
        payload["created_at"] = created_at
    return payload


_A2A_TERMINAL_STATUSES = ("completed", "failed", "cancelled", "timeout")
_A2A_EFFECTIVE_TERMINAL = ("completed", "failed", "cancelled", "timeout", "superseded")
_A2A_REPLAYABLE_STATUSES = REPLAYABLE_EVENT_STATUSES


def _force_round_idempotency_key(repo_key: str, base_key: str, existing_seq: int) -> str:
    from src.domains.runtime.event_store import next_replay_idempotency_key
    return next_replay_idempotency_key(repo_key, base_key, existing_seq)


def _a2a_resolve_replay_successor(repo_key: str, existing: dict) -> dict:
    from src.domains.runtime.event_store import find_event_by_seq
    _cur = existing or {}
    _seen = set()
    for _ in range(10):
        _seq = int(_cur.get("seq") or 0)
        if not _seq or _seq in _seen:
            break
        _seen.add(_seq)
        try:
            _p = json.loads(_cur.get("payload") or "{}")
        except Exception:
            _p = {}
        if not isinstance(_p, dict):
            break
        _next = int(_p.get("superseded_by_seq") or 0)
        if not _next:
            break
        _row = find_event_by_seq(repo_key, _next)
        if not _row:
            break
        _cur = _row
    return _cur


def _a2a_supersede_old_event(repo_key: str, old_seq: int, new_seq: int, reason: str,
                             *, force: bool = False) -> None:
    if not old_seq or not new_seq:
        return
    try:
        from src.domains.runtime.event_store import mark_event_superseded
        if mark_event_superseded(int(old_seq), superseded_by_seq=int(new_seq), reason=reason, force=force):
            log.info(f"A2A #2741: old event seq={old_seq} superseded by seq={new_seq}")
    except Exception as _se:
        log.warning(f"A2A #2741: mark superseded failed old={old_seq} new={new_seq}: {_se}")


def _a2a_idempotent_hit_response(existing: dict, *, agent_name: str,
                                 source_seq: int = 0, message: str = "",
                                 suggested_idempotency_key: str = "",
                                 idempotency_key: str = "") -> JSONResponse:
    _seq = int(existing.get("seq") or 0)
    _status = str(existing.get("status") or "")
    _msg = message or "duplicate idempotency_key, existing event returned"
    _raw_payload = existing.get("payload")
    if isinstance(_raw_payload, str):
        try:
            _payload = json.loads(_raw_payload or "{}")
        except Exception:
            _payload = {}
    elif isinstance(_raw_payload, dict):
        _payload = _raw_payload
    else:
        _payload = {}
    _idem = (_handoff_event_idempotency_key(
        existing.get("idempotency_key"), _payload)
        or str(idempotency_key or "").strip())
    _detail = {
        "existing_seq": _seq,
        "existing_status": _status,
        "idempotency_key": _idem,
    }
    return JSONResponse(status_code=200, content={
        "status": "ok", "seq": _seq, "agent": existing.get("agent_type") or agent_name,
        "idempotent": True, "handoff_result": HANDOFF_RESULT_OK,
        "source_seq": int(source_seq or 0),
        "accepted": True,
        "acceptance_status": "accepted",
        "event_seq": _seq,
        "dispatched": False,
        "existing_seq": _seq,
        "existing_status": _status,
        "idempotency_key": _idem,
        "detail": dict(_detail),
        "details": dict(_detail),
        "reason": _msg,
        "replayable": _status in _A2A_TERMINAL_STATUSES,
        "replayable_by_default": _status in _A2A_REPLAYABLE_STATUSES,
        "suggested_idempotency_key": suggested_idempotency_key or "",
        "message": _msg,
        "event": _a2a_event_payload(
            _seq, _status, existing.get("agent_type", ""),
            existing.get("issue_id", ""), existing.get("created_at", "")),
    })


def _queued_a2a_response(agent_name: str, issue_number, *, reason: str,
                         scene_id: str | None = None, existing_seq: int = 0,
                         existing_status: str = "",
                         blocking_seqs=None, queue_seq: int = 0,
                         message: str = "", downstream_event=None,
                         idempotent: bool = False,
                         source_seq: int = 0) -> JSONResponse:
    _content = {
        "status": "ok", "seq": 0, "agent": agent_name,
        "skipped": "queued", "queued": True,
        "accepted": True, "acceptance_status": "accepted",
        "event_seq": int(queue_seq or 0),
        "handoff_result": HANDOFF_RESULT_OK, "source_seq": int(source_seq or 0),
        "reason": reason, "existing_seq": existing_seq,
        "queue_seq": queue_seq, "message": message,
        "event": _a2a_event_payload(
            queue_seq, "queued", agent_name,
            f"#{issue_number}" if issue_number else ""),
    }
    if idempotent:
        _content["idempotent"] = True
    if scene_id:
        _content["scene"] = scene_id
    if blocking_seqs is not None:
        _content["blocking_seqs"] = sorted({int(s) for s in blocking_seqs if s})
    if downstream_event is not None:
        _content["downstream_event"] = downstream_event
        existing_status = str((downstream_event or {}).get("status") or "") or existing_status
    if existing_status:
        _content["existing_status"] = existing_status
    
    _content.setdefault("dispatched", False)
    
    from src.api.a2a_dispatch_rate_limit import build_summary
    _item = {"seq": int(queue_seq or 0), "status": "queued", "reason": reason}
    _content.setdefault("items", [_item])
    _content.setdefault("summary", build_summary([_item]))
    if _a2a_close_skip_enum(_content, path="queued"):
        return JSONResponse(status_code=500, content=_content)
    return JSONResponse(status_code=200, content=_content)


def _handoff_result_of(status: str, seq, skipped: bool = False) -> str:
    if skipped:
        return HANDOFF_RESULT_REJECTED
    if str(status or "") == "failed":
        return HANDOFF_RESULT_FAILED
    try:
        if int(seq or 0) > 0:
            return HANDOFF_RESULT_OK
    except (TypeError, ValueError):  
        pass
    return HANDOFF_RESULT_FAILED


def _a2a_close_skip_enum(content: dict, *, path: str = "") -> bool:
    if not isinstance(content, dict) or "skipped" not in content:
        return False
    from src.kernel.a2a_skip_contract import (
        A2A_UNREGISTERED_SKIP_REASON,
        normalize_skip_reason,
    )
    _raw = str(content.get("skipped") or "").strip()
    _normalized = normalize_skip_reason(_raw)
    if _normalized != A2A_UNREGISTERED_SKIP_REASON:
        content["skipped"] = _normalized
        return False
    _label = _raw[:64] or "<empty>"
    log.error(f"[a2a-skip] unregistered skipped reason={_label!r} "
              f"path={path or '-'}: fail-closed as failure")
    content["skipped"] = A2A_UNREGISTERED_SKIP_REASON
    content["ok"] = False
    content["status"] = "failed"
    content["handoff_result"] = HANDOFF_RESULT_FAILED
    content["accepted"] = False
    content["acceptance_status"] = "failed"
    content["retryable"] = True
    content["queue"] = False
    content["reason"] = f"unregistered a2a skip reason: {_label}"
    content["reason_code"] = A2A_UNREGISTERED_SKIP_REASON
    content["error_code"] = "A2A_UNREGISTERED_SKIP_REASON"
    _detail = content.get("detail")
    if not isinstance(_detail, dict):
        _detail = {}
    _detail.setdefault("skipped_raw", _label)
    content["detail"] = _detail
    return True


def _augment_a2a_dispatch_response(result, agent_name: str, issue_number,
                                   source_seq: int = 0, skipped_nodes=None,
                                   qa_gate: dict | None = None,
                                   repo_key: str = "") -> dict:
    from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
        REASON_VERDICT_MUSTFIX_UNRESOLVED,
    )
    if isinstance(result, dict):
        result.setdefault("source_seq", int(source_seq or 0))
        _result_status = str(result.get("status") or "").strip().lower()
        try:
            _result_seq = int(result.get("seq") or 0)
        except (TypeError, ValueError):
            _result_seq = 0
        
        
        result.setdefault("dispatched", bool(
            _result_seq > 0 and not result.get("skipped")
            and _result_status in ("ok", "dispatched")))
        if _a2a_close_skip_enum(result, path="run_a2a_dispatch"):
            return JSONResponse(status_code=500, content=result)
        result.setdefault("handoff_result", _handoff_result_of(
            result.get("status"), result.get("seq"), bool(result.get("skipped"))))
        _dispatch_status = str(result.get("status") or "").strip().lower()
        try:
            _dispatch_seq = int(result.get("seq") or 0)
        except (TypeError, ValueError):
            _dispatch_seq = 0
        _handoff_result = str(result.get("handoff_result") or "")
        if _dispatch_status == "accepted_unconfirmed":
            result.setdefault("accepted", True)
            result.setdefault("acceptance_status", "accepted_unconfirmed")
        elif _handoff_result == "ok":
            result.setdefault("accepted", True)
            result.setdefault("acceptance_status", "accepted")
            if _dispatch_seq > 0:
                result.setdefault("event_seq", _dispatch_seq)
        elif _handoff_result == "failed":
            result.setdefault("accepted", False)
            result.setdefault("acceptance_status", "failed")
        elif _handoff_result == "rejected":
            result.setdefault("accepted", False)
            result.setdefault("acceptance_status", "rejected")
        if _dispatch_status == "failed":
            if _dispatch_seq > 0:
                _dispatch_row = {}
                if repo_key:
                    from src.domains.runtime.event_store import read_event_failure
                    _dispatch_row = read_event_failure(repo_key, _dispatch_seq)
                _dispatch_fi = (_dispatch_row.get("failure_info")
                                if isinstance(_dispatch_row, dict) else {})
                _dispatch_node = str((_dispatch_row or {}).get("failed_node") or "").strip()
                result.setdefault("event_seq", _dispatch_seq)
                if isinstance(_dispatch_fi, dict) and _dispatch_fi:
                    _dispatch_fi = dict(_dispatch_fi)
                    if _dispatch_node:
                        _dispatch_fi.setdefault("failed_node", _dispatch_node)
                    result.setdefault("failure_info", _dispatch_fi)
                    _dispatch_cmd = str(_dispatch_fi.get("suggested_command") or "").strip()
                    if _dispatch_cmd:
                        result.setdefault("suggested_command", _dispatch_cmd)
                if _dispatch_node:
                    result.setdefault("failed_node", _dispatch_node)
                result.setdefault("dispatch_outcome", "dispatched_failed")
                result.setdefault("event", _a2a_event_payload(
                    _dispatch_seq,
                    str((_dispatch_row or {}).get("status") or "failed"),
                    agent_name, f"#{issue_number}" if issue_number else ""))
            else:
                result.setdefault("dispatch_outcome", "not_dispatched")
        _skipped = [str(n).strip() for n in (skipped_nodes or []) if str(n).strip()]
        if _skipped:
            result.setdefault("skipped_nodes", _skipped)
        _st = str(result.get("status") or "").strip().lower()
        _skipped_reason = str(result.get("skipped") or "").strip()
        if _skipped_reason == "queued" or _st == "queued":
            _item_status = "queued"
        elif _st == "failed":
            _item_status = "failed"
        elif _st == "cancelled" or _st == "canceled":
            _item_status = "cancelled"
        elif _st == "ok" or _st == "dispatched":
            try:
                _has_seq = int(result.get("seq") or 0) > 0
            except (TypeError, ValueError):
                _has_seq = False
            _item_status = "dispatched" if _has_seq else "failed"
        else:
            _item_status = _st or "unknown"
        _item = {
            "seq": int(result.get("seq") or result.get("queue_seq") or 0),
            "status": _item_status,
            "reason": str(result.get("reason") or result.get("error")
                          or result.get("skipped") or "")[:300],
        }
        result.setdefault("items", [_item])
        from src.api.a2a_dispatch_rate_limit import build_summary
        result.setdefault("summary", build_summary([_item]))
    if isinstance(result, dict) and result.get("status") == "ok":
        dispatch_seq = result.get("seq")
        if isinstance(dispatch_seq, int) and dispatch_seq > 0:
            result.setdefault("handoff_seq", dispatch_seq)
            result.setdefault("event", _a2a_event_payload(
                dispatch_seq, "running", agent_name,
                f"#{issue_number}" if issue_number else ""))
    if (isinstance(result, dict) and isinstance(qa_gate, dict)
            and str(qa_gate.get("reason") or "")
            == REASON_VERDICT_MUSTFIX_UNRESOLVED):
        _mustfix = int(qa_gate.get("mustfix_unresolved") or 0)
        result.setdefault("conflict_reason", REASON_VERDICT_MUSTFIX_UNRESOLVED)
        result.setdefault("qa_verdict", str(qa_gate.get("verdict") or ""))
        result.setdefault("qa_verdict_seq", int(qa_gate.get("verdict_seq") or 0))
        result.setdefault("qa_verdict_head_sha",
                          str(qa_gate.get("verdict_head_sha") or ""))
        result.setdefault("qa_round", int(qa_gate.get("verdict_round") or 0))
        result.setdefault("mustfix_unresolved", _mustfix)
        result.setdefault("mustfix_summary",
                          str(qa_gate.get("mustfix_summary") or ""))
        result.setdefault(
            "suggestion",
            [{
                "action": "request_qa_review",
                "params": {"agent": "qa"},
                "description": (f"本轮 QA 仍有 {_mustfix} 项未闭环必修，"
                                 "已放行 coding 修复；闭环后请重新发起 QA 复审"),
                "expected_result": "QA 复审通过或继续标记 mustfix",
            }])
    return result


def _a2a_source_event_seq(session_info) -> int:
    try:
        if session_info and session_info.get("session_key"):
            from src.kernel.session_manager import db_lock
            with db_lock:
                c = _runtime_db().cursor()
                c.execute("SELECT event_seq FROM agent_tasks WHERE id=? LIMIT 1",
                          (session_info["session_key"],))
                row = c.fetchone()
            if row and row[0]:
                return int(row[0])
    except Exception as e:
        log.warning(f"A2A: resolve source event seq failed: {e}")
    return 0


def _resolve_a2a_current_stage(repo_key: str, issue_number) -> str:
    try:
        from src.api.session_store import get_issue_stage
        _st = get_issue_stage(repo_key, f"#{issue_number}")
        return str((_st or {}).get("stage") or "")
    except Exception as e:
        log.warning(f"A2A #2792: read stage for skipped_nodes failed: {e}")
        return ""


def _skipped_nodes_notice_timeout() -> float:
    try:
        return max(0.1, float(os.environ.get("GRAPE_A2A_SKIPPED_NOTICE_TIMEOUT", "5")))
    except (TypeError, ValueError):
        return 5.0


async def _notify_skipped_nodes(repo_key: str, repository: str, issue_number,
                                target_agent: str, skipped_nodes, scene_id: str = "",
                                source_seq: int = 0) -> bool:
    notice = _build_skipped_nodes_notice(
        issue_number, target_agent, skipped_nodes, scene_id=scene_id,
        seq=source_seq)
    if not notice:
        return False
    _bot_tok = ""
    try:
        from src.kernel.token_service import get_bot_identity_token
        _bot_tok = get_bot_identity_token(repo_key) or ""
    except Exception as e:
        log.warning(f"A2A #2792: resolve bot identity for notice failed "
                    f"issue=#{issue_number}: {e}")
    if not _bot_tok:
        try:
            from src.domains.runtime.pipeline.event_pipeline import _record_result_comment_skipped
            _record_result_comment_skipped("bot_identity_missing", repo_key, issue_number,
                                           "", "", None)
            from src.domains.runtime.pipeline.event_pipeline import _audit_comment_identity_block
            _audit_comment_identity_block(repo_key, issue_number, target_agent,
                                          "bot_identity_missing")
        except Exception as e:
            log.warning(f"A2A skipped_nodes identity audit failed repo={repo_key}: {e}")
        log.warning(f"A2A #2792: skipped_nodes notice skipped (no bot identity) "
                    f"issue=#{issue_number} target={target_agent} skipped={skipped_nodes}")
        return False
    try:
        import asyncio as _aio
        from src.domains.runtime.pipeline.event_pipeline import _post_issue_comment_ledgered
        await _aio.wait_for(
            _aio.to_thread(
                _post_issue_comment_ledgered, repository or repo_key, str(issue_number),
                notice, _bot_tok, repo_key),
            timeout=_skipped_nodes_notice_timeout())
        log.info(f"A2A #2792: skipped_nodes notice posted issue=#{issue_number} "
                 f"target={target_agent} skipped={skipped_nodes}")
        return True
    except Exception as e:
        log.warning(f"A2A #2792: skipped_nodes notice failed issue=#{issue_number} "
                    f"target={target_agent} skipped={skipped_nodes}: {e}")
        return False


def _enqueue_a2a_queued(repo_key: str, issue_number, agent_name: str, *,
                        repository: str, account: str, pr_number, context: str,
                        carried_context, target_scene_id, engine_config,
                        ref_seq: int, idem_key: str, fingerprint: str,
                        context_key: str, existing_seq: int, reason: str,
                        runtime_id, backend: str, skill_name: str, skill_id,
                        skill_path: str, evt: dict, summary: str,
                        blocking_seqs=None, qa_verdict_markers=None,
                        compensation_info: dict | None = None) -> int:
    from src.domains.runtime.event_store import append_queued_a2a_event
    from datetime import datetime, timezone
    _title = ""
    try:
        from src.domains.runtime.issues_center import _get_issue_title
        _title = _get_issue_title(repo_key, native_issue_number(issue_number)) or ""
    except Exception:  
        pass
    if not _title:
        _title = f"A2A: {agent_name}"
    _blocking = []
    for _s in (blocking_seqs or []):
        try:
            _v = int(_s or 0)
        except Exception:
            _v = 0
        if _v > 0 and _v not in _blocking:
            _blocking.append(_v)
    if not _blocking:
        try:
            _existing_v = int(existing_seq or 0)
        except Exception:
            _existing_v = 0
        if _existing_v > 0:
            _blocking = [_existing_v]
    _blocking.sort()
    _evt_payload = evt.get("payload") if isinstance(evt, dict) else {}
    _dispatch_fp = (str(_evt_payload.get("dispatch_fingerprint") or "").strip()
                    if isinstance(_evt_payload, dict) else "")
    _queue_idem = _dispatch_fp or str(idem_key or "").strip()
    _payload = {
        "repository": repository, "account": account,
        "issue_number": issue_number, "pr_number": pr_number,
        "context": context[:500],
        "carried_context": carried_context if (target_scene_id or carried_context) else {},
        "engine_config": engine_config if (target_scene_id or engine_config) else None,
        "ref_seq": ref_seq,
        "source_seq": ref_seq,
        "idempotency_key": _queue_idem,
        "fingerprint": fingerprint,
        "dispatch_fingerprint": _dispatch_fp,
        "queued": True,
        "_a2a_queue": {
            "existing_seq": (_blocking[0] if _blocking else existing_seq),
            "blocking_seqs": _blocking,
            "reason": reason,
            "enqueued_at": datetime.now(timezone.utc).isoformat(),
            "dispatch": {
                "runtime_id": runtime_id or 0,
                "backend": backend,
                "skill_name": skill_name,
                "skill_id": skill_id,
                "skill_path": skill_path,
                "evt": evt,
            },
        },
    }
    if qa_verdict_markers:
        _payload.update({k: v for k, v in qa_verdict_markers.items() if v})
    if compensation_info:
        _payload["compensated_by"] = compensation_info.get("compensated_by") or ""
        _payload["source_event_seq"] = int(
            compensation_info.get("source_event_seq") or 0)
        if compensation_info.get("source_pr_number_missing"):
            _payload["source_pr_number_missing"] = True
    return append_queued_a2a_event(
        repo_key, issue_id=f"#{issue_number}", agent_type=agent_name,
        title=_title, summary=summary, payload=_payload,
        context_key=context_key, idempotency_key=_queue_idem,
        skill=skill_name)


_WEBHOOK_REJECTED_METHODS = ["GET", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"]

_WEBHOOK_MAX_BODY_BYTES = 10 * 1024 * 1024


@router.api_route("/webhook/gitcode", methods=_WEBHOOK_REJECTED_METHODS,
                  include_in_schema=False, name="gitcode_webhook_method_reject")
async def gitcode_webhook_method_reject():
    return JSONResponse(
        status_code=405,
        content={"code": 405, "message": "method not allowed: webhook endpoint accepts POST only"},
    )


def _webhook_repo_hint(body: bytes) -> str:
    try:
        payload = json.loads(body or b"")
    except Exception:  
        return ""
    if isinstance(payload, dict):
        repo = payload.get("repository") if isinstance(payload.get("repository"), dict) else None
        if repo and repo.get("full_name"):
            return str(repo.get("full_name"))
        project = payload.get("project") if isinstance(payload.get("project"), dict) else None
        if project and project.get("path_with_namespace"):
            return str(project.get("path_with_namespace"))
    return ""


def _record_webhook_5xx(request: Request, body: bytes, exc: BaseException,
                        provider: str = "gitcode") -> None:
    if request.scope.get("webhook_failure_recorded"):
        return
    try:
        from src.domains.runtime.webhook_inbox import record_webhook_failure
        repo = _webhook_repo_hint(body)
        if not repo:
            return
        from src.kernel.repo_key import canonicalize_repo_full_name
        try:
            repo = canonicalize_repo_full_name(repo, provider) or repo
        except Exception:  
            pass
        record_webhook_failure(
            repo_key=f"{provider}:{repo}", provider=provider,
            headers=dict(request.headers), body=body,
            error=f"{type(exc).__name__}: {exc!r}")
        request.scope["webhook_failure_recorded"] = True
    except Exception:  
        pass


def _log_webhook_5xx(request: Request, exc: BaseException, reason: str = "") -> str:
    try:
        from src.api.exception_handlers import log_api_error
        return log_api_error(request, exc, reason=reason)
    except Exception:  
        return str(request.scope.get("request_id") or "")


def _webhook_5xx_response(request: Request, body: bytes, exc: BaseException,
                          content: dict, *, reason: str) -> JSONResponse:
    rid = _log_webhook_5xx(request, exc, reason)
    _record_webhook_5xx(request, body, exc)
    payload = {"code": 500, **(content or {})}
    if rid:
        payload["request_id"] = rid
    headers = {"X-Request-ID": rid} if rid else None
    return JSONResponse(status_code=500, content=payload, headers=headers)


async def _gitcode_webhook_impl(request: Request, body: bytes):
    gh_event = request.headers.get("X-GitHub-Event", "")
    if gh_event:
        log.info(f"GitCode webhook: GitHub event detected ({gh_event}), processing as GitHub webhook")
        return await _process_github_webhook(body, request.headers, request)

    token = request.headers.get("X-GitCode-Token", "")
    event_header = request.headers.get("X-Gitcode-Event", "unknown")

    client_host = request.client.host if request.client else "unknown"
    xff = request.headers.get("X-Forwarded-For", "")
    xri = request.headers.get("X-Real-IP", "")
    log.info(f"Webhook: from ip={client_host}, xff={xff or 'none'}, xri={xri or 'none'}, "
             f"event={event_header}, body_size={len(body)}, token={'present' if token else 'absent'}")

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        log.warning("Webhook: invalid JSON body")
        return JSONResponse(status_code=400, content={"code": 400, "message": "invalid body"})

    repo = ""
    if isinstance(payload.get("repository"), dict):
        repo = payload["repository"].get("full_name", "") or ""
    if not repo and isinstance(payload.get("project"), dict):
        repo = payload["project"].get("path_with_namespace", "") or ""

    if not repo:
        log.warning("Webhook: could not extract repo from payload")
        return JSONResponse(status_code=400, content={"code": 400, "message": "missing repository"})

    try:
        from src.kernel.repo_key import canonicalize_repo_full_name
        repo = canonicalize_repo_full_name(repo, "gitcode") or repo
    except Exception as e:
        log.warning(f"Webhook: canonicalize repo path failed (repo={repo}): {e}")

    log.info(f"Webhook: extracted repo={repo}")
    _webhook_metrics.record_delivery("gitcode")

    _wh_cfg = _webhook_config(repo, "gitcode")
    expected = str(_wh_cfg.get("webhook_token") or "")
    log.info(f"Webhook: expected_token={'found' if expected else 'none (unmanaged repo)'}")

    if not expected:
        log.warning(f"Webhook rejected: unmanaged repo={repo} event={event_header} "
                    f"hook={_webhook_hook_id(request.headers, payload)} "
                    f"ip={client_host} xff={xff or 'none'}")
        _webhook_metrics.record_reject("gitcode", "unmanaged")
        return JSONResponse(status_code=404, content={"code": 404, "message": "repository not managed"})

    import hmac
    if not hmac.compare_digest(str(token), str(expected)):
        _reason = _reject_reason(token)
        log.warning(f"Webhook rejected: token mismatch for repo={repo} "
                    f"event={event_header} "
                    f"token_fp={_token_fingerprint(token)} "
                    f"expected_fp={_token_fingerprint(expected)} "
                    f"reason={_reason} "
                    f"hook={_webhook_hook_id(request.headers, payload)} "
                    f"managed_hook={_hook_id_label(_wh_cfg)} "
                    f"ip={client_host} xff={xff or 'none'}")
        _record_webhook_reject(repo, "gitcode", event_header, client_host, token, expected)
        _webhook_metrics.record_reject(
            "gitcode", "missing_credentials" if _reason == "absent" else "token_mismatch")
        return JSONResponse(status_code=403, content={"code": 403, "message": "invalid webhook token"})

    log.info(f"Webhook: token OK, repo={repo}, event={event_header}")

    _repo_key = f"gitcode:{repo}"
    if _is_repo_delete_event(event_header, payload):
        result = _handle_repo_deleted(repo, "gitcode", f"event={event_header}")
        if result.get("status") == "repo_deleted":
            return JSONResponse(status_code=200, content=result)
        return _webhook_5xx_response(
            request, body, RuntimeError(f"repo delete failed: {result}"), result,
            reason="repo_delete_failed")

    if _is_repo_rename_event(event_header, payload):
        _rn_result = _handle_repo_renamed(payload, "gitcode")
        if _rn_result.get("status") == "repo_renamed":
            try:
                _enq = persist_webhook_event(_repo_key, "gitcode", event_header,
                                             body, dict(request.headers))
                _rn_result["inbox_id"] = _enq.get("id")
            except Exception as _e:
                log.warning(f"Webhook repo-renamed enqueue failed repo={repo}: {_e}")
                return _webhook_5xx_response(
                    request, body, _e,
                    {"message": "event store failed, retry webhook"}, reason="enqueue_failed")
        log.info(f"Webhook repo-renamed: repo={repo} provider=gitcode "
                 f"status={_rn_result.get('status')}")
        return JSONResponse(status_code=200, content=_rn_result)

    import asyncio as _aio
    loop = _aio.get_event_loop()
    if _skip_no_dispatch_issue_opened(f"gitcode:{repo}", "gitcode", event_header, body):
        return _no_dispatch_skip_response(event_header, f"gitcode:{repo}")
    try:
        _enq = persist_webhook_event(f"gitcode:{repo}", "gitcode", event_header,
                                     body, dict(request.headers))
    except Exception as _e:
        log.warning(f"Webhook: enqueue failed repo={repo}: {_e}")
        return _webhook_5xx_response(
            request, body, _e,
            {"message": "event store failed, retry webhook"}, reason="enqueue_failed")
    log.info(f"Webhook: pipeline queued for repo={repo}, event={event_header}, "
             f"inbox={_enq.get('id')} duplicate={_enq.get('duplicate')}")
    return {"status": "ok", "seq": 0, "inbox_id": _enq.get("id"),
            "duplicate": bool(_enq.get("duplicate")),
            "event_type": event_header, "message": "event persisted"}


@router.post("/webhook/gitcode")
@audited
async def gitcode_webhook(request: Request):
    body = await request.body()
    try:
        return await _gitcode_webhook_impl(request, body)
    except Exception as exc:
        _record_webhook_5xx(request, body, exc, provider="gitcode")
        raise


@router.post("/webhook/github")
@audited
async def github_webhook(request: Request):
    body = await request.body()
    return await _process_github_webhook(body, request.headers, request)


async def _process_github_webhook(body: bytes, headers, request: Optional[Request] = None) -> dict:
    event_header = headers.get("X-GitHub-Event", "unknown")

    client_host = ""
    xff = ""
    if request is not None:
        client_host = request.client.host if request.client else "unknown"
        xff = request.headers.get("X-Forwarded-For", "") or ""
    log.info(f"GitHub Webhook: event={event_header}, body_size={len(body)}")

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        log.warning("GitHub Webhook: invalid JSON body")
        return JSONResponse(status_code=400, content={"code": 400, "message": "invalid body"})

    repo_obj = payload.get("repository", {})
    repo = repo_obj.get("full_name", "") if isinstance(repo_obj, dict) else ""
    if not repo:
        log.warning("GitHub Webhook: could not extract repo from payload")
        return JSONResponse(status_code=400, content={"code": 400, "message": "missing repository"})

    log.info(f"GitHub Webhook: extracted repo={repo}, event={event_header}")
    _webhook_metrics.record_delivery("github")

    _wh_cfg = _webhook_config(repo, "github")
    expected = str(_wh_cfg.get("webhook_token") or "")

    if not expected:
        log.warning(f"GitHub Webhook rejected: unmanaged repo={repo} event={event_header} "
                    f"hook={_webhook_hook_id(headers)} "
                    f"ip={client_host} xff={xff or 'none'}")
        _webhook_metrics.record_reject("github", "unmanaged")
        return JSONResponse(status_code=404, content={"code": 404, "message": "repository not managed"})

    import hashlib, hmac
    signature = headers.get("X-Hub-Signature-256", "")
    token_header = headers.get("X-GitHub-Token", "")
    if not signature and not token_header:
        log.warning(f"GitHub Webhook rejected: missing signature & token for repo={repo} "
                    f"hook={_webhook_hook_id(headers)}")
        _webhook_metrics.record_reject("github", "missing_credentials")
        return JSONResponse(status_code=401, content={"code": 401, "message": "missing signature or token"})
    if signature:
        computed = hmac.new(expected.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(f"sha256={computed}", signature):
            log.warning(f"GitHub Webhook rejected: signature mismatch for repo={repo}, "
                        f"event={event_header}, ip={client_host}, body_size={len(body)} "
                        f"hook={_webhook_hook_id(headers)} "
                        f"secret_source={_wh_cfg.get('webhook_secret_source') or 'unknown'}")
            _webhook_metrics.record_reject("github", "signature_mismatch")
            return JSONResponse(status_code=403, content={"code": 403, "message": "invalid signature"})
    else:
        if not hmac.compare_digest(str(token_header), str(expected)):
            _reason = _reject_reason(token_header)
            log.warning(f"GitHub Webhook rejected: token mismatch for repo={repo} "
                        f"event={event_header} "
                        f"token_fp={_token_fingerprint(token_header)} "
                        f"expected_fp={_token_fingerprint(expected)} "
                        f"reason={_reason} "
                        f"hook={_webhook_hook_id(headers)} "
                        f"managed_hook={_hook_id_label(_wh_cfg)} "
                        f"secret_source={_wh_cfg.get('webhook_secret_source') or 'unknown'} "
                        f"ip={client_host} xff={xff or 'none'}")
            _record_webhook_reject(repo, "github", event_header, client_host,
                                   token_header, expected)
            _webhook_metrics.record_reject("github", "token_mismatch")
            return JSONResponse(status_code=403, content={"code": 403, "message": "invalid token"})

    log.info(f"GitHub Webhook: verified, repo={repo}, event={event_header}")

    _gh_repo_key = f"github:{repo}"
    try:
        _gh_payload = json.loads(body)
    except Exception:
        _gh_payload = {}
    if _is_repo_delete_event(event_header, _gh_payload):
        result = _handle_repo_deleted(repo, "github", f"event={event_header}")
        status_code = 200 if result.get("status") == "repo_deleted" else 500
        return JSONResponse(status_code=status_code, content=result)

    if _is_repo_rename_event(event_header, _gh_payload):
        _rn_result = _handle_repo_renamed(_gh_payload, "github")
        if _rn_result.get("status") == "repo_renamed":
            try:
                _enq = persist_webhook_event(_gh_repo_key, "github", event_header,
                                             body, dict(headers))
                _rn_result["inbox_id"] = _enq.get("id")
            except Exception as _e:
                log.warning(f"GitHub Webhook repo-renamed enqueue failed repo={repo}: {_e}")
                return JSONResponse(status_code=500, content={
                    "code": 500, "message": "event store failed, retry webhook"})
        log.info(f"GitHub Webhook repo-renamed: repo={repo} status={_rn_result.get('status')}")
        return JSONResponse(status_code=200, content=_rn_result)

    if _skip_no_dispatch_issue_opened(f"github:{repo}", "github", event_header, body):
        return _no_dispatch_skip_response(event_header, f"github:{repo}")
    try:
        _enq = persist_webhook_event(f"github:{repo}", "github", event_header,
                                     body, dict(headers))
    except Exception as _e:
        log.warning(f"GitHub Webhook: enqueue failed repo={repo}: {_e}")
        return JSONResponse(status_code=500, content={
            "code": 500, "message": "event store failed, retry webhook"})
    log.info(f"GitHub Webhook: pipeline queued for repo={repo}, event={event_header}, "
             f"inbox={_enq.get('id')} duplicate={_enq.get('duplicate')}")
    return {"status": "ok", "seq": 0, "inbox_id": _enq.get("id"),
            "duplicate": bool(_enq.get("duplicate")),
            "event_type": event_header, "message": "event persisted"}


def _normalize_a2a_repository_or_400(repository):
    try:
        return normalize_a2a_repository(repository)
    except InvalidRepositoryError as _repo_invalid:
        raise _a2a_http_error(
            400, reason_code="invalid_repository", retryable=True,
            message=str(_repo_invalid))


def _resolve_a2a_repo_scope(repository: str):
    from src.domains.runtime.a2a_repo_scope import resolve_a2a_target
    return resolve_a2a_target(repository)


_A2A_REPO_VERDICT_CODES = {
    "not_found": A2A_UPSTREAM_NOT_FOUND,
    "no_permission": A2A_UPSTREAM_FORBIDDEN,
    "unreachable": A2A_UPSTREAM_UNREACHABLE,
    "no_token": A2A_TARGET_NOT_MANAGED,
    "unsupported": A2A_TARGET_INVALID_PROVIDER,
    "assembly_unavailable": "A2A_ASSEMBLY_UNAVAILABLE",
}


def _a2a_target_failure(*, repo_key: str, repository: str, issue_number="",
                        agent_name: str = "", account: str = "", error_code: str,
                        resolution_source: str = "", attempted_keys=(),
                        context: str = "", idempotency_key: str = "",
                        fingerprint: str = "", message: str = "") -> HTTPException:
    from src.domains.runtime.event_store import record_a2a_resolution_failure

    _attempted = [str(k) for k in (attempted_keys or ()) if str(k)]
    _error = {
        "error_code": error_code,
        "repo_key": repo_key,
        "attempted_keys": _attempted,
        "resolution_source": resolution_source,
    }
    _seq = 0
    try:
        _seq = record_a2a_resolution_failure(
            repo_key, error=_error, repository=repository,
            issue_number=str(issue_number or ""), agent_type=agent_name, actor=account,
            context=context, idempotency_key=idempotency_key, fingerprint=fingerprint)
    except Exception as _fe:  
        log.warning(f"A2A #4091: failure trace write failed: {_fe}")
    _traced = _seq > 0
    log.info(f"A2A #4091: target resolution failed — error_code={error_code} "
             f"repo_key={repo_key} resolution_source={resolution_source or 'none'} "
             f"attempted_keys={_attempted} issue=#{issue_number} agent={agent_name} "
             f"seq={_seq} traced={_traced}")
    _message = message or (
        f"A2A 目标仓库解析/可达性校验失败（{error_code}）：repository='{repository}' "
        f"未取得可派发的仓库键，本次交办未派发"
        + (f"、已落事件终态（seq={_seq}）" if _traced
           else "；失败留痕写入失败（未落事件终态），请检查事件库可用性")
    )
    _exc = _a2a_http_error(
        400, reason_code=error_code, message=_message,
        error_code=error_code,
        detail={
            "error_code": error_code,
            "repo_key": repo_key,
            "attempted_keys": _attempted,
            "resolution_source": resolution_source,
            "seq": _seq,
            "hint": ("请先在平台上托管该仓库（或校正 owner/repo 拼写）后重试；"
                     "不要改用账号名作为仓库属主重试"),
        })
    return _exc


def _a2a_repo_known(repo_key: str) -> bool:
    if not repo_key:
        return False
    try:
        from src.domains.mgmt.public import repo_registered_any
        return bool(repo_registered_any(repo_key))
    except Exception as _re:
        log.warning(f"A2A: managed_repos lookup failed during auth (treated as unknown): "
                    f"{repo_key}: {_re}")
        return False


def _classify_a2a_session_failure(token: str, repo_key: str) -> str:
    from src.kernel.auth_sdk.auth_token import (
        SESSION_TOKEN_PREFIX, classify_session_token_failure, inspect_session_token)
    from src.kernel.repo_key import same_repo_key
    if not token or not token.startswith(SESSION_TOKEN_PREFIX):
        return ""
    state = inspect_session_token(token) or {}
    info = state.get("info") or {}
    if not same_repo_key(str(info.get("repo_key") or ""), repo_key):
        return ""
    _session_key = state.get("session_key") or info.get("session_key") or ""
    _task_status = ""
    if _session_key:
        from src.domains.runtime import public as _rt_public
        _task_status = _rt_public.task_status_by_id(_session_key)
    return classify_session_token_failure(token, _task_status)


def _authorize_a2a(request: Request, repo_key: str) -> dict | None:
    _auth = (request.headers.get("Authorization", "") or "").replace("Bearer ", "").strip()
    if not _auth:
        _auth = request.headers.get("X-Bot-Token", "") or ""
    if not repo_key:
        log.warning("A2A: missing repository, reject")
        raise _a2a_http_error(400, reason_code="missing_repository", retryable=True,
                                 message="missing repository in payload")
    from src.domains.mgmt.public import get_repo_bot_token_no_global
    from src.kernel.auth_sdk.auth_token import (
        SESSION_TOKEN_FAILURE_ACTIONS, TOKEN_REVOKED_OR_TASK_FINISHED,
        verify_session_token, verify_session_token_for_repo)
    _expected = get_repo_bot_token_no_global(repo_key) or ""
    _bot_ok = bool(_expected) and _auth == _expected
    _session_info = verify_session_token_for_repo(_auth, repo_key)
    _session_ok = bool(_session_info)
    if _bot_ok or _session_ok:
        log.info(f"A2A: token OK (bot={_bot_ok}, session={_session_ok}) repo={repo_key}")
        return _session_info if _session_ok else None
    _raw_session_info = verify_session_token(_auth)
    if _raw_session_info and _raw_session_info.get("repo_key"):
        _session_repo = _raw_session_info["repo_key"]
        from src.kernel.repo_key import same_repo_key as _same_session_repo
        if not _same_session_repo(_session_repo, repo_key):
            _session_bot_token = get_repo_bot_token_no_global(_session_repo) or ""
            if _session_bot_token and _session_bot_token == _expected:
                log.info(f"A2A: trust domain (same bot token) session_repo={_session_repo} → target_repo={repo_key}")
                return None
            try:
                from src.domains.mgmt.public import get_host_user_id
                _session_host = str(get_host_user_id(_session_repo) or "")
                _target_host = str(get_host_user_id(repo_key) or "")
                if _session_host not in ("", "0") and _session_host == _target_host:
                    log.info(f"A2A: trust domain (same host_user_id={_session_host}) session_repo={_session_repo} → target_repo={repo_key}")
                    return None
            except Exception:  
                pass
            try:
                from src.domains.mgmt import public as _mg_pub_lr
                import json as _json
                for row in _mg_pub_lr.scene_linked_repos_rows_any(_session_repo):
                    _lr = row[0] or ""
                    _adv = row[1] or ""
                    for _lr_str in (_lr, _json.loads(_adv).get("linked_repos", "[]") if _adv else "[]"):
                        if not _lr_str:
                            continue
                        try:
                            _lr_list = _json.loads(_lr_str) if isinstance(_lr_str, str) else _lr_str
                        except Exception:
                            continue
                        for _lr_item in (_lr_list or []):
                            if isinstance(_lr_item, dict) and _lr_item.get("repo_key") == repo_key:
                                log.info(f"A2A: trust domain (linked repo) session_repo={_session_repo} → target_repo={repo_key}")
                                return None
            except Exception as _le:
                log.warning(f"A2A: linked repo trust check failed: {_le}")
    if not _expected:
        if _a2a_repo_known(repo_key):
            log.info(f"A2A: repo known without resolvable bot token, downstream token "
                     f"resolution applies: {repo_key}")
            return None
        log.warning(f"A2A: rejected — repository not managed and no matching session token "
                    f"(error_code={A2A_TARGET_NOT_MANAGED}) repo={repo_key}")
        raise _a2a_http_error(
            403, reason_code=A2A_TARGET_NOT_MANAGED, error_code=A2A_TARGET_NOT_MANAGED,
            retryable=False, detail={"repo_key": repo_key},
            message=("目标仓库未托管且调用方无该仓库凭据：本次 A2A 未派发、也不会"
                     "以 'defer to downstream' 放行；请先在平台上托管该仓库后重试"))
    _fail_code = _classify_a2a_session_failure(_auth, repo_key)
    if _fail_code == TOKEN_REVOKED_OR_TASK_FINISHED:
        log.warning(
            f"A2A: unauthorized — 任务已终态，会话 token 已撤销，调用方应停止轮询 "
            f"repo={repo_key} auth_code={TOKEN_REVOKED_OR_TASK_FINISHED}")
        raise _a2a_http_error(
            403, reason_code="token_revoked_task_finished", error_code="invalid_token",
            retryable=False,
            detail={
                "auth_code": TOKEN_REVOKED_OR_TASK_FINISHED,
                "action": SESSION_TOKEN_FAILURE_ACTIONS[TOKEN_REVOKED_OR_TASK_FINISHED],
                "repo_key": repo_key,
            },
            message=("会话 token 所属任务已终态、token 已被撤销：请立即停止轮询"
                     "（stop_task_no_recovery），不要重试或恢复"))
    log.warning(f"A2A: unauthorized (token mismatch) for repo={repo_key}")
    raise _a2a_http_error(403, reason_code="invalid_token", retryable=False,
                          message="invalid token")


class A2AHandoffBody(BaseModel):
    agent: str = ""
    payload: dict = {}
    idempotency_key: str = Field(
        default="",
        description="幂等键（Issue #544，1-128 位 [A-Za-z0-9_:.-]）：同仓同键返回已有事件；"
                    "也可放 payload.idempotency_key（body 顶层优先）。Issue #2248：修复轮应"
                    "使用带轮次/PR head sha 的新键（如 issue-<N>-a2a-qa-r<轮次>-<sha7>）；"
                    "命中终态旧事件时 force=true 可越过幂等短路。")
    queue: bool = Field(
        default=False,
        description="仅排队，不立即派发：命中同 issue+scene+agent 活跃事件时把本次交办"
                    "排队，前序事件终态后自动派发；不越过 downstream_running 门禁。"
                    "Issue #5379：QA 复审命中 qa_review_downstream_coding_active 时，"
                    "queue=true 会把复审落 queued 事件（阻塞前序=全部活跃 coding seq），"
                    "coding 终态后自动补派；未声明 queue 则返回 retryable/retry_after/"
                    "blocking_seqs 供程序化等待。也可放 payload.queue（body 顶层优先）。")
    force: bool = Field(
        default=False,
        description="立即派发：越过 downstream_running / duplicate_key / active_dispatch "
                    "三类派发门禁并立即新建事件。顶层 force（body 顶层）与 payload.force=true "
                    "语义等价，任一处为 true 即生效。Issue #2248：idempotency_key 命中终态"
                    "旧事件（completed/failed/cancelled/timeout）时，force=true 同样越过幂等"
                    "命中短路，按派生新轮次键落库；活跃事件命中仍返回原事件。注意：对派发"
                    "门禁（issue+scene+agent 时间窗）更换 idempotency_key 无效。修复轮建议"
                    "使用带轮次/PR head sha 的新键（如 issue-<N>-a2a-qa-r<轮次>-<sha7>）。"
                    "Issue #5379：force=true 同时放行 QA 复审的 qa_review_* 门禁（合法重审/"
                    "人工强制场景），不绕过真实并发保护。Issue #6047：对「平台任务 cancelled "
                    "且 VCS Issue 仍 open」的生命周期门禁，force=true 可越过并立即重发；"
                    "VCS Issue 已 closed / VCS 状态不可确认（unknown）时 force=true 一律不放行。")
    source_event_seq: int = Field(
        default=0,
        description="Issue #2050：源段事件 seq（结构化 handoff 调用必带）。"
                    "用于审计交棒来源段与幂等键派生；兼容 payload.source_event_seq / payload.source_seq。"
                    "Issue #5379：该 seq 同时用于下游 active 守卫的 source=self 排除——"
                    "会话 token 不可反查时，显式传入可避免自身 running 事件造成自我阻塞。")
    allow_queue: Optional[bool] = Field(
        default=None,
        description="Issue #4360：允许本地绑定引擎接管当前 stage 的 queued 节点。"
                    "开启后，场景节点 engine_runtime_ids 命中本机时派发前 hold 形成接管窗口；"
                    "默认关闭，未显式请求行为与现状一致。也可放 payload.allow_queue。"
                    "三态：未传→环境变量；显式 false→禁用（覆盖 env=1）；显式 true→启用。")
    workspace_strict: str = Field(
        default="",
        description="Issue #4429：请求级基线闸门 STRICT 覆盖（1/0，也接受 true/false/on/off）。"
                    "优先级：请求 > worker 进程 GRAPE_WORKSPACE_STRICT > 默认 1；非法值保持默认。"
                    "传 0 表示基线分叉无法自愈时降级为告警并继续复用工作区。")


class A2ABaseShaResolveBody(BaseModel):
    repository: str = Field(
        default="", description="Repository in 'owner/repo' format.")
    issue_number: int | str | None = Field(
        default=None,
        description="Issue anchor. When event_seq is omitted the latest a2a_event "
                    "of this Issue is backfilled with the resolved snapshot.")
    pr_number: int | str | None = Field(
        default=None,
        description="Optional PR anchor; its base.sha is the first resolution source. "
                    "0 / empty means 'no PR' (build card) and resolves via target branch.")
    task_id: str = Field(
        default="",
        description="Optional execution task anchor. When set, the task's issue/event "
                    "is used for backfill and the response reports runtime readiness "
                    "(commit binding) separately from base-sha resolution.")
    target_branch: str = Field(
        default="",
        description="Target branch; its remote tip is used when PR base.sha is absent.")
    event_seq: int = Field(
        default=0,
        description="Optional exact event seq to backfill; takes precedence over "
                    "the issue/pr anchor lookup.")


def _scene_node_order(repo_key: str, issue_number, default_scene_id: str = "default") -> dict:
    from src.domains.mgmt.pipeline_config import get_pipeline_config, node_role
    from src.api.session_store import get_issue_scene
    _scene_id = default_scene_id
    try:
        _sid, _ = get_issue_scene(repo_key, f"#{issue_number}")
        _scene_id = _sid or default_scene_id
    except Exception:
        _scene_id = default_scene_id
    _cfg = get_pipeline_config(_scene_id or "default", repo_key=repo_key) or {}
    _nodes = [n for n in (_cfg.get("nodes") or []) if isinstance(n, dict)]
    _by_id = {str(n.get("id") or ""): n for n in _nodes if n.get("id")}
    order = {}
    for n in _nodes:
        _nid = str(n.get("id") or "").strip()
        _nxt = str(n.get("next") or "").strip()
        _nxt_node = _by_id.get(_nxt)
        _target = "done" if (not _nxt or _nxt.lower() in ("done", "complete", "end")) else node_role(_nxt_node or {"id": _nxt})
        if _nid:
            order[_nid] = _target
        _tag = str(n.get("tag") or "").strip()
        if _tag and _tag != _nid:
            order.setdefault(_tag, _target)
    return order

def _node_id(node) -> str:
    if not isinstance(node, dict):
        return ""
    return str(node.get("id") or node.get("tag") or "")


def _scene_node_check(repo_key: str, issue_number, agent_name: str) -> dict:
    from src.api.scene_targets import (
        empty_scene_targets,
        node_dispatch_names,
        resolve_scene_targets,
    )
    from src.api.session_store import get_issue_scene
    _scene_id = "default"
    _operator_id = ""
    try:
        _sid, _op_uid = get_issue_scene(repo_key, f"#{issue_number}")
        _scene_id = _sid or "default"
        _operator_id = _op_uid or ""
    except Exception:
        _scene_id = "default"
        _operator_id = ""
    try:
        _res = resolve_scene_targets(_scene_id, repo_key=repo_key,
                                     operator_id=_operator_id)
    except Exception:
        _res = empty_scene_targets(_scene_id)
    nodes = (_res.get("cfg") or {}).get("nodes") or []
    valid_targets = list(_res.get("valid_targets") or [])
    available_nodes = _res.get("available_nodes") or []
    target = str(agent_name or "")
    matched = next(
        (n for n in available_nodes
         if isinstance(n, dict) and target in node_dispatch_names(n)),
        None,
    )
    in_scene = target in valid_targets or matched is not None
    conflict_reason = ""
    if not in_scene:
        target_reasons = _res.get("target_reasons") or {}
        conflict_reason = target_reasons.get(target) or REASON_NOT_IN_SCENE
    return {
        "scene_id": _scene_id,
        "nodes": nodes,
        "in_scene": in_scene,
        "node": matched,
        "valid_targets": valid_targets,
        "conflict_reason": conflict_reason,
    }


def _handoff_target_scene_owner_uid(repo_key: str, scene_id: str) -> str | None:
    from src.kernel.config import log
    try:
        from src.domains.runtime.scene_owner_uid import resolve_scene_owner_uid

        _uid = resolve_scene_owner_uid(repo_key, scene_id)
        if _uid:
            return str(_uid).strip()
        log.info(f"A2A #568: target scene {scene_id} owner unresolved, "
                 f"keep issue scene_user_id unchanged (Issue #4486)")
    except Exception as _e:
        log.warning(f"A2A #568: resolve target scene owner failed (scene={scene_id}): {_e}")
    return None


def _refresh_issue_scene_after_handoff(repo_key: str, issue_number: str, target_scene_id: str) -> str:
    from src.kernel.config import log
    effective_scene_id = ""
    try:
        from src.domains.mgmt import public as _mg_pub_8c7c25
        effective_scene_id = _mg_pub_8c7c25.scene_id_exists_any(target_scene_id, repo_key)
    except Exception as _e:
        log.warning(f"A2A #568: target scene existence check failed: {_e}")
        return ""
    if not effective_scene_id:
        log.info(f"A2A #568: target scene '{target_scene_id}' has no active DB row under repo={repo_key}, skip scene refresh")
        return ""
    try:
        from src.api.session_store import set_issue_scene
        _owner_uid = _handoff_target_scene_owner_uid(repo_key, effective_scene_id)
        set_issue_scene(repo_key, f"#{issue_number}", effective_scene_id, scene_user_id=_owner_uid)
        log.info(f"A2A #568: issue scene refreshed to effective scene={effective_scene_id} "
                 f"(issue=#{issue_number}, uid={_owner_uid if _owner_uid is not None else 'preserve'})")
    except Exception as _e:
        log.warning(f"A2A #568: issue scene refresh failed: {_e}")
    return effective_scene_id


def _handoff_dispatch_retry_limit() -> int:
    try:
        return max(0, int(os.environ.get("GRAPE_A2A_HANDOFF_RETRY_LIMIT", "2")))
    except (TypeError, ValueError):
        return 2


def _dispatch_handoff_a2a(repo_key: str, seq: int, target_node: str, evt: dict,
                          issue_number, repository: str, ref_seq: int = 0,
                          skill_name: str = "", skill_id: int = 0,
                          skill_path: str = "", backend: str = "",
                          guard_state: dict | None = None,
                          queue_requested: bool = False,
                          queue_explicit: bool = False) -> dict:
    from src.domains.runtime.pipeline.event_pipeline import _fail_event

    attempts = 1 + _handoff_dispatch_retry_limit()
    last_err = ""
    for attempt in range(1, attempts + 1):
        try:
            result = run_a2a_dispatch(
                repo_key, seq, target_node, evt,
                skill_name=skill_name, skill_id=skill_id, skill_path=skill_path,
                runtime_id=0, backend=backend,
                issue_number=str(issue_number or ""),
                repository=repository, ref_seq=int(ref_seq or 0),
                guard_state=guard_state,
                allow_queue=False,
                queue_requested=bool(queue_requested),
                queue_explicit=bool(queue_explicit),
            )
        except A2ADispatchTimeout as _to:
            log.warning(f"A2A #8488: cross-pipeline handoff dispatch timed out "
                        f"accepted seq={seq} target={target_node}: {opt_truncate(str(_to), 'GRAPE_A2A_TIMEOUT_REASON_MAX')}")
            return {"status": "accepted_unconfirmed", "attempts": attempt,
                    "dispatch": {
                        "status": "accepted_unconfirmed", "seq": seq,
                        "accepted": True,
                        "acceptance_status": "accepted_unconfirmed",
                        "event_seq": seq,
                        "reason": opt_truncate(str(_to), "GRAPE_A2A_TIMEOUT_REASON_MAX"),
                        "hint": _a2a_dispatch_timeout_hint(seq)}}
        except Exception as _de:
            result = {"status": "failed", "seq": 0, "error": str(_de)}
        if isinstance(result, dict) and result.get("status") == "skipped":
            log.info(f"A2A #2327: handoff dispatch rejected seq={seq} "
                     f"reason={result.get('skipped') or 'skipped'}")
            return {"status": "rejected", "attempts": attempt, "dispatch": result,
                    "reason": result.get("reason") or result.get("skipped") or ""}
        if (isinstance(result, dict) and result.get("status") == "failed"
                and result.get("error_code") == A2A_TARGET_SCENE_NOT_IN_REPO):
            log.warning(f"A2A #2327: handoff dispatch rejected without retry seq={seq} "
                        f"reason={result.get('error') or ''}"[:300])
            return {"status": "failed", "attempts": attempt, "dispatch": result,
                    "reason": result.get("error") or ""}
        if isinstance(result, dict) and result.get("status") == "queued":
            log.info(f"A2A #5418: handoff dispatch queued (engine unreachable) seq={seq}")
            return {"status": "queued", "attempts": attempt, "dispatch": result}
        if isinstance(result, dict) and result.get("status") != "failed" and result.get("seq"):
            if attempt > 1:
                log.info(f"A2A #2327: handoff dispatch succeeded on attempt {attempt} seq={seq}")
            return {"status": "ok", "attempts": attempt, "dispatch": result}
        last_err = (result or {}).get("error") if isinstance(result, dict) else ""
        last_err = last_err or "dispatch returned no task"
        log.warning(f"A2A #2327: handoff dispatch failed attempt {attempt}/{attempts} seq={seq}: {str(last_err)[:200]}")
    _fail_event(
        seq,
        f"跨流水线 A2A 派发失败（target={target_node}，已重试 {attempts - 1} 次）: {str(last_err)[:200]}",
        diag={
            "code": "dispatch_failed",
            "target_node": target_node,
            "phase": "cross_pipeline_handoff",
            "attempts": attempts,
            "ref_seq": int(ref_seq or 0),
        },
    )
    return {"status": "failed", "attempts": attempts, "error": "dispatch_failed",
            "reason": str(last_err)[:200]}


def _repo_scene_options(repo_key: str) -> list[dict]:
    try:
        from src.domains.mgmt.pipeline_config import get_scenes
        _rows = get_scenes(repo_key=repo_key, minimal=True) or []
    except Exception as _e:
        log.warning(f"A2A scene-gate: list repo scenes failed repo={repo_key}: {_e}")
        return []
    return [{"id": _s.get("id") or "",
             "name": _s.get("display_name") or _s.get("name") or ""}
            for _s in _rows]


def _handoff_release_claim(state):
    if not state.anchor_claimed:
        return
    from src.api.a2a_handoff_anchor import (
        release_issue_sync_anchor as _release_anchor)
    _release_anchor(state.repo_key, state.issue_sync_anchor)


_CROSS_PIPELINE_HANDOFF_ANNOTATIONS = dict(
    repo_key=str,
    issue_number=str,
    target_scene_id=str,
    target_node=str,
    carried_context=dict,
    target_assignee=str,
    engine_config=dict,
    context=str,
    repository=str,
    account=str,
    source_seq=int,
    guard_state=dict | None,
    degraded=dict | None,
    workspace_strict=str,
    queue_requested=bool,
    queue_explicit=bool,
    issue_sync_anchor=dict | None,
    force=bool,
    idempotency_key=str,
    target_cfg=dict | None,
    target_scene_name=str | None,
    target_nodes=list | None,
    anchor_claimed=bool,
    target_branch_1753=str | None,
    old_assignee=str | None,
    cc=dict | None,
    source_scene_6892=str | None,
    handoff_context=str | None,
    baseline_note_1753=str | None,
    handoff_skill=str | None,
    handoff_skill_id=int | None,
    handoff_skill_path=str | None,
    handoff_skill_origin=str | None,
    closed_snapshots_6892=list,
    seq=int | None,
    target_branch_source_scene_work_branch=str | None,
)



class CrossPipelineHandoffState:
    __slots__ = (
        "repo_key",
        "issue_number",
        "target_scene_id",
        "target_node",
        "carried_context",
        "target_assignee",
        "engine_config",
        "context",
        "repository",
        "account",
        "source_seq",
        "guard_state",
        "degraded",
        "workspace_strict",
        "queue_requested",
        "queue_explicit",
        "issue_sync_anchor",
        "force",
        "idempotency_key",
        "target_cfg",
        "target_scene_name",
        "target_nodes",
        "anchor_claimed",
        "target_branch_1753",
        "old_assignee",
        "cc",
        "source_scene_6892",
        "handoff_context",
        "baseline_note_1753",
        "handoff_skill",
        "handoff_skill_id",
        "handoff_skill_path",
        "handoff_skill_origin",
        "closed_snapshots_6892",
        "seq",
        "target_branch_source_scene_work_branch",
    )
    __annotations__ = build_annotations(__slots__, _CROSS_PIPELINE_HANDOFF_ANNOTATIONS)
    __required__ = frozenset({
        "repo_key", "issue_number", "target_scene_id", "target_node",
        "carried_context", "target_assignee", "engine_config", "context",
        "repository", "account", "source_seq", "guard_state", "degraded",
        "workspace_strict", "queue_requested", "queue_explicit",
        "issue_sync_anchor", "force",
    })

    def __init__(self, **fields):
        init_slotted(self, fields, type(self).__required__)




def _handoff_validate_scene(state):
    from src.domains.mgmt.pipeline_config import get_pipeline_config
    from src.domains.mgmt.pipeline_config import scene_exists_in_repo
    from src.kernel.config import log

    target_cfg = get_pipeline_config(state.target_scene_id, repo_key=state.repo_key)
    if not target_cfg:
        log.info(f"A2A #568: target scene '{state.target_scene_id}' not found under repo={state.repo_key}, handoff rejected")
        return {"ok": False, "error": "target_scene_not_found"}
    if not scene_exists_in_repo(state.target_scene_id, state.repo_key):
        _avail = _repo_scene_options(state.repo_key)
        log.info(
            "A2A scene-gate: target scene '%s' resolvable but not applied in repo=%s (available=%d), handoff rejected",
            state.target_scene_id, state.repo_key, len(_avail))
        return {"ok": False, "error": "target_scene_not_in_repo",
                "requested_scene_id": state.target_scene_id,
                "available_scenes": _avail}
    state.target_cfg = target_cfg
    state.target_scene_name = target_cfg.get("display_name", state.target_scene_id) if target_cfg else state.target_scene_id
    target_nodes = (target_cfg or {}).get("nodes") or []
    target_node_ids = [n.get("id") or n.get("tag") for n in target_nodes]
    if state.target_node not in target_node_ids:
        log.info(f"A2A #329: target scene '{state.target_scene_id}' does not contain node '{state.target_node}', nodes={target_node_ids}")
        return {"ok": False, "error": "target_scene_missing_node"}
    state.target_nodes = target_nodes


def _handoff_claim_anchor(state):
    state.anchor_claimed = False
    if not state.issue_sync_anchor or state.force:
        return
    from src.api.a2a_handoff_anchor import (
        claim_issue_sync_anchor as _claim_anchor,
        record_issue_sync_anchor_skip as _record_anchor_skip,
    )
    _anchor_kind, _anchor_info = _claim_anchor(
        state.repo_key, state.issue_number, state.target_node, state.issue_sync_anchor)
    if _anchor_kind == "duplicate":
        _aseq = int((_anchor_info or {}).get("seq") or 0)
        _record_anchor_skip(state.repo_key, state.issue_number, state.target_node,
                            state.issue_sync_anchor, _anchor_info)
        from src.kernel.config import log
        log.info(f"A2A #7007: cross-pipeline issue-sync anchor duplicate "
                 f"key={state.issue_sync_anchor.get('key')} existing_seq={_aseq} "
                 f"issue=#{state.issue_number} target={state.target_node}")
        return {"ok": False, "error": "issue_sync_already_handed_off",
                "existing_seq": _aseq,
                "original_event": (_duplicate_a2a_original_refs(state.repo_key, _aseq)
                                   if _aseq else None),
                "issue_sync_key": state.issue_sync_anchor.get("key", "")}
    state.anchor_claimed = _anchor_kind == "claimed"


def _handoff_normalize_target_branch(state):
    from src.api.session_store import (
        TARGET_BRANCH_SOURCE_SCENE_WORK_BRANCH,
        TARGET_BRANCH_SOURCE_UNCONFIRMED_NO_SCENE_WORK_BRANCH,
        get_scene_work_branch,
    )
    state.target_branch_source_scene_work_branch = TARGET_BRANCH_SOURCE_SCENE_WORK_BRANCH
    from src.kernel.config import log
    _target_branch_1753 = get_scene_work_branch(
        state.repo_key, scene_id=state.target_scene_id)
    if _target_branch_1753:
        try:
            _target_branch_1753, _wb_note_1753 = resolve_work_branch(
                state.repo_key, _target_branch_1753)
            if _wb_note_1753:
                log.warning(f"A2A #1753: target scene work_branch fallback: {_wb_note_1753} "
                            f"(target scene={state.target_scene_id}, issue=#{state.issue_number})")
        except (OSError, RuntimeError, TimeoutError) as _wb_err_1753:
            log.warning(f"A2A #1753: validate target scene work_branch failed, "
                        f"keep configured: {_wb_err_1753}")
    if isinstance(state.carried_context, dict) and not _target_branch_1753 \
            and state.carried_context.get("target_branch_source") == TARGET_BRANCH_SOURCE_SCENE_WORK_BRANCH:
        state.carried_context["target_branch_source"] = TARGET_BRANCH_SOURCE_UNCONFIRMED_NO_SCENE_WORK_BRANCH
        _stale_replaced_1753 = state.carried_context.pop("target_branch_replaced", "")
        log.info(f"A2A #1753: accepting scene has no work_branch, invalidate stale authoritative "
                 f"target_branch={state.carried_context.get('target_branch', '')} "
                 f"(replaced={_stale_replaced_1753 or '-'}, multi-hop residue, issue=#{state.issue_number})")
    if _target_branch_1753 and isinstance(state.carried_context, dict):
        _prev_branch_1753 = str(state.carried_context.get("target_branch", "") or "").strip()
        state.carried_context["target_branch"] = _target_branch_1753
        state.carried_context["target_branch_source"] = TARGET_BRANCH_SOURCE_SCENE_WORK_BRANCH
        if _prev_branch_1753 and _prev_branch_1753 != _target_branch_1753:
            state.carried_context["target_branch_replaced"] = _prev_branch_1753
            log.info(f"A2A #1753: carried target_branch replaced {_prev_branch_1753} -> {_target_branch_1753} "
                     f"(target scene={state.target_scene_id}, issue=#{state.issue_number})")
        else:
            log.info(f"A2A #1753: carried target_branch={_target_branch_1753} "
                     f"(target scene={state.target_scene_id}, issue=#{state.issue_number})")
    state.target_branch_1753 = _target_branch_1753


def _handoff_backfill_issue_number(state):
    from src.kernel.config import log
    try:
        _cc_pre = state.carried_context if isinstance(state.carried_context, dict) else {}
        _resolved_num, _resolved_via = _resolve_cross_repo_issue_number(
            state.repo_key, state.issue_number, _cc_pre)
        if _resolved_via in ("target_field", "db_mapping") and _resolved_num != str(state.issue_number).strip().lstrip("#"):
            log.info(f"A2A #755: cross-pipeline issue_number backfilled {state.issue_number} -> {_resolved_num} "
                     f"(via {_resolved_via}, repo={state.repo_key})")
            state.issue_number = _resolved_num
            if isinstance(state.carried_context, dict):
                state.carried_context["target_issue_number"] = native_issue_number(_resolved_num)
    except Exception as _755_e:
        log.warning(f"A2A #755: cross-pipeline issue_number backfill failed, keep original: {_755_e}")


def _handoff_source_scene(state):
    from src.kernel.config import log
    _source_scene_6892 = ""
    try:
        from src.domains.runtime.event_store import find_event_by_seq as _find_ev_6892
        if int(state.source_seq or 0) > 0:
            _src_ev_6892 = _find_ev_6892(state.repo_key, int(state.source_seq))
            if _src_ev_6892:
                _source_scene_6892 = str(_src_ev_6892.get("scene_id") or "").strip()
    except Exception as _sse_6892:
        log.debug(f"A2A #6892: read source event scene failed: {_sse_6892}")
    if not _source_scene_6892:
        try:
            from src.api.session_store import get_issue_bound_scene as _get_bound_6892
            _source_scene_6892, _ = _get_bound_6892(state.repo_key, f"#{state.issue_number}")
            _source_scene_6892 = str(_source_scene_6892 or "").strip()
        except Exception as _bsse_6892:
            log.debug(f"A2A #6892: read issue bound scene failed: {_bsse_6892}")
    state.source_scene_6892 = _source_scene_6892


def _handoff_duplicate_guard(state):
    from src.kernel.config import log
    # 2. Duplicate handoff check: match real a2a_event history by issue + target agent
    #    (Issue #7727). payload target_scene_id/target_node are routing inputs and are
    #    never duplicate evidence on their own; source_seq / idempotency_key extend the
    #    match to completed events. Issue #587: terminal events do not block a new round.
    #    Issue #7007: force explicitly redistributes even when an active event exists.
    _dup_handoff = {}
    if not state.force:
        _dup_handoff = _find_duplicate_handoff_event(
            state.repo_key, f"#{state.issue_number}", state.target_node,
            source_seq=int(state.source_seq or 0),
            idempotency_key=str(state.idempotency_key or "").strip(),
            target_scene_id=state.target_scene_id,
            exclude_seq=int(state.source_seq or 0),
            degraded=state.degraded)
    if _dup_handoff:
        _existing_seq = int(_dup_handoff.get("seq") or 0)
        _existing_agent = str(_dup_handoff.get("agent") or state.target_node or "")
        _checked_dims = list(_dup_handoff.get("checked_dimensions") or [])
        log.info(f"A2A #7727: duplicate handoff skip — issue=#{state.issue_number} "
                 f"target={state.target_node} existing_seq={_existing_seq} "
                 f"existing_agent={_existing_agent} dims={_checked_dims}")
        _handoff_release_claim(state)
        # Issue #729：拦截时携带原事件的任务产物引用（task_ref/result_ref），
        # 跨流水线下游凭引用可定位并续接原任务产物
        return {
            "ok": False, "error": "duplicate_handoff",
            "existing_seq": _existing_seq,
            "existing_status": str(_dup_handoff.get("status") or ""),
            "existing_agent": _existing_agent,
            "idempotency_key": str(
                _dup_handoff.get("idempotency_key")
                or state.idempotency_key or "").strip(),
            "checked_dimensions": _checked_dims,
            "original_event": _duplicate_a2a_original_refs(state.repo_key, _existing_seq),
        }



def _handoff_update_issue_state(state):
    from src.kernel.config import log
    _old_assignee = ""
    try:
        from src.api.session_store import get_issue_assignee
        _old_assignee = get_issue_assignee(state.repo_key, f"#{state.issue_number}") or ""
    except Exception as _oe:  
        log.debug(f"A2A #329: read old assignee failed (audit only): {_oe}")

    try:
        from src.api.session_store import set_issue_stage
        _issue_key = f"#{state.issue_number}"
        _issue_num = native_issue_number(state.issue_number)
        _effective_sid = _refresh_issue_scene_after_handoff(
            state.repo_key, state.issue_number, state.target_scene_id)
        if not _effective_sid:
            log.warning(
                f"A2A scene-gate: handoff rejected — target scene '{state.target_scene_id}' "
                f"has no active row under repo={state.repo_key} (issue=#{state.issue_number})")
            _handoff_release_claim(state)
            return {"ok": False, "error": "target_scene_not_in_repo",
                    "requested_scene_id": state.target_scene_id,
                    "available_scenes": _repo_scene_options(state.repo_key)}
        set_issue_stage(state.repo_key, _issue_key, state.target_node, state.target_node,
                        assignee=state.target_assignee)
        log.info(f"A2A #329: issue_state updated scene={state.target_scene_id} stage={state.target_node} old_assignee={_old_assignee}")
    except Exception as _se:
        log.warning(f"A2A #329: issue_state update failed: {_se}")
    state.old_assignee = _old_assignee
    state.cc = state.carried_context if isinstance(state.carried_context, dict) else {}


def _handoff_persist_context_and_audit(state):
    from src.kernel.config import log
    _cc = state.cc
    try:
        _tgt_num_755 = str(state.issue_number).strip().lstrip("#")
        if is_native_issue_ident(_tgt_num_755):
            _cc["target_issue_number"] = native_issue_number(_tgt_num_755)
    except Exception:  
        pass
    if _cc:
        try:
            from src.api.session_store import _sync_issue_fields
            _sync_issue_fields(
                state.repo_key, f"#{state.issue_number}",
                {"carried_context": json.dumps(_cc)}, touch_updated_at=False)
        except Exception as _ce:  
            log.warning(f"A2A #329: carried_context persist failed: {_ce}")

    if state.target_assignee:
        try:
            from src.domains.runtime.event_store import append_event
            append_event(
                repo_key=state.repo_key,
                event_type="assignee_changed",
                title=f"Assignee changed to {state.target_assignee}",
                issue_id=f"#{state.issue_number}",
                agent_type="vod",
                source="a2a",
                actor="",
                summary=f"Cross-pipeline handoff: assignee changed from {state.old_assignee or '(none)'} to {state.target_assignee}",
                payload={
                    "repository": state.repository,
                    "issue_number": state.issue_number,
                    "old_assignee": state.old_assignee,
                    "new_assignee": state.target_assignee,
                    "target_scene_id": state.target_scene_id,
                    "source_issue_number": _cc.get("source_issue_number", ""),
                },
                status="completed",
                scene_id=state.target_scene_id,
            )
            log.info(f"A2A #329: assignee changed from {state.old_assignee or '(none)'} to {state.target_assignee} for issue=#{state.issue_number}")
        except Exception as _ae:
            log.warning(f"A2A #329: assignee change event failed: {_ae}")

    try:
        from src.domains.runtime.event_store import append_event
    except Exception:
        pass
    from src.domains.runtime.event_store import (
        close_inflight_events_for_handoff_on_cursor as _close_on_cursor_6892,
    )
    from src.domains.runtime.event_store import reopen_handed_off_events as _reopen_6892
    from src.domains.runtime.event_store import (
        stamp_superseded_by_seq_on_cursor as _stamp_superseded_by_6892,
    )
    from src.domains.runtime.event_store import (
        withdraw_cross_scene_handoff as _withdraw_handoff_7613,
    )
    _closed_snapshots_6892 = []
    _handoff_seq_7613 = 0

    def _rollback_handoff_closure(reason: str = "") -> list:
        _reopened = []
        if _closed_snapshots_6892:
            _reopened = _reopen_6892(_closed_snapshots_6892)
        if _handoff_seq_7613:
            _withdraw_handoff_7613(_handoff_seq_7613, reason)
        return _reopened

    # 6. Create cross_scene_handoff audit event（同一事务内收口旧场景同阶段事件）
    try:
        from src.domains.runtime.event_store import append_event

        _handoff_seq_7613 = append_event(
            repo_key=state.repo_key,
            event_type="cross_scene_handoff",
            title=f"Cross-pipeline handoff → {state.target_scene_name}/{state.target_node}",
            issue_id=f"#{state.issue_number}",
            agent_type=state.target_node,
            source="a2a",
            actor=state.account,
            summary=f"Handoff to scene={state.target_scene_name} node={state.target_node}",
            payload={
                "repository": state.repository,
                "issue_number": state.issue_number,
                "target_scene_id": state.target_scene_id,
                "target_node": state.target_node,
                "carried_context": _cc,
                "target_assignee": state.target_assignee,
                "engine_config": state.engine_config,
                "context": state.context[:500],
                "source_seq": int(state.source_seq or 0),
                "ref_seq": int(state.source_seq or 0),
            },
            status="completed",
            scene_id=state.target_scene_id,
        )
        if not _handoff_seq_7613:
            _closed_snapshots_6892.clear()
            log.warning(f"A2A #329: cross_scene_handoff event record failed "
                        f"for issue=#{state.issue_number}")
    except Exception as _ce:
        _closed_snapshots_6892.clear()
        _handoff_seq_7613 = 0
        log.warning(f"A2A #329: cross_scene_handoff event record failed: {_ce}")


def _handoff_compose_context(state):
    from src.kernel.config import log
    _handoff_context = state.context
    if not _handoff_context and state.cc:
        from src.kernel.handoff_instruction import (
            resolve_issue_handoff_instruction, spec_reference)
        _instr_5443 = resolve_issue_handoff_instruction(
            state.target_nodes, (state.target_cfg or {}).get("advanced_options"))
        _base_5443 = (f"跨流水线接续：来源 Issue #{state.cc.get('source_issue_number', state.issue_number)}，"
                      f"目标场景 {state.target_scene_id}，评级 {state.cc.get('rating', 'N/A')}。")
        if _instr_5443["mentions_spec"]:
            _base_5443 += spec_reference(state.cc.get('spec_ref', 'N/A'))
        _handoff_context = _base_5443 + _instr_5443["instruction"]
    _tb_1753 = str(state.cc.get("target_branch", "") or "").strip()
    _tb_source_1753 = str(state.cc.get("target_branch_source", "") or "").strip()
    if _tb_1753 and _tb_source_1753 == state.target_branch_source_scene_work_branch:
        _baseline_note_1753 = (
            f"承接基线（目标分支）：{_tb_1753}"
            "（取自承接流水线运行时 GRAPE_WORK_BRANCH，Spec 头部源会话分支作废）"
        )
        if state.cc.get("target_branch_replaced"):
            _baseline_note_1753 += f"；原值 {state.cc['target_branch_replaced']} 已刷新"
    elif _tb_1753:
        _baseline_note_1753 = (
            f"承接基线（目标分支）：{_tb_1753}（UNCONFIRMED：未取到承接场景 work_branch，"
            "可能为源会话/上一跳残留分支，勿作为权威基线；以承接场景配置或运行时 GRAPE_WORK_BRANCH 为准）"
        )
        if state.cc.get("target_branch_replaced"):
            _baseline_note_1753 += f"；历史原值 {state.cc['target_branch_replaced']}（UNCONFIRMED，勿作为权威）"
    else:
        _baseline_note_1753 = ""
    if _baseline_note_1753:
        _handoff_context = f"{_baseline_note_1753}\n{_handoff_context}" if _handoff_context else _baseline_note_1753
    state.baseline_note_1753 = _baseline_note_1753

    _handoff_skill = ""
    _handoff_skill_id = 0
    _handoff_skill_path = ""
    _handoff_skill_origin = ""
    try:
        from src.domains.runtime.engine.a2a_skill_selection import apply_target_skill
        (_handoff_skill, _handoff_skill_id, _handoff_skill_path,
         _handoff_skill_origin) = apply_target_skill(
            {}, _handoff_context, state.repo_key, _handoff_skill, _handoff_skill_id,
            _handoff_skill_path, _handoff_skill_origin)
    except Exception as _hs_e:
        if type(_hs_e).__name__ == "SkillDispatchBindingError":
            raise
        log.warning(f"A2A #6233: cross-pipeline target skill selection failed: {_hs_e}")

    if not _handoff_skill:
        for _n in state.target_nodes:
            if (_n.get("id") or _n.get("tag")) == state.target_node:
                _handoff_skill = _n.get("skill") or ""
                if _handoff_skill:
                    _handoff_skill_origin = "bound"
                break
    state.handoff_context = _handoff_context
    state.handoff_skill = _handoff_skill
    state.handoff_skill_id = _handoff_skill_id
    state.handoff_skill_path = _handoff_skill_path
    state.handoff_skill_origin = _handoff_skill_origin


def _handoff_append_event(state):
    from src.kernel.config import log
    from src.domains.runtime.event_store import append_event
    _a2a_title = f"A2A: {state.target_node}"
    try:
        from src.domains.runtime.issues_center import _get_issue_title
        _a2a_title = _get_issue_title(state.repo_key, native_issue_number(state.issue_number)) or _a2a_title
    except Exception:  
        pass
    from src.domains.runtime.event_store import (
        close_inflight_events_for_handoff_on_cursor as _close_on_cursor_6892,
    )

    def _close_source_on_insert_6892(_cc_cursor, _target_seq):
        try:
            state.closed_snapshots_6892.extend(
                _close_on_cursor_6892(
                    _cc_cursor, state.repo_key, f"#{state.issue_number}",
                    target_scene_id=state.target_scene_id,
                    source_scene_id=state.source_scene_6892 or "",
                    target_node=state.target_node,
                    reason=(f"cross-pipeline handoff to "
                            f"{state.target_scene_id}/{state.target_node}"),
                    exclude_seqs=(_target_seq,),
                    superseded_by_seq=_target_seq))
        except Exception as _close_err_6892:
            log.warning(f"A2A #6892: close source in-flight nodes failed "
                        f"issue=#{state.issue_number}, rolling back handoff: "
                        f"{_close_err_6892}")
            raise

    # Issue #7727: idempotency_key handling — force re-dispatch derives a new round key
    _append_idem_key = str(state.idempotency_key or "").strip()
    if _append_idem_key and state.force:
        try:
            from src.domains.runtime.event_store import find_event_by_idempotency_key
            _existing_idem = find_event_by_idempotency_key(state.repo_key, _append_idem_key)
        except Exception:
            _existing_idem = None
        if _existing_idem:
            _append_idem_key = _force_round_idempotency_key(
                state.repo_key, _append_idem_key, int(_existing_idem.get("seq") or 0))

    seq = append_event(
        repo_key=state.repo_key,
        event_type="a2a_event",
        title=_a2a_title,
        issue_id=f"#{state.issue_number}",
        source="a2a",
        agent_type=state.target_node,
        actor=state.account,
        summary=f"A2A: → {state.target_node} (cross-pipeline, scene={state.target_scene_name})",
        payload={
            "repository": state.repository,
            "account": state.account,
            "issue_number": state.issue_number,
            "pr_number": "",
            "context": state.handoff_context[:500],
            "handoff_baseline_note": state.baseline_note_1753,
            "target_scene_id": state.target_scene_id,
            "carried_context": state.cc,
            "engine_config": state.engine_config,
            "source_seq": int(state.source_seq or 0),
            "ref_seq": int(state.source_seq or 0),
            **({"idempotency_key": _append_idem_key} if _append_idem_key else {}),
            **({"skill_name": state.handoff_skill} if state.handoff_skill else {}),
            **({"skill_id": int(state.handoff_skill_id)} if state.handoff_skill_id else {}),
            **({"skill_origin": state.handoff_skill_origin} if state.handoff_skill_origin else {}),
            **({"workspace_strict": state.workspace_strict} if state.workspace_strict else {}),
            **({"issue_sync_key": state.issue_sync_anchor.get("key", ""),
                "pr_number": str(state.issue_sync_anchor.get("pr_number") or "")}
               if state.issue_sync_anchor else {}),
        },
        status="running",
        scene_id=state.target_scene_id,
        idempotency_key=_append_idem_key,
        on_insert=_close_source_on_insert_6892,
        skill=state.handoff_skill,
    )
    log.info(f"A2A #329: cross-pipeline a2a_event created seq={seq}")
    if seq < 0:
        # Issue #7727: concurrent window hit idempotency unique index → return existing event diagnostics
        _dup_seq = -int(seq)
        try:
            from src.domains.runtime.event_store import find_event_by_seq
            _dup_evt = find_event_by_seq(state.repo_key, _dup_seq) or {}
        except Exception:
            _dup_evt = {}
        _handoff_release_claim(state)
        log.info(f"A2A #7727: duplicate handoff on idempotency race — "
                 f"issue=#{state.issue_number} target={state.target_node} existing_seq={_dup_seq}")
        return {"ok": False, "error": "duplicate_handoff",
                "existing_seq": _dup_seq,
                "existing_status": str(_dup_evt.get("status") or ""),
                "existing_agent": str(_dup_evt.get("agent_type") or state.target_node or ""),
                "idempotency_key": str(
                    _dup_evt.get("idempotency_key") or _append_idem_key or "").strip(),
                "checked_dimensions": ["issue", "target_agent", "idempotency_key"],
                "original_event": _duplicate_a2a_original_refs(state.repo_key, _dup_seq)}
    if not seq:
        log.error(f"A2A #2327: cross-pipeline event store failed for issue=#{state.issue_number}")
        _handoff_release_claim(state)
        return {"ok": False, "error": "event_store_failed"}
    state.seq = seq
    if state.issue_sync_anchor:
        from src.api.a2a_handoff_anchor import (
            bind_issue_sync_anchor as _bind_anchor)
        _bind_anchor(state.repo_key, state.issue_sync_anchor, int(seq))
        log.info(f"A2A #7007: issue-sync anchor bound key="
                 f"{state.issue_sync_anchor.get('key')} seq={seq}")




def _handoff_event_and_dispatch(state):
    from src.kernel.config import log
    try:
        _res = _handoff_append_event(state)
        if _res is not None:
            return _res
        return _handoff_dispatch_and_respond(state)
    except Exception as _de:
        log.warning(f"A2A #329: dispatch failed: {_de}")
        if state.seq:
            try:
                from src.domains.runtime.pipeline.event_pipeline import _fail_event
                _fail_event(
                    state.seq, "跨流水线 A2A 派发异常，目标事件未接续",
                    diag={"code": "dispatch_failed",
                          "phase": "cross_pipeline_handoff",
                          "target_node": state.target_node,
                          "ref_seq": int(state.source_seq or 0)})
            except Exception as _fe_6892:
                log.warning(f"A2A #6892: fail target event seq={state.seq} failed: {_fe_6892}")
        if state.closed_snapshots_6892:
            from src.domains.runtime.event_store import reopen_handed_off_events as _reopen_6892
            _reopened_6892 = _reopen_6892(state.closed_snapshots_6892)
            if _reopened_6892:
                log.info(f"A2A #6892: dispatch raised → reopened source nodes "
                         f"issue=#{state.issue_number} seqs={_reopened_6892}")
        _handoff_release_claim(state)
        if type(_de).__name__ == "SkillDispatchBindingError":
            raise
        return {"ok": False, "error": "dispatch_failed"}


def _handoff_dispatch_and_respond(state):
    from src.kernel.config import log
    from src.domains.runtime.event_store import reopen_handed_off_events as _reopen_6892
    seq = state.seq
    issue_number = state.issue_number
    _handoff_evt = {
        "type": "a2a_event",
        "repository": state.repository,
        "source": "a2a",
        "actor": state.account,
        "account": state.account,
        "issue_id": str(issue_number) if issue_number else "",
        "_a2a_context": state.handoff_context,
        "payload": {
            "repository": state.repository,
            "account": state.account,
            "issue_number": issue_number,
            "pr_number": None,
            "context": state.handoff_context,
            "handoff_baseline_note": state.baseline_note_1753,
            "carried_context": state.cc,
            "engine_config": state.engine_config,
            "target_scene_id": state.target_scene_id,
            "source_seq": int(state.source_seq or 0),
            "ref_seq": int(state.source_seq or 0),
            **({"skill_name": state.handoff_skill} if state.handoff_skill else {}),
            **({"skill_id": int(state.handoff_skill_id)} if state.handoff_skill_id else {}),
            **({"skill_origin": state.handoff_skill_origin} if state.handoff_skill_origin else {}),
            **({"workspace_strict": state.workspace_strict} if state.workspace_strict else {}),
        },
    }
    if state.handoff_skill_origin:
        _handoff_evt["_skill_origin"] = state.handoff_skill_origin
        _he = _handoff_evt.get("_env_extra")
        if not isinstance(_he, dict):
            _he = {}
        _he["GRAPE_SKILL_ORIGIN"] = state.handoff_skill_origin
        _handoff_evt["_env_extra"] = _he
    if state.workspace_strict:
        _he = _handoff_evt.get("_env_extra")
        if not isinstance(_he, dict):
            _he = {}
        _he["GRAPE_WORKSPACE_STRICT"] = state.workspace_strict
        _handoff_evt["_env_extra"] = _he
    _dispatch_res = _dispatch_handoff_a2a(
        state.repo_key, seq, state.target_node, _handoff_evt,
        issue_number=issue_number, repository=state.repository,
        ref_seq=int(state.source_seq or 0), skill_name=state.handoff_skill,
        skill_id=state.handoff_skill_id, skill_path=state.handoff_skill_path,
        guard_state=state.guard_state, queue_requested=bool(state.queue_requested),
        queue_explicit=bool(state.queue_explicit),
    )
    if str(_dispatch_res.get("status") or "") in ("ok", "queued", "accepted_unconfirmed"):
        if state.closed_snapshots_6892:
            log.info(f"A2A #6892: closed source in-flight nodes "
                     f"issue=#{issue_number} "
                     f"seqs={[s['seq'] for s in state.closed_snapshots_6892]} "
                     f"→ scene={state.target_scene_id} node={state.target_node}")
    elif state.closed_snapshots_6892:
        _reopened_6892 = _reopen_6892(state.closed_snapshots_6892)
        if _reopened_6892:
            log.info(f"A2A #6892: dispatch {_dispatch_res.get('status')} "
                     f"→ reopened source nodes issue=#{issue_number} "
                     f"seqs={_reopened_6892}")
    if _dispatch_res.get("status") == "queued":
        _qd = _dispatch_res.get("dispatch") or {}
        log.info(f"A2A #5418: cross-pipeline handoff queued seq={seq} "
                 f"target={state.target_node} scene={state.target_scene_id}")
        _queued_resp = {
            "status": "ok", "seq": seq, "agent": state.target_node,
            "scene": state.target_scene_id, "cross_pipeline": True,
            "skipped": "queued", "queued": True,
            "accepted": True, "acceptance_status": "accepted",
            "event_seq": seq,
            "queue_seq": int(_qd.get("queue_seq") or seq or 0),
            "queued_count": int(_qd.get("queued_count") or 1),
            "reason": _qd.get("reason") or "engine_unreachable",
            "message": _qd.get("message") or "",
        }
        _a2a_close_skip_enum(_queued_resp, path="cross_pipeline_queued")
        return {"ok": True, "response": {
            **_queued_resp,
            "handoff_result": HANDOFF_RESULT_OK,
            "source_seq": int(state.source_seq or 0),
        }}
    if _dispatch_res.get("status") == "accepted_unconfirmed":
        _disp = _dispatch_res.get("dispatch") or {}
        log.warning(f"A2A #8488: cross-pipeline handoff accepted but dispatch "
                    f"unconfirmed seq={seq} target={state.target_node}")
        return {"ok": True, "response": {
            "status": "accepted_unconfirmed", "seq": seq,
            "event_seq": seq, "agent": state.target_node,
            "scene": state.target_scene_id, "cross_pipeline": True,
            "dispatched": False, "accepted": True,
            "acceptance_status": "accepted_unconfirmed",
            "handoff_result": HANDOFF_RESULT_OK,
            "source_seq": int(state.source_seq or 0),
            "reason": _disp.get("reason") or "dispatch timed out",
            "hint": _disp.get("hint") or _a2a_dispatch_timeout_hint(seq),
            "event": _a2a_event_payload(
                seq, "running", state.target_node,
                f"#{issue_number}" if issue_number else ""),
        }}
    if _dispatch_res.get("status") == "rejected":
        _rej = _dispatch_res.get("dispatch") or {}
        log.info(f"A2A #329: cross-pipeline handoff rejected by terminal guard "
                 f"seq={seq} reason={_rej.get('skipped') or 'skipped'}")
        _rejected_resp = {
            "status": "ok", "seq": seq, "agent": state.target_node,
            "scene": state.target_scene_id, "cross_pipeline": True,
            "dispatched": False, "accepted": False,
            "acceptance_status": "rejected",
            "skipped": _rej.get("skipped") or "needs_human_terminal",
            "reason": _rej.get("reason") or "",
        }
        if _a2a_close_skip_enum(_rejected_resp, path="cross_pipeline_rejected"):
            return {"ok": True, "response": JSONResponse(status_code=500, content={
                **_rejected_resp,
                "handoff_result": HANDOFF_RESULT_FAILED,
                "source_seq": int(state.source_seq or 0),
            })}
        return {"ok": True, "response": {
            **_rejected_resp,
            "handoff_result": HANDOFF_RESULT_REJECTED,
            "source_seq": int(state.source_seq or 0),
        }}
    if _dispatch_res.get("status") != "ok":
        _handoff_release_claim(state)
        return {"ok": True, "response": {
            "status": "failed", "seq": seq, "agent": state.target_node,
            "scene": state.target_scene_id, "cross_pipeline": True,
            "dispatched": False, "accepted": False,
            "acceptance_status": "failed",
            "handoff_result": HANDOFF_RESULT_FAILED,
            "source_seq": int(state.source_seq or 0),
            "error": _dispatch_res.get("error") or "dispatch_failed",
            "dispatch_attempts": _dispatch_res.get("attempts", 1),
        }}
    return {"ok": True, "response": {
        "status": "ok", "seq": seq, "agent": state.target_node, "scene": state.target_scene_id,
        "cross_pipeline": True, "dispatched": True,
        "accepted": True, "acceptance_status": "accepted", "event_seq": seq,
        "handoff_result": HANDOFF_RESULT_OK,
        "source_seq": int(state.source_seq or 0),
        "event": _a2a_event_payload(
            seq, "running", state.target_node,
            f"#{issue_number}" if issue_number else ""),
    }}


CROSS_PIPELINE_HANDOFF_STAGE_FUNCS = (
    _handoff_validate_scene,
    _handoff_claim_anchor,
    _handoff_normalize_target_branch,
    _handoff_backfill_issue_number,
    _handoff_source_scene,
    _handoff_duplicate_guard,
    _handoff_update_issue_state,
    _handoff_persist_context_and_audit,
    _handoff_compose_context,
    _handoff_event_and_dispatch,
)

CROSS_PIPELINE_HANDOFF_STAGE_HELPERS = (
    _handoff_release_claim,
    _handoff_dispatch_and_respond,
    _handoff_append_event,
)


def _cross_pipeline_handoff(
    repo_key: str, issue_number: str, target_scene_id: str, target_node: str,
    carried_context: dict, target_assignee: str, engine_config, context: str,
    repository: str, account: str, source_seq: int = 0,
    guard_state: dict | None = None, degraded: dict | None = None,
    workspace_strict: str = "", queue_requested: bool = False,
    queue_explicit: bool = False,
    issue_sync_anchor: dict | None = None,
    force: bool = False,
    idempotency_key: str = "",
) -> dict:
    state = CrossPipelineHandoffState(
        repo_key=repo_key, issue_number=issue_number,
        target_scene_id=target_scene_id, target_node=target_node,
        carried_context=carried_context, target_assignee=target_assignee,
        engine_config=engine_config, context=context,
        repository=repository, account=account, source_seq=source_seq,
        guard_state=guard_state, degraded=degraded,
        workspace_strict=workspace_strict, queue_requested=queue_requested,
        queue_explicit=queue_explicit, issue_sync_anchor=issue_sync_anchor,
        force=force, closed_snapshots_6892=[],
        idempotency_key=idempotency_key,
    )
    for _stage in CROSS_PIPELINE_HANDOFF_STAGE_FUNCS:
        _res = _stage(state)
        if _res is not None:
            return _res

_A2A_DISPATCH_STATE_ENUM = frozenset(
    ("absent", "pending", "running", "completed", "failed", "unknown"))


def _a2a_dispatch_state(found: bool, latest_status: str) -> str:
    if not found:
        return "absent"
    _s = str(latest_status or "").strip().lower()
    if _s in ("queued", "pending"):
        return "pending"
    if _s in ("running", "dispatched"):
        return "running"
    if _s in ("completed", "done"):
        return "completed"
    if _s in ("failed", "cancelled", "canceled", "timeout", "superseded"):
        return "failed"
    return _s if _s in _A2A_DISPATCH_STATE_ENUM else "unknown"


@router.get("/api/a2a/status", operation_id="a2a_status", tags=["a2a"],
            summary="Verify whether an A2A handoff event exists (Issue #544 L3)",
            description="Idempotency verification endpoint: query by event (seq), idempotency_key "
                        "(exact), or issue dimension (repository+issue_number[/agent]). `agent` may be "
                        "omitted: with an issue it lists every A2A event of that Issue. Use after a "
                        "timed-out POST /api/a2a to check whether the handoff event was already "
                        "created before retrying. Accepts JWT/session token/API key (public) "
                        "plus internal bot-token.")
def a2a_status_endpoint(request: Request,
                              repository: str = "",
                              issue_number: str = "",
                              agent: str = "",
                              idempotency_key: str = "",
                              event: str = "",
                              issue: str = "",
                              include_superseded: bool = False,
                              latest_only: bool = False,
                              user: dict | None = Depends(get_user_or_none)):
    _issue_query = str(issue or issue_number or "").strip()
    _event_seq = 0
    if str(event or "").strip():
        try:
            _event_seq = int(str(event).strip().lstrip("#"))
        except (TypeError, ValueError):
            raise _a2a_http_error(
                400, reason_code="invalid_event", retryable=True,
                message="event must be a positive integer event seq (e.g. '2048')")
        if _event_seq <= 0:
            raise _a2a_http_error(
                400, reason_code="invalid_event", retryable=True,
                message="event must be a positive integer event seq (e.g. '2048')")
    repository = _normalize_a2a_repository_or_400(repository)
    if not (_event_seq or idempotency_key or _issue_query):
        raise _a2a_http_error(
            400, reason_code="missing_query", retryable=True,
            message="provide at least one query dimension: event, idempotency_key, "
                    "or issue_number/issue")
    if _issue_query and not _is_valid_issue_number(_issue_query):
        raise _a2a_http_error(
            400, reason_code="invalid_issue", retryable=True,
            message="issue_number must be a plain number (e.g. '1') or a platform issue "
                    "ident (alnum, no '#', no spaces, <= 32 chars)")

    _a2a_resolution = _resolve_a2a_repo_scope(repository)
    repo_key = _a2a_resolution.repo_key if _a2a_resolution.resolved else ""
    if not repo_key:
        _res_err = _a2a_resolution.error()
        _res_code = _res_err.code if _res_err else A2A_TARGET_NOT_MANAGED
        raise _a2a_http_error(
            400, reason_code=_res_code, error_code=_res_code, retryable=False,
            message=((_res_err.message() if _res_err else "")
                     or "目标仓库不在本平台已注册仓库内，无法查询其 A2A 交接记录；"
                        "请先在平台上托管该仓库或校正 owner/repo 拼写"),
            detail={
                "repo_key": _a2a_resolution.probe_key,
                "attempted_keys": list(_a2a_resolution.attempted_keys),
                "resolution_source": _a2a_resolution.resolution_source,
                "found": False,
            })

    if user and is_jwt_or_api_key(user):
        from src.domains.mgmt.public import get_managed_repos
        managed = {r.get("repo_key") for r in get_managed_repos(user.get("id") or 0)}
        if repo_key not in managed:
            raise _a2a_http_error(
                403, reason_code="repo_forbidden", retryable=False,
                message="无权查询该仓库的 A2A 交接")
    else:
        _authorize_a2a(request, repo_key)

    import hashlib as _hashlib
    from src.kernel.session_manager import db_lock
    _cols = ("seq, issue_id, agent_type, status, title, summary, "
             "created_at, payload, idempotency_key")
    _issue_key = f"#{_issue_query}"
    from src.domains.runtime.event_store import A2A_ACTIVE_EVENT_STATUSES
    events: list = []
    try:
        with db_lock:
            c = _runtime_db().cursor()
            if _event_seq:
                c.execute(
                    f"SELECT {_cols} FROM events WHERE repo_key=? AND seq=?"
                    " AND event_type='a2a_event' ORDER BY seq DESC LIMIT 20",
                    (repo_key, _event_seq))
                _rows = c.fetchall()
            elif idempotency_key:
                c.execute(
                    f"SELECT {_cols} FROM events WHERE repo_key=? AND idempotency_key=?"
                    " ORDER BY seq DESC LIMIT 20",
                    (repo_key, idempotency_key))
                _rows = c.fetchall()
            elif agent:
                c.execute(
                    f"SELECT {_cols} FROM events WHERE repo_key=? AND issue_id=?"
                    " AND agent_type=? AND event_type='a2a_event'"
                    " ORDER BY seq DESC LIMIT 20",
                    (repo_key, _issue_key, agent))
                _rows = c.fetchall()
                if not _rows:
                    _fp = _hashlib.sha256(
                        f"{repo_key}|{_issue_query}|{agent}".encode()).hexdigest()[:16]
                    c.execute(
                        f"SELECT {_cols} FROM events WHERE repo_key=? AND issue_id=?"
                        " AND event_type='a2a_event' AND payload LIKE ?"
                        " ORDER BY seq DESC LIMIT 20",
                        (repo_key, _issue_key, f'%"fingerprint": "{_fp}"%'))
                    _rows = c.fetchall()
            else:
                c.execute(
                    f"SELECT {_cols} FROM events WHERE repo_key=? AND issue_id=?"
                    " AND event_type='a2a_event' ORDER BY seq DESC",
                    (repo_key, _issue_key))
                _rows = c.fetchall()
            # Issue #7640：a2a 事件与 dispatch 在途记录共用同一序列化，字段不再两路各写。
            import json as _json
            from src.domains.runtime.a2a_event_entry import build_event_entry
            for row in _rows:
                _status_value = row[3] or ""
                _entry = build_event_entry(
                    payload_raw=row[7], seq=row[0], issue_id=row[1], agent=row[2],
                    status=row[3], created_at=row[6], event_type="a2a_event",
                    idempotency_key=row[8] or "", title=row[4] or "",
                    summary=row[5] or "", dispatch_inflight=False)
                _entry["effective"] = (_entry["superseded_by_seq"] == 0
                                       and _status_value not in _A2A_EFFECTIVE_TERMINAL)
                _entry["terminal"] = _status_value in _A2A_EFFECTIVE_TERMINAL
                _entry["active"] = _status_value in A2A_ACTIVE_EVENT_STATUSES
                events.append(_entry)
    except Exception as e:
        log.warning(f"A2A status lookup failed: {e}")
        raise _a2a_http_error(
            500, reason_code="status_lookup_failed", retryable=True,
            message="a2a status lookup failed")

    _all_events = list(events)
    _default_view = bool(latest_only) and not include_superseded and not _event_seq and not idempotency_key
    if _default_view:
        _kept = {}
        for _e in _all_events:
            if _e.get("superseded_by_seq") or _e.get("status") == "superseded":
                continue
            _gkey = (_e.get("issue_id") or "", _e.get("agent") or "")
            if _gkey in _kept:
                continue
            _kept[_gkey] = _e
        events = list(_kept.values())

    # Issue #7640：并入 dispatch 层在途记录——handoff 409 的 existing_seq 指向
    # 阶段守卫/在途事件（可能是 issue_updated 等非 a2a 事件），只查 a2a 事件会让
    # 两处视图漂移。按 seq 去重合并后，409 的 seq 能在同一结果里按同一 seq 命中。
    from src.domains.runtime.a2a_aggregate import (
        dispatch_inflight_record_by_seq, dispatch_inflight_records)
    if _event_seq:
        if all(int(e.get("seq") or 0) != _event_seq for e in events):
            _inflight_seq = dispatch_inflight_record_by_seq(repo_key, _event_seq)
            if _inflight_seq:
                events.append(_inflight_seq)
    elif not idempotency_key and _issue_query:
        _inflight = dispatch_inflight_records(repo_key, _issue_key, agent)
        _seen_seqs = {int(e.get("seq") or 0) for e in events}
        for _rec in _inflight:
            _rec_seq = int(_rec.get("seq") or 0)
            if _rec_seq and _rec_seq not in _seen_seqs:
                events.append(_rec)
                _seen_seqs.add(_rec_seq)
    events.sort(key=lambda e: int(e.get("seq") or 0), reverse=True)

    # Issue #2741：对最新一次尝试给出可否重派结论与建议键，减少 Agent 试错轮次。
    # 若最新行已 superseded，沿 superseded_by_seq 回溯到真正的最新尝试。
    _latest = events[0] if events else None
    if _latest:
        from src.domains.runtime.event_store import find_event_by_seq
        _row = find_event_by_seq(repo_key, int(_latest.get("seq") or 0)) or {}
        _resolved = _a2a_resolve_replay_successor(repo_key, _row) if _row else {}
        if _resolved:
            _latest = {"seq": _resolved.get("seq"),
                       "status": _resolved.get("status") or "",
                       "idempotency_key": _resolved.get("idempotency_key") or ""}
    _latest_status = str((_latest or {}).get("status") or "")
    _replayable = _latest_status in _A2A_REPLAYABLE_STATUSES
    _suggested_key = ""
    _replay_reason = ""
    if _latest:
        if _replayable:
            from src.domains.runtime.event_store import next_replay_idempotency_key
            _base_key = str(idempotency_key or _latest.get("idempotency_key") or "")
            if _base_key:
                _suggested_key = next_replay_idempotency_key(
                    repo_key, _base_key, int(_latest.get("seq") or 0))
            _replay_reason = (f"最新事件 seq={_latest.get('seq')} status={_latest_status} 为终态，"
                              f"幂等键未占用：可直接用同键重派（默认派生新键），或带 "
                              f"force=true / queue=true 重派")
        elif _latest_status in ("running", "dispatched", "queued"):
            _replay_reason = (f"最新事件 seq={_latest.get('seq')} status={_latest_status} 仍在途，"
                              f"请等待其终态后再重派")
        else:
            _replay_reason = (f"最新事件 seq={_latest.get('seq')} status={_latest_status} 已完成，"
                              f"如需重派请带 force=true 或改用新轮次键")
    _queued = [e for e in _all_events if e.get("queued")]
    _dispatch_state = _a2a_dispatch_state(bool(events), _latest_status)
    _already_dispatched = _dispatch_state in ("pending", "running", "completed")
    return {"found": bool(events), "repository": repository,
            "issue_number": _issue_query, "issue": _issue_query,
            "agent": agent or "",
            "event": int(_event_seq or 0),
            "idempotency_key": idempotency_key or "", "events": events,
            "replayable": _replayable,
            "replayable_by_default": _replayable,
            "suggested_idempotency_key": _suggested_key,
            "reason": _replay_reason,
            "dispatch_state": _dispatch_state,
            "already_dispatched": _already_dispatched,
            "retry_recommended": _dispatch_state in ("absent", "failed"),
            "include_superseded": bool(include_superseded),
            "latest_only": bool(latest_only),
            "effective_count": sum(1 for e in _all_events if e.get("effective")),
            "queued": _queued, "queued_count": len(_queued)}


class A2ASupersedeBody(BaseModel):
    repository: str = ""
    issue_number: str = ""
    agent: str = ""
    seq: int = 0
    superseded_by_seq: int = 0
    reason: str = ""
    dry_run: bool = False


def _a2a_mutate_event(request: Request, user: dict | None, body: "A2ASupersedeBody",
                      action: str):
    from src.domains.runtime.event_store import (
        find_event_by_seq, mark_event_superseded, update_event_status)
    _repository = str(body.repository or "").strip()
    _seq = int(body.seq or 0)
    _agent = str(body.agent or "").strip()
    _issue = str(body.issue_number or "").strip()
    _reason = str(body.reason or "").strip()
    if not _repository or "/" not in _repository:
        raise _a2a_http_error(400, reason_code="invalid_repository", retryable=True,
                              message="repository is required in 'owner/repo' format")
    if _seq <= 0:
        raise _a2a_http_error(400, reason_code="invalid_event", retryable=True,
                              message="seq must be a positive event seq")
    if not _agent or not _issue:
        raise _a2a_http_error(
            400, reason_code="missing_required_fields", retryable=True,
            message="agent and issue_number are required to scope the event",
            detail={"missing_fields": [k for k, v in
                                       (("agent", _agent), ("issue_number", _issue)) if not v]})
    _resolution = _resolve_a2a_repo_scope(_repository)
    repo_key = _resolution.repo_key if _resolution.resolved else ""
    if not repo_key:
        _err = _resolution.error()
        _code = _err.code if _err else A2A_TARGET_NOT_MANAGED
        raise _a2a_http_error(400, reason_code=_code, error_code=_code,
                              retryable=False,
                              message=(_err.message() if _err else "")
                              or "目标仓库不在本平台已注册仓库内")
    if user and is_jwt_or_api_key(user):
        from src.domains.mgmt.public import get_managed_repos
        managed = {r.get("repo_key") for r in get_managed_repos(user.get("id") or 0)}
        if repo_key not in managed:
            raise _a2a_http_error(403, reason_code="repo_forbidden", retryable=False,
                                  message="无权操作该仓库的 A2A 事件")
    else:
        _authorize_a2a(request, repo_key)

    _event = find_event_by_seq(repo_key, _seq) or {}
    if not _event:
        raise _a2a_http_error(404, reason_code="event_not_found", retryable=False,
                              message=f"event seq={_seq} not found in repository")
    if (_event.get("event_type") or "") != "a2a_event":
        raise _a2a_http_error(
            409, reason_code="not_a2a_event", retryable=False,
            message=f"event seq={_seq} is {_event.get('event_type') or 'unknown'}, not an a2a_event")
    _event_issue = str(_event.get("issue_id") or "").lstrip("#")
    if _event_issue != _issue.lstrip("#"):
        raise _a2a_http_error(
            409, reason_code="event_issue_mismatch", retryable=False,
            message=(f"event seq={_seq} belongs to issue #{_event_issue}, "
                     f"not #{_issue} — refusing cross-issue mutation"))
    if (_event.get("agent_type") or "") != _agent:
        raise _a2a_http_error(
            409, reason_code="event_agent_mismatch", retryable=False,
            message=(f"event seq={_seq} targets agent '{_event.get('agent_type') or ''}', "
                     f"not '{_agent}' — refusing cross-agent mutation"))

    _status = str(_event.get("status") or "")
    _target_status = "superseded" if action == "supersede" else "cancelled"
    if _status == _target_status:
        return {"ok": True, "already": True, "seq": _seq, "agent": _agent,
                "action": action, "status": _status, "dry_run": bool(body.dry_run)}
    if _status in _A2A_EFFECTIVE_TERMINAL:
        raise _a2a_http_error(
            409, reason_code="event_terminal", error_code="A2A_EVENT_TERMINAL",
            retryable=False,
            message=(f"event seq={_seq} is already terminal ({_status}); "
                     f"{action} only applies to non-terminal events"))

    if body.dry_run:
        return {"ok": True, "seq": _seq, "agent": _agent, "action": action,
                "status": _status, "target_status": _target_status,
                "dry_run": True}

    _cleared = []
    if action == "supersede":
        if not mark_event_superseded(
                _seq, int(body.superseded_by_seq or 0), reason=_reason or action,
                allow_active=True):
            raise _a2a_http_error(
                409, reason_code="event_terminal", error_code="A2A_EVENT_TERMINAL",
                retryable=False,
                message=(f"event seq={_seq} could not be superseded "
                         f"(already terminal or missing); status unchanged"))
    else:
        try:
            from src.kernel.session_manager import db_lock as _db_lock
            from src.kernel.time_utils import utc_now_iso as _now_iso
            with _db_lock:
                _c = _runtime_db().cursor()
                _c.execute(
                    "SELECT seq FROM events WHERE repo_key=? AND issue_id=? "
                    "AND agent_type=? AND event_type='a2a_event' AND status='queued'",
                    (repo_key, f"#{_issue.lstrip('#')}", _agent))
                _queued_seqs = [int(r[0]) for r in (_c.fetchall() or [])]
                if _queued_seqs:
                    _marks = ",".join(["?"] * len(_queued_seqs))
                    _c.execute(
                        "UPDATE events SET status='cancelled', completed_at=?, result=? "
                        f"WHERE seq IN ({_marks}) AND status='queued'",
                        (_now_iso(), f"cancelled by a2a cancel of seq={_seq}",
                         *_queued_seqs))
                    _runtime_db().commit()
                    _cleared = [s for s in _queued_seqs if s != _seq]
        except Exception as _cq_e:  
            log.warning(f"A2A #7178: cancel clear queued failed seq={_seq}: {_cq_e}")
        update_event_status(_seq, "cancelled", result=_reason or "a2a cancel")
    log.info(f"A2A #7178: {action} seq={_seq} issue=#{_issue} agent={_agent} "
             f"reason={_reason[:80]} cleared={_cleared}")
    return {"ok": True, "seq": _seq, "agent": _agent, "action": action,
            "previous_status": _status, "status": _target_status,
            "superseded_by_seq": int(body.superseded_by_seq or 0)
            if action == "supersede" else 0,
            "cleared_queue_seqs": _cleared, "already": False,
            "dry_run": bool(body.dry_run)}


@router.post("/api/a2a/supersede", operation_id="a2a_supersede", tags=["a2a"],
             summary="Supersede an in-flight A2A event (Issue #7178)",
             description="Mark an A2A event superseded by a replacement (writes "
                         "superseded_by_seq). Only a2a_event rows of the given issue+agent are "
                         "accepted; a terminal event returns 409, repeating the same call is "
                         "idempotent. dry_run returns the plan without writing.")
@audited
def a2a_supersede_endpoint(body: A2ASupersedeBody, request: Request,
                           user: dict | None = Depends(get_user_or_none)):
    return _a2a_mutate_event(request, user, body, "supersede")


@router.post("/api/a2a/cancel", operation_id="a2a_cancel", tags=["a2a"],
             summary="Cancel an A2A event and clear its queue (Issue #7178)",
             description="Move a non-terminal A2A event to cancelled and cancel the queued "
                         "a2a_events for the same issue+agent. Terminal events return 409; "
                         "repeating the same call on an already-cancelled event is idempotent. "
                         "dry_run returns the plan without writing.")
@audited
def a2a_cancel_endpoint(body: A2ASupersedeBody, request: Request,
                        user: dict | None = Depends(get_user_or_none)):
    return _a2a_mutate_event(request, user, body, "cancel")


def _a2a_base_sha_latest_event(repo_key: str, issue_query: str = "",
                               pr_query: str = "", event_seq: int = 0) -> dict:
    """Issue #6609：定位需要回写 base 快照的最近 a2a 事件。

    Issue #7649：PR 锚点找不到派发事件时回退同 Issue 历史派发事件。无初始 PR 的
    编码派发事件挂在 ``#<issue>`` 上，直到 PR 建成才有 ``#pr_<n>`` 锚点；只按 PR
    锚点查会让已建 PR 的旧事件永远解析不到快照。
    """
    from src.kernel.issue_ident import issue_id_candidates
    from src.kernel.session_manager import db_lock

    def _latest_issue_row(c) -> tuple | None:
        cands = issue_id_candidates(issue_query)
        if not cands:
            return None
        marks = ",".join(["?"] * len(cands))
        c.execute(
            "SELECT seq, payload FROM events WHERE repo_key=? "
            f"AND issue_id IN ({marks}) AND event_type='a2a_event' "
            "ORDER BY seq DESC LIMIT 1",
            (repo_key, *cands))
        return c.fetchone()

    try:
        with db_lock:
            c = _runtime_db().cursor()
            if event_seq > 0:
                c.execute("SELECT seq, payload FROM events WHERE repo_key=? AND seq=?",
                          (repo_key, int(event_seq)))
                row = c.fetchone()
            elif pr_query:
                # PR 锚点优先：带 pr_query 的请求先查 PR 锚点，未命中再回退同 Issue
                # 历史派发事件，避免 issue_query 分支先截获而让回退不可达。
                # 主流 PR 订阅伪 id 为 `#pr_<n>_<scene>`，PR 锚点为 `#pr_<n>`；统一走
                # `_pr_number_from_pr_sub_issue_id` 同源口径，避免 `#pr_1_%` 误命中
                # `#pr_10_<scene>` 这类前缀相同的兄弟 PR。
                from src.domains.runtime.pipeline.event_pipeline import (
                    _pr_number_from_pr_sub_issue_id,
                )
                c.execute(
                    "SELECT seq, payload, issue_id FROM events WHERE repo_key=? "
                    "AND event_type='a2a_event' "
                    "AND (issue_id=? OR issue_id LIKE ? ESCAPE '|') "
                    "ORDER BY seq DESC",
                    (repo_key, f"#pr_{pr_query}", f"#pr|_{pr_query}|_%"))
                row = next(
                    ((_seq, _payload)
                     for _seq, _payload, _iid in c.fetchall()
                     if _pr_number_from_pr_sub_issue_id(_iid) == str(pr_query)),
                    None)
                # Issue #7649：PR 锚点无事件 → 回退同 Issue 历史派发事件，使已建 PR
                # 的旧编码派发事件也能回填快照。
                if row is None and issue_query:
                    row = _latest_issue_row(c)
            elif issue_query:
                row = _latest_issue_row(c)
            else:
                return {}
    except Exception as e:  
        log.warning(f"A2A base-sha resolve: locate event failed repo={repo_key}: {e}")
        return {}
    if not row:
        return {}
    try:
        payload = json.loads(row[1] or "{}")
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return {"seq": int(row[0] or 0), "payload": payload}


def _a2a_task_anchor(task_id: str) -> dict:
    tid = str(task_id or "").strip()
    if not tid:
        return {}
    from src.kernel.session_manager import db_lock
    try:
        with db_lock:
            c = _runtime_db().cursor()
            c.execute(
                "SELECT repo_key, issue_id, agent_type, event_seq FROM agent_tasks "
                "WHERE id=? LIMIT 1", (tid,))
            row = c.fetchone()
    except Exception as e:  
        log.warning(f"A2A base-sha resolve: task anchor lookup failed task={tid}: {e}")
        return {}
    if not row:
        return {}
    return {"repo_key": str(row[0] or ""), "issue_id": str(row[1] or ""),
            "agent_type": str(row[2] or ""), "event_seq": int(row[3] or 0)}


@router.post("/api/a2a/base-sha/resolve",
             operation_id="a2a_base_sha_resolve", tags=["a2a"],
             summary="Resolve target base sha for a dispatch card (Issue #6609)",
             description="Resolves the target base sha for a build-PR dispatch card "
                         "(pr_number=0): PR base.sha -> same-Issue open PR base.sha -> "
                         "open PR base.ref tip -> target branch tip -> existing snapshot. "
                         "A hit is written back to the latest a2a_event of the issue/pr "
                         "anchor (clearing target_base_sha_unresolved); a miss returns an "
                         "explicit error code with the repo default branch as the candidate "
                         "target_base_ref, and never resolves the sha from that default. "
                         "Accepts JWT/session token/API key (public).")
@audited
def a2a_base_sha_resolve_endpoint(request: Request,
                                  body: A2ABaseShaResolveBody,
                                  user: dict | None = Depends(get_user_or_none)):
    from src.domains.runtime.engine.a2a_sha_authority import (
        normalize_pr_ref, resolve_target_base_sha,
    )
    from src.kernel.sha_snapshot import (
        EMPTY_REPO_FIELD, SNAPSHOT_AT_FIELD, SNAPSHOT_ERROR_FIELD, SNAPSHOT_FIELD,
        SNAPSHOT_PR_FIELD, SNAPSHOT_REF_FIELD, SNAPSHOT_SOURCE_FIELD,
        SNAPSHOT_UNRESOLVED_FIELD,
        target_base_ref_from_payload, target_base_sha_from_payload,
    )

    repository = _normalize_a2a_repository_or_400(
        str(body.repository or "").strip())
    _issue_query = str(body.issue_number or "").strip().lstrip("#")
    if _issue_query and not _is_valid_issue_number(_issue_query):
        raise _a2a_http_error(
            400, reason_code="invalid_issue", retryable=True,
            message="issue_number must be a plain number (e.g. '1') or a platform "
                    "issue ident (alnum, no '#', no spaces, <= 32 chars)")
    _pr_query = normalize_pr_ref(body.pr_number)
    if _pr_query and not _pr_query.isdigit():
        raise _a2a_http_error(
            400, reason_code="invalid_pr", retryable=True,
            message="pr_number must be a positive PR number (e.g. '123')")
    try:
        _event_seq = int(body.event_seq or 0)
    except (TypeError, ValueError):
        raise _a2a_http_error(
            400, reason_code="invalid_event", retryable=True,
            message="event_seq must be a positive integer event seq")
    if _event_seq < 0:
        raise _a2a_http_error(
            400, reason_code="invalid_event", retryable=True,
            message="event_seq must be a positive integer event seq")

    _a2a_resolution = _resolve_a2a_repo_scope(repository)
    repo_key = _a2a_resolution.repo_key if _a2a_resolution.resolved else ""
    if not repo_key:
        _res_err = _a2a_resolution.error()
        _res_code = _res_err.code if _res_err else A2A_TARGET_NOT_MANAGED
        raise _a2a_http_error(
            400, reason_code=_res_code, error_code=_res_code, retryable=False,
            message=((_res_err.message() if _res_err else "")
                     or "目标仓库不在本平台已注册仓库内，无法解析其目标 base sha；"
                        "请先在平台上托管该仓库或校正 owner/repo 拼写"),
            detail={"repo_key": _a2a_resolution.probe_key,
                    "attempted_keys": list(_a2a_resolution.attempted_keys),
                    "resolution_source": _a2a_resolution.resolution_source})
    if user and is_jwt_or_api_key(user):
        from src.domains.mgmt.public import get_managed_repos
        managed = {r.get("repo_key") for r in get_managed_repos(user.get("id") or 0)}
        if repo_key not in managed:
            raise _a2a_http_error(
                403, reason_code="repo_forbidden", retryable=False,
                message="无权解析该仓库的 A2A 目标 base sha")
    else:
        _authorize_a2a(request, repo_key)

    _task_id = str(body.task_id or "").strip()
    _task_anchor = _a2a_task_anchor(_task_id) if _task_id else {}
    if _task_anchor:
        _anchor_repo = str(_task_anchor.get("repo_key") or "")
        if _anchor_repo and _anchor_repo != repo_key:
            raise _a2a_http_error(
                400, reason_code="task_repo_mismatch", retryable=False,
                message="task_id 所属仓库与 repository 不一致")
        if not _issue_query:
            _issue_query = str(_task_anchor.get("issue_id") or "").strip().lstrip("#")
        if _event_seq <= 0:
            _event_seq = int(_task_anchor.get("event_seq") or 0)

    _target = _a2a_base_sha_latest_event(repo_key, _issue_query, _pr_query, _event_seq)
    _target_payload = (_target or {}).get("payload") or {}
    _existing_sha = target_base_sha_from_payload(_target_payload)
    _existing_ref = target_base_ref_from_payload(_target_payload)

    _pr_base_sha = ""
    _pr_base_ref = ""
    _pr_error = ""
    if _pr_query:
        try:
            from src.domains.runtime.engine.repogit import resolve_pr_head_from_api
            _pr_info = resolve_pr_head_from_api(
                repo_key, _pr_query, with_base=True) or {}
            _pr_base_sha = str(_pr_info.get("base_sha") or "").strip()
            _pr_base_ref = str(_pr_info.get("base_ref") or "").strip()
            _pr_error = str(_pr_info.get("reason") or "").strip()
        except Exception as e:  
            _pr_error = f"pr_query_failed: {e}"

    _target_branch = str(body.target_branch or "").strip()
    if not _target_branch:
        _target_branch = _pr_base_ref
    if not _target_branch and _issue_query:
        try:
            from src.api.session_store import get_scene_work_branch
            _target_branch = str(get_scene_work_branch(
                repo_key, issue_id=f"#{_issue_query}") or "").strip()
        except Exception as e:  
            log.debug(f"A2A base-sha resolve: scene work branch lookup failed "
                      f"repo={repo_key}: {e}")

    try:
        from src.domains.runtime.engine.repogit import (
            resolve_issue_open_pr_base as _open_pr_base,
            resolve_repo_default_branch as _default_branch,
        )
    except Exception as _rb_e:  
        log.warning(f"A2A base-sha resolve: repogit resolvers unavailable: {_rb_e}")
        _open_pr_base = None
        _default_branch = None
    resolved = resolve_target_base_sha(
        repo_key, pr_base_sha=_pr_base_sha, pr_base_ref=_pr_base_ref,
        target_branch=_target_branch, existing_base_sha=_existing_sha,
        existing_base_ref=_existing_ref, issue_number=_issue_query,
        associated_pr_number=_pr_query,
        associated_pr_error=_pr_error,
        open_pr_resolver=_open_pr_base,
        default_branch_resolver=_default_branch)

    _backfilled = False
    _backfill_seq = 0
    _empty_repo = bool(resolved.get(EMPTY_REPO_FIELD))
    if (resolved.get(SNAPSHOT_FIELD) or _empty_repo) and _target:
        _fields = {key: resolved.get(key) for key in (
            SNAPSHOT_FIELD, SNAPSHOT_REF_FIELD, SNAPSHOT_SOURCE_FIELD,
            SNAPSHOT_AT_FIELD, SNAPSHOT_ERROR_FIELD, SNAPSHOT_UNRESOLVED_FIELD,
            EMPTY_REPO_FIELD)}
        # 来源 PR 键缺失时写空串覆盖旧值：分支 tip / 既有快照不得沿用上一派的 PR 号。
        _fields[SNAPSHOT_PR_FIELD] = str(resolved.get(SNAPSHOT_PR_FIELD) or "")
        try:
            from src.domains.runtime.event_store import merge_event_payload
            _backfilled = bool(merge_event_payload(
                int(_target.get("seq") or 0), _fields))
            _backfill_seq = int(_target.get("seq") or 0) if _backfilled else 0
        except Exception as e:  
            log.warning(f"A2A base-sha resolve: backfill failed seq="
                        f"{_target.get('seq')}: {e}")

    _sha = str(resolved.get(SNAPSHOT_FIELD) or "").strip()
    _error = str(resolved.get(SNAPSHOT_ERROR_FIELD) or "").strip()
    _spec_ready = bool(_sha) or bool(_empty_repo)
    # Issue #6771：base sha 解析成功只代表「规范/基线 ready」，不等于「运行环境
    # ready」。携 task_id 时回读 commit binding，单独给出环境就绪判定。
    _runtime = {}
    if _task_id:
        try:
            from src.domains.runtime.engine.commit_binding import commit_binding_view
            _cb = commit_binding_view(
                _task_id, repo_key=repo_key, issue_id=_issue_query,
                agent_type=str(_task_anchor.get("agent_type") or ""))
            _runtime = {
                "runtime_binding": str(_cb.get("runtime_binding") or "unverified"),
                "runtime_binding_reason": str(_cb.get("runtime_binding_reason") or ""),
                "runtime_binding_recovery": str(
                    _cb.get("runtime_binding_recovery") or ""),
                "workspace_id": str(_cb.get("workspace_id") or ""),
                "task_sha": str(_cb.get("task_sha") or ""),
            }
        except Exception as e:  
            log.warning(f"A2A base-sha resolve: binding readback failed "
                        f"task={_task_id}: {e}")
            _runtime = {
                "runtime_binding": "unverified",
                "runtime_binding_reason": "commit_binding_read_error",
                "runtime_binding_recovery": "",
                "workspace_id": "", "task_sha": "",
            }
    out = {"ok": _spec_ready, "repository": repository, "repo_key": repo_key,
           "issue_number": _issue_query, "pr_number": _pr_query,
           "target_branch": _target_branch or _existing_ref,
           # spec_ready：目标 base 已确定（空仓为确定性 empty_repo 状态）；
           # 与 environment_ready 相互独立。
           "spec_ready": _spec_ready,
           EMPTY_REPO_FIELD: _empty_repo,
           SNAPSHOT_FIELD: _sha,
           SNAPSHOT_REF_FIELD: str(resolved.get(SNAPSHOT_REF_FIELD) or ""),
           SNAPSHOT_SOURCE_FIELD: str(resolved.get(SNAPSHOT_SOURCE_FIELD) or ""),
           SNAPSHOT_PR_FIELD: str(resolved.get(SNAPSHOT_PR_FIELD) or ""),
           SNAPSHOT_AT_FIELD: str(resolved.get(SNAPSHOT_AT_FIELD) or ""),
           SNAPSHOT_ERROR_FIELD: _error, "error": _error,
           SNAPSHOT_UNRESOLVED_FIELD: bool(
               resolved.get(SNAPSHOT_UNRESOLVED_FIELD)),
           "event_seq": _backfill_seq, "backfilled": _backfilled,
           "pr_base_sha_error": _pr_error}
    if _task_id:
        out.update(_runtime)
        out["environment_ready"] = (
            _runtime.get("runtime_binding") == "verified")
    return out


def _a2a_repo_fallback_check(repo_key: str, user_hint: dict | None = None) -> str:
    from src.kernel.repo_key import parse_repo_key
    _provider, _owner, _name = parse_repo_key(repo_key)
    if not _owner or not _name:
        return "unsupported"
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card as _gpc

        if _provider and _gpc(_provider) is None:
            return "unsupported"
    except Exception:
        return "unsupported"

    token = ""
    try:
        from src.kernel.token_resolver import TokenResolver
        from src.domains.mgmt.public import create_provider_from_repo_key
        token = TokenResolver(create_provider_from_repo_key(repo_key)).get_token(repo_key) or ""
    except Exception as _te:
        from src.kernel.ports._base import PortNotBound
        if isinstance(_te, PortNotBound):
            log.error(f"A2A fallback: assembly unavailable for {repo_key}: {_te}")
            return "assembly_unavailable"
        log.warning(f"A2A fallback: token resolver failed for {repo_key}: {_te}")

    if not token and user_hint:
        try:
            _uid = int(user_hint.get("id") or user_hint.get("user_id") or 0)
            _username = user_hint.get("username") or ""
            if not _username and _uid > 0:
                from src.domains.mgmt.public import get_grape_account_by_id
                _username = (get_grape_account_by_id(_uid) or {}).get("username", "")
            if _username or _uid > 0:
                from src.domains.mgmt.public import create_provider_from_repo_key
                token = create_provider_from_repo_key(repo_key).fetch_user_token(_username, _uid) or ""
        except Exception as _ue:
            log.warning(f"A2A fallback: user token fetch failed for {repo_key}: {_ue}")

    if not token:
        return "no_token"

    try:
        from src.domains.runtime.vcs.api_client import VcsApiClient
        _info = VcsApiClient(_provider, token, _owner, _name).get_repo_info() or {}
    except Exception as _ve:
        log.warning(f"A2A fallback: repo info probe failed for {repo_key}: {_ve}")
        return "unreachable"
    _err = str(_info.get("error", "") or "")
    if not _err:
        return "ok"
    _status = _info.get("status_code") or 0
    if _status == 404 or "404" in _err:
        return "not_found"
    if _status == 403 or "403" in _err:
        return "no_permission"
    return "unreachable"


def _a2a_issue_cancelled(repo_key: str, issue_number, degraded: dict | None = None) -> bool:
    if not is_native_issue_ident(issue_number):
        return False
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            c.execute(
                "SELECT status FROM issue WHERE repo_key=? AND issue_number=? "
                "AND status='cancelled' LIMIT 1",
                (repo_key, native_issue_number(issue_number)))
            return bool(c.fetchone())
    except Exception as _ck_e:
        _a2a_gate_degraded("cancel_check_unavailable", repo_key=repo_key,
                           issue_id=f"#{issue_number}", exc=_ck_e, sink=degraded)
        return False


def _issue_exists_in_db(repo_key: str, issue_number) -> bool:
    if not is_native_issue_ident(issue_number):
        return False
    _num = native_issue_number(issue_number)
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            c.execute("SELECT 1 FROM issue WHERE repo_key=? AND issue_number=? LIMIT 1",
                      (repo_key, _num))
            return bool(c.fetchone())
    except Exception as _e:
        try:
            from src.kernel import db_registry as _dbreg
            _route = _dbreg.route_of("runtime")
        except Exception as _re:  
            _route = f"unavailable:{type(_re).__name__}"
        log.warning(
            f"A2A #755: issue existence check degraded — runtime domain read failed: "
            f"repo={repo_key} route={_route} target_db=runtime "
            f"pid={os.getpid()} host={_host_label()}: {_e}")
        return False


def _resolve_cross_repo_issue_number(repo_key: str, issue_number, carried_context) -> tuple:
    _num = str(issue_number or "").strip().lstrip("#")
    if not is_native_issue_ident(_num):
        return _num, "unresolved"
    if _issue_exists_in_db(repo_key, _num):
        return _num, "kept"
    _cc = carried_context if isinstance(carried_context, dict) else {}
    _tgt = str(_cc.get("target_issue_number", "") or "").strip().lstrip("#")
    if is_native_issue_ident(_tgt) and _tgt != _num and _issue_exists_in_db(repo_key, _tgt):
        return _tgt, "target_field"
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            c.execute("SELECT issue_number, carried_context FROM issue WHERE repo_key=?",
                      (repo_key,))
            rows = c.fetchall() or []
    except Exception as _e:
        log.warning(f"A2A #755: source mapping scan degraded — runtime domain read failed: "
                    f"repo={repo_key} target_db=runtime pid={os.getpid()} "
                    f"host={_host_label()}: {_e}")
        rows = []
    _hits = []
    for _n, _raw in rows:
        if _n is None:
            continue
        try:
            _ctx = json.loads(_raw) if isinstance(_raw, str) and _raw.strip() else (_raw or {})
        except Exception:
            continue
        if isinstance(_ctx, dict) and str(_ctx.get("source_issue_number", "") or "").strip().lstrip("#") == _num:
            _hits.append(native_issue_number(_n))
    if _hits:
        _ints = [h for h in _hits if isinstance(h, int)]
        return str(max(_ints) if _ints else _hits[-1]), "db_mapping"
    return _num, "unresolved"


def _a2a_issue_vcs_check(repo_key: str, issue_number) -> str:
    from src.kernel.repo_key import parse_repo_key
    _provider, _owner, _name = parse_repo_key(repo_key)
    if not _owner or not _name:
        return "unknown"
    try:
        from src.domains.runtime.vcs.platform_card import get_platform_card as _gpc2

        if _provider and _gpc2(_provider) is None:
            return "unknown"
    except Exception:
        return "unknown"
    if not is_native_issue_ident(issue_number):
        return "not_found"
    _num = native_issue_number(issue_number)
    token = ""
    try:
        from src.kernel.token_resolver import TokenResolver
        from src.domains.mgmt.public import create_provider_from_repo_key
        token = TokenResolver(create_provider_from_repo_key(repo_key)).get_token(repo_key) or ""
    except Exception as _te:
        from src.kernel.ports._base import PortNotBound
        if isinstance(_te, PortNotBound):
            log.error(f"A2A #755: assembly unavailable for {repo_key}: {_te}")
            return "assembly_unavailable"
        log.warning(f"A2A #755: token resolver failed for {repo_key}: {_te}")
    if not token:
        return "unknown"
    try:
        from src.domains.runtime.vcs.api_client import VcsApiClient
        _info = VcsApiClient(_provider, token, _owner, _name).get_issue(_num)
    except Exception as _ve:
        log.warning(f"A2A #755: issue probe failed for {repo_key} #{_num}: {_ve}")
        return "unknown"
    if isinstance(_info, dict) and not _info.get("error"):
        return "exists"
    _err = str(_info.get("error", "") or "") if isinstance(_info, dict) else ""
    _status = _info.get("status_code") if isinstance(_info, dict) else 0
    if _status == 404 or "404" in _err:
        return "not_found"
    return "unknown"


def _a2a_register_repo(repo_key: str) -> bool:
    from src.kernel.repo_key import parse_repo_key
    _provider, _owner, _name = parse_repo_key(repo_key)
    
    from src.kernel.domain_read import mgmt_lib as _mgmt_lib_a2a
    _mg_a2a = _mgmt_lib_a2a(foreign_only=True)
    if _mg_a2a is not None:
        try:
            from src.kernel import cross_write as _xw_a2a
            _full = f"{_owner}/{_name}"
            _out_a2a: dict = {}

            def _apply_a2a() -> None:
                _out_a2a["changed"] = _mg_a2a.ensure_repo_row(repo_key, _owner, _name, _full)

            _res_a2a = _xw_a2a.submit(
                "mgmt", "repo_ensure", _xw_a2a.unique_key(f"repo-ensure:{repo_key}"),
                {"repo_key": repo_key,
                 "fields": {"repo_owner": _owner, "repo_name": _name, "full_name": _full}},
                _apply_a2a)
            if _res_a2a.get("status") == "failed":
                log.warning(f"A2A: fallback registration queued for retry for {repo_key}: "
                            f"{_res_a2a.get('error')}")
                return False
            log.info(f"A2A: fallback registered managed_repos row: {repo_key}")
            return True
        except Exception as _e:
            log.warning(f"A2A: fallback registration via lib failed, fallback to portable primitive: {_e}")
    try:
        from src.domains.mgmt import public as _mg_pub_reg
        _mg_pub_reg.ensure_repo_row_any(repo_key, _owner, _name, f"{_owner}/{_name}")
        log.info(f"A2A: fallback registered managed_repos row: {repo_key}")
        return True
    except Exception as _e:
        log.warning(f"A2A: fallback registration failed for {repo_key}: {_e}")
        return False


_REDISPATCH_PAYLOAD_KEYS = ("redispatch_mode", "redispatch_of", "compensated_by",
                            "watchdog_redispatch", "_reissue")


def _copy_redispatch_markers(dst: dict, payload: dict) -> dict:
    if not isinstance(payload, dict):
        return dst
    for key in _REDISPATCH_PAYLOAD_KEYS:
        value = payload.get(key)
        if value not in (None, "", [], {}):
            dst[key] = value
    return dst


def _a2a_pr_number(payload: dict) -> str:
    value = (payload or {}).get("pr_number", "")
    return "" if value in (None, "") else str(value)


def _a2a_compensation_intent(payload: dict, source_seq) -> tuple[int, str]:
    cb_text = str((payload or {}).get("compensated_by") or "").strip()
    if cb_text.split(":", 1)[0].strip().lower() != "manual":
        return 0, ""
    try:
        seq = int(source_seq or 0)
    except (TypeError, ValueError):
        seq = 0
    if seq <= 0:
        try:
            seq = int((payload or {}).get("source_event_seq") or 0)
        except (TypeError, ValueError):
            seq = 0
    return seq, cb_text


def _a2a_manual_compensation(*, payload: dict, issue_number, pr_number,
                             source_seq: int, repo_key: str, account: str) -> dict:
    explicit_seq, cb_text = _a2a_compensation_intent(payload, source_seq)
    if not cb_text:
        return {}
    if explicit_seq <= 0:
        raise _a2a_http_error(
            400, reason_code="missing_source_event_seq", retryable=False,
            message="manual compensation requires a non-zero source_event_seq "
                    "to resolve the source event",
            source_seq=explicit_seq)
    from src.domains.runtime import public as _rt_public_src
    try:
        src_row = _rt_public_src.event_routing_payload(explicit_seq)
    except Exception as _src_e:  
        raise _a2a_http_error(
            503, reason_code="source_event_unavailable", retryable=True,
            message=f"source event seq={explicit_seq} unreadable: {_src_e}",
            source_seq=explicit_seq)
    if not src_row:
        raise _a2a_http_error(
            400, reason_code="source_event_not_found", retryable=False,
            message=f"source event seq={explicit_seq} not found; "
                    "refuse to compensate with empty context",
            source_seq=explicit_seq)
    src_repo = str(src_row.get("repo_key") or "")
    if src_repo and repo_key and src_repo != repo_key:
        raise _a2a_http_error(
            400, reason_code="source_event_repo_mismatch", retryable=False,
            message=f"source event seq={explicit_seq} belongs to {src_repo}, "
                    f"not {repo_key}",
            source_seq=explicit_seq)
    src_payload = src_row.get("payload")
    if not isinstance(src_payload, dict):
        raise _a2a_http_error(
            400, reason_code="source_event_payload_unreadable", retryable=False,
            message=f"source event seq={explicit_seq} has no readable payload",
            source_seq=explicit_seq)

    from src.kernel.issue_ident import normalize_issue_ident as _norm_comp_ident
    src_issue = _norm_comp_ident(src_payload.get("issue_number")
                                 or src_row.get("issue_id") or "")
    req_issue = _norm_comp_ident(issue_number)
    if req_issue and src_issue and req_issue != src_issue:
        raise _a2a_http_error(
            400, reason_code="source_event_issue_mismatch", retryable=False,
            message=f"source event seq={explicit_seq} belongs to issue #{src_issue}, "
                    f"not #{req_issue}; refuse to inherit cross-issue PR context",
            source_seq=explicit_seq,
            detail={"source_issue": src_issue, "requested_issue": req_issue})

    new_issue = req_issue
    if not new_issue and src_issue:
        new_issue = src_issue
        payload["issue_number"] = src_issue

    src_pr = str(src_payload.get("pr_number") or "").strip()
    new_pr = str(pr_number or "").strip()
    source_pr_missing = False
    if not new_pr:
        if src_pr:
            new_pr = src_pr
            payload["pr_number"] = src_pr
        else:
            source_pr_missing = True
            payload["source_pr_number_missing"] = True

    marker = cb_text if cb_text else f"manual:{account or str(src_payload.get('account') or '')}"
    payload["compensated_by"] = marker
    payload["source_event_seq"] = explicit_seq
    payload["source_seq"] = explicit_seq
    payload["ref_seq"] = explicit_seq
    return {
        "source_event_seq": explicit_seq,
        "compensated_by": marker,
        "source_pr_number_missing": source_pr_missing,
        "issue_number": new_issue,
        "pr_number": new_pr,
    }


def _a2a_attach_compensation_notice(result, info: dict | None):
    if not info:
        return result
    _marker = info.get("compensated_by") or ""
    _seq = int(info.get("source_event_seq") or 0)
    _missing = bool(info.get("source_pr_number_missing"))
    _prompt = ("源事件未携带 pr_number，补发事件未回填 PR 号；请人工确认目标 PR 后再下游处理")
    if isinstance(result, dict):
        result.setdefault("compensated_by", _marker)
        result.setdefault("source_event_seq", _seq)
        if _missing:
            result.setdefault("source_pr_number_missing", True)
            result.setdefault("source_pr_number_prompt", _prompt)
        return result
    if isinstance(result, JSONResponse):
        try:
            _raw = result.body
            if isinstance(_raw, (bytes, bytearray, memoryview)):
                _raw = bytes(_raw).decode("utf-8")
            content = json.loads(_raw)
        except Exception as _e:  
            log.debug(f"A2A #5168: cannot attach compensation notice: {_e}")
            return result
        if not isinstance(content, dict):
            return result
        content.setdefault("compensated_by", _marker)
        content.setdefault("source_event_seq", _seq)
        if _missing:
            content.setdefault("source_pr_number_missing", True)
            content.setdefault("source_pr_number_prompt", _prompt)
        _kept = {}
        for _hk, _hv in result.raw_headers:
            _hk = _hk.decode("latin-1", "replace")
            if _hk.lower() in _ENTITY_HEADERS:
                continue
            _kept.setdefault(_hk, _hv.decode("latin-1", "replace"))
        return JSONResponse(status_code=result.status_code, content=content,
                            headers=_kept)
    return result


def _a2a_dispatch_deps():
    from src.domains.runtime.a2a_dispatch import A2ADispatchDeps
    return A2ADispatchDeps(
        A2A_AGENT_NOT_IN_SCENE=A2A_AGENT_NOT_IN_SCENE,
        A2A_ALREADY_TAKEN_OVER=A2A_ALREADY_TAKEN_OVER,
        A2A_ISSUE_CLOSED=A2A_ISSUE_CLOSED,
        A2A_ISSUE_STATUS_DRIFT=A2A_ISSUE_STATUS_DRIFT,
        A2A_ISSUE_SYNC_ALREADY_HANDED_OFF=A2A_ISSUE_SYNC_ALREADY_HANDED_OFF,
        A2A_TARGET_LOOKUP_FAILED=A2A_TARGET_LOOKUP_FAILED,
        A2A_TARGET_NOT_MANAGED=A2A_TARGET_NOT_MANAGED,
        A2A_TASK_CANCELLED=A2A_TASK_CANCELLED,
        A2A_TASK_FAILED=A2A_TASK_FAILED,
        DISPATCHABLE_AGENTS=DISPATCHABLE_AGENTS,
        HANDOFF_RESULT_FAILED=HANDOFF_RESULT_FAILED,
        HANDOFF_RESULT_PENDING_REVIEW=HANDOFF_RESULT_PENDING_REVIEW,
        HANDOFF_RESULT_REJECTED=HANDOFF_RESULT_REJECTED,
        HTTPException=HTTPException,
        JSONResponse=JSONResponse,
        REASON_NOT_IN_SCENE=REASON_NOT_IN_SCENE,
        _A2A_REPLAYABLE_STATUSES=_A2A_REPLAYABLE_STATUSES,
        _A2A_REPO_VERDICT_CODES=_A2A_REPO_VERDICT_CODES,
        _A2A_SKIP_REASON_CODES=_A2A_SKIP_REASON_CODES,
        _A2A_TERMINAL_STATUSES=_A2A_TERMINAL_STATUSES,
        _CROSS_PIPELINE_HANDOFF_EXAMPLE=_CROSS_PIPELINE_HANDOFF_EXAMPLE,
        _CROSS_PIPELINE_SKIP_CONTRACT=_CROSS_PIPELINE_SKIP_CONTRACT,
        _DEPLOY_TARGET_AGENTS=_DEPLOY_TARGET_AGENTS,
        _PIPELINE_HANDOFF_PATH=_PIPELINE_HANDOFF_PATH,
        _REJECT_FORWARD_SKIP=_REJECT_FORWARD_SKIP,
        _a2a_attach_compensation_notice=_a2a_attach_compensation_notice,
        _a2a_close_skip_enum=_a2a_close_skip_enum,
        _a2a_closed_issue_pending_review=_a2a_closed_issue_pending_review,
        _a2a_compensation_intent=_a2a_compensation_intent,
        _a2a_context_key=_a2a_context_key,
        _a2a_event_store_failed_response=_a2a_event_store_failed_response,
        _a2a_guard_skip_response=_a2a_guard_skip_response,
        _a2a_http_error=_a2a_http_error,
        _a2a_idempotent_hit_response=_a2a_idempotent_hit_response,
        _a2a_issue_cancelled=_a2a_issue_cancelled,
        _a2a_issue_has_merged_pr=_a2a_issue_has_merged_pr,
        _a2a_issue_vcs_check=_a2a_issue_vcs_check,
        _a2a_lifecycle_hint=_a2a_lifecycle_hint,
        _a2a_manual_compensation=_a2a_manual_compensation,
        _a2a_pr_number=_a2a_pr_number,
        _a2a_qa_review_skip_response=_a2a_qa_review_skip_response,
        _a2a_qa_verdict_skip_response=_a2a_qa_verdict_skip_response,
        _a2a_register_repo=_a2a_register_repo,
        _a2a_repo_fallback_check=_a2a_repo_fallback_check,
        _a2a_resolve_replay_successor=_a2a_resolve_replay_successor,
        _a2a_skip_binding_mismatch=_a2a_skip_binding_mismatch,
        _a2a_skip_reason=_a2a_skip_reason,
        _a2a_skip_response=_a2a_skip_response,
        _a2a_source_event_seq=_a2a_source_event_seq,
        _a2a_stamp_degraded=_a2a_stamp_degraded,
        _a2a_supersede_old_event=_a2a_supersede_old_event,
        _a2a_target_failure=_a2a_target_failure,
        _a2a_target_repo_skip_response=_a2a_target_repo_skip_response,
        _active_a2a_event_seqs=_active_a2a_event_seqs,
        _advance_a2a_issue_stage=_advance_a2a_issue_stage,
        _attach_skipped_nodes=_attach_skipped_nodes,
        _augment_a2a_dispatch_response=_augment_a2a_dispatch_response,
        _authorize_a2a=_authorize_a2a,
        _build_handoff_endpoint_hint=_build_handoff_endpoint_hint,
        _cancel_superseded_queued_a2a=_cancel_superseded_queued_a2a,
        _collect_node_terminal_states=_collect_node_terminal_states,
        _compute_skipped_nodes=_compute_skipped_nodes,
        _copy_redispatch_markers=_copy_redispatch_markers,
        _cross_pipeline_handoff=_cross_pipeline_handoff,
        _duplicate_a2a_original_refs=_duplicate_a2a_original_refs,
        _duplicate_a2a_skip_response=_duplicate_a2a_skip_response,
        _audit_duplicate_a2a_skip=_audit_duplicate_a2a_skip,
        _enqueue_a2a_queued=_enqueue_a2a_queued,
        _force_round_idempotency_key=_force_round_idempotency_key,
        _handoff_result_of=_handoff_result_of,
        _has_active_a2a_event=_has_active_a2a_event,
        _is_deploy_class=_is_deploy_class,
        _is_legal_forward_skip=_is_legal_forward_skip,
        _is_valid_issue_number=_is_valid_issue_number,
        _issue_exists_in_db=_issue_exists_in_db,
        _issue_repo_mismatch=_issue_repo_mismatch,
        _node_id=_node_id,
        _notify_skipped_nodes=_notify_skipped_nodes,
        _qa_verdict_dispatch_markers=_qa_verdict_dispatch_markers,
        _queued_a2a_response=_queued_a2a_response,
        _repo_key_to_repository=_repo_key_to_repository,
        _resolve_a2a_current_stage=_resolve_a2a_current_stage,
        _resolve_a2a_repo_scope=_resolve_a2a_repo_scope,
        _resolve_cross_repo_issue_number=_resolve_cross_repo_issue_number,
        _runtime_db=_runtime_db,
        _scene_node_check=_scene_node_check,
        is_jwt_or_api_key=is_jwt_or_api_key,
        json=json,
        log=log,
        native_issue_number=native_issue_number,
        os=os,
        qa_review_gate_markers=qa_review_gate_markers,
        resolve_actor_account=resolve_actor_account,
        run_a2a_dispatch=run_a2a_dispatch,
    )
@router.post("/api/a2a", operation_id="a2a_handoff", tags=["a2a"], summary="Hand off to another agent (A2A)", description="Agent-to-Agent handoff: dispatches a new event to the target agent. Accepts JWT/session token/API key (public) plus internal bot-token. A status-gate rejection (issue_closed / task_cancelled / issue_closed_prematurely) returns HTTP 200 with ok=false and skipped=<reason>, the same envelope as other skipped handoffs; skipped is a closed enum documented in contracts/a2a_handoff_response.schema.json and an unregistered code is returned as a failure (HTTP 500, handoff_result=failed), never as a skipped success.")
@audited
async def a2a_endpoint(request: Request, body: A2AHandoffBody, user: dict | None = Depends(get_user_or_none)):
    from src.domains.runtime.a2a_dispatch import a2a_endpoint as _a2a_business_endpoint
    return await _a2a_business_endpoint(request, body, user, **_a2a_dispatch_deps().as_dict())


@router.post(
    "/api/pipeline/handoff", operation_id="pipeline_handoff", tags=["pipeline"],
    summary="Hand off an issue to another pipeline scene",
    description=(
        "Cross-pipeline handoff: same contract as POST /api/a2a, but both "
        "payload.target_scene_id and payload.target_node are required. Redirects "
        "the event to the target scene's target_node without creating a duplicate "
        "issue. Missing either field returns 400 with error_code="
        "A2A_MISSING_CROSS_PIPELINE_FIELDS, missing_fields and a copyable example. "
        "Accepts JWT/session token/API key (public) plus internal bot-token."
    ),
)
@audited
async def pipeline_handoff_endpoint(request: Request, body: A2AHandoffBody,
                                    user: dict | None = Depends(get_user_or_none)):
    payload = body.payload or {}
    target_scene_id = str(payload.get("target_scene_id") or "").strip()
    if not target_scene_id:
        raise _a2a_http_error(
            400, reason_code="missing_target_scene", retryable=False,
            message=("missing payload.target_scene_id: pipeline handoff must name the target scene"
                     " (use POST /api/a2a for in-scene dispatch)"),
            detail=_cross_pipeline_missing_fields_detail(["target_scene_id"]))
    return await a2a_endpoint(request, body, user)


def _is_valid_issue_number(v) -> bool:
    from src.kernel.issue_ident import is_valid_issue_number_input
    return is_valid_issue_number_input(v)

@router.post("/webhook/{provider}")
@audited
async def generic_vcs_webhook(provider: str, request: Request):
    from src.domains.runtime.vcs.adapter import get_backend, resolve_source_by_path
    from src.domains.runtime.vcs.platform_card import get_platform_card

    path = f"/webhook/{provider}"
    if get_platform_card(provider) is None or provider in ("gitcode", "github"):
        return JSONResponse(status_code=404, content={"code": 404, "message": "unknown webhook provider"})
    backend = get_backend(provider)
    if backend is None:
        return JSONResponse(status_code=404, content={"code": 404, "message": "no backend for provider"})

    body = await request.body()
    if len(body) > _WEBHOOK_MAX_BODY_BYTES:
        return JSONResponse(status_code=413, content={
            "code": 413, "message": "webhook body too large"})
    headers = {k.lower(): v for k, v in request.headers.items()}
    event_header = headers.get(backend.event_header_key.lower(),
                               headers.get("x-gitcode-event", "unknown"))

    try:
        evt = backend.normalize(body, event_header)
        repo = evt.get("repository", "")
    except Exception as e:
        log.warning(f"generic webhook: normalize failed provider={provider}: {e}")
        return JSONResponse(status_code=400, content={"code": 400, "message": "invalid body"})
    if not repo:
        return JSONResponse(status_code=400, content={"code": 400, "message": "missing repository"})
    from src.kernel.repo_path import RepoPathError, validate_repo_path
    try:
        repo = validate_repo_path(repo)
    except RepoPathError as e:
        log.warning(f"generic webhook rejected: invalid repository path provider={provider}: {e}")
        return JSONResponse(status_code=400, content={
            "code": 400, "message": "invalid repository path"})

    _wh_cfg = _webhook_config(repo, str(provider or "").lower())
    expected = str(_wh_cfg.get("webhook_token") or "")
    _webhook_metrics.record_delivery(str(provider or "").lower())
    if not expected:
        _gip = request.client.host if request.client else "unknown"
        log.warning(f"generic webhook rejected: unmanaged repo={repo} provider={provider} "
                    f"event={event_header} ip={_gip} "
                    f"hook={_webhook_hook_id(headers)}")
        _webhook_metrics.record_reject(str(provider or "").lower(), "unmanaged")
        return JSONResponse(status_code=404, content={"code": 404, "message": "repository not managed"})

    ok, reason = backend.verify(headers, body, expected)
    if not ok:
        _reject_reason = _verify_reject_reason(str(provider or "").lower(), reason, headers)
        log.warning(f"generic webhook rejected: {reason} provider={provider} repo={repo} "
                    f"hook={_webhook_hook_id(headers)} "
                    f"managed_hook={_hook_id_label(_wh_cfg)} reason={_reject_reason}")
        _webhook_metrics.record_reject(str(provider or "").lower(), _reject_reason)
        code = 401 if "missing" in reason else 403
        return JSONResponse(status_code=code, content={"code": code, "message": f"invalid webhook signature: {reason}"})

    _repo_key = f"{provider}:{repo}"

    try:
        import json as _json
        _raw_payload = _json.loads(body.decode() or "{}")
    except Exception:
        _raw_payload = {}
    if _is_repo_delete_event(event_header, _raw_payload if isinstance(_raw_payload, dict) else {}):
        _del_result = _handle_repo_deleted(repo, provider, f"event={event_header}")
        _code = 200 if _del_result.get("status") == "repo_deleted" else 500
        log.info(f"generic webhook: provider={provider} repo={repo} repo-deleted handled: {_del_result.get('status')}")
        return JSONResponse(status_code=_code, content=_del_result)

    if _is_repo_rename_event(event_header, _raw_payload if isinstance(_raw_payload, dict) else {}):
        _rn_result = _handle_repo_renamed(_raw_payload, provider)
        if _rn_result.get("status") == "repo_renamed":
            try:
                _enq = persist_webhook_event(_repo_key, str(provider or "").lower(),
                                             event_header, body, headers)
                _rn_result["inbox_id"] = _enq.get("id")
            except Exception as _e:
                log.warning(f"generic webhook repo-renamed enqueue failed provider={provider} "
                            f"repo={repo}: {_e}")
                return JSONResponse(status_code=500, content={
                    "code": 500, "message": "event store failed, retry webhook"})
        log.info(f"generic webhook: provider={provider} repo={repo} repo-renamed handled: "
                 f"{_rn_result.get('status')}")
        return JSONResponse(status_code=200, content=_rn_result)

    if _webhook_instance_mismatch(str(provider or "").lower(),
                                  _raw_payload if isinstance(_raw_payload, dict) else {}):
        log.warning(f"generic webhook rejected: web_url instance mismatch provider={provider} repo={repo}")
        return JSONResponse(status_code=403, content={
            "code": 403, "message": "web_url does not belong to this platform instance"})

    if _skip_no_dispatch_issue_opened(_repo_key, str(provider or "").lower(),
                                      event_header, body):
        return _no_dispatch_skip_response(event_header, _repo_key)
    try:
        _enq = persist_webhook_event(_repo_key, str(provider or "").lower(),
                                     event_header, body, headers)
    except Exception as _e:
        log.warning(f"generic webhook enqueue failed provider={provider} repo={repo}: {_e}")
        return JSONResponse(status_code=500, content={
            "code": 500, "message": "event store failed, retry webhook"})
    log.info(f"generic webhook: provider={provider} repo={repo} event={event_header} "
             f"persisted id={_enq.get('id')} duplicate={_enq.get('duplicate')}")
    return {"status": "ok", "seq": 0, "inbox_id": _enq.get("id"),
            "duplicate": bool(_enq.get("duplicate")),
            "event_type": event_header, "message": "event persisted"}


async def _on_handoff_dispatch(event):
    import asyncio
    from src.api.pipeline_executor import dispatch_node
    from src.kernel.config import log

    payload = event.payload or {}
    target_agent = payload.get("target_agent", event.agent_type)
    skill_name = payload.get("skill", "")
    skill_id = payload.get("skill_id", 0)
    skill_path = payload.get("skill_path", "")
    runtime_id = payload.get("runtime_id", 0)
    scene_id = payload.get("scene_id", "default")
    scene_user_id = payload.get("scene_user_id", 0)
    node_id = payload.get("node_id", target_agent)
    evt = payload.get("evt", {})

    log.info(f"agent/handoff listener: dispatching {target_agent} (node={node_id}, scene={scene_id}, uid={scene_user_id})")

    try:
        result = await dispatch_node(
            scene_id=scene_id,
            node_id=node_id,
            repo_key=event.repo_key,
            issue_id=event.issue_id,
            event_seq=event.seq,
            evt=evt,
            skill_name=skill_name,
            skill_id=skill_id,
            skill_path=skill_path,
            runtime_id=runtime_id,
            pool_tag=target_agent,
            user_id=scene_user_id,
        )
        log.info(f"agent/handoff listener: result={result}")
        if result.get("status") == "failed":
            _err = result.get("error") or result.get("errors") or "dispatch_node 返回 failed"
            if isinstance(_err, list):
                _err = "; ".join(str(x) for x in _err)
            try:
                from src.domains.runtime.pipeline.event_pipeline import _fail_event
                _ref_seq = (payload.get("evt") or {}).get("ref_seq") or payload.get("ref_seq") or 0
                _fail_event(
                    event.seq,
                    f"A2A 交办派发失败（target={target_agent}, node={node_id}）：{str(_err)[:200]}",
                    diag={
                        "code": "a2a_dispatch_failed",
                        "target_stage": target_agent,
                        "target_node": node_id,
                        "phase": "dispatch",
                        "ref_seq": _ref_seq,
                    },
                )
            except Exception as _fe:
                log.warning(f"agent/handoff listener _fail_event failed: {_fe}")
                try:
                    from src.domains.runtime.event_store import update_event_status
                    update_event_status(event.seq, "failed")
                except Exception as _swallow_e:
                    log.warning(f"_on_handoff_dispatch: swallowed exception: {_swallow_e}")
                    _record_swallowed("webhook._on_handoff_dispatch")
    except Exception as e:
        log.warning(f"agent/handoff listener failed: {e}")
        try:
            from src.domains.runtime.pipeline.event_pipeline import _fail_event
            _ref_seq = (payload.get("evt") or {}).get("ref_seq") or payload.get("ref_seq") or 0
            _fail_event(
                event.seq,
                f"A2A 交办派发异常（target={target_agent}, node={node_id}）：{str(e)[:200]}",
                diag={
                    "code": "a2a_dispatch_exception",
                    "target_stage": target_agent,
                    "target_node": node_id,
                    "phase": "exception",
                    "ref_seq": _ref_seq,
                },
            )
        except Exception as _fe2:
            log.warning(f"agent/handoff listener _fail_event failed (exception path): {_fe2}")
            try:
                from src.domains.runtime.event_store import update_event_status
                update_event_status(event.seq, "failed")
            except Exception as _swallow_e:
                log.warning(f"_on_handoff_dispatch: swallowed exception: {_swallow_e}")
                _record_swallowed("webhook._on_handoff_dispatch")


